# Legal holds: closing the gap before the commit

Status: **approved by the owner and built** (2026-12-30). The sections below are the design as built.

## The problem

Holds live in a JSON file and documents live in a database. A delete or replacement reads the file
one last time and then commits. A hold saved between those two steps is missed. The file cannot
fix this alone: an editor, a git deploy or a Kubernetes ConfigMap update takes no lock, and in a
multi-replica deployment the new file reaches each replica at a different time. Nothing marks the
moment from which a hold counts.

So the design has to supply two things: a lock shared by placing and deleting, and a clear moment
at which a hold is **accepted**.

## Options

| Option | Closes the gap? | Verdict |
|---|---|---|
| A. Keep the file, check once more or faster | No. Any check before the commit leaves a gap | Rejected |
| B. Keep the file, add a lock file that a "place" command and every delete take | On one machine only. Replicas share no file lock, and a mounted holds file is read-only | Rejected |
| C. Keep the file, use a Postgres advisory lock around editing it | No. The lock covers the edit, not the file's later arrival on other replicas | Rejected |
| D. Hold records in a database, checked under a lock that placing a hold also takes | Yes, on every replica | **Recommended** |
| E. D, enforced by a Postgres trigger that runs at commit | Yes, and it also covers direct SQL. It has no SQLite equivalent and cannot see the file | Possible later addition |

## Recommended design (D)

### The rule

A document is held when the **hold records or the holds file** say so. Either one is enough. If
either cannot be read, the delete or replacement is refused.

### Placing a hold

A new command, run by an operator with the application's configuration:

```
python scripts/legal_holds.py place CLM-2024-0193 --reason "Litigation, matter 24-0871" --by counsel
python scripts/legal_holds.py place --everything --reason "..." --by counsel
python scripts/legal_holds.py release CLM-2024-0193 --reason "..." --by counsel
python scripts/legal_holds.py list
python scripts/legal_holds.py import-file
```

A hold is accepted when `place` or `import-file` exits 0. `place` also prints how many documents
the claim has, when they can be counted. Any other exit means the hold may not have been accepted. There is still no web
API for this, for the reason the retention schedule gives.

Release never deletes a record; it stamps who released it, when and why. Each change writes a
`legal_hold_change` audit event that names the person given in `--by` and the system user. Today's
event cannot say who made a change.

### Deleting or replacing

Both stores, for every delete and replacement:

1. Make the database changes, as today.
2. Take the holds lock.
3. Read the hold records and the holds file.
4. Held or unreadable: roll back. Otherwise commit, which releases the lock.

Two outcomes are possible. A hold accepted before step 2 is seen, and the change rolls back. A
hold placed after step 2 waits for the commit, so it is accepted only once the change is finished.
The lock is taken last so that a hold wins whenever it can, and so that `place` waits for a commit
rather than for a long upload.

### Postgres

- Migration `0008` adds `legal_holds`, one row per hold, keyed by `tenant_id`, with forced
  row-level security like the other tenant tables. A trigger rejects DELETE and TRUNCATE.
- The lock is a transaction-level advisory lock per tenant. Deletes take it shared, so they do not
  block each other. `place`, `release` and `import-file` take it exclusively.
- The check is a separate statement after the lock. Under READ COMMITTED it therefore sees every
  hold committed before the lock was granted.

### SQLite

- Holds go in a second file beside the store: `rag_store.holds.db` for `rag_store.db`. In the same
  file, `place` would have to wait for the whole delete or upload, and could never stop it.
- The lock is `BEGIN IMMEDIATE` on that file, held through the document commit.
- `rag_store.db` records that the holds file exists. If the holds file later goes missing, deletes
  and replacements are refused.

### Each path

| Path | Change |
|---|---|
| Delete, replacement, queued worker jobs | Covered by the two stores |
| Claim purge, retention run | Each document is covered by the store. A hold accepted part way keeps the rest, and the result is `held`, as today |
| `pg_migrate.py` | Copies the SQLite hold records to Postgres first, then again in the transaction that commits the documents, under both locks, after checking every replaced claim. It stops if a hold is active in SQLite and released in Postgres |
| Audit prune, `collect_source_garbage.py`, `ingest_all.py`, rebuild and load-test scripts | Also read the hold records. Prune checks under the lock. The collector checks before each file |

### Several tenants

`TENANTS_FILE` already requires Postgres, so this is the Postgres design with one lock and one set
of rows per tenant. The command acts on `TENANT_ID` and refuses to guess when several tenants are
configured. `for_each_tenant.py` may run `import-file` and `list`, but not `place` or `release`,
because a claim id names a different claim in each tenant.

### Existing `LEGAL_HOLDS_FILE` deployments

- The file keeps working with no change, including the refusal when it cannot be read.
- A hold that exists **only in the file** keeps today's small gap, because saving a file is not an
  acceptance. To close it, run `import-file` after each edit. The docs will say this plainly.
- `import-file` only adds. It lists records that are no longer in the file and does not release
  them: a replica with an old copy of the file must not be able to release a hold.
- Releasing a hold that is in both places takes both steps. `release` says so when the file still
  names the claim.
- Upgrade: run `alembic upgrade head` (Postgres), start the new version, run `import-file` once.
  Without the migration, the new version refuses deletes and replacements.
- All replicas and workers must run the new version before `place` is relied on, since an old one
  does not read the records.

## What this does not cover

- Someone with direct database or bucket access, as today. Option E would cover part of this.
- Restoring an old backup brings back the holds of that date. The restore guide will tell the
  operator to compare `list` with counsel's record. SQLite backups must include the second file.
- A document deleted before the hold was accepted.

## Tests

- Both stores, for delete and replacement: place a hold after the database write and before the
  commit, then check that the document, its chunks and its source file are still there.
- Both stores: start `place` while a change is between its check and its commit, and check that it
  is accepted only after that commit.
- The first case again for purge, the retention run and `pg_migrate.py` with several claims.
- Two tenants: a hold in one neither blocks nor protects the other.
- File only, records only, both, a missing table, a missing SQLite holds file, `import-file` twice.
- `tests/test_hold_records.py` covers these on SQLite and, with `POSTGRES_DSN` set, on Postgres
  (`pgvector/pgvector:pg16`).
