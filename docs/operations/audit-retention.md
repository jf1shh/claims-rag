# Archiving and expiring the audit log

How old audit events leave the database without the log becoming something that can be quietly shortened. Applies to `STATE_STORE=postgres`. Added 2026-12-04.

**Evidence and limits.** Everything here runs in CI against Postgres, including as a table owner that row-level security applies to. It has not been run on a production database or against write-once object storage; storing the archive files safely is yours to arrange.

## Why it works this way

`audit_events` is append-only: a trigger rejects `UPDATE`, `DELETE` and `TRUNCATE`, and every event carries a hash chained to the tenant's previous event. A retention schedule still needs events to leave eventually. Before this, the only way was to drop the trigger by hand, after which the chain no longer verified.

Now events leave through one path, in three steps, and the chain stays verifiable from the first event ever recorded:

1. **Export** writes the tenant's events up to a cutoff to an archive file and a manifest. Nothing is deleted.
2. **Verify** recomputes an archive's hash chain from the file alone. No database and no configuration, so an auditor can do it years later.
3. **Prune** deletes exactly the events one verified archive holds and records a **checkpoint** in the same transaction. The live chain starts from the checkpoint from then on.

Events deleted any other way leave the first remaining event linked to nothing, and `scripts/verify_audit_chain.py` reports it.

## The steps

Run them with the application's configuration (`TENANT_ID`, `POSTGRES_DSN`, `STATE_STORE=postgres`), once per tenant. With `TENANTS_FILE`, set `TENANT_ID` for each run, or use `scripts/for_each_tenant.py` where the same arguments fit every tenant ([multi-tenant.md](multi-tenant.md)).

```bash
# 1. Archive events older than seven years. Deletes nothing.
python scripts/archive_audit_log.py export --older-than-days 2555 --out-dir /secure/audit-archive
#    -> audit-<tenant>-<first seq>-<last seq>.jsonl.gz and the same name with .manifest.json

# 2. Copy both files to write-once storage (S3 Object Lock, a WORM share). Then check them where they now live:
python scripts/archive_audit_log.py verify /secure/audit-archive/audit-acme-1-48211.jsonl.gz

# 3. Remove those events from the database. Without --yes it only reports.
python scripts/archive_audit_log.py prune /secure/audit-archive/audit-acme-1-48211.jsonl.gz
python scripts/archive_audit_log.py prune /secure/audit-archive/audit-acme-1-48211.jsonl.gz --yes
```

**After step 3 the archive is the only copy of those events.** Do step 2 properly first. Database backups older than the prune still contain them until those backups expire.

Prune refuses, and deletes nothing, when:

- the archive file does not match its manifest, or its chain does not verify;
- the archive belongs to another tenant than `TENANT_ID`;
- the live log does not start exactly where the archive starts (it was pruned already, or an older archive has to go first), or does not hold exactly the archive's events;
- the live chain itself does not verify (an archive of a damaged log would launder the damage; export refuses for the same reason);
- a hold on everything is in force, recorded or in `LEGAL_HOLDS_FILE`, or the hold records cannot be read ([retention-schedule.md](../governance/retention-schedule.md)). A hold on single claims does not stop a prune, because archiving destroys nothing: keep every archive that covers a held claim;
- the newest event in the archive is younger than `--min-age-days` (default 365). This is a guard against a mistyped cutoff, not your retention period: set the period with `--older-than-days` at export.

It writes one `audit_archive` event to the live log with the archive's name, SHA-256 and event count, so the log itself records that it was shortened, when and by whom.

**Who can prune.** Only the role that owns `audit_events`: prune disables the append-only trigger, deletes and re-enables it inside one transaction, under a lock that keeps every other session out of the table until the commit. No session ever sees the table without its trigger, and a failure rolls everything back. In the reference layout (`deploy/stack/init_db.sql`) the application role is the owner, and row-level security limits it to its own tenant's events. A role with only read and write grants cannot prune.

## Verifying afterwards

```bash
python scripts/verify_audit_chain.py
#   {"ok": true, "events": 51230, "archived_events": 48211, "head_hash": "...", ...}

python scripts/verify_audit_chain.py --archive /secure/audit-archive/audit-acme-*.jsonl.gz
#   adds "archives": 3, "full_history_verified": true
```

- `events` still counts every event the tenant ever recorded. `archived_events` says how many of them are in archive files.
- With `--archive`, every archive is verified, the archives must follow one another without a gap, and the last one must end where the live log starts. `full_history_verified` is true when that holds and the oldest archive starts at the first event.
- `--expect-events` and `--expect-head` (the head you recorded outside the database) keep working across a prune for any position still in the table and for a position where an archive ended. A position inside an archive is checked with `--archive`.
- The restore drill (`scripts/restore_drill.py`) starts each tenant's chain from its checkpoint and compares the checkpoint table like any other. A restored copy that ends inside a range the live database has since archived cannot be matched against the live log; check it against the archive files.

## The archive format

One gzip file of JSON lines, oldest event first:

```json
{"seq": 17, "recorded_at": "2019-11-02T14:03:11+00:00", "payload": "{...the event as recorded...}", "prev_hash": "...", "hash": "..."}
```

`hash` is `sha256(prev_hash + "\n" + payload)`, exactly as in the table. The manifest gives `tenant_id`, `first_seq`, `through_seq`, `events`, `events_before` (events archived earlier), `start_hash`, `head_hash`, the first and last `recorded_at`, and the file's `archive_sha256`. The same events always produce the same bytes.

The archive holds what the audit log holds: who did what to which claim and file, and which sources an answer cited. It never holds a question or an answer. Protect it like the audit log.

## What this does not do

- It does not decide your retention period. That is a legal decision per jurisdiction and line of business.
- It does not move files to write-once storage or delete expired archives. Use your storage's lifecycle rules for the second.
- It does not apply to `STATE_STORE=local`, where the audit log is a JSONL file without a hash chain.
