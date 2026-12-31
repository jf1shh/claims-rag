from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from starlette.responses import JSONResponse

from config import Settings, get_settings


class UnhandledErrorMiddleware:
    """Pure-ASGI safety net around the router, so an unhandled route
    exception is turned into the generic 500 response here and never reaches
    Starlette's ServerErrorMiddleware. ServerErrorMiddleware re-raises after
    sending its own response, so uvicorn prints the full traceback to the
    server log -- exception messages can carry filenames/claim ids. Logs the
    exception type only, never its message."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def send_wrapper(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            logging.getLogger(__name__).error("request failed: %s", type(exc).__name__)
            if not started:
                response = JSONResponse({"detail": "An internal error occurred."}, status_code=500)
                await response(scope, receive, send)


class OriginCheckMiddleware:
    """Rejects cross-site mutating requests (CSRF). CORSMiddleware alone does not
    protect state-changing routes: a multipart form POST triggers no preflight, so
    a page on another origin can submit it with the browser's cookies/credentials.
    Applies only to POST/PUT/PATCH/DELETE, in every environment; pure ASGI, mirrors
    BodyLimitMiddleware's shape. Requests with neither an Origin nor a Sec-Fetch-Site
    header (curl, service clients, TestClient) are not browser-originated and pass."""

    _MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

    def __init__(self, app, settings: Settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in self._MUTATING_METHODS:
            return await self.app(scope, receive, send)
        headers = dict(scope["headers"])
        sec_fetch_site = headers.get(b"sec-fetch-site", b"").decode("latin-1")
        if sec_fetch_site == "cross-site":
            return await self._refuse(scope, receive, send)
        origin = headers.get(b"origin")
        if origin is not None:
            origin = origin.decode("latin-1")
            host = headers.get(b"host", b"").decode("latin-1")
            own_origin = f"{scope.get('scheme', 'http')}://{host}"
            if origin != own_origin and origin not in self.settings.cors_origins:
                return await self._refuse(scope, receive, send)
        return await self.app(scope, receive, send)

    @staticmethod
    async def _refuse(scope, receive, send):
        response = JSONResponse({"detail": "Cross-origin request refused."}, status_code=403)
        return await response(scope, receive, send)


@dataclass
class AppDependencies:
    settings: Settings
    vector_store: Any
    embedding_engine: Any | None = None
    reranking_engine: Any | None = None
    reranker: Any | None = None
    agentic_router: Any | None = None
    queue: Any | None = None
    job_store: Any | None = None
    authenticator: Any | None = None
    claim_access_policy: Any | None = None
    claims_source: Any | None = None
    legal_holds: Any | None = None
    audit_sink: Any | None = None
    rate_limiter: Any | None = None
    llm_client: Any | None = None
    state_pool: Any | None = None


def _build_blob_store(settings: Settings):
    """Constructs the object-storage adapter for the configured provider.
    ``filesystem`` (the default) keeps the legacy local-directory behavior;
    ``s3`` returns an S3-compatible adapter. Returns None for filesystem so
    the stores fall back to their existing storage_dir writes."""
    if settings.object_storage_provider != "s3":
        return None
    if not settings.object_storage_bucket:
        raise ValueError("OBJECT_STORAGE_BUCKET is required when OBJECT_STORAGE_PROVIDER is s3")
    from backend.blob_store import S3DocumentBlobStore

    return S3DocumentBlobStore(
        bucket=settings.object_storage_bucket,
        tenant_id=settings.tenant_id,
        region=settings.s3_region,
        endpoint_url=settings.s3_endpoint_url,
        sse_kms_key_id=settings.s3_sse_kms_key_id,
    )


def _build_queue(settings: Settings):
    """Constructs the ingestion-queue adapter for the configured provider.
    ``in-process`` (the default) is the dev/test loopback; ``sqs`` returns an
    SQS adapter pointing at a real queue or a compatible endpoint (LocalStack
    via SQS_ENDPOINT_URL). Mirrors _build_blob_store."""
    if settings.queue_provider != "sqs":
        from backend.queue import InProcessQueue

        return InProcessQueue()
    if not settings.sqs_queue_url:
        raise ValueError("SQS_QUEUE_URL is required when QUEUE_PROVIDER is sqs")
    from backend.queue import SQSQueue

    return SQSQueue(
        queue_url=settings.sqs_queue_url,
        region=settings.sqs_region,
        endpoint_url=settings.sqs_endpoint_url,
        dlq_url=settings.sqs_dlq_url,
        visibility_timeout=settings.sqs_visibility_timeout_seconds,
    )


def _build_tracing(settings: Settings):
    """A `Tracing` (OTLP exporter configured from the OTEL_* environment)
    when TRACING_ENABLED is set, else None. OpenTelemetry is imported only
    in the first case."""
    if not settings.tracing_enabled:
        return None
    from backend.tracing import Tracing

    return Tracing(trust_incoming=settings.tracing_trust_incoming)


@dataclass
class SharedPools:
    """The Postgres pools every tenant of one deployment shares (backend/tenant_pool.py)."""

    vectors: Any
    state: Any

    def check_role(self) -> None:
        self.state.check_role()  # both pools connect with the same DSN

    def close(self) -> None:
        self.vectors.close()
        self.state.close()


def _build_shared_pools(settings: Settings) -> SharedPools | None:
    """Pools for a deployment that serves several tenants, or None: with one tenant the store and
    the state pool each open their own, bound to it for good."""
    if not settings.multi_tenant:
        return None
    from backend.tenant_pool import SharedTenantPool

    common = {
        "allow_rls_bypass": settings.app_env in {"development", "test"},
        "connect_timeout_seconds": settings.postgres_connect_timeout_seconds,
        "statement_timeout_ms": settings.postgres_statement_timeout_ms,
        "timeout_seconds": settings.postgres_pool_timeout_seconds,
    }
    return SharedPools(
        vectors=SharedTenantPool(settings.postgres_dsn, vectors=True, max_size=settings.postgres_pool_max_size, **common),
        state=SharedTenantPool(settings.postgres_dsn, max_size=settings.state_pool_max_size, **common),
    )


def _build_state_pool(settings: Settings, shared_pool=None):
    """Connection pool for shared operational state (STATE_STORE=postgres):
    job records, rate-limit windows and the audit log on the migration-0004
    tables. None for the local profile. Separate from the vector store's pool
    so retrieval load cannot starve audit writes. Opened lazily on first use."""
    if settings.state_store != "postgres":
        return None
    if not settings.postgres_dsn:
        raise ValueError("POSTGRES_DSN is required when STATE_STORE is postgres")
    from backend.pg_state import PgStatePool

    return PgStatePool(
        settings.postgres_dsn,
        settings.tenant_id,
        connect_timeout_seconds=settings.postgres_connect_timeout_seconds,
        statement_timeout_ms=settings.postgres_statement_timeout_ms,
        max_size=settings.state_pool_max_size,
        timeout_seconds=settings.postgres_pool_timeout_seconds,
        shared_pool=shared_pool,
    )


def _build_job_store(settings: Settings, state_pool=None):
    """Durable ingestion-job records (Phase 3.2), so GET /api/jobs/{id} stays
    truthful across restarts and across the sync/async modes. Local profile:
    their own SQLite file. STATE_STORE=postgres: a shared table every API
    replica and worker reads."""
    if state_pool is not None:
        from backend.pg_state import PostgresJobStore

        return PostgresJobStore(state_pool)
    from backend.job_store import SqliteJobStore

    return SqliteJobStore(str(settings.jobs_db_path))


def _build_authenticator(settings: Settings):
    """Constructs the authentication chain for the configured providers
    (``development`` | ``oidc`` | ``service-accounts``, comma-separated).
    Mirrors _build_blob_store/_build_queue: config selects the provider, this
    returns the adapter. Development keeps the explicit local identity;
    OIDC verifies Bearer JWTs against the issuer's JWKS; service accounts
    check X-API-Key against a JSON file."""
    from backend.authn import build_authenticator

    return build_authenticator(settings)


def _build_claim_access_policy(settings: Settings, claims_source=None):
    """Claim-level ACLs (Phase 4.2): loads claim_id -> [subjects] from
    CLAIM_ACLS_FILE when configured. With no file (dev/test default) the
    policy is open within the tenant, preserving pre-4.2 behavior. With
    CLAIM_ACL_SOURCE=claims-source the assignments come from the claim
    records themselves, and the file (when set) adds to them."""
    import json

    from backend.rbac import ClaimAccessPolicy

    if settings.claim_acl_source == "claims-source" and claims_source is not None:
        extra = json.loads(settings.claim_acls_file.read_text(encoding="utf-8")) if settings.claim_acls_file else {}
        if not isinstance(extra, dict):
            raise ValueError("claim ACLs file must contain a JSON object")
        return ClaimAccessPolicy(extra, assignee_lookup=claims_source.assignees)
    if settings.claim_acls_file:
        return ClaimAccessPolicy.from_file(settings.claim_acls_file)
    return ClaimAccessPolicy() if settings.app_env in {"development", "test"} else ClaimAccessPolicy({})


def _build_rate_limiter(settings: Settings, state_pool=None):
    """Per-principal request limiter for sensitive endpoints (Phase 4.4).
    In-process sliding window by default; with STATE_STORE=postgres the
    window is shared, so N replicas enforce one allowance instead of N.
    Mirrors the other builders: config selects the behavior, this returns
    the adapter."""
    if state_pool is not None:
        from backend.pg_state import PostgresRateLimiter

        return PostgresRateLimiter(
            state_pool,
            max_requests=settings.rate_limit_max_requests,
            window_seconds=settings.rate_limit_window_seconds,
        )
    from backend.rate_limit import SlidingWindowRateLimiter

    return SlidingWindowRateLimiter(
        max_requests=settings.rate_limit_max_requests,
        window_seconds=settings.rate_limit_window_seconds,
    )


def _build_audit_sink(settings: Settings, state_pool=None):
    """Immutable append-only audit sink (Phase 4.3). Every upload/delete/chat/
    download action records who, what, tenant, claim, sources returned, and a
    UTC timestamp. Local profile: JSONL events at AUDIT_LOG_PATH.
    STATE_STORE=postgres: one hash-chained, append-only table for all
    replicas. Mirrors the other builders."""
    if state_pool is not None:
        from backend.pg_state import PostgresAuditSink

        return PostgresAuditSink(state_pool)
    from backend.audit import JsonlAuditSink

    return JsonlAuditSink(settings.audit_log_path)


def _build_llm_client(settings: Settings):
    """Provider-neutral LLM client (Phase 5.1). ``LLM_PROVIDER=none`` disables
    the online path (simulation only); otherwise builds an OpenAI-compatible
    client for the allowlisted LLM_BASE_URL with per-stage models. Mirrors the
    other builders: config selects the provider, this returns the adapter."""
    if settings.llm_provider in (None, "none"):
        return None
    from backend.llm_client import OpenAICompatibleClient

    return OpenAICompatibleClient(
        base_url=settings.llm_base_url,
        default_model=settings.llm_model or "local-model",
        planning_model=settings.planning_model,
        synthesis_model=settings.synthesis_model,
        eval_model=settings.eval_model,
        api_key=settings.llm_api_key,
        timeout=float(settings.llm_synthesis_timeout_seconds),
        plan_timeout=float(settings.llm_plan_timeout_seconds),
        check_timeout=float(settings.llm_check_timeout_seconds),
        models_ttl_seconds=float(settings.model_cache_ttl_seconds),
    )


def _build_reranker(settings: Settings):
    from backend.reranker import FallbackReranker, LocalReranker, RemoteReranker

    local = LocalReranker(
        model_name=settings.reranker_model,
        model_revision=settings.reranker_model_revision,
        max_concurrency=settings.rerank_max_concurrency,
        device=settings.rerank_device,
        batching_enabled=settings.rerank_batching_enabled,
        batch_max_wait_ms=settings.rerank_batch_max_wait_ms,
        batch_max_requests=settings.rerank_batch_max_requests,
        batch_max_pairs=settings.rerank_batch_max_pairs,
        inference_batch_size=settings.rerank_inference_batch_size,
        batch_max_pending=settings.rerank_batch_max_pending,
    )
    if settings.rerank_provider != "remote":
        return local
    remote = RemoteReranker(
        endpoint=settings.rerank_endpoint,
        timeout=float(settings.rerank_timeout_seconds),
        api_key=settings.rerank_api_key,
    )
    return FallbackReranker(primary=remote, fallback=local)


def build_vector_store(settings: Settings, *, blob_store=None, shared_pool=None):
    """The configured document store, without the legal holds: only `build_dependencies` returns one
    that may be used to delete or replace a document."""
    if settings.vector_store == "postgres":
        if not settings.postgres_dsn:
            raise ValueError("POSTGRES_DSN is required when VECTOR_STORE is postgres")
        from backend.postgres_store import PostgresVectorStore

        return PostgresVectorStore(
            dsn=settings.postgres_dsn,
            tenant_id=settings.tenant_id,
            storage_dir=str(settings.stored_documents_dir),
            embedding_dimensions=settings.embedding_dimensions,
            blob_store=blob_store,
            pool_connect_timeout_seconds=settings.postgres_connect_timeout_seconds,
            pool_statement_timeout_ms=settings.postgres_statement_timeout_ms,
            pool_max_size=settings.postgres_pool_max_size,
            pool_timeout_seconds=settings.postgres_pool_timeout_seconds,
            vector_search_mode=settings.postgres_vector_search_mode,
            hnsw_candidates=settings.postgres_hnsw_candidates,
            shared_pool=shared_pool,
        )
    from backend.rag_engine import SQLiteVectorStore

    return SQLiteVectorStore(
        db_path=str(settings.rag_db_path),
        storage_dir=str(settings.stored_documents_dir),
        blob_store=blob_store,
    )


def build_legal_holds(settings: Settings, vector_store):
    """The holds file and the hold records that belong to this store. Records that cannot be used
    do not stop the start: questions are still answered, and every delete and replacement is refused."""
    from backend.hold_records import HoldRecordsUnavailable, records_for
    from backend.legal_hold import LegalHolds

    records = records_for(vector_store)
    try:
        records.prepare()
    except HoldRecordsUnavailable as exc:
        logging.getLogger(__name__).error("legal hold records cannot be used (%s); deletes and replacements are refused", exc)
    return LegalHolds(settings.legal_holds_file, records=records)


def build_dependencies(settings: Settings, *, pools: SharedPools | None = None,
                       shared: AppDependencies | None = None,
                       queue_override: Any | None = None) -> AppDependencies:
    """Everything one tenant (`settings.tenant_id`) is served with.

    A deployment with several tenants calls this once per tenant. `shared` is another tenant's
    result, from which the parts that hold no tenant's data are reused: the queue, the
    authenticator, the model client and the reranker. Everything else is built anew, so the
    objects of two tenants have no state in common. A tenant with an SQS queue of its own gets
    that queue instead of the shared one; `queue_override` passes in one already built."""
    blob_store = _build_blob_store(settings)
    if queue_override is not None:
        queue = queue_override
    elif shared is None or (
        settings.queue_provider == "sqs"
        and (settings.sqs_queue_url, settings.sqs_dlq_url)
        != (shared.settings.sqs_queue_url, shared.settings.sqs_dlq_url)
    ):
        queue = _build_queue(settings)
    else:
        queue = shared.queue
    state_pool = _build_state_pool(settings, pools.state if pools is not None else None)
    job_store = _build_job_store(settings, state_pool)

    vector_store = build_vector_store(settings, blob_store=blob_store,
                                      shared_pool=pools.vectors if pools is not None else None)
    authenticator = shared.authenticator if shared is not None else _build_authenticator(settings)
    from backend.claims_source import build_claims_source

    claims_source = build_claims_source(settings)
    claim_access_policy = _build_claim_access_policy(settings, claims_source)
    # Built here so that every holder of the store (API, ingestion worker, scripts) is refused
    # when it tries to delete or replace a document under legal hold.
    from backend.legal_hold import guard_store

    legal_holds = build_legal_holds(settings, vector_store)
    guard_store(vector_store, legal_holds)
    audit_sink = _build_audit_sink(settings, state_pool)

    def _record_hold_change(added: list[str], removed: list[str], everything: bool) -> None:
        import uuid

        audit_sink.record({
            "event": "legal_hold_change", "request_id": f"sys_{uuid.uuid4().hex}", "tenant_id": settings.tenant_id,
            "subject": "system:legal-holds-file", "outcome": "reloaded", "hold_everything": everything,
            "added": added[:50], "added_count": len(added), "removed": removed[:50], "removed_count": len(removed),
        })

    legal_holds.on_change = _record_hold_change
    rate_limiter = _build_rate_limiter(settings, state_pool)
    llm_client = shared.llm_client if shared is not None else _build_llm_client(settings)
    reranker = shared.reranker if shared is not None else _build_reranker(settings)

    return AppDependencies(
        settings=settings,
        vector_store=vector_store,
        queue=queue,
        job_store=job_store,
        authenticator=authenticator,
        claim_access_policy=claim_access_policy,
        claims_source=claims_source,
        legal_holds=legal_holds,
        audit_sink=audit_sink,
        rate_limiter=rate_limiter,
        llm_client=llm_client,
        reranker=reranker,
        state_pool=state_pool,
    )


def _tenant_scope(dependencies: AppDependencies):
    """What a request or a queued job of one tenant works with: the attributes of the runtime
    that belong to a tenant (`backend.api.TENANT_ATTRIBUTES`), and nothing else. A single-tenant
    app keeps them on the runtime itself."""
    from types import SimpleNamespace

    from backend.agentic_router import AgenticRAGRouter
    from backend.blob_store import LocalDocumentBlobStore
    from backend.ingestion import IngestionService

    settings = dependencies.settings
    return SimpleNamespace(
        settings=settings,
        vector_store=dependencies.vector_store,
        agentic_router=AgenticRAGRouter(claims_source=dependencies.claims_source),
        claims_source=dependencies.claims_source,
        legal_holds=dependencies.legal_holds,
        _claim_access_policy=dependencies.claim_access_policy,
        _audit_sink=dependencies.audit_sink,
        _rate_limiter=dependencies.rate_limiter,
        ingestion_job_store=dependencies.job_store,
        ingestion_service=IngestionService(
            queue=dependencies.queue if settings.ingestion_mode == "async" else None,
            job_store=dependencies.job_store,
        ),
        _async_blob_store=dependencies.vector_store.blob_store or LocalDocumentBlobStore(
            settings.stored_documents_dir / "ingest_queue"),
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from threading import Lock
    from fastapi.middleware.cors import CORSMiddleware
    from backend.embedding_model_check import check_at_startup as check_embedding_model_at_startup
    from backend.ingestion_worker import TenantIngestionWorker, build_ingestion_worker
    from backend.api import register_routes
    from backend.logging_setup import configure_logging
    from backend.metrics import Metrics, register_runtime_gauges

    resolved = settings or get_settings()
    resolved.validate_for_environment()
    configure_logging(resolved.log_level, resolved.log_format)
    if resolved.app_env == "production" and resolved.production_allow_local_state:
        logging.getLogger(__name__).warning(
            "PRODUCTION_ALLOW_LOCAL_STATE is set: production is running with per-node state "
            "(vector_store=%s, object_storage=%s, queue=%s). Single-node pilot only; do not run replicas.",
            resolved.vector_store, resolved.object_storage_provider, resolved.queue_provider,
        )
    for path in (resolved.rag_db_path, resolved.jobs_db_path, resolved.audit_log_path):
        path.parent.mkdir(parents=True, exist_ok=True)
    pools = _build_shared_pools(resolved)
    dependencies = build_dependencies(resolved, pools=pools)
    # The other tenants of the deployment. `resolved` and `dependencies` are TENANT_ID's.
    # One queue object for each distinct queue, however many tenants use it.
    queues = {(resolved.sqs_queue_url, resolved.sqs_dlq_url): dependencies.queue}
    others: dict[str, AppDependencies] = {}
    for tenant_id in resolved.tenant_ids:
        if tenant_id == resolved.tenant_id:
            continue
        tenant_settings = resolved.for_tenant(tenant_id)
        key = (tenant_settings.sqs_queue_url, tenant_settings.sqs_dlq_url)
        others[tenant_id] = build_dependencies(tenant_settings, pools=pools, shared=dependencies,
                                               queue_override=queues.get(key))
        queues.setdefault(key, others[tenant_id].queue)
    runtime = SimpleNamespace(
        **vars(_tenant_scope(dependencies)),
        # Every other tenant's scope by tenant id. A request is only ever given the one its
        # verified identity names (`scope_of` in backend/api.py).
        tenant_scopes={tenant_id: _tenant_scope(tenant) for tenant_id, tenant in others.items()},
        embedding_engine=None, embedding_lock=Lock(),
        _authenticator=dependencies.authenticator,
        _llm_client=dependencies.llm_client, _reranker=dependencies.reranker,
        _ingestion_worker=None,
        _state_pool=dependencies.state_pool,
        _metrics=Metrics(),
        _tracing=_build_tracing(resolved),
    )

    @asynccontextmanager
    async def lifespan(app):
        from contextlib import ExitStack
        from datetime import datetime, timedelta, timezone

        with ExitStack() as stack:
            def _register_close(obj) -> None:
                close = getattr(obj, "close", None)
                if callable(close):
                    stack.callback(close)

            if runtime._tracing is not None:
                stack.callback(runtime._tracing.shutdown)  # flushes spans still in the batch
            if pools is not None:
                stack.callback(pools.close)
            if dependencies.state_pool is not None:
                stack.callback(dependencies.state_pool.close)
            for queue in {id(tenant.queue): tenant.queue for tenant in (dependencies, *others.values())}.values():
                stack.callback(queue.close)
            for tenant in (dependencies, *others.values()):
                _register_close(tenant.claims_source)
            _register_close(dependencies.vector_store)
            _register_close(dependencies.reranker)

            if pools is not None:
                pools.check_role()
            for tenant in (dependencies, *others.values()):
                try:
                    cutoff = datetime.now(timezone.utc) - timedelta(days=resolved.job_retention_days)
                    tenant.job_store.sweep_terminal(tenant.settings.tenant_id, cutoff)
                except Exception as exc:
                    logging.getLogger(__name__).warning("startup job retention sweep failed: %s", type(exc).__name__)
                # Before the worker starts: a replica configured with another embedding model than the
                # one the corpus was embedded by must not ingest or answer (backend/embedding_model_check.py).
                check_embedding_model_at_startup(tenant.settings, tenant.vector_store)
            if runtime._ingestion_worker is not None:
                runtime._ingestion_worker.start()
                stack.callback(runtime._ingestion_worker.stop)
            yield

    # Outside development/test, the interactive docs/schema are not served:
    # they map the whole API surface for an unauthenticated caller.
    docs_kwargs: dict[str, Any] = (
        {} if resolved.app_env in {"development", "test"}
        else {"docs_url": None, "redoc_url": None, "openapi_url": None}
    )
    # FastAPI's own OpenTelemetry integration (0.165+) is switched off, whatever
    # the environment says. When a global provider is configured, or
    # FASTAPI_OTEL_AUTO_CONFIGURE=true, it would put the raw URL path and query
    # string (claim ids, filenames) on every span and export unhandled
    # exceptions with their messages and stack traces. backend/tracing.py
    # emits the request and pipeline spans instead, from an allowlist.
    app = FastAPI(
        title="ClaimsRAG API", lifespan=lifespan,
        telemetry={"tracing": False, "metrics": False, "logs": False, "auto_configure": False},
        **docs_kwargs,
    )
    app.state.settings = resolved
    app.state.dependencies = dependencies
    app.state.runtime = runtime
    # add_middleware inserts at the front, so adding this first makes it the
    # innermost user middleware: it catches route exceptions, and its 500 still
    # passes through the header/request-id middleware added after it.
    app.add_middleware(UnhandledErrorMiddleware)
    app.add_middleware(CORSMiddleware, allow_origins=list(resolved.cors_origins),
                       allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
    from backend.body_limits import BodyLimitMiddleware
    app.add_middleware(BodyLimitMiddleware, settings=resolved)
    app.add_middleware(OriginCheckMiddleware, settings=resolved)
    if "development" in resolved.auth_providers:
        from starlette.middleware.trustedhost import TrustedHostMiddleware
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(resolved.allowed_hosts))
    register_routes(app, runtime)
    if resolved.ingestion_mode == "async":
        deps_by_tenant = {resolved.tenant_id: dependencies, **others}

        def worker_for(scope, tenant_id):
            return build_ingestion_worker(
                scope.settings, scope.vector_store, scope._async_blob_store,
                lambda: runtime._get_embedding_engine(), job_store=scope.ingestion_job_store,
                queue=deps_by_tenant[tenant_id].queue,
            )

        if resolved.multi_tenant:
            runtime._ingestion_worker = TenantIngestionWorker(
                dependencies.queue,
                {resolved.tenant_id: worker_for(runtime, resolved.tenant_id),
                 **{tenant_id: worker_for(scope, tenant_id) for tenant_id, scope in runtime.tenant_scopes.items()}},
                poll_interval_seconds=resolved.worker_poll_interval_seconds,
                fair_batch_size=resolved.worker_fair_batch_size,
            )
        else:
            runtime._ingestion_worker = worker_for(runtime, resolved.tenant_id)
        # The worker's thread is not a request: nothing else binds these for it.
        runtime._ingestion_worker.instrument(metrics=runtime._metrics, tracing=runtime._tracing)
    register_runtime_gauges(runtime._metrics, runtime)
    return app
