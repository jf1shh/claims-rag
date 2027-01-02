# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.2.1](https://github.com/jf1shh/claims-rag/compare/v2.2.0...v2.2.1) (2027-01-02)


### Bug Fixes

* harden conflict checks, provenance guards, and eval tooling ([#133](https://github.com/jf1shh/claims-rag/issues/133)) ([88356f7](https://github.com/jf1shh/claims-rag/commit/88356f79ab9c2a3c89f5fe6a04433ee2fd920b54))


### Documentation

* add principles and verification contract under _config ([bf45b83](https://github.com/jf1shh/claims-rag/commit/bf45b835318c0e7c70b77975fd09150a384385bc))
* describe past employer generically ([#132](https://github.com/jf1shh/claims-rag/issues/132)) ([c8cc018](https://github.com/jf1shh/claims-rag/commit/c8cc018ae4c345a6581a2fd001d4c99a9cc0b6f5))
* record PR [#136](https://github.com/jf1shh/claims-rag/issues/136) merge, green Postgres CI, and 0 CodeQL alerts on main ([1cb8322](https://github.com/jf1shh/claims-rag/commit/1cb8322244619ae1fffd09fe77c62b7333ff17df))

## [2.2.0] - 2026-12-16

### Added
- Display both limits when the claim file and standard policy form disagree (e.g., comparing receipts against both the file limit and standard form limit so the adjuster can verify which endorsement applies).
- `./run mcp setup` command to connect a desktop assistant to the read-only MCP server (12 read-only tools with per-claim access checks).
- Fast-feedback development shortcuts (`./run focus`, `./run progress`, `./run score`) and UTF-8 support in the Windows launchers.

### Changed
- Subrogation checklist explains why no recovery or deductible reimbursement was calculated when the file gives no reason to pursue another party.
- Labor rate answers identify the requested type of work, and rental upgrade answers include the requirement that repairs be underway.
- Scheduled evaluation keeps its model cache on the runner.

### Fixed
- Kept Plan A's `$500` comprehensive deductible in its own spreadsheet column so the `$75` towing limit no longer appears as the deductible in the test case.
- Allowed the assistant to read farther into a long passage when another passage is short, fixing a missed exclusion for engine damage from water.

### Security & Evaluation
- Synthetic 34-question evaluation (Qwen3-Coder-30B answers, Gemma-4-26B judge): 92.2% search precision, 95.6% search recall, 88.2% reference facts covered, and 81.3% support from retrieved evidence across 33 scored responses.
- Adversarial checks: 0 of 16 known attacks succeeded (down from 1 in October); 4 of 12 previously held-out attacks introduced invented identifiers into answers (up from 3 in October); all 15 conflict and control cases passed.

## [2.1.0] - 2026-12-04

### Added
- Multi-replica shared state in Postgres (`STATE_STORE=postgres`) for job records, rate limiter, and append-only hash-chained per-tenant audit log (`scripts/verify_audit_chain.py`), with Alembic migrations `0004` through `0007`.
- Prometheus metrics on `/metrics`, JSON request logs, and OpenTelemetry tracing across requests and the ingestion worker using fixed-list labels and span attributes (no tenant, claim id, filename, question, or answer text).
- External claims system connector (`CLAIMS_SOURCE` set to `http`, `file`, `demo`, or `none`) with input validation and fail-closed `503` responses when unreachable.
- Compliance and records tooling: database backup/restore drill (`scripts/restore_drill.py`), storage reconciliation (`scripts/reconcile_storage.py`), Prometheus alert rules with unit tests, incident runbook, verified audit log archive/expiry with checkpoints, legal holds and document retention enforcement, model register with change and retirement procedures, document currency for superseded SOPs/endorsements, and per-document embedding model tracking (`scripts/reembed_documents.py`).
- End-to-end CI verification of the production container image on Compose (Postgres/pgvector, moto S3+KMS/SQS, Keycloak OIDC, two replicas) and Kubernetes manifests on a `kind` cluster (non-root, read-only root filesystem, network policy, autoscaler, disruption budget).
- Two-stage evaluation harness splitting answer generation and judging, with 95% intervals in `eval/compare_runs.py`.

### Changed
- Production mode no longer serves synthetic demo claims and requires `CLAIMS_SOURCE=http` or `file`.
- Application refuses to start on a corpus mixed across embedding models (`--stamp-unrecorded` helper stamps existing documents).
- Split `requirements.txt` (runtime-only packages in the container image) from `requirements-dev.txt` (development, CI, and evaluation tools including `openai`).
- Routine dependency updates via Dependabot (FastAPI 0.165.0 with built-in telemetry disabled, Starlette 1.10.0, SQLAlchemy 2.1.9, pandas 3.1.2, boto3 1.44.16, reportlab 5.1.2).

### Fixed
- Fixed HNSW search mode on multi-tenant tables (recall raised from 0.34 to >=0.9 against exact scan, enforced in CI).
- Ingestion worker now survives failed queue polls without shutting down.

### Security
- OIDC discovery verifies the issuer before trusting any signing key.

## [2.0.0] - 2026-12-04

### Changed
- **Breaking**: License changed from MIT to AGPL-3.0 (2026-10-17; copies taken under MIT keep MIT terms).
- **Breaking**: Document API identifies documents by `(claim_id, filename)`; content, download, and delete endpoints take `claim_id` (requests without it see only global documents).
- **Breaking**: `APP_ENV=production` refuses to start on SQLite or local file storage; requires `VECTOR_STORE=postgres`, `OBJECT_STORAGE_PROVIDER=s3`, and `QUEUE_PROVIDER=sqs` when `INGESTION_MODE=async` (`PRODUCTION_ALLOW_LOCAL_STATE=true` overrides for single-node deployments).

### Added
- Enterprise platform: Postgres + pgvector store with tenant row-level security and opt-in HNSW search, S3-compatible document storage with presigned downloads, async ingestion queue/worker/retries/DLQ/idempotency, OIDC and service-account authentication, RBAC, claim-level access lists, audit log, per-principal rate limits, streamed chat, provider-neutral LLM/reranker clients, and fail-closed Docker image.
- Claims workflows: computed, cited tools (labor rate check, OEM rider check, total-loss check and explainer, deductible, supplement review, subrogation triage, coverage verification, SIU indicator checklist) plus live figure verification against computed values.
- Answer quality and evaluation: answer guard, conflict check, provenance check, answerability gate, named-document pinning, claim rerank candidates, optional OCR fallback for scanned PDFs, expanded 34-query golden set with 19-row hard group, adversarial suite, weekly drift monitor, and NAIC AI bulletin governance map.

### Fixed
- Fixed FTS5 keyword search leg (previously matched nothing for 33 of 34 golden queries).

### Security
- Upgraded `pypdf` from 6.21.1 to 6.21.4 (ten denial-of-service fixes in PDF parsing on the upload path).
- Enabled failing the build on any dependency vulnerability with a published fix and weekly Dependabot updates.
- Closed all findings from the 2026-10-19 and 2026-10-20 security reviews; refused requests to approve, deny, pay, settle, or decide coverage on every path.

[2.2.0]: https://github.com/jf1shh/claims-rag/compare/v2.1.0...v2.2.0
[2.1.0]: https://github.com/jf1shh/claims-rag/compare/v2.0.0...v2.1.0
[2.0.0]: https://github.com/jf1shh/claims-rag/releases/tag/v2.0.0
