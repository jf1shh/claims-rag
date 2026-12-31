# Claims source

ClaimsRAG grounds a claim-scoped answer in two things: the documents attached to the claim, and the claim's **structured record** (insured, vehicle, shop estimate lines, supplements) together with the **evidence** the claims tools compute from (policy period, drivers, liability facts, SIU findings). `CLAIMS_SOURCE` says where the record and the evidence come from. The code is `backend/claims_source.py`.

| `CLAIMS_SOURCE` | Records come from | Use it for |
| --- | --- | --- |
| `demo` | The six synthetic claims in `backend/agentic_router.py` | Development, tests, demos. Default in `development` and `test`. **Refused in production.** |
| `none` | Nowhere | A deployment with no claims-system integration yet. Every claim is document-only: questions are answered from the claim's documents, and the claims tools compute nothing. Default in `staging` and `production`. |
| `file` | A JSON file (`CLAIMS_FILE`) | A nightly or event-driven export from the claims system, mounted into the pod. |
| `http` | A claims-system adapter over HTTPS (`CLAIMS_API_URL`) | A live integration. |

The claims queue in the UI (`GET /api/claims`) and the router read the same source, so they cannot disagree.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `CLAIMS_SOURCE` | `demo` in development and test, `none` elsewhere | `demo`, `file`, `http` or `none`. |
| `CLAIMS_FILE` | | Path of the JSON file. Required for `file`. |
| `CLAIMS_API_URL` | | Base URL of the adapter. Required for `http`. Must not contain credentials. |
| `CLAIMS_API_TOKEN` | | Bearer token sent to the adapter. Required for `http` in production. Keep it in the Secret. |
| `CLAIMS_API_TIMEOUT_SECONDS` | `5` | Per-request timeout (at most 60). |
| `CLAIMS_API_CACHE_SECONDS` | `30` | How long an answer is reused before asking again. |
| `CLAIMS_API_STALE_SECONDS` | `300` | How old a cached answer may be when it is served because a refresh failed. |
| `CLAIMS_API_MAX_CLAIMS` | `500` | Most claims taken from the queue endpoint. |
| `CLAIM_ACL_SOURCE` | `file` | `file`: adjuster assignments come from `CLAIM_ACLS_FILE`. `claims-source`: they come from each record's `assignees` (the file, when also set, adds to them). Needs `CLAIMS_SOURCE` to be `file` or `http`. |

## The claim record

```json
{
  "id": "CLM-7001",
  "tenant_id": "acme-insurance",
  "status": "Under Review",
  "insured": "Dana Whitfield",
  "vehicle": "2022 Honda CR-V",
  "facility": "Mesa Auto Body (Phoenix, AZ)",
  "totalEst": 1250,
  "plan": "Plan A (Standard)",
  "deductible": "$1,000 Collision Deductible",
  "endorsements": ["Rental Reimbursement"],
  "estimate": [
    {"cat": "Body", "op": "Replace Front Bumper Cover", "rate": "$60/hr", "qty": "5.0 hrs", "total": "$300"}
  ],
  "supplements": [
    {"id": "S1", "received": "2026-03-02", "photos": true, "submitted_before_work": true, "lines": []}
  ],
  "assignees": ["<subject of the adjuster, as the identity provider issues it>"]
}
```

- Required: `id`, `status`, `insured`, `vehicle`, `facility`, `totalEst`, `plan`, `deductible`, `estimate`. Each estimate line needs `cat`, `op`, `rate`, `qty`, `total`.
- Optional: `endorsements`, `supplements`, `assignees`, `tenant_id`. A record for another tenant is rejected. With `TENANTS_FILE`, `tenant_id` is required on every record from an HTTP source.
- Amounts (`totalEst`, a line's `total`) may be numbers or strings such as `"$4,850"`. Numbers are formatted for display.
- The claims tools read meaning out of some text: the two-letter state in `facility` (`"... (Phoenix, AZ)"`), the plan letter in `plan` (`"Plan B ..."`), the coverage part in `deductible`, hourly rates such as `"$75/hr"` and hours such as `"6.0 hrs"`. Keep those shapes. A check that cannot read what it needs computes nothing: the answer is then drawn from the documents alone and the pipeline trace says the figures were unavailable.
- Any other top-level field is dropped. Extra fields on an estimate line (`part`, `wear`, ...) are kept.
- `id`: at most 128 characters, no control characters, slashes or angle brackets.

**Evidence** is an object per claim with the facts the tools need: `loss_date` (`YYYY-MM-DD`), `loss_year`, `reported`, `peril`, `driver`, `policy`, `subrogation`, `fraud`, `valuations`, `excluded`, `exclude_all`, `custom_ops`, `custom_source`. Every key is optional, and nothing is filled in for a missing one: the coverage check needs `loss_date`, `peril` and `policy`; the parts, supplement and total-loss checks need `loss_date` or `loss_year` to age the vehicle; without them that check is not computed. `CLAIM_EVIDENCE` in `backend/agentic_router.py` is the worked example of every shape. Fractions (a fault share of `0.70`) are read as exact decimals.

In `fraud`, write `loss_time` as a 24-hour `HH:MM` time and `scene.single_vehicle` and `scene.remote` as `true` or `false`. `scene.police_report` set to `null` means there is no report, and an empty `scene.witnesses` list means there was no independent witness. Leave a key out when the record does not say: the check then reports the fact as missing.

Write amounts in full (`"$14,000"`). A shortened amount such as `"$14k"` is refused and the figure is not computed.

### What happens to outside records

Records from `file` and `http` are outside data whose text ends up in model prompts and in answers, so before the router sees them:

- control characters are removed, `<`, `>` and `|` are replaced, and every field has a length limit (300 characters for a record field, 600 inside evidence);
- instruction-like sentences are removed by the same sanitizer that retrieved document excerpts go through (`backend/prompt_defense.py`);
- lists and nesting are bounded (500 estimate lines, 5,000 evidence values, 8 levels).

A record that fails validation is never used half-cleaned: it is rejected and logged (the reason, not the content).

## `file`

```json
{"claims": [ ...records... ], "evidence": {"CLM-7001": { ... }}}
```

The file is read at startup. A file that is missing, is not valid JSON, repeats a claim id or contains a record that fails validation **stops the start**, so a bad export is caught before traffic. After that the file is checked for changes every few seconds; a bad replacement is logged as an error and the last good copy stays in use. Replace the file atomically (write a new file, then rename it). In Kubernetes, mount it from a volume your export job writes, or from a ConfigMap when it is under the 1 MiB a ConfigMap holds. The file may be up to 8 MB.

## `http`

ClaimsRAG calls an adapter you run in front of the claims system (Guidewire ClaimCenter, Duck Creek, an in-house system). The adapter owns the mapping from the claims system's model to the record above.

```
GET {CLAIMS_API_URL}/claims?limit=500
  -> 200 {"claims": [record, ...]}

GET {CLAIMS_API_URL}/claims/{id}          (id is URL-encoded)
  -> 200 {"claim": record, "evidence": {...}, "related_claims": [{"claim_id": "...", "photos": [...]}]}
  -> 404 when the claims system has no such claim
```

- Every request carries `Authorization: Bearer <CLAIMS_API_TOKEN>`, `X-Tenant-ID: <tenant>` and `Accept: application/json`. The tenant is `TENANT_ID`, or with [`TENANTS_FILE`](multi-tenant.md) the tenant of the caller. The adapter must return only that tenant's claims.
- `related_claims` is what the duplicate-invoice check compares a claim's photos against. Send the claims worth comparing (same insured, same shop, same period); leave it out and that one check has nothing to compare.
- Redirects are not followed. An answer over 8 MB is refused.
- Use HTTPS. Plain HTTP is accepted so that a sidecar or an in-cluster service can be used, and the token then travels in clear text on that hop.

**Caching and failure.** An answer is reused for `CLAIMS_API_CACHE_SECONDS`. When a refresh fails (timeout, connection error, any status other than 200 or 404, a body that is not the contract, a record that fails validation), a cached answer no older than `CLAIMS_API_STALE_SECONDS` is served and a warning is logged. With no such copy the API returns **503 with `Retry-After: 15`**: a claim question is not answered without the claim record, and an adjuster's access is not decided without the assignment. Questions with no claim selected are unaffected, and so is readiness: an unreachable claims system does not take pods out of rotation.

In the queue endpoint, a record that fails validation is skipped and logged, so one bad record does not empty every adjuster's queue. In the single-claim endpoint it is a failure.

**Metrics.** Calls appear in `claimsrag_stage_duration_seconds{stage="claims_source", outcome="ok|not_found|error"}`; 503s in `claimsrag_request_rejections_total{reason="claims_source_unavailable"}`.

## Assignments

With `CLAIM_ACL_SOURCE=claims-source`, an adjuster may open a claim only when their token's subject is in that record's `assignees`. Supervisors, SIU and admins see every claim. A claim the claims system does not know has no assignees, so only those roles can open it. `GET /api/claims` never returns `assignees`.

The subject is whatever the identity provider puts in the token's `sub`. With Keycloak that is the user's UUID, not the username.

## Trying it

The simulated production stack (`deploy/stack/`, and the kind overlay in `deploy/k8s/overlays/kind/`) runs `deploy/stack/claims_stub.py` as the claims system, with `CLAIMS_SOURCE=http` and `CLAIM_ACL_SOURCE=claims-source`. Its end-to-end test assigns a claim to an adjuster in the stub, then checks that the adjuster's queue holds that claim and no other, that the built-in demo claims are not served, that a question about another claim is refused, and that the answer's figures are computed from the stub's estimate.
