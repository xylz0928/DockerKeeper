# 手动备份引擎 v2 —— 管线：源 →(增量/流式)→ /opt/mirror（本地固定卷）→ 本地打包 tar.gz → 远端只收变更包
# 源数据面：
#   ssh 源           -> rsync 增量拉取（真增量，只写变化）
#   portainer/socket -> Archive API tar 流式进 Python 解压器：逐条与 mirror 比 size+mtime，
#                       一致跳过、不一致才写 —— 网络全量进（局域网），磁盘只写变更文件
# 打包与发送（mirror 无变化 -> 整任务跳过，流量受限远端友好）：
#   本地目的地   -> tar -czf 直写目标（写的就是 archive 本身）
#   SSH 通道     -> tar -czf - | ssh 'cat > path' 管道直推（零本地写盘；远端 mkdir/轮转走 exec）
#   rsync 服务   -> rsync 不认 stdin（实测 "-" 被当字面路径）-> 临时 tar 中转
#                   （落 /opt/mirror/.tmp 机械盘卷内，推完即删；绝不落系统盘）
# compose(yaml) 与 DB dump(mysql/mariadb/postgres) 已接入；mongo/redis dump 与孤儿卷待后续
import asyncio
import json
import os
import shlex
import shutil
import re
import subprocess
import threading
import tempfile
import time
import uuid
from datetime import datetime

from . import discovery, logs, targets
from .transports import AccessError, SshAccess, make_access

MIRROR_DIR = "/opt/mirror"
SHIP_STATE = os.path.join(MIRROR_DIR, ".dkeeper_shipped.json")
ARCHIVE_KEEP = 30

# 流式选择性解压器（子进程执行）：与 mirror 现状比 size+mtime，一致的文件不写
_EXTRACT_WORKER = r'''
import os, sys, tarfile
dest = sys.argv[1]
def safe_join(name):
    name = name.lstrip("/")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return os.path.join(dest, *parts)
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as tf:
    for m in tf:
        target = safe_join(m.name)
        if target is None:
            continue
        if m.isdir():
            os.makedirs(target, exist_ok=True)
        elif m.isfile():
            try:
                st = os.stat(target)
            except OSError:
                st = None
            if st is None or st.st_size != m.size or abs(st.st_mtime - m.mtime) > 2:
                os.makedirs(os.path.dirname(target) or dest, exist_ok=True)
                tf.extract(m, path=dest)
            # 一致：跳过（不写盘的关键）
        elif m.issym():
            try:
                if not os.path.lexists(target):
                    os.makedirs(os.path.dirname(target) or dest, exist_ok=True)
                    os.symlink(m.linkname, target)
            except OSError:
                pass
sys.exit(0)
'''

_JOB: dict | None = None   # 单并发手动任务


# ----------------------------- 后台任务与进度 -----------------------------
def start_job(store, secrets, data_dir: str, node_id: str | None = None,
              tasks: list | None = None, source: str = "手动",
              label: str | None = None, endpoint_id: int | None = None) -> tuple[dict, bool]:
    global _JOB
    if _JOB and _JOB.get("status") == "running":
        return _JOB, False
    _JOB = {
        "id": uuid.uuid4().hex[:8],
        "status": "running",
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "total": 0, "current": None, "results": [],
        "node_id": node_id, "tasks": tasks, "label": label, "endpoint_id": endpoint_id,
    }

    async def _runner():
        try:
            rec = await run_backup(store, secrets, data_dir,
                                   node_id=node_id, tasks=tasks, job=_JOB,
                                   source=source, label=label, endpoint_id=endpoint_id)
            st = "canceled" if rec.get("canceled") else "done"
            _JOB.update(status=st, current=None,
                        duration_s=rec["duration_s"], last_run=rec)
        except Exception as e:
            _JOB.update(status="error", current=None, error=str(e)[:300])

    asyncio.create_task(_runner())
    return _JOB, True


class _Stage:
    """子任务进度：按阶段字节采样发布到 _JOB['stage']；total 取不到就如实 null（不造假%）。
    速度=0.5s 窗口采样差；单键原子赋值，线程/协程混写安全。"""
    def __init__(self, key: str, total: int | None = None, est: bool = True):
        self.key = key
        self.total = total
        self.est = est
        self.done = 0
        self.speed = 0.0
        self.note = None
        self._lt = time.monotonic()
        self._lb = 0
        self._publish()

    def update(self, done: int) -> None:
        self.done = done
        now = time.monotonic()
        dt = now - self._lt
        if dt >= 0.5:
            if done >= self._lb:
                self.speed = (done - self._lb) / dt
            self._lt, self._lb = now, done
        self._publish()

    def _publish(self) -> None:
        if _JOB is None:
            return
        pct = None
        if self.total:
            pct = round(min(100.0, self.done * 100.0 / self.total), 1)
        _JOB["stage"] = {"key": self.key, "bytes_done": self.done,
                         "bytes_total": self.total, "pct": pct,
                         "est": self.est, "speed_bps": int(self.speed),
                         "note": self.note}


def job_running() -> bool:
    """全量/范围任务是否在跑（选择保存时据此推迟 mirror 清理，避免删掉正在读的文件）"""
    return bool(_JOB and _JOB.get("status") == "running")


def stage_snapshot():
    return (_JOB or {}).get("stage")


_RSYNC_PCT = re.compile(r"([\d,]+)B?\s*(\d{1,3})%")
_RSYNC_TOTAL = re.compile(r"Total file size:\s*([\d,]+)")


def _rsync_feed(st: "_Stage", line: str) -> bool:
    """rsync --info=progress2 / --stats 行 -> 更新字节与总量（百分比是 rsync 自己算的=精确）"""
    m = _RSYNC_PCT.search(line)
    if m:
        b = int(m.group(1).replace(",", ""))
        pct = int(m.group(2))
        if pct > 0:
            st.total = int(round(b * 100.0 / pct))
        st.update(b)
        return True
    m = _RSYNC_TOTAL.search(line)
    if m:
        st.total = int(m.group(1).replace(",", ""))
        st.update(st.done if st.done else st.total)
        return True
    return False


def _rsync_run_progress(cmd: list, st: "_Stage", timeout: int, env=None):
    """带子进度的 rsync：stdout+stderr 双流读取、按 \r/\n 切分（rsync3.5 的 progress2
    写在 stdout 且以 \r 分隔）；进度行喂 _Stage，其余 stderr 行留作错误信息。超时杀进程。"""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    box = {"rc": -1, "err": []}

    def _drain(stream, is_err):
        buf = b""
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                buf += chunk
                parts = re.split(rb"[\r\n]", buf)
                buf = parts.pop()
                for seg in parts:
                    line = seg.decode(errors="replace")
                    if not line.strip():
                        continue
                    if not _rsync_feed(st, line) and is_err:
                        box["err"].append(line)
            if buf:
                line = buf.decode(errors="replace")
                if line.strip() and not _rsync_feed(st, line) and is_err:
                    box["err"].append(line)
        except Exception:
            pass

    t1 = threading.Thread(target=_drain, args=(p.stdout, False), daemon=True)
    t2 = threading.Thread(target=_drain, args=(p.stderr, True), daemon=True)
    t1.start()
    t2.start()
    try:
        box["rc"] = p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        raise RuntimeError(f"rsync 超时({timeout}s)")
    t1.join(5)
    t2.join(5)
    return box["rc"], "".join(box["err"])


def _ssh_exec_fb(access, node: dict, cmd: str, timeout: int, on_bytes=None):
    """ssh 实时取数（compose/dump）带备地址回退：主地址不通自动切 backup_host，
    与 rsync 拉取的主备语义对齐（实测 AliVM 内网主地址超时、公网备地址可达）"""
    cfg = node.get("ssh") or {}
    labels = ["primary"] if cfg.get("primary_host") else []
    if cfg.get("backup_host"):
        labels.append("backup")
    if not labels:
        labels = ["primary"]
    last = None
    for lb in labels:
        try:
            return access._run(lb, cmd, timeout, on_bytes=on_bytes)
        except Exception as e:
            last = e
    raise last


def _dir_size(*parts) -> int:
    """mirror 输入总大小（打包进度的分母；跑前一次 walk）"""
    total = 0
    for root, _dirs, files in os.walk(os.path.join(*parts)):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def get_progress() -> dict:
    j = _JOB or {"status": "idle", "total": 0, "current": None, "results": []}
    res = j.get("results") or []
    out = dict(j)
    out["done"] = len(res)
    out["ok"] = sum(1 for r in res if r.get("status") == "ok")
    out["fail"] = sum(1 for r in res if r.get("status") == "fail")
    out["skip"] = sum(1 for r in res if r.get("status") == "skip")
    return out


def stop_job() -> dict:
    global _JOB
    if _JOB and _JOB.get("status") == "running":
        _JOB["cancel"] = True
        return {"ok": True}
    return {"ok": False, "message": "无运行中的任务"}


# ----------------------------- 目的地计划 -----------------------------
def _resolve_plan(dest: dict, secrets, data_dir: str) -> dict:
    """mirror 恒为本地 /opt/mirror；此处只解析 archive 的落点"""
    t = dest.get("type")
    if t == "local_path":
        return {"mode": "local", "archive": dest["archive_path"].rstrip("/")}
    if t == "local_mount":
        res = targets.probe(dest, secrets, data_dir, init=False, keep_mounted=True)
        if not res["ok"]:
            raise ValueError("远程存储未就绪: " + "；".join(res["errors"]))
        a = dest["archive_path"].strip("/")
        base = "/mnt/remote"
        return {"mode": "local", "archive": (base + "/" + a).rstrip("/") if a else base}
    if t in ("rsync", "rsync_ssh", "ssh"):
        return {"mode": "rsync", "dest": dest,
                "archive_base": dest["archive_path"].rstrip("/")}
    raise ValueError("不支持的目的地类型")


# ----------------------------- mirror 变更签名（少传少写的关键） -----------------------------
def _mirror_sig(mirror_dir: str) -> list:
    if os.path.isfile(mirror_dir):
        # compose 备份：mirror 就是单个 yaml 文件
        try:
            st = os.stat(mirror_dir)
        except OSError:
            return [0, 0]
        return [1, st.st_mtime_ns]
    count, newest = 0, 0
    for root, _dirs, files in os.walk(mirror_dir):
        for f in files:
            try:
                st = os.stat(os.path.join(root, f))
            except OSError:
                continue
            count += 1
            if st.st_mtime_ns > newest:
                newest = st.st_mtime_ns
    return [count, newest]


def _ship_state() -> dict:
    try:
        with open(SHIP_STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _ship_state_save(state: dict) -> None:
    os.makedirs(MIRROR_DIR, exist_ok=True)
    tmp = SHIP_STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, SHIP_STATE)


# ----------------------------- 传输原语 -----------------------------
def _ssh_rsync_pull(node: dict, data_dir: str, remote: str, local: str, timeout: int = 1800) -> None:
    """ssh 源：本机 rsync 经 ssh 增量拉取到本地 mirror（--info=progress2 -> 精确%+字节+速度）"""
    cfg = node.get("ssh") or {}
    if (cfg.get("auth_type") or "key_path") != "key_path" or not cfg.get("key_path"):
        raise RuntimeError("ssh 源仅支持「本机SSH密钥」认证")
    known = os.path.join(data_dir, "known_hosts")
    attempts = []
    if cfg.get("primary_host"):
        attempts.append(("主", cfg["primary_host"], int(cfg.get("primary_port") or 22)))
    if cfg.get("backup_host"):
        attempts.append(("备", cfg["backup_host"], int(cfg.get("backup_port") or 22)))
    if not attempts:
        raise RuntimeError("ssh 源未配置地址")
    user = cfg.get("user") or "root"
    errs = []
    for label, host, port in attempts:
        ssh_opts = (f"ssh -p {port} -i {cfg['key_path']} -o BatchMode=yes "
                    f"-o UserKnownHostsFile={known} -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10")
        cmd = ["rsync", "-a", "--delete", "--info=progress2", "-e", ssh_opts,
               f"{user}@{host}:{remote}/", f"{local}/"]
        st = _Stage("pull", est=False)
        rc, err = _rsync_run_progress(cmd, st, timeout)
        if rc == 0:
            if st.done == 0:
                st.note = "nochange"   # 无增量 -> 明示“无变化”，不再假卡0B
                st._publish()
            return
        errs.append(f"[{label} {host}:{port}] " + targets._clean_rsync_err(err)[:300])
    msg = "rsync 拉取失败: " + "；".join(errs)
    raise RuntimeError(msg + targets._hint(msg))


def _write_mirror_file(fp: str, content: str) -> None:
    """内容未变则不落盘（mtime 稳定 -> 签名不变 -> 跳过打包传输）；原子替换不留半截"""
    old = None
    try:
        with open(fp, encoding="utf-8") as f:
            old = f.read()
    except OSError:
        pass
    if old != content:
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        tmp = fp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, fp)


def _dump_sh(engine: str) -> str:
    """容器内执行的 dump 命令：凭据直接读容器环境变量 —— 那正是 compose yaml/env_file
    注入并完成 ${} 插值后的落值；凭据不经过我们这边落盘"""
    if engine in ("mysql", "mariadb"):
        # 新版 mariadb 镜像已删 mysqldump 别名（实测 MariaDB13 只有 mariadb-dump）-> 自动探测
        # 取号顺序：root 密码 -> root 空密/unix_socket（docker exec 即 OS root，官方镜像默认）
        #          -> 应用账号兜底。root 才有 RELOAD/FLUSH_TABLES（否则 FLUSH TABLES 报1227）
        # 实测 mysql9：--single-transaction 会发 FLUSH TABLES，应用账号无 RELOAD 即1227 ——
        # 应用账号走原脚本同款写法（单库 + --no-tablespaces，不加 single），实测 rc=0
        return ('D=""; for c in mysqldump mariadb-dump; do '
                'command -v "$c" >/dev/null 2>&1 && D="$c" && break; done; '
                '[ -n "$D" ] || { echo "未找到 mysqldump/mariadb-dump" >&2; exit 127; }; '
                'if [ -n "$MYSQL_ROOT_PASSWORD" ]; then '
                'exec "$D" -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --quick --all-databases; fi; '
                'if "$D" -uroot -e "SELECT 1" >/dev/null 2>&1; then '
                'exec "$D" -uroot --single-transaction --quick --all-databases; fi; '
                'if [ -n "$MYSQL_USER" ] && [ -n "$MYSQL_PASSWORD" ] && [ -n "$MYSQL_DATABASE" ]; then '
                'exec "$D" -u"$MYSQL_USER" -p"$MYSQL_PASSWORD" --quick --no-tablespaces "$MYSQL_DATABASE"; fi; '
                'exec "$D" -uroot --single-transaction --quick --all-databases')
    if engine == "postgres":
        return 'exec pg_dumpall -U "${POSTGRES_USER:-postgres}"'
    raise ValueError(f"不支持的 dump 引擎: {engine}")


async def _update_dump_mirror(access, node: dict, info: dict, mirror_file: str,
                             prev_size: int | None = None) -> None:
    """DB dump：在数据库容器内执行（mysql/mariadb=mysqldump，postgres=pg_dumpall），
    产出 SQL 文本 -> mirror 单文件，走与 compose 相同的签名/打包/传输管线"""
    eng = info.get("engine")
    ctr = info.get("container")
    sh_cmd = _dump_sh(eng)
    # mysqldump 不报进度、总体积先天未知 -> 已dump字节实时 + 速度；总量用上次大小估算（标 est）
    st = _Stage("dump", total=prev_size, est=True)
    if node.get("type") == "ssh":
        q = shlex.quote
        dc = (getattr(access, "docker_cmd", None) or "docker").strip() or "docker"
        if eng in ("mysql", "mariadb"):
            # 官方镜像 MYSQL_RANDOM_ROOT_PASSWORD：随机 root 密只在启动日志里 —— 取回注入，
            # 保证 root 执行（RELOAD 权限）；取不到则注入空值，脚本自动回退原链（应用账号兜底）
            remote = (f'PW=$(docker logs {q(ctr)} 2>&1 | grep -m1 "GENERATED ROOT PASSWORD" | sed "s/.*: //"); '
                      f'docker exec {q(ctr)} env MYSQL_ROOT_PASSWORD="$PW" sh -c {q(sh_cmd)}')
        else:
            remote = f"docker exec {q(ctr)} sh -c {q(sh_cmd)}"
        # 远端非交互 PATH 常没有 docker（群晖只在 /var/packages/... 下）-> 按节点 docker_cmd 展开
        remote = remote.replace("docker ", dc + " ")
        out = await asyncio.to_thread(_ssh_exec_fb, access, node, remote, 600,
                                     on_bytes=st.update)
    else:
        rc, out, err = await access.exec_capture(ctr, ["sh", "-c", sh_cmd],
                                                 on_bytes=st.update)
        if rc != 0:
            raise RuntimeError(f"dump 失败(rc={rc}): {(err or out).strip()[:300]}")
    if not out or not out.strip():
        raise RuntimeError("dump 输出为空")
    _write_mirror_file(mirror_file, out)


async def _update_compose_mirror(access, node: dict, stack: str, mirror_file: str) -> None:
    """compose(yaml) 备份：读栈 compose 全文 -> 写 mirror 文件。
    内容未变则不落盘（mtime 稳定 -> 签名不变 -> 跳过打包传输，与流式选择解压同哲学）"""
    if node.get("type") == "ssh":
        q = shlex.quote
        # 双引号 Python 字面量：shell 单引号原样保留，内部双引号转义 —— 避免引号互吃
        script = (
            "CTR=$(docker ps -q --filter " + q(f"label=com.docker.compose.project={stack}") + " | head -1); "
            "[ -n \"$CTR\" ] || exit 3; "
            "F=$(docker inspect -f '{{index .Config.Labels \"com.docker.compose.project.config_files\"}}' "
            "\"$CTR\" | cut -d, -f1); "
            "[ -n \"$F\" ] || exit 4; "
            # 宿主无此文件（Portainer web-editor 栈：标签记的是其容器内路径）。
            # portainer 是 scratch 镜像没有 shell -> 用 docker cp（守护进程侧读容器层，不需容器内可执行文件）
            "if [ ! -f \"$F\" ]; then "
            "for C in $(docker ps --filter name=portainer --format '{{.Names}}'); do "
            "T=$(mktemp); "
            "if docker cp \"$C:$F\" \"$T\" 2>/dev/null && [ -s \"$T\" ]; then "
            "cat \"$T\"; rm -f \"$T\"; exit 0; fi; "
            "rm -f \"$T\"; done; fi; "
            "cat \"$F\""
        )
        # 远端非交互 PATH 常没有 docker（群晖只在 /var/packages/... 下）-> 按节点 docker_cmd 展开
        dc = (getattr(access, "docker_cmd", None) or "docker").strip() or "docker"
        script = script.replace("docker ", dc + " ")
        content = await asyncio.to_thread(_ssh_exec_fb, access, node, script, 60)
    elif hasattr(access, "stack_compose"):
        content = await access.stack_compose(stack)
    else:
        raise RuntimeError("未知源类型")
    if not content or not content.strip():
        raise RuntimeError("compose 内容为空")
    _write_mirror_file(mirror_file, content)


async def _extract_streaming(access, container: str, cpath: str, dest_dir: str) -> None:
    """portainer/socket -> mirror：tar 流式进 Python 解压器，只写变化的文件（零中转盘）"""
    os.makedirs(dest_dir, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        "python3", "-c", _EXTRACT_WORKER, dest_dir,
        stdin=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stderr_task = asyncio.ensure_future(proc.stderr.read())
    try:
        st = _Stage("pull", total=None, est=False)
        n = 0
        async for chunk in access.archive_chunks(container, cpath):
            n += len(chunk)
            st.update(n)
            await asyncio.to_thread(proc.stdin.write, chunk)
        proc.stdin.close()
    except Exception:
        proc.kill()
        raise
    rc = await proc.wait()
    err = (await stderr_task).decode(errors="replace").strip()
    if rc != 0:
        raise RuntimeError(f"解压失败(rc={rc}): {err[:300] or 'tar 流中断'}")


def _ship_local(plan: dict, node_name: str, owner: str, fname: str, mirror_dir: str) -> None:
    d = os.path.join(plan["archive"], node_name, owner)
    os.makedirs(d, exist_ok=True)
    parent, task = os.path.dirname(mirror_dir), os.path.basename(mirror_dir)
    raw = fname.endswith((".sql", ".yml"))
    dest_file = os.path.join(d, fname)
    if raw:
        # dump/yml 原生直拷：总量=源文件大小 -> 精确%
        st = _Stage("ship", total=os.path.getsize(mirror_dir), est=False)
        n = 0
        with open(mirror_dir, "rb") as fi, open(dest_file, "wb") as fo:
            while True:
                chunk = fi.read(65536)
                if not chunk:
                    break
                fo.write(chunk)
                n += len(chunk)
                st.update(n)
    else:
        # 打包：输出字节实时增长 / 输入总大小 -> 压缩估算%（tar 不报已消费输入）
        st = _Stage("pack", total=None, est=True)   # 先亮段（du 可能耗时）
        st.total = _dir_size(parent, task)
        st.update(0)
        tp = subprocess.Popen(["tar", "-czf", dest_file, "-C", parent, task],
                              stderr=subprocess.PIPE)
        while tp.poll() is None:
            try:
                st.update(os.path.getsize(dest_file))
            except OSError:
                pass
            time.sleep(0.4)
        if tp.returncode != 0:
            terr = tp.stderr.read().decode(errors="replace") if tp.stderr else ""
            try:
                os.remove(dest_file)   # 清半截目标文件
            except OSError:
                pass
            raise RuntimeError(f"打包失败: {terr.strip()[:300]}")
    ext = _fname_ext(fname)
    prefix = fname[:fname.rindex("-") + 1]
    mine = [x for x in os.listdir(d)
            if x.startswith(prefix) and x.endswith(ext)
            and len(x) > len(prefix) + 8 and x[len(prefix):len(prefix) + 8].isdigit()]
    for stale in sorted(mine)[:-ARCHIVE_KEEP]:
        try:
            os.remove(os.path.join(d, stale))
        except OSError:
            pass


def _ship_ssh(plan: dict, secrets, data_dir: str, node_name: str, owner: str,
              fname: str, mirror_dir: str) -> None:
    """SSH 通道：tar 管道直推远端（零本地写盘）；远端 mkdir/轮转走 ssh exec"""
    cfg = dict(plan["dest"].get("ssh") or {})
    key = cfg.get("key_path")
    if not key:
        raise RuntimeError("目的地（SSH 通道）仅支持密钥认证")
    user = cfg.get("user") or "root"
    attempts = []
    if cfg.get("primary_host"):
        attempts.append(("主", cfg["primary_host"], int(cfg.get("primary_port") or 22)))
    if cfg.get("backup_host"):
        attempts.append(("备", cfg["backup_host"], int(cfg.get("backup_port") or 22)))
    if not attempts:
        raise RuntimeError("目的地未配置地址")
    parent, task = os.path.dirname(mirror_dir), os.path.basename(mirror_dir)
    remote = f"{plan['archive_base'].rstrip('/')}/{node_name}/{owner}/{fname}"
    node = {"type": "ssh", "name": "__ship__", "ssh": cfg}
    acc = SshAccess(node, secrets, data_dir)
    q = shlex.quote
    acc._run("primary", f"mkdir -p {q(os.path.dirname(remote))}", timeout=60)
    known = os.path.join(data_dir, "known_hosts")
    errs = []
    for label, host, port in attempts:
        ssh_args = ["ssh", "-p", str(port), "-i", key, "-o", "BatchMode=yes",
                    "-o", f"UserKnownHostsFile={known}", "-o", "StrictHostKeyChecking=accept-new",
                    "-o", "ConnectTimeout=10", f"{user}@{host}", f"cat > {q(remote)}"]
        raw = fname.endswith((".sql", ".yml"))
        deadline = time.monotonic() + 3600
        if raw:
            # 原生 .sql/.yml 直传：总量=源文件大小 -> 精确%
            st = _Stage("ship", total=os.path.getsize(mirror_dir), est=False)
            sshp = subprocess.Popen(ssh_args, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            n = 0
            with open(mirror_dir, "rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    if time.monotonic() > deadline:
                        sshp.kill()
                        raise RuntimeError("推送超时(3600s)")
                    sshp.stdin.write(chunk)
                    n += len(chunk)
                    st.update(n)
            sshp.stdin.close()
            ssh_err = sshp.stderr.read().decode(errors="replace")
            sshp.wait(timeout=60)
            ssh_rc, tar_rc = sshp.returncode, 0
        else:
            # 打包+管道推送一体：输出字节泵计数 / 输入总大小 -> 估算%
            st = _Stage("ship", total=None, est=True)   # 先亮段，du 后补总量
            st.total = _dir_size(parent, task)
            st.update(0)
            tar = subprocess.Popen(["tar", "-czf", "-", "-C", parent, task],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            sshp = subprocess.Popen(ssh_args, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            n = 0
            while True:
                chunk = tar.stdout.read(65536)
                if not chunk:
                    break
                if time.monotonic() > deadline:
                    tar.kill()
                    sshp.kill()
                    raise RuntimeError("推送超时(3600s)")
                sshp.stdin.write(chunk)
                n += len(chunk)
                st.update(n)
            sshp.stdin.close()
            tar_rc = tar.wait(timeout=600)
            tar_err = tar.stderr.read().decode(errors="replace")
            ssh_err = sshp.stderr.read().decode(errors="replace")
            sshp.wait(timeout=60)
            ssh_rc = sshp.returncode
            if tar_rc != 0 and not ssh_err:
                ssh_err = tar_err
        if ssh_rc == 0 and tar_rc == 0:
            # 远端轮转：前缀/后缀从 fname 派生（dump = 容器名前缀 + .sql）
            ext = _fname_ext(fname)
            prefix = fname[:fname.rindex("-") + 1]
            rot = ("cd " + q(os.path.dirname(remote)) + " && "
                   "ls -1 " + q(prefix) + "*" + ext + " 2>/dev/null | sort | "
                   "sed -e '1," + str(ARCHIVE_KEEP) + "d' | "
                   "while read f; do rm -f \"$f\"; done")
            try:
                acc._run("primary", rot, timeout=60)
            except Exception:
                pass
            return
        errs.append(f"[{label} {host}:{port}] "
                    + targets._clean_rsync_err(ssh_err or f"ssh rc={ssh_rc} tar rc={tar_rc}")[:300])
    try:   # 失败即清半截文件（cat>已截断旧文件，留着只会被当成“存在”）
        acc._run("primary", f"rm -f {shlex.quote(remote)}", timeout=30)
    except Exception:
        pass
    msg = "管道推送失败: " + "；".join(errs)
    raise RuntimeError(msg + targets._hint(msg))


def _ship_rsync_ssh(plan: dict, secrets, data_dir: str, node_name: str,
                    owner: str, fname: str, mirror_dir: str) -> None:
    """rsync·SSH 通道：本地 tar 中转 + rsync --partial 推送（断点续传/校验，弱网友好）。
    硬依赖远端 rsync --server（探测握手已验；群晖默认拒绝 -> 选纯 SSH 通道）"""
    cfg = dict(plan["dest"].get("ssh") or {})
    key = cfg.get("key_path")
    if not key:
        raise RuntimeError("rsync·SSH 通道仅支持密钥认证")
    user = cfg.get("user") or "root"
    attempts = []
    if cfg.get("primary_host"):
        attempts.append(("主", cfg["primary_host"], int(cfg.get("primary_port") or 22)))
    if cfg.get("backup_host"):
        attempts.append(("备", cfg["backup_host"], int(cfg.get("backup_port") or 22)))
    if not attempts:
        raise RuntimeError("目的地未配置地址")
    parent, task = os.path.dirname(mirror_dir), os.path.basename(mirror_dir)
    remote = f"{plan['archive_base'].rstrip('/')}/{node_name}/{owner}/{fname}"
    node = {"type": "ssh", "name": "__ship__", "ssh": cfg}
    acc = SshAccess(node, secrets, data_dir)
    q = shlex.quote
    acc._run("primary", f"mkdir -p {q(os.path.dirname(remote))}", timeout=60)
    known = os.path.join(data_dir, "known_hosts")
    raw = fname.endswith((".sql", ".yml"))
    tmp_path = None
    if not raw:
        tmp_dir = os.path.join(MIRROR_DIR, ".tmp")
        os.makedirs(tmp_dir, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile(suffix=".tar.gz", dir=tmp_dir, delete=False)
        tmp_path = tmp.name
        tmp.close()
    try:
        if not raw:
            st = _Stage("pack", total=None, est=True)   # 先亮段，du 后补总量
            st.total = _dir_size(parent, task)
            st.update(0)
            tp = subprocess.Popen(["tar", "-czf", tmp_path, "-C", parent, task],
                                  stderr=subprocess.PIPE)
            while tp.poll() is None:
                try:
                    st.update(os.path.getsize(tmp_path))
                except OSError:
                    pass
                time.sleep(0.4)
            if tp.returncode != 0:
                terr = tp.stderr.read().decode(errors="replace") if tp.stderr else ""
                raise RuntimeError(f"打包失败: {terr.strip()[:300]}")
        src = mirror_dir if raw else tmp_path   # dump 直发原生 .sql，零临时
        errs = []
        for label, host, port in attempts:
            ssh_opts = (f"ssh -p {port} -i {key} -o BatchMode=yes "
                        f"-o UserKnownHostsFile={known} -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10")
            cmd = ["rsync", "-a", "--partial", "--info=progress2", "-e", ssh_opts,
                   src, f"{user}@{host}:{remote}"]
            st = _Stage("ship", total=(os.path.getsize(src) if raw else None), est=not raw)
            rr_rc, rr_err = _rsync_run_progress(cmd, st, 3600)
            if rr_rc == 0:
                ext = _fname_ext(fname)
                prefix = fname[:fname.rindex("-") + 1]
                rot = ("cd " + q(os.path.dirname(remote)) + " && "
                       "ls -1 " + q(prefix) + "*" + ext + " 2>/dev/null | sort | "
                       "sed -e '1," + str(ARCHIVE_KEEP) + "d' | while read f; do rm -f \"$f\"; done")
                try:
                    acc._run("primary", rot, timeout=60)
                except Exception:
                    pass
                return
            errs.append(f"[{label} {host}:{port}] "
                        + targets._clean_rsync_err(rr_err)[:300])
        msg = "rsync 推送失败: " + "；".join(errs)
        raise RuntimeError(msg + targets._hint(msg))
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _ship_daemon(plan: dict, secrets, node_name: str, owner: str,
                 fname: str, mirror_dir: str) -> None:
    """rsync 服务通道：rsync 不认 stdin（实测），临时 tar 中转，推完即删"""
    dest = plan["dest"]
    dcfg = dest.get("daemon") or {}
    host = dcfg.get("host") or ""
    port = dcfg.get("port") or "873"
    user = dcfg.get("user") or "root"
    module = str(dcfg.get("module") or "").strip("/")
    if not host or not module:
        raise RuntimeError("rsync 服务通道未配置地址/模块")
    env = dict(os.environ)
    ref = dest.get("password_ref")
    if ref:
        pw = secrets.get(ref)
        if pw:
            env["RSYNC_PASSWORD"] = pw
    root = f"rsync://{user}@{host}:{port}/{module}"
    rel_dir = f"{plan['archive_base'].strip('/')}/{node_name}/{owner}"
    rel_file = f"{rel_dir}/{fname}"
    targets._daemon_ensure(env, root, rel_dir)
    parent, task = os.path.dirname(mirror_dir), os.path.basename(mirror_dir)
    if fname.endswith((".sql", ".yml")):
        # dump/yml 原生直推：总量=源大小 -> 精确%
        st = _Stage("ship", total=os.path.getsize(mirror_dir), est=False)
        rc, err = _rsync_run_progress(
            ["rsync", *targets.DAEMON_FLAGS, "--info=progress2", mirror_dir, f"{root}/{rel_file}"],
            st, 3600, env=env)
        if rc != 0:
            msg = f"rsync(daemon) 推送失败: {err.strip()[:300]}"
            raise RuntimeError(msg + targets._hint(msg))
        return
    # 临时 tar 落 mirror 卷内（机械盘）：/tmp 与 /opt 其余路径都在容器可写层（系统盘 SSD）
    tmp_dir = os.path.join(MIRROR_DIR, ".tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(suffix=".tar.gz", dir=tmp_dir, delete=False)
    tmp_path = tmp.name
    tmp.close()
    try:
        st = _Stage("pack", total=None, est=True)   # 先亮段，du 后补总量
        st.total = _dir_size(parent, task)
        st.update(0)
        tp = subprocess.Popen(["tar", "-czf", tmp_path, "-C", parent, task],
                              stderr=subprocess.PIPE)
        while tp.poll() is None:
            try:
                st.update(os.path.getsize(tmp_path))
            except OSError:
                pass
            time.sleep(0.4)
        if tp.returncode != 0:
            terr = tp.stderr.read().decode(errors="replace") if tp.stderr else ""
            raise RuntimeError(f"打包失败: {terr.strip()[:300]}")
        st = _Stage("ship", est=False)   # rsync 总量自己报 -> 精确%
        rc, err = _rsync_run_progress(
            ["rsync", *targets.DAEMON_FLAGS, "--info=progress2", tmp_path, f"{root}/{rel_file}"],
            st, 3600, env=env)
        if rc != 0:
            msg = f"rsync(daemon) 推送失败: {err.strip()[:300]}"
            raise RuntimeError(msg + targets._hint(msg))
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _archive_size(plan: dict, secrets, data_dir: str, node_name: str, owner: str,
                  fname: str | None = None, prefix: str | None = None) -> int | None:
    """取指定存档的字节数（不存在/不可达 -> None）。fname 精确匹配；prefix 供旧状态
    （无文件名记录）按前缀探测存在性。
    完整性校验的核心：跳过前比对远端实际大小 == 发运成功时记录的大小 ——
    中断的半截文件、被破坏的文件在此现形，随即触发补传，无需任何“跳过计数”。"""
    def pick(rows):
        for n, sz in rows:
            if fname and n == fname:
                return sz
            if not fname and prefix and n.startswith(prefix):
                return sz
        return None

    if plan["mode"] == "local":
        d = os.path.join(plan["archive"], node_name, owner)
        try:
            rows = []
            for n in os.listdir(d):
                if n.endswith((".tar.gz", ".sql", ".yml")):
                    try:
                        rows.append((n, os.path.getsize(os.path.join(d, n))))
                    except OSError:
                        continue
            return pick(rows)
        except OSError:
            return None
    dest = plan["dest"]
    if dest.get("transport") == "daemon" or dest.get("daemon"):
        dcfg = dest.get("daemon") or {}
        host, port = dcfg.get("host") or "", dcfg.get("port") or "873"
        user, module = dcfg.get("user") or "root", str(dcfg.get("module") or "").strip("/")
        if not host or not module:
            return None
        env = dict(os.environ)
        ref = dest.get("password_ref")
        if ref:
            pw = secrets.get(ref)
            if pw:
                env["RSYNC_PASSWORD"] = pw
        root = f"rsync://{user}@{host}:{port}/{module}"
        rel_dir = f"{plan['archive_base'].strip('/')}/{node_name}/{owner}"
        r = subprocess.run(["rsync", "--list-only", f"{root}/{rel_dir}/"],
                           capture_output=True, text=True, timeout=60, env=env)
        if r.returncode != 0:
            return None
        rows = []
        for ln in r.stdout.splitlines():
            parts = ln.split()
            if len(parts) >= 2 and parts[-1].endswith((".tar.gz", ".sql", ".yml")):
                try:
                    rows.append((parts[-1], int(parts[1].replace(",", ""))))
                except ValueError:
                    rows.append((parts[-1], -1))
        return pick(rows)
    # 纯 SSH / RSYNC over SSH 通道
    rel_dir = f"{plan['archive_base'].rstrip('/')}/{node_name}/{owner}"
    cfg = dict(dest.get("ssh") or {})
    if not cfg.get("primary_host"):
        return None
    acc = SshAccess({"type": "ssh", "name": "__chk__", "ssh": cfg}, secrets, data_dir)
    try:
        out = acc._run("primary", f"ls -la {shlex.quote(rel_dir)}/ 2>/dev/null", timeout=30)
    except Exception:
        return None
    rows = []
    for ln in out.splitlines():
        parts = ln.split()
        if len(parts) >= 5 and parts[-1].endswith((".tar.gz", ".sql", ".yml")):
            try:
                rows.append((parts[-1], int(parts[4])))
            except ValueError:
                rows.append((parts[-1], -1))
    return pick(rows)


def _ls_size(line: str, col: int) -> int | None:
    """从 ls -la / rsync --list-only 行里取大小列（rsync 带千分位逗号）"""
    parts = line.split()
    if len(parts) <= col:
        return None
    try:
        return int(parts[col].replace(",", ""))
    except ValueError:
        return None


def archive_owner_files(plan: dict, secrets, data_dir: str, node_name: str, owner: str) -> list:
    """列某 owner 目录下的历史存档（.tar.gz/.sql，倒序=时间序），带文件大小"""
    if plan["mode"] == "local":
        d = os.path.join(plan["archive"], node_name, owner)
        try:
            out = []
            for x in os.listdir(d):
                if x.endswith((".tar.gz", ".sql", ".yml")):
                    try:
                        sz = os.stat(os.path.join(d, x)).st_size
                    except OSError:
                        sz = None
                    out.append({"name": x, "size": sz})
        except OSError:
            return []
        return sorted(out, key=lambda r: r["name"], reverse=True)
    else:
        dest = plan["dest"]
        if dest.get("transport") == "daemon" or dest.get("daemon"):
            rel_dir = f"{plan['archive_base'].strip('/')}/{node_name}/{owner}"   # 模块内相对路径
            dcfg = dest.get("daemon") or {}
            host, port = dcfg.get("host") or "", dcfg.get("port") or "873"
            user, module = dcfg.get("user") or "root", str(dcfg.get("module") or "").strip("/")
            if not host or not module:
                return []
            env = dict(os.environ)
            ref = dest.get("password_ref")
            if ref:
                pw = secrets.get(ref)
                if pw:
                    env["RSYNC_PASSWORD"] = pw
            root = f"rsync://{user}@{host}:{port}/{module}"
            r = subprocess.run(["rsync", "--list-only", f"{root}/{rel_dir}/"],
                               capture_output=True, text=True, timeout=60, env=env)
            if r.returncode != 0:
                return []
            # rsync 列表行: perms size date time name（size 带千分位逗号）
            names = [{"name": ln.split()[-1], "size": _ls_size(ln, 1)}
                     for ln in r.stdout.splitlines()
                     if ln.split() and ln.split()[-1].endswith((".tar.gz", ".sql", ".yml"))]
        else:
            rel_dir = f"{plan['archive_base'].rstrip('/')}/{node_name}/{owner}"   # exec 绝对路径
            cfg = dict(dest.get("ssh") or {})
            if not cfg.get("primary_host"):
                return []
            acc = SshAccess({"type": "ssh", "name": "__hist__", "ssh": cfg}, secrets, data_dir)
            try:
                out = acc._run("primary", f"ls -la {shlex.quote(rel_dir)}/ 2>/dev/null", timeout=30)
            except Exception:
                return []
            # ls -la 行: perms links owner group size date time name
            names = [{"name": ln.split()[-1], "size": _ls_size(ln, 4)}
                     for ln in out.splitlines()
                     if ln.split() and ln.split()[-1].endswith((".tar.gz", ".sql", ".yml"))]
    seen, res = set(), []
    for r in names:                       # 按名去重保序（倒序）
        if r["name"] not in seen:
            seen.add(r["name"])
            res.append(r)
    return res


def prune_archives(plan: dict, secrets, data_dir: str, days: int) -> dict:
    """按保留天数清理过期存档（真实删除）。返回 {supported, removed}。
    铁律：每个任务目录的【最新一份】永不删除 —— 即使它也超龄，
    否则"长期无变化的任务"会出现【删除后到下次打包前】的无备份真空窗口
    （mirror 未变时最新一份的内容即当前态，时间戳旧但内容正确）。
    - 本地：按目录分组，mtime 降序保留首份，其余超龄删
    - SSH 通道：find 取超龄候选，逐个对照所在目录最新一份，非最新才删
    - rsync 服务：协议无删除能力 -> 如实返回不支持
    """
    if not days or days <= 0:
        return {"supported": True, "removed": 0}
    if plan["mode"] == "local":
        root = plan["archive"]
        cutoff = time.time() - days * 86400
        removed = 0
        by_dir = {}
        for dp, _dn, fn in os.walk(root):
            files = [f for f in fn if f.endswith((".tar.gz", ".sql", ".yml"))]
            if not files:
                continue
            rows = []
            for f in files:
                fp = os.path.join(dp, f)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                rows.append((st.st_mtime, fp))
            rows.sort(reverse=True)            # 最新在前
            for mtime, fp in rows[1:]:         # 首份（最新）永不删
                if mtime < cutoff:
                    try:
                        os.remove(fp)
                        removed += 1
                    except OSError:
                        pass
        return {"supported": True, "removed": removed}
    dest = plan["dest"]
    if dest.get("transport") == "daemon" or dest.get("daemon"):
        return {"supported": False, "removed": 0}
    cfg = dict(dest.get("ssh") or {})
    if not cfg.get("primary_host"):
        return {"supported": False, "removed": 0}
    acc = SshAccess({"type": "ssh", "name": "__prune__", "ssh": cfg}, secrets, data_dir)
    base = plan["archive_base"].rstrip("/")
    n = max(int(days) - 1, 0)   # find -mtime +N = 超过 N+1 整天
    cmd = (
        f"cd {shlex.quote(base)} 2>/dev/null || exit0; "
        "find . -maxdepth3 -type f \\( -name '*.tar.gz' -o -name '*.sql' \\) "
        f"-mtime +{n} 2>/dev/null | while read f; do "
        'd=$(dirname "$f"); '
        'newest=$(ls -1t "$d"/*.tar.gz "$d"/*.sql 2>/dev/null | head -1); '
        '[ "$f" = "$newest" ] && continue; '      # 最新一份永不删
        'rm -f "$f" && echo "$f"; '
        "done"
    )
    try:
        out = acc._run("primary", cmd, timeout=180)
    except Exception:
        return {"supported": True, "removed": 0}   # 清理失败不阻断任务，下次运行再试
    return {"supported": True,
            "removed": len([l for l in (out or "").splitlines() if l.strip()])}


def prune_unselected_mirror(store) -> int:
    """感知“已取消选择”，删除其 mirror 数据（/opt/mirror 完全引擎自有）。
    触发点：保存选择时（该节点权威、立即生效）+ 全量跑收尾（跨节点/已删节点兜底）。
    护栏：只动 mirror 下一层任务条目、跳过点文件；全局选择为空视为误操作不清理；
    目的地 archive 不在此列（历史归保留策略管）。返回删除条目数。"""
    sel_map, total = {}, 0
    for n in store.list_nodes():
        sel = {k for k, v in (store.get_selection(n["id"]) or {}).items() if v}
        sel_map[n["name"]] = sel
        total += len(sel)
    if total == 0:
        return 0
    try:
        entries = os.listdir(MIRROR_DIR)
    except OSError:
        return 0
    st = _ship_state()
    state_dirty = False
    removed = 0
    for name in entries:
        if name.startswith("."):          # .dkeeper_shipped.json / .tmp 等引擎自身文件
            continue
        p = os.path.join(MIRROR_DIR, name)
        if not os.path.isdir(p):
            continue
        want = sel_map.get(name)
        if want is None:                  # 节点已删除 -> 整节点目录陈旧
            shutil.rmtree(p, ignore_errors=True)
            for k in [k for k in st if k.startswith(name + "/")]:
                st.pop(k)
                state_dirty = True
            continue
        try:
            children = os.listdir(p)
        except OSError:
            continue
        for task in children:
            if task in want:
                continue
            fp = os.path.join(p, task)
            try:
                if os.path.isdir(fp):
                    shutil.rmtree(fp, ignore_errors=True)
                else:
                    os.remove(fp)
                removed += 1
            except OSError:
                continue
            k = f"{name}/{task}"
            if k in st:
                st.pop(k)
                state_dirty = True
    if state_dirty:
        _ship_state_save(st)
    return removed


def _fmt_dur(sec: float) -> str:
    """耗时人读化：45s / 2m35s / 2h5m / 3d4h"""
    sec = max(0, int(round(float(sec or 0))))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m{s}s" if s else f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h{m}m" if m else f"{h}h"
    d, h = divmod(h, 24)
    return f"{d}d{h}h" if h else f"{d}d"


def _fname_ext(fname: str) -> str:
    if fname.endswith(".yml"):
        return ".yml"
    if fname.endswith((".sql", ".yml")):
        return ".sql"
    return ".tar.gz"


def _sanitize(task: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in task)


# ----------------------------- 主流程 -----------------------------
async def run_backup(store, secrets, data_dir: str, node_id: str | None = None,
                     tasks: list | None = None, job: dict | None = None,
                     source: str = "手动", label: str | None = None,
                     endpoint_id: int | None = None) -> dict:
    t0 = time.time()
    dest = store.get_destination()
    if not dest:
        raise ValueError("尚未配置备份目的地")
    plan = _resolve_plan(dest, secrets, data_dir)
    os.makedirs(MIRROR_DIR, exist_ok=True)
    if plan["mode"] == "local":
        os.makedirs(plan["archive"], exist_ok=True)

    # 发起行：与收尾“执行完成”配对 —— 有发起、无收尾 = 意外退出（日志页按 code 对账）
    _sch = "sch" if source == "计划" else "man"
    if node_id is None and tasks is None:
        logs.log("info", "backup", f"执行开始（全量·{source}）",
                 code=f"run_start_full_{_sch}")
    else:
        _n = store.get_node(node_id) if node_id else None
        _nn, _nt = (_n or {}).get("name") or node_id or "?", len(tasks or [])
        if label:
            logs.log("info", "backup", f"执行开始（单组·{label} · {_nn} {_nt}个任务·{source}）",
                     code=f"run_start_group_{_sch}",
                     args={"group": label, "node": _nn, "n": _nt})
        else:
            logs.log("info", "backup", f"执行开始（范围·{_nn} {_nt}个任务·{source}）",
                     code=f"run_start_scoped_{_sch}", args={"node": _nn, "n": _nt})

    nodes = [store.get_node(node_id)] if node_id else store.list_nodes()
    results = []

    def _emit(res: dict, node_name: str) -> None:
        # 任务一结束立即记账（不等整轮）：状态绑定在任务上，中止/崩溃也保留已完成项
        res.setdefault("at", datetime.now().astimezone().isoformat(timespec="seconds"))
        res.setdefault("node", node_name)
        results.append(res)
        try:
            store.record_task_status(node_name, res)
        except Exception:
            pass   # 状态账本写失败绝不影响备份业务

    ship_state = _ship_state()
    total = 0
    if job is not None:
        for n in nodes:
            if not n:
                continue
            if tasks is not None and node_id is not None:
                total += len(tasks)
            else:
                total += sum(1 for v in (store.get_selection(n["id"]) or {}).values() if v)
        job["total"] = total
        job["results"] = results

    for node in nodes:
        if not node:
            continue
        sel = {k for k, v in (store.get_selection(node["id"]) or {}).items() if v}
        if tasks is not None and node_id is not None:
            sel = {t for t in tasks}
        if not sel:
            continue
        if job is not None and job.get("cancel"):
            job["canceled"] = True
            break
        if job is not None:
            job["current"] = f'{node["name"]} …'
        _n0 = len(results)   # 本节点结果水位（收尾时统一标注来源+类型）
        try:
            access = make_access(node, secrets, data_dir)
        except AccessError as e:
            for t in sorted(sel):
                _emit({"task": t, "status": "fail", "error": f"[{e.kind}] {e}"}, node["name"])
            continue
        # Portainer 多端点：运行用“本次浏览选中的端点”，否则节点默认，最后才落到第一个端点
        # （否则浏览看 A 端点、跑却打到 B 端点，任务全部 no_source）
        if endpoint_id is not None and hasattr(access, "endpoint_id"):
            access.endpoint_id = endpoint_id
        try:
            data = await access.fetch()
        except AccessError as e:
            for t in sorted(sel):
                _emit({"task": t, "status": "fail", "error": f"[{e.kind}] {e}"}, node["name"])
            continue
        an = discovery.analyze(data["containers"], data["volumes"], include_stopped=False)
        task_map = {}
        for c in an["containers"]:
            owner = c.get("stack") or c["name"]
            for m in c.get("mounts", []):
                task_map[m["task_name"]] = {"type": "mount", "container": c["name"],
                                            "dest": m["dest"], "source": m.get("source"),
                                            "kind": m.get("kind"), "owner": owner}
            if c.get("db_engine"):
                task_map[f'{c.get("stack") or c["name"]}-dump.sql'] = {
                    "type": "dump", "owner": owner,
                    "container": c["name"], "engine": c.get("db_engine"),
                }
        for st in an.get("stacks", []):
            task_map[st["name"] + "-compose.yml"] = {"type": "compose", "owner": st["name"]}
        for o in an.get("orphans", []):
            task_map[o["name"]] = {"type": "orphan", "owner": "misc"}
        # 展示类型：标签取代 archive（内部管道概念，用户不感知）
        dtype_by_task = {}
        for _t, _i in task_map.items():
            _ty = _i.get("type")
            if _ty == "mount":
                dtype_by_task[_t] = "volume" if _i.get("kind") == "volume" else "folder"
            elif _ty in ("compose", "dump"):
                dtype_by_task[_t] = _ty

        is_ssh = node.get("type") == "ssh"
        for task in sorted(sel):
            if job is not None and job.get("cancel"):
                job["canceled"] = True
                break
            if job is not None:
                job["current"] = f'{node["name"]} / {task}'
                job["stage"] = None
                # 实时列表立刻带源名+类型：本节点此前结果增量标注（同一事件循环内完成，轮询看不到空窗）
                for _r in results[_n0:]:
                    _r.setdefault("node", node["name"])
                    _dt = dtype_by_task.get(_r.get("task"))
                    if _dt:
                        _r.setdefault("type", _dt)
            info = task_map.get(task)
            if info is None:
                _emit({"task": task, "status": "skip",
                       "error": "不在当前源数据中（容器已停止或已删除）", "code": "no_source"}, node["name"])
                continue
            if info["type"] == "orphan":
                _emit({"task": task, "status": "skip",
                       "error": "孤儿卷备份下一轮接入", "code": "orphan_next"}, node["name"])
                continue
            if info["type"] == "dump" and info.get("engine") not in ("mysql", "mariadb", "postgres"):
                _emit({"task": task, "status": "skip",
                       "error": f"{info.get('engine') or '未知'} 引擎的 dump 下一轮接入"
                                "（当前支持 mysql / mariadb / postgres）",
                       "code": "dump_next",
                       "args": {"engine": info.get("engine") or "?"}}, node["name"])
                continue
            if info["type"] == "compose" and node.get("type") == "socket":
                _emit({"task": task, "status": "skip",
                       "error": "socket 源无法读取宿主 compose 文件（改用 Portainer 或 SSH 源）"}, node["name"])
                continue
            owner = info.get("owner") or "misc"
            is_dump = info["type"] == "dump"
            is_yaml = info["type"] == "compose"
            # dump 存档以 DB 容器名（bookstack-db-1-<ts>.sql）；yaml 以 Stack 名（mystack-<ts>.yml）
            if is_dump:
                safe = _sanitize(info.get("container") or task)
            elif is_yaml:
                safe = _sanitize(info.get("owner") or task)
            else:
                safe = _sanitize(task)
            ext = ".sql" if is_dump else (".yml" if is_yaml else ".tar.gz")
            mirror_dir = os.path.join(MIRROR_DIR, node["name"], task)
            try:
                # ---- 第一段：源 → 本地 mirror ----
                if info["type"] == "compose":
                    await _update_compose_mirror(access, node, info.get("owner") or "", mirror_dir)
                elif info["type"] == "dump":
                    _rec0 = ship_state.get(f'{node["name"]}/{task}')
                    _prev = _rec0.get("size") if isinstance(_rec0, dict) else None
                    await _update_dump_mirror(access, node, info, mirror_dir, prev_size=_prev)
                elif is_ssh:
                    # discovery 的 mount source 即完整宿主路径（volume = /var/lib/docker/volumes/<名>/_data，
                    # bind = 宿主目录）——绝不能再拼前缀，否则路径翻倍
                    remote = info["source"]
                    if not remote:
                        raise RuntimeError("无法解析源路径")
                    os.makedirs(mirror_dir, exist_ok=True)
                    await asyncio.to_thread(_ssh_rsync_pull, node, data_dir, remote, mirror_dir)
                else:
                    await _extract_streaming(access, info["container"], info["dest"], mirror_dir)

                # ---- 第二段：mirror 变了吗？没变 -> 打包与传输整个跳过 ----
                sig = _mirror_sig(mirror_dir)
                sig_key = f"{node['name']}/{task}"
                note = None
                rec = ship_state.get(sig_key)
                same_sig = (rec.get("sig") == sig) if isinstance(rec, dict) else (rec == sig)
                if same_sig:
                    # 完整性校验：签名一致还不够 —— 远端文件必须与发运记录的【字节数】一致
                    # （中断的半截文件、被破坏的文件在此现形 -> 立即补传，无需跳过计数）
                    fname_rec = rec.get("fname") if isinstance(rec, dict) else None
                    sz = _archive_size(plan, secrets, data_dir, node["name"], owner,
                                       fname=fname_rec, prefix=(None if fname_rec else safe + "-"))
                    if isinstance(rec, dict) and rec.get("size") is not None:
                        intact = (sz == rec["size"])
                    else:
                        intact = sz is not None   # 旧格式记录无大小：退回存在性判断
                    if intact:
                        # 健康态：镜像最新 + 远端存档完整 -> 视为正常（绿）
                        _emit({"task": task, "status": "skip", "up_to_date": True,
                               "error": "mirror 无变化，远端存档仍在（跳过）", "code": "uptodate"}, node["name"])
                        continue
                    note = "mirror 无变化，但远端存档缺失或与发运记录不符（中断/损坏），已补传"

                # ---- 第三段：本地打包 tar.gz -> 送 archive ----
                ts = datetime.now().strftime("%Y%m%dT%H%M%S")
                fname = f"{safe}-{ts}{ext}"
                if plan["mode"] == "local":
                    await asyncio.to_thread(_ship_local, plan, node["name"], owner, fname, mirror_dir)
                elif plan["dest"].get("transport") == "rsync_ssh":
                    await asyncio.to_thread(_ship_rsync_ssh, plan, secrets, data_dir,
                                            node["name"], owner, fname, mirror_dir)
                elif plan["dest"].get("transport") == "daemon" or plan["dest"].get("daemon"):
                    await asyncio.to_thread(_ship_daemon, plan, secrets, node["name"], owner, fname, mirror_dir)
                else:
                    await asyncio.to_thread(_ship_ssh, plan, secrets, data_dir,
                                            node["name"], owner, fname, mirror_dir)
                _sz = _archive_size(plan, secrets, data_dir, node["name"], owner, fname=fname)
                ship_state[sig_key] = {"sig": sig, "fname": fname, "size": _sz}
                _ship_state_save(ship_state)
                _emit({"task": task, "status": "ok", "plane": "archive", "file": fname,
                       **({"note": note, "code": "repaired"} if note else {})}, node["name"])
            except AccessError as e:
                _emit({"task": task, "status": "fail", "error": f"[{e.kind}] {e}"}, node["name"])
            except Exception as e:
                _emit({"task": task, "status": "fail", "error": str(e)[:300]}, node["name"])

        # 本节点结果统一标注：来源节点 + 任务类型
        for r in results[_n0:]:
            r.setdefault("node", node["name"])
            _dt = dtype_by_task.get(r["task"])
            if _dt:
                r.setdefault("type", _dt)

    # 保留时间：按配置天数真实清理过期存档（0/未配置 = 不清理）
    pruned = {"supported": True, "removed": 0}
    try:
        _raw_ret = (store.get_plan() or {}).get("retention_days")
        ret_days = 90 if _raw_ret is None else int(_raw_ret or 0)   # 默认90天；显式0=关闭
    except Exception:
        ret_days = 90
    if ret_days > 0:
        try:
            pruned = prune_archives(plan, secrets, data_dir, ret_days)
        except Exception:
            pruned = {"supported": True, "removed": 0}
    # 全量收尾兜底：清理已取消选择/已删节点的 mirror（选择保存时已即时清过，这里跨节点补漏）
    mirror_pruned = 0
    if node_id is None and tasks is None:
        try:
            mirror_pruned = prune_unselected_mirror(store)
            if mirror_pruned:
                logs.log("info", "backup", f"全量收尾：清理取消任务的 mirror 数据 {mirror_pruned} 项",
                         code="mirror_pruned_full", args={"n": mirror_pruned})
        except Exception:
            mirror_pruned = 0
    ok = sum(1 for r in results if r["status"] == "ok")
    fail = sum(1 for r in results if r["status"] == "fail")
    skip = sum(1 for r in results if r["status"] == "skip")
    rec = {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "ok": ok, "fail": fail, "skip": skip,
        "duration_s": round(time.time() - t0, 1),
        "canceled": bool(job and job.get("canceled")),
        # 手动终止时：计划内但未执行的任务数（已备份进度仍完整保留在本条记录里）
        "not_run": (max(0, total - len(results)) if (job and job.get("canceled")) else 0),
        "pruned": pruned,
        "mirror_pruned": mirror_pruned,
        "results": results,
    }
    if label:
        rec["label"] = label   # 单组备份：通知/报告里标明是哪一组
    # 结构化日志：完成摘要 + 逐条失败（写失败静默，绝不影响业务）
    lvl = "error" if fail else ("warn" if rec.get("canceled") else "info")
    _extra = (f" ·清理过期{pruned.get('removed', 0)}个" if pruned.get("removed") else "")
    _cancel = (f" ·手动终止 未执行{rec['not_run']}项" if rec.get("canceled") else "")
    logs.log(lvl, "backup",
             f"执行完成 成功{ok} 失败{fail} 跳过{skip} 耗时{_fmt_dur(rec['duration_s'])}"
             + _cancel + _extra,
             code="run_done_canceled" if rec.get("canceled") else "run_done",
             args={"ok": ok, "fail": fail, "skip": skip,
                   "dur": _fmt_dur(rec["duration_s"]),
                   **({"notrun": rec["not_run"]} if rec.get("canceled") else {})})
    for r in results:
        if r.get("status") == "fail":
            logs.log("error", "backup", f'{r.get("task")}: {str(r.get("error") or "")[:160]}')
    if node_id is None and tasks is None:
        store.set_plan_last_run(rec)
    else:
        # 单组/单任务手动执行：记录单独保留（计划页显示在完整报告上方），不覆盖 last_run
        store.set_plan_last_manual(rec)
    # 通知：全量完成 / 单组手动备份 / 任何一次手动终止，都应发出（终止需让人知道停了；
    # 接口直接调用的范围测试不带 label，仍保持“不打扰”）
    if (node_id is None and tasks is None) or rec.get("canceled") or label:
        try:
            from . import notify as notify_mod
            notify_mod.send_run(store, secrets, rec)
        except Exception:
            pass
    return rec
