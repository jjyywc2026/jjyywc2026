# -*- coding: utf-8 -*-
"""手机端灵宠共享层：复用桌面端已验收的服务与规则代码。

桌面端的宝匣服务（pet_chest_service）原本依赖 db_module 的 Turso 路由，
这里给一个薄适配层，把手机端 database.TursoClient 桥成服务层认识的
``execute_query`` / ``execute_batch`` 接口，避免在手机端重写一遍结算逻辑。
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple


class TursoBatchError(Exception):
    """批量写入失败。"""


class TursoBatchUncertainError(TursoBatchError):
    """请求已发出但结果未知（读超时/连接中断），服务端可能已提交。"""


def build_inbound_log_statement(user_id, item_id, quantity, source_type,
                                source_id=None, guard_changes=False,
                                acquired_at=None):
    """构造一条入库台账写入语句（与桌面端 db_module 同口径）。"""
    sql = (
        "INSERT INTO item_reward_logs "
        "(user_id, item_id, quantity, source_type, source_id, acquired_at) "
        "SELECT ?, ?, ?, ?, ?, ?"
    )
    if guard_changes:
        sql += " WHERE changes() >= 1"
    stamp = acquired_at or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    return (sql, (int(user_id), int(item_id), int(quantity), str(source_type),
                  source_id, stamp))


class _Row(dict):
    """同时支持按列名与按位置取值：服务层两种写法都有。"""

    def __init__(self, cols: Sequence[str], values: Sequence[Any]):
        super().__init__({c: v for c, v in zip(cols, values)})
        self._values = list(values)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


class SqlitePetDB(object):
    """离线用例用：把 sqlite 连接桥成服务层接口。"""

    def __init__(self, conn):
        self.conn = conn
        self._pet_chest_schema_ready = False

    def execute_query(self, sql, params=()):
        cur = self.conn.execute(sql, tuple(params or ()))
        return cur.fetchall()

    def execute_batch(self, statements):
        affected = []
        with self.conn:
            for sql, params in statements:
                cur = self.conn.execute(sql, tuple(params or ()))
                affected.append(cur.rowcount)
        return affected

    def ensure_incubation_schema(self):
        return True

    def ensure_pet_chest_schema(self):
        return True


class _MultiQueryShim(object):
    """服务层里 ``self.db.conn.execute_multi_query`` 的替代：一次 pipeline 取多条。"""

    def __init__(self, db):
        self._db = db

    def execute_multi_query(self, queries):
        rows = self._db.fetch_many(queries)
        if rows is None:
            raise TursoBatchError("批量查询不可用")
        return [{"rows": block} for block in rows]


class MobilePetDB(object):
    """手机端真云实现：把 TursoClient 桥成宝匣服务要的接口。

    云端表结构由桌面端后台建好，这里不再跑 DDL（手机上跑 DDL 会把服务层
    的只读预热缓存整片清掉，也容易在多端并发时互相打架）。
    """

    def __init__(self, client=None):
        if client is None:
            from database import TursoClient
            client = TursoClient()
        self.client = client
        self._pet_chest_schema_ready = True
        self._prefetch_cache: Dict[Tuple[str, Tuple], List[_Row]] = {}
        self._prefetch_at: Dict[Tuple[str, Tuple], float] = {}
        # 孵化/宝匣服务看到 use_turso=True 会走 conn.execute_multi_query 合并读
        self.use_turso = True
        self.conn = _MultiQueryShim(self)

    # ---- 缓存键 -----------------------------------------------------
    @staticmethod
    def _key(sql, params):
        return (str(sql), tuple(params or ()))

    @staticmethod
    def _wrap(rows) -> List[_Row]:
        """TursoClient 返回 dict 列表，服务层有按位置取值的写法，包成 _Row。"""
        out = []
        for row in rows or []:
            if isinstance(row, _Row):
                out.append(row)
            elif isinstance(row, dict):
                out.append(_Row(list(row.keys()), list(row.values())))
            else:
                out.append(row)
        return out

    # ---- 读 ---------------------------------------------------------
    def execute_query(self, sql, params=()) -> List[Any]:
        key = self._key(sql, params)
        cached = self._prefetch_cache.get(key)
        if cached is not None:
            return list(cached)
        rows = self.client.fetch_all(sql, list(params or ())) or []
        return self._wrap(rows)

    def execute_query_one(self, sql, params=()):
        rows = self.execute_query(sql, params)
        return rows[0] if rows else None

    def fetch_many(self, queries):
        """多条互不依赖的 SELECT 一次往返取回（灵宠加成等首屏读用它）。"""
        stmts = [(str(sql), list(params or ())) for sql, params in (queries or [])]
        if not stmts:
            return []
        caller = getattr(self.client, "fetch_many", None)
        if not callable(caller):
            return None
        results = caller(stmts)
        if not isinstance(results, list):
            return None
        return [self._wrap(rows) for rows in results]

    # ---- 写 ---------------------------------------------------------
    def execute_batch(self, statements) -> List[int]:
        stmts = list(statements)
        if not stmts:
            return []
        errors = self.client.execute_batch_statements(stmts) or []
        if errors:
            raise TursoBatchError("; ".join(str(e) for e in errors[:3]))
        # 写库后把只读预热缓存清掉，避免读到旧值
        self.clear_prefetch()
        return [1] * len(stmts)

    # ---- 服务层按需探针的方法 ---------------------------------------
    def ensure_incubation_schema(self):
        return True

    def ensure_pet_chest_schema(self):
        return True

    def add_user_diamond(self, user_id, amount, change_type="", source="",
                         description="", op_id=None):
        """晶钻增减 + 流水（与桌面 db_module 同口径，云端表由后台建好）。

        手机上不跑 ALTER/CREATE：``users.diamond`` 与 ``diamond_record`` 都是
        线上已有结构，探测缺表反而会拖慢进入孵化室。
        """
        if isinstance(amount, bool):
            raise ValueError("晶钻数量必须是整数")
        amount = int(amount)
        if amount == 0:
            raise ValueError("晶钻变动数量不能为 0")
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            uid = str(user_id).strip()
        token = str(op_id).strip() if op_id not in (None, "") else None

        if token:
            existing = self.execute_query(
                "SELECT before_balance, after_balance, change_amount "
                "FROM diamond_record WHERE user_id = ? AND op_id = ? "
                "ORDER BY id DESC LIMIT 1", (uid, token))
            if existing:
                row = existing[0]
                return dict(user_id=uid, amount=int(row[2] or 0),
                            before=int(row[0] or 0), after=int(row[1] or 0),
                            duplicate=True)

        rows = self.execute_query(
            "SELECT COALESCE(diamond, 0) FROM users WHERE user_id = ?", (uid,))
        if not rows:
            raise ValueError("用户不存在，无法变更晶钻")
        before = max(0, int(rows[0][0] or 0))
        after = before + amount
        if after < 0:
            raise ValueError(f"晶钻余额不足：当前 {before}，需要 {-amount}")
        change_type = str(change_type or "").strip() or (
            "获得" if amount > 0 else "消耗")
        change_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.execute_batch([
            ("UPDATE users SET diamond = ? WHERE user_id = ?", (after, uid)),
            ("INSERT INTO diamond_record (user_id, change_time, change_type,"
             " change_amount, before_balance, after_balance, source, description,"
             " op_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
             (uid, change_time, change_type, amount, before, after,
              str(source or ""), str(description or ""), token)),
        ])
        return dict(user_id=uid, amount=amount, before=before, after=after,
                    duplicate=False)

    def prefetch_readonly(self, sql_params_list, ttl: float = 6.0) -> int:
        """合并只读查询：手机端一次 pipeline 往返读多条，失败就退回逐条。

        服务层只是把它当加速手段，返回 0 也不影响正确性。
        """
        pairs = [(sql, params) for sql, params in (sql_params_list or [])]
        if not pairs:
            return 0
        fetch_many = getattr(self.client, "fetch_many", None)
        if not callable(fetch_many):
            return 0
        try:
            results = fetch_many([(sql, list(params or ())) for sql, params in pairs])
        except Exception:
            return 0
        if not results:
            return 0
        stamp = time.monotonic()
        hit = 0
        for (sql, params), rows in zip(pairs, results):
            key = self._key(sql, params)
            self._prefetch_cache[key] = self._wrap(rows)
            self._prefetch_at[key] = stamp
            hit += 1
        return hit

    def clear_prefetch(self):
        self._prefetch_cache.clear()
        self._prefetch_at.clear()
