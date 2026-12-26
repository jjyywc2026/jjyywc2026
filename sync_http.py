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
        # v1.6.2：答题模式（easy/normal/jhms/hard/hell），按模式统计与核查用
        "answer_mode",
    ),
}

# 敏感列：不参与同步，本地库（含打包进 APK 的 assets 模板）永远拿不到密码哈希。
# APP 里没有任何页面读本地 users.password / out_password：登录走 auth.py 直连云端，
# 改密走 my.py 直连云端，后台重置走 pages/admin/users.py 直连云端。
# 用“排除”而不是“白名单”，云端以后加字段不会漏同步。
SYNC_COLUMN_EXCLUDE = {
    "users": ("password", "out_password"),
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

# ── 同步分两段：小表先到（登录秒开），大表按月分片后台补 ──────────────
# 大表：单次拉全量会到几十 MB / 十几万行，安卓进程内存和 60 秒请求超时都扛不住。
# 这里按时间列切成小片（每片默认 3 个月），每片单独一次请求、单独提交、单独落断点。
HEAVY_CHUNK_COL = {
    "words_answer_records": "answer_time",
    "user_chinese_culture_answer_history": "answer_time",
    "user_chinese_culture_questions_history": "date",
    "user_chinese_culture_answer_summary": "last_answer_time",
    "chinese_sentences_history": "answer_time",
    "user_word_daily": "day",
}
CHUNK_MONTHS = 3          # 每片几个月
# 小表：登录时先同步这些，用户立刻能看到掌握度/单词/统计
FAST_TABLES = [t for t in ALL_TABLES if t not in HEAVY_CHUNK_COL]

# 同步进度（页面可读，用来显示“正在同步 3/13”）
SYNC_PROGRESS = {
    "running": False, "phase": "", "table": "", "done": 0, "total": 0,
    "rows": 0, "message": "", "finished": False,
}


def sync_progress():
    """给 UI 读的进度快照"""
    return dict(SYNC_PROGRESS)


def _progress(**kw):
    SYNC_PROGRESS.update(kw)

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
def _select_sql(table, where="", order="", schema=None):
    """拼表查询：大表只取 APP 用到的列，敏感列（密码哈希）一律不取，其余表 SELECT *"""
    cols = SYNC_COLUMN_SUBSET.get(table)
    if not cols:
        excluded = SYNC_COLUMN_EXCLUDE.get(table)
        if excluded and schema:
            cols = [s[0] for s in schema if s[0] not in excluded]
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
def _scrub_excluded_columns(conn, table):
    """敏感列保险丝：即使某次同步把密码哈希带了下来，也立刻擦成空串（不写 NULL，
    本地 users.password 列历史上是 NOT NULL，写 NULL 会让整张表写入失败）"""
    excluded = SYNC_COLUMN_EXCLUDE.get(table)
    if not excluded:
        return
    try:
        exists = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
        cols = [c for c in excluded if c in exists]
        if not cols:
            return
        sets = ", ".join(f'"{c}" = \'\'' for c in cols)
        where = " OR ".join(f'("{c}" IS NOT NULL AND "{c}" <> \'\')' for c in cols)
        conn.execute(f'UPDATE "{table}" SET {sets} WHERE {where}')
        conn.commit()
    except Exception as e:
        print(f"[sync] {table}: 清空敏感列失败: {e}")


def _upsert_rows(conn, table, rows, schema):
    if not rows or not schema:
        return 0
    col_names = [s[0] for s in schema]
    excluded = set(SYNC_COLUMN_EXCLUDE.get(table, ()))
    placeholders = ",".join(["?"] * len(col_names))
    col_str = ",".join([f'"{c}"' for c in col_names])
    sql = f'INSERT OR REPLACE INTO "{table}" ({col_str}) VALUES ({placeholders})'
    batch = [
        [('' if c in excluded else row.get(c)) for c in col_names]
        for row in rows
    ]
    conn.executemany(sql, batch)
    conn.commit()
    _scrub_excluded_columns(conn, table)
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


# ---------- 大表分片同步 ----------
_DATE_ONLY_COLS = ("day", "date")


def _month_floor(dt):
    return dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _parse_any(value):
    """日期串或时间串都能解析（day/date 列只有日期）"""
    dt = _parse_ts(value)
    if dt:
        return dt
    try:
        return datetime.datetime.strptime(str(value)[:10], "%Y-%m-%d")
    except Exception:
        return None


def _add_months(dt, n):
    y, m = dt.year, dt.month - 1 + n
    y += m // 12
    m = m % 12 + 1
    return dt.replace(year=y, month=m, day=1)


def _ts_fmt(col):
    """日期列（day/date）只写日期，带时间列写完整时间——字符串比较才不会漏掉当月 1 号"""
    return "%Y-%m-%d" if col in _DATE_ONLY_COLS else "%Y-%m-%d %H:%M:%S"


def _write_raw(conn, table, cols, rows):
    """直接写 (cols, 值列表)：不构造 dict，几十万行时省一大截内存"""
    if not rows or not cols:
        return 0
    col_str = ",".join(f'"{c}"' for c in cols)
    ph = ",".join(["?"] * len(cols))
    conn.executemany(f'INSERT OR REPLACE INTO "{table}" ({col_str}) VALUES ({ph})', rows)
    return len(rows)


def _heavy_sync_table(turso, conn, table, schema, state):
    """按月分片拉一张大表，每片写完就落断点。返回 (写入行数, 是否已补齐)。

    首次补齐：从云端最早一条记录所在月开始，每 CHUNK_MONTHS 个月一片，
              写到当前月；state.heavy[表]["done_upto"] 记录已补到的月末。
    补齐之后：只拉时间列 > 上次水位的新行（很小），不再扫历史。
    中途被杀/断网：下次从 done_upto 接着补，不重头来。
    """
    col = HEAVY_CHUNK_COL[table]
    fmt = _ts_fmt(col)
    hw = state.setdefault("heavy", {}).setdefault(table, {})
    now = datetime.datetime.now()
    nxt_month = _add_months(_month_floor(now), 1)
    written = 0

    def _pull(where, args, order_col=None):
        sql = _select_sql(table, where, f'ORDER BY "{order_col or col}"')
        try:
            cols, rows = turso.fetch_rows_raw(sql, args)
        except Exception as e:
            print(f"[sync] {table}: 分片拉取失败 {args} -> {e}")
            return 0, False
        if not rows:
            return 0, True
        try:
            n = _write_raw(conn, table, cols, rows)
        except Exception as e:
            print(f"[sync] {table}: 分片写入失败，尝试刷新表结构后重试: {e}")
            try:
                fresh = _refresh_table_schema(turso, conn, table, state_schemas)
                if not fresh:
                    return 0, False
                conn.rollback()
                cols, rows = turso.fetch_rows_raw(sql, args)
                n = _write_raw(conn, table, cols, rows)
            except Exception as e2:
                print(f"[sync] {table}: 重试仍失败: {e2}")
                conn.rollback()
                return 0, False
        conn.commit()
        return n, True

    state_schemas = {table: schema}

    # 补齐模式
    if not hw.get("done_upto"):
        if not hw.get("start"):
            try:
                rng = turso.fetch_one(f'SELECT MIN("{col}") AS mn FROM "{table}"') or {}
            except Exception as e:
                print(f"[sync] {table}: 取最早时间失败 {e}")
                rng = {}
            mn = str(rng.get("mn") or "")
            start = _parse_any(mn) or now
            hw["start"] = _month_floor(start).strftime(fmt)
            _save_state(state)
        cursor = _parse_any(hw["start"])
        cursor = _month_floor(cursor) if cursor else _month_floor(now)
        while cursor < nxt_month:
            end = min(_add_months(cursor, CHUNK_MONTHS), nxt_month)
            n, ok = _pull(f'WHERE "{col}" >= ? AND "{col}" < ?',
                          [cursor.strftime(fmt), end.strftime(fmt)])
            if not ok:
                return written, False        # 保留已完成的分片，下次从断点续
            written += n
            _progress(table=table, rows=SYNC_PROGRESS.get("rows", 0) + n,
                      message=f"{table} 补齐到 {end.strftime(fmt)}，+{n} 行")
            hw["done_upto"] = end.strftime(fmt)
            _save_state(state)               # 断点：每片都落盘
            cursor = end
        hw["ts"] = now.strftime(fmt)
        _save_state(state)
        return written, True

    # 增量模式：带 2 天重叠（重拉不会产生重复行，靠主键/唯一索引覆盖）
    since = _parse_any(hw.get("ts")) or _parse_any(hw.get("done_upto")) or now
    overlap = (since - datetime.timedelta(days=2)).strftime(fmt)
    n, ok = _pull(f'WHERE "{col}" >= ?', [overlap])
    if not ok:
        return written, False
    written += n
    if n:
        _progress(table=table, rows=SYNC_PROGRESS.get("rows", 0) + n,
                  message=f"{table} 增量 +{n} 行")
    hw["ts"] = now.strftime(fmt)
    _save_state(state)
    return written, hw.get("done_upto") is not None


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
        from pages.word_scoring import clear_score_cache, bump_data_version
        for uid in uids:
            clear_score_cache(uid)
        bump_data_version()
    except Exception:
        pass
    print(f"[tier] 本地重算完成：{total} 词，{cost:.2f}s，引擎 {_te.TIER_ENGINE_VERSION}")
    return total, cost


def sync_to_local(timeout=120, force_refresh_schema=False, phases=("fast", "heavy")):
    """同步云端数据到本地SQLite。

    分两段跑，手机端不必等全量：
      fast  —— 小表（users/grades/volumes/units/questions/words/user_words/统计），
               1 次批量请求，几秒完成。登录先跑这段，进首页就有档位和单词，
               跑完立刻落 last_sync，下次登录直接走增量。
      heavy —— 大表（作答 / 中文历史 / 每日统计），按月分片、每片单独提交并落断点，
               手机上断网或进程被杀，下次登录从断点续，不会每次从头再来。

    phases=("fast",) 只跑小表；("heavy",) 只补大表；默认两段都跑（桌面端行为不变）。
    """
    print("[sync] === 开始同步 === phases=%s" % ",".join(phases))
    _progress(running=True, finished=False, phase="", table="",
              done=0, total=0, rows=0, message="准备同步")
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

            # 只把小表放进这一批；大表走后面的按月分片（见 _heavy_sync_table）
            for table in FAST_TABLES:
                if table not in schemas:
                    # 云端没有这张表（不同版本的库）：不能把 SELECT 发进批量，
                    # 否则整批请求可能一起失败
                    continue
                if table in DIAG_TABLES and not diag_due:
                    continue
                ts_field = INCR_TABLES.get(table)
                # 本地主键重建过 / 首次同步 / user_words 到期校准 / 覆盖式小表：整表拉
                if ts_field is None or table in rebuild_tables or first_sync or \
                        (table == "user_words" and uw_full_due):
                    add_stmt(table, _select_sql(table, schema=schemas.get(table)), [], "full")
                    continue
                schema = schemas.get(table, [])
                col_names = [s[0] for s in schema]
                if table == "user_words" and ts_field in col_names:
                    # 正常同步：只拉最近 2 天内被判定过的词（含 2 天重叠，防时钟偏差漏行）
                    try:
                        since_dt = datetime.datetime.strptime(last_sync[:19], "%Y-%m-%d %H:%M:%S")
                    except Exception:
                        since_dt = now_dt
                    start_ts = (since_dt - datetime.timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
                    # IS NULL 也要拉：云端从没判定过的行水位列是空的，
                    # 只比大小永远拉不到，只能等 7 天一次全表校准（user3 就卡在这）
                    add_stmt(table, _select_sql(table, f'WHERE "{ts_field}" IS NULL OR "{ts_field}" > ?',
                                                f'ORDER BY "{ts_field}"', schema=schema),
                             [start_ts], "incr")
                elif ts_field in col_names:
                    add_stmt(table, _select_sql(table, f'WHERE "{ts_field}" IS NULL OR "{ts_field}" > ?',
                                                f'ORDER BY "{ts_field}"', schema=schema),
                             [last_sync], "incr")
                else:
                    add_stmt(table, _select_sql(table, schema=schema), [], "full")

            # 4. 单次批量请求（小表；大表不走这里）
            all_rows = []
            if statements:
                print(f"[sync] 批量请求 {len(statements)} 张小表...")
                _progress(phase="fast", total=len(statements), done=0, message="同步小表")
                all_rows = turso.fetch_many(statements)

                # 4.1 个别表可能因单次响应失败：单表重试，避免整张表被跳过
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

            # 6.0 小表落地：立刻把水位写盘。
            #     以前只有“全部表都成功”才写 last_sync，手机上次全量必失败，
            #     于是每次登录都被判成首次全量 → 每次都 10 分钟且永远填不满。
            if "fast" in phases:
                state["last_sync"] = now_str
                if diag_due and all(t in ok_tables for t in DIAG_TABLES if t in schemas):
                    state["diag_sync_at"] = now_str
                if "user_words" in full_pulled and "user_words" in ok_tables:
                    state["user_words_full_at"] = now_str
                _save_state(state)
                _progress(done=len(statements), total=len(statements), message="小表已同步")

            # 6.0.1 大表：按月分片 + 每片落断点，手机被杀/断网下次接着补
            if "heavy" in phases:
                heavy_tables = [t for t in HEAVY_CHUNK_COL if t in schemas]
                _progress(phase="heavy", total=len(heavy_tables), done=0)
                for i, table in enumerate(heavy_tables):
                    _progress(table=table, done=i,
                              message=f"同步大表 {table} ({i + 1}/{len(heavy_tables)})")
                    print(f"[sync] 大表分片开始: {table}")
                    n, complete = _heavy_sync_table(turso, conn, table, schemas[table], state)
                    total += n
                    if table == "words_answer_records":
                        ans_added += n
                    if complete:
                        ok_tables.add(table)
                    print(f"[sync] {table}: {n} 行{'（已补齐）' if complete else '（未补完，下次续）'}")
                _progress(done=len(heavy_tables))

            # 作答表是否完整可用（补齐过至少一次，且本轮成功）
            answers_done = ("words_answer_records" in ok_tables
                            and bool(state.get("heavy", {})
                                     .get("words_answer_records", {}).get("done_upto")))

            # 6.1 作答表对账：云端删过的记录本地不会自动消失，按天补删
            if answers_done:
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
            if not answers_done:
                print("[sync] 作答表本轮未补齐，跳过本地重算（保留云端同步来的档位）")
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
            # 本轮确实写进了新数据 → 数据版本 +1，页面的 5 分钟缓存立即失效
            if total > 0:
                try:
                    from pages.word_scoring import bump_data_version
                    bump_data_version()
                except Exception:
                    pass
            _progress(running=False, finished=True, table="",
                      message=f"同步完成，共写入 {total} 行")
            return True, f"同步完成，共写入 {total} 行"
        except Exception as e:
            _progress(running=False, finished=True, message=f"同步失败: {e}")
            return False, f"同步失败: {e}"
        finally:
            if conn is not None:
                conn.close()


def sync_fast(timeout=40):
    """只同步小表：登录时先跑这一段，几秒完成，进首页就有单词/档位/统计。"""
    return sync_to_local(timeout=timeout, phases=("fast",))


# 大表同步只允许跑一份：登录后台线程 + 手动同步按钮 + 连点都可能重复触发，
# 实测并发不会写坏数据（主键幂等），但会白白重复拉几十万行、抢同一条 SQLite 写锁。
_HEAVY_LOCK = threading.Lock()


def sync_heavy(timeout=600):
    """只补大表：登录后台跑，按月分片、断点续传，手机被杀下次接着补。"""
    if not _HEAVY_LOCK.acquire(blocking=False):
        print("[sync] 已有大表同步在进行，跳过本次重复触发")
        return False, "已有同步在进行"
    try:
        return sync_to_local(timeout=timeout, phases=("heavy",))
    finally:
        _HEAVY_LOCK.release()


def local_cache_ready(user_id=None):
    """本地是否已经有可展示的档位数据（用来判断要不要提示“数据同步中”）"""
    try:
        conn = sqlite3.connect(_local_db_path())
        try:
            if user_id is None:
                n = conn.execute("SELECT COUNT(*) FROM user_words").fetchone()[0]
            else:
                n = conn.execute("SELECT COUNT(*) FROM user_words WHERE user_id=?",
                                 [user_id]).fetchone()[0]
            return int(n) > 0
        finally:
            conn.close()
    except Exception:
        return False


def force_full_sync(timeout=120):
    """强制全量同步（忽略增量时间戳，刷新表结构缓存，批量请求）"""
    with _lock:
        conn = None
        try:
            turso = TursoClient()
            conn = sqlite3.connect(_local_db_path())
            schemas = _get_all_schemas(turso, force_refresh=True)

            statements = [(_select_sql(t, schema=schemas.get(t)), []) for t in ALL_TABLES if t in schemas]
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
            if total > 0:
                try:
                    from pages.word_scoring import bump_data_version
                    bump_data_version()
                except Exception:
                    pass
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
