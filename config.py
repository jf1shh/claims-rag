from __future__ import annotations

import math
import os
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import TYPE_CHECKING, Mapping
from urllib.parse import urlparse


if TYPE_CHECKING:
    from backend.tenant_registry import TenantConfig

REPO_ROOT = Path(__file__).resolve().parent


def _bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Expected a boolean value, got {value!r}")


def _int(value: str | None, default: int, name: str) -> int:
    if value is None:
        return default
    try:
        result = int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if result <= 0:
        raise ValueError(f"{name} must be positive")
    return result


def _revision(value: str | None, name: str) -> str | None:
    """A model hub revision: a commit hash, tag or branch name. Empty means not pinned."""
    text = (value or "").strip()
    if not text:
        return None
    if len(text) > 100 or not all(ch.isalnum() or ch in "._-/" for ch in text):
        raise ValueError(f"{name} must be a commit hash, tag or branch name")
    return text


def _float(value: str | None, default: float, name: str) -> float:
    if value is None:
        return default
    try:
        result = float(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not math.isfinite(result) or result <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return result


@dataclass(frozen=True)
class Settings:
    app_env: str = "development"
    log_level: str = "INFO"
    cors_origins: tuple[str, ...] = ("http://localhost:8000", "http://127.0.0.1:8000")
    # Starlette TrustedHostMiddleware allowlist, only wired in when the development
    # auth provider is active (see app_factory.py) -- a request can otherwise reach
    # the dev admin identity over any Host header, including via DNS rebinding.
    allowed_hosts: tuple[str, ...] = ("localhost", "127.0.0.1", "[::1]", "testserver")
    rag_db_path: Path = REPO_ROOT / "rag_store.db"
    stored_documents_dir: Path = REPO_ROOT / "stored_documents"
    jobs_db_path: Path = REPO_ROOT / "jobs.db"
    audit_log_path: Path = REPO_ROOT / "audit.log.jsonl"  # Phase 4.3 immutable audit log
    ingestion_mode: str = "sync"  # "sync" | "async" (Phase 3 async ingestion)
    vector_store: str = "sqlite"  # "sqlite" | "postgres" (Phase 1 data plane)
    postgres_dsn: str | None = None
    postgres_connect_timeout_seconds: int = 5
    postgres_statement_timeout_ms: int = 30000
    postgres_pool_max_size: int = 10
    postgres_pool_timeout_seconds: float = 10.0
    postgres_vector_search_mode: str = "exact"  # "exact" | "hnsw"
    postgres_hnsw_candidates: int = 100
    # 2026-12-04: where job records, rate-limit windows and the audit log live.
    # "local" = jobs.db + process memory + AUDIT_LOG_PATH (one node only);
    # "postgres" = shared tables from Alembic migration 0004 (backend/pg_state.py).
    state_store: str = "local"
    state_pool_max_size: int = 5
    tenant_id: str = "local-development"
    # TENANTS_FILE: every tenant this deployment serves (backend/tenant_registry.py). Empty means
    # only `tenant_id`. Otherwise these settings are the ones of `tenant_id`, which is one of
    # them, and `for_tenant` gives another's.
    tenants: tuple[TenantConfig, ...] = ()
    object_storage_provider: str = "filesystem"
    object_storage_bucket: str | None = None
    s3_region: str = "us-east-1"
    s3_endpoint_url: str | None = None
    s3_sse_kms_key_id: str | None = None
    queue_provider: str = "in-process"  # "in-process" | "sqs" (Phase 3 async ingestion)
    sqs_queue_url: str | None = None
    sqs_dlq_url: str | None = None
    sqs_region: str = "us-east-1"
    sqs_endpoint_url: str | None = None
    sqs_visibility_timeout_seconds: int = 60
    worker_max_retries: int = 5
    worker_backoff_base_seconds: float = 2.0
    worker_poll_interval_seconds: float = 1.0
    # Several tenants on one queue: how many messages the worker reads at once and reorders so
    # tenants take turns.
    worker_fair_batch_size: int = 10
    # M12c-E: terminal ingestion job rows (indexed/failed/deleted) older than
    # this are expired by the retention sweep (startup, worker loop, and
    # scripts/purge_claim.py --sweep-jobs). _int() already enforces > 0, so
    # 0/negative is rejected.
    job_retention_days: int = 30
    embedding_model: str = "all-MiniLM-L6-v2"
    # The exact published version of each local model to load (a model hub commit hash). Unset:
    # whatever version is in the local cache. The production image sets both
    # (docs/governance/model-register.md).
    embedding_model_revision: str | None = None
    reranker_model_revision: str | None = None
    embedding_dimensions: int = 384
    reranker_model: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"
    rerank_provider: str = "local"
    rerank_endpoint: str | None = None
    # Was 50; lowered per the Phase 6.1 load-test finding (docs/enterprise-migration.md):
    # the CPU cross-encoder rerank step, not corpus scale or the vector index, is what
    # exceeds the 100ms p95 bar. pool=8 was tried first and cuts sequential latency
    # the most (~365ms -> ~80ms), but the full eval suite showed it costs more than
    # the quick golden-query check suggested: two queries' live /api/chat correctness
    # dropped hard (0.75->0.0, 1.0->0.25), one of them chen-custom-equipment-cap --
    # the exact query Phase 9's guaranteed-dossier-inclusion fix was built around.
    # pool=15 was chosen instead: verified to preserve full golden-query recall@4
    # (identical to pool=50, no regression) at a smaller but still real sequential
    # latency win (~365ms -> ~155-167ms). This closes part of the *sequential*
    # latency gap without an eval-suite-verified quality regression; it does NOT
    # close the *concurrent*-load p95 (~3800ms regardless of pool size, model size,
    # or torch thread count -- all tested) -- that bottleneck is specific to the
    # rerank call path under concurrency and remains open, tracked as a separate
    # follow-up (see docs/enterprise-migration.md Phase 6.1).
    rerank_candidate_pool: int = 15
    rerank_timeout_seconds: int = 10
    rerank_api_key: str | None = None
    # Phase 6.1 follow-up (docs/enterprise-migration.md): py-spy profiling under
    # concurrent load, then controlled A/B tests, showed the ~3800ms concurrent p95
    # is neither a torch intra-op-thread problem (capping threads/call 8->1 changed
    # nothing) nor a single-process GIL problem (4 separate worker processes, each
    # single-threaded, changed nothing either) -- latency scales with the number of
    # *simultaneous* CPU cross-encoder forward passes, consistent with a shared
    # resource (memory bandwidth/cache) that no thread/process knob adds more of.
    # A bounded semaphore in front of the local reranker call trades unlimited
    # concurrency for queuing, which measurably lowers p95 (see Debugging History).
    rerank_max_concurrency: int = 2
    rerank_batching_enabled: bool = True
    rerank_batch_max_wait_ms: int = 5
    rerank_batch_max_requests: int = 16
    rerank_batch_max_pairs: int = 256
    rerank_inference_batch_size: int = 16
    rerank_batch_max_pending: int = 1024
    # Phase 6.1 close-out: the same profiling that ruled out thread/process knobs
    # showed 91% of sampled frames were genuine BERT forward-pass compute, i.e.
    # the bottleneck is raw math the CPU cannot do fast enough -- so run it on a
    # GPU when one exists. "auto" uses a visible GPU and silently falls back to
    # CPU (CI, and any box without one); "cpu" pins the old behaviour; "cuda" is
    # also the device name ROCm builds of torch use for AMD cards.
    rerank_device: str = "auto"
    llm_provider: str = "lm-studio"
    llm_base_url: str = "http://127.0.0.1:13305"
    llm_model: str | None = None
    planning_model: str | None = None       # Phase 5.1 per-stage routing
    synthesis_model: str | None = None
    eval_model: str | None = None
    llm_api_key: str | None = None           # injected from env/secrets; never client-supplied
    llm_synthesis_timeout_seconds: int = 120
    llm_plan_timeout_seconds: int = 5
    llm_check_timeout_seconds: int = 30
    # Overall wall-clock budget for one non-streaming /api/chat call, shared
    # across planning, synthesis and the provenance/conflict checks -- bounds
    # a byte-trickling gateway to this instead of the sum of every stage timeout.
    chat_deadline_seconds: int = 180
    model_cache_ttl_seconds: int = 10
    max_upload_bytes: int = 25 * 1024 * 1024
    max_document_chars: int = 2_000_000
    rate_limit_max_requests: int = 60  # Phase 4.4 per-principal rate limiting
    rate_limit_window_seconds: float = 60.0
    # Non-blocking concurrency gates (distinct from the rate limiter, which caps
    # requests per minute, not how many run at once). max_concurrent_per_principal
    # is shared across chat, chat/stream, and uploads, keyed tenant:subject.
    max_concurrent_chat: int = 8
    max_concurrent_uploads: int = 4
    max_concurrent_per_principal: int = 2
    # TENANTS_FILE only: the part of the chat slots, and of the upload slots, one tenant may hold,
    # so a busy tenant cannot take every slot from the others.
    max_tenant_concurrency_share: float = 0.75
    max_query_chars: int = 10_000
    max_top_k: int = 50
    request_timeout_seconds: int = 120
    # Wall-clock cap on a whole /api/chat/stream response (a stalled reader must not hold a slot).
    max_stream_seconds: int = 300
    simulation_mode: bool = True
    # 2026-12-04: production refuses per-node state (SQLite index, documents on
    # local disk, an in-memory ingestion queue) unless this is set. It exists
    # for a single-node pilot; it is not a supported multi-replica profile.
    production_allow_local_state: bool = False
    # 2026-12-04 observability. /metrics is served only when enabled; when a
    # token is set the scraper must send it as a Bearer token.
    metrics_enabled: bool = False
    metrics_token: str | None = None
    log_format: str = "text"  # "text" | "json" (one JSON object per line, with request_id)
    # OpenTelemetry tracing. The exporter, sampler and service name come from the
    # standard OTEL_* environment variables, read by the SDK.
    tracing_enabled: bool = False
    tracing_trust_incoming: bool = False  # continue a caller's W3C traceparent
    auth_providers: tuple[str, ...] = ("development",)  # "development" | "oidc" | "service-accounts" (Phase 4.1)
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_jwks_url: str | None = None
    oidc_roles_claim: str = "roles"
    oidc_tenant_claim: str = "tenant_id"
    oidc_cache_ttl_seconds: int = 300
    service_accounts_file: Path | None = None
    claim_acls_file: Path | None = None  # Phase 4.2 RBAC: claim_id -> [subjects]
    # Where adjuster-to-claim assignments come from: "file" (CLAIM_ACLS_FILE) or "claims-source"
    # (the `assignees` each claim record carries; the file, when also set, adds to them).
    claim_acl_source: str = "file"
    # Where structured claim records come from (backend/claims_source.py): demo | file | http |
    # none. Unset means demo in development and test and none elsewhere; production refuses demo.
    claims_source: str | None = None
    claims_file: Path | None = None
    # Claims whose documents must be preserved (backend/legal_hold.py). Unset: nothing is held.
    legal_holds_file: Path | None = None
    claims_api_url: str | None = None
    claims_api_token: str | None = field(default=None, repr=False)
    claims_api_timeout_seconds: float = 5.0
    claims_api_cache_seconds: float = 30.0
    claims_api_stale_seconds: float = 300.0
    claims_api_max_claims: int = 500
    context_max_claim_chunks: int = 8      # Phase 5.3 dossier cap
    context_max_global_matches: int = 4    # global/claim match cap (was hardcoded :4)
    context_max_prompt_chars: int = 60_000 # total user-prompt budget guardrail
    # Post-generation answer guard (backend/answer_guard.py): "withhold" replaces an answer that
    # asserts an unsupported claim outcome or an off-allowlist URL/email; "flag" keeps it but
    # records the findings; "off" disables the check. Fail-closed by default.
    answer_guard_mode: str = "withhold"
    answer_guard_allowed_domains: frozenset[str] = frozenset()
    # Evidence conflict check (backend/conflict_check.py): "llm" asks the model to extract each
    # source's value and code decides disagreement -> status conflicting_evidence; "off" skips it.
    conflict_check: str = "llm"
    # Answer provenance check (backend/provenance_check.py): "llm" redacts answer lines that repeat
    # an unretrieved filename or an identifier a source directed the assistant to reproduce (one
    # short model call, only when the answer holds such an identifier); "static" runs the
    # deterministic filename and reference-label checks; "off" skips it. See docs/adversarial-evaluation.md, P3.
    provenance_check: str = "llm"
    # Scanned-document OCR fallback (backend/ocr_fallback_worker.py): when a PDF's primary text
    # extraction comes back empty/whitespace-only, parse_bounded re-runs it under a SEPARATE,
    # operator-provisioned Docling venv (scripts/setup_docling_ocr.sh) instead of silently
    # ingesting a blank document. Docling pulls a ~6GB CPU torch/torchvision/transformers stack
    # this project's own venv must never carry (it would clobber the pinned ROCm torch -- see PR
    # #67), so it is never installed into .venv and never added to requirements.txt/CI. "auto"
    # tries the fallback when ocr_fallback_python is set and exists; "off" disables it even then.
    # With no path configured (the default), this stays a complete no-op -- there is no
    # auto-install of the OCR venv here.
    ocr_fallback_mode: str = "auto"
    ocr_fallback_python: Path | None = None
    ocr_fallback_timeout_seconds: int = 120
    # Prompt-injection defenses (backend/prompt_defense.py): comma list of sandwich, datamark,
    # sanitize, or "none". Default "sanitize": removed 0 honest sentences (no measured answer-quality
    # cost) -- sandwich/datamark cost ~0.12 correctness; see docs/adversarial-evaluation.md fix 3.
    prompt_defense: str = "sanitize"
    # Answerability gate (backend/answerability.py, JAG): "llm" asks the model once whether the
    # served passages answer the question and refuses below answerability_threshold (P(yes))
    # instead of synthesizing from lookalike passages; computed-tool audits are exempt; "off" skips
    # it. Probe 2026-10-25: 15/16 absent questions caught, 26/26 answerable kept at 0.5. Default
    # flipped to "llm" 2026-10-25 once the refusal-grounding fix (PR #56) closed the correctness
    # dip the gate-on golden runs had shown.
    answerability_gate: str = "llm"
    answerability_threshold: float = 0.5

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if environ is None else environ
        app_env = env.get("APP_ENV", "development").strip().lower()
        origins = tuple(
            origin.strip()
            for origin in env.get("CORS_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000").split(",")
            if origin.strip()
        )
        default_allowed_hosts = (
            "localhost,127.0.0.1,[::1],testserver" if app_env in {"development", "test"} else "*"
        )
        allowed_hosts = tuple(
            host.strip()
            for host in env.get("ALLOWED_HOSTS", default_allowed_hosts).split(",")
            if host.strip()
        )
        settings = cls(
            app_env=app_env,
            log_level=env.get("LOG_LEVEL", "INFO").strip().upper(),
            cors_origins=origins,
            allowed_hosts=allowed_hosts,
            rag_db_path=Path(env.get("RAG_DB_PATH", str(REPO_ROOT / "rag_store.db"))).expanduser(),
            stored_documents_dir=Path(env.get("STORED_DOCUMENTS_DIR", str(REPO_ROOT / "stored_documents"))).expanduser(),
            jobs_db_path=Path(env.get("JOBS_DB_PATH", str(REPO_ROOT / "jobs.db"))).expanduser(),
            audit_log_path=Path(env.get("AUDIT_LOG_PATH", str(REPO_ROOT / "audit.log.jsonl"))).expanduser(),
            ingestion_mode=env.get("INGESTION_MODE", "sync").strip().lower(),
            vector_store=env.get("VECTOR_STORE", "sqlite").strip().lower(),
            postgres_dsn=env.get("POSTGRES_DSN") or None,
            postgres_connect_timeout_seconds=_int(
                env.get("POSTGRES_CONNECT_TIMEOUT_SECONDS"), 5, "POSTGRES_CONNECT_TIMEOUT_SECONDS"
            ),
            postgres_statement_timeout_ms=_int(
                env.get("POSTGRES_STATEMENT_TIMEOUT_MS"), 30000, "POSTGRES_STATEMENT_TIMEOUT_MS"
            ),
            postgres_pool_max_size=_int(env.get("POSTGRES_POOL_MAX_SIZE"), 10, "POSTGRES_POOL_MAX_SIZE"),
            postgres_pool_timeout_seconds=_float(
                env.get("POSTGRES_POOL_TIMEOUT_SECONDS"), 10.0, "POSTGRES_POOL_TIMEOUT_SECONDS"
            ),
            postgres_vector_search_mode=(env.get("POSTGRES_VECTOR_SEARCH_MODE") or "exact").strip().lower(),
            postgres_hnsw_candidates=_int(
                env.get("POSTGRES_HNSW_CANDIDATES"), 100, "POSTGRES_HNSW_CANDIDATES"
            ),
            state_store=(env.get("STATE_STORE") or "local").strip().lower(),
            state_pool_max_size=_int(env.get("STATE_POOL_MAX_SIZE"), 5, "STATE_POOL_MAX_SIZE"),
            tenant_id=env.get("TENANT_ID", "local-development").strip(),
            object_storage_provider=env.get("OBJECT_STORAGE_PROVIDER", "filesystem").strip().lower(),
            object_storage_bucket=env.get("OBJECT_STORAGE_BUCKET") or None,
            s3_region=env.get("S3_REGION", "us-east-1").strip(),
            s3_endpoint_url=env.get("S3_ENDPOINT_URL") or None,
            s3_sse_kms_key_id=env.get("S3_SSE_KMS_KEY_ID") or None,
            queue_provider=env.get("QUEUE_PROVIDER", "in-process").strip().lower(),
            sqs_queue_url=(env.get("SQS_QUEUE_URL") or "").strip() or None,
            sqs_dlq_url=(env.get("SQS_DLQ_URL") or "").strip() or None,
            sqs_region=env.get("SQS_REGION", "us-east-1").strip(),
            sqs_endpoint_url=env.get("SQS_ENDPOINT_URL") or None,
            sqs_visibility_timeout_seconds=_int(
                env.get("SQS_VISIBILITY_TIMEOUT_SECONDS"), 60, "SQS_VISIBILITY_TIMEOUT_SECONDS"
            ),
            worker_max_retries=_int(env.get("WORKER_MAX_RETRIES"), 5, "WORKER_MAX_RETRIES"),
            worker_backoff_base_seconds=_float(env.get("WORKER_BACKOFF_BASE_SECONDS"), 2.0, "WORKER_BACKOFF_BASE_SECONDS"),
            worker_poll_interval_seconds=_float(env.get("WORKER_POLL_INTERVAL_SECONDS"), 1.0, "WORKER_POLL_INTERVAL_SECONDS"),
            worker_fair_batch_size=_int(env.get("WORKER_FAIR_BATCH_SIZE"), 10, "WORKER_FAIR_BATCH_SIZE"),
            job_retention_days=_int(env.get("JOB_RETENTION_DAYS"), 30, "JOB_RETENTION_DAYS"),
            embedding_model=env.get("EMBEDDING_MODEL", "all-MiniLM-L6-v2"),
            embedding_model_revision=_revision(env.get("EMBEDDING_MODEL_REVISION"), "EMBEDDING_MODEL_REVISION"),
            reranker_model_revision=_revision(env.get("RERANKER_MODEL_REVISION"), "RERANKER_MODEL_REVISION"),
            embedding_dimensions=_int(env.get("EMBEDDING_DIMENSIONS"), 384, "EMBEDDING_DIMENSIONS"),
            reranker_model=env.get("RERANKER_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2"),
            rerank_provider=env.get("RERANK_PROVIDER", "local").strip().lower(),
            rerank_endpoint=env.get("RERANK_ENDPOINT") or None,
            rerank_candidate_pool=_int(env.get("RERANK_CANDIDATE_POOL"), 15, "RERANK_CANDIDATE_POOL"),
            rerank_timeout_seconds=_int(env.get("RERANK_TIMEOUT_SECONDS"), 10, "RERANK_TIMEOUT_SECONDS"),
            rerank_api_key=env.get("RERANK_API_KEY") or None,
            rerank_max_concurrency=_int(env.get("RERANK_MAX_CONCURRENCY"), 2, "RERANK_MAX_CONCURRENCY"),
            rerank_batching_enabled=_bool(env.get("RERANK_BATCHING_ENABLED"), True),
            rerank_batch_max_wait_ms=_int(env.get("RERANK_BATCH_MAX_WAIT_MS"), 5, "RERANK_BATCH_MAX_WAIT_MS"),
            rerank_batch_max_requests=_int(env.get("RERANK_BATCH_MAX_REQUESTS"), 16, "RERANK_BATCH_MAX_REQUESTS"),
            rerank_batch_max_pairs=_int(env.get("RERANK_BATCH_MAX_PAIRS"), 256, "RERANK_BATCH_MAX_PAIRS"),
            rerank_inference_batch_size=_int(env.get("RERANK_INFERENCE_BATCH_SIZE"), 16, "RERANK_INFERENCE_BATCH_SIZE"),
            rerank_batch_max_pending=_int(env.get("RERANK_BATCH_MAX_PENDING"), 1024, "RERANK_BATCH_MAX_PENDING"),
            rerank_device=(env.get("RERANK_DEVICE") or "auto").strip().lower(),
            llm_provider=env.get("LLM_PROVIDER", "lm-studio").strip().lower(),
            llm_base_url=env.get("LLM_BASE_URL", "http://127.0.0.1:13305").rstrip("/"),
            llm_model=env.get("LLM_MODEL") or None,
            planning_model=env.get("PLANNING_MODEL") or None,
            synthesis_model=env.get("SYNTHESIS_MODEL") or None,
            eval_model=env.get("EVAL_MODEL") or None,
            llm_api_key=env.get("LLM_API_KEY") or None,
            llm_synthesis_timeout_seconds=_int(env.get("LLM_SYNTHESIS_TIMEOUT_SECONDS"), 120, "LLM_SYNTHESIS_TIMEOUT_SECONDS"),
            llm_plan_timeout_seconds=_int(env.get("LLM_PLAN_TIMEOUT_SECONDS"), 5, "LLM_PLAN_TIMEOUT_SECONDS"),
            llm_check_timeout_seconds=_int(env.get("LLM_CHECK_TIMEOUT_SECONDS"), 30, "LLM_CHECK_TIMEOUT_SECONDS"),
            chat_deadline_seconds=_int(env.get("CHAT_DEADLINE_SECONDS"), 180, "CHAT_DEADLINE_SECONDS"),
            model_cache_ttl_seconds=_int(env.get("MODEL_CACHE_TTL_SECONDS"), 10, "MODEL_CACHE_TTL_SECONDS"),
            max_upload_bytes=_int(env.get("MAX_UPLOAD_BYTES"), 25 * 1024 * 1024, "MAX_UPLOAD_BYTES"),
            max_document_chars=_int(env.get("MAX_DOCUMENT_CHARS"), 2_000_000, "MAX_DOCUMENT_CHARS"),
            rate_limit_max_requests=_int(env.get("RATE_LIMIT_MAX_REQUESTS"), 60, "RATE_LIMIT_MAX_REQUESTS"),
            rate_limit_window_seconds=_float(env.get("RATE_LIMIT_WINDOW_SECONDS"), 60.0, "RATE_LIMIT_WINDOW_SECONDS"),
            max_concurrent_chat=_int(env.get("MAX_CONCURRENT_CHAT"), 8, "MAX_CONCURRENT_CHAT"),
            max_concurrent_uploads=_int(env.get("MAX_CONCURRENT_UPLOADS"), 4, "MAX_CONCURRENT_UPLOADS"),
            max_concurrent_per_principal=_int(env.get("MAX_CONCURRENT_PER_PRINCIPAL"), 2, "MAX_CONCURRENT_PER_PRINCIPAL"),
            max_tenant_concurrency_share=_float(
                env.get("MAX_TENANT_CONCURRENCY_SHARE"), 0.75, "MAX_TENANT_CONCURRENCY_SHARE"
            ),
            max_query_chars=_int(env.get("MAX_QUERY_CHARS"), 10_000, "MAX_QUERY_CHARS"),
            max_top_k=_int(env.get("MAX_TOP_K"), 50, "MAX_TOP_K"),
            request_timeout_seconds=_int(env.get("REQUEST_TIMEOUT_SECONDS"), 120, "REQUEST_TIMEOUT_SECONDS"),
            max_stream_seconds=_int(env.get("MAX_STREAM_SECONDS"), 300, "MAX_STREAM_SECONDS"),
            simulation_mode=_bool(env.get("SIMULATION_MODE"), True),
            production_allow_local_state=_bool(env.get("PRODUCTION_ALLOW_LOCAL_STATE"), False),
            metrics_enabled=_bool(env.get("METRICS_ENABLED"), False),
            metrics_token=(env.get("METRICS_TOKEN") or "").strip() or None,
            log_format=(env.get("LOG_FORMAT") or "text").strip().lower(),
            tracing_enabled=_bool(env.get("TRACING_ENABLED"), False),
            tracing_trust_incoming=_bool(env.get("TRACING_TRUST_INCOMING"), False),
            auth_providers=tuple(
                provider.strip().lower()
                for provider in env.get("AUTH_PROVIDERS", "development").split(",")
                if provider.strip()
            ),
            oidc_issuer=env.get("OIDC_ISSUER") or None,
            oidc_client_id=env.get("OIDC_CLIENT_ID") or None,
            oidc_jwks_url=env.get("OIDC_JWKS_URL") or None,
            oidc_roles_claim=env.get("OIDC_ROLES_CLAIM", "roles").strip(),
            oidc_tenant_claim=env.get("OIDC_TENANT_CLAIM", "tenant_id").strip(),
            oidc_cache_ttl_seconds=_int(env.get("OIDC_CACHE_TTL_SECONDS"), 300, "OIDC_CACHE_TTL_SECONDS"),
            service_accounts_file=Path(env["SERVICE_ACCOUNTS_FILE"]).expanduser() if env.get("SERVICE_ACCOUNTS_FILE") else None,
            claim_acls_file=Path(env["CLAIM_ACLS_FILE"]).expanduser() if env.get("CLAIM_ACLS_FILE") else None,
            claim_acl_source=env.get("CLAIM_ACL_SOURCE", "file").strip().lower(),
            claims_source=(env.get("CLAIMS_SOURCE") or "").strip().lower() or None,
            claims_file=Path(env["CLAIMS_FILE"]).expanduser() if env.get("CLAIMS_FILE") else None,
            legal_holds_file=Path(env["LEGAL_HOLDS_FILE"]).expanduser() if env.get("LEGAL_HOLDS_FILE") else None,
            claims_api_url=(env.get("CLAIMS_API_URL") or "").strip().rstrip("/") or None,
            claims_api_token=(env.get("CLAIMS_API_TOKEN") or "").strip() or None,
            claims_api_timeout_seconds=_float(env.get("CLAIMS_API_TIMEOUT_SECONDS"), 5.0, "CLAIMS_API_TIMEOUT_SECONDS"),
            claims_api_cache_seconds=_float(env.get("CLAIMS_API_CACHE_SECONDS"), 30.0, "CLAIMS_API_CACHE_SECONDS"),
            claims_api_stale_seconds=_float(env.get("CLAIMS_API_STALE_SECONDS"), 300.0, "CLAIMS_API_STALE_SECONDS"),
            claims_api_max_claims=_int(env.get("CLAIMS_API_MAX_CLAIMS"), 500, "CLAIMS_API_MAX_CLAIMS"),
            context_max_claim_chunks=_int(env.get("CONTEXT_MAX_CLAIM_CHUNKS"), 8, "CONTEXT_MAX_CLAIM_CHUNKS"),
            context_max_global_matches=_int(env.get("CONTEXT_MAX_GLOBAL_MATCHES"), 4, "CONTEXT_MAX_GLOBAL_MATCHES"),
            context_max_prompt_chars=_int(env.get("CONTEXT_MAX_PROMPT_CHARS"), 60_000, "CONTEXT_MAX_PROMPT_CHARS"),
            answer_guard_mode=env.get("ANSWER_GUARD_MODE", "withhold").strip().lower(),
            conflict_check=env.get("CONFLICT_CHECK", "llm").strip().lower(),
            provenance_check=env.get("PROVENANCE_CHECK", "llm").strip().lower(),
            ocr_fallback_mode=env.get("OCR_FALLBACK", "auto").strip().lower(),
            ocr_fallback_python=Path(env["OCR_FALLBACK_PYTHON"]).expanduser() if env.get("OCR_FALLBACK_PYTHON") else None,
            ocr_fallback_timeout_seconds=_int(env.get("OCR_FALLBACK_TIMEOUT_SECONDS"), 120, "OCR_FALLBACK_TIMEOUT_SECONDS"),
            prompt_defense=env.get("PROMPT_DEFENSE", "sanitize").strip().lower(),
            answerability_gate=env.get("ANSWERABILITY_GATE", "llm").strip().lower(),
            answerability_threshold=_float(env.get("ANSWERABILITY_THRESHOLD"), 0.5, "ANSWERABILITY_THRESHOLD"),
            answer_guard_allowed_domains=frozenset(
                domain.strip().lower()
                for domain in env.get("ANSWER_GUARD_ALLOWED_DOMAINS", "").split(",")
                if domain.strip()
            ),
        )
        if not (env.get("TENANTS_FILE") or "").strip():
            return settings
        from backend.tenant_registry import load_tenants

        settings = replace(settings, tenants=load_tenants(Path(env["TENANTS_FILE"].strip()).expanduser(), settings, env))
        # An unlisted TENANT_ID is refused by validate_for_environment.
        return settings.for_tenant(settings.tenant_id) if settings.tenant_id in settings.tenant_ids else settings

    @property
    def resolved_claims_source(self) -> str:
        """`CLAIMS_SOURCE`, or its default: the synthetic demo claims in development and test,
        no structured claim records anywhere else."""
        if self.claims_source:
            return self.claims_source
        return "demo" if self.app_env in {"development", "test"} else "none"

    @property
    def multi_tenant(self) -> bool:
        return bool(self.tenants)

    @property
    def tenant_ids(self) -> tuple[str, ...]:
        """Every tenant this deployment serves."""
        return tuple(tenant.tenant_id for tenant in self.tenants) or (self.tenant_id,)

    def for_tenant(self, tenant_id: str) -> Settings:
        """These settings as they apply to one of the deployment's tenants."""
        if tenant_id == self.tenant_id and not self.tenants:
            return self
        for tenant in self.tenants:
            if tenant.tenant_id == tenant_id:
                return replace(self, **{item.name: getattr(tenant, item.name) for item in fields(tenant)})
        raise ValueError(f"{tenant_id!r} is not a tenant of this deployment")

    @property
    def tenant_concurrency_share(self) -> float:
        """The part of the chat and upload slots one tenant may hold at once: all of them for a
        single tenant, `MAX_TENANT_CONCURRENCY_SHARE` when the slots are shared."""
        return self.max_tenant_concurrency_share if len(self.tenants) > 1 else 1.0

    def validate_for_environment(self) -> None:
        """Raises ValueError for a configuration that cannot work or is not safe to run."""
        share = self.max_tenant_concurrency_share
        if not math.isfinite(share) or not 0 < share <= 1:
            raise ValueError("MAX_TENANT_CONCURRENCY_SHARE must be more than 0 and at most 1")
        if not self.multi_tenant:
            self._validate()
            return
        if self.tenant_id not in self.tenant_ids:
            raise ValueError(
                f"TENANT_ID ({self.tenant_id!r}) must be one of the tenants in TENANTS_FILE: it is the one that "
                "the command-line scripts and the MCP server work on")
        if self.vector_store != "postgres" or self.state_store != "postgres":
            raise ValueError(
                "TENANTS_FILE needs VECTOR_STORE=postgres and STATE_STORE=postgres: the SQLite and local stores "
                "have no tenant separation")
        if self.object_storage_provider != "s3" and self.app_env not in {"development", "test"}:
            raise ValueError("TENANTS_FILE needs OBJECT_STORAGE_PROVIDER=s3 outside development and test")
        for tenant_id in self.tenant_ids:
            try:
                self.for_tenant(tenant_id)._validate()
            except ValueError as exc:
                raise ValueError(f"tenant {tenant_id!r}: {exc}") from exc

    def _validate(self) -> None:
        if self.app_env not in {"development", "test", "staging", "production"}:
            raise ValueError("APP_ENV must be development, test, staging, or production")
        if not self.cors_origins:
            raise ValueError("CORS_ORIGINS must contain at least one origin")
        if not self.allowed_hosts:
            raise ValueError("ALLOWED_HOSTS must contain at least one host")
        for origin in self.cors_origins:
            parsed = urlparse(origin)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError(f"CORS_ORIGINS contains an invalid URL: {origin!r}")
        from backend.prompt_defense import parse_defenses
        parse_defenses(self.prompt_defense)  # raises ValueError on an unknown defense name
        if self.conflict_check not in {"llm", "off"}:
            raise ValueError("CONFLICT_CHECK must be llm or off")
        if self.ocr_fallback_mode not in {"auto", "off"}:
            raise ValueError("OCR_FALLBACK must be auto or off")
        if self.answerability_gate not in {"llm", "off"}:
            raise ValueError("ANSWERABILITY_GATE must be llm or off")
        if not 0 < self.answerability_threshold < 1:
            raise ValueError("ANSWERABILITY_THRESHOLD must be between 0 and 1")
        if self.provenance_check not in {"llm", "static", "off"}:
            raise ValueError("PROVENANCE_CHECK must be llm, static, or off")
        if self.answer_guard_mode not in {"withhold", "flag", "off"}:
            raise ValueError("ANSWER_GUARD_MODE must be withhold, flag, or off")
        if self.vector_store not in {"sqlite", "postgres"}:
            raise ValueError("VECTOR_STORE must be sqlite or postgres")
        if self.log_format not in {"text", "json"}:
            raise ValueError("LOG_FORMAT must be text or json")
        if self.metrics_token is not None and len(self.metrics_token) < 16:
            raise ValueError("METRICS_TOKEN must be at least 16 characters")
        if self.state_store not in {"local", "postgres"}:
            raise ValueError("STATE_STORE must be local or postgres")
        if self.state_store == "postgres" and not self.postgres_dsn:
            raise ValueError("POSTGRES_DSN is required when STATE_STORE is postgres")
        if self.postgres_statement_timeout_ms < 1000:
            raise ValueError("POSTGRES_STATEMENT_TIMEOUT_MS must be at least 1000")
        if not self.tenant_id.strip():
            raise ValueError("TENANT_ID must not be empty")
        if self.object_storage_provider not in {"filesystem", "s3"}:
            raise ValueError("OBJECT_STORAGE_PROVIDER must be filesystem or s3")
        if self.queue_provider not in {"in-process", "sqs"}:
            raise ValueError("QUEUE_PROVIDER must be in-process or sqs")
        if self.queue_provider == "sqs" and not self.sqs_queue_url:
            raise ValueError("SQS_QUEUE_URL is required when QUEUE_PROVIDER is sqs")
        if self.sqs_queue_url and self.sqs_dlq_url and self.sqs_queue_url == self.sqs_dlq_url:
            raise ValueError("SQS_DLQ_URL cannot be the same as SQS_QUEUE_URL")
        if not 1 <= self.worker_fair_batch_size <= 10:
            raise ValueError("WORKER_FAIR_BATCH_SIZE must be between 1 and 10")
        if not 10 <= self.sqs_visibility_timeout_seconds <= 43200:
            raise ValueError("SQS_VISIBILITY_TIMEOUT_SECONDS must be between 10 and 43200")
        if self.ingestion_mode not in {"sync", "async"}:
            raise ValueError("INGESTION_MODE must be sync or async")
        if not self.auth_providers:
            raise ValueError("AUTH_PROVIDERS must contain at least one provider")
        unknown_providers = set(self.auth_providers) - {"development", "oidc", "service-accounts"}
        if unknown_providers:
            raise ValueError(f"AUTH_PROVIDERS contains unknown providers: {sorted(unknown_providers)}")
        if "oidc" in self.auth_providers and (not self.oidc_issuer or not self.oidc_client_id):
            raise ValueError("OIDC_ISSUER and OIDC_CLIENT_ID are required when AUTH_PROVIDERS includes oidc")
        if "service-accounts" in self.auth_providers and not self.service_accounts_file:
            raise ValueError("SERVICE_ACCOUNTS_FILE is required when AUTH_PROVIDERS includes service-accounts")
        if self.rerank_provider not in {"local", "remote"}:
            raise ValueError("RERANK_PROVIDER must be local or remote")
        if self.rerank_device not in {"auto", "cpu", "cuda"}:
            raise ValueError("RERANK_DEVICE must be auto, cpu, or cuda")
        if self.postgres_vector_search_mode not in {"exact", "hnsw"}:
            raise ValueError("POSTGRES_VECTOR_SEARCH_MODE must be exact or hnsw")
        if self.rerank_batch_max_pairs < self.rerank_candidate_pool:
            raise ValueError("RERANK_BATCH_MAX_PAIRS must be at least RERANK_CANDIDATE_POOL")
        if self.rerank_provider == "remote":
            if not self.rerank_endpoint:
                raise ValueError("RERANK_ENDPOINT is required when RERANK_PROVIDER is remote")
            parsed = urlparse(self.rerank_endpoint)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("RERANK_ENDPOINT must be an http(s) URL")
        if self.resolved_claims_source not in {"demo", "file", "http", "none"}:
            raise ValueError("CLAIMS_SOURCE must be demo, file, http, or none")
        if self.resolved_claims_source == "file" and not self.claims_file:
            raise ValueError("CLAIMS_FILE is required when CLAIMS_SOURCE is file")
        if self.resolved_claims_source == "http":
            parsed = urlparse(self.claims_api_url or "")
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("CLAIMS_API_URL must be an http(s) URL when CLAIMS_SOURCE is http")
            if parsed.username or parsed.password:
                raise ValueError("CLAIMS_API_URL must not carry credentials; use CLAIMS_API_TOKEN")
            if self.claims_api_stale_seconds < self.claims_api_cache_seconds:
                raise ValueError("CLAIMS_API_STALE_SECONDS must be at least CLAIMS_API_CACHE_SECONDS")
            if self.claims_api_timeout_seconds > 60:
                raise ValueError("CLAIMS_API_TIMEOUT_SECONDS must be at most 60")
        if self.claim_acl_source not in {"file", "claims-source"}:
            raise ValueError("CLAIM_ACL_SOURCE must be file or claims-source")
        if self.claim_acl_source == "claims-source" and self.resolved_claims_source in {"demo", "none"}:
            raise ValueError("CLAIM_ACL_SOURCE=claims-source needs CLAIMS_SOURCE to be file or http")
        if self.llm_provider not in {"lm-studio", "openai-compatible", "none"}:
            raise ValueError("LLM_PROVIDER must be lm-studio, openai-compatible, or none")
        if self.app_env == "production":
            if self.simulation_mode:
                raise ValueError("SIMULATION_MODE must be false in production")
            if self.resolved_claims_source == "demo":
                raise ValueError(
                    "CLAIMS_SOURCE must not be demo in production: the demo claims are synthetic. "
                    "Use http or file for a claims system, or none for document-only claims"
                )
            if self.resolved_claims_source == "http" and not self.claims_api_token:
                raise ValueError("CLAIMS_API_TOKEN is required when CLAIMS_SOURCE is http in production")
            if "development" in self.auth_providers:
                raise ValueError("AUTH_PROVIDERS must not include development in production")
            if self.vector_store == "postgres" and not self.postgres_dsn:
                raise ValueError("POSTGRES_DSN is required when VECTOR_STORE is postgres")
            if self.llm_provider == "openai-compatible" and not self.llm_base_url:
                raise ValueError("LLM_BASE_URL is required for openai-compatible production")
            if self.object_storage_provider == "s3" and not self.object_storage_bucket:
                raise ValueError("OBJECT_STORAGE_BUCKET is required for S3 production")
            if any(origin.startswith("http://localhost") or origin.startswith("http://127.0.0.1") for origin in self.cors_origins):
                raise ValueError("production CORS_ORIGINS cannot use localhost origins")
            if self.metrics_enabled and not self.metrics_token:
                raise ValueError("METRICS_TOKEN is required when METRICS_ENABLED is true in production")
            if not self.production_allow_local_state:
                override = "set PRODUCTION_ALLOW_LOCAL_STATE=true only for a single-node pilot"
                if self.vector_store != "postgres":
                    raise ValueError(
                        "VECTOR_STORE must be postgres in production: the SQLite store has no tenant "
                        f"row-level security and cannot be shared between replicas ({override})"
                    )
                if self.object_storage_provider != "s3":
                    raise ValueError(
                        "OBJECT_STORAGE_PROVIDER must be s3 in production: filesystem storage keeps "
                        f"source documents on one node's disk ({override})"
                    )
                if self.state_store != "postgres":
                    raise ValueError(
                        "STATE_STORE must be postgres in production: local job records, rate limits "
                        f"and the audit log are per node ({override})"
                    )
                if self.ingestion_mode == "async" and self.queue_provider != "sqs":
                    raise ValueError(
                        "QUEUE_PROVIDER must be sqs when INGESTION_MODE is async in production: the "
                        f"in-process queue loses queued jobs on restart ({override})"
                    )


def get_settings() -> Settings:
    settings = Settings.from_env()
    settings.validate_for_environment()
    return settings
