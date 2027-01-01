# pages/admin/reward_distribution.py
import datetime

import flet as ft
from .base import AdminBaseTab

# 发放记录每页条数：原来写死“最近 30 条”，更早的记录在 App 里翻不到
_HIST_PAGE = 20


class RewardDistributionTab(AdminBaseTab):
    """奖励发放：积分/经验/星星/物品/抽奖次数/礼包"""

    def __init__(self, page):
        super().__init__(page)
        self._list_view = None
        self._user_tf = None
        self._type_dd = None
        self._value_tf = None
        self._item_id_tf = None
        self._qty_tf = None
        self._reason_tf = None
        self._item_row = None
        self._hist_limit = _HIST_PAGE
        self._hist_more = False

    def build(self):
        self._user_tf = ft.TextField(label="用户ID", hint_text="输入用户ID",
                                     prefix_icon=ft.Icons.PERSON, expand=True,
                                     border_radius=8, height=44,
                                     keyboard_type=ft.KeyboardType.NUMBER)
        self._type_dd = ft.Dropdown(
            label="奖励类型", expand=True, border_radius=8,
            value="experience",
            options=[
                ft.dropdown.Option("experience", "经验"),
                ft.dropdown.Option("item", "物品"),
                ft.dropdown.Option("gift", "礼包"),
            ],
            on_change=self._on_type_change)
        self._value_tf = ft.TextField(label="数量/数值", hint_text="经验值",
                                      prefix_icon=ft.Icons.ADD, expand=True,
                                      border_radius=8, height=44,
                                      keyboard_type=ft.KeyboardType.NUMBER, value="10")
        self._item_id_tf = ft.TextField(label="物品/礼包", hint_text="点击右侧浏览选择",
                                        prefix_icon=ft.Icons.INVENTORY, expand=True,
                                        border_radius=8, height=44, read_only=True)
        self._selected_item_id = None
        self._qty_tf = ft.TextField(label="数量", prefix_icon=ft.Icons.FORMAT_LIST_NUMBERED,
                                    expand=True, border_radius=8, height=44,
                                    keyboard_type=ft.KeyboardType.NUMBER, value="1")
        self._reason_tf = ft.TextField(label="发放原因", hint_text="选填",
                                       prefix_icon=ft.Icons.NOTES, expand=True,
                                       border_radius=8, height=44,
                                       value="管理员手动发放")

        self._item_row = ft.Row([self._item_id_tf, self._qty_tf], spacing=8, visible=False)

        self._browse_btn = self._action_button("浏览物品", ft.Icons.SEARCH, self._browse_items, ft.Colors.TEAL_600)
        self._browse_btn.visible = False  # 默认积分类型，隐藏浏览按钮
        form = ft.Container(
            content=ft.Column([
                ft.Row([self._user_tf, self._type_dd], spacing=8),
                ft.Row([self._value_tf], spacing=8),
                self._item_row,
                ft.Row([self._reason_tf], spacing=8),
                ft.Row([
                    self._browse_btn,
                    ft.Container(expand=True),
                    self._action_button("发放奖励", ft.Icons.SEND, self._on_send, ft.Colors.GREEN_600),
                ], spacing=8),
            ], spacing=10),
            padding=12, bgcolor=ft.Colors.WHITE, border_radius=12,
            shadow=ft.BoxShadow(blur_radius=8, color="#10000000"))

        self._list_view = ft.ListView(spacing=2, expand=True)

        return ft.Column([
            form,
            ft.Container(height=8),
            ft.Text("最近发放记录", size=12, weight=ft.FontWeight.BOLD, color=ft.Colors.BLUE_800),
            self._build_stats(),
            self._list_view,
        ], spacing=8, expand=True)

    def _build_stats(self):
        """顶部统计：发放总条数 / 今日 / 涉及用户 / 物品礼包"""
        self._stat_vals = {}

        def tile(key, label, color):
            val = ft.Text("0", size=14, weight=ft.FontWeight.BOLD, color=color)
            self._stat_vals[key] = val
            return ft.Container(
                content=ft.Column([
                    val,
                    ft.Text(label, size=9, color=ft.Colors.GREY_600),
                ], spacing=0, tight=True,
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                expand=True, padding=ft.padding.symmetric(vertical=4),
                bgcolor=self._hex_bg(color, 0.10), border_radius=8)

        return ft.Container(
            content=ft.Row([
                tile('total', '发放条数', '#1565C0'),
                tile('today', '今日', '#2E7D32'),
                tile('users', '涉及用户', '#EF6C00'),
                tile('items', '物品/礼包', '#8E24AA'),
            ], spacing=4),
            padding=4, bgcolor=ft.Colors.WHITE, border_radius=10)

    async def load_data(self):
        await self._load_history()

    def _on_type_change(self, e):
        is_item = self._type_dd.value in ('item', 'gift')
        self._item_row.visible = is_item
        self._value_tf.visible = not is_item
        self._browse_btn.visible = is_item
        self._browse_btn.text = "浏览礼包" if self._type_dd.value == 'gift' else "浏览物品"
        self._value_tf.label = "经验值" if self._type_dd.value == 'experience' else "数量/数值"
        self.page.update()

    def _browse_items(self, e):
        """弹出物品选择列表，按类型筛选，显示详细信息"""
        is_gift = self._type_dd.value == 'gift'
        try:
            if is_gift:
                rows = self.db.fetch_all(
                    "SELECT id, name, category, quality, value, description FROM items WHERE category='礼包' ORDER BY id")
            else:
                rows = self.db.fetch_all(
                    "SELECT id, name, category, quality, value, description FROM items WHERE category != '礼包' ORDER BY category, id")
        except Exception:
            rows = []
        tiles = []
        for idx, r in enumerate(rows or []):
            q = r.get('quality')
            q_color = self.QUALITY_COLORS.get(q, ft.Colors.GREY_700) if q else ft.Colors.GREY_700
            desc = r.get('description') or ''
            if len(desc) > 30:
                desc = desc[:30] + '…'
            if is_gift:
                # 礼包：品质色礼物图标
                leading = ft.Container(
                    width=32, height=32, border_radius=6, bgcolor=q_color,
                    alignment=ft.alignment.center,
                    content=ft.Icon(ft.Icons.CARD_GIFTCARD, color=ft.Colors.WHITE, size=16))
                card_bg = ft.Colors.WHITE if idx % 2 == 0 else ft.Colors.GREY_50
                name_color = q_color
            else:
                # 物品：品质色条
                leading = ft.Container(width=5, height=28, border_radius=3, bgcolor=q_color)
                card_bg = ft.Colors.WHITE if idx % 2 == 0 else ft.Colors.GREY_50
                name_color = q_color
            tiles.append(ft.Container(
                content=ft.Column([
                    ft.Row([
                        leading,
                        ft.Text(f"{r['name']}", size=13, color=name_color, weight=ft.FontWeight.W_700, expand=True),
                        ft.Container(
                            content=ft.Text(f"{q or ''}", size=8, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD),
                            bgcolor=q_color, border_radius=4,
                            padding=ft.padding.symmetric(horizontal=5, vertical=1)),
                        ft.Text(f"ID:{r['id']}", size=9, color=ft.Colors.GREY_400),
                    ], spacing=5, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    ft.Row([
                        ft.Container(
                            content=ft.Text(f"{r.get('category','')}", size=8, color=ft.Colors.WHITE),
                            bgcolor=ft.Colors.GREY_500, border_radius=3,
                            padding=ft.padding.symmetric(horizontal=4, vertical=0)),
                        ft.Text(f"价值:{r.get('value',0)}", size=9, color=ft.Colors.GREY_500),
                        ft.Text(desc, size=9, color=ft.Colors.GREY_400, expand=True, no_wrap=True),
                    ], spacing=5),
                ], spacing=2),
                padding=ft.padding.symmetric(horizontal=10, vertical=7),
                border_radius=8,
                bgcolor=card_bg,
                shadow=ft.BoxShadow(blur_radius=2, color=ft.Colors.GREY_300, offset=ft.Offset(0, 1)),
                on_click=lambda _, rid=r['id'], rname=r['name']: self._select_item(rid, rname, sheet),
            ))
        title = "选择礼包" if is_gift else "选择物品"
        sheet = ft.BottomSheet(
            content=ft.Container(padding=ft.padding.only(top=12, left=16, right=16, bottom=8), content=ft.Column([
                ft.Row([
                    ft.IconButton(ft.Icons.CLOSE, icon_size=18, on_click=lambda e: self.page.close(sheet)),
                    ft.Text(title, size=15, weight=ft.FontWeight.BOLD, expand=True),
                    ft.Text(f"共{len(rows or [])}个", size=10, color=ft.Colors.GREY_500),
                ], spacing=0, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Divider(height=1),
                ft.ListView(controls=tiles, height=360, spacing=1),
            ], spacing=4, tight=True)),
            is_scroll_controlled=True, enable_drag=True)
        self.page.open(sheet)

    def _select_item(self, item_id, item_name, sheet):
        self._selected_item_id = item_id
        self._item_id_tf.value = item_name
        self.page.close(sheet)
        self.page.update()

    def _on_send(self, e):
        try:
            uid = int(self._user_tf.value.strip())
        except (ValueError, AttributeError):
            self.snack("请输入有效的用户ID")
            return
        rtype = self._type_dd.value
        reason = self._reason_tf.value or "管理员手动发放"
        type_names = {'experience': '经验', 'item': '物品', 'gift': '礼包'}
        tname = type_names.get(rtype, rtype)

        if rtype in ('item', 'gift'):
            if not self._selected_item_id:
                self.snack("请先浏览选择物品或礼包")
                return
            item_id = self._selected_item_id
            try:
                qty = int(self._qty_tf.value or "1")
            except (ValueError, AttributeError):
                self.snack("请输入有效的数量")
                return
            if qty <= 0:
                self.snack("发放数量必须大于 0")
                return
            desc = f"用户{uid}发放{tname} ID:{item_id} ×{qty}"
            self.confirm_and_run("确认发放", f"确定给{desc}吗？",
                                 self._do_send_item, uid, rtype, item_id, qty, reason,
                                 success_msg="发放成功", loading_msg="发放中...")
        else:
            try:
                val = int(self._value_tf.value or "0")
            except ValueError:
                self.snack("请输入有效的数值")
                return
            if val <= 0:
                self.snack("发放数值必须大于 0")
                return
            desc = f"用户{uid}发放{tname} {val}"
            self.confirm_and_run("确认发放", f"确定给{desc}吗？",
                                 self._do_send_value, uid, rtype, val, reason,
                                 success_msg="发放成功", loading_msg="发放中...")

    async def _do_send_item(self, uid, rtype, item_id, qty, reason):
        import asyncio
        if rtype == 'gift':
            ok, msg = await asyncio.to_thread(
                self.reward_svc.distribute_gift, uid, item_id, qty, reason)
        else:
            ok, msg = await asyncio.to_thread(
                self.reward_svc.distribute, uid, 'item', item_id=item_id,
                item_quantity=qty, reason=reason)
        if not ok:
            raise Exception(msg)
        # 奖励发放记录在reward_distribution表（奖励历史），不再写入操作日志
        await self._load_history()

    async def _do_send_value(self, uid, rtype, val, reason):
        import asyncio
        ok, msg = await asyncio.to_thread(
            self.reward_svc.distribute, uid, rtype, value=val, reason=reason)
        if not ok:
            raise Exception(msg)
        # 奖励发放记录在reward_distribution表（奖励历史），不再写入操作日志
        await self._load_history()

    async def _load_history(self, reset=True):
        import asyncio
        await asyncio.sleep(0.05)
        if reset:
            self._hist_limit = _HIST_PAGE
        self._hist_more = False
        limit = self._hist_limit

        def _query():
            try:
                # 多取 1 条判断“还有更多”；同一秒的记录用 id 兜底排序，翻页不会漏
                rows = self.db.fetch_all(
                    """SELECT rd.id, rd.user_id, u.username, rd.reward_type, rd.reward_value,
                              rd.item_id, rd.item_quantity, rd.reason, rd.created_at,
                              i.name as item_name, i.quality as item_quality, i.category as item_category
                       FROM (SELECT * FROM reward_distribution
                             ORDER BY created_at DESC, id DESC LIMIT ?) rd
                       LEFT JOIN users u ON rd.user_id = u.user_id
                       LEFT JOIN items i ON rd.item_id = i.id
                       ORDER BY rd.created_at DESC, rd.id DESC""",
                    [limit + 1])
                stats = None
                if reset:
                    # 翻页时不重复算统计，只在整表刷新（进页面/发放完）时算一次
                    today = datetime.datetime.now().strftime('%Y-%m-%d 00:00:00')
                    stats = self.db.fetch_one(
                        "SELECT COUNT(*) AS total, "
                        "COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END), 0) AS today, "
                        "COUNT(DISTINCT user_id) AS users, "
                        "COALESCE(SUM(CASE WHEN reward_type IN ('item','gift') "
                        "THEN 1 ELSE 0 END), 0) AS items "
                        "FROM reward_distribution", [today])
                return rows, stats, None
            except Exception as ex:
                return None, None, str(ex)

        rows, stats, err = await asyncio.to_thread(_query)
        if err:
            self.snack(f"加载记录失败: {err}")
            return
        if stats:
            for key, col in (('total', 'total'), ('today', 'today'),
                             ('users', 'users'), ('items', 'items')):
                lbl = (self._stat_vals or {}).get(key)
                if lbl is not None:
                    try:
                        lbl.value = str(int(stats.get(col) or 0))
                    except (TypeError, ValueError):
                        lbl.value = '0'
        rows = rows or []
        self._hist_more = len(rows) > limit
        rows = rows[:limit]
        type_names = {'score': '积分', 'experience': '经验', 'star': '星星',
                      'item': '物品', 'lottery': '抽奖', 'gift': '礼包'}
        tiles = []
        for r in rows or []:
            tname = type_names.get(r['reward_type'], r['reward_type'])
            if r['reward_type'] in ('item', 'gift'):
                iname = r.get('item_name') or f"物品#{r['item_id']}"
                iqty = int(r.get('item_quantity') or 0)
                quality = r.get('item_quality')
                q_color = self.QUALITY_COLORS.get(quality, ft.Colors.GREY_700) if quality else ft.Colors.GREY_700
                desc = ft.Row([
                    ft.Container(width=3, height=14, border_radius=2, bgcolor=q_color),
                    ft.Text(f"{tname}: {iname} ×{iqty}", size=12, color=q_color, weight=ft.FontWeight.W_600),
                ], spacing=5)
            else:
                val = int(r.get('reward_value') or 0)
                desc = ft.Text(f"{tname} +{val}", size=12, color=ft.Colors.BLUE_700, weight=ft.FontWeight.W_600)
            tiles.append(self._card_tile(
                # 第一行：用户头像 + 用户名 + 类型标签
                ft.Row([
                    ft.CircleAvatar(content=ft.Text(str(r['user_id']), size=10),
                                    bgcolor=ft.Colors.BLUE_100, color=ft.Colors.BLUE_800, radius=14),
                    ft.Text(f"{r.get('username','?')}", size=13, weight=ft.FontWeight.W_600),
                    ft.Container(expand=True),
                    ft.Container(
                        content=ft.Text(tname, size=9, color=ft.Colors.WHITE),
                        bgcolor=ft.Colors.BLUE_500, border_radius=4,
                        padding=ft.padding.symmetric(horizontal=5, vertical=1),
                    ),
                ], spacing=8, alignment=ft.MainAxisAlignment.START),
                # 第二行：奖励内容
                desc,
                # 第三行：原因 + 时间
                ft.Row([
                    ft.Text(r.get('reason','') or '—', size=10, color=ft.Colors.GREY_500),
                    ft.Container(expand=True),
                    ft.Text(str(r.get('created_at','')), size=10, color=ft.Colors.GREY_400),
                ], spacing=4),
            ))
        if not tiles:
            tiles.append(self._empty("暂无发放记录"))
        if self._hist_more:
            tiles.append(ft.Container(
                content=self._action_button("加载更多", ft.Icons.EXPAND_MORE,
                                            self._on_more_click, ft.Colors.BLUE_600),
                alignment=ft.alignment.center,
                padding=ft.padding.symmetric(vertical=8)))
        else:
            tiles.append(ft.Text(f"共加载 {len(rows)} 条记录", size=10,
                                 color=ft.Colors.GREY_500, text_align=ft.TextAlign.CENTER))
        self._list_view.controls = tiles
        self.page.update()

    async def _load_more_history(self):
        if not self._hist_more:
            return
        self._hist_limit += _HIST_PAGE
        await self._load_history(reset=False)

    def _on_more_click(self, e):
        self.page.run_task(self._load_more_history)
