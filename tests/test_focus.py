"""Fast loop and scoring cache contracts. No live model or developer state."""
from scripts import focus


def test_import_closure_failure_history_and_fallback(tmp_path):
    for name, source in {
        "backend/a.py": "from backend import b",
        "backend/b.py": "",
        "tests/test_a.py": "from backend.a import something",
        "tests/test_other.py": "",
        "tests/test_last.py": "",
        "config.py": "",
    }.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(source)
    files = focus.snapshot(tmp_path)
    tests = sorted(f for f in files if f.startswith("tests/"))
    assert focus.select(tmp_path, files, {}, False) == tests
    state = {"snapshot": files, "failed": ["tests/test_last.py"], "stats": {}}
    assert focus.select(tmp_path, files, state, False) == ["tests/test_last.py"]
    edited = dict(files, **{"backend/b.py": "changed"})
    assert focus.select(tmp_path, edited, state, False) == ["tests/test_last.py", "tests/test_a.py"]
    state["failed"] = []
    assert focus.select(tmp_path, files, state, False) == []
    assert focus.select(tmp_path, edited, state, True) == tests
    assert focus.select(tmp_path, dict(files, **{"config.py": "changed"}), state, False) == tests
    assert focus.select(tmp_path, {"tests/test_a.py": "new"}, state, False) == ["tests/test_a.py"]


def test_history_prioritizes_repeated_failures_then_short_tests():
    stats = {}
    for t, elapsed, failed in [("a", 4, True), ("b", 1, False), ("c", 2, False), ("a", 2, False)]:
        focus.record(stats, t, elapsed, failed)
    assert sorted(stats, key=lambda t: focus.priority(t, stats, [])) == ["a", "b", "c"]
    assert sorted(stats, key=lambda t: focus.priority(t, stats, ["c"])) == ["c", "a", "b"]
    assert 2 < stats["a"]["seconds"] < 4


def test_score_reuse_requires_the_same_inputs_and_complete_scores():
    from scripts import lean_score as scoring
    item = dict(id="case", answer="a", reference="r", answer_contexts=["evidence"])
    key = scoring.key(item, "model1")
    assert key == scoring.key(dict(reversed(list(item.items()))), "model1")
    for field in ("answer", "reference", "answer_contexts", "query", "hybrid_contexts"):
        assert key != scoring.key({**item, field: "changed"}, "model1")
    assert key != scoring.key(item, "model2")
    scores = {m: 0.8 for m in scoring.METRICS}
    assert scoring.complete(item, scores)
    scores["faithfulness"] = None
    assert not scoring.complete(item, scores)
    assert scoring.complete({**item, "answer_contexts": []}, scores)
    assert not scoring.complete({**item, "chat_error": "timeout"}, scores)


def test_trends_exclude_regrades_wrong_models_and_changed_references():
    from scripts.progress import trends
    def entry(timestamp, score, ref="r", model="j"):
        return ({"judge_model": model, "generator_model": "g", "answers_created_utc": timestamp},
                [{"id": "q", "query": "question", "reference": ref, "claim_id": None, "correctness": score,
                  "faithfulness": None}])
    runs = [entry("1", 0.1, "old"), entry("2", 0.3), entry("2", 0.3), entry("3", 0.5),
            entry("4", 1, model="other"), entry("5", 0.6)]
    row, = trends(runs)
    assert row["attempts"] == 3 and row["weak"] == 3 and row["latest"] == 0.6
    assert trends(runs + [entry("6", 1)]) == []


def test_scoring_reuses_only_completed_rows_and_preserves_order(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from scripts import lean_score as scoring

    monkeypatch.setattr(scoring, "CACHE", tmp_path)
    calls = []
    async def judge(data, metrics, log):
        row, = data["rows"]
        calls.append(row["id"])
        return [dict(id=row["id"], **dict.fromkeys(scoring.METRICS, 1.0))]
    ev = SimpleNamespace(build_metrics=lambda _: {}, judge_answers=judge)
    rows = [dict(id=i, group="golden", query="q", claim_id=None, answer="a", answer_contexts=["c"],
                 naive_top_filenames=[], hybrid_top_filenames=[]) for i in ("first", "second")]
    def run(fresh=False):
        return asyncio.run(scoring.score(ev, rows, None, "settings", fresh))
    assert run()[1] == []
    rows[1]["reference"] = "changed"
    results, reused = run()
    assert [r["id"] for r in results] == ["first", "second"]
    assert reused == ["first"] and calls == ["first", "second", "second"]
    assert run(True)[1] == []
    assert len(calls) == 5


def test_later_edits_recall_failures_outside_static_imports(tmp_path):
    names = ["backend/logic.py", "tests/test_direct.py", "tests/test_dynamic.py", "tests/test_unrelated.py"]
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("import backend.logic" if "direct" in name else "")
    files = focus.snapshot(tmp_path)
    state = {"snapshot": files, "links": {"backend/logic.py": ["tests/test_dynamic.py"]}}
    assert set(focus.select(tmp_path, {**files, "backend/logic.py": "edit"}, state, False)) == set(names[1:3])


def test_edits_to_deployment_docs_and_workflow_files_run_the_tests(tmp_path):
    names = ["Dockerfile", "docker-compose.yml", "README.md", "alembic.ini", ".env.example",
             "deploy/k8s/app.yaml", "deploy/entrypoint.sh", "docs/operations/guide.md",
             ".github/workflows/ci.yml", "tests/test_a.py"]
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    files = focus.snapshot(tmp_path)

    assert set(files) == set(names)
    for name in names[:-1]:
        assert focus.select(tmp_path, {**files, name: "edit"}, {"snapshot": files}, False) == ["tests/test_a.py"], name
