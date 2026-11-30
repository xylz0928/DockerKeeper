# DockerKeeper — Starlette 应用入口（M1：接入 + 只读浏览）
import asyncio
from contextlib import asynccontextmanager
import json
import os
from datetime import datetime

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from . import backup as backup_mod
from . import discovery, i18n, logs, notify as notify_mod, targets
from .secrets import SecretStore
from .store import ConfigStore
from .transports import AccessError, make_access

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("DOCKERKEEPER_DATA") or os.path.join(PROJECT_DIR, ".data")
WEB_DIR = os.path.join(PROJECT_DIR, "web")

store = ConfigStore(DATA_DIR)
secrets_store = SecretStore(DATA_DIR)


def _app_version() -> str:
    """当前版本：镜像内 VERSION 文件优先（构建期打入），DK_IMAGE_TAG 环境兜底"""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "VERSION"),
                  encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return os.environ.get("DK_IMAGE_TAG", "")

SECRET_FIELDS = ("password", "api_key", "key_paste")   # 明文入口
REF_FIELDS = {"password": "password_ref", "api_key": "api_key_ref", "key_paste": "key_paste_ref"}


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _err(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=code)


def _public_node(node: dict) -> dict:
    out = json.loads(json.dumps(node))
    sec = {}
    for plain, ref_key in REF_FIELDS.items():
        ref = out.pop(ref_key, None)
        sec[plain] = bool(ref and secrets_store.get(ref) is not None)
    out["secrets"] = sec
    return out


def _apply_secrets(node: dict, payload: dict, ref_key_map: dict) -> None:
    """payload 中明文字段：非空→加密存新；空串→删除；缺省→保持不变"""
    for plain, ref_key in ref_key_map.items():
        if plain not in payload:
            continue
        val = payload[plain]
        old = node.get(ref_key)
        if val:                      # 写入新密钥
            if old:
                secrets_store.delete(old)
            node[ref_key] = secrets_store.put(str(val))
        elif val == "":              # 显式清空
            if old:
                secrets_store.delete(old)
            node.pop(ref_key, None)


def _build_node(body: dict, existing: dict | None = None) -> dict:
    node = json.loads(json.dumps(existing)) if existing else {}
    ntype = body.get("type") or node.get("type")
    if ntype not in ("ssh", "socket", "portainer"):
        raise ValueError("type必须是 ssh / socket / portainer")
    node["type"] = ntype
    if "name" in body:
        node["name"] = str(body.get("name") or "").strip()
    if not node.get("name"):
        raise ValueError("name 必填")

    if ntype == "ssh":
        ssh = dict(node.get("ssh") or {})
        incoming = body.get("ssh") or {}
        for k in ("primary_host", "primary_port", "backup_host", "backup_port",
                  "user", "auth_type", "key_path", "docker_cmd"):
            if k in incoming:
                ssh[k] = (str(incoming[k]).strip() if incoming[k] is not None else "")
        if not ssh.get("primary_host"):
            raise ValueError("ssh.primary_host 必填")
        if not ssh.get("primary_port"):
            ssh["primary_port"] = 22
        if ssh.get("auth_type") not in ("key_path", "key_paste", "password"):
            ssh["auth_type"] = "key_path"
        node["ssh"] = ssh
        _apply_secrets(node, incoming, {"password": "password_ref", "key_paste": "key_paste_ref"})
    elif ntype == "socket":
        sock = dict(node.get("socket") or {})
        if "path" in (body.get("socket") or {}):
            sock["path"] = str(body["socket"]["path"]).strip() or "/var/run/docker.sock"
        node["socket"] = sock
    elif ntype == "portainer":
        p = dict(node.get("portainer") or {})
        incoming = body.get("portainer") or {}
        if "api_url" in incoming:
            p["api_url"] = str(incoming["api_url"]).strip()
        if "skip_tls" in incoming:
            p["skip_tls"] = bool(incoming["skip_tls"])
        if "endpoint_id" in incoming:   # 节点默认端点（多端点时全量/无上下文运行的目标）
            epv = incoming.get("endpoint_id")
            p["endpoint_id"] = int(epv) if epv not in (None, "") else None
        if not p.get("api_url"):
            raise ValueError("portainer.api_url 必填")
        node["portainer"] = p
        _apply_secrets(node, incoming, {"api_key": "api_key_ref"})
    return node


DEST_SECRET_FIELDS = {"ssh": {"password": "password_ref", "key_paste": "key_paste_ref"},
                      "mount": {"password": "password_ref"}}


def _build_destination(body: dict, existing: dict | None = None) -> dict:
    d = json.loads(json.dumps(existing)) if existing else {}
    dtype = body.get("type") or d.get("type")
    if dtype == "rsync_ssh":      # 兼容旧值
        dtype = "rsync"
    if dtype not in ("local_path", "local_mount", "rsync", "ssh"):
        raise ValueError("type 必须是 local_path / local_mount / ssh / rsync")
    d["type"] = dtype
    if "name" in body:
        d["name"] = str(body.get("name") or "").strip()
    if not d.get("name"):
        raise ValueError("name 必填")
    # mirror 已固定为容器本地 /opt/mirror（引擎 v2）：目的地只管 archive；
    # source_path 仅 legacy 兼容（显式提供非空才更新），不再参与备份管线
    if isinstance(body.get("source_path"), str) and body["source_path"].strip():
        d["source_path"] = body["source_path"].strip()
    if "archive_path" in body and str(body.get("archive_path") or "").strip():
        d["archive_path"] = str(body["archive_path"]).strip()
    if not d.get("archive_path"):
        raise ValueError("必须填写 archive 路径")
    if dtype == "local_mount":
        # 挂载点固定 /mnt/remote：mirror/archive 为 share 内相对路径（"/" = share 根）
        # 旧数据迁移：曾自设挂载路径且 mirror/archive 为绝对路径 -> 剥掉旧挂载前缀
        old_mp = (d.get("path") or "").rstrip("/")
        if old_mp and old_mp != "/mnt/remote":
            for k in ("source_path", "archive_path"):
                v = d.get(k) or ""
                if v.startswith(old_mp + "/"):
                    d[k] = v[len(old_mp):]
                elif v == old_mp:
                    d[k] = "/"
        raw_arc = (d.get("archive_path") or "").strip()
        arc = "/" + raw_arc.strip("/") if raw_arc.strip("/") else "/archive"
        d["archive_path"] = arc
        # legacy mirror 字段：保持 share 内相对（不参与管线）
        if d.get("source_path"):
            rs = d["source_path"].strip()
            d["source_path"] = "/" + rs.strip("/") if rs.strip("/") else "/"
    else:
        arc = (d.get("archive_path") or "").rstrip("/")
        if not arc or arc == "/":
            raise ValueError("archive 路径无效")
        d["archive_path"] = arc

    if dtype == "local_path":
        d.pop("path", None)   # 本地路径只有 archive 一个工作路径（mirror 已固定 /opt/mirror）
        for k in ("source_path", "archive_path"):
            v = (d.get(k) or "").rstrip("/")
            if v == "/mnt/remote" or v.startswith("/mnt/remote/"):
                raise ValueError("/mnt/remote 是远程存储的保留挂载点，本地路径不能使用它或其子路径")
    elif dtype == "local_mount":
        for k in ("fstype", "remote", "username"):
            if k in body:
                d[k] = str(body.get(k) or "").strip()
        if not d.get("remote"):
            raise ValueError("remote 必填")
        d["path"] = "/mnt/remote"      # 挂载点固定，不接受用户设置
        d.setdefault("fstype", "cifs")
        _apply_secrets(d, body, {"password": "password_ref"})
    elif dtype in ("rsync", "ssh"):
        # 纯 SSH 是一级类型：存储时归一为 type=ssh + transport=ssh
        transport = ("ssh" if dtype == "ssh" else
                     (body.get("transport") or d.get("transport") or ("daemon" if "daemon" in body else "ssh")))
        if transport not in ("ssh", "rsync_ssh", "daemon"):
            raise ValueError("transport 必须是 ssh / rsync_ssh / daemon")
        d["transport"] = transport
        if transport == "daemon":
            incoming = body.get("daemon") or {}
            dae = dict(d.get("daemon") or {})
            for k in ("host", "port", "module", "user"):
                if k in incoming:
                    dae[k] = str(incoming[k]).strip() if incoming[k] is not None else ""
            if not dae.get("host") or not dae.get("module"):
                raise ValueError("daemon.host 与 daemon.module 必填")
            dae.setdefault("port", "873")
            d["daemon"] = dae
            _apply_secrets(d, incoming, {"password": "password_ref"})
            d.pop("ssh", None)
        else:
            ssh = dict(d.get("ssh") or {})
            incoming = body.get("ssh") or {}
            for k in ("primary_host", "primary_port", "backup_host", "backup_port",
                      "user", "auth_type", "key_path"):
                if k in incoming:
                    ssh[k] = str(incoming[k]).strip() if incoming[k] is not None else ""
            if not ssh.get("primary_host"):
                raise ValueError("ssh.primary_host 必填")
            if not ssh.get("primary_port"):
                ssh["primary_port"] = 22
            if ssh.get("auth_type") not in ("key_path", "key_paste", "password"):
                ssh["auth_type"] = "key_path"
            d["ssh"] = ssh
            _apply_secrets(d, incoming, {"password": "password_ref", "key_paste": "key_paste_ref"})
            d.pop("daemon", None)
    else:  # 兼容旧代码路径（不应到达）
        ssh = dict(d.get("ssh") or {})
        incoming = body.get("ssh") or {}
        for k in ("primary_host", "primary_port", "backup_host", "backup_port",
                  "user", "auth_type", "key_path"):
            if k in incoming:
                ssh[k] = str(incoming[k]).strip() if incoming[k] is not None else ""
        if not ssh.get("primary_host"):
            raise ValueError("ssh.primary_host 必填")
        if not ssh.get("primary_port"):
            ssh["primary_port"] = 22
        if ssh.get("auth_type") not in ("key_path", "key_paste", "password"):
            ssh["auth_type"] = "key_path"
        d["ssh"] = ssh
        _apply_secrets(d, incoming, {"password": "password_ref", "key_paste": "key_paste_ref"})
        # mount 层的明文不适用于本类型，清掉避免混淆
    return d


def _public_destination(d: dict) -> dict:
    out = json.loads(json.dumps(d))
    sec = {}
    ssh = out.get("ssh") or {}
    for plain, ref in (("password", "password_ref"), ("key_paste", "key_paste_ref")):
        r = ssh.pop(ref, None)
        sec[plain] = bool(r and secrets_store.get(r))
    r = out.pop("password_ref", None)
    sec["mount_password"] = bool(r and secrets_store.get(r))
    out["secrets"] = sec
    out.pop("health", None)
    out["health"] = d.get("health") or {"ok": None}
    return out


# ----------------------------- 路由 -----------------------------
async def api_health(request: Request):
    return {"ok": True, "time": _now()}


async def api_i18n(request: Request):
    return {"strings": i18n.STRINGS}


async def api_config(request: Request):
    return {
        "settings": store.get_settings(),
        "nodes": [_public_node(n) for n in store.list_nodes()],
        "selections": store.data.get("selections", {}),
        "destination": _public_destination(store.get_destination()) if store.get_destination() else None,
        "plan": store.get_plan(),
        "log_limit": store.get_log_limit(),
        "version": _app_version(),
        "notify": _public_notify(store.get_notify()),
        "notify_env": {**notify_mod.env_info(), "fields": notify_mod.env_fields()},
    }


async def api_settings(request: Request):
    body = await request.json()
    return {"settings": store.set_settings(body)}


async def api_nodes_create(request: Request):
    body = await request.json()
    try:
        node = _build_node(body)
    except ValueError as e:
        return _err(str(e))
    node = store.add_node(node)
    return JSONResponse(_public_node(node), status_code=201)


async def api_node_update(request: Request):
    node = store.get_node(request.path_params["node_id"])
    if not node:
        return _err("节点不存在", 404)
    body = await request.json()
    try:
        node = _build_node(body, existing=node)
    except ValueError as e:
        return _err(str(e))
    store.replace_node(node)   # 深拷贝产物必须显式写回，save() 存的是原列表
    return _public_node(node)


async def api_node_delete(request: Request):
    if not store.delete_node(request.path_params["node_id"]):
        return _err("节点不存在", 404)
    return {"ok": True}


async def api_node_probe(request: Request):
    node = store.get_node(request.path_params["node_id"])
    if not node:
        return _err("节点不存在", 404)
    try:
        access = make_access(node, secrets_store, DATA_DIR)
    except AccessError as e:
        health = {"ok": False, "checked_at": _now(), "error": str(e), "kind": e.kind}
        store.update_node(node["id"], {"health": health})
        return {"ok": False, "health": health}
    try:
        res = await access.probe()
    except AccessError as e:
        res = {"ok": False, "error": str(e), "kind": e.kind}
    health = {
        "ok": bool(res.get("ok")),
        "checked_at": _now(),
        "error": res.get("error"),
        "server": res.get("server"),
        "duration_ms": res.get("duration_ms"),
    }
    patch = {"health": health}
    if res.get("ok") and res.get("path"):
        patch["active_path"] = res["path"]
    store.update_node(node["id"], patch)
    out = {"ok": health["ok"], "health": health, "active_path": patch.get("active_path")}
    if res.get("endpoints"):
        out["endpoints"] = res["endpoints"]
        store.update_node(node["id"], {"endpoints": res["endpoints"]})
    return out


async def api_node_browse(request: Request):
    node = store.get_node(request.path_params["node_id"])
    if not node:
        return _err("节点不存在", 404)
    include_stopped = request.query_params.get("include_stopped", "1") != "0"
    endpoint_id = request.query_params.get("endpoint_id")
    try:
        access = make_access(node, secrets_store, DATA_DIR)
    except AccessError as e:
        return _err(str(e), 400)
    try:
        data = await access.fetch(endpoint_id=int(endpoint_id) if endpoint_id else None)
    except AccessError as e:
        return _err(f"[{e.kind}] {e}", 502)
    except (json.JSONDecodeError, KeyError) as e:
        return _err(f"[parse] {e}", 502)
    result = discovery.analyze(data["containers"], data["volumes"], include_stopped)
    result["node"] = {"id": node["id"], "name": node["name"], "type": node["type"]}
    if node["type"] == "portainer":
        # 前端端点胶囊默认选“节点默认端点”，与运行侧同一口径
        result["node"]["endpoint_id"] = (node.get("portainer") or {}).get("endpoint_id")
        try:
            result["endpoints"] = await access.endpoints()
            result["stacks_api"] = await access.stacks()
        except AccessError:
            pass
    result["selection"] = store.get_selection(node["id"])
    return result


async def api_node_stacks(request: Request):
    node = store.get_node(request.path_params["node_id"])
    if not node:
        return _err("节点不存在", 404)
    if node["type"] != "portainer":
        return _err("仅 Portainer 节点提供 stacks API", 400)
    try:
        access = make_access(node, secrets_store, DATA_DIR)
        return {"stacks": await access.stacks()}
    except AccessError as e:
        return _err(f"[{e.kind}] {e}", 502)


async def api_node_compose(request: Request):
    """读取 Stack 的 compose yaml：Portainer 走 stack file API，ssh 走 cat，socket 仅 API 无法读宿主文件"""
    node = store.get_node(request.path_params["node_id"])
    if not node:
        return _err("节点不存在", 404)
    path = (request.query_params.get("path") or "").strip()
    stack = (request.query_params.get("stack") or "").strip()
    if not path.startswith("/") or ".." in path or "\n" in path:
        return _err("非法文件路径", 400)
    try:
        access = make_access(node, secrets_store, DATA_DIR)
    except AccessError as e:
        return _err(str(e), 400)
    if node["type"] == "portainer":
        try:
            stacks = await access.stacks()
            target = next((x for x in stacks if x.get("name") == stack), None)
            if target is None:
                return _err(f"Portainer 未找到 stack: {stack}", 404)
            content = await access.stack_file(target["id"])
            return {"source": "portainer", "path": path, "content": content}
        except AccessError as e:
            return _err(f"[{e.kind}] {e}", 502)
    content, last_err = None, ""
    if node["type"] == "ssh":
        try:
            content = await access.read_file(path)
            return {"source": "ssh", "path": path, "content": content}
        except AccessError as e:
            last_err = f"[{e.kind}] {e}"
        # 主地址不通 -> 备地址回退（与备份运行同语义；AliVM 内网主地址超时、公网备地址可达）
        try:
            import shlex as _sh
            content = await asyncio.to_thread(backup_mod._ssh_exec_fb,
                                              access, node, f"cat {_sh.quote(path)}", 60)
            return {"source": "ssh", "path": path, "content": content}
        except Exception as e:
            last_err = f"{last_err} | fallback: {e}"
        # config_files 常是 portainer 容器内路径（/data/compose/...），宿主 cat 必然没有
        # -> 定位该宿主上的 portainer 容器，docker cp 取出（scratch 镜像无 shell，cp 不依赖容器内二进制）
        try:
            import shlex as _sh
            q = _sh.quote
            cmd = ('P=$(docker ps --format "{{.Names}} {{.Image}}" | grep -i portainer | grep -v agent | head -1 | cut -d" " -f1); '
                   f'[ -n "$P" ] || exit 3; docker cp "$P":{q(path)} /tmp/dk_yaml_view && cat /tmp/dk_yaml_view; '
                   'rc=$?; rm -f /tmp/dk_yaml_view; exit $rc')
            out = await asyncio.to_thread(backup_mod._ssh_exec_fb, access, node, cmd, 60)
            return {"source": "portainer-container", "path": path, "content": out}
        except Exception as e:
            last_err = f"{last_err} | portainer-cp: {e}"
    # 兜底：本地 mirror 副本（上次备份拉取的；socket 节点无宿主文件读取能力时也靠它）
    if stack:
        mp = os.path.join(backup_mod.MIRROR_DIR, node["name"], f"{stack}-compose.yml")
        try:
            if os.path.isfile(mp):
                with open(mp, encoding="utf-8", errors="replace") as f:
                    return {"source": "mirror", "path": path, "content": f.read()}
        except OSError:
            pass
    if node["type"] in ("ssh", "socket", "portainer"):
        return _err(f"无法读取该文件（宿主无此路径且 portainer 容器/mirror 均无副本）: {last_err}", 404)
    return _err("该接入类型仅有 Docker API，无法读取宿主文件；请用 SSH 或 Portainer 节点查看 yaml", 400)


def _merge_fs_creds(body: dict) -> dict:
    """已保存目的地：把存量凭据引用补进 fs payload（表单里只有布尔标记，没有明文）"""
    if body.get("id"):
        saved = store.get_destination()
        if saved and saved.get("id") == body["id"]:
            if body.get("kind") == "ssh" and saved.get("ssh"):
                merged = dict(saved["ssh"])
                merged.update({k: v for k, v in (body.get("ssh") or {}).items() if v not in (None, "")})
                body["ssh"] = merged
            if body.get("kind") == "daemon" and not body.get("password") and saved.get("password_ref"):
                body["password"] = secrets_store.get(saved.get("password_ref"))
    return body


async def api_backup_run(request: Request):
    """手动执行备份（v0：按源类型分流数据面；可选 node_id/tasks 定向执行）"""
    body = await request.json()
    try:
        rec = await backup_mod.run_backup(store, secrets_store, DATA_DIR,
                                          node_id=body.get("node_id"), tasks=body.get("tasks"))
    except ValueError as e:
        return _err(str(e))
    return rec


async def api_backup_start(request: Request):
    """启动后台备份（弹窗进度轮询用）；已在执行则返回当前任务"""
    try:
        body = await request.json()
    except Exception:
        body = {}   # 容忍空/非 JSON 请求体（前端始终发 {}，这里兜底脚本化调用）
    # 单组/单容器手动备份：压空白+限长后透传（进结构化日志与通知报告）
    label = " ".join(str(body.get("label") or "").split())[:80] or None
    # Portainer 多端点：带上浏览时选中的端点，保证“看到哪跑哪”
    try:
        ep = int(body.get("endpoint_id")) if body.get("endpoint_id") not in (None, "") else None
    except (TypeError, ValueError):
        ep = None
    job, started = backup_mod.start_job(store, secrets_store, DATA_DIR,
                                        node_id=body.get("node_id"), tasks=body.get("tasks"),
                                        label=label, endpoint_id=ep)
    return {"started": started, "job": backup_mod.get_progress()}


async def api_backup_progress(request: Request):
    j = backup_mod.get_progress()
    j["stage"] = backup_mod.stage_snapshot()
    return j


def _cron_field_ok(f: str, lo: int, hi: int) -> bool:
    """cron 单字段语法：* | N | N-M | */S | 逗号列表（S 为步长）"""
    for part in str(f).split(","):
        part = part.strip()
        if not part:
            return False
        if part == "*":
            continue
        try:
            if "/" in part:
                base, step = part.split("/", 1)
                if not step.isdigit() or int(step) < 1:
                    return False
                if base != "*" and "-" not in base and not base.isdigit():
                    return False
                if base != "*" and int(base.split("-")[0]) < lo:
                    return False
            elif "-" in part:
                a, b = part.split("-", 1)
                if not (a.isdigit() and b.isdigit()) or not (lo <= int(a) <= int(b) <= hi):
                    return False
            elif not part.isdigit() or not (lo <= int(part) <= hi):
                return False
        except ValueError:
            return False
    return True


def _cron_ok(expr: str) -> bool:
    fields = str(expr).split()
    return (len(fields) == 5
            and _cron_field_ok(fields[0], 0, 59)      # 分
            and _cron_field_ok(fields[1], 0, 23)      # 时
            and _cron_field_ok(fields[2], 1, 31)      # 日
            and _cron_field_ok(fields[3], 1, 12)      # 月
            and _cron_field_ok(fields[4], 0, 6))      # 周（0=周日）


def _cron_match(expr: str, dt) -> bool:
    """按标准 cron 语义判定 dt 是否命中（日/周任一受限时取或）"""
    fields = str(expr).split()
    if len(fields) != 5:
        return False

    def hit(f, val, lo, hi):
        for part in str(f).split(","):
            part = part.strip()
            if part == "*":
                return True
            try:
                if "/" in part:
                    base, step = part.split("/", 1)
                    step = int(step)
                    if base == "*":
                        if (val - lo) % step == 0:
                            return True
                    elif "-" in base:
                        a, b = base.split("-", 1)
                        if int(a) <= val <= int(b) and (val - int(a)) % step == 0:
                            return True
                    elif int(base) == val:
                        return True
                elif "-" in part:
                    a, b = part.split("-", 1)
                    if int(a) <= val <= int(b):
                        return True
                elif int(part) == val:
                    return True
            except ValueError:
                continue
        return False

    if not (hit(fields[0], dt.minute, 0, 59)
            and hit(fields[1], dt.hour, 0, 23)
            and hit(fields[3], dt.month, 1, 12)):
        return False
    dom_hit = hit(fields[2], dt.day, 1, 31)
    dow_hit = hit(fields[4], dt.weekday() + 1 if dt.weekday() < 6 else 0, 0, 6)  # 周一=1..周六=6, 周日=0
    dom_any = fields[2] == "*"
    dow_any = fields[4] == "*"
    if dom_any and dow_any:
        return True
    if not dom_any and not dow_any:
        return dom_hit or dow_hit      # 标准 cron：日与周都受限 -> 或
    return dom_hit if not dom_any else dow_hit


def _valid_hhmm(t: str) -> bool:
    return (len(t) == 5 and t[2] == ":" and t[:2].isdigit() and t[3:].isdigit()
            and 0 <= int(t[:2]) <= 23 and 0 <= int(t[3:]) <= 59)


def _public_notify(n: dict) -> dict:
    """返回给前端的通知配置（密码只留 has 标记，绝不外泄）"""
    e = dict(n.get("email") or {})
    e.pop("password", None)
    d = dict(n.get("dingtalk") or {})
    d.pop("secret", None)
    return {"channel": n.get("channel") or "none",
            "mode": n.get("mode") or "fail_only",
            "notify_lang": n.get("notify_lang") or n.get("lang") or "en-US",
            "email": {**e, "has_password": bool(e.get("password_ref"))},
            "dingtalk": {**d, "has_secret": bool(d.get("secret_ref"))}}


async def api_notify_save(request: Request):
    """保存通知配置（单通道：none/email/dingtalk；密码入 secrets）"""
    body = await request.json()
    channel = str(body.get("channel") or "none")
    mode = str(body.get("mode") or "fail_only")
    lang = str(body.get("notify_lang") or "")
    if lang and lang not in ("zh-CN", "en-US"):
        return _err("lang 必须是 zh-CN / en-US")
    if channel not in ("none", "email", "dingtalk"):
        return _err("通道必须是 none / email / dingtalk")
    if mode not in ("fail_only", "always"):
        return _err("模式必须是 fail_only / always")
    env = notify_mod.env_info()
    cfg = {"channel": channel, "mode": mode,
           **({"notify_lang": lang} if lang else {}),
           "email": dict(store.get_notify().get("email") or {}),
           "dingtalk": dict(store.get_notify().get("dingtalk") or {})}
    inc = body.get("email") or {}
    em = cfg["email"]
    for k in ("host", "port", "user", "from", "to"):
        if k in inc:
            em[k] = str(inc[k] or "").strip()
    if "ssl" in inc:
        em["ssl"] = bool(inc["ssl"])
    if inc.get("password"):
        ref = secrets_store.put(str(inc["password"]))
        old_ref = em.pop("password_ref", None)
        if old_ref:
            secrets_store.delete(old_ref)
        em["password_ref"] = ref
    incd = body.get("dingtalk") or {}
    dg = cfg["dingtalk"]
    for k in ("webhook",):
        if k in incd:
            dg[k] = str(incd[k] or "").strip()
    if incd.get("secret"):
        ref = secrets_store.put(str(incd["secret"]))
        old_ref = dg.pop("secret_ref", None)
        if old_ref:
            secrets_store.delete(old_ref)
        dg["secret_ref"] = ref
    if channel == "email" and not env["email"] and not (em.get("host") and em.get("to")):
        return _err("email 需要 host 与 to")
    if channel == "dingtalk" and not env["dingtalk"] and not dg.get("webhook"):
        return _err("钉钉需要 webhook")
    store.set_notify(cfg)
    logs.log("info", "sys", f"通知配置已保存（通道 {channel}，模式 {mode}）",
             code="notify_cfg", args={"ch": channel, "mode": mode})
    return {"ok": True, "notify": _public_notify(store.get_notify()), "notify_env": notify_mod.env_info()}


async def api_notify_test(request: Request):
    """发送测试通知：携带当前表单值（env 优先原则由 notify 模块内部裁决）"""
    body = await request.json()
    cfg = {"channel": str(body.get("channel") or "none"),
           "mode": str(body.get("mode") or "fail_only"),
           **({"notify_lang": str(body.get("notify_lang"))} if body.get("notify_lang") else {}),
           "email": dict(body.get("email") or {}),
           "dingtalk": dict(body.get("dingtalk") or {})}
    # 表单未带密码时沿用已存引用
    if not cfg["email"].get("password"):
        cfg["email"].pop("password", None)
        cfg["email"].update({k: v for k, v in (store.get_notify().get("email") or {}).items()
                             if k.endswith("_ref") or k in ("host", "port", "user", "from", "to", "ssl")})
    if not cfg["dingtalk"].get("secret"):
        cfg["dingtalk"].update({k: v for k, v in (store.get_notify().get("dingtalk") or {}).items()
                                if k.endswith("_ref") or k == "webhook"})
    # 测试消息同样跟随通知语言（env 优先，其次表单选择，最后存储值）
    _lang = (notify_mod.env_info().get("notify_lang") or cfg.get("notify_lang")
             or (store.get_notify() or {}).get("notify_lang") or "en-US")
    _d = i18n.STRINGS["zh" if str(_lang).lower().startswith("zh") else "en"]
    _stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        notify_mod.send(cfg, secrets_store, _d["ntest.subject"],
                        _d["ntest.body"].format(t=_stamp))
    except Exception as e:
        return _err(f"发送失败: {e}")
    logs.log("info", "sys", "测试通知已发送", code="notify_test")
    return {"ok": True}


async def api_logs_query(request: Request):
    """日志多维查询：级别/模块/关键词/日期范围 + 分页（新在前）"""
    q = request.query_params
    return logs.query(
        level=q.get("level") or None,
        module=q.get("module") or None,
        q=q.get("q") or None,
        date_from=q.get("from") or None,
        date_to=q.get("to") or None,
        page=q.get("page") or 1,
        page_size=q.get("page_size") or 50,
    )


async def api_logs_clear(request: Request):
    logs.clear()
    logs.log("info", "sys", "日志已清空", code="log_cleared")
    return {"ok": True}


async def api_logs_limit(request: Request):
    body = await request.json()
    v = store.set_log_limit(body.get("max"))
    logs.set_max(v)
    return {"ok": True, "max": v}


async def api_plan_schedule(request: Request):
    """任务计划：crond 表达式为真相（前端预设生成），进程内调度、改完即生效"""
    body = await request.json()
    enabled = bool(body.get("enabled"))
    t = str(body.get("time") or "").strip()
    if not _valid_hhmm(t):
        t = "05:00"
    preset = str(body.get("preset") or "daily")
    cron = str(body.get("cron") or "").strip()
    if not _cron_ok(cron):
        return _err("cron 表达式无效（分 时 日 月 周 五字段）")
    store.set_plan_patch({"schedule": {
        "enabled": enabled, "preset": preset, "cron": cron,
        "time": t,
        "weekday": int(body.get("weekday") or 1),
        "dom": int(body.get("dom") or 1),
    }})
    return {"ok": True, "plan": store.get_plan()}


async def api_plan_retention(request: Request):
    """保留时间：超过 N 天的存档在每次备份后真实清理（0 = 关闭）"""
    body = await request.json()
    try:
        days = int(body.get("days") or 0)
    except Exception:
        return _err("保留天数须为整数")
    if days < 0 or days > 3650:
        return _err("保留天数须在0-3650之间")
    store.set_plan_patch({"retention_days": days})
    return {"ok": True, "plan": store.get_plan()}


async def api_backup_history(request: Request):
    """历史存档清单（单 owner/请求）：前端按 owner 并行逐发、逐个到达即点亮，
    慢通道（samba 首挂、ssh 握手）不再拖住其余 owner 的展示"""
    body = await request.json()
    node = store.get_node(body.get("node_id")) if body.get("node_id") else None
    owner = str(body.get("owner") or "")
    if not node or not owner:
        return {"history": {}}
    dest = store.get_destination()
    if not dest:
        return {"history": {owner: []}}
    try:
        plan = backup_mod._resolve_plan(dest, secrets_store, DATA_DIR)
    except Exception as e:
        return {"history": {owner: []}, "error": str(e)[:200]}
    try:
        files = await asyncio.to_thread(backup_mod.archive_owner_files,
                                        plan, secrets_store, DATA_DIR, node["name"], owner)
    except Exception:
        files = []
    return {"history": {owner: files}}


async def api_backup_stop(request: Request):
    return backup_mod.stop_job()


async def api_fs_list(request: Request):
    """路径浏览：local=容器内 / ssh=目标机 / daemon=rsync 服务"""
    body = _merge_fs_creds(await request.json())
    try:
        return targets.list_entries(body, secrets_store, DATA_DIR)
    except Exception as e:
        return _err(str(e), 400)


async def api_fs_mkdir(request: Request):
    """在浏览目录下创建文件夹"""
    body = _merge_fs_creds(await request.json())
    try:
        return targets.mkdir_entry(body, secrets_store, DATA_DIR)
    except Exception as e:
        return _err(str(e), 400)


async def api_destination_save(request: Request):
    """单例 upsert：整个产品只有一个备份目的地"""
    body = await request.json()
    try:
        d = _build_destination(body, existing=store.get_destination())
    except ValueError as e:
        return _err(str(e))
    d = store.set_destination(d)
    # 兜底：保存为非 remote 类型时，固定挂载点若有残留挂载则卸掉
    if d.get("type") != "local_mount":
        try:
            targets.disconnect_mounted()
        except Exception:
            pass
    logs.log("info", "dest", f"已保存 {d.get('name')}（{d.get('type')}）",
             code="dest_saved", args={"name": d.get("name"), "type": d.get("type")})
    return _public_destination(d)


async def api_destination_disconnect(request: Request):
    """切换目的地类型 -> 卸载固定挂载点（未挂载则无操作）"""
    return targets.disconnect_mounted()


async def api_destination_clear(request: Request):
    if not store.clear_destination():
        return _err("尚未配置目的地", 404)
    return {"ok": True}


async def api_destination_probe(request: Request):
    """探测（可带 id 持久化健康；init=true 时写入哨兵）"""
    body = await request.json()
    dest = body.get("destination")
    did = body.get("id")
    if not dest:
        stored = store.get_destination()
        if not stored:
            return _err("尚未配置目的地", 400)
        dest = stored          # 未带 payload：探测已保存的单例（含凭据引用）
        did = did or stored.get("id")
    # 表单 payload 无明文密码（留空保持不变）-> 补存量引用，probe() 入口解析为明文
    if did and not dest.get("password"):
        saved = store.get_destination()
        if saved and saved.get("id") == did and saved.get("password_ref"):
            dest = {**dest, "password_ref": saved["password_ref"]}
    init = bool(body.get("init"))
    connect = bool(body.get("connect"))        # 「建立连接」
    # 已填 mirror 路径 -> 建立连接即做全量检查（含自动写哨兵）；
    # 未填路径 -> 纯连接验证（先连接、再浏览选路径）
    init_eff = init or (connect and bool((dest.get("source_path") or "").strip()))
    try:
        result = targets.probe(dest, secrets_store, DATA_DIR, init_eff,
                               keep_mounted=connect, connect_only=connect and not init_eff)
    except Exception as e:  # 连接/挂载类异常统一收敛为失败结果
        result = {"ok": False, "checks": {}, "errors": [str(e)]}
    if did and store.get_destination():
        store.set_destination_health({
            "ok": result["ok"], "checked_at": _now(),
            "errors": result["errors"], "checks": result["checks"],
        })
        result["health_saved"] = True
    return result


async def api_nodes_order(request: Request):
    """调整备份源顺序：数组顺序即显示顺序与备份执行顺序"""
    body = await request.json()
    if not store.reorder_nodes(body.get("ids") or []):
        return _err("顺序无效（节点集合不匹配）")
    return {"ok": True}


async def api_node_selection(request: Request):
    node = store.get_node(request.path_params["node_id"])
    if not node:
        return _err("节点不存在", 404)
    body = await request.json()
    sel = store.set_selection(node["id"], body.get("selection") or {})
    # A1：运行中不清理 mirror（正在 tar 的任务会读不到文件 -> 假失败）；全量收尾会兜底补清
    mirror_pruned = 0
    if not backup_mod.job_running():
        mirror_pruned = backup_mod.prune_unselected_mirror(store)
        if mirror_pruned:
            logs.log("info", "backup", f"选择已保存：清理取消任务的 mirror 数据 {mirror_pruned} 项（{node['name']}）",
                 code="sel_pruned", args={"n": mirror_pruned, "node": node["name"]})
    # A3：选中自身 config 卷 -> 警告（加密凭据 + master key 同卷，异地恢复无法解密）
    warn_cfg = any("dockerkeeper-config" in str(k) for k, v in (body.get("selection") or {}).items() if v)
    if warn_cfg:
        logs.log("warn", "backup",
                 "选择包含 DockerKeeper 自身 config 卷：内含加密凭据且 master key 同卷，异地恢复将无法解密；"
                 "建议排除该卷，或单独妥善保管 /data/.master.key", code="own_cfg_warn")
    return {"ok": True, "selection": sel, "saved_at": _now(),
            "mirror_pruned": mirror_pruned, "warn_own_cfg": warn_cfg}


async def index(request: Request):
    return FileResponse(os.path.join(WEB_DIR, "index.html"))


def _json(fn):
    """纯 Starlette 不会把 dict 转 JSONResponse（那是 FastAPI 的能力），这里统一包一层"""
    async def wrapper(request: Request):
        res = await fn(request)
        return res if isinstance(res, Response) else JSONResponse(res)
    wrapper.__name__ = fn.__name__
    return wrapper


routes = [
    Route("/api/health", _json(api_health)),
    Route("/api/i18n", _json(api_i18n)),
    Route("/api/config", _json(api_config)),
    Route("/api/settings", _json(api_settings), methods=["POST"]),
    Route("/api/nodes", _json(api_nodes_create), methods=["POST"]),
    Route("/api/nodes/{node_id}", _json(api_node_update), methods=["PUT"]),
    Route("/api/nodes/{node_id}", _json(api_node_delete), methods=["DELETE"]),
    Route("/api/nodes/{node_id}/probe", _json(api_node_probe), methods=["POST"]),
    Route("/api/nodes/{node_id}/browse", _json(api_node_browse)),
    Route("/api/nodes/{node_id}/stacks", _json(api_node_stacks)),
    Route("/api/nodes/{node_id}/compose", _json(api_node_compose)),
    Route("/api/nodes/{node_id}/selection", _json(api_node_selection), methods=["POST"]),
    Route("/api/nodes/order", _json(api_nodes_order), methods=["POST"]),
    Route("/api/destinations", _json(api_destination_save), methods=["POST"]),
    Route("/api/destinations/probe", _json(api_destination_probe), methods=["POST"]),
    Route("/api/fs/list", _json(api_fs_list), methods=["POST"]),
    Route("/api/backup/run", _json(api_backup_run), methods=["POST"]),
    Route("/api/backup/start", _json(api_backup_start), methods=["POST"]),
    Route("/api/backup/progress", _json(api_backup_progress)),
    Route("/api/backup/stop", _json(api_backup_stop), methods=["POST"]),
    Route("/api/backup/history", _json(api_backup_history), methods=["POST"]),
    Route("/api/notify", _json(api_notify_save), methods=["POST"]),
    Route("/api/notify/test", _json(api_notify_test), methods=["POST"]),
    Route("/api/plan/schedule", _json(api_plan_schedule), methods=["POST"]),
    Route("/api/plan/retention", _json(api_plan_retention), methods=["POST"]),
    Route("/api/logs", _json(api_logs_query)),
    Route("/api/logs/clear", _json(api_logs_clear), methods=["POST"]),
    Route("/api/logs/limit", _json(api_logs_limit), methods=["POST"]),
    Route("/api/fs/mkdir", _json(api_fs_mkdir), methods=["POST"]),
    Route("/api/destinations", _json(api_destination_clear), methods=["DELETE"]),
    Route("/api/destinations/disconnect", _json(api_destination_disconnect), methods=["POST"]),
    Mount("/static", app=StaticFiles(directory=WEB_DIR)),
    Route("/", index),
]

class StaticNoCacheMiddleware(BaseHTTPMiddleware):
    """全部响应强制回源校验（ETag/304）：静态资源防旧壳，API 防陈旧 JSON
    （无缓存头的 GET 会被浏览器启发式缓存——重排后 config 不刷新就是这么来的）"""

    async def dispatch(self, request, call_next):
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


async def _schedule_loop() -> None:
    """计划调度：进程内30秒轮询 cron 表达式 —— 每15分钟到每月（不跨年），改完即生效；
    去重键到分钟（每分钟至多触发一次），兼容旧的每日 HH:MM 字段"""
    while True:
        try:
            await asyncio.sleep(30)
            plan = store.get_plan() or {}
            sch = plan.get("schedule") or {}
            if not sch.get("enabled"):
                continue
            now = datetime.now()
            cron = str(sch.get("cron") or "").strip()
            if not cron:
                # 旧数据：只有每日 time 字段
                if not _valid_hhmm(str(sch.get("time") or "")):
                    continue
                hh, mm = sch["time"].split(":")
                cron = f"{int(mm)} {int(hh)} * * *"
            if not _cron_match(cron, now):
                continue
            key = now.strftime("%Y-%m-%d %H:%M")
            if str(plan.get("last_scheduled_at") or "") == key:
                continue
            store.set_plan_patch({"last_scheduled_at": key})   # 先占位：每分钟至多一次
            logs.log("info", "plan", f"到点触发全量备份 cron={cron}", code="sched_fire", args={"cron": cron})
            backup_mod.start_job(store, secrets_store, DATA_DIR, source="计划")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logs.log("error", "sys", f"计划调度异常: {e}", code="sched_err", args={"e": str(e)[:200]})
            continue   # 调度器不因单次异常死亡


@asynccontextmanager
async def _lifespan(_app):
    # 启动即配置日志存储并拉起计划调度器（当前 Starlette 版本已移除 add_event_handler -> 用 lifespan）
    logs.configure(DATA_DIR, store.get_log_limit())
    asyncio.create_task(_schedule_loop())
    yield


app = Starlette(routes=routes, lifespan=_lifespan)
app.add_middleware(StaticNoCacheMiddleware)
