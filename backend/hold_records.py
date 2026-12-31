"""Hold records: legal holds kept in a database, with the lock that makes accepting one exact.

A hold in a file has no moment from which it counts: an editor takes no lock, and a delete that
read the file just before the edit commits just after it. Here every change to the holds takes the
**holds lock**, and so does every delete or replacement, between its last check and its commit:

* a hold accepted before the delete takes the lock is seen by the delete, which rolls back;
* a hold placed after that waits for the delete's commit, so it is accepted only once the change
  is finished.

`locked()` is the deleting side, `changing()` the placing side. `backend.legal_hold.LegalHolds`
combines these records with the holds file; `scripts/legal_holds.py` is what an operator runs.

Postgres keeps the records in `legal_holds` (Alembic 0008) and locks with a transaction-level
advisory lock per tenant: shared for deletes, exclusive for changes. The check is a statement of
its own after the lock, so under READ COMMITTED it sees every hold committed before the lock was
granted. Under a stricter isolation level it would not, and the check refuses.

SQLite keeps them in a second file beside the store (`rag_store.holds.db` for `rag_store.db`; a store
whose name does not end in .db gets `.holds` after its full name, so no two stores share one) and
locks with BEGIN IMMEDIATE on that file. In the store's own file a hold would have to wait for the
whole delete and could never stop it. The store records that the second file exists
(`store_meta.legal_holds_file`), so a holds file that went missing is an error, not an empty list.

A record is never deleted. Releasing one stamps who released it, when and why; triggers in both
databases reject a delete and any other edit.

Lock order: the holds lock comes before the audit log's append lock. Never record an audit event
and then ask for the holds lock in the same transaction.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import astuple, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

SQLITE_MARKER = "legal_holds_file"  # the store_meta key that says the second file exists
_SQLITE_TIMEOUT_SECONDS = 30


class HoldRecordsUnavailable(Exception):
    """The hold records cannot be read or trusted, so nothing may be deleted or replaced."""


@dataclass(frozen=True)
class HoldRecord:
    """One hold. `claim_id` None freezes every document of the tenant."""

    hold_id: str
    claim_id: str | None
    reason: str
    placed_by: str
    recorded_by: str  # the system user who ran the command
    placed_at: str
    source: str  # "command" or "file"
    file_entry: str | None = None  # the holds file's entry, as JSON
    released_at: str | None = None
    released_by: str | None = None
    release_reason: str | None = None
    release_recorded_by: str | None = None


_COLUMNS = ", ".join(field.name for field in fields(HoldRecord))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _record(row: Iterable[Any]) -> HoldRecord:
    return HoldRecord(*(value.astimezone(timezone.utc).isoformat(timespec="microseconds")
                        if isinstance(value, datetime) else value for value in row))


class HoldChange:
    """What can be done to the holds while the holds lock is held exclusively."""

    def __init__(self, records: HoldRecords, connection):
        self._records, self._connection = records, connection

    def active(self) -> list[HoldRecord]:
        return self._records._select(self._connection, "WHERE {scope} released_at IS NULL")

    def add(self, *, claim_id: str | None, reason: str, placed_by: str, recorded_by: str, source: str = "command",
            file_entry: str | None = None) -> HoldRecord:
        # The time is read under the lock, so it is never earlier than a delete the hold missed.
        hold = HoldRecord(uuid.uuid4().hex, claim_id, reason, placed_by, recorded_by, _now(), source, file_entry)
        self.copy(hold)
        return hold

    def copy(self, hold: HoldRecord) -> bool:
        """Adds a record as it is. False when one with this id exists, which then stays as it is."""
        records = self._records
        columns = _COLUMNS + ("" if not records._scope else ", tenant_id")
        values = (*astuple(hold), *records._scope)
        marks = ", ".join("?" * len(values))
        return records._run(self._connection, f"INSERT INTO legal_holds ({columns}) VALUES ({marks}) "  # nosec B608
                            "ON CONFLICT DO NOTHING", values).rowcount == 1

    def release(self, hold_id: str, *, released_by: str, reason: str, recorded_by: str) -> str:
        released_at = _now()
        changed = self._records._run(
            self._connection, "UPDATE legal_holds SET released_at = ?, released_by = ?, release_reason = ?, "
            "release_recorded_by = ? WHERE {scope} hold_id = ? AND released_at IS NULL",
            (released_at, released_by, reason, recorded_by, *self._records._scope, hold_id)).rowcount
        if changed != 1:
            raise ValueError(f"no active hold record has the id {hold_id!r}")
        return released_at


class HoldRecords(ABC):
    _scope: tuple = ()  # the values the `{scope}` in a statement stands for
    _scope_sql = ""

    @abstractmethod
    def prepare(self) -> None:
        """Creates what the records need, where the application does that itself."""

    @abstractmethod
    def locked(self, connection=None):
        """Context manager for a delete or replacement: takes the holds lock and yields the
        connection to check on. Commit inside it, or, when `connection` is given, on that connection."""

    @abstractmethod
    def changing(self):
        """Context manager for changing the holds: yields a `HoldChange` under the exclusive holds
        lock. The change is accepted when the block has ended without an exception."""

    @abstractmethod
    def _reading(self, connection=None):
        """Context manager: a connection for one read, without the lock."""

    @abstractmethod
    def _run(self, connection, statement: str, values: Iterable[Any] = ()):
        """Executes one statement written with `?` and `{scope}`."""

    @abstractmethod
    def _require_fresh_reads(self, connection) -> None:
        """Raises unless a statement on `connection` sees everything committed before it."""

    def scope_held(self, claim_id: str | None, connection=None) -> str | None:
        """"claim" or "everything" when documents of this claim (None: global) are held, else None."""
        with self._reading(connection) as reader:
            if connection is not None:
                self._require_fresh_reads(reader)
            rows = self._run(reader, "SELECT DISTINCT claim_id FROM legal_holds WHERE {scope} released_at IS NULL "
                             "AND (claim_id IS NULL OR claim_id = CAST(? AS text))", (*self._scope, claim_id)).fetchall()
        held = {row[0] for row in rows}
        return "claim" if held - {None} else "everything" if held else None

    def active(self, connection=None) -> list[HoldRecord]:
        with self._reading(connection) as reader:
            return self._select(reader, "WHERE {scope} released_at IS NULL")

    def history(self, connection=None) -> list[HoldRecord]:
        """Every hold ever recorded, released ones included."""
        with self._reading(connection) as reader:
            return self._select(reader, "WHERE {scope} 1 = 1")

    def _select(self, connection, where: str) -> list[HoldRecord]:
        return [_record(row) for row in self._run(
            connection, f"SELECT {_COLUMNS} FROM legal_holds {where} ORDER BY placed_at, hold_id",  # nosec B608
            self._scope).fetchall()]


class PostgresHoldRecords(HoldRecords):
    """`connect` returns a connection bound to the tenant, which `close()` rolls back and gives back."""

    _scope_sql = "tenant_id = ? AND"

    def __init__(self, tenant_id: str, connect: Callable[[], Any] | None = None):
        self._scope = (tenant_id,)
        self._key = json.dumps(["legal-holds", tenant_id])
        self._connect = connect

    def prepare(self) -> None:
        """Nothing: Alembic 0008 makes the table."""

    def _run(self, connection, statement, values=()):
        import psycopg
        from psycopg.rows import tuple_row

        try:
            # A cursor of its own row type: the audit log's connections return dictionaries.
            return connection.cursor(row_factory=tuple_row).execute(
                statement.replace("{scope}", self._scope_sql).replace("?", "%s"), tuple(values))
        except psycopg.errors.UndefinedTable:
            raise HoldRecordsUnavailable("the legal_holds table does not exist; run `alembic upgrade head`") from None
        except psycopg.errors.InsufficientPrivilege:
            raise HoldRecordsUnavailable("the database role may not use the legal_holds table") from None
        # Any other database error goes to the caller as it is: the transaction cannot commit
        # after it, and the ingestion worker retries an outage but not a refusal.

    @contextmanager
    def _reading(self, connection=None) -> Iterator[Any]:
        if connection is not None:
            yield connection
            return
        own = self._connect()
        try:
            yield own
        finally:
            own.close()

    def _require_fresh_reads(self, connection) -> None:
        level = self._run(connection, "SELECT current_setting('transaction_isolation')").fetchone()[0]
        if level not in ("read committed", "read uncommitted"):
            raise HoldRecordsUnavailable(f"the check needs READ COMMITTED and the transaction runs as {level.upper()}")

    @contextmanager
    def locked(self, connection=None) -> Iterator[Any]:
        with self._reading(connection) as conn:
            self._run(conn, "SELECT pg_advisory_xact_lock_shared(hashtextextended(?, 0))", (self._key,))
            yield conn

    @contextmanager
    def changing(self, connection=None) -> Iterator[HoldChange]:
        with self._reading(connection) as conn:
            try:
                self._run(conn, "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (self._key,))
                self._require_fresh_reads(conn)
                yield HoldChange(self, conn)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise


_SQLITE_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS legal_holds (
        hold_id TEXT PRIMARY KEY, claim_id TEXT, reason TEXT NOT NULL, placed_by TEXT NOT NULL,
        recorded_by TEXT NOT NULL, placed_at TEXT NOT NULL, source TEXT NOT NULL, file_entry TEXT,
        released_at TEXT, released_by TEXT, release_reason TEXT, release_recorded_by TEXT
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS legal_holds_no_delete BEFORE DELETE ON legal_holds
    BEGIN SELECT RAISE(ABORT, 'legal_holds keeps every record (DELETE rejected)'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS legal_holds_release_only BEFORE UPDATE ON legal_holds
    WHEN OLD.released_at IS NOT NULL OR NEW.released_at IS NULL OR NEW.released_by IS NULL
      OR NEW.release_reason IS NULL OR NEW.release_recorded_by IS NULL
      OR (NEW.hold_id, NEW.claim_id, NEW.reason, NEW.placed_by, NEW.recorded_by, NEW.placed_at, NEW.source, NEW.file_entry)
         IS NOT (OLD.hold_id, OLD.claim_id, OLD.reason, OLD.placed_by, OLD.recorded_by, OLD.placed_at, OLD.source, OLD.file_entry)
    BEGIN SELECT RAISE(ABORT, 'a legal hold can only be released once and not edited (UPDATE rejected)'); END
    """,
)


def sqlite_holds_path(store_path: str | Path) -> Path:
    """The holds file of a SQLite store. Its name is reserved: a store with such a name could be the
    holds file of another store, so it is refused."""
    # Resolved, so that two processes naming the store differently share one holds file.
    store = Path(store_path).expanduser().resolve()
    if store.name.endswith((".holds.db", ".holds")):
        raise ValueError(f"{store.name} is a name for a legal holds file; give the document store another name")
    return store.with_name(f"{store.name[:-3]}.holds.db" if store.name.endswith(".db") else f"{store.name}.holds")


class SqliteHoldRecords(HoldRecords):
    def __init__(self, store_path: str | Path):
        self.path = sqlite_holds_path(store_path)
        self._store = Path(store_path).expanduser().resolve()

    @staticmethod
    def _open(path: Path, mode: str = "rw") -> sqlite3.Connection:
        # mode=rw never creates the file: a missing one must fail, not read as "no holds".
        return sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=_SQLITE_TIMEOUT_SECONDS,
                               isolation_level=None)

    def recorded(self) -> bool:
        """True when the store says that its holds file exists."""
        try:
            store = self._open(self._store, "ro")
            try:
                if store.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'store_meta'").fetchone() is None:
                    return False
                return store.execute("SELECT 1 FROM store_meta WHERE key = ?", (SQLITE_MARKER,)).fetchone() is not None
            finally:
                store.close()
        except sqlite3.Error as exc:
            raise HoldRecordsUnavailable(f"the document store cannot be read ({type(exc).__name__})") from None

    def prepare(self) -> None:
        """Creates the holds file on first use. Raises when the store had one and it is gone."""
        if self.recorded():
            if not self.path.is_file():
                raise self._missing()
            return
        try:
            holds = self._open(self.path, "rwc")
            try:
                holds.execute("BEGIN IMMEDIATE")
                if holds.execute("SELECT 1 FROM sqlite_master WHERE name = 'documents' COLLATE NOCASE").fetchone():
                    raise HoldRecordsUnavailable(f"{self.path.name} is a document store; move it to another name")
                for statement in _SQLITE_SCHEMA:
                    holds.execute(statement)
                holds.execute("COMMIT")
            finally:
                holds.close()
            # Only now, or a crash in between would leave a store that waits for a file nobody made.
            store = self._open(self._store)
            try:
                # The table is missing in a database that only an old version has opened.
                store.execute("CREATE TABLE IF NOT EXISTS store_meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL)")
                store.execute("INSERT OR IGNORE INTO store_meta (key, value) VALUES (?, 1)", (SQLITE_MARKER,))
            finally:
                store.close()
        except sqlite3.Error as exc:
            raise HoldRecordsUnavailable(f"{self.path.name} cannot be created ({exc})") from None

    def document_count(self, claim_id: str | None) -> int:
        """How many documents a hold on this claim (None: everything) covers. Reads the store's file
        without opening a store, which would write to it and so wait for a delete under way."""
        store = self._open(self._store, "ro")
        try:
            return store.execute("SELECT COUNT(*) FROM documents WHERE ?1 IS NULL OR claim_id = ?1", (claim_id,)).fetchone()[0]
        finally:
            store.close()

    def _missing(self) -> HoldRecordsUnavailable:
        return HoldRecordsUnavailable(f"{self.path.name} is missing; restore it from a backup")

    def _run(self, connection, statement, values=()):
        try:
            return connection.execute(statement.replace("{scope}", self._scope_sql), tuple(values))
        except sqlite3.Error as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY:
                raise  # it passes, so the ingestion worker should retry and not fail the job
            raise HoldRecordsUnavailable(f"{self.path.name} cannot be used ({exc})") from None

    @contextmanager
    def _reading(self, connection=None) -> Iterator[sqlite3.Connection]:
        if connection is not None:
            yield connection
            return
        if not self.path.is_file():
            raise self._missing()
        try:
            own = self._open(self.path)
        except sqlite3.Error as exc:
            raise HoldRecordsUnavailable(f"{self.path.name} cannot be opened ({exc})") from None
        try:
            yield own
        finally:
            own.close()  # rolls back, which releases the lock

    def _require_fresh_reads(self, connection) -> None:
        """Every connection given here holds the write lock, so nothing can be newer."""

    @contextmanager
    def locked(self, connection=None) -> Iterator[sqlite3.Connection]:
        """`connection` is ignored: the holds are in a file of their own, and the lock is on it."""
        with self._reading() as conn:
            self._run(conn, "BEGIN IMMEDIATE")
            yield conn

    @contextmanager
    def changing(self) -> Iterator[HoldChange]:
        with self.locked() as conn:
            yield HoldChange(self, conn)
            self._run(conn, "COMMIT")


def records_for(store) -> HoldRecords:
    """The hold records that belong to a document store."""
    if hasattr(store, "tenant_id"):
        return PostgresHoldRecords(store.tenant_id, store._connect)
    return SqliteHoldRecords(store.db_path)
