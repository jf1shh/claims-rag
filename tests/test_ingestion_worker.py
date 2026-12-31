"""Ingestion worker tests (Phase 3 async ingestion, milestone 3.1).

Covers the worker's parse -> chunk -> embed -> transactional upsert pipeline,
the retryable-vs-permanent failure classification (embed failures retry with
backoff and dead-letter once the budget is exhausted -- and never leave a
half-indexed document searchable), and idempotent replay of the same message.
All hermetic: in-process queue + local blob store + SQLite store + a
torch-free deterministic fake embedder.
"""

import hashlib
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from backend.blob_store import LocalDocumentBlobStore
from backend.ingestion import IngestionJob, IngestionStatus
from backend.ingestion_worker import (
    DEAD_LETTERED,
    DELETED,
    DUPLICATE,
    INDEXED,
    MALFORMED,
    REJECTED,
    IngestionWorker,
)
from backend.job_store import SqliteJobStore
from backend.queue import InProcessQueue, QueueMessage
from backend.rag_engine import SQLiteVectorStore

LABOR_TEXT = (
    "Regional labor rate schedule 2026. The maximum allowed mechanical labor "
    "rate for Nevada is $110 per hour. Sheet metal repair is capped at $62 "
    "per hour and refinishing at $62 per hour statewide."
)


class _FakeEmbedder:
    """Deterministic, torch-free embedder (mirrors tests/test_store_blob_wiring.py)."""

    def _vec(self, text):
        digest = hashlib.md5((text or "").encode()).digest()
        return [digest[i % len(digest)] / 255.0 for i in range(16)]

    def embed_chunks(self, chunks):
        return [self._vec(c) for c in chunks]

    def embed_query(self, query):
        return self._vec(query)


class _FailingEmbedder:
    """An embedding engine that always fails -- the retryable failure case."""

    def embed_chunks(self, chunks):
        raise RuntimeError("embedding engine down")


class _FlakyEmbedder:
    """Fails the first N embed calls, then succeeds -- the recoverable case."""

    def __init__(self, failures: int = 2):
        self.failures = failures
        self.calls = 0

    def embed_chunks(self, chunks):
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("transient embedding engine failure")
        return _FakeEmbedder().embed_chunks(chunks)


def _job_message(filename: str, blob_key: str, claim_id=None, job_id="job_1", etag="abc123"):
    return {
        "job_id": job_id,
        "tenant_id": "tenant-a",
        "filename": filename,
        "claim_id": claim_id,
        "blob_key": blob_key,
        "etag": etag,
    }


@pytest.fixture
def harness(tmp_path):
    """A fully hermetic worker harness: queue + blob store + SQLite store."""
    queue = InProcessQueue()
    blob = LocalDocumentBlobStore(tmp_path / "blobs")
    store = SQLiteVectorStore(
        db_path=str(tmp_path / "test.db"),
        storage_dir=str(tmp_path / "stored_documents"),
        blob_store=blob,
    )
    return queue, blob, store


def _worker(harness, embedder=None, **kwargs):
    queue, blob, store = harness
    defaults = {"backoff_base_seconds": 0.0, "max_retries": 3}
    defaults.update(kwargs)
    return IngestionWorker(
        queue=queue,
        vector_store=store,
        blob_store=blob,
        embedding_engine_factory=lambda: embedder or _FakeEmbedder(),
        **defaults,
    )


def test_given_blob_when_message_processed_then_document_is_indexed_and_acked(harness):
    queue, blob, store = harness
    blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")
    queue.enqueue(_job_message("labor.txt", "global/labor.txt"))

    assert _worker(harness).process_message(queue.dequeue()) == INDEXED

    docs = store.get_all_documents()
    assert len(docs) == 1
    assert docs[0]["filename"] == "labor.txt"
    assert store.get_document_content("labor.txt") == LABOR_TEXT
    # Successfully processed messages are acked and gone.
    assert queue.pending_count == 0
    assert queue.in_flight_count == 0


def test_given_claim_scoped_blob_when_message_processed_then_document_attaches_to_claim(harness):
    queue, blob, store = harness
    blob.put("claim-9/labor.txt", LABOR_TEXT.encode(), "text/plain")
    queue.enqueue(_job_message("labor.txt", "claim-9/labor.txt", claim_id="claim-9"))

    assert _worker(harness).process_message(queue.dequeue()) == INDEXED

    assert len(store.get_claim_documents("claim-9")) == 1
    assert store.get_all_documents() == []


def test_given_embedding_failure_when_message_processed_then_retried_with_no_half_state(harness):
    queue, blob, store = harness
    blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")
    queue.enqueue(_job_message("labor.txt", "global/labor.txt"))
    worker = _worker(harness, embedder=_FailingEmbedder())

    first = queue.dequeue()
    assert worker.process_message(first) == REJECTED
    # The transaction rolled back: nothing is indexed, nothing is searchable.
    assert store.get_all_documents() == []
    assert store.get_claim_documents("claim-9") == []

    # The message is back in the queue for another attempt (receive_count bumped).
    retried = queue.dequeue()
    assert retried is not None
    assert retried.receive_count == first.receive_count + 1

    # Each failure rejects with backoff until the retry budget is exhausted
    # (max_retries=3 -> three attempts total, the first above), then the message
    # dead-letters. Every attempt rolls back -- no half-state at any point.
    outcomes = [worker.process_message(retried)]
    while True:
        message = queue.dequeue()
        if message is None:
            break
        outcomes.append(worker.process_message(message))
    assert outcomes == [REJECTED, REJECTED, DEAD_LETTERED]
    assert queue.dead_letter_count == 1
    assert store.get_all_documents() == []


def test_given_corrupt_file_when_message_processed_then_dead_lettered_without_retry(harness):
    queue, blob, store = harness
    blob.put("global/broken.pdf", b"%PDF-1.4 this is not a real pdf at all", "application/pdf")
    queue.enqueue(_job_message("broken.pdf", "global/broken.pdf"))

    assert _worker(harness).process_message(queue.dequeue()) == DEAD_LETTERED
    assert queue.dead_letter_count == 1
    assert queue.pending_count == 0
    assert store.get_all_documents() == []


def test_given_empty_document_when_message_processed_then_dead_lettered(harness):
    queue, blob, store = harness
    blob.put("global/blank.txt", b"   \n\t ", "text/plain")
    queue.enqueue(_job_message("blank.txt", "global/blank.txt"))

    assert _worker(harness).process_message(queue.dequeue()) == DEAD_LETTERED
    assert store.get_all_documents() == []


def test_given_unsupported_file_type_when_message_processed_then_dead_lettered(harness):
    queue, blob, store = harness
    blob.put("global/virus.exe", b"MZ\x90\x00", "application/octet-stream")
    queue.enqueue(_job_message("virus.exe", "global/virus.exe"))

    assert _worker(harness).process_message(queue.dequeue()) == DEAD_LETTERED
    assert store.get_all_documents() == []


def test_given_missing_blob_when_message_processed_then_dead_lettered(harness):
    queue, _, store = harness
    queue.enqueue(_job_message("ghost.txt", "global/ghost.txt"))

    assert _worker(harness).process_message(queue.dequeue()) == DEAD_LETTERED
    assert store.get_all_documents() == []


def test_given_malformed_message_when_processed_then_dead_lettered(harness):
    queue, _, store = harness
    queue.enqueue({"job_id": "job_1", "tenant_id": "tenant-a"})  # no filename/blob_key

    assert _worker(harness).process_message(queue.dequeue()) == MALFORMED
    assert queue.dead_letter_count == 1
    assert store.get_all_documents() == []


def test_given_scope_conflict_when_message_processed_then_indexed_and_other_scope_intact(harness):
    queue, blob, store = harness
    # Claim-9 already owns report.txt; identity is (claim_id, filename), so a
    # global event for the same filename indexes a separate document and must
    # not touch claim-9's copy.
    store.add_document("report.txt", "txt", 100, "claim nine report", _FakeEmbedder(), claim_id="claim-9")
    blob.put("global/report.txt", b"global report", "text/plain")
    queue.enqueue(_job_message("report.txt", "global/report.txt"))

    assert _worker(harness).process_message(queue.dequeue()) == INDEXED
    claim_docs = store.get_claim_documents("claim-9")
    assert len(claim_docs) == 1
    assert claim_docs[0]["filename"] == "report.txt"
    assert store.get_document_content("report.txt", "claim-9") == "claim nine report"
    global_docs = store.get_all_documents()
    assert len(global_docs) == 1
    assert global_docs[0]["filename"] == "report.txt"
    assert store.get_document_content("report.txt", None) == "global report"


def test_given_same_message_replayed_then_one_consistent_document_version(harness):
    queue, blob, store = harness
    blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")
    worker = _worker(harness)

    for _ in range(2):
        queue.enqueue(_job_message("labor.txt", "global/labor.txt"))
        assert worker.process_message(queue.dequeue()) == INDEXED

    docs = store.get_all_documents()
    assert len(docs) == 1  # overwrite-in-place, not a duplicate
    assert store.get_document_content("labor.txt") == LABOR_TEXT


def test_given_three_messages_when_run_once_then_all_processed(harness):
    queue, blob, store = harness
    for i in range(3):
        blob.put(f"global/doc{i}.txt", f"document number {i}".encode(), "text/plain")
        queue.enqueue(_job_message(f"doc{i}.txt", f"global/doc{i}.txt"))

    assert _worker(harness).run_once() == 3
    assert len(store.get_all_documents()) == 3
    assert queue.pending_count == 0


def test_given_no_blob_store_then_worker_is_rejected(harness):
    queue, _, store = harness
    with pytest.raises(ValueError):
        IngestionWorker(
            queue=queue,
            vector_store=store,
            blob_store=None,
            embedding_engine_factory=_FakeEmbedder,
        )


# ---------------------------------------------------------------------------
# Phase 3.2/3.3 -- delete messages, etag idempotency, retry drills, metrics
# ---------------------------------------------------------------------------

def _delete_message(filename, job_id="job_del1"):
    return {"job_id": job_id, "action": "delete", "tenant_id": "tenant-a", "filename": filename, "claim_id": None}


def _create_delete_job(job_store, filename, job_id="job_del1", claim_id=None):
    """What the API does before it queues a delete."""
    now = datetime.now(timezone.utc)
    job_store.create(IngestionJob(
        job_id=job_id, tenant_id="tenant-a", document_id="", claim_id=claim_id, filename=filename,
        checksum="", idempotency_key=f"delete:{filename}:{claim_id or ''}",
        status=IngestionStatus.queued, created_at=now, updated_at=now,
    ))


@pytest.mark.parametrize("changes", [
    {"job_id": "job_forged"},
    {"job_id": None},
    {"job_id": 7},
    {"tenant_id": None},
    {"tenant_id": ""},
    {"tenant_id": "tenant-b"},  # the job is another tenant's
    {"filename": "other.txt"},
    {"claim_id": "claim-9"},
])
def test_given_a_delete_message_that_matches_no_job_then_dead_lettered_and_nothing_deleted(harness, tmp_path, changes):
    queue, _, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)
    for filename, claim_id in (("labor.txt", None), ("other.txt", None), ("labor.txt", "claim-9")):
        store.add_document(filename, "txt", 100, LABOR_TEXT, _FakeEmbedder(), claim_id=claim_id)
    _create_delete_job(job_store, "labor.txt")
    deleted = []
    store.delete_document = lambda *a, **k: deleted.append(a) or True

    queue.enqueue({**_delete_message("labor.txt"), **changes})
    assert worker.process_message(queue.dequeue()) == MALFORMED

    assert deleted == []
    assert queue.dead_letter_count == 1
    assert job_store.get("job_del1", "tenant-a").status is IngestionStatus.queued
    with pytest.raises(KeyError):
        job_store.get("job_forged", "tenant-a")  # a queue payload never creates a job


@pytest.mark.parametrize("job_overrides", [
    {"status": IngestionStatus.failed},
    {"status": IngestionStatus.indexed},
    {"document_id": "pending_abc", "checksum": "sha256:deadbeef", "idempotency_key": "checksum:deadbeef:labor.txt:"},
    {"document_id": "pending_abc", "checksum": "sha256:deadbeef", "idempotency_key": "delete:labor.txt:"},
])
def test_given_non_delete_or_terminal_job_when_delete_queued_then_dead_lettered(harness, tmp_path, job_overrides):
    queue, _, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)
    store.add_document("labor.txt", "txt", 100, LABOR_TEXT, _FakeEmbedder())
    now = datetime.now(timezone.utc)
    fields = {
        "job_id": "job_non_del",
        "tenant_id": "tenant-a",
        "document_id": "",
        "claim_id": None,
        "filename": "labor.txt",
        "checksum": "",
        "idempotency_key": "delete:labor.txt:",
        "status": IngestionStatus.queued,
        "created_at": now,
        "updated_at": now,
        **job_overrides,
    }
    job_store.create(IngestionJob(**fields))
    deleted = []
    store.delete_document = lambda *a, **k: deleted.append(a) or True

    queue.enqueue(_delete_message("labor.txt", job_id="job_non_del"))
    assert worker.process_message(queue.dequeue()) == MALFORMED
    assert deleted == []
    assert queue.dead_letter_count == 1


def test_given_job_claim_error_during_delete_then_fails_closed(harness, tmp_path):
    queue, _, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store, max_retries=1)
    store.add_document("labor.txt", "txt", 100, LABOR_TEXT, _FakeEmbedder())
    _create_delete_job(job_store, "labor.txt", job_id="job_del_err")
    deleted = []
    store.delete_document = lambda *a, **k: deleted.append(a) or True
    job_store.claim = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down"))

    queue.enqueue(_delete_message("labor.txt", job_id="job_del_err"))
    outcome = worker.process_message(queue.dequeue())
    assert outcome in (REJECTED, DEAD_LETTERED)
    assert deleted == []
    assert job_store.get("job_del_err", "tenant-a").status is IngestionStatus.queued


def test_given_a_delete_whose_claim_keeps_failing_then_the_dead_lettered_job_is_failed(harness, tmp_path):
    queue, _, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store, max_retries=1)
    store.add_document("labor.txt", "txt", 100, LABOR_TEXT, _FakeEmbedder())
    _create_delete_job(job_store, "labor.txt")
    job_store.claim = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down"))

    queue.enqueue(_delete_message("labor.txt"))
    assert worker.process_message(queue.dequeue()) == REJECTED
    assert job_store.get("job_del1", "tenant-a").status is IngestionStatus.queued  # a retry is coming
    assert worker.process_message(queue.dequeue()) == DEAD_LETTERED

    job = job_store.get("job_del1", "tenant-a")
    assert job.status is IngestionStatus.failed and job.error_code == "RETRIES_EXHAUSTED"


# ---------------------------------------------------------------------------
# S3 put-event dedupe and stopping
# ---------------------------------------------------------------------------

def _s3_put(harness, worker, text, etag, job_id, name="labor.txt"):
    """One object version lands in the bucket and its put-event is processed."""
    queue, blob, _ = harness
    key = f"inbound/global/{name}"
    blob.put(key, text.encode(), "text/plain")
    queue.enqueue(_job_message(name, key, job_id=job_id, etag=etag))
    return worker.process_message(queue.dequeue())


def test_given_an_object_put_back_to_an_earlier_version_then_it_is_reindexed(harness, tmp_path):
    _, _, store = harness
    worker = _worker(harness, job_store=SqliteJobStore(str(tmp_path / "jobs.db")))
    assert _s3_put(harness, worker, LABOR_TEXT, "v1", "job_a") == INDEXED
    assert _s3_put(harness, worker, "Second version of the schedule.", "v2", "job_b") == INDEXED

    assert _s3_put(harness, worker, LABOR_TEXT, "v1", "job_c") == INDEXED

    assert store.get_document_content("labor.txt") == LABOR_TEXT
    # The event for the version that is now current is still a duplicate when delivered again.
    assert _s3_put(harness, worker, LABOR_TEXT, "v1", "job_d") == DUPLICATE


def test_given_an_ingest_that_failed_when_the_object_is_put_again_then_it_is_not_skipped(harness, tmp_path):
    _, _, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    failing = _worker(harness, _FailingEmbedder(), job_store=job_store, max_retries=1)
    assert _s3_put(harness, failing, LABOR_TEXT, "v1", "job_a") == REJECTED
    assert failing.process_message(harness[0].dequeue()) == DEAD_LETTERED

    assert _s3_put(harness, _worker(harness, job_store=job_store), LABOR_TEXT, "v1", "job_b") == INDEXED

    assert len(store.get_all_documents()) == 1


def test_given_another_object_whose_key_extends_this_one_then_it_does_not_hide_the_version(harness, tmp_path):
    worker = _worker(harness, job_store=SqliteJobStore(str(tmp_path / "jobs.db")))
    assert _s3_put(harness, worker, LABOR_TEXT, "v1", "job_a", name="a.txt") == INDEXED
    assert _s3_put(harness, worker, "Another file.", "v9", "job_b", name="a.txt:b.txt") == INDEXED

    assert _s3_put(harness, worker, LABOR_TEXT, "v1", "job_c", name="a.txt") == DUPLICATE


def test_given_a_backlog_when_the_worker_is_stopped_then_it_stops_between_messages(harness):
    queue, blob, _ = harness
    for index in range(3):
        blob.put(f"global/doc{index}.txt", LABOR_TEXT.encode(), "text/plain")
        queue.enqueue(_job_message(f"doc{index}.txt", f"global/doc{index}.txt", job_id=f"job_{index}"))

    class _StopsTheWorker(_FakeEmbedder):
        def embed_chunks(self, chunks):
            worker.stop()
            return super().embed_chunks(chunks)

    worker = _worker(harness, _StopsTheWorker())

    assert worker.run_once() == 1
    assert queue.pending_count == 2


def test_given_delete_message_when_processed_then_document_removed_and_job_deleted(harness, tmp_path):
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)
    store.add_document("labor.txt", "txt", 100, LABOR_TEXT, _FakeEmbedder())

    _create_delete_job(job_store, "labor.txt")
    queue.enqueue(_delete_message("labor.txt"))
    assert worker.process_message(queue.dequeue()) == DELETED

    assert store.get_all_documents() == []
    job = job_store.get("job_del1", "tenant-a")
    assert job.status is IngestionStatus.deleted
    assert job.progress == 100
    assert worker.stats()["deleted"] == 1
    assert worker.stats()["processed"] == 1


def test_given_delete_message_when_processed_then_job_rows_are_scrubbed(harness, tmp_path):
    """M12c-E: the async delete path scrubs filename/checksum/idempotency_key
    on the just-deleted job row too, the worker counterpart to api.py's sync
    scrub after /api/delete."""
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)
    store.add_document("labor.txt", "txt", 100, LABOR_TEXT, _FakeEmbedder())

    _create_delete_job(job_store, "labor.txt")
    queue.enqueue(_delete_message("labor.txt"))
    assert worker.process_message(queue.dequeue()) == DELETED

    job = job_store.get("job_del1", "tenant-a")
    assert job.status is IngestionStatus.deleted
    assert job.filename == "[deleted]"
    assert job.checksum is None
    assert job.idempotency_key is None


def test_given_delete_message_for_missing_document_then_dead_lettered(harness, tmp_path):
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)

    _create_delete_job(job_store, "ghost.txt")
    queue.enqueue(_delete_message("ghost.txt"))
    assert worker.process_message(queue.dequeue()) == DEAD_LETTERED

    job = job_store.get("job_del1", "tenant-a")
    assert job.status is IngestionStatus.failed
    assert job.error_code == "DOCUMENT_NOT_FOUND"
    assert worker.stats()["dead_lettered"] == 1


def test_given_delete_message_with_unsafe_filename_then_dead_lettered(harness, tmp_path):
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)

    _create_delete_job(job_store, ".")
    queue.enqueue(_delete_message("."))
    assert worker.process_message(queue.dequeue()) == DEAD_LETTERED
    job = job_store.get("job_del1", "tenant-a")
    assert job.error_code == "REJECTED_BY_STORE"


def test_given_duplicate_s3_event_then_acked_without_reindexing(harness, tmp_path):
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)
    blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")

    queue.enqueue(_job_message("labor.txt", "global/labor.txt", job_id="job_a", etag="e1"))
    assert worker.process_message(queue.dequeue()) == INDEXED

    # Same object version re-delivered (same etag, new event job_id).
    queue.enqueue(_job_message("labor.txt", "global/labor.txt", job_id="job_b", etag="e1"))
    assert worker.process_message(queue.dequeue()) == DUPLICATE
    assert len(store.get_all_documents()) == 1  # not re-indexed
    with pytest.raises(KeyError):
        job_store.get("job_b", "tenant-a")  # no duplicate job record either
    assert worker.stats()["duplicates"] == 1


def test_given_same_object_with_new_etag_then_reindexed(harness, tmp_path):
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)
    blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")

    queue.enqueue(_job_message("labor.txt", "global/labor.txt", job_id="job_a", etag="e1"))
    assert worker.process_message(queue.dequeue()) == INDEXED
    # Same object, new version: re-index (overwrite-in-place).
    queue.enqueue(_job_message("labor.txt", "global/labor.txt", job_id="job_c", etag="e2"))
    assert worker.process_message(queue.dequeue()) == INDEXED
    assert len(store.get_all_documents()) == 1
    job = job_store.get("job_c", "tenant-a")
    assert job.status is IngestionStatus.indexed


def test_given_transient_embed_failure_then_retry_recovers_and_job_indexed(harness, tmp_path):
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, embedder=_FlakyEmbedder(failures=2), job_store=job_store)
    blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")
    queue.enqueue(_job_message("labor.txt", "global/labor.txt", job_id="job_1", etag="e1"))

    assert worker.process_message(queue.dequeue()) == REJECTED
    assert worker.process_message(queue.dequeue()) == REJECTED
    assert worker.process_message(queue.dequeue()) == INDEXED

    job = job_store.get("job_1", "tenant-a")
    assert job.status is IngestionStatus.indexed
    assert job.retry_count == 2
    assert store.get_document_content("labor.txt") == LABOR_TEXT
    assert worker.stats()["rejected"] == 2
    assert worker.stats()["indexed"] == 1


def test_given_mixed_outcomes_then_stats_reflect_each(harness, tmp_path):
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)
    blob.put("global/good.txt", b"good document text", "text/plain")
    blob.put("global/bad.pdf", b"%PDF-1.4 garbage", "application/pdf")
    queue.enqueue(_job_message("good.txt", "global/good.txt", job_id="job_g"))
    queue.enqueue(_job_message("bad.pdf", "global/bad.pdf", job_id="job_b"))
    _create_delete_job(job_store, "ghost.txt", job_id="job_d")
    queue.enqueue(_delete_message("ghost.txt", job_id="job_d"))

    worker.run_once()
    stats = worker.stats()
    assert stats["processed"] == 3
    assert stats["indexed"] == 1
    assert stats["dead_lettered"] == 2  # corrupt pdf + missing-doc delete
    assert stats["malformed"] == 0
    assert stats["rejected"] == 0


# ---------------------------------------------------------------------------
# M12a -- staging blob cleanup on every final outcome, never on a retry
# ---------------------------------------------------------------------------

def test_given_staging_blob_indexed_then_staging_blob_deleted(harness):
    queue, blob, store = harness
    blob.put("staging/u1/labor.txt", LABOR_TEXT.encode(), "text/plain")
    queue.enqueue(_job_message("labor.txt", "staging/u1/labor.txt"))

    assert _worker(harness).process_message(queue.dequeue()) == INDEXED
    with pytest.raises(FileNotFoundError):
        blob.get("staging/u1/labor.txt")


def test_given_staging_blob_dead_lettered_then_staging_blob_still_deleted(harness):
    queue, blob, store = harness
    blob.put("staging/u2/broken.pdf", b"%PDF-1.4 this is not a real pdf at all", "application/pdf")
    queue.enqueue(_job_message("broken.pdf", "staging/u2/broken.pdf"))

    assert _worker(harness).process_message(queue.dequeue()) == DEAD_LETTERED
    with pytest.raises(FileNotFoundError):
        blob.get("staging/u2/broken.pdf")


def test_given_staging_blob_retryable_failure_then_staging_blob_kept_for_redelivery(harness):
    queue, blob, store = harness
    blob.put("staging/u3/labor.txt", LABOR_TEXT.encode(), "text/plain")
    queue.enqueue(_job_message("labor.txt", "staging/u3/labor.txt"))
    worker = _worker(harness, embedder=_FailingEmbedder())

    assert worker.process_message(queue.dequeue()) == REJECTED
    # Still present: the re-delivered message will need to fetch it again.
    assert blob.get("staging/u3/labor.txt") == LABOR_TEXT.encode()


def test_given_sqs_queue_when_retries_exhausted_then_message_lands_in_dlq(tmp_path):
    """The SQS leg of the DLQ failure drill: a message that exhausts its retry
    budget via visibility-timeout rejects must end up in the dead-letter queue,
    not silently dropped."""
    import boto3
    from moto import mock_aws

    from backend.queue import SQSQueue

    with mock_aws():
        client = boto3.client("sqs", region_name="us-east-1")
        source_url = client.create_queue(QueueName="ingest")["QueueUrl"]
        dlq_url = client.create_queue(QueueName="ingest-dlq")["QueueUrl"]
        queue = SQSQueue(queue_url=source_url, region="us-east-1", dlq_url=dlq_url)
        blob = LocalDocumentBlobStore(tmp_path / "blobs")
        store = SQLiteVectorStore(db_path=str(tmp_path / "test.db"), storage_dir=str(tmp_path / "docs"), blob_store=blob)
        worker = IngestionWorker(
            queue=queue,
            vector_store=store,
            blob_store=blob,
            embedding_engine_factory=_FailingEmbedder,
            max_retries=3,
            backoff_base_seconds=0.0,
        )
        blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")
        queue.enqueue(_job_message("labor.txt", "global/labor.txt"))

        outcomes = []
        for _ in range(5):
            message = queue.dequeue()
            if message is None:
                break
            outcomes.append(worker.process_message(message))
        assert outcomes == [REJECTED, REJECTED, DEAD_LETTERED]

        # Source queue is empty; the message is in the DLQ, not dropped.
        assert queue.dequeue() is None
        dlq_message = client.receive_message(QueueUrl=dlq_url).get("Messages", [None])[0]
        assert dlq_message is not None
        assert '"job_id": "job_1"' in dlq_message["Body"]
        assert store.get_all_documents() == []  # no half-state on the SQS path either


# ---------------------------------------------------------------------------
# M12c-D -- visibility heartbeat
# ---------------------------------------------------------------------------

class _SlowBlobStore(LocalDocumentBlobStore):
    """Adds a fixed delay to every fetch, to hold a message in flight long
    enough for the heartbeat to fire more than once."""

    def __init__(self, path, delay):
        super().__init__(path)
        self._delay = delay

    def get(self, key):
        time.sleep(self._delay)
        return super().get(key)


class _HeartbeatQueue(InProcessQueue):
    """An in-process queue that also exposes a visibility timeout and
    records every extend_visibility call, mirroring SQSQueue's seam."""

    def __init__(self, visibility_timeout):
        super().__init__()
        self.visibility_timeout = visibility_timeout
        self.extend_calls: list[int] = []

    def extend_visibility(self, message, seconds):
        self.extend_calls.append(seconds)


def test_given_slow_processing_then_heartbeat_extends_and_stops_after(tmp_path):
    queue = _HeartbeatQueue(visibility_timeout=30)
    blob = _SlowBlobStore(tmp_path / "blobs", delay=0.3)
    store = SQLiteVectorStore(
        db_path=str(tmp_path / "test.db"), storage_dir=str(tmp_path / "stored_documents"), blob_store=blob
    )
    worker = IngestionWorker(
        queue=queue,
        vector_store=store,
        blob_store=blob,
        embedding_engine_factory=_FakeEmbedder,
        backoff_base_seconds=0.0,
        max_retries=3,
        heartbeat_interval_seconds=0.05,
    )
    blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")
    queue.enqueue(_job_message("labor.txt", "global/labor.txt"))

    assert worker.process_message(queue.dequeue()) == INDEXED
    assert len(queue.extend_calls) >= 2
    assert queue.extend_calls == [30] * len(queue.extend_calls)

    calls_after_processing = len(queue.extend_calls)
    time.sleep(0.2)
    assert len(queue.extend_calls) == calls_after_processing  # stopped, no further extensions


def test_given_exception_during_processing_then_heartbeat_still_stops(tmp_path):
    queue = _HeartbeatQueue(visibility_timeout=30)
    blob = _SlowBlobStore(tmp_path / "blobs", delay=0.3)
    store = SQLiteVectorStore(
        db_path=str(tmp_path / "test.db"), storage_dir=str(tmp_path / "stored_documents"), blob_store=blob
    )
    worker = IngestionWorker(
        queue=queue,
        vector_store=store,
        blob_store=blob,
        embedding_engine_factory=_FailingEmbedder,
        backoff_base_seconds=0.0,
        max_retries=3,
        heartbeat_interval_seconds=0.05,
    )
    blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")
    queue.enqueue(_job_message("labor.txt", "global/labor.txt"))

    assert worker.process_message(queue.dequeue()) == REJECTED
    calls_after_processing = len(queue.extend_calls)
    time.sleep(0.2)
    assert len(queue.extend_calls) == calls_after_processing


def test_given_in_process_queue_then_no_heartbeat_started(harness):
    queue, blob, store = harness
    blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")
    queue.enqueue(_job_message("labor.txt", "global/labor.txt"))
    worker = _worker(harness)
    assert worker._start_heartbeat(queue.dequeue()) is None


# ---------------------------------------------------------------------------
# M12c-D -- claim-by-job-id
# ---------------------------------------------------------------------------

def test_given_message_delivered_to_two_replicas_concurrently_then_indexed_once(harness, tmp_path):
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")

    class _SlowEmbedder:
        def embed_chunks(self, chunks):
            time.sleep(0.15)
            return _FakeEmbedder().embed_chunks(chunks)

    worker_a = _worker(harness, embedder=_SlowEmbedder(), job_store=job_store)
    worker_b = _worker(harness, embedder=_SlowEmbedder(), job_store=job_store)
    payload = _job_message("labor.txt", "global/labor.txt", job_id="job_x")
    msg_a = QueueMessage(message_id="m1", payload=dict(payload))
    msg_b = QueueMessage(message_id="m2", payload=dict(payload))

    outcomes = {}
    barrier = threading.Barrier(2)

    def _run(worker, msg, key):
        barrier.wait()
        outcomes[key] = worker.process_message(msg)

    t1 = threading.Thread(target=_run, args=(worker_a, msg_a, "a"))
    t2 = threading.Thread(target=_run, args=(worker_b, msg_b, "b"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    winner, loser = ("a", "b") if outcomes["a"] == INDEXED else ("b", "a")
    assert outcomes[winner] == INDEXED
    assert outcomes[loser] in (REJECTED, DUPLICATE)  # never failed -- held or already-duplicate
    assert len(store.get_all_documents()) == 1
    job = job_store.get("job_x", "tenant-a")
    assert job.status is IngestionStatus.indexed


def test_given_redelivery_after_success_with_staging_blob_gone_then_acked_duplicate(harness, tmp_path):
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)
    blob.put("staging/u1/labor.txt", LABOR_TEXT.encode(), "text/plain")
    queue.enqueue(_job_message("labor.txt", "staging/u1/labor.txt", job_id="job_y"))

    assert worker.process_message(queue.dequeue()) == INDEXED
    with pytest.raises(FileNotFoundError):
        blob.get("staging/u1/labor.txt")  # cleaned up by the successful run

    # This is the audit's exact scenario: a stale receipt handle causes the
    # same message to be redelivered a third time, after the staging blob is
    # already gone. Must be acked as a duplicate, never marked failed.
    queue.enqueue(_job_message("labor.txt", "staging/u1/labor.txt", job_id="job_y"))
    assert worker.process_message(queue.dequeue()) == DUPLICATE

    job = job_store.get("job_y", "tenant-a")
    assert job.status is IngestionStatus.indexed
    assert job.error_code is None
    assert worker.stats()["duplicates"] == 1


def test_given_job_turns_indexed_during_blob_fetch_then_acked_duplicate_not_failed(harness, tmp_path):
    """Narrower race than the above: the claim succeeds (job not yet
    terminal), but another path indexes the job before this fetch returns --
    the content-is-None branch must re-check and ack as duplicate rather than
    marking an already-successful job failed."""
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)
    queue.enqueue(_job_message("labor.txt", "global/labor.txt", job_id="job_z"))
    message = queue.dequeue()

    def _racy_get(key):
        job_store.update("job_z", "tenant-a", status=IngestionStatus.indexed, document_id="doc_1")
        raise FileNotFoundError(key)

    blob.get = _racy_get

    assert worker.process_message(message) == DUPLICATE
    job = job_store.get("job_z", "tenant-a")
    assert job.status is IngestionStatus.indexed
    assert job.error_code is None


def test_given_stale_claim_when_redelivered_then_reclaimable(harness, tmp_path):
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)
    blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")
    queue.enqueue(_job_message("labor.txt", "global/labor.txt", job_id="job_w"))
    job = worker._ensure_job(queue.dequeue())

    # Simulate a crashed worker's claim, already past its lease.
    stale = datetime.now(timezone.utc) - timedelta(seconds=10_000)
    job_store.claim(job.job_id, job.tenant_id, "crashed-worker-token", lease_seconds=1, now=stale)

    queue.enqueue(_job_message("labor.txt", "global/labor.txt", job_id="job_w"))
    assert worker.process_message(queue.dequeue()) == INDEXED
    assert job_store.get("job_w", "tenant-a").status is IngestionStatus.indexed


def test_given_delete_message_delivered_twice_then_second_acked_duplicate(harness, tmp_path):
    queue, blob, store = harness
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)
    store.add_document("labor.txt", "txt", 100, LABOR_TEXT, _FakeEmbedder())

    _create_delete_job(job_store, "labor.txt", job_id="job_del_dup")
    queue.enqueue(_delete_message("labor.txt", job_id="job_del_dup"))
    assert worker.process_message(queue.dequeue()) == DELETED

    queue.enqueue(_delete_message("labor.txt", job_id="job_del_dup"))
    assert worker.process_message(queue.dequeue()) == DUPLICATE
    assert job_store.get("job_del_dup", "tenant-a").status is IngestionStatus.deleted


# ---------------------------------------------------------------------------
# M12c-E -- job retention sweep from the worker loop
# ---------------------------------------------------------------------------


def test_given_old_terminal_job_when_run_once_then_swept(harness, tmp_path):
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store, tenant_id="tenant-a", job_retention_days=30)
    old = datetime.now(timezone.utc) - timedelta(days=31)
    job_store.create(
        IngestionJob(
            job_id="job_old", tenant_id="tenant-a", document_id="doc_1", claim_id=None,
            filename="old.txt", checksum="sha256:x", status=IngestionStatus.indexed,
            created_at=old, updated_at=old,
        )
    )
    worker.run_once()
    with pytest.raises(KeyError):
        job_store.get("job_old", "tenant-a")


def test_given_sweep_already_run_then_not_run_again_within_the_hour(harness, tmp_path):
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store, tenant_id="tenant-a", job_retention_days=30)
    worker.run_once()
    sweep_count = [0]
    job_store.sweep_terminal = lambda *a, **k: sweep_count.__setitem__(0, sweep_count[0] + 1)
    worker.run_once()
    assert sweep_count[0] == 0


def test_given_no_tenant_or_retention_configured_then_sweep_is_a_noop(harness, tmp_path):
    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    worker = _worker(harness, job_store=job_store)
    worker.run_once()  # must not raise with no tenant_id/job_retention_days


def test_heartbeat_renews_the_job_claim_each_tick():
    # The claim lease must not lapse mid-processing, or a duplicate delivery
    # of the same job could reclaim it and index it concurrently.
    from backend.ingestion_worker import _VisibilityHeartbeat

    queue = _HeartbeatQueue(visibility_timeout=30)
    renewals = []
    message = QueueMessage(message_id="m1", payload={"job_id": "job_1", "tenant_id": "t"}, receipt_handle="r")
    heartbeat = _VisibilityHeartbeat(queue, message, 30, 0.05, renew_claim=lambda: renewals.append(1))
    heartbeat.start()
    time.sleep(0.3)
    heartbeat.stop()
    assert len(renewals) >= 2
    assert len(renewals) == len(queue.extend_calls)


class _UnreachableQueue:
    """Raises from the first N polls: the queue is unreachable, or does not exist yet."""

    def __init__(self, inner, failures: int):
        self._inner = inner
        self.failures = failures
        self.polls = 0

    def dequeue(self):
        self.polls += 1
        if self.polls <= self.failures:
            raise ConnectionError("queue unreachable")
        return self._inner.dequeue()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_given_failed_polls_when_the_queue_comes_back_then_the_worker_is_still_running(harness, caplog):
    """Found by the first Kubernetes run (2026-12-04): the pods started before the queue
    existed, the first poll raised, the polling thread ended, and every upload after that
    stayed `queued` on a replica that still reported ready."""
    queue, blob, store = harness
    blob.put("global/labor.txt", LABOR_TEXT.encode(), "text/plain")
    queue.enqueue(_job_message("labor.txt", "global/labor.txt"))
    flaky = _UnreachableQueue(queue, failures=2)
    worker = _worker((flaky, blob, store), poll_interval_seconds=0.01)

    with caplog.at_level("INFO", logger="backend.ingestion_worker"):
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while worker.stats()["indexed"] < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            worker.stop()

    assert worker.stats()["indexed"] == 1
    assert worker.stats()["poll_failures"] == 2
    assert "poll failed (ConnectionError), attempt 1" in caplog.text
    assert "recovered after 2 failed poll(s)" in caplog.text


def test_given_repeated_failed_polls_then_the_wait_grows_and_is_capped(harness):
    from backend import ingestion_worker

    queue, blob, store = harness
    worker = _worker((_UnreachableQueue(queue, failures=10**6), blob, store), poll_interval_seconds=1.0)
    waits = []

    class _Stop:
        def is_set(self):
            return len(waits) >= 8

        def wait(self, seconds):
            waits.append(seconds)

    worker.run_forever(stop_event=_Stop())

    assert waits[:5] == [2.0, 4.0, 8.0, 16.0, 30.0]
    assert set(waits[5:]) == {ingestion_worker._MAX_POLL_BACKOFF_SECONDS}
    assert worker.stats()["poll_failures"] == 8


@pytest.mark.parametrize("indexed_before, outcome", [(True, DUPLICATE), (False, DEAD_LETTERED)])
def test_given_a_staged_object_gone_from_s3_then_it_is_missing_and_not_retried(tmp_path, indexed_before, outcome):
    """S3 reports a missing object with a ClientError. Read as an outage, it was retried to
    RETRIES_EXHAUSTED instead of failing at once as BLOB_NOT_FOUND."""
    import boto3
    from moto import mock_aws

    from backend.blob_store import S3DocumentBlobStore

    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="docs")
        blob = S3DocumentBlobStore(bucket="docs", tenant_id="tenant-a")
        queue = InProcessQueue()
        store = SQLiteVectorStore(db_path=str(tmp_path / "test.db"), storage_dir=str(tmp_path / "d"), blob_store=blob)
        jobs = SqliteJobStore(tmp_path / "jobs.db")
        worker = _worker((queue, blob, store), job_store=jobs)
        if indexed_before:
            blob.put("staging/u1/labor.txt", LABOR_TEXT.encode(), "text/plain")
            queue.enqueue(_job_message("labor.txt", "staging/u1/labor.txt"))
            assert worker.process_message(queue.dequeue()) == INDEXED
        queue.enqueue(_job_message("labor.txt", "staging/u1/labor.txt"))

        assert worker.process_message(queue.dequeue()) == outcome
        assert jobs.get("job_1", "tenant-a").error_code == (None if indexed_before else "BLOB_NOT_FOUND")
