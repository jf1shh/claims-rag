"""Phase 1 Postgres + pgvector backend tests.

Gated on a real database: they skip unless POSTGRES_DSN points at a reachable
Postgres with the `vector` extension. CI runs them against a `pgvector`
service container (wiring in .github/workflows/tests.yml). They self-provision
the schema via `alembic upgrade head`, so the migration itself is exercised as
part of the suite.

Tenants are randomized per test for isolation; each test cleans up its own rows.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sys
import uuid
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

POSTGRES_DSN = os.environ.get("POSTGRES_DSN")
needs_postgres = pytest.mark.skipif(
    not POSTGRES_DSN,
    reason="POSTGRES_DSN not set; set it to a reachable Postgres + pgvector to run the PG backend tests",
)


def _hash_embed(text: str):
    """Deterministic 384-dim unit vector from an md5 of the text (torch-free),
    so identical passages embed identically and ranking is reproducible."""
    digest = hashlib.md5(text.encode("utf-8")).digest()
    vec = np.frombuffer(digest * 48, dtype=np.uint8)[:384].astype(np.float32) / 255.0
    vec += np.arange(384, dtype=np.float32) / 10000.0  # de-correlate identical bytes
    return vec / np.linalg.norm(vec)


class _FakeEmbedder:
    def embed_chunks(self, chunks):
        return [_hash_embed(c) for c in chunks]

    def embed_query(self, query):
        return _hash_embed(query)


def _connect(dsn):
    import psycopg

    return psycopg.connect(dsn, autocommit=False)


def _schema_ready(dsn) -> bool:
    try:
        import psycopg

        with psycopg.connect(dsn, autocommit=True) as c:
            cur = c.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            return cur.fetchone() is not None
    except Exception:
        return False


def _provision_schema(dsn: str) -> None:
    """Runs `alembic upgrade head` against the DSN so the migration is itself
    exercised every time this suite runs. The migration creates the `vector`
    extension (if absent) plus all tables/indexes, so this both provisions the
    schema and installs the extension a fresh DB needs."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    old = os.environ.get("POSTGRES_DSN")
    os.environ["POSTGRES_DSN"] = dsn
    try:
        command.upgrade(cfg, "head")
    finally:
        if old is None:
            os.environ.pop("POSTGRES_DSN", None)
        else:
            os.environ["POSTGRES_DSN"] = old


if POSTGRES_DSN:
    # A reachable DSN with no `vector` extension means a brand-new database that
    # has not been migrated yet (e.g. a fresh CI service container). Instead of
    # skipping, prove the extension is genuinely unavailable by running the
    # migration once -- it creates the extension + schema. Tests then skip only
    # for a truly unreachable/misconfigured DSN.
    if not _schema_ready(POSTGRES_DSN):
        try:
            _provision_schema(POSTGRES_DSN)
        except Exception:
            needs_postgres = pytest.mark.skipif(
                True, reason=f"could not provision schema/vector extension at {POSTGRES_DSN}"
            )
    if not _schema_ready(POSTGRES_DSN):
        needs_postgres = pytest.mark.skipif(
            True, reason=f"vector extension still missing after provisioning at {POSTGRES_DSN}"
        )


@pytest.fixture(scope="module")
def provisioned_db():
    _provision_schema(POSTGRES_DSN)
    return POSTGRES_DSN


@pytest.fixture()
def store(provisioned_db, tmp_path):
    """A PostgresVectorStore on a fresh per-test tenant."""
    import uuid

    from backend.rag_engine import SQLiteVectorStore  # noqa: F401  (ensures package imports)
    from backend.postgres_store import PostgresVectorStore

    tenant = f"test-{uuid.uuid4().hex[:8]}"
    s = PostgresVectorStore(
        dsn=provisioned_db,
        tenant_id=tenant,
        storage_dir=str(tmp_path / "docs"),
        embedding_dimensions=384,
    )
    yield s
    s.close()
    # cleanup this tenant's rows (cascade removes chunks)
    conn = _connect(provisioned_db)
    try:
        conn.execute("DELETE FROM documents WHERE tenant_id = %s", (tenant,))
        conn.commit()
    finally:
        conn.close()


def _add_global(store, filename, text, claim_id=None):
    """Indexes a synthetic document and returns (doc_id, parent_count)."""
    return store.add_document(
        filename,
        "txt",
        len(text),
        text,
        _FakeEmbedder(),
        claim_id=claim_id,
    )


# --------------------------------------------------------------------------- #
# Blob-store wiring (Phase 2) -- source bytes route to the S3 adapter
# --------------------------------------------------------------------------- #

@needs_postgres
def test_blob_store_wiring_routes_bytes_to_object_store(provisioned_db, tmp_path):
    """With a blob_store attached, add/delete must put/delete the source object
    instead of writing to storage_dir (parity with SQLiteVectorStore)."""
    import uuid

    import boto3
    from moto import mock_aws

    from backend.blob_store import S3DocumentBlobStore
    from backend.postgres_store import PostgresVectorStore

    tenant = f"test-{uuid.uuid4().hex[:8]}"
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="test-bucket")
        blob = S3DocumentBlobStore(bucket="test-bucket", tenant_id=tenant)
        s = PostgresVectorStore(
            dsn=provisioned_db,
            tenant_id=tenant,
            storage_dir=str(tmp_path / "docs"),
            embedding_dimensions=384,
            blob_store=blob,
        )
        try:
            text = "Nevada mechanical labor cap is 110 dollars per hour."
            s.add_document("labor.txt", "txt", len(text), text, _FakeEmbedder(), claim_id="claim-1")
            body = client.get_object(Bucket="test-bucket", Key=f"{tenant}/" + s.get_blob_key("labor.txt", "claim-1"))["Body"].read()
            assert body.decode() == text
            assert not (tmp_path / "docs" / "labor.txt").exists()
            assert s.get_blob_key("labor.txt", "claim-1").startswith("versions/")
            s.delete_document("labor.txt", "claim-1")
            keys = [o["Key"] for o in client.list_objects_v2(Bucket="test-bucket").get("Contents", [])]
            assert f"{tenant}/claim-1/labor.txt" not in keys
        finally:
            s.close()
            conn = _connect(provisioned_db)
            try:
                conn.execute("DELETE FROM documents WHERE tenant_id = %s", (tenant,))
                conn.commit()
            finally:
                conn.close()


@needs_postgres
def test_reupload_same_scope_deletes_replaced_blob(provisioned_db, tmp_path):
    """M12a: re-uploading (claim_id, filename) must delete the replaced row's
    blob after the commit, not leave it orphaned."""
    import uuid

    import boto3
    from moto import mock_aws

    from backend.blob_store import S3DocumentBlobStore
    from backend.postgres_store import PostgresVectorStore

    tenant = f"test-{uuid.uuid4().hex[:8]}"
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="test-bucket")
        blob = S3DocumentBlobStore(bucket="test-bucket", tenant_id=tenant)
        s = PostgresVectorStore(
            dsn=provisioned_db,
            tenant_id=tenant,
            storage_dir=str(tmp_path / "docs"),
            embedding_dimensions=384,
            blob_store=blob,
        )
        try:
            s.add_document("labor.txt", "txt", 100, "OLD CONTENT", _FakeEmbedder(), claim_id="claim-1")
            old_key = f"{tenant}/" + s.get_blob_key("labor.txt", "claim-1")
            s.add_document("labor.txt", "txt", 100, "NEW CONTENT", _FakeEmbedder(), claim_id="claim-1")
            new_key = f"{tenant}/" + s.get_blob_key("labor.txt", "claim-1")
            assert new_key != old_key
            keys = {o["Key"] for o in client.list_objects_v2(Bucket="test-bucket").get("Contents", [])}
            assert old_key not in keys
            assert new_key in keys
        finally:
            s.close()
            conn = _connect(provisioned_db)
            try:
                conn.execute("DELETE FROM documents WHERE tenant_id = %s", (tenant,))
                conn.commit()
            finally:
                conn.close()


@needs_postgres
def test_add_document_embeds_before_opening_a_connection(store, monkeypatch):
    """M12a: chunking/embedding must happen before `_connect()`, so a slow
    embed never holds a Postgres connection/row lock."""
    call_order = []
    real_connect = store._connect

    def recording_connect():
        call_order.append("connect")
        return real_connect()

    class _OrderRecordingEmbedder(_FakeEmbedder):
        def embed_chunks(self, chunks):
            call_order.append("embed")
            return super().embed_chunks(chunks)

    monkeypatch.setattr(store, "_connect", recording_connect)
    text = "Nevada mechanical labor cap is 110 dollars per hour."
    store.add_document("labor.txt", "txt", len(text), text, _OrderRecordingEmbedder())
    assert call_order.index("embed") < call_order.index("connect")


@needs_postgres
def test_connect_failure_after_staging_discards_staged_source(store, tmp_path, monkeypatch):
    """M12a: the source is staged before `_connect()`; if the connection fails
    the staged file must be deleted rather than orphaned."""

    def failing_connect():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(store, "_connect", failing_connect)
    text = "Nevada mechanical labor cap is 110 dollars per hour."
    with pytest.raises(RuntimeError, match="database unavailable"):
        store.add_document("labor.txt", "txt", len(text), text, _FakeEmbedder())
    docs = tmp_path / "docs"
    assert not docs.exists() or not [p for p in docs.rglob("*") if p.is_file()]

# --------------------------------------------------------------------------- #
# Basic add / search / chunk / delete
# --------------------------------------------------------------------------- #

@needs_postgres
def test_add_search_and_delete_roundtrip(store):
    text = "Nevada mechanical labor cap is 110 dollars per hour. Sheet metal repair capped at 62 dollars per hour."
    doc_id, parents = _add_global(store, "regional_labor_rates.txt", text)
    assert isinstance(doc_id, int)
    assert parents >= 1

    docs = store.get_all_documents()
    assert len(docs) == 1 and docs[0]["filename"] == "regional_labor_rates.txt"

    # content reconstruction
    assert "110 dollars" in store.get_document_content("regional_labor_rates.txt")

    emb = _hash_embed("neveda mechanical labor cap hourly rate")
    matches = store.search_similarity(emb, "neveda mechanical labor cap hourly rate", top_k=4)
    assert matches, "expected at least one retrieval hit"
    first = matches[0]
    # keep the exact interface shape SQLiteVectorStore returns
    for key in ("id", "content", "filename", "file_type", "score"):
        assert key in first, f"missing result key {key!r}"
    assert first["filename"] == "regional_labor_rates.txt"

    # claim-scoped retrieval is empty for this global-only doc
    assert store.get_claim_chunks("#2026-00001") == []

    assert store.delete_document("regional_labor_rates.txt") is True
    assert store.get_all_documents() == []
    assert store.search_similarity(emb, "neveda mechanical labor cap hourly rate", top_k=4) == []


@needs_postgres
def test_claim_purge_against_postgres_store(store, tmp_path):
    """M12c-E: purge_claim works against PostgresVectorStore, not just the
    SQLite fixture used by tests/test_claim_purge.py."""
    from backend.claim_purge import ClaimPurgeConflict, PurgeResult, purge_claim
    from backend.job_store import SqliteJobStore
    from backend.ingestion import IngestionJob, IngestionStatus
    from datetime import datetime, timezone

    job_store = SqliteJobStore(str(tmp_path / "jobs.db"))
    _add_global(store, "report.pdf", "loss report text", claim_id="claim-1")
    now = datetime.now(timezone.utc)
    job_store.create(
        IngestionJob(
            job_id="job_1", tenant_id=store.tenant_id, document_id="doc_1", claim_id="claim-1",
            filename="report.pdf", checksum="sha256:x", status=IngestionStatus.indexed,
            created_at=now, updated_at=now,
        )
    )

    result = purge_claim(vector_store=store, job_store=job_store, tenant_id=store.tenant_id, claim_id="claim-1")

    assert result == PurgeResult(documents_deleted=1, jobs_deleted=1)
    assert store.get_claim_documents("claim-1") == []

    # Conflict path too: an active job must block the purge.
    job_store.create(
        IngestionJob(
            job_id="job_2", tenant_id=store.tenant_id, document_id="pending_x", claim_id="claim-2",
            filename="in_flight.txt", checksum="sha256:y", status=IngestionStatus.queued,
            created_at=now, updated_at=now,
        )
    )
    _add_global(store, "other.pdf", "other claim text", claim_id="claim-2")
    with pytest.raises(ClaimPurgeConflict):
        purge_claim(vector_store=store, job_store=job_store, tenant_id=store.tenant_id, claim_id="claim-2")
    assert len(store.get_claim_documents("claim-2")) == 1


@needs_postgres
def test_claim_chunks_return_generated_dossier(store):
    _add_global(store, "police_report.txt", "Stationary 8.4 seconds prior to impact, brake pressure 100 percent.",
                claim_id="#2026-99382")
    chunks = store.get_claim_chunks("#2026-99382")
    assert len(chunks) == 1
    assert chunks[0]["score"] == 1.0
    assert "brake pressure" in chunks[0]["content"]
    # a different claim sees nothing
    assert store.get_claim_chunks("#2026-10492") == []


# --------------------------------------------------------------------------- #
# Schema-level scope uniqueness: identity is (tenant_id, claim_id, filename)
# --------------------------------------------------------------------------- #

@needs_postgres
def test_same_filename_coexists_across_claims_and_global(store):
    text_a = "Custom equipment cap 3500 dollars per occurrence."
    text_b = "Custom equipment cap 5000 dollars per occurrence."
    text_global = "Global custom equipment policy text."
    _add_global(store, "report.txt", text_a, claim_id="#2026-30291")
    # The same filename in a different claim is a distinct document, not a conflict.
    _add_global(store, "report.txt", text_b, claim_id="#2026-55912")
    _add_global(store, "report.txt", text_global)

    assert len(store.get_claim_documents("#2026-30291")) == 1
    assert len(store.get_claim_documents("#2026-55912")) == 1
    assert len(store.get_all_documents()) == 1
    assert store.get_document_content("report.txt", "#2026-30291") == text_a
    assert store.get_document_content("report.txt", "#2026-55912") == text_b
    assert store.get_document_content("report.txt", None) == text_global

    # Same-scope overwrite is allowed and replaces only that scope's contents.
    _add_global(store, "report.txt", "Overwritten custom equipment text.", claim_id="#2026-30291")
    assert len(store.get_claim_documents("#2026-30291")) == 1
    assert "Overwritten" in store.get_document_content("report.txt", "#2026-30291")
    assert store.get_document_content("report.txt", "#2026-55912") == text_b

    # Deleting one scope leaves the others intact.
    assert store.delete_document("report.txt", "#2026-30291") is True
    assert store.get_claim_documents("#2026-30291") == []
    assert store.get_document_content("report.txt", "#2026-55912") == text_b
    assert store.get_document_content("report.txt", None) == text_global


@needs_postgres
def test_global_and_claim_scope_uniqueness_enforced_in_schema(store):
    # The unique index prevents two global rows with the same filename.
    _add_global(store, "guide.txt", "Global guideline one.")
    _add_global(store, "guide.txt", "Global guideline two.")  # same scope -> overwrite
    docs = store.get_all_documents()
    assert len(docs) == 1
    assert "two" in store.get_document_content("guide.txt")


# --------------------------------------------------------------------------- #
# Tenant scoping (different tenants are invisible to each other via the store)
# --------------------------------------------------------------------------- #

@needs_postgres
def test_tenant_isolation_between_stores(provisioned_db, tmp_path):
    from backend.postgres_store import PostgresVectorStore

    tenant_a = "test-iso-a-" + os.urandom(3).hex()
    tenant_b = "test-iso-b-" + os.urandom(3).hex()
    a = PostgresVectorStore(dsn=provisioned_db, tenant_id=tenant_a, storage_dir=str(tmp_path / "a"))
    b = PostgresVectorStore(dsn=provisioned_db, tenant_id=tenant_b, storage_dir=str(tmp_path / "b"))
    try:
        _add_global(a, "secret_a.txt", "Tenant A confidential guideline contents.")
        assert a.get_all_documents()[0]["filename"] == "secret_a.txt"
        assert b.get_all_documents() == []
        # searching in B must not surface A's document
        hits = b.search_similarity(_hash_embed("confidential guideline"), "confidential guideline", top_k=4)
        assert not any(m["filename"] == "secret_a.txt" for m in hits)
    finally:
        a.close()
        b.close()
        for t in (tenant_a, tenant_b):
            conn = _connect(provisioned_db)
            try:
                conn.execute("DELETE FROM documents WHERE tenant_id = %s", (t,))
                conn.commit()
            finally:
                conn.close()


@needs_postgres
def test_rls_proven_with_restricted_role(provisioned_db):
    """Row-level security: a non-owner role with the GUC set to tenant A must
    see nothing of tenant B's rows -- even though the rows share a database."""
    conn = _connect(provisioned_db)
    role = "rag_test_reader"
    tenant_a = "test-rls-a"
    tenant_b = "test-rls-b"
    try:
        # seed one row per tenant as the owner (RLS bypassed for the owner)
        conn.autocommit = True
        for t in (tenant_a, tenant_b):
            conn.execute(
                "DELETE FROM documents WHERE tenant_id = %s", (t,)
            )
            conn.execute(
                """
                INSERT INTO documents (tenant_id, filename, file_type, file_size, uploaded_at, claim_id)
                VALUES (%s, %s, 'txt', 12, '2026-01-01 00:00:00', NULL)
                """,
                (t, f"{t}.txt"),
            )
        from psycopg import sql

        # create (idempotently) a restricted reader role and grant SELECT + usage
        if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone() is None:
            conn.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(role)))
        for table in ("documents", "parent_chunks", "child_chunks"):
            conn.execute(
                sql.SQL("GRANT SELECT ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(role)
                )
            )

        # now prove isolation as the restricted role
        conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
        conn.execute("SELECT set_config('app.tenant_id', %s, false)", (tenant_a,))
        n = conn.execute("SELECT count(*) FROM documents WHERE tenant_id = %s", (tenant_a,)).fetchone()[0]
        assert n == 1
        n_b = conn.execute("SELECT count(*) FROM documents WHERE tenant_id = %s", (tenant_b,)).fetchone()[0]
        assert n_b == 0, "tenant B leaked into tenant A under RLS"
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.autocommit = True
        for t in (tenant_a, tenant_b):
            conn.execute("DELETE FROM documents WHERE tenant_id = %s", (t,))
        conn.close()


# --------------------------------------------------------------------------- #
# Failure atomicity & result shape
# --------------------------------------------------------------------------- #

@needs_postgres
def test_embedding_dimension_mismatch_rolls_back(store):
    """A child embedding of the wrong dimension aborts without leaving a partial
    document behind (the insert and its rows must roll back together)."""
    class _WrongDimEmbedder:
        def embed_chunks(self, chunks):
            return [np.ones(3, dtype=np.float32) for _ in chunks]

    with pytest.raises(ValueError):
        store.add_document("bad_dim.txt", "txt", 9, "some content here", _WrongDimEmbedder())
    assert store.get_all_documents() == []
    assert store.get_claim_documents("#2026-00001") == []


@needs_postgres
def test_result_ids_are_parent_ids(store):
    _add_global(store, "glass_endorsement.txt",
                "Zero deductible glass endorsement waives the comprehensive deductible for safety glass.")
    hits = store.search_similarity(
        _hash_embed("glass deductible waiver"),
        "glass deductible waiver",
        top_k=3,
    )
    assert hits
    conn = _connect(POSTGRES_DSN)
    try:
        valid = {r[0] for r in conn.execute("SELECT id FROM parent_chunks WHERE tenant_id = %s", (store.tenant_id,))}
        assert all(m["id"] in valid for m in hits), "search returned non-parent ids"
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Phase 3 async ingestion -- worker against the Postgres data plane
# --------------------------------------------------------------------------- #

@needs_postgres
def test_ingestion_worker_indexes_into_postgres(provisioned_db, tmp_path):
    """The Phase 3 ingestion worker drives PostgresVectorStore end-to-end: blob
    -> parse -> embed -> transactional upsert, with the result searchable via
    pgvector. This is the 'incremental pgvector upsert' leg of milestone 3.1."""
    import uuid

    from backend.blob_store import LocalDocumentBlobStore
    from backend.ingestion_worker import INDEXED, IngestionWorker
    from backend.postgres_store import PostgresVectorStore
    from backend.queue import InProcessQueue

    tenant = f"test-{uuid.uuid4().hex[:8]}"
    blob = LocalDocumentBlobStore(tmp_path / "blobs")
    store = PostgresVectorStore(
        dsn=provisioned_db,
        tenant_id=tenant,
        storage_dir=str(tmp_path / "docs"),
        embedding_dimensions=384,
        blob_store=blob,
    )
    queue = InProcessQueue()
    text = "Nevada mechanical labor cap is 110 dollars per hour."
    blob.put("global/labor.txt", text.encode(), "text/plain")
    queue.enqueue(
        {
            "job_id": "job_1",
            "tenant_id": tenant,
            "filename": "labor.txt",
            "claim_id": None,
            "blob_key": "global/labor.txt",
            "etag": "abc",
        }
    )
    worker = IngestionWorker(
        queue=queue,
        vector_store=store,
        blob_store=blob,
        embedding_engine_factory=_FakeEmbedder,
    )
    try:
        assert worker.process_message(queue.dequeue()) == INDEXED
        docs = store.get_all_documents()
        assert len(docs) == 1 and docs[0]["filename"] == "labor.txt"
        hits = store.search_similarity(_hash_embed("labor rate Nevada"), "labor rate Nevada", top_k=3)
        assert hits and hits[0]["filename"] == "labor.txt"
        assert queue.pending_count == 0
    finally:
        store.close()
        conn = _connect(provisioned_db)
        try:
            conn.execute("DELETE FROM documents WHERE tenant_id = %s", (tenant,))
            conn.commit()
        finally:
            conn.close()


@needs_postgres
def test_ingestion_worker_embed_failure_leaves_no_half_state_in_postgres(provisioned_db, tmp_path):
    """An embedding failure inside the worker retries and never leaves a partial
    document searchable -- the transaction rolls back on the Postgres side too."""
    import uuid

    from backend.blob_store import LocalDocumentBlobStore
    from backend.ingestion_worker import REJECTED, IngestionWorker
    from backend.postgres_store import PostgresVectorStore
    from backend.queue import InProcessQueue

    tenant = f"test-{uuid.uuid4().hex[:8]}"
    blob = LocalDocumentBlobStore(tmp_path / "blobs")
    store = PostgresVectorStore(
        dsn=provisioned_db,
        tenant_id=tenant,
        storage_dir=str(tmp_path / "docs"),
        embedding_dimensions=384,
        blob_store=blob,
    )
    queue = InProcessQueue()
    blob.put("global/labor.txt", b"Nevada labor cap 110 dollars.", "text/plain")
    queue.enqueue(
        {
            "job_id": "job_1",
            "tenant_id": tenant,
            "filename": "labor.txt",
            "claim_id": None,
            "blob_key": "global/labor.txt",
            "etag": "abc",
        }
    )

    class _BrokenEmbedder:
        def embed_chunks(self, chunks):
            raise RuntimeError("embedding engine down")

    worker = IngestionWorker(
        queue=queue,
        vector_store=store,
        blob_store=blob,
        embedding_engine_factory=_BrokenEmbedder,
        max_retries=2,
        backoff_base_seconds=0.0,
    )
    try:
        assert worker.process_message(queue.dequeue()) == REJECTED
        conn = _connect(provisioned_db)
        try:
            n = conn.execute("SELECT count(*) FROM documents WHERE tenant_id = %s", (tenant,)).fetchone()[0]
            assert n == 0, "failed embed left a searchable document row (half-state!)"
        finally:
            conn.close()
    finally:
        store.close()
        conn = _connect(provisioned_db)
        try:
            conn.execute("DELETE FROM documents WHERE tenant_id = %s", (tenant,))
            conn.commit()
        finally:
            conn.close()


# --------------------------------------------------------------------------- #
# Claim rerank candidates (parity with SQLite, tests/test_claim_rerank_candidates.py)
# --------------------------------------------------------------------------- #

_ALONG = np.eye(384, dtype=np.float32)[0]
_ACROSS = np.eye(384, dtype=np.float32)[1]


class _AxisEmbedder:
    """Global docs point along the query; the claim statement is orthogonal,
    so it ranks last on the vector leg and falls outside a small pool."""

    def embed_chunks(self, chunks):
        return [_ACROSS if "deer" in c else _ALONG for c in chunks]

    def embed_query(self, query):
        return _ALONG


class _PreferStatementReranker:
    def __init__(self):
        self.seen = []

    def rerank(self, query, passages, top_k=4):
        self.seen = [p["filename"] for p in passages]
        scored = [dict(p, rerank_score=2.0 if "statement" in p["filename"] else 1.0) for p in passages]
        scored.sort(key=lambda x: x["rerank_score"], reverse=True)
        return scored[:top_k]


@needs_postgres
def test_claim_document_outside_the_pool_still_reaches_the_reranker(store):
    embedder = _AxisEmbedder()
    for name in ("SOP_A.txt", "SOP_B.txt", "SOP_C.txt"):
        text = f"{name} checklist indicators referral"
        store.add_document(name, "txt", len(text), text, embedder)
    for claim, text in (("C1", "a deer ran into the road at 2:40 AM"), ("C2", "a deer on another claim")):
        store.add_document(f"loss_statement_{claim}.txt", "txt", len(text), text, embedder, claim_id=claim)
    query = "Run the SIU indicator checklist and say whether a referral is indicated"
    reranker = _PreferStatementReranker()

    results = store.search_similarity(_ALONG, query, claim_id="C1", reranking_engine=reranker, top_k=2, candidate_pool=2)
    assert results[0]["filename"] == "loss_statement_C1.txt"
    assert "loss_statement_C2.txt" not in reranker.seen

    store.search_similarity(_ALONG, query, claim_id="C1", reranking_engine=reranker, top_k=2, candidate_pool=2, use_fts=False)
    assert "loss_statement_C1.txt" not in reranker.seen


class _GlassAcrossEmbedder:
    """Filler docs point along the query and the glass endorsement is
    orthogonal, so only the keyword leg can bring it into a small pool."""

    def embed_chunks(self, chunks):
        return [_ACROSS if "Windshield" in c else _ALONG for c in chunks]

    def embed_query(self, query):
        return _ALONG


@needs_postgres
def test_keyword_leg_matches_question_missing_some_words(store):
    # Regression (parity with tests/test_rag_engine.py): websearch_to_tsquery
    # ANDed every quoted token, so "cracked" and "what" -- absent from the
    # chunk -- emptied the keyword leg. The OR'ed terms match it.
    embedder = _GlassAcrossEmbedder()
    for i in range(6):
        text = f"Filler note {i} about towing yards and storage invoices."
        store.add_document(f"filler{i}.txt", "txt", len(text), text, embedder)
    glass = "Zero-deductible glass endorsement. Windshield replacement waives the comprehensive deductible."
    store.add_document("glass.txt", "txt", len(glass), glass, embedder)

    q = "What is the deductible for a cracked windshield? Not covered OR near"
    results = store.search_similarity(_ALONG, q, top_k=3, candidate_pool=3)
    assert "glass.txt" in [r["filename"] for r in results]


class _ScriptedCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _ScriptedConn:
    """Records every statement and answers the three the vector leg needs:
    the pgvector version, the HNSW query (`scanned` rows found) and the
    exact query."""

    def __init__(self, pgvector_version="0.8.1", scanned=0):
        self.queries = []
        self._version = pgvector_version
        self._scanned = scanned

    @contextlib.contextmanager
    def transaction(self):
        yield

    def execute(self, sql, params=None):
        self.queries.append((sql, params))
        if "extversion" in sql:
            return _ScriptedCursor([(self._version,)])
        if "WITH nearest AS" in sql and self._scanned:
            return _ScriptedCursor([(101, 0.9, self._scanned), (102, 0.8, self._scanned)])
        return _ScriptedCursor([])

    def close(self):
        pass

    def settings(self):
        """{parameter: value} for every `set_config` call made."""
        found = {}
        for sql, params in self.queries:
            name = re.search(r"set_config\('([^']+)'", sql)
            if name:
                literal = re.search(r"', '([^']+)'", sql)
                found[name.group(1)] = params[0] if params else literal.group(1)
        return found


def _scripted_store(conn, mode, hnsw_candidates=120):
    from backend.postgres_store import PostgresVectorStore

    pg_store = PostgresVectorStore(
        dsn="postgresql://u:p@localhost/db", tenant_id="t1", vector_search_mode=mode, hnsw_candidates=hnsw_candidates,
    )
    pg_store._connect = lambda: conn
    return pg_store


def _search(pg_store, pool=15):
    return pg_store.search_similarity(np.ones(384, dtype=np.float32), "glass deductible", use_fts=False,
                                      candidate_pool=pool)


def test_postgres_vector_search_mode_sql_and_validation():
    from backend.postgres_store import PostgresVectorStore

    with pytest.raises(ValueError, match="vector_search_mode"):
        PostgresVectorStore(dsn="postgresql://u:p@localhost/db", vector_search_mode="bad")
    with pytest.raises(ValueError, match="hnsw_candidates"):
        PostgresVectorStore(dsn="postgresql://u:p@localhost/db", hnsw_candidates=0)

    exact = _ScriptedConn()
    _search(_scripted_store(exact, "exact"))
    assert not [sql for sql, _ in exact.queries if "WITH nearest AS" in sql or "set_config" in sql]

    hnsw = _ScriptedConn(scanned=120)
    _search(_scripted_store(hnsw, "hnsw"))
    (sql, params), = [(sql, params) for sql, params in hnsw.queries if "WITH nearest AS" in sql]
    assert "ORDER BY c.embedding <=> %(q)s" in sql
    assert "WITH nearest AS MATERIALIZED" in sql and "ORDER BY sim DESC" in sql
    assert params["knn_lim"] == 120 and params["lim"] == 15 and params["t"] == "t1"


@pytest.mark.parametrize(("version", "candidates", "expected"), [
    ("0.8.1", 120, "120"),
    ("0.8.1", 250, "250"),
    ("0.8.1", 5000, "1000"),  # 1000 is pgvector's maximum
    ("0.6.0", 120, "120"),
])
def test_given_hnsw_mode_then_the_index_scan_is_widened_to_the_limit(version, candidates, expected):
    """ef_search caps what one index scan returns (40 by default). Left
    alone, LIMIT 100 got at most 40 rows before the tenant filter. Not wider
    than the LIMIT: a wider scan costs more in the planner's estimate, and it
    then leaves the index for a small tenant (measured 2026-12-04)."""
    conn = _ScriptedConn(pgvector_version=version, scanned=candidates)
    _search(_scripted_store(conn, "hnsw", hnsw_candidates=candidates))
    assert conn.settings()["hnsw.ef_search"] == expected


def test_given_old_pgvector_and_a_short_scan_then_it_retries_at_the_widest_setting_and_stays_there():
    """Without iterative scans the only lever is ef_search. A shared table
    is short on every search, so the store does not probe narrow again."""
    conn = _ScriptedConn(pgvector_version="0.6.0", scanned=37)
    pg_store = _scripted_store(conn, "hnsw")
    _search(pg_store)
    widths = [params[0] for sql, params in conn.queries if "hnsw.ef_search" in sql]
    assert widths == ["120", "1000"]
    assert len([sql for sql, _ in conn.queries if "GROUP BY c.parent_id" in sql]) == 1
    assert pg_store.hnsw_exact_fallbacks == 1

    conn.queries.clear()
    _search(pg_store)
    assert [params[0] for sql, params in conn.queries if "hnsw.ef_search" in sql] == ["1000"]

    # With iterative scans a short result is final: no second index scan.
    newer = _ScriptedConn(pgvector_version="0.8.1", scanned=37)
    _search(_scripted_store(newer, "hnsw"))
    assert [params[0] for sql, params in newer.queries if "hnsw.ef_search" in sql] == ["120"]


@pytest.mark.parametrize(("version", "iterative"), [("0.8.0", True), ("0.8.5", True), ("0.7.4", False), ("0.6.0", False)])
def test_given_pgvector_version_then_iterative_scan_is_set_only_where_it_exists(version, iterative):
    """pgvector reserves the `hnsw.` prefix, so setting a parameter an older
    version does not have is an error that would lose the whole vector leg."""
    conn = _ScriptedConn(pgvector_version=version, scanned=120)
    pg_store = _scripted_store(conn, "hnsw")
    _search(pg_store)
    _search(pg_store)
    # relaxed_order: strict order discards a closer row found on a later pass (lower recall),
    # and the query sorts the materialized rows itself.
    assert (conn.settings().get("hnsw.iterative_scan") == "relaxed_order") is iterative
    assert len([sql for sql, _ in conn.queries if "extversion" in sql]) == 1  # read once per store


def test_given_a_short_hnsw_scan_then_the_exact_scan_answers_and_the_fallback_is_counted():
    """Filtering by tenant happens after the index scan, so a scan can return
    fewer rows than asked for. Fewer rows than the LIMIT means "cut short"."""
    short = _ScriptedConn(scanned=37)
    pg_store = _scripted_store(short, "hnsw")
    _search(pg_store)
    statements = [sql for sql, _ in short.queries]
    nearest = next(i for i, sql in enumerate(statements) if "WITH nearest AS" in sql)
    exact = next(i for i, sql in enumerate(statements) if "GROUP BY c.parent_id" in sql)
    assert exact > nearest and pg_store.hnsw_exact_fallbacks == 1

    full = _ScriptedConn(scanned=120)
    pg_store = _scripted_store(full, "hnsw")
    _search(pg_store)
    assert not [sql for sql, _ in full.queries if "GROUP BY c.parent_id" in sql]
    assert pg_store.hnsw_exact_fallbacks == 0


@needs_postgres
def test_given_two_tenants_then_hnsw_mode_returns_what_exact_mode_returns():
    """Runs the HNSW path's settings and query on the real server (the
    installed pgvector decides whether iterative scans are used) and checks
    the answer against the exact scan, with another tenant's rows in the
    same table."""
    from backend.postgres_store import PostgresVectorStore

    suffix = uuid.uuid4().hex[:8]
    embedder = _FakeEmbedder()
    stores = {
        (tenant, mode): PostgresVectorStore(dsn=POSTGRES_DSN, tenant_id=f"hnsw-{tenant}-{suffix}", vector_search_mode=mode,
                                            hnsw_candidates=20)
        for tenant in ("a", "b") for mode in ("exact", "hnsw")
    }
    try:
        for tenant in ("a", "b"):
            for index in range(30):
                text = f"Tenant {tenant} reference note {index} on labor rates and glass endorsements."
                stores[(tenant, "exact")].add_document(f"note{index}.txt", "txt", len(text), text, embedder)
        query = "labor rate for glass work"
        vector = embedder.embed_query(query)
        for tenant in ("a", "b"):
            exact = stores[(tenant, "exact")].search_similarity(vector, query, top_k=5, use_fts=False, candidate_pool=5)
            hnsw = stores[(tenant, "hnsw")].search_similarity(vector, query, top_k=5, use_fts=False, candidate_pool=5)
            assert len(exact) == 5
            assert [row["id"] for row in hnsw] == [row["id"] for row in exact]
            assert all(f"Tenant {tenant} " in row["content"] for row in hnsw)
    finally:
        for (_tenant, mode), pg_store in stores.items():
            if mode == "exact":
                for index in range(30):
                    pg_store.delete_document(f"note{index}.txt")
            pg_store.close()


@needs_postgres
def test_given_hnsw_mode_then_the_plan_of_its_read_can_be_asked_for():
    """`scripts/measure_hnsw_recall.py` asks whether the planner read through the HNSW index:
    a recall figure from a sequential scan and a sort describes nothing about the index.
    Which plan a small test table gets is the planner's business; the report must be
    consistent with it and must not run the query."""
    from backend.postgres_store import PostgresVectorStore

    pg_store = PostgresVectorStore(dsn=POSTGRES_DSN, tenant_id=f"hnsw-plan-{uuid.uuid4().hex[:8]}",
                                   vector_search_mode="hnsw", hnsw_candidates=20)
    try:
        report = pg_store.explain_hnsw_scan(_FakeEmbedder().embed_query("labor rate"), pool=5)
    finally:
        pg_store.close()
    assert report["knn_lim"] == 20 and report["ef_search"] == 20
    assert report["child_chunks_node_types"], "the plan reads child_chunks"
    assert report["uses_hnsw_index"] == ("ix_child_chunks_embedding_hnsw" in report["child_chunks_indexes"])
    assert report["iterative_scan"] in (None, "relaxed_order")
    assert pg_store.hnsw_exact_fallbacks == 0  # nothing was executed


@needs_postgres
def test_claim_document_summary_counts_this_tenants_claims_and_leaves_out_global_documents(store, provisioned_db):
    """The retention run's input: one row per claim, with the newest upload date."""
    from backend.postgres_store import PostgresVectorStore

    embedder = _AxisEmbedder()
    store.add_document("a.txt", "txt", 10, "first document", embedder, claim_id="CLM-1")
    store.add_document("b.txt", "txt", 10, "second document", embedder, claim_id="CLM-1")
    store.add_document("a.txt", "txt", 10, "another claim", embedder, claim_id="CLM-2")
    store.add_document("guideline.txt", "txt", 10, "global guideline", embedder)
    conn = _connect(provisioned_db)
    try:
        conn.execute("UPDATE documents SET uploaded_at = '2020-01-01 00:00:00' WHERE tenant_id = %s AND claim_id = 'CLM-2'",
                     (store.tenant_id,))
        conn.execute("UPDATE documents SET uploaded_at = '2021-06-01 00:00:00' WHERE tenant_id = %s AND filename = 'a.txt' "
                     "AND claim_id = 'CLM-1'", (store.tenant_id,))
        conn.commit()
    finally:
        conn.close()
    other = PostgresVectorStore(dsn=provisioned_db, tenant_id=f"{store.tenant_id}-other",
                                storage_dir=store.storage_dir, embedding_dimensions=384)
    try:
        other.add_document("a.txt", "txt", 10, "other tenant", embedder, claim_id="CLM-9")

        summary = store.claim_document_summary()

        assert [(row["claim_id"], row["documents"]) for row in summary] == [("CLM-1", 2), ("CLM-2", 1)]
        assert summary[1]["newest_uploaded_at"] == "2020-01-01 00:00:00"
        assert summary[0]["newest_uploaded_at"] > "2021-06-01 00:00:00"  # the newer of the two
        assert [row["claim_id"] for row in other.claim_document_summary()] == ["CLM-9"]
    finally:
        other.delete_document("a.txt", "CLM-9")
        other.close()
