# ClaimsRAG — ICM Routing

## What do you want to do?

| Task | Go to | Load first |
|---|---|---|
| Understand the project | `README.md`, `IDENTITY.md`, `_config/principles.md` | `docs/superpowers/specs/2026-08-28-enterprise-foundation-design.md` |
| Verify before claiming done | `_config/verify.md`, shared `verify` skill | `ruff check backend tests`, `pytest`, affected `eval/` |
| Add or change behavior | `backend/`, `frontend/` | Approved spec and implementation plan |
| Change retrieval behavior | `backend/rag_engine.py`, `backend/agentic_router.py` | `eval/` and retrieval tests |
| Change LLM / inference behavior | `backend/llm_client.py`, `backend/agentic_router.py` | `tests/test_llm_client.py`, `tests/test_llm_stream.py`, `tests/test_agentic_router_llm.py` |
| Change streaming, context caps, or prompt-injection delimiting | `backend/agentic_router.py` (`_assemble_context`, `_online_pipeline`, `run_query_stream`), `backend/app.py` (`/api/chat/stream`) | `tests/test_router_context.py`, `tests/test_prompt_injection.py`, `tests/test_router_stream.py`, `tests/test_api_chat_stream.py`, `tests/test_api_ttf.py` |
| Change API contracts | `backend/app.py` | Contract tests and foundation spec |
| Change the answer guard (withheld outcomes / contacts) | `backend/answer_guard.py`, `backend/api.py` (`guard_result`) | `docs/adversarial-evaluation.md` fix 1, `tests/test_answer_guard.py`, `tests/test_api_answer_guard.py`, `eval/golden_guard_check.py` |
| Change the conflict check (`conflicting_evidence`) | `backend/conflict_check.py`, `backend/contracts.py`, `backend/api.py` (`conflict_result`) | `docs/adversarial-evaluation.md` fix 2, `tests/test_conflict_check.py`, `tests/test_api_conflict_check.py` |
| Change prompt-injection defenses | `backend/prompt_defense.py`, `backend/agentic_router.py` (`_assemble_context`) | `docs/adversarial-evaluation.md` fix 3, `eval/prompt_defense_ab.json`; re-run the held-out set, not only the known one |
| Run or extend the adversarial suite | `eval/adversarial/`, `eval/run_adversarial_eval.py` | `docs/agent-work/adversarial-eval/SPEC.md` (case contract), `docs/adversarial-evaluation.md` |
| Change a control the governance map cites (guards, RBAC, audit, retention, model defaults) | the cited file | `docs/governance/naic-ai-bulletin-map.md` and `tests/test_governance_map.py` (update the map in the same change) |
| Change shared state (job records, shared rate limit, audit chain) | `backend/pg_state.py`, `alembic/versions/0004_shared_state.py`, `app_factory.py` (`_build_state_pool`) | `docs/operations/local-and-production.md` (Running more than one replica), `tests/test_pg_state.py`; needs `POSTGRES_DSN` to run |
| Serve several tenants, or add a component that holds tenant data | `backend/tenant_registry.py`, `backend/tenant_pool.py`, `backend/queue.py`, `backend/ingestion_worker.py` (`TenantIngestionWorker`), `app_factory.py` (`build_dependencies`, `_tenant_scope`), `backend/api.py` (`scope_of`) | `docs/operations/multi-tenant.md`, `tests/test_multi_tenant.py`, `tests/test_fair_ingestion.py` |
| Change a model, its pinned version, or how models are loaded | `Dockerfile` (the two `*_MODEL_REVISION` values), `scripts/precache_models.py`, `backend/rag_engine.py` (`EmbeddingEngine`, `RerankingEngine`), `config.py` | `docs/governance/model-register.md` (update the entry and re-read the model card), `tests/test_model_register.py`, the evaluations |
| Change how a document's embedding model is recorded, checked at startup or re-embedded | `backend/rag_engine.py` (`embedding_model_id`, `reembed_document`), `backend/postgres_store.py` (the same four methods), `backend/embedding_model_check.py`, `scripts/reembed_documents.py`, `alembic/versions/0007_embedding_model.py` | `docs/governance/model-register.md` ("Changing the embedding model"), `tests/test_embedding_model.py` (runs every store case against SQLite and both Postgres vector modes) |
| Change when a document is in force, or how retrieval filters by date | `backend/rag_engine.py` (`currency_status`, `document_row`, `SQLiteVectorStore.search_similarity`), `backend/postgres_store.py` (every query in `search_similarity`), `backend/api.py` (`/api/documents/currency`), `alembic/versions/0006_document_currency.py` | `docs/governance/document-currency.md`, `tests/test_document_currency.py` (run it with and without `POSTGRES_DSN`), `scripts/measure_hnsw_recall.py --retire-share` |
| Change legal holds, or how claim documents expire | `backend/legal_hold.py`, `backend/hold_records.py`, `scripts/legal_holds.py`, `alembic/versions/0008_legal_holds.py`, `scripts/expire_documents.py`, `backend/claim_purge.py`, `backend/api.py` (the 409s), `app_factory.py` (`guard_store`) | `docs/governance/retention-schedule.md`, `tests/test_legal_hold.py`, `tests/test_hold_records.py` (run it with and without `POSTGRES_DSN`), `tests/test_expire_documents.py` |
| Archive or expire audit events, or change how the chain is verified | `backend/audit_archive.py`, `scripts/archive_audit_log.py`, `scripts/verify_audit_chain.py`, `backend/pg_state.py` (`chain_start`), `alembic/versions/0005_audit_checkpoints.py` | `docs/operations/audit-retention.md`, `tests/test_audit_archive.py` (needs `POSTGRES_DSN`) |
| Add or change a metric, a timed or traced pipeline step, a span attribute, or log format | `backend/metrics.py`, `backend/tracing.py`, `backend/logging_setup.py`, `backend/api.py` (`request_id_middleware`, `_audit`, `/metrics`), `backend/ingestion_worker.py` (`instrument`, `process_message`) | `docs/operations/local-and-production.md` (Metrics and logs), `docs/architecture.md` (Metrics contract, Tracing contract), `tests/test_metrics.py`, `tests/test_tracing.py`, `tests/test_worker_tracing.py` |
| Change auth, RBAC, or rate limits | `backend/authn.py`, `backend/rbac.py`, `backend/rate_limit.py` | `SECURITY.md`, `tests/test_authn.py`, `tests/test_api_auth.py`, `tests/test_rbac.py`, `tests/test_api_rbac.py`, `tests/test_rate_limit.py`, `tests/test_api_limits.py` |
| Run or change the simulated production stack, or wire an identity provider | `deploy/stack/` (`docker-compose.yml`, `e2e.py`, `llm_stub.py`, `claims_stub.py`, `init_aws.py`, `init_db.sql`, `keycloak/claimsrag-realm.json`), `.github/workflows/image.yml` | `docs/operations/local-and-production.md` (Simulated production stack, Identity provider setup, Database role), `tests/test_deploy_stack.py` |
| Change where claim records or adjuster assignments come from, or integrate a claims system | `backend/claims_source.py`, `backend/rbac.py` (`ClaimAccessPolicy`), `config.py` (`CLAIMS_*`, `CLAIM_ACL_SOURCE`), `deploy/stack/claims_stub.py` | `docs/operations/claims-source.md`, `docs/architecture.md` (Claims source contract), `tests/test_claims_source.py` |
| Back up, restore or reconcile state; change an alert; respond to an incident | `scripts/restore_drill.py`, `scripts/reconcile_storage.py`, `scripts/collect_source_garbage.py`, `deploy/monitoring/prometheus-alerts.yml` | `docs/operations/backup-restore.md`, `docs/operations/incident-runbook.md`, `tests/test_restore_drill.py` (needs `POSTGRES_DSN`), `tests/test_reconcile_storage.py`, `tests/test_monitoring_rules.py` |
| Change how a release image is built, published, signed or verified | `.github/workflows/release-image.yml`, `.github/workflows/image.yml` (SBOM and rehearsal steps), `scripts/publish_image.sh`, `scripts/release_image_gate.py` | `docs/release-checklist.md` (The container image), `docs/operations/verify-release-image.md`, `tests/test_release_image.py` |
| Deploy on Kubernetes, or change the manifests | `deploy/k8s/base/`, `deploy/k8s/overlays/kind/`, `.github/workflows/image.yml` (kind step) | `docs/operations/kubernetes.md`, `tests/test_deploy_k8s.py` |
| Run unit tests | `tests/` | `README.md` |
| Change the Postgres vector leg or HNSW mode | `backend/postgres_store.py` (`_vector_leg_exact`, `_vector_leg_hnsw`) | `docs/operations/local-and-production.md` (Vector search at scale), `scripts/measure_hnsw_recall.py`, `eval/hnsw-recall-2026-12-04.json`, `tests/test_postgres_store.py` |
| Run retrieval parity | `eval/parity_runner.py` | `docs/enterprise-migration.md` |
| Run the golden evaluation, choose its judge, or compare two runs | `eval/run_eval.py`, `eval/judge_config.py`, `eval/eval_stats.py`, `eval/compare_runs.py` | `docs/operations/evaluation-runs.md`, `tests/test_eval_rigor.py` (no model needed) |
| Check an eval run for drift, or accept a new baseline | `eval/drift_monitor.py`, `eval/drift_baselines.json` | `docs/operations/drift-monitoring.md` |
| Run foundation gates | `scripts/run_foundation_gates.py` | `stages/verify/CONTEXT.md` |
| Check tests + gate, eval numbers, domain coverage, status (one screen each) | `.venv/bin/python scripts/crag.py check\|evals\|coverage\|status` | `docs/roadmap-focus.md` |
| Run or extend the read-only MCP stdio server | `backend/mcp_server.py`, `backend/mcp_service.py` | `docs/mcp.md`, `tests/test_mcp_server.py` |
| Pick the next feature | `docs/roadmap-focus.md` (P1 → P6) | `scripts/crag.py coverage` |
| Run / check CI | `.github/workflows/tests.yml` | `docs/operations/local-and-production.md` |
| Build or run the Docker image | `Dockerfile`, `docker-compose.yml` | `docs/operations/local-and-production.md` (Docker section) |
| Run or extend the retrieval load test | `scripts/run_retrieval_load_test.py`, `scripts/seed_retrieval_load_corpus.py`, `scripts/locustfile_retrieval.py` | `docs/superpowers/specs/2026-09-02-phase6-load-test-design.md`, `docs/enterprise-migration.md` Phase 6.1 status (batching implemented, authoritative Postgres/HTTP A/B still open) |
| Tune reranker candidate pool / model | `config.py` (`rerank_candidate_pool`, `reranker_model`) | `docs/enterprise-migration.md` Phase 6.1 follow-up — read before changing the pool default again: a quick golden-query check already missed a real regression once; always verify with the full `eval/run_eval.py` suite, not a spot check |
| Read prior context: completed phases, past failures, session history | `docs/build-history.md` | Read before repeating an approach — it holds the Debugging History that `CLAUDE.md` used to carry |
| Record a new lesson | `stages/learn/CONTEXT.md` | `docs/superpowers/specs/2026-08-28-enterprise-foundation-design.md` |

## Session start

1. Read `IDENTITY.md`.
2. Read the approved design and relevant implementation plan.
3. Read `CLAUDE.md` and repository security guidance before changing code.
4. Identify the affected contract, tests, evaluation fixtures, and documentation.
5. Write a failing test before implementation.

## ICM stages

- `stages/sense/CONTEXT.md`: inspect current evidence and detect drift.
- `stages/propose/CONTEXT.md`: create a bounded, reviewable work order.
- `stages/act/CONTEXT.md`: implement only approved work.
- `stages/verify/CONTEXT.md`: run the authoritative checks.
- `stages/learn/CONTEXT.md`: preserve lessons and promote proven controls.

The approved spec is the source of truth. If a request conflicts with it, stop and update the design before coding.
