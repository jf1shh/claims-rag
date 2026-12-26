"""The tenants one deployment serves (`TENANTS_FILE`).

Without the file a deployment serves the single tenant `TENANT_ID`. With it, the deployment
serves exactly the tenants the file lists, and each request is handled for the tenant in the
caller's verified identity:

    {
      "tenants": {
        "acme-insurance": {"legal_holds_file": "acme-holds.json"},
        "harbor-mutual":  {"claims_api_url": "https://claims.harbor.example",
                           "claims_api_token_env": "HARBOR_CLAIMS_API_TOKEN"}
      }
    }

What may differ per tenant is `TENANT_KEYS`; everything else is shared configuration. A key
left out takes the deployment's setting, except for the three files that hold one tenant's data
(claims, claim assignments, legal holds). Those have no shared fallback: one tenant's file must
never apply to another, so the matching environment variables are refused beside `TENANTS_FILE`.

Secrets stay out of the file: `claims_api_token_env` names the environment variable that holds
the token. A tenant with its own `claims_api_url` does not inherit the shared token, which would
otherwise be sent to a system it was not issued for. In the same way, a tenant with its own
`sqs_queue_url` does not inherit the shared dead-letter queue.

The file is read at startup. Adding or removing a tenant is a rolling restart.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

MAX_TENANTS = 1000

# A tenant id is an S3 key prefix, a directory name and part of composite keys, so it has no
# separator of any of them. It starts with a letter or digit, which also rules out "." and "..".
_TENANT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

TENANT_KEYS = frozenset({
    "claims_source", "claims_file", "claims_api_url", "claims_api_token_env",
    "claim_acl_source", "claim_acls_file", "legal_holds_file", "answer_guard_allowed_domains",
    "sqs_queue_url", "sqs_dlq_url",
})

# Each of these holds one tenant's data, so it cannot be a deployment-wide setting here.
_SINGLE_TENANT_VARIABLES = ("CLAIMS_FILE", "CLAIM_ACLS_FILE", "LEGAL_HOLDS_FILE")


@dataclass(frozen=True)
class TenantConfig:
    """One tenant's settings, with every shared default already applied."""

    tenant_id: str
    stored_documents_dir: Path
    claims_source: str | None = None
    claims_file: Path | None = None
    claims_api_url: str | None = None
    claims_api_token: str | None = field(default=None, repr=False)
    claim_acl_source: str = "file"
    claim_acls_file: Path | None = None
    legal_holds_file: Path | None = None
    answer_guard_allowed_domains: frozenset[str] = frozenset()
    sqs_queue_url: str | None = None
    sqs_dlq_url: str | None = None


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # json.loads keeps the last of two equal keys. Here that would silently drop a tenant's
    # settings, its legal holds among them.
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError(f"TENANTS_FILE lists {key!r} twice")
        seen[key] = value
    return seen


def load_tenants(path: Path, shared: Any, env: Mapping[str, str]) -> tuple[TenantConfig, ...]:
    """The tenants in the file, in its order. `shared` is the deployment's own `Settings`.
    Raises ValueError for anything that is not exactly what the module docstring describes."""
    for name in _SINGLE_TENANT_VARIABLES:
        if (env.get(name) or "").strip():
            raise ValueError(f"{name} cannot be set together with TENANTS_FILE: it holds one tenant's data. "
                             f"Set {name.lower()} per tenant in the file")
    try:
        document = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_no_duplicates)
    except OSError as exc:
        raise ValueError(f"TENANTS_FILE cannot be read ({type(exc).__name__})") from None
    except json.JSONDecodeError:
        raise ValueError("TENANTS_FILE is not valid JSON") from None
    if not isinstance(document, dict) or set(document) != {"tenants"} or not isinstance(document["tenants"], dict):
        raise ValueError('TENANTS_FILE must be an object with one key, "tenants", keyed by tenant id')
    entries = document["tenants"]
    if not 1 <= len(entries) <= MAX_TENANTS:
        raise ValueError(f"TENANTS_FILE must list 1 to {MAX_TENANTS} tenants")

    tenants: list[TenantConfig] = []
    folded: set[str] = set()
    owners: dict[Path, str] = {}
    queue_owners: dict[str, str] = {}
    primary_queues: set[str] = set()
    dlq_queues: set[str] = set()
    if shared.sqs_queue_url:
        primary_queues.add(shared.sqs_queue_url)
    if shared.sqs_dlq_url:
        dlq_queues.add(shared.sqs_dlq_url)
    for tenant_id, entry in entries.items():
        if not _TENANT_ID.fullmatch(tenant_id):
            raise ValueError(f"tenant id {tenant_id!r} must be 1 to 64 letters, digits, dots, dashes or "
                             "underscores, starting with a letter or digit")
        if tenant_id.casefold() in folded:
            raise ValueError(f"tenant id {tenant_id!r} differs from another only by upper and lower case")
        folded.add(tenant_id.casefold())
        try:
            tenant = _tenant(tenant_id, entry, path.parent, shared, env)
        except ValueError as exc:
            raise ValueError(f"tenant {tenant_id!r}: {exc}") from None
        for owned in (tenant.claims_file, tenant.claim_acls_file, tenant.legal_holds_file):
            if owned is not None and owners.setdefault(owned.resolve(), tenant_id) != tenant_id:
                raise ValueError(f"tenant {tenant_id!r} uses the same file as {owners[owned.resolve()]!r}: {owned.name}")
        if entry.get("sqs_queue_url") is not None:
            if shared.queue_provider != "sqs":
                raise ValueError(f"tenant {tenant_id!r}: sqs_queue_url requires QUEUE_PROVIDER=sqs")
            url = tenant.sqs_queue_url
            if url == shared.sqs_queue_url or queue_owners.setdefault(url, tenant_id) != tenant_id:
                raise ValueError(f"tenant {tenant_id!r}: sqs_queue_url is already used by another tenant or by "
                                 "SQS_QUEUE_URL. Omit sqs_queue_url to share the deployment queue")
        if tenant.sqs_queue_url:
            primary_queues.add(tenant.sqs_queue_url)
        if tenant.sqs_dlq_url:
            dlq_queues.add(tenant.sqs_dlq_url)
        tenants.append(tenant)
    overlap = primary_queues & dlq_queues
    if overlap:
        raise ValueError("a dead-letter queue URL cannot also be used as an active ingestion queue")
    return tuple(tenants)


def _tenant(tenant_id: str, entry: Any, base: Path, shared: Any, env: Mapping[str, str]) -> TenantConfig:
    if not isinstance(entry, dict):
        raise ValueError("the entry must be an object")
    unknown = set(entry) - TENANT_KEYS
    if unknown:
        raise ValueError(f"unknown keys {sorted(unknown)}")

    def text(key: str) -> str | None:
        value = entry.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be non-empty text")
        return value.strip()

    def file(key: str) -> Path | None:
        value = text(key)
        return None if value is None else base / Path(value).expanduser()

    url, token_env = text("claims_api_url"), text("claims_api_token_env")
    if token_env is not None:
        token = (env.get(token_env) or "").strip()
        if not token:
            raise ValueError(f"claims_api_token_env names {token_env}, which is not set")
    else:
        token = None if url is not None else shared.claims_api_token
    domains = entry.get("answer_guard_allowed_domains")
    if domains is None:
        domains = shared.answer_guard_allowed_domains
    elif not isinstance(domains, list) or not all(isinstance(domain, str) and domain.strip() for domain in domains):
        raise ValueError("answer_guard_allowed_domains must be a list of domains")
    queue_url, dlq_url = text("sqs_queue_url"), text("sqs_dlq_url")
    if dlq_url is not None and queue_url is None:
        raise ValueError("sqs_dlq_url requires sqs_queue_url")
    if queue_url is None:
        queue_url, dlq_url = shared.sqs_queue_url, shared.sqs_dlq_url
    return TenantConfig(
        tenant_id=tenant_id,
        stored_documents_dir=shared.stored_documents_dir / "tenants" / tenant_id,
        claims_source=(text("claims_source") or shared.claims_source or "").lower() or None,
        claims_file=file("claims_file"),
        claims_api_url=url.rstrip("/") if url is not None else shared.claims_api_url,
        claims_api_token=token,
        claim_acl_source=(text("claim_acl_source") or shared.claim_acl_source).lower(),
        claim_acls_file=file("claim_acls_file"),
        legal_holds_file=file("legal_holds_file"),
        answer_guard_allowed_domains=frozenset(domain.strip().lower() for domain in domains),
        sqs_queue_url=queue_url,
        sqs_dlq_url=dlq_url,
    )
