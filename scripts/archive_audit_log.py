"""Archives old audit events to files and, once an archive is verified, removes them from the database.

Three steps (backend/audit_archive.py explains the design):

    # 1. Write events older than seven years to an archive and a manifest. Deletes nothing.
    python scripts/archive_audit_log.py export --older-than-days 2555 --out-dir /secure/audit-archive

    # 2. Check archives from the files alone (no database, no configuration).
    python scripts/archive_audit_log.py verify /secure/audit-archive/audit-acme-1-48211.jsonl.gz

    # 3. Delete from the database exactly what one verified archive holds.
    python scripts/archive_audit_log.py prune /secure/audit-archive/audit-acme-1-48211.jsonl.gz        # dry run
    python scripts/archive_audit_log.py prune /secure/audit-archive/audit-acme-1-48211.jsonl.gz --yes

Copy the archive and its manifest to write-once storage between steps 1 and 3: after step 3
they are the only copy of those events. Prune works for the configured TENANT_ID, needs
STATE_STORE=postgres and the role that owns the audit table, and refuses to remove events
newer than --min-age-days (default 365). It leaves one `audit_archive` event in the live log.

Exit code 0 on success, 1 when a check fails or prune refuses, 2 when the audit log is not in Postgres.
"""
import argparse
import getpass
import json
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _print(value) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def _state():
    from app_factory import _build_audit_sink, _build_state_pool
    from config import get_settings

    settings = get_settings()
    pool = _build_state_pool(settings)
    if pool is None:
        print("STATE_STORE is not postgres; there is no audit table to archive.", file=sys.stderr)
        return None, None
    return pool, _build_audit_sink(settings, pool)


@contextmanager
def _holds():
    """The holds, and whether their records are in the database that has the audit log."""
    from app_factory import build_legal_holds, build_vector_store
    from config import get_settings

    settings = get_settings()
    store = build_vector_store(settings)
    try:
        yield build_legal_holds(settings, store), settings.vector_store == "postgres"
    finally:
        if hasattr(store, "close"):
            store.close()


def main(argv=None) -> int:
    from backend import audit_archive
    from backend.legal_hold import LegalHoldError

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="Write old events to an archive file. Deletes nothing.")
    export.add_argument("--older-than-days", type=int, required=True)
    export.add_argument("--out-dir", type=Path, required=True)
    verify = commands.add_parser("verify", help="Check archive files offline, as one history.")
    verify.add_argument("archives", type=Path, nargs="+")
    prune = commands.add_parser("prune", help="Delete from the database what one verified archive holds.")
    prune.add_argument("archive", type=Path)
    prune.add_argument("--min-age-days", type=int, default=365,
                       help="Refuse to remove events newer than this (default 365).")
    prune.add_argument("--yes", action="store_true", help="Delete. Without it, only report what would be deleted.")
    args = parser.parse_args(argv)

    if args.command == "verify":
        result = audit_archive.verify_history(args.archives)
        _print(result)
        return 0 if result["ok"] else 1

    if args.command == "export" and args.older_than_days < 1:
        parser.error("--older-than-days must be at least 1")
    if args.command == "prune" and args.min_age_days < 0:
        parser.error("--min-age-days must not be negative")

    pool, sink = _state()
    if pool is None:
        return 2
    try:
        if args.command == "export":
            before = datetime.now(timezone.utc) - timedelta(days=args.older_than_days)
            manifest = audit_archive.export(pool, before, args.out_dir)
            if manifest is None:
                _print({"archived": False, "reason": f"no event is older than {args.older_than_days} day(s)"})
                return 0
            _print({"archived": True, "deleted": False, **manifest})
            return 0

        with _holds() as (holds, same_database):
            holds.ensure_not_held(None, "pruning audit events", fresh=True)
            if not args.yes:
                manifest = audit_archive.plan_prune(pool, args.archive, min_age_days=args.min_age_days)
                _print({"pruned": False, "would_delete_events": manifest["events"], "through_seq": manifest["through_seq"],
                        "archive_name": manifest["archive_name"], "note": "dry run; add --yes to delete"})
                return 0
            manifest = audit_archive.prune(
                pool, args.archive, min_age_days=args.min_age_days,
                guard=lambda conn: holds.guarding("pruning audit events", None, connection=conn if same_database else None))
        sink.record({
            "event": "audit_archive", "outcome": "pruned", "tenant_id": pool.tenant_id,
            "request_id": f"cli_{uuid.uuid4().hex}", "subject": f"cli:{getpass.getuser()}",
            "events": manifest["events"], "through_seq": manifest["through_seq"],
            "events_archived": manifest["events_archived"], "archive_name": manifest["archive_name"],
            "archive_sha256": manifest["archive_sha256"],
        })
        _print({"pruned": True, "deleted_events": manifest["events"], "events_archived": manifest["events_archived"],
                "archive_name": manifest["archive_name"], "chain": sink.verify_chain()})
        return 0
    except LegalHoldError as exc:
        print(json.dumps({"ok": False, "error": f"{exc}; audit events stay in the database until every hold on the "
                          "whole tenant (hold_everything) is lifted"}), file=sys.stderr)
        return 1
    except audit_archive.AuditArchiveError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    finally:
        pool.close()


if __name__ == "__main__":
    raise SystemExit(main())
