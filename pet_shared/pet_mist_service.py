"""灵露·静心服务：消耗灵露、叠加静心时长、按真实在线时间倒计时。

口径：
- 1 滴灵露默认 10 分钟、最多同时 6 滴（600 秒/滴、6 滴 = 3600 秒）；
  这两个数已提到后台（``mist_seconds_per_unit`` / ``mist_max_units``）；
- 静心只加宝匣点数：宝匣结算时按“基础点数 ×（1 + P）”加点；
- 只叠时间，不叠百分比；P 在第一次激活时冻结，续时沿用已冻结的 P；
- P 只算已上阵且已结缘灵宠的灵犀贡献，不封顶；
- 灵露类型只作库存分类；只消耗通用“灵露”，不消耗觅宠境喂养主粮；
- 不改变孵化照料、孵化速度或蛋的倒计时；
- 跨局到期按结算时仍有效才乘，不做局开始快照。

时间只按真实在线秒扣；调用方在答题界面/主循环按秒调用 state/tick，
离开时 freeze，回来 resume。离线期间不扣 remaining_seconds。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple

MIST_SECONDS_PER_UNIT = 600
MIST_MAX_UNITS = 6
MIST_MAX_SECONDS = MIST_SECONDS_PER_UNIT * MIST_MAX_UNITS
MIST_ITEM_NAME = "灵露"
MIST_ITEM_CATEGORY = "灵宠道具"


def configure(seconds_per_unit=None, max_units=None) -> Dict[str, object]:
    """后台配置入口：改 1 滴灵露的时长和最多能叠几滴。

    ``MIST_MAX_SECONDS`` 是派生量，必须跟着一起重算；
    ``pet_detail`` 顶部按值 import 过它，由 ``pet_config`` 再补 setattr。
    """
    global MIST_SECONDS_PER_UNIT, MIST_MAX_UNITS, MIST_MAX_SECONDS
    try:
        value = int(round(float(seconds_per_unit)))
    except (TypeError, ValueError):
        value = None
    if value and value > 0:
        MIST_SECONDS_PER_UNIT = value
    try:
        value = int(round(float(max_units)))
    except (TypeError, ValueError):
        value = None
    if value and value > 0:
        MIST_MAX_UNITS = value
    MIST_MAX_SECONDS = MIST_SECONDS_PER_UNIT * MIST_MAX_UNITS
    return snapshot()


def snapshot() -> Dict[str, object]:
    return {
        "seconds_per_unit": int(MIST_SECONDS_PER_UNIT),
        "max_units": int(MIST_MAX_UNITS),
        "max_seconds": int(MIST_MAX_SECONDS),
    }


def unit_minutes() -> int:
    """1 滴折算几分钟；不足 1 分钟按 1 分钟算，别显示成 0。"""
    return max(1, int(MIST_SECONDS_PER_UNIT) // 60)


def _fmt_time(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _parse_time(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def countdown_text(seconds) -> str:
    total = max(0, int(seconds or 0))
    return f"{total // 60:02d}:{total % 60:02d}"


class MistService:
    """灵露库存消耗、静心 buff 计时与 P 冻结。"""

    def __init__(self, db, user_id: int, now_fn=None):
        self.db = db
        self.user_id = int(user_id)
        self.now_fn = now_fn or datetime.now
        self._schema_ready = False

    # ---------------------------------------------------------------- helpers
    def _now(self) -> datetime:
        value = self.now_fn() if callable(self.now_fn) else datetime.now()
        return value if isinstance(value, datetime) else datetime.now()

    def _query(self, sql, params=()):
        return self.db.execute_query(sql, params) or []

    def _batch(self, statements):
        return self.db.execute_batch(statements)

    def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        result = self.db.ensure_incubation_schema()
        if result is False:
            raise RuntimeError("灵宠表结构初始化失败")
        if isinstance(result, dict) and not any(result.values()):
            raise RuntimeError("灵宠表结构初始化失败")
        self._schema_ready = True

    def _row(self):
        rows = self._query(
            "SELECT p_pct, remaining_seconds, active, frozen, started_at, "
            "expires_at, last_tick_at, source FROM pet_mist_buff "
            "WHERE user_id = ?", (self.user_id,))
        return rows[0] if rows else None

    def _ensure_state(self, now: datetime) -> None:
        self._ensure_schema()
        now_text = _fmt_time(now)
        try:
            self._batch([(
                "INSERT OR IGNORE INTO pet_mist_buff "
                "(user_id, p_pct, remaining_seconds, active, frozen, source, "
                "created_at, updated_at) VALUES (?, 0, 0, 0, 0, '', ?, ?)",
                (self.user_id, now_text, now_text))])
        except Exception:
            # 并发首插唯一键冲突时，下一次读会拿到已存在的行。
            pass
        if self._row() is None:
            raise RuntimeError("灵露状态初始化失败")

    def _state_from_row(self, row) -> Dict:
        if row is None:
            row = (0, 0, 0, 0, None, None, None, "")
        p_pct = max(0.0, float(row[0] or 0))
        remaining = max(0, int(row[1] or 0))
        active = bool(int(row[2] or 0)) and remaining > 0
        frozen = bool(int(row[3] or 0)) and active
        return dict(
            active=active,
            frozen=frozen,
            p_pct=p_pct,
            p_percent=p_pct * 100.0,
            p_display=f"{p_pct * 100.0:.1f}%",
            remaining_seconds=remaining,
            remaining_minutes=remaining / 60.0,
            remaining_text=countdown_text(remaining),
            started_at=str(row[4] or ""),
            expires_at=str(row[5] or ""),
            last_tick_at=str(row[6] or ""),
            source=str(row[7] or ""),
        )

    # ---------------------------------------------------------------- tick
    def state(self, now: Optional[datetime] = None, online: bool = True,
              tick: bool = True, ensure: bool = True) -> Dict:
        """读状态；在线时先把上次 tick 到 now 的真实秒数扣掉。

        ``ensure=False`` 用于纯结算读：不为一次只读去 INSERT 状态行
        （行不存在等价于“从未激活”，直接按无 buff 处理）。
        """
        now = now or self._now()
        if ensure:
            self._ensure_state(now)
        row = self._row()
        if not row:
            return self._state_from_row(None)
        active = bool(int(row[2] or 0))
        frozen = bool(int(row[3] or 0))
        if tick and online and active and not frozen:
            remaining = max(0, int(row[1] or 0))
            last = _parse_time(row[6]) or now
            elapsed = max(0.0, (now - last).total_seconds())
            consumed = int(elapsed)
            if consumed >= 1:
                new_remaining = max(0, remaining - consumed)
                now_text = _fmt_time(now)
                # 只前进整秒，保留不足 1 秒的余量，避免每秒 tick 累积丢秒。
                anchor = last + timedelta(seconds=consumed)
                anchor_text = _fmt_time(anchor)
                if new_remaining <= 0:
                    self._batch([(
                        "UPDATE pet_mist_buff SET active = 0, frozen = 0, "
                        "p_pct = 0, remaining_seconds = 0, "
                        "expires_at = NULL, last_tick_at = ?, updated_at = ? "
                        "WHERE user_id = ? AND active = 1 AND frozen = 0 "
                        "AND remaining_seconds = ? AND COALESCE(last_tick_at, '') = ?",
                        (anchor_text, now_text, self.user_id, remaining,
                         str(row[6] or "")))])
                else:
                    expires = _fmt_time(anchor + timedelta(seconds=new_remaining))
                    self._batch([(
                        "UPDATE pet_mist_buff SET remaining_seconds = ?, "
                        "last_tick_at = ?, expires_at = ?, updated_at = ? "
                        "WHERE user_id = ? AND active = 1 AND frozen = 0 "
                        "AND remaining_seconds = ? AND COALESCE(last_tick_at, '') = ?",
                        (new_remaining, anchor_text, expires, now_text, self.user_id,
                         remaining, str(row[6] or "")))])
                # 条件更新失败说明被另一个 tick/激活抢先；直接重读，不重复扣。
                row = self._row()
        return self._state_from_row(row)

    def tick(self, now: Optional[datetime] = None, online: bool = True) -> Dict:
        return self.state(now, online=online, tick=True)

    def active_p_bonus(self, now: Optional[datetime] = None) -> float:
        """结算时调用：只在 buff 仍有效时返回冻结的 P。

        结算只读：不建状态行（行不存在即从未激活 → 0），但 tick 照常扣在线秒数，
        否则结算时段的在线消耗会丢失。
        """
        self._ensure_schema()
        snap = self.state(now, online=True, tick=True, ensure=False)
        return float(snap["p_pct"]) if snap["active"] else 0.0

    def freeze(self, now: Optional[datetime] = None) -> Dict:
        """离线/离开答题界面：先扣掉在线段，再暂停计时。"""
        now = now or self._now()
        self.tick(now, online=True)
        self._batch([(
            "UPDATE pet_mist_buff SET frozen = 1, last_tick_at = ?, updated_at = ? "
            "WHERE user_id = ? AND active = 1",
            (_fmt_time(now), _fmt_time(now), self.user_id))])
        return self.state(now, online=False, tick=False)

    def resume(self, now: Optional[datetime] = None) -> Dict:
        now = now or self._now()
        self._batch([(
            "UPDATE pet_mist_buff SET frozen = 0, last_tick_at = ?, updated_at = ? "
            "WHERE user_id = ? AND active = 1",
            (_fmt_time(now), _fmt_time(now), self.user_id))])
        return self.state(now, online=True, tick=True)

    # ---------------------------------------------------------------- consume
    def _candidate_item_ids(self, item_id=None) -> list:
        """只认通用“灵露”，把觅宠境喂养用的云梦灵露排除在外。

        旧库可能按类型拆出多件通用灵露，item_type 仍然只作库存分类；
        但名称里带“灵露”的喂养主粮不是静心材料，不能只看名字模糊匹配。
        """
        if item_id:
            return [int(item_id)]
        rows = self._query(
            "SELECT id FROM items WHERE category = ? AND name = ? ORDER BY id",
            (MIST_ITEM_CATEGORY, MIST_ITEM_NAME))
        return [int(row[0]) for row in rows]

    def stock_quantity(self) -> int:
        """当前可用于静心的通用灵露总库存（按滴计）。

        灵露有两个来源：暖巢/觅宠掉新库存 ``pet_item_stock``，宝匣开箱和
        商城购买进旧背包 ``user_items``。两边都要算，否则玩家背包里明明
        有灵露，静心却提示“没有灵露”。
        """
        ids = self._candidate_item_ids()
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        rows = self._query(
            "SELECT COALESCE(SUM(quantity), 0) FROM pet_item_stock "
            "WHERE user_id = ? AND item_id IN (%s) AND quantity > 0"
            % placeholders, (self.user_id, *ids))
        new_stock = max(0, int(rows[0][0] or 0)) if rows else 0
        return new_stock + self._old_stock_sum(ids)

    def _old_stock_sum(self, ids) -> int:
        """旧背包 user_items 里的通用灵露数量。"""
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        rows = self._query(
            "SELECT COALESCE(SUM(quantity), 0) FROM user_items "
            "WHERE user_id = ? AND item_id IN (%s) AND quantity > 0"
            % placeholders, (self.user_id, *ids))
        return max(0, int(rows[0][0] or 0)) if rows else 0

    def snapshot(self, now: Optional[datetime] = None, online: bool = True,
                 tick: bool = True) -> Dict:
        """给 UI 的一次性快照：buff 状态 + 剩余灵露库存。"""
        state = self.state(now, online=online, tick=tick, ensure=True)
        state["stock"] = self.stock_quantity()
        return state

    def _ledger_exists(self, source_key: str) -> bool:
        rows = self._query(
            "SELECT id FROM pet_item_ledger WHERE user_id = ? AND source_key = ?",
            (self.user_id, str(source_key)))
        return bool(rows)

    def _rollback_stock(self, item_id: int, item_type: str,
                        source_key: str, from_old: bool = False) -> None:
        if from_old:
            back = ("UPDATE user_items SET quantity = quantity + 1 "
                    "WHERE user_id = ? AND item_id = ?")
            args = (self.user_id, int(item_id))
        else:
            back = ("UPDATE pet_item_stock SET quantity = quantity + 1, updated_at = ? "
                    "WHERE user_id = ? AND item_id = ? AND item_type = ?")
            args = (_fmt_time(self._now()), self.user_id, int(item_id), str(item_type))
        try:
            self._batch([
                (back, args),
                ("DELETE FROM pet_item_ledger WHERE user_id = ? AND source_key = ?",
                 (self.user_id, str(source_key))),
            ])
        except Exception:
            # 回滚失败不能假装成功；保留给上层 pending/人工处理。
            pass

    def activate(self, now: Optional[datetime] = None,
                 source_key: Optional[str] = None,
                 item_id=None, item_type=None) -> Tuple[bool, str, Dict]:
        """消耗 1 滴灵露，给静心加一段时长；滴数上限由后台配置。"""
        now = now or self._now()
        self._ensure_state(now)
        current = self.state(now, online=True, tick=True)
        current["stock"] = self.stock_quantity()
        if current["active"] and current["remaining_seconds"] + MIST_SECONDS_PER_UNIT > MIST_MAX_SECONDS:
            return False, f"静心已满 {MIST_MAX_UNITS} 滴，等剩余时间降下来再用", current
        source_key = str(source_key or f"mist:{uuid.uuid4().hex}")
        if self._ledger_exists(source_key):
            snap = self.state(now, online=True, tick=False)
            snap["stock"] = self.stock_quantity()
            snap["duplicate"] = True
            return True, "这滴灵露已经用过，未重复消耗", snap

        resolved_ids = self._candidate_item_ids(item_id)
        if not resolved_ids:
            return False, "没有找到灵露物品定义", current
        placeholders = ",".join("?" for _ in resolved_ids)
        if item_type:
            rows = self._query(
                "SELECT id, item_id, item_type, quantity FROM pet_item_stock "
                "WHERE user_id = ? AND item_id IN (%s) AND item_type = ? "
                "AND quantity >= 1 ORDER BY item_type, id LIMIT 1"
                % placeholders,
                (self.user_id, *resolved_ids, str(item_type)))
        else:
            rows = self._query(
                "SELECT id, item_id, item_type, quantity FROM pet_item_stock "
                "WHERE user_id = ? AND item_id IN (%s) AND quantity >= 1 "
                "ORDER BY item_type, id LIMIT 1" % placeholders,
                (self.user_id, *resolved_ids))
        if not rows:
            # 旧背包渠道（宝匣开箱、商城购买）只写 user_items：也要能静心。
            old_rows = self._query(
                "SELECT item_id, quantity FROM user_items "
                "WHERE user_id = ? AND item_id IN (%s) AND quantity >= 1 "
                "ORDER BY item_id LIMIT 1" % placeholders,
                (self.user_id, *resolved_ids))
            if old_rows:
                return self._activate_old_stock(
                    now, source_key, current, int(old_rows[0][0]),
                    int(old_rows[0][1] or 0))
        if not rows:
            return False, "背包里没有灵露", current
        stock_id = int(rows[0][0])
        resolved_id = int(rows[0][1])
        stock_type = str(rows[0][2] or "")
        stock_quantity = int(rows[0][3] or 0)

        # 先扣库存；Turso 的 batch 不是真事务，后续任一步失败都要把这一滴加回。
        try:
            affected = self._batch([(
                "UPDATE pet_item_stock SET quantity = quantity - 1, updated_at = ? "
                "WHERE id = ? AND user_id = ? AND quantity = ? AND quantity >= 1",
                (_fmt_time(now), stock_id, self.user_id, stock_quantity))])
        except Exception:
            return False, "灵露库存扣减失败，请重试", current
        if not affected or int(affected[0] or 0) != 1:
            return False, "灵露库存不足，请重试", current
        qty_after = stock_quantity - 1

        # 台账先落，source_key 唯一；失败先回滚库存，避免“没记账却扣了”。
        try:
            ledger_affected = self._batch([(
                "INSERT OR IGNORE INTO pet_item_ledger "
                "(user_id, item_id, item_type, delta, quantity_after, source, "
                "source_key, created_at) VALUES (?, ?, ?, -1, ?, 'mist_activate', ?, ?)",
                (self.user_id, resolved_id, stock_type, qty_after,
                 source_key, _fmt_time(now)))])
        except Exception:
            self._rollback_stock(resolved_id, stock_type, source_key)
            return False, "灵露台账写入失败，请重试", current
        if not ledger_affected or int(ledger_affected[0] or 0) != 1:
            self._rollback_stock(resolved_id, stock_type, source_key)
            snap = self.state(now, online=True, tick=False)
            snap["stock"] = self.stock_quantity()
            snap["duplicate"] = True
            return True, "这滴灵露已经用过，未重复消耗", snap

        return self._commit_buff(now, current, resolved_id, stock_type,
                                 qty_after, source_key, from_old=False)

    def _activate_old_stock(self, now, source_key, current,
                            resolved_id: int, stock_quantity: int):
        """从旧背包 user_items 扣 1 滴灵露并开启静心。"""
        try:
            affected = self._batch([(
                "UPDATE user_items SET quantity = quantity - 1 "
                "WHERE user_id = ? AND item_id = ? AND quantity >= 1",
                (self.user_id, int(resolved_id)))])
        except Exception:
            return False, "灵露库存扣减失败，请重试", current
        if not affected or int(affected[0] or 0) != 1:
            return False, "灵露库存不足，请重试", current
        qty_after = stock_quantity - 1

        try:
            ledger_affected = self._batch([(
                "INSERT OR IGNORE INTO pet_item_ledger "
                "(user_id, item_id, item_type, delta, quantity_after, source, "
                "source_key, created_at) VALUES (?, ?, '', -1, ?, 'mist_activate', ?, ?)",
                (self.user_id, int(resolved_id), qty_after,
                 source_key, _fmt_time(now)))])
        except Exception:
            self._rollback_stock(resolved_id, "", source_key, from_old=True)
            return False, "灵露台账写入失败，请重试", current
        if not ledger_affected or int(ledger_affected[0] or 0) != 1:
            self._rollback_stock(resolved_id, "", source_key, from_old=True)
            snap = self.state(now, online=True, tick=False)
            snap["stock"] = self.stock_quantity()
            snap["duplicate"] = True
            return True, "这滴灵露已经用过，未重复消耗", snap
        return self._commit_buff(now, current, resolved_id, "", qty_after,
                                 source_key, from_old=True)

    def _commit_buff(self, now, current, resolved_id, stock_type,
                     qty_after, source_key, from_old: bool = False):
        """冻结 P 并把静心时间写进状态行；失败回滚已扣的那一滴。"""
        if current["active"] and current["remaining_seconds"] > 0:
            p_pct = current["p_pct"]
        else:
            from .pet_service import PetService
            data = PetService(self.db, self.user_id).load(with_items=False)
            p_pct = max(0.0, float(data.get("spirit_p_bonus") or 0))

        new_remaining = ((current["remaining_seconds"] if current["active"] else 0)
                         + MIST_SECONDS_PER_UNIT)
        if new_remaining > MIST_MAX_SECONDS:
            new_remaining = MIST_MAX_SECONDS
        now_text = _fmt_time(now)
        expires = _fmt_time(now + timedelta(seconds=new_remaining))
        started = current["started_at"] if current["active"] and current["started_at"] else now_text
        try:
            if current["active"]:
                affected = self._batch([(
                    "UPDATE pet_mist_buff SET p_pct = ?, remaining_seconds = ?, "
                    "last_tick_at = ?, expires_at = ?, updated_at = ? "
                    "WHERE user_id = ? AND remaining_seconds = ? AND active = 1",
                    (p_pct, new_remaining, now_text, expires, now_text,
                     self.user_id, current["remaining_seconds"]))])
            else:
                # inactive 但旧行可能残留 remaining_seconds，或 active=1 已归零未落状态；
                # 两种情况都从 0 起算，并允许覆盖成新的静心。
                affected = self._batch([(
                    "UPDATE pet_mist_buff SET p_pct = ?, remaining_seconds = ?, "
                    "active = 1, frozen = 0, started_at = ?, last_tick_at = ?, "
                    "expires_at = ?, source = 'item', updated_at = ? "
                    "WHERE user_id = ? AND (active = 0 OR remaining_seconds = 0)",
                    (p_pct, new_remaining, started, now_text, expires, now_text,
                     self.user_id))])
            if not affected or int(affected[0] or 0) != 1:
                self._rollback_stock(resolved_id, stock_type, source_key,
                                     from_old=from_old)
                return False, "静心状态更新冲突，请重试", self.state(now, online=True, tick=False)
        except Exception:
            self._rollback_stock(resolved_id, stock_type, source_key,
                                 from_old=from_old)
            return False, "静心状态更新失败，请重试", self.state(now, online=True, tick=False)

        snap = self.state(now, online=True, tick=False)
        snap["item_id"] = resolved_id
        snap["item_type"] = stock_type
        snap["quantity_after"] = qty_after
        snap["stock"] = self.stock_quantity()
        return True, (f"静心 +{unit_minutes()} 分钟，"
                      f"当前 {snap['remaining_text']}"), snap

