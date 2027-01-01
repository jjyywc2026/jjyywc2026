# pages/admin/operation_history.py
import asyncio
import datetime

import flet as ft
import json as _json
from .base import AdminBaseTab

PAGE_SIZE = 20
INITIAL_LIMIT = 20

# 操作类型中文名+颜色
TYPE_META = {
    'use':             {'name': '使用',     'color': '#43A047', 'icon': ft.Icons.PLAY_ARROW},
    'use_coupon':      {'name': '使用卡券', 'color': '#00897B', 'icon': ft.Icons.CONFIRMATION_NUMBER},
    'exchange':        {'name': '兑换',     'color': '#FB8C00', 'icon': ft.Icons.SWAP_HORIZ},
    'open_gift':       {'name': '开启礼包', 'color': '#EC407A', 'icon': ft.Icons.CARD_GIFTCARD},
    'open_gift_extra': {'name': '掉落明细', 'color': '#AB47BC', 'icon': ft.Icons.CARD_GIFTCARD},
    'synthesize':      {'name': '合成',     'color': '#8E24AA', 'icon': ft.Icons.BUILD},
    'use_key':         {'name': '使用钥匙', 'color': '#00ACC1', 'icon': ft.Icons.VPN_KEY},
    'admin_grant':     {'name': '管理员发放','color': '#5E35B1', 'icon': ft.Icons.REDEEM},
    'admin_delete':    {'name': '管理员删除','color': '#E53935', 'icon': ft.Icons.DELETE},
    'admin_edit':      {'name': '管理员修改','color': '#1565C0', 'icon': ft.Icons.EDIT},
}

ALL_TYPES = [k for k in TYPE_META.keys() if k != 'open_gift_extra']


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


class OperationHistoryTab(AdminBaseTab):
    """用户物品操作历史（详细显示，分页加载）"""

    def __init__(self, page):
        super().__init__(page)
        self._list_view = None
        self._user_tf = None
        self._type_dd = None
        self._start_tf = None
        self._end_tf = None
        self._stat_vals = {}
        self._current_uid = None
        self._current_type = "全部"
        self._current_start = ''
        self._current_end = ''
        self._loaded = 0
        self._has_more = True
        self._search_ring = None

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
                tile('use', '使用/兑换', '#2E7D32'),
                tile('open', '开启', '#AB47BC'),
                tile('synth', '合成', '#8E24AA'),
                tile('admin', '管理员操作', '#C62828'),
            ], spacing=4),
            padding=4, bgcolor=ft.Colors.WHITE, border_radius=10)

    def build(self):
        self._user_tf = ft.TextField(hint_text="用户ID(留空查全部)",
                                      prefix_icon=ft.Icons.PERSON, expand=True,
                                      border_radius=8, height=34, dense=True,
                                      text_size=12,
                                      content_padding=ft.padding.symmetric(horizontal=10, vertical=0),
                                      keyboard_type=ft.KeyboardType.NUMBER)
        type_opts = [ft.dropdown.Option("全部", "全部")] + [ft.dropdown.Option(t, TYPE_META[t]['name']) for t in ALL_TYPES]
        self._type_dd = ft.Dropdown(
            hint_text="操作类型", width=130, border_radius=8, value="全部",
            text_size=11, content_padding=ft.padding.symmetric(horizontal=8, vertical=0),
            options=type_opts)
        self._search_ring = ft.ProgressRing(width=16, height=16, color=ft.Colors.BLUE_400, visible=False)
        btn = ft.IconButton(
            ft.Icons.SEARCH, icon_size=18, tooltip="查询",
            on_click=lambda e: self._do_search(),
            style=ft.ButtonStyle(bgcolor=ft.Colors.BLUE_600, color=ft.Colors.WHITE,
                                 shape=ft.RoundedRectangleBorder(radius=8),
                                 padding=ft.padding.all(7)),
        )
        self._start_tf = ft.TextField(
            hint_text="开始日期", expand=True, height=34, border_radius=8,
            text_size=12, dense=True,
            content_padding=ft.padding.symmetric(horizontal=10, vertical=0))
        self._end_tf = ft.TextField(
            hint_text="结束日期", expand=True, height=34, border_radius=8,
            text_size=12, dense=True,
            content_padding=ft.padding.symmetric(horizontal=10, vertical=0))
        search_card = ft.Container(
            content=ft.Column([
                ft.Row([self._user_tf, self._type_dd, self._search_ring, btn],
                       spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Row([
                    self._start_tf, self._date_button(self._start_tf, "开始日期"),
                    ft.Text("至", size=10, color=ft.Colors.GREY_500),
                    self._end_tf, self._date_button(self._end_tf, "结束日期"),
                ], spacing=2, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            ], spacing=6, tight=True),
            padding=8, bgcolor=ft.Colors.WHITE, border_radius=10,
            shadow=ft.BoxShadow(blur_radius=6, color="#10000000",
                                offset=ft.Offset(0, 2)))
        self._list_view = ft.ListView(spacing=3, expand=True)
        return ft.Column([search_card, self._build_stats(), self._list_view],
                         spacing=6, expand=True)

    async def load_data(self):
        await self._reload(None, "全部", '', '')

    def _do_search(self):
        uid = None
        if self._user_tf.value and self._user_tf.value.strip():
            try:
                uid = int(self._user_tf.value.strip())
            except ValueError:
                self.snack("请输入有效的用户ID")
                return
        start, err = _parse_day(self._start_tf.value, "开始日期")
        if err:
            self.snack(err)
            return
        end, err = _parse_day(self._end_tf.value, "结束日期")
        if err:
            self.snack(err)
            return
        if start and end and start > end:
            self.snack("开始日期不能晚于结束日期")
            return
        self._search_ring.visible = True
        try:
            if self._search_ring.page is not None:
                self._search_ring.update()
        except Exception:
            pass
        self.page.run_task(self._reload, uid, self._type_dd.value, start, end)

    def _where_clause(self, user_id, op_type, start='', end=''):
        """主记录与统计共用的筛选条件，保证统计口径和列表一致。"""
        # 只排除 open_gift_extra（它是开箱的掉落明细，跟着主行一起渲染，避免重复计数）
        where = "WHERE operation_type != 'open_gift_extra'"
        params = []
        if user_id:
            where += " AND user_id=?"
            params.append(user_id)
        if op_type and op_type != "全部":
            where += " AND operation_type=?"
            params.append(op_type)
        if start:
            where += " AND operation_time >= ?"
            params.append(f"{start} 00:00:00")
        if end:
            where += " AND operation_time < ?"
            params.append(_next_day(end))
        return where, params

    def _stats_sql(self, user_id, op_type, start='', end=''):
        where, params = self._where_clause(user_id, op_type, start, end)
        # 所有类型都要落到格子里，否则“记录条数”会比各格之和大
        # （云端就漏了 335 条 synthesize、1 条 use_key、83 条 admin_grant）
        sql = ("SELECT COUNT(*) AS c, "
               "COALESCE(SUM(CASE WHEN operation_type IN "
               "('use','use_coupon','exchange','use_key') "
               "THEN 1 ELSE 0 END), 0) AS use_cnt, "
               "COALESCE(SUM(CASE WHEN operation_type = 'open_gift' "
               "THEN 1 ELSE 0 END), 0) AS open_cnt, "
               "COALESCE(SUM(CASE WHEN operation_type = 'synthesize' "
               "THEN 1 ELSE 0 END), 0) AS synth_cnt, "
               "COALESCE(SUM(CASE WHEN operation_type IN "
               "('admin_edit','admin_delete','admin_grant') "
               "THEN 1 ELSE 0 END), 0) AS admin_cnt "
               f"FROM item_operation_history {where}")
        return sql, params

    def _build_sql(self, user_id, op_type, limit, offset=None,
                   start='', end=''):
        where, params = self._where_clause(user_id, op_type, start, end)
        if offset is not None:
            params.extend([limit, offset])
        else:
            params.append(limit)
        limit_clause = "LIMIT ? OFFSET ?" if offset is not None else "LIMIT ?"
        sql = f"""SELECT ioh.*, u.username,
                         i.name as item_name, i.quality as item_quality, i.category as item_category,
                         ti.name as target_item_name, ti.quality as target_quality, ti.category as target_category
                  FROM (SELECT * FROM item_operation_history {where} ORDER BY operation_time DESC, operation_id DESC {limit_clause}) ioh
                  LEFT JOIN users u ON ioh.user_id=u.user_id
                  LEFT JOIN items i ON ioh.item_id=i.id
                  LEFT JOIN items ti ON ioh.target_item_id=ti.id
                  ORDER BY ioh.operation_time DESC, ioh.operation_id DESC"""
        return sql, params

    def _fetch_drop_records(self, main_rows, user_id=None):
        """查询主记录对应的 open_gift_extra 掉落记录（避免 LIMIT 截断掉落）"""
        if not main_rows:
            return []
        keys = set()
        for r in main_rows:
            if r.get('operation_type') == 'open_gift':
                keys.add((r.get('user_id'), r.get('item_id'), str(r.get('operation_time', ''))[:19]))
        if not keys:
            return []
        # 分批查询（每批 50 个键）
        all_drops = []
        key_list = list(keys)
        for i in range(0, len(key_list), 50):
            batch = key_list[i:i+50]
            where_parts = []
            params = []
            for uid, iid, ot in batch:
                where_parts.append("(e.user_id=? AND e.item_id=? AND e.operation_time=?)")
                params.extend([uid, iid, ot])
            sql = f"""SELECT e.*, u.username,
                             i.name as item_name, i.quality as item_quality, i.category as item_category,
                             ti.name as target_item_name, ti.quality as target_quality, ti.category as target_category
                      FROM item_operation_history e
                      LEFT JOIN users u ON e.user_id=u.user_id
                      LEFT JOIN items i ON e.item_id=i.id
                      LEFT JOIN items ti ON e.target_item_id=ti.id
                      WHERE e.operation_type='open_gift_extra' AND ({' OR '.join(where_parts)})
                      ORDER BY e.operation_time DESC"""
            try:
                rows = self.db.fetch_all(sql, params)
                all_drops.extend(rows or [])
            except Exception as e:
                print(f"[operation_history] 查询掉落记录失败: {e}")
        return all_drops

    def _merge_drops(self, rows, drops):
        """把掉落记录插到对应开箱行后面。

        以前直接 rows + drops，掉落全堆在列表末尾，看起来像“最后一个开箱掉的”
        """
        rows = list(rows or [])
        if not drops:
            return rows
        bucket = {}
        for d in drops:
            key = (d.get('user_id'), d.get('item_id'),
                   str(d.get('operation_time', ''))[:19])
            bucket.setdefault(key, []).append(d)
        merged = []
        for r in rows:
            merged.append(r)
            if r.get('operation_type') == 'open_gift':
                key = (r.get('user_id'), r.get('item_id'),
                       str(r.get('operation_time', ''))[:19])
                merged.extend(bucket.pop(key, []))
        # 找不到主行的掉落兜底放末尾，避免直接丢数据
        for rest in bucket.values():
            merged.extend(rest)
        return merged

    async def _reload(self, user_id, op_type, start='', end=''):
        await asyncio.sleep(0.05)
        self._current_uid = user_id
        self._current_type = op_type
        self._current_start = start
        self._current_end = end
        self._loaded = 0
        self._has_more = True

        def _query():
            try:
                sql, params = self._build_sql(user_id, op_type, INITIAL_LIMIT + 1,
                                              start=start, end=end)
                stats_sql, stats_params = self._stats_sql(user_id, op_type, start, end)
                return self.db.fetch_all(sql, params), self.db.fetch_one(
                    stats_sql, stats_params), None
            except Exception as e:
                return None, None, str(e)

        rows, stats, err = await asyncio.to_thread(_query)
        if err:
            self.snack(f"加载失败: {err}")
            self._search_ring.visible = False
            return
        self._apply_stats(stats)
        rows = rows or []
        self._has_more = len(rows) > INITIAL_LIMIT
        rows = rows[:INITIAL_LIMIT]
        # 追加对应的掉落记录（避免 LIMIT 截断）
        drops = await asyncio.to_thread(lambda: self._fetch_drop_records(rows, user_id))
        all_rows = self._merge_drops(rows, drops)
        self._loaded = len(rows)
        self._render_rows(all_rows, replace=True)
        self._search_ring.visible = False
        try:
            if self._search_ring.page is not None:
                self._search_ring.update()
        except Exception:
            pass

    def _apply_stats(self, stats):
        stats = stats or {}
        try:
            total = int(stats.get('c') or 0)
            use_cnt = int(stats.get('use_cnt') or 0)
            open_cnt = int(stats.get('open_cnt') or 0)
            synth_cnt = int(stats.get('synth_cnt') or 0)
            admin_cnt = int(stats.get('admin_cnt') or 0)
        except (TypeError, ValueError):
            total = use_cnt = open_cnt = synth_cnt = admin_cnt = 0
        for key, val in (('total', total), ('use', use_cnt),
                         ('open', open_cnt), ('synth', synth_cnt),
                         ('admin', admin_cnt)):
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
        op_type = self._current_type

        def _query():
            try:
                sql, params = self._build_sql(
                    user_id, op_type, PAGE_SIZE + 1, offset,
                    start=self._current_start, end=self._current_end)
                return self.db.fetch_all(sql, params), None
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
        # 追加对应的掉落记录
        drops = await asyncio.to_thread(lambda: self._fetch_drop_records(rows, user_id))
        all_rows = self._merge_drops(rows, drops)
        self._loaded += len(rows)
        self._render_rows(all_rows, replace=False)

    def _parse_details(self, details):
        """解析details JSON，返回字典"""
        if not details:
            return {}
        details = str(details).strip()
        if not (details.startswith('{') or details.startswith('[')):
            return {'_raw': details}
        try:
            return _json.loads(details)
        except Exception:
            return {'_raw': details}

    def _quality_color(self, quality):
        return self.QUALITY_COLORS.get(quality, '#9E9E9E') if quality else '#9E9E9E'

    def _item_chip(self, name, quality, quantity, prefix=""):
        """物品标签：名称(品质色) + 数量"""
        if not name:
            return None
        qcolor = self._quality_color(quality)
        parts = []
        if prefix:
            parts.append(ft.Text(prefix, size=10, color=ft.Colors.GREY_500))
        if quantity and quantity != 1:
            parts.append(ft.Text(f"{quantity}×", size=10, color=ft.Colors.GREY_700, weight=ft.FontWeight.W_600))
        parts.append(ft.Text(name, size=11, color=qcolor, weight=ft.FontWeight.W_700))
        if quality:
            parts.append(ft.Container(
                content=ft.Text(quality, size=8, color="white", weight=ft.FontWeight.BOLD),
                bgcolor=qcolor, border_radius=3,
                padding=ft.padding.symmetric(horizontal=3, vertical=0),
                margin=ft.margin.only(left=2)))
        return ft.Row(parts, spacing=2, vertical_alignment=ft.CrossAxisAlignment.CENTER, wrap=True)

    def _render_rows(self, rows, replace=False):
        # ---- 预处理：把 open_gift_extra 合并到对应的 open_gift ----
        extra_map = {}
        for r in rows or []:
            if r.get('operation_type') == 'open_gift_extra':
                key = (r.get('user_id'), r.get('item_id'), str(r.get('operation_time', ''))[:19])
                extra_map.setdefault(key, []).append(r)

        tiles = []
        for r in rows or []:
            op_type = r.get('operation_type', '')
            if op_type == 'open_gift_extra':
                continue

            meta = TYPE_META.get(op_type, {'name': op_type or '未知', 'color': '#757575', 'icon': ft.Icons.FIBER_MANUAL_RECORD})
            tname = meta['name']
            tcolor = meta['color']
            # 开启操作：根据源物品分类区分开启宝箱/开启礼包
            if op_type == 'open_gift':
                item_cat = r.get('item_category', '')
                if item_cat == '宝箱':
                    tname = '开启宝箱'
                elif item_cat == '礼包':
                    tname = '开启礼包'
                else:
                    tname = '开启'

            det = self._parse_details(r.get('details', ''))
            username = r.get('username', '?')
            time_str = str(r.get('operation_time', ''))[:19]

            # 源物品（操作对象）
            src_name = r.get('item_name') or det.get('source_item_name') or f"物品{r.get('item_id','')}"
            src_q = r.get('item_quality') or det.get('source_quality') or det.get('source_item_quality')
            src_qty = r.get('quantity', '')
            src_color = self.QUALITY_COLORS.get(src_q, '#9E9E9E') if src_q else '#424242'
            # 开启操作：类型标签背景色跟随物品品质色
            if op_type == 'open_gift' and src_q:
                tcolor = src_color

            # 目标物品
            tgt_name = r.get('target_item_name') or det.get('target_item_name')
            tgt_q = r.get('target_quality') or det.get('target_quality')
            tgt_qty = r.get('target_quantity') or det.get('target_quantity')

            # ---- 第二行：操作描述（大字）----
            action_verb = {'use': '使用', 'use_coupon': '使用', 'exchange': '兑换',
                           'open_gift': '开启', 'synthesize': '合成',
                           'use_key': '用钥匙开箱',
                           'admin_grant': '管理员发放',
                           'admin_delete': '删除', 'admin_edit': '修改'}.get(op_type, tname)
            qty_str = f" ×{src_qty}" if src_qty and src_qty != 1 else ""
            title_text = f"{action_verb} {src_name}{qty_str}"

            # ---- 第三行：消耗/获得内容 ----
            content_parts = []

            # 开启礼包：所有掉落物品（来自 open_gift_extra 明细）
            if op_type == 'open_gift':
                key = (r.get('user_id'), r.get('item_id'), str(r.get('operation_time', ''))[:19])
                extras = extra_map.get(key, [])
                drops = []
                for ex in extras:
                    ex_det = self._parse_details(ex.get('details', ''))
                    ex_name = ex.get('target_item_name') or ex_det.get('target_item_name') or ex_det.get('item_name')
                    ex_q = ex.get('target_quality') or ex_det.get('target_quality')
                    ex_qty = ex.get('target_quantity') or ex_det.get('target_quantity') or ex_det.get('drop_quantity')
                    if ex_name:
                        drops.append((ex_name, ex_q, ex_qty))
                # 兼容旧数据：无 open_gift_extra 明细时，从主记录 target_item 取掉落
                if not drops and tgt_name:
                    drops.append((tgt_name, tgt_q, tgt_qty))
                if drops:
                    content_parts.append(ft.Text("获得:", size=11, color='#2E7D32', weight=ft.FontWeight.W_600))
                    for idx, (dname, dq, dqty) in enumerate(drops):
                        dqty_s = f"×{dqty}" if dqty and dqty != 1 else ""
                        dcolor = self.QUALITY_COLORS.get(dq, '#9E9E9E')
                        prefix = "、" if idx > 0 else ""
                        content_parts.append(ft.Text(f"{prefix}{dname}{dqty_s}", size=11, color=dcolor, weight=ft.FontWeight.W_600))
                    det_drops = det.get('drop_count', len(drops))
                    det_total = det.get('total_drop_quantity', sum(d[2] or 0 for d in drops))
                    content_parts.append(ft.Text(f"（{det_drops}种，共{det_total}个）", size=9, color='#AB47BC'))
            elif tgt_name:
                tqty_s = f"×{tgt_qty}" if tgt_qty and tgt_qty != 1 else ""
                tgt_color = self.QUALITY_COLORS.get(tgt_q, '#9E9E9E') if tgt_q else '#2E7D32'
                content_parts.append(ft.Text("获得:", size=11, color='#2E7D32', weight=ft.FontWeight.W_600))
                content_parts.append(ft.Text(f"{tgt_name}{tqty_s}", size=11, color=tgt_color, weight=ft.FontWeight.W_600))

            # 消耗信息
            if det.get('coin_count'):
                content_parts.append(ft.Text(f"消耗{det['coin_count']}金币", size=10, color='#F57C00'))
            if det.get('reward_type'):
                rt = det['reward_type']
                rv = det.get('reward_value', 0)
                reward_label = {'score': '积分', 'exp': '经验', 'lottery': '抽奖', 'star': '星星', 'time': '分钟'}.get(rt, rt)
                content_parts.append(ft.Text(f"+{rv}{reward_label}", size=10, color='#2E7D32', weight=ft.FontWeight.W_600))
            if det.get('updated_points') is not None:
                content_parts.append(ft.Text(f"余额:{det['updated_points']}", size=9, color=ft.Colors.GREY_500))
            if det.get('updated_stars') is not None:
                content_parts.append(ft.Text(f"星星:{det['updated_stars']}", size=9, color=ft.Colors.GREY_500))
            if det.get('source_quality') and det.get('target_quality') and op_type == 'synthesize':
                content_parts.append(ft.Text(f"{det['source_quality']}→{det['target_quality']}", size=10,
                    color=self.QUALITY_COLORS.get(det['target_quality'], '#9E9E9E'), weight=ft.FontWeight.W_600))

            # 管理员操作备注
            if op_type in ('admin_delete', 'admin_edit'):
                raw = det.get('_raw', r.get('details', ''))
                if raw:
                    content_parts.append(ft.Text(str(raw)[:60], size=10, color='#E53935' if op_type == 'admin_delete' else ft.Colors.GREY_600))

            # 如果没有内容行，显示原始备注
            if not content_parts and det.get('_raw') and op_type != 'open_gift':
                content_parts.append(ft.Text(det['_raw'], size=10, color=ft.Colors.GREY_500))

            content_row = ft.Row(content_parts, spacing=6, wrap=True, vertical_alignment=ft.CrossAxisAlignment.CENTER) if content_parts else ft.Container()

            # 品质标签
            q_chip = self._quality_chip(src_q) if src_q else ft.Container()

            # 合并后的完整数据（用于详情弹窗）
            full_detail = dict(det)
            if op_type == 'open_gift':
                key = (r.get('user_id'), r.get('item_id'), str(r.get('operation_time', ''))[:19])
                extras = extra_map.get(key, [])
                if extras:
                    extra_list = []
                    for ex in extras:
                        ex_det = self._parse_details(ex.get('details', ''))
                        extra_list.append({
                            'operation_id': ex.get('operation_id'),
                            '掉落物品': ex.get('target_item_name') or ex_det.get('target_item_name') or ex_det.get('item_name'),
                            '品质': ex.get('target_quality') or ex_det.get('target_quality'),
                            '数量': ex.get('target_quantity') or ex_det.get('target_quantity') or ex_det.get('drop_quantity'),
                            '掉落序号': f"{len(extra_list)+1}",
                        })
                    full_detail['_drop_details'] = extra_list

            # ---- 四行卡片（桌面版风格）----
            card = ft.Container(
                content=ft.Column([
                    # 第一行：用户名 + 操作类型 + 品质
                    ft.Row([
                        ft.Text(username, size=11, color=ft.Colors.GREY_600),
                        ft.Container(content=ft.Text(tname, size=9, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD),
                            bgcolor=tcolor, border_radius=3, padding=ft.padding.symmetric(horizontal=5, vertical=1)),
                        q_chip,
                    ], spacing=5, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    # 第二行：操作描述（大字）
                    ft.Text(title_text, size=14, weight=ft.FontWeight.W_700, color=src_color),
                    # 第三行：消耗/获得内容
                    content_row,
                    # 第四行：时间
                    ft.Text(time_str, size=10, color=ft.Colors.GREY_400),
                ], spacing=3, tight=True),
                padding=ft.padding.symmetric(horizontal=12, vertical=8),
                bgcolor=ft.Colors.WHITE, border_radius=8,
                margin=ft.margin.only(bottom=4),
                shadow=ft.BoxShadow(blur_radius=2, color="#08000000", offset=ft.Offset(0, 1)),
                on_click=lambda e, d=full_detail, row=r: self._show_detail(d, row),
                ink=True,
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
            self._list_view.controls.append(self._empty("暂无操作记录"))
        self.page.update()

    def _show_detail(self, det, row=None):
        """点击卡片显示映射后的易读详情"""
        # 字段中文名映射
        FIELD_MAP = {
            'source_item_name': '来源物品', 'source_item_id': '来源物品ID',
            'source_item_quality': '来源品质', 'source_item_category': '来源分类',
            'source_quality': '来源品质',
            'target_item_name': '目标物品', 'target_item_id': '目标物品ID',
            'target_quality': '目标品质', 'target_item_category': '目标分类',
            'target_quantity': '目标数量',
            'reward_type': '奖励类型', 'reward_value': '奖励数值',
            'updated_points': '更新后积分', 'updated_stars': '更新后星星',
            'coin_count': '消耗金币', 'chest_quality': '礼包品质',
            'drop_index': '掉落序号', 'total_drops': '总掉落数',
            'is_extra_drop': '是否额外掉落', 'operation_time': '操作时间',
            'quantity': '数量',
            'gift_name': '礼包名称', 'gift_quantity': '礼包数量',
            'drop_count': '掉落种类', 'total_drop_quantity': '掉落总数',
            'item_name': '物品名称', 'drop_quantity': '掉落数量',
            'before_quantity': '操作前数量', 'before_target_quantity': '操作前数量',
        }
        REWARD_MAP = {'score': '积分', 'exp': '经验', 'lottery': '抽奖次数', 'star': '星星', 'time': '分钟'}

        lines = []
        # 基础信息（来自row）
        if row:
            op_type = row.get('operation_type', '')
            meta = TYPE_META.get(op_type, {'name': op_type or '未知'})
            type_name = meta['name']
            # 开启操作：根据源物品分类区分开启宝箱/开启礼包
            if op_type == 'open_gift':
                item_cat = row.get('item_category', '')
                if item_cat == '宝箱':
                    type_name = '开启宝箱'
                elif item_cat == '礼包':
                    type_name = '开启礼包'
                else:
                    type_name = '开启'
            lines.append(("操作类型", type_name))
            lines.append(("操作ID", str(row.get('operation_id', ''))))
            lines.append(("用户", row.get('username', '?')))
            lines.append(("用户ID", str(row.get('user_id', ''))))
            lines.append(("操作时间", str(row.get('operation_time', ''))[:19]))
            src_name = row.get('item_name') or det.get('source_item_name') or f"物品{row.get('item_id','')}"
            lines.append(("操作物品", src_name))
            if row.get('item_quality') or det.get('source_item_quality'):
                lines.append(("物品品质", row.get('item_quality') or det.get('source_item_quality')))
            lines.append(("物品数量", str(row.get('quantity', ''))))
            if row.get('target_item_name') or det.get('target_item_name'):
                lines.append(("获得物品", row.get('target_item_name') or det.get('target_item_name')))
                if row.get('target_quality') or det.get('target_quality'):
                    lines.append(("获得品质", row.get('target_quality') or det.get('target_quality')))
                if row.get('target_quantity') or det.get('target_quantity'):
                    lines.append(("获得数量", str(row.get('target_quantity') or det.get('target_quantity'))))
            lines.append(("---", "---"))

        # details 字段映射
        for k, v in det.items():
            if k == '_raw':
                lines.append(("备注", v))
                continue
            if k == '_drop_details':
                continue
            label = FIELD_MAP.get(k, k)
            if k == 'reward_type' and v in REWARD_MAP:
                v = REWARD_MAP[v]
            if k == 'is_extra_drop':
                v = "是" if v else "否"
            lines.append((label, str(v)))

        # 掉落明细
        drop_list = det.get('_drop_details')
        # 兼容旧数据：无 _drop_details 时从 row target_item 取
        if not drop_list and row and row.get('target_item_name'):
            drop_list = [{
                '掉落物品': row.get('target_item_name'),
                '品质': row.get('target_quality'),
                '数量': row.get('target_quantity'),
            }]
        if drop_list:
            lines.append(("---", "---"))
            lines.append(("掉落明细", f"共{len(drop_list)}种"))
            for i, ex in enumerate(drop_list, 1):
                dname = ex.get('掉落物品', ex.get('item_name', '?'))
                dqty = ex.get('数量', ex.get('drop_quantity', '?'))
                dq = ex.get('品质', ex.get('target_quality', '?'))
                lines.append((f"  掉落{i}", f"{dname} ×{dqty} ({dq})"))

        # 构建列表
        rows_ui = []
        for label, value in lines:
            if label == "---":
                rows_ui.append(ft.Divider(height=1, color=ft.Colors.GREY_200))
            else:
                rows_ui.append(ft.Row([
                    ft.Container(width=90, content=ft.Text(label, size=11, color=ft.Colors.GREY_500, weight=ft.FontWeight.W_500)),
                    ft.Text(value, size=11, color=ft.Colors.GREY_800, weight=ft.FontWeight.W_600, selectable=True),
                ], spacing=4, vertical_alignment=ft.CrossAxisAlignment.START))

        dlg = ft.AlertDialog(
            title=ft.Row([
                ft.Container(content=ft.Icon(ft.Icons.INFO_OUTLINE, size=16, color=ft.Colors.WHITE),
                             bgcolor=ft.Colors.BLUE_600, border_radius=6, padding=4),
                ft.Text("操作详情", size=15, weight=ft.FontWeight.BOLD),
            ], spacing=8),
            content=ft.Container(
                content=ft.Column(rows_ui, spacing=4, tight=True, scroll=ft.ScrollMode.ADAPTIVE),
                width=340, height=400, padding=8),
            actions=[ft.TextButton("关闭", on_click=lambda e: self._close_dialog(dlg))],
        )
        self.page.open(dlg)
