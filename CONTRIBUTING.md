# Contributing to ClaimsRAG

## Before changing code

1. Read `IDENTITY.md` and `CONTEXT.md`.
2. Read the approved design in `docs/superpowers/specs/` and the relevant plan task.
3. Read `CLAUDE.md` and `SECURITY.md` when touching routes, storage, providers, or uploaded content.
4. Write a failing test for the behavior being changed.
5. Keep changes scoped to the approved task.

## Verification

Run focused tests first, then the same steps as CI's `pytest-linux` job in one command:

```bash
./run check                 # ruff, foundation gates, tests, parity (model downloads off, like CI)
./run check --quick         # ruff and tests, stop at the first failure
./run check --postgres      # also CI's postgres job, in a throwaway pgvector container (Docker)
```

From any shell: `./run` is a file, not shell syntax, so fish works as well as bash. On Windows use
`.\run.ps1 check` (PowerShell) or `run.bat check` (cmd). The logic is in `scripts/tasks.py`
(`./run --help`). `tests/test_ingestion_load.py`'s throughput floor is a known flake on a busy machine
(`tests/known_flakes.json`).

Report the commands actually run and their output; do not claim CI is green based on local intent.

## Pull requests

- Explain the user-facing or operational reason for the change.
- Link the relevant specification and plan task.
- Include security and privacy impact.
- Identify new or changed API/data contracts.
- Include test and evaluation evidence.
- Call out any changed model, embedding, prompt, migration, or tenant behavior.
- Do not include secrets, proprietary claim documents, generated databases, or uploaded files.
- This is a solo-maintained repository where the maintainer directs an AI coding agent for most implementation work (see CLAUDE.md's Session Log for the honest split of what's agent-driven vs. maintainer-directed). Once a change is implemented, verified (tests/lint/foundation-gate green), and documented, the agent opens the PR, watches CI (GitHub-hosted `ubuntu-latest` while the repo is public), and merges it as a standing, maintainer-authorized workflow step — there is no separate second human reviewer, and none is claimed. Any external contributor's PR is reviewed and merged by the maintainer.

## License

ClaimsRAG is licensed under the [GNU AGPL-3.0](LICENSE) (MIT before 2026-10-17). By submitting a contribution you agree it is licensed under the same terms.
