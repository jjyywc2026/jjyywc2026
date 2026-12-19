# pages/admin/guoxue_config.py
import flet as ft
import asyncio
from pages.admin.base import AdminBaseTab

LEVEL_OPTIONS = ["小学", "初中", "高中"]
CATEGORY_OPTIONS = ["中国地理", "传统文化", "历史典故", "名著与常识",
                    "诗词曲赋", "经典蒙学", "文言文基础", "文学常识"]


class GuoxueConfigTab(AdminBaseTab):
    """国学测试配置管理（独立模块）"""

    def __init__(self, page):
        super().__init__(page)
        self._list_view = None
        self._cat_opts = []
        self._user_opts = ['0:全部用户']

    def build(self):
        self._list_view = ft.ListView(spacing=2, expand=True)
        return ft.Column([
            ft.Row([
                ft.Text("国学测试配置", size=14, weight=ft.FontWeight.W_600,
                        color=ft.Colors.DEEP_ORANGE_800, expand=True),
                self._action_button("添加配置", ft.Icons.ADD, self._add_config,
                                    ft.Colors.DEEP_ORANGE_600),
            ]),
            self._list_view,
        ], spacing=6, expand=True)

    async def load_data(self):
        await self._reload()

    async def _reload(self):
        await asyncio.sleep(0.05)

        def _query():
            try:
                configs = self.db.fetch_all(
                    "SELECT tc.*, u.username FROM test_config tc "
                    "LEFT JOIN users u ON tc.user_id=u.user_id ORDER BY tc.user_id, tc.id")
                cats = self.db.fetch_all(
                    "SELECT DISTINCT category FROM questions WHERE category IS NOT NULL ORDER BY category")
                users = self.db.fetch_all(
                    "SELECT user_id, username FROM users ORDER BY user_id")
                return configs, cats, users, None
            except Exception as e:
                return None, [], [], str(e)

        configs, cats, users, err = await asyncio.to_thread(_query)
        if err:
            self.snack(f"加载失败: {err}")
            return
        self._cat_opts = [c['category'] for c in (cats or []) if c.get('category')]
        # 用户下拉：全部用户 + 用户表里的每个账号（原来只填了「全部用户」，导致添加/编辑时选不到人）
        self._user_opts = ['0:全部用户']
        for u in (users or []):
            uid = int(u.get('user_id') or 0)
            if uid <= 0:
                continue
            name = str(u.get('username') or '').strip() or f'用户{uid}'
            self._user_opts.append(f'{uid}:{name}')

        # 按用户分组
        groups = {}
        for cfg in configs or []:
            uid = cfg.get('user_id', 0)
            uname = cfg.get('username') or ('全部用户' if uid == 0 else f'用户{uid}')
            if uid == 0:
                uname = '全部用户（桌面端不读取，请改到具体用户）'
            key = (uid, uname)
            if key not in groups:
                groups[key] = []
            groups[key].append(cfg)

        tiles = []
        for (uid, uname), cfgs in groups.items():
            # 分组标题（可点击折叠）
            group_items = ft.Column(spacing=2, tight=True)
            for cfg in cfgs:
                group_items.controls.append(self._list_tile(
                    ft.Icon(ft.Icons.ASSESSMENT, size=16, color=ft.Colors.DEEP_ORANGE_600),
                    ft.Text(f"{cfg.get('category','?')} · {cfg.get('level','?')}", size=12,
                            weight=ft.FontWeight.W_600),
                    ft.Text(f"{cfg.get('question_count',0)}题", size=10, color=ft.Colors.GREY_500),
                    trailing=ft.IconButton(ft.Icons.DELETE, icon_size=14, icon_color=ft.Colors.RED_400,
                                           on_click=lambda e, c=cfg: self._delete_config(c)),
                    on_click=lambda e, c=cfg: self._edit_config(c),
                ))
            group_items.visible = True

            def _toggle(e, gi=group_items):
                gi.visible = not gi.visible
                e.control.icon = ft.Icons.EXPAND_LESS if gi.visible else ft.Icons.EXPAND_MORE
                self.page.update()

            header = ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.PERSON, size=16, color=ft.Colors.DEEP_ORANGE_700),
                    ft.Text(f"{uname}", size=13, weight=ft.FontWeight.BOLD,
                            color=ft.Colors.DEEP_ORANGE_800),
                    ft.Container(
                        content=ft.Text(f"{len(cfgs)}项", size=10, color=ft.Colors.WHITE),
                        bgcolor=ft.Colors.DEEP_ORANGE_400, border_radius=8,
                        padding=ft.padding.symmetric(horizontal=6, vertical=1),
                    ),
                    ft.Container(expand=True),
                    ft.IconButton(ft.Icons.EXPAND_LESS, icon_size=18,
                                  icon_color=ft.Colors.DEEP_ORANGE_500,
                                  on_click=lambda e, gi=group_items: _toggle(e, gi)),
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=ft.Colors.DEEP_ORANGE_50,
                border_radius=6,
                padding=ft.padding.symmetric(horizontal=8, vertical=4),
                margin=ft.margin.only(top=4, bottom=2),
            )
            tiles.append(header)
            tiles.append(group_items)

        if not tiles:
            tiles.append(self._empty("暂无测试配置，点击右上角添加"))
        self._list_view.controls = tiles
        self.page.update()

    def _fmt_user_opt(self, uid):
        """将用户ID格式化为下拉选项字符串 ID:用户名"""
        uid = int(uid or 0)
        if uid == 0:
            return "0:全部用户"
        for u in (self._user_opts or []):
            if u.startswith(f"{uid}:"):
                return u
        return f"{uid}:用户{uid}"

    def _user_options(self, current_uid=None):
        """用户下拉选项。

        桌面端 home_page_chinese_culture.py 是按 `WHERE user_id = ?` 精确取配置的，
        没有任何「全部用户(0)」回落逻辑，所以 0 只是历史脏数据，不能当可选项提供给管理员。
        只有编辑历史 0 行时才把它放进选项，避免下拉值失效显示空白。
        """
        uid = int(current_uid or 0)
        if uid > 0:
            opts = [o for o in (self._user_opts or []) if not o.startswith("0:")]
            if not opts:
                opts = ["请选择用户"]
        else:
            opts = list(self._user_opts or [])
            if "0:全部用户" not in opts:
                opts.insert(0, "0:全部用户")
        if uid > 0 and not any(o.startswith(f"{uid}:") for o in opts):
            opts.append(self._fmt_user_opt(uid))
        return opts

    def _add_config(self, e=None):
        self._open_config_form(None)

    def _edit_config(self, cfg):
        self._open_config_form(cfg)

    def _open_config_form(self, cfg):
        is_edit = cfg is not None
        cat_opts = self._cat_opts or CATEGORY_OPTIONS
        current_uid = int(cfg.get('user_id') or 0) if is_edit else 0

        fields = [
            ("用户", "user_id", self._fmt_user_opt(current_uid),
             self._user_options(current_uid)),
            ("分类", "category", cfg.get('category', '') if is_edit else "", cat_opts),
            ("等级", "level", cfg.get('level', '小学') if is_edit else "小学", LEVEL_OPTIONS),
            ("题目数量", "question_count", cfg.get('question_count', 5) if is_edit else 5, "number"),
        ]

        def on_submit(data):
            try:
                uid_str = str(data['user_id'] or '')
                try:
                    uid = int(uid_str.split(':', 1)[0]) if ':' in uid_str else int(uid_str)
                except ValueError:
                    uid = 0
                if uid <= 0:
                    self.snack("请选择具体用户：桌面端按用户ID精确读取配置，「全部用户」不会生效")
                    return
                cat = (data['category'] or '').strip()
                level = data['level']
                try:
                    qcnt = int(data['question_count'] or 0)
                except (TypeError, ValueError):
                    qcnt = 0
                if not cat:
                    self.snack("请选择或输入分类")
                    return
                if qcnt <= 0:
                    self.snack("题目数量必须大于 0")
                    return
                # 同一用户 + 分类 + 等级只能有一条，否则桌面端会把同一组题重复取两遍
                dup_sql = ("SELECT id FROM test_config WHERE user_id=? AND category=? AND level=?"
                           + (" AND id<>?" if is_edit else ""))
                dup_args = [uid, cat, level] + ([cfg['id']] if is_edit else [])
                dup = self.db.fetch_one(dup_sql, dup_args)
                if dup:
                    self.snack(f"该用户在「{cat} / {level}」已有配置，请直接编辑那一条")
                    return
                if is_edit:
                    self.db.execute(
                        "UPDATE test_config SET user_id=?, category=?, level=?, question_count=? WHERE id=?",
                        [uid, cat, level, qcnt, cfg['id']])
                    before = {k: cfg.get(k) for k in ['user_id','category','level','question_count']}
                    after = {'user_id': uid, 'category': cat, 'level': level, 'question_count': qcnt}
                    self._log_operation("edit_test_config", "test_config", target_id=cfg['id'],
                                        details=f"分类:{cat},级别:{level},题数:{qcnt}",
                                        before_state=before, after_state=after)
                else:
                    self.db.execute(
                        "INSERT INTO test_config (user_id, category, level, question_count) VALUES (?,?,?,?)",
                        [uid, cat, level, qcnt])
                    after = {'user_id': uid, 'category': cat, 'level': level, 'question_count': qcnt}
                    self._log_operation("add_test_config", "test_config",
                                        details=f"用户:{uid},分类:{cat},级别:{level},题数:{qcnt}",
                                        after_state=after)
                self.snack("已保存")
                self.page.run_task(self._reload)
            except Exception as ex:
                self.snack(f"保存失败: {ex}")

        self.form_dialog("编辑配置" if is_edit else "添加配置", fields, on_submit)

    def _delete_config(self, cfg):
        desc = f"{cfg.get('category','?')}/{cfg.get('level','?')}"
        self.confirm_and_run("删除配置", f"确定删除测试配置「{desc}」吗？",
                             self._do_delete_config, cfg['id'],
                             success_msg="已删除", loading_msg="删除中...")

    async def _do_delete_config(self, cfg_id):
        await asyncio.to_thread(
            self.db.execute, "DELETE FROM test_config WHERE id=?", [cfg_id])
        self._log_operation("delete_test_config", "test_config", target_id=cfg_id)
        await self._reload()
