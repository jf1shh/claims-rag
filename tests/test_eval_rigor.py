"""Offline tests for the evaluation runner's stages, judge settings, statistics and run comparison.

No model, no network and no Ragas: the judge is a fake metric object, the app is two functions.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (str(ROOT), str(ROOT / "eval")):
    if path not in sys.path:
        sys.path.insert(0, path)

from eval import compare_runs, eval_stats, run_eval  # noqa: E402
from eval.drift_monitor import compare as drift_compare  # noqa: E402
from eval.judge_config import JudgeConfigError, resolve_judge  # noqa: E402

GENERATOR = "local-generator-30b"

# --- statistics --------------------------------------------------------------


def test_given_scores_then_the_interval_contains_the_mean_and_is_repeatable():
    values = [1.0, 0.5, 0.75, 1.0, 0.0, 0.9, 0.6, None, "n/a"]

    first, second = eval_stats.bootstrap_ci(values), eval_stats.bootstrap_ci(values)

    assert first == second
    assert first[0] < eval_stats.mean(values) < first[1]


def test_given_a_failed_judging_then_it_is_left_out_and_never_counted_as_zero():
    assert eval_stats.mean([1.0, None, 1.0]) == 1.0
    assert eval_stats.numbers([True, 0.5, None, "0.9"]) == [0.5]


@pytest.mark.parametrize("values", [[], [0.4], [None, None]])
def test_given_fewer_than_two_scores_then_no_interval(values):
    assert eval_stats.bootstrap_ci(values) is None


def test_given_identical_scores_then_the_interval_has_no_width():
    assert eval_stats.bootstrap_ci([0.8] * 12) == [0.8, 0.8]


def test_given_repeated_judgings_then_spread_is_their_standard_deviation():
    assert eval_stats.spread([0.5, 0.5, 0.5]) == 0.0
    assert eval_stats.spread([0.0, 1.0]) == pytest.approx(0.707, abs=0.001)
    assert eval_stats.spread([0.9, None]) is None


def _rows(scores, metric="correctness"):
    return [{"id": f"q{index}", metric: value} for index, value in enumerate(scores)]


def test_given_every_question_higher_then_the_verdict_is_higher():
    old, new = _rows([0.2, 0.3, 0.4, 0.5, 0.6, 0.7]), _rows([0.5, 0.6, 0.6, 0.8, 0.9, 1.0])

    result = eval_stats.paired_difference(eval_stats.paired(old, new, "correctness"))

    assert result["verdict"] == "higher" and result["n"] == 6 and result["ci95"][0] > 0


def test_given_differences_on_both_sides_of_zero_then_no_detectable_change():
    old, new = _rows([0.5, 0.5, 0.5, 0.5, 0.5, 0.5]), _rows([1.0, 0.0, 1.0, 0.0, 0.6, 0.4])

    assert eval_stats.paired_difference(eval_stats.paired(old, new, "correctness"))["verdict"] == "no_detectable_change"


def test_given_under_five_shared_questions_then_no_verdict_is_claimed():
    old, new = _rows([0.1, 0.1, 0.1]), _rows([0.9, 0.9, 0.9])

    result = eval_stats.paired_difference(eval_stats.paired(old, new, "correctness"))

    assert result["verdict"] == "too_few" and result["mean_difference"] == 0.8 and result["ci95"] is None


def test_given_a_question_unscored_in_one_run_then_it_is_not_paired():
    old, new = _rows([0.5, None, 0.5]), _rows([0.5, 0.9, None])

    assert [pair[0] for pair in eval_stats.paired(old, new, "correctness")] == ["q0"]


# --- judge settings ----------------------------------------------------------


def test_given_no_settings_then_the_judge_is_the_generator_and_the_record_says_so():
    judge = resolve_judge({}, generator_model=GENERATOR)

    assert (judge.model, judge.local, judge.repeats) == (GENERATOR, True, 1)
    assert judge.provenance(GENERATOR) == {
        "generator_model": GENERATOR, "judge_model": GENERATOR, "judge_host": "127.0.0.1", "judge_local": True,
        "judge_is_generator": True, "judge_repeats": 1}


def test_given_a_different_judge_model_then_the_run_is_not_self_graded():
    judge = resolve_judge({"EVAL_JUDGE_MODEL": "bigger-judge", "EVAL_JUDGE_REPEATS": "3"}, generator_model=GENERATOR)

    assert judge.provenance(GENERATOR)["judge_is_generator"] is False
    assert judge.repeats == 3


@pytest.mark.parametrize("value,disabled", [
    (None, False), ("", False), ("0", False), ("false", False), ("1", True), (" True ", True),
])
def test_judge_only_sends_thinking_override_when_requested(value, disabled):
    env = {} if value is None else {"EVAL_JUDGE_DISABLE_THINKING": value}
    judge = resolve_judge(env, generator_model=GENERATOR)
    # Exercise the real factory and metric wiring without importing the model stack.
    base = Mock()
    with patch.dict(sys.modules, {
        "openai": Mock(), "instructor": Mock(), "ragas.llms.base": base,
        "ragas.metrics.collections": Mock(),
    }):
        sys.modules.pop("ragas_lm_studio", None)
        run_eval.build_metrics(judge)

    base.InstructorModelArgs.assert_called_once_with(max_tokens=4096)
    kwargs = base.InstructorLLM.call_args.kwargs
    if disabled:
        assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
        assert judge.provenance(GENERATOR)["judge_disable_thinking"] is True
    else:
        assert "extra_body" not in kwargs


def test_given_require_separate_and_the_same_model_then_it_refuses():
    with pytest.raises(JudgeConfigError, match="wrote the answers"):
        resolve_judge({}, generator_model=GENERATOR, require_separate=True)
    assert resolve_judge({"EVAL_JUDGE_MODEL": "other"}, generator_model=GENERATOR, require_separate=True).model == "other"


def test_given_a_remote_judge_without_the_acknowledgement_then_it_refuses():
    remote = {"EVAL_JUDGE_BASE_URL": "https://judge.example.com/v1", "EVAL_JUDGE_MODEL": "big"}

    with pytest.raises(JudgeConfigError, match="synthetic"):
        resolve_judge(remote, generator_model=GENERATOR)
    with pytest.raises(JudgeConfigError):
        resolve_judge({**remote, "EVAL_JUDGE_ALLOW_REMOTE": "yes"}, generator_model=GENERATOR)

    judge = resolve_judge({**remote, "EVAL_JUDGE_ALLOW_REMOTE": "synthetic-corpus-only", "EVAL_JUDGE_API_KEY": "sk-test-not-real"},
                          generator_model=GENERATOR)
    assert judge.local is False and judge.host == "judge.example.com"


def test_given_a_key_then_it_is_never_in_the_record_or_the_repr():
    judge = resolve_judge({"EVAL_JUDGE_BASE_URL": "https://judge.example.com/v1", "EVAL_JUDGE_MODEL": "big",
                           "EVAL_JUDGE_ALLOW_REMOTE": "synthetic-corpus-only", "EVAL_JUDGE_API_KEY": "sk-test-not-real"},
                          generator_model=GENERATOR)

    assert judge.api_key == "sk-test-not-real"
    assert "sk-test-not-real" not in repr(judge)
    assert "sk-test-not-real" not in json.dumps(judge.provenance(GENERATOR))


def test_given_a_key_for_a_remote_http_endpoint_then_it_refuses_to_send_it_in_the_clear():
    with pytest.raises(JudgeConfigError, match="https"):
        resolve_judge({"EVAL_JUDGE_BASE_URL": "http://10.0.0.5:8000/v1", "EVAL_JUDGE_MODEL": "big",
                       "EVAL_JUDGE_ALLOW_REMOTE": "synthetic-corpus-only", "EVAL_JUDGE_API_KEY": "sk-test-not-real"},
                      generator_model=GENERATOR)


@pytest.mark.parametrize("settings", [
    {"EVAL_JUDGE_BASE_URL": "ftp://127.0.0.1/v1"},
    {"EVAL_JUDGE_BASE_URL": "http://user:pw@127.0.0.1:1/v1"},
    {"EVAL_JUDGE_BASE_URL": "http://127.0.0.1:1/v1?key=abc"},
    {"EVAL_JUDGE_REPEATS": "0"},
    {"EVAL_JUDGE_REPEATS": "11"},
    {"EVAL_JUDGE_REPEATS": "three"},
    {"EVAL_JUDGE_DISABLE_THINKING": "sometimes"},
])
def test_given_settings_that_make_no_sense_then_it_refuses(settings):
    with pytest.raises(JudgeConfigError):
        resolve_judge(settings, generator_model=GENERATOR)


def test_given_no_generator_and_no_judge_model_then_it_refuses_rather_than_guessing():
    with pytest.raises(JudgeConfigError, match="no judge model"):
        resolve_judge({}, generator_model=None)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "127.8.9.1", "::1"])
def test_given_a_loopback_judge_then_no_acknowledgement_is_needed(host):
    url = f"http://[{host}]:1234/v1" if ":" in host else f"http://{host}:1234/v1"

    assert resolve_judge({"EVAL_JUDGE_BASE_URL": url}, generator_model=GENERATOR).local is True


# --- the two stages ----------------------------------------------------------

QUESTIONS = [
    {"id": "q-global", "claim_id": None, "query": "What is the glass deductible?", "reference": "It is waived.",
     "source": "glass.txt"},
    {"id": "q-claim", "claim_id": "CLM-1", "query": "Is the supplement covered?", "reference": "Yes, up to $500.",
     "source": ["sop.txt", "estimate.txt"], "avoid": ["sop_2025.txt"], "group": "hard"},
]


def _search(query, claim_id, mode):
    if claim_id:
        names = ["sop_2025.txt", "sop.txt"] if mode == "hybrid_rerank" else ["sop.txt"]
    else:
        names = ["glass.txt"]
    return [{"filename": name, "content": f"text of {name}"} for name in names]


def _chat(query, claim_id):
    if claim_id:
        return {"answer": "Covered up to $500.", "sources": [{"content": "text of sop.txt"}], "claim_dossier": "DOSSIER"}
    raise RuntimeError("model endpoint down")


class _Metric:
    """A judge that returns the next value from a list, and remembers what it was asked."""

    def __init__(self, values):
        self.values, self.calls = list(values), []

    async def ascore(self, **kwargs):
        self.calls.append(kwargs)
        value = self.values[(len(self.calls) - 1) % len(self.values)]
        if value is None:
            raise RuntimeError("judge returned malformed JSON")
        return SimpleNamespace(value=value)


def _metrics(precision=(1.0,), recall=(1.0,), faithfulness=(0.8,), correctness=(0.6,)):
    return {"precision": _Metric(precision), "recall": _Metric(recall), "faithfulness": _Metric(faithfulness),
            "correctness": _Metric(correctness)}


def _answers():
    return run_eval.collect_answers(QUESTIONS, generator_model=GENERATOR, search_fn=_search, chat_fn=_chat,
                                    log=lambda *_: None)


def test_given_questions_then_the_answers_stage_records_everything_a_judge_needs():
    answers = _answers()

    assert answers["kind"] == run_eval.ANSWERS_KIND and answers["generator_model"] == GENERATOR
    failed, answered = answers["rows"]
    assert failed["answer"] is None and "model endpoint down" in failed["chat_error"]
    assert failed["source"] == ["glass.txt"] and failed["hybrid_contexts"] == ["text of glass.txt"]
    assert answered["answer"] == "Covered up to $500."
    assert answered["answer_contexts"] == ["text of sop.txt", "DOSSIER"]  # the dossier is part of what the model saw
    assert answered["avoid"] == ["sop_2025.txt"] and answered["group"] == "hard"


def test_given_an_answers_file_then_the_judge_stage_scores_it_without_the_app(tmp_path):
    path = tmp_path / "answers.json"
    path.write_text(json.dumps(_answers()), encoding="utf-8")
    metrics = _metrics()

    results = asyncio.run(run_eval.judge_answers(run_eval.load_answers(path), metrics, log=lambda *_: None))

    failed, answered = results
    assert failed["faithfulness"] is None and failed["correctness"] is None  # no answer: unscored, not zero
    assert failed["hybrid_precision"] == 1.0 and failed["source_in_top"] is True
    assert answered["faithfulness"] == 0.8 and answered["correctness"] == 0.6
    assert answered["source_in_top"] is False  # estimate.txt was not retrieved
    assert answered["avoid_ranked_first"] is True  # the superseded edition came first
    assert metrics["faithfulness"].calls[0]["retrieved_contexts"] == ["text of sop.txt", "DOSSIER"]
    assert "faithfulness_runs" not in answered


@pytest.mark.parametrize("section", ["Computed audit: $78 difference", None, "", "   "])
def test_only_faithfulness_gets_the_computed_audit_after_saving_and_reloading(tmp_path, section):
    answer = "Review the estimate.\n\n---\n\n" + (section or "Generated prose")

    def chat(query, claim_id):
        return {**_chat(query, claim_id), "answer": answer, "tool_section": section}

    answers = run_eval.collect_answers(QUESTIONS[1:], generator_model=GENERATOR, search_fn=_search, chat_fn=chat)
    path = tmp_path / "answers.json"
    path.write_text(json.dumps(answers), encoding="utf-8")
    saved = run_eval.load_answers(path)
    metrics = _metrics()
    asyncio.run(run_eval.judge_answers(saved, metrics, repeats=2))

    expected = ["text of sop.txt", "DOSSIER"]
    if section and section.strip():
        expected.append(section)
    assert saved["rows"][0]["answer_contexts"] == expected
    assert len(metrics["faithfulness"].calls) == 2
    for call in metrics["faithfulness"].calls:
        assert call["response"] == answer
        assert call["retrieved_contexts"] == expected
    for name in ("precision", "recall"):
        assert [call["retrieved_contexts"] for call in metrics[name].calls] == [
            ["text of sop.txt"], ["text of sop_2025.txt", "text of sop.txt"],
        ] * 2
    assert metrics["correctness"].calls[0] == {"response": answer, "reference": QUESTIONS[1]["reference"]}


def test_jenkins_reference_distinguishes_pdr_from_the_two_door_amounts():
    row, = run_eval.select_rows(ids=["jenkins-repaint-vs-pdr"])
    reference = row["reference"].lower()
    assert row["source"] == "Case_Study_Hail_Damage_PlanA.pdf"
    assert all(term in reference for term in ("pdr", "42", "hood and roof", "$3,200", "passenger doors"))
    assert "$2,400 for bodywork and repainting" in reference
    assert "dossier" in reference and "$900 for refinishing alone" in reference
    assert "separate" in reference and "legitimate" not in reference


def test_chen_reference_uses_the_police_report_only():
    row, = run_eval.select_rows(ids=["chen-theft-report-detail"])
    reference = row["reference"].lower()
    assert row["source"] == "police_theft_report_Chen.pdf"
    assert "front passenger window" in reference and "smashed" in reference
    assert "infotainment screen" in reference and "pried out" in reference
    assert "catalytic converter had been cleanly sawed off and stolen" in reference
    assert all(term not in reference for term in ("possible", "scratch", "rust", "oxidation"))


def test_given_repeats_then_each_answer_is_judged_that_many_times_and_the_spread_is_kept():
    metrics = _metrics(faithfulness=(0.5, 1.0, None))

    results = asyncio.run(run_eval.judge_answers(_answers(), metrics, repeats=3, log=lambda *_: None))

    answered = results[1]
    assert answered["faithfulness_runs"] == [0.5, 1.0, None]
    assert answered["faithfulness"] == 0.75  # the failed judging is left out of the mean
    assert answered["faithfulness_spread"] == pytest.approx(0.354, abs=0.001)
    assert answered["correctness_runs"] == [0.6, 0.6, 0.6] and answered["correctness_spread"] == 0.0
    assert len(metrics["correctness"].calls) == 3  # only the row that has an answer


def test_given_results_then_the_summary_names_both_models_and_carries_intervals():
    judge = resolve_judge({"EVAL_JUDGE_MODEL": "bigger-judge", "EVAL_JUDGE_REPEATS": "2"}, generator_model=GENERATOR)
    results = asyncio.run(run_eval.judge_answers(_answers(), _metrics(correctness=(0.4, 0.8)), repeats=2,
                                                 log=lambda *_: None))

    summary = run_eval.summarise(results, provenance=judge.provenance(GENERATOR), elapsed=1.5,
                                 answers_created_utc="2026-12-04T00:00:00Z")

    assert summary["model"] == GENERATOR and summary["judge_model"] == "bigger-judge"
    assert summary["judge_is_generator"] is False and summary["judge_repeats"] == 2
    assert summary["groups"] == ["golden", "hard"] and summary["n_queries"] == 2
    assert summary["correctness_avg"] == 0.6 and summary["correctness_ci95"] is None  # one scored answer: no interval
    assert summary["hybrid_precision_ci95"] == [1.0, 1.0]
    assert summary["judge_spread"]["correctness"] == pytest.approx(0.283, abs=0.001)
    assert summary["source_in_top_rate"] == 0.5 and summary["avoid_ranked_first"] == 1
    assert summary["metric_samples"]["faithfulness"] == {"scored": 1, "failed": 1}


def test_given_a_file_that_is_not_an_answers_file_then_the_judge_stage_refuses(tmp_path):
    path = tmp_path / "results.json"
    path.write_text(json.dumps({"summary": {}, "results": []}), encoding="utf-8")

    with pytest.raises(ValueError, match="not an answers file"):
        run_eval.load_answers(path)
    assert run_eval.main(["--stage", "judge", "--answers", str(path)]) == 2


def test_given_the_groups_then_rows_are_selected_and_an_unknown_id_is_an_error():
    golden, hard = run_eval.select_rows("golden"), run_eval.select_rows("hard")

    assert {row["group"] for row in golden} == {"golden"} and {row["group"] for row in hard} == {"hard"}
    assert len(run_eval.select_rows("all")) == len(golden) + len(hard)
    assert [row["id"] for row in run_eval.select_rows("golden", [golden[0]["id"]])] == [golden[0]["id"]]
    with pytest.raises(ValueError, match="unknown question"):
        run_eval.select_rows("golden", ["no-such-question"])


def _run_main(monkeypatch, tmp_path, argv, environ=None, loaded=GENERATOR):
    """`main` with the app, the model server and Ragas replaced by the fakes above."""
    for name in ("EVAL_JUDGE_MODEL", "EVAL_JUDGE_BASE_URL", "EVAL_JUDGE_API_KEY", "EVAL_JUDGE_REPEATS",
                 "EVAL_JUDGE_ALLOW_REMOTE", "EVAL_JUDGE_DISABLE_THINKING"):
        monkeypatch.delenv(name, raising=False)
    for name, value in (environ or {}).items():
        monkeypatch.setenv(name, value)
    built = []
    monkeypatch.setattr(run_eval, "get_loaded_model", lambda: loaded)
    monkeypatch.setattr(run_eval, "select_rows", lambda group, ids=None: QUESTIONS)
    monkeypatch.setattr(run_eval, "search", _search)
    monkeypatch.setattr(run_eval, "chat", _chat)
    monkeypatch.setattr(run_eval, "build_metrics", lambda judge: built.append(judge) or _metrics())
    return run_eval.main(argv), built


def test_given_stage_all_then_the_results_file_keeps_its_old_shape_and_gains_the_judge(monkeypatch, tmp_path):
    out = tmp_path / "results.json"

    code, built = _run_main(monkeypatch, tmp_path, ["--out", str(out)])

    data = json.loads(out.read_text(encoding="utf-8"))
    assert code == 0 and built[0].model == GENERATOR
    assert set(data) == {"summary", "results"}
    assert data["summary"]["model"] == GENERATOR and data["summary"]["judge_is_generator"] is True
    for key in ("id", "claim_id", "query", "naive_precision", "naive_recall", "hybrid_precision", "hybrid_recall",
                "faithfulness", "correctness", "naive_top_filenames", "hybrid_top_filenames"):
        assert key in data["results"][0]
    assert drift_compare(data, data, "golden")["status"] == "ok"


def test_given_two_stages_with_a_model_swap_then_the_judge_is_the_model_loaded_at_the_second(monkeypatch, tmp_path):
    answers, out = tmp_path / "answers.json", tmp_path / "results.json"

    code, _ = _run_main(monkeypatch, tmp_path, ["--stage", "answers", "--answers", str(answers)])
    assert code == 0 and not out.exists()
    assert json.loads(answers.read_text(encoding="utf-8"))["generator_model"] == GENERATOR

    code, built = _run_main(monkeypatch, tmp_path, ["--stage", "judge", "--answers", str(answers), "--out", str(out),
                                                    "--require-separate-judge"], loaded="bigger-judge-70b")

    summary = json.loads(out.read_text(encoding="utf-8"))["summary"]
    assert code == 0 and built[0].model == "bigger-judge-70b"
    assert summary["model"] == GENERATOR and summary["judge_model"] == "bigger-judge-70b"
    assert summary["judge_is_generator"] is False


def test_given_require_separate_and_no_swap_then_nothing_is_scored(monkeypatch, tmp_path):
    out = tmp_path / "results.json"

    code, built = _run_main(monkeypatch, tmp_path, ["--out", str(out), "--require-separate-judge"])

    assert code == 2 and built == [] and not out.exists()


# --- comparing runs ----------------------------------------------------------


def _run(scores, model=GENERATOR, judge=None):
    summary = {"model": model}
    if judge:
        summary["judge_model"] = judge
    return {"summary": summary, "results": [{"id": f"q{index}", "correctness": value, "faithfulness": 0.8,
                                             "hybrid_precision": 1.0, "hybrid_recall": 1.0, "naive_precision": 1.0,
                                             "naive_recall": 1.0} for index, value in enumerate(scores)]}


def test_given_a_run_that_is_clearly_worse_then_the_metric_is_lower_and_the_questions_are_named(tmp_path):
    old, new = tmp_path / "old.json", tmp_path / "new.json"
    old.write_text(json.dumps(_run([1.0, 0.9, 1.0, 0.8, 1.0, 0.9])), encoding="utf-8")
    new.write_text(json.dumps(_run([0.5, 0.4, 0.6, 0.3, 0.5, 0.9])), encoding="utf-8")

    report = compare_runs.compare(json.loads(old.read_text()), json.loads(new.read_text()))

    assert report["lower"] == ["correctness"]
    assert report["metrics"]["faithfulness"]["verdict"] == "no_detectable_change"
    assert [item["id"] for item in report["moved"]] == ["q0", "q1", "q3", "q4", "q2"]
    assert compare_runs.main([str(old), str(new), "--md", str(tmp_path / "report.md")]) == 1
    assert "| correctness | 6 |" in (tmp_path / "report.md").read_text(encoding="utf-8")


def test_given_the_same_run_twice_then_nothing_is_lower(tmp_path):
    path = tmp_path / "run.json"
    path.write_text(json.dumps(_run([1.0, 0.5, 0.7, 0.9, 0.2, 0.6])), encoding="utf-8")

    assert compare_runs.main([str(path), str(path)]) == 0


def test_given_a_different_judge_then_the_runs_are_not_comparable_unless_allowed():
    old, new = _run([1.0] * 6), _run([0.2] * 6, judge="bigger-judge")

    refused = compare_runs.compare(old, new)
    allowed = compare_runs.compare(old, new, allow_judge_change=True)

    assert refused["comparable"] is False and refused["metrics"] == {}
    assert allowed["comparable"] is True and allowed["lower"] == ["correctness"]
    assert "judge changed" in allowed["notes"][0]


def test_given_a_file_that_is_not_a_results_file_then_exit_2(tmp_path):
    path = tmp_path / "other.json"
    path.write_text("[]", encoding="utf-8")

    assert compare_runs.main([str(path), str(path)]) == 2
    assert compare_runs.main([str(tmp_path / "missing.json"), str(path)]) == 2


def test_given_the_recorded_same_day_reruns_then_no_metric_is_reported_lower():
    """Two runs of one unchanged system on 2026-10-25 differ by 0.067 on correctness. That is noise,
    and the comparison must say so."""
    old = json.loads((ROOT / "eval" / "results-2026-10-25-34row-jag.json").read_text(encoding="utf-8"))
    new = json.loads((ROOT / "eval" / "results-2026-10-25-34row-jag-rerun2.json").read_text(encoding="utf-8"))

    report = compare_runs.compare(old, new)

    assert report["comparable"] and report["lower"] == []
    assert report["metrics"]["correctness"]["mean_difference"] == pytest.approx(-0.067, abs=0.001)
    assert report["metrics"]["hybrid_recall"]["mean_difference"] == 0.0


# --- the drift monitor and the judge -----------------------------------------


def test_given_a_new_judge_then_the_drift_monitor_calls_the_runs_not_comparable():
    baseline = {"summary": {"model": GENERATOR, "hybrid_recall_avg": 0.9}, "results": []}
    same_judge = {"summary": {"model": GENERATOR, "judge_model": GENERATOR, "hybrid_recall_avg": 0.9}, "results": []}
    new_judge = {"summary": {"model": GENERATOR, "judge_model": "bigger-judge", "hybrid_recall_avg": 0.9}, "results": []}

    assert drift_compare(baseline, same_judge, "golden")["status"] == "ok"
    assert drift_compare(baseline, new_judge, "golden")["status"] == "not_comparable"
    allowed = drift_compare(baseline, new_judge, "golden", allow_model_change=True)
    assert allowed["status"] == "ok" and allowed["warnings"][0]["metric"] == "judge_model"


@pytest.mark.parametrize("kept", [0, 4])
def test_given_a_run_that_lost_its_scores_then_the_comparison_does_not_pass(tmp_path, kept):
    scores = [0.9] * 6
    old, new = tmp_path / "old.json", tmp_path / "new.json"
    old.write_text(json.dumps(_run(scores)), encoding="utf-8")
    new.write_text(json.dumps(_run(scores[:kept] + [None] * (6 - kept))), encoding="utf-8")

    assert compare_runs.main([str(old), str(new), "--md", str(tmp_path / "report.md")]) == 1
    assert f"correctness: the old run scored 6 shared question(s), the new run only {kept} of them" in (
        tmp_path / "report.md").read_text(encoding="utf-8")
    # A metric neither run scored is not a loss.
    assert compare_runs.main([str(new), str(new)]) == 0


@pytest.mark.parametrize("engine", ["simulated (agentic)", "unavailable"])
def test_given_the_app_answered_without_the_live_model_then_the_row_is_an_error_not_an_answer(engine):
    def chat(query, claim_id):
        return {"answer": "Canned text.", "sources": [{"content": "c"}], "engine": engine}

    answers = run_eval.collect_answers(QUESTIONS, generator_model=GENERATOR, search_fn=_search, chat_fn=chat,
                                       log=lambda *_: None)

    for row in answers["rows"]:
        assert row["answer"] is None and row["answer_contexts"] == [] and engine in row["chat_error"]
