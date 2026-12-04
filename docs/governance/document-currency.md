# Document currency

How ClaimsRAG keeps an answer from citing a rule that is no longer in force. Added 2026-12-04. Covers the currency part of the NAIC bulletin's data-practices item (3.2); the map is [naic-ai-bulletin-map.md](naic-ai-bulletin-map.md).

## The problem

A reference library keeps its history. Last year's labor-rate SOP sits next to this year's, and a search for "labor rate" finds both. Before this change the only way to stop the old one from being cited was to delete it, which destroys the record of what the rule used to be.

## What a document can now carry

| Field | Meaning |
|---|---|
| `effective_from` | The first day the document is in force. Empty: it has always been in force |
| `effective_to` | The first day it is **no longer** in force. Empty: it has no end date |
| `superseded_by` | The filename of the document that replaced it, in the same scope. A note for people; search does not follow it |

From those dates and today's date the server works out one status ([`backend/rag_engine.py` `def currency_status(`](../../backend/rag_engine.py)):

- **current**: in force today. A document with no dates is always current, so nothing changes for a library that never sets them.
- **scheduled**: `effective_from` is in the future.
- **retired**: `effective_to` is today or earlier.

## What the status does

A document that is not current is **left out of retrieval**: the vector search, the keyword search and the claim-document candidates all skip it, in both the SQLite and the Postgres stores. It never reaches the reranker or the language model, so an answer cannot quote or cite it.

It is **not deleted**. It stays in the document list (marked Retired or Scheduled in the web page, with the dates and the replacement on hover), and it can still be opened and downloaded. Clearing the dates brings it back.

## Setting it

`POST /api/documents/currency` ([`backend/api.py` `"/api/documents/currency"`](../../backend/api.py)). The request states all three fields; one left out or `null` is cleared.

```bash
# The 2025 labor-rate SOP stopped applying on 1 January 2026, replaced by the 2026 one
curl -X POST "$APP/api/documents/currency" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"filename": "SOP_Labor_Rates_2025.pdf", "effective_to": "2026-01-01", "superseded_by": "SOP_Labor_Rates_2026.pdf"}'

# Next year's SOP, loaded early: not used until the day it takes effect
curl -X POST "$APP/api/documents/currency" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"filename": "SOP_Labor_Rates_2027.pdf", "effective_from": "2027-01-01"}'

# Undo: the document is in force again
curl -X POST "$APP/api/documents/currency" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"filename": "SOP_Labor_Rates_2025.pdf"}'
```

Add `"claim_id": "..."` for a document in a claim folder. The response is the document's list entry with its new `currency`.

- **Who may**: a role with `documents:delete` (supervisor and admin by default). Retiring a document removes it from every answer, as deleting it would, so it needs the same permission.
- **Refused with 400**: a date not written `YYYY-MM-DD`, an end date that is not after the start date, a document that names itself as its replacement, or a replacement that does not exist in the same scope. The Postgres table also carries the range rule as a check constraint ([`alembic/versions/0006_document_currency.py` `documents_effective_range`](../../alembic/versions/0006_document_currency.py)).
- **Audited**: every call is a `document_currency` event (`updated`, `invalid`, `not_found` or `denied`) with the filename, the dates set and the resulting status.

## Things to know

- **Uploading the same filename again keeps the dates.** A re-upload replaces the content, not the decision about when the document is in force: a retired document stays retired until someone clears its dates. If the new file is the new version of the rule, give it a new filename and retire the old one instead.
- **A legal hold does not block retiring.** Nothing is destroyed, so a held claim's document can be retired or brought back. Deleting or replacing it is still refused ([retention-schedule.md](retention-schedule.md)).
- **"Today" is the server's local date.** Run replicas in one time zone (containers are normally UTC), or a document changes status on different replicas up to a day apart.
- **Several replicas.** With Postgres every search reads the dates from the database. With SQLite each process rebuilds its search cache when another one changes a date, on its next search.
- **Upgrading.** Run `alembic upgrade head` (revision `0006`) before starting this version on Postgres. A SQLite database gains the columns on first start. Existing documents get no dates and stay current.

## What this does not do

- **Every question is answered from what is in force today.** A claim with a loss date last year is still answered from this year's rules. Both stores already accept an `as_of` date on a search, so matching rules to a loss date can be built on this; it is not wired to claims, because which documents should follow the loss date (coverage forms) and which should not (handling procedures) is the insurer's decision.
- **Nobody reads the dates off the document.** A person sets them. Nothing detects that a newly uploaded file supersedes an older one, and nothing warns about two current documents that disagree beyond the existing conflict check.
- **An upload cannot carry its dates.** A document uploaded ahead of its effective date is retrievable from the moment it is indexed until the call that schedules it. Upload it, then set the date straight away.
- **`superseded_by` is not followed.** Search does not substitute the replacement; it only leaves the retired document out.
- **Retired documents stay in the vector index.** They are filtered after the index scan, like another tenant's rows, so with `POSTGRES_VECTOR_SEARCH_MODE=hnsw` a large retired share thins out what each scan returns. Measured with 30% of 20,000 documents retired, 8 tenants on one table, against the exact scan:

  | pgvector | Scan settings | Recall at 15 | Fell back to exact | Median |
  |---|---|---|---|---|
  | 0.8.7 (CI) | as first written: scan sized to the limit, strict order | 0.884 | 0% | 11 to 12 ms |
  | 0.8.7 (CI) | relaxed order only | 0.932 | 0% | 9 ms |
  | 0.8.7 (CI) | four times the limit only | 0.926 | 0% | 11 ms |
  | 0.8.7 (CI) | **four times the limit, relaxed order (what ships)** | 1.0 | 0% | 8 ms |
  | 0.6.0 (local, no iterative scans) | what ships | 0.995 | 90% | 27 ms (exact: 16 ms) |

  The first row is what this change would have shipped without the measurement: nothing failed and no search fell back, the candidate pool was just less complete (the top 4 were still right, 0.998). One run per row on a synthetic corpus: measure your own with `scripts/measure_hnsw_recall.py --retire-share`, which the CI `postgres` job now runs at 30% and fails under 0.9. On pgvector older than 0.8 a large retired share means most searches use the exact scan, which is correct and slower.

## What keeps this true

`tests/test_document_currency.py` runs the same cases against SQLite, Postgres with the exact scan and Postgres with the HNSW index: no retrieval path returns a retired or scheduled document, the listing and the reader still do, a re-upload keeps the dates, the same filename in another scope or tenant is untouched, and a chat answer does not cite a retired document. The simulated production stack's end-to-end test retires a document on one replica and asks on the other (`deploy/stack/e2e.py`).
