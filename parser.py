"""订单文本解析器：从微信确认文本提取结构化字段"""
import re
from models import get_db


def _clean(s):
    if not s:
        return ""
    return s.strip().strip(":：").strip()


def _parse_amount(text):
    """提取金额数字，去掉 元/￥"""
    if not text:
        return 0.0
    m = re.search(r"(\d+(?:\.\d+)?)", str(text))
    return float(m.group(1)) if m else 0.0


def _clean_meal_time(text):
    """清洗用餐时间字段：
    剥离备注（括号内的"超时一小时50"、"餐到后付"等）和"/"分隔的多选项，保留首个时间。
    输入：'晚上6点前（超时一小时50）/晚上10点前（超时一小时50）'
    输出：'晚上6点' （由 calculator.parse_time_str 进一步解析为 18:00）
    输入：'12.00' / '12:00' → 原样返回
    输入：'22点后加收每小时50元夜间服务费' → '22点'
    输入：'10.25 13.00' → '13.00'（前面是日期，最后一个是真实用餐时间）
    """
    if not text:
        return ""
    s = str(text).strip()
    # 切掉 "/" 后的多选项（保留第一个）
    if "/" in s:
        s = s.split("/", 1)[0].strip()
    # 删除全角/半角括号及括号内备注
    s = re.sub(r"[（(][^）)]*[）)]", "", s)
    # 多 token（如「10.25 13.00」）：最后一个是真正的用餐时间，前面的是日期 → 取最后一个
    toks = s.split()
    cands = [t for t in toks if re.search(r"\d{1,2}\s*[.:：点时]\s*\d{0,2}\s*(点|半)?", t)]
    target = cands[-1] if cands else s
    # 找首个时间表达，截断到该时间后
    m = re.search(r"(凌晨|早上|早晨|清晨|上午|中午|正午|下午|傍晚|晚上|晚间|夜里|夜晚)?\s*\d{1,2}\s*[.:：点时]\s*\d{0,2}\s*(点|半)?", target)
    if m:
        # 保留时段词 + 数字 + 单位
        return m.group(0).strip()
    # 退化：直接返回原文本去掉括号后的内容
    return target.strip()


def _extract_clock_after_date(value):
    """从「10.25 13.00」这类"日期 时间"组合里取出时间（13.00），忽略前面的日期。
    供「用餐时间」在没有独立「预约时间」字段时，补全 booking_time 用。
    返回 '' 表示没有可提取的时间（如老格式「12.00」单独出现，本就来自「预约时间」）。
    """
    s = re.sub(r"[（(][^）)]*[）)]", "", str(value)).strip()
    if "/" in s:
        s = s.split("/", 1)[0].strip()
    toks = s.split()
    # 只有一个 token（如老格式单独写「12.00」）→ 不把它当 booking_time，
    # 老格式的时间本就来自「预约时间」字段，避免误填。
    if len(toks) < 2:
        return ""
    # 「日期 时间」组合里，时间一定在最后（11.1 12.00 / 10.25 13:00）。
    # 取最后一个 token 解析成 HH:MM：首数字≤12 的「12.00」「6.30」是时间不是日期，必须正确识别
    # （旧实现用"首数字≤12 就像日期"过滤，把 12.00/6.30 误删 → booking_time 全空，仅 13:00 这类>12 的幸存）。
    return _extract_time(toks[-1]) or ""


def _normalize_date(s):
    """从字符串中提取日期并归一化成 YYYY-MM-DD。
    支持（可带后缀时间/文字）：
      9.14 / 9-14 / 09.14 / 9月14日 / 9月14号 / 9.14号 / 2026-09-14
    缺少年份时用当前年份。用 search 提取首个日期模式，容忍后面跟着的"12点/下午"等。
    """
    import datetime
    s = str(s).strip()
    if not s:
        return ""
    # 完整 YYYY-MM-DD（可带后缀）
    m = re.search(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    # M.D / M-D / M月D日 / M月D号 / M.D号（容忍"号/日"及后缀文字）
    m = re.search(r"(\d{1,2})[.\-/月](\d{1,2})[号日]?", s)
    if m:
        year = datetime.date.today().year
        return f"{year}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    return ""


def _parse_relative_date(value, today):
    """识别中文相对日期：今天/明天/后天/大后天/明日 + 周X/星期X/周末。
    返回 YYYY-MM-DD 或 ''。供「预约时间」在常规数字日期（9.11 / 2026-09-11）解析失败时兜底。

    2026-10-31 修复：0ddf28a 之前完全不识别「明天/今天/周X」这类写法，
    导致写「预约时间:明天12点」的订单日期与时间双双落空，卡片只能显示破折号「—」（常被误看成「一」）。"""
    import datetime as _dt
    s = str(value)
    for kw, delta in (("大后天", 3), ("后天", 2), ("明天", 1), ("明日", 1), ("今天", 0)):
        if kw in s:
            d = today + _dt.timedelta(days=delta)
            return d.strftime("%Y-%m-%d")
    m = re.search(r"(?:周|星期)([一二三四五六日天])", s)
    if m:
        _map = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
        target = _map[m.group(1)]
        cur = today.weekday()  # 周一=0 … 周日=6
        delta = (target - cur) % 7
        if delta == 0:
            delta = 7
        d = today + _dt.timedelta(days=delta)
        return d.strftime("%Y-%m-%d")
    return ""


def _extract_time(s):
    """从字符串中提取时间，归一化成 HH:MM。
    支持：12.00 / 12:00 / 12点 / 12点30分 / 下午3点 / 晚上10点 / 凌晨2点
    """
    s = str(s).strip()
    if not s:
        return ""
    # 时段词 + 点：下午3点 / 晚上10点 / 傍晚6点 / 夜里11点 → 加 12 小时
    m = re.search(r"(下午|晚上|傍晚|夜里)\s*(\d{1,2})\s*点", s)
    if m:
        h = int(m.group(2)) + 12
        if h >= 24:
            h -= 12
        return f"{h:02d}:00"
    # 凌晨：凌晨2点 → 02:00（不加 12，避免变 14:00）
    m = re.search(r"凌晨\s*(\d{1,2})\s*点", s)
    if m:
        h = int(m.group(1)) % 24
        return f"{h:02d}:00"
    # HH:MM 或 HH.MM
    m = re.search(r"(\d{1,2})[:.点](\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
    # 仅小时：12点 / 12点整
    m = re.search(r"(\d{1,2})\s*点", s)
    if m:
        return f"{int(m.group(1)):02d}:00"
    return ""


def _build_time(hhmm_h, hhmm_m, h_only, h_only_m, pm_h):
    """根据组合正则捕获组构造 HH:MM 时间字符串。
    分别对应：HH:MM/HH.MM 的时分 / HH点 / HH点MM分 / 下午HH点
    """
    if hhmm_h:
        return f"{int(hhmm_h):02d}:{int(hhmm_m or 0):02d}"
    if h_only:
        return f"{int(h_only):02d}:{int(h_only_m or 0):02d}"
    if pm_h:
        # 下午 HH 点 → 12+HH（13~23）
        h = int(pm_h) + 12
        if h >= 24:
            h = int(pm_h)
        return f"{h:02d}:00"
    return ""


def _normalize_order_text(raw_text):
    """把导入文本先修一遍再解析（2026-10-14）。

    真实场景里文本常被"二次转义"搞坏，最常见三种：
      · 整段被引号包住（从表格/CSV/聊天记录复制带来）→ 去掉外层引号
      · 换行符的反斜杠丢了，只剩一个字母 n
        （"预约地址:青龙湖二期n客户姓名，董永波先生"）→ 还原成真正的换行
      · 字段名用逗号而不是冒号（"客户姓名，董永波先生"）→ 统一成冒号
    不修的话，"客户姓名"会整段被吞进地址里，联系人永远是空的（10.7 董永波那单）。
    """
    text = (raw_text or "").replace("\r\n", "\n").strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        text = text[1:-1]
    # "…二期n客户姓名…" → "…二期\n客户姓名…"
    # 只在「中文/数字 + n + 字段名」时才动手，避免误伤正常的英文单词
    text = re.sub(
        r"(?<=[\u4e00-\u9fa5\d])[nN](?=(?:预约时间|预约项目|预约地址|客户姓名|联系人|"
        r"联系电话|金额|押金|用餐时间|收餐时间|备注)\s*[:：，,])",
        "\n", text)
    # "客户姓名，XXX" / "联系人,XXX" → "客户姓名：XXX"
    text = re.sub(r"(客户姓名|联系人)\s*[，,]\s*", r"\1：", text)
    return text


def parse_order_text(raw_text):
    """
    解析微信确认文本。
    输入示例：
        预约时间:9.11 12.00
        预约项目:
        3-4人餐 （搭建）
        预约地址:青龙湖
        联系人:刘和牛
        联系电话:15108302848
        金额:458元（餐到后付全款）
        押金:200元（餐具回收后退还）
        用餐时间:12.00
        收餐时间:22点后加收每小时50元夜间服务费
        备注:多拿1张桌子，1个椅子，10点钟搭好天幕桌椅，餐食12点左右送到。
    """
    result = {
        "raw_text": raw_text,
        "booking_date": "",
        "booking_time": "",
        "address": "",
        "contact_name": "",
        "contact_phone": "",
        "amount": 0.0,
        "deposit": 0.0,
        "meal_time": "",
        "pickup_time": "",
        "setup_time": "",      # 搭建时间（新格式「烤肉到家」独有字段，如 10.30）
        "note": "",
        "package_lines": [],   # 套餐明细行（原始文本）
        "extra_tools": {},     # 从备注解析出的额外工具需求
    }

    text = _normalize_order_text(raw_text)
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]

    current_key = None
    buffer = []
    sections = []  # [(key, value_lines)]

    for ln in lines:
        # 匹配 "字段:值" 或 "字段：值"
        # 容忍字段名前有少量多余前缀（例如"对吧预约时间:9.25 17.00"），
        # 前缀不含冒号、最多 6 个字符，避免误吞其它内容。
        # 「客户姓名」是「联系人」的同义写法（微信确认文本里两种都有）
        m = re.match(r"^[^:：]{0,6}?(预约时间|预约项目|预约地址|地址|客户姓名|联系人|联系电话|金额|押金|用餐时间|搭建时间|收餐时间|备注)\s*[:：]\s*(.*)$", ln)
        if m:
            # 保存上一个字段
            if current_key is not None:
                sections.append((current_key, buffer))
            current_key = m.group(1)
            buffer = [m.group(2)] if m.group(2) else []
        else:
            if current_key is not None:
                buffer.append(ln)
    if current_key is not None:
        sections.append((current_key, buffer))

    import datetime as _dt
    today = _dt.date.today()
    for key, value_lines in sections:
        # 末尾常有复制带来的多余引号（"备注:无"""），一并去掉
        value = " ".join(v for v in value_lines if v).strip().strip('"').strip()
        if key == "预约时间":
            # 容忍多种格式：9.11 12.00 / 9月11日12点 / 9.11号 12:00 / 9月11号下午
            # 用组合正则一次性提取日期+时间，避免日期剥离误吃时间（"9.11"与"12.00"模式相同）
            # 日期：YYYY-M-D / M.D / M-D / M月D[日号] / M.D号
            # 时间（可选，跟在日期后）：HH:MM / HH.MM / HH点[MM分] / 下午HH点
            import datetime as _dt
            today = _dt.date.today()
            # 1) 完整年月日 + 可选时间
            m = re.search(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})(?:[号日]?)?\s*(?:(\d{1,2})[:.点](\d{1,2})|(\d{1,2})\s*点(?:\s*(\d{1,2})\s*分)?|下午(\d{1,2})\s*点)?", value)
            if m and m.group(1) and len(m.group(1)) == 4:
                result["booking_date"] = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
                result["booking_time"] = _build_time(m.group(4), m.group(5), m.group(6), m.group(7), m.group(8))
            else:
                # 2) 月日 + 可选时间
                m = re.search(r"(\d{1,2})[.\-/月](\d{1,2})[号日]?\s*(?:(\d{1,2})[:.点](\d{1,2})|(\d{1,2})\s*点(?:\s*(\d{1,2})\s*分)?|下午(\d{1,2})\s*点)?", value)
                if m:
                    result["booking_date"] = f"{today.year}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
                    result["booking_time"] = _build_time(m.group(3), m.group(4), m.group(5), m.group(6), m.group(7))
                else:
                    # 3) 仅"11号"（省略月份）+ 可选时间
                    m = re.search(r"(\d{1,2})\s*号\s*(?:(\d{1,2})[:.点](\d{1,2})|(\d{1,2})\s*点)?", value)
                    if m:
                        result["booking_date"] = f"{today.year}-{today.month:02d}-{int(m.group(1)):02d}"
                        result["booking_time"] = _build_time(m.group(2), m.group(3), m.group(4), None, None)
            # 4) 中文相对日期兜底（今天/明天/后天/大后天/周X/星期X）—— 此前完全不识别，
            #    导致写「预约时间:明天12点」的订单日期与时间都落空、卡片只能显示破折号「—」
            if not result.get("booking_date"):
                _rd = _parse_relative_date(value, today)
                if _rd:
                    result["booking_date"] = _rd
                    result["booking_time"] = _extract_time(value) or result.get("booking_time", "")
        elif key == "预约项目":
            result["package_lines"] = value_lines
        elif key in ("预约地址", "地址"):
            result["address"] = value
        elif key in ("联系人", "客户姓名"):
            result["contact_name"] = value
        elif key == "联系电话":
            result["contact_phone"] = re.sub(r"[^\d\-\+\s]", "", value)
        elif key == "金额":
            result["amount"] = _parse_amount(value)
        elif key == "押金":
            result["deposit"] = _parse_amount(value)
        elif key == "用餐时间":
            result["meal_time"] = _clean_meal_time(value)
            # 新格式「烤肉到家」把日期也写在用餐时间里（如「10.25 13.00」），
            # 而该格式没有独立的「预约时间」字段 → 用这里的日期补全 booking_date/booking_time，
            # 否则订单会落到「日期未知」、排不到日历里。
            if not result["booking_date"]:
                _d = _normalize_date(value)
                if _d:
                    result["booking_date"] = _d
                    result["booking_time"] = _extract_clock_after_date(value)
        elif key == "搭建时间":
            result["setup_time"] = value
        elif key == "收餐时间":
            result["pickup_time"] = value
        elif key == "备注":
            result["note"] = value

    # 匹配套餐行（超过10人餐自动拆分：20→10+10, 18→10+8, 16→10+6 等）
    result["packages"] = []
    for line in result["package_lines"]:
        # 一行里写了多个套餐（如「10人餐+8人餐」）→ 先拆开再逐个解析。
        # 不拆的话 _match_package_line 只会取第一个数字，第二个套餐被整个丢掉
        # （后果：18 人的单只按 10 人算，搭建费少收一半——10.7 陈女士那单就是这样）
        for seg in _split_pkg_segments(line):
            info = _match_package_line(seg)
            if info:
                for split_info in _split_large_package(info):
                    result["packages"].append(split_info)

    # 从备注解析额外工具需求
    result["extra_tools"] = _parse_extra_tools(result["note"])

    # 从备注解析额外加菜需求（单点食材）
    result["extra_ingredients"] = _parse_extra_ingredients(result["note"])

    # 从备注解析换菜需求（A 换 B），用于改写备餐表
    result["dish_swaps"] = _parse_dish_swaps(result["note"])

    # ⭐ 2026-12-04：不要配菜赠品 + 换X*N（517 单）→ 排除蔬菜/水果饮料类 + 换入食材
    result["no_side_gift"] = _parse_no_side_gift(result["note"])

    return result


def _split_pkg_segments(line):
    """把一行里的多个套餐拆开，且**保留每个套餐各自的（搭建）/（不搭建）标记**。

    支持两种写法：
      · 整行共享标记：「10人餐+8人餐（搭建）」→ ['10人餐（搭建）', '8人餐（搭建）']
        （标记在行尾，视为所有套餐统一）
      · 每套餐各自标记：「10人餐搭建+3人餐不搭建」→ ['10人餐搭建', '3人餐不搭建']
        （每段自带标记，互不污染，3人餐不会再被误标成搭建）

    ⚠️ 只按「真正的并列分隔符」拆，绝不能拆：
       - '10人餐×2'      （× 后面是份数，不是第二个套餐）
       - '3-4人餐'       （- 是人数区间）
    """
    s = (line or "").strip()
    if not s:
        return []
    # 行尾的整体标记（如「10人餐+8人餐（搭建）」里的（搭建））→ 视为整行共享
    m = re.search(r"[（(]\s*(搭建|不搭建|自提|外送|不自理)\s*[）)]\s*$", s)
    shared_tag = ("（%s）" % m.group(1)) if m else ""
    body = (s[:m.start()] if m else s)
    parts = [p.strip() for p in re.split(r"[+＋，,、]+", body) if p and p.strip()]
    if len(parts) <= 1:
        # 再试空格分隔（数据里有「10人餐 6人餐」「10人餐×1 6人餐×1」）。
        # 但必须「每一段都像套餐」才拆，否则会把「10人餐 x2」的份数段拆坏。
        sp = [p.strip() for p in re.split(r"\s+", body) if p and p.strip()]
        if len(sp) > 1 and all(re.search(r"\d+\s*人", x) for x in sp):
            parts = sp
    if len(parts) <= 1:
        return [s]
    out = []
    for p in parts:
        # 段内自带标记（如「10人餐搭建」「3人餐不搭建」）→ 原样保留，互不串味；
        # 否则补上整行共享标记（若有）。不带「N人」的段（如"加菜"）原样留着。
        if re.search(r"(搭建|不搭建|自提|外送|不自理)", p):
            out.append(p)
        else:
            out.append(p + (shared_tag if shared_tag else ""))
    return out


def _match_package_line(line):
    """
    解析套餐行，如 "3-4人餐 （搭建）" / "9-10人餐 x2" / "4人餐 （不搭建）"
    返回 {raw, min, max, service_type, quantity}
    """
    line = line.strip()
    # 人数范围：优先 3-4人餐，其次单数 4人餐
    m = re.search(r"(\d+)\s*[-~至到]\s*(\d+)\s*人", line)
    if m:
        min_p, max_p = int(m.group(1)), int(m.group(2))
    else:
        m = re.search(r"(\d+)\s*人", line)
        if not m:
            return None
        min_p = max_p = int(m.group(1))

    # 份数
    q = 1
    qm = re.search(r"[x×*]\s*(\d+)", line)
    if qm:
        q = int(qm.group(1))

    # 服务类型：先判"不搭建"避免误命中"搭建"
    service = "外送"
    if "不搭建" in line or "不自理" in line:
        service = "外送"
    else:
        for kw in ["搭建", "自提", "外送"]:
            if kw in line:
                service = kw
                break

    return {
        "raw": line,
        "min_people": min_p,
        "max_people": max_p,
        "service_type": service,
        "quantity": q,
    }


def _split_large_package(info):
    """
    人数超过10的套餐自动拆分。
    规则：拆成 10人餐 + (n-10)人餐
      20人餐 → 10人餐 + 10人餐  （两个9-10人餐）
      18人餐 → 10人餐 + 8人餐   （9-10人餐 + 7-8人餐）
      16人餐 → 10人餐 + 6人餐   （9-10人餐 + 5-6人餐）
      14人餐 → 10人餐 + 4人餐   （9-10人餐 + 3-4人餐）
      13人餐 → 10人餐 + 3人餐   （9-10人餐 + 2-3人餐）
    10人餐部分对应数据库 9-10人餐套餐(min=9,max=10)。
    返回拆分后的套餐列表，不超10则原样返回单元素列表。
    """
    max_p = info["max_people"]
    qty = info["quantity"]
    if max_p <= 10:
        return [info]

    service = info["service_type"]
    raw = info["raw"]

    # 循环拆出若干个 9-10 人餐（每个覆盖 10 人），直到剩下不足 10 人；
    # 这样 >20 人也能覆盖：22人 → 10+10+2（9-10人餐×2 + 2-3人餐）
    #   30人 → 10+10+10（9-10人餐×3）
    out = []
    remaining = max_p
    while remaining > 10:
        out.append({
            "raw": f"10人餐(拆自「{raw}」)",
            "min_people": 9,
            "max_people": 10,
            "service_type": service,
            "quantity": qty,
        })
        remaining -= 10

    if remaining == 10:
        out.append({
            "raw": f"10人餐(拆自「{raw}」)",
            "min_people": 9,
            "max_people": 10,
            "service_type": service,
            "quantity": qty,
        })
    elif remaining > 0:
        # ⭐ 2026-12-04 用户定：2-3人餐(算3人)是最小档，不存在1人餐/2人餐。
        #    余数1或2时归到最小档 2-3人餐(min=2,max=3)，否则会造出库里不存在的 (1,1)/(2,2) 套餐。
        #    例：11人餐→10人餐+3人餐(不是1人餐)；12人餐→10人餐+3人餐(不是2人餐)。
        rm, rM = (2, 3) if remaining <= 2 else (remaining, remaining)
        out.append({
            "raw": f"{rM}人餐(拆自「{raw}」)",
            "min_people": rm,
            "max_people": rM,
            "service_type": service,
            "quantity": qty,
        })
    return out


# 工具简称别名（备注里常用简称 → 数据库标准名）
# 注意：只用多字别名，单字别名容易误匹配（如"桌"会匹配"天幕桌椅"）
TOOL_ALIASES = {
    "桌子": "蛋卷桌", "餐桌": "蛋卷桌", "蛋卷桌": "蛋卷桌", "桌": "蛋卷桌",
    "椅子": "椅子", "椅": "椅子",
    "天幕": "天幕", "天慕": "天幕", "棚": "天幕",
    "烤炉": "卡式炉", "炉子": "卡式炉", "卡式炉": "卡式炉",
    "烤盘": "烤盘",
    "夹子": "夹子",
    "剪刀": "剪刀",
    "燃气罐": "燃气罐", "气罐": "燃气罐", "罐气": "燃气罐",  # 2026-12-04：「送3罐气」=燃气罐×3（用户定，量词在前）
}


# 中文数字 → 阿拉伯数字（备注里常写"一套""两把"）
CHINESE_NUM_MAP = {
    "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _num_from_str(s):
    """把 '1' / '1.5' / '一' 转成数字，失败返回 None（2026-12-08 支持小数：气罐1.5个）"""
    if not s:
        return None
    if s.isdigit():
        return int(s)
    # ⭐ 2026-12-08：小数数量（1.5 个气罐）保留真值，显示层再取整
    try:
        if re.fullmatch(r"\d+\.\d+", s):
            return float(s)
    except Exception:
        pass
    return CHINESE_NUM_MAP.get(s)


def _detect_mode(seg):
    """判断备注片段是"总数"(set) 还是"增量"(add)。

    用户确认的语义（2026-09-27）：
      - "2个天幕" —— **大多数情况**：2 就是**总数**（已包含订单套餐本身给的那份）→ set
      - "多2个凳子" —— **少数情况**：在套餐基础上**再加 2** → add
    判定：命中增量词（多加/再加/加/多拿/多要/多配/多带/多备/额外/另加/追加），
    或"多"+数字（多2个、多拿1张、多送2件）→ add；否则一律按总数 set。
    """
    if re.search(r"(多加|再加|加|多拿|多要|多配|多带|多备|额外|另加|追加)", seg):
        return "add"
    # "多" 后面最多隔两个字符就出现数字 → 视为增量（覆盖"多2个""多拿1张""多送2件"）
    if re.search(r"多\S{0,2}(\d+|[一二两三四五六七八九十])", seg):
        return "add"
    # ⭐ 2026-12-04 用户定（规则此前就有、此处补齐实现）：「送/赠送 + 数量」= 额外加(add)，
    #    "送一个夹子"=在套餐基础上加1把；"一个夹子"(无送)才是总数限制(set)。
    #    ⚠️ 必须排除物流语义：送餐/送到/送达/送回/送上门/送滴滴/送地址/送游客中心 一律不算增补。
    if not re.search(r"送(餐|到|达|回|上门|滴滴|地址|游客|过去|过来)", seg):
        if re.search(r"(送|赠送)\S{0,3}(\d+|[一二两三四五六七八九十])", seg):
            return "add"
    return "set"


def _parse_extra_tools(note):
    """
    从备注解析额外工具需求，支持：
      - 阿拉伯数字："多拿1张桌子，1个椅子"
      - 中文数字："配一套卡式炉"
      - 加号分隔："配一套新卡式炉+烤盘"
      - 连续紧凑写法："1天幕2桌子9椅子"（数字紧贴各自物品，互不串味）
    返回 {工具名: {"qty": 数量, "mode": "set"|"add"}}
      mode="set" → 覆盖（总数=qty）；mode="add" → 增量（套餐基础上 +qty）
    """
    if not note:
        return {}
    # ⚠️ 2026-11-13 修：段首/分隔符后的"+"表示"在套餐基础上再加"（"+2把椅子"=加2把），
    # 但下面按"+"切分会把这个语义丢掉、误判成"总数2把"（3-4人餐本配4把，反被改成2把）。
    # 这里先把"段首的+"换成"加"字，让 _detect_mode 正确识别为 add；"2桌子+3椅子"这种
    # 夹在两件物品中间的"+"仍是分隔符（前面不是分隔符/开头），不受影响。
    note = re.sub(r"(^|[，,。；;、\s])\+", r"\1加", note)
    # ⭐ 2026-11-27（457 雪女士「+5椅子+1桌子」第二个+被当分隔符→桌子变总数1）：
    #    段首带「加」（原「+」）的连续串，其后所有「+」也沿用 add 语义（+5椅子+1桌子 = 加5椅、加1桌）。
    #    做法：把「加…」段内紧跟的 + 也换成「加_」标记，切段后让 _detect_mode 认成 add。
    #    不影响「2桌子+3椅子」这种段首无加号的总数写法。
    note = re.sub(r"(加[^，,。；;]*?)\+(\s*\d)", r"\1加\2", note)
    # 拆分成段：按 + ，,。；;、 空格 切分
    segments = re.split(r"[+，,。；;、\s]+", note)
    # 过滤时间相关段（含"X点"的不是工具数量需求）
    segments = [s for s in segments if not re.search(r"\d+\s*点", s)]

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT name FROM tools")
        known_tools = [r["name"] for r in cur.fetchall()]
    # (匹配名, 标准名) 列表，按匹配名长度降序，避免"桌"误匹配"蛋卷桌"
    pairs = list(TOOL_ALIASES.items())
    for t in known_tools:
        if t not in [s for _, s in pairs]:
            pairs.append((t, t))
    pairs.sort(key=lambda x: len(x[0]), reverse=True)

    QUANT = "[张个把条只套份台]"
    # ⭐ 2026-12-08（唐女士525「气罐1.5个」）：数量正则支持小数（1.5→1.5），
    #    旧版 \d+ 只取整数把 1.5 读成 1、连「气罐2个」也被量词规则吞成 1。
    #    小数保留在真相源（成本按1.5罐算），备餐表显示层再向上取整（见 calculator 合并视图）。
    num_re = re.compile(r"(\d+(?:\.\d+)?|[一二两三四五六七八九十]+)")
    result = {}
    for seg in segments:
        # ⭐ 2026-11-27（457 雪女士「不要天幕」仍配天幕）：段首否定词优先拦截。
        #    旧版无数字分支的「(配|带|拿|加|备|要)」会把「不(要)天幕」命中成"要1顶"，
        #    凭空加装备。现在「不要/不用/无需/取消/去掉/没有 X」→ X 设为 0(set)，跳过该段后续匹配。
        neg = re.match(r"^(?:不要了|不要|不用|无需|取消|去掉|不配|不搭|没有|无)\s*(.+)$", seg)
        if neg:
            body = neg.group(1)
            hit = False
            for name, std in pairs:
                if name and name in body:
                    result[std] = {"qty": 0, "mode": "set"}
                    hit = True
            if hit:
                continue
        events = []
        for m in num_re.finditer(seg):
            events.append((m.start(), 'num', _num_from_str(m.group(1)), m.end()))
        tool_spans = []                              # 已匹配工具的区间，用于去重
        for name, std in pairs:                      # pairs 已按别名长度降序
            for m in re.finditer(re.escape(name), seg):
                s, e = m.start(), m.end()
                # ⭐ 2026-12-04：「桌布/一次性桌布」是耗材(食材表)，不是蛋卷桌——单字别名"桌"落在"桌布"里要跳过
                if name == "桌" and seg[max(0, s - 1):e + 1].find("桌布") >= 0:
                    continue
                # 同一位置的长短别名只算一次（"椅子"命中后，单字"椅"不再重复计入；
                # 否则第二个匹配会走"加…椅 默认1"分支，把已算出的 2 把覆盖成 1 把）
                if any(ts <= s and e <= te for ts, te, _ in tool_spans):
                    continue
                tool_spans.append((s, e, std))
                events.append((s, 'tool', (name, std), e))
        events.sort(key=lambda e: e[0])
        # ⭐ 2026-12-08（唐女士525「气罐1.5个」）：工具在【数字前】的写法（气罐1.5个/椅子3把）
        #    旧逻辑只认「数字在前」（1.5个气罐），工具在前时 num 事件在 tool 之后、无人消费 → 落到默认1，
        #    于是「气罐1.5个」「气罐2个」都变 1。这里预扫每个工具后面紧跟的「数字+量词」，记为 after_qty，
        #    处理 tool 事件时优先用它；并在 num 事件里跳过已被消费的位置。
        after_qty = {}
        for name, std in pairs:
            for m in re.finditer(re.escape(name), seg):
                tail = seg[m.end():]
                am = re.match(r"\s*(\d+(?:\.\d+)?)\s*" + QUANT + r"?", tail)
                if not am:
                    continue
                # ⚠️ 若「工具+数字」后面还跟着别的工具名（2桌子3椅子 / 1天幕2桌子），
                #    这个数字属于下一条（数字在前写法），不能算到当前工具头上——否则串味。
                rest = tail[am.end():]
                if any(rn and rn in rest for rn, _ in pairs):
                    continue
                # ⚠️ 若工具【紧前面】已有数字（4气罐18套 / 2套卡式炉），是"数字在前"写法，
                #    数量由前面的 num 事件消费；after_qty 不能再拿后面的数字覆盖（517单曾把4气罐变18）。
                before = seg[:m.start()]
                if re.search(r"(\d+(?:\.\d+)?)\s*" + QUANT + r"?\s*$", before):
                    continue
                after_qty[(m.start(), m.end())] = _num_from_str(am.group(1))
        num = None
        ptr = 0                      # 上一个事件结束位置
        for pos, typ, val, end in events:
            if typ == 'num':
                # ⚠️ 不在此处排除「被 after_qty 消费」的数字：它会先设 num，但下一个 tool 事件
                #    要么走 after_qty 分支（此时 num 被重置）、要么本就是「数字在前」的正常写法。
                #    实测「气罐1.5个」「2桌3椅」均正确，未串味。
                num = val
                ptr = max(ptr, end)  # 前进到数字结束位置，避免多位数字(如"10")残留到 gap 里
            elif typ == 'tool':
                name, std = val
                gap = seg[ptr:pos]
                # 工具后紧跟数字（气罐1.5个）→ 用这个数作数量，且它属于当前工具
                aq = after_qty.get((pos, end))
                if aq is not None:
                    mode = _detect_mode(seg)
                    if mode == 'add' and std in result:
                        result[std]["qty"] += aq
                    else:
                        result[std] = {"qty": aq, "mode": mode}
                    num = None
                elif num is not None:
                    # 数字与物品之间只允许量词/空白；夹了其他字（如未识别物品）→ 丢弃该数字防串味
                    if re.fullmatch(r"\s*" + QUANT + r"?\s*", gap):
                        mode = _detect_mode(seg)
                        if mode == 'add' and std in result:
                            result[std]["qty"] += num
                        else:
                            result[std] = {"qty": num, "mode": mode}
                        num = None
                    else:
                        num = None
                else:
                    # 无数字但有"配/带/拿/加/备/要+物品" → 默认1
                    if re.search(r"(配|带|拿|加|备|要)\S{0,3}?" + re.escape(name), seg):
                        result[std] = {"qty": 1, "mode": _detect_mode(seg)}
            ptr = max(ptr, end)
    return result


def _parse_extra_ingredients(note):
    """从备注解析额外加菜需求，返回 [{name, qty, mode}]。

    支持写法：
      - 加一份牛骰子 / 一份薄裙 / 加2份薄裙 / 薄裙2份 / 五花肉2份
      - 加肥牛（无份数默认 1）/ 加薄荷牛肉
      - 松板各一份（单项带"各X份"）
      - 加肥牛 拌牛肉 五花 松板各一份（"各一份"套到整张清单，每项都来一份）

    ⚠️ 数量必须紧跟量词（份/盘/个…）：避免把"五花肉"里的"五"误读成 5 份。
    换菜（A换B）交给 _parse_dish_swaps，这里跳过。
    """
    if not note:
        return []
    # 纯菜名判定：1-6 个汉字，且不含口语闲文（避免"客户说好吃"被误收）
    _FORBID = ("说", "好", "喜", "谢", "您", "我", "他", "这", "那", "就", "是", "的", "了",
               "吗", "呢", "吧", "具体", "客户", "电话", "地址", "备注", "时间", "准备",
               "打包", "需要", "拿", "带", "配", "吃", "要", "无", "没有")

    def _is_pure_dish(nm):
        if not nm:
            return False
        if not re.fullmatch(r"[\u4e00-\u9fa5]{1,6}", nm):
            return False
        if any(f in nm for f in _FORBID):
            return False
        return True

    # 工具/耗材真名（提前跳过整段，避免"需要卡式炉和夹子剪子"被当加菜）
    # ⚠️ 不含单字"盘/夹/刷/剪"——它们是"一盘肥牛"的量词，不能当工具排除
    TOOL_NAME_KW = ["卡式炉", "烤盘", "桌子", "椅子", "天幕", "炉", "燃气", "气罐",
                    "餐具", "纸巾", "桌布", "垃圾", "一次性", "打包", "餐盒",
                    "筷", "勺", "纸杯", "围裙"]
    NUM = r"(\d+|[一二两三四五六七八九十]+)"
    QUANT = r"(?:份|盘|个|把|只|条|块|串|袋|瓶|盒|张)"  # 2026-12-04 加"张"：送两张一次性桌布
    RE0 = re.compile(r"^" + NUM + r"\s*" + QUANT + r"\s*([\u4e00-\u9fa5]+)$")                       # 一份薄裙 / 五份肥牛
    RE1 = re.compile(r"^(?:多加|加|再加)\s*" + NUM + r"\s*" + QUANT + r"\s*([\u4e00-\u9fa5]+)$")     # 加一份牛骰子
    RE2 = re.compile(r"^([\u4e00-\u9fa5]+?)\s*" + NUM + r"\s*份$")                                  # 薄裙2份 / 五花肉2份
    RE3 = re.compile(r"^(?:多加|加|再加)\s*([\u4e00-\u9fa5]+?)\s*" + NUM + r"\s*" + QUANT + r"$")     # 加肥牛1份
    REB = re.compile(r"^(?:加|多加|再加|需要|要)?\s*([\u4e00-\u9fa5]+?)各\s*" + NUM + r"\s*份\s*$")    # 松板各一份
    REC = re.compile(r"^(?:多加|加|再加)\s*([\u4e00-\u9fa5]+)$")                                    # 加肥牛 / 加薄荷牛肉

    results = []
    # 集体份数："各一份"套到整张清单（"加肥牛 拌牛肉 五花 松板各一份"）
    collective_q = None
    m = re.search(r"各\s*" + NUM + r"\s*份", note)
    if m:
        collective_q = _num_from_str(m.group(1))

    # 先按「句/分号」切分子句：一条备注里「加/各X份/多X」只作用于它所在的那个子句，
    # 不会串到别的子句（避免 "加A、B；C换D" 把 C 也当加菜）。
    # 子句级增量判定：子句含「加/多加/再加」或「各X份」或「多+数字」→ 整句食材都按 add（增量）。
    # 对应客户写法 "加4份沙葱小香猪、1份五花、3份梅花…"：加一次，后面并列项全部加。
    # 修复前只有紧跟"加"的第一项判 add，其余被默认成 set（基础配方里有的菜数字没变看不出，
    # 没有的菜如备注加的生菜直接被丢）——王睿先生单(367)即此坑。
    clauses = re.split(r"[。；;]+", note)
    for clause in clauses:
        clause_add = bool(
            re.search(r"(多加|再加|加\s*\d|加\s*[\u4e00-\u9fa5])", clause)
            or re.search(r"各\s*\d+\s*份", clause)
            or re.search(r"多\S{0,2}(\d+|[一二两三四五六七八九十])", clause)
        )
        # 子句内按加号/逗号/顿号/空格切分
        segments = re.split(r"[+，,、\s]+", clause)
        # 过滤时间相关段（含"X点""X点钟"等时间表达，非食材需求）
        segments = [s for s in segments if not re.search(r"\d+\s*点", s)]

        for seg in segments:
            # 「X换Y」是换菜（dish_swaps 已经在管），不是加菜——别把它当加菜算进成本。
            if re.search(r".+换.+", seg):
                continue
            # 工具/耗材整段跳过（交由 _parse_extra_tools 处理）
            # ⭐ 2026-12-04 例外：「送/赠送 + 数量 + 桌布」是耗材加项（用户定"一次性桌布就是桌布"），
            #    不跳过、放到下方赠送分支按 add 计入食材（归一到食材表"一次性桌布"）。
            _tablecloth_supply = bool(re.match(r"^(?:多送|赠送|送)\s*" + NUM + r"\s*(?:张|个|份)?\s*(?:一次性)?桌布$", seg))
            if any(kw in seg for kw in TOOL_NAME_KW) and not _tablecloth_supply:
                continue
            # ⭐ 赠送菜（2026-11-15 修，398 吕女士「送五花和松板」引出）：
            #   「送/赠送/多送 + 菜品」是免费送给客户、但**仍要备货**的菜，按加菜(add)计入备餐与成本。
            #   ⚠️「送餐/送到/送回/送上门/送滴滴/送游客中心」是物流语义，绝不能当菜；
            #      装备耗材（送3罐气、送两张一次性桌布、送一个夹子）交由 extra_tools，不在这里收。
            gm = re.match(r"^(?:多送|赠送|送)\s*(.+)$", seg)
            if gm:
                rest = gm.group(1).strip()
                if not rest or any(k in rest for k in ("餐", "到", "回", "上门", "滴滴", "游客",
                                                       "货", "地址", "位置")):
                    continue
                # 「和」连接两样菜：送五花和松板 → 五花 + 松板。
                # 仅当「和」两边都是 ≥2 字的菜名才拆，避免把「和牛」这类菜名切坏。
                if re.match(r"^[\u4e00-\u9fa5]{2,}和[\u4e00-\u9fa5]{2,}", rest):
                    parts = re.split(r"和", rest)
                else:
                    parts = re.split(r"[、,，+]", rest)
                for gp in parts:
                    gp = gp.strip()
                    if not gp:
                        continue
                    mm = RE0.match(gp)          # 送2份五花 / 送一个五花肉：带数量词
                    if mm:
                        gname, gn = mm.group(2), _num_from_str(mm.group(1))
                    else:
                        # ⭐ 2026-12-04（509 苏女士「送2五花肉」）：数字直接跟菜名、省了量词。
                        #    「送2五花肉」= 五花肉×2；没有量词也要认，否则整段丢失。
                        #   ⚠️ 只认阿拉伯数字：「送五花肉」的"五"是菜名开头不是数量5，必须走下面的无数字分支=1份。
                        mm2 = re.match(r"^(\d+)([\u4e00-\u9fa5]{2,})$", gp)
                        if mm2:
                            gname, gn = mm2.group(2), _num_from_str(mm2.group(1))
                        else:
                            gname, gn = gp, 1
                    gname = re.sub(r"^(?:个|份|盘|把|只|条|块|串|袋|瓶|盒)+", "", gname).strip()
                    if not _is_pure_dish(gname):
                        continue
                    # ⭐ 2026-12-04 用户定：「一次性桌布就是桌布」=食材耗材，备注"送两张一次性桌布"要按 add 计入。
                    #    桌布从排除词里放行（仅完整"桌布/一次性桌布"），其他工具/餐具仍排除。
                    if gname in ("桌布", "一次性桌布"):
                        gname = "一次性桌布"   # 归一到食材表真名（id49）
                        results.append({"name": gname, "qty": gn or 1, "mode": "add"})
                        continue
                    if any(kw in gname for kw in ("夹", "剪", "炉", "盘", "罐", "桌", "椅", "天幕",
                                                  "餐具", "筷", "勺", "杯", "纸巾", "桌布", "气")):
                        continue
                    results.append({"name": gname, "qty": gn or 1, "mode": "add"})
                continue
            mode = _detect_mode(seg)
            # ⚠️ 集体份数「各X份」或子句含增量词(加/多加/再加/多X) → 整句都按「增量(add)」。
            # 吴先生单(372)「各一份」四项都加；王睿先生单(367)「加4份A、1份B、3份C…」整条都加。
            if collective_q or clause_add:
                mode = "add"
            name = None
            n = None
            explicit = False
            for rx, gname, gnum in ((RE0, 2, 1), (RE1, 2, 1), (RE2, 1, 2), (RE3, 1, 2), (REB, 1, 2)):
                mm = rx.match(seg)
                if mm:
                    name = mm.group(gname)
                    n = _num_from_str(mm.group(gnum))
                    explicit = True
                    break
            if name is None:
                mm = REC.match(seg)
                if mm and _is_pure_dish(mm.group(1)):
                    name = mm.group(1)
                    n = 1
            if name is None and collective_q:
                nm = re.sub(r"^(多加|加|再加|需要|要|配|带|拿|多|再)\s*", "", seg).strip()
                if _is_pure_dish(nm):
                    name = nm
                    n = collective_q
            if name is None:
                continue
            # 集体份数覆盖未显式写份数的项
            if collective_q and not explicit:
                n = collective_q
            # 清理："各"残留、前缀动词/量词（"个薄荷牛肉"→"薄荷牛肉"、"奶香牛骰子"→"牛骰子"）
            name = re.sub(r"各+$", "", name).strip()
            name = re.sub(
                r"^(多加|加|再加|配|带|拿|新|特选|精选|奶香|原切|薄荷拌|爆汁|麻辣|葱香|蒜香|"
                r"南美|沙葱|安格斯|谷饲|好|的|个|份|盘|把|只|条|块|串|袋|瓶|盒)+", "", name).strip()
            # 排除工具/耗材类（二次保险）
            tool_keywords = ["卡式炉", "烤盘", "桌子", "椅子", "天幕", "炉", "盘", "夹", "刷", "剪", "燃气", "气罐",
                             "餐具", "具", "纸巾", "桌布", "垃圾", "一次性", "打包", "餐盒", "筷", "勺", "纸杯", "围裙"]
            if any(kw in name for kw in tool_keywords):
                continue
            # 排除物流/日期类闲文
            logistics_kw = ["号", "单子", "订单", "滴滴", "打包", "提前", "准备", "位置", "风景", "看湖"]
            if any(kw in name for kw in logistics_kw):
                continue
            # 排除纯数量/无意义词
            if not name or len(name) < 2 or name in ("一份", "两份", "无", "没有", "地址", "时间"):
                continue
            if n:
                results.append({"name": name, "qty": n, "mode": mode})
    return results


def _clean_swap_name(s):
    """清理换菜里识别出的菜名（去掉标点、数量词、多余动词）

    ⚠️ 必须清掉「数字+份」量词前缀/后缀：备注写"两份五花肉换一份肥牛"，
    若只剥到"份"字而留着"两份/一份"，菜名会变成"两份五花肉""一份肥牛"，
    匹配不到库里的"五花肉""肥牛"，备餐表的换菜就失效了。"""
    if not s:
        return ''
    s = s.strip()
    # 量词前缀：两份/三份/一份/两/2份 等（"两份五花肉"→"五花肉"）
    s = re.sub(r"^[一二三四五六七八九十两\d]+\s*份", "", s)
    s = re.sub(r"^(?:成|为|上|的|要|来|个|份|盘)", "", s)
    # 量词后缀：五花肉一份 → 五花肉；馒头×2 → 馒头（2026-11-20 补乘号）
    s = re.sub(r"[一二三四五六七八九十两\d]+\s*份$", "", s)
    s = re.sub(r"(?:一份|两份|二份|三份|1份|2份|3份|\d+份)$", "", s)
    s = re.sub(r"[×xX＊*]\s*[一二三四五六七八九十两\d]+\s*$", "", s)
    # 量词前缀：×2馒头 → 馒头（数量在前写法兜底）
    s = re.sub(r"^\s*[×xX＊*]\s*[一二三四五六七八九十两\d]+", "", s)
    s = re.sub(r"[，,。;；、：:\s]+$", "", s)
    return s.strip()


def _parse_qty_prefix(name):
    """从 '两份五花肉' / '五花肉三份' / '馒头×2' 提取 (份数, 清理后菜名)；无数量词返回 (None, name)。

    ⭐ 2026-11-20 修（421 梁祝先生「馒头×2换生菜×2」引出）：录单习惯也用**乘号**写份数
    （× / x / X / ＊ / *），旧版只认「份」→「馒头×2」整串被当菜名（数量None）、
    「生菜×2」当换入 1 份 → 馒头没扣、生菜只加1份。现把乘号当数量词识别，
    与「N份」等价：名称在前（馒头×2）和数量在前（×2馒头）都支持。
    """
    if not name:
        return None, ''
    _N = r"([一二三四五六七八九十两\d]+)"
    # ①「份」写法：量词在数量后 —— 两份五花肉 / 五花肉三份
    m = re.match(r"^\s*" + _N + r"\s*份\s*(.+)$", name)
    if m:
        return _num_from_str(m.group(1)), m.group(2).strip()
    m2 = re.match(r"^\s*(.+?)\s*" + _N + r"\s*份\s*$", name)
    if m2:
        return _num_from_str(m2.group(2)), m2.group(1).strip()
    # ②「乘号」写法：量词在数量**前** —— 馒头×2（最常见）/ ×2馒头（数量在前兜底）
    m3 = re.match(r"^\s*(.+?)\s*[×xX＊*]\s*" + _N + r"\s*$", name)
    if m3:
        return _num_from_str(m3.group(2)), m3.group(1).strip()
    m4 = re.match(r"^\s*[×xX＊*]\s*" + _N + r"\s*(.+)$", name)
    if m4:
        return _num_from_str(m4.group(1)), m4.group(2).strip()
    return None, name.strip()


def _expand_generic_dish(name):
    """⭐ 2026-11-27（465 龚姐「禽类食材换…」）：笼统品类词展开为菜单里所有对应菜。
    目前只支持「禽类/鸡肉类/家禽/鸡肉」→ 所有鸡肉类（与 calculator._subcategorize_meat 同口径：
    名字含 鸡/掌中宝/脚筋/郡肝）。返回菜名列表；非笼统词返回 None。
    ⚠️ 只展开"整段就是品类词"的情况，避免把"鸡尖"这类具体菜误展开。
    """
    key = str(name or "").strip()
    if key not in ("禽类", "禽类食材", "鸡肉类", "鸡肉", "家禽", "所有禽类", "全部禽类", "鸡类"):
        return None
    with get_db() as conn:
        rows = conn.execute("SELECT name FROM ingredients").fetchall()
    poultry = [r["name"] for r in rows
               if any(k in (r["name"] or "") for k in ("鸡", "掌中宝", "脚筋", "郡肝"))]
    return poultry or None


def _parse_no_side_gift(note):
    """⭐ 2026-12-04（517 李女士 15人餐）：「不要配菜赠品，换薄裙*1、肥牛*2…」
    用户定义：「不要配菜赠品」= 不要【时令配菜(vegetable蔬菜类)】+【赠品项(drink水果/饮料)】这两类所有菜，
    然后换成后面「换X*N」列出的食材。
    ⭐ 2026-12-08 扩展「不要禽类/鸡类/鸡肉」= 不要鸡肉整个类目（6道：麻辣鸡尖/葱香小郡肝/蒜香鸡腿肉/
    秘制掌中宝/麻辣鸡脚筋/奥尔良鸡翅根），用 excluded_names 按菜名排除（数据库 category 是 meat 未细分，
    不能按 category 排除，否则牛肉猪肉也被去掉）。用户原话「禽类、鸡类都是指鸡肉那一整个类目」。
    ⭐ 2026-12-08 扩展「不要赠品」= 只不要 drink 类（应季水果+饮料一瓶），用户明确「赠品是菜单一个含饮料水果的类目」。
    注意与「不要配菜赠品」区分：后者=蔬菜+赠品两类都不要；单说「不要赠品」只去 drink、不动蔬菜。
    返回 {"excluded_categories":[...], "excluded_names":[...], "add_items":[...], "hit":True} 或 None。
    """
    if not note:
        return None
    # ⭐ 2026-12-08：不要禽类/鸡类 → 整类排除鸡肉。可与「不要配菜赠品」共存。
    excluded_names = []
    poultry_hit = False
    for kw in ("不要禽类", "不要鸡类", "不要鸡肉", "不要家禽", "不要鸡肉类", "不要所有禽类"):
        if kw in note:
            poultry_hit = True
            break
    if poultry_hit:
        excluded_names = _expand_generic_dish("禽类") or []

    # ⭐ 2026-12-08：不要赠品 → 只排除 drink 类（赠品=饮料水果这个类目，与蔬菜无关）
    side_gift_hit = ("不要配菜赠品" in note or "不要配菜" in note)
    gift_only_hit = any(kw in note for kw in ("不要赠品", "不要水果", "不要饮料", "不要赠品饮料"))
    if not side_gift_hit and not gift_only_hit and not poultry_hit:
        return None
    # 确认是否含"换X*N"清单
    m = re.search(r"换\s*(.+)$", note)
    # 配菜赠品=蔬菜+饮料水果两类；单说不要赠品=只 drink 类；两者并存时取并集（仍是两类）
    if side_gift_hit:
        cats = ["vegetable", "drink"]
    elif gift_only_hit:
        cats = ["drink"]
    else:
        cats = []
    if not m:
        return {"excluded_categories": cats, "excluded_names": excluded_names, "add_items": [], "hit": True}
    tail = m.group(1)
    # 「薄裙*1、肥牛*2、牛骰子*1、拌牛肉*2」→ 按顿号/逗号拆，每项 名称*份数
    items = []
    for part in re.split(r"[、,，]+", tail):
        part = part.strip()
        if not part:
            continue
        pm = re.match(r"^([\u4e00-\u9fa5]+)\s*\*\s*(\d+)$", part)
        if pm:
            items.append({"name": pm.group(1), "qty": int(pm.group(2)), "mode": "add"})
        else:
            # 没写*N的按1份（无量词写法）
            pn = re.match(r"^([\u4e00-\u9fa5]{2,})$", part)
            if pn:
                items.append({"name": pn.group(1), "qty": 1, "mode": "add"})
    return {"excluded_categories": cats, "excluded_names": excluded_names, "add_items": items, "hit": True}


def _parse_dish_swaps(note):
    """从备注解析"换菜"需求：把某道菜换成另一道菜，并保留写的"份数"。

    支持写法：
      - 鸡尖换翅根 / 麻辣鸡尖换成奥尔良鸡翅根 / 把鸡尖替换成翅根
      - 两份五花肉换一份肥牛  →  {froms:[[五花肉,2]], to:肥牛, to_qty:1, explicit:True}
      - 松板肉、梅花肉换一份肥牛 → 多from：{froms:[[松板肉,1],[梅花肉,1]], to:肥牛, to_qty:1}
      - 不要鸡尖，换翅根（"不要X" + "换Y" 跨句搭配）
    返回 [{from(展示串), to, froms:[[名,份数|None]], to_qty, explicit}]
    （份数 None 表示"全部/未写明"；explicit=True 表示备注里写了数量词）
    """
    if not note:
        return []
    swaps = []
    pending_src = None  # 上一段"不要X"暂存的 X
    # 按句子切分（不要按顿号，否则"松板肉、梅花肉"会被拆散）
    sentences = re.split(r"[；;，,。\n]+", note)

    for sent in sentences:
        sent = (sent or "").strip()
        if not sent:
            continue
        m = re.search(r"(.+?)(?:换成|换为|替换成|替换|改成|改为|换)\s*(.+)$", sent)
        if not m:
            # 没出现"换"字：可能只是"不要X"，暂存
            mno = re.match(r"^(?:不要了|不要|去掉|不加|没有|无)\s*(.+)$", sent)
            if mno:
                pending_src = _clean_swap_name(mno.group(1))
            continue

        left, right = m.group(1).strip(), m.group(2).strip()
        # ⭐ 备注常用空格分隔两件事（398「送五花和松板 鸡尖换蔬菜」）：
        #    换菜的 from 只取紧邻「换」字的最后一段，前面是赠送/装备子句，交给各自解析器。
        #    否则会把「送五花和松板 鸡尖」整段当成换出项，换菜与加菜一起失效。
        #    并列 from 仍按顿号/逗号（原口径），空格不用于并列。
        if re.search(r"\s", left):
            left = re.split(r"\s+", left)[-1]
        # 去掉"不要/把"等前缀
        left = re.sub(r"^(?:不要了|不要|去掉|不加|没有|无|把)\s*", "", left).strip()
        if not left and pending_src:
            left = pending_src
            pending_src = None

        # 解析 from 列表（顿号/逗号分隔多个）
        froms = []
        explicit = False
        for fp in re.split(r"[、,，]", left):
            fp = fp.strip()
            if not fp:
                continue
            q, nm = _parse_qty_prefix(fp)
            nm = _clean_swap_name(nm)
            if q is not None:
                explicit = True
            # ⭐ 2026-11-27（465 龚姐「禽类食材换…」）：笼统品类词展开为菜单里所有对应菜
            expanded = _expand_generic_dish(nm)
            if expanded:
                for x in expanded:
                    froms.append([x, None])   # 整类换出=每道全换
            elif nm:
                froms.append([nm, q])

        # ⭐ 2026-11-27（465 龚姐）：多个换入「肥牛×2、梅花肉×1」——按顿号/和拆分。
        #    每个 to 生成一条独立 swap（共用同一批 froms），calculator 现有"换出后 total<=0
        #    就跳过"的逻辑天然防重复扣减，换入各自加自己的份数，无需改计算层。
        # ⚠️ 括号内的顿号是"举例说明"不是并列换入（210「牛肉（薄裙、牛骰子）」），
        #    先把括号内容整体保护起来再拆，避免把它拆成两个换入误伤。
        def _protect_paren(text):
            holes = []
            def _stash(m):
                holes.append(m.group(0))
                return "\x00%d\x00" % (len(holes)-1)
            return re.sub(r"[（(][^）)]*[）)]", _stash, text), holes
        right_prot, holes = _protect_paren(right)
        tos = []
        for rp in re.split(r"[、,，]|和", right_prot):
            rp = rp.strip()
            if not rp:
                continue
            for i, h in enumerate(holes):
                rp = rp.replace("\x00%d\x00" % i, h)
            q, nm = _parse_qty_prefix(rp)
            nm = _clean_swap_name(nm)
            if nm:
                tos.append((q, nm))
        if not froms or not tos:
            continue
        for to_qty0, to_name in tos:
            to_qty = to_qty0 or 1
            if to_qty0 is not None:
                explicit = True
            # 去重
            key = (tuple((f[0], f[1]) for f in froms), to_name, to_qty)
            if any((tuple((f[0], f[1]) for f in s["froms"]), s["to"], s["to_qty"]) == key for s in swaps):
                continue
            swaps.append({
                "from": "、".join(f[0] for f in froms),
                "to": to_name,
                "froms": froms,
                "to_qty": to_qty,
                "explicit": explicit,
            })
    return swaps


# 俗称别名（备注/菜单里孙常用俗称代指，库里是标准名）。
# 例：三月瓜 = 库里"厚切西葫芦"。匹配时先把俗称翻译成标准名再查库。
# 孙爱用俗称，后续遇到同类情况（如"XX瓜"代指某菜）直接在此追加一行即可。
COLLOQUIAL_ALIASES = {
    '三月瓜': '厚切西葫芦',
    '西葫芦': '厚切西葫芦',  # 备注写"西葫芦"也统一到标准名（LIKE 已能命中，这里显式兜底）
    # ⭐ 2026-11-20：菜单名「1.25L可乐雪碧任选」改为「饮料一瓶」后，备注仍常写可乐/雪碧/饮料，
    #    统一翻译成新标准名，避免客户备注"加2瓶可乐"匹配不到（改名前的模糊命中会失效）。
    '可乐': '饮料一瓶', '雪碧': '饮料一瓶', '饮料': '饮料一瓶',
    '1.25L可乐雪碧任选': '饮料一瓶', '饮料(2L)': '饮料一瓶',
}


def match_extra_ingredients_to_db(extra_ings):
    """把备注解析出的加菜需求匹配到数据库 ingredients 表。
    模糊匹配：备注"牛骰子" → 数据库"奶香牛骰子"。
    返回 [{matched_id, matched_name, unit, qty(份数), per_package(每份克数), total(总克数)}]
    """
    if not extra_ings:
        return []
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, name, unit, stock, threshold, category FROM ingredients")
        all_ings = [dict(r) for r in cur.fetchall()]
        # 查每个食材在 package_ingredients 里的典型 per_package（取最常见的）
        cur.execute("""
            SELECT ingredient_id, per_package, COUNT(*) as cnt
            FROM package_ingredients
            GROUP BY ingredient_id, per_package
            ORDER BY ingredient_id, cnt DESC
        """)
        typical_per_pkg = {}  # ingredient_id → per_package
        for r in cur.fetchall():
            if r["ingredient_id"] not in typical_per_pkg:
                typical_per_pkg[r["ingredient_id"]] = r["per_package"]

    results = []
    for ei in extra_ings:
        name = COLLOQUIAL_ALIASES.get(ei["name"], ei["name"])
        qty = ei["qty"]
        mode = ei.get("mode", "add")
        matched = None
        # 1. 精确匹配
        for ing in all_ings:
            if ing["name"] == name:
                matched = ing
                break
        # 2. 包含匹配：备注名是食材名的一部分，或食材名包含备注名
        if not matched:
            for ing in all_ings:
                if name in ing["name"] or ing["name"] in name:
                    matched = ing
                    break
        # 3. 去连接字后再比：库里叫"薄荷拌牛肉"、备注写"薄荷牛肉"，中间多个"拌"就匹配不上，
        #    导致加菜成本直接漏掉（肖先森那单就是这样）
        if not matched:
            _strip = lambda s: re.sub(r"[拌的\s]", "", s or "")
            n2 = _strip(name)
            if n2:
                for ing in all_ings:
                    i2 = _strip(ing["name"])
                    if n2 == i2 or (n2 and i2 and (n2 in i2 or i2 in n2)):
                        matched = ing
                        break
        if matched:
            # 每份克数：优先用套餐里的典型 per_package，否则默认 150g（肉类）/200g（蔬菜）
            per_pkg = typical_per_pkg.get(matched["id"])
            if not per_pkg:
                cat = matched["category"] or "other"
                unit = matched["unit"] or ""
                if unit == "g":
                    per_pkg = 150 if cat in ("meat", "beef", "pork", "chicken") else 200
                else:
                    per_pkg = 1
            total = per_pkg * qty
            results.append({
                "matched_id": matched["id"],
                "matched_name": matched["name"],
                "unit": matched["unit"],
                "stock": matched["stock"],
                "threshold": matched["threshold"],
                "category": matched["category"],
                "qty": qty,
                "per_package": per_pkg,
                "total": round(total, 2),
                "mode": mode,
            })
        else:
            results.append({
                "matched_id": None,
                "matched_name": None,
                "unit": "份",
                "qty": qty,
                "per_package": 1,
                "total": qty,
                "raw_name": name,
                "mode": mode,
            })
    return results


def match_packages_in_db(parsed_packages):
    """
    将解析出的套餐行与数据库 packages 表匹配。
    返回 [{package_id, name, people, quantity, service_type}, ...]
    """
    matched = []
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM packages")
        all_pkgs = [dict(r) for r in cur.fetchall()]

    for pk in parsed_packages:
        # 在数据库找人数范围匹配的套餐
        found = None
        for p in all_pkgs:
            if pk["min_people"] == p["min_people"] and pk["max_people"] == p["max_people"]:
                found = p
                break
        if not found:
            # 放宽：落入某套餐范围
            for p in all_pkgs:
                if p["min_people"] <= pk["max_people"] and pk["max_people"] <= p["max_people"]:
                    found = p
                    break
        matched.append({
            "package_id": found["id"] if found else None,
            "name": found["name"] if found else f"{pk['min_people']}-{pk['max_people']}人餐(未配置)",
            "people": pk["max_people"],   # 取最大人数
            "quantity": pk["quantity"],
            "service_type": pk["service_type"],
            "raw": pk["raw"],
        })
    return matched


if __name__ == "__main__":
    sample = """预约时间:9.11 12.00
预约项目:
3-4人餐 （搭建）
预约地址:青龙湖
联系人:刘和牛
联系电话:15108302848
金额:458元（餐到后付全款）
押金:200元（餐具回收后退还）
用餐时间:12.00
收餐时间:22点后加收每小时50元夜间服务费
备注:多拿1张桌子，1个椅子，10点钟搭好天幕桌椅，餐食12点左右送到。"""
    import json
    print(json.dumps(parse_order_text(sample), ensure_ascii=False, indent=2))


# ============================================================
# 进货单解析：从供应商销售单文字里提取 商品名→数量
# ============================================================
# 常见单位换算到数据库标准单位
UNIT_NORMALIZE = {
    "克": "g", "g": "g", "G": "g",
    "千克": "g", "公斤": "g", "kg": "g", "KG": "g", "1kg": "g",
    "毫升": "ml", "ml": "ml", "ML": "ml",
    "瓶": "瓶",
    "个": "个", "件": "个", "只": "个",
    "份": "份",
    "袋": "袋", "包": "包",
    "张": "张",
    "双": "双",
}
# kg → g 换算倍数
UNIT_TO_GRAM = {
    "g": 1, "ml": 1,  # 近似
}


def _extract_quantity(text):
    """从 '1kg*10袋' 或 '280.00' 或 '2件' 里提取数量 + 单位"""
    text = text.strip()
    # 先看规格里有没有带数量和单位的组合，如 1kg*10袋 → 10*1000 = 10000g
    m = re.search(r"(\d+(?:\.\d+)?)\s*(kg|KG|千克|公斤)\s*\*\s*(\d+)", text)
    if m:
        val = float(m.group(1)) * 1000 * float(m.group(3))
        return val, "g", True  # 规格乘起来了

    m = re.search(r"(\d+(?:\.\d+)?)\s*(kg|KG|千克|公斤)(?!\s*\*\s*\d+)", text)
    if m:
        return float(m.group(1)) * 1000, "g", True

    m = re.search(r"(\d+(?:\.\d+)?)\s*(ml|ML|毫升)", text)
    if m:
        return float(m.group(1)), "ml", True

    # 裸数字（数量列）
    m = re.search(r"(\d+(?:\.\d+)?)", text)
    if m:
        return float(m.group(1)), "", False
    return 0, "", False


def parse_stock_invoice_text(raw_text):
    """
    从进货单文本里提取 [(商品名, 数量, 单位, 规格说明), ...]
    支持格式：
      1. 表格形式（含 | 分隔或多空格）
      2. 逐行文本：商品名 + 数量
      3. 规格列带数量：如 1kg*10袋
    """
    text = raw_text.replace("\r\n", "\n")
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]

    items = []
    in_table = any("|" in ln for ln in lines)

    for ln in lines:
        # 跳过表头/合计/空行
        if re.match(r"^(合计|制单人|客户|单据|联系人|应收|温馨|序号|$)", ln):
            continue
        if "金额" in ln and "备注" in ln:
            continue
        if ln.startswith("单据") or ln.startswith("客户"):
            continue

        if in_table:
            cols = [c.strip() for c in ln.split("|") if c.strip()]
        else:
            # 用多空格或制表符分
            cols = [c.strip() for c in re.split(r"\s{2,}|\t", ln) if c.strip()]

        if len(cols) < 2:
            continue

        # 找出商品名列（通常第2列或第1列，如果第1列是数字序号就跳）
        name_idx = 0
        if cols[0].isdigit():
            name_idx = 1

        # 找出数量列（优先找标了数量的列，其次找最后几个数字列）
        qty = None
        unit_spec = ""
        name = cols[name_idx]

        # 规格列（商品名后通常是规格）
        spec_col = cols[name_idx + 1] if (name_idx + 1 < len(cols)) else ""

        # 数量列（找 "数量" 标签或者取第 4-5 列附近的数字）
        for j in range(name_idx + 1, len(cols)):
            c = cols[j]
            # 看当前列里有没有纯数字（数量）
            m = re.fullmatch(r"(\d+(?:\.\d+)?)", c)
            if m and qty is None and j >= name_idx + 2:
                qty = float(m.group(1))

        # 如果没找到，尝试直接从规格列里提
        if qty is None and spec_col:
            val, unit, from_spec = _extract_quantity(spec_col)
            if from_spec and val > 0:
                qty = val

        if qty is None or qty <= 0:
            # 最后兜底：从整行找商品名+数量的模式
            m = re.search(r"(.+?)[（(].*?[）)][\s|]*(\d+(?:\.\d+)?)", ln)
            if m:
                name = m.group(1).strip()
                qty = float(m.group(2))
            else:
                # 真不行就跳过
                continue

        # 清理商品名：去掉括号里的标注
        clean_name = re.sub(r"[（(].*?[）)]", "", name).strip()

        items.append({
            "raw_name": name,
            "clean_name": clean_name,
            "qty": qty,
            "spec": spec_col,
        })

    return items


def match_inbound_to_db(items):
    """
    将解析出的商品与数据库 ingredients 表匹配。
    返回 [{name, qty, matched_id, matched_name, unit, stock, unit_mult, ok}]
    unit_mult：数量要乘以多少变成数据库单位（比如商品是件，每件=10袋，库单位是g）
    """
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, name, unit, stock FROM ingredients")
        all_ings = {r["name"]: dict(r) for r in cur.fetchall()}

    results = []
    for it in items:
        qty = it["qty"]
        name = it["clean_name"]
        spec = it["spec"]
        matched = None
        unit_mult = 1.0  # 默认数量直接加

        # 1. 精确匹配
        if name in all_ings:
            matched = all_ings[name]
        else:
            # 2. 模糊包含
            for dname, drow in all_ings.items():
                if dname in name or name in dname:
                    matched = drow
                    break

        if matched:
            db_unit = matched["unit"]
            # 规格里带 kg 的话要 ×1000
            if db_unit == "g":
                val, unit, from_spec = _extract_quantity(spec)
                if from_spec and unit == "g":
                    # 规格已经算成 g 了，数量就是 qty × 每件的重量
                    # 比如规格 1kg*10袋，数量 1 件 → 10000g
                    # 但我们的 qty 是"件数"，规格已经包含了每件的总量
                    unit_mult = val  # 每件 = val g
                else:
                    # 没有规格里的 kg 信息，就按数量直接加（假设用户单位一致）
                    unit_mult = 1.0
            elif db_unit == "ml":
                val, unit, from_spec = _extract_quantity(spec)
                if from_spec and unit == "ml":
                    unit_mult = val
                else:
                    unit_mult = 1.0
            else:
                # 瓶/个/份 直接加
                unit_mult = 1.0

            final_qty = qty * unit_mult
            results.append({
                "raw_name": it["raw_name"],
                "clean_name": name,
                "spec": spec,
                "qty_input": qty,
                "unit_mult": unit_mult,
                "matched_id": matched["id"],
                "matched_name": matched["name"],
                "matched_unit": matched["unit"],
                "current_stock": matched["stock"],
                "final_qty": round(final_qty, 2),
                "after_stock": round(matched["stock"] + final_qty, 2),
                "ok": True,
            })
        else:
            results.append({
                "raw_name": it["raw_name"],
                "clean_name": name,
                "spec": spec,
                "qty_input": qty,
                "matched_id": None,
                "matched_name": None,
                "matched_unit": None,
                "ok": False,
                "final_qty": qty,
                "current_stock": 0,
                "after_stock": qty,
            })

    return results


# ===================== 批量粘贴：自动拆分多个订单 =====================
# 场景：客户在微信里发来确认内容，运营复制一大段聊天记录直接粘进来。
# 以前要先手工加 --- 分隔符才能批量 —— 太浪费时间。这里自动识别。
#
# 三条规则，从"最确定"往下兜：
#   1) explicit：用户自己写了 --- / === 分隔符（老用法，继续支持）
#   2) wechat ：微信复制多段消息时，每条都带"昵称 + 时间"的抬头行 → 按抬头切
#   3) block  ：按空行分段，且每段都确实像一单（命中多项强特征）才拆
# 原则：宁可不拆也不乱拆 —— 拆错会多建单，比不拆更麻烦。

_SEP_RE = re.compile(r"\n[ \t]*[-=*]{3,}[ \t]*\n")

# 微信消息抬头：独占一行、"昵称 + 时间"，例如
#   张三 2026-09-28 15:30 / 张三 下午3:30 / 张三 昨天 15:30 / 张三 15:30
_WX_HEADER_RE = re.compile(
    r"^[^\s]{1,20}[ 　]+(?:"
    r"(?:\d{4}[-/年]\d{1,2}[-/月]\d{1,2}[日号]?\s*\d{1,2}:\d{2})"
    r"|(?:\d{1,2}[-/月]\d{1,2}[日号]?\s*\d{1,2}:\d{2})"
    r"|(?:(?:今天|明天|昨天|前天|星期[一二三四五六日]|周[一二三四五六日天])\s*(?:\d{1,2}:\d{2})?)"
    r"|(?:(?:上午|下午)?\d{1,2}:\d{2})"
    r")[ 　]*$"
)

_DATE_FEAT = re.compile(r"\d{1,2}[.\-/月]\d{1,2}[号日]?|今天|明天|后天|昨天|周[一二三四五六日天]|星期[一二三四五六日]|预约时间")
_PKG_FEAT = re.compile(r"\d+\s*人|[一二三四五六七八九十]+\s*人\s*餐|套餐|\d+\s*人餐")
_PHONE_FEAT = re.compile(r"1[3-9]\d{9}|联系电话|手机号")
_ADDR_FEAT = re.compile(r"地址|预约地址|青龙湖|锦城湖|北湖|玉石公园|江家艺苑|双流中心公园|驿马河|鲁家滩")


def _order_signals(text):
    """这段内容像一单吗？返回命中的特征名列表"""
    hits = []
    if _DATE_FEAT.search(text):  hits.append("date")
    if _PKG_FEAT.search(text):   hits.append("pkg")
    if _PHONE_FEAT.search(text): hits.append("phone")
    if _ADDR_FEAT.search(text):  hits.append("addr")
    return hits


def _looks_like_order(text):
    """像一条真订单吗？至少要命中 2 类特征。

    ⚠️ 只用"有没有特征"不够：微信抬头行"张三 2026-09-28 15:30"本身带日期，
    会被误判成订单段 → 入库出一条空订单。要求 ≥2 类才能把它排除掉。
    """
    return len(_order_signals(text)) >= 2


# 每个订单开头的"锚点行"：只认时间类字段——它们在同一单里只出现一次。
# ⚠️ 不要放"预约项目"："预约时间"和"预约项目"在一条订单里会同时出现，两个都当锚点会把一单切成两半。
# ⚠️ 更不要用"联系人/联系电话/地址"——同一单里也各出现一次，会把一单切成好几段。
_ANCHOR_RE = re.compile(r"^[ \t　]*(?:预约时间|预约日期|预约时段)[ \t　]*[:：]")
# 不要求行首，匹配全文任意位置的预约时间锚点（用于"同一行连发多单"的兜底切分）
_ANCHOR_INLINE_RE = re.compile(r"(?:预约时间|预约日期|预约时段)\s*[:：]")


def _subsplit_by_anchor(block):
    """把"一段里其实含多单"的内容，按订单起始行（预约时间: …）继续拆开。

    用途：外层用 --- 或空行只切出了"大块"（块内还有好几单）时，再细拆一层，
    避免整块被当成一单入库（只会取到最后一个联系人的值，前面的单全丢）。

    返回 ≥1 段；拆不出来就原样返回一段。

    ⚠️ 2026-10-31 加固：原来只按"行首锚点"切，遇到**同一行里出现多个预约时间**
    （微信连发、两段订单之间没有换行）就切不动 → 整段被当一单、取第一个预约时间当日期、
    前面单子的加菜/备注字样一并污染进后面那单。现在补充"全文锚点切分"兜底：
    行内切分不足 2 段、但全文有 ≥2 个预约时间锚点时，按锚点位置直接切（不依赖换行）。
    """
    block = (block or "").strip()
    if not block:
        return []
    lines = block.split("\n")
    idxs = [i for i, l in enumerate(lines) if _ANCHOR_RE.match(l or "")]
    if len(idxs) >= 2:
        segs = []
        head = "\n".join(lines[:idxs[0]]).strip()          # 锚点之前的零碎内容并入第一单
        for j, i in enumerate(idxs):
            end = idxs[j + 1] if j + 1 < len(idxs) else len(lines)
            seg = "\n".join(lines[i:end]).strip()
            if j == 0 and head:
                seg = head + "\n" + seg
            if seg:
                segs.append(seg)
        # 兜底：切出来但完全没有订单特征的碎片，并回上一段（防止把备注里的同名字段误当新单）
        merged = []
        for s in segs:
            if merged and not _looks_like_order(s):
                merged[-1] = merged[-1] + "\n" + s
            else:
                merged.append(s)
        return merged or [block]
    # 兜底：整段只有一行（或行内切分不足 2 段）但全文出现 ≥2 个预约时间锚点
    # （如微信连发"预约时间:11.2 ... 预约时间:11.1 ..."挤在同一行）→ 按锚点位置切，不依赖换行。
    _spans = [m.start() for m in _ANCHOR_INLINE_RE.finditer(block)]
    if len(_spans) >= 2:
        segs = []
        for k, st in enumerate(_spans):
            end = _spans[k + 1] if k + 1 < len(_spans) else len(block)
            seg = block[st:end].strip()
            if seg:
                segs.append(seg)
        head = block[:_spans[0]].strip()                  # 锚点之前的零碎内容并入第一单
        if head and segs:
            segs[0] = head + "\n" + segs[0]
        merged = []
        for s in segs:
            if merged and not _looks_like_order(s):
                merged[-1] = merged[-1] + "\n" + s
            else:
                merged.append(s)
        return merged or [block]
    return [block]


def split_chunks(chunks):
    """前端回传的 chunks 也可能"一段里含多单" → 逐段再细拆一次"""
    out = []
    for c in (chunks or []):
        if not (c or "").strip():
            continue
        out.extend(_subsplit_by_anchor(c))
    return out


def _clean_blocks(blocks):
    """丢掉"只有聊天抬头、没有订单信息"的碎片段，并把它的内容并给下一条消息。

    例：微信里一条消息常是
        张三 2026-09-28 15:30        ← 抬头行
        预约时间:9.28 15:30          ← 订单正文
    抬头正则会把抬头行切成独立一段（无任何订单特征），直接入库会多出一条空订单。
    """
    out, pending = [], ""
    for b in blocks:
        b = (b or "").strip()
        if not b:
            continue
        if not _looks_like_order(b):
            pending = (pending + "\n" + b).strip()
            continue
        out.append((pending + "\n" + b).strip() if pending else b)
        pending = ""
    if pending:
        if out:
            out[-1] = (out[-1] + "\n" + pending).strip()
        else:
            out.append(pending)
    return out


def _split_blocks(text):
    """第一层切分：显式分隔符 → 微信抬头 → 空行分段。返回 (blocks, reason)"""
    # 1) 显式分隔符（老用法优先，尊重用户自己的标记）
    parts = [p.strip() for p in _SEP_RE.split(text) if p.strip()]
    if len(parts) > 1:
        return parts, "explicit"

    # 2) 微信消息抬头 → 每条消息一段
    lines = text.split("\n")
    heads = [i for i, l in enumerate(lines) if i > 0 and _WX_HEADER_RE.match((l or "").strip())]
    if heads:
        blocks, start = [], 0
        for i in heads:
            blocks.append("\n".join(lines[start:i]).strip())
            start = i
        blocks.append("\n".join(lines[start:]).strip())
        blocks = [b for b in blocks if b]
        if len(blocks) > 1:
            return blocks, "wechat"

    # 3) 空行分段：得有足够的订单特征才敢拆
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    if len(blocks) > 1:
        sigs = [_order_signals(b) for b in blocks]
        enough = all(len(s) >= 2 for s in sigs)
        multi_date = sum(1 for s in sigs if "date" in s) >= 2
        multi_body = sum(1 for s in sigs if ({"pkg", "phone"} & set(s))) >= 2
        if enough or (multi_date and multi_body):
            return blocks, "block"

    return [text], "single"


def split_orders(raw):
    """把一大段文本拆成多个订单。

    返回：[(chunk, reason)]，reason ∈ explicit / wechat / block / anchor / single
    拆不出来就原样返回一段（single），保证一定能入库、不会丢内容。

    ⚠️ 第一层切法（--- / 微信抬头 / 空行）**命中后还要再按"预约时间:"细拆一层**，
    否则"用 --- 把 13 单分成两块"这种情况会每块只入库 1 单、丢掉其余 11 单。
    """
    text = (raw or "").replace("\r\n", "\n").strip()
    if not text:
        return []

    blocks, reason = _split_blocks(text)
    blocks = _clean_blocks(blocks) or blocks     # 去掉"只有聊天抬头"的空段
    out = []
    for b in blocks:
        subs = _subsplit_by_anchor(b)
        if len(subs) > 1:
            out.extend((s, "anchor") for s in subs)
        else:
            out.append((b, reason))
    return out


def own_raw_block(raw, contact_name="", contact_phone="", amount=None, address=""):
    """从"一次粘贴好几单"的整段原文里，挑出**属于这一单**的那一段。

    背景（2026-10-15 用户报"廖雪女士的原始订单信息错误"）：批量录入时整段原文
    被原样存进了每一单的 raw_text，于是看单条订单时读到的是别人的信息——
    套餐名、搭建不搭建、联系人全都会串。例：订单 112（廖雪女士·6人餐·搭建）
    的 raw_text 里混着 9 单，解析出的套餐名是别人的"4人餐"。

    做法：用 split_orders 切段后按 电话>联系人>金额>地址 打分取最高。
    **单段原文（绝大多数情况）原样返回，零副作用**；全都匹配不上时也返回原文。
    """
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        chunks = [c for c, _ in split_orders(text)]
    except Exception:
        chunks = []
    if len(chunks) <= 1:
        return text

    def _score(b):
        s = 0
        if contact_phone and str(contact_phone) in b:
            s += 10
        if contact_name and str(contact_name) in b:
            s += 5
        if amount:
            try:
                amt = int(float(amount))
            except (TypeError, ValueError):
                amt = None
            if amt:
                for m in re.findall(r"金额\s*[:：]?\s*(\d+)", b):
                    if int(m) == amt:
                        s += 3
                        break
        if address and str(address) in b:
            s += 2
        return s

    best = max(chunks, key=_score)
    return best if _score(best) > 0 else text
