"""孵化室后台配置读取层。

后台（手机端 Flet 后台 / 桌面端 PyQt 后台）改云端配置表，游戏侧在这里读回，
再用 ``apply_to_incubation()`` 贴回 ``incubation_service`` 的模块常量。

设计口径：
- **常量即默认值**。表不存在、键缺失、值非法（越界/类型错）一律回退代码常量，
  后台清表后行为与改动前完全一致，绝不让游戏启动崩。
- 每个 db 实例缓存 ``CACHE_TTL_SECONDS`` 秒，避免每次进孵化室都打云端。
- 只做纯读取与校验，不写库、不依赖 PyQt/Pygame，方便后台脚本与测试直接 import。
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

CACHE_TTL_SECONDS = 60.0
CONFIG_GROUP = "incub"

# key -> (value_type, 说明, 台端显示名)
KV_META = {
    "room_max_level": ("int", "房间等级上限", "房间等级上限"),
    "room_anchors": ("json", "房间等级锚点（加速/碎片/槽位）", "房间锚点"),
    "upgrade_cost_multiplier": ("float", "房间升级房价总倍率", "房价倍率"),
    "room_cost_bases": ("json", "每段升级基础碎片", "房价基础"),
    "hatch_speed_cap": ("float", "孵化加速总封顶（%）", "加速封顶"),
    "pod_tiers": ("json", "三档仓体（加速/价格/队列/可孵蛋种/碎片加成）", "仓体"),
    "gold_egg_min_room_level": ("int", "金纹蛋最低房间等级", "金蛋门槛"),
    "care_time_ratio": ("json", "单次照料削减剩余时间区间", "照料比例"),
    "care_time_bonus_cap": ("float", "灵宠照料加成封顶", "照料加成封顶"),
    "care_event_chance": ("float", "照料事件触发概率", "事件概率"),
    "care_event_timeout_minutes": ("int", "照料事件处理时限（分钟）", "事件时限"),
    "care_event_cooldown_ratio": ("float", "下次触发冷却（占剩余时间）", "事件冷却"),
    "care_event_abandon_gap_minutes": ("int", "放弃后防连刷间隔（分钟）", "放弃间隔"),
    "care_kit_grant": ("int", "新号赠送照料工具箱数", "工具箱赠送"),
    # ---- 第二批：蛋巢 / 收蛋 / 暖巢 ----
    "spoil_days": ("json", "破壳待领的腐烂天数（每种蛋）", "腐烂天数"),
    "corrupt_ratio": ("json", "腐壳残值占正常碎片比例区间", "腐壳残值"),
    "egg_break_fragment_ratio": ("json", "主动碎蛋给碎片比例区间", "碎蛋碎片"),
    "egg_break_liquid_ranges": ("json", "主动碎蛋给蛋液数量区间（每种蛋）", "碎蛋蛋液"),
    "care_base_cap": ("json", "单颗蛋照料上限（按蛋品质）", "单蛋照料上限"),
    "egg_nest_bands": ("json", "蛋巢产出分段（时长/容量/银金概率）", "蛋巢产出"),
    "nest_base_durability": ("int", "蛋巢四宝基础耐久", "四宝基础耐久"),
    "nest_wear_ranges": ("json", "四宝每产一枚蛋的磨损区间（每种蛋）", "四宝磨损"),
    "nest_fixture_repair_limit": ("int", "四宝一生最多修理次数", "四宝修理次数"),
    "nest_refine_shard_range": ("json", "废弃四宝炼化给晶钻碎片区间", "四宝炼化"),
    "nest_repair_items_per_repair": ("int", "单次修理消耗辅料个数", "修理辅料"),
    "nest_repair_base_minutes": ("json", "四宝满耐久修复基础分钟", "修理工时"),
    "nest_repair_bonus_cap": ("float", "修理加速加成封顶", "修理加速封顶"),
    "nest_repair_durability_threshold": ("int", "低于该耐久才允许修理", "修理耐久线"),
    "nest_shop_price_diamonds": ("int", "巢具商城单件价格（晶钻）", "巢具售价"),
    "claim_grace_minutes": ("int", "破壳后领取保护期（分钟）", "领取保护期"),
    "starter_fragments": ("int", "新号初始蛋壳碎片", "初始碎片"),
    "starter_eggs": ("int", "新号初始蛋数", "初始蛋数"),
    "slot_unlock_gifts": ("json", "开槽礼（蛋种 + 晶钻）", "开槽礼"),
    "nest_cycle_days": ("int", "暖巢循环天数", "暖巢循环"),
    "nest_milestone_days": ("int", "暖巢累计天数里程碑", "暖巢里程碑"),
    "nest_daily_bell": ("int", "暖巢每日额外灵犀铃", "暖巢日铃"),
    "nest_cycle_rewards": ("json", "暖巢循环每日奖励", "暖巢日奖励"),
    "nest_starter_rewards": ("json", "暖巢首日礼", "暖巢首日礼"),
    "nest_milestone_rewards": ("json", "暖巢里程碑奖励", "暖巢里程碑礼"),
    # ---- 第三批：灵宠成长 / 星级 / 天赋成色 / 评分 ----
    "quality_coeff": ("json", "品质对天赋槽值的倍率", "品质天赋系数"),
    "quality_base_coeff": ("json", "品质对基础四维的系数", "品质四维系数"),
    "quality_star_cap": ("json", "每品质的星级/槽位上限", "星级上限"),
    "star_coeff": ("json", "每星对天赋槽值的倍率（1–5 星）", "星级系数"),
    "mutation_coeff": ("float", "异色变异个体总倍率", "变异倍率"),
    "pet_level_max": ("int", "灵宠等级上限", "等级上限"),
    "pet_level_exp_table": ("json", "逐级升级经验（Lv.1→2 起）", "升级经验表"),
    "star_soul_cost": ("json", "升星消耗同品质星魂（按当前星级）", "升星星魂"),
    "talent_grade_bands": ("json", "天赋成色五档槽值区间", "成色区间"),
    "talent_open_grade_weights": ("json", "新开槽成色概率（%）", "成色概率"),
    "talent_grade_value_coeff": ("json", "成色对槽值的倍率", "成色倍率"),
    "talent_grade_tier_spread": ("float", "成色档内浮动幅度", "档内浮动"),
    "score_weights": ("json", "灵宠评分八项权重", "评分权重"),
    "stat_caps": ("json", "评分四维归一化上限", "四维上限"),
    "score_grade_thresholds": ("json", "评分档位门槛 S/A/B/C", "评分门槛"),
    "quality_component": ("json", "品质评分分量", "品质分量"),
    # ---- 第四批：灵犀 / 亲密度 / 默契 / 喂养 ----
    "affinity_max": ("int", "觅宠境亲密度上限", "亲密度上限"),
    "spirit_max": ("int", "灵犀上限（满即解锁小传）", "灵犀上限"),
    "spirit_bell_gain": ("int", "灵犀铃单次加灵犀", "灵犀铃加成"),
    "spirit_tier_caps": ("json", "灵犀四档上限（初契/相契/深契/通灵）", "灵犀档位"),
    "spirit_tier_mult": ("json", "灵犀四档对基础四维的倍率", "灵犀倍率"),
    "spirit_tier_contribution": ("json", "灵犀四档给静心 P 的贡献", "灵犀贡献"),
    "rapport_max": ("int", "默契上限", "默契上限"),
    "rapport_gain_bonus": ("int", "高默契额外亲密加成", "默契加成"),
    "rapport_bond_pct": ("float", "每点默契结缘礼加成比例", "默契结缘礼"),
    "bond_bonus_max": ("float", "默契结缘礼加成封顶", "结缘礼封顶"),
    "feed_items": ("json", "12 件套喂养道具（亲密区间/售价）", "喂养道具"),
    "feed_universal": ("json", "灵犀铃（通用喂养）亲密区间", "灵犀铃"),
    "bond_item_prices": ("json", "两种结缘信物售价", "信物售价"),
    # ---- 第五批：本命 12 生肖 ----
    "fate_values": ("json", "本命 12 生肖 × 7 级效果值", "本命数值"),
    "fate_talent_requirements": ("json", "本命结算要求的上阵天赋", "本命前置"),
    "fate_tier_starts": ("json", "本命五档起算只数（同品质上阵）", "本命门槛"),
    "fate_quality_bonus": ("json", "品质对触发档位的补差（银/金）", "本命品质补差"),
    # ---- 第五批补充：觅宠境规则 / 灵印倍率 ----
    "meet_grove_limit": ("int", "觅宠境同时保留的待领灵宠上限", "灵谷上限"),
    "meet_grove_hours": ("int", "破壳后到强制离谷的小时数", "离谷时限"),
    "meet_lost_weight": ("int", "满时后走失权重（与死亡权重合计 100）", "走失权重"),
    "meet_death_weight": ("int", "满时后死亡权重（与走失权重合计 100）", "死亡权重"),
    "death_drop_chance": ("float", "离谷死亡掉灵犀铃的概率", "死亡掉铃概率"),
    "death_drop_quantity": ("int", "离谷死亡掉灵犀铃个数", "死亡掉铃数"),
    "lost_feed_drop_quantity": ("int", "走失遗落喂养道具个数", "走失掉粮数"),
    "insignia_coeff": ("float", "灵印与灵宠匹配时的天赋值倍率", "灵印倍率"),
    # ---- 第六批：时享卡 / 灵露 / 蛋壳调露 / 宝匣点数 ----
    "time_card_seconds_per_card": ("int", "一张时享卡折算的电脑时长（秒）", "每张秒数"),
    "time_card_max_cards": ("int", "时享卡夹上限（张）", "卡夹上限"),
    "time_card_pool_max": ("int", "时享进度池上限（秒）", "进度池上限"),
    "time_card_online_rate": ("float", "电脑在线时的累计倍率", "在线倍率"),
    "time_card_offline_rate": ("float", "离线时的累计倍率", "离线倍率"),
    "time_card_rate_divisor": ("float", "时享增长值换算除数", "增长除数"),
    "time_card_stale_reserve_seconds": ("int", "预留超时自动退回（秒）", "预留超时"),
    "time_card_online_max_gap_seconds": ("int", "心跳空档超过该秒数按离线算", "心跳空档"),
    "time_card_wd_sessions": ("int", "平时每日最多使用次数", "平时次数"),
    "time_card_wd_per_session": ("int", "平时单次最多使用张数", "平时单次"),
    "time_card_wd_cards": ("int", "平时每日最多使用张数", "平时全天"),
    "time_card_rest_sessions": ("int", "休息日每日最多使用次数", "休息日次数"),
    "time_card_rest_per_session": ("int", "休息日单次最多使用张数", "休息日单次"),
    "time_card_rest_cards": ("int", "休息日每日最多使用张数", "休息日全天"),
    "mist_seconds_per_unit": ("int", "1 滴灵露给静心加多少秒", "每滴秒数"),
    "mist_max_units": ("int", "静心最多同时叠几滴灵露", "滴数上限"),
    "mist_craft_shell_cost": ("int", "调 1 滴灵露消耗蛋壳碎片", "调和蛋壳"),
    "mist_craft_liquid_cost": ("int", "调 1 滴灵露消耗蛋液", "调和蛋液"),
    "mist_craft_daily_limit": ("int", "蛋壳调露每日次数上限", "调和日限"),
    "mist_craft_min_room_level": ("int", "蛋壳调露开放的房间等级", "调和房级"),
    "mist_craft_min_pod_tier": ("int", "蛋壳调露要求的最低仓体档", "调和仓档"),
    "chest_points_per_question_english": ("float", "英语每道题给宝匣点数", "英语给点"),
    "chest_points_per_question_guoxue": ("float", "国学每道题给宝匣点数", "国学给点"),
    "chest_points_per_volume_cihai": ("float", "辞海每卷给宝匣点数", "辞海给点"),
    "chest_points_per_chest": ("int", "多少宝匣点数换 1 箱", "一箱点数"),
    "mutation_base_chance": ("dict", "收蛋变异基础概率（普通/银纹/金纹）", "变异基础"),
    "mutation_care_pp": ("float", "每次成功照料给的变异百分点", "照料增量"),
}

EGG_KEYS = ("normal", "silver", "gold")
EGG_FIELDS = ("minutes", "shards", "tier_required", "extra_beans",
              "diamond_chance", "return_egg_chance", "exp")
NEST_FIXTURE_KEYS = ("lifesource", "eggdraw", "cleansand", "bell")
REWARD_FIELDS = ("fragments", "egg_liquid", "mist", "bells")
STAR_KEYS = ("1", "2", "3", "4", "5")
GRADE_KEYS = ("1", "2", "3", "4", "5")
SCORE_WEIGHT_KEYS = ("quality", "star", "level", "stats",
                     "talents", "fate", "mutation", "bond")
STAT_CAP_KEYS = ("care", "hatch", "repair", "endurance")
SPIRIT_TIER_COUNT = 4
BOND_ITEM_KEYS = ("觅宠结缘信物", "觅宠灵契书")

# (最小值, 最大值)，None 表示不设界
_LIMITS = {
    "room_max_level": (1, 1000),
    "upgrade_cost_multiplier": (0.0, 20.0),
    "hatch_speed_cap": (0.0, 1000.0),
    "gold_egg_min_room_level": (1, 1000),
    "care_time_bonus_cap": (0.0, 10.0),
    "care_event_chance": (0.0, 1.0),
    "care_event_timeout_minutes": (1, 1440),
    "care_event_cooldown_ratio": (0.0, 1.0),
    "care_event_abandon_gap_minutes": (0, 1440),
    "care_kit_grant": (0, 99),
    "nest_base_durability": (1, 100000),
    "nest_fixture_repair_limit": (0, 99),
    "nest_repair_items_per_repair": (0, 99),
    "nest_repair_bonus_cap": (0.0, 1.0),
    "nest_repair_durability_threshold": (0, 100000),
    "nest_shop_price_diamonds": (0, 9999),
    "claim_grace_minutes": (0, 1440),
    "starter_fragments": (0, 100000),
    "starter_eggs": (0, 99),
    "nest_cycle_days": (1, 60),
    "nest_milestone_days": (1, 365),
    "nest_daily_bell": (0, 99),
    "mutation_coeff": (0.5, 5.0),
    "talent_grade_tier_spread": (0.0, 0.5),
    "pet_level_max": (1, 99),
    "affinity_max": (10, 1000),
    "spirit_max": (10, 1000),
    "spirit_bell_gain": (1, 100),
    "rapport_max": (1, 20),
    "rapport_gain_bonus": (0, 10),
    "rapport_bond_pct": (0.0, 50.0),
    "bond_bonus_max": (0.0, 100.0),
    "meet_grove_limit": (1, 200),
    "meet_grove_hours": (1, 720),
    "meet_lost_weight": (0, 100),
    "meet_death_weight": (0, 100),
    "death_drop_chance": (0.0, 1.0),
    "death_drop_quantity": (0, 99),
    "lost_feed_drop_quantity": (0, 99),
    "insignia_coeff": (1.0, 5.0),
    "time_card_seconds_per_card": (60, 86400),
    "time_card_max_cards": (1, 30),
    "time_card_pool_max": (60, 999999),
    "time_card_online_rate": (0.0, 10.0),
    "time_card_offline_rate": (0.0, 10.0),
    "time_card_rate_divisor": (1.0, 100000.0),
    "time_card_stale_reserve_seconds": (30, 86400),
    "time_card_online_max_gap_seconds": (30, 86400),
    "time_card_wd_sessions": (0, 20),
    "time_card_wd_per_session": (0, 20),
    "time_card_wd_cards": (0, 99),
    "time_card_rest_sessions": (0, 20),
    "time_card_rest_per_session": (0, 20),
    "time_card_rest_cards": (0, 99),
    "mist_seconds_per_unit": (60, 86400),
    "mist_max_units": (1, 99),
    "mist_craft_shell_cost": (0, 9999),
    "mist_craft_liquid_cost": (0, 9999),
    "mist_craft_daily_limit": (0, 99),
    "mist_craft_min_room_level": (1, 1000),
    "mist_craft_min_pod_tier": (1, 3),
    "chest_points_per_question_english": (0.0, 100.0),
    "chest_points_per_question_guoxue": (0.0, 100.0),
    "chest_points_per_volume_cihai": (0.0, 1000.0),
    "chest_points_per_chest": (1, 100000),
    "mutation_care_pp": (0.0, 1.0),
}

_cache: Dict[Any, Dict[str, Any]] = {}


def _clamp(value, low, high):
    return max(low, min(high, value))


def _as_int(value) -> Optional[int]:
    # 允许 "2"、"2.0"、"2.0000001" 这类写法：后台面板/JSON 常把整数写成浮点，
    # 严格 int(str()) 会把整组配置误判为非法而静默退回代码默认值。
    try:
        num = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return int(round(num))


def _as_float(value) -> Optional[float]:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _as_json(value):
    if isinstance(value, (list, dict)):
        return value
    if value is None:
        return None
    try:
        return json.loads(str(value))
    except (TypeError, ValueError):
        return None


class _MissingValue(object):
    """桌面端模块缺失时的占位值：任何取值都不炸，算出来是空/0。

    手机端只带了孵化室与宝匣需要的模块，暖巢服务、评分模块、时享卡、
    灵雾合成这些桌面独有模块在 APK 里不存在；以前 ``import pet_nest_service``
    直接抛 ModuleNotFoundError，被上层 try/except 吞掉后剩下的几批配置全都不贴，
    手机上就会用代码默认值跑，和桌面口径对不上。这里给它一个哑值顶上去。
    """

    def __int__(self):
        return 0

    def __float__(self):
        return 0.0

    def __index__(self):
        return 0

    def __iter__(self):
        return iter(())

    def __getitem__(self, key):
        return self

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return self

    def __call__(self, *args, **kwargs):
        return self

    @staticmethod
    def clear(*args, **kwargs):
        return None

    @staticmethod
    def update(*args, **kwargs):
        return None

    @staticmethod
    def items():
        return ()

    @staticmethod
    def keys():
        return ()

    @staticmethod
    def values():
        return ()

    def get(self, *args, **kwargs):
        return self


class _MissingModule(object):
    """缺失模块的替身：读属性给占位值，写属性正常记下（不报错）。"""

    def __init__(self, name=""):
        object.__setattr__(self, "_name", name)

    def __getattr__(self, item):
        if item.startswith("__"):
            raise AttributeError(item)
        return _MissingValue()

    def __setattr__(self, key, value):
        object.__setattr__(self, key, value)


def _optional(name: str):
    """取模块；手机端没这个模块时返回占位模块，不让整批配置贴回中断。"""
    import importlib

    if name.startswith("."):
        try:
            return importlib.import_module(name, __package__)
        except Exception:
            return _MissingModule(name)
    try:
        return importlib.import_module(name)
    except Exception:
        try:
            return importlib.import_module("." + name, __package__)
        except Exception:
            return _MissingModule(name)


def _fetch_cloud() -> Dict[str, Any]:
    """本地库还没有配置表（例如刚上线、还没拉过云端）时，直接问云端。"""
    raw: Dict[str, Any] = {}
    eggs: Dict[str, Dict[str, Any]] = {}
    try:
        import pet_config_cloud

        client = pet_config_cloud.get_client()
        if client is None:
            return {"kv": raw, "eggs": eggs}
        for row in client.fetch_all(
                "SELECT config_key, config_value FROM pet_game_config"
                " WHERE group_name = ?", [CONFIG_GROUP]) or []:
            key = row.get("config_key")
            if key:
                raw[str(key)] = row.get("config_value")
        for row in client.fetch_all("SELECT * FROM pet_egg_type_config") or []:
            key = str(row.get("egg_key"))
            if key in EGG_KEYS:
                eggs[key] = dict(row)
    except Exception:
        pass
    return {"kv": raw, "eggs": eggs}


def _fetch(db) -> Dict[str, Any]:
    """一次把两张表读回来；任何异常都当“没有配置”。

    本地为空/无表时回退云端一次（60 秒缓存挡住频率），保证后台改完能被玩家端看到。
    """
    raw: Dict[str, Any] = {}
    eggs: Dict[str, Dict[str, Any]] = {}
    try:
        rows = db.execute_query(
            "SELECT config_key, config_value FROM pet_game_config WHERE group_name = ?",
            (CONFIG_GROUP,)) or []
        for row in rows:
            try:
                raw[row["config_key"]] = row["config_value"]
            except (TypeError, KeyError, IndexError):
                continue
    except Exception:
        pass
    try:
        rows = db.execute_query(
            "SELECT * FROM pet_egg_type_config") or []
        for row in rows:
            try:
                key = str(row["egg_key"])
                if key in EGG_KEYS:
                    eggs[key] = dict(row)
            except (TypeError, KeyError, IndexError):
                continue
    except Exception:
        pass
    if not raw and not eggs:
        cloud = _fetch_cloud()
        raw.update(cloud.get("kv") or {})
        eggs.update(cloud.get("eggs") or {})
    return {"kv": raw, "eggs": eggs}


def _pair(value, low, high, cast=float, order=True):
    """把 [a, b] 清洗成区间；order=True 时保证 a<=b。"""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    try:
        first = cast(value[0])
        second = cast(value[1])
    except (TypeError, ValueError):
        return None
    first = _clamp(first, low, high)
    second = _clamp(second, low, high)
    if order:
        return (min(first, second), max(first, second))
    return (first, second)


def _clean_rewards(payload) -> Optional[Dict[str, int]]:
    """暖巢奖励 {碎片/蛋液/灵露/铃} 四个非负整数。"""
    if not isinstance(payload, dict):
        return None
    out = {}
    for field in REWARD_FIELDS:
        value = _as_int(payload.get(field))
        if value is None:
            out[field] = 0
        else:
            out[field] = _clamp(value, 0, 99999)
    return out


def _clean_bands(payload, value_bounds) -> Optional[List[tuple]]:
    """``[[低等级, 高等级, 值1, 值2, ...], ...]`` 形式的等级分段表。

    ``value_bounds`` 与第 3 列起的每一列一一对应，给 (下限, 上限)。
    """
    if not isinstance(payload, list) or not payload:
        return None
    rows = []
    for item in payload:
        if not isinstance(item, (list, tuple)) or len(item) != 2 + len(value_bounds):
            continue
        low = _as_int(item[0])
        high = _as_int(item[1])
        if low is None or high is None:
            continue
        row = [_clamp(low, 0, 1000), _clamp(high, 0, 1000)]
        if row[0] > row[1]:
            row[0], row[1] = row[1], row[0]
        bad = False
        for offset, (low_bound, high_bound) in enumerate(value_bounds):
            value = _as_float(item[2 + offset])
            if value is None:
                bad = True
                break
            value = round(_clamp(value, low_bound, high_bound), 4)
            # 整数值回成 int，避免后台/界面显示 12.0 小时的浮点噪声
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            row.append(value)
        if bad:
            continue
        rows.append(tuple(row))
    rows.sort(key=lambda r: (r[0], r[1]))
    return rows or None


def _validate(kv: Dict[str, Any]) -> Dict[str, Any]:
    """把原始字符串校验成可直接用的值；非法项不放进来。"""
    out: Dict[str, Any] = {}

    def take_num(key, caster):
        if key not in kv:
            return
        val = caster(kv.get(key))
        if val is None:
            return
        low, high = _LIMITS.get(key, (None, None))
        if low is not None:
            val = _clamp(val, low, high)
        out[key] = val

    for key, (vtype, _, _) in KV_META.items():
        if vtype == "int":
            take_num(key, _as_int)
        elif vtype == "float":
            take_num(key, _as_float)

    anchors = _as_json(kv.get("room_anchors"))
    if isinstance(anchors, list) and anchors:
        cleaned = []
        for item in anchors:
            if not isinstance(item, dict):
                continue
            level = _as_int(item.get("level"))
            speed = _as_float(item.get("speed"))
            shards = _as_float(item.get("shards"))
            unlocked = _as_int(item.get("unlocked"))
            if level is None or speed is None or shards is None:
                continue
            cleaned.append(dict(
                level=_clamp(level, 1, 1000),
                unlocked=_clamp(unlocked if unlocked is not None else 1, 1, 9),
                speed=round(_clamp(speed, 0.0, 1000.0), 2),
                shards=round(_clamp(shards, 0.0, 9999.0), 2),
                skin=str(item.get("skin") or "初始温室"),
            ))
        cleaned.sort(key=lambda row: row["level"])
        if cleaned and cleaned[0]["level"] != 1:
            cleaned.insert(0, dict(level=1, unlocked=1, speed=0.0,
                                   shards=0.0, skin="初始温室"))
        if cleaned:
            out["room_anchors"] = cleaned

    bases = _as_json(kv.get("room_cost_bases"))
    if isinstance(bases, dict):
        got = {}
        for key in ("lt10", "lt30", "lt50", "ge50"):
            val = _as_int(bases.get(key))
            if val is not None:
                got[key] = _clamp(val, 0, 100000)
        if len(got) == 4:
            out["room_cost_bases"] = got

    pods = _as_json(kv.get("pod_tiers"))
    if isinstance(pods, dict):
        got_pods = {}
        for tier_key, pod in pods.items():
            tier = _as_int(tier_key)
            if tier is None or tier not in (1, 2, 3) or not isinstance(pod, dict):
                continue
            speed = _as_float(pod.get("speed"))
            cost = _as_int(pod.get("upgrade_cost"))
            queue = _as_int(pod.get("queue"))
            accepts = pod.get("accepts")
            bonus = pod.get("shard_bonus")
            entry = {}
            if speed is not None:
                entry["speed"] = round(_clamp(speed, 0.0, 1000.0), 2)
            if cost is not None:
                entry["upgrade_cost"] = _clamp(cost, 0, 1000000)
            if queue is not None:
                entry["queue"] = _clamp(queue, 0, 50)
            if isinstance(accepts, list):
                entry["accepts"] = [str(k) for k in accepts if str(k) in EGG_KEYS]
            if isinstance(bonus, dict):
                entry["shard_bonus"] = {
                    str(k): round(_clamp(_as_float(v) or 0.0, 0.0, 9999.0), 2)
                    for k, v in bonus.items() if str(k) in EGG_KEYS
                }
            if entry:
                got_pods[tier] = entry
        if got_pods:
            out["pod_tiers"] = got_pods

    ratio = _as_json(kv.get("care_time_ratio"))
    if isinstance(ratio, list) and len(ratio) == 2:
        low = _as_float(ratio[0])
        high = _as_float(ratio[1])
        if low is not None and high is not None:
            low, high = _clamp(low, 0.0, 1.0), _clamp(high, 0.0, 1.0)
            out["care_time_ratio"] = (min(low, high), max(low, high))

    # ---------------- 第二批：蛋巢 / 收蛋 / 暖巢 ----------------
    spoil = _as_json(kv.get("spoil_days"))
    if isinstance(spoil, dict):
        got = {}
        for key in EGG_KEYS:
            value = _as_int(spoil.get(key))
            if value is not None:
                got[key] = _clamp(value, 1, 3650)
        if got:
            out["spoil_days"] = got

    for key in ("corrupt_ratio", "egg_break_fragment_ratio"):
        pair = _pair(_as_json(kv.get(key)), 0.0, 1.0)
        if pair:
            out[key] = pair

    liquid = _as_json(kv.get("egg_break_liquid_ranges"))
    if isinstance(liquid, dict):
        got = {}
        for key in EGG_KEYS:
            pair = _pair(liquid.get(key), 0, 999, cast=int)
            if pair:
                got[key] = pair
        if got:
            out["egg_break_liquid_ranges"] = got

    wear = _as_json(kv.get("nest_wear_ranges"))
    if isinstance(wear, dict):
        got = {}
        for key in EGG_KEYS:
            pair = _pair(wear.get(key), 0, 100000, cast=int)
            if pair and pair[1] >= 1:
                got[key] = pair
        if got:
            out["nest_wear_ranges"] = got

    repair_minutes = _as_json(kv.get("nest_repair_base_minutes"))
    if isinstance(repair_minutes, dict):
        got = {}
        for key in NEST_FIXTURE_KEYS:
            value = _as_int(repair_minutes.get(key))
            if value is not None:
                got[key] = _clamp(value, 0, 100000)
        if got:
            out["nest_repair_base_minutes"] = got

    refine = _pair(_as_json(kv.get("nest_refine_shard_range")), 0, 9999, cast=int)
    if refine:
        out["nest_refine_shard_range"] = refine

    care_cap = _as_json(kv.get("care_base_cap"))
    if isinstance(care_cap, dict):
        got = {}
        for quality, value in care_cap.items():
            if quality not in EGG_KEYS:
                continue
            num = _clamp(_as_int(value), 0, 99)
            if num is not None:
                got[quality] = num
        if got:
            out["care_base_cap"] = got

    nest_bands = _clean_bands(
        _as_json(kv.get("egg_nest_bands")),
        [(0.0, 720.0), (0.0, 100.0), (0.0, 1.0), (0.0, 1.0)])
    if nest_bands:
        out["egg_nest_bands"] = nest_bands

    gifts = _as_json(kv.get("slot_unlock_gifts"))
    if isinstance(gifts, dict):
        got = {}
        for slot_key, plan in gifts.items():
            slot = _as_int(slot_key)
            if slot is None or slot not in (2, 3) or not isinstance(plan, dict):
                continue
            egg_key = str(plan.get("egg_key") or "")
            diamonds = _as_int(plan.get("diamonds"))
            entry = {}
            if egg_key in EGG_KEYS:
                entry["egg_key"] = egg_key
            if diamonds is not None:
                entry["diamonds"] = _clamp(diamonds, 0, 999)
            if entry:
                got[slot] = entry
        if got:
            out["slot_unlock_gifts"] = got

    cycle = _as_json(kv.get("nest_cycle_rewards"))
    if isinstance(cycle, dict):
        got = {}
        for day_key, payload in cycle.items():
            day = _as_int(day_key)
            if day is None or not (1 <= day <= 60):
                continue
            cleaned = _clean_rewards(payload)
            if cleaned is not None:
                got[day] = cleaned
        if got:
            out["nest_cycle_rewards"] = got

    for key in ("nest_starter_rewards", "nest_milestone_rewards"):
        cleaned = _clean_rewards(_as_json(kv.get(key)))
        if cleaned is not None:
            out[key] = cleaned

    # ---------------- 第三批：灵宠成长 / 星级 / 成色 / 评分 ----------------
    for key, low, high in (("quality_coeff", 0.1, 5.0),
                           ("quality_base_coeff", 0.1, 5.0),
                           ("quality_component", 0.0, 1.0)):
        packed = _as_json(kv.get(key))
        if isinstance(packed, dict):
            got_quality = {}
            for quality, value in packed.items():
                if str(quality) not in EGG_KEYS:
                    continue
                num = _as_float(value)
                if num is not None:
                    got_quality[str(quality)] = round(_clamp(num, low, high), 4)
            if got_quality:
                out[key] = got_quality

    star_caps = _as_json(kv.get("quality_star_cap"))
    if isinstance(star_caps, dict):
        got_caps = {}
        for quality, value in star_caps.items():
            if str(quality) not in EGG_KEYS:
                continue
            num = _as_int(value)
            if num is not None:
                got_caps[str(quality)] = _clamp(num, 1, len(STAR_KEYS))
        if got_caps:
            out["quality_star_cap"] = got_caps

    star_coeff = _as_json(kv.get("star_coeff"))
    if isinstance(star_coeff, dict):
        got_star = {}
        for star_key, value in star_coeff.items():
            if str(star_key) not in STAR_KEYS:
                continue
            num = _as_float(value)
            if num is not None:
                got_star[str(star_key)] = round(_clamp(num, 0.1, 5.0), 4)
        if got_star:
            out["star_coeff"] = got_star

    soul = _as_json(kv.get("star_soul_cost"))
    if isinstance(soul, dict):
        got_soul = {}
        for star_key, value in soul.items():
            if str(star_key) not in ("1", "2", "3", "4"):
                continue
            num = _as_int(value)
            if num is not None:
                got_soul[str(star_key)] = _clamp(num, 0, 99)
        if got_soul:
            out["star_soul_cost"] = got_soul

    exp_table = _as_json(kv.get("pet_level_exp_table"))
    if isinstance(exp_table, list):
        got_exp = []
        for value in exp_table:
            num = _as_int(value)
            if num is None or num < 1:
                got_exp = []
                break
            got_exp.append(_clamp(num, 1, 1000000))
        if got_exp and len(got_exp) <= 98:
            out["pet_level_exp_table"] = got_exp

    bands = _as_json(kv.get("talent_grade_bands"))
    if isinstance(bands, list):
        got_bands = []
        for row in bands:
            if not isinstance(row, (list, tuple)) or len(row) != 2:
                got_bands = []
                break
            low = _as_int(row[0])
            high = _as_int(row[1])
            if low is None or high is None:
                got_bands = []
                break
            low, high = _clamp(low, 1, 1000), _clamp(high, 1, 1000)
            if low > high:
                low, high = high, low
            got_bands.append([low, high])
        if len(got_bands) == len(GRADE_KEYS):
            got_bands.sort(key=lambda item: item[0])
            ok = True
            for prev, cur in zip(got_bands, got_bands[1:]):
                if cur[0] <= prev[1]:
                    ok = False
                    break
            if ok:
                out["talent_grade_bands"] = got_bands

    for key, high in (("talent_open_grade_weights", 100.0),
                      ("talent_grade_value_coeff", 10.0)):
        packed = _as_json(kv.get(key))
        if isinstance(packed, dict):
            got_grade = {}
            for grade_key, value in packed.items():
                if str(grade_key) not in GRADE_KEYS:
                    continue
                num = _as_float(value)
                if num is not None:
                    got_grade[str(grade_key)] = round(_clamp(num, 0.0, high), 4)
            if len(got_grade) == len(GRADE_KEYS):
                if key == "talent_open_grade_weights" and \
                        sum(got_grade.values()) <= 0:
                    continue
                out[key] = got_grade

    weights = _as_json(kv.get("score_weights"))
    if isinstance(weights, dict):
        got_weights = {}
        for name, value in weights.items():
            if str(name) not in SCORE_WEIGHT_KEYS:
                continue
            num = _as_float(value)
            if num is not None:
                got_weights[str(name)] = round(_clamp(num, 0.0, 10.0), 4)
        if len(got_weights) == len(SCORE_WEIGHT_KEYS) and \
                0.9 <= sum(got_weights.values()) <= 1.1:
            out["score_weights"] = got_weights

    caps = _as_json(kv.get("stat_caps"))
    if isinstance(caps, dict):
        got_caps2 = {}
        for name, value in caps.items():
            if str(name) not in STAT_CAP_KEYS:
                continue
            num = _as_float(value)
            if num is not None:
                got_caps2[str(name)] = round(_clamp(num, 0.0, 100000.0), 4)
        if len(got_caps2) == len(STAT_CAP_KEYS):
            out["stat_caps"] = got_caps2

    thresholds = _as_json(kv.get("score_grade_thresholds"))
    if isinstance(thresholds, list) and len(thresholds) == 4:
        got_th = []
        for value in thresholds:
            num = _as_float(value)
            if num is None:
                got_th = []
                break
            got_th.append(round(_clamp(num, 0.0, 1000.0), 2))
        if got_th and all(a > b for a, b in zip(got_th, got_th[1:])):
            out["score_grade_thresholds"] = got_th

    # ---------------- 第四批：灵犀 / 亲密度 / 默契 / 喂养 ----------------
    from . import pet_rules as _rules

    tier_caps = _as_json(kv.get("spirit_tier_caps"))
    if isinstance(tier_caps, list) and len(tier_caps) == SPIRIT_TIER_COUNT:
        caps = []
        for value in tier_caps:
            num = _as_int(value)
            if num is None:
                caps = []
                break
            caps.append(_clamp(num, 1, 9999))
        cap_max = int(out.get("spirit_max") or _rules.SPIRIT_MAX)
        if caps and all(a < b for a, b in zip(caps, caps[1:])) \
                and caps[-1] <= cap_max:
            # 最后一档必须顶到灵犀上限，否则上限后的值会落到档外。
            caps[-1] = cap_max
            out["spirit_tier_caps"] = caps

    for key, high in (("spirit_tier_mult", 5.0),
                      ("spirit_tier_contribution", 1.0)):
        packed = _as_json(kv.get(key))
        if isinstance(packed, list) and len(packed) == SPIRIT_TIER_COUNT:
            got_tier = []
            for value in packed:
                num = _as_float(value)
                if num is None:
                    got_tier = []
                    break
                got_tier.append(round(_clamp(num, 0.0, high), 4))
            if got_tier and all(a <= b for a, b in
                                zip(got_tier, got_tier[1:])):
                if key == "spirit_tier_mult" and got_tier[0] < 1.0:
                    continue
                out[key] = got_tier

    from . import pet_feeding as _feed

    feeds = _as_json(kv.get("feed_items"))
    if isinstance(feeds, dict):
        got_feeds = {}
        for name, row in feeds.items():
            if str(name) not in _feed.FEED_ITEM_NAMES:
                continue
            if not isinstance(row, dict):
                continue
            low = _as_int(row.get("gain_low"))
            high_ = _as_int(row.get("gain_high"))
            price = _as_int(row.get("price"))
            if low is None or high_ is None or price is None:
                continue
            low, high_ = _clamp(low, 1, 9999), _clamp(high_, 1, 9999)
            got_feeds[str(name)] = dict(
                gain_low=min(low, high_), gain_high=max(low, high_),
                price=_clamp(price, 0, 99999))
        if got_feeds:
            out["feed_items"] = got_feeds

    universal = _as_json(kv.get("feed_universal"))
    if isinstance(universal, dict):
        low = _as_int(universal.get("gain_low"))
        high_ = _as_int(universal.get("gain_high"))
        if low is not None and high_ is not None:
            low, high_ = _clamp(low, 1, 9999), _clamp(high_, 1, 9999)
            out["feed_universal"] = dict(
                gain_low=min(low, high_), gain_high=max(low, high_))

    prices = _as_json(kv.get("bond_item_prices"))
    if isinstance(prices, dict):
        got_prices = {}
        for name, value in prices.items():
            if str(name) not in BOND_ITEM_KEYS:
                continue
            num = _as_int(value)
            if num is not None:
                got_prices[str(name)] = _clamp(num, 0, 99999)
        if len(got_prices) == len(BOND_ITEM_KEYS):
            out["bond_item_prices"] = got_prices

    # ---- 第五批：本命 12 生肖 × 7 级 ----
    fate = _as_json(kv.get("fate_values"))
    if isinstance(fate, dict):
        got_fate = {}
        for zodiac in range(1, 13):
            row = fate.get(str(zodiac), fate.get(zodiac))
            if not isinstance(row, (list, tuple)) or \
                    len(row) != _rules.FATE_LEVEL_COUNT:
                got_fate = {}
                break
            kind = _rules.FATE_VALUE_KINDS.get(zodiac, "int")
            low, high = _rules.FATE_VALUE_LIMITS.get(zodiac, (0, 999))
            values = []
            for value in row:
                if kind == "int":
                    num = _as_int(value)
                    if num is None:
                        values = []
                        break
                    values.append(int(_clamp(num, int(low), int(high))))
                else:
                    num = _as_float(value)
                    if num is None:
                        values = []
                        break
                    values.append(round(_clamp(num, float(low), float(high)), 4))
            if len(values) != _rules.FATE_LEVEL_COUNT:
                got_fate = {}
                break
            pairs = list(zip(values, values[1:]))
            ok = (all(a >= b for a, b in pairs) if kind == "pct_down"
                  else all(a <= b for a, b in pairs))
            if not ok:
                # 升级不能变差：单调性不满足就整表退回代码默认。
                got_fate = {}
                break
            got_fate[str(zodiac)] = values
        if got_fate:
            out["fate_values"] = got_fate

    gates = _as_json(kv.get("fate_talent_requirements"))
    if isinstance(gates, dict):
        talent_keys = set(_rules.TALENT_KEYS)
        got_gates = {}
        for zodiac in range(1, 13):
            raw = gates.get(str(zodiac), gates.get(zodiac, ""))
            key = str(raw or "").strip()
            if key and key not in talent_keys:
                got_gates = {}
                break
            got_gates[str(zodiac)] = key
        if got_gates:
            out["fate_talent_requirements"] = got_gates

    starts = _as_json(kv.get("fate_tier_starts"))
    if isinstance(starts, (list, tuple)) and len(starts) == 5:
        got_starts = []
        for value in starts:
            num = _as_int(value)
            if num is None:
                got_starts = []
                break
            got_starts.append(int(_clamp(num, 1, 99)))
        if got_starts and all(a < b for a, b in
                              zip(got_starts, got_starts[1:])):
            out["fate_tier_starts"] = got_starts

    bonus = _as_json(kv.get("fate_quality_bonus"))
    if isinstance(bonus, dict):
        got_bonus = {}
        for key in EGG_KEYS:
            num = _as_int(bonus.get(key))
            if num is None:
                got_bonus = {}
                break
            got_bonus[key] = int(_clamp(num, 0, 6))
        if got_bonus and got_bonus["normal"] <= got_bonus["silver"] \
                <= got_bonus["gold"]:
            out["fate_quality_bonus"] = got_bonus

    # ---- 第五批补充：觅宠境权重必须成对（和恒为 100） ----
    lost = out.get("meet_lost_weight")
    death = out.get("meet_death_weight")
    if lost is not None or death is not None:
        from . import meet_grove_rules as _grove
        lw = int(lost) if lost is not None else int(_grove.LOST_WEIGHT)
        dw = int(death) if death is not None else int(_grove.DEATH_WEIGHT)
        if lw + dw != 100:
            # 单独改一个权重会把“累计风险 100%”算歪，两项一起退回代码默认。
            out.pop("meet_lost_weight", None)
            out.pop("meet_death_weight", None)

    # ---- 第七批：收蛋变异基础概率（三档齐全才生效） ----
    mut_base = _as_json(kv.get("mutation_base_chance"))
    if isinstance(mut_base, dict):
        got_base = {}
        for key in EGG_KEYS:
            num = _as_json(mut_base.get(key))
            try:
                value = float(num)
            except (TypeError, ValueError):
                got_base = {}
                break
            got_base[key] = round(_clamp(value, 0.0, 1.0), 4)
        if len(got_base) == len(EGG_KEYS):
            out["mutation_base_chance"] = got_base

    return out


def _validate_eggs(rows: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for key, row in (rows or {}).items():
        entry = {}
        minutes = _as_int(row.get("minutes"))
        if minutes is not None:
            entry["minutes"] = _clamp(minutes, 1, 43200)
        shards = _as_float(row.get("shards"))
        if shards is not None:
            entry["shards"] = round(_clamp(shards, 0.0, 99999.0), 1)
        tier = _as_int(row.get("tier_required"))
        if tier is not None:
            entry["tier_required"] = _clamp(tier, 1, 3)
        beans = _as_int(row.get("extra_beans"))
        if beans is not None:
            entry["extra_beans"] = _clamp(beans, 0, 9999)
        diamond = _as_float(row.get("diamond_chance"))
        if diamond is not None:
            entry["diamond_chance"] = round(_clamp(diamond, 0.0, 1.0), 4)
        ret = _as_float(row.get("return_egg_chance"))
        if ret is not None:
            entry["return_egg_chance"] = round(_clamp(ret, 0.0, 1.0), 4)
        exp = _as_int(row.get("exp"))
        if exp is not None:
            entry["exp"] = _clamp(exp, 0, 99999)
        name = row.get("name")
        if name:
            entry["name"] = str(name)[:20]
        if entry:
            out[key] = entry
    return out


def load(db, force: bool = False) -> Dict[str, Any]:
    """返回 {'kv': 校验后的键值, 'eggs': 校验后的蛋种}；永不抛异常。

    缓存挂在 db 实例自己身上（而不是按 ``id(db)`` 存模块字典里）：Python 会把
    回收后的对象 id 复用给新对象，按 id 缓存会让新连接读到上一个连接的旧配置，
    表现为「刚改的爆率/门槛要等 60 秒才生效」，自动化用例里则是同一条断言时好时坏。
    """
    if db is None:
        return {"kv": {}, "eggs": {}}
    now = time.monotonic()
    try:
        hit = getattr(db, "_pet_config_cache", None)
    except Exception:
        hit = None
    if hit is None:
        hit = _cache.get(id(db))
    if hit and not force and now - hit["at"] < CACHE_TTL_SECONDS:
        return hit["data"]
    raw = _fetch(db)
    data = {"kv": _validate(raw.get("kv") or {}),
            "eggs": _validate_eggs(raw.get("eggs") or {})}
    entry = {"at": now, "data": data}
    try:
        setattr(db, "_pet_config_cache", entry)
    except Exception:
        _cache[id(db)] = entry
    return data


def clear_cache(db=None):
    if db is None:
        _cache.clear()
    else:
        _cache.pop(id(db), None)
        try:
            setattr(db, "_pet_config_cache", None)
        except Exception:
            pass


def get_int(db, key: str, default: int) -> int:
    return int(load(db)["kv"].get(key, default))


def get_float(db, key: str, default: float) -> float:
    return float(load(db)["kv"].get(key, default))


def _patch_dependents(mapping: Dict[str, Dict[str, Any]]) -> None:
    """把新值同步给已经 ``from x import 常量`` 拷走引用的模块。

    ``incubation_room`` / ``pet_rules`` 这类模块在文件顶部按值导入了元组和整数，
    只改 ``incubation_service`` 的属性它们看不到，所以按模块名补一次 setattr。
    """
    import sys

    for module_name, attrs in mapping.items():
        module = sys.modules.get(module_name)
        if module is None:
            continue
        for name, value in attrs.items():
            try:
                setattr(module, name, value)
            except Exception:
                continue


def _build_snapshot() -> Dict[str, Any]:
    """按模块当前常量拼一份快照（只应由 default_snapshot 在“还没被贴过值”时调用一次）。"""
    from . import incubation_service as inc
    from . import meet_grove_rules as _grove
    from . import pet_feeding as _feed
    _craft = _optional('pet_mist_craft_service')
    from . import pet_mist_service as _mist
    nest = _optional('pet_nest_service')
    from . import pet_rules as _rules
    _score = _optional('pet_score')
    _tcard = _optional('pet_time_card_service')
    kv = {
        "room_max_level": inc.ROOM_MAX_LEVEL,
        "room_anchors": [
            dict(level=lv, unlocked=cfg["unlocked"],
                 speed=cfg["speed"], shards=cfg["shards"], skin=cfg["skin"])
            for lv, cfg in sorted(inc.ROOM_LEVEL_ANCHORS.items())
        ],
        "upgrade_cost_multiplier": inc.UPGRADE_COST_MULTIPLIER,
        "room_cost_bases": {"lt10": 28, "lt30": 28, "lt50": 29, "ge50": 40},
        "hatch_speed_cap": inc.HATCH_SPEED_CAP,
        "pod_tiers": {
            str(tier): dict(
                speed=pod["speed"],
                upgrade_cost=pod["upgrade_cost"],
                queue=inc.POD_QUEUE_CAPACITY.get(tier, 1),
                accepts=list(pod["accepts"]),
                shard_bonus=dict(pod.get("shard_bonus") or {}),
            )
            for tier, pod in sorted(inc.POD_TIERS.items())
        },
        "gold_egg_min_room_level": inc.GOLD_EGG_MIN_ROOM_LEVEL,
        "care_time_ratio": list(inc.CARE_TIME_RATIO),
        "care_time_bonus_cap": inc.CARE_TIME_BONUS_CAP,
        "care_event_chance": inc.CARE_EVENT_CHANCE,
        "care_event_timeout_minutes": inc.CARE_EVENT_TIMEOUT_MINUTES,
        "care_event_cooldown_ratio": inc.CARE_EVENT_COOLDOWN_RATIO,
        "care_event_abandon_gap_minutes": inc.CARE_EVENT_ABANDON_GAP_MINUTES,
        "care_kit_grant": inc.CARE_KIT_GRANT,
        # ---- 第二批 ----
        "spoil_days": dict(inc.SPOIL_DAYS),
        "corrupt_ratio": list(inc.CORRUPT_RATIO),
        "egg_break_fragment_ratio": list(inc.EGG_BREAK_FRAGMENT_RATIO),
        "egg_break_liquid_ranges": {
            key: list(value)
            for key, value in inc.EGG_BREAK_LIQUID_RANGES.items()},
        "care_base_cap": dict(_rules.CARE_BASE_CAP),
        "egg_nest_bands": [list(row) for row in inc.EGG_NEST_BANDS],
        "nest_base_durability": inc.NEST_BASE_DURABILITY,
        "nest_wear_ranges": {
            key: list(value) for key, value in inc.NEST_WEAR_RANGES.items()},
        "nest_fixture_repair_limit": inc.NEST_FIXTURE_REPAIR_LIMIT,
        "nest_refine_shard_range": list(inc.NEST_REFINE_SHARD_RANGE),
        "nest_repair_items_per_repair": inc.NEST_REPAIR_ITEMS_PER_REPAIR,
        "nest_repair_base_minutes": dict(inc.NEST_REPAIR_BASE_MINUTES),
        "nest_repair_bonus_cap": inc.NEST_REPAIR_BONUS_CAP,
        "nest_repair_durability_threshold":
            inc.NEST_REPAIR_DURABILITY_THRESHOLD,
        "nest_shop_price_diamonds": inc.NEST_SHOP_PRICE_DIAMONDS,
        "claim_grace_minutes": inc.INCUBATION_CLAIM_GRACE_MINUTES,
        "starter_fragments": inc.STARTER_FRAGMENTS,
        "starter_eggs": inc.STARTER_EGGS,
        "slot_unlock_gifts": {
            str(slot): dict(egg_key=plan.get("egg_key"),
                            diamonds=int(plan.get("diamonds") or 0))
            for slot, plan in inc.SLOT_UNLOCK_GIFTS.items()},
        "nest_cycle_days": nest.NEST_CYCLE_DAYS,
        "nest_milestone_days": nest.NEST_MILESTONE_DAYS,
        "nest_daily_bell": nest.NEST_DAILY_BELL,
        "nest_cycle_rewards": {
            str(day): dict(payload)
            for day, payload in nest.NEST_CYCLE_REWARDS.items()},
        "nest_starter_rewards": dict(nest.STARTER_REWARDS),
        "nest_milestone_rewards": dict(nest.MILESTONE_REWARDS),
        # ---- 第三批 ----
        "quality_coeff": dict(_rules.QUALITY_COEFF),
        "quality_base_coeff": dict(_rules.QUALITY_BASE_COEFF),
        "quality_star_cap": dict(_rules.QUALITY_STAR_CAP),
        "star_coeff": {str(int(star)): float(coeff)
                       for star, coeff in _rules.STAR_COEFF.items()},
        "mutation_coeff": float(_rules.MUTATION_COEFF),
        "pet_level_max": int(_rules.PET_LEVEL_MAX),
        "pet_level_exp_table": [int(value) for value in _rules.PET_LEVEL_EXP_TABLE],
        "star_soul_cost": {str(int(star)): int(cost)
                           for star, cost in _rules.STAR_SOUL_COST.items()},
        "talent_grade_bands": [list(row) for row in _rules.TALENT_GRADE_BANDS],
        "talent_open_grade_weights": {
            str(int(grade)): float(weight)
            for grade, weight in _rules.TALENT_OPEN_GRADE_WEIGHTS.items()},
        "talent_grade_value_coeff": {
            str(int(grade)): float(coeff)
            for grade, coeff in _rules.TALENT_GRADE_VALUE_COEFF.items()},
        "talent_grade_tier_spread": float(_rules.TALENT_GRADE_TIER_SPREAD),
        "score_weights": dict(_score.WEIGHTS),
        "stat_caps": dict(_score.STAT_CAPS),
        "score_grade_thresholds": [float(row[0]) for row in _score.GRADE_BANDS[:4]],
        "quality_component": dict(_score.QUALITY_COMPONENT),
        # ---- 第四批 ----
        "affinity_max": int(_feed.AFFINITY_MAX),
        "spirit_max": int(_rules.SPIRIT_MAX),
        "spirit_bell_gain": int(_rules.SPIRIT_BELL_GAIN),
        "spirit_tier_caps": [int(cap) for cap in _rules.SPIRIT_TIER_CAPS],
        "spirit_tier_mult": [float(v) for v in _rules.SPIRIT_TIER_MULTS],
        "spirit_tier_contribution": [
            float(v) for v in _rules.SPIRIT_CONTRIBUTION_PCTS],
        "rapport_max": int(_feed.RAPPORT_MAX),
        "rapport_gain_bonus": int(_feed.RAPPORT_GAIN_BONUS),
        "rapport_bond_pct": float(_feed.RAPPORT_BOND_PCT),
        "bond_bonus_max": float(_feed.BOND_BONUS_MAX),
        "feed_items": {
            name: dict(gain_low=int(_feed.ITEMS[name]["gain"][0]),
                       gain_high=int(_feed.ITEMS[name]["gain"][1]),
                       price=int(_feed.ITEMS[name]["price"]))
            for name in _feed.FEED_ITEM_NAMES},
        "feed_universal": dict(
            gain_low=int(_feed.UNIVERSAL_FEED["gain"][0]),
            gain_high=int(_feed.UNIVERSAL_FEED["gain"][1])),
        "bond_item_prices": {
            name: int(_feed.BOND_ITEMS[name]["price"])
            for name in _feed.BOND_ITEM_NAMES},
        # ---- 第五批 ----
        "fate_values": {
            str(int(zodiac)): [float(v) if _rules.FATE_VALUE_KINDS.get(zodiac)
                               in ("pct", "pp", "pct_down") else int(v)
                               for v in values]
            for zodiac, values in _rules.FATE_VALUES.items()},
        "fate_talent_requirements": {
            str(int(zodiac)): str(key or "")
            for zodiac, key in _rules.FATE_TALENT_REQUIREMENTS.items()},
        "fate_tier_starts": [int(v) for v in _rules.FATE_TIER_STARTS],
        "fate_quality_bonus": {
            str(key): int(value)
            for key, value in _rules.FATE_QUALITY_BONUS.items()},
        # ---- 第五批补充：觅宠境 / 灵印 ----
        "meet_grove_limit": int(_grove.MEET_GROVE_LIMIT),
        "meet_grove_hours": int(_grove.MEET_GROVE_HOURS),
        "meet_lost_weight": int(_grove.LOST_WEIGHT),
        "meet_death_weight": int(_grove.DEATH_WEIGHT),
        "death_drop_chance": float(_grove.DEATH_DROP_CHANCE),
        "death_drop_quantity": int(_grove.DEATH_DROP_QUANTITY),
        "lost_feed_drop_quantity": int(_grove.LOST_FEED_DROP_QUANTITY),
        "insignia_coeff": float(_rules.INSIGNIA_COEFF),
        # ---- 第六批：时享卡 / 灵露 / 蛋壳调露 / 宝匣点数 ----
        "time_card_seconds_per_card": int(_tcard.TIME_CARD_SECONDS_PER_CARD),
        "time_card_max_cards": int(_tcard.TIME_CARD_MAX_CARDS),
        "time_card_pool_max": int(_tcard.TIME_CARD_POOL_MAX),
        "time_card_online_rate": float(_tcard.TIME_CARD_ONLINE_RATE),
        "time_card_offline_rate": float(_tcard.TIME_CARD_OFFLINE_RATE),
        "time_card_rate_divisor": float(_tcard.TIME_CARD_RATE_DIVISOR),
        "time_card_stale_reserve_seconds": int(
            _tcard.TIME_CARD_STALE_RESERVE_SECONDS),
        "time_card_online_max_gap_seconds": int(
            _tcard.TIME_CARD_ONLINE_MAX_GAP_SECONDS),
        "time_card_wd_sessions": int(_tcard.DAY_LIMITS["workday"]["max_sessions"]),
        "time_card_wd_per_session": int(
            _tcard.DAY_LIMITS["workday"]["max_per_session"]),
        "time_card_wd_cards": int(_tcard.DAY_LIMITS["workday"]["max_cards"]),
        "time_card_rest_sessions": int(_tcard.DAY_LIMITS["rest"]["max_sessions"]),
        "time_card_rest_per_session": int(
            _tcard.DAY_LIMITS["rest"]["max_per_session"]),
        "time_card_rest_cards": int(_tcard.DAY_LIMITS["rest"]["max_cards"]),
        "mist_seconds_per_unit": int(_mist.MIST_SECONDS_PER_UNIT),
        "mist_max_units": int(_mist.MIST_MAX_UNITS),
        "mist_craft_shell_cost": int(_craft.MIST_CRAFT_SHELL_COST),
        "mist_craft_liquid_cost": int(_craft.MIST_CRAFT_LIQUID_COST),
        "mist_craft_daily_limit": int(_craft.MIST_CRAFT_DAILY_LIMIT),
        "mist_craft_min_room_level": int(_craft.MIST_CRAFT_MIN_ROOM_LEVEL),
        "mist_craft_min_pod_tier": int(_craft.MIST_CRAFT_MIN_POD_TIER),
        "chest_points_per_question_english": float(
            _rules.CHEST_POINTS_PER_QUESTION["english"]),
        "chest_points_per_question_guoxue": float(
            _rules.CHEST_POINTS_PER_QUESTION["guoxue"]),
        "chest_points_per_volume_cihai": float(
            _rules.CHEST_POINTS_PER_VOLUME["cihai"]),
        "chest_points_per_chest": int(_rules.CHEST_POINTS_PER_CHEST),
        "mutation_base_chance": {key: float(value) for key, value in
                                 _rules.MUTATION_BASE_CHANCE.items()},
        "mutation_care_pp": float(_rules.MUTATION_CARE_PP),
    }
    eggs = {
        key: dict(name=meta["name"], minutes=meta["minutes"],
                  shards=meta["shards"], tier_required=meta["tier_required"],
                  extra_beans=meta["extra_beans"],
                  diamond_chance=meta["diamond_chance"],
                  return_egg_chance=meta["return_egg_chance"], exp=meta["exp"])
        for key, meta in inc.EGG_TYPES.items()
    }
    return {"kv": kv, "eggs": eggs}


_DEFAULT_BASELINE = None


def _ensure_baseline() -> Dict[str, Any]:
    global _DEFAULT_BASELINE
    if _DEFAULT_BASELINE is None:
        _DEFAULT_BASELINE = _build_snapshot()
    return _DEFAULT_BASELINE


def default_snapshot() -> Dict[str, Any]:
    """代码里的原始默认值（不是“上一次贴进去的云端值”）。

    apply 会把云端值写进各模块的全局常量，如果每次都现拼快照，快照就会被污染：
    后台点「恢复默认」等于把当前云端值原样写回去，没有任何还原效果。
    所以这里在第一次调用时把常量冻一份基线，之后只回基线副本；apply 入口也会
    先触发一次，保证基线一定建立在对常量做任何修改之前。
    """
    import copy
    return copy.deepcopy(_ensure_baseline())


def apply_to_incubation(db, force: bool = False) -> Dict[str, Any]:
    """把云端配置贴回 incubation_service 的模块常量；返回实际生效的项。

    常量对象里能就地改的就地改（``EGG_TYPES`` 可能已被别的模块 import 走），
    这样已经拿到引用的调用方也能看到新值。
    """
    from . import incubation_service as inc
    from . import pet_rules as _rules

    # 先冻默认基线，再动任何常量：否则「恢复默认」会把当前云端值当成默认写回。
    _ensure_baseline()

    data = load(db, force=force)
    applied: Dict[str, Any] = {}
    kv = data["kv"]
    eggs = data["eggs"]

    if "room_max_level" in kv:
        inc.ROOM_MAX_LEVEL = int(kv["room_max_level"])
        applied["room_max_level"] = inc.ROOM_MAX_LEVEL
    if "room_anchors" in kv:
        anchors = {row["level"]: dict(level=row["level"],
                                      unlocked=row["unlocked"],
                                      speed=row["speed"],
                                      shards=row["shards"],
                                      skin=row["skin"])
                   for row in kv["room_anchors"]}
        if anchors:
            inc.ROOM_LEVEL_ANCHORS.clear()
            inc.ROOM_LEVEL_ANCHORS.update(anchors)
            applied["room_anchors"] = len(anchors)
    if "upgrade_cost_multiplier" in kv:
        inc.UPGRADE_COST_MULTIPLIER = float(kv["upgrade_cost_multiplier"])
        applied["upgrade_cost_multiplier"] = inc.UPGRADE_COST_MULTIPLIER
    if "room_cost_bases" in kv:
        inc.ROOM_COST_BASES.clear()
        inc.ROOM_COST_BASES.update(kv["room_cost_bases"])
        applied["room_cost_bases"] = dict(inc.ROOM_COST_BASES)
    if "hatch_speed_cap" in kv:
        inc.HATCH_SPEED_CAP = float(kv["hatch_speed_cap"])
        applied["hatch_speed_cap"] = inc.HATCH_SPEED_CAP
    if "pod_tiers" in kv:
        for tier, entry in kv["pod_tiers"].items():
            pod = inc.POD_TIERS.get(int(tier))
            if not pod:
                continue
            for field in ("speed", "upgrade_cost"):
                if field in entry:
                    pod[field] = entry[field]
            if "accepts" in entry and entry["accepts"]:
                pod["accepts"] = tuple(entry["accepts"])
            if "shard_bonus" in entry:
                pod["shard_bonus"] = dict(entry["shard_bonus"])
            if "queue" in entry:
                inc.POD_QUEUE_CAPACITY[int(tier)] = int(entry["queue"])
        applied["pod_tiers"] = sorted(kv["pod_tiers"].keys())
    if "gold_egg_min_room_level" in kv:
        inc.GOLD_EGG_MIN_ROOM_LEVEL = int(kv["gold_egg_min_room_level"])
        applied["gold_egg_min_room_level"] = inc.GOLD_EGG_MIN_ROOM_LEVEL
    if "care_time_ratio" in kv:
        inc.CARE_TIME_RATIO = tuple(kv["care_time_ratio"])
        applied["care_time_ratio"] = inc.CARE_TIME_RATIO
    if "care_time_bonus_cap" in kv:
        inc.CARE_TIME_BONUS_CAP = float(kv["care_time_bonus_cap"])
        applied["care_time_bonus_cap"] = inc.CARE_TIME_BONUS_CAP
        _patch_dependents({"pet_rules": {
            "CARE_BONUS_CAP": inc.CARE_TIME_BONUS_CAP}})
    if "care_event_chance" in kv:
        inc.CARE_EVENT_CHANCE = float(kv["care_event_chance"])
        applied["care_event_chance"] = inc.CARE_EVENT_CHANCE
    if "care_event_timeout_minutes" in kv:
        inc.CARE_EVENT_TIMEOUT_MINUTES = int(kv["care_event_timeout_minutes"])
        applied["care_event_timeout_minutes"] = inc.CARE_EVENT_TIMEOUT_MINUTES
    if "care_event_cooldown_ratio" in kv:
        inc.CARE_EVENT_COOLDOWN_RATIO = float(kv["care_event_cooldown_ratio"])
        applied["care_event_cooldown_ratio"] = inc.CARE_EVENT_COOLDOWN_RATIO
    if "care_event_abandon_gap_minutes" in kv:
        inc.CARE_EVENT_ABANDON_GAP_MINUTES = int(
            kv["care_event_abandon_gap_minutes"])
        applied["care_event_abandon_gap_minutes"] = \
            inc.CARE_EVENT_ABANDON_GAP_MINUTES
    if "care_kit_grant" in kv:
        inc.CARE_KIT_GRANT = int(kv["care_kit_grant"])
        applied["care_kit_grant"] = inc.CARE_KIT_GRANT

    # ================= 第二批：蛋巢 / 收蛋 / 暖巢 =================
    nest = _optional('pet_nest_service')

    patched: Dict[str, Dict[str, Any]] = {}

    if "spoil_days" in kv:
        inc.SPOIL_DAYS.update({k: int(v) for k, v in kv["spoil_days"].items()})
        applied["spoil_days"] = dict(inc.SPOIL_DAYS)
    if "corrupt_ratio" in kv:
        inc.CORRUPT_RATIO = tuple(kv["corrupt_ratio"])
        applied["corrupt_ratio"] = inc.CORRUPT_RATIO
    if "egg_break_fragment_ratio" in kv:
        inc.EGG_BREAK_FRAGMENT_RATIO = tuple(kv["egg_break_fragment_ratio"])
        applied["egg_break_fragment_ratio"] = inc.EGG_BREAK_FRAGMENT_RATIO
    if "egg_break_liquid_ranges" in kv:
        for key, pair in kv["egg_break_liquid_ranges"].items():
            inc.EGG_BREAK_LIQUID_RANGES[key] = tuple(pair)
        applied["egg_break_liquid_ranges"] = dict(inc.EGG_BREAK_LIQUID_RANGES)
    if "care_base_cap" in kv:
        _rules.CARE_BASE_CAP.clear()
        _rules.CARE_BASE_CAP.update(kv["care_base_cap"])
        applied["care_base_cap"] = dict(_rules.CARE_BASE_CAP)
    if "egg_nest_bands" in kv:
        inc.EGG_NEST_BANDS = tuple(kv["egg_nest_bands"])
        applied["egg_nest_bands"] = inc.EGG_NEST_BANDS
    if "nest_base_durability" in kv:
        inc.NEST_BASE_DURABILITY = int(kv["nest_base_durability"])
        inc.refresh_nest_derived()
        applied["nest_base_durability"] = inc.NEST_BASE_DURABILITY
        patched.setdefault("pet_rules", {})["NEST_DURABILITY_BASE"] = \
            float(inc.NEST_BASE_DURABILITY)
    if "nest_wear_ranges" in kv:
        for key, pair in kv["nest_wear_ranges"].items():
            inc.NEST_WEAR_RANGES[key] = tuple(pair)
        inc.refresh_nest_derived()
        applied["nest_wear_ranges"] = dict(inc.NEST_WEAR_RANGES)
    if "nest_fixture_repair_limit" in kv:
        inc.NEST_FIXTURE_REPAIR_LIMIT = int(kv["nest_fixture_repair_limit"])
        applied["nest_fixture_repair_limit"] = inc.NEST_FIXTURE_REPAIR_LIMIT
    if "nest_refine_shard_range" in kv:
        inc.NEST_REFINE_SHARD_RANGE = tuple(kv["nest_refine_shard_range"])
        applied["nest_refine_shard_range"] = inc.NEST_REFINE_SHARD_RANGE
        patched.setdefault("incubation_room", {})["NEST_REFINE_SHARD_RANGE"] = \
            inc.NEST_REFINE_SHARD_RANGE
    if "nest_repair_items_per_repair" in kv:
        inc.NEST_REPAIR_ITEMS_PER_REPAIR = int(
            kv["nest_repair_items_per_repair"])
        applied["nest_repair_items_per_repair"] = \
            inc.NEST_REPAIR_ITEMS_PER_REPAIR
    if "nest_repair_base_minutes" in kv:
        for key, value in kv["nest_repair_base_minutes"].items():
            inc.NEST_REPAIR_BASE_MINUTES[key] = int(value)
        applied["nest_repair_base_minutes"] = dict(inc.NEST_REPAIR_BASE_MINUTES)
    if "nest_repair_bonus_cap" in kv:
        inc.NEST_REPAIR_BONUS_CAP = float(kv["nest_repair_bonus_cap"])
        applied["nest_repair_bonus_cap"] = inc.NEST_REPAIR_BONUS_CAP
        patched.setdefault("pet_rules", {})["REPAIR_BONUS_CAP"] = \
            inc.NEST_REPAIR_BONUS_CAP
    if "nest_repair_durability_threshold" in kv:
        inc.NEST_REPAIR_DURABILITY_THRESHOLD = int(
            kv["nest_repair_durability_threshold"])
        applied["nest_repair_durability_threshold"] = \
            inc.NEST_REPAIR_DURABILITY_THRESHOLD
        patched.setdefault("incubation_room", {})[
            "NEST_REPAIR_DURABILITY_THRESHOLD"] = \
            inc.NEST_REPAIR_DURABILITY_THRESHOLD
    if "nest_shop_price_diamonds" in kv:
        inc.NEST_SHOP_PRICE_DIAMONDS = int(kv["nest_shop_price_diamonds"])
        applied["nest_shop_price_diamonds"] = inc.NEST_SHOP_PRICE_DIAMONDS
    if "claim_grace_minutes" in kv:
        inc.INCUBATION_CLAIM_GRACE_MINUTES = int(kv["claim_grace_minutes"])
        applied["claim_grace_minutes"] = inc.INCUBATION_CLAIM_GRACE_MINUTES
        patched.setdefault("incubation_room", {})[
            "INCUBATION_CLAIM_GRACE_MINUTES"] = \
            inc.INCUBATION_CLAIM_GRACE_MINUTES
    if "starter_fragments" in kv:
        inc.STARTER_FRAGMENTS = int(kv["starter_fragments"])
        applied["starter_fragments"] = inc.STARTER_FRAGMENTS
    if "starter_eggs" in kv:
        inc.STARTER_EGGS = int(kv["starter_eggs"])
        applied["starter_eggs"] = inc.STARTER_EGGS
    if "slot_unlock_gifts" in kv:
        for slot_key, entry in kv["slot_unlock_gifts"].items():
            plan = inc.SLOT_UNLOCK_GIFTS.get(int(slot_key))
            if not plan:
                continue
            if entry.get("egg_key") in EGG_KEYS:
                plan["egg_key"] = entry["egg_key"]
                plan["egg_name"] = inc.EGG_TYPES.get(
                    entry["egg_key"], {}).get("name") or entry["egg_key"]
            if "diamonds" in entry:
                plan["diamonds"] = int(entry["diamonds"])
        applied["slot_unlock_gifts"] = {
            slot: dict(inc.SLOT_UNLOCK_GIFTS.get(slot) or {})
            for slot in (2, 3)}

    if "nest_cycle_days" in kv:
        value = int(kv["nest_cycle_days"])
        nest.NEST_CYCLE_DAYS = value
        applied["nest_cycle_days"] = value
    if "nest_milestone_days" in kv:
        value = int(kv["nest_milestone_days"])
        nest.NEST_MILESTONE_DAYS = value
        applied["nest_milestone_days"] = value
    if "nest_daily_bell" in kv:
        value = int(kv["nest_daily_bell"])
        nest.NEST_DAILY_BELL = value
        applied["nest_daily_bell"] = value
    if "nest_cycle_rewards" in kv:
        for day, payload in kv["nest_cycle_rewards"].items():
            nest.NEST_CYCLE_REWARDS[int(day)] = dict(payload)
        applied["nest_cycle_rewards"] = dict(nest.NEST_CYCLE_REWARDS)
    if "nest_starter_rewards" in kv:
        nest.STARTER_REWARDS.clear()
        nest.STARTER_REWARDS.update(kv["nest_starter_rewards"])
        applied["nest_starter_rewards"] = dict(nest.STARTER_REWARDS)
    if "nest_milestone_rewards" in kv:
        nest.MILESTONE_REWARDS.clear()
        nest.MILESTONE_REWARDS.update(kv["nest_milestone_rewards"])
        applied["nest_milestone_rewards"] = dict(nest.MILESTONE_REWARDS)

    patched.setdefault("incubation_room", {}).update({
        "NEST_CYCLE_DAYS": nest.NEST_CYCLE_DAYS,
        "NEST_MILESTONE_DAYS": nest.NEST_MILESTONE_DAYS,
        "NEST_DAILY_BELL": nest.NEST_DAILY_BELL,
    })

    # ================= 第三批：灵宠成长 / 星级 / 成色 / 评分 =================
    _score = _optional('pet_score')

    if "quality_coeff" in kv:
        _rules.QUALITY_COEFF.update(kv["quality_coeff"])
        applied["quality_coeff"] = dict(_rules.QUALITY_COEFF)
        patched.setdefault("pet_detail", {}).update(
            {"QUALITY_COEFF": dict(_rules.QUALITY_COEFF)})
    if "quality_base_coeff" in kv:
        _rules.QUALITY_BASE_COEFF.update(kv["quality_base_coeff"])
        applied["quality_base_coeff"] = dict(_rules.QUALITY_BASE_COEFF)
        patched.setdefault("pet_detail", {}).update(
            {"QUALITY_BASE_COEFF": dict(_rules.QUALITY_BASE_COEFF)})
    if "quality_star_cap" in kv:
        _rules.QUALITY_STAR_CAP.update(
            {k: int(v) for k, v in kv["quality_star_cap"].items()})
        _rules.STAR_MAX = max(_rules.QUALITY_STAR_CAP.values())
        _rules.SLOT_CAP.clear()
        _rules.SLOT_CAP.update(_rules.QUALITY_STAR_CAP)
        applied["quality_star_cap"] = dict(_rules.QUALITY_STAR_CAP)
        patched.setdefault("pet_detail", {})["STAR_MAX"] = _rules.STAR_MAX
    if "star_coeff" in kv:
        _rules.STAR_COEFF.update(
            {int(k): float(v) for k, v in kv["star_coeff"].items()})
        applied["star_coeff"] = {str(k): float(v)
                                 for k, v in _rules.STAR_COEFF.items()}
        patched.setdefault("pet_detail", {}).update(
            {"STAR_COEFF": dict(_rules.STAR_COEFF)})
    if "mutation_coeff" in kv:
        _rules.MUTATION_COEFF = float(kv["mutation_coeff"])
        applied["mutation_coeff"] = _rules.MUTATION_COEFF
        # 孵化室卡面与帮助按值拷了倍率，要一起贴，否则还显示 ×1.10。
        patched.setdefault("incubation_room", {}).update(
            {"MUTATION_COEFF": float(_rules.MUTATION_COEFF)})
    if "star_soul_cost" in kv:
        _rules.STAR_SOUL_COST.update(
            {int(k): int(v) for k, v in kv["star_soul_cost"].items()})
        applied["star_soul_cost"] = {str(k): int(v)
                                     for k, v in _rules.STAR_SOUL_COST.items()}
    if "pet_level_max" in kv or "pet_level_exp_table" in kv:
        level_max = int(kv.get("pet_level_max", _rules.PET_LEVEL_MAX))
        table = kv.get("pet_level_exp_table")
        if table:
            level_max = min(level_max, len(table) + 1)
        else:
            level_max = min(level_max, len(_rules.PET_LEVEL_EXP_TABLE) + 1)
            table = list(_rules.PET_LEVEL_EXP_TABLE)
        level_max = max(1, level_max)
        table = tuple(int(v) for v in list(table)[:level_max - 1])
        _rules.PET_LEVEL_MAX = level_max
        _rules.PET_LEVEL_EXP_TABLE = table
        _rules.PET_LEVEL_TOTAL_EXP = sum(table)
        applied["pet_level_max"] = level_max
        applied["pet_level_exp_table"] = list(table)
        patched.setdefault("pet_service", {})["PET_LEVEL_MAX"] = level_max
        patched.setdefault("incubation_room", {})["PET_LEVEL_MAX"] = level_max
    if "talent_grade_bands" in kv:
        bands_tuple = tuple((int(row[0]), int(row[1]))
                            for row in kv["talent_grade_bands"])
        _rules.TALENT_GRADE_BANDS = bands_tuple
        applied["talent_grade_bands"] = [list(row) for row in bands_tuple]
        patched.setdefault("pet_detail", {})["TALENT_GRADE_BANDS"] = bands_tuple
    if "talent_open_grade_weights" in kv:
        _rules.TALENT_OPEN_GRADE_WEIGHTS.update(
            {int(k): float(v) for k, v in kv["talent_open_grade_weights"].items()})
        applied["talent_open_grade_weights"] = {
            str(k): float(v) for k, v in _rules.TALENT_OPEN_GRADE_WEIGHTS.items()}
    if "talent_grade_value_coeff" in kv:
        _rules.TALENT_GRADE_VALUE_COEFF.update(
            {int(k): float(v) for k, v in kv["talent_grade_value_coeff"].items()})
        applied["talent_grade_value_coeff"] = {
            str(k): float(v) for k, v in _rules.TALENT_GRADE_VALUE_COEFF.items()}
    if "talent_grade_tier_spread" in kv:
        _rules.TALENT_GRADE_TIER_SPREAD = float(kv["talent_grade_tier_spread"])
        applied["talent_grade_tier_spread"] = _rules.TALENT_GRADE_TIER_SPREAD
    if "score_weights" in kv:
        _score.WEIGHTS.update(kv["score_weights"])
        applied["score_weights"] = dict(_score.WEIGHTS)
    if "stat_caps" in kv:
        _score.STAT_CAPS.update(kv["stat_caps"])
        applied["stat_caps"] = dict(_score.STAT_CAPS)
    if "score_grade_thresholds" in kv:
        labels = (("S", "极品"), ("A", "优秀"), ("B", "良好"), ("C", "合格"))
        rebuilt = [(float(th), letter, label) for th, (letter, label)
                   in zip(kv["score_grade_thresholds"], labels)]
        rebuilt.append((0.0, "D", "普通"))
        _score.GRADE_BANDS = tuple(rebuilt)
        applied["score_grade_thresholds"] = [
            float(row[0]) for row in _score.GRADE_BANDS[:4]]
    if "quality_component" in kv:
        _score.QUALITY_COMPONENT.update(kv["quality_component"])
        applied["quality_component"] = dict(_score.QUALITY_COMPONENT)

    # ================= 第四批：灵犀 / 亲密度 / 默契 / 喂养 =================
    from . import pet_feeding as _feed
    from . import pet_service as _petsvc

    if "affinity_max" in kv:
        _feed.rebuild_stages(int(kv["affinity_max"]))
        applied["affinity_max"] = _feed.AFFINITY_MAX
        applied["stage_caps"] = list(_feed.STAGE_CAPS)
        patched.setdefault("pet_service", {})["AFFINITY_MAX"] = _feed.AFFINITY_MAX
        patched.setdefault("incubation_service", {})["AFFINITY_MAX"] = _feed.AFFINITY_MAX
        patched.setdefault("meet_grove", {})["AFFINITY_MAX"] = _feed.AFFINITY_MAX
        patched.setdefault("home_page_backpack", {})["AFFINITY_MAX"] = _feed.AFFINITY_MAX
    if "spirit_max" in kv:
        _rules.SPIRIT_MAX = int(kv["spirit_max"])
        applied["spirit_max"] = _rules.SPIRIT_MAX
        patched.setdefault("pet_service", {})["SPIRIT_MAX"] = _rules.SPIRIT_MAX
        patched.setdefault("pet_detail", {})["SPIRIT_MAX"] = _rules.SPIRIT_MAX
    if "spirit_bell_gain" in kv:
        _rules.SPIRIT_BELL_GAIN = int(kv["spirit_bell_gain"])
        applied["spirit_bell_gain"] = _rules.SPIRIT_BELL_GAIN
        patched.setdefault("pet_service", {})["SPIRIT_BELL_GAIN"] = \
            _rules.SPIRIT_BELL_GAIN
        patched.setdefault("pet_detail", {})["SPIRIT_BELL_GAIN"] = \
            _rules.SPIRIT_BELL_GAIN
    if any(key in kv for key in ("spirit_tier_caps", "spirit_tier_mult",
                                 "spirit_tier_contribution")):
        if "spirit_tier_caps" in kv:
            _rules.SPIRIT_TIER_CAPS = tuple(int(c) for c in kv["spirit_tier_caps"])
        if "spirit_tier_mult" in kv:
            _rules.SPIRIT_TIER_MULTS = tuple(
                float(v) for v in kv["spirit_tier_mult"])
        if "spirit_tier_contribution" in kv:
            _rules.SPIRIT_CONTRIBUTION_PCTS = tuple(
                float(v) for v in kv["spirit_tier_contribution"])
        _rules.SPIRIT_TIERS = _rules.build_spirit_tiers(
            _rules.SPIRIT_TIER_CAPS, _rules.SPIRIT_TIER_MULTS)
        _rules.SPIRIT_CONTRIBUTION_TIERS = _rules.build_spirit_tiers(
            _rules.SPIRIT_TIER_CAPS, _rules.SPIRIT_CONTRIBUTION_PCTS)
        applied["spirit_tier_caps"] = list(_rules.SPIRIT_TIER_CAPS)
        applied["spirit_tier_mult"] = list(_rules.SPIRIT_TIER_MULTS)
        applied["spirit_tier_contribution"] = list(
            _rules.SPIRIT_CONTRIBUTION_PCTS)
        patched.setdefault("pet_detail", {}).update({
            "SPIRIT_TIERS": _rules.SPIRIT_TIERS,
            "SPIRIT_CONTRIBUTION_TIERS": _rules.SPIRIT_CONTRIBUTION_TIERS,
        })
    if "rapport_max" in kv:
        _feed.RAPPORT_MAX = int(kv["rapport_max"])
        applied["rapport_max"] = _feed.RAPPORT_MAX
        patched.setdefault("pet_service", {})["RAPPORT_MAX"] = _feed.RAPPORT_MAX
        patched.setdefault("incubation_service", {})["RAPPORT_MAX"] = _feed.RAPPORT_MAX
        patched.setdefault("meet_grove", {})["RAPPORT_MAX"] = _feed.RAPPORT_MAX
    if "rapport_gain_bonus" in kv:
        _feed.RAPPORT_GAIN_BONUS = int(kv["rapport_gain_bonus"])
        applied["rapport_gain_bonus"] = _feed.RAPPORT_GAIN_BONUS
    if "rapport_bond_pct" in kv:
        _feed.RAPPORT_BOND_PCT = float(kv["rapport_bond_pct"])
        applied["rapport_bond_pct"] = _feed.RAPPORT_BOND_PCT
    if "bond_bonus_max" in kv:
        _feed.BOND_BONUS_MAX = float(kv["bond_bonus_max"])
        applied["bond_bonus_max"] = _feed.BOND_BONUS_MAX
    if "feed_items" in kv:
        for name, row in kv["feed_items"].items():
            meta = _feed.ITEMS.get(name)
            if not meta:
                continue
            meta["gain"] = (int(row["gain_low"]), int(row["gain_high"]))
            meta["price"] = int(row["price"])
        applied["feed_items"] = {
            name: dict(gain_low=int(_feed.ITEMS[name]["gain"][0]),
                       gain_high=int(_feed.ITEMS[name]["gain"][1]),
                       price=int(_feed.ITEMS[name]["price"]))
            for name in _feed.FEED_ITEM_NAMES}
    if "feed_universal" in kv:
        row = kv["feed_universal"]
        _feed.UNIVERSAL_FEED["gain"] = (int(row["gain_low"]),
                                        int(row["gain_high"]))
        applied["feed_universal"] = dict(gain_low=int(_feed.UNIVERSAL_FEED["gain"][0]),
                                         gain_high=int(_feed.UNIVERSAL_FEED["gain"][1]))
    if "bond_item_prices" in kv:
        for name, price in kv["bond_item_prices"].items():
            meta = _feed.BOND_ITEMS.get(name)
            if meta:
                meta["price"] = int(price)
        applied["bond_item_prices"] = {
            name: int(_feed.BOND_ITEMS[name]["price"])
            for name in _feed.BOND_ITEM_NAMES}

    # ================= 第五批：本命 12 生肖 =================
    if "fate_values" in kv:
        table = {}
        for zodiac in range(1, 13):
            row = kv["fate_values"].get(str(zodiac))
            if not row:
                table = {}
                break
            kind = _rules.FATE_VALUE_KINDS.get(zodiac, "int")
            table[zodiac] = tuple(
                int(v) if kind == "int" else float(v) for v in row)
        if table:
            _rules.FATE_VALUES = table
            applied["fate_values"] = {
                str(int(zodiac)): list(values)
                for zodiac, values in _rules.FATE_VALUES.items()}
    if "fate_talent_requirements" in kv:
        rows = kv["fate_talent_requirements"]
        _rules.FATE_TALENT_REQUIREMENTS.clear()
        _rules.FATE_TALENT_REQUIREMENTS.update({
            int(zodiac): str(key or "")
            for zodiac, key in rows.items() if str(key or "").strip()})
        applied["fate_talent_requirements"] = {
            str(int(zodiac)): str(key)
            for zodiac, key in _rules.FATE_TALENT_REQUIREMENTS.items()}
    if "fate_tier_starts" in kv:
        _rules.FATE_TIER_STARTS = tuple(
            int(v) for v in kv["fate_tier_starts"])
        applied["fate_tier_starts"] = list(_rules.FATE_TIER_STARTS)
    if "fate_quality_bonus" in kv:
        _rules.FATE_QUALITY_BONUS.clear()
        _rules.FATE_QUALITY_BONUS.update({
            str(key): int(value)
            for key, value in kv["fate_quality_bonus"].items()})
        applied["fate_quality_bonus"] = dict(_rules.FATE_QUALITY_BONUS)

    if any(key.startswith("fate_") for key in kv):
        # 本命档位/等级上限/悬停口径文案都派生自上面 4 键，改完要跟着重算。
        import sys as _sys
        detail = _sys.modules.get("pet_detail")
        if detail is not None and hasattr(detail, "refresh_fate_copy"):
            try:
                detail.refresh_fate_copy()
            except Exception:
                pass

    # ================= 第五批补充：觅宠境规则 / 灵印倍率 =================
    grove_keys = ("meet_grove_limit", "meet_grove_hours", "meet_lost_weight",
                  "meet_death_weight", "death_drop_chance",
                  "death_drop_quantity", "lost_feed_drop_quantity")
    if any(key in kv for key in grove_keys):
        from . import meet_grove_rules as _grove
        _grove.configure(
            limit=kv.get("meet_grove_limit"),
            hours=kv.get("meet_grove_hours"),
            lost_weight=kv.get("meet_lost_weight"),
            death_weight=kv.get("meet_death_weight"),
            death_drop_chance=kv.get("death_drop_chance"),
            death_drop_quantity=kv.get("death_drop_quantity"),
            lost_feed_drop_quantity=kv.get("lost_feed_drop_quantity"))
        applied.update({key: value for key, value in _grove.snapshot().items()
                        if key in kv})
        # 这几个名字被 incubation_service / meet_grove 按值导入拷走过，
        # 只改 meet_grove_rules 的全局量它们看不到；MEET_GROVE_SECONDS
        # 也必须一起贴，否则小时数改了、计时还在用旧秒数。
        shared = {name: getattr(_grove, name) for name in (
            "MEET_GROVE_LIMIT", "MEET_GROVE_HOURS", "MEET_GROVE_SECONDS",
            "LOST_WEIGHT", "DEATH_WEIGHT", "DEATH_DROP_CHANCE",
            "DEATH_DROP_QUANTITY", "LOST_FEED_DROP_QUANTITY")}
        for module_name in ("incubation_service", "meet_grove"):
            patched.setdefault(module_name, {}).update(shared)
    if "insignia_coeff" in kv:
        _rules.INSIGNIA_COEFF = float(kv["insignia_coeff"])
        applied["insignia_coeff"] = _rules.INSIGNIA_COEFF
        # 四枚灵印的说明文字里写着百分比，倍率一变就得重写。
        if hasattr(_rules, "refresh_insignia_copy"):
            _rules.refresh_insignia_copy()
        # pet_detail / incubation_room 顶部把 INSIGNIA_COEFF 按值拷走，
        # 卡面、浮层、天赋行三处展示要跟着改。
        patched.setdefault("pet_detail", {})["INSIGNIA_COEFF"] = \
            _rules.INSIGNIA_COEFF
        patched.setdefault("incubation_room", {})["INSIGNIA_COEFF"] = \
            _rules.INSIGNIA_COEFF
        patched.setdefault("incubation_room", {})["INSIGNIAS"] = _rules.INSIGNIAS

    # ================= 第六批：时享卡 / 灵露 / 蛋壳调露 / 宝匣点数 =================
    tcard_keys = ("time_card_seconds_per_card", "time_card_max_cards",
                  "time_card_pool_max", "time_card_online_rate",
                  "time_card_offline_rate", "time_card_rate_divisor",
                  "time_card_stale_reserve_seconds",
                  "time_card_online_max_gap_seconds",
                  "time_card_wd_sessions", "time_card_wd_per_session",
                  "time_card_wd_cards", "time_card_rest_sessions",
                  "time_card_rest_per_session", "time_card_rest_cards")
    if any(key in kv for key in tcard_keys):
        _tcard = _optional('pet_time_card_service')
        limits_map = {
            "workday": {"max_sessions": kv.get("time_card_wd_sessions"),
                        "max_per_session": kv.get("time_card_wd_per_session"),
                        "max_cards": kv.get("time_card_wd_cards")},
            "rest": {"max_sessions": kv.get("time_card_rest_sessions"),
                     "max_per_session": kv.get("time_card_rest_per_session"),
                     "max_cards": kv.get("time_card_rest_cards")},
        }
        snap_t = _tcard.configure(
            seconds_per_card=kv.get("time_card_seconds_per_card"),
            max_cards=kv.get("time_card_max_cards"),
            pool_max=kv.get("time_card_pool_max"),
            online_rate=kv.get("time_card_online_rate"),
            offline_rate=kv.get("time_card_offline_rate"),
            rate_divisor=kv.get("time_card_rate_divisor"),
            stale_reserve_seconds=kv.get("time_card_stale_reserve_seconds"),
            online_max_gap_seconds=kv.get("time_card_online_max_gap_seconds"),
            day_limits_map=limits_map)
        for key, entry in (("time_card_seconds_per_card",
                            snap_t["seconds_per_card"]),
                           ("time_card_max_cards", snap_t["max_cards"]),
                           ("time_card_pool_max", snap_t["pool_max"]),
                           ("time_card_online_rate", snap_t["online_rate"]),
                           ("time_card_offline_rate", snap_t["offline_rate"]),
                           ("time_card_rate_divisor", snap_t["rate_divisor"]),
                           ("time_card_stale_reserve_seconds",
                            snap_t["stale_reserve_seconds"]),
                           ("time_card_online_max_gap_seconds",
                            snap_t["online_max_gap_seconds"]),
                           ("time_card_wd_sessions",
                            snap_t["day_limits"]["workday"]["max_sessions"]),
                           ("time_card_wd_per_session",
                            snap_t["day_limits"]["workday"]["max_per_session"]),
                           ("time_card_wd_cards",
                            snap_t["day_limits"]["workday"]["max_cards"]),
                           ("time_card_rest_sessions",
                            snap_t["day_limits"]["rest"]["max_sessions"]),
                           ("time_card_rest_per_session",
                            snap_t["day_limits"]["rest"]["max_per_session"]),
                           ("time_card_rest_cards",
                            snap_t["day_limits"]["rest"]["max_cards"])):
            if key in kv:
                applied[key] = entry
        shared_t = {
            "TIME_CARD_SECONDS_PER_CARD": _tcard.TIME_CARD_SECONDS_PER_CARD,
            "TIME_CARD_MAX_CARDS": _tcard.TIME_CARD_MAX_CARDS,
            "TIME_CARD_POOL_MAX": _tcard.TIME_CARD_POOL_MAX,
            "TIME_CARD_ONLINE_RATE": _tcard.TIME_CARD_ONLINE_RATE,
            "TIME_CARD_OFFLINE_RATE": _tcard.TIME_CARD_OFFLINE_RATE,
            "TIME_CARD_RATE_DIVISOR": _tcard.TIME_CARD_RATE_DIVISOR,
            "TIME_CARD_STALE_RESERVE_SECONDS":
                _tcard.TIME_CARD_STALE_RESERVE_SECONDS,
            "TIME_CARD_ONLINE_MAX_GAP_SECONDS":
                _tcard.TIME_CARD_ONLINE_MAX_GAP_SECONDS,
            "DAY_LIMITS": _tcard.DAY_LIMITS,
        }
        # 这三个模块顶部按值 import 过张数/池上限/心跳空档，光改服务模块它们看不到。
        for module_name in ("pet_detail", "home_page", "home_page_use_computer"):
            patched.setdefault(module_name, {}).update(shared_t)

    mist_keys = ("mist_seconds_per_unit", "mist_max_units")
    if any(key in kv for key in mist_keys):
        from . import pet_mist_service as _mist
        snap_m = _mist.configure(
            seconds_per_unit=kv.get("mist_seconds_per_unit"),
            max_units=kv.get("mist_max_units"))
        if "mist_seconds_per_unit" in kv:
            applied["mist_seconds_per_unit"] = snap_m["seconds_per_unit"]
        if "mist_max_units" in kv:
            applied["mist_max_units"] = snap_m["max_units"]
        # MIST_MAX_SECONDS 是派生量；pet_detail 按值拷走过它和每滴秒数。
        patched.setdefault("pet_detail", {}).update({
            "MIST_SECONDS_PER_UNIT": _mist.MIST_SECONDS_PER_UNIT,
            "MIST_MAX_UNITS": _mist.MIST_MAX_UNITS,
            "MIST_MAX_SECONDS": _mist.MIST_MAX_SECONDS,
        })
        patched.setdefault("pet_mist_badge", {}).update({
            "MIST_SECONDS_PER_UNIT": _mist.MIST_SECONDS_PER_UNIT,
            "MIST_MAX_UNITS": _mist.MIST_MAX_UNITS,
        })

    craft_keys = ("mist_craft_shell_cost", "mist_craft_liquid_cost",
                  "mist_craft_daily_limit", "mist_craft_min_room_level",
                  "mist_craft_min_pod_tier")
    if any(key in kv for key in craft_keys):
        _craft = _optional('pet_mist_craft_service')
        snap_c = _craft.configure(
            shell_cost=kv.get("mist_craft_shell_cost"),
            liquid_cost=kv.get("mist_craft_liquid_cost"),
            daily_limit=kv.get("mist_craft_daily_limit"),
            min_room_level=kv.get("mist_craft_min_room_level"),
            min_pod_tier=kv.get("mist_craft_min_pod_tier"))
        for key, entry in (("mist_craft_shell_cost", snap_c["shell_cost"]),
                           ("mist_craft_liquid_cost", snap_c["liquid_cost"]),
                           ("mist_craft_daily_limit", snap_c["daily_limit"]),
                           ("mist_craft_min_room_level",
                            snap_c["min_room_level"]),
                           ("mist_craft_min_pod_tier", snap_c["min_pod_tier"])):
            if key in kv:
                applied[key] = entry
        # 孵化室把这 5 个名字按值拷走：面板上的“20壳 + 5液”“今日 1/1”会全部跟着变。
        patched.setdefault("incubation_room", {}).update({
            "MIST_CRAFT_SHELL_COST": _craft.MIST_CRAFT_SHELL_COST,
            "MIST_CRAFT_LIQUID_COST": _craft.MIST_CRAFT_LIQUID_COST,
            "MIST_CRAFT_DAILY_LIMIT": _craft.MIST_CRAFT_DAILY_LIMIT,
            "MIST_CRAFT_MIN_ROOM_LEVEL": _craft.MIST_CRAFT_MIN_ROOM_LEVEL,
            "MIST_CRAFT_MIN_POD_TIER": _craft.MIST_CRAFT_MIN_POD_TIER,
        })

    chest_keys = ("chest_points_per_question_english",
                  "chest_points_per_question_guoxue",
                  "chest_points_per_volume_cihai", "chest_points_per_chest")
    # 品质/星级/照料/孵化/修理/幸运说明里写到的派生数字对应的键。
    QUALITY_COPY_KEYS = ("quality_base_coeff", "quality_coeff",
                         "quality_star_cap", "star_coeff", "mutation_coeff",
                         "mutation_care_pp", "mutation_base_chance",
                         "hatch_speed_cap", "care_time_bonus_cap",
                         "nest_repair_bonus_cap")
    if any(key in kv for key in chest_keys):
        snap_b = _rules.configure_chest(
            english_per_question=kv.get("chest_points_per_question_english"),
            guoxue_per_question=kv.get("chest_points_per_question_guoxue"),
            cihai_per_volume=kv.get("chest_points_per_volume_cihai"),
            points_per_chest=kv.get("chest_points_per_chest"))
        for key, entry in (
                ("chest_points_per_question_english",
                 snap_b["english_per_question"]),
                ("chest_points_per_question_guoxue",
                 snap_b["guoxue_per_question"]),
                ("chest_points_per_volume_cihai", snap_b["cihai_per_volume"]),
                ("chest_points_per_chest", snap_b["points_per_chest"])):
            if key in kv:
                applied[key] = entry
        # 宝匣服务按值拷走过 CENTI_PER_CHEST：不改它，ready 数还按 100 点算。
        patched.setdefault("pet_chest_service", {}).update({
            "CHEST_CENTI_PER_CHEST": _rules.CHEST_CENTI_PER_CHEST,
            "CHEST_CENTI_PER_POINT": _rules.CHEST_CENTI_PER_POINT,
        })
        patched.setdefault("pet_detail", {}).update({
            "CHEST_CENTI_PER_CHEST": _rules.CHEST_CENTI_PER_CHEST,
            "CHEST_CENTI_PER_POINT": _rules.CHEST_CENTI_PER_POINT,
        })

    mutation_keys = ("mutation_base_chance", "mutation_care_pp")
    if any(key in kv for key in mutation_keys):
        snap_m = _rules.configure_mutation(
            base_chance=kv.get("mutation_base_chance"),
            care_pp=kv.get("mutation_care_pp"))
        if "mutation_base_chance" in kv:
            applied["mutation_base_chance"] = snap_m["base_chance"]
        if "mutation_care_pp" in kv:
            applied["mutation_care_pp"] = snap_m["care_pp"]
        # 孵化室与灵宠阁都可能按值拷走基础概率，统一贴一遍。
        for module_name in ("incubation_service", "incubation_room",
                            "pet_detail"):
            patched.setdefault(module_name, {}).update({
                "MUTATION_BASE_CHANCE": dict(_rules.MUTATION_BASE_CHANCE),
                "MUTATION_CARE_PP": float(_rules.MUTATION_CARE_PP),
            })

    # 孵化室界面按值导入了这些常量，文案与规则块要用最新值，统一贴一遍。
    _room_mirror = {}
    for name in ("CARE_EVENT_TIMEOUT_MINUTES", "CORRUPT_RATIO",
                 "NEST_WEAR_RANGES", "NEST_REPAIR_BONUS_CAP",
                 "NEST_REPAIR_DURABILITY_THRESHOLD",
                 "NEST_SHOP_PRICE_DIAMONDS",
                 "NEST_FIXTURE_REPAIR_LIMIT", "NEST_BASE_DURABILITY",
                 "NEST_REPAIR_ITEMS_PER_REPAIR", "EGG_NEST_BANDS",
                 "HATCH_SPEED_CAP", "ROOM_MAX_LEVEL", "POD_TIERS",
                 "POD_QUEUE_CAPACITY", "EGG_BREAK_FRAGMENT_RATIO",
                 "EGG_BREAK_LIQUID_RANGES", "GOLD_EGG_MIN_ROOM_LEVEL"):
        if hasattr(inc, name):
            _room_mirror[name] = getattr(inc, name)
    if _room_mirror:
        patched.setdefault("incubation_room", {}).update(_room_mirror)

    _patch_dependents(patched)

    # 时享倍率 / 卡夹上限 / 宝匣点数都写在天赋帮助文案里，改完要重写一遍。
    # 必须放在 _patch_dependents 之后：刷新函数读的是 pet_detail 自己的副本名。
    if any(key in kv for key in tcard_keys + chest_keys):
        import sys as _sys
        detail = _sys.modules.get("pet_detail")
        if detail is not None and hasattr(detail, "refresh_talent_help_copy"):
            try:
                detail.refresh_talent_help_copy()
            except Exception:
                pass
    # 品质/星级/照料/孵化/修理/幸运的说明写的是派生数字，任何一批改完都重算一次。
    if any(key in kv for key in QUALITY_COPY_KEYS):
        import sys as _sys
        detail = _sys.modules.get("pet_detail")
        if detail is not None and hasattr(detail, "refresh_quality_copy"):
            try:
                detail.refresh_quality_copy()
            except Exception:
                pass

    for key, entry in eggs.items():
        meta = inc.EGG_TYPES.get(key)
        if not meta:
            continue
        for field in EGG_FIELDS:
            if field in entry:
                meta[field] = entry[field]
        if entry.get("name"):
            meta["name"] = entry["name"]
        applied.setdefault("eggs", []).append(key)

    return applied


__all__ = ["CACHE_TTL_SECONDS", "CONFIG_GROUP", "KV_META", "EGG_KEYS",
           "EGG_FIELDS", "load", "clear_cache", "get_int", "get_float",
           "default_snapshot", "apply_to_incubation"]




