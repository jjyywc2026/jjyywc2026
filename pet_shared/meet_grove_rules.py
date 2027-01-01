"""觅宠境的共享规则：20 只上限、48 小时离谷风险、走失 / 死亡掉落。

页面只负责展示和把“该结算谁”交给服务层，所有百分比与结局权重都集中
在这里，避免 UI 和后台各算一套，出现“面板写 62%、实际按 50% 掷”的偏差。

口径：
- 每只灵宠从破壳（incubation_pending.completed_at）开始计时。
- 走失率、死亡率是从破壳起累计的发生概率，48 小时合计 100%。
- 满 48 小时后必定二选一：走失 62%，死亡 38%。
- 未满 48 小时但灵谷超过 20 只时，风险最高的先离开，结局仍按 62/38。
- 已腐烂的破壳蛋不属于灵谷灵宠，不参与展示、超限与自然流失。
- 孵化仓里可领的最后一只（grove_only=0）仍归孵化仓，不进入灵谷，
  也不吃灵谷的 48 小时风险；只有更早破壳、已入灵谷的才参与。
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# 灵谷同时最多陈列 / 保留 20 只。
MEET_GROVE_LIMIT = 20
# 从破壳到强制离谷的时间。
MEET_GROVE_HOURS = 48
MEET_GROVE_SECONDS = MEET_GROVE_HOURS * 3600
# 满 48 小时后的结局权重。
LOST_WEIGHT = 62
DEATH_WEIGHT = 38
# 遗落规则：
# - 走失必掉 1 件该灵宠食性对应的三阶段喂养道具（主粮 / 互动 / 冲刺随机）。
# - 死亡必掉 3 枚「灵犀铃」，它是三阶段、全食性通用的喂食道具。
# 掉落只写 meet_grove_drops，玩家点击后才进背包。
DEATH_DROP_CHANCE = 1.0
DEATH_DROP_ITEM_NAME = "灵犀铃"
DEATH_DROP_QUANTITY = 3
LOST_FEED_DROP_QUANTITY = 1

OUTCOME_LOST = "lost"
OUTCOME_DEAD = "dead"


def configure(limit=None, hours=None, lost_weight=None, death_weight=None,
              death_drop_chance=None, death_drop_quantity=None,
              lost_feed_drop_quantity=None) -> Dict:
    """后台改值入口：只写模块全局量，所有函数都实时读全局，改完立即生效。

    ``MEET_GROVE_SECONDS`` 必须跟着小时数重算，否则 48 小时改 24 小时时
    计时还是旧值——这是最容易被漏掉的一步。
    """
    global MEET_GROVE_LIMIT, MEET_GROVE_HOURS, MEET_GROVE_SECONDS
    global LOST_WEIGHT, DEATH_WEIGHT, DEATH_DROP_CHANCE
    global DEATH_DROP_QUANTITY, LOST_FEED_DROP_QUANTITY
    if limit is not None:
        MEET_GROVE_LIMIT = max(1, int(limit))
    if hours is not None:
        MEET_GROVE_HOURS = max(1, int(hours))
        MEET_GROVE_SECONDS = MEET_GROVE_HOURS * 3600
    if lost_weight is not None and death_weight is not None:
        lost, death = max(0, int(lost_weight)), max(0, int(death_weight))
        if lost + death == 100:
            LOST_WEIGHT, DEATH_WEIGHT = lost, death
    if death_drop_chance is not None:
        DEATH_DROP_CHANCE = min(1.0, max(0.0, float(death_drop_chance)))
    if death_drop_quantity is not None:
        DEATH_DROP_QUANTITY = max(0, int(death_drop_quantity))
    if lost_feed_drop_quantity is not None:
        LOST_FEED_DROP_QUANTITY = max(0, int(lost_feed_drop_quantity))
    return snapshot()


def snapshot() -> Dict:
    return dict(
        meet_grove_limit=int(MEET_GROVE_LIMIT),
        meet_grove_hours=int(MEET_GROVE_HOURS),
        meet_lost_weight=int(LOST_WEIGHT),
        meet_death_weight=int(DEATH_WEIGHT),
        death_drop_chance=float(DEATH_DROP_CHANCE),
        death_drop_quantity=int(DEATH_DROP_QUANTITY),
        lost_feed_drop_quantity=int(LOST_FEED_DROP_QUANTITY))


def limit_text() -> str:
    return f"{int(MEET_GROVE_LIMIT)} 只"


def hours_text() -> str:
    hours = float(MEET_GROVE_SECONDS) / 3600.0
    if abs(hours - round(hours)) < 1e-9:
        return f"{int(round(hours))} 小时"
    return f"{hours:g} 小时"


def risk_text() -> str:
    return f"{int(LOST_WEIGHT)}% 走失 / {int(DEATH_WEIGHT)}% 死亡"


def rule_line() -> str:
    """一句话口径：给帮助弹窗和角标复用，避免各处自己拼。"""
    return (f"灵谷最多留 {limit_text()}，破壳满 {hours_text()}必离谷"
            f"（{risk_text()}）；走失遗落 {int(LOST_FEED_DROP_QUANTITY)} 件喂养道具，"
            f"死亡遗落 {int(DEATH_DROP_QUANTITY)} 枚{DEATH_DROP_ITEM_NAME}。")


def pending_zodiac(egg: Dict) -> int:
    """待领灵宠的生肖：优先用破壳时写下的值，旧记录用 UID 稳定回退。

    早期 pending 行的 zodiac 可能是 0（蛋没破壳时还没有生肖）。如果界面按
    槽位猜一个、服务层按 0 当杂食，就会展示草食道具却提示“食性不符”。
    这里用 egg_uid 的哈希做确定性回退，同一个 egg_uid 在页面、喂养和领取
    三个入口永远得到同一生肖；新记录在破壳时已经把真实生肖写进库。
    """
    try:
        zodiac = int(egg.get("zodiac") or 0)
    except (TypeError, ValueError):
        zodiac = 0
    if 1 <= zodiac <= 12:
        return zodiac
    uid = str(egg.get("egg_uid") or egg.get("uid") or "")
    if not uid:
        return 1
    digest = hashlib.sha1(uid.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % 12 + 1


def local_naive(value) -> Optional[datetime]:
    """把 datetime / ISO 字符串统一成本地 naive 时间。"""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value
    try:
        return value.astimezone().replace(tzinfo=None)
    except (OSError, ValueError):
        return value.replace(tzinfo=None)


def in_meet_grove(egg: Dict) -> bool:
    """这只待领灵宠是否已经归觅宠境。

    数据库 v15 之后每行都有 grove_only：0 是孵化仓里最后一只可领的，
    1 是更早破壳、已进入觅宠境的。旧测试/旧快照没有这个键时按“在灵谷”
    处理，保持向后兼容；只有明确为 0 的才排除。
    """
    value = egg.get("grove_only", 1)
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "", "false")
    return bool(value)


def risk_snapshot(completed_at, now: Optional[datetime] = None) -> Dict:
    """返回一只灵宠的累计走失率 / 死亡率与剩余时间。

    使用向下取整而不是四舍五入：47 小时 59 分时仍是 61% / 37%，
    只有真正满 48 小时才显示 62% / 38%，不让面板提前写“100%”。
    """
    now = local_naive(now) or datetime.now()
    hatched = local_naive(completed_at)
    if hatched is None:
        return dict(
            ready=False, elapsed=0, progress=0.0, lost_pct=0, death_pct=0,
            total_pct=0, remaining=MEET_GROVE_SECONDS, due=False,
            stage="unknown")
    elapsed = max(0, int((now - hatched).total_seconds()))
    progress = min(1.0, elapsed / float(MEET_GROVE_SECONDS))
    due = elapsed >= MEET_GROVE_SECONDS
    if due:
        lost_pct, death_pct = LOST_WEIGHT, DEATH_WEIGHT
    else:
        lost_pct = int(LOST_WEIGHT * progress)
        death_pct = int(DEATH_WEIGHT * progress)
    remaining = max(0, MEET_GROVE_SECONDS - elapsed)
    if due:
        stage = "due"
    elif progress >= 0.75:
        stage = "danger"
    elif progress >= 0.35:
        stage = "watch"
    else:
        stage = "safe"
    return dict(
        ready=True,
        elapsed=elapsed,
        progress=progress,
        lost_pct=lost_pct,
        death_pct=death_pct,
        total_pct=lost_pct + death_pct,
        remaining=remaining,
        due=due,
        stage=stage,
    )


def risk_rank(egg: Dict, now: Optional[datetime] = None) -> Tuple:
    """排序键：越危险越靠前；同风险时先破壳的优先离开。"""
    risk = risk_snapshot(egg.get("completed_at"), now)
    try:
        serial = int(egg.get("serial") or 0)
    except (TypeError, ValueError):
        serial = 0
    return (risk["due"], risk["total_pct"], risk["elapsed"], -serial)


def select_meet_grove(pending: Iterable[Dict], now: Optional[datetime] = None,
                      limit: int = MEET_GROVE_LIMIT) -> Dict:
    """把待领灵宠拆成：展示 / 到期 / 超限三组。

    - due：已满 48 小时，必须结算；
    - overflow：未到期，但按风险从高到低排在 20 名之外；
    - visible：留在灵谷里的，按破壳时间从早到晚稳定排列。
    """
    now = local_naive(now) or datetime.now()
    # 已腐烂的破壳蛋走“收壳”，不是灵谷里的灵宠；若混进来会被当成
    # 高风险目标自然流失，绕过收壳奖励，所以这里直接排除。孵化仓里
    # 最后一只（grove_only=0）也排除，避免它既能在仓里领、又被灵谷
    # 的 48 小时结算带走。
    items = [dict(egg) for egg in (pending or ())
             if (isinstance(egg, dict) and not egg.get("spoiled")
                 and in_meet_grove(egg))]
    due = [egg for egg in items if risk_snapshot(egg.get("completed_at"), now)["due"]]
    alive = [egg for egg in items
             if not risk_snapshot(egg.get("completed_at"), now)["due"]]
    # 低风险优先留下；低风险在前，超出上限的尾部才是高风险。
    alive.sort(key=lambda egg: risk_rank(egg, now))
    overflow = alive[limit:] if len(alive) > limit else []
    visible = alive[:limit]
    visible.sort(key=lambda egg: (
        local_naive(egg.get("completed_at")) or datetime.max,
        int(egg.get("serial") or 0),
    ))
    settle = sorted(due + overflow, key=lambda egg: risk_rank(egg, now), reverse=True)
    return dict(visible=visible, due=due, overflow=overflow, settle=settle,
                total=len(items))


def outcome_roll(value: float) -> str:
    """按 62/38 把 0–1 的随机数映射成结局。"""
    return OUTCOME_LOST if float(value) < LOST_WEIGHT / 100.0 else OUTCOME_DEAD


def format_remaining(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes = rem // 60
    if hours:
        return f"{hours} 小时 {minutes:02d} 分"
    return f"{minutes} 分钟"

