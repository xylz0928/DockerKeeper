# 发现层：把 docker inspect 结果翻译成 UI 模型
# 关键规则（设计定稿）：
#   - 实际挂载永远以容器 inspect 为准，compose 声明只做参考
#   - 匿名卷身份锚定“容器内挂载目标”，任务名 = <Stack|容器>-<dest 扁平化>
#   - 命名卷任务名 = <Stack|容器>-<VolumeName>，同源多任务写不同目录 → 重复不冲突
#   - shared 只提醒不阻断；孤儿卷 = 存在但无任何容器挂载
import re
from collections import Counter, defaultdict

DB_ENGINES = [
    ("postgres", re.compile(r"(^|/)postgres(:|-|$)|postgres-")),
    ("mariadb", re.compile(r"mariadb", re.I)),
    ("mysql", re.compile(r"(^|/)mysql(:|$)", re.I)),
    ("mongo", re.compile(r"mongo", re.I)),
    ("redis", re.compile(r"(^|/)(redis|valkey)(:|$)", re.I)),
]
ANON_NAME_RE = re.compile(r"^[0-9a-f]{64}$")

# 功能性挂载：不建议备份，且不参与“共享”统计（localtime/docker.sock 这类不算 N 个容器共享）
FUNCTIONAL_EXACT = {"/etc/localtime", "/etc/hostname", "/etc/resolv.conf", "/etc/hosts",
                    "/etc/machine-id", "/etc/timezone"}
FUNCTIONAL_PREFIX = ("/dev/", "/sys/", "/proc/", "/run/")
# 各引擎的标准数据目录（命中则归入“数据库”模块）
DB_DATA_DESTS = {
    "mysql": {"/var/lib/mysql"}, "mariadb": {"/var/lib/mysql"},
    "postgres": {"/var/lib/postgresql/data"},
    "mongo": {"/data/db"}, "redis": {"/data"},
}


def detect_db(image: str) -> str | None:
    img = image or ""
    for name, rx in DB_ENGINES:
        if rx.search(img):
            return name
    return None


def _flatten(p: str) -> str:
    return (p or "").strip("/").replace("/", "_")


def analyze(containers: list, volumes: list, include_stopped: bool = True) -> dict:
    vol_by_name = {v.get("Name"): v for v in volumes}

    def is_anon(name: str) -> bool:
        v = vol_by_name.get(name) or {}
        labels = v.get("Labels") or {}
        return "com.docker.volume.anonymous" in labels or bool(ANON_NAME_RE.match(name))

    # ---- 挂载记录 ----
    mount_rows = []          # 扁平行（前端两种视图都吃它）
    identity_owners = defaultdict(set)   # 源身份 -> {容器}
    container_rows = []
    referenced_vols = set()

    def is_functional(src: str, dest: str = "") -> bool:
        # /opt/mirror = dkeeper 自身的 mirror 工作盘：全系统唯一被特殊对待为功能盘的 volume。
        # 无论其背后挂的是什么（宿主目录/第二块盘），一律不建议纳入备份（批量不勾、三态不计，可逐个确认）
        if dest == "/opt/mirror":
            return True
        if not src:
            return False
        # PHP 时区/配置注入（/opt/php_tz.ini -> /etc/php84/conf.d/... 这类）
        if dest.startswith("/etc/php") or src.endswith(".ini"):
            return True
        if src in FUNCTIONAL_EXACT:
            return True
        if any(src.startswith(p) for p in FUNCTIONAL_PREFIX):
            return True
        if src.endswith("/docker.sock") or src.endswith("/containerd/containerd.sock"):
            return True
        # 密钥类路径也归功能性（不建议备份，但允许勾选）
        return "/.ssh" in src or "/.gnupg" in src or "/.kube" in src

    for c in containers:
        state = ((c.get("State") or {}).get("Status")) or "unknown"
        if not include_stopped and state != "running":
            continue
        labels = (c.get("Config") or {}).get("Labels") or {}
        name = (c.get("Name") or "").lstrip("/")
        stack = labels.get("com.docker.compose.project")
        owner = stack or name
        image = (c.get("Config") or {}).get("Image") or ""
        engine = detect_db(image)
        mounts = []
        for m in c.get("Mounts") or []:
            kind = m.get("Type")
            dest = (m.get("Destination") or "").rstrip("/")
            if kind == "volume":
                vname = m.get("Name")
                if not vname:
                    continue
                referenced_vols.add(vname)
                anon = is_anon(vname)
                identity = f"volume:{vname}"
                task_name = f"{owner}-{_flatten(dest)}" if anon else f"{owner}-{vname}"
                if is_functional(vname, dest):
                    # 功能性卷（唯一特例：/opt/mirror）：独立模块，不进共享统计，不建议备份
                    row = {
                        "kind": "volume", "name": vname, "dest": dest, "source": m.get("Source"),
                        "anonymous": anon, "identity": f"functional:{vname}",
                        "task_name": task_name,
                        "category": "functional", "functional": True,
                    }
                else:
                    if engine and dest in DB_DATA_DESTS.get(engine, set()):
                        category = "database"
                    elif anon:
                        category = "anonymous"
                    else:
                        category = "volume"
                    identity_owners[identity].add(name)
                    row = {
                        "kind": "volume", "name": vname, "dest": dest, "source": m.get("Source"),
                        "anonymous": anon, "identity": identity, "task_name": task_name,
                        "category": category,
                    }
            elif kind == "bind":
                src = m.get("Source") or ""
                if is_functional(src, dest):
                    # 功能性挂载：独立模块，不进共享统计，不建议备份
                    row = {
                        "kind": "bind", "name": None, "dest": dest, "source": src,
                        "anonymous": False, "identity": f"functional:{src}",
                        "task_name": f"{owner}-{_flatten(src)}",
                        "category": "functional", "functional": True,
                    }
                else:
                    identity = f"bind:{src}"
                    identity_owners[identity].add(name)
                    row = {
                        "kind": "bind", "name": None, "dest": dest, "source": src,
                        "anonymous": False, "identity": identity,
                        "task_name": f"{owner}-{_flatten(src)}",
                        "category": "bind",
                    }
            else:
                continue
            row.update({"stack": stack, "container": name, "service": labels.get("com.docker.compose.service")})
            mounts.append(row)
            mount_rows.append(row)

        container_rows.append({
            "name": name,
            "image": image,
            "state": state,
            "stack": stack,
            "service": labels.get("com.docker.compose.service"),
            "config_files": labels.get("com.docker.compose.project.config_files"),
            "db_engine": engine,
            "mounts": mounts,
        })

    # ---- shared 标记（同一源身份被 ≥2 个容器挂载）----
    shared = {}
    for identity, owners in identity_owners.items():
        if len(owners) > 1:
            shared[identity] = sorted(owners)
    for row in mount_rows:
        owners = shared.get(row["identity"])
        row["shared_with"] = [o for o in owners if o != row["container"]] if owners else []
        row["shared"] = bool(owners)

    # ---- Stack 分组 ----
    stacks = defaultdict(list)
    standalone = []
    for c in container_rows:
        (stacks[c["stack"]] if c["stack"] else standalone).append(c["name"])

    # ---- 孤儿卷 ----
    orphans = []
    for name, v in vol_by_name.items():
        if name in referenced_vols:
            continue
        orphans.append({
            "name": name,
            "created": v.get("CreatedAt") or "",
            "driver": v.get("Driver"),
            "anonymous": is_anon(name),
            "labels": {k: val for k, val in (v.get("Labels") or {}).items()
                       if not k.startswith("com.docker.compose.") or k == "com.docker.compose.project"},
        })

    return {
        "containers": container_rows,
        "stacks": [{"name": k, "containers": v} for k, v in sorted(stacks.items())],
        "standalone": sorted(standalone),
        "shared_groups": [{"identity": k, "owners": v} for k, v in sorted(shared.items())],
        "orphans": sorted(orphans, key=lambda x: x["name"]),
        "stats": {
            "containers": len(container_rows),
            "mounts": len(mount_rows),
            "stacks": len(stacks),
            "anonymous": sum(1 for r in mount_rows if r["anonymous"]),
            "shared": len(shared),
            "orphans": len(orphans),
        },
    }
