# 三传输层：ssh（系统 ssh + askpass）/ unix socket / Portainer API
# 统一接口：await probe() -> dict，await fetch(endpoint_id=None) -> {containers, volumes}
# 所有失败抛 AccessError(kind, message)，kind ∈ connect|auth|timeout|http|parse|config
import asyncio
import json
import shlex
import os
import subprocess
import tempfile
import time

import httpx


class AccessError(Exception):
    def __init__(self, kind: str, message: str):
        self.kind = kind
        super().__init__(message)


def _secret(node: dict, field: str, store) -> str | None:
    return store.get(node.get(field))


# --------------------------------------------------------------------------
# SSH：凭据绝不进 argv —— 私钥/密码写 /dev/shm 临时文件(0600)，密码经 askpass 读取
# --------------------------------------------------------------------------
class SshAccess:
    def __init__(self, node: dict, secrets, data_dir: str):
        self.node = node
        self.cfg = node.get("ssh") or {}
        self.secrets = secrets
        self.data_dir = data_dir
        self.user = self.cfg.get("user") or "root"
        self.docker_cmd = (self.cfg.get("docker_cmd") or "docker").strip() or "docker"

    # ---- 连接目标（粘滞：active_path 只在探测时切换）----
    def _targets(self) -> list[tuple[str, str, int]]:
        out = [("primary", self.cfg.get("primary_host"), int(self.cfg.get("primary_port") or 22))]
        if self.cfg.get("backup_host"):
            out.append(("backup", self.cfg.get("backup_host"), int(self.cfg.get("backup_port") or 22)))
        active = self.node.get("active_path")
        if active == "backup" and len(out) > 1:
            out = [out[1], out[0]]
        return out

    def _build(self, path_name: str):
        """返回 (ssh 位置参数前缀, env, 临时文件列表)"""
        opts = [
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "UserKnownHostsFile=" + os.path.join(self.data_dir, "known_hosts"),
            "-o", "LogLevel=ERROR",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=3",
            "-o", "BatchMode=no",
        ]
        env = dict(os.environ)
        tmp: list[str] = []
        auth_type = self.cfg.get("auth_type") or "key_path"

        def shm(content: str, mode: int, suffix: str) -> str:
            fd, p = tempfile.mkstemp(prefix="dockerkeeper_", suffix=suffix, dir="/dev/shm")
            os.write(fd, content.encode())
            os.close(fd)
            os.chmod(p, mode)
            tmp.append(p)
            return p

        if auth_type == "key_path":
            # 本机SSH密钥：容器内的密钥文件路径（通常经挂载映射宿主 key，挂载只是供给方式）
            path = self.cfg.get("key_path") or ""
            if not path or not os.path.exists(path):
                raise AccessError("config", f"密钥文件不存在: {path or '(未填写)'}")
            opts += ["-i", path, "-o", "IdentitiesOnly=yes", "-o", "PasswordAuthentication=no"]
        elif auth_type == "key_paste":
            pem = _secret(self.node, "key_paste_ref", self.secrets)
            if not pem:
                raise AccessError("config", "私钥未配置或无法解密")
            p = shm(pem if pem.endswith("\n") else pem + "\n", 0o600, ".pem")
            opts += ["-i", p, "-o", "IdentitiesOnly=yes", "-o", "PasswordAuthentication=no"]
        elif auth_type == "password":
            pw = _secret(self.node, "password_ref", self.secrets)
            if not pw:
                raise AccessError("config", "密码未配置或无法解密")
            pw_file = shm(pw, 0o600, ".pw")
            ask = shm(f"#!/bin/sh\ncat '{pw_file}'\n", 0o700, ".askpass")
            env["SSH_ASKPASS"] = ask
            env["SSH_ASKPASS_REQUIRE"] = "force"
            env.setdefault("DISPLAY", ":0")
            opts += [
                "-o", "PreferredAuthentications=password,keyboard-interactive",
                "-o", "PubkeyAuthentication=no",
            ]
        else:
            raise AccessError("config", f"未知认证方式: {auth_type}")

        for name, host, port in self._targets():
            if name == path_name:
                opts += ["-p", str(port)]
                location = f"{self.user}@{host}"
                return location, opts, env, tmp
        raise AccessError("config", "无可用连接地址")

    def _run(self, path_name: str, remote_cmd: str, timeout: int, on_bytes=None):
        location, opts, env, tmp = self._build(path_name)
        try:
            if on_bytes is None:
                proc = subprocess.run(
                    ["ssh", *opts, location, remote_cmd],
                    env=env, capture_output=True, text=True, timeout=timeout,
                )
            else:
                # 流式：边收 stdout 边回调字节（dump 子进度），超时整体兜底
                import select as _select
                p = subprocess.Popen(["ssh", *opts, location, remote_cmd],
                                     env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)
                out = bytearray()
                deadline = time.monotonic() + timeout
                while True:
                    ready, _w, _x = _select.select([p.stdout], [], [], 1.0)
                    if ready:
                        chunk = p.stdout.read1(65536)
                        if not chunk:
                            break
                        out += chunk
                        on_bytes(len(chunk))
                    if p.poll() is not None and not ready:
                        rest = p.stdout.read()
                        if rest:
                            out += rest
                            on_bytes(len(rest))
                        break
                    if time.monotonic() > deadline:
                        p.kill()
                        raise AccessError("timeout", f"ssh 执行超时({timeout}s): {remote_cmd[:80]}")
                err = p.stderr.read().decode(errors="replace")
                p.wait()
                proc = subprocess.CompletedProcess(args="", returncode=p.returncode,
                                                   stdout=out.decode(errors="replace"),
                                                   stderr=err)
        except subprocess.TimeoutExpired:
            raise AccessError("timeout", f"ssh 执行超时({timeout}s): {remote_cmd[:80]}")
        finally:
            for p in tmp:
                try:
                    os.unlink(p)
                except OSError:
                    pass
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            low = err.lower()
            if "timed out" in low or "banner" in low:
                kind = "timeout"
            elif "permission denied" in low or "authentication" in low:
                kind = "auth"
            elif "host identification has changed" in low or "remote host identification has changed" in low:
                kind = "auth"
            else:
                kind = "connect"
            raise AccessError(kind, err[:600] or f"ssh rc={proc.returncode}")
        return proc.stdout

    # ---- 探测（按序试主/备，成功即粘滞）----
    def _probe_sync(self) -> dict:
        errors = []
        tried = []
        for name, host, port in self._targets():
            tried.append(name)
            try:
                t0 = time.time()
                out = self._run(name, f"{self.docker_cmd} version --format '{{{{json .}}}}'", timeout=25)
                info = json.loads(out.strip().splitlines()[-1])
                srv = info.get("Server") or {}
                cli = info.get("Client") or {}
                ver = srv.get("Version") or cli.get("Version") or "?"
                api = srv.get("ApiVersion") or cli.get("ApiVersion") or "?"
                return {
                    "ok": True,
                    "path": name,
                    "server": f"docker {ver} / API {api}",
                    "duration_ms": int((time.time() - t0) * 1000),
                }
            except AccessError as e:
                errors.append(f"[{name}] {e.kind}: {e}")
            except json.JSONDecodeError:
                errors.append(f"[{name}] parse: docker version 输出不是 JSON")
        raise AccessError("connect", "；".join(errors) or "无可用地址")

    # ---- 采集：2~3 条命令拿全量 inspect（不 grep 文本，只吃 JSON）----
    def _fetch_sync(self, endpoint_id=None) -> dict:
        path = self.node.get("active_path") or "primary"
        dc = self.docker_cmd
        ids_out = self._run(path, f"{dc} ps -aq", timeout=30)
        ids = ids_out.split()
        if ids:
            containers = json.loads(self._run(path, f"{dc} ps -aq | xargs {dc} inspect", timeout=90))
        else:
            containers = []
        vol_out = self._run(path, f"{dc} volume ls -q", timeout=30)
        names = vol_out.split()
        if names:
            volumes = json.loads(self._run(path, f"{dc} volume ls -q | xargs {dc} volume inspect", timeout=60))
        else:
            volumes = []
        return {"containers": containers, "volumes": volumes}

    def read_file_sync(self, path: str) -> str:
        """读取节点上的文本文件（compose yaml 等）——路径来自 inspect label，仍做白名单校验"""
        if not path.startswith("/") or ".." in path or "\n" in path or len(path) > 4096:
            raise AccessError("config", "非法文件路径")
        out = self._run(self.node.get("active_path") or "primary",
                        f"cat {shlex.quote(path)}", timeout=20)
        if len(out) > 512_000:
            out = out[:512_000] + "\n... (truncated)"
        return out

    async def read_file(self, path: str) -> str:
        return await asyncio.to_thread(self.read_file_sync, path)

    async def probe(self) -> dict:
        return await asyncio.to_thread(self._probe_sync)

    async def fetch(self, endpoint_id=None) -> dict:
        return await asyncio.to_thread(self._fetch_sync)

    async def endpoints(self):
        return None

    async def stacks(self):
        return None


# --------------------------------------------------------------------------
# Unix socket：仅本地，只读白名单路径由调用方（discovery）保证
# --------------------------------------------------------------------------
class SocketAccess:
    def __init__(self, node: dict, secrets, data_dir: str):
        self.path = (node.get("socket") or {}).get("path") or "/var/run/docker.sock"
        if not os.path.exists(self.path):
            raise AccessError("config", f"socket 不存在: {self.path}")
        self.client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=self.path),  # AsyncClient 必须用 Async 版（HTTPTransport 无 handle_async_request）
            base_url="http://docker",
            timeout=httpx.Timeout(30.0),
        )

    async def _get(self, path: str, params: dict | None = None):
        try:
            r = await self.client.get(path, params=params)
        except httpx.HTTPError as e:
            raise AccessError("connect", f"socket 请求失败: {e}")
        if r.status_code >= 400:
            raise AccessError("http", f"{path} -> HTTP {r.status_code}: {r.text[:200]}")
        return r.json()

    async def probe(self) -> dict:
        t0 = time.time()
        v = await self._get("/version")
        return {
            "ok": True,
            "path": "socket",
            "server": f"docker {v.get('Version', '?')} / API {v.get('ApiVersion', '?')}",
            "duration_ms": int((time.time() - t0) * 1000),
        }

    async def fetch(self, endpoint_id=None) -> dict:
        summaries = await self._get("/containers/json", {"all": "true"})
        sem = asyncio.Semaphore(10)

        async def one(c):
            async with sem:
                return await self._get(f"/containers/{c['Id']}/json")

        containers = await asyncio.gather(*(one(c) for c in summaries))
        volumes = await self._get("/volumes")
        if isinstance(volumes, dict):   # Docker API: {"Volumes": [...], "Warnings": [...]}
            volumes = volumes.get("Volumes") or []
        return {"containers": list(containers), "volumes": volumes}

    async def endpoints(self):
        return None

    async def stacks(self):
        return None

    async def archive_to_file(self, container: str, path: str, dest_file: str) -> int:
        """Docker Archive API：把容器内路径打成 tar 流写入本地文件（引擎数据面之一）"""
        from urllib.parse import quote
        q = quote(container, safe="")
        try:
            async with self.client.stream("GET", f"/containers/{q}/archive", params={"path": path}) as r:
                if r.status_code >= 400:
                    body = await r.aread()
                    raise AccessError("http", f"archive {path} -> HTTP {r.status_code}: {body[:200]!r}")
                size = 0
                with open(dest_file, "wb") as f:
                    async for chunk in r.aiter_bytes(65536):
                        f.write(chunk)
                        size += len(chunk)
                return size
        except httpx.HTTPError as e:
            raise AccessError("connect", f"archive 传输失败: {e}")

    async def archive_chunks(self, container: str, path: str):
        """Archive API 流式版：yield tar 字节（边收边解压，不落中转盘）"""
        from urllib.parse import quote
        q = quote(container, safe="")
        try:
            async with self.client.stream("GET", f"/containers/{q}/archive", params={"path": path}) as r:
                if r.status_code >= 400:
                    body = await r.aread()
                    raise AccessError("http", f"archive {path} -> HTTP {r.status_code}: {body[:200]!r}")
                async for chunk in r.aiter_bytes(65536):
                    yield chunk
        except httpx.HTTPError as e:
            raise AccessError("connect", f"archive 传输失败: {e}")

    async def exec_capture(self, container: str, cmd: list, on_bytes=None):
        """容器内执行命令，返回 (rc, stdout, stderr)：docker exec 多路复用流按帧解包"""
        from urllib.parse import quote
        q = quote(container, safe="")
        r = await self.client.post(f"/containers/{q}/exec",
                                   json={"AttachStdout": True, "AttachStderr": True, "Cmd": cmd})
        if r.status_code >= 400:
            raise AccessError("http", f"exec 创建失败 HTTP {r.status_code}: {r.text[:200]}")
        exec_id = (r.json() or {}).get("Id")
        if not exec_id:
            raise AccessError("http", "exec 创建失败：无 Id")
        async with self.client.stream("POST", f"/exec/{exec_id}/start",
                                      json={"Detach": False, "Tty": False}) as sr:
            if sr.status_code >= 400:
                body = await sr.aread()
                raise AccessError("http", f"exec 启动失败 HTTP {sr.status_code}: {body[:200]!r}")
            # 增量帧解析：stdout 字节边收边回调（dump 子进度实时性）
            out, err = bytearray(), bytearray()
            buf = bytearray()
            async for chunk in sr.aiter_bytes():
                buf += chunk
                while len(buf) >= 8:                # 帧: [type][0,0,0][len BE32] payload
                    ln = int.from_bytes(buf[4:8], "big")
                    if len(buf) < 8 + ln:
                        break                       # 半帧：等下一块
                    payload = bytes(buf[8:8 + ln])
                    typ = buf[0]
                    del buf[:8 + ln]
                    if typ == 1:
                        out += payload
                        if on_bytes:
                            on_bytes(len(payload))
                    elif typ == 2:
                        err += payload
        ir = await self.client.get(f"/exec/{exec_id}/json")
        rc = (ir.json() or {}).get("ExitCode", -1) if ir.status_code < 400 else -1
        return rc, out.decode(errors="replace"), err.decode(errors="replace")


# --------------------------------------------------------------------------
# Portainer API：发现层（endpoint 代理可读多个节点的 docker API）
# --------------------------------------------------------------------------
class PortainerAccess:
    def __init__(self, node: dict, secrets, data_dir: str):
        cfg = node.get("portainer") or {}
        url = (cfg.get("api_url") or "").rstrip("/")
        if not url:
            raise AccessError("config", "未填写 API 地址")
        key = _secret(node, "api_key_ref", secrets)
        if not key:
            raise AccessError("config", "API Key 未配置或无法解密")
        self.client = httpx.AsyncClient(
            base_url=url,
            headers={"X-Api-Key": key},
            verify=not cfg.get("skip_tls"),
            timeout=httpx.Timeout(30.0),
        )

    async def _get(self, path: str, params: dict | None = None):
        try:
            r = await self.client.get(path, params=params)
        except httpx.HTTPError as e:
            raise AccessError("connect", f"请求失败: {e}")
        if r.status_code in (401, 403):
            raise AccessError("auth", f"HTTP {r.status_code}：API Key 无效或权限不足")
        if r.status_code >= 400:
            raise AccessError("http", f"{path} -> HTTP {r.status_code}: {r.text[:200]}")
        return r.json()

    async def probe(self) -> dict:
        t0 = time.time()
        st = await self._get("/api/status")
        eps = await self._get("/api/endpoints")
        return {
            "ok": True,
            "path": "api",
            "server": f"Portainer {st.get('Version', '?')}，{len(eps)} 个 endpoint",
            "duration_ms": int((time.time() - t0) * 1000),
            "endpoints": [{"id": e.get("Id"), "name": e.get("Name"), "url": e.get("URL")} for e in eps],
        }

    async def endpoints(self):
        eps = await self._get("/api/endpoints")
        return [{"id": e.get("Id"), "name": e.get("Name"), "url": e.get("URL")} for e in eps]

    async def stack_file(self, stack_id) -> str:
        d = await self._get(f"/api/stacks/{stack_id}/file")
        return d.get("StackFileContent") or ""

    async def stacks(self):
        stacks = await self._get("/api/stacks")
        return [
            {"id": s.get("Id"), "name": s.get("Name"), "endpoint_id": s.get("EndpointId"), "type": s.get("Type")}
            for s in stacks
        ]

    async def fetch(self, endpoint_id=None) -> dict:
        eps = await self.endpoints()
        if not eps:
            raise AccessError("config", "该 Portainer 没有可用 endpoint")
        if endpoint_id is None:
            endpoint_id = eps[0]["id"]
        base = f"/api/endpoints/{endpoint_id}/docker"
        summaries = await self._get(f"{base}/containers/json", {"all": "true"})
        sem = asyncio.Semaphore(10)

        async def one(c):
            async with sem:
                return await self._get(f"{base}/containers/{c['Id']}/json")

        containers = await asyncio.gather(*(one(c) for c in summaries))
        volumes = await self._get(f"{base}/volumes")
        if isinstance(volumes, dict):   # Docker API: {"Volumes": [...], "Warnings": [...]}
            volumes = volumes.get("Volumes") or []
        return {"containers": list(containers), "volumes": volumes}

    async def archive_to_file(self, container: str, path: str, dest_file: str) -> int:
        """经 Portainer endpoint 代理调 Docker Archive API（tar 流 -> 本地文件）"""
        from urllib.parse import quote
        eps = await self.endpoints()
        if not eps:
            raise AccessError("config", "该 Portainer 没有可用 endpoint")
        base = f"/api/endpoints/{eps[0]['id']}/docker"
        q = quote(container, safe="")
        try:
            async with self.client.stream("GET", f"{base}/containers/{q}/archive", params={"path": path}) as r:
                if r.status_code >= 400:
                    body = await r.aread()
                    raise AccessError("http", f"archive {path} -> HTTP {r.status_code}: {body[:200]!r}")
                size = 0
                with open(dest_file, "wb") as f:
                    async for chunk in r.aiter_bytes(65536):
                        f.write(chunk)
                        size += len(chunk)
                return size
        except httpx.HTTPError as e:
            raise AccessError("connect", f"archive 传输失败: {e}")

    async def stack_compose(self, stack_name: str) -> str:
        """取栈的 compose yaml 全文：按名定位 id -> 复用现成 stack_file 端点（/stacks/{id}/file）"""
        eps = await self.endpoints()
        ep_ids = {e["id"] for e in eps}
        stacks = await self.stacks()
        cand = [x for x in stacks
                if x.get("name") == stack_name
                and (not ep_ids or x.get("endpoint_id") in ep_ids)]
        if not cand:
            cand = [x for x in stacks if x.get("name") == stack_name]
        if not cand:
            raise AccessError("config", f"Portainer 未找到 stack: {stack_name}")
        content = await self.stack_file(cand[0]["id"])
        if not content or not content.strip():
            raise AccessError("config", "compose 内容为空")
        return content

    async def archive_chunks(self, container: str, path: str):
        """Archive API 流式版（经 Portainer endpoint 代理）：yield tar 字节"""
        from urllib.parse import quote
        eps = await self.endpoints()
        if not eps:
            raise AccessError("config", "该 Portainer 没有可用 endpoint")
        base = f"/api/endpoints/{eps[0]['id']}/docker"
        q = quote(container, safe="")
        try:
            async with self.client.stream("GET", f"{base}/containers/{q}/archive", params={"path": path}) as r:
                if r.status_code >= 400:
                    body = await r.aread()
                    raise AccessError("http", f"archive {path} -> HTTP {r.status_code}: {body[:200]!r}")
                async for chunk in r.aiter_bytes(65536):
                    yield chunk
        except httpx.HTTPError as e:
            raise AccessError("connect", f"archive 传输失败: {e}")

    async def exec_capture(self, container: str, cmd: list, on_bytes=None):
        """容器内执行（经 Portainer endpoint 代理），返回 (rc, stdout, stderr)"""
        from urllib.parse import quote
        eps = await self.endpoints()
        if not eps:
            raise AccessError("config", "该 Portainer 没有可用 endpoint")
        base = f"/api/endpoints/{eps[0]['id']}/docker"
        q = quote(container, safe="")
        r = await self.client.post(f"{base}/containers/{q}/exec",
                                   json={"AttachStdout": True, "AttachStderr": True, "Cmd": cmd})
        if r.status_code >= 400:
            raise AccessError("http", f"exec 创建失败 HTTP {r.status_code}: {r.text[:200]}")
        exec_id = (r.json() or {}).get("Id")
        if not exec_id:
            raise AccessError("http", "exec 创建失败：无 Id")
        async with self.client.stream("POST", f"{base}/exec/{exec_id}/start",
                                      json={"Detach": False, "Tty": False}) as sr:
            if sr.status_code >= 400:
                body = await sr.aread()
                raise AccessError("http", f"exec 启动失败 HTTP {sr.status_code}: {body[:200]!r}")
            # 增量帧解析：stdout 字节边收边回调（dump 子进度实时性）
            out, err = bytearray(), bytearray()
            buf = bytearray()
            async for chunk in sr.aiter_bytes():
                buf += chunk
                while len(buf) >= 8:                # 帧: [type][0,0,0][len BE32] payload
                    ln = int.from_bytes(buf[4:8], "big")
                    if len(buf) < 8 + ln:
                        break                       # 半帧：等下一块
                    payload = bytes(buf[8:8 + ln])
                    typ = buf[0]
                    del buf[:8 + ln]
                    if typ == 1:
                        out += payload
                        if on_bytes:
                            on_bytes(len(payload))
                    elif typ == 2:
                        err += payload
        ir = await self.client.get(f"{base}/exec/{exec_id}/json")
        rc = (ir.json() or {}).get("ExitCode", -1) if ir.status_code < 400 else -1
        return rc, out.decode(errors="replace"), err.decode(errors="replace")


def make_access(node: dict, secrets, data_dir: str):
    t = node.get("type")
    if t == "ssh":
        return SshAccess(node, secrets, data_dir)
    if t == "socket":
        return SocketAccess(node, secrets, data_dir)
    if t == "portainer":
        return PortainerAccess(node, secrets, data_dir)
    raise AccessError("config", f"未知节点类型: {t}")
