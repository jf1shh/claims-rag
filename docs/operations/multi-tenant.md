# Serving several tenants from one deployment

Set `TENANTS_FILE` to a JSON file that lists the tenants. Without it, a deployment serves the one tenant in `TENANT_ID`, exactly as before.

```json
{
  "tenants": {
    "acme-insurance": {"legal_holds_file": "acme-holds.json"},
    "harbor-mutual": {
      "claims_source": "http",
      "claims_api_url": "https://claims.harbor.example",
      "claims_api_token_env": "HARBOR_CLAIMS_API_TOKEN"
    }
  }
}
```

The tenant of a request comes from the verified identity: the `OIDC_TENANT_CLAIM` of a checked token, or the tenant recorded with a service key. No header, query parameter, path or body field selects it. An identity whose tenant is not in the file gets 403. An identity belongs to one tenant.

## Requirements

- `VECTOR_STORE=postgres` and `STATE_STORE=postgres`. Outside development and test, `OBJECT_STORAGE_PROVIDER=s3` as well.
- A Postgres role that row-level security applies to. Outside development and test, the application refuses to start as a superuser or a `BYPASSRLS` role. See [Database role](local-and-production.md#database-role).
- `TENANT_ID` names one of the listed tenants. The command-line scripts and the MCP server work on that tenant; it has no other privilege.
- The identity provider must control the tenant claim. If users can edit the attribute behind it, they can choose their tenant.

A configuration that breaks one of the first three stops the application at startup.

## What a tenant can set

| Key | Replaces |
|---|---|
| `claims_source`, `claims_api_url` | `CLAIMS_SOURCE`, `CLAIMS_API_URL` |
| `claims_api_token_env` | the name of the environment variable that holds this tenant's token |
| `claims_file` | `CLAIMS_FILE` |
| `claim_acl_source`, `claim_acls_file` | `CLAIM_ACL_SOURCE`, `CLAIM_ACLS_FILE` |
| `legal_holds_file` | `LEGAL_HOLDS_FILE` |
| `answer_guard_allowed_domains` | `ANSWER_GUARD_ALLOWED_DOMAINS` |
| `sqs_queue_url`, `sqs_dlq_url` | `SQS_QUEUE_URL`, `SQS_DLQ_URL` |

A key left out takes the deployment's setting. The exceptions are claims files, assignment files and legal holds, which have no shared default: the application refuses `CLAIMS_FILE`, `CLAIM_ACLS_FILE` and `LEGAL_HOLDS_FILE` beside `TENANTS_FILE`, and refuses the same claims, assignment or legal holds file for two tenants. A tenant with its own `claims_api_url` does not inherit `CLAIMS_API_TOKEN`. Relative paths start at the folder of the tenants file.

A tenant with its own `sqs_queue_url` does not inherit `SQS_DLQ_URL`; set `sqs_dlq_url` to give it a dead-letter queue, which is only allowed beside `sqs_queue_url`. Both keys require `QUEUE_PROVIDER=sqs`. No two tenants can set the same `sqs_queue_url`, none can set it to `SQS_QUEUE_URL` (leave it out to share the deployment queue), and no dead-letter queue URL can match any active ingestion queue.

A message is only accepted from its tenant's queue. Before you move a tenant to its own queue, let the shared queue drain, or that tenant's waiting messages go to the dead-letter queue. Point its S3 event notifications, if you use them, at the new queue. If every tenant has its own queue, nothing reads `SQS_QUEUE_URL`.

A tenant id has at most 64 characters: letters, digits, `.`, `_` and `-`, starting with a letter or digit. Unknown keys, duplicate ids and ids that differ only in case are refused.

Every claim record from an HTTP claims system must carry `tenant_id`, and a record for another tenant is rejected. This catches an adapter that ignores `X-Tenant-ID`. See [claims-source.md](claims-source.md).

## What is separate and what is shared

| Data | How tenants are kept apart |
|---|---|
| Documents, chunks, search | A store per tenant, a tenant filter in the queries, and row-level security bound each time a pooled connection is taken |
| Source files | One S3 prefix per tenant |
| Claims, assignments, legal holds | One source, one cache, one holds file and one set of hold records per tenant |
| Audit log | One hash chain per tenant |
| Job records, rate limits | Keyed by tenant |
| Queue | Shared, unless a tenant sets `sqs_queue_url`. Each message carries its tenant; a worker gives it to that tenant's stores, and sends a message for an unlisted tenant to the dead-letter queue. On the shared queue, the worker reads up to `WORKER_FAIR_BATCH_SIZE` messages (default 10) and tenants take turns within that batch |
| Embedding, reranking and chat models | Shared |
| Metrics | Totals for the deployment, with no tenant label |

One tenant can hold at most `MAX_TENANT_CONCURRENCY_SHARE` (default 0.75) of the chat slots, and the same share of the upload slots, on each replica. Past that it gets 503, counted in the metrics as `tenant_concurrency`.

## Maintenance

`scripts/for_each_tenant.py` runs one maintenance script for every tenant in turn. It carries on after a failure and exits with the first failing code.

```bash
python scripts/for_each_tenant.py verify_audit_chain.py
python scripts/for_each_tenant.py reconcile_storage.py
python scripts/for_each_tenant.py expire_documents.py --older-than-days 2555
python scripts/for_each_tenant.py legal_holds.py import-file --if-configured
```

`--if-configured` skips a tenant that has no holds file instead of failing. `for_each_tenant.py` runs `legal_holds.py` only with `import-file` or `list`: place and release a hold one tenant at a time, with `TENANT_ID` set.

To work on one tenant, set `TENANT_ID`: `TENANT_ID=harbor-mutual python scripts/purge_claim.py --claim-id ...`. Purging a claim is always run this way, because two tenants can use the same claim number.

To add or remove a tenant, or to change a tenant's settings, edit the file and restart the replicas. Removing a tenant stops access and keeps its data. A message still queued for it goes to the dead-letter queue, so let the queue drain first.

To move from one deployment per tenant, use the same database and bucket, list the existing tenant ids and set the variables above per tenant. The data is already keyed by tenant, so nothing is migrated.

> **Warning: never share a queue with workers from before multi-tenancy.** Those workers ignore `tenant_id`. One that reads another tenant's message can delete or index that tenant's document in its own corpus. Before you enable `TENANTS_FILE` with more than one tenant, either drain the queue and stop every older single-tenant worker that reads it, or move the new deployment to its own dedicated queue.

## Limits

- All tenants share one database, one bucket, one KMS key and one set of AWS credentials. A tenant that needs its own key or account needs its own deployment.
- Turns on the shared queue are taken only within a batch of `WORKER_FAIR_BATCH_SIZE` messages (1 to 10, default 10). A large upload batch from one tenant still delays messages queued behind it. A tenant that must not wait in that line can have its own `sqs_queue_url`. One worker still processes one message at a time, so a slow document delays the next turn.
- With S3 event ingestion, whoever can write under a tenant's inbound prefix can add documents to that tenant. Grant each writer its own prefix only.
- CI runs two tenants against Postgres, Keycloak and AWS emulators. It has not been run against a real AWS account or a production identity provider.

## What tests this

`tests/test_multi_tenant.py` gives two tenants the same claim numbers and filenames and checks each API route, the worker, the holds, the audit chains, the limits and interleaved requests on a shared pool. `tests/test_fair_ingestion.py` covers bounded round-robin batching, visibility renewal, malformed JSON safety, dedicated per-tenant SQS queues, cross-tenant spoofing rejection, and queue configuration validation. The Compose stack runs in this mode with two tenants, and `deploy/stack/e2e.py` checks the boundary over HTTP. The kind cluster runs with one tenant and covers the default mode.
