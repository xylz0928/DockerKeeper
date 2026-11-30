# 配置存储：settings / nodes / selections，JSON 落盘（0600，原子写）。
# 密钥字段只存 SecretStore 的 ref，明文永不出现在本文件。
import copy
import json
import os
import uuid

DEFAULT_CONFIG = {
    "settings": {"lang": "auto", "theme": "auto"},
    "nodes": [],
    "selections": {},   # node_id -> {task_name: true}
}

# 节点公开字段里以 _ref 结尾的是密钥引用；API 输出时转成 has_xxx 布尔
SECRET_FIELDS = ("password_ref", "api_key_ref", "key_paste_ref")


class ConfigStore:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, "config.json")
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self._data = json.load(f)
        else:
            self._data = copy.deepcopy(DEFAULT_CONFIG)
            self.save()
        # 迁移：早期 destinations 数组 → 单例（取最后一条）
        old_list = self._data.pop("destinations", None)
        if old_list and not self._data.get("destination"):
            self._data["destination"] = old_list[-1]
            self.save()

    @property
    def data(self) -> dict:
        return self._data

    def save(self) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    # ---------- settings ----------
    def get_settings(self) -> dict:
        return self._data.setdefault("settings", copy.deepcopy(DEFAULT_CONFIG["settings"]))

    def set_settings(self, patch: dict) -> dict:
        st = self.get_settings()
        for k in ("lang", "theme"):
            if k in patch and patch[k] in ("auto", "zh", "en", "light", "dark"):
                st[k] = patch[k]
        self.save()
        return st

    # ---------- nodes ----------
    def list_nodes(self) -> list[dict]:
        return self._data.get("nodes", [])

    def get_node(self, node_id: str) -> dict | None:
        for n in self._data.get("nodes", []):
            if n["id"] == node_id:
                return n
        return None

    def add_node(self, node: dict) -> dict:
        node["id"] = uuid.uuid4().hex[:12]
        node.setdefault("health", {"ok": None, "checked_at": None, "error": None})
        self._data.setdefault("nodes", []).append(node)
        self.save()
        return node

    def update_node(self, node_id: str, patch: dict) -> dict | None:
        node = self.get_node(node_id)
        if node is None:
            return None
        node.update(patch)
        self.save()
        return node

    def replace_node(self, node: dict) -> None:
        nodes = self._data.get("nodes", [])
        for i, n in enumerate(nodes):
            if n["id"] == node["id"]:
                nodes[i] = node
                break
        self.save()

    def delete_node(self, node_id: str) -> bool:
        nodes = self._data.get("nodes", [])
        gone = next((n for n in nodes if n["id"] == node_id), None)
        keep = [n for n in nodes if n["id"] != node_id]
        if len(keep) == len(nodes):
            return False
        self._data["nodes"] = keep
        self._data.get("selections", {}).pop(node_id, None)
        # 一并清掉该源的每任务状态账本，避免幽灵状态残留
        if gone and gone.get("name"):
            ts = (self._data.get("plan") or {}).get("task_status")
            if isinstance(ts, dict):
                ts.pop(gone["name"], None)
        self.save()
        return True

    def reorder_nodes(self, ids: list) -> bool:
        """按给定 id 顺序重排节点（数组顺序 = 显示顺序 = 备份执行顺序）"""
        cur = self.list_nodes()
        if not ids or sorted(ids) != sorted(n["id"] for n in cur):
            return False
        by = {n["id"]: n for n in cur}
        self._data["nodes"] = [by[i] for i in ids]
        self.save()
        return True

    # ---------- destination（备份目的地：单例，一个目标存储节点） ----------
    def get_destination(self) -> dict | None:
        return self._data.get("destination")

    def set_destination(self, d: dict) -> dict:
        cur = self._data.get("destination")
        if cur and not d.get("id"):
            d["id"] = cur["id"]
        if not d.get("id"):
            d["id"] = uuid.uuid4().hex[:12]
        self._data["destination"] = d
        self.save()
        return d

    def clear_destination(self) -> bool:
        if "destination" not in self._data:
            return False
        self._data.pop("destination", None)
        self.save()
        return True

    def set_destination_health(self, health: dict) -> None:
        d = self._data.get("destination")
        if d is not None:
            d["health"] = health
            self.save()

    # ---------- plan（手动/计划执行记录） ----------
    def get_plan(self) -> dict:
        return self._data.get("plan") or {}

    def set_plan_last_run(self, rec: dict) -> None:
        plan = self._data.setdefault("plan", {})
        # 覆盖前保全：把旧 last_run 的逐任务状态补进账本（只补缺失，不覆盖更新值）。
        # 否则"第一次全绿、第二次跑到一半终止"时旧记录被整体替换，未跑到的任务状态即丢失。
        old = plan.get("last_run") or {}
        ts = plan.setdefault("task_status", {})
        for r in (old.get("results") or []):
            node, task = r.get("node"), r.get("task")
            if not node or not task:
                continue
            bucket = ts.setdefault(node, {})
            if task in bucket:
                continue
            entry = {k: r[k] for k in ("status", "error", "code", "up_to_date", "note")
                     if k in r and r[k] is not None}
            entry["at"] = r.get("at") or old.get("at")
            bucket[task] = entry
        plan["last_run"] = rec
        self.save()

    def set_plan_last_manual(self, rec: dict) -> None:
        """单组/单任务手动执行的记录：单独保留，永远不覆盖 last_run（完整报告）"""
        plan = self._data.setdefault("plan", {})
        plan["last_manual"] = rec
        self.save()

    def record_task_status(self, node_name: str, rec: dict) -> None:
        """每任务状态账本：任务一结束立即写入并覆盖同名旧状态（直到该任务下次执行）。
        与 last_run（单次全量报告）解耦：范围执行、中途终止都逐项保留状态。"""
        task = str(rec.get("task") or "")
        if not node_name or not task:
            return
        plan = self._data.setdefault("plan", {})
        ts = plan.setdefault("task_status", {})
        bucket = ts.setdefault(node_name, {})
        entry = {k: rec[k] for k in ("status", "at", "error", "code", "up_to_date", "note")
                 if k in rec and rec[k] is not None}
        bucket[task] = entry
        # 容量护栏：容器/卷改名会留下永不重跑的旧条目，超限按时间淘汰最旧
        if len(bucket) > 500:
            for k in sorted(bucket, key=lambda t: str(bucket[t].get("at") or ""))[:len(bucket) - 500]:
                bucket.pop(k, None)
        self.save()

    def get_log_limit(self) -> int:
        try:
            return int(self._data.get("log_limit") or 2000)
        except Exception:
            return 2000

    def set_log_limit(self, n) -> int:
        try:
            v = max(100, min(int(n), 50000))
        except Exception:
            v = 2000
        self._data["log_limit"] = v
        self.save()
        return v

    def get_notify(self) -> dict:
        return self._data.get("notify") or {}

    def set_notify(self, cfg: dict) -> dict:
        self._data["notify"] = cfg
        self.save()
        return cfg

    def set_plan_patch(self, patch: dict) -> None:
        plan = self._data.setdefault("plan", {})
        plan.update(patch or {})
        self.save()

    # ---------- selections ----------
    def get_selection(self, node_id: str) -> dict:
        return self._data.setdefault("selections", {}).get(node_id, {})

    def set_selection(self, node_id: str, sel: dict) -> dict:
        clean = {str(k): bool(v) for k, v in (sel or {}).items()}
        self._data.setdefault("selections", {})[node_id] = clean
        self.save()
        return clean
