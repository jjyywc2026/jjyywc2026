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


# ============ 展示口径（只影响界面显示，不改判定与存储） ============
# 各档位在界面上的百分比区间；None = 该档不显示百分比（陌生词只显示答题证据）
DISPLAY_BANDS = {
    'expert':     (90.0, 100.0),   # 已精通 90~100
    'mastered':   (80.0, 90.0),    # 已掌握 80~90
    'learning':   (55.0, 80.0),    # 待巩固 55~80
    'review':     (0.0, 55.0),     # 初始期 0~55
    'unmastered': None,            # 陌生词：不显示百分比
}

# 算法分数区间（用于把 score 线性映射进展示区间）
_SCORE_BANDS = {
    'expert':   (0.80, 1.00),
    'mastered': (0.80, 1.00),
    'learning': (0.55, 0.80),
    'review':   (0.00, 0.55),
}


def display_percent(score, status):
    """
    引擎分数 -> 界面百分比（分段压缩，保证档位与数字不打架）：
      初始期 0~55 / 待巩固 55~80 / 已掌握 80~90 / 已精通 90~100
    陌生词返回 None（该档不展示百分比）。
    """
    band = DISPLAY_BANDS.get(status)
    if band is None:
        return None
    lo_s, hi_s = _SCORE_BANDS.get(status, (0.0, 1.0))
    lo_p, hi_p = band
    try:
        s = float(score)
    except (TypeError, ValueError):
        s = 0.0
    s = max(lo_s, min(hi_s, s))
    if hi_s <= lo_s:
        return lo_p
    ratio = (s - lo_s) / (hi_s - lo_s)
    pct = lo_p + ratio * (hi_p - lo_p)
    # 防止浮点把 89.99 显示成 90.0 越界
    pct = max(lo_p, min(hi_p, pct))
    return pct


def _yes(v):
    return str(v).strip().lower() in ('1', 'true')


def _field(r, key, default=None):
    try:
        return r[key]
    except Exception:
        return default


def load_word_evidence(db, user_id, word_ids):
    """
    读取指定词的答题证据：返回 {word_id: (总作答次数, 干净裸答对次数)}
    “干净裸答对” = 答对且未使用透视卡（与 tier_engine 的 naked_hits 同口径）。
    只查传入的这批 word_id，避免整表扫描。
    """
    ids = []
    for w in (word_ids or []):
        try:
            ids.append(int(w))
        except (TypeError, ValueError):
            continue
    if user_id is None or not ids:
        return {}
    out = {}
    try:
        for i in range(0, len(ids), 200):
            chunk = ids[i:i + 200]
            marks = ",".join(["?"] * len(chunk))
            rows = db.fetch_all(
                "SELECT word_id, is_correct, used_clue FROM words_answer_records "
                f"WHERE user_id = ? AND word_id IN ({marks})",
                [user_id] + chunk
            )
            for r in rows:
                wid = _to_int(_field(r, 'word_id'))
                if wid is None:
                    continue
                n, clean = out.get(wid, (0, 0))
                n += 1
                if _yes(_field(r, 'is_correct')) and not _yes(_field(r, 'used_clue')):
                    clean += 1
                out[wid] = (n, clean)
    except Exception as e:
        print(f"[word_scoring] 答题证据加载失败: {e}")
    return out


MODE_NAMES = {
    'easy': '温故知新',
    'normal': '随堂听写',
    'jhms': '笃学新知',
    'hard': '深度拔高',
    'hell': '错题巩固',
}


def load_word_detail(db, user_id, word_id):
    """单个单词的作答明细 + 档位信息（口径与 load_word_evidence 完全一致）。

    返回 dict：
      n            总答题次数（一题一行）
      clue_n       使用透视卡次数
      clean_n      无卡作答次数 = n - clue_n
      clean_right  无卡答对次数（= 引擎的 naked_hits）
      clean_wrong  无卡答错次数
      clue_right   用卡答对次数
      clue_wrong   用卡答错次数（用过透视卡后仍答错，属弱证据，不计入无卡答错）
      clean_rate   无卡正确率（0~1，无卡作答为 0 时 None）
      real_rate    实际正确率 = clean_right / n（无卡答对 ÷ 总答题次数；用卡作答算分母不算分子，0~1）
      clue_rate    用卡正确率（0~1，用卡作答为 0 时 None）
      clue_share   透视卡使用率 = clue_n / n（0~1，n=0 时 None）
      first_at/last_at  首次、最近作答时刻
      days         有作答的天数
      avg_dur      平均用时（秒）
      modes        [(模式中文名, 次数)]，按次数降序；历史数据无模式记为空
      tier/score/tier_a/gap/next_check_at/pick_count  来自 user_words
    """
    out = {
        'n': 0, 'clue_n': 0, 'clean_n': 0, 'clean_right': 0, 'clean_wrong': 0,
        'clue_right': 0, 'clue_wrong': 0,
        'clean_rate': None, 'real_rate': None, 'clue_rate': None, 'clue_share': None,
        'first_at': '', 'last_at': '',
        'days': 0, 'avg_dur': None, 'modes': [],
        'tier': '', 'score': None, 'tier_a': None, 'gap': None,
        'next_check_at': '', 'pick_count': 0,
    }
    try:
        wid = int(word_id)
    except (TypeError, ValueError):
        return out
    if user_id is None:
        return out

    # ---- 作答明细 ----
    rows = []
    try:
        rows = db.fetch_all(
            "SELECT answer_time, is_correct, used_clue, duration, answer_mode "
            "FROM words_answer_records WHERE user_id = ? AND word_id = ? "
            "ORDER BY answer_time", [user_id, wid]) or []
    except Exception as e:
        print(f"[word_scoring] 单词作答明细加载失败: {e}")

    n = clue_n = clean_right = clue_right = 0
    durs, day_set = [], set()
    mode_cnt = {}
    first_at = last_at = ''
    for r in rows:
        n += 1
        ok = _yes(_field(r, 'is_correct'))
        clue = _yes(_field(r, 'used_clue'))
        if clue:
            clue_n += 1
            if ok:
                clue_right += 1
        elif ok:
            clean_right += 1
        at = str(_field(r, 'answer_time') or '')
        if at:
            if not first_at or at < first_at:
                first_at = at
            if at > last_at:
                last_at = at
            day_set.add(at[:10])
        dur = _field(r, 'duration')
        try:
            durs.append(float(dur))
        except (TypeError, ValueError):
            pass
        m = str(_field(r, 'answer_mode') or '').strip()
        if m:
            mode_cnt[m] = mode_cnt.get(m, 0) + 1

    out.update({
        'n': n, 'clue_n': clue_n, 'clean_n': n - clue_n,
        'clean_right': clean_right, 'clue_right': clue_right,
        'clue_wrong': clue_n - clue_right,
        'clean_wrong': (n - clue_n) - clean_right,
        'clean_rate': (clean_right / (n - clue_n)) if (n - clue_n) > 0 else None,
        'real_rate': (clean_right / n) if n > 0 else None,
        'clue_rate': (clue_right / clue_n) if clue_n > 0 else None,
        'clue_share': (clue_n / n) if n > 0 else None,
        'first_at': first_at, 'last_at': last_at,
        'days': len(day_set),
        'avg_dur': (sum(durs) / len(durs)) if durs else None,
        'modes': [(MODE_NAMES.get(k, k), v) for k, v in
                  sorted(mode_cnt.items(), key=lambda kv: -kv[1])],
    })

    # ---- 档位信息 ----
    try:
        ur = db.fetch_one(
            "SELECT COALESCE(mastery_status,'') AS s, mastery_score, tier_a, tier_gap, "
            "COALESCE(next_check_at,'') AS nc, COALESCE(pick_count,0) AS pc "
            "FROM user_words WHERE user_id = ? AND word_id = ?", [user_id, wid])
        if ur:
            out['tier'] = str(_field(ur, 's') or '').strip()
            for key, src in (('score', 'mastery_score'), ('tier_a', 'tier_a'),
                             ('gap', 'tier_gap'), ('pick_count', 'pc')):
                v = _field(ur, src)
                if v is not None:
                    try:
                        out[key] = float(v) if key in ('score', 'tier_a') else int(float(v))
                    except (TypeError, ValueError):
                        pass
            out['next_check_at'] = str(_field(ur, 'nc') or '')
    except Exception as e:
        print(f"[word_scoring] 单词档位加载失败: {e}")
    return out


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