# pages/barchart.py
import flet as ft
try:
    from ui_components import show_toast as _toast
except Exception:
    def _toast(page, message, kind="info", duration=2.6):
        page.open(ft.SnackBar(ft.Text(str(message)), duration=int(duration * 1000)))

import time
import asyncio
from colorsys import hsv_to_rgb
from pages.word_scoring import (load_user_tiers, is_mastered, data_version,
                                display_percent, load_word_evidence, load_word_detail)


# ========== 配色 ==========
class _C:
    BG           = "#F0F4F8"
    CARD         = "#FFFFFF"
    PRIMARY      = "#4A90D9"
    PRIMARY_LT   = "#7EC0F5"
    ACCENT       = "#7C6FF0"
    TEXT         = "#2C3E50"
    TEXT_SEC     = "#8A9BB0"
    TRACK        = "#E8EDF3"
    # 单词五档颜色（学生端最新算法）
    CAT_EXPERT    = "#1B9E5A"   # 已精通 深绿
    CAT_MASTERED  = "#2ECC71"   # 已掌握 绿
    CAT_LEARNING  = "#5B8DEF"   # 待巩固 蓝
    CAT_REVIEW    = "#F5A623"   # 初始期 橙
    CAT_UNMASTER  = "#E74C3C"   # 陌生词 红
    CAT_UNLEARNED = "#9AA7B5"   # 未学（没有 user_words 记录，不属于五档）


# 五档定义（顺序、key、中文名、颜色）；掌握率分子 = 已精通 + 已掌握
CATEGORIES = [
    ('expert',    '已精通', _C.CAT_EXPERT),
    ('mastered',  '已掌握', _C.CAT_MASTERED),
    ('learning',  '待巩固', _C.CAT_LEARNING),
    ('review',    '初始期', _C.CAT_REVIEW),
    ('unmastered','陌生词', _C.CAT_UNMASTER),
]


def _mastered_of(counts):
    """掌握率分子：已精通 + 已掌握（与桌面看板合并口径一致）"""
    return sum(v for k, v in (counts or {}).items() if is_mastered(k))

class BarChartPage:
    """单词掌握率条形图 + 五档单词列表（移动端）"""

    def __init__(self, page: ft.Page, user_data: dict, selected_user_id, selected_grade):
        self.page = page
        self.user_data = user_data
        self.selected_user_id = selected_user_id
        self.is_admin = user_data.get('type') == "admin"
        self.db = page._local_db   # 走本地副本查询

        # 从 user_data 提取用户信息
        self.user_id = user_data.get('id', 1)
        self.username = user_data.get('username', '测试用户')

        # 初始状态
        self.selected_grade = selected_grade if selected_grade != '全部' else '全部'
        self.selected_unit = None
        # 若预选了年级则直接进入单元视图
        self._view = 'unit' if self.selected_grade != '全部' else 'grade'
        self._selected_cat = 'mastered'

        # 控件引用
        self._chart_container = None
        self._title_ref = None
        self._back_btn = None
        self._legend_ref = None
        self._user_name_ref = None

        # 用户列表（admin切换用户时用）
        self._user_list = self._load_user_list() if self.is_admin else []

        # 数据缓存（值为 (timestamp, data)，5分钟TTL）
        self.sorted_grades = []
        self._grade_cache = None       # (ts, [{'name','total','mastered'}]) or None
        self._unit_cache = {}          # {grade: (ts, {'上册':[...], '下册':[...]})}
        self._word_cache = {}          # {(grade,unit,vol): (ts, {cat:[...]})}
        self._score_cache = {}         # {cache_key: (ts, {wid:(score,status)})}
        self._cache_ttl = 300          # 5分钟
        self._cache_ver = None         # 缓存对应的数据版本号（同步后失效）

    # ================================================================
    # 数据库查询
    # ================================================================
    def _query_uid(self):
        """只认显式选中的用户；“全部用户”不自动回退到登录用户"""
        return self.selected_user_id

    # ================================================================
    # 掌握档位（只读 user_words，不重算）
    # ================================================================
    def _sync_cache_version(self):
        """同步/重算后数据版本变化 → 立刻丢页面缓存，不用干等 5 分钟"""
        ver = data_version()
        if self._cache_ver != ver:
            self._score_cache.clear()
            self._unit_cache.clear()
            self._word_cache.clear()
            self._grade_cache = None
            self._cache_ver = ver

    def _compute_all_scores(self, user_id):
        """读取该用户所有单词档位，带5分钟页面缓存（保留旧方法名兼容调用）"""
        if user_id is None:
            return {}
        self._sync_cache_version()
        cache_key = f"scores_{user_id}"
        now = time.time()
        if cache_key in self._score_cache:
            ts, val = self._score_cache[cache_key]
            if now - ts < self._cache_ttl:
                return val
        self._score_cache[cache_key] = (now, load_user_tiers(self.db, user_id))
        return self._score_cache[cache_key][1]

    # ================================================================
    # 用户切换（标签页内 BottomSheet）
    # ================================================================
    def _snack(self, msg, kind="info"):
        _toast(self.page, msg, kind)

    def _load_user_list(self):
        if not self.is_admin:
            return [(self.user_id, self.username)]
        try:
            rows = self.db.fetch_all("SELECT user_id, username FROM users ORDER BY username")
            return [(r['user_id'], r['username']) for r in rows] if rows else []
        except Exception as e:
            print(f"[barchart] 用户列表加载失败: {e}")
            return [(self.user_id, self.username)]

    def _get_selected_user_name(self):
        if self.selected_user_id is None:
            return "全部"
        for uid, name in self._user_list:
            if uid == self.selected_user_id:
                return name
        return self.username

    def _open_user_sheet(self, e):
        if not self.is_admin:
            self._snack("您没有权限查看其他用户数据")
            return
        users = self._load_user_list()
        controls = [
            ft.ListTile(
                leading=ft.Icon(ft.Icons.PEOPLE, color=ft.Colors.BLUE_500),
                title=ft.Text("全部用户", size=16),
                on_click=lambda _: self._select_user(None),
                selected=self.selected_user_id is None,
            )
        ]
        for uid, name in users:
            controls.append(ft.ListTile(
                leading=ft.Icon(ft.Icons.PERSON, color=ft.Colors.GREY_600),
                title=ft.Text(name, size=16),
                on_click=lambda _, u=uid: self._select_user(u),
                selected=self.selected_user_id == uid,
            ))
        sheet = ft.BottomSheet(
            content=ft.Container(padding=ft.padding.all(16), content=ft.Column([
                ft.Text("选择用户", size=18, weight=ft.FontWeight.BOLD, color=ft.Colors.BLUE_800),
                ft.Divider(height=1),
                ft.ListView(controls=controls, height=300),
            ], spacing=12)),
            is_scroll_controlled=False, enable_drag=True,
        )
        self.page.open(sheet)

    def _select_user(self, user_id):
        self.selected_user_id = user_id
        # 清缓存
        self._grade_cache = None
        self._unit_cache.clear()
        self._word_cache.clear()
        if hasattr(self, '_score_cache'):
            self._score_cache.clear()
        # 关闭底部弹窗
        for o in list(self.page.overlay):
            if isinstance(o, ft.BottomSheet):
                self.page.close(o)
        self._view = 'grade'
        self.selected_unit = None
        self.page.update()
        if getattr(self, 'on_user_change', None):
            self.on_user_change(user_id)

    def _load_grades(self):
        """从 grades 表加载年级列表 + 各年级总单词数/已掌握数（读 user_words 档位），5分钟缓存"""
        self._sync_cache_version()
        now = time.time()
        if self._grade_cache is not None:
            ts, items = self._grade_cache
            if now - ts < self._cache_ttl:
                return items
        uid = self._query_uid()
        if uid is None:
            self.sorted_grades = []
            self._grade_cache = (now, [])
            return []
        try:
            total_rows = self.db.fetch_all(
                "SELECT g.grade_name, COUNT(w.word_id) as total "
                "FROM grades g "
                "LEFT JOIN volumes v ON g.grade_id = v.grade_id "
                "LEFT JOIN units u ON v.volume_id = u.volume_id "
                "LEFT JOIN words w ON u.unit_id = w.unit_id "
                "GROUP BY g.grade_id, g.grade_name "
                "ORDER BY g.grade_id"
            )
            # 读 user_words 五档，按年级统计五档人数（未学不计入五档）
            scores = self._compute_all_scores(uid) if uid else {}
            if not scores:
                # 档位表可能还没同步完；不缓存空结果
                return []
            counts_map = {}
            word_grade_rows = self.db.fetch_all(
                "SELECT w.word_id, g.grade_name FROM words w "
                "JOIN units u ON w.unit_id=u.unit_id "
                "JOIN volumes v ON u.volume_id=v.volume_id "
                "JOIN grades g ON v.grade_id=g.grade_id"
            )
            for r in word_grade_rows:
                gname = r['grade_name']
                counts_map.setdefault(gname, {k: 0 for k, _, _ in CATEGORIES})
                tier = scores.get(int(r['word_id']))
                if tier is None:
                    continue
                counts_map[gname][tier[1]] += 1

            items = []
            for r in total_rows:
                gname = r['grade_name']
                total = int(r['total'] or 0)
                counts = counts_map.get(gname, {k: 0 for k, _, _ in CATEGORIES})
                mastered = _mastered_of(counts)
                learned = sum(counts.values())
                if total > 0:
                    items.append({'name': gname, 'total': total, 'learned': learned,
                                  'mastered': mastered, 'counts': counts})
            self.sorted_grades = [it['name'] for it in items]
            self._grade_cache = (now, items)
        except Exception as e:
            print(f"[barchart] 年级数据加载失败: {e}")
            self._grade_cache = (now, [])
        return self._grade_cache[1]

    def _load_units(self, grade):
        """加载某年级各单元（上册/下册）的总单词数/已掌握数，5分钟缓存"""
        self._sync_cache_version()
        now = time.time()
        if grade in self._unit_cache:
            ts, val = self._unit_cache[grade]
            if now - ts < self._cache_ttl:
                return val
        uid = self._query_uid()
        volumes = {"上册": [], "下册": []}
        if uid is None:
            return volumes
        try:
            rows = self.db.fetch_all(
                "SELECT u.unit_name, v.volume_type, u.unit_id, "
                "COUNT(DISTINCT w.word_id) as total "
                "FROM words w "
                "JOIN units u ON w.unit_id = u.unit_id "
                "JOIN volumes v ON u.volume_id = v.volume_id "
                "JOIN grades g ON v.grade_id = g.grade_id "
                "WHERE g.grade_name = ? "
                "GROUP BY u.unit_id, u.unit_name, v.volume_type "
                "ORDER BY v.volume_type, u.unit_name",
                [grade]
            )
            # 读 user_words 五档，统计每个 unit 的五档人数
            scores = self._compute_all_scores(uid) if uid else {}
            if not scores:
                # 档位表可能还没同步完；不缓存空结果
                return volumes

            for r in rows:
                vol_raw = str(r['volume_type'] or '')
                vol = '上册' if '上' in vol_raw else '下册'
                # 查该单元的 word_id 列表，按 status 统计五档（未学不计入）
                unit_words = self.db.fetch_all(
                    "SELECT word_id FROM words WHERE unit_id = ?",
                    [r['unit_id']]
                )
                counts = {k: 0 for k, _, _ in CATEGORIES}
                for uw in unit_words:
                    tier = scores.get(int(uw['word_id']))
                    if tier is not None:
                        counts[tier[1]] += 1
                volumes[vol].append({
                    'unit': r['unit_name'],
                    'total': int(r['total'] or 0),
                    'learned': sum(counts.values()),
                    'mastered': _mastered_of(counts),
                    'counts': counts,
                })
        except Exception as e:
            print(f"[barchart] 单元数据加载失败: {e}")
        self._unit_cache[grade] = (now, volumes)
        return volumes

    def _load_words(self, grade, unit_name, volume_type):
        """加载某单元的五档单词详情（读 user_words 档位，包含未学过的单词），5分钟缓存"""
        self._sync_cache_version()
        key = (grade, unit_name, volume_type)
        now = time.time()
        if key in self._word_cache:
            ts, val = self._word_cache[key]
            if now - ts < self._cache_ttl:
                return val
        uid = self._query_uid()
        grouped = {k: [] for k, _, _ in CATEGORIES}
        grouped['unlearned'] = []
        if uid is None:
            return grouped
        try:
            # 查该单元所有单词（含未学过的）
            rows = self.db.fetch_all(
                "SELECT w.word_id, w.word, w.meaning "
                "FROM words w "
                "JOIN units u ON w.unit_id = u.unit_id "
                "JOIN volumes v ON u.volume_id = v.volume_id "
                "JOIN grades g ON v.grade_id = g.grade_id "
                "WHERE g.grade_name = ? AND u.unit_name = ? AND v.volume_type = ? "
                "ORDER BY w.word_id",
                [grade, unit_name, volume_type]
            )
            scores = self._compute_all_scores(uid) if uid else {}
            if not scores:
                # 档位表可能还没同步完；不缓存空结果，下一次查询能立刻读到
                return grouped
            # 陌生词卡片不显示百分比，只显示“总作答 / 独立答对”，用一次批量查询取证据
            unk_ids = [int(r['word_id']) for r in rows
                       if int(r['word_id']) in scores
                       and scores.get(int(r['word_id']), (0.0, 'unmastered'))[1] == 'unmastered']
            evidence = load_word_evidence(self.db, uid, unk_ids) if unk_ids else {}
            for r in rows:
                wid = int(r['word_id'])
                if wid not in scores:
                    # 没有 user_words 记录 = 未学，不属于五档，不能计入陌生词
                    grouped['unlearned'].append((r['word'] or '', r['meaning'] or '', 0.0, None, wid))
                    continue
                score, status = scores.get(wid, (0.0, 'unmastered'))
                grouped[status].append((
                    r['word'] or '',
                    r['meaning'] or '',
                    score,
                    evidence.get(wid) if status == 'unmastered' else None,
                    wid,
                ))
        except Exception as e:
            print(f"[barchart] 单词数据加载失败: {e}")
        self._word_cache[key] = (now, grouped)
        return grouped

    async def load_data(self):
        """预加载年级数据，刷新视图"""
        self._grade_cache = None
        self._unit_cache.clear()
        self._word_cache.clear()
        self._load_grades()
        if self._chart_container is not None:
            self._refresh()

    async def reload(self, msg="加载中..."):
        """带 loading 的刷新：先在图表区显示转圈，再查数据渲染"""
        if self._chart_container is not None:
            self._chart_container.content = ft.Container(
                content=ft.Column([
                    ft.ProgressRing(width=40, height=40, stroke_width=4, color=_C.PRIMARY),
                    ft.Text(msg, size=14, color=_C.TEXT_SEC),
                ], alignment=ft.MainAxisAlignment.CENTER,
                   horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=14),
                expand=True, alignment=ft.alignment.center,
            )
            self._chart_container.update()
        await asyncio.sleep(0.12)
        try:
            self._refresh()
        finally:
            pass

    # ================================================================
    # 颜色：HSL 红→黄→绿
    # ================================================================
    @staticmethod
    def _color_by_rate(rate):
        if rate <= 0:
            return "#C83232"
        if rate >= 1:
            return "#32C832"
        hue = 0.0 + rate * 0.35
        r, g, b = hsv_to_rgb(hue, 0.9, 0.85)
        return f"#{int(r * 255):02X}{int(g * 255):02X}{int(b * 255):02X}"

    # ================================================================
    # 数据获取
    # ================================================================
    def _get_bar_chart_data(self):
        # 用 _view 判断，避免 _view=='grade' 但 selected_grade!='全部' 时返回单元字典
        if self._view == 'grade':
            items = self._load_grades()
            return items, 'grade'
        vols = self._load_units(self.selected_grade)
        return vols, 'unit_volume'

    def _get_words_for_selection(self):
        """返回当前选中单元的五档单词 {cat: [(word, meaning, score)]}"""
        if self.selected_grade == '全部' or self.selected_unit is None:
            return {k: [] for k, _, _ in CATEGORIES}
        uname, vol = self.selected_unit
        return self._load_words(self.selected_grade, uname, vol)

    # ================================================================
    # 通用：单根水平条形
    # ================================================================
    def _bar_row(self, label, total, mastered, on_click=None,
                 label_w=56, max_bar_w=170, bar_h=36, selected=False,
                 show_arrow=True, counts=None, word_total=None):
        rate = mastered / total if total > 0 else 0
        color = self._color_by_rate(rate)
        fill_w = max(2, int(max_bar_w * rate))
        if counts:
            detail = (f"\n已精通 {counts.get('expert', 0)} · 已掌握 {counts.get('mastered', 0)}"
                      f" · 待巩固 {counts.get('learning', 0)} · 初始期 {counts.get('review', 0)}"
                      f" · 陌生词 {counts.get('unmastered', 0)}")
            if word_total is not None:
                detail += f"\n未学 {max(0, word_total - total)} / 总词 {word_total}"
        else:
            detail = ""

        bar = ft.Stack([
            ft.Container(width=max_bar_w, height=bar_h,
                         bgcolor=_C.TRACK, border_radius=8),
            ft.Container(width=fill_w, height=bar_h,
                         bgcolor=color, border_radius=8),
            ft.Container(width=max_bar_w, height=bar_h,
                         content=ft.Text(f"{mastered}/{total}", size=11,
                                         color="white" if rate > 0.35 else _C.TEXT,
                                         weight=ft.FontWeight.BOLD),
                         alignment=ft.alignment.center),
        ])

        trailing = ft.Row([
            ft.Text(f"{rate * 100:.1f}%", size=12, color=color,
                    weight=ft.FontWeight.BOLD),
            ft.Icon(ft.Icons.CHEVRON_RIGHT, size=18, color=_C.TEXT_SEC)
            if show_arrow else ft.Container(),
        ], spacing=2)

        return ft.Container(
            content=ft.Row([
                ft.Container(width=label_w,
                             content=ft.Text(label, size=12, color=_C.TEXT,
                                             weight=ft.FontWeight.W_600,
                                             overflow=ft.TextOverflow.ELLIPSIS)),
                bar,
                ft.Container(width=44, content=trailing,
                             alignment=ft.alignment.center_right),
            ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            padding=ft.padding.symmetric(vertical=5, horizontal=4),
            border_radius=8,
            bgcolor=_C.CARD if selected else ft.Colors.TRANSPARENT,
            border=ft.border.all(2, _C.ACCENT) if selected else None,
            on_click=on_click,
            shadow=ft.BoxShadow(blur_radius=6, color="#15000000") if selected else None,
            tooltip=f"{label}\n掌握: {mastered}/{total}  ({rate * 100:.1f}%){detail}",
        )

    # ================================================================
    # 统计小卡片
    # ================================================================
    @staticmethod
    def _stat_card(label, value, color):
        return ft.Container(
            content=ft.Column([
                ft.Text(value, size=16, weight=ft.FontWeight.BOLD, color=color),
                ft.Text(label, size=10, color=_C.TEXT_SEC),
            ], alignment=ft.MainAxisAlignment.CENTER,
               horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=2),
            width=96, padding=ft.padding.symmetric(vertical=10),
            bgcolor=_C.CARD, border_radius=14,
            shadow=ft.BoxShadow(blur_radius=10, color="#12000000"),
        )

    # ================================================================
    # 空状态
    # ================================================================
    def _empty(self, text):
        return ft.Container(
            content=ft.Column([
                ft.Icon(ft.Icons.INBOX, size=48, color="#C4CFDD"),
                ft.Text(text, size=14, color=_C.TEXT_SEC),
            ], alignment=ft.MainAxisAlignment.CENTER,
               horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=8),
            expand=True, alignment=ft.alignment.center,
        )

    # ================================================================
    # 视图一：年级总览
    # ================================================================
    def _build_grade_view(self):
        items, _ = self._get_bar_chart_data()
        if not items:
            return self._empty("暂无年级数据")

        rows = []
        for item in items:
            name = item['name']
            total = item['total']
            mastered = item['mastered']

            def _click(e, n=name):
                self.selected_grade = n
                self.selected_unit = None
                self._view = 'unit'
                self._refresh()

            rows.append(self._bar_row(name, item['learned'], mastered, on_click=_click,
                                      counts=item['counts'], word_total=total))

        total_all = sum(i['total'] for i in items)
        learned_all = sum(i['learned'] for i in items)
        mastered_all = sum(i['mastered'] for i in items)
        rate_all = mastered_all / learned_all if learned_all else 0
        summary = ft.Row([
            self._stat_card("年级数", str(len(items)), _C.PRIMARY),
            self._stat_card("总单词", f"{total_all}", _C.ACCENT),
            self._stat_card("掌握率", f"{rate_all * 100:.1f}%",
                            self._color_by_rate(rate_all)),
        ], alignment=ft.MainAxisAlignment.CENTER, spacing=10)

        hint = ft.Text("点击年级查看单元详情 →", size=11,
                       color=_C.TEXT_SEC, text_align=ft.TextAlign.CENTER)

        return ft.ListView(
            controls=[summary, ft.Container(height=6), hint,
                      ft.Container(height=6)] + rows,
            padding=ft.padding.all(14), spacing=2, expand=True,
        )

    # ================================================================
    # 视图二：单元列表（上册/下册分组）
    # ================================================================
    def _build_unit_view(self):
        vols, _ = self._get_bar_chart_data()
        if not vols or (not vols.get('上册') and not vols.get('下册')):
            return self._empty("该年级暂无单元数据")

        rows = []
        for vol_name in ['上册', '下册']:
            units = vols.get(vol_name, [])
            if not units:
                continue
            rows.append(ft.Container(
                content=ft.Row([
                    ft.Container(width=4, height=18, bgcolor=_C.ACCENT, border_radius=2),
                    ft.Text(f"{vol_name}", size=13, color=_C.TEXT,
                            weight=ft.FontWeight.BOLD),
                    ft.Text(f"({len(units)} 单元)", size=11, color=_C.TEXT_SEC),
                ], spacing=6),
                padding=ft.padding.only(top=10, bottom=4),
            ))
            for u in units:
                uname = u['unit']
                total = u['learned']
                mastered = u['mastered']
                key = (uname, vol_name)
                counts = u['counts']

                def _click(e, k=key, c=counts):
                    self.selected_unit = k
                    self._selected_cat = next(
                        (x for x in ('expert', 'mastered', 'learning', 'review', 'unmastered') if c.get(x)),
                        'mastered')
                    self._view = 'word'
                    self.page.run_task(self.reload)

                rows.append(self._bar_row(uname, total, mastered, on_click=_click,
                                          counts=counts, word_total=u['total']))

        hint = ft.Text("点击单元查看五档单词详情 →", size=11,
                       color=_C.TEXT_SEC, text_align=ft.TextAlign.CENTER,
                       italic=True)
        rows.insert(0, ft.Container(height=4))
        rows.append(ft.Container(height=8))
        rows.append(hint)

        return ft.ListView(controls=rows, padding=ft.padding.all(14),
                           spacing=0, expand=True)

    # ================================================================
    # 视图三：五档单词列表
    # ================================================================
    def _build_word_view(self):
        if self.selected_unit is None:
            return self._empty("未选中单元")

        uname, vol = self.selected_unit
        all_words = self._get_words_for_selection()

        # ---- 五档 Tab（带数量徽章）；未学单独一个灰色 Tab ----
        tab_defs = list(CATEGORIES)
        if all_words.get('unlearned'):
            tab_defs.append(('unlearned', '未学', _C.CAT_UNLEARNED))
        tab_buttons = []
        for cat_key, cat_label, cat_color in tab_defs:
            count = len(all_words.get(cat_key, []))
            active = (self._selected_cat == cat_key)
            btn = ft.Container(
                content=ft.Column([
                    ft.Text(cat_label, size=11,
                            color=cat_color if active else _C.TEXT_SEC,
                            weight=ft.FontWeight.BOLD if active else ft.FontWeight.NORMAL,
                            max_lines=1, no_wrap=True),
                    ft.Container(
                        content=ft.Text(str(count), size=10, color="white",
                                        weight=ft.FontWeight.BOLD),
                        width=22, height=18, border_radius=9,
                        bgcolor=cat_color,
                        alignment=ft.alignment.center,
                    ) if count > 0 else ft.Container(width=22, height=18),
                ], alignment=ft.MainAxisAlignment.CENTER,
                   horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=2),
                padding=ft.padding.symmetric(horizontal=4, vertical=6),
                border_radius=10,
                bgcolor=_C.CARD if active else ft.Colors.TRANSPARENT,
                border=ft.border.all(1.5, cat_color) if active else ft.border.all(1, _C.TRACK),
                on_click=lambda e, k=cat_key: self._switch_category(k),
                expand=True,
            )
            tab_buttons.append(btn)

        tab_row = ft.Container(
            content=ft.Row(controls=tab_buttons, spacing=4),
            padding=ft.padding.symmetric(horizontal=6, vertical=8),
            bgcolor=_C.BG,
        )

        # ---- 当前分类单词列表 ----
        cat_key = self._selected_cat
        if cat_key == 'unlearned':
            cat_label = "未学"
            cat_color = _C.CAT_UNLEARNED
        else:
            cat_label = next((l for k, l, _ in CATEGORIES if k == cat_key), "")
            cat_color = next((c for k, _, c in CATEGORIES if k == cat_key), _C.PRIMARY)
        words = all_words.get(cat_key, [])

        rule_hint = None
        if cat_key == 'unmastered':
            rule_hint = ft.Container(
                content=ft.Text(
                    "陌生词 = 总作答不足 20 次，或独立（未用透视卡）答对不足 5 次",
                    size=10, color=_C.TEXT_SEC, text_align=ft.TextAlign.CENTER),
                padding=ft.padding.symmetric(horizontal=10, vertical=5),
            )

        if not words:
            body = self._empty(f"暂无{cat_label}单词")
        else:
            word_rows = []
            for idx, item in enumerate(words):
                word, meaning, score = item[0], item[1], item[2]
                ev = item[3] if len(item) > 3 else None
                w_id = item[4] if len(item) > 4 else None
                if cat_key == 'unmastered':
                    # 陌生词：只给答题证据（总作答 / 独立答对），不给百分比，避免“高分却是生词”
                    n_ans, n_clean = ev if ev else (0, 0)
                    right = ft.Column([
                        ft.Text(f"作答 {n_ans} 次", size=11, color=_C.TEXT_SEC,
                                text_align=ft.TextAlign.RIGHT, width=96),
                        ft.Row([
                            ft.Text("独立答对", size=10, color=_C.TEXT_SEC),
                            ft.Text(f"{n_clean} 次", size=11, color=cat_color,
                                    weight=ft.FontWeight.BOLD),
                        ], tight=True, spacing=3,
                            alignment=ft.MainAxisAlignment.END, width=96),
                    ], tight=True, spacing=2,
                        horizontal_alignment=ft.CrossAxisAlignment.END)
                else:
                    if cat_key == 'unlearned':
                        # 未学词不属于五档，没有分数，不能显示 0.0% 让人误读成“学得很差”
                        right = ft.Text("未学", size=10, color=_C.TEXT_SEC, width=90,
                                        text_align=ft.TextAlign.RIGHT)
                    else:
                        pct = display_percent(score, cat_key) or 0.0
                        right = ft.Column([
                            ft.Container(
                                content=ft.ProgressBar(value=pct / 100.0, color=cat_color,
                                                       bgcolor=_C.TRACK),
                                width=90, border_radius=3),
                            ft.Text(f"{pct:.1f}%", size=10,
                                    color=cat_color,
                                    text_align=ft.TextAlign.RIGHT,
                                    width=90),
                        ], tight=True, spacing=2,
                            horizontal_alignment=ft.CrossAxisAlignment.END)
                word_rows.append(ft.Container(
                    content=ft.Row([
                        ft.Container(width=24,
                                     content=ft.Text(f"{idx+1}", size=11,
                                                     color=_C.TEXT_SEC,
                                                     text_align=ft.TextAlign.CENTER)),
                        ft.Column([
                            ft.Text(word, size=14, color=_C.TEXT,
                                    weight=ft.FontWeight.W_600),
                            ft.Text(meaning, size=11, color=_C.TEXT_SEC),
                        ], tight=True, spacing=1, expand=True),
                        right,
                        ft.Icon(ft.Icons.CHEVRON_RIGHT, size=16, color=_C.TEXT_SEC),
                    ], vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=8),
                    padding=ft.padding.symmetric(vertical=8, horizontal=10),
                    border_radius=8,
                    bgcolor=_C.CARD,
                    margin=ft.margin.only(bottom=4),
                    shadow=ft.BoxShadow(blur_radius=4, color="#0A000000"),
                    on_click=lambda e, w=word, m=meaning, s=score, c=cat_key, wid=w_id:
                        self._open_word_detail(w, m, s, c, wid),
                ))
            body = ft.ListView(
                controls=([rule_hint] if rule_hint is not None else []) + word_rows,
                padding=ft.padding.all(10), spacing=0, expand=True)

        # 单元信息头
        header = ft.Container(
            content=ft.Row([
                ft.Container(width=4, height=36, border_radius=2,
                             gradient=ft.LinearGradient(
                                 begin=ft.alignment.top_center,
                                 end=ft.alignment.bottom_center,
                                 colors=[_C.PRIMARY, _C.ACCENT])),
                ft.Column([
                    ft.Text(f"{self.selected_grade} · {vol} · {uname}", size=14,
                            color=_C.PRIMARY, weight=ft.FontWeight.BOLD),
                    ft.Text(f"共 {sum(len(v) for v in all_words.values())} 个单词",
                            size=12, color=_C.ACCENT, weight=ft.FontWeight.W_600),
                ], spacing=2, expand=True),
            ], spacing=10),
            padding=ft.padding.symmetric(horizontal=14, vertical=8),
            bgcolor=_C.CARD,
        )

        return ft.Column([
            header, tab_row, body,
        ], spacing=0, expand=True)

    # ================================================================
    # 单词详情弹窗（点击单词行）
    # ================================================================
    @staticmethod
    def _cat_meta(cat_key):
        for k, label, color in CATEGORIES:
            if k == cat_key:
                return label, color
        return '未学', _C.CAT_UNLEARNED

    def _open_word_detail(self, word, meaning, score, cat_key, word_id):
        uid = self._query_uid()
        if uid is None:
            self._snack("请先选择用户")
            return
        if word_id is None:
            self._snack("该词暂无详情数据")
            return
        d = load_word_detail(self.db, uid, word_id) or {}
        cat_label, cat_color = self._cat_meta(cat_key)

        # 顶部：单词 + 释义 + 档位徽章
        head = ft.Row([
            ft.Column([
                ft.Text(word, size=20, weight=ft.FontWeight.BOLD, color=_C.TEXT),
                ft.Text(meaning, size=12, color=_C.TEXT_SEC),
            ], spacing=2, tight=True, expand=True),
            ft.Container(
                content=ft.Text(cat_label, size=11, color=ft.Colors.WHITE,
                                weight=ft.FontWeight.BOLD),
                bgcolor=cat_color, border_radius=8,
                padding=ft.padding.symmetric(horizontal=8, vertical=4),
            ),
        ], vertical_alignment=ft.CrossAxisAlignment.START, spacing=8)

        # 掌握度 / 陌生词证据
        if cat_key == 'unmastered':
            sub_txt = (f"陌生词：作答 {d.get('n', 0)} 次 · 独立答对 {d.get('clean_right', 0)} 次")
        elif cat_key == 'unlearned':
            sub_txt = "尚未学习，暂无档位与分数"
        else:
            pct = display_percent(score, cat_key)
            sub_txt = (f"掌握度 {pct:.1f}%（档内换算）" if pct is not None else "")
        sub = ft.Text(sub_txt, size=11, color=cat_color, weight=ft.FontWeight.W_600)

        def _card(label, value, color):
            return ft.Container(
                content=ft.Column([
                    ft.Text(label, size=10, color=_C.TEXT_SEC),
                    ft.Text(str(value), size=17, weight=ft.FontWeight.BOLD, color=color),
                ], spacing=0, tight=True),
                padding=ft.padding.symmetric(horizontal=10, vertical=8),
                border_radius=10, bgcolor=_C.BG, expand=True)

        rate = d.get('clean_rate')
        rate_txt = f"{rate * 100:.1f}%" if rate is not None else "—"
        real = d.get('real_rate')
        real_txt = f"{real * 100:.1f}%" if real is not None else "—"
        c_rate = d.get('clue_rate')
        c_rate_txt = f"{c_rate * 100:.1f}%" if c_rate is not None else "—"

        # 实际正确率：无卡答对 ÷ 总答题次数（用卡作答算分母、不算分子）
        real_bar = ft.Container(
            content=ft.Row([
                ft.Column([
                    ft.Text("实际正确率", size=11, color=_C.TEXT_SEC),
                    ft.Text(f"无卡答对 {d.get('clean_right', 0)} ÷ 总答题 {d.get('n', 0)}",
                            size=9, color=_C.TEXT_SEC),
                ], spacing=0, tight=True, expand=True),
                ft.Text(real_txt, size=22, weight=ft.FontWeight.BOLD, color=cat_color),
            ], vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=8),
            padding=ft.padding.symmetric(horizontal=10, vertical=8),
            border_radius=10, bgcolor=_C.BG,
            border=ft.border.all(1, cat_color))

        grid = ft.Column([
            ft.Row([
                _card("总答题次数", d.get('n', 0), _C.PRIMARY),
                _card("使用透视卡", d.get('clue_n', 0), _C.ACCENT),
            ], spacing=8),
            ft.Row([
                _card("无卡答对", d.get('clean_right', 0), _C.CAT_MASTERED),
                _card("无卡答错", d.get('clean_wrong', 0), cat_color),
            ], spacing=8),
            ft.Row([
                _card("用卡答对", d.get('clue_right', 0), _C.CAT_MASTERED),
                _card("用卡答错", d.get('clue_wrong', 0), cat_color),
            ], spacing=8),
        ], spacing=8)

        def _kv(k, v):
            return ft.Row([
                ft.Text(k, size=11, color=_C.TEXT_SEC),
                ft.Container(expand=True),
                ft.Text(str(v), size=12, color=_C.TEXT, weight=ft.FontWeight.W_600),
            ], tight=True)

        avg = d.get('avg_dur')
        share = d.get('clue_share')
        details = [
            _kv("无卡正确率（仅无卡作答）", rate_txt),
            _kv("用卡正确率", c_rate_txt),
            _kv("透视卡使用率", f"{share * 100:.1f}%" if share is not None else "—"),
            _kv("作答天数", f"{d.get('days', 0)} 天"),
            _kv("平均用时", f"{avg:.1f} 秒" if avg is not None else "—"),
            _kv("首次作答", d.get('first_at') or "—"),
            _kv("最近作答", d.get('last_at') or "—"),
        ]
        if d.get('next_check_at'):
            details.append(_kv("下次复习", str(d['next_check_at'])[:16]))
        if d.get('pick_count'):
            details.append(_kv("被抽中次数", d['pick_count']))

        blocks = [head, sub]
        if d.get('n'):
            blocks.append(real_bar)
            blocks.append(grid)
            if d.get('clue_n'):
                blocks.append(ft.Text(
                    "实际正确率 = 无卡答对 ÷ 总答题次数，用卡作答算分母、不算分子，所以不会高于无卡正确率；"
                    "无卡正确率只看“没用卡”的那几次。用卡作答在掌握分里基本不计分，"
                    "所以“无卡答错=0”常出现在“不会就点卡”的词上",
                    size=9, color=_C.TEXT_SEC))
            blocks.append(ft.Container(height=1, bgcolor=_C.TRACK))
            blocks.extend(details)
            modes = d.get('modes') or []
            if modes:
                blocks.append(ft.Container(height=1, bgcolor=_C.TRACK))
                blocks.append(ft.Text("按答题模式", size=10, color=_C.TEXT_SEC))
                for mname, mcnt in modes:
                    blocks.append(_kv(mname, f"{mcnt} 次"))
        else:
            blocks.append(ft.Container(
                content=ft.Column([
                    ft.Icon(ft.Icons.HOURGLASS_EMPTY, size=36, color=_C.TEXT_SEC),
                    ft.Text("这个词还没有作答记录", size=12, color=_C.TEXT_SEC),
                ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=8),
                padding=ft.padding.symmetric(vertical=24),
                alignment=ft.alignment.center))

        try:
            pw = float(getattr(self.page, 'width', None) or 400)
            ph = float(getattr(self.page, 'height', None) or 720)
        except (TypeError, ValueError):
            pw, ph = 400.0, 720.0
        dlg_w = max(300.0, min(420.0, pw - 32.0))
        dlg_h = max(280.0, min(540.0, ph - 240.0))

        dlg = ft.AlertDialog(
            content=ft.Container(
                # 用 ListView 承载可滚内容：固定高度 + 自身滚动，
                # 避免 Column(scroll=AUTO) 嵌在 Dialog 里滚鼠标滚轮时卡死
                content=ft.ListView(
                    controls=blocks, expand=True, spacing=8,
                    padding=ft.padding.all(2),
                ),
                width=dlg_w, height=dlg_h,
            ),
            actions=[ft.TextButton("关闭", on_click=lambda e: self.page.close(dlg))],
            actions_padding=ft.padding.symmetric(horizontal=12, vertical=6),
        )
        self.page.open(dlg)

    def _switch_category(self, cat_key):
        self._selected_cat = cat_key
        self._refresh()

    def _all_user_hint(self):
        """“全部用户”不再自动回退登录用户，提示先选用户"""
        return ft.Container(
            content=ft.Column([
                ft.Icon(ft.Icons.PERSON_SEARCH, size=52, color=_C.TEXT_SEC),
                ft.Text("请先选择具体用户", size=16, color=_C.TEXT,
                        weight=ft.FontWeight.BOLD),
                ft.Text("“全部用户”不汇总个人掌握数据，也不会自动切换到登录用户",
                        size=11, color=_C.TEXT_SEC, text_align=ft.TextAlign.CENTER),
            ], alignment=ft.MainAxisAlignment.CENTER,
               horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=10),
            expand=True, alignment=ft.alignment.center,
            padding=ft.padding.all(24),
        )

    # ================================================================
    # 图表内容分发
    # ================================================================
    def _build_chart(self):
        if self.selected_user_id is None:
            return self._all_user_hint()
        if self._view == 'word':
            return self._build_word_view()
        if self._view == 'unit':
            return self._build_unit_view()
        return self._build_grade_view()

    def _refresh(self):
        if self._chart_container is not None:
            self._chart_container.content = self._build_chart()
            self._chart_container.update()
        if self._title_ref:
            self._title_ref.value = self._title_text()
            self._title_ref.update()
        if self._back_btn:
            self._back_btn.visible = (self._view != 'grade')
            self._back_btn.update()
        if getattr(self, '_legend_ref', None):
            self._legend_ref.visible = (self._view != 'word')
            self._legend_ref.update()

    def _title_text(self):
        if self._view == 'word':
            uname, vol = self.selected_unit if self.selected_unit else ("", "")
            return f"{uname} · 单词详情"
        if self._view == 'unit':
            return f"{self.selected_grade} · 单元掌握率"
        return "各年级单词掌握率"

    # ================================================================
    # 返回上一级
    # ================================================================
    def _back(self, e):
        if self._view == 'word':
            self._view = 'unit'
            self.selected_unit = None
        elif self._view == 'unit':
            self._view = 'grade'
            self.selected_grade = '全部'
            self.selected_unit = None
        self._refresh()

    # ================================================================
    # 页面入口
    # ================================================================
    def build(self):
        self._back_btn = ft.IconButton(
            icon=ft.Icons.ARROW_BACK, icon_color=_C.PRIMARY,
            visible=False, on_click=self._back, tooltip="返回",
        )
        self._title_ref = ft.Text(self._title_text(), size=16,
                                  color=_C.TEXT, weight=ft.FontWeight.BOLD,
                                  expand=True)

        # 用户下拉已移至英语页顶层共享
        header = ft.Row([
            self._back_btn,
            self._title_ref,
        ], vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=4)

        # 渐变色图例（仅年级/单元视图显示）
        def _legend():
            self._legend_ref = ft.Container(
                content=ft.Column([
                    ft.Container(expand=True, height=8, border_radius=4,
                                 gradient=ft.LinearGradient(
                                     begin=ft.alignment.center_left,
                                     end=ft.alignment.center_right,
                                     colors=["#C83232", "#F0C040", "#32C832"])),
                    ft.Row([
                        ft.Text("0%", size=9, color=_C.TEXT_SEC),
                        ft.Container(expand=True),
                        ft.Text("50%", size=9, color=_C.TEXT_SEC),
                        ft.Container(expand=True),
                        ft.Text("100%", size=9, color=_C.TEXT_SEC),
                    ], spacing=0),
                ], spacing=2),
                padding=ft.padding.symmetric(horizontal=14, vertical=6),
                visible=(self._view != 'word'),
            )
            return self._legend_ref

        self._chart_container = ft.Container(
            content=self._build_chart(),
            expand=True, bgcolor=_C.CARD, border_radius=18,
            shadow=ft.BoxShadow(blur_radius=14, color="#18000000"),
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            margin=ft.margin.symmetric(horizontal=12),
        )

        return ft.Container(
            content=ft.Column([
                header, _legend(), self._chart_container,
            ], spacing=8, expand=True),
            padding=ft.padding.only(top=12, bottom=12),
            bgcolor=_C.BG, expand=True,
        )