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

## Documentation for every release

Review all tracked documentation before each release, including patches. Run `git ls-files '*.md'` to list it and compare the code with the previous tag. Update every guide affected by a change. Keep dated experiments, old release notes and original plans intact. Link readers to current results where older numbers could cause confusion.

1. Preview the workflow examples at phone and desktop widths. Check the README, setup commands, screenshots, demo, examples and limitations against the build. Confirm that the data, models, sample sizes and dates match the published reports. If results come from an earlier version, say so.
2. Review contributor instructions, API and MCP guides, configuration examples, workflows, architecture, security, governance and operations. Check the commands on the platforms you can run. Record any checks you couldn't run.
3. Put the release version first in the README, current state and release notes. Append a `## Release vX.Y.Z` section to the build history. Record what changed, which documents you checked and any outstanding work.
4. Use the Humanizer skill on all new and revised prose, including GitHub fields. If the skill isn't installed, apply the same review by hand. Use plain words, show a concrete example and cut repetition. Preserve commands, citations and measured limits.
5. Update `docs/release.json` with the title, version, repository description, homepage and topics. Check the public case study, social preview and release links. Update the GitHub About fields if they changed.
6. Run `./run release vX.Y.Z --docs-only` with the intended version. This offline check catches stale version references and missing local README files. It can't tell whether the text still describes the code. Include the documentation review in the release PR.
7. After merging, run the dry run below. It checks the published GitHub fields against the reviewed values and compares the local documentation and assets with the target commit. After publishing, verify the public README, release title, notes and tag.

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
The default title comes from `docs/release.json`. Run the command with an account that can publish releases.

## The container image

Publishing the release starts `.github/workflows/release-image.yml`. There is no extra command. About half an hour later the release has a signed image with an SBOM at `ghcr.io/jf1shh/claims-rag:<version>`. Follow it with `gh run list --workflow release-image.yml --limit 3`, then run the commands in [verify-release-image.md](operations/verify-release-image.md) once.

If the run fails, no version tag was published. Re-run it from the Actions page, or use `gh workflow run release-image.yml --ref vX.Y.Z`. A fix to the workflow itself needs a new version, because a release runs the workflow file from its own tag. A published version is never overwritten.

**Set the visibility once, before the first image.** GitHub gives a package created by a workflow the visibility of its repository. This repository is public, so the first push would create a public package, and GitHub does not allow a public package to become private again. The workflow stops before building until one of these is done:

- **Public**, so anyone can pull and verify: `gh variable set RELEASE_IMAGE_VISIBILITY --body public`.
- **Private** (the default when the variable is unset): create the package from your own account, where new packages start private.

  ```bash
  gh auth refresh --scopes write:packages
  gh auth token | docker login ghcr.io -u jf1shh --password-stdin
  docker pull hello-world
  docker tag hello-world ghcr.io/jf1shh/claims-rag:bootstrap
  docker push ghcr.io/jf1shh/claims-rag:bootstrap
  ```

  Then open the package's settings on GitHub, check that it says private, and under "Manage Actions access" add `claims-rag` with the Write role. Each customer needs a token with read access to the package.

Signing writes the repository, tag, commit and image digest to Sigstore's public log for both choices.

## Required review checks

- Apply the [standing claims language rule](../CLAUDE.md#standing-rule-for-claims-language) to every public surface. Check the app, examples, recordings and captions. Confirm that rate differences stay advisory and that any policy terms have a source.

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
