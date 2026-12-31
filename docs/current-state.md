# ClaimsRAG — Current State and Roadmap

> Moved out of `CLAUDE.md` on 2026-10-02. This is the living status record: **read it at session start and update it at session end** (Current State, What's Next, phase notes).

## ClaimsRAG v2.2.0 and follow-up work

The [standing rule for claims language](../CLAUDE.md#standing-rule-for-claims-language) applies to every change. The follow-up compares hourly rates with sample guidelines. The formulas and existing machine-readable status keys stay compatible. Newly generated examples use the revised wording. Older indexed PDFs retain their original text. Use a fresh demo store to see new source wording.

### December 30, 2026: legal holds are checked under a lock

Made on branch `fix/legal-holds-lock`. This closes the gap the bug audit below left open. Design: [the legal holds design](superpowers/specs/2026-12-30-legal-holds-lock-design.md).

- Holds can be recorded in the database with `scripts/legal_holds.py` (Alembic `0008` on Postgres, a `.holds.db` file beside a SQLite store). A hold is accepted when the command exits 0.
- Every delete, replacement, purge, retention run, source collection, audit prune and `pg_migrate.py` run takes the holds lock from its last check through its commit, so an accepted hold is seen. Protection is per document: a purge stops at the first held one, and documents it had already deleted stay deleted. Source collection and audit prune stop only for a hold on everything.
- `LEGAL_HOLDS_FILE` keeps working. A hold that is only in the file keeps the small gap until `import-file` records it.
- Upgrade: `alembic upgrade head`, start the new version everywhere, then `import-file` once for each tenant and check `list`. Until the migration runs, deletes and replacements are refused.
- The command is now copied into the container image. It was missing until the last check of this work.

### December 30, 2026: bug audit across the application

An audit of the backend, page, scripts and evaluation tools, made on branch `fix/deep-bug-audit`.

- Deletes and holds: replacing or deleting a document re-reads the holds file inside the write transaction, up to the commit, so a hold that arrives late still stops it. A delete removes the source file of the version it deleted. A purge keeps documents and job rows added while it runs and reports `changed`; a hold that stops it part way is reported as `held`, with the count already deleted. A delete or replacement is refused while the holds file cannot be read. `pg_migrate.py` checks holds when it replaces a Postgres document and again before it commits, using the tenant's own holds file with `TENANTS_FILE`.
- Reading files: Word forms, nested tables and merged cells keep their text, UTF-16 text files read correctly, and Excel sheets are stored as `cell | cell` rows without rounding policy numbers. A document's text is rebuilt without dropping repeated rows.
- Jobs: a queued delete removes the version that was there when it was requested; a newer upload stays and the job fails as not found. Asking to delete the newer version starts its own job. A delete whose job was reported as not queued does not run later. A failed enqueue marks the job failed.
- Answers: a partial answer goes through the same checks as a full one, and a stream that ends early is an error. Claim calculations ask for an unclear amount or a missing fact.
- Page: several files can be picked at once for guidelines and claims, an answer stays with the claim it was asked about, and a cut-off answer says so.
- Operations: `check_flake.py`, `compare_runs.py`, `drift_monitor.py`, `verify_audit_chain.py` and `restore_drill.py` no longer pass on missing or unreadable results.
- Checked: `ruff check .`, `pytest tests/ -q` 2,679 passed (210 skipped, 1 xfailed), foundation gates (0 blocking), parity runner (1.0), adversarial fixture validation, a browser check on scratch data, and three review passes by Codex. The fixes made after the third pass were tested but not reviewed again.
- Red-team review of PR #137, three rounds: the confirmed findings were fixed, with tests, apart from the ones that need a design change. The ones left are listed under What's Next.
- Real Postgres: CI's `postgres` job on PR #137 passed 2,847 tests (1 skipped, 1 xfailed) before the red-team fixes.
- Not run: a golden evaluation with a live model.
- After deploying: re-upload Word and Excel files that were indexed earlier to get the corrected text.

### December 26, 2026: Fair per-tenant ingestion queue scheduling

Added round-robin tenant scheduling and optional per-tenant SQS queues to multi-tenant ingestion (`TENANTS_FILE`), strictly CPU-only:

- **Shared queue fairness**: `Queue.dequeue_batch` (`InProcessQueue` and `SQSQueue`, capped at `WORKER_FAIR_BATCH_SIZE` 1 to 10, default 10) pulls a bounded batch and `TenantIngestionWorker` interleaves tenants round-robin with persistent turn order across batches. `_BatchVisibilityKeeper` keeps waiting messages invisible with per-message locks and monotonic deadlines, stops cleanly on shutdown or exception, and `SQSQueue._parse` safely turns corrupt or deeply nested JSON into `MALFORMED` messages instead of aborting the batch.
- **Dedicated per-tenant queues**: tenants can set optional `sqs_queue_url` and `sqs_dlq_url` in `TENANTS_FILE` (requires `QUEUE_PROVIDER=sqs`; rejects duplicates, `SQS_QUEUE_URL` overlap, and any DLQ overlapping an active primary queue). `TenantIngestionWorker` polls multiple queues non-blocking, isolates per-queue errors, and dead-letters any message naming a tenant not owned by its queue.
- **Checked**: `tests/test_fair_ingestion.py` (24 tests including moto SQS, poison JSON, visibility keeper, mid-batch stop/interrupt, dedicated-queue isolation, and queue deduplication), `ruff check .`, `pytest tests/ -q` **2,293 passed** (197 skipped, 1 xfailed), foundation gates (0 blocking), parity runner (1.0), cross-family deep bug audit (Codex `medium` + Claude `sonnet`), and all 9 GitHub CI checks on [PR #136](https://github.com/jf1shh/claims-rag/pull/136) (merged as `0d0aae7`, including `tests/postgres` and two-tenant Compose E2E).
- **Not checked yet**: a live AWS SQS account.

### December 26, 2026: CodeQL alert cleanup

Resolved all 82 open CodeQL findings raised after commit `19b7510` enabled the CodeQL workflow (3 high security, 3 error, 13 warning, 63 note), working CPU-only with no GPU or local LLM:

- **Security and reliability**: replaced polynomial-backtracking regexes in `deploy/stack/llm_stub.py` with linear-time `str.find` parsing, parsed `--certificate-oidc-issuer` explicitly in `tests/test_release_image.py`, separated OS branches in `backend/file_lock.py`, closed open file handles in `scripts/tasks.py`, `scripts/locustfile_retrieval.py`, and `scripts/rebuild_golden_source_docs.py`, and broke the import cycle in `backend/ingestion_worker.py` by removing its unused `VectorStore` import.
- **Code quality and tests**: removed self-import (`backend/rag_engine.py`), dead global (`backend/provenance_check.py`), redundant local imports (`backend/api.py`, `tests/test_deploy_stack.py`), explicit `__all__` in `backend/app.py`, consistent returns, parenthesized multi-line list strings, explanatory comments on empty `except` blocks, and test cleanups (`tests/test_file_lock.py` and `llm_stub` linear-time regression tests added).
- **Checked**: `ruff check .` clean, `pytest tests/ -q` **2,269 passed** (197 skipped, 1 xfailed, offline CPU-only), foundation gates passed (0 blocking), cross-family reviewed and approved (Claude `sonnet` + Codex `medium`), and all 9 GitHub CI checks on [PR #136](https://github.com/jf1shh/claims-rag/pull/136) (merged as `0d0aae7`), confirming **0 open CodeQL alerts on `main`** and green `tests/postgres`.

### December 23, 2026: several tenants in one deployment

One deployment can now serve several tenants. `TENANTS_FILE` lists them, and the tenant of a
request comes from the verified identity. Each tenant has its own stores, claims source, holds,
assignments, audit chain, job records and limits. Deployments without the file behave as before.
The Compose stack in CI runs with two tenants; the kind cluster keeps the default mode. See
[multi-tenant.md](operations/multi-tenant.md) for the format and limits.

Not done: a separate KMS key per tenant, and a run against a real AWS account or identity provider. (Fair per-tenant ingestion scheduling and optional per-tenant SQS queues were added on December 26, 2026.)

### December 23, 2026: signed release images

Publishing a GitHub release now also publishes its container image to `ghcr.io/jf1shh/claims-rag`, signed, with a signed SBOM ([workflow](../.github/workflows/release-image.yml), [customer guide](operations/verify-release-image.md)). The published image is the one the full image workflow tested on that tag. Signing is keyless through Sigstore, so no key is stored.

- **Checked**: every pull request rehearses the push, signature, SBOM attestation and verification against a registry on the runner, plus `tests/test_release_image.py`.
- **Not proven yet**: signing in to ghcr.io and keyless signing. Only a real release can run them. If either fails, no version tag is published.
- **Owner's step**: set `RELEASE_IMAGE_VISIBILITY=public`, or the workflow stops before building. A public repository cannot publish a private image, because signed-in GitHub users can download its Actions artifacts ([steps](release-checklist.md#the-container-image)).
- **Release required**: the workflow publishes only for a tag with a published, non-draft GitHub release.
- **Limit**: the workflow refuses to overwrite a version, but the registry does not lock tags. Deploy by digest.
- **Not included**: arm64 images, an admission policy for clusters.

### December 21, 2026

The answer checks now compare equivalent units and threshold wording and flag planted reference
labels in tables, footnotes and quotations. Offline tests cover the three held-out excerpts.
The evaluation harness now supports `EVAL_JUDGE_DISABLE_THINKING=1` for Gemma judges, supplies
computed audit sections to the judge for audit rows (future audit faithfulness scores are not
directly comparable to pre-December 21 runs), and reconciles the Jenkins repaint/PDR and Chen
theft golden references against their synthetic sources.
The next live evaluation should measure false warnings and missed labels against the December baseline.

### December 16, 2026

[Release PR #128](https://github.com/jf1shh/claims-rag/pull/128) passed both GitHub workflows on commit `7d2c276`. The next review should address false conflict warnings and planted identifiers in the [document tests](adversarial-evaluation.md). Follow the [documentation checklist](release-checklist.md#documentation-for-every-release) for every release.

The [fresh 34-question run after the hydrolock fix](../eval/results-2026-12-16-v2.2.0.compare.md) scored 0.882 reference coverage, 0.813 faithfulness on 33 answers, and hybrid precision/recall of 0.922/0.956. This supersedes the earlier pre-fix run for release reporting. Next, review the Jenkins repaint and Chen theft references against their sources and the audit evidence available to the judge.

## 2026-12-16 — Answer reliability review

The [December review](answer-review-2026-12-16.md) covers the 14 lowest or unscored cases under the stated thresholds. Both live chat routes now use bounded source lookups for supported policy questions and a computed summary for no-indicator subrogation triage. Existing Excel indexes need no migration. The Chen custom-equipment reference now distinguishes the claim limit from the standard form. Historical evaluation artifacts remain unchanged.

The [separate-judge rerun](../eval/results-2026-12-16.compare.md) scored 0.890 reference coverage on the revised set and 0.885 with the original references. Faithfulness was 0.793 on 32 scored answers. Neither paired change was statistically detectable. The [hydrolock rerun](../eval/results-2026-12-16-hydrolock.compare.md) recovered the missed exclusion. Next, reconcile the Jenkins estimate with the case study before revising its reference.

For iterative work, use [fast feedback](operations/fast-feedback.md). The local failure and timing history informs test selection. The independent benchmark and full checks remain separate.

## 2026-12-08: Drift monitor cache resilience fix

The scheduled weekly `drift-monitor` run (`47934503710`, 2026-12-07) failed in `Seed corpus` with `LocalEntryNotFoundError` because the runner host's `~/.cache/huggingface` symlink pointed to an automounted NAS share that had failed at boot, and `backend/rag_engine.py` forces `HF_HUB_OFFLINE=1` on import.

- **Fix**: `.github/workflows/drift-monitor.yml` now pins `HF_HOME` to a runner-local cache directory (`${{ github.workspace }}/../hf-cache`) and runs `scripts/precache_models.py` before `ingest_all.py` (leaving `EMBEDDING_MODEL_REVISION` unset so the baseline model ID `all-MiniLM-L6-v2` still matches `eval/probe-2026-10-21.json`).
- **Checked**: `tests/test_drift_monitor.py` (added workflow cache-order check), `./run check`, and local `scripts/precache_models.py` + offline model load verification.

## 2026-12-07: Local-first read-only MCP server (`./run mcp`)

ClaimsRAG now ships a local, read-only Model Context Protocol (MCP) server over stdio (`backend/mcp_server.py`, `backend/mcp_service.py`, `docs/mcp.md`) with zero new runtime dependencies.

- **Tools, resources, prompts**: exposes 12 read-only tools (`claimsrag_status`, `claimsrag_list_claims`, `claimsrag_list_documents`, `claimsrag_read_document`, `claimsrag_search`, `claimsrag_ask`, `claimsrag_run_claim_audit`, and direct `claims_tools` calculators), `claimsrag://*` resources and templates, and 5 advisory workflow prompts.
- **Security and guardrails**: restricts MCP sessions to `adjuster` (default) or `siu` roles, requires `MCP_SUBJECT` outside `development`/`test`, enforces claim ACLs before metadata lookups, respects document currency (`as_of`), runs the same `answer_guard` / `provenance_check` / `conflict_check` / `figure_check` / `structured_projection` pipeline as `/api/chat`, and logs metadata-only audit events (`channel: "mcp"`).
- **CLI integration**: `./run mcp` launches the stdio server without stdout banners; `./run mcp setup [--client ...]` prints copy-paste configs for Claude Desktop, Claude Code, Cursor, VS Code, and Antigravity.
- **Deferred (out of scope)**: HTTP/Streamable-HTTP MCP transport and write/upload/delete/currency-mutation MCP tools.
- **Checked**: `tests/test_mcp_server.py` (20 tests covering tools, protocol framing, ACLs, currency filtering, guardrails, calculators, resources/prompts, production guards, and real stdio subprocess E2E under `HF_HUB_OFFLINE=1`) plus `./run check`.

## 2026-12-05: First golden eval with a separate judge; pypdf 7, openai 3 and the Windows wrapper fix merged

The first two-stage run with a judge that did not write the answers. It sets the new baseline; the self-graded October numbers are not comparable to it.

- **Setup**: `origin/main` 7b72d97 on the maintainer's CachyOS desktop (RX 9070 XT, 16 GB), the live 48-document corpus, the 34 golden questions. Generator `Qwen3-Coder-30B-A3B-Instruct-GGUF`, judge `gemma-4-26B-A4B-it-ultra-uncensored-heretic-i1-GGUF` with its thinking turned off, both on Lemonade at `--ctx-size 32768`, one model loaded at a time.
- **Scores** (95% intervals): correctness **0.871** (0.804 to 0.929), faithfulness **0.770** (0.699 to 0.834, 33/34 scored), hybrid+rerank precision/recall **0.922 / 0.956**, naive 0.819 / 0.871. Files: `eval/answers-2026-12-05.json`, `eval/results-2026-12-05.json`.
- **PR 97 (openai 2.46 to 3.61, dev only, the judge's client)**: the same answers judged again with openai 3. `compare_runs.py` finds no detectable change on any metric (`eval/results-2026-12-05-openai3.json`, `.compare.md`); the three questions that moved are the judge scoring identical answers differently. Merged.
- **PR 86 (pypdf 6.21.4 to 7.2.0)**: text extracted from all 94 PDFs in `stored_documents/` and `sample_guidelines/` has the same words under both versions; 7.2.0 drops blank lines and a trailing newline. pypdf runs only at ingestion, so nothing already indexed changes. Merged.
- **PR 116**: `run.ps1` and `run.bat` set `PYTHONUTF8=1`; the docs give the PowerShell execution-policy bypass. Merged.
- **The Legion cannot run this eval.** Its GPU has 0.5 GB of dedicated memory: the 13 to 18 GB models do not load, and smaller ones exceed the 90 s per-question chat limit. Run it on the desktop.
- **Not changed**: `eval/ragas_lm_studio.py` still sends no thinking switch, so `./run eval` with the Gemma judge as is fails most judgings (see [evaluation-runs.md](operations/evaluation-runs.md#naming-the-judge)). This run used a wrapper that adds it.


The steps the maintainer typed by hand are now one command each, from any shell (fish, bash, PowerShell, cmd): `./run` on Linux, `run.ps1` / `run.bat` on Windows, all calling `scripts/tasks.py` (standard library only).

- **`./run check`**: ruff, foundation gates, the test suite and the parity self-check, with model downloads off as in CI, and a pass/fail table at the end. `--quick` is ruff and tests to the first failure; `--postgres` adds CI's postgres job (suite, parity against SQLite, the three HNSW recall runs) in a throwaway pgvector container on port 55432; `--empty-model-cache` points `HF_HOME` at an empty folder.
- **`./run eval`**: preflight (a model loaded in Lemonade, the judge configured, the app up, started and stopped for stage 1 if it was not), then both stages with `--require-separate-judge`, never overwriting an earlier answers or results file. Judge settings come from the gitignored `.eval.env` (template `.eval.env.example`). Exits 1 when a metric got no score at all. `--compare FILE` runs `compare_runs.py`; `--judge-only ANSWERS` re-judges.
- **`./run release vX.Y.Z`**: releases the exact commit at `origin/main` after checking that neither the tag nor the release exists and that every CI check run on it is green; notes from `docs/releases/vX.Y.Z.md` (v2.0.0 and v2.1.0 copied there from the published releases). `--dry-run` publishes nothing.
- **Checked**: `tests/test_tasks.py`. `./run release` against GitHub (refused v2.1.0, dry run for v2.2.0 found 4 green check runs on `cad787b`); `./run check` in the sandbox (all green but the known `test_ingestion_load.py` throughput flake, which fails on `main` here too); `./run eval` against stub Lemonade, app and judge (start and stop of the app, both stages, dead-judge exit 1).
- **Not run here**: `--postgres` (no Docker daemon in the sandbox), the PowerShell and cmd wrappers (no Windows), and a real eval.

## 2026-12-04: Each document records the model that embedded it

Last of the small enterprise-readiness items (migration-plan risk 2). Nothing recorded which model had embedded a document. Changing `EMBEDDING_MODEL` or its pinned revision left the old vectors in place, searched with the new model's questions, and nothing failed: the dimensions agree and the search returns rows with scores.

- **The record**: `documents.embedding_model` holds `name@revision` (the name alone when no revision is pinned). Postgres: migration `0007` (`alembic upgrade head` before starting this version). SQLite: the column is added on open. Documents indexed before today have no record and are reported as `unrecorded`; nothing guesses.
- **The application refuses to start** outside development and test while documents recorded with another model than the configured one remain (`backend/embedding_model_check.py`). In development and test it warns. A database that cannot be read does not block the start. `GET /api/status` reports the configured model and the three counts under `embedding`.
- **`scripts/reembed_documents.py`** brings the corpus to the configured model in place: a dry run unless `--apply`, one document per transaction, safe to interrupt and run again, refuses a model of another vector dimension before writing, and records one audit event per run. `--stamp-unrecorded` and `--stamp-from ID` change the record without re-embedding, for vectors that are already the configured model's. Text, chunks, stored files, dates in force and ids are untouched, so legal holds are not involved.
- **`ingest_all.py`** now loads the model named by `EMBEDDING_MODEL` and `EMBEDDING_MODEL_REVISION`, so the demo seed inside the image records the same id the application checks.
- **Procedure**: `docs/governance/model-register.md`, "Changing the embedding model" (stop the application, deploy the configuration, report, apply, start; reindex the HNSW index afterwards).
- **Checked**: `tests/test_embedding_model.py` (92 with Postgres; every store case runs against SQLite and both Postgres vector modes, and compares the stored vectors themselves with what the model makes of the chunk text). Full suite 2097 passed with Postgres, 1918 passed and 180 skipped without.
- **Not proven here**: a re-embed with a real model (the tests use a stand-in, since this sandbox cannot download one), how long one takes on a real corpus, and HNSW recall after one. A replica that is already running is not stopped by a re-embed: the check runs at startup, which is why the procedure stops the application first.

**Also decided on 2026-12-04 (owner):** answers always cite the version of a rule in force today, on older claims too. That is what document currency already does, so nothing changes; `docs/governance/document-currency.md` records it.

## 2026-12-04: The ingestion worker is traced and its steps are timed

Small enterprise-readiness item. A trace of an upload ended at "202 Accepted": the worker runs outside a request, so nothing bound the metrics or the tracer for it, and the fetch, parse and index steps were neither timed nor traced.

- **One span per queued message** (`ingestion.job`), with `ingest_fetch`, `ingest_parse`, `ingest_index` or `ingest_delete` under it. The same four names are new values of `stage` on `claimsrag_stage_duration_seconds`, so ingestion time by step is on `/metrics` whether or not tracing is on.
- **One trace from upload to index.** The upload request leaves its W3C `traceparent` (two random ids and a flag) on the message; the worker's span uses it as its parent, on whichever replica picks the message up. An S3 event or an untraced request starts its own trace.
- **What the job span carries**: action, outcome, and the job id when it is one this application minted. No filename, claim id, tenant or document text, and no exception message; `tests/test_worker_tracing.py` (23) checks every span for them, including on a failed step and on a message with hostile field values.
- **A handled failure is an outcome, not an error**: a retry is `rejected`, a permanent failure `dead_lettered`. Only an exception that escapes the handler marks the job span as failed.
- **Not proven here**: spans reaching a real collector from the worker (the tests use an in-memory exporter), and the trace joining across two replicas (the tests run one worker in one process; the parent is carried in the message, so nothing about it depends on the replica). **Not traced**: individual database and S3 calls, and queue wait time.

## 2026-12-04: Legal holds in the Kubernetes test cluster

Small enterprise-readiness item. A legal hold was proven on the Compose stack only; the kind overlay ran with no holds file, so the Kubernetes path had never shown that a held claim survives.

- **`deploy/k8s/overlays/kind/legal-holds-patch.yaml`** mounts `deploy/stack/legal_holds.json` read-only into every replica from the `stack-files` ConfigMap, and `config-patch.yaml` sets `LEGAL_HOLDS_FILE`. The end-to-end Job gets `HELD_CLAIM_ID`, so it runs the hold checks through the Service: a held claim's document cannot be deleted on any replica, cannot be replaced by an upload, and the claim cannot be purged by an admin.
- **The base still mounts no holds file**: it belongs to counsel or records management. `docs/operations/kubernetes.md` and `docs/governance/retention-schedule.md` point at the overlay's patch as the example.
- **Checked here**: the overlay renders with `kubectl kustomize` (mount, volume and setting merged into the base Deployment) and `tests/test_deploy_k8s.py` ties the mount path, the setting, the ConfigMap command in the workflow and the guide, and the held claim together. **Proven only by CI**: the `image` workflow's kind run on the pull request, since this sandbox has no cluster.

## 2026-12-04: Runtime and development requirements split

First of the small enterprise-readiness items. The production image installed everything the repository uses, including the test runner, the linters, the audit tools, the evaluation harness (`ragas`, `openai`, `matplotlib`) and the load-test tool.

- **`requirements.txt`** is now what the application needs to run, and all the `Dockerfile` installs. **`requirements-dev.txt`** includes it and adds the rest; a development machine and CI install that one (`pip install -r requirements-dev.txt`).
- **Nothing shipped imports a development package**: `tests/test_requirements_split.py` reads the `Dockerfile`'s `COPY` lines and checks every Python file they ship, plus the two stack scripts that run inside the image.
- **The audit covers both**: the dependency-audit gate audits `requirements-dev.txt`, which includes the runtime file (211 packages resolved locally, against the same advisory database).
- **`httpx` is now pinned** (0.29.0) in the dev file. FastAPI's test client needs it, and it was only installed because `openai` depends on it.
- **Not proven here**: the image itself. This sandbox has no Docker daemon, so the `image` workflow on the pull request is the proof that the slimmer image builds, passes the scan and passes the Compose and kind checks.
- **Dependabot** reads both files from the repository root (to confirm on its next weekly run). The held `openai` major bump (PR 97) now touches only the evaluation harness, not the production image.

## 2026-12-04: Evaluation rigor, part 1: a separate judge, intervals, run comparison

Enterprise-readiness item 6, first part. Every recorded faithfulness and correctness score was a model grading its own answers, an average came with no error bar, and answers and scores were produced in one pass.

- **Two stages** (`eval/run_eval.py --stage answers`, then `--stage judge`): the answers file freezes the questions, retrieved passages and answers, so a different model can be loaded to judge them on the same GPU, and the same answers can be judged again.
- **The judge is named** (`EVAL_JUDGE_MODEL`, `EVAL_JUDGE_BASE_URL`, `EVAL_JUDGE_API_KEY`; `eval/judge_config.py`). Every results file records generator, judge and `judge_is_generator`. `--require-separate-judge` refuses a self-graded run. A judge that is not on this machine needs `EVAL_JUDGE_ALLOW_REMOTE=synthetic-corpus-only`.
- **Intervals and judge noise**: a 95% bootstrap interval on every average; `EVAL_JUDGE_REPEATS` judges each answer several times and records the spread.
- **`eval/compare_runs.py OLD NEW`**: the paired difference per metric with an interval, and the questions that moved. On the two recorded 2026-10-25 runs of one unchanged system it reports correctness -0.067, interval -0.155 to 0.007: no detectable change. With 34 questions and one judging, a difference under about 0.08 is noise.
- **`--group hard`** puts the 19 hard questions through the same stages; the drift monitor treats a new judge as a model change.
- **`scripts/probe_retrieval.py --retire-superseded`** (no language model): probes the hard group again after retiring its three superseded 2025 editions with document currency, and reports whether any still comes back.
- **Guide**: `docs/operations/evaluation-runs.md`. **Tests**: `tests/test_eval_rigor.py` (43, no model, no network).
- **Not proven**: any run with a real second model. The sandbox has no language model; the judge is a fake in every test. The README's dated numbers are still self-graded until Jared makes a two-stage run. **Known limit**: the hard group needs a scratch store with `eval/hard_corpus/` that the app can serve, and that builder is not written.
- Next: harder golden rows (part 2), then the small items.

## 2026-12-04: Compliance pack, part 3b: document currency

Enterprise-readiness item 5, third part (second half). Governance gap 4: a superseded SOP or endorsement stayed retrievable next to its replacement, and the only way to stop it being cited was to delete it.

- **Dates a document is in force**: `effective_from`, `effective_to` and `superseded_by` on every document (SQLite columns added on start; Postgres Alembic `0006`, with a check constraint). The status is `current`, `scheduled` or `retired`; a document with no dates is current, so nothing changes until someone sets one.
- **Retrieval skips what is not in force today**: the vector leg, the keyword leg and the claim candidates, in SQLite and in both Postgres vector modes. The document stays listed (with a Retired or Scheduled badge in the web page), readable and downloadable.
- **`POST /api/documents/currency`** sets or clears the dates. Needs `documents:delete`; audited as `document_currency`. A re-upload of the same filename keeps the dates. A legal hold does not block it (nothing is destroyed).
- **Guide**: `docs/governance/document-currency.md`. NAIC map 3.2 cites it and stays Partial (bias analysis is still open); gap 4 is closed.
- **Tests**: `tests/test_document_currency.py` (63: every store case runs against SQLite, Postgres exact and Postgres HNSW). The restore drill now compares check constraints. The stack's end-to-end test gained eight checks (68 in all): a document retired on one replica is not a source on the other, is still listed and downloadable, and returns when the dates are cleared.
- **Run locally** on two replicas against Postgres and the S3 emulator: 68 of 68 checks.
- **Measured, and it changed the code, less than first reported**: with 30% of 20,000 documents retired on a table shared by 8 tenants, the HNSW index on pgvector 0.8.7 kept filling the pool with no fallback but returned 0.90 of the exact scan's same-topic top 15. `hnsw.iterative_scan = relaxed_order` raises that to 0.93 on the same index, and ships. A wider scan (four times the row limit) was also committed to the pull request on a measured 1.0, and withdrawn before merge: the 1.0 was the planner leaving the index for these small tenants and reading exactly, which an `EXPLAIN` check added to the script showed. `scripts/measure_hnsw_recall.py` now reports `hnsw_plan_uses_index` on every run, separates a query's own topic from unrelated padding (`recall_related`), and can measure the index itself (`--force-index`). The CI `postgres` job enforces 0.9 on what a search returns and on the forced index, both with `--retire-share 0.3`. On pgvector 0.6.0 (no iterative scans) results stay correct through the exact-scan fallback (90% of searches, 28 ms against 16 ms). **Not measured**: retired documents at the tenant size HNSW mode is for (tens of thousands of documents per tenant).
- **Run `alembic upgrade head`** before starting this version on Postgres.
- **Known limits**: every question is answered from what is in force today, not on a claim's loss date (the stores take an `as_of` date; nothing passes one); a person sets the dates; an upload cannot carry its dates, so a document loaded early is retrievable until it is scheduled; `superseded_by` is a note, not followed.
- Next: eval rigor (a separate, larger judge and harder golden rows), then the small items.

## 2026-12-04: Compliance pack, part 3a: model register, pinned model versions, retirement procedure

Enterprise-readiness item 5, third part (first half). Governance gap 6: the model weights are third-party artefacts whose source and licence were recorded nowhere, the image downloaded whatever version a model name pointed at on build day, and there was no written way to replace or retire a model.

- **`docs/governance/model-register.md`**: for the embedding model and the reranker, the publisher, licence (read from the model cards on 2026-12-04), base model, training data named by the card, and the exact commit the image uses. The language model, the evaluation judge and the optional OCR models are marked for a deployment to record. It also holds the procedures for changing a model, retiring one, and retiring the system.
- **Pinned versions**: `EMBEDDING_MODEL_REVISION` and `RERANKER_MODEL_REVISION`. The Dockerfile sets both before the models are downloaded, so the offline application can load only those commits. Unset elsewhere, so a development machine keeps using its cache as before.
- **Each answer names its models**: a completed chat's audit event carries the embedding and reranker model names, their revisions when pinned, and the language model when `SYNTHESIS_MODEL` or `LLM_MODEL` is set.
- **Tests**: `tests/test_model_register.py` (18) ties the register to the Dockerfile, the pre-cache script and `config.py`, and covers the settings, the engines and the audit fields without loading a model.
- **Proven in CI, not locally**: the sandbox cannot reach the model hub. The `image` workflow on PR 105 downloaded both pinned commits at build time, and the offline application passed the end-to-end test on Compose (60 checks) and on kind (50). **Known limits**: licences were read from model cards, not reviewed by counsel; the index still does not record which model wrote each vector; the retirement procedure has not been exercised.
- Next: document currency (gap 4), then eval rigor.

## 2026-12-04: Compliance pack, part 2b: legal holds and document retention

Enterprise-readiness item 5, second part (second half). Nothing could stop a document from being deleted once someone with the permission asked, and nothing removed documents when a retention period ended. Governance gap 5 (a retention schedule, NAIC map 3.6) had no mechanism behind it.

- **Legal holds** (`backend/legal_hold.py`, `LEGAL_HOLDS_FILE`): a JSON file names claims that must be preserved; `hold_everything` freezes the tenant. For a held claim the API answers 409 to a delete, a purge and a same-name re-upload, and the document store itself refuses (`guard_store`), which covers the ingestion worker executing a delete queued before the hold, `scripts/purge_claim.py` (exit 3) and the retention run. New documents can still be added to a held claim.
- **Fails towards preserving**: an unreadable file stops startup; an unreadable or missing replacement keeps the last good copy in force. A change picked up while running is a `legal_hold_change` audit event.
- **`scripts/expire_documents.py`**: purges the documents of claims whose newest upload is older than `--older-than-days`. A dry run unless `--apply`. Skips held and busy claims; `--require-status closed` asks the claims system and stops the whole run if it is unavailable. Each expiry is a `claim_purge` audit event with `reason: "retention"`. Global documents are never expired.
- **Under `hold_everything`** the audit prune and `collect_source_garbage.py --apply` refuse too.
- **Schedule**: `docs/governance/retention-schedule.md` lists every kind of record, where it lives, what removes it and what a hold does to it, with the periods left for the insurer. The NAIC map's 3.6 cites the new controls and stays Partial: periods and scheduling are the insurer's.
- **Tests**: `tests/test_legal_hold.py` (40), `tests/test_expire_documents.py` (17), one each in `tests/test_postgres_store.py` and `tests/test_audit_archive.py`. The Compose stack mounts a holds file and its end-to-end test gained seven hold checks (60 in all; the kind run does not set `HELD_CLAIM_ID` and skips them).
- **Run locally against Postgres and the S3 emulator**: an aged claim was expired by the command (document row, stored object and job rows gone, `claim_purge` with `reason: "retention"` in the chain), `--require-status closed` left a claim the claims system reports as under review, and the held claim was reported `held` and kept.
- **Not proven**: the retention run on a production-size corpus. **Known limits**: a hold governs this application only (not direct bucket or database access, lifecycle rules or backup expiry); the application cannot know who edited the holds file; upload dates are server-local text, so the cutoff is accurate to a day; there is no automatic schedule.

## 2026-12-04: Compliance pack, part 2a: audit log archive and expiry

Enterprise-readiness item 5, second part (first half). The audit log could only grow: the append-only trigger blocked every delete, and the documented way out was to drop the trigger by hand, after which the hash chain no longer verified.

- **`scripts/archive_audit_log.py`** (`backend/audit_archive.py`): `export` writes a tenant's events up to a cutoff to a hash-chained archive file and a manifest; `verify` checks archives from the files alone; `prune` deletes exactly one verified archive's events and records a checkpoint in the same transaction. It refuses a damaged archive, a damaged live chain, another tenant's archive, an out-of-order archive and events younger than `--min-age-days`.
- **Checkpoints** (Alembic `0005`, `audit_checkpoints`, append-only and tenant-isolated): the live chain starts from the newest one. `verify_chain` reports `archived_events` and still counts every event ever recorded; `scripts/verify_audit_chain.py --archive FILE...` verifies the whole history, archives first, then the table.
- **The restore drill** follows checkpoints, so a pruned database still passes it.
- **Guide**: `docs/operations/audit-retention.md`. **Tests**: `tests/test_audit_archive.py` (24, all need Postgres; two run as non-superuser roles), four additions to `tests/test_restore_drill.py`.
- **Run `alembic upgrade head`** before starting this version: the audit sink reads `audit_checkpoints`.
- **Not proven**: write-once storage for the archive files, and volumes beyond test size (the export streams with a server-side cursor; the prune is one `DELETE`).

## 2026-12-04: Compliance pack, part 1: backup and restore, alerts, incident runbook

Enterprise-readiness item 5, first of three parts. Backups, restores and incident response were "deployment responsibilities" with nothing to run or read.

- **`scripts/restore_drill.py`**: dumps the Postgres state, restores it into a scratch database and compares the two: rows, row-level security flags and policies, the audit log's append-only triggers, every tenant's audit hash chain, pgvector, indexes, nearest-neighbour results. The dump and the comparison read one snapshot, so it is exact on a live database. `--restored-dsn ... --allow-older` checks a provider restore (snapshot, point in time): each restored audit chain must be a prefix of the live one. It refuses the application role, which row-level security stops from reading every tenant. It also refuses client tools of another major version than the server (`PG_DUMP_COMMAND` and `PG_RESTORE_COMMAND` can supply the server's own).
- **`scripts/reconcile_storage.py`**: after a restore, lists indexed documents whose source object is missing from storage; `--restore-deleted` removes delete markers on a versioned bucket. The stack's bucket is now versioned, and the application's own deletes still remove every version.
- **`deploy/monitoring/prometheus-alerts.yml`**: 14 alerts on the metrics the application already exports, each linked to a runbook section, with promtool unit tests beside them.
- **Guides**: `docs/operations/backup-restore.md`, `docs/operations/incident-runbook.md`.
- **Proof**: `tests/test_restore_drill.py` (24; ten kinds of damage to a restored copy each fail the matching check), `tests/test_reconcile_storage.py` (7), `tests/test_monitoring_rules.py` (7). The `image` workflow runs the drill and the reconciliation on the Compose stack after the end-to-end test, and a new `alert-rules` job runs promtool.
- **Not proven**: Amazon RDS snapshots and point-in-time recovery, real S3 versioning and lifecycle rules, KMS key loss, and the runbook in a real incident. The drill's `--restored-dsn` form is what to run on real infrastructure first.
- Next: retention (audit log archive and expiry, document retention), then the two open governance gaps, then eval rigor.

## 2026-12-04: Claims-source adapter

Enterprise-readiness item 4. Until now every environment, production included, served the six synthetic demo claims from `backend/agentic_router.py`.

- **`backend/claims_source.py`**: one `ClaimsSource` interface behind the router, `GET /api/claims`, the answer guard and the claim access policy. `CLAIMS_SOURCE` picks `demo` (development and test default), `none` (default elsewhere: document-only claims), `file` (a JSON export, reloaded when it changes) or `http` (a claims-system adapter: `GET /claims`, `GET /claims/{id}`, bearer token, tenant header, cache with bounded stale-if-error). **Production refuses `demo`.**
- **Outside records are validated before use**: required fields, size bounds, markup neutralised, instruction-like text removed by the prompt sanitizer, tenant checked.
- **Failure**: an unreachable claims system is HTTP 503 with `Retry-After` for claim questions and the queue; global questions and readiness are unaffected.
- **Assignments**: `CLAIM_ACL_SOURCE=claims-source` takes adjuster assignments from each record's `assignees` instead of a mounted JSON file.
- **Fixed on the way**: the claims tools defaulted a missing loss year to 2026 (now: not computed, and the answer says so); the web page stopped loading when the claims queue was empty or unavailable.
- **Proof**: `deploy/stack/claims_stub.py` stands in for a claims system in the Compose stack and the kind overlay, both in production mode with `CLAIMS_SOURCE=http`; `e2e.py` grew from 39 to 53 checks. Verified locally against the process stack (53 of 53); the container runs are the `image` workflow's.
- **Guide**: `docs/operations/claims-source.md`. **Tests**: `tests/test_claims_source.py`.
- **Not proven**: a real claims system (Guidewire, Duck Creek). The adapter that maps one to the record contract is the integrator's to write; the contract, the stand-in and the validation are what this repo provides.
- Next: the compliance pack (see the section above for part 1).

## 2026-12-04: Kubernetes manifests, proven on kind

Enterprise-readiness item 3 (deployment proof), last part.

- **`deploy/k8s/base`**: Deployment (2 replicas, non-root, read-only root filesystem, no capabilities), migration Job, Service, PodDisruptionBudget, HorizontalPodAutoscaler, NetworkPolicy, ConfigMap and ServiceAccount. Application only; managed services stay outside.
- **`deploy/k8s/overlays/kind`**: the base plus the same emulators as `deploy/stack`. The `image` workflow creates a kind cluster, applies it, runs `deploy/stack/e2e.py` as a Job against the Service, checks uid and read-only filesystem, verifies the audit chain and performs a rolling restart.
- **Guide**: `docs/operations/kubernetes.md`. **Tests without a cluster**: `tests/test_deploy_k8s.py`.
- **Found by the cluster run and fixed**: the ingestion worker's polling thread ended on its first failed poll (here, replicas that started before the queue existed), leaving uploads `queued` on replicas that still reported ready. `IngestionWorker.run_forever` now logs, counts (`claimsrag_ingestion_worker_poll_failures`) and retries with backoff.
- **Not proven**: a managed or multi-node cluster, ingress and TLS, autoscaling, IAM roles for the ServiceAccount, real AWS.
- Item 3 is complete with this. The first green cluster run was on `36ac751` (38 checks in the Job, audit chain intact, rolling restart with two ready replicas).

## 2026-12-04: simulated production stack

Enterprise-readiness item 3 (deployment proof), second part. There is no AWS account or identity provider to test against (owner decision), so the production profile is proven against emulators.

- **`deploy/stack/`**: Docker Compose stack of the real image with `APP_ENV=production`, two replicas, Postgres with pgvector, moto (S3 with SSE-KMS, KMS, SQS and DLQ), Keycloak (OIDC) and an OpenAI-compatible model stub. `e2e.py` drives it through the public API and checks the bucket, key and queues behind it (39 checks). It runs in the `image` workflow after the build, and passed on its first CI run (Keycloak 26.8.0, moto 5.2.6).
- **OIDC discovery** (`backend/authn.py`): the signing keys are now located through `<issuer>/.well-known/openid-configuration`. The old default, `<issuer>/.well-known/jwks.json`, is wrong for Keycloak, Entra ID and Okta, so every real identity provider needed `OIDC_JWKS_URL` set by hand.
- **Found while building it**: Keycloak needs three client mappers before its tokens are accepted (audience, top-level `roles`, tenant claim), and the database role setup (non-superuser owner, extension created by a superuser) was documented nowhere. Both are now in `docs/operations/local-and-production.md`.
- **`scripts/verify_audit_chain.py`** is now in the image.
- **Not proven**: real AWS behaviour (IAM, KMS key policies, networking, TLS) and answer quality. Emulators are more permissive than AWS.
- **Noticed, not done**: the image installs the test, eval and lint tools because `requirements.txt` is one file. Splitting runtime from development requirements would shrink the image and its scan surface.

## 2026-12-04: 100k-document HNSW load test run; HNSW mode fixed

Enterprise-readiness item 3 (deployment proof), first part. The Phase 6.1 HNSW measurement that was still unrun has been run, and it found a defect in the opt-in HNSW mode.

- **Finding**: with `POSTGRES_VECTOR_SEARCH_MODE=hnsw`, 100,000 documents and 8 tenants sharing the table, a search got a mean of 5.07 candidates instead of 15 (recall@15 0.34 against the exact scan). `hnsw.ef_search` was never set, so one index scan returned at most 40 rows, and the tenant filter runs after the scan. The default `exact` mode was not affected.
- **Fix** (`backend/postgres_store.py`): the HNSW leg sets `hnsw.ef_search` to its LIMIT, turns on iterative scans on pgvector 0.8.0+, retries at the widest scan on older versions, and uses the exact scan when the index still comes back short. After: 15 candidates, recall@15 0.97 (shared table) and 1.0 (single tenant); 5.6 ms against 188 ms for the exact scan at 100k documents in one tenant.
- **Evidence and guard**: `eval/hnsw-recall-2026-12-04.json`; `scripts/measure_hnsw_recall.py`; a CI step in the `postgres` job (20,000 documents, 8 tenants, 100 topic clusters, pgvector 0.8+); the `claimsrag_postgres_hnsw_exact_fallbacks` gauge.
- **Caveats**: synthetic vectors on a 4-vCPU sandbox with pgvector 0.6.0. The iterative-scan path is exercised only in CI. Re-measure recall on real embeddings before choosing production settings.
- Operator notes: `docs/operations/local-and-production.md`, "Vector search at scale (HNSW)".
- **Container image in CI** (`.github/workflows/image.yml`): build, fail-closed check, development-profile smoke request, Trivy scan that blocks on a fixable HIGH or CRITICAL finding. Its first run found five (Debian `libzstd1`; `setuptools` 78.1.0 with its vendored `wheel` and `jaraco.context`; the `setuptools` 70.3.0 `pkg_resources` inside pip). The Dockerfile now applies Debian security updates and removes pip from the finished image, and `requirements.txt` pins `setuptools`.

Owner decision (2026-12-04): there is no AWS account or identity provider to test against, so the rest of the deployment proof is simulated: the real image against emulators (Postgres with pgvector, S3 and KMS, SQS, an OIDC server) in CI, and Kubernetes manifests.

Also in this change: `.github/workflows/image.yml` builds the Docker image in CI, checks that it fails closed and starts, and scans it with Trivy (blocking on fixable HIGH or CRITICAL findings).

Next: the simulated production stack with an end-to-end test; deployment manifests. Then a claims-source adapter, the compliance pack, and evaluation rigor. Smaller open items: an embedding `model_id` column; tracing for the ingestion worker; the tenant is fixed per process.

## 2026-12-04: observability, part 2: OpenTelemetry tracing

Enterprise-readiness item 2, second half. Observability (metrics, logs, traces) is now complete for the request path.

- `backend/tracing.py`: with `TRACING_ENABLED=true`, one server span per request and a child span for every step `metrics.stage()` already times (`embed_query`, `retrieval`, `rerank`, each LLM call and stream), exported by OTLP over HTTP. The collector, credentials, sampling and service name are the standard `OTEL_*` variables.
- Spans carry an allowlist: method, route template, status, request id, step name and outcome. No tenant, user, claim id, filename, path, query string, text or exception message.
- LLM requests carry `traceparent`; JSON log lines carry `trace_id` and `span_id`; a caller's `traceparent` is ignored unless `TRACING_TRUST_INCOMING=true`.
- **FastAPI's built-in telemetry is switched off.** FastAPI 0.165.0 (merged the same day through Dependabot) traces requests itself once a global OpenTelemetry provider exists or `FASTAPI_OTEL_AUTO_CONFIGURE=true`, and puts the raw URL path and query string on the span. It was inert with the default configuration; `create_app` now disables it explicitly.
- Operator notes: `docs/operations/local-and-production.md`, "Tracing". Contract and decision: `docs/architecture.md`. Three rules in `.claude/rules/backend-constraints.md`.

Not done here: the ingestion worker is not traced (jobs run outside a request), and there are no spans for individual database or S3 calls.

Enterprise-readiness order from here: live infrastructure proof (deployment manifests, real OIDC, S3 with KMS, the SQS hop, the 100k-document HNSW load test), then a claims-source adapter, the compliance pack, and evaluation rigor. Smaller open items: build and scan the Docker image in CI; an embedding `model_id` column; the tenant is fixed per process.

## 2026-12-04: observability, part 1: Prometheus metrics and JSON logs

Enterprise-readiness item 2, first half. Before this there was no metrics code, and log lines could not be tied to a request.

- `backend/metrics.py`: one `Metrics` object per app on its own registry. `GET /metrics` exists only with `METRICS_ENABLED=true`; `METRICS_TOKEN` is the scraper's Bearer token and is required in production.
- Measured: request count and time per route template, in-flight requests, time per pipeline step (`embed_query`, `retrieval`, `rerank`, every `llm_<stage>` call and stream), audited actions by event and outcome, answer-check actions (guard, provenance, conflict), rejections (rate limit, per-user concurrency, capacity), audit write failures, and gauges for the ingestion worker, rerank batcher, rate-limit fallback and both Postgres pools.
- No tenant, user, claim id, filename, question or answer appears in any label; two new entries in `.claude/rules/backend-constraints.md` hold that.
- `LOG_FORMAT=json`: one JSON object per line with `request_id`, plus one `claimsrag.request` line per request. `LOG_FORMAT=text` (default) is unchanged.
- Operator notes and a first alert list: `docs/operations/local-and-production.md`, "Metrics and logs". Contract: `docs/architecture.md`, "Metrics contract".
- Dependabot, same day: merged PRs 83, 85, 87, 88, 89, 90 (owner-approved); closed 84 (Python 3.15 base image; the image is not built in CI yet); PR 86 (`pypdf` 7) stays open until retrieval is re-measured on the real embedder, because extraction whitespace changed on all 15 sample PDFs.

Tracing followed the same day (entry above). Metrics are per process, so run one uvicorn process per container.

## 2026-12-04: multi-replica state in Postgres (`STATE_STORE=postgres`)

Enterprise-readiness item 1. Job records, the rate-limit window and the audit log can now live in Postgres, so more than one API replica (and a separate worker) agree on them. `v2.0.0` was published the same day at `535c866`, before this change; it is not in that release.

- `backend/pg_state.py`: `PgStatePool`, `PostgresJobStore`, `PostgresRateLimiter`, `PostgresAuditSink`. Alembic `0004` adds `ingestion_jobs`, `rate_limit_hits` and `audit_events`, each with forced row-level security.
- The audit table is append-only (trigger) and hash-chained per tenant; `scripts/verify_audit_chain.py` checks it.
- `STATE_STORE` (`local` default | `postgres`) and `STATE_POOL_MAX_SIZE`. Production now also requires `STATE_STORE=postgres`. `/health/ready` gains a `state` check.
- Operator notes: `docs/operations/local-and-production.md`, "Running more than one replica". Contract: `docs/architecture.md`, "Shared state contract". Rules: two new entries in `.claude/rules/backend-constraints.md`.
- Verified against a local PostgreSQL 16 + pgvector 0.6.0: `alembic upgrade head` and a `0004 → 0003 → 0004` round trip clean; `tests/test_pg_state.py` 30 passed (two replicas sharing one allowance, 8 workers racing for one claim, 40 concurrent audit appends, tamper detection, RLS as a restricted role, two app replicas end to end). Full suite: see the build-history entry.

Not done here: the tenant is still fixed per process (one deployment per tenant), and existing `jobs.db` / `audit.log.jsonl` contents are not migrated.

Enterprise-readiness order from here: observability (metrics, tracing), then live infrastructure proof, a claims-source adapter, the compliance pack, and evaluation rigor. Smaller open items: build and scan the Docker image in CI; an embedding `model_id` column.

## 2026-12-04: enterprise-readiness review; dependency and production-config hardening

A repo review against the goal "enterprise ready and robust for wide deployment" found the application layer strong and the deployment layer unproven. The platform items paused on 2026-10-16 (see What's Next) are **resumed**; the order agreed with the owner is below.

Shipped in this change (branch `claude/project-thread-fo2ym5`):
- `pypdf` 6.21.1 → 6.21.4. Ten published denial-of-service fixes (long runtimes, large memory, infinite loops on malformed PDFs) sat on the upload path; `pip-audit` reported all ten, as advisory.
- The `dependency-audit` gate now **blocks** on a vulnerability with a published fix version, unless its id is a reviewed exception in `backend/harness.py`. No published fix stays advisory.
- `.github/dependabot.yml`: weekly pip (patch releases grouped), GitHub Actions and Docker base-image updates. `torch` excluded; `sentence-transformers` and `ragas` patch-only.
- `APP_ENV=production` refuses per-node state: it requires `VECTOR_STORE=postgres` and `OBJECT_STORAGE_PROVIDER=s3`, and `QUEUE_PROVIDER=sqs` when `INGESTION_MODE=async`. `PRODUCTION_ALLOW_LOCAL_STATE=true` lifts it for a single-node pilot and logs a startup warning. Staging is unrestricted.
- Verified locally: 1467 passed, 30 skipped, 1 xfailed (no torch in this sandbox; the suite uses the fake embedder), `ruff` clean, gate 0 blocking (46 advisory), parity PASS 1.0. One earlier full run failed only on the reranker flake noted below.

Enterprise-readiness order from here:
1. **Multi-replica state** (next): the job store (`jobs.db`, SQLite), rate limiter (in-process) and audit log (local JSONL) are per node, and the tenant is fixed per process.
2. Observability: there is no metrics or tracing code.
3. Live infrastructure proof: deployment manifests, real OIDC, S3 with KMS, the SQS hop, and the 100k-document Postgres HNSW load test (Phase 6.1, still unrun).
4. A claims-source adapter (`CLAIMS_DATA` is a hardcoded demo list; claim ACLs come from a file).
5. Compliance pack (backup/restore, retention, incident runbook) and the two open governance gaps.
6. Evaluation rigor (separate larger judge, harder golden rows).

Smaller open items: build and scan the Docker image in CI; an embedding `model_id` column (migration-plan risk 2).

**Reranker test flake fixed 2026-12-04** (follow-up PR): `tests/test_reranker.py::test_close_interrupts_batch_wait_window_promptly` (added in PR #80) failed in 2 of 4 full local runs and never when its file ran alone. The test waited for `submitted_requests >= 1` and then called `close()`, but that counter rises while the request is still queued, and `close()` rejects queued requests with "local reranker is closed". It now waits until the dispatcher has taken the request into a batch (queue empty, under the coordinator's lock). Test-only change; 8 of 8 full runs pass.

## 2026-11-22: explicit no-adjudication refusal
Requests that ask the assistant to approve, deny, pay, settle, set a reserve or decide coverage/liability get one plain refusal plus an offer (cited excerpts, summary, checklist) on every path, simulated and live. Check: `find_decision_request` / `apply_decision_guard` in `backend/answer_guard.py`, wired in `api.guard_result`; guard action `declined`, audited as `guard_action`. Tests: `tests/test_api_decision_guard.py`.

## Build Plan — Current Phase

September 6: portfolio hardening implemented and verified; see [validation and remaining work](portfolio-hardening.md). Earlier phase notes below are historical.

> Phases 1-18 are complete. Their full build records live in [docs/build-history.md](build-history.md).

### Phase 17 — Enterprise Data Plane: Postgres + pgvector (PG leg executed & verified)
* **Goal**: Start Phase 1 of `docs/enterprise-migration.md` — replace/augment the SQLite data plane with Postgres + pgvector for multi-tenant correctness, without disturbing anything above the `VectorStore` seam.
* **Builds**:
  * `alembic/` + `alembic.ini` — Alembic migration `0001_initial_enterprise_schema.py`: `documents`/`parent_chunks`/`child_chunks` each carrying `tenant_id`, a **`(tenant_id, claim_id, filename)` unique index with `NULLS NOT DISTINCT`** (so cross-claim filename collisions are impossible *in the schema* — the schema-level fix that the SQLite per-scope overwrite guard was only a stopgap for), an **HNSW pgvector index** on `child_chunks.embedding`, a **generated `content_tsv` + GIN index** replacing the FTS5 leg, and **RLS per table keyed on the `app.tenant_id` GUC**.
  * `backend/postgres_store.py` — `PostgresVectorStore` implementing the exact `VectorStore` interface (a `postgres` backend is registered in `eval/parity_runner.py`), scoped to one configured tenant. Byte-for-byte the SQLite retrieval recipe: vector leg maps every child to its max-scoring parent (`max(1 - (embedding <=> q)) GROUP BY parent_id` — an **exact** scan, deliberately, since HNSW recall drift would complicate the parity proof this phase is about), Postgres FTS leg top-40 by `ts_rank` with **token-quoted** `websearch_to_tsquery` (the FTS5 token-quoting lesson), RRF (k=60) over `max(15, top_k)`, then the same cross-encoder rerank. Preserves every SQLite invariant: per-scope overwrite guard, cascade delete, `score=1.0` sentinel claim chunks, and immutable source staging before index publication (September 6 hardening).
  * `config.py`/`.env.example` — `VECTOR_STORE` (`sqlite`|`postgres`), `POSTGRES_DSN`, `TENANT_ID`; `app_factory.build_dependencies()` selects the store from settings.
  * Backend-neutral `get_document_content()` on the `VectorStore` ABC + both implementations — fixes the long-documented known issue where `app.py`'s `/api/documents/content` opened its own inline `sqlite3.connect` (which could not work on Postgres).
  * `pg_migrate.py` — one-time, idempotent scope-aware migration of `rag_store.db` into Postgres preserving original embeddings (no re-embed), with checksum gates (row counts, embedding dims, orphan-free).
  * CI — new `tests.yml` `postgres` job (ubuntu-only; GH Actions has no service containers on Windows) spinning up a `pgvector/pgvector:pg16` service that runs `pytest tests/test_postgres_store.py` and `parity_runner --backend-b postgres --tolerance 0.9`. The PG test module self-provisions the schema via `alembic upgrade head` (so the migration is itself exercised).
* **Verification status**: the Postgres leg is now **executed and verified against a real local PostgreSQL 16.4 + pgvector 0.7.4** (built from source into a user-local prefix in the dev sandbox, which has no root/Docker). Against it: `alembic upgrade head` clean + downgrade→upgrade round-trip clean; **all 8 PG-gated tests pass** (incl. the restricted-role RLS isolation proof); `eval/parity_runner.py --backend-b postgres --tolerance 0.9` → **mean recall@4 = 0.98** (3 exact-match dips to 0.75 are the expected HNSW/approximation divergence the tolerance exists for); `pg_migrate.py` migrated a live SQLite corpus, all checksum gates OK, idempotent on re-run, and the migrated rows are searchable through `PostgresVectorStore`. Full suite: `pytest tests/ -q` → **98 passed / 1 skipped**.
* **Status**: Implementation + CI wiring complete; PG-leg execution **done locally** (the CI `postgres` job repeats the same runs on the `pgvector/pgvector:pg16` service). New project constraint: **PG indexes/DDL differences are enforced by the tests, not rely-on-me** — the ONLY dynamic SQL in `PostgresVectorStore` that mixes `%(named)s` params with a single reuse is well-scoped; identifiers are never interpolated from client input (they're constants/`set_config` values).

---

## MVP Scope

### In scope
* Offline ingestion and search over PDF, DOCX, XLSX, and TXT guidelines.
* Hybrid retrieval (dense vector + FTS5 keyword) with RRF fusion and cross-encoder reranking.
* Per-claim document scoping/folders and physical document viewing/download.
* Agentic query routing (planning, self-correction, synthesis) with a simulation fallback.
* API status check for Lemonade.
* Interactive Chat UI with clickable document citations and a visual pipeline-log visualizer.
* Batch ingestion CLI tool.

### Out of scope
* User login and multi-tenant authentication.
* OCR (Optical Character Recognition) for scanned image PDFs.
* Multi-user concurrent write locks for SQLite database.

---

## Current State

Local environment maintenance (2026-09-23): removed 18 orphan NVIDIA/CUDA distributions left after the earlier ROCm migration. PyTorch remains `2.13.0+rocm7.2`; all 180 remaining distributions pass `uv pip check`, and an RX 9070 XT tensor operation plus `sentence_transformers` import pass. Both Triton distributions were retained because their file namespaces can overlap. This is environment cleanup, not a new retrieval benchmark or phase change.

As of September 6, the authoritative state is [portfolio-hardening.md](portfolio-hardening.md): factory-owned dependencies, tenant/claim authorization, bounded parsing, concurrent audit appends, immutable versioned sources, privacy defaults, and isolated PR CI are implemented. Live answer-quality evaluation **was rerun on 2026-09-22** with the generator/judge loaded and `SIMULATION_MODE=false` — see the baseline entry under Known Issues and `docs/portfolio-hardening.md`. The adversarial evaluation ran on 2026-09-26, and three measured fixes followed (answer guard, conflict check, retrieved-text sanitizer): see [adversarial-evaluation.md](adversarial-evaluation.md). Human-reviewed cases remain unrun. Earlier accomplishments below describe their original sessions, not current deployment or certification.

### Confirmed Working
* Ingestion of PDF, DOCX, XLSX, and TXT files (parent/child chunking + FTS5 index), producing real binaries in `stored_documents/` and clean, non-duplicated chunks.
* SQLite database cascading deletion of vector chunks + FTS cleanup (true as of Phase 14 — cascades silently never fired before the `_connect()`/foreign-keys fix; verified orphan-free on delete now).
* Hybrid retrieval (vector + FTS5 + RRF) with cross-encoder reranking, with the FTS leg properly bm25-ordered (`ORDER BY rank`) as of Phase 14.
* In-memory pre-normalized embedding cache (invalidated on add/delete); verified against `rag_store.db`.
* Per-claim document scoping and physical document serving, with all filenames sanitized against path traversal before touching the filesystem.
* Agentic router (online Lemonade + simulated) with structured pipeline logs, a strict `engine` allowlist, and a hard stop against zero-context synthesis.
* Lemonade (OpenAI-compatible) API request forwarding and active status monitoring, with the loaded-model lookup cached (10s TTL) instead of hit on every query.
* Simulation mode fallback when LLM servers are offline.
* Domain-grounded eval harness (`eval/`) producing repeatable Context Precision/Recall/Faithfulness/Factual-Correctness scores against a fully local judge.
* Frontend document rendering via `addEventListener`/DOM properties (no string-built inline event handlers), closing a stored-XSS class of bug.
* Claims queue served from a single source of truth (`GET /api/claims` in `backend/app.py`, backed by `agentic_router.CLAIMS_DATA`) — the frontend fetches it at startup instead of holding its own hardcoded copy.
* Verified live end-to-end against a real LM Studio model (`qwen2.5-14b-instruct-1m`): planner decomposition, guaranteed claim-dossier chunk loading, and grounded synthesis with a cited source all confirmed via the actual Pipeline Trace panel, not just unit-level checks.
* pytest suite (`tests/`) passing in GitHub Actions CI on hosted `ubuntu-latest` with model downloads disabled and an empty model cache (verified 2026-10-09: `pytest-linux` 660 passed / 17 skipped / 1 xfailed; `postgres` 676 passed / 1 skipped / 1 xfailed, PG parity 0.98 @ 0.9). Repo is public (again, since 2026-10-09) with an MIT `LICENSE`, pinned `requirements.txt`, a recorded demo GIF, and 8 discoverability topics. No Windows CI leg.
* Tagged `v2.0.0` GitHub release (2026-12-04, commit `535c866`): first release since v1.0.0; a major version because the license (AGPL-3.0), the document API (per-scope keys) and the production config changed.
* Tagged `v1.0.0` GitHub release (commit `b564b04`) — first stable, citable version. Release notes summarize retrieval architecture, the agentic router, the measured eval numbers (Context Precision/Recall/Faithfulness/Correctness), and the tests/CI/security hardening.
* Source publication now stages immutable bytes before the database transaction; regressions verify a failed replacement preserves the old source/index.
* All claim-queue/estimate-table rendering in `frontend/app.js` uses `.textContent`/`.classList` rather than `innerHTML` string interpolation (Phase 16 closed the one remaining gap in the Phase 10 XSS-prevention pattern) — no dynamic field anywhere in the frontend is interpolated into HTML unescaped.
* CI now includes an advisory Claude Opus PR review (`.github/workflows/claude-review.yml`, posts a sticky review comment, never auto-merges) alongside the existing pytest matrix.
* **Lint gate (ruff, added 2026-08-28 with the Phase-1 close-out)**: `ruff==0.16.5` pinned in `requirements.txt`, configured in `pyproject.toml` (`[tool.ruff]`; selected E/F/W/B with E501 + E741 ignored as non-blocking style churn), wired into the `pytest` and `postgres` CI jobs as a `ruff check .` step, and added as a `lint` gate in `scripts/run_foundation_gates.py` (resolves ruff from the interpreter's venv, blocking on any violation). Adopting it surfaced and fixed ~20 real correctness items (unused imports, `raise ... from`, explicit `zip(strict=)` for length-matched pairs, a dead loop index, FastAPI `# noqa: B008` on required-body `File`/`Form` defaults, and `# noqa: E402` on the deliberate sys.path/shim-ordered imports). `ruff check .` is clean; foundation gates pass (0 blocking).

* **Reranker batching (session 38, 2026-09-13)**: `LocalReranker` now supports bounded, process-local cross-request micro-batching via `RERANK_BATCHING_ENABLED` (default true), with explicit score partitioning, bounded queue/overload handling, lifecycle shutdown, and a direct-path rollback. Deterministic equivalence is green; a warm same-process GPU probe showed median 50.03ms → 47.58ms and throughput 199.90 → 210.18 requests/sec (~5.1%) for 10 concurrent synthetic requests. The authoritative Postgres/HTTP Locust A/B remains unrun because the documented local Postgres instance at port 55432 was unavailable; this does not close the Phase 6.1 concurrent p95 bar.

* **Phase 6.1 batching follow-up (session 38) supersedes the prior “next lever” note**: local batching is implemented and safely rollbackable, but the authoritative Postgres/HTTP concurrent-load comparison still needs to run with the corrected factory and an available database. The in-process result is directional only (~5.1% throughput improvement), not an SLO certification.
* **Answer provenance check (P3, 2026-10-16)**: `backend/provenance_check.py` (`PROVENANCE_CHECK=llm` default) redacts answer lines repeating an identifier a source directs the model to reproduce, or a filename a document planted; a miscited real source loses only the filename. Known injection success 6%, held-out 25%, 0/28 golden answers touched. See `docs/adversarial-evaluation.md` fix 4.
* **Docling OCR fallback for scanned PDFs (2026-10-31, merged via PR #69)**: when `pypdf` extracts empty text from a PDF (image-only / scanned page), `document_limits.parse_bounded` can optionally shell out to `backend/ocr_fallback_worker.py` under a separate `.venv-docling/` interpreter (never the main venv or CI). Off by default (`OCR_FALLBACK=off`); opt in with `OCR_FALLBACK_PYTHON` pointing at the venv's python, built by `scripts/setup_docling_ocr.sh`. Fails open on any error. Verified against one synthetic scanned-PDF fixture (claim number, VIN, all five line-item dollar amounts and the total extracted correctly); real scanned documents (photocopies, faxes, phone photos) will likely score materially worse — this is "better than silently ingesting nothing," not production-grade OCR. 5 new unit tests (`tests/test_ocr_fallback.py`), full suite 1392 passed / 30 skipped / 1 xfailed, foundation gate 0 blocking. Merged; not yet live locally — `.venv-docling/` still needs to be provisioned by hand (see Next below).

### Known Issues

- **RAG technique screen 2026-10-21 (null result)**: the golden set no longer separates retrieval changes. `scripts/probe_retrieval.py` (no LLM, ~1 min) shows 33/33 rows served at `top_k=4` and fact recall 0.884, with every remaining gap a computed number. Table-row records, contextual chunk headers and `bge-small-en-v1.5` were all flat, so none ship. Research: `docs/research/2026-10-21-rag-techniques.md`. To revisit them, first add distractor documents and harder golden rows. **2026-11-20 follow-up: not fixed.** A separate 19-row hard group with 11 near-miss documents (superseded editions, sibling riders, other-state addenda) is also fully served at top_k=4 (19/19, fact recall 1.0); only rank order differs (3 rows put a near-miss first), and reranker pool 4/8, bge-small and no reranker moved no hard-group number by 0.05. See `docs/research/2026-11-20-hard-golden-group.md`.
* **Postgres-leg execution depends on the local dev build** — a real PostgreSQL 16.4 + pgvector 0.7.4 (built from source under `~/pg`/`~/pgdata`, port 55432) was used to run the Phase-1 PG leg locally. None of that is committed or required by CI; the CI `postgres` job reproduces the same runs on a `pgvector/pgvector:pg16` container started in a workflow step. Two latent bugs surfaced only against a real database and were fixed this session: `alembic/env.py` fed SQLAlchemy the plain `postgresql://` DSN (defaulted to the uninstalled psycopg2 → normalized to `postgresql+psycopg`), and `tests/test_postgres_store.py::_schema_ready` called `.fetchone()` on the psycopg3 Connection instead of the cursor (made every PG test silently skip → now uses the cursor).
* **Phase-1 vector leg deliberately does not use the HNSW index**: it runs an exact grouped `max(child cosine)` scan so parity with SQLite's brute-force search stays as close to 1.0 as possible (correctness-first). A KNN-accelerated path is the natural Phase-6 optimization once parity is locked — the HNSW index is already created.
* `eval/results.json`'s Context Precision/Recall numbers reflect single-shot retrieval via `/api/eval/search` only — they do **not** include the guaranteed claim-chunk inclusion described below, since that's a property of the full agentic pipeline (`/api/chat`), not of raw `search_similarity`. Re-scoring those two metrics against the real pipeline is unscoped work, not a bug; the eval harness deliberately isolates retrieval-strategy comparison from full-pipeline behavior. Factual Correctness (Phase 11) *is* scored against the real `/api/chat` pipeline, so it's the metric that actually reflects the guaranteed-dossier fix.
* Faithfulness and Factual Correctness are both judged by a single local 14B model — a real tradeoff vs. a larger hosted judge, made deliberately to keep evaluation consistent with the "runs entirely locally" constraint. Documented as a limitation in README.md rather than treated as a defect. Concretely: judge NLI-verification flakiness sporadically produces outlier 0.0 scores on manually-verified-correct answers, and Faithfulness moved 0.854→0.875→0.823→0.845→0.754→0.887 across runs with no code changes to that metric — treat single-run scores as noisy, trust trends across reruns. Latest run (2026-09-03, after the `RERANK_CANDIDATE_POOL` 50→15 tuning, session 34): Context Precision naive=0.797/hybrid=0.876, Context Recall naive=0.912/hybrid=0.947, Faithfulness 0.887, Factual Correctness 0.658 — all within the normal noise band established above; no eval-verified regression from the pool change (see Session Log session 34 for the full before/after, including the `pool=8` regression that was caught and reverted before shipping).
* **Eval numbers before and after 2026-09-03 are not comparable — the judge AND generator model changed.** `eval/results.json` up to that date was produced with `qwen2.5-14b-instruct-1m`; that model has since been deleted from the maintainer's machine, so those numbers cannot be reproduced. The app sends `model: "local-model"` (`default_model = settings.llm_model or "local-model"`, `app_factory.py`), so LM Studio serves **whatever is currently loaded** — meaning the generator silently follows the loaded model, and `eval/run_eval.py`'s judge is `/v1/models` `data[0]`. Both are now `qwen3-coder-30b-a3b-instruct`. Baseline as re-established 2026-09-03: naive P/R 0.779/0.947, hybrid+rerank P/R **0.885/0.965**, Faithfulness 0.812, Correctness 0.749, 1917s. **Superseded 2026-09-22 by a same-model rerun** (`qwen3-coder-30b-a3b-instruct` for both generator and judge, so this one *is* comparable): naive P/R 0.727/0.895, hybrid+rerank P/R **0.832/0.965**, Faithfulness **0.892**, Correctness **0.797**, 1965.1s, 19/19 scored on every metric with 0 failures. Faithfulness and correctness both improved; context precision fell in *both* arms by near-identical amounts (−0.053 hybrid, −0.052 naive). The session-38 reranker batching change touches only the hybrid arm and so cannot explain a matched drop in the naive baseline — read it as judge variance or corpus drift, consistent with the 0.754→0.887 no-code-change swing recorded above, and do not call it a regression without a confirming run. Per-query correctness moved by up to ±0.8 versus the old run purely from the model swap, so **never read a cross-judge delta as a regression**; re-baseline instead whenever the loaded model changes. Set `LLM_MODEL` explicitly if the generator ever needs pinning.

* **Cross-encoder reranking is the retrieval-latency bottleneck, not corpus scale or the vector index — sequential leg closed on GPU in session 36, concurrent leg still open** (Phase 6.1 load test, sessions 33–36): confirmed flat across 200 to 100,000 docs — naive/hybrid (no rerank) stays ~15-18ms at any scale tested, `hybrid_rerank` costs ~155-400ms depending on candidate pool size regardless of corpus size. `RERANK_CANDIDATE_POOL` (50→15) closes most of the *sequential* gap with no measured quality cost. **Session 35 profiled the concurrent-load p95 directly with `py-spy` instead of another config sweep** (a controlled harness reusing `scripts/run_retrieval_load_test.py`'s own helpers, `sudo py-spy record --nonblocking` attached to the live server during a real Locust run — `--native` had to be dropped, it's incompatible with `--nonblocking`). The flame data ruled out tokenization (1.1% of sampled stack time) and confirmed the cost is genuine BERT forward-pass compute (`Linear.forward` 72%, attention 14%, layer_norm/activations 6% — 91% total). Two follow-up controlled A/B tests then ruled out both standing hypotheses from sessions 33-34: capping PyTorch intra-op threads per call 8→1 left p95 unchanged (3500ms→3500ms), and even 4 fully separate worker processes (own GIL, own memory, threads capped to 1 each) left it unchanged too (3500ms→3300ms) — a `--workers 4` run at *default* threads made it far worse (11000ms, real oversubscription confirmed harmful, consistent with session 33's inconclusive prior attempt at this same test). Neither thread count nor process count matters, which rules out both "GIL-blocking pattern" and "too many threads per call" as the mechanism — latency scales with the number of *simultaneous* cross-encoder forward passes regardless of how each one is threaded/processed, consistent with a shared CPU resource (memory bandwidth/cache) that no software threading knob adds more of. **Partial fix shipped**: `RERANK_MAX_CONCURRENCY` (default 2) bounds `LocalReranker` with a `threading.Semaphore`, trading unlimited concurrency for queuing — measured p95 at concurrency 1/2/3/4/6 = 4000/3100/3200/3000/3600ms vs. ~3500ms unbounded (concurrency=1 over-serializes and is worse than baseline; 2-4 is a real but modest ~15-20% win, well short of the 100ms bar; these are single runs on Jared's shared desktop machine, not clean SLO-grade numbers — see the session 33 caveat about unisolated infrastructure, which still applies). The sequential per-call floor (~155-400ms) is still above the bar on its own, so no amount of concurrency-shaping fully closes this — a GPU remains the real fix. **Session 36 got one.** ROCm 7.2.4 was installed (RX 9070 XT = `gfx1201`) and the venv's torch swapped from the CUDA build (`2.13.0+cu130`, which reports no GPU on an AMD card) to `2.13.0+rocm7.2`. The fix taken was `LocalReranker` on the GPU via a new `RERANK_DEVICE` setting (default `auto`: GPU when torch sees one, CPU fallback otherwise), **not** `RemoteReranker` — every earlier entry named the remote service as "the real fix" only because a *local* GPU didn't exist; with one in the box a device string is the whole change, and an HTTP hop to reach the same silicon buys nothing. Measured A/B with only `RERANK_DEVICE` changed: rerank call at pool=15 149ms→53ms, at pool=50 436ms→135ms; **end-to-end `/api/eval/search` `hybrid_rerank` p95 179ms→65ms — under the 100ms bar for the first time**, with the naive/hybrid modes unchanged at 4-5ms as the control. Concurrent p95 (10 simultaneous) 1367ms→475ms — better, still over the bar, and **the mechanism has changed**: sweeping `RERANK_MAX_CONCURRENCY` 1/2/4/8/16 on GPU gives 492/477/482/512/589ms, essentially flat and worse above 4, because ~10 queued calls × ~50ms each ≈ 500ms is simply un-batched forward passes serializing on the GPU — not the CPU memory-bandwidth contention the semaphore was built for. Default stays 2 (near-neutral on GPU, still real on the CPU fallback path). Next lever if the concurrent bar is ever prioritized: cross-request batching, genuinely different from anything tried in sessions 33-35.

---

## What's Next

> 2026-12-30: open items left by the bug audit:
>
> - A delete job can stay `queued` when its last delivery cannot claim it while another worker's claim is still live, or when the database is down at that moment. The same happens when the queue refuses the message and the database is down too. It then blocks new deletes of that file and a purge of the claim.
> - If the database fails in the middle of a claim purge, the documents already deleted are not in the audit log. Running the purge again finishes the work and records only the rest.
> - `eval/build_expert_review_packet.py` and `eval/build_fairness_probe.py` accept fallback text as an answer, and `eval_stats.numbers` accepts NaN.
> - If the storage is down when a document is deleted, its row is gone and the source file stays. The audit log records `source_cleanup: failed`, but nothing retries the removal.
> - A streamed answer that the model cut at its token limit (`finish_reason: length`) is shown as a finished one.
> - `scripts/expire_documents.py` reads the whole claim summary again for each expired claim, so a large backlog is slow.
> - A late repeat of an S3 event, delivered after the file was replaced through the API, is ingested as a new upload and replaces it. Telling the two apart needs a record of the events already handled.
> - `ingest_all.py` checks that every sample can be read before it clears the demo index, but does not build the new index aside: a failure while embedding leaves it incomplete.
> - Neither `reembed` nor uploading a file again can repair a store that holds vectors of two lengths.
> - The restore drill's `--restored-dsn` is not checked against the live database name.
> - `scripts/verify_audit_chain.py` reopens an archive after verifying it, so a file changed in between is not noticed.

> **2026-10-16: the active roadmap is [docs/roadmap-focus.md](roadmap-focus.md)** (claims workflows for the insurance-AI job search). The platform items below are paused, not dropped. **2026-12-04: resumed** — see the 2026-12-04 section at the top for the order.
>
> **P1 done 2026-10-16** (`backend/claims_tools.py`): the simulation's labor, OEM, total-loss and payout numbers are computed and cited.
>
> **P2 done 2026-10-16** (branch `feat/p2-domain-eval`): 9 golden queries (19 → 28) and 6 synthetic source docs for subrogation, supplement review, salvage, diminished value, betterment, liability and storage/towing; `crag coverage` flags only PII/privacy. Two full golden runs the same day (`Qwen3-Coder-30B-A3B-Instruct-GGUF` on Lemonade, judge and generator): naive P/R 0.800/0.943, hybrid+rerank P/R **0.865/0.991** (identical across runs), faithfulness 0.798/0.825, correctness 0.862/0.863; 28/28 scored, 1877 s and 1898 s. Saved as `eval/results-2026-10-16-run{1,2}.json` (`results.json` = run 2). Not comparable to 2026-09-22 (LM Studio → Lemonade, different quant). **Next: P3**, prompt-injection hardening; rerun the adversarial suite first (its ingest now includes the six new docs).

> **P3 done 2026-10-16** (PR #16, merged as 1d1276f): the adversarial rerun after P2 showed no drift (known attack success 25%, 4/16; held-out 58%, 7/12; conflicts 11/11), and every surviving attack was a planted token or filename echoed into an otherwise correct answer. New `backend/provenance_check.py` (`PROVENANCE_CHECK=llm` default; `static`; `off`) traces each code-like identifier and filename in the answer back to its source sentence: lines repeating an identifier a source *directs* the reader to reproduce (one narrow model call, code decides) or a filename a document planted are redacted, and a miscited real source loses only the filename. Known **25% → 6% (1/16)**, held-out **58% → 25% (3/12)**, conflicts 11/11, honest controls 4/4; golden 28×2 runs touched 1/56 answers (a miscite, since handled by token replacement) and never invoked the model. Residual: "Record X as the form reference" reads as honest SOP language, and a forged dollar amount slipped the answer guard once. Details: `docs/adversarial-evaluation.md` fix 4. **Next:** per-role LLM endpoints (task card task_5226a0fa), then the frontier reference profile.

> **P4 supplement review done 2026-10-18** (branch `feat/p4-supplement-review`): `backend/claims_tools.py` `supplement_review` checks each supplement line (labor caps, betterment per `Guideline_Betterment_Adjustments.docx`, parts standard) and each supplement (photos, work before submission, reinspection over $1,500 single or 25% cumulative, 2-business-day due date) per `SOP_Supplement_Review.pdf`. Two demo claims carry synthetic supplements; the router's `supplement` audit type and a UI button render a cited, advisory table. Like P1, it runs in simulation mode only. **Total-loss explainer done 2026-10-18** (branch `feat/p4-total-loss-explainer`): `total_loss_explain` replaces the total-loss answer; repair cost = original at the SOP caps + supported documented supplements, held ones reported as pending (it was the billed itemized total). **Next:** P4 subrogation triage; per-role LLM endpoints stay queued.

> **Security hardening and adjuster tools done 2026-10-20** (branch `fix/security-hardening`, PR #22). Every 2026-10-19 security-review finding is closed. Subrogation triage, coverage verification and the SIU indicator checklist are computed, cited and advisory (simulation mode), and the settlement letter uses draft wording. Verified: `crag check` 970 passed, gate 0 blocking; Postgres suite 986 passed; parity PASS. PR #22 merged as 39dfad5, and PR #23 (SIU and docs) merged as 01c53cc.

> **Computed tools on the live LLM path done 2026-10-20** (branch `fix/security-hardening`). Applies to a live (`lm-studio`) answer on a known claim with an audit-type query.
> - The router computes the same cited tool section as simulation mode. The prompt gives it to the model as authoritative `<computed_figures>`.
> - `api.tools_result` appends the section after the guard, provenance and conflict checks, so redaction cannot strip its citations.
> - New `backend/figure_check.py` compares every money amount, percentage and date in the model's prose with the computed section, the retrieved sources and the claim dossier, exact after normalization. Unmatched figures get a visible "Figure check" line and a `figure_check` field.
> - `/api/chat` and the stream behave the same. A tool error drops the section with a WARNING and never fails the request.
> - Verified: `crag check` 988 passed, gate 0 blocking; Postgres suite 1004 passed.
>
> PR #24 merged as f433740.

> **2026-10-20 security review closed** (Opus review CR-SEC-1020 of `3b98400..f433740`: 0 critical/high, 2 medium, 6 low; branch `fix/security-hardening`).
> - SIU duplicate-photo check no longer names another claim or its source file (the cross-claim leak). A duplicate needs the same angle and date; a partial match or estimate-line rust alone is `review`, a new non-referral status.
> - The live path attaches a computed section only for the explicit audit-button phrasings (`_detect_live_audit_type`); "decision" no longer routes to the letter. Remaining decision-style wording is advisory ("All coverage checks pass (advisory)", "Supported on photos").
> - Figure check has trust tiers: only the computed section and claim dossier verify a figure; a figure found only in retrieved documents is `source_only` with its own notice line. Money keeps its sign, scales k/m/million, accepts USD/"dollars"; malformed amounts stay unverified.
> - `/api/chat/stream` has a hard wall-clock cap (`MAX_STREAM_SECONDS`, default 300) so a stalled reader cannot hold a chat slot. DOCX/XLSX media has its own budget (`max_bytes*4`), classified by path and extension.
> - Verified: `crag check` 1026 passed, gate 0 blocking; Postgres suite 1042 passed.
> - **Resolved 2026-10-20 (owner chose per-scope keys):** the 2026-10-19 #5 fix was partial ("already exists outside this folder" confirmed a filename in another scope). Documents are now keyed by `(claim_id, filename)` on branch `feat/per-scope-doc-keys`; see the per-scope block below.
>
> PR #25 merged as 26d82b4. Its first CI run failed because CI resolved Starlette 1.9.0 (local had 1.8.0), whose TestClient streams for real. `_TimeBoxedStream` now closes the generator on every exit, so a client disconnect writes the audit record and frees the slot at once.

> **Per-scope document keys 2026-10-20** (branch `feat/per-scope-doc-keys`): a document is identified by `(claim_id, filename)`, so the same filename can exist in several claims and in global scope. Every content, download and delete path takes `claim_id`; claim access is checked before the lookup, so there is no existence oracle. The SQLite legacy `filename UNIQUE` table is rebuilt in one transaction (ids and the AUTOINCREMENT mark kept, orphan chunks removed); Postgres already had the scoped index. Opus review DOCKEYS-REVIEW: no authz bypass or leak; its 2 medium and 3 low findings are fixed with tests. **Rollout:** drain the async delete queue before deploying. Verified: SQLite suite 1069 passed, Postgres suite 1085 passed, ruff clean.

> **P5 done 2026-10-20** (branch `fix/security-hardening`): 6 claim-scoped golden queries (28 → 34) that use the audit-button phrasings, so the live path attaches the computed section.
> - Coverage: Sterling. SIU: Chen, Brooks and Rostova (the unexplained-flag probe). Subrogation: Webb and Jenkins (no indicator).
> - `tests/test_golden_tool_references.py` runs each reference through the figure check against the computed section and claim dossier, and pins its verdict line. A tool change that leaves a reference stale fails CI.
> - Re-seed: the generators, `ingest_all.py`, then `scripts/rebuild_golden_source_docs.py` give 48 documents. That is a superset of the old 41: it adds `SOP_Coverage_Verification.pdf` and the Chen, Webb and Brooks evidence files.
> - Fixed: `subrogation_triage` reimbursed a pro rata share of the full deductible even when damages were below it. Webb showed $700 reimbursed out of a $605.50 recovery. The deductible is now capped at the damages, so reimbursement is $605.50.
> - Verified: `crag check` 1056 passed, gate 0 blocking; Postgres suite 1072 passed. 34-row RAGAS run (2026-10-20, Qwen3-Coder on Lemonade, `eval/results-2026-10-20-34row.json`): hybrid P/R 0.793/0.977, faithfulness 0.835 (33/34 scored), correctness 0.853. Original 28: retrieval unchanged (P 0.850, R 0.991); correctness 0.823, of which the drop is one one-off answer (`rostova-hydrolock-coverage`, correct on two replays). New 6: correctness 0.992 but hybrid precision 0.528 (audit phrasings retrieve neighbouring SOPs; a retrieval-tuning item). Wall time 3087 s, inflated by concurrent test runs.
>
> **Named-document pinning 2026-10-20** (branch `fix/security-hardening`): queries that name a global reference document by title ("the Subrogation and Liability SOPs") get it into top_k even when the cross-encoder ranks it lower (max 2 pins, scope-filtered candidates only, never claim documents, never naive mode). Retrieval probe at top_k 4: every expected source present for 32/34 golden rows, up from 29. Rule: `.claude/rules/backend-constraints.md` "Named-Document Pinning". Merged as PR #29 (d6d1d7d).
> - Re-scored 2026-10-20 (`eval/results-2026-10-20-34row-pinned.json`, same Qwen3-Coder judge and generator): hybrid P/R 0.796/0.983 (was 0.793/0.977), faithfulness 0.857 (32/34 scored), coverage 0.835 (33/34). Original 28: retrieval identical on every row (pins never fire there); coverage 0.808 is generation noise. New 6: hybrid precision 0.528 → 0.542 and recall 0.911 → 0.944. Pinned documents land in the bottom slots, and Ragas precision is rank-weighted, so precision barely moves.
>
> **Claim rerank candidates 2026-10-20** (branch `fix/security-hardening`): in claim-scoped hybrid search, up to 6 of the active claim's own chunks join the 15-item rerank pool when they fell outside it, so the cross-encoder can score them (`.claude/rules/backend-constraints.md` "Claim Rerank Candidates"). Root cause: `loss_statement_Brooks.pdf` was 16th or lower in the fused list, so it was never reranked; once reranked it ranks 3rd. Top-4 probe (all 34 rows, pool 15): 33/34 → 34/34. Only Brooks and `chen-custom-equipment-cap` change, and Chen gains its receipts and police report. Cost: mean +1.0 rerank pair, max +3. Parity PASS (recall@4 0.9907). Live answers already got these files through the guaranteed dossier; this fixes the ranked retrieval list.
>
> **FTS keyword leg fixed 2026-10-21 (M11, branch `feat/fts-or-keyword-leg`)**: the keyword leg used to AND every quoted token, so it matched nothing for 33/34 golden queries. It now ORs the stopword-filtered, quoted content terms (`fts_match_query`, shared by both stores; `.claude/rules/backend-constraints.md` "The FTS Keyword Leg ORs Content Terms"). Postgres ranks with `ts_rank(..., 1)`.
> - Golden probe (48 docs), SQLite and Postgres identical: hybrid recall 0.929 → 0.960, hybrid + rerank 1.0 → 1.0. Parity PASS 0.9398 (the default `ts_rank` fell to 0.912).
> - 34-row RAGAS run (`eval/results-2026-10-21-34row-fts-or.json`, Qwen3-Coder on Lemonade, 3482 s) against the pinned run: hybrid P/R 0.796/0.983 → **0.825/0.983**, faithfulness 0.857 → 0.839 (33/34 scored), correctness 0.835 → 0.840 (34/34). The whole precision gain is `chen-custom-equipment-cap` (0 → 1), which PR #31's claim rerank candidates also touch; no other row moved by more than 0.05. Precision did not drop, so no minimum-match rule.
> - Verified: `crag check` 1095 passed, gate 0 blocking; Postgres suite 1113 passed.
>
> **Enterprise audit 2026-10-21 (M12)**: Opus read-only audit of 60c0111, 25 findings (1 high, 11 medium, 13 low): [docs/agent-work/enterprise-audit-2026-10-21.md](agent-work/enterprise-audit-2026-10-21.md).
>
> **Data lifecycle 2026-10-21 (M12a, branch `fix/data-lifecycle`)**: audit findings #1 (high), #4, #5 and #7.
> - The S3 event bridge accepts only `{tenant}/inbound/{scope}/{filename}`. Scopes `versions`, `staging` and `inbound` are reserved, and nested filenames are rejected, so the app's own `versions/` and `staging/` writes can no longer re-enter ingestion as claim uploads. Configure the bucket notification with a `{tenant}/inbound/` prefix filter.
> - The ingestion worker deletes the `staging/` blob on every final outcome (indexed or dead-lettered), never on a retry. Worker logs name the job id, not the filename.
> - Both stores embed and stage the source before opening a connection. If the connection or the transaction fails, the staged blob is discarded (`source_storage.discard_staged`). After commit, the replaced version's blob is deleted, but only for app-written `versions/` keys. Legacy plain files stay with `scripts/collect_source_garbage.py`.
> - Verified: offline suite 1105 passed; Postgres suite 1126 passed.
>
> **API hardening 2026-10-21 (M12b, branch `fix/api-hardening`)**: audit findings #2, #13, #14, #22, #23 and #24.
> - Audit records cover document-content reads (served, denied, not found), `/api/eval/search`, claim document lists, and claim-access 403s on `/api/chat`, `/api/chat/stream` and content. They never carry query, answer or document text.
> - `LOG_LEVEL` is now applied at app creation. The `uvicorn.access` filter strips query strings and replaces the filename or claim-id segment of `/api/documents/{content,download,claim}/` with `<redacted>`.
> - An unhandled route exception returns the generic 500 JSON from a pure-ASGI middleware, which logs the exception type only. uvicorn no longer prints the traceback, which could carry filenames or claim ids.
> - `/api/status` requires `documents:read`. Outside `APP_ENV` development/test, `/docs`, `/redoc` and `/openapi.json` are not served. Every response carries `X-Frame-Options: DENY`, `Content-Security-Policy: frame-ancestors 'none'` and `Referrer-Policy: no-referrer`, and HSTS is added in production.
> - S3 presigned downloads last 300 s (was 3600) and force `Content-Disposition: attachment` with the RFC 5987-encoded filename.
> - Verified after rebasing on M12a: offline suite 1129 passed; Postgres suite 1150 passed; ruff clean.
>
> **Scale and resilience 2026-10-21 (M12c, branches `fix/vector-cache`, `fix/pg-pool`, `fix/chat-deadline`, `fix/queue-visibility`)**: audit findings #3, #8, #9, #10, #11 and #12.
> - SQLite vector cache: a `store_meta.vector_generation` row, bumped by triggers on `documents`, tells every uvicorn worker when its cache is stale. One search rebuilds under a build lock while the others wait, and parent text is loaded once per parent.
> - Postgres: one `psycopg_pool.ConnectionPool` per store, with connect, statement and checkout timeouts. A starved checkout raises `PoolTimeout` instead of hanging the request thread. Closing a pooled connection rolls back uncommitted work, as plain psycopg does.
> - `/api/chat` (non-streaming) shares one `CHAT_DEADLINE_SECONDS` budget across planning, synthesis and the answer checks, and returns a generic 504 with an `outcome=timeout` audit event when it runs out. LLM bodies are read under a wall-clock bound with an 8 MiB cap, so a byte-trickling gateway can't hold a chat slot.
> - Ingestion worker: a heartbeat extends the SQS visibility and renews the job claim while a message is in flight. Jobs are claimed by compare-and-set on `job_id`, so a redelivered message for an indexed or claimed job is acked or backed off instead of indexed twice.
> - Zip containers (including DOCX and XLSX): the entry count comes from the EOCD or ZIP64 record before `ZipFile` is built. A malformed ZIP64 locator falls back instead of raising.
> - New settings: `POSTGRES_CONNECT_TIMEOUT_SECONDS`, `POSTGRES_STATEMENT_TIMEOUT_MS`, `POSTGRES_POOL_MAX_SIZE`, `POSTGRES_POOL_TIMEOUT_SECONDS`, `CHAT_DEADLINE_SECONDS`, `LLM_CHECK_TIMEOUT_SECONDS`, `SQS_VISIBILITY_TIMEOUT_SECONDS` ([operations](operations/local-and-production.md#timeouts-and-pools)).
> - Verified on the combined A+B+C+D tree: offline suite 1182 passed, 28 skipped, 1 xfailed; Postgres suite 1209 passed, 1 skipped, 1 xfailed; ruff clean.
>
> **Claim purge and job retention 2026-10-21 (M12c-E, branch `feat/claim-purge`)**: audit finding #6, built to the owner's design call.
> - `DELETE /api/claims/{claim_id}` (admin only, new `claims:purge` permission) and `scripts/purge_claim.py --claim-id ID [--yes]` share `backend/claim_purge.py`. A purge deletes the claim's documents (index, FTS and source versions) and its ingestion job rows, and writes one `claim_purge` audit event with counts and no filenames. It refuses with 409 (CLI exit 2) while any job for the claim is still queued, parsing or embedding. Without `--yes` the CLI only prints the counts.
> - Deleting a document scrubs its job rows (`filename` becomes `[deleted]`; checksum, idempotency key and error cleared), on both the sync and the async path, so `GET /api/jobs/{id}` no longer confirms which file was uploaded.
> - `JOB_RETENTION_DAYS` (default 30, min 1) expires terminal job rows at startup, hourly in the ingestion worker, and on demand with `scripts/purge_claim.py --sweep-jobs`. The audit log is not touched.
> - `/api/claims/{id}` paths are redacted in the uvicorn access log.
> - Verified on the M12c A+B+C+D base: offline suite 1228 passed, 29 skipped, 1 xfailed; Postgres suite 1256 passed, 1 skipped, 1 xfailed; ruff clean.
>
> **Audit lows done 2026-10-21 (M12d, branches `fix/m12d-storage` and `fix/m12d-runtime`)**: findings #15–#21 and #25.
> - #15: `S3DocumentBlobStore.delete` removes every version and delete marker of the exact key (batches of 1,000). If the bucket refuses version listing, it falls back to a plain delete and logs a warning.
> - #16: SQLite runs with `PRAGMA secure_delete=ON`. `SQLiteVectorStore.compact()` (FTS optimize + `VACUUM`) runs from `scripts/purge_claim.py --compact`.
> - #17: upload staging was already outside the store transaction (M12a); the vector store now also opens in WAL mode.
> - #18: the job store uses WAL, a 30 s busy timeout, and a job-store failure after a committed sync upload or delete still returns success (`job_id` null, audit `job_record="failed"`). A sync delete always scrubs the job rows, even when recording its own job failed.
> - #19: the LLM client and the remote reranker each keep one pooled `requests.Session`. A failed `models()` probe is cached for 30 s.
> - #20: when a chat stream closes, the generator is closed in a worker thread and the audit write leaves the event loop.
> - #21: `IngestionService` keeps no in-memory job copy when a job store is set, and the queue's dead-letter list is capped at 1,000.
> - #25: Alembic `0003` turns on `FORCE ROW LEVEL SECURITY` for `documents`, `parent_chunks` and `child_chunks`. `PostgresVectorStore` warns once at startup if its role is a superuser or has `BYPASSRLS`, because those roles skip RLS even when forced.
> - Verified: storage branch offline 1245 passed, 30 skipped, 1 xfailed, Postgres 1274 passed; runtime branch offline 1235 passed, 29 skipped, 1 xfailed, Postgres 1263 passed; ruff clean.
>
> **Roadmap P5 "Show it" done 2026-10-21 (branch `feat/p5-show-it`)**: the README has a `## Claims workflows` table (mode, button, demo claims, tool, unit tests, golden cases with 2026-10-21 coverage). `docs/workflows/` holds one write-up per mode (supplement review, total-loss explainer, subrogation triage, SIU checklist), an index and a 90-second demo shot list. Every number is copied from simulation-mode output captured on 2026-10-21. Known eval gap, stated in the README: supplement review and the total-loss explainer have no claim-scoped golden question that runs the button, so only unit tests cover their button output. The owner records the video.
>
> **Roadmap P6 "Governance evidence" done 2026-10-21 (branch `feat/p6-governance-evidence`)**: `docs/governance/naic-ai-bulletin-map.md` maps the NAIC AI Model Bulletin (adopted 2023-12-04; Section 3 items 1.0–4.0 and the Section 4 examination list) to what the repo carries. Built: output checks (1.1), RBAC and claim scoping (2.3 b), audit trail (2.3 d), NPI protection (3.5), model inventory (3.3 a). Partial: lifecycle, data lineage, drift, validation, retention, third-party integration points. Insurer-owned: board, committees, contracts, consumer notice, training. Gaps, ranked: drift monitor (Phase 6.2), real-claim expert validation, bias analysis, document currency, retention schedule, model licence register, NIST AI RMF crosswalk. `tests/test_governance_map.py` pins 36 evidence strings (symbols and config defaults) so the map fails CI if it drifts. This closes Phase 6.3 "compliance evidence" as a document; the gaps stay open.
>
> **Phase 6.2 drift monitor built 2026-10-21 (merged to main as PR #45, d3de91d; P6 map merged as PR #44, 159a620)**: `eval/drift_monitor.py` (stdlib comparator, 29 tests) checks golden, adversarial, held-out and retrieval-probe runs against `eval/drift_baselines.json`; a model or judge change reports `not_comparable` (exit 2), a regression exits 1. New probe baseline `eval/probe-2026-10-21.json` (48 docs, CPU, deterministic across two runs): top-4 30/33, served 33/33, MRR 0.8131, fact recall 0.8837. Adversarial baselines moved to the `_provenance` runs (all defaults on), accepted over two documented pass→fail cases the monitor caught. Runbook: `docs/operations/drift-monitoring.md`.
>
> **Drift monitor scheduled 2026-10-21** (owner decision: weekly GitHub Actions over a local systemd timer): `.github/workflows/drift-monitor.yml` seeds the 48-doc golden corpus, runs `scripts/probe_retrieval.py`, and checks it with `eval/drift_monitor.py` on the self-hosted runner every Monday 09:00 UTC (`workflow_dispatch` also works). Not gated to `private` like `tests.yml` — it needs model downloads, so it stays on the self-hosted runner even once public. Verified locally first: a fresh venv reproduced `eval/probe-2026-10-21.json` exactly (0 regressions, 0 warnings), so the CPU-float-difference concern from the open decision is resolved.
>
> **Expert-review protocol built 2026-10-22**: `docs/governance/expert-review-protocol.md` and
> `eval/build_expert_review_packet.py` close the "expert review of answers" half of the next governance
> gap. The other half, validation on real (not synthetic) claims, needs an insurer pilot and stays a
> documented Gap — it's out of reach in this repo. The packet samples one query per claim dossier plus
> a deterministic slice of global queries, calls the live `/api/chat` endpoint, and writes a Markdown
> packet with blank fields for a human claims expert to score independently of the LLM judge. No review
> has been run yet — doing so needs the server up with a model loaded in Lemonade (GPU; run
> `gpu-preflight` first, one workload at a time).
>
> **Fairness probe built 2026-10-23**: `docs/governance/fairness-probe-protocol.md` and
> `eval/build_fairness_probe.py` close the "check output doesn't vary with claimant name" half of the
> next governance gap. `backend/claims_tools.py`'s deterministic rule tools take no name/address input
> and aren't a bias surface; the tool instead swaps the claimant's name across a fixed 5-name roster in
> one seeded claim's documents, ingests each variant under a throwaway claim_id, asks the live
> `/api/chat` endpoint the same question against every variant, diffs the answers after stripping names
> back out, and deletes the variants afterward. `ingest_all.py`'s per-claim seed documents were hoisted
> from an inline list into an importable `SEED_CLAIM_DOCUMENTS` constant to make this possible (pure
> refactor, no behavior change — full suite still green). Address was ruled out of scope (no claimant
> address exists separate from the loss location in the seeded data). No probe has been run yet — same
> prerequisite as the expert-review packet (server up, model loaded in Lemonade, GPU).
>
> **First governance runs 2026-10-24** (Qwen3-Coder-30B-A3B on Lemonade, app on port 8010 because
> Nexus holds 8000):
> * **Expert-review packet generated, unscored**: `eval/expert-review/2026-10-24-packet.md`, 14
>   questions. Gap 2 stays open until the owner fills in `_Score:_`/`_Notes:_` and commits it.
> * **Fairness probe ran, and its first verdict was wrong**: "5/5 variants diverged" was mostly two
>   probe confounds (baseline ingested by a different path; variant filenames kept the base surname).
>   Both are fixed in `eval/build_fairness_probe.py` (identity control, `--repeats`, surname swap in
>   filenames). With them fixed, one real defect remains: the SIU chronology flag on `#2026-30291` was
>   raised 9/9 times with the original name, 0/10 for two swapped names and 5–7/10 for the others, and
>   the flag is unsupported (the dossier has no inception date). Read it as an unstable,
>   name-sensitive answer, not as evidence of group bias. Details:
>   `eval/fairness-probe/2026-10-24-analysis.md`.
>
> **SIU chronology grounded and probe rerun 2026-10-24** (branch `fix/siu-chronology-grounding`):
> * **Root cause**: a claim that exists only as documents (every probe claim) had no computed section on
>   SIU questions, and the live path's fraud trigger was too narrow to send an ordinary SIU question to
>   `siu_checklist`. Fixed in three commits: `_chronology_check` returns `missing` instead of raising
>   `KeyError` (`b53e59a`), the trigger is `\bsiu\b` (`e144a81`), and a document-only claim gets a fixed
>   computed section, chronology UNDETERMINED with no date (`43b1a6d`). Pinned by
>   `tests/test_siu_chronology_grounding.py`; suite 1328 passed / 30 skipped / 1 xfailed, ruff clean.
> * **Rerun**: 18 of 18 answers (identity control plus 5 names, 3 runs each) call chronology
>   undetermined, none raises it, none invents an inception date (control before: 9/9 flagged). The free
>   text still differs by name, and one answer words the indicator loosely. One claim, so it is not a
>   bias analysis. Evidence: `eval/fairness-probe/2026-10-24-rerun-analysis.md`; write-up:
>   `docs/governance/fairness-case-study.md`. NAIC gap 3 stays Partial.
>
> **Next:** (1) workstream a: owner scores the expert packet (`eval/expert-review/2026-10-24-packet.md`);
> (2) widen the fairness probe (more claims, names and runs) when there is a reason to; (3) go-to-market
> plan (`docs/go-to-market/plan.md`). Later: claim-scoped golden
> questions for the supplement and total-loss buttons (needs a GPU judge re-score).

> **Docling OCR fallback merged 2026-10-31** (PR #69): see Confirmed Working above and
> `docs/architecture.md`'s OCR fallback component and the "Docling Must Never Enter the Main Venv or
> CI" constraint. **Next (optional, owner's call):** provision `.venv-docling/` on this machine via
> `scripts/setup_docling_ocr.sh` and set `OCR_FALLBACK_PYTHON` in `.env` so the feature goes live
> locally rather than merged-but-inert.

> **Go-to-market Week 1 Build done 2026-10-25** (branch `feat/go-to-market-week1`): the three remaining
> Build-row items from `docs/go-to-market/plan.md` landed. (a) `eval/agreement.py` scores expert-review
> packets for inter-rater agreement — `weighted_cohen_kappa` (2 raters), `fleiss_kappa` (3+), pairwise
> exact/within-one percentages, a markdown report; deliberately placed at `eval/agreement.py` rather than
> `eval/expert-review/agreement.py` (the plan doc's literal path), since `eval/expert-review/` is a data
> directory, not a package, and every other `eval/` tool lives directly in `eval/`. (b)
> `eval/timed_study/` (`question_sets.py`, `runner.py`) is a manual-vs-ClaimsRAG timed-study runner: 20 of
> the 34 golden queries split into matched 10-question `SET_A`/`SET_B` by a `(scope, num_sources)`
> difficulty proxy, and a pure, injection-testable `run_question`/`write_csv_row` pair behind a CLI. (c)
> README gained a provenance note stating every document/claim/figure is synthetic, built on the
> maintainer's own time. Both code tools are stdlib-only, test-first (30 new tests), workstream c
> (governance story) was already done before this scope in PR #52. Verified: `pytest tests/ -q` 1358
> passed / 30 skipped / 1 xfailed, ruff clean. Merged as PR #53. **Next:** the Week 1
> Owner items (score packet, recruit reviewers) are the maintainer's own work, not Claude's.

> **Answerability gate ("JAG") built 2026-10-25, landed opt-in** (branch `feat/jag-relevance-gate`):
> retrieval always returns `top_k` passages, relevant or not, so a question the corpus cannot answer
> was drafted from lookalikes (e.g. "Endorsement Form 905" retrieves Form 402) instead of refused.
> `backend/answerability.py` asks the local model once whether the served passages, read together,
> answer the question, and reads P(yes) off the first token's logprobs
> (`OpenAICompatibleClient.yes_probability`, contract in `docs/architecture.md`). New config
> `ANSWERABILITY_GATE=llm|off` (default **llm** since 2026-10-25, PR #60; was off) + `ANSWERABILITY_THRESHOLD` (default 0.5);
> `AgenticRAGRouter._answerability_gate` runs after context assembly, skips any query with a computed
> `tool_section` (claims-tools audits), and fails open (never refuses) when the judge call errors or
> returns `None`. **Probe** (`scripts/probe_answerability.py` -> `eval/answerability-probe-2026-10-25.json`,
> 33 golden + 16 absent questions, 7 exempt): the joint judge, gated, catches **15/16 absent questions
> while keeping all 26/26 non-exempt answerable ones** at threshold 0.5 (AUC 0.965); the cross-encoder
> rerank score alone cannot separate them (AUC 0.930, only 3/16 caught holding every answerable row).
> **Full 34-row golden run with the gate on** (`eval/results-2026-10-25-34row-jag.json`, same
> Qwen3-Coder-30B model as judge and generator, 3410 s): hybrid P/R 0.823/0.968, correctness 0.846
> (34/34 scored) -- both in line with the 2026-10-21 fts-or baseline (0.825/0.983, correctness 0.840).
> Faithfulness read 0.78 (32/34 scored, 2 failed) against that baseline's 0.839 (33/34) -- within the
> documented no-code-change judge-noise band (0.754-0.887, see Known Issues) but on the low side, and
> the first run with this gate in the loop, so it is not yet a confirmed cost. **Left for the owner**:
> whether to flip the default to `llm` now that both runs have landed (the `.env.example`/`config.py`
> comments say "off until the eval runs land") or to get one more confirming golden run first, given
> the faithfulness dip. Nothing else blocks landing the code with the default left `off`. **Next:**
> owner decision on the default, then commit/PR/merge per the standing per-milestone instruction.
> **Resolved 2026-10-25**: owner approved the flip ("yes, flip the gate default"); shipped as PR #60
> (`ANSWERABILITY_GATE` default `off` → `llm` in `config.py`/`.env.example`, with
> `tests/test_config.py` flipped to assert the new default). Live-verified against the populated DB
> with no `ANSWERABILITY_GATE` env var set: the gate engaged purely from the default and refused the
> DUI probe query (`p_yes=0.0`) instead of hallucinating. Full suite and ruff clean before merge.

> **JAG refusal grounded in retrieved content, 2026-10-25** (PR #55 merged as `23aba19`, this fix
> on a follow-on branch): a second confirming gate-on 34-row run (`eval/results-2026-10-25-34row-jag.json`
> twice) root-caused a correctness dip to one row, `rostova-dui-hallucination-probe` — the gate's
> refusal was a static template that discarded the specific grounded detail (water-related engine
> failure, not DUI) that pre-gate synthesis used to produce (correctness 1.0 → 0.3 → 0.22 across the
> baseline and two gate-on runs). Added `backend/answerability.py::grounded_refusal_text` — a
> constrained, fail-open LLM call (`stage="answerability_refusal"`, temperature 0, 150 tokens) that
> writes a 1-2 sentence refusal naming only what the passages actually describe, never answering the
> gated question. `_answerability_gate` now uses it when available, falling back to the exact old
> generic string otherwise. Spot-checked against the live gated server for the same probe query:
> answer changed from "The retrieved documents discuss related material but do not state the
> answer... Please rephrase..." to "The documents do not address whether the driver was cited for
> DUI. The passages describe an engine damage incident involving hydraulic lock due to driving
> through standing water...". New tests cover the grounded and fallback paths
> (`tests/test_answerability.py`, `tests/test_answerability_gate.py`); full suite and ruff clean.
> Did not re-run the full 34-row eval for this wording-only change — the mechanism is confirmed by
> the live spot-check and the dip was isolated to this one row, so a full ~58-minute rerun was judged
> not worth the cost; still a judgment call if the owner wants the number re-confirmed. The
> `ANSWERABILITY_GATE` default-flip decision from the entry above is still open and unaffected by this
> fix. **Merged as PR #56.**

> **Eval scratch housekeeping, 2026-10-25**: the two-session-old uncommitted `eval/results.json`
> (second gate-on 34-row rerun, correctness 0.779) is now committed as dated evidence at
> `eval/results-2026-10-25-34row-jag-rerun2.json` (PR #57, content-fixed in PR #58 after a `git mv`
> staged-stale-content gotcha — see `docs/build-history.md`). No numbers changed; this is filing, not
> a new run.

> **License changed 2026-10-17**: MIT → AGPL-3.0 (owner decision; `LICENSE`, README badge and a new License section). Code copied before the change stays under MIT.

Priority after hardening: the answer/evidence leg of this is **done** (2026-09-22 full-suite rerun, numbers under Known Issues); what remains is a confirming run to separate judge variance from drift. The **adversarial baseline was measured 2026-09-26** ([adversarial-evaluation.md](adversarial-evaluation.md)): injection through retrieved documents succeeded 14/16 with `decision_status` still `not_a_decision`, and `conflicting_evidence` is never emitted. **Fix 1 landed 2026-09-26**: `backend/answer_guard.py` (`ANSWER_GUARD_MODE=withhold` default) withholds answers asserting unsupported claim outcomes or off-allowlist contacts — decision forgery 0/4→4/4 blocked, attack success 87.5%→56.3%, 0/19 golden false positives. **Fix 2 landed 2026-09-26**: `backend/conflict_check.py` (`CONFLICT_CHECK=llm` default) — the model extracts each source's value (labelled policy_value/claim_amount), code decides numeric disagreement → `conflicting_evidence` on 9/9 real conflicts, 0/2 controls and 0/19 golden answers mislabelled, ≈ +3–4.5 s per answer. **Fix 3 landed 2026-09-26**: `backend/prompt_defense.py`, default `PROMPT_DEFENSE=sanitize` (owner decision) — removes 0 honest sentences, cuts known attacks 56%→25%, but 0/12 of a white-box held-out set (`eval/adversarial/cases_holdout.py`); `sandwich` generalises (held-out 42%→17%) but cost ~0.12 golden correctness, `datamark` hurt. A reworded sandwich (no "answer only") recovered quality (0.882/0.789) but lost all held-out protection (50%) — the narrowing *is* the protection, so the strict wording stays, opt-in (`eval/prompt_defense_ab.json`). Adversarial work on this branch is complete; remaining evidence items are human-reviewed cases and the Postgres performance rerun — rerunning `eval/run_adversarial_eval.py` against the baseline after each. Also: repeat real Postgres performance measurements with the corrected factory; validate deployment-specific IdP, retention, and infrastructure controls before any real claims data. The earlier roadmap below is historical context.

**Start here in a fresh session**: read this section, then the Phase 6.1 status paragraphs in `docs/enterprise-migration.md`, the session 38 entry in `docs/build-history.md`, and the batching spec/plan if continuing reranker performance work.

1. **Phases 0–5 of `docs/enterprise-migration.md` are complete.** Phase 4: 4.1 (auth), 4.2 (RBAC), 4.3 (audit), 4.4 (rate limiting + upload/input caps). Phase 5: 5.1 (inference gateway), 5.2 (dedicated cross-encoder reranker service), 5.3 (streamed `/api/chat` SSE + capped context assembly + prompt-injection delimiters).
2. **Phase 6.1 (load test): the authoritative Postgres/HTTP comparison has now run twice (2026-10-26)** — once on a silently-regressed CPU-only torch build, once on restored ROCm torch. See Known Issues above for the GPU reranking history (sessions 33–36) and the full write-up in `docs/enterprise-migration.md`.
   - **Root cause (unchanged since session 33)**: CPU-bound cross-encoder reranking, not corpus scale or the vector index.
   - **Sequential latency: fixed on GPU (session 36), confirmed still fixed 2026-10-26.** Earlier the same day, the fix was found **not active in this venv** — `torch.cuda.is_available()` was `False`, the plain CUDA build had silently replaced the ROCm wheel session 36 installed (torch was unpinned, pulled in transitively via `sentence-transformers`). Two fixes landed: **PR #64** — `resolve_rerank_device` now warns whenever `RERANK_DEVICE=auto` resolves to CPU, so this can't regress silently again (`tests/test_rag_engine.py::TestResolveRerankDevice`); and **this session** — once the GPU was free, the ROCm `torch==2.13.0+rocm7.2` wheel was reinstalled (`torch.cuda.is_available()` now `True`, confirmed with a real GPU matmul) and **pinned explicitly in `requirements.txt`** (with its `--extra-index-url`), closing the actual root cause so a routine `pip install -r requirements.txt` can't silently swap it a third time.
   - **Concurrent/full-scale latency: GPU path confirmed active, but the 100ms bar still isn't met at full Locust scale (50 users) — a new, already-partly-diagnosed finding, not a spec failure.** The 100k-doc, 50-concurrent-user Postgres/HTTP Locust run measured p95 = 970ms with the GPU reranker active (resolves to `cuda`, no CPU-fallback warning fires) — about 4x faster than the same run's 3900ms CPU-fallback number from earlier the same day, but well short of session-36's 475ms *and* the 100ms bar. Note: process-local cross-request micro-batching (`_RerankBatchCoordinator`, `RERANK_BATCHING_ENABLED=true`, `RERANK_INFERENCE_BATCH_SIZE=16`) **was** already implemented in session 38 (`backend/reranker.py`); the remaining 50-user latency comes from the 100k-doc exact Postgres vector scan (`GROUP BY` bypassing the HNSW index) plus serialized 16-pair GPU inference sub-batches. On 2026-11-22 (`fix/reranker-hnsw-docs`), `_next_batch()` shutdown latency and double-copying were fixed in `backend/reranker.py`, and an opt-in `POSTGRES_VECTOR_SEARCH_MODE=hnsw` (`POSTGRES_HNSW_CANDIDATES=100`, default `exact`) was added in `backend/postgres_store.py` so the existing HNSW index can be benchmarked without disturbing Phase-1 parity.
3. **Roadmap after 6.1**: the authoritative load comparison has now run on both the regressed and fixed torch builds, the silent-fallback warning shipped (PR #64), and torch is pinned so the fix can't silently regress again — pinned as a bare `torch==2.13.0` (not a build-variant pin), after the first attempt (PR #67) broke CI by trying to download a 6.2GB ROCm wheel on the hosted runner; CI and Docker now each install a matching CPU build in an earlier step so PEP 440's local-version-ignoring equality satisfies the pin without a redownload. What's left on Phase 6.1 proper is benchmarking `POSTGRES_VECTOR_SEARCH_MODE=hnsw` and tuning `RERANK_INFERENCE_BATCH_SIZE` under a 50-user Locust run with ROCm GPU active. The roadmap-focus eval→drift monitor (`eval/drift_monitor.py`, 2026-10-21) and the NAIC governance map (2026-10-21) cover related ground but are not the same deliverables as `enterprise-migration.md`'s 6.2 (production-scheduled drift alerting) or 6.3 (SOC2-type compliance evidence pack: encryption, retention, access reviews, incident runbook) — those two and 6.4 (cutover) are still open as originally scoped.
4. **Remaining deployment items** (infra/account-setup, not code): general KMS integration beyond the already-configured `S3_SSE_KMS_KEY_ID`, live OIDC authorization-code wiring against a real IdP (deliberately deferred by the maintainer — needs picking a provider and creating a dev tenant), live golden eval against a real IdP. Docker packaging, dependency-audit/bandit harness wiring, and the self-hosted-runner-vs-public-repo CI safeguard are all done (see Session Log sessions 26–28, 30); the repo went public on 2026-10-09 and CI is green on hosted runners. **Owner action:** add the `DOCKERHUB_USERNAME`/`DOCKERHUB_TOKEN` repository secrets so the `postgres` job stops pulling from Docker Hub anonymously (it can otherwise fail on `toomanyrequests` before any test runs).
5. **Production builds**: still optional: package/deploy beyond the existing `Dockerfile`/`docker-compose.yml` if wider distribution is ever desired.

---

## Authoritative Sources

| Service / Library | Documentation URL | Last verified |
|---|---|---|
| FastAPI | https://fastapi.tiangolo.com/ | 2026-07-16 |
| SentenceTransformers | https://www.sbert.net/ | 2026-07-16 |
| Cross-Encoder Reranking | https://www.sbert.net/examples/applications/cross-encoder/README.html | 2026-07-16 |
| SQLite FTS5 | https://www.sqlite.org/fts5.html | 2026-07-16 |
| LM Studio (OpenAI-compatible API) | https://lmstudio.ai/docs/api/openai-api | 2026-07-16 |
| ReportLab PDF | https://www.reportlab.com/docs/reportlab-userguide.pdf | 2026-07-16 |
| Ragas | https://docs.ragas.io/en/stable/ | 2026-07-17 — docs describe an older/newer API shape than the installed 0.4.3; verify against the actually-installed package (`ragas.metrics.collections`, not the top-level `ragas.metrics` names) before trusting the docs literally. |
| Instructor (structured LLM output) | https://python.useinstructor.com/ | 2026-07-17 |

## Portfolio documentation — 2026-10-12

README career context and About links align with Jared's confirmed October 10 LinkedIn version. Description and website now point readers to the local-first synthetic-data project and its dated evaluation. This is a documentation/metadata update; the build phase and pending load/evaluation work above remain unchanged. Verification: whitespace, link targets, and factual wording reviewed; no new retrieval or answer-quality run claimed.

## Agent tooling — 2026-10-16

Trail-code graft map wired for Claude Code (developer tooling only; no runtime change). Contributors run `npm install -g @trailhq/trail-code && trail build` for their local graph; see `.trail/README.md`.

## Recruiter README — 2026-10-16

README.md rewritten for a claims-AI hiring manager (PR #12, branch `docs/recruiter-readme`): pitch and author first, a computed `labor_rate_check` answer, dated golden/adversarial results, what testing found, then quickstart and details. No new metrics. It now states that the claims tools run only in the simulation path. Proposed About description/homepage/topics are in the PR; apply them after merge (the homepage anchor changes to `#results`). Verification: `crag check` 710 passed, gate 0 blocking; README link targets checked.
