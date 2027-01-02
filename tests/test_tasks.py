"""scripts/tasks.py: the pure parts of the one-command runner (no network, no subprocesses)."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("claimsrag_tasks", ROOT / "scripts" / "tasks.py")
tasks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tasks)


@pytest.mark.parametrize("raw,expected", [
    ("v2.2.0", "v2.2.0"), ("2.2.0", "v2.2.0"), (" v3.0.0-rc.1 ", "v3.0.0-rc.1"),
    ("v2.3.0-rc-1", "v2.3.0-rc-1"), ("2.3.0-rc-1", "v2.3.0-rc-1"),
    ("v2.3.0-alpha-1.2", "v2.3.0-alpha-1.2"),
    ("v2.3.0-rc..1", None), ("v2.3.0-.rc-1", None), ("v2.3.0-rc.1.", None), ("v2.3.0-", None),
    ("v2.2", None), ("latest", None), ("v2.2.0; rm -rf /", None),
    ("v\u0662.2.0", None),  # a non-ASCII digit
    ("v2.2.0-" + "a" * 121, "v2.2.0-" + "a" * 121), ("v2.2.0-" + "a" * 122, None),  # 128 is Docker's limit
])
def test_normalise_version(raw, expected):
    assert tasks.normalise_version(raw) == expected


def test_unfinished_checks():
    runs = [
        {"name": "lint", "status": "completed", "conclusion": "success"},
        {"name": "review", "status": "completed", "conclusion": "skipped"},
        {"name": "pytest", "status": "in_progress", "conclusion": None},
        {"name": "postgres", "status": "completed", "conclusion": "failure"},
    ]
    assert tasks.unfinished_checks(runs) == ["pytest: in_progress", "postgres: failure"]
    assert tasks.unfinished_checks(runs[:2]) == []


def test_load_env_file_never_overrides_and_parses_plain_lines(tmp_path):
    env_file = tmp_path / ".eval.env"
    env_file.write_text(
        "# comment\n\nEVAL_JUDGE_MODEL=judge-1\nexport EVAL_JUDGE_API_KEY='sk-x'\n"
        "EVAL_JUDGE_BASE_URL=\"https://judge.example/v1\"\nnot a line\n1BAD=x\nKEEP=file\n",
        encoding="utf-8")
    environ = {"KEEP": "shell"}
    added = tasks.load_env_file(env_file, environ)
    assert sorted(added) == ["EVAL_JUDGE_API_KEY", "EVAL_JUDGE_BASE_URL", "EVAL_JUDGE_MODEL"]
    assert environ["EVAL_JUDGE_API_KEY"] == "sk-x"
    assert environ["EVAL_JUDGE_BASE_URL"] == "https://judge.example/v1"
    assert environ["KEEP"] == "shell"
    assert tasks.load_env_file(tmp_path / "missing", environ) == []


def test_judge_problems():
    assert tasks.judge_problems({}) == []  # local judge: swap models between stages
    assert tasks.judge_problems({"EVAL_JUDGE_BASE_URL": "http://127.0.0.1:9000/v1",
                                 "EVAL_JUDGE_MODEL": "m"}) == []
    remote = {"EVAL_JUDGE_BASE_URL": "http://judge.example/v1"}
    problems = " ".join(tasks.judge_problems(remote))
    for needed in ("EVAL_JUDGE_MODEL", "EVAL_JUDGE_API_KEY", "https://", "EVAL_JUDGE_ALLOW_REMOTE"):
        assert needed in problems
    ready = {"EVAL_JUDGE_BASE_URL": "https://judge.example/v1", "EVAL_JUDGE_MODEL": "m",
             "EVAL_JUDGE_API_KEY": "k", "EVAL_JUDGE_ALLOW_REMOTE": "synthetic-corpus-only"}
    assert tasks.judge_problems(ready) == []
    # The localhost check must not be fooled by a host that only starts with it.
    assert tasks.judge_problems({**ready, "EVAL_JUDGE_BASE_URL": "https://localhost.evil.example/v1",
                                 "EVAL_JUDGE_ALLOW_REMOTE": ""})


def test_free_path_never_reuses_a_file(tmp_path):
    first = tasks.free_path(tmp_path, "results-2026-12-05")
    assert first.name == "results-2026-12-05.json"
    first.write_text("{}")
    assert tasks.free_path(tmp_path, "results-2026-12-05").name == "results-2026-12-05-2.json"


def test_release_refuses_a_bad_version(capsys):
    assert tasks.main(["release", "nope"]) == 2
    assert "not a version" in capsys.readouterr().err


def test_every_release_notes_file_is_named_for_a_version():
    for notes in (ROOT / "docs" / "releases").glob("*.md"):
        assert tasks.normalise_version(notes.stem) == notes.stem, notes.name


def test_judging_failures_flags_a_dead_judge(capsys):
    assert tasks.judging_failures({"metric_samples": {"correctness": {"scored": 34, "failed": 0}}}) == 0
    assert tasks.judging_failures({"metric_samples": {"correctness": {"scored": 33, "failed": 1}}}) == 0
    assert "1 failed" in capsys.readouterr().out
    assert tasks.judging_failures({"metric_samples": {"correctness": {"scored": 0, "failed": 34}}}) == 1
    assert tasks.judging_failures({}) == 0


def test_release_docs_match_current_version():
    import json
    metadata = json.loads((ROOT / "docs/release.json").read_text(encoding="utf-8"))
    _, errors = tasks.check_release_docs(metadata["version"])
    assert errors == []


def test_old_release_in_history_is_not_enough():
    files = {"README.md": "Current v2.2.0. Older benchmark v2.1.0.",
             "docs/current-state.md": "v2.2.0",
             "docs/releases/v2.2.0.md": "v2.2.0 changes",
             "docs/build-history.md": "## Release v2.2.0\n\n## Follow up"}
    metadata = dict(version="v2.2.0", title="ClaimsRAG v2.2.0 improves estimates",
                    description="Sample", homepage="https://example.org", topics=["claims", "python"])
    assert tasks.release_doc_errors("v2.2.0", metadata, files) == []
    files["README.md"] = "v2.1.0 is current. Preparing v2.2.0."
    assert "README.md" in tasks.release_doc_errors("v2.2.0", metadata, files)[0]
    assert len(tasks.release_doc_errors("v2.3.0", metadata, files)) == 5
    assert tasks.github_doc_errors(metadata, dict(metadata, topics=["python", "claims"])) == []
    assert len(tasks.github_doc_errors(metadata, dict(metadata, homepage="", topics=[]))) == 2


def test_release_stops_before_network_for_missing_docs(monkeypatch, tmp_path):
    from argparse import Namespace
    monkeypatch.setattr(tasks, "ROOT", tmp_path)
    monkeypatch.setattr(tasks, "gh_json", pytest.fail)
    assert tasks.cmd_release(Namespace(version="v3.0.0", yes=True, docs_only=False)) == 2


def test_release_blocks_wrong_title_and_duplicate_topics():
    invalid = {"version": "v2.3.0", "title": "ClaimsRAG v2.2.0 title", "topics": ["claims", "claims"]}
    errors = tasks.release_doc_errors("v2.3.0", invalid, {})
    assert any("title" in e for e in errors)
    assert any("topics" in e for e in errors)


def test_release_docs_handle_hyphenated_prereleases_without_truncation():
    files = {
        "README.md": "Current v2.3.0-rc-1. Older benchmark v2.2.0.",
        "docs/current-state.md": "Release v2.3.0-rc-1 is in preview.",
        "docs/releases/v2.3.0-rc-1.md": "# Release v2.3.0-rc-1",
        "docs/build-history.md": "## Release v2.3.0-rc-1\n",
    }
    metadata = dict(
        version="v2.3.0-rc-1",
        title="ClaimsRAG v2.3.0-rc-1 preview",
        description="Sample",
        homepage="https://example.org",
        topics=["claims", "python"],
    )
    assert tasks.release_doc_errors("v2.3.0-rc-1", metadata, files) == []

    # Must not truncate v2.3.0-rc-1 to v2.3.0-rc or v2.3.0-.rc-1 to v2.3.0.
    truncated_meta = dict(metadata, version="v2.3.0-rc", title="ClaimsRAG v2.3.0-rc preview")
    truncated_files = {**files, "docs/releases/v2.3.0-rc.md": "# Release v2.3.0-rc-1",
                       "docs/build-history.md": "## Release v2.3.0-rc\n"}
    errors = tasks.release_doc_errors("v2.3.0-rc", truncated_meta, truncated_files)
    assert len(errors) == 3

    malformed_meta = dict(metadata, version="v2.3.0", title="ClaimsRAG v2.3.0 release")
    malformed_files = {
        "README.md": "Current v2.3.0-.rc-1.",
        "docs/current-state.md": "v2.3.0",
        "docs/releases/v2.3.0.md": "v2.3.0",
        "docs/build-history.md": "## Release v2.3.0\n",
    }
    assert tasks.release_doc_errors("v2.3.0", malformed_meta, malformed_files) == [
        "Make v2.3.0 the first release mentioned in README.md."
    ]
    dotdot_meta = dict(metadata, version="v2.3.0-rc", title="ClaimsRAG v2.3.0-rc preview")
    dotdot_files = {
        "README.md": "Current v2.3.0-rc..1.",
        "docs/current-state.md": "v2.3.0-rc",
        "docs/releases/v2.3.0-rc.md": "v2.3.0-rc",
        "docs/build-history.md": "## Release v2.3.0-rc\n",
    }
    assert tasks.release_doc_errors("v2.3.0-rc", dotdot_meta, dotdot_files) == [
        "Make v2.3.0-rc the first release mentioned in README.md."
    ]
