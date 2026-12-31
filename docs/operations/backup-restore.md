# Backup and restore

What has to be backed up in a production deployment (`VECTOR_STORE=postgres`, `STATE_STORE=postgres`, `OBJECT_STORAGE_PROVIDER=s3`), how to prove a backup restores, and how to put the pieces back together. Added 2026-12-04.

**Evidence and limits.** The restore drill and the storage reconciliation run in CI against Postgres with pgvector and against an S3 emulator (moto). Nothing here has been run against Amazon RDS, real S3 or a real KMS key: the provider steps below are the standard ones for those services, written from their documentation, and your first drill on real infrastructure is the test of them.

## What holds state

| State | Where | Lost if it is gone | Backed up by |
|---|---|---|---|
| Index: documents, parent and child chunks, embeddings | Postgres | Search and citations, until every document is uploaded again | Database backup |
| Audit log (`audit_events`) | Postgres | The record of who asked, uploaded, downloaded and deleted what. It cannot be rebuilt | Database backup, plus the head hash you keep outside the database |
| Legal hold records | Postgres (`legal_holds`). On SQLite, the file beside the store (`rag_store.holds.db`) | Who was held, by whom and when. Documents under a lost hold can be deleted again | Database backup. On SQLite, back the holds file up with the store |
| Archived audit events | The files `scripts/archive_audit_log.py` wrote ([audit-retention.md](audit-retention.md)) | The events themselves: after a prune the archive is the only copy | Write-once storage of your choosing |
| Ingestion job records, rate-limit window | Postgres | Job status for recent uploads; rate limits restart empty. Both recover on their own | Database backup (not worth a separate one) |
| Source documents | S3 bucket, one prefix per tenant, SSE-KMS | Downloads of the original file. Indexed text and citations keep working | Bucket versioning, and replication if you need a second region |
| The KMS key | KMS | Every source document: without the key the objects cannot be read | KMS (never schedule the key for deletion while the bucket holds data) |
| Ingestion queue and dead-letter queue | SQS | Uploads not yet indexed. The staged bytes are still in S3; the user uploads again | Not backed up |
| Configuration and secrets | Your secret store and deployment manifests | Nothing, if they are in version control and a secret manager | Those systems |
| Claim records and assignments | The claims system (`CLAIMS_SOURCE=http` or `file`) | Nothing: ClaimsRAG holds only a short cache | The claims system |

The models (embedding, reranker) are not state, but **the embeddings in the index only mean something with the embedding model that wrote them**. Restore the database together with the same `EMBEDDING_MODEL` and revision. Each document records the model that embedded it, and outside development the application refuses to start when a restored corpus was embedded by another model than the configured one ([model-register.md](../governance/model-register.md), "Changing the embedding model").

## Database

1. **Use the provider's continuous backup.** On a managed Postgres, turn on automated backups with point-in-time recovery and set the retention to match your retention schedule. A restore creates a new instance: point `POSTGRES_DSN` at it once the drill below has passed.
2. **Take logical dumps as a second copy** if you need one outside the provider. Use a backup role, not the application role:

   ```sql
   CREATE ROLE claimsrag_backup LOGIN PASSWORD '...' NOSUPERUSER BYPASSRLS IN ROLE pg_read_all_data;
   ```

   ```bash
   pg_dump --format=custom --file claimsrag-$(date -u +%F).dump "postgresql://claimsrag_backup@db/claimsrag"
   ```

   **The application role cannot take a backup.** Row-level security is forced on every tenant table, so `pg_dump` as that role stops with an error, and with `--enable-row-security` it silently writes one tenant's rows (or none). `scripts/restore_drill.py` refuses a role that is neither a superuser nor `BYPASSRLS` for the same reason.
3. **Restoring a dump into a new server needs the roles first.** Roles are not in a database dump. Create the application role (see `deploy/stack/init_db.sql`) before `pg_restore`, or the policies and ownership cannot be restored. Use client tools of the same major version as the server.
4. **Encrypt the dump and treat it like the database.** It contains every tenant's document text and the audit log.

### The restore drill

A backup that has never been restored is a hope. `scripts/restore_drill.py` dumps the database, restores it into a scratch database on the same server, compares the two, and drops the scratch copy:

```bash
python scripts/restore_drill.py --source-dsn postgresql://claimsrag_backup@db/claimsrag \
    --admin-dsn postgresql://admin@db/postgres        # a role that may CREATE DATABASE
```

It checks that every table has the same rows; that row-level security is still enabled and forced, with the same policies; that the audit log is still append-only (same triggers, and an `UPDATE` is rejected) and every tenant's hash chain verifies to the same head; that pgvector and every index are back; that nearest-neighbour queries return the same rows; and that the restored vector index answers. It prints JSON with each check, the row counts, each tenant's audit head and the time the dump, restore and comparison took. Exit code 0 is a pass, 1 a failed check, 2 means the drill could not run.

The dump and the comparison read one snapshot of the source, so the drill is exact on a database that is serving requests.

**Client tools must be the server's major version.** A newer `pg_restore` writes settings an older server rejects (version 17 and later emit `SET transaction_timeout`, which a version 16 server does not know), and an older `pg_dump` refuses a newer server. The drill checks both tools first and stops with exit code 2 and the two version numbers if they differ. `PG_DUMP_COMMAND` and `PG_RESTORE_COMMAND` replace the tools with any command, so the server's own image can supply them. The dump travels through stdin and stdout, so that command needs no access to this host's files:

```bash
export PG_DUMP_COMMAND="docker run --rm -i --network host -e PGPASSWORD postgres:16 pg_dump"
export PG_RESTORE_COMMAND="docker run --rm -i --network host -e PGPASSWORD postgres:16 pg_restore"
```

The application image carries no Postgres client tools, so from the image only the `--restored-dsn` form below works.

**A provider restore** (a snapshot or a point-in-time restore) is not made by `pg_restore`, and the copy is older than the live database. Restore it to a new instance, then compare without the dump step:

```bash
python scripts/restore_drill.py --source-dsn postgresql://claimsrag_backup@live/claimsrag \
    --restored-dsn postgresql://claimsrag_backup@restored/claimsrag --allow-older
```

With `--allow-older` the row-for-row comparison is replaced by the check that matters for a log that only grows: each restored audit chain must be an unbroken prefix of the live chain. A restored copy whose history was rewritten fails it even if its own chain is consistent. Use the same flag with `--dump-file` for an existing dump.

**How often.** Run the drill on a schedule (monthly is a reasonable start, and after every Postgres or pgvector upgrade) and keep the JSON output. Its `timings` are your measured restore time at your data size: use them, not a guess, when you state a recovery time objective. The recovery point objective is set by the backup you chose: seconds to minutes for point-in-time recovery, the dump interval for dumps.

## SQLite hold records

Back up `rag_store.holds.db` whenever you back up `rag_store.db` (a store whose name does not end in `.db` has its holds in the full name plus `.holds`). If the holds file is lost and there is no backup, the store refuses every delete and replacement, because it remembers that the file existed. **Removing that memory removes the protection until the holds are back.** Stop the application, every worker and every maintenance script first, and keep them stopped until the last step:

1. Remove the memory:

   ```bash
   sqlite3 rag_store.db "DELETE FROM store_meta WHERE key = 'legal_holds_file';"
   ```

2. Place every hold again from counsel's record with `scripts/legal_holds.py place`.
3. Check `scripts/legal_holds.py list` against that record, then start the application.

## Source documents

1. **Turn on bucket versioning.** A delete or overwrite made outside the application then leaves the older version in place.
2. **Deletes through the application stay final.** A document delete or a claim purge removes every version and delete marker of that object, so versioning does not keep data you were asked to remove. The application's role therefore needs `s3:ListBucketVersions` and `s3:DeleteObjectVersion`; without them it logs a warning and falls back to a plain delete, which on a versioned bucket leaves the content behind.
3. **Expire noncurrent versions with a lifecycle rule** set to your backup window, and state that window in the retention schedule: an overwritten version lives that long.
4. **Protect the key.** Losing the KMS key loses every document. Restrict who may schedule its deletion and alarm on it.

### After a restore: reconcile the index with storage

The database and the bucket are restored separately, so they can disagree. Run this per tenant (it uses `TENANT_ID`), with the same configuration as the application. With `TENANTS_FILE`, `python scripts/for_each_tenant.py reconcile_storage.py` checks every tenant:

```bash
python scripts/reconcile_storage.py                    # exit 1 if a source document is missing
python scripts/reconcile_storage.py --restore-deleted  # remove delete markers from missing objects, then check again
python scripts/collect_source_garbage.py               # objects no document points at; add --apply with writers stopped
```

- **`missing`**: the index points at an object that is not in the bucket. Answers and citations still work from the indexed text; downloading the original fails. `--restore-deleted` brings back objects deleted outside the application on a versioned bucket. For anything else, delete the document and upload it again. Uploading the same file again without deleting first does not help while its job record exists (`JOB_RETENTION_DAYS`): the upload is recognised as a duplicate.
- **`unreferenced`**: an object no document points at, typical after restoring the database to a point before some uploads. It is harmless and `collect_source_garbage.py --apply` removes it. If the documents should exist, upload them again instead.

## Putting a deployment back

1. Stop the replicas (or keep them out of rotation).
2. Restore the database to a new instance. Create the roles first if it is a new server.
3. Run the drill against it (`--restored-dsn`, with `--allow-older` if the old database is still readable; otherwise run `python scripts/verify_audit_chain.py --expect-events N --expect-head HASH` with the head you recorded outside the database).
4. Run `alembic upgrade head` if the application is newer than the backup.
5. Point `POSTGRES_DSN` at the restored instance. **Before you start any replica, worker or maintenance job**, bring the legal holds up to date for every tenant: a restore brings back the holds of the restore point, and a worker would carry out queued deletes without the newer ones. Run `scripts/legal_holds.py list --all`, apply the placements and releases made since in the order they were made, then check that the active holds match counsel's record.
6. Start one replica.
7. Run `scripts/reconcile_storage.py` for each tenant and resolve what it reports.
8. Start the remaining replicas. Tell users which period of uploads has to be repeated: everything after the restore point.
9. Record the incident: what was lost, the restore point, the drill output. The audit events between the restore point and the failure are gone; say so in the record instead of leaving a silent gap.

## What CI proves

- `tests/test_restore_drill.py` (the `postgres` job, with `pg_dump` and `pg_restore` taken from the Postgres container): a seeded two-tenant database is dumped, restored and compared; ten kinds of damage to the restored copy (a deleted row, row-level security switched off, a dropped policy, a disabled audit trigger, an edited audit event, a dropped vector index and others) each turn the matching check red; a write during the drill does not cause a false alarm; a rewritten audit history fails the prefix check; the application role is refused.
- `tests/test_reconcile_storage.py`: a lost object is reported by key; an object deleted outside the application on a versioned bucket is restored; a delete through the application leaves no version behind.
- The `image` workflow, after the end-to-end test on the Compose stack: a dump and restore of the database the two production-mode replicas just wrote to, compared by the drill, and a reconciliation of the index against the versioned bucket. That database holds the audit chain, job records, rate-limit rows and one document by then (the test deletes what it uploads, except the document it adds to a claim under legal hold), so the thorough vector checks are still the ones in the `postgres` job.
