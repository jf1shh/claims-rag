"""Prometheus metrics and JSON logging (2026-12-04).

Covers the exposition endpoint and its token, the label rules that keep
request data out of metric labels, the request-scoped `stage()` timer reaching
code that runs in a worker thread, and the JSON log formatter's request id.
"""

import io
import json
import logging

import pytest
from fastapi.testclient import TestClient

from app_factory import create_app
from backend import metrics as metrics_module
from backend.llm_client import ChatClientError, OpenAICompatibleClient
from backend.logging_setup import JsonLogFormatter, request_id_var
from backend.metrics import Metrics, _label, stage, timed
from config import Settings

TOKEN = "scrape-token-0123456789"


class _FakeEmbedder:
    def embed_chunks(self, chunks):
        return [[0.1] * 16 for _ in chunks]

    def embed_query(self, query):
        return [0.1] * 16


def _app(tmp_path, **overrides):
    env = {
        "APP_ENV": "development",
        "RAG_DB_PATH": str(tmp_path / "rag.db"),
        "STORED_DOCUMENTS_DIR": str(tmp_path / "docs"),
        "JOBS_DB_PATH": str(tmp_path / "jobs.db"),
        "AUDIT_LOG_PATH": str(tmp_path / "audit.jsonl"),
        "METRICS_ENABLED": "true",
        **overrides,
    }
    app = create_app(Settings.from_env(env))
    app.state.runtime._get_embedding_engine = _FakeEmbedder
    app.state.runtime._reranker = None
    return app


def _sample(app, name, **labels):
    return app.state.runtime._metrics.sample(name, labels)


# --------------------------------------------------------------------------- #
# Endpoint and token
# --------------------------------------------------------------------------- #


def test_given_metrics_disabled_then_endpoint_is_not_served(tmp_path):
    client = TestClient(_app(tmp_path, METRICS_ENABLED="false"))
    assert client.get("/metrics").status_code == 404


def test_given_metrics_enabled_then_exposition_is_served_and_not_cached(tmp_path):
    client = TestClient(_app(tmp_path))
    client.get("/health/live")
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["cache-control"] == "no-store"
    assert 'claimsrag_http_requests_total{method="GET",route="/health/live",status="200"} 1.0' in response.text
    assert "claimsrag_http_request_duration_seconds_bucket" in response.text
    assert "claimsrag_reranker_submitted_requests" in response.text


def test_given_metrics_token_then_only_the_exact_bearer_token_is_accepted(tmp_path):
    client = TestClient(_app(tmp_path, METRICS_TOKEN=TOKEN))
    missing = client.get("/metrics")
    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert missing.text == ""
    assert client.get("/metrics", headers={"Authorization": f"Bearer {TOKEN}x"}).status_code == 401
    assert client.get("/metrics", headers={"Authorization": TOKEN}).status_code == 401
    assert client.get("/metrics", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200


def test_given_production_metrics_without_token_then_validation_fails():
    env = {
        "APP_ENV": "production",
        "SIMULATION_MODE": "false",
        "CORS_ORIGINS": "https://claims.example.com",
        "AUTH_PROVIDERS": "oidc",
        "OIDC_ISSUER": "https://idp.example.com",
        "OIDC_CLIENT_ID": "app-1",
        "VECTOR_STORE": "postgres",
        "POSTGRES_DSN": "postgresql://claims@db.internal/claims",
        "OBJECT_STORAGE_PROVIDER": "s3",
        "OBJECT_STORAGE_BUCKET": "claims-documents",
        "STATE_STORE": "postgres",
        "METRICS_ENABLED": "true",
    }
    with pytest.raises(ValueError, match="METRICS_TOKEN is required"):
        Settings.from_env(env).validate_for_environment()
    Settings.from_env({**env, "METRICS_TOKEN": TOKEN}).validate_for_environment()


def test_given_short_metrics_token_or_unknown_log_format_then_validation_fails():
    with pytest.raises(ValueError, match="METRICS_TOKEN must be at least 16"):
        Settings.from_env({"METRICS_TOKEN": "short"}).validate_for_environment()
    with pytest.raises(ValueError, match="LOG_FORMAT must be text or json"):
        Settings.from_env({"LOG_FORMAT": "xml"}).validate_for_environment()
    defaults = Settings.from_env({})
    assert (defaults.metrics_enabled, defaults.metrics_token, defaults.log_format) == (False, None, "text")


# --------------------------------------------------------------------------- #
# Labels never carry request data
# --------------------------------------------------------------------------- #


def test_given_a_path_with_an_identifier_then_the_route_template_is_the_label(tmp_path):
    client = TestClient(_app(tmp_path))
    assert client.get("/api/jobs/job_secret_7f3a").status_code == 404
    assert client.get("/no/such/page/claimant-smith").status_code == 404
    body = client.get("/metrics").text
    assert 'route="/api/jobs/{job_id}",status="404"' in body
    assert 'route="unmatched",status="404"' in body
    assert "job_secret_7f3a" not in body
    assert "claimant-smith" not in body


@pytest.mark.parametrize(
    "value",
    ["Report_2026.pdf", "#2026-99382", "what is the labor rate", "", None, "adjuster@example.com", "a" * 65, "UPPER"],
)
def test_given_a_value_that_is_not_a_code_identifier_then_the_label_is_other(value):
    assert _label(value) == "other"


@pytest.mark.parametrize("value", ["not_found", "llm_synthesis", "rerank", "completed"])
def test_given_a_code_identifier_then_the_label_is_kept(value):
    assert _label(value) == value


def test_given_an_audited_action_then_event_and_outcome_are_counted_without_the_filename(tmp_path):
    app = _app(tmp_path)
    client = TestClient(app)
    files = {"file": ("claimant_smith_notes.exe", b"MZ", "application/octet-stream")}
    assert client.post("/api/upload", files=files).status_code == 400
    assert _sample(app, "claimsrag_audited_actions_total", event="upload", outcome="failed") == 1.0
    assert "claimant_smith" not in client.get("/metrics").text


def test_given_guard_and_provenance_fields_then_answer_checks_are_counted():
    metrics = Metrics()
    metrics.count_audited_action(
        "chat",
        {"guard_action": "withheld", "provenance_action": "redacted", "conflict_disagreement": True,
         "guard_findings": ["outcome:denial"]},
    )
    metrics.count_audited_action("chat", {"conflict_disagreement": False})
    assert metrics.sample("claimsrag_audited_actions_total", {"event": "chat", "outcome": "completed"}) == 2.0
    assert metrics.sample("claimsrag_answer_check_actions_total", {"check": "guard", "action": "withheld"}) == 1.0
    assert metrics.sample("claimsrag_answer_check_actions_total", {"check": "provenance", "action": "redacted"}) == 1.0
    assert metrics.sample("claimsrag_answer_check_actions_total", {"check": "conflict", "action": "disagreement"}) == 1.0


def test_given_rate_limit_exceeded_then_the_rejection_is_counted(tmp_path):
    app = _app(tmp_path, RATE_LIMIT_MAX_REQUESTS="1")
    client = TestClient(app)
    body = {"query": "What is the labor rate cap?", "engine": "simulated"}
    assert client.post("/api/chat", json=body).status_code == 200
    assert client.post("/api/chat", json=body).status_code == 429
    assert _sample(app, "claimsrag_request_rejections_total", reason="rate_limit") == 1.0
    assert _sample(app, "claimsrag_http_requests_total", method="POST", route="/api/chat", status="429") == 1.0


# --------------------------------------------------------------------------- #
# stage(): request-scoped timing
# --------------------------------------------------------------------------- #


def test_given_no_bound_metrics_then_stage_and_timed_do_nothing():
    assert metrics_module.current() is None
    with stage("retrieval"):
        pass

    @timed("retrieval")
    def work(x):
        return x + 1

    assert work(1) == 2


def test_given_bound_metrics_then_stage_records_ok_error_and_cancelled():
    def fail_rerank():
        raise RuntimeError("boom")

    metrics = Metrics()
    token = metrics_module.bind(metrics)
    try:
        with stage("rerank"):
            pass
        with pytest.raises(RuntimeError):
            with stage("rerank"):
                fail_rerank()

        def stream():
            with stage("llm_synthesis_stream"):
                yield 1
                yield 2

        consumer = stream()
        next(consumer)
        consumer.close()  # the client went away mid-stream
    finally:
        metrics_module.unbind(token)
    count = "claimsrag_stage_duration_seconds_count"
    assert metrics.sample(count, {"stage": "rerank", "outcome": "ok"}) == 1.0
    assert metrics.sample(count, {"stage": "rerank", "outcome": "error"}) == 1.0
    assert metrics.sample(count, {"stage": "llm_synthesis_stream", "outcome": "cancelled"}) == 1.0
    assert metrics_module.current() is None


def test_given_a_chat_request_then_retrieval_in_the_worker_thread_is_timed(tmp_path):
    """The endpoint is sync, so it runs in a worker thread; the binding made by
    the async middleware has to follow it there."""
    app = _app(tmp_path)
    client = TestClient(app)
    response = client.post("/api/chat", json={"query": "What is the labor rate cap?", "engine": "simulated"})
    assert response.status_code == 200, response.text
    count = "claimsrag_stage_duration_seconds_count"
    assert _sample(app, count, stage="retrieval", outcome="ok") >= 1.0
    assert _sample(app, "claimsrag_audited_actions_total", event="chat", outcome="completed") == 1.0
    assert _sample(app, "claimsrag_http_requests_in_flight") == 0.0
    # A second app keeps its own registry: nothing leaks between apps.
    other = _app(tmp_path / "other")
    assert _sample(other, count, stage="retrieval", outcome="ok") is None


class _Response:
    def __init__(self, lines=None, body=None, status=200):
        self._lines = lines or []
        self._body = body
        self.status = status
        self.closed = False

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"status {self.status}")

    def iter_content(self, chunk_size=None):
        yield self._body

    def iter_lines(self, decode_unicode=True):
        yield from self._lines

    def close(self):
        self.closed = True


class _Http:
    def __init__(self, response):
        self.response = response

    def post(self, *args, **kwargs):
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _client(response):
    return OpenAICompatibleClient("http://llm.internal", "model-a", http=_Http(response))


def test_given_llm_calls_then_each_stage_and_outcome_is_timed():
    metrics = Metrics()
    token = metrics_module.bind(metrics)
    try:
        ok = _Response(body=json.dumps({"choices": [{"message": {"content": "answer"}}]}).encode())
        _client(ok).complete([{"role": "user", "content": "q"}], model="model-a", temperature=0, max_tokens=8)
        with pytest.raises(ChatClientError):
            _client(ConnectionError("down")).complete(
                [{"role": "user", "content": "q"}], model="model-a", temperature=0, max_tokens=8, stage="planning"
            )
        chunk = 'data: {"choices": [{"delta": {"content": "tok"}}]}'
        stream = _client(_Response(lines=[chunk, chunk, "data: [DONE]"])).complete_stream(
            [{"role": "user", "content": "q"}], model="model-a", temperature=0, max_tokens=8
        )
        assert list(stream) == ["tok", "tok"]
        abandoned_response = _Response(lines=[chunk, chunk, "data: [DONE]"])
        abandoned = _client(abandoned_response).complete_stream(
            [{"role": "user", "content": "q"}], model="model-a", temperature=0, max_tokens=8
        )
        assert next(abandoned) == "tok"
        abandoned.close()
        assert abandoned_response.closed is True
    finally:
        metrics_module.unbind(token)
    count = "claimsrag_stage_duration_seconds_count"
    assert metrics.sample(count, {"stage": "llm_synthesis", "outcome": "ok"}) == 1.0
    assert metrics.sample(count, {"stage": "llm_planning", "outcome": "error"}) == 1.0
    assert metrics.sample(count, {"stage": "llm_synthesis_stream", "outcome": "ok"}) == 1.0
    assert metrics.sample(count, {"stage": "llm_synthesis_stream", "outcome": "cancelled"}) == 1.0


def test_given_a_gauge_reader_that_raises_then_the_scrape_still_succeeds():
    metrics = Metrics()
    metrics.gauge_from("claimsrag_test_ok", "ok", lambda: 3)

    def broken():
        raise RuntimeError("pool is gone")

    metrics.gauge_from("claimsrag_test_broken", "broken", broken)
    body, content_type = metrics.render()
    assert content_type.startswith("text/plain")
    assert b"claimsrag_test_ok 3.0" in body
    assert b"claimsrag_test_broken NaN" in body


def test_given_a_vector_store_in_hnsw_mode_then_its_exact_fallbacks_are_a_gauge():
    from types import SimpleNamespace

    from backend.metrics import register_runtime_gauges

    hnsw_store = SimpleNamespace(vector_search_mode="hnsw", hnsw_exact_fallbacks=0)
    metrics = Metrics()
    register_runtime_gauges(metrics, SimpleNamespace(vector_store=hnsw_store))
    hnsw_store.hnsw_exact_fallbacks = 7
    assert metrics.sample("claimsrag_postgres_hnsw_exact_fallbacks") == 7.0

    exact = Metrics()
    register_runtime_gauges(exact, SimpleNamespace(vector_store=SimpleNamespace(vector_search_mode="exact")))
    assert exact.sample("claimsrag_postgres_hnsw_exact_fallbacks") is None


# --------------------------------------------------------------------------- #
# JSON logs
# --------------------------------------------------------------------------- #


@pytest.fixture
def json_logger():
    """Returns `make(name) -> (logger, stream)`; restores each logger afterwards."""
    saved = []

    def make(name):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(JsonLogFormatter())
        logger = logging.getLogger(name)
        saved.append((logger, logger.handlers, logger.propagate, logger.level))
        logger.handlers = [handler]
        logger.propagate = False
        logger.setLevel(logging.INFO)
        return logger, stream

    yield make
    for logger, handlers, propagate, level in saved:
        logger.handlers, logger.propagate = handlers, propagate
        logger.setLevel(level)


@pytest.fixture
def no_global_logging(monkeypatch):
    """create_app(LOG_FORMAT=json) would set the JSON formatter on the root
    handlers, which under pytest are the capture handlers shared by the run."""
    monkeypatch.setattr("backend.logging_setup.configure_logging", lambda *args, **kwargs: None)


def test_given_json_formatter_then_each_line_is_one_object_with_request_id_and_exception(json_logger):
    logger, stream = json_logger("claimsrag.test.json")
    logger.info("outside a request: %s", "no id")
    token = request_id_var.set("req_abc")
    try:
        logger.warning('inside "a" request')
        try:
            raise ValueError("bad\nvalue")
        except ValueError:
            logger.exception("failed")
    finally:
        request_id_var.reset(token)
    lines = stream.getvalue().splitlines()
    assert len(lines) == 3  # the traceback's newlines are escaped, not extra lines
    first, second, third = (json.loads(line) for line in lines)
    assert first == {"ts": first["ts"], "level": "INFO", "logger": "claimsrag.test.json",
                     "message": "outside a request: no id"}
    assert first["ts"].endswith("+00:00")
    assert second["request_id"] == "req_abc" and second["message"] == 'inside "a" request'
    assert third["level"] == "ERROR" and "ValueError: bad" in third["exception"]


def test_given_a_request_then_log_lines_carry_the_response_request_id(tmp_path, json_logger):
    app = _app(tmp_path)
    logger, stream = json_logger("claimsrag.test.request")

    @app.get("/_test/log")
    def log_something():  # sync: runs in a worker thread, like the real endpoints
        logger.info("handled")
        return {"ok": True}

    # The frontend is mounted at "/" and would answer first; put the test route ahead of it.
    app.router.routes.insert(0, app.router.routes.pop())

    client = TestClient(app)
    response = client.get("/_test/log", headers={"X-Request-ID": "client-chosen"})
    line = json.loads(stream.getvalue().splitlines()[0])
    assert line["request_id"] == response.headers["X-Request-ID"]
    assert line["request_id"].startswith("req_") and line["request_id"] != "client-chosen"
    assert request_id_var.get() is None


def test_given_an_unknown_http_method_then_the_method_label_is_other():
    metrics = Metrics()
    metrics.observe_http("PROPFIND-claim-123", "unmatched", 405, 0.01)
    labels = {"method": "other", "route": "unmatched", "status": "405"}
    assert metrics.sample("claimsrag_http_requests_total", labels) == 1


def test_given_json_logs_then_each_request_writes_one_line_with_route_template_and_id(
        tmp_path, json_logger, no_global_logging):
    app = _app(tmp_path, LOG_FORMAT="json")
    _logger, stream = json_logger("claimsrag.request")
    client = TestClient(app)
    response = client.get("/api/jobs/job-secret-1")
    client.get("/health/live")  # probes log at DEBUG and are not written here
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert len(lines) == 1
    line = lines[0]
    assert line["message"] == "request" and line["route"] == "/api/jobs/{job_id}"
    assert line["method"] == "GET" and line["status"] == response.status_code
    assert line["request_id"] == response.headers["X-Request-ID"]
    assert isinstance(line["duration_ms"], float)
    assert "job-secret-1" not in stream.getvalue()


def test_given_extra_fields_then_they_cannot_replace_the_formatter_keys(json_logger):
    logger, stream = json_logger("claimsrag.test.fields")
    logger.info("kept", extra={"fields": {"message": "replaced", "level": "X", "route": "/a"}})
    line = json.loads(stream.getvalue())
    assert line["message"] == "kept" and line["level"] == "INFO" and line["route"] == "/a"


def test_given_json_format_then_configure_logging_sets_the_formatter_once():
    from backend.logging_setup import configure_logging

    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers, root.level
    plain = logging.StreamHandler(io.StringIO())
    root.handlers = [plain]
    try:
        configure_logging("INFO", "text")
        assert not isinstance(plain.formatter, JsonLogFormatter)
        configure_logging("INFO", "json")
        first = plain.formatter
        configure_logging("INFO", "json")
        assert isinstance(first, JsonLogFormatter) and plain.formatter is first
        assert root.handlers == [plain]
        root.handlers = []
        configure_logging("INFO", "json")
        assert len(root.handlers) == 1 and isinstance(root.handlers[0].formatter, JsonLogFormatter)
    finally:
        root.handlers = saved_handlers
        root.setLevel(saved_level)
