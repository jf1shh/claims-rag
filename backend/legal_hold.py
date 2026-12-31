"""Legal holds: claims whose documents must not be deleted or replaced.

A hold is an instruction to preserve. While a claim is held, nothing in this application may
remove its documents: not a user's delete, not an admin's purge, not a retention run, not a
re-upload that would replace a file, and not a delete that was queued before the hold was placed.

Holds come from a JSON file (`LEGAL_HOLDS_FILE`) that counsel or records management maintains:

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

Enforcement has two layers. The API answers 409 before doing any work, and `guard_store` wraps
the document store's own `delete_document` and `add_document`, so the ingestion worker, the
scripts and any future caller are refused as well.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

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


def _parse(document: Any) -> tuple[bool, dict[str, dict[str, str]]]:
    if not isinstance(document, dict) or not set(document) <= {"hold_everything", "holds"}:
        raise LegalHoldFileError('the legal holds file must be an object with "holds" and, optionally, "hold_everything"')
    everything = document.get("hold_everything", False)
    entries = document.get("holds", [])
    if not isinstance(everything, bool) or not isinstance(entries, list):
        raise LegalHoldFileError('"hold_everything" must be true or false and "holds" must be a list')
    if len(entries) > MAX_HOLDS:
        raise LegalHoldFileError(f"the legal holds file lists more than {MAX_HOLDS} holds")
    holds: dict[str, dict[str, str]] = {}
    for entry in entries:
        if isinstance(entry, str):
            entry = {"claim_id": entry}
        claim_id = entry.get("claim_id") if isinstance(entry, dict) else None
        if not isinstance(claim_id, str) or not claim_id.strip() or len(claim_id) > 128:
            raise LegalHoldFileError("every hold needs a claim_id of 1 to 128 characters")
        if not all(isinstance(value, str) for value in entry.values()):
            raise LegalHoldFileError(f"hold {claim_id!r}: every field must be text")
        holds[claim_id] = {key: value[:300] for key, value in entry.items()}
    return everything, holds


class LegalHolds:
    """The holds in force. With no path, nothing is held."""

    def __init__(self, path: str | Path | None = None, *, recheck_seconds: float = 5.0,
                 clock: Callable[[], float] = time.monotonic):
        self._path = Path(path).expanduser() if path else None
        self._recheck_seconds = recheck_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._stamp: tuple[int, int] | None = None
        self._everything = False
        self._holds: dict[str, dict[str, str]] = {}
        # Called with (added, removed, hold_everything) when a reload changes what is held.
        self.on_change: Callable[[list[str], list[str], bool], None] | None = None
        if self._path is not None:
            self._load()
        self._next_check = self._clock() + self._recheck_seconds

    @property
    def configured(self) -> bool:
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
        self._everything, self._holds = _parse(document)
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
        """True when documents of this claim (None: global documents) must be preserved."""
        self._refresh()
        return self._everything or (claim_id is not None and claim_id in self._holds)

    def hold_for(self, claim_id: str | None) -> dict[str, str] | None:
        self._refresh()
        return dict(self._holds[claim_id]) if claim_id in self._holds else None

    def held_claims(self) -> list[str]:
        self._refresh()
        return sorted(self._holds)

    @property
    def hold_everything(self) -> bool:
        self._refresh()
        return self._everything

    def ensure_not_held(self, claim_id: str | None, action: str, *, fresh: bool = False) -> None:
        """`fresh` reads the file now, whatever the recheck interval and the file's timestamp say, and
        refuses the action when the file cannot be read."""
        readable = self._refresh(now_due=True) if fresh else True
        if self.is_held(claim_id):
            scope = f"claim {claim_id!r}" if claim_id is not None and claim_id in self._holds else "this tenant"
            raise LegalHoldError(f"{scope} is under legal hold; {action} refused")
        if not readable:
            raise LegalHoldError(f"the legal holds file cannot be read, so a new hold could be missed; {action} refused")


def refuse_replacing_held(store, filename, claim_id) -> None:
    """Raises LegalHoldError when `store` is guarded and the claim is under a hold. Both stores
    call it inside the write transaction of `add_document`, once a document to replace is found:
    the check in `guard_store` runs before the embedding, and a hold or another upload can arrive
    in those seconds."""
    holds = getattr(store, "_legal_holds", None)
    if holds is not None:
        holds.ensure_not_held(claim_id, f"replacing {filename!r}", fresh=True)


def refuse_deleting_held(store, claim_id) -> None:
    """The same backstop for `delete_document`: both stores call it inside the write transaction,
    because a delete can wait for the write lock long enough for a hold to arrive."""
    holds = getattr(store, "_legal_holds", None)
    if holds is not None:
        holds.ensure_not_held(claim_id, "delete", fresh=True)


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
