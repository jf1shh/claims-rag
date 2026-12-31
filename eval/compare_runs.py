"""Is the difference between two golden runs more than noise?

Compares two results files from eval/run_eval.py question by question: for each metric,
the mean of `new - old` over the questions scored in both, with a 95% bootstrap interval
(eval/eval_stats.py). A metric is reported `higher` or `lower` only when the whole interval
is on one side of zero. It also lists the questions that moved the most.

Use it for a dependency bump, a prompt change or a model change: run the golden set before
and after, then

    .venv/bin/python eval/compare_runs.py OLD.json NEW.json [--md report.md] [--min-move 0.2]

Exit code: 0 no metric is lower, 1 at least one metric is lower or lost its scores (the old
run scored it and the new run has none, or too few for a verdict), 2 the runs cannot be
compared (a different judge; pass --allow-judge-change to compare anyway).

This complements eval/drift_monitor.py, which checks a run against an accepted baseline
with fixed tolerances. Neither replaces reading the answers that moved.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import eval_stats  # noqa: E402 - after the sys.path line above

METRICS = ("hybrid_precision", "hybrid_recall", "naive_precision", "naive_recall", "faithfulness", "correctness")


def _judge(summary: dict):
    return summary.get("judge_model") or summary.get("model")


def _finite_rows(run: dict) -> list[dict]:
    """The run's rows with NaN and infinite scores read as missing."""
    return [{key: None if isinstance(value, float) and not math.isfinite(value) else value
             for key, value in row.items()} for row in run.get("results") or []]


def compare(old: dict, new: dict, *, min_move: float = 0.2, allow_judge_change: bool = False) -> dict:
    old_summary, new_summary = old.get("summary") or {}, new.get("summary") or {}
    old_rows, new_rows = _finite_rows(old), _finite_rows(new)
    old_ids, new_ids = {row.get("id") for row in old_rows}, {row.get("id") for row in new_rows}
    report = {
        "comparable": True,
        "old": {"generator_model": old_summary.get("model"), "judge_model": _judge(old_summary), "n": len(old_rows)},
        "new": {"generator_model": new_summary.get("model"), "judge_model": _judge(new_summary), "n": len(new_rows)},
        "only_in_old": sorted(old_ids - new_ids), "only_in_new": sorted(new_ids - old_ids),
        "notes": [], "metrics": {}, "moved": [], "unscored": [],
    }
    if _judge(old_summary) != _judge(new_summary):
        report["notes"].append(f"the judge changed ({_judge(old_summary)} to {_judge(new_summary)}): score "
                               "differences may come from the judge, not from the system")
        if not allow_judge_change:
            report["comparable"] = False
            return report
    if old_summary.get("model") != new_summary.get("model"):
        report["notes"].append(f"the generator changed ({old_summary.get('model')} to {new_summary.get('model')})")
    if not old_ids & new_ids:
        report["comparable"] = False
        report["notes"].append("the two runs share no question")
        return report

    for metric in METRICS:
        pairs = eval_stats.paired(old_rows, new_rows, metric)
        report["metrics"][metric] = eval_stats.paired_difference(pairs)
        # Scores that went missing must not read as "no change".
        scored_before = sum(bool(eval_stats.numbers([row.get(metric)])) for row in old_rows if row.get("id") in new_ids)
        # Counted over every old question: leaving questions out must not hide a lost verdict.
        scored_in_old = sum(bool(eval_stats.numbers([row.get(metric)])) for row in old_rows)
        lost_verdict = scored_in_old >= 5 and report["metrics"][metric]["verdict"] == "too_few"
        if (scored_before and not pairs) or lost_verdict:
            report["unscored"].append(metric)
            report["notes"].append(f"{metric}: the old run scored {scored_in_old} question(s), "
                                   f"the new run only {len(pairs)} of them")
        for question, before, after in pairs:
            if abs(after - before) >= min_move:
                report["moved"].append({"id": question, "metric": metric, "old": round(before, 3),
                                        "new": round(after, 3), "difference": round(after - before, 3)})
    report["moved"].sort(key=lambda item: (-abs(item["difference"]), item["id"], item["metric"]))
    report["lower"] = [metric for metric, result in report["metrics"].items() if result["verdict"] == "lower"]
    return report


def render_markdown(report: dict, old_name: str, new_name: str) -> str:
    lines = [f"# Run comparison: `{old_name}` to `{new_name}`", ""]
    for side in ("old", "new"):
        info = report[side]
        lines.append(f"- {side}: generator `{info['generator_model']}`, judge `{info['judge_model']}`, {info['n']} questions")
    lines += [f"- note: {note}" for note in report["notes"]]
    if not report["comparable"]:
        return "\n".join(lines + ["", "**Not comparable.**", ""])
    lines += ["", "| Metric | Questions | Mean difference | 95% interval | Verdict |", "|---|---|---|---|---|"]
    for metric, result in report["metrics"].items():
        interval = f"{result['ci95'][0]} to {result['ci95'][1]}" if result["ci95"] else "n/a"
        lines.append(f"| {metric} | {result['n']} | {result['mean_difference']} | {interval} | {result['verdict']} |")
    if report["moved"]:
        lines += ["", "Questions that moved the most (read these answers):", ""]
        lines += [f"- `{item['id']}` {item['metric']}: {item['old']} to {item['new']}" for item in report["moved"][:15]]
    for label, ids in (("Only in the old run", report["only_in_old"]), ("Only in the new run", report["only_in_new"])):
        if ids:
            lines += ["", f"{label}: " + ", ".join(f"`{i}`" for i in ids)]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("old")
    parser.add_argument("new")
    parser.add_argument("--min-move", type=float, default=0.2, help="list questions whose score moved at least this much")
    parser.add_argument("--allow-judge-change", action="store_true")
    parser.add_argument("--md", default=None, help="also write the report as Markdown")
    parser.add_argument("--json", default=None, help="also write the report as JSON")
    args = parser.parse_args(argv)
    try:
        old = json.loads(Path(args.old).read_text(encoding="utf-8"))
        new = json.loads(Path(args.new).read_text(encoding="utf-8"))
        for name, data in ((args.old, old), (args.new, new)):
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise ValueError(f"{name} is not a results file from eval/run_eval.py")
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    report = compare(old, new, min_move=args.min_move, allow_judge_change=args.allow_judge_change)
    text = render_markdown(report, Path(args.old).name, Path(args.new).name)
    print(text)
    if args.md:
        Path(args.md).write_text(text, encoding="utf-8")
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if not report["comparable"]:
        return 2
    return 1 if report["lower"] or report["unscored"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
