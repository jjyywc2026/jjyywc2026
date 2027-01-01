# pages/admin/reward_history.py
"""奖励历史：三张来源表 UNION，支持用户/日期筛选与汇总统计。"""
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


class RewardHistoryTab(AdminBaseTab):
    """用户奖励历史记录（分页加载，ID映射为名称）"""

    def __init__(self, page):
        super().__init__(page)
        self._list_view = None
        self._user_tf = None
        self._start_tf = None
        self._end_tf = None
        self._stat_vals = {}
        self._current_uid = None
        self._current_start = ''
        self._current_end = ''
        self._loaded = 0
        self._has_more = True
        self._rule_map = {}
        self._gift_map = {}
        # 规则名/礼包内容各是一次云端往返，只在首次进入（或刷新列表数据）时加载，
        # 每次改筛选条件都重新查会平白多出 ~400ms 等待。
        self._maps_loaded = False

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
                tile('rule', '规则发放', '#2E7D32'),
                tile('admin', '管理员发放', '#EF6C00'),
                tile('grant', '管理员补发', '#6A1B9A'),
            ], spacing=4),
            padding=4, bgcolor=ft.Colors.WHITE, border_radius=10)

    def build(self):
        self._user_tf = ft.TextField(
            hint_text="用户ID（留空=全部）", expand=True, height=36,
            border_radius=8, text_size=12, dense=True,
            keyboard_type=ft.KeyboardType.NUMBER,
            content_padding=ft.padding.symmetric(horizontal=10, vertical=0))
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
                self._user_tf,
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

    async def load_data(self):
        # 下拉刷新/进页面时重新拉规则名与礼包内容，改筛选条件时不重复拉
        self._maps_loaded = False
        await self._reload(None, '', '')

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
        return uid, start, end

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
        self.page.update()
        self.page.run_task(self._reload, None, '', '')

    def _load_rule_map(self):
        try:
            rows = self.db.fetch_all("SELECT rule_id, rule_name FROM reward_rules") or []
            self._rule_map = {r['rule_id']: r.get('rule_name') or f"规则{r['rule_id']}" for r in rows}
        except Exception:
            self._rule_map = {}

    def _load_gift_contents(self):
        """加载礼包内容映射：gift_item_id -> [(item_name, quality, min_qty, max_qty, is_guaranteed)]"""
        self._gift_map = {}
        try:
            rows = self.db.fetch_all("""
                SELECT g.gift_item_id, i.name as item_name, i.quality,
                       g.min_quantity, g.max_quantity, g.is_guaranteed
                FROM gift_pack_rules g
                LEFT JOIN items i ON g.drop_item_id = i.id
                ORDER BY g.gift_item_id, g.is_guaranteed DESC, g.id
            """) or []
            for r in rows:
                gid = r['gift_item_id']
                if gid not in self._gift_map:
                    self._gift_map[gid] = []
                self._gift_map[gid].append(r)
        except Exception:
            pass

    # ---------- SQL ----------
    def _conds(self, user_id, start, end, time_col, extra_ap=None):
        """按表各自的时间列生成条件，返回 (条件串, 参数)。extra_ap 为必须附加的条件。"""
        parts = []
        params = []
        if extra_ap:
            parts.append(extra_ap)
        if user_id:
            parts.append("user_id=?")
            params.append(user_id)
        if start:
            parts.append(f"{time_col} >= ?")
            params.append(f"{start} 00:00:00")
        if end:
            parts.append(f"{time_col} < ?")
            params.append(_next_day(end))
        return (" WHERE " + " AND ".join(parts) if parts else ""), params

    def _union_sql(self, user_id, start, end, per_limit):
        """三张来源表各自取前 N 条后 UNION。

        排序必须带稳定次序键：同一秒内可能有多条记录（reward_histories 有上千组同秒数据），
        只按时间排序时 SQLite 不保证分页稳定，会导致翻页重复/漏条。
        因此每条记录附带 (src, src_id)：src 区分来源表，src_id 是各表主键。
        """
        w1, p1 = self._conds(user_id, start, end, "awarded_at")
        w2, p2 = self._conds(user_id, start, end, "created_at")
        w3, p3 = self._conds(user_id, start, end, "operation_time",
                             extra_ap="operation_type='admin_grant'")
        sql = f"""
            SELECT * FROM (
                SELECT user_id, reward_type, reward_value, item_id, item_quantity,
                       rule_id, milestone_number, awarded_at,
                       CAST(NULL AS TEXT) as reason, CAST(NULL AS TEXT) as operator,
                       1 as src, history_id as src_id
                FROM reward_histories {w1}
                ORDER BY awarded_at DESC, history_id DESC LIMIT {per_limit}
            ) h
            UNION ALL
            SELECT * FROM (
                SELECT user_id, reward_type, reward_value, item_id, item_quantity,
                       CAST(NULL AS INTEGER) as rule_id, CAST(NULL AS INTEGER) as milestone_number,
                       created_at as awarded_at, reason, operator,
                       2 as src, id as src_id
                FROM reward_distribution {w2}
                ORDER BY created_at DESC, id DESC LIMIT {per_limit}
            ) d
            UNION ALL
            SELECT * FROM (
                SELECT user_id, 'item' as reward_type, CAST(NULL AS REAL) as reward_value,
                       item_id, quantity as item_quantity,
                       CAST(NULL AS INTEGER) as rule_id, CAST(NULL AS INTEGER) as milestone_number,
                       operation_time as awarded_at, details as reason, '管理员' as operator,
                       3 as src, operation_id as src_id
                FROM item_operation_history {w3}
                ORDER BY operation_time DESC, operation_id DESC LIMIT {per_limit}
            ) g
        """
        return sql, p1 + p2 + p3

    def _stats_sql(self, user_id, start, end):
        """一次请求拿三张表的条数，避免三次往返。"""
        w1, p1 = self._conds(user_id, start, end, "awarded_at")
        w2, p2 = self._conds(user_id, start, end, "created_at")
        w3, p3 = self._conds(user_id, start, end, "operation_time",
                             extra_ap="operation_type='admin_grant'")
        sql = ("SELECT "
               f"(SELECT COUNT(*) FROM reward_histories {w1}) AS rule_cnt, "
               f"(SELECT COUNT(*) FROM reward_distribution {w2}) AS admin_cnt, "
               f"(SELECT COUNT(*) FROM item_operation_history {w3}) AS grant_cnt")
        return sql, p1 + p2 + p3

    async def _reload(self, user_id, start, end):
        await asyncio.sleep(0.05)
        self._current_uid = user_id
        self._current_start = start
        self._current_end = end
        self._loaded = 0
        self._has_more = True
        # 规则名/礼包内容各是一次云端查询，同步跑会把加载圈卡住；只在第一次进入时查
        if not self._maps_loaded:
            await asyncio.to_thread(self._load_rule_map)
            await asyncio.to_thread(self._load_gift_contents)
            self._maps_loaded = True

        def _query():
            try:
                # 每张表先按时间倒序取N条，再UNION合并，避免全表扫描
                # 每表取 INITIAL_LIMIT+1：只有一张表有数据时也能多出一条，用来判断"还有更多"
                union_sql, union_params = self._union_sql(
                    user_id, start, end, INITIAL_LIMIT + 1)
                rows = self.db.fetch_all(
                    f"""SELECT combined.*, u.username, i.name as item_name, i.quality as item_quality
                        FROM ({union_sql}) combined
                        LEFT JOIN users u ON combined.user_id=u.user_id
                        LEFT JOIN items i ON combined.item_id=i.id
                        ORDER BY combined.awarded_at DESC, combined.src, combined.src_id DESC
                        LIMIT ?""",
                    union_params + [INITIAL_LIMIT + 1])
                stats_sql, stats_params = self._stats_sql(user_id, start, end)
                stats = self.db.fetch_one(stats_sql, stats_params)
                return rows, stats, None
            except Exception as e:
                return None, None, str(e)

        rows, stats, err = await asyncio.to_thread(_query)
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
            rule_cnt = int(stats.get('rule_cnt') or 0)
            admin_cnt = int(stats.get('admin_cnt') or 0)
            grant_cnt = int(stats.get('grant_cnt') or 0)
        except (TypeError, ValueError):
            rule_cnt = admin_cnt = grant_cnt = 0
        for key, val in (('total', rule_cnt + admin_cnt + grant_cnt),
                         ('rule', rule_cnt), ('admin', admin_cnt),
                         ('grant', grant_cnt)):
            lbl = (self._stat_vals or {}).get(key)
            if lbl is not None:
                lbl.value = str(val)
        try:
            self.page.update()
        except Exception:
            pass

    async def _load_more(self):
        if not self._has_more:
            return
        await asyncio.sleep(0.05)
        offset = self._loaded
        user_id = self._current_uid
        start = self._current_start
        end = self._current_end

        def _query():
            try:
                # 每表取 (offset + PAGE_SIZE + 1) 条：外层要拿 OFFSET offset 之后的
                # PAGE_SIZE+1 条，单表独占全部记录时正好卡在这条边界上，少取 1 条会
                # 让最后一条永远翻不出来（41 条只显示 40 条）。
                per_limit = offset + PAGE_SIZE + 1
                union_sql, union_params = self._union_sql(user_id, start, end, per_limit)
                return self.db.fetch_all(
                    f"""SELECT combined.*, u.username, i.name as item_name, i.quality as item_quality
                        FROM ({union_sql}) combined
                        LEFT JOIN users u ON combined.user_id=u.user_id
                        LEFT JOIN items i ON combined.item_id=i.id
                        ORDER BY combined.awarded_at DESC, combined.src, combined.src_id DESC
                        LIMIT ? OFFSET ?""",
                    union_params + [PAGE_SIZE + 1, offset]), None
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

    def _render_rows(self, rows, replace=False):
        type_names = {'score': '积分', 'experience': '经验', 'star': '星星',
                      'item': '物品', 'lottery': '抽奖', 'gift': '礼包'}
        type_colors = {'score': '#4CAF50', 'experience': '#2196F3',
                       'star': '#FF9800', 'item': '#9C27B0', 'lottery': '#FF5722', 'gift': '#E91E63'}
        tiles = []
        for r in rows or []:
            rt = type_names.get(r['reward_type'], r['reward_type'] or '未知')
            rcolor = type_colors.get(r['reward_type'], '#9E9E9E')

            # 奖励名称（rule_name 或 管理员原因）
            if r.get('operator'):
                reward_name = r.get('reason') or '管理员发放'
            else:
                reward_name = self._rule_map.get(r.get('rule_id'), f"规则{r.get('rule_id','')}")
                ms = r.get('milestone_number')
                if ms:
                    reward_name = f"{reward_name} · 里程碑{ms}"

            # 奖励内容
            item_name = r.get('item_name') or f"物品{r.get('item_id','')}"
            quality = r.get('item_quality')
            name_color = self.QUALITY_COLORS.get(quality, '#9E9E9E') if quality else '#424242'
            qty = r.get('item_quantity')
            is_gift = (r['reward_type'] == 'gift')

            if is_gift:
                # 管理员发放礼包：显示礼包内容
                gift_items = self._gift_map.get(r.get('item_id'), [])
                if gift_items:
                    parts = []
                    for gi in gift_items:
                        gname = gi.get('item_name') or '?'
                        mn, mx = gi.get('min_quantity', 1), gi.get('max_quantity', 1)
                        qty_str = f"{mn}-{mx}" if mn != mx else str(mn)
                        is_g = gi.get('is_guaranteed')
                        guaranteed = "必掉" if (is_g == 1 or is_g == '1' or is_g is True) else "概率"
                        parts.append(f"{gname}×{qty_str}({guaranteed})")
                    content_text = "含: " + "、".join(parts)
                    content_row = ft.Text(content_text, size=11, color='#5D4037', no_wrap=False)
                else:
                    content_row = ft.Text(f"{item_name} ×{qty}", size=12, color=name_color, weight=ft.FontWeight.W_600)
            elif r['reward_type'] == 'item':
                content_row = ft.Row([
                    ft.Text(item_name, size=13, color=name_color, weight=ft.FontWeight.W_700),
                    ft.Text(f" ×{qty}", size=12, color=ft.Colors.GREY_700, weight=ft.FontWeight.W_600),
                ], spacing=0, vertical_alignment=ft.CrossAxisAlignment.CENTER)
            else:
                content_row = ft.Text(f"{rt} +{r.get('reward_value',0)}", size=13, color=rcolor, weight=ft.FontWeight.W_700)

            q_chip = self._quality_chip(quality) if quality and not is_gift else ft.Container()

            # 时间
            t = str(r.get('awarded_at', ''))[:19]

            # 三行卡片
            card = ft.Container(
                content=ft.Column([
                    # 第一行：用户名 + 类型
                    ft.Row([
                        ft.Text(r.get('username','?'), size=11, color=ft.Colors.GREY_600),
                        ft.Container(
                            content=ft.Text(rt, size=9, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD),
                            bgcolor=rcolor, border_radius=3,
                            padding=ft.padding.symmetric(horizontal=5, vertical=1)),
                        q_chip,
                    ], spacing=5, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    # 第二行：奖励名称（大字）
                    ft.Text(reward_name, size=14, weight=ft.FontWeight.W_700, color='#1A237E'),
                    # 第三行：奖励内容
                    content_row,
                    # 第四行：时间
                    ft.Text(t, size=10, color=ft.Colors.GREY_400),
                ], spacing=3, tight=True),
                padding=ft.padding.symmetric(horizontal=12, vertical=8),
                bgcolor=ft.Colors.WHITE, border_radius=8,
                margin=ft.margin.only(bottom=4),
            )
            tiles.append(card)

        if replace:
            self._list_view.controls = tiles
        else:
            self._list_view.controls = [
                c for c in self._list_view.controls
                if not isinstance(c, ft.Container) or not getattr(c, '_is_load_more', False)
            ] + tiles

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
            self._list_view.controls.append(self._empty("暂无奖励记录"))
        self.page.update()
