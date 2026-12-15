"""写操作存档回执：独立记录每次新增/修改/删除，与主数据库分开存到 GitHub。
即使 kitchen.db 被旧备份恢复覆盖，这份存档仍在——能回答「我改过什么、系统接没接到」。
"""
import os
import json
import time
import threading
import base64
from datetime import datetime

ARCHIVE_FILE = "change_archive.jsonl"   # GitHub 仓库独立路径（不叫 kitchen.db，恢复逻辑不碰它）
_local_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ARCHIVE_FILE)
_lock = threading.Lock()
MAX_LINES = 2000   # 存档上限，超过保留最近这些（防止无限膨胀）


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _trim():
    try:
        with open(_local_path, encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > MAX_LINES:
            with open(_local_path, "w", encoding="utf-8") as f:
                f.writelines(lines[-MAX_LINES:])
    except Exception:
        pass


def record(action, order_id=None, customer=None, date=None, before=None, after=None,
           backup=None, operator=None, note=None):
    """追加一条存档记录，返回该条（供接口回执用）。"""
    entry = {
        "ts": _now(), "epoch": round(time.time(), 3),
        "action": action, "order_id": order_id, "customer": customer, "date": date,
        "before": before, "after": after, "backup": backup,
        "operator": operator, "note": note,
    }
    try:
        with _lock:
            with open(_local_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            _trim()
    except Exception as e:
        print("[archive] 记录失败:", e)
    return entry


def read_all(limit=500):
    """读存档（新的在后）。"""
    if not os.path.exists(_local_path):
        return []
    try:
        with _lock:
            with open(_local_path, encoding="utf-8") as f:
                rows = [json.loads(l) for l in f if l.strip()]
        return rows[-limit:]
    except Exception:
        return []


def summary():
    rows = read_all()
    return {"total": len(rows), "last": rows[-1] if rows else None}


def push_to_github():
    """把存档推到 GitHub 独立路径。复用 db_backup 的 API 封装（带 sha 更新）。"""
    import db_backup as B
    if not B.GITHUB_TOKEN or not os.path.exists(_local_path):
        return False
    try:
        with open(_local_path, "rb") as f:
            content = base64.b64encode(f.read()).decode()
        info = B._github_api("GET", ARCHIVE_FILE)
        sha = info.get("sha") if info else None
        data = {"message": "auto: write archive", "content": content, "branch": B.GITHUB_BRANCH}
        if sha:
            data["sha"] = sha
        result = B._github_api("PUT", ARCHIVE_FILE, data=data)
        return bool(result)
    except Exception as e:
        print("[archive] 推送 GitHub 失败:", e)
        return False


def pull_from_github():
    """启动时从 GitHub 拉存档（若本地没有或更旧）。"""
    import db_backup as B
    if not B.GITHUB_TOKEN:
        return False
    try:
        info = B._github_api("GET", ARCHIVE_FILE)
        if not info or "content" not in info:
            return False
        content = base64.b64decode(info["content"]).decode("utf-8")
        with _lock:
            with open(_local_path, "w", encoding="utf-8") as f:
                f.write(content)
        return True
    except Exception as e:
        print("[archive] 拉取存档失败:", e)
        return False
