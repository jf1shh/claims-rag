# Incident runbook

What to do when ClaimsRAG is failing or may have exposed data. Each section is the target of an alert in `deploy/monitoring/prometheus-alerts.yml` or of a report from a person. Added 2026-12-04.

**Limits.** This is a starting runbook for an operator to adapt. It names the signals this application emits and the commands it ships. It does not know your on-call rota, your legal duties or your claims system, and none of it has been exercised in a real incident. Rehearse it once before you need it.

## Severity

| Level | Meaning | Examples | Response |
|---|---|---|---|
| SEV 1 | Data exposed to someone who should not see it, or evidence at risk | Cross-tenant or cross-claim read, audit chain broken, leaked credential in use | Page now. Contain first, then investigate. Start the notification clock |
| SEV 2 | The service is down or wrong for most users | API failing, chat failing, audit writes failing, claims system unreachable | Page now |
| SEV 3 | Degraded | Slow answers, ingestion backlog, one replica down | Working hours |

Alerts labelled `severity: page` are SEV 1 or 2 until shown otherwise; `severity: ticket` is SEV 3.

## First 15 minutes

1. **Name one person in charge** and open a timeline (a ticket or a document). Write down times in UTC as you go.
2. **Contain before you diagnose** when data may be exposed: take the service out of rotation or revoke the credential first. An outage is cheaper than a continuing exposure.
3. **Preserve evidence before you change anything** (next section).
4. **Decide the severity** and tell the people your organisation requires.

## Preserving evidence

Do these before a restart, a rollback or a restore, because each of those can destroy what you need.

- **Record the audit head.** `python scripts/verify_audit_chain.py` prints `events` and `head_hash` for `TENANT_ID`. Paste both into the timeline. Any later check with `--expect-events` and `--expect-head` then proves the log up to this moment was not altered or shortened.
- **Export the audit events for the period.** As a role that can read every tenant (see [backup-restore.md](backup-restore.md)):

  ```sql
  \copy (SELECT seq, tenant_id, recorded_at, event, request_id, payload, prev_hash, hash
         FROM audit_events WHERE recorded_at >= '2026-12-04T00:00:00Z' ORDER BY seq) TO 'audit-export.csv' CSV HEADER
  ```

  `payload` is the event as JSON: `event`, `subject`, `tenant_id`, `claim_id`, `filename`, `outcome`, `request_id`, and for a chat the `sources` it cited. It never holds the question or the answer.
- **Keep the logs.** With `LOG_FORMAT=json` every line carries the `request_id` that is also in the audit event and in the `X-Request-ID` response header, so a user's report, the log and the audit record can be joined. Extend log retention for the period now.
- **Snapshot the database** if tampering or corruption is suspected, before any repair.
- **Do not delete the document or the claim yet** if it is the evidence. A purge removes the stored versions. To make sure nobody else does, run `python scripts/legal_holds.py place CLAIM_ID --reason "..." --by "..."` (or `place --everything`) with `TENANT_ID` set to the affected tenant. Check that it exits 0 and that the printed `tenant_id`, claim and document count are the ones you meant: the application then refuses every delete, purge, expiry and replacement for it ([retention-schedule.md](../governance/retention-schedule.md)).

## The API is down or failing

Alerts: `ClaimsRAGTargetDown`, `ClaimsRAGHighErrorRate`.

1. `GET /health/ready` on a replica. `failed_dependencies` names what is not ready: `database` (the index) or `state` (job records, rate limits, audit log).
2. Read the replica's log for the first error after the last start. A configuration error stops the process at startup with a message that names the setting.
3. If it began with a deploy, roll back. Migrations 0001 to 0004 only add tables and columns, so an older image runs against the newer schema. Check the release notes before rolling back across a later migration.
4. Database unreachable: see [The database is unreachable or saturated](#the-database-is-unreachable-or-saturated).
5. One replica down and the others healthy is SEV 3: the load balancer has already taken it out.

## Chat is slow or failing

Alerts: `ClaimsRAGChatFailing`, `ClaimsRAGChatSlow`, `ClaimsRAGTurningRequestsAway`, `ClaimsRAGRerankerOverloaded`.

1. Find the slow or failing step: `claimsrag_stage_duration_seconds` by `stage` (`embed_query`, `retrieval`, `rerank`, `llm_*`; for uploads that stay queued or fail, `ingest_fetch`, `ingest_parse`, `ingest_index`) and `outcome`.
2. `llm_*` slow or erroring: see [The model endpoint is failing](#the-model-endpoint-is-failing).
3. `rerank` slow, or `claimsrag_reranker_overload_rejections` rising: the replicas are short of CPU. Add replicas. Do not raise the batch queue to hide it.
4. `retrieval` slow on a large tenant: see Vector search at scale in [local-and-production.md](local-and-production.md).
5. 503 with `reason="capacity"`: every chat slot on the replica is busy. Add replicas, or raise `MAX_CONCURRENT_*` only if the nodes and the model endpoint have headroom.

## Audit events cannot be written

Alert: `ClaimsRAGAuditWriteFailures`. An action that cannot be audited fails on purpose, so users are seeing errors.

1. Check the database: this is nearly always the state tables being unreachable or the disk being full.
2. Do not work around it by switching `STATE_STORE` or by disabling the audit trigger. Running without an audit record is worse than being down.
3. When writes work again, run `python scripts/verify_audit_chain.py` and record the head in the timeline.

## The audit chain does not verify

Reported by `scripts/verify_audit_chain.py` (exit 1) or by the restore drill. Treat as SEV 1 until explained: someone with database access edited, removed or reordered an event, or a restore went wrong.

1. Preserve evidence: snapshot the database as it is. Do not repair in place.
2. The output names `first_bad_seq`. Events before it are intact. If old events were archived, add `--archive` with the archive files to check the archived part as well ([audit-retention.md](audit-retention.md)).
3. Compare with the last recorded head (`--expect-events`, `--expect-head`) and with the newest backup using `python scripts/restore_drill.py --restored-dsn ... --allow-older`. The prefix check shows whether the backup's history is still the start of the live one, which dates the change.
4. Review who held superuser or table-owner access in that window. The application role cannot update or delete audit events; only a role that can drop the trigger can.
5. Keep the damaged table as evidence. The record of the incident states which events can no longer be relied on.

## Suspected cross-tenant or cross-claim exposure

Reported by a user who saw a document, a claim or an answer they should not have. SEV 1.

1. **Contain.** If the path is unknown, take the service out of rotation. If it is one account, disable it at the identity provider.
2. **Preserve evidence**, then find the requests: search the audit export for the reporter's `subject` and time. Each chat event lists the `sources` it cited and each download names the file, so the audit log shows exactly which documents reached which subject.
3. **Find the scope.** List every event where a `subject` received a source or file from a claim they are not assigned to. Assignments come from the claims system or `CLAIM_ACLS_FILE`; a wrong assignment feed is the most likely cause and is fixed there, not here.
4. **Check the boundaries.** Tenant isolation is enforced by row-level security in Postgres and by a tenant prefix in the bucket. Confirm the application connects as a role that is neither superuser nor `BYPASSRLS` (it logs a warning at startup when it is), and that `TENANT_ID` or `TENANTS_FILE` lists the tenants you expect. With `TENANTS_FILE` such a role stops the start instead. Check too that the identity provider issued the right tenant claim.
5. **Notify.** Whether and when you must notify regulators, customers or claimants depends on the data and the jurisdiction. Insurance data-security laws in many US states set short deadlines for telling the regulator once an event is confirmed. Bring in counsel at this step, not after the fix.
6. Fix, then add a regression test that reproduces the path before closing.

## Denied requests spike

Alert: `ClaimsRAGDeniedRequestsSpike`.

1. Group the denied audit events by `subject`. One subject trying many claim ids is probing: disable the account and treat it as a possible exposure attempt.
2. Many subjects denied at once is a broken assignment feed or a role mapping change at the identity provider. Check the claims system and the token's `roles` claim.

## Suspected prompt injection in a document

Reported when an answer follows instructions found in a document, links somewhere unexpected, or repeats an identifier a document told it to repeat.

1. Find the chat in the audit log by `request_id`. Its `sources` name the documents the answer drew on, and `guard_action`, `guard_findings` and `provenance_action` show what the answer checks did.
2. Keep a copy of the document as evidence, then delete it from the index (`POST /api/delete`, or purge the claim).
3. Find who uploaded it: the `upload` audit event for that filename.
4. Find other answers that cited it: chat events whose `sources` include the filename.
5. The defences and their measured limits are in `docs/adversarial-evaluation.md`. Do not change `PROMPT_DEFENSE` or `ANSWER_GUARD_MODE` in response without re-running that evaluation.

## The claims system is unavailable

Alert: `ClaimsRAGClaimsSystemUnavailable`. Claim-scoped requests answer 503 with `Retry-After`; guideline questions without a claim keep working.

1. `claimsrag_stage_duration_seconds{stage="claims_source"}` by `outcome` shows whether calls time out or error.
2. Check the adapter in front of the claims system, its token (`CLAIMS_API_TOKEN`) and the network path. Details in [claims-source.md](claims-source.md).
3. Do not switch `CLAIM_ACL_SOURCE` to a file to get users working: the assignments in it would be stale, and stale assignments are an exposure.

## The model endpoint is failing

Alert: `ClaimsRAGModelEndpointErrors`.

1. Check the endpoint at `LLM_BASE_URL` directly and its own capacity and quota.
2. Production does not fall back to simulated answers. Chat fails until the endpoint is back, and that is the intended behaviour: a made-up answer about a claim is worse than none.
3. If the provider changed the model behind the name, treat answers since then as unverified and re-run the golden evaluation before trusting them.

## The database is unreachable or saturated

Alerts: `ClaimsRAGRateLimitFallback`, `ClaimsRAGConnectionPoolSaturated`, and usually `ClaimsRAGAuditWriteFailures` with them.

1. Unreachable: readiness fails and replicas leave rotation. Rate limits fall back to a per-replica count meanwhile, so the effective limit is multiplied by the number of replicas.
2. Saturated (`requests_waiting` above 0): look for slow queries first. Then compare the pool sizes times the number of replicas with the database's connection limit (Timeouts and pools in [local-and-production.md](local-and-production.md)).
3. Lost or corrupted: follow Putting a deployment back in [backup-restore.md](backup-restore.md).

## Ingestion is stuck or dead-lettering

Alerts: `ClaimsRAGIngestionPollFailing`, `ClaimsRAGIngestionDeadLetters`.

1. Poll failures: the worker cannot reach the queue or the database. It retries with a growing wait and recovers on its own when they return; uploads stay `queued` meanwhile and are not lost.
2. Dead letters: `GET /api/jobs/{job_id}` gives the reason for a failed job. A file the parser rejects is a user problem. The same failure across many files after a deploy is yours: roll back, then redrive the dead-letter queue.
3. Do not purge the dead-letter queue before you know why the messages are in it.

## A credential leaked (API key, token, database password)

SEV 1 if it may have been used.

1. **Revoke first.** Service account key: remove it from `SERVICE_ACCOUNTS_FILE` and restart. OIDC client secret or user: at the identity provider. `METRICS_TOKEN`, `CLAIMS_API_TOKEN`, the model endpoint key, the database password, AWS keys: rotate at the source, update the secret, restart the replicas.
2. **Find its use.** Audit events carry the `subject`; list everything that subject did since the earliest possible leak. For the database password or AWS keys the application's audit log cannot help: use the database's and the cloud provider's own logs.
3. A leaked database owner or superuser password means the audit log itself could have been altered: verify the chain against the last recorded head.
4. Remove the secret from wherever it leaked, and treat history (a commit, a chat, a ticket) as permanently public.

## Restoring from backup

See [backup-restore.md](backup-restore.md). The audit events between the restore point and the failure are lost in a restore: record that gap in the incident record.

## After the incident

Write down what happened, when it was detected and by which signal, what was exposed or lost, and what changed so it cannot recur. If no alert fired, add one to `deploy/monitoring/prometheus-alerts.yml` with a test. If a step in this runbook was wrong or missing, fix the runbook in the same change.
