# 备份目的地探测（配置层，设计文档 §3）
# - local_path : 容器内可见路径（宿主 bind 进来的），直接检查
# - local_mount: 容器自连 CIFS/NFS，探测期挂载-检查-即卸（运行期活动计数生命周期属 M5）
# - rsync      : 双通道 —— ssh（复用 SshAccess）或 rsync 服务/daemon（rsync://user@host:port/module）
# 哨兵 .backup_target_id：目标身份凭证，首次使用显式初始化，防"挂错目标被镜像同步抹掉"
import os
import shlex
import subprocess
import tempfile
import uuid

SENTINEL = ".backup_target_id"

# 群晖 rsync 模块禁止 chmod（-a 的权限位会 Operation not permitted -> code23）：
# daemon 通道统一用"不碰权限/属主/时间"的标志
DAEMON_FLAGS = ["--no-perms", "--no-times", "--no-owner", "--no-group"]

_RS_NOISE = ("post-quantum", "store now, decrypt later", "server may need to be upgraded",
             "WARNING: connection is not using")


def _clean_rsync_err(text) -> str:
    """剔除 ssh 后量子加密 WARNING 噪音，保留真实错误（否则300字预算全被它吃掉）"""
    lines = [l.strip() for l in (text or "").splitlines()
             if l.strip() and not any(n in l for n in _RS_NOISE)]
    return " ".join(lines) or (text or "").strip()


def _hint(msg: str) -> str:
    """把已确诊的故障模式转成可操作提示"""
    low = msg.lower()
    if "disabled/expired" in low:
        return "；→ 群晖 rsync 账号策略：需在「控制面板→文件服务→rsync」绑定 rsync 账号与专用密码（root 不可绑定）；或改用「rsync 服务」通道"
    if "auth failed on module" in low:
        return "；→ daemon 模块拒绝写入：检查模块密码与写权限"
    return ""


def _rsync_version() -> str | None:
    try:
        r = subprocess.run(["rsync", "--version"], capture_output=True, text=True, timeout=5)
        return r.stdout.splitlines()[0] if r.returncode == 0 else None
    except Exception:
        return None


def _path_checks(path: str, init: bool) -> dict:
    """对一个容器内可见路径做：可达 / 哨兵 / 写探针 / rsync 检查"""
    checks, errors = {}, []
    if not path or not path.startswith("/") or ".." in path:
        return {"ok": False, "checks": checks, "errors": ["路径必须是容器内绝对路径"]}
    if not os.path.isdir(path):
        return {"ok": False, "checks": {"reach": False},
                "errors": ["路径不存在（宿主需先挂载该目录，或路径有误）"]}
    checks["reach"] = True
    sentinel_file = os.path.join(path, SENTINEL)
    if os.path.exists(sentinel_file):
        try:
            checks["sentinel"] = (open(sentinel_file, encoding="utf-8").read().strip() or "?")[:16]
        except Exception:
            checks["sentinel"] = "?"
    else:
        checks["sentinel"] = None
    probe_file = os.path.join(path, f".dkeeper_probe_{os.getpid()}")
    try:
        with open(probe_file, "w", encoding="utf-8") as f:
            f.write("ok")
        os.unlink(probe_file)
        checks["write"] = True
    except Exception as e:
        checks["write"] = False
        errors.append(f"写探针失败: {e}")
    checks["rsync"] = _rsync_version()
    if not checks["rsync"]:
        errors.append("本机 rsync 不可用")
    if init and checks["sentinel"] is None and checks.get("write"):
        sid = uuid.uuid4().hex
        with open(sentinel_file, "w", encoding="utf-8") as f:
            f.write(sid)
        checks["sentinel"] = sid[:16]
        checks["initialized"] = True
    return {"ok": not errors, "checks": checks, "errors": errors}


def _mounted_source(path: str) -> str | None:
    """返回挂载点上的源（如 //host/share），未挂载返回 None"""
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == path:
                    return parts[0]
    except OSError:
        pass
    return None


def _probe_local_mount(dest: dict, init: bool, keep_mounted: bool = False) -> dict:
    fstype = (dest.get("fstype") or "cifs").lower()
    remote = (dest.get("remote") or "").strip()
    # 挂载点固定：表单 payload 不再携带 path，缺省即 /mnt/remote
    path = (dest.get("path") or "/mnt/remote").strip().rstrip("/") or "/mnt/remote"
    if not remote:
        return {"ok": False, "checks": {}, "errors": ["未填写远程地址"]}
    if not path.startswith("/") or ".." in path:
        return {"ok": False, "checks": {}, "errors": ["挂载路径必须是容器内绝对路径"]}
    os.makedirs(path, exist_ok=True)
    cur = _mounted_source(path)
    if cur is not None:
        if cur == remote:
            # 幂等：同源已挂载 -> 直接检查，不重复挂载也不卸载
            res = _path_checks(path, init)
            res["checks"]["mount"] = True
            return res
        # 同路径挂着别的源：先卸旧（建立连接时换目标的场景）
        subprocess.run(["umount", path], capture_output=True, timeout=15)
        if _mounted_source(path) is not None:
            return {"ok": False, "checks": {"mount": False},
                    "errors": [f"路径已被 {cur} 挂载且无法卸载"]}
    tmp_files, mounted = [], False
    try:
        if fstype == "cifs":
            cred = f"/dev/shm/dk_creds_{os.getpid()}"
            with open(cred, "w", encoding="utf-8") as f:
                f.write(f"username={dest.get('username') or ''}\n")
                f.write(f"password={dest.get('password') or ''}\n")
            os.chmod(cred, 0o600)
            tmp_files.append(cred)
            opts = ["-o", f"credentials={cred},vers=3.0,uid=0,gid=0"]
        else:
            opts = ["-o", "soft,timeo=15,retrans=2"]
        r = subprocess.run(["mount", "-t", fstype, remote, path, *opts],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip()
            hint = ""
            low = err.lower()
            # 分层判定：网络不通 > 服务端认证 > 容器挂载权限（AppArmor/SYS_ADMIN）
            if ("host is down" in low or "connection refused" in low or "timed out" in low
                    or "no route" in low or "network is unreachable" in low):
                hint = "（地址/端口不通）"
            elif "mount error" in low or "authentication" in low or "password" in low or "logon" in low:
                hint = "（凭据或地址有误）"     # 内核已到 SMB 认证层（mount error(13) 等）
            elif "capability" in low or "permission denied" in low:
                # mount.cifs 的 capability 警告 + Permission denied 且无内核 mount error
                # = mount 系统调用被 docker-default AppArmor 拦截
                hint = "（容器缺挂载权限：需 SYS_ADMIN + DAC_READ_SEARCH + apparmor=unconfined）"
            elif "operation not permitted" in low:
                hint = "（可能缺少 SYS_ADMIN 能力）"
            return {"ok": False, "checks": {"mount": False},
                    "errors": [f"挂载失败{hint}: {err[:300]}"]}
        mounted = True
        res = _path_checks(path, init)
        res["checks"]["mount"] = True
        return res
    except subprocess.TimeoutExpired:
        return {"ok": False, "checks": {"mount": False}, "errors": ["挂载超时（30s）"]}
    finally:
        for f in tmp_files:
            try:
                os.unlink(f)
            except OSError:
                pass
        if mounted and not keep_mounted:
            # 测试探测：即用即卸；「建立连接」(keep_mounted) 保持挂载供路径浏览
            subprocess.run(["umount", path], capture_output=True, timeout=15)


def _probe_rsync_ssh(dest: dict, secrets, data_dir: str, init: bool,
                     connect_only: bool = False) -> dict:
    from .transports import AccessError, SshAccess

    ssh = dict(dest.get("ssh") or {})
    temp_refs = []
    try:
        # 表单里的明文密码/私钥：先加密进 secret store（探测结束即删）
        if ssh.get("password") and not ssh.get("password_ref"):
            ref = secrets.put(str(ssh["password"]))
            ssh["password_ref"] = ref
            temp_refs.append(ref)
        if ssh.get("key_paste") and not ssh.get("key_paste_ref"):
            ref = secrets.put(str(ssh["key_paste"]))
            ssh["key_paste_ref"] = ref
            temp_refs.append(ref)
        node = {"type": "ssh", "name": "__dest_probe__", "ssh": ssh}
        access = SshAccess(node, secrets, data_dir)
        path_name = "primary"
        checks, errors = {}, []

        try:
            # 引擎 v2：ssh 通道对远端只做 exec（mkdir/cat/轮转），无需远端 rsync —— 只验通道活性
            access._run(path_name, "echo dk_ok", timeout=15)
            checks["reach"] = True
        except AccessError as e:
            return {"ok": False, "checks": checks, "errors": [f"[{e.kind}] {e}"]}
        if dest.get("transport") == "rsync_ssh":
            # rsync·SSH 通道：推送依赖远端 rsync --server —— 握手当场验证（群晖默认拒绝会在此暴露）
            try:
                out = access._run(path_name, "rsync --version", timeout=20)
                checks["rsync"] = out.splitlines()[0] if out.strip() else None
                if not checks["rsync"]:
                    errors.append("目标端 rsync 不可用")
            except AccessError as e:
                return {"ok": False, "checks": checks, "errors": [f"[{e.kind}] {e}"]}
            key = ssh.get("key_path")
            if key and (ssh.get("auth_type") or "key_path") == "key_path":
                known = os.path.join(data_dir, "known_hosts")
                attempts = []
                if ssh.get("primary_host"):
                    attempts.append(("主", ssh["primary_host"], int(ssh.get("primary_port") or 22)))
                if ssh.get("backup_host"):
                    attempts.append(("备", ssh["backup_host"], int(ssh.get("backup_port") or 22)))
                hs_errs = []
                for label, host, port in attempts:
                    opts = (f"ssh -p {port} -i {key} -o BatchMode=yes "
                            f"-o UserKnownHostsFile={known} -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10")
                    rr = subprocess.run(["rsync", "--list-only", "-e", opts,
                                         f"{ssh.get('user') or 'root'}@{host}:/"],
                                        capture_output=True, text=True, timeout=30)
                    if rr.returncode == 0:
                        checks["server_mode"] = True
                        break
                    hs_errs.append(f"[{label} {host}:{port}] " + _clean_rsync_err(rr.stderr or rr.stdout))
                else:
                    if attempts:
                        # 该通道硬依赖 --server：握手失败即连接失败（提示改用纯 SSH 或服务通道）
                        msg = "rsync 服务端握手失败: " + "；".join(hs_errs)
                        errors.append(msg + _hint(msg))
        if connect_only:
            return {"ok": not errors, "checks": checks, "errors": errors}

        src = (dest.get("archive_path") or "").strip().rstrip("/")
        if not src:
            errors.append("请先填写 archive 路径")
        elif not src.startswith("/") or ".." in src:
            errors.append("archive 路径必须是目标机上的绝对路径")
        else:
            q = shlex.quote
            try:
                access._run(path_name,
                            f"mkdir -p {q(src)} && touch {q(src)}/.dkeeper_probe && rm -f {q(src)}/.dkeeper_probe",
                            timeout=25)
                checks["write"] = True
            except AccessError as e:
                checks["write"] = False
                errors.append(f"写探针失败: [{e.kind}] {e}")
            sentinel = f"{src}/{SENTINEL}"
            try:
                out = access._run(path_name,
                                  f"if [ -f {q(sentinel)} ]; then cat {q(sentinel)}; else echo __MISSING__; fi",
                                  timeout=20)
                val = out.strip()
                checks["sentinel"] = None if (not val or val == "__MISSING__") else val[:16]
            except AccessError as e:
                errors.append(f"哨兵读取失败: [{e.kind}] {e}")
            if init and checks.get("write") and not checks.get("sentinel"):
                sid = uuid.uuid4().hex
                try:
                    access._run(path_name, f"printf %s {sid} > {q(sentinel)}", timeout=20)
                    checks["sentinel"] = sid[:16]
                    checks["initialized"] = True
                except AccessError as e:
                    errors.append(f"哨兵写入失败: [{e.kind}] {e}")
        return {"ok": not errors, "checks": checks, "errors": errors}
    finally:
        for ref in temp_refs:
            secrets.delete(ref)


def _daemon_base(dest: dict, sub: str = "") -> str:
    d = dest.get("daemon") or {}
    host = d.get("host") or ""
    port = d.get("port") or "873"
    user = d.get("user") or "root"
    module = str(d.get("module") or "").strip("/")
    return f"rsync://{user}@{host}:{port}/{module}/{str(sub).lstrip('/')}"


def _daemon_env(dest: dict) -> dict:
    env = dict(os.environ)
    pw = dest.get("password") or ""
    if pw:
        env["RSYNC_PASSWORD"] = pw   # 密码走环境变量，不进 argv
    return env


def _daemon_ensure(env: dict, root_url: str, rel: str) -> None:
    """逐段创建远端目录（rsync 协议无 mkdir，推空目录即建，幂等）。
    用 -r + no-perms 系列：群晖模块禁 chmod，-a 会 Operation not permitted"""
    root_url = (root_url or "").rstrip("/")
    segs = [s for s in (rel or "").split("/") if s]
    if not segs:
        return
    with tempfile.TemporaryDirectory() as td:
        cur = ""
        for seg in segs:
            cur = f"{cur}/{seg}" if cur else seg
            d = os.path.join(td, seg)
            os.makedirs(d, exist_ok=True)
            parent = root_url + (f"/{cur.rsplit('/', 1)[0]}/" if "/" in cur else "/")
            r = subprocess.run(["rsync", "-r", *DAEMON_FLAGS, d, parent],
                               capture_output=True, text=True, timeout=60, env=env)
            if r.returncode != 0:
                msg = f"创建远端目录失败: {(r.stderr or r.stdout or '').strip()[:200]}"
                raise RuntimeError(msg + _hint(msg))


def _probe_rsync_daemon(dest: dict, init: bool, connect_only: bool = False) -> dict:
    d = dest.get("daemon") or {}
    if not d.get("host") or not d.get("module"):
        return {"ok": False, "checks": {}, "errors": ["未填写地址或共享模块"]}
    checks, errors = {}, []
    try:
        r = subprocess.run(["rsync", "--list-only", _daemon_base(dest)],
                           capture_output=True, text=True, timeout=30, env=_daemon_env(dest))
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip()
            low = err.lower()
            hint = ""
            if "connection refused" in low or "timed out" in low or "no route" in low:
                hint = "（地址/端口不通）"
            elif "password" in low or "auth" in low or "denied" in low:
                hint = "（认证失败）"
            elif "unknown module" in low or ("module" in low and "not found" in low):
                hint = "（共享模块不存在）"
            return {"ok": False, "checks": {"reachable": False},
                    "errors": [f"连接失败{hint}: {err[:300]}"]}
        checks["reachable"] = True
    except subprocess.TimeoutExpired:
        return {"ok": False, "checks": {"reachable": False}, "errors": ["连接超时（30s）"]}
    if connect_only:
        return {"ok": True, "checks": checks, "errors": []}

    import tempfile as _tf
    src = (dest.get("archive_path") or "").strip().strip("/")
    if not src:
        return {"ok": False, "checks": checks, "errors": ["请先填写 archive 路径"]}
    url = _daemon_base(dest, src)
    if src:
        _daemon_ensure(_daemon_env(dest), _daemon_base(dest, ""), src)   # 探测前先建目录链
    with _tf.TemporaryDirectory() as td:
        # 写探针：推送隐藏小文件（幂等覆盖，无远端删除语义，避免 --delete 风险）
        probe_local = os.path.join(td, ".dkeeper_probe")
        with open(probe_local, "w", encoding="utf-8") as f:
            f.write("ok")
        r = subprocess.run(["rsync", *DAEMON_FLAGS, probe_local, url + "/"],
                           capture_output=True, text=True, timeout=30, env=_daemon_env(dest))
        checks["write"] = r.returncode == 0
        if r.returncode != 0:
            errors.append(f"写探针失败: {(r.stderr or r.stdout or '').strip()[:200]}")
        # 哨兵：拉取读取 / 初始化时推送
        sentinel_remote = url + "/" + SENTINEL
        local_s = os.path.join(td, SENTINEL)
        r = subprocess.run(["rsync", sentinel_remote, local_s],
                           capture_output=True, text=True, timeout=30, env=_daemon_env(dest))
        if r.returncode == 0 and os.path.exists(local_s):
            with open(local_s, encoding="utf-8") as f:
                checks["sentinel"] = (f.read().strip() or "?")[:16]
        else:
            checks["sentinel"] = None
        if init and checks.get("write") and not checks.get("sentinel"):
            sid = uuid.uuid4().hex
            with open(local_s, "w", encoding="utf-8") as f:
                f.write(sid)
            r = subprocess.run(["rsync", *DAEMON_FLAGS, local_s, sentinel_remote],
                               capture_output=True, text=True, timeout=30, env=_daemon_env(dest))
            if r.returncode == 0:
                checks["sentinel"] = sid[:16]
                checks["initialized"] = True
            else:
                errors.append(f"哨兵写入失败: {(r.stderr or r.stdout or '').strip()[:200]}")
    return {"ok": not errors, "checks": checks, "errors": errors}


def list_entries(payload: dict, secrets, data_dir: str) -> dict:
    """路径浏览：kind = local | ssh | daemon，返回目录列表"""
    kind = payload.get("kind") or "local"
    path = (payload.get("path") or "/").strip() or "/"
    if ".." in path:
        raise ValueError("路径不合法")
    if kind != "daemon" and not path.startswith("/"):
        # daemon 路径是模块内相对路径（设计如此），其余类型必须绝对路径
        raise ValueError("路径必须是绝对路径")

    if kind == "local":
        try:
            names = os.listdir(path)
        except FileNotFoundError:
            return {"path": path, "entries": [], "error": "路径不存在"}
        except PermissionError:
            return {"path": path, "entries": [], "error": "无权限读取"}
        dirs = sorted(n for n in names if os.path.isdir(os.path.join(path, n)))
        return {"path": path, "entries": dirs}

    if kind == "ssh":
        from .transports import AccessError, SshAccess
        ssh = dict(payload.get("ssh") or {})
        temp_refs = []
        try:
            if ssh.get("password") and not ssh.get("password_ref"):
                ref = secrets.put(str(ssh["password"])); ssh["password_ref"] = ref; temp_refs.append(ref)
            if ssh.get("key_paste") and not ssh.get("key_paste_ref"):
                ref = secrets.put(str(ssh["key_paste"])); ssh["key_paste_ref"] = ref; temp_refs.append(ref)
            access = SshAccess({"type": "ssh", "name": "__fs__", "ssh": ssh}, secrets, data_dir)
            out = access._run("primary", f"ls -la {shlex.quote(path)}", timeout=20)
        except AccessError as e:
            raise RuntimeError(f"[{e.kind}] {e}")
        finally:
            for ref in temp_refs:
                secrets.delete(ref)
        dirs = []
        for line in out.splitlines()[1:]:
            parts = line.split(None, 8)
            if len(parts) >= 9 and parts[0].startswith("d") and parts[8] not in (".", ".."):
                dirs.append(parts[8])
        return {"path": path, "entries": sorted(dirs)}

    if kind == "daemon":
        base = _daemon_base(payload, path)
        if not base.endswith("/"):
            # rsync 目录列举必须带尾斜杠：否则最后一段被当模式，列出来的是父目录内容（"archive/archive" 假象）
            base += "/"
        r = subprocess.run(["rsync", "--list-only", base],
                           capture_output=True, text=True, timeout=30, env=_daemon_env(payload))
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip()
            if "No such file" in err or "not found" in err:
                return {"path": path, "entries": [], "error": "路径不存在"}
            raise RuntimeError(f"列出目录失败: {err[:300]}")
        dirs = []
        for line in r.stdout.splitlines():
            line = line.rstrip()
            if not line:
                continue
            name = line.split()[-1] if line.split() else ""
            is_dir = line.startswith("d") or name.endswith("/")
            name = name.rstrip("/")
            if is_dir and name and name not in (".", ".."):
                dirs.append(name)
        return {"path": path, "entries": sorted(set(dirs))}

    raise ValueError(f"未知浏览类型: {kind}")


def _probe_local_path(dest: dict, init: bool) -> dict:
    """本地路径：探测 archive 路径（最深已存在上级可 mkdir；哨兵写在 archive 内）"""
    archive = (dest.get("archive_path") or "").strip().rstrip("/")
    if not archive:
        return {"ok": False, "checks": {}, "errors": ["请先填写 archive 路径"]}
    if not archive.startswith("/") or ".." in archive:
        return {"ok": False, "checks": {}, "errors": ["archive 路径必须是容器内绝对路径"]}
    if archive == "/mnt/remote" or archive.startswith("/mnt/remote/"):
        return {"ok": False, "checks": {},
                "errors": ["/mnt/remote 是远程存储的保留挂载点，本地路径不能使用它或其子路径"]}
    cur = archive
    while cur != "/" and not os.path.isdir(cur):
        cur = os.path.dirname(cur)
    if cur == "/" and not os.path.isdir(archive):
        return {"ok": False, "checks": {"reach": False},
                "errors": ["路径不存在（宿主需先挂载该目录，或检查 archive 路径）"]}
    try:
        os.makedirs(archive, exist_ok=True)
    except OSError as e:
        return {"ok": False, "checks": {"reach": False}, "errors": [f"创建 archive 目录失败: {e}"]}
    return _path_checks(archive, init)


def disconnect_mounted(path: str = "/mnt/remote") -> dict:
    """切换目的地类型时卸载固定挂载点（未挂载则无操作）"""
    src = _mounted_source(path)
    if not src:
        return {"ok": True, "unmounted": False}
    subprocess.run(["umount", path], capture_output=True, timeout=20)
    if _mounted_source(path):
        return {"ok": False, "unmounted": False, "error": "卸载失败（可能有进程占用）"}
    return {"ok": True, "unmounted": True, "source": src}


def mkdir_entry(payload: dict, secrets, data_dir: str) -> dict:
    """在浏览目录下创建文件夹（kind: local | ssh | daemon）"""
    path = (payload.get("path") or "/").strip() or "/"
    name = str(payload.get("name") or "").strip()
    if not name or "/" in name or name in (".", "..") or "\x00" in name:
        raise ValueError("文件夹名称不合法")
    kind = payload.get("kind") or "local"
    if ".." in path:
        raise ValueError("路径不合法")
    if kind != "daemon" and not path.startswith("/"):
        # daemon 路径是模块内相对路径（设计如此），其余类型必须绝对路径
        raise ValueError("路径必须是绝对路径")

    if kind == "local":
        target = os.path.join(path, name)
        if os.path.exists(target):
            raise ValueError("同名文件夹已存在")
        try:
            os.makedirs(target)
        except OSError as e:
            raise RuntimeError(f"创建失败: {e}")
        return {"ok": True, "path": path, "name": name}

    if kind == "ssh":
        from .transports import AccessError, SshAccess
        ssh = dict(payload.get("ssh") or {})
        temp_refs = []
        try:
            if ssh.get("password") and not ssh.get("password_ref"):
                ref = secrets.put(str(ssh["password"])); ssh["password_ref"] = ref; temp_refs.append(ref)
            if ssh.get("key_paste") and not ssh.get("key_paste_ref"):
                ref = secrets.put(str(ssh["key_paste"])); ssh["key_paste_ref"] = ref; temp_refs.append(ref)
            access = SshAccess({"type": "ssh", "name": "__mkdir__", "ssh": ssh}, secrets, data_dir)
            q = shlex.quote
            target = f"{path.rstrip('/')}/{name}"
            out = access._run("primary",
                              f"if [ -e {q(target)} ]; then echo EXISTS; "
                              f"else mkdir -p {q(target)} && echo OK; fi", timeout=20)
        except AccessError as e:
            raise RuntimeError(f"[{e.kind}] {e}")
        finally:
            for ref in temp_refs:
                secrets.delete(ref)
        if "EXISTS" in out:
            raise ValueError("同名文件夹已存在")
        return {"ok": True, "path": path, "name": name}

    if kind == "daemon":
        base = _daemon_base(payload, path)
        r0 = subprocess.run(["rsync", "--list-only", base + "/"],
                            capture_output=True, text=True, timeout=30, env=_daemon_env(payload))
        if r0.returncode == 0:
            for line in r0.stdout.splitlines():
                parts = line.split()
                if parts and parts[-1].rstrip("/") == name:
                    raise ValueError("同名文件夹已存在")
        # 逐段建链（含新文件夹本身）：单段推送在父目录不存在时会 ENOENT
        rel = f"{path.strip('/')}/{name}" if path.strip("/") else name
        _daemon_ensure(_daemon_env(payload), _daemon_base(payload, ""), rel)
        return {"ok": True, "path": path, "name": name}

    raise ValueError(f"未知浏览类型: {kind}")


def probe(dest: dict, secrets, data_dir: str, init: bool = False,
          keep_mounted: bool = False, connect_only: bool = False) -> dict:
    # 已保存目标：把引用型凭据解析为明文（仅驻留内存，用于本次挂载）
    if dest.get("password_ref") and not dest.get("password"):
        v = secrets.get(dest.get("password_ref"))
        if v:
            dest = {**dest, "password": v}
    t = dest.get("type")
    if t == "local_path":
        return _probe_local_path(dest, init)
    if t == "local_mount":
        return _probe_local_mount(dest, init, keep_mounted)
    if t in ("rsync", "rsync_ssh", "ssh"):
        transport = dest.get("transport") or ("daemon" if dest.get("daemon") else "ssh")
        if transport == "daemon":
            return _probe_rsync_daemon(dest, init, connect_only)
        return _probe_rsync_ssh(dest, secrets, data_dir, init, connect_only)
    return {"ok": False, "checks": {}, "errors": [f"未知目标类型: {t}"]}
