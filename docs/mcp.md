# ClaimsRAG MCP Server (`backend/mcp_server.py`)

ClaimsRAG includes a local-first, **read-only** Model Context Protocol (**MCP**) server over `stdio` so AI assistants (Claude Desktop, Claude Code, Cursor, VS Code, Antigravity, Gemini CLI) can search guidelines, inspect claims and documents, run deterministic `claims_tools` calculators, and ask guarded claims questions without calling a separate HTTP service or adding extra runtime dependencies.

---

## Quick start

Run the server directly from the repository root:

```bash
.venv/bin/python -m backend.mcp_server
# or via the one-command wrapper:
./run mcp
```

Print ready-to-paste client configs without touching any files on disk:

```bash
./run mcp setup
./run mcp setup --client claude-code
./run mcp setup --client cursor
./run mcp setup --client vscode
```

All logs go to `stderr` so `stdout` stays clean newline-delimited JSON-RPC 2.0 (`2025-03-26` and `2024-11-05`).

### Client setup example

Claude Desktop (`claude_desktop_config.json`), Cursor (`.cursor/mcp.json`), or Antigravity (`mcp_config.json`):

```json
{
  "mcpServers": {
    "claimsrag": {
      "command": "/path/to/claims-rag/.venv/bin/python",
      "args": ["-m", "backend.mcp_server"],
      "cwd": "/path/to/claims-rag",
      "env": {
        "PYTHONUTF8": "1",
        "HF_HUB_OFFLINE": "1"
      }
    }
  }
}
```

On Windows, point `"command"` at `.venv\Scripts\python.exe` (or run `.\run.ps1 mcp setup` to print the exact path).

---

## Security & read-only guarantees

- **Strictly read-only surface:** No upload, delete, claim purge, retention expiry, or document-currency mutation tools exist in the MCP server. Every tool carries MCP annotations `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, and `openWorldHint: false`.
- **Read-only RBAC roles:** Only `adjuster` (default, respects claim assignment ACLs) and `siu` (cross-claim read-only) are accepted (`--role` or `MCP_ROLE`). `admin` and `supervisor` are rejected at startup.
- **Local-trust stdio identity:** In `development` and `test`, the session defaults to `local-mcp-client`. Outside `development` and `test`, `MCP_SUBJECT` (or `--subject`) is required; because stdio is a local-trust channel without bearer JWT verification, run the MCP server only for an already-authenticated local user or service account.
- **Claim ACLs without existence oracles:** For claim-scoped requests, `ClaimAccessPolicy.require_claim_access()` runs before document metadata lookup, so unauthorized callers cannot probe whether a file exists.
- **Document currency enforced:** `claimsrag_search` filters out retired or future-dated documents through `VectorStore.search_similarity(..., as_of=...)`.
- **Guarded Q&A parity:** `claimsrag_ask` runs the same pre-router decision guard, `AgenticRAGRouter`, `answer_guard`, `provenance_check`, `conflict_check`, `figure_check`, and `structured_projection` pipeline as `POST /api/chat`.
- **Metadata-only audit logging:** Every MCP tool call is recorded via the configured audit sink with `"channel": "mcp"`. Raw question and answer strings are never written to the audit log.
- **Production identity & embedding checks:** Outside `development` and `test`, `MCP_SUBJECT` (or `--subject`) is required and `check_embedding_model_at_startup()` refuses mixed-embedding corpora.

---

## Tools (12)

### Discovery, Search & Guarded Q&A

| Tool | Purpose |
|---|---|
| `claimsrag_status` | Vector store backend, document count, embedding model status, LLM status, and active MCP identity |
| `claimsrag_list_claims` | List structured claims visible to the active principal (assignee lists stripped) |
| `claimsrag_list_documents` | List global guidelines/SOPs or documents attached to a `claim_id`, with currency status |
| `claimsrag_read_document` | Read indexed text of a global or claim-scoped document (sanitized filename, bounded `max_chars`) |
| `claimsrag_search` | Hybrid retrieval (vector + FTS5 + RRF + cross-encoder reranking) with optional `claim_id` and `as_of` |
| `claimsrag_ask` | Guarded RAG Q&A (`auto`, `lm-studio`, or `simulated`) with citations and safety checks |

### Deterministic Claims Tools & Audits

| Tool | Purpose |
|---|---|
| `claimsrag_run_claim_audit` | Run `labor`, `oem`, `total_loss`, `settlement`, `supplement`, `subrogation`, `coverage`, or `siu` against a claim record |
| `claimsrag_labor_rate_check` | Compare shop rates with the sample labor guidelines |
| `claimsrag_oem_rider_check` | Determine OEM rider, SOP safety-parts, or LKQ/aftermarket parts standard |
| `claimsrag_total_loss_check` | Evaluate state total-loss threshold or formula from repair cost, ACV, and salvage |
| `claimsrag_deductible_apply` | Compute net payout after exclusions, custom-equipment limits, glass waiver, and deductible |
| `claimsrag_workflow_calculator` | Run `supplement_review`, `total_loss_explain`, `subrogation_triage`, `coverage_check`, or `siu_checklist` directly |

---

## Resources & Prompts

- **Resources (`resources/list`, `resources/read`)**: `claimsrag://status`, `claimsrag://claims`, `claimsrag://documents`, `claimsrag://claims/{claim_id}`, `claimsrag://documents/global/{filename}`, and `claimsrag://documents/claim/{claim_id}/{filename}`.
- **Prompts (`prompts/list`, `prompts/get`)**: `supplement_review`, `total_loss_explainer`, `subrogation_triage`, `coverage_verification`, and `siu_checklist`.
