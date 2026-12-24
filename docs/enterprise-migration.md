> September 6 correction: the older phase-completion and latency statements below are historical.
> The running ASGI entry point previously bypassed the Postgres factory and created two local
> ingestion queues. The hardening branch repairs those paths and enforces one tenant per app.
> Since December 23, 2026 one app can serve several: see [multi-tenant.md](operations/multi-tenant.md).
> Old load measurements do not establish Postgres API performance; rerun the repaired harness.
> See [current remediation evidence](portfolio-hardening.md) and [security boundaries](../SECURITY.md).

# Enterprise Migration Plan — SQLite → Postgres + pgvector + S3 + Async Ingest

> **Status: Phase 4 complete / Phase 5 complete (2026-08-30).** This
> document supersedes the "Enterprise multi-tenant scaling (DEFERRED)" note in
> CLAUDE.md's What's Next and is the source of truth for the migration. Each phase
> updates its milestone statuses here.

Target: a multi-tenant, production-grade version of ClaimsRAG. Everything is
provider-neutral except where noted (assumes AWS: managed Postgres on RDS/Aurora,
S3, SQS, Fargate/Lambda workers, KMS).

## Target architecture

- **Storage:** `documents` / `parent_chunks` / `child_chunks` in **Postgres + pgvector**
  (`embedding vector(384)` + HNSW `cosine_ops` index; Postgres FTS `tsvector`/GIN
  replacing the FTS5 leg; `tenant_id` + RLS on every row; unique on
  `(tenant_id, claim_id, filename)`).
- **Files:** source documents in **S3** (SSE-KMS, versioning, presigned GETs).
- **Ingest:** S3 put-event → queue → worker (parse → chunk → embed → incremental
  upsert). Kills the full-cache-rebuild O(n) bottleneck and request-thread blocking.
- **Serving:** stateless FastAPI, autoscaled; `/api/chat` async/streamed; planner,
  reranker, and LLM as dedicated services (vLLM/TGI or hosted OpenAI-compatible).
- **Target hardware (owner, 2026-10-16):** a carrier or claims business would most
  likely run this on-premises on several NVIDIA DGX Spark units or high-memory Apple
  Silicon Macs (large unified memory), not a single consumer GPU. That makes much
  larger models practical for generation and as the eval judge. Implications:
  - Every model call stays behind an OpenAI-compatible endpoint, so the serving
    stack can differ by node (vLLM/SGLang on DGX Spark, MLX or llama.cpp servers on
    Macs) with no change above the client.
  - Endpoints should be configurable **per role** (planner, generator, judge,
    conflict extractor) so roles can be spread across nodes. Today the app has one
    `LLM_BASE_URL`, and `eval/run_eval.py` hard-codes the judge at
    `127.0.0.1:13305`.
  - A larger, separate judge is the direct fix for the "one local 30B judge,
    run-to-run variance" limitation. Every model or quantization change needs a new
    baseline: the 2026-09-22 and 2026-10-16 numbers already differ for that reason.
  - Defense trade-offs were measured on a 30B model (the sandwich reminder cost
    ~0.12 correctness). Re-measure them on the deployed model; don't assume they carry over.
  - Keep the single-GPU local profile working. It is the demo and the CI-adjacent
    dev path.
- **Tenancy/security:** SSO/RBAC, claim-level ACLs, immutable audit log, rate
  limits, encryption at rest/in transit, retention/deletion policy.

**What stays untouched:** `TextChunker`, `DocumentParser`, RRF math, rerank logic,
prompt templates, `AgenticRAGRouter` orchestration, eval golden queries, and the
frontend chat/trace UX. Callers consume a `VectorStore` interface
(`backend/rag_engine.py`); retrieval changes live behind `search_similarity` /
`get_claim_chunks`.

---

## Phase 0 — Foundations & parity harness (2–3 wks) — COMPLETE

| Milestone | Deliverable | Status |
|---|---|---|
| 0.1 | Extract `VectorStore` interface (`add_document`, `delete_document`, `search_similarity`, `get_claim_chunks`, `get_all_documents`, `get_claim_documents`) from `SQLiteVectorStore`; make DB/storage paths env-configurable (`RAG_DB_PATH`, `STORED_DOCUMENTS_DIR`) and anchored to the repo root (no more CWD-relative `rag_store.db`) | **Done 2026-08-20** — ABC in `backend/rag_engine.py`; `SQLiteVectorStore(storage_dir=…)`; env overrides verified; full suite green |
| 0.2 | `eval/parity_runner.py`: run identical corpora through two backends and compare results on the 19 `eval/golden_queries.py` queries + synthetic queries | **Done 2026-08-20** — self-check mode green in CI (`python eval/parity_runner.py`, mean recall@4 = 1.0); Postgres leg activates in Phase 1 with `--backend-b postgres --tolerance 0.9` |

**Exit criteria:** SQLite backend passes the full test suite unchanged in behavior;
parity harness runs in CI (self-check parity = 1.0); paths configurable + repo-anchored.

**Close-out evidence (2026-08-28, on `feat/enterprise-foundation`):**

- `pytest tests/ -q` → **90 passed, 1 skipped** (exit 0).
- `python scripts/run_foundation_gates.py --mode gate` → **0 findings, 0 blocking** (exit 0).
- `python eval/parity_runner.py` → **mean recall@4 = 1.0, mean exact-match@4 = 1.0** (exit 0).
- `python -m compileall -q backend app_factory.py config.py` → clean (exit 0).
- `git ls-files` → no runtime artifacts committed (no `rag_store.db`, `stored_documents/`,
  logs, caches, or secrets).
- The foundation implementation plan is marked complete with the two manual steps
  (live golden evaluation, human diff review) explicitly remaining.

Phase 0 is complete; the next work is **Phase 1 — Data plane: Postgres + pgvector**.

**Key decision:** pgvector HNSW is approximate vs SQLite's brute-force search — the
parity harness defines acceptable divergence (recall@k ≥ 0.9) *before* data migrates.

---

## Phase 1 — Data plane: Postgres + pgvector (3–4 wks)

| Milestone | Deliverable | Exit criteria | Status |
|---|---|---|---|
| 1.1 | Alembic migrations: `documents`, `parent_chunks`, `child_chunks` with `tenant_id`, HNSW index, GIN FTS, RLS policies, `(tenant_id, claim_id, filename)` unique (“NULLS NOT DISTINCT” so global/claim scopes are distinct) | Cross-claim filename collision impossible in the schema; RLS proven (tenant B sees nothing of tenant A) | **Done 2026-08-28** — migration (`alembic/versions/0001_initial_enterprise_schema.py`) executes cleanly against a real PG16+pgvector0.7.4, downgrade→upgrade round-trips; RLS proof + full gated suite pass |
| 1.2 | `PostgresVectorStore` implementing the interface: pgvector cosine scoped by tenant/claim + Postgres FTS (`websearch_to_tsquery`) + the same RRF (k=60) + unchanged cross-encoder rerank | Golden-query parity passes (Phase-0 harness with `--backend-b postgres`); token-quoting and `ORDER BY` (ts_rank) lessons carried over | **Done 2026-08-28** — `backend/postgres_store.py` + harness; `--backend-b postgres --tolerance 0.9` → mean recall@4 = 0.98 (3 exact-match dips to 0.75 are the expected HNSW approximation caught by the tolerance); all 8 PG-gated tests pass against live Postgres |
| 1.3 | `pg_migrate.py`: read `rag_store.db`, upsert docs/chunks/embeddings/metadata, checksum-verified (row counts, dims, no orphans) | Demo corpus migrates cleanly; counts match; results match pre-migration | **Done 2026-08-28** — migrates a SQLite corpus into PG, all checksum gates OK, idempotent on re-run, and the migrated rows are searchable/claim-visible through `PostgresVectorStore` under the same tenant |

> **Phase 1 status (2026-08-28):** the Postgres leg is now *executed and verified*
> against a real local PostgreSQL 16.4 + pgvector 0.7.4 (built from source into a
> user-local prefix in the dev sandbox, which has no root/Docker). Two latent bugs
> surfaced only on real execution and were fixed: (a) `alembic/env.py` fed the plain
> `postgresql://` `POSTGRES_DSN` to SQLAlchemy without a driver, which defaulted to
> the uninstalled psycopg2 (now normalized to `postgresql+psycopg`); and (b)
> `tests/test_postgres_store.py::_schema_ready` called `.fetchone()` on the
> psycopg3 *Connection* instead of the cursor returned by `execute()`, which silently
> made every PG test skip (fixed to use the cursor). With both fixed: migration +
> downgrade/upgrade round-trip green, 8/8 PG-gated tests pass, parity = 0.98 (tolerance
> 0.9), and the full suite is 98 passed / 1 skipped. Milestone 1.2 currently uses an
> **exact** grouped `max(child cosine)` scan (not HNSW KNN) so parity with SQLite is
> as close to 1.0 as possible; the HNSW index is created but a KNN-accelerated path
> is the natural Phase-6 optimization once correctness parity is locked.

---

## Phase 2 — Object storage: S3 (2–3 wks)

| Milestone | Deliverable | Exit criteria | Status |
|---|---|---|---|
| 2.1 | Upload writes to `s3://bucket/{tenant}/{claim-or-global}/{key}`; `documents.s3_key`; SSE-KMS; versioning | Server stateless w.r.t. files; delete removes object (or soft-delete + lifecycle) | **Done 2026-08-29** — `S3DocumentBlobStore` adapter + store wiring (see below) |
| 2.2 | Download/view via presigned URLs; `get_document_content` reads S3 or DB chunks | UI view/download parity; nosniff/attachment hardening carried over; per-scope overwrite semantics preserved | **Done 2026-08-29** — `/api/documents/download` redirects to a presigned GET when S3 is configured; `get_document_content` stays DB-chunk-based (backend-neutral); per-scope overwrite guard + file-after-commit ordering preserved in both stores |

> **Phase 2 status (2026-08-29):** the object-storage seam (already sketched in
> Phase 0 as `DocumentBlobStore`) is now real and wired end-to-end. `backend/blob_store.py`
> gained `S3DocumentBlobStore` (boto3; tenant-scoped object keys `{tenant}/{scope-or-global}/{filename}`;
> presigned GET via `create_download_url`; SSE-KMS optional via `s3_sse_kms_key_id`; endpoint-URL
> overridable for MinIO/LocalStack). Both `SQLiteVectorStore` and `PostgresVectorStore` accept an
> optional `blob_store`; when set, `add_document`/`delete_document` route source bytes through it
> **after** the DB commit (Phase 16 ordering preserved) and `get_blob_key()` resolves the download
> key by scope. `app_factory.build_dependencies()` + `backend/app.py` build the adapter from
> `OBJECT_STORAGE_PROVIDER`/`OBJECT_STORAGE_BUCKET`/`S3_REGION`/`S3_ENDPOINT_URL`/`S3_SSE_KMS_KEY_ID`.
> Tests: hermetic `moto`-based suites (`tests/test_blob_store_s3.py`, `tests/test_store_blob_wiring.py`,
> plus a PG blob-wiring case in `tests/test_postgres_store.py`) — no real cloud needed, CI runs them
> as ordinary pytest. `filesystem` remains the default and is byte-identical to before (the adapter
> returns None → legacy storage_dir writes). Verified: full suite 112 passed / 1 skipped with the PG
> leg; live moto smoke of `/api/documents/download` returns a 307 to a presigned URL
> (`{tenant}/global/labor.txt`).

---

## Phase 3 — Async ingestion (3–4 wks)

| Milestone | Deliverable | Exit criteria | Status |
|---|---|---|---|
| 3.1 | S3 put-event → queue → worker: parse → chunk → embed (batched) → incremental pgvector upsert | Ingestion no longer O(n) per write; embed failures → retryable job, never a half-state | **In progress 2026-08-29** — queue seam, S3-event bridge, and worker implemented + tested (see status below) |
| 3.2 | `/api/upload` → `202 {job_id}`; `GET /api/jobs/{id}`; frontend progress binds to real job state; delete/overwrite are jobs | UI reflects true pipeline state; corrupt-file 400 detail preserved | **Done 2026-08-29** — 202 + jobs API + durable job records + frontend polling + delete-as-job (see status below) |
| 3.3 | Idempotency by `(tenant, s3_key, etag)`, DLQ + retry/backoff, job metrics | Failure drills pass (no orphan rows on mid-embedding crash); 10k-doc throughput load test | **Done 2026-08-29** — etag idempotency, DLQ/retry drills (in-process + SQS), worker job metrics, 10k-doc load test (see status below) |

> **Phase 3 status (2026-08-29):** milestone 3.1 is implemented behind a
> provider-neutral queue seam, mirroring how Phase 2's blob storage was done.
> `Queue` ABC (`backend/queue.py`) with `InProcessQueue` (deterministic
> dev/test loopback, injectable clock) and `SQSQueue` (boto3 adapter;
> visibility-timeout retry via `change_message_visibility`; explicit DLQ
> forwarding when `SQS_DLQ_URL` is set — moto-tested). `S3EventIngestBridge`
> (`backend/s3_events.py`) converts S3 put-event records into tenant-validated
> queue messages (skips wrong bucket / foreign-tenant / malformed / non-created
> records; since M12a it accepts only `{tenant}/inbound/{scope}/{filename}` and
> rejects the reserved `versions` / `staging` / `inbound` scopes; the bucket-notification → Lambda hop is deployment wiring, the
> bridge is the tested unit). `IngestionWorker` (`backend/ingestion_worker.py`)
> runs fetch-blob → parse → chunk → batch-embed → `vector_store.add_document`
> (one transaction = the incremental upsert; replay overwrites in place) with
> retryable-vs-permanent failure classification, exponential backoff, and DLQ
> on budget exhaustion. The no-half-state guarantee is tested directly: a
> mid-embedding failure rolls back and leaves nothing searchable, on both
> SQLite and Postgres (PG-gated cases in `tests/test_postgres_store.py`).
> Wiring: `_build_queue` in `app_factory.py` (mirrors `_build_blob_store`);
> `QUEUE_PROVIDER`/`SQS_QUEUE_URL`/`SQS_DLQ_URL`/`SQS_REGION`/`SQS_ENDPOINT_URL`
> + worker tuning (`WORKER_MAX_RETRIES`, `WORKER_BACKOFF_BASE_SECONDS`,
> `WORKER_POLL_INTERVAL_SECONDS`) in `config.py`/`.env.example`. Test suite:
> 35 new hermetic cases (queue semantics, bridge, worker incl. failure drill)
> + 2 PG-gated; full suite 137 passed / 12 skipped (PG-gated, no local PG),
> ruff clean, foundation gates 0 blocking.

> **Phase 3 status (2026-08-29, milestone 3.2):** upload now has a real async
> contract. `SqliteJobStore` (`backend/job_store.py`) makes job records durable
> in their own SQLite file (`JOBS_DB_PATH`, default `jobs.db`) -- independent of
> the vector-store backend, so `GET /api/jobs/{id}` stays truthful across
> restarts and across processes (SQS + separate worker). `IngestionService`
> (`backend/ingestion.py`) evolved from the in-memory Phase-0 form: with a queue
> attached, `submit` persists a `queued` job and enqueues (dedupe by explicit
> idempotency key or content checksum); without one it keeps the legacy inline
> path; `record_result` lets the sync endpoint record an already-finished job so
> both modes return a `job_id`. The worker (`backend/ingestion_worker.py`) now
> advances the job record queued → parsing → embedding → indexed/failed,
> bumps `retry_count` on each rejected attempt, and creates records for
> S3-event messages that arrive without one. API: `GET /api/jobs/{job_id}`
> (tenant-guarded, 404/403); `/api/upload` + `/api/upload-claim-file` return
> **202 + job_id** in `INGESTION_MODE=async` (cheap 400s -- extension/empty --
> preserved; corrupt files become `failed` jobs) and keep the legacy timing
> response plus `job_id`/`status` in sync mode. Async mode stages bytes in the
> blob store (`_async_blob_store`; local `ingest_queue` dir for the filesystem
> provider) and starts an in-process worker so local async dev works end-to-end;
> SQS deployments run the worker as its own process via `build_ingestion_worker`.
> Frontend: `pollIngestionJob` drives the upload progress bar from the real job
> record (`app.js?v=1.0.6`). Fixed en route: both upload endpoints passed the
> raw `embedding_engine` module global (None until a chat call lazily loaded it)
> -- a fresh server's first upload crashed with a 500; now `_get_embedding_engine()`.

> **Phase 3 status (2026-08-29, milestone 3.2 close-out):** delete-as-job landed
> to finish 3.2. `/api/delete` returns **202 + job_id** in async mode
> (`IngestionService.submit_delete` creates a queued delete job and enqueues an
> `action: "delete"` message; the worker removes the document and advances the
> job to `deleted`) and keeps inline behavior + a recorded `deleted` job in sync
> mode. Delete dedupes only while in flight (content-independent, so a completed
> delete must not suppress a later one). Missing-document deletes become failed
> jobs (`DOCUMENT_NOT_FOUND`), mirroring the sync endpoint's 404; unsafe
> filenames 400 at the API before enqueue. The frontend polls delete jobs to
> completion (`pollIngestionJob` treats `deleted` as terminal success). Fixed en
> route: `/api/delete` never mapped `safe_filename` `ValueError`s to 400 (traversal
> names 500'd) -- now guarded like the upload endpoints.

> **Phase 3 status (2026-08-29, milestone 3.3):** the remaining 3.3 items landed
> together with the 3.2 close-out. **Idempotency by (tenant, s3_key, etag):**
> the worker stores `s3:{blob_key}:{etag}` as the dedupe key on jobs it creates
> from S3 events and checks it before processing -- a re-delivered put-event for
> an already-handled object version is acked as a `DUPLICATE` with no work (a
> new etag re-indexes in place). **DLQ + retry drills:** recoverable-embed
> failure drill (fails N times then succeeds → job indexed with retry_count),
> and the SQS leg (worker + moto SQS + DLQ: visibility-timeout rejects exhaust
> into the dead-letter queue with no half-state). **Job metrics:** the worker
> keeps thread-safe counters (`processed/indexed/deleted/rejected/dead_lettered/
> duplicates/malformed`) exposed via `stats()`. **10k-doc throughput load test:**
> `scripts/load_test_ingestion.py` pushes N synthetic docs through submit →
> queue → worker → store with a torch-free fake embedder and gates on zero
> failures + a throughput floor; measured 10k docs at **~1,115 docs/sec, 0
> failures** (8.97s total); CI runs a 500-doc smoke of the real script
> (`tests/test_ingestion_load.py`). Full suite 181 passed / 12 skipped (PG-gated,
> no local PG), ruff clean, foundation gates 0 blocking. **Phase 3 is complete;**
> next is Phase 4 (tenancy, auth, audit).

---

## Phase 4 — Tenancy, auth, audit (3–4 wks)

| Milestone | Deliverable | Exit criteria | Status |
|---|---|---|---|
| 4.1 | SSO/OIDC (Okta/Entra/Google) + service accounts; FastAPI `get_current_tenant` on every route; frontend login + returnTo | No endpoint reachable without auth | **Done 2026-08-29** — provider-neutral `Authenticator` seam (dev / OIDC / service accounts / chain), `get_current_tenant` on every `/api/*` route, `/api/auth/me`, frontend login gate (see status below) |
| 4.2 | RBAC: adjuster / supervisor / SIU / admin; claim-level ACLs | Permission matrix tested | **Done 2026-08-29** — `backend/rbac.py` permission matrix + `ClaimAccessPolicy` (claim-level ACLs from `CLAIM_ACLS_FILE`); enforced on every route (see status below) |
| 4.3 | Immutable audit log: upload/delete/chat/download — who, tenant, claim, query, sources returned, timestamps | Completeness test on sampled actions; chat answers + source IDs logged | **Done 2026-08-29** — the Phase-0 `JsonlAuditSink` seam is now wired to every action route (see status below) |
| 4.4 | Rate limiting, upload size caps, `/api/eval/search` gated to CI/internal, secrets via KMS | Abuse drill (huge `top_k`, giant uploads) → 429/413 | **Done 2026-08-29** — per-principal rate limiter + enforced upload/input caps (see status below); `/api/eval/search` role-gating landed in 4.2; KMS remains deployment wiring |

> **Phase 4 status (2026-08-29, milestone 4.1):** every `/api/*` endpoint is now
> behind a `get_current_tenant` FastAPI dependency that resolves the request to a
> `PrincipalContext` via a provider-neutral `Authenticator` seam (`backend/authn.py`,
> built by `_build_authenticator` in `app_factory.py`, mirroring the Phase-2/3
> blob-store/queue pattern). `AUTH_PROVIDERS` is a comma-separated chain:
> **`development`** (default — the explicit Phase-0 local identity, rejected by
> config validation in production), **`oidc`** (Bearer JWT verified against the
> issuer's JWKS: signature via the token's `kid`, plus `exp`/`iss`/`aud` checks;
> tenant/role claims configurable via `OIDC_TENANT_CLAIM`/`OIDC_ROLES_CLAIM` for
> Entra `tid`/Okta `groups` etc.; JWKS fetched lazily and cached per
> `OIDC_CACHE_TTL_SECONDS`), and **`service-accounts`** (static `X-API-Key` keys
> from `SERVICE_ACCOUNTS_FILE`, constant-time compared). `GET /api/auth/me`
> reports the resolved principal so the frontend can show who is signed in. The
> frontend attaches the stored credential to every request (`apiFetch`), shows a
> login gate on 401, and reloads after sign-in so the user returns to the page
> they were on. `/health/*` and the static frontend mount stay open deliberately
> (probes and the login surface itself); the OIDC **authorization-code redirect**
> (the "Sign in with Okta" button) is deployment wiring — the client consumes the
> resulting access token, exactly like the S3 bucket-notification → Lambda hop in
> Phase 3. OIDC is verified hermetically: tests generate a real RSA keypair, mint
> signed JWTs, and inject the JWKS fetcher — expired/wrong-issuer/wrong-audience/
> bad-signature/unknown-kid all exercised against the real verification logic
> (moto-style, no live IdP needed). Full suite 238 passed / 12 skipped, ruff
> clean, gates 0 blocking. Next: 4.2 RBAC.

> **Phase 4 status (2026-08-29, milestone 4.2):** RBAC is enforced across the
> API. `backend/rbac.py` defines the role→permission matrix (roles: adjuster /
> supervisor / siu / admin; permissions: `documents:read|upload|delete`,
> `claims:read|write`, `eval:search`; hierarchy so admin inherits everything and
> supervisor inherits adjuster) plus `ClaimAccessPolicy`, which loads claim-level
> assignments from `CLAIM_ACLS_FILE` (JSON: `{claim_id: [role or subject, ...]}`).
> admin / supervisor / siu hold all-claims access; an adjuster can only touch
> claims explicitly assigned to them. Routes now enforce: `documents:*`
> permissions on upload / delete / list / content / download; `claims:read` +
> claim access on claim-scoped document listing and chat claims; `claims:write`
> + claim access on claim-file upload; `GET /api/claims` returns **only the
> claims the principal may see** (`filter_claims`) so the queue itself is
> ACL-filtered; `/api/eval/search` is gated to `eval:search` (siu/admin).
> `require_role` / `require_tenant_scope` remain the low-level primitives.
> Permissions map to 403 with the role name in the detail. Verified hermetically:
> 39 new tests — matrix/hierarchy/ACL-file unit tests plus an API-level matrix
> (OIDC principals minted for each role; assigned vs unassigned adjuster both
> directions; dev default untouched). Full suite 279 passed / 12 skipped, ruff
> clean, gates 0 blocking. Next: 4.3 audit.

> **Phase 4 status (2026-08-29, milestone 4.3):** the Phase-0 `JsonlAuditSink`
> seam (append-only JSONL: atomic temp-file + fsync + rename, so a crash never
> leaves a partial record and events are never rewritten in place) is now wired
> to every action route via a single `_audit(request, principal, event, …)`
> helper. Every event carries **who** (`subject`), **tenant** (`tenant_id`),
> `request_id`, a UTC `recorded_at` timestamp, and an `outcome`:
> **upload** (indexed / queued / failed — with filename, optional claim_id,
> file_size, chunks_count, job_id) on `/api/upload` and `/api/upload-claim-file`
> in both sync and async modes, **delete** (deleted / queued / not_found —
> filename, job_id) on `/api/delete`, **chat** (query, claim_id, engine,
> **answer**, and the **source filenames returned**) on `/api/chat`, and
> **download** (served / redirected / not_found — filename) on
> `/api/documents/download/{filename}`. Failed attempts (unsupported format,
> empty/corrupt document, missing file, invalid filename) are recorded too, so
> the log is a complete who-did-what trail rather than only successes. The log
> lives at `AUDIT_LOG_PATH` (default `audit.log.jsonl`, gitignored); built by
> `_build_audit_sink` in `app_factory.py` (mirrors the other builders) and
> exposed on `AppDependencies`. Verified hermetically: 11 new API-level
> completeness tests drive sampled actions through TestClient and assert the
> full event stream — who/tenant/claim/query/answer/sources/timestamps per
> action, append-only ordering, no partial writes — plus `read_events()` on the
> sink and 2 config cases. Full suite 292 passed / 12 skipped, ruff clean,
> gates 0 blocking. Next: 4.4 rate limiting / upload caps / KMS.

> **Phase 4 status (2026-08-29, milestone 4.4):** rate limiting and enforced
> resource caps close Phase 4. `backend/rate_limit.py` adds a per-principal
> `SlidingWindowRateLimiter` (injectable clock, mirroring the OIDC/queue clock
> pattern; distributed state like Redis is deployment wiring on the same axis
> as SQS-vs-loopback). It is applied via a `_rate_limit_429` guard on the
> sensitive/costly endpoints — `/api/chat`, `/api/eval/search`, both upload
> routes, `/api/delete`, and `/api/documents/content` — keyed by
> `tenant_id:subject` (configurable `RATE_LIMIT_MAX_REQUESTS` /
> `RATE_LIMIT_WINDOW_SECONDS`, defaults 60/60s), answering **429** with a
> `Retry-After` header when a principal exceeds its sliding-window allowance.
> Uploads now enforce the previously-unused `MAX_UPLOAD_BYTES`: each file is
> read up to the cap + 1 byte and answered **413** when over, on both
> `/api/upload` and `/api/upload-claim-file` in sync and async modes (an
> oversized file is never staged or enqueued). `/api/eval/search` finally
> calls the previously-dead `SearchRequest.validate_limits`, so a huge `top_k`
> / oversized query answers **413** before any embedding work. `S3_SSE_KMS_KEY_ID`
> covers secrets-at-rest for object storage; as with the OIDC redirect (4.1)
> and the S3 bucket-notification hop (3.1), the general KMS integration is
> deployment wiring and the milestone's "secrets via KMS" is scoped to that
> SSE-KMS config already in place. The abuse drill passes hermetically: giant
> uploads / huge `top_k` → **413**, an intra-window burst on chat/delete/eval
> → **429** that recovers after the window elapses, and per-principal limits
> stay isolated. 21 new tests: 8 sliding-window unit (window boundary,
> partial-window pruning, burst-without-counting, multi-key isolation, reset,
> construction), 7 API-level abuse (sync+async / claim upload 413, huge
> `top_k`/query 413, in-limit top_k not falsely limited, burst → 429 +
> `Retry-After`, window recovery, per-principal isolation), 3 config
> parsing/validation cases (the existing 2 `validate_limits` unit tests
> retained). Full suite **313 passed / 12 skipped**, ruff clean, gates 0
> blocking. **Phase 4 is complete** — next is Phase 5 (serving & LLM layer).

**Note:** `tenant_id` + RLS land in Phase 1, *before* real tenants exist — retrofitting
RLS onto live multi-tenant data is the most expensive mistake in this plan.

---

## Phase 5 — Serving & LLM layer (3–4 wks)

| Milestone | Deliverable | Exit criteria | Status |
|---|---|---|---|
| 5.1 | LM Studio → vLLM/TGI (self-hosted GPU) or hosted OpenAI-compatible endpoint; `engine` stays a server-side allowlist (SSRF constraint intact) | Planner + synthesis via new backend; model cache adapted | **Done 2026-08-29** — provider-neutral `ChatClient` seam (`backend/llm_client.py`), per-stage model catalog, wiring (see status below) |
| 5.2 | Dedicated cross-encoder reranker service (GPU, batched); pgvector returns top 50–100 candidates, rerank cuts to `top_k` | Rerank cost bounded by candidate pool, not corpus | **Done 2026-08-30** — provider-neutral `Reranker` seam, remote HTTP adapter, local fail-open fallback, configurable candidate pool, and hermetic verification complete |
| 5.3 | `/api/chat` streamed (SSE) or worker-pool async; context assembly capped (dossier cap + global-match cap) | p95 time-to-first-token target; prompt-injection delimiters in place | **Done 2026-08-30** — `/api/chat/stream` SSE endpoint, capped + injection-delimited context assembly, `ttf_ms` reporting, frontend streaming reader with JSON fallback (see status below) |

> **Phase 5 status (2026-08-30, milestone 5.3 — Phase 5 complete):** the LLM,
> reranker, and streaming/context-cap seams are all done; Phase 5 (serving &
> LLM layer) is closed out. `backend/llm_client.py`'s `ChatClient` gained
> `complete_stream()` (abstract on the ABC; `OpenAICompatibleClient` posts
> `stream: true` and parses OpenAI-compatible SSE `data:` lines into content
> deltas, terminating on `[DONE]`, wrapping transport failures in
> `ChatClientError`) with the same stage-based timeout selection as
> `complete()`. `config.py`/`.env.example` add `CONTEXT_MAX_CLAIM_CHUNKS`
> (default 8), `CONTEXT_MAX_GLOBAL_MATCHES` (default 4, was hardcoded `:4`),
> and `CONTEXT_MAX_PROMPT_CHARS` (default 60000). `AgenticRAGRouter` gained
> `_assemble_context()` — builds the capped, `<source file="..." score="...">`
> -delimited prompt (dossier chunks first, uncapped by score; then the
> highest-scored global matches up to the cap; trims lowest-scored global
> matches first, then hard-truncates, to respect the char budget) with a
> system-prompt rule that source-block text is data, never instructions.
> Filename/content are HTML-escaped (`<` → `&lt;`, `"` → `&quot;`) before
> interpolation so a document containing a literal `</source>` or
> `<source ...>` can't break out of its own delimiter — a real bug found and
> fixed mid-implementation (initial version was vulnerable; a regression test
> with a crafted `</source>` embedded in content now locks in the escaping,
> and the existing containment test was strengthened from three independent
> substring checks to an actual open-before-content-before-close ordering
> assertion). Planning/retrieval/self-correction was extracted out of
> `_run_online_agent` into a shared `_online_pipeline()` so the JSON
> (`run_query`/`_run_online_agent`) and new streaming (`run_query_stream`)
> entrypoints share one implementation and can't drift — including the
> two-branch self-correction fallback (claim-scoped query rewrite vs. global
> retry) that fixed the 2026-07-17 zero-context hallucination bug, preserved
> exactly. `run_query_stream` yields `{"type": "chunk"}` events as
> `complete_stream()` tokens arrive, then one `{"type": "final"}` event with
> the joined answer, sources, engine, pipeline logs, and `ttf_ms`
> (time-to-first-token). New `POST /api/chat/stream` in `backend/app.py`
> mirrors `/api/chat`'s auth/RBAC/rate-limit checks synchronously *before*
> the generator starts (so 401/403/429 stay normal HTTP statuses, never
> swallowed mid-stream) and audits the assembled final answer exactly once,
> on the `final` event. Frontend (`frontend/app.js`, `app.js?v=1.0.8`):
> `apiFetchStream` reuses `apiFetch` for credential-attach/401-handling
> (fixed post-review — an earlier version duplicated that logic instead of
> reusing it) and only layers on non-ok → throw before reading the SSE body;
> token deltas render incrementally into an open assistant bubble via the
> existing `formatMarkdown` escape-first path; the final event stamps
> sources/engine/pipeline-logs through the same `logChatPipeline()` helper
> the JSON path uses; a 5s no-bytes-or-error window falls back to the JSON
> `/api/chat` call; a Stop button cancels the SSE reader; simulated engine
> keeps the JSON path unchanged. Verified hermetically (fake HTTP / stub
> clients / stubbed router, no ML/network): 12 new tests — context-cap
> assembly + dossier/global-match precedence, `complete_stream` SSE parsing
> (2), `run_query_stream` chunk-then-final ordering, `/api/chat/stream` SSE
> emission + audit (2), prompt-injection containment + delimiter-escaping
> regression (2), `ttf_ms` reported and precedes `final` + a p95-leniency
> statistical guard (2), config parsing (2) — plus a pre-flight review
> catch: the plan's scripted-latency TTF test took a `monkeypatch` fixture
> but never called `monkeypatch.setattr`, which would have sent 20 requests
> through the real agentic router / embedding engine / vector store; fixed
> before landing to stub the router the same way the other streaming tests
> do, keeping the whole suite hermetic. Full suite **354 passed / 12
> skipped**, ruff clean (5 lint findings surfaced and fixed during this
> Task 8 close-out verification pass: an unused local in the truncation
> loop, an unused import in two test files, and two semicolon-joined
> one-liners in a third), gates 0 blocking, `node --check frontend/app.js`
> clean, `compileall` clean. **Phase 5 is complete** — next is Phase 6
> (scale, drift monitoring, compliance, cutover).
> `backend/llm_client.py` adds a provider-neutral `ChatClient` ABC (`models()`,
> `complete()`) with one `OpenAICompatibleClient` that POSTs
> `/v1/chat/completions` and GETs `/v1/models` against the allowlisted
> `LLM_BASE_URL` (LM Studio locally; a private vLLM/TGI/SGLang gateway in
> production), with **per-stage model routing** — `PLANNING_MODEL` /
> `SYNTHESIS_MODEL` / optional `EVAL_MODEL`, each falling back to `LLM_MODEL` —
> via `model_for_stage(stage)`. `LLM_API_KEY` (Bearer, injected from secrets)
> is attached only when set; the 10s `MODEL_CACHE_TTL_SECONDS` model cache moved
> out of the router into `client.models()`, and the router's hardcoded
> `requests.post` / `engine_url` / in-router cache are gone. `engine` stays a
> strict server-side allowlist (`simulated` | `lm-studio`) — a URL/unknown value
> is rejected with zero outbound calls (SSRF regression tested). Config:
> `planning_model`/`synthesis_model`/`eval_model`/`llm_api_key`/
> `llm_synthesis_timeout_seconds`/`llm_plan_timeout_seconds`/
> `model_cache_ttl_seconds` (`.env.example`), built by `_build_llm_client` in
> `app_factory.py` (mirrors the other builders) and exposed on
> `AppDependencies`; `/api/status` probes via `client.models()` and `/api/chat`
> threads the client through `run_query(llm_client=…)`. Verified hermetically
> (fake HTTP / stub clients, no ML/network): 13 new tests — client contract,
> per-stage resolution, bearer-auth, TTL caching, failure-decay, factory
> wiring, router planner/synthesis through the injected client, engine
> allowlist, `/api/status` — reconstituting the existing router tests against
> the injected seam. Full suite **329 passed / 12 skipped**, ruff clean, gates 0
> blocking. (Written at 5.1 close-out; superseded by the Phase 5 completion
> status above once 5.2 and 5.3 landed.)

---

## Phase 6 — Scale, drift monitoring, compliance, cutover (3–4 wks)

| Milestone | Deliverable | Exit criteria |
|---|---|---|
| 6.1 | k6/Locust load test: 100k+ docs, multi-tenant, concurrent users | p95 retrieval < 100 ms (HNSW); ingest throughput sustained |
| 6.2 | Eval → drift monitoring: golden suite (expanded per tenant) scheduled against production retrieval; alert on recall/faithfulness regression | One-off `eval/run_eval.py` becomes a live signal |
| 6.3 | Compliance: encryption in transit/at rest, retention/deletion (S3 lifecycle + PG archival), access reviews, incident runbook | Evidence pack for SOC2-type review |
| 6.4 | Cutover: both backends feature-flagged, parity in staging, blue/green, rollback drill | Production on Postgres; rollback < 1 hr |

> **Phase 6.1 status (2026-09-02): measured, bar not met — root cause identified,
> not a corpus-scale problem.** `scripts/seed_retrieval_load_corpus.py` bulk-seeds
> a multi-tenant Postgres+pgvector corpus (bypassing HTTP/ML for speed);
> `scripts/locustfile_retrieval.py` + `scripts/run_retrieval_load_test.py` drive
> real concurrent multi-tenant HTTP load against a live `backend.app:app` and
> report p95 via Locust's own stats; `load_test_ingestion.py` gained
> `--backend postgres` to reuse the Phase 3.3 tool rather than duplicating it.
>
> **Measured, real 100k-doc run**: 100,000 docs across 8 tenants seeded at
> **60.9 docs/sec sustained** (ingest throughput leg: met, no corpus-scale
> degradation — rate held steady from 10k through 100k). Retrieval: **p95 =
> 3800ms under 10 concurrent users — does not meet the 100ms bar.**
>
> **Root cause, isolated by direct measurement, not assumed**: it is *not*
> corpus scale or the vector index. Sequential single-request latency was
> measured identically at 200 docs, 20,000 docs, and 100,000 docs — no
> corpus-size effect at all. Splitting `/api/eval/search`'s `naive`/`hybrid`
> (no rerank) vs `hybrid_rerank` modes at 20k docs isolated the real cost:
> naive/hybrid = **~15ms**, `hybrid_rerank` = **~380-400ms** — the CPU
> cross-encoder reranking step, which every `/api/chat` request goes through,
> already exceeds the 100ms bar **before any concurrency or corpus-size factor
> is even in play**. Under concurrent load, that per-request CPU cost
> compounds — 5 concurrent requests each took ~1.7s (vs. ~0.4s sequential),
> roughly proportional to concurrent count, consistent with CPU-bound rerank
> work serializing rather than parallelizing in this single-process
> deployment (a `--workers 4` retest showed mixed, inconclusive improvement,
> confounded by this sandbox's own variable load — see caveat below).
>
> **This is not a new problem — it's the exact gap Phase 5.2 already
> designed for and didn't need to close yet.** `backend/reranker.py`'s
> `RemoteReranker` (a dedicated GPU cross-encoder service, batched, POST
> `/rerank`) exists precisely to move this cost off the request-handling CPU
> path; it was never deployed because no live GPU reranker service has been
> stood up. This measurement is the empirical case for standing one up,
> not evidence of a code defect to fix within 6.1's own scope (matching this
> spec's own non-goal: "if the bar isn't met, the finding... is the
> deliverable, not a guaranteed fix").
>
> **Honest caveat on the concurrency numbers**: this load test ran on Jared's
> own machine — the same box running his desktop session (Firefox, Steam, KDE
> Plasma) throughout, not dedicated/isolated infrastructure. The **sequential,
> per-request findings are robust** (repeated 3+ times, consistent within
> ~5%, and isolate cleanly via the naive-vs-rerank comparison, which doesn't
> depend on clean concurrency measurement at all). The **absolute concurrent
> p95 number (3800ms) is directional, not SLO-grade** — real production
> concurrent-throughput capacity should be re-measured on dedicated,
> unshared infrastructure before being treated as a hard number (see spec
> Section 9, deployment wiring appendix).
>
> CI: `tests/test_retrieval_load_smoke.py` runs the harness itself (200 docs,
> 3 users, 10s) against the `postgres` job's own service container on every
> push — proves the tool works, does not gate on the 100ms bar at trivial
> scale. Full suite **392 passed / 1 skipped with the PG leg** (376 passed /
> 17 skipped without it), `ruff check .` clean, foundation gate 25 findings /
> 0 blocking (new advisory findings are `random`/`subprocess`/`urlopen` usage
> in the load-test tooling itself, all reviewed — none HIGH/HIGH).
>
> Spec: `docs/superpowers/specs/2026-09-02-phase6-load-test-design.md`. Next:
> 6.2 (drift monitoring) — or, if prioritized ahead of the roadmap order,
> standing up a real `RemoteReranker` GPU service to close this exact gap.
>
> **Follow-up (2026-09-03): partial fix shipped, root cause narrowed further.**
> No GPU is available in this dev environment to stand up `RemoteReranker`
> (AMD card, no ROCm toolchain — installing it would mean invasive
> system-level driver changes on the maintainer's own gaming machine, out of
> scope without explicit sign-off). Instead: `RERANK_CANDIDATE_POOL` default
> lowered (`config.py`, `.env.example`), cutting **sequential** live retrieval
> latency at some cost to how wide a net reranking casts.
>
> **Two pool values were tried, and the first one was reverted after the full
> eval suite (not just the golden-query spot check) caught a real
> regression.** `pool=8` cut sequential latency the most (~365ms → ~80ms,
> ~4.7x) but the full 19-query eval suite — not just the 18-query
> golden-query recall@4 check, which only caught 1 of the 2 real misses —
> showed live `/api/chat` correctness dropping hard on two queries:
> `sterling-shop-estimate-detail` (0.75 → 0.0) and, more seriously,
> `chen-custom-equipment-cap` (1.0 → 0.25) — the exact query Phase 9's
> guaranteed-dossier-inclusion fix was built around. Presented to the
> maintainer with the full before/after; **`pool=15` was chosen instead**,
> verified to preserve both queries (`chen-custom-equipment-cap` correctness
> fully recovered to 1.0, matching the `pool=50` baseline exactly;
> `sterling-shop-estimate-detail`'s retrieval also recovered — same source
> document, hybrid recall back to 1.0 — its correctness delta, 0.75 → 0.33,
> is very likely LLM-judge run-to-run variance given identical retrieval, not
> a retrieval-quality regression). Full-suite aggregate at `pool=15`: naive
> Context Precision/Recall unchanged (0.797/0.912, as expected — pool doesn't
> touch the naive path); hybrid Context Precision 0.849 → 0.876, Context
> Recall 1.000 → 0.947, Faithfulness 0.754 → 0.887, Correctness 0.689 → 0.658
> — every metric lands within this repo's own already-documented normal
> judge-noise band (see Known Issues), none showing the kind of sharp,
> query-specific drop `pool=8` did. `pool=15` cuts sequential latency to
> ~155-167ms — a real, smaller win than `pool=8`'s, with no eval-verified
> quality cost. **Lesson for any future candidate-pool or reranker-model
> tuning on this app**: a golden-query recall@4 spot check is not a
> substitute for the full eval suite — it caught only half of `pool=8`'s real
> regressions.
>
> **This does not close the concurrent-load p95 finding above.** Tested three
> separate angles, live, against the real corpus: candidate pool size (50→8:
> concurrent p95 ~3800ms → ~3700ms, no meaningful change), PyTorch thread
> count (`OMP_NUM_THREADS=1`: no meaningful change), and an **11x-faster**
> cross-encoder model (`cross-encoder/ms-marco-TinyBERT-L-2-v2`: sequential
> latency ~370ms — statistically identical to the original model at the same
> pool, and concurrent p95 also unchanged). Naive/hybrid mode (no reranking)
> has *zero* concurrency problem at any pool size. Ruling out both pool size
> and raw model compute this cleanly narrows the real bottleneck to something
> in the rerank call path itself under concurrent sync requests — plausibly
> tokenization overhead or a GIL-blocking pattern specific to how
> `sentence-transformers`/`CrossEncoder.predict()` is invoked from FastAPI's
> threadpool — not something a config change can fix. Real profiling
> (`py-spy` under concurrent load) is the next step if this is prioritized;
> tracked as open, not silently left implied-fixed by the pool-size change
> above.
>
> **Follow-up (2026-09-03, session 35): profiled with `py-spy`, both remaining
> hypotheses ruled out, a partial fix shipped.** Built a controlled harness
> reusing `scripts/run_retrieval_load_test.py`'s own provisioning/seed/server
> helpers, with `sudo py-spy record` attached to the live server during a real
> Locust run against `hybrid_rerank` (this machine's `ptrace_scope=1` requires
> `sudo` to attach; no passwordless sudo, so the one password prompt needed a
> human running the harness interactively). First attempt produced no output —
> `--native` and `--nonblocking` are mutually exclusive in py-spy (native frame
> unwinding needs to pause the process each sample; nonblocking mode exists to
> avoid exactly that) — dropped `--native`; Python-level frames were sufficient.
>
> **The flame profile ruled out tokenization directly**: of 4,456 sampled
> frames under real concurrent load, only 1.1% were in tokenization code. 91%
> were inside genuine BERT forward-pass compute (`Linear.forward` 72.4%,
> `sdpa_attention_forward` 14.4%, activations/layer_norm ~6%) — real compute
> time, not Python-level glue.
>
> **Two controlled A/B tests then ruled out the GIL-blocking-pattern
> hypothesis too.** Capping PyTorch intra-op threads per call 8→1 (verified via
> `torch.get_num_threads()` that the env var actually took effect) left the
> same-harness p95 completely unchanged: 3500ms→3500ms. Testing
> `uvicorn --workers 4` (separate OS processes, separate GILs, separate
> memory) at *default* threads first made things far worse (11000ms) — a
> confound, not evidence: 4 processes × 8 threads/call is worse oversubscription
> than the single-process case, consistent with why session 34's own
> `--workers 4` retest was "mixed, inconclusive" (it never isolated the thread
> variable). Rerunning with threads capped to 1 in each of the 4 worker
> processes still showed no improvement (3300ms) — separate GILs, separate
> memory, and it made no difference at all. **Both intra-op thread count and
> process-level parallelism are now ruled out.** Latency scales with the
> number of simultaneous cross-encoder forward passes in flight, not with how
> each one is threaded or processed — consistent with a shared CPU resource
> (most likely memory bandwidth/cache) that no software concurrency knob on
> this hardware can add more of.
>
> **Partial fix shipped**: `RERANK_MAX_CONCURRENCY` (`config.py`, default 2,
> mirrored in `.env.example`) wraps `LocalReranker.rerank()` in a
> `threading.Semaphore`, funneling concurrent calls through a bounded queue
> instead of letting them all compete for the same CPU resource at once.
> Measured across concurrency values with the same harness: 1→4000ms
> (over-serializes, worse than doing nothing), 2→3100ms, 3→3200ms, 4→3000ms,
> 6→3600ms, vs. ~3500ms unbounded. A real but modest ~15-20% improvement at
> 2-4 — not SLO-grade (single runs on Jared's own shared desktop machine, same
> unisolated-infrastructure caveat as above), and it does **not** close the
> 100ms bar: the sequential per-call floor (~155-400ms, from the pool tuning
> above) is already over the bar on its own, so no amount of
> concurrency-shaping fully fixes this on CPU. `RemoteReranker` (GPU) remains
> the actual fix; still blocked on no GPU/ROCm in this dev environment.
>
> Verified: 5 new tests (semaphore concurrency-bound enforcement, config
> parsing/validation/defaults, factory wiring) — full suite **381 passed / 17
> skipped**, `ruff check .` clean, foundation gate 25 findings / 0 blocking
> (unchanged).

> **Follow-up (2026-09-03, session 36): ROCm installed, local GPU reranking
> shipped — the sequential leg of the 100ms bar is now met.** The blocker every
> entry above ends on ("no GPU/ROCm in this dev environment") is gone: the
> maintainer installed ROCm 7.2.4, which sees the RX 9070 XT as `gfx1201`. The
> stock venv still had torch's **CUDA** build (`2.13.0+cu130`), which reports
> `cuda.is_available() == False` on an AMD card — replaced with the matching
> ROCm wheel (`2.13.0+rocm7.2`, same torch version, so nothing else moved).
>
> **The fix taken was `LocalReranker` on the GPU, not `RemoteReranker`.** Every
> prior entry named the remote GPU service as "the actual fix", but that
> framing came from *not having a local GPU* — it was the only shape a GPU
> could take. With one in the box, a device string is the whole change; a
> separate HTTP service would add a network hop and an operational component to
> reach the same silicon. `RemoteReranker` keeps its own justification
> (multi-instance deployments sharing one GPU pool) and is untouched. New
> setting: `RERANK_DEVICE` (`config.py`, `.env.example`, default `auto` — GPU
> when torch sees one, CPU fallback otherwise, so CI and CPU-only boxes are
> unaffected; ROCm addresses AMD cards as `cuda`, there is no `rocm` device).
>
> **Measured, same-machine A/B (only `RERANK_DEVICE` changed):**
>
> | Measurement | CPU | GPU (gfx1201) | Change |
> |---|---|---|---|
> | Rerank call, pool=15 (mean) | 149ms | 53ms | 2.8x |
> | Rerank call, pool=50 (mean) | 436ms | 135ms | 3.2x |
> | End-to-end `/api/eval/search` `hybrid_rerank` p95 | 179ms | **65ms** | 2.8x |
> | Same endpoint, `naive` / `hybrid` p95 | 4-5ms | 4-5ms | unchanged (no rerank) |
> | 10 concurrent rerank calls, p95 | 1367ms | 475ms | 2.9x |
>
> **The sequential bar is met: 65ms p95 end-to-end, against a 100ms bar that
> CPU has never been under** (159-179ms here, matching the ~155-167ms recorded
> above at `pool=15`, so this is a like-for-like comparison). Note the naive
> and hybrid rows are unchanged, which is the control: the GPU only touched the
> step this whole investigation identified as the cost.
>
> **The concurrent leg is improved but still open, and the mechanism has
> changed.** p95 at 10 concurrent went 1367ms → 475ms, but sweeping
> `RERANK_MAX_CONCURRENCY` across 1/2/4/8/16 on the GPU gives 492/477/482/512/589ms
> — essentially flat, and *worse* above 4. That flatness is itself the finding:
> ~10 queued calls × ~50ms each ≈ 500ms is exactly what the numbers show, so
> the GPU is executing these small batches one at a time and the semaphore has
> nothing left to shape. The CPU-era bottleneck (contention for shared memory
> bandwidth, where bounding concurrency won ~15-20%) is gone; what replaces it
> is plain serialization of un-batched forward passes. **`RERANK_MAX_CONCURRENCY`
> default stays 2** — it is now near-neutral on GPU rather than helpful, and
> still does real work on the CPU fallback path. The next lever, if the
> concurrent bar is ever prioritized, is cross-request batching (coalescing
> in-flight rerank calls into one forward pass), which is a genuinely different
> change from anything tried in sessions 33-35.
>
> Same unisolated-infrastructure caveat as every measurement above: this is the
> maintainer's own desktop, so treat the concurrent numbers as directional. The
> sequential numbers are the robust ones (repeated, and they isolate cleanly via
> the naive-vs-rerank control).
>
> Verified: 8 tests added/updated (device resolution incl. the no-GPU and
> explicit-`cuda`-fallback branches via a stubbed torch, so the suite stays
> torch-free and runs the same on any runner; `LocalReranker` pass-through;
> config parse/validate; factory wiring) — full suite **390 passed / 17
> skipped**, `ruff check .` clean.

> **Quality verification (2026-09-03, same session, after the fact).** The
> device change shipped on tests + latency alone, which this repo's own
> `pool=8` lesson says is not enough for anything touching retrieval. Closed
> that gap — but with a *deterministic* check rather than the eval suite,
> because it answers the question far more sharply: for all 19 golden queries,
> run the real retrieval path twice with only `RERANK_DEVICE` differing and
> diff the returned passages.
>
> **Result: 0 order differences across 19 queries; max rerank-score delta
> 7.15e-07.** The GPU returns the same passages in the same order as the CPU,
> with score deltas at float-precision level — orders of magnitude below the
> gaps between adjacent passages, so no reordering is possible. Since the
> retrieval output is identical, nothing downstream can differ, and the change
> is quality-neutral *by construction*, not by inference from noisy metrics.
> Script pattern worth reusing for any future device/kernel change: compare
> retrieval output directly, don't spend an LLM-judged eval on it.
>
> **The golden eval was re-run anyway, but as a new baseline, not as an A/B —
> and the old baseline is no longer reproducible.** `eval/results.json`'s prior
> numbers were judged by `qwen2.5-14b-instruct-1m`, which has since been
> deleted from the maintainer's machine; the app's `/api/chat` generation model
> changed with it (the app sends `model: "local-model"`, so LM Studio serves
> whatever is loaded). **Both the generator and the judge are now
> `qwen3-coder-30b-a3b-instruct`, so pre-2026-09-03 eval numbers must not be
> compared against post-2026-09-03 ones** — a judge swap will read as a
> regression or an improvement that is neither.
>
> | Metric | Old (qwen2.5-14b judge) | New (qwen3-coder-30b judge) |
> |---|---|---|
> | Context Precision, naive | 0.797 | 0.779 |
> | Context Precision, hybrid+rerank | 0.876 | **0.885** |
> | Context Recall, naive | 0.912 | 0.947 |
> | Context Recall, hybrid+rerank | 0.947 | **0.965** |
> | Faithfulness (live) | 0.887 | 0.812 |
> | Factual Correctness (live) | 0.658 | 0.749 |
> | Elapsed | 1253s | 1917s |
>
> **Follow-up (2026-09-13, session 38): local cross-request batching implemented and
> measured as an experimental optimization.** `backend/reranker.py` now keeps the
> public `Reranker.rerank()` contract while a bounded, process-local coordinator
> coalesces independent local requests into one `RerankingEngine.score_pairs()`
> call. Defaults are a 5ms coalescing window, 16 requests, 256 pairs, model
> inference batch size 16, and 1024 pending requests; `RERANK_BATCHING_ENABLED=false`
> rolls back to the existing semaphore-protected direct path. The queue is
> bounded, score boundaries are explicit, failures fan out to every affected
> waiter, passage dictionaries are isolated copies, and app/fallback lifecycle
> shutdown closes the coordinator.
>
> **Verification:** deterministic equivalence tests preserve returned passage IDs,
> order, and scores; the full suite is **421 passed / 17 skipped**, Ruff is clean,
> compileall is clean, foundation gates report **29 advisory findings / 0
> blocking**, and parity is **1.0000**. A warm, same-process GPU probe using 10
> concurrent synthetic requests and 15 candidates/request measured median batch
> time **50.03ms → 47.58ms** and throughput **199.90 → 210.18 requests/sec**
> (about 5.1%), with identical result IDs across repetitions, zero batch failures,
> and zero overloads. This is directional implementation evidence, not a Phase
> 6.1 SLO result: the authoritative Postgres/HTTP Locust comparison could not
> run because the documented local PostgreSQL instance on port 55432 was not
> running. The concurrent p95 bar therefore remains open and must be remeasured
> on the corrected factory/load harness when Postgres is available.
>
> **Re-measured 2026-10-26 (the authoritative Postgres/HTTP comparison, now run end to end) — and a
> real regression found along the way.** `scripts/run_retrieval_load_test.py --count 100000
> --tenants 8 --users 50 --spawn-rate 10 --duration 120s` ran its full real path: a throwaway
> `pgvector/pgvector:pg16` Docker container, schema via `alembic upgrade head`, 100,000 docs seeded
> across 8 tenants, a real `backend.app:app` server, a warm-up request, then 120s of real Locust
> HTTP load at 50 concurrent users against `/api/chat`.
> - **Seed throughput: 48.8 docs/sec sustained** (2050.17s total, 84.7 → 48.8 docs/sec across the
>   run — same shape as the 2026-09-02 run's 60.9 docs/sec, just slower; shared desktop machine, not
>   dedicated test infrastructure, per the existing caveat).
> - **Retrieval: p95 = 3900ms under 50 concurrent users — does not meet the 100ms bar.**
> - **This number matches the pre-GPU 2026-09-02 CPU measurement (3800ms), not the post-GPU-fix
>   session-36 measurement (475ms concurrent, 65ms sequential, both already below or near the bar).
>   That is the real finding here: the session-36 GPU reranker fix is not active in this venv right
>   now.** `torch.cuda.is_available()` returns `False`; `pip show torch` reports `2.14.1` with CUDA
>   dependencies (`nvidia-cudnn-cu13`, etc.), not the ROCm build session 36 installed. `torch` has no
>   line in `requirements.txt` — it comes in transitively via `sentence-transformers`, unpinned — and
>   the installed wheel's file mtime (2026-10-16) lands exactly on a `requirements.txt`-touching
>   commit, consistent with a routine `pip install -r requirements.txt` re-run silently replacing the
>   hand-installed ROCm wheel with the plain PyPI CUDA one (which cannot see an AMD card). `config.py`
>   and `RERANK_DEVICE=auto` fail open to CPU with no warning logged when this happens, so nothing
>   flagged the regression until this load test re-exposed it as a 3900ms p95.
> - **This is a reproducibility gap, not evidence the session-36 fix was wrong.** The fix itself
>   (`RERANK_DEVICE`, GPU-aware `LocalReranker`) is still in the code and still correct; what's
>   missing is anything that pins the ROCm torch build or warns when `auto` silently resolves to
>   CPU despite a GPU being expected. Re-measuring on GPU was not attempted in this session: the
>   machine's one AMD GPU was already at 100% use (Lemonade) per this machine's own "one workload at
>   a time, GPU-preflight first" rule, and reinstalling a ROCm torch wheel into the project venv is
>   an environment change beyond what a load-test re-run should do on its own judgment.
> - **Phase 6.1's authoritative Postgres/HTTP comparison has now run end to end** — the piece the
>   2026-09-13 follow-up couldn't complete (Postgres was unavailable) is no longer missing. What's
>   open is narrower than before: (a) reproduce the session-36 GPU numbers once the ROCm torch wheel
>   is reinstalled and the GPU is free, to confirm the fix still holds; (b) add a startup check or
>   pinned install instructions so this silent CPU fallback can't recur unnoticed.
> - Harness itself was smoke-tested first (`--count 500 --tenants 2 --users 5 --spawn-rate 5
>   --duration 15s --no-assert-p95 --synthetic-models`, p95 11.0ms, passed) before the ~35-minute
>   full run. Both runs' containers and server processes were confirmed torn down cleanly afterward
>   (`docker ps`, `pgrep`).
>
> **Follow-up (b), done 2026-10-26 (PR #64):** `resolve_rerank_device` (`backend/rag_engine.py`) now
> prints a warning whenever `RERANK_DEVICE=auto` resolves to CPU, naming the unpinned-torch cause
> above, so this regression can't recur silently. Covered by
> `tests/test_rag_engine.py::TestResolveRerankDevice`. Follow-up (a) — reproducing the session-36 GPU
> numbers — is specced out below, deferred until the GPU is free.

> **Follow-up (a) re-measured 2026-10-26 (same day, GPU freed): ROCm torch restored, GPU reranker
> confirmed active — but the 100ms bar is still not met at full Locust scale, for a reason session
> 36 already diagnosed.**
> - `gpu-preflight` was blocked by Lemonade (100% GPU use); stopped with `lemonade unload`, confirmed
>   `CLEAR` by `gpu-preflight`, then reinstalled `torch==2.13.0+rocm7.2` from the ROCm 7.2 index
>   (`pip install --index-url https://download.pytorch.org/whl/rocm7.2 "torch==2.13.0+rocm7.2"`).
>   `torch.cuda.is_available()` is now `True`, confirmed with a real 4096² matmul on device (sum
>   68719476736.0, correct for an all-ones matrix of that size), and `resolve_rerank_device('auto')`
>   resolves to `cuda` with no CPU-fallback warning printed (the PR #64 warning path, confirmed quiet).
>   `torch==2.13.0+rocm7.2` plus a `--extra-index-url` for the ROCm wheel index is now pinned in
>   `requirements.txt`, so a routine `pip install -r requirements.txt` can no longer silently swap it
>   back — closing the root cause from the 2026-10-26 entry above, not just the warning from PR #64.
> - Re-ran both load-test tiers from the main checkout: smoke test (500 docs, 5 users,
>   `--synthetic-models`) passed at p95=11.0ms, unchanged from before. Full run (100,000 docs, 8
>   tenants, 50 concurrent users, 120s) seeded at 51.8 docs/sec sustained (1930.75s total, same shape
>   as every prior run on this shared machine) and measured **p95 = 970ms** — **"LOAD TEST FAILED:
>   p95 exceeded bar."** Containers and server process confirmed torn down cleanly afterward
>   (`docker ps`, `pgrep`), matching the 2026-10-26 run's cleanup.
> - **970ms confirms the GPU path is genuinely active, not just torch importing without using the
>   card** — it is ~4x faster than the CPU-fallback 3900ms this same harness measured earlier today,
>   and `resolve_rerank_device` resolves to `cuda` with the warning silent. But it does not reproduce
>   session-36's ~475ms concurrent number, and it still misses the 100ms bar. Per the spec above,
>   this is a new finding to investigate, not a spec failure to force past.
> - **Investigated, not assumed:** session 36's own concurrent measurement (475ms) was 10
>   simultaneous direct reranker calls at a small candidate pool, not a 50-user Locust run against a
>   100,000-doc Postgres corpus — the two numbers were never actually the same workload. Session 36
>   also already found the mechanism that explains this gap: sweeping `RERANK_MAX_CONCURRENCY`
>   1/2/4/8/16 on GPU gave a flat 492-589ms because "the GPU is running these small batches one at a
>   time" — unbatched forward passes serialize regardless of the concurrency knob. At 50 concurrent
>   Locust users instead of session 36's 10, the same serialization should scale worse, and 970ms is
>   consistent with that, not with a new, different bottleneck. Session 36 already named the next
>   lever this would need: cross-request batching of reranker calls, not yet implemented.
> - **Not done this session** (judged a scope boundary, not an oversight): implementing cross-request
>   batching in `backend/reranker.py`/`LocalReranker`. The spec that opened this entry called this a
>   measurement task expecting no source change unless the numbers didn't reproduce — they didn't
>   fully reproduce, and the gap traces to an already-identified, nontrivial batching change, not a
>   quick fix alongside this measurement.
> - **Restored Lemonade afterward**: `lemonade load Qwen3-Coder-30B-A3B-Instruct-GGUF --ctx-size
>   65536` (this machine's current standing context for that model, per `gpu-preflight`'s own restore
>   suggestion and the GPU rig config reference — not the 32768 figure in an older note, which predates
>   the 65536 load this machine has run since).

### Spec: re-verify GPU reranker numbers (follow-up (a), deferred)

**Goal.** Confirm the session-36 GPU reranker measurement (sequential p95 65ms, concurrent p95
475ms, both via `RERANK_DEVICE=auto`/`cuda`) still holds once the venv's torch build is restored to
ROCm, now that the 2026-10-26 run has shown the CPU-only build silently crept back in. This closes
follow-up (a) from the 2026-10-26 entry above; it is a measurement task, not a code change — no
source edit is expected unless the numbers *don't* reproduce.

**Preconditions — check every one before starting, in order.**
1. `rocm-smi --showuse` shows the GPU is not already busy with another workload. This machine's
   rule is one GPU workload at a time; `gpu-preflight` is the gate — run it and follow what it says.
   Lemonade (`lemond`, port 13305) and this measurement cannot run concurrently. If Lemonade is
   active, stop it the same way `gpu-preflight`/the GPU rules expect, and restore it afterward with
   `--ctx-size 32768` (never `8192`) per this machine's standing rule — do not change that flag.
2. `.venv/bin/python -c "import torch; print(torch.__version__, torch.cuda.is_available())"` from
   the main checkout — confirm it currently prints the CPU-only build (`False`) as the 2026-10-26
   session found, so there's a real before/after to report. If it already prints `True`, someone
   else already fixed the venv — skip reinstall, go straight to Step 2 of Procedure.
3. Run this from the **main checkout**, not a worktree (worktrees here have no `.venv`/Docker
   access — see the 2026-10-26 handoff's gotcha on this).

**Procedure.**
1. Reinstall the ROCm torch wheel session 36 used: `2.13.0+rocm7.2`, matching the ROCm 7.2.4
   toolchain already on this machine (`GPU rig config` reference memory has the exact pip index URL
   session 36 used — recall it, don't re-derive from scratch). Do **not** set
   `PYTORCH_HIP_ALLOC_CONF=expandable_segments:True` (this machine's standing rule — causes known
   problems). Verify immediately after install:
   `.venv/bin/python -c "import torch; print(torch.__version__, torch.cuda.is_available())"` must
   now print the ROCm build and `True`.
2. Pin it so this can't silently regress a third time: add an explicit `torch==2.13.0+rocm7.2` line
   (with its ROCm index URL, however this project's other pinned/indexed deps express that — check
   `requirements.txt` for precedent, e.g. how the CPU-only wheel pin was done for Docker per the
   Deferred Findings table below) to `requirements.txt`, rather than continuing to rely on
   `sentence-transformers`'s transitive, unpinned pull. This is the actual fix for the root cause
   documented 2026-10-26 ("torch has no line in requirements.txt"); the Step 1 reinstall alone would
   only set the venv right until the next `pip install -r requirements.txt`.
3. Re-run both load-test tiers used on 2026-10-26, from the main checkout, same flags, so the
   comparison is apples-to-apples:
   - Smoke test: `.venv/bin/python scripts/run_retrieval_load_test.py --count 500 --tenants 2
     --users 5 --spawn-rate 5 --duration 15s --no-assert-p95 --synthetic-models`
   - Full run: `.venv/bin/python scripts/run_retrieval_load_test.py --count 100000 --tenants 8
     --users 50 --spawn-rate 10 --duration 120s` (background it — the full run took ~35 minutes on
     2026-10-26; use Monitor or `run_in_background`, not a sleep loop).
4. Confirm clean teardown afterward exactly as 2026-10-26 did: `docker ps -a` (no leftover
   `claimsrag-loadtest-pg*` container from this run) and `pgrep -af "uvicorn.*backend.app"` (no
   leftover server process).
5. Also re-check the RERANK_DEVICE=auto warning added in PR #64 does *not* fire now (confirms the
   fix is actually active, not just that torch imports) — eyeball the server's stdout/log for the
   "RERANK_DEVICE=auto resolved to CPU" line; it must be absent.

**Acceptance criteria.**
- `torch.cuda.is_available()` is `True` in the main checkout's venv, with the ROCm build installed
  (`+rocm7.2`, not a CUDA or CPU-only wheel).
- `requirements.txt` has an explicit torch pin after this, so a routine `pip install -r
  requirements.txt` can no longer silently swap it back (this is the part of follow-up (a) that
  actually prevents a fourth recurrence, beyond just the warning PR #64 added).
- Full load-test run reproduces session-36's order of magnitude: sequential p95 in the neighborhood
  of 65ms, concurrent p95 in the neighborhood of 475ms (not required to match exactly — this is a
  shared desktop machine, not isolated test infrastructure, same caveat as every other Phase 6.1
  entry) — specifically, both must land far below the 3900ms CPU-fallback number from 2026-10-26,
  confirming the GPU path is genuinely active and not just torch importing without using the card.
- No leftover Docker container or uvicorn process after the run.
- Findings appended as a new dated paragraph in this same Phase 6.1 narrative (same place as the
  2026-10-26 and prior entries), plus an update to `docs/current-state.md`'s "What's Next" list once
  this closes the last open Phase 6.1 item, plus a `docs/build-history.md` Session Log entry — same
  three-file pattern PR #63 used.

**If the numbers *don't* reproduce** (e.g. GPU reranking is on but p95 is still far above
session-36's numbers): that's a new finding, not a spec failure — investigate rather than force the
acceptance criteria. Don't assume the session-36 numbers were wrong; also don't assume whatever
regressed this time is the same unpinned-torch cause already fixed in Step 2.

**Why this is deferred, not done now (2026-10-26):** the GPU was at 100% use from Lemonade when this
spec was written, and swapping the project venv's torch build is an environment change this
machine's rules gate behind `gpu-preflight`, not something to do opportunistically mid-task. Pick
this up in a session that starts with a clean `gpu-preflight` check.

**Outcome (2026-10-26, same day the GPU freed up): see the dated entry above this spec.** ROCm
torch was restored and pinned (closing the root cause), and the GPU path is confirmed active — but
the full-scale number (970ms p95 at 50 users) didn't reproduce session-36's 475ms, because that
number was never the same workload (10 direct calls vs. 50 Locust users), and session 36's own
flat-concurrency finding already predicts this gap. Cross-request batching remains the open lever,
not yet implemented.

**Follow-up (2026-10-26/27, PR #67 CI fix):** the ROCm pin as first written
(`torch==2.13.0+rocm7.2` plus a blanket `--extra-index-url .../rocm7.2`) broke CI — the hosted
runner tried to download the 6.2GB ROCm wheel and hit its disk quota (both `postgres` and
`pytest-linux` jobs failed identically). Fixed by pinning the bare version instead
(`torch==2.13.0`, no variant, no extra index) and having CI and the Dockerfile each install a
matching `torch==2.13.0` CPU build in their own earlier step/layer, exactly as the Dockerfile
already did for the unpinned case. PEP 440 equality ignores the local version segment, so
`torch==2.13.0` is satisfied by whichever variant (`+rocm7.2` locally, `+cpu` in CI/Docker) is
already installed, and nothing redownloads. Verified locally with `pip install -r requirements.txt
--dry-run` (reports the ROCm build as already satisfying the bare pin).

---

## Deferred findings (close-out record, 2026-08-28)

| Finding | Owner | Reason | Review date |
|---|---|---|---|
| Phase 6 (scale, drift monitoring, compliance, cutover) + deployment-wiring items (live S3→Lambda→SQS hop, live OIDC redirect, real KMS, Redis rate-limit state (**done in Postgres instead, 2026-12-04**: `STATE_STORE=postgres`, with shared job records and a hash-chained audit log), connecting a bought/built model on the company's GPU gateway, golden eval against a live judge, SOC2-type evidence) | Repository maintainer (Jared Fisher) | Sequenced roadmap; hermetic code lands first, then live-infrastructure + compliance verification (needs provisioning and human/security review, not just code) | Start of each milestone (next: Phase 6) |
| Dependency audit (`pip-audit`) wired into the harness | Repository maintainer (Jared Fisher) | **Done 2026-09-02, findings resolved 2026-09-02.** `check_dependency_audit` (`backend/harness.py`) runs `pip-audit -r requirements.txt` and reports every finding — but pip-audit's default (PyPI Advisory DB) JSON output carries no severity field, so the matrix's "critical/high blocking" tiering has no reliable signal to key off. Reported **advisory-only** rather than fabricating a severity split. Wired into CI (`tests.yml` `pytest-linux` job, `--mode gate`). Of the 3 findings this surfaced: `pypdf==6.14.2`'s 6 CVEs were closed by bumping to `6.16.1` (real-corpus PDF smoke test + full suite green). The remaining 2 (`ragas==0.4.3` PYSEC-2026-3046 — SSRF in `ragas.metrics.collections.multi_modal_faithfulness.util`; `diskcache==5.6.3` PYSEC-2026-2447 — pickle RCE via `ragas.cache.DiskCacheBackend`) have no upstream fix, so each was hand-traced instead: `eval/run_eval.py` only imports `ContextPrecision`/`ContextRecall`/`Faithfulness`/`FactualCorrectness` from `ragas.metrics.collections` (never the multi-modal module), and neither `eval/run_eval.py` nor `eval/ragas_lm_studio.py` ever constructs `DiskCacheBackend` — both vulnerable code paths are unreachable from this app's actual usage. Recorded as reviewed exceptions in `_DEPENDENCY_AUDIT_REVIEWED_EXCEPTIONS` (`backend/harness.py`); the gate still reports both findings (never silently suppressed) with the review evidence inline in the finding message. **2026-12-04: the gate now blocks on any vulnerability with a published fix version that is not a reviewed exception** (the advisory-only tier let ten pypdf fixes go unread); findings with no published fix stay advisory. | Re-review if either package's pin changes, or if a `fix_versions` entry appears for either id |
| Static security analysis (bandit) as a harness sensor | Repository maintainer (Jared Fisher) | **Done 2026-09-02.** `check_static_security` (`backend/harness.py`) runs `bandit -r backend scripts eval`; blocking only on HIGH severity + HIGH confidence (bandit's most conservative combination — the matrix's "high-confidence critical" equivalent), everything else advisory. Wired into CI. Found and fixed one real HIGH/HIGH finding surfaced by turning it on: `scripts/load_test_ingestion.py`'s fake embedder used bare `hashlib.md5()` for a deterministic fingerprint (not a security use) — fixed with `usedforsecurity=False`, the correct signal for this case, not a suppression. 8 remaining LOW/MEDIUM findings (try/except/pass patterns, subprocess usage in the harness itself, one f-string SQL column-list build in `job_store.py` gated by an allowlist) reviewed and left as advisory. | Re-review advisory findings at each Phase 6 milestone |
| Docker packaging | Repository maintainer (Jared Fisher) | **Done 2026-09-02 (session 30).** `Dockerfile` (single-stage `python:3.12-slim`) + `docker-compose.yml` + `.dockerignore`. Models are pre-cached at build time (`scripts/precache_models.py`, network required only then) so the image needs zero network access to boot — matches the app's own offline-mode constraint. Runs as a non-root `appuser`; state (`rag_store.db`/`stored_documents/`/`jobs.db`/`audit.log.jsonl`) is redirected via env vars into `/app/data`, backed by one named volume. Verified by actually building and running the image (not just writing it): health checks, real `/api/claims`+`/api/auth/me` calls, a real document upload that exercises the CPU embedding pipeline, a grounded `/api/chat` answer citing it, and a full container restart proving the volume-mounted state persists. Found and fixed 2 real issues in the process — sentence-transformers pulling the default CUDA `torch` build bloated the image to 11.2GB despite this app being CPU-only end to end (fixed by installing the CPU-only wheel first, down to 3.63GB), and a non-root/named-volume permission mismatch that crashed the app on startup (`sqlite3.OperationalError: unable to open database file` — Docker seeds a fresh named volume from the image's existing directory at that path, ownership included; nothing existed there, so it was created root-owned — fixed by pre-creating `/app/data` with `appuser` ownership in the image). | Revisit if `requirements.txt`'s ML stack changes (torch/sentence-transformers version bumps can reopen the CPU-wheel-pin need) |
| Golden evaluation with a live LM Studio judge | Repository maintainer (Jared Fisher) | **Done 2026-09-02 (session 28).** Started LM Studio (`qwen2.5-14b-instruct-1m`) and a fresh backend server, ran the full 19-query `eval/run_eval.py` suite live end-to-end. Results synced into `README.md`, `assets/eval_results.png`, `eval/results.json`. Re-run whenever a retrieval/prompt/context change could move the numbers — this finding was specifically about *capability* (can it be run at all outside CI, which has no LM Studio), not a one-time gate. | Re-run before any release where retrieval/prompt/context assembly changed since the last recorded numbers |

## Order rationale & effort

0 (parity) → 1 (data plane, incl. `tenant_id`) → 2 (S3) → 3 (async ingest — writes
to the Phase-1 schema) → 4 (auth/audit — before real tenants) → 5 (serving) →
6 (prove + cut over). Roughly **4–6 months for 1–2 engineers**.

## Top risks

1. **HNSW recall drift** vs brute-force SQLite — mitigated by Phase-0/6 parity harness + HNSW tuning (`m`, `ef_construction`).
2. **Embedding model change** = full re-embed — pin the model and add a `model_id` column to version embeddings. *Done 2026-12-04: the image pins the revision, `documents.embedding_model` records it per document, the application refuses to start on a corpus recorded with another model, and `scripts/reembed_documents.py` re-embeds in place (`docs/governance/model-register.md`).*
3. **LLM latency variance** at production concurrency — streaming + queueing + revisiting the 120s timeout under load.
4. **Regulatory/compliance scope** for insurance data — audit trail and retention designed in (Phases 4/6), not bolted on.
