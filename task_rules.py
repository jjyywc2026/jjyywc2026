# -*- coding: utf-8 -*-
"""任务附加条件的配置规则（谁能配、配完有没有解）。

一条任务 = 一个主指标 + 最多 N 条附加条件，条件之间全部 AND。
本模块只做「保存前体检」，不做取数、不算进度、不发奖。

三层闸门：
1. 科目闸：条件必须和主指标同科目（局数口径三科通用，属于历史兼容例外）。
2. 数据源闸：同一科目内跨数据源（答题 / 局数）有条数上限。
3. 逻辑闸：把条件换算成对总答题量的上下界，无解直接拒绝。

对外主入口：
    check_task_conditions(...) -> list[str]   # 空列表=通过
    describe_conditions(conditions) -> str
    check_edit_guard(old, new, started) -> str | None
"""
from __future__ import annotations

import json
import types

import metric_catalog as _catalog


def _clue_cap_of(max_clue_rate):
    """手机端只做校验，不取数：把 0/-1/正数收敛成 None/-1/上限。"""
    try:
        cap = float(max_clue_rate)
    except (TypeError, ValueError):
        return None
    if cap == 0:
        return None
    return -1.0 if cap < 0 else cap


# 手机端没有桌面 task_engine 的整包依赖，只把规则模块需要的常量/函数
# 适配到 metric_catalog，避免再维护一份口径定义。
task_engine = types.SimpleNamespace(
    METRIC_SPECS=_catalog.METRIC_SPECS,
    RATE_METRICS=frozenset(
        k for k, v in _catalog.METRIC_SPECS.items() if v.get("kind") == "rate"),
    PERIOD_LABELS={"daily": "每日任务", "weekly": "每周任务",
                   "monthly": "每月任务", "none": "长期任务"},
    min_total_label=_catalog.min_total_label,
    clue_cap_of=_clue_cap_of,
    METRIC_PASS="pass_rounds",
    METRIC_TOTAL="total_rounds",
    METRIC_ANSWER_TOTAL="answer_total",
    METRIC_ANSWER_CORRECT="answer_correct",
    METRIC_CLEAN_CORRECT="clean_correct",
    METRIC_CLEAN_TOTAL="clean_total",
    METRIC_WORDS_MASTERED="words_mastered",
    METRIC_WORDS_TOUCHED="words_touched",
    METRIC_PEAK_DAILY="peak_daily",
    METRIC_STUDY_MINUTES="study_minutes",
    METRIC_CORRECT_RATE="correct_rate",
    METRIC_CLEAN_RATE="clean_rate",
    METRIC_CLUE_CORRECT="clue_correct",
    METRIC_CLUE_ACCURACY="clue_accuracy",
    METRIC_CLUE_TOTAL="clue_total",
    METRIC_CLUE_RATE="clue_rate",
    METRIC_MODES_COVERED="modes_covered",
    METRIC_CIHAI_TOTAL="cihai_total",
    METRIC_CIHAI_PASS="cihai_pass",
    METRIC_GUOXUE_TOTAL="guoxue_total",
    METRIC_GUOXUE_CORRECT="guoxue_correct",
    METRIC_ACTIVE_DAYS="active_days",
)

# ---------------------------------------------------------------- 口径分域

DOMAIN_EN_ANSWER = "english_answer"
DOMAIN_EN_ROUND = "english_round"
DOMAIN_CIHAI = "cihai"
DOMAIN_GUOXUE = "guoxue"
DOMAIN_GLOBAL = "global"

DOMAIN_SUBJECT = {
    DOMAIN_EN_ANSWER: "english",
    DOMAIN_EN_ROUND: "english",
    DOMAIN_CIHAI: "chinese",
    DOMAIN_GUOXUE: "guoxue",
    DOMAIN_GLOBAL: "any",
}

# 局数统计的是 play_history，辞海/国学的关卡也走这张表，所以三科通用
PORTABLE_DOMAINS = frozenset((DOMAIN_EN_ROUND, DOMAIN_GLOBAL))

METRIC_DOMAIN = {
    task_engine.METRIC_ANSWER_TOTAL: DOMAIN_EN_ANSWER,
    task_engine.METRIC_ANSWER_CORRECT: DOMAIN_EN_ANSWER,
    task_engine.METRIC_CLEAN_CORRECT: DOMAIN_EN_ANSWER,
    task_engine.METRIC_CLEAN_TOTAL: DOMAIN_EN_ANSWER,
    task_engine.METRIC_CLUE_TOTAL: DOMAIN_EN_ANSWER,
    task_engine.METRIC_CLUE_CORRECT: DOMAIN_EN_ANSWER,
    task_engine.METRIC_CORRECT_RATE: DOMAIN_EN_ANSWER,
    task_engine.METRIC_CLEAN_RATE: DOMAIN_EN_ANSWER,
    task_engine.METRIC_CLUE_ACCURACY: DOMAIN_EN_ANSWER,
    task_engine.METRIC_CLUE_RATE: DOMAIN_EN_ANSWER,
    task_engine.METRIC_WORDS_MASTERED: DOMAIN_EN_ANSWER,
    task_engine.METRIC_WORDS_TOUCHED: DOMAIN_EN_ANSWER,
    task_engine.METRIC_PEAK_DAILY: DOMAIN_EN_ANSWER,
    task_engine.METRIC_STUDY_MINUTES: DOMAIN_EN_ANSWER,
    task_engine.METRIC_PASS: DOMAIN_EN_ROUND,
    task_engine.METRIC_TOTAL: DOMAIN_EN_ROUND,
    task_engine.METRIC_MODES_COVERED: DOMAIN_EN_ROUND,
    task_engine.METRIC_CIHAI_TOTAL: DOMAIN_CIHAI,
    task_engine.METRIC_CIHAI_PASS: DOMAIN_CIHAI,
    task_engine.METRIC_GUOXUE_TOTAL: DOMAIN_GUOXUE,
    task_engine.METRIC_GUOXUE_CORRECT: DOMAIN_GUOXUE,
    task_engine.METRIC_ACTIVE_DAYS: DOMAIN_GLOBAL,
}

# 附加条件条数上限：日任务是闸门，保持单一目标；周/月最多 3 条，长期 2 条
MAX_CONDITIONS = {"daily": 0, "weekly": 3, "monthly": 3, "none": 2}

# 允许的运算符：用卡率可压上限，各类「总量」允许设上限做防刷，
# 其余口径只能按 ≥ 配（「答对不超过 100」这种没有意义）。
OP_GE = ">="
OP_LE = "<="
METRIC_OPS = {
    task_engine.METRIC_CLUE_RATE: (OP_GE, OP_LE),
    task_engine.METRIC_ANSWER_TOTAL: (OP_GE, OP_LE),
    task_engine.METRIC_CLUE_TOTAL: (OP_GE, OP_LE),
    task_engine.METRIC_CLEAN_TOTAL: (OP_GE, OP_LE),
    task_engine.METRIC_CIHAI_TOTAL: (OP_GE, OP_LE),
    task_engine.METRIC_GUOXUE_TOTAL: (OP_GE, OP_LE),
}


def ops_for(metric):
    """该口径允许的运算符，后台据此渲染下拉。"""
    return METRIC_OPS.get(metric, (OP_GE,))


def domain_of(metric):
    return METRIC_DOMAIN.get(str(metric or ""))


def subject_of(metric):
    return DOMAIN_SUBJECT.get(domain_of(metric), "")


def is_portable(metric):
    return domain_of(metric) in PORTABLE_DOMAINS


# ---------------------------------------------------------------- 解析

def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def normalize_conditions(raw):
    """把库里的 JSON / 后台传来的 list 收敛成统一结构，脏数据不抛异常。"""
    data = raw
    if isinstance(data, str):
        try:
            data = json.loads(data or "[]")
        except Exception:
            data = []
    if not isinstance(data, (list, tuple)):
        return []
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        metric = str(item.get("metric") or "").strip()
        if not metric:
            continue
        op = str(item.get("op") or OP_GE).strip()
        out.append({
            "metric": metric,
            "op": OP_LE if op == OP_LE else OP_GE,
            "target": _num(item.get("target"), 0),
            "min_total": int(_num(item.get("min_total"), 0)),
            "mode_id": int(_num(item.get("mode_id"), 0)),
            "params": item.get("params") if isinstance(item.get("params"), dict) else {},
        })
    return out


def dump_conditions(conditions):
    return json.dumps(normalize_conditions(conditions), ensure_ascii=False)


def describe_conditions(conditions):
    """给列表页/悬停卡用的一句话摘要。

    比率条件必须把 min_total（答满多少题才算）一起写出来，
    否则「正确率≥85%」看不出是答满 20 题还是答满 1000 题，
    后台两个语义完全不同的任务会显示成同一句话。
    """
    parts = []
    for c in normalize_conditions(conditions):
        spec = task_engine.METRIC_SPECS.get(c["metric"], {})
        label = spec.get("label") or c["metric"]
        unit = spec.get("unit") or ""
        target = c["target"]
        if float(target).is_integer():
            target = int(target)
        op_text = "≥" if c["op"] == OP_GE else "≤"
        text = "%s %s %s%s" % (label, op_text, target, unit)
        if c["min_total"] > 0 and spec.get("kind") == "rate":
            denom = {"clean_rate": "无卡作答数",
                     "clue_accuracy": "用卡作答数"}.get(c["metric"], "答题总数")
            text += "（%s≥%d题）" % (denom, c["min_total"])
        parts.append(text)
    return " 且 ".join(parts)


# ---------------------------------------------------------------- 可行性

def _answer_bounds(conditions, min_attempts=3):
    """把英语答题类条件换算成总答题量 T 的下界 L 和上界 U。

    T = 答题总数；C = 答对；UC = 用卡作答；UCC = 用卡答对；
    NC = 无卡作答 = T - UC；NCC = 无卡答对 = C - UCC。
    """
    low, high = 0.0, float("inf")
    box = {"uc_min": 0.0, "uc_max": float("inf"), "nc_min": 0.0,
           "nc_max": float("inf"), "c_min": 0.0, "c_max": float("inf"),
           "ucc_min": 0.0, "ncc_min": 0.0,
           "clue_rate_min": 0.0, "clue_rate_max": 100.0,
           "clean_rate_min": 0.0, "clue_acc_min": 0.0,
           "correct_rate_min": 0.0}
    for c in conditions:
        metric, op, v = c["metric"], c["op"], c["target"]
        # 比率的 min_total 是「分母至少多少」：不把它计入可行性，
        # 「无卡作答 ≤800 题 + 无卡正确率 85%（答满 1000 才算）」这种
        # 永远做不完的任务会被放行。
        min_total = int(c.get("min_total") or 0)
        if metric == task_engine.METRIC_ANSWER_TOTAL:
            if op == OP_GE:
                low = max(low, v)
            else:
                high = min(high, v)
        elif metric == task_engine.METRIC_ANSWER_CORRECT:
            if op == OP_GE:
                low = max(low, v)
                box["c_min"] = max(box["c_min"], v)
            else:
                box["c_max"] = min(box["c_max"], v)
        elif metric == task_engine.METRIC_CLUE_TOTAL:
            if op == OP_GE:
                low = max(low, v)
                box["uc_min"] = max(box["uc_min"], v)
            else:
                box["uc_max"] = min(box["uc_max"], v)
        elif metric == task_engine.METRIC_CLEAN_TOTAL:
            if op == OP_GE:
                low = max(low, v)
                box["nc_min"] = max(box["nc_min"], v)
            else:
                box["nc_max"] = min(box["nc_max"], v)
        elif metric == task_engine.METRIC_CLUE_CORRECT:
            if op == OP_GE:
                low = max(low, v)
                box["ucc_min"] = max(box["ucc_min"], v)
            else:
                box["ucc_min"] = box["ucc_min"]
        elif metric == task_engine.METRIC_CLEAN_CORRECT:
            if op == OP_GE:
                low = max(low, v)
                box["ncc_min"] = max(box["ncc_min"], v)
        elif metric == task_engine.METRIC_WORDS_MASTERED:
            if op == OP_GE:
                low = max(low, v * max(1, int(min_attempts or 1)))
        elif metric in (task_engine.METRIC_WORDS_TOUCHED, task_engine.METRIC_PEAK_DAILY):
            if op == OP_GE:
                low = max(low, v)
        elif metric == task_engine.METRIC_CLUE_RATE:
            # 分母是答题总数
            low = max(low, min_total)
            if op == OP_LE:
                box["clue_rate_max"] = min(box["clue_rate_max"], max(0.0, v))
            else:
                box["clue_rate_min"] = max(box["clue_rate_min"], v)
        elif metric == task_engine.METRIC_CORRECT_RATE:
            # 分母是答题总数
            low = max(low, min_total)
            if op == OP_GE:
                box["correct_rate_min"] = max(box["correct_rate_min"], v)
        elif metric == task_engine.METRIC_CLEAN_RATE:
            # 分母是无卡作答数
            low = max(low, min_total)
            box["nc_min"] = max(box["nc_min"], min_total)
            if op == OP_GE:
                box["clean_rate_min"] = max(box["clean_rate_min"], v)
        elif metric == task_engine.METRIC_CLUE_ACCURACY:
            # 分母是用卡作答数
            low = max(low, min_total)
            box["uc_min"] = max(box["uc_min"], min_total)
            if op == OP_GE:
                box["clue_acc_min"] = max(box["clue_acc_min"], v)

    # 用卡率 ≤ r 且用卡量有下限 → T ≥ 用卡量 / r
    if box["clue_rate_max"] < 100 and box["uc_min"] > 0:
        low = max(low, box["uc_min"] * 100.0 / max(box["clue_rate_max"], 0.01))
    # 用卡率 ≥ r 且用卡量有上限 → T ≤ 用卡量 / r
    if box["clue_rate_min"] > 0 and box["uc_max"] < float("inf"):
        high = min(high, box["uc_max"] * 100.0 / box["clue_rate_min"])
    # 正确率 ≥ r 且答对量有上限 → T ≤ 答对 / r
    if box["correct_rate_min"] > 0 and box["c_max"] < float("inf"):
        high = min(high, box["c_max"] * 100.0 / box["correct_rate_min"])
    return low, high, box


def _feasible_at(total, box):
    """固定总答题量 T 时，检查用卡/无卡/答对能否同时满足。"""
    t = float(total)
    if t < 0:
        return False
    uc_lo = max(box["uc_min"], box["clue_rate_min"] / 100.0 * t)
    uc_hi = min(t, box["uc_max"], box["clue_rate_max"] / 100.0 * t)
    if uc_lo > uc_hi + 1e-9:
        return False
    nc_lo = max(box["nc_min"], t - uc_hi)
    nc_hi = min(t, box["nc_max"], t - uc_lo)
    if nc_lo > nc_hi + 1e-9:
        return False
    ucc_lo = max(box["ucc_min"], box["clue_acc_min"] / 100.0 * uc_hi)
    ucc_hi = min(uc_hi, box["ucc_min"] + uc_hi)
    if ucc_lo > ucc_hi + 1e-9:
        return False
    ncc_lo = max(box["ncc_min"], box["clean_rate_min"] / 100.0 * nc_hi)
    c_lo = max(box["c_min"], box["correct_rate_min"] / 100.0 * t, ucc_lo + ncc_lo)
    c_hi = min(t, box["c_max"], ucc_hi + nc_hi)
    return c_lo <= c_hi + 1e-9


def answer_range(conditions, min_attempts=3, cap=1000000):
    """返回 (下界, 上界, 是否可行)。上界可能为 inf。"""
    low, high, box = _answer_bounds(conditions, min_attempts)
    if low > high + 1e-9:
        return low, high, False
    probes = [low]
    if high < float("inf"):
        probes.append(high)
    else:
        probes.append(max(low, min(cap, low + 100000)))
    ok = any(_feasible_at(t, box) for t in probes)
    return low, high, ok


def _pair_range(conditions, metric_total, metric_pass):
    """辞海/国学的「达标≤总数」检查。"""
    total_lo, total_hi = 0.0, float("inf")
    pass_lo = 0.0
    for c in conditions:
        v = c["target"]
        if c["metric"] == metric_total:
            if c["op"] == OP_GE:
                total_lo = max(total_lo, v)
            else:
                total_hi = min(total_hi, v)
        elif c["metric"] == metric_pass and c["op"] == OP_GE:
            pass_lo = max(pass_lo, v)
    if pass_lo > 0 and total_hi < float("inf") and pass_lo > total_hi + 1e-9:
        return pass_lo, total_hi, False
    return total_lo, total_hi, True


# ---------------------------------------------------------------- 校验

def check_task_conditions(metric, category, conditions, *, reset_rule="weekly",
                          mode_id=0, max_clue_rate=0, target_count=1,
                          min_attempts=3):
    """保存前体检，返回错误文案列表；空列表表示可以保存。"""
    conditions = normalize_conditions(conditions)
    if not conditions:
        return []

    errors = []
    reset = str(reset_rule or "daily").lower()
    category = str(category or "common").strip().lower()
    limit = MAX_CONDITIONS.get(reset, 2)
    if limit <= 0:
        return ["每日任务是闸门，只保留一个主指标，不能加附加条件"]
    if len(conditions) > limit:
        return ["%s最多加 %d 条附加条件，当前 %d 条"
                % (task_engine.PERIOD_LABELS.get(reset, reset), limit, len(conditions))]

    seen = {str(metric or "")}
    for c in conditions:
        key = c["metric"]
        if key not in task_engine.METRIC_SPECS:
            errors.append("未知统计口径：%s" % key)
            continue
        if key in seen:
            errors.append("「%s」重复配置了，同一口径只能出现一次"
                          % task_engine.METRIC_SPECS[key]["label"])
        seen.add(key)
        if c["op"] not in ops_for(key):
            errors.append("「%s」不支持 %s，只能按 %s 配置"
                          % (task_engine.METRIC_SPECS[key]["label"], c["op"],
                             " / ".join(ops_for(key))))
        if c["target"] < 0:
            errors.append("「%s」的目标值不能为负数"
                          % task_engine.METRIC_SPECS[key]["label"])

    # 科目闸
    task_subject = category if category in ("english", "chinese", "guoxue") else ""
    for c in conditions:
        key = c["metric"]
        if key not in task_engine.METRIC_SPECS:
            continue
        subj = subject_of(key)
        if is_portable(key) or subj == "any":
            continue
        if task_subject and subj != task_subject:
            errors.append("「%s」属于%s，不能挂到%s任务上" % (
                task_engine.METRIC_SPECS[key]["label"],
                {"english": "英语", "chinese": "辞海", "guoxue": "国学"}.get(subj, subj),
                {"english": "英语", "chinese": "辞海", "guoxue": "国学"}.get(task_subject, task_subject)))

    # 数据源闸：一条任务最多 1 条「局数」条件（除非主指标本身就是局数）
    # 模式覆盖数也属 english_round：占局数条件名额、两条时必须同模式；
    # 但它按「种」计数，不需要绑定具体模式，所以不纳入下面的 mode_id 必填检查。
    round_conds = [c for c in conditions
                   if METRIC_DOMAIN.get(c["metric"]) == DOMAIN_EN_ROUND]
    main_round = METRIC_DOMAIN.get(str(metric or "")) == DOMAIN_EN_ROUND
    if round_conds and not main_round and len(round_conds) > 1:
        errors.append("一条任务最多加 1 条局数条件")
    if main_round and len(round_conds) > 1:
        modes = {c["mode_id"] or int(mode_id or 0) for c in round_conds}
        if len(modes) > 1:
            errors.append("两条局数条件必须统计同一个模式")
    for c in round_conds:
        spec = task_engine.METRIC_SPECS.get(c["metric"], {})
        if spec.get("kind") != "round":
            continue
        if not (c["mode_id"] or int(mode_id or 0)):
            errors.append("「%s」必须绑定具体模式"
                          % spec.get("label", c["metric"]))

    # 比率必须设下限
    for c in conditions:
        if c["metric"] in task_engine.RATE_METRICS and c["min_total"] <= 0:
            errors.append("「%s」必须设置%s（答满多少题才算）" % (
                task_engine.METRIC_SPECS[c["metric"]]["label"],
                task_engine.min_total_label(c["metric"])))

    # 零用卡 / 用卡率条件冲突
    cap = task_engine.clue_cap_of(max_clue_rate)
    clue_conds = [c for c in conditions
                  if c["metric"] in (task_engine.METRIC_CLUE_RATE,
                                     task_engine.METRIC_CLUE_TOTAL,
                                     task_engine.METRIC_CLUE_CORRECT)]
    if cap is not None and clue_conds:
        if cap < 0:
            errors.append("零用卡和用卡类条件冲突，二选一")
        else:
            errors.append("用卡率只能在条件里配一处，先把「用卡率上限」清空")

    if errors:
        return errors

    # 逻辑闸：区间求交（主指标本身也算一条约束，否则「答对 1500 + 总数 ≤1000」查不出来）
    main_cond = {"metric": str(metric or ""), "op": OP_GE,
                 "target": max(0, int(target_count or 0)),
                 "min_total": 0, "mode_id": int(mode_id or 0), "params": {}}
    all_conds = list(conditions)
    if main_cond["metric"] in task_engine.METRIC_SPECS:
        all_conds.append(main_cond)

    answer_conds = [c for c in all_conds if domain_of(c["metric"]) == DOMAIN_EN_ANSWER]
    if answer_conds:
        low, high, ok = answer_range(answer_conds, min_attempts)
        if not ok:
            if high < float("inf"):
                errors.append("条件无解：按这些条件总答题量至少要 %d 题，又不能超过 %d 题，请调低其中一个目标"
                              % (int(low), int(high)))
            else:
                errors.append("条件无解：用卡/无卡/正确率互相冲突，请放宽其中一个目标")
        if any(c["metric"] == task_engine.METRIC_WORDS_MASTERED for c in answer_conds):
            for c in answer_conds:
                if c["metric"] == task_engine.METRIC_WORDS_MASTERED:
                    need = int(c["target"] * max(1, int(min_attempts or 1)))
                    if high < float("inf") and need > high:
                        errors.append("%d 个词 × 最少 %d 次 = 至少 %d 题，和答题上限冲突"
                                      % (int(c["target"]), int(min_attempts), need))

    cihai = [c for c in all_conds if domain_of(c["metric"]) == DOMAIN_CIHAI]
    if cihai:
        _, high, ok = _pair_range(cihai, task_engine.METRIC_CIHAI_TOTAL,
                                  task_engine.METRIC_CIHAI_PASS)
        if not ok:
            errors.append("条件无解：达标句数不能超过辞海句数上限")

    guoxue = [c for c in all_conds if domain_of(c["metric"]) == DOMAIN_GUOXUE]
    if guoxue:
        _, high, ok = _pair_range(guoxue, task_engine.METRIC_GUOXUE_TOTAL,
                                  task_engine.METRIC_GUOXUE_CORRECT)
        if not ok:
            errors.append("条件无解：国学答对不能超过国学题数上限")

    return errors


def check_edit_guard(old_conditions, new_conditions, started):
    """进行中的任务不允许改条件，只能改目标。"""
    if not started:
        return None
    old = normalize_conditions(old_conditions)
    new = normalize_conditions(new_conditions)
    if old == new:
        return None
    return "任务已经开始，附加条件不能修改；要换条件请新建下一期"


def summarize_bounds(conditions, min_attempts=3):
    """调试/后台提示用：把推算出的总答题量区间返回给界面。"""
    conds = [c for c in normalize_conditions(conditions)
             if domain_of(c["metric"]) == DOMAIN_EN_ANSWER]
    if not conds:
        return None
    low, high, ok = answer_range(conds, min_attempts)
    return {"low": int(low), "high": None if high == float("inf") else int(high), "ok": ok}