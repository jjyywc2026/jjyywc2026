# pages/notification_center.py
import flet as ft
from datetime import datetime, timedelta

# 消息类型 → (显示名, 图标, 颜色)
TYPE_MAP = {
    'announcement': ('系统公告', ft.Icons.CAMPAIGN, ft.Colors.BLUE_600),
    'system': ('系统通知', ft.Icons.NOTIFICATIONS, ft.Colors.GREY_600),
    'system_notify': ('系统通知', ft.Icons.NOTIFICATIONS, ft.Colors.GREY_600),
    'reward': ('奖励通知', ft.Icons.CARD_GIFTCARD, ft.Colors.ORANGE_600),
    'warning': ('警告提醒', ft.Icons.WARNING, ft.Colors.RED_600),
    'activity': ('活动通知', ft.Icons.EVENT, ft.Colors.GREEN_600),
    'gift': ('礼包发放', ft.Icons.REDEEM, ft.Colors.PURPLE_600),
    'backpack': ('背包变更', ft.Icons.BACKPACK, ft.Colors.TEAL_600),
    'timelimit': ('时间限制', ft.Icons.TIMER, ft.Colors.INDIGO_600),
    'card': ('赋能卡', ft.Icons.CONFIRMATION_NUMBER, ft.Colors.PINK_600),
    'task': ('任务变更', ft.Icons.TASK_ALT, ft.Colors.CYAN_600),
    'achievement': ('成就达成', ft.Icons.EMOJI_EVENTS, ft.Colors.AMBER_600),
}

# 每次向云端要多少条；滚动到底自动续拉，点“加载更多”也可
PAGE_SIZE = 100


class NotificationCenter:
    """消息通知中心（读取云端 user_messages 表，is_read 字段跟踪已读）

    列表实现要点（都是为了让手指能双向自由滑动、滚到哪儿停哪儿）：
    - 高度：外层 Container 固定像素 + ListView expand=True。不靠 expand 从
      AlertDialog 往上要高度（安卓上会失效，表现是划不动）。
    - 增量：续拉下一页只 append 新条目，绝不整体替换 controls；
      替换会让 Flutter 重建整个列表，滚动位置被打回顶部，看起来就是“滑不动”。
    - 已读：点某条只改那一条的红点和标题颜色，不重排列表，位置不动。
    """

    def __init__(self, page, user_data):
        self.page = page
        self.user_data = user_data
        self._list_view = None
        self._list_box = None
        self._more_btn = None
        self._count_text = None
        self._tail = None
        self._tiles = {}          # message_id -> (dot, title)
        self._messages = []       # 已加载到内存的消息（累计）
        self._has_more = True
        self._loading = False
        self._uid = self.user_data.get("id") or self.user_data.get("user_id")

    def _get_db(self):
        return getattr(self.page, '_db', None)

    def _fmt_time(self, raw):
        if not raw:
            return ''
        return str(raw)[:19].replace('T', ' ')

    def _query_page(self, offset, limit):
        """按时间倒序取一页消息"""
        out = []
        db = self._get_db()
        if db is None:
            return out
        try:
            rows = db.fetch_all(
                """SELECT id, user_id, title, content, message_type, created_at, is_read
                   FROM user_messages
                   WHERE user_id = ?
                   ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?""",
                [self._uid, int(limit), int(offset)]
            )
            for r in (rows or []):
                mtype = r.get('message_type', 'system') or 'system'
                tinfo = TYPE_MAP.get(mtype, TYPE_MAP['system'])
                out.append({
                    'id': r.get('id', 0),
                    'type': mtype,
                    'type_name': tinfo[0],
                    'icon': tinfo[1],
                    'color': tinfo[2],
                    'title': r.get('title', ''),
                    'content': r.get('content', '') or '',
                    'time': self._fmt_time(r.get('created_at', '')),
                    'is_read': bool(int(r.get('is_read', 0) or 0)),
                })
        except Exception as e:
            print(f"[notification] 获取消息失败: {e}")
        return out

    def _get_messages(self):
        """兼容旧调用：取第一页"""
        return self._query_page(0, PAGE_SIZE)

    def get_unread_count(self):
        """获取未读消息数（基于 is_read=0）"""
        db = self._get_db()
        if db is None:
            return 0
        try:
            row = db.fetch_one(
                "SELECT COUNT(*) as cnt FROM user_messages WHERE user_id = ? AND is_read = 0",
                [self._uid]
            )
            return int(row.get('cnt', 0)) if row else 0
        except Exception as e:
            print(f"[notification] 未读数失败: {e}")
            return 0

    # ============================================================
    # 构建
    # ============================================================
    def build(self, list_height=420):
        """list_height：列表可视高度（像素）。必须给固定值，expand 在弹窗里不可靠。"""
        self._tail = ft.Container(
            content=ft.Text("继续下滑加载更早的消息…", size=10, color=ft.Colors.GREY_400),
            alignment=ft.alignment.center,
            padding=ft.padding.symmetric(vertical=8),
            visible=False,
        )
        self._list_view = ft.ListView(
            spacing=6,
            padding=ft.padding.all(12),
            expand=True,              # 高度由外层固定 Container 提供
            on_scroll=self._on_scroll,
            on_scroll_interval=50,    # 降低回调频率，滚动更顺
        )
        self._list_box = ft.Container(height=list_height, content=self._list_view)
        self._count_text = ft.Text("", size=10, color=ft.Colors.GREY_500)
        self._more_btn = ft.TextButton(
            "加载更多历史消息",
            icon=ft.Icons.EXPAND_MORE,
            on_click=lambda e: self._load_more(),
            visible=False,
        )
        self._reload()
        return ft.Column([
            ft.Row([
                ft.Icon(ft.Icons.MAIL, size=22, color=ft.Colors.BLUE_700),
                ft.Text("消息通知", size=20, weight=ft.FontWeight.BOLD, color=ft.Colors.BLUE_900),
                ft.Container(expand=True),
                ft.TextButton("全部已读", icon=ft.Icons.DONE_ALL,
                              on_click=lambda e: self._mark_all_read()),
            ], spacing=6),
            self._count_text,
            ft.Container(height=1, bgcolor=ft.Colors.GREY_200),
            self._list_box,
            ft.Row([self._more_btn], alignment=ft.MainAxisAlignment.CENTER),
        ], spacing=4, tight=True)

    # ============================================================
    # 数据加载
    # ============================================================
    def _reload(self):
        """重新从第一页拉取（只有这里会整体重建列表）"""
        self._messages = self._query_page(0, PAGE_SIZE)
        self._has_more = len(self._messages) >= PAGE_SIZE
        self._tiles = {}
        tiles = []
        if self._messages:
            for m in self._messages:
                tiles.append(self._make_tile(m))
        else:
            tiles.append(self._empty_tile())
        tiles.append(self._tail)
        self._list_view.controls = tiles
        self._sync_more_ui()

    def _load_more(self):
        """再拉一页，只 append 新条目，保持当前滚动位置"""
        if self._loading or not self._has_more:
            return
        self._loading = True
        try:
            more = self._query_page(len(self._messages), PAGE_SIZE)
            if more:
                self._messages.extend(more)
                ctrls = self._list_view.controls
                # 插到“继续下滑”提示之前；提示不在末尾时直接接在最后
                insert_at = len(ctrls) - 1 if (ctrls and ctrls[-1] is self._tail) else len(ctrls)
                for m in more:
                    ctrls.insert(insert_at, self._make_tile(m))
                    insert_at += 1
            self._has_more = len(more) >= PAGE_SIZE
            self._sync_more_ui()
            try:
                self.page.update()
            except Exception:
                pass
        finally:
            self._loading = False

    def _sync_more_ui(self):
        if self._count_text is not None:
            self._count_text.value = (f"已显示最近 {len(self._messages)} 条"
                                      if self._has_more else f"共 {len(self._messages)} 条")
        if self._more_btn is not None:
            self._more_btn.visible = bool(self._has_more)
        if self._tail is not None:
            self._tail.visible = bool(self._has_more and self._messages)

    def _on_scroll(self, e):
        """滚到底附近自动续拉（只在向下接近底部时触发，向上滑不做任何处理）"""
        try:
            if not self._has_more or self._loading:
                return
            pixels = float(getattr(e, 'pixels', 0) or 0)
            extent = float(getattr(e, 'max_scroll_extent', 0) or 0)
            if extent > 0 and pixels >= extent - 60:
                self._load_more()
        except Exception:
            pass

    # ============================================================
    # 渲染
    # ============================================================
    def _empty_tile(self):
        return ft.Container(
            content=ft.Column([
                ft.Icon(ft.Icons.INBOX, size=48, color=ft.Colors.GREY_300),
                ft.Text("暂无消息", size=14, color=ft.Colors.GREY_400),
            ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=10),
            padding=60, alignment=ft.alignment.center,
        )

    def _make_tile(self, m):
        """单条消息卡片；同时登记红点与标题，便于已读时原地更新"""
        dot = ft.Container(
            width=8, height=8, border_radius=4,
            bgcolor=None if m['is_read'] else ft.Colors.RED_500,
            visible=not m['is_read'],
        )
        type_tag = ft.Container(
            content=ft.Text(m['type_name'], size=9, color=ft.Colors.WHITE,
                            weight=ft.FontWeight.W_700),
            bgcolor=m['color'],
            border_radius=4,
            padding=ft.padding.symmetric(horizontal=5, vertical=1),
        )
        content_lines = (m['content'] or '').split('\n')
        content_text = '\n'.join(content_lines[:4])
        if len(content_lines) > 4:
            content_text += '\n...'
        title = ft.Text(
            m['title'], size=13,
            weight=ft.FontWeight.W_700 if not m['is_read'] else ft.FontWeight.W_500,
            color=ft.Colors.GREY_800 if not m['is_read'] else ft.Colors.GREY_500,
            expand=True,
        )
        self._tiles[m['id']] = (dot, title)

        return ft.Container(
            content=ft.Row([
                ft.Container(
                    content=ft.Icon(m['icon'], size=20, color=ft.Colors.WHITE),
                    width=40, height=40, border_radius=20, bgcolor=m['color'],
                    alignment=ft.alignment.center,
                ),
                ft.Container(width=10),
                ft.Column([
                    ft.Row([type_tag, title, dot], spacing=6, tight=True),
                    ft.Text(content_text, size=11, color=ft.Colors.GREY_600,
                            selectable=True),
                    ft.Text(m['time'], size=9, color=ft.Colors.GREY_400),
                ], spacing=2, tight=True, expand=True),
            ], spacing=0, vertical_alignment=ft.CrossAxisAlignment.START),
            bgcolor=ft.Colors.WHITE, border_radius=12, padding=12,
            shadow=ft.BoxShadow(blur_radius=4, color="#08000000", offset=ft.Offset(0, 1)),
            on_click=lambda e, mid=m['id']: self._mark_read(mid),
        )

    # ============================================================
    # 已读
    # ============================================================
    def _mark_read(self, message_id):
        """点击消息 → 只改这一条的样式，不重排列表（滚动位置保持不变）"""
        changed = False
        for m in self._messages:
            if m['id'] == message_id and not m['is_read']:
                m['is_read'] = True
                refs = self._tiles.get(message_id)
                if refs:
                    dot, title = refs
                    dot.visible = False
                    title.color = ft.Colors.GREY_500
                    title.weight = ft.FontWeight.W_500
                changed = True
                break
        db = self._get_db()
        if db and changed:
            try:
                db.mark_message_read(self._uid, message_id)
            except Exception as e:
                print(f"[notification] 标记已读失败: {e}")
        if changed:
            try:
                self.page.update()
            except Exception:
                pass

    def _mark_all_read(self):
        """全部已读（同样只更新样式，不重建列表）"""
        db = self._get_db()
        if db:
            try:
                db.mark_all_messages_read(self._uid)
            except Exception as e:
                print(f"[notification] 全部已读失败: {e}")
        for m in self._messages:
            m['is_read'] = True
        for mid, (dot, title) in self._tiles.items():
            dot.visible = False
            title.color = ft.Colors.GREY_500
            title.weight = ft.FontWeight.W_500
        try:
            self.page.update()
        except Exception:
            pass
