"""备餐计算引擎：套餐/单点 → 食材+工具需求；库存缺口计算；可备份数"""
import re
import math
import datetime
from datetime import timezone, timedelta
from models import get_db
from parser import parse_order_text, match_packages_in_db, COLLOQUIAL_ALIASES

# 北京时区（UTC+8）——服务器可能是 UTC，所有"今天/现在"判断统一用北京时间
CST = timezone(timedelta(hours=8))


def today_cst():
    """返回北京时间当天的 date"""
    return datetime.datetime.now(CST).date()


def now_cst():
    """返回北京时间的 aware datetime"""
    return datetime.datetime.now(CST)


def tool_qty_by_people(name, people):
    """装备按人数配的【唯一口径 / single source of truth】。

    所有页面/功能（订单装备表、占用统计、搭建装备表、餐标配餐器 catering_suggest）
    算天幕/蛋卷桌/椅子/炉/盘/罐/夹/剪 时【必须】调本函数，禁止在某个页面或函数里再写一套 if/elif。
    规则由用户 2026-10-24 确认、2026-10-27 修正天幕：
      天幕  : 3桌一顶 → ceil(ceil(人/4)/3)（320人=80桌÷3=27顶）
      蛋卷桌: 3/4人=1，6/8人=2，10人=3  → 即 max(1, ceil(people/4))
      椅子  : =人数（仅搭建套餐计入，见 calc_order_tool_needs）
      卡式炉/烤盘: ceil(people/4)；燃气罐: ceil(people/4)+1（多备1）；夹子/剪刀: ceil(people/8)
    ⚠️ 调用方注意（2026-10-25 修）：天幕/蛋卷桌是**阶梯/取整**规则，一单有多个搭建套餐时
    必须传「整单搭建部分的总人数」调**一次**，不能按套餐个数累加——
    例：12人单(拆成10人餐+2-3人餐)按公式天幕1顶，按套餐各配1顶会错成2顶。
    ⚠️ 不存在「4人餐×3」这种单：>10人一律拆10人餐+N人餐；不同客户的4人餐是独立单各配各的。
    calc_order_tool_needs 已按此实现（setup_people 合计后调一次）。
    改任何装备数量规则 → 只改这里，并同步更新仓库根 LOGIC.md 的对应条目。
    """
    p = people or 0
    if name == "天幕":
        # 3桌一顶：蛋卷桌=ceil(人/4)，天幕=ceil(桌数/3)。320人=80桌÷3=27顶。
        return ((p + 3) // 4 + 2) // 3
    if name == "蛋卷桌":
        return max(1, (p + 3) // 4)
    if name == "椅子":
        return p
    if name in ("卡式炉", "烤盘"):
        return 1 if p <= 6 else 2            # 用户 2026-11-01：≤6人餐1个、8/10人餐2个
    if name == "燃气罐":
        return 2 if p <= 6 else 4            # ≤6人餐2罐、8/10人餐4罐（用户确认）
    if name == "夹子":
        return 1 if p <= 6 else 2            # ≤6人餐1把、8/10人餐2把
    if name == "剪刀":
        return 1                             # 无论人数均1把（用户 2026-11-01）
    return 1


def calc_order_tool_needs(order_id, only_setup=False):
    """只算某单需要的装备（套餐配的装备 + 备注追加的），**不依赖可用量**。
    单独抽出来是为了让"占用统计"能调用它而不会与 get_available_tool_stock() 递归。
    返回 {tool_id: {"total": n, "per_package": x, "order_qty": k}}

    only_setup=True 时只累加「需要搭建」的套餐装备（order_packages.setup_flag=1），
    用于搭建装备表——混单（10人餐搭建+3人餐不搭建）只算搭建部分的天幕/桌椅炉，
    避免把半包套餐的天幕也算进去多带。默认 False=全部套餐（备餐/占用统计用）。
    """
    tool_demand = {}
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT raw_text, note FROM orders WHERE id = ?", (order_id,))
        row = cur.fetchone()
        if not row:
            return {}
        raw_text = row["raw_text"] or ""
        note_now = (row["note"] or "").strip()
        cur.execute("SELECT package_id, quantity, setup_flag, people FROM order_packages WHERE order_id = ?", (order_id,))
        pkgs = [dict(r) for r in cur.fetchall()]
        # 搭建装备表：只算搭建套餐
        if only_setup:
            pkgs = [p for p in pkgs if p.get("setup_flag") == 1]

        # 天幕/蛋卷桌/椅子：按「人数规则」在搭建套餐上计算（混单只计搭建单，不搭建套餐不带这三项）。
        # 说明：这些规则此前只在单套餐成本页(calc_*_package)生效，订单级装备表/占用统计漏用了，这里补齐。
        # ⚠️ 2026-10-25 修（用户报「8单怎么出9顶天幕」）：天幕(≤10人=1顶/>10人=2顶)和
        # 蛋卷桌(ceil(人/4))是**阶梯/取整**规则，以前按套餐个数累加（每个搭建套餐各算一次）——
        # 例：12人单(10人餐+2-3人餐)按套餐各配1顶会错成2顶，规则本意是按整单人数算一次（12人→1顶）。
        # ⚠️ 不存在「4人餐×3」这种单：>10人一律拆10人餐+N人餐；不同客户的4人餐是独立单各配各的。
        # 椅子=人数是线性规则，两种算法等价；为口径统一也一并按整单人数算。
        # 混单（10人餐搭建+3人餐不搭建）不受影响：只累加搭建部分人数。
        cur.execute("SELECT id, name FROM tools")
        _tid = {r["name"]: r["id"] for r in cur.fetchall()}
        TM, TBL, CHAIR = _tid.get("天幕"), _tid.get("蛋卷桌"), _tid.get("椅子")
        setup_pkgs = [p for p in pkgs if p.get("setup_flag") == 1]
        # 整单「搭建部分」的总人数 = Σ(套餐人数×份数)；阶梯/取整类装备按这个数算一次
        setup_people = sum((pk.get("people") or 0) * (pk.get("quantity") or 1) for pk in setup_pkgs)
        setup_qty = sum(pk.get("quantity") or 1 for pk in setup_pkgs)
        if setup_people > 0:
            for _tname, _tid2 in (("天幕", TM), ("蛋卷桌", TBL), ("椅子", CHAIR)):
                if _tid2 is None:
                    continue
                if _tname == "蛋卷桌":
                    # ⭐ 2026-12-04 用户钉死唯一口径：10人餐以上只有一个规则=【按常规套餐标配相加】，
                    #    额外调整写在备注里（走下方 extra_tools）。此前蛋卷桌单独走"按套餐分组、同套餐多人合并重算"
                    #    是污染：20人餐(10人餐×2)按标配应 3×2=6 桌，分组算法却给 5 桌。
                    #    tool_qty_by_people 每套餐结果(3/4人=1、6/8人=2、10人=3)与 package_tools 标配表一致，
                    #    逐份套餐各算一次再相加 = 按套餐标配相加。
                    #    ⚠️ 只改蛋卷桌：天幕(3桌一顶按整单人数)、椅子(=整单人数)规则不变。
                    _n = sum(tool_qty_by_people("蛋卷桌", (_pk.get("people") or 0)) * (_pk.get("quantity") or 1)
                             for _pk in setup_pkgs)
                else:
                    _n = tool_qty_by_people(_tname, setup_people)
                tool_demand[_tid2] = {"total": _n, "per_package": _n, "order_qty": setup_qty}

        # 其余工具（卡式炉/烤盘/燃气罐/夹子/剪刀等）：按套餐 package_tools 现有配置累加
        # ⚠️ 2026-11-13 修（用户报「半包多算了工具」）：只累加**搭建套餐**（setup_pkgs）。
        # 半包（不搭建）套餐不配这些装备，默认只有 5 项一次性餐具（见 calc_order_ingredient_net）；
        # 半包若备注要卡式炉等，由下方「备注 extra_tools」按 add/set 规则补上。
        for pk in setup_pkgs:
            cur.execute("""
                SELECT pt.per_package, t.id, t.name
                FROM package_tools pt
                JOIN tools t ON pt.tool_id = t.id
                WHERE pt.package_id = ?
            """, (pk["package_id"],))
            for r in cur.fetchall():
                if r["id"] in (TM, TBL, CHAIR):
                    continue  # 这三项已按人数规则算
                amount = r["per_package"] * pk["quantity"]
                if r["id"] not in tool_demand:
                    tool_demand[r["id"]] = {"total": 0, "per_package": r["per_package"], "order_qty": 0}
                tool_demand[r["id"]]["total"] += amount
                tool_demand[r["id"]]["per_package"] = r["per_package"]
                tool_demand[r["id"]]["order_qty"] += pk["quantity"]

        # 备注解析出的追加装备（"多拿2个天幕"等）
        # ⚠️ 2026-10-25 修：用户在订单页改过备注(note)后**以 note 为准**——raw_text 是
        # "原始录入信息"、永不更新，直接用它解析会把用户删掉的装备又算回来。
        # （329 实测：套餐已改成10人餐、备注改成"12份餐具;12把椅子"，天幕却仍按原文的
        # "2天幕"覆盖成 2 顶。录入时 note 由原文备注行同步而来，没改时两者解析结果一致）
        parsed = parse_order_text(raw_text)
        extra = parsed.get("extra_tools", {})
        if note_now and note_now != "无":
            from parser import _parse_extra_tools
            extra = _parse_extra_tools(note_now)
        for tname, info in extra.items():
            qty = info["qty"] if isinstance(info, dict) else info
            mode = info.get("mode", "set") if isinstance(info, dict) else "set"   # 缺省=总数（用户确认的大多数情况）
            cur.execute("SELECT id FROM tools WHERE name = ?", (tname,))
            tr = cur.fetchone()
            if not tr:
                continue
            tid = tr["id"]
            pkg_qty_sum = sum(int(pk.get("quantity") or 1) for pk in pkgs) or 1
            if tid not in tool_demand:
                tool_demand[tid] = {"total": 0, "per_package": qty, "order_qty": pkg_qty_sum}
            if mode == "set":
                # ⭐ 2026-11-20（422 张女士「8椅子」引出）：总数写法若**超过套餐默认配量**，
                #   超出部分也是"额外加的"，同样标「+N」。6人餐默认6椅、备注8椅 → 标 +2。
                #   等于或少于默认 → 不打标（客户只是确认/减少，不是加）。
                #   注意 base 要在覆盖前取：覆盖前 total 已是套餐配量（按人数算的椅子等）。
                _base = tool_demand[tid].get("total", 0)
                tool_demand[tid]["total"] = qty
                if qty > _base:
                    tool_demand[tid]["extra_added"] = True
                    tool_demand[tid]["extra_qty"] = qty - _base
            else:
                tool_demand[tid]["total"] += qty
                # ⭐ 2026-11-15：备注「+2把椅子/加2把椅子/多2个天幕」这种**真追加**（mode=add），
                #   打标记让备餐表显示「+N」——不然数量从6变8却看不出原因（388 引出）。
                #   与餐具「按客户报数覆盖」（📋）区分：这是套餐配量上真加，复用加菜口径。
                tool_demand[tid]["extra_added"] = True
                tool_demand[tid]["extra_qty"] = tool_demand[tid].get("extra_qty", 0) + qty
            tool_demand[tid]["per_package"] = qty

        # ⭐ 2026-12-04 用户定：夹子与卡式炉1对1绑定、剪刀每2个卡式炉1把。
        #    备注 set 了卡式炉数量时，夹子/剪刀跟着联动；但备注若【单独写明了夹子/剪刀】则以备注为准。
        #    例：517 15人餐备注"2套卡式炉"(没提夹子)→夹子联动成2(原按套餐加算3)、剪刀1(原2)。
        #    反例：370 "每个卡式炉配2个夹子"明确 set 夹子=2 → 不联动覆盖，保持备注值。
        stove = _tid.get("卡式炉"), _tid.get("夹子"), _tid.get("剪刀")
        stove_info = extra.get("卡式炉")
        if stove_info and stove[0] and stove[0] in tool_demand:
            is_set = (isinstance(stove_info, dict) and stove_info.get("mode", "set") == "set")
            lu = tool_demand[stove[0]]["total"]
            if is_set:
                # 备注里明确点名的工具名（如"每个卡式炉配2个夹子"里的夹子）→ 不联动覆盖
                named = {k for k in extra.keys()}
                for tid, tname, want in ((stove[1], "夹子", lu), (stove[2], "剪刀", math.ceil(lu / 2))):
                    if tid and tid in tool_demand and tname not in named:
                        tool_demand[tid]["total"] = want
    return tool_demand


def list_reserving_orders():
    """当前仍然"占着装备"的订单：未完成、未取消、未删除，且预约日期未过期。
    日期已过 = 活动办完了，自动释放占用（不要求用户去点"归还"或"完成"）。"""
    with get_db() as conn:
        cur = conn.cursor()
        return [dict(r) for r in cur.execute("""
            SELECT id, booking_date, booking_time, address, contact_name, status
            FROM orders
            WHERE deleted_at IS NULL AND status IN ('pending','preparing')
              AND (COALESCE(booking_date,'') = '' OR booking_date >= ?)
              -- ⭐ 2026-11-29：配送团队2自带装备(天幕/桌椅/炉盘/剪刀夹子/桌布)，不占我们库存
              AND COALESCE(delivery_team,1) <> 2
            ORDER BY booking_date, booking_time
        """, (today_cst().isoformat(),)).fetchall()]


def get_tool_reserved():
    """各装备被"未完成订单"占用的数量。占用完全由订单推导，无需人工登记。

    2026-11-13：新增「一键解除占用」开关 `settings.tool_reserve_enabled`（默认 "0" = 关闭）。
    用户没有"归还装备/点入库"的习惯，未完成订单会一直占着装备，导致"可用库存"比实际少、
    影响判断（用户原话：要么取消这个功能，要么一键解除）。默认关闭 = 库存直接用实际库存；
    需要时可把该设置改成 "1" 恢复自动占用。
    """
    with get_db() as conn:
        _row = conn.execute("SELECT value FROM settings WHERE key='tool_reserve_enabled'").fetchone()
    _val = (_row["value"] if _row else "0")
    if str(_val or "").strip().lower() in ("0", "false", "off", ""):
        return {}
    reserved = {}
    for o in list_reserving_orders():
        for tid, info in calc_order_tool_needs(o["id"]).items():
            reserved[tid] = reserved.get(tid, 0) + (info.get("total") or 0)
    return reserved


def get_available_tool_stock():
    """返回 {tool_id: 可用数量} = 总库存 − 未完成订单占用（可用于接新单的量）"""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, stock FROM tools")
        stock = {r["id"]: r["stock"] or 0 for r in cur.fetchall()}
    for tid, rsv in get_tool_reserved().items():
        stock[tid] = max(0, stock.get(tid, 0) - rsv)
    return stock


# 菜名连接字（去连接字后做模糊匹配，处理"薄荷牛肉"↔"薄荷拌牛肉"、"松板肉"↔"原切松板肉"等）
CONNECTION_WORDS = ['原切', '精选', '特选', '奶香', '爆汁', '麻辣', '葱香', '蒜香', '南美', '沙葱',
                   '安格斯', '谷饲', '黑椒', '藤椒', '孜然', '蜜汁', '拌', '炒', '煮', '卤', '烤',
                   '熏', '香', '好', '的', '新']


def match_ingredient_id_by_name(name):
    """按菜名模糊匹配 ingredients 表，返回 id 或 None。
    备注写"鸡尖"→库里"麻辣鸡尖"；备注写"麻辣鸡尖"→库里"鸡尖"都能配上。
    备注写"薄荷牛肉"→库里"薄荷拌牛肉"（去连接字）也能配上。
    """
    if not name:
        return None
    key = str(name).strip()
    key = COLLOQUIAL_ALIASES.get(key, key)  # 俗称→标准名（三月瓜→厚切西葫芦 等）
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id FROM ingredients WHERE name = ?", (key,))
        r = cur.fetchone()
        if r:
            return r["id"]
        cur.execute("SELECT id FROM ingredients WHERE name LIKE ?", ('%' + key + '%',))
        r = cur.fetchone()
        if r:
            return r["id"]
        cur.execute("SELECT id, name FROM ingredients")
        for x in cur.fetchall():
            nm = x["name"] or ''
            if key in nm or nm in key:
                return x["id"]
        # 4) 去连接字后再试（薄荷牛肉→薄荷拌牛肉、原切松板肉→松板肉 等）。
        #    关键词本身可能无连接字（"薄荷牛肉"里没有"拌"），只要尚未匹配就跑这步，
        #    把库里菜名也去连接字后再比（"薄荷拌牛肉"→"薄荷牛肉"即可对上）。
        stripped_key = key
        for w in CONNECTION_WORDS:
            stripped_key = stripped_key.replace(w, '')
        stripped_key = stripped_key.strip()
        if stripped_key:
            cur.execute("SELECT id, name FROM ingredients")
            for x in cur.fetchall():
                nm = (x["name"] or '')
                nm_stripped = nm
                for w in CONNECTION_WORDS:
                    nm_stripped = nm_stripped.replace(w, '')
                nm_stripped = nm_stripped.strip()
                if stripped_key in nm_stripped or nm_stripped in stripped_key:
                    return x["id"]
    return None


def parse_time_str(t):
    """把 '12.00' / '12:00' / '12点' / '晚上6点' / '下午3点半' 解析成 (hour, minute)。
    识别中文时段词：凌晨/早上/上午/中午/下午/晚上，自动做 12 小时制转换。
    失败返回 None。
    """
    if not t:
        return None
    s = str(t)
    # 时段词 → 是否 PM（下午/晚上 13~23 点，除 12 点外）
    period = None  # None=未指定 / 'am' / 'pm'
    for kw in ("凌晨", "早上", "早晨", "上午", "清晨"):
        if kw in s:
            period = "am"
            break
    if period is None:
        for kw in ("中午", "正午"):
            if kw in s:
                period = "noon"
                break
    if period is None:
        for kw in ("下午", "傍晚", "晚上", "晚间", "夜里", "夜晚"):
            if kw in s:
                period = "pm"
                break

    # 优先匹配 时:分 / 时.分 / 时点分 / 时分
    m = re.search(r"(\d{1,2})\s*[.:：点时]\s*(\d{1,2})", s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
    else:
        # "12点" / "12点半" / "6点"
        m = re.search(r"(\d{1,2})\s*点(半)?", s)
        if m:
            h = int(m.group(1))
            mi = 30 if m.group(2) == "半" else 0
        else:
            # 纯数字
            m = re.search(r"(\d{1,2})", s)
            if not m:
                return None
            h, mi = int(m.group(1)), 0

    if h < 0 or h > 23 or mi < 0 or mi > 59:
        return None

    # 12 小时制转换
    if period == "pm" and h != 12:
        h += 12
    elif period == "noon":
        h = 12
    elif period == "am" and h == 12:
        h = 0

    return h, mi


def norm_order_time(*vals):
    """把订单时间字段归一成标准 'HH:MM'（简略表分档/排序/提前量的唯一口径）。

    背景（2026-11-15 修）：前端 boardTime 原来只认冒号 HH:MM，而实际录单习惯是
    '12.30' / '16.00' / '晚上6点' 等写法；358 单里 342 单非冒号 → 几乎全被判
    「时间未定」，导致：① 分档错乱（某档只剩 1 单 → 双列网格右边空格、下一档
    另起一行又冒一个单子）② 外地提前 1 小时送餐不生效 ③ 按原文字符串排序乱序
    （'9.00' 排到 '15:00' 后面）。
    本函数复用现成的 parse_time_str 一次归一，由接口随订单一起返回 time_std；
    前端只读这个字段、不再自己解析原文，解析口径只此一处（LOGIC.md 单一真相源）。
    按传入顺序取第一个可解析的值（meal_time 优先、booking_time 兜底）；
    全部无法解析时返回 '' → 前端回退原文，仍归「时间未定」，保持原行为。
    """
    for v in vals:
        if v is None or str(v).strip() == "":
            continue
        try:
            p = parse_time_str(v)
        except Exception:
            p = None
        if p:
            return "%02d:%02d" % (p[0], p[1])
    return ""


def calc_prep_urgency(order):
    """根据订单日期 + 用餐时间计算备餐紧迫性。
    返回 {level: 'normal'|'soon'|'overdue'|'past'|'future', minutes_to_prep: int|None, label: str}
    level:
      - past:   订单日期在今天之前 → "已逾期 X 天"
      - normal: 今天订单，充裕
      - soon:   今天订单，1 小时内该备餐
      - overdue:今天订单，已过应备餐时间
      - future:订单日期在今天之后 → "X 天后备餐"
    """
    prep_lead = 2
    try:
        from models import get_db as _g
        with _g() as c:
            r = c.execute("SELECT value FROM settings WHERE key='prep_lead_hours'").fetchone()
            if r:
                prep_lead = float(r["value"])
    except Exception:
        pass

    now = now_cst()
    today_d = now.date()

    booking_date = (order.get("booking_date") or "").strip()
    meal_t = order.get("meal_time") or order.get("booking_time")
    hhmm = parse_time_str(meal_t)

    # 订单日期明确在过去
    if booking_date and booking_date < today_d.isoformat():
        try:
            past_d = datetime.date.fromisoformat(booking_date)
            days = (today_d - past_d).days
            if days > 0:
                label = f"⚠️ 已逾期 {days} 天"
            else:
                label = "⚠️ 已逾期"
            return {"level": "past", "minutes_to_prep": None, "label": label,
                    "days_overdue": days}
        except Exception:
            pass

    # 订单日期明确在未来
    if booking_date and booking_date > today_d.isoformat():
        try:
            fut_d = datetime.date.fromisoformat(booking_date)
            days = (fut_d - today_d).days
            if hhmm:
                label = f"{days} 天后 · {hhmm[0]:02d}:{hhmm[1]:02d} 备餐"
            else:
                label = f"{days} 天后备餐"
            return {"level": "future", "minutes_to_prep": None, "label": label,
                    "days_until": days}
        except Exception:
            pass

    # 今天订单（或无日期）：用时间算紧迫度
    if not hhmm:
        return {"level": "normal", "minutes_to_prep": None, "label": "时间待定"}

    meal_dt = now.replace(hour=hhmm[0], minute=hhmm[1], second=0, microsecond=0)
    prep_start = meal_dt - datetime.timedelta(hours=prep_lead)
    diff_min = int((prep_start - now).total_seconds() / 60)

    if diff_min < 0:
        level = "overdue"
        label = f"⚠️ 应在 {-diff_min} 分钟前开始备餐"
    elif diff_min <= 60:
        level = "soon"
        label = f"⏰ 还剩 {diff_min} 分钟该备餐"
    else:
        level = "normal"
        label = f"还有 {diff_min//60}小时{diff_min%60}分"
    return {"level": level, "minutes_to_prep": diff_min, "label": label}


# ============ 财务批量预取缓存（period_overview 单次请求内 prime，消除逐单 N+1）============
_PKG_ING_CACHE = {}      # package_id -> [ {per_package, portion_count, cost_only, id(=ingredient_id)} ]
_ING_BY_ID = {}          # ingredient id -> {id, name, cost, unit, category}
_DISH = {}               # dish id -> {id, name, cost}
_DISH_ING = {}           # dish id -> [ (amount, ingredient_id) ]
_CALC_PRIMED = False

def prime_calc_cache(db):
    """一次性把所有"慢速参考表"装进内存字典，供本请求内所有订单复用；未 prime 时走原查询。"""
    global _PKG_ING_CACHE, _ING_BY_ID, _DISH, _DISH_ING, _CALC_PRIMED
    cur = db.cursor()
    _ING_BY_ID = {r["id"]: dict(r) for r in cur.execute("SELECT id, name, cost, unit, category FROM ingredients")}
    _PKG_ING_CACHE = {}
    for r in cur.execute("SELECT package_id, per_package, portion_count, cost_only, ingredient_id FROM package_ingredients"):
        d = dict(r); d["id"] = d["ingredient_id"]
        # ⭐ 缓存行字段必须与 calc_order_ingredient_net 的 SQL(SELECT i.category, i.name)完全对齐，
        #    否则走 prime 缓存的合并/批量路径会 KeyError：
        #    2026-12-06 补 category（「不要配菜赠品」读 r["category"] 崩）；
        #    2026-12-16 补 name（「不要禽类」读 r["name"] 崩，线上备餐页 500 显示"正在唤醒"）。
        #    calc 里以后新增读字段，必须同步在这里补。
        _ing = _ING_BY_ID.get(d["ingredient_id"]) or {}
        d["category"] = _ing.get("category")
        d["name"] = _ing.get("name")
        _PKG_ING_CACHE.setdefault(r["package_id"], []).append(d)
    _DISH = {r["id"]: dict(r) for r in cur.execute("SELECT id, name, cost FROM dishes")}
    _DISH_ING = {}
    for r in cur.execute("SELECT dish_id, amount, ingredient_id FROM dish_ingredients"):
        _DISH_ING.setdefault(r["dish_id"], []).append((r["amount"], r["ingredient_id"]))
    _CALC_PRIMED = True

def clear_calc_cache():
    global _PKG_ING_CACHE, _ING_BY_ID, _DISH, _DISH_ING, _CALC_PRIMED
    _PKG_ING_CACHE = {}; _ING_BY_ID = {}; _DISH = {}; _DISH_ING = {}; _CALC_PRIMED = False


def calc_order_ingredient_net(order_id, _order=None, _pkgs=None):
    """订单『套餐食材』净需求（备餐页与成本页共用的单一真相源）。

    包含：套餐固定配量×份数 + 备注加菜(set覆盖/add增量) + 换菜(份数换算)。
    不含：单点菜品(order_dishes)——备餐端展开成食材量、成本端按菜品报价，口径不同各自处理。
    _order / _pkgs 为批量预取时传入，避免逐单查库（未传则按原逻辑查）。

    返回 {ing_id: {total, per_package, order_qty, portion_count, total_portions,
                   cost_only, swapped_in, swapped_out}}。
    total 为换菜/加菜生效后的净用量（克/个）。
    """
    if _pkgs is None:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT op.package_id, op.quantity, op.setup_flag FROM order_packages op WHERE op.order_id=?", (order_id,))
            _pkgs = [dict(r) for r in cur.fetchall()]
    pkgs = _pkgs
    if _order is None:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT raw_text, note, contact_name, contact_phone, amount, address FROM orders WHERE id=?", (order_id,))
            row = cur.fetchone()
            _order = dict(row) if row else {}
    raw_text = _order.get("raw_text") or ""
    note_now = (_order.get("note") or "").strip()
    _cname = _order.get("contact_name") or ""
    _cphone = _order.get("contact_phone") or ""
    _amt = _order.get("amount")
    _addr = _order.get("address") or ""

    # ⭐ 2026-12-04（517单「不要配菜赠品」）：提前算排除类别，供下面套餐食材累加时跳过。
    #    手改备注(note)优先于原文；vegetable(时令配菜)+drink(赠品水果饮料)全部不备。
    from parser import _parse_no_side_gift as _png
    _nsg = _png(note_now) if note_now and note_now != "无" else None
    _excluded_cats = set(_nsg["excluded_categories"]) if _nsg and _nsg.get("hit") else set()
    # ⭐ 2026-12-08「不要禽类」：按菜名排除鸡肉整类（DB category=meat 未细分，不能按 category 排除）
    _excluded_names = set(_nsg["excluded_names"]) if _nsg and _nsg.get("excluded_names") else set()

    ing_demand = {}
    for pk in pkgs:
        _rows = _PKG_ING_CACHE.get(pk["package_id"]) if _CALC_PRIMED else None
        if _rows is None:
            with get_db() as conn:
                cur = conn.cursor()
                cur.execute("""
                    SELECT pi.per_package, pi.portion_count, pi.cost_only, i.id, i.category, i.name
                    FROM package_ingredients pi
                    JOIN ingredients i ON pi.ingredient_id = i.id
                    WHERE pi.package_id = ?
                """, (pk["package_id"],))
                _rows = cur.fetchall()
        # ⚠️ 同一套餐内若某食材既有正常行(cost_only=0)又有 cost_only=1 的重复行
        # （生菜曾因录入重复产生「600g(cost_only=0)+400g(cost_only=1)」两行），
        # 那行 cost_only=1 会把整条食材标成 cost_only，使其在备餐清单里整体消失
        # （连备注显式加的也一起被连坐屏蔽）。此处丢弃「有正常行同款的 cost_only 行」，
        # 保留唯一真相来源，使 calc 与 preview(本就排除 cost_only 行)口径统一。
        _normal_ids = {r["id"] for r in _rows if not r["cost_only"]}
        _rows = [r for r in _rows if not (r["cost_only"] and r["id"] in _normal_ids)]
        # ⭐ 2026-12-08 用户定铁律：「菜单里本来有的东西，备注说不要，不能在备餐表直接删掉，
        #    要保留并划掉、数量归零，不然备货的人不知道有这个东西被客户不要了」。
        #    与换出菜（swapped_out）同一套处理：不排除行，而是标记划掉+归零（见下）。
        #    不要配菜赠品=vegetable+drink 整类；不要赠品=drink；不要禽类=6道鸡肉（按菜名）。
        for r in _rows:
            amount = r["per_package"] * pk["quantity"]
            pc = r["portion_count"] or 1
            iid = r["id"]
            # 是否命中「不要」类/名→整项划掉（记 base_need 供显示原量）
            _excluded = (bool(_excluded_cats) and r["category"] in _excluded_cats) or \
                        (bool(_excluded_names) and r["name"] in _excluded_names)
            if iid not in ing_demand:
                ing_demand[iid] = {"total": 0, "per_package": r["per_package"],
                                   "order_qty": 0, "portion_count": pc,
                                   "total_portions": 0, "cost_only": bool(r["cost_only"])}
            if _excluded:
                # 记下套餐原量（划掉后显示「原X克/份，客户不要」），数量不累加、整项归零
                if not ing_demand[iid].get("base_need"):
                    ing_demand[iid]["base_need"] = amount
                    ing_demand[iid]["base_portions"] = pc * pk["quantity"]
                ing_demand[iid]["swapped_out"] = True     # 复用换出标记：前端划线+全0
                ing_demand[iid]["swap_out_qty"] = ing_demand[iid].get("swap_out_qty", 0) + pc * pk["quantity"]
                continue                                   # 不把"不要"的克数加进 total
            ing_demand[iid]["total"] += amount
            # per_package/portion_count 取用量最大的套餐作为代表
            if amount > ing_demand[iid]["per_package"] * ing_demand[iid]["order_qty"]:
                ing_demand[iid]["per_package"] = r["per_package"]
                ing_demand[iid]["portion_count"] = pc
            ing_demand[iid]["order_qty"] += pk["quantity"]
            ing_demand[iid]["total_portions"] += pc * pk["quantity"]
            if r["cost_only"]:
                ing_demand[iid]["cost_only"] = True

    # 备注加菜 + 换菜（与下方 calc_order_requirements / preview 同一套算法，避免分叉）
    from parser import parse_order_text, match_extra_ingredients_to_db, own_raw_block
    # 批量录入时整段原文混着好几单，先切出「本单那一段」再解析，
    # 否则会把别人的加菜/换菜算到这单头上（串单坑）。
    own = own_raw_block(raw_text, _cname, _cphone, _amt, _addr)
    parsed = parse_order_text(own or raw_text)
    # ⚠️ 2026-10-25 修：用户在订单页改过备注(note)后，加菜/换菜**以 note 为准**——
    # raw_text 是"原始录入信息"永不更新，直接用它解析会把用户删掉的加菜又算回来。
    # （329 实测：备注改成"12份餐具;12把椅子"后，原文备注行的加菜仍在生效）
    if note_now and note_now != "无":
        from parser import _parse_extra_ingredients, _parse_dish_swaps
        parsed["extra_ingredients"] = _parse_extra_ingredients(note_now)
        parsed["dish_swaps"] = _parse_dish_swaps(note_now)
    for ei in match_extra_ingredients_to_db(parsed.get("extra_ingredients", [])):
        iid = ei.get("matched_id")
        if not iid:
            continue
        amount = ei["total"]
        mode = ei.get("mode", "add")
        if iid not in ing_demand:
            ing_demand[iid] = {"total": 0, "per_package": ei.get("per_package"),
                               "order_qty": 0, "portion_count": 1,
                               "total_portions": 0, "cost_only": False}
        if mode == "set":
            ing_demand[iid]["total"] = amount
        else:
            ing_demand[iid]["total"] += amount
            ing_demand[iid]["per_package"] = ei.get("per_package")
            ing_demand[iid]["order_qty"] += ei.get("qty", 1)
            ing_demand[iid]["total_portions"] += ei.get("qty", 1)
            # ⚠️ 备注里显式加的食材必须进备餐清单：解除任何 cost_only 屏蔽
            # （如生菜曾因重复行被标 cost_only，备注加的生菜也要显示，不被连坐）。
            ing_demand[iid]["cost_only"] = False
        # 标记「这项含备注加菜（含赠送）」：备餐表要能一眼看出多备的量是客户要的，
        # 而不是套餐自带配量莫名变多（2026-11-15 修，398 吕女士「送五花和松板」引出）。
        ing_demand[iid]["extra_added"] = True
        ing_demand[iid]["extra_qty"] = ing_demand[iid].get("extra_qty", 0) + ei.get("qty", 1)

    # ⭐ 2026-12-04（517单）：不要配菜赠品后「换X*N」的食材作为加菜计入（替代被减掉的蔬菜/水果）
    if _nsg and _nsg.get("hit") and _nsg.get("add_items"):
        for ei in match_extra_ingredients_to_db(_nsg["add_items"]):
            iid = ei.get("matched_id")
            if not iid:
                continue          # 匹配不到(如"薄裙")→不猜，LOGIC 口径
            amount = ei["total"]
            if iid not in ing_demand:
                ing_demand[iid] = {"total": 0, "per_package": ei.get("per_package"),
                                   "order_qty": 0, "portion_count": 1,
                                   "total_portions": 0, "cost_only": False}
            ing_demand[iid]["total"] += amount
            ing_demand[iid]["cost_only"] = False
            ing_demand[iid]["extra_added"] = True
            ing_demand[iid]["extra_qty"] = ing_demand[iid].get("extra_qty", 0) + ei.get("qty", 1)

    for sw in (parsed.get("dish_swaps") or []):
        to_id = match_ingredient_id_by_name(sw.get("to"))
        if not to_id:
            continue
        froms = sw.get("froms") or [[sw.get("from"), None]]
        explicit = bool(sw.get("explicit", False))
        multi = len(froms) > 1
        to_qty = sw.get("to_qty", 1) or 1
        use_old = (not explicit) and (not multi)
        removed_total = 0.0
        for fitem in froms:
            fname = fitem[0] if isinstance(fitem, (list, tuple)) else fitem
            fqty = fitem[1] if isinstance(fitem, (list, tuple)) else None
            src_id = match_ingredient_id_by_name(fname)
            if not src_id or src_id not in ing_demand:
                continue
            info = ing_demand[src_id]
            if info.get("total", 0) <= 0:
                continue
            # ⭐ 2026-11-20：换出前记下套餐原量 base_need，供备餐表保留换出项时显示「原X克，已换出」。
            #    多条规则换同一菜时只记第一次（原量），别累加。
            if not info.get("base_need"):
                info["base_need"] = info["total"]
                info["base_portions"] = info.get("total_portions", 0)
            if use_old:
                removed_total += info["total"]
                info["total"] = 0
                info["swapped_out"] = True
                info["swap_out_qty"] = info.get("total_portions", info.get("order_qty", 1)) or 1
            else:
                tp = info.get("total_portions", info.get("portion_count", 0)) or 0
                portion = (info["total"] / tp) if tp > 0 else info["total"]
                rm = portion * (fqty if fqty else 1e9)
                if rm >= info["total"]:
                    removed_total += info["total"]
                    info["total"] = 0
                    info["swapped_out"] = True
                    info["swap_out_qty"] = fqty or (info.get("total_portions", 1) or 1)
                else:
                    removed_total += rm
                    info["total"] -= rm
                    info["swap_out_qty"] = fqty or 1
        if use_old:
            add = removed_total
        else:
            to_info = ing_demand.get(to_id)
            if to_info:
                pc = to_info.get("portion_count", 0) or 1
                dst_portion = (to_info.get("per_package", 0) or 0) / pc if pc > 0 else 100.0
            else:
                dst_portion = 100.0
            add = dst_portion * to_qty
        if to_id not in ing_demand:
            ing_demand[to_id] = {"total": 0, "per_package": 100.0, "order_qty": 0,
                                 "portion_count": 1, "total_portions": 0, "cost_only": False}
        ing_demand[to_id]["total"] += add
        ing_demand[to_id]["swapped_in"] = True
        # 换入份数：备餐表徽标要显示「换了几份」（多条换菜规则命中同一菜时累加）
        ing_demand[to_id]["swap_qty"] = ing_demand[to_id].get("swap_qty", 0) + to_qty
        # 2026-11-20（421「馒头×2换生菜×2」）：换入后份数列要反映实际份数 → +to_qty。
        # ⭐ 2026-12-05 用户定「每份克数来源唯一=底层菜单，不能被摊薄」：
        #    11-20 版还用 total/total_portions 重算 portion_size，但加菜/换菜时份数没等比例涨，
        #    把五花肉(底层180g/份)摊薄成165/150甚至90g。每份克数必须恒等于 per_package，
        #    变化的是份数和总量，不是每份多少克。421 的"份数/克数矛盾"靠份数列解决，不动每份克数。
        ing_demand[to_id]["total_portions"] = ing_demand[to_id].get("total_portions", 0) + to_qty
        ing_demand[to_id]["portion_size"] = ing_demand[to_id].get("per_package", 0)

    # ===== 半包（不搭建）默认餐具只留 5 项 + 备注「多加餐具」按默认 3 项计入（2026-11-13 用户定）=====
    # ① 半包默认只有「三格蘸碟(=三格底料盒)/塑料勺(勺子)/筷子/纸杯/纸巾」，不配 桌布/围裙/垃圾袋/油。
    # ② 备注「多加N套餐具/工具」→ **默认只加 筷子/三格底料盒/纸杯 这 3 项各 +N**；
    #    其他（勺子/纸巾/桌布/围裙/垃圾袋…）**除非备注单独点名**（如"加2把勺子""纸巾1包"）才加，否则不加。
    _HALF_UTENSILS = ("三格底料盒", "勺子", "筷子", "纸杯", "纸巾")
    _EXTRA_DEFAULT = ("三格底料盒", "筷子", "纸杯")          # "多加餐具"默认项（用户 2026-11-13 定）
    _is_half = bool(pkgs) and all((p.get("setup_flag") == 0) for p in pkgs)
    with get_db() as conn:
        _cur = conn.cursor()
        _all_ids = list(ing_demand.keys())
        _meta = {}
        if _all_ids:
            _ph = ",".join("?" * len(_all_ids))
            for _r in _cur.execute("SELECT id,name,category FROM ingredients WHERE id IN (%s)" % _ph, _all_ids):
                _meta[_r["id"]] = (_r["name"], _r["category"])
        _ut_by_name = {_r["name"]: _r["id"] for _r in _cur.execute(
            "SELECT id,name FROM ingredients WHERE category='utensil'")}
    if _is_half:
        for _iid in list(ing_demand.keys()):
            _nm, _cat = _meta.get(_iid, ("", ""))
            if _cat == "utensil" and _nm not in _HALF_UTENSILS:
                del ing_demand[_iid]

    def _add_ut(_iid, _q):
        if not _iid or not _q or _q <= 0:
            return
        if _iid not in ing_demand:
            ing_demand[_iid] = {"total": 0, "per_package": 1, "order_qty": 0,
                                "portion_count": 1, "total_portions": 0, "cost_only": False}
        ing_demand[_iid]["total"] += _q
        ing_demand[_iid]["cost_only"] = False
        # 单独点名「加2把勺子」= 在套餐配量上追加，复用加菜徽标（➕加N份）
        ing_demand[_iid]["extra_added"] = True
        ing_demand[_iid]["extra_qty"] = ing_demand[_iid].get("extra_qty", 0) + _q

    def _set_ut(_iid, _q, _mode="total", _inc=0):
        """把某项餐具的总量**覆盖**成客户确定的数量（不是累加）。

        ⭐ 2026-11-15 用户定：徽标必须能看出「相较原数量加了多少」，只显示最终数不行——
        备注写的是「多拿4套餐具」，标「📋报10份」让人不知道 10 是本来就要 10 还是加了 4。
        _mode='total'：备注报的是总数（餐具11 / 14份餐具）→ 徽标「📋报N份」（客户报的就是总数）
        _mode='inc'  ：备注报的是增量（多拿4套餐具）   → 徽标「📋多拿N套」（显示增量，非最终数）
        """
        if not _iid or not _q or _q <= 0:
            return
        if _iid not in ing_demand:
            ing_demand[_iid] = {"total": 0, "per_package": 1, "order_qty": 0,
                                "portion_count": 1, "total_portions": 0, "cost_only": False}
        ing_demand[_iid]["total"] = _q
        ing_demand[_iid]["cost_only"] = False
        # ⭐ 2026-11-15：客户报了餐具数 → 打「按客户报数」标记，备餐表才看得出来
        #    这不是「加 N 份」（是覆盖套餐默认配量），所以不能用 extra_added 冒充。
        ing_demand[_iid]["ut_specified"] = _q
        ing_demand[_iid]["ut_mode"] = _mode
        ing_demand[_iid]["ut_inc"] = _inc

    if note_now:
        from parser import _num_from_str as _nfs
        # ① 客户在备注里明确报了餐具数量 → **以客户确定的数量为准（覆盖套餐默认配量）**
        #    用户 2026-11-15 定：套餐默认多备 2 个是商家自己防意外的兜底；客户一旦主动报了数，
        #    就按客户那个数备，不再叠加兜底（客户已确认数量，后续损耗与商家无关）。
        #    两种写法分别处理：
        #      · 增量「多拿/多加/多要/加 N 套餐具」→ 目标 = 本单总人数 + N（6人餐多拿4套 → 10）
        #      · 总数「N 份/套 餐具」              → 目标 = N（10人餐"14份餐具" → 14，不再 10+14=24）
        #    默认 3 项（三格底料盒/筷子/纸杯）统一设为目标值；勺子/纸巾等仍由 ② 单独点名才加。
        _N = r"(\d+|[一二两三四五六七八九十]+)"
        # 兼容录单里的各种写法：4套餐具 / 14份餐具 / 4副餐具 / 6个餐具 / 11餐具 / 餐具11
        # ⭐ 2026-11-20（422 张女士「10碗筷」引出）：「碗筷」是「餐具」的同义词，
        #    客户报碗筷数 = 默认按 三格底料盒(蘸碟)/纸杯/一次性筷子 三样备（就是 _EXTRA_DEFAULT），
        #    与报餐具数同口径（覆盖套餐默认配量）。写法同样兼容 10碗筷 / 碗筷10 / 加10碗筷。
        _UT = r"(?:餐\s*具|碗\s*筷)"
        _m_any = re.search(_N + r"\s*[套份副个]?\s*" + _UT, note_now) or \
                 re.search(_UT + r"\s*" + _N, note_now)
        if _m_any:
            _inc = (re.search(r"(多拿|多加|多要|加)\s*" + _N + r"\s*[套份副个]?\s*" + _UT, note_now)
                    or re.search(_UT + r"\s*(?:多拿|多加|多要|加)\s*" + _N, note_now))
            _n = _nfs(_inc.group(2) if _inc else _m_any.group(1)) or 0
            if _inc:
                # 本单总人数：优先用已预取的套餐数据，取不到再按订单查一次
                _ppl = sum((p.get("people") or 0) * (p.get("quantity") or 1) for p in pkgs)
                if _ppl <= 0:
                    with get_db() as _c2:
                        _row = _c2.execute(
                            "SELECT COALESCE(SUM(people*quantity),0) AS p FROM order_packages WHERE order_id=?",
                            (order_id,)).fetchone()
                        _ppl = (_row["p"] if _row else 0) or 0
                _target = _ppl + _n
            else:
                _target = _n
            if _target > 0:
                for _nm in _EXTRA_DEFAULT:
                    # 增量写法带 'inc'+N（徽标显示「多拿N套」），总数写法带 'total'（徽标显示「报N份」）
                    _set_ut(_ut_by_name.get(_nm), _target,
                            'inc' if _inc else 'total', _n if _inc else 0)
        # ② 单独点名的餐具/耗材（"加2把勺子""纸巾1包"…）→ 按名字 +数量（长名优先防重复命中）
        _aliases = [("三格蘸碟", "三格底料盒"), ("三格碟", "三格底料盒"), ("蘸碟", "三格底料盒"),
                    ("三格底料盒", "三格底料盒"), ("塑料勺", "勺子"), ("勺子", "勺子"),
                    ("筷子", "筷子"), ("纸杯", "纸杯"), ("杯子", "纸杯"),
                    ("餐巾纸", "纸巾"), ("纸巾", "纸巾"), ("一次性桌布", "一次性桌布"),
                    ("桌布", "一次性桌布"), ("围裙", "围裙"), ("垃圾袋", "垃圾袋"),
                    ("碗", "三格底料盒")]  # 碗=蘸碟俗称(用户 2026-11-20 定)；下面 _alt 里排除「碗筷」组合
        _aliases.sort(key=lambda x: -len(x[0]))
        _alt = "|".join(re.escape(_a) for _a, _ in _aliases)
        # ⭐ 碗=蘸碟，但「碗筷」由 ① 当整套餐具覆盖，这里排除掉防重复加（422 单 10碗筷）
        _alt = _alt.replace(re.escape("碗"), "碗(?!筷)")
        _namemap = {_a: _s for _a, _s in _aliases}
        #   写法一：数量在前（"加2把勺子"）
        for _mm in re.finditer(r"(\d+|[一二两三四五六七八九十]+)\s*[个把双包张套份]?\s*(" + _alt + ")", note_now):
            _add_ut(_ut_by_name.get(_namemap.get(_mm.group(2))), _nfs(_mm.group(1)) or 0)
        #   写法二：名称在前（"纸巾1包""勺子2把"）
        for _mm in re.finditer(r"(" + _alt + r")\s*(\d+|[一二两三四五六七八九十]+)\s*[个把双包张套份]?", note_now):
            _add_ut(_ut_by_name.get(_namemap.get(_mm.group(1))), _nfs(_mm.group(2)) or 0)

    return ing_demand


def calc_order_requirements(order_id):
    """
    根据订单ID计算该订单的备餐需求（食材+工具）。
    套餐食材净需求走 calc_order_ingredient_net（与成本页共用，换菜/加菜只此一处实现）。
    """
    # 套餐食材净需求（含备注加菜 + 换菜），与成本页同一函数，保证口径一致
    ing_demand = calc_order_ingredient_net(order_id)

    # 单点菜品：展开成食材量进入备餐清单（成本页按菜品报价另算，口径不同，此处不共用）
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT od.*, d.name as dish_name FROM order_dishes od
            LEFT JOIN dishes d ON od.dish_id = d.id WHERE od.order_id = ?
        """, (order_id,))
        dishes = [dict(r) for r in cur.fetchall()]
        for d in dishes:
            cur.execute("""
                SELECT di.amount, i.id FROM dish_ingredients di
                JOIN ingredients i ON di.ingredient_id = i.id WHERE di.dish_id = ?
            """, (d["dish_id"],))
            for r in cur.fetchall():
                amount = r["amount"] * d["quantity"]
                if r["id"] not in ing_demand:
                    ing_demand[r["id"]] = {"total": 0, "per_package": r["amount"], "order_qty": 0,
                                           "portion_count": 1, "total_portions": 0, "cost_only": False}
                ing_demand[r["id"]]["total"] += amount
                ing_demand[r["id"]]["per_package"] = r["amount"]
                ing_demand[r["id"]]["order_qty"] += d["quantity"]

    # 工具需求：统一走 calc_order_tool_needs()（占用统计也用它，保证口径一致、不会递归）
    tool_demand = calc_order_tool_needs(order_id)

    # 拉取详情
    ingredients_result = []
    with get_db() as conn:
        cur = conn.cursor()
        for ing_id, info in ing_demand.items():
            if info.get("cost_only"):
                continue  # 成本专用项（如生菜）不进备餐采购清单，但成本页照算
            cur.execute("SELECT name, unit, stock, threshold, category FROM ingredients WHERE id = ?", (ing_id,))
            r = cur.fetchone()
            if r:
                stock = r["stock"] or 0
                need = info["total"]
                # ⭐ 2026-11-20：整份换出的菜**保留在备餐表**（need=0），渲染层划线+全0显示，
                #    方便核对"这一样有没有正确换掉"。只有非换出且 need<=0 的才过滤（原口径）。
                if need <= 0 and not info.get("swapped_out"):
                    continue
                # 细分 meat 类 + 合并小料
                cat = r["category"] or "other"
                cat = _subcategorize_meat(r["name"], cat)
                if cat in SAUCE_LIKE_CATS:
                    cat = "sauce"
                ingredients_result.append({
                    "id": ing_id, "name": r["name"], "unit": r["unit"],
                    "swapped_in": bool(info.get("swapped_in")),
                    "swap_qty": round(info.get("swap_qty", 0), 2),
                    "swapped_out": bool(info.get("swapped_out")),
                    "swap_out_qty": round(info.get("swap_out_qty", 0), 2),
                    # ⭐ 换出项原量：备餐表显示「原X克/份，已换出」；整份换出时 need/份数/每份克数都是0
                    "base_need": round(info.get("base_need", 0), 2),
                    "base_portions": round(info.get("base_portions", 0), 2),
                    "extra_added": bool(info.get("extra_added")),
                    "extra_qty": round(info.get("extra_qty", 0), 2),
                    "ut_specified": info.get("ut_specified") or 0,
                    "ut_mode": info.get("ut_mode") or "",
                    "ut_inc": info.get("ut_inc") or 0,
                    "need": round(need, 2), "stock": stock,
                    "shortage": round(max(0, need - stock), 2),
                    "threshold": r["threshold"] or 0,
                    "category": cat,
                    "warning": stock <= (r["threshold"] or 0),
                    "per_package": info["per_package"],
                    "order_qty": info["order_qty"],
                    "portion_count": info.get("portion_count", 1),
                    # ⭐ 2026-11-20：换入菜的每份克数按「实际需备量 ÷ 实际份数」算，保证
                    #    份数 × 每份克数 = 需备量 三列自洽（per_package 是套餐旧单份，换入后失准）。
                    #    非换入菜仍用 per_package/portion_count（原口径不变）。
                    "portion_size": (0 if (info.get("swapped_out") and need <= 0) else
                                     round(need / info["total_portions"], 2) if (info.get("swapped_in") and info.get("total_portions"))
                                     else round(info["per_package"] / max(1, info.get("portion_count", 1)), 2)),
                    "total_portions": (0 if (info.get("swapped_out") and need <= 0)
                                       else info.get("total_portions", info.get("portion_count", 1) * info["order_qty"])),
                })

        cur.execute("SELECT id, name, unit, stock, threshold FROM ingredients")
        all_ings = [dict(r) for r in cur.fetchall()]
        existing_ids = {x["id"] for x in ingredients_result}
        for ing in all_ings:
            if ing["id"] not in existing_ids and ing["stock"] <= ing["threshold"]:
                ingredients_result.append({
                    "id": ing["id"], "name": ing["name"], "unit": ing["unit"],
                    "need": 0, "stock": ing["stock"], "shortage": 0,
                    "threshold": ing["threshold"], "warning": True,
                    "per_package": 0, "order_qty": 0,
                })

        tools_result = []
        avail_tools = get_available_tool_stock()
        for t_id, info in tool_demand.items():
            cur.execute("SELECT name, stock, threshold FROM tools WHERE id = ?", (t_id,))
            r = cur.fetchone()
            if r:
                total_stock = r["stock"] or 0
                avail = avail_tools.get(t_id, total_stock)
                need = info["total"]
                tools_result.append({
                    "id": t_id, "name": r["name"],
                    "need": need, "stock": avail, "total_stock": total_stock,
                    "shortage": max(0, need - avail),
                    "threshold": r["threshold"] or 0,
                    "warning": avail <= (r["threshold"] or 0),
                    "per_package": info["per_package"],
                    "order_qty": info["order_qty"],
                    "extra_added": bool(info.get("extra_added")),
                    "extra_qty": round(info.get("extra_qty", 0), 2),
                })

        cur.execute("SELECT id, name, stock, threshold FROM tools")
        all_tools = [dict(r) for r in cur.fetchall()]
        existing_tids = {x["id"] for x in tools_result}
        for t in all_tools:
            avail = avail_tools.get(t["id"], t["stock"])
            if t["id"] not in existing_tids and avail <= t["threshold"]:
                tools_result.append({
                    "id": t["id"], "name": t["name"],
                    "need": 0, "stock": avail, "total_stock": t["stock"],
                    "shortage": 0,
                    "threshold": t["threshold"], "warning": True,
                    "per_package": 0, "order_qty": 0,
                })

    return {"ingredients": ingredients_result, "tools": sort_tools(tools_result, "need")}



def calc_dashboard(signer_clause="", signer_params=()):
    """
    全局库存面板数据。
    套餐可备份数：按该套餐每套餐所需食材，用剩余库存（减已汇总需求）反算。

    signer_clause / signer_params：按"归属"筛选（orders.created_by），只作用于
    **今日订单/今日营收/待备预约列表**；库存面板与告警仍是全店口径（库存是共用的）。
    """
    _sp = tuple(signer_params or ())
    with get_db() as conn:
        cur = conn.cursor()
        # 库存占用只算"未来/当天的、且还没扣过库存的"预约——历史单与已扣库存的单
        # 不该继续占库存（否则历史遗留的 pending 单会无限膨胀库存占用计算，越积越慢）。
        _today = today_cst().isoformat()
        cur.execute(
            "SELECT id FROM orders WHERE status IN ('pending','preparing') AND deleted_at IS NULL "
            "AND stock_deducted_at IS NULL AND booking_date >= ?",
            (_today,),
        )
        order_ids = [r["id"] for r in cur.fetchall()]

        # ---- 今日统计 ----
        # 口径统一为"预约日期=今天(北京时间)"且未取消，与下方"待备预约"列表一致；
        # 已取消的单单独计数，供前端提示，避免"数字比列表多"造成"丢单"误解。
        cur.execute("SELECT COUNT(*) as c, COALESCE(SUM(amount),0) as amt "
                    "FROM orders WHERE booking_date = ? AND status != 'cancelled' AND deleted_at IS NULL"
                    + signer_clause,
                    (_today,) + _sp)
        today = cur.fetchone()
        cur.execute("SELECT COUNT(*) FROM orders WHERE booking_date = ? AND status = 'cancelled' "
                    "AND deleted_at IS NULL" + signer_clause, (_today,) + _sp)
        today_cancelled_count = cur.fetchone()[0]
        cur.execute("SELECT status, COUNT(*) as c FROM orders WHERE deleted_at IS NULL GROUP BY status")
        status_map = {r["status"]: r["c"] for r in cur.fetchall()}
        today_count = today["c"]
        today_amt = round(today["amt"] or 0, 2)
        pending_count = len(order_ids)
        preparing_count = status_map.get("preparing", 0)
        done_count = status_map.get("done", 0)

    total_ing = {}
    total_tool = {}
    for oid in order_ids:
        req = calc_order_requirements(oid)
        for x in req["ingredients"]:
            total_ing[x["id"]] = total_ing.get(x["id"], 0) + x["need"]
        for x in req["tools"]:
            total_tool[x["id"]] = total_tool.get(x["id"], 0) + x["need"]

    ing_panel = []
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM ingredients")
        for r in cur.fetchall():
            need = total_ing.get(r["id"], 0)
            stock = r["stock"] or 0
            shortage = max(0, need - stock)
            total_ref = max(stock, need, r["threshold"] or 0, 1)
            # 库存百分比（已用 = 需求/总可用）—— 用 stock/(stock+need) 或 need/stock
            pct = round(min(100, (need / (stock + need) * 100))) if (stock + need) > 0 else 0
            ing_panel.append({
                "id": r["id"], "name": r["name"], "unit": r["unit"],
                "stock": stock, "need": round(need, 2),
                "shortage": round(shortage, 2),
                "threshold": r["threshold"] or 0,
                "warning": stock <= (r["threshold"] or 0),
                "low_stock": shortage > 0,
                "pct": pct,
            })

        tool_panel = []
        avail_tools = get_available_tool_stock()
        cur.execute("SELECT * FROM tools")
        for r in cur.fetchall():
            need = total_tool.get(r["id"], 0)
            total_stock = r["stock"] or 0
            stock = avail_tools.get(r["id"], total_stock)
            shortage = max(0, need - stock)
            pct = round(min(100, (need / (stock + need) * 100))) if (stock + need) > 0 else 0
            tool_panel.append({
                "id": r["id"], "name": r["name"],
                "stock": stock, "total_stock": total_stock, "need": need,
                "shortage": shortage,
                "threshold": r["threshold"] or 0,
                "warning": stock <= (r["threshold"] or 0),
                "low_stock": shortage > 0,
                "pct": pct,
            })

        # 套餐可备份数：用 per_package 反算
        cur.execute("SELECT * FROM packages ORDER BY min_people")
        pkgs = [dict(r) for r in cur.fetchall()]
        pkg_capacity = []
        max_cap_ref = 1
        for pk in pkgs:
            cur.execute("""
                SELECT pi.per_package, i.id, i.stock
                FROM package_ingredients pi
                JOIN ingredients i ON pi.ingredient_id = i.id
                WHERE pi.package_id = ?
            """, (pk["id"],))
            rows = cur.fetchall()
            if not rows:
                capacity = 0
            else:
                cap_per_pkg = []
                for r in rows:
                    need_per_pkg = r["per_package"]
                    available = (r["stock"] or 0) - total_ing.get(r["id"], 0)
                    if need_per_pkg <= 0:
                        continue
                    cap_per_pkg.append(int(available // need_per_pkg) if available > 0 else 0)
                capacity = min(cap_per_pkg) if cap_per_pkg else 0
            pkg_capacity.append({
                "id": pk["id"], "name": pk["name"],
                "max_people": pk["max_people"],
                "available_packages": max(0, capacity),
            })
            max_cap_ref = max(max_cap_ref, capacity)
        # 算个百分比（相对最高可备数）用于前端进度条
        for p in pkg_capacity:
            p["pct"] = round(p["available_packages"] / max_cap_ref * 100) if max_cap_ref else 0

    # 告警汇总
    shortage_ings = [x for x in ing_panel if x["shortage"] > 0]
    shortage_tools = [x for x in tool_panel if x["shortage"] > 0]
    low_ings = [x for x in ing_panel if x["warning"] and x["shortage"] == 0]
    low_tools = [x for x in tool_panel if x["warning"] and x["shortage"] == 0]

    # ---- 近期预约订单（未来订单，按日期分组）----
    upcoming = []
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, booking_date, booking_time, meal_time, address, contact_name,
                   contact_phone, amount, status, note, created_by, created_by_name
            FROM orders
            WHERE status IN ('pending','preparing')
              AND deleted_at IS NULL
              AND booking_date IS NOT NULL AND booking_date != ''
        """ + signer_clause + """
            ORDER BY booking_date, booking_time
        """, _sp)
        for r in cur.fetchall():
            o = dict(r)
            cur.execute("""
                SELECT op.quantity, p.name
                FROM order_packages op
                LEFT JOIN packages p ON op.package_id = p.id
                WHERE op.order_id = ?
            """, (o["id"],))
            o["packages"] = [dict(x) for x in cur.fetchall()]
            o["urgency"] = calc_prep_urgency(o)
            upcoming.append(o)

    return {
        "ingredients": ing_panel,
        "tools": sort_tools(tool_panel, "need"),
        "package_capacity": pkg_capacity,
        "pending_order_count": len(order_ids),
        "upcoming_orders": upcoming,
        "today": {
            "count": today_count,
            "revenue": today_amt,
            "cancelled": today_cancelled_count,
            "pending": pending_count,
            "preparing": preparing_count,
            "done": done_count,
        },
        "alerts": {
            "shortage_ing": len(shortage_ings),
            "shortage_tool": len(shortage_tools),
            "low_ing": len(low_ings),
            "low_tool": len(low_tools),
            "shortage_ing_names": [x["name"] for x in shortage_ings],
            "shortage_tool_names": [x["name"] for x in shortage_tools],
        },
    }


def preview_parse(raw_text):
    """预览解析结果（不入库）。
    食材按分类分组返回（与备餐表顺序一致：牛肉→猪肉→鸡肉→蔬菜→小料），
    餐具单独拎出到 preview_tableware。
    """
    parsed = parse_order_text(raw_text)
    matched = match_packages_in_db(parsed["packages"])
    # ⭐ 2026-12-04（517单）：不要配菜赠品→排除蔬菜/水果饮料类 + 换入食材（与真相源同步）
    _nsg = parsed.get("no_side_gift")
    _excluded_cats = set(_nsg["excluded_categories"]) if _nsg and _nsg.get("hit") else set()
    # ⭐ 2026-12-08「不要禽类」：按菜名排除鸡肉整类（与真相源同步）
    _excluded_names = set(_nsg["excluded_names"]) if _nsg and _nsg.get("excluded_names") else set()

    preview_ing = {}
    preview_tool = {}
    # ⭐ 2026-11-20（导出/预览/备餐页数量冲突根治）：天幕/蛋卷桌/椅子是**按整单搭建人数阶梯配**，
    #    不能在下面按套餐 per_package×quantity 累加（多套餐单会重复计，如 #423 天幕 1+1=2 而非 1）。
    #    与真相源 calc_order_tool_needs 同口径：先合计搭建人数，再调 tool_qty_by_people 一次。
    _setup_pkgs = [pk for pk in matched if "搭建" in (pk.get("service_type") or "")]
    _setup_people = sum((pk.get("people") or 0) * (pk.get("quantity") or 1) for pk in _setup_pkgs)
    # ⭐ 2026-12-04 用户钉死唯一口径：10人餐以上配装备=【按常规套餐标配相加】，备注写额外调整。
    #    蛋卷桌逐份套餐各算一次 tool_qty_by_people(=标配表)再相加；天幕/椅子仍按整单总人数(3桌一顶/=人数)。
    #    例：20人餐(10人餐×2) 蛋卷桌=3×2=6（旧的按套餐合并人数算法给5，是污染）。
    _setup_pkg_list = _setup_pkgs   # 逐份套餐列表（含 quantity 份数），供蛋卷桌按套餐相加
    _ladder_tools = {"天幕", "蛋卷桌", "椅子"}
    _ladder_done = set()
    with get_db() as conn:
        cur = conn.cursor()
        for pk in matched:
            if not pk["package_id"]:
                continue
            cur.execute("""
                SELECT pi.per_package, pi.portion_count, i.id, i.name, i.unit, i.stock, i.threshold, i.category
                FROM package_ingredients pi
                JOIN ingredients i ON pi.ingredient_id = i.id
                WHERE pi.package_id = ? AND pi.cost_only = 0
            """, (pk["package_id"],))
            for r in cur.fetchall():
                # ⭐ 2026-12-08：备注说「不要」的菜【保留但划掉】（与换出同机制），不直接从备餐表删除。
                _excluded = (bool(_excluded_cats) and r["category"] in _excluded_cats) or \
                            (bool(_excluded_names) and r["name"] in _excluded_names)
                amount = r["per_package"] * pk["quantity"]
                pc = r["portion_count"] or 1
                if r["id"] not in preview_ing:
                    preview_ing[r["id"]] = {
                        "id": r["id"], "name": r["name"], "unit": r["unit"],
                        "stock": r["stock"], "threshold": r["threshold"],
                        "need": 0, "category": r["category"] or "other",
                        "per_package": r["per_package"],
                        "portion_count": pc,
                        "portion_size": round(r["per_package"] / max(1, pc), 2),
                        "total_packages": 0,
                        "total_portions": 0,
                        "base_need": 0,          # 套餐本来用量（换菜前），用于弹窗拆分展示「原套餐 + 换入」
                        "base_portions": 0,
                    }
                if _excluded:
                    # 客户不要：记原量供划线显示，need 保持0、打 swapped_out
                    preview_ing[r["id"]]["base_need"] += amount
                    preview_ing[r["id"]]["base_portions"] += pc * pk["quantity"]
                    preview_ing[r["id"]]["swapped_out"] = True
                    preview_ing[r["id"]]["swap_out_qty"] = preview_ing[r["id"]].get("swap_out_qty", 0) + pc * pk["quantity"]
                    continue
                preview_ing[r["id"]]["need"] += amount
                preview_ing[r["id"]]["base_need"] += amount
                preview_ing[r["id"]]["total_packages"] += pk["quantity"]
                preview_ing[r["id"]]["portion_count"] = pc
                preview_ing[r["id"]]["total_portions"] = pc * preview_ing[r["id"]]["total_packages"]
                preview_ing[r["id"]]["base_portions"] = preview_ing[r["id"]]["total_portions"]
                preview_ing[r["id"]]["portion_size"] = round(preview_ing[r["id"]]["need"] / max(1, preview_ing[r["id"]]["total_portions"]), 2) if preview_ing[r["id"]]["total_portions"] else 0

            cur.execute("""
                SELECT pt.per_package, t.id, t.name, t.stock, t.threshold
                FROM package_tools pt
                JOIN tools t ON pt.tool_id = t.id
                WHERE pt.package_id = ?
            """, (pk["package_id"],))
            for r in cur.fetchall():
                # 阶梯装备按整单人数算一次（与 calc_order_tool_needs 同口径），不按套餐累加
                if r["name"] in _ladder_tools:
                    if r["name"] in _ladder_done:
                        continue
                    _ladder_done.add(r["name"])
                    # ⚠️ 与真相源一致：无搭建套餐(setup_people<=0)时这几项**完全不配**，
                    #    不能调 tool_qty_by_people(0)（蛋卷桌会返回 min1 → 半包单错配1张桌）。
                    if _setup_people <= 0:
                        continue  # 半包单不带这些装备，连 0 项都不列（与真相源口径一致）
                    if r["name"] == "蛋卷桌":
                        # 逐份套餐按标配相加：每份各算一次 × 份数（与 calc_order_tool_needs 同口径）
                        amount = sum(tool_qty_by_people("蛋卷桌", (_pk.get("people") or 0)) * (_pk.get("quantity") or 1)
                                     for _pk in _setup_pkg_list)
                    else:
                        amount = tool_qty_by_people(r["name"], _setup_people)
                else:
                    amount = r["per_package"] * pk["quantity"]
                if r["id"] not in preview_tool:
                    preview_tool[r["id"]] = {
                        "name": r["name"], "stock": r["stock"],
                        "threshold": r["threshold"], "need": 0,
                        "per_package": r["per_package"],
                    }
                preview_tool[r["id"]]["need"] += amount

        # 备注额外工具
        for tname, info in parsed["extra_tools"].items():
            qty = info["qty"] if isinstance(info, dict) else info
            mode = info.get("mode", "set") if isinstance(info, dict) else "set"   # 缺省=总数（用户确认的大多数情况）
            cur.execute("SELECT id, stock, threshold FROM tools WHERE name = ?", (tname,))
            r = cur.fetchone()
            if r:
                if r["id"] not in preview_tool:
                    preview_tool[r["id"]] = {
                        "name": tname, "stock": r["stock"],
                        "threshold": r["threshold"], "need": 0,
                        "per_package": qty,
                    }
                if mode == "set":
                    preview_tool[r["id"]]["need"] = qty      # 覆盖
                else:
                    preview_tool[r["id"]]["need"] += qty     # 增量

        # ⭐ 2026-12-04 与真相源同步：夹子=卡式炉、剪刀=ceil(卡式炉/2)；备注 set 卡式炉且未单独点名夹/剪时联动
        _ex = parsed["extra_tools"]
        _stove = _ex.get("卡式炉")
        if _stove and (isinstance(_stove, dict) and _stove.get("mode", "set") == "set"):
            cur.execute("SELECT id,name FROM tools WHERE name IN ('卡式炉','夹子','剪刀')")
            _tn = {r["name"]: r["id"] for r in cur.fetchall()}
            _lu = preview_tool.get(_tn.get("卡式炉"), {}).get("need", 0) if _tn.get("卡式炉") in preview_tool else None
            if _lu is not None:
                for _name, _want in (("夹子", _lu), ("剪刀", math.ceil(_lu / 2))):
                    _tid = _tn.get(_name)
                    if _tid and _tid in preview_tool and _name not in _ex:
                        preview_tool[_tid]["need"] = _want

        # 备注额外加菜：合并到 preview_ing（按食材 id），set 覆盖 / add 增量
        from parser import match_extra_ingredients_to_db
        extra_ings_matched = match_extra_ingredients_to_db(parsed.get("extra_ingredients", []))
        for ei in extra_ings_matched:
            iid = ei.get("matched_id")
            if not iid:
                continue
            cat = _subcategorize_meat(ei.get("matched_name", ""), ei.get("category", "other"))
            if cat in SAUCE_LIKE_CATS:
                cat = "sauce"
            mode = ei.get("mode", "add")
            amount = ei["total"]
            if iid in preview_ing:
                if mode == "set":
                    preview_ing[iid]["need"] = amount
                else:
                    preview_ing[iid]["need"] += amount
                preview_ing[iid]["per_package"] = ei["per_package"]
                preview_ing[iid]["total_packages"] = preview_ing[iid].get("total_packages", 0) + ei["qty"]
            else:
                preview_ing[iid] = {
                    "id": iid, "name": ei["matched_name"], "unit": ei["unit"],
                    "stock": ei["stock"], "threshold": ei["threshold"],
                    "need": amount, "category": cat,
                    "per_package": ei["per_package"],
                    "portion_count": 1,
                    "portion_size": ei["per_package"],
                    "total_packages": ei["qty"],
                    "total_portions": ei["qty"],
                }

        # ⭐ 2026-12-04（517单）：不要配菜赠品后「换X*N」的食材（与真相源同步）
        if _nsg and _nsg.get("hit") and _nsg.get("add_items"):
            for ei in match_extra_ingredients_to_db(_nsg["add_items"]):
                iid = ei.get("matched_id")
                if not iid:
                    continue
                cat = _subcategorize_meat(ei.get("matched_name", ""), ei.get("category", "other"))
                if cat in SAUCE_LIKE_CATS:
                    cat = "sauce"
                amount = ei["total"]
                if iid in preview_ing:
                    preview_ing[iid]["need"] += amount
                    preview_ing[iid]["total_packages"] = preview_ing[iid].get("total_packages", 0) + ei["qty"]
                else:
                    preview_ing[iid] = {
                        "id": iid, "name": ei["matched_name"], "unit": ei["unit"],
                        "stock": ei["stock"], "threshold": ei["threshold"],
                        "need": amount, "category": cat,
                        "per_package": ei["per_package"], "portion_count": 1,
                        "portion_size": ei["per_package"],
                        "total_packages": ei["qty"], "total_portions": ei["qty"],
                    }

        # 备注换菜：把换菜生效到预览食材（与 calc_order_requirements 完全一致的算法），
        # 这样"食材需求预览"就是备餐页最终会显示的那张表，粘贴时就能逐项核对识别对没。
        # need 对应 calc 里的 total；per_package/portion_count/total_portions 字段含义一致。
        for sw in (parsed.get("dish_swaps") or []):
            to_id = match_ingredient_id_by_name(sw.get("to"))
            if not to_id:
                continue
            froms = sw.get("froms") or [[sw.get("from"), None]]
            explicit = bool(sw.get("explicit", False))
            multi = len(froms) > 1
            to_qty = sw.get("to_qty", 1) or 1
            use_old = (not explicit) and (not multi)

            removed_total = 0.0
            for fitem in froms:
                fname = fitem[0] if isinstance(fitem, (list, tuple)) else fitem
                fqty = fitem[1] if isinstance(fitem, (list, tuple)) else None
                src_id = match_ingredient_id_by_name(fname)
                if not src_id or src_id not in preview_ing:
                    continue
                info = preview_ing[src_id]
                if info.get("need", 0) <= 0:
                    continue
                if use_old:
                    removed_total += info["need"]
                    info["need"] = 0
                    info["swapped_out"] = True
                else:
                    tp = info.get("total_portions", info.get("portion_count", 0)) or 0
                    portion = (info["need"] / tp) if tp > 0 else info["need"]
                    rm = portion * (fqty if fqty else 1e9)
                    if rm >= info["need"]:
                        removed_total += info["need"]
                        info["need"] = 0
                        info["swapped_out"] = True
                    else:
                        removed_total += rm
                        info["need"] -= rm

            if use_old:
                add = removed_total
            else:
                to_info = preview_ing.get(to_id)
                if to_info:
                    pc = to_info.get("portion_count", 0) or 1
                    dst_portion = (to_info.get("per_package", 0) or 0) / pc if pc > 0 else 100.0
                else:
                    dst_portion = 100.0
                add = dst_portion * to_qty
            if to_id not in preview_ing:
                cur.execute("SELECT name, unit, stock, threshold, category FROM ingredients WHERE id = ?", (to_id,))
                r = cur.fetchone()
                if r:
                    preview_ing[to_id] = {
                        "id": to_id, "name": r["name"], "unit": r["unit"],
                        "stock": r["stock"], "threshold": r["threshold"],
                        "need": 0, "category": r["category"] or "other",
                        "per_package": 100.0, "portion_count": 1,
                        "portion_size": 100.0, "total_packages": 0, "total_portions": 0,
                        "base_need": 0, "base_portions": 0,
                    }
            if to_id in preview_ing:
                preview_ing[to_id]["need"] = round(preview_ing[to_id].get("need", 0) + add, 2)
                preview_ing[to_id]["swapped_in"] = True
                preview_ing[to_id]["total_portions"] = (preview_ing[to_id].get("total_portions", 0) or 0) + to_qty
                # ⭐ 2026-12-05：每份克数恒等于底层 per_package，不用 need/份数重算（会把五花肉180摊薄成90/150/165）
                preview_ing[to_id]["portion_size"] = preview_ing[to_id].get("per_package", 0)

    # 细分 meat → beef/pork/chicken，合并小料类，分离餐具
    for v in preview_ing.values():
        v["category"] = _subcategorize_meat(v["name"], v["category"])
        if v["category"] in SAUCE_LIKE_CATS:
            v["category"] = "sauce"
        v["need"] = round(v["need"], 2)
        v["shortage"] = round(max(0, v["need"] - v["stock"]), 2)
        v["warning"] = v["stock"] <= v["threshold"]

    tool_list = []
    for v in preview_tool.values():
        v["shortage"] = max(0, v["need"] - v["stock"])
        v["warning"] = v["stock"] <= v["threshold"]
        tool_list.append(v)

    # 食材按分类分组（主表顺序），包装/餐具单独拎出
    ing_by_cat = {}
    packaging_list = []
    utensil_list = []
    for cat in CATEGORY_ORDER:
        items = [v for v in preview_ing.values() if v["category"] == cat]
        if items:
            ing_by_cat[cat] = sorted(items, key=lambda x: (_get_fixed_sort_index(x["name"], cat), -x["need"]))
    packaging_list = [v for v in preview_ing.values() if v["category"] == PACKAGING_CATEGORY]
    packaging_list = sorted(packaging_list, key=lambda x: -x["need"])
    utensil_list = [v for v in preview_ing.values() if v["category"] == UTENSIL_CATEGORY]
    utensil_list = sorted(utensil_list, key=lambda x: -x["need"])

    parsed["matched_packages"] = matched
    parsed["preview_ingredients"] = ing_by_cat  # dict: {category: [items]}
    parsed["preview_packaging"] = packaging_list
    parsed["preview_tableware"] = utensil_list
    # ⭐ 2026-12-08（气罐1.5个）：工具份数显示向上取整（1.5→2），备货按整数拿才不缺。
    #    只改预览/展示用的 need；真相源 calc_order_ingredient_net 的 total 仍保留1.5（成本按1.5罐算）。
    for _tl in tool_list:
        if _tl.get("need") is not None:
            _tl["need"] = math.ceil(_tl["need"])
    parsed["preview_tools"] = sort_tools(tool_list, "need")

    # 备注额外加菜已在上方合并进 preview_ing（set 覆盖 / add 增量）
    parsed["preview_extra_ingredients"] = extra_ings_matched
    return parsed


# 食材分类展示顺序与中文名（用户要求：牛肉、猪肉、鸡肉、蔬菜、小料）
# 注：packaging/utensil 不在主表展示，单独拎出到包装核对区和餐具核对区
CATEGORY_ORDER = ["beef", "pork", "chicken", "vegetable", "side", "sauce", "drink", "packaging", "utensil", "other", "tool"]
CATEGORY_LABEL = {
    "beef": "🥩 牛肉",
    "pork": "🥓 猪肉",
    "chicken": "🍗 鸡肉",
    "vegetable": "🥬 素菜",
    "side": "🥗 小菜",
    "sauce": "🧂 小料",
    "drink": "🎁 赠品",
    "packaging": "📦 食材包装",
    "utensil": "🍱 客户餐具",
    "other": "📦 其他",
    "tool": "🔧 工具",
}

# 食材包装（独立分类，与菜单页一致）
PACKAGING_CATEGORY = "packaging"
# 客户餐具/工具（独立分类，与菜单页一致）
UTENSIL_CATEGORY = "utensil"
# 工具分类
TOOL_CATEGORY = "tool"

# 小料类：不再合并，side/sauce/drink 各自独立分类显示
# （与菜单页 CAT_ORDER 一致：素菜→小菜→小料→赠品→食材包装→客户餐具→其他→工具）
SAUCE_LIKE_CATS = set()


def _subcategorize_meat(name, current_cat):
    """把 meat 类按食材名细分成 beef / pork / chicken。
    韩式风味肠归 pork（市售多为猪肉肠）。
    爆汁烤小肠归 beef（实际是牛肠）。
    奶香小馒头归 vegetable（用户指定素菜类）。
    """
    n = name or ""
    # 馒头归素菜（用户指定）
    if "馒头" in n:
        return "vegetable"
    if current_cat != "meat":
        return current_cat
    # 小肠优先归牛肉（爆汁烤小肠 = 牛肠）
    if "小肠" in n:
        return "beef"
    if "牛" in n:
        return "beef"
    if "鸡" in n or "掌中宝" in n or "脚筋" in n or "郡肝" in n:
        return "chicken"
    if "猪" in n or "五花肉" in n or "松板肉" in n or "梅花肉" in n or "肠" in n:
        return "pork"
    return "other"


# 食材固定排序顺序（用户指定，所有菜单/备餐/订单详情统一）
# 每个条目：(分类, 关键词)，按列表顺序赋索引 0,1,2,...
# 不在列表里的食材排在最后（索引 999），按用量降序
INGREDIENT_FIXED_ORDER = [
    # 牛肉（菜单正式名）：南美安格斯肥牛、薄荷拌牛肉、薄裙、奶香牛骰子、爆汁烤小肠
    ("beef", "南美安格斯肥牛"),
    ("beef", "薄荷拌牛肉"),
    ("beef", "薄裙"),
    ("beef", "奶香牛骰子"),
    ("beef", "爆汁烤小肠"),
    # 猪肉（菜单正式名）：精选五花肉薄切、沙葱小香猪、原切松板肉、韩式风味肠、原切梅花肉
    ("pork", "精选五花肉薄切"),
    ("pork", "沙葱小香猪"),
    ("pork", "原切松板肉"),
    ("pork", "韩式风味肠"),
    ("pork", "原切梅花肉"),
    # 鸡肉（菜单正式名）：麻辣鸡尖、葱香小郡肝、蒜香鸡腿肉、奥尔良鸡翅根、秘制掌中宝、麻辣鸡脚筋
    ("chicken", "麻辣鸡尖"),
    ("chicken", "葱香小郡肝"),
    ("chicken", "蒜香鸡腿肉"),
    ("chicken", "奥尔良鸡翅根"),
    ("chicken", "秘制掌中宝"),
    ("chicken", "麻辣鸡脚筋"),
    # 素菜（菜单正式名）：生菜、包浆豆腐、厚切西葫芦、土豆片、奶香小馒头、韭菜、杏鲍菇、洋葱
    ("vegetable", "生菜"),
    ("vegetable", "包浆豆腐"),
    ("vegetable", "厚切西葫芦"),
    ("vegetable", "土豆片"),
    ("vegetable", "奶香小馒头"),
    ("vegetable", "韭菜"),
    ("vegetable", "杏鲍菇"),
    ("vegetable", "洋葱"),
    # 小菜（菜单正式名）：海带丝、辣椒段、辣白菜、蒜片
    ("side", "海带丝"),
    ("side", "辣椒段"),
    ("side", "辣白菜"),
    ("side", "蒜片"),
    # 蘸料（菜单正式名）：川香经典蘸料、坚果五香蘸料、酸辣烤肉汁
    ("sauce", "川香经典蘸料"),
    ("sauce", "坚果五香蘸料"),
    ("sauce", "酸辣烤肉汁"),
]


def _get_fixed_sort_index(name, category):
    """返回固定排序索引（0-based）。不在列表里的返回 999（排最后）。"""
    n = name or ""
    for idx, (cat, kw) in enumerate(INGREDIENT_FIXED_ORDER):
        if cat == category and kw in n:
            return idx
    return 999


# 工具固定排序顺序（用户指定，所有页面统一）：
# 天幕、桌子(蛋卷桌)、椅子、卡式炉、烤盘、气罐(燃气罐)、夹子、剪刀
TOOL_FIXED_ORDER = [
    "天幕", "蛋卷桌", "椅子", "卡式炉", "烤盘", "燃气罐", "夹子", "剪刀",
]


def _tool_sort_index(name):
    """返回工具固定排序索引。不在列表里的返回 999（排最后）。"""
    n = name or ""
    for idx, kw in enumerate(TOOL_FIXED_ORDER):
        if kw in n or n in kw:
            return idx
    return 999


def sort_tools(items, key="need", name_field="name"):
    """按固定顺序排序工具列表，相同顺序按 key 降序。"""
    return sorted(items, key=lambda x: (_tool_sort_index(x.get(name_field, "")), -x.get(key, 0)))


def sort_ingredients(items, name_field="name", cat_field="category"):
    """食材列表排序：先按 CATEGORY_ORDER 分类，组内按 INGREDIENT_FIXED_ORDER 固定顺序，
    不在固定列表的按库存升序（低库存排前面）。
    同时自动细分 meat 类 → beef/pork/chicken。
    输入可以是 dict 列表，返回新的排好序的 dict 列表，且每个 dict 的 category 已被细分。
    """
    # 先细分 category
    for x in items:
        x[cat_field] = _subcategorize_meat(x.get(name_field, ""), x.get(cat_field, "other"))

    # 按 CATEGORY_ORDER + 固定索引排序
    cat_rank = {cat: i for i, cat in enumerate(CATEGORY_ORDER)}

    def _sort_key(x):
        cat = x.get(cat_field, "other")
        cat_idx = cat_rank.get(cat, 999)
        fixed_idx = _get_fixed_sort_index(x.get(name_field, ""), cat)
        # 不在固定列表的（fixed_idx=999），按 stock 升序（低库存优先）
        if fixed_idx >= 999:
            stock = x.get("stock", 0) or 0
            return (cat_idx, 999, stock)
        return (cat_idx, fixed_idx, 0)

    return sorted(items, key=_sort_key)


def calc_raw_changes(o):
    """对比「原始录入原文」与「当前订单」，列出后来被改过的字段。

    2026-11-15 用户定：查询原始单据时，要能一眼看到这单后来改过什么
    （例：388 原文「4人餐」、现在手改成「6人餐」；336 原文备注「无」、现在「美团纯餐」）。
    返回 [{line, label, from, to}]；line 是原文行首关键词，供前端定位到对应那一行。
    ⚠️ 归一规则是重点：时间 `12.30` vs `12:30`、备注引号、`无`=空、地址解析截断
    都**不算改动**，否则满屏假标注反而没人看。解析口径复用 parse_order_text，一处为准。
    """
    from parser import parse_order_text, own_raw_block
    raw = (o.get("own_raw_text") or "").strip()
    if not raw:
        try:
            raw = own_raw_block(o.get("raw_text") or "", o.get("contact_name") or "",
                                o.get("contact_phone") or "", o.get("amount"),
                                o.get("address") or "") or (o.get("raw_text") or "")
        except Exception:
            raw = o.get("raw_text") or ""
    if not raw:
        return []
    try:
        p = parse_order_text(raw) or {}
    except Exception:
        return []

    changes = []

    def add(line, label, a, b):
        if a != b:
            changes.append({"line": line, "label": label, "from": str(a), "to": str(b)})

    # ① 套餐：原文 packages 用 max_people，当前用 people；按 (人数, 份数) 排序比
    def _pkg_list(items, key):
        out = []
        for x in (items or []):
            try:
                n = int(x.get(key) or x.get("people") or 0)
                q = int(x.get("quantity") or 1)
                if n:
                    out.append((n, q))
            except (TypeError, ValueError):
                pass
        return sorted(out)

    old_p = _pkg_list(p.get("packages"), "max_people")
    new_p = _pkg_list(o.get("packages"), "people")
    if old_p and new_p and old_p != new_p:
        fmt = lambda v: "、".join("%d人餐×%d" % (n, q) for n, q in v)
        add("预约项目", "套餐", fmt(old_p), fmt(new_p))

    # ② 备注：去引号/空白，"无" 视作空（原文常带引号，属格式噪音不算改动）
    def _note(v):
        s = str(v or "").strip().strip('"').strip()
        return "" if s == "无" else s

    a, b = _note(p.get("note")), _note(o.get("note"))
    if a != b:
        add("备注", "备注", a or "（无）", b or "（无）")

    # ③ 时间：统一归一成 HH:MM 再比，12.30 与 12:30 不算改动
    def _time(v):
        if not v:
            return ""
        t = parse_time_str(v)
        return "%02d:%02d" % t if t else str(v).strip()

    for line, key in (("用餐时间", "meal_time"), ("搭建时间", "setup_time"),
                      ("预约时间", "booking_time")):
        a, b = _time(p.get(key)), _time(o.get(key))
        if a and b and a != b:
            add(line, line, a, b)

    # ④ 金额/押金：按数字比
    def _num(v):
        try:
            return round(float(v), 2)
        except (TypeError, ValueError):
            return None

    for line, key in (("金额", "amount"), ("押金", "deposit")):
        a, b = _num(p.get(key)), _num(o.get(key))
        if a is not None and b is not None and abs(a - b) > 0.01:
            add(line, line, "%g" % a, "%g" % b)

    # ⑤ 地址：原文解析值若是当前值的前缀（解析截断），不算改动
    a, b = str(p.get("address") or "").strip(), str(o.get("address") or "").strip()
    if a and b and not (b.startswith(a) or a.startswith(b)):
        add("预约地址", "地址", a, b)

    # ⑥ 联系人 / 电话
    for line, label, key in (("联系人", "联系人", "contact_name"),
                             ("联系电话", "电话", "contact_phone")):
        a, b = str(p.get(key) or "").strip(), str(o.get(key) or "").strip()
        if a and b and a != b:
            add(line, label, a, b)
    return changes


def calc_merged_prep(order_ids):
    """合并多订单的备餐需求。
    返回：
      orders: [{id, booking_time, meal_time, address, contact_name, packages, urgency, delivered, served}]
      ingredients: {category: [{id, name, unit, total, shortage, stock, ...}]}  按分类
      tools: [{id, name, total, shortage, stock, ...}]
      tableware: [{id, name, unit, total, ...}]  餐具单独拎出给打包核对
      checked_map: {"ing_<id>": bool, "tool_<id>": bool}  合并勾选状态（全部子项勾了才算勾）
    """
    if not order_ids:
        order_ids = []

    # 拉取订单基础信息
    orders = []
    with get_db() as conn:
        cur = conn.cursor()
        for oid in order_ids:
            cur.execute("""
            SELECT id, booking_date, booking_time, meal_time, address, contact_name,
                   contact_phone, amount, deposit, setup_time, pickup_time,
                   status, note, delivered, served, delivery_team,
                   created_by, created_by_name, raw_text
            FROM orders WHERE id = ?
            """, (oid,))
            r = cur.fetchone()
            if not r:
                continue
            o = dict(r)
            cur.execute("""
                SELECT op.quantity, op.people, p.name, op.setup_flag
                FROM order_packages op
                LEFT JOIN packages p ON op.package_id = p.id
                WHERE op.order_id = ?
            """, (oid,))
            o["packages"] = [dict(x) for x in cur.fetchall()]
            # 备餐「按订单」视图要显示"原录入订单"原文：用 own_raw_block 切出本单片段，
            # 避免批量粘贴多单时把别人的原文也带出来。
            try:
                from parser import own_raw_block as _orb
                o["own_raw_text"] = _orb(o.get("raw_text"), o.get("contact_name"),
                                         o.get("contact_phone"), o.get("amount"), o.get("address"))
            except Exception:
                o["own_raw_text"] = o.get("raw_text") or ""
            # 备注要点：换菜/加菜写在备注里，简略表要能一眼看到（否则等于"备注被省略"）
            # ⚠️ 2026-10-25 修：用户改过备注(note)后以 note 为准——raw_text 是原始录入信息，
            # 不更新；直接用原文解析会显示用户已删掉的换菜/加菜徽标。
            try:
                from parser import parse_order_text as _pot
                _pp = _pot(o.get("own_raw_text") or "") or {}
                _note = (o.get("note") or "").strip()
                if _note and _note != "无":
                    from parser import _parse_extra_ingredients as _pei, _parse_dish_swaps as _pds
                    _pp = {"extra_ingredients": _pei(_note), "dish_swaps": _pds(_note)}
                o["has_swap"] = bool(_pp.get("dish_swaps"))
                o["has_extra"] = bool(_pp.get("extra_ingredients"))
            except Exception:
                o["has_swap"] = False
                o["has_extra"] = False
            # 地点分两级（2026-10-25 用户定）：
            #   addr_group  = 一级地点（青龙湖 / 江家艺苑…归一后的名字），占主要位置、也用于分组
            #   addr_detail = 小地区（原地址去掉一级地名后的剩余，如"二期"、"东入口儿童乐园区"），
            #                 在最下一排小字显示，不挤占主要版面
            try:
                from addresses import canonical_address as _ca
                _addr = (o.get("address") or "").strip()
                # 一级地点（2026-11-13 用户定）：青龙湖一期 / 青龙湖二期 都是独立的一级地址，
                # 整段原样显示（如"青龙湖一期游船码头""青龙湖二期"），不再拆成"青龙湖 / 一期游船码头"。
                # 这样一期与二期在简略表里是同样的"完整一级地址"格式（二期此前靠 len<=3 巧合成了完整格式，
                # 一期带更长后缀时却被拆开，现统一处理）。分组/是否本店仍按原口径：只有"青龙湖二期"算本店。
                _first_level = None
                if _addr.startswith("青龙湖二期"):
                    _first_level = "青龙湖二期"
                elif _addr.startswith("青龙湖一期"):
                    _first_level = "青龙湖一期"
                if _first_level:
                    o["addr_group"] = _first_level
                    o["addr_main"] = _addr
                    o["addr_detail"] = ""
                else:
                    _g = _ca(_addr) or _addr      # 归一值：分组用（青龙湖 / 江家艺苑）
                    o["addr_group"] = _g or "未填地点"
                    _d = ""
                    if _g and _g in _addr:
                        _d = _addr.replace(_g, "", 1).strip(" 　·、,，-—~(")
                    # 细节很短（"二期" / "A区"…）说明它只是地名后缀、不是独立点位：不单独占一行。
                    if _d and len(_d) <= 3:
                        o["addr_main"] = _addr or "未填地点"
                        o["addr_detail"] = ""
                    else:
                        o["addr_main"] = _g or _addr or "未填地点"
                        o["addr_detail"] = _d
            except Exception:
                o["addr_group"] = o.get("address") or "未填地点"
                o["addr_main"] = o.get("address") or "未填地点"
                o["addr_detail"] = ""
            # 标准时间：分档/排序/提前量统一口径（见 norm_order_time），前端只读 time_std
            o["time_std"] = norm_order_time(o.get("meal_time"), o.get("booking_time"))
            # 原单改动标注：查「原始录入」时能看到这单后来改过哪些字段（见 calc_raw_changes）
            try:
                o["raw_changes"] = calc_raw_changes(o)
            except Exception:
                o["raw_changes"] = []
            o["urgency"] = calc_prep_urgency(o)
            orders.append(o)

    # ⭐ 2026-12-05：每份克数唯一真相源 = 食材表 portion_grams。
    #    合并视图曾把 per_package 和 portion_count 分别取各样本最大值再相除，
    #    不同来源(套餐360/2份 vs 加菜180/1份)混算 → 五花肉被摊薄成90g（用户报"只有15人餐正常"）。
    _portion_grams_by_id = {}
    try:
        with get_db() as _c:
            for _r in _c.execute("SELECT id, portion_grams FROM ingredients WHERE unit='g' AND portion_grams IS NOT NULL"):
                _portion_grams_by_id[_r["id"]] = _r["portion_grams"]
    except Exception:
        pass

    # 逐单算需求并合并
    ing_merge = {}  # ing_id -> {name, unit, category, total, stock, threshold, order_ids, per_package_samples, total_packages}
    tool_merge = {}  # tool_id -> {name, total, stock, threshold}
    # 记录每个 (order_id, item_type, item_id) 的明细，用于勾选
    detail_keys = []  # [(order_id, item_type, item_id)]

    for o in orders:
        req = calc_order_requirements(o["id"])
        # 订单级「客户报的餐具数」：供简略表订单行标徽标，从本单需求里读，不另写解析。
        # ⭐ 同单只会命中一种写法（inc=多拿N套 / total=报N份），取第一条即可。
        _ut = [x for x in req["ingredients"] if x.get("ut_specified")]
        o["ut_specified"] = _ut[0]["ut_specified"] if _ut else 0
        o["ut_mode"] = (_ut[0].get("ut_mode") or "") if _ut else ""
        o["ut_inc"] = (_ut[0].get("ut_inc") or 0) if _ut else 0
        for ing in req["ingredients"]:
            key = ing["id"]
            if key not in ing_merge:
                ing_merge[key] = {
                    "id": ing["id"], "name": ing["name"], "unit": ing["unit"],
                    "category": "other", "total": 0, "stock": ing["stock"],
                    "threshold": ing["threshold"], "order_ids": [],
                    "per_package_samples": [],  # [(per_package, order_quantity), ...]
                    "portion_count_samples": [],  # [(portion_count, order_quantity), ...]
                    "total_packages": 0,
                    "total_portions": 0,
                    "extra_added": False,
                    "extra_qty": 0,
                    "swap_qty": 0,
                    "swap_out_qty": 0,
                    "ut_vals": [],
                    "ut_modes": [],
                    "ut_incs": [],
                }
            ing_merge[key]["total"] += ing["need"]
            if ing.get("ut_specified"):
                ing_merge[key]["ut_vals"].append(ing["ut_specified"])
                ing_merge[key]["ut_modes"].append(ing.get("ut_mode") or "total")
                ing_merge[key]["ut_incs"].append(ing.get("ut_inc") or 0)
            if ing.get("swapped_in"):
                ing_merge[key]["swapped_in"] = True
                ing_merge[key]["swap_qty"] += ing.get("swap_qty") or 0
            if ing.get("swapped_out"):
                ing_merge[key]["swapped_out"] = True
                ing_merge[key]["swap_out_qty"] += ing.get("swap_out_qty") or 0
                ing_merge[key]["swapped_out_order_ids"] = ing_merge[key].get("swapped_out_order_ids", []) + [o["id"]]
                # 原量取各换出单的最大值（显示「原X，已换出」；多单换出量不同时取最大作代表）
                if ing.get("base_need"):
                    ing_merge[key]["base_need"] = max(ing_merge[key].get("base_need", 0), ing["base_need"])
            if ing.get("extra_added"):
                ing_merge[key]["extra_added"] = True
                ing_merge[key]["extra_qty"] += ing.get("extra_qty") or 0
            ing_merge[key]["order_ids"].append(o["id"])
            ing_merge[key]["per_package_samples"].append((ing.get("per_package"), ing.get("order_qty", 1)))
            ing_merge[key]["portion_count_samples"].append((ing.get("portion_count", 1), ing.get("order_qty", 1)))
            ing_merge[key]["total_packages"] += ing.get("order_qty", 1)
            ing_merge[key]["total_portions"] += ing.get("total_portions", 0)
            detail_keys.append((o["id"], "ingredient", ing["id"]))
        for tl in req["tools"]:
            key = tl["id"]
            if key not in tool_merge:
                tool_merge[key] = {
                    "id": tl["id"], "name": tl["name"], "total": 0,
                    "our_total": 0, "team2_total": 0,   # ⭐ 2026-11-29 团队2自带装备不占库存
                    "stock": tl["stock"], "threshold": tl["threshold"], "order_ids": [],
                    "per_package_samples": [], "total_packages": 0,
                    # 物理库存（未扣占用）；合并后用于还原"本批自己占掉的那部分"，避免假缺口
                    "total_stock": tl.get("total_stock", tl["stock"]),
                    # 备注真追加装备（+2把椅子）：合并后若所有来源单都追加且同数 → 显示「➕加N」，混合则不加标
                    "tool_extra_qtys": [],
                    "tool_extra_order_ids": [],
                }
            tool_merge[key]["total"] += tl["need"]
            # ⭐ 团队2自带装备：单独记 our_total(我们自己的需求=占库存的) / team2_total(不占库存)
            if (o.get("delivery_team") or 1) == 2:
                tool_merge[key]["team2_total"] += tl["need"]
            else:
                tool_merge[key]["our_total"] += tl["need"]
            tool_merge[key]["order_ids"].append(o["id"])
            tool_merge[key]["per_package_samples"].append((tl.get("per_package"), tl.get("order_qty", 1)))
            tool_merge[key]["total_packages"] += tl.get("order_qty", 1)
            if tl.get("extra_added"):
                tool_merge[key]["tool_extra_qtys"].append(tl.get("extra_qty") or 0)
                tool_merge[key]["tool_extra_order_ids"].append(o["id"])
            detail_keys.append((o["id"], "tool", tl["id"]))

    # 补全食材 category + 细分 meat + 合并小料类
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, category, name FROM ingredients")
        cat_map = {r["id"]: (r["category"], r["name"]) for r in cur.fetchall()}
    for k, v in ing_merge.items():
        raw_cat, name = cat_map.get(k, ("other", v["name"]))
        # 细分 meat → beef/pork/chicken
        sub_cat = _subcategorize_meat(name, raw_cat)
        # 合并小料类
        if sub_cat in SAUCE_LIKE_CATS:
            sub_cat = "sauce"
        v["category"] = sub_cat
        # 取代表单份量（per_package）：取所有样本里的最大值（最常见规格）
        samples = [p for p, _ in v["per_package_samples"] if p]
        v["per_package"] = max(samples) if samples else v["total"]
        # 取代表 portion_count（份数）：取所有样本里的最大值
        pc_samples = [p for p, _ in v.get("portion_count_samples", []) if p]
        v["portion_count"] = max(pc_samples) if pc_samples else 1
        v["total_portions"] = v.get("total_portions", v["portion_count"] * v["total_packages"])
        # ⭐ 2026-12-05：每份克数恒取食材表 portion_grams（唯一真相源），不再用 per_package/portion_count 混算。
        #    五花肉永远180g/份；无底层值(非g食材)才退回原计算。
        _pg = _portion_grams_by_id.get(v.get("id"))
        v["portion_size"] = _pg if _pg else round(v["per_package"] / max(1, v["portion_count"]), 2)
        v["order_count"] = len(v["order_ids"])
        v["shortage"] = round(max(0, v["total"] - v["stock"]), 2)
        # ⭐ 2026-11-20：换出项收口——只有「合并后总量=0 且所有来源单都把它换出」才保留 swapped_out
        #    （划线+全0，方便核对）；只要有一单还要这道菜（total>0）就不当换出显示，避免误划掉正常菜。
        if v.get("swapped_out"):
            _out_ids = set(v.get("swapped_out_order_ids") or [])
            if v["total"] > 0 or len(_out_ids) < len(v["order_ids"]):
                v["swapped_out"] = False
                v["swap_out_qty"] = 0
            else:
                v["base_need"] = v.get("base_need", 0)  # 透传给渲染层显示「原X，已换出」
                # ⭐ 2026-12-08：换出/不要项数据也归零（与真相源输出段口径一致），
                #    避免别的消费方误用 portion_size=1500 之类的原值（前端 isOut 分支虽已显示0）。
                v["total_portions"] = 0
                v["portion_size"] = 0
        # 客户报餐具数的标注：所有来源单都报同一个数 → 显示具体数字；混合情况只标「按客户数」，不误导
        _vals = set(x for x in v.get("ut_vals", []) if x)
        if _vals:
            v["ut_specified"] = max(_vals)
            v["ut_specified_exact"] = (len(_vals) == 1 and len(v["ut_vals"]) == len(v["order_ids"]))
            # ⭐ 写法类型（2026-11-15）：全来源单都是「多拿N套」且 N 一致 → 徽标显示增量；
            #    全是「报N份」→ 显示总数；混合（总数+增量混、或增量数不同）→ 只显示「按客户数」。
            _modes = set(v.get("ut_modes", []))
            _incs = set(x for x in v.get("ut_incs", []) if x)
            if len(_modes) == 1 and "inc" in _modes and len(_incs) == 1:
                v["ut_mode"] = "inc"
                v["ut_inc"] = next(iter(_incs))
            elif len(_modes) == 1 and "total" in _modes:
                v["ut_mode"] = "total"
                v["ut_inc"] = 0
            else:
                v["ut_mode"] = ""
                v["ut_inc"] = 0
        else:
            v["ut_specified"] = 0
            v["ut_specified_exact"] = False

    for v in tool_merge.values():
        samples = [p for p, _ in v["per_package_samples"] if p]
        v["per_package"] = max(samples) if samples else v["total"]
        v["order_count"] = len(v["order_ids"])
        # ⚠️ 2026-11-13 修（用户报"需要14个卡式炉却显示缺11"）：tl["stock"] 是"总库存−全部未完成订单占用"，
        # 而本批这些单自己就是占用来源，等于把本批需求重复扣了一次 → 3库存/缺11 的假警报。
        # 合并表看的是"这一批够不够"，应把本批自身占用加回：可用 = min(物理库存, 原可用 + 本批需求)。
        # 本批需求=13 时 3+14=17（=物理库存）；14 需求 vs 17 物理库存 → 不缺。跨批的其它占用仍被扣掉。
        _total_stock = v.get("total_stock")
        if _total_stock is not None:
            v["stock"] = min(_total_stock, (v["stock"] or 0) + (v["total"] or 0))
        # ⭐ 2026-11-29：团队2自带装备不占库存——缺口按「我们自己的需求 our_total」算，
        #    不是全部 total。例：15单需15顶天幕，其中团队2有3单 → 只按13顶判断库存够不够。
        _our = v.get("our_total", v["total"])
        v["shortage"] = max(0, _our - v["stock"])
        # ⭐ 合并后「➕加N」标记：所有来源单都追加了同一数量 → 显示具体数；混合/部分追加 → 不加标，避免误导
        _eq = set(v.get("tool_extra_qtys") or [])
        if _eq and len(_eq) == 1 and len(v.get("tool_extra_order_ids") or []) == len(v["order_ids"]):
            v["extra_added"] = True
            v["extra_qty"] = next(iter(_eq))
        else:
            v["extra_added"] = False
            v["extra_qty"] = 0

    # 勾选状态：从 prep_checklist 查，某合并项只有当所有相关 order 的该 item 都勾了才算勾
    checked_map = {}
    with get_db() as conn:
        cur = conn.cursor()
        # 收集每个 (order_id, item_type, item_id) 的 checked
        cur.execute("""
            SELECT order_id, item_type, item_id, checked FROM prep_checklist
            WHERE order_id IN (%s)
        """ % ",".join("?" * len(order_ids)) if order_ids else "SELECT 1 WHERE 0",
                    tuple(order_ids) if order_ids else ())
        if order_ids:
            rows = cur.fetchall()
            checked_detail = {(r["order_id"], r["item_type"], r["item_id"]): bool(r["checked"]) for r in rows}
        else:
            checked_detail = {}

    # 按 item_id 聚合：同类型同item的所有detail都checked才算
    ing_checked = {}
    tool_checked = {}
    for oid, itype, iid in detail_keys:
        c = checked_detail.get((oid, itype, iid), False)
        if itype == "ingredient":
            ing_checked.setdefault(iid, []).append(c)
        else:
            tool_checked.setdefault(iid, []).append(c)
    for iid, vals in ing_checked.items():
        checked_map[f"ing_{iid}"] = all(vals) and len(vals) > 0
    for iid, vals in tool_checked.items():
        checked_map[f"tool_{iid}"] = all(vals) and len(vals) > 0

    # 食材按分类分组（主表顺序：牛肉、猪肉、鸡肉、蔬菜、小料、其他）
    # 小肠在牛肉类里排最末
    ingredients_by_cat = {}
    for cat in CATEGORY_ORDER:
        items = [v for v in ing_merge.values() if v["category"] == cat]
        if items:
            ingredients_by_cat[cat] = sorted(items, key=lambda x: (_get_fixed_sort_index(x["name"], cat), -x["total"]))

    # 食材包装单独拎出（不在主表显示，给包装核对区）
    packaging = [v for v in ing_merge.values() if v["category"] == PACKAGING_CATEGORY]
    packaging = sorted(packaging, key=lambda x: -x["total"])
    # 客户餐具/工具单独拎出（给餐具分拣打包区）
    utensil = [v for v in ing_merge.values() if v["category"] == UTENSIL_CATEGORY]
    utensil = sorted(utensil, key=lambda x: -x["total"])

    tools_list = sort_tools(list(tool_merge.values()), "total")

    return {
        "orders": orders,
        "ingredients": ingredients_by_cat,
        "tools": tools_list,
        "packaging": packaging,
        "tableware": utensil,
        "checked_map": checked_map,
    }


# ===== 餐标配餐器 =====
# 思路：基于现有套餐的"人均配比"做线性扩展
# 1. 按 per_person_budget 找最接近的现有套餐做基准
# 2. 按人数比例缩放 package_ingredients
# 3. 成本校验（目标 38-45%）：超了减高价牛肉，不够加饱腹菜
# 4. 工具按人数配：椅子=人数，炉子=ceil(人数/4)

def _subcat(name, cat):
    """细分肉类的统一口径（与 menu.html 前端 subcategorize 一致）。"""
    if '馒头' in name:
        return 'vegetable'
    if cat != 'meat':
        return cat
    if '小肠' in name:
        return 'beef'
    if any(k in name for k in ['牛', '肥牛', '牛肋', '牛骰', '安格斯']):
        return 'beef'
    if any(k in name for k in ['鸡', '鸡翅', '鸡腿', '郡肝', '掌中宝', '脚筋']):
        return 'chicken'
    if any(k in name for k in ['猪', '五花', '香猪', '松板', '梅花', '风味肠', '肠']):
        return 'pork'
    return 'beef'


def _get_setting(key, default, db=None):
    db = db or get_db()
    try:
        row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if row and row["value"] not in (None, ""):
            return float(row["value"])
    except Exception:
        pass
    return default


def _template_outsource_price(db=None):
    """默认场地搭建回收单价（与财务页 default_outsource 一致），无地址时取。"""
    return _get_setting("default_outsource", 100, db)


def get_delivery_cost_avg(address=None, db=None):
    """已填配送成本（order_costs.kind='fuel'）的均价；不同地址不同价。
    优先级：指定地址历史均值 → 全局已填均值 → 设置项 default_fuel_cost（默认20）兜底。"""
    db = db or get_db()
    cur = db.cursor()
    rows = cur.execute("""SELECT oc.amount, o.address FROM order_costs oc
                          JOIN orders o ON o.id=oc.order_id WHERE oc.kind='fuel'""").fetchall()
    if not rows:
        return float(_get_setting("default_fuel_cost", 20, db))
    by_addr = {}
    for r in rows:
        a = (r["address"] or "").strip()
        by_addr.setdefault(a, []).append(float(r["amount"]))
    if address:
        addr = (address or "").strip()
        if addr and addr in by_addr:
            return round(sum(by_addr[addr]) / len(by_addr[addr]), 2)
        try:
            from addresses import canonical_address
            can = canonical_address(addr)
            if can and can in by_addr:
                return round(sum(by_addr[can]) / len(by_addr[can]), 2)
        except Exception:
            pass
    allv = [v for vs in by_addr.values() for v in vs]
    return round(sum(allv) / len(allv), 2)


def _delivery_source(address, db=None):
    """说明配送成本取值来源（用于前端展示）。"""
    db = db or get_db()
    cur = db.cursor()
    rows = cur.execute("""SELECT oc.amount, o.address FROM order_costs oc
                          JOIN orders o ON o.id=oc.order_id WHERE oc.kind='fuel'""").fetchall()
    if not rows:
        return "未填（兜底¥20）"
    by_addr = {}
    for r in rows:
        a = (r["address"] or "").strip()
        by_addr.setdefault(a, []).append(float(r["amount"]))
    if address:
        addr = (address or "").strip()
        if addr and addr in by_addr:
            return "该地址历史均价"
        try:
            from addresses import canonical_address
            can = canonical_address(addr)
            if can and can in by_addr:
                return "该地址历史均价"
        except Exception:
            pass
    return "全局已填均价"


def standard_template_from_10():
    """以 9-10人餐 为基准的人均克重模板（取该套餐 max_people 归一）。"""
    db = get_db(); cur = db.cursor()
    pkg = cur.execute("SELECT id, max_people FROM packages WHERE name LIKE '%9-10%' OR max_people=10 ORDER BY max_people DESC LIMIT 1").fetchone()
    if not pkg:
        pkg = cur.execute("SELECT id, max_people FROM packages ORDER BY max_people DESC LIMIT 1").fetchone()
    pid, people = pkg["id"], max(1, pkg["max_people"])
    per = {}
    for c in ("beef", "pork", "chicken", "vegetable", "side", "sauce", "drink"):
        rows = cur.execute("""SELECT i.name, i.unit, pi.per_package, i.category FROM package_ingredients pi
                               JOIN ingredients i ON pi.ingredient_id=i.id WHERE pi.package_id=?""", (pid,)).fetchall()
        g = sum(r["per_package"] for r in rows if _subcat(r["name"], r["category"]) == c and r["unit"] in ("g", "ml"))
        if g > 0:
            per[c] = round(g / people)
    # 馒头（奶香小馒头）按个/人计（16个/10人 ≈ 1.6个/人），归素菜维度，不在 g 池里
    mt = cur.execute("SELECT name, unit, per_package FROM package_ingredients pi JOIN ingredients i ON pi.ingredient_id=i.id WHERE pi.package_id=? AND i.name LIKE '%馒头%' LIMIT 1", (pid,)).fetchone()
    mantou_pp = round(mt["per_package"] / people, 1) if mt else 1.6
    return {"per_person_g": per, "target_margin": 0.50, "scale_percent": 100,
            "min_per_person_g": {}, "per_person_unit": {"奶香小馒头": mantou_pp}}


def tool_rent_breakdown(people, db=None, include_depreciation=False, exclude_tools=None):
    """装备租赁/折旧成本（默认租、按库存缺口租；折旧=租金×10% 默认不计，可一键计入）。
    租金单价：天幕30/顶、蛋卷桌20/张、椅子10/把、卡式炉+烤盘一套15。
    exclude_tools: 客户自带/排除的装备名集合——被排除的不计租赁、不进需求（need=0）。
    返回 {rental, depreciation(已算但未计入), detail:[{name,need,stock,shortage,rent_unit,rent,depreciation,excluded}]}。
    """
    import math
    db = db or get_db()
    cur = db.cursor()
    tmap = {r["name"]: dict(r) for r in cur.execute("SELECT id,name,stock,threshold,cost FROM tools")}
    RENT = {"天幕": 30, "蛋卷桌": 20, "椅子": 10}
    ex = set(exclude_tools or [])
    need = {n: (0 if n in ex else tool_qty_by_people(n, people)) for n in ("天幕", "蛋卷桌", "椅子", "卡式炉", "烤盘")}
    detail, rental, depre = [], 0.0, 0.0
    for n, ru in RENT.items():
        q = need[n]; stock = tmap.get(n, {}).get("stock", 0)
        shortage = max(0, q - stock); owned = min(q, stock)
        rental += shortage * ru
        dep = round(owned * ru * 0.1, 2)
        depre += dep
        detail.append({"name": n, "need": q, "stock": stock, "shortage": shortage,
                       "rent_unit": ru, "rent": round(shortage * ru, 2), "depreciation": dep,
                       "excluded": n in ex})
    # 卡式炉+烤盘 按套计（一套15）
    set_need = min(need["卡式炉"], need["烤盘"])
    set_stock = min(tmap.get("卡式炉", {}).get("stock", 0), tmap.get("烤盘", {}).get("stock", 0))
    set_short = max(0, set_need - set_stock); set_owned = min(set_need, set_stock)
    rental += set_short * 15
    set_dep = round(set_owned * 15 * 0.1, 2); depre += set_dep
    detail.append({"name": "卡式炉+烤盘(套)", "need": set_need, "stock": set_stock,
                   "shortage": set_short, "rent_unit": 15, "rent": round(set_short * 15, 2),
                   "depreciation": set_dep, "excluded": ("卡式炉" in ex or "烤盘" in ex)})
    return {"rental": round(rental, 2), "depreciation": round(depre, 2), "detail": detail}


def catering_cost_units(people):
    """餐配『单』定义（用户 2026-10-27 确认，2026-10-29 补理由）：三桌为正常搭建一单——**此为特殊单子/报价估算口径，非底层逻辑**（底层逻辑以套餐为主，见 `profit.py` 的 40+25）。
    理由：最大套餐是 10 人餐 ≈ 3 张桌（每桌4人），超过 10 人餐即算另一单，故 1 单 ≈ 1 个 10 人餐。
    桌数 = ceil(人/4)；单 = ceil(桌/3)。例：320人=80桌÷3=27单。
    切配人工 / 搭建回收 按此『单』做估算兜底（首单40 + 每多一单25，与订单底层40+25同源同公式，仅『单』计量不同）。"""
    import math
    tables = math.ceil(people / 4.0)
    units = max(1, math.ceil(tables / 3.0))
    return tables, units


def catering_cutting_labor(people, override=None):
    """后厨切配人工（与财务口径同源公式，但单按三桌一单做报价估算兜底；底层逻辑以套餐为主）：首单 ¥40，每多一单 +¥25。
    override 为 None 或 0（前端空值）时按三桌一单自动估算，成本永不为空；>0 用填的值。"""
    import math
    if override is not None and override != 0:
        try:
            return round(float(override), 2)
        except (TypeError, ValueError):
            pass
    _, units = catering_cost_units(people)
    return round(40 + 25 * (units - 1), 2)


def _recompute_ing(it):
    """同步重算某食材的份数/份量/小计（克重变动后必须调，否则出现『64份却50g』）。"""
    if it["unit"] == "g":
        it["portion_count"] = max(1, round(it["per_package"] / 200))
    else:
        it["portion_count"] = max(1, round(it["per_package"]))
    it["portion_size"] = round(it["per_package"] / max(1, it["portion_count"]), 1)
    it["sub_total"] = round(it["per_package"] * it["cost"], 2)


def _fit_to_budget(ings, ceiling):
    """低价优先份量策略（老板视角）：人均出价极低时，优先保证每份克重够吃，其次才是菜品种类。
    超预算→把最贵的肉(牛/猪/鸡)克重换成便宜的素菜/小菜(1:1保体积)，既降成本又保饱腹；
    贵肉换光仍超→才压缩总份量（最后手段）。返回 warnings 列表。"""
    import math
    warnings = []
    def food():
        return round(sum(x["sub_total"] for x in ings), 2)
    for _ in range(300):
        if food() <= ceiling:
            break
        meats = [x for x in ings if x["category"] in ("beef", "pork", "chicken")
                 and x["unit"] == "g" and x["per_package"] > 0 and not x["cost_only"]]
        if not meats:
            warnings.append("⚠️ 贵肉已换光仍超成本上限，已压缩总份量（客户可能不够吃，建议提餐标）")
            for x in ings:
                if x["unit"] == "g":
                    x["per_package"] = round(x["per_package"] * 0.9 / 10) * 10
                    _recompute_ing(x)
            if food() <= ceiling:
                break
            continue
        meats.sort(key=lambda x: -x["cost"])
        veg = [x for x in ings if x["category"] in ("vegetable", "side")
               and x["unit"] == "g" and x["cost"] > 0]
        if not veg:
            break
        veg.sort(key=lambda x: x["cost"])
        meat, v = meats[0], veg[0]
        over = food() - ceiling
        save_per_g = max(0.1, meat["cost"] - v["cost"])
        move = min(meat["per_package"], max(50, math.ceil(over / save_per_g / 50) * 50))
        if move <= 0:
            break
        meat["per_package"] -= move
        v["per_package"] += move
        _recompute_ing(meat)
        _recompute_ing(v)
    return warnings


def _fill_to_min_food(ings, min_food):
    """高餐标时食材占比过低→用便宜素菜/小菜补到 min_food，保证客户够吃（不被贵肉撑爆成本）。"""
    import math
    def food():
        return round(sum(x["sub_total"] for x in ings), 2)
    guard = 0
    while food() < min_food and guard < 300:
        guard += 1
        veg = [x for x in ings if x["category"] in ("vegetable", "side")
               and x["unit"] == "g" and x["cost"] > 0]
        if not veg:
            break
        veg.sort(key=lambda x: x["cost"])
        v = veg[0]
        add = min(500, max(50, math.ceil((min_food - food()) / v["cost"] / 50) * 50))
        v["per_package"] += add
        _recompute_ing(v)


def build_template_menu(people, total_budget, per_person=None, kitchen_labor=0, delivery_labor=0,
                        template=None, is_setup=False, address=None, scale_percent=100,
                        cutting_labor=None, include_depreciation=False, exclude_tools=None):
    """基于『标准人均克重模板』生成菜单（与 catering_suggest 互补，不绑任何套餐）：
    - 模板每类人均克重以 10人餐 为基准骨架；scale_percent(1%-200%) 控制新菜单为基准的几成
    - 每类从该类食材池按成本升序选最便宜的 2-3 道凑满克重（主菜占60%、其余点缀，不堆一种最便宜的）
    - 利润按与财务页『统一口径』计算：
        总成本 = 食材 + (搭建回收[仅搭建] OR 配送成本[仅不搭建]) + 切配人工(默认40，多单+25/单)
        毛利 = 餐标 - 总成本；利润率 = 毛利/餐标
        配送成本未填时按『已填配送成本均价』取（不同地址不同价，无匹配用全局均价，再无则¥20兜底）
    - 以 target_margin 为达标线；不达标诚实列出『换更便宜的菜可省多少』
    """
    import math
    if per_person is not None:
        total_budget = per_person * people
    if people <= 0 or total_budget <= 0:
        return {"ok": False, "msg": "人数和餐标必须大于0"}
    if not template:
        return {"ok": False, "msg": "未配置标准人均克重模板"}

    base = template.get("per_person_g", {}) or {}
    scale = max(1, min(200, float(scale_percent or 100))) / 100.0
    per = {c: max(0, float(base.get(c, 0) or 0) * scale) for c in
           ("beef", "pork", "chicken", "vegetable", "side", "sauce", "drink")}
    target_margin = float(template.get("target_margin", 0.50) or 0.50)
    cost_ceiling = round(total_budget * (1 - target_margin), 2)   # 总成本上限 = 餐标×(1-目标利润率)
    cats = [c for c in per if per[c] > 0]

    db = get_db()
    cur = db.cursor()
    # 食材池：按 g 计价、有成本、排除包装/餐具/工具
    cur.execute("""SELECT id,name,unit,cost,category FROM ingredients
                   WHERE unit='g' AND cost>0 AND category NOT IN ('packaging','utensil','tool')""")
    pool = [dict(r) for r in cur.fetchall()]
    by_cat = {}
    for it in pool:
        by_cat.setdefault(_subcat(it["name"], it["category"]), []).append(it)
    for c in by_cat:
        by_cat[c].sort(key=lambda x: x["cost"])   # 成本低→高

    ingredients = []
    for cat in cats:
        total_g = per[cat] * people
        if total_g <= 0:
            continue
        cands = by_cat.get(cat, [])
        if not cands:
            continue
        pick = cands[:min(3, len(cands))]          # 取该类最便宜的 2-3 道
        n = len(pick)
        if n == 1:
            assign = [total_g]
        else:
            # 最便宜的菜占 60%（主菜压成本），其余平分 40%（点缀/丰富度，避免只堆一种）
            first = min(total_g, round(total_g * 0.6 / 10) * 10)
            rest = total_g - first
            assign = [first] + [rest // (n - 1)] * (n - 1)
            assign[1] += rest - assign[1] * (n - 1)
        is_gift = (cat == "drink")                 # 赠品/饮料不计成本
        for i, it in enumerate(pick):
            g = assign[i]
            if g <= 0:
                continue
            unit_cost = 0 if is_gift else it["cost"]
            ingredients.append({
                "ing_id": it["id"], "name": it["name"], "unit": "g",
                "cost": it["cost"], "category": cat, "cost_only": 1 if is_gift else 0,
                "per_package": g,
                "portion_count": max(1, round(g / 200)),
                "portion_size": round(g / max(1, round(g / 200)), 1),
                "sub_total": round(g * unit_cost, 2),
            })

    # 馒头（奶香小馒头）按个/人计，归素菜维度（用户指定 馒头归素菜，不单列主食分类）
    pp_unit = template.get("per_person_unit", {}) or {}
    mt_key = next((k for k in pp_unit if "馒头" in k), None)
    if mt_key:
        mrow = cur.execute("SELECT id,name,unit,cost FROM ingredients WHERE name LIKE ? LIMIT 1",
                           ("%" + mt_key + "%",)).fetchone()
        if mrow:
            mqty = max(1, round(pp_unit[mt_key] * people))
            mcost = mrow["cost"] or 0
            ingredients.append({
                "ing_id": mrow["id"], "name": mrow["name"], "unit": "个",
                "cost": mcost, "category": "vegetable", "cost_only": 0,
                "per_package": mqty,
                "portion_count": mqty, "portion_size": 1,
                "sub_total": round(mqty * mcost, 2),
            })

    # —— 非食材成本（与财务统一口径）：搭建回收/配送 + 切配人工(三桌一单) + 装备租赁/折旧 ——
    tables, units = catering_cost_units(people)
    out_price = _template_outsource_price(db)
    if is_setup:
        extra_name = "搭建回收"
        extra_cost = round(units * out_price, 2)
        extra_detail = "%d单 × ¥%g（默认场地搭建价）" % (units, out_price)
    else:
        extra_name = "配送成本"
        extra_cost = round(get_delivery_cost_avg(address, db), 2)
        extra_detail = _delivery_source(address, db)
    # 切配人工：三桌一单（首单40，每多一单+25）；手动填了用填的，否则自动估，成本永不为空
    cutting = catering_cutting_labor(people, override=cutting_labor)
    # 装备租赁：默认只算库存缺口（按租金租）；折旧=租金×10% 默认不计；排除项不计
    rent = tool_rent_breakdown(people, db, include_depreciation=include_depreciation, exclude_tools=exclude_tools)
    rental_cost = rent["rental"]
    depreciation = rent["depreciation"] if include_depreciation else 0.0

    # 食材成本上限（留给食材的空间）= 总成本上限 − 非食材成本
    non_food = round(extra_cost + cutting + rental_cost + depreciation, 2)
    food_ceiling = max(0, round(cost_ceiling - non_food, 2))

    # 低价优先份量：超预算把贵肉换便宜素菜保饱腹；高餐标补便宜素菜防不够吃
    food_cost = round(sum(x["sub_total"] for x in ingredients), 2)
    suggestions = _fit_to_budget(ingredients, food_ceiling)
    _fill_to_min_food(ingredients, round(total_budget * 0.30))
    food_cost = round(sum(x["sub_total"] for x in ingredients), 2)

    total_cost = round(food_cost + extra_cost + cutting + rental_cost + depreciation, 2)
    margin = round(total_budget - total_cost, 2)
    margin_pct = round(margin / total_budget * 100, 1) if total_budget else 0
    is_ok = total_cost <= cost_ceiling

    # 工具按人数配（与现有配餐器同一口径）；客户排除的装备不计需求
    cur.execute("SELECT id,name,stock,threshold,cost FROM tools")
    all_tools = [dict(r) for r in cur.fetchall()]
    ex = set(exclude_tools or [])
    tool_list = []
    for t in all_tools:
        excluded = t["name"] in ex
        qty = 0 if excluded else tool_qty_by_people(t["name"], people)
        tool_list.append({"id": t["id"], "name": t["name"], "per_package": qty,
                          "stock": t["stock"], "shortage": max(0, qty - t["stock"]), "excluded": excluded})

    meat_weight = sum(x["per_package"] for x in ingredients if x["category"] in ("beef", "pork", "chicken"))
    return {
        "ok": True,
        "data": {
            "base_package": "标准人均克重模板（10人餐基准）",
            "base_people": people,
            "ratio": round(scale, 2),
            "scale_percent": int(round(scale * 100)),
            "is_setup": bool(is_setup),
            "ingredients": ingredients,
            "tools": tool_list,
            "summary": {
                "people": people, "budget": total_budget, "per_person": round(total_budget / people, 2),
                "food_cost": food_cost,
                "extra_name": extra_name, "extra_cost": extra_cost, "extra_detail": extra_detail,
                "cutting_labor": cutting,
                "kitchen_labor": float(kitchen_labor or 0),
                "delivery_labor": float(delivery_labor or 0),
                "rental_cost": rental_cost,
                "depreciation": depreciation,
                "include_depreciation": bool(include_depreciation),
                "rent_detail": rent["detail"],
                "labor_cost": round(extra_cost + cutting + rental_cost + depreciation, 2),
                "total_cost": total_cost,
                "margin": margin, "margin_pct": margin_pct,
                "meat_weight_per_person": round(meat_weight / people),
                "cost_ceiling": cost_ceiling,
                "is_healthy": is_ok,
                "target_margin": target_margin,
            },
            "warnings": suggestions,
            "suggestions": suggestions,
        },
    }


def catering_suggest(people, total_budget, per_person=None, kitchen_labor=None,
                     delivery_labor=0, is_setup=False, address=None,
                     include_depreciation=False, exclude_tools=None,
                     scale_percent=100):
    """餐标配餐器（绑套餐模式）：按最接近套餐缩放，并补齐与模板模式一致的全成本口径。
    成本永不为空：食材 + 搭建回收[仅搭建]/配送成本[仅不搭建] + 切配人工(三桌一单,自动估) + 装备租赁 + 折旧。
    低价策略：人均出价极低时，优先保证每份克重(够吃)，其次才是菜品种类——超预算先砍最贵的肉(牛/猪)，
    把克重让给便宜的素菜/小菜填饱，而非把每份饿成几十克。
    """
    import math
    if per_person is not None:
        total_budget = per_person * people
    if people <= 0 or total_budget <= 0:
        return {"ok": False, "msg": "人数和餐标必须大于0"}

    db = get_db()
    cur = db.cursor()

    # 1. 取所有套餐含食材+成本
    cur.execute("""
        SELECT p.id, p.name, p.min_people, p.max_people, p.base_price,
               pi.per_package, pi.portion_count, pi.cost_only,
               i.id as ing_id, i.name as ing_name, i.unit, i.cost, i.category
        FROM packages p
        LEFT JOIN package_ingredients pi ON pi.package_id = p.id
        LEFT JOIN ingredients i ON i.id = pi.ingredient_id
        ORDER BY p.min_people
    """)
    rows = cur.fetchall()

    # 按套餐分组
    packages = {}
    for r in rows:
        pid = r["id"]
        if pid not in packages:
            packages[pid] = {
                "id": pid, "name": r["name"],
                "min_people": r["min_people"], "max_people": r["max_people"],
                "base_price": r["base_price"],
                "ingredients": []
            }
        if r["ing_id"]:
            packages[pid]["ingredients"].append({
                "ing_id": r["ing_id"], "name": r["ing_name"],
                "per_package": r["per_package"], "portion_count": r["portion_count"],
                "cost_only": r["cost_only"], "unit": r["unit"],
                "cost": r["cost"], "category": r["category"]
            })

    if not packages:
        return {"ok": False, "msg": "无套餐数据"}

    # 2. 找基准套餐：人均餐标最接近的
    target_per = total_budget / people
    # 排除含配送费的干扰，用 base_price / max_people 做比较
    best_pkg = None
    best_diff = float('inf')
    max_pkg = None       # 人均最贵的套餐（高档方案 fallback）
    max_ref_per = 0
    for pid, pkg in packages.items():
        if not pkg["ingredients"]:
            continue
        ref_per = pkg["base_price"] / pkg["max_people"]
        diff = abs(ref_per - target_per)
        if diff < best_diff:
            best_diff = diff
            best_pkg = pkg
        if ref_per > max_ref_per:
            max_ref_per = ref_per
            max_pkg = pkg

    # 如果所有套餐人均都远低于目标（比如人均差 > 100%），选人均最贵的那个
    if max_pkg and target_per > max_ref_per * 2:
        best_pkg = max_pkg

    if not best_pkg:
        return {"ok": False, "msg": "无有效套餐可参考"}

    # 3. 按人数比例缩放（可叠加 scale_percent 调人均克重比例）
    base_people = best_pkg["max_people"]
    ratio = people / base_people
    scale = max(0.5, min(2.0, float(scale_percent or 100) / 100.0))

    # 聚合同名食材（可能多次出现，如生菜有 cost_only=0 和 =1）
    ing_map = {}
    for ing in best_pkg["ingredients"]:
        key = (ing["ing_id"], ing["cost_only"] or 0)
        if key not in ing_map:
            ing_map[key] = {
                "ing_id": ing["ing_id"], "name": ing["name"],
                "unit": ing["unit"], "cost": ing["cost"] or 0,
                "category": ing["category"], "cost_only": ing["cost_only"] or 0,
                "per_package": 0, "portion_count": 0
            }
        ing_map[key]["per_package"] += ing["per_package"] * ratio * scale
        ing_map[key]["portion_count"] += ing["portion_count"] * ratio * scale

    # 4. 数值取整 + 份量重算（克重变动后必须同步重算份数，否则出现『64份却50g』）
    for key, it in ing_map.items():
        if it["unit"] == "g":
            it["per_package"] = round(it["per_package"] / 10) * 10
        elif it["unit"] in ("份", "个", "瓶", "双", "张", "包"):
            it["per_package"] = math.ceil(it["per_package"])
        else:
            it["per_package"] = round(it["per_package"], 1)
        _recompute_ing(it)

    # 5. 全成本口径（与模板模式/财务页一致）：成本永不为空
    target_margin = 0.40
    cost_ceiling = round(total_budget * (1 - target_margin), 2)
    tables, units = catering_cost_units(people)
    cutting = catering_cutting_labor(people, override=kitchen_labor)   # 三桌一单，自动估，成本非空
    delivery_cost = round(float(delivery_labor or 0), 2)
    if is_setup:
        extra_name = "搭建回收"
        out_price = _template_outsource_price(db)
        extra_cost = round(units * out_price, 2)
        extra_detail = "%d单 × ¥%g（默认场地搭建价）" % (units, out_price)
    else:
        extra_name = "配送成本"
        extra_cost = round(get_delivery_cost_avg(address, db), 2)
        extra_detail = _delivery_source(address, db)
    rent = tool_rent_breakdown(people, db, include_depreciation=include_depreciation, exclude_tools=exclude_tools)
    rental_cost = rent["rental"]
    depreciation = rent["depreciation"] if include_depreciation else 0.0

    # 食材预算空间 = 总成本上限 − 非食材成本
    non_food = round(extra_cost + cutting + rental_cost + depreciation + delivery_cost, 2)
    food_ceiling = max(0, round(cost_ceiling - non_food, 2))

    # 低价优先份量：超预算把贵肉换便宜素菜保饱腹；高餐标补便宜素菜防不够吃
    ings = list(ing_map.values())
    warnings = _fit_to_budget(ings, food_ceiling)
    _fill_to_min_food(ings, round(total_budget * 0.30))
    food_cost = round(sum(it["sub_total"] for it in ings), 2)

    total_cost = round(food_cost + extra_cost + cutting + rental_cost + depreciation + delivery_cost, 2)
    margin = round(total_budget - total_cost, 2)
    margin_pct = round(margin / total_budget * 100, 1) if total_budget else 0
    is_ok = total_cost <= cost_ceiling

    # 6. 工具按人数配（客户排除的装备不计需求）
    cur.execute("SELECT id, name, stock, threshold, cost FROM tools")
    all_tools = [dict(r) for r in cur.fetchall()]
    ex = set(exclude_tools or [])
    tool_list = []
    for t in all_tools:
        excluded = t["name"] in ex
        qty = 0 if excluded else tool_qty_by_people(t["name"], people)
        tool_list.append({
            "id": t["id"], "name": t["name"], "per_package": qty,
            "stock": t["stock"], "shortage": max(0, qty - t["stock"]), "excluded": excluded
        })

    # 7. 摘要
    meat_weight = sum(it["per_package"] for it in ings
                      if it["category"] in ("meat", "beef", "pork", "chicken")
                      and it["unit"] == "g" and not it["cost_only"])
    return {
        "ok": True,
        "data": {
            "base_package": best_pkg["name"],
            "base_people": base_people,
            "ratio": round(ratio, 2),
            "scale_percent": int(round(scale * 100)),
            "ingredients": ings,
            "tools": tool_list,
            "summary": {
                "people": people,
                "budget": total_budget,
                "per_person": round(total_budget / people, 2),
                "food_cost": food_cost,
                "extra_name": extra_name, "extra_cost": extra_cost, "extra_detail": extra_detail,
                "kitchen_labor": float(kitchen_labor or 0),
                "cutting_labor": cutting,
                "delivery_labor": delivery_cost,
                "rental_cost": rental_cost,
                "depreciation": depreciation,
                "include_depreciation": bool(include_depreciation),
                "rent_detail": rent["detail"],
                "total_cost": total_cost,
                "margin": margin,
                "margin_pct": margin_pct,
                "meat_weight_per_person": round(meat_weight / people),
                "cost_ceiling": cost_ceiling,
                "is_healthy": is_ok,
                "target_margin": target_margin,
            },
            "warnings": warnings,
        }
    }
