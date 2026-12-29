# ClaimsRAG: Principles

## How it should work
- Local-first, evidence-grounded research assistant for auto insurance claims (FastAPI `backend/` + browser `frontend/` + `eval/` suite).
- Every answer must stay grounded in cited source documents and tenant/claim scope boundaries; never describe or position it as an autonomous claims adjudicator.
- Follow `_config/risk-controls.md` alongside this file for retrieval safety, scoping, and adversarial defenses.

## How it should look
- Clean, calm browser UI for claims, documents, chat, and pipeline traces; verify UI changes live in the browser before reporting done.
- Keep responses verifiable with clear citations and transparent refusal when evidence is missing.

## Security and risk posture
- Real risks that matter here:
  - Strict tenant/claim isolation (RLS / scoping) and prompt-injection resistance (verified by `eval/adversarial/`).
  - Never commit real customer files, `stored_documents/`, `rag_store.db`, or secrets; repository seeds are synthetic only.
  - Keep Ruff gates clean (`E`, `F`, `W`, `B`) without introducing style churn.
- Low-priority tradeoffs:
  - Synthetic demo/research environment; avoid over-engineering enterprise IAM beyond the documented schema and risk controls.
