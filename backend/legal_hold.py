"""Legal holds: claims whose documents must not be deleted or replaced.

A hold is an instruction to preserve. While a claim is held, nothing in this application may
remove its documents: not a user's delete, not an admin's purge, not a retention run, not a
re-upload that would replace a file, and not a delete that was queued before the hold was placed.

Holds come from two places, and a document is held when either one says so:

* **Hold records** in a database (`backend/hold_records.py`), placed and released with
  `scripts/legal_holds.py`. A hold is accepted when that command exits 0. Every delete and
  replacement checks them under a lock that placing a hold also takes, so an accepted hold is
  never missed.
* **A JSON file** (`LEGAL_HOLDS_FILE`) that counsel or records management maintains. Saving a
  file takes no lock, so a hold that is only in the file can still be missed by a delete that is
  between its last check and its commit. `scripts/legal_holds.py import-file` records the file's
  holds and closes that gap.

The file looks like this:

    {
      "hold_everything": false,
      "holds": [
        {"claim_id": "CLM-2024-0193", "reason": "Litigation, matter 24-0871", "placed_by": "counsel", "placed_at": "2026-11-02"}
      ]
    }

`hold_everything` freezes every delete and replacement for the tenant, claim documents and
global guidelines alike. Only `claim_id` is required in an entry; the other fields are for people.

The file is read at startup (a bad file stops the start) and re-read when it changes. Every
failure keeps holds in force: a replacement that cannot be read, or a file that has gone missing,
is logged as an error and the last good copy stays in use. A delete or a replacement reads the
file again just before it commits, and is refused when that read fails, because a hold may have been
placed that this process cannot see. Removing a hold is done by removing its entry, never by
removing the file.

A change picked up by a running process is recorded as a `legal_hold_change` audit event that
lists the claims added and released. It cannot say who edited the file, and a change made while
nothing is running is not recorded, so keep the file under review in version control.

When the hold records cannot be read (the migration has not run, or the SQLite holds file is
missing), deletes and replacements are refused.

Enforcement has two layers. The API answers 409 before doing any work, and `guard_store` wraps
the document store's own `delete_document` and `add_document`, so the ingestion worker, the
scripts and any future caller are refused as well. Both stores then check once more under the
holds lock, right before they commit (`committing_under_holds`).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from backend.hold_records import HoldRecordsUnavailable, records_for

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_HOLDS = 100_000


class LegalHoldError(ValueError):
    """The action would delete or replace a document that is under legal hold. Nothing was changed.

    A ValueError on purpose: the ingestion worker treats a store ValueError as a permanent
    rejection (failed job, no retry), which is right for a delete that a hold forbids.
    """


class LegalHoldFileError(ValueError):
    """LEGAL_HOLDS_FILE cannot be used as it is."""


def _parse(document: Any) -> tuple[bool, list[dict[str, str]]]:
    if not isinstance(document, dict) or not set(document) <= {"hold_everything", "holds"}:
        raise LegalHoldFileError('the legal holds file must be an object with "holds" and, optionally, "hold_everything"')
    everything = document.get("hold_everything", False)
    entries = document.get("holds", [])
    if not isinstance(everything, bool) or not isinstance(entries, list):
        raise LegalHoldFileError('"hold_everything" must be true or false and "holds" must be a list')
    if len(entries) > MAX_HOLDS:
        raise LegalHoldFileError(f"the legal holds file lists more than {MAX_HOLDS} holds")
    holds: list[dict[str, str]] = []
    for entry in entries:
        if isinstance(entry, str):
            entry = {"claim_id": entry}
        claim_id = entry.get("claim_id") if isinstance(entry, dict) else None
        if not isinstance(claim_id, str) or not claim_id.strip() or len(claim_id) > 128:
            raise LegalHoldFileError("every hold needs a claim_id of 1 to 128 characters")
        if not all(isinstance(value, str) for value in entry.values()):
            raise LegalHoldFileError(f"hold {claim_id!r}: every field must be text")
        holds.append(dict(entry))
    return everything, holds


class LegalHolds:
    """The holds in force: the file's and, when `records` is given (a `HoldRecords`), the recorded
    ones. With neither, nothing is held. The records are read on every call, never cached."""

    def __init__(self, path: str | Path | None = None, *, records=None, recheck_seconds: float = 5.0,
                 clock: Callable[[], float] = time.monotonic):
        self.records = records
        self._path = Path(path).expanduser() if path else None
        self._recheck_seconds = recheck_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._stamp: tuple[int, int] | None = None
        self._everything = False
        self._entries: list[dict[str, str]] = []  # a claim can have several, one for each matter
        self._holds: dict[str, dict[str, str]] = {}
        # Called with (added, removed, hold_everything) when a reload changes what is held.
        self.on_change: Callable[[list[str], list[str], bool], None] | None = None
        if self._path is not None:
            self._load()
        self._next_check = self._clock() + self._recheck_seconds

    @property
    def configured(self) -> bool:
        """True when there is a holds file."""
        return self._path is not None

    def _load(self) -> None:
        try:
            stat = self._path.stat()
            if stat.st_size > MAX_FILE_BYTES:
                raise LegalHoldFileError(f"the legal holds file is larger than {MAX_FILE_BYTES} bytes")
            document = json.loads(self._path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise LegalHoldFileError(f"the legal holds file cannot be read ({type(exc).__name__})") from None
        except ValueError as exc:
            if isinstance(exc, LegalHoldFileError):
                raise
            raise LegalHoldFileError("the legal holds file is not valid JSON") from None
        self._everything, self._entries = _parse(document)
        self._holds = {entry["claim_id"]: {key: value[:300] for key, value in entry.items()} for entry in self._entries}
        self._stamp = (stat.st_mtime_ns, stat.st_size)

    def _refresh(self, *, now_due: bool = False) -> bool:
        """False when the file was due to be read and could not be."""
        if self._path is None:
            return True
        with self._lock:
            now = self._clock()
            if now < self._next_check and not now_due:
                return True
            self._next_check = now + self._recheck_seconds
            try:
                stat = self._path.stat()
                unchanged = (stat.st_mtime_ns, stat.st_size) == self._stamp
                if unchanged and not now_due:
                    return True
                before, before_everything = set(self._holds), self._everything
                self._load()
                if not unchanged:
                    logger.info("legal holds reloaded: %d claim(s) held, hold_everything=%s",
                                len(self._holds), self._everything)
            except (OSError, LegalHoldFileError) as exc:
                # Fail towards preserving: an unreadable or missing file never releases a hold.
                logger.error("legal holds file could not be reloaded (%s); the holds already in force stay in force", exc)
                return False
            added, removed = sorted(set(self._holds) - before), sorted(before - set(self._holds))
            if self.on_change is not None and (added or removed or before_everything != self._everything):
                try:
                    self.on_change(added, removed, self._everything)
                except Exception as exc:  # noqa: BLE001 - a failed record must not change what is held
                    logger.error("legal hold change could not be recorded (%s)", type(exc).__name__)
            return True

    def is_held(self, claim_id: str | None) -> bool:
        """True when documents of this claim (None: global documents) must be preserved, and when
        the hold records cannot be read."""
        if self._in_file(claim_id):
            return True
        try:
            return self.records is not None and self.records.scope_held(claim_id) is not None
        except HoldRecordsUnavailable as exc:
            logger.error("legal hold records cannot be read (%s); every document counts as held", exc)
            return True

    def _in_file(self, claim_id: str | None) -> bool:
        self._refresh()
        return self._everything or (claim_id is not None and claim_id in self._holds)

    def hold_for(self, claim_id: str | None) -> dict[str, str] | None:
        """The holds file's entry for a claim."""
        self._refresh()
        return dict(self._holds[claim_id]) if claim_id in self._holds else None

    def held_claims(self) -> list[str]:
        """The claims the holds file names."""
        self._refresh()
        return sorted(self._holds)

    def file_entries(self) -> list[dict[str, str]]:
        """Every entry of the holds file in full, with `hold_everything` as an entry without a claim id."""
        self._refresh()
        return [*([{"hold_everything": "true"}] if self._everything else []), *map(dict, self._entries)]

    @property
    def hold_everything(self) -> bool:
        """True when every document of the tenant is held, and when the hold records cannot be read."""
        return self.is_held(None)

    def ensure_not_held(self, claim_id: str | None, action: str, *, fresh: bool = False, connection=None) -> None:
        """`fresh` reads the file now, whatever the recheck interval and the file's timestamp say, and
        refuses the action when the file cannot be read. The records are always read now, on
        `connection` when it is given."""
        readable = self._refresh(now_due=True) if fresh else True
        scope = None
        if self._in_file(claim_id):
            scope = "claim" if claim_id is not None and claim_id in self._holds else "everything"
        elif self.records is not None:
            try:
                scope = self.records.scope_held(claim_id, connection)
            except HoldRecordsUnavailable as exc:
                raise LegalHoldError(f"the legal hold records cannot be read ({exc}); {action} refused") from None
        if scope is not None:
            raise LegalHoldError(f"{f'claim {claim_id!r}' if scope == 'claim' else 'this tenant'} is under legal hold; "
                                 f"{action} refused")
        if not readable:
            raise LegalHoldError(f"the legal holds file cannot be read, so a new hold could be missed; {action} refused")

    @contextmanager
    def guarding(self, action: str, *claim_ids: str | None, connection=None) -> Iterator[None]:
        """Takes the holds lock, checks every claim (None: global documents) and keeps the lock for
        the block. Do the last step of a deletion inside it: no hold can be accepted before the
        block ends. Raises LegalHoldError, before the block runs, when one of them is held.

        On Postgres pass the `connection` whose transaction does the deleting and commit it inside
        the block: the lock then lasts exactly as long as that transaction. Without one the lock
        is on a connection of its own. Take it last, after everything that can wait or take time.
        """
        with ExitStack() as held:
            if self.records is not None:
                try:
                    connection = held.enter_context(self.records.locked(connection))
                except HoldRecordsUnavailable as exc:
                    raise LegalHoldError(f"the legal hold records cannot be read ({exc}); {action} refused") from None
            for claim_id in claim_ids:
                self.ensure_not_held(claim_id, action, fresh=True, connection=connection)
            yield


def guard_with_own_records(store):
    """`guard_store` with the hold records of this store and no holds file: for a script that builds
    a store itself. Raises HoldRecordsUnavailable when a missing holds file cannot be replaced."""
    records = records_for(store)
    records.prepare()
    return guard_store(store, LegalHolds(records=records))


def refuse_replacing_held(store, filename, claim_id, connection=None) -> None:
    """Raises LegalHoldError when `store` is guarded and the claim is under a hold. Both stores
    call it inside the write transaction of `add_document`, once a document to replace is found:
    the check in `guard_store` runs before the embedding, and a hold or another upload can arrive
    in those seconds. It saves the work of the writes; `committing_under_holds` is what decides."""
    holds = getattr(store, "_legal_holds", None)
    if holds is not None:
        holds.ensure_not_held(claim_id, f"replacing {filename!r}", fresh=True, connection=connection)


@contextmanager
def committing_under_holds(store, claim_id, action: str, connection=None) -> Iterator[None]:
    """Both stores commit a delete or a replacement inside this block, after every other statement:
    the last check for a hold and the commit then happen under one lock, so no hold can be
    accepted between them. Raises LegalHoldError when the claim is held; the caller rolls back."""
    holds = getattr(store, "_legal_holds", None)
    if holds is None:
        yield
        return
    with holds.guarding(action, claim_id, connection=connection):
        yield


def guard_store(store, holds: LegalHolds):
    """Makes the store itself refuse to delete or replace a held document. Returns the same store.

    The API checks first and answers 409. This is the backstop for every other caller: the
    ingestion worker executing a queued delete or re-upload, the purge and retention scripts,
    and code not written yet.
    """
    if getattr(store, "_legal_holds", None) is not None:
        store._legal_holds = holds
        return store
    store._legal_holds = holds
    delete_document, add_document = store.delete_document, store.add_document

    def guarded_delete(filename, claim_id=None, **conditions):
        store._legal_holds.ensure_not_held(claim_id, "delete")
        return delete_document(filename, claim_id, **conditions)

    def guarded_add(filename, file_type, file_size, text, embedding_engine, claim_id=None, file_path=None):
        if store._legal_holds.is_held(claim_id) and store.get_document_metadata(filename, claim_id) is not None:
            store._legal_holds.ensure_not_held(claim_id, f"replacing {filename!r}")
        return add_document(filename, file_type, file_size, text, embedding_engine, claim_id=claim_id, file_path=file_path)

    store.delete_document = guarded_delete
    store.add_document = guarded_add
    return store
