# pages/admin/incubation_config.py
"""孵化室配置（后台第一批）：房间等级、仓体、蛋种、照料。

写入云端 ``pet_game_config``（group_name='incub'）与 ``pet_egg_type_config``；
游戏侧 ``pet_config.py`` 每 60 秒读回并贴回 ``incubation_service`` 的模块常量，
表缺失/值非法时自动回退代码默认值。

生效口径（面板顶部同样提示）：
- 蛋种时长只对之后新入孵的蛋生效，正在孵的蛋按落库时 duration 走，不倒算。
- 房间锚点改小属平衡回调，已有等级立刻按新曲线算，保存前会二次确认。
- 照料概率/比例对下一次触发生效，已挂起的照料事件不重算。
"""
import asyncio
import json

import flet as ft

from pages.admin.base import AdminBaseTab

GROUP = "incub"

# 与云端种子一致的代码默认值，用于「恢复默认」。
DEFAULTS = {
    "room_max_level": 100,
    "room_anchors": [
        {"level": 1, "unlocked": 1, "speed": 2.0, "shards": 5.0, "skin": "初始温室"},
        {"level": 10, "unlocked": 2, "speed": 10.0, "shards": 20.0, "skin": "银纹温室"},
        {"level": 30, "unlocked": 2, "speed": 20.0, "shards": 40.0, "skin": "银纹温室"},
        {"level": 50, "unlocked": 3, "speed": 32.0, "shards": 65.0, "skin": "霜光温室"},
        {"level": 75, "unlocked": 3, "speed": 48.0, "shards": 95.0, "skin": "霜光温室"},
        {"level": 100, "unlocked": 3, "speed": 65.0, "shards": 130.0, "skin": "星辉温室"},
    ],
    "upgrade_cost_multiplier": 1.5,
    "room_cost_bases": {"lt10": 28, "lt30": 28, "lt50": 29, "ge50": 40},
    "hatch_speed_cap": 120.0,
    "pod_tiers": {
        "1": {"speed": 0, "upgrade_cost": 480, "queue": 1,
              "accepts": ["normal"], "shard_bonus": {}},
        "2": {"speed": 10, "upgrade_cost": 1170, "queue": 3,
              "accepts": ["normal", "silver"], "shard_bonus": {"silver": 5.0}},
        "3": {"speed": 20, "upgrade_cost": 0, "queue": 5,
              "accepts": ["normal", "silver", "gold"],
              "shard_bonus": {"silver": 5.0, "gold": 10.0}},
    },
    "gold_egg_min_room_level": 50,
    "care_time_ratio": [0.01, 0.04],
    "care_time_bonus_cap": 1.2,
    "care_event_chance": 0.35,
    "care_event_timeout_minutes": 10,
    "care_event_cooldown_ratio": 0.3,
    "care_event_abandon_gap_minutes": 30,
    "care_kit_grant": 1,
    # ---- 第二批：腐烂与碎蛋 / 蛋巢与四宝 / 暖巢补给 ----
    "spoil_days": {"normal": 30, "silver": 30, "gold": 30},
    "corrupt_ratio": [0.5, 0.7],
    "egg_break_fragment_ratio": [0.5, 0.85],
    "egg_break_liquid_ranges": {"normal": [1, 3], "silver": [3, 5], "gold": [6, 9]},
    "care_base_cap": {"normal": 1, "silver": 2, "gold": 3},
    "egg_nest_bands": [[1, 19, 12, 6, 0.08, 0.0],
                       [20, 49, 8, 9, 0.15, 0.03],
                       [50, 100, 6, 12, 0.22, 0.1]],
    "nest_base_durability": 100,
    "nest_wear_ranges": {"normal": [4, 8], "silver": [9, 15], "gold": [18, 30]},
    "nest_fixture_repair_limit": 3,
    "nest_refine_shard_range": [3, 10],
    "nest_repair_items_per_repair": 1,
    "nest_repair_base_minutes": {"lifesource": 20, "eggdraw": 15,
                                 "cleansand": 10, "bell": 25},
    "nest_repair_bonus_cap": 0.65,
    "nest_repair_durability_threshold": 50,
    "nest_shop_price_diamonds": 1,
    "claim_grace_minutes": 10,
    "starter_fragments": 100,
    "starter_eggs": 2,
    "slot_unlock_gifts": {"2": {"egg_key": "normal", "diamonds": 2},
                          "3": {"egg_key": "silver", "diamonds": 2}},
    "nest_cycle_days": 7,
    "nest_milestone_days": 30,
    "nest_daily_bell": 1,
    "nest_cycle_rewards": {
        "1": {"fragments": 8, "egg_liquid": 2, "mist": 0, "bells": 0},
        "2": {"fragments": 10, "egg_liquid": 2, "mist": 0, "bells": 0},
        "3": {"fragments": 0, "egg_liquid": 2, "mist": 1, "bells": 0},
        "4": {"fragments": 10, "egg_liquid": 2, "mist": 0, "bells": 0},
        "5": {"fragments": 0, "egg_liquid": 0, "mist": 1, "bells": 1},
        "6": {"fragments": 12, "egg_liquid": 3, "mist": 0, "bells": 0},
        "7": {"fragments": 0, "egg_liquid": 0, "mist": 2, "bells": 1},
    },
    "nest_starter_rewards": {"fragments": 15, "egg_liquid": 4, "mist": 1, "bells": 1},
    "nest_milestone_rewards": {"fragments": 30, "egg_liquid": 5, "mist": 0, "bells": 3},
    # ---- 第三批：灵宠成长 / 天赋成色 / 评分 ----
    "quality_coeff": {"normal": 0.75, "silver": 0.9, "gold": 1.05},
    "quality_base_coeff": {"normal": 1.0, "silver": 1.12, "gold": 1.25},
    "quality_star_cap": {"normal": 3, "silver": 4, "gold": 5},
    "star_coeff": {"1": 1.0, "2": 1.1, "3": 1.2, "4": 1.3, "5": 1.4},
    "mutation_coeff": 1.1,
    "pet_level_max": 20,
    "pet_level_exp_table": [70, 90, 125, 160, 200, 245, 295, 350, 410, 475,
                            545, 620, 700, 785, 875, 970, 1070, 1175, 1290],
    "star_soul_cost": {"1": 1, "2": 2, "3": 4, "4": 8},
    "talent_grade_bands": [[80, 89], [90, 96], [97, 103], [104, 111], [112, 120]],
    "talent_open_grade_weights": {"1": 30.0, "2": 28.0, "3": 22.0,
                                  "4": 14.0, "5": 6.0},
    "talent_grade_value_coeff": {"1": 0.68, "2": 0.84, "3": 1.0,
                                 "4": 1.18, "5": 1.4},
    "talent_grade_tier_spread": 0.12,
    "score_weights": {"quality": 0.1, "star": 0.15, "level": 0.1, "stats": 0.25,
                      "talents": 0.2, "fate": 0.1, "mutation": 0.05, "bond": 0.05},
    "stat_caps": {"care": 0.45, "hatch": 0.45, "repair": 0.45, "endurance": 120.0},
    "score_grade_thresholds": [820.0, 680.0, 550.0, 400.0],
    "quality_component": {"normal": 0.25, "silver": 0.61, "gold": 1.0},
    # ---- 第四批：灵犀 / 亲密度 / 默契 / 喂养 ----
    "affinity_max": 100,
    "spirit_max": 100,
    "spirit_bell_gain": 5,
    "spirit_tier_caps": [39, 79, 99, 100],
    "spirit_tier_mult": [1.0, 1.04, 1.08, 1.12],
    "spirit_tier_contribution": [0.0, 0.014, 0.028, 0.042],
    "rapport_max": 5,
    "rapport_gain_bonus": 2,
    "rapport_bond_pct": 4.0,
    "bond_bonus_max": 20.0,
    "feed_items": {
        "觅宠月芽穗": {"gain_low": 2, "gain_high": 5, "price": 30},
        "觅宠赤霞肉羹": {"gain_low": 2, "gain_high": 5, "price": 35},
        "觅宠星梦果": {"gain_low": 3, "gain_high": 6, "price": 40},
        "觅宠云梦灵露": {"gain_low": 3, "gain_high": 7, "price": 45},
        "觅宠云绒球": {"gain_low": 5, "gain_high": 10, "price": 50},
        "觅宠清心铃": {"gain_low": 6, "gain_high": 11, "price": 55},
        "觅宠云梦匣": {"gain_low": 7, "gain_high": 12, "price": 60},
        "觅宠追光镜": {"gain_low": 8, "gain_high": 14, "price": 65},
        "觅宠九转梦果": {"gain_low": 18, "gain_high": 30, "price": 80},
        "觅宠烈风晶": {"gain_low": 16, "gain_high": 28, "price": 85},
        "觅宠流星露": {"gain_low": 15, "gain_high": 25, "price": 90},
        "觅宠星辉露": {"gain_low": 15, "gain_high": 25, "price": 95},
    },
    "feed_universal": {"gain_low": 20, "gain_high": 30},
    "bond_item_prices": {"觅宠结缘信物": 100, "觅宠灵契书": 100},
    # ---- 第五批：本命 12 生肖
    "fate_values": {
        "1": [1, 1, 1, 2, 2, 2, 2],
        "2": [1, 1, 1, 2, 2, 3, 4],
        "3": [2, 3, 4, 5, 6, 7, 8],
        "4": [0.02, 0.02, 0.03, 0.03, 0.04, 0.04, 0.05],
        "5": [0.03, 0.04, 0.05, 0.06, 0.07, 0.08, 0.1],
        "6": [0.03, 0.038, 0.046, 0.054, 0.062, 0.07, 0.08],
        "7": [-0.02, -0.03, -0.04, -0.05, -0.06, -0.08, -0.1],
        "8": [0.02, 0.03, 0.04, 0.05, 0.06, 0.07, 0.08],
        "9": [0.2, 0.23, 0.26, 0.3, 0.33, 0.36, 0.4],
        "10": [1, 1, 1, 2, 2, 2, 3],
        "11": [30, 35, 40, 45, 50, 55, 60],
        "12": [0.01, 0.012, 0.014, 0.016, 0.018, 0.02, 0.024],
    },
    "fate_talent_requirements": {"2": "peiban", "4": "peiban", "5": "ruizhi"},
    "fate_tier_starts": [3, 5, 7, 9, 12],
    "fate_quality_bonus": {"normal": 0, "silver": 1, "gold": 2},
    # ---- 第五批补充：觅宠境 / 灵印 ----
    "meet_grove_limit": 20,
    "meet_grove_hours": 48,
    "meet_lost_weight": 62,
    "meet_death_weight": 38,
    "death_drop_chance": 1.0,
    "death_drop_quantity": 3,
    "lost_feed_drop_quantity": 1,
    "insignia_coeff": 1.2,
    # ---- 第六批：时享卡
    "time_card_seconds_per_card": 600,
    "time_card_max_cards": 10,
    "time_card_pool_max": 9999,
    "time_card_online_rate": 1.5,
    "time_card_offline_rate": 0.3,
    "time_card_rate_divisor": 2880.0,
    "time_card_stale_reserve_seconds": 600,
    "time_card_online_max_gap_seconds": 180,
    "time_card_wd_sessions": 1,
    "time_card_wd_per_session": 1,
    "time_card_wd_cards": 1,
    "time_card_rest_sessions": 2,
    "time_card_rest_per_session": 3,
    "time_card_rest_cards": 6,
    # ---- 第六批：灵露与蛋壳调露
    "mist_seconds_per_unit": 600,
    "mist_max_units": 6,
    "mist_craft_shell_cost": 20,
    "mist_craft_liquid_cost": 5,
    "mist_craft_daily_limit": 1,
    "mist_craft_min_room_level": 100,
    "mist_craft_min_pod_tier": 3,
    # ---- 第六批：宝匣点数
    "chest_points_per_question_english": 0.2,
    "chest_points_per_question_guoxue": 0.2,
    "chest_points_per_volume_cihai": 6.0,
    "chest_points_per_chest": 100,
    # ---- 第七批：收蛋变异
    "mutation_base_chance": {"normal": 0.004, "silver": 0.008, "gold": 0.012},
    "mutation_care_pp": 0.003,
}

EGG_DEFAULTS = {
    "normal": dict(name="普通蛋", minutes=1440, shards=24, tier_required=1,
                   extra_beans=2, diamond_chance=0.0, return_egg_chance=0.01, exp=10),
    "silver": dict(name="银纹蛋", minutes=4320, shards=72, tier_required=2,
                   extra_beans=4, diamond_chance=0.04, return_egg_chance=0.02, exp=20),
    "gold": dict(name="金纹蛋", minutes=10080, shards=168, tier_required=3,
                 extra_beans=8, diamond_chance=0.08, return_egg_chance=0.04, exp=40),
}
EGG_ORDER = ("normal", "silver", "gold")
EGG_COLORS = {"normal": ft.Colors.BROWN_400, "silver": ft.Colors.BLUE_GREY_400,
              "gold": ft.Colors.AMBER_600}
POD_NAMES = {1: "普通仓", 2: "银辉仓", 3: "金辉仓"}
EGG_NAME = {"normal": "普通蛋", "silver": "银纹蛋", "gold": "金纹蛋"}
FIXTURE_NAMES = {"lifesource": "灵气石", "eggdraw": "引蛋草",
                 "cleansand": "护巢砂", "bell": "守巢铃"}
# ---- 第三批：灵宠成长 / 成色 / 评分
PET_QUALITY_CN = {"normal": "普通", "silver": "银", "gold": "金"}
GRADE_CN = {1: "粗", 2: "精", 3: "极", 4: "珍", 5: "神"}
SCORE_WEIGHT_KEYS = ("quality", "star", "level", "stats",
                     "talents", "fate", "mutation", "bond")
SCORE_WEIGHT_CN = {"quality": "品质", "star": "星级", "level": "等级",
                   "stats": "四维", "talents": "天赋", "fate": "本命",
                   "mutation": "变异", "bond": "羁绊"}
STAT_CAP_KEYS = ("care", "hatch", "repair", "endurance")
STAT_CAP_CN = {"care": "照料", "hatch": "孵化", "repair": "修理",
               "endurance": "耐久"}
# ---- 第四批：灵犀 / 亲密度 / 默契 / 喂养
SPIRIT_TIER_NAMES = ("初契", "相契", "深契", "通灵")
FEED_ITEM_ORDER = tuple(DEFAULTS["feed_items"].keys())
BOND_TOKEN_NAMES = ("觅宠结缘信物", "觅宠灵契书")
# ---- 第五批：本命 12 生肖（生肖名 / 效果口径 / 取值类型 / 上下限）
FATE_LEVEL_COUNT = 7
FATE_ZODIACS = (
    (1, "子鼠", "单蛋照料上限", "int", 0, 9),
    (2, "丑牛", "每局灵宠经验", "int", 0, 99),
    (3, "寅虎", "每 10 题学豆", "int", 0, 999),
    (4, "卯兔", "每局玩家经验", "pct", 0, 1),
    (5, "辰龙", "宝匣点数", "pct", 0, 5),
    (6, "巳蛇", "收蛋碎片产出", "pp", 0, 1),
    (7, "午马", "总孵化时长", "pct_down", -1, 0),
    (8, "未羊", "单次照料效果", "pct", 0, 1),
    (9, "申猴", "修理速度", "pct", 0, 5),
    (10, "酉鸡", "每枚蛋学豆", "int", 0, 99),
    (11, "戌狗", "耐久上限", "int", 0, 999),
    (12, "亥猪", "异色/返蛋概率", "pp", 0, 1),
)
FATE_KIND_UNIT = {"int": ("", 1.0), "pct": ("%", 100.0),
                  "pp": ("pp", 100.0), "pct_down": ("%（缩短）", 100.0)}
TALENT_CN = {"guoxue": "国学", "cihai": "辞海", "danci": "单词", "peiban": "陪伴",
             "ruizhi": "睿智", "lingqiao": "时享", "qinhe": "亲和",
             "jingxiu": "精修", "naihu": "耐护", "xingyun": "幸运"}
TALENT_KEYS = tuple(TALENT_CN.keys())
FATE_GATE_LABELS = ("无前置",) + tuple(TALENT_CN[key] for key in TALENT_KEYS)
FATE_GATE_BY_LABEL = {TALENT_CN[key]: key for key in TALENT_KEYS}


def _int(value, default=0):
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _float(value, default=0.0):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _pct(value):
    """0.35 -> '35'（后台一律按百分数填，存的是小数）。"""
    try:
        return f"{round(float(value) * 100, 2):g}"
    except (TypeError, ValueError):
        return "0"


def _hours(minutes):
    try:
        minutes = float(minutes)
    except (TypeError, ValueError):
        return "-"
    return f"{minutes / 60:g}小时"


def _fate_text(value, kind):
    """本命数值按口径显示：整数原样，百分比/百分点 ×100。"""
    mult = FATE_KIND_UNIT.get(str(kind), ("", 1.0))[1]
    try:
        raw = float(value or 0) * mult
    except (TypeError, ValueError):
        return "0"
    if mult == 1.0:
        return str(int(round(raw)))
    text = f"{raw:.2f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-") else "0"


class IncubationConfigTab(AdminBaseTab):
    """孵化室配置面板（第一批：房间/仓体/蛋种/照料）"""

    _tables_ready = False

    def __init__(self, page):
        super().__init__(page)
        self.kv = json.loads(json.dumps(DEFAULTS, ensure_ascii=False))
        self.eggs = {k: dict(v) for k, v in EGG_DEFAULTS.items()}
        self._body = None

    # ------------------------------------------------------------ 建表
    def _ensure_tables(self):
        if IncubationConfigTab._tables_ready:
            return
        try:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS pet_game_config ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, group_name TEXT NOT NULL,"
                " config_key TEXT NOT NULL, config_value TEXT, updated_at TEXT,"
                " UNIQUE(group_name, config_key))")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS pet_egg_type_config ("
                " egg_key TEXT PRIMARY KEY, name TEXT, minutes INTEGER, shards REAL,"
                " tier_required INTEGER, extra_beans INTEGER, diamond_chance REAL,"
                " return_egg_chance REAL, exp INTEGER, updated_at TEXT)")
            IncubationConfigTab._tables_ready = True
        except Exception as exc:
            print(f"[incub_cfg] create table fail: {exc}")

    # ------------------------------------------------------------ UI
    def build(self):
        self._body = ft.Column(spacing=4, scroll=ft.ScrollMode.ADAPTIVE, expand=True)
        self._body.controls = [self._empty("加载中...")]
        return ft.Column([
            ft.Row([
                ft.Text("孵化室配置", size=14, weight=ft.FontWeight.W_600,
                        color=ft.Colors.GREEN_800, expand=True),
                ft.Container(
                    content=ft.Row([
                        ft.Icon(ft.Icons.RESTORE, size=15, color=ft.Colors.WHITE),
                        ft.Text("恢复默认", size=11, color=ft.Colors.WHITE),
                    ], spacing=3),
                    bgcolor=ft.Colors.GREY_600, border_radius=6,
                    padding=ft.padding.symmetric(horizontal=9, vertical=5),
                    on_click=lambda e: self._restore_defaults(), ink=True,
                ),
            ], spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            ft.Container(
                content=ft.Text(
                    "改动只对之后新入孵的蛋/下一次事件生效；正在孵的蛋不倒算。",
                    size=10, color=ft.Colors.GREY_600),
                bgcolor=ft.Colors.GREEN_50, border_radius=6,
                padding=ft.padding.symmetric(horizontal=8, vertical=4),
            ),
            self._body,
        ], spacing=6, expand=True)

    # ------------------------------------------------------------ 读取
    async def load_data(self):
        self._ensure_tables()
        kv, eggs, err = await asyncio.to_thread(self._fetch_all)
        if err:
            self.snack(f"加载失败: {err}")
            return
        self.kv = kv
        self.eggs = eggs
        self._render()

    def _fetch_all(self):
        try:
            rows = self.db.fetch_all(
                "SELECT config_key, config_value FROM pet_game_config WHERE group_name=?",
                (GROUP,)) or []
            kv = json.loads(json.dumps(DEFAULTS, ensure_ascii=False))
            for row in rows:
                key = row.get("config_key")
                raw = row.get("config_value")
                if key not in kv:
                    continue
                try:
                    if isinstance(kv[key], (list, dict)):
                        kv[key] = json.loads(raw) if raw else kv[key]
                    elif isinstance(kv[key], int):
                        kv[key] = _int(raw, kv[key])
                    else:
                        kv[key] = _float(raw, kv[key])
                except (TypeError, ValueError):
                    continue
            egg_rows = self.db.fetch_all("SELECT * FROM pet_egg_type_config") or []
            eggs = {k: dict(v) for k, v in EGG_DEFAULTS.items()}
            for row in egg_rows:
                key = row.get("egg_key")
                if key not in eggs:
                    continue
                for field in ("minutes", "shards", "tier_required", "extra_beans",
                              "diamond_chance", "return_egg_chance", "exp"):
                    if row.get(field) is not None:
                        eggs[key][field] = row[field]
                if row.get("name"):
                    eggs[key]["name"] = row["name"]
            return kv, eggs, None
        except Exception as exc:
            return json.loads(json.dumps(DEFAULTS, ensure_ascii=False)), {k: dict(v) for k, v in EGG_DEFAULTS.items()}, str(exc)

    # ------------------------------------------------------------ 渲染
    def _section(self, title, rows, color):
        return ft.Column([
            ft.Row([
                ft.Container(width=3, height=13, bgcolor=color, border_radius=2),
                ft.Text(title, size=12, weight=ft.FontWeight.BOLD, color=color),
            ], spacing=5, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            *rows,
        ], spacing=2, tight=True)

    def _stat_row(self, label, value, on_click):
        return self._list_tile(
            ft.Icon(ft.Icons.TUNE, size=14, color=ft.Colors.GREY_500),
            ft.Text(label, size=11, color=ft.Colors.GREY_800),
            trailing=ft.Row([
                ft.Text(value, size=11, weight=ft.FontWeight.W_600,
                        color=ft.Colors.BLUE_800),
                ft.Icon(ft.Icons.CHEVRON_RIGHT, size=14, color=ft.Colors.GREY_400),
            ], spacing=1, tight=True, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            on_click=on_click, leading_width=22,
        )

    def _render(self):
        if self._body is None:
            return
        kv, eggs = self.kv, self.eggs
        controls = []

        # 蛋种
        egg_rows = []
        for key in EGG_ORDER:
            meta = eggs.get(key) or EGG_DEFAULTS[key]
            egg_rows.append(self._stat_row(
                f"{meta.get('name') or EGG_NAME[key]} · {meta.get('tier_required')}仓起",
                f"{_hours(meta.get('minutes'))} · {meta.get('shards'):g}碎片",
                lambda e, k=key: self._edit_egg(k)))
        controls.append(self._section("蛋种（时长为基准，提速另算）", egg_rows,
                                      ft.Colors.BROWN_600))

        # 房间基础
        anchors = kv.get("room_anchors") or DEFAULTS["room_anchors"]
        bases = kv.get("room_cost_bases") or DEFAULTS["room_cost_bases"]
        controls.append(self._section("房间基础", [
            self._stat_row("等级上限", f"Lv.{kv.get('room_max_level')}",
                           lambda e: self._edit_room_base()),
            self._stat_row("房价倍率", f"×{kv.get('upgrade_cost_multiplier')}",
                           lambda e: self._edit_room_base()),
            self._stat_row("加速封顶", f"{kv.get('hatch_speed_cap'):g}%",
                           lambda e: self._edit_room_base()),
            self._stat_row("金纹蛋门槛", f"Lv.{kv.get('gold_egg_min_room_level')}",
                           lambda e: self._edit_room_base()),
            self._stat_row(
                "每级基础碎片",
                f"{bases['lt10']}/{bases['lt30']}/{bases['lt50']}/{bases['ge50']}",
                lambda e: self._edit_room_base()),
        ], ft.Colors.INDIGO_600))

        # 房间锚点
        anchor_rows = []
        for item in anchors:
            anchor_rows.append(self._stat_row(
                f"Lv.{item['level']} · 槽位{item['unlocked']} · {item.get('skin', '')}",
                f"加速{item['speed']:g} · 碎片{item['shards']:g}",
                lambda e, it=item: self._edit_anchor(it)))
        controls.append(self._section("房间等级锚点（锚点之间线性插值）", anchor_rows,
                                      ft.Colors.INDIGO_400))

        # 仓体
        pods = kv.get("pod_tiers") or DEFAULTS["pod_tiers"]
        pod_rows = []
        for tier in (1, 2, 3):
            pod = pods.get(str(tier)) or pods.get(tier) or {}
            accepts = pod.get("accepts") or []
            names = "、".join(EGG_NAME.get(a, a) for a in accepts) or "无"
            pod_rows.append(self._stat_row(
                f"{POD_NAMES[tier]} · {names}",
                f"加速{pod.get('speed', 0):g} · {pod.get('upgrade_cost', 0)}碎片",
                lambda e, t=tier: self._edit_pod(t)))
        controls.append(self._section("仓体（升级价 0 = 已是最高档）", pod_rows,
                                      ft.Colors.CYAN_700))

        # 照料
        ratio = kv.get("care_time_ratio") or DEFAULTS["care_time_ratio"]
        controls.append(self._section("照料", [
            self._stat_row("单次削减剩余时间",
                           f"{_pct(ratio[0])}%–{_pct(ratio[1])}%",
                           lambda e: self._edit_care()),
            self._stat_row("灵宠加成封顶", f"{kv.get('care_time_bonus_cap'):g}倍",
                           lambda e: self._edit_care()),
            self._stat_row("事件触发概率", f"{_pct(kv.get('care_event_chance'))}%",
                           lambda e: self._edit_care()),
            self._stat_row("事件处理时限", f"{kv.get('care_event_timeout_minutes')}分钟",
                           lambda e: self._edit_care()),
            self._stat_row("事件冷却", f"剩余时间×{_pct(kv.get('care_event_cooldown_ratio'))}%",
                           lambda e: self._edit_care()),
            self._stat_row("放弃后间隔",
                           f"{kv.get('care_event_abandon_gap_minutes')}分钟",
                           lambda e: self._edit_care()),
            self._stat_row("首次赠送工具箱", f"{kv.get('care_kit_grant')}个",
                           lambda e: self._edit_care()),
        ], ft.Colors.GREEN_600))

        # ---- 第二批：腐烂与碎蛋
        spoil = kv.get("spoil_days") or DEFAULTS["spoil_days"]
        corrupt = kv.get("corrupt_ratio") or DEFAULTS["corrupt_ratio"]
        frag = kv.get("egg_break_fragment_ratio") or DEFAULTS["egg_break_fragment_ratio"]
        liquid = kv.get("egg_break_liquid_ranges") or DEFAULTS["egg_break_liquid_ranges"]
        controls.append(self._section("腐烂与碎蛋", [
            self._stat_row(
                "腐坏天数",
                "/".join(f"{EGG_NAME[k]}{spoil.get(k, 30)}天" for k in EGG_ORDER),
                lambda e: self._edit_spoil()),
            self._stat_row("腐坏后残值率",
                           f"{_pct(corrupt[0])}%–{_pct(corrupt[1])}%",
                           lambda e: self._edit_spoil()),
            self._stat_row("碎蛋碎片比例",
                           f"{_pct(frag[0])}%–{_pct(frag[1])}%",
                           lambda e: self._edit_spoil()),
            self._stat_row(
                "碎蛋蛋液",
                " / ".join(
                    f"{EGG_NAME[k]}{int((liquid.get(k) or [1, 3])[0])}–"
                    f"{int((liquid.get(k) or [1, 3])[1])}"
                    for k in EGG_ORDER),
                lambda e: self._edit_spoil()),
        ], ft.Colors.BROWN_400))

        # ---- 第二批：蛋巢产出与四宝
        bands = kv.get("egg_nest_bands") or DEFAULTS["egg_nest_bands"]
        wear = kv.get("nest_wear_ranges") or DEFAULTS["nest_wear_ranges"]
        caps = kv.get("care_base_cap") or DEFAULTS["care_base_cap"]
        refine = kv.get("nest_refine_shard_range") or DEFAULTS["nest_refine_shard_range"]
        controls.append(self._section("蛋巢产出与四宝", [
            self._stat_row(
                "蛋巢产蛋分段",
                "；".join(f"Lv{int(b[0])}–{int(b[1])} {float(b[2]):g}h/"
                          f"{int(b[3])}位" for b in bands),
                lambda e: self._edit_nest_bands()),
            self._stat_row(
                "四宝每颗磨损",
                " / ".join(f"{EGG_NAME[k]}{(wear.get(k) or [4, 8])[0]}–"
                           f"{(wear.get(k) or [4, 8])[1]}" for k in EGG_ORDER),
                lambda e: self._edit_nest()),
            self._stat_row(
                "四宝耐久/修理",
                f"满{kv.get('nest_base_durability')} · 修"
                f"{kv.get('nest_fixture_repair_limit')}次 · 单次耗"
                f"{kv.get('nest_repair_items_per_repair')}个",
                lambda e: self._edit_nest()),
            self._stat_row("修理加成封顶",
                           f"{_pct(kv.get('nest_repair_bonus_cap'))}%",
                           lambda e: self._edit_nest()),
            self._stat_row("低耐久提醒线",
                           f"{kv.get('nest_repair_durability_threshold')}",
                           lambda e: self._edit_nest()),
            self._stat_row("四宝补给售价",
                           f"{kv.get('nest_shop_price_diamonds')} 晶钻/件",
                           lambda e: self._edit_nest()),
            self._stat_row("炼化返还碎片",
                           f"{int(refine[0])}–{int(refine[1])}",
                           lambda e: self._edit_nest()),
            self._stat_row(
                "单颗蛋护理上限",
                "/".join(f"{EGG_NAME[k]}{caps.get(k, 1)}次" for k in EGG_ORDER),
                lambda e: self._edit_nest()),
            self._stat_row("破壳领取保护期",
                           f"{kv.get('claim_grace_minutes')} 分钟",
                           lambda e: self._edit_nest()),
            self._stat_row("新手物资",
                           f"{kv.get('starter_fragments')}碎片 · "
                           f"{kv.get('starter_eggs')}个蛋",
                           lambda e: self._edit_nest()),
        ], ft.Colors.ORANGE_700))

        # ---- 第二批：暖巢补给
        starter = kv.get("nest_starter_rewards") or DEFAULTS["nest_starter_rewards"]
        milestone = (kv.get("nest_milestone_rewards")
                     or DEFAULTS["nest_milestone_rewards"])
        cycle = kv.get("nest_cycle_rewards") or DEFAULTS["nest_cycle_rewards"]
        controls.append(self._section("暖巢补给", [
            self._stat_row(
                "周期 / 里程碑 / 日铃",
                f"{kv.get('nest_cycle_days')}天 / "
                f"{kv.get('nest_milestone_days')}天 / "
                f"{kv.get('nest_daily_bell')}个",
                lambda e: self._edit_warm()),
            self._stat_row(
                "新手礼",
                f"碎片{starter.get('fragments', 0)} 蛋液{starter.get('egg_liquid', 0)}"
                f" 灵露{starter.get('mist', 0)} 铃芯{starter.get('bells', 0)}",
                lambda e: self._edit_warm()),
            self._stat_row(
                "里程碑礼",
                f"碎片{milestone.get('fragments', 0)} "
                f"蛋液{milestone.get('egg_liquid', 0)}"
                f" 灵露{milestone.get('mist', 0)} 铃芯{milestone.get('bells', 0)}",
                lambda e: self._edit_warm()),
            self._stat_row(
                "周期每日奖励",
                f"{len(cycle)} 天（点开编辑）",
                lambda e: self._edit_cycle()),
        ], ft.Colors.PINK_400))

        # ---- 第三批：灵宠成长与星级
        qcoeff = kv.get("quality_coeff") or DEFAULTS["quality_coeff"]
        qbase = kv.get("quality_base_coeff") or DEFAULTS["quality_base_coeff"]
        qcap = kv.get("quality_star_cap") or DEFAULTS["quality_star_cap"]
        star_coeff = kv.get("star_coeff") or DEFAULTS["star_coeff"]
        soul = kv.get("star_soul_cost") or DEFAULTS["star_soul_cost"]
        exp_table = kv.get("pet_level_exp_table") or DEFAULTS["pet_level_exp_table"]
        controls.append(self._section("灵宠成长与星级", [
            self._stat_row(
                "品质天赋系数",
                "/".join(f"{PET_QUALITY_CN[k]}{float(qcoeff.get(k, 1)):g}"
                         for k in EGG_ORDER),
                lambda e: self._edit_growth()),
            self._stat_row(
                "品质四维系",
                "/".join(f"{PET_QUALITY_CN[k]}{float(qbase.get(k, 1)):g}"
                         for k in EGG_ORDER),
                lambda e: self._edit_growth()),
            self._stat_row(
                "星级 / 槽位上限",
                "/".join(f"{PET_QUALITY_CN[k]}{int(qcap.get(k, 3))}星"
                         for k in EGG_ORDER),
                lambda e: self._edit_growth()),
            self._stat_row(
                "星级倍率",
                " ".join(f"{star}★{float(star_coeff.get(str(star), 1)):g}"
                         for star in (1, 2, 3, 4, 5)),
                lambda e: self._edit_growth()),
            self._stat_row("异色变异倍率",
                           f"×{float(kv.get('mutation_coeff', 1.1)):g}",
                           lambda e: self._edit_growth()),
            self._stat_row(
                "等级上限 / 经验表",
                f"Lv.{kv.get('pet_level_max')} · 表{len(exp_table)}条",
                lambda e: self._edit_growth()),
            self._stat_row(
                "升星星魂",
                " ".join(f"{star}→{star + 1}:{int(soul.get(str(star), 0))}"
                         for star in (1, 2, 3, 4)),
                lambda e: self._edit_growth()),
        ], ft.Colors.TEAL_600))

        # ---- 第三批：天赋成色
        bands = kv.get("talent_grade_bands") or DEFAULTS["talent_grade_bands"]
        open_w = (kv.get("talent_open_grade_weights")
                  or DEFAULTS["talent_open_grade_weights"])
        gcoeff = (kv.get("talent_grade_value_coeff")
                  or DEFAULTS["talent_grade_value_coeff"])
        controls.append(self._section("天赋成色（五档槽值）", [
            self._stat_row(
                "槽值区间",
                " ".join(f"{GRADE_CN[i + 1]}{int(b[0])}-{int(b[1])}"
                         for i, b in enumerate(bands)),
                lambda e: self._edit_grade()),
            self._stat_row(
                "开槽概率",
                " ".join(f"{GRADE_CN[g]}{float(open_w.get(str(g), 0)):g}%"
                         for g in (1, 2, 3, 4, 5)),
                lambda e: self._edit_grade()),
            self._stat_row(
                "槽值倍率",
                " ".join(f"{GRADE_CN[g]}×{float(gcoeff.get(str(g), 1)):g}"
                         for g in (1, 2, 3, 4, 5)),
                lambda e: self._edit_grade()),
            self._stat_row(
                "档内浮动",
                f"±{_pct(kv.get('talent_grade_tier_spread'))}%",
                lambda e: self._edit_grade()),
        ], ft.Colors.DEEP_PURPLE_400))

        # ---- 第三批：灵宠评分
        weights = kv.get("score_weights") or DEFAULTS["score_weights"]
        caps = kv.get("stat_caps") or DEFAULTS["stat_caps"]
        thresholds = (kv.get("score_grade_thresholds")
                      or DEFAULTS["score_grade_thresholds"])
        comp = kv.get("quality_component") or DEFAULTS["quality_component"]
        controls.append(self._section("灵宠评分", [
            self._stat_row(
                "权重合计",
                f"{sum(float(weights.get(k, 0)) for k in SCORE_WEIGHT_KEYS):.3f}",
                lambda e: self._edit_score()),
            self._stat_row(
                "分项权重",
                " ".join(f"{SCORE_WEIGHT_CN[k]}{float(weights.get(k, 0)):g}"
                         for k in SCORE_WEIGHT_KEYS),
                lambda e: self._edit_score()),
            self._stat_row(
                "四维上限",
                "/".join(f"{STAT_CAP_CN[k]}{float(caps.get(k, 0)):g}"
                         for k in STAT_CAP_KEYS),
                lambda e: self._edit_score()),
            self._stat_row(
                "档位门槛",
                " ".join(f"{letter}{float(thresholds[i]):g}"
                         for i, letter in enumerate(("S", "A", "B", "C"))),
                lambda e: self._edit_score()),
            self._stat_row(
                "品质分量",
                "/".join(f"{PET_QUALITY_CN[k]}{float(comp.get(k, 0)):g}"
                         for k in EGG_ORDER),
                lambda e: self._edit_score()),
        ], ft.Colors.BLUE_GREY_500))

        # ---- 第四批：灵犀与亲密度
        tier_caps = kv.get("spirit_tier_caps") or DEFAULTS["spirit_tier_caps"]
        tier_mult = kv.get("spirit_tier_mult") or DEFAULTS["spirit_tier_mult"]
        tier_contrib = (kv.get("spirit_tier_contribution")
                        or DEFAULTS["spirit_tier_contribution"])
        controls.append(self._section("灵犀与亲密度", [
            self._stat_row(
                "亲密度 / 灵犀上限",
                f"{kv.get('affinity_max', 100)} / {kv.get('spirit_max', 100)}",
                lambda e: self._edit_spirit()),
            self._stat_row(
                "灵犀铃每次加 / 默契上限",
                f"+{kv.get('spirit_bell_gain', 5)} / "
                f"{kv.get('rapport_max', 5)}",
                lambda e: self._edit_spirit()),
            self._stat_row(
                "灵犀四档（上限·倍率）",
                " ".join(
                    f"{SPIRIT_TIER_NAMES[i]}{int(tier_caps[i])}·"
                    f"{float(tier_mult[i]):g}"
                    for i in range(4) if i < len(tier_caps)),
                lambda e: self._edit_spirit()),
            self._stat_row(
                "静心 P 贡献",
                " ".join(f"{SPIRIT_TIER_NAMES[i]}{_pct(tier_contrib[i])}%"
                         for i in range(4) if i < len(tier_contrib)),
                lambda e: self._edit_spirit()),
            self._stat_row(
                "默契结缘礼",
                f"每点 {float(kv.get('rapport_bond_pct', 4)):g}% · 封顶 "
                f"{float(kv.get('bond_bonus_max', 20)):g}% · 额外亲密 "
                f"+{kv.get('rapport_gain_bonus', 2)}",
                lambda e: self._edit_spirit()),
        ], ft.Colors.TEAL_400))

        # ---- 第四批：喂养与信物
        feeds = kv.get("feed_items") or DEFAULTS["feed_items"]
        universal = kv.get("feed_universal") or DEFAULTS["feed_universal"]
        prices = kv.get("bond_item_prices") or DEFAULTS["bond_item_prices"]
        controls.append(self._section("觅宠喂养与信物", [
            self._stat_row(
                "12 件套亲密区间",
                " ".join(f"{name.replace('觅宠', '')}"
                         f"{int(feeds.get(name, {}).get('gain_low', 0))}-"
                         f"{int(feeds.get(name, {}).get('gain_high', 0))}"
                         for name in FEED_ITEM_ORDER[:6]),
                lambda e: self._edit_feed()),
            self._stat_row(
                "12 件套售价",
                " ".join(f"{int(feeds.get(name, {}).get('price', 0))}"
                         for name in FEED_ITEM_ORDER),
                lambda e: self._edit_feed()),
            self._stat_row(
                "灵犀铃区间",
                f"{int(universal.get('gain_low', 0))}-"
                f"{int(universal.get('gain_high', 0))}",
                lambda e: self._edit_feed()),
            self._stat_row(
                "信物售价",
                " / ".join(f"{int(prices.get(name, 0))}"
                           for name in BOND_TOKEN_NAMES),
                lambda e: self._edit_feed()),
        ], ft.Colors.ORANGE_400))

        # ---- 第五批：本命 12 生肖
        fate = kv.get("fate_values") or DEFAULTS["fate_values"]
        gates = kv.get("fate_talent_requirements") or DEFAULTS["fate_talent_requirements"]
        starts = kv.get("fate_tier_starts") or DEFAULTS["fate_tier_starts"]
        bonus = kv.get("fate_quality_bonus") or DEFAULTS["fate_quality_bonus"]
        pair_text = []
        for zodiac, name, _label, kind, _low, _high in FATE_ZODIACS:
            row = fate.get(str(zodiac)) or DEFAULTS["fate_values"].get(str(zodiac)) or []
            if not row:
                pair_text.append(f"{name} -")
                continue
            pair_text.append(f"{name} {_fate_text(row[0], kind)}"
                             f"→{_fate_text(row[-1], kind)}")
        gate_text = " · ".join(
            f"{name}{TALENT_CN.get(gates.get(str(zodiac)), '无')}"
            for zodiac, name, _l, _k, _lo, _hi in FATE_ZODIACS
            if gates.get(str(zodiac)))
        # 12 只挤一行在手机上会把箭头挤出屏幕，按 3 只一组拆成 4 行。
        fate_rows = [
            self._stat_row(
                " · ".join(n for _z, n, _l, _k, _lo, _hi
                           in FATE_ZODIACS[start:start + 3]),
                " / ".join(pair_text[start:start + 3]),
                lambda e: self._edit_fate())
            for start in range(0, len(FATE_ZODIACS), 3)
        ]
        controls.append(self._section("本命 12 生肖（点一行改 Lv1–Lv7）", fate_rows + [
            self._stat_row("五档起算（只）", " / ".join(str(v) for v in starts),
                           lambda e: self._edit_fate()),
            self._stat_row("品质补差（档）",
                           " ".join(f"{PET_QUALITY_CN[key]}{int(bonus.get(key) or 0)}"
                                    for key in ("normal", "silver", "gold")),
                           lambda e: self._edit_fate()),
            self._stat_row("前置天赋", gate_text or "无",
                           lambda e: self._edit_fate()),
        ], ft.Colors.PURPLE_300))

        # ---- 第五批补充：觅宠境与灵印
        grove_limit = kv.get("meet_grove_limit", DEFAULTS["meet_grove_limit"])
        grove_hours = kv.get("meet_grove_hours", DEFAULTS["meet_grove_hours"])
        grove_lost = kv.get("meet_lost_weight", DEFAULTS["meet_lost_weight"])
        grove_death = kv.get("meet_death_weight", DEFAULTS["meet_death_weight"])
        drop_chance = kv.get("death_drop_chance", DEFAULTS["death_drop_chance"])
        drop_qty = kv.get("death_drop_quantity", DEFAULTS["death_drop_quantity"])
        lost_qty = kv.get("lost_feed_drop_quantity",
                          DEFAULTS["lost_feed_drop_quantity"])
        insignia = kv.get("insignia_coeff", DEFAULTS["insignia_coeff"])
        controls.append(self._section("觅宠境与灵印（权重合计需 100）", [
            self._stat_row("灵谷上限", f"{int(grove_limit)} 只",
                           lambda e: self._edit_grove()),
            self._stat_row("离谷时限", f"{int(grove_hours)} 小时",
                           lambda e: self._edit_grove()),
            self._stat_row("走失 / 死亡",
                           f"{int(grove_lost)}% / {int(grove_death)}%",
                           lambda e: self._edit_grove()),
            self._stat_row("死亡掉铃",
                           f"{float(drop_chance) * 100:.0f}% · {int(drop_qty)} 枚",
                           lambda e: self._edit_grove()),
            self._stat_row("走失遗落", f"{int(lost_qty)} 件喂养道具",
                           lambda e: self._edit_grove()),
            self._stat_row("灵印匹配倍率", f"×{float(insignia):.2f}",
                           lambda e: self._edit_grove()),
        ], ft.Colors.CYAN_400))

        # ---- 第六批：时享卡
        tc_seconds = int(kv.get("time_card_seconds_per_card",
                                DEFAULTS["time_card_seconds_per_card"]))
        tc_cards = int(kv.get("time_card_max_cards",
                              DEFAULTS["time_card_max_cards"]))
        tc_wd = (int(kv.get("time_card_wd_sessions",
                            DEFAULTS["time_card_wd_sessions"])),
                 int(kv.get("time_card_wd_per_session",
                            DEFAULTS["time_card_wd_per_session"])),
                 int(kv.get("time_card_wd_cards", DEFAULTS["time_card_wd_cards"])))
        tc_rest = (int(kv.get("time_card_rest_sessions",
                              DEFAULTS["time_card_rest_sessions"])),
                   int(kv.get("time_card_rest_per_session",
                              DEFAULTS["time_card_rest_per_session"])),
                   int(kv.get("time_card_rest_cards",
                              DEFAULTS["time_card_rest_cards"])))
        controls.append(self._section("时享卡", [
            self._stat_row("每张时长 / 卡夹上限",
                           f"{tc_seconds} 秒（{max(1, tc_seconds // 60)} 分）"
                           f" / {tc_cards} 张",
                           lambda e: self._edit_time_card()),
            self._stat_row("进度池上限",
                           f"{int(kv.get('time_card_pool_max', 9999))} 秒",
                           lambda e: self._edit_time_card()),
            self._stat_row("在线 / 离线倍率",
                           f"×{float(kv.get('time_card_online_rate', 1.5)):.1f}"
                           f" / ×{float(kv.get('time_card_offline_rate', 0.3)):.1f}",
                           lambda e: self._edit_time_card()),
            self._stat_row("平时 次数·单次·全天",
                           f"{tc_wd[0]} 次 × {tc_wd[1]} 张 · {tc_wd[2]} 张",
                           lambda e: self._edit_time_card()),
            self._stat_row("休息日 次数·单次·全天",
                           f"{tc_rest[0]} 次 × {tc_rest[1]} 张 · {tc_rest[2]} 张",
                           lambda e: self._edit_time_card()),
            self._stat_row("增长除数 / 预留超时 / 心跳空档",
                           f"{float(kv.get('time_card_rate_divisor', 2880.0)):g}"
                           f" / {int(kv.get('time_card_stale_reserve_seconds', 600))} 秒"
                           f" / {int(kv.get('time_card_online_max_gap_seconds', 180))} 秒",
                           lambda e: self._edit_time_card()),
        ], ft.Colors.TEAL_400))

        # ---- 第六批：灵露与蛋壳调露
        mist_seconds = int(kv.get("mist_seconds_per_unit",
                                  DEFAULTS["mist_seconds_per_unit"]))
        mist_units = int(kv.get("mist_max_units", DEFAULTS["mist_max_units"]))
        controls.append(self._section("灵露与蛋壳调露", [
            self._stat_row("每滴时长 / 滴数上限",
                           f"{mist_seconds} 秒（{max(1, mist_seconds // 60)} 分）"
                           f" / {mist_units} 滴 = "
                           f"{mist_seconds * mist_units // 60} 分钟",
                           lambda e: self._edit_mist()),
            self._stat_row("调和消耗 蛋壳 / 蛋液",
                           f"{int(kv.get('mist_craft_shell_cost', 20))} 壳 / "
                           f"{int(kv.get('mist_craft_liquid_cost', 5))} 液",
                           lambda e: self._edit_mist()),
            self._stat_row("调和 每日次数 / 房级 / 仓档",
                           f"{int(kv.get('mist_craft_daily_limit', 1))} 次 / "
                           f"Lv.{int(kv.get('mist_craft_min_room_level', 100))} / "
                           f"第 {int(kv.get('mist_craft_min_pod_tier', 3))} 档",
                           lambda e: self._edit_mist()),
        ], ft.Colors.LIGHT_BLUE_400))

        # ---- 宝匣点数已移到「灵宠宝匣」后台页（这里不再重复入口）

        # ---- 第七批：收蛋变异
        mut_base = kv.get("mutation_base_chance") or DEFAULTS["mutation_base_chance"]
        mut_pp = kv.get("mutation_care_pp", DEFAULTS["mutation_care_pp"])
        controls.append(self._section("收蛋变异", [
            self._stat_row("基础（普通 / 银纹 / 金纹）",
                           " / ".join(f"{float(mut_base.get(key, 0)) * 100:g}%"
                                      for key in ("normal", "silver", "gold")),
                           lambda e: self._edit_mutation()),
            self._stat_row("每次成功照料", f"+{float(mut_pp) * 100:g}pp",
                           lambda e: self._edit_mutation()),
        ], ft.Colors.DEEP_ORANGE_400))

        self._body.controls = controls
        try:
            self._body.update()
        except Exception:
            pass

    # ------------------------------------------------------------ 编辑：蛋种
    def _edit_egg(self, key):
        meta = self.eggs.get(key) or EGG_DEFAULTS[key]

        def submit(data):
            minutes = _int(data.get("minutes"), -1)
            shards = _float(data.get("shards"), -1)
            tier = _int(data.get("tier_required"), 0)
            beans = _int(data.get("extra_beans"), -1)
            diamond = _float(data.get("diamond_chance"), -1)
            ret = _float(data.get("return_egg_chance"), -1)
            exp = _int(data.get("exp"), -1)
            if minutes < 1 or minutes > 43200:
                self.snack("孵化分钟需在 1–43200 之间", "error")
                return
            if shards < 0:
                self.snack("碎片不能为负", "error")
                return
            if tier not in (1, 2, 3):
                self.snack("所需仓体只能是 1/2/3", "error")
                return
            if beans < 0 or exp < 0:
                self.snack("学豆/经验不能为负", "error")
                return
            if not (0 <= diamond <= 100) or not (0 <= ret <= 100):
                self.snack("概率需在 0–100% 之间", "error")
                return
            payload = dict(minutes=minutes, shards=shards, tier_required=tier,
                           extra_beans=beans, diamond_chance=round(diamond / 100.0, 4),
                           return_egg_chance=round(ret / 100.0, 4), exp=exp)
            before = {k: meta.get(k) for k in payload}
            self._write_egg(key, payload, before)
            self._after_write(f"{meta.get('name') or key} 已保存")

        self.form_dialog(
            f"编辑 {meta.get('name') or EGG_NAME[key]}",
            [
                ("孵化分钟（1440=1天）", "minutes", meta.get("minutes"), "number"),
                ("收蛋碎片", "shards", meta.get("shards"), "number"),
                ("需要仓体 1/2/3", "tier_required", meta.get("tier_required"), "number"),
                ("额外学豆", "extra_beans", meta.get("extra_beans"), "number"),
                ("晶钻碎片概率 %", "diamond_chance",
                 _pct(meta.get("diamond_chance")), "number"),
                ("返高品质蛋 %", "return_egg_chance",
                 _pct(meta.get("return_egg_chance")), "number"),
                ("收蛋灵宠经验", "exp", meta.get("exp"), "number"),
            ],
            submit, content_height=320)

    def _write_egg(self, key, payload, before):
        now = self._now_text()

        def work():
            self.db.execute(
                "UPDATE pet_egg_type_config SET minutes=?, shards=?, tier_required=?,"
                " extra_beans=?, diamond_chance=?, return_egg_chance=?, exp=?,"
                " updated_at=? WHERE egg_key=?",
                (payload["minutes"], payload["shards"], payload["tier_required"],
                 payload["extra_beans"], payload["diamond_chance"],
                 payload["return_egg_chance"], payload["exp"], now, key))
            if not self.db.fetch_one(
                    "SELECT egg_key FROM pet_egg_type_config WHERE egg_key=?", (key,)):
                self.db.execute(
                    "INSERT INTO pet_egg_type_config (egg_key, name, minutes, shards,"
                    " tier_required, extra_beans, diamond_chance, return_egg_chance,"
                    " exp, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (key, EGG_NAME[key], payload["minutes"], payload["shards"],
                     payload["tier_required"], payload["extra_beans"],
                     payload["diamond_chance"], payload["return_egg_chance"],
                     payload["exp"], now))

        try:
            work()
        except Exception as exc:
            self.snack(f"保存失败: {exc}", "error")
            return
        self._log_operation("update_incubation_egg", "pet_egg_type_config", key,
                            EGG_NAME.get(key, key), "改蛋种数值",
                            before_state=before, after_state=payload)

    # ------------------------------------------------------------ 编辑：房间基础
    def _edit_room_base(self):
        kv = self.kv
        bases = kv.get("room_cost_bases") or DEFAULTS["room_cost_bases"]

        def submit(data):
            max_level = _int(data.get("room_max_level"), 0)
            multiplier = _float(data.get("upgrade_cost_multiplier"), 0)
            cap = _float(data.get("hatch_speed_cap"), -1)
            gold_lv = _int(data.get("gold_egg_min_room_level"), 0)
            b10 = _int(data.get("base_lt10"), -1)
            b30 = _int(data.get("base_lt30"), -1)
            b50 = _int(data.get("base_lt50"), -1)
            bge = _int(data.get("base_ge50"), -1)
            if not (1 <= max_level <= 1000):
                self.snack("等级上限需在 1–1000 之间", "error")
                return
            if multiplier <= 0:
                self.snack("房价倍率必须大于 0", "error")
                return
            if cap < 0 or cap > 1000:
                self.snack("加速封顶需在 0–1000 之间", "error")
                return
            if not (1 <= gold_lv <= max_level):
                self.snack("金纹蛋门槛需在 1–等级上限之间", "error")
                return
            if min(b10, b30, b50, bge) < 0:
                self.snack("基础碎片不能为负", "error")
                return
            new_bases = {"lt10": b10, "lt30": b30, "lt50": b50, "ge50": bge}
            self._write_kv_many({
                "room_max_level": int(max_level),
                "upgrade_cost_multiplier": float(multiplier),
                "hatch_speed_cap": float(cap),
                "gold_egg_min_room_level": int(gold_lv),
                "room_cost_bases": new_bases,
            }, before={k: kv.get(k) for k in
                       ("room_max_level", "upgrade_cost_multiplier",
                        "hatch_speed_cap", "gold_egg_min_room_level",
                        "room_cost_bases")})
            self._after_write("房间基础已保存")

        self.form_dialog(
            "房间基础",
            [
                ("等级上限", "room_max_level", kv.get("room_max_level"), "number"),
                ("房价倍率", "upgrade_cost_multiplier",
                 kv.get("upgrade_cost_multiplier"), "number"),
                ("加速封顶 %", "hatch_speed_cap", kv.get("hatch_speed_cap"), "number"),
                ("金纹蛋门槛等级", "gold_egg_min_room_level",
                 kv.get("gold_egg_min_room_level"), "number"),
                ("Lv1–9 每级基础碎片", "base_lt10", bases["lt10"], "number"),
                ("Lv10–29 每级基础碎片", "base_lt30", bases["lt30"], "number"),
                ("Lv30–49 每级基础碎片", "base_lt50", bases["lt50"], "number"),
                ("Lv50+ 每级基础碎片", "base_ge50", bases["ge50"], "number"),
            ],
            submit, content_height=360)

    # ------------------------------------------------------------ 编辑：锚点
    def _edit_anchor(self, item):
        level = int(item.get("level") or 1)

        def submit(data):
            speed = _float(data.get("speed"), -1)
            shards = _float(data.get("shards"), -1)
            unlocked = _int(data.get("unlocked"), 0)
            skin = str(data.get("skin") or "").strip() or item.get("skin") or "初始温室"
            if speed < 0 or shards < 0:
                self.snack("加速/碎片不能为负", "error")
                return
            if unlocked not in (1, 2, 3):
                self.snack("该等级开放槽位只能是 1/2/3", "error")
                return
            anchors = [dict(a) for a in (self.kv.get("room_anchors") or DEFAULTS["room_anchors"])]
            for row in anchors:
                if int(row.get("level") or 0) == level:
                    row.update(speed=float(speed), shards=float(shards),
                               unlocked=int(unlocked), skin=skin)
            anchors.sort(key=lambda r: r["level"])
            self._write_kv_many({"room_anchors": anchors},
                                before={"room_anchors": self.kv.get("room_anchors")})
            self._after_write(f"Lv.{level} 锚点已保存（已有等级立即按新曲线结算）")

        self.form_dialog(
            f"编辑锚点 Lv.{level}",
            [
                ("加速 %", "speed", item.get("speed"), "number"),
                ("每枚碎片基数", "shards", item.get("shards"), "number"),
                ("该级开放槽位 1/2/3", "unlocked", item.get("unlocked"), "number"),
                ("皮肤名", "skin", item.get("skin", ""), "text"),
            ],
            submit, content_height=240)

    # ------------------------------------------------------------ 编辑：仓体
    def _edit_pod(self, tier):
        pods = self.kv.get("pod_tiers") or DEFAULTS["pod_tiers"]
        pod = pods.get(str(tier)) or DEFAULTS["pod_tiers"][str(tier)]

        def submit(data):
            speed = _float(data.get("speed"), -1)
            cost = _int(data.get("upgrade_cost"), -1)
            queue = _int(data.get("queue"), -1)
            accepts_raw = str(data.get("accepts") or "").strip()
            accepts = [a.strip() for a in accepts_raw.split(",") if a.strip()]
            bad = [a for a in accepts if a not in EGG_ORDER]
            if speed < 0 or cost < 0:
                self.snack("加速/升级价不能为负", "error")
                return
            if not (0 <= queue <= 50):
                self.snack("队列容量需在 0–50 之间", "error")
                return
            if bad:
                self.snack(f"可孵蛋种只能填 normal/silver/gold，非法：{','.join(bad)}",
                           "error")
                return
            if not accepts:
                self.snack("至少保留一个可孵蛋种", "error")
                return
            silver_bonus = _float(data.get("silver_bonus"), 0)
            gold_bonus = _float(data.get("gold_bonus"), 0)
            if silver_bonus < 0 or gold_bonus < 0:
                self.snack("碎片加成不能为负", "error")
                return
            bonus = {}
            if silver_bonus:
                bonus["silver"] = float(silver_bonus)
            if gold_bonus:
                bonus["gold"] = float(gold_bonus)
            new_pods = json.loads(json.dumps(pods, ensure_ascii=False))
            new_pods[str(tier)] = dict(speed=float(speed), upgrade_cost=int(cost),
                                       queue=int(queue), accepts=accepts,
                                       shard_bonus=bonus)
            self._write_kv_many({"pod_tiers": new_pods},
                                before={"pod_tiers": pods})
            self._after_write(f"{POD_NAMES[tier]}已保存")

        bonus = pod.get("shard_bonus") or {}
        self.form_dialog(
            f"编辑 {POD_NAMES[tier]}",
            [
                ("孵化加速 %", "speed", pod.get("speed", 0), "number"),
                ("升级碎片价（最高档填 0）", "upgrade_cost",
                 pod.get("upgrade_cost", 0), "number"),
                ("等待队列容量", "queue", pod.get("queue", 1), "number"),
                ("可孵蛋种 normal,silver,gold", "accepts",
                 ",".join(pod.get("accepts") or []), "text"),
                ("银纹蛋碎片加成", "silver_bonus", bonus.get("silver", 0), "number"),
                ("金纹蛋碎片加成", "gold_bonus", bonus.get("gold", 0), "number"),
            ],
            submit, content_height=320)

    # ------------------------------------------------------------ 编辑：照料
    def _edit_care(self):
        kv = self.kv
        ratio = kv.get("care_time_ratio") or DEFAULTS["care_time_ratio"]

        def submit(data):
            low = _float(data.get("ratio_low"), -1)
            high = _float(data.get("ratio_high"), -1)
            cap = _float(data.get("bonus_cap"), -1)
            chance = _float(data.get("event_chance"), -1)
            timeout = _int(data.get("event_timeout"), 0)
            cooldown = _float(data.get("event_cooldown"), -1)
            gap = _int(data.get("abandon_gap"), -1)
            kit = _int(data.get("kit_grant"), -1)
            if not (0 <= low <= high <= 100):
                self.snack("削减比例需 0 ≤ 下限 ≤ 上限 ≤ 100%", "error")
                return
            if cap < 0 or cap > 10:
                self.snack("加成封顶需在 0–10 倍之间", "error")
                return
            if not (0 <= chance <= 100):
                self.snack("触发概率需在 0–100% 之间", "error")
                return
            if not (1 <= timeout <= 1440):
                self.snack("处理时限需在 1–1440 分钟", "error")
                return
            if not (0 <= cooldown <= 100):
                self.snack("冷却比例需在 0–100% 之间", "error")
                return
            if not (0 <= gap <= 1440):
                self.snack("放弃间隔需在 0–1440 分钟", "error")
                return
            if not (0 <= kit <= 99):
                self.snack("工具箱赠送数需在 0–99", "error")
                return
            self._write_kv_many({
                "care_time_ratio": [round(low / 100.0, 4), round(high / 100.0, 4)],
                "care_time_bonus_cap": float(cap),
                "care_event_chance": round(chance / 100.0, 4),
                "care_event_timeout_minutes": int(timeout),
                "care_event_cooldown_ratio": round(cooldown / 100.0, 4),
                "care_event_abandon_gap_minutes": int(gap),
                "care_kit_grant": int(kit),
            }, before={k: kv.get(k) for k in
                       ("care_time_ratio", "care_time_bonus_cap",
                        "care_event_chance", "care_event_timeout_minutes",
                        "care_event_cooldown_ratio",
                        "care_event_abandon_gap_minutes", "care_kit_grant")})
            self._after_write("照料参数已保存")

        self.form_dialog(
            "照料参数",
            [
                ("单次削减下限 %", "ratio_low", _pct(ratio[0]), "number"),
                ("单次削减上限 %", "ratio_high", _pct(ratio[1]), "number"),
                ("灵宠加成封顶（倍）", "bonus_cap",
                 kv.get("care_time_bonus_cap"), "number"),
                ("事件触发概率 %", "event_chance",
                 _pct(kv.get("care_event_chance")), "number"),
                ("事件处理时限（分钟）", "event_timeout",
                 kv.get("care_event_timeout_minutes"), "number"),
                ("事件冷却（剩余时间 %）", "event_cooldown",
                 _pct(kv.get("care_event_cooldown_ratio")), "number"),
                ("放弃后间隔（分钟）", "abandon_gap",
                 kv.get("care_event_abandon_gap_minutes"), "number"),
                ("首次赠送工具箱", "kit_grant", kv.get("care_kit_grant"), "number"),
            ],
            submit, content_height=380)

    # ------------------------------------------------------------ 编辑：第二批
    def _edit_spoil(self):
        kv = self.kv
        spoil = kv.get("spoil_days") or DEFAULTS["spoil_days"]
        corrupt = kv.get("corrupt_ratio") or DEFAULTS["corrupt_ratio"]
        frag = kv.get("egg_break_fragment_ratio") or DEFAULTS["egg_break_fragment_ratio"]
        liquid = kv.get("egg_break_liquid_ranges") or DEFAULTS["egg_break_liquid_ranges"]

        def submit(data):
            days = {k: _int(data.get(f"day_{k}"), -1) for k in EGG_ORDER}
            if any(v < 1 or v > 3650 for v in days.values()):
                self.snack("腐坏天数需在 1–3650 天", "error")
                return
            corrupt_pair = [_float(data.get("corrupt_low"), -1),
                            _float(data.get("corrupt_high"), -1)]
            frag_pair = [_float(data.get("frag_low"), -1),
                         _float(data.get("frag_high"), -1)]
            for pair, name in ((corrupt_pair, "腐坏残值率"), (frag_pair, "碎蛋碎片比例")):
                if not (0 <= pair[0] <= pair[1] <= 100):
                    self.snack(f"{name}需 0 ≤ 下限 ≤ 上限 ≤ 100%", "error")
                    return
            liquid_map = {}
            for key in EGG_ORDER:
                low = _int(data.get(f"liquid_{key}_low"), -1)
                high = _int(data.get(f"liquid_{key}_high"), -1)
                if low < 0 or high < 0 or low > high or high > 99:
                    self.snack(f"{EGG_NAME[key]}蛋液需 0 ≤ 下限 ≤ 上限 ≤ 99", "error")
                    return
                liquid_map[key] = [low, high]
            self._write_kv_many({
                "spoil_days": days,
                "corrupt_ratio": [round(corrupt_pair[0] / 100.0, 4),
                                  round(corrupt_pair[1] / 100.0, 4)],
                "egg_break_fragment_ratio": [round(frag_pair[0] / 100.0, 4),
                                             round(frag_pair[1] / 100.0, 4)],
                "egg_break_liquid_ranges": liquid_map,
            }, before={k: kv.get(k) for k in
                       ("spoil_days", "corrupt_ratio", "egg_break_fragment_ratio",
                        "egg_break_liquid_ranges")})
            self._after_write("腐烂与碎蛋参数已保存")

        fields = []
        for key in EGG_ORDER:
            fields.append((f"{EGG_NAME[key]}腐坏天数", f"day_{key}",
                           spoil.get(key, 30), "number"))
        fields += [
            ("腐坏后残值率下限 %", "corrupt_low", _pct(corrupt[0]), "number"),
            ("腐坏后残值率上限 %", "corrupt_high", _pct(corrupt[1]), "number"),
            ("碎蛋碎片比例下限 %", "frag_low", _pct(frag[0]), "number"),
            ("碎蛋碎片比例上限 %", "frag_high", _pct(frag[1]), "number"),
        ]
        for key in EGG_ORDER:
            values = list(liquid.get(key) or [1, 3])
            fields.append((f"{EGG_NAME[key]}碎蛋蛋液下限", f"liquid_{key}_low",
                           values[0], "number"))
            fields.append((f"{EGG_NAME[key]}碎蛋蛋液上限", f"liquid_{key}_high",
                           values[1], "number"))
        self.form_dialog("腐烂与碎蛋", fields, submit, content_height=430)

    def _edit_nest_bands(self):
        kv = self.kv
        bands = kv.get("egg_nest_bands") or DEFAULTS["egg_nest_bands"]

        def submit(data):
            rows = []
            for index in range(len(bands)):
                prefix = f"b{index}_"
                low = _int(data.get(prefix + "low"), -1)
                high = _int(data.get(prefix + "high"), -1)
                hours = _float(data.get(prefix + "hours"), -1)
                capacity = _int(data.get(prefix + "cap"), -1)
                silver = _float(data.get(prefix + "silver"), -1)
                gold = _float(data.get(prefix + "gold"), -1)
                if low < 1 or low > high or high > 1000:
                    self.snack(f"第 {index + 1} 段等级需 1 ≤ 下限 ≤ 上限", "error")
                    return
                if not (0 < hours <= 720):
                    self.snack(f"第 {index + 1} 段产蛋时长需 0–720 小时", "error")
                    return
                if not (1 <= capacity <= 100):
                    self.snack(f"第 {index + 1} 段巢位容量需 1–100", "error")
                    return
                if not (0 <= silver <= 100 and 0 <= gold <= 100
                        and silver + gold <= 100):
                    self.snack(f"第 {index + 1} 段概率按百分数填，银+金 ≤ 100", "error")
                    return
                rows.append([low, high, hours, capacity,
                             round(silver / 100.0, 4), round(gold / 100.0, 4)])
            rows.sort(key=lambda item: (item[0], item[1]))
            for prev, cur in zip(rows, rows[1:]):
                if cur[0] <= prev[1]:
                    self.snack(
                        f"等级段重叠：{prev[0]}–{prev[1]} 与 {cur[0]}–{cur[1]}", "error")
                    return
            self._write_kv_many({"egg_nest_bands": rows},
                                before={"egg_nest_bands": kv.get("egg_nest_bands")})
            self._after_write("蛋巢产蛋分段已保存")

        fields = []
        for index, band in enumerate(bands):
            band = list(band)
            fields += [
                (f"第{index + 1}段 等级下限", f"b{index}_low", band[0], "number"),
                (f"第{index + 1}段 等级上限", f"b{index}_high", band[1], "number"),
                (f"第{index + 1}段 产蛋时长(小时)", f"b{index}_hours",
                 f"{float(band[2]):g}", "number"),
                (f"第{index + 1}段 巢位容量", f"b{index}_cap", band[3], "number"),
                (f"第{index + 1}段 银纹蛋%", f"b{index}_silver",
                 _pct(band[4]), "number"),
                (f"第{index + 1}段 金纹蛋%", f"b{index}_gold",
                 _pct(band[5]), "number"),
            ]
        self.form_dialog("蛋巢产蛋分段", fields, submit, content_height=440)

    def _edit_nest(self):
        kv = self.kv
        wear = kv.get("nest_wear_ranges") or DEFAULTS["nest_wear_ranges"]
        caps = kv.get("care_base_cap") or DEFAULTS["care_base_cap"]
        refine = kv.get("nest_refine_shard_range") or DEFAULTS["nest_refine_shard_range"]
        minutes = kv.get("nest_repair_base_minutes") or DEFAULTS["nest_repair_base_minutes"]

        def submit(data):
            base = _int(data.get("base_durability"), -1)
            limit = _int(data.get("repair_limit"), -1)
            items = _int(data.get("items_per_repair"), -1)
            bonus = _float(data.get("bonus_cap"), -1)
            threshold = _int(data.get("durability_threshold"), -1)
            price = _int(data.get("shop_price"), -1)
            grace = _int(data.get("claim_grace"), -1)
            starters = _int(data.get("starter_fragments"), -1)
            starter_eggs = _int(data.get("starter_eggs"), -1)
            if not (1 <= base <= 100000):
                self.snack("四宝满耐久需 1–100000", "error")
                return
            if not (0 <= limit <= 99) or not (0 <= items <= 99):
                self.snack("可修次数/单次耗材需 0–99", "error")
                return
            if not (0 <= bonus <= 100):
                self.snack("修理加成封顶按百分数填，0–100", "error")
                return
            if not (0 <= threshold <= 100000) or not (0 <= price <= 9999):
                self.snack("提醒线需 0–100000，售价需 0–9999", "error")
                return
            if not (0 <= grace <= 1440):
                self.snack("领取保护期需 0–1440 分钟", "error")
                return
            if not (0 <= starters <= 100000) or not (0 <= starter_eggs <= 99):
                self.snack("新手碎片 0–100000、新手蛋 0–99", "error")
                return
            wear_map = {}
            for key in EGG_ORDER:
                low = _int(data.get(f"wear_{key}_low"), -1)
                high = _int(data.get(f"wear_{key}_high"), -1)
                if low < 1 or low > high or high > 99:
                    self.snack(f"{EGG_NAME[key]}磨损需 1 ≤ 下限 ≤ 上限 ≤ 99", "error")
                    return
                if high > base:
                    self.snack("单次磨损不能超过四宝满耐久", "error")
                    return
                wear_map[key] = [low, high]
            refine_pair = [_int(data.get("refine_low"), -1),
                           _int(data.get("refine_high"), -1)]
            if refine_pair[0] < 0 or refine_pair[0] > refine_pair[1]:
                self.snack("炼化返还碎片需 0 ≤ 下限 ≤ 上限", "error")
                return
            cap_map = {}
            for key in EGG_ORDER:
                value = _int(data.get(f"cap_{key}"), -1)
                if not (0 <= value <= 99):
                    self.snack(f"{EGG_NAME[key]}护理上限需 0–99", "error")
                    return
                cap_map[key] = value
            minute_map = {}
            for key in FIXTURE_NAMES:
                value = _int(data.get(f"min_{key}"), -1)
                if not (0 <= value <= 1440):
                    self.snack("修理耗时需 0–1440 分钟", "error")
                    return
                minute_map[key] = value
            self._write_kv_many({
                "nest_base_durability": base,
                "nest_fixture_repair_limit": limit,
                "nest_repair_items_per_repair": items,
                "nest_repair_bonus_cap": round(bonus / 100.0, 4),
                "nest_repair_durability_threshold": threshold,
                "nest_shop_price_diamonds": price,
                "claim_grace_minutes": grace,
                "starter_fragments": starters,
                "starter_eggs": starter_eggs,
                "nest_wear_ranges": wear_map,
                "nest_refine_shard_range": refine_pair,
                "care_base_cap": cap_map,
                "nest_repair_base_minutes": minute_map,
            }, before={k: kv.get(k) for k in
                       ("nest_base_durability", "nest_fixture_repair_limit",
                        "nest_repair_items_per_repair", "nest_repair_bonus_cap",
                        "nest_repair_durability_threshold", "nest_shop_price_diamonds",
                        "claim_grace_minutes", "starter_fragments", "starter_eggs",
                        "nest_wear_ranges", "nest_refine_shard_range",
                        "care_base_cap", "nest_repair_base_minutes")})
            self._after_write("蛋巢与四宝参数已保存")

        fields = [
            ("四宝满耐久", "base_durability", kv.get("nest_base_durability"), "number"),
            ("每件可修次数", "repair_limit",
             kv.get("nest_fixture_repair_limit"), "number"),
            ("单次修理耗材", "items_per_repair",
             kv.get("nest_repair_items_per_repair"), "number"),
            ("修理加成封顶 %", "bonus_cap",
             _pct(kv.get("nest_repair_bonus_cap")), "number"),
            ("低耐久提醒线", "durability_threshold",
             kv.get("nest_repair_durability_threshold"), "number"),
            ("四宝补给售价(晶钻)", "shop_price",
             kv.get("nest_shop_price_diamonds"), "number"),
            ("破壳领取保护期(分钟)", "claim_grace",
             kv.get("claim_grace_minutes"), "number"),
            ("新手蛋壳碎片", "starter_fragments", kv.get("starter_fragments"), "number"),
            ("新手送蛋数", "starter_eggs", kv.get("starter_eggs"), "number"),
        ]
        for key in EGG_ORDER:
            values = list(wear.get(key) or [4, 8])
            fields.append((f"{EGG_NAME[key]}每颗磨损下限", f"wear_{key}_low",
                           values[0], "number"))
            fields.append((f"{EGG_NAME[key]}每颗磨损上限", f"wear_{key}_high",
                           values[1], "number"))
        fields += [
            ("炼化返还碎片下限", "refine_low", int(refine[0]), "number"),
            ("炼化返还碎片上限", "refine_high", int(refine[1]), "number"),
        ]
        for key in EGG_ORDER:
            fields.append((f"{EGG_NAME[key]}护理上限(次)", f"cap_{key}",
                           caps.get(key, 1), "number"))
        for key, name in FIXTURE_NAMES.items():
            fields.append((f"{name}修理耗时(分钟)", f"min_{key}",
                           minutes.get(key, 0), "number"))
        self.form_dialog("蛋巢与四宝", fields, submit, content_height=460)

    def _edit_warm(self):
        kv = self.kv
        starter = kv.get("nest_starter_rewards") or DEFAULTS["nest_starter_rewards"]
        milestone = (kv.get("nest_milestone_rewards")
                     or DEFAULTS["nest_milestone_rewards"])

        def submit(data):
            cycle_days = _int(data.get("cycle_days"), -1)
            milestone_days = _int(data.get("milestone_days"), -1)
            bell = _int(data.get("daily_bell"), -1)
            if not (1 <= cycle_days <= 60):
                self.snack("暖巢周期需 1–60 天", "error")
                return
            if not (1 <= milestone_days <= 365):
                self.snack("里程碑天数需 1–365", "error")
                return
            if not (0 <= bell <= 99):
                self.snack("每日铃芯需 0–99", "error")
                return
            starter_map = {}
            milestone_map = {}
            for tag, target in (("s", starter_map), ("m", milestone_map)):
                for field in ("fragments", "egg_liquid", "mist", "bells"):
                    value = _int(data.get(f"{tag}_{field}"), -1)
                    if value < 0 or value > 99999:
                        self.snack("奖励数量需 0–99999", "error")
                        return
                    target[field] = value
            self._write_kv_many({
                "nest_cycle_days": cycle_days,
                "nest_milestone_days": milestone_days,
                "nest_daily_bell": bell,
                "nest_starter_rewards": starter_map,
                "nest_milestone_rewards": milestone_map,
            }, before={k: kv.get(k) for k in
                       ("nest_cycle_days", "nest_milestone_days", "nest_daily_bell",
                        "nest_starter_rewards", "nest_milestone_rewards")})
            self._after_write("暖巢补给参数已保存")

        fields = [
            ("暖巢周期天数", "cycle_days", kv.get("nest_cycle_days"), "number"),
            ("里程碑天数", "milestone_days", kv.get("nest_milestone_days"), "number"),
            ("每日铃芯", "daily_bell", kv.get("nest_daily_bell"), "number"),
        ]
        for field, label in (("fragments", "蛋壳碎片"), ("egg_liquid", "蛋液"),
                             ("mist", "灵露"), ("bells", "铃芯")):
            fields.append((f"新手礼 {label}", f"s_{field}",
                           starter.get(field, 0), "number"))
        for field, label in (("fragments", "蛋壳碎片"), ("egg_liquid", "蛋液"),
                             ("mist", "灵露"), ("bells", "铃芯")):
            fields.append((f"里程碑 {label}", f"m_{field}",
                           milestone.get(field, 0), "number"))
        self.form_dialog("暖巢补给", fields, submit, content_height=430)

    def _edit_cycle(self):
        kv = self.kv
        cycle = kv.get("nest_cycle_rewards") or DEFAULTS["nest_cycle_rewards"]
        lines = []
        for day in range(1, 8):
            entry = cycle.get(str(day)) or {}
            lines.append(f"{day}:{entry.get('fragments', 0)},"
                         f"{entry.get('egg_liquid', 0)},{entry.get('mist', 0)},"
                         f"{entry.get('bells', 0)}")

        def submit(data):
            parsed = {}
            text = str(data.get("cycle_text") or "")
            for raw in text.replace("，", ",").splitlines():
                raw = raw.strip()
                if not raw:
                    continue
                if ":" not in raw:
                    self.snack("每行格式：天数:碎片,蛋液,灵露,铃芯", "error")
                    return
                head, tail = raw.split(":", 1)
                day = _int(head, -1)
                parts = [p.strip() for p in tail.split(",")]
                if day < 1 or day > 60 or len(parts) != 4:
                    self.snack(f"第「{raw}」行格式不对", "error")
                    return
                values = [_int(p, -1) for p in parts]
                if any(v < 0 or v > 99999 for v in values):
                    self.snack("奖励数量需 0–99999", "error")
                    return
                parsed[str(day)] = dict(fragments=values[0], egg_liquid=values[1],
                                        mist=values[2], bells=values[3])
            if str(1) not in parsed:
                self.snack("至少要有第 1 天的奖励", "error")
                return
            self._write_kv_many({"nest_cycle_rewards": parsed},
                                before={"nest_cycle_rewards": kv.get("nest_cycle_rewards")})
            self._after_write("暖巢每日奖励已保存")

        self.form_dialog(
            "暖巢每日奖励（每行：天数:碎片,蛋液,灵露,铃芯）",
            [("每日奖励", "cycle_text", "\n".join(lines), "textarea")],
            submit, content_height=300)

    # ------------------------------------------------------------ 第三批：成长/成色/评分
    def _edit_growth(self):
        kv = self.kv
        qcoeff = kv.get("quality_coeff") or DEFAULTS["quality_coeff"]
        qbase = kv.get("quality_base_coeff") or DEFAULTS["quality_base_coeff"]
        qcap = kv.get("quality_star_cap") or DEFAULTS["quality_star_cap"]
        star_coeff = kv.get("star_coeff") or DEFAULTS["star_coeff"]
        soul = kv.get("star_soul_cost") or DEFAULTS["star_soul_cost"]
        exp_table = kv.get("pet_level_exp_table") or DEFAULTS["pet_level_exp_table"]

        def submit(data):
            level_max = _int(data.get("level_max"), -1)
            if not (1 <= level_max <= 99):
                self.snack("等级上限需 1–99", "error")
                return
            new_coeff = {}
            new_base = {}
            new_cap = {}
            for key in EGG_ORDER:
                value = _float(data.get(f"coeff_{key}"), -1)
                if not (0.1 <= value <= 5):
                    self.snack(f"{PET_QUALITY_CN[key]}天赋系数需 0.1–5", "error")
                    return
                new_coeff[key] = round(value, 4)
                value = _float(data.get(f"base_{key}"), -1)
                if not (0.1 <= value <= 5):
                    self.snack(f"{PET_QUALITY_CN[key]}四维系需 0.1–5", "error")
                    return
                new_base[key] = round(value, 4)
                value = _int(data.get(f"cap_{key}"), -1)
                if not (1 <= value <= 5):
                    self.snack(f"{PET_QUALITY_CN[key]}星级上限需 1–5", "error")
                    return
                new_cap[key] = value
            new_star = {}
            for star in (1, 2, 3, 4, 5):
                value = _float(data.get(f"star_{star}"), -1)
                if not (0.1 <= value <= 5):
                    self.snack(f"{star} 星倍率需 0.1–5", "error")
                    return
                new_star[str(star)] = round(value, 4)
            mutation = _float(data.get("mutation"), -1)
            if not (0.5 <= mutation <= 5):
                self.snack("变异倍率需 0.5–5", "error")
                return
            new_soul = {}
            for star in (1, 2, 3, 4):
                value = _int(data.get(f"soul_{star}"), -1)
                if not (0 <= value <= 99):
                    self.snack(f"{star}→{star + 1} 星魂需 0–99", "error")
                    return
                new_soul[str(star)] = value
            raw = str(data.get("exp_text") or "").replace("，", ",")
            table = []
            for part in raw.replace("\n", ",").split(","):
                part = part.strip()
                if not part:
                    continue
                value = _int(part, -1)
                if value <= 0:
                    self.snack("经验表只能填正整数", "error")
                    return
                table.append(value)
            if len(table) != level_max - 1:
                self.snack(f"经验表 {len(table)} 个数，等级上限 {level_max} "
                           f"需要 {level_max - 1} 个", "error")
                return
            self._write_kv_many({
                "quality_coeff": new_coeff,
                "quality_base_coeff": new_base,
                "quality_star_cap": new_cap,
                "star_coeff": new_star,
                "mutation_coeff": round(mutation, 4),
                "pet_level_max": level_max,
                "pet_level_exp_table": table,
                "star_soul_cost": new_soul,
            }, before={k: kv.get(k) for k in
                       ("quality_coeff", "quality_base_coeff", "quality_star_cap",
                        "star_coeff", "mutation_coeff", "pet_level_max",
                        "pet_level_exp_table", "star_soul_cost")})
            self._after_write("成长与星级参数已保存")

        fields = []
        for key in EGG_ORDER:
            fields.append((f"{PET_QUALITY_CN[key]}天赋系数", f"coeff_{key}",
                           f"{float(qcoeff.get(key, 1)):g}", "number"))
        for key in EGG_ORDER:
            fields.append((f"{PET_QUALITY_CN[key]}四维系", f"base_{key}",
                           f"{float(qbase.get(key, 1)):g}", "number"))
        for key in EGG_ORDER:
            fields.append((f"{PET_QUALITY_CN[key]}星级上限", f"cap_{key}",
                           int(qcap.get(key, 3)), "number"))
        for star in (1, 2, 3, 4, 5):
            fields.append((f"{star} 星倍率", f"star_{star}",
                           f"{float(star_coeff.get(str(star), 1)):g}", "number"))
        fields.append(("异色变异倍率", "mutation",
                       f"{float(kv.get('mutation_coeff', 1.1)):g}", "number"))
        fields.append(("等级上限", "level_max", kv.get("pet_level_max"), "number"))
        for star in (1, 2, 3, 4):
            fields.append((f"{star}→{star + 1} 星星魂", f"soul_{star}",
                           int(soul.get(str(star), 0)), "number"))
        fields.append(("升级经验表（逗号分隔，个数=上限-1）", "exp_text",
                       ",".join(str(int(v)) for v in exp_table), "textarea"))
        self.form_dialog("灵宠成长与星级", fields, submit, content_height=560)

    def _edit_grade(self):
        kv = self.kv
        bands = kv.get("talent_grade_bands") or DEFAULTS["talent_grade_bands"]
        open_w = (kv.get("talent_open_grade_weights")
                  or DEFAULTS["talent_open_grade_weights"])
        gcoeff = (kv.get("talent_grade_value_coeff")
                  or DEFAULTS["talent_grade_value_coeff"])

        def submit(data):
            new_bands = []
            for grade in (1, 2, 3, 4, 5):
                low = _int(data.get(f"lo_{grade}"), -1)
                high = _int(data.get(f"hi_{grade}"), -1)
                if low < 1 or low > high:
                    self.snack(f"{GRADE_CN[grade]}档要 1 ≤ 下限 ≤ 上限", "error")
                    return
                new_bands.append([low, high])
            for prev, cur in zip(new_bands, new_bands[1:]):
                if cur[0] <= prev[1]:
                    self.snack(f"成色区间重叠：{prev} 与 {cur}", "error")
                    return
            new_open = {}
            for grade in (1, 2, 3, 4, 5):
                value = _float(data.get(f"open_{grade}"), -1)
                if not (0 <= value <= 100):
                    self.snack("开槽概率需 0–100%", "error")
                    return
                new_open[str(grade)] = round(value, 2)
            if sum(new_open.values()) <= 0:
                self.snack("开槽概率合计不能为 0", "error")
                return
            new_coeff = {}
            for grade in (1, 2, 3, 4, 5):
                value = _float(data.get(f"coeff_{grade}"), -1)
                if not (0 <= value <= 10):
                    self.snack("槽值倍率需 0–10", "error")
                    return
                new_coeff[str(grade)] = round(value, 4)
            spread_pct = _float(data.get("spread"), -1)
            if not (0 <= spread_pct <= 50):
                self.snack("档内浮动需 0–50%", "error")
                return
            self._write_kv_many({
                "talent_grade_bands": new_bands,
                "talent_open_grade_weights": new_open,
                "talent_grade_value_coeff": new_coeff,
                "talent_grade_tier_spread": round(spread_pct / 100.0, 4),
            }, before={k: kv.get(k) for k in
                       ("talent_grade_bands", "talent_open_grade_weights",
                        "talent_grade_value_coeff", "talent_grade_tier_spread")})
            self._after_write("天赋成色参数已保存")

        fields = []
        for index, grade in enumerate((1, 2, 3, 4, 5)):
            band = list(bands[index]) if index < len(bands) else [80, 89]
            fields.append((f"{GRADE_CN[grade]}档槽值下限", f"lo_{grade}",
                           int(band[0]), "number"))
            fields.append((f"{GRADE_CN[grade]}档槽值上限", f"hi_{grade}",
                           int(band[1]), "number"))
        for grade in (1, 2, 3, 4, 5):
            fields.append((f"{GRADE_CN[grade]}开槽概率 %", f"open_{grade}",
                           f"{float(open_w.get(str(grade), 0)):g}", "number"))
        for grade in (1, 2, 3, 4, 5):
            fields.append((f"{GRADE_CN[grade]}槽值倍率", f"coeff_{grade}",
                           f"{float(gcoeff.get(str(grade), 1)):g}", "number"))
        fields.append(("档内浮动 %", "spread",
                       _pct(kv.get("talent_grade_tier_spread")), "number"))
        self.form_dialog("天赋成色（五档）", fields, submit, content_height=520)

    def _edit_score(self):
        kv = self.kv
        weights = kv.get("score_weights") or DEFAULTS["score_weights"]
        caps = kv.get("stat_caps") or DEFAULTS["stat_caps"]
        thresholds = (kv.get("score_grade_thresholds")
                      or DEFAULTS["score_grade_thresholds"])
        comp = kv.get("quality_component") or DEFAULTS["quality_component"]

        def submit(data):
            new_weights = {}
            for key in SCORE_WEIGHT_KEYS:
                value = _float(data.get(f"w_{key}"), -1)
                if not (0 <= value <= 1):
                    self.snack(f"{SCORE_WEIGHT_CN[key]}权重需 0–1", "error")
                    return
                new_weights[key] = round(value, 4)
            total = sum(new_weights.values())
            if not (0.99 <= total <= 1.01):
                self.snack(f"权重合计必须≈1.000（当前 {total:.3f}）", "error")
                return
            new_caps = {}
            for key in STAT_CAP_KEYS:
                value = _float(data.get(f"cap_{key}"), -1)
                if not (0 <= value <= 100000):
                    self.snack(f"{STAT_CAP_CN[key]}上限需 0–100000", "error")
                    return
                new_caps[key] = round(value, 4)
            new_th = []
            for letter in ("S", "A", "B", "C"):
                value = _float(data.get(f"th_{letter}"), -1)
                if not (0 <= value <= 1000):
                    self.snack(f"{letter} 档门槛需 0–1000", "error")
                    return
                new_th.append(round(value, 2))
            if not all(a > b for a, b in zip(new_th, new_th[1:])):
                self.snack("门槛必须 S > A > B > C", "error")
                return
            new_comp = {}
            for key in EGG_ORDER:
                value = _float(data.get(f"comp_{key}"), -1)
                if not (0 <= value <= 1):
                    self.snack(f"{PET_QUALITY_CN[key]}分量需 0–1", "error")
                    return
                new_comp[key] = round(value, 4)
            self._write_kv_many({
                "score_weights": new_weights,
                "stat_caps": new_caps,
                "score_grade_thresholds": new_th,
                "quality_component": new_comp,
            }, before={k: kv.get(k) for k in
                       ("score_weights", "stat_caps", "score_grade_thresholds",
                        "quality_component")})
            self._after_write("灵宠评分参数已保存")

        fields = []
        for key in SCORE_WEIGHT_KEYS:
            fields.append((f"{SCORE_WEIGHT_CN[key]}权重", f"w_{key}",
                           f"{float(weights.get(key, 0)):g}", "number"))
        for key in STAT_CAP_KEYS:
            fields.append((f"{STAT_CAP_CN[key]}上限", f"cap_{key}",
                           f"{float(caps.get(key, 0)):g}", "number"))
        for index, letter in enumerate(("S", "A", "B", "C")):
            fields.append((f"{letter} 档门槛", f"th_{letter}",
                           f"{float(thresholds[index]):g}", "number"))
        for key in EGG_ORDER:
            fields.append((f"{PET_QUALITY_CN[key]}评分分量", f"comp_{key}",
                           f"{float(comp.get(key, 0)):g}", "number"))
        self.form_dialog("灵宠评分", fields, submit, content_height=560)

    # ------------------------------------------------------------ 第四批：灵犀/喂养
    def _edit_spirit(self):
        kv = self.kv
        caps = kv.get("spirit_tier_caps") or DEFAULTS["spirit_tier_caps"]
        mults = kv.get("spirit_tier_mult") or DEFAULTS["spirit_tier_mult"]
        contrib = (kv.get("spirit_tier_contribution")
                   or DEFAULTS["spirit_tier_contribution"])

        def submit(data):
            spirit_max = _int(data.get("spirit_max"), -1)
            if not (10 <= spirit_max <= 1000):
                self.snack("灵犀上限需 10–1000", "error")
                return
            affinity = _int(data.get("affinity_max"), -1)
            if not (10 <= affinity <= 1000):
                self.snack("亲密度上限需 10–1000", "error")
                return
            bell = _int(data.get("spirit_bell_gain"), -1)
            if not (1 <= bell <= 100):
                self.snack("灵犀铃加成需 1–100", "error")
                return
            rapport_max = _int(data.get("rapport_max"), -1)
            if not (1 <= rapport_max <= 20):
                self.snack("默契上限需 1–20", "error")
                return
            bonus = _int(data.get("rapport_gain_bonus"), -1)
            if not (0 <= bonus <= 10):
                self.snack("高默契额外亲密需 0–10", "error")
                return
            bond_pct = _float(data.get("rapport_bond_pct"), -1)
            if not (0 <= bond_pct <= 50):
                self.snack("每点结缘礼需 0–50%", "error")
                return
            bond_max = _float(data.get("bond_bonus_max"), -1)
            if not (0 <= bond_max <= 100):
                self.snack("结缘礼封顶需 0–100%", "error")
                return
            new_caps = []
            for index, name in enumerate(SPIRIT_TIER_NAMES):
                value = _int(data.get(f"cap_{index}"), -1)
                if value < 1 or value > 9999:
                    self.snack(f"{name}档上限需 1–9999", "error")
                    return
                new_caps.append(value)
            if not all(a < b for a, b in zip(new_caps, new_caps[1:])):
                self.snack("灵犀四档上限必须严格递增", "error")
                return
            if new_caps[-1] > spirit_max:
                self.snack(f"末档上限不能超过灵犀上限 {spirit_max}", "error")
                return
            new_caps[-1] = spirit_max
            new_mults = []
            for index, name in enumerate(SPIRIT_TIER_NAMES):
                value = _float(data.get(f"mult_{index}"), -1)
                if not (1.0 <= value <= 5.0):
                    self.snack(f"{name}档倍率需 1–5", "error")
                    return
                new_mults.append(round(value, 3))
            if not all(a <= b for a, b in zip(new_mults, new_mults[1:])):
                self.snack("灵犀倍率要逐档不降", "error")
                return
            new_contrib = []
            for index, name in enumerate(SPIRIT_TIER_NAMES):
                value = _float(data.get(f"contrib_{index}"), -1)
                if not (0 <= value <= 100):
                    self.snack(f"{name}档静心 P 需 0–100%", "error")
                    return
                new_contrib.append(round(value / 100.0, 4))
            if not all(a <= b for a, b in zip(new_contrib, new_contrib[1:])):
                self.snack("静心 P 贡献要逐档不降", "error")
                return
            self._write_kv_many({
                "affinity_max": affinity,
                "spirit_max": spirit_max,
                "spirit_bell_gain": bell,
                "rapport_max": rapport_max,
                "rapport_gain_bonus": bonus,
                "rapport_bond_pct": round(bond_pct, 1),
                "bond_bonus_max": round(bond_max, 1),
                "spirit_tier_caps": new_caps,
                "spirit_tier_mult": new_mults,
                "spirit_tier_contribution": new_contrib,
            }, before={k: kv.get(k) for k in
                       ("affinity_max", "spirit_max", "spirit_bell_gain",
                        "rapport_max", "rapport_gain_bonus",
                        "rapport_bond_pct", "bond_bonus_max",
                        "spirit_tier_caps", "spirit_tier_mult",
                        "spirit_tier_contribution")})
            self._after_write("灵犀与亲密度参数已保存")

        fields = [
            ("亲密度上限", "affinity_max", kv.get("affinity_max", 100), "number"),
            ("灵犀上限", "spirit_max", kv.get("spirit_max", 100), "number"),
            ("灵犀铃每次加灵犀", "spirit_bell_gain",
             kv.get("spirit_bell_gain", 5), "number"),
            ("默契上限", "rapport_max", kv.get("rapport_max", 5), "number"),
            ("高默契额外亲密", "rapport_gain_bonus",
             kv.get("rapport_gain_bonus", 2), "number"),
            ("每点默契结缘礼 %", "rapport_bond_pct",
             kv.get("rapport_bond_pct", 4), "number"),
            ("默契结缘礼封顶 %", "bond_bonus_max",
             kv.get("bond_bonus_max", 20), "number"),
        ]
        for index, name in enumerate(SPIRIT_TIER_NAMES):
            fields.append((f"{name}档上限", f"cap_{index}",
                           int(caps[index]) if index < len(caps) else 100,
                           "number"))
        for index, name in enumerate(SPIRIT_TIER_NAMES):
            value = mults[index] if index < len(mults) else 1.0
            fields.append((f"{name}档倍率", f"mult_{index}",
                           f"{float(value):g}", "number"))
        for index, name in enumerate(SPIRIT_TIER_NAMES):
            value = contrib[index] if index < len(contrib) else 0
            fields.append((f"{name}档静心 P %", f"contrib_{index}",
                           _pct(value), "number"))
        self.form_dialog("灵犀与亲密度", fields, submit, content_height=560)

    # ------------------------------------------------------------ 编辑：本命
    def _edit_fate(self):
        kv = self.kv
        fate = kv.get("fate_values") or DEFAULTS["fate_values"]
        gates = kv.get("fate_talent_requirements") or DEFAULTS["fate_talent_requirements"]
        starts = kv.get("fate_tier_starts") or DEFAULTS["fate_tier_starts"]
        bonus = kv.get("fate_quality_bonus") or DEFAULTS["fate_quality_bonus"]

        def submit(data):
            values = {}
            for zodiac, name, _label, kind, low, high in FATE_ZODIACS:
                text = str(data.get(f"fate_{zodiac}") or "")
                text = (text.replace("，", ",").replace("、", ",")
                        .replace(" ", ",").replace("；", ","))
                parts = [piece for piece in text.split(",") if piece.strip()]
                if len(parts) != FATE_LEVEL_COUNT:
                    self.snack(
                        f"「{name}」要正好 {FATE_LEVEL_COUNT} 个数，"
                        f"当前 {len(parts)} 个", "error")
                    return
                mult = FATE_KIND_UNIT.get(kind, ("", 1.0))[1]
                try:
                    raw = [round(float(piece) / mult, 4) for piece in parts]
                except (TypeError, ValueError):
                    self.snack(f"「{name}」有非数字内容", "error")
                    return
                for value in raw:
                    if value < low - 1e-9 or value > high + 1e-9:
                        limit = (f"{low * mult:g}–{high * mult:g}"
                                 if mult != 1.0 else f"{low:g}–{high:g}")
                        self.snack(f"「{name}」每级要落在 {limit} 之内", "error")
                        return
                descends = kind == "pct_down"
                pairs = list(zip(raw, raw[1:]))
                ok = (all(a >= b for a, b in pairs) if descends
                      else all(a <= b for a, b in pairs))
                if not ok:
                    self.snack(f"「{name}」" +
                               ("要逐级不变差（负得更多）" if descends
                                else "要逐级不降"), "error")
                    return
                values[str(zodiac)] = [int(v) if kind == "int" else v
                                       for v in raw]
            tier_starts = [_int(data.get(f"start_{index}"), -1)
                           for index in range(5)]
            if not all(a < b for a, b in zip(tier_starts, tier_starts[1:])):
                self.snack("五档起算只数要严格递增", "error")
                return
            quality = {key: _int(data.get(f"bonus_{key}"), -1)
                       for key in ("normal", "silver", "gold")}
            if not (0 <= quality["normal"] <= quality["silver"]
                    <= quality["gold"] <= 6):
                self.snack("品质补差要 0 ≤ 普通 ≤ 银 ≤ 金 ≤ 6", "error")
                return
            gate = {}
            for zodiac, _name, _label, _kind, _low, _high in FATE_ZODIACS:
                label = str(data.get(f"gate_{zodiac}") or "无前置")
                key = FATE_GATE_BY_LABEL.get(label)
                if key:
                    gate[str(zodiac)] = key
            self._write_kv_many({
                "fate_values": values,
                "fate_talent_requirements": gate,
                "fate_tier_starts": tier_starts,
                "fate_quality_bonus": quality,
            }, before={k: kv.get(k) for k in
                       ("fate_values", "fate_talent_requirements",
                        "fate_tier_starts", "fate_quality_bonus")})
            self._after_write("本命参数已保存（等级/效果文案即时生效）")

        fields = []
        for zodiac, name, label, kind, _low, _high in FATE_ZODIACS:
            row = fate.get(str(zodiac)) or \
                DEFAULTS["fate_values"].get(str(zodiac)) or []
            text = "，".join(_fate_text(value, kind)
                            for value in list(row)[:FATE_LEVEL_COUNT])
            unit = FATE_KIND_UNIT.get(kind, ("", 1.0))[0]
            suffix = f"（{unit}）" if unit else "（整数）"
            fields.append((f"{name}·{label}{suffix} Lv1–Lv7",
                           f"fate_{zodiac}", text, "text"))
        for index in range(5):
            fields.append((f"第{index + 1}档起算只数", f"start_{index}",
                           int(starts[index]) if index < len(starts) else index + 1,
                           "number"))
        for key in ("normal", "silver", "gold"):
            fields.append((f"{PET_QUALITY_CN[key]}品质补差（档）", f"bonus_{key}",
                           int(bonus.get(key) or 0), "number"))
        for zodiac, name, _label, _kind, _low, _high in FATE_ZODIACS:
            want = gates.get(str(zodiac)) or ""
            label = TALENT_CN.get(want, "无前置")
            fields.append((f"{name}前置天赋", f"gate_{zodiac}", label,
                           FATE_GATE_LABELS))
        self.form_dialog("本命 12 生肖", fields, submit, content_height=680)

    # ------------------------------------------------------------ 编辑：觅宠境
    def _edit_grove(self):
        kv = self.kv

        def submit(data):
            limit = _int(data.get("grove_limit"), -1)
            hours = _int(data.get("grove_hours"), -1)
            lost = _int(data.get("grove_lost"), -1)
            death = _int(data.get("grove_death"), -1)
            chance = _float(data.get("drop_chance"), -1)
            drop_qty = _int(data.get("drop_qty"), -1)
            lost_qty = _int(data.get("lost_qty"), -1)
            coeff = _float(data.get("insignia_coeff"), -1)
            if not (1 <= limit <= 200):
                self.snack("灵谷上限需在 1–200 只之间", "error")
                return
            if not (1 <= hours <= 720):
                self.snack("离谷时限需在 1–720 小时之间", "error")
                return
            if not (0 <= lost <= 100 and 0 <= death <= 100):
                self.snack("走失 / 死亡权重需在 0–100 之间", "error")
                return
            if lost + death != 100:
                self.snack(f"走失 {lost}% + 死亡 {death}% = {lost + death}%，"
                           "必须等于 100%", "error")
                return
            if not (0 <= chance <= 100):
                self.snack("死亡掉铃概率需在 0–100% 之间", "error")
                return
            if drop_qty < 0 or drop_qty > 99 or lost_qty < 0 or lost_qty > 99:
                self.snack("掉落个数需在 0–99 之间", "error")
                return
            if not (1.0 <= coeff <= 5.0):
                self.snack("灵印倍率需在 1.00–5.00 之间", "error")
                return
            self._write_kv_many({
                "meet_grove_limit": limit,
                "meet_grove_hours": hours,
                "meet_lost_weight": lost,
                "meet_death_weight": death,
                "death_drop_chance": round(chance / 100.0, 4),
                "death_drop_quantity": drop_qty,
                "lost_feed_drop_quantity": lost_qty,
                "insignia_coeff": round(coeff, 2),
            }, before={k: kv.get(k) for k in (
                "meet_grove_limit", "meet_grove_hours", "meet_lost_weight",
                "meet_death_weight", "death_drop_chance", "death_drop_quantity",
                "lost_feed_drop_quantity", "insignia_coeff")})
            self._after_write(
                f"觅宠境已保存：{limit} 只 / {hours} 小时 / {lost}:{death}，"
                f"灵印 ×{coeff:.2f}")

        fields = [
            ("灵谷同时保留上限（只）", "grove_limit",
             int(kv.get("meet_grove_limit", DEFAULTS["meet_grove_limit"])),
             "number"),
            ("破壳到强制离谷（小时）", "grove_hours",
             int(kv.get("meet_grove_hours", DEFAULTS["meet_grove_hours"])),
             "number"),
            ("走失权重（%，与死亡合计 100）", "grove_lost",
             int(kv.get("meet_lost_weight", DEFAULTS["meet_lost_weight"])),
             "number"),
            ("死亡权重（%，与走失合计 100）", "grove_death",
             int(kv.get("meet_death_weight", DEFAULTS["meet_death_weight"])),
             "number"),
            ("死亡掉灵犀铃概率（%）", "drop_chance",
             round(float(kv.get("death_drop_chance",
                                DEFAULTS["death_drop_chance"])) * 100, 1),
             "number"),
            ("死亡掉铃个数（枚）", "drop_qty",
             int(kv.get("death_drop_quantity", DEFAULTS["death_drop_quantity"])),
             "number"),
            ("走失遗落喂养道具（件）", "lost_qty",
             int(kv.get("lost_feed_drop_quantity",
                        DEFAULTS["lost_feed_drop_quantity"])), "number"),
            ("灵印匹配倍率（倍）", "insignia_coeff",
             round(float(kv.get("insignia_coeff", DEFAULTS["insignia_coeff"])), 2),
             "number"),
        ]
        self.form_dialog("觅宠境与灵印", fields, submit, content_height=520)

    # ------------------------------------------------------------ 编辑：时享卡
    def _edit_time_card(self):
        kv = self.kv

        def submit(data):
            seconds = _int(data.get("tc_seconds"), 0)
            cards = _int(data.get("tc_cards"), 0)
            pool = _int(data.get("tc_pool"), 0)
            online = _float(data.get("tc_online"), -1)
            offline = _float(data.get("tc_offline"), -1)
            divisor = _float(data.get("tc_divisor"), -1)
            stale = _int(data.get("tc_stale"), 0)
            gap = _int(data.get("tc_gap"), 0)
            wd = (_int(data.get("wd_sessions"), 0), _int(data.get("wd_per"), 0),
                  _int(data.get("wd_cards"), 0))
            rest = (_int(data.get("rest_sessions"), 0),
                    _int(data.get("rest_per"), 0),
                    _int(data.get("rest_cards"), 0))
            if not (60 <= seconds <= 86400):
                self.snack("每张卡时长需在 60–86400 秒之间", "error")
                return
            if not (1 <= cards <= 30):
                self.snack("卡夹上限需在 1–30 张之间", "error")
                return
            if not (60 <= pool <= 999999):
                self.snack("进度池上限需在 60–999999 秒之间", "error")
                return
            if pool < seconds:
                self.snack(f"进度池 {pool} 秒小于每张 {seconds} 秒，连 1 张都兑不出来",
                           "error")
                return
            if not (0 <= online <= 10 and 0 <= offline <= 10):
                self.snack("在线 / 离线倍率需在 0–10 之间", "error")
                return
            if not (1 <= divisor <= 100000):
                self.snack("增长除数需在 1–100000 之间", "error")
                return
            if not (30 <= stale <= 86400 and 30 <= gap <= 86400):
                self.snack("预留超时 / 心跳空档需在 30–86400 秒之间", "error")
                return
            for label, trio in (("平时", wd), ("休息日", rest)):
                if not (0 <= trio[0] <= 20):
                    self.snack(f"{label}每日次数需在 0–20 之间", "error")
                    return
                if not (0 <= trio[1] <= 20):
                    self.snack(f"{label}单次张数需在 0–20 之间", "error")
                    return
                if not (0 <= trio[2] <= 99):
                    self.snack(f"{label}每日张数需在 0–99 之间", "error")
                    return
                if trio[1] * trio[0] < trio[2]:
                    self.snack(f"{label} 次数×单次 {trio[1] * trio[0]} 张 < 全天 {trio[2]} 张，"
                               "全天额度会拿不满", "error")
                    return
            self._write_kv_many({
                "time_card_seconds_per_card": seconds,
                "time_card_max_cards": cards,
                "time_card_pool_max": pool,
                "time_card_online_rate": round(online, 2),
                "time_card_offline_rate": round(offline, 2),
                "time_card_rate_divisor": round(divisor, 2),
                "time_card_stale_reserve_seconds": stale,
                "time_card_online_max_gap_seconds": gap,
                "time_card_wd_sessions": wd[0],
                "time_card_wd_per_session": wd[1],
                "time_card_wd_cards": wd[2],
                "time_card_rest_sessions": rest[0],
                "time_card_rest_per_session": rest[1],
                "time_card_rest_cards": rest[2],
            }, before={k: kv.get(k) for k in (
                "time_card_seconds_per_card", "time_card_max_cards",
                "time_card_pool_max", "time_card_online_rate",
                "time_card_offline_rate", "time_card_rate_divisor",
                "time_card_stale_reserve_seconds",
                "time_card_online_max_gap_seconds", "time_card_wd_sessions",
                "time_card_wd_per_session", "time_card_wd_cards",
                "time_card_rest_sessions", "time_card_rest_per_session",
                "time_card_rest_cards")})
            self._after_write(
                f"时享卡已保存：每张 {seconds} 秒 / {cards} 张，"
                f"在线×{online:.1f} 离线×{offline:.1f}")

        fields = [
            ("每张卡时长（秒，600=10 分钟）", "tc_seconds",
             int(kv.get("time_card_seconds_per_card",
                        DEFAULTS["time_card_seconds_per_card"])), "number"),
            ("卡夹上限（张）", "tc_cards",
             int(kv.get("time_card_max_cards",
                        DEFAULTS["time_card_max_cards"])), "number"),
            ("进度池上限（秒，不够兑 1 张会被拦）", "tc_pool",
             int(kv.get("time_card_pool_max",
                        DEFAULTS["time_card_pool_max"])), "number"),
            ("在线累计倍率（倍）", "tc_online",
             float(kv.get("time_card_online_rate",
                          DEFAULTS["time_card_online_rate"])), "number"),
            ("离线累计倍率（倍）", "tc_offline",
             float(kv.get("time_card_offline_rate",
                          DEFAULTS["time_card_offline_rate"])), "number"),
            ("增长值除数（秒，越大越慢）", "tc_divisor",
             float(kv.get("time_card_rate_divisor",
                          DEFAULTS["time_card_rate_divisor"])), "number"),
            ("预留超时退回（秒）", "tc_stale",
             int(kv.get("time_card_stale_reserve_seconds",
                        DEFAULTS["time_card_stale_reserve_seconds"])), "number"),
            ("心跳空档上限（秒）", "tc_gap",
             int(kv.get("time_card_online_max_gap_seconds",
                        DEFAULTS["time_card_online_max_gap_seconds"])), "number"),
            ("平时 每日次数", "wd_sessions",
             int(kv.get("time_card_wd_sessions",
                        DEFAULTS["time_card_wd_sessions"])), "number"),
            ("平时 单次张数", "wd_per",
             int(kv.get("time_card_wd_per_session",
                        DEFAULTS["time_card_wd_per_session"])), "number"),
            ("平时 每日张数", "wd_cards",
             int(kv.get("time_card_wd_cards",
                        DEFAULTS["time_card_wd_cards"])), "number"),
            ("休息日 每日次数", "rest_sessions",
             int(kv.get("time_card_rest_sessions",
                        DEFAULTS["time_card_rest_sessions"])), "number"),
            ("休息日 单次张数", "rest_per",
             int(kv.get("time_card_rest_per_session",
                        DEFAULTS["time_card_rest_per_session"])), "number"),
            ("休息日 每日张数", "rest_cards",
             int(kv.get("time_card_rest_cards",
                        DEFAULTS["time_card_rest_cards"])), "number"),
        ]
        self.form_dialog("时享卡", fields, submit, content_height=640)

    # ------------------------------------------------------------ 编辑：灵露
    def _edit_mist(self):
        kv = self.kv

        def submit(data):
            seconds = _int(data.get("mist_seconds"), 0)
            units = _int(data.get("mist_units"), 0)
            shell = _int(data.get("craft_shell"), -1)
            liquid = _int(data.get("craft_liquid"), -1)
            daily = _int(data.get("craft_daily"), -1)
            level = _int(data.get("craft_level"), 0)
            tier = _int(data.get("craft_tier"), 0)
            if not (60 <= seconds <= 86400):
                self.snack("每滴灵露时长需在 60–86400 秒之间", "error")
                return
            if not (1 <= units <= 99):
                self.snack("滴数上限需在 1–99 之间", "error")
                return
            if not (0 <= shell <= 9999 and 0 <= liquid <= 9999):
                self.snack("调和消耗需在 0–9999 之间", "error")
                return
            if not (0 <= daily <= 99):
                self.snack("调和每日次数需在 0–99 之间", "error")
                return
            if not (1 <= level <= 1000):
                self.snack("调和要求房间等级需在 1–1000 之间", "error")
                return
            if tier not in (1, 2, 3):
                self.snack("调和要求仓体档位只能是 1/2/3", "error")
                return
            self._write_kv_many({
                "mist_seconds_per_unit": seconds,
                "mist_max_units": units,
                "mist_craft_shell_cost": shell,
                "mist_craft_liquid_cost": liquid,
                "mist_craft_daily_limit": daily,
                "mist_craft_min_room_level": level,
                "mist_craft_min_pod_tier": tier,
            }, before={k: kv.get(k) for k in (
                "mist_seconds_per_unit", "mist_max_units",
                "mist_craft_shell_cost", "mist_craft_liquid_cost",
                "mist_craft_daily_limit", "mist_craft_min_room_level",
                "mist_craft_min_pod_tier")})
            self._after_write(
                f"灵露已保存：每滴 {seconds} 秒 × {units} 滴 = "
                f"{seconds * units // 60} 分钟上限")

        fields = [
            ("每滴灵露时长（秒，600=10 分钟）", "mist_seconds",
             int(kv.get("mist_seconds_per_unit",
                        DEFAULTS["mist_seconds_per_unit"])), "number"),
            ("静心滴数上限（滴）", "mist_units",
             int(kv.get("mist_max_units", DEFAULTS["mist_max_units"])), "number"),
            ("调和消耗蛋壳（壳）", "craft_shell",
             int(kv.get("mist_craft_shell_cost",
                        DEFAULTS["mist_craft_shell_cost"])), "number"),
            ("调和消耗蛋液（液）", "craft_liquid",
             int(kv.get("mist_craft_liquid_cost",
                        DEFAULTS["mist_craft_liquid_cost"])), "number"),
            ("调和每日次数（次）", "craft_daily",
             int(kv.get("mist_craft_daily_limit",
                        DEFAULTS["mist_craft_daily_limit"])), "number"),
            ("调和要求房间等级（级）", "craft_level",
             int(kv.get("mist_craft_min_room_level",
                        DEFAULTS["mist_craft_min_room_level"])), "number"),
            ("调和要求仓体档位（1/2/3，3=三仓全金辉）", "craft_tier",
             int(kv.get("mist_craft_min_pod_tier",
                        DEFAULTS["mist_craft_min_pod_tier"])), "number"),
        ]
        self.form_dialog("灵露与蛋壳调露", fields, submit, content_height=520)

    # ------------------------------------------------------------ 编辑：收蛋变异
    def _edit_mutation(self):
        kv = self.kv
        base = kv.get("mutation_base_chance") or DEFAULTS["mutation_base_chance"]

        def submit(data):
            normal = _float(data.get("mut_normal"), -1)
            silver = _float(data.get("mut_silver"), -1)
            gold = _float(data.get("mut_gold"), -1)
            care_pp = _float(data.get("mut_care_pp"), -1)
            for label, value in (("普通蛋基础概率", normal),
                                 ("银纹蛋基础概率", silver),
                                 ("金纹蛋基础概率", gold)):
                if not (0 <= value <= 100):
                    self.snack(f"{label}需在 0–100% 之间", "error")
                    return
            if not (0 <= care_pp <= 100):
                self.snack("每次照料增量需在 0–100pp 之间", "error")
                return
            if normal <= 0 and silver <= 0 and gold <= 0 and care_pp <= 0:
                self.snack("基础概率和照料增量全是 0，收蛋永远不会变异", "error")
                return
            self._write_kv_many({
                "mutation_base_chance": {
                    "normal": round(normal / 100.0, 4),
                    "silver": round(silver / 100.0, 4),
                    "gold": round(gold / 100.0, 4),
                },
                "mutation_care_pp": round(care_pp / 100.0, 4),
            }, before={k: kv.get(k) for k in (
                "mutation_base_chance", "mutation_care_pp")})
            self._after_write(
                f"收蛋变异已保存：基础 {normal:g}% / {silver:g}% / {gold:g}%，"
                f"每次照料 +{care_pp:g}pp")

        base = base or {}
        default_base = DEFAULTS["mutation_base_chance"]
        fields = [
            ("普通蛋基础概率（%）", "mut_normal",
             round(float(base.get("normal",
                                  default_base["normal"])) * 100, 2), "number"),
            ("银纹蛋基础概率（%）", "mut_silver",
             round(float(base.get("silver",
                                  default_base["silver"])) * 100, 2), "number"),
            ("金纹蛋基础概率（%）", "mut_gold",
             round(float(base.get("gold",
                                  default_base["gold"])) * 100, 2), "number"),
            ("每次成功照料加了几个百分点（pp）", "mut_care_pp",
             round(float(kv.get("mutation_care_pp",
                                DEFAULTS["mutation_care_pp"])) * 100, 2),
             "number"),
        ]
        self.form_dialog("收蛋变异", fields, submit, content_height=380)

    def _edit_feed(self):
        kv = self.kv
        feeds = kv.get("feed_items") or DEFAULTS["feed_items"]
        universal = kv.get("feed_universal") or DEFAULTS["feed_universal"]
        prices = kv.get("bond_item_prices") or DEFAULTS["bond_item_prices"]

        def submit(data):
            items = {}
            for index, name in enumerate(FEED_ITEM_ORDER):
                low = _int(data.get(f"low_{index}"), -1)
                high = _int(data.get(f"high_{index}"), -1)
                price = _int(data.get(f"price_{index}"), -1)
                if low < 1 or low > high:
                    self.snack(f"「{name}」要 1 ≤ 亲密下限 ≤ 上限", "error")
                    return
                if price < 0:
                    self.snack(f"「{name}」售价不能为负", "error")
                    return
                items[name] = dict(gain_low=low, gain_high=high, price=price)
            uni_low = _int(data.get("uni_low"), -1)
            uni_high = _int(data.get("uni_high"), -1)
            if uni_low < 1 or uni_low > uni_high:
                self.snack("灵犀铃要 1 ≤ 下限 ≤ 上限", "error")
                return
            token = {}
            for index, name in enumerate(BOND_TOKEN_NAMES):
                value = _int(data.get(f"token_{index}"), -1)
                if value < 0:
                    self.snack(f"「{name}」售价不能为负", "error")
                    return
                token[name] = value
            self._write_kv_many({
                "feed_items": items,
                "feed_universal": dict(gain_low=uni_low, gain_high=uni_high),
                "bond_item_prices": token,
            }, before={k: kv.get(k) for k in
                       ("feed_items", "feed_universal", "bond_item_prices")})
            self._after_write("喂养与信物参数已保存")

        fields = []
        for index, name in enumerate(FEED_ITEM_ORDER):
            entry = feeds.get(name) or {}
            fields.append((f"{name} 亲密下限", f"low_{index}",
                           int(entry.get("gain_low") or 0), "number"))
            fields.append((f"{name} 亲密上限", f"high_{index}",
                           int(entry.get("gain_high") or 0), "number"))
            fields.append((f"{name} 售价", f"price_{index}",
                           int(entry.get("price") or 0), "number"))
        fields.append(("灵犀铃亲密下限", "uni_low",
                       int(universal.get("gain_low") or 0), "number"))
        fields.append(("灵犀铃亲密上限", "uni_high",
                       int(universal.get("gain_high") or 0), "number"))
        for index, name in enumerate(BOND_TOKEN_NAMES):
            fields.append((f"{name}售价", f"token_{index}",
                           int(prices.get(name) or 0), "number"))
        self.form_dialog("觅宠喂养与信物", fields, submit, content_height=620)

    # ------------------------------------------------------------ 写入
    def _now_text(self):
        import datetime
        return (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime(
            "%Y-%m-%d %H:%M:%S")

    def _write_kv_many(self, items, before=None):
        """一次写多个键；由一个 on_submit 触发，云端逐条 upsert。"""
        now = self._now_text()
        try:
            for key, value in items.items():
                text = (json.dumps(value, ensure_ascii=False)
                        if isinstance(value, (list, dict)) else str(value))
                self.db.execute(
                    "INSERT INTO pet_game_config (group_name, config_key, config_value,"
                    " updated_at) VALUES (?,?,?,?)"
                    " ON CONFLICT(group_name, config_key) DO UPDATE SET"
                    " config_value=excluded.config_value, updated_at=excluded.updated_at",
                    (GROUP, key, text, now))
                self.kv[key] = value
        except Exception as exc:
            self.snack(f"保存失败: {exc}", "error")
            return
        self._log_operation("update_incubation_config", "pet_game_config",
                            ",".join(items.keys()), "孵化室配置",
                            f"改动 {len(items)} 项",
                            before_state=before, after_state=items)

    def _after_write(self, msg):
        self._render()
        self.snack(msg)

    def _restore_defaults(self):
        def do_restore():
            # 宝匣点数已迁到「灵宠宝匣」页单独维护，这里恢复默认不能顺手把它
            # 改回 0.2/0.2/6/100，否则宝匣页刚设的箱值会被悄悄覆盖。
            kv = {key: value for key, value in DEFAULTS.items()
                  if not str(key).startswith("chest_points_")}
            self._write_kv_many(dict(kv), before=dict(self.kv))
            now = self._now_text()
            try:
                for key, meta in EGG_DEFAULTS.items():
                    payload = {k: v for k, v in meta.items() if k != "name"}
                    self.db.execute(
                        "UPDATE pet_egg_type_config SET minutes=?, shards=?,"
                        " tier_required=?, extra_beans=?, diamond_chance=?,"
                        " return_egg_chance=?, exp=?, updated_at=? WHERE egg_key=?",
                        (payload["minutes"], payload["shards"],
                         payload["tier_required"], payload["extra_beans"],
                         payload["diamond_chance"], payload["return_egg_chance"],
                         payload["exp"], now, key))
            except Exception as exc:
                self.snack(f"蛋种恢复失败: {exc}", "error")
                return
            self._log_operation("restore_incubation_config", "pet_game_config",
                                "all", "孵化室配置", "恢复代码默认值")
            self._after_write("已恢复默认值（宝匣点数未动）")

        self.confirm_dialog(
            "恢复默认",
            "会把房间、仓体、蛋种、照料、蛋巢、灵宠成长、喂养、本命、觅宠境、"
            "时享卡与灵露改回代码默认值；宝匣点数在「灵宠宝匣」页单独维护，"
            "这里不会改动。确定吗？",
            do_restore)


