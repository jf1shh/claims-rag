import json
import subprocess
from pathlib import Path

import pytest

from backend.harness import run_gate


def test_given_added_secret_pattern_when_secret_gate_runs_then_finding_is_blocking(tmp_path: Path):
    (tmp_path / "bad.py").write_text("API_KEY = 'secret-value-that-is-long-enough'", encoding="utf-8")
    findings = run_gate("secrets", tmp_path)
    assert any(f.rule_id == "secret-scan" and f.blocking for f in findings)


def test_given_clean_tree_when_secret_gate_runs_then_no_finding_is_returned(tmp_path: Path):
    (tmp_path / "good.py").write_text("API_KEY = os.environ['API_KEY']", encoding="utf-8")
    assert run_gate("secrets", tmp_path) == []


def test_given_approved_spec_when_spec_gate_runs_then_no_finding_is_returned(tmp_path: Path):
    specs = tmp_path / "docs" / "superpowers" / "specs"
    specs.mkdir(parents=True)
    (specs / "feature-design.md").write_text("# Design", encoding="utf-8")
    assert run_gate("specs", tmp_path) == []


def test_given_unknown_gate_when_run_then_it_is_rejected(tmp_path: Path):
    with pytest.raises(ValueError, match="unknown gate"):
        run_gate("missing", tmp_path)


def test_given_clean_tree_when_lint_gate_runs_then_no_finding_is_returned(tmp_path: Path):
    (tmp_path / "ok.py").write_text("x = 1\n", encoding="utf-8")
    assert run_gate("lint", tmp_path) == []


def test_given_no_requirements_file_when_dependency_audit_gate_runs_then_no_finding_is_returned(tmp_path: Path):
    assert run_gate("dependency-audit", tmp_path) == []


def _fake_pip_audit(monkeypatch: pytest.MonkeyPatch, report: dict) -> None:
    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout=json.dumps(report), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)


@pytest.mark.parametrize(("present", "audited"), [
    (("requirements.txt", "requirements-dev.txt"), "requirements-dev.txt"),
    (("requirements.txt",), "requirements.txt"),
])
def test_given_a_dev_requirements_file_when_dependency_audit_gate_runs_then_that_file_is_audited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, present, audited
):
    """The dev file includes the runtime one, so auditing it covers the production image's
    packages and the tools on a development machine and in CI."""
    for name in present:
        (tmp_path / name).write_text("requests==2.34.2\n", encoding="utf-8")
    commands = []

    def fake_run(command, *args, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"dependencies": []}), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert run_gate("dependency-audit", tmp_path) == []
    (command,) = commands
    assert command[command.index("-r") + 1] == str(tmp_path / audited)


def test_given_a_vulnerability_with_a_published_fix_when_dependency_audit_gate_runs_then_finding_is_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "requirements.txt").write_text("urllib3==1.24.1\n", encoding="utf-8")
    _fake_pip_audit(
        monkeypatch,
        {
            "dependencies": [
                {
                    "name": "urllib3",
                    "version": "1.24.1",
                    "vulns": [{"id": "PYSEC-2019-133", "fix_versions": ["1.24.2"]}],
                }
            ]
        },
    )
    findings = run_gate("dependency-audit", tmp_path)
    assert len(findings) == 1
    finding = findings[0]
    assert finding.rule_id == "dependency-audit"
    assert finding.blocking
    assert finding.severity == "error"
    assert "urllib3==1.24.1" in finding.message
    assert "fix: 1.24.2" in finding.message
    assert "PYSEC-2019-133" in finding.evidence


def test_given_a_vulnerability_with_no_published_fix_when_dependency_audit_gate_runs_then_finding_is_advisory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "requirements.txt").write_text("somepkg==1.0.0\n", encoding="utf-8")
    _fake_pip_audit(
        monkeypatch,
        {"dependencies": [{"name": "somepkg", "version": "1.0.0", "vulns": [{"id": "PYSEC-0000-1", "fix_versions": []}]}]},
    )
    findings = run_gate("dependency-audit", tmp_path)
    assert len(findings) == 1
    assert not findings[0].blocking
    assert findings[0].severity == "warning"
    assert "no fix published yet" in findings[0].message


def test_given_a_reviewed_exception_gains_a_fix_when_dependency_audit_gate_runs_then_finding_stays_advisory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "requirements.txt").write_text("ragas==0.4.3\n", encoding="utf-8")
    _fake_pip_audit(
        monkeypatch,
        {"dependencies": [{"name": "ragas", "version": "0.4.3", "vulns": [{"id": "PYSEC-2026-3046", "fix_versions": ["0.4.4"]}]}]},
    )
    findings = run_gate("dependency-audit", tmp_path)
    assert len(findings) == 1
    assert not findings[0].blocking
    assert "fix: 0.4.4" in findings[0].message
    assert "reviewed 2026-09-02" in findings[0].message


def test_given_a_reviewed_exception_vuln_id_when_dependency_audit_gate_runs_then_message_is_annotated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "requirements.txt").write_text("ragas==0.4.3\n", encoding="utf-8")
    fake_report = {
        "dependencies": [
            {"name": "ragas", "version": "0.4.3", "vulns": [{"id": "PYSEC-2026-3046", "fix_versions": []}]}
        ]
    }

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout=json.dumps(fake_report), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    findings = run_gate("dependency-audit", tmp_path)
    assert len(findings) == 1
    assert not findings[0].blocking
    assert "reviewed 2026-09-02" in findings[0].message
    assert "multi_modal_faithfulness" in findings[0].message


def test_given_pip_audit_finds_nothing_when_dependency_audit_gate_runs_then_no_finding_is_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "requirements.txt").write_text("requests==2.34.2\n", encoding="utf-8")

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"dependencies": []}), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert run_gate("dependency-audit", tmp_path) == []


def test_given_clean_tree_when_static_security_gate_runs_then_no_finding_is_returned(tmp_path: Path):
    backend_dir = tmp_path / "backend"
    backend_dir.mkdir()
    (backend_dir / "ok.py").write_text("x = 1\n", encoding="utf-8")
    assert run_gate("static-security", tmp_path) == []


def test_given_high_severity_high_confidence_pattern_when_static_security_gate_runs_then_finding_is_blocking(
    tmp_path: Path,
):
    backend_dir = tmp_path / "backend"
    backend_dir.mkdir()
    (backend_dir / "bad.py").write_text(
        "import subprocess\n\n\ndef run(cmd):\n    subprocess.call(cmd, shell=True)\n",
        encoding="utf-8",
    )
    findings = run_gate("static-security", tmp_path)
    assert any(f.rule_id == "static-security" and f.blocking and "B602" in f.message for f in findings)
    # The B404 "import subprocess" finding on the same file is LOW severity and must stay advisory.
    assert any(f.rule_id == "static-security" and not f.blocking for f in findings)
