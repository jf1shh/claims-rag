# ClaimsRAG: Verification Contract

Read before editing; verify every applicable target after the final change (see shared `verify` skill).

## Automated checks
- Lint: `ruff check backend tests`
- Backend unit & integration tests: `pytest` (using the repo's `.venv` / `uv run pytest`)
- Retrieval / adversarial eval (when touching retrieval, routing, prompts, or scoping): run the relevant script in `eval/`

## Numeric targets
| Metric | Target | How to measure |
|---|---|---|
| Pytest failures | `0` | `uv run pytest` (or `.venv/bin/pytest`) |
| Ruff lint errors | `0` | `ruff check backend tests` |
| Cross-tenant / adversarial leakage regressions | `0` | `eval/adversarial/` suite |

## End-to-end human check
- For `frontend/` or API changes, run the app locally and verify the live claim/document/chat/trace flow in the built-in browser.
- Confirm no runtime DB (`rag_store.db`) or `stored_documents/` artifacts are staged before committing.
