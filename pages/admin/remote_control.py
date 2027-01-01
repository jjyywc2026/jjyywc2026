# pages/admin/remote_control.py
import flet as ft
import asyncio
import datetime
from .base import AdminBaseTab
from .warning_reset import (insert_command, wait_receipt, scope_label,
                            load_warn_context, event_floor)

# 命令定义：(command, 显示名, 图标, 颜色, 说明)
COMMANDS = [
    ('exit',     '永久退出', ft.Icons.LOGOUT,         '#E53935', '永久退出监控程序'),
    ('restart',  '重启监控', ft.Icons.REFRESH,        '#FB8C00', '立即重启监控（不退出服务）'),
    ('shutdown', '远程关机', ft.Icons.POWER_SETTINGS_NEW, '#B71C1C', '关闭客户端所在电脑'),
    ('lock',     '锁屏',     ft.Icons.LOCK,           '#1565C0', '锁定客户端电脑屏幕'),
    ('pause',    '暂停监控', ft.Icons.PAUSE_CIRCLE,   '#F9A825', '暂停监控不判定'),
    ('resume',   '恢复监控', ft.Icons.PLAY_CIRCLE,    '#43A047', '恢复监控判定'),
]

# 命令历史每页条数
_CMD_PAGE = 20


class RemoteControlTab(AdminBaseTab):
    """远程控制：向 control_commands 表发送命令，客户端轮询执行"""

    def __init__(self, page):
        super().__init__(page)
        self._content = None
        self._history_list = None
        self._warning_tf = None
        self._exit_timer_tf = None
        self._loading_ring = None
        self._target_dd = None
        self._users = []  # [(user_id, username)]
        self._machines = []  # [(machine_id, hostname, status)]
        # 「重置今日累计警告」独立入口
        self._rw_machine_dd = None
        self._rw_scope = None
        self._rw_uid_tf = None
        self._rw_info_text = None
        self._rw_hint = None
        self._rw_status = None
        self._rw_btn = None
        self._rw_ok_btn = None
        self._rw_cancel_btn = None
        self._rw_confirm_box = None
        self._rw_confirm_text = None
        self._rw_pending_scope = None
        # 命令历史分页：每页 20 条，“加载更多”累加
        self._cmd_limit = _CMD_PAGE
        self._cmd_more = False
        self._all_cmds = []
        self._stat_vals = {}
        self._more_bar = None

    def build(self):
        self._content = ft.Column(spacing=10, expand=True, scroll=ft.ScrollMode.ADAPTIVE)
        return self._content

    async def load_data(self):
        await self._ensure_table()
        await self._load_users()
        await self._load_machines()
        await self._render()

    async def _ensure_table(self):
        """确保 control_commands 表存在，含 user_id 字段"""
        def _do():
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS control_commands (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    command TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    processed INTEGER DEFAULT 0,
                    processed_at DATETIME,
                    user_id INTEGER DEFAULT 0,
                    machine_id TEXT DEFAULT '',
                    restart_minutes INTEGER
                )
            """)
            # 兼容旧表：逐列添加（已存在则跳过）
            for col_sql in [
                "ALTER TABLE control_commands ADD COLUMN processed_at DATETIME",
                "ALTER TABLE control_commands ADD COLUMN user_id INTEGER DEFAULT 0",
                "ALTER TABLE control_commands ADD COLUMN restart_minutes INTEGER",
                "ALTER TABLE control_commands ADD COLUMN machine_id TEXT DEFAULT ''",
                # 监控端把执行结果写回同一条记录，APP 要读回执就必须有这一列
                "ALTER TABLE control_commands ADD COLUMN result TEXT",
            ]:
                try:
                    self.db.execute(col_sql)
                except Exception:
                    pass
        await asyncio.to_thread(_do)

    async def _load_users(self):
        """加载用户列表"""
        def _query():
            try:
                return self.db.fetch_all("SELECT user_id, username FROM users ORDER BY user_id"), None
            except Exception as e:
                return None, str(e)
        rows, err = await asyncio.to_thread(_query)
        if err:
            self._users = []
            return
        self._users = [(r['user_id'], r.get('username') or f"用户{r['user_id']}") for r in (rows or [])]

    async def _load_machines(self):
        """加载在线机器列表（从 machine_status 表）"""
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
            return
        self._machines = [(r.get('machine_id',''), r.get('hostname','?'), r.get('status','offline'),
                            r.get('current_user_id',0) or 0, r.get('current_username','') or '') for r in (rows or [])]

    def _target_options(self):
        """统一目标选择：广播 / 按用户 / 指定机器（合2为1）"""
        opts = [
            ft.dropdown.Option(key="broadcast", text="📢 广播（所有电脑所有用户）"),
        ]
        # 按用户分组
        if self._users:
            for uid, uname in self._users:
                opts.append(ft.dropdown.Option(key=f"user:{uid}", text=f"👤 用户 {uid}: {uname}"))
        # 指定机器
        if self._machines:
            for mid, hname, status, cuid, cuname in self._machines:
                if cuid > 0:
                    label = f"🖥 {hname} → {cuname}(ID:{cuid})"
                else:
                    label = f"🖥 {hname} → 未登录学习程序"
                opts.append(ft.dropdown.Option(key=f"machine:{mid}", text=label))
        return opts

    def _parse_target(self):
        """解析目标选择，返回 (user_id, machine_id, target_label)"""
        val = self._target_dd.value if self._target_dd else "broadcast"
        if val == "broadcast" or val == "0":
            return 0, "", "广播"
        if val.startswith("user:"):
            uid = int(val.split(":", 1)[1])
            label = self._target_label(uid)
            return uid, "", label
        if val.startswith("machine:"):
            mid = val.split(":", 1)[1]
            # 查找该机器的当前用户
            for m, hname, status, cuid, cuname in self._machines:
                if m == mid:
                    if cuid > 0:
                        return cuid, mid, f"{hname}({cuname})"
                    else:
                        return 0, mid, f"{hname}(未登录)"
            return 0, mid, mid[:12]
        # 兼容旧格式（纯数字user_id）
        try:
            uid = int(val)
            return uid, "", self._target_label(uid)
        except (ValueError, TypeError):
            return 0, "", "广播" 

    def _target_label(self, uid):
        if uid == 0:
            return "广播"
        for u, n in self._users:
            if u == uid:
                return f"{u}:{n}"
        return f"用户{uid}"

    async def _render(self):
        await asyncio.sleep(0.02)

        # ---- 统一目标选择（用户+机器合2为1） ----
        self._target_dd = ft.Dropdown(
            options=self._target_options(), value="broadcast",
            label="控制目标", border_radius=8, text_size=12, dense=True,
            content_padding=ft.padding.symmetric(horizontal=8, vertical=0),
            expand=True)

        # ---- 命令按钮网格（美化：图标+文字卡片） ----
        btn_rows = []
        row_btns = []
        for i, (cmd, name, icon, color, desc) in enumerate(COMMANDS):
            btn = ft.Container(
                content=ft.Column([
                    ft.Container(
                        content=ft.Icon(icon, size=20, color=color),
                        width=36, height=36, border_radius=10,
                        bgcolor=ft.Colors.with_opacity(0.1, color),
                        alignment=ft.alignment.center),
                    ft.Text(name, size=10, color='#37474F', weight=ft.FontWeight.W_700),
                ], spacing=4, alignment=ft.MainAxisAlignment.CENTER,
                  horizontal_alignment=ft.CrossAxisAlignment.CENTER, tight=True),
                bgcolor=ft.Colors.WHITE, border_radius=12,
                padding=ft.padding.symmetric(vertical=10, horizontal=4),
                expand=True, alignment=ft.alignment.center,
                on_click=lambda e, c=cmd, n=name: self._send_command(c, n),
                ink=True, tooltip=desc,
                border=ft.border.all(1, ft.Colors.with_opacity(0.1, color)),
                shadow=ft.BoxShadow(blur_radius=3, color="#0A000000", offset=ft.Offset(0, 1)),
            )
            row_btns.append(btn)
            if len(row_btns) == 3:
                btn_rows.append(ft.Row(row_btns, spacing=8))
                row_btns = []
        if row_btns:
            btn_rows.append(ft.Row(row_btns, spacing=8))

        # ---- 调整警告次数 ----
        self._warning_tf = ft.TextField(
            hint_text="警告次数（如 5）", prefix_icon=ft.Icons.NOTIFICATIONS_ACTIVE,
            expand=True, border_radius=8, height=40, dense=True,
            keyboard_type=ft.KeyboardType.NUMBER, text_size=13,
            content_padding=ft.padding.symmetric(horizontal=10, vertical=0))
        warning_btn = ft.ElevatedButton(
            "设置警告次数", icon=ft.Icons.SEND, icon_color=ft.Colors.WHITE,
            bgcolor='#7B1FA2', color=ft.Colors.WHITE,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=8)),
            on_click=self._send_warning)

        # ---- 定时退出（N分钟后自动恢复） ----
        self._exit_timer_tf = ft.TextField(
            hint_text="定时退出分钟数（如 30，到点自动恢复监控）", prefix_icon=ft.Icons.TIMER,
            expand=True, border_radius=8, height=40, dense=True,
            keyboard_type=ft.KeyboardType.NUMBER, text_size=13,
            content_padding=ft.padding.symmetric(horizontal=10, vertical=0))
        exit_timer_btn = ft.ElevatedButton(
            "定时退出", icon=ft.Icons.TIMER, icon_color=ft.Colors.WHITE,
            bgcolor='#00897B', color=ft.Colors.WHITE,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=8)),
            on_click=self._send_exit_timer)

        # ---- 历史列表 ----
        # 外层 Column 本身可滚动，这里用普通 Column 承载条目：
        # 原来套 ListView(expand=True) 会出现“里外都能滚”的双层滚动，
        # 且分页后条目变多也放不进固定高度。
        self._history_list = ft.Column(spacing=3)
        self._more_bar = ft.Container(content=ft.Row([]), padding=ft.padding.symmetric(vertical=2))
        self._loading_ring = ft.ProgressRing(width=16, height=16, visible=False)

        refresh_row = ft.Row([
            ft.Text("命令历史", size=14, weight=ft.FontWeight.W_600, color='#37474F', expand=True),
            self._loading_ring,
            ft.IconButton(ft.Icons.REFRESH, icon_size=18, tooltip="刷新历史",
                          on_click=lambda e: self.page.run_task(self._load_history)),
        ], vertical_alignment=ft.CrossAxisAlignment.CENTER)

        self._content.controls = [
            ft.Row([
                ft.Container(
                    content=ft.Icon(ft.Icons.CAST, size=18, color=ft.Colors.WHITE),
                    width=32, height=32, border_radius=8, bgcolor='#1565C0',
                    alignment=ft.alignment.center),
                ft.Text("远程控制", size=16, weight=ft.FontWeight.BOLD, color='#263238'),
            ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            self._build_reset_card(),
            ft.Container(
                content=ft.Column([
                    ft.Text("控制目标", size=10, color='#78909C', weight=ft.FontWeight.W_600),
                    self._target_dd,
                ], spacing=3, tight=True),
                padding=ft.padding.symmetric(horizontal=12, vertical=8),
                bgcolor=ft.Colors.WHITE, border_radius=12,
                shadow=ft.BoxShadow(blur_radius=6, color="#15000000", offset=ft.Offset(0, 2)),
                border=ft.border.all(0.5, ft.Colors.GREY_200),
            ),
            ft.Container(
                content=ft.Column(btn_rows, spacing=8),
                padding=10, bgcolor=ft.Colors.WHITE, border_radius=12,
                shadow=ft.BoxShadow(blur_radius=6, color="#15000000", offset=ft.Offset(0, 2)),
                border=ft.border.all(0.5, ft.Colors.GREY_200),
            ),
            ft.Container(
                content=ft.Column([
                    ft.Row([
                        ft.Icon(ft.Icons.NOTIFICATIONS_ACTIVE, size=14, color='#7B1FA2'),
                        ft.Text("调整警告次数", size=11, color='#37474F', weight=ft.FontWeight.W_600),
                    ], spacing=4),
                    ft.Row([self._warning_tf, warning_btn], spacing=8,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ], spacing=4, tight=True),
                padding=10, bgcolor=ft.Colors.WHITE, border_radius=12,
                shadow=ft.BoxShadow(blur_radius=6, color="#15000000", offset=ft.Offset(0, 2)),
                border=ft.border.all(0.5, ft.Colors.GREY_200),
            ),
            ft.Container(
                content=ft.Column([
                    ft.Row([
                        ft.Icon(ft.Icons.TIMER, size=14, color='#00897B'),
                        ft.Text("定时退出（到期自动恢复）", size=11, color='#37474F', weight=ft.FontWeight.W_600),
                    ], spacing=4),
                    ft.Row([self._exit_timer_tf, exit_timer_btn], spacing=8,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ], spacing=4, tight=True),
                padding=10, bgcolor=ft.Colors.WHITE, border_radius=12,
                shadow=ft.BoxShadow(blur_radius=6, color="#15000000", offset=ft.Offset(0, 2)),
                border=ft.border.all(0.5, ft.Colors.GREY_200),
            ),
            refresh_row,
            self._build_stats(),
            self._history_list,
            self._more_bar,
        ]
        await self._rw_refresh_info(update_only=True)
        self.page.update()
        await self._load_history()

    # ============== 重置今日累计警告（独立入口） ==============
    def _rw_machine_options(self):
        opts = []
        words = {'active': '使用中', 'idle': '空闲', 'locked': '锁屏',
                 'login_screen': '登录页', 'unknown': '未知'}
        for mid, hname, status, cuid, cuname in self._machines:
            who = f"{cuname}(uid={cuid})" if cuid else "未登录"
            st = words.get(status, status or '未知')
            opts.append(ft.dropdown.Option(key=mid, text=f"{hname} · {st} · {who}"))
        return opts

    def _rw_machine_id(self):
        # 只有"指定整机器"才需要目标机器；全部机器/指定学生走广播
        scope = self._rw_scope.value if getattr(self, '_rw_scope', None) else 'machine'
        if scope != 'machine':
            return ''
        val = self._rw_machine_dd.value if self._rw_machine_dd else None
        return '' if (not val or val == '__all__') else val

    def _rw_machine_user(self, machine_id):
        for mid, hname, status, cuid, cuname in self._machines:
            if mid == machine_id:
                return int(cuid or 0), hname
        return 0, (machine_id or '')[:12]

    def _rw_scope_value(self):
        if self._rw_scope.value != 'uid':
            return None, '整机（不区分用户）', True
        raw = str(self._rw_uid_tf.value or '').strip()
        try:
            v = int(raw)
            if v < 0:
                raise ValueError
        except (TypeError, ValueError):
            self.snack("uid 只能是非负整数（0 = 未登录桶）")
            return None, '', False
        return v, f'uid={v}', True

    def _rw_apply_scope_ui(self):
        """指定整机器才显示目标机器；指定学生才显示 uid 输入框"""
        scope = self._rw_scope.value
        show_uid = (scope == 'uid')
        self._rw_uid_box.visible = show_uid
        self._rw_machine_box.visible = (scope == 'machine')
        try:
            mid = self._rw_machine_id()
        except Exception:
            mid = ''
        if scope == 'machine' and not mid:
            self._rw_scope_hint.value = "请先选择目标机器"
            return
        if show_uid:
            hint = "广播：每台机器只清该 uid 的当天累计，其他 uid 不受影响；0 = 未登录桶"
        elif scope == 'machine':
            hint = "该机所有 uid 桶（含未登录桶）一起清零，历史记录不动"
        else:
            hint = "广播：每台机器所有 uid 桶（含未登录桶）一起清零，历史记录不动"
        self._rw_scope_hint.value = hint

    def _rw_on_scope(self, e=None):
        self._rw_apply_scope_ui()
        if self._rw_scope.value == 'uid':
            last_mid = self._rw_machine_dd.value if self._rw_machine_dd else None
            cur = self._rw_machine_user(last_mid)[0] if last_mid else 0
            self._rw_uid_tf.value = str(cur or 0)
        try:
            self.page.update()
        except Exception:
            pass
        self.page.run_task(self._rw_refresh_info)

    def _rw_on_machine(self, e=None):
        """切换目标机器时，若当前是"指定学生"，uid 跟着切到该机器当前登录用户"""
        self._rw_apply_scope_ui()
        if self._rw_scope.value == 'uid':
            mid = self._rw_machine_id()
            cur = self._rw_machine_user(mid)[0] if mid else 0
            self._rw_uid_tf.value = str(cur or 0)
        try:
            self.page.update()
        except Exception:
            pass
        self.page.run_task(self._rw_refresh_info)

    async def _rw_refresh_info(self, e=None, update_only=False):
        """刷新所选机器的今日警告/计数起点，并提示监控端是否已升级"""
        if not self._rw_info_text:
            return
        mid = self._rw_machine_id()
        if not mid and self._rw_scope.value == 'machine':
            self._rw_info_text.value = "请先选择目标机器"
            self._rw_info_text.color = '#C62828'
            self._rw_hint.visible = False
            if not update_only:
                try:
                    self.page.update()
                except Exception:
                    pass
            return
        if not mid:
            self._rw_info_text.value = "广播：写入 1 条命令，各机器自行领取执行，各自记录自己的计数起点。"
            self._rw_info_text.color = '#6A1B9A'
            self._rw_hint.visible = False
            if not update_only:
                try:
                    self.page.update()
                except Exception:
                    pass
            return
        uid_machine, hname = self._rw_machine_user(mid)
        uid = uid_machine
        specified = False
        if self._rw_scope is not None and self._rw_scope.value == 'uid':
            try:
                v = int(str(self._rw_uid_tf.value or '').strip())
                if v >= 0:
                    uid = v
                    specified = (v != uid_machine)
            except (TypeError, ValueError):
                pass

        def _q():
            return load_warn_context(self.db, mid, uid)

        try:
            count, base, has = await asyncio.to_thread(_q)
            data_ok = True
        except Exception:
            count, base, has = None, None, False
            data_ok = False
        if uid:
            who = f"uid={uid}（指定）" if specified else f"当前登录 uid={uid}"
        else:
            who = "未登录（uid=0）"
        if data_ok:
            base_text = f"{base[11:19]}（已重置）" if base else "00:00:00（今日未重置）"
            self._rw_info_text.value = (f"{hname} · {who} · 今日警告 {count} 次（按 uid 统计）\n"
                                        f"计数起点 {base_text}")
            self._rw_info_text.color = '#EF6C00' if base else '#546E7A'
        else:
            self._rw_info_text.value = f"{hname} · {who} · 今日警告 无记录\n计数起点 无记录"
            self._rw_info_text.color = '#C62828'
        self._rw_hint.visible = not has
        if not update_only:
            try:
                self.page.update()
            except Exception:
                pass

    def _build_reset_card(self):
        self._rw_info_text = ft.Text("", size=10, color='#546E7A',
                                     tooltip="今日警告按 current_user_id 统计（与监控端口径一致，不按机器过滤）")
        self._rw_hint = ft.Container(
            content=ft.Text("该机器还没有 warning_reset 记录：监控端可能仍是旧版本，"
                            "下发会得到「执行成功」的假回执，实际不生效。",
                            size=9, color='#C62828'),
            padding=ft.padding.symmetric(horizontal=6, vertical=4),
            bgcolor=ft.Colors.with_opacity(0.07, '#C62828'), border_radius=6, visible=False)
        self._rw_status = ft.Text("", size=10, color='#546E7A')

        default_val = self._machines[0][0] if self._machines else None
        self._rw_machine_dd = ft.Dropdown(
            options=self._rw_machine_options(), value=default_val,
            label="目标机器", text_size=12, border_radius=8, dense=True,
            content_padding=ft.padding.symmetric(horizontal=8, vertical=4),
            on_change=self._rw_on_machine)
        # 只有"指定整机器"时才显示目标机器下拉
        self._rw_machine_box = ft.Container(content=self._rw_machine_dd, visible=False)

        self._rw_scope = ft.Dropdown(
            label="重置范围", value='machine' if self._machines else 'all',
            options=[
                ft.dropdown.Option(key='machine', text='指定整机器（不区分用户）'),
                ft.dropdown.Option(key='uid', text='指定学生（单个 uid）'),
                ft.dropdown.Option(key='all', text='全部机器（不区分用户）'),
            ],
            text_size=12, border_radius=8, dense=True, expand=True,
            content_padding=ft.padding.symmetric(horizontal=8, vertical=4),
            on_change=self._rw_on_scope)

        self._rw_uid_tf = ft.TextField(
            label="学生 uid（0 = 未登录桶）", value='0',
            height=46, text_size=14, keyboard_type=ft.KeyboardType.NUMBER,
            border_radius=8, content_padding=ft.padding.symmetric(horizontal=10, vertical=10))
        # 只有"指定学生"时才显示 uid 输入，整机重置时整块隐藏
        self._rw_uid_box = ft.Container(content=self._rw_uid_tf, visible=False)
        self._rw_scope_hint = ft.Text(
            "整机重置：该机所有 uid 桶（含未登录桶）一起清零，历史记录不动",
            size=9, color='#78909C')

        self._rw_btn = ft.ElevatedButton(
            "重置今日累计警告", icon=ft.Icons.AUTORENEW, height=46, expand=True,
            bgcolor='#EF6C00', color=ft.Colors.WHITE,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=8)),
            on_click=lambda e: self._rw_ask_confirm())

        self._rw_confirm_text = ft.Text("", size=11, color='#263238')
        self._rw_cancel_btn = ft.TextButton("取消", height=40,
                                           on_click=lambda e: self._rw_cancel_confirm())
        self._rw_ok_btn = ft.ElevatedButton(
            "确认重置", height=40, bgcolor='#C62828', color=ft.Colors.WHITE,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=8)),
            on_click=lambda e: self._rw_start())
        self._rw_confirm_box = ft.Container(
            content=ft.Column([
                self._rw_confirm_text,
                ft.Text("只清计数，不删历史记录。", size=10, color='#C62828'),
                ft.Row([self._rw_cancel_btn, self._rw_ok_btn], spacing=8,
                       alignment=ft.MainAxisAlignment.END),
            ], spacing=6, tight=True),
            visible=False, padding=8,
            bgcolor=ft.Colors.with_opacity(0.05, '#C62828'), border_radius=8)

        self._rw_apply_scope_ui()

        return ft.Container(
            content=ft.Column([
                ft.Row([
                    ft.Container(
                        content=ft.Icon(ft.Icons.AUTORENEW, size=16, color=ft.Colors.WHITE),
                        width=30, height=30, border_radius=9, bgcolor='#EF6C00',
                        alignment=ft.alignment.center),
                    ft.Column([
                        ft.Text("重置今日累计警告", size=13, weight=ft.FontWeight.W_700,
                                color='#263238'),
                        ft.Text("清零当天警告次数，从基线时间重新累计", size=9,
                                color='#78909C'),
                    ], spacing=0, tight=True, expand=True),
                ], spacing=8),
                self._rw_machine_box,
                ft.Row([self._rw_scope], spacing=0),
                self._rw_scope_hint,
                self._rw_uid_box,
                self._rw_info_text,
                self._rw_hint,
                ft.Row([self._rw_btn], spacing=0),
                self._rw_confirm_box,
                self._rw_status,
            ], spacing=8, tight=True),
            padding=12, bgcolor=ft.Colors.WHITE, border_radius=12,
            border=ft.border.all(1, '#FFCC80'),
            shadow=ft.BoxShadow(blur_radius=6, color="#15000000", offset=ft.Offset(0, 2)))

    def _rw_ask_confirm(self, e=None):
        mid = self._rw_machine_id()
        scope, scope_text, ok = self._rw_scope_value()
        if not ok:
            return
        if not mid and self._rw_scope.value == 'machine':
            try:
                self.page.snack("没有可用的目标机器，请刷新机器列表后重试")
            except Exception:
                pass
            return
        if mid:
            _, hname = self._rw_machine_user(mid)
            target = f"{hname}（{mid}）"
        else:
            target = "全部机器（广播）"
        self._rw_pending_scope = scope
        self._rw_confirm_text.value = f"将向「{target}」下发：{scope_text}"
        self._rw_confirm_box.visible = True
        self._rw_btn.disabled = True
        # 确认框打开后锁住目标与范围，防止确认期间改机器/改 uid 导致命令发错目标
        self._rw_machine_dd.disabled = True
        self._rw_scope.disabled = True
        self._rw_uid_tf.disabled = True
        try:
            self.page.update()
        except Exception:
            pass

    def _rw_cancel_confirm(self, e=None):
        self._rw_pending_scope = None
        self._rw_confirm_box.visible = False
        self._rw_btn.disabled = False
        self._rw_machine_dd.disabled = False
        self._rw_scope.disabled = False
        self._rw_uid_tf.disabled = False
        try:
            self.page.update()
        except Exception:
            pass

    def _rw_start(self, e=None):
        mid = self._rw_machine_id()
        scope = self._rw_pending_scope
        self._rw_confirm_box.visible = False
        self._rw_btn.disabled = True
        self._rw_ok_btn.disabled = True
        self._rw_cancel_btn.disabled = True
        self._rw_machine_dd.disabled = True
        self._rw_scope.disabled = True
        self._rw_uid_tf.disabled = True
        self._rw_status.value = "正在写入命令…"
        self._rw_status.color = '#546E7A'
        try:
            self.page.update()
        except Exception:
            pass
        self.page.run_task(self._rw_run, mid, scope)

    def _rw_finish(self, btn_text="重置今日累计警告"):
        self._rw_btn.disabled = False
        self._rw_btn.text = btn_text
        self._rw_ok_btn.disabled = False
        self._rw_cancel_btn.disabled = False
        self._rw_machine_dd.disabled = False
        self._rw_scope.disabled = False
        self._rw_uid_tf.disabled = False

    async def _rw_run(self, machine_id, scope_uid):
        scope_text = scope_label(scope_uid)
        try:
            cmd, created, cmd_id = await asyncio.to_thread(
                insert_command, self.db, machine_id, scope_uid)
        except Exception as e:
            self._rw_status.value = f"下发失败：{e}"
            self._rw_status.color = '#E53935'
            self._rw_finish()
            try:
                self.page.update()
            except Exception:
                pass
            return

        self._rw_status.value = f"已下发 #{cmd_id}（{cmd}），等待监控端回执（最长 5 分钟）…"
        self._rw_status.color = '#546E7A'
        try:
            self.page.update()
        except Exception:
            pass

        try:
            res = await wait_receipt(self.db, cmd_id, machine_id, created, scope_uid)
        except Exception as e:
            self._rw_status.value = (f"回执查询失败：{e}\n"
                                     "命令已下发，可稍后在下方命令历史里查看结果。")
            self._rw_status.color = '#E53935'
            self._rw_finish()
            try:
                self.page.update()
            except Exception:
                pass
            return
        kind = res['status']
        result_text = res['result']
        if kind == 'ok':
            if machine_id:
                self._rw_status.value = (
                    f"重置成功 · 计数起点 {res['base'][11:19]}（已重置）\n"
                    f"回执：{result_text or '执行成功'}")
            else:
                evm = res.get('ev_machine') or '未知机器'
                self._rw_status.value = (
                    f"已收到广播回执：{evm} 写入了计数起点 {res['base'][11:19]}（已重置）\n"
                    "广播命令由各机器各自领取，APP 只能确认已有机器执行；逐台情况请看监控事件。")
            self._rw_status.color = '#2E7D32'
            self._rw_finish()
            self.snack(f"已收到重置回执：{scope_text}")
        elif kind == 'fake':
            self._rw_status.value = (
                f"回执显示「{result_text or '执行成功'}」，但事件表没有对应的 warning_reset 记录。\n"
                "监控端可能仍是旧版本，本次重置未真正生效：请先部署新版监控程序。")
            self._rw_status.color = '#E53935'
            self._rw_finish("重新下发")
        elif kind == 'expired':
            self._rw_status.value = (f"命令已作废：{result_text or '超过5分钟未执行，已自动作废'}\n"
                                     "未送达，请等机器上线后重发。")
            self._rw_status.color = '#E53935'
            self._rw_finish("重新下发")
        else:
            self._rw_status.value = ("5 分钟内未收到回执，判定未送达（机器离线/关机）。\n"
                                     "请等机器上线后重发。")
            self._rw_status.color = '#E53935'
            self._rw_finish("重新下发")

        try:
            self.page.update()
        except Exception:
            pass
        try:
            self._log_operation("reset_warning", "control_commands",
                                target_id=cmd_id,
                                details=f"重置今日累计警告 {scope_text} @ {machine_id or '全部机器'}")
        except Exception:
            pass
        if kind == 'ok':
            await self._rw_refresh_info(update_only=True)
            try:
                self.page.update()
            except Exception:
                pass
            try:
                await self._load_history()
            except Exception:
                pass

    def _send_command(self, cmd, name):
        """发送普通命令"""
        tid, mid, target = self._parse_target()
        self.confirm_and_run(
            f"发送{name}", f"确定向「{target}」发送「{name}」命令吗？",
            self._do_send, cmd, name, tid, mid,
            success_msg=f"已发送{name} → {target}", loading_msg="发送中...")

    async def _do_send(self, cmd, name, target_id, machine_id=""):
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        await asyncio.to_thread(
            self.db.execute,
            "INSERT INTO control_commands (command, created_at, processed, user_id, machine_id) VALUES (?, ?, 0, ?, ?)",
            (cmd, now, target_id, machine_id or ""))
        self._log_operation("remote_control", "control_commands",
                            details=f"发送命令:{cmd}({name}) 目标:{target_id}")
        await self._load_history()

    def _send_warning(self, e=None):
        """发送 set_warning 命令"""
        val = (self._warning_tf.value or "").strip()
        if not val:
            self.snack("请输入警告次数")
            return
        try:
            n = int(val)
            if n < 0:
                raise ValueError
        except ValueError:
            self.snack("请输入有效的非负整数")
            return
        tid, mid, target = self._parse_target()
        cmd = f"set_warning:{n}"
        self.confirm_and_run(
            "设置警告次数", f"确定向「{target}」设置警告次数为 {n} 吗？",
            self._do_send, cmd, f"设置警告次数={n}", tid, mid,
            success_msg=f"已发送设置警告次数={n} → {target}", loading_msg="发送中...")

    def _send_exit_timer(self, e=None):
        """发送 exit:N 命令，N分钟后自动恢复监控"""
        tid, mid, target = self._parse_target()
        val = (self._exit_timer_tf.value or "").strip()
        if not val:
            val = "30"  # 默认30分钟
        try:
            n = int(val)
            if n <= 0:
                raise ValueError
        except ValueError:
            self.snack("请输入有效的正整数分钟数")
            return
        cmd = f"exit:{n}"
        self.confirm_and_run(
            "定时退出", f"确定向「{target}」发送定时退出 {n} 分钟吗？（到期自动恢复监控）",
            self._do_send, cmd, f"定时退出={n}分钟", tid, mid,
            success_msg=f"已发送定时退出={n}分钟 → {target}", loading_msg="发送中...")

    async def _load_history(self, reset=True):
        """加载命令历史（每页 20 条，可“加载更多”），reset=True 时顺带刷新统计"""
        await asyncio.sleep(0.05)
        if reset:
            self._cmd_limit = _CMD_PAGE
        else:
            # 点“加载更多”就多要一页，否则永远只拿到第一页
            self._cmd_limit += _CMD_PAGE
        limit = self._cmd_limit
        self._loading_ring.visible = True
        try:
            if self._loading_ring.page is not None:
                self._loading_ring.update()
        except Exception:
            pass

        def _query():
            try:
                # 自动标记：超过5分钟未执行的命令设为过期(processed=3)，与桌面端一致。
                # 必须用本地时间（UTC+8）比较：created_at 存的是本地时间字符串，
                # 原来用 julianday('now')（UTC）会慢 8 小时，导致命令永远判不到过期。
                # 只在整页刷新时跑这条写操作，翻页时省掉一次云端往返。
                if reset:
                    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    cutoff = (datetime.datetime.now() - datetime.timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
                    self.db.execute(
                        "UPDATE control_commands SET processed=3, processed_at=?, "
                        "result=COALESCE(NULLIF(result,''), '超过5分钟未执行，已自动作废') "
                        "WHERE processed=0 AND created_at < ?", (now_str, cutoff))
                rows = self.db.fetch_all(
                    "SELECT cc.id, cc.command, cc.created_at, cc.processed, cc.processed_at, "
                    "cc.user_id, cc.machine_id, cc.restart_minutes, cc.result, u.username, "
                    "ms.hostname as machine_hostname "
                    "FROM control_commands cc "
                    "LEFT JOIN users u ON cc.user_id=u.user_id "
                    "LEFT JOIN machine_status ms ON cc.machine_id=ms.machine_id "
                    "ORDER BY cc.created_at DESC LIMIT ?", [limit + 1])
                # 验真：reset_warning 必须能在事件表找到对应 warning_reset，否则是旧版假成功。
                # 只在当前页确实有“已执行的 reset_warning”时才查，并且按最早的那条命令时间取窗口：
                # 原来无条件把 monitor_events 整表拉下来（云端已 5100+ 条），刷新一次就多传几百 KB。
                floors = []
                for r in rows or []:
                    if str(r.get('command') or '').startswith('reset_warning') and \
                            str(r.get('processed')) in ('1', '1.0'):
                        c0 = str(r.get('created_at') or '')[:19]
                        if c0:
                            floors.append(event_floor(c0))
                resets = []
                if floors:
                    resets = self.db.fetch_all(
                        "SELECT machine_id, current_user_id, created_at FROM monitor_events "
                        "WHERE event_type='warning_reset' AND created_at >= ? "
                        "ORDER BY created_at DESC LIMIT 500", [min(floors)]) or []
                stats = None
                if reset:
                    try:
                        stats = self.db.fetch_one(
                            "SELECT COUNT(*) AS total, "
                            "COALESCE(SUM(CASE WHEN processed=0 THEN 1 ELSE 0 END), 0) AS waiting, "
                            "COALESCE(SUM(CASE WHEN processed=1 THEN 1 ELSE 0 END), 0) AS done, "
                            "COALESCE(SUM(CASE WHEN processed=3 THEN 1 ELSE 0 END), 0) AS expired "
                            "FROM control_commands")
                    except Exception:
                        stats = None
                return rows, resets, stats, None
            except Exception as e:
                return None, [], None, str(e)

        rows, resets, stats, err = await asyncio.to_thread(_query)
        self._loading_ring.visible = False
        try:
            if self._loading_ring.page is not None:
                self._loading_ring.update()
        except Exception:
            pass

        if err:
            self.snack(f"加载失败: {err}")
            return
        if stats:
            for key in ('total', 'waiting', 'done', 'expired'):
                lbl = (self._stat_vals or {}).get(key)
                if lbl is not None:
                    try:
                        lbl.value = str(int(stats.get(key) or 0))
                    except (TypeError, ValueError):
                        lbl.value = '0'
        rows = rows or []
        self._cmd_more = len(rows) > limit
        # 每次都是从最新一条往下取，直接覆盖，避免“加载更多”时头部重复
        self._all_cmds = list(rows[:limit])
        self._render_history(self._all_cmds, resets)
        self._update_more_bar()
        try:
            self._history_list.update()
            self._more_bar.update()
        except Exception:
            pass
        self.page.update()

    def _update_more_bar(self):
        if not self._more_bar:
            return
        if self._cmd_more:
            btn = ft.ElevatedButton(
                "加载更多", icon=ft.Icons.EXPAND_MORE,
                on_click=lambda e: self.page.run_task(self._load_history, False),
                style=ft.ButtonStyle(bgcolor=ft.Colors.BLUE_50, color=ft.Colors.BLUE_700,
                                     shape=ft.RoundedRectangleBorder(radius=8),
                                     padding=ft.padding.symmetric(horizontal=14, vertical=6)))
            self._more_bar.content = ft.Row([btn], alignment=ft.MainAxisAlignment.CENTER)
        elif self._all_cmds:
            total = ''
            lbl = (self._stat_vals or {}).get('total')
            if lbl is not None and lbl.value not in ('', '0'):
                total = f" / 共 {lbl.value} 条"
            self._more_bar.content = ft.Row([
                ft.Text(f"已显示 {len(self._all_cmds)} 条{total}", size=10,
                        color=ft.Colors.GREY_500)
            ], alignment=ft.MainAxisAlignment.CENTER)
        else:
            self._more_bar.content = ft.Row([])

    def _build_stats(self):
        """顶部统计：命令总数 / 等待执行 / 已执行 / 已过期"""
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
                tile('total', '命令总数', '#1565C0'),
                tile('waiting', '等待执行', '#EF6C00'),
                tile('done', '已执行', '#2E7D32'),
                tile('expired', '已过期', '#757575'),
            ], spacing=4),
            padding=4, bgcolor=ft.Colors.WHITE, border_radius=10)

    def _render_history(self, rows, resets):
        cmd_name = {c: n for c, n, _, _, _ in COMMANDS}

        tiles = []
        for r in rows or []:
            cmd = r.get('command', '')
            name = cmd_name.get(cmd, cmd)
            if cmd.startswith('set_warning:'):
                name = f"设置警告次数={cmd.split(':', 1)[1]}"
            elif cmd == 'reset_warning':
                name = "重置今日累计警告（整机）"
            elif cmd.startswith('reset_warning:'):
                _uid_txt = cmd.split(':', 1)[1]
                name = ("重置今日累计警告（未登录桶 uid=0）" if _uid_txt.strip() == '0'
                        else f"重置今日累计警告（uid={_uid_txt}）")
            elif cmd.startswith('exit:'):
                name = f"定时退出={cmd.split(':', 1)[1]}分钟"
            created = str(r.get('created_at', ''))[:19]
            processed = r.get('processed', 0)
            is_done = (processed == 1 or processed == '1')
            is_expired = (processed == 3 or processed == '3')
            if is_done:
                status_color = '#43A047'
                status_text = '已执行'
            elif is_expired:
                status_color = '#9E9E9E'
                status_text = '已过期'
            else:
                status_color = '#F57C00'
                status_text = '等待执行'
            processed_at = r.get('processed_at')
            if processed_at and is_done:
                processed_str = f" · 执行于 {str(processed_at)[:19]}"
            elif processed_at and is_expired:
                processed_str = f" · 过期于 {str(processed_at)[:19]}"
            else:
                processed_str = ""

            # 回执文本（监控端写在同一条记录的 result 里）
            result_text = str(r.get('result') or '').strip()
            res_bad = any(k in result_text for k in ('无效', '失败', '未执行', '作废', '未送达'))
            if res_bad:
                res_color = '#E53935'
            elif result_text and is_done:
                res_color = '#2E7D32'
            else:
                res_color = '#78909C'

            # 目标用户 / 目标机器
            uid = r.get('user_id', 0) or 0
            machine_id = r.get('machine_id', '') or ''
            machine_hostname = r.get('machine_hostname', '') or ''
            if uid == 0:
                # user_id=0：不限定学生，该机任一登录会话都能读到并执行一次（不是"发给每个用户"）
                target_text = "该机（不限用户）" if machine_id else "广播"
                target_color = '#6A1B9A'
            else:
                uname = r.get('username') or f"用户{uid}"
                target_text = f"{uid}:{uname}"
                target_color = '#1565C0'

            # reset_warning 假成功校验：processed=1 但事件表找不到对应 warning_reset
            fake_reset = False
            if cmd.startswith('reset_warning') and is_done:
                if cmd == 'reset_warning':
                    want_uid = -1
                else:
                    try:
                        want_uid = int(cmd.split(':', 1)[1])
                    except (TypeError, ValueError):
                        want_uid = None
                floor = event_floor(created) if created else ''
                fake_reset = True
                for ev in resets or []:
                    ev_mid = str(ev.get('machine_id') or '')
                    if machine_id and ev_mid != machine_id:
                        continue
                    ev_ca = str(ev.get('created_at') or '')[:19]
                    if floor and ev_ca < floor:
                        continue
                    try:
                        ev_uid = int(ev.get('current_user_id'))
                    except (TypeError, ValueError):
                        continue
                    if want_uid is None or ev_uid == want_uid or ev_uid == -1:
                        fake_reset = False
                        break
            if fake_reset:
                status_color = '#C62828'
                status_text = '已执行·未验证'

            tile = ft.Container(
                content=ft.Row([
                    # 左侧状态色条
                    ft.Container(width=3, bgcolor=status_color, border_radius=2),
                    ft.Container(width=8),
                    # 右侧内容
                    ft.Container(
                        content=ft.Column([
                            ft.Row([
                                ft.Text(name, size=13, weight=ft.FontWeight.W_800, color='#263238'),
                                ft.Container(
                                    content=ft.Text(target_text, size=8, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD),
                                    bgcolor=target_color, border_radius=3,
                                    tooltip="user_id=0：不限学生，该机任一登录会话都可执行一次",
                                    padding=ft.padding.symmetric(horizontal=5, vertical=1)),
                            ] + ([ft.Container(
                                    content=ft.Text(machine_hostname or machine_id[:10], size=8, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD),
                                    bgcolor='#00838F', border_radius=3,
                                    padding=ft.padding.symmetric(horizontal=5, vertical=1))] if machine_id else []) + [
                                ft.Container(expand=True),
                                ft.Container(
                                    content=ft.Text(status_text, size=8, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD),
                                    bgcolor=status_color, border_radius=3,
                                    padding=ft.padding.symmetric(horizontal=5, vertical=1)),
                            ] + ([ft.IconButton(ft.Icons.DELETE, icon_size=14, icon_color='#E53935',
                                                 tooltip="删除此命令", on_click=lambda e, cid=r.get('id'): self._delete_command(cid))]
                                 if not is_done and not is_expired else []),
                            spacing=4, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                            ft.Row([
                                ft.Icon(ft.Icons.SCHEDULE, size=10, color=ft.Colors.GREY_400),
                                ft.Text(f"发送 {created}{processed_str}", size=9, color=ft.Colors.GREY_500),
                                ft.Container(expand=True),
                                ft.Text(f"#{r.get('id','')}", size=8, color=ft.Colors.GREY_300),
                            ], spacing=3, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                            # 回执结果（成功/参数无效/作废文案）
                            *([ft.Row([
                                ft.Icon(ft.Icons.INFO_OUTLINE, size=10, color=res_color),
                                ft.Text(result_text, size=9, color=res_color, no_wrap=False),
                            ], spacing=3, vertical_alignment=ft.CrossAxisAlignment.START)]
                              if result_text else []),
                            # 假成功提示：有回执但事件表没有 warning_reset
                            *([ft.Row([
                                ft.Icon(ft.Icons.ERROR_OUTLINE, size=10, color='#C62828'),
                                ft.Text("未见 warning_reset 事件，可能未真正生效（旧版监控端会回「执行成功」）",
                                        size=9, color='#C62828', no_wrap=False),
                            ], spacing=3, vertical_alignment=ft.CrossAxisAlignment.START)]
                              if fake_reset else []),
                        ], spacing=2, tight=True),
                        expand=True),
                ], spacing=0, vertical_alignment=ft.CrossAxisAlignment.START),
                padding=ft.padding.symmetric(horizontal=8, vertical=8),
                bgcolor=ft.Colors.WHITE, border_radius=10,
                margin=ft.margin.only(bottom=4),
                shadow=ft.BoxShadow(blur_radius=3, color="#0A000000", offset=ft.Offset(0, 1)),
            )
            tiles.append(tile)

        if not tiles:
            tiles.append(self._empty("暂无命令记录"))

        self._history_list.controls = tiles

    def _delete_command(self, cmd_id):
        """删除一条未执行的远程命令"""
        self.confirm_and_run(
            "删除命令", f"确定删除这条远程命令（#{cmd_id}）吗？",
            self._do_delete, cmd_id,
            success_msg="命令已删除", loading_msg="删除中...")

    async def _do_delete(self, cmd_id):
        def _do():
            self.db.execute("DELETE FROM control_commands WHERE id=? AND processed=0", (cmd_id,))
        await asyncio.to_thread(_do)
        self._log_operation("delete_remote_command", "control_commands",
                            target_id=cmd_id, details=f"删除未执行的远程命令 #{cmd_id}")
        await self._load_history()
