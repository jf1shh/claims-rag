"""Shared operational state in Postgres (STATE_STORE=postgres, 2026-12-04).

Three pieces of state used to live on one node and so broke as soon as a
second API replica or a separate worker was started:

  * ingestion job records  -- `jobs.db` (SQLite): replica B could not see a
    job replica A created, so `GET /api/jobs/{id}` returned 404 half the time
    and two workers could not coordinate a claim.
  * the rate limiter       -- process memory: N replicas allowed N times the
    configured allowance.
  * the audit log          -- a local JSONL file per node: no single ordered
    record, and lost with the node's disk.

`PostgresJobStore`, `PostgresRateLimiter` and `PostgresAuditSink` implement the
same contracts as `SqliteJobStore`, `SlidingWindowRateLimiter` and
`JsonlAuditSink`, on the tables created by Alembic migration 0004. They share
one small connection pool (`PgStatePool`) that is separate from the vector
store's pool, so a burst of retrieval queries cannot starve audit writes.

Tenant isolation matches the vector store: the pool sets the `app.tenant_id`
GUC on every connection for row-level security, and every statement also
filters by `tenant_id`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Iterator, Sequence

from backend.audit import AuditSink
from backend.ingestion import IngestionJob, IngestionStatus
from backend.job_store import _TERMINAL_STATUSES, _TERMINAL_SUCCESS_STATUSES, _UPDATABLE_FIELDS
from backend.rate_limit import RateLimiter, RateLimitExceeded, SlidingWindowRateLimiter

logger = logging.getLogger(__name__)

# The first audit event of a tenant chains to this value.
AUDIT_GENESIS_HASH = "0" * 64


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class PgStatePool:
    """Lazily opened psycopg pool bound to one tenant's RLS GUC, or one tenant's view of a
    pool shared by several (`shared_pool`).

    `transaction()` yields a connection, commits when the block exits cleanly
    and rolls back when it raises. A starved pool raises
    `psycopg_pool.PoolTimeout` instead of hanging.
    """

    def __init__(
        self,
        dsn: str,
        tenant_id: str,
        *,
        connect_timeout_seconds: int = 5,
        statement_timeout_ms: int = 30000,
        max_size: int = 5,
        timeout_seconds: float = 10.0,
        shared_pool=None,
    ):
        if not dsn:
            raise ValueError("dsn must not be empty")
        if not tenant_id:
            raise ValueError("tenant_id must not be empty")
        self.dsn = dsn
        self.tenant_id = tenant_id
        self._connect_timeout_seconds = connect_timeout_seconds
        self._statement_timeout_ms = statement_timeout_ms
        self._max_size = max_size
        self._timeout_seconds = timeout_seconds
        # Several tenants in one deployment: one SharedTenantPool for all of them, which binds
        # each checkout to this object's tenant (backend/tenant_pool.py).
        self._shared_pool = shared_pool
        self._pool = None
        self._lock = threading.Lock()

    def _configure(self, conn) -> None:
        # Session-scoped (is_local=false) so RLS applies to every statement on
        # this physical connection. Must leave the connection idle.
        conn.execute("SELECT set_config(%s, %s, false)", ("app.tenant_id", self.tenant_id))
        conn.commit()

    def _get_pool(self):
        if self._pool is None:
            with self._lock:
                if self._pool is None:
                    from psycopg_pool import ConnectionPool

                    self._pool = ConnectionPool(
                        self.dsn,
                        min_size=1,
                        max_size=self._max_size,
                        timeout=self._timeout_seconds,
                        kwargs={
                            "connect_timeout": self._connect_timeout_seconds,
                            "options": f"-c statement_timeout={self._statement_timeout_ms}",
                            "autocommit": False,
                        },
                        configure=self._configure,
                        check=ConnectionPool.check_connection,
                        open=True,
                    )
        return self._pool

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        from psycopg.rows import dict_row

        pool = self._shared_pool
        with (pool.connection(self.tenant_id) if pool is not None else self._get_pool().connection()) as conn:
            conn.row_factory = dict_row
            yield conn

    def ping(self) -> None:
        """Raises if the state database is unreachable (readiness probe)."""
        with self.transaction() as conn:
            conn.execute("SELECT 1")

    def close(self) -> None:
        """Closes this object's own pool, if one was ever created. Idempotent. A shared pool is
        closed by whoever made it."""
        with self._lock:
            if self._pool is not None:
                self._pool.close()
                self._pool = None


# --------------------------------------------------------------------------- #
# Ingestion jobs
# --------------------------------------------------------------------------- #


class PostgresJobStore:
    """Durable ingestion-job records shared by every API replica and worker.

    Same contract as `SqliteJobStore` (backend/job_store.py); see that class
    for what each method guarantees. Differences that matter:

    * `claim()` is one UPDATE whose WHERE re-checks the lease, so two workers
      racing for the same job are serialised by the row lock and exactly one
      gets "claimed".
    * Jobs are keyed by (tenant_id, job_id). `get()` raises KeyError for a job
      id that belongs to another tenant, exactly as for one that does not
      exist, so a job id is not an existence oracle across tenants.
      (`SqliteJobStore` raises PermissionError there; both map to "not
      yours".)
    """

    _COLUMNS = (
        "job_id, tenant_id, document_id, claim_id, filename, checksum, idempotency_key, "
        "status, progress, retry_count, error_code, error_message, created_at, updated_at"
    )

    def __init__(self, pool: PgStatePool):
        self._pool = pool

    # -- reads ------------------------------------------------------------ #

    def get(self, job_id: str, tenant_id: str) -> IngestionJob:
        with self._pool.transaction() as conn:
            row = conn.execute(
                f"SELECT {self._COLUMNS} FROM ingestion_jobs WHERE tenant_id = %s AND job_id = %s",
                (tenant_id, job_id),
            ).fetchone()
        if row is None:
            raise KeyError(job_id)
        return _row_to_job(row)

    def find_by_dedupe_key(self, tenant_id: str, dedupe_key: str) -> IngestionJob | None:
        """Newest job for this dedupe key (a re-upload after the first job
        finished creates a second row with the same key)."""
        with self._pool.transaction() as conn:
            row = conn.execute(
                f"SELECT {self._COLUMNS} FROM ingestion_jobs "
                "WHERE tenant_id = %s AND idempotency_key = %s ORDER BY created_at DESC LIMIT 1",
                (tenant_id, dedupe_key),
            ).fetchone()
        return _row_to_job(row) if row else None

    def find_latest_by_dedupe_prefix(self, tenant_id: str, prefix: str) -> IngestionJob | None:
        """See SqliteJobStore.find_latest_by_dedupe_prefix."""
        with self._pool.transaction() as conn:
            row = conn.execute(
                f"SELECT {self._COLUMNS} FROM ingestion_jobs "
                "WHERE tenant_id = %s AND left(idempotency_key, %s) = %s "
                "AND strpos(substr(idempotency_key, %s), ':') = 0 ORDER BY created_at DESC LIMIT 1",
                (tenant_id, len(prefix), prefix, len(prefix) + 1),
            ).fetchone()
        return _row_to_job(row) if row else None

    # -- writes ----------------------------------------------------------- #

    def create(self, job: IngestionJob) -> IngestionJob:
        with self._pool.transaction() as conn:
            conn.execute(
                """
                INSERT INTO ingestion_jobs (
                    job_id, tenant_id, document_id, claim_id, filename, checksum,
                    idempotency_key, status, progress, retry_count, error_code,
                    error_message, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, job_id) DO NOTHING
                """,
                (
                    job.job_id,
                    job.tenant_id,
                    job.document_id,
                    job.claim_id,
                    job.filename,
                    job.checksum,
                    job.idempotency_key,
                    job.status.value,
                    job.progress,
                    job.retry_count,
                    job.error_code,
                    job.error_message,
                    job.created_at,
                    job.updated_at,
                ),
            )
        # ON CONFLICT DO NOTHING: an idempotent replay returns the existing row.
        return self.get(job.job_id, job.tenant_id)

    def update(self, job_id: str, tenant_id: str, **fields: Any) -> IngestionJob:
        from psycopg import sql

        unknown = set(fields) - _UPDATABLE_FIELDS
        if unknown:
            raise ValueError(f"cannot update non-updatable job fields: {sorted(unknown)}")
        # Column names come from the _UPDATABLE_FIELDS allowlist checked above
        # and are quoted as identifiers; values are always bound parameters.
        assignments = [sql.SQL("{} = %s").format(sql.Identifier(name)) for name in fields]
        assignments.append(sql.SQL("updated_at = %s"))
        statement = sql.SQL("UPDATE ingestion_jobs SET {} WHERE job_id = %s AND tenant_id = %s").format(
            sql.SQL(", ").join(assignments)
        )
        values = [value.value if isinstance(value, Enum) else value for value in fields.values()]
        with self._pool.transaction() as conn:
            cursor = conn.execute(statement, (*values, _utcnow(), job_id, tenant_id))
            if cursor.rowcount == 0:
                raise KeyError(job_id)
        return self.get(job_id, tenant_id)

    def fail_if_unclaimed(
        self, job_id: str, tenant_id: str, error_code: str, error_message: str, lease_seconds: float,
        claim_token: str | None = None, now: datetime | None = None,
    ) -> bool:
        """See SqliteJobStore.fail_if_unclaimed. The row lock serialises it with claim()."""
        now = now or _utcnow()
        cutoff = now - timedelta(seconds=lease_seconds)
        with self._pool.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE ingestion_jobs
                SET status = %s, progress = 0, error_code = %s, error_message = %s, updated_at = %s
                WHERE job_id = %s AND tenant_id = %s AND status = %s
                  AND (claimed_at IS NULL OR claimed_at < %s OR claim_token = %s)
                """,
                (IngestionStatus.failed.value, error_code, error_message, now, job_id, tenant_id,
                 IngestionStatus.queued.value, cutoff, claim_token),
            )
            return cursor.rowcount > 0

    def claim(
        self, job_id: str, tenant_id: str, claim_token: str, lease_seconds: float, now: datetime | None = None
    ) -> str:
        """Returns "claimed", "duplicate" or "held"; see SqliteJobStore.claim."""
        now = now or _utcnow()
        cutoff = now - timedelta(seconds=lease_seconds)
        with self._pool.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE ingestion_jobs SET claimed_at = %s, claim_token = %s, updated_at = %s
                WHERE job_id = %s AND tenant_id = %s
                  AND status <> ALL(%s)
                  AND (claimed_at IS NULL OR claimed_at < %s OR claim_token = %s)
                """,
                (now, claim_token, now, job_id, tenant_id, list(_TERMINAL_SUCCESS_STATUSES), cutoff, claim_token),
            )
            if cursor.rowcount > 0:
                return "claimed"
            row = conn.execute(
                "SELECT status FROM ingestion_jobs WHERE job_id = %s AND tenant_id = %s", (job_id, tenant_id)
            ).fetchone()
        if row is None:
            raise KeyError(job_id)
        if row["status"] in _TERMINAL_SUCCESS_STATUSES:
            return "duplicate"
        return "held"

    # -- claim purge / job retention --------------------------------------- #

    def active_jobs_for_claim(self, tenant_id: str, claim_id: str) -> int:
        with self._pool.transaction() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM ingestion_jobs "
                "WHERE tenant_id = %s AND claim_id IS NOT DISTINCT FROM %s AND status <> ALL(%s)",
                (tenant_id, claim_id, list(_TERMINAL_STATUSES)),
            ).fetchone()
        return row["n"]

    def count_for_claim(self, tenant_id: str, claim_id: str) -> int:
        with self._pool.transaction() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM ingestion_jobs WHERE tenant_id = %s AND claim_id IS NOT DISTINCT FROM %s",
                (tenant_id, claim_id),
            ).fetchone()
        return row["n"]

    def delete_for_claim(
        self, tenant_id: str, claim_id: str, *, finished_by: datetime | None = None, keep_files: Sequence[str] = (),
    ) -> int:
        query = "DELETE FROM ingestion_jobs WHERE tenant_id = %s AND claim_id IS NOT DISTINCT FROM %s"
        params = [tenant_id, claim_id]
        if finished_by is not None:
            query += " AND created_at <= %s AND status = ANY(%s::text[]) AND filename <> ALL(%s::text[])"
            params += [finished_by, list(_TERMINAL_STATUSES), list(keep_files)]
        with self._pool.transaction() as conn:
            return conn.execute(query, params).rowcount

    def scrub_document(self, tenant_id: str, claim_id: str | None, filename: str) -> int:
        with self._pool.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE ingestion_jobs
                SET filename = '[deleted]', checksum = NULL, idempotency_key = NULL, error_message = NULL
                WHERE tenant_id = %s AND claim_id IS NOT DISTINCT FROM %s AND filename = %s
                """,
                (tenant_id, claim_id, filename),
            )
            return cursor.rowcount

    def sweep_terminal(self, tenant_id: str, older_than: datetime) -> int:
        with self._pool.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM ingestion_jobs WHERE tenant_id = %s AND updated_at < %s AND status = ANY(%s)",
                (tenant_id, older_than, list(_TERMINAL_STATUSES)),
            )
            return cursor.rowcount


def _row_to_job(row: dict[str, Any]) -> IngestionJob:
    return IngestionJob(
        job_id=row["job_id"],
        tenant_id=row["tenant_id"],
        document_id=row["document_id"],
        claim_id=row["claim_id"],
        filename=row["filename"],
        checksum=row["checksum"],
        idempotency_key=row["idempotency_key"],
        status=IngestionStatus(row["status"]),
        progress=row["progress"],
        retry_count=row["retry_count"],
        error_code=row["error_code"],
        error_message=row["error_message"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# --------------------------------------------------------------------------- #
# Rate limiting
# --------------------------------------------------------------------------- #


class PostgresRateLimiter(RateLimiter):
    """Sliding-window limiter whose window is shared by every replica.

    Same rule as `SlidingWindowRateLimiter`: at most `max_requests` allowed
    requests per key in any `window_seconds`, and a rejected request is not
    counted. Each check is one short transaction: a per-key advisory lock
    (so concurrent checks for one principal cannot both read "one slot left"),
    prune, count, insert.

    Time comes from the database (`clock_timestamp()`), so replicas with
    skewed clocks still agree on the window. Keys are stored as a SHA-256
    digest; the table never holds a subject identifier.

    If the database is unreachable the limiter falls back to an in-process
    window on this node and logs a warning. Limiting then weakens to
    per-node, which is what every deployment had before this class; it never
    fails open to "no limit" and never turns a database blip into a 500 on
    every chat request.
    """

    SHARED_RETRY_SECONDS = 5.0

    def __init__(
        self,
        pool: PgStatePool,
        max_requests: int = 60,
        window_seconds: float = 60.0,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        if max_requests <= 0:
            raise ValueError("max_requests must be positive")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self._pool = pool
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        # Injected in tests to drive the window deterministically; None means
        # the database clock.
        self._clock = clock
        self._fallback = SlidingWindowRateLimiter(max_requests=max_requests, window_seconds=window_seconds)
        self.fallback_checks = 0
        # After a database failure, skip the shared check for a few seconds so
        # an outage costs one connection timeout, not one per request.
        self._monotonic = monotonic
        self._retry_shared_at = 0.0

    @staticmethod
    def _digest(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    def check(self, key: str) -> None:
        digest = self._digest(key)
        if self._monotonic() < self._retry_shared_at:
            self.fallback_checks += 1
            self._fallback.check(key)
            return
        try:
            allowed = self._check_shared(digest)
        except Exception as exc:
            self.fallback_checks += 1
            self._retry_shared_at = self._monotonic() + self.SHARED_RETRY_SECONDS
            logger.warning(
                "shared rate limiter unavailable (%s); limiting per node for %.0fs",
                type(exc).__name__, self.SHARED_RETRY_SECONDS,
            )
            self._fallback.check(key)
            return
        if not allowed:
            raise RateLimitExceeded("rate limit exceeded")

    def _check_shared(self, digest: str) -> bool:
        tenant_id = self._pool.tenant_id
        with self._pool.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"rate:{tenant_id}:{digest}",))
            if self._clock is not None:
                now = self._clock()
            else:
                now = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
            cutoff = now - timedelta(seconds=self.window_seconds)
            conn.execute(
                "DELETE FROM rate_limit_hits WHERE tenant_id = %s AND key = %s AND hit_at <= %s",
                (tenant_id, digest, cutoff),
            )
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM rate_limit_hits WHERE tenant_id = %s AND key = %s",
                (tenant_id, digest),
            ).fetchone()["n"]
            if count >= self.max_requests:
                # Returning (not raising) lets the prune above commit.
                return False
            conn.execute(
                "INSERT INTO rate_limit_hits (tenant_id, key, hit_at) VALUES (%s, %s, %s)",
                (tenant_id, digest, now),
            )
            return True

    def allow(self, key: str) -> bool:
        try:
            self.check(key)
        except RateLimitExceeded:
            return False
        return True

    def reset(self) -> None:
        """Clears this tenant's recorded hits (used by tests between cases)."""
        with self._pool.transaction() as conn:
            conn.execute("DELETE FROM rate_limit_hits WHERE tenant_id = %s", (self._pool.tenant_id,))
        self._fallback.reset()


# --------------------------------------------------------------------------- #
# Audit log
# --------------------------------------------------------------------------- #


def audit_event_hash(prev_hash: str, payload: str) -> str:
    """SHA-256 over the previous event's hash and this event's canonical JSON."""
    return hashlib.sha256(f"{prev_hash}\n{payload}".encode("utf-8")).hexdigest()


class PostgresAuditSink(AuditSink):
    """Append-only, hash-chained audit log shared by every replica.

    Each event is stored as the canonical JSON text `JsonlAuditSink` would
    write (sorted keys, compact separators), with `hash =
    sha256(prev_hash + "\\n" + payload)` where `prev_hash` is the hash of the
    tenant's previous event. Appends for one tenant are serialised by an
    advisory lock so the chain has a single order across replicas.

    What this gives an auditor:

    * the table rejects UPDATE, DELETE and TRUNCATE (migration 0004 trigger);
    * `verify_chain()` detects an edited payload, a removed row or a reordered
      row even if the trigger was dropped first;
    * it does not detect removal of the newest rows on its own. Record the
      `head_hash` and `events` it returns somewhere outside the database
      (`scripts/verify_audit_chain.py` prints them) and compare on the next run.

    Like the JSONL sink, a failed write raises: an action that cannot be
    audited does not complete.
    """

    REQUIRED_FIELDS = frozenset({"event", "request_id", "tenant_id"})

    def __init__(self, pool: PgStatePool):
        self._pool = pool

    def record(self, event: dict[str, object]) -> None:
        missing = self.REQUIRED_FIELDS - event.keys()
        if missing:
            raise ValueError(f"audit event missing fields: {sorted(missing)}")
        tenant_id = self._pool.tenant_id
        if event["tenant_id"] != tenant_id:
            raise ValueError("audit event tenant does not match the configured tenant")
        now = _utcnow()
        safe_event: dict[str, Any] = dict(event)
        safe_event.setdefault("recorded_at", now.isoformat())
        payload = json.dumps(safe_event, sort_keys=True, separators=(",", ":"))
        with self._pool.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"audit:{tenant_id}",))
            row = conn.execute(
                "SELECT hash FROM audit_events WHERE tenant_id = %s ORDER BY seq DESC LIMIT 1", (tenant_id,)
            ).fetchone()
            # With every older event archived, the chain continues from the checkpoint.
            prev_hash = row["hash"] if row else chain_start(conn, tenant_id)[0]
            conn.execute(
                "INSERT INTO audit_events (tenant_id, recorded_at, event, request_id, payload, prev_hash, hash) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    tenant_id,
                    now,
                    str(safe_event["event"]),
                    str(safe_event["request_id"]),
                    payload,
                    prev_hash,
                    audit_event_hash(prev_hash, payload),
                ),
            )

    def read_events(self) -> list[dict[str, Any]]:
        """Every recorded event for this tenant, in append order."""
        with self._pool.transaction() as conn:
            rows = conn.execute(
                "SELECT payload FROM audit_events WHERE tenant_id = %s ORDER BY seq", (self._pool.tenant_id,)
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def verify_chain(self) -> dict[str, Any]:
        """Recomputes the tenant's hash chain from the first event.

        Returns `{"ok", "events", "head_hash", "first_bad_seq", "reason"}`.
        `ok` is False at the first row whose `prev_hash` is not the previous
        row's hash (a removed or reordered row) or whose `hash` does not match
        its payload (an edited row).

        When older events have been archived (`scripts/archive_audit_log.py`),
        the walk starts from the newest checkpoint: `events` still counts every
        event the tenant ever recorded, and `archived_events` says how many of
        them now live in archive files. Rows deleted without a checkpoint leave
        the first remaining row with a `prev_hash` that matches nothing.
        """
        with self._pool.transaction() as conn:
            expected_prev, archived = chain_start(conn, self._pool.tenant_id)
            events = archived
            with conn.cursor(name="audit_verify") as cursor:
                cursor.itersize = 1000
                cursor.execute(
                    "SELECT seq, payload, prev_hash, hash FROM audit_events WHERE tenant_id = %s ORDER BY seq",
                    (self._pool.tenant_id,),
                )
                for row in cursor:
                    if row["prev_hash"] != expected_prev:
                        return {**_chain_result(False, events, expected_prev, row["seq"], "broken link to previous event"),
                                "archived_events": archived}
                    if row["hash"] != audit_event_hash(row["prev_hash"], row["payload"]):
                        return {**_chain_result(False, events, expected_prev, row["seq"], "payload does not match hash"),
                                "archived_events": archived}
                    expected_prev = row["hash"]
                    events += 1
        return {**_chain_result(True, events, expected_prev, None, None), "archived_events": archived}


    def hash_at(self, position: int) -> str | None:
        """Hash of the tenant's `position`-th event (1-based), the genesis
        hash for 0, or None when the log is shorter than that. Lets a head
        hash recorded outside the database be checked against the log later."""
        if position < 0:
            raise ValueError("position must not be negative")
        if position == 0:
            return AUDIT_GENESIS_HASH
        tenant_id = self._pool.tenant_id
        with self._pool.transaction() as conn:
            archived = chain_start(conn, tenant_id)[1]
            if position <= archived:
                # Archived. Only a position where an archive ended can still be answered here;
                # any other is checked against the archive files (verify_audit_chain.py --archive).
                row = conn.execute(
                    "SELECT head_hash AS hash FROM audit_checkpoints WHERE tenant_id = %s AND events_archived = %s",
                    (tenant_id, position),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT hash FROM audit_events WHERE tenant_id = %s ORDER BY seq OFFSET %s LIMIT 1",
                    (tenant_id, position - archived - 1),
                ).fetchone()
        return row["hash"] if row else None

    def archived_events(self) -> int:
        """How many of this tenant's events have been moved to archive files."""
        with self._pool.transaction() as conn:
            return chain_start(conn, self._pool.tenant_id)[1]


def chain_start(conn, tenant_id: str) -> tuple[str, int]:
    """(hash the tenant's first remaining event must link to, number of events archived before it).

    The genesis hash and 0 until something has been archived. Works with dict rows and tuple rows.
    """
    row = conn.execute(
        "SELECT head_hash, events_archived FROM audit_checkpoints WHERE tenant_id = %s ORDER BY id DESC LIMIT 1",
        (tenant_id,),
    ).fetchone()
    if row is None:
        return AUDIT_GENESIS_HASH, 0
    if isinstance(row, dict):
        return row["head_hash"], int(row["events_archived"])
    return row[0], int(row[1])


def _chain_result(ok: bool, events: int, head_hash: str, first_bad_seq: int | None, reason: str | None) -> dict[str, Any]:
    return {"ok": ok, "events": events, "head_hash": head_hash, "first_bad_seq": first_bad_seq, "reason": reason}
