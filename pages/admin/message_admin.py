# pages/admin/message_admin.py
import flet as ft
from datetime import datetime, timedelta
import asyncio
from .base import AdminBaseTab

# 机器状态中文名（与远程控制模块口径保持一致）
_MACHINE_STATUS_TEXT = {
    'active': '使用中', 'idle': '空闲', 'locked': '锁屏',
    'login_screen': '登录页', 'offline': '离线', 'unknown': '未知',
}

# 发送记录每页条数
_MSG_PAGE = 30


class MessageAdminTab(AdminBaseTab):
    """消息公告发送模块：给指定用户、指定机器或全部用户发送系统消息"""

    def __init__(self, page):
        super().__init__(page)
        self._user_dd = None
        self._machine_dd = None
        self._machine_hint = None
        self._title_tf = None
        self._content_tf = None
        self._list_view = None
        # 可折叠表单（头部常显、主体默认收起）
        self._form_card = None
        self._form_body = None
        self._form_toggle_icon = None
        self._form_toggle_text = None
        self._users = []
        # [(machine_id, hostname, status, current_user_id, current_username)]
        self._machines = []
        # 发送记录分页：每页 30 条，“加载更多”累加
        self._msg_limit = _MSG_PAGE
        self._msg_more = False
        self._all_msgs = []
        self._stat_vals = {}
        self._more_bar = None

    def build(self):
        # 用户下拉
        self._user_dd = ft.Dropdown(
            label="接收用户",
            hint_text="选择接收消息的用户",
            border_radius=8,
            expand=True,
            options=[],
        )
        # 目标机器下拉（参照远程控制模块：不选=按用户投递）
        self._machine_dd = ft.Dropdown(
            label="目标机器（可选）",
            hint_text="不选 = 按用户投递",
            border_radius=8,
            expand=True,
            options=[],
            value="",
            on_change=self._on_machine_change,
        )
        self._machine_hint = ft.Text("", size=9, color=ft.Colors.GREY_600,
                                     visible=False, no_wrap=False)
        machine_row = ft.Row([
            ft.Container(content=self._machine_dd, expand=True),
            ft.IconButton(ft.Icons.REFRESH, icon_size=18, tooltip="刷新机器列表",
                          on_click=lambda e: self.page.run_task(self._reload_machines, True)),
        ], spacing=2, vertical_alignment=ft.CrossAxisAlignment.CENTER)

        # 消息类型
        self._type_dd = ft.Dropdown(
            label="消息类型",
            border_radius=8,
            expand=True,
            options=[
                ft.dropdown.Option(key="announcement", text="系统公告"),
                ft.dropdown.Option(key="system", text="系统通知"),
                ft.dropdown.Option(key="reward", text="奖励通知"),
                ft.dropdown.Option(key="gift", text="礼包发放"),
                ft.dropdown.Option(key="warning", text="警告提醒"),
                ft.dropdown.Option(key="activity", text="活动通知"),
                            ],
            value="announcement",
        )
        # 标题
        self._title_tf = ft.TextField(
            label="消息标题",
            hint_text="例如：系统维护通知",
            border_radius=8,
            expand=True,
        )
        # 内容
        self._content_tf = ft.TextField(
            label="消息内容",
            hint_text="输入详细消息内容...",
            multiline=True,
            min_lines=3,
            max_lines=6,
            border_radius=8,
            expand=True,
        )
        # 发送按钮
        send_btn = ft.ElevatedButton(
            "发送消息",
            icon=ft.Icons.SEND,
            on_click=self._on_send,
            style=ft.ButtonStyle(
                bgcolor=ft.Colors.BLUE_600,
                color=ft.Colors.WHITE,
                shape=ft.RoundedRectangleBorder(radius=8),
                padding=ft.padding.symmetric(horizontal=20, vertical=10),
            ),
        )
        # 可折叠的表单主体：默认收起，把高度留给下面的发送记录
        self._form_body = ft.Column([
            self._user_dd,
            machine_row,
            self._machine_hint,
            self._type_dd,
            self._title_tf,
            self._content_tf,
            ft.Row([send_btn], alignment=ft.MainAxisAlignment.END),
        ], spacing=8, tight=True, visible=False)
        self._form_toggle_icon = ft.Icon(ft.Icons.EXPAND_MORE, size=20,
                                         color=ft.Colors.BLUE_700)
        self._form_toggle_text = ft.Text("展开", size=11, color=ft.Colors.BLUE_700)
        self._form_head = ft.Container(
            content=ft.Row([
                ft.Icon(ft.Icons.CAMPAIGN, size=20, color=ft.Colors.BLUE_600),
                ft.Text("发送公告消息", size=15, weight=ft.FontWeight.W_700,
                        color=ft.Colors.BLUE_800, expand=True),
                self._form_toggle_text,
                self._form_toggle_icon,
            ], spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            on_click=self._toggle_form,
            ink=True,
            border_radius=6,
            padding=ft.padding.symmetric(horizontal=2, vertical=2),
        )
        # 发送表单卡片
        form_card = ft.Container(
            content=ft.Column([
                self._form_head,
                self._form_body,
            ], spacing=8, tight=True),
            bgcolor=ft.Colors.BLUE_50,
            border_radius=10,
            padding=ft.padding.all(12),
        )
        self._form_card = form_card
        # 历史列表
        self._list_view = ft.ListView(spacing=2, expand=True)
        self._more_bar = ft.Container(content=ft.Row([]), padding=ft.padding.symmetric(vertical=2))
        return ft.Column([
            form_card,
            ft.Container(height=6),
            ft.Text("最近发送记录", size=12, weight=ft.FontWeight.W_600,
                    color=ft.Colors.GREY_600),
            self._build_stats(),
            self._list_view,
            self._more_bar,
        ], spacing=4, expand=True)

    def _build_stats(self):
        """顶部统计：消息总条数 / 今日 / 涉及用户 / 机器定向"""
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
                tile('total', '消息总数', '#1565C0'),
                tile('today', '今日发送', '#2E7D32'),
                tile('users', '涉及用户', '#EF6C00'),
                tile('machines', '机器定向', '#6A1B9A'),
            ], spacing=4),
            padding=4, bgcolor=ft.Colors.WHITE, border_radius=10)

    async def load_data(self):
        await self._reload()

    def _toggle_form(self, e=None):
        """点标题栏展开/收起发送表单（状态只影响本页，不进库）"""
        if self._form_body is None:
            return
        vis = not bool(self._form_body.visible)
        self._form_body.visible = vis
        if self._form_toggle_icon is not None:
            self._form_toggle_icon.name = (ft.Icons.EXPAND_LESS if vis
                                           else ft.Icons.EXPAND_MORE)
        if self._form_toggle_text is not None:
            self._form_toggle_text.value = "收起" if vis else "展开"
        try:
            self._form_card.update()
        except Exception:
            try:
                self.page.update()
            except Exception:
                pass

    @staticmethod
    def _fmt_time(raw):
        if not raw:
            return ''
        return str(raw)[:19].replace('T', ' ')

    # ---------------- 机器列表（参照 remote_control 的口径） ----------------
    async def _reload_machines(self, update=False):
        """从 machine_status 拉机器列表；失败按空列表处理，不发消息也不报错"""
        def _query():
            try:
                return self.db.fetch_all(
                    "SELECT machine_id, hostname, status, current_user_id, current_username "
                    "FROM machine_status ORDER BY last_heartbeat DESC"), None
            except Exception as e:
                return None, str(e)
        rows, err = await asyncio.to_thread(_query)
        if err:
            self._machines = []
        else:
            self._machines = [
                (r.get('machine_id', '') or '', r.get('hostname', '') or '?',
                 r.get('status', '') or 'unknown',
                 r.get('current_user_id', 0) or 0,
                 r.get('current_username', '') or '')
                for r in (rows or []) if (r.get('machine_id') or '')
            ]
        self._refresh_machine_options()
        if update:
            try:
                self.page.update()
            except Exception:
                pass

    def _refresh_machine_options(self):
        if self._machine_dd is None:
            return
        opts = [ft.dropdown.Option(key="", text="不指定（按用户投递）")]
        for mid, hname, status, cuid, cuname in self._machines:
            st = _MACHINE_STATUS_TEXT.get(status, status or '未知')
            who = f"{cuname}(uid={cuid})" if cuid else "未登录"
            opts.append(ft.dropdown.Option(key=mid, text=f"{hname} · {st} · {who}"))
        self._machine_dd.options = opts
        # 选中的机器已不在列表里（换机/下线被清理）→ 清空，避免投给不存在的机器
        cur = self._machine_dd.value or ""
        if cur and all(m[0] != cur for m in self._machines):
            self._machine_dd.value = ""
        self._apply_machine_state()

    def _machine_hostname(self, machine_id):
        for mid, hname, status, cuid, cuname in self._machines:
            if mid == machine_id:
                return hname
        return (machine_id or '')[:12]

    def _apply_machine_state(self):
        """选了机器就停用「接收用户」：机器消息按机器投递，跟用户选择无关"""
        mid = (self._machine_dd.value or "") if self._machine_dd else ""
        if mid:
            self._user_dd.disabled = True
            self._machine_hint.value = (
                f"投递目标：{self._machine_hostname(mid)}（该机所有人可见，未登录也能收到；"
                f"接收用户已停用）")
            self._machine_hint.visible = True
        else:
            self._user_dd.disabled = False
            self._machine_hint.visible = False

    def _on_machine_change(self, e=None):
        self._apply_machine_state()
        try:
            self.page.update()
        except Exception:
            pass

    # ---------------- 数据加载 ----------------
    async def _reload(self):
        await asyncio.sleep(0.05)
        # 加载用户列表
        def _query_users():
            return self.db.fetch_all(
                "SELECT user_id, username FROM users ORDER BY user_id")
        users = await asyncio.to_thread(_query_users)
        self._users = users or []
        self._user_dd.options = [
            ft.dropdown.Option(key="0", text="【全部用户】")
        ] + [
            ft.dropdown.Option(key=str(u['user_id']),
                               text=f"{u['user_id']}:{u.get('username','')}")
            for u in self._users
        ]
        # 加载机器列表
        await self._reload_machines(update=False)
        # 加载最近发送记录（分页 + 统计）
        await self._load_msgs(reset=True)

    async def _load_msgs(self, reset=True):
        """发送记录分页加载：reset=True 回到第一页，False 在原有基础上多加载一页"""
        await asyncio.sleep(0.05)
        if reset:
            self._msg_limit = _MSG_PAGE
        else:
            # 点“加载更多”就多要一页，否则永远只拿到第一页
            self._msg_limit += _MSG_PAGE
        limit = self._msg_limit

        def _query():
            try:
                rows = self.db.fetch_all(
                    """SELECT m.*, u.username, ms.hostname AS machine_hostname
                       FROM (SELECT * FROM user_messages
                             ORDER BY created_at DESC LIMIT ?) m
                       LEFT JOIN users u ON m.user_id=u.user_id
                       LEFT JOIN machine_status ms ON m.machine_id=ms.machine_id
                       ORDER BY m.created_at DESC""", [limit + 1])
            except Exception:
                # machine_status 缺失/异常时退回不带机器名的查询，保证列表照样能看
                try:
                    rows = self.db.fetch_all(
                        """SELECT m.*, u.username, '' AS machine_hostname
                           FROM (SELECT * FROM user_messages
                                 ORDER BY created_at DESC LIMIT ?) m
                           LEFT JOIN users u ON m.user_id=u.user_id
                           ORDER BY m.created_at DESC""", [limit + 1])
                except Exception as e2:
                    return None, None, str(e2)
            stats = None
            if reset:
                # 统计只在进页面/发送完刷新时算一次，翻页不重复请求
                try:
                    today = datetime.now().strftime('%Y-%m-%d 00:00:00')
                    stats = self.db.fetch_one(
                        "SELECT COUNT(*) AS total, "
                        "COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END), 0) AS today, "
                        "COUNT(DISTINCT CASE WHEN user_id > 0 THEN user_id END) AS users, "
                        "COALESCE(SUM(CASE WHEN machine_id IS NOT NULL AND machine_id != '' "
                        "THEN 1 ELSE 0 END), 0) AS machines "
                        "FROM user_messages", [today])
                except Exception:
                    stats = None
            return rows, stats, None

        rows, stats, err = await asyncio.to_thread(_query)
        if err:
            self.snack(f"加载记录失败: {err}")
            return
        if stats:
            for key in ('total', 'today', 'users', 'machines'):
                lbl = (self._stat_vals or {}).get(key)
                if lbl is not None:
                    try:
                        lbl.value = str(int(stats.get(key) or 0))
                    except (TypeError, ValueError):
                        lbl.value = '0'
        rows = rows or []
        self._msg_more = len(rows) > limit
        # 每次都是从最新一条往下取，直接覆盖；避免“加载更多”时把头部重复追加
        self._all_msgs = list(rows[:limit])
        self._render_list(self._all_msgs)
        self._update_more_bar()
        try:
            self._user_dd.update()
            self._machine_dd.update()
            self._list_view.update()
            self._more_bar.update()
        except Exception:
            pass

    def _update_more_bar(self):
        """底部：还有更多就给按钮，否则给“共加载 N 条”尾注"""
        if not self._more_bar:
            return
        if self._msg_more:
            btn = ft.ElevatedButton(
                "加载更多", icon=ft.Icons.EXPAND_MORE,
                on_click=lambda e: self.page.run_task(self._load_msgs, False),
                style=ft.ButtonStyle(bgcolor=ft.Colors.BLUE_50, color=ft.Colors.BLUE_700,
                                     shape=ft.RoundedRectangleBorder(radius=8),
                                     padding=ft.padding.symmetric(horizontal=14, vertical=6)))
            self._more_bar.content = ft.Row([btn], alignment=ft.MainAxisAlignment.CENTER)
        elif self._all_msgs:
            total = ''
            lbl = (self._stat_vals or {}).get('total')
            if lbl is not None and lbl.value not in ('', '0'):
                total = f" / 共 {lbl.value} 条"
            self._more_bar.content = ft.Row([
                ft.Text(f"已显示 {len(self._all_msgs)} 条{total}", size=10,
                        color=ft.Colors.GREY_500)
            ], alignment=ft.MainAxisAlignment.CENTER)
        else:
            self._more_bar.content = ft.Row([])

    def _render_list(self, msgs):
        type_colors = {
            'announcement': ft.Colors.BLUE_600,
            'system': ft.Colors.GREY_600,
            'reward': ft.Colors.ORANGE_600,
            'warning': ft.Colors.RED_600,
            'activity': ft.Colors.GREEN_600,
            'gift': ft.Colors.PURPLE_600,
            'achievement': ft.Colors.AMBER_600,
            'backpack': ft.Colors.TEAL_600,
            'timelimit': ft.Colors.INDIGO_600,
            'card': ft.Colors.PINK_600,
            'task': ft.Colors.CYAN_600,
            'system_notify': ft.Colors.BLUE_GREY_700,
        }
        type_names = {
            'announcement': '公告', 'system': '系统', 'reward': '奖励',
            'warning': '警告', 'activity': '活动', 'gift': '礼包',
            'achievement': '成就', 'backpack': '背包',
            'timelimit': '时限', 'card': '赋能卡', 'task': '任务',
            'system_notify': '系统通知',
        }
        tiles = []
        for m in msgs:
            uid = m.get('user_id', 0)
            mid = m.get('machine_id', '') or ''
            mhost = m.get('machine_hostname', '') or ''
            # 接收方文案：机器定向（user_id=-1）/ 用户在机器上 / 纯用户或全部
            if uid == -1 and mid:
                uname = f"🖥 {mhost or mid[:12]} · 该机所有人（含未登录）"
            elif mid:
                base = m.get('username', '') or (f"用户{uid}" if uid else "全部用户")
                uname = f"{base} @ 🖥 {mhost or mid[:12]}"
            else:
                uname = m.get('username', '') or (f"用户{uid}" if uid else "全部用户")
            title = m.get('title', '')
            content = m.get('content', '') or ''
            mtype = m.get('message_type', 'system')
            created = self._fmt_time(m.get('created_at', ''))
            tcolor = type_colors.get(mtype, ft.Colors.GREY_500)
            tname = type_names.get(mtype, mtype)
            # 内容预览（截断）
            preview = content.replace('\n', ' ')[:80]
            if len(content) > 80:
                preview += '...'
            tiles.append(ft.Container(
                content=ft.Column([
                    ft.Row([
                        ft.Container(
                            content=ft.Text(tname, size=10, color=ft.Colors.WHITE,
                                            weight=ft.FontWeight.W_700),
                            bgcolor=tcolor,
                            border_radius=4,
                            padding=ft.padding.symmetric(horizontal=6, vertical=1),
                        ),
                        ft.Text(title, size=13, weight=ft.FontWeight.W_700,
                                color=ft.Colors.GREY_800, expand=True),
                        ft.Text(created, size=10, color=ft.Colors.GREY_500),
                    ], spacing=4),
                    ft.Text(f"接收：{uname}", size=11, color=ft.Colors.GREY_700),
                    ft.Text(preview, size=11, color=ft.Colors.GREY_600),
                ], spacing=2, tight=True),
                bgcolor=ft.Colors.GREY_50,
                border_radius=8,
                padding=ft.padding.all(8),
                margin=ft.margin.only(bottom=4),
            ))
        if not tiles:
            tiles.append(ft.Container(
                content=ft.Text("暂无发送记录", size=12, color=ft.Colors.GREY_400),
                padding=ft.padding.all(20),
                alignment=ft.alignment.center,
            ))
        self._list_view.controls = tiles

    def _clear_inputs(self):
        self._title_tf.value = ''
        self._content_tf.value = ''
        try:
            self._title_tf.update()
            self._content_tf.update()
        except Exception:
            pass

    # ---------------- 发送 ----------------
    def _on_send(self, e=None):
        mid = (self._machine_dd.value or '').strip() if self._machine_dd else ''
        title = (self._title_tf.value or '').strip()
        content = (self._content_tf.value or '').strip()
        msg_type = self._type_dd.value or 'announcement'

        # 选了机器：只走机器定向，用户下拉不参与校验
        if mid:
            if not title:
                self.snack("请输入消息标题")
                return
            if not content:
                self.snack("请输入消息内容")
                return
            self.page.run_task(self._do_send_machine, mid, title, content, msg_type)
            return

        uid_str = self._user_dd.value
        if not uid_str:
            self.snack("请选择接收用户")
            return
        if not title:
            self.snack("请输入消息标题")
            return
        if not content:
            self.snack("请输入消息内容")
            return
        target_uid = int(uid_str)

        async def _do_send():
            self._show_refresh_loading("发送中...")
            try:
                admin_name = getattr(self.page, '_user_data', {}).get('username', '管理员')
                if target_uid == 0:
                    # 全部用户：逐个发送。放线程里跑，否则 N 次网络往返会把界面卡死；
                    # add_user_message 失败时返回 False，必须统计，不能一律报"已发送"。
                    def _broadcast():
                        users = self.db.fetch_all("SELECT user_id FROM users") or []
                        ok_n = fail_n = 0
                        for u in users:
                            if self.db.add_user_message(u['user_id'], title, content, msg_type):
                                ok_n += 1
                            else:
                                fail_n += 1
                        return ok_n, fail_n

                    count, fail_count = await asyncio.to_thread(_broadcast)
                    self._log_operation("send_announcement", "user_messages",
                                        target_id="all", target_name=f"全部{count}人",
                                        details=f"[{msg_type}]{title}")
                    if fail_count:
                        self.snack(f"已发送 {count} 人，{fail_count} 人失败（请检查网络后重发）")
                    else:
                        self.snack(f"已发送给全部 {count} 个用户")
                else:
                    ok = await asyncio.to_thread(
                        self.db.add_user_message, target_uid, title, content, msg_type)
                    if not ok:
                        self.snack("发送失败：消息写入数据库未成功，请检查网络后重试")
                        return
                    uname = ''
                    for u in self._users:
                        if u['user_id'] == target_uid:
                            uname = u.get('username', '')
                            break
                    self._log_operation("send_message", "user_messages",
                                        target_id=target_uid, target_name=uname,
                                        details=f"[{msg_type}]{title}")
                    self.snack(f"已发送给 {uname or target_uid}")
                # 清空输入
                self._clear_inputs()
                await self._reload()
            except Exception as ex:
                self.snack(f"发送失败: {ex}")
            finally:
                self._hide_refresh_loading()

        self.page.run_task(_do_send)

    async def _do_send_machine(self, machine_id, title, content, msg_type):
        """投递给指定机器：一条记录（user_id=-1 + machine_id），该机所有人可见"""
        hname = self._machine_hostname(machine_id)
        self._show_refresh_loading("发送中...")
        try:
            ok = await asyncio.to_thread(
                self.db.add_machine_message, machine_id, title, content, msg_type)
            if not ok:
                self.snack("发送失败：消息写入数据库未成功，请检查网络后重试")
                return
            self._log_operation("send_machine_message", "user_messages",
                                target_id=machine_id, target_name=hname,
                                details=f"[{msg_type}]{title} → 机器 {hname}")
            self.snack(f"已发送到机器「{hname}」（该机所有人可见）")
            self._clear_inputs()
            await self._reload()
        except Exception as ex:
            self.snack(f"发送失败: {ex}")
        finally:
            self._hide_refresh_loading()
