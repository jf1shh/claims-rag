"""Request-log hygiene: applies the configured log level once at startup,
strips PII-adjacent path segments from uvicorn's access log, and (LOG_FORMAT=json)
emits one JSON object per line carrying the request id."""
from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from datetime import datetime, timezone

from backend.tracing import current_ids as current_trace_ids

# Set by the HTTP middleware for the life of a request; None outside one.
request_id_var: ContextVar[str | None] = ContextVar("claimsrag_request_id", default=None)

_REDACT_PREFIXES = (
    "/api/documents/content/",
    "/api/documents/download/",
    "/api/documents/claim/",
    "/api/claims/",
)


class RedactDocumentPathsFilter(logging.Filter):
    """Uvicorn's access logger logs the request target as a %-style arg tuple
    (client_addr, method, full_path, http_version, status_code). Filenames
    carry claimant surnames and claim ids are PII-adjacent, so the path
    segment after each of ``_REDACT_PREFIXES`` is replaced with
    ``<redacted>``; the query string is dropped outright since it can hold
    the same identifiers."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) < 3 or not isinstance(args[2], str):
            return True
        path = args[2].split("?", 1)[0]
        for prefix in _REDACT_PREFIXES:
            if path.startswith(prefix):
                path = prefix + "<redacted>"
                break
        record.args = (*args[:2], path, *args[3:])
        return True


class JsonLogFormatter(logging.Formatter):
    """One JSON object per line: `ts` (UTC, ISO 8601), `level`, `logger`,
    `message`, plus `request_id` inside a request, `trace_id` and `span_id`
    inside a traced one, `exception` when the
    record carries one, and the keys of `extra={"fields": {...}}` when the
    call site passed them (they cannot replace the keys above). The message
    and fields are whatever the call site logged; this formatter adds no
    request data of its own. A log pipeline can then join application lines,
    the `claimsrag.request` line and the audit log on `request_id`. Uvicorn
    writes its own access line after the request context has ended, so that
    line carries no id."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = request_id_var.get()
        if request_id:
            payload["request_id"] = request_id
        trace_ids = current_trace_ids()
        if trace_ids:
            payload["trace_id"], payload["span_id"] = trace_ids
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            for key, value in fields.items():
                payload.setdefault(str(key), value)
        return json.dumps(payload, ensure_ascii=False, default=str)


_JSON_LOGGERS = ("", "uvicorn", "uvicorn.error", "uvicorn.access")


def configure_logging(log_level: str, log_format: str = "text") -> None:
    """Applies LOG_LEVEL to the root logger and attaches the redaction filter
    to uvicorn's access logger. With LOG_FORMAT=json, also sets the JSON
    formatter on the root and uvicorn handlers (adding a stderr handler to the
    root logger when it has none). Idempotent, so repeated app creation
    doesn't stack duplicate filters or handlers."""
    logging.getLogger().setLevel(log_level)
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactDocumentPathsFilter) for f in access_logger.filters):
        access_logger.addFilter(RedactDocumentPathsFilter())
    if log_format != "json":
        return
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(logging.StreamHandler())
    for name in _JSON_LOGGERS:
        for handler in logging.getLogger(name).handlers:
            if not isinstance(handler.formatter, JsonLogFormatter):
                handler.setFormatter(JsonLogFormatter())
