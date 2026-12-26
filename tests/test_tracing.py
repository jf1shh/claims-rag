"""OpenTelemetry tracing (2026-12-04).

Covers the request span and its attributes, pipeline-step spans as its
children (including a step that runs in a worker thread and a step inside a
streamed body), what a span must never carry, trace-context propagation in
and out, and trace ids on JSON log lines. Spans go to an in-memory exporter;
nothing here opens a network connection.
"""

import contextvars
import io
import json
import logging
import subprocess
import sys

import pytest
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from app_factory import create_app
from backend import metrics as metrics_module
from backend import tracing as tracing_module
from backend.llm_client import ChatClientError, OpenAICompatibleClient
from backend.logging_setup import JsonLogFormatter
from backend.metrics import stage
from backend.tracing import Tracing
from config import REPO_ROOT, Settings

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"


class _FakeEmbedder:
    def embed_chunks(self, chunks):
        return [[0.1] * 16 for _ in chunks]

    def embed_query(self, query):
        return [0.1] * 16


def _settings(tmp_path, **overrides):
    return Settings.from_env({
        "APP_ENV": "development",
        "RAG_DB_PATH": str(tmp_path / "rag.db"),
        "STORED_DOCUMENTS_DIR": str(tmp_path / "docs"),
        "JOBS_DB_PATH": str(tmp_path / "jobs.db"),
        "AUDIT_LOG_PATH": str(tmp_path / "audit.jsonl"),
        **overrides,
    })


def _traced_app(tmp_path, trust_incoming=False):
    """An app whose spans go to an in-memory exporter as each one ends."""
    app = create_app(_settings(tmp_path))
    exporter = InMemorySpanExporter()
    app.state.runtime._tracing = Tracing(trust_incoming=trust_incoming, exporter=exporter, batch=False)
    app.state.runtime._get_embedding_engine = _FakeEmbedder
    app.state.runtime._reranker = None
    return app, exporter


def _add_route_first(app):
    """The frontend is mounted at "/" and would answer first."""
    app.router.routes.insert(0, app.router.routes.pop())


def _by_name(exporter):
    return {span.name: span for span in exporter.get_finished_spans()}


def _hex(trace_id):
    return format(trace_id, "032x")


@pytest.fixture
def bound_tracing():
    """A `Tracing` bound as a request would bind it, with its exporter."""
    exporter = InMemorySpanExporter()
    tracing = Tracing(exporter=exporter, batch=False)
    token = tracing_module.bind(tracing)
    yield tracing, exporter
    tracing_module.unbind(token)
    tracing.shutdown()


# --------------------------------------------------------------------------- #
# Off by default
# --------------------------------------------------------------------------- #


def test_given_default_settings_then_tracing_is_off_and_stage_is_a_no_op(tmp_path):
    app = create_app(_settings(tmp_path))
    assert app.state.runtime._tracing is None
    assert tracing_module.current() is None and tracing_module.current_ids() is None
    assert tracing_module.inject_headers({"a": "b"}) == {"a": "b"}
    with stage("rerank"):
        pass
    assert TestClient(app).get("/health/live").status_code == 200


def _run(code, tmp_path, **env):
    import os

    prelude = (
        "import sys\n"
        "from app_factory import create_app\n"
        "from config import Settings\n"
        f"ENV = {{'APP_ENV': 'development', 'RAG_DB_PATH': r'{tmp_path / 'rag.db'}',\n"
        f"       'STORED_DOCUMENTS_DIR': r'{tmp_path / 'docs'}', 'JOBS_DB_PATH': r'{tmp_path / 'jobs.db'}',\n"
        f"       'AUDIT_LOG_PATH': r'{tmp_path / 'audit.jsonl'}'}}\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", prelude + code], cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
        env={**os.environ, **env},
    )
    assert result.returncode == 0, result.stderr[-3000:]


def test_given_tracing_disabled_then_the_sdk_and_exporter_are_never_imported(tmp_path):
    """Off must cost nothing: no SDK import, no exporter, no batch thread.
    (FastAPI itself imports the small `opentelemetry` API package.)"""
    _run(
        "create_app(Settings.from_env({**ENV, 'METRICS_ENABLED': 'true'}))\n"
        "loaded = sorted(name for name in sys.modules\n"
        "                if name.startswith(('opentelemetry.sdk', 'opentelemetry.exporter')))\n"
        "assert not loaded, loaded\n",
        tmp_path,
    )


def test_given_a_global_provider_then_fastapi_native_telemetry_stays_off(tmp_path):
    """FastAPI 0.165+ traces requests itself once a global provider exists or
    FASTAPI_OTEL_AUTO_CONFIGURE is set, and its span carries the raw path and
    query string. The app must emit nothing through that route."""
    _run(
        "from fastapi.testclient import TestClient\n"
        "from opentelemetry import trace\n"
        "from opentelemetry.sdk.trace import TracerProvider\n"
        "from opentelemetry.sdk.trace.export import SimpleSpanProcessor\n"
        "from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter\n"
        "from backend.tracing import Tracing\n"
        "global_exporter = InMemorySpanExporter()\n"
        "provider = TracerProvider()\n"
        "provider.add_span_processor(SimpleSpanProcessor(global_exporter))\n"
        "trace.set_tracer_provider(provider)\n"
        "app = create_app(Settings.from_env(ENV))\n"
        "own_exporter = InMemorySpanExporter()\n"
        "app.state.runtime._tracing = Tracing(exporter=own_exporter, batch=False)\n"
        "with TestClient(app) as client:\n"
        "    client.get('/api/jobs/job-secret-1?claim_id=claim-secret-2')\n"
        "assert global_exporter.get_finished_spans() == (), [s.name for s in global_exporter.get_finished_spans()]\n"
        "(span,) = own_exporter.get_finished_spans()\n"
        "assert span.name == 'GET /api/jobs/{job_id}', span.name\n"
        "assert 'secret' not in span.to_json()\n",
        tmp_path,
        FASTAPI_OTEL_AUTO_CONFIGURE="true",
        OTEL_EXPORTER_OTLP_ENDPOINT="http://127.0.0.1:9",
    )


def test_given_tracing_enabled_then_the_app_builds_a_tracer_and_flushes_it_on_shutdown(tmp_path):
    app = create_app(_settings(tmp_path, TRACING_ENABLED="true", TRACING_TRUST_INCOMING="true"))
    built = app.state.runtime._tracing
    assert isinstance(built, Tracing) and built._trust_incoming is True
    built.shutdown()  # the OTLP exporter was never used; stop its batch thread

    calls = []
    replacement = Tracing(exporter=InMemorySpanExporter(), batch=False)
    replacement.shutdown = lambda: calls.append("shutdown")
    app.state.runtime._tracing = replacement
    with TestClient(app):
        pass
    assert calls == ["shutdown"]


# --------------------------------------------------------------------------- #
# Request span
# --------------------------------------------------------------------------- #


def test_given_a_request_then_one_server_span_names_the_route_template_not_the_path(tmp_path):
    app, exporter = _traced_app(tmp_path)
    response = TestClient(app).get("/api/jobs/job-secret-1?token=query-secret")
    (span,) = exporter.get_finished_spans()
    assert span.name == "GET /api/jobs/{job_id}" and span.kind == SpanKind.SERVER
    assert span.parent is None
    assert dict(span.attributes) == {
        "http.request.method": "GET",
        "http.route": "/api/jobs/{job_id}",
        "http.response.status_code": response.status_code,
        "claimsrag.request_id": response.headers["X-Request-ID"],
    }
    assert span.resource.attributes["service.name"] == "claimsrag"
    exported = span.to_json()
    assert "job-secret-1" not in exported and "query-secret" not in exported


def test_given_an_unmatched_path_or_unknown_method_then_the_span_name_holds_no_client_text(tmp_path):
    app, exporter = _traced_app(tmp_path)
    client = TestClient(app)
    client.get("/no/such/claim-123")
    client.request("PROPFIND-CLAIM-9", "/api/chat")
    first, second = exporter.get_finished_spans()
    assert first.name == "GET" and "http.route" not in first.attributes
    assert second.name.split(" ")[0] == "other" and second.attributes["http.request.method"] == "other"
    assert "claim-123" not in first.to_json() and "PROPFIND" not in second.to_json()


def test_given_a_route_that_fails_then_the_server_span_is_an_error_without_the_message(tmp_path):
    app, exporter = _traced_app(tmp_path)

    @app.get("/_test/boom")
    def boom():
        raise RuntimeError("claim #2026-99382 exploded")

    _add_route_first(app)
    response = TestClient(app, raise_server_exceptions=False).get("/_test/boom")
    assert response.status_code == 500
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code == StatusCode.ERROR
    assert span.attributes["http.response.status_code"] == 500
    assert not span.events and "2026-99382" not in span.to_json()


def test_given_a_client_traceparent_then_it_is_ignored_unless_incoming_context_is_trusted(tmp_path):
    untrusting, exporter = _traced_app(tmp_path / "a")
    TestClient(untrusting).get("/health/live", headers={"traceparent": TRACEPARENT})
    (span,) = exporter.get_finished_spans()
    assert _hex(span.context.trace_id) != TRACE_ID and span.parent is None

    trusting, exporter = _traced_app(tmp_path / "b", trust_incoming=True)
    TestClient(trusting).get("/health/live", headers={"traceparent": TRACEPARENT})
    (span,) = exporter.get_finished_spans()
    assert _hex(span.context.trace_id) == TRACE_ID
    assert format(span.parent.span_id, "016x") == "00f067aa0ba902b7"


# --------------------------------------------------------------------------- #
# Pipeline-step spans
# --------------------------------------------------------------------------- #


def test_given_a_chat_request_then_retrieval_in_the_worker_thread_is_a_child_span(tmp_path):
    app, exporter = _traced_app(tmp_path)
    question = "What is the labor rate cap?"
    response = TestClient(app).post("/api/chat", json={"query": question, "engine": "simulated"})
    assert response.status_code == 200, response.text
    spans = exporter.get_finished_spans()
    server = next(span for span in spans if span.kind == SpanKind.SERVER)
    retrieval = next(span for span in spans if span.name == "retrieval")
    assert server.name == "POST /api/chat"
    assert retrieval.context.trace_id == server.context.trace_id
    assert retrieval.parent.span_id == server.context.span_id
    assert dict(retrieval.attributes) == {"claimsrag.stage": "retrieval", "claimsrag.outcome": "ok"}
    assert server.end_time >= retrieval.end_time
    # The same step is still counted on the metrics side.
    count = app.state.runtime._metrics.sample(
        "claimsrag_stage_duration_seconds_count", {"stage": "retrieval", "outcome": "ok"})
    assert count >= 1.0
    for span in spans:
        assert question not in span.to_json() and "labor" not in span.to_json()


def test_given_nested_stages_then_spans_nest_and_an_error_records_only_the_exception_type(bound_tracing):
    def fail_rerank():
        raise ValueError("loss_statement_Brooks.pdf could not be scored")

    _, exporter = bound_tracing
    with pytest.raises(ValueError):
        with stage("retrieval"):
            with stage("rerank"):
                fail_rerank()
    spans = _by_name(exporter)
    assert spans["rerank"].parent.span_id == spans["retrieval"].context.span_id
    for span in spans.values():
        assert span.status.status_code == StatusCode.ERROR and span.status.description == "ValueError"
        assert span.attributes["claimsrag.outcome"] == "error"
        assert not span.events  # no recorded exception: its message and stack can quote request data
        assert "Brooks" not in span.to_json()
    assert tracing_module.current_ids() is None  # nothing is left current


def test_given_a_stage_name_that_is_not_a_code_identifier_then_the_span_is_named_other(bound_tracing):
    _tracing, exporter = bound_tracing
    with stage("report for claim 7.pdf"):
        pass
    (span,) = exporter.get_finished_spans()
    assert span.name == "other" and span.attributes["claimsrag.stage"] == "other"


def test_given_a_generator_advanced_in_different_contexts_then_a_detached_stage_ends_cleanly(bound_tracing, caplog):
    """A streamed body is advanced by a new worker thread, with a new copy of
    the context, on every step. A span made current in one copy cannot be
    reset from another, so a streaming step must not make its span current."""
    tracing, exporter = bound_tracing

    def body():
        with stage("llm_synthesis_stream", detached=True):
            yield "a"
            yield "b"

    handle = tracing.start_request("GET", {})
    generator = body()
    with caplog.at_level(logging.ERROR):
        chunks = [contextvars.copy_context().run(next, generator) for _ in range(2)]
        assert contextvars.copy_context().run(next, generator, None) is None
    tracing.finish_request(handle, method="GET", route="/x", status=200, request_id="req_1", end=True)
    assert chunks == ["a", "b"]
    assert not [record for record in caplog.records if "detach" in record.getMessage().lower()]
    spans = _by_name(exporter)
    assert spans["llm_synthesis_stream"].parent.span_id == spans["GET /x"].context.span_id
    assert spans["llm_synthesis_stream"].attributes["claimsrag.outcome"] == "ok"


def test_given_a_streamed_response_then_the_server_span_ends_after_the_body(tmp_path, caplog):
    app, exporter = _traced_app(tmp_path)

    def body():
        with stage("llm_synthesis_stream", detached=True):
            yield "data: one\n\n"
            yield "data: two\n\n"

    @app.get("/_test/stream")
    def stream():  # sync endpoint and sync generator, like /api/chat/stream
        return StreamingResponse(body(), media_type="text/event-stream")

    _add_route_first(app)
    with caplog.at_level(logging.ERROR):
        response = TestClient(app).get("/_test/stream")
    assert response.text == "data: one\n\ndata: two\n\n"
    assert not [record for record in caplog.records if "detach" in record.getMessage().lower()]
    spans = _by_name(exporter)
    server, step = spans["GET /_test/stream"], spans["llm_synthesis_stream"]
    assert step.parent.span_id == server.context.span_id
    assert server.end_time >= step.end_time


# --------------------------------------------------------------------------- #
# Outgoing propagation and logs
# --------------------------------------------------------------------------- #


class _Response:
    def __init__(self, lines=None, body=None):
        self._lines = lines or []
        self._body = body

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=None):
        yield self._body

    def iter_lines(self, decode_unicode=True):
        yield from self._lines

    def close(self):
        return None


class _Http:
    def __init__(self, response):
        self.response = response
        self.headers = []

    def post(self, url, json=None, headers=None, timeout=None, **kwargs):
        self.headers.append(dict(headers))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def test_given_a_traced_llm_call_then_traceparent_carries_the_llm_span_and_nothing_else(bound_tracing):
    _tracing, exporter = bound_tracing
    http = _Http(_Response(body=json.dumps({"choices": [{"message": {"content": "answer"}}]}).encode()))
    client = OpenAICompatibleClient("http://llm.internal", "model-a", http=http, api_key="k")
    client.complete([{"role": "user", "content": "q"}], model="model-a", temperature=0, max_tokens=8)
    (span,) = exporter.get_finished_spans()
    assert span.name == "llm_synthesis"
    sent = http.headers[0]
    version, trace_id, span_id, flags = sent["traceparent"].split("-")
    assert (version, trace_id, span_id) == ("00", _hex(span.context.trace_id), format(span.context.span_id, "016x"))
    assert int(flags, 16) & 1  # sampled
    assert set(sent) == {"Content-Type", "Authorization", "traceparent"}  # no baggage, no tracestate

    failing = OpenAICompatibleClient("http://llm.internal", "model-a", http=_Http(ConnectionError("down")))
    with pytest.raises(ChatClientError):
        failing.complete([{"role": "user", "content": "q"}], model="model-a", temperature=0, max_tokens=8,
                         stage="planning")
    planning = _by_name(exporter)["llm_planning"]
    assert planning.status.status_code == StatusCode.ERROR and planning.status.description == "ChatClientError"


def test_given_no_traced_request_then_the_llm_call_sends_no_traceparent():
    http = _Http(_Response(body=json.dumps({"choices": [{"message": {"content": "answer"}}]}).encode()))
    client = OpenAICompatibleClient("http://llm.internal", "model-a", http=http)
    client.complete([{"role": "user", "content": "q"}], model="model-a", temperature=0, max_tokens=8)
    assert "traceparent" not in http.headers[0]


def test_given_a_traced_request_then_json_log_lines_carry_its_trace_and_span_ids(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.logging_setup.configure_logging", lambda *args, **kwargs: None)
    app = create_app(_settings(tmp_path, LOG_FORMAT="json"))
    exporter = InMemorySpanExporter()
    app.state.runtime._tracing = Tracing(exporter=exporter, batch=False)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonLogFormatter())
    logger = logging.getLogger("claimsrag.request")
    saved = (logger.handlers, logger.propagate, logger.level)
    logger.handlers, logger.propagate = [handler], False
    logger.setLevel(logging.INFO)
    try:
        TestClient(app).get("/api/jobs/job-1")
    finally:
        logger.handlers, logger.propagate = saved[0], saved[1]
        logger.setLevel(saved[2])
    line = json.loads(stream.getvalue())
    (span,) = exporter.get_finished_spans()
    assert line["trace_id"] == _hex(span.context.trace_id)
    assert line["span_id"] == format(span.context.span_id, "016x")
    assert line["request_id"] == span.attributes["claimsrag.request_id"]
    assert metrics_module.current() is None and tracing_module.current() is None


def test_given_tracing_enabled_then_spans_reach_an_otlp_collector_when_the_app_shuts_down(tmp_path, monkeypatch):
    """The real path: settings -> OTLP/HTTP exporter -> batch -> flush in the
    lifespan. The collector is a local HTTP server; nothing leaves the machine."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    received = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, self.headers.get("Content-Type"), self.headers.get("x-collector-key"), body))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            return None

    server = HTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-collector-key=k1")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        for name in ("OTEL_SERVICE_NAME", "OTEL_RESOURCE_ATTRIBUTES", "OTEL_TRACES_SAMPLER", "OTEL_SDK_DISABLED"):
            monkeypatch.delenv(name, raising=False)
        app = create_app(_settings(tmp_path, TRACING_ENABLED="true"))
        with TestClient(app) as client:
            client.get("/api/jobs/job-secret-1")
        # Leaving the lifespan flushed the batch.
    finally:
        server.shutdown()
        server.server_close()
    assert len(received) == 1
    path, content_type, key, body = received[0]
    assert path == "/v1/traces" and content_type == "application/x-protobuf" and key == "k1"
    request = ExportTraceServiceRequest()
    request.ParseFromString(body)
    (resource_spans,) = request.resource_spans
    resource = {item.key: item.value.string_value for item in resource_spans.resource.attributes}
    assert resource["service.name"] == "claimsrag"
    (span,) = [span for scope in resource_spans.scope_spans for span in scope.spans]
    assert span.name == "GET /api/jobs/{job_id}"
    assert b"job-secret-1" not in body
