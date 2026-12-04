"""OpenTelemetry tracing (2026-12-04).

One `Tracing` object per app holds its own `TracerProvider`; nothing is set on
OpenTelemetry's process-global provider, so several apps in one process (the
test suite) never share or fight over one. The HTTP middleware opens a server
span per request and binds the app's `Tracing` to a context variable, and
`metrics.stage()` opens a child span for every timed pipeline step, so a step
is measured and traced by the same line of code.

The ingestion worker is not a request: it opens a consumer span per queued
message (`start_job`). An upload request leaves its `traceparent` on the
message it queues, so the worker's span, and the fetch, parse and index steps
under it, belong to the same trace as the upload.

The OpenTelemetry SDK and exporter are imported inside `Tracing.__init__`,
never at module top: with `TRACING_ENABLED=false` (the default) they are not
loaded, no exporter thread exists and every function here is a no-op. (The
small `opentelemetry-api` package is loaded either way; FastAPI imports it.)

FastAPI 0.165+ has its own OpenTelemetry integration. `create_app` switches
it off, because its server span carries the raw `url.path` and `url.query`
and its log signal exports exception messages; see the note there.

Exporter, sampler and resource are configured by the standard OpenTelemetry
environment variables (`OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_HEADERS`,
`OTEL_TRACES_SAMPLER`, `OTEL_SERVICE_NAME`, ...), read by the SDK itself.

What a span may carry, because spans leave the process:

* the HTTP method, the route template, the status code, the request id, the
  step name and its outcome; for a queued job, its action, its outcome and
  its job id (a random id this application minted);
* never a tenant, subject, claim id, filename, query, document text or model
  output, and never an exception message or stack trace (those can quote
  request data): a failed span records the exception's type name only.
"""
from __future__ import annotations

import os
from contextvars import ContextVar
from typing import Any, AsyncIterator, Mapping, MutableMapping

SERVICE_NAME = "claimsrag"

_current: ContextVar["Tracing | None"] = ContextVar("claimsrag_tracing", default=None)


class Tracing:
    def __init__(self, *, trust_incoming: bool = False, exporter: Any = None, batch: bool = True):
        """`exporter` defaults to OTLP over HTTP, configured from the
        environment. `batch=False` exports each span as it ends (tests)."""
        from opentelemetry import context, trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

        if exporter is None:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            exporter = OTLPSpanExporter()
        named = os.environ.get("OTEL_SERVICE_NAME") or "service.name=" in os.environ.get("OTEL_RESOURCE_ATTRIBUTES", "")
        resource = Resource.create({} if named else {"service.name": SERVICE_NAME})
        # sampler=None: the SDK reads OTEL_TRACES_SAMPLER / OTEL_TRACES_SAMPLER_ARG
        # (default parentbased_always_on). shutdown_on_exit=False: the app's
        # lifespan calls shutdown(), which flushes the batch.
        self._provider = TracerProvider(resource=resource, shutdown_on_exit=False)
        self._provider.add_span_processor(BatchSpanProcessor(exporter) if batch else SimpleSpanProcessor(exporter))
        self._tracer = self._provider.get_tracer(SERVICE_NAME)
        self._trust_incoming = trust_incoming
        self._context = context
        self._trace = trace
        # W3C trace context only. The default global propagator also carries
        # baggage, which would forward client-chosen key/values to the LLM server.
        self._propagator = TraceContextTextMapPropagator()

    # -- request span ------------------------------------------------------ #

    def start_request(self, method: str, headers: Mapping[str, str]):
        """Opens the server span and makes it current. Returns a handle for
        `finish_request`. A client's `traceparent` is honoured only when
        TRACING_TRUST_INCOMING is set: otherwise any caller could pick the
        trace id and, with a parent-based sampler, force every request of
        theirs to be sampled."""
        parent = self._context.Context()
        if self._trust_incoming:
            parent = self._propagator.extract(headers, context=parent)
        span = self._tracer.start_span(
            method, context=parent, kind=self._trace.SpanKind.SERVER,
            attributes={"http.request.method": method},
        )
        token = self._context.attach(self._trace.set_span_in_context(span, parent))
        return span, token

    def finish_request(self, handle, *, method: str, route: str, status: int, request_id: str, end: bool) -> None:
        """Records the outcome and stops the span being current. `end=False`
        leaves the span open for `end_after_body`."""
        span, token = handle
        self._context.detach(token)
        span.update_name(method if route == "unmatched" else f"{method} {route}")
        if route != "unmatched":
            span.set_attribute("http.route", route)
        span.set_attribute("http.response.status_code", status)
        span.set_attribute("claimsrag.request_id", request_id)
        if status >= 500:
            span.set_status(self._trace.Status(self._trace.StatusCode.ERROR))
        if end:
            span.end()

    async def end_after_body(self, handle, body: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        """Wraps a response body so the server span ends when the last byte
        is sent (or the client goes away), not when the headers are. A
        streamed chat answer would otherwise be a 50 ms span with a 20 s child."""
        span, _token = handle
        try:
            async for chunk in body:
                yield chunk
        finally:
            span.end()

    # -- background job spans (the ingestion worker) ------------------------ #

    def start_job(self, name: str, traceparent: str | None = None):
        """Opens a consumer span for one unit of queued work and makes it
        current. Returns a handle for `end_job`.

        `traceparent` is the one the enqueuing request left on the message.
        It is honoured without TRACING_TRUST_INCOMING: that setting is about
        HTTP clients, and the message was written by this application (anyone
        who can write to the queue can already do far more than pick a trace
        id). A missing or malformed value starts a new trace."""
        parent = self._context.Context()
        if traceparent:
            parent = self._propagator.extract({"traceparent": str(traceparent)}, context=parent)
        span = self._tracer.start_span(name, context=parent, kind=self._trace.SpanKind.CONSUMER)
        token = self._context.attach(self._trace.set_span_in_context(span, parent))
        return span, token

    def end_job(self, handle, *, outcome: str, attributes: Mapping[str, str] | None = None,
                error_type: str | None = None) -> None:
        """Ends a job span. `error_type` (an exception's type name, never its
        message) marks the span as failed."""
        span, token = handle
        self._context.detach(token)
        span.set_attribute("claimsrag.outcome", outcome)
        for key, value in (attributes or {}).items():
            span.set_attribute(key, value)
        if error_type is not None:
            span.set_status(self._trace.Status(self._trace.StatusCode.ERROR, error_type))
        span.end()

    # -- pipeline step spans (driven by metrics.stage) ---------------------- #

    def start_stage(self, name: str, detached: bool):
        """Opens a child of the current span. `detached=True` does not make it
        current: a generator's steps can run in different contexts (a streamed
        body is advanced by a different worker thread each time), and a span
        made current in one could not be reset from another."""
        span = self._tracer.start_span(name, attributes={"claimsrag.stage": name})
        token = None if detached else self._context.attach(self._trace.set_span_in_context(span))
        return span, token

    def end_stage(self, handle, outcome: str, error_type: str | None) -> None:
        span, token = handle
        if token is not None:
            self._context.detach(token)
        span.set_attribute("claimsrag.outcome", outcome)
        if outcome == "error":
            span.set_status(self._trace.Status(self._trace.StatusCode.ERROR, error_type))
        span.end()

    # -- propagation and log correlation ----------------------------------- #

    def inject(self, headers: MutableMapping[str, str]) -> None:
        self._propagator.inject(headers)

    def ids(self) -> tuple[str, str] | None:
        span_context = self._trace.get_current_span().get_span_context()
        if not span_context.is_valid:
            return None
        return format(span_context.trace_id, "032x"), format(span_context.span_id, "016x")

    def shutdown(self) -> None:
        self._provider.shutdown()


def bind(tracing: "Tracing | None"):
    return _current.set(tracing)


def unbind(token) -> None:
    _current.reset(token)


def current() -> "Tracing | None":
    return _current.get()


def inject_headers(headers: MutableMapping[str, str]) -> MutableMapping[str, str]:
    """Adds `traceparent` for the current span to an outgoing request's
    headers, so the receiving server's spans join this trace. Does nothing
    outside a traced request."""
    tracing = _current.get()
    if tracing is not None:
        tracing.inject(headers)
    return headers


def current_traceparent() -> str | None:
    """The W3C `traceparent` of the current span, to leave on a queued message
    so the worker's spans join this trace. None outside a traced request."""
    return inject_headers({}).get("traceparent")


def current_ids() -> tuple[str, str] | None:
    """(trace_id, span_id) of the current span as hex, for log lines."""
    tracing = _current.get()
    return tracing.ids() if tracing is not None else None
