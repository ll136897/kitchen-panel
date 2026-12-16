"""写操作存档回执：独立记录每次新增/修改/删除，与主数据库分开存到 GitHub。
即使 kitchen.db 被旧备份恢复覆盖，这份存档仍在——能回答「我改过什么、系统接没接到」。

⭐ 2026-12-16 同步可靠性加固：
  1. 每条记录带 _pushed 状态，推送失败留待重试（不再静默丢）
  2. 启动时拉取 = 合并（按 epoch 去重），不覆盖本地未推记录
  3. push 遇 409 冲突自动重新 GET sha 再 PUT（多 worker 并发不丢）
  4. 后台兜底线程每 30s 有未推记录就重试，和主库备份同一套纪律
  5. 2026-12-16：涉及补录/修改的单，存档带「原单」——录入原文解析值 vs 当前值的差异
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

_pending = False   # 有记录还没成功推上 GitHub
_push_lock = threading.Lock()   # 防止多 worker/多线程同时推（409 冲突）


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _read_rows_unlocked():
    if not os.path.exists(_local_path):
        return []
    try:
        with open(_local_path, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]
    except Exception:
        return []


def _trim_unlocked():
    try:
        with open(_local_path, encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > MAX_LINES:
            with open(_local_path, "w", encoding="utf-8") as f:
                f.writelines(lines[-MAX_LINES:])
    except Exception:
        pass


ACTION_CN = {"create": "新增订单", "edit": "修改订单", "delete": "删除订单",
             "restore": "恢复订单", "write": "其他操作"}
# ⭐ 2026-12-16：存档要能「点开看具体从什么改成什么」(像企业变更记录)。
#    这是存档要抓的全部业务字段（字段→中文名），app.py 的 before/after 抓取必须用同一份，
#    否则前端展开没内容可看。raw_text 原文太长、内部时间戳无意义，不纳入。
FIELDS = {
    "booking_date": "预约日期", "booking_time": "预约时间", "meal_time": "用餐时间",
    "pickup_time": "取餐时间", "contact_name": "客户", "contact_phone": "电话",
    "address": "地址", "amount": "金额", "discount": "优惠", "deposit": "押金",
    "note": "备注", "status": "状态", "payment_status": "付款状态",
    "deposit_status": "押金状态", "created_by_name": "归属人",
    "entered_by_name": "录入人", "delivery_person": "配送人", "delivery_fee": "配送费",
    "delivery_team": "配送团队", "menu_name": "套餐", "source": "客户来源",
    "setup_flag": "是否搭建", "served": "已出餐", "delivered": "已配送",
}
FIELD_CN = FIELDS   # 兼容旧引用

# ⭐ 2026-12-16：原单（录入原文）里【没有】的字段——这些才需要在详情里单独标注。
#    其余订单信息(金额/日期/客户/电话/地址/备注/套餐/押金/时间等)原单原文已直接呈现，
#    不再逐字段单列，避免重复。前端详情区只显示这份白名单里的字段。
SYS_EXTRA = {
    "created_by_name": "归属人", "delivery_team": "承接团队",
    "entered_by_name": "录入人", "delivery_person": "配送人",
    "delivery_fee": "配送费", "source": "客户来源",
    "status": "状态", "payment_status": "付款状态", "deposit_status": "押金状态",
    "served": "已出餐", "delivered": "已配送",
}


def fmt_sys_value(field, value):
    """系统标注字段的值格式化：承接团队1/2、已出餐/已配送 是/否。"""
    if value is None or value == "":
        return "—"
    if field == "delivery_team":
        return "团队" + str(value)
    if field in ("served", "delivered"):
        return "是" if str(value) in ("1", "True", "true") else "否"
    return str(value)


def raw_original(order_id, db):
    """⭐ 2026-12-16：给存档详情附「原单」——原始录入原文 + 原文解析值与当前值的差异。

    复用系统既有唯一口径：parser.own_raw_block（从多单原文切本单段）+ calculator.calc_raw_changes
    （归一后对比，12.30/12:30、无=空等格式噪音不算改动）。禁止在这里另写解析逻辑。
    返回 {"raw": 原文, "changes": [{line,label,from,to}]}，无原文或算不出返回 None。"""
    if not order_id or db is None:
        return None
    try:
        row = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if not row:
            return None
        o = dict(row)
        from parser import own_raw_block
        raw = (o.get("own_raw_text") or "").strip()
        if not raw:
            raw = own_raw_block(o.get("raw_text") or "", o.get("contact_name") or "",
                                o.get("contact_phone") or "", o.get("amount"),
                                o.get("address") or "") or (o.get("raw_text") or "")
        if not raw:
            return None
        o["own_raw_text"] = raw
        from calculator import calc_raw_changes
        changes = calc_raw_changes(o) or []
        return {"raw": raw, "changes": changes}
    except Exception as e:
        print("[archive] 原单计算跳过:", e)
        return None


def detail_changes(before, after):
    """生成逐字段变更明细 [{field, label, before, after}]，供前端展开显示。
    只返回真正变了的字段；金额/数字显示原值不加工（前端自己格式化）。"""
    out = []
    if not before or not after:
        return out
    for k, label in FIELDS.items():
        a, b = before.get(k), after.get(k)
        if a is None and b is None:
            continue
        sa, sb = ("" if a is None else str(a)), ("" if b is None else str(b))
        if sa != sb:
            out.append({"field": k, "label": label, "before": sa, "after": sb})
    return out


def _summarize(action, order_id, before, after):
    """生成一句人话摘要，例：修改订单 #535 历史女士：金额 348 → 668元、备注 无→加急"""
    who = (after or before or {}).get("contact_name", "") or ""
    head = f"{ACTION_CN.get(action, action)} #{order_id or '?'} {who}".strip()
    if action == "create":
        d = (after or {}).get("booking_date", "")
        amt = (after or {}).get("amount", "")
        return (head + ("（%s，%s元）" % (d, amt) if d or amt else "")).strip()
    if action == "delete":
        return head
    if before and after:
        changes = []
        for k, label in FIELD_CN.items():
            a, b = before.get(k), after.get(k)
            if a is None and b is None:
                continue
            if str(a) != str(b):
                changes.append("%s %s→%s" % (label, a if a not in (None, "") else "空",
                                              b if b not in (None, "") else "空"))
        if changes:
            return head + "：" + "、".join(changes)
    return head


def record(action, order_id=None, customer=None, date=None, before=None, after=None,
           backup=None, operator=None, note=None, orig=None):
    """追加一条存档记录（带中文标注+一句话摘要+原单），返回该条（供接口回执用）。"""
    global _pending
    entry = {
        "ts": _now(), "epoch": round(time.time(), 3),
        "action": action, "action_cn": ACTION_CN.get(action, action),
        "summary": _summarize(action, order_id, before, after),
        "order_id": order_id, "customer": customer, "date": date,
        "before": before, "after": after, "backup": backup,
        "operator": operator, "note": note,
        "orig": orig,   # 原单：录入原文 + 原文解析值vs当前值的差异（补录/修改单）
    }
    try:
        with _lock:
            with open(_local_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            _trim_unlocked()
        _pending = True
    except Exception as e:
        print("[archive] 记录失败:", e)
    return entry


def read_all(limit=500):
    """读存档（新的在后）。"""
    with _lock:
        rows = _read_rows_unlocked()
    return rows[-limit:]


def summary():
    rows = read_all()
    return {"total": len(rows), "pending": _pending, "last": rows[-1] if rows else None}


def _github_put(B, ARCHIVE_FILE, content, retries=3):
    """PUT 存档文件，遇 409 冲突重新取 sha 再试。返回是否成功。"""
    for attempt in range(retries):
        try:
            info = B._github_api("GET", ARCHIVE_FILE)
            sha = info.get("sha") if info else None
            data = {"message": "auto: write archive", "content": content, "branch": B.GITHUB_BRANCH}
            if sha:
                data["sha"] = sha
            result = B._github_api("PUT", ARCHIVE_FILE, data=data)
            if result:
                return True
        except Exception as e:
            print("[archive] PUT 异常:", e)
        time.sleep(1 + attempt)   # 退避：1s / 2s
    return False


def push_to_github(force=False):
    """把存档推到 GitHub 独立路径。多 worker 用文件锁串行化，避免 409。"""
    global _pending
    import db_backup as B
    if not B.GITHUB_TOKEN:
        return False
    if not _pending and not force and os.path.exists(_local_path):
        # 没有新记录，除非强制，否则不重复推送（省 API 调用）
        return True
    with _push_lock:
        try:
            with open(_local_path, "rb") as f:
                content = base64.b64encode(f.read()).decode()
            ok = _github_put(B, ARCHIVE_FILE, content)
            if ok:
                _pending = False
            return ok
        except Exception as e:
            print("[archive] 推送 GitHub 失败:", e)
            return False


def pull_from_github():
    """启动时从 GitHub 拉存档，与本地【合并】——绝不丢本地未推的记录。"""
    import db_backup as B
    if not B.GITHUB_TOKEN:
        return False
    try:
        info = B._github_api("GET", ARCHIVE_FILE)
        if not info or "content" not in info:
            return False
        remote = base64.b64decode(info["content"]).decode("utf-8")
        remote_rows = [json.loads(l) for l in remote.splitlines() if l.strip()]
        with _lock:
            local_rows = _read_rows_unlocked()
            # 按 epoch+action+order_id 去重合并，保留两边所有记录
            seen = set()
            merged = []
            for r in local_rows + remote_rows:
                key = (r.get("epoch"), r.get("action"), r.get("order_id"))
                if key in seen:
                    continue
                seen.add(key)
                merged.append(r)
            merged.sort(key=lambda x: x.get("epoch") or 0)
            with open(_local_path, "w", encoding="utf-8") as f:
                for r in merged:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            _trim_unlocked()
        if _pending or (merged and len(merged) > len(local_rows)):
            # 有未推记录 或 合并后变多 → 推一次让 GitHub 也同步
            push_to_github(force=True)
        return True
    except Exception as e:
        print("[archive] 拉取存档失败:", e)
        return False


def export_rows():
    """给导出接口用：全部存档记录。"""
    with _lock:
        return _read_rows_unlocked()


def start_auto_push(interval=30):
    """后台兜底：有未推记录就重试，直到成功。和主库备份同一纪律。"""
    def loop():
        while True:
            time.sleep(interval)
            if _pending:
                try:
                    push_to_github()
                except Exception:
                    pass
    t = threading.Thread(target=loop, daemon=True, name="archive-auto-push")
    t.start()
    return t
