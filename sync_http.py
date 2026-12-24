# sync_http.py — HTTP拉取云端数据 + UPSERT合并到本地SQLite（批量请求版）
# 优化：1次HTTP请求拉全部表 / 表结构缓存 / 本地索引 / 全量覆盖
import sqlite3
import os
import json
import datetime
import threading
from app_paths import get_app_dir
from database import TursoClient

LOCAL_DB_NAME = "local_cache.db"
SYNC_STATE_FILE = "sync_state.json"
SCHEMA_CACHE_FILE = "schema_cache.json"
SCHEMA_CACHE_TTL_HOURS = 24  # 表结构缓存24小时
SCHEMA_CACHE_VERSION = 4     # 代码升级/云端字段变更后用于主动失效旧缓存
                             # v4: user_words 新增五档算法字段(tier_a/tier_gap/next_check_at/...)

# 新表只同步云端真实字段；这些同步辅助字段不应出现在本地新表中
NEW_SYNC_TABLES = ("user_words", "user_word_daily", "user_study_days", "user_stats",
                   "user_word_totals", "user_daily_activity")
SYNC_META_COLUMNS = {"updated_at", "last_sync", "sync_time", "sync_at", "synced_at"}

# 云端为 id 主键但业务上仍需唯一的键，本地必须同步建唯一索引
SYNC_UNIQUE_KEYS = {
    "user_word_daily": (("user_id", "word_id", "day"),),
    "user_study_days": (("user_id", "day"),),
    "user_stats": (("user_id",),),
    "user_word_totals": (("user_id", "word_id"),),
    "user_daily_activity": (("user_id", "day"),),
    # user_words 改增量同步后必须按 (user_id, word_id) 去重，否则每轮都会插新行
    "user_words": (("user_id", "word_id"),),
}

# 只同步 APP 真正读取的列：words_answer_records 是全库最大表（17 万行），
# 下面 5 列全项目无人读取，裁掉后首次全量实测 6838KB -> 4671KB（压缩后，省 32%）。
# 未用列：question_uid / attempt_count / wrong_attempts / is_timeout / end_reason
# record_id 是主键必须保留，否则增量写入会无法覆盖旧行。
SYNC_COLUMN_SUBSET = {
    "words_answer_records": (
        "record_id", "user_id", "word_id", "answer_time",
        "is_correct", "duration", "used_clue",
    ),
}

# 全量同步表（数据量小，覆盖式）
# user_stats / user_study_days 很小（514 行约 4KB），每次覆盖最省事
FULL_TABLES = ["users", "grades", "volumes", "units", "user_stats", "user_study_days"]

# 派生诊断表：APP 页面一张都不读，只是算法诊断/核对用。
# 实测每次同步占 79KB（user_word_totals 64KB + user_daily_activity 15KB），
# 改成首次/重建或超过 7 天才拉一次。
DIAG_TABLES = ["user_word_totals", "user_daily_activity"]
DIAG_REFRESH_DAYS = 7

# 时间戳增量同步表: 表名 -> 时间戳字段
# user_words 没有 updated_at，用五档算法的判定时间 tier_eval_upto 做增量；
# NULL 表示该词从未参与判定（内容不会变），由每周整表校准兜底。
INCR_TABLES = {
    "questions": "created_at",
    "words": "updated_at",
    "words_answer_records": "answer_time",
    "user_chinese_culture_answer_history": "answer_time",
    "user_chinese_culture_questions_history": "date",
    "user_chinese_culture_answer_summary": "last_answer_time",
    "chinese_sentences_history": "answer_time",
    "user_word_daily": "day",
    "user_words": "tier_eval_upto",
}

# 增量表每隔 N 天整表校准一次（补 NULL 时间戳的行 + 云端已删除的行）
INCR_FULL_REFRESH_DAYS = {"user_words": 7}

ALL_TABLES = FULL_TABLES + DIAG_TABLES + list(INCR_TABLES.keys())

# 本地需要建的索引（加速统计页查询）
LOCAL_INDEXES = [
    ("words_answer_records", "answer_time"),
    ("words_answer_records", "user_id"),
    ("words_answer_records", "word_id"),
    ("words", "unit_id"),
    ("words", "updated_at"),
    ("units", "volume_id"),
    ("volumes", "grade_id"),
    ("questions", "created_at"),
    ("user_chinese_culture_answer_history", "answer_time"),
    ("user_chinese_culture_answer_history", "user_id"),
    ("user_chinese_culture_questions_history", "date"),
    ("user_chinese_culture_answer_summary", "user_id"),
    ("user_chinese_culture_answer_summary", "last_answer_time"),
    ("chinese_sentences_history", "answer_time"),
    ("chinese_sentences_history", "user_id"),
    # 英语五档 / 日聚合 / 学习日 / 用户统计
    ("user_word_daily", "user_id"),
    ("user_word_daily", "word_id"),
    ("user_word_daily", "day"),
    ("user_words", "user_id"),
    ("user_words", "word_id"),
    ("user_words", "mastery_status"),
    ("user_words", "next_check_at"),
    ("user_study_days", "user_id"),
    ("user_stats", "user_id"),
    ("user_word_totals", "user_id"),
    ("user_word_totals", "word_id"),
    ("user_word_totals", "last_at"),
    ("user_daily_activity", "user_id"),
    ("user_daily_activity", "day"),
    # 管理后台大表时间索引（加速ORDER BY查询）
    ("score_record", "score_time"),
    ("score_record", "user_id"),
    ("reward_histories", "awarded_at"),
    ("reward_histories", "user_id"),
    ("reward_distribution", "created_at"),
    ("reward_distribution", "user_id"),
    ("item_operation_history", "operation_time"),
    ("item_operation_history", "user_id"),
    ("admin_operation_logs", "operation_time"),
    # 礼包配置与增量同步索引
    ("gift_pack_rules", "gift_item_id"),
    ("gift_pack_rules", "drop_item_id"),
    ("items", "category"),
    # 辞海配置与题库索引
    ("chinese_mode_config", "mode_id"),
    ("materials", "type"),
]

_lock = threading.Lock()


def _local_db_path():
    return str(get_app_dir() / LOCAL_DB_NAME)


def _state_path():
    return str(get_app_dir() / SYNC_STATE_FILE)


def _schema_cache_path():
    return str(get_app_dir() / SCHEMA_CACHE_FILE)


# ---------- 状态 / 缓存 ----------
def _load_state():
    try:
        with open(_state_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state(state):
    try:
        with open(_state_path(), "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
    except Exception:
        pass


def _load_schema_cache():
    """加载表结构缓存，返回 {table: [(name,type,pk),...]} 或 None"""
    try:
        with open(_schema_cache_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("_version") != SCHEMA_CACHE_VERSION:
            print("[sync] 表结构缓存版本已过期，重新拉取")
            return None
        cached_at = data.get("_cached_at", "")
        if cached_at:
            dt = datetime.datetime.fromisoformat(cached_at)
            if (datetime.datetime.now() - dt).total_seconds() < SCHEMA_CACHE_TTL_HOURS * 3600:
                return {k: v for k, v in data.items() if not k.startswith("_")}
    except Exception:
        pass
    return None


# ---------- 公共小工具 ----------
def _select_sql(table, where="", order=""):
    """拼表查询：大表只取 APP 用到的列，其余表 SELECT *"""
    cols = SYNC_COLUMN_SUBSET.get(table)
    base = f'SELECT * FROM "{table}"' if not cols else (
        "SELECT " + ",".join(f'"{c}"' for c in cols) + f' FROM "{table}"'
    )
    return " ".join(p for p in (base, where, order) if p)


def _parse_ts(value):
    """把 'YYYY-MM-DD HH:MM:SS' 解析成 datetime，失败返回 None"""
    try:
        return datetime.datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _days_since(value):
    """距给定时间过了多少天；没记录/解析失败算很久以前"""
    dt = _parse_ts(value) if value else None
    if not dt:
        return 99999.0
    return (datetime.datetime.now() - dt).total_seconds() / 86400.0


def _save_schema_cache(schemas):
    try:
        data = dict(schemas)
        data["_cached_at"] = datetime.datetime.now().isoformat()
        data["_version"] = SCHEMA_CACHE_VERSION
        with open(_schema_cache_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception:
        pass


# ---------- 表结构 ----------
def _get_table_schema(turso, table):
    """从云端查询表结构，返回 [(name, type, pk), ...]"""
    rows = turso.fetch_all(f"PRAGMA table_info({table})")
    if not rows:
        return None
    # Turso HTTP API 返回的值都是字符串，pk 必须转 int，否则 "0" 也是 truthy
    return [(r["name"], r["type"], int(r["pk"]) if r["pk"] is not None else 0) for r in rows]


def _get_all_schemas(turso, force_refresh=False):
    """获取所有表结构，优先用缓存，缓存失效时批量请求（1次HTTP拉全部PRAGMA）"""
    if not force_refresh:
        cached = _load_schema_cache()
        if cached and set(cached.keys()) == set(ALL_TABLES):
            print(f"[sync] 表结构使用缓存（{len(cached)}张表）")
            return cached
    print(f"[sync] 批量获取 {len(ALL_TABLES)} 张表结构...")
    # 批量PRAGMA查询，1次HTTP请求
    statements = [(f"PRAGMA table_info({t})", []) for t in ALL_TABLES]
    try:
        results = turso.fetch_many(statements)
    except Exception as e:
        print(f"[sync] 批量获取表结构失败: {e}，降级为逐个查询")
        results = None
    schemas = {}
    if results:
        for idx, t in enumerate(ALL_TABLES):
            rows = results[idx] if idx < len(results) else None
            if rows:
                schemas[t] = [(r["name"], r["type"], int(r["pk"]) if r["pk"] is not None else 0) for r in rows]
    else:
        # 降级：逐个查询
        for t in ALL_TABLES:
            s = _get_table_schema(turso, t)
            if s:
                schemas[t] = s
    if schemas:
        _save_schema_cache(schemas)
    print(f"[sync] 获取到 {len(schemas)}/{len(ALL_TABLES)} 张表结构")
    return schemas


# ---------- 建表 / 索引 ----------
def _create_table_sql(conn, table, schema):
    """按云端 schema 建一张本地表"""
    cols = []
    pk_cols = [name for name, _ctype, pk in schema if pk]
    for name, ctype, pk in schema:
        col_def = f'"{name}" {ctype}'
        # 单列主键才在列定义里加 PRIMARY KEY；复合主键用表级约束
        if pk and len(pk_cols) == 1:
            col_def += " PRIMARY KEY"
        cols.append(col_def)
    if len(pk_cols) > 1:
        pk_str = ", ".join([f'"{c}"' for c in pk_cols])
        cols.append(f"PRIMARY KEY ({pk_str})")
    conn.execute(f'CREATE TABLE "{table}" ({", ".join(cols)})')


def _local_pk_names(conn, table):
    return [
        r[1]
        for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        if r[5]
    ]


def _rebuild_table_local(conn, table, schema):
    """云端主键结构变化时重建本地表，保留旧数据中云端仍存在的业务列"""
    tmp = f"__sync_rebuild_{table}"
    conn.execute(f'DROP TABLE IF EXISTS "{tmp}"')
    _create_table_sql(conn, tmp, schema)

    old_info = {
        r[1]: (r[2], r[5])
        for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    }
    old_pk = [name for name, (_ctype, pk) in old_info.items() if pk]
    cloud_pk = {name for name, _ctype, pk in schema if pk}
    copy_cols = [
        name for name, _ctype, _pk in schema
        if name in old_info and name not in cloud_pk
    ]
    if copy_cols:
        col_str = ", ".join([f'"{c}"' for c in copy_cols])
        conn.execute(
            f'INSERT INTO "{tmp}" ({col_str}) SELECT {col_str} FROM "{table}"'
        )

    conn.execute(f'DROP TABLE "{table}"')
    conn.execute(f'ALTER TABLE "{tmp}" RENAME TO "{table}"')
    print(f"[sync] {table}: 主键由 {old_pk} 改为 {list(cloud_pk)}，保留 {len(copy_cols)} 个旧业务列")


def _ensure_unique_keys(conn, table):
    """云端 UNIQUE 约束在本地用唯一索引补偿，防止增量 UPSERT 产生重复业务键"""
    for cols in SYNC_UNIQUE_KEYS.get(table, ()):
        idx_name = "ux_" + table + "_" + "_".join(cols)
        col_str = ", ".join([f'"{c}"' for c in cols])
        try:
            conn.execute(
                f'CREATE UNIQUE INDEX IF NOT EXISTS "{idx_name}" ON "{table}"({col_str})'
            )
        except Exception as e:
            # 历史库可能已经有重复业务键（改动前是全量覆盖，没有唯一约束），
            # 先去重再建索引，否则增量 UPSERT 会一直插重复行
            print(f"[sync] {table}: 唯一索引 {cols} 创建失败({e})，尝试去重后重建")
            try:
                conn.execute(
                    f'DELETE FROM "{table}" WHERE rowid NOT IN '
                    f'(SELECT MAX(rowid) FROM "{table}" GROUP BY {col_str})'
                )
                conn.commit()
                conn.execute(
                    f'CREATE UNIQUE INDEX IF NOT EXISTS "{idx_name}" ON "{table}"({col_str})'
                )
                print(f"[sync] {table}: 去重后唯一索引已建立")
            except Exception as e2:
                print(f"[sync] {table}: 唯一索引重建仍失败: {e2}")


def _create_table_local(conn, table, schema):
    """建表 + 主键变化重建 + 缺列 ADD COLUMN；返回是否重建过"""
    rebuilt = False
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        [table],
    ).fetchone()
    cloud_pk = [name for name, _ctype, pk in schema if pk]
    if exists:
        local_pk = _local_pk_names(conn, table)
        if local_pk != cloud_pk:
            print(f"[sync] {table}: 主键不同 云端={cloud_pk} 本地={local_pk}，重建本地表")
            _rebuild_table_local(conn, table, schema)
            rebuilt = True
    else:
        _create_table_sql(conn, table, schema)
        # 新建的空表必须整表拉一次，否则增量只能补到最近几天的数据
        print(f"[sync] {table}: 本地新建表，本轮整表拉取")
        rebuilt = True

    # 对齐缺列
    try:
        local_info = {
            r[1]: (r[2], r[5])
            for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        }
        local_cols = set(local_info)
        cloud_cols = {name for name, _ctype, _pk in schema}
        extra_cols = local_cols - cloud_cols
        if extra_cols:
            # 只告警不删除：可能是历史业务列或用户数据，不能为了“干净”自动 DROP
            print(f"[sync] {table}: 本地存在云端没有的列 {sorted(extra_cols)}（保留，不自动删除）")
        if table in NEW_SYNC_TABLES:
            meta_cols = {c.lower() for c in cloud_cols} & SYNC_META_COLUMNS
            if meta_cols:
                print(f"[sync] {table}: 检测到同步辅助字段 {sorted(meta_cols)}，不是 APP 业务字段")
        for name, ctype, pk in schema:
            if name in local_info:
                local_type, local_pk = local_info[name]
                if local_type and ctype and local_type.lower() != ctype.lower():
                    print(f"[sync] {table}.{name}: 类型不同 云端={ctype} 本地={local_type}（SQLite 动态类型，保留本地）")
                if pk and local_pk != pk:
                    print(f"[sync] {table}.{name}: 主键标记不同 云端={pk} 本地={local_pk}")
            elif pk:
                print(f"[sync] {table}.{name}: 本地缺主键列，无法用 ADD COLUMN 自动补，需重建表")
            else:
                conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {ctype}')
                print(f"[sync] {table}: 新增列 {name}")
    except Exception as e:
        print(f"[sync] {table}: 表结构对齐失败: {e}")
    _ensure_unique_keys(conn, table)
    return rebuilt


def _refresh_table_schema(turso, conn, table, schemas):
    """缓存里的字段落后于云端时，立即重查该表并补本地列"""
    fresh = _get_table_schema(turso, table)
    if fresh:
        schemas[table] = fresh
        _create_table_local(conn, table, fresh)
        print(f"[sync] {table}: 云端字段已变化，已刷新表结构并补列")
    return fresh


def _align_schema_with_rows(turso, conn, table, rows, schema, schemas):
    """SELECT * 返回了缓存 schema 没有的字段时，刷新 schema 后再写入，避免丢字段"""
    if not rows or not schema:
        return schema
    row_cols = set(rows[0].keys())
    schema_cols = {s[0] for s in schema}
    missing = row_cols - schema_cols
    if not missing:
        return schema
    print(f"[sync] {table}: 数据里出现未缓存字段 {sorted(missing)}，刷新表结构")
    return _refresh_table_schema(turso, conn, table, schemas) or schema


# ---------- 大表重试 ----------
# 单次批量响应里，user_word_daily（7 万行）/ words_answer_records（17 万行）
# 可能把 hrana 响应内存打满（Resource exhausted）导致整表被跳过。
# 重试策略：已知大表的整表查询直接按年分片拉取；其余表先单表重试一次。
_CHUNK_DATE_COL = {
    "user_word_daily": "day",
    "words_answer_records": "answer_time",
}


def _fetch_table_retry(turso, table, sql, args):
    date_col = _CHUNK_DATE_COL.get(table)
    is_full = " where " not in sql.lower()
    # 已知大表的整表查询直接分片，避免再触发一次超大响应
    if not (date_col and is_full):
        try:
            rows = turso.fetch_all(sql, args)
            print(f"[sync] {table}: 单表重试成功 {len(rows)} 行")
            return rows
        except Exception as e:
            print(f"[sync] {table}: 单表重试失败: {e}")
            return None

    try:
        rng = turso.fetch_one(f'SELECT MIN("{date_col}") mn, MAX("{date_col}") mx FROM "{table}"')
        mn = str((rng or {}).get("mn") or "")[:4]
        mx = str((rng or {}).get("mx") or "")[:4]
        if not (mn.isdigit() and mx.isdigit()):
            return None
        out = []
        for year in range(int(mn), int(mx) + 1):
            part = turso.fetch_all(
                _select_sql(
                    table,
                    f'WHERE "{date_col}" >= ? AND "{date_col}" < ?',
                ),
                [f"{year}-01-01", f"{year + 1}-01-01"],
            )
            print(f"[sync] {table}: 分片 {year} 年 {len(part)} 行")
            out.extend(part)
        return out
    except Exception as e:
        print(f"[sync] {table}: 分片拉取失败: {e}")
        return None


def _ensure_local_indexes(conn):
    """创建本地索引（加速统计查询），已存在则跳过"""
    for table, col in LOCAL_INDEXES:
        idx_name = f"idx_{table}_{col}"
        try:
            conn.execute(f'CREATE INDEX IF NOT EXISTS "{idx_name}" ON "{table}"("{col}")')
        except Exception:
            pass
    conn.commit()


# ---------- UPSERT ----------
def _upsert_rows(conn, table, rows, schema):
    if not rows or not schema:
        return 0
    col_names = [s[0] for s in schema]
    placeholders = ",".join(["?"] * len(col_names))
    col_str = ",".join([f'"{c}"' for c in col_names])
    sql = f'INSERT OR REPLACE INTO "{table}" ({col_str}) VALUES ({placeholders})'
    batch = [[row.get(c) for c in col_names] for row in rows]
    conn.executemany(sql, batch)
    conn.commit()
    return len(rows)


def _replace_rows(conn, table, rows, schema):
    """覆盖式写入：先DELETE全表，再INSERT（用于全量小表）
    安全保护：云端返回空列表但本地有数据时，不DELETE，保留旧数据防止误删。
    """
    if not schema:
        return 0
    # 安全保护：空结果时检查本地是否有数据，防止查询异常导致误删
    if not rows:
        try:
            local_cnt = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        except Exception:
            local_cnt = 0
        if local_cnt > 0:
            print(f"[sync][WARN] {table}: 云端返回0行但本地有{local_cnt}行，疑似查询异常，保留本地数据不覆盖")
            return 0
        # 本地也为空，无需DELETE
        return 0
    conn.execute(f'DELETE FROM "{table}"')
    return _upsert_rows(conn, table, rows, schema)


# ---------- 云端字段迁移（一次性） ----------
_cloud_migrated = False

def migrate_cloud_add_sync_enabled():
    """在云端users表添加sync_enabled字段（一次性，幂等）"""
    global _cloud_migrated
    if _cloud_migrated:
        return True
    try:
        from database import TursoClient
        turso = TursoClient()
        # 先检查字段是否已存在
        cols = turso.fetch_all("PRAGMA table_info(users)") or []
        has_col = any(c.get('name') == 'sync_enabled' for c in cols)
        if not has_col:
            turso.execute("ALTER TABLE users ADD COLUMN sync_enabled INTEGER DEFAULT 1")
            print("[sync] 云端users表已添加 sync_enabled 字段")
        _cloud_migrated = True
        return True
    except Exception as e:
        print(f"[sync] 云端迁移失败: {e}")
        return False


def ensure_local_sync_enabled_column():
    """确保本地users表有sync_enabled字段（从云端同步后应该已有，这里做兜底）"""
    try:
        conn = sqlite3.connect(_local_db_path())
        cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "sync_enabled" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN sync_enabled INTEGER DEFAULT 1")
            conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"[sync] ensure_local_sync_enabled_column fail: {e}")
        return False


def get_user_sync_enabled(user_id):
    """查询用户是否开启登录同步（从本地读取，默认开启）"""
    try:
        ensure_local_sync_enabled_column()
        conn = sqlite3.connect(_local_db_path())
        row = conn.execute("SELECT sync_enabled FROM users WHERE user_id=?", [user_id]).fetchone()
        conn.close()
        if row is None:
            return True
        return bool(row[0]) if row[0] is not None else True
    except Exception:
        return True


# ---------- 作答表对账 ----------
def _reconcile_answer_records(conn, turso, schema, max_days=20):
    """本地作答表按云端为准对账，只处理“本地明显多出来”的日子。

    判定：某天本地记录数 > 该天 user_word_daily.attempts。
    attempts 是提交次数（重试会累加），正常一定 >= 当天题数；
    反过来只可能是云端删过记录（如 2026-11-19 去重迁移），本地还留着旧行。
    命中的日子才向云端拉当天的 record_id 重写，健康状态下 0 次额外请求。
    """
    if not schema:
        return 0
    try:
        local = conn.execute(
            "SELECT user_id, substr(answer_time,1,10) d, COUNT(*) c "
            "FROM words_answer_records "
            "WHERE answer_time IS NOT NULL AND length(answer_time) >= 10 "
            "GROUP BY user_id, d").fetchall()
        daily = {(r[0], r[1]): int(r[2] or 0) for r in conn.execute(
            "SELECT user_id, day, SUM(attempts) FROM user_word_daily "
            "WHERE day IS NOT NULL GROUP BY user_id, day").fetchall()}
    except Exception as e:
        print(f"[sync] 作答对账预检失败: {e}")
        return 0

    # 当天/昨天的数据可能还在写入，不动
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=2)).strftime("%Y-%m-%d")
    suspects = [(uid, day) for uid, day, cnt in local
                if day and day < cutoff and int(cnt) > daily.get((uid, day), 0)]
    if not suspects:
        return 0
    if len(suspects) > max_days:
        print(f"[sync] 待对账 {len(suspects)} 天，本轮先处理 {max_days} 天，其余下轮继续")

    fixed = 0
    for uid, day in suspects[:max_days]:
        try:
            nxt = (datetime.datetime.strptime(day, "%Y-%m-%d")
                   + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
            rows = turso.fetch_all(
                _select_sql("words_answer_records",
                            'WHERE "user_id" = ? AND "answer_time" >= ? AND "answer_time" < ?'),
                [uid, day, nxt])
        except Exception as e:
            print(f"[sync] 对账拉取失败 {uid}/{day}: {e}")
            continue
        if rows is None:
            # 查询异常时绝不能当成“云端这天没数据”去删本地
            print(f"[sync] 对账跳过 {uid}/{day}: 云端未返回结果")
            continue
        try:
            conn.execute(
                "DELETE FROM words_answer_records "
                "WHERE user_id=? AND substr(answer_time,1,10)=?", [uid, day])
            if rows:
                _upsert_rows(conn, "words_answer_records", rows, schema)
            conn.commit()
            fixed += 1
            print(f"[sync] 作答对账 {uid}/{day}: 本地多出，按云端重写 {len(rows)} 行")
        except Exception as e:
            conn.rollback()
            print(f"[sync] 对账写入失败 {uid}/{day}: {e}")
    return fixed


# ---------- 主同步 ----------
def recompute_local_tiers(conn, now=None, user_id=None):
    """
    在手机端本地重算五档（与桌面端共用同一份 tier_engine）。

    为什么手机也要算：桌面端不打开时，云端 user_words 就是旧快照，
    只读端的档位会一直停在上次判定那天。这里用本地已同步的全部作答
    重算一遍并写本地表，保证"只看手机"时档位也是最新的。

    只写本地 user_words，不回写云端（云端由桌面端负责）。
    返回 (重算词数, 耗时秒)。
    """
    import time as _t
    t0 = _t.time()
    try:
        import tier_engine as _te
    except Exception as e:
        print(f"[tier] 引擎不可用，跳过本地重算: {e}")
        return 0, 0.0
    if now is None:
        now = datetime.datetime.now()

    cols = {r[1] for r in conn.execute("PRAGMA table_info(user_words)")}
    need = {"mastery_status", "mastery_score"}
    if not need.issubset(cols):
        print("[tier] 本地 user_words 缺档位列，跳过")
        return 0, 0.0
    set_parts = ["mastery_status = ?", "mastery_score = ?"]
    if "tier_a" in cols:
        set_parts.append("tier_a = ?")
    if "tier_gap" in cols:
        set_parts.append("tier_gap = ?")
    if "next_check_at" in cols:
        set_parts.append("next_check_at = ?")
    if "consecutive_fail" in cols:
        set_parts.append("consecutive_fail = ?")
    if "tier_eval_upto" in cols:
        set_parts.append("tier_eval_upto = ?")
    sql = "UPDATE user_words SET " + ", ".join(set_parts) + " WHERE user_id = ? AND word_id = ?"

    # 设备时间校准：手机时钟比真实时间慢时，F 项会被算成“很久没练”，
    # 全库分数一起虚低、大批词掉回初始期。用最后一题的作答时间兜底下限。
    try:
        _row = conn.execute(
            "SELECT MAX(answer_time) FROM words_answer_records"
            + (" WHERE user_id = ?" if user_id is not None else ""),
            ((user_id,) if user_id is not None else ())).fetchone()
        _last = _te._as_dt(_row[0]) if _row and _row[0] else None
        if _last and _last > now:
            print(f"[tier] 设备时间 {now:%Y-%m-%d %H:%M} 早于最后作答 {_last:%Y-%m-%d %H:%M}，"
                  f"按最后作答时刻计算")
            now = _last
    except Exception:
        pass
    if user_id is None:
        uids = [r[0] for r in conn.execute(
            "SELECT DISTINCT user_id FROM words_answer_records")]
    else:
        uids = [user_id]

    total = 0
    ev = {}
    for uid in uids:
        ev.clear()
        for r in conn.execute(
                "SELECT word_id, answer_time, is_correct, COALESCE(used_clue,0) "
                "FROM words_answer_records WHERE user_id = ? "
                "ORDER BY word_id, answer_time", (uid,)):
            dt = _te._as_dt(r[1])
            if dt is None:
                continue
            ev.setdefault(int(r[0]), []).append(
                (dt, _te._truthy(r[2]), _te._truthy(r[3])))
        if not ev:
            continue
        stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        rows = []
        for wid, events in ev.items():
            res = _te.evaluate(events, now)
            vals = [res["tier"], res["score"]]
            if "tier_a" in cols:
                vals.append(round(res["A"], 4))
            if "tier_gap" in cols:
                vals.append(int(res["gap"]))
            if "next_check_at" in cols:
                vals.append(res["next_check_at"])
            if "consecutive_fail" in cols:
                vals.append(int(res["streak"]))
            if "tier_eval_upto" in cols:
                vals.append(stamp)
            vals.extend([uid, wid])
            rows.append(tuple(vals))
        conn.executemany(sql, rows)
        conn.commit()
        total += len(rows)
    cost = _t.time() - t0
    # 刚算完就清 5 分钟缓存，否则同步后进页面还会看到上一轮的旧档位
    try:
        from pages.word_scoring import clear_score_cache
        for uid in uids:
            clear_score_cache(uid)
    except Exception:
        pass
    print(f"[tier] 本地重算完成：{total} 词，{cost:.2f}s，引擎 {_te.TIER_ENGINE_VERSION}")
    return total, cost


def sync_to_local(timeout=120, force_refresh_schema=False):
    """
    同步云端数据到本地SQLite（批量请求版）
    - 批量拉取全部同步表（表结构额外 1 次请求，命中缓存时省掉）
    - 表结构缓存 + 字段变化自动刷新，避免云端加列后被静默丢弃
    - 小表覆盖式（DELETE+INSERT）；大表按时间戳增量；user_words 按 tier_eval_upto 增量
    - 诊断派生表（user_word_totals / user_daily_activity）7 天拉一次
    - 自动建本地索引
    - 查询失败的表跳过写入，保留旧数据
    """
    print("[sync] === 开始同步 ===")
    with _lock:
        conn = None
        try:
            print("[sync] 步骤1: 云端字段迁移检查...")
            migrate_cloud_add_sync_enabled()
            print("[sync] 步骤2: 本地表结构检查...")
            ensure_local_sync_enabled_column()
            turso = TursoClient()
            conn = sqlite3.connect(_local_db_path())
            state = _load_state()
            last_sync = state.get("last_sync", "2000-01-01 00:00:00")
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"[sync] 上次同步: {last_sync}")

            # 1. 获取表结构（缓存优先）
            print("[sync] 步骤3: 获取表结构...")
            schemas = _get_all_schemas(turso, force_refresh=force_refresh_schema)
            if not schemas:
                return False, "无法获取表结构"

            # 2. 建表（主键结构变化的表会重建，并强制本轮全量拉取）
            rebuild_tables = set()
            for table in ALL_TABLES:
                if table in schemas:
                    if _create_table_local(conn, table, schemas[table]):
                        rebuild_tables.add(table)

            # 3. 构建批量SQL（1次请求拉全部表）
            first_sync = last_sync.startswith("2000-01-01")
            now_dt = datetime.datetime.now()
            diag_due = _days_since(state.get("diag_sync_at")) >= DIAG_REFRESH_DAYS
            uw_full_due = _days_since(state.get("user_words_full_at")) >= INCR_FULL_REFRESH_DAYS.get("user_words", 7)

            statements = []
            table_order = []   # (table, mode) mode: full / incr
            full_pulled = set()

            def add_stmt(table, sql, args, mode):
                statements.append((sql, args))
                table_order.append((table, mode))
                if mode == "full":
                    full_pulled.add(table)

            for table in FULL_TABLES:
                if table not in schemas:
                    # 云端没有这张表（不同版本的库）：不能把 SELECT 发进批量，
                    # 否则整批请求可能一起失败
                    continue
                add_stmt(table, _select_sql(table), [], "full")

            # 诊断派生表：7 天才拉一次（页面不读，纯诊断）
            if diag_due:
                for table in DIAG_TABLES:
                    if table in schemas:
                        add_stmt(table, _select_sql(table), [], "full")
                        print(f"[sync] {table}: 到期刷新（诊断表，{DIAG_REFRESH_DAYS}天一次）")

            for table, ts_field in INCR_TABLES.items():
                if table not in schemas:
                    continue
                # 本地主键重建过 / 首次同步 / user_words 到期校准：整表拉
                if table in rebuild_tables or first_sync or (table == "user_words" and uw_full_due):
                    add_stmt(table, _select_sql(table), [], "full")
                    continue
                schema = schemas.get(table, [])
                col_names = [s[0] for s in schema]
                if table == "user_word_daily" and "day" in col_names:
                    # 这条查询只按 day 过滤，依赖云端单列索引 idx_uwd_day(day)；
                    # 没有它云端会全表扫描整张日表（实测 7.7 万行），同步白白多读流量。
                    # 以桌面端 ensure_tier_schema 的 DDL 为准，App 端不需要也不能建云端索引。
                    # 按天增量：从上一次同步日前一天开始重拉，覆盖当天晚到/补写的行
                    try:
                        last_day = datetime.datetime.strptime(last_sync[:10], "%Y-%m-%d").date()
                        start_day = (last_day - datetime.timedelta(days=1)).isoformat()
                    except Exception:
                        start_day = last_sync[:10]
                    add_stmt(table, _select_sql(table, 'WHERE "day" >= ?', 'ORDER BY "day"'),
                             [start_day], "incr")
                elif table == "user_words" and ts_field in col_names:
                    # 正常同步：只拉最近 2 天内被判定过的词（含 2 天重叠，防时钟偏差漏行）
                    try:
                        since_dt = datetime.datetime.strptime(last_sync[:19], "%Y-%m-%d %H:%M:%S")
                    except Exception:
                        since_dt = now_dt
                    start_ts = (since_dt - datetime.timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
                    add_stmt(table, _select_sql(table, f'WHERE "{ts_field}" > ?', f'ORDER BY "{ts_field}"'),
                             [start_ts], "incr")
                elif ts_field in col_names:
                    add_stmt(table, _select_sql(table, f'WHERE "{ts_field}" > ?', f'ORDER BY "{ts_field}"'),
                             [last_sync], "incr")
                else:
                    add_stmt(table, _select_sql(table), [], "full")

            # 4. 单次批量请求
            print(f"[sync] 批量请求 {len(statements)} 张表...")
            all_rows = turso.fetch_many(statements)

            # 4.1 批量里个别表可能因单次响应过大失败（如 user_word_daily 全量 7 万行），
            #     单表重试/按年分片，避免整张表被跳过导致本地长期缺数据
            for i, rows in enumerate(all_rows):
                if rows is None and i < len(statements):
                    sql, args = statements[i]
                    tbl = table_order[i][0]
                    print(f"[sync] {tbl}: 批量失败，单表重试...")
                    all_rows[i] = _fetch_table_retry(turso, tbl, sql, args)

            # 5. 串行写入（查询失败的表跳过，保留旧数据）
            total = 0
            ok_tables = set()
            ans_added = 0        # 本轮新写入的作答行，用于决定要不要重算档位
            for idx, (table, mode) in enumerate(table_order):
                rows = all_rows[idx] if idx < len(all_rows) else None
                if rows is None:
                    print(f"[sync] {table}: 查询失败，跳过写入（保留旧数据）")
                    continue
                schema = schemas.get(table)
                if not schema:
                    continue
                schema = _align_schema_with_rows(turso, conn, table, rows, schema, schemas)
                if mode == "full":
                    cnt = _replace_rows(conn, table, rows, schema)
                    print(f"[sync] {table}: {cnt} 行 (全量覆盖)")
                else:
                    cnt = _upsert_rows(conn, table, rows, schema)
                    print(f"[sync] {table}: {cnt} 行 (增量)")
                total += cnt
                ok_tables.add(table)
                if table == "words_answer_records":
                    ans_added = cnt

            # 6. 建本地索引
            _ensure_local_indexes(conn)
            _save_schema_cache(schemas)

            # 6.1 作答表对账：云端删过的记录本地不会自动消失，按天补删
            try:
                _reconcile_answer_records(
                    conn, turso, schemas.get("words_answer_records"),
                    max_days=20)
            except Exception as e:
                print(f"[sync] 作答对账跳过: {e}")

            # 6.2 本地重算五档：桌面端不开时，云端就是旧快照，
            #     这里用刚同步下来的作答在手机上自己算一遍（同一份 tier_engine）
            #     两个前置条件，缺一不重算：
            #       ① 作答表本轮必须真的拉成功，否则本地是旧作答，
            #          重算会把刚同步到的档位用旧数据覆盖掉，越算越错；
            #       ② 要么本轮有新作答，要么今天还没算过、或引擎版本换了
            #          （分数里的 F 项按天衰减，跨天必须重算；同日重复同步可省 3 秒）。
            try:
                import tier_engine as _te_ver
                cur_ver = _te_ver.TIER_ENGINE_VERSION
            except Exception:
                cur_ver = ""
            today = now_str[:10]
            fresh_enough = (ans_added > 0
                            or state.get("tier_calc_day") != today
                            or state.get("tier_calc_ver") != cur_ver)
            if "words_answer_records" not in ok_tables:
                print("[sync] 作答表本轮未更新，跳过本地重算（保留云端同步来的档位）")
            elif not fresh_enough:
                print(f"[sync] 今天({today})已重算过且无新作答，跳过本地重算")
            else:
                try:
                    recompute_local_tiers(conn)
                    state["tier_calc_day"] = today
                    state["tier_calc_ver"] = cur_ver
                except Exception as e:
                    print(f"[sync] 本地重算档位跳过: {e}")

            # 7. 记录各类拉取时间（只记成功的，失败下轮会重试）
            if diag_due and all(t in ok_tables for t in DIAG_TABLES if t in schemas):
                state["diag_sync_at"] = now_str
            if "user_words" in full_pulled and "user_words" in ok_tables:
                state["user_words_full_at"] = now_str

            state["last_sync"] = now_str
            _save_state(state)
            return True, f"同步完成，共写入 {total} 行"
        except Exception as e:
            return False, f"同步失败: {e}"
        finally:
            if conn is not None:
                conn.close()


def force_full_sync(timeout=120):
    """强制全量同步（忽略增量时间戳，刷新表结构缓存，批量请求）"""
    with _lock:
        conn = None
        try:
            turso = TursoClient()
            conn = sqlite3.connect(_local_db_path())
            schemas = _get_all_schemas(turso, force_refresh=True)

            statements = [(_select_sql(t), []) for t in ALL_TABLES if t in schemas]
            fetch_tables = [t for t in ALL_TABLES if t in schemas]
            all_rows = turso.fetch_many(statements)
            # 个别大表单次响应失败时单表重试/按年分片
            for i, rows in enumerate(all_rows):
                if rows is None and i < len(statements):
                    tbl = fetch_tables[i]
                    print(f"[sync-full] {tbl}: 批量失败，单表重试...")
                    all_rows[i] = _fetch_table_retry(turso, tbl, statements[i][0], [])

            total = 0
            ok_tables = set()
            for idx, table in enumerate(fetch_tables):
                if table not in schemas:
                    continue
                rows = all_rows[idx] if idx < len(all_rows) else None
                if rows is None:
                    print(f"[sync-full] {table}: 查询失败，跳过")
                    continue
                schema = _align_schema_with_rows(turso, conn, table, rows, schemas[table], schemas)
                _create_table_local(conn, table, schema)
                cnt = _replace_rows(conn, table, rows, schema)
                total += cnt
                ok_tables.add(table)
                print(f"[sync-full] {table}: {cnt} 行")

            _ensure_local_indexes(conn)
            _save_schema_cache(schemas)
            # 全量是覆盖式写入：云端 user_words 可能是旧快照，
            # 覆盖完必须用本地作答重算一遍，否则档位会被拉回旧值
            if "words_answer_records" in ok_tables:
                try:
                    recompute_local_tiers(conn)
                except Exception as e:
                    print(f"[sync-full] 本地重算档位跳过: {e}")
            else:
                print("[sync-full] 作答表未拉到，跳过本地重算")
            state = _load_state()
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            state["last_sync"] = now_str
            # 全量拉过就重置两类定时刷新，避免紧接着又重复拉一遍
            state["diag_sync_at"] = now_str
            state["user_words_full_at"] = now_str
            _save_state(state)
            return True, f"全量同步完成，共写入 {total} 行（1次请求）"
        except Exception as e:
            return False, f"全量同步失败: {e}"
        finally:
            if conn is not None:
                conn.close()


class LocalSQLiteDB:
    """本地SQLite查询，兼容 TursoClient.fetch_all/fetch_one 接口"""

    _conn_cache = {}
    _conn_mtime = {}

    def __init__(self):
        self.db_path = _local_db_path()

    @property
    def available(self):
        return os.path.exists(self.db_path)

    def _conn(self):
        # 检测文件是否被替换（mtime 变化 → 清除旧连接）
        try:
            mtime = os.path.getmtime(self.db_path)
        except OSError:
            mtime = 0
        cached_mtime = LocalSQLiteDB._conn_mtime.get(self.db_path)
        if self.db_path in LocalSQLiteDB._conn_cache and cached_mtime != mtime:
            try:
                LocalSQLiteDB._conn_cache[self.db_path].close()
            except Exception:
                pass
            del LocalSQLiteDB._conn_cache[self.db_path]
            LocalSQLiteDB._conn_mtime.pop(self.db_path, None)

        if self.db_path not in LocalSQLiteDB._conn_cache:
            conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10)
            conn.row_factory = sqlite3.Row
            LocalSQLiteDB._conn_cache[self.db_path] = conn
            LocalSQLiteDB._conn_mtime[self.db_path] = mtime
        return LocalSQLiteDB._conn_cache[self.db_path]

    def fetch_all(self, sql, params=None):
        if not self.available:
            return []
        try:
            conn = self._conn()
            cur = conn.execute(sql, params or [])
            rows = [dict(r) for r in cur.fetchall()]
            return rows
        except Exception as e:
            print(f"[LocalSQLiteDB] fetch_all 失败: {e} | SQL: {sql[:120]}")
            return []

    def fetch_one(self, sql, params=None):
        rows = self.fetch_all(sql, params)
        return rows[0] if rows else None
