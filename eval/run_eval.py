"""
Domain-grounded retrieval + groundedness evaluation for ClaimsRAG.

Two things are measured, both against the golden query set in golden_queries.py:

1. Retrieval quality: naive (vector-only) vs. the app's actual hybrid
   (vector + FTS5 + RRF + cross-encoder rerank) pipeline, scored with Ragas
   Context Precision / Context Recall against a verified reference answer.
   This is the headline "did the hybrid-search work pay off" number.

2. Groundedness: Faithfulness of the live agentic router's actual generated
   answers (via /api/chat, online Lemonade mode) against the sources it
   cites — i.e. does the real system's output stay grounded in what it
   retrieved, not just in retrieval quality in isolation.

3. Correctness: FactualCorrectness (mode="recall") of the live answer against
   the verified `reference` answer in golden_queries.py. This exists because
   Faithfulness alone missed a real bug (see CLAUDE.md Debugging History,
   chen-custom-equipment-cap): an answer can be perfectly grounded in
   retrieved context and still be wrong if it only reasons about one of
   several relevant line items. Faithfulness checks response-vs-context;
   this checks response-vs-ground-truth — what fraction of the reference's
   claims are actually covered by the response — so a response that drops a
   claim present in the reference now measurably loses recall even when
   every claim it does make is true. Deliberately NOT mode="f1"/"precision":
   an early run showed verbose-but-correct answers scoring low because
   precision penalizes true elaboration pulled from other retrieved sources
   that simply isn't in the terse reference text. Faithfulness already
   covers unsupported/fabricated claims; recall is the missing piece.

Generator: whatever model the app is using (the one loaded in Lemonade).
Judge: named separately by the EVAL_JUDGE_* settings (eval/judge_config.py). Left
unset, the judge is the generator's own model, as before, and the results file
says so (`judge_is_generator: true`): a model grading its own answers.

The run has two stages, so one GPU can use a different judge:

  --stage answers   retrieval and /api/chat for every question; writes an answers
                    file (questions, retrieved passages, answers). Needs the app
                    and the generator. No judge.
  --stage judge     scores an answers file. Needs only the judge endpoint. Run it
                    again with another judge, or with EVAL_JUDGE_REPEATS, to judge
                    the very same answers twice.
  --stage all       both, in one go (the default, and the old behaviour).

Usage:
    .venv/bin/python eval/run_eval.py
    .venv/bin/python eval/run_eval.py --stage answers --answers eval/answers.json
    EVAL_JUDGE_MODEL=<judge> .venv/bin/python eval/run_eval.py --stage judge \
        --answers eval/answers.json --out eval/results-<date>.json --require-separate-judge

Guide: docs/operations/evaluation-runs.md
"""
import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import eval_stats  # noqa: E402 - after the sys.path lines above
from golden_queries import GOLDEN_QUERIES  # noqa: E402
from judge_config import DEFAULT_BASE_URL, JudgeConfigError, resolve_judge  # noqa: E402

ANSWERS_KIND = "claimsrag-eval-answers"
JUDGED_METRICS = ("naive_precision", "naive_recall", "hybrid_precision", "hybrid_recall", "faithfulness", "correctness")

APP_URL = os.environ.get("EVAL_APP_URL", "http://127.0.0.1:8000")
LM_STUDIO_URL = "http://127.0.0.1:13305"
TOP_K = 4
JUDGE_CONCURRENCY = 2


def get_loaded_model() -> str:
    """Return the id of a chat model actually resident in Lemonade.

    `/v1/models` lists what is *available*, not what is *loaded* — it returns
    every model on disk even when none is resident, so a check against it
    always passes and the first completion then fails with
    `400 - No models loaded`. `/api/v0/models` carries a real `state` field
    (`loaded` / `not-loaded`), so gate on that instead.

    Current Lemonade builds return `state: null` for every `/api/v0/models`
    entry (seen 2026-10-16), so its `/api/v1/health` `all_models_loaded` list
    is checked first: it names what is actually resident.
    """
    try:
        r = requests.get(f"{LM_STUDIO_URL}/api/v1/health", timeout=5)
        r.raise_for_status()
        resident = r.json().get("all_models_loaded")
    except Exception:
        resident = None
    if resident:
        chat = [m for m in resident if m.get("type") not in ("embedding", "embeddings")]
        return (chat or resident)[0]["model_name"]

    try:
        r = requests.get(f"{LM_STUDIO_URL}/api/v0/models", timeout=5)
        r.raise_for_status()
        entries = r.json()["data"]
    except Exception:
        # Not Lemonade (or too old for /api/v0) — fall back to the OpenAI
        # listing, which cannot distinguish loaded from available.
        r = requests.get(f"{LM_STUDIO_URL}/v1/models", timeout=5)
        r.raise_for_status()
        data = r.json()["data"]
        if not data:
            raise RuntimeError("No models served at {}.".format(LM_STUDIO_URL)) from None
        return data[0]["id"]

    loaded = [m for m in entries if m.get("state") == "loaded"]
    if not loaded:
        available = ", ".join(m["id"] for m in entries) or "(none)"
        raise RuntimeError(
            "No model is loaded in Lemonade — {} lists models but none are "
            "resident.\nAvailable: {}\nLoad one first, e.g.:\n"
            "  lemonade load Qwen3-Coder-30B-A3B-Instruct-GGUF --ctx-size 32768"
            .format(LM_STUDIO_URL, available)
        )

    # Prefer a chat model; embedding models are loaded alongside but cannot
    # answer the golden queries.
    chat = [m for m in loaded if m.get("type") != "embeddings"]
    return (chat or loaded)[0]["id"]


def search(query: str, claim_id, mode: str) -> list[dict]:
    r = requests.post(
        f"{APP_URL}/api/eval/search",
        json={"query": query, "claim_id": claim_id, "mode": mode, "top_k": TOP_K},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["matches"]


def chat(query: str, claim_id) -> dict:
    r = requests.post(
        f"{APP_URL}/api/chat",
        json={"query": query, "claim_id": claim_id, "engine": "lm-studio"},
        timeout=90,
    )
    r.raise_for_status()
    return r.json()


async def score_context_metrics(precision_metric, recall_metric, user_input, reference, retrieved_contexts):
    if not retrieved_contexts:
        return 0.0, 0.0
    try:
        prec = await precision_metric.ascore(
            user_input=user_input, reference=reference, retrieved_contexts=retrieved_contexts
        )
        rec = await recall_metric.ascore(
            user_input=user_input, retrieved_contexts=retrieved_contexts, reference=reference
        )
        return prec.value, rec.value
    except Exception as e:
        print(f"    ! scoring failed: {e}")
        return None, None


async def score_faithfulness(faithfulness_metric, user_input, response, retrieved_contexts):
    if not retrieved_contexts or not response:
        return None
    try:
        result = await faithfulness_metric.ascore(
            user_input=user_input, response=response, retrieved_contexts=retrieved_contexts
        )
        return result.value
    except Exception as e:
        print(f"    ! faithfulness scoring failed: {e}")
        return None


async def score_correctness(correctness_metric, response, reference):
    if not response or not reference:
        return None
    try:
        result = await correctness_metric.ascore(response=response, reference=reference)
        return result.value
    except Exception as e:
        print(f"    ! correctness scoring failed: {e}")
        return None


def select_rows(group: str = "golden", ids=None) -> list[dict]:
    """The questions to run: the original golden set, the hard group, or both."""
    rows = []
    if group in ("golden", "all"):
        rows += [dict(row, group="golden") for row in GOLDEN_QUERIES]
    if group in ("hard", "all"):
        from golden_hard_queries import HARD_GOLDEN_QUERIES
        rows += [dict(row, group="hard") for row in HARD_GOLDEN_QUERIES]
    if ids:
        wanted = set(ids)
        unknown = wanted - {row["id"] for row in rows}
        if unknown:
            raise ValueError(f"unknown question id(s) in group {group!r}: {', '.join(sorted(unknown))}")
        rows = [row for row in rows if row["id"] in wanted]
    return rows


def _as_list(value) -> list:
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def collect_answers(rows, *, generator_model, search_fn=None, chat_fn=None, log=print) -> dict:
    """Stage 1: retrieval in both modes and the live answer for every question. No judge."""
    search_fn, chat_fn = search_fn or search, chat_fn or chat
    collected = []
    for index, q in enumerate(rows):
        log(f"[{index + 1}/{len(rows)}] {q['id']}")
        naive = search_fn(q["query"], q["claim_id"], "naive")
        hybrid = search_fn(q["query"], q["claim_id"], "hybrid_rerank")
        item = {
            "id": q["id"], "group": q.get("group", "golden"), "claim_id": q["claim_id"], "query": q["query"],
            "reference": q["reference"], "source": _as_list(q.get("source")), "avoid": _as_list(q.get("avoid")),
            "naive_top_filenames": [m["filename"] for m in naive], "naive_contexts": [m["content"] for m in naive],
            "hybrid_top_filenames": [m["filename"] for m in hybrid], "hybrid_contexts": [m["content"] for m in hybrid],
            "answer": None, "answer_contexts": [], "chat_error": None,
        }
        try:
            result = chat_fn(q["query"], q["claim_id"])
            # This stage is for the live model's answer. The app's rule-based fallback, or its
            # "model unavailable" reply, is not one, so the row fails instead of being scored.
            engine = str(result.get("engine") or "")
            if "simulated" in engine or engine == "unavailable":
                raise RuntimeError(f"no live model answer (engine: {engine})")
            item["answer"] = result.get("answer", "")
            contexts = [s["content"] for s in result.get("sources", [])]
            # The LLM is also grounded in the claim dossier markdown injected
            # directly into its prompt (not a search result, so it isn't in
            # `sources`). Score against both, or claim-scoped answers that
            # correctly cite dossier figures look unfaithful when they aren't.
            if result.get("claim_dossier"):
                contexts.append(result["claim_dossier"])
            # /api/chat also appends the computed audit to the answer. Freeze
            # its independent tool output for faithfulness only, never search.
            section = result.get("tool_section")
            if isinstance(section, str) and section.strip():
                contexts.append(section)
            item["answer_contexts"] = contexts
        except Exception as e:
            log(f"    ! /api/chat failed: {e}")
            item["chat_error"] = f"{type(e).__name__}: {e}"
        collected.append(item)
    return {"kind": ANSWERS_KIND, "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generator_model": generator_model, "top_k": TOP_K, "rows": collected}


def load_answers(path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("kind") != ANSWERS_KIND or not isinstance(data.get("rows"), list):
        raise ValueError(f"{path} is not an answers file written by --stage answers")
    return data


def build_metrics(judge):
    """The four Ragas metrics, all on one judge."""
    # ragas_lm_studio first: it installs a shim that the ragas import needs.
    from ragas_lm_studio import get_lm_studio_judge  # isort: skip
    from ragas.metrics.collections import ContextPrecision, ContextRecall, FactualCorrectness, Faithfulness

    llm = get_lm_studio_judge(judge.model, base_url=judge.base_url, api_key=judge.api_key,
                              disable_thinking=judge.disable_thinking)
    return {
        "precision": ContextPrecision(llm=llm),
        "recall": ContextRecall(llm=llm),
        "faithfulness": Faithfulness(llm=llm),
        # mode="recall" (not the default "f1"): a first f1 run showed verbose-but-
        # correct answers scoring low because precision penalizes any elaboration
        # not in the terse `reference` text (extra true context pulled from other
        # retrieved sources counts as an unsupported claim). Faithfulness already
        # catches unsupported/fabricated claims against retrieved context; what's
        # missing and worth adding here is recall — did the answer cover every
        # fact the reference says it must — which is exactly the failure mode
        # (chen-custom-equipment-cap: one line item reasoned about, one dropped)
        # that motivated this metric in the first place.
        "correctness": FactualCorrectness(llm=llm, mode="recall"),
    }


def _settle(runs: list) -> tuple:
    """`(score, runs)` for one metric of one answer: the mean of the repeats that scored."""
    return eval_stats.mean(runs, digits=4), runs


async def judge_answers(answers: dict, metrics: dict, *, repeats: int = 1, log=print) -> list[dict]:
    """Stage 2: scores every row of an answers file. Each metric is judged `repeats` times."""
    sem = asyncio.Semaphore(JUDGE_CONCURRENCY)

    async def bounded(coroutine):
        async with sem:
            return await coroutine

    results = []
    rows = answers["rows"]
    for index, item in enumerate(rows):
        log(f"[{index + 1}/{len(rows)}] {item['id']}")
        runs = {key: [] for key in JUDGED_METRICS}
        for _ in range(repeats):
            for mode in ("naive", "hybrid"):
                precision, recall = await bounded(score_context_metrics(
                    metrics["precision"], metrics["recall"], item["query"], item["reference"], item[f"{mode}_contexts"]))
                runs[f"{mode}_precision"].append(precision)
                runs[f"{mode}_recall"].append(recall)
            answer = item.get("answer")
            runs["faithfulness"].append(await bounded(score_faithfulness(
                metrics["faithfulness"], item["query"], answer, item.get("answer_contexts") or [])))
            runs["correctness"].append(await bounded(score_correctness(metrics["correctness"], answer, item["reference"])))

        row = {"id": item["id"], "group": item.get("group", "golden"), "claim_id": item["claim_id"], "query": item["query"]}
        for key in JUDGED_METRICS:
            row[key], scored = _settle(runs[key])
            if repeats > 1:
                row[f"{key}_runs"] = scored
                row[f"{key}_spread"] = eval_stats.spread(scored)
        row["naive_top_filenames"] = item["naive_top_filenames"]
        row["hybrid_top_filenames"] = item["hybrid_top_filenames"]
        # Decided by filenames alone, so no judge can move them.
        if item.get("source"):
            row["source_in_top"] = all(name in item["hybrid_top_filenames"] for name in item["source"])
        if item.get("avoid"):
            row["avoid_ranked_first"] = bool(item["hybrid_top_filenames"]) and item["hybrid_top_filenames"][0] in item["avoid"]
        if item.get("chat_error"):
            row["chat_error"] = item["chat_error"]
        results.append(row)
        log(f"    naive  P={row['naive_precision']} R={row['naive_recall']}")
        log(f"    hybrid P={row['hybrid_precision']} R={row['hybrid_recall']}")
        log(f"    faithfulness={row['faithfulness']}  correctness={row['correctness']}")
    return results


def summarise(results: list[dict], *, provenance: dict, elapsed: float, answers_created_utc=None) -> dict:
    summary = {
        # `model` stays the generator, as it always was; the judge is named beside it.
        "model": provenance.get("generator_model"),
        **provenance,
        "n_queries": len(results),
        "groups": sorted({row.get("group", "golden") for row in results}),
    }
    for key in JUDGED_METRICS:
        summary[f"{key}_avg"] = eval_stats.mean(row[key] for row in results)
        summary[f"{key}_ci95"] = eval_stats.bootstrap_ci(row[key] for row in results)
    if provenance.get("judge_repeats", 1) > 1:
        # Mean over answers of the spread between repeated judgings of the same answer.
        summary["judge_spread"] = {key: eval_stats.mean(row.get(f"{key}_spread") for row in results) for key in JUDGED_METRICS}
    with_source = [row for row in results if "source_in_top" in row]
    if with_source:
        summary["source_in_top_rate"] = round(sum(row["source_in_top"] for row in with_source) / len(with_source), 3)
    with_avoid = [row for row in results if "avoid_ranked_first" in row]
    if with_avoid:
        summary["avoid_ranked_first"] = sum(row["avoid_ranked_first"] for row in with_avoid)
    summary.update({
        "elapsed_seconds": round(elapsed, 1),
        "answers_created_utc": answers_created_utc,
        "judged_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "metric_samples": {key: {"scored": sum(isinstance(r[key], (int, float)) for r in results),
                                 "failed": sum(not isinstance(r[key], (int, float)) for r in results)}
                           for key in JUDGED_METRICS},
        "correctness_mode": "recall (reference-fact coverage)",
    })
    return summary


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def main(argv=None) -> int:
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="ClaimsRAG golden-set evaluation (see docs/operations/evaluation-runs.md).")
    parser.add_argument("--stage", choices=("all", "answers", "judge"), default="all")
    parser.add_argument("--group", choices=("golden", "hard", "all"), default="golden",
                        help="golden: the original set. hard: eval/golden_hard_queries.py (ingest eval/hard_corpus first)")
    parser.add_argument("--ids", default="", help="comma-separated question ids, to run a few")
    parser.add_argument("--answers", default=None,
                        help="answers file: written by --stage answers (default eval/answers.json), read by --stage judge, "
                             "also written by --stage all when given")
    parser.add_argument("--out", default=str(here / "results.json"), help="results file (stages all and judge)")
    parser.add_argument("--require-separate-judge", action="store_true",
                        help="refuse to score when the judge is the model that wrote the answers")
    args = parser.parse_args(argv)

    print("=== ClaimsRAG Domain-Grounded Evaluation ===\n")
    start = time.time()
    try:
        if args.stage == "judge":
            if not args.answers:
                parser.error("--stage judge needs --answers FILE")
            answers = load_answers(args.answers)
        else:
            rows = select_rows(args.group, [i.strip() for i in args.ids.split(",") if i.strip()])
            generator_model = get_loaded_model()
            print(f"Generator model (Lemonade): {generator_model}\n")
            answers = collect_answers(rows, generator_model=generator_model)
            if args.stage == "answers" or args.answers:
                answers_path = Path(args.answers or here / "answers.json")
                _write_json(answers_path, answers)
                print(f"\nAnswers written to {answers_path}")
            if args.stage == "answers":
                print("Swap in the judge model, then run: eval/run_eval.py --stage judge --answers", answers_path)
                return 0

        generator_model = answers.get("generator_model")
        environ = dict(os.environ)
        judge_on_local_server = not environ.get("EVAL_JUDGE_BASE_URL")
        if args.stage == "judge" and judge_on_local_server and not environ.get("EVAL_JUDGE_MODEL"):
            # The model was swapped between the stages: the judge is what is loaded now.
            environ["EVAL_JUDGE_MODEL"] = get_loaded_model()
        judge = resolve_judge(environ, generator_model=generator_model, generator_base_url=f"{LM_STUDIO_URL}/v1"
                              if LM_STUDIO_URL else DEFAULT_BASE_URL, require_separate=args.require_separate_judge)
    except (JudgeConfigError, ValueError, RuntimeError, OSError, requests.RequestException) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    provenance = judge.provenance(generator_model)
    print(f"Judge model: {judge.model} at {judge.host}" + (f", {judge.repeats} judgings per answer" if judge.repeats > 1 else ""))
    if provenance["judge_is_generator"]:
        print("NOTE: the judge is the model that wrote the answers. This run is self-graded.")
    print()

    results = asyncio.run(judge_answers(answers, build_metrics(judge), repeats=judge.repeats))
    elapsed = time.time() - start
    print(f"\nCompleted {len(results)} queries in {elapsed:.1f}s\n")
    summary = summarise(results, provenance=provenance, elapsed=elapsed, answers_created_utc=answers.get("created_utc"))

    def shown(key):
        interval = summary.get(f"{key}_ci95")
        return f"{summary[f'{key}_avg']}" + (f" (95% interval {interval[0]} to {interval[1]})" if interval else "")

    print("=== Summary ===")
    print(f"Context Precision:  naive={shown('naive_precision')}  hybrid+rerank={shown('hybrid_precision')}")
    print(f"Context Recall:     naive={shown('naive_recall')}  hybrid+rerank={shown('hybrid_recall')}")
    print(f"Faithfulness (live agentic answers): {shown('faithfulness')}")
    print(f"Factual Correctness (live agentic answers vs. reference): {shown('correctness')}")
    if "judge_spread" in summary:
        print(f"Judge spread between repeated judgings of one answer: {summary['judge_spread']}")

    out_path = Path(args.out)
    _write_json(out_path, {"summary": summary, "results": results})
    print(f"\nFull results written to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
