"""Where structured claim records come from (`CLAIMS_SOURCE`).

The router grounds claim-scoped answers in a structured claim record (insured, vehicle,
estimate lines, supplements) and in the evidence the claims tools compute from (policy period,
liability facts, SIU findings). Until 2026-12-04 both were the synthetic demo data in
`backend/agentic_router.py`, in every environment. This module puts them behind one interface:

* ``demo``  the synthetic claims (development and test default; refused in production);
* ``file``  a JSON file an integration job writes: ``{"claims": [...], "evidence": {...}}``;
* ``http``  a claims-system adapter that speaks the small REST contract documented in
            `docs/operations/claims-source.md`;
* ``none``  no structured records: every claim is document-only.

Records from ``file`` and ``http`` are outside data. They are validated, bounded and cleaned
before the router sees them, because their text is rendered into model prompts and into
answers: control characters and tag delimiters are removed and instruction-like sentences are
dropped by the same sanitizer the retrieved excerpts go through.

A claims system that cannot be reached raises `ClaimsSourceUnavailable`; the API answers 503
rather than answering a claim question without the claim record.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

logger = logging.getLogger(__name__)

VALID_SOURCES = ("demo", "file", "http", "none")

MAX_TEXT = 300          # one field of a claim record
MAX_EVIDENCE_TEXT = 600  # one string inside the evidence tree
MAX_LINES = 500         # estimate or supplement lines on one claim
MAX_NODES = 5000        # values in one evidence tree
MAX_DEPTH = 8
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f  ]+")
_SPACES = re.compile(r"\s+")
_TEXT_FIELDS = ("status", "insured", "vehicle", "facility", "plan", "deductible")
_LINE_FIELDS = ("cat", "op", "rate", "qty")


class ClaimsSourceError(RuntimeError):
    """A claim record or source configuration that cannot be used."""


class ClaimsSourceUnavailable(ClaimsSourceError):
    """The claims system did not answer (or answered with something unusable)."""


# ---------------------------------------------------------------------------
# Validation of outside records
# ---------------------------------------------------------------------------

def _clean_text(value: Any, limit: int, field: str) -> str:
    if not isinstance(value, str):
        raise ClaimsSourceError(f"{field} must be a string")
    text = _SPACES.sub(" ", _CONTROL.sub(" ", value)).strip()
    # The record is rendered inside a Markdown table and next to tag-delimited sources.
    text = text.replace("<", "(").replace(">", ")").replace("|", "/")
    if len(text) > limit:
        raise ClaimsSourceError(f"{field} is longer than {limit} characters")
    from backend.prompt_defense import sanitize

    result = sanitize(text)
    if result.removed:
        logger.warning("claims source: removed instruction-like text from %s", field)
    return result.text


def _money_text(value: Any, field: str) -> str:
    """A money field as the display string the record carries ("$4,850"). Numbers are accepted
    and formatted, so a claims system does not have to pre-format amounts."""
    from backend import claims_tools as ct

    if isinstance(value, bool) or value is None:
        raise ClaimsSourceError(f"{field} must be an amount")
    if isinstance(value, (int, float, Decimal)):
        return ct.fmt(ct.money(value))
    text = _clean_text(value, 40, field)
    try:
        ct.money(text)
    except ValueError as exc:
        raise ClaimsSourceError(f"{field} has no amount") from exc
    return text


def loads(text: str | bytes) -> Any:
    """JSON with fractions as `Decimal`, which is what the claims tools do their arithmetic in
    (a float fault share would not multiply with a `Decimal` amount)."""
    return json.loads(text, parse_float=Decimal)


def clean_tree(value: Any, field: str = "evidence") -> Any:
    """A JSON value with every string cleaned and the whole tree bounded."""
    budget = [MAX_NODES]

    def walk(node: Any, depth: int, path: str) -> Any:
        budget[0] -= 1
        if budget[0] < 0:
            raise ClaimsSourceError(f"{field} has more than {MAX_NODES} values")
        if depth > MAX_DEPTH:
            raise ClaimsSourceError(f"{field} is nested deeper than {MAX_DEPTH} levels")
        if node is None or isinstance(node, (bool, int, float, Decimal)):
            return node
        if isinstance(node, str):
            return _clean_text(node, MAX_EVIDENCE_TEXT, path)
        if isinstance(node, list):
            return [walk(item, depth + 1, path) for item in node]
        if isinstance(node, dict):
            out = {}
            for key, item in node.items():
                clean_key = _clean_text(str(key), MAX_TEXT, path)
                out[clean_key] = walk(item, depth + 1, f"{path}.{clean_key}"[:120])
            return out
        raise ClaimsSourceError(f"{path} holds a value that is not JSON")

    return walk(value, 0, field)


def _clean_line(raw: Any, field: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ClaimsSourceError(f"{field} must be an object")
    line: dict[str, Any] = {name: _clean_text(raw.get(name), MAX_TEXT, f"{field}.{name}") for name in _LINE_FIELDS}
    line["total"] = _money_text(raw.get("total"), f"{field}.total")
    for name, item in raw.items():  # optional facts the tools read (part, wear, ...)
        if name not in line:
            line[_clean_text(str(name), 40, field)] = clean_tree(item, f"{field}.{name}"[:120])
    return line


def _clean_lines(raw: Any, field: str) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise ClaimsSourceError(f"{field} must be a list")
    if len(raw) > MAX_LINES:
        raise ClaimsSourceError(f"{field} has more than {MAX_LINES} lines")
    return [_clean_line(line, f"{field}[{index}]") for index, line in enumerate(raw)]


def validate_claim(raw: Any, *, tenant_id: str | None = None, require_tenant: bool = False) -> dict[str, Any]:
    """The claim record the router and `/api/claims` use, or `ClaimsSourceError`.

    Unknown top-level fields are dropped. ``tenant_id``, when the record carries one, must be
    the tenant this source belongs to. With ``require_tenant`` the record must carry one.
    """
    from backend.claim_purge import validate_claim_id

    if not isinstance(raw, dict):
        raise ClaimsSourceError("a claim record must be an object")
    claim_id = raw.get("id")
    try:
        validate_claim_id(claim_id)
    except ValueError as exc:
        raise ClaimsSourceError(f"claim id: {exc}") from exc
    if claim_id != claim_id.strip() or "<" in claim_id or ">" in claim_id:
        raise ClaimsSourceError("claim id must not contain angle brackets or surrounding spaces")
    record_tenant = raw.get("tenant_id")
    if record_tenant is not None and tenant_id is not None and record_tenant != tenant_id:
        raise ClaimsSourceError("claim record belongs to a different tenant")
    if record_tenant is None and require_tenant:
        raise ClaimsSourceError("claim record names no tenant_id, which a deployment serving several tenants needs")

    claim: dict[str, Any] = {"id": claim_id}
    for name in _TEXT_FIELDS:
        claim[name] = _clean_text(raw.get(name), MAX_TEXT, name)
    claim["totalEst"] = _money_text(raw.get("totalEst"), "totalEst")
    endorsements = raw.get("endorsements", [])
    if not isinstance(endorsements, list) or len(endorsements) > 100:
        raise ClaimsSourceError("endorsements must be a list of at most 100 names")
    claim["endorsements"] = [_clean_text(item, MAX_TEXT, "endorsements") for item in endorsements]
    claim["estimate"] = _clean_lines(raw.get("estimate"), "estimate")
    if raw.get("supplements") is not None:
        supplements = raw["supplements"]
        if not isinstance(supplements, list) or len(supplements) > 50:
            raise ClaimsSourceError("supplements must be a list of at most 50 supplements")
        claim["supplements"] = []
        for index, supplement in enumerate(supplements):
            if not isinstance(supplement, dict):
                raise ClaimsSourceError(f"supplements[{index}] must be an object")
            cleaned = clean_tree({k: v for k, v in supplement.items() if k != "lines"}, f"supplements[{index}]")
            cleaned["lines"] = _clean_lines(supplement.get("lines", []), f"supplements[{index}].lines")
            claim["supplements"].append(cleaned)
    if raw.get("assignees") is not None:
        assignees = raw["assignees"]
        if not isinstance(assignees, list) or len(assignees) > 200:
            raise ClaimsSourceError("assignees must be a list of at most 200 subjects")
        claim["assignees"] = [_clean_text(item, 256, "assignees") for item in assignees]
    return claim


def public_claim(claim: dict[str, Any]) -> dict[str, Any]:
    """The record as `/api/claims` serves it: who else is assigned is not the caller's business."""
    return {name: value for name, value in claim.items() if name != "assignees"}


def _askable(claim_id: Any) -> bool:
    """Whether an id from a request may be sent to the claims system as a URL path segment.
    An id no record could carry is simply unknown; "." and ".." would be folded into the
    path by the HTTP client."""
    from backend.claim_purge import validate_claim_id

    try:
        validate_claim_id(claim_id)
    except ValueError:
        return False
    return claim_id not in {".", ".."} and claim_id == claim_id.strip()


def _photos(evidence: dict[str, Any]) -> list[Any]:
    fraud = evidence.get("fraud") if isinstance(evidence, dict) else None
    scene = fraud.get("scene") if isinstance(fraud, dict) else None
    photos = scene.get("photos") if isinstance(scene, dict) else None
    return photos if isinstance(photos, list) else []


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

class ClaimsSource:
    """Read access to claim records. Subclasses fill in the four lookups."""

    name = "none"

    def list_claims(self) -> list[dict[str, Any]]:
        """The claims queue for this tenant."""
        return []

    def get(self, claim_id: str | None) -> dict[str, Any] | None:
        """One claim record, or None when the source has no record for the id."""
        return None

    def evidence(self, claim_id: str) -> dict[str, Any]:
        """The facts the claims tools compute from; empty when there are none."""
        return {}

    def related_claims(self, claim_id: str) -> list[dict[str, Any]]:
        """Other claims whose invoice photos the duplicate-invoice check compares against:
        ``[{"claim_id": ..., "photos": [...]}]``."""
        return []

    def assignees(self, claim_id: str) -> frozenset[str] | None:
        """Subjects assigned to the claim, or None when the source does not say."""
        claim = self.get(claim_id)
        if claim is None or "assignees" not in claim:
            return None
        return frozenset(claim["assignees"])

    def status(self, claim_id: str | None) -> str | None:
        claim = self.get(claim_id) if claim_id else None
        return claim.get("status") if claim else None

    def close(self) -> None:
        return None


class NoClaimsSource(ClaimsSource):
    name = "none"


class DemoClaimsSource(ClaimsSource):
    """The synthetic claims in `backend/agentic_router.py`. Read at call time, so a test that
    patches `CLAIMS_DATA` or `CLAIM_EVIDENCE` there is seen here."""

    name = "demo"

    @staticmethod
    def _module():
        from backend import agentic_router

        return agentic_router

    def list_claims(self) -> list[dict[str, Any]]:
        return list(self._module().CLAIMS_DATA)

    def get(self, claim_id: str | None) -> dict[str, Any] | None:
        return next((claim for claim in self._module().CLAIMS_DATA if claim["id"] == claim_id), None)

    def evidence(self, claim_id: str) -> dict[str, Any]:
        return self._module().CLAIM_EVIDENCE.get(claim_id, {})

    def related_claims(self, claim_id: str) -> list[dict[str, Any]]:
        module = self._module()
        return [{"claim_id": other["id"], "photos": _photos(module.CLAIM_EVIDENCE.get(other["id"], {}))}
                for other in module.CLAIMS_DATA if other["id"] != claim_id]


def _parse_document(document: Any, tenant_id: str | None) -> tuple[dict[str, dict], dict[str, dict]]:
    if not isinstance(document, dict) or not isinstance(document.get("claims"), list):
        raise ClaimsSourceError('the claims file must be an object with a "claims" list')
    claims: dict[str, dict] = {}
    for index, raw in enumerate(document["claims"]):
        try:
            claim = validate_claim(raw, tenant_id=tenant_id)
        except ClaimsSourceError as exc:
            raise ClaimsSourceError(f"claims[{index}]: {exc}") from exc
        if claim["id"] in claims:
            raise ClaimsSourceError(f"claims[{index}]: duplicate claim id")
        claims[claim["id"]] = claim
    raw_evidence = document.get("evidence", {})
    if not isinstance(raw_evidence, dict):
        raise ClaimsSourceError('"evidence" must be an object keyed by claim id')
    evidence: dict[str, dict] = {}
    for claim_id, tree in raw_evidence.items():
        if claim_id not in claims:
            raise ClaimsSourceError("evidence names a claim that is not in the file")
        if not isinstance(tree, dict):
            raise ClaimsSourceError("evidence for a claim must be an object")
        evidence[claim_id] = clean_tree(tree)
    return claims, evidence


class FileClaimsSource(ClaimsSource):
    """Claims from a JSON file. The file is read at startup (a bad file stops the start) and
    again when it changes; a bad replacement is logged and the last good copy stays in use."""

    name = "file"

    def __init__(self, path: str | Path, *, tenant_id: str | None = None, recheck_seconds: float = 5.0,
                 clock: Callable[[], float] = time.monotonic):
        self._path = Path(path).expanduser()
        self._tenant_id = tenant_id
        self._recheck_seconds = recheck_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._stamp: tuple[int, int] | None = None
        self._claims: dict[str, dict] = {}
        self._evidence: dict[str, dict] = {}
        self._load()
        self._next_check = self._clock() + self._recheck_seconds

    def _load(self) -> None:
        stat = self._path.stat()
        if stat.st_size > MAX_RESPONSE_BYTES:
            raise ClaimsSourceError(f"the claims file is larger than {MAX_RESPONSE_BYTES} bytes")
        try:
            document = loads(self._path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ClaimsSourceError("the claims file is not valid JSON") from exc
        self._claims, self._evidence = _parse_document(document, self._tenant_id)
        self._stamp = (stat.st_mtime_ns, stat.st_size)

    def _refresh(self) -> None:
        with self._lock:
            now = self._clock()
            if now < self._next_check:
                return
            self._next_check = now + self._recheck_seconds
            try:
                stat = self._path.stat()
                if (stat.st_mtime_ns, stat.st_size) == self._stamp:
                    return
                self._load()
                logger.info("claims file reloaded: %d claims", len(self._claims))
            except (OSError, ClaimsSourceError) as exc:
                logger.error("claims file could not be reloaded (%s); keeping the last good copy: %s",
                             type(exc).__name__, exc)

    def list_claims(self) -> list[dict[str, Any]]:
        self._refresh()
        return list(self._claims.values())

    def get(self, claim_id: str | None) -> dict[str, Any] | None:
        self._refresh()
        return self._claims.get(claim_id) if claim_id else None

    def evidence(self, claim_id: str) -> dict[str, Any]:
        self._refresh()
        return self._evidence.get(claim_id, {})

    def related_claims(self, claim_id: str) -> list[dict[str, Any]]:
        self._refresh()
        return [{"claim_id": other, "photos": _photos(self._evidence.get(other, {}))}
                for other in self._claims if other != claim_id]


class HttpClaimsSource(ClaimsSource):
    """Claims from a claims-system adapter over HTTP.

    ``GET {base}/claims?limit=N``   -> ``{"claims": [claim, ...]}``
    ``GET {base}/claims/{id}``      -> ``{"claim": {...}, "evidence": {...}, "related_claims": [...]}``
                                       or 404 when the system has no such claim.

    Every request carries ``Authorization: Bearer <token>`` (when a token is configured) and
    ``X-Tenant-ID``. Answers are cached for ``cache_seconds``. When a refresh fails, a cached
    answer no older than ``stale_seconds`` is served instead, so a claims-system blip does not
    fail a request that is already running; past that the source raises
    `ClaimsSourceUnavailable`. Redirects are not followed.
    """

    name = "http"
    _MAX_CACHED = 2048

    def __init__(self, base_url: str, *, tenant_id: str, token: str | None = None, timeout_seconds: float = 5.0,
                 cache_seconds: float = 30.0, stale_seconds: float = 300.0, max_claims: int = 500,
                 session: Any | None = None, clock: Callable[[], float] = time.monotonic,
                 require_tenant: bool = False):
        self._base_url = base_url.rstrip("/")
        self._tenant_id = tenant_id
        # With several tenants behind one claims system, an adapter that ignores X-Tenant-ID
        # would hand one tenant's claim to another. Records must then say whose they are.
        self._require_tenant = require_tenant
        self._timeout = timeout_seconds
        self._cache_seconds = cache_seconds
        self._stale_seconds = max(stale_seconds, cache_seconds)
        self._max_claims = max_claims
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Any]] = {}  # key -> (fetched_at, value)
        if session is None:
            import requests

            session = requests.Session()
        self._session = session
        self._headers = {"Accept": "application/json", "X-Tenant-ID": tenant_id}
        if token:
            self._headers["Authorization"] = f"Bearer {token}"

    def close(self) -> None:
        close = getattr(self._session, "close", None)
        if close:
            close()

    # -- transport ---------------------------------------------------------

    def _fetch(self, path: str, params: dict[str, Any] | None = None) -> Any | None:
        """Parsed JSON body, None for 404, `ClaimsSourceUnavailable` for anything else."""
        started = time.perf_counter()
        outcome = "error"
        try:
            try:
                response = self._session.get(f"{self._base_url}{path}", params=params, headers=self._headers,
                                             timeout=self._timeout, allow_redirects=False, stream=True)
            except Exception as exc:  # noqa: BLE001 -- any transport failure is "not reachable"
                raise ClaimsSourceUnavailable(f"claims system not reachable ({type(exc).__name__})") from exc
            try:
                if response.status_code == 404:
                    outcome = "not_found"
                    return None
                if response.status_code != 200:
                    raise ClaimsSourceUnavailable(f"claims system answered HTTP {response.status_code}")
                body = b""
                for chunk in response.iter_content(65536):
                    body += chunk
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise ClaimsSourceUnavailable("claims system answer is too large")
            except ClaimsSourceUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ClaimsSourceUnavailable(f"claims system answer was cut off ({type(exc).__name__})") from exc
            finally:
                response.close()
            try:
                document = loads(body)
            except ValueError as exc:
                raise ClaimsSourceUnavailable("claims system answer is not JSON") from exc
            outcome = "ok"
            return document
        finally:
            _observe(outcome, time.perf_counter() - started)

    def _cached(self, key: str, load: Callable[[], Any]) -> Any:
        now = self._clock()
        with self._lock:
            entry = self._cache.get(key)
        if entry is not None and now - entry[0] < self._cache_seconds:
            return entry[1]
        try:
            value = load()
        except ClaimsSourceUnavailable as exc:
            if entry is not None and now - entry[0] < self._stale_seconds:
                logger.warning("claims source: serving a cached answer %.0f s old (%s)", now - entry[0], exc)
                return entry[1]
            raise
        with self._lock:
            if len(self._cache) >= self._MAX_CACHED:
                for stale_key in sorted(self._cache, key=lambda k: self._cache[k][0])[: self._MAX_CACHED // 4]:
                    del self._cache[stale_key]
            self._cache[key] = (now, value)
        return value

    # -- lookups -----------------------------------------------------------

    def _load_one(self, claim_id: str) -> dict[str, Any] | None:
        document = self._fetch(f"/claims/{quote(claim_id, safe='')}")
        if document is None:
            return None
        try:
            if not isinstance(document, dict):
                raise ClaimsSourceError("the answer must be an object")
            claim = validate_claim(document.get("claim"), tenant_id=self._tenant_id,
                                   require_tenant=self._require_tenant)
            if claim["id"] != claim_id:
                raise ClaimsSourceError("the answer is for a different claim")
            evidence = {} if document.get("evidence") is None else document["evidence"]
            if not isinstance(evidence, dict):
                raise ClaimsSourceError("evidence must be an object")
            related = [] if document.get("related_claims") is None else document["related_claims"]
            if not isinstance(related, list) or len(related) > 200:
                raise ClaimsSourceError("related_claims must be a list of at most 200 claims")
            return {"claim": claim, "evidence": clean_tree(evidence),
                    "related": clean_tree([{"claim_id": item.get("claim_id"), "photos": item.get("photos", [])}
                                           for item in related if isinstance(item, dict)], "related_claims")}
        except ClaimsSourceError as exc:
            # A record this service cannot trust is the same, to a caller, as no answer.
            logger.error("claims source: record rejected: %s", exc)
            raise ClaimsSourceUnavailable("claims system returned a record that failed validation") from exc

    def _one(self, claim_id: str | None) -> dict[str, Any] | None:
        if not _askable(claim_id):
            return None
        return self._cached(f"claim:{claim_id}", lambda: self._load_one(claim_id))

    def _load_list(self) -> list[dict[str, Any]]:
        document = self._fetch("/claims", {"limit": self._max_claims})
        if not isinstance(document, dict) or not isinstance(document.get("claims"), list):
            raise ClaimsSourceUnavailable('claims system answer has no "claims" list')
        claims, rejected = [], 0
        for raw in document["claims"][: self._max_claims]:
            try:
                claims.append(validate_claim(raw, tenant_id=self._tenant_id, require_tenant=self._require_tenant))
            except ClaimsSourceError as exc:
                rejected += 1
                logger.error("claims source: a record in the queue was rejected: %s", exc)
        if len(document["claims"]) > self._max_claims:
            logger.warning("claims source: the queue has more than %d claims; the rest are not listed",
                           self._max_claims)
        if rejected and not claims:
            raise ClaimsSourceUnavailable("every record in the claims queue failed validation")
        return claims

    def list_claims(self) -> list[dict[str, Any]]:
        return list(self._cached("list", self._load_list))

    def get(self, claim_id: str | None) -> dict[str, Any] | None:
        entry = self._one(claim_id)
        return entry["claim"] if entry else None

    def evidence(self, claim_id: str) -> dict[str, Any]:
        entry = self._one(claim_id)
        return entry["evidence"] if entry else {}

    def related_claims(self, claim_id: str) -> list[dict[str, Any]]:
        entry = self._one(claim_id)
        return entry["related"] if entry else []


def _observe(outcome: str, seconds: float) -> None:
    """Counts a claims-system call on the bound metrics registry, when there is one."""
    try:
        from backend import metrics

        registry = metrics.current()
        if registry is not None:
            registry.observe_stage("claims_source", seconds, outcome)
    except Exception:  # noqa: BLE001 -- a metrics problem never fails a claim lookup
        logger.debug("claims source metric not recorded", exc_info=True)


DEMO = DemoClaimsSource()


def build_claims_source(settings: Any) -> ClaimsSource:
    """The source `CLAIMS_SOURCE` names. `Settings.validate_for_environment` has already
    refused the combinations that cannot work."""
    provider = settings.resolved_claims_source
    if provider == "demo":
        return DEMO
    if provider == "none":
        return NoClaimsSource()
    if provider == "file":
        return FileClaimsSource(settings.claims_file, tenant_id=settings.tenant_id)
    if provider == "http":
        if settings.claims_api_url.startswith("http://") and settings.app_env == "production":
            logger.warning("CLAIMS_API_URL is plain HTTP: the claims-system token and claim records "
                           "are not encrypted on that hop. Use HTTPS unless the hop is a local sidecar.")
        return HttpClaimsSource(
            settings.claims_api_url, tenant_id=settings.tenant_id, token=settings.claims_api_token,
            timeout_seconds=settings.claims_api_timeout_seconds, cache_seconds=settings.claims_api_cache_seconds,
            stale_seconds=settings.claims_api_stale_seconds, max_claims=settings.claims_api_max_claims,
            require_tenant=settings.multi_tenant,
        )
    raise ClaimsSourceError(f"unknown CLAIMS_SOURCE {provider!r}")
