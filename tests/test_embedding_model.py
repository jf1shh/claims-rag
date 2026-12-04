"""Which model embedded a document is recorded with it, a deployment configured with another
model refuses to start, and `scripts/reembed_documents.py` brings the vectors to the configured
model. Store tests run against SQLite always and against both Postgres vector modes when
POSTGRES_DSN is set, with the same assertions. No model is loaded: the engines are fakes."""

import hashlib
import importlib.util
import json
import logging
import os
import sqlite3
import uuid
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app_factory import create_app
from backend.audit import JsonlAuditSink
from backend.embedding_model_check import MixedEmbeddingModels, check_at_startup, configured_model_id
from backend.rag_engine import EmbeddingEngine, SQLiteVectorStore, embedding_model_id, engine_model_id
from config import Settings

REPO_ROOT = Path(__file__).resolve().parents[1]
POSTGRES_DSN = os.environ.get("POSTGRES_DSN")
OLD, NEW = "all-MiniLM-L6-v2@" + "a" * 40, "all-MiniLM-L6-v2@" + "b" * 40

GLASS = "Glass endorsement: the windshield deductible is waived for repair."
RENTAL = "Rental reimbursement: thirty dollars a day for at most thirty days."
QUESTION = "What is the windshield deductible under the glass endorsement?"


def _embed(text: str, salt: str, dimensions: int = 384):
    digest = hashlib.md5((salt + text).encode("utf-8")).digest()
    vec = np.frombuffer(digest * (dimensions // 16 + 1), dtype=np.uint8)[:dimensions].astype(np.float32) / 255.0
    vec += np.arange(dimensions, dtype=np.float32) / 10000.0
    return vec / np.linalg.norm(vec)


class _Engine:
    """A stand-in model: the same text embeds differently under a different `model_id`, as it
    would with different weights."""

    def __init__(self, model_id=None, dimensions=384):
        if model_id is not None:
            self.model_id = model_id
        self._salt, self._dimensions = model_id or "", dimensions
        self.calls = 0

    def embed_chunks(self, chunks):
        self.calls += 1
        return [_embed(c, self._salt, self._dimensions) for c in chunks]

    def embed_query(self, query):
        return _embed(query, self._salt, self._dimensions)


def _provision(dsn: str) -> None:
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


@pytest.fixture(scope="module")
def provisioned_dsn():
    _provision(POSTGRES_DSN)
    return POSTGRES_DSN


def _postgres_store(dsn, tmp_path, mode="exact"):
    from backend.postgres_store import PostgresVectorStore

    return PostgresVectorStore(dsn=dsn, tenant_id=f"emb-{uuid.uuid4().hex[:10]}", storage_dir=str(tmp_path / "pgdocs"),
                               embedding_dimensions=384, vector_search_mode=mode)


def _drop_tenant(dsn, store):
    import psycopg

    store.close()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM documents WHERE tenant_id = %s", (store.tenant_id,))


needs_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="POSTGRES_DSN not set")


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=needs_postgres),
                        pytest.param("postgres-hnsw", marks=needs_postgres)])
def store(request, tmp_path):
    if request.param == "sqlite":
        yield SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
        return
    dsn = request.getfixturevalue("provisioned_dsn")
    built = _postgres_store(dsn, tmp_path, mode="hnsw" if request.param.endswith("hnsw") else "exact")
    yield built
    _drop_tenant(dsn, built)


def _document_id(store, filename):
    """The stores list documents without their ids. Ids rise with each insert, so the id of a
    file is found by re-reading which id belongs to it through the listing the script uses."""
    for document_id in store.documents_embedded_by_other_than("no-such-model", include_unrecorded=True):
        if _filename_of(store, document_id) == filename:
            return document_id
    raise AssertionError(f"{filename} is not in the store")


def _filename_of(store, document_id):
    if isinstance(store, SQLiteVectorStore):
        conn = sqlite3.connect(store.db_path)
        try:
            row = conn.execute("SELECT filename FROM documents WHERE id = ?", (document_id,)).fetchone()
        finally:
            conn.close()
        return row[0] if row else None
    import psycopg

    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        row = conn.execute("SELECT filename FROM documents WHERE id = %s AND tenant_id = %s",
                           (document_id, store.tenant_id)).fetchone()
    return row[0] if row else None


def _vectors(store, filename):
    """The stored (chunk text, vector) pairs of one document, read from the database itself."""
    document_id = _document_id(store, filename)
    if isinstance(store, SQLiteVectorStore):
        conn = sqlite3.connect(store.db_path)
        try:
            rows = conn.execute(
                "SELECT c.content, c.embedding FROM child_chunks c JOIN parent_chunks p ON c.parent_id = p.id "
                "WHERE p.document_id = ? ORDER BY c.id", (document_id,)).fetchall()
        finally:
            conn.close()
        return [(content, np.frombuffer(blob, dtype=np.float32)) for content, blob in rows]
    import psycopg

    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT c.content, c.embedding::real[] FROM child_chunks c JOIN parent_chunks p ON c.parent_id = p.id "
            "WHERE p.document_id = %s AND c.tenant_id = %s ORDER BY c.id", (document_id, store.tenant_id)).fetchall()
    return [(content, np.asarray(vector, dtype=np.float32)) for content, vector in rows]


def _embedded_by(store, filename, model_id):
    """True when every stored vector of the document is what `model_id` makes of its chunk text."""
    pairs = _vectors(store, filename)
    assert pairs, f"{filename} has no chunks"
    return all(np.allclose(vector, _embed(content, model_id or ""), atol=1e-5) for content, vector in pairs)


def _top(store, model_id):
    """The first vector-search hit for a query that `model_id` embeds exactly where it puts the
    glass document's own text: a perfect match when that model embedded the document."""
    content = _vectors(store, "glass.txt")[0][0]
    hits = store.search_similarity(_embed(content, model_id), QUESTION, top_k=1, use_fts=False)
    return hits[0]["filename"] if hits else None


def _script():
    spec = importlib.util.spec_from_file_location("reembed_documents", REPO_ROOT / "scripts" / "reembed_documents.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- the id ------------------------------------------------------------------


def test_given_a_name_and_a_pinned_revision_then_the_id_carries_both():
    assert embedding_model_id("all-MiniLM-L6-v2", "c" * 40) == "all-MiniLM-L6-v2@" + "c" * 40
    assert embedding_model_id("all-MiniLM-L6-v2") == "all-MiniLM-L6-v2"
    assert embedding_model_id("  ") is None and embedding_model_id(None) is None


def test_given_the_real_engine_class_then_it_declares_its_id_without_loading_a_model():
    engine = EmbeddingEngine.__new__(EmbeddingEngine)  # no weights in the test environment
    engine.model_name, engine.revision = "all-MiniLM-L6-v2", "d" * 40
    assert engine.model_id == "all-MiniLM-L6-v2@" + "d" * 40
    assert engine_model_id(engine) == engine.model_id


@pytest.mark.parametrize("declared", [None, "", "   ", 7, ["all-MiniLM-L6-v2"]])
def test_given_an_engine_that_declares_no_usable_id_then_none_is_recorded_not_a_guess(declared):
    assert engine_model_id(SimpleNamespace(model_id=declared)) is None
    assert engine_model_id(object()) is None


def test_given_settings_then_the_configured_id_is_the_one_an_engine_built_from_them_records():
    settings = Settings.from_env({"EMBEDDING_MODEL": "all-MiniLM-L6-v2", "EMBEDDING_MODEL_REVISION": "e" * 40})
    assert configured_model_id(settings) == "all-MiniLM-L6-v2@" + "e" * 40


# --- the stores --------------------------------------------------------------


def test_given_an_upload_then_the_engines_model_is_recorded_with_the_document(store):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
    store.add_document("rental.txt", "txt", 10, RENTAL, _Engine())  # declares no id

    assert store.embedding_model_counts() == {OLD: 1, None: 1}


def test_given_a_document_replaced_under_another_model_then_the_record_follows_the_vectors(store):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(NEW))

    assert store.embedding_model_counts() == {NEW: 1}


def test_given_documents_from_two_models_then_only_the_others_are_listed(store):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
    store.add_document("rental.txt", "txt", 10, RENTAL, _Engine(NEW))
    store.add_document("towing.txt", "txt", 10, "Towing is covered to the nearest shop.", _Engine())

    glass, towing = _document_id(store, "glass.txt"), _document_id(store, "towing.txt")
    assert store.documents_embedded_by_other_than(NEW) == [glass]
    assert store.documents_embedded_by_other_than(NEW, include_unrecorded=True) == sorted([glass, towing])
    assert store.documents_embedded_by_other_than(OLD) == [_document_id(store, "rental.txt")]


def test_given_a_reembed_then_the_vectors_are_the_new_models_and_everything_else_is_untouched(store):
    old, new = _Engine(OLD), _Engine(NEW)
    store.add_document("glass.txt", "txt", 10, GLASS, old)
    store.add_document("rental.txt", "txt", 10, RENTAL, old)
    before = [d for d in store.get_all_documents() if d["filename"] == "glass.txt"][0]
    texts = [content for content, _ in _vectors(store, "glass.txt")]
    assert _embedded_by(store, "glass.txt", OLD) and not _embedded_by(store, "glass.txt", NEW)
    assert _top(store, OLD) == "glass.txt"

    for filename in ("glass.txt", "rental.txt"):
        assert store.reembed_document(_document_id(store, filename), new) is True

    assert store.embedding_model_counts() == {NEW: 2}
    assert _embedded_by(store, "glass.txt", NEW) and _embedded_by(store, "rental.txt", NEW)
    assert [content for content, _ in _vectors(store, "glass.txt")] == texts
    assert [d for d in store.get_all_documents() if d["filename"] == "glass.txt"][0] == before
    assert GLASS in store.get_document_content("glass.txt")
    assert _top(store, NEW) == "glass.txt"  # search reads the new vectors (no stale cache)


def test_given_a_model_of_another_dimension_then_the_reembed_is_refused_and_nothing_changes(store):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))

    with pytest.raises(ValueError, match="dimension"):
        store.reembed_document(_document_id(store, "glass.txt"), _Engine(NEW, dimensions=768))

    assert store.embedding_model_counts() == {OLD: 1}
    assert _embedded_by(store, "glass.txt", OLD)


def test_given_a_document_that_no_longer_exists_then_the_reembed_reports_it(store):
    assert store.reembed_document(987654321, _Engine(NEW)) is False


def test_given_a_document_replaced_while_it_was_being_embedded_then_nothing_is_written(store):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
    document_id = _document_id(store, "glass.txt")

    class _ReplacedMeanwhile(_Engine):
        def embed_chunks(self, chunks):
            vectors = super().embed_chunks(chunks)
            store.add_document("glass.txt", "txt", 10, GLASS + " Second edition.", _Engine(OLD))
            return vectors

    assert store.reembed_document(document_id, _ReplacedMeanwhile(NEW)) is False
    assert store.embedding_model_counts() == {OLD: 1}
    assert _embedded_by(store, "glass.txt", OLD)


def test_given_a_stamp_then_only_the_named_records_change_and_no_vector_does(store):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
    store.add_document("rental.txt", "txt", 10, RENTAL, _Engine())

    assert store.stamp_embedding_model(NEW) == 1  # the unrecorded one
    assert store.embedding_model_counts() == {OLD: 1, NEW: 1}
    assert store.stamp_embedding_model(NEW, recorded_as=OLD) == 1
    assert store.embedding_model_counts() == {NEW: 2}
    assert store.stamp_embedding_model(NEW, recorded_as=OLD) == 0
    assert _embedded_by(store, "glass.txt", OLD) and _embedded_by(store, "rental.txt", None)


@needs_postgres
def test_given_two_tenants_then_counts_reembeds_and_stamps_touch_one(provisioned_dsn, tmp_path):
    ours, theirs = _postgres_store(provisioned_dsn, tmp_path), _postgres_store(provisioned_dsn, tmp_path)
    try:
        for tenant_store in (ours, theirs):
            tenant_store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
        their_id = _document_id(theirs, "glass.txt")

        assert ours.reembed_document(their_id, _Engine(NEW)) is False  # not this tenant's document
        assert ours.reembed_document(_document_id(ours, "glass.txt"), _Engine(NEW)) is True
        assert ours.stamp_embedding_model(NEW, recorded_as=OLD) == 0
        assert ours.documents_embedded_by_other_than(NEW) == []

        assert ours.embedding_model_counts() == {NEW: 1}
        assert theirs.embedding_model_counts() == {OLD: 1}
    finally:
        _drop_tenant(provisioned_dsn, ours)
        _drop_tenant(provisioned_dsn, theirs)


def test_given_a_database_from_before_the_column_then_it_is_added_and_old_documents_are_unrecorded(tmp_path):
    path = tmp_path / "old.db"
    first = SQLiteVectorStore(db_path=str(path), storage_dir=str(tmp_path / "docs"))
    first.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE documents DROP COLUMN embedding_model")
    conn.commit()
    conn.close()

    reopened = SQLiteVectorStore(db_path=str(path), storage_dir=str(tmp_path / "docs"))

    assert reopened.embedding_model_counts() == {None: 1}
    reopened.add_document("rental.txt", "txt", 10, RENTAL, _Engine(NEW))
    assert reopened.embedding_model_counts() == {None: 1, NEW: 1}


def test_given_another_process_with_a_cached_matrix_then_it_searches_the_new_vectors(tmp_path):
    writer = SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
    for name, text in (("glass.txt", GLASS), ("rental.txt", RENTAL), ("towing.txt", "Towing is covered.")):
        writer.add_document(name, "txt", 10, text, _Engine(OLD))
    reader = SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
    assert _top(reader, OLD) == "glass.txt"  # the reader now holds the old matrix
    held = reader._vector_cache["generation"]

    for name in ("glass.txt", "rental.txt", "towing.txt"):
        assert writer.reembed_document(_document_id(writer, name), _Engine(NEW)) is True

    assert _top(reader, NEW) == "glass.txt"
    assert reader._vector_cache["generation"] > held


# --- the startup check -------------------------------------------------------


def _configured(app_env, model="all-MiniLM-L6-v2", revision="b" * 40):
    return SimpleNamespace(app_env=app_env, embedding_model=model, embedding_model_revision=revision)


def test_given_a_corpus_of_the_configured_model_then_the_report_is_consistent(store):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(NEW))
    store.add_document("rental.txt", "txt", 10, RENTAL, _Engine())

    report = check_at_startup(_configured("production"), store)

    assert report == {"configured_model": NEW, "consistent": True, "other_models": [],
                      "documents": {"current": 1, "other_model": 0, "unrecorded": 1}}


@pytest.mark.parametrize("app_env", ["production", "staging"])
def test_given_documents_of_another_model_outside_development_then_startup_refuses(store, app_env):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
    store.add_document("rental.txt", "txt", 10, RENTAL, _Engine(NEW))

    with pytest.raises(MixedEmbeddingModels) as refused:
        check_at_startup(_configured(app_env), store)

    message = str(refused.value)
    assert "1 document(s)" in message and OLD in message and NEW in message
    assert "reembed_documents.py" in message
    assert "glass.txt" not in message  # counts and model names only


@pytest.mark.parametrize("app_env", ["development", "test"])
def test_given_documents_of_another_model_in_development_then_startup_warns_and_goes_on(store, app_env, caplog):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))

    with caplog.at_level(logging.WARNING, logger="backend.embedding_model_check"):
        report = check_at_startup(_configured(app_env), store)

    assert report["consistent"] is False and report["documents"]["other_model"] == 1
    assert any("another model" in record.getMessage() for record in caplog.records)


def test_given_only_unrecorded_documents_in_production_then_startup_goes_on_and_says_so(store, caplog):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine())

    with caplog.at_level(logging.WARNING, logger="backend.embedding_model_check"):
        report = check_at_startup(_configured("production"), store)

    assert report["consistent"] is True and report["documents"]["unrecorded"] == 1
    assert any("no embedding model recorded" in record.getMessage() for record in caplog.records)


def test_given_a_store_that_cannot_be_read_then_startup_is_not_blocked_and_the_error_text_is_not_logged(caplog):
    class _Down:
        def embedding_model_counts(self):
            raise RuntimeError("connection to db-internal.example:5432 refused for user claimsrag_app")

    with caplog.at_level(logging.WARNING, logger="backend.embedding_model_check"):
        assert check_at_startup(_configured("production"), _Down()) is None

    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "RuntimeError" in logged and "db-internal" not in logged


def test_given_a_store_without_the_record_then_startup_is_not_blocked():
    class _Legacy:
        def embedding_model_counts(self):
            raise NotImplementedError

    assert check_at_startup(_configured("production"), _Legacy()) is None


def _settings(tmp_path, **overrides):
    return Settings.from_env({
        "APP_ENV": "development",
        "RAG_DB_PATH": str(tmp_path / "rag.db"),
        "STORED_DOCUMENTS_DIR": str(tmp_path / "docs"),
        "JOBS_DB_PATH": str(tmp_path / "jobs.db"),
        "AUDIT_LOG_PATH": str(tmp_path / "audit.jsonl"),
        **overrides,
    })


def test_given_an_application_whose_corpus_is_another_models_then_it_does_not_come_up(tmp_path):
    settings = _settings(tmp_path, APP_ENV="staging", EMBEDDING_MODEL_REVISION="b" * 40)
    seeded = SQLiteVectorStore(db_path=str(settings.rag_db_path), storage_dir=str(settings.stored_documents_dir))
    seeded.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))

    with pytest.raises(MixedEmbeddingModels), TestClient(create_app(settings)):
        pass

    seeded.stamp_embedding_model(NEW, recorded_as=OLD)
    with TestClient(create_app(settings)) as client:
        assert client.get("/health/live").status_code == 200


def test_given_the_status_endpoint_then_it_reports_the_configured_model_and_the_counts(tmp_path):
    settings = _settings(tmp_path, EMBEDDING_MODEL_REVISION="b" * 40)
    app = create_app(settings)
    app.state.runtime.vector_store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
    app.state.runtime.vector_store.add_document("rental.txt", "txt", 10, RENTAL, _Engine(NEW))
    app.state.runtime.vector_store.add_document("towing.txt", "txt", 10, "Towing is covered.", _Engine())

    with TestClient(app) as client:
        body = client.get("/api/status").json()

    assert body["embedding"] == {"configured_model": NEW, "consistent": False, "other_models": [OLD],
                                 "documents": {"current": 1, "other_model": 1, "unrecorded": 1}}


def test_given_a_store_that_cannot_be_asked_then_the_status_call_still_answers(tmp_path):
    app = create_app(_settings(tmp_path))

    def _down():
        raise RuntimeError("down")

    app.state.runtime.vector_store.embedding_model_counts = _down
    with TestClient(app) as client:
        response = client.get("/api/status")

    assert response.status_code == 200
    assert response.json()["embedding"] == {"configured_model": "all-MiniLM-L6-v2", "documents": None,
                                            "other_models": [], "consistent": None}


# --- the script --------------------------------------------------------------


@pytest.fixture
def sink(tmp_path):
    return JsonlAuditSink(tmp_path / "audit.jsonl")


def _events(sink):
    return [json.loads(line) for line in sink.path.read_text(encoding="utf-8").splitlines()] if sink.path.exists() else []


def _run(store, sink, **options):
    engines = []

    def factory():
        engines.append(_Engine(options.pop("engine_id", NEW)))
        return engines[-1]

    code, report = _script().run(vector_store=store, audit_sink=sink, tenant_id="tenant-a", configured_id=NEW,
                                 engine_factory=factory, subject="cli:tester", **options)
    return code, report, engines


def test_given_no_apply_then_the_script_reports_and_changes_nothing(store, sink):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
    store.add_document("rental.txt", "txt", 10, RENTAL, _Engine())

    code, report, engines = _run(store, sink)

    assert code == 1 and report["applied"] is False
    assert report["would_reembed"] == 1 and report["would_stamp"] == 0
    assert report["before"] == {"current": 0, "other_model": 1, "unrecorded": 1}
    assert store.embedding_model_counts() == {OLD: 1, None: 1}
    assert engines == [] and _events(sink) == []  # no model loaded, nothing recorded


def test_given_apply_then_documents_of_another_model_are_reembedded_and_the_run_is_audited(store, sink):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
    store.add_document("rental.txt", "txt", 10, RENTAL, _Engine(OLD))
    store.add_document("towing.txt", "txt", 10, "Towing is covered.", _Engine())

    code, report, _ = _run(store, sink, apply=True)

    assert code == 0 and report["ok"] is True
    assert report["reembedded"] == 2 and report["remaining"] == 0
    assert store.embedding_model_counts() == {NEW: 2, None: 1}  # unrecorded ones are left alone
    assert _embedded_by(store, "glass.txt", NEW) and _embedded_by(store, "rental.txt", NEW)
    assert _embedded_by(store, "towing.txt", None)
    assert _top(store, NEW) == "glass.txt"
    (event,) = _events(sink)
    assert event["event"] == "embedding_reembed" and event["outcome"] == "completed"
    assert event["subject"] == "cli:tester" and event["tenant_id"] == "tenant-a"
    assert event["embedding_model"] == NEW and event["previous_models"] == [OLD]
    assert event["document_count"] == 2 and event["stamped_count"] == 0
    assert "glass.txt" not in json.dumps(event)


def test_given_a_second_run_then_nothing_is_embedded_again(store, sink):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
    _run(store, sink, apply=True)

    code, report, engines = _run(store, sink, apply=True)

    assert code == 0 and report["reembedded"] == 0
    assert engines == [] and len(_events(sink)) == 1


def test_given_include_unrecorded_then_those_are_reembedded_too(store, sink):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine())

    code, report, _ = _run(store, sink, apply=True, include_unrecorded=True)

    assert code == 0 and report["reembedded"] == 1
    assert store.embedding_model_counts() == {NEW: 1}


def test_given_a_limit_then_the_run_stops_there_and_says_work_remains(store, sink):
    for name in ("a.txt", "b.txt", "c.txt"):
        store.add_document(name, "txt", 10, f"{name}: {GLASS}", _Engine(OLD))

    code, report, _ = _run(store, sink, apply=True, limit=2)

    assert code == 1 and report["reembedded"] == 2 and report["remaining"] == 1
    assert _events(sink)[0]["outcome"] == "incomplete"


def test_given_stamps_then_records_change_without_a_model_being_loaded(store, sink):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine("all-MiniLM-L6-v2"))
    store.add_document("rental.txt", "txt", 10, RENTAL, _Engine())

    dry_code, dry, _ = _run(store, sink, stamp_unrecorded=True, stamp_from=["all-MiniLM-L6-v2"])
    assert dry_code == 1 and dry["would_stamp"] == 2 and dry["would_reembed"] == 0
    assert store.embedding_model_counts() == {"all-MiniLM-L6-v2": 1, None: 1}

    code, report, engines = _run(store, sink, apply=True, stamp_unrecorded=True, stamp_from=["all-MiniLM-L6-v2"])

    assert code == 0 and report["stamped"] == 2 and report["reembedded"] == 0
    assert engines == []
    assert store.embedding_model_counts() == {NEW: 2}
    (event,) = _events(sink)
    assert event["stamped_count"] == 2 and event["stamped_unrecorded"] is True
    assert event["stamped_from"] == ["all-MiniLM-L6-v2"] and event["document_count"] == 0


def test_given_a_model_of_another_dimension_then_the_script_stops_before_writing(store, sink):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))

    code, report = _script().run(
        vector_store=store, audit_sink=sink, tenant_id="tenant-a", configured_id=NEW,
        engine_factory=lambda: _Engine(NEW, dimensions=768), apply=True, subject="cli:tester")

    assert code == 2 and report["ok"] is False and "dimension" in report["error"]
    assert store.embedding_model_counts() == {OLD: 1}
    assert _events(sink)[0]["outcome"] == "refused"


def test_given_an_engine_that_is_not_the_configured_model_then_nothing_is_reembedded(store, sink):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))

    code, report = _script().run(
        vector_store=store, audit_sink=sink, tenant_id="tenant-a", configured_id=NEW,
        engine_factory=lambda: _Engine("some-other-model"), apply=True, subject="cli:tester")

    assert code == 2 and "configured model" in report["error"]
    assert store.embedding_model_counts() == {OLD: 1}


@pytest.mark.parametrize("options, fragment", [
    ({"stamp_from": [NEW]}, "names the configured model"),
    ({"stamp_unrecorded": True, "include_unrecorded": True}, "choose one"),
])
def test_given_options_that_contradict_each_other_then_the_script_refuses(store, sink, options, fragment):
    code, report, _ = _run(store, sink, apply=True, **options)

    assert code == 2 and fragment in report["error"]


def test_given_a_document_that_fails_then_the_others_are_still_done_and_the_exit_code_says_so(store, sink):
    store.add_document("glass.txt", "txt", 10, GLASS, _Engine(OLD))
    store.add_document("rental.txt", "txt", 10, RENTAL, _Engine(OLD))
    failing = _document_id(store, "glass.txt")
    reembed = store.reembed_document

    def flaky(document_id, engine):
        if document_id == failing:
            raise RuntimeError("connection reset")
        return reembed(document_id, engine)

    store.reembed_document = flaky
    code, report, _ = _run(store, sink, apply=True)

    assert code == 1 and report["ok"] is False
    assert report["reembedded"] == 1 and report["failed"] == 1 and report["remaining"] == 1
    assert _events(sink)[0]["outcome"] == "incomplete" and _events(sink)[0]["failed_count"] == 1


def test_given_the_production_image_then_it_ships_the_script():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "scripts/reembed_documents.py" in dockerfile
