"""Archiving and expiring old audit events (STATE_STORE=postgres).

`audit_events` is append-only and grows for ever. A retention schedule needs old events to
leave the database eventually, without making the log something anyone can quietly shorten.
Three steps, each its own command in `scripts/archive_audit_log.py`:

1. **export** writes a tenant's events up to a cutoff to a gzip JSONL file plus a manifest
   (first and last sequence number, event count, the hash the file starts from, the hash it
   ends at, the file's SHA-256). Nothing is deleted. Store both somewhere write-once.
2. **verify** recomputes an archive's hash chain from the file alone. No database needed, so
   an auditor can check an archive years later.
3. **prune** deletes exactly the events one verified archive holds and writes a row to
   `audit_checkpoints` in the same transaction. The live chain then starts from that
   checkpoint, so `verify_chain()` still covers every event ever recorded: the archives carry
   the chain from the first event to the checkpoint, the table carries it from there.

The append-only trigger is what stops a delete, so prune disables it, deletes and enables it
again inside one transaction, holding a lock that keeps every other session out of the table
until the commit. No other session ever sees the table without its trigger, and a failure
rolls all of it back. That needs the role that owns the table.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, ContextManager

from backend.pg_state import AUDIT_GENESIS_HASH, PgStatePool, audit_event_hash, chain_start

FORMAT_VERSION = 1
MANIFEST_SUFFIX = ".manifest.json"
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]")
_MANIFEST_FIELDS = frozenset({
    "format", "tenant_id", "first_seq", "through_seq", "events", "events_before", "events_archived",
    "start_hash", "head_hash", "first_recorded_at", "last_recorded_at", "archive_name", "archive_sha256",
    "created_at",
})


class AuditArchiveError(Exception):
    """The archive, the manifest or the live log is not in the state the step needs. Nothing was changed."""


def manifest_path(archive: Path) -> Path:
    return archive.with_name(archive.name + MANIFEST_SUFFIX)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def load_manifest(path: Path) -> dict[str, Any]:
    try:
        manifest = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuditArchiveError(f"cannot read manifest {Path(path).name}: {type(exc).__name__}") from None
    if not isinstance(manifest, dict) or set(manifest) != _MANIFEST_FIELDS:
        raise AuditArchiveError(f"{Path(path).name} is not an audit archive manifest")
    if manifest["format"] != FORMAT_VERSION:
        raise AuditArchiveError(f"{Path(path).name} has format {manifest['format']!r}; this version reads {FORMAT_VERSION}")
    return manifest


def export(pool: PgStatePool, before: datetime, out_dir: Path) -> dict[str, Any] | None:
    """Writes the tenant's events recorded before `before` to an archive in `out_dir`.

    Returns the manifest, or None when no event is that old. Deletes nothing. Refuses to archive
    a log whose chain does not verify: an archive of a damaged log would launder the damage.
    """
    if before.tzinfo is None:
        raise ValueError("before must be timezone-aware")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tenant_id = pool.tenant_id
    with pool.transaction() as conn:
        start_hash, events_before = chain_start(conn, tenant_id)
        bounds = conn.execute(
            "SELECT min(seq) AS first_seq, max(seq) AS through_seq FROM audit_events "
            "WHERE tenant_id = %s AND seq <= (SELECT max(seq) FROM audit_events WHERE tenant_id = %s AND recorded_at < %s)",
            (tenant_id, tenant_id, before),
        ).fetchone()
        if bounds is None or bounds["through_seq"] is None:
            return None
        first_seq, through_seq = int(bounds["first_seq"]), int(bounds["through_seq"])
        name = f"audit-{_SAFE_NAME.sub('_', tenant_id)}-{first_seq}-{through_seq}.jsonl.gz"
        archive = out_dir / name
        if archive.exists() or manifest_path(archive).exists():
            raise AuditArchiveError(f"{name} already exists in {out_dir}; it is never overwritten")
        partial = out_dir / (name + ".partial")
        expected, events, first_at, last_at = start_hash, 0, None, None
        try:
            # mtime=0 and no filename in the gzip header: the same events always give the same bytes.
            with partial.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0, filename="") as out:
                with conn.cursor(name="audit_export") as cursor:
                    cursor.itersize = 1000
                    cursor.execute(
                        "SELECT seq, recorded_at, payload, prev_hash, hash FROM audit_events "
                        "WHERE tenant_id = %s AND seq <= %s ORDER BY seq", (tenant_id, through_seq))
                    for row in cursor:
                        if row["prev_hash"] != expected or row["hash"] != audit_event_hash(row["prev_hash"], row["payload"]):
                            raise AuditArchiveError(
                                f"the live audit chain does not verify at seq {row['seq']}; nothing was archived")
                        expected = row["hash"]
                        events += 1
                        last_at = row["recorded_at"].isoformat()
                        first_at = first_at or last_at
                        out.write((json.dumps({
                            "seq": row["seq"], "recorded_at": last_at, "payload": row["payload"],
                            "prev_hash": row["prev_hash"], "hash": row["hash"],
                        }, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))
            os.replace(partial, archive)
        finally:
            partial.unlink(missing_ok=True)
    manifest = {
        "format": FORMAT_VERSION, "tenant_id": tenant_id, "first_seq": first_seq, "through_seq": through_seq,
        "events": events, "events_before": events_before, "events_archived": events_before + events,
        "start_hash": start_hash, "head_hash": expected, "first_recorded_at": first_at, "last_recorded_at": last_at,
        "archive_name": name, "archive_sha256": _sha256(archive),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    manifest_path(archive).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def verify_archive(archive: Path, manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    """Checks one archive against its manifest, from the files alone.

    Returns `{"ok", "reason", "archive_name", "tenant_id", "events", "events_before",
    "events_archived", "start_hash", "head_hash"}`.
    """
    archive = Path(archive)
    manifest = manifest or load_manifest(manifest_path(archive))
    result = {key: manifest[key] for key in ("archive_name", "tenant_id", "events", "events_before",
                                             "events_archived", "start_hash", "head_hash")}

    def failed(reason: str) -> dict[str, Any]:
        return {"ok": False, "reason": reason, **result}

    if not archive.is_file():
        return failed("archive file is missing")
    if _sha256(archive) != manifest["archive_sha256"]:
        return failed("archive file does not match the manifest's SHA-256")
    expected, events, first_seq, last_seq = manifest["start_hash"], 0, None, None
    try:
        with gzip.open(archive, "rt", encoding="utf-8") as lines:
            for line in lines:
                row = json.loads(line)
                if row["prev_hash"] != expected:
                    return failed(f"broken link to previous event at seq {row['seq']}")
                if row["hash"] != audit_event_hash(row["prev_hash"], row["payload"]):
                    return failed(f"payload does not match hash at seq {row['seq']}")
                if json.loads(row["payload"]).get("tenant_id") != manifest["tenant_id"]:
                    return failed(f"event at seq {row['seq']} belongs to another tenant")
                if last_seq is not None and row["seq"] <= last_seq:
                    return failed(f"events out of order at seq {row['seq']}")
                expected, events, last_seq = row["hash"], events + 1, row["seq"]
                first_seq = first_seq if first_seq is not None else row["seq"]
    except (OSError, EOFError, ValueError, KeyError, TypeError) as exc:
        return failed(f"archive cannot be read: {type(exc).__name__}")
    if events != manifest["events"] or first_seq != manifest["first_seq"] or last_seq != manifest["through_seq"]:
        return failed("event count or sequence range differs from the manifest")
    if expected != manifest["head_hash"]:
        return failed("the chain does not end at the manifest's head hash")
    if manifest["events_archived"] != manifest["events_before"] + manifest["events"]:
        return failed("the manifest's event totals do not add up")
    return {"ok": True, "reason": None, **result}


def verify_history(archives: list[Path]) -> dict[str, Any]:
    """Checks a set of archives as one history: each verifies, and each starts where the one before ended.

    Returns `{"ok", "reason", "tenant_id", "archives", "events_archived", "head_hash", "from_first_event"}`.
    `from_first_event` is True when the oldest archive starts at the genesis hash.
    """
    results = sorted((verify_archive(Path(path)) for path in archives), key=lambda item: item["events_before"])
    summary: dict[str, Any] = {"ok": False, "reason": None, "tenant_id": None, "archives": len(results),
                               "events_archived": 0, "head_hash": AUDIT_GENESIS_HASH, "from_first_event": False}
    if not results:
        return {**summary, "reason": "no archive given"}
    for result in results:
        if not result["ok"]:
            return {**summary, "reason": f"{result['archive_name']}: {result['reason']}"}
    summary["tenant_id"] = results[0]["tenant_id"]
    summary["from_first_event"] = results[0]["events_before"] == 0 and results[0]["start_hash"] == AUDIT_GENESIS_HASH
    previous = None
    for result in results:
        if result["tenant_id"] != summary["tenant_id"]:
            return {**summary, "reason": f"{result['archive_name']} belongs to another tenant"}
        if previous is not None and (result["start_hash"] != previous["head_hash"]
                                     or result["events_before"] != previous["events_archived"]):
            return {**summary, "reason": f"{result['archive_name']} does not start where {previous['archive_name']} ends"}
        previous = result
    return {**summary, "ok": True, "events_archived": previous["events_archived"], "head_hash": previous["head_hash"]}


def hash_in_archives(archives: list[Path], position: int) -> str | None:
    """Hash of the tenant's `position`-th event (1-based) as the archive holding it records it, or
    None when none of these archives holds it. Verify the archives first (`verify_history`)."""
    for archive in map(Path, archives):
        manifest = load_manifest(manifest_path(archive))
        if manifest["events_before"] < position <= manifest["events_archived"]:
            with gzip.open(archive, "rt", encoding="utf-8") as lines:
                for count, line in enumerate(lines, start=manifest["events_before"] + 1):
                    if count == position:
                        return json.loads(line)["hash"]
    return None


def plan_prune(pool: PgStatePool, archive: Path, *, min_age_days: int, now: datetime | None = None) -> dict[str, Any]:
    """Everything prune checks, without deleting. Raises AuditArchiveError when prune would refuse."""
    archive = Path(archive)
    manifest = load_manifest(manifest_path(archive))
    if manifest["tenant_id"] != pool.tenant_id:
        raise AuditArchiveError("the archive belongs to another tenant than TENANT_ID")
    checked = verify_archive(archive, manifest)
    if not checked["ok"]:
        raise AuditArchiveError(f"the archive does not verify ({checked['reason']}); nothing was deleted")
    newest = datetime.fromisoformat(manifest["last_recorded_at"])
    age_days = ((now or datetime.now(timezone.utc)) - newest).days
    if age_days < min_age_days:
        raise AuditArchiveError(
            f"the newest event in the archive is {age_days} day(s) old; prune keeps events newer than "
            f"{min_age_days} day(s) (--min-age-days)")
    with pool.transaction() as conn:
        _check_live_matches(conn, manifest)
    return manifest


def _check_live_matches(conn, manifest: dict[str, Any]) -> None:
    """The live log must start exactly where the archive starts and hold exactly its events."""
    tenant_id = manifest["tenant_id"]
    start_hash, events_before = chain_start(conn, tenant_id)
    if (start_hash, events_before) != (manifest["start_hash"], manifest["events_before"]):
        raise AuditArchiveError(
            "the archive does not start where the live log starts: it was pruned already, or an older "
            "archive has to be pruned first. Nothing was deleted")
    expected, events, first_seq = start_hash, 0, None
    with conn.cursor(name="audit_prune_check") as cursor:
        cursor.itersize = 1000
        cursor.execute(
            "SELECT seq, payload, prev_hash, hash FROM audit_events WHERE tenant_id = %s AND seq <= %s ORDER BY seq",
            (tenant_id, manifest["through_seq"]))
        for row in cursor:
            if row["prev_hash"] != expected or row["hash"] != audit_event_hash(row["prev_hash"], row["payload"]):
                raise AuditArchiveError(f"the live audit chain does not verify at seq {row['seq']}; nothing was deleted")
            expected, events = row["hash"], events + 1
            first_seq = first_seq if first_seq is not None else row["seq"]
    # The chain commits to every payload, so the same start, count and head mean the same events.
    if (events, first_seq, expected) != (manifest["events"], manifest["first_seq"], manifest["head_hash"]):
        raise AuditArchiveError("the live log does not hold the events the archive holds; nothing was deleted")


def prune(pool: PgStatePool, archive: Path, *, min_age_days: int, now: datetime | None = None,
          guard: Callable[[Any], ContextManager] | None) -> dict[str, Any]:
    """Deletes the events one verified archive holds and records the checkpoint. Returns the manifest.

    `guard` gets the transaction's connection and returns a context manager that raises when a legal
    hold forbids the delete (`LegalHolds.guarding`). It is entered before the audit lock, which is
    the lock order `backend/hold_records.py` sets, and left after the commit. It has no default: a caller
    without holds says so with None.

    Needs the role that owns `audit_events` (it disables and re-enables the append-only trigger
    inside the transaction). Appends wait for the commit; nothing else can delete meanwhile.
    """
    manifest = plan_prune(pool, archive, min_age_days=min_age_days, now=now)
    tenant_id = manifest["tenant_id"]
    with ExitStack() as held, pool.transaction() as conn:
        conn.execute("SET LOCAL statement_timeout = 0")
        if guard is not None:
            held.enter_context(guard(conn))
        # The lock every append takes: no event can land between the check and the delete.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"audit:{tenant_id}",))
        _check_live_matches(conn, manifest)
        conn.execute("ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_update_delete")
        deleted = conn.execute(
            "DELETE FROM audit_events WHERE tenant_id = %s AND seq <= %s", (tenant_id, manifest["through_seq"])
        ).rowcount
        conn.execute("ALTER TABLE audit_events ENABLE TRIGGER audit_events_no_update_delete")
        if deleted != manifest["events"]:
            raise AuditArchiveError(f"expected to delete {manifest['events']} event(s), matched {deleted}; rolled back")
        conn.execute(
            "INSERT INTO audit_checkpoints (tenant_id, created_at, first_seq, through_seq, events, events_archived, "
            "start_hash, head_hash, archive_name, archive_sha256) VALUES (%s, now(), %s, %s, %s, %s, %s, %s, %s, %s)",
            (tenant_id, manifest["first_seq"], manifest["through_seq"], manifest["events"],
             manifest["events_archived"], manifest["start_hash"], manifest["head_hash"],
             manifest["archive_name"], manifest["archive_sha256"]),
        )
    return manifest
