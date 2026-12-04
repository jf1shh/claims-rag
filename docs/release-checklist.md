# ClaimsRAG Foundation Release Checklist

## Required automated verification

Run from the repository root using the supported local environment:

```bash
.venv/bin/python -m pytest -q
ruff check .
.venv/bin/python scripts/run_foundation_gates.py --mode gate
.venv/bin/python eval/parity_runner.py
.venv/bin/python -m compileall -q backend app_factory.py config.py
```

Record the actual output and exit code for every command. Do not state that CI is green until the workflow has completed successfully. CI (`.github/workflows/tests.yml`) runs both jobs on GitHub-hosted `ubuntu-latest` runners while the repository is public, with model downloads disabled — reproduce locally with an empty `HF_HOME` and `HF_HUB_OFFLINE=1` before trusting a green local run. Check results with `gh run list --workflow tests.yml --limit 3`. A `postgres` job that fails in its "Start Postgres" step on `toomanyrequests` is Docker Hub's anonymous pull limit, not a code failure (set the `DOCKERHUB_USERNAME`/`DOCKERHUB_TOKEN` secrets). See `docs/operations/local-and-production.md` → "CI".

## Publishing a release

Release notes live in `docs/releases/<version>.md` and are merged to `main` with the release's last PR.
Then, from the repository root on a machine where `gh` is signed in:

```bash
./run release v2.2.0 --dry-run   # every check, nothing published
./run release v2.2.0             # asks once, then publishes
```

It fetches `origin/main` and releases that exact commit, refuses when the tag or the release already
exists, refuses when any CI check run on that commit is unfinished or not green (`--skip-ci-check`
overrides), and reads the notes from `docs/releases/<version>.md` (`--notes FILE` for another file).
The title is `ClaimsRAG <version>`. Cloud agent sessions cannot publish (403 on the release API, tag
pushes blocked), so the maintainer runs this.

## Required review checks

- Approved design and implementation plan are linked.
- No real claims files, secrets, databases, model caches, or logs are committed.
- P0 isolation, input validation, evidence grounding, and migration checks pass.
- Every material answer claim can be connected to evidence IDs.
- Responses default to `not_a_decision` and identify human action requirements.
- When prompts, the answer guard, the conflict check or `PROMPT_DEFENSE` change, re-run
  `eval/run_adversarial_eval.py` (known and `--cases-module eval.adversarial.cases_holdout`) and
  `eval/golden_guard_check.py`, and compare against `docs/adversarial-evaluation.md`. A lower attack
  rate that costs golden answer quality needs an explicit owner decision.
- Configuration has safe development and explicit production behavior.
- `/health/live` works when model services are unavailable.
- `/health/ready` reports dependency failure without leaking internals.
- Documentation and `.env.example` match the implemented commands/settings.
- Deferred findings have an owner, reason, and review date.

## Production-readiness boundary

This foundation is not a production authorization for autonomous claims adjudication. Phases 1–2 of the enterprise migration plan (Postgres + pgvector data plane with tenant RLS, and S3-compatible durable object storage) are implemented and verified as of 2026-08-29, but before a company loads real claim data it must still complete the remaining phases: authentication, authorization, audit, asynchronous ingestion, operational, and compliance (see `docs/enterprise-migration.md`). The default development profile remains SQLite + local filesystem.
