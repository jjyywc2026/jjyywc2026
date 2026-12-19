# pages/admin/machine_status.py
import flet as ft
import asyncio
import datetime
from .base import AdminBaseTab
from .warning_reset import warn_stats

STATUS_META = {
    'active':       {'name': '使用中', 'color': '#43A047', 'icon': ft.Icons.COMPUTER, 'interval': 15},
    'idle':         {'name': '空闲',   'color': '#FB8C00', 'icon': ft.Icons.HOURGLASS_EMPTY, 'interval': 60},
    'locked':       {'name': '锁屏',   'color': '#1565C0', 'icon': ft.Icons.LOCK, 'interval': 300},
    'login_screen': {'name': '登录页', 'color': '#757575', 'icon': ft.Icons.PERSON, 'interval': 300},
    'unknown':      {'name': '未知',   'color': '#9E9E9E', 'icon': ft.Icons.HELP_OUTLINE, 'interval': 300},
}


class MachineStatusTab(AdminBaseTab):
    """机器状态：查看所有在线机器的实时状态"""

    def __init__(self, page):
        super().__init__(page)
        self._content = None
        self._list_view = None
        self._loading_ring = None

    def build(self):
        self._content = ft.Column(spacing=10, expand=True, scroll=ft.ScrollMode.ADAPTIVE)
        return self._content

    async def load_data(self):
        await self._ensure_table()
        await self._render()

    async def _ensure_table(self):
        """确保 machine_status 表存在（兼容桌面端上报的完整字段）"""
        def _do():
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS machine_status (
                    machine_id TEXT PRIMARY KEY,
                    hostname TEXT,
                    status TEXT DEFAULT 'unknown',
                    current_user_id INTEGER DEFAULT 0,
                    current_username TEXT,
                    last_heartbeat TEXT,
                    last_active TEXT,
                    ip_address TEXT,
                    os_version TEXT,
                    battery_pct INTEGER DEFAULT 100,
                    cpu_pct REAL DEFAULT 0,
                    mem_pct REAL DEFAULT 0,
                    disk_free_gb REAL DEFAULT 0,
                    disk_total_gb REAL DEFAULT 0,
                    uptime_seconds INTEGER DEFAULT 0,
                    screen_on INTEGER DEFAULT 1,
                    network_type TEXT,
                    version TEXT,
                    login_duration INTEGER DEFAULT 0,
                    group_name TEXT,
                    autostart_enabled INTEGER DEFAULT 0,
                    foreground_app TEXT,
                    last_shutdown TEXT
                )
            """)
            for col_sql in [
                "ALTER TABLE machine_status ADD COLUMN current_username TEXT",
                "ALTER TABLE machine_status ADD COLUMN last_active TEXT",
                "ALTER TABLE machine_status ADD COLUMN ip_address TEXT",
                "ALTER TABLE machine_status ADD COLUMN os_version TEXT",
                "ALTER TABLE machine_status ADD COLUMN battery_pct INTEGER DEFAULT 100",
                "ALTER TABLE machine_status ADD COLUMN cpu_pct REAL DEFAULT 0",
                "ALTER TABLE machine_status ADD COLUMN mem_pct REAL DEFAULT 0",
                "ALTER TABLE machine_status ADD COLUMN disk_free_gb REAL DEFAULT 0",
                "ALTER TABLE machine_status ADD COLUMN disk_total_gb REAL DEFAULT 0",
                "ALTER TABLE machine_status ADD COLUMN uptime_seconds INTEGER DEFAULT 0",
                "ALTER TABLE machine_status ADD COLUMN screen_on INTEGER DEFAULT 1",
                "ALTER TABLE machine_status ADD COLUMN network_type TEXT",
                "ALTER TABLE machine_status ADD COLUMN version TEXT",
                "ALTER TABLE machine_status ADD COLUMN login_duration INTEGER DEFAULT 0",
                "ALTER TABLE machine_status ADD COLUMN group_name TEXT",
                "ALTER TABLE machine_status ADD COLUMN autostart_enabled INTEGER DEFAULT 0",
                "ALTER TABLE machine_status ADD COLUMN foreground_app TEXT",
                "ALTER TABLE machine_status ADD COLUMN last_shutdown TEXT",
            ]:
                try:
                    self.db.execute(col_sql)
                except Exception:
                    pass
        await asyncio.to_thread(_do)

    async def _render(self):
        await asyncio.sleep(0.02)
        self._list_view = ft.ListView(spacing=6, expand=True)
        self._loading_ring = ft.ProgressRing(width=16, height=16, visible=False)

        header = ft.Row([
            ft.Text("机器状态", size=16, weight=ft.FontWeight.BOLD, color='#263238', expand=True),
            self._loading_ring,
            ft.IconButton(ft.Icons.REFRESH, icon_size=18, tooltip="刷新",
                          on_click=lambda e: self.page.run_task(self._load_status)),
        ], vertical_alignment=ft.CrossAxisAlignment.CENTER)

        self._content.controls = [header, self._list_view]
        self.page.update()
        await self._load_status()

    async def _load_status(self):
        """加载所有机器状态"""
        self._loading_ring.visible = True
        try:
            if self._loading_ring.page is not None:
                self._loading_ring.update()
        except Exception:
            pass

        def _query():
            try:
                rows = self.db.fetch_all(
                    "SELECT * FROM machine_status ORDER BY last_heartbeat DESC")
                # 批量查询对应用户的详细信息
                user_info = {}
                # machine_id -> 活跃会话映射（用于current_user_id=0时通过device_id查找）
                machine_sessions = {}

                # 收集所有 machine_id
                machine_ids = [r.get('machine_id', '') for r in (rows or []) if r.get('machine_id')]
                # 收集所有 current_user_id > 0
                uids = [r.get('current_user_id', 0) for r in (rows or []) if r.get('current_user_id', 0) > 0]

                # 1. 按 machine_id 查询最近活跃会话（device_id = machine_id, is_active=1）
                if machine_ids:
                    try:
                        m_placeholders = ','.join(['?'] * len(machine_ids))
                        msrows = self.db.fetch_all(
                            f"SELECT s.user_id, s.device_id, s.login_time, s.logout_time, s.is_active, s.last_heartbeat "
                            f"FROM user_sessions s "
                            f"INNER JOIN (SELECT device_id, MAX(login_time) as max_login "
                            f"FROM user_sessions WHERE device_id IN ({m_placeholders}) GROUP BY device_id) latest "
                            f"ON s.device_id=latest.device_id AND s.login_time=latest.max_login "
                            f"WHERE s.is_active = 1", machine_ids)
                        for sr in (msrows or []):
                            mid = sr.get('device_id', '')
                            if mid:
                                machine_sessions[mid] = {
                                    'user_id': sr.get('user_id'),
                                    'login_time': sr.get('login_time'),
                                    'logout_time': sr.get('logout_time'),
                                    'is_active': sr.get('is_active', 0),
                                    'last_heartbeat': sr.get('last_heartbeat'),
                                }
                                # 把这个user_id加入查询列表
                                uid_val = sr.get('user_id')
                                if uid_val and int(uid_val) > 0 and int(uid_val) not in uids:
                                    uids.append(int(uid_val))
                    except Exception:
                        pass

                # 2. 查询用户详细信息
                if uids:
                    placeholders = ','.join(['?'] * len(uids))
                    urows = self.db.fetch_all(
                        f"SELECT user_id, username, nickname, user_type, level_id, score, total_stars, total_time, last_login_date "
                        f"FROM users WHERE user_id IN ({placeholders})", uids)
                    for ur in (urows or []):
                        user_info[ur['user_id']] = ur
                    # 批量查询每个用户最新的登录会话（user_sessions）
                    try:
                        srows = self.db.fetch_all(
                            f"SELECT s.user_id, s.login_time, s.logout_time, s.is_active, s.last_heartbeat "
                            f"FROM user_sessions s "
                            f"INNER JOIN (SELECT user_id, MAX(login_time) as max_login FROM user_sessions WHERE user_id IN ({placeholders}) GROUP BY user_id) latest "
                            f"ON s.user_id=latest.user_id AND s.login_time=latest.max_login", uids)
                        for sr in (srows or []):
                            uid = sr['user_id']
                            if uid in user_info:
                                user_info[uid]['_session_login_time'] = sr.get('login_time')
                                user_info[uid]['_session_logout_time'] = sr.get('logout_time')
                                user_info[uid]['_session_is_active'] = sr.get('is_active', 0)
                                user_info[uid]['_session_last_heartbeat'] = sr.get('last_heartbeat')
                    except Exception:
                        pass  # user_sessions 表不存在时忽略
                # 今日警告数据（按 APP 规格）：
                # 1) warning_reset 只认当天，范围 current_user_id IN (-1, uid)，不加 machine_id
                # 2) warning_notice 只按 uid 统计；累计 = created_at >= 今天0点 且严格大于基线
                # 3) 剩余次数取最近一条 warning_notice / warning_restore 的 warning_count
                today = datetime.datetime.now().strftime("%Y-%m-%d")
                today0 = today + " 00:00:00"
                warn_resets, warn_notices, reset_machines, warn_latest = [], [], set(), {}
                warn_ok = True
                try:
                    reset_rows = self.db.fetch_all(
                        "SELECT machine_id, current_user_id, created_at FROM monitor_events "
                        "WHERE event_type='warning_reset'") or []
                    for rr in reset_rows:
                        if rr.get('machine_id'):
                            reset_machines.add(rr['machine_id'])
                        if str(rr.get('created_at', ''))[:10] == today:
                            warn_resets.append(rr)
                    warn_notices = self.db.fetch_all(
                        "SELECT current_user_id, created_at, warning_count FROM monitor_events "
                        "WHERE event_type='warning_notice' AND substr(created_at,1,10)=?",
                        [today]) or []
                    latest_rows = self.db.fetch_all(
                        "SELECT current_user_id, warning_count FROM ("
                        "  SELECT current_user_id, warning_count,"
                        "         ROW_NUMBER() OVER (PARTITION BY current_user_id ORDER BY created_at DESC) AS rn"
                        "  FROM monitor_events"
                        "  WHERE event_type IN ('warning_notice','warning_restore')"
                        ") WHERE rn=1") or []
                    for lr in latest_rows:
                        try:
                            u = int(lr.get('current_user_id') or 0)
                            warn_latest[u] = int(lr.get('warning_count') or 0)
                        except (TypeError, ValueError):
                            continue
                except Exception:
                    warn_ok = False
                return (rows, user_info, machine_sessions, warn_resets, warn_notices,
                        reset_machines, warn_latest, warn_ok, None)
            except Exception as e:
                return None, {}, {}, [], [], set(), {}, False, str(e)

        (rows, user_info, machine_sessions, warn_resets, warn_notices,
         reset_machines, warn_latest, warn_ok, err) = await asyncio.to_thread(_query)
        self._loading_ring.visible = False
        try:
            if self._loading_ring.page is not None:
                self._loading_ring.update()
        except Exception:
            pass

        if err:
            self.snack(f"加载失败: {err}")
            return

        tiles = []
        now = datetime.datetime.now()
        for r in rows or []:
            mid = r.get('machine_id', '?')
            hostname = r.get('hostname', '?')
            status = r.get('status', 'unknown')
            smeta = STATUS_META.get(status, STATUS_META['unknown'])
            uid = r.get('current_user_id', 0) or 0
            uname = r.get('current_username') or ''
            uinfo = user_info.get(uid, {})  # 用户详细信息
            heartbeat = str(r.get('last_heartbeat', ''))[:19]
            last_active = str(r.get('last_active', ''))[:19]
            ip = r.get('ip_address', '') or '未知'
            battery = r.get('battery_pct')
            cpu = r.get('cpu_pct', 0)
            mem = r.get('mem_pct', 0)
            disk_free = r.get('disk_free_gb', 0)
            disk_total = r.get('disk_total_gb', 0)
            uptime_sec = r.get('uptime_seconds', 0) or 0
            fg_app = r.get('foreground_app', '') or ''
            os_ver = r.get('os_version', '') or ''
            autostart = r.get('autostart_enabled', 0)

            # 在线判断：心跳超过2分钟视为电脑离线
            is_online = False
            hb_age = 9999
            if heartbeat:
                try:
                    hb_time = datetime.datetime.strptime(heartbeat, '%Y-%m-%d %H:%M:%S')
                    hb_age = (now - hb_time).total_seconds()
                    is_online = hb_age < 120  # 2分钟内有心跳=电脑在线
                except Exception:
                    pass
            online_color = '#43A047' if is_online else '#9E9E9E'
            online_text = '电脑在线' if is_online else (
                f'电脑离线({int(hb_age//60)}分前)' if heartbeat else '电脑离线(无心跳)')

            # 登录状态判断：优先用uid，uid=0时通过machine_id查找活跃会话
            sess_hb = uinfo.get('_session_last_heartbeat')
            sess_logout = uinfo.get('_session_logout_time')
            sess_active = uinfo.get('_session_is_active')

            # uid=0时，通过machine_id查找活跃会话（桌面端未上报current_user_id的情况）
            if uid == 0 and mid in machine_sessions:
                ms = machine_sessions[mid]
                ms_uid = ms.get('user_id')
                if ms_uid and int(ms_uid) > 0:
                    ms_uid = int(ms_uid)
                    # 检查该会话心跳是否在2分钟内
                    ms_hb = ms.get('last_heartbeat')
                    if ms_hb:
                        try:
                            hb_dt = datetime.datetime.strptime(str(ms_hb)[:19], '%Y-%m-%d %H:%M:%S')
                            if (now - hb_dt).total_seconds() < 120:
                                uid = ms_uid
                                uinfo = user_info.get(uid, {})
                                sess_hb = ms_hb
                                sess_logout = ms.get('logout_time')
                                sess_active = ms.get('is_active', 0)
                        except Exception:
                            pass

            if uid > 0:
                # 有user_id，检查session是否明确已退出（is_active=0且有logout_time）
                if sess_active is not None and int(sess_active) == 0 and sess_logout:
                    is_logged_in = False
                else:
                    is_logged_in = True
            else:
                is_logged_in = False
            # 心跳活跃状态（用于显示"活跃中"还是"后台"，不影响登录判断）
            is_active_now = False
            if is_logged_in and sess_hb:
                try:
                    hb_dt = datetime.datetime.strptime(str(sess_hb)[:19], '%Y-%m-%d %H:%M:%S')
                    is_active_now = (now - hb_dt).total_seconds() < 120
                except Exception:
                    pass
            # 优先用users表的用户名和昵称
            db_username = uinfo.get('username') or uname or f"用户{uid}"
            if not is_online:
                # 电脑离线：watchdog没运行，不判断登录状态
                login_label = '电脑离线'
                login_color = '#9E9E9E'
                login_icon = ft.Icons.OFFLINE_BOLT
            elif is_logged_in:
                # 电脑在线 + 已登录学习程序（显示用户名+昵称）
                nickname = uinfo.get('nickname') or ''
                display_name = f"{db_username}({nickname})" if nickname else db_username
                if is_active_now:
                    login_label = f"学习中: {display_name}"
                    login_color = '#43A047'
                    login_icon = ft.Icons.SCHOOL
                else:
                    login_label = f"后台: {display_name}"
                    login_color = '#FB8C00'
                    login_icon = ft.Icons.BACKGROUND_DOT
            elif status in ('locked', 'login_screen'):
                # 电脑在线 + 锁屏/登录页（蓝色，区别于离线的灰色）
                login_label = '锁屏中' if status == 'locked' else '登录页'
                login_color = '#1565C0'
                login_icon = ft.Icons.LOCK if status == 'locked' else ft.Icons.PERSON
            else:
                # 电脑在线 + 未登录学习程序（登录离线）
                login_label = '电脑在线·未登录学习程序'
                login_color = '#FB8C00'
                login_icon = ft.Icons.COMPUTER

            # === 今日警告计数（跟 reset_warning 基线走） ===
            # 起点 = 当天、影响该 uid（-1 或 uid）的最近一条 warning_reset.created_at
            today0_str = now.strftime("%Y-%m-%d 00:00:00")
            warn_count, warn_base = warn_stats(uid, warn_resets, warn_notices, today0_str)
            warn_left = warn_latest.get(int(uid or 0)) if warn_ok else None
            if not warn_ok:
                warn_base_text = "无记录"
            elif warn_base:
                warn_base_text = f"{warn_base[11:19]}（已重置）"
            else:
                warn_base_text = "00:00:00（今日未重置）"

            # 电量颜色（台式机/无电池上报 0%，不能当成"电量耗尽"标红）
            charging = r.get('battery_charging', 0) or 0
            try:
                bat_val = None if battery is None else int(float(battery))
            except (TypeError, ValueError):
                bat_val = None
            has_battery = bat_val is not None and not (bat_val <= 0 and not charging)
            if not has_battery:
                bat_color = '#90A4AE'
                bat_icon = ft.Icons.POWER
            elif bat_val <= 20:
                bat_color = '#E53935'
                bat_icon = ft.Icons.BATTERY_ALERT
            elif bat_val <= 50:
                bat_color = '#FB8C00'
                bat_icon = ft.Icons.BATTERY_FULL
            else:
                bat_color = '#43A047'
                bat_icon = ft.Icons.BATTERY_FULL

            # 开机时长格式化
            uptime_str = self._fmt_duration(uptime_sec)
            # 本次登录学习后的时长（优先用 user_sessions.login_time，回退到 users.last_login_date）
            if uid > 0 and is_logged_in:
                sess_login = uinfo.get('_session_login_time')
                if sess_login:
                    try:
                        lt = datetime.datetime.strptime(str(sess_login)[:19], '%Y-%m-%d %H:%M:%S')
                        login_sec = int((now - lt).total_seconds())
                        login_str = self._fmt_duration(login_sec) if login_sec > 0 else "刚登录"
                    except Exception:
                        login_str = "未知"
                else:
                    last_login = uinfo.get('last_login_date', '') or ''
                    if last_login:
                        try:
                            lt = datetime.datetime.strptime(str(last_login)[:19], '%Y-%m-%d %H:%M:%S')
                            login_sec = int((now - lt).total_seconds())
                            login_str = self._fmt_duration(login_sec) if login_sec > 0 else "刚登录"
                        except Exception:
                            login_str = "未知"
                    else:
                        login_str = "未知"
            elif uid > 0 and not is_logged_in:
                login_str = "已退出"
            else:
                login_str = "未登录"

            # 磁盘使用率
            disk_pct = 0
            if disk_total and disk_total > 0:
                disk_pct = round((1 - disk_free / disk_total) * 100, 1)

            # 其他字段
            screen_on = r.get('screen_on', 1)
            screen_str = '亮屏' if screen_on else '息屏'
            charging = r.get('battery_charging', 0)
            charging_str = '充电中' if charging else '未充电'
            version = r.get('version', '') or '未知'
            group_name = r.get('group_name', '') or '默认'
            created_at = str(r.get('created_at', ''))[:19] or '未知'
            last_shutdown = str(r.get('last_shutdown', ''))[:19] or '无'
            net_type = r.get('network_type', '') or '未知'

            tile = ft.Container(
                content=ft.Column([
                    # === 顶部：主机名 + 状态 + 在线 + 电量 ===
                    ft.Row([
                        ft.Container(
                            content=ft.Icon(ft.Icons.COMPUTER, size=20, color=ft.Colors.WHITE),
                            width=32, height=32, border_radius=8,
                            bgcolor=smeta['color'], alignment=ft.alignment.center),
                        ft.Column([
                            ft.Text(hostname, size=15, weight=ft.FontWeight.W_800, color='#263238'),
                            ft.Row([
                                ft.Container(
                                    content=ft.Text(smeta['name'], size=8, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD),
                                    bgcolor=smeta['color'], border_radius=2,
                                    padding=ft.padding.symmetric(horizontal=4, vertical=0.5)),
                                ft.Container(width=4),
                                ft.Container(
                                    content=ft.Row([
                                        ft.Container(width=5, height=5, bgcolor=online_color, border_radius=3),
                                        ft.Text(online_text, size=9, color=online_color, weight=ft.FontWeight.W_600),
                                    ], spacing=3),
                                    padding=ft.padding.symmetric(horizontal=5, vertical=1),
                                    bgcolor=ft.Colors.with_opacity(0.08, online_color), border_radius=8),
                                # 今日已重置时，标题旁直接标出计数起点
                                *([ft.Container(width=4),
                                   ft.Container(
                                       content=ft.Row([
                                           ft.Icon(ft.Icons.AUTORENEW, size=8, color='#EF6C00'),
                                           ft.Text(f"起点 {warn_base[11:16]}", size=8, color='#EF6C00',
                                                   weight=ft.FontWeight.W_600),
                                       ], spacing=2),
                                       padding=ft.padding.symmetric(horizontal=4, vertical=1),
                                       bgcolor=ft.Colors.with_opacity(0.10, '#EF6C00'),
                                       border_radius=8)]
                                  if warn_base else []),
                            ], spacing=0),
                        ], spacing=1, tight=True),
                        ft.Container(expand=True),
                        # 电量大图标 + 充电状态
                        ft.Column([
                            ft.Row([
                                ft.Icon(bat_icon, size=20, color=bat_color),
                                ft.Icon(ft.Icons.BOLT, size=10, color='#FFC107') if charging else ft.Container(width=10),
                            ], spacing=1),
                            ft.Text(f"{bat_val}%" if has_battery else "外接电源", size=10,
                                    color=bat_color, weight=ft.FontWeight.W_700),
                        ], spacing=0, alignment=ft.MainAxisAlignment.CENTER,
                          horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                    ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    # === 分隔线 ===
                    ft.Container(height=0.5, bgcolor=ft.Colors.GREY_200),
                    # === 登录状态 + IP ===
                    ft.Row([
                        ft.Icon(login_icon, size=13, color=login_color),
                        ft.Container(
                            content=ft.Text(login_label, size=10, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD),
                            bgcolor=login_color, border_radius=3,
                            padding=ft.padding.symmetric(horizontal=6, vertical=2)),
                        ft.Container(width=6),
                        ft.Icon(ft.Icons.LOCATION_ON, size=12, color='#78909C'),
                        ft.Text(ip, size=11, color='#455A64'),
                        ft.Container(expand=True),
                        ft.Container(
                            content=ft.Row([
                                ft.Icon(ft.Icons.NOTIFICATIONS_ACTIVE, size=10,
                                        color='#EF6C00' if (warn_ok and warn_count) else '#9E9E9E'),
                                ft.Text(f"今日警告 {warn_count}" if warn_ok else "今日警告 无记录", size=9,
                                        color='#EF6C00' if (warn_ok and warn_count) else '#9E9E9E',
                                        weight=ft.FontWeight.W_700),
                            ], spacing=2),
                            tooltip="按 warning_notice 逐条统计（current_user_id 口径，监控端不按机器过滤）："
                                    "起点之后（严格大于基线）的警告条数",
                            padding=ft.padding.symmetric(horizontal=5, vertical=1),
                            bgcolor=ft.Colors.with_opacity(0.10, '#EF6C00' if (warn_ok and warn_count) else '#9E9E9E'),
                            border_radius=8),
                    ], spacing=3, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    # === 系统指标条 ===
                    ft.Row([
                        self._metric_bar('CPU', cpu, '#1565C0'),
                        self._metric_bar('内存', mem, '#8E24AA'),
                        self._metric_bar('磁盘', disk_pct, '#00838F'),
                    ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    # === 详细信息网格（全部字段，3列x多行） ===
                    ft.Container(
                        content=ft.Column([
                            # 第1行：时长类
                            ft.Row([
                                self._info_item(ft.Icons.SCHEDULE, '开机', uptime_str, '#1565C0'),
                                self._info_item(ft.Icons.LOGIN, '本次登录', login_str, '#43A047'),
                                self._info_item(ft.Icons.SCREEN_LOCK_PORTRAIT, '屏幕', screen_str, '#7B1FA2'),
                            ], spacing=4),
                            # 第2行：系统类
                            ft.Row([
                                self._info_item(ft.Icons.SYSTEM_UPDATE, '系统', os_ver or '未知', '#757575'),
                                self._info_item(ft.Icons.WIFI, '网络', net_type, '#757575'),
                                self._info_item(ft.Icons.STORAGE, 'C盘', f'{disk_free}/{disk_total}GB', '#00838F'),
                            ], spacing=4),
                            # 第3行：配置类
                            ft.Row([
                                self._info_item(ft.Icons.AUTORENEW, '自启', '已启用' if autostart else '未启用', '#43A047' if autostart else '#9E9E9E'),
                                self._info_item(ft.Icons.BOLT, '充电', charging_str, '#FFC107' if charging else '#9E9E9E'),
                                self._info_item(ft.Icons.GROUP, '分组', group_name, '#5C6BC0'),
                            ], spacing=4),
                            # 第4行：版本与用户
                            ft.Row([
                                self._info_item(ft.Icons.BUILD, '版本', version, '#757575'),
                                self._info_item(ft.Icons.PERSON, '用户ID', str(uid) if uid > 0 else '-', '#1565C0'),
                                self._info_item(ft.Icons.PERSON_OUTLINE, '用户名', db_username if uid > 0 else '未登录', '#1565C0'),
                            ], spacing=4),
                        ], spacing=3, tight=True),
                        padding=ft.padding.symmetric(horizontal=8, vertical=6),
                        bgcolor=ft.Colors.GREY_50, border_radius=6),
                    # === 时间信息（纵向排列，美化） ===
                    ft.Container(
                        content=ft.Column([
                            ft.Container(
                                content=ft.Row([
                                    ft.Container(
                                        content=ft.Icon(ft.Icons.ACCESS_TIME, size=14, color=ft.Colors.WHITE),
                                        width=26, height=26, border_radius=13,
                                        bgcolor='#78909C', alignment=ft.alignment.center),
                                    ft.Text("最后活跃", size=10, color='#78909C', weight=ft.FontWeight.W_500, width=58),
                                    ft.Container(width=1, height=16, bgcolor=ft.Colors.GREY_300),
                                    ft.Text(last_active or '无', size=12, color='#263238', weight=ft.FontWeight.W_700),
                                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                                padding=ft.padding.symmetric(horizontal=6, vertical=4),
                                bgcolor=ft.Colors.with_opacity(0.02, '#000000'), border_radius=6),
                            ft.Container(
                                content=ft.Row([
                                    ft.Container(
                                        content=ft.Icon(ft.Icons.FAVORITE, size=14, color=ft.Colors.WHITE),
                                        width=26, height=26, border_radius=13,
                                        bgcolor='#EF5350', alignment=ft.alignment.center),
                                    ft.Text("心跳时间", size=10, color='#78909C', weight=ft.FontWeight.W_500, width=58),
                                    ft.Container(width=1, height=16, bgcolor=ft.Colors.GREY_300),
                                    ft.Text(heartbeat or '无', size=12, color='#263238', weight=ft.FontWeight.W_700),
                                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                                padding=ft.padding.symmetric(horizontal=6, vertical=4),
                                border_radius=6),
                            ft.Container(
                                content=ft.Row([
                                    ft.Container(
                                        content=ft.Icon(ft.Icons.POWER_SETTINGS_NEW, size=14, color=ft.Colors.WHITE),
                                        width=26, height=26, border_radius=13,
                                        bgcolor='#757575', alignment=ft.alignment.center),
                                    ft.Text("最后关机", size=10, color='#78909C', weight=ft.FontWeight.W_500, width=58),
                                    ft.Container(width=1, height=16, bgcolor=ft.Colors.GREY_300),
                                    ft.Text(last_shutdown or '无', size=12, color='#263238', weight=ft.FontWeight.W_700),
                                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                                padding=ft.padding.symmetric(horizontal=6, vertical=4),
                                bgcolor=ft.Colors.with_opacity(0.02, '#000000'), border_radius=6),
                            # === 计数起点（重置后从这里重新计数） ===
                            ft.Container(
                                content=ft.Row([
                                    ft.Container(
                                        content=ft.Icon(ft.Icons.AUTORENEW, size=14, color=ft.Colors.WHITE),
                                        width=26, height=26, border_radius=13,
                                        bgcolor='#FB8C00' if warn_base else '#78909C',
                                        alignment=ft.alignment.center),
                                    ft.Text("计数起点", size=10, color='#78909C',
                                            weight=ft.FontWeight.W_500, width=58),
                                    ft.Container(width=1, height=16, bgcolor=ft.Colors.GREY_300),
                                    ft.Text(warn_base_text,
                                        size=12, color='#263238', weight=ft.FontWeight.W_700),
                                    ft.Container(expand=True),
                                    *([ft.Container(
                                        content=ft.Row([
                                            ft.Icon(ft.Icons.NOTIFICATIONS_ACTIVE, size=9, color='#F9A825'),
                                            ft.Text(f"剩余 {warn_left}", size=9, color='#F9A825',
                                                    weight=ft.FontWeight.W_700),
                                        ], spacing=2),
                                        tooltip="最近一条 warning_notice / warning_restore 里的 warning_count，不用 15 减累计算",
                                        padding=ft.padding.symmetric(horizontal=5, vertical=1),
                                        bgcolor=ft.Colors.with_opacity(0.10, '#F9A825'),
                                        border_radius=6)] if warn_left is not None else []),
                                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                                padding=ft.padding.symmetric(horizontal=6, vertical=4),
                                border_radius=6),
                        ], spacing=3, tight=True),
                        padding=ft.padding.symmetric(horizontal=8, vertical=8),
                        bgcolor=ft.Colors.with_opacity(0.02, '#1565C0'),
                        border_radius=10,
                        margin=ft.margin.only(top=4),
                    ),
                    # === 前台应用（如果有） ===
                    *([ft.Container(
                        content=ft.Row([
                            ft.Icon(ft.Icons.OPEN_IN_NEW, size=12, color='#FF9800'),
                            ft.Text("前台:", size=10, color='#FB8C00', weight=ft.FontWeight.W_600),
                            ft.Text(fg_app[:50], size=10, color='#455A64',
                                    overflow=ft.TextOverflow.ELLIPSIS, expand=True),
                        ], spacing=4, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                        padding=ft.padding.symmetric(horizontal=8, vertical=4),
                        bgcolor=ft.Colors.with_opacity(0.06, '#FF9800'), border_radius=6,
                    )] if fg_app else []),
                    # === 底部：机器ID ===
                    ft.Row([
                        ft.Icon(ft.Icons.FINGERPRINT, size=8, color='#B0BEC5'),
                        ft.Text(f"机器ID: {mid[:28]}", size=8, color='#B0BEC5'),
                    ], spacing=3, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ], spacing=6, tight=True),
                padding=ft.padding.symmetric(horizontal=14, vertical=12),
                bgcolor=ft.Colors.WHITE, border_radius=12,
                margin=ft.margin.only(bottom=6),
                shadow=ft.BoxShadow(blur_radius=6, color="#15000000", offset=ft.Offset(0, 2)),
                border=ft.border.all(1, ft.Colors.with_opacity(0.08, smeta['color'])),
            )
            tiles.append(tile)

        if not tiles:
            tiles.append(self._empty("暂无机器上报数据\n桌面端 watchdog_service 运行后自动上报"))

        self._list_view.controls = tiles
        self.page.update()

    def _metric_bar(self, label, pct, color):
        """指标进度条（填充长度与百分比精确对应）"""
        pct = max(0, min(100, float(pct or 0)))
        fill = int(round(pct))
        return ft.Container(
            content=ft.Column([
                ft.Row([
                    ft.Text(label, size=10, color='#78909C', weight=ft.FontWeight.W_600),
                    ft.Container(expand=True),
                    ft.Text(f"{pct:.0f}%", size=11, color='#263238', weight=ft.FontWeight.W_800),
                ], spacing=0),
                ft.Row([
                    ft.Container(expand=fill, height=7, bgcolor=color, border_radius=3),
                    ft.Container(expand=max(1, 100 - fill), height=7,
                                 bgcolor=ft.Colors.GREY_200, border_radius=3),
                ], spacing=0),
            ], spacing=3, tight=True),
            expand=1, padding=ft.padding.symmetric(horizontal=2))

    @staticmethod
    def _info_item(icon, label, value, color):
        """详细信息项：图标 + 标签 + 值（完全显示，不省略）"""
        return ft.Container(
            content=ft.Row([
                ft.Icon(icon, size=12, color=color),
                ft.Text(f"{label}:", size=9, color='#90A4AE'),
                ft.Text(str(value), size=10, color='#455A64', weight=ft.FontWeight.W_600,
                        no_wrap=False),
            ], spacing=2, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            expand=True)

    @staticmethod
    def _fmt_duration(seconds):
        """秒数转可读时长"""
        seconds = int(seconds or 0)
        if seconds <= 0:
            return '0分'
        h = seconds // 3600
        m = (seconds % 3600) // 60
        if h > 0:
            return f"{h}时{m}分"
        return f"{m}分"
