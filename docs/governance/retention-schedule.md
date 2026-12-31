# Retention schedule

What ClaimsRAG keeps, where, what removes it, and how a legal hold stops the removal. Added 2026-12-04.

**What this is and is not.** This lists every kind of record the application holds and the mechanism that removes each one. The periods themselves are the insurer's: state insurance regulations set minimum retention for claim files and they differ by state, and litigation and regulatory holds override any schedule. The "Period" column below is for you to fill in with counsel and records management. Nothing here runs on a timer by default: until you schedule the commands, documents and audit events are kept indefinitely.

## The schedule

| Record | Where it lives | Removed by | Period (yours to set) | Under a legal hold |
|---|---|---|---|---|
| Claim documents: the indexed text, embeddings and the stored source file | Postgres and the S3 bucket | `scripts/expire_documents.py --older-than-days N --apply`, per tenant. A claim's documents go together, once the newest is older than N days | ______ | A held claim is skipped and reported |
| Global reference documents: guidelines, endorsements, state codes | Postgres and the S3 bucket | A person with `documents:delete` (`POST /api/delete`). Never by the retention run | Until superseded | Frozen only by `hold_everything` |
| Audit events | Postgres `audit_events` | `scripts/archive_audit_log.py export`, then `prune` ([audit-retention.md](../operations/audit-retention.md)). Prune refuses events newer than 365 days unless told otherwise | ______ in the database | `prune` refuses under `hold_everything` |
| Audit archives | Storage you choose (write-once) | Your storage's lifecycle rule | ______ | Yours to enforce: keep archives that cover a held claim |
| Ingestion job rows: filename, checksum, status. No document content | Postgres | Automatically after `JOB_RETENTION_DAYS` (default 30), and with the claim when it is purged | 30 days | Not held: they are operational records |
| Older versions of an overwritten source file | S3 noncurrent versions | Your bucket lifecycle rule. A delete through the application removes every version at once | ______ (your backup window) | Yours to enforce: suspend the lifecycle rule |
| Database backups and snapshots | Your database provider | The provider's backup retention | ______ | Yours to enforce |
| Application logs: request ids, subjects, outcomes, timings. The application's own lines carry no questions, answers or document text; a proxy or a model endpoint beside it may log more | Your log platform | Your log platform | ______ | Yours to enforce |
| Questions and answers | Not stored. The audit event for a chat records who asked, about which claim, and the sources cited | n/a | n/a | n/a |
| Rate-limit counters, staged uploads | Postgres, the ingestion queue | Automatically, within minutes or when the upload is indexed | n/a | n/a |

**A deleted document is not gone from backups.** A purge or an expiry removes the document from the live database and every version from the bucket. Database backups taken before it still contain the indexed text until they expire. Your real deletion time is the retention period plus the backup retention: state both when you answer a deletion request.

## Expiring claim documents

```bash
# Report what would be removed. Deletes nothing.
python scripts/expire_documents.py --older-than-days 2555

# Delete, and only claims the claims system reports as closed.
python scripts/expire_documents.py --older-than-days 2555 --require-status closed --apply
```

`2555` (seven years) is an example, not a recommendation. Run it once per tenant with the application's configuration, from a scheduler you control; with `TENANTS_FILE`, `scripts/for_each_tenant.py` runs it for each. The output is JSON: keep it with your records of disposal.

- The age of a claim is the upload date of its **newest** document. One recent upload keeps the whole claim.
- `--require-status` asks the claims system (`CLAIMS_SOURCE`) for each candidate's status. A claim it does not know is skipped. If it cannot be reached, the run stops before deleting anything.
- A claim that is held, or that has an upload or delete in progress, is skipped and listed.
- Each claim removed is a `claim_purge` audit event with `reason: "retention"`, the period used and the counts. It never lists filenames.
- The index row is deleted first and the stored file second. If the second step fails, the file is left with nothing pointing at it: `python scripts/collect_source_garbage.py` lists such files and `--apply` removes them. Run it after a retention run.
- Upload dates are stored as server-local time without a zone, so treat the cutoff as accurate to a day, not to an hour.

Without `--require-status`, age alone decides. That is only right if no claim stays open longer than your retention period; use the status check when you have a claims system connected.

## Legal holds

A hold means: preserve everything for this claim until told otherwise. There are two places to put one, and a claim is held when either says so:

- **Hold records** in the database, placed with `scripts/legal_holds.py`. Use these.
- **A holds file**, `LEGAL_HOLDS_FILE`, that counsel or records management controls.

### Placing and releasing a hold

Run the command with the application's configuration. With `TENANTS_FILE`, set `TENANT_ID` to the tenant you mean.

```bash
python scripts/legal_holds.py place CLM-2024-0193 --reason "Litigation, matter 24-0871" --by counsel
python scripts/legal_holds.py place --everything --reason "Regulator request 24-11" --by counsel
python scripts/legal_holds.py release CLM-2024-0193 --reason "Matter closed" --by counsel
python scripts/legal_holds.py list          # active holds; --all adds the released ones
python scripts/legal_holds.py import-file   # records the holds of LEGAL_HOLDS_FILE
```

**A hold is accepted when `place` or `import-file` exits 0.** From then on no replica can delete or replace a document of the claim. A change that was already under way either committed before the hold was accepted or sees the hold and rolls back. Any other exit means the hold may not have been accepted: run the command again, which never records the same hold twice. A document deleted before the hold was accepted is gone, so `place` prints how many documents the claim has. Check that number and the printed `tenant_id`: a hold on a mistyped claim or the wrong tenant also exits 0.

`import-file` exiting 0 does not show that a given claim is recorded. It also exits 0 for a file with no holds, and with `--if-configured` when there is no file at all. It covers one tenant. After it, run `list` and check that the claims you expect are there.

One claim can have several holds, for separate matters, and releasing one of them needs its `--hold-id`. A release stamps who released the hold, when and why. The record itself is never edited or deleted. `place` and `release` each write a `legal_hold_change` audit event that names the person given in `--by` and the system user. `import-file` writes one event for the whole run, listing up to 50 claims. If the audit event cannot be written, the change stands and the command says so: record it by hand.

### The holds file

```json
{
  "hold_everything": false,
  "holds": [
    {"claim_id": "CLM-2024-0193", "reason": "Litigation, matter 24-0871", "placed_by": "counsel", "placed_at": "2026-11-02"}
  ]
}
```

Only `claim_id` is required. `hold_everything` freezes every delete and replacement in the tenant, global documents included.

**A hold that is only in the file can still be missed** by a delete or replacement that is between its last check and its commit, because saving a file takes no lock. Run `import-file` after every edit to close that gap. `import-file` only adds: it lists recorded holds whose entry has left the file and does not release them, so that an old copy of the file cannot release a hold. A hold that is both in the file and in the records takes two steps to release: remove the entry and run `release`.

### What a hold stops

While a claim is held, the application refuses to:

- delete one of its documents (`POST /api/delete` answers 409);
- purge the claim (`DELETE /api/claims/{id}` answers 409; `scripts/purge_claim.py` exits 3);
- expire it in a retention run;
- under `hold_everything` only: prune audit events, or remove unreferenced files with `collect_source_garbage.py --apply` (exit 3);
- replace one of its documents by uploading a file with the same name (409). New documents can still be added;
- carry out a delete or a replacement that was queued before the hold was placed. The ingestion worker fails that job and does not retry it.

Each refusal is an audit event with outcome `held`.

A hold does not stop a held claim's document from being retired or brought back ([document-currency.md](document-currency.md)): that changes whether answers use it and destroys nothing.

**How it fails.** Towards preserving. A file that cannot be read at startup stops the application. Once running, the file is re-read within a few seconds of a change; if the new copy is unreadable or the file is gone, the last good copy stays in force and an error is logged. Deleting or replacing a document reads the file again just before it commits and is refused while the file cannot be read, since a new hold could be missed. A hold in the file is released by removing its entry, never by removing the file. The records fail the same way: when they cannot be read (the migration has not run, or the SQLite holds file is missing), every delete and replacement is refused.

**Who changed the file.** A change picked up by a running replica is recorded as a `legal_hold_change` audit event listing the claims added and released, up to 50 of each (each replica records it, so expect one event per process). The application cannot know who edited the file, and a change made while nothing is running is not recorded. Keep the file in version control with review, and mount it read-only.

**What a hold does not cover.** It governs what this application does. It does not stop:

- someone deleting objects from the bucket directly (bucket versioning keeps the older version; [backup-restore.md](../operations/backup-restore.md));
- a database administrator deleting rows;
- your bucket lifecycle rule expiring old versions, or backups expiring;
- the job-row sweep, which removes operational rows and no document content;
- audit events being archived. Archiving moves events to a file and destroys nothing as long as you keep the archive.

When a hold is placed, also suspend the lifecycle rules and backup expiry that could touch that claim's data. The incident runbook's "Preserving evidence" section says the same for an incident.

**Mounting the file.** The Compose stack (`deploy/stack/docker-compose.yml`) mounts `deploy/stack/legal_holds.json` read-only into both replicas. The Kubernetes base does not include a holds file: mount one from a ConfigMap or a Secret and point `LEGAL_HOLDS_FILE` at it. The kind overlay shows how ([`deploy/k8s/overlays/kind/legal-holds-patch.yaml` `name: legal-holds`](../../deploy/k8s/overlays/kind/legal-holds-patch.yaml)): the same file, read-only in every replica, and the `image` workflow runs the hold checks of the end-to-end test against it in the kind cluster.

## Where the records live, and upgrading

On Postgres the records are the `legal_holds` table, made by Alembic revision `0008`. Every tenant sees only its own rows. On SQLite they are a second file beside the store, `rag_store.holds.db` for `rag_store.db`. The store remembers that the file exists, so a missing file is an error and not an empty list. Back it up with the store ([backup-restore.md](../operations/backup-restore.md)).

To upgrade a deployment:

1. Run `alembic upgrade head` (Postgres). Until revision `0008` is applied, the new version refuses every delete and replacement.
2. Start the new version on every replica and worker before you rely on `place`. An older one does not read the records.
3. Run `scripts/legal_holds.py import-file` once, and again after every edit of the holds file.

`pg_migrate.py` copies the SQLite hold records into Postgres together with the documents. It stops if a hold is still active in SQLite but was released in Postgres. After the cutover, place holds in Postgres only.

## Limits

- Holds are per tenant: the records, and `LEGAL_HOLDS_FILE` for a deployment with one tenant or `legal_holds_file` in [`TENANTS_FILE`](../operations/multi-tenant.md) for several. There is no API to place a hold; that is deliberate, since a hold placed through the application could be released through it.
- The retention run has been exercised in CI against SQLite and Postgres with an S3 emulator, not against a production corpus. Run it without `--apply` first and read the report.
- Nothing here is legal advice. The schedule is a template for the insurer's records policy to fill in.

## What tests this

The `image` workflow's end-to-end test on the Compose stack holds one claim and checks, against two production-mode replicas with Postgres and the S3 emulator, that a new document is accepted, that both replicas refuse to delete it, that a replacement upload and an admin purge are refused, and that the document is still there. `tests/test_legal_hold.py` (the holds file and each way it can fail, the store guard, the purge, the worker, the API's 409s and audit events, the command line) and `tests/test_expire_documents.py` (which claims expire, the status check, the audit event, a failure part-way through). The pinned controls are [`backend/legal_hold.py` `class LegalHoldError`](../../backend/legal_hold.py), [`backend/legal_hold.py` `def guard_store`](../../backend/legal_hold.py) and [`scripts/expire_documents.py` `"reason": "retention"`](../../scripts/expire_documents.py).
