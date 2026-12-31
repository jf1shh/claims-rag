"""Backup-and-restore drill for the Postgres state (index, job records, rate limits, audit log).

Takes a `pg_dump` of the database (or uses a dump file you already have), restores it into a
scratch database, and proves the restored copy is the same and still protected:

1. every table has the same rows (count and content digest);
2. row-level security is still enabled and forced on every tenant table, with the same policies,
   and the check constraints are the same;
3. the audit log is still append-only (same triggers; an UPDATE is rejected) and every
   tenant's hash chain verifies to the same head as in the source;
4. the pgvector extension and every index are back, a nearest-neighbour query returns the same
   rows in both databases, and the restored vector index answers a query.

A backup that has never been restored is a hope, not a backup. Run this on a schedule against
the newest backup and keep the JSON it prints as evidence.

The role in --source-dsn must be able to read every tenant's rows (a superuser, or a backup
role with BYPASSRLS). The application role cannot take a backup: row-level security is forced
on it, so `pg_dump` either refuses or, with --enable-row-security, silently dumps one tenant.

A fresh dump is compared row for row: it is taken from, and compared against, one snapshot of
the source, so the drill is exact on a database that is serving requests. An existing dump file
is older than the live database, so pass --allow-older with it (see below).

A managed database is restored by the provider, not by `pg_restore` (an RDS snapshot or a
point-in-time restore becomes a new instance). Point --restored-dsn at that instance and the
drill skips its own dump and restore. Such a copy is older than the live database, so add
--allow-older: the row-for-row comparison is replaced by a check that each restored audit chain
is an unbroken prefix of the live one, which is what "nothing was altered" means for a log that
only grows.

Exit code 0 when every check passes, 1 when one fails, 2 when the drill could not run.

    python scripts/restore_drill.py --source-dsn postgresql://backup@db/claimsrag
    python scripts/restore_drill.py --source-dsn ... --dump-file /backups/claimsrag-2026-12-04.dump --allow-older
    python scripts/restore_drill.py --source-dsn ... --restored-dsn postgresql://backup@restored/claimsrag --allow-older
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

GENESIS = "0" * 64
SAMPLE_QUERIES = 5
TOP_K = 10


def _with_database(dsn: str, database: str) -> str:
    """The same server and options, another database. Editing the URI path is not enough: a
    `?dbname=` option overrides it, and the drill would compare the source with itself."""
    from psycopg.conninfo import make_conninfo

    return make_conninfo(dsn, dbname=database)


def _tool(name: str) -> list[str]:
    """The command for a Postgres client tool: PG_DUMP_COMMAND / PG_RESTORE_COMMAND, or the tool on PATH.

    The override is a command prefix, so the server's own image can supply tools of the right
    version: `PG_DUMP_COMMAND="docker exec -i -e PGPASSWORD my-postgres pg_dump"`. The drill
    passes the dump through stdin and stdout, so the tool needs no access to this host's files.
    """
    return shlex.split(os.environ.get(f"{name.upper()}_COMMAND") or name)


def _dsn_parameters(dsn: str) -> dict:
    """The DSN as libpq reads it: percent-encoding decoded, query options included."""
    from psycopg.conninfo import conninfo_to_dict

    return conninfo_to_dict(dsn)


# What a client tool gets from the DSN through its environment.
_DSN_ENVIRONMENT = {"password": "PGPASSWORD", "service": "PGSERVICE", "hostaddr": "PGHOSTADDR", "sslmode": "PGSSLMODE",
                    "sslrootcert": "PGSSLROOTCERT",
                    "sslcert": "PGSSLCERT", "sslkey": "PGSSLKEY", "sslcrl": "PGSSLCRL"}


def _run(command: list[str], *, password_dsn: str, stdin=None, stdout=None) -> str:
    """Runs a Postgres client tool. The password goes through PGPASSWORD, not the command line,
    and the DSN's TLS settings go with it, so the tool verifies the server as psycopg does."""
    parameters = _dsn_parameters(password_dsn)
    environment = dict(os.environ)
    environment.update({variable: str(parameters[name])
                        for name, variable in _DSN_ENVIRONMENT.items() if parameters.get(name)})
    completed = subprocess.run(  # noqa: S603
        command, env=environment, stdin=stdin, stdout=stdout if stdout is not None else subprocess.PIPE,
        stderr=subprocess.PIPE, check=False)
    if completed.returncode != 0:
        name = next((part for part in command if part in ("pg_dump", "pg_restore")), command[0])
        raise RuntimeError(f"{name} failed: {completed.stderr.decode('utf-8', 'replace').strip()[-600:]}")
    return (completed.stdout or b"").decode("utf-8", "replace") if stdout is None else ""


def _require_matching_tools(server_dsn: str) -> None:
    """pg_dump and pg_restore must be the restore target's major version.

    A newer pg_restore writes settings an older server rejects (17 and later emit
    `SET transaction_timeout`, which a version 16 server does not know), and an older pg_dump
    refuses a newer server. Checked first, so the reason is stated instead of a failed restore.
    """
    import psycopg

    with psycopg.connect(server_dsn, autocommit=True) as conn:
        server = int(conn.execute("SHOW server_version_num").fetchone()[0]) // 10000
    for name in ("pg_dump", "pg_restore"):
        command = _tool(name)
        try:
            banner = subprocess.run([*command, "--version"], capture_output=True, text=True, check=False).stdout  # noqa: S603
        except OSError:
            banner = ""
        found = re.search(r"\(PostgreSQL\) (\d+)", banner)
        if not found:
            raise RuntimeError(f"{name} was not found. Install the PostgreSQL {server} client tools, or set "
                               f"{name.upper()}_COMMAND (see docs/operations/backup-restore.md)")
        if int(found.group(1)) != server:
            raise RuntimeError(
                f"{name} is version {found.group(1)} and the server is version {server}. Use client tools of the "
                f"server's major version: set {name.upper()}_COMMAND (see docs/operations/backup-restore.md)")


def _connection_args(dsn: str) -> list[str]:
    parameters = _dsn_parameters(dsn)
    # What the DSN leaves out is left out here too: psycopg and the tools then read the same
    # PGHOST and PGPORT, and fall back to the same defaults.
    args = []
    if parameters.get("host") or parameters.get("hostaddr"):
        args += ["--host", str(parameters.get("host") or parameters["hostaddr"])]
    if parameters.get("port"):
        args += ["--port", str(parameters["port"])]
    if parameters.get("user"):
        args += ["--username", str(parameters["user"])]
    return args


def _tables(conn) -> list[str]:
    rows = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename").fetchall()
    return [row[0] for row in rows]


def _table_digest(conn, table: str) -> tuple[int, str]:
    """Row count and an order-independent digest of every row's text form."""
    from psycopg import sql

    row = conn.execute(sql.SQL(
        "SELECT count(*), coalesce(md5(string_agg(h, '' ORDER BY h)), '') FROM (SELECT md5(t::text) AS h FROM {} t) s"
    ).format(sql.Identifier(table))).fetchone()
    return int(row[0]), row[1]


def _security(conn) -> dict:
    flags = {row[0]: [row[1], row[2]] for row in conn.execute(
        "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace ORDER BY relname").fetchall()}
    policies = [list(row) for row in conn.execute(
        "SELECT tablename, policyname, cmd, coalesce(qual, ''), coalesce(with_check, '') FROM pg_policies "
        "WHERE schemaname = 'public' ORDER BY tablename, policyname").fetchall()]
    triggers = [list(row) for row in conn.execute(
        "SELECT tgrelid::regclass::text, tgname, tgenabled::text FROM pg_trigger "
        "WHERE NOT tgisinternal ORDER BY 1, 2").fetchall()]
    constraints = [list(row) for row in conn.execute(
        "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE contype = 'c' AND connamespace = 'public'::regnamespace ORDER BY 1, 2").fetchall()]
    return {"row_level_security": flags, "policies": policies, "triggers": triggers, "constraints": constraints}


def _indexes(conn) -> list[list[str]]:
    return [list(row) for row in conn.execute(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY indexname").fetchall()]


def _extensions(conn) -> dict[str, str]:
    return {row[0]: row[1] for row in conn.execute("SELECT extname, extversion FROM pg_extension").fetchall()}


def _audit_chains(conn) -> dict[str, dict]:
    """Recomputes each tenant's audit hash chain. Same rule as `PgAuditSink.verify_chain`."""
    chains: dict[str, dict] = {}
    # A tenant whose older events were archived starts from its newest checkpoint
    # (scripts/archive_audit_log.py). A dump from before migration 0005 has no such table.
    if conn.execute("SELECT to_regclass('public.audit_checkpoints')").fetchone()[0] is not None:
        for tenant_id, head_hash, archived in conn.execute(
                "SELECT DISTINCT ON (tenant_id) tenant_id, head_hash, events_archived FROM audit_checkpoints "
                "ORDER BY tenant_id, id DESC"):
            chains[tenant_id] = {"ok": True, "events": int(archived), "head_hash": head_hash, "first_bad_seq": None}
    rows = conn.execute("SELECT tenant_id, seq, payload, prev_hash, hash FROM audit_events ORDER BY tenant_id, seq")
    for tenant_id, seq, payload, prev_hash, stored in rows:
        chain = chains.setdefault(tenant_id, {"ok": True, "events": 0, "head_hash": GENESIS, "first_bad_seq": None})
        if not chain["ok"]:
            continue
        expected = hashlib.sha256(f"{prev_hash}\n{payload}".encode("utf-8")).hexdigest()
        if prev_hash != chain["head_hash"] or stored != expected:
            chain.update(ok=False, first_bad_seq=seq)
            continue
        chain.update(events=chain["events"] + 1, head_hash=stored)
    return chains


def _audit_rejects_update(conn) -> bool | None:
    """True when an UPDATE of an audit event is rejected; None when there is no event to try."""
    import psycopg

    if conn.execute("SELECT 1 FROM audit_events LIMIT 1").fetchone() is None:
        return None
    try:
        with conn.transaction(force_rollback=True):
            conn.execute("UPDATE audit_events SET event = event WHERE seq = (SELECT min(seq) FROM audit_events)")
    except psycopg.Error:
        return True
    return False


def _nearest(conn, tenant_id: str, embedding: str, *, exact: bool) -> list[int]:
    with conn.transaction(force_rollback=True):  # the two settings end with this block
        if exact:  # a sequential scan, so both databases must agree row for row
            conn.execute("SET LOCAL enable_indexscan = off")
            conn.execute("SET LOCAL enable_bitmapscan = off")
        rows = conn.execute(
            "SELECT id FROM child_chunks WHERE tenant_id = %s ORDER BY embedding <=> %s::vector, id LIMIT %s",
            (tenant_id, embedding, TOP_K)).fetchall()
    return [row[0] for row in rows]


def _sample_embeddings(conn) -> list[tuple[str, str]]:
    return [(row[0], row[1]) for row in conn.execute(
        "SELECT tenant_id, embedding::text FROM child_chunks WHERE embedding IS NOT NULL ORDER BY id LIMIT %s",
        (SAMPLE_QUERIES,)).fetchall()]


def _is_prefix(source, tenant_id: str, restored_chain: dict) -> bool:
    """True when the restored chain's head is the source chain's event number `events`.

    `events` counts every event the tenant ever recorded, archived ones included. If the source
    has since archived past the restored head, only an archive boundary can still be matched
    here; anything else has to be checked against the archive files.
    """
    if restored_chain["events"] == 0:
        return True
    archived, boundary = 0, False
    if source.execute("SELECT to_regclass('public.audit_checkpoints')").fetchone()[0] is not None:
        row = source.execute(
            "SELECT events_archived FROM audit_checkpoints WHERE tenant_id = %s ORDER BY id DESC LIMIT 1",
            (tenant_id,)).fetchone()
        archived = int(row[0]) if row else 0
        boundary = source.execute(
            "SELECT 1 FROM audit_checkpoints WHERE tenant_id = %s AND head_hash = %s AND events_archived = %s",
            (tenant_id, restored_chain["head_hash"], restored_chain["events"])).fetchone() is not None
    if boundary:
        return True
    row = source.execute(
        "SELECT count(*) FROM audit_events WHERE tenant_id = %s AND seq <= "
        "(SELECT min(seq) FROM audit_events WHERE tenant_id = %s AND hash = %s)",
        (tenant_id, tenant_id, restored_chain["head_hash"])).fetchone()
    return int(row[0]) > 0 and archived + int(row[0]) == restored_chain["events"]


def compare(source, restored, *, allow_older: bool = False) -> dict:
    """Every check, as `{"checks": [{"name", "ok", "detail"}], "ok": bool, ...}`.

    `allow_older` is for a copy restored from an earlier moment (a snapshot, a point in time):
    tables may hold fewer or different rows than the source, so content is not compared, and
    each restored audit chain must be a prefix of the source chain instead of equal to it.
    """
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: object = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    source_tables, restored_tables = _tables(source), _tables(restored)
    check("the same tables are present", source_tables == restored_tables,
          {"missing": sorted(set(source_tables) - set(restored_tables)),
           "unexpected": sorted(set(restored_tables) - set(source_tables))})
    rows: dict[str, int] = {}
    for table in source_tables:
        if table not in restored_tables:
            continue
        before, after = _table_digest(source, table), _table_digest(restored, table)
        rows[table] = after[0]
        if not allow_older:
            check(f"{table}: rows and content match", before == after,
                  {"source_rows": before[0], "restored_rows": after[0]})

    before, after = _security(source), _security(restored)
    check("row-level security is enabled and forced on the same tables",
          before["row_level_security"] == after["row_level_security"], after["row_level_security"])
    protected = [name for name, (enabled, forced) in after["row_level_security"].items() if enabled and forced]
    check("at least one table is protected by row-level security", bool(protected), protected)
    check("tenant policies are the same", before["policies"] == after["policies"],
          [policy[:2] for policy in after["policies"]])
    check("triggers are the same and enabled", before["triggers"] == after["triggers"]
          and all(trigger[2] != "D" for trigger in after["triggers"]), after["triggers"])
    check("check constraints are the same", before["constraints"] == after["constraints"],
          [constraint[:2] for constraint in after["constraints"]])
    rejected = _audit_rejects_update(restored)
    check("an UPDATE of a restored audit event is rejected", rejected is not False,
          "no audit event to try" if rejected is None else "rejected")

    chains_before, chains_after = _audit_chains(source), _audit_chains(restored)
    check("every tenant's audit chain verifies in the restored copy",
          all(chain["ok"] for chain in chains_after.values()),
          {tenant: chain["first_bad_seq"] for tenant, chain in chains_after.items() if not chain["ok"]})
    heads = {tenant: {"events": chain["events"], "head_hash": chain["head_hash"]}
             for tenant, chain in chains_after.items()}
    if allow_older:
        check("every tenant's audit chain verifies in the source", all(chain["ok"] for chain in chains_before.values()),
              {tenant: chain["first_bad_seq"] for tenant, chain in chains_before.items() if not chain["ok"]})
        check("each restored audit chain is a prefix of the source chain",
              all(_is_prefix(source, tenant, chain) for tenant, chain in chains_after.items()), heads)
    else:
        check("audit chains end at the same head as in the source", chains_before == chains_after, heads)

    check("extensions are the same", _extensions(source) == _extensions(restored), _extensions(restored))
    check("the pgvector extension is installed", "vector" in _extensions(restored))
    check("indexes are the same", _indexes(source) == _indexes(restored), [index[0] for index in _indexes(restored)])
    samples = _sample_embeddings(restored)
    if not allow_older:
        same = [(_nearest(source, tenant, vector, exact=True), _nearest(restored, tenant, vector, exact=True))
                for tenant, vector in samples]
        check("nearest-neighbour queries return the same rows", all(left == right for left, right in same),
              {"queries": len(samples)})
    if samples:
        indexed = _nearest(restored, samples[0][0], samples[0][1], exact=False)
        check("the restored vector index answers a query", bool(indexed), {"rows": len(indexed)})

    return {"ok": all(item["ok"] for item in checks), "checks": checks, "rows": rows,
            "audit": {tenant: {"events": chain["events"], "head_hash": chain["head_hash"]}
                      for tenant, chain in chains_after.items()}}


def _require_full_read(dsn: str, which: str) -> None:
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        role = conn.execute(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user").fetchone()
    if not role or not role[0]:
        raise RuntimeError(f"the {which} role cannot read every tenant's rows; use a superuser or a "
                           "BYPASSRLS backup role (the application role is subject to row-level security)")


def run(source_dsn: str, *, admin_dsn: str | None = None, dump_file: str | None = None,
        scratch_db: str | None = None, keep: bool = False, restored_dsn: str | None = None,
        allow_older: bool = False) -> dict:
    import psycopg
    from psycopg import sql

    started = time.monotonic()
    timings: dict[str, float] = {}
    _require_full_read(source_dsn, "source")

    if restored_dsn is not None:  # restored by someone else (a snapshot, a point-in-time restore)
        _require_full_read(restored_dsn, "restored")
        with psycopg.connect(source_dsn, autocommit=True) as source, \
                psycopg.connect(restored_dsn, autocommit=True) as restored:
            result = compare(source, restored, allow_older=allow_older)
        timings["total_seconds"] = timings["verify_seconds"] = round(time.monotonic() - started, 2)
        return {**result, "mode": "older-copy" if allow_older else "exact-copy", "dump_bytes": None,
                "timings": timings, "scratch_database": None,
                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

    admin_dsn = admin_dsn or _with_database(source_dsn, "postgres")
    scratch_db = scratch_db or f"claimsrag_restore_drill_{int(time.time())}"
    restored_dsn = _with_database(admin_dsn, scratch_db)
    _require_matching_tools(admin_dsn)

    # One transaction on the source for the whole drill. A fresh dump is taken from this
    # transaction's snapshot, and the comparison reads the same snapshot, so requests served
    # while the drill runs (new audit events, rate-limit rows) cannot cause a false mismatch.
    with tempfile.TemporaryDirectory(prefix="claimsrag-restore-drill-") as work, \
            psycopg.connect(source_dsn) as source:
        source.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        if dump_file is None:
            snapshot = source.execute("SELECT pg_export_snapshot()").fetchone()[0]
            dump_file = str(Path(work) / "database.dump")
            step = time.monotonic()
            with open(dump_file, "wb") as out:
                _run([*_tool("pg_dump"), "--format=custom", f"--snapshot={snapshot}",
                      *_connection_args(source_dsn), str(_dsn_parameters(source_dsn).get("dbname", ""))],
                     password_dsn=source_dsn, stdout=out)
            timings["dump_seconds"] = round(time.monotonic() - step, 2)
        dump_bytes = Path(dump_file).stat().st_size

        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(scratch_db)))
        try:
            step = time.monotonic()
            with open(dump_file, "rb") as dump:
                _run([*_tool("pg_restore"), "--exit-on-error", "--dbname", scratch_db, *_connection_args(admin_dsn)],
                     password_dsn=admin_dsn, stdin=dump)
            timings["restore_seconds"] = round(time.monotonic() - step, 2)
            step = time.monotonic()
            with psycopg.connect(restored_dsn, autocommit=True) as restored:
                # compare() writes (a rolled-back UPDATE), so never on any database but this one.
                if restored.execute("SELECT current_database()").fetchone()[0] != scratch_db:
                    raise RuntimeError("the connection did not reach the scratch database; nothing was compared")
                result = compare(source, restored, allow_older=allow_older)
            timings["verify_seconds"] = round(time.monotonic() - step, 2)
        finally:
            source.rollback()
            if not keep:
                with psycopg.connect(admin_dsn, autocommit=True) as admin:
                    admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(scratch_db)))

    timings["total_seconds"] = round(time.monotonic() - started, 2)
    return {**result, "mode": "older-copy" if allow_older else "exact-copy", "dump_bytes": dump_bytes,
            "timings": timings, "scratch_database": scratch_db if keep else None,
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source-dsn", default=os.environ.get("BACKUP_DSN") or os.environ.get("POSTGRES_DSN"),
                        help="Database to back up and compare against (default: BACKUP_DSN, then POSTGRES_DSN).")
    parser.add_argument("--admin-dsn", help="Where to create the scratch database (default: the source server).")
    parser.add_argument("--dump-file", help="Restore this pg_dump custom-format file instead of taking a new dump.")
    parser.add_argument("--scratch-db", help="Name of the scratch database (default: a timestamped name).")
    parser.add_argument("--keep", action="store_true", help="Leave the scratch database in place for inspection.")
    parser.add_argument("--restored-dsn", help="Compare against this already-restored database; no dump, no restore.")
    parser.add_argument("--allow-older", action="store_true",
                        help="The restored copy is from an earlier moment: check the audit chain is a prefix "
                             "of the source chain instead of comparing every row.")
    args = parser.parse_args(argv)
    if not args.source_dsn:
        parser.error("--source-dsn (or BACKUP_DSN / POSTGRES_DSN) is required")
    try:
        result = run(args.source_dsn, admin_dsn=args.admin_dsn, dump_file=args.dump_file,
                     scratch_db=args.scratch_db, keep=args.keep, restored_dsn=args.restored_dsn,
                     allow_older=args.allow_older)
    except Exception as exc:  # noqa: BLE001 -- report why the drill could not run, without a DSN in the message
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    for item in result["checks"]:
        if not item["ok"]:
            print(f"FAILED: {item['name']}", file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
