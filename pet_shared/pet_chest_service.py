"""灵宠宝匣结算服务：三科答题只加宝匣点数，开箱按云端奖池抽多种奖励。

口径：
- 英语 2 点/局、国学 2 点/局、辞海 6 点/卷；
- 英语/国学按题数折算 ``2 × 题数 / 10``，辞海按卷数 ``6 × 卷数``；
- 总加成 = 已上阵睿智 + 已上阵应龙本命（龙息）+ 已上阵且已结缘灵犀 P，不封顶；
- 100 点 = 1 箱，``ready = floor(points / 100)``；
- 1 箱默认抽 2 种不同奖励，抽取数量/权重/数量区间由后台配置；
- 奖池以云端 ``pet_chest_reward_pool`` 为准，空表才回退内置默认；
- 内部按 0.01 点（centi）整数记账，整批只乘一次总加成，不逐局截断。

幂等：``pet_chest_ledger`` 的 ``(user_id, source_key)`` 唯一；
``pet_chest_open_log`` 的 ``(user_id, chest_seq)`` 唯一；多道具明细写
``pet_chest_open_items``，以 ``(user_id, chest_seq, roll_index)`` 唯一。
"""

from __future__ import annotations

import json
import logging
import math
import random
import time
import uuid
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from .db_shim import TursoBatchUncertainError, build_inbound_log_statement
from .pet_rules import (
    CHEST_CENTI_PER_CHEST,
    CHEST_CENTI_PER_POINT,
    CHEST_DEFAULT_DISTINCT_ITEMS,
    CHEST_DEFAULT_DRAW_COUNT,
    CHEST_DEFAULT_REWARDS,
    chest_base_points,
    chest_points_centi,
    chest_ready_count,
)
from .pet_txn import (CLAIM_SELECT_SQL, PetClaimManager, STATUS_DUPLICATE)

logger = logging.getLogger(__name__)

CHEST_SUBJECTS = ("english", "guoxue", "cihai")
# 后台可把每箱抽 1~5 种；再多会让开箱记录和弹层一行放不下。
CHEST_MAX_DRAW_COUNT = 5

# ---------------------------------------------------------------- 贪心连环
# 连环是「1 个箱子开多段」的玩法：起手先拿整箱内容，之后每翻一层多抽 1 件
# 小奖，但每一层都有爆仓概率。默认爆仓就把这一手「全部没收」（起手那箱也
# 一起没），箱子照算已开；后台 `chain_boom_all=0` 才回到旧口径（只吞本层）。
# 奖励口径与普通开箱完全一致（照旧走 pet_chest_open_log / open_items /
# user_items / 入库台账），只是把「抽奖 + 发奖」拆成「先抽、最后一次性发」，
# 保证崩溃/断线时不会出现「东西到手又反悔」的补发事故。
CHAIN_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS pet_chest_chain ("
    " user_id INTEGER NOT NULL,"
    " chain_id TEXT NOT NULL,"
    " chest_seq INTEGER NOT NULL,"
    " layer INTEGER NOT NULL DEFAULT 1,"
    " max_layers INTEGER NOT NULL DEFAULT 4,"
    " status TEXT NOT NULL DEFAULT 'open',"
    " boom_layer INTEGER NOT NULL DEFAULT 0,"
    " pending_json TEXT NOT NULL DEFAULT '[]',"
    " lost_json TEXT NOT NULL DEFAULT '[]',"
    " created_at TEXT,"
    " updated_at TEXT,"
    " PRIMARY KEY (user_id, chain_id))"
)
CHAIN_STATUS_OPEN = "open"
CHAIN_STATUS_DONE = "done"
CHAIN_STATUS_BOOM = "boom"
CHAIN_DEFAULT_MAX_LAYERS = 4
CHAIN_MAX_MAX_LAYERS = 6
CHAIN_DEFAULT_BOOM_PCTS = (25, 45, 70)
# 爆仓是否整手全没收：默认 1（翻爆就一件不剩），后台可设 0 回到「只吞本层」。
CHAIN_DEFAULT_BOOM_ALL = True
# 层数倍率：收手时按最终层数把整手数量乘一次（2 层 ×2、3 层 ×3…），不逐层连乘。
# `chain_mult_cap` 是倍率上限：0 = 按层数不封顶（默认），1 = 关闭倍率，N = 最多 N 倍。
CHAIN_DEFAULT_MULT_CAP = 0
CHAIN_MAX_MULT_CAP = 9
CHAIN_EXTRA_MODE_SMALL = "small"
CHAIN_EXTRA_MODE_SAME = "same"

# 单次开箱/砸层的等待时间几乎全花在云端往返上（Turso 每来回约 190ms）。
# 配置在这 8 秒窗口内复用，后台改参数最迟 8 秒后生效；加成缓存不按真实时钟，
# 因为它跟“结算那一刻”的静心 buff 走，跨秒必须重算。
META_TTL_SECONDS = 8.0


def chain_multiplier(layer: int, cap: int = 0) -> int:
    """第 ``layer`` 层对应几倍奖励；``cap=1`` 关倍率，``cap=0`` 按层数。"""
    mult = max(1, int(layer or 1))
    try:
        limit = int(cap or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit == 1:
        return 1
    if limit > 1:
        return max(1, min(mult, limit))
    return mult


def _flag_on(raw, default=True) -> bool:
    """后台布尔值统一解析：空值用默认，0/false/no/off 算关。"""
    if raw is None or str(raw).strip() == "":
        return bool(default)
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def points_per_chest_text() -> str:
    """一箱要攒多少点：按当前配置现算。

    后台改过 `chest_points_per_chest` 之后，服务层这些“满 N 点才能开 1 箱”的
    报错也要跟着变；写死 100 会让玩家按错数字去攒点。
    """
    return str(max(1, int(CHEST_CENTI_PER_CHEST)
                   // max(1, int(CHEST_CENTI_PER_POINT))))


def _parse_chain_pcts(raw, fallback=CHAIN_DEFAULT_BOOM_PCTS) -> List[int]:
    """把后台的 ``"25,45,70"`` 解析成逐层爆仓百分比；坏值整体回退默认。"""
    if raw is None or str(raw).strip() == "":
        return list(fallback)
    parts = [p for p in str(raw).replace("，", ",").split(",") if p.strip() != ""]
    values: List[int] = []
    for part in parts:
        try:
            values.append(int(round(float(part.strip()))))
        except (TypeError, ValueError):
            return list(fallback)
    if not values:
        return list(fallback)
    return [max(0, min(95, v)) for v in values]


def chain_boom_pct(layer: int, pcts: List[int]) -> int:
    """第 ``layer`` 层（从 1 计）翻之前的爆仓概率；起手那一层永远 0。"""
    if layer <= 1 or not pcts:
        return 0
    idx = min(max(0, int(layer) - 2), len(pcts) - 1)
    return int(pcts[idx])

# 默认奖池：云端表为空或读取失败时的兜底，字段口径与
# pet_chest_reward_pool 对齐（item_id/name/quantity/weight/min/max）。
CHEST_REWARDS = tuple(dict(reward) for reward in CHEST_DEFAULT_REWARDS)
CHEST_REWARD_TOTAL_WEIGHT = sum(float(r["weight"]) for r in CHEST_REWARDS)


def _default_reward_roll() -> Dict:
    """按权重抽 1 种奖励；抽中后复制一份，调用方不能改到奖池常量。"""
    pick = random.uniform(0, CHEST_REWARD_TOTAL_WEIGHT)
    upto = 0.0
    for reward in CHEST_REWARDS:
        upto += float(reward["weight"])
        if pick <= upto:
            return dict(reward)
    return dict(CHEST_REWARDS[-1])


def _reward_name_for_item(item_id) -> str:
    for reward in CHEST_REWARDS:
        if int(reward["item_id"]) == int(item_id):
            return str(reward["name"])
    return "宝匣奖励"


def _safe_int(value, default=0, minimum=0, maximum=None) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = int(default)
    number = max(minimum, number)
    if maximum is not None:
        number = min(maximum, number)
    return number


def _normalize_reward(reward: Dict, roll_index: int = 1) -> Dict:
    """把后台奖池/默认奖池/测试注入统一成一份可入库的奖励。

    连环的每件会带 ``layer``（属于第几层），规整时必须一起带过去，
    否则从 pending_json 回读时会被丢掉，界面又会把件数当层数。
    """
    item_id = _safe_int(reward.get("item_id"), 3, 1)
    quantity = _safe_int(
        reward.get("quantity") or reward.get("min_quantity") or 1, 1, 1)
    out = dict(
        item_id=item_id,
        name=str(reward.get("name") or _reward_name_for_item(item_id)),
        quantity=quantity,
        weight=float(reward.get("weight") or 0.0),
        roll_index=int(roll_index),
    )
    layer = _safe_int(reward.get("layer"), 0, 0)
    if layer > 0:
        out["layer"] = layer
    return out


def _merge_rewards(rewards: List[Dict]) -> List[Dict]:
    """同一箱抽到同一道具时合并数量，背包只加一次、台账只写一条。"""
    merged = {}
    order = []
    for reward in rewards:
        item_id = int(reward["item_id"])
        if item_id not in merged:
            merged[item_id] = dict(reward, quantity=0)
            order.append(item_id)
        merged[item_id]["quantity"] += max(1, int(reward.get("quantity") or 1))
    return [merged[item_id] for item_id in order]


def _rewards_summary(rewards: List[Dict], max_names: int = 3) -> str:
    counts = {}
    order = []
    for reward in rewards:
        name = str(reward.get("name") or _reward_name_for_item(reward.get("item_id")))
        if name not in counts:
            counts[name] = 0
            order.append(name)
        counts[name] += max(1, int(reward.get("quantity") or 1))
    if not order:
        return ""
    parts = [f"{name}×{counts[name]}" for name in order]
    if len(parts) <= max_names:
        return "、".join(parts)
    return f"{len(order)} 种奖励"



def _now_text(now: Optional[datetime] = None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


def _normalize_subject(subject: str) -> str:
    key = str(subject or "").strip().lower()
    if key not in CHEST_SUBJECTS:
        raise ValueError(f"未知宝匣科目: {subject}")
    return key


def _bonus_value(bonus_pct) -> float:
    try:
        return max(0.0, float(bonus_pct or 0.0))
    except (TypeError, ValueError):
        return 0.0


class ChestService:
    """宝匣点数与开箱前状态；不负责发奖和 UI。"""

    def __init__(self, db, user_id: int, bonus_pct=None, now_fn=None,
                 ruizhi_bonus=None, bonus_provider=None, reward_roll=None,
                 draw_fn=None, chain_roll=None):
        self.db = db
        self.user_id = int(user_id)
        # 测试/后台可注入固定奖池项；正常运行时走云端权重多抽。
        self._reward_roll = reward_roll
        # 多道具测试可注入整箱抽取函数，参数是 meta，返回奖励列表。
        self._draw_fn = draw_fn
        self._fixed_bonus = None if bonus_pct is None else _bonus_value(bonus_pct)
        # 上阵睿智加成可由调用方传入：答题页开局已读过一次上阵快照，
        # 传进来就不必为这一个百分比再全量加载 71 只灵宠（实测省 434ms）。
        self._ruizhi = None if ruizhi_bonus is None else _bonus_value(ruizhi_bonus)
        # 灵宠阁已经持有完整名册，直接把睿智/龙息/灵犀原始值交给宝匣，
        # 避免开页时为算一个百分比再 load 一次全部灵宠。
        self._bonus_provider = bonus_provider
        self.now_fn = now_fn or datetime.now
        self._schema_ready = False
        self._pool_cache = None
        self._config_cache = None
        # 配置与加成的取回时刻：开箱是连点玩法，同一页里连砸几层没必要每层
        # 都重新读配置和灵宠加成，按 TTL 复用；过期限再读，后台改动照常生效。
        self._meta_at = 0.0
        self._bonus_cache = None
        # 加成缓存只认“逻辑时间”（秒级）：静心 P 到期与否取决于结算时刻，
        # 用真实时钟做 TTL 会把上一次的高加成带进之后的结算。
        self._bonus_at = ""
        # 连环翻层的爆仓判定可注入（测试要固定结果）；正常走 0~100 随机。
        self._chain_roll = chain_roll
        # 状态行只需确认一次：settle 里建过，snapshot 就不必再 INSERT+SELECT 一遍。
        self._state_ready = False

    @staticmethod
    def first_screen_queries(user_id):
        """入口预热用：宝匣状态行与总点数/开箱数各一条只读查询。"""
        return [
            ("SELECT user_id FROM pet_chest_state WHERE user_id = ?", [user_id]),
            (ChestService._READ_TOTALS, [user_id, user_id, user_id]),
        ]

    # ---------------------------------------------------------------- schema
    def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        # 这里的 DDL 是写库：每开一次灵宠阁都重跑一遍，会把入口预热取回的内存
        # 快照整片清掉，宝匣点数/时享卡就还得各走一次云端。同进程成功过一次
        # 就在 db 上记一笔，后续页面直接复用。
        if getattr(self.db, "_pet_chest_schema_ready", False):
            self._schema_ready = True
            return
        result = self.db.ensure_incubation_schema()
        if result is False:
            raise RuntimeError("灵宠表结构初始化失败")
        if isinstance(result, dict) and not any(result.values()):
            raise RuntimeError("灵宠表结构初始化失败")
        ensure_chest = getattr(self.db, "ensure_pet_chest_schema", None)
        if callable(ensure_chest):
            chest_result = ensure_chest()
            if chest_result is False:
                raise RuntimeError("宝匣配置表初始化失败")
        try:
            # 连环状态表只服务这一个玩法，单独建，避免动老端已经跑通的表结构。
            self._batch([(CHAIN_TABLE_SQL, ())])
        except Exception as exc:
            logger.warning(f"连环状态表初始化失败（下一次操作会重试）: {exc}")
            raise
        self._schema_ready = True
        try:
            setattr(self.db, "_pet_chest_schema_ready", True)
        except Exception:
            pass

    def _query(self, sql, params=()):
        return self.db.execute_query(sql, params) or []

    def _batch(self, statements):
        return self.db.execute_batch(statements)

    def _prefetch(self, sql_params_list, ttl=6.0) -> int:
        """把几条互不依赖的只读查询合并成一次往返（本地库/测试库直接跳过）。

        Turso 每个 HTTP 往返固定约 190ms，开箱一次要读「未结束的连环 / 点数 /
        配置 / 奖池」四份数据；逐条读就是 4 个来回，合并后只算 1 个来回。
        失败不抛给调用方，业务代码仍会按原路径逐条读取，只是慢一点。
        """
        fn = getattr(self.db, "prefetch_readonly", None)
        if not callable(fn) or not sql_params_list:
            return 0
        try:
            return int(fn([(sql, tuple(params)) for sql, params in sql_params_list],
                          ttl) or 0)
        except Exception as exc:
            logger.debug(f"宝匣合并读取失败，回退逐条查询: {exc}")
            return 0

    def _default_meta(self) -> Dict:
        pool = [dict(reward, source="default") for reward in CHEST_REWARDS]
        return dict(
            draw_count=min(CHEST_DEFAULT_DRAW_COUNT, len(pool)),
            distinct_items=CHEST_DEFAULT_DISTINCT_ITEMS,
            pool=pool,
            pool_count=len(pool),
            source="default",
            chain=dict(
                enabled=True,
                max_layers=CHAIN_DEFAULT_MAX_LAYERS,
                boom_pcts=list(CHAIN_DEFAULT_BOOM_PCTS),
                extra_mode=CHAIN_EXTRA_MODE_SMALL,
            ),
        )

    def _load_meta(self, force: bool = False) -> Dict:
        """读取云端配置与奖池；读表失败/表为空才回退默认奖池。

        配置缓存到本实例并按 ``META_TTL_SECONDS`` 过期：开箱是连点玩法，
        每砸一层都重读一次配置纯属白等两个往返；后台改完参数最迟 8 秒生效。
        """
        self._ensure_schema()
        if self._pool_cache is not None and not force:
            if (time.monotonic() - self._meta_at) <= META_TTL_SECONDS:
                return self._pool_cache
        default = self._default_meta()
        try:
            config_rows = self._query(self._CONFIG_SQL) or []
            pool_rows = self._query(self._POOL_SQL) or []
        except Exception as exc:
            logger.warning(f"读取宝匣奖池失败，回退默认奖池: {exc}")
            self._config_cache = {}
            self._pool_cache = default
            self._meta_at = time.monotonic()
            return default

        config = {}
        for row in config_rows:
            try:
                config[str(row[0])] = str(row[1] if row[1] is not None else "")
            except Exception:
                continue
        pool = []
        skipped = 0
        for row in pool_rows:
            try:
                enabled = int(float(row[6] or 0)) > 0
            except (TypeError, ValueError):
                enabled = True
            if not enabled:
                skipped += 1
                continue
            item_id = _safe_int(row[1], 3, 1)
            min_qty = _safe_int(row[3], 1, 1, 99999)
            max_qty = _safe_int(row[4], min_qty, min_qty, 99999)
            try:
                weight = max(0.0, float(row[5] or 0.0))
            except (TypeError, ValueError):
                weight = 0.0
            if weight <= 0:
                # 后台口径：权重 0 = 永远抽不到；这里直接不让它进池，
                # 避免“启用了但 0 权重”的条目被 all-zero 兜底随机选中。
                skipped += 1
                continue
            pool.append(dict(
                reward_id=_safe_int(row[0], 0, 0),
                item_id=item_id,
                name=str(row[2] or "").strip() or _reward_name_for_item(item_id),
                min_quantity=min_qty,
                max_quantity=max_qty,
                quantity=min_qty,
                weight=weight,
                kind="",
                source="cloud",
            ))

        if not pool and str(config.get("pool_seeded") or "").strip() != "1":
            # 表刚建但默认奖池还没灌进去（例如首次建表时网络抖动），先走内置兜底。
            pool = [dict(reward, source="default") for reward in CHEST_REWARDS]

        draw_count = _safe_int(
            config.get("draw_count"), CHEST_DEFAULT_DRAW_COUNT,
            1, CHEST_MAX_DRAW_COUNT)
        draw_count = max(1, min(draw_count, max(1, len(pool))))
        distinct_raw = str(config.get("distinct_items") or "1").strip().lower()
        distinct_items = distinct_raw not in ("0", "false", "no", "off")

        # 贪心连环的五项后台参数；缺键时用默认值，老存档不用补数据也能跑。
        enabled_raw = str(config.get("chain_enabled") or "1").strip().lower()
        chain_enabled = enabled_raw not in ("0", "false", "no", "off")
        extra_raw = str(config.get("chain_extra_mode") or CHAIN_EXTRA_MODE_SMALL)
        chain_extra_mode = (CHAIN_EXTRA_MODE_SAME
                            if extra_raw.strip().lower() == CHAIN_EXTRA_MODE_SAME
                            else CHAIN_EXTRA_MODE_SMALL)

        meta = dict(
            draw_count=draw_count,
            distinct_items=distinct_items,
            pool=pool,
            pool_count=len(pool),
            pool_disabled=skipped,
            source="cloud" if any(r.get("source") == "cloud" for r in pool) else "default",
            draw_count_raw=_safe_int(
                config.get("draw_count"), CHEST_DEFAULT_DRAW_COUNT, 1,
                CHEST_MAX_DRAW_COUNT),
            chain=dict(
                enabled=chain_enabled,
                max_layers=_safe_int(config.get("chain_max_layers"),
                                     CHAIN_DEFAULT_MAX_LAYERS, 2,
                                     CHAIN_MAX_MAX_LAYERS),
                boom_pcts=_parse_chain_pcts(config.get("chain_boom_pcts")),
                extra_mode=chain_extra_mode,
                boom_all=_flag_on(config.get("chain_boom_all"),
                                  CHAIN_DEFAULT_BOOM_ALL),
                mult_cap=_safe_int(config.get("chain_mult_cap"),
                                   CHAIN_DEFAULT_MULT_CAP, 0,
                                   CHAIN_MAX_MULT_CAP),
            ),
        )
        self._config_cache = config
        self._pool_cache = meta
        self._meta_at = time.monotonic()
        return meta

    def reload_meta(self) -> Dict:
        """后台保存配置后强制重读，避免同一进程继续用旧缓存。"""
        self._pool_cache = None
        self._config_cache = None
        self._meta_at = 0.0
        return self._load_meta(force=True)

    def _meta_fresh(self) -> bool:
        """本实例手里的配置/奖池还能不能用（未过期）。"""
        if self._pool_cache is None:
            return False
        return (time.monotonic() - self._meta_at) <= META_TTL_SECONDS

    def meta(self) -> Dict:
        # 后台是另一个进程，改完奖池/抽取数后玩家端不应等重启；
        # 面板每次读取都回源一次，保证“保存后新开箱立即生效”不是空话。
        meta = self._load_meta(force=True)
        return dict(
            draw_count=meta["draw_count"],
            distinct_items=meta["distinct_items"],
            pool_count=meta["pool_count"],
            pool_disabled=int(meta.get("pool_disabled") or 0),
            source=meta["source"],
            pool=[dict(reward) for reward in meta["pool"]],
            chain=dict(meta.get("chain") or {}),
        )

    def _weighted_choice(self, pool: List[Dict]) -> Optional[Dict]:
        total = sum(max(0.0, float(reward.get("weight") or 0.0)) for reward in pool)
        if total <= 0:
            return random.choice(pool) if pool else None
        pick = random.uniform(0.0, total)
        upto = 0.0
        for reward in pool:
            upto += max(0.0, float(reward.get("weight") or 0.0))
            if pick <= upto:
                return reward
        return pool[-1]

    def _draw_rewards(self, meta: Dict, count: Optional[int] = None) -> List[Dict]:
        """按配置抽 1~5 种；测试注入优先，保证旧测试仍可固定单奖励。

        ``count`` 给定时按它抽（连环每层只给 1 件，不吃普通开箱的 draw_count）。
        """
        if self._draw_fn is not None:
            raw = list(self._draw_fn(meta) or [])
            if count is not None:
                raw = raw[:max(1, int(count))]
            return [_normalize_reward(reward, idx)
                    for idx, reward in enumerate(raw, start=1)]
        if self._reward_roll is not None:
            # 兼容旧测试/调试：注入单奖励时只出一种。
            return [_normalize_reward(self._reward_roll(), 1)]
        pool = [dict(reward) for reward in meta.get("pool") or []]
        if not pool:
            return []
        draw_count = (max(1, int(count)) if count is not None
                      else max(1, int(meta.get("draw_count") or 1)))
        distinct = bool(meta.get("distinct_items", True))
        if distinct:
            draw_count = min(draw_count, len(pool))
        remaining = list(pool)
        rewards = []
        for roll_index in range(1, draw_count + 1):
            chosen = self._weighted_choice(remaining)
            if chosen is None:
                break
            min_qty = _safe_int(chosen.get("min_quantity"), 1, 1, 99999)
            max_qty = _safe_int(chosen.get("max_quantity"), min_qty, min_qty, 99999)
            quantity = random.randint(min_qty, max_qty)
            rewards.append(_normalize_reward(dict(
                chosen, quantity=quantity), roll_index))
            if distinct:
                # 按对象身份移除，同名不同 item_id 的道具不会误删。
                remaining = [r for r in remaining if r is not chosen]
                if not remaining:
                    break
        return rewards

    def _ensure_state(self, now: Optional[datetime] = None) -> None:
        self._ensure_schema()
        if self._state_ready:
            return
        # 行已存在时不再每次开页都 INSERT 一次；只读查询会命中入口预热。
        try:
            if self._query(
                    "SELECT user_id FROM pet_chest_state WHERE user_id = ?",
                    (self.user_id,)):
                self._state_ready = True
                return
        except Exception:
            pass
        now_text = _now_text(now)
        try:
            self._batch([(
                "INSERT OR IGNORE INTO pet_chest_state "
                "(user_id, points_centi, opened_total, created_at, updated_at) "
                "VALUES (?, 0, 0, ?, ?)",
                (self.user_id, now_text, now_text))])
        except Exception:
            # 并发首插唯一键冲突时，下一次读会拿到已存在的行。
            pass
        if not self._query(
                "SELECT user_id FROM pet_chest_state WHERE user_id = ?",
                (self.user_id,)):
            raise RuntimeError("宝匣状态初始化失败")
        self._state_ready = True

    def _ledger_total_centi(self) -> int:
        """按台账 base × (1+bonus) 汇总后只四舍五入一次。"""
        rows = self._query(
            "SELECT COALESCE(SUM(base_centi * (1.0 + bonus)), 0), COUNT(*) "
            "FROM pet_chest_ledger WHERE user_id = ?", (self.user_id,))
        if not rows:
            return 0
        try:
            exact = float(rows[0][0] or 0)
        except (TypeError, ValueError):
            exact = 0.0
        return max(0, int(math.floor(exact + 0.5)))

    def _sync_state(self, points_centi: int, now: Optional[datetime]) -> bool:
        try:
            affected = self._batch([(
                "UPDATE pet_chest_state SET points_centi = ?, updated_at = ? "
                "WHERE user_id = ?",
                (int(points_centi), _now_text(now), self.user_id))])
            return bool(affected and int(affected[0] or 0) == 1)
        except Exception:
            # 台账才是权威；状态表只是缓存，更新失败由下次结算/读取修复。
            return False

    # ---------------------------------------------------------------- bonus
    def _now(self) -> datetime:
        value = self.now_fn() if callable(self.now_fn) else datetime.now()
        return value if isinstance(value, datetime) else datetime.now()

    def current_bonus(self, now: Optional[datetime] = None) -> float:
        """已上阵睿智 + 龙息本命 + 结算时仍有效的静心 P。

        连砸几层时加成不会秒变，按“同一个逻辑秒”复用，省掉每层都重新加载
        灵宠名册与静心 buff 的两三次往返；跨秒必须重算，否则静心到期后仍会
        按旧加成继续结算。
        """
        if self._fixed_bonus is not None:
            return self._fixed_bonus
        key = _now_text(now or self._now())
        if self._bonus_cache is not None and key == self._bonus_at:
            return self._bonus_cache
        value = self.bonus_breakdown(now)["total"]
        self._bonus_cache = value
        self._bonus_at = key
        return value

    def bonus_breakdown(self, now: Optional[datetime] = None) -> Dict:
        if self._fixed_bonus is not None:
            return dict(ruizhi=0.0, dragon=0.0, spirit_p=0.0,
                        spirit_p_raw=0.0, total=self._fixed_bonus,
                        fixed=True, mist_active=False)
        from .pet_mist_service import MistService
        if self._bonus_provider is not None:
            try:
                ruizhi, dragon, raw_spirit = self._bonus_provider()
            except Exception:
                ruizhi, dragon, raw_spirit = 0.0, 0.0, 0.0
            active_spirit = MistService(self.db, self.user_id).active_p_bonus(now)
            return dict(ruizhi=_bonus_value(ruizhi), dragon=_bonus_value(dragon),
                        spirit_p=active_spirit,
                        spirit_p_raw=_bonus_value(raw_spirit),
                        total=_bonus_value(ruizhi) + _bonus_value(dragon) + active_spirit,
                        fixed=False, mist_active=active_spirit > 0)
        if self._ruizhi is not None:
            # 睿智由调用方传入，只读静心 buff 这一项。
            active_spirit = MistService(self.db, self.user_id).active_p_bonus(now)
            return dict(ruizhi=self._ruizhi, dragon=0.0, spirit_p=active_spirit,
                        spirit_p_raw=active_spirit,
                        total=self._ruizhi + active_spirit,
                        fixed=False, mist_active=active_spirit > 0)
        from .pet_service import PetService
        data = PetService(self.db, self.user_id).load(with_items=False)
        ruizhi = _bonus_value(data.get("ruizhi_bonus"))
        dragon = _bonus_value(data.get("dragon_bonus"))
        raw_spirit = _bonus_value(data.get("spirit_p_bonus"))
        # 静心跨局不按局开始快照：到这里才读 buff，过期就没有 P。
        active_spirit = MistService(self.db, self.user_id).active_p_bonus(now)
        return dict(ruizhi=ruizhi, dragon=dragon, spirit_p=active_spirit,
                    spirit_p_raw=raw_spirit,
                    total=ruizhi + dragon + active_spirit,
                    fixed=False, mist_active=active_spirit > 0)

    # ---------------------------------------------------------------- read
    def opened_total(self) -> int:
        """已开箱数以开箱日志为准，状态表只是可能落后的缓存。"""
        rows = self._query(
            "SELECT COALESCE(MAX(chest_seq), 0) FROM pet_chest_open_log "
            "WHERE user_id = ?", (self.user_id,))
        return max(0, int(rows[0][0] or 0)) if rows else 0

    def snapshot(self, now: Optional[datetime] = None,
                 bonus_pct=None) -> Dict:
        """读宝匣状态；points 以台账汇总为准，不信可能落后的缓存。

        展示路径不再先查/补 pet_chest_state 行：点数与已开箱数都能从台账
        直接算，少一次往返；状态行仍由 open/settle 写入时维护。
        """
        # 先取总点数/开箱数：入口预热命中时这一条已在内存；静心 tick 若
        # 发生写库会把预取池清空，所以不能把它排在这条大查询前面。
        rows = self._query(self._READ_TOTALS,
                           (self.user_id, self.user_id, self.user_id))
        if bonus_pct is None:
            bonus = (self._fixed_bonus if self._fixed_bonus is not None
                     else self.current_bonus(now))
        else:
            bonus = _bonus_value(bonus_pct)
        if bonus is None:
            bonus = 0.0
        snap = self._snapshot_payload(rows, bonus)
        snap.pop("state_synced", None)
        return snap

    # ------------------------------------------------------- 单批路径（快）
    _STATE_UPSERT = (
        "INSERT OR IGNORE INTO pet_chest_state "
        "(user_id, points_centi, opened_total, created_at, updated_at) "
        "VALUES (?, 0, 0, ?, ?)")
    _LEDGER_CLAIM = (
        "INSERT OR IGNORE INTO pet_chest_ledger "
        "(user_id, source, source_key, base_centi, centi, bonus, detail) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)")
    _STATE_REFRESH = (
        "UPDATE pet_chest_state SET points_centi = "
        "(SELECT COALESCE(ROUND(SUM(base_centi * (1.0 + bonus))), 0) "
        " FROM pet_chest_ledger WHERE user_id = ?), updated_at = ? "
        "WHERE user_id = ?")
    _READ_TOTALS = (
        "SELECT (SELECT COALESCE(ROUND(SUM(base_centi * (1.0 + bonus))), 0) "
        "          FROM pet_chest_ledger WHERE user_id = ?), "
        # 已开箱数取「日志最大序号」与「状态表绝对值」的较大者：日志被清理
        # 或回档后序号不能回退，否则同一序号会反复撞 claim，表现为点数够
        # 却永远开不出来。
        "       MAX(COALESCE((SELECT MAX(chest_seq) FROM pet_chest_open_log "
        "                     WHERE user_id = ?), 0), "
        "           COALESCE((SELECT opened_total FROM pet_chest_state "
        "                     WHERE user_id = ?), 0))")
    # 下面三条单独提出来：起手开箱时会把它们和 _READ_TOTALS 合并成一次往返，
    # 文本必须与逐条读取时完全一致（预取按 SQL 文本 + 参数匹配）。
    _CONFIG_SQL = "SELECT config_key, config_value FROM pet_chest_config"
    _POOL_SQL = (
        "SELECT reward_id, item_id, item_name, min_quantity, max_quantity, "
        "weight, enabled, sort_order FROM pet_chest_reward_pool "
        "ORDER BY sort_order, reward_id")
    _CHAIN_ROW_SQL = (
        "SELECT chain_id, chest_seq, layer, max_layers, status, boom_layer, "
        "pending_json, lost_json, created_at FROM pet_chest_chain "
        "WHERE user_id = ?")

    def _settle_single_batch(self, key, source_key, units, base_centi,
                             row_centi, bonus, now):
        """一次批量完成入账与缓存刷新；返回 (ok, msg, detail)。

        执行顺序固定为「权威在前、缓存在后」：
        1) 建状态行（已存在则忽略）
        2) 认领台账（唯一键，affected=0 即这局已结算）
        3) 按台账汇总覆盖写缓存
        任一后续语句失败都无害：台账是权威，缓存由下次读取自愈。
        """
        self._ensure_schema()
        now_text = _now_text(now)
        affected = self._batch([
            (self._STATE_UPSERT, (self.user_id, now_text, now_text)),
            (self._LEDGER_CLAIM,
             (self.user_id, key, source_key, base_centi, row_centi, bonus,
              f"{key} units={units:g}")),
            (self._STATE_REFRESH, (self.user_id, now_text, self.user_id)),
        ])
        self._state_ready = True
        claimed = int(affected[1] or 0) if len(affected) > 1 else 0
        if claimed == 0:
            return True, "这局宝匣点数已经结算，未重复加点", dict(
                duplicate=True, snapshot=self.snapshot(now, bonus))
        snap = self._read_state_snapshot(bonus)
        return True, f"宝匣 +{row_centi / CHEST_CENTI_PER_POINT:.1f} 点", dict(
            duplicate=False, added_centi=row_centi, snapshot=snap)

    def _read_state_snapshot(self, bonus):
        """一次查询拿总点数与已开箱数，按 snapshot() 的字段口径返回。"""
        rows = self._query(self._READ_TOTALS,
                           (self.user_id, self.user_id, self.user_id))
        return self._snapshot_payload(rows, bonus)

    @staticmethod
    def _snapshot_payload(rows, bonus):
        total = max(0, int(rows[0][0] or 0)) if rows else 0
        opened = max(0, int(rows[0][1] or 0)) if rows else 0
        ready = max(0, chest_ready_count(total) - opened)
        return dict(
            points_centi=total,
            points=total / CHEST_CENTI_PER_POINT,
            points_display=f"{total / CHEST_CENTI_PER_POINT:.1f}",
            ready=ready,
            opened_total=opened,
            centi_per_chest=CHEST_CENTI_PER_CHEST,
            centi_per_point=CHEST_CENTI_PER_POINT,
            bonus_pct=bonus,
            next_chest_points=max(
                0.0,
                ((opened + ready + 1) * CHEST_CENTI_PER_CHEST - total)
                / CHEST_CENTI_PER_POINT),
            state_synced=True,
        )

    # ---------------------------------------------------------------- settle
    def settle(self, subject: str, units: float,
               source_key: Optional[str] = None,
               bonus_pct=None,
               now: Optional[datetime] = None) -> Tuple[bool, str, Dict]:
        """结算一局/一卷/一批题；同一 source_key 只入账一次。

        ``units``：英语/国学传题数，辞海传卷数。若一次提交多局，直接传
        总题数/总卷数，可避免逐局四舍五入误差。
        """
        key = _normalize_subject(subject)
        try:
            units = max(0.0, float(units or 0))
        except (TypeError, ValueError):
            units = 0.0
        if units <= 0:
            return False, "没有可结算的题数或卷数", self.snapshot(now, bonus_pct)
        if not source_key:
            source_key = f"chest:{key}:{uuid.uuid4().hex}"
        source_key = str(source_key)

        bonus = (self.current_bonus(now) if bonus_pct is None
                 else _bonus_value(bonus_pct))
        base_centi = int(round(chest_base_points(key, units)
                               * CHEST_CENTI_PER_POINT))
        row_centi = chest_points_centi(key, units, bonus)

        # ---------- 快路径：一批完成“建状态行 + 认领台账 + 按台账汇总刷新缓存” ----------
        # 安全前提（2026-12-28 实测）：权威表 pet_chest_ledger 有 (user_id, source_key)
        # 唯一键 + INSERT OR IGNORE，天然幂等；pet_chest_state 只是缓存，
        # 由台账汇总覆盖写，失败下一次读取会自愈。所以不需要整批原子回滚
        # （Turso 的 transaction:true 实测也并不会整体回滚）。
        try:
            fast = self._settle_single_batch(
                key, source_key, units, base_centi, row_centi, bonus, now)
            if fast is not None:
                return fast
        except TursoBatchUncertainError:
            # 结果未知绝不重发（可能已在服务端提交）：交给上层按 source_key 幂等重试。
            raise
        except Exception as e:
            logger.warning(f"[宝匣] 单批结算失败，回退逐条路径: {e}")

        # ---------- 逐条路径（原实现，保留作为兜底） ----------
        self._ensure_state(now)
        existing = self._query(
            "SELECT id, centi FROM pet_chest_ledger "
            "WHERE user_id = ? AND source_key = ?", (self.user_id, source_key))
        if existing:
            return True, "这局宝匣点数已经结算，未重复加点", dict(
                duplicate=True, snapshot=self.snapshot(now, bonus))

        try:
            affected = self._batch([(
                "INSERT OR IGNORE INTO pet_chest_ledger "
                "(user_id, source, source_key, base_centi, centi, bonus, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self.user_id, key, source_key, base_centi, row_centi, bonus,
                 f"{key} units={units:g}"))])
        except Exception:
            # 让 outbox/journal 按失败重试；不能返回成功把点数吞掉。
            raise
        if affected and int(affected[0] or 0) == 0:
            return True, "这局宝匣点数已经结算，未重复加点", dict(
                duplicate=True, snapshot=self.snapshot(now, bonus))

        total = self._ledger_total_centi()
        synced = self._sync_state(total, now)
        snap = self.snapshot(now, bonus)
        snap["state_synced"] = synced
        return True, f"宝匣 +{row_centi / CHEST_CENTI_PER_POINT:.1f} 点", dict(
            duplicate=False, added_centi=row_centi, snapshot=snap)

    def add_points(self, subject: str, units: float,
                   source_key: Optional[str] = None,
                   bonus_pct=None,
                   now: Optional[datetime] = None) -> Tuple[bool, str, Dict]:
        return self.settle(subject, units, source_key=source_key,
                           bonus_pct=bonus_pct, now=now)

    def _name_for_item(self, item_id) -> str:
        for reward in (self._pool_cache or {}).get("pool") or []:
            if int(reward.get("item_id") or 0) == int(item_id):
                return str(reward.get("name") or _reward_name_for_item(item_id))
        return _reward_name_for_item(item_id)

    def _read_open_rewards(self, seq: int) -> List[Dict]:
        """回读一箱的全部奖励；旧包只写了父日志时按单奖励兼容。"""
        try:
            rows = self._query(
                "SELECT roll_index, item_id, quantity, weight "
                "FROM pet_chest_open_items WHERE user_id = ? AND chest_seq = ? "
                "ORDER BY roll_index", (self.user_id, int(seq)))
        except Exception:
            rows = []
        rewards = []
        for row in rows or []:
            item_id = int(row[1] or 0)
            rewards.append(dict(
                item_id=item_id,
                name=self._name_for_item(item_id),
                quantity=max(1, int(row[2] or 1)),
                weight=float(row[3] or 0.0),
                roll_index=int(row[0] or 1),
            ))
        if rewards:
            return rewards
        parent = self._query(
            "SELECT reward_item_id, reward_quantity FROM pet_chest_open_log "
            "WHERE user_id = ? AND chest_seq = ?", (self.user_id, int(seq)))
        if not parent:
            return []
        saved_id = int(parent[0][0] or 0)
        return [dict(item_id=saved_id, name=self._name_for_item(saved_id),
                     quantity=max(1, int(parent[0][1] or 1)),
                     weight=0.0, roll_index=1)]

    def _rewards_from_claim(self, seq: int) -> List[Dict]:
        """从 claim payload 还原一箱奖励：开箱日志被清理时的兜底。

        claim 行与业务语句在同一批次里写入，payload 就存着整箱掉落；日志
        表若被后台清理/回档，仍能把这箱原本开到的东西如实显示出来。
        """
        try:
            claim = PetClaimManager(self.db, self.user_id).get_claim(
                "chest_open", f"chest:{seq}")
            payload = json.loads((claim or {}).get("payload") or "{}")
        except Exception as exc:
            logger.info(f"读取 claim payload 失败 {seq}: {exc}")
            return []
        rewards = []
        for idx, reward in enumerate(payload.get("rewards") or [], start=1):
            try:
                rewards.append(_normalize_reward(dict(reward), idx))
            except Exception:
                continue
        if rewards:
            return rewards
        item_id = int(payload.get("reward_item_id") or 0)
        if item_id <= 0:
            return []
        return [dict(item_id=item_id, name=self._name_for_item(item_id),
                     quantity=max(1, int(payload.get("reward_quantity") or 1)),
                     weight=0.0, roll_index=1)]

    def open_one(self, now: Optional[datetime] = None, bonus_pct=None,
                 allow_pending_retry: bool = False,
                 snapshot: Optional[Dict] = None,
                 refresh_meta: bool = True,
                 skip_chain_guard: bool = False) -> Tuple[bool, str, Dict]:
        """开 1 箱：唯一开箱序号 + 按云端奖池抽 1~5 种奖励。

        ``snapshot`` 是调用方已经读到的宝匣状态；连续开箱时传进来，
        避免每开一箱都重新查一次状态/台账/已开数。

        ``refresh_meta`` 默认 True：后台改完奖池后，下一次单开就回源。
        连续开箱由 ``open_all`` 统一回源一次后传 False，避免 N 箱读 N 次配置。
        """
        snap = dict(snapshot) if isinstance(snapshot, dict) else self.snapshot(
            now, bonus_pct)
        if not skip_chain_guard:
            pending = self.pending_chain()
            if pending:
                return False, ("有未结束的贪心连环 · 先在宝匣里收手或接着翻，"
                               "避免同一箱被算两次"), snap
        if snap["ready"] <= 0:
            return False, ("宝匣点数不足 · 满 "
                           f"{points_per_chest_text()} 点才能开 1 箱"), snap
        meta = self._load_meta(force=bool(refresh_meta))
        rewards = self._draw_rewards(meta)
        if not rewards:
            snap = dict(snap)
            snap["draw_count"] = meta["draw_count"]
            snap["pool_count"] = meta["pool_count"]
            return False, "宝匣奖池为空 · 请到后台“灵宠宝匣设置”启用至少 1 种奖励", snap
        seq = int(snap["opened_total"]) + 1
        claim_key = f"chest:{seq}"
        now_text = _now_text(now)
        primary = rewards[0]
        item_id = int(primary["item_id"])
        item_quantity = int(primary["quantity"])
        item_name = str(primary["name"])
        merged = _merge_rewards(rewards)
        statements = [
            # 开箱日志是这箱的权威凭证；父行仍写第一项，保持旧版本可读。
            (
                "INSERT OR IGNORE INTO pet_chest_open_log "
                "(user_id, chest_seq, reward_item_id, reward_quantity, "
                "points_centi_after, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (self.user_id, seq, item_id, item_quantity,
                 int(snap["points_centi"]), now_text),
            ),
        ]
        # 子明细一行一种掉落，UI/后台/补发都按这张表还原整箱。
        for reward in rewards:
            statements.append((
                "INSERT OR IGNORE INTO pet_chest_open_items "
                "(user_id, chest_seq, roll_index, item_id, quantity, weight, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self.user_id, seq, int(reward.get("roll_index") or 1),
                 int(reward["item_id"]), int(reward["quantity"]),
                 float(reward.get("weight") or 0.0), now_text),
            ))
        for reward in merged:
            merged_id = int(reward["item_id"])
            merged_qty = int(reward["quantity"])
            statements.extend([
                # 奖励进旧背包；转盘/仓库都读 user_items，不能只写新宠物库存。
                (
                    "INSERT INTO user_items (user_id, item_id, quantity) "
                    "VALUES (?, ?, ?) ON CONFLICT(user_id, item_id) "
                    "DO UPDATE SET quantity = quantity + ?",
                    (self.user_id, merged_id, merged_qty, merged_qty),
                ),
                # 仓库“入库记录”只读 item_reward_logs，不能绕过台账直接加数量。
                build_inbound_log_statement(
                    self.user_id, merged_id, merged_qty, "chest_open",
                    source_id=seq, guard_changes=True, acquired_at=now_text),
            ])
        statements.append((
            # 状态表只做缓存；用绝对值，重复执行不会把开箱数重复加上去。
            "UPDATE pet_chest_state SET opened_total = ?, updated_at = ? "
            "WHERE user_id = ? AND opened_total < ?",
            (seq, now_text, self.user_id, seq),
        ))
        claim = PetClaimManager(self.db, self.user_id).run(
            "chest_open", claim_key, statements,
            payload={"seq": seq, "reward_item_id": item_id,
                     "reward_quantity": item_quantity,
                     "reward_name": item_name,
                     "rewards": [dict(reward) for reward in rewards]},
            allow_pending_retry=allow_pending_retry,
        )
        if not claim.ok:
            # 重复请求不能重新抽奖，按明细表回读这一箱已经发过的东西；
            # 旧包只有父日志时，回退成单奖励，避免界面显示成另一份奖励。
            if str(getattr(claim, "status", "") or "") == STATUS_DUPLICATE:
                saved = self._read_open_rewards(seq)
                if not saved:
                    # 日志行被清理时按 claim 里留存的整箱回读，别让界面空白。
                    saved = self._rewards_from_claim(seq)
                if saved:
                    saved_primary = saved[0]
                    fresh = self.snapshot(now, bonus_pct)
                    fresh["draw_count"] = meta["draw_count"]
                    fresh["pool_count"] = meta["pool_count"]
                    return True, (f"这箱已经开过 · {_rewards_summary(saved, 2)}"
                                  " 已入背包"), dict(
                        snapshot=fresh, opened=0,
                        tickets=sum(int(r["quantity"]) for r in saved
                                    if int(r["item_id"]) == 3),
                        chest_seq=seq,
                        reward_item_id=int(saved_primary["item_id"]),
                        reward_quantity=int(saved_primary["quantity"]),
                        reward_name=str(saved_primary["name"]),
                        rewards=saved, reward_count=len(saved),
                        duplicate=True)
            return False, claim.message, snap
        # 不再 open 完再查一次快照：点数不变，已开数 +1，待开 -1。
        # 连续开箱时把这份结果传给下一箱，避免 N 箱做 N 次全量查询。
        ready_after = max(0, int(snap.get("ready", 0) or 0) - 1)
        points_centi = int(snap.get("points_centi", 0) or 0)
        after = dict(snap)
        after.update(
            opened_total=seq,
            ready=ready_after,
            draw_count=meta["draw_count"],
            pool_count=meta["pool_count"],
            next_chest_points=max(
                0.0,
                ((seq + ready_after + 1) * CHEST_CENTI_PER_CHEST - points_centi)
                / CHEST_CENTI_PER_POINT),
        )
        result = dict(snapshot=after, opened=1,
                      tickets=sum(int(r["quantity"]) for r in rewards
                                  if int(r["item_id"]) == 3),
                      chest_seq=seq, reward_item_id=item_id,
                      reward_quantity=item_quantity, reward_name=item_name,
                      rewards=[dict(reward) for reward in rewards],
                      reward_count=len(rewards))
        return True, f"开出 1 箱 · {_rewards_summary(rewards, 2)}", result

    def open_all(self, now: Optional[datetime] = None, bonus_pct=None,
                 limit: int = 100) -> Tuple[bool, str, Dict]:
        """连续开箱；中途失败立即停下，已开的箱子如实计入。"""
        snap = self.snapshot(now, bonus_pct)
        pending = self.pending_chain()
        if pending:
            return False, ("有未结束的贪心连环 · 先在宝匣里收手或接着翻，"
                           "避免同一箱被算两次"), dict(
                snapshot=snap, opened=0, tickets=0, rewards=[])
        ready = int(snap["ready"])
        if ready <= 0:
            return False, ("没有可开的宝匣 · 继续答题攒到 "
                           f"{points_per_chest_text()} 点"), dict(
                snapshot=snap, opened=0, tickets=0, rewards=[])
        opened = 0
        tickets = 0
        seqs = []
        rewards = []
        last_rewards = []
        last_reward = {}
        last = snap
        failure = ""
        # 连续开箱开始时回源一次；后面每箱复用这份配置，不重复查云端。
        self._load_meta(force=True)
        for _ in range(min(max(1, int(limit or 100)), ready)):
            ok, msg, data = self.open_one(
                now, bonus_pct, snapshot=last, refresh_meta=False,
                skip_chain_guard=True)
            if not ok:
                failure = msg
                break
            if data.get("duplicate"):
                # 序号撞上历史记录时，这一箱不能再算“本次开出”，
                # 也不能继续按旧序号往下开，先带最新快照退出让界面刷新。
                failure = (f"{msg}；请关闭宝匣面板再打开后继续"
                           if msg else "开箱序号与已有记录重合，请关闭宝匣面板再打开")
                last = data.get("snapshot") or last
                break
            opened += 1
            tickets += int(data.get("tickets", 0) or 0)
            if data.get("chest_seq"):
                seqs.append(int(data["chest_seq"]))
            box_rewards = [dict(reward) for reward in data.get("rewards") or []]
            if box_rewards:
                last_rewards = box_rewards
                for reward in box_rewards:
                    rewards.append(dict(reward, chest_seq=int(data["chest_seq"])))
            if data.get("reward_name"):
                last_reward = dict(
                    item_id=int(data.get("reward_item_id") or 0),
                    name=str(data.get("reward_name") or ""),
                    quantity=max(1, int(data.get("reward_quantity") or 1)))
            last = data.get("snapshot") or last
        counts = {}
        for reward in rewards:
            counts[reward["name"]] = (counts.get(reward["name"], 0)
                                      + int(reward["quantity"]))
        summary = "、".join(f"{name}×{qty}" for name, qty in counts.items())
        result = dict(snapshot=last, opened=opened, tickets=tickets,
                      seqs=seqs, rewards=rewards,
                      last_rewards=last_rewards,
                      reward_name=last_reward.get("name", ""),
                      reward_item_id=last_reward.get("item_id", 0),
                      reward_quantity=last_reward.get("quantity", 0),
                      reward_count=len(last_rewards))
        # 提示条要短：1～2 种奖励直接报名称和总数，3 种以上只报种类数，
        # 否则连开多箱时 7 种奖励全列进去会撑出屏幕。逐箱明细在右侧奖励卡
        # 和仓库入库记录里可查。
        if opened == 1 and summary:
            brief = f"开出 1 箱 · {summary if len(counts) <= 2 else f'{len(counts)} 种奖励'}"
        elif len(counts) <= 2 and summary:
            brief = f"开出 {opened} 箱 · {summary}"
        else:
            brief = f"开出 {opened} 箱 · {len(counts)} 种奖励已入背包"
        if failure and opened == 0:
            return False, failure, result
        if failure:
            return False, (f"已开 {opened} 箱 · 奖励已入背包；"
                           f"后续未确认：{failure}"), result
        return True, brief, result

    # ------------------------------------------------------------ 贪心连环
    @staticmethod
    def _loads_json(raw) -> List[Dict]:
        if raw is None:
            return []
        text = str(raw).strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        out = []
        for idx, item in enumerate(data, start=1):
            if not isinstance(item, dict):
                continue
            out.append(_normalize_reward(dict(item), int(item.get("roll_index") or idx)))
        return out

    def _chain_get(self, chain_id=None, status: Optional[str] = None) -> Optional[Dict]:
        """读连环状态；不传 chain_id 就取最近一手。"""
        sql = self._CHAIN_ROW_SQL
        params = [self.user_id]
        if chain_id:
            sql += " AND chain_id = ?"
            params.append(str(chain_id))
        if status:
            sql += " AND status = ?"
            params.append(str(status))
        sql += " ORDER BY chest_seq DESC LIMIT 1"
        rows = self._query(sql, tuple(params)) or []
        if not rows:
            return None
        row = rows[0]
        return dict(
            chain_id=str(row[0]),
            chest_seq=int(row[1] or 0),
            layer=max(1, int(row[2] or 1)),
            max_layers=max(2, int(row[3] or CHAIN_DEFAULT_MAX_LAYERS)),
            status=str(row[4] or CHAIN_STATUS_OPEN),
            boom_layer=int(row[5] or 0),
            pending=self._loads_json(row[6]),
            lost=self._loads_json(row[7]),
            created_at=str(row[8] or ""),
        )

    def pending_chain(self) -> Optional[Dict]:
        """有未结束的连环时返回它；开箱入口要据此拦住第二手。"""
        self._ensure_schema()
        try:
            return self._chain_get(status=CHAIN_STATUS_OPEN)
        except Exception:
            return None

    def chain_state(self, now: Optional[datetime] = None) -> Optional[Dict]:
        """重开面板时恢复上一手连环（断线/关页都不会把已抽到的件丢掉）。"""
        row = self.pending_chain()
        return self._chain_payload(row) if row else None

    def _chain_payload(self, row: Optional[Dict], snap: Optional[Dict] = None,
                       **extra) -> Optional[Dict]:
        if not row:
            return None
        meta = self._load_meta()
        chain = meta.get("chain") or {}
        pcts = list(chain.get("boom_pcts") or CHAIN_DEFAULT_BOOM_PCTS)
        layer = max(1, int(row.get("layer") or 1))
        max_layers = max(2, int(row.get("max_layers") or CHAIN_DEFAULT_MAX_LAYERS))
        status = str(row.get("status") or CHAIN_STATUS_OPEN)
        items = [dict(i) for i in row.get("pending") or []]
        next_pct = (chain_boom_pct(layer + 1, pcts)
                    if status == CHAIN_STATUS_OPEN and layer < max_layers else 0)
        payload = dict(
            chain_id=str(row.get("chain_id") or ""),
            chest_seq=int(row.get("chest_seq") or 0),
            status=status,
            layer=layer,
            max_layers=max_layers,
            boom_layer=int(row.get("boom_layer") or 0),
            items=items,
            kept_count=len(items),
            lost_items=[dict(i) for i in row.get("lost") or []],
            next_boom_pct=next_pct,
            boom_pcts=pcts,
            extra_mode=str(chain.get("extra_mode") or CHAIN_EXTRA_MODE_SMALL),
            boom_all=bool(chain.get("boom_all", CHAIN_DEFAULT_BOOM_ALL)),
            mult_cap=int(chain.get("mult_cap") or 0),
            # 倍率认层数：某层空手（没多抽到件）也按当前层数给，跟结算口径一致。
            mult=chain_multiplier(layer, int(chain.get("mult_cap") or 0)),
            next_mult=chain_multiplier(layer + 1, int(chain.get("mult_cap") or 0)),
            # 进行中的数量是原始件数，界面需要自己按 mult 放大。
            mult_applied=False,
        )
        if isinstance(snap, dict):
            payload["snapshot"] = snap
        payload.update(extra)
        return payload

    def _roll_chain_pct(self) -> float:
        if self._chain_roll is not None:
            try:
                return max(0.0, min(100.0, float(self._chain_roll())))
            except Exception:
                return 100.0
        return random.uniform(0.0, 100.0)

    def _draw_chain_extra(self, meta: Dict, used_ids=None) -> Optional[Dict]:
        """额外层的小奖：默认只从奖池低档位抽、数量取区间最小值。

        ``same`` 模式才允许在整池里按区间随机，后台要放水时再切。
        """
        pool = [dict(reward) for reward in meta.get("pool") or []]
        if not pool:
            # 奖池空时才退回注入的抽取钩子（测试/兜底用），保证额外层口径仍按模式走。
            if self._draw_fn is not None:
                raw = self._draw_fn(meta) or []
                if raw:
                    return _normalize_reward(dict(raw[0]), 1)
            if self._reward_roll is not None:
                return _normalize_reward(self._reward_roll(), 1)
            return None
        mode = str((meta.get("chain") or {}).get("extra_mode")
                   or CHAIN_EXTRA_MODE_SMALL)
        if mode == CHAIN_EXTRA_MODE_SAME:
            candidates = list(pool)
        else:
            weights = sorted(float(r.get("weight") or 0.0) for r in pool)
            median = weights[len(weights) // 2] if weights else 0.0
            low = [r for r in pool if float(r.get("weight") or 0.0) <= median]
            candidates = low or list(pool)
        used = {int(i or 0) for i in (used_ids or [])}
        if bool(meta.get("distinct_items", True)) and used:
            filtered = [r for r in candidates if int(r.get("item_id") or 0) not in used]
            if filtered:
                candidates = filtered
        chosen = self._weighted_choice(candidates)
        if not chosen:
            return None
        min_qty = _safe_int(chosen.get("min_quantity"), 1, 1, 99999)
        max_qty = _safe_int(chosen.get("max_quantity"), min_qty, min_qty, 99999)
        quantity = (random.randint(min_qty, max_qty)
                    if mode == CHAIN_EXTRA_MODE_SAME else min_qty)
        return _normalize_reward(dict(chosen, quantity=quantity), 1)

    def chain_start(self, now: Optional[datetime] = None, bonus_pct=None,
                    snapshot: Optional[Dict] = None) -> Tuple[bool, str, Dict]:
        """开一手连环：只锁 1 个箱子，先亮出整箱内容，等玩家决定要不要翻。"""
        self._ensure_schema()
        # 起手要读「未结束的连环 / 点数与已开数 / 配置 / 奖池」四份数据，
        # 逐条读就是四个云端来回（约 760ms）。先合并成一次往返，下面的
        # pending_chain / snapshot / _load_meta 都直接命中同一批结果。
        warm = [
            (self._CHAIN_ROW_SQL + " AND status = ? ORDER BY chest_seq DESC LIMIT 1",
             (self.user_id, CHAIN_STATUS_OPEN)),
            (self._READ_TOTALS, (self.user_id, self.user_id, self.user_id)),
        ]
        if not self._meta_fresh():
            warm.append((self._CONFIG_SQL, ()))
            warm.append((self._POOL_SQL, ()))
        self._prefetch(warm)
        pending = self.pending_chain()
        if pending:
            return True, "接着上一手连环继续", self._chain_payload(pending)
        meta = self._load_meta()
        chain = meta.get("chain") or {}
        if not chain.get("enabled"):
            return False, "贪心连环已在后台关闭 · 走普通开箱", None
        snap = dict(snapshot) if isinstance(snapshot, dict) else self.snapshot(
            now, bonus_pct)
        if int(snap.get("ready") or 0) <= 0:
            return False, ("宝匣点数不足 · 满 "
                           f"{points_per_chest_text()} 点才能开 1 箱"), snap
        rewards = self._draw_rewards(meta, count=1)
        if not rewards:
            snap = dict(snap)
            snap["pool_count"] = meta["pool_count"]
            return False, "宝匣奖池为空 · 请到后台“灵宠宝匣设置”启用至少 1 种奖励", snap
        seq = int(snap.get("opened_total") or 0) + 1
        chain_id = f"c{seq}"
        # 连环每层只给 1 件：起手就是这 1 件，之后每砸一层追加 1 件。
        # 打 layer 标记，界面按层分组画阶梯（旧数据没有该字段也能回推）。
        items = [dict(reward, layer=1) for reward in rewards]
        now_text = _now_text(now)
        try:
            self._batch([(
                "INSERT INTO pet_chest_chain (user_id, chain_id, chest_seq, layer, "
                "max_layers, status, boom_layer, pending_json, lost_json, "
                "created_at, updated_at) VALUES (?, ?, ?, 1, ?, ?, 0, ?, '[]', ?, ?)",
                (self.user_id, chain_id, seq, int(chain["max_layers"]),
                 CHAIN_STATUS_OPEN,
                 json.dumps(items, ensure_ascii=False), now_text, now_text),
            )])
        except Exception as exc:
            # 主键冲突 = 另一路已经开了同一箱，直接接着那手往下走。
            logger.info(f"连环开启撞上已有记录，按续接处理: {exc}")
            pending = self.pending_chain()
            if pending:
                return True, "接着上一手连环继续", self._chain_payload(pending, snap)
            return False, "连环开启失败，请重试", snap
        locked = dict(snap)
        # 这一箱已经被连环锁住：界面按「少一箱」显示，避免和未锁状态混淆。
        locked["ready"] = max(0, int(snap.get("ready") or 0) - 1)
        locked["chain_locked"] = 1
        # 刚写进去的这一行本地就有全部字段，不再回源读一次（省一个往返）。
        row = dict(chain_id=chain_id, chest_seq=seq, layer=1,
                   max_layers=int(chain["max_layers"]), status=CHAIN_STATUS_OPEN,
                   boom_layer=0, pending=items, lost=[], created_at=now_text)
        payload = self._chain_payload(row, locked)
        return True, f"开出 {_rewards_summary(items, 2)} · 要再砸一层吗", payload

    def chain_flip(self, chain_id: str,
                   now: Optional[datetime] = None,
                   expect_layer: Optional[int] = None
                   ) -> Tuple[bool, str, Dict]:
        """翻一层：先判爆仓，再决定这一层是加件还是没收。

        ``expect_layer`` 是界面当时显示到第几层。库里进度比它新，说明另一路
        已经砸过这层：直接按最新进度回一次，不再自己掷一次爆仓。否则手里
        的「上一层明细」会拿来判爆，可能把云端已经追加的那件一起没收。
        """
        row = self._chain_get(chain_id)
        if not row:
            return False, "这手连环已经结束", None
        if row["status"] != CHAIN_STATUS_OPEN:
            return True, "", self._chain_payload(row)
        if expect_layer is not None:
            try:
                shown = int(expect_layer)
            except (TypeError, ValueError):
                shown = 0
            if shown and int(row["layer"]) != shown:
                return (True, "另一台设备刚砸过这层，已按最新进度显示",
                        self._chain_payload(row))
        meta = self._load_meta()
        pcts = list((meta.get("chain") or {}).get("boom_pcts")
                    or CHAIN_DEFAULT_BOOM_PCTS)
        max_layers = max(2, int(row["max_layers"]))
        layer = min(int(row["layer"]) + 1, max_layers)
        pct = chain_boom_pct(layer, pcts)
        roll = self._roll_chain_pct()
        items = [dict(item) for item in row["pending"]]
        used = {int(item.get("item_id") or 0) for item in items}
        drawn = self._draw_chain_extra(meta, used)
        if drawn:
            # 打上这一层的标记，阶梯/结算页按层归位；旧数据没有该字段也能回推。
            drawn = dict(drawn, layer=layer)
        boom_all = bool((meta.get("chain") or {}).get(
            "boom_all", CHAIN_DEFAULT_BOOM_ALL))
        if pct > 0 and roll < pct:
            # 爆仓：默认整手全没（起手那箱也算进去），箱子照算已开；
            # `chain_boom_all=0` 时退回旧口径，只没收本层新抽的这件。
            if boom_all:
                lost_all = items + ([dict(drawn)] if drawn else [])
                ok, msg, state = self._chain_finish(
                    row, [], boom_layer=layer, lost=lost_all, wipe=True, now=now)
            else:
                ok, msg, state = self._chain_finish(
                    row, items, boom_layer=layer,
                    lost=[drawn] if drawn else [], now=now)
            if state:
                state.update(roll_pct=pct, roll=round(roll, 2))
            return ok, msg, state
        if drawn:
            items.append(drawn)
        if layer >= max_layers:
            ok, msg, state = self._chain_finish(
                dict(row, layer=layer), items, boom_layer=0, lost=[], now=now)
            if state:
                state.update(auto_finish=True, roll_pct=pct, roll=round(roll, 2))
            return ok, msg, state
        now_text = _now_text(now)
        try:
            affected = self._batch([(
                "UPDATE pet_chest_chain SET layer = ?, pending_json = ?, "
                "updated_at = ? WHERE user_id = ? AND chain_id = ? AND status = ? "
                "AND layer = ?",
                (layer, json.dumps(items, ensure_ascii=False), now_text,
                 self.user_id, chain_id, CHAIN_STATUS_OPEN, int(row["layer"])),
            )])
        except Exception as exc:
            logger.warning(f"连环翻层写入失败: {exc}")
            return False, "砸层失败，请检查网络后重试", self._chain_payload(row)
        changed = int(affected[0] or 0) if affected else 0
        if changed > 0:
            # 这层刚写成功，本地就有最新的层数和明细，不再回源读一次。
            fresh = dict(row, layer=layer, status=CHAIN_STATUS_OPEN,
                         pending=items, lost=row.get("lost") or [])
        else:
            fresh = self._chain_get(chain_id)
        if changed <= 0 or not fresh:
            # 另一台设备同时翻了这层：以库里最新进度为准，避免一件奖励发两次。
            if fresh:
                return True, "另一台设备刚砸过这层，已按最新进度显示", self._chain_payload(fresh)
            return False, "这一手已被另一台设备结束", None
        state = self._chain_payload(fresh)
        state.update(roll_pct=pct, roll=round(roll, 2),
                     last_item=dict(drawn) if drawn else None)
        text = (f"第 {layer} 层拿下 · {drawn['name']}×{drawn['quantity']}"
                if drawn else f"第 {layer} 层空手 · 继续翻，还是见好就收")
        return True, text, state

    def chain_cash(self, chain_id: str,
                   now: Optional[datetime] = None) -> Tuple[bool, str, Dict]:
        """收手落袋：把已经翻到的全部发下去，然后清掉锁。"""
        row = self._chain_get(chain_id)
        if not row:
            return False, "这手连环已经结束", None
        if row["status"] != CHAIN_STATUS_OPEN:
            return True, "", self._chain_payload(row)
        return self._chain_finish(row, [dict(item) for item in row["pending"]],
                                  boom_layer=0, lost=[], now=now)

    def _unlock_chain_quietly(self, chain_id: str) -> None:
        """把残留的连环锁清掉（重复结算/对账用），失败只记日志不打断结算。

        不清理的话，另一台设备已经结算过的这一手会一直留在 ``pet_chest_chain``
        里，玩家每次进页面都看到旧进度、点收手又只能拿到“已入袋过”。
        """
        try:
            self._batch([(
                "DELETE FROM pet_chest_chain WHERE user_id = ? AND chain_id = ?",
                (self.user_id, chain_id),
            )])
        except Exception as exc:
            logger.warning(f"清理连环锁失败 {chain_id}: {exc}")

    def _settle_prefetch(self, seq: int):
        """结算前把「claim 行 + 点数/已开数」合并读一次，返回点数侧原始行。

        结算后界面要的只是「点数没变、已开数前进到 seq」，这两件事在写库前
        就已经确定；先读回来，写完之后本地算快照，少等一个云端往返。
        """
        params = (self.user_id, "chest_open", f"chest:{seq}")
        self._prefetch([(CLAIM_SELECT_SQL, params),
                        (self._READ_TOTALS, (self.user_id, self.user_id, self.user_id))],
                       ttl=10.0)
        try:
            return self._query(self._READ_TOTALS,
                               (self.user_id, self.user_id, self.user_id))
        except Exception:
            return None

    def _settled_snapshot(self, rows, seq: int, now: Optional[datetime] = None):
        """结算后的界面快照：开箱不扣点数，已开数一定前进到这一箱。"""
        try:
            total = max(0, int(rows[0][0] or 0)) if rows else None
        except (TypeError, ValueError, IndexError):
            total = None
        if total is None:
            return self.snapshot(now, None)
        bonus = (self._fixed_bonus if self._fixed_bonus is not None
                 else self.current_bonus(now))
        return self._snapshot_payload([(total, max(0, int(seq)))], bonus)

    def _chain_finish(self, row: Dict, items: List[Dict], boom_layer: int = 0,
                      lost=None, wipe: bool = False,
                      now: Optional[datetime] = None) -> Tuple[bool, str, Dict]:
        """一次性入袋：日志 / 明细 / 背包 / 入库台账 / 已开数 / 解锁，全在一个事务。

        ``wipe=True`` 是「爆仓整手全没收」：一件都不入袋，只把这箱记成已开
        再解锁；开箱日志/明细一律不写，免得后台和仓库把没收的东西当成已发放。
        """
        self._ensure_schema()
        items = [dict(item) for item in items]
        for idx, item in enumerate(items, start=1):
            item["roll_index"] = idx
        seq = int(row["chest_seq"])
        chain_id = str(row["chain_id"])
        now_text = _now_text(now)
        # 层数倍率：只在最终结算时按「保住了几层」乘一次，翻层过程中不改数量，
        # 免得第 2 层乘 2、第 3 层再乘 3 变成 ×6。倍率认层数不认件数，
        # 这样某层空手（奖池抽干、没多抽到件）时，界面显示的和实际结算不会脱节。
        chain_meta = self._load_meta().get("chain") or {}
        cap = int(chain_meta.get("mult_cap") or 0)
        finish_layer = max(1, int(row.get("layer") or len(items) or 1))
        finish_mult = chain_multiplier(finish_layer, cap)
        mult = finish_mult
        if mult > 1 and not wipe:
            # 整手全没这条路不给 lost 乘这里这一遍：_chain_finish_wipe 已经按
            # 「砸爆那一层的倍率」算过展示量，先乘一次会变成 ×3×4=×12。
            for item in items:
                item["quantity"] = (max(1, int(item.get("quantity") or 1))
                                    * mult)
            for item in (lost or []):
                item["quantity"] = (max(1, int(item.get("quantity") or 1))
                                    * mult)
        if not items and not wipe:
            # 理论上起手必有一件；真出现空壳就只解锁，不让玩家卡死。
            try:
                self._batch([("DELETE FROM pet_chest_chain WHERE user_id = ? "
                              "AND chain_id = ?",
                              (self.user_id, row["chain_id"]))])
            except Exception as exc:
                logger.warning(f"空连环解锁失败: {exc}")
            return False, "这手连环没有可入袋的奖励", None
        if not items:
            return self._chain_finish_wipe(row, seq, chain_id, boom_layer,
                                           lost or [], now_text)
        primary = items[0]
        merged = _merge_rewards(items)
        statements = [(
            "INSERT OR IGNORE INTO pet_chest_open_log "
            "(user_id, chest_seq, reward_item_id, reward_quantity, "
            "points_centi_after, created_at) VALUES (?, ?, ?, ?, 0, ?)",
            (self.user_id, seq, int(primary["item_id"]),
             int(primary["quantity"]), now_text),
        )]
        for item in items:
            statements.append((
                "INSERT OR IGNORE INTO pet_chest_open_items "
                "(user_id, chest_seq, roll_index, item_id, quantity, weight, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self.user_id, seq, int(item["roll_index"]), int(item["item_id"]),
                 int(item["quantity"]), float(item.get("weight") or 0.0), now_text),
            ))
        for item in merged:
            merged_id = int(item["item_id"])
            merged_qty = int(item["quantity"])
            statements.extend([
                ("INSERT INTO user_items (user_id, item_id, quantity) "
                 "VALUES (?, ?, ?) ON CONFLICT(user_id, item_id) "
                 "DO UPDATE SET quantity = quantity + ?",
                 (self.user_id, merged_id, merged_qty, merged_qty)),
                build_inbound_log_statement(
                    self.user_id, merged_id, merged_qty, "chest_open",
                    source_id=seq, guard_changes=True, acquired_at=now_text),
            ])
        statements.append((
            "UPDATE pet_chest_state SET opened_total = ?, updated_at = ? "
            "WHERE user_id = ? AND opened_total < ?",
            (seq, now_text, self.user_id, seq),
        ))
        statements.append((
            "DELETE FROM pet_chest_chain WHERE user_id = ? AND chain_id = ?",
            (self.user_id, chain_id),
        ))
        base_rows = self._settle_prefetch(seq)
        claim = PetClaimManager(self.db, self.user_id).run(
            "chest_open", f"chest:{seq}", statements,
            payload={"seq": seq, "rewards": [dict(item) for item in items],
                     "chain_id": chain_id, "boom_layer": int(boom_layer)},
            allow_pending_retry=True,
        )
        duplicate = str(getattr(claim, "status", "") or "") == STATUS_DUPLICATE
        if not claim.ok and not duplicate:
            # 没发出去就不解锁：玩家可以再点一次收手重试，不会丢奖励。
            return False, (claim.message or "入袋失败，请检查网络后重试"), self._chain_payload(row)
        if duplicate:
            # 另一台设备已经结算过这箱：以库里真正入袋的为准，不把本地这份
            # 当成已发放，否则同一箱会被展示成两套奖励。
            saved = self._read_open_rewards(seq) or self._rewards_from_claim(seq)
            if saved:
                items = [dict(item, roll_index=idx)
                         for idx, item in enumerate(saved, start=1)]
                primary = items[0]
                # 库里存的已经是放大后的最终数量，这份 payload 不能再让界面
                # 乘一次倍率，否则结算卡会显示成 ×N 的平方。
                mult = 1
            self._unlock_chain_quietly(chain_id)
        # 正常路径用结算前读回的点数本地算快照（省一个往返）；另一台设备
        # 已经结算过时以库里为准，老老实实重新读一次。
        fresh = (self.snapshot(now, None) if duplicate
                 else self._settled_snapshot(base_rows, seq, now))
        if isinstance(fresh, dict):
            fresh.pop("chain_locked", None)
        status = CHAIN_STATUS_BOOM if boom_layer else CHAIN_STATUS_DONE
        pcts = list(chain_meta.get("boom_pcts") or CHAIN_DEFAULT_BOOM_PCTS)
        payload = dict(
            chain_id=chain_id,
            chest_seq=seq,
            status=status,
            layer=int(row.get("layer") or 1),
            max_layers=int(row.get("max_layers") or CHAIN_DEFAULT_MAX_LAYERS),
            boom_layer=int(boom_layer or 0),
            items=items,
            kept_count=len(items),
            lost_items=[dict(i) for i in (lost or [])],
            next_boom_pct=0,
            boom_pcts=pcts,
            extra_mode=str(chain_meta.get("extra_mode")
                           or CHAIN_EXTRA_MODE_SMALL),
            boom_all=False,
            mult=mult,
            mult_applied=True,
            snapshot=fresh,
            opened=1,
            rewards=[dict(item) for item in items],
            reward_name=str(primary["name"]),
            reward_item_id=int(primary["item_id"]),
            reward_quantity=int(primary["quantity"]),
            duplicate=duplicate,
        )
        if duplicate:
            return True, (f"这手已经入袋过 · ×{finish_mult} · {_rewards_summary(items, 2)}"
                          "（以云端记录为准，不会重复发放）"), payload
        if boom_layer:
            lost_name = ""
            if payload["lost_items"]:
                lost_name = f"（本来这层是 {payload['lost_items'][0]['name']}"
                lost_name += f"×{payload['lost_items'][0]['quantity']}）"
            return True, (f"砸爆 · 第 {int(boom_layer)} 层那件被吞{lost_name}，"
                          f"前面 {len(items)} 件 ×{finish_mult} 照旧已落袋"), payload
        return True, (f"已落袋 {len(items)} 件 · ×{finish_mult} · "
                      f"{_rewards_summary(items, 2)}"), payload

    def _chain_finish_wipe(self, row: Dict, seq: int, chain_id: str,
                           boom_layer: int, lost: List[Dict],
                           now_text: str) -> Tuple[bool, str, Dict]:
        """爆仓整手全没收：只把这箱算成已开 + 解锁，不产生任何发放记录。

        箱子必须照算已开（``pet_chest_state.opened_total`` 前进），否则玩家
        一爆仓就重开同一箱，等于用一次爆仓换无限重试。
        """
        lost_items = [dict(item) for item in lost]
        statements = [
            (self._STATE_UPSERT, (self.user_id, now_text, now_text)),
            ("UPDATE pet_chest_state SET opened_total = ?, updated_at = ? "
             "WHERE user_id = ? AND opened_total < ?",
             (seq, now_text, self.user_id, seq)),
            ("DELETE FROM pet_chest_chain WHERE user_id = ? AND chain_id = ?",
             (self.user_id, chain_id)),
        ]
        base_rows = self._settle_prefetch(seq)
        claim = PetClaimManager(self.db, self.user_id).run(
            "chest_open", f"chest:{seq}", statements,
            payload={"seq": seq, "rewards": [], "boom_all": True,
                     "boom_layer": int(boom_layer or 0),
                     "lost": [dict(item) for item in lost_items],
                     "chain_id": chain_id},
            allow_pending_retry=True,
        )
        duplicate = str(getattr(claim, "status", "") or "") == STATUS_DUPLICATE
        if not claim.ok and not duplicate:
            # 没结算成功就不解锁：玩家可以再点一次收手/翻层重试，不会白丢一箱。
            return False, (claim.message or "爆仓结算失败，请检查网络后重试"), \
                self._chain_payload(row)
        fresh = (self.snapshot(None, None) if duplicate
                 else self._settled_snapshot(base_rows, seq))
        if isinstance(fresh, dict):
            fresh.pop("chain_locked", None)
        meta_chain = self._load_meta().get("chain") or {}
        # 没收的这几件本来该按第 boom_layer 层的倍率算（比如第 4 层 ×4），
        # 展示时把倍率一起标出来，玩家才知道这一爆亏掉的是放大后的量。
        wipe_mult = chain_multiplier(boom_layer or len(lost_items) or 1,
                                     int(meta_chain.get("mult_cap") or 0))
        payload = dict(
            chain_id=chain_id,
            chest_seq=seq,
            status=CHAIN_STATUS_BOOM,
            layer=int(row.get("layer") or 1),
            max_layers=int(row.get("max_layers") or CHAIN_DEFAULT_MAX_LAYERS),
            boom_layer=int(boom_layer or 0),
            boom_all=True,
            items=[],
            kept_count=0,
            lost_items=lost_items,
            next_boom_pct=0,
            boom_pcts=list(meta_chain.get("boom_pcts") or CHAIN_DEFAULT_BOOM_PCTS),
            extra_mode=str(meta_chain.get("extra_mode") or CHAIN_EXTRA_MODE_SMALL),
            mult=wipe_mult,
            mult_applied=False,
            snapshot=fresh,
            opened=1,
            rewards=[],
            reward_name="",
            reward_item_id=0,
            reward_quantity=0,
            duplicate=duplicate,
        )
        if duplicate:
            self._unlock_chain_quietly(chain_id)
            return True, "这手已经结算过 · 整手砸没，不会重复发放", payload
        lost_text = "、".join(
            f"{item.get('name') or '奖励'}×"
            f"{max(1, int(item.get('quantity') or 1)) * wipe_mult}"
            for item in lost_items[:3])
        tail = f"（{lost_text}）" if lost_text else ""
        scale = f"按 ×{wipe_mult} 算，亏得更多 · " if wipe_mult > 1 else ""
        return True, (f"砸爆了 · 第 {int(boom_layer)} 层炸开，{scale}"
                      f"整手 {len(lost_items)} 件全部砸没{tail}"), payload

    def ledger(self, limit: int = 50) -> List[Dict]:
        rows = self._query(
            "SELECT source, source_key, base_centi, centi, bonus, detail, "
            "created_at FROM pet_chest_ledger WHERE user_id = ? "
            "ORDER BY id DESC LIMIT ?", (self.user_id, max(1, min(200, int(limit or 50)))) )
        return [dict(source=str(r[0]), source_key=str(r[1]),
                     base_centi=int(r[2] or 0), centi=int(r[3] or 0),
                     bonus=float(r[4] or 0), detail=str(r[5] or ""),
                     created_at=str(r[6] or "")) for r in rows]



