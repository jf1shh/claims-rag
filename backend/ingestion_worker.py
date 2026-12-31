from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

from backend import metrics as metrics_module
from backend import tracing as tracing_module
from backend.ingestion import IngestionJob, IngestionStatus, delete_dedupe_key
from backend.queue import Queue, QueueMessage
from backend.source_storage import SourceCleanupError

logger = logging.getLogger(__name__)

ALLOWED_FILE_TYPES = {"pdf", "docx", "xlsx", "xls", "txt"}

# Outcomes of processing a single message.
INDEXED = "indexed"  # parsed, embedded, and transactionally upserted; acked
DELETED = "deleted"  # delete message executed; document removed; acked
REJECTED = "rejected"  # retryable failure; message made visible again with backoff
DEAD_LETTERED = "dead_lettered"  # permanent failure or retries exhausted
MALFORMED = "malformed"  # message missing required fields; dropped to DLQ
DUPLICATE = "duplicate"  # idempotent replay of an S3 event; acked without work

_MAX_BACKOFF_SECONDS = 60.0

# What a job span may say about its message. A job id is recorded only in the shape this
# application mints (`job_` and 32 hex digits): a message from elsewhere could carry anything
# in that field, and a span leaves the process.
_JOB_SPAN_NAME = "ingestion.job"
_MINTED_JOB_ID = re.compile(r"^job_[0-9a-f]{32}$")
_JOB_ACTIONS = {"ingest", "delete"}

# Claim lease when the queue has no visibility timeout to double (e.g. the
# in-process loopback never redelivers, so this only matters if a job_store
# is attached without SQS -- unlikely, but a job claimed under this lease
# must still eventually be reclaimable by a crashed worker's replacement).
_DEFAULT_CLAIM_LEASE_SECONDS = 120.0

# M12c-E: the job-retention sweep runs at most this often from inside the
# worker loop, independent of how frequently run_once() itself is polled.
_JOB_SWEEP_INTERVAL_SECONDS = 3600.0


STATS_FIELDS = ("processed", "indexed", "deleted", "rejected", "dead_lettered", "duplicates", "malformed",
                "poll_failures")

# After failed polls the loop waits longer each time, up to this, then keeps trying forever.
_MAX_POLL_BACKOFF_SECONDS = 30.0


def _s3_dedupe_key(blob_key: str, etag: str) -> str:
    """Idempotency key for the S3-event flow: (tenant, s3_key, etag). The
    worker stores it on jobs it creates from events and checks it before
    processing, so a re-delivered put-event for an already-handled object
    version is acked without re-indexing."""
    return f"s3:{blob_key}:{etag}"


class _VisibilityHeartbeat:
    """Keeps a message's visibility timeout extended while a worker thread is
    still processing it, so SQS doesn't redeliver it to a second consumer
    mid-parse (parsing alone can run long past a single visibility window).
    Also renews the job claim each tick: the claim lease (2x the visibility
    timeout) must not lapse mid-processing, or a second delivery of the same
    job (an S3 event duplicate) could reclaim and index it concurrently.
    Runs on a daemon thread; stop() is always called from a finally block."""

    def __init__(self, queue: Queue, message: QueueMessage, visibility_timeout: int, interval_seconds: float,
                 renew_claim: Callable[[], object] | None = None):
        self._queue = queue
        self._renew_claim = renew_claim
        self._message = message
        self._visibility_timeout = visibility_timeout
        self._interval_seconds = interval_seconds
        self._job_id = message.payload.get("job_id")
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="visibility-heartbeat")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join()

    def _run(self) -> None:
        while not self._stop_event.wait(self._interval_seconds):
            try:
                self._queue.extend_visibility(self._message, self._visibility_timeout)
            except Exception:
                logger.warning("visibility extension failed for job %s", self._job_id, exc_info=True)
            if self._renew_claim is None:
                continue
            try:
                self._renew_claim()
            except Exception:
                logger.warning("claim renewal failed for job %s", self._job_id, exc_info=True)


class _BufferedMessage:
    __slots__ = ("lock", "message", "released")

    def __init__(self, message: QueueMessage):
        self.message = message
        self.lock = threading.Lock()
        self.released = False


class _BatchVisibilityKeeper:
    """Keeps the messages of a batch that are still waiting their turn invisible to other
    consumers. Each message has its own lock so releasing one message never blocks on
    another message's network call, and renewal deadlines run from receipt time."""

    def __init__(
        self,
        queue: Queue,
        messages: Mapping[int, QueueMessage],
        visibility_timeout: int,
        interval_seconds: float,
        *,
        started_at: float | None = None,
    ):
        self._queue = queue
        self._slots = {index: _BufferedMessage(message) for index, message in messages.items()}
        self._visibility_timeout = visibility_timeout
        self._interval_seconds = interval_seconds
        self._started_at = time.monotonic() if started_at is None else started_at
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="batch-visibility-keeper")

    def start(self) -> None:
        self._thread.start()

    def release(self, index: int) -> None:
        slot = self._slots.get(index)
        if slot is None:
            return
        with slot.lock:
            slot.released = True

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        next_renew = self._started_at + self._interval_seconds
        while True:
            wait_for = max(0.0, next_renew - time.monotonic())
            if self._stop_event.wait(wait_for):
                return
            sweep_start = time.monotonic()
            for slot in self._slots.values():
                if self._stop_event.is_set():
                    return
                with slot.lock:
                    if slot.released:
                        continue
                    try:
                        self._queue.extend_visibility(slot.message, self._visibility_timeout)
                    except Exception as exc:
                        logger.warning("visibility extension failed for a waiting message (%s)", type(exc).__name__)
            next_renew = sweep_start + self._interval_seconds


class _PollingWorker:
    """The queue-polling loop shared by the one-tenant worker and the dispatcher for several."""

    def __init__(self, queue: Queue, poll_interval_seconds: float):
        self.queue = queue
        self.poll_interval_seconds = poll_interval_seconds
        self._stop_event = threading.Event()
        self._run_stop: threading.Event | None = None  # the event passed to run_forever
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._stats = {field: 0 for field in STATS_FIELDS}

    def process_message(self, message: QueueMessage) -> str:
        raise NotImplementedError

    def _stopping(self) -> bool:
        return self._stop_event.is_set() or (self._run_stop is not None and self._run_stop.is_set())

    def _maybe_sweep_jobs(self) -> None:
        raise NotImplementedError

    def stats(self) -> dict[str, int]:
        """Snapshot of the worker's job-metrics counters (thread-safe)."""
        with self._lock:
            return dict(self._stats)

    # ------------------------------------------------------------------ #
    # Run loops
    # ------------------------------------------------------------------ #

    def run_once(self) -> int:
        """Processes every currently-visible message; returns how many were handled.

        Stops between messages once `stop()` is called or the event passed to
        `run_forever` is set, so a backlog cannot outlast its timeout; the rest
        stay on the queue."""
        self._maybe_sweep_jobs()
        handled = 0
        while not self._stopping():
            message = self.queue.dequeue()
            if message is None:
                break
            self.process_message(message)
            handled += 1
        return handled

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        """Polls the queue until the stop event is set (blocking).

        A poll that raises never ends the loop. The queue or the database can be unreachable
        for a while (a network blip, throttling, a queue that is created after this process
        starts), and this thread is the only thing that ingests on this replica: if it died,
        uploads would sit in `queued` while the replica still reported ready. A message that
        was being handled when the error happened reappears after its visibility timeout.
        """
        stop = stop_event or self._stop_event
        self._run_stop = stop
        failures = 0
        while not self._stopping():  # stop() ends the loop too when the caller passed its own event
            delay = self.poll_interval_seconds
            try:
                self.run_once()
                if failures:
                    logger.info("ingestion worker recovered after %d failed poll(s)", failures)
                failures = 0
            except Exception as exc:  # noqa: BLE001 -- see the docstring: nothing may end this loop
                failures += 1
                with self._lock:
                    self._stats["poll_failures"] += 1
                delay = max(delay, min(_MAX_POLL_BACKOFF_SECONDS, self.poll_interval_seconds * 2 ** min(failures, 10)))
                logger.error("ingestion worker poll failed (%s), attempt %d; retrying in %.0f s",
                             type(exc).__name__, failures, delay, exc_info=failures == 1)
            stop.wait(delay)
        self._run_stop = None

    def start(self) -> None:
        """Starts a background polling thread (useful for local dev)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self.run_forever, kwargs={"stop_event": self._stop_event}, daemon=True, name="ingestion-worker"
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stops the background thread and waits for it to exit."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None


class IngestionWorker(_PollingWorker):
    """Consumes ingestion messages and indexes their documents.

    Pipeline per message: fetch source bytes from the blob store -> parse to
    text -> chunk -> batch-embed -> ``vector_store.add_document`` (a single
    transaction, so a mid-embedding failure rolls back and can never leave a
    partially indexed document searchable -- the "no half-state" guarantee).
    The embed/upsert step is the incremental one: only the one document's rows
    change, never a full-corpus rebuild (the Postgres backend's HNSW index
    makes the next search incremental too).

    When a ``job_store`` is attached, the worker keeps the job record truthful
    as it goes (queued -> parsing -> embedding -> indexed/failed, retry_count
    bumped on each rejected attempt) -- this is what GET /api/jobs/{id} reads.
    A missing record is created from the message (the S3-event-driven flow has
    no pre-created job); job-store failures are logged and never abort message
    processing, because the document index is the source of truth, not the
    job record.

    Failures are classified so retries are meaningful:

    * Permanent (dead-letter immediately, no retry): missing blob, unsupported
      file type, corrupt/unparseable file, empty document, or a ``ValueError``
      from the store (safe-filename rejection, per-scope overwrite conflict,
      embedding-dimension mismatch).
    * Retryable (reject with exponential backoff until ``max_retries``, then
      dead-letter): any other failure inside the store, e.g. the embedding
      engine failing or a transient database error.

    The embedding engine is injected as a *factory* so importing this module
    never pulls in torch/sentence-transformers (lazy-ML-imports constraint).
    """

    def __init__(
        self,
        queue: Queue,
        vector_store: Any,
        blob_store: Any,
        embedding_engine_factory: Callable[[], Any],
        *,
        max_retries: int = 5,
        backoff_base_seconds: float = 2.0,
        poll_interval_seconds: float = 1.0,
        job_store: Any | None = None,
        max_upload_bytes: int = 25 * 1024 * 1024,
        max_document_chars: int = 2_000_000,
        parse_timeout_seconds: int = 120,
        ocr_fallback_mode: str = "off",
        ocr_fallback_python: Any | None = None,
        ocr_fallback_timeout_seconds: int = 120,
        heartbeat_interval_seconds: float | None = None,
        tenant_id: str | None = None,
        job_retention_days: int | None = None,
    ):
        if blob_store is None:
            raise ValueError("IngestionWorker requires a blob store (filesystem or S3 adapter)")
        if max_retries < 1:
            raise ValueError("max_retries must be at least 1")
        self.parse_timeout_seconds = parse_timeout_seconds
        self.max_upload_bytes = max_upload_bytes
        self.max_document_chars = max_document_chars
        self.ocr_fallback_mode = ocr_fallback_mode
        self.ocr_fallback_python = ocr_fallback_python
        self.ocr_fallback_timeout_seconds = ocr_fallback_timeout_seconds
        super().__init__(queue, poll_interval_seconds)
        self.vector_store = vector_store
        self.blob_store = blob_store
        self._embedding_engine_factory = embedding_engine_factory
        self.job_store = job_store
        self.max_retries = max_retries
        self.backoff_base_seconds = backoff_base_seconds
        self._heartbeat_interval_seconds = heartbeat_interval_seconds
        self._tenant_id = tenant_id
        self._job_retention_days = job_retention_days
        self._last_job_sweep_monotonic: float | None = None
        # Stable for this instance's lifetime -- used as the job-claim token
        # so this worker's own sequential retries of a message always renew
        # its own claim, while a different worker's claim is a different
        # token and must wait out the lease.
        self._worker_id = uuid.uuid4().hex
        self._metrics: Any | None = None
        self._tracing: Any | None = None

    def instrument(self, *, metrics: Any | None = None, tracing: Any | None = None) -> None:
        """Gives the worker the app's `Metrics` and `Tracing` objects.

        A request gets these bound by the HTTP middleware. The worker's thread is not a
        request, so until this is called its steps are neither timed nor traced. With them,
        every message is one `ingestion.job` span (joined to the trace of the request that
        queued it, when that request was traced) and the fetch, parse, index and delete steps
        are timed as `ingest_*` stages and traced as its children."""
        self._metrics = metrics
        self._tracing = tracing

    # ------------------------------------------------------------------ #
    # Processing
    # ------------------------------------------------------------------ #

    def process_message(self, message: QueueMessage) -> str:
        """Processes one message; returns its outcome string and tallies it."""
        payload = message.payload if isinstance(message.payload, dict) else {}
        tracing = self._tracing
        metrics_token = metrics_module.bind(self._metrics)
        tracing_token = tracing_module.bind(tracing)
        span = tracing.start_job(_JOB_SPAN_NAME, payload.get("traceparent")) if tracing is not None else None
        heartbeat = None
        outcome, error_type = "error", None
        try:
            heartbeat = self._start_heartbeat(message)
            outcome = self._handle(message)
        except BaseException as exc:
            error_type = type(exc).__name__
            raise
        finally:
            if heartbeat is not None:
                heartbeat.stop()
            if span is not None:
                action = payload.get("action", "ingest")
                attributes = {"claimsrag.job.action": action if isinstance(action, str) and action in _JOB_ACTIONS else "other"}
                job_id = payload.get("job_id")
                if isinstance(job_id, str) and _MINTED_JOB_ID.match(job_id):
                    attributes["claimsrag.job.id"] = job_id
                tracing.end_job(span, outcome=outcome, attributes=attributes, error_type=error_type)
            tracing_module.unbind(tracing_token)
            metrics_module.unbind(metrics_token)
        with self._lock:
            self._stats["processed"] += 1
            field = {
                INDEXED: "indexed",
                DELETED: "deleted",
                REJECTED: "rejected",
                DEAD_LETTERED: "dead_lettered",
                DUPLICATE: "duplicates",
                MALFORMED: "malformed",
            }[outcome]
            self._stats[field] += 1
        return outcome

    def _start_heartbeat(self, message: QueueMessage) -> _VisibilityHeartbeat | None:
        """No heartbeat when the queue has no visibility timeout (in-process
        loopback, or a third-party queue that doesn't expose one)."""
        visibility_timeout = getattr(self.queue, "visibility_timeout", None)
        if not visibility_timeout:
            return None
        interval = self._heartbeat_interval_seconds
        if interval is None:
            interval = visibility_timeout / 2
        heartbeat = _VisibilityHeartbeat(
            self.queue, message, visibility_timeout, interval, renew_claim=self._claim_renewer(message)
        )
        heartbeat.start()
        return heartbeat

    def _claim_renewer(self, message: QueueMessage) -> Callable[[], object] | None:
        """Re-claims with this worker's own token. claim() is a CAS: it only
        refreshes a claim this worker holds (or a lapsed one) and never takes a
        live claim from another worker or reopens a finished job."""
        job_id = message.payload.get("job_id")
        tenant_id = message.payload.get("tenant_id")
        if self.job_store is None or not job_id or not tenant_id:
            return None
        return lambda: self.job_store.claim(job_id, tenant_id, self._worker_id, self._claim_lease_seconds())

    def _claim_lease_seconds(self) -> float:
        visibility_timeout = getattr(self.queue, "visibility_timeout", None)
        if visibility_timeout:
            return float(visibility_timeout) * 2
        return _DEFAULT_CLAIM_LEASE_SECONDS

    def _claim_job(self, job: IngestionJob | None, *, fail_closed: bool = False) -> str | None:
        """Atomically claims ``job`` before doing its work; returns the claim
        outcome ("claimed" / "duplicate" / "held"), or None when there is no
        job to claim against (no job_store attached, or a legacy payload with
        no job_id -- ``_ensure_job`` already returns None for those)."""
        if job is None or self.job_store is None:
            return None
        try:
            return self.job_store.claim(job.job_id, job.tenant_id, self._worker_id, self._claim_lease_seconds())
        except Exception:
            if fail_closed:
                raise
            logger.warning("job claim failed for %s; continuing without a claim", job.job_id, exc_info=True)
            return None

    def _handle(self, message: QueueMessage) -> str:
        payload = message.payload
        if self._tenant_id is not None and payload.get("tenant_id") not in (None, self._tenant_id):
            # Two deployments pointed at one queue. This worker's store is another tenant's:
            # carrying the message out would delete or index a document in the wrong corpus.
            logger.error("queued message belongs to another tenant; dead-lettered")
            self.queue.dead_letter(message)
            return MALFORMED
        action = payload.get("action", "ingest")
        if action == "delete":
            return self._process_delete(message)

        blob_key = payload.get("blob_key")
        filename = payload.get("filename")
        claim_id = payload.get("claim_id")
        if not blob_key or not filename:
            self.queue.dead_letter(message)
            return MALFORMED

        if self._is_duplicate_event(payload):
            logger.info("duplicate S3 event for job %s; acking", payload.get("job_id"))
            self.queue.ack(message)
            return DUPLICATE

        job = self._ensure_job(message)
        claim_outcome = self._claim_job(job)
        if claim_outcome == "duplicate":
            logger.info("job %s already succeeded; acking as duplicate", job.job_id)
            self.queue.ack(message)
            return DUPLICATE
        if claim_outcome == "held":
            logger.info("job %s claim held by another worker; rejecting", job.job_id)
            self.queue.reject(message, backoff_seconds=self._claim_lease_seconds())
            return REJECTED
        try:
            # Once the job is claimed this read settles it, so one that fails is retried: indexing on
            # it could publish an upload whose sender was told it failed.
            refused = self._marked_not_queued(job) if claim_outcome == "claimed" else self._never_queued(job)
        except Exception as exc:
            outcome = self._retry_or_dead_letter(message, filename, exc, job)
            self._cleanup_staging(blob_key, outcome)
            return outcome
        if refused:
            logger.info("job %s was reported as not queued; acking", job.job_id)
            self.queue.ack(message)
            self._cleanup_staging(blob_key, DEAD_LETTERED)  # final: the staged copy goes too
            return DUPLICATE

        try:
            with metrics_module.stage("ingest_fetch"):
                content = self._fetch_blob(message, blob_key)
        except Exception as exc:
            outcome = self._retry_or_dead_letter(message, filename, exc, job)
            self._cleanup_staging(blob_key, outcome)
            return outcome
        if content is None:
            if self._already_succeeded(job):
                logger.info("blob missing for already-succeeded job %s; acking as duplicate", job.job_id)
                self.queue.ack(message)
                return DUPLICATE
            self._mark_failed(job, "BLOB_NOT_FOUND", "source document not found in object storage")
            self.queue.dead_letter(message)
            self._cleanup_staging(blob_key, DEAD_LETTERED)
            return DEAD_LETTERED

        import hashlib
        checksum = payload.get("checksum")
        if checksum and checksum != "sha256:" + hashlib.sha256(content).hexdigest():
            self._mark_failed(job, "CHECKSUM_MISMATCH", "staged document does not match submitted bytes")
            self.queue.dead_letter(message)
            self._cleanup_staging(blob_key, DEAD_LETTERED)
            return DEAD_LETTERED
        outcome = self._index(message, filename, claim_id, content, job)
        if outcome == INDEXED:
            self.queue.ack(message)
        self._cleanup_staging(blob_key, outcome)
        return outcome

    def _already_succeeded(self, job: IngestionJob | None) -> bool:
        """Re-reads the job record to check for a terminal-success status --
        used when the staging blob is already gone, which is exactly what a
        third delivery of an already-indexed job looks like (the original
        indexing deleted it)."""
        if job is None or self.job_store is None:
            return False
        try:
            current = self.job_store.get(job.job_id, job.tenant_id)
        except Exception:
            return False
        return current.status in (IngestionStatus.indexed, IngestionStatus.deleted)

    def _never_queued(self, job: IngestionJob | None) -> bool:
        """True when the API marked the job failed because enqueueing raised, although
        the queue had taken the message. The caller was told it failed, so the message
        is dropped. Read again: the mark can arrive after `job` was loaded."""
        if job is None or self.job_store is None:
            return False
        try:
            return self._marked_not_queued(job)
        except Exception:
            return False

    def _marked_not_queued(self, job: IngestionJob) -> bool:
        current = self.job_store.get(job.job_id, job.tenant_id)
        return current.status is IngestionStatus.failed and current.error_code == "ENQUEUE_FAILED"

    def _cleanup_staging(self, blob_key: str, outcome: str) -> None:
        """Deletes the async-upload staging blob (`staging/<uuid>/<filename>`,
        written by the API's upload endpoint) on every final outcome -- indexed
        or dead-lettered -- but never on a retryable rejection, since the
        message will be redelivered and still needs the blob. A missing blob
        is not an error (both blob-store adapters no-op on it already)."""
        if outcome not in (INDEXED, DEAD_LETTERED):
            return
        if not blob_key.startswith("staging/"):
            return
        try:
            self.blob_store.delete(blob_key)
        except Exception as exc:
            logger.warning("staging cleanup failed (%s); operator cleanup required", type(exc).__name__)

    def _process_delete(self, message: QueueMessage) -> str:
        """Executes a delete message: removes the document and marks its job
        'deleted'. A missing document is permanent (dead-letter + failed job,
        mirroring the sync endpoint's 404); store ValueError rejections
        (unsafe filenames) are permanent too; anything else retries.

        With a job store, the message must match a job that already exists. The
        API creates one before it queues a delete, and nothing else queues
        deletes, so a payload is never enough to create one here."""
        payload = message.payload
        filename = payload.get("filename")
        claim_id = payload.get("claim_id")
        if not filename:
            self.queue.dead_letter(message)
            return MALFORMED
        job = None
        if self.job_store is not None:
            job_id = payload.get("job_id")
            tenant_id = payload.get("tenant_id")
            if not all(isinstance(value, str) and value for value in (job_id, tenant_id)):
                logger.error("delete message without a job id and tenant id; dead-lettered")
                self.queue.dead_letter(message)
                return MALFORMED
            try:
                job = self.job_store.get(job_id, tenant_id)
            except (KeyError, PermissionError):  # PermissionError: the job is another tenant's
                logger.error("delete message names no job of its tenant; dead-lettered")
                self.queue.dead_letter(message)
                return MALFORMED
            # A finished delete has its row scrubbed, so its filename no longer matches.
            if job.status is IngestionStatus.deleted:
                logger.info("delete job %s already succeeded; acking as duplicate", job.job_id)
                self.queue.ack(message)
                return DUPLICATE
            if self._never_queued(job):
                logger.info("delete job %s was reported as not queued; acking", job.job_id)
                self.queue.ack(message)
                return DUPLICATE
            expected_key = delete_dedupe_key(filename, claim_id, payload.get("storage_key"))
            if (
                job.status is not IngestionStatus.queued
                or job.filename != filename
                or job.claim_id != claim_id
                or job.document_id != ""
                or job.checksum != ""
                or job.idempotency_key != expected_key
            ):
                logger.error("delete message does not match an authorized queued delete job %s; dead-lettered", job.job_id)
                self.queue.dead_letter(message)
                return MALFORMED
        try:
            claim_outcome = self._claim_job(job, fail_closed=True)
            # The mark cannot arrive once the job is claimed, so this read settles it. Deleting on a
            # read that failed could remove a file uploaded since, so that is retried instead.
            refused = claim_outcome == "claimed" and self._marked_not_queued(job)
        except Exception as exc:
            # Never mutate an unclaimed job row while a retry is coming; another worker may hold it.
            outcome = self._retry_or_dead_letter(message, filename, exc, None)
            if outcome == DEAD_LETTERED:
                self._fail_abandoned_delete(job)
            return outcome
        if claim_outcome == "duplicate":
            logger.info("delete job %s already succeeded; acking as duplicate", job.job_id)
            self.queue.ack(message)
            return DUPLICATE
        if claim_outcome == "held":
            logger.info("delete job %s claim held by another worker; rejecting", job.job_id)
            self.queue.reject(message, backoff_seconds=self._claim_lease_seconds())
            return REJECTED
        if refused:
            logger.info("delete job %s was reported as not queued; acking", job.job_id)
            self.queue.ack(message)
            return DUPLICATE
        try:
            with metrics_module.stage("ingest_delete"):
                # Without a key (a message queued before 2026-12-30) the document is deleted by name.
                version = {"only_key": payload["storage_key"]} if payload.get("storage_key") else {}
                deleted = self.vector_store.delete_document(filename, claim_id=claim_id, **version)
        except SourceCleanupError as exc:
            # The row is gone. A retry would delete whatever is uploaded under this name meanwhile.
            logger.error("delete job %s removed the document but not its source file (%s); operator cleanup required",
                         job.job_id if job else None, type(exc).__name__)
            deleted = True
        except ValueError as exc:
            self._mark_failed(job, "REJECTED_BY_STORE", str(exc))
            self.queue.dead_letter(message)
            return DEAD_LETTERED
        except Exception as exc:
            return self._retry_or_dead_letter(message, filename, exc, job)
        if not deleted:
            self._mark_failed(job, "DOCUMENT_NOT_FOUND",
                              "document not found, or replaced since the delete was requested")
            self.queue.dead_letter(message)
            return DEAD_LETTERED
        self._set_job(job, status=IngestionStatus.deleted, progress=100)
        self._scrub_job_rows(job, filename, claim_id)
        self.queue.ack(message)
        logger.info("deleted document for job %s", payload.get("job_id"))
        return DELETED

    def _fail_abandoned_delete(self, job: IngestionJob | None) -> None:
        """Marks a dead-lettered delete job failed. No message is left for it, so
        a ``queued`` row would answer every new delete request and block claim
        purge. A row another worker holds or has finished is left alone."""
        if job is None or self.job_store is None:
            return
        try:
            self.job_store.fail_if_unclaimed(
                job.job_id, job.tenant_id, "RETRIES_EXHAUSTED", "document deletion failed after repeated attempts",
                self._claim_lease_seconds(), claim_token=self._worker_id)
        except Exception:
            logger.warning("job update failed for %s; continuing", job.job_id, exc_info=True)

    def _is_duplicate_event(self, payload: dict[str, Any]) -> bool:
        """True when this is another put-event for the object version the worker
        already has: the newest job for the blob key has a different job_id and
        the same etag, and is in flight, or indexed and its document is still the
        one in the store. A version that was replaced since (v1, v2, v1 again, or
        an upload through the API), was deleted, or failed is ingested again."""
        if self.job_store is None:
            return False
        etag = payload.get("etag")
        blob_key = payload.get("blob_key")
        tenant_id = payload.get("tenant_id")
        job_id = payload.get("job_id")
        if not etag or not blob_key or not tenant_id or not job_id:
            return False
        latest = self.job_store.find_latest_by_dedupe_prefix(tenant_id, _s3_dedupe_key(blob_key, ""))
        if latest is None or latest.job_id == job_id or latest.idempotency_key != _s3_dedupe_key(blob_key, etag):
            return False
        if latest.status is not IngestionStatus.indexed:
            return latest.status in (IngestionStatus.queued, IngestionStatus.parsing, IngestionStatus.embedding)
        current = self.vector_store.get_document_metadata(payload.get("filename"), payload.get("claim_id"))
        return current is not None and current["document_id"] == latest.document_id

    def _ensure_job(self, message: QueueMessage) -> IngestionJob | None:
        """Loads the job record for a message, creating it from the payload if
        it does not exist yet (S3-event-driven messages arrive without one)."""
        if self.job_store is None:
            return None
        job_id = message.payload.get("job_id")
        tenant_id = message.payload.get("tenant_id")
        if not job_id or not tenant_id:
            return None
        try:
            return self.job_store.get(job_id, tenant_id)
        except KeyError:
            pass
        now = datetime.now(timezone.utc)
        job = IngestionJob(
            job_id=job_id,
            tenant_id=tenant_id,
            document_id=f"pending_{uuid.uuid4().hex}",
            claim_id=message.payload.get("claim_id"),
            filename=message.payload["filename"],
            checksum=message.payload.get("etag") or "",
            # Jobs created from S3 events carry the (tenant, s3_key, etag)
            # idempotency key so re-delivered events dedupe.
            idempotency_key=(
                _s3_dedupe_key(message.payload["blob_key"], message.payload["etag"])
                if message.payload.get("etag") and message.payload.get("blob_key")
                else None
            ),
            status=IngestionStatus.queued,
            created_at=now,
            updated_at=now,
        )
        try:
            return self.job_store.create(job)
        except Exception:
            logger.warning("could not create job record for %s; continuing without job tracking", job_id, exc_info=True)
            return None

    def _fetch_blob(self, message: QueueMessage, blob_key: str) -> bytes | None:
        """Fetches source bytes; returns None when the object is missing.
        The caller decides whether that's a permanent failure or an
        already-succeeded job whose staging blob is gone (``content is
        None`` in ``_handle``) -- dead-lettering here, before that check,
        would send an already-indexed job's redelivery to the DLQ."""
        try:
            return self.blob_store.get(blob_key)
        except FileNotFoundError as exc:
            logger.warning("blob fetch failed for job %s (%s)", message.payload.get("job_id"), type(exc).__name__)
            return None

    def _index(
        self,
        message: QueueMessage,
        filename: str,
        claim_id: str | None,
        content: bytes,
        job: IngestionJob | None,
    ) -> str:
        file_ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if file_ext not in ALLOWED_FILE_TYPES:
            self._mark_failed(job, "UNSUPPORTED_FILE_TYPE", "unsupported file type")
            self.queue.dead_letter(message)
            logger.warning("unsupported file type %r for job %s; dead-lettered", file_ext, message.payload.get("job_id"))
            return DEAD_LETTERED

        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=f".{file_ext}") as tmp:
                tmp.write(content)
                tmp_path = tmp.name

            self._set_job(job, status=IngestionStatus.parsing, progress=25)

            try:
                from backend.document_limits import parse_bounded
                with metrics_module.stage("ingest_parse"):
                    text = parse_bounded(tmp_path, file_ext, self.max_upload_bytes, self.max_document_chars, self.parse_timeout_seconds,
                                          ocr_fallback_mode=self.ocr_fallback_mode, ocr_fallback_python=self.ocr_fallback_python, ocr_fallback_timeout=self.ocr_fallback_timeout_seconds)
            except Exception:
                # Corrupt/truncated/password-protected files fail deep inside the
                # parser. That is a client error (the bytes are unreadable), so
                # retrying will never succeed -- dead-letter immediately.
                self._mark_failed(job, "CORRUPT_FILE", "could not read the file -- it may be corrupt, truncated, or password-protected")
                self.queue.dead_letter(message)
                logger.warning("unparseable file for job %s; dead-lettered", message.payload.get("job_id"))
                return DEAD_LETTERED

            if not text.strip():
                self._mark_failed(job, "EMPTY_DOCUMENT", "document is empty or unreadable")
                self.queue.dead_letter(message)
                logger.warning("empty document for job %s; dead-lettered", message.payload.get("job_id"))
                return DEAD_LETTERED

            self._set_job(job, status=IngestionStatus.embedding, progress=75)

            try:
                # Chunking, embedding and the transactional write, as one step.
                with metrics_module.stage("ingest_index"):
                    doc_id, _ = self.vector_store.add_document(
                        filename=filename,
                        file_type=file_ext,
                        file_size=len(content),
                        text=text,
                        embedding_engine=self._embedding_engine_factory(),
                        claim_id=claim_id,
                        file_path=tmp_path,
                    )
            except ValueError as exc:
                # Client-controllable rejections (safe_filename, per-scope
                # overwrite conflict, embedding-dimension mismatch) are
                # permanent -- retrying cannot change the outcome.
                self._mark_failed(job, "REJECTED_BY_STORE", str(exc))
                self.queue.dead_letter(message)
                logger.warning("permanent store rejection for job %s (%s)", message.payload.get("job_id"), type(exc).__name__)
                return DEAD_LETTERED
            except Exception as exc:
                # Embedding-engine failure or a transient store error: the
                # transaction was rolled back (no half-state), so retrying the
                # same message is safe. Reject with exponential backoff until
                # the retry budget is exhausted, then dead-letter.
                return self._retry_or_dead_letter(message, filename, exc, job)

            self._set_job(job, status=IngestionStatus.indexed, progress=100, document_id=str(doc_id))
            logger.info("indexed document for job %s", message.payload.get("job_id"))
            return INDEXED
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def _retry_or_dead_letter(
        self, message: QueueMessage, filename: str, exc: Exception, job: IngestionJob | None
    ) -> str:
        if message.receive_count >= self.max_retries:
            self._mark_failed(job, "RETRIES_EXHAUSTED", "document indexing failed after repeated attempts")
            logger.warning("retries exhausted for job %s; dead-lettered (%s)", message.payload.get("job_id"), type(exc).__name__)
            self.queue.dead_letter(message)
            return DEAD_LETTERED
        self._set_job(
            job,
            status=IngestionStatus.queued,
            progress=0,
            retry_count=(job.retry_count + 1) if job is not None else 0,
        )
        backoff = min(self.backoff_base_seconds * (2 ** max(0, message.receive_count - 1)), _MAX_BACKOFF_SECONDS)
        logger.warning(
            "retryable failure for job %s (attempt %d): %s",
            message.payload.get("job_id"),
            message.receive_count,
            type(exc).__name__,
        )
        self.queue.reject(message, backoff_seconds=backoff)
        return REJECTED

    # ------------------------------------------------------------------ #
    # Job-record bookkeeping (observability, never load-bearing)
    # ------------------------------------------------------------------ #

    def _set_job(self, job: IngestionJob | None, **fields: Any) -> None:
        if job is None or self.job_store is None:
            return
        try:
            self.job_store.update(job.job_id, job.tenant_id, **fields)
        except Exception:
            logger.warning("job update failed for %s; continuing", job.job_id, exc_info=True)

    def _mark_failed(self, job: IngestionJob | None, error_code: str, error_message: str) -> None:
        self._set_job(
            job,
            status=IngestionStatus.failed,
            progress=0,
            error_code=error_code,
            error_message=error_message,
        )

    def _scrub_job_rows(self, job: IngestionJob | None, filename: str, claim_id: str | None) -> None:
        """Scrubs job-store rows for a just-deleted document (M12c-E), the
        async-delete counterpart to api.py's sync-path scrub. Never raises:
        a scrub failure must not turn an already-committed deletion into a
        worker error."""
        if self.job_store is None or job is None:
            return
        try:
            self.job_store.scrub_document(job.tenant_id, claim_id, filename)
        except Exception:
            logger.warning("job scrub failed for deleted document; continuing", exc_info=True)

    def _maybe_sweep_jobs(self) -> None:
        """Expires terminal job rows older than JOB_RETENTION_DAYS, at most
        once per _JOB_SWEEP_INTERVAL_SECONDS (M12c-E). No-op without a job
        store, tenant id, or retention setting."""
        if self.job_store is None or self._tenant_id is None or self._job_retention_days is None:
            return
        now = time.monotonic()
        if (
            self._last_job_sweep_monotonic is not None
            and now - self._last_job_sweep_monotonic < _JOB_SWEEP_INTERVAL_SECONDS
        ):
            return
        self._last_job_sweep_monotonic = now
        try:
            cutoff = datetime.now(timezone.utc) - timedelta(days=self._job_retention_days)
            self.job_store.sweep_terminal(self._tenant_id, cutoff)
        except Exception:
            logger.warning("job retention sweep failed; continuing", exc_info=True)


class TenantIngestionWorker(_PollingWorker):
    """One polling loop for a deployment that serves several tenants (`TENANTS_FILE`).

    Every tenant has its own `IngestionWorker`, built on that tenant's document store, object
    prefix and job records. This class only reads the queues and hands each message to the worker
    of the tenant it names, so no processing code ever holds two tenants' stores.

    A message that names no tenant, or one this deployment does not serve, is dead-lettered.
    There is no default tenant to fall back to: guessing would file one tenant's document, or
    carry out its delete, in another's corpus.

    Scheduling is round-robin by tenant. A shared queue is read `fair_batch_size` messages at a
    time and each batch is reordered so tenants take turns. A queue with one tenant of its own
    is read one message per turn.
    """

    def __init__(
        self,
        queue: Queue,
        workers: Mapping[str, IngestionWorker],
        poll_interval_seconds: float = 1.0,
        *,
        fair_batch_size: int = 10,
        heartbeat_interval_seconds: float | None = None,
    ):
        if not 1 <= fair_batch_size <= 10:
            raise ValueError("fair_batch_size must be between 1 and 10")
        super().__init__(queue, poll_interval_seconds)
        self._workers = dict(workers)
        self._fair_batch_size = fair_batch_size
        self._heartbeat_interval_seconds = heartbeat_interval_seconds
        # Kept across batches and polls: whoever was served last goes to the back.
        self._turn_order: deque[str] = deque(self._workers.keys())
        owners: dict[int, tuple[Queue, list[str]]] = {}
        for tenant_id, worker in self._workers.items():
            owners.setdefault(id(worker.queue), (worker.queue, []))[1].append(tenant_id)
        self._dedicated_queues: dict[str, Queue] = {
            tenants[0]: owned for owned, tenants in owners.values() if len(tenants) == 1
        }
        self._shared_queues: list[Queue] = [owned for owned, tenants in owners.values() if len(tenants) > 1]
        if id(self.queue) not in owners:
            self._shared_queues.append(self.queue)
        self._metrics: Any | None = None
        self._tracing: Any | None = None

    def instrument(self, *, metrics: Any | None = None, tracing: Any | None = None) -> None:
        self._metrics = metrics
        self._tracing = tracing
        for worker in self._workers.values():
            worker.instrument(metrics=metrics, tracing=tracing)

    def process_message(
        self,
        message: QueueMessage,
        *,
        source_queue: Queue | None = None,
        expected_tenant_id: str | None = None,
    ) -> str:
        queue = source_queue if source_queue is not None else self.queue
        payload = message.payload if isinstance(message.payload, dict) else {}
        tenant_id = payload.get("tenant_id")
        worker = self._workers.get(tenant_id) if isinstance(tenant_id, str) else None
        if (
            worker is not None
            and (expected_tenant_id is None or tenant_id == expected_tenant_id)
            # A message read from one queue is never acked or rejected on another.
            and worker.queue is queue
        ):
            return worker.process_message(message)
        logger.error("queued message names no tenant served by its queue; dead-lettered")
        tracing = self._tracing
        span = tracing.start_job(_JOB_SPAN_NAME, payload.get("traceparent")) if tracing is not None else None
        outcome, error_type = "error", None
        try:
            queue.dead_letter(message)
            outcome = MALFORMED
        except BaseException as exc:
            error_type = type(exc).__name__
            raise
        finally:
            if span is not None:
                action = payload.get("action", "ingest")
                attributes = {"claimsrag.job.action": action if isinstance(action, str) and action in _JOB_ACTIONS else "other"}
                job_id = payload.get("job_id")
                if isinstance(job_id, str) and _MINTED_JOB_ID.match(job_id):
                    attributes["claimsrag.job.id"] = job_id
                tracing.end_job(span, outcome=outcome, attributes=attributes, error_type=error_type)
        with self._lock:
            self._stats["processed"] += 1
            self._stats["malformed"] += 1
        return MALFORMED

    def run_once(self) -> int:
        """Processes every currently-visible message, tenants taking turns."""
        self._maybe_sweep_jobs()
        handled = 0
        total_queues = len(self._dedicated_queues) + len(self._shared_queues)
        multi_queue = total_queues > 1
        while not self._stopping():
            round_handled = 0
            round_errors = 0
            last_error: Exception | None = None
            # With no dedicated queue there is nothing to take a turn for here.
            for tenant_id in list(self._turn_order) if self._dedicated_queues else []:
                if self._stopping():
                    break
                queue = self._dedicated_queues.get(tenant_id)
                if queue is None:
                    continue
                try:
                    message = queue.dequeue_nowait() if multi_queue else queue.dequeue()
                    if message is None:
                        continue
                    self._turn_order.remove(tenant_id)
                    self._turn_order.append(tenant_id)
                    self.process_message(message, source_queue=queue, expected_tenant_id=tenant_id)
                    round_handled += 1
                except Exception as exc:
                    if not multi_queue:
                        raise
                    if tenant_id in self._turn_order:
                        self._turn_order.remove(tenant_id)
                        self._turn_order.append(tenant_id)
                    with self._lock:
                        self._stats["poll_failures"] += 1
                    logger.error("ingestion queue poll failed (%s); continuing with other queues", type(exc).__name__)
                    round_errors += 1
                    last_error = exc
                    continue
            for shared_queue in self._shared_queues:
                if self._stopping():
                    break
                try:
                    round_handled += self._process_shared_batch(shared_queue, nonblocking=multi_queue)
                except Exception as exc:
                    if not multi_queue:
                        raise
                    with self._lock:
                        self._stats["poll_failures"] += 1
                    logger.error("ingestion queue poll failed (%s); continuing with other queues", type(exc).__name__)
                    round_errors += 1
                    last_error = exc
            handled += round_handled
            if round_handled == 0:
                if round_errors > 0 and round_errors >= total_queues and last_error is not None:
                    raise last_error
                break
        return handled

    def _schedule_batch(self, batch: list[QueueMessage], queue: Queue) -> list[QueueMessage]:
        """The batch reordered so tenants take turns, each tenant's messages in arrival order.
        Messages not served by this queue go first: they are only dead-lettered."""
        scheduled: list[QueueMessage] = []
        by_tenant: dict[str, deque[QueueMessage]] = {}
        for message in batch:
            payload = message.payload if isinstance(message.payload, dict) else {}
            tenant_id = payload.get("tenant_id")
            worker = self._workers.get(tenant_id) if isinstance(tenant_id, str) else None
            if worker is not None and worker.queue is queue:
                by_tenant.setdefault(tenant_id, deque()).append(message)
            else:
                scheduled.append(message)
        while by_tenant:
            tenant_id = next(name for name in self._turn_order if name in by_tenant)
            scheduled.append(by_tenant[tenant_id].popleft())
            self._turn_order.remove(tenant_id)
            self._turn_order.append(tenant_id)
            if not by_tenant[tenant_id]:
                del by_tenant[tenant_id]
        return scheduled

    def _process_shared_batch(self, queue: Queue, *, nonblocking: bool = False) -> int:
        received_at = time.monotonic()
        batch = (
            queue.dequeue_batch_nowait(self._fair_batch_size)
            if nonblocking
            else queue.dequeue_batch(self._fair_batch_size)
        )
        if not batch:
            return 0
        keeper = None
        scheduled = batch
        processed = 0
        try:
            scheduled = self._schedule_batch(batch, queue)
            visibility_timeout = getattr(queue, "visibility_timeout", None)
            if len(scheduled) > 1 and isinstance(visibility_timeout, (int, float)) and visibility_timeout > 0:
                interval = self._heartbeat_interval_seconds
                if interval is None:
                    interval = max(1.0, float(visibility_timeout) / 2.0)
                candidate = _BatchVisibilityKeeper(
                    queue,
                    dict(enumerate(scheduled)),
                    int(visibility_timeout),
                    interval,
                    started_at=received_at,
                )
                candidate.start()
                keeper = candidate
            for index, message in enumerate(scheduled):
                if self._stopping():
                    break
                if keeper is not None:
                    keeper.release(index)
                processed += 1
                self.process_message(message, source_queue=queue)
        finally:
            if keeper is not None:
                keeper.stop()
            if processed < len(scheduled):
                for remaining in reversed(scheduled[processed:]):
                    queue.release(remaining)
        return processed

    def stats(self) -> dict[str, int]:
        """The counters of every tenant's worker added up. Never per tenant: they become metrics."""
        total = super().stats()
        for worker in self._workers.values():
            for name, value in worker.stats().items():
                total[name] += value
        return total

    def _maybe_sweep_jobs(self) -> None:
        for worker in self._workers.values():
            worker._maybe_sweep_jobs()


def build_ingestion_worker(
    settings,
    vector_store: Any,
    blob_store: Any,
    embedding_engine_factory: Callable[[], Any],
    job_store: Any | None = None,
    queue: Queue | None = None,
) -> IngestionWorker:
    """Constructs a worker from Settings, mirroring the other factory helpers."""
    from backend.queue import InProcessQueue, SQSQueue

    if queue is not None:
        pass
    elif settings.queue_provider == "sqs":
        if not settings.sqs_queue_url:
            raise ValueError("SQS_QUEUE_URL is required when QUEUE_PROVIDER is sqs")
        queue = SQSQueue(
            queue_url=settings.sqs_queue_url,
            region=settings.sqs_region,
            endpoint_url=settings.sqs_endpoint_url,
            dlq_url=settings.sqs_dlq_url,
            visibility_timeout=settings.sqs_visibility_timeout_seconds,
        )
    else:
        queue = InProcessQueue()
    return IngestionWorker(
        queue=queue,
        vector_store=vector_store,
        blob_store=blob_store,
        embedding_engine_factory=embedding_engine_factory,
        max_retries=settings.worker_max_retries,
        backoff_base_seconds=settings.worker_backoff_base_seconds,
        poll_interval_seconds=settings.worker_poll_interval_seconds,
        job_store=job_store,
        max_upload_bytes=settings.max_upload_bytes,
        max_document_chars=settings.max_document_chars,
        parse_timeout_seconds=settings.request_timeout_seconds,
        ocr_fallback_mode=settings.ocr_fallback_mode,
        ocr_fallback_python=settings.ocr_fallback_python,
        ocr_fallback_timeout_seconds=settings.ocr_fallback_timeout_seconds,
        tenant_id=settings.tenant_id,
        job_retention_days=settings.job_retention_days,
    )
