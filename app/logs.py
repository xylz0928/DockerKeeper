"""结构化事件日志：JSONL 追加、上限裁剪、多维查询、清空。
日志绝不能影响业务：所有写/读异常一律静默。"""
import json
import os
import threading
from datetime import datetime

_path = "/data/logs/events.jsonl"
_max = 2000
_lock = threading.Lock()


def configure(data_dir: str, max_entries: int | None = None) -> None:
    global _path, _max
    _path = os.path.join(data_dir, "logs", "events.jsonl")
    if max_entries:
        set_max(max_entries)


def set_max(n) -> int:
    global _max
    try:
        _max = max(100, min(int(n), 50000))
    except Exception:
        _max = 2000
    return _max


def log(level: str, module: str, message, code: str | None = None, args: dict | None = None) -> None:
    # 结构化：code+args 供前端按当前语言渲染；msg 保留为写入时文本（检索与历史兼容）
    entry = {
        "t": datetime.now().astimezone().isoformat(timespec="seconds"),
        "level": level, "module": module, "msg": str(message)[:2000],
    }
    if code:
        entry["code"] = code
        entry["args"] = args or {}
    with _lock:
        try:
            os.makedirs(os.path.dirname(_path), exist_ok=True)
            with open(_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            with open(_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) > _max:
                with open(_path, "w", encoding="utf-8") as f:
                    f.writelines(lines[-_max:])
        except Exception:
            pass


def _read_all() -> list:
    try:
        with open(_path, "r", encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]
    except Exception:
        return []


# 模块 code <- 历史中文名（旧日志行的兼容集合）
MODULE_ALIASES = {
    "backup": ("备份",),
    "plan": ("计划",),
    "dest": ("目的地",),
    "sys": ("系统",),
}


def query(level=None, module=None, q=None, date_from=None, date_to=None,
          page=1, page_size=50) -> dict:
    items = _read_all()
    if level:
        items = [e for e in items if e.get("level") == level]
    if module:
        # 模块以 code 落盘（backup/plan/dest/sys）；兼容历史中文模块名（双向）
        names = {module} | set(MODULE_ALIASES.get(module, ()))
        for _code, _legacy in MODULE_ALIASES.items():
            if module in _legacy:
                names.add(_code)
        items = [e for e in items if e.get("module") in names]
    if q:
        ql = str(q).lower()
        items = [e for e in items
                 if ql in str(e.get("msg", "")).lower() or ql in str(e.get("module", "")).lower()]
    if date_from:
        items = [e for e in items if str(e.get("t", "")) >= str(date_from)]
    if date_to:
        items = [e for e in items if str(e.get("t", "")) <= str(date_to) + "T23:59:59"]
    items = list(reversed(items))            # 新在前
    total = len(items)
    try:
        page = max(1, int(page))
        page_size = max(1, min(int(page_size), 500))
    except Exception:
        page, page_size = 1, 50
    return {"total": total, "page": page, "page_size": page_size,
            "items": items[(page - 1) * page_size: page * page_size]}


def clear() -> bool:
    with _lock:
        try:
            os.remove(_path)
            return True
        except OSError:
            return False
