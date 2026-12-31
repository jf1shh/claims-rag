"""Postgres + pgvector storage backend (Phase 1 of docs/enterprise-migration.md).

Implements the same `VectorStore` interface as `SQLiteVectorStore`
(`backend/rag_engine.py`) so nothing above the seam changes -- callers in
`backend/app.py`, `backend/agentic_router.py`, the ingest path, and the parity
harness all consume the interface. The schema (Alembic migration
`alembic/versions/0001_initial_enterprise_schema.py`) carries the lessons from
the SQLite implementation forwards:

  * `(tenant_id, claim_id, filename)` unique, NULLS NOT DISTINCT -- a
    cross-claim filename collision is impossible in the schema, not just in
    app code. SQLite enforces the same scoping via `ix_documents_scope`
    instead of a runtime guard.
  * `tenant_id` on every row with row-level security keyed on the
    `app.tenant_id` GUC. RLS is defense in depth -- this store *also* filters
    by tenant_id in SQL -- and it is proven by tests/test_postgres_store.py via
    a restricted role (`SET ROLE`), because a connection-as-owner otherwise
    bypasses RLS.
  * HNSW pgvector index on child embeddings (approximate, vs SQLite's exact
    brute-force matrix search) -- the parity harness defines the acceptable
    divergence (recall@k >= 0.9).
  * Postgres FTS (`websearch_to_tsquery` + a generated `content_tsv` GIN index)
    replaces the FTS5 keyword leg. Query tokens are quoted so operator words
    (and/or/not) are treated as literal terms -- the FTS5 token-quoting lesson.

Retrieval math is byte-for-byte the SQLite recipe: vector leg maps every child
to its max-scoring parent, keyword leg returns the top 40 by ts_rank, both fuse
via Reciprocal Rank Fusion (k=60) over a candidate pool of `max(15, top_k)`,
then the same cross-encoder reranker optionally re-sorts. Physical source files
are written to `storage_dir` only after the DB transaction commits (the
Phase 16 ordering fix), so a rolled-back write can never leave disk out of sync
with the index.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import List, Optional
from urllib.parse import urlsplit, urlunsplit

import numpy as np

from backend.legal_hold import committing_under_holds, refuse_replacing_held
from backend.metrics import stage, timed

logger = logging.getLogger(__name__)


class _DiscardUncommitted(Exception):
    """Thrown into the pool's checkout context so it rolls back, not commits."""


class _PooledConnection:
    """Proxies a pooled psycopg connection so every existing call site's
    `conn = self._connect() ... finally: conn.close()` keeps working
    unchanged. `close()` returns the physical connection to the pool instead
    of closing the socket, and keeps plain `psycopg.Connection.close()`
    semantics: work not explicitly committed is rolled back, never committed
    (the pool's own context exit would commit it).
    """

    __slots__ = ("_cm", "_conn")

    def __init__(self, cm, conn):
        self._cm = cm
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def close(self) -> None:
        from psycopg.pq import TransactionStatus

        if self._conn.info.transaction_status == TransactionStatus.IDLE:
            self._cm.__exit__(None, None, None)
            return
        # Open, failed or broken transaction: exit with an error so the pool
        # rolls back (logging, not raising, if the rollback itself fails) and
        # still checks the connection back in.
        exc = _DiscardUncommitted()
        self._cm.__exit__(_DiscardUncommitted, exc, None)


def _redact_dsn(dsn: str) -> str:
    """Returns the DSN with any password removed (for display in /api/status)."""
    parts = urlsplit(dsn)
    if not parts.netloc or "@" not in parts.netloc:
        return dsn
    userinfo, _, host = parts.netloc.rpartition("@")
    user = userinfo.split(":", 1)[0] if userinfo else ""
    return urlunsplit((parts.scheme, f"{user}@{host}", parts.path, parts.query, parts.fragment))


# pgvector's upper bound for hnsw.ef_search.
_HNSW_MAX_EF_SEARCH = 1000

_HNSW_SCAN_SQL = """
    WITH nearest AS MATERIALIZED (
        SELECT c.parent_id, 1.0 - (c.embedding <=> %(q)s) AS sim
        FROM child_chunks c
        JOIN parent_chunks p ON c.parent_id = p.id
        JOIN documents d ON p.document_id = d.id
        WHERE c.tenant_id = %(t)s
          AND (d.claim_id IS NULL OR d.claim_id = %(c)s)
          AND (d.effective_from IS NULL OR d.effective_from <= %(asof)s::date)
          AND (d.effective_to IS NULL OR d.effective_to > %(asof)s::date)
        ORDER BY c.embedding <=> %(q)s
        LIMIT %(knn_lim)s
    )
    SELECT parent_id, max(sim) AS sim, (SELECT count(*) FROM nearest) AS scanned
    FROM nearest
    GROUP BY parent_id
    ORDER BY sim DESC
    LIMIT %(lim)s
"""


class PostgresVectorStore:
    """pgvector-backed VectorStore scoped to one tenant.

    Callers depend only on the `VectorStore` interface (`backend/rag_engine.py`).
    The `embedding_dimensions` must match the configured embedding model
    (`all-MiniLM-L6-v2` -> 384) and the `vector(N)` column in the schema.
    """

    vector_search_mode: str = "exact"
    hnsw_candidates: int = 100
    # How the HNSW leg scans on pgvector 0.8.0+. Class attributes so the recall script can
    # measure another setting on one store object; nothing in the application changes them.
    hnsw_iterative_scan: str = "relaxed_order"
    hnsw_ef_search: int | None = None

    def __init__(
        self,
        dsn: str,
        tenant_id: str = "local-development",
        storage_dir: Optional[str] = None,
        embedding_dimensions: int = 384,
        blob_store=None,
        pool_connect_timeout_seconds: int = 5,
        pool_statement_timeout_ms: int = 30000,
        pool_max_size: int = 10,
        pool_timeout_seconds: float = 10.0,
        vector_search_mode: str = "exact",
        hnsw_candidates: int = 100,
        shared_pool=None,
    ):
        from backend.rag_engine import STORED_DOCUMENTS_DIR

        if not dsn:
            raise ValueError("dsn must not be empty")
        if not tenant_id:
            raise ValueError("tenant_id must not be empty")
        if vector_search_mode not in {"exact", "hnsw"}:
            raise ValueError("vector_search_mode must be 'exact' or 'hnsw'")
        if hnsw_candidates <= 0:
            raise ValueError("hnsw_candidates must be positive")
        self.dsn = dsn
        self.tenant_id = tenant_id
        self.storage_dir = storage_dir or STORED_DOCUMENTS_DIR
        self.embedding_dimensions = embedding_dimensions
        # Optional object-storage adapter (Phase 2, S3). When set, add/delete
        # route source bytes through it; when None, legacy filesystem behavior.
        self.blob_store = blob_store
        # Exposed for /api/status (path) parity with SQLiteVectorStore.db_path;
        # PG credentials must never be rendered, so keep it redacted.
        self.db_path = _redact_dsn(dsn)
        self.pool_connect_timeout_seconds = pool_connect_timeout_seconds
        self.pool_statement_timeout_ms = pool_statement_timeout_ms
        self.pool_max_size = pool_max_size
        self.pool_timeout_seconds = pool_timeout_seconds
        self.vector_search_mode = vector_search_mode
        self.hnsw_candidates = hnsw_candidates
        # A deployment that serves several tenants passes one SharedTenantPool to all their
        # stores (backend/tenant_pool.py); it then binds each checkout to this store's tenant.
        self._shared_pool = shared_pool
        # Created lazily on first use (see _get_pool) so constructing a store
        # that never touches the DB (scripts, offline tests) opens nothing.
        self._pool = None
        self._pool_lock = threading.Lock()
        # Set once the BYPASSRLS/superuser check has run on a real connection,
        # so a long-lived store only logs the warning (if any) a single time.
        self._rls_bypass_checked = False
        self._pgvector_version: Optional[tuple] = None
        # pgvector < 0.8 only: set once a scan at the default width came back short.
        self._hnsw_wide_scan = False
        # Searches in hnsw mode that fell back to the exact scan because the
        # index scan returned fewer rows than asked for (see _vector_leg_hnsw).
        self.hnsw_exact_fallbacks = 0

    # ------------------------------------------------------------------ #
    # Connection helpers
    # ------------------------------------------------------------------ #

    def _configure_connection(self, conn) -> None:
        """Runs once per new physical connection the pool opens: registers
        pgvector's numpy<->vector adapters and sets this tenant's RLS GUC.
        `set_config(..., false)` scopes the value to the whole session (not
        just the current transaction), so RLS applies across every statement
        run on this physical connection for as long as the pool keeps it.
        Must leave the connection idle -- the pool checks a configured
        connection back in immediately after this returns.
        """
        from pgvector.psycopg import register_vector

        register_vector(conn)
        conn.execute("SELECT set_config(%s, %s, false)", ("app.tenant_id", self.tenant_id))
        conn.commit()
        if not self._rls_bypass_checked:
            self._check_rls_bypass(conn)

    def _check_rls_bypass(self, conn) -> None:
        """Warns once if the connecting role bypasses row-level security
        (superuser or BYPASSRLS), since RLS -- even FORCEd -- never applies
        to such a role: tenant isolation would then rely on query filters
        alone. Never raises -- a failed check must not fail startup."""
        self._rls_bypass_checked = True
        try:
            row = conn.execute(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
            ).fetchone()
            conn.commit()
        except Exception as exc:
            logger.warning("RLS bypass check failed (%s)", type(exc).__name__)
            return
        if row and row[0]:
            logger.warning(
                "Postgres role bypasses row-level security; tenant isolation relies on "
                "query filters only. Use a non-superuser role without BYPASSRLS."
            )

    def _get_pool(self):
        if self._pool is None:
            with self._pool_lock:
                if self._pool is None:
                    from psycopg_pool import ConnectionPool

                    self._pool = ConnectionPool(
                        self.dsn,
                        min_size=1,
                        max_size=self.pool_max_size,
                        timeout=self.pool_timeout_seconds,
                        kwargs={
                            "connect_timeout": self.pool_connect_timeout_seconds,
                            "options": f"-c statement_timeout={self.pool_statement_timeout_ms}",
                            "autocommit": False,
                        },
                        configure=self._configure_connection,
                        check=ConnectionPool.check_connection,
                        open=True,
                    )
        return self._pool

    def _connect(self):
        """Checks out a pooled connection bound to this tenant's RLS GUC.

        Every connection in this class goes through here so the pool's
        `connect_timeout`/`statement_timeout` and the RLS GUC (set once per
        physical connection in `_configure_connection`) apply uniformly. The
        pool is created lazily, thread-safely, on first checkout. Returns a
        `_PooledConnection` proxy, used exactly like the plain connection this
        method used to return directly (`conn = self._connect() ...
        finally: conn.close()`) -- `close()` returns it to the pool instead
        of closing the socket. A starved pool raises `psycopg_pool.PoolTimeout`
        instead of hanging.
        """
        cm = (self._shared_pool.connection(self.tenant_id) if self._shared_pool is not None
              else self._get_pool().connection())
        conn = cm.__enter__()
        return _PooledConnection(cm, conn)

    def close(self) -> None:
        """Closes this store's own pool, if one was ever created. Idempotent. A shared pool is
        closed by whoever made it."""
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    # ------------------------------------------------------------------ #
    # Interface: add / delete / list / chunk
    # ------------------------------------------------------------------ #

    def add_document(self, filename, file_type, file_size, text, embedding_engine, claim_id=None, file_path=None):
        """Stage immutable source bytes, then publish their reference with the index.

        A failed stage or transaction leaves the previous indexed version intact.
        Unreferenced staged blobs can be reclaimed by the maintenance command.

        Chunking, embedding, and source staging all run BEFORE any connection
        is opened -- embedding a large document can take seconds and staging
        is an S3 PUT or an fsync, and running either inside the transaction
        held the row lock that whole time. The transaction below only covers
        the scope check and the inserts themselves. Staged keys are unique
        per call, so staging before the transaction is safe; if the
        transaction then fails, the just-staged blob is deleted since nothing
        references it.
        """
        from backend.rag_engine import PARENT_CHUNK_OVERLAP, TextChunker, engine_model_id, safe_filename
        from backend.source_storage import discard_staged, stage_source

        filename = safe_filename(filename)
        os.makedirs(self.storage_dir, exist_ok=True)
        uploaded_at = time.strftime("%Y-%m-%d %H:%M:%S")

        # 1. Generate parent/child chunks and embeddings up front, with no
        # connection open.
        parent_chunks = TextChunker.chunk(text, chunk_size=1200, chunk_overlap=PARENT_CHUNK_OVERLAP)
        parent_payloads = []
        for p_idx, p_text in enumerate(parent_chunks):
            child_chunks = TextChunker.chunk(p_text, chunk_size=250, chunk_overlap=50)
            child_payloads = []
            if child_chunks:
                embeddings = embedding_engine.embed_chunks(child_chunks)
                for c_text, embedding in zip(child_chunks, embeddings, strict=True):
                    vec = np.asarray(embedding, dtype=np.float32)
                    if vec.shape[0] != self.embedding_dimensions:
                        raise ValueError(
                            f"embedding dimension {vec.shape[0]} does not match configured "
                            f"{self.embedding_dimensions}"
                        )
                    child_payloads.append((c_text, vec))
            parent_payloads.append((p_idx, p_text, child_payloads))

        storage_key, document_version = stage_source(self, filename, file_type, text, file_path)

        try:
            conn = self._connect()
        except Exception:
            discard_staged(self, storage_key, "staged-source")
            raise
        try:
            # Overwrite only the existing row in the SAME scope -- the schema's
            # (tenant_id, claim_id, filename) NULLS NOT DISTINCT unique index
            # already makes a cross-scope collision impossible, so this is a
            # plain scoped delete-then-insert, not a guard.
            # One writer per (tenant, claim, filename) at a time. Without the lock two uploads
            # of the same name each miss the other's uncommitted row, and the second fails on
            # the unique index.
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (json.dumps(["document", self.tenant_id, claim_id, filename]),),
            )
            replaced = conn.execute(
                """
                DELETE FROM documents
                WHERE tenant_id = %s AND filename = %s
                  AND claim_id IS NOT DISTINCT FROM %s
                RETURNING storage_key, effective_from, effective_to, superseded_by
                """,
                (self.tenant_id, filename, claim_id),
            ).fetchone()
            if replaced:
                refuse_replacing_held(self, filename, claim_id, conn)  # raises; the delete rolls back
            replaced_storage_key = replaced[0] if replaced else None
            # A re-upload replaces the content, not the decision about when the document is in
            # force: a retired document stays retired until someone clears its dates.
            currency = tuple(replaced[1:]) if replaced else (None, None, None)

            row = conn.execute(
                """
                INSERT INTO documents (tenant_id, filename, file_type, file_size, uploaded_at, claim_id, storage_key,
                                       document_version, effective_from, effective_to, superseded_by, embedding_model)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (self.tenant_id, filename, file_type, file_size, uploaded_at, claim_id, storage_key, document_version,
                 *currency, engine_model_id(embedding_engine)),
            ).fetchone()
            doc_id = row[0]

            for p_idx, p_text, child_payloads in parent_payloads:
                p_row = conn.execute(
                    """
                    INSERT INTO parent_chunks (tenant_id, document_id, chunk_index, content)
                    VALUES (%s, %s, %s, %s)
                    RETURNING id
                    """,
                    (self.tenant_id, doc_id, p_idx, p_text),
                ).fetchone()
                p_id = p_row[0]

                for c_text, vec in child_payloads:
                    conn.execute(
                        """
                        INSERT INTO child_chunks (tenant_id, parent_id, content, embedding)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (self.tenant_id, p_id, c_text, vec),
                    )

            if replaced:
                with committing_under_holds(self, claim_id, f"replacing {filename!r}", conn):
                    conn.commit()
            else:
                conn.commit()
        except Exception as e:
            conn.rollback()
            discard_staged(self, storage_key, "staged-source")
            raise e
        finally:
            conn.close()

        # Now that the new version is durably committed, delete the replaced
        # row's blob. A failure here must not fail the upload -- the new
        # document is already indexed and searchable. Only app-written
        # `versions/` blobs are removed here; legacy plain files are left to
        # scripts/collect_source_garbage.py.
        if replaced_storage_key and replaced_storage_key.startswith("versions/"):
            discard_staged(self, replaced_storage_key, "replaced-version")

        return doc_id, len(parent_chunks)

    def embedding_model_counts(self):
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT embedding_model, count(*) FROM documents WHERE tenant_id = %s GROUP BY embedding_model",
                (self.tenant_id,)).fetchall()
        finally:
            conn.close()
        return {row[0]: row[1] for row in rows}

    def documents_embedded_by_other_than(self, model_id, *, include_unrecorded=False):
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT id FROM documents
                WHERE tenant_id = %s
                  AND ((embedding_model IS NOT NULL AND embedding_model <> %s) OR (%s AND embedding_model IS NULL))
                ORDER BY id
                """,
                (self.tenant_id, model_id, bool(include_unrecorded))).fetchall()
        finally:
            conn.close()
        return [row[0] for row in rows]

    def reembed_document(self, document_id, embedding_engine) -> bool:
        from backend.rag_engine import engine_model_id

        conn = self._connect()
        try:
            chunks = conn.execute(
                """
                SELECT c.id, c.content FROM child_chunks c
                JOIN parent_chunks p ON c.parent_id = p.id
                WHERE c.tenant_id = %s AND p.document_id = %s ORDER BY c.id
                """,
                (self.tenant_id, document_id)).fetchall()
            exists = conn.execute("SELECT 1 FROM documents WHERE tenant_id = %s AND id = %s",
                                  (self.tenant_id, document_id)).fetchone()
            conn.commit()
        finally:
            conn.close()
        if not exists:
            return False
        # Embedding runs with no connection open, as in add_document.
        vectors = [np.asarray(vector, dtype=np.float32)
                   for vector in (embedding_engine.embed_chunks([row[1] for row in chunks]) if chunks else [])]
        if len(vectors) != len(chunks):
            raise ValueError("the embedding engine returned a different number of vectors than chunks")
        for vector in vectors:
            if vector.shape[0] != self.embedding_dimensions:
                raise ValueError(
                    f"embedding dimension {vector.shape[0]} does not match configured {self.embedding_dimensions}: "
                    "a model of another dimension needs a new vector column and every document re-indexed")
        conn = self._connect()
        try:
            # The document may have been replaced or deleted while its text was being embedded:
            # every row must still be there, or nothing is written.
            unchanged = conn.execute(
                "UPDATE documents SET embedding_model = %s WHERE tenant_id = %s AND id = %s",
                (engine_model_id(embedding_engine), self.tenant_id, document_id)).rowcount == 1
            for (chunk_id, content), vector in zip(chunks, vectors, strict=True):
                if not unchanged:
                    break
                unchanged = conn.execute(
                    "UPDATE child_chunks SET embedding = %s WHERE tenant_id = %s AND id = %s AND content = %s",
                    (vector, self.tenant_id, chunk_id, content)).rowcount == 1
            if unchanged:
                unchanged = conn.execute(
                    """
                    SELECT count(*) FROM child_chunks c JOIN parent_chunks p ON c.parent_id = p.id
                    WHERE c.tenant_id = %s AND p.document_id = %s
                    """,
                    (self.tenant_id, document_id)).fetchone()[0] == len(chunks)
            if not unchanged:
                conn.rollback()
                return False
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return True

    def stamp_embedding_model(self, model_id, *, recorded_as=None) -> int:
        conn = self._connect()
        try:
            count = conn.execute(
                "UPDATE documents SET embedding_model = %s "
                "WHERE tenant_id = %s AND embedding_model IS NOT DISTINCT FROM %s",
                (model_id, self.tenant_id, recorded_as)).rowcount
            conn.commit()
        finally:
            conn.close()
        return count

    def delete_document(self, filename, claim_id=None, only_key=None) -> bool:
        """Removes the document in the given scope (claim_id, filename) within
        this tenant, and (cascade) its chunks/embeddings/FTS rows. False if no
        such document exists. The physical file is removed only after the
        delete commits.

        With `only_key`, deletes only the version stored under that key (as
        `get_blob_key` gives it) and returns False for any other. Raises
        SourceCleanupError when the row is deleted and its source is not."""
        from backend.rag_engine import _blob_key, safe_filename

        filename = safe_filename(filename)
        conn = self._connect()
        try:
            # The source to remove is the one the deleted row names: a key looked up before the
            # delete may belong to a version an upload has since replaced.
            deleted = conn.execute(
                """
                DELETE FROM documents
                WHERE tenant_id = %s AND filename = %s AND claim_id IS NOT DISTINCT FROM %s
                RETURNING storage_key
                """,
                (self.tenant_id, filename, claim_id),
            ).fetchone()
            storage_key = deleted[0] if deleted else None
            if deleted is None or (only_key is not None and (storage_key or _blob_key(claim_id, filename)) != only_key):
                conn.rollback()
                return False
            # As the download path reads it: without a blob store a legacy row (no storage key) is
            # the plain storage_dir/<filename>, which another scope's legacy row may still use.
            if storage_key is None and self.blob_store is not None:
                storage_key = _blob_key(claim_id, filename)
            elif storage_key is None:
                # Two deletes at once would each still see the other's row and both leave the file.
                conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (json.dumps(["legacy-source", self.tenant_id, filename]),),
                )
                if conn.execute(
                    "SELECT 1 FROM documents WHERE tenant_id = %s AND filename = %s AND storage_key IS NULL LIMIT 1",
                    (self.tenant_id, filename),
                ).fetchone() is None:
                    storage_key = filename
            # Last, because both the delete and the lock above can wait. Raises; the delete rolls back.
            with committing_under_holds(self, claim_id, "delete", conn):
                conn.commit()
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

        if storage_key is None:
            return True
        from backend.source_storage import SourceCleanupError, source_store
        try:
            source_store(self).delete(storage_key)
        except Exception as exc:
            raise SourceCleanupError(f"the document is deleted but its source could not be removed "
                                     f"({type(exc).__name__})") from exc
        return True

    def get_all_documents(self):
        """Global (claim_id IS NULL) documents in this tenant, newest first."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT filename, file_type, file_size, uploaded_at, effective_from, effective_to, superseded_by
                FROM documents
                WHERE tenant_id = %s AND claim_id IS NULL
                ORDER BY uploaded_at DESC
                """,
                (self.tenant_id,),
            ).fetchall()
        finally:
            conn.close()
        from backend.rag_engine import document_row

        return [document_row(*r) for r in rows]

    def claim_document_summary(self):
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT claim_id, COUNT(*), MAX(uploaded_at)
                FROM documents
                WHERE tenant_id = %s AND claim_id IS NOT NULL
                GROUP BY claim_id ORDER BY claim_id
                """,
                (self.tenant_id,),
            ).fetchall()
        finally:
            conn.close()
        return [{"claim_id": r[0], "documents": r[1], "newest_uploaded_at": r[2]} for r in rows]

    def get_claim_documents(self, claim_id):
        """Documents attached to one claim in this tenant, newest first."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT filename, file_type, file_size, uploaded_at, effective_from, effective_to, superseded_by
                FROM documents
                WHERE tenant_id = %s AND claim_id = %s
                ORDER BY uploaded_at DESC
                """,
                (self.tenant_id, claim_id),
            ).fetchall()
        finally:
            conn.close()
        from backend.rag_engine import document_row

        return [document_row(*r) for r in rows]

    def claim_blob_keys(self, claim_id) -> dict:
        from backend.rag_engine import _blob_key

        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT filename, storage_key FROM documents WHERE tenant_id = %s AND claim_id = %s "
                "ORDER BY uploaded_at DESC", (self.tenant_id, claim_id)).fetchall()
        finally:
            conn.close()
        return {filename: key or _blob_key(claim_id, filename) for filename, key in rows}

    def get_claim_chunks(self, claim_id, as_of=None):
        """Every parent chunk of this tenant's claim-scoped documents in force on `as_of`
        (today by default), unranked (score=1.0 sentinel) -- the guaranteed claim-dossier
        context fix."""
        from backend.rag_engine import clean_iso_date, today_iso

        as_of = clean_iso_date(as_of, "as_of") or today_iso()
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT p.content, d.filename, d.file_type, p.id, d.id, d.document_version
                FROM parent_chunks p
                JOIN documents d ON p.document_id = d.id
                WHERE d.tenant_id = %s AND d.claim_id = %s
                  AND (d.effective_from IS NULL OR d.effective_from <= %s::date)
                  AND (d.effective_to IS NULL OR d.effective_to > %s::date)
                ORDER BY d.filename, p.chunk_index
                """,
                (self.tenant_id, claim_id, as_of, as_of),
            ).fetchall()
        finally:
            conn.close()
        return [
            {"content": c, "filename": f, "file_type": t, "score": 1.0,
             "id": pid, "document_id": str(did), "document_version": version or "legacy-unversioned",
             "claim_id": claim_id}
            for c, f, t, pid, did, version in rows
        ]

    def get_document_content(self, filename, claim_id=None) -> str:
        """Reconstructs a document's full text by joining its parent chunks in order."""
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT p.content
                FROM parent_chunks p
                JOIN documents d ON p.document_id = d.id
                WHERE d.tenant_id = %s AND d.filename = %s AND d.claim_id IS NOT DISTINCT FROM %s
                ORDER BY p.chunk_index ASC
                """,
                (self.tenant_id, filename, claim_id),
            ).fetchall()
        finally:
            conn.close()
        from backend.rag_engine import join_overlapping_chunks

        return join_overlapping_chunks(r[0] for r in rows)

    def get_document_metadata(self, filename, claim_id=None):
        from backend.rag_engine import safe_filename
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, claim_id, filename, storage_key, document_version FROM documents WHERE tenant_id = %s AND filename = %s AND claim_id IS NOT DISTINCT FROM %s",
                (self.tenant_id, safe_filename(filename), claim_id),
            ).fetchone()
            return {"document_id": str(row[0]), "claim_id": row[1], "filename": row[2], "storage_key": row[3], "document_version": row[4] or "legacy-unversioned"} if row else None
        finally:
            conn.close()

    def get_blob_key(self, filename, claim_id=None):
        from backend.rag_engine import _blob_key
        metadata = self.get_document_metadata(filename, claim_id)
        if metadata is None:
            return None
        return metadata["storage_key"] or _blob_key(metadata["claim_id"], filename)


    def set_document_currency(self, filename, claim_id=None, *, effective_from=None, effective_to=None,
                              superseded_by=None):
        from backend.rag_engine import document_row, safe_filename

        conn = self._connect()
        try:
            row = conn.execute(
                """
                UPDATE documents SET effective_from = %s::date, effective_to = %s::date, superseded_by = %s
                WHERE tenant_id = %s AND filename = %s AND claim_id IS NOT DISTINCT FROM %s
                RETURNING filename, file_type, file_size, uploaded_at, effective_from, effective_to, superseded_by
                """,
                (effective_from, effective_to, superseded_by, self.tenant_id, safe_filename(filename), claim_id),
            ).fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return document_row(*row) if row else None

    def _claim_ranked(self, conn, query, claim_id, as_of) -> List[dict]:
        """The active claim's parents, best vector score first, capped at
        CLAIM_RERANK_CANDIDATES. Same shape as the vector leg's items."""
        from backend.rag_engine import CLAIM_RERANK_CANDIDATES

        try:
            with conn.transaction():
                rows = conn.execute(
                    """
                    SELECT p.id, p.content, d.filename, d.file_type, d.id, d.document_version, d.claim_id,
                           max(1.0 - (c.embedding <=> %(q)s)) AS sim
                    FROM child_chunks c
                    JOIN parent_chunks p ON c.parent_id = p.id
                    JOIN documents d ON p.document_id = d.id
                    WHERE c.tenant_id = %(t)s AND d.claim_id = %(c)s
                      AND (d.effective_from IS NULL OR d.effective_from <= %(asof)s::date)
                      AND (d.effective_to IS NULL OR d.effective_to > %(asof)s::date)
                    GROUP BY p.id, d.id
                    ORDER BY sim DESC
                    LIMIT %(lim)s
                    """,
                    {"q": query, "t": self.tenant_id, "c": claim_id, "lim": CLAIM_RERANK_CANDIDATES, "asof": as_of},
                ).fetchall()
        except Exception as exc:
            logger.warning("Claim candidate query failed, reranking the fused pool only: %s", type(exc).__name__)
            return []
        return [
            {"id": r[0], "content": r[1], "filename": r[2], "file_type": r[3], "score": float(r[7]),
             "document_id": str(r[4]), "document_version": r[5] or "legacy-unversioned", "claim_id": r[6]}
            for r in rows
        ]

    def _vector_leg_exact(self, conn, query, claim_id, pool, as_of):
        """Top `pool` parents by their best child cosine, from a scan of every
        child chunk the tenant (and claim scope) can see."""
        return conn.execute(
            """
            SELECT c.parent_id, max(1.0 - (c.embedding <=> %(q)s)) AS sim
            FROM child_chunks c
            JOIN parent_chunks p ON c.parent_id = p.id
            JOIN documents d ON p.document_id = d.id
            WHERE c.tenant_id = %(t)s
              AND (d.claim_id IS NULL OR d.claim_id = %(c)s)
              AND (d.effective_from IS NULL OR d.effective_from <= %(asof)s::date)
              AND (d.effective_to IS NULL OR d.effective_to > %(asof)s::date)
            GROUP BY c.parent_id
            ORDER BY sim DESC
            LIMIT %(lim)s
            """,
            {"q": query, "t": self.tenant_id, "c": claim_id, "lim": pool, "asof": as_of},
        ).fetchall()

    def _pgvector_at_least(self, conn, minimum: tuple) -> bool:
        """True when the installed pgvector extension is `minimum` or newer.
        Read once per store; an unreadable version counts as too old."""
        if self._pgvector_version is None:
            try:
                row = conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()
                self._pgvector_version = tuple(int(part) for part in row[0].split(".")[:3])
            except Exception:
                self._pgvector_version = (0, 0, 0)
        return self._pgvector_version >= minimum

    def _vector_leg_hnsw(self, conn, query, claim_id, pool, as_of):
        """Top `pool` parents from the `knn_lim` nearest child chunks, read
        through the HNSW index. Returns None when the index scan came back
        short, and the caller then runs the exact scan.

        The index knows nothing about tenant or claim: Postgres filters its
        output afterwards. Settings local to this transaction keep that from
        starving the result:

        * `hnsw.ef_search` is the most rows one index scan can return (40 by
          default, 1000 at most). Left alone, `LIMIT 100` got 40 rows at best,
          and on a table shared by eight tenants about five. It is set to the
          LIMIT. (Four times the LIMIT was tried on 2026-12-04 and withdrawn:
          in relaxed order it did not change what the index returned, and it
          made the planner leave the index for a small tenant. See
          docs/governance/document-currency.md.)
        * pgvector 0.8.0+: `hnsw.iterative_scan = relaxed_order` keeps scanning
          until the LIMIT is met after filtering (up to
          `hnsw.max_scan_tuples`). Relaxed, not strict: strict order throws
          away a closer row found on a later pass, which costs recall
          (measured on one index with 30% of documents retired: 0.90 strict,
          0.93 relaxed), and the outer query sorts by similarity anyway. The
          CTE is MATERIALIZED so that outer sort is the one that decides the
          order.
        * Older pgvector has no iterative scan. When a scan comes back short
          there, it is repeated once at the maximum `ef_search`, and the store
          then stays on the maximum (a shared table will be short every time).

        What survives the filter is still the tenant's nearest rows in order,
        only fewer of them, so "fewer than `knn_lim` rows" is a reliable sign
        that the scan was cut short (or that the tenant simply has fewer
        chunks than that, where an exact scan is cheap anyway)."""
        knn_lim, ef_search, iterative = self._hnsw_settings(conn, pool)
        rows = self._hnsw_scan(conn, query, claim_id, pool, knn_lim, ef_search, iterative, as_of)
        if rows is None and not iterative and ef_search < _HNSW_MAX_EF_SEARCH:
            self._hnsw_wide_scan = True
            logger.warning(
                "POSTGRES_VECTOR_SEARCH_MODE=hnsw on pgvector older than 0.8.0: an index scan came back "
                "short after tenant filtering and there are no iterative scans, so this store now scans "
                "at the widest setting and uses the exact scan when that is still short. Upgrade pgvector "
                "when more than a few tenants share the table."
            )
            rows = self._hnsw_scan(conn, query, claim_id, pool, knn_lim, _HNSW_MAX_EF_SEARCH, iterative, as_of)
        if rows is None:
            self.hnsw_exact_fallbacks += 1
        return rows

    def _hnsw_settings(self, conn, pool):
        """`(knn_lim, ef_search, iterative)` for one HNSW read of `pool` parents."""
        knn_lim = max(pool * 4, self.hnsw_candidates)
        iterative = self._pgvector_at_least(conn, (0, 8, 0))
        ef_search = _HNSW_MAX_EF_SEARCH if self._hnsw_wide_scan else min(_HNSW_MAX_EF_SEARCH, knn_lim)
        if self.hnsw_ef_search and not self._hnsw_wide_scan:  # measurement override (scripts/measure_hnsw_recall.py)
            ef_search = max(1, min(_HNSW_MAX_EF_SEARCH, int(self.hnsw_ef_search)))
        return knn_lim, ef_search, iterative

    def _hnsw_session(self, conn, ef_search, iterative):
        conn.execute("SELECT set_config('hnsw.ef_search', %s, true)", (str(ef_search),))
        if iterative:
            conn.execute("SELECT set_config('hnsw.iterative_scan', %s, true)", (self.hnsw_iterative_scan,))

    def explain_hnsw_scan(self, query_embedding, claim_id=None, pool=50, as_of=None) -> dict:
        """The plan Postgres chooses for the HNSW read, with the settings a search would use.

        For `scripts/measure_hnsw_recall.py`: a recall figure says nothing about the index if
        the planner answered with a sequential scan and a sort. Returns the index names the
        plan reads `child_chunks` through and whether one of them is an HNSW index. Nothing
        is executed (plain EXPLAIN)."""
        from backend.rag_engine import clean_iso_date, today_iso

        as_of = clean_iso_date(as_of, "as_of") or today_iso()
        query = np.asarray(query_embedding, dtype=np.float32)
        conn = self._connect()
        try:
            with conn.transaction():
                knn_lim, ef_search, iterative = self._hnsw_settings(conn, pool)
                self._hnsw_session(conn, ef_search, iterative)
                plan = conn.execute(
                    "EXPLAIN (FORMAT JSON) " + _HNSW_SCAN_SQL,
                    {"q": query, "t": self.tenant_id, "c": claim_id, "knn_lim": knn_lim, "lim": pool, "asof": as_of},
                ).fetchone()[0]
                hnsw_indexes = {row[0] for row in conn.execute(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
                    "AND tablename = 'child_chunks' AND indexdef ILIKE '%USING hnsw%'").fetchall()}
        finally:
            conn.close()
        if isinstance(plan, str):
            plan = json.loads(plan)
        nodes, stack = [], [plan[0]["Plan"]]
        while stack:
            node = stack.pop()
            nodes.append(node)
            stack.extend(node.get("Plans", []))
        child_reads = [n for n in nodes if n.get("Relation Name") == "child_chunks"]
        indexes = sorted({n["Index Name"] for n in child_reads if n.get("Index Name")})
        return {
            "child_chunks_node_types": sorted({n.get("Node Type", "") for n in child_reads}),
            "child_chunks_indexes": indexes,
            "uses_hnsw_index": any(name in hnsw_indexes for name in indexes),
            "ef_search": ef_search,
            "iterative_scan": self.hnsw_iterative_scan if iterative else None,
            "knn_lim": knn_lim,
        }

    def _hnsw_scan(self, conn, query, claim_id, pool, knn_lim, ef_search, iterative, as_of):
        """One HNSW-ordered read. Returns None when fewer than `knn_lim` child
        rows came back."""
        self._hnsw_session(conn, ef_search, iterative)
        rows = conn.execute(
            _HNSW_SCAN_SQL,
            {"q": query, "t": self.tenant_id, "c": claim_id, "knn_lim": knn_lim, "lim": pool, "asof": as_of},
        ).fetchall()
        scanned = rows[0][2] if rows else 0
        if scanned < knn_lim:
            return None
        return [(row[0], row[1]) for row in rows]

    @timed("retrieval")
    def search_similarity(self, query_embedding, query_text, claim_id=None, reranking_engine=None, top_k=15, use_fts=True, candidate_pool=50, as_of=None):
        """Hybrid retrieval with RRF and optional cross-encoder rerank, scoped by
        tenant and (optionally) claim. Result shape identical to SQLiteVectorStore.
        use_fts=False returns a pure vector-only baseline (the eval harness's
        `naive` mode).

        Documents not in force on `as_of` (a YYYY-MM-DD date, today by default) are
        left out of every leg, so a retired or not-yet-effective document can never
        be a source."""
        from backend.rag_engine import clean_iso_date, today_iso

        as_of = clean_iso_date(as_of, "as_of") or today_iso()
        conn = self._connect()
        try:
            query = np.asarray(query_embedding, dtype=np.float32)
            pool = candidate_pool

            # --- 1. Vector leg: max child cosine per parent (exact, matching
            # the SQLite brute-force behavior) ------------------------------ #
            vector_ranked: List[dict] = []
            try:
                # Each leg runs in its own savepoint: a failure here must not
                # abort the outer transaction and take the keyword leg down
                # with it (a plain aborted-transaction error would otherwise
                # make every subsequent statement on `conn` fail too).
                with conn.transaction():
                    top = None
                    if self.vector_search_mode == "hnsw":
                        top = self._vector_leg_hnsw(conn, query, claim_id, pool, as_of)
                    if top is None:
                        top = self._vector_leg_exact(conn, query, claim_id, pool, as_of)
                    if top:
                        ids = [r[0] for r in top]
                        meta = {
                            r[0]: (r[1], r[2], r[3], r[4], r[5], r[6])
                            for r in conn.execute(
                                """
                                SELECT p.id, p.content, d.filename, d.file_type, d.id, d.document_version, d.claim_id
                                FROM parent_chunks p
                                JOIN documents d ON p.document_id = d.id
                                WHERE p.tenant_id = %s AND p.id = ANY(%s)
                                """,
                                (self.tenant_id, ids),
                            ).fetchall()
                        }
                        vector_ranked = [
                            {"id": pid, "content": meta[pid][0], "filename": meta[pid][1],
                             "file_type": meta[pid][2], "score": float(sim),
                             "document_id": str(meta[pid][3]), "document_version": meta[pid][4] or "legacy-unversioned",
                             "claim_id": meta[pid][5]}
                            for pid, sim in top
                            if pid in meta
                        ]
            except Exception as exc:
                # Degrade gracefully to the keyword leg only (mirrors SQLite's
                # `except sqlite3.OperationalError: pass` behavior).
                logger.warning("Vector search leg failed, falling back to keyword-only: %s", type(exc).__name__)
                vector_ranked = []

            # --- 2. Keyword leg: Postgres FTS, quoted OR'ed terms + ts_rank. #
            # Same terms as the SQLite leg; websearch_to_tsquery reads a bare
            # `or` between quoted terms as OR (see fts_match_query).
            from backend.rag_engine import fts_match_query

            clean_query = fts_match_query(query_text, joiner=" or ")
            fts_ranked: List[dict] = []
            if use_fts and clean_query:
                try:
                    with conn.transaction():
                        fts_rows = conn.execute(
                            """
                            SELECT p.id, p.content, d.filename, d.file_type, d.id, d.document_version, d.claim_id
                            FROM parent_chunks p
                            JOIN documents d ON p.document_id = d.id
                            WHERE p.tenant_id = %(t)s
                              AND (d.claim_id IS NULL OR d.claim_id = %(c)s)
                              AND (d.effective_from IS NULL OR d.effective_from <= %(asof)s::date)
                              AND (d.effective_to IS NULL OR d.effective_to > %(asof)s::date)
                              AND p.content_tsv @@ websearch_to_tsquery('english', %(q)s)
                            -- Normalization 1 (rank / (1 + log(length))) mirrors bm25's
                            -- length term; ts_rank has no IDF, the remaining gap to SQLite.
                            ORDER BY ts_rank(p.content_tsv, websearch_to_tsquery('english', %(q)s), 1) DESC
                            LIMIT 40
                            """,
                            {"t": self.tenant_id, "c": claim_id, "q": clean_query, "asof": as_of},
                        ).fetchall()
                        fts_ranked = [
                            {"id": r[0], "content": r[1], "filename": r[2], "file_type": r[3], "score": 0.0,
                             "document_id": str(r[4]), "document_version": r[5] or "legacy-unversioned",
                             "claim_id": r[6]}
                            for r in fts_rows
                        ]
                except Exception as exc:
                    logger.warning("Keyword search leg failed, falling back to vector-only: %s", type(exc).__name__)

            # --- 3. RRF fusion (k=60) -------------------------------------- #
            k_const = 60
            rrf_scores: dict = {}
            parent_info: dict = {}
            for ranked in (vector_ranked, fts_ranked):
                for rank, item in enumerate(ranked):
                    p_id = item["id"]
                    rrf_scores[p_id] = rrf_scores.get(p_id, 0.0) + (1.0 / (k_const + rank + 1))
                    parent_info[p_id] = item

            fused = []
            for p_id, score in rrf_scores.items():
                meta = parent_info[p_id]
                fused.append(
                    {**meta, "id": p_id, "content": meta["content"], "filename": meta["filename"],
                     "file_type": meta["file_type"], "score": score}
                )
            fused.sort(key=lambda x: x["score"], reverse=True)
            candidates = fused[:candidate_pool]

            # The vector leg is LIMITed to the pool, so fetch the active claim's
            # own best parents separately for the rerank (see add_claim_candidates).
            if reranking_engine and use_fts and claim_id is not None:
                from backend.rag_engine import add_claim_candidates

                candidates = add_claim_candidates(candidates, self._claim_ranked(conn, query, claim_id, as_of))
        finally:
            conn.close()

        from backend.rag_engine import pin_named_documents

        # --- 4. Cross-encoder rerank (same protocol as SQLite) ------------- #
        if reranking_engine and candidates:
            with stage("rerank"):
                reranked = reranking_engine.rerank(query_text, candidates, top_k=len(candidates))
            for item in reranked:
                item["score"] = item["rerank_score"]
            if not use_fts:
                return reranked[:top_k]
            return pin_named_documents(query_text, reranked, top_k)

        if not use_fts:
            return candidates[:top_k]
        return pin_named_documents(query_text, candidates, top_k)
