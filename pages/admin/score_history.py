# pages/admin/score_history.py
"""积分历史：用户 / 日期 / 类型三重筛选 + 汇总统计 + 分页明细。"""
import asyncio
import datetime

import flet as ft

from .base import AdminBaseTab

PAGE_SIZE = 20
INITIAL_LIMIT = 20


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
    """结束日期用「小于次日零点」，兼容带毫秒的时间串。"""
    return (datetime.datetime.strptime(day, '%Y-%m-%d')
            + datetime.timedelta(days=1)).strftime('%Y-%m-%d 00:00:00')


class ScoreHistoryTab(AdminBaseTab):
    """积分历史记录（分页加载，支持筛选与统计）"""

    def __init__(self, page):
        super().__init__(page)
        self._list_view = None
        self._user_tf = None
        self._start_tf = None
        self._end_tf = None
        self._type_dd = None
        self._stat_vals = {}
        self._type_map = {}
        self._cur = (None, '', '', None)
        self._loaded = 0
        self._has_more = True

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

            self.page.open(ft.DatePicker(
                first_date=datetime.datetime(2024, 1, 1),
                last_date=datetime.datetime(2045, 12, 31),
                value=init,
                help_text=f"{title}：选日期",
                cancel_text="取消", confirm_text="就用这天",
                on_change=on_change,
            ))

        return ft.IconButton(
            ft.Icons.CALENDAR_MONTH, icon_size=20, tooltip="选日期",
            icon_color=ft.Colors.BLUE_700, on_click=pick,
            style=ft.ButtonStyle(padding=ft.padding.all(4)))

    def _build_stats(self):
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
                bgcolor=self._hex_bg("#4a9eff", 0.10), border_radius=8)

        return ft.Container(
            content=ft.Row([
                tile('total', '记录条数', '#1565C0'),
                tile('income', '收入', '#2E7D32'),
                tile('expense', '支出', '#C62828'),
                tile('net', '净变化', '#6A1B9A'),
            ], spacing=4),
            padding=4, bgcolor=ft.Colors.WHITE, border_radius=10)

    def build(self):
        self._user_tf = ft.TextField(
            hint_text="用户ID（留空=全部）", expand=True, height=36,
            border_radius=8, text_size=12, dense=True,
            keyboard_type=ft.KeyboardType.NUMBER,
            content_padding=ft.padding.symmetric(horizontal=10, vertical=0))
        self._type_dd = ft.Dropdown(
            value="全部", width=118, border_radius=8, text_size=11,
            content_padding=ft.padding.symmetric(horizontal=8, vertical=0),
            options=[ft.dropdown.Option("全部", "全部类型")])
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
                ft.Row([self._user_tf, self._type_dd], spacing=6),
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
                    ft.TextButton("重置", icon=ft.Icons.RESTART_ALT,
                                  on_click=lambda e: self._do_reset()),
                ], spacing=6, alignment=ft.MainAxisAlignment.END),
            ], spacing=6, tight=True),
            padding=8, bgcolor=ft.Colors.WHITE, border_radius=10,
            shadow=ft.BoxShadow(blur_radius=6, color="#10000000",
                                offset=ft.Offset(0, 2)))

        self._list_view = ft.ListView(spacing=2, expand=True)
        return ft.Column([search_card, self._build_stats(), self._list_view],
                         spacing=6, expand=True)

    # ---------- 数据 ----------
    async def load_data(self):
        await self._load_types()
        await self._reload(None, '', '', None)

    async def _load_types(self):
        """积分类型下拉：直接读 score_type，避免后台加类型后手机端看不到。"""
        def _query():
            try:
                return self.db.fetch_all(
                    "SELECT type_id, score_type FROM score_type "
                    "ORDER BY type_id"), None
            except Exception as e:
                return None, str(e)

        rows, err = await asyncio.to_thread(_query)
        if err or not rows:
            return
        self._type_map = {str(r.get('type_id')): str(r.get('score_type') or '')
                          for r in rows}
        opts = [ft.dropdown.Option("全部", "全部类型")]
        for tid, name in self._type_map.items():
            if name:
                opts.append(ft.dropdown.Option(tid, name))
        self._type_dd.options = opts
        try:
            self.page.update()
        except Exception:
            pass

    def _collect(self):
        uid = None
        raw = (self._user_tf.value or '').strip()
        if raw:
            try:
                uid = int(raw)
            except ValueError:
                self.snack("请输入有效的用户ID")
                return None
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
        type_val = self._type_dd.value
        type_id = None if (not type_val or type_val == "全部") else type_val
        return uid, start, end, type_id

    def _do_search(self):
        cond = self._collect()
        if not cond:
            return
        self._search_loading_show(True)
        self.page.run_task(self._reload, *cond)

    def _do_reset(self):
        self._user_tf.value = ""
        self._start_tf.value = ""
        self._end_tf.value = ""
        self._type_dd.value = "全部"
        self.page.update()
        self.page.run_task(self._reload, None, '', '', None)

    def _where(self, cond):
        uid, start, end, type_id = cond
        where, params = " WHERE 1=1", []
        if uid:
            where += " AND user_id=?"
            params.append(uid)
        if start:
            where += " AND score_time >= ?"
            params.append(f"{start} 00:00:00")
        if end:
            where += " AND score_time < ?"
            params.append(_next_day(end))
        if type_id:
            where += " AND score_type=?"
            # score_record.score_type 是整数列，传字符串 '2' 匹配不到 2
            params.append(int(type_id) if str(type_id).isdigit() else type_id)
        return where, params

    async def _reload(self, uid, start, end, type_id):
        """重新加载（首批 20 条 + 汇总统计）"""
        await asyncio.sleep(0.05)
        self._cur = (uid, start, end, type_id)
        self._loaded = 0
        self._has_more = True
        where, params = self._where(self._cur)

        def _query():
            try:
                stats = self.db.fetch_one(
                    "SELECT COUNT(*) AS c, "
                    "COALESCE(SUM(CASE WHEN score_amount > 0 THEN score_amount ELSE 0 END), 0) AS income, "
                    "COALESCE(SUM(CASE WHEN score_amount < 0 THEN -score_amount ELSE 0 END), 0) AS expense "
                    f"FROM score_record{where}", params)
                rows = self.db.fetch_all(
                    "SELECT sr.*, u.username, st.score_type AS type_name, "
                    "stn.type_name AS sub_type_name "
                    "FROM (SELECT * FROM score_record"
                    f"{where} ORDER BY score_time DESC, id DESC LIMIT ? OFFSET 0) sr "
                    "LEFT JOIN users u ON sr.user_id = u.user_id "
                    "LEFT JOIN score_type st ON sr.score_type = st.type_id "
                    "LEFT JOIN score_type_name stn ON sr.score_name = stn.id "
                    "ORDER BY sr.score_time DESC, sr.id DESC",
                    params + [INITIAL_LIMIT + 1])
                return stats, rows, None
            except Exception as e:
                return None, None, str(e)

        stats, rows, err = await asyncio.to_thread(_query)
        if err:
            self.snack(f"加载失败: {err}")
            self._search_loading_show(False)
            return
        self._apply_stats(stats)
        rows = rows or []
        self._has_more = len(rows) > INITIAL_LIMIT
        rows = rows[:INITIAL_LIMIT]
        self._loaded = len(rows)
        self._render_rows(rows, replace=True)
        self._search_loading_show(False)

    def _apply_stats(self, stats):
        stats = stats or {}
        try:
            total = int(stats.get('c') or 0)
            income = int(stats.get('income') or 0)
            expense = int(stats.get('expense') or 0)
        except (TypeError, ValueError):
            total = income = expense = 0
        for key, val in (('total', total), ('income', income),
                         ('expense', expense), ('net', income - expense)):
            lbl = (self._stat_vals or {}).get(key)
            if lbl is not None:
                lbl.value = str(val)
        try:
            self.page.update()
        except Exception:
            pass

    async def _load_more(self):
        """加载更多（追加20条）"""
        if not self._has_more:
            return
        await asyncio.sleep(0.05)
        offset = self._loaded
        where, params = self._where(self._cur)

        def _query():
            try:
                return self.db.fetch_all(
                    "SELECT sr.*, u.username, st.score_type AS type_name, "
                    "stn.type_name AS sub_type_name "
                    "FROM (SELECT * FROM score_record"
                    f"{where} ORDER BY score_time DESC, id DESC LIMIT ? OFFSET ?) sr "
                    "LEFT JOIN users u ON sr.user_id = u.user_id "
                    "LEFT JOIN score_type st ON sr.score_type = st.type_id "
                    "LEFT JOIN score_type_name stn ON sr.score_name = stn.id "
                    "ORDER BY sr.score_time DESC, sr.id DESC",
                    params + [PAGE_SIZE + 1, offset]), None
            except Exception as e:
                return None, str(e)

        rows, err = await asyncio.to_thread(_query)
        if err:
            self.snack(f"加载失败: {err}")
            return
        rows = rows or []
        # 多取 1 条判断"还有更多"，否则正好 20 条时按钮会留着，点一下才空转
        if len(rows) > PAGE_SIZE:
            rows = rows[:PAGE_SIZE]
            self._has_more = True
        else:
            self._has_more = False
        self._loaded += len(rows)
        self._render_rows(rows, replace=False)

    # 积分类型名称 → 颜色（从score_type表JOIN获取名称）
    _TYPE_COLOR_MAP = {
        "学习积分": ft.Colors.BLUE_600,
        "行为积分": ft.Colors.TEAL_600,
        "兑换积分": ft.Colors.GREEN_600,
        "补偿积分": ft.Colors.ORANGE_600,
        "答题积分": ft.Colors.INDIGO_600,
        "抽奖积分": ft.Colors.RED_600,
        "积分消费": ft.Colors.PURPLE_600,
        "卡券积分": ft.Colors.CYAN_600,
    }

    def _render_rows(self, rows, replace=False):
        tiles = []
        for r in rows or []:
            amount = int(r.get('score_amount') or 0)
            color = ft.Colors.GREEN_600 if amount >= 0 else ft.Colors.RED_600
            sign = "+" if amount >= 0 else ""

            desc = (r.get('description') or '').strip()
            remark = (r.get('remark_edit') or '').strip()

            # 类型名称从score_type表JOIN获取，子类型从score_type_name表JOIN获取
            type_name = (r.get('type_name') or '').strip()
            sub_type = (r.get('sub_type_name') or '').strip()
            if not type_name or type_name == 'v':
                type_name = f"类型{r.get('score_type','?')}"
            type_color = self._TYPE_COLOR_MAP.get(type_name, ft.Colors.GREY_600)
            # 类型标签：主类型 + 子类型（如"积分消费 · 商城购买消费"）
            type_label = f"{type_name} · {sub_type}" if sub_type else type_name

            # 详细原因：description有意义用description，否则用remark_edit
            _meaningless = ('admin', '')
            reason = desc
            if desc in _meaningless or (len(desc) <= 4 and not any(kw in desc for kw in ('测试','挑战','使用','完成','奖励','商城','抽奖','兑换','购买','消费'))):
                reason = remark or desc or "—"
            extra = ""
            if remark and remark != reason and len(remark) > 1:
                extra = f" · {remark}"

            old = r.get('old_score', '')
            new = r.get('new_score', '')
            change = f"{old}→{new}" if old != '' and new != '' else ''
            rid = r.get('id', '')

            tiles.append(self._card_tile(
                # 第一行：用户 + 类型标签 + 积分变化
                ft.Row([
                    ft.CircleAvatar(content=ft.Text(str(r.get('user_id','?')), size=10),
                                    bgcolor=ft.Colors.BLUE_100, color=ft.Colors.BLUE_800, radius=14),
                    ft.Text(f"{r.get('username','?')}", size=13, weight=ft.FontWeight.W_600),
                    ft.Container(
                        content=ft.Text(type_label, size=9, color=ft.Colors.WHITE),
                        bgcolor=type_color, border_radius=4,
                        padding=ft.padding.symmetric(horizontal=5, vertical=1),
                    ),
                    ft.Container(expand=True),
                    ft.Text(f"{sign}{amount} 积分", size=14, weight=ft.FontWeight.BOLD, color=color),
                ], spacing=6, alignment=ft.MainAxisAlignment.START),
                # 第二行：详细原因
                ft.Text(f"{reason}{extra}", size=11, color=ft.Colors.GREY_700),
                # 第三行：余额变化 + 记录ID + 时间
                ft.Row([
                    ft.Text(f"余额: {change}" if change else "", size=10, color=ft.Colors.GREY_500),
                    ft.Text(f"#{rid}", size=9, color=ft.Colors.GREY_400),
                    ft.Container(expand=True),
                    ft.Text(str(r.get('score_time','')), size=10, color=ft.Colors.GREY_400),
                ], spacing=6),
            ))
        if replace:
            self._list_view.controls = tiles
        else:
            # 移除旧的"查看更多"按钮
            self._list_view.controls = [
                c for c in self._list_view.controls
                if not isinstance(c, ft.Container) or not getattr(c, '_is_load_more', False)
            ] + tiles

        # 底部添加"查看更多"或"没有更多了"
        if self._has_more:
            btn = ft.Container(
                content=ft.TextButton("查看更多（每次20条）", on_click=lambda e: self.page.run_task(self._load_more)),
                alignment=ft.alignment.center, padding=ft.padding.symmetric(vertical=8),
            )
            btn._is_load_more = True
            self._list_view.controls.append(btn)
        elif self._loaded > INITIAL_LIMIT or (not self._has_more and self._loaded > 0):
            tip = ft.Container(
                content=ft.Text(f"共加载 {self._loaded} 条，没有更多了", size=10, color=ft.Colors.GREY_400),
                alignment=ft.alignment.center, padding=ft.padding.symmetric(vertical=8),
            )
            tip._is_load_more = True
            self._list_view.controls.append(tip)

        if not self._list_view.controls:
            self._list_view.controls.append(self._empty("暂无积分记录"))
        self.page.update()
