# pages/admin/pet_chest.py
"""宝匣抽取规则与奖池（开出物品个数 / 开出率）。

数据落在云端两张表，和桌面端「🎁 灵宠宝匣设置」共用同一份配置：
- ``pet_chest_config``：draw_count（每箱抽几种）、distinct_items（同箱不重复）、pool_seeded
- ``pet_chest_reward_pool``：每个道具的 min/max 数量、weight、enabled、sort_order

开出率按「权重 / 启用项总权重」折算；同箱不重复时第二次起按剩余池重算，
所以列表里显示的是首抽概率，弹窗里另有说明。
"""
import asyncio
import flet as ft

from pages.admin.base import AdminBaseTab

CHEST_MAX_DRAW = 5
CHEST_DEFAULT_DRAW = 2

# 贪心连环（开箱主玩法）默认值，与 pet_chest_service 的口径一致
CHAIN_MIN_LAYERS = 2
CHAIN_MAX_LAYERS = 6
CHAIN_DEFAULT_LAYERS = 4
CHAIN_DEFAULT_PCTS = "25,45,70"

# 宝匣点数产出（原在「孵化室」后台，现归到宝匣页；读写仍是 pet_game_config 的 incub 组）
CHEST_POINTS_GROUP = "incub"
CHEST_POINTS_DEFAULTS = {
    "chest_points_per_question_english": 0.2,
    "chest_points_per_question_guoxue": 0.2,
    "chest_points_per_volume_cihai": 6.0,
    "chest_points_per_chest": 100.0,
}

# 与 pet_rules.CHEST_DEFAULT_REWARDS 对齐的内置兜底
DEFAULT_REWARDS = (
    dict(item_id=2, item_name="学豆卡", min_quantity=200, max_quantity=200, weight=25),
    dict(item_id=4, item_name="学星卡", min_quantity=2, max_quantity=2, weight=20),
    dict(item_id=1004, item_name="晶钻碎片", min_quantity=3, max_quantity=3, weight=20),
    dict(item_id=1003, item_name="双倍经验卡", min_quantity=1, max_quantity=1, weight=12),
    dict(item_id=1002, item_name="双倍学豆卡", min_quantity=1, max_quantity=1, weight=10),
    dict(item_id=1001, item_name="限时赋能卡", min_quantity=1, max_quantity=1, weight=8),
    dict(item_id=3, item_name="幸运转盘抽奖券", min_quantity=2, max_quantity=2, weight=5),
)

_ENSURE_DDL = (
    ("CREATE TABLE IF NOT EXISTS pet_chest_config ("
     "config_key TEXT PRIMARY KEY, "
     "config_value TEXT NOT NULL DEFAULT '', "
     "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)", ()),
    ("CREATE TABLE IF NOT EXISTS pet_chest_reward_pool ("
     "reward_id INTEGER PRIMARY KEY AUTOINCREMENT, "
     "item_id INTEGER NOT NULL, "
     "item_name TEXT NOT NULL DEFAULT '', "
     "min_quantity INTEGER NOT NULL DEFAULT 1, "
     "max_quantity INTEGER NOT NULL DEFAULT 1, "
     "weight REAL NOT NULL DEFAULT 1, "
     "enabled INTEGER NOT NULL DEFAULT 1, "
     "sort_order INTEGER NOT NULL DEFAULT 0, "
     "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
     "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
     "UNIQUE (item_id))", ()),
)


def _safe_int(value, default=0, minimum=0):
    try:
        num = int(float(str(value).strip()))
    except Exception:
        return default
    return max(minimum, num)


def _safe_float(value, default=0.0):
    try:
        return float(str(value).strip())
    except Exception:
        return default


def _chance_text(weight, total):
    if total <= 0 or weight <= 0:
        return "-"
    return f"{weight / total * 100:.1f}%"


class PetChestSetupTab(AdminBaseTab):
    """宝匣设置：抽取个数 + 奖池权重（开出率）"""

    def __init__(self, page):
        super().__init__(page)
        self._col = None
        self._config = {}
        self._pool = []
        self._items = []
        self._ensured = False
        self._points = dict(CHEST_POINTS_DEFAULTS)

    # ---------------- 数据层 ----------------
    def _ensure_schema(self):
        if self._ensured:
            return
        try:
            self.db.execute_batch_statements(list(_ENSURE_DDL))
            self._ensured = True
        except Exception as exc:
            print(f"[pet_chest] ensure_schema fail: {exc}")

    def _load(self):
        self._ensure_schema()
        config = {}
        for row in self.db.fetch_all(
                "SELECT config_key, config_value FROM pet_chest_config") or []:
            config[str(row.get("config_key") or "")] = str(
                row.get("config_value") or "")
        rows = self.db.fetch_all(
            "SELECT reward_id, item_id, item_name, min_quantity, max_quantity, "
            "weight, enabled, sort_order FROM pet_chest_reward_pool "
            "ORDER BY sort_order, reward_id") or []
        pool = [dict(
            reward_id=_safe_int(r.get("reward_id"), 0, 0),
            item_id=_safe_int(r.get("item_id"), 0, 0),
            item_name=str(r.get("item_name") or ""),
            min_quantity=_safe_int(r.get("min_quantity"), 1, 1),
            max_quantity=_safe_int(r.get("max_quantity"), 1, 1),
            weight=max(0.0, _safe_float(r.get("weight"), 0.0)),
            enabled=_safe_int(r.get("enabled"), 1, 0),
            sort_order=_safe_int(r.get("sort_order"), 0, 0),
        ) for r in rows]
        items = []
        try:
            for r in self.db.fetch_all(
                    "SELECT id, name FROM items ORDER BY id") or []:
                item_id = _safe_int(r.get("id"), 0, 0)
                if item_id > 0:
                    items.append({"id": item_id,
                                  "name": str(r.get("name") or "")})
        except Exception as exc:
            print(f"[pet_chest] load items fail: {exc}")
        self._config, self._pool, self._items = config, pool, items
        # 宝匣点数产出（从「孵化室」后台迁来，仍落在 pet_game_config/incub 组）
        points = dict(CHEST_POINTS_DEFAULTS)
        try:
            rows2 = self.db.fetch_all(
                "SELECT config_key, config_value FROM pet_game_config "
                "WHERE group_name=? AND config_key IN "
                "('chest_points_per_question_english',"
                " 'chest_points_per_question_guoxue',"
                " 'chest_points_per_volume_cihai', 'chest_points_per_chest')",
                (CHEST_POINTS_GROUP,)) or []
            for row in rows2:
                key = str(row.get("config_key") or "")
                if key in points:
                    points[key] = float(row.get("config_value") or 0)
        except Exception as exc:
            print(f"[pet_chest] load chest points fail: {exc}")
        self._points = points

    def _write_config(self, values: dict):
        statements = []
        for key, value in values.items():
            statements.append((
                "INSERT OR REPLACE INTO pet_chest_config "
                "(config_key, config_value, updated_at) "
                "VALUES (?, ?, CURRENT_TIMESTAMP)", (key, str(value))))
        errors = self.db.execute_batch_statements(statements) or []
        if errors:
            raise RuntimeError("；".join(errors)[:120])

    def _save_rule(self, draw_count, distinct):
        self._write_config({
            "draw_count": draw_count,
            "distinct_items": "1" if distinct else "0",
        })

    # ---------------- 贪心连环 ----------------
    def _chain_enabled(self) -> bool:
        raw = str(self._config.get("chain_enabled") or "1").strip().lower()
        return raw not in ("0", "false", "no", "off", "")

    def _chain_layers(self) -> int:
        value = _safe_int(self._config.get("chain_max_layers"), CHAIN_DEFAULT_LAYERS, 2)
        return max(CHAIN_MIN_LAYERS, min(CHAIN_MAX_LAYERS, value))

    def _chain_mode(self) -> str:
        raw = str(self._config.get("chain_extra_mode") or "small").strip().lower()
        return "same" if raw == "same" else "small"

    def _chain_pcts_text(self) -> str:
        return str(self._config.get("chain_boom_pcts") or CHAIN_DEFAULT_PCTS)

    def _chain_boom_all(self) -> bool:
        raw = str(self._config.get("chain_boom_all") or "1").strip().lower()
        return raw not in ("0", "false", "no", "off", "")

    def _chain_mult_cap(self) -> int:
        """层数倍率上限：0=按层数不封顶，1=关闭倍率，N=最多 N 倍。"""
        return max(0, min(9, _safe_int(self._config.get("chain_mult_cap"), 0, 0)))

    @staticmethod
    def _parse_pcts(raw):
        """把 "25，45 , 70" 解析成 [25,45,70]；非法抛 ValueError。"""
        parts = [p.strip() for p in str(raw or "").replace("，", ",")
                 .replace(" ", ",").split(",") if p.strip()]
        if not parts:
            raise ValueError("爆仓率至少要填 1 个数，例如 25,45,70")
        values = []
        for part in parts:
            try:
                number = float(part)
            except (TypeError, ValueError):
                raise ValueError(f"爆仓率里有非法值：{part}")
            values.append(max(0, min(95, int(round(number)))))
        return values

    def _chain_pct_detail(self, layers=None, pcts=None):
        """逐层映射文案，供列表卡与弹窗提示共用。"""
        layers = layers if layers is not None else self._chain_layers()
        pcts = pcts if pcts is not None else self._parse_pcts(
            self._chain_pcts_text())
        items = [f"第 2 层 {pcts[0]}%"]
        for i in range(3, layers + 1):
            items.append(f"第 {i} 层 {pcts[min(i - 2, len(pcts) - 1)]}%")
        return "第 1 层必得 0%，" + "、".join(items)

    def _save_chain(self, enabled, layers, pcts, mode, boom_all=True, mult_cap=0):
        self._write_config({
            "chain_enabled": "1" if enabled else "0",
            "chain_max_layers": int(layers),
            "chain_boom_pcts": ",".join(str(v) for v in pcts),
            "chain_extra_mode": mode,
            "chain_boom_all": "1" if boom_all else "0",
            "chain_mult_cap": str(int(mult_cap or 0)),
        })

    def _edit_chain(self, e=None):
        fields = [
            ("开启贪心连环", "enabled", "是" if self._chain_enabled() else "否",
             ["是", "否"]),
            ("最多层数（2–6）", "layers", str(self._chain_layers()),
             [str(i) for i in range(CHAIN_MIN_LAYERS, CHAIN_MAX_LAYERS + 1)]),
            ("各层爆仓率%", "pcts", self._chain_pcts_text(), "text"),
            ("额外件口径", "mode",
             "全奖池区间随机" if self._chain_mode() == "same" else "低档位+最小份",
             ["低档位+最小份", "全奖池区间随机"]),
            ("砸爆整手全没收", "boom_all",
             "是" if self._chain_boom_all() else "否", ["是", "否"]),
            ("层数倍率上限（0=按层数，1=关闭）", "mult_cap",
             str(self._chain_mult_cap()), "text"),
        ]

        def submit(data):
            try:
                layers = int(str(data.get("layers") or "").strip())
            except (TypeError, ValueError):
                self.snack("层数只能填 2–6 的整数", "error")
                return
            if not CHAIN_MIN_LAYERS <= layers <= CHAIN_MAX_LAYERS:
                self.snack("层数只能填 2–6 的整数", "error")
                return
            try:
                pcts = self._parse_pcts(data.get("pcts"))
            except ValueError as exc:
                self.snack(str(exc), "error")
                return
            enabled = str(data.get("enabled") or "是").strip() == "是"
            mode = "same" if str(data.get("mode") or "") == "全奖池区间随机" \
                else "small"
            boom_all = str(data.get("boom_all") or "是").strip() == "是"
            try:
                mult_cap = int(str(data.get("mult_cap") or "0").strip())
            except (TypeError, ValueError):
                self.snack("倍率上限只能填 0–9 的整数（0=按层数，1=关闭）", "error")
                return
            if not 0 <= mult_cap <= 9:
                self.snack("倍率上限只能填 0–9 的整数（0=按层数，1=关闭）", "error")
                return
            try:
                detail = self._chain_pct_detail(layers, pcts)
                self._save_chain(enabled, layers, pcts, mode, boom_all, mult_cap)
            except Exception as exc:
                self.snack(f"保存失败：{exc}", "error")
                return
            self.snack(f"已保存连环设置：{detail}", "success")
            self._refresh_now()

        self.form_dialog("贪心连环设置", fields, submit, content_height=400)

    # ---------------- 视图 ----------------
    def build(self):
        self._col = ft.Column(spacing=8, expand=True,
                              scroll=ft.ScrollMode.ADAPTIVE)
        return self._col

    async def load_data(self):
        try:
            await asyncio.to_thread(self._load)
        except Exception as exc:
            self._col.controls = [self._empty(f"加载失败：{exc}")]
            self.page.update()
            return
        self._render()

    def _draw_count(self) -> int:
        value = _safe_int(self._config.get("draw_count"), CHEST_DEFAULT_DRAW, 1)
        return max(1, min(CHEST_MAX_DRAW, value))

    def _distinct(self) -> bool:
        raw = str(self._config.get("distinct_items") or "1").strip().lower()
        return raw not in ("0", "false", "no", "off", "")

    def _enabled_total(self) -> float:
        return sum(max(0.0, r["weight"]) for r in self._pool if r["enabled"])

    def _render(self):
        draw_count = self._draw_count()
        distinct = self._distinct()
        enabled = [r for r in self._pool if r["enabled"]]
        total = self._enabled_total()

        rule_text = (f"每箱抽出 {draw_count} 种"
                     f"（同箱{'不重复' if distinct else '可重复'}）")
        rule_card = self._card(ft.Column([
            ft.Row([
                ft.Icon(ft.Icons.CARD_GIFTCARD, size=18,
                        color=ft.Colors.ORANGE_700),
                ft.Text("抽取规则", size=14, weight=ft.FontWeight.W_600,
                        color=ft.Colors.GREY_800, expand=True),
                self._action_button("修改", ft.Icons.EDIT, self._edit_rule,
                                    ft.Colors.BLUE_600),
            ], spacing=6),
            ft.Text(rule_text, size=13, color=ft.Colors.GREY_700),
            ft.Text(f"奖池 {len(self._pool)} 项 · 启用 {len(enabled)} 项 · "
                    f"总权重 {total:.0f}；保存后新开箱立即生效",
                    size=11, color=ft.Colors.GREY_500),
        ], spacing=4))

        try:
            chain_detail = self._chain_pct_detail()
            chain_ok = True
        except ValueError as exc:
            chain_detail = f"爆仓率配置有问题：{exc}"
            chain_ok = False
        points = self._points or dict(CHEST_POINTS_DEFAULTS)
        points_card = self._card(ft.Column([
            ft.Row([
                ft.Icon(ft.Icons.STARS, size=18, color=ft.Colors.TEAL_700),
                ft.Text("宝匣点数产出", size=14, weight=ft.FontWeight.W_600,
                        color=ft.Colors.GREY_800, expand=True),
                self._action_button("修改", ft.Icons.EDIT, self._edit_points,
                                    ft.Colors.BLUE_600),
            ], spacing=6),
            ft.Text(
                f"英语 {points.get('chest_points_per_question_english', 0.2):g} / "
                f"国学 {points.get('chest_points_per_question_guoxue', 0.2):g} 点每题 · "
                f"辞海 {points.get('chest_points_per_volume_cihai', 6.0):g} 点每卷",
                size=13, color=ft.Colors.GREY_700),
            ft.Text(
                f"{points.get('chest_points_per_chest', 100.0):g} 点换 1 箱"
                "（答题攒点，攒满自动进宝匣；开箱不扣点）",
                size=11, color=ft.Colors.GREY_500),
        ], spacing=4))

        chain_on = self._chain_enabled()
        chain_card = self._card(ft.Column([
            ft.Row([
                ft.Icon(ft.Icons.BOLT, size=18, color=ft.Colors.AMBER_700),
                ft.Text("贪心连环", size=14, weight=ft.FontWeight.W_600,
                        color=ft.Colors.GREY_800, expand=True),
                self._action_button("修改", ft.Icons.EDIT, self._edit_chain,
                                    ft.Colors.BLUE_600),
            ], spacing=6),
            ft.Text(f"{'已开启' if chain_on else '已关闭'} · 最多 "
                    f"{self._chain_layers()} 层 · "
                    f"额外件{'全奖池区间随机' if self._chain_mode() == 'same' else '低档位+最小份'} · "
                    f"{'砸爆整手全没' if self._chain_boom_all() else '砸爆只吞本层'}",
                    size=13, color=ft.Colors.GREY_700),
            ft.Text(
                "层数倍率：关闭"
                if self._chain_mult_cap() == 1 else
                (f"层数倍率：第 N 层 ×N，封顶 ×{self._chain_mult_cap()}"
                 if self._chain_mult_cap() > 1 else
                 "层数倍率：第 N 层 ×N（不封顶）"),
                size=12, color=ft.Colors.GREY_600),
            ft.Text(chain_detail, size=11,
                    color=ft.Colors.RED_600 if not chain_ok
                    else ft.Colors.GREY_500),
        ], spacing=4))
        if not chain_on:
            chain_card.bgcolor = ft.Colors.GREY_100

        toolbar = ft.Row([
            ft.Text("奖池与开出率", size=14, weight=ft.FontWeight.W_600,
                    color=ft.Colors.GREY_800, expand=True),
            self._action_button("新增道具", ft.Icons.ADD,
                                lambda e: self._edit_reward(None),
                                ft.Colors.GREEN_600),
            self._action_button("恢复默认", ft.Icons.RESTORE,
                                lambda e: self._restore_defaults(),
                                ft.Colors.ORANGE_700),
        ], spacing=6)

        controls = [rule_card, ft.Container(height=2), points_card,
                    ft.Container(height=2), chain_card,
                    ft.Container(height=2), toolbar]
        if not self._pool:
            controls.append(self._empty("奖池为空，点「恢复默认」载入内置 7 项奖励"))
        else:
            for idx, reward in enumerate(self._pool):
                controls.append(
                    self._pool_row(reward, total, idx))
        controls.append(ft.Text(
            "开出率＝权重 ÷ 启用项总权重；同箱不重复时第二次起按剩余池重算，"
            "列表显示的是每箱首抽的概率。权重改 0 或停用即退出抽奖池。",
            size=11, color=ft.Colors.GREY_500))
        self._col.controls = controls
        self.page.update()

    # ---------------- 宝匣点数产出（原孵化后台，已迁入） ----------------
    def _edit_points(self, e=None):
        points = self._points or dict(CHEST_POINTS_DEFAULTS)

        def submit(data):
            try:
                english = _safe_float(data.get("pt_eng"), -1)
                guoxue = _safe_float(data.get("pt_guo"), -1)
                cihai = _safe_float(data.get("pt_cihai"), -1)
                per_chest = _safe_int(data.get("pt_per"), 0, 0)
            except Exception:
                self.snack("请填数字", "error")
                return
            if not (0 <= english <= 100):
                self.snack("英语每题给点需在 0–100 之间", "error")
                return
            if not (0 <= guoxue <= 100):
                self.snack("国学每题给点需在 0–100 之间", "error")
                return
            if not (0 <= cihai <= 1000):
                self.snack("辞海每卷给点需在 0–1000 之间", "error")
                return
            if english <= 0 and guoxue <= 0 and cihai <= 0:
                self.snack("三科给点都是 0，答题将永远攒不出宝匣", "error")
                return
            if not (1 <= per_chest <= 100000):
                self.snack("多少点换 1 箱需在 1–100000 之间", "error")
                return
            values = {
                "chest_points_per_question_english": round(english, 4),
                "chest_points_per_question_guoxue": round(guoxue, 4),
                "chest_points_per_volume_cihai": round(cihai, 4),
                "chest_points_per_chest": per_chest,
            }
            try:
                for key, value in values.items():
                    self.db.execute(
                        "INSERT INTO pet_game_config (group_name, config_key,"
                        " config_value, updated_at) VALUES (?,?,?,"
                        " CURRENT_TIMESTAMP) ON CONFLICT(group_name, config_key)"
                        " DO UPDATE SET config_value=excluded.config_value,"
                        " updated_at=excluded.updated_at",
                        (CHEST_POINTS_GROUP, key, str(value)))
            except Exception as exc:
                self.snack(f"保存失败: {exc}", "error")
                return
            self._points = dict(values)
            self._render()
            self.snack(f"宝匣点数已保存：英语 {english:g}/题、国学 {guoxue:g}/题、"
                       f"辞海 {cihai:g}/卷，{per_chest} 点换 1 箱")

        self.form_dialog("宝匣点数产出", [
            ("英语每题给点", "pt_eng",
             float(points.get("chest_points_per_question_english", 0.2)), "number"),
            ("国学每题给点", "pt_guo",
             float(points.get("chest_points_per_question_guoxue", 0.2)), "number"),
            ("辞海每卷给点", "pt_cihai",
             float(points.get("chest_points_per_volume_cihai", 6.0)), "number"),
            ("多少点换 1 箱", "pt_per",
             int(float(points.get("chest_points_per_chest", 100.0))), "number"),
        ], submit, content_height=380)

    def _pool_row(self, reward, total, idx):
        name = reward["item_name"] or f"道具#{reward['item_id']}"
        chance = _chance_text(reward["weight"] if reward["enabled"] else 0.0, total)
        qty = (f"{reward['min_quantity']}~{reward['max_quantity']}"
               if reward["min_quantity"] != reward["max_quantity"]
               else str(reward["min_quantity"]))
        subtitle = (f"#{reward['item_id']} · 数量 {qty} · 权重 "
                    f"{reward['weight']:g}")
        bg = ft.Colors.WHITE if idx % 2 == 0 else ft.Colors.GREY_50
        if not reward["enabled"]:
            bg = ft.Colors.GREY_100
        trailing = ft.Row([
            ft.Text(chance, size=12, weight=ft.FontWeight.W_600,
                    color=ft.Colors.ORANGE_700 if reward["enabled"]
                    else ft.Colors.GREY_400),
            self._onoff_chip(reward["enabled"], "启用", "停用"),
            self._icon_button(ft.Icons.DELETE_OUTLINE,
                              lambda e, rid=reward["reward_id"]:
                              self._delete_reward(rid),
                              ft.Colors.RED_400),
        ], spacing=6, tight=True)
        left = ft.Container(
            content=ft.Column([
                ft.Text(name, size=13, weight=ft.FontWeight.W_500,
                        color=ft.Colors.GREY_900),
                ft.Text(subtitle, size=11, color=ft.Colors.GREY_600),
            ], spacing=2),
            expand=True,
            on_click=lambda e, r=reward: self._edit_reward(r),
        )
        return ft.Container(
            content=ft.Row([left, trailing], spacing=6,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
            padding=ft.padding.symmetric(horizontal=10, vertical=8),
            border_radius=8,
            bgcolor=bg,
        )

    # ---------------- 交互 ----------------
    def _refresh_now(self, msg=None):
        """保存后立刻回读云端并重绘（调用方已在线程里，直接同步读）。"""
        try:
            self._load()
            self._render()
        except Exception as exc:
            self.snack(f"刷新失败：{exc}", "error")
            return
        if msg:
            self.snack(msg)


    def _edit_rule(self, e=None):
        draw_options = [str(i) for i in range(1, CHEST_MAX_DRAW + 1)]
        fields = [
            ("每箱抽出几种（1–5）", "draw_count", str(self._draw_count()),
             draw_options),
            ("同箱是否不重复", "distinct", "是" if self._distinct() else "否",
             ["是", "否"]),
        ]

        def submit(data):
            raw = str(data.get("draw_count") or "").strip()
            if raw not in [str(i) for i in range(1, CHEST_MAX_DRAW + 1)]:
                self.snack(f"每箱抽取数量只能是 1–{CHEST_MAX_DRAW} 的整数",
                           "error")
                return
            draw_count = int(raw)
            enabled = len([r for r in self._pool if r["enabled"]])
            if enabled and draw_count > enabled:
                self.snack(f"启用道具只有 {enabled} 项，抽取数量不能超过它",
                           "error")
                return
            distinct = str(data.get("distinct") or "是").strip() == "是"
            try:
                self._save_rule(draw_count, distinct)
            except Exception as exc:
                self.snack(f"保存失败：{exc}", "error")
                return
            self.snack(
                f"已保存：每箱 {draw_count} 种、"
                f"同箱{'不重复' if distinct else '可重复'}")
            self._refresh_now()

        self.form_dialog("抽取规则", fields, submit, content_height=280)

    def _item_options(self):
        options = []
        for item in self._items:
            options.append(f"{item['id']} {item['name']}")
        return options

    def _edit_reward(self, reward=None):
        reward = dict(reward or {})
        options = self._item_options()
        current = ""
        if reward.get("item_id"):
            label = f"{reward['item_id']} {reward['item_name']}"
            if label not in options:
                options.insert(0, label)
            current = label
        elif options:
            current = options[0]
        fields = [
            ("道具（ID 名称）", "item", current, options),
            ("最小数量", "min_quantity",
             str(reward.get("min_quantity") or 1), "number"),
            ("最大数量", "max_quantity",
             str(reward.get("max_quantity") or reward.get("min_quantity") or 1),
             "number"),
            ("权重（相对，越大越容易出）", "weight",
             str(reward.get("weight") if reward else 10), "number"),
            ("状态", "enabled",
             "启用" if int(reward.get("enabled", 1) or 0) else "停用",
             ["启用", "停用"]),
        ]

        def submit(data):
            raw_item = str(data.get("item") or "").strip()
            if not raw_item:
                self.snack("请选择道具", "error")
                return
            parts = raw_item.split(" ", 1)
            item_id = _safe_int(parts[0], 0, 0)
            if item_id <= 0:
                self.snack("道具格式应为「ID 名称」", "error")
                return
            name = parts[1].strip() if len(parts) > 1 else ""
            min_qty = _safe_int(data.get("min_quantity"), 1, 1)
            max_qty = _safe_int(data.get("max_quantity"), min_qty, 1)
            if max_qty < min_qty:
                self.snack("最大数量不能小于最小数量", "error")
                return
            weight = _safe_float(data.get("weight"), -1.0)
            if weight <= 0:
                self.snack("权重必须大于 0，否则永远抽不到", "error")
                return
            enabled = 1 if str(data.get("enabled") or "启用") == "启用" else 0
            # sort_order=0 是合法的第一个位置，用 or 会把它顶到最后，改判 None
            raw_sort = reward.get("sort_order")
            sort_order = (int(raw_sort) if raw_sort is not None
                          else len(self._pool))
            try:
                if reward.get("reward_id"):
                    self.db.execute(
                        "UPDATE pet_chest_reward_pool SET item_id=?, item_name=?, "
                        "min_quantity=?, max_quantity=?, weight=?, enabled=?, "
                        "sort_order=?, updated_at=CURRENT_TIMESTAMP "
                        "WHERE reward_id=?",
                        [item_id, name, min_qty, max_qty, weight, enabled,
                         sort_order, int(reward["reward_id"])])
                else:
                    self.db.execute(
                        "INSERT INTO pet_chest_reward_pool "
                        "(item_id, item_name, min_quantity, max_quantity, weight, "
                        "enabled, sort_order, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, "
                        "CURRENT_TIMESTAMP)",
                        [item_id, name, min_qty, max_qty, weight, enabled,
                         sort_order])
            except Exception as exc:
                self.snack(f"保存失败：{exc}", "error")
                return
            self.snack(f"已保存：{name or item_id} 权重 {weight:g}")
            self._refresh_now()

        self.form_dialog("编辑宝匣奖励" if reward.get("reward_id") else "新增宝匣奖励",
                         fields, submit, content_height=380)

    def _delete_reward(self, reward_id):
        reward = next((r for r in self._pool
                       if r["reward_id"] == reward_id), None)
        if not reward:
            return
        name = reward["item_name"] or f"#{reward['item_id']}"

        def do_delete():
            try:
                self.db.execute(
                    "DELETE FROM pet_chest_reward_pool WHERE reward_id=?",
                    [int(reward_id)])
            except Exception as exc:
                self.snack(f"删除失败：{exc}", "error")
                return
            self.snack(f"已删除：{name}")
            self._refresh_now()

        self.confirm_dialog("删除奖励",
                            f"确定把「{name}」从宝匣奖池里移除吗？",
                            do_delete)

    def _restore_defaults(self):
        def do_restore():
            statements = [("DELETE FROM pet_chest_reward_pool", ())]
            for idx, reward in enumerate(DEFAULT_REWARDS):
                statements.append((
                    "INSERT INTO pet_chest_reward_pool "
                    "(item_id, item_name, min_quantity, max_quantity, weight, "
                    "enabled, sort_order, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 1, ?, CURRENT_TIMESTAMP, "
                    "CURRENT_TIMESTAMP)",
                    (reward["item_id"], reward["item_name"],
                     reward["min_quantity"], reward["max_quantity"],
                     reward["weight"], idx)))
            for key, value in (("draw_count", CHEST_DEFAULT_DRAW),
                               ("distinct_items", "1"),
                               ("pool_seeded", "1")):
                statements.append((
                    "INSERT OR REPLACE INTO pet_chest_config "
                    "(config_key, config_value, updated_at) "
                    "VALUES (?, ?, CURRENT_TIMESTAMP)", (key, str(value))))
            errors = self.db.execute_batch_statements(statements) or []
            if errors:
                self.snack(f"恢复失败：{'；'.join(errors)[:100]}", "error")
                return
            self.snack("已恢复内置 7 项奖池（每箱 2 种、不重复），连环设置保持不变")
            self._refresh_now()

        self.confirm_dialog(
            "恢复默认奖池",
            "只重置奖池与抽取规则（内置 7 项、每箱 2 种不重复）；"
            "贪心连环的开关、层数、各层爆率、额外件口径、"
            "整手没收开关、倍率上限都保持当前设置。确定继续？",
            do_restore)
