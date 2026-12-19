# pages/admin/exchange.py
"""商品管理：完整对齐桌面端学豆商城（home_page_change_score.py + db_module.purchase_exchange_item）。

桌面商城读取的 exchange_items 字段：
name / category / description / points_required / time_score / image_path /
stock_quantity / status / change_level / exchange_days / exchange_weekdays /
exchange_start_time / exchange_end_time / currency_type / diamond_price /
grant_item_id / grant_quantity / grant_pool

本页可维护全部运营字段：
- 计价货币：bean（学豆）/ diamond（晶钻），两套单价分别维护，商城按 currency_type 取价；
- 发放方式：不发 / 固定道具（grant_item_id + grant_quantity）/ 加权随机奖池（grant_pool）；
- 道具来源实时读取 items 表，不硬编码名字，新增道具后下拉自动出现。
"""
import asyncio
import datetime
import hashlib
import json
import re

import flet as ft

from .base import AdminBaseTab

# 分类表读不到时的兜底，与桌面端 load_default_categories() 完全一致
DEFAULT_CATEGORIES = [
    (1, "电脑时长"),
    (2, "卡券"),
    (3, "虚拟道具"),
    (4, "宝箱礼包"),
    (5, "现实奖励"),
]
CATEGORY_MAP = dict(DEFAULT_CATEGORIES)
STATUS_NAMES = {1: '上架', 0: '下架'}
WEEKDAY_NAMES = {1: '一', 2: '二', 3: '三', 4: '四', 5: '五', 6: '六', 7: '日'}
TIME_SCORE_CATEGORY = 1  # 电脑时长
VIRTUAL_ITEM_CATEGORY = 3  # 虚拟道具

# 与桌面端 purchase_exchange_item / home_page_change_score 的取值保持一致
CURRENCY_LABELS = [('bean', '学豆'), ('diamond', '晶钻')]
GRANT_MODE_LABELS = [('none', '不发放'), ('item', '固定道具'), ('pool', '随机奖池')]
CURRENCY_NAMES = dict(CURRENCY_LABELS)
GRANT_MODE_NAMES = dict(GRANT_MODE_LABELS)

# 商城会自动补种/改价的系统商品（见 db_module.ensure_care_shop_items /
# ensure_egg_shop_items），后台改这些字段下次打开商城会被覆盖。
CARE_GRANT_IDS = {1012: '暖石', 1013: '冰块', 1014: '翻蛋夹', 1015: '八音盒'}
SYSTEM_EGG_NAME = '随机孵化蛋'


def care_daily_price(grant_id, date_text=None, min_price=50, max_price=100):
    """照料道具当日随机价，逐字对齐桌面端 db_module.care_daily_price。

    桌面端每次打开商城都会用这个函数重算 points_required，
    所以 App 里显示「当前价」也必须用同一算法，不能直接读库里的旧值
    （后台当天改过区间时，库里的值是昨天/改区间前算的）。
    """
    day = date_text or datetime.datetime.now().strftime('%Y-%m-%d')
    try:
        low = max(1, int(min_price))
    except (TypeError, ValueError):
        low = 50
    try:
        high = max(low, int(max_price))
    except (TypeError, ValueError):
        high = 100
    digest = hashlib.md5(f"care:{int(grant_id)}:{day}".encode('utf-8')).hexdigest()
    return low + int(digest[:8], 16) % (high - low + 1)


def _system_managed_note(item):
    """系统托管商品提示：这些行的币种/发放/限售由商城初始化代码覆盖。"""
    if not item:
        return ''
    grant_id = _safe_int(item.get('grant_item_id'))
    if grant_id in CARE_GRANT_IDS:
        return ("系统托管：币种固定学豆，发放/限售由商城同步；"
                "价格可在下方「价格模式」选择每日随机或固定价。")
    if str(item.get('name') or '') == SYSTEM_EGG_NAME:
        return ("系统托管：随机孵化蛋由商城补种，币种固定晶钻、奖池与限售会被同步；"
                "晶钻价与库存可保留。")
    return ''


def _safe_int(value, default=0):
    try:
        if value is None or str(value).strip() == '':
            return default
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _status_name(val):
    """状态值转名称，None/未知统一视为下架"""
    if val is None:
        return '下架'
    try:
        return STATUS_NAMES.get(int(val), '下架')
    except (ValueError, TypeError):
        return '下架'


def _normalize_time(text, field_name):
    """把 8:5 / 08:05 / 08:05:00 统一成 HH:mm:ss；空串返回 None（入库 NULL）。"""
    raw = (text or '').strip()
    if not raw:
        return None, None
    parts = raw.split(':')
    if len(parts) not in (2, 3):
        return None, f"{field_name}格式应为 HH:mm 或 HH:mm:ss"
    try:
        hour = int(parts[0])
        minute = int(parts[1])
        second = int(parts[2]) if len(parts) == 3 else 0
    except ValueError:
        return None, f"{field_name}必须是数字"
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None, f"{field_name}超出范围（00:00:00 - 23:59:59）"
    return f"{hour:02d}:{minute:02d}:{second:02d}", None


def _normalize_weekdays(text):
    """1-7 逗号分隔；去空格、去重、升序。空串表示不限。"""
    raw = (text or '').strip()
    if not raw:
        return "", None
    days = []
    for part in raw.split(','):
        part = part.strip()
        if not part:
            return None, "限售星期不能有空值"
        try:
            day = int(part)
        except ValueError:
            return None, "限售星期必须是 1-7 的数字，用逗号分隔"
        if day < 1 or day > 7:
            return None, "限售星期必须是 1-7 之间的数字"
        if day not in days:
            days.append(day)
    return ",".join(str(d) for d in sorted(days)), None


def _parse_grant_pool(raw):
    """解析 grant_pool，口径与 db_module._parse_grant_pool 一致。

    只接受 {"mode": "weighted", "pool": [{"item_id":int, "weight":int, "name":str}]}，
    item_id / weight 非正的条目丢弃。
    """
    if not raw:
        return []
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    entries = []
    for entry in data.get('pool') or []:
        try:
            item_id = int(entry.get('item_id') or 0)
            weight = int(entry.get('weight') or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if item_id <= 0 or weight <= 0:
            continue
        entries.append({
            'item_id': item_id,
            'weight': weight,
            'name': str(entry.get('name') or ''),
        })
    return entries


def _dump_grant_pool(entries):
    """生成桌面端可直接消费的 grant_pool JSON；结构固定为 weighted。"""
    return json.dumps(
        {"mode": "weighted", "pool": entries},
        ensure_ascii=False, separators=(",", ":"))


# 照料道具描述里的价格段，保存时按当前模式就地替换，避免描述说随机价、
# 实际却是固定价这种自相矛盾。
_PRICE_SEG_PATTERN = re.compile(
    r"(?:每天\s*\d+\s*[–\-]\s*\d+\s*学豆随机价|固定价\s*\d+\s*学豆)")


def _sync_price_desc(desc, segment, append_if_missing=False):
    """只替换描述里的价格段，运营写的其他文案原样保留。

    append_if_missing：描述里原本没有价格段时补一段（固定价必须带
    「固定价 X 学豆」，否则学生端会判定未就绪，把整段描述重写成模板）。
    """
    if not desc:
        return segment if append_if_missing else desc
    if _PRICE_SEG_PATTERN.search(desc):
        return _PRICE_SEG_PATTERN.sub(segment, desc, count=1)
    if append_if_missing:
        return f"{desc.rstrip(' ·')} · {segment}"
    return desc


class ExchangeManagementTab(AdminBaseTab):
    """商品管理：分类/状态显示名字，计价货币与发放道具均可配置"""

    def __init__(self, page):
        super().__init__(page)
        self._list_view = None
        self._categories = list(DEFAULT_CATEGORIES)
        self._items = []          # 背包物品定义（items 表）
        self._item_map = {}       # id -> name
        self._price_cols_ready = False

    def _ensure_price_columns(self):
        """幂等补 price_mode / price_min / price_max 三列（与桌面端同结构）。

        DDL 是写死的常量，不含外部输入；已经存在时 Turso 会报 duplicate column，
        直接忽略即可，不影响后续读写。
        """
        if self._price_cols_ready:
            return
        failed = False
        for column, ddl in (
            ("price_mode", "TEXT NOT NULL DEFAULT 'auto'"),
            ("price_min", "INTEGER NOT NULL DEFAULT 50"),
            ("price_max", "INTEGER NOT NULL DEFAULT 100"),
        ):
            try:
                self.db.execute(
                    f"ALTER TABLE exchange_items ADD COLUMN {column} {ddl}")
            except Exception as e:
                # 已存在是正常情况；网络/权限失败则保留标记，下次进入再补，
                # 否则后续保存会因缺列直接报错且不再重试。
                if 'duplicate' in str(e).lower():
                    continue
                failed = True
        if not failed:
            self._price_cols_ready = True

    def build(self):
        self._list_view = ft.ListView(spacing=2, expand=True)
        return ft.Column([
            ft.Row([
                ft.Text("商品管理", size=16, weight=ft.FontWeight.BOLD,
                        color=ft.Colors.BLUE_800, expand=True),
                self._action_button("添加商品", ft.Icons.ADD, self._add_item,
                                    ft.Colors.GREEN_600),
            ]),
            self._list_view,
        ], spacing=8, expand=True)

    async def load_data(self):
        await self._load_items()

    async def _load_items(self):
        await asyncio.sleep(0.05)

        def _query():
            try:
                self._ensure_price_columns()
                items = self.db.fetch_all(
                    "SELECT * FROM exchange_items ORDER BY category, id")
                try:
                    cats = self.db.fetch_all(
                        "SELECT items_type_id, items_type_name "
                        "FROM exchange_items_type_name ORDER BY items_type_id")
                except Exception:
                    cats = []
                try:
                    # 发放道具必须从 items 表实时读，新增道具后下拉自动出现
                    defs = self.db.fetch_all(
                        "SELECT id, name, category, quality FROM items "
                        "ORDER BY category, id")
                except Exception:
                    defs = []
                return items, cats, defs, None
            except Exception as e:
                return None, [], [], str(e)

        rows, cats, defs, err = await asyncio.to_thread(_query)
        if err:
            self.snack(f"加载失败: {err}")
            return

        if cats:
            self._categories = [
                (_safe_int(c.get('items_type_id')), str(c.get('items_type_name') or ''))
                for c in cats if c.get('items_type_name')
            ]
        self._items = [
            {
                'id': _safe_int(d.get('id')),
                'name': str(d.get('name') or ''),
                'category': str(d.get('category') or ''),
                'quality': str(d.get('quality') or ''),
            }
            for d in (defs or []) if _safe_int(d.get('id')) > 0
        ]
        self._item_map = {it['id']: it['name'] for it in self._items}
        cat_map = dict(self._categories)

        tiles = []
        for r in rows or []:
            cat_name = cat_map.get(_safe_int(r.get('category')),
                                   f"分类{r.get('category')}")
            on_sale = str(r.get('status')) == '1'
            price = self._price_text(r)
            stock = r.get('stock_quantity')
            stock_text = '库存不限' if stock is None else f"库存:{stock}"
            detail = f"{cat_name} · {price} · {stock_text}"
            if _system_managed_note(r):
                detail += " · 系统托管"
            if _safe_int(r.get('category')) == TIME_SCORE_CATEGORY:
                detail += f" · {_safe_int(r.get('time_score'))}分钟"
            limit = self._limit_text(r)
            grant = self._grant_text(r)
            subtitle = [
                ft.Text(detail, size=9, color=ft.Colors.GREY_500),
                ft.Text(limit, size=9, color=ft.Colors.GREY_400),
            ]
            if grant:
                subtitle.append(
                    ft.Text(grant, size=9, color=ft.Colors.TEAL_600))

            tiles.append(self._list_tile(
                ft.Icon(ft.Icons.SHOPPING_BAG,
                        color=ft.Colors.PURPLE_500 if on_sale else ft.Colors.GREY_400),
                ft.Row([
                    ft.Text(f"{r.get('name','')}", size=12,
                            weight=ft.FontWeight.W_600, expand=True),
                    self._onoff_chip(r.get('status'), "上架", "下架"),
                ], spacing=4),
                ft.Column(subtitle, spacing=0, tight=True),
                trailing=ft.Row([
                    ft.IconButton(ft.Icons.DELETE, icon_size=16,
                                  icon_color=ft.Colors.RED_400,
                                  on_click=lambda e, item=r: self._delete_item(item)),
                ], spacing=0),
                on_click=lambda e, item=r: self._edit_item(item),
            ))

        if not tiles:
            tiles.append(self._empty("暂无商品"))
        self._list_view.controls = tiles
        self.page.update()

    @staticmethod
    def _price_text(item):
        """桌面商城按 currency_type 取价：diamond 看 diamond_price，其余看学豆。"""
        if str(item.get('currency_type') or 'bean') == 'diamond':
            return f"{_safe_int(item.get('diamond_price'))}晶钻"
        price = _safe_int(item.get('points_required'))
        grant_id = _safe_int(item.get('grant_item_id'))
        mode = str(item.get('price_mode') or 'auto').strip().lower()
        if grant_id in CARE_GRANT_IDS:
            if mode == 'auto':
                low = _safe_int(item.get('price_min'), 50) or 50
                high = _safe_int(item.get('price_max'), 100) or 100
                today_price = care_daily_price(grant_id, None, low, high)
                stale = '' if today_price == price else f"，库中存 {price} 待商城刷新"
                return f"{today_price}学豆（今日价，{low}–{high}随机{stale}）"
            return f"{price}学豆（固定价）"
        return f"{price}学豆"

    @staticmethod
    def _limit_text(item):
        days = item.get('exchange_days')
        day_text = '不限' if days is None else f"{_safe_int(days)}天"
        weekdays = str(item.get('exchange_weekdays') or '').strip()
        if weekdays:
            names = []
            for part in weekdays.split(','):
                day = _safe_int(part, -1)
                if day in WEEKDAY_NAMES:
                    names.append(WEEKDAY_NAMES[day])
            week_text = '周' + '/'.join(names) if names else weekdays
        else:
            week_text = '每天'
        start = str(item.get('exchange_start_time') or '').strip()
        end = str(item.get('exchange_end_time') or '').strip()
        if start or end:
            # 数据库里可能有 23:20:00.000 这种毫秒格式，只取前 5 位展示
            time_text = f"{start[:5] or '00:00'}-{end[:5] or '24:00'}"
        else:
            time_text = '全天'
        return f"限售：{day_text} · {week_text} · {time_text}"

    def _grant_text(self, item):
        """列表展示发放口径：固定道具 / 加权奖池，两者都没有则留空。"""
        pool = _parse_grant_pool(item.get('grant_pool'))
        if pool:
            parts = []
            for entry in pool[:4]:
                name = entry['name'] or self._item_map.get(entry['item_id'], f"#{entry['item_id']}")
                parts.append(f"{name}{entry['weight']}")
            tail = " …" if len(pool) > 4 else ""
            return f"奖池：{len(pool)}种 · " + "/".join(parts) + tail
        grant_id = _safe_int(item.get('grant_item_id'))
        grant_qty = _safe_int(item.get('grant_quantity'))
        if grant_id > 0 and grant_qty > 0:
            name = self._item_map.get(grant_id, f"#{grant_id}")
            return f"发放：{name} ×{grant_qty}"
        return ""

    # ---------------- 表单 ----------------

    def _add_item(self, e=None):
        self._open_form(None)

    def _edit_item(self, item):
        self._open_form(item)

    def _item_options(self, current_id=None):
        """道具下拉：手机端宽度有限，文案用「名称（#id）」保证不截断。"""
        options = []
        known = set()
        for it in self._items:
            key = str(it['id'])
            label = f"{it['name']}（#{it['id']}）"
            options.append(ft.dropdown.Option(key=key, text=label))
            known.add(it['id'])
        cur = _safe_int(current_id)
        if cur > 0 and cur not in known:
            options.append(ft.dropdown.Option(
                key=str(cur), text=f"已失效道具（#{cur}）"))
        return options

    def _open_form(self, item):
        is_edit = item is not None
        orig_price_bean = _safe_int((item or {}).get('points_required'))
        orig_price_diamond = _safe_int((item or {}).get('diamond_price'))
        orig_grant_id = _safe_int((item or {}).get('grant_item_id'))
        orig_grant_qty = _safe_int((item or {}).get('grant_quantity'))
        # 照料道具（暖石/冰块/翻蛋夹/八音盒）由商城初始化代码托管：
        # 币种固定学豆，价格支持「每日随机」与「固定价」两种模式。
        is_care_item = orig_grant_id in CARE_GRANT_IDS
        # 系统补种商品（照料四件套 + 随机孵化蛋）靠「名称+分类」识别：
        # 改名/改分类后学生端会认不出来，下次补种就多出一条同名商品，故锁死这两项。
        is_system_egg = (is_edit
                         and str((item or {}).get('name') or '').strip() == SYSTEM_EGG_NAME)
        is_system_item = is_care_item or is_system_egg
        cur_currency = str((item or {}).get('currency_type') or 'bean')
        if is_care_item:
            cur_currency = 'bean'
        elif cur_currency not in ('bean', 'diamond'):
            cur_currency = 'bean'
        cur_price_mode = str((item or {}).get('price_mode') or 'auto').strip().lower()
        if cur_price_mode not in ('auto', 'fixed'):
            cur_price_mode = 'auto'
        if not is_care_item:
            cur_price_mode = 'fixed'
        cur_min = _safe_int((item or {}).get('price_min'), 50) or 50
        cur_max = _safe_int((item or {}).get('price_max'), 100) or 100
        if cur_max < cur_min:
            cur_max = cur_min
        pool_entries = _parse_grant_pool((item or {}).get('grant_pool'))
        if pool_entries:
            orig_mode = 'pool'
        elif orig_grant_id > 0 and orig_grant_qty > 0:
            orig_mode = 'item'
        else:
            orig_mode = 'none'

        def _opt(key_val, label):
            return ft.dropdown.Option(key=str(key_val), text=str(label))

        def _text_value(key, default=''):
            if not is_edit:
                return str(default)
            val = item.get(key)
            return '' if val is None else str(val)

        # 时长字段（仅分类=电脑时长时显示）
        time_field = ft.TextField(
            label="时长(分钟)", value=_text_value('time_score', 0),
            keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True,
            visible=(_safe_int(item.get('category')) == TIME_SCORE_CATEGORY
                     if is_edit else True))

        cat_dd = ft.Dropdown(
            label="分类",
            value=str(_safe_int(item.get('category'), 1) if is_edit else 1),
            options=[_opt(k, v) for k, v in self._categories],
            border_radius=8, expand=True, disabled=is_system_item)

        name_tf = ft.TextField(
            label="商品名称", value=item.get('name') if is_edit else "",
            border_radius=8, expand=True, disabled=is_system_item)
        desc_tf = ft.TextField(
            label="商品描述", value=item.get('description') if is_edit else "",
            multiline=True, min_lines=2, max_lines=4, border_radius=8, expand=True)

        # ---- 计价：学豆 / 晶钻二选一，商城按 currency_type 取价 ----
        currency_dd = ft.Dropdown(
            label="计价货币",
            value=cur_currency,
            options=[_opt(k, v) for k, v in CURRENCY_LABELS],
            border_radius=8, expand=True, disabled=is_care_item)
        points_tf = ft.TextField(
            label="学豆单价", value=str(orig_price_bean if is_edit else 100),
            keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True)
        diamond_tf = ft.TextField(
            label="晶钻单价", value=str(orig_price_diamond if is_edit else 0),
            keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True)
        price_hint = ft.Text("", size=9, color=ft.Colors.GREY_600)

        # ---- 价格模式：只对系统托管的照料道具开放 ----
        # auto = 每天在 [下限, 上限] 之间按日期重新取价；fixed = 用「学豆单价」不再变。
        price_mode_dd = ft.Dropdown(
            label="价格模式",
            value=cur_price_mode,
            options=[_opt('auto', '每日随机价'), _opt('fixed', '固定价')],
            border_radius=8, expand=True, visible=is_care_item)
        # 两个输入框的显隐只由外层 price_range_row 控制；
# 若这里也按初始模式设 visible，切到随机价时会残留 False 导致不显示。
        price_min_tf = ft.TextField(
            label="随机下限", value=str(cur_min),
            keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True)
        price_max_tf = ft.TextField(
            label="随机上限", value=str(cur_max),
            keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True)
        price_mode_hint = ft.Text("", size=9, color=ft.Colors.GREY_600,
                                  visible=is_care_item)
        price_range_row = ft.Row([price_min_tf, price_max_tf], spacing=8,
                                 visible=is_care_item and cur_price_mode == 'auto')

        sys_note_text = ft.Text("", size=9, color=ft.Colors.AMBER_700)
        sys_note = _system_managed_note(item)
        if sys_note and is_system_item:
            sys_note += "名称与分类已锁定：学生端按「名称+分类」补种，改了会重复出新商品。"
        if sys_note:
            sys_note_text.value = sys_note
            sys_note_text.visible = True
        else:
            sys_note_text.visible = False

        def _apply_price_mode():
            """随机价时锁住学豆单价（由商城按日期算），固定价时放开手填。"""
            if not is_care_item:
                price_mode_dd.visible = False
                price_range_row.visible = False
                price_mode_hint.visible = False
                return
            random_on = (price_mode_dd.value or 'auto') == 'auto'
            price_mode_dd.visible = True
            price_range_row.visible = random_on
            price_mode_hint.visible = True
            if random_on:
                points_tf.disabled = True
                price_mode_hint.value = (
                    "每日随机价：商城每天在「下限–上限」之间重新取价，同一天内价格不变；"
                    "下方「学豆单价」是当前价，不用手改。")
            else:
                points_tf.disabled = False
                price_mode_hint.value = (
                    "固定价：按「学豆单价」出售，不再随日期变化；保存后立即生效。")
            price_mode_hint.color = ft.Colors.GREY_600

        def _apply_currency():
            is_diamond = (currency_dd.value == 'diamond')
            points_tf.disabled = is_diamond
            diamond_tf.disabled = not is_diamond
            if is_diamond:
                price_hint.value = ("晶钻商品：按「晶钻单价」扣钻；学豆单价保存时写 0。"
                                    "桌面商城与 App 都以 currency_type 判定币种。")
                price_hint.color = ft.Colors.AMBER_700
            else:
                price_hint.value = ("学豆商品：按「学豆单价」扣豆；晶钻单价保存时写 0。")
                price_hint.color = ft.Colors.GREY_600
            # 随机价会再次锁住学豆单价，必须放在最后
            _apply_price_mode()

        def on_currency_change(e):
            _apply_currency()
            self.page.update()

        def on_price_mode_change(e):
            _apply_price_mode()
            self.page.update()

        currency_dd.on_change = on_currency_change
        price_mode_dd.on_change = on_price_mode_change
        _apply_currency()

        stock_tf = ft.TextField(
            label="库存", value=_text_value('stock_quantity', 0),
            keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True)
        status_dd = ft.Dropdown(
            label="状态", value=str(_safe_int(item.get('status'), 1) if is_edit else 1),
            options=[_opt(k, v) for k, v in STATUS_NAMES.items()],
            border_radius=8, expand=True)
        level_tf = ft.TextField(
            label="兑换等级（0=不限）",
            value=_text_value('change_level', 1),
            keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True)
        days_tf = ft.TextField(
            label="限售天数（留空=365）",
            value=_text_value('exchange_days', 365),
            keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True)
        weekdays_tf = ft.TextField(
            label="限售星期（1-7，逗号分隔，留空=每天）",
            value=_text_value('exchange_weekdays', ""),
            border_radius=8, expand=True)
        start_tf = ft.TextField(
            label="限售开始时间（留空=00:00:00）",
            value=_text_value('exchange_start_time', "00:00:00"),
            border_radius=8, expand=True)
        end_tf = ft.TextField(
            label="限售结束时间（留空=23:59:59）",
            value=_text_value('exchange_end_time', "23:59:59"),
            border_radius=8, expand=True)
        image_tf = ft.TextField(
            label="商品图片路径/URL（可空）",
            value=_text_value('image_path', ""),
            border_radius=8, expand=True)

        # ---- 发放：不发放 / 固定道具 / 加权奖池，与 purchase_exchange_item 对齐 ----
        grant_mode_dd = ft.Dropdown(
            label="兑换后发放",
            value=orig_mode,
            options=[_opt(k, v) for k, v in GRANT_MODE_LABELS],
            border_radius=8, expand=True)

        grant_item_dd = ft.Dropdown(
            label="发放道具（items 表）",
            value=str(orig_grant_id) if orig_grant_id > 0 else None,
            options=self._item_options(orig_grant_id),
            border_radius=8, expand=True)
        grant_qty_tf = ft.TextField(
            label="每次发放数量", value=str(orig_grant_qty or 1),
            keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True)
        item_row = ft.Column([grant_item_dd, grant_qty_tf], spacing=8)

        pool_rows = ft.Column(spacing=6)

        def _remove_pool_row(row):
            if row in pool_rows.controls:
                pool_rows.controls.remove(row)
            self.page.update()

        def _add_pool_row(item_id=None, weight=None, notify=True):
            dd = ft.Dropdown(
                label="奖池道具", value=str(item_id) if item_id else None,
                options=self._item_options(item_id),
                border_radius=8, expand=True)
            wt = ft.TextField(
                label="权重", value=str(weight if weight is not None else 1),
                keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True)
            del_btn = ft.IconButton(ft.Icons.CLOSE, icon_size=16,
                                    icon_color=ft.Colors.RED_400)
            row = ft.Column([
                dd,
                ft.Row([wt, del_btn], spacing=4),
            ], spacing=4)
            del_btn.on_click = lambda e, r=row: _remove_pool_row(r)
            pool_rows.controls.append(row)
            if notify:
                self.page.update()

        for entry in pool_entries:
            _add_pool_row(entry['item_id'], entry['weight'], notify=False)

        pool_box = ft.Column([
            ft.Text("加权随机：每次兑换按权重抽 1 个，权重不必凑满 100。",
                    size=9, color=ft.Colors.GREY_600),
            pool_rows,
            ft.TextButton("+ 添加奖池道具", icon=ft.Icons.ADD,
                          on_click=lambda e: _add_pool_row()),
        ], spacing=4, visible=(orig_mode == 'pool'))

        grant_hint = ft.Text("", size=9, color=ft.Colors.GREY_600)

        def _apply_grant_mode():
            mode = grant_mode_dd.value or 'none'
            item_row.visible = (mode == 'item')
            pool_box.visible = (mode == 'pool')
            if mode == 'item':
                grant_hint.value = "兑换成功后按「数量 × 购买份数」发放到背包。"
                grant_hint.color = ft.Colors.GREY_600
            elif mode == 'pool':
                grant_hint.value = "每次兑换按权重随机抽 1 个，发到背包；权重不必凑满 100。"
                grant_hint.color = ft.Colors.GREY_600
            else:
                grant_hint.value = ("未配置发放：虚拟道具/宝箱礼包上架后兑换不会到账，"
                                    "桌面端购买会提示「商品未配置发放物品」。")
                grant_hint.color = ft.Colors.AMBER_700

        def on_grant_mode_change(e):
            _apply_grant_mode()
            self.page.update()

        grant_mode_dd.on_change = on_grant_mode_change
        _apply_grant_mode()

        def on_cat_change(e):
            is_time = _safe_int(cat_dd.value, 1) == TIME_SCORE_CATEGORY
            time_field.visible = is_time
            if not is_time:
                time_field.value = '0'
            # 新建虚拟道具商品时，默认走固定道具发放，避免存成“买了不到账”的商品
            if (not is_edit and _safe_int(cat_dd.value, 1) == VIRTUAL_ITEM_CATEGORY
                    and (grant_mode_dd.value or 'none') == 'none'):
                grant_mode_dd.value = 'item'
                _apply_grant_mode()
            self.page.update()

        cat_dd.on_change = on_cat_change

        controls = [
            name_tf, sys_note_text, desc_tf, cat_dd,
            currency_dd, points_tf, diamond_tf, price_hint,
            price_mode_dd, price_range_row, price_mode_hint,
            time_field,
            stock_tf, status_dd, level_tf, days_tf,
            weekdays_tf, start_tf, end_tf, image_tf,
            ft.Text("发放配置", size=11, weight=ft.FontWeight.W_600,
                    color=ft.Colors.BLUE_800),
            grant_mode_dd, grant_hint, item_row, pool_box,
        ]

        def do_submit(e):
            name = (name_tf.value or '').strip()
            if len(name) < 2:
                self.snack("商品名称不能少于 2 个字符")
                return
            desc = (desc_tf.value or '').strip()
            if not desc:
                self.snack("商品描述不能为空")
                return

            cat_id = _safe_int(cat_dd.value, 1)
            if is_system_item:
                # 输入框虽已禁用，仍以库里的原值为准，避免异常路径写坏识别键
                name = str(item.get('name') or name).strip()
                cat_id = _safe_int(item.get('category'), cat_id)
            status_id = _safe_int(status_dd.value, 1)
            stock = _safe_int(stock_tf.value, 0)
            level = _safe_int(level_tf.value, 0)
            days_raw = (days_tf.value or '').strip()
            # 照料道具固定学豆计价，其余商品按表单选择
            currency = 'bean' if is_care_item else (currency_dd.value or 'bean')
            price_mode = (price_mode_dd.value or 'auto') if is_care_item else 'fixed'
            price_min = cur_min
            price_max = cur_max
            if is_care_item:
                # 两种模式都保留输入框里的区间：固定价时区间不显示，
                # 但用户之前改过的值要存住，切回随机价时不会丢。
                txt_min = (price_min_tf.value or '').strip()
                txt_max = (price_max_tf.value or '').strip()
                if price_mode == 'auto':
                    # 随机价必须用输入框里的值，填错要当场报错，
                    # 不能悄悄回退成旧区间还提示「已保存」
                    if not txt_min.isdigit() or not txt_max.isdigit():
                        self.snack("随机价下限/上限只能填正整数")
                        return
                    raw_min, raw_max = int(txt_min), int(txt_max)
                    if raw_min <= 0 or raw_max <= 0:
                        self.snack("随机价下限/上限必须大于 0")
                        return
                    if raw_min > raw_max:
                        self.snack(f"随机价下限（{raw_min}）不能大于上限（{raw_max}）")
                        return
                    price_min, price_max = raw_min, raw_max
                else:
                    raw_min = _safe_int(txt_min, cur_min)
                    raw_max = _safe_int(txt_max, cur_max)
                    if raw_min > 0 and raw_max >= raw_min:
                        price_min, price_max = raw_min, raw_max

            # 货币与价格：只保留当前币种的价格，另一侧写 0，避免切换后残留误扣
            if is_care_item and price_mode == 'auto':
                # 每日随机价：区间可改，学豆单价由商城按新区间重算
                if price_min <= 0 or price_max <= 0:
                    self.snack("随机价下限/上限必须大于 0")
                    return
                if price_min > 999999 or price_max > 999999:
                    self.snack("随机价过大（上限 999999）")
                    return
                if price_min > price_max:
                    self.snack("随机价下限不能大于上限")
                    return
                price = care_daily_price(orig_grant_id, None, price_min, price_max)
                if price <= 0:
                    price = price_min
                if price > 999999:
                    self.snack("学豆单价过大（上限 999999）")
                    return
                diamond_price = 0
            elif currency == 'diamond':
                price = 0
                diamond_price = _safe_int(diamond_tf.value, -1)
                if diamond_price <= 0:
                    self.snack("晶钻单价必须大于 0")
                    return
                if diamond_price > 999999:
                    self.snack("晶钻单价过大（上限 999999）")
                    return
            else:
                price = _safe_int(points_tf.value, -1)
                diamond_price = 0
                if price <= 0:
                    self.snack("学豆单价必须大于 0")
                    return
                if price > 999999:
                    self.snack("学豆单价过大（上限 999999）")
                    return
            if stock < 0:
                self.snack("库存不能为负数")
                return
            if level < 0 or level > 100:
                self.snack("兑换等级只能是 0-100")
                return

            # 照料道具：描述里的价格段跟着当前模式改写，避免与实价矛盾
            if is_care_item:
                seg = (f"固定价 {price} 学豆" if price_mode == 'fixed'
                       else f"每天 {price_min}–{price_max} 学豆随机价")
                desc = _sync_price_desc(desc, seg, append_if_missing=(price_mode == 'fixed'))

            # 发放配置
            grant_mode = grant_mode_dd.value or 'none'
            grant_item_id = 0
            grant_qty = 0
            grant_pool = ''
            if grant_mode == 'item':
                grant_item_id = _safe_int(grant_item_dd.value, 0)
                grant_qty = _safe_int(grant_qty_tf.value, 0)
                if grant_item_id <= 0:
                    self.snack("请选择要发放的道具")
                    return
                if grant_item_id not in self._item_map:
                    self.snack("该道具已不在 items 表中，请重新选择")
                    return
                if grant_qty <= 0:
                    self.snack("每次发放数量必须大于 0")
                    return
            elif grant_mode == 'pool':
                entries = []
                seen = set()
                for row in pool_rows.controls:
                    try:
                        gid = _safe_int(row.controls[0].value, 0)
                        weight = _safe_int(row.controls[1].controls[0].value, 0)
                    except (IndexError, AttributeError):
                        continue
                    if gid <= 0:
                        self.snack("奖池里有未选择的道具")
                        return
                    if gid not in self._item_map:
                        self.snack(f"奖池道具 #{gid} 已不在 items 表中")
                        return
                    if gid in seen:
                        self.snack("奖池里同一道具只能出现一次")
                        return
                    if weight <= 0:
                        self.snack("奖池权重必须大于 0")
                        return
                    seen.add(gid)
                    entries.append({
                        'item_id': gid,
                        'weight': weight,
                        'name': self._item_map.get(gid, ''),
                    })
                if not entries:
                    self.snack("随机奖池至少要添加一个道具")
                    return
                grant_pool = _dump_grant_pool(entries)

            if days_raw == '':
                # 旧数据里 exchange_days 可能为 NULL：未改动就保留 NULL，不篡改历史商品；
                # 新建或主动清空则按桌面默认 365 天落库。
                if is_edit and item.get('exchange_days') is None:
                    days = None
                else:
                    days = 365
            else:
                days = _safe_int(days_raw, -1)
                if days < 0 or days > 9999:
                    self.snack("限售天数只能是 0-9999，留空表示默认 365 天")
                    return

            weekdays, err = _normalize_weekdays(weekdays_tf.value)
            if err:
                self.snack(err)
                return
            if not weekdays:
                # 空串在桌面商城会被判成“今天不可兑换”；新建默认每天，
                # 旧数据原本就是 NULL 的则保留 NULL。
                if is_edit and item.get('exchange_weekdays') is None:
                    weekdays = None
                else:
                    weekdays = "1,2,3,4,5,6,7"
            start_time, err = _normalize_time(start_tf.value, "限售开始时间")
            if err:
                self.snack(err)
                return
            end_time, err = _normalize_time(end_tf.value, "限售结束时间")
            if err:
                self.snack(err)
                return
            if is_edit:
                if start_time is None and item.get('exchange_start_time') is None:
                    start_time = None
                elif start_time is None:
                    start_time = "00:00:00"
                if end_time is None and item.get('exchange_end_time') is None:
                    end_time = None
                elif end_time is None:
                    end_time = "23:59:59"
            else:
                start_time = start_time or "00:00:00"
                end_time = end_time or "23:59:59"
            if start_time and end_time and start_time >= end_time:
                self.snack("限售开始时间必须早于结束时间")
                return

            # 桌面商城对 NULL 的限售字段会解析失败；上架商品必须补齐，避免上架后不可兑换
            if status_id == 1 and (days is None or weekdays is None
                                   or start_time is None or end_time is None):
                self.snack("上架商品必须填写限售天数、限售星期和开始/结束时间")
                return

            # 虚拟道具/宝箱礼包没配发放时只提示，不阻断保存（可先建草稿再补）
            time_score = _safe_int(time_field.value, 0) if cat_id == TIME_SCORE_CATEGORY else 0
            if time_score < 0:
                self.snack("时长不能为负数")
                return

            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            params = {
                'name': name,
                'category': cat_id,
                'description': desc,
                'points_required': price,
                'time_score': time_score,
                'image_path': (image_tf.value or '').strip(),
                'stock_quantity': stock,
                'status': status_id,
                'change_level': level,
                'exchange_days': days,
                'exchange_weekdays': weekdays,
                'exchange_start_time': start_time,
                'exchange_end_time': end_time,
                'currency_type': currency,
                'diamond_price': diamond_price,
                'price_mode': price_mode,
                'price_min': price_min,
                'price_max': price_max,
                'grant_item_id': grant_item_id,
                'grant_quantity': grant_qty,
                'grant_pool': grant_pool,
                'updated_at': now,
            }
            self._close_dialog(dlg)

            def do_save():
                if is_edit:
                    sets = ", ".join(f"{k}=?" for k in params)
                    self.db.execute(
                        f"UPDATE exchange_items SET {sets} WHERE id=?",
                        list(params.values()) + [item['id']])
                    before = {k: item.get(k) for k in params}
                    self._log_operation(
                        "edit_exchange", "exchange_item", target_id=item['id'],
                        target_name=name,
                        details=f"分类:{cat_id},{currency}:{diamond_price or price},"
                                f"发放:{grant_mode}",
                        before_state=before, after_state=params)
                else:
                    cols = list(params.keys()) + ['created_at']
                    values = list(params.values()) + [now]
                    sql = (f"INSERT INTO exchange_items ({', '.join(cols)}) "
                           f"VALUES ({', '.join('?' for _ in cols)})")
                    self.db.execute(sql, values)
                    self._log_operation(
                        "add_exchange", "exchange_item", target_name=name,
                        details=f"分类:{cat_id},{currency}:{diamond_price or price},"
                                f"发放:{grant_mode}",
                        after_state=params)

            self.run_save_async(
                do_save, after_fn=lambda: self.page.run_task(self._load_items))

        page_w = getattr(self.page, 'width', 400) or 400
        dlg_w = min(400, max(280, int(page_w) - 40))
        dlg = ft.AlertDialog(
            title=ft.Text("编辑商品" if is_edit else "添加商品", size=16,
                          weight=ft.FontWeight.BOLD),
            bgcolor=ft.Colors.WHITE,
            content=ft.Container(
                content=ft.Column(controls, spacing=8, scroll=ft.ScrollMode.ADAPTIVE),
                width=dlg_w, padding=12, bgcolor=ft.Colors.WHITE,
                border_radius=8),
            actions=[
                ft.TextButton("取消", on_click=lambda e: self._close_dialog(dlg)),
                ft.ElevatedButton("保存", on_click=do_submit,
                                  style=ft.ButtonStyle(bgcolor=ft.Colors.BLUE_600,
                                                       color=ft.Colors.WHITE)),
            ],
        )
        self.page.open(dlg)

    def _delete_item(self, item):
        self.confirm_and_run("删除商品", f"确定删除「{item.get('name','')}」吗？",
                             self._do_delete, item['id'],
                             success_msg="已删除", loading_msg="删除中...")

    async def _do_delete(self, item_id):
        self.db.execute("DELETE FROM exchange_items WHERE id=?", [item_id])
        self._log_operation("delete_exchange", "exchange_item", target_id=item_id)
        await self._load_items()