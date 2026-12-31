# ClaimsRAG — Architecture

> Moved out of `CLAUDE.md` on 2026-10-02 so the always-loaded guide stays small. Read when touching components or file layout.

## Architecture Overview

### Components

* **DocumentParser** ([backend/rag_engine.py](backend/rag_engine.py)): Extracts text from PDF (`pypdf`), DOCX (`python-docx`), Excel (`pandas`/`openpyxl`), and TXT files.
* **OCR fallback** ([backend/ocr_fallback_worker.py](backend/ocr_fallback_worker.py), 2026-10-31): when `pypdf` returns empty text for a PDF (a scanned, image-only page), `document_limits.parse_bounded` optionally shells out to a Docling-based OCR worker running under a **separate** `.venv-docling/` interpreter, never the main venv. Off by default (`OCR_FALLBACK=off`); set `OCR_FALLBACK_PYTHON` to the venv's python (built by `scripts/setup_docling_ocr.sh`) to opt in. Fails open: a missing venv, timeout, or nonzero exit falls back to the original empty text rather than raising. Docling itself is never imported into, or installed in, the main venv or CI — see the constraint below.
* **TextChunker** ([backend/rag_engine.py](backend/rag_engine.py)): Hierarchical parent/child chunking. Parent chunks (~1200 chars / 200 overlap) preserve context and back the FTS5 index; child chunks (~250 chars / 50 overlap) are embedded for precise vector matching. Boundaries snap to whitespace.
* **EmbeddingEngine** ([backend/rag_engine.py](backend/rag_engine.py)): Instantiates `sentence-transformers/all-MiniLM-L6-v2` locally to generate 384-dimensional vectors. Imported lazily so the vector store can be used without loading torch.
* **Reranker** ([backend/reranker.py](backend/reranker.py)): Provider-neutral cross-encoder seam. `LocalReranker` preserves the lazy CPU implementation; `RemoteReranker` sends a bounded candidate pool to a dedicated GPU HTTP service; `FallbackReranker` fails open to local.
* **SQLiteVectorStore** ([backend/rag_engine.py](backend/rag_engine.py)): Stores documents, parent/child chunks, embedding BLOBs, and an FTS5 index. A document's identity is `(claim_id, filename)` (2026-10-20), so the same filename can live in several claims and in global scope; lookups and deletes always carry the scope. `search_similarity` runs **hybrid retrieval**: vectorized cosine over child chunks (mapped up to best parent) + FTS5 keyword search, fused via RRF, then cross-encoder reranked. Embeddings are held in an **in-memory, pre-normalized matrix cache** (built lazily, invalidated on add/delete) so queries avoid re-reading BLOBs and recomputing corpus norms.
  **Rollout note**: the ingestion worker's async delete messages queued before the (claim_id, filename) deploy carry no `claim_id` key at all, which reads back as `None` (global scope) -- indistinguishable from a real global delete. Drain the delete queue before deploying this change.
* **AgenticRAGRouter** ([backend/agentic_router.py](backend/agentic_router.py)): Orchestrates each query. Online mode asks the LLM for a JSON plan (which stores to search + sub-queries), retrieves per sub-query, self-corrects on empty results, and synthesizes a grounded answer. Simulated mode runs local retrieval, then computes labor, OEM, total-loss and payout answers with `backend/claims_tools.py` (fraud/SIU narratives remain canned). Emits step-by-step `pipeline_logs`.
* **FastAPI Server** ([backend/app.py](backend/app.py)): Exposes REST endpoints for global + per-claim upload, listing, deletion, document content/download, agentic chat, and LLM connection status.
* **Frontend Web Dashboard** ([frontend/index.html](frontend/index.html)): HTML/CSS/JS UI with a claims queue, per-claim document folders, claims chat, clickable/viewable document citations, and real-time RAG pipeline logs.

### File Structure

```
claims-rag/
├── requirements.txt            ← What the application needs to run; all the production image installs
├── requirements-dev.txt        ← requirements.txt plus tests, lint, audits, the evaluation harness and the load test (dev machines, CI)
├── config.py / app_factory.py  ← Typed settings + dependency-injected app factory (Phase 0)
├── Dockerfile / docker-compose.yml  ← Self-contained container image (Phase 6 infra)
├── rag_store.db                ← SQLite vector database (git-ignored)
├── create_sample_files.py      ← Programmatic DOCX/XLSX/TXT guidelines generator
├── generate_auto_pdfs.py       ← reportlab PDF document generator
├── ingest_all.py               ← Script to batch-index all sample documents
├── sample_guidelines/          ← Generated source documents (git-ignored)
├── stored_documents/           ← Physical copies served to the UI (viewer/download)
├── assets/
│   └── eval_results.png        ← Portfolio-facing eval chart (regenerate via eval/plot_results.py)
├── eval/
│   ├── golden_queries.py       ← 19 domain-grounded queries + verified reference answers
│   ├── ragas_lm_studio.py      ← Wires Ragas to LM Studio as a local judge
│   ├── run_eval.py             ← Golden run in two stages (answers, judge); writes eval/results.json
│   ├── judge_config.py         ← Which model judges (EVAL_JUDGE_*), kept apart from the generator
│   ├── eval_stats.py           ← Bootstrap intervals and paired differences (stdlib)
│   ├── compare_runs.py         ← Is the difference between two runs more than noise?
│   └── plot_results.py         ← Regenerates assets/eval_results.png from results.json
├── backend/
│   ├── app.py                  ← FastAPI REST API + per-claim endpoints
│   ├── rag_engine.py           ← Parsing, chunking, embedding, reranking, hybrid store
│   ├── agentic_router.py       ← Agentic planner/retriever/synthesizer + simulation engine
│   ├── claims_tools.py         ← Deterministic claims tools (labor guidelines, OEM, total loss, deductible) with cited inputs
│   ├── mcp_service.py          ← Read-only MCP service layer (discovery, search, calculators, guarded Q&A)
│   ├── mcp_server.py           ← Stdio JSON-RPC 2.0 MCP server + client setup snippet generator
│   ├── reranker.py             ← Local/remote provider-neutral cross-encoder reranking seam
│   ├── postgres_store.py       ← Postgres + pgvector backend behind the VectorStore interface (Phase 1)
│   ├── blob_store.py           ← DocumentBlobStore ABC: local + S3 adapters (Phase 2)
│   ├── queue.py                ← Queue ABC: in-process + SQS adapters, batch dequeue, release, DLQ (Phase 3)
│   ├── s3_events.py            ← S3 put-event → queue bridge, tenant-validated (Phase 3)
│   ├── ingestion_worker.py     ← Async worker: blob → parse → embed → upsert, retry/DLQ (Phase 3)
│   ├── ingestion.py            ← IngestionService job contract seam (Phase 0)
│   ├── authn.py                ← Authenticator ABC: dev / OIDC (JWT+JWKS, discovery) / service accounts / chain (Phase 4.1)
│   ├── rbac.py                 ← role→permission matrix + ClaimAccessPolicy claim ACLs (Phase 4.2)
│   ├── claims_source.py        ← where claim records come from: demo / file / http adapter / none (2026-12-04)
│   ├── audit.py                ← append-only JsonlAuditSink + read_events() (Phase 4.3)
│   ├── rate_limit.py           ← per-principal sliding-window request limiter (Phase 4.4)
│   ├── pg_state.py             ← STATE_STORE=postgres: shared job store, rate limiter, hash-chained audit sink (2026-12-04)
│   ├── embedding_model_check.py ← is the corpus embedded by the configured model? startup refusal + status report (2026-12-04)
│   ├── tracing.py              ← OpenTelemetry tracing: per-app provider, allowlisted span attributes, driven by metrics.stage() (2026-12-04)
│   ├── metrics.py              ← Prometheus metrics: per-app registry, request-scoped stage() timers, /metrics (2026-12-04)
│   ├── llm_client.py           ← ChatClient seam: OpenAICompatibleClient + per-stage model routing (Phase 5.1); complete_stream() SSE token streaming (Phase 5.3)
│   ├── health.py / audit.py / contracts.py / tenant_context.py / harness.py  ← Phase 0 foundation
│   ├── answer_guard.py         ← post-generation guard: unsupported claim outcomes / off-allowlist contacts (2026-09-26)
│   ├── conflict_check.py       ← evidence conflict check → conflicting_evidence (2026-09-26)
│   ├── provenance_check.py     ← answer provenance check: redacts planted identifiers/filenames (2026-10-16)
│   ├── figure_check.py         ← live answers: money/percent/date figures checked against computed tool figures (2026-10-20)
│   ├── prompt_defense.py       ← sanitize / sandwich / datamark prompt-injection defenses (2026-09-26)
│   ├── ocr_fallback_worker.py  ← standalone Docling OCR entry point, run under .venv-docling/ (2026-10-31)
├── scripts/
│   ├── setup_docling_ocr.sh    ← builds .venv-docling/ (Python 3.13, CPU torch+torchvision, then docling) (2026-10-31)
│   ├── archive_audit_log.py    ← export / verify / prune old audit events; leaves a checkpoint (2026-12-04)
│   ├── reembed_documents.py    ← brings stored vectors to the configured embedding model, in place (2026-12-04)
│   ├── expire_documents.py     ← retention run: purges claims whose newest document is past the period (2026-12-04)
│   ├── restore_drill.py        ← backup-and-restore drill for the Postgres state: dump, restore, compare (2026-12-04)
│   ├── reconcile_storage.py    ← index against document storage after a restore; undelete on a versioned bucket (2026-12-04)
├── deploy/monitoring/          ← Prometheus alert rules and their promtool unit tests (2026-12-04)
├── frontend/
│   ├── index.html              ← Claims Handler Dashboard UI
│   ├── style.css               ← ClaimCenter/Jutro light-mode styling
│   └── app.js                  ← Dynamic client-side operations
├── tests/                      ← pytest suite (torch-free, fake embedder)
└── .github/workflows/
    ├── tests.yml                ← pytest CI: pytest-linux + postgres on GitHub-hosted ubuntu-latest (self-hosted only while private; no Windows leg)
    ├── claude-review.yml        ← Advisory Claude Opus PR review (posts a sticky comment, never merges)
    └── release-image.yml       ← On a published release: runs image.yml, then pushes and signs that image (scripts/publish_image.sh)
```

---

## Locked Design Decisions

| Question | Decision | Reasoning |
|---|---|---|
| Which local embedding model? | `all-MiniLM-L6-v2` | Lightweight (90MB), runs extremely fast on CPU, and achieves high similarity accuracy. |
| Which vector database? | SQLite (`sqlite3` + `numpy`) | Highly portable, serverless, self-contained, and requires no complex C++ binary builds on Windows. |
| LLM Integration Protocol? | OpenAI-compatible `/v1` | Connects to LM Studio (`port 1234`) using standard chat completion endpoints. |
| Retrieval strategy? | Hybrid (vector + FTS5) fused with RRF, then cross-encoder rerank | Dense recall + keyword precision; RRF needs no score calibration; the reranker sharpens final ordering for grounded answers. |
| Chunking scheme? | Parent/child (small embedded children → larger parent context) | Embed small chunks for precise matching, but return the larger parent so the LLM sees enough surrounding context. |
| Query orchestration? | Stateful agentic router (plan → retrieve → self-correct → synthesize) | Decomposes multi-part claims questions, scopes retrieval per claim, and recovers from empty results instead of failing. |
| Embedding search performance? | In-memory pre-normalized matrix cache, invalidated on write | Avoids re-reading BLOBs and recomputing corpus norms every query; keeps the "no per-row loops" constraint intact at scale. |
| Enterprise deployment hardware? (2026-10-16) | Assume several on-prem DGX Spark units or high-memory Apple Silicon Macs running large models; keep the single-GPU local profile working | Owner's expectation for how a carrier would run it. Keeps every model call behind OpenAI-compatible endpoints, configurable per role, with a larger judge and a new eval baseline per model. Detail: `docs/enterprise-migration.md` target architecture. |
| Which license? | AGPL-3.0 (from 2026-10-17; MIT before) | Owner choice: keeps the code open and readable for reviewers, while anyone running a modified copy as a service must publish their source, which deters closed commercial reuse. Copies taken under MIT keep MIT terms. |
| How does the router say "not found"? (2026-10-25) | Optional answerability gate (`ANSWERABILITY_GATE=llm`): one local-model call reads the served passages together and returns P(yes) from first-token logprobs; below 0.5 the answer is refused before synthesis | Retrieval always returns top_k passages, so a question the corpus cannot answer was drafted from lookalikes. The best cross-encoder score could not separate them (keeping every answerable question it caught 3/16 absent ones); the joint judge caught 15/16 with 26/26 answerable kept (`eval/answerability-probe-2026-10-25.json`). One call over all passages beat one call per passage, which could not see answers that combine two passages. After Subworkflow's "RAG vs JAG" (judgement-augmented generation), run on the local model, never a cloud judge. |
| Where does shared operational state live? (2026-12-04) | Postgres (`STATE_STORE=postgres`): job records, rate-limit windows and the audit log on the database the deployment already runs | Running two replicas needs one answer for job status, one request allowance and one audit record. Redis is the usual home for rate limits, but it would be a second stateful service to deploy, secure and back up for an on-premises carrier install, for a check that costs one short transaction at 60 requests a minute per user. The audit log belongs in the database of record, where it gets the same backups and row-level security. The local adapters stay the default so the demo and CI need nothing new. |
| How is the service monitored? (2026-12-04) | Prometheus pull metrics from `/metrics` (`prometheus-client`), off by default, with a scrape token; a metrics object per app, reached from pipeline code through a context variable | Prometheus exposition is what on-premises and cloud monitoring stacks both scrape, and it needs no outbound connection from the app. A registry per app (not the library's global one) lets one process build several apps, which the test suite does. A context variable lets `stage("rerank")` deep in the pipeline record without threading a metrics argument through the router and both stores. Labels are held to route templates and fixed names because a tenant, claim id or filename label would put claim data in the monitoring system and create a series per value. |
| Who creates the trace spans? (2026-12-04) | `backend/tracing.py`, from an allowlist of attributes; FastAPI's built-in OpenTelemetry integration (0.165+) is switched off in `create_app` | FastAPI's own server span records `url.path` and `url.query`, which here hold claim ids and filenames, and its log signal exports exception messages and stack traces. It also turns on from the environment (`FASTAPI_OTEL_AUTO_CONFIGURE`, or any global provider), and a later FastAPI release can add attributes without a code change here. An allowlist the app owns cannot grow by a dependency bump. Cost: no automatic spans for dependency resolution or response serialization. |
| How to handle scanned (image-only) PDFs? (2026-10-31) | Optional Docling OCR fallback (`OCR_FALLBACK=auto`, off by default), run as a subprocess under an isolated `.venv-docling/` interpreter, never installed in the main venv or CI | `pypdf` silently returns empty text for image-only PDFs. Docling needs `torch`/`torchvision`, which is too heavy and too likely to collide (ABI mismatches were the actual root cause of an earlier session's crash) to add to the main venv or the CI dependency set. Isolating it in its own venv, invoked only as a subprocess with a scrubbed env, keeps the main install and CI untouched. Fails open on any OCR error so a flaky best-effort enhancement can never turn an already-successful upload into a hard failure. |
| How does one deployment serve several tenants? (2026-12-23, updated 2026-12-26) | `TENANTS_FILE` (opt-in) and one set of tenant-owned components per tenant, chosen by the verified identity; models and Postgres pools are shared, and ingestion uses a shared queue with bounded round-robin fairness (`WORKER_FAIR_BATCH_SIZE`) or optional per-tenant SQS queues (`sqs_queue_url`) | Passing a tenant argument through every store, cache and limiter would leak wherever one call forgot it. With separate objects, a request holds only its own tenant's components, and row-level security is a second barrier in the database. Fair round-robin batching and optional dedicated SQS queues keep one tenant's bulk upload from starving others without burning SQS retry counts. The cost is a restart to add a tenant and a little memory per tenant. |

## OIDC contract (2026-12-04)

- `OIDCAuthenticator` verifies an RS256 bearer token: signature against the issuer's key set, `exp`, `iss == OIDC_ISSUER`, `aud` containing `OIDC_CLIENT_ID`, `sub` present. The tenant claim must be `TENANT_ID` or a tenant in `TENANTS_FILE` (403 otherwise); roles outside `VALID_ROLES` are dropped.
- Key location: `OIDC_JWKS_URL` when set; otherwise `jwks_uri` from `<issuer>/.well-known/openid-configuration`, accepted only when the document's `issuer` matches. If discovery fails, `<issuer>/.well-known/jwks.json` is tried and discovery is retried on the next refresh. A discovered URL is remembered for the life of the process.
- Verified against Keycloak 26.8 in the simulated production stack (`deploy/stack/`), which needs three client mappers (audience, top-level `roles`, tenant claim). See `docs/operations/local-and-production.md`, "Identity provider setup".

## Tenant contract (2026-12-23, updated 2026-12-26)

- `Settings.tenant_ids` lists the tenants served. `Settings.for_tenant(id)` returns the settings that apply to one of them. Without `TENANTS_FILE` both describe `TENANT_ID`.
- `build_dependencies` runs once per tenant. The results are in `runtime.tenant_scopes`, and `backend/api.py` reaches tenant data only through `scope_of(principal)`.
- `SharedTenantPool.connection(tenant_id)` (`backend/tenant_pool.py`) binds `app.tenant_id` for row-level security at checkout and clears it on return. If the binding fails, the caller gets no connection.
- `TenantIngestionWorker` pulls bounded batches (`WORKER_FAIR_BATCH_SIZE`, 1 to 10) from the shared queue and interleaves tenants round-robin while `_BatchVisibilityKeeper` renews visibility for waiting messages. Tenants may also configure dedicated `sqs_queue_url` / `sqs_dlq_url` queues; the worker polls multiple queues non-blocking with per-queue error isolation and dead-letters any message naming a missing, unlisted, or wrong-queue tenant before any store is touched.
- Full reference: `docs/operations/multi-tenant.md`.

## Claims source contract (2026-12-04)

- The router, `GET /api/claims`, the answer guard's record status and (with `CLAIM_ACL_SOURCE=claims-source`) the claim access policy all read claims through one `ClaimsSource` (`backend/claims_source.py`), built from `CLAIMS_SOURCE`: `demo`, `file`, `http` or `none`. Nothing reads `CLAIMS_DATA` or `CLAIM_EVIDENCE` directly except the `demo` source, which reads them at call time.
- Interface: `list_claims()`, `get(claim_id)`, `evidence(claim_id)`, `related_claims(claim_id)`, `assignees(claim_id)`, `status(claim_id)`. An unknown claim is `None` (a document-only claim), not an error.
- Default: `demo` in development and test, `none` elsewhere. Production refuses `demo`, and requires `CLAIMS_API_TOKEN` for `http`.
- Outside records (`file`, `http`) pass `validate_claim` / `clean_tree` before use: required fields, length and size bounds, control characters and `<`, `>`, `|` neutralised, instruction-like sentences removed by `prompt_defense.sanitize`, tenant checked. JSON fractions load as `Decimal`.
- HTTP adapter contract: `GET {base}/claims?limit=N` returns `{"claims": [...]}`; `GET {base}/claims/{id}` returns `{"claim", "evidence", "related_claims"}` or 404. Bearer token and `X-Tenant-ID` on every call; no redirects; 8 MB cap; answers cached `CLAIMS_API_CACHE_SECONDS`, and served up to `CLAIMS_API_STALE_SECONDS` old when a refresh fails.
- Failure: `ClaimsSourceUnavailable` becomes HTTP 503 with `Retry-After` (one exception handler in `backend/api.py`). Chat routes fetch the claim before any work starts. Readiness does not depend on the claims system.
- Full reference: `docs/operations/claims-source.md`. Proven in the simulated production stack against `deploy/stack/claims_stub.py`.

## Backup and restore contract (2026-12-04)

- State to back up: the Postgres database (index, audit log, job records, rate limits) and the S3 bucket (source documents, one prefix per tenant) with its KMS key. Queues and caches are not backed up.
- A backup or a restore check connects as a role that reads every tenant (superuser, or `BYPASSRLS` with `pg_read_all_data`). The application role cannot: row-level security is forced on it.
- `scripts/restore_drill.py`: `run(source_dsn, admin_dsn=, dump_file=, scratch_db=, keep=, restored_dsn=, allow_older=)` returns `{"ok", "mode", "checks": [{"name", "ok", "detail"}], "rows", "audit", "dump_bytes", "timings"}`. Exact mode compares every table in `public` row for row from one snapshot; older-copy mode requires each restored audit chain to be a prefix of the source chain. Exit 0 pass, 1 failed check, 2 could not run.
- `scripts/reconcile_storage.py`: `reconcile(store)` returns `{"ok", "documents_with_a_source", "objects_in_storage", "missing", "unreferenced"}` for the configured tenant; exit 1 when a source is missing. `restore_deleted` removes delete markers on a versioned S3 bucket.
- The bucket should be versioned. The application deletes every version of an object it deletes (a purge is final); a delete marker therefore means a delete from outside the application.
- Alert rules live in `deploy/monitoring/prometheus-alerts.yml`; every rule names only exported metrics and links a section of `docs/operations/incident-runbook.md` (`tests/test_monitoring_rules.py`).
- Full reference: `docs/operations/backup-restore.md`. Proven on Postgres with pgvector and on an S3 emulator, not on a managed cloud service.

## Model version contract (2026-12-04)

- `EMBEDDING_MODEL_REVISION` and `RERANKER_MODEL_REVISION` (a model hub commit hash, tag or branch; unset means not pinned) select the exact published version of each local model. `Settings.embedding_model_revision` / `reranker_model_revision` validate them.
- `EmbeddingEngine(model_name, revision=None)` and `RerankingEngine(model_name, device, revision=None)` pass `revision=` to the library only when one is set, from the argument or else from the environment variable, so scripts that build an engine without `Settings` are pinned inside the image too. `LocalReranker(model_revision=)` carries it from `Settings`.
- The Dockerfile sets both variables before `scripts/precache_models.py` runs, so the build downloads those commits and the offline application can load nothing else.
- A completed chat's audit event carries `embedding_model`, `reranker_model`, `embedding_model_revision` and `reranker_model_revision` when pinned, and `llm_model` when `SYNTHESIS_MODEL` or `LLM_MODEL` is set. Configuration only: no model server is asked.
- Register and procedures: `docs/governance/model-register.md`, kept in step with the image by `tests/test_model_register.py`.

## Evaluation run contract (2026-12-04)

- `eval/run_eval.py --stage answers|judge|all`. The answers file is `{"kind": "claimsrag-eval-answers", "created_utc", "generator_model", "top_k", "rows": [...]}`; each row holds the question, reference, `source` and `avoid` lists, both modes' filenames and passages, the answer, `answer_contexts` (sources plus the claim dossier) and `chat_error`.
- The results file keeps `{"summary", "results"}` and every earlier key. `summary.model` is the generator. Added: `generator_model`, `judge_model`, `judge_host`, `judge_local`, `judge_is_generator`, `judge_repeats`, `<metric>_ci95`, `judge_spread` (with repeats), `groups`, `source_in_top_rate`, `avoid_ranked_first`, `answers_created_utc`, `judged_utc`. Rows gain `group`, and with repeats `<metric>_runs` and `<metric>_spread`.
- `eval/judge_config.resolve_judge(environ, generator_model=, generator_base_url=, require_separate=)` reads `EVAL_JUDGE_MODEL`, `EVAL_JUDGE_BASE_URL`, `EVAL_JUDGE_API_KEY`, `EVAL_JUDGE_REPEATS` and `EVAL_JUDGE_ALLOW_REMOTE` and raises `JudgeConfigError`. A judge that is not on loopback needs `EVAL_JUDGE_ALLOW_REMOTE=synthetic-corpus-only`; a key is never written or printed.
- A failed judging is `None` everywhere and is left out of every mean, interval and pairing.
- `eval/compare_runs.py OLD NEW`: exit 0 nothing lower, 1 a metric's whole 95% interval is below zero, 2 not comparable.
- `eval/drift_monitor.py` treats a different `judge_model` as a model change (a file without one judged with `model`).
- Guide: `docs/operations/evaluation-runs.md`.

## Document currency contract (2026-12-04)

- `documents` carries `effective_from` (first day in force), `effective_to` (first day no longer in force) and `superseded_by` (a filename, informational). SQLite: three TEXT columns added by `_init_db`. Postgres: `date`, `date`, `text` with the check constraint `documents_effective_range` (Alembic `0006`).
- `currency_status(effective_from, effective_to, as_of=None)` returns `current`, `scheduled` or `retired`; no dates means `current`. Dates are `YYYY-MM-DD` text (`clean_iso_date`), compared as text in SQLite and as dates in Postgres. "Today" is `today_iso()`, the server's local date.
- `VectorStore.search_similarity(..., as_of=None)` leaves out every document not in force on `as_of` (today by default) in the vector leg, the keyword leg and the claim rerank candidates, in both stores and both Postgres vector modes. The API always uses the default.
- `VectorStore.set_document_currency(filename, claim_id=None, *, effective_from, effective_to, superseded_by)` sets all three (None clears) and returns the listing row or None. `add_document` keeps the three values when it replaces a same-scope document. Not wrapped by `guard_store`: nothing is destroyed.
- Listings (`get_all_documents`, `get_claim_documents`) return `document_row(...)`: the four old keys plus `effective_from`, `effective_to`, `superseded_by`, `currency`.
- `POST /api/documents/currency` `{filename, claim_id?, effective_from?, effective_to?, superseded_by?}` needs `documents:delete`; 400 for a bad date, a range that does not run forwards, a self-reference or a replacement not in the same scope; 404 when the document is not there. Audit event `document_currency` with outcome `updated`, `invalid`, `not_found` or `denied`.
- Full reference: `docs/governance/document-currency.md`.

## Legal hold and retention contract (2026-12-04)

- `LEGAL_HOLDS_FILE` is JSON: `{"hold_everything": bool, "holds": [{"claim_id": str, ...text fields}]}` (a bare claim id string is accepted as an entry). `backend/legal_hold.LegalHolds(path)` loads it at startup (`LegalHoldFileError` stops the start) and re-reads it when its modification time or size changes, at most every 5 seconds. A failed re-read keeps the last good copy. `ensure_not_held(..., fresh=True)`, which the stores call inside a delete or replacement, reads the file every time and raises `LegalHoldError` when it cannot.
- `is_held(claim_id)` is true for a listed claim, and for everything (including `None`, the global documents) under `hold_everything`. `ensure_not_held(claim_id, action)` raises `LegalHoldError`, a `ValueError`, so the ingestion worker fails the job as `REJECTED_BY_STORE` without retrying.
- Two layers: the API answers 409 with audit outcome `held` (`/api/delete`, `DELETE /api/claims/{id}`, an upload whose filename already exists in the claim), and `guard_store(store, holds)` wraps the store instance's `delete_document` and `add_document` so every other caller is refused. `build_dependencies` guards every store it builds. `purge_claim(..., legal_holds=)` checks before the first delete and falls back to the holds the store was guarded with.
- A reload that changes the holds records a `legal_hold_change` audit event (`added`, `removed`, `hold_everything`; subject `system:legal-holds-file`), once per process.
- **Hold records and the holds lock (2026-12-30).** `backend/hold_records.py` keeps holds in the database (`PostgresHoldRecords`, table `legal_holds` from Alembic `0008`; `SqliteHoldRecords`, a file beside the store, `X.holds.db` for `X.db` and the full name plus `.holds` for any other name). A document is held when the records or the file say so, and if either cannot be read the change is refused. `scripts/legal_holds.py` is the only way to change the records; a hold is accepted when `place` or `import-file` exits 0.
- A delete or replacement takes the holds lock as its last step and keeps it through the commit (`committing_under_holds`). Postgres uses a per-tenant transaction advisory lock, shared for deletes and exclusive for hold changes. The check is a separate statement after the lock, so it needs READ COMMITTED and refuses under a stricter level. SQLite uses `BEGIN IMMEDIATE` on the holds file, and `store_meta.legal_holds_file` records that the file exists.
- The holds lock comes before the audit log's append lock. The audit event for a hold change is written after the change commits and never decides whether it stands.
- A script that runs with the application's configuration and builds its own store uses `guard_store(store, build_legal_holds(settings, store))`, which reads the file as well as the records. `guard_with_own_records(store)` reads only the records: it is for a script that works on its own data or refuses to run when a holds file is configured.
- `VectorStore.claim_document_summary()` returns `[{"claim_id", "documents", "newest_uploaded_at"}]` for the tenant's claims. `scripts/expire_documents.py`: `plan(...)` returns one decision per claim (`expire`, `keep`, `held`, `busy`, `status`, `status_unknown`, `undated`); `apply(...)` purges the `expire` ones through `purge_claim` and records `claim_purge` with `reason: "retention"`. Exit 0 finished, 1 a claim failed, 2 could not start (including a claims system that is unavailable when `--require-status` is given).
- Full reference: `docs/governance/retention-schedule.md`.

**Embedding model record (2026-12-04)**

- `rag_engine.embedding_model_id(name, revision)` is `name@revision`, or the name alone. `EmbeddingEngine.model_id` returns it; `engine_model_id(engine)` reads it from any engine and returns None when the engine declares no string id (test doubles). `add_document` in both stores writes it to `documents.embedding_model` (Postgres: migration `0007`; SQLite: column added on open). None means "not recorded", never a guess.
- `VectorStore.embedding_model_counts()` returns `{model_id_or_None: documents}` for the tenant. `documents_embedded_by_other_than(model_id, include_unrecorded=False)` returns document ids, oldest first. `reembed_document(document_id, engine)` replaces every child vector of one document and its recorded model in one transaction, embedding with no transaction open; it returns False when the document is gone or changed meanwhile and raises `ValueError` on a different dimension, before any write. `stamp_embedding_model(model_id, recorded_as=None)` changes the record only.
- In SQLite the `UPDATE` on `documents` inside `reembed_document` is what moves `store_meta.vector_generation`, so other processes rebuild their cached matrix.
- `backend/embedding_model_check.py`: `corpus_report(store, configured_id)` returns `{"configured_model", "documents": {"current", "other_model", "unrecorded"}, "other_models", "consistent"}`. `check_at_startup(settings, store)` runs in the application lifespan before the ingestion worker starts: it raises `MixedEmbeddingModels` outside development and test when `other_model` is not zero, warns there instead, and returns None without blocking when the store cannot be read. `/api/status` returns the report under `embedding`.
- `scripts/reembed_documents.py`: `run(...)` returns `(exit code, report)`; a dry run unless `apply`; one `embedding_reembed` audit event per run that changes something.
- Full reference: `docs/governance/model-register.md` ("Changing the embedding model").

## Shared state contract (2026-12-04)

`STATE_STORE=postgres` swaps three adapters in `app_factory.build_dependencies`, all on one
`PgStatePool` (lazy psycopg pool, `app.tenant_id` GUC per connection, separate from the vector
store's pool): `PostgresJobStore` (same methods as `SqliteJobStore`; rows keyed by
`(tenant_id, job_id)`, a foreign tenant's job id raises `KeyError`), `PostgresRateLimiter`
(`check(key)` = advisory lock on the key, prune, count, insert, all on the database clock; falls
back to an in-process window when the database is unreachable) and `PostgresAuditSink`
(`record`, `read_events`, `verify_chain`, `hash_at`). Schema: Alembic `0004`. An audit row's
`payload` is the canonical JSON text that was hashed, stored as `text` because `jsonb` would
reorder it; `hash = sha256(prev_hash + "\n" + payload)`, genesis `"0" * 64`, one chain per tenant,
appends serialised by an advisory lock.

Archiving (Alembic `0005`, `backend/audit_archive.py`): `export(pool, before, out_dir)` writes a
tenant's events up to a cutoff as gzip JSON lines plus a manifest and deletes nothing;
`verify_archive` and `verify_history` check archives from the files alone; `prune(pool, archive,
min_age_days=)` deletes exactly one verified archive's events and inserts an `audit_checkpoints`
row in the same transaction (trigger disabled and re-enabled inside it, table owner only).
`chain_start(conn, tenant_id)` returns the newest checkpoint's `(head_hash, events_archived)` or
the genesis hash and 0: `record` chains from it when the table is empty, `verify_chain` starts
from it and reports `archived_events`, and `events` keeps counting every event ever recorded.

## Metrics contract (2026-12-04)

`create_app` builds one `backend.metrics.Metrics` (own `CollectorRegistry`) as `runtime._metrics`.
The request middleware in `backend/api.py` binds it and the request id to context variables for
the request, counts in-flight requests, and records `observe_http(method, route_template,
status, seconds)` when the response starts. Starlette copies the context into the worker thread
of a sync endpoint and into each step of a streamed body, so `with stage("name"):` and
`@timed("name")` anywhere below the endpoint record on that app's metrics; with nothing bound
(ingestion worker thread, scripts, unit tests) they do nothing. `_audit` is the single point
that counts audited actions and answer-check actions, from the same fields it writes to the
audit sink. `register_runtime_gauges` adds scrape-time gauges for objects that already keep
counters (ingestion worker, rerank batcher, rate-limit fallback, psycopg pools); a reader that
raises reports NaN. Label values pass through `_label()` (lowercase identifier or `"other"`),
the method is held to the standard verbs, and `route` is the matched template or `"unmatched"`.
`/metrics` is registered only when `METRICS_ENABLED=true`. Operator view:
`docs/operations/local-and-production.md`, "Metrics and logs".

## Tracing contract (2026-12-04)

`create_app` builds one `backend.tracing.Tracing` (own `TracerProvider`, batch OTLP/HTTP exporter
configured by the SDK from `OTEL_*`) as `runtime._tracing` when `TRACING_ENABLED=true`, else
`None`, and shuts it down in the lifespan. The request middleware calls `start_request` (server
span, made current; a client `traceparent` is the parent only with `TRACING_TRUST_INCOMING`),
then `finish_request` (name `METHOD route-template`, status, request id) and wraps the response
body with `end_after_body` so the span ends with the last byte. `metrics.stage(name)` opens a
child span of the same name through `start_stage`/`end_stage`, so there is no second set of
instrumentation points. `stage(..., detached=True)` is for a block inside a generator: its span
is not made current, because each step of a streamed body runs in a different context copy.
`inject_headers` adds `traceparent` (W3C trace context only, no baggage) to LLM requests, and
`current_ids` feeds `trace_id`/`span_id` to the JSON log formatter. Spans never record
exceptions; an error sets status `ERROR` with the exception's type name.

**The ingestion worker** (2026-12-04) is not a request, so `create_app` hands it the same objects
with `IngestionWorker.instrument(metrics=, tracing=)`. `process_message` binds both for the
message, opens one `ingestion.job` consumer span (`Tracing.start_job`/`end_job`: attributes
`claimsrag.job.action`, `claimsrag.outcome`, and `claimsrag.job.id` when it is an id this
application minted) and wraps its steps in `stage("ingest_fetch" | "ingest_parse" |
"ingest_index" | "ingest_delete")`. `IngestionService` puts `tracing.current_traceparent()` on
each message it queues (`traceparent`, ids only), and `start_job` uses it as the parent, so the
upload request and its indexing are one trace. A message without one (an S3 event, an untraced
request) starts its own trace. A failure the worker handles (a retry, a dead letter) is the
job's outcome, not a span error; only an exception that escapes the handler marks the job span.

## Claims tools contract (2026-10-16)

`backend/claims_tools.py` is pure Python with no I/O. `labor_rate_check(estimate)`,
`oem_rider_check(vehicle=, loss_year=, endorsements=, mileage=)`,
`total_loss_check(state=, repair_cost=, acv=, salvage=)` and
`deductible_apply(lines=, plan=, deductible=, endorsements=, custom_ops=, excluded=)` each return
a dict with `tool`, a status or result, and `inputs`: a list of `{name, value, source, section}`.
`render_inputs()` turns those into the citation table shown in chat. Rule values mirror the
generator text; `tests/test_claims_tools.py` fails on drift. Missing inputs (ACV, salvage,
mileage) are reported, never assumed. Findings that are not math (custom-equipment lines, SIU
exclusions) live in `CLAIM_EVIDENCE` in `agentic_router.py` for the demo claims, and come from the configured claims source otherwise (see Claims source contract).

## Answerability gate contract (2026-10-25)

`OpenAICompatibleClient.yes_probability(messages, *, model, stage="answerability_check")` posts
`max_tokens: 1, temperature: 0, logprobs: true, top_logprobs: 10` and returns
`yes_share(top_logprobs)` = P(yes) / (P(yes) + P(no)), with case and leading spaces folded, or
None when the server sends no logprobs. Stages ending in `_check` use `LLM_CHECK_TIMEOUT_SECONDS`.
Lemonade (llama.cpp) returns `choices[0].logprobs.content[0].top_logprobs`.

`backend/answerability.py` is pure apart from that duck-typed client. `judge_joint(client, query,
passages)` sends every served passage (up to 12, 900 chars each, HTML-escaped inside
`<passage file=...>` delimiters) in one call. `judge()` scores each passage separately and is kept
for the probe. Both return None on any failure and never raise. The prompt tells the model it is not
answering the question: a passage that settles it with "no" or "excluded" counts as yes. Without
that line, yes/no questions whose answer is no scored ~0.

`AgenticRAGRouter._answerability_gate` runs after `_assemble_context`, on the exact `top_matches`
synthesis would see. It is skipped when the gate is off, when a computed tool section exists
(SIU, subrogation, coverage and other claim audits answered by `claims_tools`), and when the judge
returns None (fail open, logged). A refusal returns `sources: []` (so `structured_projection` reports
`insufficient_evidence`) plus `answerability: {p_yes, threshold, judged}`. Measure with
`scripts/probe_answerability.py` (the absent set is `eval/absent_queries.py`).

## MCP server contract (2026-12-07)

- `backend/mcp_server.py` speaks newline-delimited JSON-RPC 2.0 (`2025-03-26` and `2024-11-05`) over stdio using Python stdlib only (no new `requirements.txt` dependency). `main()` saves `stdout` for JSON-RPC frames and redirects `sys.stdout` + logging to `stderr`.
- `backend/mcp_service.py` wraps the existing `AppDependencies` graph with a strictly read-only principal (`build_mcp_principal`: only `siu` or `adjuster`; `MCP_SUBJECT` required outside `development`/`test`) and lazy `EmbeddingEngine` initialization.
- Exposes 12 read-only tools (all marked `readOnlyHint: true`, `destructiveHint: false`), 3 resource templates + dynamic URIs (`claimsrag://*`), and 5 advisory workflow prompts. `claimsrag_ask` enforces the same decision guard, `answer_guard`, `provenance_check`, `conflict_check`, `figure_check`, `structured_projection`, and metadata-only audit log (`channel: "mcp"`) as `POST /api/chat`.

## Component / Service Status

| Component | File | Status | Notes |
|---|---|---|---|
| RAG Core Engine | `backend/rag_engine.py` | **Active** | Hybrid vector+FTS5+RRF retrieval with cross-encoder rerank; in-memory normalized embedding cache. |
| Agentic Router | `backend/agentic_router.py` | **Active** | Plan → retrieve → self-correct → synthesize; online (LM Studio) + simulated modes. |
| MCP Stdio Server | `backend/mcp_server.py`, `backend/mcp_service.py` | **Active** | Read-only stdio JSON-RPC 2.0 server (`./run mcp`), 12 tools, resources, prompts, and client setup generator. |
| Reranking Engine | `backend/rag_engine.py` | **Active** | `cross-encoder/ms-marco-MiniLM-L-6-v2` on CPU. |
| FastAPI Backend | `backend/app.py` | **Active** | Serving on port 8000; per-claim scoping + document serving. |
| Web Frontend | `frontend/*` | **Active** | Claims queue, per-claim folders, viewable citations, pipeline logs. |
| Batch Ingest CLI | ingest_all.py | Active | Batch-indexes the sample/seed document set. |
| Answer Guard | `backend/answer_guard.py` | **Active** | Post-generation: withholds unsupported claim-outcome assertions and off-allowlist contacts (`ANSWER_GUARD_MODE`, default withhold). |
| Conflict Check | `backend/conflict_check.py` | **Active** | The model extracts values and optional quantity labels. Code compares compatible units and thresholds across sources. Disagreement yields `conflicting_evidence` (`CONFLICT_CHECK`, default llm). |
| Provenance Check | `backend/provenance_check.py` | **Active** | Runs after the answer guard on live answers. Code checks filenames and bare reference labels. The model checks whether a source directs the reader to repeat an identifier. Withheld answers skip conflict detection and carry `insufficient_evidence`. Response carries `provenance` {action none/redacted/withheld, findings, judged, errors}; audit gets `provenance_action`/`provenance_findings` (`PROVENANCE_CHECK`, default llm). |
| Figure Check | `backend/figure_check.py` | **Active** | Live answers only, when the router attached a `tool_section` (known claim, audit-type query). `api.tools_result` runs last on `/api/chat` and the stream: it checks every money amount, percentage and date in the prose against the section, the sources and the claim dossier (exact after normalization), adds a visible notice plus `figure_check` {action flagged/none, checked, unverified} when something doesn't match, and appends the section after guard/provenance so its citations are never redacted. A withheld answer gets the section without a check; a tool or check error drops only the section or check, with a WARNING. |
| Prompt Defense | `backend/prompt_defense.py` | **Active** | `PROMPT_DEFENSE` default `sanitize`; `sandwich`/`datamark` opt-in (measured quality cost). |
| Adversarial Eval | `eval/adversarial/*`, `eval/run_adversarial_eval.py` | **Active** | Known and white-box held-out injection/conflict suites against a scratch store; `eval/golden_guard_check.py` for false positives. |
| Eval Harness | `eval/*` | **Active** | Naive-vs-hybrid+rerank Context Precision/Recall + live Faithfulness + live Factual Correctness (vs. reference), judged locally via LM Studio. Requires backend server running. |
