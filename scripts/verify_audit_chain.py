"""Verifies the hash chain of the shared audit log (STATE_STORE=postgres).

Recomputes every event's hash for the configured TENANT_ID and reports the
first row that was edited, removed or reordered. Exit code 0 when the chain is
intact, 1 when it is broken, 2 when the audit log is not in Postgres.

Old events may have been moved to archive files (scripts/archive_audit_log.py).
The check then starts from the newest checkpoint, `events` still counts every
event ever recorded, and --archive FILE... verifies the archived part too.

The chain cannot show that the newest rows were removed. Keep the printed
`events` count and `head_hash` outside the database (a ticket, a WORM bucket)
and pass them back with --expect-events / --expect-head on the next run: the
old head must still be in the chain at that position.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _check_archives(archives, tenant_id: str, live: dict, hash_at) -> dict:
    """Archives must verify, link up, belong to the tenant and end where the live log starts.

    `hash_at(position)` is the sink's: the count alone does not tie the archives to the live
    log, because a rewritten archive set with as many events is consistent with itself."""
    from backend.audit_archive import verify_history

    history = verify_history(archives)
    extra = {"archives": history["archives"], "full_history_verified": False}
    if not history["ok"]:
        return {**extra, "ok": False, "reason": history["reason"]}
    if history["tenant_id"] != tenant_id:
        return {**extra, "ok": False, "reason": "the archives belong to another tenant"}
    if history["events_archived"] != live.get("archived_events", 0):
        return {**extra, "ok": False,
                "reason": "the archives do not end where the live log starts (an archive is missing, or was not pruned)"}
    if hash_at(history["events_archived"]) != history["head_hash"]:
        return {**extra, "ok": False,
                "reason": "the archives do not end at the live log's checkpoint hash (an archive was changed or replaced)"}
    if not live["ok"]:
        return extra
    return {**extra, "full_history_verified": history["from_first_event"]}


def _check_recorded_head(args, hash_at, archived: int) -> str | None:
    """Why the head recorded at `args.expect_events` cannot be confirmed, or None when it can.

    The table only answers for archived positions where an archive ended. The rest come from the
    archive files, which the caller has already verified against the live log."""
    anchored = hash_at(args.expect_events)
    if anchored is None and args.expect_events <= archived:
        from backend.audit_archive import hash_in_archives

        anchored = hash_in_archives(args.archive, args.expect_events)
        if anchored is None:
            return "the recorded position is in the archived part of the log; pass the archive that holds it with --archive"
    if anchored != args.expect_head:
        return "recorded head is no longer in the chain (events removed or rewritten)"
    return None


def main(argv=None) -> int:
    from app_factory import _build_audit_sink, _build_state_pool
    from config import get_settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-events", type=int, help="Event count recorded by an earlier run.")
    parser.add_argument("--expect-head", help="head_hash recorded by that earlier run.")
    parser.add_argument("--archive", type=Path, nargs="+", default=[], metavar="FILE",
                        help="Archive files written by archive_audit_log.py. With every archive given, the "
                             "whole history is verified: the archives from the first event, then the table.")
    args = parser.parse_args(argv)
    if (args.expect_events is None) != (args.expect_head is None):
        parser.error("--expect-events and --expect-head must be given together")

    settings = get_settings()
    pool = _build_state_pool(settings)
    if pool is None:
        print("STATE_STORE is not postgres; the JSONL audit log has no hash chain.", file=sys.stderr)
        return 2
    try:
        sink = _build_audit_sink(settings, pool)
        result = sink.verify_chain()
        if args.archive:
            result = {**result, **_check_archives(args.archive, settings.tenant_id, result, sink.hash_at)}
        if result["ok"] and args.expect_events is not None:
            reason = _check_recorded_head(args, sink.hash_at, result.get("archived_events", 0))
            if reason:
                result = {**result, "ok": False, "reason": reason}
                if args.archive:
                    result["full_history_verified"] = False
        print(json.dumps({"tenant_id": settings.tenant_id, **result}, sort_keys=True))
        return 0 if result["ok"] else 1
    finally:
        pool.close()


if __name__ == "__main__":
    raise SystemExit(main())
