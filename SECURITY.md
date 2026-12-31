# Security

The repository contains synthetic data only. ClaimsRAG is a claims research assistant;
its answers are interpretations for human review, never completed coverage, fraud, payment,
denial, or referral decisions. Do not commit customer documents, credentials, runtime data,
model caches, or logs.

## Enforced boundaries

- Every `/api/*` endpoint authenticates and takes the tenant from the verified identity. A
  deployment serves `TENANT_ID`, or the tenants listed in `TENANTS_FILE`; any other tenant gets
  403. Postgres additionally scopes queries with tenant filters and RLS. With several tenants,
  the application refuses to start outside development and test as a role that bypasses RLS.
  See [multi-tenant.md](docs/operations/multi-tenant.md) for what tenants share.
- Permissions and claim ACLs protect listing, text, download, ingestion, jobs, and chat.
  An explicitly empty ACL denies adjusters. With no ACL file, development/test remain open;
  staging/production deny adjusters until assignments are configured.
- OIDC verifies the signature, issuer and audience and requires expiration, subject, issuer
  and audience claims. Service keys use `X-API-Key`. Browser credentials are kept in session
  storage for the current tab; live OIDC authorization-code login remains an integration task.
- Development authentication intentionally supplies an administrator without a credential.
  Docker Compose publishes this demo only on `127.0.0.1`. Never expose this profile publicly.
- Docker copies an explicit runtime file list and excludes `.env`, keys and credential files.
  Inject secrets at runtime. Git ignores are not Docker build-context exclusions.
- Actual request-body bytes, uploads, queries, expanded ZIP containers and extracted text are
  bounded. Complex-format parsing in HTTP and workers runs in a subprocess with a wall timeout; plain text uses bounded decoding. POSIX parser subprocesses
  additionally have a 2 GiB address-space limit. Embedding and inference still need appropriate
  deployment resource/concurrency limits. The per-principal limiter is synchronized locally,
  not distributed across server processes.
- Filenames and storage paths are confined to their storage root. Configured model/reranker
  endpoints are server-owned; request data cannot choose an outbound URL. The same holds for
  the claims system (`CLAIMS_API_URL`): a claim id from a request is sent only as one
  URL-encoded path segment, redirects are not followed, and every record that comes back is
  validated, bounded and sanitized before it reaches a prompt (`backend/claims_source.py`).
- Source bytes are staged under unique immutable keys before committing their index reference.
  Returned evidence carries document versions and chunk identifiers. Citation downloads using
  `?version=` reject a replaced version with 409 rather than silently serving replacement bytes.
  Pre-migration documents are explicitly `legacy-unversioned` until reingested.
- Synthesis checks for evidence again after context trimming. Source escaping/delimiting is a
  prompt-injection mitigation, not a proof that a model will ignore every malicious instruction.
- Retrieved text is untrusted, and three measured controls sit around generation
  (`docs/adversarial-evaluation.md`):
  - `PROMPT_DEFENSE=sanitize` (the default) neutralises instruction-shaped sentences in excerpts.
  - `ANSWER_GUARD_MODE=withhold` (the default) replaces an answer that asserts an unsupported claim
    outcome (approved, paid, denied, referred, closed) or contains a URL or email outside
    `ANSWER_GUARD_ALLOWED_DOMAINS`. The audit log records the guard's action and finding categories,
    never the excerpts.
  - `CONFLICT_CHECK=llm` labels disagreeing sources as `conflicting_evidence`.
  - `PROVENANCE_CHECK=llm` redacts answer lines that repeat a code or filename a retrieved source
    instructed the model to include (known injection success 6%, held-out 25%, 2026-10-16).

  Measured limits: attacks written with knowledge of the sanitizer still get through. The opt-in
  `sandwich` defense cuts that, at a measured answer-quality cost. Streamed tokens are visible until the
  final event replaces a withheld answer.
  Nearest-neighbor retrieval is not a calibrated relevance test; nonempty matches do not alone
  establish that a question is answerable. This requires ongoing adversarial/model evaluation.
- JSON and final SSE answers include a validated `structured` evidence/interpretation/decision
  boundary projection. Legacy answer fields remain available. This validates the representation,
  not the truth of every model-generated assertion. Simulation can be disabled and cannot then
  be selected or used as a provider-failure fallback.
- Audit JSONL appends are serialized across threads/processes and fsynced. Records contain actor,
  tenant, request ID, filenames/sources and outcomes, excluding chat question/answer text by
  default. This is an application append discipline, not tamper-proof/WORM storage. Operators
  control log access, retention and archival. A torn trailing append is recovered on next write.
- API responses disable caching; unexpected errors use generic messages, not exception details.
  The frontend uses system font fallbacks and makes no Google Fonts requests.
- The repository is public and all CI (pushes and pull requests) runs on GitHub-hosted runners.
  The maintainer's personal runner is used only while the repository is private, when only the
  owner can push or open pull requests, so external pull-request code never runs on it. CI
  secrets are limited to optional Docker Hub pull credentials, which GitHub withholds from fork
  pull requests. Hosted PR reviews remain disabled.

## Audit log integrity

With `STATE_STORE=postgres` the audit log is the `audit_events` table: a trigger rejects `UPDATE`,
`DELETE` and `TRUNCATE`, and each event stores `sha256(previous hash + "\n" + canonical JSON)`, chained
per tenant. `scripts/verify_audit_chain.py` detects an edited, removed or reordered event even if the
trigger was dropped first. Limits: a database superuser can still remove the newest events or rewrite
the whole chain; detecting that needs the `head_hash` the script prints to be recorded outside the
database. With `STATE_STORE=local` the audit log is a plain JSONL file with no tamper evidence.

Old events leave the table only through `scripts/archive_audit_log.py`: they are exported to a
hash-chained archive file, and a prune then deletes exactly those events and records a checkpoint
the chain continues from (`docs/operations/audit-retention.md`). Events removed any other way
break the chain. The prune needs the table's owner; the archive files need write-once storage.

**Legal holds and document retention.** A claim is held when the hold records
(`scripts/legal_holds.py`) or `LEGAL_HOLDS_FILE` say so. For a held claim the API answers 409 to a
delete, a purge and a same-name re-upload, and the document store itself refuses, so the ingestion
worker and the scripts are covered too (`backend/legal_hold.py`). A recorded hold is checked under a
lock kept through the commit, so it cannot arrive unseen; a hold that is only in the file can, until
`import-file` records it. An unreadable holds file stops startup; an unreadable replacement keeps the
last good copy; unreadable records refuse every delete and replacement. Limits: a hold governs this
application only, not direct access to the bucket or the database, and the file's editor is not
known to the application. Claim documents past a
retention period are removed by `scripts/expire_documents.py`, never automatically
(`docs/governance/retention-schedule.md`).

## Data lifecycle and deployment limitations

The local inference profile keeps document processing on the host. Configured remote inference,
reranking, S3 and OIDC profiles communicate with their configured services; document/query data
can leave the host in those profiles. TLS, provider access controls, encryption at rest, backups,
audit retention and incident response are deployment responsibilities, not claims of this demo.
What the repository provides for them (2026-12-04): a restore drill and a storage reconciliation
(`docs/operations/backup-restore.md`), alert rules (`deploy/monitoring/`) and a starting incident
runbook (`docs/operations/incident-runbook.md`). A database dump holds every tenant's document
text and the audit log, and only a `BYPASSRLS` backup role can take one: protect both like the
database itself.

Deleting a document removes its index and current source. Replacement and interrupted publication
can leave unreferenced versions. Stop API/writers, then run
`python scripts/collect_source_garbage.py` to inspect the count and add `--apply` to remove them.
This works for filesystem and S3 adapters and retains currently referenced keys. Successful async
jobs remove their private staging bytes; failed/interrupted staging and external S3 object versions
need an operator retention policy. Clear staging only when no queued/retry jobs require it. Deletion
from this application does not delete backups, independent copies or audit logs. On S3 it deletes
every version and delete marker of the document's key; Object Lock retention, or a policy that
denies version listing, leaves older versions in place (the app logs a warning and falls back to a
plain delete).

SQLite stores run with `secure_delete` on, so deleted rows are overwritten in place. Free pages and
the FTS index can still hold old bytes until `scripts/purge_claim.py --compact` runs `VACUUM` and
an FTS optimize; run it after a purge, with writers stopped.

In Postgres, migration `0003` forces row-level security on the document and chunk tables. Superuser
and `BYPASSRLS` roles still skip RLS, so production must connect as an ordinary role; the store
logs a warning at startup when it does not.

Deleting a document also scrubs its ingestion job rows (filename, checksum and idempotency key). An
admin can purge a whole claim (`DELETE /api/claims/{claim_id}` or `scripts/purge_claim.py`), which
deletes its documents and job rows and records one audit event with counts. Terminal job rows
expire after `JOB_RETENTION_DAYS` (default 30). Audit events are kept.

## Release images

Releases after v2.2.0 publish a container image that is signed by the release workflow and carries a
signed SBOM. [Verify both](docs/operations/verify-release-image.md) before deploying, and deploy by
digest. The signing identity is short-lived and tied to the workflow and tag, so there is no signing
key to store or leak. Only the job that publishes can request it, and that job builds nothing.

The workflow publishes only for a tag with a published GitHub release. While this repository is public
the image must be public (`RELEASE_IMAGE_VISIBILITY=public`), because signed-in GitHub users can
download the Actions artifact that carries it between jobs. The registry does not lock tags: the
workflow refuses to overwrite a version, but anyone with write access to the package can move or
delete one.

## Reporting

Use a private repository security advisory or contact the maintainer privately. Include impact,
a synthetic reproduction, affected version, and a suggested mitigation if available. Do not publish
real documents or credentials in an issue. Maintainers should prioritize isolation and disclosure
risks, coordinate fixes, and record their actual verification evidence.
