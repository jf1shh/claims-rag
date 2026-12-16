"""Summarize independent evaluations without treating a regrade as new evidence."""
from collections import defaultdict
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def runs(directory):
    found = []
    for path in sorted(directory.glob("results-*.json")):
        answers = path.with_name(path.name.replace("results-", "answers-", 1))
        if not answers.is_file():
            continue
        scores = json.loads(path.read_text(encoding="utf-8"))
        meta = scores.get("summary", {})
        if not meta.get("answers_created_utc") or not meta.get("judge_model") or meta.get("judge_is_generator") is not False:
            continue
        if meta.get("development_run") or meta.get("generator_model") == meta.get("judge_model"):
            continue
        data = json.loads(answers.read_text(encoding="utf-8"))
        if data.get("created_utc") != meta["answers_created_utc"] or data.get("generator_model") != meta["generator_model"]:
            continue
        by_id = {r["id"]: r for r in data["rows"] if r.get("group") == "golden"}
        rows = [dict(r, reference=by_id[r["id"]]["reference"]) for r in scores["results"]
                if r["id"] in by_id and r["query"] == by_id[r["id"]]["query"]]
        if rows:
            found.append((meta, rows))
    return sorted(found, key=lambda pair: pair[0]["answers_created_utc"])


def trends(history):
    if not history:
        return []
    latest = history[-1][0]
    seen = defaultdict(dict)
    for meta, rows in history:
        if any(meta[k] != latest[k] for k in ("judge_model", "generator_model")):
            continue
        for row in rows:
            seen[row["id"]][meta["answers_created_utc"]] = row
    weak = []
    for name, times in seen.items():
        last = times[max(times)]
        same = [r for r in times.values() if all(r[k] == last[k] for k in ("query", "reference", "claim_id"))]
        for metric, cutoff in (("correctness", 0.70), ("faithfulness", 0.60)):
            score = last.get(metric)
            if score is not None and score < cutoff:
                weak.append(dict(id=name, metric=metric, latest=score,
                                 attempts=sum(r.get(metric) is not None for r in same),
                                 weak=sum(r.get(metric) is not None and r[metric] < cutoff for r in same)))
    return sorted(weak, key=lambda r: (-r["weak"], r["latest"], r["id"]))


def main(args):
    history = runs(ROOT / "eval")
    if not history:
        print("No matched independent answer and result files.")
        return 0
    meta, rows = history[-1]
    print(f"Latest batch {meta['answers_created_utc']} | {len(rows)} cases | "
          f"{sum(r.get('faithfulness') is None for r in rows)} unscored for faithfulness")
    print("Latest score per case across batches | coverage <0.70 or faithfulness <0.60")
    ids = []
    for r in trends(history)[:args.limit]:
        print(f"{r['weak']}/{r['attempts']} weak | {r['id']} | {r['metric']} {r['latest']:.3f}")
        if r["id"] not in ids and re.fullmatch("[a-z0-9_-]+", r["id"]):
            ids.append(r["id"])
    if ids:
        print("Suggested fresh run: ./run eval --ids " + ",".join(ids))
    else:
        print("No scored cases below the thresholds.")
    return 0
