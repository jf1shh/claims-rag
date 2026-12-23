"""Prometheus metrics (2026-12-04).

One `Metrics` object per app holds its own `CollectorRegistry`, so building
several apps in one process (the test suite does) never collides on metric
names, and nothing is registered on prometheus_client's global registry.

Instrumented code does not take a `Metrics` argument. The HTTP middleware
binds the app's instance to a context variable for the request, and code deep
in the pipeline wraps a step in `with stage("rerank"):`. Starlette copies the
context into the worker thread that runs a sync endpoint, so the binding
follows the request. Outside a request (the ingestion worker thread, scripts,
unit tests) `stage()` does nothing.

Label rules, because these values leave the process and a label per distinct
value is a new time series:

* never a tenant, subject, claim id, filename, query or model output;
* `route` is the matched route template (`/api/jobs/{job_id}`), never the
  path the client sent;
* every other label value comes from a fixed set in code. `_label()` maps
  anything unexpected to "other".
"""
from __future__ import annotations

import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator

from backend import tracing as tracing_module

# Seconds. Retrieval sits in the tens of milliseconds, reranking in the
# hundreds, LLM synthesis in the tens of seconds (CHAT_DEADLINE_SECONDS is 180).
_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0)

_HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})

_LABEL_VALUE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

_current: ContextVar["Metrics | None"] = ContextVar("claimsrag_metrics", default=None)


def _label(value: Any) -> str:
    """A label value from code (`not_found`, `llm_synthesis`) is passed through;
    anything that is not a short lowercase identifier (a filename, a claim id,
    a sentence, None) becomes "other", so a bug cannot turn request data into
    a metric label."""
    text = str(value) if value is not None else ""
    return text if _LABEL_VALUE.match(text) else "other"


class Metrics:
    def __init__(self):
        from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

        self.registry = CollectorRegistry()
        self._gauge_type = Gauge
        self.http_requests = Counter(
            "claimsrag_http_requests", "HTTP requests by matched route template and status code.",
            ["method", "route", "status"], registry=self.registry,
        )
        self.http_duration = Histogram(
            "claimsrag_http_request_duration_seconds",
            "Time until the response headers were produced (for a stream, time to the first byte).",
            ["method", "route"], buckets=_DURATION_BUCKETS, registry=self.registry,
        )
        self.http_in_flight = Gauge(
            "claimsrag_http_requests_in_flight", "HTTP requests currently being handled.", registry=self.registry
        )
        self.stage_duration = Histogram(
            "claimsrag_stage_duration_seconds",
            "Duration of one pipeline step (retrieval, rerank, an LLM call) inside a request.",
            ["stage", "outcome"], buckets=_DURATION_BUCKETS, registry=self.registry,
        )
        self.audited_actions = Counter(
            "claimsrag_audited_actions", "Audited actions by event and outcome (the audit log's own vocabulary).",
            ["event", "outcome"], registry=self.registry,
        )
        self.answer_checks = Counter(
            "claimsrag_answer_check_actions",
            "Answers on which a post-generation check acted (guard, provenance) or found a conflict.",
            ["check", "action"], registry=self.registry,
        )
        self.rejections = Counter(
            "claimsrag_request_rejections",
            "Requests refused before work started: rate_limit (429), principal_concurrency (429), "
            "tenant_concurrency (503), capacity (503).",
            ["reason"], registry=self.registry,
        )
        self.audit_failures = Counter(
            "claimsrag_audit_write_failures", "Audit events that could not be written.", registry=self.registry
        )

    # -- recording -------------------------------------------------------- #

    def observe_http(self, method: str, route: str, status: int, seconds: float) -> None:
        # The method token is client input (a server accepts any token), so it
        # is held to the known set like every other label.
        method = method if method in _HTTP_METHODS else "other"
        self.http_requests.labels(method=method, route=route, status=str(status)).inc()
        self.http_duration.labels(method=method, route=route).observe(seconds)

    def observe_stage(self, name: str, seconds: float, outcome: str = "ok") -> None:
        self.stage_duration.labels(stage=_label(name), outcome=_label(outcome)).observe(seconds)

    def count_audited_action(self, event: str, fields: dict[str, Any]) -> None:
        self.audited_actions.labels(event=_label(event), outcome=_label(fields.get("outcome", "completed"))).inc()
        if fields.get("guard_action"):
            self.answer_checks.labels(check="guard", action=_label(fields["guard_action"])).inc()
        if fields.get("provenance_action"):
            self.answer_checks.labels(check="provenance", action=_label(fields["provenance_action"])).inc()
        if fields.get("conflict_disagreement"):
            self.answer_checks.labels(check="conflict", action="disagreement").inc()

    def count_rejection(self, reason: str) -> None:
        self.rejections.labels(reason=_label(reason)).inc()

    def gauge_from(self, name: str, documentation: str, read: Callable[[], float]) -> None:
        """Registers a gauge whose value is read at scrape time. A reader that
        raises reports NaN for that scrape instead of failing the endpoint."""

        def safe() -> float:
            try:
                return float(read())
            except Exception:
                return float("nan")

        self._gauge_type(name, documentation, registry=self.registry).set_function(safe)

    # -- exposition ------------------------------------------------------- #

    def render(self) -> tuple[bytes, str]:
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

        return generate_latest(self.registry), CONTENT_TYPE_LATEST

    def sample(self, name: str, labels: dict[str, str] | None = None) -> float | None:
        """Current value of one sample (tests and ad-hoc inspection)."""
        return self.registry.get_sample_value(name, labels or {})


def bind(metrics: "Metrics | None"):
    """Makes `metrics` the target of `stage()` for the current context.
    Returns the token for `unbind`."""
    return _current.set(metrics)


def unbind(token) -> None:
    _current.reset(token)


def current() -> "Metrics | None":
    return _current.get()


@contextmanager
def stage(name: str, *, detached: bool = False) -> Iterator[None]:
    """Times the block as pipeline step `name` on the request's metrics and,
    when the request is traced, wraps it in a span of the same name. Records
    outcome "error" when the block raises ("cancelled" when a streaming
    block's consumer goes away), and re-raises. Does nothing when neither a
    metrics nor a tracing object is bound.

    Pass `detached=True` when the block is inside a generator: see
    `Tracing.start_stage`."""
    metrics = _current.get()
    tracing = tracing_module.current()
    if metrics is None and tracing is None:
        yield
        return
    name = _label(name)
    span = tracing.start_stage(name, detached) if tracing is not None else None
    started = time.perf_counter()
    outcome = "ok"
    error_type = None
    try:
        yield
    except GeneratorExit:
        # A streaming step whose consumer went away (client disconnect).
        outcome = "cancelled"
        raise
    except BaseException as exc:
        outcome = "error"
        error_type = type(exc).__name__
        raise
    finally:
        if metrics is not None:
            metrics.observe_stage(name, time.perf_counter() - started, outcome)
        if span is not None:
            tracing.end_stage(span, outcome, error_type)


def timed(name: str):
    """Decorator form of `stage()` for a whole function or method."""

    def decorate(function):
        from functools import wraps

        @wraps(function)
        def wrapper(*args, **kwargs):
            with stage(name):
                return function(*args, **kwargs)

        return wrapper

    return decorate


def register_runtime_gauges(metrics: Metrics, runtime) -> None:
    """Scrape-time gauges read from long-lived runtime objects. Each is
    registered only when the object that backs it exists in this profile."""
    worker = getattr(runtime, "_ingestion_worker", None)
    if worker is not None and callable(getattr(worker, "stats", None)):
        from backend.ingestion_worker import STATS_FIELDS

        for field in STATS_FIELDS:
            metrics.gauge_from(
                f"claimsrag_ingestion_worker_{field}",
                f"Ingestion worker counter '{field}' since this process started.",
                lambda field=field: worker.stats()[field],
            )

    reranker = getattr(runtime, "_reranker", None)
    local = getattr(reranker, "_fallback", reranker)  # FallbackReranker wraps the local one
    if callable(getattr(local, "stats", None)):
        for field, doc in (
            ("submitted_requests", "Rerank requests submitted to the local batcher."),
            ("dispatched_batches", "Rerank batches run by the local batcher."),
            ("overload_rejections", "Rerank requests rejected because the batch queue was full."),
            ("batch_failures", "Rerank batches that raised."),
        ):
            metrics.gauge_from(
                f"claimsrag_reranker_{field}", doc, lambda field=field: local.stats()[field]
            )

    # With several tenants there is a limiter and a store for each. The gauges add them up and
    # never say which tenant a number came from.
    scopes = [runtime, *(getattr(runtime, "tenant_scopes", None) or {}).values()]

    if hasattr(getattr(runtime, "_rate_limiter", None), "fallback_checks"):
        metrics.gauge_from(
            "claimsrag_rate_limit_fallback_checks",
            "Rate-limit checks answered by the per-node fallback because the shared store was unreachable.",
            lambda: sum(scope._rate_limiter.fallback_checks for scope in scopes),
        )

    vector_store = getattr(runtime, "vector_store", None)
    if getattr(vector_store, "vector_search_mode", None) == "hnsw":
        metrics.gauge_from(
            "claimsrag_postgres_hnsw_exact_fallbacks",
            "Searches in HNSW mode answered by the exact scan because the index scan came back short.",
            lambda: sum(scope.vector_store.hnsw_exact_fallbacks for scope in scopes),
        )

    for label, owner, attribute in (
        ("state", getattr(runtime, "_state_pool", None), "_pool"),
        ("vector_store", getattr(runtime, "vector_store", None), "_pool"),
    ):
        owner = getattr(owner, "_shared_pool", None) or owner
        if owner is None or not hasattr(owner, attribute):
            continue
        for stat, doc in (
            ("pool_size", "Open connections in the pool."),
            ("pool_available", "Idle connections in the pool."),
            ("requests_waiting", "Callers waiting for a connection."),
        ):
            metrics.gauge_from(
                f"claimsrag_postgres_{label}_{stat}",
                f"{doc} ({label} pool; 0 until the pool is first used.)",
                lambda owner=owner, attribute=attribute, stat=stat: _pool_stat(owner, attribute, stat),
            )


def _pool_stat(owner, attribute: str, stat: str) -> float:
    pool = getattr(owner, attribute, None)
    if pool is None:
        return 0.0
    return float(pool.get_stats().get(stat, 0))
