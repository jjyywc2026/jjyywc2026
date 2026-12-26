# -*- coding: utf-8 -*-
"""
五档掌握度纯函数引擎（桌面端 / 手机端共用）

设计原则
--------
1. 不 import 任何项目模块，不碰数据库、不读文件、不取系统时间外的任何外部状态。
   输入：该词的全部作答事件 + 一个"现在"时刻；输出：分数、档位、中间量。
2. 同一个输入 + 同一个 now，任何时候、任何设备，结果必须完全一致。
3. 参数全部集中在 PARAMS，任何改动都要同步升 TIER_ENGINE_VERSION。

口径（v3.5）
-----------
逐题权重：
    用透视卡后答对                -> 0    (直接看了答案)
    没用卡答对，距上次用卡 <24h    -> 0
    没用卡答对，距上次用卡 24-72h  -> 0.3
    没用卡答对，距上次用卡 >=72h   -> 1.0  ("干净裸答对"，唯一满分证据)
    答错 / 超时                   -> 0

四个量：
    Acc  全历史干净裸答对题数 / 全部题数
    A    近 30 天权重均值，按 (n*A + ka*Acc)/(n+ka) 向 Acc 收缩（ka=15）
    G    "最后一次答错之后"相邻干净裸答对最长间隔 / 21，封顶 1
    F    距上次干净裸答对 <=5 天为 1，之后每天 -0.025，45 天归零

记忆分 = 0.35A + 0.25Acc + 0.20G + 0.20F

安全阀（按顺序）：
    1) 干净裸答对天数 <3  -> 分数 * nd/3
    2) 末尾答错           -> 分数封顶 0.40
    3) 老熟人地板         -> Acc>=0.90 且 nd>=30 且 跨过>=60 天，分数不低于 0.55

档位（判定顺序不可换）：
    1) 陌生词   作答 <20 题  或  裸答对 <5 次（v3.6.0 新增第二条：用卡凑数词留在陌生词）
    2) 已精通   分数>=0.80 且 跨 30 天间隔 >=2 段 且 最大间隔 >=60 天
    3) 已掌握   分数>=0.80
    4) 待巩固   分数>=0.55
    5) 初始期   其余
"""

from datetime import datetime, timedelta

TIER_ENGINE_VERSION = "v3.6.0"
TIER_SCHEMA = "t14"

PARAMS = {
    # 权重
    "w_a": 0.35, "w_acc": 0.25, "w_g": 0.20, "w_f": 0.20,
    # A 的窗口与收缩
    "window_days": 30, "fallback_n": 100, "shrink_ka": 15,
    # 用卡宽限
    "card_grace_hours": 24, "card_half_hours": 72, "half_weight": 0.3,
    # G
    "g_divisor": 21,
    # F
    "f_free_days": 5, "f_decay": 0.025, "f_zero_days": 45,
    # 阈值
    "master_threshold": 0.80, "keep_threshold": 0.55,
    "unknown_min_answers": 20,
    # 陌生词第二条硬门槛：干净裸答对次数不足此数，仍判陌生词（防"用卡凑数"混进初识期）
    "unknown_min_naked": 5,
    # 精通附加条件
    "master_span_count": 2, "master_span_gap": 60, "span_days": 30,
    # 安全阀
    "min_clean_days": 3, "cap_last_wrong": 0.40,
    "veteran_acc": 0.90, "veteran_days": 30, "veteran_gap": 60, "veteran_floor": 0.55,
}

# 复核间隔（天）
REVIEW_DAYS = {"已精通": 30, "已掌握": 21, "待巩固": 7, "初始期": 2, "陌生词": 2}
REVIEW_DAYS_AFTER_WRONG = 1

# 五档的中文名 -> App 内部 key（与 app/pages/word_scoring._STATUS_MAP 严格一致）
TIER_KEYS = {
    "已精通": "expert",
    "已掌握": "mastered",
    "待巩固": "learning",
    "初始期": "review",
    "陌生词": "unmastered",
}


def _as_dt(v):
    if isinstance(v, datetime):
        return v
    s = str(v).strip()
    for fmt, ln in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M:%S.%f", 26),
                    ("%Y-%m-%dT%H:%M:%S", 19), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(s[:ln], fmt)
        except ValueError:
            continue
    return None


def _truthy(v):
    return str(v).strip() in ("1", "True", "true", "TRUE")


def normalize_events(events):
    """
    接受多种形态，统一成 [(dt, is_correct, used_clue), ...]，按时间升序。
    支持：(dt, ok, used_clue) / (dt, ok, used_clue, duration) / dict 带同名键。
    """
    out = []
    for e in events or ():
        if isinstance(e, dict):
            dt = _as_dt(e.get("answer_time") or e.get("dt") or e.get("time"))
            ok = _truthy(e.get("is_correct", e.get("ok")))
            uc = _truthy(e.get("used_clue", e.get("uc")))
        elif len(e) >= 3:
            dt, ok, uc = _as_dt(e[0]), _truthy(e[1]), _truthy(e[2])
        else:
            dt, ok, uc = _as_dt(e[0]), _truthy(e[1]), False
        if dt is None:
            continue
        out.append((dt, ok, uc))
    out.sort(key=lambda x: x[0])
    return out


def weigh(events, params=None):
    """给每题算权重，返回 [(dt, ok, uc, weight), ...]"""
    p = params or PARAMS
    recs = []
    last_clue = None
    for dt, ok, uc in events:
        if uc:
            last_clue = dt
            w = 0.0
        elif ok:
            if last_clue is None:
                w = 1.0
            else:
                h = (dt - last_clue).total_seconds() / 3600.0
                if h < p["card_grace_hours"]:
                    w = 0.0
                elif h < p["card_half_hours"]:
                    w = p["half_weight"]
                else:
                    w = 1.0
        else:
            w = 0.0
        recs.append((dt, ok, uc, w))
    return recs


def evaluate(events, now, params=None, is_new_word=False):
    """
    计算单个词的档位。

    参数
    ----
    events : 该词全部作答事件（任意顺序，内部会排序）
    now    : "现在"时刻，datetime。必须是真实当前时间，不要传"最后一次作答时间"。
    params : 参数表，默认 PARAMS
    is_new_word : 兼容旧接口，当前口径不使用（档位只看作答证据）

    返回 dict：
        score, tier, A, acc, G, F, nd, d, gap, gap_all, span_count,
        n, streak(末尾连续答错数), next_check_at(str), engine_version
    """
    p = params or PARAMS
    now = _as_dt(now) or datetime.now()
    ev = normalize_events(events)
    n = len(ev)
    recs = weigh(ev, p)

    out = {
        "score": 0.0, "tier": "陌生词", "A": 0.0, "acc": 0.0, "G": 0.0, "F": 0.0,
        "nd": 0, "d": 999, "gap": 0, "gap_all": 0, "span_count": 0,
        "n": n, "streak": 0,
        "next_check_at": (now + timedelta(days=REVIEW_DAYS["陌生词"])).strftime("%Y-%m-%d %H:%M:%S"),
        "engine_version": TIER_ENGINE_VERSION,
    }
    if n == 0:
        return out

    # ---- Acc：全历史干净裸答对率（用卡与答错都计入分母）
    naked_hits = sum(1 for r in recs if r[1] and not r[2])
    acc = naked_hits / n

    # ---- A：近 30 天权重均值 -> 向 Acc 收缩
    win = [r for r in recs if (now - r[0]).days <= p["window_days"]]
    used = win if win else recs[-p["fallback_n"]:]
    a_raw = sum(r[3] for r in used) / len(used) if used else 0.0
    ka = p["shrink_ka"]
    A = (a_raw * len(used) + acc * ka) / (len(used) + ka)

    # ---- 干净裸答对序列
    clean = [r[0] for r in recs if r[1] and not r[2] and r[3] >= 1.0]
    nd = len({t.date() for t in clean})
    gaps_all = [(b - a).days for a, b in zip(clean, clean[1:])]
    gap_all = max(gaps_all, default=0)
    span_count = sum(1 for g in gaps_all if g >= p["span_days"])

    # ---- G：最后一次答错之后的段内最大间隔
    last_err = max([r[0] for r in recs if not r[1]], default=None)
    seg = [t for t in clean if last_err is None or t > last_err]
    gap_seg = max([(b - a).days for a, b in zip(seg, seg[1:])], default=0)
    G = min(1.0, gap_seg / p["g_divisor"]) if gap_seg > 0 else 0.0

    # ---- F：新近度
    d = (now - max(clean)).days if clean else 999
    if d <= p["f_free_days"]:
        F = 1.0
    else:
        F = max(0.0, 1.0 - (d - p["f_free_days"]) * p["f_decay"])

    # ---- 合成
    s = p["w_a"] * A + p["w_acc"] * acc + p["w_g"] * G + p["w_f"] * F

    # 安全阀 1：干净裸答对天数太少
    if nd < p["min_clean_days"]:
        s *= nd / float(p["min_clean_days"])

    # 安全阀 2：末尾答错封顶
    last_ok = recs[-1][1]
    if not last_ok:
        s = min(s, p["cap_last_wrong"])

    # 安全阀 3：老熟人地板
    if (acc >= p["veteran_acc"] and nd >= p["veteran_days"]
            and gap_all >= p["veteran_gap"]):
        s = max(s, p["veteran_floor"])

    s = min(1.0, max(0.0, s))

    # ---- 档位
    if n < p["unknown_min_answers"] or naked_hits < p["unknown_min_naked"]:
        tier = "陌生词"
    elif (s >= p["master_threshold"] and span_count >= p["master_span_count"]
          and gap_all >= p["master_span_gap"]):
        tier = "已精通"
    elif s >= p["master_threshold"]:
        tier = "已掌握"
    elif s >= p["keep_threshold"]:
        tier = "待巩固"
    else:
        tier = "初始期"

    # ---- 末尾连续答错数 + 复核时间
    streak = 0
    for r in reversed(recs):
        if r[1]:
            break
        streak += 1
    days = REVIEW_DAYS.get(tier, 2)
    if streak > 0:
        days = min(days, REVIEW_DAYS_AFTER_WRONG)
    # 复核时间锚在“最后一次作答”，不是 now。
    # 锚 now 的后果：只要重算一次（看板打开、同步、换天）复核时间就往后推，
    # 一个词可以被无限推迟而从未真正复习；锚最后作答则重算幂等、到期就是真到期。
    anchor = recs[-1][0] if recs else now
    nxt = (anchor + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")

    out.update({
        "score": round(s, 6), "tier": tier, "A": round(A, 6), "acc": round(acc, 6),
        "G": round(G, 6), "F": round(F, 6), "nd": nd, "d": d, "gap": gap_seg,
        "gap_all": gap_all, "span_count": span_count, "n": n, "streak": streak,
        "next_check_at": nxt,
    })
    return out


def explain(result):
    """给界面上的一行大白话解释（两端共用，避免措辞不一致）"""
    return (
        "近30天{:.0f}% · 历史裸答对{:.0f}% · 最长连对间隔{}天 · {}天前练过".format(
            result["A"] * 100, result["acc"] * 100,
            result["gap_all"], min(result["d"], 999)))
