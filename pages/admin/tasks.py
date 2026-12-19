# pages/admin/tasks.py
import datetime
import json

import flet as ft

from .base import AdminBaseTab
from metric_catalog import (
    METRIC_GROUPS,
    METRIC_SPECS,
    metric_keys_for_subject,
    min_total_label,
)
import task_rules

# 重置规则 → 任务类型显示名
RESET_RULE_NAMES = {"daily": "每日", "weekly": "每周", "monthly": "每月", "none": "长期"}
CATEGORY_NAMES = {"english": "英语", "chinese": "辞海", "guoxue": "国学"}

# 奖励类型：入库必须是这 5 个英文值，界面显示中文
REWARD_TYPE_NAMES = {
    "none": "不发奖励",
    "score": "学豆（积分）",
    "star": "学星",
    "item": "物品",
    "gift_pack": "礼包",
}

# 兼容旧数据/导入别名：学豆、积分、学星、道具、礼包等统一收敛
_REWARD_ALIASES = {
    "": "none",
    "none": "none",
    "no": "none",
    "nothing": "none",
    "不发": "none",
    "无": "none",
    "score": "score",
    "points": "score",
    "point": "score",
    "积分": "score",
    "学豆": "score",
    "学豆（积分）": "score",
    "score_card": "score",
    "star": "star",
    "stars": "star",
    "学星": "star",
    "item": "item",
    "items": "item",
    "goods": "item",
    "道具": "item",
    "物品": "item",
    "card": "item",
    "gift": "gift_pack",
    "giftpack": "gift_pack",
    "gift_pack": "gift_pack",
    "礼包": "gift_pack",
    "gift_pack_item": "gift_pack",
}


def normalize_reward_type(raw_type, reward_item_id=None):
    """把旧类型/中文别名收敛成 5 个标准值。

    旧数据兼容只做一条：reward_item_id > 0 且类型为空、star、score 时，
    一律当 item 处理。这样旧周任务「star + 道具」不会显示成学星。
    """
    raw = str(raw_type or "").strip().lower()
    try:
        item_id = int(reward_item_id or 0)
    except (TypeError, ValueError):
        item_id = 0

    if item_id > 0 and raw in ("", "star", "score"):
        return "item"

    mapped = _REWARD_ALIASES.get(raw)
    if mapped:
        return mapped

    # 未知类型：带道具就当物品，不带道具就不发
    return "item" if item_id > 0 else "none"


def reward_configured(reward_type, reward_item_id=None, reward_value=0):
    """判断这条任务是否真的配了奖励，和桌面引擎口径一致。"""
    rtype = normalize_reward_type(reward_type, reward_item_id)
    try:
        value = int(reward_value or 0)
    except (TypeError, ValueError):
        value = 0
    try:
        item_id = int(reward_item_id or 0)
    except (TypeError, ValueError):
        item_id = 0

    if rtype in ("score", "star"):
        return value > 0
    if rtype in ("item", "gift_pack"):
        return item_id > 0 and value > 0
    return False


def reward_display(row, items_map=None):
    """列表/消息里的奖励文案。旧数据先归一化，再按类型显示。"""
    items_map = items_map or {}
    rtype = normalize_reward_type(row.get("reward_type"), row.get("reward_item_id"))
    try:
        value = int(row.get("reward_value") or 0)
    except (TypeError, ValueError):
        value = 0

    if rtype == "none":
        return "无"
    if rtype == "score":
        return f"学豆（积分）×{value}"
    if rtype == "star":
        return f"学星×{value}"

    try:
        item_id = int(row.get("reward_item_id") or 0)
    except (TypeError, ValueError):
        item_id = 0
    item = items_map.get(item_id) if item_id else None
    item_name = (item or {}).get("name") or (f"道具{item_id}" if item_id else "未选择道具")
    prefix = "礼包" if rtype == "gift_pack" else "物品"
    return f"{prefix}：{item_name}×{value}"


def metric_option_text(metric):
    """下拉选项统一为「名称 · 单位」。"""
    spec = METRIC_SPECS.get(str(metric or "")) or {}
    label = spec.get("label") or str(metric or "未设置")
    unit = spec.get("unit") or ""
    return f"{label} · {unit}" if unit else label


def build_metric_options(subject, keep=None, allow_outside=False):
    """按学科生成分组下拉选项，并返回最终选中的口径。

    分组标题用 disabled=True，Flet 会跳过它，不能当口径选。
    allow_outside=True 时，旧任务的口径即使不属于当前学科也保留一项。
    """
    pool = metric_keys_for_subject(subject) or ["pass_rounds"]
    current = keep if keep is not None else "pass_rounds"
    options = []
    for group in METRIC_GROUPS:
        keys = [k for k in group.get("metrics", []) if k in pool]
        if not keys:
            continue
        options.append(ft.dropdown.Option(
            key=f"__group__{group['key']}",
            text=f"—— {group['label']} ——",
            disabled=True,
        ))
        for key in keys:
            options.append(ft.dropdown.Option(key=key, text=metric_option_text(key)))

    if current not in pool:
        if allow_outside:
            options.append(ft.dropdown.Option(
                key="__group__current",
                text="—— 当前任务口径（保留） ——",
                disabled=True,
            ))
            options.append(ft.dropdown.Option(
                key=current, text=metric_option_text(current)))
        else:
            current = pool[0]
    return options, current


def _fmt_num(value):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(num)) if num.is_integer() else str(num)


def condition_domain(metric):
    """口径属于哪个域；域表和可携带规则与桌面 task_rules 保持一致。"""
    spec = METRIC_SPECS.get(str(metric or "")) or {}
    if not spec:
        return ""
    if spec.get("kind") == "round":
        return "english_round"
    if str(metric or "") == "modes_covered":
        # 模式覆盖数查 play_history.difficulty_type，和局数一样三科通用
        return "english_round"
    return {
        "english": "english_answer",
        "chinese": "cihai",
        "guoxue": "guoxue",
    }.get(str(spec.get("subject") or "any"), "global")


def condition_metric_keys(subject):
    """附加条件可选口径：本学科口径 + 三科通用的局数/活跃天数。

    主指标下拉仍按学科收窄；附加条件允许辞海/国学挂 play_history 的局数条件，
    这是 task_rules 里 PORTABLE_DOMAINS 的规则。
    """
    subject = str(subject or "").strip().lower()
    if subject == "english":
        return list(metric_keys_for_subject("english"))
    own = [k for k in metric_keys_for_subject(subject)
           if condition_domain(k) not in ("english_round", "global")]
    portable_round = [k for k, spec in METRIC_SPECS.items()
                      if condition_domain(k) == "english_round"]
    global_keys = [k for k, spec in METRIC_SPECS.items()
                   if condition_domain(k) == "global"]
    out = []
    for key in own + portable_round + global_keys:
        if key not in out:
            out.append(key)
    return out


def condition_option_text(metric):
    return metric_option_text(metric)


def condition_summary(row, limit=2):
    """列表页口径列的条件摘要；超过 limit 条截断。"""
    conds = task_rules.normalize_conditions((row or {}).get("conditions"))
    if not conds:
        return ""
    parts = [task_rules.describe_conditions([c]) for c in conds]
    if len(parts) > limit:
        return " 且 ".join(parts[:limit]) + f" 等{len(parts)}条"
    return " 且 ".join(parts)


def condition_default_params(metric):
    spec = METRIC_SPECS.get(str(metric or "")) or {}
    return {p.get("key"): p.get("default") for p in spec.get("params", [])}


def _sample_label(metric):
    if metric in ("cihai_pass", "cihai_total"):
        return "辞海句数"
    if metric in ("guoxue_correct", "guoxue_total"):
        return "国学题数"
    return "答题总数"


def _rate_denominator(metric):
    return {
        "clean_rate": "无卡作答数",
        "clue_accuracy": "用卡作答数",
    }.get(metric, "答题总数")


def metric_description(metric, target_count, min_total=0, period="daily",
                       subject="english", mode_text="", conditions=None):
    """按当前口径生成任务描述；所有文案只由 METRIC_SPECS 驱动。"""
    spec = METRIC_SPECS.get(str(metric or "")) or {}
    try:
        target_count = int(target_count or 0)
        min_total = int(min_total or 0)
    except (TypeError, ValueError):
        return ""
    if not spec or target_count <= 0:
        return ""

    prefix = {"daily": "今日", "weekly": "本周",
              "monthly": "本月", "none": "长期"}.get(period, "本期")
    subject_name = "全科" if str(spec.get("subject") or "") == "any" else \
        CATEGORY_NAMES.get(subject, subject or "")
    label = spec.get("label") or metric
    if label.endswith("答对"):
        label += "数"
    unit = spec.get("unit") or ""
    amount = f"{target_count}%" if unit == "%" else f"{target_count} {unit}"
    text = f"{prefix}{subject_name}任务：{label}达到 {amount}".rstrip()

    if min_total > 0 and (spec.get("kind") == "rate" or spec.get("allow_min_total")):
        denom = (_rate_denominator(metric) if spec.get("kind") == "rate"
                 else _sample_label(metric))
        text += f"，且{denom}不少于 {min_total} 题"

    if spec.get("needs_mode") and mode_text and mode_text != "不限模式":
        text += f"，模式：{mode_text}"

    params = {p.get("key"): p.get("default") for p in spec.get("params", [])}
    if metric == "words_mastered":
        text += (
            f"（每词至少 {_fmt_num(params.get('min_attempts', 3))} 次作答、"
            f"正确率 ≥{_fmt_num(params.get('min_accuracy', 90))}%）"
        )
    elif metric == "cihai_pass":
        text += f"（单句准确率 ≥{_fmt_num(params.get('min_accuracy', 80))}%）"

    cond_text = task_rules.describe_conditions(conditions or [])
    if cond_text:
        text += f"；附加条件：{cond_text}"
    return text + "。"


def metric_display(row):
    """列表里的口径短文案。"""
    key = (row or {}).get("metric") or "pass_rounds"
    spec = METRIC_SPECS.get(key) or {}
    label = spec.get("label") or key
    unit = spec.get("unit") or ""
    try:
        target = int((row or {}).get("target_count") or 0)
    except (TypeError, ValueError):
        target = 0
    return f"{label}（目标 {target}{unit}）"


def metric_rule_text(row):
    """口径说明，列表悬停/记录页可直接复用。"""
    spec = METRIC_SPECS.get((row or {}).get("metric") or "") or {}
    return spec.get("hint") or ""


def period_bounds(reset_rule, now=None):
    """返回当前周/月周期的 [start, end)，格式 YYYY-MM-DD HH:MM:SS。"""
    now = now or datetime.datetime.now()
    if reset_rule == "weekly":
        start = (now - datetime.timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0)
        end = start + datetime.timedelta(days=7)
    elif reset_rule == "monthly":
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if start.month == 12:
            end = start.replace(year=start.year + 1, month=1)
        else:
            end = start.replace(month=start.month + 1)
    else:
        return None, None
    return start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")


class TaskManagementTab(AdminBaseTab):
    """任务管理：增删改查，整行点击编辑"""

    def __init__(self, page):
        super().__init__(page)
        self._list_view = None
        self._users = []
        self._modes = []  # [{mode_id, mode_name, category, description}]
        self._items = []  # [{id, name, category}]
        self._collapsed_users = set()  # 折叠的用户ID集合

    def build(self):
        self._list_view = ft.ListView(spacing=2, expand=True)
        return ft.Column([
            ft.Row([
                ft.Text("任务列表", size=16, weight=ft.FontWeight.BOLD, color=ft.Colors.BLUE_800, expand=True),
                self._action_button("新建任务", ft.Icons.ADD, self._add_task, ft.Colors.GREEN_600),
            ]),
            self._list_view,
        ], spacing=8, expand=True)

    async def load_data(self):
        await self._load_tasks()

    def _safe(self, sql, params=None):
        try:
            return self.db.fetch_all(sql, params) or []
        except Exception as e:
            print(f"[tasks] query fail: {e}")
            return []

    def _items_map(self):
        return {int(i["id"]): i for i in (self._items or []) if i.get("id") is not None}

    async def _load_tasks(self):
        import asyncio
        await asyncio.sleep(0.05)

        def _query_all():
            # 用户/模式/物品/任务合并为一次批量请求
            statements = [
                ("SELECT user_id, username FROM users ORDER BY username", []),
                ("SELECT mode_id, mode_name, category, description FROM difficulty_modes ORDER BY category, mode_id", []),
                ("SELECT id, name, COALESCE(category,'') AS category FROM items ORDER BY category, id", []),
                ("SELECT * FROM tasks ORDER BY id", []),
            ]
            try:
                results = self.db.fetch_many(statements)
            except Exception as e:
                print(f"[tasks] batch query fail: {e}")
                return [], [], [], None, str(e)

            def _safe(idx):
                r = results[idx] if idx < len(results) else []
                return r if r is not None else []

            return _safe(0), _safe(1), _safe(2), _safe(3), None

        self._users, self._modes, self._items, rows, err = await asyncio.to_thread(_query_all)
        if err:
            self.snack(f"加载失败: {err}")
            return

        users_map = {u['user_id']: u['username'] for u in self._users}
        modes_map = {m['mode_id']: m for m in self._modes}
        items_map = self._items_map()

        # 按user_id分组
        from collections import defaultdict
        user_groups = defaultdict(list)
        for r in rows or []:
            uid = r.get('user_id') or 0
            user_groups[uid].append(r)
        sorted_uids = sorted(user_groups.keys(), key=lambda x: (0 if x == 0 else 1, x))

        tiles = []
        for uid in sorted_uids:
            user_tasks = user_groups[uid]
            user_name = users_map.get(uid, '全部用户') if uid else '全部用户'
            is_collapsed = uid in self._collapsed_users

            # 分组标题（可点击折叠）
            group_header = ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.EXPAND_LESS if not is_collapsed else ft.Icons.EXPAND_MORE,
                            size=16, color=ft.Colors.BLUE_700 if uid else ft.Colors.GREY_600),
                    ft.Container(width=4, height=16, border_radius=2,
                                 bgcolor=ft.Colors.BLUE_500 if uid else ft.Colors.GREY_400),
                    ft.Text(f"{user_name}", size=12, weight=ft.FontWeight.BOLD,
                            color=ft.Colors.BLUE_800 if uid else ft.Colors.GREY_700),
                    ft.Container(
                        content=ft.Text(f"{len(user_tasks)}项", size=9, color=ft.Colors.WHITE,
                                        weight=ft.FontWeight.BOLD),
                        bgcolor=ft.Colors.BLUE_400 if uid else ft.Colors.GREY_400,
                        border_radius=8, padding=ft.padding.symmetric(horizontal=6, vertical=1)),
                    ft.Container(expand=True),
                ], spacing=4, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                padding=ft.padding.symmetric(horizontal=8, vertical=4),
                bgcolor=ft.Colors.BLUE_50 if uid else ft.Colors.GREY_100,
                border_radius=4, margin=ft.margin.only(top=4, bottom=2),
                on_click=lambda e, u=uid: self._toggle_user_group(u),
            )
            tiles.append(group_header)

            if is_collapsed:
                continue

            for r in user_tasks:
                task_status = int(r.get('status') or 0)
                status = "启用" if task_status else "禁用"
                mode = modes_map.get(r.get('mode_id'), {})
                mode_desc = mode.get('description') or mode.get('mode_name') or (
                    f"模式{r.get('mode_id')}" if r.get('mode_id') else "不限模式")
                cat_name = CATEGORY_NAMES.get(r.get('content_category', ''), r.get('content_category', ''))
                reset_name = RESET_RULE_NAMES.get(r.get('reset_rule', ''), r.get('reset_rule', ''))
                start = (r.get('start_time') or '')[:10]
                end = (r.get('end_time') or '')[:10]
                reward_text = reward_display(r, items_map)
                cond_text = condition_summary(r)
                cond_part = f" · 条件：{cond_text}" if cond_text else ""
                tiles.append(self._list_tile(
                    ft.Icon(ft.Icons.TASK_ALT, color=ft.Colors.BLUE_500),
                    ft.Row([
                        ft.Text(f"{r.get('name','')}", size=12, weight=ft.FontWeight.W_600),
                        self._status_chip(bool(task_status), "启用", "禁用"),
                    ], spacing=4),
                    ft.Text(f"{cat_name}·{mode_desc}·{reset_name} · 口径：{metric_display(r)}{cond_part} · 奖励：{reward_text} · {start}~{end}",
                            size=9, color=ft.Colors.GREY_500, no_wrap=True),
                    trailing=ft.Row([
                        ft.Switch(value=bool(task_status),
                                  on_change=lambda e, tid=r['id']: self._toggle(tid, e.control.value)),
                        ft.IconButton(ft.Icons.DELETE, icon_size=16, icon_color=ft.Colors.RED_400,
                                       on_click=lambda e, t=r: self._delete_task(t)),
                    ], spacing=0),
                    on_click=lambda e, t=r: self._edit_task(t),
                ))
        if not tiles:
            tiles.append(self._empty("暂无任务"))
        self._list_view.controls = tiles
        self.page.update()

    def _toggle_user_group(self, uid):
        """折叠/展开用户分组"""
        if uid in self._collapsed_users:
            self._collapsed_users.discard(uid)
        else:
            self._collapsed_users.add(uid)
        self.page.run_task(self._load_tasks)

    def _toggle(self, task_id, active):
        try:
            t = self.db.fetch_one("SELECT user_id, name FROM tasks WHERE id=?", [task_id])
            self.db.execute("UPDATE tasks SET status=? WHERE id=?", [1 if active else 0, task_id])
            if t and t.get('user_id'):
                admin_name = getattr(self.page, '_user_data', {}).get('username', '管理员')
                tinfo = self.db.fetch_one(
                    "SELECT name, target_count, reward_type, reward_value, reward_item_id, start_time, end_time "
                    "FROM tasks WHERE id=?", [task_id])
                if tinfo:
                    detail = (f"{tinfo.get('name','')} 已{'启用' if active else '禁用'}\n"
                              f"目标：{tinfo.get('target_count','?')}次 | 奖励：{reward_display(tinfo, self._items_map())}\n"
                              f"有效期：{tinfo.get('start_time','') or '不限'} ~ {tinfo.get('end_time','') or '不限'}\n"
                              f"操作人：{admin_name}")
                else:
                    detail = f"{t.get('name','')} 已{'启用' if active else '禁用'}\n操作人：{admin_name}"
                self.db.add_user_message(t['user_id'], '任务状态变更', detail, 'task')
            self.snack("已更新")
        except Exception as e:
            self.snack(f"更新失败: {e}")

    def _add_task(self, e=None):
        self._open_form(None)

    def _edit_task(self, task):
        self._open_form(task)

    def _open_form(self, task):
        is_edit = task is not None
        users = self._users
        modes = self._modes
        items = self._items or []

        def _opt(key_val, label):
            return ft.dropdown.Option(key=str(key_val), text=str(label))

        def _section(title):
            return ft.Text(title, size=11, weight=ft.FontWeight.BOLD,
                           color=ft.Colors.BLUE_700)

        cat_opts = list(CATEGORY_NAMES.keys())
        reset_opts = list(RESET_RULE_NAMES.keys())

        # 级联下拉（key=ID, text=名称）
        user_dd = ft.Dropdown(label="用户", border_radius=8, expand=True,
            options=[_opt("0", "全部")] + [_opt(u['user_id'], u['username']) for u in users])
        cat_dd = ft.Dropdown(label="内容分类", border_radius=8, expand=True,
            options=[_opt(c, CATEGORY_NAMES.get(c, c)) for c in cat_opts])
        mode_dd = ft.Dropdown(label="模式", border_radius=8, expand=True, options=[],
            hint_text="周/月任务可以选“不限模式”")
        reset_dd = ft.Dropdown(label="结算周期", border_radius=8, expand=True,
            options=[_opt(r, RESET_RULE_NAMES.get(r, r)) for r in reset_opts])

        name_tf = ft.TextField(label="任务名称", border_radius=8, expand=True)
        desc_tf = ft.TextField(label="描述", multiline=True, min_lines=3, max_lines=5,
                               border_radius=8, expand=True)
        desc_state = {"auto": not is_edit, "last": ""}
        metric_state = {"key": None, "min_total": {}}
        target_tf = ft.TextField(label="目标值", keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True)
        start_tf = ft.TextField(label="开始日期(YYYY-MM-DD)", border_radius=8, expand=True)
        end_tf = ft.TextField(label="结束日期(YYYY-MM-DD)", border_radius=8, expand=True)

        # 统计口径：选项由 metric_catalog（从 task_engine.METRIC_SPECS 导出）驱动
        metric_dd = ft.Dropdown(
            label="统计口径", border_radius=8, width=380, options=[],
            hint_text="先选内容分类，再选口径",
        )
        metric_hint1 = ft.Text("", size=10, color=ft.Colors.GREY_800)
        metric_hint2 = ft.Text("", size=10, color=ft.Colors.GREY_600)
        metric_hint3 = ft.Text("", size=10, color=ft.Colors.GREY_600)
        metric_hint_box = ft.Container(
            content=ft.Column([metric_hint1, metric_hint2, metric_hint3], spacing=2),
            padding=ft.padding.symmetric(horizontal=8, vertical=6),
            bgcolor=ft.Colors.GREY_50, border_radius=6,
        )
        min_total_tf = ft.TextField(
            label="题数下限", value="0", keyboard_type=ft.KeyboardType.NUMBER,
            border_radius=8, expand=True,
        )

        # 附加条件：一条任务 = 主指标 + 最多 N 条条件，条件之间全部 AND。
        # 日任务不显示；周/月最多 3 条，长期最多 2 条（规则在 task_rules.py）。
        condition_rows = []
        original_conditions = (task_rules.normalize_conditions(task.get("conditions"))
                               if is_edit else [])
        started_task = bool(
            is_edit and int(task.get("status") or 0) == 1
            and str(task.get("start_time") or "")[:19]
            and str(task.get("start_time") or "")[:19] <=
            datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        )
        conditions_box = ft.Column(spacing=6)
        conditions_hint = ft.Text("", size=10, color=ft.Colors.GREY_600)
        conditions_bounds = ft.Text("", size=10, color=ft.Colors.GREY_600)
        add_condition_btn = ft.TextButton(
            "＋ 添加条件", icon=ft.Icons.ADD,
            style=ft.ButtonStyle(color=ft.Colors.BLUE_600),
        )
        conditions_section = ft.Column([
            ft.Divider(height=1, color=ft.Colors.GREY_300),
            _section("附加条件（全部满足才发奖）"),
            conditions_hint, conditions_box,
            ft.Row([add_condition_btn, conditions_bounds], spacing=8,
                   vertical_alignment=ft.CrossAxisAlignment.CENTER),
        ], spacing=4)

        # 奖励区：类型 / 道具 / 数量
        reward_type_dd = ft.Dropdown(
            label="奖励类型", border_radius=8, expand=True,
            options=[_opt(k, REWARD_TYPE_NAMES[k]) for k in REWARD_TYPE_NAMES],
            value="none",
        )
        reward_item_dd = ft.Dropdown(
            label="奖励道具", border_radius=8, expand=True,
            options=[], value=None, disabled=True,
        )
        reward_value_tf = ft.TextField(
            label="奖励数量", value="0", keyboard_type=ft.KeyboardType.NUMBER,
            border_radius=8, expand=True,
        )
        reward_hint = ft.Text("", size=10, color=ft.Colors.GREY_600)
        period_hint = ft.Text(
            "每日/长期不配奖励；选每周或每月后才可配置。",
            size=10, color=ft.Colors.BLUE_600,
        )

        def _selected_mode_text():
            current = str(mode_dd.value or "0")
            for option in mode_dd.options:
                if str(option.key) == current:
                    return option.text or ""
            return ""

        def _build_auto_description():
            try:
                target_count = int(target_tf.value or 0)
                min_total = int(min_total_tf.value or 0)
            except (TypeError, ValueError):
                return ""
            return metric_description(
                metric_dd.value or "pass_rounds",
                target_count,
                min_total=min_total,
                period=reset_dd.value or "daily",
                subject=cat_dd.value or "english",
                mode_text=_selected_mode_text(),
                conditions=_collect_conditions(),
            )

        def _sync_auto_description(force=False):
            if force:
                desc_state["auto"] = True
            if not desc_state["auto"]:
                return
            text = _build_auto_description()
            if not text:
                return
            desc_tf.value = text
            desc_state["last"] = text

        def _on_desc_change(e):
            if (desc_tf.value or "") != desc_state["last"]:
                desc_state["auto"] = False

        desc_tf.on_change = _on_desc_change
        target_tf.on_change = lambda e: _sync_auto_description()
        min_total_tf.on_change = lambda e: _sync_auto_description()

        def _sync_metric_hint():
            key = metric_dd.value or "pass_rounds"
            previous_key = metric_state["key"]
            changed = bool(previous_key and previous_key != key)
            if changed:
                metric_state["min_total"][previous_key] = min_total_tf.value
            metric_state["key"] = key
            spec = METRIC_SPECS.get(key) or {}
            if not spec:
                metric_hint1.value = "未知口径，请重新选择。"
                metric_hint2.value = ""
                metric_hint3.value = ""
                min_total_tf.disabled = True
                self.page.update()
                return

            unit = spec.get("unit") or ""
            metric_hint1.value = spec.get("hint") or ""
            metric_hint2.value = (
                f"单位：{unit or '—'}　|　"
                f"需要绑定模式：{'是' if spec.get('needs_mode') else '否'}　|　"
                f"可以设下限：{'是' if spec.get('allow_min_total') else '否'}"
            )
            if spec.get("kind") == "rate":
                metric_hint3.value = (
                    f"比率类：必须填写「{spec.get('min_total_label') or min_total_label(key)}」，"
                    "否则不能发布。"
                )
                metric_hint3.color = ft.Colors.ORANGE_700
            elif spec.get("needs_mode"):
                metric_hint3.value = "局数类：目标按局计，必须绑定具体模式。"
                metric_hint3.color = ft.Colors.GREY_600
            else:
                metric_hint3.value = "计数类：进度达到目标值即完成。"
                metric_hint3.color = ft.Colors.GREY_600

            target_tf.label = f"目标值（{unit}）" if unit else "目标值"
            allow_min = bool(spec.get("allow_min_total"))
            min_total_tf.disabled = not allow_min
            min_total_tf.visible = allow_min
            if allow_min:
                min_total_tf.label = spec.get("min_total_label") or min_total_label(key)
                if changed:
                    min_total_tf.value = str(metric_state["min_total"].get(key, "0"))
            else:
                min_total_tf.label = "下限（不适用）"
                min_total_tf.value = "0"
            _sync_auto_description()

        def _condition_limit():
            return task_rules.MAX_CONDITIONS.get(reset_dd.value or "daily", 2)

        def _condition_mode_options():
            mlist = [m for m in modes if str(m.get("category")) == str(cat_dd.value)]
            return [_opt(m["mode_id"], m.get("description", m["mode_name"])) for m in mlist]

        def _condition_allowed_metrics(row=None, preserve=False):
            used = {str(r["metric"].value) for r in condition_rows
                    if r is not row and r["metric"].value}
            main_key = str(metric_dd.value or "")
            keys = [k for k in condition_metric_keys(cat_dd.value)
                    if k != main_key and k not in used]
            current = str(row["metric"].value or "") if row else ""
            if preserve and current and current not in keys:
                keys.insert(0, current)
            return keys

        def _sync_condition_row(row):
            key = str(row["metric"].value or "")
            spec = METRIC_SPECS.get(key) or {}
            ops = list(task_rules.ops_for(key)) if key else [">="]
            row["op"].options = [
                _opt(o, "≥" if o == ">=" else ("≤" if o == "<=" else o)) for o in ops
            ]
            if str(row["op"].value or "") not in ops:
                row["op"].value = ops[0]
            row["op"].disabled = len(ops) <= 1

            unit = spec.get("unit") or ""
            row["target"].label = f"目标（{unit}）" if unit else "目标"
            is_rate = spec.get("kind") == "rate"
            row["min_total"].label = (
                (spec.get("min_total_label") or min_total_label(key) or "题数下限")
                if is_rate else "下限（不适用）"
            )
            row["min_total"].disabled = not is_rate
            row["min_total"].visible = is_rate
            row["min_wrap"].visible = is_rate
            if not is_rate:
                row["min_total"].value = "0"
            elif not str(row["min_total"].value or "").strip() or \
                    str(row["min_total"].value).strip() in ("0", "0.0"):
                row["min_total"].value = "300"

            is_round = spec.get("kind") == "round"
            row["mode"].visible = is_round
            row["mode_wrap"].visible = is_round
            if is_round:
                row["mode"].options = _condition_mode_options()
                valid = {str(o.key) for o in row["mode"].options}
                if str(row["mode"].value or "") not in valid:
                    task_mode = str(mode_dd.value or "0")
                    row["mode"].value = task_mode if task_mode in valid else (
                        row["mode"].options[0].key if row["mode"].options else None)

        def _collect_conditions():
            out = []
            for row in condition_rows:
                key = str(row["metric"].value or "")
                if not key:
                    continue
                try:
                    target = float(row["target"].value or 0)
                except (TypeError, ValueError):
                    target = 0.0
                if target.is_integer():
                    target = int(target)
                try:
                    min_total = int(row["min_total"].value or 0)
                except (TypeError, ValueError):
                    min_total = 0
                spec = METRIC_SPECS.get(key) or {}
                if spec.get("kind") != "rate":
                    min_total = 0
                try:
                    mode_id = int(row["mode"].value or 0) if spec.get("kind") == "round" else 0
                except (TypeError, ValueError):
                    mode_id = 0
                out.append({
                    "metric": key,
                    "op": str(row["op"].value or ">="),
                    "target": target,
                    "min_total": min_total,
                    "mode_id": mode_id,
                    "params": dict(row.get("params") or condition_default_params(key)),
                })
            return out

        def _refresh_conditions():
            period = reset_dd.value or "daily"
            limit = _condition_limit()
            conditions_section.visible = period in ("weekly", "monthly", "none")
            available = _condition_allowed_metrics()
            add_condition_btn.disabled = (
                period == "daily" or len(condition_rows) >= limit or not available)
            add_condition_btn.tooltip = (
                "每日任务不能加附加条件" if period == "daily"
                else f"最多 {limit} 条" if len(condition_rows) >= limit
                else "添加一条附加条件")
            if period == "daily":
                conditions_hint.value = "每日任务是闸门，只保留一个主指标，不能加附加条件。"
                conditions_hint.color = ft.Colors.ORANGE_700
            else:
                conditions_hint.value = (
                    f"最多 {limit} 条；条件之间是「且」，全部满足才发奖。")
                conditions_hint.color = ft.Colors.GREY_600

            conds = _collect_conditions()
            conditions_bounds.value = ""
            conditions_bounds.color = ft.Colors.GREY_600
            if conds:
                bounds = task_rules.summarize_bounds(conds)
                if bounds:
                    high = "不限" if bounds["high"] is None else bounds["high"]
                    conditions_bounds.value = f"推算总答题量：{bounds['low']} ~ {high}"
                    if not bounds["ok"]:
                        conditions_bounds.color = ft.Colors.RED_600
                else:
                    conditions_bounds.value = "全部条件同时满足"
            self.page.update()

        def _on_condition_metric_change(row):
            _sync_condition_row(row)
            _refresh_conditions()
            _sync_auto_description()

        def _on_condition_value_change(e):
            _refresh_conditions()
            _sync_auto_description()

        def _remove_condition(row):
            if row in condition_rows:
                condition_rows.remove(row)
            if row["container"] in conditions_box.controls:
                conditions_box.controls.remove(row["container"])
            _refresh_conditions()
            _sync_auto_description()

        def _add_condition(cond=None, preserve=False):
            limit = _condition_limit()
            if len(condition_rows) >= limit:
                self.snack(f"最多加 {limit} 条附加条件")
                return None
            keys = _condition_allowed_metrics(preserve=preserve)
            if not keys:
                self.snack("当前没有可添加的口径")
                return None
            key = str((cond or {}).get("metric") or keys[0])
            if key not in keys:
                keys.insert(0, key)

            metric_c = ft.Dropdown(
                label="条件口径", border_radius=8, expand=True,
                options=[_opt(k, metric_option_text(k)) for k in keys],
                value=key,
            )
            op_c = ft.Dropdown(
                label="运算符", border_radius=8, width=78,
                options=[], value=str((cond or {}).get("op") or ">="),
            )
            target_val = (cond or {}).get("target") or ""
            try:
                if float(target_val).is_integer():
                    target_val = int(float(target_val))
            except (TypeError, ValueError):
                pass
            target_c = ft.TextField(
                label="目标", value=str(target_val),
                keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True,
            )
            try:
                low_val = int((cond or {}).get("min_total") or 0)
            except (TypeError, ValueError):
                low_val = 0
            min_total_c = ft.TextField(
                label="题数下限", value=str(low_val),
                keyboard_type=ft.KeyboardType.NUMBER, border_radius=8, expand=True,
            )
            mode_c = ft.Dropdown(
                label="模式", border_radius=8, expand=True, options=[],
            )
            row = {
                "metric": metric_c, "op": op_c, "target": target_c,
                "min_total": min_total_c, "mode": mode_c,
                "params": dict((cond or {}).get("params") or {}),
            }
            min_wrap = ft.Container(min_total_c, margin=ft.margin.only(top=12),
                                    visible=False)
            mode_wrap = ft.Container(mode_c, margin=ft.margin.only(top=12),
                                     visible=False)
            row["min_wrap"] = min_wrap
            row["mode_wrap"] = mode_wrap
            delete_btn = ft.IconButton(
                ft.Icons.DELETE_OUTLINE, icon_size=18, icon_color=ft.Colors.RED_400,
                tooltip="删除这条条件",
                on_click=lambda e, r=row: _remove_condition(r),
            )
            row["container"] = ft.Container(
                content=ft.Column([
                    ft.Row([metric_c, delete_btn], spacing=2,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    ft.Row([op_c, target_c], spacing=6),
                    min_wrap,
                    mode_wrap,
                ], spacing=16),
                padding=6, bgcolor=ft.Colors.GREY_50, border_radius=8,
            )
            condition_rows.append(row)
            conditions_box.controls.append(row["container"])

            metric_c.on_change = lambda e, r=row: _on_condition_metric_change(r)
            op_c.on_change = _on_condition_value_change
            target_c.on_change = _on_condition_value_change
            min_total_c.on_change = _on_condition_value_change
            mode_c.on_change = _on_condition_value_change
            _sync_condition_row(row)
            _refresh_conditions()
            return row

        def _rebuild_condition_rows(notify=False):
            """主指标/科目变了：逐条检查条件是否还合法，不合法就提示后清空。"""
            cleared = []
            for row in condition_rows:
                allowed = _condition_allowed_metrics(row=row)
                current = str(row["metric"].value or "")
                if current and current not in allowed:
                    cleared.append(metric_option_text(current))
                    row["metric"].value = allowed[0] if allowed else None
                row["metric"].options = [
                    _opt(k, metric_option_text(k)) for k in
                    _condition_allowed_metrics(row=row)
                ]
                if str(row["metric"].value or "") not in {
                        str(o.key) for o in row["metric"].options}:
                    row["metric"].value = (
                        row["metric"].options[0].key if row["metric"].options else None)
                _sync_condition_row(row)
            if notify and cleared:
                self.snack("条件口径已不适用，已清空：" + "、".join(cleared))
            _refresh_conditions()

        add_condition_btn.on_click = lambda e: _add_condition()

        def _rebuild_metric_options(keep=None, allow_outside=False, notify=False):
            old_key = keep if keep is not None else (metric_dd.value or "pass_rounds")
            options, current = build_metric_options(
                cat_dd.value, keep=old_key, allow_outside=allow_outside)

            metric_dd.on_change = None
            metric_dd.options = options
            metric_dd.value = current
            metric_dd.on_change = _on_metric_change
            _sync_metric_hint()

            if notify and old_key and old_key != current:
                self.snack(
                    f"已切换到「{metric_option_text(current)}」，"
                    f"原指标「{metric_option_text(old_key)}」不适用于当前学科"
                )

        def _on_metric_change(e):
            _sync_metric_hint()
            _rebuild_condition_rows(notify=True)
            _sync_auto_description(force=True)
            self.page.update()

        def refresh_modes(category):
            mlist = [m for m in modes if str(m.get('category')) == str(category)]
            actual = [_opt(m['mode_id'], m.get('description', m['mode_name'])) for m in mlist]
            mode_dd.options = [_opt("0", "不限模式")] + actual
            valid = {str(o.key) for o in mode_dd.options}
            if str(mode_dd.value or "") not in valid:
                mode_dd.value = actual[0].key if actual else "0"

        def on_cat_change(e):
            refresh_modes(cat_dd.value)
            _rebuild_metric_options(allow_outside=False, notify=True)
            _rebuild_condition_rows(notify=True)
            _sync_auto_description(force=True)
            self.page.update()

        cat_dd.on_change = on_cat_change

        def on_mode_change(e):
            _sync_auto_description()
            self.page.update()

        mode_dd.on_change = on_mode_change

        def reload_reward_items():
            rtype = reward_type_dd.value or "none"
            if rtype == "gift_pack":
                subset = [i for i in items if (i.get("category") or "") == "礼包"]
            elif rtype == "item":
                subset = [i for i in items if (i.get("category") or "") != "礼包"]
            else:
                subset = []

            reward_item_dd.options = [
                _opt(i["id"], f"{i.get('name','')}（{i.get('category','')}）")
                for i in subset if i.get("id") is not None
            ]
            if rtype in ("item", "gift_pack"):
                # 编辑老任务时保留原道具；新任务默认选第一个，省一次点击
                current = str(reward_item_dd.value or "")
                valid_keys = {str(o.key) for o in reward_item_dd.options}
                if current not in valid_keys:
                    reward_item_dd.value = reward_item_dd.options[0].key if reward_item_dd.options else None
            else:
                reward_item_dd.value = None

        def sync_reward_controls():
            period = reset_dd.value or "daily"
            period_ok = period in ("weekly", "monthly")
            rtype = reward_type_dd.value or "none"

            if not period_ok:
                rtype = "none"
                reward_type_dd.value = "none"
                reward_value_tf.value = "0"
                reward_item_dd.value = None
                reload_reward_items()

            reward_type_dd.disabled = not period_ok
            reward_item_dd.disabled = (not period_ok) or rtype not in ("item", "gift_pack")
            reward_value_tf.disabled = (not period_ok) or rtype == "none"

            if rtype == "score":
                reward_value_tf.label = "学豆数量"
            elif rtype == "star":
                reward_value_tf.label = "学星数量"
            elif rtype == "none":
                reward_value_tf.label = "奖励数量"
            else:
                reward_value_tf.label = "奖励数量"

            if not period_ok:
                if period == "daily":
                    reward_hint.value = "当前是每日任务：不配置周期奖励。把「结算周期」改成每周或每月，这里才能配置。"
                else:
                    reward_hint.value = "当前是长期任务：不配置周期奖励。把「结算周期」改成每周或每月，这里才能配置。"
                reward_hint.color = ft.Colors.ORANGE_700
            elif rtype == "none":
                reward_hint.value = f"当前是{RESET_RULE_NAMES.get(period, period)}任务：可选奖励类型（不发奖励 / 学豆 / 学星 / 物品 / 礼包）。"
                reward_hint.color = ft.Colors.GREY_600
            elif rtype in ("score", "star"):
                reward_hint.value = f"当前是{RESET_RULE_NAMES.get(period, period)}任务：填写{REWARD_TYPE_NAMES[rtype]}数量，完成时一次性发放。"
                reward_hint.color = ft.Colors.GREEN_700
            else:
                reward_hint.value = f"当前是{RESET_RULE_NAMES.get(period, period)}任务：{REWARD_TYPE_NAMES[rtype]}必须选择具体道具，并填写数量。"
                reward_hint.color = ft.Colors.GREEN_700

        def on_reset_change(e):
            sync_reward_controls()
            _refresh_conditions()
            _sync_auto_description()
            self.page.update()

        def on_reward_type_change(e):
            reload_reward_items()
            sync_reward_controls()
            self.page.update()

        reset_dd.on_change = on_reset_change
        reward_type_dd.on_change = on_reward_type_change

        # 初始化
        if is_edit:
            name_tf.value = task.get('name', '')
            desc_tf.value = task.get('description', '')
            desc_state["auto"] = not bool((desc_tf.value or "").strip())
            desc_state["last"] = desc_tf.value or ""
            saved_uid = task.get('user_id')
            user_dd.value = str(saved_uid) if saved_uid and str(saved_uid) in {str(o.key) for o in user_dd.options} else "0"
            cat_dd.value = task.get('content_category', 'english')
            refresh_modes(cat_dd.value)
            # 周/月任务可以没有 mode_id，原样保留 None，不能写成字符串 "None"
            saved_mode = task.get('mode_id')
            if saved_mode is not None and str(saved_mode) in {str(o.key) for o in mode_dd.options}:
                mode_dd.value = str(saved_mode)
            else:
                mode_dd.value = "0"
            reset_dd.value = task.get('reset_rule', 'daily')
            target_tf.value = str(task.get('target_count', 10))
            min_total_tf.value = str(task.get('min_total') or 0)
            # 先把当前口径和下限写进状态，首次重建下拉时才不会把历史下限刷成 0
            metric_state["key"] = task.get('metric') or 'pass_rounds'
            metric_state["min_total"][metric_state["key"]] = str(task.get('min_total') or 0)
            _rebuild_metric_options(
                keep=task.get('metric') or 'pass_rounds', allow_outside=True)
            for cond in original_conditions:
                _add_condition(cond, preserve=True)
            start_tf.value = (task.get('start_time') or '')[:10]
            end_tf.value = (task.get('end_time') or '')[:10]

            rtype = normalize_reward_type(task.get('reward_type'), task.get('reward_item_id'))
            if reset_dd.value not in ("weekly", "monthly"):
                rtype = "none"
            reward_type_dd.value = rtype
            reward_value_tf.value = str(task.get('reward_value') or 0)
            reload_reward_items()
            if rtype in ("item", "gift_pack"):
                saved_item = str(task.get('reward_item_id') or "")
                valid_keys = {str(o.key) for o in reward_item_dd.options}
                reward_item_dd.value = saved_item if saved_item in valid_keys else None
        else:
            user_dd.value = "0"
            cat_dd.value = "english"
            refresh_modes("english")
            reset_dd.value = "daily"
            target_tf.value = "10"
            min_total_tf.value = "0"
            _rebuild_metric_options(keep="pass_rounds", allow_outside=False)
            reward_type_dd.value = "none"
            reward_value_tf.value = "0"
            reload_reward_items()

        sync_reward_controls()
        _refresh_conditions()
        _sync_auto_description()

        controls = [
            name_tf, desc_tf,
            ft.Divider(height=1, color=ft.Colors.GREY_300),
            _section("任务内容"), cat_dd, mode_dd,
            ft.Divider(height=1, color=ft.Colors.GREY_300),
            _section("统计口径"), metric_dd,
            metric_hint_box,
            ft.Container(height=4),
            ft.Row([min_total_tf, target_tf], spacing=8),
            conditions_section,
            ft.Divider(height=1, color=ft.Colors.GREY_300),
            _section("结算周期"), period_hint, reset_dd,
            ft.Divider(height=1, color=ft.Colors.GREY_300),
            _section("完成奖励（仅周/月任务）"), reward_hint, reward_type_dd,
            reward_item_dd, reward_value_tf,
            ft.Divider(height=1, color=ft.Colors.GREY_300),
            _section("发布范围"), user_dd,
            ft.Divider(height=1, color=ft.Colors.GREY_300),
            _section("有效期"), start_tf, end_tf,
        ]

        def do_submit(e):
            name = name_tf.value.strip()
            if not name:
                self.snack("任务名称不能为空")
                return

            period = reset_dd.value or "daily"
            rtype = normalize_reward_type(reward_type_dd.value, None)
            if period not in ("weekly", "monthly"):
                rtype = "none"
                reward_item_dd.value = None
                reward_value_tf.value = "0"

            try:
                reward_value = int(reward_value_tf.value or 0)
            except (TypeError, ValueError):
                reward_value = 0
            try:
                reward_item_id = int(reward_item_dd.value or 0)
            except (TypeError, ValueError):
                reward_item_id = 0

            # 校验顺序与桌面版一致
            if period in ("weekly", "monthly"):
                if rtype in ("score", "star") and reward_value <= 0:
                    self.snack("学豆/学星数量必须大于 0；不想发奖励就选「不发奖励」")
                    return
                if rtype in ("item", "gift_pack") and reward_item_id <= 0:
                    self.snack("奖励类型是物品/礼包时必须选择一个具体道具")
                    return
                if rtype in ("item", "gift_pack") and reward_value <= 0:
                    self.snack("奖励数量必须大于 0")
                    return

            metric_key = metric_dd.value or "pass_rounds"
            spec = METRIC_SPECS.get(metric_key) or {}
            if not spec:
                self.snack("请选择一个有效的统计口径")
                return

            try:
                target_count = int(target_tf.value or 0)
            except (TypeError, ValueError):
                target_count = 0
            if spec.get("kind") == "rate":
                if target_count < 1 or target_count > 100:
                    self.snack("比率类目标必须在 1~100 之间")
                    return
            elif target_count < 1:
                self.snack("目标值必须大于 0")
                return

            try:
                min_total = int(min_total_tf.value or 0)
            except (TypeError, ValueError):
                min_total = 0
            if spec.get("kind") == "rate" and min_total <= 0:
                self.snack(
                    f"「{spec.get('label')}」是比率口径，必须填写"
                    f"「{spec.get('min_total_label') or min_total_label(metric_key)}」"
                )
                return
            if not spec.get("allow_min_total"):
                min_total = 0

            uid = int(user_dd.value or 0)
            mode_val = mode_dd.value
            mid = int(mode_val) if mode_val not in (None, "", "None", "0") else None
            if spec.get("needs_mode") and mid is None:
                self.snack(f"「{spec.get('label')}」必须绑定具体模式，不能选「不限模式」")
                return

            if is_edit and task.get('metric') == metric_key and task.get('metric_params'):
                metric_params = task.get('metric_params')
                if isinstance(metric_params, (dict, list)):
                    metric_params = json.dumps(metric_params, ensure_ascii=False)
            else:
                metric_params = json.dumps(
                    {p['key']: p.get('default') for p in spec.get('params', [])},
                    ensure_ascii=False,
                )

            # 附加条件：保存前体检，规则全部来自 task_rules，界面不重写 17 条。
            conditions = _collect_conditions()
            if period == "daily" and conditions:
                self.snack("每日任务是闸门，只保留一个主指标，不能加附加条件；"
                           "请切回每周/每月，或删除条件后再保存")
                return
            for cond in conditions:
                cond_spec = METRIC_SPECS.get(cond["metric"]) or {}
                label = cond_spec.get("label") or cond["metric"]
                try:
                    cond_target = float(cond.get("target") or 0)
                except (TypeError, ValueError):
                    cond_target = 0
                if cond_target <= 0:
                    self.snack(f"条件「{label}」的目标必须大于 0")
                    return
                if cond_spec.get("kind") == "rate" and cond_target > 100:
                    self.snack(f"条件「{label}」是比率，目标不能超过 100%")
                    return
                if cond_spec.get("kind") == "rate" and int(cond.get("min_total") or 0) <= 0:
                    self.snack(
                        f"条件「{label}」必须填写"
                        f"「{cond_spec.get('min_total_label') or min_total_label(cond['metric'])}」")
                    return
                if cond_spec.get("kind") == "round" and int(cond.get("mode_id") or 0) <= 0:
                    self.snack(f"条件「{label}」必须绑定具体模式")
                    return

            if conditions:
                try:
                    main_params = json.loads(metric_params) if isinstance(metric_params, str) else {}
                except Exception:
                    main_params = {}
                try:
                    attempts = int((main_params or {}).get("min_attempts") or 3)
                except (TypeError, ValueError):
                    attempts = 3
                errors = task_rules.check_task_conditions(
                    metric_key, cat_dd.value, conditions,
                    reset_rule=period, mode_id=mid or 0,
                    max_clue_rate=(task.get('max_clue_rate') if is_edit else 0) or 0,
                    target_count=target_count, min_attempts=attempts,
                )
                if errors:
                    self.snack(errors[0])
                    return

            if is_edit:
                guard = task_rules.check_edit_guard(
                    original_conditions, conditions, started_task)
                if guard:
                    self.snack(guard)
                    return
            conditions_json = task_rules.dump_conditions(conditions) if conditions else "[]"

            start_val = (start_tf.value or "").strip()
            end_val = (end_tf.value or "").strip()
            if start_val and end_val and start_val >= end_val:
                self.snack("开始日期必须早于结束日期")
                return

            params = {
                'name': name, 'description': desc_tf.value or "",
                'user_id': uid if uid > 0 else None, 'content_category': cat_dd.value,
                'type': 'limited' if period in ("weekly", "monthly") else 'daily',
                'mode_id': mid, 'metric': metric_key,
                'target_count': target_count, 'min_total': min_total,
                'max_clue_rate': task.get('max_clue_rate') if is_edit else 0,
                'metric_params': metric_params,
                'conditions': conditions_json,
                'gate_enabled': 0 if period in ("weekly", "monthly") else int(task.get('gate_enabled', 1) if is_edit else 1),
                'reward_type': rtype,
                'reward_item_id': reward_item_id if rtype in ("item", "gift_pack") else None,
                'reward_value': reward_value if rtype != "none" else 0,
                'start_time': start_val or None,
                'end_time': end_val or None,
                'reset_rule': period,
                'status': int(task.get('status') or 0) if is_edit else 1,
            }
            reward_text = reward_display(params, self._items_map())
            metric_text = metric_display(params)
            self._close_dialog(dlg)

            def do_save():
                if is_edit:
                    sets = ", ".join(f"{k}=?" for k in params)
                    self.db.execute(f"UPDATE tasks SET {sets} WHERE id=?", list(params.values()) + [task['id']])
                    before = {k: task.get(k) for k in params}
                    self._log_operation("edit_task", "task", target_id=task['id'],
                                        target_name=name, details=f"模式:{params['mode_id']},奖励:{reward_text}",
                                        before_state=before, after_state=params)
                    if params.get('user_id'):
                        admin_name = getattr(self.page, '_user_data', {}).get('username', '管理员')
                        detail = (f"{name} 已更新\n目标：{params.get('target_count','?')}次 | 奖励：{reward_text}\n"
                                  f"有效期：{params.get('start_time','') or '不限'} ~ {params.get('end_time','') or '不限'}\n"
                                  f"操作人：{admin_name}")
                        self.db.add_user_message(params['user_id'], '任务已更新', detail, 'task')
                else:
                    cols = ", ".join(params.keys())
                    ph = ", ".join("?" for _ in params)
                    self.db.execute(f"INSERT INTO tasks ({cols}) VALUES ({ph})", list(params.values()))
                    self._log_operation("add_task", "task", target_name=name,
                                        details=f"模式:{params['mode_id']},用户:{params['user_id']},奖励:{reward_text}",
                                        after_state=params)
                    if params.get('user_id'):
                        admin_name = getattr(self.page, '_user_data', {}).get('username', '管理员')
                        detail = (f"新任务：{name}\n目标：{params.get('target_count','?')}次 | 奖励：{reward_text}\n"
                                  f"有效期：{params.get('start_time','') or '不限'} ~ {params.get('end_time','') or '不限'}\n"
                                  f"快去完成吧！\n发布人：{admin_name}")
                        self.db.add_user_message(params['user_id'], '新任务发布', detail, 'task')

            self.run_save_async(do_save, after_fn=lambda: self.page.run_task(self._load_tasks))

        page_h = getattr(self.page, 'height', 800) or 800
        content_h = max(320, min(560, int(page_h) - 180))
        dlg = ft.AlertDialog(
            title=ft.Text("编辑任务" if is_edit else "新建任务", size=16, weight=ft.FontWeight.BOLD),
            content=ft.Container(content=ft.Column(controls, spacing=8, scroll=ft.ScrollMode.ADAPTIVE),
                                 width=400, height=content_h, padding=4),
            actions=[
                ft.TextButton("取消", on_click=lambda e: self._close_dialog(dlg)),
                ft.ElevatedButton("保存", on_click=do_submit,
                                  style=ft.ButtonStyle(bgcolor=ft.Colors.BLUE_600, color=ft.Colors.WHITE)),
            ],
        )
        self.page.open(dlg)
        return dlg

    def _delete_task(self, task):
        self.confirm_and_run("删除任务", f"确定删除「{task.get('name','')}」吗？",
                             self._do_delete, task['id'],
                             success_msg="已删除", loading_msg="删除中...")

    async def _do_delete(self, task_id):
        t = self.db.fetch_one("SELECT user_id, name FROM tasks WHERE id=?", [task_id])
        self.db.execute("DELETE FROM tasks WHERE id=?", [task_id])
        self._log_operation("delete_task", "task", target_id=task_id)
        if t and t.get('user_id'):
            admin_name = getattr(self.page, '_user_data', {}).get('username', '管理员')
            self.db.add_user_message(t['user_id'], '任务变更',
                f"{t.get('name','')} 已删除\n操作人：{admin_name}", 'task')
        await self._load_tasks()
