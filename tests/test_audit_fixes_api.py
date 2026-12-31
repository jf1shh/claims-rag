"""Regression tests for API, ingestion-queue and operations-script defects.

Hermetic: temp paths, the in-process queue and a fake embedder. No Postgres, no models.
"""

import gzip
import hashlib
import json
import subprocess
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app_factory import create_app
from backend import audit_archive
from backend.blob_store import LocalDocumentBlobStore
from backend.claim_purge import PurgeResult
from backend.ingestion import IngestionJob, IngestionService, IngestionStatus
from backend.ingestion_worker import (
    DEAD_LETTERED,
    DELETED,
    DUPLICATE,
    INDEXED,
    REJECTED,
    IngestionWorker,
    TenantIngestionWorker,
)
from backend.job_store import SqliteJobStore
from backend.legal_hold import LegalHoldError
from backend.pg_state import AUDIT_GENESIS_HASH, PostgresJobStore, audit_event_hash
from backend.queue import InProcessQueue
from backend.rag_engine import SQLiteVectorStore
from backend.s3_events import S3EventIngestBridge
from backend.source_storage import SourceCleanupError
from config import Settings
from scripts import restore_drill
from scripts.verify_audit_chain import _check_archives

CLAIM = "#2026-99382"


class _Embedder:
    model_id = "fake"

    def embed_chunks(self, chunks):
        return [[1.0] * 16 for _ in chunks]

    def embed_query(self, query):
        return [1.0] * 16


class _BrokenEmbedder(_Embedder):
    def embed_query(self, query):
        raise RuntimeError("embedding engine down")


@pytest.fixture
def build(tmp_path, monkeypatch):
    """Returns a builder: build(mode, embedder) -> (client, runtime, queue)."""

    def _build(mode="sync", embedder=None):
        app = create_app(Settings(
            app_env="test", ingestion_mode=mode, llm_provider="none", rag_db_path=tmp_path / "rag.db",
            jobs_db_path=tmp_path / "jobs.db", audit_log_path=tmp_path / "audit.jsonl",
            stored_documents_dir=tmp_path / "docs"))
        runtime = app.state.runtime
        engine = embedder or _Embedder()
        monkeypatch.setattr(runtime, "_get_embedding_engine", lambda: engine)
        client = TestClient(app, base_url="http://localhost", raise_server_exceptions=False)
        return client, runtime, app.state.dependencies.queue

    return _build


def _queue_down(*args, **kwargs):
    raise ConnectionError("queue unreachable")


def _staged(tmp_path):
    return [path for path in tmp_path.rglob("*.txt") if "staging" in path.parts]


def _upload(client, claim_id=CLAIM, name="a.txt"):
    return client.post("/api/upload-claim-file", data={"claim_id": claim_id},
                       files={"file": (name, b"loss statement", "text/plain")})


def test_given_the_queue_is_down_when_a_file_is_uploaded_then_a_retry_queues_it_and_nothing_is_left(
        build, tmp_path, monkeypatch):
    client, runtime, queue = build("async")
    with monkeypatch.context() as patch:
        patch.setattr(queue, "enqueue", _queue_down)
        assert _upload(client).status_code == 500
    assert _staged(tmp_path) == []
    assert runtime.ingestion_job_store.active_jobs_for_claim(runtime.settings.tenant_id, CLAIM) == 0

    assert _upload(client).status_code == 202

    assert queue.pending_count == 1
    assert len(_staged(tmp_path)) == 1


def test_given_the_queue_is_down_when_a_delete_is_requested_then_a_retry_queues_it(build, monkeypatch):
    client, runtime, queue = build("async")
    runtime.vector_store.add_document("g.txt", "txt", 4, "text", _Embedder())
    with monkeypatch.context() as patch:
        patch.setattr(queue, "enqueue", _queue_down)
        assert client.post("/api/delete", json={"filename": "g.txt"}).status_code == 500

    assert client.post("/api/delete", json={"filename": "g.txt"}).status_code == 202

    assert queue.pending_count == 1


def test_given_no_job_store_when_enqueue_fails_then_the_next_submit_sends_a_message(monkeypatch):
    queue = InProcessQueue()
    service = IngestionService(queue=queue)
    with monkeypatch.context() as patch:
        patch.setattr(queue, "enqueue", _queue_down)
        with pytest.raises(ConnectionError):
            service.submit(tenant_id="t", filename="a.txt", content=b"x")

    job = service.submit(tenant_id="t", filename="a.txt", content=b"x")

    assert job.status is IngestionStatus.queued and queue.pending_count == 1


def test_given_the_same_file_is_uploaded_while_queued_then_only_the_queued_copy_is_staged(build, tmp_path):
    client, _, queue = build("async")
    first, second = _upload(client), _upload(client)

    assert first.json()["job_id"] == second.json()["job_id"]
    assert queue.pending_count == 1
    staged = _staged(tmp_path)
    assert len(staged) == 1
    assert queue.dequeue().payload["blob_key"].split("/")[1] == staged[0].parent.name


def test_given_a_chat_that_fails_in_the_pipeline_then_it_is_still_audited(build):
    client, runtime, _ = build(embedder=_BrokenEmbedder())

    response = client.post("/api/chat", json={"query": "deductible?", "engine": "simulated", "claim_id": CLAIM})

    assert response.status_code == 500
    events = [event for event in runtime._audit_sink.read_events() if event["event"] == "chat"]
    assert [(event["outcome"], event["claim_id"]) for event in events] == [("failed", CLAIM)]


@pytest.mark.parametrize("name", ["a" * 250 + ".txt", "\u4e2d" * 90 + ".txt"])
def test_given_a_file_name_too_long_for_disk_when_uploaded_then_400(build, name):
    client, _, _ = build()

    response = client.post("/api/upload", files={"file": (name, b"hello", "text/plain")})

    assert response.status_code == 400
    assert response.json()["detail"] == "Filename is too long."


@pytest.mark.parametrize("claim_id", ["a/b", "a\\b", "x" * 129])
def test_given_a_claim_id_that_purge_refuses_when_uploading_then_400(build, claim_id):
    client, runtime, _ = build()

    response = _upload(client, claim_id=claim_id)

    assert response.status_code == 400
    assert runtime.vector_store.get_claim_documents(claim_id) == []


def _archive(directory, name, events):
    """A self-consistent audit archive and its manifest; returns (path, head hash)."""
    path, previous, lines = directory / name, AUDIT_GENESIS_HASH, []
    for seq, event in enumerate(events, 1):
        payload = json.dumps(event, sort_keys=True, separators=(",", ":"))
        digest = audit_event_hash(previous, payload)
        lines.append(json.dumps({"seq": seq, "recorded_at": "2025-01-01T00:00:00+00:00", "payload": payload,
                                 "prev_hash": previous, "hash": digest}))
        previous = digest
    path.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode()))
    audit_archive.manifest_path(path).write_text(json.dumps({
        "format": 1, "tenant_id": "t", "first_seq": 1, "through_seq": len(events), "events": len(events),
        "events_before": 0, "events_archived": len(events), "start_hash": AUDIT_GENESIS_HASH, "head_hash": previous,
        "first_recorded_at": "2025-01-01T00:00:00+00:00", "last_recorded_at": "2025-01-01T00:00:00+00:00",
        "archive_name": name, "archive_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "created_at": "2025-01-02T00:00:00+00:00",
    }))
    return path, previous


def test_given_a_replaced_archive_with_the_same_event_count_then_history_does_not_verify(tmp_path):
    real, checkpoint = _archive(tmp_path, "real.gz", [{"tenant_id": "t", "event": "delete"}])
    forged, _ = _archive(tmp_path, "forged.gz", [{"tenant_id": "t", "event": "chat"}])
    live = {"ok": True, "archived_events": 1}

    assert _check_archives([real], "t", live, lambda position: checkpoint)["full_history_verified"] is True
    rejected = _check_archives([forged], "t", live, lambda position: checkpoint)

    assert rejected["ok"] is False and rejected["full_history_verified"] is False
    assert "checkpoint hash" in rejected["reason"]


def test_given_an_encoded_password_and_tls_options_then_client_tools_get_what_psycopg_gets(monkeypatch):
    seen = {}

    def fake_run(command, env, **kwargs):
        seen.update(command=command, env=env)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(restore_drill.subprocess, "run", fake_run)
    dsn = ("postgresql://backup%40ops:p%40ss%2Fw@db.internal/claimsrag"
           "?sslmode=verify-full&sslrootcert=/etc/ssl/db.pem")

    restore_drill._run(["pg_dump", *restore_drill._connection_args(dsn)], password_dsn=dsn)

    assert seen["env"]["PGPASSWORD"] == "p@ss/w"
    assert seen["env"]["PGSSLMODE"] == "verify-full"
    assert seen["env"]["PGSSLROOTCERT"] == "/etc/ssl/db.pem"
    assert seen["command"][1:] == ["--host", "db.internal", "--username", "backup@ops"]


@pytest.mark.parametrize("sent, filename", [
    ("loss+statement.txt", "loss statement.txt"),
    ("a%2Bb.txt", "a+b.txt"),
])
def test_given_a_form_encoded_s3_event_key_then_the_real_object_name_is_queued(sent, filename):
    queue = InProcessQueue()
    bridge = S3EventIngestBridge(queue, "bucket", "tenant-a")

    bridge.handle_event([{"eventName": "ObjectCreated:Put", "s3": {
        "bucket": {"name": "bucket"}, "object": {"key": f"tenant-a/inbound/global/{sent}", "eTag": "e1"}}}])

    payload = queue.dequeue().payload
    assert payload["filename"] == filename
    assert payload["blob_key"] == f"inbound/global/{filename}"


# --------------------------------------------------------------------------- #
# A delete that committed but could not remove the source file
# --------------------------------------------------------------------------- #


def _delete_then_fail_cleanup(monkeypatch, store):
    real = store.delete_document

    def delete(filename, claim_id=None, only_key=None):
        assert real(filename, claim_id=claim_id, only_key=only_key)
        raise SourceCleanupError("source file not removed")

    monkeypatch.setattr(store, "delete_document", delete)


def _worker_for(runtime, queue, **kwargs):
    return IngestionWorker(
        queue=queue, vector_store=runtime.vector_store, blob_store=runtime._async_blob_store,
        embedding_engine_factory=_Embedder, job_store=runtime.ingestion_job_store,
        backoff_base_seconds=0.0, **kwargs)


def test_given_the_source_file_cannot_be_removed_when_the_worker_deletes_then_it_is_not_retried(
        build, monkeypatch, caplog):
    client, runtime, queue = build("async")
    runtime.vector_store.add_document("g.txt", "txt", 4, "text", _Embedder())
    job_id = client.post("/api/delete", json={"filename": "g.txt"}).json()["job_id"]
    _delete_then_fail_cleanup(monkeypatch, runtime.vector_store)

    outcome = _worker_for(runtime, queue).process_message(queue.dequeue())

    assert outcome == DELETED
    assert (queue.pending_count, queue.in_flight_count, queue.dead_letter_count) == (0, 0, 0)
    job = runtime.ingestion_job_store.get(job_id, runtime.settings.tenant_id)
    assert job.status is IngestionStatus.deleted and job.filename == "[deleted]"
    assert "operator cleanup required" in caplog.text


def test_given_the_source_file_cannot_be_removed_when_deleted_inline_then_the_answer_says_deleted(
        build, monkeypatch):
    client, runtime, _ = build()
    runtime.vector_store.add_document("g.txt", "txt", 4, "text", _Embedder())
    _delete_then_fail_cleanup(monkeypatch, runtime.vector_store)

    response = client.post("/api/delete", json={"filename": "g.txt"})

    assert response.status_code == 200
    assert response.json()["status"] == "deleted"
    assert "operator" in response.json()["message"]
    events = [event for event in runtime._audit_sink.read_events() if event["event"] == "delete"]
    assert [(event["outcome"], event.get("source_cleanup")) for event in events] == [("deleted", "failed")]


# --------------------------------------------------------------------------- #
# Marking a job failed must not overwrite another worker's result
# --------------------------------------------------------------------------- #


def _queued_job(job_id="job_1", tenant_id="t", **overrides):
    now = datetime.now(timezone.utc)
    fields = {"job_id": job_id, "tenant_id": tenant_id, "document_id": "", "claim_id": None, "filename": "g.txt",
              "checksum": "", "idempotency_key": "delete:g.txt:", "status": IngestionStatus.queued,
              "created_at": now, "updated_at": now}
    return IngestionJob(**{**fields, **overrides})


def test_given_job_states_when_failing_only_if_unclaimed_then_only_a_free_queued_job_changes(tmp_path):
    jobs = SqliteJobStore(str(tmp_path / "jobs.db"))
    for job_id in ("free", "live", "lapsed", "own"):
        jobs.create(_queued_job(job_id))
    jobs.create(_queued_job("done", status=IngestionStatus.indexed))
    hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
    jobs.claim("live", "t", "other", 120)
    jobs.claim("lapsed", "t", "other", 120, now=hour_ago)
    jobs.claim("own", "t", "me", 120)

    def fail(job_id, tenant_id="t"):
        return jobs.fail_if_unclaimed(job_id, tenant_id, "CODE", "why", 120, claim_token="me")

    assert fail("free", "someone-else") is False
    assert [fail(job_id) for job_id in ("free", "live", "lapsed", "own", "done")] == [True, False, True, True, False]
    assert jobs.get("live", "t").status is IngestionStatus.queued
    assert jobs.get("done", "t").status is IngestionStatus.indexed
    failed = jobs.get("free", "t")
    assert (failed.status, failed.error_code, failed.error_message) == (IngestionStatus.failed, "CODE", "why")


class _RecordingPool:
    """A stand-in for PgStatePool that records statements."""

    def __init__(self, rowcount):
        self.rowcount, self.calls = rowcount, []

    @contextmanager
    def transaction(self):
        yield self

    def execute(self, statement, params):
        self.calls.append((" ".join(statement.split()), params))
        return self


@pytest.mark.parametrize("rowcount", [0, 1])
def test_given_postgres_when_failing_only_if_unclaimed_then_one_guarded_update_runs(rowcount):
    pool = _RecordingPool(rowcount)
    now = datetime.now(timezone.utc)

    changed = PostgresJobStore(pool).fail_if_unclaimed("j", "t", "CODE", "why", 120, claim_token="me", now=now)

    assert changed is bool(rowcount)
    [(statement, params)] = pool.calls
    assert statement.startswith("UPDATE ingestion_jobs SET status = %s")
    assert "AND status = %s AND (claimed_at IS NULL OR claimed_at < %s OR claim_token = %s)" in statement
    assert statement.count("%s") == len(params)
    assert params == ("failed", "CODE", "why", now, "j", "t", "queued", now - timedelta(seconds=120), "me")


def test_given_another_worker_holds_the_delete_job_when_retries_run_out_then_its_job_is_left_alone(
        build, monkeypatch):
    client, runtime, queue = build("async")
    runtime.vector_store.add_document("g.txt", "txt", 4, "text", _Embedder())
    tenant = runtime.settings.tenant_id
    job_id = client.post("/api/delete", json={"filename": "g.txt"}).json()["job_id"]
    jobs = runtime.ingestion_job_store
    jobs.claim(job_id, tenant, "other-worker", 120)

    def claim_down(*args, **kwargs):
        raise ConnectionError("database down")

    monkeypatch.setattr(jobs, "claim", claim_down)

    assert _worker_for(runtime, queue, max_retries=1).process_message(queue.dequeue()) == REJECTED
    assert _worker_for(runtime, queue, max_retries=1).process_message(queue.dequeue()) == DEAD_LETTERED

    assert jobs.get(job_id, tenant).status is IngestionStatus.queued


@pytest.mark.parametrize("action", ["upload", "delete"])
def test_given_a_worker_took_the_message_before_enqueue_failed_then_its_job_is_left_alone(
        build, tmp_path, monkeypatch, action):
    client, runtime, queue = build("async")
    runtime.vector_store.add_document("g.txt", "txt", 4, "text", _Embedder())
    send, taken = queue.enqueue, []

    def accepted_and_taken_then_failed(payload, **kwargs):
        send(payload, **kwargs)
        taken.append(payload)
        runtime.ingestion_job_store.claim(payload["job_id"], payload["tenant_id"], "a-worker", 120)
        raise ConnectionError("no reply from the queue")

    monkeypatch.setattr(queue, "enqueue", accepted_and_taken_then_failed)

    response = (_upload(client) if action == "upload"
                else client.post("/api/delete", json={"filename": "g.txt"}))

    assert response.status_code == 500
    job = runtime.ingestion_job_store.get(taken[0]["job_id"], runtime.settings.tenant_id)
    assert job.status is IngestionStatus.queued
    if action == "upload":
        # The worker that holds the job still finds its bytes.
        assert len(_staged(tmp_path)) == 1


# --------------------------------------------------------------------------- #
# The queue accepted a message and enqueue still raised
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("action", ["upload", "delete"])
def test_given_the_queue_accepted_a_message_then_raised_then_the_worker_acks_it_quietly(
        build, monkeypatch, action):
    client, runtime, queue = build("async")
    runtime.vector_store.add_document("g.txt", "txt", 4, "text", _Embedder())
    send = queue.enqueue

    def accepted_then_failed(payload, **kwargs):
        send(payload, **kwargs)
        raise ConnectionError("no reply from the queue")

    monkeypatch.setattr(queue, "enqueue", accepted_then_failed)
    response = (_upload(client) if action == "upload"
                else client.post("/api/delete", json={"filename": "g.txt"}))
    assert response.status_code == 500
    message = queue.dequeue()

    outcome = _worker_for(runtime, queue).process_message(message)

    assert outcome == DUPLICATE
    assert (queue.pending_count, queue.in_flight_count, queue.dead_letter_count) == (0, 0, 0)
    job = runtime.ingestion_job_store.get(message.payload["job_id"], runtime.settings.tenant_id)
    assert (job.status, job.error_code) == (IngestionStatus.failed, "ENQUEUE_FAILED")
    assert [d["filename"] for d in runtime.vector_store.get_all_documents()] == ["g.txt"]
    assert runtime.vector_store.get_document_content("g.txt") == "text"


def test_given_a_file_gone_before_its_delete_is_queued_then_nothing_is_queued(build, monkeypatch):
    client, runtime, queue = build("async")
    runtime.vector_store.add_document("g.txt", "txt", 4, "text", _Embedder())
    monkeypatch.setattr(runtime.vector_store, "get_blob_key", lambda *a, **k: None)
    assert client.post("/api/delete", json={"filename": "g.txt"}).status_code == 404
    assert queue.pending_count == 0


# --------------------------------------------------------------------------- #
# S3 put-events against what is indexed now
# --------------------------------------------------------------------------- #


@pytest.fixture
def s3(tmp_path):
    """put(etag, job_id, text): one object version lands and its event is processed."""
    queue = InProcessQueue()
    blobs = LocalDocumentBlobStore(tmp_path / "blobs")
    store = SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"),
                              blob_store=blobs)
    jobs = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = IngestionWorker(queue, store, blobs, _Embedder, job_store=jobs)

    def put(etag, job_id, text):
        blobs.put("inbound/global/a.txt", text.encode(), "text/plain")
        queue.enqueue({"job_id": job_id, "tenant_id": "t", "filename": "a.txt", "claim_id": None,
                       "blob_key": "inbound/global/a.txt", "etag": etag})
        return worker.process_message(queue.dequeue())

    put.store, put.jobs = store, jobs
    return put


def test_given_the_document_was_replaced_another_way_when_the_object_is_put_again_then_it_is_indexed(s3):
    assert s3("v1", "job_a", "version A") == INDEXED
    s3.store.add_document("a.txt", "txt", 9, "version B", _Embedder())

    assert s3("v1", "job_b", "version A") == INDEXED

    assert s3.store.get_document_content("a.txt") == "version A"
    assert s3("v1", "job_c", "version A") == DUPLICATE


def test_given_the_document_was_deleted_when_the_object_is_put_again_then_it_is_indexed(s3):
    assert s3("v1", "job_a", "version A") == INDEXED
    assert s3.store.delete_document("a.txt")

    assert s3("v1", "job_b", "version A") == INDEXED


def test_given_the_same_version_is_still_in_flight_then_the_second_event_is_dropped(s3):
    s3.jobs.create(_queued_job("job_a", idempotency_key="s3:inbound/global/a.txt:v1"))

    assert s3("v1", "job_b", "version A") == DUPLICATE


# --------------------------------------------------------------------------- #
# A stop event passed to run_forever
# --------------------------------------------------------------------------- #


class _DeleteLog:
    def __init__(self, after):
        self.names, self.after = [], after

    def delete_document(self, filename, claim_id=None):
        self.names.append(filename)
        self.after()
        return True


@pytest.mark.parametrize("shape", ["one tenant", "shared queue", "own queues"])
def test_given_a_backlog_when_the_passed_stop_event_is_set_then_it_stops_between_messages(shape):
    stop, shared = threading.Event(), InProcessQueue()
    store = _DeleteLog(stop.set)
    tenants = ["t"] if shape == "one tenant" else ["a", "b"]
    queues = {name: InProcessQueue() if shape == "own queues" else shared for name in tenants}
    workers = {name: IngestionWorker(queues[name], store, object(), object, tenant_id=name) for name in tenants}
    for name in tenants:
        for index in range(3):
            queues[name].enqueue({"action": "delete", "tenant_id": name, "filename": f"{name}{index}"})
    worker = workers["t"] if shape == "one tenant" else TenantIngestionWorker(queues[tenants[0]], workers)
    runner = threading.Thread(target=worker.run_forever, args=(stop,), daemon=True)

    runner.start()
    runner.join(timeout=10)

    assert not runner.is_alive()
    assert len(store.names) == 1
    assert sum(queue.pending_count for queue in set(queues.values())) == 3 * len(tenants) - 1


# --------------------------------------------------------------------------- #
# A chat that ended in an error is not a completed chat
# --------------------------------------------------------------------------- #


def _chat_events(runtime):
    return [event for event in runtime._audit_sink.read_events() if event["event"] == "chat"]


def _chat_count(runtime, outcome):
    return runtime._metrics.sample("claimsrag_audited_actions_total", {"event": "chat", "outcome": outcome})


@pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
@pytest.mark.parametrize("status, outcome", [("error", "failed"), ("refused", "completed")])
def test_given_a_chat_result_status_then_the_audited_outcome_follows_it(build, monkeypatch, path, status, outcome):
    client, runtime, _ = build()
    result = {"answer": "no answer", "sources": [], "engine": "unavailable", "status": status, "pipeline_logs": []}
    monkeypatch.setattr(runtime.agentic_router, "run_query", lambda **kwargs: dict(result))
    monkeypatch.setattr(runtime.agentic_router, "run_query_stream",
                        lambda **kwargs: iter([{"type": "final", **result}]))

    response = client.post(path, json={"query": "deductible?", "engine": "simulated"})

    assert response.status_code == 200
    assert [event["outcome"] for event in _chat_events(runtime)] == [outcome]
    assert _chat_count(runtime, outcome) == 1.0


# --------------------------------------------------------------------------- #
# Round 2 of the outside review
# --------------------------------------------------------------------------- #


def test_given_the_enqueue_failure_is_recorded_just_before_the_claim_then_the_delete_does_not_run(
        build, monkeypatch):
    client, runtime, queue = build("async")
    runtime.vector_store.add_document("g.txt", "txt", 4, "text", _Embedder())
    client.post("/api/delete", json={"filename": "g.txt"})
    jobs = runtime.ingestion_job_store
    claim = jobs.claim

    def marked_failed_then_claimed(job_id, tenant_id, *args, **kwargs):
        jobs.fail_if_unclaimed(job_id, tenant_id, "ENQUEUE_FAILED", "queue unreachable", 120)
        return claim(job_id, tenant_id, *args, **kwargs)

    monkeypatch.setattr(jobs, "claim", marked_failed_then_claimed)

    assert _worker_for(runtime, queue).process_message(queue.dequeue()) == DUPLICATE
    assert runtime.vector_store.get_document_content("g.txt") == "text"
    assert (queue.pending_count, queue.in_flight_count, queue.dead_letter_count) == (0, 0, 0)


def test_given_the_job_cannot_be_read_after_the_claim_then_the_delete_waits_for_a_retry(build, monkeypatch):
    client, runtime, queue = build("async")
    runtime.vector_store.add_document("g.txt", "txt", 4, "text", _Embedder())
    client.post("/api/delete", json={"filename": "g.txt"})
    jobs = runtime.ingestion_job_store
    claim = jobs.claim

    def claimed_then_unreadable(*args, **kwargs):
        monkeypatch.setattr(jobs, "get", _queue_down)
        return claim(*args, **kwargs)

    monkeypatch.setattr(jobs, "claim", claimed_then_unreadable)

    assert _worker_for(runtime, queue).process_message(queue.dequeue()) == REJECTED
    assert runtime.vector_store.get_document_content("g.txt") == "text"


def test_given_the_job_cannot_be_read_after_the_claim_then_the_upload_waits_for_a_retry(build, monkeypatch):
    client, runtime, queue = build("async")
    assert _upload(client).status_code == 202
    jobs = runtime.ingestion_job_store
    claim = jobs.claim

    def claimed_then_unreadable(*args, **kwargs):
        monkeypatch.setattr(jobs, "get", _queue_down)
        return claim(*args, **kwargs)

    message = queue.dequeue()
    monkeypatch.setattr(jobs, "claim", claimed_then_unreadable)

    assert _worker_for(runtime, queue).process_message(message) == REJECTED
    assert runtime.vector_store.get_all_documents() == []


def test_given_neither_the_queue_nor_the_job_store_answers_then_the_staged_file_stays(build, monkeypatch):
    client, runtime, queue = build("async")
    send = queue.enqueue

    def accepted_then_failed(payload, **kwargs):
        send(payload, **kwargs)
        raise ConnectionError("no reply from the queue")

    monkeypatch.setattr(queue, "enqueue", accepted_then_failed)
    monkeypatch.setattr(runtime.ingestion_job_store, "fail_if_unclaimed", _queue_down)

    assert _upload(client).status_code == 500
    assert _worker_for(runtime, queue).process_message(queue.dequeue()) == INDEXED


def _refuse(*args, **kwargs):
    raise LegalHoldError("under legal hold")


@pytest.mark.parametrize("action", ["upload", "delete"])
def test_given_a_hold_that_arrives_after_the_first_check_then_the_answer_is_409_and_audited_as_held(
        build, monkeypatch, action):
    client, runtime, _ = build()
    runtime.vector_store.add_document("g.txt", "txt", 4, "text", _Embedder())
    monkeypatch.setattr(runtime.vector_store, "add_document" if action == "upload" else "delete_document", _refuse)

    response = (_upload(client) if action == "upload"
                else client.post("/api/delete", json={"filename": "g.txt"}))

    assert response.status_code == 409 and "legal hold" in response.json()["detail"]
    assert [e["outcome"] for e in runtime._audit_sink.read_events() if e["event"] == action] == ["held"]


@pytest.mark.parametrize("result, status, outcome", [
    (PurgeResult(documents_deleted=1, jobs_deleted=0, held=True), 409, "held"),
    (PurgeResult(documents_deleted=1, jobs_deleted=1, changed=True), 200, "partial"),
])
def test_given_a_purge_that_did_not_empty_the_claim_then_the_audit_says_what_was_deleted(
        build, monkeypatch, result, status, outcome):
    client, runtime, _ = build()
    monkeypatch.setattr("backend.claim_purge.purge_claim", lambda **_kwargs: result)

    response = client.delete("/api/claims/CLM-1")

    assert response.status_code == status
    if status == 200:
        assert response.json()["changed"] is True
    events = [e for e in runtime._audit_sink.read_events() if e["event"] == "claim_purge"]
    assert [(e["outcome"], e["document_count"]) for e in events] == [(outcome, 1)]
