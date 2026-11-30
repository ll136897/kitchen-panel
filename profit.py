"""成本与利润计算模块 —— "这一单到底赚多少、亏不亏本"

户外烤肉的真实成本结构（用户 2026-09-28 确认）：
  收入 = orders.amount（实收货款；押金不算收入）
  成本 = 食材成本（套餐用量×食材单价，自动；含一次性餐具/打包盒）
       + 搭建/回收外包费（"单数" × 场地单价）
       + 配送费
       + 人工（小时工 + 自己人折算）
       + 额外耗材（炭、气罐等；一次性餐具已含在食材里，避免重复计）
       + 其他临时项
  现金利润 = 收入 − 成本合计          → 毛利率 = 现金利润 / 收入
  净利     = 现金利润 − 固定开销摊销   → 摊销 = 月固定开销 ÷ 月单数

搭建/回收外包费的"单数"规则（用户原话）：
  按每 10 人餐算一单，不足 10 人餐也算一单；13 人餐 = 10 人 + 3 人 = 2 单。
  等价算法：单数 = max(套餐总份数, ⌈就餐人数/10⌉)，最低 1 单。
  场地不同单价不同：青龙湖/北湖/玉石公园/江家艺苑 100，锦城湖 130，双流中心公园 150。
"""
import json
import math
import re as _re
from parser import own_raw_block      # 批量录入时从整段原文里切出「本单那一段」

KINDS = ("food", "outsource", "fuel", "labor", "consume", "other")

KIND_LABEL = {
    "food": "食材成本",
    "outsource": "搭建/回收外包费",
    "fuel": "配送费",
    "labor": "打包切配人工",
    "consume": "额外耗材",
    "depreciation": "装备折旧",
    "other": "其他开销",
}
KIND_HINT = {
    "food": "套餐用量 × 食材单价，自动算（已含一次性餐具、打包盒）",
    "outsource": "按人数折算单数 × 场地单价（每 10 人 1 单，不足 10 人也算 1 单）",
    "fuel": "配送/跑腿的费用",
    "labor": "打包切配出餐人工：首单 + 每多一个 10 人单（单越大越省，参数见设置）",
    "consume": "炭、气罐这类；一次性餐具已含在食材里，这里别重复算",
    "depreciation": "装备采购价 ÷ 预计寿命（使用场次）摊销到本单；平时不算，开「含折旧·科学成本」才计入",
    "other": "临时多出来的开销",
}


# ---------- 套餐情况（录入时口径，不拆分） ----------
# 录入时用户写的是「20人餐」「18人餐」这类整单描述；系统为算成本拆成多个档位套餐
# （如 20人餐 → 两个 9-10人餐）。毛利率表里要展示的是「录入时的套餐名」，不是拆分后的。
def _extract_package_label(raw_text, packages=None):
    """从订单原始文字的「预约项目」取录入时的套餐名（如 '20人餐'），不做拆分。
    取不到时回退到 order_packages 按名称合并（如 '9-10人餐×2'）。"""
    rt = (raw_text or "").strip()
    label = ""
    if rt:
        m = _re.search(
            r"预约项目[:：]?\s*(.*?)(?=预约地址|地址|客户姓名|客户|收餐时间|用餐时间|联系人|联系电话|金额|押金|备注|预约时间|\Z)",
            rt, _re.S)
        seg = (m.group(1) if m else rt).strip()
        # 去掉每行的（搭建）/（不搭建）/（半包）等后缀，只留套餐名
        seg = _re.sub(r"[（(][^）)]*搭建[^）)]*[）)]", " ", seg)
        seg = _re.sub(r"[（(]不搭建[）)]", " ", seg)
        seg = _re.sub(r"[（(]半包[）)]", " ", seg)
        seg = _re.sub(r"\s+", " ", seg).strip(" ·、/｜|")
        label = seg
    if not label and packages:
        agg = {}
        for pk in packages:
            nm = (pk.get("name") or "套餐").strip()
            agg[nm] = agg.get(nm, 0) + int(pk.get("quantity") or 1)
        label = "、".join(("%s×%d" % (nm, q)) if q > 1 else nm
                          for nm, q in agg.items())
    # 套餐名统一：区间档位一律取「人数上限」——2-3人餐→3人餐、3-4人餐→4人餐、
    # 5-6人餐→6人餐、7-8人餐→8人餐、9-10人餐→10人餐。
    # 理由：档位是按最多能坐多少人定的（也是计价依据），下限只是起步人数，
    # 所以"3人餐"就是 2-3 人这一档，两种写法指同一个东西，不该同时出现。
    label = _re.sub(r"(\d+)\s*[-~—]\s*(\d+)\s*人餐", r"\2人餐", label)
    return label

DEFAULT_CONFIG = {
    # 场地单价表：outsource=搭建回收每单单价，fuel=配送费默认值
    "places": [
        {"name": "青龙湖", "outsource": 100, "fuel": 0},
        {"name": "北湖", "outsource": 100, "fuel": 0},
        {"name": "玉石公园", "outsource": 100, "fuel": 0},
        {"name": "江家艺苑", "outsource": 100, "fuel": 0},
        {"name": "锦城湖", "outsource": 130, "fuel": 0},
        {"name": "双流中心公园", "outsource": 150, "fuel": 0},
    ],
    "default_outsource": 100,      # 地址没匹配到场地时用它
    "people_per_unit": 10,         # 多少人一单
    "defaults": {"fuel": 0, "consume": 0},   # 每单默认金额
    # ⭐ 2026-11-29 用户定稿：切配人工=门店请兼职生产产品的必要开支。
    #    11.18-11.29 实测单均 ¥44 → 后续默认就按 ¥44/单，直到用户手动改或在这里调整。
    #    算法改为每单固定 labor_flat=44（labor_first/per_unit 留作旧模式兼容，不再用于默认）。
    "labor_flat": 44,              # 每单切配人工固定额（元）——默认真相源
    # ⭐ 2026-11-29 用户定稿：切配人工=门店请兼职生产产品的必要开支。
    #    11.18-11.29 实测单均 ¥44 → 后续默认就按 ¥44/单，直到用户手动改或在这里调整。
    #    算法改为每单固定 labor_flat=44（labor_first/per_unit 留作旧模式兼容，不再用于默认）。
    "labor_flat": 44,              # 每单切配人工固定额（元）——默认真相源
    "labor_first": 40,             # 打包切配出餐人工：首单金额（元）
    "labor_per_unit": 25,          # 每多一个"单"（10人）增加的人工——单越大越省
    "fixed_monthly": 0,            # 每月固定开销（装备折旧、工具添置等）
    "fixed_orders_per_month": 0,   # 预计每月单数（用于摊销；0=按当期实际单数）
    "margin_alert": 40,            # 毛利率低于它标红
    "include_depreciation": False, # 是否把「装备折旧」计入成本（默认不算；科学成本模式才开）
    # ⭐ 2026-11-29 用户定稿：团队2=户外租赁门店自带装备并负责搭建（不配送）：
    #    这笔按套餐人数档的固定价是【搭建费】（我们付门店），不是配送费。
    #    key=人数档，value=元；3人130/4人140/6人150/8人180/10人200（向上取档，2026-11-30 用户最新定稿）。
    #    团队2不占我们装备库存；配送费=0（不配送）。旧键 team2_delivery_fees 兼容读取。
    "team2_setup_fees": {"3": 130, "4": 140, "6": 150, "8": 180, "10": 200},
    # ⭐ 2026-11-30 用户定稿：团队2外加装备收费（只对团队2，团队1不收）：
    #    椅子额外前2把免费、第3把起¥10/把；桌子¥20/张；天幕¥30/顶；卡式炉套¥30/套（炉+盘+罐1个）。
    "team2_extra_gear": {"chair": 10, "table": 20, "tent": 30, "stove_set": 30, "chair_free": 2},
    # ⭐ 2026-11-30 用户给最新菜单（图片5档）：价格已与 packages 表一致(348/458/578/668/758，
    #    base_price 各少100=半包价)，不再重复存价格；只登记【户外场景搭建】整组装备口径——
    #    这组装备 = 全包(搭建)专属；半包(不搭建)=整组都不配，客户要就单独备注(extra_tools)。
    #    注意：菜单里气罐写×1.5/×3是客户配量描述；库存口径按整数罐(≤6人2罐、8/10人4罐)——两套口径不混。
    "menu_setup_gear": {
        "2-3": {"天幕": 1, "蛋卷桌": 1, "椅子": 3, "卡式炉": 1, "烤盘": 1, "燃气罐": 2, "夹子": 1, "剪刀": 1},
        "3-4": {"天幕": 1, "蛋卷桌": 1, "椅子": 4, "卡式炉": 1, "烤盘": 1, "燃气罐": 2, "夹子": 1, "剪刀": 1},
        "5-6": {"天幕": 1, "蛋卷桌": 2, "椅子": 6, "卡式炉": 1, "烤盘": 1, "燃气罐": 2, "夹子": 1, "剪刀": 1},
        "7-8": {"天幕": 1, "蛋卷桌": 2, "椅子": 8, "卡式炉": 2, "烤盘": 2, "燃气罐": 4, "夹子": 2, "剪刀": 1},
        "9-10": {"天幕": 1, "蛋卷桌": 3, "椅子": 10, "卡式炉": 2, "烤盘": 2, "燃气罐": 4, "夹子": 2, "剪刀": 1},
        "tools_utensil": ["三格蘸碟", "塑料勺", "筷子", "纸杯", "纸巾"],
    },
    # ⭐ 2026-11-30 用户给最新菜单（图片5档）：价格已与 packages 表一致(348/458/578/668/758，
    #    base_price 各少100=半包价)，不再重复存价格；只登记【户外场景搭建】整组装备口径——
    #    这组装备 = 全包(搭建)专属；半包(不搭建)=整组都不配，客户要就单独备注(extra_tools)。
    #    注意：菜单里气罐写×1.5/×3是客户配量描述；库存口径按整数罐(≤6人2罐、8/10人4罐)——两套口径不混。
    "menu_setup_gear": {
        "2-3": {"天幕": 1, "蛋卷桌": 1, "椅子": 3, "卡式炉": 1, "烤盘": 1, "燃气罐": 2, "夹子": 1, "剪刀": 1},
        "3-4": {"天幕": 1, "蛋卷桌": 1, "椅子": 4, "卡式炉": 1, "烤盘": 1, "燃气罐": 2, "夹子": 1, "剪刀": 1},
        "5-6": {"天幕": 1, "蛋卷桌": 2, "椅子": 6, "卡式炉": 1, "烤盘": 1, "燃气罐": 2, "夹子": 1, "剪刀": 1},
        "7-8": {"天幕": 1, "蛋卷桌": 2, "椅子": 8, "卡式炉": 2, "烤盘": 2, "燃气罐": 4, "夹子": 2, "剪刀": 1},
        "9-10": {"天幕": 1, "蛋卷桌": 3, "椅子": 10, "卡式炉": 2, "烤盘": 2, "燃气罐": 4, "夹子": 2, "剪刀": 1},
        "tools_utensil": ["三格蘸碟", "塑料勺", "筷子", "纸杯", "纸巾"],
    },
    # ⭐ 2026-11-29 用户定稿：半包(不搭建)=纯食材+配送，没有装备/搭建。
    #    半包单没手填配送费时按【配送距离档】自动给默认（来自15笔真实闪送/滴滴单归纳）：
    #    近场(青龙湖/江家艺苑等)15 / 市区23 / 远郊45 / 兜底23。
    #    匹配顺序：远郊词 > 近场词 > 兜底。手填 orders.delivery_fee 永远优先。
    "half_delivery_fees": {
        "near": 15, "city": 23, "far": 45, "default": 23,
        "near_kw": ["青龙湖", "江家艺苑", "龙湖光年"],
        "far_kw": ["御岭", "锦城湖", "郫县", "双流", "天府新区", "龙泉", "青羊", "金林"],
    },
}

CONFIG_KEY = "cost_config"


# ---------- 配置读写 ----------
def get_config(db):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    row = db.execute("SELECT value FROM settings WHERE key=?", (CONFIG_KEY,)).fetchone()
    if row and row["value"]:
        try:
            saved = json.loads(row["value"])
        except Exception:
            saved = {}
        for k, v in (saved or {}).items():
            if k == "defaults" and isinstance(v, dict):
                cfg["defaults"].update(v)
            elif k == "places" and isinstance(v, list) and v:
                cfg["places"] = v
            else:
                cfg[k] = v
    return cfg


def save_config(db, patch):
    cfg = get_config(db)
    for k, v in (patch or {}).items():
        if k == "defaults" and isinstance(v, dict):
            cfg["defaults"].update(v)
        else:
            cfg[k] = v
    db.execute("INSERT OR REPLACE INTO settings (key,value,note) VALUES (?,?,?)",
               (CONFIG_KEY, json.dumps(cfg, ensure_ascii=False), "成本与利润配置"))
    db.commit()
    return cfg


def match_place(address, cfg):
    """按地址文字匹配场地（'青龙湖二期' → 青龙湖）；匹配不到返回 None

    先走『地址归一』（addresses.canonical_address），保证和订单页筛选、
    备餐页用的是同一套规则：同一个地方的不同写法算一个地方。
    """
    from addresses import canonical_address
    addr = canonical_address((address or "").strip())
    if not addr:
        return None
    for p in cfg.get("places", []):
        nm = (p.get("name") or "").strip()
        if nm and (nm in addr or addr in nm):
            return p
    return None


def outsource_units(people, pkg_qty, per_unit=10):
    """切配/搭建『单』数（底层口径，见 LOGIC.md 切配人工条）：

    - 正常订单以**标准套餐数**计单（>10人 订单先拆为标准套餐再数个数）；
    - 这里与「每 per_unit 人一单」取大，仅作兜底：有套餐时一律以套餐数为准（13人=拆成 10+3 两单）。
    - 按人数订的特殊单、无套餐的估计口径见 calculator.catering_cost_units（每三桌一单）。
    """
    people = float(people or 0)
    pkg_qty = int(pkg_qty or 0)
    by_people = int(math.ceil(people / float(per_unit or 10))) if people > 0 else 0
    return max(1, by_people, pkg_qty)


def _day_cutting_labor(db, oid, cfg, units, bulk=None):
    """按天聚合的『打包切配人工』自动值（规则见 LOGIC.md 切配人工条）。

    口径：把当天所有「未手动改价」订单的 units 求和 = day_units；
    当天切配人工合计 = labor_first + labor_per_unit × (day_units − 1)；
    分摊到各单：每单 = units × labor_per_unit，再把「首份 40 而非 25」的溢价
    (labor_first − labor_per_unit) 加到当天最早（id 最小）的那一单上。
    - 手动改过 labor 的订单不参与天聚合（其手动值在 order_profit 中覆盖）。
    - 单 = 正常单按套餐份数（>10人先拆标准套餐）；特殊单手动或三桌一单（已体现在 units）。
    """
    # ⭐ 2026-11-29 用户定稿：默认每单固定 ¥44（11.18-11.29 实测单均），
    #    手改 order_costs 覆盖项优先（在 order_profit 里覆盖，不走这里）。
    #    想恢复旧"按天聚合"模式：在设置页把 labor_flat 设为 0 即可。
    _flat = float((cfg or {}).get("labor_flat", 44) or 0)
    if _flat > 0:
        return round(_flat, 2) if units > 0 else 0.0
    # ⭐ 2026-11-29 用户定稿：默认每单固定 ¥44（11.18-11.29 实测单均），
    #    手改 order_costs 覆盖项优先（在 order_profit 里覆盖，不走这里）。
    #    想恢复旧"按天聚合"模式：在设置页把 labor_flat 设为 0 即可。
    _flat = float((cfg or {}).get("labor_flat", 44) or 0)
    if _flat > 0:
        return round(_flat, 2) if units > 0 else 0.0
    l_first = float(cfg.get("labor_first", 40) or 0)
    l_per = float(cfg.get("labor_per_unit", 25) or 0)
    premium = l_first - l_per  # 首份溢价（默认 15）

    def _auto(u, is_first):
        return round(u * l_per + (premium if is_first else 0), 2)

    # 批量路径：用预计算的 day_labor（period_overview / period_real_profit 已建好）
    if bulk is not None and isinstance(bulk, dict) and "day_labor" in bulk:
        info = bulk["day_labor"].get((bulk.get("orders") or {}).get(oid, {}).get("booking_date"))
        if info is not None:
            return _auto(units, info.get("first_oid") == oid)
        return _auto(units, True) if units > 0 else 0.0  # 兜底：不在聚合日期内

    # 非批量路径（单笔订单查看）：直接查当天
    cur = db.cursor()
    row = cur.execute("SELECT booking_date FROM orders WHERE id=?", (oid,)).fetchone()
    if not row:
        return _auto(units, units > 0)
    date = row["booking_date"]
    day_rows = cur.execute(
        "SELECT o.id FROM orders o WHERE o.booking_date=? AND o.deleted_at IS NULL "
        "AND o.status!='cancelled' ORDER BY o.id ASC", (date,)).fetchall()
    day_units = 0
    first_oid = None
    for dr in day_rows:
        rid = dr["id"]
        pr = cur.execute(
            "SELECT COALESCE(SUM(op.quantity),0) q, COALESCE(SUM(op.people),0) p "
            "FROM order_packages op WHERE op.order_id=?", (rid,)).fetchone()
        is_manual = cur.execute(
            "SELECT 1 FROM order_costs WHERE order_id=? AND kind='labor' LIMIT 1", (rid,)).fetchone()
        if is_manual:
            continue
        ru = outsource_units(pr["p"], pr["q"], cfg.get("people_per_unit", 10))
        day_units += ru
        if first_oid is None:
            first_oid = rid
    if day_units <= 0:
        return _auto(units, units > 0)
    return _auto(units, first_oid == oid)


# 半包（不搭建）判定里的租赁关键词
_RENT_KW = ("桌椅", "卡式炉", "气罐", "烤盘", "租赁", "出租", "租用")


def _setup_from_text(text):
    """从订单原始文字(配合备注)提取搭建标记：含'不搭建'→0（不搭建），含'搭建'→1（搭建），都没有→None。
    用户每单都在「预约项目」里明确写了（搭建）/（不搭建），应优先于价格推导使用。"""
    t = text or ""
    if "不搭建" in t:
        return 0
    if "搭建" in t:
        return 1
    return None


def _order_setup(db, o, cfg, pkgs=None):
    """搭建判定（0/1）：手工 setup_flag 优先；否则按价格推导。
    规则与 app._guess_setup_and_fee 一致——半包(金额≈正价−搭建费)即不搭建。
    无正价信息时保守返回 0（不搭建），避免误收搭建费。
    pkgs：批量预取时传入本单套餐列表，避免再查库。"""
    sf = o.get("setup_flag")
    if sf is not None:
        return 1 if sf == 1 else 0
    # 优先读原始文字（用户每单都标注了 搭建/不搭建）；取不到就从库里补查
    rt = o.get("raw_text")
    nt = o.get("note")
    if rt is None and o.get("id") is not None:
        _rr = db.execute("SELECT raw_text, note FROM orders WHERE id=?", (o.get("id"),)).fetchone()
        if _rr:
            rt = _rr["raw_text"]; nt = _rr["note"]
    # 批量录入时 raw_text 里混着好几单（别人的"不搭建"会串进来），先切出本单那一段再判
    _own = own_raw_block(rt, o.get("contact_name"), o.get("contact_phone"),
                         o.get("amount"), o.get("address"))
    _t = _setup_from_text((_own or "") + " " + (nt or ""))
    if _t is not None:
        return _t
    address = (o.get("address") or "")
    amount = float(o.get("amount") or 0)
    note = (o.get("note") or "")
    if pkgs is not None:
        total = float(sum(((r.get("price") if r.get("price") is not None else r.get("pkg_price") or 0) * (r.get("quantity") or 0)) for r in pkgs) or 0)
        qty = int(sum(r.get("quantity") or 0 for r in pkgs) or 1) or 1
    else:
        row = db.execute(
            """SELECT COALESCE(SUM(COALESCE(op.price, p.price) * op.quantity), 0) AS pt,
                      COALESCE(SUM(op.quantity), 0) AS qty
               FROM order_packages op LEFT JOIN packages p ON p.id = op.package_id
               WHERE op.order_id = ?""", (o.get("id"),)).fetchone()
        total = float(row["pt"] or 0)
        qty = int(row["qty"] or 1) or 1
    if total <= 0:
        return 0
    place = match_place(address, cfg)
    unit = float((place or {}).get("outsource") if place else cfg.get("default_outsource", 100) or 0)
    half = total - unit * qty
    if amount >= total - 0.5:
        return 1
    if amount <= half + 0.5:
        return 0
    for kw in _RENT_KW:
        if kw in note:
            return 0
    return 1 if abs(amount - total) <= abs(amount - half) else 0


def _team2_setup_fee(people, cfg=None):
    """团队2（租赁门店）固定搭建费：按套餐人数档向上取档，返回 (金额, 档位)。
    唯一真相源 cfg['team2_setup_fees']（旧键 team2_delivery_fees 兼容读取）。"""
    c = cfg or DEFAULT_CONFIG
    fees = c.get("team2_setup_fees") or c.get("team2_delivery_fees") or DEFAULT_CONFIG["team2_setup_fees"]
    keys = sorted(int(k) for k in fees.keys())
    if not keys:
        return 0.0, 0
    p = int(people or 0)
    grade = min((k for k in keys if k >= p), default=max(keys))
    return float(fees.get(str(grade), 0)), grade


def _half_delivery_default(address, cfg=None):
    """半包(不搭建)单没手填配送费时按地址距离档给默认（真相源 cfg['half_delivery_fees']）。
    返回(金额,档位名)：近场15/市区23/远郊45/兜底23。
    ⭐ 依据：15笔真实闪送/滴滴单（青龙湖13~14、市区19~23、御岭春天45、锦城湖57.54）。"""
    c = cfg or DEFAULT_CONFIG
    f = c.get("half_delivery_fees") or DEFAULT_CONFIG["half_delivery_fees"]
    a = (address or "").strip()
    for tier in ("far", "near"):
        for kw in (f.get(tier + "_kw") or []):
            if kw and kw in a:
                return float(f.get(tier, 0)), tier
    return float(f.get("default", 0) or 0), "default"


def _team2_extra_gear_fee(db, oid, cfg=None):
    """⭐ 团队2专用：搭建套餐外加装备收费（2026-11-30 用户定稿）——
      椅子额外前2把免费、第3把起¥10/把；桌子¥20/张；天幕¥30/顶；
      卡式炉套(炉+烤盘+气罐1个为1套)¥30/套。只算超出套餐配量的部分(extra_qty)，
      套餐自带不收。本函数只在团队2分支调用，团队1不受影响。返回(总额,明细)。"""
    c = cfg or DEFAULT_CONFIG
    prices = c.get("team2_extra_gear") or DEFAULT_CONFIG["team2_extra_gear"]
    try:
        from calculator import calc_order_tool_needs
        # ⭐ 团队2只搭建：只算搭建套餐的额外装备（混单里半包套餐不配装备，不能多收）；
        #    与搭建装备表 app.py 的 only_setup=True 同口径，保证「备餐看到几件=收费算几件」。
        need = calc_order_tool_needs(oid, only_setup=True) or {}
    except Exception:
        return 0.0, ""
    try:
        names = {r["id"]: r["name"] for r in db.execute("SELECT id,name FROM tools").fetchall()}
    except Exception:
        names = {1: "天幕", 2: "蛋卷桌", 3: "椅子", 4: "卡式炉", 5: "烤盘", 6: "燃气罐"}
    extra = {}
    for tid, v in need.items():
        nm = names.get(tid)
        ex = float((v or {}).get("extra_qty") or 0)
        if nm and ex > 0:
            extra[nm] = extra.get(nm, 0) + ex
    parts, total = [], 0.0
    ch = extra.get("椅子", 0)
    if ch > 2:
        fee = (ch - 2) * float(prices.get("chair", 10)); total += fee
        parts.append("椅子多%g把(免2)×¥%g=¥%g" % (ch, prices.get("chair", 10), fee))
    tb = extra.get("蛋卷桌", 0)
    if tb > 0:
        fee = tb * float(prices.get("table", 20)); total += fee
        parts.append("桌子多%g张×¥%g=¥%g" % (tb, prices.get("table", 20), fee))
    tw = extra.get("天幕", 0)
    if tw > 0:
        fee = tw * float(prices.get("tent", 30)); total += fee
        parts.append("天幕多%g顶×¥%g=¥%g" % (tw, prices.get("tent", 30), fee))
    stove = max(extra.get("卡式炉", 0), extra.get("烤盘", 0), extra.get("燃气罐", 0))
    if stove > 0:
        fee = stove * float(prices.get("stove_set", 30)); total += fee
        parts.append("卡式炉套多%g套×¥%g=¥%g" % (stove, prices.get("stove_set", 30), fee))
    return round(total, 2), "；".join(parts)


def _team2_setup_fee_multi(people_total, pkgs, cfg=None):
    """团队2固定搭建费——2026-11-30 用户定稿：多人按【套餐分开收】。
    10人餐+6人餐(16人) = 200+150 = 350（不是按总人数取最高档200）。
    每个套餐按其人数档取价 × 份数，全部相加；无套餐明细时回退按总人数取一档。
    返回 (总额, 档位描述)。"""
    c = cfg or DEFAULT_CONFIG
    fees = c.get("team2_setup_fees") or c.get("team2_delivery_fees") or DEFAULT_CONFIG["team2_setup_fees"]
    keys = sorted(int(k) for k in fees.keys())
    def _one(pp):
        pp = int(pp or 0)
        if not keys:
            return 0.0, 0
        grade = min((k for k in keys if k >= pp), default=max(keys))
        return float(fees.get(str(grade), 0)), grade
    items, total = [], 0.0
    for pk in (pkgs or []):
        try:
            pp = pk.get("people") if isinstance(pk, dict) else pk["people"]
            qq = pk.get("quantity") if isinstance(pk, dict) else pk["quantity"]
        except Exception:
            continue
        qq = int(qq or 1)
        fee, grade = _one(pp)
        if fee <= 0:
            continue
        total += fee * qq
        items.append("%d人餐%s=¥%g" % (int(pp or 0), ("×%d" % qq) if qq > 1 else "", fee * qq))
    if not items:
        fee, grade = _one(people_total)
        return round(fee, 2), "%d人餐档" % grade
    return round(total, 2), " + ".join(items)


def _delivery_cost(o, setup, people=0, cfg=None):
    """配送费（只有真正配送才计）：
      · 团队2（租赁门店）=只搭建不配送 → 配送由我们另找，按地址距离档默认（近场15/市区23/远郊45），手填优先
      · 搭建单的配送已含在搭建费里 → 0
      · 自提/老板送/顺带/自己送 → 0
      · 平台配送(滴滴/闪送/货拉拉…) → 用记录的 delivery_fee；没记录则暂计0
      · 空（未标注配送方式）→ 暂计0，提示补录
    ⭐ 2026-11-29 用户定稿：此前把团队2固定费放在这里（写成"配送费130"）是科目放错，
       已移到搭建费 outsource；团队2的【配送】成本按距离档默认（2026-12-01 改，不再为0）。"""
    if (o.get("delivery_team") or 1) == 2:
        # ⭐ 2026-12-01 用户定稿：团队2只提供装备+搭建回收、**不配送** → 我们得另找人配送，
        #    这笔是真实成本必须计入（原返回0导致利润虚高）。复用半包距离档真相源：近场15/市区23/远郊45；
        #    手填 orders.delivery_fee 永远优先，后期可改。
        _dp2 = (o.get("delivery_person") or "").strip()
        _df2 = o.get("delivery_fee")
        if _df2 is not None:
            return float(_df2), "团队2不配送、另找配送费 ¥%g（手填；固定搭建费在搭建费项）" % float(_df2)
        _fee2, _tier2 = _half_delivery_default(o.get("address") or "", cfg)
        return _fee2, "团队2不配送、我们另找配送：默认 ¥%g（%s，%s；手填优先）" % (_fee2, _tier2, _dp2 or "平台配送")
    if setup == 1:
        return 0.0, "搭建单：配送含在搭建费内"
    dp = (o.get("delivery_person") or "").strip()
    if any(k in dp for k in ("自提", "自送", "老板", "顺带", "自己", "门店", "自取")):
        return 0.0, "自提/老板送：配送费0"
    df = o.get("delivery_fee")
    if df is not None:
        return float(df), "配送费 ¥%g（%s）" % (float(df), dp or "未标配送人")
    # ⭐ 2026-11-29 用户定稿：半包(不搭建)=纯配送，没手填就按距离档自动给默认（不再算0虚高利润）
    fee, tier = _half_delivery_default(o.get("address") or "", cfg)
    return fee, "半包配送费默认 ¥%g（%s，%s；手填优先）" % (fee, tier, dp or "平台配送")


# ---------- 成本明细 ----------
def _food_cost(db, oid, o=None, pkgs=None, dishes=None):
    """食材成本 = 套餐食材净需求×单价 + 单点菜品报价。

    套餐食材净需求（含备注加菜 set/add + 换菜份数换算）走 calculator.calc_order_ingredient_net，
    与备餐页共用同一函数，保证财务成本与备餐用量口径一致（换菜前成本虚高/换入漏算的问题消除）。
    单点菜品按菜品报价另算，保持原口径。
    o/pkgs/dishes：批量预取时传入，避免逐单查库（未传则按原逻辑查）。
    """
    cur = db.cursor()
    from calculator import (calc_order_ingredient_net, _ING_BY_ID, _CALC_PRIMED,
                            _DISH, _DISH_ING)
    net = calc_order_ingredient_net(oid, _order=o, _pkgs=pkgs)
    cost = 0.0
    for ing_id, info in net.items():
        if _CALC_PRIMED and ing_id in _ING_BY_ID:
            c = float(_ING_BY_ID[ing_id].get("cost") or 0)
        else:
            r = cur.execute("SELECT COALESCE(cost,0) AS c FROM ingredients WHERE id=?", (ing_id,)).fetchone()
            c = float((r["c"] if r else 0) or 0)
        cost += float(info["total"]) * c
    # 单点菜品：按菜品报价（保持原口径，不与食材净量混算）
    if dishes is None:
        dishes = cur.execute("SELECT od.quantity, od.dish_id FROM order_dishes od WHERE od.order_id = ?", (oid,)).fetchall()
    for d in dishes:
        dish_id = d["dish_id"]
        qty = float(d.get("quantity") or 0)
        if _CALC_PRIMED and dish_id in _DISH:
            unit = float(_DISH[dish_id].get("cost") or 0)
            if unit <= 0:
                unit = float(sum((amt * float(_ING_BY_ID.get(iid, {}).get("cost", 0) or 0))
                                 for amt, iid in _DISH_ING.get(dish_id, [])) or 0)
        else:
            r = cur.execute("SELECT COALESCE(d.cost,0) AS c FROM dishes d WHERE d.id=?", (dish_id,)).fetchone()
            unit = float((r["c"] if r else 0) or 0)
            if unit <= 0 and dish_id:
                rr = cur.execute("""
                    SELECT COALESCE(SUM(di.amount * COALESCE(i.cost,0)),0) AS c
                    FROM dish_ingredients di JOIN ingredients i ON di.ingredient_id = i.id
                    WHERE di.dish_id = ?
                """, (dish_id,)).fetchone()
                unit = float((rr["c"] if rr else 0) or 0)
        cost += unit * qty
    return round(cost, 2)



def _overrides(db, oid, costs=None):
    """该单手工设过的成本项：{kind: row} + 其他项列表。
    costs：批量预取时传入本单 order_costs 列表，避免再查库。"""
    if costs is None:
        rows = db.execute("SELECT * FROM order_costs WHERE order_id=? ORDER BY id", (oid,)).fetchall()
    else:
        rows = costs
    fixed, extras = {}, []
    for r in rows:
        d = dict(r)
        if d["kind"] == "other":
            extras.append(d)
        else:
            fixed[d["kind"]] = d
    return fixed, extras


def calc_order_depreciation(db, oid, _tool_demand=None):
    """装备折旧：采购价(cost) ÷ 预计寿命(lifespan 使用场次)，摊销到本单；寿命=0 不折旧。
    返回 (total, detail)；detail 每项 {tool_id, name, qty, cost, lifespan, dep}。
    _tool_demand：批量预取时传入 calc_order_tool_needs 结果（key=tool_id，含 total），
    不传则自己调 calc_order_tool_needs(oid)。只有「平时算利润」之外的科学成本模式才调它。
    注意：这与 calculator.tool_rent_breakdown 里的「折旧=租金×10%」是两套完全不同的口径——
    这里是真实的「装备采购投入按寿命摊销」，不是按租金比例算的伪折旧（见 LOGIC.md）。"""
    from calculator import calc_order_tool_needs
    demand = _tool_demand if _tool_demand is not None else calc_order_tool_needs(oid)
    if not demand:
        return 0.0, []
    ids = list(demand.keys())
    ph = ",".join("?" * len(ids))
    rows = db.execute("SELECT id, name, cost, lifespan FROM tools WHERE id IN (%s)" % ph, ids).fetchall()
    total = 0.0
    detail = []
    for r in rows:
        tid = r["id"]
        lifespan = float(r["lifespan"] or 0)
        cost = float(r["cost"] or 0)
        if lifespan <= 0 or cost <= 0:
            continue
        qty = float((demand[tid] or {}).get("total") or 0)
        dep = round(cost / lifespan * qty, 2)
        if dep <= 0:
            continue
        total += dep
        detail.append({"tool_id": tid, "name": r["name"], "qty": qty,
                       "cost": cost, "lifespan": lifespan, "dep": dep})
    return round(total, 2), detail


def _auto_items(db, oid, cfg, setup=None, o=None, pkgs=None, dishes=None, bulk=None):
    """自动算出的成本项（未手工覆盖前的默认值）。
    搭建费：仅搭建(全包)单征收；不搭建(半包/自送)一律不计。
    配送费：仅不搭建单、且为平台配送时计（自提/老板送=0）。
    o/pkgs/dishes：批量预取时传入，避免逐单查库（未传则按原逻辑查）。"""
    cur = db.cursor()
    if o is None:
        o = cur.execute("SELECT address, setup_flag, delivery_person, delivery_fee, delivery_team FROM orders WHERE id=?", (oid,)).fetchone()
        o = dict(o) if o else {}
    address = (o.get("address") or "") or ""
    if pkgs is None:
        r = cur.execute("""
            SELECT COALESCE(SUM(op.quantity),0) AS qty, COALESCE(SUM(op.people),0) AS people
            FROM order_packages op WHERE op.order_id=?
        """, (oid,)).fetchone()
    else:
        r = {"qty": sum(x.get("quantity") or 0 for x in pkgs),
             "people": sum(x.get("people") or 0 for x in pkgs)}
    place = match_place(address, cfg)
    out_price = float((place or {}).get("outsource") if place else cfg.get("default_outsource", 100) or 0)
    units = outsource_units(r["people"], r["qty"], cfg.get("people_per_unit", 10))
    if setup is None:
        setup = _order_setup(db, o, cfg, pkgs=pkgs)
    d = cfg.get("defaults", {})
    # 打包切配人工：按天聚合（见 LOGIC.md）——当天首单40、其余每单+25，跨单累加不再重复收起步价
    l_first = float(cfg.get("labor_first", 40) or 0)
    l_per = float(cfg.get("labor_per_unit", 25) or 0)
    labor_auto = _day_cutting_labor(db, oid, cfg, units, bulk=bulk)
    labor_detail = "当天切配人工（按天聚合）：首单¥%g + 每多一单¥%g" % (l_first, l_per)
    # —— 搭建费：仅搭建(全包)单；不搭建(半包/自送)不计 ——
    # ⭐ 2026-11-29 用户定稿：团队2(租赁门店)自带装备并搭建 → 付门店的【固定搭建费】
    #    按套餐人数档(3人130/4人140/6人150/8人180/10人200)，进 outsource 科目（不是配送费）；
    #    不占我们库存、也不付我们自己的搭建队。
    t2_mode = ((o.get("delivery_team") or 1) == 2)
    t2_fee, t2_desc, gear_fee, gear_desc = 0.0, "", 0.0, ""   # 团队2明细字段（非团队2保持空）
    if (o.get("delivery_team") or 1) == 2:
        _t2_pkgs = pkgs
        if _t2_pkgs is None:
            _t2_pkgs = cur.execute("SELECT people, quantity FROM order_packages WHERE order_id=?", (oid,)).fetchall()
        t2_fee, t2_desc = _team2_setup_fee_multi(r["people"], _t2_pkgs, cfg)
        gear_fee, gear_desc = _team2_extra_gear_fee(db, oid, cfg)
        outsource_amount = round(t2_fee + gear_fee, 2)
        outsource_detail = "团队2（租赁门店）搭建费 ¥%g（按套餐分开收：%s%s）" % (outsource_amount, t2_desc, ('；外加装备+¥%g（%s）' % (gear_fee, gear_desc)) if gear_fee > 0 else '')
    elif setup == 1:
        outsource_amount = round(units * out_price, 2)
        outsource_detail = "%d单 × ¥%g（%s）" % (units, out_price, (place or {}).get("name") or "默认价")
    else:
        outsource_amount = 0.0
        outsource_detail = "不搭建（半包/自送）：无搭建费"
    # —— 配送费：团队2只搭建不配送→0；其余仅不搭建单且平台配送 ——
    fuel_amount, fuel_detail = _delivery_cost(o, setup, people=r["people"], cfg=cfg)
    return {
        "food": {"amount": _food_cost(db, oid, o=o, pkgs=pkgs, dishes=dishes)},
        "outsource": {"amount": outsource_amount,
                      "qty": (None if t2_mode else units),
                      "unit_price": (None if t2_mode else out_price),
                      "detail": outsource_detail,
                      "t2_mode": t2_mode,
                      "t2_base": round(t2_fee, 2) if t2_mode else None,
                      "t2_gear": round(gear_fee, 2) if t2_mode else None,
                      "t2_desc": (t2_desc if t2_mode else ""),
                      "t2_gear_desc": (gear_desc if t2_mode else "")},
        "fuel": {"amount": fuel_amount, "detail": fuel_detail},
        "labor": {"amount": labor_auto, "detail": labor_detail},
        "consume": {"amount": float(d.get("consume", 0) or 0)},
    }


def order_profit(db, oid, cfg=None, bulk=None):
    """单笔订单的完整利润账。
    bulk：period_overview 批量预取的 {orders, pkgs, costs, dishes, month_counts}，
          传入后本函数零额外查库（仅字典查表），大幅降低全量计算耗时；不传则按原逻辑查。"""
    cfg = cfg or get_config(db)
    cur = db.cursor()
    if bulk is not None:
        o = bulk["orders"].get(oid)
        if not o:
            return None
        _pkgs = bulk["pkgs"].get(oid, [])
        _costs = bulk["costs"].get(oid, [])
        _dishes = bulk["dishes"].get(oid, [])
    else:
        o = cur.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not o:
            return None
        o = dict(o)
        _pkgs = None
        _costs = None
        _dishes = None
    revenue = float(o.get("amount") or 0)
    setup = _order_setup(db, o, cfg, pkgs=_pkgs)
    auto = _auto_items(db, oid, cfg, setup=setup, o=o, pkgs=_pkgs, dishes=_dishes, bulk=bulk)
    fixed, extras = _overrides(db, oid, costs=_costs)

    items, cost_total = [], 0.0
    for kind in ("food", "outsource", "fuel", "labor", "consume"):
        a = auto.get(kind, {})
        ov = fixed.get(kind)
        if ov:
            if kind == "outsource":
                qty = float(ov["qty"]) if ov.get("qty") is not None else a.get("qty")
                up = float(ov["unit_price"]) if ov.get("unit_price") is not None else a.get("unit_price")
                amount = round(qty * up, 2) if qty is not None and up is not None else float(ov["amount"] or 0)
            else:
                amount = float(ov["amount"] or 0)
            detail = "手工改过" + (("（%s）" % ov["note"]) if ov.get("note") else "")
        else:
            amount = float(a.get("amount") or 0)
            detail = a.get("detail", "")
        amount = round(amount, 2)
        cost_total += amount
        items.append({
            "kind": kind, "name": KIND_LABEL[kind], "hint": KIND_HINT[kind],
            "amount": amount, "auto": round(float(a.get("amount") or 0), 2),
            "overridden": bool(ov), "detail": detail,
            "qty": (float(ov["qty"]) if ov and ov.get("qty") is not None else a.get("qty")),
            "unit_price": (float(ov["unit_price"]) if ov and ov.get("unit_price") is not None else a.get("unit_price")),
            "locked": (kind == "food"),      # 食材不允许直接改总额（改食材单价即可）
            "note": (ov["note"] if ov else None),
            "t2_mode": bool(a.get("t2_mode")),
            "t2_base": a.get("t2_base"), "t2_gear": a.get("t2_gear"),
            "t2_desc": a.get("t2_desc") or "", "t2_gear_desc": a.get("t2_gear_desc") or "",
        })
    for e in extras:
        amt = round(float(e["amount"] or 0), 2)
        cost_total += amt
        items.append({"kind": "other", "id": e["id"], "name": e["name"] or "其他开销",
                      "hint": KIND_HINT["other"], "amount": amt, "auto": None,
                      "overridden": True, "detail": e["note"] or "", "locked": False})

    # —— 装备折旧（可开关成本项）：采购价÷寿命摊销到本单；平时不算，开「含折旧·科学成本」才计入 ——
    # 工具是可复用设备，平常算利润不并一次性消耗；但科学成本核算时要按寿命摊一笔，算清"这单用旧了多少装备"。
    inc_dep = bool(cfg.get("include_depreciation", False))
    dep_detail = []
    if inc_dep:
        _td = None
        if bulk is not None and isinstance(bulk, dict) and bulk.get("tool_needs") is not None:
            _td = bulk["tool_needs"].get(oid)
        dep_amount, dep_detail = calc_order_depreciation(db, oid, _tool_demand=_td)
        if dep_amount > 0:
            cost_total += dep_amount
            items.append({
                "kind": "depreciation", "name": KIND_LABEL["depreciation"],
                "hint": KIND_HINT["depreciation"], "amount": dep_amount,
                "auto": round(dep_amount, 2), "overridden": False,
                "detail": "采购价÷寿命摊销（%d 件装备）" % len(dep_detail),
                "locked": False, "note": None, "dep_detail": dep_detail,
            })

    cost_total = round(cost_total, 2)
    cash_profit = round(revenue - cost_total, 2)
    # 配送费是代收代付（收多少基本付给搭建师傅多少）→ 算真实毛利率时从收入里扣掉，作分母
    if bulk is not None:
        delivery_passthrough = round(float(sum(
            ((r.get("price") if r.get("price") is not None else r.get("pkg_price") or 0)
             - (r.get("pkg_base_price") or 0)) * (r.get("quantity") or 0)
            for r in _pkgs)) or 0, 2)
    else:
        _dv = cur.execute("""
            SELECT COALESCE(SUM((p.price - p.base_price) * op.quantity),0) AS dv
            FROM order_packages op JOIN packages p ON op.package_id = p.id
            WHERE op.order_id = ?
        """, (oid,)).fetchone()
        delivery_passthrough = round(float(_dv["dv"] or 0), 2)
    margin_base = round(revenue - delivery_passthrough, 2)
    margin = round(cash_profit / margin_base * 100, 1) if margin_base > 0 else 0.0
    # 固定开销摊销
    fixed_monthly = float(cfg.get("fixed_monthly", 0) or 0)
    per_month = float(cfg.get("fixed_orders_per_month", 0) or 0)
    if fixed_monthly > 0:
        if per_month <= 0:
            if bulk is not None:
                _ym = (o.get("booking_date") or "")[:7]
                per_month = float(bulk["month_counts"].get(_ym, 1) or 1)
            else:
                row = cur.execute("""
                    SELECT COUNT(*) AS c FROM orders
                    WHERE deleted_at IS NULL AND status!='cancelled'
                      AND substr(booking_date,1,7) = substr(COALESCE(?, datetime('now','localtime')),1,7)
                """, (o.get("booking_date"),)).fetchone()
                per_month = float(row["c"] or 1) or 1.0
        fixed_alloc = round(fixed_monthly / per_month, 2)
    else:
        fixed_alloc = 0.0
    net_profit = round(cash_profit - fixed_alloc, 2)
    alert_pct = float(cfg.get("margin_alert", 40) or 0)

    if cash_profit < 0:
        level = "loss"
    elif margin < alert_pct:
        level = "warn"
    else:
        level = "ok"

    # 这单**原始录入信息**：财务页改成本时要能对着看，免得改错单（2026-10-14）
    if bulk is not None:
        _pkgs_info = _pkgs
    else:
        _pkgs_info = cur.execute("""
            SELECT op.quantity, op.people, op.price, op.setup_flag, p.name AS pkg_name
            FROM order_packages op LEFT JOIN packages p ON op.package_id = p.id
            WHERE op.order_id = ? ORDER BY op.id
        """, (oid,)).fetchall()
    order_info = {
        "order_id": oid,
        "contact_name": o.get("contact_name") or "",
        "contact_phone": o.get("contact_phone") or "",
        "address": o.get("address") or "",
        "booking_date": o.get("booking_date") or "",
        "booking_time": o.get("booking_time") or "",
        "meal_time": o.get("meal_time") or "",
        "note": o.get("note") or "",
        "amount": round(revenue, 2),
        "deposit": round(float(o.get("deposit") or 0), 2),
        "discount": round(float(o.get("discount") or 0), 2),
        "menu_name": o.get("menu_name") or "",
        "setup_flag": o.get("setup_flag"),
        "setup": setup,                 # 判定后的搭建（1=搭建 / 0=不搭建），供明细弹窗"录入信息"显示
        "delivery_fee": o.get("delivery_fee"),
        "delivery_person": o.get("delivery_person") or "",
        "source": o.get("source") or "",
        "packages": [{"name": (dict(_p).get("pkg_name") or ""),
                      "people": dict(_p).get("people"),
                      "quantity": dict(_p).get("quantity"),
                      "price": dict(_p).get("price"),
                      "setup_flag": dict(_p).get("setup_flag")} for _p in _pkgs_info],
    }

    return {
        "order": order_info,
        "order_id": oid,
        "revenue": round(revenue, 2),
        "deposit": round(float(o.get("deposit") or 0), 2),
        "discount": round(float(o.get("discount") or 0), 2),
        "address": o.get("address") or "",
        "booking_date": o.get("booking_date") or "",
        "contact_name": o.get("contact_name") or "",
        "payment_status": o.get("payment_status"),
        "deposit_status": o.get("deposit_status"),
        "status": o.get("status"),
        "items": items,
        "cost_total": cost_total,
        "cash_profit": cash_profit,
        "margin": margin,
        "delivery_passthrough": delivery_passthrough,
        "margin_base": margin_base,
        "fixed_alloc": fixed_alloc,
        "fixed_monthly": fixed_monthly,
        "fixed_orders_per_month": per_month,
        "net_profit": net_profit,
        "alert": level,
        "margin_alert": alert_pct,
        # 录入时的套餐名（如「20人餐」），不拆分；成本仍按拆后的档位套餐算
        # 批量录入时 raw_text 混着好几单，先切出本单那段，否则套餐名会显示成别人的
        "package_label": _extract_package_label(
            own_raw_block(o.get("raw_text"), o.get("contact_name"), o.get("contact_phone"),
                          o.get("amount"), o.get("address")),
            order_info.get("packages", [])),
        "setup": setup,          # 1=搭建 / 0=不搭建（供财务页逐单表显示搭建图标）
        "include_depreciation": inc_dep,   # 本单利润是否已计入装备折旧
        "dep_detail": dep_detail,          # 折旧明细（每装备：采购价/寿命/用量/摊销）
    }


# ---------- 期间汇总 ----------
def _build_profit_bulk(db, oids, cfg=None, include_depreciation=False):
    """一次性批量预取指定订单的全部关联数据与参考表，供 period_overview / period_real_profit
    在循环内用字典查表代替逐单查库（消除 N+1）。返回 dict：
      orders: {oid: 全字段行}
      pkgs:   {oid: [order_packages 行(含 pkg_name/pkg_base_price/pkg_price)]}
      costs:  {oid: [order_costs 行]}
      dishes: {oid: [order_dishes 行]}
      month_counts: {ym: 当月有效订单数}（供固定开销摊销，与逐单查库结果一致）。
      day_labor: {date: {'first_oid': 当天最早非手动改价单 id, 'units': 当天自动单 units 之和}}
                 （供按天聚合的切配人工分摊，见 _day_cutting_labor）。
      tool_needs: {oid: {tool_id: {total,...}}}（仅 include_depreciation=True 时计算，供折旧摊销用；
                 默认 False 不计算，保证平时算利润零额外开销、性能不受影响）。"""
    if not oids:
        return {"orders": {}, "pkgs": {}, "costs": {}, "dishes": {}, "month_counts": {},
                "day_labor": {}, "tool_needs": {}}
    ph = ",".join("?" * len(oids))
    orders = {r["id"]: dict(r) for r in db.execute("SELECT * FROM orders WHERE id IN (%s)" % ph, oids)}
    pkgs = {}
    for r in db.execute(
        "SELECT op.*, p.base_price AS pkg_base_price, p.price AS pkg_price, p.name AS pkg_name "
        "FROM order_packages op LEFT JOIN packages p ON p.id = op.package_id WHERE op.order_id IN (%s)" % ph, oids):
        pkgs.setdefault(r["order_id"], []).append(dict(r))
    costs = {}
    for r in db.execute("SELECT * FROM order_costs WHERE order_id IN (%s)" % ph, oids):
        costs.setdefault(r["order_id"], []).append(dict(r))
    dishes = {}
    for r in db.execute("SELECT * FROM order_dishes WHERE order_id IN (%s)" % ph, oids):
        dishes.setdefault(r["order_id"], []).append(dict(r))
    mc = {}
    for r in db.execute("SELECT substr(booking_date,1,7) ym, COUNT(*) c FROM orders WHERE deleted_at IS NULL AND status!='cancelled' GROUP BY ym"):
        mc[r["ym"]] = r["c"]
    # ---- day_labor：按天聚合切配人工所需的当天 units 与最早非手动单 ----
    day_labor = {}
    dates = {o.get("booking_date") for o in orders.values() if o.get("booking_date")}
    if dates:
        ph_d = ",".join("?" * len(dates))
        all_rows = db.execute(
            "SELECT o.id, o.booking_date FROM orders o WHERE o.booking_date IN (%s) "
            "AND o.deleted_at IS NULL AND o.status!='cancelled'" % ph_d, list(dates)).fetchall()
        all_oids = [r["id"] for r in all_rows]
        pkgs_all = {}
        if all_oids:
            ph_o = ",".join("?" * len(all_oids))
            for r in db.execute(
                "SELECT op.order_id, COALESCE(SUM(op.quantity),0) q, COALESCE(SUM(op.people),0) p "
                "FROM order_packages op WHERE op.order_id IN (%s) GROUP BY op.order_id" % ph_o, all_oids):
                pkgs_all[r["order_id"]] = (r["p"], r["q"])
            manual_set = set()
            for r in db.execute(
                "SELECT DISTINCT order_id FROM order_costs WHERE order_id IN (%s) AND kind='labor'" % ph_o, all_oids):
                manual_set.add(r["order_id"])
        per_date = {}
        for r in all_rows:
            per_date.setdefault(r["booking_date"], []).append(r["id"])
        for d, oids_d in per_date.items():
            day_units, first_oid = 0, None
            for rid in sorted(oids_d):
                if rid in manual_set:
                    continue
                pp = pkgs_all.get(rid, (0, 0))
                ru = outsource_units(pp[0], pp[1], (cfg or {}).get("people_per_unit", 10))
                day_units += ru
                if first_oid is None:
                    first_oid = rid
            day_labor[d] = {"first_oid": first_oid, "units": day_units}
    # ---- tool_needs：折旧摊销用（仅开启折旧时计算，平时零额外开销）----
    tool_needs = {}
    if include_depreciation:
        from calculator import calc_order_tool_needs
        for _oid in oids:
            tool_needs[_oid] = calc_order_tool_needs(_oid)
    return {"orders": orders, "pkgs": pkgs, "costs": costs, "dishes": dishes,
            "month_counts": mc, "day_labor": day_labor, "tool_needs": tool_needs}


def period_overview(db, date_from=None, date_to=None, cfg=None, extra_clause="", extra_params=(), include_depreciation=None):
    """期间利润汇总：现金口径 + 含固定开销摊销口径
    extra_clause/extra_params：额外过滤（如按"归属" by= 筛选），直接拼进 WHERE。
    include_depreciation：是否把「装备折旧」计入成本（None=用配置，True/False=覆盖配置）。
    """
    cfg = cfg or get_config(db)
    if include_depreciation is not None:
        cfg["include_depreciation"] = bool(include_depreciation)
    inc_dep = bool(cfg.get("include_depreciation", False))
    cur = db.cursor()
    clause = "o.status!='cancelled' AND o.deleted_at IS NULL"
    params = []
    if date_from:
        clause += " AND o.booking_date >= ?"
        params.append(date_from)
    if date_to:
        clause += " AND o.booking_date <= ?"
        params.append(date_to)
    if extra_clause:
        clause += " " + extra_clause
        params.extend(extra_params)
    rows = cur.execute("SELECT o.id, o.created_by, u.name AS created_by_name FROM orders o LEFT JOIN users u ON u.id=o.created_by WHERE %s ORDER BY o.booking_date DESC, o.id DESC" % clause,
                       params).fetchall()
    # 批量预取：一次性把所有订单关联数据与参考表装进内存，逐单计算改走字典查表
    # （消除 N+1，免费实例上全量计算从十几秒降到亚秒级）
    from calculator import prime_calc_cache, clear_calc_cache
    bulk = _build_profit_bulk(db, [r["id"] for r in rows], cfg=cfg, include_depreciation=inc_dep)
    prime_calc_cache(db)
    orders, tot = [], {"revenue": 0.0, "food": 0.0, "other": 0.0, "cost": 0.0,
                       "profit": 0.0, "net": 0.0, "loss": 0, "warn": 0, "delivery": 0.0,
                       "food_cost": 0.0, "labor_cost": 0.0, "outsource_cost": 0.0,
                       "fuel_cost": 0.0, "consume_cost": 0.0, "other_cost": 0.0,
                       "depreciation_cost": 0.0, "fixed_alloc": 0.0}
    by_kind = {}
    for r in rows:
        p = order_profit(db, r["id"], cfg, bulk=bulk)
        if not p:
            continue
        food = next((i["amount"] for i in p["items"] if i["kind"] == "food"), 0.0)
        other = round(p["cost_total"] - food, 2)
        # 按成本类型汇总（供财务页"成本明细"逐项展开）
        bk = {}
        for it in p["items"]:
            k = it.get("kind") or "other"
            bk[k] = round(bk.get(k, 0.0) + float(it.get("amount") or 0), 2)
        for k, v in bk.items():
            by_kind[k] = round(by_kind.get(k, 0.0) + v, 2)
        tot["revenue"] += p["revenue"]
        tot["food"] += food
        tot["other"] += other
        tot["cost"] += p["cost_total"]
        tot["profit"] += p["cash_profit"]
        tot["net"] += p["net_profit"]
        tot["delivery"] += p.get("delivery_passthrough", 0.0)
        tot["food_cost"] += bk.get("food", 0.0)
        tot["labor_cost"] += bk.get("labor", 0.0)
        tot["outsource_cost"] += bk.get("outsource", 0.0)
        tot["fuel_cost"] += bk.get("fuel", 0.0)
        tot["consume_cost"] += bk.get("consume", 0.0)
        tot["other_cost"] += bk.get("other", 0.0)
        tot["depreciation_cost"] += bk.get("depreciation", 0.0)
        tot["fixed_alloc"] += p.get("fixed_alloc", 0.0)
        if p["alert"] == "loss":
            tot["loss"] += 1
        elif p["alert"] == "warn":
            tot["warn"] += 1
        orders.append({
            "id": p["order_id"], "created_by": r["created_by"],
            "created_by_name": r["created_by_name"] or "",
            "booking_date": p["booking_date"], "contact_name": p["contact_name"],
            "address": p["address"], "revenue": p["revenue"], "food": food, "other": other,
            "cost_total": p["cost_total"], "profit": p["cash_profit"], "margin": p["margin"],
            "net_profit": p["net_profit"], "alert": p["alert"],
            "package_label": p.get("package_label", ""),
            "setup": p.get("setup"),
            "delivery_team": (p.get("order") or {}).get("delivery_team") or 1,  # 配送团队（团队2自带装备无我们的搭建费，自检排除）
            # ⭐ 2026-12-01 团队结算：应付该团队的钱（财务页团队结算条汇总用）
            #   团队1全流程→搭建费+配送费都付它；团队2只搭建不配送→只付搭建费。
            "team_payable": round(float(bk.get("outsource", 0.0)) +
                                  (float(bk.get("fuel", 0.0)) if ((p.get("order") or {}).get("delivery_team") or 1) != 2 else 0.0), 2),
            "team_settled": int((p.get("order") or {}).get("team_settled") or 0),
            # ⭐ 2026-12-01 团队结算：应付该团队的钱（财务页团队结算条汇总用）
            #   团队1全流程→搭建费+配送费都付它；团队2只搭建不配送→只付搭建费。
            "team_payable": round(float(bk.get("outsource", 0.0)) +
                                  (float(bk.get("fuel", 0.0)) if ((p.get("order") or {}).get("delivery_team") or 1) != 2 else 0.0), 2),
            "team_settled": int((p.get("order") or {}).get("team_settled") or 0),
            "payment_status": p["payment_status"],
            "deposit_status": p.get("deposit_status"),
            "deposit": p["deposit"],
            "fixed_alloc": p.get("fixed_alloc", 0.0),
            "by_kind": bk,                      # 这一单的成本分项（供"成本明细"逐单展开）
            "delivery_fee": (p.get("order") or {}).get("delivery_fee") or 0.0,  # 客户实付配送费（自检：收了费但没记成本→利润虚高）
        })
    clear_calc_cache()
    tot = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in tot.items()}
    tot["order_cnt"] = len(orders)
    tot["by_kind"] = {k: round(v, 2) for k, v in by_kind.items()}
    _mbase = tot["revenue"] - tot["delivery"]
    tot["margin_base"] = round(_mbase, 2)
    tot["margin"] = round(tot["profit"] / _mbase * 100, 1) if _mbase > 0 else 0.0
    tot["avg_margin"] = round(sum(o["margin"] for o in orders) / len(orders), 1) if orders else 0.0
    fixed_monthly = float(cfg.get("fixed_monthly", 0) or 0)
    tot["fixed_monthly"] = fixed_monthly
    if fixed_monthly > 0:
        base = float(cfg.get("fixed_orders_per_month") or 0) or float(max(1, len(orders)))
        tot["fixed_alloc_per_order"] = round(fixed_monthly / base, 2)
    else:
        tot["fixed_alloc_per_order"] = 0.0
    tot["margin_alert"] = cfg.get("margin_alert", 40)
    return {"totals": tot, "orders": orders,
            "config_used": {"places": cfg.get("places"), "defaults": cfg.get("defaults"),
                            "people_per_unit": cfg.get("people_per_unit"),
                            "fixed_monthly": fixed_monthly,
                            "fixed_orders_per_month": cfg.get("fixed_orders_per_month"),
                            "margin_alert": cfg.get("margin_alert")}}


# ---------- 实际人工（按天日结，均摊到当天每一单） ----------
_LABOR_KW = ("兼职", "工资", "人工", "帮工", "小时工", "临工", "小工", "劳务")


def real_labor_by_date(db, date_from=None, date_to=None):
    """按天汇总"实际兼职/人工"支出：cost_kind='labor' 或 关键词命中（item_name/merchant/note/purpose/cat1）。
    返回 {use_date: 当天人工总额}。用于把"日结兼职工资"均摊到当天每一单，得到真实到手利润。"""
    kw_or, kw_p = "", []
    for k in _LABOR_KW:
        kw_or += " OR item_name LIKE ? OR merchant LIKE ? OR note LIKE ? OR purpose LIKE ? OR cat1 LIKE ?"
        kw_p += ["%" + k + "%"] * 5
    sql = ("SELECT use_date AS d, COALESCE(SUM(amount),0) AS a FROM expenses "
           "WHERE deleted_at IS NULL AND (cost_kind='labor'" + kw_or + ")")
    params = list(kw_p)
    if date_from:
        sql += " AND use_date >= ?"; params.append(date_from)
    if date_to:
        sql += " AND use_date <= ?"; params.append(date_to)
    sql += " GROUP BY use_date"
    return {r["d"]: float(r["a"] or 0) for r in db.execute(sql, params).fetchall()}


def period_real_profit(db, date_from=None, date_to=None, cfg=None, extra_clause="", extra_params=(), include_depreciation=None):
    """周期真实利润：与 period_overview 同口径、同返回结构，
    唯一差别——人工用「支出台账里实际记的日结工资 ÷ 当天单数」替换掉配置估算值。
    食材=实际消耗（order_profit 已含）；配送/搭建=地址规则（特殊情况你手填的优先）；人工=实际。
    折旧：同样受 include_depreciation 控制（None=用配置，True/False=覆盖），开启时把装备折旧计入成本。

    返回结构里 totals 额外带：
      labor_recorded   实际人工总额（你真的转出去的钱）
      labor_days       有录人工的天数
      order_days       有订单的天数
      labor_missing    有单但没录人工的天数（数据缺口提示）
    """
    cfg = cfg or get_config(db)
    if include_depreciation is not None:
        cfg["include_depreciation"] = bool(include_depreciation)
    inc_dep = bool(cfg.get("include_depreciation", False))
    cur = db.cursor()
    clause = "o.status!='cancelled' AND o.deleted_at IS NULL"
    params = []
    if date_from:
        clause += " AND o.booking_date >= ?"; params.append(date_from)
    if date_to:
        clause += " AND o.booking_date <= ?"; params.append(date_to)
    if extra_clause:
        clause += " " + extra_clause
        params.extend(extra_params)
    rows = cur.execute(
        "SELECT o.id, o.created_by, o.booking_date, u.name AS created_by_name FROM orders o LEFT JOIN users u ON u.id=o.created_by WHERE %s ORDER BY o.booking_date ASC, o.id ASC" % clause,
        params).fetchall()

    labor_by_date = real_labor_by_date(db, date_from, date_to)
    cnt_by_date = {}
    for r in rows:
        d = r["booking_date"] or ""
        cnt_by_date[d] = cnt_by_date.get(d, 0) + 1

    # 批量预取：消除 N+1，免费实例上全量计算从十几秒降到亚秒级
    from calculator import prime_calc_cache, clear_calc_cache
    bulk = _build_profit_bulk(db, [r["id"] for r in rows], cfg=cfg, include_depreciation=inc_dep)
    prime_calc_cache(db)
    orders, tot = [], {"revenue": 0.0, "food": 0.0, "other": 0.0, "cost": 0.0,
                       "profit": 0.0, "net": 0.0, "loss": 0, "warn": 0, "delivery": 0.0,
                       "food_cost": 0.0, "labor_cost": 0.0, "outsource_cost": 0.0,
                       "fuel_cost": 0.0, "consume_cost": 0.0, "other_cost": 0.0,
                       "depreciation_cost": 0.0, "fixed_alloc": 0.0}
    by_kind = {}
    labor_days = set()
    order_days = set()
    for r in rows:
        p = order_profit(db, r["id"], cfg, bulk=bulk)
        if not p:
            continue
        date = p["booking_date"]
        order_days.add(date)
        food = next((i["amount"] for i in p["items"] if i["kind"] == "food"), 0.0)
        # —— 核心：把估算人工换成「实际日结 ÷ 当天单数」 ——
        day_labor = labor_by_date.get(date, 0.0)
        day_cnt = cnt_by_date.get(date, 1) or 1
        real_labor = round(day_labor / day_cnt, 2)
        if date in labor_by_date:
            labor_days.add(date)
        new_items, cost_total, bk = [], 0.0, {}
        for it in p["items"]:
            if it["kind"] == "labor":
                it = dict(it)
                it["amount"] = real_labor
                it["auto"] = real_labor
                it["overridden"] = True
                it["detail"] = "实际日结 ¥%g ÷ %d 单" % (day_labor, day_cnt)
            cost_total += float(it["amount"] or 0)
            bk[it["kind"]] = round(bk.get(it["kind"], 0.0) + float(it["amount"] or 0), 2)
            new_items.append(it)
        cost_total = round(cost_total, 2)
        cash_profit = round(p["revenue"] - cost_total, 2)
        margin_base = p["margin_base"]
        margin = round(cash_profit / margin_base * 100, 1) if margin_base > 0 else 0.0
        alert_pct = cfg.get("margin_alert", 40) or 0
        if cash_profit < 0:
            level = "loss"
        elif margin < alert_pct:
            level = "warn"
        else:
            level = "ok"
        fixed_alloc = p.get("fixed_alloc", 0.0)
        net_profit = round(cash_profit - fixed_alloc, 2)
        # 汇总
        tot["revenue"] += p["revenue"]
        tot["food"] += food
        tot["other"] += round(cost_total - food, 2)
        tot["cost"] += cost_total
        tot["profit"] += cash_profit
        tot["net"] += net_profit
        tot["delivery"] += p.get("delivery_passthrough", 0.0)
        tot["food_cost"] += bk.get("food", 0.0)
        tot["labor_cost"] += bk.get("labor", 0.0)
        tot["outsource_cost"] += bk.get("outsource", 0.0)
        tot["fuel_cost"] += bk.get("fuel", 0.0)
        tot["consume_cost"] += bk.get("consume", 0.0)
        tot["other_cost"] += bk.get("other", 0.0)
        tot["depreciation_cost"] += bk.get("depreciation", 0.0)
        tot["fixed_alloc"] += fixed_alloc
        if level == "loss":
            tot["loss"] += 1
        elif level == "warn":
            tot["warn"] += 1
        for k, v in bk.items():
            by_kind[k] = round(by_kind.get(k, 0.0) + v, 2)
        orders.append({
            "id": p["order_id"], "created_by": r["created_by"],
            "created_by_name": r["created_by_name"] or "",
            "booking_date": date, "contact_name": p["contact_name"],
            "address": p["address"], "revenue": p["revenue"], "food": food, "other": round(cost_total - food, 2),
            "cost_total": cost_total, "profit": cash_profit, "margin": margin,
            "net_profit": net_profit, "alert": level,
            "package_label": p.get("package_label", ""),
            "setup": p.get("setup"),
            "delivery_team": (p.get("order") or {}).get("delivery_team") or 1,  # 配送团队（团队2自带装备无我们的搭建费，自检排除）
            # ⭐ 2026-12-01 团队结算：应付该团队的钱（财务页团队结算条汇总用）
            #   团队1全流程→搭建费+配送费都付它；团队2只搭建不配送→只付搭建费。
            "team_payable": round(float(bk.get("outsource", 0.0)) +
                                  (float(bk.get("fuel", 0.0)) if ((p.get("order") or {}).get("delivery_team") or 1) != 2 else 0.0), 2),
            "team_settled": int((p.get("order") or {}).get("team_settled") or 0),
            # ⭐ 2026-12-01 团队结算：应付该团队的钱（财务页团队结算条汇总用）
            #   团队1全流程→搭建费+配送费都付它；团队2只搭建不配送→只付搭建费。
            "team_payable": round(float(bk.get("outsource", 0.0)) +
                                  (float(bk.get("fuel", 0.0)) if ((p.get("order") or {}).get("delivery_team") or 1) != 2 else 0.0), 2),
            "team_settled": int((p.get("order") or {}).get("team_settled") or 0),
            "payment_status": p["payment_status"], "deposit_status": p.get("deposit_status"),
            "deposit": p["deposit"], "fixed_alloc": fixed_alloc, "by_kind": bk,
            "delivery_fee": (p.get("order") or {}).get("delivery_fee") or 0.0,
        })
    tot = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in tot.items()}
    tot["order_cnt"] = len(orders)
    tot["by_kind"] = {k: round(v, 2) for k, v in by_kind.items()}
    _mbase = tot["revenue"] - tot["delivery"]
    tot["margin_base"] = round(_mbase, 2)
    tot["margin"] = round(tot["profit"] / _mbase * 100, 1) if _mbase > 0 else 0.0
    tot["avg_margin"] = round(sum(o["margin"] for o in orders) / len(orders), 1) if orders else 0.0
    fixed_monthly = float(cfg.get("fixed_monthly", 0) or 0)
    tot["fixed_monthly"] = fixed_monthly
    if fixed_monthly > 0:
        base = float(cfg.get("fixed_orders_per_month") or 0) or float(max(1, len(orders)))
        tot["fixed_alloc_per_order"] = round(fixed_monthly / base, 2)
    else:
        tot["fixed_alloc_per_order"] = 0.0
    tot["margin_alert"] = cfg.get("margin_alert", 40)
    tot["labor_recorded"] = round(sum(labor_by_date.values()), 2)
    tot["labor_days"] = len(labor_days)
    tot["order_days"] = len(order_days)
    tot["labor_missing"] = len(order_days - labor_days)
    clear_calc_cache()
    return {"totals": tot, "orders": orders,
            "config_used": {"places": cfg.get("places"), "defaults": cfg.get("defaults"),
                            "people_per_unit": cfg.get("people_per_unit"),
                            "fixed_monthly": fixed_monthly,
                            "fixed_orders_per_month": cfg.get("fixed_orders_per_month"),
                            "margin_alert": cfg.get("margin_alert")}}
