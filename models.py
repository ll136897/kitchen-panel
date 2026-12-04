"""数据库模型与初始化（SQLite）"""
import sqlite3
import os
from contextlib import closing

# 默认用项目目录下的 kitchen.db；可用环境变量 KITCHEN_DB_PATH 指向别的库
# （部署前自检 predeploy_check.py 会指向一份副本，这样既不动线上库、又能测真实数据量）
DB_PATH = os.environ.get("KITCHEN_DB_PATH") or os.path.join(os.path.dirname(__file__), "kitchen.db")


class _ClosingConn(sqlite3.Connection):
    """会自己关闭的连接（2026-09-28 加）

    背景（踩过的坑）：sqlite3 的 `with conn:` **只负责提交/回滚事务，不会关闭连接**。
    代码里到处是 `with get_db() as conn:` 的写法，于是每调用一次就漏一个连接 +
    一个文件句柄，越积越多：先是变慢，攒到进程句柄上限后 sqlite 连不上库，
    before_request 一炸 → **全站所有路由一起 500**（2026-09-28 下午那次事故）。
    这里给连接加"退出即关闭"的行为，老写法 `with get_db() as conn:` 自动修好，
    不用去改那十几处调用点。
    """
    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            try:
                self.close()
            except Exception:
                pass


def get_db():
    """获取数据库连接（用完要关：`with get_db() as conn:` 退出时已自动关闭）

    关键：设 busy_timeout=5000，让并发写（Render 多进程 gunicorn）遇到写锁时
    **排队等 5 秒**而不是立刻抛 'database is locked'。这是线上改密码 500 的根因之一。
    """
    conn = sqlite3.connect(DB_PATH, factory=_ClosingConn, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def purchase_defaults(unit):
    """食材"采购口径"的默认值：克→公斤、毫升→升（1:1000），其余单位 1:1。
    新建食材时用它填默认值，保证界面永远有合理的采购单位可显示。"""
    u = (unit or "").strip()
    if u == "g":
        return "公斤", 1000.0
    if u == "ml":
        return "升", 1000.0
    return u, 1.0


def init_db():
    """初始化表结构"""
    with closing(get_db()) as conn:
        cur = conn.cursor()
        # 食材库
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ingredients (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                unit TEXT NOT NULL,              -- 单位：克/份/个/瓶
                stock REAL NOT NULL DEFAULT 0,    -- 当前库存
                threshold REAL NOT NULL DEFAULT 0,-- 预警阈值
                cost REAL NOT NULL DEFAULT 0,      -- 单位成本（用于定价）
                category TEXT NOT NULL DEFAULT 'other'  -- meat/vegetable/staple/side/sauce/drink/tableware
            )
        """)
        # 迁移：老库补 category 字段
        cols = [r[1] for r in cur.execute("PRAGMA table_info(ingredients)").fetchall()]
        if "category" not in cols:
            cur.execute("ALTER TABLE ingredients ADD COLUMN category TEXT NOT NULL DEFAULT 'other'")

        # 迁移：食材"采购口径"（按公斤/斤/袋填价）+ "每份克数"
        #   为什么加这三个：
        #     · 用户脑子里是采购价（"薄裙 66 一公斤"），而系统里存的是元/克（0.066），
        #       录入和核对都不顺手 → 记下采购单位与折算系数，界面按采购口径录入/显示。
        #     · "份"是固定克数（配方里 用量=份数×每份克数，同一食材各套餐一致），
        #       把每份克数显式存下来，才能显示"每份成本""库存≈几份"。
        #   注意：**基础单位（unit/cost）保持不变**，全部换算都在这层之上做，不影响任何计算。
        cols = [r[1] for r in cur.execute("PRAGMA table_info(ingredients)").fetchall()]
        if "purchase_unit" not in cols:
            cur.execute("ALTER TABLE ingredients ADD COLUMN purchase_unit TEXT")
        if "purchase_factor" not in cols:
            cur.execute("ALTER TABLE ingredients ADD COLUMN purchase_factor REAL")
        if "portion_grams" not in cols:
            cur.execute("ALTER TABLE ingredients ADD COLUMN portion_grams REAL")

        # 工具库
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tools (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                stock REAL NOT NULL DEFAULT 0,
                threshold REAL NOT NULL DEFAULT 0,
                cost REAL NOT NULL DEFAULT 0,          -- 单位采购价（投价）
                lifespan REAL NOT NULL DEFAULT 0       -- 预计使用场次，用于折旧摊销；0=不折旧
            )
        """)
        # 迁移：老库补 cost 字段
        cols = [r[1] for r in cur.execute("PRAGMA table_info(tools)").fetchall()]
        if "cost" not in cols:
            cur.execute("ALTER TABLE tools ADD COLUMN cost REAL NOT NULL DEFAULT 0")
        # 迁移：老库补 lifespan 字段（折旧用；0=不折旧）
        if "lifespan" not in cols:
            cur.execute("ALTER TABLE tools ADD COLUMN lifespan REAL NOT NULL DEFAULT 0")

        # 采购记录（进货入库带单价）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_type TEXT NOT NULL,              -- ingredient/tool
                item_id INTEGER NOT NULL,
                quantity REAL NOT NULL,               -- 采购数量（基础单位：克/个）
                unit_price REAL NOT NULL,             -- 采购单价（基础单位）
                total_cost REAL NOT NULL,             -- 总金额 = quantity * unit_price
                supplier TEXT,                        -- 供应商
                note TEXT,
                purchased_at TEXT DEFAULT (datetime('now','localtime')),
                purchase_qty REAL,                    -- 原始录入口径的数量（如 5 公斤）
                purchase_unit TEXT                    -- 原始录入口径的单位（公斤/斤/袋）
            )
        """)
        # 迁移：老库补"原始采购口径"两列（只用于显示，算账仍用上面的基础单位）
        cols = [r[1] for r in cur.execute("PRAGMA table_info(purchases)").fetchall()]
        if "purchase_qty" not in cols:
            cur.execute("ALTER TABLE purchases ADD COLUMN purchase_qty REAL")
        if "purchase_unit" not in cols:
            cur.execute("ALTER TABLE purchases ADD COLUMN purchase_unit TEXT")

        # 全局设置（配送费等）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                note TEXT
            )
        """)
        # 套餐定义
        cur.execute("""
            CREATE TABLE IF NOT EXISTS packages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                min_people INTEGER NOT NULL,
                max_people INTEGER NOT NULL,
                base_price REAL NOT NULL DEFAULT 0, -- 菜品/套餐本身价格（不含配送费）
                price REAL NOT NULL DEFAULT 0,      -- 对外总价 = base_price + delivery_fee
                service_type TEXT,
                is_team INTEGER NOT NULL DEFAULT 0
            )
        """)

        # 迁移：老库没有 base_price 字段时补一下
        cols = [r[1] for r in cur.execute("PRAGMA table_info(packages)").fetchall()]
        if "base_price" not in cols:
            cur.execute("ALTER TABLE packages ADD COLUMN base_price REAL NOT NULL DEFAULT 0")
            cur.execute("UPDATE packages SET base_price = price WHERE base_price = 0")
            cur.execute("UPDATE packages SET price = base_price + COALESCE((SELECT CAST(value AS REAL) FROM settings WHERE key='delivery_fee'), 0)")
        # 迁移：加兼职人工成本字段（后厨+配送，每单固定）
        if "kitchen_labor_cost" not in cols:
            cur.execute("ALTER TABLE packages ADD COLUMN kitchen_labor_cost REAL NOT NULL DEFAULT 0")
        if "delivery_labor_cost" not in cols:
            cur.execute("ALTER TABLE packages ADD COLUMN delivery_labor_cost REAL NOT NULL DEFAULT 0")
        # 老库没有 settings 表已在上面建过
        cur.execute("INSERT OR IGNORE INTO settings (key,value,note) VALUES ('delivery_fee','100','基础配送费，总价=base_price+delivery_fee')")

        # 套餐→食材关联（每套餐固定配量，不是按人数线性放大）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS package_ingredients (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                package_id INTEGER NOT NULL,
                ingredient_id INTEGER NOT NULL,
                per_package REAL NOT NULL,        -- 每套餐的食材总用量
                portion_count REAL NOT NULL DEFAULT 1,  -- 份数(如100g×2=200g, portion_count=2)
                cost_only INTEGER NOT NULL DEFAULT 0,   -- 0=正常备餐项 1=仅成本损耗(如摆盘生菜不上备餐表)
                FOREIGN KEY (package_id) REFERENCES packages(id) ON DELETE CASCADE,
                FOREIGN KEY (ingredient_id) REFERENCES ingredients(id)
            )
        """)
        # 迁移：老库补 portion_count / cost_only 字段
        cols = [r[1] for r in cur.execute("PRAGMA table_info(package_ingredients)").fetchall()]
        if "portion_count" not in cols:
            cur.execute("ALTER TABLE package_ingredients ADD COLUMN portion_count REAL NOT NULL DEFAULT 1")
        if "cost_only" not in cols:
            cur.execute("ALTER TABLE package_ingredients ADD COLUMN cost_only INTEGER NOT NULL DEFAULT 0")

        # 套餐→工具关联（每份套餐用量）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS package_tools (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                package_id INTEGER NOT NULL,
                tool_id INTEGER NOT NULL,
                per_package REAL NOT NULL DEFAULT 1,
                FOREIGN KEY (package_id) REFERENCES packages(id) ON DELETE CASCADE,
                FOREIGN KEY (tool_id) REFERENCES tools(id)
            )
        """)

        # 单点菜品
        cur.execute("""
            CREATE TABLE IF NOT EXISTS dishes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                price REAL NOT NULL DEFAULT 0,
                cost REAL NOT NULL DEFAULT 0
            )
        """)

        # 单点菜品→食材关联
        cur.execute("""
            CREATE TABLE IF NOT EXISTS dish_ingredients (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dish_id INTEGER NOT NULL,
                ingredient_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                FOREIGN KEY (dish_id) REFERENCES dishes(id) ON DELETE CASCADE,
                FOREIGN KEY (ingredient_id) REFERENCES ingredients(id)
            )
        """)

        # 订单
        cur.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                raw_text TEXT NOT NULL,           -- 原始微信文本
                booking_date TEXT,                 -- 预约日期
                booking_time TEXT,                -- 预约时间
                address TEXT,                     -- 预约地址
                contact_name TEXT,                 -- 联系人
                contact_phone TEXT,                -- 联系电话
                amount REAL,                      -- 金额
                deposit REAL,                     -- 押金
                meal_time TEXT,                   -- 用餐时间
                pickup_time TEXT,                 -- 收餐时间
                setup_time TEXT,                  -- 搭建时间（新格式「烤肉到家」：用餐时间之外单独给出的搭建时刻）
                note TEXT,                        -- 备注
                status TEXT DEFAULT 'pending',    -- pending/preparing/done
                payment_status TEXT DEFAULT 'unpaid',  -- unpaid/paid/partial 货款状态
                deposit_status TEXT DEFAULT 'pending', -- pending/returned/forfeited 押金状态
                created_at TEXT DEFAULT (datetime('now','localtime')),
                deleted_at TEXT,                   -- 回收站：软删除时间，NULL=正常
                discount REAL NOT NULL DEFAULT 0,  -- 优惠/折扣：正数=优惠，负数=加收
                stock_deducted_at TEXT,            -- 已按本单出库(扣库存)的时间，NULL=未出库
                delivered INTEGER DEFAULT 0,       -- 简略备餐表"送达"勾（0/1）：装备/场地已弄好
                served INTEGER DEFAULT 0,          -- 简略备餐表"出餐"勾（0/1）：菜已出给客户
                delivery_team INTEGER DEFAULT 1,   -- 配送团队：1=团队1(全流程) 2=团队2(只搭建)
                team_settled INTEGER DEFAULT 0     -- ⭐2026-12-01 团队费用结算：0=未结/1=已结(付给对应团队)
            )
        """)
        # 迁移：老库补 payment_status / deposit_status / deleted_at（回收站）/ discount（优惠）/ stock_deducted_at（出库）
        cols = [r[1] for r in cur.execute("PRAGMA table_info(orders)").fetchall()]
        # ⭐ 2026-12-01 团队结算状态
        if "team_settled" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN team_settled INTEGER DEFAULT 0")
        if "payment_status" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN payment_status TEXT DEFAULT 'unpaid'")
        if "deposit_status" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN deposit_status TEXT DEFAULT 'pending'")
        if "deleted_at" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN deleted_at TEXT")
        if "stock_deducted_at" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN stock_deducted_at TEXT")
        if "discount" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN discount REAL NOT NULL DEFAULT 0")
        # 实际录入人（2026-10-02 晚）：谁在系统里敲进这一单，纯审计用。
        # 和 created_by 的区别：created_by = **归属**（这单算谁的，可以在录入时选给另一个人，
        # 也可以事后改），entered_by = 真正操作的人（代对方录单时两者不同）。
        # 权限只看归属（created_by）；entered_by 只在订单详情里提示"由谁代录"。
        if "entered_by" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN entered_by INTEGER")
        if "entered_by_name" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN entered_by_name TEXT")
        # 简略备餐表（2026-10-06）：白板上的"送达/出餐"两个勾，按订单存 0/1
        if "delivered" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN delivered INTEGER DEFAULT 0")
        if "served" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN served INTEGER DEFAULT 0")
        # 配送团队（2026-11-28 用户定）：1=太阳(团队1) 2=月亮(团队2)，默认1。手动分配，不靠收餐时间猜
        if "delivery_team" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN delivery_team INTEGER DEFAULT 1")
        # 搭建时间（2026-10-23 新增）：新格式「烤肉到家」把搭建时刻单独成行（搭建时间:10.30），
        # 与用餐时间区分开，解析后落库，避免录入时填了却看不到。
        if "setup_time" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN setup_time TEXT")
        # 套餐被人工改过（2026-10-25）：用户在订单页手动改过套餐明细后置 1。
        # 作用：让 _fix_missing_packages/_fix_pkg_setup_flags 这类"启动幂等修复"跳过该单——
        # 否则用户把「13人餐」手改成「10人餐」后，启动修复按原文重新解析又拆回 10+3，
        # 手改每次都被覆盖（用户实测"改了两三次还是13人餐"）。
        if "pkgs_manual" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN pkgs_manual INTEGER NOT NULL DEFAULT 0")
        # 销售流水表 / 记账口径（2026-10-10）：这几个字段是"导出记账表"和"算真实到手"用的
        #   menu_name       —— 套餐名(展示用)：备餐表按内部套餐拆料，但记账只写一个名字（如"16人餐"）
        #   setup_flag      —— 是否搭建 1/0（NULL=没填）
        #   delivery_fee    —— 本单付给配送员的费用（从价格里剔除 → 实收）
        #   delivery_person —— 配送人（基本固定，前端下拉 + 默认最常用）
        #   source          —— 客户来源（私人关系/美团/抖音/小红书…）
        for _col, _typ in [("menu_name", "TEXT"), ("setup_flag", "INTEGER"),
                           ("delivery_fee", "REAL"), ("delivery_person", "TEXT"),
                           ("source", "TEXT")]:
            if _col not in cols:
                cur.execute("ALTER TABLE orders ADD COLUMN %s %s" % (_col, _typ))
        # 分店模式：获客店 / 出餐店（NULL=历史单，下面回填为总店）
        for _col in ("acquiring_store_id", "fulfilling_store_id"):
            if _col not in cols:
                cur.execute("ALTER TABLE orders ADD COLUMN %s INTEGER" % _col)
        # 老数据：created_by 当初既是"录入人"也是"归属"，两者补成一致
        # （放在下面 created_by 建好之后再补，见后文）
        # 归属（2026-10-02）：订单归属到"谁的归属"，用于权限（只能改自己归属的单）+ 独立统计
        _was_created_by = "created_by" in cols
        if not _was_created_by:
            cur.execute("ALTER TABLE orders ADD COLUMN created_by INTEGER")
        if "created_by_name" not in cols:
            cur.execute("ALTER TABLE orders ADD COLUMN created_by_name TEXT")
        # 首次加这个字段时，把历史订单统一归到第一个老板账号名下：
        # 这样店员改不到这些单，老板仍全权处理；之后老板可在订单页把某单「改录入人」转给店员。
        # （新库此刻 users 表还没建 → 抛错被忽略，正常）
        if not _was_created_by:
            try:
                _boss = cur.execute(
                    "SELECT id, name FROM users WHERE role='boss' ORDER BY id LIMIT 1").fetchone()
                if _boss:
                    cur.execute(
                        "UPDATE orders SET created_by=?, created_by_name=? WHERE created_by IS NULL",
                        (_boss["id"], (_boss["name"] or "老板")))
                    print("[迁移] 历史订单已归到老板名下：%s" % (_boss["name"] or _boss["id"]))
            except Exception as _e:
                print("[迁移] 历史订单归属跳过：", _e)
        # 老数据的 entered_by 补成和归属一致（当初两者就是一个字段）
        try:
            cur.execute("UPDATE orders SET entered_by=created_by, entered_by_name=created_by_name "
                        "WHERE entered_by IS NULL AND created_by IS NOT NULL")
        except Exception as _e2:
            print("[迁移] entered_by 回填跳过：", _e2)

        # 订单→套餐明细
        cur.execute("""
            CREATE TABLE IF NOT EXISTS order_packages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                package_id INTEGER NOT NULL,
                people INTEGER NOT NULL,          -- 实际人数（取max）
                quantity INTEGER NOT NULL DEFAULT 1, -- 份数
                price REAL,                       -- 本单该套餐单价（可改；NULL=用套餐标准价）
                setup_flag INTEGER,               -- 该套餐是否搭建 1/0（NULL=未标注）；支持一单内部分搭建部分半包
                FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
                FOREIGN KEY (package_id) REFERENCES packages(id)
            )
        """)
        # 迁移：老库补 price 字段（每单可单独改套餐单价）
        _opc = [r[1] for r in cur.execute("PRAGMA table_info(order_packages)").fetchall()]
        if "price" not in _opc:
            cur.execute("ALTER TABLE order_packages ADD COLUMN price REAL")
        # 迁移：套餐级搭建标记（2026-10-24 新增）——支撑「10人餐搭建+3人餐不搭建」式混单
        if "setup_flag" not in _opc:
            cur.execute("ALTER TABLE order_packages ADD COLUMN setup_flag INTEGER")
        # 回填：每单的套餐搭建标记 = 该单的搭建标记（旧单都是整单统一搭建/不搭建）。
        # 优先用订单已存的 setup_flag；缺则看 raw_text 里的「搭建/不搭建」字样。
        # 同时把 orders.setup_flag 用套餐汇总结果对齐（任一搭建=搭建），保证历史单的订单级标记也准确。
        try:
            for _oid, _raw, _osf in cur.execute(
                    "SELECT id, raw_text, setup_flag FROM orders").fetchall():
                if _osf is not None:
                    _val = 1 if _osf == 1 else 0
                else:
                    _t = _raw or ""
                    _val = 0 if "不搭建" in _t else (1 if "搭建" in _t else None)
                cur.execute("UPDATE order_packages SET setup_flag=? WHERE order_id=?",
                            (_val, _oid))
                if _val is not None:
                    cur.execute(
                        "UPDATE orders SET setup_flag=? WHERE id=? AND setup_flag IS NULL",
                        (_val, _oid))
        except Exception as _e:
            print("[迁移] 套餐级搭建标记回填跳过：", _e)

        # 订单→单点明细
        cur.execute("""
            CREATE TABLE IF NOT EXISTS order_dishes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                dish_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
                FOREIGN KEY (dish_id) REFERENCES dishes(id)
            )
        """)

        # 库存调整记录（补货/报损）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS stock_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_type TEXT NOT NULL,          -- ingredient/tool
                item_id INTEGER NOT NULL,
                delta REAL NOT NULL,              -- 正=入库/退回  负=出库/报损
                reason TEXT,
                ref TEXT,                         -- 来源标记，如 order:123（便于按单撤销出库）
                created_at TEXT DEFAULT (datetime('now','localtime'))
            )
        """)
        # 迁移：老库补 ref 字段
        _lc = [r[1] for r in cur.execute("PRAGMA table_info(stock_logs)").fetchall()]
        if "ref" not in _lc:
            cur.execute("ALTER TABLE stock_logs ADD COLUMN ref TEXT")

        # 工具借出归还记录（户外烤肉工具要回收）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tool_loans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                tool_id INTEGER NOT NULL,
                quantity REAL NOT NULL,           -- 借出数量
                returned_qty REAL NOT NULL DEFAULT 0,  -- 已归还
                lost_qty REAL NOT NULL DEFAULT 0,      -- 丢失/损坏
                status TEXT NOT NULL DEFAULT 'borrowed', -- borrowed/returned/lost/partial
                note TEXT,
                created_at TEXT DEFAULT (datetime('now','localtime')),
                returned_at TEXT,
                FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
                FOREIGN KEY (tool_id) REFERENCES tools(id)
            )
        """)

        # 订单成本项（利润计算用）：只存"手工改过/额外加"的项，没存的按配置自动算
        cur.execute("""
            CREATE TABLE IF NOT EXISTS order_costs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                kind TEXT NOT NULL,               -- outsource/fuel/labor/consume/other
                name TEXT,                        -- other 自定义项显示名
                qty REAL,                         -- 数量（外包单数等）
                unit_price REAL,                  -- 单价
                amount REAL NOT NULL DEFAULT 0,   -- 金额
                note TEXT,
                updated_at TEXT DEFAULT (datetime('now','localtime')),
                FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_order_costs_oid ON order_costs(order_id)")
        # 分店模式：成本归属店（NULL=历史成本，下面回填为对应订单的出餐店）
        _occ = [r[1] for r in cur.execute("PRAGMA table_info(order_costs)").fetchall()]
        if "store_id" not in _occ:
            cur.execute("ALTER TABLE order_costs ADD COLUMN store_id INTEGER")

        # 备餐勾选清单（后厨在线打勾用）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS prep_checklist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                item_type TEXT NOT NULL,          -- ingredient/tool
                item_id INTEGER NOT NULL,
                quantity REAL NOT NULL,
                checked INTEGER NOT NULL DEFAULT 0,
                checked_at TEXT,
                FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
            )
        """)

        # 账号与角色（分权限用）：role = 'boss'(老板/合伙人，全权限) | 'staff'(店员/帮手)
        #   店员只看：订单 / 备餐 / 库存，不能进财务、设置、菜单。
        #   active=0 表示被禁用（等于删号，但保留历史记录归属）。
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'staff',
                pw_hash TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT
            )
        """)

        # 门店主数据（分店模式）：总店 + 分店，分店按 id 隔离数据
        cur.execute("""
            CREATE TABLE IF NOT EXISTS stores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT 'HEAD',   -- HEAD(总店) / BRANCH(分店)
                owner_user_id INTEGER,
                profit_share_pct REAL NOT NULL DEFAULT 20,  -- 分店付总店的流量费比例
                created_at TEXT DEFAULT (datetime('now','localtime'))
            )
        """)

        # 一次性迁移（2026-10-02）：把合伙人账号从 staff 升为 partner。
        # 用户明确要求：孙梦是**合伙人**，所有页面都能看、功能都能用，
        # 只是不能改「原数据」和老板录的订单 —— 这跟"店员(staff)"不是一回事。
        # 只按用户名精确匹配，一次生效；以后新增的用户不受影响（可在「账号」页选角色）。
        try:
            cur.execute("UPDATE users SET role='partner' WHERE username='sunmeng' AND role='staff'")
            if cur.rowcount:
                print("[迁移] 已把 sunmeng 升级为 partner（合伙人）")
        except Exception as _e:
            print("[迁移] 合伙人角色升级跳过：", _e)

        # 一次性迁移（2026-10-02）："归属"维度只用两个人名区分 —— 刘（老板）、孙（合伙人）。
        # ⚠️ 刘和牛是**门店名**，不是人名，绝不能当账号显示名用（之前误用过，已纠正）。
        # 只改账号的 name（id 不变 → 历史订单的 created_by 不变 → 筛选/权限完全不受影响），
        # 绝不批量改写历史订单的 created_by_name 快照（那等于篡改历史数据，用户明确不要）。
        try:
            cur.execute("UPDATE users SET name='刘' WHERE username='admin' AND name<>'刘'")
            if cur.rowcount:
                print("[迁移] 已把老板账号显示名规范为 刘")
        except Exception as _e:
            print("[迁移] 老板账号改名跳过：", _e)
        try:
            cur.execute("UPDATE users SET name='孙' WHERE username='sunmeng' AND name<>'孙'")
            if cur.rowcount:
                print("[迁移] 已把合伙人账号显示名规范为 孙")
        except Exception as _e:
            print("[迁移] 合伙人账号改名跳过：", _e)
        # 分店模式：员工所属门店（NULL=历史账号，下面回填为总店）
        try:
            _uc = [r[1] for r in cur.execute("PRAGMA table_info(users)").fetchall()]
            if "store_id" not in _uc:
                cur.execute("ALTER TABLE users ADD COLUMN store_id INTEGER")
        except Exception as _e:
            print("[迁移] users.store_id 跳过：", _e)

        # 默认设置：备餐提前小时数
        cur.execute("INSERT OR IGNORE INTO settings (key,value,note) VALUES ('prep_lead_hours','2','备餐提前小时数，用餐时间-该值=应开始备餐时间')")

        # 性能索引：orders 表此前无任何索引，所有筛选（按预约日期/归属/状态）都是全表扫描。
        # 数据量小感知不到，但订单越多越慢；一次性建好即可（IF NOT EXISTS 幂等）。
        try:
            cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_booking_date ON orders(booking_date)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_created_by ON orders(created_by)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_status_deleted ON orders(status, deleted_at)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_booking_status ON orders(booking_date, status, deleted_at)")
        except Exception as _e:
            print("[迁移] 建索引跳过：", _e)

        # 一次性迁移（2026-10-04）：菜单「客户餐具」顺序统一 + 重分类。
        # 用 settings 里的迁移标记保证只跑一次——用户以后可能从"增加项"手动加回桌布透明罩，
        # 若每次启动都删就会和用户操作打架。保温袋/打包袋归到食材包装（作成本项）同理只改一次。
        try:
            cur.execute(
                "INSERT OR IGNORE INTO settings (key,value,note) "
                "VALUES ('mig_utensil_20261004','1','一次性迁移：保温袋/打包袋→食材包装；桌布透明罩移出套餐')"
            )
            if cur.rowcount:  # 仅在首次执行（标记不存在时）
                cur.execute(
                    "UPDATE ingredients SET category='packaging' "
                    "WHERE name IN ('杂物保温袋','餐具打包袋') AND category<>'packaging'"
                )
                _bid = cur.execute("SELECT id FROM ingredients WHERE name='桌布透明罩'").fetchone()
                if _bid:
                    cur.execute("DELETE FROM package_ingredients WHERE ingredient_id=?", (_bid["id"],))
                print("[迁移] 客户餐具重分类完成：保温袋/打包袋→食材包装；桌布透明罩已从套餐移除")
        except Exception as _e:
            print("[迁移] 客户餐具重分类跳过：", _e)

        # 一次性迁移（2026-10-04 二次）：油壶/油 重分类。
        # 一次性油壶（装油容器）属食材包装；小料中的油属客户餐具。
        # 用独立标记，避免被上一条一次性迁移的“已执行”标记挡住（其标记已在库里、不会再跑）。
        try:
            cur.execute(
                "INSERT OR IGNORE INTO settings (key,value,note) "
                "VALUES ('mig_oil_reclassify_20261004','1','一次性迁移：一次性油壶→食材包装；油(小料)→客户餐具')"
            )
            if cur.rowcount:  # 仅在首次执行（标记不存在时）
                cur.execute(
                    "UPDATE ingredients SET category='packaging' "
                    "WHERE name='一次性油壶' AND category<>'packaging'"
                )
                cur.execute(
                    "UPDATE ingredients SET category='utensil' "
                    "WHERE name='油' AND category<>'utensil'"
                )
                print("[迁移] 油壶/油 重分类完成：一次性油壶→食材包装；油→客户餐具")
        except Exception as _e:
            print("[迁移] 油壶/油 重分类跳过：", _e)

        # 一次性迁移（2026-10-04 三次）：菜单「客户餐具」去掉托盘项。
        # 托盘从所有套餐的 package_ingredients 移除，但 ingredients 记录保留——
        # 用户以后可在“增加项”重新加回。用独立标记，避免被前两条一次性迁移的“已执行”标记挡住。
        try:
            cur.execute(
                "INSERT OR IGNORE INTO settings (key,value,note) "
                "VALUES ('mig_tray_removed_20261004','1','一次性迁移：托盘从各套餐客户餐具移除（食材记录保留）')"
            )
            if cur.rowcount:  # 仅在首次执行（标记不存在时）
                _tid = cur.execute("SELECT id FROM ingredients WHERE name='托盘'").fetchone()
                if _tid:
                    cur.execute("DELETE FROM package_ingredients WHERE ingredient_id=?", (_tid["id"],))
                print("[迁移] 托盘已从各套餐客户餐具移除（食材记录保留，可从增加项加回）")
        except Exception as _e:
            print("[迁移] 托盘移除跳过：", _e)

        # 一次性迁移（2026-11-01）：9-10人餐 固定标配清单对齐用户确认的「固定拿」规格。
        # 用户给了 10人餐 固定 kit（工具+耗材），原 seed/线上库数值与之偏差：
        # 纸杯20→12、筷子20→12、三格底料盒14→12、一次性桌布2→3、垃圾袋4→3、纸巾1→2、油1份→2份、蛋卷桌2→3。
        # 用独立 settings 标记保证只跑一次；改套餐标配数量须同步 seed.py + 线上库 + LOGIC.md。
        try:
            cur.execute(
                "INSERT OR IGNORE INTO settings (key,value,note) "
                "VALUES ('mig_pkg10_kit_20261101','1','一次性迁移：9-10人餐固定标配清单对齐用户规格(耗材/蛋卷桌)')"
            )
            if cur.rowcount:  # 仅在首次执行（标记不存在时）
                _pid = cur.execute("SELECT id FROM packages WHERE name='9-10人餐'").fetchone()
                if _pid:
                    pid = _pid["id"]
                    # 工具：蛋卷桌 = 3
                    cur.execute(
                        "UPDATE package_tools SET per_package=3 "
                        "WHERE package_id=? AND tool_id=(SELECT id FROM tools WHERE name='蛋卷桌')",
                        (pid,))
                    # 耗材：name -> (per_package, portion_count)
                    _consum = {
                        "油": (300, 2),          # 2份(150ml×2)
                        "三格底料盒": (12, 1),
                        "纸杯": (12, 1),
                        "筷子": (12, 1),
                        "勺子": (3, 1),
                        "围裙": (10, 1),
                        "一次性桌布": (3, 1),
                        "垃圾袋": (3, 1),
                        "纸巾": (2, 1),
                    }
                    for _nm, (_pp, _pc) in _consum.items():
                        cur.execute(
                            "UPDATE package_ingredients SET per_package=?, portion_count=? "
                            "WHERE package_id=? AND ingredient_id=(SELECT id FROM ingredients WHERE name=?)",
                            (_pp, _pc, pid, _nm))
                    print("[迁移] 9-10人餐固定标配清单已对齐用户规格")
        except Exception as _e:
            print("[迁移] 9-10人餐固定标配清单对齐跳过：", _e)

        # 一次性迁移（2026-12-04）：牛肋条→薄裙（替代品）+ 6种肉成本对齐用户给价。
        # 用户定：薄裙是牛肋条的替代品，从底层菜单完全替换；成本(元/公斤)：
        #   薄裙66 / 梅花肉24 / 牛骰子69 / 松板肉27 / 薄荷拌牛肉59 / 肥牛75。
        # 线上库食材 id10=牛肋条 → 改名薄裙、成本0.097→0.066；薄荷拌牛肉0.06→0.059。
        # 其余4种(肥牛0.075/梅花肉0.024/松板肉0.027/牛骰子0.069)线上已是用户值，无需改。
        # seed.py 已同步（防重灌库回退）；这里用 settings 标记保证线上库只跑一次。
        try:
            cur.execute(
                "INSERT OR IGNORE INTO settings (key,value,note) "
                "VALUES ('mig_beef_rename_cost_20261204','1','一次性迁移：牛肋条→薄裙+6种肉成本对齐用户给价')"
            )
            if cur.rowcount:
                cur.execute("UPDATE ingredients SET name='薄裙', cost=0.066 WHERE name='特选谷饲180天牛肋条'")
                cur.execute("UPDATE ingredients SET cost=0.059 WHERE name='薄荷拌牛肉'")
                print("[迁移] 牛肋条→薄裙+成本对齐完成")
        except Exception as _e:
            print("[迁移] 薄裙替换跳过：", _e)

        # 一次性迁移（2026-12-04 补）：薄裙类目 beef —— 用户要「在任何位置直接替换牛肋条，含类目/顺序」。
        # 牛肋条原名带"牛"，_subcategorize_meat 靠名字归 beef；薄裙没"牛"字会落 other。
        # 正解=底层 category 直接设 beef（一次性，所有按 category 分组的地方都跟随，不再依赖名字判断）。
        # 用独立标记，确保上面改名迁移已跑过的库也会补这一步。
        try:
            cur.execute(
                "INSERT OR IGNORE INTO settings (key,value,note) "
                "VALUES ('mig_boqun_cat_20261204','1','一次性迁移：薄裙类目设beef(替代牛肋条，含类目/顺序)')"
            )
            if cur.rowcount:
                cur.execute("UPDATE ingredients SET category='beef' WHERE name='薄裙'")
                print("[迁移] 薄裙类目→beef 完成")
        except Exception as _e:
            print("[迁移] 薄裙类目跳过：", _e)

        # 一次性迁移（2026-11-01 折旧功能）：给 8 件装备填上默认预计寿命（使用场次）。
        # 寿命=0 表示不折旧（不会自动算进成本）；这里只对「当前 lifespan=0」的工具填默认，
        # 已手动设过寿命的不覆盖。用独立 settings 标记保证只跑一次。
        try:
            cur.execute(
                "INSERT OR IGNORE INTO settings (key,value,note) "
                "VALUES ('mig_tools_lifespan_20261101','1','一次性迁移：给装备填默认预计寿命(使用场次)，用于折旧摊销')"
            )
            if cur.rowcount:  # 仅在首次执行（标记不存在时）
                # 默认寿命（使用场次）：用户 2026-11-02 确认的「示意更换频次」，非精确测量
                _TOOL_LIFESPAN = {
                    "天幕": 20, "蛋卷桌": 15, "椅子": 15, "卡式炉": 10,
                    "烤盘": 10, "燃气罐": 1, "夹子": 4, "剪刀": 4,
                }
                for _nm, _lf in _TOOL_LIFESPAN.items():
                    cur.execute(
                        "UPDATE tools SET lifespan=? WHERE name=? AND (lifespan IS NULL OR lifespan=0)",
                        (_lf, _nm))
                print("[迁移] 装备默认寿命已填（折旧摊销用）")
        except Exception as _e:
            print("[迁移] 装备默认寿命填充跳过：", _e)

        # 一次性迁移（2026-11-20）：三样食材单位口径修正（用户定）。只改「显示/采购口径」，
        # 不改 cost(每基础单位成本) → 每单食材成本总额完全不变。
        #   · 奶香小馒头：基础单位仍是「个」(cost=0.27/个、套餐用量8个不变)，采购口径改「份」，
        #     1份=8个(factor=8) → 财务页显示「¥2.16/份」(原来只能看到 0.27/个、没有按份价格)。
        #   · 包浆豆腐：基础单位仍是「份」(cost=2.25/份不变)，采购口径改「袋」，1袋=2份(factor=2)
        #      → 财务页显示「¥4.50/袋」(采购按袋、出餐半袋一份)。
        #   · 1.25L可乐雪碧任选 → 改名「饮料」(2L/瓶)，单位/成本/套餐用量都不动。
        try:
            cur.execute(
                "INSERT OR IGNORE INTO settings (key,value,note) "
                "VALUES ('mig_menu_units_20261120','1','一次性迁移：馒头按份(1份8个)、豆腐按袋(1袋2份)、可乐雪碧改名饮料(2L)')"
            )
            if cur.rowcount:
                cur.execute("UPDATE ingredients SET purchase_unit='份', purchase_factor=8 WHERE name='奶香小馒头'")
                cur.execute("UPDATE ingredients SET purchase_unit='袋', purchase_factor=2 WHERE name='包浆豆腐'")
                cur.execute("UPDATE ingredients SET name='饮料一瓶' WHERE name='1.25L可乐雪碧任选'")
                print("[迁移] 三样食材单位口径已修正（馒头按份/豆腐按袋/饮料2L）")
        except Exception as _e:
            print("[迁移] 三样食材单位口径修正跳过：", _e)

        # 一次性迁移 v2（2026-11-20 修正上面的 v1）：馒头「每份8个」应写在 *每份数量* 字段(portion_grams=8)，
        # 采购单位仍是「个」、每个 ¥0.27（第一行）；v1 错把它改成采购单位「份」、factor=8，
        # 把第一行的「每个多少钱」弄丢了。用户明确：第一行=采购单位(每个价)，第二行=每份8个。
        # 用**新标记**确保已跑过 v1 的线上库也执行这次修正。
        try:
            cur.execute(
                "INSERT OR IGNORE INTO settings (key,value,note) "
                "VALUES ('mig_menu_units_v2_20261120','1','一次性迁移v2：馒头恢复采购单位=个、每份8个写portion_grams（修正v1错误）')"
            )
            if cur.rowcount:
                cur.execute("UPDATE ingredients SET purchase_unit='个', purchase_factor=1, portion_grams=8 WHERE name='奶香小馒头'")
                print("[迁移] 馒头单位口径已修正（第一行每个价、第二行每份8个）")
        except Exception as _e:
            print("[迁移] 馒头单位口径修正v2跳过：", _e)

        # 一次性迁移 v3（2026-11-20）：饮料菜名定稿为「饮料一瓶」（用户明确：不是「饮料」也不是「饮料(2L)」）。
        # 兼容三种旧名：原始「1.25L可乐雪碧任选」、我中途误改的「饮料」/「饮料(2L)」。新标记确保线上一定执行。
        try:
            cur.execute(
                "INSERT OR IGNORE INTO settings (key,value,note) "
                "VALUES ('mig_drink_name_v3_20261120','1','一次性迁移v3：饮料菜名定稿为「饮料一瓶」')"
            )
            if cur.rowcount:
                cur.execute("UPDATE ingredients SET name='饮料一瓶' "
                            "WHERE name IN ('1.25L可乐雪碧任选','饮料','饮料(2L)')")
                print("[迁移] 饮料菜名已定稿为「饮料一瓶」")
        except Exception as _e:
            print("[迁移] 饮料菜名修正v3跳过：", _e)

        # 一次性迁移 v4（2026-11-20）：基础菜单里「饮料一瓶」所有套餐份数统一为 1 份（用户定）。
        # 此前 9-10人餐是2瓶（seed 里 5-6/7-8/9-10 都是2，线上库被人改过部分为1）——统一成每人餐1瓶。
        # 只改 ingredient_id=35（饮料，主键稳定、不受改名的中间态影响），新标记确保线上一定执行。
        try:
            cur.execute(
                "INSERT OR IGNORE INTO settings (key,value,note) "
                "VALUES ('mig_drink_qty_v4_20261120','1','一次性迁移v4：饮料一瓶所有套餐份数统一为1')"
            )
            if cur.rowcount:
                cur.execute("UPDATE package_ingredients SET per_package=1 WHERE ingredient_id=35")
                print("[迁移] 饮料一瓶各套餐份数已统一为1")
        except Exception as _e:
            print("[迁移] 饮料份数修正v4跳过：", _e)

        # 门店支出台账（2026-10-08 加）：散落各渠道的支出统一记这里，可文字识别导入，
        # 标记「是否计入成本」后联动财务页利润。结构对齐「资金用途明细表」。
        #   expenses            —— 每笔支出一条
        #   expense_statements  —— 一次粘贴的渠道账单原文（微信/支付宝/淘宝…）
        #   expense_statement_lines —— 账单拆出的每一行，记录是否已记成支出（对账进度）
        cur.execute("""
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                use_date TEXT,                 -- 使用日期 YYYY-MM-DD
                channel TEXT,                  -- 渠道：微信/支付宝/淘宝/1688/银行/现金/其他
                merchant TEXT,                 -- 供应商/商户/购物人
                item_name TEXT,                -- 物料名称
                cat1 TEXT,                     -- 分类一（食材采购/厨房设备/场地相关/其他）
                cat2 TEXT,                     -- 分类二（牛肉/猪肉/…）
                menu_item TEXT,                -- 菜单对应品名（C8：摊回具体菜/食材）
                ingredient_id INTEGER,         -- 关联食材 id（可空）
                spec TEXT,                     -- 规格
                qty REAL,                      -- 数量
                unit_price REAL,               -- 单价
                amount REAL NOT NULL DEFAULT 0,-- 付款总额（实付）
                is_cost INTEGER NOT NULL DEFAULT 1,  -- 是否计入成本 1/0
                cost_kind TEXT,                -- 成本归类 food/outsource/fuel/labor/consume/other
                batch TEXT,                    -- 批次（第几批报销）
                note TEXT,
                statement_id INTEGER,          -- 来自哪个渠道对账
                statement_line_no INTEGER,     -- 对应账单哪一行
                raw_text TEXT,                 -- 原始文本（回溯用）
                created_by INTEGER,
                created_by_name TEXT,
                created_at TEXT DEFAULT (datetime('now','localtime')),
                deleted_at TEXT,               -- 软删除
                FOREIGN KEY (ingredient_id) REFERENCES ingredients(id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_expenses_date ON expenses(use_date)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_expenses_stmt ON expenses(statement_id)")

        # 对齐原版「附件3 资金用途明细表」：补 供应商/购物人/用途 等列（幂等，已存在则忽略）
        for _col, _typ in [("buyer", "TEXT"), ("purpose", "TEXT")]:
            try:
                cur.execute("ALTER TABLE expenses ADD COLUMN %s %s" % (_col, _typ))
            except Exception:
                pass

        cur.execute("""
            CREATE TABLE IF NOT EXISTS expense_statements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT,
                raw_text TEXT,
                line_count INTEGER NOT NULL DEFAULT 0,
                created_by INTEGER,
                created_by_name TEXT,
                created_at TEXT DEFAULT (datetime('now','localtime'))
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS expense_statement_lines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                statement_id INTEGER NOT NULL,
                line_no INTEGER NOT NULL,
                raw_line TEXT,
                parsed_date TEXT,
                parsed_merchant TEXT,
                parsed_amount REAL,
                matched_expense_id INTEGER,    -- 已记成哪条支出；NULL=还没记（对账进度）
                FOREIGN KEY (statement_id) REFERENCES expense_statements(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_stmt_lines_sid ON expense_statement_lines(statement_id)")

        # ---- 分店模式：种子门店 + 历史回填（幂等）----
        try:
            cur.execute("INSERT OR IGNORE INTO stores (id,name,type,profit_share_pct) VALUES (1,'总店','HEAD',20)")
            cur.execute("INSERT OR IGNORE INTO stores (id,name,type,profit_share_pct) VALUES (2,'分店A','BRANCH',20)")
            # 历史订单全部归总店自营（获客店=出餐店=总店）
            cur.execute("UPDATE orders SET acquiring_store_id=1, fulfilling_store_id=1 "
                        "WHERE acquiring_store_id IS NULL OR fulfilling_store_id IS NULL")
            # 历史账号全部归总店
            cur.execute("UPDATE users SET store_id=1 WHERE store_id IS NULL")
            # 历史成本归属到对应订单的出餐店（拿不到则归总店）
            cur.execute("UPDATE order_costs SET store_id=COALESCE("
                        "(SELECT fulfilling_store_id FROM orders WHERE orders.id=order_costs.order_id),1) "
                        "WHERE store_id IS NULL")
            print("[迁移] 门店种子+历史回填完成")
        except Exception as _e:
            print("[迁移] 门店种子/回填跳过：", _e)

        # ---- 收尾回填（必须放在所有表都建好之后）----
        backfill_purchase(cur)
        backfill_contact_in_address(cur)      # 补回被吞进地址里的联系人

        conn.commit()
    print(f"[OK] 数据库已初始化: {DB_PATH}")


def backfill_purchase(cur):
    """回填"采购口径"三列（幂等，只补空的）。

    ⚠️ 必须在**所有表建好之后**调（`package_ingredients` 比 `ingredients` 晚建）；
    而且**新建库走 seed 造完食材后要再调一次**——否则那些食材的 purchase_unit 一直是空
    （init_db 时表还是空的，回填等于没跑）。
    """
    # 食材的采购口径：g→公斤、ml→升（系数 1000），其余（个/瓶/包/份…）1:1
    cur.execute("""UPDATE ingredients SET purchase_unit =
                     CASE WHEN unit='g' THEN '公斤' WHEN unit='ml' THEN '升' ELSE unit END
                   WHERE purchase_unit IS NULL OR purchase_unit=''""")
    cur.execute("""UPDATE ingredients SET purchase_factor =
                     CASE WHEN unit='g' THEN 1000 WHEN unit='ml' THEN 1000 ELSE 1 END
                   WHERE purchase_factor IS NULL OR purchase_factor<=0""")
    # 每份克数：取配方里"套餐用量 ÷ 份数"（同一食材各套餐一致）
    cur.execute("""
        UPDATE ingredients SET portion_grams = (
            SELECT ROUND(pi.per_package * 1.0 / NULLIF(pi.portion_count, 0), 2)
            FROM package_ingredients pi
            WHERE pi.ingredient_id = ingredients.id AND pi.portion_count > 0
            ORDER BY pi.id LIMIT 1
        )
        WHERE unit='g' AND (portion_grams IS NULL OR portion_grams<=0)
    """)


def backfill_contact_in_address(cur):
    """补回"被吞进地址里的联系人"（幂等，只补联系人是空的那批）。

    背景：早期批量导入时，有些文本的换行符被压成了一个字母 n，
    于是「预约地址:青龙湖二期n客户姓名，董永波先生」整段被当成地址存下来，
    客户姓名既没进 contact_name，还混在地址里（10.7 董永波那单就是这么坏的）。
    这里把名字从地址里摘出来补回 contact_name，地址只留真正的地址部分。
    """
    import re as _re
    try:
        rows = cur.execute(
            "SELECT id, address FROM orders "
            "WHERE (contact_name IS NULL OR TRIM(contact_name)='') "
            "  AND address IS NOT NULL AND address<>'' "
            "  AND (address LIKE '%客户姓名%' OR address LIKE '%联系人%')").fetchall()
    except Exception:
        return
    n = 0
    for r in rows:
        addr = r["address"] or ""
        m = _re.search(r"(客户姓名|联系人)\s*[：:，,]?\s*(.+)", addr)
        if not m:
            continue
        name = (m.group(2) or "").strip().strip('"').strip()
        if not name:
            continue
        newaddr = addr[:m.start()].strip().rstrip("，,：:").strip()
        cur.execute("UPDATE orders SET contact_name=?, address=? WHERE id=?",
                    (name, newaddr, r["id"]))
        n += 1
    if n:
        print("[migrate] 补回 %d 单被吞进地址里的联系人" % n)
    # 同一批导入还带来备注里多余的引号（"备注:无"""）→ 一并擦掉（幂等）
    try:
        cur.execute("UPDATE orders SET note = TRIM(REPLACE(note, '\"', '')) "
                    "WHERE note IS NOT NULL AND note LIKE '%\"%'")
    except Exception:
        pass


if __name__ == "__main__":
    init_db()
