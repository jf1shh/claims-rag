"""Places, releases and lists legal holds.

    python scripts/legal_holds.py place CLM-2024-0193 --reason "Litigation, matter 24-0871" --by counsel
    python scripts/legal_holds.py place --everything --reason "Regulator request 24-11" --by counsel
    python scripts/legal_holds.py release CLM-2024-0193 --reason "Matter closed" --by counsel
    python scripts/legal_holds.py list            # active holds; --all adds the released ones
    python scripts/legal_holds.py import-file     # records the holds of LEGAL_HOLDS_FILE

A hold is ACCEPTED when `place` or `import-file` exits 0. From then on no document of the claim can
be deleted or replaced, by any replica. Any other exit means that it may not have been accepted:
run the command again, which never records the same hold twice. A document deleted before the hold
was accepted is gone; the command prints how many documents the claim has.

One claim can have several holds, for separate matters. Releasing one of them needs its --hold-id.
A release never deletes the record, and does not touch the holds file: a claim that is also named
there stays held until its entry is removed. `import-file` only adds. It reports recorded holds
whose entry has left the file and does not release them, because an old copy of the file must not
be able to release a hold. Without a holds file it exits 2; with --if-configured it exits 0 and says
that nothing was accepted, for a run over tenants of which some have no file.

Works on one tenant, TENANT_ID. Every change writes a `legal_hold_change` audit event that names
the person given in --by and the system user.
"""
import argparse
import getpass
import json
import os
import sys
import uuid
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

MAX_TEXT = 500


def _text(value: str) -> str:
    value = value.strip()
    if not value or len(value) > MAX_TEXT or not value.isprintable():
        raise argparse.ArgumentTypeError(f"must be one line of 1 to {MAX_TEXT} characters")
    return value


def _claim(value: str) -> str:
    from backend.claim_purge import validate_claim_id

    try:
        validate_claim_id(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
    if value != value.strip():
        raise argparse.ArgumentTypeError("must not start or end with a space")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, about in (("place", "Place a hold."), ("release", "Release a hold.")):
        command = commands.add_parser(name, help=about)
        scope = command.add_mutually_exclusive_group(required=True)
        scope.add_argument("claim_id", nargs="?", type=_claim, metavar="CLAIM_ID")
        scope.add_argument("--everything", action="store_true", help="The hold on every document of the tenant.")
        command.add_argument("--reason", required=True, type=_text)
        command.add_argument("--by", required=True, type=_text, help="Who decided it.")
        if name == "release":
            command.add_argument("--hold-id", help="Which hold, when the claim has several.")
    listing = commands.add_parser("list", help="Show the holds.")
    listing.add_argument("--all", action="store_true", help="Released holds too.")
    importing = commands.add_parser("import-file", help="Record the holds of LEGAL_HOLDS_FILE.")
    importing.add_argument("--if-configured", action="store_true", help="Exit 0 when there is no holds file.")
    return parser


def _shown(hold) -> dict:
    return {key: value for key, value in asdict(hold).items() if value is not None or key == "claim_id"}


def _open(settings):
    """(the document store, its hold records). The store is None for a SQLite file that exists: opening
    one writes to it, so the hold would have to wait for the very delete it should stop."""
    from app_factory import build_vector_store
    from backend.hold_records import SqliteHoldRecords, records_for

    if settings.vector_store != "postgres" and Path(settings.rag_db_path).is_file():
        return None, SqliteHoldRecords(settings.rag_db_path)
    store = build_vector_store(settings)
    return store, records_for(store)


def _document_count(store, records, claim_id) -> int:
    if store is None:
        return records.document_count(claim_id)
    if claim_id is not None:
        return len(store.get_claim_documents(claim_id))
    return len(store.get_all_documents()) + sum(row["documents"] for row in store.claim_document_summary())


def _file_holds(path) -> dict:
    """The holds file's entries by their text, which is also how a record remembers its entry: two
    matters on one claim are two holds. Raises LegalHoldFileError."""
    from backend.legal_hold import LegalHolds

    return {json.dumps(entry, sort_keys=True): entry for entry in LegalHolds(path).file_entries()}


def _place(args, records, user):
    claim_id = None if args.everything else args.claim_id
    with records.changing() as change:
        same = [hold for hold in change.active() if (hold.claim_id, hold.reason, hold.placed_by, hold.source)
                == (claim_id, args.reason, args.by, "command")]
        hold = same[0] if same else change.add(claim_id=claim_id, reason=args.reason, placed_by=args.by, recorded_by=user)
    return hold, not same


def _release(args, records, user):
    claim_id = None if args.everything else args.claim_id
    with records.changing() as change:
        active = [hold for hold in change.active() if hold.claim_id == claim_id]
        chosen = [hold for hold in active if args.hold_id in (None, hold.hold_id)]
        if not chosen:
            raise ValueError("there is no such active hold record")
        if len(chosen) > 1:
            raise ValueError("there are several active holds; name one with --hold-id: "
                             + "; ".join(f"{hold.hold_id} ({hold.reason})" for hold in chosen))
        released_at = change.release(chosen[0].hold_id, released_by=args.by, reason=args.reason, recorded_by=user)
    return chosen[0], released_at, len(active) - 1


def _import(records, entries, user):
    with records.changing() as change:
        recorded = {hold.file_entry: hold for hold in change.active() if hold.source == "file"}
        added = [change.add(claim_id=entry.get("claim_id"), reason=entry.get("reason") or "No reason given in the holds file",
                            placed_by=entry.get("placed_by") or "holds file", recorded_by=user, source="file",
                            file_entry=text)
                 for text, entry in entries.items() if text not in recorded]
    return added, [hold for text, hold in recorded.items() if text not in entries]


def main(argv=None) -> int:
    args = _parser().parse_args(argv)

    from app_factory import _build_audit_sink, _build_state_pool
    from backend.legal_hold import LegalHoldFileError
    from config import get_settings

    settings = get_settings()
    if len(settings.tenant_ids) > 1 and not (os.environ.get("TENANT_ID") or "").strip():
        print("Several tenants are configured; set TENANT_ID to the one you mean.", file=sys.stderr)
        return 2
    user = getpass.getuser()
    store = None

    def file_entries():
        return _file_holds(settings.legal_holds_file)

    def audit(outcome: str, **details) -> None:
        # After the change is accepted, never as a condition of it: the hold stands either way.
        pool = None
        try:
            pool = _build_state_pool(settings)
            _build_audit_sink(settings, pool).record({
                "event": "legal_hold_change", "request_id": f"cli_{uuid.uuid4().hex}", "tenant_id": settings.tenant_id,
                "subject": f"cli:{user}", "outcome": outcome, **details})
        except Exception as exc:
            print(f"WARNING: the change is in force, but its audit event was not written ({type(exc).__name__}). "
                  "Record it by hand.", file=sys.stderr)
        finally:
            if pool is not None:
                pool.close()

    def show(**result) -> None:
        print(json.dumps({"tenant_id": settings.tenant_id, **result}, indent=2, sort_keys=True))

    if args.command == "import-file" and settings.legal_holds_file is None:
        print("LEGAL_HOLDS_FILE is not set, so no hold was imported.", file=sys.stderr)
        show(accepted=False, holds_in_file=0)
        return 0 if args.if_configured else 2

    try:
        store, records = _open(settings)
        records.prepare()

        if args.command == "place":
            hold, new = _place(args, records, user)
            if new:
                audit("placed", hold_id=hold.hold_id, claim_id=hold.claim_id, hold_everything=hold.claim_id is None,
                      reason=hold.reason, decided_by=hold.placed_by)
            try:
                documents = _document_count(store, records, hold.claim_id)
            except Exception as exc:
                documents = None
                print(f"WARNING: the hold is in force, but its documents could not be counted ({type(exc).__name__}).",
                      file=sys.stderr)
            if documents == 0:
                print("The hold is in force, but no document has this claim id. Check the id.", file=sys.stderr)
            show(accepted=True, already_in_force=not new, documents=documents, hold=_shown(hold))
            return 0

        if args.command == "release":
            hold, released_at, remaining = _release(args, records, user)
            audit("released", hold_id=hold.hold_id, claim_id=hold.claim_id, hold_everything=hold.claim_id is None,
                  reason=args.reason, decided_by=args.by)
            show(released=True, released_at=released_at, other_active_holds_on_it=remaining, hold=_shown(hold))
            try:
                in_file = {entry.get("claim_id") for entry in file_entries().values()}
                if hold.claim_id in in_file or None in in_file:
                    print("STILL HELD: the holds file (LEGAL_HOLDS_FILE) covers it too. Remove its entry there.",
                          file=sys.stderr)
            except LegalHoldFileError as exc:
                print(f"The holds file could not be checked: {exc}. It may still hold the claim.", file=sys.stderr)
            return 0

        if args.command == "import-file":
            entries = file_entries()
            added, left_file = _import(records, entries, user)
            if added:
                claims = [hold.claim_id for hold in added if hold.claim_id is not None]
                audit("imported", added=claims[:50], added_count=len(claims),
                      hold_everything=len(claims) != len(added))
            show(accepted=True, holds_in_file=len(entries), added=[hold.claim_id for hold in added],
                 recorded_but_not_in_file=[
                     {"claim_id": hold.claim_id, "hold_id": hold.hold_id, "reason": hold.reason} for hold in left_file])
            if left_file:
                print("Some recorded holds are no longer in the file. They stay in force until they are released.",
                      file=sys.stderr)
            return 0

        shown = records.history() if args.all else records.active()
        active = {hold.file_entry for hold in shown if hold.released_at is None and hold.source == "file"}
        try:
            only_file, problem = [entry.get("claim_id") for text, entry in file_entries().items() if text not in active], None
        except LegalHoldFileError as exc:
            only_file, problem = None, str(exc)
        show(holds=[_shown(hold) for hold in shown], only_in_file=only_file,
             **({"file_error": problem} if problem else {}))
        if only_file:
            print("Holds that are only in the file can be missed by a delete that is about to commit. "
                  "Run import-file to record them.", file=sys.stderr)
        return 1 if problem else 0
    except Exception as exc:
        # Not only the expected refusals: a lost connection must not read as an accepted hold.
        print(f"{args.command} FAILED: {exc} ({type(exc).__name__}). Nothing is confirmed; correct it and run the "
              "command again.", file=sys.stderr)
        return 1
    finally:
        if store is not None and hasattr(store, "close"):
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
