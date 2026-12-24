"""The ingestion worker's spans and step timings.

A request is traced by the HTTP middleware. The worker's thread is not a request, so until
2026-12-04 an upload's trace ended at "202 Accepted" and nothing timed or traced the fetch,
parse and index steps that follow. These tests pin what the worker now records, and what it
must never record: spans leave the process.

Hermetic: in-process queue, local blob store, SQLite store, a fake embedder, and an
in-memory span exporter.
"""
import logging

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from backend import metrics as metrics_module
from backend import tracing as tracing_module
from backend.blob_store import LocalDocumentBlobStore
from backend.ingestion import IngestionService, _with_trace_context
from backend.ingestion_worker import DEAD_LETTERED, DELETED, INDEXED, MALFORMED, REJECTED, IngestionWorker
from backend.metrics import Metrics
from backend.queue import InProcessQueue
from backend.rag_engine import SQLiteVectorStore
from backend.tracing import Tracing

TEXT = "Regional labor rate schedule 2026. The maximum mechanical labor rate for Nevada is $110 per hour."
FILENAME = "loss_statement_Brooks.txt"
CLAIM = "CLM-2026-30291"
JOB_ID = "job_" + "ab" * 16
SECRETS = ("Brooks", "loss_statement", CLAIM, "tenant-a", "Nevada", "labor rate")


class _FakeEmbedder:
    def embed_chunks(self, chunks):
        return [[0.1] * 16 for _ in chunks]

    def embed_query(self, query):
        return [0.1] * 16


class _FailingEmbedder:
    def embed_chunks(self, chunks):
        raise RuntimeError(f"embedding engine down while reading {FILENAME}")


@pytest.fixture
def rig(tmp_path):
    queue = InProcessQueue()
    blob = LocalDocumentBlobStore(tmp_path / "blobs")
    store = SQLiteVectorStore(db_path=str(tmp_path / "test.db"), storage_dir=str(tmp_path / "docs"), blob_store=blob)
    exporter = InMemorySpanExporter()
    tracing = Tracing(exporter=exporter, batch=False)
    metrics = Metrics()
    yield queue, blob, store, tracing, exporter, metrics
    tracing.shutdown()


def _worker(rig, embedder=None, instrumented=True, **kwargs):
    queue, blob, store, tracing, _exporter, metrics = rig
    worker = IngestionWorker(queue=queue, vector_store=store, blob_store=blob,
                             embedding_engine_factory=lambda: embedder or _FakeEmbedder(),
                             backoff_base_seconds=0.0, **{"max_retries": 3, **kwargs})
    if instrumented:
        worker.instrument(metrics=metrics, tracing=tracing)
    return worker


def _message(blob, *, job_id=JOB_ID, filename=FILENAME, claim_id=CLAIM, body=TEXT, **extra):
    key = f"inbound/{claim_id or 'global'}/{filename}"
    blob.put(key, body.encode(), "text/plain")
    return {"job_id": job_id, "tenant_id": "tenant-a", "filename": filename, "claim_id": claim_id,
            "blob_key": key, "etag": "abc123", **extra}


def _spans(exporter):
    return {span.name: span for span in exporter.get_finished_spans()}


def _nothing_about_the_document(exporter):
    for span in exporter.get_finished_spans():
        text = span.to_json()
        for secret in SECRETS:
            assert secret not in text, f"{span.name} carries {secret!r}"
        assert not span.events, f"{span.name} recorded an exception (its message can quote request data)"


# --------------------------------------------------------------------------- #
# One span per message, with its steps
# --------------------------------------------------------------------------- #


def test_given_an_indexed_message_then_one_job_span_has_fetch_parse_and_index_children(rig):
    queue, blob, _store, _tracing, exporter, metrics = rig
    queue.enqueue(_message(blob))
    assert _worker(rig).process_message(queue.dequeue()) == INDEXED

    spans = _spans(exporter)
    assert set(spans) == {"ingestion.job", "ingest_fetch", "ingest_parse", "ingest_index"}
    job = spans["ingestion.job"]
    assert job.kind == SpanKind.CONSUMER and job.parent is None
    assert dict(job.attributes) == {
        "claimsrag.outcome": "indexed", "claimsrag.job.action": "ingest", "claimsrag.job.id": JOB_ID}
    assert job.status.status_code == StatusCode.UNSET
    for step in ("ingest_fetch", "ingest_parse", "ingest_index"):
        assert spans[step].parent.span_id == job.context.span_id
        assert spans[step].attributes["claimsrag.outcome"] == "ok"
        assert metrics.sample("claimsrag_stage_duration_seconds_count", {"stage": step, "outcome": "ok"}) == 1.0
    _nothing_about_the_document(exporter)


def test_given_a_delete_message_then_the_job_span_names_the_action_and_times_the_delete(rig):
    queue, blob, _store, _tracing, exporter, metrics = rig
    worker = _worker(rig)  # no job store, so the delete needs no job record
    queue.enqueue(_message(blob))
    assert worker.process_message(queue.dequeue()) == INDEXED
    exporter.clear()

    queue.enqueue({"job_id": "job_" + "cd" * 16, "action": "delete", "tenant_id": "tenant-a",
                   "filename": FILENAME, "claim_id": CLAIM})
    assert worker.process_message(queue.dequeue()) == DELETED
    spans = _spans(exporter)
    assert set(spans) == {"ingestion.job", "ingest_delete"}
    assert spans["ingestion.job"].attributes["claimsrag.job.action"] == "delete"
    assert spans["ingestion.job"].attributes["claimsrag.outcome"] == "deleted"
    assert metrics.sample("claimsrag_stage_duration_seconds_count", {"stage": "ingest_delete", "outcome": "ok"}) == 1.0
    _nothing_about_the_document(exporter)


# --------------------------------------------------------------------------- #
# Joining the upload's trace
# --------------------------------------------------------------------------- #


def test_given_a_traced_request_then_the_message_carries_its_traceparent_and_the_job_joins_that_trace(rig):
    queue, blob, _store, tracing, exporter, _metrics = rig
    token = tracing_module.bind(tracing)
    request = tracing.start_request("POST", {})
    try:
        payload = _with_trace_context(_message(blob))
        request_trace, request_span = tracing.ids()
    finally:
        tracing.finish_request(request, method="POST", route="/api/upload", status=202, request_id="req_x", end=True)
        tracing_module.unbind(token)
    prefix, flags = payload["traceparent"].rsplit("-", 1)
    assert prefix == f"00-{request_trace}-{request_span}" and int(flags, 16) & 1  # sampled

    queue.enqueue(payload)
    assert _worker(rig).process_message(queue.dequeue()) == INDEXED
    job = _spans(exporter)["ingestion.job"]
    assert format(job.context.trace_id, "032x") == request_trace
    assert format(job.parent.span_id, "016x") == request_span


def test_given_an_untraced_request_then_the_message_is_unchanged():
    payload = {"job_id": JOB_ID}
    assert _with_trace_context(payload) == {"job_id": JOB_ID}


def test_given_the_ingestion_service_inside_a_traced_request_then_both_kinds_of_message_carry_the_context(rig):
    queue, _blob, _store, tracing, _exporter, _metrics = rig
    service = IngestionService(queue=queue)
    token = tracing_module.bind(tracing)
    request = tracing.start_request("POST", {})
    try:
        trace_id, _span_id = tracing.ids()
        service.submit(tenant_id="tenant-a", filename=FILENAME, content=TEXT.encode(), claim_id=CLAIM)
        service.submit_delete(tenant_id="tenant-a", filename=FILENAME, claim_id=CLAIM)
    finally:
        tracing.finish_request(request, method="POST", route="/api/upload", status=202, request_id="req_x", end=True)
        tracing_module.unbind(token)
    first, second = queue.dequeue(), queue.dequeue()
    assert trace_id in first.payload["traceparent"] and trace_id in second.payload["traceparent"]
    assert second.payload["action"] == "delete"


@pytest.mark.parametrize("traceparent", ["not-a-traceparent", "00-zz-zz-01", 12345, "", None])
def test_given_a_message_with_an_unusable_traceparent_then_the_job_starts_its_own_trace(rig, traceparent):
    queue, blob, _store, _tracing, exporter, _metrics = rig
    queue.enqueue(_message(blob, traceparent=traceparent))
    assert _worker(rig).process_message(queue.dequeue()) == INDEXED
    job = _spans(exporter)["ingestion.job"]
    assert job.parent is None and job.context.trace_id != 0


# --------------------------------------------------------------------------- #
# What a span must not carry
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("job_id", [f"job for {FILENAME}", CLAIM, "job_1", 42, None])
def test_given_a_job_id_this_application_did_not_mint_then_the_span_leaves_it_out(rig, job_id):
    queue, blob, _store, _tracing, exporter, _metrics = rig
    queue.enqueue(_message(blob, job_id=job_id, action=f"index {FILENAME}"))
    _worker(rig).process_message(queue.dequeue())
    job = _spans(exporter)["ingestion.job"]
    assert "claimsrag.job.id" not in job.attributes
    assert job.attributes["claimsrag.job.action"] == "other"
    _nothing_about_the_document(exporter)


def test_given_a_step_that_fails_then_the_spans_record_the_exception_type_and_never_its_message(rig):
    queue, blob, _store, _tracing, exporter, metrics = rig
    queue.enqueue(_message(blob))
    assert _worker(rig, embedder=_FailingEmbedder()).process_message(queue.dequeue()) == REJECTED

    spans = _spans(exporter)
    index = spans["ingest_index"]
    assert index.status.status_code == StatusCode.ERROR and index.status.description == "RuntimeError"
    assert index.attributes["claimsrag.outcome"] == "error"
    # The worker handled the failure (the message will be retried): the job itself is not an error.
    assert spans["ingestion.job"].attributes["claimsrag.outcome"] == "rejected"
    assert spans["ingestion.job"].status.status_code == StatusCode.UNSET
    assert metrics.sample("claimsrag_stage_duration_seconds_count", {"stage": "ingest_index", "outcome": "error"}) == 1.0
    _nothing_about_the_document(exporter)


def test_given_a_file_that_cannot_be_parsed_then_the_parse_step_is_the_failed_span(rig):
    queue, blob, _store, _tracing, exporter, _metrics = rig
    queue.enqueue(_message(blob, filename="estimate_Brooks.pdf", body="this is not a pdf"))
    assert _worker(rig).process_message(queue.dequeue()) == DEAD_LETTERED
    spans = _spans(exporter)
    assert spans["ingest_parse"].status.status_code == StatusCode.ERROR
    assert "ingest_index" not in spans
    assert spans["ingestion.job"].attributes["claimsrag.outcome"] == "dead_lettered"
    _nothing_about_the_document(exporter)


def test_given_a_malformed_message_then_the_job_span_says_so_and_has_no_steps(rig):
    queue, _blob, _store, _tracing, exporter, _metrics = rig
    queue.enqueue({"job_id": JOB_ID, "tenant_id": "tenant-a"})
    assert _worker(rig).process_message(queue.dequeue()) == MALFORMED
    (job,) = exporter.get_finished_spans()
    assert job.name == "ingestion.job" and job.attributes["claimsrag.outcome"] == "malformed"


def test_given_the_handler_itself_raises_then_the_job_span_is_an_error_and_nothing_stays_bound(rig):
    queue, blob, _store, _tracing, exporter, _metrics = rig
    queue.enqueue(_message(blob))
    worker = _worker(rig)

    def broken_ack(message):
        raise ConnectionError(f"queue unreachable while acking {FILENAME}")

    worker.queue.ack = broken_ack
    with pytest.raises(ConnectionError):
        worker.process_message(queue.dequeue())
    job = _spans(exporter)["ingestion.job"]
    assert job.status.status_code == StatusCode.ERROR and job.status.description == "ConnectionError"
    assert job.attributes["claimsrag.outcome"] == "error"
    _nothing_about_the_document(exporter)
    assert tracing_module.current() is None and metrics_module.current() is None
    assert tracing_module.current_ids() is None


# --------------------------------------------------------------------------- #
# Off, and wired
# --------------------------------------------------------------------------- #


def test_given_a_worker_that_was_never_instrumented_then_it_works_and_records_nothing(rig):
    queue, blob, _store, _tracing, exporter, metrics = rig
    queue.enqueue(_message(blob))
    assert _worker(rig, instrumented=False).process_message(queue.dequeue()) == INDEXED
    assert exporter.get_finished_spans() == ()
    assert metrics.sample("claimsrag_stage_duration_seconds_count", {"stage": "ingest_index", "outcome": "ok"}) is None


def test_given_metrics_without_tracing_then_the_steps_are_timed_and_no_span_exists(rig):
    queue, blob, store, _tracing, exporter, metrics = rig
    worker = IngestionWorker(queue=queue, vector_store=store, blob_store=blob,
                             embedding_engine_factory=lambda: _FakeEmbedder())
    worker.instrument(metrics=metrics, tracing=None)
    queue.enqueue(_message(blob))
    assert worker.process_message(queue.dequeue()) == INDEXED
    assert exporter.get_finished_spans() == ()
    assert metrics.sample("claimsrag_stage_duration_seconds_count", {"stage": "ingest_index", "outcome": "ok"}) == 1.0


def test_given_a_job_span_then_the_worker_s_log_lines_inside_it_carry_its_trace_id(rig, caplog):
    queue, blob, _store, _tracing, exporter, _metrics = rig
    seen = []

    class _Capture(logging.Handler):
        def emit(self, record):
            seen.append(tracing_module.current_ids())

    handler = _Capture()
    worker_logger = logging.getLogger("backend.ingestion_worker")
    worker_logger.addHandler(handler)
    worker_logger.setLevel(logging.INFO)
    try:
        queue.enqueue(_message(blob))
        assert _worker(rig).process_message(queue.dequeue()) == INDEXED
    finally:
        worker_logger.removeHandler(handler)
    job = _spans(exporter)["ingestion.job"]
    assert seen and all(ids is not None and ids[0] == format(job.context.trace_id, "032x") for ids in seen)


def test_given_an_async_app_then_its_worker_is_given_the_app_s_metrics_and_tracing(tmp_path):
    from app_factory import create_app
    from config import Settings

    settings = Settings.from_env({
        "APP_ENV": "development", "INGESTION_MODE": "async",
        "RAG_DB_PATH": str(tmp_path / "rag.db"), "STORED_DOCUMENTS_DIR": str(tmp_path / "docs"),
        "JOBS_DB_PATH": str(tmp_path / "jobs.db"), "AUDIT_LOG_PATH": str(tmp_path / "audit.jsonl"),
    })
    runtime = create_app(settings).state.runtime
    worker = runtime._ingestion_worker
    assert worker is not None
    assert worker._metrics is runtime._metrics
    assert worker._tracing is runtime._tracing  # None here: TRACING_ENABLED is off by default
