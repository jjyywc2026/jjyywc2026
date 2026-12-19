# -*- coding: utf-8 -*-
"""把桌面引擎的 task_engine.METRIC_SPECS 导出成手机端 metric_catalog.py。

只在开发机运行；手机端只读生成后的 metric_catalog.py，不依赖桌面工程。
"""
import importlib.util
import io
import os
import pprint

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE_PATH = os.environ.get(
    "TASK_ENGINE_PATH",
    os.path.join(os.path.dirname(HERE), "pythonProject", "task_engine.py"),
)
OUT_PATH = os.path.join(HERE, "metric_catalog.py")


def _load_engine(path):
    spec = importlib.util.spec_from_file_location("task_engine_for_catalog", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_text(te):
    out = io.StringIO()
    out.write("# -*- coding: utf-8 -*-\n")
    out.write('"""手机端指标目录（由桌面引擎 task_engine.METRIC_SPECS 导出，勿在界面写死指标）。\n\n')
    out.write("重新生成：python sync_metric_catalog.py\n\"\"\"\n\n")

    specs = {}
    for key, spec in te.METRIC_SPECS.items():
        specs[key] = {
            "label": spec["label"],
            "unit": spec["unit"],
            "kind": spec["kind"],
            "needs_mode": spec.get("needs_mode", False),
            "allow_min_total": spec.get("allow_min_total", False),
            "allow_clue": spec.get("allow_clue", False),
            "subject": spec.get("subject", "any"),
            "params": spec.get("params", []),
            "hint": spec.get("hint", ""),
            "min_total_label": te.min_total_label(key),
        }

    groups = [{"key": g["key"], "label": g["label"], "metrics": list(g["metrics"])}
              for g in te.metric_groups(None, None)]

    out.write("METRIC_SPECS = ")
    out.write(pprint.pformat(specs, width=100, sort_dicts=False))
    out.write("\n\nMETRIC_GROUPS = ")
    out.write(pprint.pformat(groups, width=100, sort_dicts=False))
    out.write("\n\nMETRIC_LABELS = ")
    out.write(pprint.pformat({k: v["label"] for k, v in specs.items()},
                             width=100, sort_dicts=False))
    out.write("\n\nMETRIC_UNITS = ")
    out.write(pprint.pformat({k: v["unit"] for k, v in specs.items()},
                             width=100, sort_dicts=False))
    out.write("\n\nRATE_METRICS = frozenset((")
    out.write(", ".join(repr(k) for k in sorted(te.RATE_METRICS)))
    out.write("))\n\n")
    out.write('''def min_total_label(metric, short=False):
    spec = METRIC_SPECS.get(str(metric or ""))
    if not spec:
        return "题数" if short else "题数下限"
    label = spec.get("min_total_label") or "题数下限"
    if short:
        return label.replace("数下限", "").replace("下限", "")
    return label


def metric_keys_for_subject(subject):
    """当前学科可选的指标（局数口径只属于英语）。"""
    subject = str(subject or "").strip().lower()
    known = ("english", "chinese", "guoxue")
    out = []
    for group in METRIC_GROUPS:
        for key in group["metrics"]:
            spec = METRIC_SPECS.get(key) or {}
            if spec.get("kind") == "round":
                if subject in known and subject != "english":
                    continue
                out.append(key)
                continue
            if subject in known and str(spec.get("subject") or "any") not in (subject, "any"):
                continue
            out.append(key)
    return out
''')
    return out.getvalue()


def main():
    te = _load_engine(ENGINE_PATH)
    text = build_text(te)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"已生成 {OUT_PATH}（{len(te.METRIC_SPECS)} 个指标）")


if __name__ == "__main__":
    main()
