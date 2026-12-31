"""One Postgres connection pool shared by every tenant of a deployment (`TENANTS_FILE`).

A single-tenant deployment binds each connection to its tenant once, when the connection opens.
With several tenants that would take a pool per tenant and replica, and Postgres would run out of
connections long before the tenants ran out of memory. Here the connections are shared and the
binding belongs to the checkout:

* `connection(tenant_id)` sets the `app.tenant_id` row-level-security GUC before the caller gets
  the connection. If that fails, the caller gets an error, never an unbound connection.
* The GUC is cleared when the connection goes back. A connection that was somehow used without
  being bound would then match no tenant's rows.

Row-level security is the second barrier (every statement also filters by `tenant_id`), and with
several tenants in one process it has to work. So a role that bypasses it is refused rather than
warned about, unless `allow_rls_bypass` is set (development and test).
"""
from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from typing import Any, Iterator

logger = logging.getLogger(__name__)

_BYPASS_SQL = "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"

# The tables that hold tenants' rows (alembic/versions). Ones not yet migrated are not found.
_TENANT_TABLES = ("documents", "parent_chunks", "child_chunks", "ingestion_jobs", "rate_limit_hits",
                  "audit_events", "audit_checkpoints", "legal_holds")

# A table without row-level security protects nothing. Without FORCE, neither does one the role
# owns, directly or through membership in the owning role. Resolving via to_regclass() follows
# PostgreSQL's full search_path rather than only current_schema().
_UNPROTECTED_TABLE_SQL = (
    "SELECT c.relname FROM unnest(%s::text[]) AS t(name) "
    "JOIN pg_class c ON c.oid = to_regclass(t.name) "
    "WHERE c.relkind IN ('r', 'p') "
    "AND (NOT c.relrowsecurity OR (NOT c.relforcerowsecurity AND pg_has_role(current_user, c.relowner, 'USAGE'))) "
    "LIMIT 1")


class RowLevelSecurityBypassed(RuntimeError):
    """The database role skips row-level security, so it must not serve several tenants."""

    def __init__(self) -> None:
        super().__init__(
            "The Postgres role bypasses row-level security (superuser, BYPASSRLS, or owner of a table without "
            "FORCE ROW LEVEL SECURITY), or a tenant table has row-level security disabled. A deployment that "
            "serves several tenants needs it to apply: see 'Database role' in docs/operations/local-and-production.md")


class SharedTenantPool:
    """Lazily opened psycopg pool whose connections are bound to a tenant per checkout."""

    def __init__(self, dsn: str, *, vectors: bool = False, allow_rls_bypass: bool = False,
                 connect_timeout_seconds: int = 5, statement_timeout_ms: int = 30000, max_size: int = 10,
                 timeout_seconds: float = 10.0):
        if not dsn:
            raise ValueError("dsn must not be empty")
        self.dsn = dsn
        self._vectors = vectors  # register pgvector's adapters on every connection
        self._allow_rls_bypass = allow_rls_bypass
        self._connect_timeout_seconds = connect_timeout_seconds
        self._statement_timeout_ms = statement_timeout_ms
        self._max_size = max_size
        self._timeout_seconds = timeout_seconds
        self._pool: Any = None
        self._lock = threading.Lock()

    @staticmethod
    def _bind(conn, tenant_id: str) -> None:
        # Autocommit makes this one round trip, and a session-level setting that no later
        # rollback on the connection can undo.
        conn.autocommit = True
        try:
            conn.execute("SELECT set_config('app.tenant_id', %s, false)", (tenant_id,))
        finally:
            conn.autocommit = False

    def _configure(self, conn) -> None:
        if self._vectors:
            from pgvector.psycopg import register_vector

            register_vector(conn)
            conn.commit()
        if not self._allow_rls_bypass:
            self._require_rls(conn)

    @staticmethod
    def _require_rls(conn) -> None:
        row = conn.execute(_BYPASS_SQL).fetchone()
        conn.commit()
        if row is None or row[0]:
            raise RowLevelSecurityBypassed()
        unprotected = conn.execute(_UNPROTECTED_TABLE_SQL, (list(_TENANT_TABLES),)).fetchone()
        conn.commit()
        if unprotected is not None:
            raise RowLevelSecurityBypassed()

    def check_role(self) -> None:
        """Raises `RowLevelSecurityBypassed` when the role skips row-level security. The pool
        refuses such a connection anyway; asking at startup gives the operator the reason instead
        of a pool timeout. A database that cannot be reached is the readiness probe's to report."""
        if self._allow_rls_bypass:
            return
        import psycopg

        try:
            conn = psycopg.connect(self.dsn, connect_timeout=self._connect_timeout_seconds)
        except psycopg.Error as exc:
            logger.warning("database role check skipped: not reachable (%s)", type(exc).__name__)
            return
        with conn:
            self._require_rls(conn)

    def _get_pool(self):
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
                    reset=lambda conn: self._bind(conn, ""),
                    check=ConnectionPool.check_connection,
                    open=True,
                )
            return self._pool

    @contextmanager
    def connection(self, tenant_id: str) -> Iterator[Any]:
        """A connection bound to `tenant_id`: committed on a clean exit, rolled back on an error."""
        if not tenant_id:
            raise ValueError("tenant_id must not be empty")
        with self._get_pool().connection() as conn:
            self._bind(conn, tenant_id)
            yield conn

    def close(self) -> None:
        """Closes the pool, if one was ever created. Idempotent."""
        with self._lock:
            if self._pool is not None:
                self._pool.close()
                self._pool = None
