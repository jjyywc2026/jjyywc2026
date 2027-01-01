"""灵宠系统的逻辑事务与领取幂等。

Turso 的 ``transaction: true`` 已实测不会整体回滚：批次中后面的 SQL 报错时，
前面的写入可能已经提交。因此这里不假装它是原子事务，而是用三件事兜底：

1. ``pet_claim_pending`` 的 ``(user_id, kind, claim_key)`` 唯一键做领取预占；
2. 预占、业务 SQL（领取记录、状态变更、发奖）、完成标记放进同一个 batch；
3. batch 失败或结果未知时保留 pending，调用方只能返回“处理中/失败”，
   不能显示成功；后续显式重试时必须使用带唯一 source_key 的幂等 SQL。

这个模块只提供基座，不替业务决定奖励内容。业务 SQL 必须满足：
- 发奖用 ``INSERT OR IGNORE`` + 唯一 ``source_key``；
- 状态变更用绝对值 ``SET`` 或带条件的更新，不能直接 ``quantity = quantity +``；
- 重复执行同一批 SQL 的结果与执行一次相同。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .db_shim import TursoBatchUncertainError

logger = logging.getLogger("pet_txn")

CLAIM_PENDING = "pending"
CLAIM_DONE = "done"
CLAIM_FAILED = "failed"

# 调用方看到的四种非成功状态，不能把其中任何一种显示成“领取成功”。
STATUS_DONE = "done"
STATUS_DUPLICATE = "duplicate"
STATUS_PENDING = "pending"
STATUS_FAILED = "failed"
STATUS_UNCERTAIN = "uncertain"

# 读取一条 claim 的 SQL：单独提成常量，调用方可以把它和其他只读查询合并成
# 一次往返（例如宝匣结算前先和点数汇总一起预取）。
CLAIM_SELECT_SQL = (
    "SELECT user_id, kind, claim_key, payload, status, attempts, "
    "last_error, created_at, updated_at FROM pet_claim_pending "
    "WHERE user_id = ? AND kind = ? AND claim_key = ?")


@dataclass
class ClaimResult:
    """一次领取逻辑事务的结果。

    ``ok`` 只有在数据库确认 claim 行已是 done 时才为 True。
    ``status`` 为 duplicate/pending/failed/uncertain 时，调用方都不能发奖提示。
    """

    ok: bool
    status: str
    message: str
    claim: Optional[Dict[str, Any]] = None
    affected: Optional[List[int]] = None


class PetClaimManager:
    """给灵宠宝匣、暖巢、灵露等领取动作提供幂等预占与补偿记录。"""

    def __init__(self, db, user_id: int):
        self.db = db
        self.user_id = int(user_id)

    # ---------------------------------------------------------------- helpers
    def _query(self, sql: str, params: Sequence[Any] = ()):
        return self.db.execute_query(sql, params) or []

    def _batch(self, statements: Iterable[Tuple[str, Sequence[Any]]]):
        return self.db.execute_batch(list(statements))

    def _uses_turso(self) -> bool:
        """兼容直接传 DatabaseHandler 或 DatabaseRouter。"""
        if bool(getattr(self.db, "use_turso", False)):
            return True
        cloud = getattr(self.db, "cloud", None)
        return bool(getattr(cloud, "use_turso", False))

    @staticmethod
    def _row_to_dict(row) -> Dict[str, Any]:
        if row is None:
            return {}
        try:
            return {key: row[key] for key in row.keys()}
        except Exception:
            return {}

    @staticmethod
    def _canonical(kind: str, claim_key: str) -> Tuple[str, str]:
        kind = str(kind or "").strip()
        claim_key = str(claim_key or "").strip()
        if not kind:
            raise ValueError("claim kind 不能为空")
        if not claim_key:
            raise ValueError("claim_key 不能为空")
        return kind, claim_key

    # ---------------------------------------------------------------- queries
    def get_claim(self, kind: str, claim_key: str) -> Optional[Dict[str, Any]]:
        kind, claim_key = self._canonical(kind, claim_key)
        rows = self._query(
            CLAIM_SELECT_SQL,
            (self.user_id, kind, claim_key))
        return self._row_to_dict(rows[0]) if rows else None

    def list_pending(self, kind: Optional[str] = None,
                     limit: int = 50) -> List[Dict[str, Any]]:
        sql = ("SELECT user_id, kind, claim_key, payload, status, attempts, "
               "last_error, created_at, updated_at FROM pet_claim_pending "
               "WHERE user_id = ? AND status = ?")
        params: List[Any] = [self.user_id, CLAIM_PENDING]
        if kind:
            sql += " AND kind = ?"
            params.append(str(kind))
        sql += " ORDER BY updated_at ASC LIMIT ?"
        params.append(max(1, int(limit)))
        return [self._row_to_dict(row) for row in self._query(sql, params)]

    # ---------------------------------------------------------------- claim
    def reserve(self, kind: str, claim_key: str,
                payload: Optional[Dict[str, Any]] = None) -> Tuple[str, Dict[str, Any]]:
        """单独预占一条 claim，返回 (reserved/exists, claim)。

        ``run()`` 默认会把同样的 INSERT 放进业务批次；这个公开方法留给
        “先占位、稍后再发奖”的场景。两条路径都靠同一个唯一键去重。
        """
        kind, claim_key = self._canonical(kind, claim_key)
        affected = self._batch([self._claim_insert_statement(kind, claim_key, payload)])
        if affected and int(affected[0] or 0) > 0:
            return "reserved", self.get_claim(kind, claim_key) or {}
        return "exists", self.get_claim(kind, claim_key) or {}

    def _claim_insert_statement(self, kind: str, claim_key: str,
                                payload: Optional[Dict[str, Any]] = None):
        payload_text = json.dumps(payload or {}, ensure_ascii=False, default=str)
        return (
            "INSERT OR IGNORE INTO pet_claim_pending "
            "(user_id, kind, claim_key, payload, status, attempts, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', 0, "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (self.user_id, kind, claim_key, payload_text))

    def _reserve_strict(self, kind: str, claim_key: str,
                        payload: Optional[Dict[str, Any]] = None) -> bool:
        """原子抢占一条 claim：靠唯一键决定谁赢，返回 True 表示抢到了。

        必须是**不带** OR IGNORE 的插入：``INSERT OR IGNORE`` 撞唯一键时
        只影响 0 行、不报错，两个进程/两条连接同时开同一箱时会各自以为
        “占位成功”，业务 SQL 各跑一遍 —— 实测并发开箱会发出两箱奖励、
        但开箱日志只有一行。这里让撞键的一方直接拿唯一约束错误退出，
        就不会再往下执行发奖语句。
        """
        payload_text = json.dumps(payload or {}, ensure_ascii=False, default=str)
        try:
            self._batch([(
                "INSERT INTO pet_claim_pending "
                "(user_id, kind, claim_key, payload, status, attempts, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', 0, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                (self.user_id, kind, claim_key, payload_text))])
        except Exception as exc:
            text = str(exc).lower()
            if "unique" in text or "constraint" in text or "exists" in text:
                return False
            raise
        return True

    def _ensure_claim_row(self, kind: str, claim_key: str,
                          payload: Optional[Dict[str, Any]] = None) -> None:
        """批次失败后补一条 pending 线索；已存在则忽略。"""
        try:
            self._batch([self._claim_insert_statement(kind, claim_key, payload)])
        except Exception as exc:
            logger.error("补写 claim pending 失败 %s/%s: %s", kind, claim_key, exc)

    def mark_done(self, kind: str, claim_key: str) -> bool:
        kind, claim_key = self._canonical(kind, claim_key)
        affected = self._batch([(
            "UPDATE pet_claim_pending SET status = ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE user_id = ? AND kind = ? AND claim_key = ? AND status = ?",
            (CLAIM_DONE, self.user_id, kind, claim_key, CLAIM_PENDING))])
        return bool(affected and int(affected[0] or 0) > 0)

    def _record_failure(self, kind: str, claim_key: str, error: str) -> None:
        try:
            self._batch([(
                "UPDATE pet_claim_pending SET attempts = attempts + 1, "
                "last_error = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE user_id = ? AND kind = ? AND claim_key = ?",
                (str(error)[:500], self.user_id, kind, claim_key))])
        except Exception as exc:
            # 失败记录本身失败时，不能反向把业务当成功；只记录日志。
            logger.error("记录 claim 失败状态失败: %s", exc)

    # ---------------------------------------------------------------- run
    def run(self, kind: str, claim_key: str,
            reward_statements: Sequence[Tuple[str, Sequence[Any]]],
            payload: Optional[Dict[str, Any]] = None,
            allow_pending_retry: bool = False) -> ClaimResult:
        """执行一次带预占的领取逻辑事务。

        参数：
        - reward_statements：领取记录、状态变更、发奖等业务 SQL；会与预占行、
          完成标记一起放进同一个 batch。调用方必须保证这些 SQL 可重复执行。
        - allow_pending_retry：只有明确的“重试”入口才传 True。首次调用遇到
          已存在的 pending 时返回 pending，不擅自重放，避免重复发奖。

        返回 ok=True 的唯一条件是：batch 成功且 claim 状态回读为 done。
        """
        kind, claim_key = self._canonical(kind, claim_key)
        if not reward_statements:
            raise ValueError("reward_statements 不能为空")

        existing = self.get_claim(kind, claim_key)
        if existing:
            status = str(existing.get("status") or "")
            if status == CLAIM_DONE:
                return ClaimResult(False, STATUS_DUPLICATE, "这笔领取已经完成",
                                   claim=existing)
            if status == CLAIM_FAILED:
                return ClaimResult(False, STATUS_FAILED,
                                   "这笔领取已标记失败，需人工核对后再处理",
                                   claim=existing)
            if status == CLAIM_PENDING and not allow_pending_retry:
                return ClaimResult(False, STATUS_PENDING,
                                   "这笔领取还在处理中，未确认成功",
                                   claim=existing)

        # 显式重试且本账号已有 pending 行时，直接复用这一行：再插一次只会撞
        # 唯一键，被 _reserve_strict 当成“别人占着”，重试入口就永远走不通。
        # 业务 SQL 按模块约定幂等（发奖带唯一 source_key、状态用绝对值 SET），
        # 重复执行与执行一次等价，所以这里不必重新抢占。
        retrying_pending = bool(
            allow_pending_retry and existing
            and str(existing.get("status") or "") == CLAIM_PENDING)

        # 先原子抢占，抢不到就不再执行下面的发奖语句：并发同一个 claim_key
        # 的两条连接里只有一条能插进来，另一条按已有状态如实回报。
        if not retrying_pending and not self._reserve_strict(kind, claim_key, payload):
            claim = self.get_claim(kind, claim_key) or {}
            status = str(claim.get("status") or "")
            if status == CLAIM_DONE:
                return ClaimResult(False, STATUS_DUPLICATE, "这笔领取已经完成",
                                   claim=claim)
            if status == CLAIM_FAILED:
                return ClaimResult(False, STATUS_FAILED,
                                   "这笔领取已标记失败，需人工核对后再处理",
                                   claim=claim)
            return ClaimResult(False, STATUS_PENDING,
                               "这笔领取还在处理中，未确认成功", claim=claim)

        # 预占、业务 SQL、完成标记放进同一个 batch：
        # - 本地库是一个真事务；
        # - Turso 不支持整体回滚，所以失败时下面再补 pending 行，仍然能重试。
        statements = [
            self._claim_insert_statement(kind, claim_key, payload),
            *list(reward_statements),
            (
                "UPDATE pet_claim_pending SET status = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE user_id = ? AND kind = ? AND claim_key = ? AND status = ?",
                (CLAIM_DONE, self.user_id, kind, claim_key, CLAIM_PENDING),
            ),
        ]
        try:
            affected = self._batch(statements)
        except Exception as exc:
            may_have_applied = self._uses_turso() or isinstance(
                exc, TursoBatchUncertainError)
            # 本地失败会整体回滚（连 claim 行也没有）；云端可能已提交前面
            # 的语句。两种情况都补一条 pending，保证不会静默丢账。
            self._ensure_claim_row(kind, claim_key, payload)
            self._record_failure(kind, claim_key, str(exc))
            status = STATUS_UNCERTAIN if may_have_applied else STATUS_FAILED
            logger.error("claim 业务批次失败 %s/%s: %s", kind, claim_key, exc)
            return ClaimResult(False, status,
                               "领取结果未确认，不能显示成功" if may_have_applied
                               else "领取失败，未发放奖励",
                               claim=self.get_claim(kind, claim_key))

        # 回读状态，只有 done 才算成功；batch 成功但完成标记没生效时，
        # 仍然不能把奖励提示放出去。
        claim = self.get_claim(kind, claim_key)
        if claim and str(claim.get("status") or "") == CLAIM_DONE:
            return ClaimResult(True, STATUS_DONE, "领取完成", claim=claim,
                               affected=affected)
        self._record_failure(kind, claim_key, "batch 成功但 claim 状态未确认")
        return ClaimResult(False, STATUS_UNCERTAIN,
                           "领取已执行但状态未确认，不能显示成功",
                           claim=claim, affected=affected)


__all__ = [
    "ClaimResult",
    "PetClaimManager",
    "STATUS_DONE",
    "STATUS_DUPLICATE",
    "STATUS_PENDING",
    "STATUS_FAILED",
    "STATUS_UNCERTAIN",
]

