# pages/admin/exchange_history.py
"""兑换历史：补齐桌面端 ExchangeHistoryTab 的筛选 + 统计 + 明细。

数据来自 exchange_history（桌面端商城成交后写入），字段口径与桌面端一致：
exchange_time=兑换时间，change_date=完成时间，change_user=操作人。
"""
import asyncio
import datetime

import flet as ft

from .base import AdminBaseTab

PAGE_SIZE = 30
INITIAL_LIMIT = 30

STATUS_CHOICES = ["全部", "待兑换", "待使用", "已兑换", "已完成"]
STATUS_COLORS = {
    "已完成": ft.Colors.GREEN_600,
    "已兑换": ft.Colors.GREEN_700,
    "待兑换": ft.Colors.ORANGE_600,
    "待使用": ft.Colors.BLUE_600,
}


def _parse_day(text, label):
    """日期筛选统一收口成 YYYY-MM-DD；空串=不限，认不出返回错误文案。"""
    raw = str(text or '').strip().replace('/', '-').replace('.', '-')
    if not raw:
        return '', None
    for fmt in ('%Y-%m-%d', '%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.datetime.strptime(raw, fmt).strftime('%Y-%m-%d'), None
        except ValueError:
            continue
    return '', f"{label}请按 YYYY-MM-DD 填写"


def _next_day(day):
    """结束日期用「小于次日零点」，兼容带毫秒的时间串（如 ...23:59:59.000）。"""
    return (datetime.datetime.strptime(day, '%Y-%m-%d')
            + datetime.timedelta(days=1)).strftime('%Y-%m-%d 00:00:00')


class ExchangeHistoryTab(AdminBaseTab):
    """兑换历史：按用户/日期/状态筛选，顶部汇总，明细分页可点开看全字段。"""

    def __init__(self, page):
        super().__init__(page)
        self._list_view = None
        self._stat_vals = {}
        self._user_tf = None
        self._start_tf = None
        self._end_tf = None
        self._status_dd = None
        self._loaded = 0
        self._has_more = True
        self._cond_sql = ""
        self._cond_params = []

    # ---------- UI ----------
    def _date_button(self, field, title):
        def pick(e):
            cur = (field.value or '').strip()
            try:
                init = datetime.datetime.strptime(cur, '%Y-%m-%d')
            except (TypeError, ValueError):
                init = None

            def on_change(ev):
                picked = ev.control.value
                if picked:
                    field.value = picked.strftime('%Y-%m-%d')
                    self.page.update()

            picker = ft.DatePicker(
                first_date=datetime.datetime(2024, 1, 1),
                last_date=datetime.datetime(2045, 12, 31),
                value=init,
                help_text=f"{title}：选日期",
                cancel_text="取消", confirm_text="就用这天",
                on_change=on_change,
            )
            self.page.open(picker)

        return ft.IconButton(
            ft.Icons.CALENDAR_MONTH, icon_size=20, tooltip="选日期",
            icon_color=ft.Colors.BLUE_700, on_click=pick,
            style=ft.ButtonStyle(padding=ft.padding.all(4)),
        )

    def _build_stats(self):
        def tile(key, label, color):
            val = ft.Text("0", size=15, weight=ft.FontWeight.BOLD, color=color)
            self._stat_vals[key] = val
            return ft.Container(
                content=ft.Column([
                    val,
                    ft.Text(label, size=9, color=ft.Colors.GREY_600),
                ], spacing=0, tight=True,
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                expand=True,
                padding=ft.padding.symmetric(vertical=5),
                bgcolor=self._hex_bg("#4a9eff", 0.10),
                border_radius=8,
            )

        return ft.Container(
            content=ft.Row([
                tile('total', '总条数', '#1565C0'),
                tile('score', '消耗学豆', '#EF6C00'),
                tile('pending', '待处理', '#D32F2F'),
                tile('done', '已完成', '#2E7D32'),
            ], spacing=4),
            padding=4, bgcolor=ft.Colors.WHITE, border_radius=10,
        )

    def build(self):
        self._user_tf = ft.TextField(
            hint_text="用户名或用户ID（留空=全部）", expand=True, height=36,
            border_radius=8, text_size=12, dense=True,
            content_padding=ft.padding.symmetric(horizontal=10, vertical=0))
        self._status_dd = ft.Dropdown(
            value="全部", width=132, border_radius=8, text_size=11,
            content_padding=ft.padding.symmetric(horizontal=8, vertical=0),
            # “已完成”按处理完毕口径筛（含已兑换），和统计条数字对得上
            options=[ft.dropdown.Option(s, "已完成(含已兑换)" if s == "已完成" else s)
                     for s in STATUS_CHOICES])
        self._start_tf = ft.TextField(
            hint_text="开始日期", expand=True, height=36, border_radius=8,
            text_size=12, dense=True,
            content_padding=ft.padding.symmetric(horizontal=10, vertical=0))
        self._end_tf = ft.TextField(
            hint_text="结束日期", expand=True, height=36, border_radius=8,
            text_size=12, dense=True,
            content_padding=ft.padding.symmetric(horizontal=10, vertical=0))

        search_card = ft.Container(
            content=ft.Column([
                ft.Row([self._user_tf, self._status_dd], spacing=6),
                ft.Row([
                    self._start_tf, self._date_button(self._start_tf, "开始日期"),
                    ft.Text("至", size=10, color=ft.Colors.GREY_500),
                    self._end_tf, self._date_button(self._end_tf, "结束日期"),
                ], spacing=2, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Row([
                    ft.ElevatedButton(
                        "查询", icon=ft.Icons.SEARCH,
                        on_click=lambda e: self._do_search(),
                        style=ft.ButtonStyle(
                            bgcolor=ft.Colors.BLUE_600, color=ft.Colors.WHITE,
                            padding=ft.padding.symmetric(horizontal=14, vertical=6))),
                    ft.TextButton(
                        "重置", icon=ft.Icons.RESTART_ALT,
                        on_click=lambda e: self._do_reset()),
                ], spacing=6, alignment=ft.MainAxisAlignment.END),
            ], spacing=6, tight=True),
            padding=8, bgcolor=ft.Colors.WHITE, border_radius=10,
            shadow=ft.BoxShadow(blur_radius=6, color="#10000000",
                                offset=ft.Offset(0, 2)),
        )

        self._list_view = ft.ListView(spacing=2, expand=True)
        return ft.Column(
            [search_card, self._build_stats(), self._list_view],
            spacing=6, expand=True)

    # ---------- 数据 ----------
    async def load_data(self):
        await self._reload("", "", "", "全部")

    def _collect(self):
        user = (self._user_tf.value or '').strip()
        start, err = _parse_day(self._start_tf.value, "开始日期")
        if err:
            self.snack(err)
            return None
        end, err = _parse_day(self._end_tf.value, "结束日期")
        if err:
            self.snack(err)
            return None
        if start and end and start > end:
            self.snack("开始日期不能晚于结束日期")
            return None
        return user, start, end, (self._status_dd.value or "全部")

    def _do_search(self):
        cond = self._collect()
        if not cond:
            return
        self.page.run_task(self._reload, *cond)

    def _do_reset(self):
        self._user_tf.value = ""
        self._start_tf.value = ""
        self._end_tf.value = ""
        self._status_dd.value = "全部"
        self.page.update()
        self.page.run_task(self._reload, "", "", "", "全部")

    def _build_cond(self, user, start, end, status):
        cond, params = "", []
        if user:
            if user.isdigit():
                cond += " AND eh.user_id = ?"
                params.append(int(user))
            else:
                cond += (" AND EXISTS (SELECT 1 FROM users u"
                         " WHERE u.user_id = eh.user_id AND u.username LIKE ?)")
                params.append(f"%{user}%")
        if start:
            cond += " AND eh.exchange_time >= ?"
            params.append(f"{start} 00:00:00")
        if end:
            # 结束日期要含当天：用「小于次日零点」，带毫秒的时间串也不会漏
            cond += " AND eh.exchange_time < ?"
            params.append(_next_day(end))
        if status == "已完成":
            # 处理完毕 = 已完成 + 已兑换，否则筛出的条数比统计条少
            cond += " AND eh.status IN ('已完成', '已兑换')"
        elif status and status != "全部":
            cond += " AND eh.status = ?"
            params.append(status)
        return cond, params

    async def _reload(self, user, start, end, status):
        await asyncio.sleep(0.05)
        self._loaded = 0
        self._has_more = True
        self._cond_sql, self._cond_params = self._build_cond(user, start, end, status)
        cond, params = self._cond_sql, list(self._cond_params)

        def _query():
            try:
                # 「已兑换」是桌面端 update_exchange_status_by_history_id 写回的终态
                # （时长/道具已发放），与「已完成」同属处理完毕，不计入会让
                # 总条数 ≠ 待处理 + 已完成，云端现有 7 条这种记录。
                stats = self.db.fetch_one(
                    "SELECT COUNT(*) AS total, "
                    "COALESCE(SUM(use_score), 0) AS score_sum, "
                    "COALESCE(SUM(CASE WHEN status IN ('已完成', '已兑换') "
                    "THEN 1 ELSE 0 END), 0) AS done, "
                    "COALESCE(SUM(CASE WHEN status = '待兑换' OR status = '待使用' "
                    "OR status IS NULL OR status = '' THEN 1 ELSE 0 END), 0) AS pending "
                    f"FROM exchange_history eh WHERE 1=1 {cond}", params)
                rows = self.db.fetch_all(
                    "SELECT eh.id, eh.items_type_id, eh.user_id, eh.product_id, "
                    "eh.exchange_time, eh.status, eh.quantity, eh.use_score, "
                    "eh.change_date, eh.change_user, eh.remaining_points, "
                    "u.username, ei.name AS item_name "
                    "FROM exchange_history eh "
                    "LEFT JOIN users u ON u.user_id = eh.user_id "
                    "LEFT JOIN exchange_items ei ON ei.id = eh.product_id "
                    f"WHERE 1=1 {cond} "
                    "ORDER BY eh.exchange_time DESC, eh.id DESC LIMIT ? OFFSET 0",
                    params + [INITIAL_LIMIT + 1])
                return stats, rows, None
            except Exception as e:
                return None, None, str(e)

        stats, rows, err = await asyncio.to_thread(_query)
        if err:
            self.snack(f"加载失败: {err}")
            return
        self._apply_stats(stats)
        rows = rows or []
        self._has_more = len(rows) > INITIAL_LIMIT
        rows = rows[:INITIAL_LIMIT]
        self._loaded = len(rows)
        self._render_rows(rows, replace=True)

    async def _load_more(self):
        if not self._has_more:
            return
        await asyncio.sleep(0.05)
        offset = self._loaded
        cond, params = self._cond_sql, list(self._cond_params)

        def _query():
            try:
                return self.db.fetch_all(
                    "SELECT eh.id, eh.items_type_id, eh.user_id, eh.product_id, "
                    "eh.exchange_time, eh.status, eh.quantity, eh.use_score, "
                    "eh.change_date, eh.change_user, eh.remaining_points, "
                    "u.username, ei.name AS item_name "
                    "FROM exchange_history eh "
                    "LEFT JOIN users u ON u.user_id = eh.user_id "
                    "LEFT JOIN exchange_items ei ON ei.id = eh.product_id "
                    f"WHERE 1=1 {cond} "
                    "ORDER BY eh.exchange_time DESC, eh.id DESC LIMIT ? OFFSET ?",
                    params + [PAGE_SIZE + 1, offset]), None
            except Exception as e:
                return None, str(e)

        rows, err = await asyncio.to_thread(_query)
        if err:
            self.snack(f"加载失败: {err}")
            return
        rows = rows or []
        if len(rows) > PAGE_SIZE:
            rows = rows[:PAGE_SIZE]
            self._has_more = True
        else:
            self._has_more = False
        self._loaded += len(rows)
        self._render_rows(rows, replace=False)

    def _apply_stats(self, stats):
        stats = stats or {}
        try:
            total = int(stats.get('total') or 0)
            score = int(stats.get('score_sum') or 0)
            pending = int(stats.get('pending') or 0)
            done = int(stats.get('done') or 0)
        except (TypeError, ValueError):
            total = score = pending = done = 0
        if 'total' in self._stat_vals:
            self._stat_vals['total'].value = str(total)
        if 'score' in self._stat_vals:
            self._stat_vals['score'].value = str(score)
        if 'pending' in self._stat_vals:
            self._stat_vals['pending'].value = str(pending)
        if 'done' in self._stat_vals:
            self._stat_vals['done'].value = str(done)
        self.page.update()

    # ---------- 渲染 ----------
    def _render_rows(self, rows, replace=False):
        tiles = []
        for r in rows or []:
            try:
                score = int(r.get('use_score') or 0)
            except (TypeError, ValueError):
                score = 0
            try:
                qty = int(r.get('quantity') or 0) or 1
            except (TypeError, ValueError):
                qty = 1
            status = str(r.get('status') or '').strip() or '未知'
            color = STATUS_COLORS.get(status, ft.Colors.GREY_600)
            username = r.get('username') or f"用户{r.get('user_id', '?')}"
            item_name = r.get('item_name') or f"商品{r.get('product_id', '?')}"

            tiles.append(self._card_tile(
                ft.Row([
                    ft.CircleAvatar(
                        content=ft.Text(str(r.get('user_id', '?')), size=9),
                        bgcolor=ft.Colors.BLUE_100, color=ft.Colors.BLUE_800,
                        radius=13),
                    ft.Text(str(username), size=12, weight=ft.FontWeight.W_600,
                            expand=True),
                    ft.Container(
                        content=ft.Text(status, size=9, color=ft.Colors.WHITE,
                                        weight=ft.FontWeight.BOLD),
                        bgcolor=color, border_radius=4,
                        padding=ft.padding.symmetric(horizontal=5, vertical=1)),
                ], spacing=6),
                ft.Row([
                    ft.Text(f"{item_name} ×{qty}", size=12,
                            weight=ft.FontWeight.W_600,
                            color=ft.Colors.GREY_800, expand=True),
                    ft.Text(f"-{score} 学豆" if score else "0 学豆", size=11,
                            weight=ft.FontWeight.BOLD,
                            color=ft.Colors.ORANGE_700 if score else ft.Colors.GREY_400),
                ], spacing=6),
                ft.Row([
                    ft.Text(f"#{r.get('id', '')}", size=9, color=ft.Colors.GREY_400),
                    ft.Container(expand=True),
                    ft.Text(str(r.get('exchange_time') or '')[:19], size=9,
                            color=ft.Colors.GREY_400),
                ], spacing=6),
                on_click=lambda e, row=r: self._show_detail(row),
            ))

        if replace:
            self._list_view.controls = tiles
        else:
            self._list_view.controls = [
                c for c in self._list_view.controls
                if not isinstance(c, ft.Container) or not getattr(c, '_is_load_more', False)
            ] + tiles

        if self._has_more:
            btn = ft.Container(
                content=ft.TextButton(
                    "查看更多（每次30条）",
                    on_click=lambda e: self.page.run_task(self._load_more)),
                alignment=ft.alignment.center,
                padding=ft.padding.symmetric(vertical=8),
            )
            btn._is_load_more = True
            self._list_view.controls.append(btn)
        elif self._loaded > INITIAL_LIMIT or (not self._has_more and self._loaded > 0):
            tip = ft.Container(
                content=ft.Text(f"共加载 {self._loaded} 条，没有更多了", size=10,
                                color=ft.Colors.GREY_400),
                alignment=ft.alignment.center,
                padding=ft.padding.symmetric(vertical=8),
            )
            tip._is_load_more = True
            self._list_view.controls.append(tip)

        if not self._list_view.controls:
            self._list_view.controls.append(self._empty("暂无兑换记录"))
        self.page.update()

    def _show_detail(self, row):
        lines = [
            ("记录ID", str(row.get('id', ''))),
            ("用户", f"{row.get('username') or '?'}（ID {row.get('user_id', '')}）"),
            ("商品", row.get('item_name') or f"商品{row.get('product_id', '')}"),
            ("商品ID", str(row.get('product_id', ''))),
            ("商品分类ID", str(row.get('items_type_id', ''))),
            ("数量", str(row.get('quantity', ''))),
            ("消耗学豆", str(row.get('use_score', ''))),
            ("状态", str(row.get('status') or '')),
            ("兑换时间", str(row.get('exchange_time') or '')[:19]),
            ("完成时间", str(row.get('change_date') or '')[:19]),
            ("操作人", str(row.get('change_user') or '')),
            ("剩余学豆", str(row.get('remaining_points') or '')),
        ]
        rows_ui = []
        for label, value in lines:
            rows_ui.append(ft.Row([
                ft.Container(width=88, content=ft.Text(
                    label, size=11, color=ft.Colors.GREY_500)),
                ft.Text(value or '—', size=11, color=ft.Colors.GREY_800,
                        weight=ft.FontWeight.W_600, selectable=True, expand=True),
            ], spacing=4, vertical_alignment=ft.CrossAxisAlignment.START))

        dlg = ft.AlertDialog(
            title=ft.Row([
                ft.Container(content=ft.Icon(ft.Icons.RECEIPT_LONG, size=16,
                                             color=ft.Colors.WHITE),
                             bgcolor=ft.Colors.BLUE_600, border_radius=6, padding=4),
                ft.Text("兑换详情", size=15, weight=ft.FontWeight.BOLD),
            ], spacing=8),
            content=ft.Container(
                content=ft.Column(rows_ui, spacing=4, tight=True,
                                  scroll=ft.ScrollMode.ADAPTIVE),
                width=340, height=380, padding=8),
            actions=[ft.TextButton("关闭", on_click=lambda e: self._close_dialog(dlg))],
        )
        self.page.open(dlg)
