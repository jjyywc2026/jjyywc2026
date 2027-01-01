"""孵化室领域层：房间等级、单仓升级、蛋种与四状态。

状态口径：
- selected 是槽位选中态，不覆盖占用状态；卡片会显示“已选中 · 空仓”等组合文案。
- empty    已解锁但没有蛋。
- incubating 孵化中，按 finish_at 实时判定。
- complete   到点可收，收蛋后回到 empty。
- locked   房间等级尚未解锁的槽位，不属于四状态的“空”。
"""

from __future__ import annotations

import copy
import hashlib
import math
import random
import time
import uuid
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from .db_shim import build_inbound_log_statement
from .meet_grove_rules import (
    DEATH_DROP_CHANCE,
    DEATH_DROP_ITEM_NAME,
    DEATH_DROP_QUANTITY,
    LOST_FEED_DROP_QUANTITY,
    MEET_GROVE_LIMIT,
    OUTCOME_DEAD,
    OUTCOME_LOST,
    hours_text,
    in_meet_grove,
    outcome_roll,
    pending_zodiac,
    risk_snapshot,
    select_meet_grove,
)
from .pet_rules import (
    PET_NAMES,
    care_base_cap,
    fate_level,
    incubation_modifiers,
    mutation_chance,
    next_default_pet_name,
)
from .pet_service import PetService
from .pet_preview import roll_for_egg
from .pet_feeding import (AFFINITY_MAX, BOND_ITEMS, GROVE_BOND_ITEM, ITEMS,
                         RAPPORT_MAX, UNIVERSAL_FEED_NAME, bond_reward_pct,
                         feed_result, item_names_for)

ROOM_MAX_LEVEL = 100
SLOT_UNLOCK_LEVELS = {1: 1, 2: 10, 3: 50}
# 开槽礼：每多开一仓发 1 枚蛋 + 2 晶钻。第 1 仓属于初始槽，不算开槽。
SLOT_UNLOCK_GIFTS = {
    2: {"level": 10, "egg_key": "normal", "egg_name": "普通蛋", "diamonds": 2},
    3: {"level": 50, "egg_key": "silver", "egg_name": "银纹蛋", "diamonds": 2},
}

# 孵化总速度封顶：房间 + 本槽仓体 + 灵兽孵化加成。
# 120% 让 7 天蛋在满配下进入 72 小时以内，同时给 12 兽的 +70% 留出有效空间。
HATCH_SPEED_CAP = 120.0
# 破壳后的领取保护期：每仓只留这一颗蛋，超时未领自动进入觅宠境。
INCUBATION_CLAIM_GRACE_MINUTES = 10
# 金纹蛋（7 天蛋）必须等第 3 仓解锁后再放，避免前期把唯一槽位锁死。
GOLD_EGG_MIN_ROOM_LEVEL = 50

# 进孵化室要读的六份数据。抽成常量是为了让"预热"和"实际读取"用同一份 SQL 文本：
# 云端每个往返约 200ms，六条排队就是 1.2 秒；合并成一次请求只剩一个往返。
SQL_ROOM_SLOTS = (
    "SELECT r.room_level, r.fragments, r.selected_slot, r.starter_granted, r.created_at, "
    "r.care_date, r.care_used, r.care_kit_granted, r.last_production_at, "
    "s.slot, s.pod_tier, s.egg_item_id, s.egg_uid, s.egg_serial, "
    "s.started_at, s.finish_at, s.obtained_at, s.care_count, "
    "s.care_day, s.care_today, s.care_event_date, s.care_event_count, "
    "s.care_state, s.care_state_started, s.care_state_until, "
    "s.egg_quality, s.zodiac, s.care_event_total, s.last_care_event_at, "
    "r.egg_liquid, r.slot_gift_2_granted, r.slot_gift_3_granted "
    "FROM incubation_rooms r LEFT JOIN incubation_slots s "
    "ON s.user_id = r.user_id WHERE r.user_id = ? ORDER BY s.slot"
)

SQL_ITEMS_BY_CATEGORY = "SELECT id, name FROM items WHERE category = ?"

SQL_EGG_INVENTORY = (
    "SELECT i.id, i.name, i.quality, ui.quantity FROM user_items ui "
    "JOIN items i ON i.id = ui.item_id "
    "WHERE ui.user_id = ? AND i.category = ? AND ui.quantity > 0"
)

SQL_CARE_INVENTORY = (
    "SELECT i.id, i.name, ui.quantity FROM user_items ui "
    "JOIN items i ON i.id = ui.item_id "
    "WHERE ui.user_id = ? AND i.category = ? AND ui.quantity > 0"
)

SQL_EGG_STOCK = (
    "SELECT egg_uid, item_id, egg_key, serial, quality, zodiac, created_at, obtained_at, "
    "care_count, care_event_count, last_care_event_at "
    "FROM incubation_egg_stock WHERE user_id = ? ORDER BY serial"
)

SQL_EGG_LOGS = (
    "SELECT egg_uid, egg_key, quality, zodiac, serial, produced_at "
    "FROM incubation_egg_logs WHERE user_id = ? "
    "ORDER BY produced_at DESC, serial DESC LIMIT ?"
)

# 编号按“蛋种 + 领取日期”分组：同一品质、同一天从 01 开始，跨天重新计数。
# 高水位必须把蛋的五个位置一起算：蛋篮、在孵、等待队列、破壳待领、历史记录。
# 只看蛋篮会让蛋全部收走后又从 01 重新发号，同一天的历史记录就会重号。
SQL_EGG_SERIAL_MAX = (
    "SELECT egg_key, egg_day, MAX(serial) FROM ("
    "SELECT egg_key, COALESCE(substr(obtained_at, 1, 10), "
    "substr(created_at, 1, 10)) AS egg_day, serial "
    "FROM incubation_egg_stock WHERE user_id = ? "
    "UNION ALL SELECT egg_quality, COALESCE(substr(obtained_at, 1, 10), "
    "substr(started_at, 1, 10)), egg_serial "
    "FROM incubation_slots WHERE user_id = ? AND egg_serial IS NOT NULL "
    "UNION ALL SELECT egg_key, COALESCE(substr(obtained_at, 1, 10), "
    "substr(created_at, 1, 10)), serial "
    "FROM incubation_queue WHERE user_id = ? "
    "UNION ALL SELECT egg_key, COALESCE(substr(obtained_at, 1, 10), "
    "substr(created_at, 1, 10)), serial "
    "FROM incubation_pending WHERE user_id = ? "
    "UNION ALL SELECT egg_key, substr(produced_at, 1, 10), serial "
    "FROM incubation_egg_logs WHERE user_id = ?"
    ") AS all_eggs GROUP BY egg_key, egg_day"
)

# 一次页面加载的只读快照。
# 注意：_advance 和 load 对房间/槽位的列顺序要求不同，必须保留两份投影；
# 放在同一个 pipeline 里仍然只有一个 HTTP 往返。
SQL_ROOM_ADVANCE = (
    "SELECT room_level, last_production_at, nest_durability, "
    "nest_fixture_lifesource_owned, nest_fixture_lifesource_durability, "
    "nest_fixture_eggdraw_owned, nest_fixture_eggdraw_durability, "
    "nest_fixture_cleansand_owned, nest_fixture_cleansand_durability, "
    "nest_fixture_bell_owned, nest_fixture_bell_durability, "
    "nest_repair_pause_started_at, nest_repair_pause_until, "
    "nest_fixture_lifesource_repair_started_at, "
    "nest_fixture_lifesource_repair_until, nest_fixture_lifesource_repair_target, "
    "nest_fixture_eggdraw_repair_started_at, "
    "nest_fixture_eggdraw_repair_until, nest_fixture_eggdraw_repair_target, "
    "nest_fixture_cleansand_repair_started_at, "
    "nest_fixture_cleansand_repair_until, nest_fixture_cleansand_repair_target, "
    "nest_fixture_bell_repair_started_at, "
    "nest_fixture_bell_repair_until, nest_fixture_bell_repair_target "
    "FROM incubation_rooms WHERE user_id = ?"
)

SQL_SLOTS_ADVANCE = (
    "SELECT slot, pod_tier, egg_item_id, egg_uid, egg_serial, started_at, finish_at, "
    "obtained_at, care_count, care_event_count, egg_quality, zodiac, last_care_event_at "
    "FROM incubation_slots WHERE user_id = ? ORDER BY slot"
)

SQL_ROOM_FULL = (
    "SELECT room_level, fragments, selected_slot, starter_granted, care_kit_granted, "
    "last_production_at, nest_durability, "
    "nest_fixture_lifesource_owned, nest_fixture_lifesource_durability, "
    "nest_fixture_eggdraw_owned, nest_fixture_eggdraw_durability, "
    "nest_fixture_cleansand_owned, nest_fixture_cleansand_durability, "
    "nest_fixture_bell_owned, nest_fixture_bell_durability, "
    "nest_fixture_lifesource_repairs, nest_fixture_eggdraw_repairs, "
    "nest_fixture_cleansand_repairs, nest_fixture_bell_repairs, "
    "nest_fixture_lifesource_refined, nest_fixture_eggdraw_refined, "
    "nest_fixture_cleansand_refined, nest_fixture_bell_refined, "
    "nest_repair_pause_started_at, nest_repair_pause_until, "
    "nest_fixture_lifesource_repair_started_at, "
    "nest_fixture_lifesource_repair_until, nest_fixture_lifesource_repair_target, "
    "nest_fixture_eggdraw_repair_started_at, "
    "nest_fixture_eggdraw_repair_until, nest_fixture_eggdraw_repair_target, "
    "nest_fixture_cleansand_repair_started_at, "
    "nest_fixture_cleansand_repair_until, nest_fixture_cleansand_repair_target, "
    "nest_fixture_bell_repair_started_at, "
    "nest_fixture_bell_repair_until, nest_fixture_bell_repair_target, "
    "egg_liquid, slot_gift_2_granted, slot_gift_3_granted "
    "FROM incubation_rooms WHERE user_id = ?"
)

SQL_SLOTS_FULL = (
    "SELECT slot, pod_tier, egg_item_id, egg_uid, egg_serial, started_at, finish_at, "
    "obtained_at, care_count, care_day, care_today, care_event_date, care_event_count, "
    "care_state, care_state_started, care_state_until, egg_quality, zodiac, "
    "care_event_total, last_care_event_at "
    "FROM incubation_slots WHERE user_id = ? ORDER BY slot"
)

SQL_QUEUE_FULL = (
    "SELECT pod_slot, position, egg_uid, item_id, egg_key, serial, quality, zodiac, "
    "obtained_at, care_count, care_event_count, last_care_event_at, created_at "
    "FROM incubation_queue WHERE user_id = ? ORDER BY pod_slot, position"
)

SQL_PENDING_FULL = (
    "SELECT id, egg_uid, item_id, egg_key, serial, quality, zodiac, source_slot, "
    "obtained_at, completed_at, spoil_started_at, care_count, care_event_count, "
    "last_care_event_at, grove_only, intimacy, mood, irritation "
    "FROM incubation_pending WHERE user_id = ? ORDER BY completed_at"
)

# 死亡掉落只落浮岛，不直接进 user_items；cursor 拾取时才入账。
SQL_MEET_DROPS = (
    "SELECT d.id, d.drop_uid, d.egg_uid, d.pet_name, d.zodiac, d.item_id, "
    "d.quantity, d.created_at, i.name "
    "FROM meet_grove_drops d JOIN items i ON i.id = d.item_id "
    "WHERE d.user_id = ? AND d.collected_at IS NULL ORDER BY d.id"
)

SQL_ITEMS_ALL = (
    # 灵宠材料可能分两处存：旧 user_items 和 v24 的 pet_item_stock。
    # 喂养/图鉴数量必须显示两处之和；否则暖巢发的灵犀铃会显示 0。
    "SELECT i.category, i.id, i.name, i.quality, "
    "  COALESCE(ui.quantity, 0) + COALESCE(ps.quantity, 0) "
    "FROM items i LEFT JOIN user_items ui "
    "  ON ui.item_id = i.id AND ui.user_id = ? "
    "LEFT JOIN ("
    "  SELECT item_id, SUM(quantity) AS quantity FROM pet_item_stock "
    "  WHERE user_id = ? GROUP BY item_id"
    ") ps ON ps.item_id = i.id "
    "WHERE i.category IN ('孵化蛋', '孵化道具', '巢具道具', '灵宠道具') "
    "ORDER BY i.category, i.id"
)

SQL_PETS_EQUIPPED = (
    "SELECT id, zodiac, quality, star, level, mutation, equipped, "
    "COALESCE(insignia, '') FROM pets WHERE user_id = ? AND equipped = 1"
)

SQL_TALENTS_EQUIPPED = (
    "SELECT t.pet_id, t.slot_index, t.talent_type, t.roll_pct, t.value_locked "
    "FROM pet_talent_slots t JOIN pets p ON p.id = t.pet_id "
    "WHERE p.user_id = ? AND p.equipped = 1 "
    "ORDER BY t.pet_id, t.slot_index"
)

SQL_ACTIVE_CARE_EVENTS = (
    "SELECT egg_uid, event_type, required_item_id, created_at, location "
    "FROM care_events WHERE user_id = ? AND status = 'active'"
)


def room_first_screen_queries(user_id):
    """进孵化室要读的六份数据，凑成一次云端往返。

    主界面预热和进房时的预取都走这里，保证两边参数一模一样。
    """
    return [
        (SQL_ROOM_SLOTS, [user_id]),
        (SQL_ITEMS_BY_CATEGORY, ["孵化蛋"]),
        (SQL_ITEMS_BY_CATEGORY, ["孵化道具"]),
        (SQL_EGG_INVENTORY, [user_id, "孵化蛋"]),
        (SQL_CARE_INVENTORY, [user_id, "孵化道具"]),
        (SQL_EGG_STOCK, [user_id]),
    ]


def room_snapshot_queries(user_id):
    """快速加载要的十份事实，顺序与 _read_snapshot 的键一一对应。

    只保留 full 投影：_advance 需要的 room_advance / slots_advance 都能从
    full 行按固定下标内存拼出来，没必要为同一张表再查一遍。主界面预热
    也用这份列表，点进孵化室时整批命中，页面不用再等云端。
    """
    uid = [user_id]
    return [
        (SQL_ROOM_FULL, uid),
        (SQL_SLOTS_FULL, uid),
        (SQL_QUEUE_FULL, uid),
        (SQL_EGG_STOCK, uid),
        (SQL_PENDING_FULL, uid),
        (SQL_MEET_DROPS, uid),
        (SQL_ITEMS_ALL, [user_id, user_id]),
        (SQL_PETS_EQUIPPED, uid),
        (SQL_TALENTS_EQUIPPED, uid),
        (SQL_ACTIVE_CARE_EVENTS, uid),
    ]


def _room_advance_from_full(row):
    """把 room_full 行按 SQL_ROOM_ADVANCE 的列序重排，纯下标搬运。"""
    return (
        row[0], row[5], row[6],
        row[7], row[8], row[9], row[10], row[11], row[12], row[13], row[14],
        row[23], row[24],
        row[25], row[26], row[27],
        row[28], row[29], row[30],
        row[31], row[32], row[33],
        row[34], row[35], row[36],
    )


def _slots_advance_from_full(rows):
    """把 slots_full 行按 SQL_SLOTS_ADVANCE 的列序重排。"""
    return [(
        row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7],
        row[8], row[12], row[16], row[17], row[19],
    ) for row in rows]

# 连续 1–100 级的分段锚点。
# 旧版这里还有一份 ``ROOM_TIERS``（写死 upgrade_cost=378/1720/3000 的锚点副本），
# 它没有任何外部引用，且和后台可配的锚点/房价两套数据会漂移，已删除；
# 需要连续等级的属性请统一走 ``room_config(level)``。
ROOM_LEVEL_ANCHORS = {
    1: dict(level=1, unlocked=1, speed=2.0, shards=5.0, skin="初始温室"),
    10: dict(level=10, unlocked=2, speed=10.0, shards=20.0, skin="银纹温室"),
    30: dict(level=30, unlocked=2, speed=20.0, shards=40.0, skin="银纹温室"),
    50: dict(level=50, unlocked=3, speed=32.0, shards=65.0, skin="霜光温室"),
    75: dict(level=75, unlocked=3, speed=48.0, shards=95.0, skin="霜光温室"),
    100: dict(level=100, unlocked=3, speed=65.0, shards=130.0, skin="星辉温室"),
}

# 房间每级升级的「基础碎片」，按等级段给出；实际价格再乘
# ``UPGRADE_COST_MULTIPLIER``。后台可改，改的是每级单价。
ROOM_COST_BASES = {"lt10": 28, "lt30": 28, "lt50": 29, "ge50": 40}


def _round1(value: float) -> float:
    """正数按四舍五入保留一位，避免 Lv.37 碎片被 banker's rounding 吃掉 0.1。"""
    return int(float(value) * 10 + 0.5) / 10.0


def clamp_room_level(level) -> int:
    try:
        value = int(level)
    except (TypeError, ValueError):
        value = 1
    return max(1, min(ROOM_MAX_LEVEL, value))


def room_next_level(level) -> Optional[int]:
    value = clamp_room_level(level)
    return value + 1 if value < ROOM_MAX_LEVEL else None


# 升级里程碑 = 槽位解锁等级 + 等级上限。由锚点推导，后台改锚点后自动跟着变，
# 不再写死 10/50/100。
def slot_unlock_milestones() -> List[int]:
    marks: List[int] = []
    prev = 0
    for level in sorted(ROOM_LEVEL_ANCHORS):
        unlocked = int(ROOM_LEVEL_ANCHORS[level].get("unlocked") or 1)
        if unlocked > prev:
            marks.append(int(level))
            prev = unlocked
    if ROOM_MAX_LEVEL not in marks:
        marks.append(int(ROOM_MAX_LEVEL))
    return marks


def room_next_milestone(level) -> Optional[int]:
    value = clamp_room_level(level)
    for anchor in slot_unlock_milestones():
        if value < anchor:
            return anchor
    return None


def room_level_cost(level) -> int:
    """从当前级升到下一级需要的碎片。

    基础三段：1→10 = 252，10→50 = 1,140，50→100 = 2,000；
    乘以 1.5 后：1→10 = 378，10→50 = 1,720，50→100 = 3,000，
    1→100 合计 5,098。

    四段基础碎片由 ``ROOM_COST_BASES`` 给出，后台可改（改的是每级的单价，
    不是整段总价），所以这里只按等级取对应段。
    """
    value = clamp_room_level(level)
    if value >= ROOM_MAX_LEVEL:
        return 0
    if value < 10:
        base = ROOM_COST_BASES["lt10"]
    elif value < 30:
        base = ROOM_COST_BASES["lt30"]
    elif value < 50:
        base = ROOM_COST_BASES["lt50"]
    else:
        base = ROOM_COST_BASES["ge50"]
    return int(round(base * UPGRADE_COST_MULTIPLIER))


def room_total_cost(level, target) -> int:
    """从 level 升到 target（不含 target 之后）的总碎片。"""
    start = clamp_room_level(level)
    end = clamp_room_level(target)
    if end <= start:
        return 0
    return sum(room_level_cost(current) for current in range(start, end))


def room_config(level) -> dict:
    """连续等级配置：锚点之间线性插值，槽位/皮肤按低于当前级的最近锚点。"""
    value = clamp_room_level(level)
    lower_level = max(key for key in ROOM_LEVEL_ANCHORS if key <= value)
    upper_level = min(key for key in ROOM_LEVEL_ANCHORS if key >= value)
    lower = ROOM_LEVEL_ANCHORS[lower_level]
    upper = ROOM_LEVEL_ANCHORS[upper_level]
    if upper_level == lower_level:
        ratio = 0.0
    else:
        ratio = (value - lower_level) / float(upper_level - lower_level)
    speed = _round1(lower["speed"] + (upper["speed"] - lower["speed"]) * ratio)
    shards = _round1(lower["shards"] + (upper["shards"] - lower["shards"]) * ratio)
    milestone = room_next_milestone(value)
    next_level = room_next_level(value)
    return dict(
        level=value,
        unlocked=int(lower["unlocked"]),
        speed=speed,
        shards=shards,
        skin=str(lower["skin"]),
        max_level=ROOM_MAX_LEVEL,
        level_ratio=value / float(ROOM_MAX_LEVEL),
        stars=value >= ROOM_MAX_LEVEL,
        next_level=next_level,
        next_milestone=milestone,
        upgrade_cost=room_level_cost(value),
        milestone_level=milestone,
        milestone_cost=room_total_cost(value, milestone) if milestone else 0,
    )


def room_visual_signature(level):
    """只有皮肤、槽位数量或星辉背景变化时才需要重建整张场景。"""
    cfg = room_config(level)
    return cfg["skin"], cfg["unlocked"], cfg["stars"]


POD_TIERS = {
    1: dict(tier=1, key="teal", label="普通仓", short="仓 1/3", speed=0,
            accepts=("normal",), next_tier=2, upgrade_cost=480,
            shard_bonus={}, accent=(92, 224, 240), glow=(92, 224, 240)),
    2: dict(tier=2, key="silver", label="银辉仓", short="仓 2/3", speed=10,
            accepts=("normal", "silver"), next_tier=3, upgrade_cost=1170,
            shard_bonus={"silver": 5.0},
            accent=(176, 212, 246), glow=(176, 212, 246)),
    3: dict(tier=3, key="gold", label="金辉仓", short="仓 3/3", speed=20,
            accepts=("normal", "silver", "gold"), next_tier=None, upgrade_cost=0,
            shard_bonus={"silver": 5.0, "gold": 10.0},
            accent=(255, 204, 132), glow=(255, 196, 112)),
}


# 等待队列容量跟随仓体等级：普通仓 1、银辉仓 3、金辉仓 5。
# 这里只限制“等待位”，在孵的那一枚仍独立占 1 个仓。
POD_QUEUE_CAPACITY = {1: 1, 2: 3, 3: 5}


def pod_queue_capacity(pod_tier) -> int:
    """返回该仓体等级可容纳的等待队列数量；未知等级按普通仓处理。"""
    try:
        tier = int(pod_tier)
    except (TypeError, ValueError):
        tier = 1
    return int(POD_QUEUE_CAPACITY.get(tier, POD_QUEUE_CAPACITY[1]))


def pod_shard_bonus(pod_tier, egg_key) -> float:
    """仓体对特定蛋种的收蛋碎片加成（百分点）。"""
    pod = POD_TIERS.get(int(pod_tier), POD_TIERS[1])
    return float(pod.get("shard_bonus", {}).get(egg_key, 0.0))

EGG_TYPES = {
    "normal": dict(key="normal", name="普通蛋", quality="normal", minutes=1440,
                   shards=24, tier_required=1, extra_beans=2,
                   diamond_chance=0.0, return_egg_chance=0.01, exp=10,
                   item_id=1009, accent=(236, 219, 186), color=(230, 214, 186)),
    "silver": dict(key="silver", name="银纹蛋", quality="silver", minutes=4320,
                   shards=72, tier_required=2, extra_beans=4,
                   diamond_chance=0.04, return_egg_chance=0.02, exp=20,
                   item_id=1010, accent=(176, 212, 246), color=(176, 212, 246)),
    "gold": dict(key="gold", name="金纹蛋", quality="gold", minutes=10080,
                 shards=168, tier_required=3, extra_beans=8,
                 diamond_chance=0.08, return_egg_chance=0.04, exp=40,
                 item_id=1011, accent=(255, 204, 132), color=(255, 204, 132)),
}

# 未破壳的蛋不预存生肖：0 是“未定”，只在收蛋破壳时随机 1–12。
EGG_ZODIAC_UNKNOWN = 0

# 测试期计时倍率：1 游戏日压缩成 288 真实秒（4 分 48 秒）。
# 只由孵化室 build_page 显式开启；单元测试默认 1.0，避免改变正式数值断言。
FAST_TEST_TIME_SCALE = 1.0 / 300.0
# 正式环境普通蛋最少孵 60 秒；测试期放开这个地板，避免短时间轴被 60 秒卡住。
FAST_TEST_HATCH_FLOOR_SECONDS = 10

# 收蛋的额外奖励：学豆必得；晶钻碎片与“返高品质蛋”按蛋种概率掉落。
# 返蛋命中后升一档：普通→银纹、银纹→金纹；金纹已是最高档，命中仍返金纹。
RETURN_EGG_UPGRADE = {"normal": "silver", "silver": "gold", "gold": "gold"}
# 晶钻碎片 10 片合 1 颗晶钻，因此单次只掉 1 片，避免孵化室绕过晶钻商城。
DIAMOND_SHARD_ITEM_ID = 1004
SCORE_TYPE_ID = 8
SCORE_NAME_ID = 22
EXTRA_SOURCE = "孵化室收蛋"

# 新手只给 100 碎片，避免直接跳到 Lv.44；首登仍送 2 枚普通蛋。
STARTER_FRAGMENTS = 100
STARTER_EGGS = 2
_SCHEMA_READY = set()
_SCHEMA_VERSION = 15

# ------------------------------------------------------------ 后台配置热更
# 后台改云端 ``pet_game_config`` / ``pet_egg_type_config``，游戏侧在这里读回
# 并贴回下方模块常量。表不存在、键缺失、值越界一律保持代码默认值。
_CONFIG_STAMP: Dict[int, float] = {}


def sync_slot_unlock_from_anchors() -> None:
    """按锚点的 ``unlocked`` 重算槽位解锁等级与开槽礼等级，保持同一口径。"""
    for slot_no in (1, 2, 3):
        levels = [level for level in sorted(ROOM_LEVEL_ANCHORS)
                  if int(ROOM_LEVEL_ANCHORS[level].get("unlocked") or 1) >= slot_no]
        SLOT_UNLOCK_LEVELS[slot_no] = int(levels[0]) if levels else 1
    for slot_no, plan in SLOT_UNLOCK_GIFTS.items():
        plan["level"] = int(SLOT_UNLOCK_LEVELS.get(slot_no, plan["level"]))


def apply_game_config(db, force: bool = False) -> Dict:
    """读后台配置并贴回模块常量；返回本次实际生效的项。"""
    from . import pet_config
    stamp = _CONFIG_STAMP.get(id(db))
    now = time.monotonic()
    if (stamp is not None and not force
            and now - stamp < pet_config.CACHE_TTL_SECONDS):
        return {}
    _CONFIG_STAMP[id(db)] = now
    try:
        applied = pet_config.apply_to_incubation(db, force=force)
    except Exception:
        return {}
    sync_slot_unlock_from_anchors()
    return applied

# 升级难度整体上调 50%：房间每级与仓体跃迁都按这个倍率计价，
# 只改这一处，避免升级价格散落在 UI 和测试里各写一套。
UPGRADE_COST_MULTIPLIER = 1.5

# 腐败时限：破壳待领从破壳时开始 30 天；蛋篮/队列/正在孵化不腐烂。
SPOIL_DAYS = {"normal": 30, "silver": 30, "gold": 30}
# 腐壳残值：正常收蛋碎片的 50%–70%，只给碎片，不再给正常额外奖励。
CORRUPT_RATIO = (0.5, 0.7)


def spoil_days(egg_key) -> int:
    """所有蛋种从破壳完成时起统一 30 天腐烂；未知蛋种同样按 30 天处理。"""
    return int(SPOIL_DAYS.get(str(egg_key), SPOIL_DAYS["normal"]))


def spoil_seconds(egg_key) -> int:
    return spoil_days(egg_key) * 24 * 3600


def normal_collect_shards(egg_key, room_shards=0.0, pod_bonus=0.0) -> int:
    """正常收蛋碎片，含房间与仓体加成，不含学豆/晶钻/返蛋。"""
    meta = EGG_TYPES.get(str(egg_key))
    if not meta:
        return 0
    bonus = float(room_shards) + float(pod_bonus)
    return int(round(int(meta["shards"]) * (1.0 + bonus / 100.0)))


def corrupt_shards(normal_shards, rng=None) -> int:
    """腐壳残值：正常碎片的 50%–70%，随机取整，永远低于正常收蛋。"""
    normal = max(0, int(normal_shards))
    low_pct = int(round(CORRUPT_RATIO[0] * 100))
    high_pct = int(round(CORRUPT_RATIO[1] * 100))
    low = max(1, (normal * low_pct + 99) // 100)
    high = max(low, normal * high_pct // 100)
    rng = rng or random
    return int(rng.randint(low, high))


# 蛋篮里主动破碎一枚蛋：不给灵宠，只把蛋壳与蛋液拆成巢库材料。
# 碎片取该蛋正常收蛋碎片的 50%–85%，永远低于完整孵化收蛋；
# 蛋液是独立资源，按品质给出 1–3 / 3–5 / 6–9，数量同样逐枚随机。
EGG_BREAK_FRAGMENT_RATIO = (0.50, 0.85)
EGG_BREAK_LIQUID_RANGES = {
    "normal": (1, 3),
    "silver": (3, 5),
    "gold": (6, 9),
}


def egg_break_reward_range(egg_key, room_shards=0.0) -> Tuple[int, int, int, int]:
    """返回破碎一枚蛋的 (碎片下限, 碎片上限, 蛋液下限, 蛋液上限)。

    只做纯计算，不查库；面板确认窗与服务层结算共用同一口径，
    避免界面写一个区间、落库又按另一套数值随机。
    """
    key = str(egg_key or "normal")
    base = normal_collect_shards(key, room_shards)
    if base <= 0:
        return 0, 0, 0, 0
    low_ratio, high_ratio = EGG_BREAK_FRAGMENT_RATIO
    low = max(1, int(math.ceil(base * low_ratio)))
    high = max(low, int(math.floor(base * high_ratio)))
    liquid_low, liquid_high = EGG_BREAK_LIQUID_RANGES.get(
        key, EGG_BREAK_LIQUID_RANGES["normal"])
    return low, high, int(liquid_low), int(liquid_high)


# 照料：每次缩短当前剩余孵化时间的 1%–4%（不是基础时长）；
# 经基础照料＋亲和加成后最高放大 2.5 倍。
CARE_TIME_RATIO = (0.01, 0.04)
# 亲和/基础照料合计最多把单次效果放大到 2.5 倍，避免满编后一次削掉过多。
# 与 pet_rules.CARE_BONUS_CAP 保持一致。12 只满配理论上限约 119.6%，
# 收到 1.20 后不再出现永远打不到的 150% 死配置。
CARE_TIME_BONUS_CAP = 1.20

# 照料券：每颗蛋按品质/本命给固定券数，券按孵化进度解锁，不靠进房随机。
# 券上事件类型在生成时按 (用户ID, 蛋编号, 券序号) 稳定锁定；退出重进、
# 换端登录都不变，不能靠反复重开刷类型。
# 事件仍 10 分钟内处理；超时只结束本次事件，券退回，类型不变。
CARE_EVENT_TIMEOUT_MINUTES = 10
CARE_EVENT_COOLDOWN_RATIO = 0.0  # 券制不再用 30% 冷却，保留常量给旧导入兼容
CARE_EVENT_ABANDON_GAP_MINUTES = 0  # 券制不再用放弃后的防连刷间隔
CARE_EVENT_CHANCE = 0.0  # 券制不再按进房概率判定
# 旧的按仓每日上限，仅为兼容已有导入保留；新逻辑不再使用。
CARE_EVENT_DAILY_CAPS = {1: 1, 2: 2, 3: 3}
CARE_ITEM_RESTOCK_COST = 0  # 照料道具改为商城购买，孵化室不再用碎片补给
CARE_KIT_GRANT = 1

# 八个照料道具：四类事件，每类两种可选。图片全部来自已绘制素材。
CARE_ITEMS = {
    "cold_stone": dict(key="cold_stone", name="冷石", quality="普通", value=18,
                       category="heat", description="低温的河卵石，压住舱内过热，化解热状态。"),
    "warm_stone": dict(key="warm_stone", name="暖石", quality="普通", value=18,
                       category="cold", description="保温的火山石，放在蛋旁缓慢放热，化解冷状态。"),
    "heat_pack": dict(key="heat_pack", name="热包", quality="普通", value=18,
                      category="cold", description="一次性发热包，裹住发凉的蛋壳，化解冷状态。"),
    "ice_cube": dict(key="ice_cube", name="冰块", quality="普通", value=18,
                     category="heat", description="恒温冰砖，压住舱内过热，化解热状态。"),
    "hand_turn": dict(key="hand_turn", name="手工翻蛋", quality="高级", value=24,
                      category="turn", description="不用工具的翻蛋手法，把偏移的蛋轻轻翻回正面。"),
    "egg_turner": dict(key="egg_turner", name="翻蛋夹", quality="高级", value=24,
                       category="turn", description="柔软的翻蛋夹，把偏移的蛋轻轻翻回正面。"),
    "music_player": dict(key="music_player", name="音乐播放", quality="稀有", value=32,
                         category="music", description="一段循环播放的摇篮曲，安抚焦躁的蛋。"),
    "music_box": dict(key="music_box", name="八音盒", quality="稀有", value=32,
                      category="music", description="上发条后播放摇篮曲，安抚焦躁的蛋。"),
}

CARE_ITEM_BY_CATEGORY = {
    "cold": ("warm_stone", "heat_pack"),
    "heat": ("ice_cube", "cold_stone"),
    "turn": ("egg_turner", "hand_turn"),
    "music": ("music_box", "music_player"),
}

CARE_STATES = {
    "cold": dict(key="cold", name="冷", title="舱温过低", item_key="warm_stone",
                 item_name="暖石", item_keys=("warm_stone", "heat_pack"),
                 accent=(124, 206, 255), icon="snow",
                 hint="蛋壳发凉、表面结霜，需要暖石或热包缓慢回温。",
                 action="放入暖石/热包"),
    "heat": dict(key="heat", name="热", title="舱温过高", item_key="ice_cube",
                 item_name="冰块", item_keys=("ice_cube", "cold_stone"),
                 accent=(255, 154, 96), icon="heat",
                 hint="蛋壳发烫、内部躁动，需要冰块或冷石压住温度。",
                 action="放入冰块/冷石"),
    "turn": dict(key="turn", name="翻蛋", title="胎位偏移", item_key="egg_turner",
                 item_name="翻蛋夹", item_keys=("egg_turner", "hand_turn"),
                 accent=(255, 205, 128), icon="turn",
                 hint="蛋身偏向一侧，需要翻蛋夹或手工翻蛋把蛋翻面复位。",
                 action="使用翻蛋夹/手工翻蛋"),
    "music": dict(key="music", name="听音乐", title="情绪焦躁", item_key="music_box",
                  item_name="八音盒", item_keys=("music_box", "music_player"),
                  accent=(196, 160, 255), icon="music",
                  hint="蛋内动静频繁，需要八音盒或音乐播放安抚。",
                  action="播放八音盒/音乐播放"),
}
CARE_STATE_KEYS = tuple(CARE_STATES.keys())


def care_event_limit(pod_tier) -> int:
    """兼容旧 UI：这里没有蛋种信息，默认按普通蛋 1 张券返回。

    新代码请用 ``egg_event_limit(egg_key, ..., care_cap_bonus=...)``，
    不能按仓体等级给银纹/金纹蛋算上限。
    """
    del pod_tier
    return 1


def care_ticket_count(progress, cap) -> int:
    """按孵化进度算已经解锁的照料券总数。

    ``available = min(cap, 1 + floor(progress * cap))``：
    普通蛋开局 1 张；银纹蛋 50% 再 1 张；金纹蛋 33%/66% 各 1 张；
    鼠本命按 25%/20% 继续解锁。进度按当前剩余时间算，照料缩短时间会
    顺带提前解锁下一张，但券总数封顶，不会滚雪球。
    """
    try:
        limit = max(1, int(cap))
    except (TypeError, ValueError):
        limit = 1
    try:
        value = max(0.0, min(1.0, float(progress)))
    except (TypeError, ValueError):
        value = 0.0
    unlocked = 1 + int(math.floor(value * limit + 1e-9))
    return max(1, min(limit, unlocked))


def care_ticket_state_key(user_id, egg_uid, ticket_index) -> str:
    """券的事件类型：按用户、蛋编号、券序号稳定生成，不随后端随机种子变。"""
    seed = f"{int(user_id)}:{str(egg_uid)}:{int(ticket_index)}"
    digest = hashlib.sha1(seed.encode("utf-8")).digest()
    return CARE_STATE_KEYS[int.from_bytes(digest[:4], "big") % len(CARE_STATE_KEYS)]


def egg_event_limit(egg_key, mouse_equipped=False, care_cap_bonus=None) -> int:
    """单颗蛋的照料事件上限：普通 1 / 银 2 / 金 3 + 鼠本命加成。

    ``care_cap_bonus`` 要传 ``incubation_mods["care_cap_bonus"]``，它按
    机敏本命等级给出 +1/+2；旧调用只传 ``mouse_equipped`` 时仍按历史上限
    +2 兜底，避免旧预览脚本直接报错。
    """
    quality = {"normal": "normal", "silver": "silver", "gold": "gold"}.get(
        str(egg_key), "normal")
    base = care_base_cap(quality)
    if care_cap_bonus is None:
        bonus = 2 if mouse_equipped else 0
    else:
        try:
            bonus = max(0, int(care_cap_bonus))
        except (TypeError, ValueError):
            bonus = 0
    return base + bonus


def care_event_cooldown_seconds(remaining_seconds) -> int:
    """旧接口：券制下恒为 0，保留给历史导入和旧测试读取。"""
    try:
        remain = max(0, float(remaining_seconds))
    except (TypeError, ValueError):
        remain = 0.0
    return max(0, int(math.ceil(remain * CARE_EVENT_COOLDOWN_RATIO)))


def care_state_meta(key) -> Optional[Dict]:
    state = CARE_STATES.get(str(key))
    return dict(state) if state else None

# 原 CARE_DAILY_BANDS / CARE_EGG_BANDS 已废弃：新方案不再限制账号每日照料次数，
# 单颗蛋上限也改按蛋品质（pet_rules.CARE_BASE_CAP，后台可配），两张分段表无消费者。


def daily_care_limit(level) -> int:
    """兼容旧 UI：新方案不再限制账号每日照料次数，返回 0。"""
    return 0


def egg_care_cap(level) -> int:
    """兼容旧 UI：按蛋种算，不按房间等级；默认返回普通蛋上限。"""
    return 1


def care_seconds(remaining_seconds, rng=None, care_bonus=0.0) -> int:
    """一次照料减少的孵化时间：当前剩余时长的 1%–4%。

    ``care_bonus`` 是上阵灵宠的基础照料＋亲和天赋合计（0.10 = +10%），
    只放大单次效果，不增加照料次数；最高按 ``CARE_TIME_BONUS_CAP`` 封顶。
    """
    try:
        remaining = int(remaining_seconds or 0)
    except (TypeError, ValueError):
        return 0
    if remaining <= 0:
        return 0
    bonus = max(0.0, min(CARE_TIME_BONUS_CAP, float(care_bonus or 0.0)))
    source = rng if rng is not None else random
    try:
        ratio = float(source.uniform(*CARE_TIME_RATIO))
    except (AttributeError, TypeError, ValueError):
        ratio = random.uniform(*CARE_TIME_RATIO)
    return max(1, int(round(remaining * ratio * (1.0 + bonus))))


# 蛋巢：唯一常规蛋源。1—19 级 12h/容量6；20—49 级 8h/容量9；50—100 级 6h/容量12。
# 品质概率随房间段平滑提升：普通 92/82/68，银纹 8/15/22，金纹 0/3/10。
# 金纹从 20 级开始小概率出现，避免 1 级单仓被 168h 金蛋长期占住。
EGG_NEST_BANDS = (
    (1, 19, 12, 6, 0.08, 0.00),
    (20, 49, 8, 9, 0.15, 0.03),
    (50, 100, 6, 12, 0.22, 0.10),
)

# 蛋巢四宝：四件常驻巢具，不占背包，任何一件缺失都不能产蛋。
# 每产 1 枚四件分别随机磨损；任意一件归零即停产，蛋篮与已产蛋不丢失。
# 区间中值沿用旧固定值 6/12/24，保证长期期望不变，只增加波动。
NEST_BASE_DURABILITY = 100
NEST_WEAR_RANGES = {
    "normal": (4, 8),
    "silver": (9, 15),
    "gold": (18, 30),
}
NEST_WEAR_BY_QUALITY = {
    key: (int(low) + int(high)) // 2
    for key, (low, high) in NEST_WEAR_RANGES.items()
}
NEST_WEAR_PER_EGG = NEST_WEAR_BY_QUALITY["normal"]
# 产蛋品质受“最低耐久”限制：耐久必须达到该品质磨损区间的下限。
# 4–8 只出普通，9–17 可出银纹，18 以上才允许金纹；低于 4 直接停产。
NEST_QUALITY_KEYS = ("normal", "silver", "gold")
NEST_MIN_PRODUCTION_DURABILITY = NEST_WEAR_RANGES["normal"][0]
# 四宝寿命：每件一生最多修理 3 次；次数用尽且耐久跌破产蛋线后判“废弃”。
# 废弃四宝不能再修，只能炼化成晶钻碎片（随机 3–10 片）。
NEST_FIXTURE_REPAIR_LIMIT = 3
NEST_REFINE_ITEM_NAME = "晶钻碎片"
NEST_REFINE_SHARD_RANGE = (3, 10)
# 单件计时修理：每次只消耗 1 个对应辅料，修满该件耐久。
# 基础时长按“满耐久修复”计，实际时长再乘耐久缺口比例和灵宠修理加成。
# 兼容旧配置字段：一次计时修理的目标是把该件耐久修满，而不是只恢复 50。
NEST_REPAIR_RESTORE = NEST_BASE_DURABILITY
NEST_REPAIR_ITEMS_PER_REPAIR = 1
NEST_REPAIR_BASE_MINUTES = {
    "lifesource": 20,
    "eggdraw": 15,
    "cleansand": 10,
    "bell": 25,
}
# 所有修理加成合计最多缩短 65% 修理时间。
# 单宠满配上限约 22.84%，3 只满配约 68.52%；65% 让前三只都基本完整生效，
# 只削掉最后约 3.5 个百分点，避免原 30% 在第二只就开始大幅溢出。
NEST_REPAIR_BONUS_CAP = 0.65
# 测试期只缩短时间轴；修理单独按 1/50 缩短，保证还能看到倒计时。
FAST_REPAIR_TIME_SCALE = 1.0 / 50.0
# 耐久低于这条线才开放修理；50 及以上仍可继续产蛋，不消耗辅料。
NEST_REPAIR_DURABILITY_THRESHOLD = 50
NEST_REPAIR_ITEM_CATEGORY = "巢具道具"

NEST_REPAIR_ITEMS = {
    "lifesource": dict(key="lifesource", name="灵石粉", quality="稀有", value=50,
                       description="灵气石专用修补粉，每次修理消耗 1 个，修满该件耐久。",
                       image_id="repair_lifesource", accent=(126, 214, 206)),
    "eggdraw": dict(key="eggdraw", name="灵草肥", quality="稀有", value=50,
                    description="引蛋草专用草肥，每次修理消耗 1 个，修满该件耐久。",
                    image_id="repair_eggdraw", accent=(168, 220, 132)),
    "cleansand": dict(key="cleansand", name="新巢砂", quality="稀有", value=50,
                      description="护巢砂专用新砂，每次修理消耗 1 个，修满该件耐久。",
                      image_id="repair_cleansand", accent=(238, 206, 132)),
    "bell": dict(key="bell", name="铃芯", quality="稀有", value=50,
                 description="守巢铃专用铃芯，每次修理消耗 1 个，修满该件耐久。",
                 image_id="repair_bell", accent=(238, 168, 126)),
}

NEST_FIXTURES = (
    dict(key="lifesource", name="灵气石", short="灵", accent=(126, 214, 206),
         desc="温养蛋气的青灰灵石，四宝之首。"),
    dict(key="eggdraw", name="引蛋草", short="引", accent=(168, 220, 132),
         desc="编在巢口的银叶草，把灵蛋引进窝里。"),
    dict(key="cleansand", name="护巢砂", short="护", accent=(238, 206, 132),
         desc="垫在巢底的细砂，保持巢窝干净。"),
    dict(key="bell", name="守巢铃", short="铃", accent=(238, 168, 126),
         desc="挂在巢沿的铜铃，镇住惊巢。"),
)
NEST_FIXTURE_KEYS = tuple(item["key"] for item in NEST_FIXTURES)
# 四宝补给铺：只出售缺失或已炼化的巢具，每件 1 晶钻，补入后直接驻巢。
# 价格按“单件”计，不打包出售；已拥有的巢具不重复扣钻。
NEST_SHOP_PRICE_DIAMONDS = 1
NEST_FIXTURE_COLUMNS = {
    item["key"]: (f"nest_fixture_{item['key']}_owned",
                  f"nest_fixture_{item['key']}_durability")
    for item in NEST_FIXTURES
}
NEST_FIXTURE_REPAIR_COLUMNS = {
    item["key"]: f"nest_fixture_{item['key']}_repairs"
    for item in NEST_FIXTURES
}
NEST_FIXTURE_REFINED_COLUMNS = {
    item["key"]: f"nest_fixture_{item['key']}_refined"
    for item in NEST_FIXTURES
}
NEST_FIXTURE_REPAIR_STARTED_COLUMNS = {
    item["key"]: f"nest_fixture_{item['key']}_repair_started_at"
    for item in NEST_FIXTURES
}
NEST_FIXTURE_REPAIR_UNTIL_COLUMNS = {
    item["key"]: f"nest_fixture_{item['key']}_repair_until"
    for item in NEST_FIXTURES
}
NEST_FIXTURE_REPAIR_TARGET_COLUMNS = {
    item["key"]: f"nest_fixture_{item['key']}_repair_target"
    for item in NEST_FIXTURES
}


def refresh_nest_derived() -> None:
    """后台改了四宝磨损/耐久后，重算由它们派生的常量。

    ``NEST_WEAR_BY_QUALITY`` / ``NEST_WEAR_PER_EGG`` / ``NEST_MIN_PRODUCTION_DURABILITY``
    / ``NEST_REPAIR_RESTORE`` 都是磨损区间的推论值，不重算就会出现“配置改了、
    产蛋品质门槛还是旧数”的漂移。
    """
    global NEST_WEAR_BY_QUALITY, NEST_WEAR_PER_EGG
    global NEST_MIN_PRODUCTION_DURABILITY, NEST_REPAIR_RESTORE
    NEST_WEAR_BY_QUALITY = {
        key: (int(low) + int(high)) // 2
        for key, (low, high) in NEST_WEAR_RANGES.items()
    }
    NEST_WEAR_PER_EGG = NEST_WEAR_BY_QUALITY.get(
        "normal", NEST_WEAR_BY_QUALITY.get("normal", 6))
    NEST_MIN_PRODUCTION_DURABILITY = NEST_WEAR_RANGES.get(
        "normal", (4, 8))[0]
    NEST_REPAIR_RESTORE = NEST_BASE_DURABILITY


def nest_fixture_depleted(repairs_used, durability, owned=True) -> bool:
    """四宝是否已废弃：仍在巢中、修理次数用尽、耐久跌破产蛋线。"""
    if not owned:
        return False
    try:
        used = max(0, int(repairs_used or 0))
        value = max(0, int(durability or 0))
    except (TypeError, ValueError):
        return False
    return used >= NEST_FIXTURE_REPAIR_LIMIT and value < NEST_MIN_PRODUCTION_DURABILITY


def nest_fixture_refinable(repairs_used, owned=True, refined=False,
                           repairing=False) -> bool:
    """四宝是否可炼化：修满次数即可，不再要求耐久跌破产蛋线。"""
    if not owned or refined or repairing:
        return False
    try:
        used = max(0, int(repairs_used or 0))
    except (TypeError, ValueError):
        return False
    return used >= NEST_FIXTURE_REPAIR_LIMIT


def nest_durability_max(endurance_bonus=0) -> int:
    """单件耐久上限：基础 100＋上阵四维固定点数，再乘耐护百分比。

    ``endurance_bonus`` 是 ``pet_rules.incubation_modifiers`` 算出的最终增量，
    已经包含 12 兽基础耐久、戌狗本命守巢固定值和耐护天赋的百分比。
    """
    try:
        bonus = max(0, int(endurance_bonus or 0))
    except (TypeError, ValueError):
        bonus = 0
    return int(NEST_BASE_DURABILITY + bonus)


def nest_wear_range(quality) -> Tuple[int, int]:
    """该品质单件四宝的磨损区间；未知品质按普通蛋处理。"""
    return tuple(NEST_WEAR_RANGES.get(str(quality), NEST_WEAR_RANGES["normal"]))


def nest_wear_for_quality(quality, rng=None) -> int:
    """本次产蛋单件磨损：在品质区间内随机，不再固定 6/12/24。"""
    low, high = nest_wear_range(quality)
    source = rng or random
    try:
        value = int(source.randint(int(low), int(high)))
    except (AttributeError, TypeError, ValueError):
        value = int(random.randint(int(low), int(high)))
    return max(int(low), min(int(high), value))


def nest_allowed_qualities(durability) -> List[str]:
    """按最低耐久筛出本次可产出的品质，保持普通→银纹→金纹顺序。"""
    try:
        value = max(0, int(durability or 0))
    except (TypeError, ValueError):
        value = 0
    return [key for key in NEST_QUALITY_KEYS
            if value >= int(NEST_WEAR_RANGES[key][0])]


def nest_quality_cap_text(durability) -> str:
    """给 UI 用的一句话品质上限说明。"""
    allowed = nest_allowed_qualities(durability)
    if not allowed:
        return "耐久不足"
    if len(allowed) == 1:
        return "仅普通"
    if len(allowed) == 2:
        return "可出银纹"
    return "全品质"


def egg_quality_chances(level) -> Dict[str, float]:
    """当前房间段的蛋品质概率，三项合计为 1。"""
    value = clamp_room_level(level)
    for low, high, _hours, _capacity, silver, gold in EGG_NEST_BANDS:
        if low <= value <= high:
            silver = max(0.0, float(silver))
            gold = max(0.0, float(gold))
            normal = max(0.0, 1.0 - silver - gold)
            return dict(normal=normal, silver=silver, gold=gold)
    silver, gold = 0.08, 0.0
    return dict(normal=1.0 - silver - gold, silver=silver, gold=gold)


def nest_repair_cost(current, maximum) -> int:
    """单件修满只消耗 1 个对应修理道具；耐久已满则为 0。"""
    try:
        missing = max(0, int(maximum or 0) - int(current or 0))
    except (TypeError, ValueError):
        missing = 0
    return int(NEST_REPAIR_ITEMS_PER_REPAIR if missing > 0 else 0)


def nest_repair_bonus(value=0.0) -> float:
    """灵宠修理加成：叠加上阵灵宠的“修理”属性和精修天赋，封顶 65%。"""
    try:
        bonus = max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        bonus = 0.0
    return min(float(NEST_REPAIR_BONUS_CAP), bonus)


def nest_repair_duration_seconds(fixture_key, current, maximum,
                                 repair_bonus=0.0, time_scale=1.0) -> int:
    """单件计时修理时长。

    基础时长按该件满耐久修复计，再乘“需要恢复的耐久 / 当前上限”；
    灵宠修理加成按比例缩短，最多 65%。正式环境 time_scale=1。
    """
    key = str(fixture_key or "")
    base_minutes = float(NEST_REPAIR_BASE_MINUTES.get(key, 15))
    try:
        maximum = max(1, int(maximum or 1))
        current = max(0, min(maximum, int(current or 0)))
    except (TypeError, ValueError):
        maximum, current = 1, 0
    missing = max(0, maximum - current)
    if missing <= 0:
        return 0
    ratio = missing / float(maximum)
    bonus = nest_repair_bonus(repair_bonus)
    try:
        scale = max(0.000001, float(time_scale or 1.0))
    except (TypeError, ValueError):
        scale = 1.0
    seconds = int(round(base_minutes * 60.0 * ratio * (1.0 - bonus) * scale))
    return max(1, seconds)


def nest_repair_quote(fixture_key, current, maximum,
                      repair_bonus=0.0, time_scale=1.0) -> Dict:
    """给页面和测试共用的修理报价；缺少耐久时不报价。"""
    try:
        maximum = max(1, int(maximum or 1))
        current = max(0, min(maximum, int(current or 0)))
    except (TypeError, ValueError):
        maximum, current = 1, 0
    missing = max(0, maximum - current)
    seconds = nest_repair_duration_seconds(
        fixture_key, current, maximum, repair_bonus, time_scale)
    return dict(
        cost=(NEST_REPAIR_ITEMS_PER_REPAIR if missing > 0 else 0),
        restore=missing,
        target=maximum,
        seconds=seconds,
        minutes=(seconds / 60.0),
        bonus=nest_repair_bonus(repair_bonus),
        bonus_pct=round(nest_repair_bonus(repair_bonus) * 100.0, 1),
    )


def nest_repair_items_for_fixtures(fixtures, maximum) -> Dict[str, int]:
    """逐件算需要几个对应修理道具；供概览与旧调用方使用。"""
    result = {}
    for key in NEST_FIXTURE_KEYS:
        item = (fixtures or {}).get(key) or {}
        try:
            value = max(0, int(item.get("durability") or 0))
        except (TypeError, ValueError):
            value = 0
        result[key] = nest_repair_cost(value, maximum)
    return result


def nest_repair_cost_for_fixtures(fixtures, maximum) -> int:
    """四件修理道具总数；供概览与旧调用方使用。"""
    return int(sum(nest_repair_items_for_fixtures(fixtures, maximum).values()))


def egg_nest_config(level, time_scale: float = 1.0) -> Dict:
    value = clamp_room_level(level)
    scale = max(0.000001, float(time_scale or 1.0))
    for low, high, hours, capacity, silver, gold in EGG_NEST_BANDS:
        if low <= value <= high:
            quality = egg_quality_chances(value)
            return dict(interval_hours=hours,
                        interval_seconds=int(round(hours * 3600 * scale)),
                        time_scale=scale,
                        capacity=capacity, silver_chance=silver,
                        gold_chance=gold, normal_chance=quality["normal"],
                        quality_chances=quality,
                        quality_text=(f"普通 {int(round(quality['normal'] * 100))}% · "
                                      f"银纹 {int(round(quality['silver'] * 100))}% · "
                                      f"金纹 {int(round(quality['gold'] * 100))}%"),
                        daily=capacity / 3.0,
                        base_durability=NEST_BASE_DURABILITY,
                        wear_per_egg=NEST_WEAR_PER_EGG,
                        wear_by_quality=dict(NEST_WEAR_BY_QUALITY),
                        wear_ranges={key: tuple(value) for key, value in NEST_WEAR_RANGES.items()},
                        repair_items_per_repair=NEST_REPAIR_ITEMS_PER_REPAIR,
                        repair_base_minutes=dict(NEST_REPAIR_BASE_MINUTES),
                        repair_bonus_cap=NEST_REPAIR_BONUS_CAP,
                        repair_restore=NEST_REPAIR_RESTORE)
    quality = egg_quality_chances(1)
    return dict(interval_hours=12,
                interval_seconds=int(round(43200 * scale)),
                time_scale=scale,
                capacity=6,
                silver_chance=quality["silver"], gold_chance=quality["gold"],
                normal_chance=quality["normal"], quality_chances=quality,
                quality_text=(f"普通 {int(round(quality['normal'] * 100))}% · "
                              f"银纹 {int(round(quality['silver'] * 100))}% · "
                              f"金纹 {int(round(quality['gold'] * 100))}%"),
                daily=2.0,
                base_durability=NEST_BASE_DURABILITY,
                wear_per_egg=NEST_WEAR_PER_EGG,
                wear_by_quality=dict(NEST_WEAR_BY_QUALITY),
                wear_ranges={key: tuple(value) for key, value in NEST_WEAR_RANGES.items()},
                repair_items_per_repair=NEST_REPAIR_ITEMS_PER_REPAIR,
                repair_base_minutes=dict(NEST_REPAIR_BASE_MINUTES),
                repair_bonus_cap=NEST_REPAIR_BONUS_CAP,
                repair_restore=NEST_REPAIR_RESTORE)


def roll_extra_rewards(egg_key, rng=None, luck_pp: float = 0.0) -> List[Dict]:
    """结算一枚蛋的额外奖励。

    学豆每次必得；晶钻碎片与返高品质蛋按 EGG_TYPES 里的概率判定。
    幸运只加“返高品质蛋”这条概率，不碰晶钻碎片；命中后按
    ``RETURN_EGG_UPGRADE`` 升一档，不能用同品质蛋冒充。
    """
    meta = EGG_TYPES.get(str(egg_key))
    if not meta:
        return []
    rng = rng or random
    rewards = []
    beans = int(meta.get("extra_beans", 0) or 0)
    if beans:
        rewards.append(dict(kind="score", key="beans", name="学豆", amount=beans))
    diamond_chance = float(meta.get("diamond_chance", 0.0) or 0.0)
    if diamond_chance > 0 and rng.random() < diamond_chance:
        rewards.append(dict(kind="item", key="diamond_shard", name="晶钻碎片",
                            item_id=DIAMOND_SHARD_ITEM_ID, amount=1))
    egg_chance = float(meta.get("return_egg_chance", 0.0) or 0.0)
    egg_chance += max(0.0, float(luck_pp or 0.0))
    if egg_chance > 0 and rng.random() < min(1.0, egg_chance):
        return_key = RETURN_EGG_UPGRADE.get(meta["key"], meta["key"])
        return_meta = EGG_TYPES.get(return_key) or meta
        rewards.append(dict(kind="item", key="egg", name=return_meta["name"],
                            item_id=int(return_meta["item_id"]), amount=1,
                            egg_key=return_meta["key"]))
    return rewards


def egg_extra_preview(egg_key, luck_pp: float = 0.0) -> str:
    """单仓面板用的额外奖励预览，概率只显示百分比，不提前承诺掉落。

    ``luck_pp`` 传当前上阵灵宠的幸运/福气合计，避免面板只显示蛋种基础
    概率、实际结算却按更高概率判定。
    """
    meta = EGG_TYPES.get(str(egg_key))
    if not meta:
        return "—"
    parts = [f"学豆 +{int(meta.get('extra_beans', 0) or 0)}"]
    diamond_chance = float(meta.get("diamond_chance", 0.0) or 0.0)
    if diamond_chance > 0:
        parts.append(f"晶钻碎片 {int(round(diamond_chance * 100))}%")
    egg_chance = float(meta.get("return_egg_chance", 0.0) or 0.0)
    egg_chance += max(0.0, float(luck_pp or 0.0))
    if egg_chance > 0:
        back_key = RETURN_EGG_UPGRADE.get(str(egg_key), str(egg_key))
        back_name = (EGG_TYPES.get(back_key) or meta)["name"]
        parts.append(f"返{back_name} {int(round(min(1.0, egg_chance) * 100))}%")
    return " · ".join(parts)


def _merge_rewards(rewards: List[Dict]) -> Dict:
    """把多枚蛋的额外奖励按类型合并，避免同一物品写多条 SQL。"""
    merged = dict(score=0, items={}, eggs=[])
    for reward in rewards:
        if reward["kind"] == "score":
            merged["score"] += int(reward["amount"])
            continue
        item_id = int(reward["item_id"])
        if reward["kind"] == "item":
            merged["items"][item_id] = merged["items"].get(item_id, 0) + int(reward["amount"])
        if reward.get("egg_key"):
            merged["eggs"].append(dict(
                item_id=item_id, egg_key=reward["egg_key"],
                name=reward["name"], amount=int(reward["amount"])))
    return merged


def reward_message(rewards: List[Dict]) -> str:
    """把额外奖励拼成玩家能直接看懂的一句话。"""
    merged = _merge_rewards(rewards)
    parts = []
    if merged["score"]:
        parts.append(f"学豆 +{merged['score']:,}")
    for item_id, amount in merged["items"].items():
        if item_id == DIAMOND_SHARD_ITEM_ID:
            parts.append(f"晶钻碎片 +{amount}")
    egg_totals = {}
    for egg in merged["eggs"]:
        entry = egg_totals.setdefault(egg["item_id"], dict(name=egg["name"], amount=0))
        entry["amount"] += int(egg["amount"])
    for egg in egg_totals.values():
        parts.append(f"额外{egg['name']} ×{egg['amount']}")
    return " · ".join(parts)



def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_time(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _egg_day_key(value) -> str:
    """统一取 YYYY-MM-DD，作为“当日编号”的分组键。"""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    text = str(value or "")
    return text[:10] if len(text) >= 10 else ""


def _value(row, key, index):
    try:
        return row[key]
    except Exception:
        return row[index]


class IncubationService:
    """所有写操作都走 execute_batch，保证本地/云端同一条路径。"""

    def __init__(self, db, user_id: int, now_fn=None, rng=None,
                 fast_times: bool = False):
        self.db = db
        self.user_id = int(user_id)
        self.now_fn = now_fn or datetime.now
        self.rng = rng or random
        # 测试期只缩短时间轴，不改品质、耐久、奖励等数值。
        self.time_scale = FAST_TEST_TIME_SCALE if fast_times else 1.0
        self.repair_time_scale = FAST_REPAIR_TIME_SCALE if fast_times else 1.0
        self._egg_ids: Optional[Dict[str, int]] = None
        self._refine_item_id: Optional[int] = None
        # 进房预取只做一次：同一实例重复 load（新手引导、事件重算）不必再发请求
        self._prefetched = False
        # _advance 的内存结果；蛋巢到点结算直接复用，避免再跑完整 load
        self._advance_snapshot: Optional[Dict] = None
        # 最近一次快速加载的结算源行 + 对应 state 对象。结算时 state 没被
        # 换过（页面只是等倒计时到点）就直接复用，省掉 4 条读。
        self._settle_state = None
        self._settle_source = None
        self._settle_source_at = 0.0

    # ---------------------------------------------------------------- schema
    def ensure(self) -> None:
        # 版本号必须随 schema 变更递增：否则同一进程里旧连接会跳过新增列迁移。
        key = (id(self.db), _SCHEMA_VERSION)
        if key in _SCHEMA_READY:
            apply_game_config(self.db)
            return
        result = self.db.ensure_incubation_schema()
        if isinstance(result, dict) and not any(result.values()):
            raise RuntimeError("孵化室表结构初始化失败")
        _SCHEMA_READY.add(key)
        # 表结构就绪后再读后台配置：只对之后的新蛋/新磨损生效，
        # 已经在孵的蛋按落库时的 duration 走，不倒算。
        apply_game_config(self.db, force=True)

    # ---------------------------------------------------------------- helpers
    def _query(self, sql, params=()):
        return self.db.execute_query(sql, params) or []

    def _batch(self, statements):
        # 只要写过库，之前缓存的“结算源行”就可能过期（取消/修理/炼化都会
        # 先写再结算）。这里统一作废，避免拿写前的队列/槽位把刚写的操作覆盖掉。
        self._settle_state = None
        self._settle_source = None
        return self.db.execute_batch(statements)

    def _consume_pet_item_statements(self, item_id, now_text):
        """扣 1 件灵宠道具：优先旧 user_items，没有时再扣 pet_item_stock。

        两条语句都会执行，但 stock 那条带 NOT EXISTS 门禁，所以同一件
        道具最多只会被扣一次。结缘、喂养都必须走这一套，否则会出现
        “界面显示有信物、结缘却提示背包没有”的双库存不一致。
        """
        item_id = int(item_id)
        return [
            ("UPDATE pet_item_stock SET quantity = quantity - 1, updated_at = ? "
             "WHERE id = (SELECT id FROM pet_item_stock "
             "            WHERE user_id = ? AND item_id = ? AND quantity >= 1 "
             "            ORDER BY item_type, id LIMIT 1) "
             "AND quantity >= 1 "
             "AND NOT EXISTS (SELECT 1 FROM user_items "
             "                WHERE user_id = ? AND item_id = ? AND quantity >= 1)",
             (now_text, self.user_id, item_id, self.user_id, item_id)),
            ("UPDATE user_items SET quantity = quantity - 1 "
             "WHERE user_id = ? AND item_id = ? AND quantity >= 1",
             (self.user_id, item_id)),
        ]

    def _repair_inventory(self, rows=None) -> Dict[str, Dict]:
        """四件巢具的专用修理道具存量；没拥有也返回 0。

        rows 可传入快照里已经取回的道具行 (id, name, quantity)，避免二次查询。
        """
        result = {
            key: dict(meta, item_id=None, quantity=0, restore=NEST_REPAIR_RESTORE)
            for key, meta in NEST_REPAIR_ITEMS.items()
        }
        if rows is None:
            rows = self._query(
                "SELECT i.id, i.name, COALESCE(ui.quantity, 0) "
                "FROM items i LEFT JOIN user_items ui "
                "  ON ui.item_id = i.id AND ui.user_id = ? "
                "WHERE i.category = ?",
                (self.user_id, NEST_REPAIR_ITEM_CATEGORY))
        by_name = {str(row[1]): row for row in rows}
        for key, meta in NEST_REPAIR_ITEMS.items():
            row = by_name.get(meta["name"])
            if not row:
                continue
            result[key].update(item_id=int(row[0]), quantity=max(0, int(row[2] or 0)))
        return result

    @property
    def repair_item_ids(self) -> Dict[str, int]:
        return {key: int(item["item_id"])
                for key, item in self._repair_inventory().items()
                if item.get("item_id")}

    @property
    def refine_item_id(self) -> Optional[int]:
        """废弃四宝炼化的产物：沿用现有“晶钻碎片”。"""
        if self._refine_item_id is not None:
            return self._refine_item_id
        rows = self._query(
            "SELECT id FROM items WHERE name = ? AND category = '卡券' "
            "ORDER BY id LIMIT 1", (NEST_REFINE_ITEM_NAME,))
        if not rows:
            rows = self._query(
                "SELECT id FROM items WHERE name = ? ORDER BY id LIMIT 1",
                (NEST_REFINE_ITEM_NAME,))
        if not rows:
            return None
        try:
            self._refine_item_id = int(rows[0][0])
            return self._refine_item_id
        except (TypeError, ValueError, IndexError):
            return None

    @property
    def egg_ids(self) -> Dict[str, int]:
        if self._egg_ids is None:
            rows = self._query(SQL_ITEMS_BY_CATEGORY, ("孵化蛋",))
            by_name = {str(row[1]): int(row[0]) for row in rows}
            self._egg_ids = {
                key: by_name[meta["name"]]
                for key, meta in EGG_TYPES.items()
                if meta["name"] in by_name
            }
        return dict(self._egg_ids)

    @property
    def care_item_ids(self) -> Dict[str, int]:
        if getattr(self, "_care_item_ids", None) is None:
            rows = self._query(SQL_ITEMS_BY_CATEGORY, ("孵化道具",))
            by_name = {str(row[1]): int(row[0]) for row in rows}
            self._care_item_ids = {
                key: by_name[meta["name"]]
                for key, meta in CARE_ITEMS.items()
                if meta["name"] in by_name
            }
        return dict(self._care_item_ids)

    def _ensure_slots(self) -> None:
        self._batch([
            ("INSERT OR IGNORE INTO incubation_slots (user_id, slot, pod_tier) VALUES (?, ?, 1)",
             (self.user_id, slot))
            for slot in (1, 2, 3)
        ])

    def ensure_user(self) -> Dict:
        """创建房间并一次性发放新手孵化补给；已有房间不做任何覆盖。"""
        self.ensure()
        return self.load()

    def enter_room(self) -> Tuple[Dict, Optional[Dict]]:
        """进入孵化室的唯一入口：发新手道具、补开槽礼，不再自动掷照料事件。

        照料改为“照料券”：进房只把券数/下一张类型算进页面，玩家点蛋卡上的
        “照料”才真正启用一张券，避免退出重进刷事件。
        """
        state = self.ensure_user()
        self._grant_care_kit_if_needed(state)
        self._grant_slot_gifts_if_needed(state)
        return state, None

    def _grant_care_kit_if_needed(self, state: Dict) -> None:
        """每个账号一次性发放 4 种辅助道具各 1 个，避免首次照料事件无法处理。"""
        room = state.get("room") or {}
        if room.get("care_kit_granted"):
            return
        statements = []
        for key in ("warm_stone", "ice_cube", "egg_turner", "music_box"):
            meta = CARE_ITEMS[key]
            item_id = self.care_item_ids.get(key)
            if not item_id:
                continue
            statements.append((
                "INSERT INTO user_items (user_id, item_id, quantity) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, item_id) DO UPDATE SET quantity = quantity + ?",
                (self.user_id, int(item_id), CARE_KIT_GRANT, CARE_KIT_GRANT)))
            statements.append(build_inbound_log_statement(
                self.user_id, int(item_id), CARE_KIT_GRANT, 'care_kit', guard_changes=True))
        statements.append((
            "UPDATE incubation_rooms SET care_kit_granted = 1, updated_at = ? "
            "WHERE user_id = ?", (_now_text(), self.user_id)))
        try:
            self._batch(statements)
        except Exception as exc:
            print("incubation care kit:", exc)
            return
        room["care_kit_granted"] = True
        for key in ("warm_stone", "ice_cube", "egg_turner", "music_box"):
            meta = CARE_ITEMS[key]
            entry = state.get("care_items", {}).get(key) or dict(meta)
            entry["quantity"] = int(entry.get("quantity", 0) or 0) + CARE_KIT_GRANT
            entry["owned"] = True
            state.setdefault("care_items", {})[key] = entry

    def _grant_slot_gifts_if_needed(self, state: Dict) -> List[str]:
        """给已经解锁第 2/3 仓的账号补发开槽礼；每仓只发一次。

        开槽礼不放升级提示里“顺带”发，而是由进入房间和升级两个入口都补查一遍：
        老账号升到 10/50 级时也能看到，升级时立刻到账。
        """
        room = state.get("room") or {}
        granted = room.setdefault("slot_gift_granted", {})
        messages = []
        for slot, plan in SLOT_UNLOCK_GIFTS.items():
            if int(room.get("level", 1)) < int(plan["level"]):
                continue
            if granted.get(slot):
                continue
            try:
                result = self._grant_slot_gift(slot, plan)
            except Exception as exc:
                print(f"incubation slot gift {slot}:", exc)
                result = False
            if not result:
                continue
            granted[slot] = True
            if isinstance(result, dict) and result.get("new"):
                self._note_slot_gift_egg(state, plan, result)
                messages.append(f"第{slot}仓开槽礼：{plan['egg_name']}×1 + 晶钻×{plan['diamonds']}")
        return messages

    def _note_slot_gift_egg(self, state: Dict, plan: Dict, result: Dict) -> None:
        """把刚发的蛋同步进当前页面快照，避免顶栏数量要等重载才变。"""
        item_id = int(self.egg_ids.get(plan["egg_key"]) or 0)
        if not item_id:
            return
        meta = EGG_TYPES[plan["egg_key"]]
        inventory = state.setdefault("inventory", {})
        entry = inventory.get(item_id)
        if entry is None:
            entry = dict(
                item_id=item_id, key=plan["egg_key"], name=meta["name"],
                quality=meta["quality"], quantity=0, eggs=[],
                egg_quality=meta["quality"],
                **{k: meta[k] for k in ("minutes", "shards", "tier_required",
                                        "accent", "color")})
            inventory[item_id] = entry
        eggs = entry.setdefault("eggs", [])
        egg = dict(
            item_id=item_id, egg_key=plan["egg_key"],
            egg_uid=str(result["egg_uid"]), serial=int(result["serial"]),
            quality=meta["quality"], zodiac=EGG_ZODIAC_UNKNOWN,
            created_at=self.now_fn(), obtained_at=self.now_fn(),
            care_count=0, care_event_count=0, last_care_event_at=None)
        eggs.append(egg)
        entry["quantity"] = len(eggs)
        room = state.get("room") or {}
        basket = room.setdefault("basket_eggs", [])
        capacity = max(1, int(room.get("basket_capacity") or 1))
        if len(basket) < capacity:
            basket.append(egg)
        room["basket_count"] = len(basket)
        room["basket_full"] = len(basket) >= capacity
        state["egg_count"] = int(state.get("egg_count", 0) or 0) + 1

    def _grant_slot_gift(self, slot: int, plan: Dict) -> object:
        """发放单仓开槽礼：蛋先进背包，再记入库台账，最后落已发标记。

        晶钻走 add_user_diamond 的 op_id 幂等；蛋和标记用同一次 batch，
        失败时标记保持 0，下次进入房间会重试。
        """
        column = f"slot_gift_{int(slot)}_granted"
        rows = self._query(
            f"SELECT {column} FROM incubation_rooms WHERE user_id = ?",
            (self.user_id,))
        if not rows or int(rows[0][0] or 0):
            return {"new": False}
        item_id = int(self.egg_ids.get(plan["egg_key"]) or 0)
        if not item_id:
            print(f"incubation slot gift {slot}: 找不到蛋道具 {plan['egg_key']}")
            return False
        stamp = self._now_stamp()
        seen = (plan["egg_key"], _egg_day_key(stamp))
        serial = int(self._egg_serial_floor().get(seen, 0)) + 1
        egg_uid = f"{plan['egg_key']}-{serial:03d}-{uuid.uuid4().hex[:8]}"
        self.db.add_user_diamond(
            self.user_id, int(plan["diamonds"]),
            change_type="获得", source="孵化室开槽礼",
            description=f"解锁第{slot}仓",
            op_id=f"incubation_slot_gift_{int(slot)}_{self.user_id}")
        statements = [
            ("INSERT INTO user_items (user_id, item_id, quantity) "
             "SELECT ?, ?, 1 WHERE NOT EXISTS ("
             f"SELECT 1 FROM incubation_rooms WHERE user_id = ? AND {column} = 1) "
             "ON CONFLICT(user_id, item_id) DO UPDATE SET quantity = quantity + 1",
             (self.user_id, item_id, self.user_id)),
            ("INSERT INTO incubation_egg_stock "
             "(user_id, egg_uid, item_id, egg_key, serial, quality, zodiac, "
             "obtained_at, created_at, care_count, care_event_count) "
             "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)",
             (self.user_id, egg_uid, item_id, plan["egg_key"], serial,
              EGG_TYPES[plan["egg_key"]]["quality"], EGG_ZODIAC_UNKNOWN,
              stamp, stamp)),
            build_inbound_log_statement(
                self.user_id, item_id, 1, "slot_gift", guard_changes=True),
            (f"UPDATE incubation_rooms SET {column} = 1, updated_at = ? "
             f"WHERE user_id = ? AND {column} = 0", (_now_text(), self.user_id)),
        ]
        self._batch(statements)
        rows = self._query(
            f"SELECT {column} FROM incubation_rooms WHERE user_id = ?",
            (self.user_id,))
        if rows and int(rows[0][0] or 0):
            return {"new": True, "egg_uid": egg_uid, "serial": serial}
        return False

    def _rng_choice(self, values):
        try:
            return self.rng.choice(values)
        except (AttributeError, TypeError, IndexError):
            return random.choice(values)

    def _care_ticket_view(self, progress, cap, used, egg_uid, active) -> Dict:
        """把一颗蛋的券面数据算成页面可直接用的字段。

        口径：
        - ``earned`` 是按进度已经解锁的券总数，封顶 ``cap``。
        - ``used`` 只统计已完成/已放弃的券；active 的那张不算 used，
          所以超时结束后券自然退回，不需要回滚数据库计数。
        - ``available = earned - used - (active ? 1 : 0)``。
        - ``next_key`` 是下一张未用券锁定的类型；active 时看再下一张。
        """
        try:
            limit = max(1, int(cap))
        except (TypeError, ValueError):
            limit = 1
        earned = care_ticket_count(progress, limit)
        try:
            used_value = max(0, int(used))
        except (TypeError, ValueError):
            used_value = 0
        used_value = min(used_value, earned)
        active_flag = 1 if active else 0
        available = max(0, earned - used_value - active_flag)
        next_index = used_value + active_flag
        if next_index < limit:
            next_key = care_ticket_state_key(self.user_id, egg_uid, next_index)
            next_name = CARE_STATES[next_key]["name"]
            next_threshold = next_index / float(limit)
        else:
            next_key = None
            next_name = ""
            next_threshold = None
        return dict(
            earned=earned, used=used_value, available=available,
            next_key=next_key, next_name=next_name,
            next_threshold=next_threshold, next_index=next_index,
            cap=limit,
            # 页面统一用带 care_ticket_ 前缀的字段，避免和旧 care_event_* 混读。
            care_ticket_earned=earned, care_ticket_used=used_value,
            care_ticket_available=available, care_ticket_cap=limit,
            care_ticket_next_key=next_key, care_ticket_next_name=next_name,
            care_ticket_next_threshold=next_threshold,
        )

    def open_care_ticket(self, slot_no: int, state: Optional[Dict] = None
                         ) -> Tuple[bool, str, Dict, Optional[Dict]]:
        """启用一张照料券，返回 ``(ok, message, state, event)``。

        券在生成时锁定事件类型，且不增加 ``care_event_count``；只有真正照料
        完成或主动放弃才把这张券记为已用。超时只结束 event，券仍可再用。
        """
        state = state or self.load()
        target = next((s for s in state.get("slots", ())
                       if int(s.get("slot", 0)) == int(slot_no)), None)
        if target is None or target.get("state") != "incubating" or not target.get("egg"):
            return False, "当前没有正在孵化的蛋", state, None
        egg_uid = str(target.get("egg_uid") or "")
        if not egg_uid:
            return False, "这枚蛋缺少编号，请刷新后重试", state, None
        active = target.get("active_care")
        if active:
            return False, "这张照料券已经启用，请先处理", state, active

        cap = int(target.get("care_event_limit") or egg_event_limit(
            target.get("egg_key"),
            any(p.get("zodiac") == 1 for p in state.get("pets", ())),
            care_cap_bonus=(state.get("incubation_mods") or {}).get("care_cap_bonus")))
        raw_used = int(target.get("care_event_count", 0) or 0)
        view = self._care_ticket_view(
            target.get("progress", 0.0), cap, raw_used, egg_uid, None)
        if int(view["available"]) <= 0:
            if int(view["used"]) >= cap:
                return False, "本蛋照料券已用完", state, None
            pct = int(round(float(view.get("next_threshold") or 0.0) * 100))
            return False, f"下一张照料券在孵化进度 {pct}% 解锁", state, None

        ticket_index = int(view["used"])
        state_key = care_ticket_state_key(self.user_id, egg_uid, ticket_index)
        meta = CARE_STATES[state_key]
        item_id = self.care_item_ids.get(meta["item_key"])
        now = self.now_fn()
        now_text = now.strftime("%Y-%m-%d %H:%M:%S")
        until = now + timedelta(minutes=CARE_EVENT_TIMEOUT_MINUTES)
        until_text = self._fmt_dt(until)
        expire_before = self._fmt_dt(
            now - timedelta(minutes=CARE_EVENT_TIMEOUT_MINUTES))
        statements = [
            # 只清已经超时的 active；仍在 10 分钟内的旧事件会撞唯一索引，
            # 让双端并发只成功一边，不能靠“先删后插”互相顶掉。
            ("UPDATE care_events SET status = 'expired', resolved_at = ? "
             "WHERE user_id = ? AND egg_uid = ? AND status = 'active' "
             "AND created_at <= ?",
             (now_text, self.user_id, egg_uid, expire_before)),
            ("INSERT INTO care_events "
             "(user_id, egg_uid, location, event_type, required_item_id, status, created_at) "
             "VALUES (?, ?, 'slot', ?, ?, 'active', ?)",
             (self.user_id, egg_uid, state_key, item_id, now_text)),
            ("UPDATE incubation_slots SET care_state = ?, care_state_started = ?, "
             "care_state_until = ? WHERE user_id = ? AND slot = ? AND egg_uid = ? "
             "AND COALESCE(care_event_count, 0) = ?",
             (state_key, now_text, until_text, self.user_id,
              int(target["slot"]), egg_uid, raw_used)),
        ]
        try:
            affected = self._batch(statements)
        except Exception as exc:
            print("incubation open care ticket:", exc)
            return False, "这张照料券刚被另一处启用，请刷新后重试", state, None
        # 槽位条件更新没命中，说明本地 state 已过期（另一处刚完成/放弃了一张券）。
        # INSERT 已提交但槽位没挂上，必须把这条 active 收掉，避免留下 10 分钟孤儿事件。
        try:
            slot_missed = bool(affected) and len(affected) >= 3 \
                and int(affected[2] or 0) <= 0
        except (TypeError, ValueError, IndexError):
            slot_missed = False
        if slot_missed:
            try:
                self._batch([(
                    "UPDATE care_events SET status = 'expired', resolved_at = ? "
                    "WHERE user_id = ? AND egg_uid = ? AND status = 'active' "
                    "AND created_at = ? AND event_type = ?",
                    (now_text, self.user_id, egg_uid, now_text, state_key))])
            except Exception as exc:
                print("incubation open care ticket cleanup:", exc)
            return False, "房间状态已变化，请刷新后重试", state, None

        active = dict(meta)
        active.update(started_at=now, until=until,
                      remain=int((until - now).total_seconds()),
                      required_item_id=item_id,
                      item_keys=meta.get("item_keys", (meta["item_key"],)))
        target.update(active_care=active, care_state=state_key,
                      care_state_started=now, care_state_until=until,
                      care_cooldown_until=None)
        target.update(self._care_ticket_view(
            target.get("progress", 0.0), cap, raw_used, egg_uid, active))
        event = dict(slot=int(target["slot"]), location="slot",
                     state=state_key, name=meta["name"], title=meta["title"],
                     item_name=meta["item_name"], item_key=meta["item_key"],
                     item_keys=meta.get("item_keys", (meta["item_key"],)),
                     until=until, remain=int((until - now).total_seconds()),
                     guaranteed=False, egg_uid=egg_uid)
        return True, f"已启用{meta['name']}照料券 · 10 分钟内处理", state, event

    def trigger_care_events(self, state: Optional[Dict] = None
                            ) -> Tuple[Dict, Optional[Dict]]:
        """兼容旧调用的薄封装：按顺序给第一颗有券的蛋启用一张券。

        正式页面不再在进房时调用它；保留是为了旧脚本/测试能平滑迁移。
        """
        state = state or self.load()
        for slot in state.get("slots", ()):
            if slot.get("state") != "incubating" or not slot.get("egg"):
                continue
            ok, _message, next_state, event = self.open_care_ticket(
                int(slot.get("slot", 0)), state)
            if ok:
                return next_state, event
        return state, None

    def _create_room(self) -> None:
        normal_id = self.egg_ids.get("normal")
        statements = [(
            "INSERT INTO incubation_rooms "
            "(user_id, room_level, fragments, selected_slot, starter_granted, "
            "care_kit_granted) "
            "VALUES (?, 1, ?, 1, 1, 0)",
            (self.user_id, STARTER_FRAGMENTS),
        )]
        if normal_id:
            statements.append((
                "INSERT INTO user_items (user_id, item_id, quantity) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, item_id) DO UPDATE SET quantity = quantity + ?",
                (self.user_id, normal_id, STARTER_EGGS, STARTER_EGGS),
            ))
            statements.append(build_inbound_log_statement(
                self.user_id, normal_id, STARTER_EGGS, 'starter', guard_changes=True))
        self._batch(statements)
        self._ensure_slots()

    # ---------------------------------------------------------------- read
    def _prefetch_room_data(self) -> None:
        """把进房要读的六份数据合并成一次云端往返。

        六条只读查询互不依赖，但云端连接是一把锁串行的：逐条等就是六个往返、
        约 1.2 秒。这里先批量取回来，后面的 _query 全部内存命中。
        只是加速手段，任何失败都吞掉，业务代码会照常发自己的请求。
        """
        prefetch = getattr(self.db, "prefetch_readonly", None)
        if not callable(prefetch) or self._prefetched:
            return
        self._prefetched = True
        try:
            # 池里已有（主界面预热过）就一条都不发；没有才补一次往返
            prefetch(room_first_screen_queries(self.user_id))
        except Exception as exc:
            print("incubation prefetch:", exc)

    def _load_legacy(self, created: bool = False) -> Dict:
        self._prefetch_room_data()
        row_rows = self._query(SQL_ROOM_SLOTS, (self.user_id,))
        if not row_rows:
            self._create_room()
            return self.load(created=True)
        room_row = row_rows[0]
        level = clamp_room_level(room_row[0])
        cfg = room_config(level)
        selected = int(room_row[2] or 1)
        slot_rows = [tuple(row[8:24]) for row in row_rows if row[8] is not None]
        if not slot_rows:
            self._ensure_slots()
            slot_rows = [tuple(row[8:24]) for row in self._query(
                SQL_ROOM_SLOTS, (self.user_id,)) if row[8] is not None]


        inventory = self._inventory(slot_rows)
        care_items = self._care_inventory()
        try:
            pets, mods = self._pet_snapshot()
        except Exception:
            pets, mods = [], {}
        mouse_equipped = any(p.get("zodiac") == 1 for p in pets)

        today = self._today_text()
        care_date = str(room_row[5] or "")
        stored_care_used = int(room_row[6] or 0)
        care_used = stored_care_used if care_date == today else 0
        care_limit = daily_care_limit(level)

        slots = []
        now = self.now_fn()
        for index in range(3):
            slot_no = index + 1
            row = next((item for item in slot_rows if int(item[0]) == slot_no), None)
            pod_tier = int(row[1]) if row else 1
            pod = POD_TIERS.get(pod_tier, POD_TIERS[1])
            egg_id = int(row[2]) if row and row[2] is not None else None
            egg_uid = str(row[3]) if row and row[3] else None
            egg_serial = int(row[4]) if row and row[4] is not None else None
            started = _parse_time(row[5]) if row else None
            finish = _parse_time(row[6]) if row else None
            obtained = _parse_time(row[7]) if row and row[7] else None
            care_count = int(row[8] or 0) if row else 0
            care_day = str(row[9] or "") if row else ""
            care_today = int(row[10] or 0) if row else 0
            event_day = str(row[11] or "") if row else ""
            # 照料券按“这一颗蛋”累计，不能按日期清零；event_day 只作审计。
            event_count = int(row[12] or 0) if row else 0
            care_state_key = str(row[13]) if row and row[13] else None
            care_state_started = _parse_time(row[14]) if row and row[14] else None
            care_state_until = _parse_time(row[15]) if row and row[15] else None
            if care_state_key not in CARE_STATES:
                care_state_key = None
            if care_state_until and now >= care_state_until:
                care_state_key = None
            egg_key = self._egg_key_for_id(egg_id, inventory)
            egg = dict(EGG_TYPES.get(egg_key)) if egg_key else None
            if egg is not None and egg_uid:
                egg.update(egg_uid=egg_uid, serial=egg_serial)
            # 旧数据没有 obtained_at：用入槽时间补一个起算点，避免老蛋直接判腐。
            obtained = obtained or started
            days = spoil_days(egg_key)
            spoil_at = obtained + timedelta(days=days) if obtained else None
            spoiled = bool(egg is not None and spoil_at and now >= spoil_at)
            spoil_remain = max(0, int((spoil_at - now).total_seconds())) if spoil_at else 0
            if egg is not None:
                egg.update(obtained_at=obtained, spoil_at=spoil_at, spoiled=spoiled,
                           spoil_remain=spoil_remain)

            unlock_level = int(SLOT_UNLOCK_LEVELS.get(slot_no, 1))
            unlocked = level >= unlock_level
            if not unlocked:
                state = "locked"
                remain = 0
                progress = 0.0
            elif not egg_id:
                state = "empty"
                remain = 0
                progress = 0.0
            elif spoiled:
                state = "spoiled"
                remain = 0
                progress = 1.0
            elif finish and now < finish:
                state = "incubating"
                remain = max(0, int((finish - now).total_seconds()))
                total = max(1, int((finish - started).total_seconds()) if started else 1)
                progress = max(0.0, min(1.0, 1.0 - remain / total))
            else:
                state = "complete"
                remain = 0
                progress = 1.0

            active_care = None
            if state == "incubating" and care_state_key:
                active_care = dict(CARE_STATES[care_state_key])
                active_care.update(
                    key=care_state_key,
                    started_at=care_state_started,
                    until=care_state_until,
                    remain=max(0, int((care_state_until - now).total_seconds()))
                    if care_state_until else 0,
                    item_id=self.care_item_ids.get(active_care["item_key"]),
                )
                if active_care["remain"] <= 0:
                    active_care = None

            care_cooldown_until = care_state_until if not active_care else None
            ticket_cap = (egg_event_limit(
                egg_key, mouse_equipped,
                care_cap_bonus=mods.get("care_cap_bonus")) if egg_key else 1)
            ticket_view = self._care_ticket_view(
                progress, ticket_cap, event_count, egg_uid, active_care)
            slots.append(dict(
                slot=slot_no, pod_tier=pod_tier, pod=pod, unlocked=unlocked,
                unlock_level=unlock_level,
                egg_id=egg_id, egg_key=egg_key, egg=egg,
                egg_uid=egg_uid, egg_serial=egg_serial,
                state=state, remain=remain, progress=progress,
                started_at=started, finish_at=finish,
                obtained_at=obtained, spoil_at=spoil_at, spoiled=spoiled,
                spoil_remain=spoil_remain, care_count=care_count,
                care_day=care_day, care_today=care_today,
                care_cap=egg_care_cap(level),
                care_event_date=event_day, care_event_count=ticket_view["used"],
                care_event_limit=ticket_cap,
                care_state=care_state_key, care_state_started=care_state_started,
                care_state_until=care_state_until, active_care=active_care,
                care_cooldown_until=care_cooldown_until,
                **ticket_view,
                selected=(selected == slot_no), selected_state=(selected == slot_no),
            ))

        speed = cfg["speed"]
        total_speed = speed + sum(
            int(POD_TIERS[s["pod_tier"]]["speed"]) for s in slots if s["unlocked"])
        return dict(
            user_id=self.user_id, created=created,
            room=dict(
                level=level, fragments=int(room_row[1] or 0),
                egg_liquid=int(room_row[29] or 0), selected_slot=selected,
                slot_gift_granted={
                    2: bool(int(room_row[-2] or 0)),
                    3: bool(int(room_row[-1] or 0)),
                },
                repair_items=self._repair_inventory(),
                starter_granted=bool(room_row[3]),
                care_kit_granted=bool(room_row[7]),
                unlocked=cfg["unlocked"], speed=cfg["speed"], shards=cfg["shards"],
                skin=cfg["skin"], max_level=cfg["max_level"],
                level_ratio=cfg["level_ratio"], stars=cfg["stars"],
                next_level=cfg["next_level"], next_milestone=cfg["next_milestone"],
                upgrade_cost=cfg["upgrade_cost"],
                milestone_level=cfg["milestone_level"],
                milestone_cost=cfg["milestone_cost"],
                total_pod_speed=total_speed,
                care_date=today, care_used=min(care_used, care_limit),
                care_limit=care_limit, care_remaining=max(0, care_limit - care_used),
            ),
            slots=slots, inventory=inventory, care_items=care_items,
            now=now,
            egg_count=sum(len(item.get("eggs", ())) for item in inventory.values()),
        )

    # ---------------------------------------------------------------- v7 read
    @staticmethod
    def _fmt_dt(value: Optional[datetime]) -> Optional[str]:
        return value.strftime("%Y-%m-%d %H:%M:%S") if value else None

    @staticmethod
    def _dt_text(value) -> Optional[str]:
        """时间统一成库里的文本口径；datetime 与已有字符串都吃得下。

        蛋的 created_at 在蛋篮里是 datetime、从库里读出来是字符串，
        搬运时不能只认一种，否则会 AttributeError 或者把原值写成 NULL。
        """
        if value is None or value == "":
            return None
        if isinstance(value, datetime):
            return IncubationService._fmt_dt(value)
        text = str(value).strip()
        return text or None

    def _pet_snapshot(self, pet_rows=None, talent_rows=None) -> Tuple[List[Dict], Dict]:
        """上阵灵宠快照 + 孵化修正。只查上阵，不把仓库里的灵宠算进来。

        pet_rows/talent_rows 可由快照传入，避免 load 里重复查两次宠物。
        """
        empty_mods = dict(hatch_bonus=0.0, repair_bonus=0.0, shard_bonus=0.0,
                          time_reduction=0.0,
                          care_cap_bonus=0, care_bonus=0.0,
                          luck_pp=0.0, endurance_cap=0,
                          endurance_fixed=0.0, endurance_pct=0.0,
                          beans_per_10=0, beans_per_egg=0,
                          exp_flat_per_round=0, pending=[])
        try:
            rows = (pet_rows if pet_rows is not None else self._query(
                "SELECT id, zodiac, quality, star, level, mutation, equipped, "
                "COALESCE(insignia, '') FROM pets "
                "WHERE user_id = ? AND equipped = 1", (self.user_id,)))
        except Exception:
            return [], empty_mods
        pets = []
        for row in rows:
            pets.append(dict(id=int(row[0]), zodiac=int(row[1]), quality=str(row[2]),
                             star=int(row[3] or 1), level=int(row[4] or 1),
                             mutation=bool(row[5]), equipped=bool(row[6]),
                             insignia=(str(row[7] or "") if len(row) > 7 else "")))
        if not pets:
            return [], empty_mods
        if talent_rows is None:
            ids = [p["id"] for p in pets]
            placeholders = ",".join("?" for _ in ids)
            talent_rows = self._query(
                "SELECT pet_id, slot_index, talent_type, roll_pct, value_locked "
                f"FROM pet_talent_slots WHERE pet_id IN ({placeholders}) "
                "ORDER BY pet_id, slot_index", tuple(ids))
        by_pet = {}
        for row in talent_rows:
            by_pet.setdefault(int(row[0]), []).append(dict(
                slot_index=int(row[1]), talent_type=str(row[2]),
                roll_pct=float(row[3] or 100), value_locked=bool(row[4])))
        counts = {"normal": 0, "silver": 0, "gold": 0}
        for pet in pets:
            counts[pet["quality"]] = counts.get(pet["quality"], 0) + 1
        fate_levels = {p["id"]: fate_level(p["quality"], counts.get(p["quality"], 0))
                       for p in pets}
        for pet in pets:
            pet["talents"] = by_pet.get(pet["id"], [])
        return pets, incubation_modifiers(pets, fate_levels)

    def _active_care_map(self, rows=None) -> Dict[str, Dict]:
        now = self.now_fn()
        try:
            if rows is None:
                rows = self._query(
                    "SELECT egg_uid, event_type, required_item_id, created_at, location "
                    "FROM care_events WHERE user_id = ? AND status = 'active'",
                    (self.user_id,))
        except Exception:
            return {}
        result = {}
        for row in rows:
            key = str(row[1])
            meta = CARE_STATES.get(key)
            if not meta:
                continue
            # 新规则只在孵化仓触发；旧版本留在「破壳待领」的 active 事件直接忽略。
            if str(row[4] or "slot") != "slot":
                continue
            started_at = _parse_time(row[3])
            until = (started_at + timedelta(minutes=CARE_EVENT_TIMEOUT_MINUTES)
                     if started_at else None)
            # 超过 10 分钟自动失效；不暂停孵化、不额外扣产出。
            if until and now >= until:
                continue
            result[str(row[0])] = dict(
                key=key, name=meta["name"], title=meta["title"],
                item_key=meta["item_key"], item_name=meta["item_name"],
                item_keys=meta.get("item_keys", (meta["item_key"],)),
                hint=meta["hint"], action=meta["action"], accent=meta["accent"],
                icon=meta["icon"], required_item_id=row[2],
                started_at=started_at, until=until,
                remain=(max(0, int((until - now).total_seconds())) if until else 0),
            )
        return result

    def _egg_duration(self, egg: Dict, pod_tier: int, room_speed: float,
                      pet_mods: Dict) -> int:
        meta = EGG_TYPES.get(str(egg.get("egg_key")))
        if not meta:
            return 60
        pod_speed = float(POD_TIERS.get(int(pod_tier), POD_TIERS[1])["speed"])
        pet_speed = float(pet_mods.get("hatch_bonus", 0.0) or 0.0) * 100.0
        speed = min(HATCH_SPEED_CAP, float(room_speed) + pod_speed + pet_speed)
        seconds = (float(meta["minutes"]) * 60.0 * self.time_scale
                   / (1.0 + speed / 100.0))
        reduction = abs(float(pet_mods.get("time_reduction", 0.0) or 0.0))
        seconds *= max(0.1, 1.0 - reduction)
        floor = 60 if self.time_scale >= 0.99 else FAST_TEST_HATCH_FLOOR_SECONDS
        return max(floor, int(round(seconds)))

    def _roll_egg_quality(self, nest: Dict, allowed=None) -> str:
        """按当前允许的品质重新归一化后抽取；金纹先判，保持旧分布顺序。"""
        allowed = [key for key in (allowed if allowed is not None
                                   else NEST_QUALITY_KEYS)
                   if key in NEST_QUALITY_KEYS]
        if not allowed:
            return ""
        chances = nest.get("quality_chances") or {
            "gold": float(nest.get("gold_chance", 0.0) or 0.0),
            "silver": float(nest.get("silver_chance", 0.0) or 0.0),
        }
        if "normal" not in chances:
            chances = dict(chances)
            chances["normal"] = max(
                0.0, 1.0 - float(chances.get("gold", 0.0))
                - float(chances.get("silver", 0.0)))
        weights = {key: max(0.0, float(chances.get(key, 0.0) or 0.0))
                   for key in allowed}
        total = sum(weights.values())
        if total <= 0:
            return "normal" if "normal" in allowed else allowed[0]
        source = self.rng if hasattr(self.rng, "random") else random
        roll = float(source.random()) * total
        cumulative = 0.0
        for key in ("gold", "silver", "normal"):
            if key not in weights:
                continue
            cumulative += weights[key]
            if roll < cumulative:
                return key
        return allowed[-1]

    def _new_stock_egg(self, quality: str, at: datetime, serial: int) -> Dict:
        key = str(quality)
        meta = EGG_TYPES[key]
        # 不能写死 1009/1010/1011：全新库的 items 自增 ID 可能不同，
        # 必须用当前库的实际物品 ID，否则产出的蛋在仓里认不出蛋种。
        item_id = int(self.egg_ids.get(key) or meta["item_id"])
        return dict(
            egg_uid=f"{key}-{serial:03d}-{uuid.uuid4().hex[:8]}",
            item_id=item_id, egg_key=key, serial=int(serial),
            quality=key, zodiac=EGG_ZODIAC_UNKNOWN,
            obtained_at=at, created_at=at,
            care_count=0, care_event_count=0, last_care_event_at=None,
        )

    def _advance_source_rows(self):
        """一次取回结算要读的四份数据：房间、孵化仓、队列、蛋篮。

        Turso 每个 HTTP 往返通常要数百毫秒甚至数秒，分开查四次就是四次等待；
        合成一条 pipeline 仍按 slot/queue/stock 原顺序返回，语义不变。
        """
        queries = [
            (SQL_ROOM_ADVANCE, (self.user_id,)),
            (SQL_SLOTS_ADVANCE, (self.user_id,)),
            (SQL_QUEUE_FULL, (self.user_id,)),
            (SQL_EGG_STOCK, (self.user_id,)),
        ]
        if getattr(self.db, "use_turso", False):
            results = self.db.conn.execute_multi_query(queries)
            if len(results) < len(queries):
                raise RuntimeError(
                    f"结算读取结果不足：请求 {len(queries)} 条，返回 {len(results)} 条")
            return [result.get("rows") or [] for result in results]
        return [self._query(sql, params) for sql, params in queries]

    def _expire_pending_statement(self, now: datetime):
        """破壳超过 10 分钟仍未领取的灵宠，自动转入觅宠境。"""
        cutoff = now - timedelta(minutes=INCUBATION_CLAIM_GRACE_MINUTES)
        return (
            "UPDATE incubation_pending SET grove_only = 1 "
            "WHERE user_id = ? AND grove_only = 0 AND completed_at <= ?",
            (self.user_id, self._fmt_dt(cutoff)))

    def _advance(self, pets: Optional[List[Dict]] = None,
                 mods: Optional[Dict] = None,
                 source_rows=None, statements_out: Optional[List] = None,
                 now: Optional[datetime] = None) -> bool:
        """把上次进房到现在的产蛋/孵化按时间顺序补算。

        必须按事件时间推进，不能“先产满蛋篮再逐仓结算”，否则离线三天
        会把本该被消耗掉的产量算丢。这里是整套系统的离线结算核心。

        source_rows 可传页面快照里的四份行，省掉这里的读库；
        statements_out 传入时只把写 SQL 交回调用方，由页面加载合并成一个 batch。
        """
        now = now or self.now_fn()
        self._advance_snapshot = None
        if source_rows is None:
            room_rows, slot_rows, queue_rows, stock_rows = self._advance_source_rows()
        else:
            room_rows, slot_rows, queue_rows, stock_rows = source_rows
        if not room_rows:
            return False
        level = clamp_room_level(room_rows[0][0])
        last_prod = _parse_time(room_rows[0][1])
        if last_prod is None:
            statement = (
                "UPDATE incubation_rooms SET last_production_at = ?, updated_at = ? "
                "WHERE user_id = ?",
                (self._fmt_dt(now), _now_text(), self.user_id))
            if statements_out is not None:
                statements_out.append(statement)
                return True
            self._batch([statement])
            return True
        # 注意：now <= last_prod 不能直接 return。同一秒内也可能有
        # 新入队的蛋或已完成的蛋需要处理，尤其队列补位不能等下一秒。

        cfg = room_config(level)
        nest = egg_nest_config(level, self.time_scale)
        if pets is None or mods is None:
            pets, mods = self._pet_snapshot()
        durability_max = nest_durability_max(mods.get("endurance_cap", 0))
        stored_durability = max(0, min(durability_max, int(room_rows[0][2] or 0)))
        pause_start = _parse_time(room_rows[0][11])
        pause_until = _parse_time(room_rows[0][12])
        fixtures = {}
        repairs_changed = False
        active_repairs = False
        for index, key in enumerate(NEST_FIXTURE_KEYS):
            owned = bool(int(room_rows[0][3 + index * 2] or 0))
            raw = room_rows[0][4 + index * 2]
            value = (durability_max if raw is None
                     else max(0, min(durability_max, int(raw))))
            started = _parse_time(room_rows[0][13 + index * 3])
            until = _parse_time(room_rows[0][14 + index * 3])
            target_raw = room_rows[0][15 + index * 3]
            try:
                target = max(0, min(durability_max, int(target_raw or 0)))
            except (TypeError, ValueError):
                target = 0
            if until and until > now:
                active_repairs = True
            elif until:
                # 离线/页面停留期间修完了：耐久直接结算到目标值，清空该件计时。
                value = target or durability_max
                started = None
                until = None
                target = 0
                repairs_changed = True
            fixtures[key] = dict(
                owned=owned, durability=value,
                repair_started_at=started, repair_until=until,
                repair_target=target,
            )
        # 所有修理都结束后，把整段修理时间从产蛋时钟里扣掉；修理期间暂停产蛋。
        if (not active_repairs and pause_until and now >= pause_until):
            if pause_start and pause_until > pause_start:
                interval = int(nest.get("interval_seconds") or 12 * 3600)
                # 进修理前就已经停产（低耐久/归零/蛋篮满）时，修完从此刻重新计时，
                # 不能把停机期间补成一串蛋；原本还在正常节奏里的只顺延修理时长。
                if last_prod + timedelta(seconds=interval) <= pause_start:
                    last_prod = pause_until
                else:
                    last_prod = last_prod + (pause_until - pause_start)
            pause_start = None
            pause_until = None
            repairs_changed = True
        repairs_paused = bool(active_repairs or (pause_until and now < pause_until))
        durability = min(item["durability"] for item in fixtures.values())
        allowed_qualities = nest_allowed_qualities(durability)
        can_produce = (all(item["owned"] and item["durability"] > 0
                           for item in fixtures.values())
                       and bool(allowed_qualities)
                       and not repairs_paused)

        active = {1: None, 2: None, 3: None}
        pod_tier = {1: 1, 2: 1, 3: 1}
        for row in slot_rows:
            slot = int(row[0])
            pod_tier[slot] = int(row[1] or 1)
            if row[2] is None or not row[3]:
                continue
            key = self._egg_key_for_id(int(row[2]))
            if not key:
                continue
            active[slot] = dict(
                slot=slot, item_id=int(row[2]), egg_key=key, egg_uid=str(row[3]),
                serial=int(row[4] or 0), started_at=_parse_time(row[5]),
                finish_at=_parse_time(row[6]), obtained_at=_parse_time(row[7]),
                care_count=int(row[8] or 0), care_event_count=int(row[9] or 0),
                quality=str(row[10] or EGG_TYPES[key]["quality"]),
                zodiac=int(row[11] or EGG_ZODIAC_UNKNOWN), last_care_event_at=row[12],
            )

        queues = {1: [], 2: [], 3: []}
        for row in queue_rows:
            slot = int(row[0])
            key = str(row[4])
            if key not in EGG_TYPES:
                continue
            queues.setdefault(slot, []).append(dict(
                slot=slot, position=int(row[1]), egg_uid=str(row[2]),
                item_id=int(row[3]), egg_key=key, serial=int(row[5] or 0),
                quality=str(row[6] or EGG_TYPES[key]["quality"]),
                zodiac=int(row[7] or EGG_ZODIAC_UNKNOWN), obtained_at=_parse_time(row[8]),
                care_count=int(row[9] or 0), care_event_count=int(row[10] or 0),
                last_care_event_at=row[11],
                created_at=_parse_time(row[12]) if len(row) > 12 else None,
            ))

        basket = []
        for row in stock_rows:
            key = str(row[2])
            if key not in EGG_TYPES:
                continue
            basket.append(dict(
                egg_uid=str(row[0]), item_id=int(row[1]), egg_key=key,
                serial=int(row[3] or 0), quality=str(row[4] or EGG_TYPES[key]["quality"]),
                zodiac=int(row[5] or EGG_ZODIAC_UNKNOWN),
                created_at=_parse_time(row[6]) or now,
                obtained_at=_parse_time(row[7]) or now,
                care_count=int(row[8] or 0), care_event_count=int(row[9] or 0),
                last_care_event_at=row[10],
            ))

        max_serial = {}
        for egg in basket + [e for q in queues.values() for e in q] + \
                [e for e in active.values() if e]:
            key = egg.get("egg_key")
            day = _egg_day_key(egg.get("obtained_at") or egg.get("created_at"))
            seen = (key, day)
            max_serial[seen] = max(max_serial.get(seen, 0),
                                   int(egg.get("serial") or 0))

        serial_floor = None
        def next_serial(key, at):
            nonlocal serial_floor
            # 同一天、同品质的最大编号要算上待领和历史记录；
            # 跨天则按日期重新从 01 开始。
            if serial_floor is None:
                serial_floor = self._egg_serial_floor()
            seen = (key, _egg_day_key(at))
            max_serial[seen] = max(max_serial.get(seen, 0),
                                   int(serial_floor.get(seen, 0) or 0)) + 1
            return max_serial[seen]

        def duration(egg, tier):
            return self._egg_duration(egg, tier, cfg["speed"], mods)

        # 空仓补位：只要仓里没有在孵蛋，队首就应立即进仓。
        # 不能只在“有蛋孵完”时消费队列，否则取消孵化、旧版本残留队列
        # 或界面停留导致的空仓 + 队列会永远卡住。
        queue_promoted = []
        queue_advanced = set()
        for slot in (1, 2, 3):
            if active.get(slot) is not None or not queues.get(slot):
                continue
            if level < SLOT_UNLOCK_LEVELS.get(slot, 1):
                continue
            nxt = dict(queues[slot].pop(0))
            nxt.update(slot=slot, started_at=now)
            nxt["finish_at"] = now + timedelta(seconds=duration(nxt, pod_tier[slot]))
            active[slot] = nxt
            queue_promoted.append(slot)
            queue_advanced.add(slot)

        completed = []
        started_after_completion = set()
        laid = []
        next_prod = last_prod + timedelta(seconds=nest["interval_seconds"])
        guard = 0
        while guard < 20000:
            guard += 1
            finish_events = [(egg["finish_at"], slot, egg) for slot, egg in active.items()
                             if egg and egg.get("finish_at") and egg["finish_at"] <= now]
            prod_due = next_prod <= now and can_produce
            if not finish_events and not prod_due:
                break
            if prod_due and (not finish_events or next_prod <= min(f[0] for f in finish_events)):
                if len(basket) < int(nest["capacity"]):
                    quality = self._roll_egg_quality(nest, allowed_qualities)
                    if quality:
                        egg = self._new_stock_egg(quality, next_prod,
                                                  next_serial(quality, next_prod))
                        basket.append(egg)
                        # 产蛋记录按“本次产蛋时间”落库；后面房间写回的是
                        # next_prod - interval，不能拿那个时间当记录时间。
                        laid.append(dict(egg))
                        # 四件分别在自己的品质区间内随机磨损，长期期望仍是 6/12/24。
                        for fixture in fixtures.values():
                            wear = nest_wear_for_quality(quality, self.rng)
                            fixture["durability"] = max(0, fixture["durability"] - wear)
                        durability = min(item["durability"] for item in fixtures.values())
                        allowed_qualities = nest_allowed_qualities(durability)
                        can_produce = (all(item["owned"] and item["durability"] > 0
                                           for item in fixtures.values())
                                       and bool(allowed_qualities))
                next_prod += timedelta(seconds=nest["interval_seconds"])
                continue

            finish_at, slot, egg = min(finish_events, key=lambda item: item[0])
            completed.append(dict(egg, completed_at=finish_at, source_slot=slot))
            active[slot] = None
            nxt = None
            if queues.get(slot):
                nxt = queues[slot].pop(0)
                queue_advanced.add(slot)
            # 每仓只容纳一颗蛋：破壳后不再自动从蛋篮抓下一枚。
            # 新蛋必须由玩家点「放入蛋」或在等待队列里明确排队后才会进仓；
            # 否则旧灵宠的 10 分钟领取期会被自动补位直接吞掉。
            if nxt:
                nxt = dict(nxt)
                nxt.update(slot=slot, started_at=finish_at)
                nxt["finish_at"] = finish_at + timedelta(seconds=duration(nxt, pod_tier[slot]))
                active[slot] = nxt
                # 旧灵宠还没领，新蛋已经顶进仓：按“放入新蛋”处理，
                # 旧灵宠立即转觅宠境，不能和新蛋同时占着这一仓。
                started_after_completion.add(slot)
        if guard >= 20000:
            print("incubation advance: guard reached, stop at", now)

        # 没有产蛋、没有完成、队列和耐久都没变化时，只推进 last_production_at。
        changed = (bool(queue_promoted) or bool(completed) or bool(basket) != bool(stock_rows)
                   or len(basket) != len(stock_rows)
                   or durability != stored_durability
                   or bool(repairs_changed))
        if not changed:
            changed = last_prod + timedelta(seconds=nest["interval_seconds"]) <= now
        latest_by_slot = {}
        for egg in completed:
            latest_by_slot[int(egg["source_slot"])] = str(egg["egg_uid"])
        claimable_uids = {
            uid for slot, uid in latest_by_slot.items()
            if slot not in started_after_completion
        }
        # 把这次推进后的内存结果留给蛋巢结算面板直接用；否则结算完还要
        # 再跑一次完整 load，云端十几条查询会把“结算中”拖成好几秒。
        self._advance_snapshot = dict(
            level=level, now=now, pets=pets, mods=mods,
            fixtures=copy.deepcopy(fixtures),
            basket=copy.deepcopy(basket),
            active=copy.deepcopy(active),
            queues=copy.deepcopy(queues),
            completed=copy.deepcopy(completed),
            claimable_uids=sorted(claimable_uids),
            next_prod=next_prod,
            last_prod=next_prod - timedelta(seconds=nest["interval_seconds"]),
            pause_start=pause_start, pause_until=pause_until,
            durability=durability,
        )
        if not changed:
            sweep = self._expire_pending_statement(now)
            if statements_out is not None:
                statements_out.append(sweep)
                return False
            self._batch([sweep])
            return False

        statements = []
        statements.append(self._expire_pending_statement(now))
        # 产蛋记录与蛋篮写回放在同一批事务里：蛋进入蛋篮的瞬间就留下历史，
        # 之后被收走/孵化/清篮都不影响记录。egg_uid 唯一 + INSERT OR IGNORE
        # 保证 _advance 重试时不会重复写同一次产蛋。
        for egg in laid:
            statements.append((
                "INSERT OR IGNORE INTO incubation_egg_logs "
                "(user_id, egg_uid, egg_key, quality, zodiac, serial, produced_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self.user_id, egg["egg_uid"], egg["egg_key"], egg["quality"],
                 int(egg["zodiac"]), int(egg["serial"]),
                 self._fmt_dt(egg.get("obtained_at") or egg.get("created_at")))))
        # 新完成的蛋破壳：每仓只保留这一颗。
        # - 仓里还有新蛋立即顶进来：旧灵宠直接进觅宠境；
        # - 仓空着等领取：先留在仓里，10 分钟领取保护期由下方 sweep 处理。
        # 破壳即定生肖：写进 pending，后续觅宠境面板、互动道具与领取都读
        # 同一个值。旧蛋的 zodiac=0 时用 egg_uid 的稳定回退，保证这一次
        # 破壳结算、面板展示和最终领回不会各掷一次。
        for egg in completed:
            egg["zodiac"] = pending_zodiac(egg)
        # 蛋已经破壳，旧槽位上还没处理的照料事件立即失效；不能继续以 active
        # 状态留在库里，也不能把旧事件的 care_state_until 留给补位的新蛋。
        for egg in completed:
            statements.append((
                "UPDATE care_events SET status = 'expired', resolved_at = ? "
                "WHERE user_id = ? AND egg_uid = ? AND status = 'active'",
                (self._fmt_dt(now), self.user_id, egg["egg_uid"])))
        for egg in completed:
            statements.append((
                "INSERT OR IGNORE INTO incubation_pending "
                "(user_id, egg_uid, item_id, egg_key, serial, quality, zodiac, source_slot, "
                "obtained_at, completed_at, spoil_started_at, care_count, care_event_count, "
                "last_care_event_at, grove_only) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.user_id, egg["egg_uid"], egg["item_id"], egg["egg_key"],
                 egg["serial"], egg["quality"], egg["zodiac"], egg["source_slot"],
                 self._fmt_dt(egg.get("obtained_at")), self._fmt_dt(egg["completed_at"]),
                 self._fmt_dt(egg["completed_at"]), egg.get("care_count", 0),
                 egg.get("care_event_count", 0), egg.get("last_care_event_at"),
                 0 if str(egg["egg_uid"]) in claimable_uids else 1)))
        if completed:
            # INSERT 可能因重试/已存在被 IGNORE；显式把这一批的归属写清楚。
            # 同一个仓只允许最后一只留在仓里，新蛋已顶入的仓全部入觅宠境。
            for egg in completed:
                statements.append((
                    "UPDATE incubation_pending SET grove_only = ?, "
                    "zodiac = CASE WHEN zodiac BETWEEN 1 AND 12 THEN zodiac ELSE ? END "
                    "WHERE user_id = ? AND egg_uid = ?",
                    (0 if str(egg["egg_uid"]) in claimable_uids else 1,
                     int(egg["zodiac"]), self.user_id, egg["egg_uid"])))
        if queue_advanced:
            # 有排队蛋顶进仓时，这个仓里所有还没领的旧灵宠都必须转觅宠境；
            # 不只是本次刚破壳的那一只，也包括上一次结算留下的待领记录。
            slots = sorted(queue_advanced)
            placeholders = ", ".join("?" for _ in slots)
            statements.append((
                "UPDATE incubation_pending SET grove_only = 1 "
                "WHERE user_id = ? AND source_slot IN (" + placeholders + ") "
                "AND grove_only = 0",
                (self.user_id, *slots)))
        # 活动槽位写回
        for slot in (1, 2, 3):
            egg = active.get(slot)
            if egg:
                # 队列补位进来的是另一颗蛋，不能继承上一颗蛋的照料事件截止时间，
                # 否则新蛋会被旧蛋的事件/冷却挡住，第一张券也会被误判成已用。
                care_reset = slot in queue_advanced
                extra_sql = (", care_state = NULL, care_state_started = NULL, "
                             "care_state_until = NULL" if care_reset else "")
                statements.append((
                    "UPDATE incubation_slots SET egg_item_id = ?, egg_uid = ?, egg_serial = ?, "
                    "obtained_at = ?, care_count = ?, care_event_count = ?, "
                    "egg_quality = ?, zodiac = ?, last_care_event_at = ?, "
                    "started_at = ?, finish_at = ?" + extra_sql + " "
                    "WHERE user_id = ? AND slot = ?",
                    (egg["item_id"], egg["egg_uid"], egg["serial"],
                     self._fmt_dt(egg.get("obtained_at")), egg.get("care_count", 0),
                     egg.get("care_event_count", 0), egg["quality"], egg["zodiac"],
                     egg.get("last_care_event_at"), self._fmt_dt(egg.get("started_at")),
                     self._fmt_dt(egg.get("finish_at")), self.user_id, slot)))
            else:
                # 蛋已破壳/离槽：未处理的 active 照料事件随蛋作废，不能留成
                # 永久 active 行（页面已经看不到它，但表里会一直占着唯一键）。
                leaving_uid = str(egg.get("egg_uid") or "") if egg else ""
                if leaving_uid:
                    statements.append((
                        "UPDATE care_events SET status = 'expired', resolved_at = ? "
                        "WHERE user_id = ? AND egg_uid = ? AND status = 'active'",
                        (self._fmt_dt(now), self.user_id, leaving_uid)))
                statements.append((
                    "UPDATE incubation_slots SET egg_item_id = NULL, egg_uid = NULL, "
                    "egg_serial = NULL, started_at = NULL, finish_at = NULL, "
                    "obtained_at = NULL, care_count = 0, care_event_count = 0, "
                    "egg_quality = 'normal', zodiac = 0, last_care_event_at = NULL, "
                    "care_state = NULL, care_state_started = NULL, care_state_until = NULL "
                    "WHERE user_id = ? AND slot = ?", (self.user_id, slot)))
        # 队列整体替换（单人本，不存在并发多端同时入队）。
        # 不在这里按上限截断：旧版本遗留的超额队列要保留下来，
        # 让它们随孵化自然消化；新入队仍由 start() 按仓体等级严格限量。
        statements.append(("DELETE FROM incubation_queue WHERE user_id = ?", (self.user_id,)))
        for slot in (1, 2, 3):
            for index, egg in enumerate(queues.get(slot, []), start=1):
                # 正常晋升后队列向前补位；单纯进出页面时保留玩家点选的格子。
                position = index if slot in queue_advanced else int(egg.get("position") or index)
                statements.append((
                    "INSERT INTO incubation_queue "
                    "(user_id, pod_slot, position, egg_uid, item_id, egg_key, serial, quality, "
                    "zodiac, obtained_at, care_count, care_event_count, last_care_event_at, "
                    "created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (self.user_id, slot, position, egg["egg_uid"], egg["item_id"],
                     egg["egg_key"], egg["serial"], egg["quality"], egg["zodiac"],
                     self._fmt_dt(egg.get("obtained_at")), egg.get("care_count", 0),
                     egg.get("care_event_count", 0), egg.get("last_care_event_at"),
                     self._dt_text(egg.get("created_at")))))
        # 蛋篮整体替换
        old_counts = {}
        for row in stock_rows:
            old_counts[int(row[1])] = old_counts.get(int(row[1]), 0) + 1
        new_counts = {}
        for egg in basket:
            new_counts[int(egg["item_id"])] = new_counts.get(int(egg["item_id"]), 0) + 1
        statements.append(("DELETE FROM incubation_egg_stock WHERE user_id = ?", (self.user_id,)))
        for egg in basket:
            statements.append((
                "INSERT INTO incubation_egg_stock "
                "(user_id, egg_uid, item_id, egg_key, serial, quality, zodiac, obtained_at, "
                "created_at, care_count, care_event_count, last_care_event_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.user_id, egg["egg_uid"], egg["item_id"], egg["egg_key"],
                 egg["serial"], egg["quality"], egg["zodiac"],
                 self._fmt_dt(egg.get("obtained_at")), self._fmt_dt(egg.get("created_at")),
                 egg.get("care_count", 0), egg.get("care_event_count", 0),
                 egg.get("last_care_event_at"))))
        # user_items 只做差额，避免覆盖玩家在别处买的蛋。
        for item_id in set(old_counts) | set(new_counts):
            delta = new_counts.get(item_id, 0) - old_counts.get(item_id, 0)
            if not delta:
                continue
            if delta > 0:
                statements.append((
                    "INSERT INTO user_items (user_id, item_id, quantity) VALUES (?, ?, ?) "
                    "ON CONFLICT(user_id, item_id) DO UPDATE SET quantity = quantity + ?",
                    (self.user_id, item_id, delta, delta)))
            else:
                statements.append((
                    "UPDATE user_items SET quantity = MAX(0, COALESCE(quantity, 0) + ?) "
                    "WHERE user_id = ? AND item_id = ?",
                    (delta, self.user_id, item_id)))
        statements.append((
            "UPDATE incubation_rooms SET last_production_at = ?, nest_durability = ?, "
            "nest_fixture_lifesource_durability = ?, "
            "nest_fixture_eggdraw_durability = ?, "
            "nest_fixture_cleansand_durability = ?, "
            "nest_fixture_bell_durability = ?, updated_at = ? WHERE user_id = ?",
            (self._fmt_dt(next_prod - timedelta(seconds=nest["interval_seconds"])),
             int(durability),
             int(fixtures["lifesource"]["durability"]),
             int(fixtures["eggdraw"]["durability"]),
             int(fixtures["cleansand"]["durability"]),
             int(fixtures["bell"]["durability"]),
             _now_text(), self.user_id)))
        # 修理计时字段单独写回：完成时清空，未完成时保持原值，避免产蛋结算覆盖。
        repair_assignments = [
            "nest_repair_pause_started_at = ?", "nest_repair_pause_until = ?",
        ]
        repair_params = [self._fmt_dt(pause_start), self._fmt_dt(pause_until)]
        for key in NEST_FIXTURE_KEYS:
            item = fixtures[key]
            repair_assignments.extend([
                f"{NEST_FIXTURE_REPAIR_STARTED_COLUMNS[key]} = ?",
                f"{NEST_FIXTURE_REPAIR_UNTIL_COLUMNS[key]} = ?",
                f"{NEST_FIXTURE_REPAIR_TARGET_COLUMNS[key]} = ?",
            ])
            repair_params.extend([
                self._fmt_dt(item.get("repair_started_at")),
                self._fmt_dt(item.get("repair_until")),
                int(item.get("repair_target") or 0),
            ])
        repair_params.append(self.user_id)
        statements.append((
            f"UPDATE incubation_rooms SET {', '.join(repair_assignments)} "
            "WHERE user_id = ?", tuple(repair_params)))
        if statements_out is not None:
            statements_out.extend(statements)
            return True
        try:
            self._batch(statements)
        except Exception as exc:
            print("incubation advance:", exc)
            self._advance_snapshot = None
            return False
        return True

    @staticmethod
    def _snapshot_egg(egg: Dict, now: datetime) -> Dict:
        """把 _advance 里的蛋补成页面 egg 结构；只做内存拼装。"""
        key = str(egg.get("egg_key") or "")
        meta = EGG_TYPES.get(key) or {}
        data = dict(meta)
        data.update(egg)
        data.update(egg_key=key, egg_uid=str(egg.get("egg_uid") or ""),
                    item_id=int(egg.get("item_id") or 0),
                    quality=str(egg.get("quality") or meta.get("quality") or "normal"),
                    zodiac=int(egg.get("zodiac") or EGG_ZODIAC_UNKNOWN),
                    serial=int(egg.get("serial") or 0),
                    care_count=int(egg.get("care_count") or 0),
                    care_event_count=int(egg.get("care_event_count") or 0),
                    spoil_at=None, spoiled=False, spoil_remain=0)
        return data

    def _rebuild_basket_state(self, state: Dict, basket_eggs, now=None) -> None:
        """只用内存里的蛋重建蛋篮摘要，供取回/取消等操作直接返回页面状态。

        以前这些操作成功后统一 self.load()，云端要再跑十几条查询；
        这里按 load() 同样的排序和字段重算，少一次整页往返。
        """
        now = now or self.now_fn()
        room = state.setdefault("room", {})
        normalized = []
        seen = set()
        for egg in basket_eggs or ():
            uid = str(egg.get("egg_uid") or "")
            if not uid or uid in seen:
                continue
            seen.add(uid)
            item = self._snapshot_egg(egg, now)
            if egg.get("name"):
                item["name"] = egg["name"]
            # 已经算过腐败状态的蛋，重建蛋篮时不能把 spoil 标记洗成“新鲜”。
            for key in ("spoil_at", "spoiled", "spoil_remain"):
                if key in egg:
                    item[key] = egg[key]
            normalized.append(item)
        normalized.sort(key=lambda egg: (
            {"normal": 0, "silver": 1, "gold": 2}.get(
                str(egg.get("egg_key") or ""), 9),
            int(egg.get("serial") or 0), str(egg.get("egg_uid") or "")))

        inventory = {}
        for item in normalized:
            key = str(item.get("egg_key") or "")
            if key not in EGG_TYPES:
                continue
            item_id = int(item.get("item_id") or 0)
            entry = inventory.get(item_id)
            if entry is None:
                meta = EGG_TYPES[key]
                entry = dict(
                    item_id=item_id, key=key, name=item.get("name") or meta["name"],
                    quality=meta["quality"], quantity=0, eggs=[],
                    egg_quality=meta["quality"],
                    **{name: meta[name] for name in
                       ("minutes", "shards", "tier_required", "accent", "color")})
                inventory[item_id] = entry
            entry["eggs"].append(item)
        for entry in inventory.values():
            entry["eggs"].sort(key=lambda egg: int(egg.get("serial") or 0))
            entry["quantity"] = len(entry["eggs"])
        capacity = int((room.get("nest") or {}).get("capacity") or 0)
        state["inventory"] = inventory
        state["egg_count"] = len(normalized)
        room["basket_eggs"] = normalized
        room["basket_count"] = len(normalized)
        room["basket_capacity"] = capacity
        room["basket_full"] = len(normalized) >= capacity


    def settle_nest(self, state: Optional[Dict] = None) -> Dict:
        """蛋巢到点结算的轻量状态。

        _advance 已经把产蛋、孵化完成、队列补位和修理到点都算在内存里；
        这里直接把这些结果贴回当前页面状态，不再跑一次完整 load()。
        云端一次完整 load 要十几条查询，结算按钮就会一直“结算中”。
        """
        if not isinstance(state, dict):
            return self.load()
        if "pets" not in state or "incubation_mods" not in state:
            # 没有灵宠/加成快照时宁可慢一点读全量，不能按空加成少算产量。
            return self.load()
        try:
            self._advance(pets=state.get("pets"),
                          mods=state.get("incubation_mods"),
                          source_rows=self._settle_source_for(state))
        except Exception as exc:
            print("incubation settle advance:", exc)
            return self.load()
        snapshot = getattr(self, "_advance_snapshot", None)
        if not snapshot:
            return self.load()
        try:
            return self._apply_advance_snapshot(state, snapshot)
        except Exception as exc:
            print("incubation settle patch:", exc)
            return self.load()

    def _apply_advance_snapshot(self, state: Dict, snapshot: Dict) -> Dict:
        now = snapshot["now"]
        fresh = copy.deepcopy(state)
        room = fresh.setdefault("room", {})
        nest = room.setdefault("nest", {})
        maximum = max(1, int(nest.get("durability_max") or NEST_BASE_DURABILITY))
        old_fixtures = {str(item.get("key") or ""): item
                        for item in (nest.get("fixtures") or ())}
        for meta in NEST_FIXTURES:
            key = meta["key"]
            data = (snapshot.get("fixtures") or {}).get(key)
            if not data:
                continue
            old = old_fixtures.get(key) or {}
            until = data.get("repair_until")
            repairing = bool(until and until > now)
            remaining = (max(0, int(math.ceil((until - now).total_seconds())))
                         if repairing else 0)
            quote = nest_repair_quote(key, data.get("durability"),
                                      maximum, nest.get("repair_bonus", 0.0),
                                      self.repair_time_scale)
            fresh = self._nest_state_with_fixture_change(
                fresh, key,
                owned=bool(data.get("owned", old.get("owned", True))),
                refined=bool(old.get("refined")),
                durability=int(data.get("durability") or 0),
                repairing=repairing,
                repairs_used=int(old.get("repairs_used") or 0),
                repair_started_at=(data.get("repair_started_at")
                                   if repairing else None),
                repair_until=(until if repairing else None),
                repair_target=(int(data.get("repair_target") or 0)
                               if repairing else 0),
                repair_remaining_seconds=remaining,
                repair_seconds=(int(quote["seconds"]) if repairing else 0),
                repair_minutes=(round(float(quote["minutes"]), 1)
                                if repairing else 0.0))
        # 产蛋/修满会改变耐久，修理报价必须按最新耐久重算；
        # 否则结算后的蛋巢面板会停留在满耐久时的 0 报价。
        fresh_nest = fresh.setdefault("room", {}).setdefault("nest", {})
        fresh_fixtures = {str(item.get("key") or ""): item
                          for item in (fresh_nest.get("fixtures") or ())}
        for meta in NEST_FIXTURES:
            fixture = fresh_fixtures.get(meta["key"])
            if not fixture:
                continue
            quote = nest_repair_quote(meta["key"], fixture.get("durability"),
                                      maximum, fresh_nest.get("repair_bonus", 0.0),
                                      self.repair_time_scale)
            fixture.update(repair_cost=int(quote["cost"]),
                           repair_restore=int(quote["restore"]),
                           repair_seconds=int(quote["seconds"]),
                           repair_minutes=round(float(quote["minutes"]), 1))
        nest = fresh_nest
        nest.update(
            repair_pause_started_at=snapshot.get("pause_start"),
            repair_pause_until=snapshot.get("pause_until"),
            last_production_at=snapshot.get("last_prod"),
            next_production_at=snapshot.get("next_prod"),
        )
        room = fresh.setdefault("room", {})
        room["last_production_at"] = snapshot.get("last_prod")
        room["next_production_at"] = snapshot.get("next_prod")

        inventory = {}
        for egg in snapshot.get("basket") or ():
            item = self._snapshot_egg(egg, now)
            key = str(item.get("egg_key") or "")
            if key not in EGG_TYPES:
                continue
            item_id = int(item.get("item_id") or 0)
            entry = inventory.get(item_id)
            if entry is None:
                meta = EGG_TYPES[key]
                entry = dict(item_id=item_id, key=key, name=meta["name"],
                             quality=meta["quality"], quantity=0, eggs=[],
                             egg_quality=meta["quality"],
                             **{name: meta[name] for name in
                                ("minutes", "shards", "tier_required", "accent", "color")})
                inventory[item_id] = entry
            entry["eggs"].append(item)
        basket_eggs = []
        for entry in inventory.values():
            entry["eggs"].sort(key=lambda egg: int(egg.get("serial") or 0))
            entry["quantity"] = len(entry["eggs"])
            basket_eggs.extend(entry["eggs"])
        basket_eggs.sort(key=lambda egg: (
            {"normal": 0, "silver": 1, "gold": 2}.get(
                str(egg.get("egg_key") or ""), 9),
            int(egg.get("serial") or 0), str(egg.get("egg_uid") or "")))
        fresh["inventory"] = inventory
        fresh["egg_count"] = len(basket_eggs)
        room["basket_eggs"] = basket_eggs
        room["basket_count"] = len(basket_eggs)
        room["basket_capacity"] = int(nest.get("capacity") or 0)
        room["basket_full"] = len(basket_eggs) >= int(nest.get("capacity") or 0)

        pending = [dict(egg) for egg in (fresh.get("pending") or ())]
        existing = {str(egg.get("egg_uid") or "") for egg in pending}
        # 轻量结算也要还原“旧灵宠是否已转觅宠境”：数据库那边在同一次
        # _advance 里已经写好了归属，快照必须按同一份 claimable_uids 贴回来，
        # 否则排队蛋顶进仓后，界面还会把旧灵宠当成仓里可领取的那一只。
        claimable_uids = snapshot.get("claimable_uids")
        claimable = ({str(uid) for uid in claimable_uids}
                     if claimable_uids is not None else None)
        completed_uids = {str(egg.get("egg_uid") or "")
                          for egg in (snapshot.get("completed") or ())}
        for egg in snapshot.get("completed") or ():
            uid = str(egg.get("egg_uid") or "")
            if uid in existing:
                if claimable is not None:
                    for old_egg in pending:
                        if str(old_egg.get("egg_uid") or "") == uid:
                            old_egg["grove_only"] = uid not in claimable
                            break
                continue
            item = self._snapshot_egg(egg, now)
            completed_at = egg.get("completed_at") or now
            spoil_at = completed_at + timedelta(days=spoil_days(item["egg_key"]))
            item.update(
                completed_at=completed_at, spoil_at=spoil_at,
                spoil_started_at=completed_at,
                spoiled=now >= spoil_at,
                spoil_remain=max(0, int((spoil_at - now).total_seconds())),
                active_care=None, pending_id=None,
                grove_only=(uid not in claimable if claimable is not None else False),
                source_slot=(int(egg.get("source_slot"))
                             if egg.get("source_slot") is not None else None),
            )
            pending.append(item)
            existing.add(uid)
        for egg in pending:
            spoil_at = egg.get("spoil_at")
            if spoil_at:
                egg["spoil_remain"] = max(0, int((spoil_at - now).total_seconds()))
                egg["spoiled"] = now >= spoil_at
        pending.sort(key=lambda egg: egg.get("completed_at") or now)
        fresh["pending"] = pending
        fresh["pending_count"] = len(pending)
        room["pending_count"] = len(pending)

        active_by_slot = {}
        for slot_no, active in (snapshot.get("active") or {}).items():
            if active:
                active_by_slot[int(slot_no)] = str(active.get("egg_uid") or "")
        for egg in pending:
            slot_no = egg.get("source_slot")
            if slot_no is None:
                continue
            uid = str(egg.get("egg_uid") or "")
            active_uid = active_by_slot.get(int(slot_no))
            if active_uid and active_uid != uid:
                # 新蛋已经顶进这个仓，旧待领灵宠应立刻转到觅宠境。
                egg["grove_only"] = True
            elif claimable is not None and uid in completed_uids:
                egg["grove_only"] = uid not in claimable

        pending_by_slot = {}
        for egg in pending:
            slot_no = egg.get("source_slot")
            if slot_no:
                pending_by_slot[int(slot_no)] = pending_by_slot.get(int(slot_no), 0) + 1

        queue_count = 0
        for slot in fresh.get("slots") or ():
            slot_no = int(slot.get("slot") or 0)
            active = (snapshot.get("active") or {}).get(slot_no)
            queue = list((snapshot.get("queues") or {}).get(slot_no) or ())
            queue_max = max(1, int(slot.get("queue_max") or 1))
            queue_items = [self._snapshot_egg(egg, now) for egg in queue]
            for index, egg in enumerate(queue_items, start=1):
                egg["position"] = int(egg.get("position") or index)
            if active:
                item = self._snapshot_egg(active, now)
                started = active.get("started_at")
                finish = active.get("finish_at")
                remain = (max(0, int((finish - now).total_seconds()))
                          if finish else 0)
                total = (max(1, int((finish - started).total_seconds()))
                         if started and finish else 1)
                same_egg = str(slot.get("egg_uid") or "") == item["egg_uid"]
                slot.update(
                    egg_id=item["item_id"], egg_key=item["egg_key"], egg=item,
                    egg_uid=item["egg_uid"], egg_serial=item["serial"],
                    state=("incubating" if slot.get("unlocked", True) else "locked"),
                    remain=remain, progress=max(0.0, min(1.0, 1.0 - remain / total)),
                    started_at=started, finish_at=finish,
                    obtained_at=active.get("obtained_at"),
                    care_count=int(active.get("care_count") or 0),
                    care_event_count=int(active.get("care_event_count") or 0),
                    care_cap=int(slot.get("care_cap") or 1),
                    active_care=(slot.get("active_care") if same_egg else None),
                    care_state=(slot.get("care_state") if same_egg else None),
                    care_state_started=(slot.get("care_state_started")
                                        if same_egg else None),
                )
                if not same_egg:
                    slot.update(active_care=None, care_state=None,
                                care_state_started=None, care_state_until=None)
            else:
                slot.update(
                    egg_id=None, egg_key=None, egg=None, egg_uid=None,
                    egg_serial=None, state=("empty" if slot.get("unlocked", True)
                                            else "locked"),
                    remain=0, progress=0.0, started_at=None, finish_at=None,
                    obtained_at=None, care_count=0, care_event_count=0,
                    care_state=None, care_state_started=None,
                    care_state_until=None, active_care=None,
                )
            slot["queue"] = queue_items[:queue_max]
            slot["queue_count"] = len(queue_items)
            slot["queue_max"] = queue_max
            slot["queue_overflow"] = max(0, len(queue_items) - queue_max)
            slot["queue_last_position"] = max(
                [int(egg.get("position") or 0) for egg in queue_items] or [0])
            slot["pending_count"] = pending_by_slot.get(slot_no, 0)
            queue_count += len(queue_items)
        room["queue_count"] = queue_count
        fresh["now"] = now
        return fresh

    def _ensure_stock_from_items(self) -> None:
        rows = self._query(SQL_EGG_INVENTORY, (self.user_id, "孵化蛋"))
        quantities = {}
        for row in rows:
            item_id, name, quality, quantity = int(row[0]), str(row[1]), str(row[2]), int(row[3])
            key = next((k for k, meta in EGG_TYPES.items() if meta["name"] == name), None)
            if key is None:
                continue
            quantities[item_id] = dict(item_id=item_id, key=key, name=name,
                                       quality=quality, quantity=quantity)
        if quantities:
            self._sync_stock(quantities, [])

    def load_egg_logs(self, limit: int = 60) -> List[Dict]:
        """最近的四宝产蛋记录，按产蛋时间倒序。

        只读 incubation_egg_logs，不拿当前蛋篮反推历史：蛋篮里可能混有
        商城购买或新手赠送的蛋，那些不是四宝产出的。
        """
        self.ensure()
        try:
            safe_limit = max(1, min(200, int(limit)))
        except (TypeError, ValueError):
            safe_limit = 60
        rows = self._query(SQL_EGG_LOGS, (self.user_id, safe_limit))
        logs = []
        for row in rows or []:
            try:
                logs.append(dict(
                    egg_uid=str(row[0]),
                    egg_key=str(row[1] or "normal"),
                    quality=str(row[2] or "normal"),
                    zodiac=int(row[3] or EGG_ZODIAC_UNKNOWN),
                    serial=int(row[4] or 0),
                    produced_at=str(row[5] or ""),
                ))
            except (TypeError, ValueError, IndexError):
                continue
        return logs

    def _build_state(self, room_row, slot_rows, queue_rows, pending_rows, item_rows,
                     stock_eggs, pets, mods, care_map, created: bool = False,
                     now: Optional[datetime] = None, meet_drop_rows=()) -> Dict:
        """用已经读回的行组装页面状态，不再发起任何查询。

        这是 load() 的纯内存后半段：快照、产蛋结算后的二次读取都走这里，
        保证云端只等 1～2 个 pipeline，而不是十几条独立 SELECT。
        """
        if not room_row:
            return {}
        now = now or self.now_fn()
        level = clamp_room_level(room_row[0])
        cfg = room_config(level)
        nest = egg_nest_config(level, self.time_scale)
        selected = int(room_row[2] or 1)
        mouse_equipped = any(p["zodiac"] == 1 for p in pets)

        egg_rows = [(int(row[1]), str(row[2]), str(row[3]), int(row[4] or 0))
                    for row in (item_rows or ())
                    if str(row[0]) == "孵化蛋" and int(row[4] or 0) > 0]
        care_rows = [(int(row[1]), str(row[2]), int(row[4] or 0))
                     for row in (item_rows or ())
                     if str(row[0]) == "孵化道具"]
        repair_rows = [(int(row[1]), str(row[2]), int(row[4] or 0))
                       for row in (item_rows or ())
                       if str(row[0]) == "巢具道具"]
        feed_rows = [(int(row[1]), str(row[2]), int(row[4] or 0))
                     for row in (item_rows or ())
                     if str(row[0]) == "灵宠道具"]
        inventory = self._inventory(slot_rows=slot_rows, egg_rows=egg_rows,
                                    stock=stock_eggs)
        care_items = self._care_inventory(care_rows)
        feed_items = self._feed_inventory(feed_rows)
        repair_items = self._repair_inventory(repair_rows)

        nest_bonus = int(mods.get("endurance_cap", 0) or 0)
        nest_max = nest_durability_max(nest_bonus)
        repair_bonus = nest_repair_bonus(mods.get("repair_bonus", 0.0))
        fixtures = {}
        for index, meta in enumerate(NEST_FIXTURES):
            key = meta["key"]
            owned = bool(int(room_row[7 + index * 2] or 0))
            raw = room_row[8 + index * 2]
            value = (nest_max if raw is None
                     else max(0, min(nest_max, int(raw))))
            repairs_used = max(0, int(room_row[15 + index] or 0))
            refined = bool(int(room_row[19 + index] or 0))
            repair_started = _parse_time(room_row[25 + index * 3])
            repair_until = _parse_time(room_row[26 + index * 3])
            try:
                repair_target = max(0, min(nest_max, int(room_row[27 + index * 3] or 0)))
            except (TypeError, ValueError):
                repair_target = 0
            repairing = bool(repair_until and repair_until > now)
            if not repairing:
                repair_started = None
                repair_until = None
                repair_target = 0
            remaining = (max(0, int(math.ceil((repair_until - now).total_seconds())))
                         if repairing else 0)
            quote = nest_repair_quote(key, value, nest_max, repair_bonus,
                                      self.repair_time_scale)
            depleted = (not repairing
                        and nest_fixture_depleted(repairs_used, value, owned))
            refinable = nest_fixture_refinable(repairs_used, owned, refined, repairing)
            display_name = (f"废弃·{meta['name']}" if depleted else
                            f"{meta['name']}（已炼化）" if refined else meta["name"])
            fixtures[key] = dict(
                key=key, name=meta["name"], display_name=display_name,
                short=meta["short"], accent=meta["accent"], desc=meta["desc"],
                owned=owned, refined=refined, depleted=depleted,
                refinable=refinable, repairing=repairing,
                repair_started_at=repair_started, repair_until=repair_until,
                repair_target=repair_target, repair_remaining_seconds=remaining,
                repair_seconds=int(quote["seconds"]),
                repair_minutes=round(float(quote["minutes"]), 1),
                repair_cost=int(quote["cost"]),
                repair_restore=int(quote["restore"]),
                repair_bonus=repair_bonus,
                repair_bonus_pct=round(repair_bonus * 100.0, 1),
                durability=value, durability_max=nest_max,
                ratio=(value / float(nest_max) if nest_max else 0.0),
                repairs_used=repairs_used,
                repairs_left=max(0, NEST_FIXTURE_REPAIR_LIMIT - repairs_used),
                repair_limit=NEST_FIXTURE_REPAIR_LIMIT,
            )
        nest_durability = min(item["durability"] for item in fixtures.values())
        missing = [item["display_name"] for item in fixtures.values()
                   if not item["owned"]]
        depleted_keys = [item["key"] for item in fixtures.values()
                         if item["depleted"]]
        broken_keys = [item["name"] for item in fixtures.values()
                       if item["owned"] and not item["depleted"]
                       and item["durability"] <= 0]
        low_keys = [item["name"] for item in fixtures.values()
                    if item["owned"] and not item["depleted"]
                    and 0 < item["durability"]
                    < NEST_MIN_PRODUCTION_DURABILITY]
        repairing_keys = [item["key"] for item in fixtures.values()
                          if item["repairing"]]
        pause_start = _parse_time(room_row[23])
        pause_until = _parse_time(room_row[24])
        allowed_qualities = nest_allowed_qualities(nest_durability)
        last_prod = _parse_time(room_row[5])
        nest.update(
            durability=nest_durability,
            durability_max=nest_max,
            endurance_bonus=nest_bonus,
            repair_bonus=repair_bonus,
            repair_bonus_pct=round(repair_bonus * 100.0, 1),
            repairing=bool(repairing_keys),
            repairing_keys=repairing_keys,
            repair_pause_started_at=pause_start,
            repair_pause_until=pause_until,
            wear_per_egg=NEST_WEAR_PER_EGG,
            wear_by_quality=dict(NEST_WEAR_BY_QUALITY),
            wear_ranges={key: tuple(value) for key, value in NEST_WEAR_RANGES.items()},
            min_production_durability=NEST_MIN_PRODUCTION_DURABILITY,
            allowed_qualities=allowed_qualities,
            quality_cap=(allowed_qualities[-1] if allowed_qualities else None),
            quality_cap_text=nest_quality_cap_text(nest_durability),
            repair_cost=nest_repair_cost_for_fixtures(fixtures, nest_max),
            repair_items=nest_repair_items_for_fixtures(fixtures, nest_max),
            repair_restore=NEST_REPAIR_RESTORE,
            fixtures=[fixtures[meta["key"]] for meta in NEST_FIXTURES],
            fixture_count=len(fixtures),
            repair_limit=NEST_FIXTURE_REPAIR_LIMIT,
            missing=missing,
            missing_keys=[item["key"] for item in fixtures.values() if not item["owned"]],
            refined_keys=[item["key"] for item in fixtures.values() if item["refined"]],
            refinable_keys=[item["key"] for item in fixtures.values()
                            if item["refinable"]],
            depleted=([item["display_name"] for item in fixtures.values()
                       if item["depleted"]]),
            depleted_keys=depleted_keys,
            broken_keys=[item["key"] for item in fixtures.values()
                         if item["owned"] and not item["depleted"]
                         and item["durability"] <= 0],
            low_keys=[item["key"] for item in fixtures.values()
                      if item["owned"] and not item["depleted"]
                      and 0 < item["durability"]
                      < NEST_MIN_PRODUCTION_DURABILITY],
            state=("missing" if missing else "depleted" if depleted_keys
                   else "repairing" if repairing_keys
                   else "broken" if broken_keys
                   else "low" if low_keys else "running"),
            last_production_at=last_prod,
            next_production_at=(last_prod + timedelta(seconds=nest["interval_seconds"])
                                if last_prod else None),
        )
        base_chances = dict(nest.get("quality_chances") or {})
        weights = {key: max(0.0, float(base_chances.get(key, 0.0) or 0.0))
                   for key in allowed_qualities}
        total_weight = sum(weights.values())
        nest["effective_quality_chances"] = (
            {key: value / total_weight for key, value in weights.items()}
            if total_weight > 0 else {}
        )

        queues = {1: [], 2: [], 3: []}
        for row in (queue_rows or ()):
            key = str(row[4])
            if key not in EGG_TYPES:
                continue
            egg = dict(EGG_TYPES[key])
            egg.update(egg_uid=str(row[2]), item_id=int(row[3]), egg_key=key,
                       position=int(row[1] or 0),
                       serial=int(row[5] or 0), quality=str(row[6] or egg["quality"]),
                       zodiac=int(row[7] or EGG_ZODIAC_UNKNOWN),
                       obtained_at=_parse_time(row[8]) or now,
                       care_count=int(row[9] or 0),
                       care_event_count=int(row[10] or 0),
                       last_care_event_at=row[11],
                       created_at=_parse_time(row[12]) if len(row) > 12 else None)
            queues.setdefault(int(row[0]), []).append(egg)

        pending = []
        pending_by_slot = {}
        claimable_by_slot = {}
        for row in (pending_rows or ()):
            key = str(row[3])
            if key not in EGG_TYPES:
                continue
            completed_at = _parse_time(row[9]) or now
            spoil_started = _parse_time(row[10]) or completed_at
            spoil_at = spoil_started + timedelta(days=spoil_days(key))
            egg = dict(EGG_TYPES[key])
            egg.update(egg_uid=str(row[1]), item_id=int(row[2]), egg_key=key,
                       serial=int(row[4] or 0), quality=str(row[5] or egg["quality"]),
                       zodiac=int(row[6] or EGG_ZODIAC_UNKNOWN),
                       obtained_at=_parse_time(row[8]) or completed_at,
                       completed_at=completed_at, spoil_at=spoil_at,
                       spoiled=now >= spoil_at,
                       spoil_remain=max(0, int((spoil_at - now).total_seconds())),
                       care_count=int(row[11] or 0),
                       care_event_count=int(row[12] or 0),
                       last_care_event_at=row[13],
                       # 10 分钟领取保护期：即使快照是在写库前读的，组装状态时
                       # 也按 completed_at 判定，避免页面继续显示已该入谷的灵宠。
                       grove_only=(bool(row[14]) or
                                   (now >= completed_at + timedelta(
                                       minutes=INCUBATION_CLAIM_GRACE_MINUTES))),
                       intimacy=max(0, min(100, int(row[15] or 0))),
                       rapport=max(0, min(RAPPORT_MAX, int(row[16] or 0))),
                       # 新规则：照料事件只属于孵化中的蛋。已经破壳的蛋即使
                       # 还留着未到期的 slot 事件，也不能把事件挂到待领队列。
                       active_care=None,
                       pending_id=int(row[0]),
                       source_slot=(int(row[7]) if row[7] is not None else None))
            pending.append(egg)
            if egg["source_slot"]:
                pending_by_slot[egg["source_slot"]] = pending_by_slot.get(egg["source_slot"], 0) + 1
                if not egg["grove_only"] and not egg["spoiled"]:
                    claimable_by_slot[egg["source_slot"]] = (
                        claimable_by_slot.get(egg["source_slot"], 0) + 1)

        slots = []
        for index in range(3):
            slot_no = index + 1
            row = next((item for item in slot_rows if int(item[0]) == slot_no), None)
            pod_tier = int(row[1]) if row else 1
            pod = POD_TIERS.get(pod_tier, POD_TIERS[1])
            egg_id = int(row[2]) if row and row[2] is not None else None
            egg_uid = str(row[3]) if row and row[3] else None
            egg_serial = int(row[4]) if row and row[4] is not None else None
            started = _parse_time(row[5]) if row else None
            finish = _parse_time(row[6]) if row else None
            obtained = _parse_time(row[7]) if row and row[7] else None
            care_count = int(row[8] or 0) if row else 0
            # 照料事件上限按“这一颗蛋”计算；care_event_total 是跨蛋的累计
            # 审计数，不能拿来当当前蛋的已用次数，否则换蛋后会直接顶满上限。
            event_total = int(row[12] or 0) if row else 0
            egg_key = self._egg_key_for_id(egg_id, inventory)
            egg = dict(EGG_TYPES.get(egg_key)) if egg_key else None
            if egg is not None and egg_uid:
                egg.update(egg_uid=egg_uid, serial=egg_serial, obtained_at=obtained,
                           quality=str(row[16] or egg["quality"]),
                           zodiac=int(row[17] or EGG_ZODIAC_UNKNOWN),
                           care_count=care_count, care_event_count=event_total)
            unlock_level = int(SLOT_UNLOCK_LEVELS.get(slot_no, 1))
            unlocked = level >= unlock_level
            if not unlocked:
                state, remain, progress = "locked", 0, 0.0
            elif not egg_id:
                # 破壳灵宠已落库、但仓里没有在孵蛋时，仓位仍显示“完成待领”，
                # 不能当成空仓，否则 10 分钟领取期内的灵宠会看不见。
                state = ("complete" if claimable_by_slot.get(slot_no)
                         else "empty")
                remain, progress = 0, (1.0 if state == "complete" else 0.0)
            elif finish and now < finish:
                state = "incubating"
                remain = max(0, int((finish - now).total_seconds()))
                total = max(1, int((finish - started).total_seconds()) if started else 1)
                progress = max(0.0, min(1.0, 1.0 - remain / total))
            else:
                state, remain, progress = "complete", 0, 1.0

            active_care = care_map.get(egg_uid) if egg_uid and state == "incubating" else None
            care_state_until = ((active_care or {}).get("until")
                                or (_parse_time(row[15]) if row and not active_care else None))
            care_cooldown_until = care_state_until if not active_care else None
            care_cap = (egg_event_limit(
                egg_key, mouse_equipped,
                care_cap_bonus=mods.get("care_cap_bonus")) if egg_key else 1)
            ticket_view = self._care_ticket_view(
                progress, care_cap, event_total, egg_uid, active_care)
            total_speed = min(HATCH_SPEED_CAP, cfg["speed"] + float(pod["speed"])
                              + float(mods.get("hatch_bonus", 0.0)) * 100.0)
            queue_max = pod_queue_capacity(pod_tier)
            slot_queue = queues.get(slot_no, [])
            slots.append(dict(
                slot=slot_no, pod_tier=pod_tier, pod=pod, unlocked=unlocked,
                unlock_level=unlock_level, egg_id=egg_id, egg_key=egg_key, egg=egg,
                egg_uid=egg_uid, egg_serial=egg_serial, state=state,
                remain=remain, progress=progress, started_at=started, finish_at=finish,
                obtained_at=obtained, spoil_at=None, spoiled=False, spoil_remain=0,
                care_count=care_count, care_day="", care_today=0,
                care_cap=care_cap, care_event_date=None,
                care_event_count=ticket_view["used"], care_event_limit=care_cap,
                care_state=(active_care or {}).get("key"),
                care_state_started=(active_care or {}).get("started_at"),
                care_state_until=care_state_until, active_care=active_care,
                care_cooldown_until=care_cooldown_until,
                **ticket_view,
                queue=slot_queue[:queue_max],
                queue_count=len(slot_queue), queue_max=queue_max,
                queue_overflow=max(0, len(slot_queue) - queue_max),
                queue_last_position=max(
                    [int(egg.get("position") or 0) for egg in slot_queue] or [0]),
                pending_count=pending_by_slot.get(slot_no, 0),
                total_speed=total_speed,
                pet_speed=float(mods.get("hatch_bonus", 0.0)) * 100.0,
                selected=(selected == slot_no), selected_state=(selected == slot_no),
            ))

        egg_count = sum(len(item.get("eggs", ())) for item in inventory.values())
        basket_eggs = []
        for item in inventory.values():
            basket_eggs.extend(item.get("eggs") or ())
        basket_eggs.sort(key=lambda egg: (
            {"normal": 0, "silver": 1, "gold": 2}.get(
                str(egg.get("egg_key") or ""), 9),
            int(egg.get("serial") or 0),
            str(egg.get("egg_uid") or "")))
        return dict(
            user_id=self.user_id, created=created,
            room=dict(
                level=level, fragments=int(room_row[1] or 0),
                egg_liquid=int(room_row[37] or 0), selected_slot=selected,
                slot_gift_granted={
                    2: bool(int(room_row[38] or 0)),
                    3: bool(int(room_row[39] or 0)),
                },
                repair_items=repair_items,
                starter_granted=bool(room_row[3]), care_kit_granted=bool(room_row[4]),
                last_production_at=_parse_time(room_row[5]),
                unlocked=cfg["unlocked"], speed=cfg["speed"], shards=cfg["shards"],
                skin=cfg["skin"], max_level=cfg["max_level"],
                level_ratio=cfg["level_ratio"], stars=cfg["stars"],
                next_level=cfg["next_level"], next_milestone=cfg["next_milestone"],
                upgrade_cost=cfg["upgrade_cost"],
                milestone_level=cfg["milestone_level"],
                milestone_cost=cfg["milestone_cost"],
                total_pod_speed=max([s["total_speed"] for s in slots] or [cfg["speed"]]),
                pet_hatch_bonus=float(mods.get("hatch_bonus", 0.0)) * 100.0,
                speed_cap=HATCH_SPEED_CAP,
                nest=nest, basket_count=egg_count,
                basket_eggs=basket_eggs,
                basket_capacity=int(nest["capacity"]),
                basket_full=(egg_count >= int(nest["capacity"])),
                pending_count=len(pending), queue_count=sum(s["queue_count"] for s in slots),
                care_date="", care_used=0, care_limit=0, care_remaining=0,
            ),
            slots=slots, inventory=inventory, care_items=care_items,
            feed_items=feed_items,
            pending=pending, pending_count=len(pending),
            pets=pets, incubation_mods=mods,
            now=now, egg_count=egg_count,
            meet_drops=self._meet_drop_state(meet_drop_rows),
        )


    def load(self, created: bool = False, advance: bool = True) -> Dict:
        """页面加载：优先走单快照，失败才退回原来的逐条读取。"""
        try:
            state = self._load_fast(created=created, advance=advance)
            if state is not None:
                return state
        except Exception as exc:
            print("incubation fast load:", exc)
        return self._load_sequential(created=created, advance=advance)

    def _read_snapshot(self):
        """一次取回页面需要的十份只读事实；失败返回 None。"""
        queries = room_snapshot_queries(self.user_id)
        keys = ("room_full", "slots_full", "queue", "stock",
                "pending", "meet_drops", "items", "pets", "talents", "care_events")

        def _assembled(rows):
            if rows is not None and len(rows) == len(queries):
                return dict(zip(keys, rows))
            return None

        cache_reader = getattr(self.db, "take_prefetched_many", None)
        if callable(cache_reader):
            try:
                cached = _assembled(cache_reader(queries))
            except Exception:
                cached = None
            if cached is not None:
                return cached

            # 冷启动没命中进镇预热时，把同一批查询走“预取”通道：
            # 网络往返次数不变，但结果会留在池里，第二次打开页面直接命中，
            # 不会再出现“第一次用完缓存、第二次又等两三秒”的落差。
            prefetcher = getattr(self.db, "prefetch_readonly", None)
            if callable(prefetcher):
                try:
                    prefetcher(queries, 30.0)
                    cached = _assembled(cache_reader(queries))
                except Exception:
                    cached = None
                if cached is not None:
                    return cached

        rows = self._multi_query_rows(queries)
        return _assembled(rows)

    def _read_post_advance_snapshot(self):
        """产蛋/破壳/修理到点后，只补读会变的七份数据。"""
        queries = [
            (SQL_ROOM_FULL, (self.user_id,)),
            (SQL_SLOTS_FULL, (self.user_id,)),
            (SQL_QUEUE_FULL, (self.user_id,)),
            (SQL_PENDING_FULL, (self.user_id,)),
            (SQL_MEET_DROPS, (self.user_id,)),
            (SQL_EGG_STOCK, (self.user_id,)),
            (SQL_ITEMS_ALL, (self.user_id, self.user_id)),
        ]
        rows = self._multi_query_rows(queries)
        if rows is None:
            return None
        keys = ("room_full", "slots_full", "queue", "pending", "meet_drops",
                "stock", "items")
        return dict(zip(keys, rows))

    def _load_fast(self, created: bool = False, advance: bool = True):
        """单快照加载；首次建房/缺槽位时返回 None 交给顺序版处理。"""
        snap = self._read_snapshot()
        if snap is None or not snap["room_full"]:
            return None
        if not snap["slots_full"]:
            self._ensure_slots()
            return None

        item_rows = snap["items"]
        self._seed_egg_ids_from_items(item_rows)
        pets, mods = self._pet_snapshot(snap["pets"], snap["talents"])
        care_map = self._active_care_map(snap["care_events"])
        now = self.now_fn()

        quantities = {}
        for row in item_rows:
            if str(row[0]) != "孵化蛋":
                continue
            quantity = int(row[4] or 0)
            if quantity <= 0:
                continue
            name = str(row[2])
            key = next((k for k, meta in EGG_TYPES.items() if meta["name"] == name), None)
            if key is None:
                continue
            item_id = int(row[1])
            quantities[item_id] = dict(item_id=item_id, key=key, name=name,
                                       quality=str(row[3]), quantity=quantity)

        stock_statements = []
        if quantities:
            stock_eggs, stock_statements = self._sync_stock(
                quantities, snap["slots_full"], snap["stock"], defer=True)
        else:
            stock_eggs = self._stock_rows_to_dicts(snap["stock"])

        advance_statements = []
        changed = False
        if advance:
            changed = self._advance(
                pets=pets, mods=mods,
                source_rows=([_room_advance_from_full(snap["room_full"][0])],
                             _slots_advance_from_full(snap["slots_full"]),
                             snap["queue"], self._stock_dicts_to_rows(stock_eggs)),
                statements_out=advance_statements, now=now)
        statements = list(advance_statements) if changed else list(stock_statements)
        if not changed:
            statements.extend(advance_statements)
        if statements:
            self._batch(statements)

        if changed:
            post = self._read_post_advance_snapshot()
            if post is None or not post["room_full"]:
                return None
            state = self._build_state(
                post["room_full"][0], post["slots_full"], post["queue"],
                post["pending"], post["items"],
                self._stock_rows_to_dicts(post["stock"]),
                pets, mods, care_map, created, self.now_fn(),
                meet_drop_rows=post["meet_drops"])
            self._remember_settle_source(
                state, post["room_full"], post["slots_full"],
                post["queue"], post["stock"])
            return state
        state = self._build_state(
            snap["room_full"][0], snap["slots_full"], snap["queue"],
            snap["pending"], item_rows, stock_eggs,
            pets, mods, care_map, created, now,
            meet_drop_rows=snap["meet_drops"])
        self._remember_settle_source(
            state, snap["room_full"], snap["slots_full"],
            snap["queue"], self._stock_dicts_to_rows(stock_eggs))
        return state

    def _remember_settle_source(self, state, room_full, slots_full, queue, stock):
        """记住这次加载的结算源行；页面 state 没换过时结算可直接复用。"""
        self._settle_state = state
        self._settle_source = (
            [_room_advance_from_full(room_full[0])] if room_full else [],
            _slots_advance_from_full(slots_full),
            queue,
            stock,
        )
        self._settle_source_at = time.monotonic()

    def _settle_source_for(self, state):
        # 超过一分钟就不敢再信：期间别的设备可能改过队列/蛋篮，宁可重读 4 条。
        if (state is not None and state is self._settle_state
                and self._settle_source
                and time.monotonic() - getattr(self, "_settle_source_at", 0.0) <= 60.0):
            return self._settle_source
        return None

    def _load_sequential(self, created: bool = False, advance: bool = True) -> Dict:
        """v7 读取：先补算离线产蛋/孵化，再组装页面状态。

        advance=False 用于前台确认窗打开时只读刷新：此时不推进产蛋/孵化，
        避免后台结算在玩家确认前改掉耐久、修理次数或按钮状态。
        """
        self._prefetch_room_data()
        rows = self._query(
            "SELECT user_id FROM incubation_rooms WHERE user_id = ?",
            (self.user_id,))
        if not rows:
            self._create_room()
            return self._load_sequential(created=True, advance=advance)
        self._ensure_stock_from_items()
        if advance:
            self._advance()

        rows = self._query(
            "SELECT room_level, fragments, selected_slot, starter_granted, care_kit_granted, "
            "last_production_at, nest_durability, "
            "nest_fixture_lifesource_owned, nest_fixture_lifesource_durability, "
            "nest_fixture_eggdraw_owned, nest_fixture_eggdraw_durability, "
            "nest_fixture_cleansand_owned, nest_fixture_cleansand_durability, "
            "nest_fixture_bell_owned, nest_fixture_bell_durability, "
            "nest_fixture_lifesource_repairs, nest_fixture_eggdraw_repairs, "
            "nest_fixture_cleansand_repairs, nest_fixture_bell_repairs, "
            "nest_fixture_lifesource_refined, nest_fixture_eggdraw_refined, "
            "nest_fixture_cleansand_refined, nest_fixture_bell_refined, "
            "nest_repair_pause_started_at, nest_repair_pause_until, "
            "nest_fixture_lifesource_repair_started_at, "
            "nest_fixture_lifesource_repair_until, nest_fixture_lifesource_repair_target, "
            "nest_fixture_eggdraw_repair_started_at, "
            "nest_fixture_eggdraw_repair_until, nest_fixture_eggdraw_repair_target, "
            "nest_fixture_cleansand_repair_started_at, "
            "nest_fixture_cleansand_repair_until, nest_fixture_cleansand_repair_target, "
            "nest_fixture_bell_repair_started_at, "
            "nest_fixture_bell_repair_until, nest_fixture_bell_repair_target, "
            "egg_liquid, slot_gift_2_granted, slot_gift_3_granted "
            "FROM incubation_rooms WHERE user_id = ?",
            (self.user_id,))
        if not rows:
            return {}
        room_row = rows[0]
        level = clamp_room_level(room_row[0])
        cfg = room_config(level)
        nest = egg_nest_config(level, self.time_scale)
        selected = int(room_row[2] or 1)
        now = self.now_fn()
        pets, mods = self._pet_snapshot()
        mouse_equipped = any(p["zodiac"] == 1 for p in pets)
        care_map = self._active_care_map()

        nest_bonus = int(mods.get("endurance_cap", 0) or 0)
        nest_max = nest_durability_max(nest_bonus)
        repair_bonus = nest_repair_bonus(mods.get("repair_bonus", 0.0))
        fixtures = {}
        for index, meta in enumerate(NEST_FIXTURES):
            key = meta["key"]
            owned = bool(int(room_row[7 + index * 2] or 0))
            raw = room_row[8 + index * 2]
            value = (nest_max if raw is None
                     else max(0, min(nest_max, int(raw))))
            repairs_used = max(0, int(room_row[15 + index] or 0))
            refined = bool(int(room_row[19 + index] or 0))
            repair_started = _parse_time(room_row[25 + index * 3])
            repair_until = _parse_time(room_row[26 + index * 3])
            try:
                repair_target = max(0, min(nest_max, int(room_row[27 + index * 3] or 0)))
            except (TypeError, ValueError):
                repair_target = 0
            repairing = bool(repair_until and repair_until > now)
            if not repairing:
                repair_started = None
                repair_until = None
                repair_target = 0
            remaining = (max(0, int(math.ceil((repair_until - now).total_seconds())))
                         if repairing else 0)
            quote = nest_repair_quote(key, value, nest_max, repair_bonus,
                                      self.repair_time_scale)
            depleted = (not repairing
                        and nest_fixture_depleted(repairs_used, value, owned))
            refinable = nest_fixture_refinable(repairs_used, owned, refined, repairing)
            display_name = (f"废弃·{meta['name']}" if depleted else
                            f"{meta['name']}（已炼化）" if refined else meta["name"])
            fixtures[key] = dict(
                key=key, name=meta["name"], display_name=display_name,
                short=meta["short"], accent=meta["accent"], desc=meta["desc"],
                owned=owned, refined=refined, depleted=depleted,
                refinable=refinable, repairing=repairing,
                repair_started_at=repair_started, repair_until=repair_until,
                repair_target=repair_target, repair_remaining_seconds=remaining,
                repair_seconds=int(quote["seconds"]),
                repair_minutes=round(float(quote["minutes"]), 1),
                repair_cost=int(quote["cost"]),
                repair_restore=int(quote["restore"]),
                repair_bonus=repair_bonus,
                repair_bonus_pct=round(repair_bonus * 100.0, 1),
                durability=value, durability_max=nest_max,
                ratio=(value / float(nest_max) if nest_max else 0.0),
                repairs_used=repairs_used,
                repairs_left=max(0, NEST_FIXTURE_REPAIR_LIMIT - repairs_used),
                repair_limit=NEST_FIXTURE_REPAIR_LIMIT,
            )
        nest_durability = min(item["durability"] for item in fixtures.values())
        missing = [item["display_name"] for item in fixtures.values()
                   if not item["owned"]]
        depleted_keys = [item["key"] for item in fixtures.values()
                         if item["depleted"]]
        broken_keys = [item["name"] for item in fixtures.values()
                       if item["owned"] and not item["depleted"]
                       and item["durability"] <= 0]
        low_keys = [item["name"] for item in fixtures.values()
                    if item["owned"] and not item["depleted"]
                    and 0 < item["durability"]
                    < NEST_MIN_PRODUCTION_DURABILITY]
        repairing_keys = [item["key"] for item in fixtures.values()
                          if item["repairing"]]
        pause_start = _parse_time(room_row[23])
        pause_until = _parse_time(room_row[24])
        allowed_qualities = nest_allowed_qualities(nest_durability)
        last_prod = _parse_time(room_row[5])
        nest.update(
            durability=nest_durability,
            durability_max=nest_max,
            endurance_bonus=nest_bonus,
            repair_bonus=repair_bonus,
            repair_bonus_pct=round(repair_bonus * 100.0, 1),
            repairing=bool(repairing_keys),
            repairing_keys=repairing_keys,
            repair_pause_started_at=pause_start,
            repair_pause_until=pause_until,
            wear_per_egg=NEST_WEAR_PER_EGG,
            wear_by_quality=dict(NEST_WEAR_BY_QUALITY),
            wear_ranges={key: tuple(value) for key, value in NEST_WEAR_RANGES.items()},
            min_production_durability=NEST_MIN_PRODUCTION_DURABILITY,
            allowed_qualities=allowed_qualities,
            quality_cap=(allowed_qualities[-1] if allowed_qualities else None),
            quality_cap_text=nest_quality_cap_text(nest_durability),
            repair_cost=nest_repair_cost_for_fixtures(fixtures, nest_max),
            repair_items=nest_repair_items_for_fixtures(fixtures, nest_max),
            repair_restore=NEST_REPAIR_RESTORE,
            fixtures=[fixtures[meta["key"]] for meta in NEST_FIXTURES],
            fixture_count=len(fixtures),
            repair_limit=NEST_FIXTURE_REPAIR_LIMIT,
            missing=missing,
            missing_keys=[item["key"] for item in fixtures.values() if not item["owned"]],
            refined_keys=[item["key"] for item in fixtures.values() if item["refined"]],
            refinable_keys=[item["key"] for item in fixtures.values()
                            if item["refinable"]],
            depleted=([item["display_name"] for item in fixtures.values()
                       if item["depleted"]]),
            depleted_keys=depleted_keys,
            broken_keys=[item["key"] for item in fixtures.values()
                         if item["owned"] and not item["depleted"]
                         and item["durability"] <= 0],
            low_keys=[item["key"] for item in fixtures.values()
                      if item["owned"] and not item["depleted"]
                      and 0 < item["durability"]
                      < NEST_MIN_PRODUCTION_DURABILITY],
            state=("missing" if missing else "depleted" if depleted_keys
                   else "repairing" if repairing_keys
                   else "broken" if broken_keys
                   else "low" if low_keys else "running"),
            last_production_at=last_prod,
            next_production_at=(last_prod + timedelta(seconds=nest["interval_seconds"])
                                if last_prod else None),
        )
        base_chances = dict(nest.get("quality_chances") or {})
        weights = {key: max(0.0, float(base_chances.get(key, 0.0) or 0.0))
                   for key in allowed_qualities}
        total_weight = sum(weights.values())
        nest["effective_quality_chances"] = (
            {key: value / total_weight for key, value in weights.items()}
            if total_weight > 0 else {}
        )

        slot_rows = self._query(
            "SELECT slot, pod_tier, egg_item_id, egg_uid, egg_serial, started_at, finish_at, "
            "obtained_at, care_count, care_day, care_today, care_event_date, care_event_count, "
            "care_state, care_state_started, care_state_until, egg_quality, zodiac, "
            "care_event_total, last_care_event_at "
            "FROM incubation_slots WHERE user_id = ? ORDER BY slot", (self.user_id,))
        if not slot_rows:
            self._ensure_slots()
            slot_rows = self._query(
                "SELECT slot, pod_tier, egg_item_id, egg_uid, egg_serial, started_at, finish_at, "
                "obtained_at, care_count, care_day, care_today, care_event_date, care_event_count, "
                "care_state, care_state_started, care_state_until, egg_quality, zodiac, "
                "care_event_total, last_care_event_at "
                "FROM incubation_slots WHERE user_id = ? ORDER BY slot", (self.user_id,))

        queue_rows = self._query(
            "SELECT pod_slot, position, egg_uid, item_id, egg_key, serial, quality, zodiac, "
            "obtained_at, care_count, care_event_count, last_care_event_at, created_at "
            "FROM incubation_queue WHERE user_id = ? ORDER BY pod_slot, position",
            (self.user_id,))
        queues = {1: [], 2: [], 3: []}
        for row in queue_rows:
            key = str(row[4])
            if key not in EGG_TYPES:
                continue
            egg = dict(EGG_TYPES[key])
            egg.update(egg_uid=str(row[2]), item_id=int(row[3]), egg_key=key,
                       position=int(row[1] or 0),
                       serial=int(row[5] or 0), quality=str(row[6] or egg["quality"]),
                       zodiac=int(row[7] or EGG_ZODIAC_UNKNOWN),
                       obtained_at=_parse_time(row[8]) or now,
                       care_count=int(row[9] or 0),
                       care_event_count=int(row[10] or 0),
                       last_care_event_at=row[11],
                       created_at=_parse_time(row[12]) if len(row) > 12 else None)
            queues.setdefault(int(row[0]), []).append(egg)

        pending_rows = self._query(
            "SELECT id, egg_uid, item_id, egg_key, serial, quality, zodiac, source_slot, "
            "obtained_at, completed_at, spoil_started_at, care_count, care_event_count, "
            "last_care_event_at, grove_only, intimacy, mood, irritation "
            "FROM incubation_pending WHERE user_id = ? ORDER BY completed_at",
            (self.user_id,))
        meet_drop_rows = self._query(SQL_MEET_DROPS, (self.user_id,))
        pending = []
        pending_by_slot = {}
        claimable_by_slot = {}
        for row in pending_rows:
            key = str(row[3])
            if key not in EGG_TYPES:
                continue
            completed_at = _parse_time(row[9]) or now
            spoil_started = _parse_time(row[10]) or completed_at
            spoil_at = spoil_started + timedelta(days=spoil_days(key))
            egg = dict(EGG_TYPES[key])
            egg.update(egg_uid=str(row[1]), item_id=int(row[2]), egg_key=key,
                       serial=int(row[4] or 0), quality=str(row[5] or egg["quality"]),
                       zodiac=int(row[6] or EGG_ZODIAC_UNKNOWN),
                       obtained_at=_parse_time(row[8]) or completed_at,
                       completed_at=completed_at, spoil_at=spoil_at,
                       spoiled=now >= spoil_at,
                       spoil_remain=max(0, int((spoil_at - now).total_seconds())),
                       care_count=int(row[11] or 0),
                       care_event_count=int(row[12] or 0),
                       last_care_event_at=row[13],
                       # 10 分钟领取保护期：即使快照是在写库前读的，组装状态时
                       # 也按 completed_at 判定，避免页面继续显示已该入谷的灵宠。
                       grove_only=(bool(row[14]) or
                                   (now >= completed_at + timedelta(
                                       minutes=INCUBATION_CLAIM_GRACE_MINUTES))),
                       intimacy=max(0, min(100, int(row[15] or 0))),
                       rapport=max(0, min(RAPPORT_MAX, int(row[16] or 0))),
                       # 新规则：照料事件只属于孵化中的蛋。已经破壳的蛋即使
                       # 还留着未到期的 slot 事件，也不能把事件挂到待领队列。
                       active_care=None,
                       pending_id=int(row[0]),
                       source_slot=(int(row[7]) if row[7] is not None else None))
            pending.append(egg)
            if egg["source_slot"]:
                pending_by_slot[egg["source_slot"]] = pending_by_slot.get(egg["source_slot"], 0) + 1
                if not egg["grove_only"] and not egg["spoiled"]:
                    claimable_by_slot[egg["source_slot"]] = (
                        claimable_by_slot.get(egg["source_slot"], 0) + 1)

        inventory = self._inventory(slot_rows)
        care_items = self._care_inventory()
        feed_items = self._feed_inventory()

        slots = []
        for index in range(3):
            slot_no = index + 1
            row = next((item for item in slot_rows if int(item[0]) == slot_no), None)
            pod_tier = int(row[1]) if row else 1
            pod = POD_TIERS.get(pod_tier, POD_TIERS[1])
            egg_id = int(row[2]) if row and row[2] is not None else None
            egg_uid = str(row[3]) if row and row[3] else None
            egg_serial = int(row[4]) if row and row[4] is not None else None
            started = _parse_time(row[5]) if row else None
            finish = _parse_time(row[6]) if row else None
            obtained = _parse_time(row[7]) if row and row[7] else None
            care_count = int(row[8] or 0) if row else 0
            # 照料事件上限按“这一颗蛋”计算；care_event_total 是跨蛋的累计
            # 审计数，不能拿来当当前蛋的已用次数，否则换蛋后会直接顶满上限。
            event_total = int(row[12] or 0) if row else 0
            egg_key = self._egg_key_for_id(egg_id, inventory)
            egg = dict(EGG_TYPES.get(egg_key)) if egg_key else None
            if egg is not None and egg_uid:
                egg.update(egg_uid=egg_uid, serial=egg_serial, obtained_at=obtained,
                           quality=str(row[16] or egg["quality"]),
                           zodiac=int(row[17] or EGG_ZODIAC_UNKNOWN),
                           care_count=care_count, care_event_count=event_total)
            unlock_level = int(SLOT_UNLOCK_LEVELS.get(slot_no, 1))
            unlocked = level >= unlock_level
            if not unlocked:
                state, remain, progress = "locked", 0, 0.0
            elif not egg_id:
                # 破壳灵宠已落库、但仓里没有在孵蛋时，仓位仍显示“完成待领”，
                # 不能当成空仓，否则 10 分钟领取期内的灵宠会看不见。
                state = ("complete" if claimable_by_slot.get(slot_no)
                         else "empty")
                remain, progress = 0, (1.0 if state == "complete" else 0.0)
            elif finish and now < finish:
                state = "incubating"
                remain = max(0, int((finish - now).total_seconds()))
                total = max(1, int((finish - started).total_seconds()) if started else 1)
                progress = max(0.0, min(1.0, 1.0 - remain / total))
            else:
                state, remain, progress = "complete", 0, 1.0

            active_care = care_map.get(egg_uid) if egg_uid and state == "incubating" else None
            care_state_until = ((active_care or {}).get("until")
                                or (_parse_time(row[15]) if row and not active_care else None))
            care_cooldown_until = care_state_until if not active_care else None
            care_cap = (egg_event_limit(
                egg_key, mouse_equipped,
                care_cap_bonus=mods.get("care_cap_bonus")) if egg_key else 1)
            ticket_view = self._care_ticket_view(
                progress, care_cap, event_total, egg_uid, active_care)
            total_speed = min(HATCH_SPEED_CAP, cfg["speed"] + float(pod["speed"])
                              + float(mods.get("hatch_bonus", 0.0)) * 100.0)
            queue_max = pod_queue_capacity(pod_tier)
            slot_queue = queues.get(slot_no, [])
            slots.append(dict(
                slot=slot_no, pod_tier=pod_tier, pod=pod, unlocked=unlocked,
                unlock_level=unlock_level, egg_id=egg_id, egg_key=egg_key, egg=egg,
                egg_uid=egg_uid, egg_serial=egg_serial, state=state,
                remain=remain, progress=progress, started_at=started, finish_at=finish,
                obtained_at=obtained, spoil_at=None, spoiled=False, spoil_remain=0,
                care_count=care_count, care_day="", care_today=0,
                care_cap=care_cap, care_event_date=None,
                care_event_count=ticket_view["used"], care_event_limit=care_cap,
                care_state=(active_care or {}).get("key"),
                care_state_started=(active_care or {}).get("started_at"),
                care_state_until=care_state_until, active_care=active_care,
                care_cooldown_until=care_cooldown_until,
                **ticket_view,
                queue=slot_queue[:queue_max],
                queue_count=len(slot_queue), queue_max=queue_max,
                queue_overflow=max(0, len(slot_queue) - queue_max),
                queue_last_position=max(
                    [int(egg.get("position") or 0) for egg in slot_queue] or [0]),
                pending_count=pending_by_slot.get(slot_no, 0),
                total_speed=total_speed,
                pet_speed=float(mods.get("hatch_bonus", 0.0)) * 100.0,
                selected=(selected == slot_no), selected_state=(selected == slot_no),
            ))

        egg_count = sum(len(item.get("eggs", ())) for item in inventory.values())
        basket_eggs = []
        for item in inventory.values():
            basket_eggs.extend(item.get("eggs") or ())
        basket_eggs.sort(key=lambda egg: (
            {"normal": 0, "silver": 1, "gold": 2}.get(
                str(egg.get("egg_key") or ""), 9),
            int(egg.get("serial") or 0),
            str(egg.get("egg_uid") or "")))
        return dict(
            user_id=self.user_id, created=created,
            room=dict(
                level=level, fragments=int(room_row[1] or 0), selected_slot=selected,
                slot_gift_granted={
                    2: bool(int(room_row[38] or 0)),
                    3: bool(int(room_row[39] or 0)),
                },
                repair_items=self._repair_inventory(),
                starter_granted=bool(room_row[3]), care_kit_granted=bool(room_row[4]),
                last_production_at=_parse_time(room_row[5]),
                unlocked=cfg["unlocked"], speed=cfg["speed"], shards=cfg["shards"],
                skin=cfg["skin"], max_level=cfg["max_level"],
                level_ratio=cfg["level_ratio"], stars=cfg["stars"],
                next_level=cfg["next_level"], next_milestone=cfg["next_milestone"],
                upgrade_cost=cfg["upgrade_cost"],
                milestone_level=cfg["milestone_level"],
                milestone_cost=cfg["milestone_cost"],
                total_pod_speed=max([s["total_speed"] for s in slots] or [cfg["speed"]]),
                pet_hatch_bonus=float(mods.get("hatch_bonus", 0.0)) * 100.0,
                speed_cap=HATCH_SPEED_CAP,
                nest=nest, basket_count=egg_count,
                basket_eggs=basket_eggs,
                basket_capacity=int(nest["capacity"]),
                basket_full=(egg_count >= int(nest["capacity"])),
                pending_count=len(pending), queue_count=sum(s["queue_count"] for s in slots),
                care_date="", care_used=0, care_limit=0, care_remaining=0,
            ),
            slots=slots, inventory=inventory, care_items=care_items,
            feed_items=feed_items,
            pending=pending, pending_count=len(pending),
            pets=pets, incubation_mods=mods,
            now=now, egg_count=egg_count,
            meet_drops=self._meet_drop_state(meet_drop_rows),
        )

    def _inventory(self, slot_rows=None, egg_rows=None, stock=None) -> Dict[int, Dict]:
        rows = egg_rows if egg_rows is not None else self._query(
            SQL_EGG_INVENTORY, (self.user_id, "孵化蛋"))
        quantities = {}
        for row in rows:
            item_id, name, quality, quantity = int(row[0]), str(row[1]), str(row[2]), int(row[3])
            key = next((k for k, meta in EGG_TYPES.items() if meta["name"] == name), None)
            if key is None:
                continue
            quantities[item_id] = dict(item_id=item_id, key=key, name=name,
                                       quality=quality, quantity=quantity)
        if not quantities:
            # 没有蛋时不必再查单蛋库存：省一次云端往返，进入孵化室更快。
            return {}
        if stock is None:
            stock = self._sync_stock(quantities, slot_rows)
        now = self.now_fn()
        for egg in stock:
            obtained = _parse_time(egg.get("obtained_at") or egg.get("created_at")) or now
            # 蛋篮里的蛋不腐烂；只有完成破壳入「破壳待领」后才开始 30 天计时。
            egg.update(obtained_at=obtained, spoil_at=None, spoiled=False,
                       spoil_remain=0,
                       care_count=int(egg.get("care_count", 0) or 0),
                       care_event_count=int(egg.get("care_event_count", 0) or 0))
        result = {}
        for item_id, item in quantities.items():
            eggs = sorted([e for e in stock if e["item_id"] == item_id],
                          key=lambda e: e["serial"])
            meta = EGG_TYPES[item["key"]]
            result[item_id] = dict(
                item, quantity=len(eggs), eggs=eggs, egg_quality=meta["quality"],
                **{k: meta[k] for k in ("minutes", "shards", "tier_required", "accent", "color")})
        return result

    @staticmethod
    def _meet_drop_state(rows) -> List[Dict]:
        """把未拾取掉落行转成页面可用的浮岛物件。"""
        drops = []
        for row in (rows or ()):
            try:
                drops.append(dict(
                    id=int(row[0]), drop_uid=str(row[1]), egg_uid=str(row[2]),
                    pet_name=str(row[3] or ""), zodiac=int(row[4] or 0),
                    item_id=int(row[5]), quantity=max(1, int(row[6] or 1)),
                    created_at=str(row[7] or ""),
                    item_name=str(row[8] or DEATH_DROP_ITEM_NAME),
                ))
            except (TypeError, ValueError, IndexError):
                continue
        return drops

    def _feed_inventory(self, rows=None) -> Dict[str, Dict]:
        """觅宠境喂养与结缘道具库存；三阶段套装 + 通用铃 + 2 件信物都返回。

        rows 来自 SQL_ITEMS_ALL 时已经合并过 user_items 与 pet_item_stock；
        兜底路径只读 user_items，这里再补一次新库存，避免暖巢发的灵犀铃
        在觅宠境显示为 0。
        """
        result = {}
        for name, meta in list(ITEMS.items()) + list(BOND_ITEMS.items()):
            result[name] = dict(meta, name=name, item_id=0, quantity=0, owned=False)
        if rows is None:
            rows = self._query(SQL_CARE_INVENTORY, (self.user_id, "灵宠道具"))
            try:
                stock_rows = self._query(
                    "SELECT i.id, i.name, SUM(s.quantity) FROM pet_item_stock s "
                    "JOIN items i ON i.id = s.item_id "
                    "WHERE s.user_id = ? AND i.category = '灵宠道具' "
                    "AND s.quantity > 0 GROUP BY i.id, i.name",
                    (self.user_id,))
            except Exception:
                stock_rows = ()
            rows = list(rows or ()) + [
                (int(row[0]), str(row[1]), int(row[2] or 0))
                for row in (stock_rows or ())
            ]
        for row in rows or ():
            name = str(row[1])
            entry = result.get(name)
            if entry is None:
                continue
            quantity = max(0, int(row[2] or 0))
            total = int(entry.get("quantity") or 0) + quantity
            entry.update(item_id=int(row[0]) or int(entry.get("item_id") or 0),
                         quantity=total, owned=total > 0)
        return result

    def _care_inventory(self, rows=None) -> Dict[str, Dict]:
        """孵化辅助道具库存；按 CARE_ITEMS 的 key 聚合，没拥有也返回 0。"""
        result = {}
        for key, meta in CARE_ITEMS.items():
            result[key] = dict(meta, item_id=self.care_item_ids.get(key),
                               quantity=0, owned=False)
        if rows is None:
            rows = self._query(SQL_CARE_INVENTORY, (self.user_id, "孵化道具"))
        by_name = {meta["name"]: key for key, meta in CARE_ITEMS.items()}
        for row in rows:
            key = by_name.get(str(row[1]))
            if key is None:
                continue
            quantity = max(0, int(row[2] or 0))
            result[key].update(item_id=int(row[0]), quantity=quantity, owned=quantity > 0)
        return result

    @staticmethod
    def _stock_rows_to_dicts(rows) -> List[Dict]:
        return [
            dict(egg_uid=str(row[0]), item_id=int(row[1]), egg_key=str(row[2]),
                 serial=int(row[3]),
                 quality=str(row[4] or EGG_TYPES.get(str(row[2]), {}).get("quality", "normal")),
                 zodiac=int(row[5] or EGG_ZODIAC_UNKNOWN), created_at=row[6], obtained_at=row[7],
                 care_count=int(row[8] or 0), care_event_count=int(row[9] or 0),
                 last_care_event_at=row[10])
            for row in rows
        ]

    @staticmethod
    def _stock_dicts_to_rows(stock) -> List[Tuple]:
        """把内存里的单蛋库存还原成 _advance 期望的 SQL 行顺序。"""
        return [
            (egg.get("egg_uid"), egg.get("item_id"), egg.get("egg_key"),
             egg.get("serial"), egg.get("quality"), egg.get("zodiac"),
             egg.get("created_at"), egg.get("obtained_at"),
             egg.get("care_count", 0), egg.get("care_event_count", 0),
             egg.get("last_care_event_at"))
            for egg in (stock or ())
        ]

    def _egg_serial_floor(self) -> Dict[tuple, int]:
        """返回每个“蛋种 + 领取日期”已经用过的最大编号。

        编号按天分组，但高水位要包含历史记录；否则同一天蛋全部收走后，
        新蛋会重新从 01 发，历史记录里就会出现两个同日期同编号。
        """
        try:
            rows = self._query(SQL_EGG_SERIAL_MAX, (self.user_id,) * 5)
        except Exception as exc:
            print("incubation egg serial floor:", exc)
            return {}
        floor = {}
        for row in rows:
            if not row or not row[0]:
                continue
            floor[(str(row[0]), str(row[1] or ""))] = int(row[2] or 0)
        return floor

    def _sync_stock(self, quantities: Dict[int, Dict], slot_rows=None, stock_rows=None,
                    defer: bool = False):
        """让每枚蛋在 incubation_egg_stock 中有独立编号。

        user_items.quantity 仍是背包总量；stock 是孵化室的单枚蛋镜像。
        两边数量不一致时按差额补齐/清理，避免刷新后出现“堆叠蛋”。
        stock_rows 可由页面快照传入；defer=True 时只返回 (stock, statements)，
        由调用方和产蛋写库合并成一个 batch。
        """
        rows = stock_rows if stock_rows is not None else self._query(
            SQL_EGG_STOCK, (self.user_id,))
        stock = self._stock_rows_to_dicts(rows)
        stock_counts = {}
        for egg in stock:
            stock_counts[egg["item_id"]] = stock_counts.get(egg["item_id"], 0) + 1

        statements = []
        serial_floor = None
        max_serial = {}
        for egg in stock:
            day = _egg_day_key(egg.get("obtained_at") or egg.get("created_at"))
            seen = (egg["egg_key"], day)
            max_serial[seen] = max(max_serial.get(seen, 0), egg["serial"])
        # 在孵、队列、待领和历史记录里的蛋同样按“蛋种+日期”占用编号。
        for row in (slot_rows or ()):
            key = self._egg_key_for_id(int(row[2]) if row[2] is not None else None)
            if key and row[4] is not None:
                seen = (key, _egg_day_key(row[7]))
                max_serial[seen] = max(max_serial.get(seen, 0), int(row[4]))
        for item_id, item in quantities.items():
            have = stock_counts.get(item_id, 0)
            want = int(item["quantity"])
            if have < want:
                if serial_floor is None:
                    serial_floor = self._egg_serial_floor()
                    for seen, value in serial_floor.items():
                        max_serial[seen] = max(max_serial.get(seen, 0), int(value or 0))
                for _ in range(want - have):
                    obtained_at = self._now_stamp()
                    seen = (item["key"], _egg_day_key(obtained_at))
                    serial = max_serial.get(seen, 0) + 1
                    max_serial[seen] = serial
                    egg_uid = f"{item['key']}-{serial:03d}-{uuid.uuid4().hex[:8]}"
                    quality = EGG_TYPES[item["key"]]["quality"]
                    zodiac = EGG_ZODIAC_UNKNOWN
                    statements.append((
                        "INSERT INTO incubation_egg_stock "
                        "(user_id, egg_uid, item_id, egg_key, serial, quality, zodiac, "
                        "obtained_at, created_at, care_count, care_event_count) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)",
                        (self.user_id, egg_uid, item_id, item["key"], serial,
                         quality, zodiac, obtained_at, obtained_at)))
                    stock.append(dict(egg_uid=egg_uid, item_id=item_id,
                                      egg_key=item["key"], serial=serial,
                                      quality=quality, zodiac=zodiac,
                                      created_at=obtained_at, obtained_at=obtained_at,
                                      care_count=0, care_event_count=0,
                                      last_care_event_at=None))
            elif have > want:
                stale = [e for e in stock if e["item_id"] == item_id]
                remove = stale[want:]
                for egg in remove:
                    statements.append((
                        "DELETE FROM incubation_egg_stock WHERE user_id = ? AND egg_uid = ?",
                        (self.user_id, egg["egg_uid"])))
                remove_uids = {e["egg_uid"] for e in remove}
                stock = [e for e in stock if e["egg_uid"] not in remove_uids]
        for item_id in tuple(stock_counts):
            if item_id not in quantities:
                remove_uids = {e["egg_uid"] for e in stock if e["item_id"] == item_id}
                for egg_uid in remove_uids:
                    statements.append((
                        "DELETE FROM incubation_egg_stock WHERE user_id = ? AND egg_uid = ?",
                        (self.user_id, egg_uid)))
                stock = [e for e in stock if e["egg_uid"] not in remove_uids]
        if statements and not defer:
            self._batch(statements)
        if defer:
            return stock, statements
        return stock

    def _seed_egg_ids_from_items(self, item_rows) -> None:
        """把快照里的孵化蛋/照料道具 ID 直接填进内存，避免再查 items。"""
        egg_mapping = {}
        care_mapping = {}
        care_by_name = {meta["name"]: key for key, meta in CARE_ITEMS.items()}
        for row in item_rows or ():
            category, item_id, name = str(row[0]), int(row[1]), str(row[2])
            if category == "孵化蛋":
                key = next((k for k, meta in EGG_TYPES.items()
                            if meta["name"] == name), None)
                if key is not None:
                    egg_mapping[key] = item_id
            elif category == "孵化道具":
                key = care_by_name.get(name)
                if key is not None:
                    care_mapping[key] = item_id
        if egg_mapping:
            self._egg_ids = egg_mapping
        if care_mapping:
            self._care_item_ids = care_mapping

    def _egg_key_for_id(self, egg_id: Optional[int], inventory: Optional[Dict] = None) -> Optional[str]:
        if not egg_id:
            return None
        for key, item_id in self.egg_ids.items():
            if item_id == int(egg_id):
                return key
        if inventory and int(egg_id) in inventory:
            return inventory[int(egg_id)]["key"]
        return None

    # ---------------------------------------------------------------- actions
    def _today_text(self) -> str:
        return self.now_fn().strftime("%Y-%m-%d")

    def _now_stamp(self) -> str:
        return self.now_fn().strftime("%Y-%m-%d %H:%M:%S")

    def _is_spoiled(self, slot: Dict) -> bool:
        spoil_at = slot.get("spoil_at")
        if not isinstance(spoil_at, datetime):
            egg = slot.get("egg") or {}
            spoil_at = egg.get("spoil_at")
        return bool(spoil_at and self.now_fn() >= spoil_at)

    def _spoiled_shards(self, normal_shards) -> int:
        return corrupt_shards(normal_shards, getattr(self, "rng", None))

    def _care_values(self, state: Dict) -> Tuple[int, int, int]:
        """返回 今日已用 / 每日上限 / 本蛋上限。"""
        room = state["room"]
        today = self._today_text()
        used = int(room.get("care_used", 0) or 0) if str(room.get("care_date") or "") == today else 0
        return used, daily_care_limit(room.get("level", 1)), egg_care_cap(room.get("level", 1))

    def _set_selected(self, state: Dict, slot: int) -> None:
        for current in state.get("slots", ()):
            current["selected"] = current["slot"] == int(slot)
            current["selected_state"] = current["selected"]
        state.setdefault("room", {})["selected_slot"] = int(slot)

    def save_selected(self, slot: int) -> bool:
        """只写选中槽位，供界面异步调用；不重新读整间孵化室。"""
        try:
            self.db.execute_batch(
                [("UPDATE incubation_rooms SET selected_slot = ?, updated_at = ? "
                  "WHERE user_id = ?", (int(slot), _now_text(), self.user_id))],
                retry_uncertain=True)
            self._settle_state = None
            self._settle_source = None
            return True
        except Exception as exc:
            print("incubation select persist:", exc)
            return False

    def select(self, slot: int, state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        state = state or self.load()
        target = next((s for s in state["slots"] if s["slot"] == int(slot)), None)
        if target is None:
            return False, "槽位不存在", state
        if not target["unlocked"]:
            return False, f"Lv.{target.get('unlock_level', 1)} 解锁该槽位", state
        self._batch([("UPDATE incubation_rooms SET selected_slot = ?, updated_at = ? "
                      "WHERE user_id = ?", (int(slot), _now_text(), self.user_id))])
        return True, "", self.load()

    @staticmethod
    def _find_egg_in_state(state: Dict, egg_ref):
        """从界面状态里找蛋；返回 (item, egg)。"""
        if isinstance(egg_ref, str):
            for candidate in (state.get("inventory") or {}).values():
                egg = next((e for e in candidate.get("eggs", ())
                            if e.get("egg_uid") == egg_ref), None)
                if egg is not None:
                    return candidate, egg
            return None, None
        item = (state.get("inventory") or {}).get(int(egg_ref))
        if item and item.get("eggs"):
            return item, item["eggs"][0]
        return item, None

    def _multi_query_rows(self, queries):
        """一次往返读多条互不依赖的 SQL；本地逐条。失败返回 None。

        加蛋以前走完整 load()，云端要串行等二十多次往返，实测约 5 秒。
        这里只取“这一枚蛋 + 这个仓”的少量事实，把读库压到一次往返。
        """
        cloud = getattr(self.db, "cloud", None)
        conn = None
        if cloud is not None and getattr(cloud, "use_turso", False):
            conn = getattr(cloud, "conn", None)
        elif getattr(self.db, "use_turso", False):
            # 有些入口直接传 DatabaseHandler（它自己就是云端连接），
            # 没有 cloud 中间层，不能因此把 pipeline 降级成逐条读。
            conn = getattr(self.db, "conn", None)
        if conn is not None:
            try:
                results = conn.execute_multi_query(queries)
            except Exception:
                return None
            if not isinstance(results, list) or len(results) != len(queries):
                return None
            return [result.get("rows") or [] for result in results]
        try:
            return [self._query(sql, params) for sql, params in queries]
        except Exception:
            return None

    def _fast_start_context(self, slot: int, egg_uid: str):
        """读取加蛋必需的少量事实，供界面状态直接复用。"""
        rows = self._multi_query_rows([
            ("SELECT room_level, selected_slot FROM incubation_rooms WHERE user_id = ?",
             (self.user_id,)),
            ("SELECT pod_tier, egg_uid FROM incubation_slots "
             "WHERE user_id = ? AND slot = ?", (self.user_id, int(slot))),
            ("SELECT position, egg_uid FROM incubation_queue "
             "WHERE user_id = ? AND pod_slot = ? ORDER BY position",
             (self.user_id, int(slot))),
            ("SELECT s.item_id, s.egg_key, s.serial, s.quality, s.zodiac, s.obtained_at, "
             "s.care_count, s.care_event_count, ui.quantity, i.name, s.created_at "
             "FROM incubation_egg_stock s "
             "JOIN user_items ui ON ui.user_id = s.user_id AND ui.item_id = s.item_id "
             "JOIN items i ON i.id = s.item_id "
             "WHERE s.user_id = ? AND s.egg_uid = ?", (self.user_id, egg_uid)),
            ("SELECT id, zodiac, quality, star, level, mutation, "
             "COALESCE(insignia, '') FROM pets "
             "WHERE user_id = ? AND equipped = 1", (self.user_id,)),
            ("SELECT pet_id, slot_index, talent_type, roll_pct, value_locked "
             "FROM pet_talent_slots WHERE pet_id IN "
             "(SELECT id FROM pets WHERE user_id = ? AND equipped = 1) "
             "ORDER BY pet_id, slot_index", (self.user_id,)),
        ])
        if rows is None:
            return None
        room_rows, slot_rows, queue_rows, egg_rows, pet_rows, talent_rows = rows
        if not room_rows or not slot_rows or not egg_rows:
            return None
        egg_row = egg_rows[0]
        key = str(egg_row[1])
        meta = EGG_TYPES.get(key)
        if meta is None:
            return None
        now = self.now_fn()
        egg = dict(meta)
        egg.update(
            egg_uid=egg_uid, item_id=int(egg_row[0]), egg_key=key,
            serial=int(egg_row[2] or 0),
            quality=str(egg_row[3] or meta.get("quality") or key),
            zodiac=int(egg_row[4] or EGG_ZODIAC_UNKNOWN),
            obtained_at=_parse_time(egg_row[5]) or now,
            care_count=int(egg_row[6] or 0),
            care_event_count=int(egg_row[7] or 0),
            created_at=_parse_time(egg_row[10]) if len(egg_row) > 10 else None,
        )
        item = dict(meta)
        item.update(item_id=int(egg_row[0]), key=key,
                    name=str(egg_row[9] or meta["name"]),
                    quantity=max(0, int(egg_row[8] or 0)), eggs=[egg])
        pets = []
        for row in pet_rows:
            pets.append(dict(id=int(row[0]), zodiac=int(row[1]), quality=str(row[2]),
                             star=int(row[3] or 1), level=int(row[4] or 1),
                             mutation=bool(row[5]), equipped=True,
                             insignia=(str(row[6] or "") if len(row) > 6 else "")))
        by_pet = {}
        for row in talent_rows:
            by_pet.setdefault(int(row[0]), []).append(dict(
                slot_index=int(row[1]), talent_type=str(row[2]),
                roll_pct=float(row[3] or 100), value_locked=bool(row[4])))
        if pets:
            for pet in pets:
                pet["talents"] = by_pet.get(pet["id"], [])
            counts = {"normal": 0, "silver": 0, "gold": 0}
            for pet in pets:
                counts[pet["quality"]] = counts.get(pet["quality"], 0) + 1
            fate_levels = {p["id"]: fate_level(p["quality"], counts.get(p["quality"], 0))
                           for p in pets}
            mods = incubation_modifiers(pets, fate_levels)
        else:
            mods = dict(hatch_bonus=0.0, repair_bonus=0.0, shard_bonus=0.0,
                        time_reduction=0.0,
                        care_cap_bonus=0, care_bonus=0.0,
                        luck_pp=0.0, endurance_cap=0,
                        endurance_fixed=0.0, endurance_pct=0.0,
                        beans_per_10=0, beans_per_egg=0,
                        exp_flat_per_round=0, pending=[])
        return dict(
            room_level=int(room_rows[0][0] or 1),
            pod_tier=int(slot_rows[0][0] or 1),
            slot_egg_uid=(str(slot_rows[0][1]) if slot_rows[0][1] else ""),
            queue_positions=[(int(row[0] or 0), str(row[1])) for row in queue_rows],
            item_id=int(egg_row[0]), item=item, egg=egg, pets=pets, mods=mods,
        )

    def _fast_start_matches(self, state: Dict, slot: int, ctx: Dict) -> bool:
        """界面状态与库里的事实一致才走快路径；任何不一致都回落到完整 load。"""
        target = next((s for s in state.get("slots", ())
                       if int(s.get("slot", 0)) == int(slot)), None)
        if target is None or int(target.get("pod_tier", 0)) != ctx["pod_tier"]:
            return False
        if int((state.get("room") or {}).get("level", 0)) != ctx["room_level"]:
            return False
        ui_queue = [(int(e.get("position") or 0), str(e.get("egg_uid") or ""))
                    for e in target.get("queue", ())]
        if ui_queue != ctx["queue_positions"]:
            return False
        if str(target.get("egg_uid") or "") != ctx["slot_egg_uid"]:
            return False
        item = (state.get("inventory") or {}).get(ctx["item_id"])
        return bool(item
                    and item.get("key") == ctx["egg"]["egg_key"]
                    and int(item.get("quantity", 0)) == int(ctx["item"].get("quantity", -1))
                    and any(e.get("egg_uid") == ctx["egg"]["egg_uid"]
                            for e in item.get("eggs", ())))

    def _start_commit(self, slot: int, item: Dict, egg: Dict, egg_quality: str,
                      target: Dict, queue: list, queue_max: int, state: Dict,
                      pets: list, mods: Dict,
                      queue_position: Optional[int] = None,
                      commit: bool = True,
                      restart: bool = False) -> Tuple[bool, str, Dict]:
        """加蛋的落库与内存回写；快路径和完整 load 路径共用。"""
        immediate = ((target["state"] == "empty" or restart)
                     and not queue)
        if not immediate and len(queue) >= queue_max:
            return False, f"这个仓的等待队列已满（{queue_max}/{queue_max}）", state
        if not immediate and queue_position is not None:
            try:
                queue_position = int(queue_position)
            except (TypeError, ValueError):
                return False, "等待队列位置无效", state
            if not 1 <= queue_position <= queue_max:
                return False, f"等待队列位置需在 1–{queue_max} 之间", state
        now = self.now_fn()
        pod = POD_TIERS[target["pod_tier"]]
        duration_sec = self._egg_duration(egg, target["pod_tier"], state["room"]["speed"], mods)
        start_at = now
        finish_at = now + timedelta(seconds=duration_sec)
        inserted_position = None
        # 每仓只留一颗蛋：新蛋进仓时，旧灵宠（若还没领）立即转觅宠境。
        # 加蛋进等待队列也算一次明确的“放入新蛋”，10 分钟保护随即结束。
        release_pending = bool(not immediate or target.get("state") == "complete")
        statements = [
            ("UPDATE user_items SET quantity = quantity - 1 "
             "WHERE user_id = ? AND item_id = ? AND quantity >= 1",
             (self.user_id, int(item["item_id"]))),
            ("DELETE FROM incubation_egg_stock WHERE user_id = ? AND egg_uid = ?",
             (self.user_id, egg["egg_uid"])),
        ]
        if release_pending:
            statements.append((
                "UPDATE incubation_pending SET grove_only = 1 "
                "WHERE user_id = ? AND source_slot = ? AND grove_only = 0",
                (self.user_id, int(slot))))
        if not immediate:
            # 队列位置就是界面上的等待位：点第 3 格就落在第 3 格，
            # 不把空位压平，也不挪动已有蛋。
            queue = sorted(queue, key=lambda entry: int(entry.get("position") or 0))
            new_entry = dict(
                egg, item_id=int(item["item_id"]), egg_key=item["key"],
                quality=egg_quality, zodiac=EGG_ZODIAC_UNKNOWN,
                serial=int(egg.get("serial") or 0), slot=int(slot), position=0,
            )
            if queue_position is None:
                position = max([int(entry.get("position") or 0) for entry in queue]
                               + [int(target.get("queue_last_position") or 0), len(queue)]) + 1
                if position > queue_max:
                    # 队尾已顶到最后一格、前面还留着玩家点出的空位：
                    # 先压回 1..N，再追加，避免新蛋落到界面看不见的位置。
                    for index, entry in enumerate(queue, start=1):
                        entry["position"] = index
                    position = len(queue) + 1
                    statements.append((
                        "DELETE FROM incubation_queue WHERE user_id = ? AND pod_slot = ?",
                        (self.user_id, int(slot))))
                    for entry in queue:
                        statements.append((
                            "INSERT INTO incubation_queue "
                            "(user_id, pod_slot, position, egg_uid, item_id, egg_key, serial, "
                            "quality, zodiac, obtained_at, care_count, care_event_count, "
                            "created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (self.user_id, int(slot), int(entry.get("position") or 0),
                             entry["egg_uid"], int(entry["item_id"]), str(entry["egg_key"]),
                             int(entry.get("serial") or 0),
                             str(entry.get("quality") or entry["egg_key"]),
                             int(entry.get("zodiac") or EGG_ZODIAC_UNKNOWN),
                             self._fmt_dt(entry.get("obtained_at") or now),
                             int(entry.get("care_count") or 0),
                             int(entry.get("care_event_count") or 0),
                             (self._dt_text(entry.get("created_at"))
                              or self._fmt_dt(entry.get("obtained_at") or now)))))
            else:
                position = int(queue_position)
                if any(int(entry.get("position") or 0) == position for entry in queue):
                    return False, f"等待位 {position} 已经有蛋了", state
                inserted_position = position
            new_entry["position"] = position
            queue.append(new_entry)
            queue.sort(key=lambda entry: int(entry.get("position") or 0))
            statements.append((
                "INSERT INTO incubation_queue "
                "(user_id, pod_slot, position, egg_uid, item_id, egg_key, serial, quality, "
                "zodiac, obtained_at, care_count, care_event_count, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.user_id, int(slot), position, egg["egg_uid"],
                 int(item["item_id"]), item["key"], int(egg["serial"] or 0),
                 egg_quality, EGG_ZODIAC_UNKNOWN,
                 self._fmt_dt(egg.get("obtained_at") or now),
                 int(egg.get("care_count") or 0),
                 int(egg.get("care_event_count") or 0),
                 (self._dt_text(egg.get("created_at"))
                  or self._fmt_dt(egg.get("obtained_at") or now)))))
        else:
            statements.extend([
                ("DELETE FROM incubation_queue WHERE user_id = ? AND egg_uid = ?",
                 (self.user_id, egg["egg_uid"])),
                ("UPDATE incubation_slots SET egg_item_id = ?, egg_uid = ?, egg_serial = ?, "
                 "obtained_at = ?, care_count = ?, care_event_count = ?, "
                 "egg_quality = ?, zodiac = ?, last_care_event_at = NULL, "
                 "care_state = NULL, care_state_started = NULL, care_state_until = NULL, "
                 "started_at = ?, finish_at = ? "
                 "WHERE user_id = ? AND slot = ?",
                 (int(item["item_id"]), egg["egg_uid"], int(egg["serial"] or 0),
                  self._fmt_dt(egg.get("obtained_at") or now), int(egg.get("care_count") or 0),
                  int(egg.get("care_event_count") or 0),
                  egg_quality, EGG_ZODIAC_UNKNOWN, self._fmt_dt(start_at),
                  self._fmt_dt(finish_at), self.user_id, int(slot))),
            ])
        statements.append((
            "UPDATE incubation_rooms SET selected_slot = ?, updated_at = ? WHERE user_id = ?",
            (int(slot), _now_text(), self.user_id)))
        affected = self._batch(statements) if commit else None
        if commit and affected and int(affected[0] or 0) <= 0:
            return False, "蛋篮数量已变化，请刷新后重试", state
        if release_pending:
            for pending_egg in state.get("pending", ()) or ():
                if not isinstance(pending_egg, dict):
                    continue
                if int(pending_egg.get("source_slot") or 0) == int(slot):
                    pending_egg["grove_only"] = True

        item["eggs"] = [e for e in item["eggs"] if e["egg_uid"] != egg["egg_uid"]]
        item["quantity"] = len(item["eggs"])
        if not item["eggs"]:
            state["inventory"].pop(int(item["item_id"]), None)
        state["egg_count"] = max(0, int(state.get("egg_count", 0)) - 1)
        # 蛋篮摘要必须跟着这枚蛋一起走，否则界面会出现“仓里有了、篮里还在”。
        basket_eggs = [e for entry in (state.get("inventory") or {}).values()
                       for e in entry.get("eggs", ())]
        self._rebuild_basket_state(state, basket_eggs, now=now)
        if immediate:
            egg_meta = dict(EGG_TYPES[item["key"]])
            event_count = int(egg.get("care_event_count") or 0)
            egg_meta.update(egg_uid=egg["egg_uid"], serial=int(egg["serial"] or 0),
                            quality=egg_quality, zodiac=EGG_ZODIAC_UNKNOWN,
                            obtained_at=egg.get("obtained_at") or now,
                            care_count=int(egg.get("care_count") or 0),
                            care_event_count=event_count)
            target.update(
                egg_id=int(item["item_id"]), egg_key=item["key"], egg=egg_meta,
                egg_uid=egg["egg_uid"], egg_serial=int(egg["serial"] or 0),
                started_at=start_at, finish_at=finish_at, obtained_at=egg_meta["obtained_at"],
                state="incubating", remain=duration_sec, progress=0.0,
                care_count=egg_meta["care_count"], care_event_count=event_count,
                care_event_limit=egg_event_limit(
                    item["key"],
                    any(p.get("zodiac") == 1 for p in pets),
                    care_cap_bonus=mods.get("care_cap_bonus")),
                total_speed=min(HATCH_SPEED_CAP, state["room"]["speed"] + pod["speed"]
                                + float(mods.get("hatch_bonus", 0.0)) * 100.0),
                active_care=None, care_state=None, care_state_started=None,
                care_state_until=None, care_cooldown_until=None,
                last_care_event_at=None,
            )
        else:
            target["queue"] = queue
            target["queue_count"] = len(queue)
            target["queue_last_position"] = int(queue[-1].get("position") or 0)
        self._set_selected(state, int(slot))
        if immediate:
            where = "开始孵化"
        elif inserted_position is not None:
            where = f"进入等待队列第 {inserted_position} 位（{len(queue)}/{queue_max}）"
        else:
            where = f"进入等待队列 {len(queue)}/{queue_max}"
        return True, f"{item['name']} #{int(egg['serial'] or 0):02d} 已{where}", state

    @staticmethod
    def _slot_ready_for_restart(target: Dict, state: Dict) -> bool:
        """完成态且本仓已有破壳记录时，允许放新蛋。

        每仓只容纳一颗蛋：新蛋入仓前，旧灵宠自动转入觅宠境。
        因此这里不再要求旧灵宠已经 grove_only；只要 pending 已落库、
        没有待处理照料事件，就可以由 start() 一并把旧灵宠送走。
        完成态但 pending 尚未落库（正在结算）仍返回 False，避免丢宠。
        """
        if not isinstance(target, dict) or target.get("state") != "complete":
            return False
        try:
            slot_no = int(target.get("slot") or 0)
        except (TypeError, ValueError):
            return False
        for egg in (state or {}).get("pending", ()) or ():
            if not isinstance(egg, dict):
                continue
            try:
                source = int(egg.get("source_slot") or 0)
            except (TypeError, ValueError):
                continue
            if source != slot_no or egg.get("spoiled") or egg.get("active_care"):
                continue
            return True
        return False

    def start(self, slot: int, egg_ref, state: Optional[Dict] = None,
              queue_position: Optional[int] = None) -> Tuple[bool, str, Dict]:
        """把蛋放进仓：空仓立即开孵，否则进该仓按仓体等级计算的等待队列。

        queue_position 为界面点中的队列格（1 起）；给定时插到该格，
        后面的蛋依次后移，不给时仍从队尾追加。
        """
        slot = int(slot)
        target = next((s for s in (state or {}).get("slots", ())
                       if int(s.get("slot", 0)) == slot), None)
        if state is not None and target is not None and not target.get("unlocked"):
            return False, "该槽位尚未解锁", state
        # 完成态但灵宠已全部进觅宠境：视作空仓，新蛋立即开孵而不是排到队尾。
        restart = (state is not None and target is not None
                   and self._slot_ready_for_restart(target, state))

        # 快路径：界面 state 与库里这一仓/这枚蛋一致就复用。
        if state is not None and target is not None:
            item, ui_egg = self._find_egg_in_state(state, egg_ref)
            if ui_egg is not None and ui_egg.get("spoiled"):
                return False, "这枚蛋已经腐败，只能收壳", state
            if item is not None and ui_egg is not None:
                ctx = self._fast_start_context(slot, str(ui_egg["egg_uid"]))
                if ctx is not None and self._fast_start_matches(state, slot, ctx):
                    item = state["inventory"].get(ctx["item_id"]) or item
                    if int(item.get("tier_required", 1)) > ctx["pod_tier"]:
                        need = POD_TIERS[item["tier_required"]]["label"]
                        return False, f"需要{need}才能放入{item['name']}", state
                    queue = list(target.get("queue") or [])
                    queue_max = pod_queue_capacity(ctx["pod_tier"])
                    egg_quality = str(ctx["egg"].get("quality")
                                      or item.get("egg_quality") or item["key"])
                    return self._start_commit(
                        slot, item, ctx["egg"], egg_quality, target, queue, queue_max,
                        state, ctx["pets"], ctx["mods"],
                        queue_position=queue_position, restart=restart)

        # 回落：没有界面 state、仓/队列已变、或快路径查询失败时，完整读一次。
        state = self.load()
        target = next((s for s in state["slots"] if s["slot"] == slot), None)
        if target is None:
            return False, "槽位不存在", state
        if not target["unlocked"]:
            return False, "该槽位尚未解锁", state
        restart = self._slot_ready_for_restart(target, state)
        item, egg = self._find_egg_in_state(state, egg_ref)
        if item is None or egg is None:
            return False, "这枚蛋已不在蛋篮里", state
        if int(item.get("tier_required", 1)) > int(target["pod_tier"]):
            need = POD_TIERS[item["tier_required"]]["label"]
            return False, f"需要{need}才能放入{item['name']}", state
        if egg.get("spoiled"):
            return False, "这枚蛋已经腐败，只能收壳", state
        queue = list(target.get("queue") or [])
        queue_max = pod_queue_capacity(target["pod_tier"])
        immediate = ((target["state"] == "empty" or restart)
                     and not queue)
        if not immediate and len(queue) >= queue_max:
            return False, f"这个仓的等待队列已满（{queue_max}/{queue_max}）", state
        pets, mods = self._pet_snapshot()
        egg_quality = str(egg.get("quality") or item.get("egg_quality") or item["key"])
        return self._start_commit(slot, item, egg, egg_quality, target, queue, queue_max,
                                  state, pets, mods,
                                  queue_position=queue_position, restart=restart)

    def preview_start(self, slot: int, egg_ref, state: Optional[Dict] = None,
                      queue_position: Optional[int] = None) -> Tuple[bool, str, Dict]:
        """给界面做“点击即入仓”的内存预演，不写库、不发请求。

        真正的 start() 仍在后台写库；这里只把这一枚蛋先搬进目标仓/队列，
        让玩家点下去马上看到变化。失败时界面会拿事务前的快照回滚。
        """
        if not isinstance(state, dict):
            return False, "孵化室状态未就绪", state or {}
        working = copy.deepcopy(state)
        target = next((s for s in working.get("slots", ())
                       if int(s.get("slot", 0)) == int(slot)), None)
        if target is None:
            return False, "槽位不存在", working
        if not target.get("unlocked"):
            return False, "该槽位尚未解锁", working
        restart = self._slot_ready_for_restart(target, working)
        item, egg = self._find_egg_in_state(working, egg_ref)
        if item is None or egg is None:
            return False, "这枚蛋已不在蛋篮里", working
        if egg.get("spoiled"):
            return False, "这枚蛋已经腐败，只能收壳", working
        if int(item.get("tier_required", 1)) > int(target.get("pod_tier", 1)):
            need = POD_TIERS[item["tier_required"]]["label"]
            return False, f"需要{need}才能放入{item['name']}", working
        queue = list(target.get("queue") or [])
        queue_max = pod_queue_capacity(target["pod_tier"])
        if (target.get("state") != "empty" and not restart) or queue:
            if len(queue) >= queue_max:
                return False, f"这个仓的等待队列已满（{queue_max}/{queue_max}）", working
        egg_quality = str(egg.get("quality") or item.get("egg_quality") or item["key"])
        return self._start_commit(
            int(slot), item, egg, egg_quality, target, queue, queue_max, working,
            working.get("pets") or [], working.get("incubation_mods") or {},
            queue_position=queue_position, commit=False, restart=restart)

    def fill_queue(self, slot: int, state: Optional[Dict] = None,
                   max_count: Optional[int] = None) -> Tuple[bool, str, Dict]:
        """把蛋篮里符合这个仓等级的蛋，一次补进空位。

        规则和单枚 ``start`` 完全一致：空仓先开孵，后面的按空位排队；
        已有蛋、已有排队、正在孵化的位置都不动，也不会把某枚蛋“拆半”。
        所有扣库存、删蛋篮、写槽位/队列放在同一个批次里，避免界面先看到
        一半成功一半失败的状态。
        """
        if not isinstance(state, dict):
            return False, "孵化室状态未就绪", state or {}
        target = next((s for s in state.get("slots", ())
                       if int(s.get("slot", 0)) == int(slot)), None)
        if target is None:
            return False, "槽位不存在", state
        if not target.get("unlocked"):
            return False, "该槽位尚未解锁", state
        if target.get("state") == "spoiled":
            return False, "这个仓正在腐败收壳，先收壳再放蛋", state

        queue = list(target.get("queue") or [])
        queue_max = pod_queue_capacity(target["pod_tier"])
        if int(target.get("queue_overflow", 0) or 0) > 0:
            return False, "这个仓的等待队列已经满了", state
        occupied = {int(entry.get("position") or 0) for entry in queue}
        open_positions = [pos for pos in range(1, queue_max + 1) if pos not in occupied]
        # 破壳后的 10 分钟保护只对“完全不操作”生效。只要玩家点了加蛋
        # （无论进仓还是排队），就按“放入新蛋”处理，旧灵宠立即进觅宠境。
        restart = self._slot_ready_for_restart(target, state)
        can_start = ((target.get("state") == "empty" or restart) and not queue)
        capacity_left = len(open_positions) + (1 if can_start else 0)
        if capacity_left <= 0:
            return False, "这个仓的等待队列已经满了", state

        pod_tier = int(target.get("pod_tier", 1))
        candidates = []
        for item in (state.get("inventory") or {}).values():
            if not isinstance(item, dict):
                continue
            try:
                required = int(item.get("tier_required", 1) or 1)
            except (TypeError, ValueError):
                required = 1
            if required > pod_tier:
                continue
            for egg in item.get("eggs") or ():
                if not isinstance(egg, dict) or egg.get("spoiled"):
                    continue
                candidates.append((required, int(egg.get("serial") or 0),
                                   int(item.get("item_id") or 0), item, egg))
        candidates.sort(key=lambda row: (row[0], row[1], row[2]))
        limit = capacity_left if max_count is None else max(1, min(int(max_count), capacity_left))
        chosen = candidates[:limit]
        if not chosen:
            return False, "蛋篮里没有符合这个仓等级的蛋", state

        now = self.now_fn()
        pod = POD_TIERS[pod_tier]
        first_item, first_egg = chosen[0][3], chosen[0][4]
        # 加蛋动作本身就会挤走本仓仍在领取保护期内的灵宠；
        # 仓里没有待领记录时这条 UPDATE 不会命中任何行。
        release_pending = True
        quantities = {}
        for _required, _serial, item_id, item, _egg in chosen:
            quantities[int(item_id)] = quantities.get(int(item_id), 0) + 1

        statements = []
        quantity_indices = []
        for item_id, quantity in quantities.items():
            quantity_indices.append(len(statements))
            statements.append((
                "UPDATE user_items SET quantity = quantity - ? "
                "WHERE user_id = ? AND item_id = ? AND quantity >= ?",
                (int(quantity), self.user_id, int(item_id), int(quantity))))
        for _required, _serial, _item_id, _item, egg in chosen:
            statements.append((
                "DELETE FROM incubation_egg_stock WHERE user_id = ? AND egg_uid = ?",
                (self.user_id, egg["egg_uid"])))
        if release_pending:
            statements.append((
                "UPDATE incubation_pending SET grove_only = 1 "
                "WHERE user_id = ? AND source_slot = ? AND grove_only = 0",
                (self.user_id, int(slot))))

        if can_start:
            duration_sec = self._egg_duration(
                first_egg, pod_tier, state["room"]["speed"],
                state.get("incubation_mods") or {})
            start_at = now
            finish_at = now + timedelta(seconds=duration_sec)
            statements.append((
                "DELETE FROM incubation_queue WHERE user_id = ? AND egg_uid = ?",
                (self.user_id, first_egg["egg_uid"])))
            statements.append((
                "UPDATE incubation_slots SET egg_item_id = ?, egg_uid = ?, egg_serial = ?, "
                "obtained_at = ?, care_count = ?, care_event_count = 0, "
                "egg_quality = ?, zodiac = ?, last_care_event_at = NULL, "
                "care_state = NULL, care_state_started = NULL, care_state_until = NULL, "
                "started_at = ?, finish_at = ? "
                "WHERE user_id = ? AND slot = ?",
                (int(first_item["item_id"]), first_egg["egg_uid"],
                 int(first_egg.get("serial") or 0),
                 self._fmt_dt(first_egg.get("obtained_at") or now),
                 int(first_egg.get("care_count") or 0),
                 str(first_egg.get("quality") or first_item.get("egg_quality") or first_item["key"]),
                 EGG_ZODIAC_UNKNOWN, self._fmt_dt(start_at), self._fmt_dt(finish_at),
                 self.user_id, int(slot))))
            rest = chosen[1:]
        else:
            rest = chosen

        placed_positions = []
        for index, (_required, _serial, _item_id, item, egg) in enumerate(rest):
            position = open_positions[index]
            placed_positions.append(position)
            statements.append((
                "INSERT INTO incubation_queue "
                "(user_id, pod_slot, position, egg_uid, item_id, egg_key, serial, quality, "
                "zodiac, obtained_at, care_count, care_event_count, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.user_id, int(slot), int(position), egg["egg_uid"],
                 int(item["item_id"]), item["key"], int(egg.get("serial") or 0),
                 str(egg.get("quality") or item.get("egg_quality") or item["key"]),
                 EGG_ZODIAC_UNKNOWN, self._fmt_dt(egg.get("obtained_at") or now),
                 int(egg.get("care_count") or 0), int(egg.get("care_event_count") or 0),
                 (self._dt_text(egg.get("created_at"))
                  or self._fmt_dt(egg.get("obtained_at") or now)))))
        statements.append((
            "UPDATE incubation_rooms SET selected_slot = ?, updated_at = ? WHERE user_id = ?",
            (int(slot), _now_text(), self.user_id)))

        affected = self._batch(statements)
        if affected and any(int(affected[index] or 0) <= 0 for index in quantity_indices):
            # 批次可能已经改了另一部分库存，失败时尽量回读权威状态，
            # 避免界面把已经扣掉的蛋又显示成还在蛋篮里。
            try:
                fresh = self.load()
            except Exception:
                fresh = state
            return False, "蛋篮数量已变化，请刷新后重试", fresh

        if release_pending:
            for pending_egg in state.get("pending", ()) or ():
                if not isinstance(pending_egg, dict):
                    continue
                if int(pending_egg.get("source_slot") or 0) == int(slot):
                    pending_egg["grove_only"] = True

        chosen_uids = {egg["egg_uid"] for _r, _s, _i, _item, egg in chosen}
        bought_by_item = {}
        for _required, _serial, item_id, item, egg in chosen:
            bought_by_item.setdefault(int(item_id), set()).add(egg["egg_uid"])
        for item_id, uids in bought_by_item.items():
            item = (state.get("inventory") or {}).get(int(item_id))
            if not isinstance(item, dict):
                continue
            item["eggs"] = [egg for egg in item.get("eggs") or ()
                            if egg.get("egg_uid") not in uids]
            item["quantity"] = len(item["eggs"])
            if not item["eggs"]:
                state["inventory"].pop(int(item_id), None)
        state["egg_count"] = max(0, int(state.get("egg_count", 0)) - len(chosen_uids))
        basket_eggs = [egg for entry in (state.get("inventory") or {}).values()
                       for egg in entry.get("eggs", ())]
        self._rebuild_basket_state(state, basket_eggs, now=now)

        if can_start:
            egg_quality = str(first_egg.get("quality")
                              or first_item.get("egg_quality") or first_item["key"])
            egg_meta = dict(EGG_TYPES[first_item["key"]])
            egg_meta.update(egg_uid=first_egg["egg_uid"],
                            serial=int(first_egg.get("serial") or 0),
                            quality=egg_quality, zodiac=EGG_ZODIAC_UNKNOWN,
                            obtained_at=first_egg.get("obtained_at") or now,
                            care_count=int(first_egg.get("care_count") or 0),
                            care_event_count=0)
            target.update(
                egg_id=int(first_item["item_id"]), egg_key=first_item["key"], egg=egg_meta,
                egg_uid=first_egg["egg_uid"], egg_serial=int(first_egg.get("serial") or 0),
                started_at=start_at, finish_at=finish_at, obtained_at=egg_meta["obtained_at"],
                state="incubating", remain=duration_sec, progress=0.0,
                care_count=egg_meta["care_count"], care_event_count=0,
                care_event_limit=egg_event_limit(
                    first_item["key"],
                    any(p.get("zodiac") == 1 for p in (state.get("pets") or ())),
                    care_cap_bonus=(state.get("incubation_mods") or {}).get(
                        "care_cap_bonus")),
                total_speed=min(
                    HATCH_SPEED_CAP,
                    state["room"]["speed"] + pod["speed"]
                    + float((state.get("incubation_mods") or {}).get("hatch_bonus", 0.0))
                    * 100.0),
                active_care=None, care_state=None, care_state_until=None)

        new_entries = []
        for index, (_required, _serial, _item_id, item, egg) in enumerate(rest):
            new_entries.append(dict(
                egg, item_id=int(item["item_id"]), egg_key=item["key"],
                quality=str(egg.get("quality") or item.get("egg_quality") or item["key"]),
                zodiac=EGG_ZODIAC_UNKNOWN, serial=int(egg.get("serial") or 0),
                slot=int(slot), position=open_positions[index],
            ))
        if new_entries:
            queue.extend(new_entries)
            queue.sort(key=lambda entry: int(entry.get("position") or 0))
            target["queue"] = queue
            target["queue_count"] = len(queue)
            target["queue_last_position"] = int(queue[-1].get("position") or 0)
        target["queue_overflow"] = max(0, len(queue) - queue_max)
        self._set_selected(state, int(slot))

        if can_start and rest:
            message = (f"一键加蛋：{first_item['name']} 开孵，"
                       f"{len(rest)} 枚进入等待队列")
        elif can_start:
            message = f"一键加蛋：{first_item['name']} 已开孵"
        else:
            message = f"一键加蛋：{len(rest)} 枚进入等待队列"
        return True, message, state

    def _pick_care_item(self, active: Dict, item_key: Optional[str], state: Dict):
        keys = tuple(active.get("item_keys") or (active.get("item_key"),))
        candidates = []
        if item_key and str(item_key) in keys:
            candidates.append(str(item_key))
        candidates.extend([k for k in keys if k not in candidates])
        for key in candidates:
            item_id = self.care_item_ids.get(key)
            if not item_id:
                continue
            quantity = int((state.get("care_items", {}).get(key) or {}).get("quantity", 0) or 0)
            if quantity > 0:
                return key, int(item_id), quantity
        key = candidates[0] if candidates else active.get("item_key")
        return key, self.care_item_ids.get(key), 0

    def _finish_care(self, egg_uid: str, location: str, item_key: Optional[str],
                     state: Dict) -> Tuple[bool, str, Dict]:
        now = self.now_fn()
        now_text = now.strftime("%Y-%m-%d %H:%M:%S")
        if location == "slot":
            target = next((s for s in state.get("slots", ())
                           if s.get("egg_uid") == egg_uid), None)
            if target is None:
                return False, "这枚蛋已不在孵化仓", state
            egg = target.get("egg") or {}
            active = target.get("active_care")
            finish = target.get("finish_at")
        else:
            target = next((e for e in state.get("pending", ())
                           if e.get("egg_uid") == egg_uid), None)
            if target is None:
                return False, "这只灵宠已不在待领中", state
            egg = target
            active = target.get("active_care")
            finish = None
        if not active:
            return False, "当前没有待处理的照料事件", state
        until = active.get("until")
        if isinstance(until, datetime) and now >= until:
            return False, "这次照料事件已超过 10 分钟，已自动结束", state
        key, item_id, quantity = self._pick_care_item(active, item_key, state)
        meta = CARE_ITEMS.get(str(key))
        if not meta:
            return False, "照料事件数据异常，已自动清除", state
        if not item_id:
            return False, f"缺少{meta['name']}物品定义，请联系管理员", state
        if quantity <= 0:
            return False, f"缺少{meta['name']}，请到学豆商城购买", state

        seconds = 0
        new_finish = finish
        left = 0
        cooldown_until = None
        care_bonus = 0.0
        if location == "slot":
            if not finish:
                return False, "这枚蛋当前无法照料", state
            remain = max(0, int((finish - now).total_seconds()))
            if remain <= 0:
                return False, "已破壳，请回孵化仓领取最后一只", state
            care_bonus = max(
                0.0, min(CARE_TIME_BONUS_CAP,
                         float((state.get("incubation_mods") or {}).get(
                             "care_bonus", 0.0) or 0.0)))
            seconds = care_seconds(remain, getattr(self, "rng", None), care_bonus)
            left = max(0, remain - seconds)
            new_finish = now if left <= 60 else finish - timedelta(seconds=seconds)
            # 券制不再用“剩余时间 30%”冷却；券数本身就是门槛，照料完
            # 如果进度刚好解锁下一张，玩家可以继续用，不会滚雪球（总数封顶）。
            cooldown_until = None
        statements = [
            ("UPDATE user_items SET quantity = quantity - 1 "
             "WHERE user_id = ? AND item_id = ? AND quantity >= 1",
             (self.user_id, int(item_id))),
            ("UPDATE care_events SET status = 'resolved', resolved_at = ? "
             "WHERE user_id = ? AND egg_uid = ? AND status = 'active'",
             (now_text, self.user_id, egg_uid)),
        ]
        if location == "slot":
            statements.append((
                "UPDATE incubation_slots SET finish_at = ?, "
                "care_count = COALESCE(care_count, 0) + 1, "
                "care_event_count = COALESCE(care_event_count, 0) + 1, "
                "care_state = NULL, care_state_started = NULL, care_state_until = NULL "
                "WHERE user_id = ? AND slot = ? AND egg_uid = ?",
                (self._fmt_dt(new_finish), self.user_id, int(target["slot"]), egg_uid)))
        else:
            statements.append((
                "UPDATE incubation_pending SET care_count = COALESCE(care_count, 0) + 1 "
                "WHERE user_id = ? AND egg_uid = ?", (self.user_id, egg_uid)))
        affected = self._batch(statements)
        if affected and int(affected[0] or 0) <= 0:
            return False, "照料道具数量已变化，请刷新后重试", state

        stock = state.setdefault("care_items", {}).get(key) or dict(meta)
        stock["quantity"] = max(0, quantity - 1)
        stock["owned"] = stock["quantity"] > 0
        state["care_items"][key] = stock
        egg["care_count"] = int(egg.get("care_count", 0) or 0) + 1
        egg["active_care"] = None
        if location == "slot":
            target.update(finish_at=new_finish, active_care=None, care_state=None,
                          care_state_started=None, care_state_until=None,
                          care_cooldown_until=None,
                          care_count=egg["care_count"],
                          care_event_count=int(target.get("care_event_count", 0) or 0) + 1,
                          remain=max(0, int((new_finish - now).total_seconds())) if new_finish else 0)
            if target["remain"] <= 0:
                # 交回 _advance：到点后破壳、进「破壳待领」、补队列。
                self._advance()
        else:
            target.update(active_care=None, care_count=egg["care_count"])
        item_name = CARE_ITEMS.get(str(key), {}).get("name", meta["name"])
        message = f"照料成功 · {item_name} -1 · 变异 +0.3pp"
        if care_bonus > 0.0001:
            message += f" · 效果 +{care_bonus * 100:.1f}%"
        if location == "slot":
            message += f" · {'已到点' if new_finish and new_finish <= now else '剩余 ' + self.format_remain(max(0, int((new_finish - now).total_seconds())))}"
        return True, message, self.load()

    def care(self, slot: int, item_key: Optional[str] = None,
             state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """照料孵化中的蛋；事件超过 10 分钟自动结束，不再处理待领蛋事件。"""
        state = state or self.load()
        target = next((s for s in state["slots"] if s["slot"] == int(slot)), None)
        if target is None or not target.get("egg_uid"):
            return False, "槽位里没有蛋", state
        if not target.get("active_care"):
            return False, "当前没有待处理的照料事件", state
        return self._finish_care(target["egg_uid"], "slot", item_key, state)

    def care_pending(self, egg_uid: str, item_key: Optional[str] = None,
                     state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        state = state or self.load()
        return self._finish_care(str(egg_uid), "pending", item_key, state)

    def abandon_care(self, slot: Optional[int] = None, egg_uid: Optional[str] = None,
                     state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """放弃照料：清事件、不加变异，这张照料券记为已用；蛋可正常收。"""
        state = state or self.load()
        target_uid = egg_uid
        target = None
        if target_uid is None and slot is not None:
            target = next((s for s in state["slots"] if s["slot"] == int(slot)), None)
            target_uid = target.get("egg_uid") if target else None
        if target is None and target_uid:
            target = next((s for s in state.get("slots", ())
                           if s.get("egg_uid") == str(target_uid)), None)
            if target is None:
                target = next((e for e in state.get("pending", ())
                               if e.get("egg_uid") == str(target_uid)), None)
        if not target_uid:
            return False, "没有可放弃的照料事件", state
        if target is None or not target.get("active_care"):
            return False, "当前没有待处理的照料事件", state
        until = (target.get("active_care") or {}).get("until")
        if isinstance(until, datetime) and self.now_fn() >= until:
            return False, "照料事件已超时，照料券已退回，请刷新后再试", state
        affected = self._batch([
            ("UPDATE care_events SET status = 'abandoned', resolved_at = ? "
             "WHERE user_id = ? AND egg_uid = ? AND status = 'active'",
             (_now_text(), self.user_id, str(target_uid))),
            ("UPDATE incubation_slots SET care_state = NULL, care_state_started = NULL, "
             "care_state_until = NULL, "
             "care_event_count = COALESCE(care_event_count, 0) + 1 "
             "WHERE user_id = ? AND egg_uid = ?",
             (self.user_id, str(target_uid))),
        ])
        if not self._batch_applied(affected):
            return False, "这次照料事件已结束，请刷新后再试", self.load()
        return True, "已放弃本次照料 · 这张照料券已用掉，不再返还", self.load()

    def buy_care_item(self, item_key: str, state: Optional[Dict] = None,
                      quantity: int = 1) -> Tuple[bool, str, Dict]:
        """照料道具已改为商城购买，孵化室不再用碎片补给。"""
        state = state or self.load()
        meta = CARE_ITEMS.get(str(item_key))
        name = meta["name"] if meta else "该道具"
        return False, f"{name}已改为学豆商城购买，孵化室不再用碎片补给", state

    def salvage_pending(self, egg_uid: str, state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """收走破壳待领里已腐烂的蛋：只给正常碎片的 50%–70%。"""
        state = state or self.load()
        target = next((e for e in state.get("pending", ())
                       if e.get("egg_uid") == str(egg_uid)), None)
        if target is None:
            return False, "待领灵宠中没有这只", state
        if not target.get("spoiled"):
            return False, "这枚蛋还没有腐烂", state
        if target.get("active_care"):
            return False, "这枚蛋还有待处理事件，请先照料或放弃", state
        source_slot = target.get("source_slot")
        pod_tier = next((s["pod_tier"] for s in state.get("slots", ())
                         if s["slot"] == source_slot), 1)
        normal = normal_collect_shards(
            target.get("egg_key"), state["room"]["shards"],
            pod_shard_bonus(pod_tier, target.get("egg_key")))
        reward = self._spoiled_shards(normal)
        self._batch([
            ("DELETE FROM incubation_pending WHERE user_id = ? AND egg_uid = ?",
             (self.user_id, str(egg_uid))),
            ("UPDATE incubation_rooms SET fragments = fragments + ?, updated_at = ? "
             "WHERE user_id = ?", (reward, _now_text(), self.user_id)),
        ])
        return (True, f"腐烂{target['name']} #{int(target.get('serial') or 0):02d}"
                      f"已收壳 · 碎片 +{reward:,}", self.load())

    def salvage_slot(self, slot: int, state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        state = state or self.load()
        target = next((e for e in state.get("pending", ())
                       if e.get("source_slot") == int(slot) and e.get("spoiled")), None)
        if target is None:
            return False, "该仓没有已腐烂的破壳蛋", state
        return self.salvage_pending(target["egg_uid"], state)

    def salvage_stock(self, egg_uid: str, state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        return self.salvage_pending(egg_uid, state)

    def settle_meet_grove(self, egg_uids=None, state: Optional[Dict] = None
                          ) -> Tuple[bool, str, Dict]:
        """结算“满 48 小时”以及“超过 20 只时风险最高的”待领灵宠。

        这是自然流失，不发收蛋奖励：走失或死亡后直接从 incubation_pending
        删除，并解决该蛋还挂着的 active 照料事件。走失按食性随机留下 1 件
        三阶段喂养道具，死亡固定留下 3 枚通用「灵犀铃」；掉落只写
        meet_grove_drops，玩家在灵谷点击后才进背包。

        egg_uids 只作为页面传来的“本批候选”提示；真正的候选仍由服务层按
        当前库状态重算，避免页面拿着一分钟前的快照误伤刚被迎回的灵宠。
        """
        state = state or self.load()
        self.ensure()
        now = self.now_fn() if callable(self.now_fn) else datetime.now()
        # 页面倒计时到点只会先在内存里把 grove_only 标成 1，没写库；
        # 结算前必须先把“破壳超过 10 分钟”的归属落库，否则下面的 live
        # 校验会把它们当成仍归孵化仓的蛋全部跳过。
        try:
            self._batch([self._expire_pending_statement(now)])
        except Exception as exc:
            print("incubation settle expire grace:", exc)
        cutoff = now - timedelta(minutes=INCUBATION_CLAIM_GRACE_MINUTES)
        for egg in state.get("pending", ()) or ():
            if not isinstance(egg, dict) or egg.get("grove_only"):
                continue
            completed = egg.get("completed_at")
            if not isinstance(completed, datetime):
                completed = _parse_time(completed)
            if completed and completed <= cutoff:
                egg["grove_only"] = True
        selection = select_meet_grove(state.get("pending", ()), now,
                                      limit=MEET_GROVE_LIMIT)
        targets = list(selection["settle"])
        hinted = set()
        if egg_uids:
            if isinstance(egg_uids, str):
                hinted = {part.strip() for part in egg_uids.split(",") if part.strip()}
            else:
                try:
                    hinted = {str(uid) for uid in egg_uids if uid}
                except TypeError:
                    hinted = set()
        if hinted:
            # 页面与库之间可能刚好发生了一次领取：只结算仍然存在的提示对象，
            # 但 48 小时到期的风险不能因为提示漏传而继续拖着。
            hinted_targets = [egg for egg in targets
                              if str(egg.get("egg_uid") or "") in hinted]
            due_targets = [egg for egg in targets
                           if risk_snapshot(egg.get("completed_at"), now)["due"]]
            merged = {str(egg.get("egg_uid") or ""): egg
                      for egg in hinted_targets + due_targets}
            targets = [egg for egg in targets
                       if str(egg.get("egg_uid") or "") in merged]
        # 页面快照可能比库慢一拍：这里必须按当前库再确认这批对象仍然存在。
        # 否则另一入口刚迎回的灵宠会被“结算”成走失/死亡，凭空写出一条
        # 没有对应灵宠的掉落，玩家拾取后还会白得道具。
        live_rows = self._query(
            "SELECT egg_uid, COALESCE(grove_only, 1) "
            "FROM incubation_pending WHERE user_id = ?",
            (self.user_id,))
        # 只结算“此刻仍归灵谷”的行。页面 state 可能还记着
        # grove_only=1，但另一入口刚把它升级成孵化仓可领的最后一只；
        # 这时若照旧结算，会把一只本可从仓里领走的灵宠直接判走失/死亡。
        live_uids = {
            str(row[0]) for row in (live_rows or ())
            if int(row[1] or 0)
        }
        missing_uids = {str(egg.get("egg_uid") or "") for egg in targets
                        if str(egg.get("egg_uid") or "") not in live_uids}
        missing_uids.discard("")
        targets = [egg for egg in targets
                   if str(egg.get("egg_uid") or "") in live_uids]
        if missing_uids:
            # 页面内存里还留着刚被别处领走的灵宠，一并摘掉，避免结算后
            # 它继续显示在灵谷、点开却提示“已经不在了”。
            state["pending"] = [
                egg for egg in state.get("pending", ())
                if str(egg.get("egg_uid") or "") not in missing_uids]
            self._sync_pending_counts(state)
        if not targets:
            return False, "灵谷暂时没有需要结算的灵宠", state

        bell_item_id = None
        bell_rows = self._query(
            "SELECT id FROM items WHERE name = ? AND category = '灵宠道具' LIMIT 1",
            (DEATH_DROP_ITEM_NAME,))
        if bell_rows:
            bell_item_id = int(bell_rows[0][0] or 0)
        # 走失掉落按灵宠食性，从其主粮 / 互动 / 冲刺三件套里随机取一件。
        # 一次读出所有灵宠道具，避免每只走失都单查一次 items。
        feed_rows = self._query(
            "SELECT id, name FROM items WHERE category = '灵宠道具'")
        feed_item_ids = {
            str(row[1]): int(row[0]) for row in (feed_rows or ())
            if str(row[1]) in ITEMS and ITEMS[str(row[1])].get("stage") != "universal"
        }

        statements = []
        departed = []
        new_drops = []
        bell_total = 0
        lost_total = 0
        for egg in targets:
            uid = str(egg.get("egg_uid") or "")
            if not uid:
                continue
            # 旧 pending 的 zodiac 可能是 0；界面、喂养和领取都已走
            # pending_zodiac 的稳定回退，遗落道具也必须用同一个生肖，
            # 否则草食灵宠走失后会掉一件杂食粮，和卡面食性对不上。
            zodiac = pending_zodiac(egg)
            risk = risk_snapshot(egg.get("completed_at"), now)
            try:
                roll = float(self.rng.random())
            except (AttributeError, TypeError, ValueError):
                roll = random.random()
            outcome = outcome_roll(roll)
            drop_item_id = 0
            drop_qty = 0
            drop_name = ""
            if outcome == OUTCOME_DEAD:
                # 死亡固定留下 3 枚通用粮灵犀铃；随机数仍消耗一次，
                # 保持既有结算序列与测试的可重复性。
                try:
                    drop_roll = float(self.rng.random())
                except (AttributeError, TypeError, ValueError):
                    drop_roll = random.random()
                if drop_roll < DEATH_DROP_CHANCE and bell_item_id:
                    drop_item_id = int(bell_item_id)
                    drop_name = DEATH_DROP_ITEM_NAME
                    drop_qty = DEATH_DROP_QUANTITY
            else:
                # 走失必掉 1 件该食性三阶段里随机的一件喂养道具。
                names = [name for name in item_names_for(zodiac)
                         if name in feed_item_ids]
                if names:
                    try:
                        pick = float(self.rng.random())
                    except (AttributeError, TypeError, ValueError):
                        pick = random.random()
                    drop_name = names[min(len(names) - 1, int(pick * len(names)))]
                    drop_item_id = int(feed_item_ids[drop_name])
                    drop_qty = LOST_FEED_DROP_QUANTITY
            statements.append((
                "DELETE FROM incubation_pending WHERE user_id = ? AND egg_uid = ?",
                (self.user_id, uid)))
            statements.append((
                "UPDATE care_events SET status = 'resolved', resolved_at = ? "
                "WHERE user_id = ? AND egg_uid = ? AND status = 'active'",
                (_now_text(), self.user_id, uid)))
            if drop_qty:
                if outcome == OUTCOME_DEAD:
                    bell_total += drop_qty
                else:
                    lost_total += drop_qty
                drop_uid = f"meet-grove:{uid}"
                statements.append((
                    "INSERT INTO meet_grove_drops "
                    "(user_id, drop_uid, egg_uid, pet_name, zodiac, item_id, "
                    "quantity, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(user_id, drop_uid) DO NOTHING",
                    (self.user_id, drop_uid, uid,
                     str(egg.get("name") or "灵宠"), int(zodiac),
                     int(drop_item_id), int(drop_qty), _now_text())))
                new_drops.append(dict(
                    id=0, drop_uid=drop_uid, egg_uid=uid,
                    pet_name=str(egg.get("name") or "灵宠"),
                    zodiac=int(zodiac),
                    item_id=int(drop_item_id), quantity=int(drop_qty),
                    created_at=_now_text(), item_name=drop_name,
                ))
            departed.append(dict(
                egg_uid=uid,
                name=str(egg.get("name") or "灵宠"),
                zodiac=int(zodiac),
                outcome=outcome,
                lost_pct=int(risk["lost_pct"]),
                death_pct=int(risk["death_pct"]),
                drop_item_id=drop_item_id if drop_qty else None,
                drop_item_name=drop_name or None,
                drop_quantity=drop_qty,
                drop_uid=(f"meet-grove:{uid}" if drop_qty else None),
            ))
        if not departed:
            return False, "灵谷暂时没有需要结算的灵宠", state
        try:
            self._batch(statements)
        except Exception as exc:
            print("meet grove settle:", exc)
            return False, "灵谷结算失败，请刷新后重试", state

        gone = {item["egg_uid"] for item in departed} | missing_uids
        state["pending"] = [egg for egg in state.get("pending", ())
                            if str(egg.get("egg_uid") or "") not in gone]
        if new_drops:
            current = list(state.get("meet_drops", ()) or ())
            existing = {str(drop.get("drop_uid") or "") for drop in current}
            current.extend(drop for drop in new_drops
                           if str(drop.get("drop_uid") or "") not in existing)
            state["meet_drops"] = current
        self._sync_pending_counts(state)
        state["meet_grove_departed"] = departed
        lost = sum(1 for item in departed if item["outcome"] == OUTCOME_LOST)
        dead = len(departed) - lost
        message = f"灵谷有 {len(departed)} 只灵宠离你而去：走失 {lost} · 死亡 {dead}"
        drop_parts = []
        if lost_total:
            drop_parts.append(f"走失遗落互动道具 ×{lost_total}")
        if bell_total:
            drop_parts.append(f"死亡遗落「{DEATH_DROP_ITEM_NAME}」×{bell_total}")
        if drop_parts:
            message += (" · " + " · ".join(drop_parts)
                        + "，点击拾取后才入背包")
        return True, message, state

    def collect_meet_drop(self, drop_uid: str,
                          state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """点击拾取浮岛掉落：只有本次点击拿到 pickup 令牌才入背包。

        同一枚掉落被连点或两个页面同时点，最多只有一个事务能把
        collected_at 从 NULL 改成时间；后到的条件更新命中 0 行，直接失败，
        不会重复加物品或重复写入库流水。
        """
        state = state or self.load()
        uid = str(drop_uid or "").strip()
        if not uid:
            return False, "掉落物不存在，请刷新灵谷", state
        rows = self._query(
            "SELECT d.id, d.item_id, d.quantity, i.name "
            "FROM meet_grove_drops d JOIN items i ON i.id = d.item_id "
            "WHERE d.user_id = ? AND d.drop_uid = ? AND d.collected_at IS NULL",
            (self.user_id, uid))
        if not rows:
            return False, "这枚掉落已经被拾取，去仓库看看吧", state
        drop_id, item_id, quantity, item_name = (
            int(rows[0][0]), int(rows[0][1]), max(1, int(rows[0][2] or 1)),
            str(rows[0][3] or DEATH_DROP_ITEM_NAME))
        token = uuid.uuid4().hex
        now = _now_text()
        statements = [
            ("UPDATE meet_grove_drops SET pickup_token = ?, pickup_at = ? "
             "WHERE user_id = ? AND drop_uid = ? AND collected_at IS NULL "
             "AND pickup_token IS NULL",
             (token, now, self.user_id, uid)),
            ("INSERT INTO user_items (user_id, item_id, quantity) "
             "SELECT ?, ?, ? WHERE EXISTS ("
             "SELECT 1 FROM meet_grove_drops WHERE user_id = ? AND drop_uid = ? "
             "AND pickup_token = ? AND collected_at IS NULL) "
             "ON CONFLICT(user_id, item_id) DO UPDATE SET quantity = quantity + ?",
             (self.user_id, item_id, quantity, self.user_id, uid, token, quantity)),
            ("INSERT INTO item_reward_logs "
             "(user_id, item_id, quantity, source_type, source_id, acquired_at) "
             "SELECT ?, ?, ?, ?, ?, ? WHERE EXISTS ("
             "SELECT 1 FROM meet_grove_drops WHERE user_id = ? AND drop_uid = ? "
             "AND pickup_token = ? AND collected_at IS NULL)",
             (self.user_id, item_id, quantity, "meet_grove", drop_id, now,
              self.user_id, uid, token)),
            ("UPDATE meet_grove_drops SET collected_at = ?, pickup_token = NULL "
             "WHERE user_id = ? AND drop_uid = ? AND pickup_token = ? "
             "AND collected_at IS NULL",
             (now, self.user_id, uid, token)),
        ]
        try:
            affected = self._batch(statements)
        except Exception as exc:
            print("meet grove pickup:", exc)
            return False, "拾取失败，掉落还在原地，请重试", state
        if not affected or int(affected[0] or 0) <= 0:
            return False, "这枚掉落已经被拾取，去仓库看看吧", state

        state["meet_drops"] = [
            drop for drop in (state.get("meet_drops") or ())
            if str(drop.get("drop_uid") or "") != uid]
        state["meet_drops_picked"] = dict(
            drop_uid=uid, item_id=item_id, item_name=item_name,
            quantity=quantity, at=now)
        return True, f"拾得「{item_name}」×{quantity}，已放入仓库", state

    def _score_balance(self) -> int:
        """收蛋结算前读取用户学豆余额，用于写可追溯的 score_record。"""
        try:
            rows = self._query(
                "SELECT COALESCE(score, 0) FROM users WHERE user_id = ?", (self.user_id,))
            if rows:
                return max(0, int(rows[0][0] or 0))
        except Exception:
            pass
        return 0

    def _extra_reward_statements(self, rewards, old_score, source_id, state=None):
        """把额外奖励展开成同一个事务里的 SQL，并返回本次返蛋的实体。

        返蛋必须同时写 user_items 与 incubation_egg_stock；否则下一次 load()
        会按数量差额补建蛋壳，玩家会看到“数量对了但编号重排”的假象。
        """
        merged = _merge_rewards(rewards)
        statements = []
        granted_eggs = []
        serial_floor = None
        next_serial = {}
        source_id = int(source_id) if str(source_id).isdigit() else 0
        score = int(merged["score"])
        if score > 0:
            new_score = int(old_score) + score
            statements.append((
                "UPDATE users SET score = COALESCE(score, 0) + ? WHERE user_id = ?",
                (score, self.user_id)))
            statements.append((
                "INSERT INTO score_record "
                "(user_id, score_time, score_type, score_name, score_amount, score_count, "
                " description, old_score, new_score, remark_edit) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.user_id, _now_text(), SCORE_TYPE_ID, SCORE_NAME_ID,
                 score, 1, EXTRA_SOURCE, int(old_score), new_score, EXTRA_SOURCE)))
        for item_id, quantity in merged["items"].items():
            statements.append((
                "INSERT INTO user_items (user_id, item_id, quantity) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, item_id) DO UPDATE SET quantity = quantity + ?",
                (self.user_id, int(item_id), int(quantity), int(quantity))))
            statements.append((
                "INSERT INTO item_reward_logs "
                "(user_id, item_id, quantity, source_type, source_id, acquired_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (self.user_id, int(item_id), int(quantity), "incubation", source_id, _now_text())))
        for egg in merged["eggs"]:
            key = str(egg["egg_key"])
            item_id = int(self.egg_ids.get(key) or int(egg["item_id"]))
            group = (state or {}).get("inventory", {}).get(item_id)
            obtained_at = self._now_stamp()
            seen = (key, _egg_day_key(obtained_at))
            if serial_floor is None:
                serial_floor = self._egg_serial_floor()
            if seen not in next_serial:
                same_day = [
                    int(e.get("serial") or 0)
                    for e in (group or {}).get("eggs", ())
                    if _egg_day_key(e.get("obtained_at")) == seen[1]
                ]
                next_serial[seen] = max(
                    same_day,
                    default=int(serial_floor.get(seen, 0) or 0))
                next_serial[seen] = max(next_serial[seen],
                                       int(serial_floor.get(seen, 0) or 0))
            next_serial[seen] += 1
            serial = next_serial[seen]
            egg_uid = f"{egg['egg_key']}-{serial:03d}-{uuid.uuid4().hex[:8]}"
            quality = EGG_TYPES[egg["egg_key"]]["quality"]
            zodiac = EGG_ZODIAC_UNKNOWN
            statements.append((
                "INSERT INTO incubation_egg_stock "
                "(user_id, egg_uid, item_id, egg_key, serial, quality, zodiac, obtained_at, "
                "created_at, care_count, care_event_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)",
                (self.user_id, egg_uid, item_id, egg["egg_key"], serial,
                 quality, zodiac, obtained_at, obtained_at)))
            granted_eggs.append(dict(item_id=item_id, egg_key=egg["egg_key"],
                                     name=egg["name"], egg_uid=egg_uid, serial=serial,
                                     quality=quality, zodiac=zodiac,
                                     obtained_at=obtained_at))
        return statements, granted_eggs

    def _apply_granted_eggs(self, state, granted_eggs) -> None:
        """把本事务返的蛋同步进当前内存状态，避免页面等下一次刷新才看到。"""
        for egg in granted_eggs:
            item_id = int(egg["item_id"])
            meta = EGG_TYPES[egg["egg_key"]]
            group = state["inventory"].get(item_id)
            if group is None:
                group = dict(item_id=item_id, key=egg["egg_key"], name=meta["name"],
                             quality=egg.get("quality", meta["quality"]), quantity=0, eggs=[],
                             **{k: meta[k] for k in
                                ("minutes", "shards", "tier_required", "accent", "color")})
                state["inventory"][item_id] = group
            group["eggs"].append(dict(egg_uid=egg["egg_uid"], item_id=item_id,
                                      egg_key=egg["egg_key"], serial=int(egg["serial"]),
                                      quality=egg.get("quality", meta["quality"]),
                                      zodiac=int(egg.get("zodiac") or EGG_ZODIAC_UNKNOWN),
                                      obtained_at=_parse_time(egg.get("obtained_at")),
                                      spoil_at=None, spoiled=False,
                                      care_count=int(egg.get("care_count", 0) or 0),
                                      care_event_count=0,
                                      spoil_remain=0))
            group["quantity"] = len(group["eggs"])
            state["egg_count"] = int(state.get("egg_count", 0)) + 1

    def _sync_reward_cache(self, rewards) -> None:
        """同步 HomePage 的学豆/背包缓存，避免回到小镇后还显示旧余额。"""
        merged = _merge_rewards(rewards)
        db = getattr(self, "db", None)
        if not db or not hasattr(db, "batch_update_user_cache_after_operation"):
            return
        item_changes = [dict(item_id=int(item_id), delta_quantity=int(quantity))
                        for item_id, quantity in merged["items"].items()]
        try:
            db.batch_update_user_cache_after_operation(
                self.user_id, item_changes=item_changes, score_delta=int(merged["score"]))
        except Exception:
            # 缓存同步失败不回滚已提交的奖励；下次读取会从数据库重新加载。
            pass

    def _sync_pending_counts(self, state) -> None:
        """收蛋后同步待领总数与各仓待领数，避免单仓卡片还挂着旧数字。"""
        pending = state.get("pending", ())
        counts = {}
        for egg in pending:
            slot_no = egg.get("source_slot")
            if slot_no:
                counts[int(slot_no)] = counts.get(int(slot_no), 0) + 1
        for slot in state.get("slots", ()):
            slot["pending_count"] = counts.get(int(slot.get("slot") or 0), 0)
        state["pending_count"] = len(pending)

    def _roll_egg_zodiac(self) -> int:
        """破壳时现掷生肖；未破壳的蛋不预存生肖。"""
        if hasattr(self.rng, "randint"):
            return int(self.rng.randint(1, 12))
        return random.randint(1, 12)

    def feed_pending(self, egg_uid: str, item_name: str,
                     state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """在觅宠境给一只待领灵宠喂一次道具。

        扣道具、加亲密度、默契变化与碎片掉落放在同一批写入里；
        亲密度用旧值做乐观条件，重复点击不会叠加两次。
        """
        state = state or self.load()
        egg = next((e for e in state.get("pending", ())
                    if e.get("egg_uid") == str(egg_uid)), None)
        if egg is None:
            return False, "觅宠境里没有这只灵宠", state
        if egg.get("spoiled"):
            return False, "它已经离开灵谷了", state
        meta = ITEMS.get(str(item_name))
        if meta is None:
            return False, "这不是可以互动的觅宠道具", state
        # 亲密度以当前库为准：页面 state 可能落后于另一入口/另一台机器。
        # 旧代码拿 state 的旧值做乐观条件：旧值不匹配时道具已经在同一批
        # 语句里扣掉，却返回“刚刚变化过”，玩家会白丢一个粮。这里把
        # 待领行和库存合并成一次读取，不改原有往返次数。
        facts = self._multi_query_rows([
            ("SELECT intimacy, mood FROM incubation_pending "
             "WHERE user_id = ? AND egg_uid = ? LIMIT 1",
             (self.user_id, str(egg_uid))),
            ("SELECT i.id, "
             "  COALESCE((SELECT SUM(quantity) FROM user_items "
             "            WHERE user_id = ? AND item_id = i.id), 0) + "
             "  COALESCE((SELECT SUM(quantity) FROM pet_item_stock "
             "            WHERE user_id = ? AND item_id = i.id), 0) "
             "FROM items i "
             "WHERE i.category = '灵宠道具' AND i.name = ? LIMIT 1",
             (self.user_id, self.user_id, str(item_name))),
        ])
        if facts is None:
            pending_rows = self._query(
                "SELECT intimacy, mood FROM incubation_pending "
                "WHERE user_id = ? AND egg_uid = ? LIMIT 1",
                (self.user_id, str(egg_uid)))
            inv_rows = self._query(
                "SELECT i.id, "
                "  COALESCE((SELECT SUM(quantity) FROM user_items "
                "            WHERE user_id = ? AND item_id = i.id), 0) + "
                "  COALESCE((SELECT SUM(quantity) FROM pet_item_stock "
                "            WHERE user_id = ? AND item_id = i.id), 0) "
                "FROM items i "
                "WHERE i.category = '灵宠道具' AND i.name = ? LIMIT 1",
                (self.user_id, self.user_id, str(item_name)))
        else:
            pending_rows, inv_rows = facts
        if not pending_rows:
            return False, "觅宠境里没有这只灵宠", state
        before = max(0, min(AFFINITY_MAX, int(pending_rows[0][0] or 0)))
        rapport = max(0, min(RAPPORT_MAX, int(pending_rows[0][1] or 0)))
        result = feed_result(
            item_name, pending_zodiac(egg), before,
            rapport=rapport,
            rng=getattr(self, "rng", None))
        if not result.get("ok"):
            return False, result.get("message") or "这只灵宠现在不能互动", state
        rows = inv_rows
        if not rows or int(rows[0][1] or 0) < 1:
            return False, f"背包里没有「{item_name}」", state
        item_id = int(rows[0][0])
        now_text = self.now_fn().strftime("%Y-%m-%d %H:%M:%S")
        statements = self._consume_pet_item_statements(item_id, now_text)
        statements.append(
            # mood 是历史列名，现在存“默契 0~5”；irritation 已废弃，固定写 0。
            ("UPDATE incubation_pending SET intimacy = ?, mood = ?, irritation = 0 "
             "WHERE user_id = ? AND egg_uid = ? AND intimacy = ?",
             (int(result["after"]), int(result["rapport"]),
              self.user_id, str(egg_uid), before)))
        shard_item_id = 0
        if result.get("effect") == "shard":
            shard_rows = self._query(
                "SELECT id FROM items WHERE name = ? LIMIT 1",
                ("晶钻碎片",))
            if shard_rows:
                shard_item_id = int(shard_rows[0][0])
                quantity = int(result.get("effect_value") or 1)
                statements.append((
                    "INSERT INTO user_items (user_id, item_id, quantity) VALUES (?, ?, ?) "
                    "ON CONFLICT(user_id, item_id) DO UPDATE SET quantity = quantity + ?",
                    (self.user_id, shard_item_id, quantity, quantity)))
                # 投喂掉落也是背包入账，必须补一条仓库台账；
                # guard_changes 保证上一条 UPSERT 没真正加进背包时不写假记录。
                statements.append(build_inbound_log_statement(
                    self.user_id, shard_item_id, quantity, "meet_grove_feed",
                    guard_changes=True))
        affected = self._batch(statements)
        consumed = (int(affected[0] or 0) if affected else 0) + (
            int(affected[1] or 0) if affected and len(affected) > 1 else 0)
        if consumed != 1 or len(affected) < 3 or int(affected[2] or 0) <= 0:
            return False, "亲密度或道具刚刚变化过，请再试一次", state

        egg["intimacy"] = int(result["after"])
        egg["rapport"] = int(result["rapport"])
        entry = (state.get("feed_items") or {}).get(str(item_name))
        if entry is not None:
            entry["quantity"] = max(0, int(entry.get("quantity") or 0) - 1)
            entry["owned"] = entry["quantity"] > 0
        message = (f"{egg.get('name') or '灵宠'} 亲密度 +{int(result['gain'])} "
                   f"→ {int(result['after'])}/100")
        if result.get("flags"):
            message += " · " + " · ".join(result["flags"])
        if result.get("effect") == "shard" and shard_item_id:
            message += f" · 晶钻碎片 +{int(result.get('effect_value') or 1)}"
        message += f" · 默契 {int(result['rapport'])}/{RAPPORT_MAX}"
        if result.get("fx"):
            message += f" · {result['fx']}特效"
        return True, message, state

    def collect_pending(self, egg_uid: str, state: Optional[Dict] = None,
                        bond_item: Optional[str] = None,
                        pet_name: str = "") -> Tuple[bool, str, Dict]:
        """领取一枚已破壳的蛋：碎片/学豆/晶钻/返蛋 → 变异判定 → 生成灵宠。

        bond_item 非空时表示这是觅宠境的结缘领取：只认「觅宠结缘信物」，
        先要求亲密度满 AFFINITY_MAX，再校验库存；「觅宠灵契书」留给灵宠阁补结缘。
        pet_name 是迎回仪式里定下的名字；留空时按本生肖排名补默认名。
        """
        state = state or self.load()
        egg = next((e for e in state.get("pending", ())
                    if e.get("egg_uid") == str(egg_uid)), None)
        if egg is None:
            return False, "待领灵宠中没有这只", state
        if egg.get("spoiled"):
            return False, "这枚蛋已经腐烂，只能收壳", state
        if egg.get("active_care"):
            return False, "这枚蛋还有待处理事件，请先照料或放弃", state
        if bond_item:
            if bond_item != GROVE_BOND_ITEM:
                if bond_item in BOND_ITEMS:
                    return False, (f"「{bond_item}」用于灵宠阁补结缘，"
                                   f"觅宠境请用「{GROVE_BOND_ITEM}」"), state
                return False, "这件道具不能用于结缘", state
            # 结缘顺序固定：先看亲密度，再看信物。
            # 亲密度必须以库里的当前值为准，页面 state 可能还停在喂之前。
            bond_facts = self._multi_query_rows([
                ("SELECT intimacy FROM incubation_pending "
                 "WHERE user_id = ? AND egg_uid = ? LIMIT 1",
                 (self.user_id, str(egg_uid))),
                ("SELECT i.id, "
                 "  COALESCE((SELECT SUM(quantity) FROM user_items "
                 "            WHERE user_id = ? AND item_id = i.id), 0) + "
                 "  COALESCE((SELECT SUM(quantity) FROM pet_item_stock "
                 "            WHERE user_id = ? AND item_id = i.id), 0) "
                 "FROM items i "
                 "WHERE i.category = '灵宠道具' AND i.name = ? LIMIT 1",
                 (self.user_id, self.user_id, str(bond_item))),
            ])
            if bond_facts is None:
                pending_rows = self._query(
                    "SELECT intimacy FROM incubation_pending "
                    "WHERE user_id = ? AND egg_uid = ? LIMIT 1",
                    (self.user_id, str(egg_uid)))
                bond_rows = self._query(
                    "SELECT i.id, "
                    "  COALESCE((SELECT SUM(quantity) FROM user_items "
                    "            WHERE user_id = ? AND item_id = i.id), 0) + "
                    "  COALESCE((SELECT SUM(quantity) FROM pet_item_stock "
                    "            WHERE user_id = ? AND item_id = i.id), 0) "
                    "FROM items i "
                    "WHERE i.category = '灵宠道具' AND i.name = ? LIMIT 1",
                    (self.user_id, self.user_id, str(bond_item)))
            else:
                pending_rows, bond_rows = bond_facts
            if not pending_rows:
                return False, "待领灵宠中没有这只", state
            current_affinity = max(0, min(AFFINITY_MAX,
                                          int(pending_rows[0][0] or 0)))
            if current_affinity < AFFINITY_MAX:
                return False, (f"「{egg.get('name') or '灵宠'}」亲密度 "
                               f"{current_affinity}/{AFFINITY_MAX}，"
                               f"满 {AFFINITY_MAX} 后才能用信物结缘"), state
            if not bond_rows:
                return False, "结缘道具未配置", state
            bond_id = int(bond_rows[0][0])
            if int(bond_rows[0][1] or 0) < 1:
                return False, f"背包里没有「{bond_item}」", state
        now = self.now_fn() if callable(getattr(self, "now_fn", None)) else datetime.now()
        # 48 小时是“进入觅宠境后”的离谷风险；孵化仓里最后一只还没进灵谷，
        # 不能被这条规则锁到腐烂，必须仍能从仓里领取。
        if in_meet_grove(egg) and risk_snapshot(egg.get("completed_at"), now)["due"]:
            return False, f"它已满 {hours_text()}，已经离开灵谷了，不能再迎回", state
        # 防陈旧状态重复破壳：内存里还留着已破壳蛋，但库里已经被领走时，
        # 不能再生成一只灵宠和一份奖励。
        source_slot = egg.get("source_slot")
        pod_tier = next((s["pod_tier"] for s in state.get("slots", ())
                         if s["slot"] == source_slot), 1)
        reward = normal_collect_shards(
            egg.get("egg_key"), state["room"]["shards"],
            pod_shard_bonus(pod_tier, egg.get("egg_key")))
        # 蛇·蜕皮：只加收蛋碎片，不参与腐烂收壳、返蛋或经验。
        shard_bonus = float(state.get("incubation_mods", {}).get("shard_bonus", 0.0) or 0.0)
        if shard_bonus:
            reward = int(round(reward * (1.0 + shard_bonus)))
        # 结缘礼：默契越高，碎片越多，范围 0%~+20%；没有负值。
        # 只有正式结缘才结算，普通破壳领取仍按原规则。
        bond_bonus_pct = (bond_reward_pct(egg.get("rapport") or 0)
                          if bond_item else 0)
        if bond_bonus_pct:
            reward = max(1, int(round(reward * (1.0 + bond_bonus_pct / 100.0))))
        extras = roll_extra_rewards(
            egg.get("egg_key"), getattr(self, "rng", None),
            luck_pp=float(state.get("incubation_mods", {})
                          .get("luck_pp", 0.0) or 0.0))
        # 鸡·报晓：每枚蛋固定学豆，与蛋种自带学豆同走 score 通道。
        fate_beans = int(state.get("incubation_mods", {})
                         .get("beans_per_egg", 0) or 0)
        if fate_beans > 0:
            extras.append(dict(kind="score", key="beans", name="学豆",
                               amount=fate_beans))

        care_count = int(egg.get("care_count") or 0)
        quality = str(egg.get("quality") or EGG_TYPES[egg["egg_key"]]["quality"])
        # 生肖在破壳时已经定下；领取只沿用同一个值，不能再掷一次，
        # 否则面板展示的食性/道具会和领回的灵宠对不上。
        zodiac = pending_zodiac(egg)
        mouse = any(p.get("zodiac") == 1 and p.get("equipped")
                    for p in state.get("pets", ()))
        chance = mutation_chance(
            quality, care_count,
            float(state.get("incubation_mods", {}).get("luck_pp", 0.0) or 0.0),
            mouse,
            care_cap_bonus=state.get("incubation_mods", {}).get("care_cap_bonus"))
        mutated = (self.rng.random() if hasattr(self.rng, "random") else random.random()) < chance
        pet_quality = "gold" if mutated else quality

        # 这四件事互不依赖：防重复、学豆余额、下一个灵宠 id、同生肖同品质
        # 是否已有灵宠。云端合并成一次往返；以前是四次串行，单领一枚也要
        # 多等三个来回。
        facts = self._multi_query_rows([
            ("SELECT 1 FROM incubation_pending WHERE user_id = ? AND egg_uid = ? LIMIT 1",
             (self.user_id, str(egg_uid))),
            ("SELECT COALESCE(score, 0) FROM users WHERE user_id = ?",
             (self.user_id,)),
            # pets.id 是全局 AUTOINCREMENT 主键，不是每个用户各自从 1 开始。
            # 这里若只取本用户 MAX(id)，没有灵宠的账号会拿到 1，与别的
            # 用户已占用的 1 号冲突：pets 插入失败、图鉴却已留档，表现就是
            # “结缘成功后灵宠直接消失/像被炼化”。
            ("SELECT COALESCE(MAX(id), 0) FROM pets",
             ()),
            ("SELECT COUNT(*) FROM pets WHERE user_id = ? AND zodiac = ? AND quality = ?",
             (self.user_id, int(zodiac), str(pet_quality))),
        ])
        if facts is None:
            still_pending = self._query(
                "SELECT 1 FROM incubation_pending WHERE user_id = ? AND egg_uid = ? LIMIT 1",
                (self.user_id, str(egg_uid)))
            try:
                score_rows = self._query(
                    "SELECT COALESCE(score, 0) FROM users WHERE user_id = ?",
                    (self.user_id,))
            except Exception:
                score_rows = []
            pet_id_rows = self._query(
                "SELECT COALESCE(MAX(id), 0) FROM pets",
                ())
            same_rows = self._query(
                "SELECT COUNT(*) FROM pets WHERE user_id = ? AND zodiac = ? AND quality = ?",
                (self.user_id, int(zodiac), str(pet_quality)))
        else:
            still_pending, score_rows, pet_id_rows, same_rows = facts
        if not still_pending:
            return False, "这枚蛋已经领过了", self.load()
        score_cursor = (max(0, int(score_rows[0][0] or 0))
                        if score_rows else 0)
        next_pet_id = (int(pet_id_rows[0][0] or 0) + 1
                       if pet_id_rows else 1)
        first_protected = not (same_rows and int(same_rows[0][0] or 0) > 0)
        extra_statements, granted_eggs = self._extra_reward_statements(
            extras, score_cursor, source_slot or 0, state)

        pet_service = PetService(self.db, self.user_id, now_fn=self.now_fn, rng=self.rng)
        # 觅宠境卡面已经按 egg_uid 预掷了灵印与首槽天赋；结缘必须复用
        # 同一组值，否则会出现“看到国学、领回时享”的展示与入库错配。
        preview_roll = roll_for_egg(egg["egg_uid"])
        pet_statements, pet_info = pet_service.build_new_pet_statements(
            egg["egg_uid"], egg["egg_key"], pet_quality,
            zodiac, mutated,
            pet_id=next_pet_id, first_protected=first_protected,
            intimacy=(100 if bond_item else 0),
            pet_name=pet_name,
            preset_insignia=preview_roll["insignia"],
            preset_talent=preview_roll["talent_type"],
            preset_roll=preview_roll["roll_pct"])

        statements = [
            ("UPDATE incubation_rooms SET fragments = fragments + ?, updated_at = ? "
             "WHERE user_id = ?", (reward, _now_text(), self.user_id)),
            ("DELETE FROM incubation_pending WHERE user_id = ? AND egg_uid = ?",
             (self.user_id, str(egg_uid))),
            ("UPDATE care_events SET status = 'resolved', resolved_at = ? "
             "WHERE user_id = ? AND egg_uid = ? AND status = 'active'",
             (_now_text(), self.user_id, str(egg_uid))),
        ]
        if bond_item:
            statements.extend(self._consume_pet_item_statements(
                bond_id, _now_text()))
        statements.extend(extra_statements)
        statements.extend(pet_statements)
        try:
            self._batch(statements)
        except Exception as exc:
            print("incubation collect:", exc)
            return False, "领取失败，请刷新后重试", state
        self._sync_reward_cache(extras)
        state["room"]["fragments"] = int(state["room"].get("fragments", 0)) + reward
        self._apply_granted_eggs(state, granted_eggs)
        state["pending"] = [e for e in state.get("pending", ())
                            if e.get("egg_uid") != str(egg_uid)]
        self._sync_pending_counts(state)
        if bond_item:
            # 信物数量是 merged 展示值（user_items + pet_item_stock），
            # 这里同步扣 1 件，否则回到灵谷仍会显示“有信物”并让下次结缘
            # 点到才发现已经用完。
            entry = (state.get("feed_items") or {}).get(str(bond_item))
            if entry is not None:
                entry["quantity"] = max(0, int(entry.get("quantity") or 0) - 1)
                entry["owned"] = entry["quantity"] > 0
        extra_text = reward_message(extras)
        shown_name = str(pet_info.get("pet_name") or egg["name"])
        message = f"领取「{shown_name}」 #{int(egg.get('serial') or 0):02d} · 碎片 +{reward:,}"
        if bond_item:
            message += f" · 结缘礼 {float(bond_bonus_pct):+.0f}%"
        if extra_text:
            message += f" · {extra_text}"
        if mutated:
            message += f" · 变异！金品质「{PET_NAMES.get(zodiac, '灵宠')}」"
        else:
            message += f" · 破壳「{PET_NAMES.get(zodiac, '灵宠')}」"
        state["last_pet"] = pet_info
        state["collected_pets"] = [pet_info]
        # 新宠的字段这里已经全算好了，直接并进状态；不再回库把 156 只灵宠
        # 全量重读一遍（那一次读就是单领一枚蛋最大的固定等待）。
        pet_service.apply_new_pets_to_state(state, [pet_info])
        return True, message, state

    def collect(self, slot: int, state: Optional[Dict] = None,
                pet_name: str = "") -> Tuple[bool, str, Dict]:
        state = state or self.load()
        targets = [e for e in state.get("pending", ())
                   if e.get("source_slot") == int(slot) and not e.get("spoiled")
                   and not e.get("grove_only")]
        if not targets:
            grove = [e for e in state.get("pending", ())
                     if e.get("source_slot") == int(slot) and not e.get("spoiled")
                     and e.get("grove_only")]
            if grove:
                return False, "该仓最后破壳的灵宠已进觅宠境，请到顶部「觅宠境」领取", state
            return False, "该仓没有可领取的蛋", state

        def _hatched_at(egg):
            value = egg.get("completed_at")
            if isinstance(value, datetime):
                try:
                    return value.timestamp()
                except (OSError, OverflowError, ValueError):
                    return 0.0
            try:
                return float(value or 0)
            except (TypeError, ValueError):
                return 0.0

        # 仓里只留最后破壳的一只；更早的已由觅宠境承接，不能从仓里先领旧蛋。
        target = max(targets, key=_hatched_at)
        return self.collect_pending(target["egg_uid"], state, pet_name=pet_name)

    def collect_all(self, state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """批量领取破壳待领；有 active 事件的蛋跳过。

        40 枚蛋逐个走 collect_pending 会产生 160+ 次云端往返，主线程直接
        被拖到 Windows 报“未响应”。这里把整批奖励、扣蛋和灵宠入库合并成
        一次批量写入：只查一次待领表、一次灵宠 id/图鉴状态，最后统一回读一次
        灵宠状态。Turso 批量写不保证整体回滚，失败时按实际结果提示刷新重试。
        """
        state = state or self.load()
        pending = list(state.get("pending", ()))
        now = self.now_fn() if callable(getattr(self, "now_fn", None)) else datetime.now()
        targets = [e for e in pending
                   if not e.get("spoiled") and not e.get("active_care")
                   and not (in_meet_grove(e)
                            and risk_snapshot(e.get("completed_at"), now)["due"])]
        if not targets:
            due = any(not e.get("spoiled") and not e.get("active_care")
                      and in_meet_grove(e)
                      and risk_snapshot(e.get("completed_at"), now)["due"]
                      for e in pending)
            return False, (f"这些蛋已满 {hours_text()}，已经离开灵谷了" if due
                           else "当前没有可领取的蛋"), state
        # 一次确认这批蛋里还有哪些真在库里，防止陈旧状态重复破壳。
        # 同时把学豆余额、最大灵宠 id、已有灵宠分布和已有名字一起读回来——
        # 这几件事互不依赖，云端合并成一次往返；40 枚蛋只多这一批固定读。
        facts = self._multi_query_rows([
            ("SELECT egg_uid FROM incubation_pending WHERE user_id = ?",
             (self.user_id,)),
            ("SELECT COALESCE(score, 0) FROM users WHERE user_id = ?",
             (self.user_id,)),
            ("SELECT COALESCE(MAX(id), 0) FROM pets",
             ()),
            ("SELECT zodiac, quality, COUNT(*) FROM pets WHERE user_id = ? "
             "GROUP BY zodiac, quality", (self.user_id,)),
            ("SELECT zodiac, COALESCE(pet_name, '') FROM pets WHERE user_id = ?",
             (self.user_id,)),
        ])
        if facts is None:
            pending_rows = self._query(
                "SELECT egg_uid FROM incubation_pending WHERE user_id = ?",
                (self.user_id,))
            try:
                score_rows = self._query(
                    "SELECT COALESCE(score, 0) FROM users WHERE user_id = ?",
                    (self.user_id,))
            except Exception:
                score_rows = []
            pet_id_rows = self._query(
                "SELECT COALESCE(MAX(id), 0) FROM pets",
                ())
            seen_rows = self._query(
                "SELECT zodiac, quality, COUNT(*) FROM pets WHERE user_id = ? "
                "GROUP BY zodiac, quality", (self.user_id,))
            name_rows = self._query(
                "SELECT zodiac, COALESCE(pet_name, '') FROM pets WHERE user_id = ?",
                (self.user_id,))
        else:
            pending_rows, score_rows, pet_id_rows, seen_rows, name_rows = facts
        live = {str(row[0]) for row in pending_rows}
        targets = [e for e in targets if str(e.get("egg_uid")) in live]
        if not targets:
            return False, "这些蛋已经领过了", state

        # 先在副本上算完整批结果，事务失败时原状态不受影响。
        working = copy.deepcopy(state)
        score_cursor = (max(0, int(score_rows[0][0] or 0))
                        if score_rows else 0)
        pet_service = PetService(self.db, self.user_id,
                                 now_fn=self.now_fn, rng=self.rng)
        pet_service.ensure()
        next_pet_id = (int(pet_id_rows[0][0] or 0) + 1
                       if pet_id_rows else 1)
        seen_pets = {}
        for row in seen_rows:
            seen_pets[(int(row[0]), str(row[1]))] = int(row[2] or 0)
        # 批量领取不逐只弹取名：在**本生肖已占用编号**里取最小空号，
        # 既避开历史默认名，也避开同一批里前面刚分配出去的号。
        names_by_zodiac = {}
        for row in name_rows or ():
            names_by_zodiac.setdefault(int(row[0]), []).append(str(row[1] or ""))

        statements = []
        collected = []
        pet_infos = []
        all_extras = []
        total_reward = 0
        mutated_count = 0
        last_pet = None
        for egg in targets:
            egg_uid = str(egg["egg_uid"])
            source_slot = egg.get("source_slot")
            pod_tier = next((s["pod_tier"] for s in working.get("slots", ())
                             if s["slot"] == source_slot), 1)
            reward = normal_collect_shards(
                egg.get("egg_key"), working["room"]["shards"],
                pod_shard_bonus(pod_tier, egg.get("egg_key")))
            # 蛇·蜕皮：只加收蛋碎片，不参与腐烂收壳、返蛋或经验。
            shard_bonus = float(working.get("incubation_mods", {})
                                .get("shard_bonus", 0.0) or 0.0)
            if shard_bonus:
                reward = int(round(reward * (1.0 + shard_bonus)))
            total_reward += reward

            luck_pp = float(working.get("incubation_mods", {})
                            .get("luck_pp", 0.0) or 0.0)
            extras = roll_extra_rewards(
                egg.get("egg_key"), getattr(self, "rng", None),
                luck_pp=luck_pp)
            # 鸡·报晓：批量领取同样按每枚蛋补固定学豆。
            fate_beans = int(working.get("incubation_mods", {})
                             .get("beans_per_egg", 0) or 0)
            if fate_beans > 0:
                extras.append(dict(kind="score", key="beans", name="学豆",
                                   amount=fate_beans))
            all_extras.extend(extras)
            extra_statements, granted = self._extra_reward_statements(
                extras, score_cursor, source_slot or 0, working)
            score_cursor += sum(int(r.get("amount") or 0) for r in extras
                                if r.get("kind") == "score")
            statements.extend(extra_statements)
            self._apply_granted_eggs(working, granted)

            care_count = int(egg.get("care_count") or 0)
            quality = str(egg.get("quality")
                          or EGG_TYPES[egg["egg_key"]]["quality"])
            zodiac = pending_zodiac(egg)
            mouse = any(p.get("zodiac") == 1 and p.get("equipped")
                        for p in working.get("pets", ()))
            chance = mutation_chance(
                quality, care_count, luck_pp, mouse,
                care_cap_bonus=working.get("incubation_mods", {})
                .get("care_cap_bonus"))
            mutated = ((self.rng.random() if hasattr(self.rng, "random")
                        else random.random()) < chance)
            pet_quality = "gold" if mutated else quality
            first_key = (zodiac, pet_quality)
            first_protected = seen_pets.get(first_key, 0) == 0
            auto_name = next_default_pet_name(
                zodiac, names_by_zodiac.get(zodiac, ()))
            names_by_zodiac.setdefault(zodiac, []).append(auto_name)
            pet_statements, pet_info = pet_service.build_new_pet_statements(
                egg_uid, egg["egg_key"], pet_quality, zodiac, mutated,
                pet_id=next_pet_id,
                first_protected=first_protected,
                pet_name=auto_name)
            next_pet_id += 1
            seen_pets[first_key] = seen_pets.get(first_key, 0) + 1
            statements.extend(pet_statements)
            pet_infos.append(pet_info)
            last_pet = pet_info
            mutated_count += 1 if mutated else 0
            collected.append(egg_uid)

        statements.insert(0, (
            "UPDATE incubation_rooms SET fragments = fragments + ?, updated_at = ? "
            "WHERE user_id = ?", (total_reward, _now_text(), self.user_id)))
        for egg_uid in collected:
            statements.append((
                "DELETE FROM incubation_pending WHERE user_id = ? AND egg_uid = ?",
                (self.user_id, egg_uid)))
            statements.append((
                "UPDATE care_events SET status = 'resolved', resolved_at = ? "
                "WHERE user_id = ? AND egg_uid = ? AND status = 'active'",
                (_now_text(), self.user_id, egg_uid)))

        try:
            self._batch(statements)
        except Exception as exc:
            print("incubation collect_all:", exc)
            return False, "批量领取失败，请刷新后重试", state
        self._sync_reward_cache(all_extras)

        working["room"]["fragments"] = int(working["room"].get("fragments", 0)) + total_reward
        picked = set(collected)
        working["pending"] = [e for e in working.get("pending", ())
                              if str(e.get("egg_uid")) not in picked]
        self._sync_pending_counts(working)
        working["last_pet"] = last_pet
        working["collected_pets"] = pet_infos
        # 40 只新宠的字段已经在生成语句时算好，直接并进状态；
        # 不再为了“刷新灵宠列表”整库读 150+ 只灵宠。
        pet_service.apply_new_pets_to_state(working, pet_infos)

        message = f"领取 {len(collected)} 枚 · 碎片 +{total_reward:,}"
        extra_text = reward_message(all_extras)
        if extra_text:
            message += f" · {extra_text}"
        if mutated_count:
            message += f" · 变异 {mutated_count} 只"
        return True, message, working

    def cancel(self, slot: int, state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """中止当前孵化：蛋回到蛋篮；蛋篮满则排到本仓队尾。"""
        state = state or self.load()
        target = next((s for s in state["slots"] if s["slot"] == int(slot)), None)
        if target is None or target["state"] != "incubating" or not target.get("egg_id"):
            return False, "当前没有正在孵化的蛋", state
        egg_key = target["egg_key"]
        quality = str(target["egg"].get("quality") or EGG_TYPES[egg_key]["quality"])
        uid = target.get("egg_uid") or f"{egg_key}-{int(target.get('egg_serial') or 0):03d}-{uuid.uuid4().hex[:8]}"
        serial = int(target.get("egg_serial") or 0)
        obtained_at = target.get("obtained_at") or self.now_fn()
        care_count = int(target.get("care_count") or 0)
        event_count = int(target.get("care_event_count") or 0)
        zodiac = int(target["egg"].get("zodiac") or EGG_ZODIAC_UNKNOWN)
        queue = list(target.get("queue") or [])
        queue_max = pod_queue_capacity(target["pod_tier"])
        capacity = int(egg_nest_config(state["room"]["level"])["capacity"])
        basket_count = int(state.get("egg_count", 0) or 0)
        statements = [
            ("UPDATE care_events SET status = 'abandoned', resolved_at = ? "
             "WHERE user_id = ? AND egg_uid = ? AND status = 'active'",
             (_now_text(), self.user_id, uid)),
            ("UPDATE incubation_slots SET egg_item_id = NULL, egg_uid = NULL, egg_serial = NULL, "
             "started_at = NULL, finish_at = NULL, obtained_at = NULL, care_count = 0, "
             "care_event_count = 0, egg_quality = 'normal', zodiac = 0, "
             "last_care_event_at = NULL, care_state = NULL, care_state_started = NULL, "
             "care_state_until = NULL WHERE user_id = ? AND slot = ?",
             (self.user_id, int(slot))),
        ]
        if basket_count < capacity:
            statements.extend([
                ("UPDATE user_items SET quantity = quantity + 1 "
                 "WHERE user_id = ? AND item_id = ?", (self.user_id, int(target["egg_id"]))),
                build_inbound_log_statement(self.user_id, int(target["egg_id"]), 1,
                                            'incubation', guard_changes=True),
                ("INSERT OR IGNORE INTO incubation_egg_stock "
                 "(user_id, egg_uid, item_id, egg_key, serial, quality, zodiac, obtained_at, "
                 "created_at, care_count, care_event_count) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (self.user_id, uid, int(target["egg_id"]), egg_key, serial, quality,
                  zodiac, self._fmt_dt(obtained_at), _now_text(), care_count, event_count)),
            ])
            place_text = "回到蛋篮"
        elif int(target.get("queue_count") or len(queue)) < queue_max:
            position = max([int(item.get("position") or 0) for item in queue]
                           + [int(target.get("queue_last_position") or 0), len(queue)]) + 1
            statements.append((
                "INSERT INTO incubation_queue "
                "(user_id, pod_slot, position, egg_uid, item_id, egg_key, serial, quality, "
                "zodiac, obtained_at, care_count, care_event_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.user_id, int(slot), position, uid, int(target["egg_id"]), egg_key,
                 serial, quality, zodiac, self._fmt_dt(obtained_at), care_count, event_count)))
            place_text = "蛋篮已满，排到队尾"
        else:
            return False, "蛋篮和等待队列都满了，先收走一枚蛋再取出", state
        self._batch(statements)
        if queue:
            place_text += " · 队首补位"
        # 取消后让队列补位/到点破壳一次算完，但不再完整 load() 十几条查询。
        fresh = self.settle_nest(state)
        return (True, f"{target['egg']['name']} #{serial:02d} 已取消孵化 · {place_text}",
                fresh)

    def _queue_take_selection(self, state: Dict, slot: int, egg_uid=None,
                              take_all: bool = False):
        """算这次能从队列取回哪几枚；只读，不写库也不改 state。"""
        target = next((item for item in state.get("slots", ())
                       if int(item.get("slot", 0)) == int(slot)), None)
        if target is None:
            return False, "找不到这个孵化仓", None, [], [], 0
        queue = sorted(list(target.get("queue") or []),
                       key=lambda item: int(item.get("position") or 0))
        if not queue:
            return False, "等待队列是空的", target, queue, [], 0
        if take_all:
            chosen = list(queue)
        elif egg_uid:
            chosen = [egg for egg in queue if str(egg.get("egg_uid")) == str(egg_uid)]
            if not chosen:
                return False, "这枚蛋已经不在等待队列里", target, queue, [], 0
        else:
            chosen = [queue[0]]
        capacity = int(egg_nest_config(state["room"]["level"])["capacity"])
        egg_count = max(0, int(state.get("egg_count", 0) or 0))
        free = max(0, capacity - egg_count)
        if free <= 0:
            return False, f"蛋篮已满（{egg_count}/{capacity}），先收走蛋再取回", \
                target, queue, [], 0
        taken = chosen[:free]
        return True, "", target, queue, taken, len(chosen) - len(taken)

    def _apply_queue_take(self, state: Dict, slot: int, taken) -> Dict:
        """把取回结果贴回页面状态：队列删蛋、蛋篮加蛋，全部内存完成。"""
        fresh = copy.deepcopy(state)
        target = next((item for item in fresh.get("slots", ())
                       if int(item.get("slot", 0)) == int(slot)), None)
        if target is None:
            return fresh
        uids = {str(egg.get("egg_uid") or "") for egg in taken}
        queue = [dict(egg) for egg in target.get("queue") or ()
                 if str(egg.get("egg_uid") or "") not in uids]
        queue.sort(key=lambda egg: int(egg.get("position") or 0))
        target["queue"] = queue
        target["queue_count"] = len(queue)
        target["queue_last_position"] = max(
            [int(egg.get("position") or 0) for egg in queue] or [0])
        queue_max = int(target.get("queue_max")
                        or pod_queue_capacity(target.get("pod_tier", 1)))
        target["queue_overflow"] = max(0, len(queue) - queue_max)
        basket = list((fresh.get("room") or {}).get("basket_eggs") or ())
        basket.extend(dict(egg) for egg in taken)
        self._rebuild_basket_state(fresh, basket)
        return fresh

    def preview_retrieve_queue(self, slot: int, egg_uid=None, state: Optional[Dict] = None,
                               take_all: bool = False) -> Tuple[bool, str, Dict]:
        """取回队列蛋的内存预演：点击马上从队列消失、回到蛋篮。"""
        if not isinstance(state, dict):
            return False, "孵化室状态未就绪", state or {}
        working = copy.deepcopy(state)
        ok, message, _target, _queue, taken, _remaining = self._queue_take_selection(
            working, slot, egg_uid, take_all=take_all)
        if not ok:
            return False, message, working
        return True, "", self._apply_queue_take(working, slot, taken)

    def retrieve_queue(self, slot: int, egg_uid=None, state: Optional[Dict] = None,
                       take_all: bool = False) -> Tuple[bool, str, Dict]:
        """把等待队列里的蛋取回蛋篮。

        普通取回按 egg_uid 取指定一枚；不传 uid 时取队首。
        take_all=True 时按队列顺序尽量全部取回，蛋篮装不下的部分留在队列。
        成功后不再完整 load()，直接用本次取回的蛋重算蛋篮和队列。
        """
        state = state if state is not None else self.load()
        ok, message, target, queue, taken, remaining = self._queue_take_selection(
            state, slot, egg_uid, take_all=take_all)
        if not ok:
            return False, message, state
        live_rows = self.db.execute_query(
            "SELECT egg_uid FROM incubation_queue "
            "WHERE user_id = ? AND pod_slot = ?", (self.user_id, int(slot)))
        live_uids = {str(row[0]) for row in (live_rows or ())}
        taken = [egg for egg in taken if str(egg.get("egg_uid")) in live_uids]
        if not taken:
            return False, "等待队列已变化，请刷新后再取回", state
        now_text = _now_text()
        statements = []
        for egg in taken:
            # 取回只搬位置，不改生日：created_at 沿用蛋在队列里的原值，
            # 只有旧数据确实没记过创建时间时才退回当前时间。
            created_text = (self._dt_text(egg.get("created_at"))
                            or self._fmt_dt(egg.get("obtained_at") or self.now_fn())
                            or now_text)
            # 先按“库里确实还有这枚蛋”给背包 +1，再加入库流水；
            # 队列行已被另一入口取走时更新命中 0，流水也不会凭空写。
            statements.extend([
                ("UPDATE user_items SET quantity = quantity + 1 "
                 "WHERE user_id = ? AND item_id = ? "
                 "AND EXISTS (SELECT 1 FROM incubation_queue "
                 "WHERE user_id = ? AND pod_slot = ? AND egg_uid = ?)",
                 (self.user_id, int(egg["item_id"]), self.user_id,
                  int(slot), egg["egg_uid"])),
                build_inbound_log_statement(self.user_id, int(egg["item_id"]), 1,
                                            'incubation', guard_changes=True),
                ("DELETE FROM incubation_queue "
                 "WHERE user_id = ? AND pod_slot = ? AND egg_uid = ?",
                 (self.user_id, int(slot), egg["egg_uid"])),
                ("INSERT OR IGNORE INTO incubation_egg_stock "
                 "(user_id, egg_uid, item_id, egg_key, serial, quality, zodiac, obtained_at, "
                 "created_at, care_count, care_event_count) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (self.user_id, egg["egg_uid"], int(egg["item_id"]), egg["egg_key"],
                  int(egg.get("serial") or 0), egg.get("quality") or egg["egg_key"],
                  int(egg.get("zodiac") or EGG_ZODIAC_UNKNOWN),
                  self._fmt_dt(egg.get("obtained_at") or self.now_fn()),
                  created_text, int(egg.get("care_count") or 0),
                  int(egg.get("care_event_count") or 0))),
            ])
        self._batch(statements)
        fresh = self._apply_queue_take(state, slot, taken)
        if take_all:
            message = f"已一键取回 {len(taken)} 枚蛋到蛋篮"
        else:
            egg = taken[0]
            name = (egg.get("name") or
                    EGG_TYPES.get(egg.get("egg_key"), {}).get("name") or "孵化蛋")
            message = f"{name} #{int(egg.get('serial') or 0):02d} 已取回蛋篮"
        if remaining:
            message += f"，队列还剩 {remaining} 枚（蛋篮余位不足）"
        return True, message, fresh

    def break_egg(self, egg_uid: str, state: Optional[Dict] = None
                  ) -> Tuple[bool, str, Dict]:
        """主动破碎蛋篮里的一枚蛋，随机换蛋壳碎片与蛋液。

        这是不可逆操作：先校验单蛋库存与背包数量，再在一个批次里扣蛋、
        删单蛋镜像、加两项巢库资源。碎片按该蛋正常收蛋的 50%–85% 随机，
        永远低于完整孵化收蛋；蛋液按品质 1–3 / 3–5 / 6–9 随机。
        """
        state = state if state is not None else self.load()
        uid = str(egg_uid or "")
        if not uid:
            return False, "没有选中要破碎的蛋", state
        rows = self._query(
            "SELECT s.item_id, s.egg_key, s.serial, COALESCE(ui.quantity, 0) "
            "FROM incubation_egg_stock s LEFT JOIN user_items ui "
            "  ON ui.user_id = s.user_id AND ui.item_id = s.item_id "
            "WHERE s.user_id = ? AND s.egg_uid = ? LIMIT 1",
            (self.user_id, uid))
        if not rows:
            return False, "这枚蛋已不在蛋篮里", state
        item_id = int(rows[0][0] or 0)
        egg_key = str(rows[0][1] or "normal")
        serial = int(rows[0][2] or 0)
        have = int(rows[0][3] or 0)
        meta = EGG_TYPES.get(egg_key)
        if meta is None:
            return False, "这枚蛋的类型无法识别", state
        if have < 1:
            return False, "蛋篮数量已变化，请刷新后重试", state
        target = None
        entry = None
        for candidate in (state.get("inventory") or {}).values():
            for egg in candidate.get("eggs") or ():
                if str(egg.get("egg_uid") or "") == uid:
                    target, entry = egg, candidate
                    break
            if target is not None:
                break
        if target is None:
            return False, "这枚蛋已不在蛋篮里，请刷新后重试", state

        room = state.get("room") or {}
        low, high, liquid_low, liquid_high = egg_break_reward_range(
            egg_key, room.get("shards", 0.0))
        rng = getattr(self, "rng", None) or random
        try:
            fragments = int(rng.randint(low, high))
            liquid = int(rng.randint(liquid_low, liquid_high))
        except Exception:
            fragments = int(random.randint(low, high))
            liquid = int(random.randint(liquid_low, liquid_high))
        fragments = max(0, fragments)
        liquid = max(0, liquid)

        statements = [
            ("UPDATE user_items SET quantity = quantity - 1 "
             "WHERE user_id = ? AND item_id = ? AND quantity >= 1",
             (self.user_id, item_id)),
            ("DELETE FROM incubation_egg_stock WHERE user_id = ? AND egg_uid = ?",
             (self.user_id, uid)),
            ("UPDATE incubation_rooms SET fragments = fragments + ?, "
             "egg_liquid = egg_liquid + ?, updated_at = ? WHERE user_id = ?",
             (fragments, liquid, _now_text(), self.user_id)),
        ]
        try:
            affected = self._batch(statements)
        except Exception as exc:
            print("incubation break egg:", exc)
            return False, "破碎失败，请刷新后重试", state
        if affected and len(affected) >= 2:
            try:
                if int(affected[0] or 0) <= 0 or int(affected[1] or 0) <= 0:
                    return False, "蛋篮数量已变化，请刷新后重试", state
            except (TypeError, ValueError):
                pass

        # 只改这一枚的内存库存，避免一次破碎触发整页重读。
        remaining = [egg for egg in entry.get("eggs") or ()
                     if str(egg.get("egg_uid") or "") != uid]
        entry["eggs"] = remaining
        entry["quantity"] = len(remaining)
        if not remaining:
            state.get("inventory", {}).pop(item_id, None)
        state["egg_count"] = max(0, int(state.get("egg_count", 0) or 0) - 1)
        basket_eggs = [egg for item in (state.get("inventory") or {}).values()
                       for egg in item.get("eggs") or ()]
        self._rebuild_basket_state(state, basket_eggs, now=self.now_fn())
        state["room"]["fragments"] = int(room.get("fragments", 0) or 0) + fragments
        state["room"]["egg_liquid"] = int(room.get("egg_liquid", 0) or 0) + liquid

        name = str(meta.get("name") or "灵蛋")
        message = (f"破碎{name} #{serial:02d} · "
                   f"蛋壳碎片 +{fragments:,} · 蛋液 +{liquid:,}")
        return True, message, state

    def _batch_applied(self, affected) -> bool:
        """条件更新是否真的命中；0 行说明房间状态已被别处改过。"""
        if not affected:
            return True
        try:
            return int(affected[0]) > 0
        except (TypeError, ValueError, IndexError):
            return True

    def _all_applied(self, affected) -> bool:
        """批量事务里每条条件更新都必须命中；用于照料/收壳这类多表动作。"""
        if not affected:
            return True
        try:
            return all(int(value) > 0 for value in affected)
        except (TypeError, ValueError):
            return False

    def _apply_room_level(self, state: Dict, new_level: int) -> None:
        """把连续等级配置写回内存状态，不负责扣碎片。"""
        cfg = room_config(new_level)
        room = state["room"]
        room.update(
            level=cfg["level"], unlocked=cfg["unlocked"],
            speed=cfg["speed"], shards=cfg["shards"], skin=cfg["skin"],
            max_level=cfg["max_level"], level_ratio=cfg["level_ratio"],
            stars=cfg["stars"],
            next_level=cfg["next_level"], next_milestone=cfg["next_milestone"],
            upgrade_cost=cfg["upgrade_cost"],
            milestone_level=cfg["milestone_level"],
            milestone_cost=cfg["milestone_cost"],
        )
        for slot in state["slots"]:
            unlock_level = int(slot.get("unlock_level",
                                       SLOT_UNLOCK_LEVELS.get(slot["slot"], 1)))
            unlocked = int(new_level) >= unlock_level
            slot["unlocked"] = unlocked
            slot["care_cap"] = (egg_event_limit(
                slot.get("egg_key"),
                care_cap_bonus=(state.get("incubation_mods") or {}).get(
                    "care_cap_bonus")) if slot.get("egg_key") else 1)
            slot["care_event_limit"] = slot["care_cap"]
            if not unlocked:
                slot.update(state="locked", remain=0, progress=0.0)
            elif not slot.get("egg_id"):
                slot.update(state="empty", remain=0, progress=0.0)
        room["care_limit"] = 0
        room["care_remaining"] = 0
        old_nest = room.get("nest") or {}
        new_nest = egg_nest_config(new_level, self.time_scale)
        for key in ("durability", "durability_max", "endurance_bonus", "state",
                    "last_production_at", "next_production_at", "fixtures",
                    "missing", "missing_keys", "broken_keys", "repair_cost",
                    "depleted", "depleted_keys", "refined_keys", "repair_limit"):
            if key in old_nest:
                new_nest[key] = old_nest[key]
        if old_nest.get("fixtures"):
            old_map = {item["key"]: item for item in old_nest["fixtures"]}
            new_nest["repair_cost"] = nest_repair_cost_for_fixtures(
                old_map, new_nest.get("durability_max", 0))
            new_nest["repair_items"] = nest_repair_items_for_fixtures(
                old_map, new_nest.get("durability_max", 0))
        else:
            new_nest["repair_cost"] = nest_repair_cost(
                new_nest.get("durability", 0), new_nest.get("durability_max", 0))
        room["nest"] = new_nest
        room["basket_capacity"] = int(room["nest"]["capacity"])
        room["total_pod_speed"] = max(
            [float(s.get("total_speed", cfg["speed"])) for s in state["slots"]]
            or [cfg["speed"]])

    def _nest_state_with_fixture_change(self, state: Dict, key: str,
                                        nest_updates: Optional[Dict] = None,
                                        **changes) -> Dict:
        """在内存里改一件四宝并重算蛋巢摘要，避免一次完整 load。

        修理/炼化的事务已经成功，返回给页面的只需要这一件的变化和它影响的
        耐久、品质上限、修理辅料数量。重跑 load() 会额外发十几条查询，云端
        一次要好几秒，按钮反馈就卡在那里。
        """
        fresh = copy.deepcopy(state)
        room = fresh.setdefault("room", {})
        nest = room.setdefault("nest", {})
        fixtures = [dict(item) for item in (nest.get("fixtures") or [])]
        by_key = {str(item.get("key") or ""): item for item in fixtures}
        fixture = by_key.get(str(key or ""))
        if fixture is None:
            return fresh
        fixture.update(changes)
        limit = max(1, int(nest.get("repair_limit") or NEST_FIXTURE_REPAIR_LIMIT))
        maximum = max(1, int(nest.get("durability_max") or NEST_BASE_DURABILITY))
        try:
            value = max(0, min(maximum, int(fixture.get("durability") or 0)))
        except (TypeError, ValueError):
            value = 0
        owned = bool(fixture.get("owned", True))
        refined = bool(fixture.get("refined"))
        repairing = bool(fixture.get("repairing"))
        try:
            repairs_used = max(0, int(fixture.get("repairs_used") or 0))
        except (TypeError, ValueError):
            repairs_used = 0
        fixture.update(
            durability=value,
            ratio=(value / float(maximum) if maximum else 0.0),
            repairs_used=repairs_used,
            repairs_left=max(0, limit - repairs_used),
            depleted=(not repairing
                      and nest_fixture_depleted(repairs_used, value, owned)),
            refinable=nest_fixture_refinable(
                repairs_used, owned, refined, repairing),
            display_name=(f"废弃·{fixture.get('name')}"
                          if (not repairing and nest_fixture_depleted(
                              repairs_used, value, owned))
                          else f"{fixture.get('name')}（已炼化）" if refined
                          else fixture.get("name")),
        )
        ordered = [by_key[meta["key"]] for meta in NEST_FIXTURES
                   if meta["key"] in by_key]
        if len(ordered) != len(fixtures):
            ordered = fixtures
        nest_durability = min(
            [int(item.get("durability") or 0) for item in ordered] or [0])
        missing = [item["display_name"] for item in ordered
                   if not item.get("owned", True)]
        depleted_keys = [item["key"] for item in ordered
                         if item.get("depleted")]
        repairing_keys = [item["key"] for item in ordered
                          if item.get("repairing")]
        broken_keys = [item["key"] for item in ordered
                       if item.get("owned", True) and not item.get("depleted")
                       and int(item.get("durability") or 0) <= 0]
        low_keys = [item["key"] for item in ordered
                    if item.get("owned", True) and not item.get("depleted")
                    and 0 < int(item.get("durability") or 0)
                    < NEST_MIN_PRODUCTION_DURABILITY]
        allowed = nest_allowed_qualities(nest_durability)
        base_chances = dict(nest.get("quality_chances") or {})
        weights = {quality: max(0.0, float(base_chances.get(quality, 0.0) or 0.0))
                   for quality in allowed}
        total_weight = sum(weights.values())
        last_prod = _parse_time(nest.get("last_production_at"))
        nest.update(
            durability=nest_durability,
            durability_max=maximum,
            allowed_qualities=allowed,
            quality_cap=(allowed[-1] if allowed else None),
            quality_cap_text=nest_quality_cap_text(nest_durability),
            repairing=bool(repairing_keys),
            repairing_keys=repairing_keys,
            repair_cost=nest_repair_cost_for_fixtures(by_key, maximum),
            repair_items=nest_repair_items_for_fixtures(by_key, maximum),
            fixtures=ordered,
            fixture_count=len(ordered),
            missing=missing,
            missing_keys=[item["key"] for item in ordered
                          if not item.get("owned", True)],
            refined_keys=[item["key"] for item in ordered
                          if item.get("refined")],
            refinable_keys=[item["key"] for item in ordered
                            if item.get("refinable")],
            depleted=[item["display_name"] for item in ordered
                      if item.get("depleted")],
            depleted_keys=depleted_keys,
            broken_keys=broken_keys,
            low_keys=low_keys,
            state=("missing" if missing else "depleted" if depleted_keys
                   else "repairing" if repairing_keys
                   else "broken" if broken_keys
                   else "low" if low_keys else "running"),
            last_production_at=last_prod,
            next_production_at=(last_prod + timedelta(
                seconds=int(nest.get("interval_seconds") or 0))
                if last_prod else None),
            effective_quality_chances=(
                {quality: weight / total_weight
                 for quality, weight in weights.items()}
                if total_weight > 0 else {}),
        )
        if nest_updates:
            nest.update(nest_updates)
        return fresh

    def refine_nest_fixture(self, fixture_key: str,
                            state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """把一件废弃四宝炼化成晶钻碎片（随机 3–10 片）。

        废弃四宝已经修不动，炼化后从巢中移除；这是四宝的最终去向，
        不再产生“待定物品”，也不返还修理辅料。
        """
        state = state or self.load()
        room = state.get("room") or {}
        nest = room.get("nest") or {}
        fixtures = nest.get("fixtures") or []
        fixture = next((item for item in fixtures
                        if str(item.get("key") or "") == str(fixture_key or "")), None)
        if not fixture:
            return False, "蛋巢四宝数据未就绪，请重新进入孵化室", state
        if fixture.get("refined"):
            return False, f"{fixture.get('name') or '该巢具'}已经炼化过了", state
        if not fixture.get("owned", True):
            return False, f"{fixture.get('name') or '该巢具'}缺失，无法炼化", state
        if fixture.get("repairing"):
            return False, f"{fixture.get('name') or '该巢具'}正在修理，完成后再炼化", state
        # 炼化会清空全局修理暂停字段；另一件正在修理时不能动它，
        # 否则那件修完以后产蛋时钟不会顺延。
        for other in fixtures:
            if other is fixture:
                continue
            if other.get("repairing"):
                name = other.get("display_name") or other.get("name") or "其他四宝"
                return False, f"{name}正在修理，等它完成后再炼化", state
        if not fixture.get("refinable"):
            limit = int(fixture.get("repair_limit") or NEST_FIXTURE_REPAIR_LIMIT)
            used = int(fixture.get("repairs_used") or 0)
            return False, (f"修满 {limit} 次后才能炼化"
                           f"（当前 {used}/{limit}）"), state

        item_id = self.refine_item_id
        if not item_id:
            return False, f"炼化产物未配置：{NEST_REFINE_ITEM_NAME}", state

        low, high = NEST_REFINE_SHARD_RANGE
        if hasattr(self.rng, "randint"):
            quantity = int(self.rng.randint(int(low), int(high)))
        else:
            quantity = int(random.randint(int(low), int(high)))
        quantity = max(int(low), min(int(high), quantity))
        key = str(fixture["key"])
        owned_col, durability_col = NEST_FIXTURE_COLUMNS[key]
        repair_col = NEST_FIXTURE_REPAIR_COLUMNS[key]
        refined_col = NEST_FIXTURE_REFINED_COLUMNS[key]
        statements = [
            (f"UPDATE incubation_rooms SET {owned_col} = 0, {durability_col} = 0, "
             f"{repair_col} = 0, {refined_col} = 1, nest_durability = 0, "
             f"{NEST_FIXTURE_REPAIR_STARTED_COLUMNS[key]} = NULL, "
             f"{NEST_FIXTURE_REPAIR_UNTIL_COLUMNS[key]} = NULL, "
             f"{NEST_FIXTURE_REPAIR_TARGET_COLUMNS[key]} = 0, "
             "nest_repair_pause_started_at = NULL, nest_repair_pause_until = NULL, "
             "updated_at = ? WHERE user_id = ? AND "
             f"{owned_col} = 1 AND {refined_col} = 0 AND {repair_col} >= ?",
             (_now_text(), self.user_id, NEST_FIXTURE_REPAIR_LIMIT)),
            ("INSERT INTO user_items (user_id, item_id, quantity) VALUES (?, ?, ?) "
             "ON CONFLICT(user_id, item_id) DO UPDATE SET quantity = quantity + ?",
             (self.user_id, int(item_id), int(quantity), int(quantity))),
            build_inbound_log_statement(
                self.user_id, int(item_id), int(quantity), 'nest_refine',
                guard_changes=True),
        ]
        affected = self._batch(statements)
        if not self._all_applied(affected):
            return False, "四宝状态已变化，请刷新后重试", state
        fresh = self._nest_state_with_fixture_change(
            state, key,
            nest_updates={"repair_pause_started_at": None,
                          "repair_pause_until": None},
            owned=False, refined=True, repairing=False,
            durability=0, repairs_used=0,
            repair_started_at=None, repair_until=None, repair_target=0,
            repair_remaining_seconds=0, repair_seconds=0, repair_minutes=0.0,
            repair_cost=0, repair_restore=0)
        return (True, f"炼化「{fixture.get('display_name') or fixture.get('name')}」"
                      f" · {NEST_REFINE_ITEM_NAME} +{quantity}", fresh)

    def diamond_balance(self) -> int:
        """读取商城结算用的晶钻余额；旧库先补 users.diamond 字段。"""
        ensure_column = getattr(self.db, "ensure_user_diamond_column", None)
        if callable(ensure_column):
            try:
                ensure_column()
            except Exception:
                pass
        rows = self._query(
            "SELECT COALESCE(diamond, 0) FROM users WHERE user_id = ?",
            (self.user_id,))
        if not rows:
            return 0
        return max(0, int(rows[0][0] or 0))

    def _shop_nest_state(self, fixture_key: str) -> Dict:
        """商城补四宝专用的轻量状态：只读蛋巢四件与晶钻余额。

        完整 load() 会顺带预取灵宠、照料事件、蛋库存并推进产蛋，云端一次
        要 4 秒左右；商城只需要判断空位、算满耐久和展示余额，没必要跑全量。
        """
        ensure_column = getattr(self.db, "ensure_user_diamond_column", None)
        if callable(ensure_column):
            try:
                if not ensure_column():
                    return {}
            except Exception:
                return {}
        try:
            pets, mods = self._pet_snapshot()
        except Exception:
            mods = {}
        maximum = nest_durability_max(mods.get("endurance_cap", 0))
        columns = []
        for meta in NEST_FIXTURES:
            owned_col, durability_col = NEST_FIXTURE_COLUMNS[meta["key"]]
            columns.extend((f"COALESCE({owned_col}, 0)", durability_col))
        sql = (
            "SELECT " + ", ".join(columns) + ", "
            "COALESCE((SELECT diamond FROM users WHERE user_id = ?), 0) "
            "FROM incubation_rooms WHERE user_id = ?"
        )
        rows = self._query(sql, (self.user_id, self.user_id))
        if not rows:
            return {}
        row = rows[0]
        fixtures = []
        for index, meta in enumerate(NEST_FIXTURES):
            key = str(meta["key"])
            owned = bool(int(row[index * 2] or 0))
            raw = row[index * 2 + 1]
            try:
                value = (maximum if raw is None else
                         max(0, min(maximum, int(raw))))
            except (TypeError, ValueError):
                value = 0
            fixtures.append({
                "key": key,
                "name": meta["name"],
                "display_name": meta["name"],
                "owned": owned,
                "durability": value,
                "durability_max": maximum,
            })
        return {
            "room": {"nest": {"durability_max": maximum, "fixtures": fixtures}},
            "_diamond_balance": max(0, int(row[-1] or 0)),
        }

    def purchase_nest_fixture(self, fixture_key: str,
                              state: Optional[Dict] = None,
                              product_id: Optional[int] = None,
                              full_state: bool = True
                              ) -> Tuple[bool, str, Dict]:
        """用晶钻补入一件缺失或已炼化的四宝，并直接安装到蛋巢。

        只卖“空位”：已拥有的四宝不重复出售，避免用晶钻覆盖满耐久旧件。
        补入后耐久回满、修理次数归零、炼化标记清除；扣钻与安装同一批次提交。
        full_state=False 时走商城轻量读取，不再全量 load()。
        """
        key = str(fixture_key or "")
        if key not in NEST_FIXTURE_COLUMNS:
            return False, "四宝数据未就绪，请重新进入孵化室", state or {}
        fast = bool(state is None and not full_state)
        if fast:
            try:
                self.ensure()
            except Exception as exc:
                return False, f"蛋巢数据未就绪：{exc}", {}
            state = self._shop_nest_state(key)
            if not state:
                # 极少数账号还没建孵化室行：退回一次全量初始化，之后仍按快路径。
                state = self.load()
                fast = False
            if not state:
                return False, "蛋巢数据未就绪，请重新进入孵化室", {}
        else:
            state = state or self.load()
        room = state.get("room") or {}
        nest = room.get("nest") or {}
        fixtures = nest.get("fixtures") or []
        fixture = next((item for item in fixtures
                        if str(item.get("key") or "") == key), None)
        if not fixture:
            return False, "四宝数据未就绪，请重新进入孵化室", state
        name = str(fixture.get("name") or NEST_REPAIR_ITEMS.get(key, {}).get("name")
                   or "该巢具")
        if fixture.get("owned"):
            return False, f"「{name}」已在蛋巢，无需重复购买", state

        price = int(NEST_SHOP_PRICE_DIAMONDS)
        balance = (int(state.get("_diamond_balance"))
                   if "_diamond_balance" in state else self.diamond_balance())
        if balance < price:
            return False, f"晶钻不足：补入「{name}」需要 {price} 晶钻，当前 {balance}", state
        ensure_record = getattr(self.db, "ensure_diamond_record_table", None)
        if callable(ensure_record):
            try:
                if not ensure_record():
                    return False, "晶钻流水表不可用，暂时无法购买", state
            except Exception as exc:
                return False, f"晶钻流水表不可用：{exc}", state

        maximum = max(1, int(nest.get("durability_max") or NEST_BASE_DURABILITY))
        values = {}
        owned_after = {}
        for item in fixtures:
            item_key = str(item.get("key") or "")
            try:
                value = max(0, min(maximum, int(item.get("durability") or 0)))
            except (TypeError, ValueError):
                value = 0
            values[item_key] = maximum if item_key == key else value
            owned_after[item_key] = (True if item_key == key
                                     else bool(item.get("owned", True)))
        minimum = min(values.values()) if values else maximum
        ready_after = (all(owned_after.values())
                       and minimum >= NEST_MIN_PRODUCTION_DURABILITY)
        now = self.now_fn()
        now_text = _now_text()

        owned_col, durability_col = NEST_FIXTURE_COLUMNS[key]
        repair_col = NEST_FIXTURE_REPAIR_COLUMNS[key]
        refined_col = NEST_FIXTURE_REFINED_COLUMNS[key]
        op_id = f"nest-shop-{self.user_id}-{key}-{uuid.uuid4().hex[:12]}"
        statements = [
            (f"UPDATE incubation_rooms SET {owned_col} = 1, {durability_col} = ?, "
             f"{repair_col} = 0, {refined_col} = 0, nest_durability = ?, "
             f"{NEST_FIXTURE_REPAIR_STARTED_COLUMNS[key]} = NULL, "
             f"{NEST_FIXTURE_REPAIR_UNTIL_COLUMNS[key]} = NULL, "
             f"{NEST_FIXTURE_REPAIR_TARGET_COLUMNS[key]} = 0, "
             "last_production_at = ?, updated_at = ? WHERE user_id = ? "
             f"AND {owned_col} = 0 AND "
             "(SELECT COALESCE(diamond, 0) FROM users WHERE user_id = ?) >= ?",
             (int(maximum), int(minimum), self._fmt_dt(now), now_text,
              self.user_id, self.user_id, price)),
            ("UPDATE users SET diamond = diamond - ? "
             "WHERE user_id = ? AND diamond >= ?",
             (price, self.user_id, price)),
            ("INSERT INTO diamond_record "
             "(user_id, change_time, change_type, change_amount, before_balance, "
             "after_balance, source, description, op_id) "
             "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
             (self.user_id, now_text, "消耗", -price, int(balance),
              int(balance - price), "四宝补给铺", f"补入{name}", op_id)),
        ]
        if product_id is not None:
            # 商城的“已兑”与兑换记录都以 exchange_history 为准；四宝不进入
            # 背包，但仍应留下一条已完成的兑换记录，避免刷新后销量归零。
            statements.append((
                "INSERT INTO exchange_history "
                "(items_type_id, user_id, product_id, exchange_time, status, "
                "quantity, use_score, use_diamond) "
                "VALUES (6, ?, ?, ?, '已完成', 1, 0, ?)",
                (self.user_id, int(product_id), now_text, price)))
        affected = self._batch(statements)
        if not self._all_applied(affected):
            fresh = self.load()
            current = next((item for item in
                            ((fresh.get("room") or {}).get("nest") or {}
                             ).get("fixtures") or []
                            if item.get("key") == key), {})
            if current.get("owned"):
                return False, f"「{name}」已经补入蛋巢", fresh
            if self.diamond_balance() < price:
                return False, "晶钻余额已变化，请刷新后重试", fresh
            return False, "四宝状态已变化，请刷新后重试", fresh

        if fast:
            # 轻量路径不重新 load 全量状态；只把刚补入的四宝和余额更新到
            # 返回快照里，商城拿余额用，避免再发一次云端读取。
            fixture["owned"] = True
            fixture["durability"] = maximum
            fixture["durability_max"] = maximum
            state["_diamond_balance"] = max(0, balance - price)
            fresh = state
        else:
            fresh = self.load()
        return (True, f"补入「{name}」· 耐久 {maximum}/{maximum} · 晶钻 -{price}",
                fresh)

    def repair_nest_fixture(self, fixture_key: str,
                            state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """开始单件计时修理：扣 1 个对应辅料，到点后耐久回满。

        修理期间蛋巢暂停产蛋；时长按耐久缺口和灵宠修理加成计算。
        修理次数在开始时 +1，失败事务不会扣料或占次数。
        """
        state = state or self.load()
        room = state.get("room") or {}
        nest = room.get("nest") or {}
        fixtures = nest.get("fixtures") or []
        key = str(fixture_key or "")
        fixture = next((item for item in fixtures
                        if str(item.get("key") or "") == key), None)
        if not fixture or key not in NEST_FIXTURE_COLUMNS:
            return False, "蛋巢四宝数据未就绪，请重新进入孵化室", state
        name = fixture.get("display_name") or fixture.get("name") or "该巢具"
        if not fixture.get("owned", True):
            return False, f"{name}缺失，无法修理", state
        if fixture.get("refined"):
            return False, f"{name}已经炼化，无法修理", state
        if fixture.get("depleted"):
            return False, f"{name}已废弃，只能炼化", state
        if fixture.get("repairing"):
            remaining = max(0, int(fixture.get("repair_remaining_seconds") or 0))
            return False, f"{name}正在修理，剩余约 {self.format_remain(remaining)}", state
        used = max(0, int(fixture.get("repairs_used") or 0))
        limit = max(1, int(fixture.get("repair_limit") or NEST_FIXTURE_REPAIR_LIMIT))
        if used >= limit:
            return False, f"{name}修理次数已用完（{limit}/{limit}），只能炼化", state
        maximum = max(1, int(nest.get("durability_max") or NEST_BASE_DURABILITY))
        try:
            value = max(0, min(maximum, int(fixture.get("durability") or 0)))
        except (TypeError, ValueError):
            value = 0
        if value >= NEST_REPAIR_DURABILITY_THRESHOLD:
            return False, (f"{name}耐久 {value}，不低于 "
                           f"{NEST_REPAIR_DURABILITY_THRESHOLD}，暂不需要修理"), state

        bonus = nest_repair_bonus(nest.get("repair_bonus", 0.0))
        quote = nest_repair_quote(key, value, maximum, bonus, self.repair_time_scale)
        if int(quote["cost"]) <= 0 or int(quote["seconds"]) <= 0:
            return False, f"{name}耐久已满，不需要修理", state
        inventory = room.get("repair_items") or self._repair_inventory()
        item = inventory.get(key) or {}
        have = max(0, int(item.get("quantity") or 0))
        if have < int(quote["cost"]):
            item_name = item.get("name") or NEST_REPAIR_ITEMS[key]["name"]
            return False, f"巢具道具不足：{item_name}缺 {int(quote['cost']) - have}", state
        item_id = item.get("item_id")
        if not item_id:
            return False, f"修理道具未配置：{NEST_REPAIR_ITEMS[key]['name']}", state

        now = self.now_fn()
        until = now + timedelta(seconds=int(quote["seconds"]))
        pause_start = _parse_time(nest.get("repair_pause_started_at"))
        pause_until = _parse_time(nest.get("repair_pause_until"))
        if not pause_start or not pause_until or pause_until <= now:
            pause_start = now
            pause_until = until
        else:
            pause_until = max(pause_until, until)

        started_col = NEST_FIXTURE_REPAIR_STARTED_COLUMNS[key]
        until_col = NEST_FIXTURE_REPAIR_UNTIL_COLUMNS[key]
        target_col = NEST_FIXTURE_REPAIR_TARGET_COLUMNS[key]
        repair_col = NEST_FIXTURE_REPAIR_COLUMNS[key]
        _, durability_col = NEST_FIXTURE_COLUMNS[key]
        room_sql = (
            f"UPDATE incubation_rooms SET {started_col} = ?, {until_col} = ?, "
            f"{target_col} = ?, {repair_col} = {repair_col} + 1, "
            "nest_repair_pause_started_at = ?, nest_repair_pause_until = ?, "
            "updated_at = ? WHERE user_id = ? "
            f"AND {repair_col} < ? AND {durability_col} < ? "
            f"AND ({until_col} IS NULL OR {until_col} <= ?) "
            "AND (SELECT COALESCE(quantity, 0) FROM user_items "
            "WHERE user_id = ? AND item_id = ?) >= ?"
        )
        params = [
            self._fmt_dt(now), self._fmt_dt(until), int(maximum),
            self._fmt_dt(pause_start), self._fmt_dt(pause_until), _now_text(),
            self.user_id, int(limit), int(NEST_REPAIR_DURABILITY_THRESHOLD),
            self._fmt_dt(now), self.user_id, int(item_id), int(quote["cost"]),
        ]
        statements = [
            (room_sql, tuple(params)),
            ("UPDATE user_items SET quantity = quantity - ? "
             "WHERE user_id = ? AND item_id = ? AND quantity >= ?",
             (int(quote["cost"]), self.user_id, int(item_id), int(quote["cost"]))),
        ]
        affected = self._batch(statements)
        if not self._all_applied(affected):
            return False, "房间、耐久或修理道具已变化，请刷新后重试", state

        fresh = self._nest_state_with_fixture_change(
            state, key,
            nest_updates={"repair_pause_started_at": pause_start,
                          "repair_pause_until": pause_until},
            repairing=True, durability=value,
            repair_started_at=now, repair_until=until,
            repair_target=maximum,
            repair_remaining_seconds=int(quote["seconds"]),
            repair_seconds=int(quote["seconds"]),
            repair_minutes=round(float(quote["minutes"]), 1),
            repair_cost=int(quote["cost"]),
            repair_restore=int(quote["restore"]),
            repairs_used=used + 1)
        repair_items = fresh.get("room", {}).get("repair_items")
        if not isinstance(repair_items, dict):
            repair_items = copy.deepcopy(inventory)
            fresh.setdefault("room", {})["repair_items"] = repair_items
        fresh_item = repair_items.get(key)
        if isinstance(fresh_item, dict):
            fresh_item["quantity"] = max(0, have - int(quote["cost"]))
            fresh_item["owned"] = fresh_item["quantity"] > 0
        duration_text = self.format_remain(int(quote["seconds"]))
        bonus_text = (f" · 灵宠修理 -{quote['bonus_pct']:.1f}%"
                      if quote["bonus_pct"] > 0 else "")
        return (True, f"开始修理「{name}」：耐久 {value}→{maximum}，"
                      f"消耗 {item.get('name') or NEST_REPAIR_ITEMS[key]['name']}×1，"
                      f"预计 {duration_text}{bonus_text}", fresh)

    def repair_nest(self, state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """兼容旧调用：一次修满四件。玩家界面默认走单件修理。"""
        return self._repair_nest_fixtures(list(NEST_FIXTURE_KEYS), state)

    def _repair_nest_fixtures(self, fixture_keys, state: Optional[Dict] = None
                              ) -> Tuple[bool, str, Dict]:
        """按指定巢具逐件修理；单件和整巢共用同一条事务路径。"""
        state = state or self.load()
        room = state.get("room") or {}
        nest = room.get("nest") or {}
        fixtures = nest.get("fixtures") or []
        fixture_map = {item.get("key"): item for item in fixtures}
        if any(item.get("repairing") for item in fixtures):
            return False, "四宝正在计时修理中，等修理完成后再操作", state
        keys = []
        for key in fixture_keys:
            key = str(key or "")
            if key and key not in keys:
                keys.append(key)
        if not keys:
            return False, "未指定要修理的巢具", state
        if any(key not in NEST_FIXTURE_COLUMNS for key in keys):
            return False, "巢具数据未就绪，请重新进入孵化室", state

        targets = []
        for key in keys:
            fixture = fixture_map.get(key)
            if not fixture:
                return False, "蛋巢四宝数据未就绪，请重新进入孵化室", state
            targets.append(fixture)
        missing = [item for item in targets if not item.get("owned", True)]
        if missing:
            names = "、".join(str(item.get("name")) for item in missing)
            if len(keys) > 1:
                return False, f"四宝未齐，缺少{names}，补齐后才能修理", state
            return False, f"{names}缺失，无法修理", state
        refined = [item for item in targets if item.get("refined")]
        if refined:
            name = refined[0].get("name") or "该巢具"
            return False, f"{name}已经炼化，无法修理", state
        depleted = [item for item in targets if item.get("depleted")]
        if depleted:
            name = depleted[0].get("display_name") or depleted[0].get("name") or "该巢具"
            if len(keys) > 1:
                return False, "四宝中有废弃件，只能单独炼化，不能继续修理", state
            return False, f"{name}已废弃，只能炼化", state

        maximum = max(1, int(nest.get("durability_max") or NEST_BASE_DURABILITY))
        current_values = {}
        for item in fixtures:
            key = str(item.get("key") or "")
            try:
                value = max(0, min(maximum, int(item.get("durability") or 0)))
            except (TypeError, ValueError):
                value = 0
            current_values[key] = value

        # 单件修理门槛：耐久 50 及以上还能正常产蛋，按钮不开放；
        # 旧版整巢修理不再暴露给界面，保留原有一次修满的兼容行为。
        locked = [item for item in targets
                  if current_values.get(str(item.get("key") or ""), 0)
                  >= NEST_REPAIR_DURABILITY_THRESHOLD]
        if locked and len(keys) == 1:
            item = locked[0]
            name = item.get("name") or "该巢具"
            value = current_values.get(str(item.get("key") or ""), 0)
            return False, (f"{name}耐久 {value}，不低于 "
                           f"{NEST_REPAIR_DURABILITY_THRESHOLD}，暂不需要修理"), state

        need = {key: nest_repair_cost(current_values.get(key, 0), maximum)
                for key in keys}
        total = int(sum(need.values()))
        if total <= 0:
            if len(keys) == 1:
                name = targets[0].get("name") or "该巢具"
                return False, f"{name}耐久已满，不需要修理", state
            return False, "四宝耐久已满，不需要修理", state

        maxed = [item for item in targets
                 if int(item.get("repairs_used") or 0) >= NEST_FIXTURE_REPAIR_LIMIT]
        if maxed:
            name = maxed[0].get("name") or "该巢具"
            if len(keys) > 1:
                return False, "四宝中有修理次数已用完的件，不能整巢修理", state
            return False, (f"{name}修理次数已用完"
                           f"（{NEST_FIXTURE_REPAIR_LIMIT}/{NEST_FIXTURE_REPAIR_LIMIT}）"), state

        inventory = room.get("repair_items") or self._repair_inventory()
        shortage = []
        for key, count in need.items():
            if count <= 0:
                continue
            item = inventory.get(key) or {}
            have = max(0, int(item.get("quantity") or 0))
            if have < count:
                shortage.append(
                    f"{item.get('name') or NEST_REPAIR_ITEMS[key]['name']}缺 {count - have}")
        if shortage:
            return False, "巢具道具不足：" + "、".join(shortage), state

        def production_ready(values):
            if any(not item.get("owned", True)
                   or values.get(str(item.get("key")), 0) <= 0
                   for item in fixtures):
                return False
            return bool(nest_allowed_qualities(min(values.values())))

        ready_before = production_ready(current_values)
        new_values = dict(current_values)
        for key in keys:
            new_values[key] = maximum
        ready_after = production_ready(new_values)
        last_prod = room.get("last_production_at")
        # 从“不能产蛋”修到“能产蛋”时从当前时刻重新计时，避免把停产期补成一批蛋；
        # 耐久不足（1–3）也算停产，修到 4 以上才恢复节奏。
        # 只是把一件修得更满、整体本来就产蛋就绪时，保留原节奏。
        if ready_after and not ready_before:
            next_base = self.now_fn()
        elif last_prod:
            next_base = last_prod
        else:
            next_base = self.now_fn()

        guards = []
        guard_params = []
        debits = []
        for key, count in need.items():
            if count <= 0:
                continue
            item = inventory.get(key) or {}
            item_id = item.get("item_id")
            if not item_id:
                return False, f"修理道具未配置：{NEST_REPAIR_ITEMS[key]['name']}", state
            # 条件扣减：任何一件数量不够，整批事务都会有一条影响 0 行。
            guards.append("(SELECT COALESCE(quantity, 0) FROM user_items "
                          " WHERE user_id = ? AND item_id = ?) >= ?")
            guard_params.extend((self.user_id, int(item_id), int(count)))
            debits.append((
                "UPDATE user_items SET quantity = quantity - ? "
                "WHERE user_id = ? AND item_id = ? AND quantity >= ?",
                (int(count), self.user_id, int(item_id), int(count))))

        assignments = ["nest_durability = ?", "last_production_at = ?", "updated_at = ?"]
        params = [int(min(new_values.values())), self._fmt_dt(next_base), _now_text()]
        for key in keys:
            assignments.append(f"{NEST_FIXTURE_COLUMNS[key][1]} = ?")
            params.append(int(maximum))
            repair_col = NEST_FIXTURE_REPAIR_COLUMNS[key]
            assignments.append(f"{repair_col} = {repair_col} + 1")
        room_sql = (f"UPDATE incubation_rooms SET {', '.join(assignments)} "
                    "WHERE user_id = ?")
        params.append(self.user_id)
        if guards:
            room_sql += " AND " + " AND ".join(guards)
            params.extend(guard_params)
        repair_guards = [f"{NEST_FIXTURE_REPAIR_COLUMNS[key]} < ?" for key in keys]
        if repair_guards:
            room_sql += " AND " + " AND ".join(repair_guards)
            params.extend([NEST_FIXTURE_REPAIR_LIMIT] * len(repair_guards))
        statements = [(room_sql, tuple(params))]
        statements.extend(debits)
        affected = self._batch(statements)
        if not self._all_applied(affected):
            return False, "房间或修理道具已变化，请刷新后重试", state

        fresh = self.load()
        fresh_nest = (fresh.get("room") or {}).get("nest") or {}
        fresh_map = {item.get("key"): item for item in fresh_nest.get("fixtures") or []}
        shown = int(fresh_nest.get("durability", min(new_values.values())))
        shown_max = int(fresh_nest.get("durability_max", maximum))
        used = "、".join(f"{NEST_REPAIR_ITEMS[key]['name']}×{count}"
                        for key, count in need.items() if count > 0)
        if len(keys) == 1:
            fresh_fixture = fresh_map.get(keys[0]) or {}
            name = (targets[0].get("display_name") or targets[0].get("name")
                    or NEST_REPAIR_ITEMS[keys[0]]["name"])
            target_value = int(fresh_fixture.get("durability", maximum))
            used_count = int(fresh_fixture.get("repairs_used") or 0)
            return (True, f"{name}修好：耐久 {target_value}/{shown_max}，消耗 {used}"
                          f" · 累计修理 {used_count}/{NEST_FIXTURE_REPAIR_LIMIT}", fresh)
        return (True, f"四宝修好：最低耐久 {shown}/{shown_max}，消耗 {used}"
                      f" · 四件修理次数各 +1", fresh)

    def upgrade_room(self, state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """升 1 级。大跨度升级走 upgrade_room_milestone()，避免点 100 次。"""
        state = state or self.load()
        room = state["room"]
        level = int(room["level"])
        if level >= ROOM_MAX_LEVEL:
            return False, "房间已满级", state
        target = level + 1
        cost = room_level_cost(level)
        if room["fragments"] < cost:
            return False, f"蛋壳碎片不足，还差 {cost - room['fragments']:,}", state
        affected = self._batch([
            ("UPDATE incubation_rooms SET room_level = ?, fragments = fragments - ?, "
             "updated_at = ? WHERE user_id = ? AND room_level = ? AND fragments >= ?",
             (target, cost, _now_text(), self.user_id, level, cost))
        ])
        if not self._batch_applied(affected):
            return False, "房间状态已变化，请刷新后重试", state
        room["fragments"] = int(room["fragments"]) - cost
        self._apply_room_level(state, target)
        gifts = self._grant_slot_gifts_if_needed(state)
        message = f"房间升到 Lv.{target}"
        if gifts:
            message += " · " + "；".join(gifts)
        return True, message, state

    def upgrade_room_milestone(self, state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """一次升到下一个里程碑（10/50/100），总价一次结清。"""
        state = state or self.load()
        room = state["room"]
        level = int(room["level"])
        target = room.get("milestone_level")
        if not target or int(target) <= level:
            return False, "房间已满级", state
        target = int(target)
        levels = target - level
        cost = room_total_cost(level, target)
        if room["fragments"] < cost:
            return False, f"蛋壳碎片不足，还差 {cost - room['fragments']:,}", state
        affected = self._batch([
            ("UPDATE incubation_rooms SET room_level = ?, fragments = fragments - ?, "
             "updated_at = ? WHERE user_id = ? AND room_level = ? AND fragments >= ?",
             (target, cost, _now_text(), self.user_id, level, cost))
        ])
        if not self._batch_applied(affected):
            return False, "房间状态已变化，请刷新后重试", state
        room["fragments"] = int(room["fragments"]) - cost
        self._apply_room_level(state, target)
        gifts = self._grant_slot_gifts_if_needed(state)
        message = f"房间升到 Lv.{target}（+{levels} 级）"
        if gifts:
            message += " · " + "；".join(gifts)
        return True, message, state


    def upgrade_pod(self, slot: int, state: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        state = state or self.load()
        target = next((s for s in state["slots"] if s["slot"] == int(slot)), None)
        if target is None or not target["unlocked"]:
            return False, "该槽位尚未解锁", state
        pod = target["pod"]
        if not pod["next_tier"]:
            return False, "该孵化仓已满级", state
        cost = int(pod["upgrade_cost"])
        if state["room"]["fragments"] < cost:
            return False, f"蛋壳碎片不足，还差 {cost - state['room']['fragments']:,}", state
        if target["state"] not in ("empty", "complete"):
            return False, "孵化中不能升级仓体", state
        hidden_queue = (int(target.get("queue_count", 0) or 0)
                        > len(target.get("queue") or []))
        self._batch([
            ("UPDATE incubation_rooms SET fragments = fragments - ?, updated_at = ? "
             "WHERE user_id = ? AND fragments >= ?", (cost, _now_text(), self.user_id, cost)),
            ("UPDATE incubation_slots SET pod_tier = ? "
             "WHERE user_id = ? AND slot = ? AND pod_tier = ?",
             (pod["next_tier"], self.user_id, int(slot), pod["tier"])),
        ])
        new_pod = POD_TIERS[pod["next_tier"]]
        state["room"]["fragments"] -= cost
        target["pod_tier"] = new_pod["tier"]
        target["pod"] = new_pod
        target["queue_max"] = pod_queue_capacity(new_pod["tier"])
        target["queue"] = list(target.get("queue") or [])[:target["queue_max"]]
        target["queue_overflow"] = max(
            0, int(target.get("queue_count", 0) or 0) - target["queue_max"])
        target["care_event_limit"] = care_event_limit(new_pod["tier"])
        state["room"]["total_pod_speed"] = max(
            [float(s.get("total_speed", state["room"]["speed"])) for s in state["slots"]]
            or [state["room"]["speed"]])
        # 旧版本可能留下超过当前上限的队列；升级后容量变大，
        # 必须重新加载完整队列，不能继续用 state 里被截断的旧列表。
        if hidden_queue:
            return True, f"升级为{new_pod['label']}", self.load()
        return True, f"升级为{new_pod['label']}", state

    # ---------------------------------------------------------------- format
    @staticmethod
    def format_remain(seconds: int) -> str:
        seconds = max(0, int(seconds))
        days, remain = divmod(seconds, 86400)
        if days:
            hours = remain // 3600
            return f"{days}天{hours}时"
        if seconds >= 3600:
            hours, remain = divmod(seconds, 3600)
            return f"{hours}时{remain // 60:02d}分"
        return f"{seconds // 60:02d}:{seconds % 60:02d}"

    @staticmethod
    def state_label(slot: Dict) -> str:
        if slot["state"] == "locked":
            return "未解锁"
        if slot["state"] == "empty":
            pending = int(slot.get("pending_count", 0) or 0)
            if pending:
                return f"待领 {pending} 枚"
            return "已选中 · 空仓" if slot["selected"] else "空仓"
        if slot["state"] == "incubating":
            active = slot.get("active_care") or {}
            if active:
                return f"照料事件 · {active.get('name', '待处理')}"
            return f"孵化中 {IncubationService.format_remain(slot['remain'])}"
        if slot["state"] == "spoiled":
            return "已腐败 · 可收壳"
        return "已破壳 · 可领取"



