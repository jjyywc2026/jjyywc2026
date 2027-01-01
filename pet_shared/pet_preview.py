"""待领灵宠的稳定预览数据。

觅宠境里的灵宠还没结缘，pets 表里没有它的四维和天赋槽。为了让玩家
在决定迎回/结缘前就能看清“这只带什么印、首个天赋是什么、基础四维
大概多少”，这里按蛋的全局唯一编号做一次稳定掷骰：

- 同一个 egg_uid 每次得到完全相同的灵印、天赋类型和成色；
- 结缘真正建宠时把同一组预掷结果传给 PetService，预览与入库不会
  出现“看到的是国学，领回来变成时享”的错配；
- 变异仍只在结缘时判定。变异后品质统一为金并乘 1.10，所以卡面
  显示的是“未变异基础值”，变异只会更高，不会更低。
"""

from __future__ import annotations

import hashlib
import random
from typing import Dict

from .pet_rules import (
    INSIGNIAS,
    INSIGNIA_KEYS,
    TALENTS,
    combined_stats,
    insignia_name,
    learning_bonus,
    slot_count,
    talent_grade,
    talent_grade_name,
    talent_value,
)


def _seed_for_egg(egg_uid: str) -> int:
    """把蛋编号压成稳定种子；不依赖进程内随机状态或启动顺序。"""
    raw = str(egg_uid or "unknown").encode("utf-8")
    return int.from_bytes(hashlib.sha256(raw).digest()[:8], "big")


def roll_for_egg(egg_uid: str) -> Dict:
    """预掷灵印、首槽天赋与成色；建宠时原样复用。"""
    rng = random.Random(_seed_for_egg(egg_uid))
    insignia = rng.choice(INSIGNIA_KEYS)
    talent_type = rng.choice(INSIGNIAS[insignia]["talents"])
    roll_pct = round(rng.uniform(80.0, 120.0), 1)
    return {
        "insignia": insignia,
        "talent_type": talent_type,
        "roll_pct": roll_pct,
    }


def talent_value_text(talent_type: str, value: float) -> str:
    """和灵宠详情页同一口径，不把时享写成分钟/秒。"""
    meta = TALENTS.get(str(talent_type), {})
    kind = meta.get("kind")
    if kind == "minute":
        return f"+{float(value or 0):.1f}"
    if kind == "pp":
        return f"+{float(value or 0) * 100:.3f}pp"
    return f"+{float(value or 0) * 100:.2f}%"


def build_pet_preview(zodiac: int, quality: str, egg_uid: str) -> Dict:
    """按破壳时的生肖/品质，组一份“未变异”的灵宠面板预览。"""
    roll = roll_for_egg(egg_uid)
    insignia = roll["insignia"]
    talent_type = roll["talent_type"]
    roll_pct = float(roll["roll_pct"])
    quality = str(quality or "normal")
    talent = {
        "id": 0,
        "pet_id": 0,
        "slot_index": 1,
        "talent_type": talent_type,
        "roll_pct": roll_pct,
        "value_locked": False,
    }
    pet = {
        "id": 0,
        "zodiac": int(zodiac or 0),
        "quality": quality,
        "star": 1,
        "level": 1,
        "mutation": False,
        "insignia": insignia,
        "spirit": 0,
        "intimacy": 0,
        "equipped": 0,
        "talents": [talent],
    }
    value = talent_value(talent_type, roll_pct, quality, 1, False, insignia)
    stats = combined_stats(pet, [talent], 0)
    learning = learning_bonus([talent], quality, 1, False, insignia)
    meta = TALENTS.get(talent_type, {})
    # 和灵宠详情同一口径：照料/孵化/修理是百分比，耐久是固定值。
    def _pct(value):
        return f"+{float(value or 0) * 100:.1f}%" if float(value or 0) > 0.0001 else "—"

    def _repair_pct(value):
        # 修理是“缩短修理时间”，详情页用负号表达收益，卡面必须同口径。
        return f"-{float(value or 0) * 100:.1f}%" if float(value or 0) > 0.0001 else "—"

    def _fixed(value):
        # 详情页耐久按一位小数展示；卡面不能显示 0.448 这种过长尾数。
        return f"+{float(value or 0):.1f}" if float(value or 0) > 0.0001 else "—"

    stat_texts = (
        ("照料", _pct(stats.get("care"))),
        ("孵化", _pct(stats.get("hatch"))),
        ("修理", _repair_pct(stats.get("repair"))),
        ("耐久", _fixed(stats.get("endurance"))),
    )
    return {
        "insignia": insignia,
        "insignia_name": insignia_name(insignia),
        "talent_type": talent_type,
        "talent_name": str(meta.get("name") or talent_type),
        "talent_value": value,
        "talent_text": talent_value_text(talent_type, value),
        "talent_grade": talent_grade(roll_pct),
        "talent_grade_name": talent_grade_name(roll_pct),
        "roll_pct": roll_pct,
        "stats": stats,
        "stat_texts": stat_texts,
        "learning": learning,
        "slot_count": slot_count(1, quality),
    }

