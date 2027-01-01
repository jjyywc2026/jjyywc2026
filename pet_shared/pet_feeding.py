# -*- coding: utf-8 -*-
"""觅宠境三阶段喂养与结缘规则。

这一层只做纯规则：生肖归类、当前阶段、单次收益与附加效果。
数据库扣道具、写亲密度和页面绘制分别由 incubation_service 与 meet_grove 负责，
这样喂养数值可以单独测试，不会把 pygame 拖进业务用例。
"""

from __future__ import annotations

import random
from typing import Dict, Optional

AFFINITY_MAX = 100
RAPPORT_MAX = 5

# 默契系统（替代原来的“心情 / 烦躁”）：
# - 游戏里不存在“喂错”：界面只展示本阶段、本食性的道具，服务层也只接受
#   阶段和食性同时匹配的道具；所有成功喂养都是正向互动。
# - 每次成功喂养按道具的默契概率 +1 默契，清心铃 100% +1；不产生任何负值。
# - 默契 0~5 从入谷保留到结缘，只在结缘时一次性兑现；不残留第二套养成数值。
#   2~3 点亲密 +1，4~5 点亲密 +2；结缘时每点 +4% 碎片，0%~+20%。
# - 结缘时每点默契 +4% 碎片，范围 0%~+20%。
# 这样玩家不需要猜“会不会喂错”，只需要按阶段把这一只照顾好。
RAPPORT_GAIN_BONUS = 2       # 默契 4~5 时亲密 +2
RAPPORT_BOND_PCT = 4         # 每点默契结缘礼 +4%
BOND_BONUS_MAX = 20

STAGE_LAYOUT = (
    ("meet", "初遇"),
    ("know", "相知"),
    ("heart", "同心"),
    ("bond", "结缘"),
)
# 阶段按亲密度上限的 40% / 80% 切分；上限 100 时正好是 0–39 / 40–79 / 80–99 / 100。
STAGE_SPLIT_RATIOS = (0.4, 0.8)


def build_stages(affinity_max=None):
    """按亲密度上限重建四段阶段表，返回 (STAGES, STAGE_CAPS)。"""
    max_v = max(2, int(affinity_max if affinity_max is not None else AFFINITY_MAX))
    first = max(1, int(round(max_v * STAGE_SPLIT_RATIOS[0])) - 1)
    second = max(first + 1, int(round(max_v * STAGE_SPLIT_RATIOS[1])) - 1)
    third = max(second + 1, max_v - 1)
    caps = (first, second, third, max_v)
    hints = (
        "用主粮慢慢熟悉",
        "用互动道具提升亲密度和默契",
        f"用冲刺道具冲满 {max_v}",
        "亲密度已满，可用「觅宠结缘信物」结缘",
    )
    rows = []
    low = 0
    for (key, name), cap, hint in zip(STAGE_LAYOUT, caps, hints):
        rows.append((key, int(low), int(cap), name, hint))
        low = int(cap) + 1
    return tuple(rows), caps


STAGES, STAGE_CAPS = build_stages()
STAGE_NAMES = {key: name for key, _low, _high, name, _hint in STAGES}
STAGE_HINTS = {key: hint for key, _low, _high, _name, hint in STAGES}
STAGE_BY_ITEM = {"main": "meet", "interact": "know", "sprint": "heart"}


def rebuild_stages(affinity_max) -> None:
    """后台改亲密度上限时重建阶段；STAGE_NAMES/HINTS 就地改，保持引用有效。"""
    global AFFINITY_MAX, STAGES, STAGE_CAPS
    AFFINITY_MAX = int(affinity_max)
    STAGES, STAGE_CAPS = build_stages(AFFINITY_MAX)
    STAGE_NAMES.clear()
    STAGE_NAMES.update({key: name for key, _l, _h, name, _hint in STAGES})
    STAGE_HINTS.clear()
    STAGE_HINTS.update({key: hint for key, _l, _h, _name, hint in STAGES})
    bond = BOND_ITEMS.get("觅宠结缘信物")
    if isinstance(bond, dict):
        bond["desc"] = GROVE_BOND_DESC_TPL.format(max=AFFINITY_MAX)

CATEGORY_GRASS = "grass"
CATEGORY_MEAT = "meat"
CATEGORY_OMNI = "omni"
CATEGORY_SPIRIT = "spirit"

CATEGORIES = {
    CATEGORY_GRASS: dict(
        name="草食类", zodiacs=(2, 4, 7, 8),
        zodiac_text="牛、兔、马、羊", diet="草、谷物、花蜜",
    ),
    CATEGORY_MEAT: dict(
        name="肉食类", zodiacs=(3, 6, 11),
        zodiac_text="虎、蛇、狗", diet="肉食、肉干",
    ),
    CATEGORY_OMNI: dict(
        name="杂食类", zodiacs=(1, 9, 10, 12),
        zodiac_text="鼠、猴、鸡、猪", diet="灵果、谷物、杂食",
    ),
    CATEGORY_SPIRIT: dict(
        name="灵食类", zodiacs=(5,),
        zodiac_text="龙", diet="灵气、灵露",
    ),
}

# stage：main/interact/sprint；gain：单次随机区间；effect：附加效果。
# shard 的 value 是掉落数量，chance 是独立概率；rapport 的 value 是默契点数，
# chance 是触发概率。所有成功喂养都是正向互动，没有负向状态。
ITEMS = {
    "觅宠月芽穗": dict(
        category=CATEGORY_GRASS, stage="main", kind="主粮",
        gain=(2, 5), effect=("rapport", 1, 0.30), price=30,
        image="pet_feed_grass_main.png",
        desc="月芽初抽的穗子，带草谷与花蜜的清气，草食灵宠最安心的味道。"),
    "觅宠赤霞肉羹": dict(
        category=CATEGORY_MEAT, stage="main", kind="主粮",
        gain=(2, 5), effect=("rapport", 1, 0.30), price=35,
        image="pet_feed_meat_main.png",
        desc="赤霞石上慢炖的肉羹，热气里有一线野性，肉食灵宠闻着就会靠近。"),
    "觅宠星梦果": dict(
        category=CATEGORY_OMNI, stage="main", kind="主粮",
        gain=(3, 6), effect=("shard", 1, 0.20), rapport_chance=0.30, price=40,
        image="pet_feed_omni_main.png",
        desc="果皮上浮着星屑的灵果，果肉兼有谷香与蜜味，杂食灵宠的日常主粮。"),
    "觅宠云梦灵露": dict(
        category=CATEGORY_SPIRIT, stage="main", kind="主粮",
        gain=(3, 7), effect=("shard", 1, 0.25), rapport_chance=0.30, price=45,
        image="pet_feed_spirit_main.png",
        desc="云梦泽凝下的一滴灵露，入口化成细光，只有灵食类能真正饮尽。"),

    "觅宠云绒球": dict(
        category=CATEGORY_GRASS, stage="interact", kind="互动",
        gain=(5, 10), effect=("rapport", 1, 0.50), price=50,
        image="pet_feed_grass_interact.png",
        desc="用云苔绒搓成的小球，滚过草地会沾一身软光，草食灵宠追着它跑。"),
    "觅宠清心铃": dict(
        category=CATEGORY_MEAT, stage="interact", kind="互动",
        gain=(6, 11), effect=("rapport", 1, 1.0), price=55,
        image="pet_feed_meat_interact.png",
        desc="铃声清越，能把肉食灵宠竖起的鬃毛一点点按平，默契也随铃声通透起来。"),
    "觅宠云梦匣": dict(
        category=CATEGORY_OMNI, stage="interact", kind="互动",
        gain=(7, 12), effect=("shard", 2, 0.25), rapport_chance=0.40, price=60,
        image="pet_feed_omni_interact.png",
        desc="会自己变换花纹的云梦匣，打开时有小颗星屑蹦出来，杂食灵宠最爱翻它。"),
    "觅宠追光镜": dict(
        category=CATEGORY_SPIRIT, stage="interact", kind="互动",
        gain=(8, 14), effect=("shard", 2, 0.30), rapport_chance=0.40, price=65,
        image="pet_feed_spirit_interact.png",
        desc="镜面追着一缕游光转，灵食灵宠会盯着镜里自己的影子看很久。"),

    "觅宠九转梦果": dict(
        category=CATEGORY_GRASS, stage="sprint", kind="冲刺",
        gain=(18, 30), effect=("shard", 1, 0.25), rapport_chance=0.20, price=80,
        image="pet_feed_grass_sprint.png",
        desc="九道年轮绕成一枚梦果，咬开时草浪翻涌，能把最后一段亲近推到圆满。"),
    "觅宠烈风晶": dict(
        category=CATEGORY_MEAT, stage="sprint", kind="冲刺",
        gain=(16, 28), effect=("shard", 2, 0.25), rapport_chance=0.20, price=85,
        image="pet_feed_meat_sprint.png",
        desc="风眼深处结出的赤色晶体，握在手里有猎猎声，肉食灵宠会主动凑近。"),
    "觅宠流星露": dict(
        category=CATEGORY_OMNI, stage="sprint", kind="冲刺",
        gain=(15, 25), effect=("shard", 3, 0.30), rapport_chance=0.20, price=90,
        image="pet_feed_omni_sprint.png",
        desc="流星掠过灵谷时接住的一线光露，甜里带一点灼意，杂食灵宠会一口饮尽。"),
    "觅宠星辉露": dict(
        category=CATEGORY_SPIRIT, stage="sprint", kind="冲刺",
        gain=(15, 25), effect=("shard", 5, 0.35), rapport_chance=0.20, price=95,
        image="pet_feed_spirit_sprint.png",
        desc="星辉沉在露底，晃一晃就亮成一条细河，只有灵食类承受得住这份光。"),
}

# 12 件套的稳定顺序（后台面板按这个顺序排，与 ITEMS 的书写顺序一致）。
FEED_ITEM_NAMES = (
    "觅宠月芽穗", "觅宠赤霞肉羹", "觅宠星梦果", "觅宠云梦灵露",
    "觅宠云绒球", "觅宠清心铃", "觅宠云梦匣", "觅宠追光镜",
    "觅宠九转梦果", "觅宠烈风晶", "觅宠流星露", "觅宠星辉露",
)

# 灵犀铃是走失/死亡遗落里才有的通用喂食道具：
# 不看食性、不看阶段，任何一只未结缘灵宠都能用，单次亲密加成明显高于
# 同阶段普通粮，并且固定 +1 默契。它不进入三阶段套装的枚举，
# 因此商城分类、阶段卡和食性校验仍只认原本的 12 件套。
UNIVERSAL_FEED_NAME = "灵犀铃"
UNIVERSAL_FEED = dict(
    category=None, stage="universal", kind="通用",
    gain=(20, 30), effect=("rapport", 1, 1.0), price=0,
    image="pet_affinity_bell_icon.png",
    desc="灵谷深处结出的铃音，三阶段、全食性通用；摇响一次即可大幅拉近距离。")
ITEMS[UNIVERSAL_FEED_NAME] = UNIVERSAL_FEED

GROVE_BOND_DESC_TPL = ("灵谷里结下的第一份信物。觅宠境迎回时使用："
                       "亲密度满 {max} 后消耗 1 件完成结缘。")

BOND_ITEMS = {
    "觅宠结缘信物": dict(
        price=100, image="pet_feed_bond_token.png",
        desc=GROVE_BOND_DESC_TPL.format(max=AFFINITY_MAX)),
    "觅宠灵契书": dict(
        price=100, image="pet_feed_bond_contract.png",
        desc="写有灵契的正式书卷。灵宠阁补结缘时使用："
             "选中后直接结缘，不要求亲密度。"),
}
BOND_ITEM_NAMES = tuple(BOND_ITEMS)
# 两种信物分开用：灵谷看亲密度，灵宠阁直接补结缘。
GROVE_BOND_ITEM = "觅宠结缘信物"
PET_HOUSE_BOND_ITEM = "觅宠灵契书"

FX_NAMES = {
    CATEGORY_GRASS: "梦境草浪",
    CATEGORY_MEAT: "风纹",
    CATEGORY_OMNI: "流星",
    CATEGORY_SPIRIT: "星辉",
}


def category_for(zodiac: int) -> str:
    try:
        zodiac = int(zodiac)
    except (TypeError, ValueError):
        zodiac = 0
    for key, meta in CATEGORIES.items():
        if zodiac in meta["zodiacs"]:
            return key
    return CATEGORY_OMNI


def stage_for(affinity: int) -> str:
    value = max(0, int(affinity or 0))
    if value >= AFFINITY_MAX:
        return "bond"
    if value > STAGE_CAPS[1]:
        return "heart"
    if value > STAGE_CAPS[0]:
        return "know"
    return "meet"


def stage_meta(affinity: int) -> Dict:
    key = stage_for(affinity)
    for item_key, low, high, name, hint in STAGES:
        if item_key == key:
            return dict(key=key, low=low, high=high, name=name, hint=hint)
    return dict(key="meet", low=0, high=STAGE_CAPS[0], name="初遇", hint="")


def items_for(zodiac: int):
    """该生肖对应的三件套：主粮 / 互动 / 冲刺。"""
    category = category_for(zodiac)
    return [meta for meta in ITEMS.values() if meta["category"] == category]


def item_names_for(zodiac: int):
    return [name for name, meta in ITEMS.items()
            if meta["category"] == category_for(zodiac)]


def gain_text(meta: Dict) -> str:
    low, high = meta["gain"]
    return f"+{low}~{high}"


def effect_text(meta: Dict) -> str:
    """卡片上的一行效果说明，按“默契 → 额外掉落”排序。"""
    parts = []
    effect = meta.get("effect")
    kind = effect[0] if effect else ""
    if kind == "rapport":
        parts.append(f"默契{int(round(float(effect[2]) * 100))}%")
    elif meta.get("rapport_chance"):
        parts.append(f"默契{int(round(float(meta['rapport_chance']) * 100))}%")
    if effect and kind == "shard":
        _kind, value, chance = effect
        parts.append(f"碎片×{int(value)} {int(round(float(chance) * 100))}%")
    return " · ".join(parts)


def rapport_gain_modifier(rapport: int) -> int:
    """默契对单次亲密度的加成，0~+2；默契只增不减。"""
    rapport = max(0, min(RAPPORT_MAX, int(rapport or 0)))
    if rapport >= 4:
        return RAPPORT_GAIN_BONUS
    return 1 if rapport >= 2 else 0


def bond_reward_pct(rapport: int) -> float:
    """结缘碎片加成百分比：每点默契 +N%，封顶 M%（默认 4% / 20%）。

    这两个值已经后台化（``pet_config`` 会按浮点写回模块常量），
    所以返回值必须是 float，不能再当 int 用 ``%d`` 拼接。
    """
    rapport = max(0, min(RAPPORT_MAX, int(rapport or 0)))
    return float(min(BOND_BONUS_MAX, rapport * float(RAPPORT_BOND_PCT)))


def bond_reward_multiplier(rapport: int) -> float:
    return 1.0 + bond_reward_pct(rapport) / 100.0


def signed_text(value, digits: int = 2) -> str:
    """带符号的数值文案：整数就写成「+2」，小数保留去尾零的「+2.5」。

    后台把默契加成改成浮点以后，``{value:+d}`` 会直接抛 ValueError，
    所有对玩家展示这类数值的地方统一走这里。
    """
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return str(value)
    body = ("%." + str(max(0, int(digits))) + "f") % abs(number)
    if "." in body:
        body = body.rstrip("0").rstrip(".")
    if number > 0:
        return "+" + body
    if number < 0:
        return "-" + body
    # 0 也带正号：和原来的 ``{value:+d}`` 写法保持完全一致，界面不跳字。
    return "+" + body


def rapport_effect_text(rapport: int) -> str:
    """面板状态行：把默契翻译成玩家能预期的收益。"""
    modifier = rapport_gain_modifier(rapport)
    pct = bond_reward_pct(rapport)
    return f"亲密 {signed_text(modifier)} · 结缘礼 {signed_text(pct)}%"


def _rand(rng) -> float:
    try:
        return float(rng.random())
    except AttributeError:
        return random.random()


def _randint(rng, low: int, high: int) -> int:
    try:
        return int(rng.randint(low, high))
    except AttributeError:
        return random.randint(low, high)


def _add_rapport(current: int, amount: int, flags: list) -> int:
    """默契只增不减；已满时不再显示虚假的 +N。"""
    if amount <= 0 or current >= RAPPORT_MAX:
        return current
    added = min(int(amount), RAPPORT_MAX - current)
    if added > 0:
        flags.append(f"默契 +{added}")
    return current + added


def feed_result(item_name: str, zodiac: int, affinity: int,
                rapport: int = 0, rng=None) -> Dict:
    """计算一次喂养结果，不写库。

    返回 gain/after/effect/stage/... 供服务层与 UI 共用。

    游戏里不存在“喂错”：
    - 界面只展示本阶段、本食性的道具；
    - 这里仍保留两道硬校验，阶段或食性不匹配时直接拒绝，不扣道具、
      不产生收益、也不会降低任何状态。正常操作不会走到这两条分支。
    """
    meta = ITEMS.get(str(item_name))
    if meta is None:
        return dict(ok=False, message="这不是可以互动的觅宠道具")
    current = max(0, min(AFFINITY_MAX, int(affinity or 0)))
    if current >= AFFINITY_MAX:
        return dict(ok=False, message="亲密度已满，无需再喂；可用信物直接结缘", stage="bond")

    rng = rng or random
    if str(item_name) == UNIVERSAL_FEED_NAME:
        # 通用粮走单独分支：不校验食性 / 阶段，只受“未满上限”限制。
        low, high = UNIVERSAL_FEED["gain"]
        rapport_before = max(0, min(RAPPORT_MAX, int(rapport or 0)))
        modifier = rapport_gain_modifier(rapport_before)
        gain = max(1, min(_randint(rng, int(low), int(high)) + modifier,
                          AFFINITY_MAX - current))
        flags = []
        new_rapport = _add_rapport(rapport_before, 1, flags)
        flags.append("灵犀共鸣")
        return dict(
            ok=True, gain=gain, after=current + gain,
            effect="rapport", effect_value=1, effect_chance=1.0,
            rapport=new_rapport, rapport_before=rapport_before,
            rapport_delta=new_rapport - rapport_before,
            modifier=modifier, stage=stage_for(current),
            stage_name=STAGE_NAMES.get(stage_for(current), ""),
            native=False, right_stage=True, universal=True,
            flags=flags, fx="灵犀共鸣",
            item=dict(UNIVERSAL_FEED, name=str(item_name)),
        )

    category = category_for(zodiac)
    if meta["category"] != category:
        return dict(
            ok=False,
            message=(f"「{item_name}」和它的食性不符，"
                     "请使用这一阶段对应的灵宠道具"),
        )
    stage = stage_for(current)
    need_stage = STAGE_BY_ITEM.get(meta["stage"])
    if need_stage != stage:
        need_name = STAGE_NAMES.get(need_stage, "")
        now_name = STAGE_NAMES.get(stage, "")
        return dict(
            ok=False, stage=stage, required_stage=need_stage,
            message=(f"「{item_name}」是{need_name}阶段专用，"
                     f"当前是{now_name}阶段，不能使用"),
        )

    low, high = meta["gain"]
    base = _randint(rng, int(low), int(high))
    rapport_before = max(0, min(RAPPORT_MAX, int(rapport or 0)))
    modifier = rapport_gain_modifier(rapport_before)
    gain = max(1, min(base + modifier, AFFINITY_MAX - current))
    after = current + gain

    effect = None
    effect_value = 0
    effect_chance = 0.0
    new_rapport = rapport_before
    flags = []

    # 先结算道具本身的附加效果。shard 与默契是两条独立判定；
    # 带 rapport 效果的道具不再重复读 rapport_chance。
    if meta.get("effect"):
        kind, value, chance = meta["effect"]
        if _rand(rng) < float(chance):
            effect, effect_value, effect_chance = kind, int(value), float(chance)
    if effect == "rapport":
        new_rapport = _add_rapport(new_rapport, effect_value, flags)
    elif meta.get("rapport_chance"):
        if _rand(rng) < float(meta["rapport_chance"]):
            new_rapport = _add_rapport(new_rapport, 1, flags)

    if modifier > 0:
        flags.append(f"默契加成 +{modifier}")

    fx = ""
    if after >= AFFINITY_MAX and meta["stage"] == "sprint":
        fx = FX_NAMES.get(category, "星辉")

    return dict(
        ok=True, gain=gain, after=after, effect=effect,
        effect_value=effect_value, effect_chance=effect_chance,
        rapport=new_rapport, rapport_before=rapport_before,
        rapport_delta=new_rapport - rapport_before,
        modifier=modifier,
        stage=stage, stage_name=STAGE_NAMES.get(stage, ""),
        native=True, right_stage=True,
        flags=flags, fx=fx, item=dict(meta, name=str(item_name)),
    )


def bond_available(affinity: int) -> bool:
    return int(affinity or 0) >= AFFINITY_MAX


