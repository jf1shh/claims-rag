"""Incremental development scoring. Never used by the fresh benchmark command."""
import asyncio
import hashlib
import json
import os
from importlib.metadata import version
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".cache" / "feedback" / "scores"
METRICS = ("naive_precision", "naive_recall", "hybrid_precision", "hybrid_recall", "faithfulness", "correctness")


def key(item, settings):
    data = json.dumps([item, settings], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def complete(item, scores):
    if item.get("chat_error") or not item.get("answer"):
        return False
    for metric in METRICS:
        value = scores.get(metric)
        if metric == "faithfulness" and not item.get("answer_contexts") and value is None:
            continue
        if type(value) not in (float, int) or not 0 <= value <= 1:
            return False
    return True


def cached(path, row):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("id") == row["id"] and complete(row, data):
            return data
    except (OSError, ValueError):
        # Missing, unreadable or corrupt cache entry: treat as a miss and score again.
        pass
    return None


async def score(ev, rows, judge, signature, fresh):
    metrics = None
    results, reused = [], []
    CACHE.mkdir(parents=True, exist_ok=True)
    for i, row in enumerate(rows, 1):
        path = CACHE / (key(row, signature) + ".json")
        result = None if fresh else cached(path, row)
        if result is not None:
            reused.append(row["id"])
        else:
            if metrics is None:
                metrics = ev.build_metrics(judge)
                for metric in metrics.values():
                    metric.llm.model_args["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
            print(f"Judge {i}/{len(rows)} | {row['id']}", flush=True)
            result, = await ev.judge_answers({"rows": [row]}, metrics, log=lambda *_: None)
            if complete(row, result):
                # Cache numerical scores only. Rebuild metadata from the fingerprinted input.
                temp = path.with_suffix(f".{os.getpid()}.tmp")
                temp.write_text(json.dumps({k: result[k] for k in (*METRICS, "id")}), encoding="utf-8")
                temp.replace(path)
        scores = {k: result[k] for k in METRICS}
        result = {k: row[k] for k in ("id", "query", "claim_id", "group", "naive_top_filenames", "hybrid_top_filenames")}
        result.update(scores)
        if row.get("source"):
            result["source_in_top"] = all(n in row["hybrid_top_filenames"] for n in row["source"])
        if row.get("avoid"):
            names = row["hybrid_top_filenames"]
            result["avoid_ranked_first"] = bool(names and names[0] in row["avoid"])
        results.append(result)
    return results, reused


def main(args):
    sys.path.insert(0, str(ROOT / "eval"))
    import run_eval as ev
    start = time.monotonic()
    data = ev.load_answers(args.answers)
    rows = data["rows"]
    generator = data.get("generator_model")
    if not generator or not rows or any(r.get("chat_error") or not r.get("answer") for r in rows):
        raise ValueError("Need completed answers with a recorded generator.")
    ids = {r["id"] for r in rows}
    if len(ids) != len(rows):
        raise ValueError("Duplicate question IDs.")
    if args.ids:
        wanted = set(args.ids.split(","))
        if not wanted <= ids:
            raise ValueError(f"Unknown IDs: {sorted(wanted - ids)}")
        rows = [r for r in rows if r["id"] in wanted]
    model = ev.get_loaded_model()
    judge = ev.resolve_judge({"EVAL_JUDGE_MODEL": model}, generator_model=generator, require_separate=True)
    settings = {"judge": model, "generator": generator, "python": sys.version, "revision": args.revision,
                "thinking": False, "packages": {p: version(p) for p in ("openai", "ragas", "instructor", "pydantic")},
                "code": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in
                         (Path(__file__), *(ROOT / "eval").glob("*.py"))}}
    results, reused = asyncio.run(score(ev, rows, judge, settings, args.fresh))
    summary = ev.summarise(results, provenance=judge.provenance(generator), elapsed=time.monotonic() - start,
                           answers_created_utc=data.get("created_utc"))
    summary.update(development_run=True, reused_ids=reused, settings=settings)
    output = CACHE.parent / "last-score.json"
    temp = output.with_suffix(f".{os.getpid()}.tmp")
    ev._write_json(temp, {"summary": summary, "results": results})
    temp.replace(output)
    print(f"Development only | {len(results)-len(reused)} fresh | {len(reused)} cached | "
          f"coverage {summary['correctness_avg']} | faithfulness {summary['faithfulness_avg']} | "
          f"{summary['elapsed_seconds']}s")
    print(f"Report: {output.relative_to(ROOT)}")
    incomplete = [r["id"] for row, r in zip(rows, results, strict=True) if not complete(row, r)]
    if incomplete:
        print("Incomplete, rerun:", ", ".join(incomplete))
        return 1
    return 0
