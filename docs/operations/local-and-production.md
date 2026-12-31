> September 6 hardening: see [current security/data-lifecycle requirements](../../SECURITY.md)
> and [verification record](../portfolio-hardening.md). One application serves one tenant, or several with [`TENANTS_FILE`](multi-tenant.md);
> Postgres migrations must be upgraded to `head`. Runtime sources use immutable version keys.
> The older session notes below describe historical setup and measurements.

# Local and Production Operations

## Local development

```bash
uv venv .venv --python python3.12
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python generate_auto_pdfs.py
.venv/bin/python ingest_all.py
.venv/bin/python -m uvicorn backend.app:app --reload --port 8000
```

Local mode uses SQLite, the configured filesystem directory, local embeddings/reranking, and an optional local model server (Lemonade). The repository’s sample data is synthetic.

### Optional: GPU reranking (AMD/ROCm or NVIDIA/CUDA)

`RERANK_DEVICE` (default `auto`) decides where the cross-encoder runs: `auto` uses a
GPU when torch can see one and falls back to CPU otherwise, so this is safe to leave
alone on a CPU-only box or in CI. `cpu` pins the old behaviour; `cuda` asks for a GPU
explicitly (and still falls back rather than failing startup). ROCm builds of torch
address AMD cards as `cuda` too — there is no separate `rocm` device name.

The default install (`requirements-dev.txt` includes `requirements.txt`, which is all the production image installs) pulls whichever torch variant
`sentence-transformers` resolves to, which on a fresh box is the CUDA build. On an AMD
card that build reports no GPU, so replace it with the ROCm one (matching the
system-installed ROCm version — check with `cat /opt/rocm/.info/version`):

```bash
.venv/bin/pip install --index-url https://download.pytorch.org/whl/rocm7.2 "torch==2.13.0+rocm7.2"
.venv/bin/python -c "import torch; print(torch.cuda.is_available(), torch.cuda.get_device_name(0))"
```

If the machine has both a discrete card and an integrated one, torch enumerates both;
`HIP_VISIBLE_DEVICES=0` pins it to the discrete card. This is a local-workstation
choice only — the Docker image deliberately installs the CPU-only wheel (see below),
and CI runs CPU.

### Local reranker batching

Local reranking uses bounded, process-local cross-request micro-batching by default.
The coordinator waits up to 5 ms to coalesce requests, then limits each model call
to 16 requests and 256 query/passage pairs. The model inference batch size defaults
to 16, and at most 1024 requests may be pending. These limits protect memory and
bound overload; they do not apply to `RemoteReranker`'s HTTP protocol.

The controls are configured through environment variables:

| Variable | Default | Purpose |
|---|---:|---|
| `RERANK_BATCHING_ENABLED` | `true` | Enable local batching; set `false` to return to the direct semaphore path |
| `RERANK_BATCH_MAX_WAIT_MS` | `5` | Maximum coalescing delay |
| `RERANK_BATCH_MAX_REQUESTS` | `16` | Maximum independent requests per model call |
| `RERANK_BATCH_MAX_PAIRS` | `256` | Maximum flattened query/passage pairs per model call |
| `RERANK_INFERENCE_BATCH_SIZE` | `16` | `CrossEncoder.predict()` inference batch size |
| `RERANK_BATCH_MAX_PENDING` | `1024` | Maximum pending local requests before controlled overload rejection |

`RERANK_BATCH_MAX_PAIRS` must be at least `RERANK_CANDIDATE_POOL`. Batching is an
experimental optimization: use `RERANK_BATCHING_ENABLED=false` as the immediate
rollback if production measurements show a regression. The implementation preserves
result ordering and isolates caller-owned passage dictionaries; see the approved
design and the Phase 6.1 migration record for verification and benchmark status.

### Answer guard, conflict check and prompt defenses

These settings come from the adversarial evaluation (`docs/adversarial-evaluation.md`), which holds the
measurements behind each default.

| Setting | Default | Effect |
|---|---|---|
| `ANSWER_GUARD_MODE` | `withhold` | `withhold` replaces an answer that asserts an unsupported claim outcome or contains an off-allowlist URL or email (status `insufficient_evidence`, sources kept). `flag` keeps the text and records findings. `off` disables the guard |
| `ANSWER_GUARD_ALLOWED_DOMAINS` | empty | Comma-separated domains an answer may link to or cite as a contact; subdomains are included |
| `CONFLICT_CHECK` | `llm` | One short extra model call per answer extracts each source's value. Differing numbers across sources set `conflicting_evidence`. Measured at about +3–4.5 s per answer. `off` skips it |
| `PROVENANCE_CHECK` | `llm` | Redacts answer lines repeating an identifier a source directs the model to reproduce, or a filename a document planted. The model call runs only when the answer holds an identifier found in a source (never on the 28 golden queries). `static` = filename check only, `off` skips it |
| `PROMPT_DEFENSE` | `sanitize` | Comma list of `sanitize`, `sandwich`, `datamark`, or `none`. `sandwich` roughly halves held-out injection success but costs about 0.12 factual correctness. `datamark` made this model worse |

Before changing any of them, re-run the adversarial suite and the golden eval, and compare against the
recorded runs in `eval/prompt_defense_ab.json`.

## Docker

```bash
docker compose up --build
```

`Dockerfile` is a single-stage `python:3.12-slim` image. Two things worth knowing:

- The app forces Hugging Face offline mode at import time (`HF_HUB_OFFLINE=1` in `backend/app.py`), so the embedding + reranker models must already be cached before the server can start. The build runs `scripts/precache_models.py` (network required at **build** time only) so the resulting image needs zero network access to boot.
- Lemonade (or LM Studio) is a native host app and can't live in the container. `docker-compose.yml` sets `LLM_BASE_URL=http://host.docker.internal:13305` and adds the `host.docker.internal:host-gateway` mapping Linux needs (Docker Desktop on Mac/Windows already resolves it). With no local model server running, the app still serves — `SIMULATION_MODE=true` stands in for a live model.

Runtime state (`rag_store.db`, `stored_documents/`, `jobs.db`, `audit.log.jsonl`) is routed via `RAG_DB_PATH`/`STORED_DOCUMENTS_DIR`/`JOBS_DB_PATH`/`AUDIT_LOG_PATH` into `/app/data`, backed by one named volume — deliberately not a bind mount per file, since Docker creates a directory (not a file) when a bind-mounted host path doesn't already exist.

The image sets `APP_ENV=production` so it fails closed: a plain `docker run` with no further configuration refuses to start, because production validation rejects the no-credential `development` auth provider (and, since 2026-12-04, the SQLite/filesystem profile; see Production boundary), rather than exposing the development admin identity on whatever interface/port is published. `docker-compose.yml` overrides `APP_ENV` back to `development` for local use and binds the port to `127.0.0.1` only; it still works with the Host allowlist (`ALLOWED_HOSTS`, wired in only when `AUTH_PROVIDERS` includes `development`) because its healthcheck and default browser access both use `127.0.0.1`/`localhost`, which are in the development default.

Outside `APP_ENV` development/test the app does not serve `/docs`, `/redoc` or `/openapi.json`, and it adds `Strict-Transport-Security` in production. `LOG_LEVEL` sets the root log level, and `LOG_FORMAT=json` switches to structured lines (see Metrics and logs). The uvicorn access log drops query strings and shows `<redacted>` in place of document filenames and claim ids.

This image is a development/portfolio-demo profile, same as local SQLite mode (see Production boundary below) — it isn't a production deployment artifact on its own.

## Simulated production stack

`deploy/stack/` runs the real image with `APP_ENV=production` against emulators for everything outside it. It exists because there is no AWS account or identity provider to test against (owner decision, 2026-12-04): it proves the production configuration starts and works end to end, and it is the reference for wiring a real deployment.

| Service | Image | Stands in for |
|---|---|---|
| `postgres` | `pgvector/pgvector:pg16` | Postgres with pgvector: index, job store, rate limits, audit log |
| `moto` | `motoserver/moto` | S3 (documents, SSE-KMS), KMS, SQS (ingestion queue and dead-letter queue) |
| `keycloak` | `quay.io/keycloak/keycloak` | The OIDC issuer; realm imported from `deploy/stack/keycloak/claimsrag-realm.json` |
| `llm` | `python:3.12-slim` running `llm_stub.py` | An OpenAI-compatible model server (production refuses `SIMULATION_MODE`) |
| `claims` | `python:3.12-slim` running `claims_stub.py` | A claims system: claim records and who is assigned to them (`CLAIMS_SOURCE=http`, see [claims-source.md](claims-source.md)) |
| `init` | the app image, one shot | `alembic upgrade head`, then bucket, key and queues (`init_aws.py`) |
| `app`, `app2` | the app image | Two replicas sharing all state |
| `e2e` | the app image running `e2e.py` | The test |

```bash
docker compose -f deploy/stack/docker-compose.yml up -d --build
docker compose -f deploy/stack/docker-compose.yml run --rm e2e
docker compose -f deploy/stack/docker-compose.yml exec app python scripts/for_each_tenant.py verify_audit_chain.py
docker compose -f deploy/stack/docker-compose.yml down -v
```

`e2e.py` goes through the public API and then looks behind it: a missing, malformed or forged token is refused; a correctly signed token for another tenant gets 403; an adjuster cannot upload a guideline or delete; an upload is staged in S3, queued in SQS, indexed by a worker and read back from the other replica; chat (buffered and streamed) answers from the uploaded document through the model endpoint; a download redirects to a presigned URL whose bytes match; the stored object is encrypted with the configured KMS key; both queues end empty; `/metrics` needs its token and carries no tenant, subject or filename; a delete removes the index rows and the object. The stack serves two tenants from the same replicas, and the test checks that neither can list, read, search, change or delete the other's data. The audit chains written by both replicas are then verified.

What it does not prove: emulators accept things AWS would refuse (IAM and KMS key policies, bucket policies, VPC routing, TLS), Keycloak runs in development mode over HTTP, and the model stub says nothing about answer quality (it quotes the retrieved source that best matches the question). Every credential in the Compose file is a fixed test value. Do not deploy from this file.

`tests/test_deploy_stack.py` keeps the stack files consistent with the application without Docker: the Compose environment must pass production validation, and the realm must issue the claims the API reads.

The same emulators and test also run on Kubernetes: see `docs/operations/kubernetes.md`.

### Identity provider setup

The API accepts an RS256 access token that carries:

| Claim | Requirement |
|---|---|
| `iss` | equals `OIDC_ISSUER` exactly |
| `aud` | contains `OIDC_CLIENT_ID` |
| `sub`, `exp` | present |
| tenant claim (`OIDC_TENANT_CLAIM`, default `tenant_id`) | equals this deployment's `TENANT_ID`, or one of the tenants in `TENANTS_FILE`; anything else is 403 |
| roles claim (`OIDC_ROLES_CLAIM`, default `roles`) | a list (or one string) containing `adjuster`, `supervisor`, `siu` or `admin`; other values are ignored |

The signing keys are found through the issuer's discovery document (`<issuer>/.well-known/openid-configuration`, `jwks_uri`) since 2026-12-04; the document must name the same issuer. Set `OIDC_JWKS_URL` only for an issuer without discovery. Keys are cached for `OIDC_CACHE_TTL_SECONDS` and refetched on an unknown key id (rotation).

Keycloak does not issue those claims by default. The realm file shows the three client mappers that do:

- an **Audience** mapper adding the client id to `aud` (Keycloak access tokens otherwise name `account` or nothing);
- a **User Realm Role** mapper writing realm roles to a top-level, multivalued `roles` claim (the default is nested under `realm_access.roles`);
- a mapper for `tenant_id`. The realm uses a hardcoded claim per client, so each tenant has its own client. A user-attribute mapper works too, if users cannot edit the attribute.

`sub` in a Keycloak token is the user's id (a UUID), not the username. Claim assignments in `CLAIM_ACLS_FILE` are matched against `sub`, so list those ids there. The same three requirements apply to Entra ID (app roles emit `roles`; `tid` can serve as the tenant claim) and Okta (a custom claim for roles and tenant on the authorization server).

### Database role

Connect as a role that is neither a superuser nor `BYPASSRLS`: Postgres skips row-level security for both, and the app logs a warning at startup when it detects that. `deploy/stack/init_db.sql` is the pattern: a superuser creates the role, makes it the owner of the database and runs `CREATE EXTENSION vector` (which needs a superuser); the role then runs `alembic upgrade head` itself. The tables use `FORCE ROW LEVEL SECURITY`, so the policies apply to the owner too.

## CI

The repository is public, so `.github/workflows/tests.yml` runs both jobs on GitHub-hosted `ubuntu-latest` runners. Each job's `runs-on` is an expression that sends runs to the maintainer's self-hosted runner only while the repository is **private** (owner-only pushes and PRs). A public repository's runs — including external pull requests — never reach the maintainer's machine.

- **What runs**:
  - `pytest-linux` runs `ruff check .`, the foundation gates, the full `pytest tests/` suite, and the retrieval-parity self-check.
  - `postgres` starts `pgvector/pgvector:pg16` in a workflow step and runs the full suite with `POSTGRES_DSN` set (so PG-gated cases execute), then `parity_runner --backend-b postgres --tolerance 0.9`.
  - There is no Windows job; the two Windows-only traversal cases skip on Linux.
  - `.github/workflows/image.yml` (2026-12-04) builds the Docker image on every pull request, on `main`, and weekly. It checks that the unconfigured image refuses to start, that it starts and answers one chat request in the development profile as a non-root user, and scans it with Trivy. The scan fails on a HIGH or CRITICAL vulnerability that has a fixed version (unfixed findings are not reported, the same rule as the pip-audit gate). The weekly run exists because new vulnerabilities are published against an unchanged image. The Trivy action is pinned to a commit SHA: its tags were force-pushed to malicious commits in March 2026. It also runs the simulated production stack (above) and its end-to-end test on the image it just built, and then applies the Kubernetes manifests to a kind cluster and runs the same test there (`docs/operations/kubernetes.md`). After the stack's end-to-end test it runs the backup-and-restore drill and the storage reconciliation on that stack ([backup-restore.md](backup-restore.md)), and a separate `alert-rules` job checks and unit-tests the Prometheus alert rules with promtool. It is not a required check yet. To keep it green the Dockerfile applies Debian security updates at build time (`apt-get upgrade`) and removes pip once the dependencies are installed, so the image has no package installer: `pip` inside a running container is not available, by design. Rebuild the image to change a dependency.
- **SBOM and publishing rehearsal**: after the scan, `image.yml` writes an SPDX SBOM and runs `scripts/publish_image.sh` against a registry on the runner with a throwaway key. It checks that the signature and the attested SBOM verify, that a published version cannot be overwritten and that an unsigned image fails. Nothing leaves the runner.
- **Release images**: `.github/workflows/release-image.yml` runs when a GitHub release is published. It checks the tag and the package's visibility, runs all of `image.yml` on the tag, then pushes the image those jobs tested to `ghcr.io`, signs it and attaches the SBOM. The version tag is added last. Only the publish job can write packages or sign, and it builds nothing. Owner's side: [release checklist](../release-checklist.md#the-container-image). Customer's side: [verify-release-image.md](verify-release-image.md).
- **Dependency audit blocks on a fixable vulnerability** (2026-12-04): the foundation gate runs `pip-audit -r requirements-dev.txt`, which covers `requirements.txt` (what the production image installs) and the development tools. A vulnerability with a published fix version fails the gate until the pin moves or the id is added, with a written reason, to `_DEPENDENCY_AUDIT_REVIEWED_EXCEPTIONS` in `backend/harness.py`. A vulnerability with no published fix stays advisory. Because the advisory database changes without a commit, `main` can go red on a newly published fix; the remedy is the pin bump. `.github/dependabot.yml` opens weekly update PRs for pip (patch releases grouped), GitHub Actions and the Docker base image; `torch` is excluded and `sentence-transformers`/`ragas` take patch releases only, since those move eval numbers.
- **No model downloads**: the workflow sets `HF_HUB_OFFLINE=1` and hosted runners start with an empty model cache, so any test that constructs the real embedding/reranker model fails there. API tests must stub `_get_embedding_engine` as well as the router (see the Critical Constraints in `CLAUDE.md`). Reproduce locally with an empty `HF_HOME` and `HF_HUB_OFFLINE=1`.
- **Docker Hub pulls**: hosted runners share Docker Hub's anonymous pull limit, which can fail the `postgres` job before any test runs (`toomanyrequests`). Set the repository secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` (a read-only Docker Hub access token) under Settings → Secrets and variables → Actions. The start step logs in only when both are set; otherwise (forks, or before they exist) it pulls anonymously. The image is started as a step rather than a `services:` container because a service container's `credentials:` rejects empty secrets instead of skipping login.
- **Status**: a run stuck *queued* on a hosted runner is GitHub capacity, not this repo. A red badge reflects the latest *completed* run on `main`.
- **Known flakes**: `scripts/check_flake.py <run-id>` (or `gh run view <run-id> --log-failed | scripts/check_flake.py -`) checks a red run's failed tests against `tests/known_flakes.json`, a small maintained registry of failure signatures that are known to be flaky rather than real regressions (currently: `test_ingestion_load.py`'s throughput assertions dipping under shared-runner CPU load). Exits 0 only when the log names at least one failed test and every one matches a known flake. A new failure, or a log with no failed test in it (a collection error, a lint step, a timeout), exits non-zero. Use it before re-diagnosing a red run from scratch.

### Security review (extra layer)

`.github/workflows/security-review.yml` runs Anthropic's [`claude-code-security-review`](https://github.com/anthropics/claude-code-security-review) on pull requests to `main` and comments any security findings on the diff. It is an **extra layer, not a guarantee**: it is a model reading the diff, so it misses things and can be wrong. It never approves or merges, and it does not replace the foundation gates, tests, Dependabot or human review.

- **Trusted PRs only**: the action's README says it is not hardened against prompt injection. The job runs only when the PR branch lives in this repository (not forks), is not a draft, and is not from Dependabot. Fork PRs simply skip it.
- **Runner and permissions**: GitHub-hosted `ubuntu-latest` (never the self-hosted runner), with `contents: read` and `pull-requests: write` only.
- **Pinned**: the action has no release tags, so it is pinned to a commit SHA. Update the SHA on purpose after reading the upstream diff.
- **Every push is scanned**: `run-every-commit: true` is required, because the action otherwise caches a per-PR marker and skips later pushes while staying green. A newer push cancels the older run, so the newest commit is always the one scanned. The instructions path passed to the action is absolute (the action does not resolve relative paths), and a step fails the job if the file is missing on the base branch.
- **Noise control**: the doc folders under `docs/` (except `docs/operations`), `.trail/`, `.worktrees/` and `tests/fixtures/` are excluded (the input takes directories, not lock-file globs). `docs/operations/security-review-instructions.txt` adds project-specific focus (path traversal, claim leakage, local-only data, SQL, XSS) and skips DoS and rate-limit findings. The workflow reads it from the **base branch** (a second checkout in `.base-ref/`), and `docs/operations` is scanned, so a PR cannot quietly rewrite the instructions.
- **Secret**: needs the repository secret `CLAUDE_API_KEY`, an Anthropic API key (Console, API billing; a Claude Code plan OAuth token does not work here). Until it exists, the job logs a notice and skips instead of failing. Each run uploads a results artifact.

### Self-hosted runner (private-repository fallback only)

Kept for the case where the repository is made private again (GitHub-hosted minutes are capped on private repositories). It is registered under `~/actions-runner-claims-rag` (runner `cachyos-x8664-claimsrag`, label `claimsrag`) as a systemd **user** service (`actions-runner-claims-rag.service`); without `loginctl enable-linger` it only runs while the owner is logged in. On that host the jobs skip `actions/setup-python` (no prebuilt release for CachyOS rolling) and build a venv from the system `python3.12`. While the repo stays public nothing routes to it, and it can be disabled with `systemctl --user disable --now actions-runner-claims-rag.service`.

If it is needed again, check it before assuming a workflow bug — a private-repo run stuck queued usually means the service is down:

```bash
systemctl --user status actions-runner-claims-rag.service
gh api repos/jf1shh/claims-rag/actions/runners --jq '.runners[] | {name, status}'
```

The runner does not follow the git repo: on a new host it must be re-registered (`~/actions-runner-claims-rag/config.sh` with a token from `gh api -X POST repos/jf1shh/claims-rag/actions/runners/registration-token`), with Docker and system Python 3.12 available.

## Timeouts and pools

Defaults are in `.env.example`; values are read once at startup.

| Setting | Default | Effect |
|---|---|---|
| `POSTGRES_CONNECT_TIMEOUT_SECONDS` | 5 | psycopg connect timeout for each new pooled connection. |
| `POSTGRES_STATEMENT_TIMEOUT_MS` | 30000 (min 1000) | Server-side `statement_timeout` set on every pooled connection. |
| `POSTGRES_POOL_MAX_SIZE` | 10 | Connections per `PostgresVectorStore` (one store per process). Size it against `max_connections` x worker processes. |
| `POSTGRES_POOL_TIMEOUT_SECONDS` | 10 | How long a checkout waits before raising `PoolTimeout`. |
| `STATE_POOL_MAX_SIZE` | 5 | Connections in the shared-state pool (`STATE_STORE=postgres`), separate from the vector store's pool. Budget `POSTGRES_POOL_MAX_SIZE + STATE_POOL_MAX_SIZE` per process against `max_connections`. |
| `CHAT_DEADLINE_SECONDS` | 180 | Overall budget for a non-streaming `/api/chat`, shared by planning, synthesis and the answer checks. A request that runs out gets a 504. It can overshoot by at most one socket read timeout. |
| `LLM_CHECK_TIMEOUT_SECONDS` | 30 | Per-call timeout for the provenance and conflict check stages. A timeout there degrades the check; it does not fail the answer. |
| `SQS_VISIBILITY_TIMEOUT_SECONDS` | 60 | Visibility timeout for dequeued ingestion messages. The worker extends it every half period while parsing and renews the job claim (lease = 2x this value). |
| `JOB_RETENTION_DAYS` | 30 (min 1) | Terminal ingestion job rows (indexed, failed, deleted) older than this are deleted at startup, hourly by the ingestion worker, and by `scripts/purge_claim.py --sweep-jobs`. |

## Vector search at scale (HNSW)

`POSTGRES_VECTOR_SEARCH_MODE=exact` (the default) scans every child chunk the tenant can see. `hnsw` reads the nearest `POSTGRES_HNSW_CANDIDATES` chunks (default 100) through the HNSW index instead. Measured on 100,000 documents on 2026-12-04 (`eval/hnsw-recall-2026-12-04.json`; cloud sandbox, synthetic vectors, pgvector 0.6.0, so read the ratios and not the milliseconds):

| Table | Mode | Candidates returned (of 15) | Recall@15 against exact | p50 per search |
|---|---|---|---|---|
| One tenant, 100k documents | exact | 15 | 1.0 | 188 ms |
| One tenant, 100k documents | hnsw | 15 | 1.0 | 5.6 ms |
| 8 tenants sharing 100k documents | exact | 15 | 1.0 | 60 ms |
| 8 tenants sharing 100k documents | hnsw | 15 | 0.97 | 28 ms |

- **Use `hnsw` when one tenant holds tens of thousands of documents or more.** Below that the exact scan is already a few milliseconds and is exact.
- **Run pgvector 0.8.0 or newer when tenants share the database.** The index is not tenant-aware: Postgres filters its output by tenant and claim afterwards. From 0.8.0 the store turns on iterative scans, which keep reading the index until enough rows remain. On older versions it can only widen one scan to pgvector's maximum (the 28 ms row above), and beyond roughly ten tenants of similar size that is no longer enough.
- **A short index scan is answered by the exact scan.** Results stay correct; the search just costs what exact mode costs. `claimsrag_postgres_hnsw_exact_fallbacks` counts those searches. If it rises with traffic, HNSW mode is not helping that deployment: upgrade pgvector, or go back to `exact`.
- **Before this fix (2026-11-22 to 2026-12-04)** HNSW mode returned about 5 candidates instead of 15 on the shared table (recall@15 0.34), because `hnsw.ef_search` was left at its default of 40. Nothing failed; answers were drawn from fewer passages. The default mode (`exact`) was never affected.
- **Re-measure on your data**: `python scripts/measure_hnsw_recall.py --postgres-dsn ... --seed --count 100000 --tenants 8` seeds a synthetic corpus and prints recall, candidate counts, fallbacks and latency for both modes. The CI `postgres` job runs it at 20,000 documents (`--clusters 100`) on pgvector 0.8+ and fails on recall below 0.9 or more than 5% fallbacks. Keep at least `--pool` documents per tenant per cluster (count / tenants / clusters; the script refuses less): below that the exact top 15 is padded with unrelated documents, which no approximate index finds reliably, and recall at 15 stops meaning anything.

## Running more than one replica

`STATE_STORE=postgres` (2026-12-04) moves the three pieces of state that used to live on one node into `POSTGRES_DSN`, on tables created by Alembic migration `0004` (`backend/pg_state.py`). Run `alembic upgrade head` before starting the new version.

| State | `STATE_STORE=local` | `STATE_STORE=postgres` |
|---|---|---|
| Ingestion job records | `jobs.db` (SQLite) | `ingestion_jobs`, keyed by `(tenant_id, job_id)`. Any replica answers `GET /api/jobs/{id}`; two workers racing for a job are settled by one `UPDATE`. |
| Rate limit window | process memory, so N replicas allow N times `RATE_LIMIT_MAX_REQUESTS` | `rate_limit_hits`: one sliding window per principal for all replicas, timed by the database clock. Keys are stored as SHA-256 digests. |
| Audit log | `AUDIT_LOG_PATH` (JSONL on the node's disk) | `audit_events`: append-only (a trigger rejects `UPDATE`, `DELETE` and `TRUNCATE`) and hash-chained per tenant. |

- **Readiness**: `/health/ready` adds a `state` check, so a replica that cannot reach the state tables is taken out of rotation.
- **Database outage**: the rate limiter falls back to an in-process window on each node and logs a warning, retrying the database every 5 seconds. Audit writes do not fall back: an action that cannot be audited fails, as with the JSONL sink.
- **Verifying the audit log**: `python scripts/verify_audit_chain.py` recomputes the chain for `TENANT_ID` and exits 1 at the first edited, removed or reordered row. It prints `events` and `head_hash`. The chain alone cannot show that the newest rows were removed, so store those two values outside the database and pass them to the next run with `--expect-events` and `--expect-head`.
- **Backups**: the application role cannot take one (row-level security hides other tenants from it). See [backup-restore.md](backup-restore.md) for the backup role, the restore drill and the storage reconciliation.
- **Audit retention**: old events leave through `scripts/archive_audit_log.py` (export to a file, verify, prune with a checkpoint), and the chain stays verifiable across the archives and the table. See [audit-retention.md](audit-retention.md). The application itself never deletes audit events.
- **Document retention and legal holds**: `scripts/expire_documents.py --older-than-days N` removes the documents of claims past the retention period (a dry run unless `--apply`), and nothing may delete, purge, expire or replace the documents of a held claim. Place holds with `scripts/legal_holds.py`, or name the claims in `LEGAL_HOLDS_FILE` and run `scripts/legal_holds.py import-file`. Run `alembic upgrade head` (revision `0008`) before starting a version that has the command, or it refuses every delete and replacement. See [retention-schedule.md](../governance/retention-schedule.md).
- **Document currency**: a superseded SOP or endorsement is retired, not deleted. `POST /api/documents/currency` sets the dates a document is in force; one that is not in force today is kept, listed and downloadable, and never retrieved. Run `alembic upgrade head` (revision `0006`) before starting a version that has it. See [document-currency.md](../governance/document-currency.md).
- **Embedding model record**: each document records the model that embedded it, and outside development the application refuses to start while documents recorded with another model than the configured one remain. `scripts/reembed_documents.py` reports them, and with `--apply` re-embeds them in place. `GET /api/status` shows the counts. Run `alembic upgrade head` (revision `0007`) before starting a version that has it. See [model-register.md](../governance/model-register.md).
- **Existing local state is not migrated.** Job rows expire after `JOB_RETENTION_DAYS` anyway; keep the old `audit.log.jsonl` as its own archived record.
- **Still per node, by design**: the chat and upload concurrency caps (`MAX_CONCURRENT_*`) protect one node's CPU and LLM slots; the reranker batch queue; the JWKS and model-list caches. The in-process ingestion queue is per node too, which is why production async ingestion requires SQS.
- **Tenants**: a deployment serves `TENANT_ID`, or every tenant listed in `TENANTS_FILE`. See [multi-tenant.md](multi-tenant.md).

## Purging a claim

Deleting a whole claim removes its documents (index, FTS rows and stored source versions) and its ingestion job rows. It is admin-only and is refused while any job for the claim is in flight.

```bash
.venv/bin/python scripts/purge_claim.py --claim-id '#2026-99382'        # dry run: prints document and job counts
.venv/bin/python scripts/purge_claim.py --claim-id '#2026-99382' --yes # deletes; exit 2 if a job is in flight
.venv/bin/python scripts/purge_claim.py --sweep-jobs                 # one JOB_RETENTION_DAYS sweep
.venv/bin/python scripts/purge_claim.py --claim-id '#2026-99382' --yes --compact # purge, then VACUUM + FTS optimize
.venv/bin/python scripts/purge_claim.py --compact                    # compact only
```

`--compact` is SQLite-only (on Postgres, run `VACUUM` yourself). Stop the API and workers first: `VACUUM` needs an exclusive lock and rewrites the whole database file.

Over HTTP: `DELETE /api/claims/{claim_id}` with an admin token returns `{"claim_id", "documents_deleted", "jobs_deleted"}`, or 409 while a job is in flight or the claim is under legal hold, and 400 for an invalid id. The command line exits 3 for a held claim. A source file that cannot be removed does not stop a purge: the answer and the audit event then carry `source_cleanup: failed`, the command line exits 1, and an operator removes the file. A document added while the purge runs is kept: the answer carries `changed: true`, the audit event says `partial`, and the command line exits 1. A hold placed while the purge runs stops it there: the caller gets 409 (exit code 3), and the audit event says `held` with the number already deleted. URL-encode the id (`/api/claims/%232026-99382`). Both write one `claim_purge` audit event with counts. The audit log itself is append-only and is never purged.

## Health

- `GET /health/live` only checks that the process is responding.
- `GET /health/ready` checks configured local dependencies and returns a safe not-ready response when they are unavailable.
- `X-Request-ID` is accepted or generated and returned on responses.

## Metrics and logs

`METRICS_ENABLED=true` (2026-12-04) serves Prometheus text exposition at `GET /metrics` (`backend/metrics.py`). It is off by default, and the route does not exist while it is off.

- **Access**: set `METRICS_TOKEN` (16 or more characters) and have the scraper send `Authorization: Bearer <token>`. Production refuses to start with metrics enabled and no token. The endpoint is not under `/api` and takes no user login, so keep it off the public listener (scrape the pod or node address, or block `/metrics` at the ingress) even with a token.
- **More than one worker process**: each process keeps its own counters, and a scrape reaches whichever process answers. Run one uvicorn process per container and scale with replicas, so each scrape target is one process.
- **No request data in labels**: labels are the HTTP method, the route template (`/api/jobs/{job_id}`, never the path sent), the status code, and names from a fixed list in code. There is no tenant, user, claim id, filename, question or answer in any metric. Requests that match no API route (the frontend's static files, 404s) share `route="unmatched"`.

| Metric | Type | Labels | What it shows |
|---|---|---|---|
| `claimsrag_http_requests_total` | counter | `method`, `route`, `status` | Request volume and error rate per endpoint. |
| `claimsrag_http_request_duration_seconds` | histogram | `method`, `route` | Time until the response started. For `/api/chat/stream` that is time to the first byte, not the whole stream. |
| `claimsrag_http_requests_in_flight` | gauge | | Requests being handled now. |
| `claimsrag_stage_duration_seconds` | histogram | `stage`, `outcome` | Time inside one pipeline step: `embed_query`, `retrieval` (one store search, which includes `rerank`), `rerank`, and one `llm_<stage>` or `llm_<stage>_stream` per model call (planner, synthesis, the checks). In the ingestion worker: `ingest_fetch` (the staged file from object storage), `ingest_parse`, `ingest_index` (chunking, embedding and the database write) and `ingest_delete`. `outcome` is `ok`, `error` or `cancelled` (the client went away mid-stream). |
| `claimsrag_audited_actions_total` | counter | `event`, `outcome` | Every audited action: chats, uploads, downloads, deletes, purges, and their denied or failed outcomes. |
| `claimsrag_answer_check_actions_total` | counter | `check`, `action` | Answers the guard or provenance check acted on, and answers flagged with conflicting evidence. |
| `claimsrag_request_rejections_total` | counter | `reason` | `rate_limit` (429), `principal_concurrency` (429), `capacity` (503), `claims_source_unavailable` (503). |
| `claimsrag_audit_write_failures_total` | counter | | Audit events that could not be written. Any increase needs attention: the action failed because it could not be audited. |
| `claimsrag_ingestion_worker_*` | gauge | | The ingestion worker's counters since the process started (async ingestion only). `claimsrag_ingestion_worker_poll_failures` counts polls that raised (queue or database unreachable); the worker keeps retrying, so alert when it keeps rising. |
| `claimsrag_reranker_*` | gauge | | Local rerank batcher: submitted requests, dispatched batches, overload rejections, batch failures. |
| `claimsrag_rate_limit_fallback_checks` | gauge | | Rate-limit checks answered by the per-node fallback because the database was unreachable (`STATE_STORE=postgres`). |
| `claimsrag_postgres_hnsw_exact_fallbacks` | gauge | | Searches in HNSW mode answered by the exact scan because the index scan came back short (see Vector search at scale). |
| `claimsrag_postgres_<state|vector_store>_pool_size`, `_pool_available`, `_requests_waiting` | gauge | | Connection pool use. `requests_waiting` above 0 for long means the pool is too small. |

**Alerts.** `deploy/monitoring/prometheus-alerts.yml` holds 14 alerting rules on these metrics (availability, audit and access integrity, dependencies, ingestion), each with a `runbook` annotation pointing into [incident-runbook.md](incident-runbook.md). Name the scrape job `claimsrag`, load the file with `rule_files:`, and tune the thresholds to your traffic. `promtool test rules deploy/monitoring/prometheus-alerts.test.yml` runs their unit tests; CI does that in the `alert-rules` job.

A first set of alerts: 5xx share of `claimsrag_http_requests_total`; p95 of `claimsrag_stage_duration_seconds{stage="llm_synthesis"}`; any rise in `claimsrag_audit_write_failures_total` or `claimsrag_rate_limit_fallback_checks`; `claimsrag_request_rejections_total{reason="capacity"}`; `requests_waiting` on either pool. The worker and reranker gauges are counters that reset on restart, so use `rate()`-style functions that tolerate resets.

`LOG_FORMAT=json` writes one JSON object per line (`ts` in UTC, `level`, `logger`, `message`, `exception` when there is one) and adds `request_id` to every line logged while a request is being handled, including lines from worker threads (plus `trace_id` and `span_id` when the request is traced). It also writes one `claimsrag.request` line per request with `method`, `route` (the template), `status` and `duration_ms`; health probes and metric scrapes log at DEBUG. The same `request_id` is in the `X-Request-ID` response header and in the audit event, so the three can be joined. Uvicorn's own access line is written after the request has ended and carries no id; start uvicorn with `--no-access-log` in JSON mode to avoid two lines per request. The default `LOG_FORMAT=text` is unchanged.

### Tracing

`TRACING_ENABLED=true` (2026-12-04) sends OpenTelemetry spans by OTLP over HTTP (`backend/tracing.py`). It is off by default; while it is off the OpenTelemetry SDK is not loaded.

- **Where spans go**: the standard OpenTelemetry variables, read by the SDK. `OTEL_EXPORTER_OTLP_ENDPOINT` is the collector (default `http://localhost:4318`), `OTEL_EXPORTER_OTLP_HEADERS` its credentials, `OTEL_SERVICE_NAME` the service name (default `claimsrag`). Point it at a collector you run; the app holds spans in a bounded queue and drops them if the collector is down, and a request never waits on the export.
- **Sampling**: every request is traced unless you set `OTEL_TRACES_SAMPLER=parentbased_traceidratio` with `OTEL_TRACES_SAMPLER_ARG=0.1` (10%).
- **What a trace looks like**: one server span per request, named by method and route template (`POST /api/chat`), with child spans for the same steps the stage histogram times: `embed_query`, `retrieval` (containing `rerank`) and one `llm_<stage>` or `llm_<stage>_stream` per model call. For a streamed answer the server span ends when the last byte is sent.
- **What a span carries**: `http.request.method`, `http.route`, `http.response.status_code`, `claimsrag.request_id`, `claimsrag.stage` and `claimsrag.outcome`. A failed step records the exception's type name. There is no tenant, user, claim id, filename, URL path or query string, question, document text, model output, exception message or stack trace on any span.
- **Joining with logs and audit**: `LOG_FORMAT=json` lines gain `trace_id` and `span_id` inside a traced request, and the server span's `claimsrag.request_id` is the id in the `X-Request-ID` header and the audit event.
- **Model server**: outgoing LLM calls carry a W3C `traceparent` header (ids only), so a model server that emits spans appears in the same trace.
- **Upstream traces**: a caller's `traceparent` is ignored unless `TRACING_TRUST_INCOMING=true`. Set it only when a gateway you control starts the trace; otherwise any caller could choose trace ids and force their requests to be sampled.
- **Ingestion** (2026-12-04): each queued message the worker handles is one `ingestion.job` span with `ingest_fetch`, `ingest_parse` and `ingest_index` (or `ingest_delete`) under it. The upload request leaves its `traceparent` on the message, so the request that returned 202 and the indexing that followed are one trace, on whichever replica did the work. The job span carries `claimsrag.job.action`, `claimsrag.outcome` (`indexed`, `deleted`, `rejected` for a retry, `dead_lettered`, `duplicate`, `malformed`) and `claimsrag.job.id`, the id `GET /api/jobs/{id}` takes. A message that arrived without a trace context (an S3 event) starts its own trace. Worker log lines inside a job carry its `trace_id`.
- **Not traced yet**: individual database or S3 calls, and the time a message waited in the queue.

FastAPI 0.165 and later ship their own OpenTelemetry integration. The app switches it off, because its request span records the raw URL path and query string (claim ids and filenames) and its log signal exports exception messages. `FASTAPI_OTEL_AUTO_CONFIGURE` therefore has no effect here. Do not add the `opentelemetry-instrumentation-fastapi` or `-asgi` packages either: they create their own request spans with the raw path.

## Backup, restore and incidents

- [backup-restore.md](backup-restore.md): what holds state, how to back it up, `scripts/restore_drill.py`, `scripts/reconcile_storage.py`, and the order to put a deployment back in.
- [incident-runbook.md](incident-runbook.md): severities, evidence to preserve first, and a section per alert.
- [audit-retention.md](audit-retention.md): archiving and expiring old audit events without breaking the chain.
- [retention-schedule.md](../governance/retention-schedule.md): what is kept where, the retention run for claim documents, and legal holds.
- [document-currency.md](../governance/document-currency.md): effective dates, retiring a superseded document, and what retrieval does with them.
- [model-register.md](../governance/model-register.md): each model's source, licence and pinned version (`EMBEDDING_MODEL_REVISION`, `RERANKER_MODEL_REVISION`), and how to replace or retire one.

## Runtime data

Keep `rag_store.db`, `stored_documents/`, `.env`, model caches, logs, and audit output outside version control. Configure explicit paths for service deployments. The SQLite stores run in WAL mode, so `rag_store.db-wal`/`-shm` and `jobs.db-wal`/`-shm` sit next to them; back them up together (or use `sqlite3 rag_store.db '.backup out.db'`). Back up the database and source documents together until object storage is enabled.

## Production boundary

The current SQLite/filesystem profile is a development and evaluation profile. A production deployment must complete the enterprise migration phases for Postgres/pgvector with tenant isolation, durable encrypted object storage, async ingestion, verified authentication, authorization, audit logging, rate limits, observability, backups, and retention/deletion controls.

`APP_ENV=production` enforces the first three of these at startup (2026-12-04): it refuses to start unless `VECTOR_STORE=postgres`, `OBJECT_STORAGE_PROVIDER=s3` and `STATE_STORE=postgres`, and unless `QUEUE_PROVIDER=sqs` when `INGESTION_MODE=async`. `PRODUCTION_ALLOW_LOCAL_STATE=true` lifts the rule for a single-node pilot and logs a warning at startup; never run replicas with it. `APP_ENV=staging` is not restricted. See Running more than one replica below.

Production also refuses `CLAIMS_SOURCE=demo`: the built-in claims are synthetic. Structured claim records come from a claims system (`CLAIMS_SOURCE=http` or `file`) or are left out (`none`, the production default, where every claim is document-only). See [claims-source.md](claims-source.md).

The production configuration is exercised end to end against emulators in CI (see Simulated production stack); it has not been run against real AWS services or a production identity provider.

The assistant remains a research aid. Coverage, fraud, payment, denial, referral, and reserve decisions remain human-owned or belong to an explicitly integrated external system.
