"""Document retention (scripts/expire_documents.py): a claim's documents are removed together once
the newest is past the retention period, and never while the claim is held, busy, or (when a
status is required) not confirmed by the claims system."""

import hashlib
import importlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from backend.claims_source import ClaimsSourceUnavailable
from backend.ingestion import IngestionJob, IngestionStatus
from backend.job_store import SqliteJobStore
from backend.legal_hold import LegalHolds
from backend.rag_engine import SQLiteVectorStore

NOW = datetime(2026, 12, 4, 12, 0, 0)


class _FakeEmbedder:
    def _vec(self, text):
        digest = hashlib.md5((text or "").encode()).digest()
        return [digest[i % len(digest)] / 255.0 for i in range(16)]

    def embed_chunks(self, chunks):
        return [self._vec(c) for c in chunks]

    def embed_query(self, query):
        return self._vec(query)


class _Claims:
    def __init__(self, statuses=None, unavailable=False):
        self.statuses, self.unavailable = statuses or {}, unavailable

    def status(self, claim_id):
        if self.unavailable:
            raise ClaimsSourceUnavailable("claims system unavailable")
        return self.statuses.get(claim_id)


def _add(store, db_path, claim_id, filename, *, days_old, now=NOW):
    store.add_document(filename, "txt", 10, f"{filename} for {claim_id}", _FakeEmbedder(), claim_id=claim_id)
    stamp = (now - timedelta(days=days_old)).strftime("%Y-%m-%d %H:%M:%S") if days_old is not None else "unknown"
    with sqlite3.connect(db_path) as conn:
        if claim_id is None:
            conn.execute("UPDATE documents SET uploaded_at = ? WHERE filename = ? AND claim_id IS NULL", (stamp, filename))
        else:
            conn.execute("UPDATE documents SET uploaded_at = ? WHERE filename = ? AND claim_id = ?", (stamp, filename, claim_id))


def _job(job_store, claim_id, status):
    now = datetime.now(timezone.utc)
    job_store.create(IngestionJob(job_id=f"job_{claim_id}", tenant_id="tenant-a", document_id="doc_1", claim_id=claim_id,
                                  filename="late.txt", checksum="sha256:x", status=status, created_at=now, updated_at=now))


@pytest.fixture
def env(tmp_path, monkeypatch):
    holds_file = tmp_path / "holds.json"
    holds_file.write_text(json.dumps({"holds": [{"claim_id": "CLM-HELD"}]}), encoding="utf-8")
    for name, value in {
        "APP_ENV": "test", "RAG_DB_PATH": str(tmp_path / "rag.db"), "STORED_DOCUMENTS_DIR": str(tmp_path / "docs"),
        "JOBS_DB_PATH": str(tmp_path / "jobs.db"), "AUDIT_LOG_PATH": str(tmp_path / "audit.jsonl"),
        "TENANT_ID": "tenant-a", "VECTOR_STORE": "sqlite", "QUEUE_PROVIDER": "in-process", "SIMULATION_MODE": "true",
        "LEGAL_HOLDS_FILE": str(holds_file), "CLAIMS_SOURCE": "none",
    }.items():
        monkeypatch.setenv(name, value)
    import scripts.expire_documents as cli

    importlib.reload(cli)
    db_path = str(tmp_path / "rag.db")
    store = SQLiteVectorStore(db_path=db_path, storage_dir=str(tmp_path / "docs"))
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    return cli, store, job_store, db_path, tmp_path, holds_file


def _plan(cli, store, job_store, holds_file, **kwargs):
    decisions = cli.plan(vector_store=store, job_store=job_store, legal_holds=LegalHolds(holds_file),
                         claims_source=kwargs.pop("claims_source", None), tenant_id="tenant-a",
                         older_than_days=kwargs.pop("older_than_days", 365), now=NOW, **kwargs)
    return {d["claim_id"]: d["decision"] for d in decisions}


def _audit(tmp_path):
    path = tmp_path / "audit.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


# --- the plan ----------------------------------------------------------------


def test_given_claims_of_different_ages_then_only_those_wholly_past_retention_expire(env):
    cli, store, job_store, db, _, holds_file = env
    _add(store, db, "CLM-OLD", "a.txt", days_old=900)
    _add(store, db, "CLM-OLD", "b.txt", days_old=400)
    _add(store, db, "CLM-MIXED", "a.txt", days_old=900)
    _add(store, db, "CLM-MIXED", "b.txt", days_old=30)  # one recent document keeps the whole claim
    _add(store, db, "CLM-NEW", "a.txt", days_old=1)
    _add(store, db, None, "guideline.txt", days_old=5000)

    assert _plan(cli, store, job_store, holds_file) == {"CLM-OLD": "expire", "CLM-MIXED": "keep", "CLM-NEW": "keep"}


def test_given_a_claim_exactly_at_the_boundary_then_it_is_kept(env):
    cli, store, job_store, db, _, holds_file = env
    _add(store, db, "CLM-EDGE", "a.txt", days_old=365)
    _add(store, db, "CLM-PAST", "a.txt", days_old=366)

    assert _plan(cli, store, job_store, holds_file) == {"CLM-EDGE": "keep", "CLM-PAST": "expire"}


def test_given_a_held_a_busy_and_an_undated_claim_then_none_expires(env):
    cli, store, job_store, db, _, holds_file = env
    _add(store, db, "CLM-HELD", "a.txt", days_old=900)
    _add(store, db, "CLM-BUSY", "a.txt", days_old=900)
    _add(store, db, "CLM-UNDATED", "a.txt", days_old=None)
    _job(job_store, "CLM-BUSY", IngestionStatus.queued)

    assert _plan(cli, store, job_store, holds_file) == {"CLM-HELD": "held", "CLM-BUSY": "busy", "CLM-UNDATED": "undated"}


def test_given_a_required_status_then_only_claims_the_claims_system_confirms_expire(env):
    cli, store, job_store, db, _, holds_file = env
    for claim_id in ("CLM-CLOSED", "CLM-OPEN", "CLM-GONE"):
        _add(store, db, claim_id, "a.txt", days_old=900)
    claims = _Claims({"CLM-CLOSED": "Closed", "CLM-OPEN": "open"})

    assert _plan(cli, store, job_store, holds_file, claims_source=claims, require_status=["closed"]) == {
        "CLM-CLOSED": "expire", "CLM-OPEN": "status", "CLM-GONE": "status_unknown"}


def test_given_a_required_status_and_no_claims_system_then_nothing_expires(env):
    cli, store, job_store, db, _, holds_file = env
    _add(store, db, "CLM-OLD", "a.txt", days_old=900)

    assert _plan(cli, store, job_store, holds_file, require_status=["closed"]) == {"CLM-OLD": "status_unknown"}


def test_given_a_required_status_and_an_unreachable_claims_system_then_the_plan_stops(env):
    cli, store, job_store, db, _, holds_file = env
    _add(store, db, "CLM-OLD", "a.txt", days_old=900)

    with pytest.raises(ClaimsSourceUnavailable):
        _plan(cli, store, job_store, holds_file, claims_source=_Claims(unavailable=True), require_status=["closed"])


def test_given_a_recent_claim_then_the_claims_system_is_not_asked_about_it(env):
    cli, store, job_store, db, _, holds_file = env
    _add(store, db, "CLM-NEW", "a.txt", days_old=1)

    assert _plan(cli, store, job_store, holds_file, claims_source=_Claims(unavailable=True),
                 require_status=["closed"]) == {"CLM-NEW": "keep"}


# --- the command -------------------------------------------------------------


def _seed_for_cli(store, db):
    now = datetime.now()
    _add(store, db, "CLM-OLD", "a.txt", days_old=900, now=now)
    _add(store, db, "CLM-OLD", "b.txt", days_old=800, now=now)
    _add(store, db, "CLM-HELD", "a.txt", days_old=900, now=now)
    _add(store, db, "CLM-NEW", "a.txt", days_old=1, now=now)
    _add(store, db, None, "guideline.txt", days_old=5000, now=now)


def test_given_no_apply_flag_then_the_run_reports_and_deletes_nothing(env, capsys):
    cli, store, _, db, tmp_path, _ = env
    _seed_for_cli(store, db)

    assert cli.main(["--older-than-days", "365"]) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["applied"] is False
    assert report["summary"] == {"expire": 1, "held": 1, "keep": 1}
    assert {c["claim_id"]: c["decision"] for c in report["claims"]} == {"CLM-OLD": "expire", "CLM-HELD": "held"}
    assert len(store.get_claim_documents("CLM-OLD")) == 2
    assert _audit(tmp_path) == []


def test_given_apply_then_expired_claims_go_and_everything_else_stays(env, capsys):
    cli, store, job_store, db, tmp_path, _ = env
    _seed_for_cli(store, db)
    _job(job_store, "CLM-OLD", IngestionStatus.indexed)

    assert cli.main(["--older-than-days", "365", "--apply"]) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["applied"] is True
    assert report["summary"] == {"expired": 1, "held": 1, "keep": 1}
    expired = next(c for c in report["claims"] if c["claim_id"] == "CLM-OLD")
    assert (expired["documents_deleted"], expired["jobs_deleted"]) == (2, 1)
    assert store.get_claim_documents("CLM-OLD") == []
    assert len(store.get_claim_documents("CLM-HELD")) == 1
    assert len(store.get_claim_documents("CLM-NEW")) == 1
    assert [d["filename"] for d in store.get_all_documents()] == ["guideline.txt"]


def test_given_apply_then_each_expiry_is_an_audit_event_that_says_why(env, capsys):
    cli, store, _, db, tmp_path, _ = env
    _seed_for_cli(store, db)

    cli.main(["--older-than-days", "365", "--apply"])

    events = _audit(tmp_path)
    assert len(events) == 1
    event = events[0]
    assert (event["event"], event["outcome"], event["reason"]) == ("claim_purge", "purged", "retention")
    assert (event["claim_id"], event["retention_days"], event["document_count"]) == ("CLM-OLD", 365, 2)
    assert event["subject"].startswith("cli:")
    assert "filename" not in event


def test_given_a_second_run_then_there_is_nothing_left_to_expire(env, capsys):
    cli, store, _, db, tmp_path, _ = env
    _seed_for_cli(store, db)
    cli.main(["--older-than-days", "365", "--apply"])
    capsys.readouterr()

    assert cli.main(["--older-than-days", "365", "--apply"]) == 0

    assert json.loads(capsys.readouterr().out)["summary"] == {"held": 1, "keep": 1}
    assert len(_audit(tmp_path)) == 1


def test_given_one_claim_fails_then_the_others_still_expire_and_the_exit_code_says_so(env, capsys, monkeypatch):
    cli, store, _, db, tmp_path, _ = env
    now = datetime.now()
    _add(store, db, "CLM-A", "a.txt", days_old=900, now=now)
    _add(store, db, "CLM-B", "a.txt", days_old=900, now=now)
    import backend.claim_purge as claim_purge

    real = claim_purge.purge_claim

    def flaky(**kwargs):
        if kwargs["claim_id"] == "CLM-A":
            raise RuntimeError("storage unavailable")
        return real(**kwargs)

    monkeypatch.setattr(claim_purge, "purge_claim", flaky)

    assert cli.main(["--older-than-days", "365", "--apply"]) == 1

    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert report["summary"] == {"error": 1, "expired": 1}
    assert next(c for c in report["claims"] if c["claim_id"] == "CLM-A")["error"] == "RuntimeError"
    assert [e["claim_id"] for e in _audit(tmp_path)] == ["CLM-B"]


def test_given_a_required_status_without_a_claims_system_then_the_run_does_not_start(env, capsys):
    cli, store, _, db, _, _ = env
    _seed_for_cli(store, db)

    assert cli.main(["--older-than-days", "365", "--require-status", "closed", "--apply"]) == 2

    assert "claims system" in capsys.readouterr().err
    assert len(store.get_claim_documents("CLM-OLD")) == 2


def test_given_a_required_status_from_a_claims_file_then_only_closed_claims_expire(env, capsys, monkeypatch):
    cli, store, _, db, tmp_path, _ = env
    now = datetime.now()
    _add(store, db, "CLM-CLOSED", "a.txt", days_old=900, now=now)
    _add(store, db, "CLM-OPEN", "a.txt", days_old=900, now=now)
    claims_file = tmp_path / "claims.json"
    record = {"insured": "Dana Whitfield", "vehicle": "2021 Subaru Outback", "facility": "Summit Collision",
              "plan": "Standard", "deductible": "$500", "totalEst": "$2,400.00",
              "estimate": [{"cat": "Body", "op": "Repair quarter panel", "rate": "$60/hr", "qty": "4.0 hrs", "total": "$240"}]}
    claims_file.write_text(json.dumps({"claims": [
        {"id": "CLM-CLOSED", "status": "Closed", **record}, {"id": "CLM-OPEN", "status": "Open", **record}]}),
        encoding="utf-8")
    monkeypatch.setenv("CLAIMS_SOURCE", "file")
    monkeypatch.setenv("CLAIMS_FILE", str(claims_file))

    assert cli.main(["--older-than-days", "365", "--require-status", "closed", "--apply"]) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["summary"] == {"expired": 1, "status": 1}
    assert store.get_claim_documents("CLM-CLOSED") == []
    assert len(store.get_claim_documents("CLM-OPEN")) == 1


@pytest.mark.parametrize("days", ["0", "-5"])
def test_given_a_retention_period_under_one_day_then_the_command_refuses(env, days):
    cli = env[0]
    with pytest.raises(SystemExit) as raised:
        cli.main(["--older-than-days", days])
    assert raised.value.code == 2
