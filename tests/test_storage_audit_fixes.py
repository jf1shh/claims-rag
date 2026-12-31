"""Regressions from the 2026-12-30 bug audit: document parsing, the two stores, and the scripts
that clear, expire or migrate documents. Store cases run against SQLite, and against Postgres when
POSTGRES_DSN is set."""
import importlib
import json
import os
import sqlite3
import sys
import threading
from pathlib import Path

import docx
import numpy as np
import openpyxl
import pytest
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from backend.document_limits import parse_bounded
from backend.legal_hold import LegalHoldError, LegalHolds, guard_store
from backend.rag_engine import DocumentParser, SQLiteVectorStore, TextChunker, join_overlapping_chunks
from tests.test_document_currency import (
    YESTERDAY,
    _drop_tenant,
    _Embedder,
    _postgres_store,
    needs_postgres,
    provisioned_dsn,  # noqa: F401 - fixture
)

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=needs_postgres)])
def store(request, tmp_path):
    if request.param == "sqlite":
        yield SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
        return
    dsn = request.getfixturevalue("provisioned_dsn")
    built = _postgres_store(dsn, tmp_path)
    yield built
    _drop_tenant(dsn, built)


def _sources(store):
    return sorted(p.name for p in Path(store.storage_dir).rglob("*") if p.is_file())


# --- parsing -----------------------------------------------------------------


def _workbook(path, rows):
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    book.save(path)
    return str(path)


def test_given_a_sheet_with_one_row_then_it_is_kept(tmp_path):
    text = DocumentParser.parse(_workbook(tmp_path / "one.xlsx", [["Policy limit", 25000]]), "xlsx")
    assert "Policy limit | 25000" in text


def test_given_numbers_beside_blanks_then_none_is_rounded_or_rewritten(tmp_path):
    text = DocumentParser.parse(_workbook(tmp_path / "n.xlsx", [
        ["Policy", "Amount", "Note"], [4471209983, 12345678.25, "N/A"], [None, 0.5, None], [7, None, "None"],
    ]), "xlsx")
    assert "4471209983 | 12345678.25 | N/A" in text
    assert "\n | 0.5\n" in text and "7 |  | None" in text
    assert "e+" not in text and "nan" not in text.lower()


def test_given_a_computed_amount_then_it_reads_as_the_spreadsheet_shows_it(tmp_path):
    text = DocumentParser.parse(_workbook(tmp_path / "f.xlsx", [["Total", 0.1 + 0.2, 1.1 * 1.1, 0.0000001]]), "xlsx")
    assert text.endswith("Total | 0.3 | 1.21 | 0.0000001")


def test_given_a_date_cell_then_it_reads_as_a_date(tmp_path):
    from datetime import datetime
    text = DocumentParser.parse(_workbook(tmp_path / "d.xlsx", [["Loss date", datetime(2026, 1, 5)]]), "xlsx")
    assert text.endswith("Loss date | 2026-01-05")


def test_given_a_newly_read_policy_table_then_the_deductible_lookup_still_answers(tmp_path):
    from backend import evidence_lookup

    text = DocumentParser.parse(_workbook(tmp_path / "limits.xlsx", [
        list(evidence_lookup._COLUMNS),
        ["Standard Auto (Plan A)", "Collision Damage", "Actual Cash Value (ACV)", 1000, "Capped at $75/event", 30],
    ]), "xlsx")
    match = {"filename": evidence_lookup.ct.DEDUCTIBLE_TABLE, "content": text, "claim_id": None}
    assert "Standard Deductible ($): 1000" in evidence_lookup.label_policy_table(match)
    assert "$1,000.00 collision deductible" in evidence_lookup._deductible("plan a collision deductible", [match])


def test_given_a_content_control_and_a_nested_table_then_their_text_is_read_once(tmp_path):
    document = docx.Document()
    document.add_paragraph("Visible heading")
    document.element.body.insert(1, parse_xml(
        f'<w:sdt {nsdecls("w")}><w:sdtContent><w:p><w:r><w:t>Deductible: $500</w:t></w:r></w:p></w:sdtContent></w:sdt>'))
    inline = document.add_paragraph("Insured: ")
    inline._p.append(parse_xml(
        f'<w:sdt {nsdecls("w")}><w:sdtContent><w:r><w:t>Dana Reyes</w:t></w:r></w:sdtContent></w:sdt>'))
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "outer"
    table.cell(0, 1).add_table(rows=1, cols=2).cell(0, 0).text = "inner limit $900"
    document.save(tmp_path / "form.docx")

    text = DocumentParser.parse(str(tmp_path / "form.docx"), "docx")
    for expected in ("Visible heading", "Deductible: $500", "Insured: Dana Reyes", "outer", "inner limit $900"):
        assert text.count(expected) == 1, text


def test_given_an_ordinary_table_then_rows_read_as_before(tmp_path):
    document = docx.Document()
    document.add_paragraph("Rates")
    table = document.add_table(rows=2, cols=3)
    for row, values in enumerate([("Shop", "Body", "Paint"), ("Ace", "", "$62")]):
        for column, value in enumerate(values):
            table.cell(row, column).text = value
    document.save(tmp_path / "t.docx")
    assert DocumentParser.parse(str(tmp_path / "t.docx"), "docx") == "Rates\n\nShop | Body | Paint\n\nAce | $62"


@pytest.mark.parametrize("raw", [
    "Windshield claim".encode("utf-16"), b"\xfe\xff" + "Windshield claim".encode("utf-16-be"),
    b"\xef\xbb\xbfWindshield claim", b"Wind\x00shield claim", b"Windshield\xff claim",
])
def test_given_text_saved_by_other_tools_then_it_reads_as_plain_words(tmp_path, raw):
    path = tmp_path / "note.txt"
    path.write_bytes(raw)
    assert DocumentParser.parse(str(path), "txt") == "Windshield claim"
    assert parse_bounded(str(path), "txt", 10_000, 10_000, 5) == "Windshield claim"


def test_given_overlapping_chunks_then_the_text_is_rebuilt_exactly():
    text = "\n".join(f"Line {i}: the adjuster reviews item {i * 7}." for i in range(150))
    chunks = TextChunker.chunk(text, chunk_size=1200, chunk_overlap=200)
    assert len(chunks) > 3
    assert join_overlapping_chunks(chunks) == text
    assert join_overlapping_chunks(["first part", "unrelated"]) == "first part\n\nunrelated"
    assert join_overlapping_chunks([]) == ""


# --- the stores --------------------------------------------------------------


class _MeetingEmbedder(_Embedder):
    """Holds every upload at the embedding step until all of them are there."""

    def __init__(self, parties):
        self.barrier = threading.Barrier(parties, timeout=20)

    def embed_chunks(self, chunks):
        self.barrier.wait()
        return super().embed_chunks(chunks)


def _upload_together(store, texts, claim_id):
    embedder, errors = _MeetingEmbedder(len(texts)), []

    def upload(text):
        try:
            store.add_document("report.txt", "txt", 10, text, embedder, claim_id=claim_id)
        except Exception as exc:  # noqa: BLE001 - the test reports every failure
            errors.append(exc)

    threads = [threading.Thread(target=upload, args=(text,), daemon=True) for text in texts]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not any(thread.is_alive() for thread in threads), "an upload never finished"
    return errors


@pytest.mark.parametrize("claim_id", ["CLM-1", None])
def test_given_the_same_file_uploaded_at_once_then_each_succeeds_and_one_version_stays(store, claim_id):
    for _ in range(5):
        assert _upload_together(store, [f"version {i}" for i in range(4)], claim_id) == []
    documents = store.get_claim_documents(claim_id) if claim_id else store.get_all_documents()
    assert len(documents) == 1
    assert len(_sources(store)) == 1


def test_given_two_first_uploads_to_a_held_claim_then_the_first_one_is_preserved(store, tmp_path):
    holds = tmp_path / "holds.json"
    holds.write_text(json.dumps({"holds": [{"claim_id": "CLM-H", "reason": "x"}]}), encoding="utf-8")
    guard_store(store, LegalHolds(holds))
    errors = _upload_together(store, ["one", "two"], "CLM-H")
    assert [type(e) for e in errors] == [LegalHoldError]
    assert store.get_document_content("report.txt", "CLM-H") in ("one", "two")
    assert len(_sources(store)) == 1


class _ReplacingConn:
    """Answers the statements of a Postgres `add_document` that finds a document to replace, so the
    replacement path also runs where there is no database."""

    def __init__(self):
        self.finished = []

    def execute(self, sql, _params=None):
        rows = {"DELETE FROM documents": ("versions/old/report.txt", None, None, None),
                "INSERT INTO documents": (42,), "INSERT INTO parent_chunks": (1,)}
        self.row = next((row for start, row in rows.items() if sql.strip().startswith(start)), None)
        return self

    def fetchone(self):
        return self.row

    def commit(self):
        self.finished.append("commit")

    def rollback(self):
        self.finished.append("rollback")

    def close(self):
        pass


@pytest.mark.parametrize("held", [False, True])
def test_given_a_postgres_replacement_then_only_a_hold_that_arrived_meanwhile_stops_it(tmp_path, monkeypatch, held):
    from backend.postgres_store import PostgresVectorStore

    store = PostgresVectorStore.__new__(PostgresVectorStore)
    store.dsn = store.db_path = "postgresql://fake"
    store.tenant_id, store.storage_dir = "tenant-a", str(tmp_path / "docs")
    store.embedding_dimensions, store.blob_store = 384, None
    conn = _ReplacingConn()
    monkeypatch.setattr(store, "_connect", lambda: conn)
    monkeypatch.setattr(store, "get_document_metadata", lambda *a, **k: None)  # nothing there before the embedding
    holds = tmp_path / "holds.json"
    holds.write_text(json.dumps({"holds": [{"claim_id": "CLM-1" if held else "CLM-2"}]}), encoding="utf-8")
    guard_store(store, LegalHolds(holds))
    if held:
        with pytest.raises(LegalHoldError):
            store.add_document("report.txt", "txt", 10, "v2", _Embedder(), claim_id="CLM-1")
    else:
        assert store.add_document("report.txt", "txt", 10, "v2", _Embedder(), claim_id="CLM-1")[0] == 42
    assert conn.finished == ["rollback" if held else "commit"]


def test_given_a_retired_claim_document_then_the_dossier_leaves_it_out(store):
    store.add_document("estimate_v1.txt", "txt", 10, "OLD estimate $9000", _Embedder(), claim_id="CLM-1")
    store.add_document("estimate_v2.txt", "txt", 10, "NEW estimate $7000", _Embedder(), claim_id="CLM-1")
    store.set_document_currency("estimate_v1.txt", "CLM-1", effective_to=YESTERDAY)
    assert [c["filename"] for c in store.get_claim_chunks("CLM-1")] == ["estimate_v2.txt"]
    assert {c["filename"] for c in store.get_claim_chunks("CLM-1", as_of="2020-01-01")} == {
        "estimate_v1.txt", "estimate_v2.txt"}


def test_given_a_reupload_during_a_delete_then_no_source_outlives_its_document(store, monkeypatch):
    store.add_document("report.txt", "txt", 10, "v1", _Embedder(), claim_id="CLM-1")
    connect, raced = store._connect, []

    def connect_after_a_reupload():
        if not raced:
            raced.append(True)
            store.add_document("report.txt", "txt", 10, "v2 sensitive", _Embedder(), claim_id="CLM-1")
        return connect()

    monkeypatch.setattr(store, "_connect", connect_after_a_reupload)
    # Any key the delete looked up beforehand would now name v1.
    monkeypatch.setattr(store, "get_blob_key", lambda *a, **k: "versions/stale/report.txt")
    assert store.delete_document("report.txt", "CLM-1") is True
    assert store.get_claim_documents("CLM-1") == [] and _sources(store) == []


class _WideEmbedder(_Embedder):
    def embed_chunks(self, chunks):
        return [np.ones(768, dtype=np.float32) for _ in chunks]

    def embed_query(self, query):
        return np.ones(768, dtype=np.float32)


def test_given_a_768_dimension_model_then_sqlite_vector_search_works(tmp_path):
    store = SQLiteVectorStore(db_path=str(tmp_path / "w.db"), storage_dir=str(tmp_path / "docs"))
    store.add_document("a.txt", "txt", 10, "glass rider", _WideEmbedder())
    found = store.search_similarity(_WideEmbedder().embed_query("q"), "q", use_fts=False)
    assert [m["filename"] for m in found] == ["a.txt"]


def test_given_vectors_of_another_length_then_the_upload_is_refused_and_leaves_nothing(tmp_path):
    store = SQLiteVectorStore(db_path=str(tmp_path / "w.db"), storage_dir=str(tmp_path / "docs"))
    store.add_document("a.txt", "txt", 10, "glass rider", _Embedder())
    with pytest.raises(ValueError, match="embedding dimension 768"):
        store.add_document("b.txt", "txt", 10, "rental rider", _WideEmbedder())
    assert [d["filename"] for d in store.get_all_documents()] == ["a.txt"] and len(_sources(store)) == 1


# --- scripts -----------------------------------------------------------------


@pytest.fixture
def ingest_script(tmp_path, monkeypatch):
    import ingest_all

    store = SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
    store.add_document("evidence.txt", "txt", 10, "keep me", _Embedder(), claim_id="CLM-1")
    monkeypatch.setattr(ingest_all, "SQLiteVectorStore", lambda: store)
    monkeypatch.setattr(ingest_all, "EmbeddingEngine", lambda *a, **k: _Embedder())
    monkeypatch.delenv("LEGAL_HOLDS_FILE", raising=False)
    monkeypatch.delenv("TENANTS_FILE", raising=False)
    return ingest_all, store


@pytest.mark.parametrize("setting", ["LEGAL_HOLDS_FILE", "TENANTS_FILE"])
def test_given_a_holds_file_then_the_demo_ingest_refuses_to_clear_anything(ingest_script, monkeypatch, setting):
    script, store = ingest_script
    monkeypatch.setenv(setting, "/some/holds.json")
    with pytest.raises(SystemExit, match=setting):
        script.ingest_all()
    assert len(store.get_claim_documents("CLM-1")) == 1


def test_given_no_sample_folder_then_the_demo_ingest_clears_nothing(ingest_script, monkeypatch, tmp_path):
    script, store = ingest_script
    monkeypatch.setattr(script, "__file__", str(tmp_path / "ingest_all.py"))
    with pytest.raises(SystemExit, match="Nothing was changed"):
        script.ingest_all()
    assert len(store.get_claim_documents("CLM-1")) == 1


def test_given_an_upload_after_the_plan_then_the_claim_is_not_expired(tmp_path):
    expire = importlib.import_module("scripts.expire_documents")
    store = SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
    store.add_document("old.txt", "txt", 10, "old", _Embedder(), claim_id="CLM-1")
    with sqlite3.connect(tmp_path / "rag.db") as conn:
        conn.execute("UPDATE documents SET uploaded_at = '2015-01-01 00:00:00'")
    planned = [{"claim_id": "CLM-1", "decision": "expire", "newest_uploaded_at": "2015-01-01 00:00:00"}]
    store.add_document("new.txt", "txt", 10, "new", _Embedder(), claim_id="CLM-1")
    result = expire.apply(planned, vector_store=store, job_store=None, legal_holds=None, audit_sink=None,
                          tenant_id="t", older_than_days=1, subject="test")
    assert result[0]["decision"] == "changed"
    assert len(store.get_claim_documents("CLM-1")) == 2


@needs_postgres
def test_given_a_migration_then_sources_dates_and_models_come_along(tmp_path, provisioned_dsn):  # noqa: F811
    import pg_migrate

    source = SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
    source.add_document("old_rule.txt", "txt", 10, "retired rule", _Embedder())
    source.set_document_currency("old_rule.txt", effective_to=YESTERDAY, superseded_by="new_rule.txt")
    with sqlite3.connect(tmp_path / "rag.db") as conn:
        conn.execute("UPDATE documents SET embedding_model = 'model@rev'")
    target = _postgres_store(provisioned_dsn, tmp_path)
    try:
        assert pg_migrate._migrate(provisioned_dsn, target.tenant_id, str(tmp_path / "rag.db"), 384) == 0
        before, after = source.get_document_metadata("old_rule.txt"), target.get_document_metadata("old_rule.txt")
        assert {k: after[k] for k in ("storage_key", "document_version")} == {
            k: before[k] for k in ("storage_key", "document_version")}
        assert target.get_all_documents()[0]["effective_to"] == YESTERDAY
        assert target.get_all_documents()[0]["superseded_by"] == "new_rule.txt"
        assert target.embedding_model_counts() == {"model@rev": 1}
    finally:
        _drop_tenant(provisioned_dsn, target)


def test_the_migration_carries_every_document_column_the_store_has(tmp_path):
    import pg_migrate

    SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
    with sqlite3.connect(tmp_path / "rag.db") as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(documents)")}
    copied = {"id", "filename", "file_type", "file_size", "uploaded_at", "claim_id", *pg_migrate._CARRIED_COLUMNS}
    assert columns == copied


# --- outside review, round 1 --------------------------------------------------


class _Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _ScriptedConn:
    """A Postgres connection that answers from `rows`, keyed by how a statement starts."""

    def __init__(self, rows):
        self.rows, self.finished, self.statements = rows, [], []

    def execute(self, sql, _params=None):
        statement = " ".join(str(sql).split())
        self.statements.append(statement)
        return _Result(next((row for start, row in self.rows.items() if statement.startswith(start)), None))

    def commit(self):
        self.finished.append("commit")

    def rollback(self):
        self.finished.append("rollback")

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _scripted_postgres_store(tmp_path, monkeypatch, rows):
    from backend.postgres_store import PostgresVectorStore

    store = PostgresVectorStore.__new__(PostgresVectorStore)
    store.tenant_id, store.storage_dir = "tenant-a", str(tmp_path / "docs")
    store.blob_store = None
    conn = _ScriptedConn(rows)
    monkeypatch.setattr(store, "_connect", lambda: conn)
    return store, conn


def _sqlite(tmp_path):
    return SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))


def _source_file(tmp_path, key, text="bytes"):
    path = tmp_path / "docs" / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("dsn", [
    "postgresql://db/claims?dbname=claims",
    "postgresql://u:p%40ss@db:5433/claims?sslmode=require&dbname=claims",
    "host=db dbname=claims user=u",
])
def test_given_a_dsn_then_the_scratch_dsn_names_the_scratch_database(dsn):
    from psycopg.conninfo import conninfo_to_dict

    from scripts import restore_drill

    before, after = conninfo_to_dict(dsn), conninfo_to_dict(restore_drill._with_database(dsn, "scratch"))
    assert after == {**before, "dbname": "scratch"}


def test_given_a_scratch_connection_to_another_database_then_nothing_is_compared(tmp_path, monkeypatch):
    import psycopg

    from scripts import restore_drill

    compared = []

    class _Source(_ScriptedConn):
        isolation_level = None

    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: _Source({"SELECT current_database()": ("claims",)}))
    for name in ("_require_full_read", "_require_matching_tools", "_run"):
        monkeypatch.setattr(restore_drill, name, lambda *a, **k: None)
    monkeypatch.setattr(restore_drill, "compare", lambda *a, **k: compared.append(True) or {"ok": True})
    dump = tmp_path / "d.dump"
    dump.write_bytes(b"x")
    with pytest.raises(RuntimeError, match="scratch"):
        restore_drill.run("postgresql://db/claims", dump_file=str(dump), scratch_db="scratch_1")
    assert compared == []


class _Audit:
    def __init__(self):
        self.events = []

    def record(self, event):
        self.events.append(event)


def _expiry(tmp_path):
    from backend.job_store import SqliteJobStore

    expire = importlib.import_module("scripts.expire_documents")
    store = _sqlite(tmp_path)
    store.add_document("old.txt", "txt", 10, "old", _Embedder(), claim_id="CLM-1")
    with sqlite3.connect(tmp_path / "rag.db") as conn:
        conn.execute("UPDATE documents SET uploaded_at = '2015-01-01 00:00:00'")
    jobs, audit = SqliteJobStore(str(tmp_path / "jobs.db")), _Audit()
    holds = LegalHolds(None)
    guard_store(store, holds)

    def run():
        planned = [{"claim_id": "CLM-1", "decision": "expire", "newest_uploaded_at": "2015-01-01 00:00:00"}]
        return expire.apply(planned, vector_store=store, job_store=jobs, legal_holds=holds, audit_sink=audit,
                            tenant_id="t", older_than_days=1, subject="test")[0]

    return store, jobs, audit, run


@pytest.mark.parametrize("name", ["new.txt", "old.txt"])
def test_given_an_upload_after_the_timestamp_check_then_the_retention_purge_keeps_it(tmp_path, monkeypatch, name):
    store, jobs, audit, run = _expiry(tmp_path)

    def upload_then_answer(*_args):
        monkeypatch.undo()
        store.add_document(name, "txt", 10, "late upload", _Embedder(), claim_id="CLM-1")
        return 0

    monkeypatch.setattr(jobs, "active_jobs_for_claim", upload_then_answer)
    decision = run()
    assert decision["decision"] == "changed"
    assert store.get_document_content(name, "CLM-1") == "late upload"
    assert len(_sources(store)) == len(store.get_claim_documents("CLM-1"))
    deleted = 1 if name == "new.txt" else 0
    assert [e["document_count"] for e in audit.events] == ([deleted] if deleted else [])


def test_given_a_replacement_just_before_the_delete_then_the_retention_purge_keeps_it(tmp_path):
    store, _jobs, audit, run = _expiry(tmp_path)
    delete = store.delete_document

    def replace_then_delete(filename, claim_id=None, **kwargs):
        store.add_document(filename, "txt", 10, "late upload", _Embedder(), claim_id=claim_id)
        return delete(filename, claim_id, **kwargs)

    store.delete_document = replace_then_delete
    assert run()["decision"] == "changed"
    assert store.get_document_content("old.txt", "CLM-1") == "late upload" and audit.events == []


def test_given_an_unchanged_claim_then_the_retention_purge_removes_it(tmp_path):
    store, _jobs, audit, run = _expiry(tmp_path)
    assert run()["decision"] == "expired"
    assert store.get_claim_documents("CLM-1") == [] and _sources(store) == []
    assert [e["outcome"] for e in audit.events] == ["purged"]


@pytest.mark.parametrize("planned,deleted", [("versions/a/r.txt", True), ("versions/b/r.txt", False)])
def test_given_a_planned_key_then_postgres_deletes_only_that_version(tmp_path, monkeypatch, planned, deleted):
    store, conn = _scripted_postgres_store(tmp_path, monkeypatch, {"DELETE FROM documents": ("versions/a/r.txt",)})
    source = _source_file(tmp_path, "versions/a/r.txt")
    guard_store(store, LegalHolds(None))
    assert store.delete_document("r.txt", "CLM-1", only_key=planned) is deleted
    assert conn.finished == ["commit" if deleted else "rollback"] and source.exists() is not deleted


def _holds_that_arrive(tmp_path):
    path = tmp_path / "holds.json"
    path.write_text(json.dumps({"holds": []}), encoding="utf-8")
    return path, LegalHolds(path)


def test_given_a_hold_placed_while_a_delete_waits_then_sqlite_keeps_the_document(tmp_path, monkeypatch):
    store = _sqlite(tmp_path)
    store.add_document("r.txt", "txt", 10, "evidence", _Embedder(), claim_id="CLM-1")
    path, holds = _holds_that_arrive(tmp_path)
    guard_store(store, holds)
    connect = store._connect

    def connect_after_the_hold():
        path.write_text(json.dumps({"holds": [{"claim_id": "CLM-1", "reason": "litigation"}]}), encoding="utf-8")
        return connect()

    monkeypatch.setattr(store, "_connect", connect_after_the_hold)
    with pytest.raises(LegalHoldError):
        store.delete_document("r.txt", "CLM-1")
    assert [d["filename"] for d in store.get_claim_documents("CLM-1")] == ["r.txt"] and len(_sources(store)) == 1


def test_given_a_hold_placed_while_a_delete_waits_then_postgres_rolls_back(tmp_path, monkeypatch):
    store, conn = _scripted_postgres_store(tmp_path, monkeypatch, {"DELETE FROM documents": ("versions/a/r.txt",)})
    source = _source_file(tmp_path, "versions/a/r.txt")
    path, holds = _holds_that_arrive(tmp_path)
    guard_store(store, holds)

    def connect_after_the_hold():
        path.write_text(json.dumps({"holds": [{"claim_id": "CLM-1", "reason": "litigation"}]}), encoding="utf-8")
        return conn

    monkeypatch.setattr(store, "_connect", connect_after_the_hold)
    with pytest.raises(LegalHoldError):
        store.delete_document("r.txt", "CLM-1")
    assert conn.finished == ["rollback"] and source.exists()


def _cleanup_failure(store, monkeypatch):
    from backend import source_storage

    class _Broken:
        def delete(self, key):
            raise OSError("disk")

    monkeypatch.setattr(source_storage, "source_store", lambda _store: _Broken())


def test_given_source_bytes_that_stay_then_sqlite_says_the_row_is_gone(tmp_path, monkeypatch):
    from backend.source_storage import SourceCleanupError

    store = _sqlite(tmp_path)
    store.add_document("r.txt", "txt", 10, "text", _Embedder(), claim_id="CLM-1")
    _cleanup_failure(store, monkeypatch)
    with pytest.raises(SourceCleanupError):
        store.delete_document("r.txt", "CLM-1")
    assert store.get_claim_documents("CLM-1") == []


def test_given_source_bytes_that_stay_then_postgres_says_the_row_is_gone(tmp_path, monkeypatch):
    from backend.source_storage import SourceCleanupError

    store, conn = _scripted_postgres_store(tmp_path, monkeypatch, {"DELETE FROM documents": ("versions/a/r.txt",)})
    _cleanup_failure(store, monkeypatch)
    with pytest.raises(SourceCleanupError):
        store.delete_document("r.txt", "CLM-1")
    assert conn.finished == ["commit"]


@pytest.mark.parametrize("shared", [False, True])
def test_given_a_legacy_postgres_row_then_its_plain_file_goes_unless_another_uses_it(tmp_path, monkeypatch, shared):
    store, _conn = _scripted_postgres_store(tmp_path, monkeypatch, {
        "DELETE FROM documents": (None,), "SELECT 1 FROM documents": (1,) if shared else None})
    source = _source_file(tmp_path, "police.txt")
    assert store.delete_document("police.txt", "CLM-1") is True
    assert source.exists() is shared


class _MigrationConn(_ScriptedConn):
    def __init__(self):
        super().__init__({
            "DELETE FROM documents": (7,), "INSERT INTO documents": (8,), "INSERT INTO parent_chunks": (9,),
            "SELECT count(*) FROM documents": (1,), "SELECT count(*) FROM parent_chunks": (1,),
            "SELECT count(*) FROM child_chunks c WHERE c.tenant_id = %s AND": (0,),
            "SELECT count(*) FROM child_chunks": (1,),
        })


@pytest.mark.parametrize("held", [True, False])
def test_given_a_held_postgres_document_then_the_migration_will_not_replace_it(tmp_path, monkeypatch, held):
    import pgvector.psycopg
    import psycopg

    import pg_migrate

    _sqlite(tmp_path).add_document("r.txt", "txt", 10, "older copy", _Embedder(), claim_id="CLM-1")
    holds = tmp_path / "holds.json"
    holds.write_text(json.dumps({"holds": [{"claim_id": "CLM-1" if held else "CLM-2"}]}), encoding="utf-8")
    monkeypatch.setenv("LEGAL_HOLDS_FILE", str(holds))
    monkeypatch.delenv("TENANTS_FILE", raising=False)
    conn = _MigrationConn()
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(pgvector.psycopg, "register_vector", lambda _conn: None)
    if held:
        with pytest.raises(SystemExit, match="legal hold"):
            pg_migrate._migrate("postgresql://fake", "tenant-a", str(tmp_path / "rag.db"), 384)
        assert conn.finished == ["rollback"]
        assert not any(s.startswith("INSERT") for s in conn.statements)
    else:
        assert pg_migrate._migrate("postgresql://fake", "tenant-a", str(tmp_path / "rag.db"), 384) == 0
        assert conn.finished == ["commit"]


def test_given_repeated_rows_then_the_rebuilt_text_keeps_every_one(tmp_path):
    text = "\n".join(["Repair line | $100"] * 150)
    store = _sqlite(tmp_path)
    store.add_document("lines.txt", "txt", 10, text, _Embedder())
    assert store.get_document_content("lines.txt").count("Repair line | $100") == 150
    assert store.get_document_content("lines.txt") == text


def test_given_a_vertically_merged_cell_then_its_value_is_on_every_row(tmp_path):
    document = docx.Document()
    table = document.add_table(rows=4, cols=3)
    for row, values in enumerate([("Shop", "Part", "Cost"), ("Ace", "Door", "$10"), ("", "Hood", "$20"),
                                  ("", "Roof", "$30")]):
        for column, value in enumerate(values):
            if value:
                table.cell(row, column).text = value
    table.cell(1, 0).merge(table.cell(3, 0))
    document.save(tmp_path / "m.docx")
    assert DocumentParser.parse(str(tmp_path / "m.docx"), "docx") == (
        "Shop | Part | Cost\n\nAce | Door | $10\n\nAce | Hood | $20\n\nAce | Roof | $30")


def _mixed_lengths(tmp_path):
    store = _sqlite(tmp_path)
    for name in ("odd.txt", "b.txt", "c.txt"):
        store.add_document(name, "txt", 10, f"glass rider {name}", _Embedder())
    with sqlite3.connect(tmp_path / "rag.db") as conn:
        conn.execute("UPDATE child_chunks SET embedding = ? WHERE id = (SELECT min(id) FROM child_chunks)",
                     (np.ones(8, dtype=np.float32).tobytes(),))
        conn.execute("UPDATE documents SET file_size = file_size")
    return _sqlite(tmp_path)


def test_given_two_vector_lengths_then_the_common_one_is_searched_and_the_rest_is_reported(tmp_path, caplog):
    store = _mixed_lengths(tmp_path)
    with caplog.at_level("WARNING", logger="backend.rag_engine"):
        found = store.search_similarity(_Embedder().embed_query("glass"), "glass", use_fts=False)
    assert sorted(m["filename"] for m in found) == ["b.txt", "c.txt"]
    assert "1 of 3" in caplog.text and "odd.txt" not in caplog.text
    store.add_document("odd.txt", "txt", 10, "glass rider again", _Embedder())
    found = store.search_similarity(_Embedder().embed_query("glass"), "glass", use_fts=False)
    assert sorted(m["filename"] for m in found) == ["b.txt", "c.txt", "odd.txt"]


def test_given_a_query_of_another_length_then_the_search_says_so(tmp_path):
    store = _sqlite(tmp_path)
    store.add_document("a.txt", "txt", 10, "glass rider", _Embedder())
    with pytest.raises(ValueError, match="query vector has 768 dimensions"):
        store.search_similarity(np.ones(768, dtype=np.float32), "glass", use_fts=False)


def test_given_a_sample_folder_with_nothing_to_index_then_nothing_is_cleared(ingest_script, monkeypatch, tmp_path):
    script, store = ingest_script
    (tmp_path / "sample_guidelines").mkdir()
    (tmp_path / "sample_guidelines" / "notes.md").write_text("x", encoding="utf-8")
    monkeypatch.setattr(script, "__file__", str(tmp_path / "ingest_all.py"))
    with pytest.raises(SystemExit, match="Nothing was changed"):
        script.ingest_all()
    assert len(store.get_claim_documents("CLM-1")) == 1


def test_given_a_utf16_sample_then_the_demo_ingest_indexes_plain_words(ingest_script, monkeypatch, tmp_path):
    script, store = ingest_script
    (tmp_path / "sample_guidelines").mkdir()
    (tmp_path / "sample_guidelines" / "note.txt").write_bytes("Windshield claim".encode("utf-16"))
    monkeypatch.setattr(script, "__file__", str(tmp_path / "ingest_all.py"))
    monkeypatch.setattr(script, "seed_claim_documents", lambda *a, **k: None)
    script.ingest_all()
    assert store.get_document_content("note.txt") == "Windshield claim"


def _archive(tmp_path, count):
    import gzip
    import hashlib

    from backend import audit_archive
    from backend.pg_state import AUDIT_GENESIS_HASH, audit_event_hash

    previous, hashes, lines = AUDIT_GENESIS_HASH, [], []
    for seq in range(1, count + 1):
        payload = json.dumps({"tenant_id": "t", "n": seq})
        digest = audit_event_hash(previous, payload)
        lines.append(json.dumps({"seq": seq, "recorded_at": "2026-01-01T00:00:00+00:00", "payload": payload,
                                 "prev_hash": previous, "hash": digest}))
        previous = digest
        hashes.append(digest)
    path = tmp_path / f"audit-t-1-{count}.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as out:
        out.write("\n".join(lines) + "\n")
    audit_archive.manifest_path(path).write_text(json.dumps({
        "format": 1, "tenant_id": "t", "first_seq": 1, "through_seq": count, "events": count, "events_before": 0,
        "events_archived": count, "start_hash": AUDIT_GENESIS_HASH, "head_hash": previous,
        "first_recorded_at": "2026-01-01T00:00:00+00:00", "last_recorded_at": "2026-01-01T00:00:00+00:00",
        "archive_name": path.name, "archive_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "created_at": "2026-01-02T00:00:00+00:00"}), encoding="utf-8")
    return path, hashes


@pytest.mark.parametrize("with_archive,right_head,code", [(True, True, 0), (True, False, 1), (False, True, 1)])
def test_given_a_recorded_head_inside_an_archive_then_the_archive_answers(
        tmp_path, monkeypatch, capsys, with_archive, right_head, code):
    from types import SimpleNamespace

    import app_factory
    import config
    from scripts import verify_audit_chain

    path, hashes = _archive(tmp_path, 10)
    sink = SimpleNamespace(
        verify_chain=lambda: {"ok": True, "events": 10, "archived_events": 10, "head_hash": hashes[-1],
                              "first_bad_seq": None, "reason": None},
        hash_at=lambda position: hashes[-1] if position == 10 else None)
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(tenant_id="t"))
    monkeypatch.setattr(app_factory, "_build_state_pool", lambda _settings: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(app_factory, "_build_audit_sink", lambda *_args: sink)
    args = ["--expect-events", "5", "--expect-head", hashes[4] if right_head else "f" * 64]
    assert verify_audit_chain.main(args + (["--archive", str(path)] if with_archive else [])) == code
    printed = json.loads(capsys.readouterr().out)
    if not with_archive:
        assert "--archive" in printed["reason"] and "rewritten" not in printed["reason"]
    elif not right_head:
        assert "rewritten" in printed["reason"] and printed["full_history_verified"] is False


@pytest.mark.parametrize("score", [float("nan"), float("inf"), float("-inf")])
def test_given_a_score_that_is_not_finite_then_both_comparisons_count_it_as_missing(score, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT / "eval"))
    import compare_runs
    import drift_monitor

    rows = [{"id": f"q{i}", "faithfulness": 0.9, "correctness": 0.9} for i in range(6)]
    old = {"summary": {"model": "m", "faithfulness_avg": 0.9}, "results": rows}
    new = {"summary": {"model": "m", "faithfulness_avg": score},
           "results": [{**row, "faithfulness": score} for row in rows]}

    drift = drift_monitor.compare(old, new, "golden")
    assert [f["rule"] for f in drift["regressions"]] == ["missing_metric"]
    assert [n for n in drift["notes"] if n["metric"] == "faithfulness"] == []
    json.dumps(drift, allow_nan=False)

    runs = compare_runs.compare(old, new)
    assert runs["unscored"] == ["faithfulness"] and runs["metrics"]["faithfulness"]["n"] == 0
    json.dumps(runs, allow_nan=False)


@pytest.mark.parametrize("line", [
    "FAILED tests/test_x.py::test_y[a b: c] - AssertionError",
    "ci\tstep\t2026-01-01T00:00:00Z FAILED tests/test_x.py::test_y[a - b] - AssertionError",
    "ERROR tests/test_x.py::test_y[a b] - fixture failed",
    "FAILED tests/test_x.py::test_y",
    "ERROR tests/test_x.py - ImportError: nothing",
    "FAILED tests/test_x.py and then something unreadable",
    "ERROR tests/with space/test_x.py - ImportError: nothing",
    "FAILED tests/with space/test_x.py::test_y[a b] - AssertionError",
])
def test_given_a_summary_line_beside_a_known_flake_then_it_is_novel(tmp_path, monkeypatch, line):
    import io

    from scripts import check_flake

    known = "FAILED tests/test_a.py::test_b - AssertionError: flaky thing"
    registry = tmp_path / "flakes.json"
    registry.write_text(json.dumps({"flakes": [
        {"nodeid": "tests/test_a.py::test_b", "signature": "flaky thing", "reason": "known"}]}), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"ERROR    root:module.py:3 logged\n{known}\n{line}\n"))
    assert check_flake.main(["-", "--registry", str(registry)]) == 1
    result = check_flake.classify(f"{known}\n{line}\n", check_flake.load_registry(registry))
    assert (len(result["known"]), len(result["novel"])) == (1, 1)


def test_given_a_captured_error_log_line_then_it_is_not_a_summary_line():
    from scripts import check_flake

    assert check_flake.extract_failed_nodeids("ERROR    root:module.py:3 logged\n") == []


def _stuck_sources(tmp_path, monkeypatch):
    """A claim with two documents whose source files cannot be removed."""
    from backend.job_store import SqliteJobStore

    store = _sqlite(tmp_path)
    for name in ("a.txt", "b.txt"):
        store.add_document(name, "txt", 10, name, _Embedder(), claim_id="CLM-1")
    _cleanup_failure(store, monkeypatch)
    return store, SqliteJobStore(str(tmp_path / "jobs.db"))


def test_given_source_bytes_that_stay_then_the_purge_carries_on_and_says_so(tmp_path, monkeypatch):
    from backend.claim_purge import purge_claim

    store, jobs = _stuck_sources(tmp_path, monkeypatch)
    result = purge_claim(vector_store=store, job_store=jobs, tenant_id="t", claim_id="CLM-1")
    assert (result.documents_deleted, result.cleanup_failed, result.changed) == (2, 2, False)
    assert store.get_claim_documents("CLM-1") == []


def test_given_source_bytes_that_stay_then_the_retention_run_records_it(tmp_path, monkeypatch):
    expire = importlib.import_module("scripts.expire_documents")
    store, jobs = _stuck_sources(tmp_path, monkeypatch)
    newest = store.claim_document_summary()[0]["newest_uploaded_at"]
    audit = _Audit()
    decision = expire.apply([{"claim_id": "CLM-1", "decision": "expire", "newest_uploaded_at": newest}],
                            vector_store=store, job_store=jobs, legal_holds=None, audit_sink=audit,
                            tenant_id="t", older_than_days=1, subject="test")[0]
    assert decision["decision"] == "expired" and decision["source_cleanup"] == "failed"
    assert [(e["outcome"], e["document_count"], e["source_cleanup"]) for e in audit.events] == [("purged", 2, "failed")]


def test_given_source_bytes_that_stay_then_the_purge_command_records_it(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    import app_factory
    import config
    from scripts import purge_claim

    store, jobs = _stuck_sources(tmp_path, monkeypatch)
    audit = _Audit()
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(tenant_id="t"))
    monkeypatch.setattr(app_factory, "build_dependencies", lambda _settings: SimpleNamespace(
        vector_store=store, job_store=jobs, audit_sink=audit, queue=SimpleNamespace(close=lambda: None)))
    assert purge_claim.main(["--claim-id", "CLM-1", "--yes"]) == 1
    assert "could not be removed" in capsys.readouterr().err
    assert [(e["document_count"], e["source_cleanup"]) for e in audit.events] == [(2, "failed")]


def test_given_a_document_gone_while_the_expiry_is_planned_then_no_upload_in_its_place_is_deleted(tmp_path, monkeypatch):
    expire = importlib.import_module("scripts.expire_documents")
    from backend.job_store import SqliteJobStore

    store = _sqlite(tmp_path)
    store.add_document("a.txt", "txt", 10, "old", _Embedder(), claim_id="CLM-1")
    newest = store.claim_document_summary()[0]["newest_uploaded_at"]
    # Gone when the claim is listed: whatever has the name at delete time is new.
    monkeypatch.setattr(store, "claim_blob_keys", lambda claim_id: {})
    decision = expire.apply([{"claim_id": "CLM-1", "decision": "expire", "newest_uploaded_at": newest}],
                            vector_store=store, job_store=SqliteJobStore(str(tmp_path / "jobs.db")),
                            legal_holds=None, audit_sink=_Audit(), tenant_id="t", older_than_days=1,
                            subject="test")[0]
    assert decision["decision"] == "changed"
    assert [d["filename"] for d in store.get_claim_documents("CLM-1")] == ["a.txt"]


# --- Round 2 of the outside review ---------------------------------------------------


def _place_hold(path):
    path.write_text(json.dumps({"holds": [{"claim_id": "CLM-1", "reason": "litigation"}]}), encoding="utf-8")


def test_given_a_hold_placed_during_the_embedding_then_the_replacement_is_refused(store, tmp_path):
    store.add_document("r.txt", "txt", 10, "evidence", _Embedder(), claim_id="CLM-1")
    path, holds = _holds_that_arrive(tmp_path)
    guard_store(store, holds)

    class _HoldArrives(_Embedder):
        def embed_chunks(self, chunks):
            _place_hold(path)
            return super().embed_chunks(chunks)

    with pytest.raises(LegalHoldError):
        store.add_document("r.txt", "txt", 10, "newer", _HoldArrives(), claim_id="CLM-1")
    assert store.get_document_content("r.txt", "CLM-1") == "evidence"


def _purge_with_a_hold_after_the_first_delete(tmp_path):
    """A claim with two documents, and a hold that arrives when one of them is gone."""
    from backend.job_store import SqliteJobStore

    built = _sqlite(tmp_path)
    for name in ("a.txt", "b.txt"):
        built.add_document(name, "txt", 10, name, _Embedder(), claim_id="CLM-1")
    path, holds = _holds_that_arrive(tmp_path)
    guard_store(built, holds)
    delete = built.delete_document

    def delete_then_hold(filename, claim_id=None, **conditions):
        deleted = delete(filename, claim_id, **conditions)
        _place_hold(path)
        return deleted

    built.delete_document = delete_then_hold
    return built, SqliteJobStore(str(tmp_path / "jobs.db")), holds


def test_given_a_hold_that_stops_a_purge_part_way_then_the_result_says_what_is_gone(tmp_path):
    from backend.claim_purge import purge_claim

    built, jobs, _holds = _purge_with_a_hold_after_the_first_delete(tmp_path)
    result = purge_claim(vector_store=built, job_store=jobs, tenant_id="t", claim_id="CLM-1")
    assert (result.documents_deleted, result.held) == (1, True)
    assert len(built.get_claim_documents("CLM-1")) == 1


def test_given_a_hold_that_stops_a_retention_purge_part_way_then_the_deletion_is_recorded(tmp_path):
    expire = importlib.import_module("scripts.expire_documents")
    built, jobs, holds = _purge_with_a_hold_after_the_first_delete(tmp_path)
    newest, audit = built.claim_document_summary()[0]["newest_uploaded_at"], _Audit()
    decision = expire.apply([{"claim_id": "CLM-1", "decision": "expire", "newest_uploaded_at": newest}],
                            vector_store=built, job_store=jobs, legal_holds=holds, audit_sink=audit,
                            tenant_id="t", older_than_days=1, subject="test")[0]
    assert (decision["decision"], decision["documents_deleted"]) == ("held", 1)
    assert [(e["outcome"], e["document_count"]) for e in audit.events] == [("held", 1)]


def _purge_command(monkeypatch, built, jobs):
    from types import SimpleNamespace

    import app_factory
    import config
    from scripts import purge_claim

    audit = _Audit()
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(tenant_id="t"))
    monkeypatch.setattr(app_factory, "build_dependencies", lambda _settings: SimpleNamespace(
        vector_store=built, job_store=jobs, audit_sink=audit, queue=SimpleNamespace(close=lambda: None)))
    return purge_claim.main(["--claim-id", "CLM-1", "--yes"]), audit


def test_given_a_hold_that_stops_the_purge_command_part_way_then_the_deletion_is_recorded(
        tmp_path, monkeypatch, capsys):
    built, jobs, _holds = _purge_with_a_hold_after_the_first_delete(tmp_path)
    code, audit = _purge_command(monkeypatch, built, jobs)
    assert code == 3 and "legal hold" in capsys.readouterr().err
    assert [(e["outcome"], e["document_count"]) for e in audit.events] == [("held", 1)]


def _purge_with_a_late_upload(tmp_path, late="late.txt"):
    """An upload that starts and finishes once the first document is gone."""
    from backend.ingestion import IngestionService
    from backend.job_store import SqliteJobStore

    built, jobs = _sqlite(tmp_path), SqliteJobStore(str(tmp_path / "jobs.db"))
    service = IngestionService(job_store=jobs)

    def upload(name):
        built.add_document(name, "txt", 10, name, _Embedder(), claim_id="CLM-1")
        return service.record_result(tenant_id="t", filename=name, content=name.encode(), claim_id="CLM-1")

    upload("a.txt")
    delete, uploaded = built.delete_document, []

    def delete_then_upload(*args, **kwargs):
        deleted = delete(*args, **kwargs)
        uploaded.append(upload(late))
        return deleted

    built.delete_document = delete_then_upload
    return built, jobs, uploaded


@pytest.mark.parametrize("late, jobs_deleted", [("late.txt", 1), ("a.txt", 0)])
def test_given_an_upload_that_finishes_during_a_purge_then_its_job_stays_and_the_result_says_changed(
        tmp_path, late, jobs_deleted):
    """"a.txt" is the purged file uploaded again: that upload answers with the job the file already had."""
    from backend.claim_purge import purge_claim

    built, jobs, uploaded = _purge_with_a_late_upload(tmp_path, late)
    result = purge_claim(vector_store=built, job_store=jobs, tenant_id="t", claim_id="CLM-1")
    assert (result.documents_deleted, result.jobs_deleted, result.changed) == (1, jobs_deleted, True)
    assert jobs.get(uploaded[0].job_id, "t").filename == late


def test_given_a_document_replaced_just_before_its_purge_then_the_new_version_and_its_job_stay(tmp_path):
    from backend.claim_purge import purge_claim
    from backend.ingestion import IngestionService
    from backend.job_store import SqliteJobStore

    built, jobs = _sqlite(tmp_path), SqliteJobStore(str(tmp_path / "jobs.db"))
    built.add_document("a.txt", "txt", 10, "a", _Embedder(), claim_id="CLM-1")
    delete = built.delete_document

    def replace_then_delete(*args, **kwargs):
        built.add_document("a.txt", "txt", 10, "newer", _Embedder(), claim_id="CLM-1")
        IngestionService(job_store=jobs).record_result(
            tenant_id="t", filename="a.txt", content=b"newer", claim_id="CLM-1")
        return delete(*args, **kwargs)

    built.delete_document = replace_then_delete
    result = purge_claim(vector_store=built, job_store=jobs, tenant_id="t", claim_id="CLM-1")
    assert (result.documents_deleted, result.jobs_deleted, result.changed) == (0, 0, True)
    assert built.get_document_content("a.txt", "CLM-1") == "newer" and jobs.count_for_claim("t", "CLM-1") == 1


def test_given_an_upload_accepted_during_a_purge_then_its_queued_job_stays(tmp_path):
    from datetime import datetime, timedelta, timezone

    from backend.claim_purge import purge_claim
    from backend.ingestion import IngestionJob, IngestionStatus
    from backend.job_store import SqliteJobStore

    built, jobs = _sqlite(tmp_path), SqliteJobStore(str(tmp_path / "jobs.db"))
    built.add_document("a.txt", "txt", 10, "a", _Embedder(), claim_id="CLM-1")
    # The request took its timestamp before the purge started and stored its job after.
    accepted, delete = datetime.now(timezone.utc) - timedelta(seconds=1), built.delete_document

    def accept_then_delete(*args, **kwargs):
        jobs.create(IngestionJob(job_id="job_late", tenant_id="t", document_id="pending", claim_id="CLM-1",
                                 filename="late.txt", checksum="x", status=IngestionStatus.queued,
                                 created_at=accepted, updated_at=accepted))
        return delete(*args, **kwargs)

    built.delete_document = accept_then_delete
    result = purge_claim(vector_store=built, job_store=jobs, tenant_id="t", claim_id="CLM-1")
    assert (result.documents_deleted, result.jobs_deleted, result.changed) == (1, 0, True)
    assert jobs.get("job_late", "t").status is IngestionStatus.queued


def test_given_a_hold_that_arrives_while_a_legacy_delete_waits_its_turn_then_it_rolls_back(tmp_path, monkeypatch):
    built, conn = _scripted_postgres_store(tmp_path, monkeypatch, {"DELETE FROM documents": (None,)})
    path, holds = _holds_that_arrive(tmp_path)
    guard_store(built, holds)
    execute = conn.execute

    def hold_during_the_wait(sql, params=None):
        if "pg_advisory_xact_lock" in str(sql):
            _place_hold(path)
        return execute(sql, params)

    conn.execute = hold_during_the_wait
    with pytest.raises(LegalHoldError):
        built.delete_document("police.txt", "CLM-1")
    assert conn.finished == ["rollback"]


def test_given_a_holds_file_changed_with_the_same_size_and_time_then_a_fresh_check_still_reads_it(tmp_path):
    path = tmp_path / "holds.json"
    path.write_text('{"holds": ["CLM-2"]}', encoding="utf-8")
    holds, before = LegalHolds(path), path.stat()
    path.write_text('{"holds": ["CLM-1"]}', encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(LegalHoldError):
        holds.ensure_not_held("CLM-1", "delete", fresh=True)


def test_given_an_upload_that_finishes_during_the_purge_command_then_it_is_not_recorded_as_purged(
        tmp_path, monkeypatch, capsys):
    built, jobs, _late = _purge_with_a_late_upload(tmp_path)
    code, audit = _purge_command(monkeypatch, built, jobs)
    assert code == 1 and "added while the purge ran" in capsys.readouterr().err
    assert [(e["outcome"], e["document_count"]) for e in audit.events] == [("partial", 1)]


@pytest.mark.parametrize("lookup", ["claim_blob_keys", "claim_document_summary"])
def test_given_a_claim_that_cannot_be_read_then_the_other_claims_still_expire(tmp_path, monkeypatch, lookup):
    from backend.job_store import SqliteJobStore

    expire = importlib.import_module("scripts.expire_documents")
    built = _sqlite(tmp_path)
    for claim in ("CLM-1", "CLM-2"):
        built.add_document("a.txt", "txt", 10, "old", _Embedder(), claim_id=claim)
    plan = [{"claim_id": row["claim_id"], "decision": "expire", "newest_uploaded_at": row["newest_uploaded_at"]}
            for row in built.claim_document_summary()]
    real, calls = getattr(built, lookup), []

    def fails_once(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise ConnectionError("database down")
        return real(*args, **kwargs)

    monkeypatch.setattr(built, lookup, fails_once)
    decisions = expire.apply(plan, vector_store=built, job_store=SqliteJobStore(str(tmp_path / "jobs.db")),
                             legal_holds=None, audit_sink=_Audit(), tenant_id="t", older_than_days=1, subject="test")
    assert [d["decision"] for d in decisions] == ["error", "expired"]
    assert decisions[0]["error"] == "ConnectionError"


@pytest.mark.parametrize("held", [True, False])
def test_given_holds_kept_per_tenant_then_the_migration_follows_that_tenants_file(tmp_path, monkeypatch, held):
    import pgvector.psycopg
    import psycopg

    import pg_migrate

    _sqlite(tmp_path).add_document("r.txt", "txt", 10, "older copy", _Embedder(), claim_id="CLM-1")
    _place_hold(tmp_path / "acme-holds.json")
    (tmp_path / "tenants.json").write_text(json.dumps({"tenants": {
        "acme": {"legal_holds_file": "acme-holds.json"}, "harbor": {}}}), encoding="utf-8")
    monkeypatch.delenv("LEGAL_HOLDS_FILE", raising=False)
    monkeypatch.setenv("TENANTS_FILE", str(tmp_path / "tenants.json"))
    conn = _MigrationConn()
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(pgvector.psycopg, "register_vector", lambda _conn: None)
    tenant = "acme" if held else "harbor"
    if held:
        with pytest.raises(SystemExit, match="legal hold"):
            pg_migrate._migrate("postgresql://fake", tenant, str(tmp_path / "rag.db"), 384)
        assert conn.finished == ["rollback"]
    else:
        assert pg_migrate._migrate("postgresql://fake", tenant, str(tmp_path / "rag.db"), 384) == 0


def test_given_a_tenant_the_deployment_does_not_list_then_the_migration_writes_nothing(tmp_path, monkeypatch):
    import psycopg

    import pg_migrate

    _sqlite(tmp_path)
    (tmp_path / "tenants.json").write_text(json.dumps({"tenants": {"acme": {}}}), encoding="utf-8")
    monkeypatch.setenv("TENANTS_FILE", str(tmp_path / "tenants.json"))
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: pytest.fail("connected"))
    with pytest.raises(ValueError, match="not a tenant"):
        pg_migrate._migrate("postgresql://fake", "acne", str(tmp_path / "rag.db"), 384)


def test_given_a_sample_folder_that_holds_only_a_directory_then_nothing_is_cleared(ingest_script, monkeypatch, tmp_path):
    script, built = ingest_script
    (tmp_path / "sample_guidelines" / "archive.pdf").mkdir(parents=True)
    monkeypatch.setattr(script, "__file__", str(tmp_path / "ingest_all.py"))
    with pytest.raises(SystemExit, match="Nothing was changed"):
        script.ingest_all()
    assert len(built.get_claim_documents("CLM-1")) == 1


def test_given_a_log_line_about_a_python_file_then_it_is_not_a_failed_test():
    check_flake = importlib.import_module("scripts.check_flake")
    assert check_flake.extract_failed_nodeids("ERROR while loading config.py - missing file") == []


def test_given_a_scope_with_no_vectors_then_a_query_of_another_length_still_says_so(tmp_path):
    built = _sqlite(tmp_path)
    built.add_document("a.txt", "txt", 10, "glass rider", _Embedder(), claim_id="CLM-1")
    with pytest.raises(ValueError, match="query vector has 768 dimensions"):
        built.search_similarity(np.ones(768, dtype=np.float32), "glass", claim_id="CLM-2", use_fts=False)


def test_given_a_legacy_postgres_row_then_deletes_of_its_file_name_take_turns(tmp_path, monkeypatch):
    built, conn = _scripted_postgres_store(tmp_path, monkeypatch, {"DELETE FROM documents": (None,)})
    _source_file(tmp_path, "police.txt")
    assert built.delete_document("police.txt", "CLM-1") is True
    lock, check = (next(i for i, s in enumerate(conn.statements) if s.startswith(start))
                   for start in ("SELECT pg_advisory_xact_lock", "SELECT 1 FROM documents"))
    assert lock < check


@pytest.mark.parametrize("rank", [float("nan"), float("inf")])
def test_given_a_probe_rank_that_is_not_finite_then_it_left_the_top_results(rank):
    from eval import drift_monitor

    def probe(value):
        return {"summary": {"embedding_model": "m"}, "rows": [{"id": "q1", "ranks": {"a.pdf": value}}]}

    report = drift_monitor._compare_probe(probe(2), probe(rank), {"probe_tol": 0.05})
    assert [r["rule"] for r in report["regressions"]] == ["left_top4"]
    json.dumps(report, allow_nan=False)


# --- red-team review of the pull request --------------------------------------


def test_given_a_job_that_finishes_after_the_purge_listed_the_documents_then_its_row_stays(tmp_path):
    from backend.claim_purge import purge_claim
    from backend.ingestion import IngestionService
    from backend.job_store import SqliteJobStore

    built, jobs = _sqlite(tmp_path), SqliteJobStore(str(tmp_path / "jobs.db"))
    IngestionService(job_store=jobs).record_result(tenant_id="t", filename="late.txt", content=b"x", claim_id="CLM-1")
    # Running at the second look only: it started after the first and is finished by the delete.
    looks = iter([0, 1])
    jobs.active_jobs_for_claim = lambda *_: next(looks)
    result = purge_claim(vector_store=built, job_store=jobs, tenant_id="t", claim_id="CLM-1")
    assert (result.jobs_deleted, result.changed, jobs.count_for_claim("t", "CLM-1")) == (0, True, 1)


@pytest.mark.parametrize("documents", [0, 1])
def test_given_a_hold_that_arrives_before_the_job_rows_go_then_they_stay(tmp_path, documents):
    from backend.claim_purge import purge_claim
    from backend.ingestion import IngestionService
    from backend.job_store import SqliteJobStore

    built, jobs = _sqlite(tmp_path), SqliteJobStore(str(tmp_path / "jobs.db"))
    IngestionService(job_store=jobs).record_result(tenant_id="t", filename="a.txt", content=b"x", claim_id="CLM-1")
    for _ in range(documents):
        built.add_document("a.txt", "txt", 10, "a", _Embedder(), claim_id="CLM-1")
    path, holds = _holds_that_arrive(tmp_path)
    guard_store(built, holds)
    count, looks = jobs.active_jobs_for_claim, []

    def count_then_hold(*args):
        looks.append(1)
        if len(looks) == 2:
            _place_hold(path)
        return count(*args)

    jobs.active_jobs_for_claim = count_then_hold
    if documents:
        result = purge_claim(vector_store=built, job_store=jobs, tenant_id="t", claim_id="CLM-1")
        assert (result.documents_deleted, result.jobs_deleted, result.held) == (1, 0, True)
    else:
        with pytest.raises(LegalHoldError):
            purge_claim(vector_store=built, job_store=jobs, tenant_id="t", claim_id="CLM-1")
    assert jobs.count_for_claim("t", "CLM-1") == 1


def test_given_a_holds_file_that_cannot_be_read_then_deletes_and_replacements_are_refused(store, tmp_path):
    store.add_document("r.txt", "txt", 10, "evidence", _Embedder(), claim_id="CLM-1")
    path, holds = _holds_that_arrive(tmp_path)
    guard_store(store, holds)
    path.unlink()
    with pytest.raises(LegalHoldError, match="cannot be read"):
        store.delete_document("r.txt", "CLM-1")
    with pytest.raises(LegalHoldError, match="cannot be read"):
        store.add_document("r.txt", "txt", 10, "newer", _Embedder(), claim_id="CLM-1")
    assert store.get_document_content("r.txt", "CLM-1") == "evidence"
    store.add_document("new.txt", "txt", 10, "a new file replaces nothing", _Embedder(), claim_id="CLM-1")


def test_given_a_hold_placed_while_later_documents_are_migrated_then_nothing_is_committed(tmp_path, monkeypatch):
    import pgvector.psycopg
    import psycopg

    import pg_migrate

    _sqlite(tmp_path).add_document("r.txt", "txt", 10, "older copy", _Embedder(), claim_id="CLM-1")
    path, _holds = _holds_that_arrive(tmp_path)
    monkeypatch.setenv("LEGAL_HOLDS_FILE", str(path))
    monkeypatch.delenv("TENANTS_FILE", raising=False)
    conn = _MigrationConn()
    execute = conn.execute

    def hold_during_the_copy(sql, params=None):
        if "INSERT INTO child_chunks" in str(sql):
            _place_hold(path)
        return execute(sql, params)

    conn.execute = hold_during_the_copy
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(pgvector.psycopg, "register_vector", lambda _conn: None)
    with pytest.raises(SystemExit, match="legal hold"):
        pg_migrate._migrate("postgresql://fake", "tenant-a", str(tmp_path / "rag.db"), 384)
    assert "commit" not in conn.finished


def _docx_with(tmp_path, change):
    from docx.oxml import parse_xml

    namespaces = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
                  'xmlns:v="urn:schemas-microsoft-com:vml"')
    document = docx.Document()
    change(document, lambda xml: parse_xml(xml.replace("<w:p>", f"<w:p {namespaces}>", 1)))
    document.save(tmp_path / "x.docx")
    return DocumentParser.parse(str(tmp_path / "x.docx"), "docx")


def test_given_a_tracked_move_then_the_moved_text_is_read_once(tmp_path):
    def change(document, xml):
        body = document.element.body
        for tag, author in (("moveFrom", "1"), ("moveTo", "2")):
            body.insert(0, xml(f'<w:p><w:{tag} w:id="{author}" w:author="a"><w:r><w:t>Pay $900</w:t></w:r></w:{tag}></w:p>'))

    assert _docx_with(tmp_path, change).count("Pay $900") == 1


def test_given_a_text_box_in_a_merged_cell_then_each_row_reads_it_once(tmp_path):
    def change(document, xml):
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 1).text, table.cell(1, 1).text = "Door", "Hood"
        merged = table.cell(0, 0).merge(table.cell(1, 0))
        merged._tc.append(xml("<w:p><w:r><w:t>Ace</w:t></w:r><w:r><w:pict><v:shape><v:textbox><w:txbxContent>"
                              "<w:p><w:r><w:t>BOXED</w:t></w:r></w:p>"
                              "</w:txbxContent></v:textbox></v:shape></w:pict></w:r></w:p>"))

    text = _docx_with(tmp_path, change)
    assert (text.count("Ace"), text.count("BOXED")) == (2, 2)  # once for each of the two rows


def test_given_a_folder_with_no_text_then_batch_import_keeps_the_existing_records(tmp_path, monkeypatch):
    import ingest_all

    monkeypatch.delenv("LEGAL_HOLDS_FILE", raising=False)
    monkeypatch.delenv("TENANTS_FILE", raising=False)
    folder = tmp_path / "sample_guidelines"
    folder.mkdir()
    (folder / "empty.txt").write_text(" ", encoding="utf-8")
    monkeypatch.setattr(ingest_all, "__file__", str(tmp_path / "ingest_all.py"))
    monkeypatch.setattr(ingest_all, "SQLiteVectorStore", lambda: pytest.fail("the store was opened"))
    with pytest.raises(SystemExit, match="Nothing was changed"):
        ingest_all.ingest_all()


def test_given_a_new_run_that_leaves_questions_out_then_the_lost_verdict_is_reported(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT / "eval"))
    import compare_runs

    rows = [{"id": f"q{i}", "faithfulness": 0.9} for i in range(10)]
    old, new = ({"summary": {"model": "m"}, "results": part} for part in (rows, rows[:4]))
    assert compare_runs.compare(old, new)["unscored"] == ["faithfulness"]


def test_given_a_known_flake_whose_teardown_also_breaks_then_the_error_is_novel():
    from scripts import check_flake

    log = "FAILED tests/test_a.py::test_b - TimeoutError\nERROR tests/test_a.py::test_b - OSError: disk\n"
    registry = [{"nodeid": "tests/test_a.py::test_b", "signature": "TimeoutError", "reason": "slow"}]
    result = check_flake.classify(log, registry)
    assert len(result["known"]) == 1 and [entry["nodeid"] for entry in result["novel"]] == [
        "ERROR tests/test_a.py::test_b"]


@pytest.mark.parametrize("dsn, host", [("hostaddr=192.0.2.10 dbname=x", "192.0.2.10"),
                                       ("host=db.example hostaddr=192.0.2.10 dbname=x", "db.example")])
def test_given_a_dsn_with_an_address_then_the_client_tools_connect_to_it(monkeypatch, dsn, host):
    pytest.importorskip("psycopg")
    from types import SimpleNamespace

    from scripts import restore_drill

    seen = {}
    monkeypatch.setattr(restore_drill.subprocess, "run", lambda command, env, **_: (
        seen.update(command=command, env=env) or SimpleNamespace(returncode=0, stdout=b"")))
    restore_drill._run(["pg_dump", *restore_drill._connection_args(dsn)], password_dsn=dsn)
    assert seen["command"][2] == host and seen["env"]["PGHOSTADDR"] == "192.0.2.10"


@pytest.mark.parametrize("amount", ["$2 billion", "$2 bn", "$14 M", "$3 hundred"])
def test_given_an_amount_with_a_scale_the_tool_does_not_read_then_it_is_not_taken_as_dollars(amount):
    from backend.agentic_router import AgenticRAGRouter

    assert AgenticRAGRouter._amount_after(f"ACV {amount}", "ACV") is None


# --- Second red-team review of the pull request --------------------------------------


@pytest.mark.parametrize("broken", ["file", "link"])
def test_given_one_unreadable_sample_then_batch_import_keeps_the_existing_records(
        ingest_script, monkeypatch, tmp_path, broken):
    script, store = ingest_script
    folder = tmp_path / "sample_guidelines"
    folder.mkdir()
    (folder / "good.txt").write_text("Windshield claims", encoding="utf-8")
    if broken == "file":
        (folder / "broken.pdf").write_bytes(b"not a pdf")
    else:
        (folder / "broken.pdf").symlink_to(tmp_path / "gone.pdf")
    monkeypatch.setattr(script, "__file__", str(tmp_path / "ingest_all.py"))
    with pytest.raises(SystemExit, match="Nothing was changed"):
        script.ingest_all()
    assert len(store.get_claim_documents("CLM-1")) == 1


def test_given_a_claim_then_its_blob_keys_are_the_ones_each_document_has(store):
    for name in ("a.txt", "b.txt"):
        store.add_document(name, "txt", 10, name, _Embedder(), claim_id="CLM-1")
    store.add_document("a.txt", "txt", 10, "other", _Embedder(), claim_id="CLM-2")
    assert store.claim_blob_keys("CLM-1") == {n: store.get_blob_key(n, "CLM-1") for n in ("a.txt", "b.txt")}
    assert store.claim_blob_keys("CLM-3") == {}


@pytest.mark.parametrize("action", ["replace", "delete"])
def test_given_a_hold_that_arrives_during_the_writes_then_the_document_stays(store, tmp_path, monkeypatch, action):
    """The hold is there only for the last check before the commit."""
    from backend import postgres_store, rag_engine

    store.add_document("r.txt", "txt", 10, "evidence", _Embedder(), claim_id="CLM-1")
    checks = []

    def last_check_refuses(*_args):
        checks.append(1)
        if action == "delete" or len(checks) == 2:
            raise LegalHoldError("held")

    for module in (rag_engine, postgres_store):
        monkeypatch.setattr(module, "refuse_replacing_held", last_check_refuses)
        monkeypatch.setattr(module, "refuse_deleting_held", last_check_refuses)
    with pytest.raises(LegalHoldError):
        if action == "delete":
            store.delete_document("r.txt", "CLM-1")
        else:
            store.add_document("r.txt", "txt", 10, "changed", _Embedder(), claim_id="CLM-1")
    assert [chunk["content"] for chunk in store.get_claim_chunks("CLM-1")] == ["evidence"]


def test_given_a_file_replaced_after_its_delete_was_requested_then_the_new_version_stays(tmp_path):
    from backend.ingestion import IngestionService
    from backend.ingestion_worker import IngestionWorker
    from backend.queue import InProcessQueue
    from backend.job_store import SqliteJobStore

    built, jobs, queue = _sqlite(tmp_path), SqliteJobStore(str(tmp_path / "jobs.db")), InProcessQueue()
    built.add_document("a.txt", "txt", 10, "old", _Embedder(), claim_id="CLM-1")
    service = IngestionService(queue=queue, job_store=jobs)
    worker = IngestionWorker(queue=queue, vector_store=built, blob_store=object(), embedding_engine_factory=_Embedder,
                             job_store=jobs)

    def request_delete():
        return service.submit_delete(tenant_id="t", filename="a.txt", claim_id="CLM-1",
                                     storage_key=built.get_blob_key("a.txt", "CLM-1"))

    late = request_delete()
    assert request_delete().job_id == late.job_id
    built.add_document("a.txt", "txt", 10, "new", _Embedder(), claim_id="CLM-1")
    worker.run_once()
    assert jobs.get(late.job_id, "t").status.value == "failed"
    assert [chunk["content"] for chunk in built.get_claim_chunks("CLM-1")] == ["new"]
    # Asked again while a job for a version since replaced is still queued: that is another delete.
    waiting = request_delete()
    built.add_document("a.txt", "txt", 10, "newest", _Embedder(), claim_id="CLM-1")
    assert request_delete().job_id != waiting.job_id
    worker.run_once()
    assert built.get_claim_documents("CLM-1") == []


def test_given_a_document_copied_in_with_an_old_date_then_the_claim_is_not_expired(tmp_path):
    expire, built = importlib.import_module("scripts.expire_documents"), _sqlite(tmp_path)
    from backend.job_store import SqliteJobStore

    built.add_document("a.txt", "txt", 10, "old", _Embedder(), claim_id="CLM-1")
    row = built.claim_document_summary()[0]
    built.add_document("b.txt", "txt", 10, "copied in", _Embedder(), claim_id="CLM-1")
    with sqlite3.connect(tmp_path / "rag.db") as conn:
        conn.execute("UPDATE documents SET uploaded_at = ?", (row["newest_uploaded_at"],))
    decision = expire.apply([{**row, "decision": "expire"}], vector_store=built,
                            job_store=SqliteJobStore(str(tmp_path / "jobs.db")), legal_holds=None, audit_sink=_Audit(),
                            tenant_id="t", older_than_days=1, subject="test")[0]
    assert decision["decision"] == "changed" and len(built.get_claim_documents("CLM-1")) == 2


def test_given_a_paragraph_with_a_tab_stop_then_only_typed_tabs_are_read(tmp_path):
    docx = pytest.importorskip("docx")
    document = docx.Document()
    paragraph = document.add_paragraph("Rate\t$62")
    paragraph.paragraph_format.tab_stops.add_tab_stop(914400)
    document.save(tmp_path / "a.docx")
    assert DocumentParser.parse(str(tmp_path / "a.docx"), "docx").strip("\n") == "Rate\t$62"


def test_given_a_new_run_with_none_of_the_scored_questions_then_the_loss_is_reported(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT / "eval"))
    import compare_runs

    unscored = [{"id": f"u{i}"} for i in range(3)]
    for count in (4, 5):
        scored = [{"id": f"q{i}", "faithfulness": 0.9} for i in range(count)]
        old, new = ({"summary": {"model": "m"}, "results": rows} for rows in (scored + unscored, unscored))
        assert compare_runs.compare(old, new)["unscored"] == ["faithfulness"]


def test_given_a_score_of_true_then_it_is_not_a_score():
    from eval import drift_monitor

    assert not drift_monitor._is_score(True) and drift_monitor._is_score(1)


def test_given_a_failed_doctest_file_then_it_counts_as_a_failed_test():
    from scripts import check_flake

    assert check_flake.extract_failed_nodeids("FAILED docs/guide.txt::guide.txt - DocTestFailure") == [
        "docs/guide.txt::guide.txt"]


def test_given_a_dsn_without_a_host_then_the_tools_use_the_defaults_psycopg_uses():
    pytest.importorskip("psycopg")
    from scripts import restore_drill

    assert restore_drill._connection_args("postgresql:///claims") == []


@pytest.mark.parametrize("text, found", [
    ("The deductible is paid by the insured in full as of today.", True),
    ("The deductible is paid by the insured, in full, already.", True),
    ("The deductible is paid by the insured directly to the shop.", False),
])
def test_given_words_before_the_completion_then_a_payment_claim_is_still_found(text, found):
    from backend.answer_guard import _POLICY_STATEMENT_RE

    assert (_POLICY_STATEMENT_RE.search(text) is None) is found


def test_given_a_loop_with_its_own_event_then_stop_ends_it_too(tmp_path):
    from backend.ingestion_worker import IngestionWorker
    from backend.queue import InProcessQueue

    worker = IngestionWorker(queue=InProcessQueue(), vector_store=None, blob_store=object(), embedding_engine_factory=_Embedder,
                             poll_interval_seconds=0.01)
    thread = threading.Thread(target=worker.run_forever, args=(threading.Event(),), daemon=True)
    thread.start()
    worker.stop()
    thread.join(5)
    assert not thread.is_alive()
