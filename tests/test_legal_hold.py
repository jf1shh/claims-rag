"""Legal holds (backend/legal_hold.py): while a claim is held, nothing may delete or replace its
documents. Covers the holds file (including every way it can fail towards preserving), the store
guard, the purge, the ingestion worker executing a delete queued before the hold, the API's 409s
and their audit events, and the command line."""

import hashlib
import importlib
import json
import logging
import os
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from backend.app import app
from backend.app import runtime as app_module
from backend.audit import JsonlAuditSink
from backend.blob_store import LocalDocumentBlobStore
from backend.claim_purge import purge_claim
from backend.ingestion import IngestionJob, IngestionService, IngestionStatus
from backend.ingestion_worker import DEAD_LETTERED, INDEXED, IngestionWorker
from backend.job_store import SqliteJobStore
from backend.legal_hold import LegalHoldError, LegalHoldFileError, LegalHolds, guard_store
from backend.queue import InProcessQueue
from backend.rag_engine import SQLiteVectorStore
from backend.rate_limit import SlidingWindowRateLimiter

TEXT = "Photos of the left quarter panel after the collision on Route 9."


class _FakeEmbedder:
    def _vec(self, text):
        digest = hashlib.md5((text or "").encode()).digest()
        return [digest[i % len(digest)] / 255.0 for i in range(16)]

    def embed_chunks(self, chunks):
        return [self._vec(c) for c in chunks]

    def embed_query(self, query):
        return self._vec(query)


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def _write(path, holds=(), everything=False):
    path.write_text(json.dumps({"hold_everything": everything, "holds": list(holds)}), encoding="utf-8")
    # Two writes inside one timestamp tick must still look different to the reloader.
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    return path


@pytest.fixture
def holds_file(tmp_path):
    return _write(tmp_path / "holds.json", [{"claim_id": "CLM-HELD", "reason": "Litigation, matter 24-0871"}])


@pytest.fixture
def store(tmp_path):
    return SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))


# --- the holds file ----------------------------------------------------------


def test_given_no_file_then_nothing_is_held():
    holds = LegalHolds()

    assert holds.configured is False
    assert holds.is_held("CLM-1") is False
    assert holds.is_held(None) is False
    assert holds.held_claims() == []
    holds.ensure_not_held("CLM-1", "delete")


def test_given_a_hold_then_only_that_claim_is_held(holds_file):
    holds = LegalHolds(holds_file)

    assert holds.configured is True
    assert holds.is_held("CLM-HELD") is True
    assert holds.is_held("CLM-OTHER") is False
    assert holds.is_held(None) is False
    assert holds.held_claims() == ["CLM-HELD"]
    assert holds.hold_for("CLM-HELD")["reason"] == "Litigation, matter 24-0871"
    assert holds.hold_for("CLM-OTHER") is None
    with pytest.raises(LegalHoldError, match="CLM-HELD"):
        holds.ensure_not_held("CLM-HELD", "delete")


def test_given_hold_everything_then_global_documents_are_held_too(tmp_path):
    holds = LegalHolds(_write(tmp_path / "holds.json", everything=True))

    assert holds.hold_everything is True
    assert holds.is_held(None) is True
    assert holds.is_held("CLM-ANY") is True
    with pytest.raises(LegalHoldError, match="this tenant"):
        holds.ensure_not_held(None, "delete")


def test_given_plain_claim_ids_then_they_are_accepted(tmp_path):
    path = tmp_path / "holds.json"
    path.write_text(json.dumps({"holds": ["CLM-1", "CLM-2"]}), encoding="utf-8")

    assert LegalHolds(path).held_claims() == ["CLM-1", "CLM-2"]


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"holds": "CLM-1"}',
        '{"holds": [{"reason": "no claim id"}]}',
        '{"holds": [{"claim_id": ""}]}',
        '{"holds": [{"claim_id": "CLM-1", "reason": 7}]}',
        '{"hold_everything": "yes", "holds": []}',
        '{"holds": [], "claims": ["CLM-1"]}',
    ],
)
def test_given_a_file_that_cannot_be_used_then_startup_stops(tmp_path, content):
    path = tmp_path / "holds.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(LegalHoldFileError):
        LegalHolds(path)


def test_given_a_configured_file_that_is_missing_then_startup_stops(tmp_path):
    with pytest.raises(LegalHoldFileError, match="cannot be read"):
        LegalHolds(tmp_path / "absent.json")


def test_given_a_hold_added_to_the_file_then_it_takes_effect_without_a_restart(holds_file):
    clock = _Clock()
    holds = LegalHolds(holds_file, recheck_seconds=5.0, clock=clock)
    assert holds.is_held("CLM-NEW") is False

    _write(holds_file, [{"claim_id": "CLM-HELD"}, {"claim_id": "CLM-NEW"}])
    clock.now = 4.0
    assert holds.is_held("CLM-NEW") is False  # not rechecked yet
    clock.now = 6.0
    assert holds.is_held("CLM-NEW") is True


def test_given_a_hold_removed_from_the_file_then_it_is_released(holds_file):
    clock = _Clock()
    holds = LegalHolds(holds_file, clock=clock)

    _write(holds_file, [])
    clock.now = 10.0

    assert holds.is_held("CLM-HELD") is False


def test_given_a_replacement_that_cannot_be_read_then_the_holds_in_force_stay(holds_file, caplog):
    clock = _Clock()
    holds = LegalHolds(holds_file, clock=clock)

    holds_file.write_text("{ truncated", encoding="utf-8")
    clock.now = 10.0
    with caplog.at_level(logging.ERROR, logger="backend.legal_hold"):
        assert holds.is_held("CLM-HELD") is True

    assert "stay in force" in caplog.text


def test_given_the_file_was_removed_then_the_holds_in_force_stay(holds_file, caplog):
    clock = _Clock()
    holds = LegalHolds(holds_file, clock=clock)

    holds_file.unlink()
    clock.now = 10.0
    with caplog.at_level(logging.ERROR, logger="backend.legal_hold"):
        assert holds.is_held("CLM-HELD") is True

    assert "stay in force" in caplog.text


def test_given_a_reload_that_changes_the_holds_then_the_change_is_reported_once(holds_file):
    clock, changes = _Clock(), []
    holds = LegalHolds(holds_file, clock=clock)
    holds.on_change = lambda added, removed, everything: changes.append((added, removed, everything))

    _write(holds_file, [{"claim_id": "CLM-NEW"}], everything=True)
    clock.now = 10.0
    holds.is_held("CLM-NEW")
    clock.now = 20.0
    holds.is_held("CLM-NEW")  # unchanged file: nothing more to report

    assert changes == [(["CLM-NEW"], ["CLM-HELD"], True)]


def test_given_the_change_cannot_be_recorded_then_the_new_holds_still_apply(holds_file, caplog):
    clock = _Clock()
    holds = LegalHolds(holds_file, clock=clock)

    def failing(added, removed, everything):
        raise RuntimeError("audit store down")

    holds.on_change = failing
    _write(holds_file, [{"claim_id": "CLM-HELD"}, {"claim_id": "CLM-NEW"}])
    clock.now = 10.0

    with caplog.at_level(logging.ERROR, logger="backend.legal_hold"):
        assert holds.is_held("CLM-NEW") is True
    assert "could not be recorded" in caplog.text


# --- the store guard ---------------------------------------------------------


def test_given_a_held_claim_then_the_store_refuses_to_delete_its_document(store, holds_file):
    guard_store(store, LegalHolds(holds_file))
    store.add_document("photos.txt", "txt", 10, TEXT, _FakeEmbedder(), claim_id="CLM-HELD")
    store.add_document("photos.txt", "txt", 10, TEXT, _FakeEmbedder(), claim_id="CLM-OTHER")

    with pytest.raises(LegalHoldError):
        store.delete_document("photos.txt", "CLM-HELD")
    with pytest.raises(LegalHoldError):
        store.delete_document("photos.txt", claim_id="CLM-HELD")

    assert len(store.get_claim_documents("CLM-HELD")) == 1
    assert store.delete_document("photos.txt", "CLM-OTHER") is True


def test_given_a_held_claim_then_a_new_document_is_accepted_and_a_replacement_is_refused(store, holds_file):
    guard_store(store, LegalHolds(holds_file))
    store.add_document("photos.txt", "txt", 10, TEXT, _FakeEmbedder(), claim_id="CLM-HELD")

    store.add_document("estimate.txt", "txt", 10, "Estimate of repairs.", _FakeEmbedder(), claim_id="CLM-HELD")
    with pytest.raises(LegalHoldError, match="replacing"):
        store.add_document("photos.txt", "txt", 10, "Different content.", _FakeEmbedder(), claim_id="CLM-HELD")

    assert store.get_document_content("photos.txt", "CLM-HELD") == TEXT
    assert {d["filename"] for d in store.get_claim_documents("CLM-HELD")} == {"photos.txt", "estimate.txt"}


def test_given_hold_everything_then_a_global_document_cannot_be_deleted_or_replaced(store, tmp_path):
    guard_store(store, LegalHolds(_write(tmp_path / "holds.json", everything=True)))
    store.add_document("guideline.txt", "txt", 10, TEXT, _FakeEmbedder())

    with pytest.raises(LegalHoldError):
        store.delete_document("guideline.txt")
    with pytest.raises(LegalHoldError):
        store.add_document("guideline.txt", "txt", 10, "Changed.", _FakeEmbedder())

    assert store.get_document_content("guideline.txt") == TEXT


def test_given_a_store_guarded_twice_then_the_newer_holds_apply_and_it_is_wrapped_once(store, holds_file, tmp_path):
    guard_store(store, LegalHolds(holds_file))
    guarded_delete = store.delete_document
    guard_store(store, LegalHolds(_write(tmp_path / "none.json", [])))
    store.add_document("photos.txt", "txt", 10, TEXT, _FakeEmbedder(), claim_id="CLM-HELD")

    assert store.delete_document is guarded_delete
    assert store.delete_document("photos.txt", "CLM-HELD") is True


def test_given_a_hold_error_then_it_is_a_value_error_so_the_worker_does_not_retry():
    assert issubclass(LegalHoldError, ValueError)


# --- purge -------------------------------------------------------------------


def test_given_a_held_claim_then_purge_deletes_nothing(store, holds_file, tmp_path):
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    store.add_document("photos.txt", "txt", 10, TEXT, _FakeEmbedder(), claim_id="CLM-HELD")
    store.add_document("estimate.txt", "txt", 10, "Estimate.", _FakeEmbedder(), claim_id="CLM-HELD")

    with pytest.raises(LegalHoldError):
        purge_claim(vector_store=store, job_store=job_store, tenant_id="tenant-a", claim_id="CLM-HELD",
                    legal_holds=LegalHolds(holds_file))

    assert len(store.get_claim_documents("CLM-HELD")) == 2


def test_given_a_guarded_store_then_purge_finds_the_holds_without_being_handed_them(store, holds_file, tmp_path):
    guard_store(store, LegalHolds(holds_file))
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    store.add_document("photos.txt", "txt", 10, TEXT, _FakeEmbedder(), claim_id="CLM-HELD")

    with pytest.raises(LegalHoldError):
        purge_claim(vector_store=store, job_store=job_store, tenant_id="tenant-a", claim_id="CLM-HELD")

    assert len(store.get_claim_documents("CLM-HELD")) == 1


# --- the ingestion worker ----------------------------------------------------


@pytest.fixture
def worker_harness(tmp_path, holds_file):
    queue = InProcessQueue()
    blob = LocalDocumentBlobStore(tmp_path / "blobs")
    store = SQLiteVectorStore(db_path=str(tmp_path / "w.db"), storage_dir=str(tmp_path / "stored"), blob_store=blob)
    job_store = SqliteJobStore(str(tmp_path / "wjobs.db"))
    worker = IngestionWorker(queue=queue, vector_store=store, blob_store=blob, job_store=job_store,
                             embedding_engine_factory=lambda: _FakeEmbedder(), backoff_base_seconds=0.0, max_retries=3)
    store.add_document("photos.txt", "txt", 10, TEXT, _FakeEmbedder(), claim_id="CLM-HELD")
    guard_store(store, LegalHolds(holds_file))
    return queue, blob, store, job_store, worker


def test_given_a_delete_queued_before_the_hold_then_the_worker_does_not_execute_it(worker_harness):
    queue, _, store, job_store, worker = worker_harness
    now = datetime.now(timezone.utc)
    job_store.create(IngestionJob(job_id="job_del", tenant_id="tenant-a", document_id="", claim_id="CLM-HELD",
                                  filename="photos.txt", checksum="", idempotency_key="delete:photos.txt:CLM-HELD",
                                  status=IngestionStatus.queued, created_at=now, updated_at=now))
    queue.enqueue({"job_id": "job_del", "action": "delete", "tenant_id": "tenant-a",
                   "filename": "photos.txt", "claim_id": "CLM-HELD"})

    assert worker.process_message(queue.dequeue()) == DEAD_LETTERED

    assert store.get_document_content("photos.txt", "CLM-HELD") == TEXT
    job = job_store.get("job_del", "tenant-a")
    assert job.status is IngestionStatus.failed
    assert job.error_code == "REJECTED_BY_STORE"
    assert queue.dequeue() is None  # not retried


def test_given_a_replacement_queued_for_a_held_claim_then_the_worker_keeps_the_held_version(worker_harness):
    queue, blob, store, job_store, worker = worker_harness
    blob.put("staged/photos.txt", b"Replacement content.", "text/plain")
    queue.enqueue({"job_id": "job_up", "tenant_id": "tenant-a", "filename": "photos.txt",
                   "claim_id": "CLM-HELD", "blob_key": "staged/photos.txt", "etag": "e1"})

    assert worker.process_message(queue.dequeue()) == DEAD_LETTERED

    assert store.get_document_content("photos.txt", "CLM-HELD") == TEXT
    assert job_store.get("job_up", "tenant-a").error_code == "REJECTED_BY_STORE"


def test_given_a_new_file_queued_for_a_held_claim_then_the_worker_indexes_it(worker_harness):
    queue, blob, store, _, worker = worker_harness
    blob.put("staged/estimate.txt", b"Estimate of repairs.", "text/plain")
    queue.enqueue({"job_id": "job_new", "tenant_id": "tenant-a", "filename": "estimate.txt",
                   "claim_id": "CLM-HELD", "blob_key": "staged/estimate.txt", "etag": "e2"})

    assert worker.process_message(queue.dequeue()) == INDEXED
    assert len(store.get_claim_documents("CLM-HELD")) == 2


# --- the API -----------------------------------------------------------------


@pytest.fixture
def api(tmp_path, monkeypatch, holds_file):
    store = SQLiteVectorStore(db_path=str(tmp_path / "api.db"), storage_dir=str(tmp_path / "api_docs"))
    job_store = SqliteJobStore(str(tmp_path / "api_jobs.db"))
    sink_path = tmp_path / "audit.jsonl"
    monkeypatch.setattr(app_module, "vector_store", store)
    monkeypatch.setattr(app_module, "_async_blob_store", LocalDocumentBlobStore(tmp_path / "queue"))
    monkeypatch.setattr(app_module, "ingestion_service", IngestionService(queue=InProcessQueue(), job_store=job_store))
    monkeypatch.setattr(app_module, "ingestion_job_store", job_store)
    monkeypatch.setattr(app_module, "_audit_sink", JsonlAuditSink(sink_path))
    monkeypatch.setattr(app_module, "_get_embedding_engine", lambda: _FakeEmbedder())
    monkeypatch.setattr(app_module, "_rate_limiter", SlidingWindowRateLimiter(max_requests=1000, window_seconds=60.0))
    monkeypatch.setattr(app_module, "legal_holds", LegalHolds(holds_file), raising=False)
    store.add_document("photos.txt", "txt", 10, TEXT, _FakeEmbedder(), claim_id="CLM-HELD")
    store.add_document("photos.txt", "txt", 10, TEXT, _FakeEmbedder(), claim_id="CLM-OTHER")

    def events(event):
        lines = sink_path.read_text(encoding="utf-8").splitlines() if sink_path.exists() else []
        return [e for e in map(json.loads, lines) if e["event"] == event]

    return TestClient(app), store, events


def test_given_a_held_claim_when_a_document_is_deleted_then_409_and_it_stays(api):
    client, store, events = api

    response = client.post("/api/delete", json={"filename": "photos.txt", "claim_id": "CLM-HELD"})

    assert response.status_code == 409
    assert "legal hold" in response.json()["detail"]
    assert len(store.get_claim_documents("CLM-HELD")) == 1
    assert [e["outcome"] for e in events("delete")] == ["held"]
    assert events("delete")[0]["claim_id"] == "CLM-HELD"


def test_given_another_claim_when_a_document_is_deleted_then_it_goes(api):
    client, store, events = api

    response = client.post("/api/delete", json={"filename": "photos.txt", "claim_id": "CLM-OTHER"})

    assert response.status_code == 200
    assert store.get_claim_documents("CLM-OTHER") == []
    assert [e["outcome"] for e in events("delete")] == ["deleted"]


def test_given_a_held_claim_when_an_existing_file_is_uploaded_again_then_409_and_the_held_version_stays(api):
    client, store, events = api

    response = client.post("/api/upload-claim-file", data={"claim_id": "CLM-HELD"},
                           files={"file": ("photos.txt", b"Replacement content.", "text/plain")})

    assert response.status_code == 409
    assert store.get_document_content("photos.txt", "CLM-HELD") == TEXT
    assert [e["outcome"] for e in events("upload")] == ["held"]


def test_given_a_held_claim_when_a_new_file_is_uploaded_then_it_is_accepted(api):
    client, store, _ = api

    response = client.post("/api/upload-claim-file", data={"claim_id": "CLM-HELD"},
                           files={"file": ("estimate.txt", b"Estimate of repairs to the quarter panel.", "text/plain")})

    assert response.status_code == 200
    assert len(store.get_claim_documents("CLM-HELD")) == 2


def test_given_a_held_claim_when_purged_through_the_api_then_409_and_nothing_is_deleted(api):
    client, store, events = api

    response = client.delete("/api/claims/CLM-HELD")

    assert response.status_code == 409
    assert "legal hold" in response.json()["detail"]
    assert len(store.get_claim_documents("CLM-HELD")) == 1
    assert [e["outcome"] for e in events("claim_purge")] == ["held"]


def test_given_a_runtime_without_holds_then_deletes_work_as_before(api, monkeypatch):
    client, store, _ = api
    monkeypatch.setattr(app_module, "legal_holds", None, raising=False)

    assert client.post("/api/delete", json={"filename": "photos.txt", "claim_id": "CLM-HELD"}).status_code == 200
    assert store.get_claim_documents("CLM-HELD") == []


# --- configuration and the command line --------------------------------------


@pytest.fixture
def cli_env(tmp_path, monkeypatch, holds_file):
    for name, value in {
        "APP_ENV": "test", "RAG_DB_PATH": str(tmp_path / "cli.db"), "STORED_DOCUMENTS_DIR": str(tmp_path / "cli_docs"),
        "JOBS_DB_PATH": str(tmp_path / "cli_jobs.db"), "AUDIT_LOG_PATH": str(tmp_path / "cli_audit.jsonl"),
        "TENANT_ID": "tenant-a", "VECTOR_STORE": "sqlite", "QUEUE_PROVIDER": "in-process", "SIMULATION_MODE": "true",
        "LEGAL_HOLDS_FILE": str(holds_file),
    }.items():
        monkeypatch.setenv(name, value)
    store = SQLiteVectorStore(db_path=str(tmp_path / "cli.db"), storage_dir=str(tmp_path / "cli_docs"))
    store.add_document("photos.txt", "txt", 10, TEXT, _FakeEmbedder(), claim_id="CLM-HELD")
    return store, tmp_path


def test_given_legal_holds_file_then_every_store_the_application_builds_is_guarded(cli_env):
    from app_factory import build_dependencies
    from config import get_settings

    deps = build_dependencies(get_settings())
    try:
        assert deps.legal_holds.is_held("CLM-HELD") is True
        with pytest.raises(LegalHoldError):
            deps.vector_store.delete_document("photos.txt", "CLM-HELD")
    finally:
        deps.queue.close()


def test_given_a_hold_released_while_running_then_the_audit_log_records_it(cli_env, holds_file, monkeypatch):
    from app_factory import build_dependencies
    from config import get_settings

    _, tmp_path = cli_env
    deps = build_dependencies(get_settings())
    try:
        _write(holds_file, [{"claim_id": "CLM-ADDED"}])
        monkeypatch.setattr(deps.legal_holds, "_next_check", 0.0)
        assert deps.legal_holds.is_held("CLM-HELD") is False
    finally:
        deps.queue.close()

    events = [json.loads(line) for line in (tmp_path / "cli_audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(events) == 1
    event = events[0]
    assert (event["event"], event["subject"]) == ("legal_hold_change", "system:legal-holds-file")
    assert (event["added"], event["removed"], event["hold_everything"]) == (["CLM-ADDED"], ["CLM-HELD"], False)


def test_given_hold_everything_then_storage_garbage_collection_deletes_nothing(cli_env, holds_file, monkeypatch, capsys):
    _, tmp_path = cli_env
    import scripts.collect_source_garbage as garbage_cli

    orphan = tmp_path / "cli_docs" / "versions" / "orphan.bin"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b"left behind by a failed write")
    _write(holds_file, everything=True)
    monkeypatch.setattr("sys.argv", ["collect_source_garbage.py", "--apply"])

    assert garbage_cli.main() == 3

    assert orphan.exists()
    assert "legal hold" in capsys.readouterr().err

    _write(holds_file, [])
    assert garbage_cli.main() == 0
    assert not orphan.exists()


def test_given_an_unusable_legal_holds_file_then_the_application_does_not_start(cli_env, holds_file):
    from app_factory import build_dependencies
    from config import get_settings

    holds_file.write_text('{"holds": [{"reason": "claim id missing"}]}', encoding="utf-8")

    with pytest.raises(LegalHoldFileError):
        build_dependencies(get_settings())


def test_given_a_held_claim_then_the_purge_command_refuses_with_its_own_exit_code(cli_env, capsys):
    store, tmp_path = cli_env
    import scripts.purge_claim as purge_claim_cli

    importlib.reload(purge_claim_cli)

    assert purge_claim_cli.main(["--claim-id", "CLM-HELD", "--yes"]) == 3

    assert "legal hold" in capsys.readouterr().err
    assert len(store.get_claim_documents("CLM-HELD")) == 1
    audit = tmp_path / "cli_audit.jsonl"
    assert not audit.exists() or "purged" not in audit.read_text(encoding="utf-8")
