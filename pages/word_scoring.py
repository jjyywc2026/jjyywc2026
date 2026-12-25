"""
单词掌握度档位读取（共享模块）

掌握判定已由学生端（单词游戏）按最新五档算法完成，并写入云端 user_words 表。
APP 只读 mastery_status / mastery_score / tier_a / tier_gap / next_check_at，
绝不再用答题记录重算，也绝不回写。

最新算法五档：已精通 / 已掌握 / 待巩固 / 初始期 / 陌生词
（判定细节见学生端 db_module._evaluate_tier；此处只做展示口径转换）
"""
import time

# 模块级缓存：{user_id: (timestamp, {word_id: (score, status_key)})}，5分钟TTL
# 缓存的是数据库读出来的档位，不是算出来的分数。
_SCORE_CACHE = {}
# 明细缓存：{user_id: (timestamp, {word_id: {...算法输出字段...}})}
_DETAIL_CACHE = {}
_CACHE_TTL = 300

# 数据版本号：同步写入 / 本地重算档位后 +1。
# 页面缓存（含各页自己的 5 分钟缓存）都带上版本号，版本一变立即失效，
# 这样“刚同步完就打开页面”看到的一定是新数据，不用干等 5 分钟。
_DATA_VERSION = {"n": 0}


def data_version():
    """当前本地数据版本号"""
    return _DATA_VERSION["n"]


def bump_data_version():
    """数据落盘后调用：版本号 +1 并清空档位缓存"""
    _DATA_VERSION["n"] += 1
    clear_score_cache()

# 学生端中文档位 -> APP 内部 key（五档，与学生端一一对应）
_STATUS_MAP = {
    '已精通': 'expert',
    '已掌握': 'mastered',
    '待巩固': 'learning',
    '初始期': 'review',
    '初识期': 'review',   # 兼容桌面脚本里的旧写法（与看板 _status_key 一致）
    '陌生词': 'unmastered',
    # 兼容历史英文值
    'expert': 'expert',
    'mastered': 'mastered',
    'learning': 'learning',
    'review': 'review',
    'unmastered': 'unmastered',
}

STATUS_LABELS = {
    'expert': '已精通',
    'mastered': '已掌握',
    'learning': '待巩固',
    'review': '初始期',
    'unmastered': '陌生词',
}

# 从高到低：算法档位优先级
STATUS_ORDER = ['expert', 'mastered', 'learning', 'review', 'unmastered']

# 桌面看板四列口径：已精通并入已掌握组（与 home_page_words_study_show._status_key 一致）
BOARD_GROUP = {
    'expert': 'mastered',
    'mastered': 'mastered',
    'learning': 'learning',
    'review': 'review',
    'unmastered': 'unmastered',
}


def normalize_status(raw):
    """把库里的中文档位/历史英文值统一成内部 key；未知值按陌生词。"""
    if not raw:
        return 'unmastered'
    return _STATUS_MAP.get(str(raw).strip(), 'unmastered')


def board_group(status):
    """看板分组 key：已精通归入 mastered，用于与桌面四列统计对齐。"""
    return BOARD_GROUP.get(status, 'unmastered')


def is_mastered(status):
    """是否算“已掌握口径”（已精通 + 已掌握），掌握率分子用它。"""
    return status in ('expert', 'mastered')


def clear_score_cache(user_id=None):
    """清除档位缓存（切换用户 / 本地重算档位后调用）"""
    for cache in (_SCORE_CACHE, _DETAIL_CACHE):
        if user_id is None:
            cache.clear()
        else:
            # _SCORE_CACHE 的键是 (user_id, 引擎版本)，_DETAIL_CACHE 的键是 user_id
            for k in [k for k in list(cache.keys())
                      if k == user_id or (isinstance(k, tuple) and k and k[0] == user_id)]:
                cache.pop(k, None)


def _to_int(v, default=None):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _to_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def load_user_tiers(db, user_id):
    """
    读取用户所有单词的档位（带5分钟模块级缓存）。
    db: 提供 fetch_all 的数据库对象（LocalSQLiteDB 或 TursoClient）
    返回 {word_id: (mastery_score, status_key)}；没有档位记录的词不在结果里。
    """
    if user_id is None:
        return {}
    now = time.time()
    try:
        from tier_engine import TIER_ENGINE_VERSION as _eng
    except Exception:
        _eng = "0"
    ckey = (user_id, _eng, data_version())
    cached = _SCORE_CACHE.get(ckey)
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1]

    result = {}
    try:
        rows = db.fetch_all(
            "SELECT word_id, mastery_score, mastery_status "
            "FROM user_words WHERE user_id = ?",
            [user_id]
        )
        for r in rows:
            wid = _to_int(r['word_id'])
            if wid is None:
                continue
            score = max(0.0, min(1.0, _to_float(r['mastery_score'])))
            result[wid] = (score, normalize_status(r['mastery_status']))
        if not rows:
            print(f"[word_scoring] user={user_id} 无 user_words 档位数据（可能尚未同步）")
            # 空结果不缓存：同步完成后下一次查询能立即读到，避免5分钟内一直显示0
            return result
    except Exception as e:
        print(f"[word_scoring] 读取 user_words 失败: {e}")
        # 异常结果不缓存，等下次重试
        return result

    _SCORE_CACHE[ckey] = (now, result)
    return result


def load_user_tier_details(db, user_id):
    """
    读取最新算法输出的档位明细（带5分钟缓存）。
    返回 {word_id: {'score','status','tier_a','gap','next_check','fail','eval_upto'}}
    - score     综合掌握分 0~1（0.5*A + 0.3*G + 0.2*F）
    - tier_a    近30天加权正确率 A（裸答对1.0 / 用卡答对0.5）
    - gap       连续裸答对最大间隔（天）
    - next_check 下次复核时间（学生端算好的）
    - fail      末尾连续答错次数
    - eval_upto 该词最近一次参与判定的作答时间
    只读，不重算。
    """
    if user_id is None:
        return {}
    now = time.time()
    cached = _DETAIL_CACHE.get(user_id)
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1]

    result = {}
    # 注意：LocalSQLiteDB.fetch_all 内部会吞掉异常并返回 []，
    # 所以不能靠异常判断“旧缓存缺 tier_* 列”，必须以基础列是否有行来判定。
    try:
        base_rows = db.fetch_all(
            "SELECT word_id, mastery_score, mastery_status "
            "FROM user_words WHERE user_id = ?",
            [user_id]
        )
    except Exception as e:
        print(f"[word_scoring] 读取档位明细失败: {e}")
        return {}
    if not base_rows:
        return result

    rows = []
    for r in base_rows:
        wid = _to_int(r['word_id'])
        if wid is not None:
            rows.append(r)
    if not rows:
        return result

    detailed = []
    try:
        detailed = db.fetch_all(
            "SELECT word_id, mastery_score, mastery_status, tier_a, tier_gap, "
            "next_check_at, consecutive_fail, tier_eval_upto "
            "FROM user_words WHERE user_id = ?",
            [user_id]
        ) or []
    except Exception as e:
        print(f"[word_scoring] 档位明细字段缺失，降级读取: {e}")

    if detailed and 'tier_a' in detailed[0]:
        source = detailed
        detail_ready = True
    else:
        source = base_rows
        detail_ready = False
        if detailed is not None and not detailed:
            print(f"[word_scoring] user={user_id} 缓存缺 tier_* 明细列，降级显示（同步后自动恢复）")

    try:
        for r in source:
            wid = _to_int(r['word_id'])
            if wid is None:
                continue
            result[wid] = {
                'score': max(0.0, min(1.0, _to_float(r['mastery_score']))),
                'status': normalize_status(r['mastery_status']),
                'tier_a': max(0.0, min(1.0, _to_float(r.get('tier_a')))),
                'gap': _to_int(r.get('tier_gap'), 0) or 0,
                'next_check': str(r.get('next_check_at') or ''),
                'fail': _to_int(r.get('consecutive_fail'), 0) or 0,
                'eval_upto': str(r.get('tier_eval_upto') or ''),
                'detail_ready': detail_ready,
            }
    except Exception as e:
        print(f"[word_scoring] 读取档位明细失败: {e}")
        return result

    _DETAIL_CACHE[user_id] = (now, result)
    return result


def compute_all_scores(db, user_id):
    """兼容旧调用名：现在只读 user_words，不再重算。"""
    return load_user_tiers(db, user_id)