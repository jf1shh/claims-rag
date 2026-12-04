---
paths:
  - "frontend/**"
---

# Frontend critical constraints

* **No String-Interpolated Inline Event Handlers in the Frontend**: never build `onclick="func('${value}')"` (or any inline handler) by interpolating a value into an HTML/JS string. `escapeHtml()` does not survive the HTML-attribute-then-inline-JS double-parse (entity-escaped quotes decode back to real quotes before the JS engine sees them). Use `addEventListener` with real JS values, or `data-*` attributes read via `.dataset`.
* **Dynamic Content Rendered into the Claims Queue/Estimate Table Must Use `textContent`, Not Interpolated `innerHTML`**: `CLAIMS_DATA` (served by `GET /api/claims`) was a hardcoded backend constant when this was found; since 2026-12-04 it comes from the configured claims source (`CLAIMS_SOURCE`), which can be an outside claims system, so this rule is now load-bearing. `setupClaimsCases()`/`loadCaseFolder()` in `frontend/app.js` were building list/table markup via `innerHTML` template literals with raw `${c.id}`/`${c.status}`/`${row.op}`-style interpolation -- the same stored-XSS shape already fixed for document filenames in Phase 10, just not applied to this later (Phase 13) code path. Any future feature that makes a claim field user-editable would reopen it. Fixed by building nodes and setting `.textContent`/`.classList`, matching `renderDocuments`/`renderSources`.
* **The Claims Queue Can Be Empty or Unavailable**: `GET /api/claims` returns `[]` when no claim is assigned to the user or `CLAIMS_SOURCE=none`, and 503 when the claims system is down. `fetchClaims()` must not throw (it used to, which stopped the whole page from initializing), `activeCase` can be `null`, and every use of `activeCase.id` needs that guard.
