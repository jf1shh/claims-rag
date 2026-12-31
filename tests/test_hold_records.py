"""Hold records and the holds lock (backend/hold_records.py): a hold accepted before the commit of a
delete or replacement stops it, and a hold placed after the last check is accepted only once that
commit is done. The holds are placed by a second connection at the exact step, not simulated.
Store cases run against SQLite, and against Postgres when POSTGRES_DSN is set."""
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

from backend.audit import JsonlAuditSink
from backend.claim_purge import purge_claim
from backend.hold_records import HoldRecordsUnavailable, SqliteHoldRecords, records_for
from backend.job_store import SqliteJobStore
from backend.legal_hold import LegalHoldError, LegalHolds, guard_store
from backend.rag_engine import SQLiteVectorStore
from scripts import legal_holds as command
from tests.test_document_currency import (
    POSTGRES_DSN,
    _drop_tenant,
    _Embedder,
    _postgres_store,
    _provision,
    needs_postgres,
    provisioned_dsn,  # noqa: F401 - fixture
)

BY = {"reason": "Litigation, matter 24-0871", "placed_by": "counsel", "recorded_by": "operator"}


def _guarded(store, holds_file=None):
    records = records_for(store)
    records.prepare()
    guard_store(store, LegalHolds(holds_file, records=records))
    return store


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=needs_postgres)])
def store(request, tmp_path):
    if request.param == "sqlite":
        yield _guarded(SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs")))
        return
    dsn = request.getfixturevalue("provisioned_dsn")
    built = _postgres_store(dsn, tmp_path)
    yield _guarded(built)
    _drop_tenant(dsn, built)


def _place(store, claim_id="CLM-1", **details):
    """Places a hold the way the command does, on a connection of its own."""
    with records_for(store).changing() as change:
        return change.add(claim_id=claim_id, **{**BY, **details})


def _release(store, hold):
    with records_for(store).changing() as change:
        change.release(hold.hold_id, released_by="counsel", reason="Matter closed", recorded_by="operator")


def _add(store, filename="r.txt", text="evidence", claim_id="CLM-1"):
    store.add_document(filename, "txt", 10, text, _Embedder(), claim_id=claim_id)


def _texts(store, claim_id="CLM-1"):
    return sorted(chunk["content"] for chunk in store.get_claim_chunks(claim_id))


def _sources(store):
    return sorted(p.name for p in Path(store.storage_dir).rglob("*") if p.is_file())


def _change(store, action):
    if action == "delete":
        return store.delete_document("r.txt", "CLM-1")
    return _add(store, text="changed")


def _is_locked(store):
    """True when a hold cannot be placed at this moment, asked without waiting."""
    records = records_for(store)
    with records._reading() as conn:
        if isinstance(store, SQLiteVectorStore):
            conn.execute("PRAGMA busy_timeout = 0")
            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                return True
            return False
        return not conn.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", (records._key,)).fetchone()[0]


def _before_the_lock(monkeypatch, records, step, on_call=1):
    """Runs `step` when the change has made its writes and is about to take the holds lock."""
    locked, calls = records.locked, []

    @contextmanager
    def step_then_lock(connection=None):
        calls.append(1)
        if len(calls) == on_call:
            step()
        with locked(connection) as conn:
            yield conn

    monkeypatch.setattr(records, "locked", step_then_lock)
    return calls


# --- the gap -----------------------------------------------------------------


@pytest.mark.parametrize("claim_id", ["CLM-1", None])
@pytest.mark.parametrize("action", ["replace", "delete"])
def test_given_a_hold_accepted_after_the_writes_then_the_change_rolls_back(store, monkeypatch, action, claim_id):
    _add(store)
    sources = _sources(store)
    calls = _before_the_lock(monkeypatch, store._legal_holds.records, lambda: _place(store, claim_id))
    with pytest.raises(LegalHoldError, match="legal hold"):
        _change(store, action)
    assert calls and _texts(store) == ["evidence"] and _sources(store) == sources


@pytest.mark.parametrize("action", ["replace", "delete"])
def test_given_a_hold_placed_after_the_last_check_then_it_is_accepted_only_after_the_commit(store, monkeypatch, action):
    _add(store)
    records, seen, placing, about_to_place = store._legal_holds.records, {}, [], threading.Event()
    locked, scope_held = records.locked, records.scope_held
    inside, accepted = [], threading.Event()

    def place():
        about_to_place.set()
        _place(store)
        accepted.set()
        seen["texts_when_accepted"] = _texts(store)

    @contextmanager
    def lock(connection=None):
        with locked(connection) as conn:
            inside.append(1)
            yield conn

    def check_then_place(claim_id, connection=None):
        scope = scope_held(claim_id, connection)
        if inside and not placing:
            placing.append(threading.Thread(target=place))
            placing[0].start()
            assert about_to_place.wait(10)
            seen["waited"] = not accepted.wait(0.4) and _is_locked(store)
        return scope

    monkeypatch.setattr(records, "locked", lock)
    monkeypatch.setattr(records, "scope_held", check_then_place)
    _change(store, action)
    placing[0].join(30)
    assert seen == {"waited": True, "texts_when_accepted": [] if action == "delete" else ["changed"]}
    assert store._legal_holds.is_held("CLM-1")


def test_given_deletes_racing_holds_then_nothing_is_gone_after_a_hold_is_accepted(store):
    outcomes = set()
    for number in range(16):
        claim_id = f"CLM-R{number}"
        _add(store, claim_id=claim_id)
        start, refused = threading.Barrier(2), []

        def delete(claim_id=claim_id, start=start, refused=refused, number=number):
            start.wait()
            time.sleep(0.002 * (number % 4))
            try:
                store.delete_document("r.txt", claim_id)
            except LegalHoldError:
                refused.append(True)

        deleting = threading.Thread(target=delete)
        deleting.start()
        start.wait()
        _place(store, claim_id)
        when_accepted = _texts(store, claim_id)
        deleting.join(30)
        assert _texts(store, claim_id) == when_accepted == (["evidence"] if refused else [])
        outcomes.add(bool(refused))
    assert outcomes  # either order is right; the invariant above holds for both


def test_given_no_hold_then_deletes_and_replacements_work_and_release_allows_them_again(store):
    _add(store)
    _add(store, text="changed")
    hold = _place(store)
    with pytest.raises(LegalHoldError):
        store.delete_document("r.txt", "CLM-1")
    _release(store, hold)
    assert store.delete_document("r.txt", "CLM-1") and _texts(store) == []


def test_given_a_new_document_then_a_hold_does_not_stop_it(store):
    _place(store)
    _add(store)
    assert _texts(store) == ["evidence"]


# --- purge, retention, collector, demo loader --------------------------------


def _claim_with_jobs(store, tmp_path):
    from backend.ingestion import IngestionJob, IngestionStatus

    for name in ("a.txt", "b.txt"):
        _add(store, name, name)
    jobs = SqliteJobStore(str(tmp_path / "jobs.db"))
    now = datetime.now(timezone.utc)
    jobs.create(IngestionJob(job_id="job_1", tenant_id="t", document_id="d", filename="gone.txt", claim_id="CLM-1",
                             checksum="c", status=IngestionStatus.indexed, created_at=now, updated_at=now))
    return jobs


@pytest.mark.parametrize("on_call,deleted", [(1, None), (2, 1), (3, 2)])
def test_given_a_hold_accepted_during_a_purge_then_the_rest_is_kept(store, tmp_path, monkeypatch, on_call, deleted):
    jobs = _claim_with_jobs(store, tmp_path)
    _before_the_lock(monkeypatch, store._legal_holds.records, lambda: _place(store), on_call)
    purge = {"vector_store": store, "job_store": jobs, "tenant_id": "t", "claim_id": "CLM-1"}
    if deleted is None:
        with pytest.raises(LegalHoldError):
            purge_claim(**purge)
    else:
        result = purge_claim(**purge)
        assert (result.held, result.documents_deleted, result.jobs_deleted) == (True, deleted, 0)
    assert len(_texts(store)) == 2 - (deleted or 0) and jobs.count_for_claim("t", "CLM-1") == 1


def test_given_a_hold_accepted_during_a_retention_run_then_only_that_claim_is_kept(store, tmp_path, monkeypatch):
    from scripts import expire_documents

    for claim_id in ("CLM-1", "CLM-2", "CLM-3"):
        _add(store, claim_id=claim_id)
    audit_log = tmp_path / "audit.jsonl"
    common = {"vector_store": store, "job_store": SqliteJobStore(str(tmp_path / "jobs.db")), "tenant_id": "t",
              "legal_holds": store._legal_holds, "older_than_days": 30}
    planned = expire_documents.plan(claims_source=None, now=datetime.now() + timedelta(days=60), **common)
    assert {row["decision"] for row in planned} == {"expire"}
    # Two locks for each claim: its document and its job rows. The third is the second claim's document.
    second = planned[1]["claim_id"]
    _before_the_lock(monkeypatch, store._legal_holds.records, lambda: _place(store, second), 3)
    done = expire_documents.apply(planned, audit_sink=JsonlAuditSink(audit_log), subject="cli:test", **common)
    assert {row["claim_id"]: row["decision"] for row in done} == {
        claim_id: "held" if claim_id == second else "expired" for claim_id in ("CLM-1", "CLM-2", "CLM-3")}
    assert all(_texts(store, claim_id) == (["evidence"] if claim_id == second else [])
               for claim_id in ("CLM-1", "CLM-2", "CLM-3"))


def test_given_a_hold_on_everything_part_way_then_the_collector_keeps_the_remaining_files(store, monkeypatch):
    from scripts.collect_source_garbage import collect

    folder = Path(store.storage_dir) / "versions" / "x"
    folder.mkdir(parents=True)
    for name in ("one.txt", "two.txt"):
        (folder / name).write_text("orphan", encoding="utf-8")
    _before_the_lock(monkeypatch, store._legal_holds.records, lambda: _place(store, None), 2)
    with pytest.raises(LegalHoldError):
        collect(store, apply=True)  # without naming the holds: the store has them
    assert len(_sources(store)) == 1


def test_given_a_store_built_by_hand_then_the_collector_still_finds_its_holds(tmp_path):
    from scripts.collect_source_garbage import collect

    store = SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
    folder = Path(store.storage_dir) / "versions" / "x"
    folder.mkdir(parents=True)
    (folder / "one.txt").write_text("orphan", encoding="utf-8")
    records_for(store).prepare()
    _place(store, None)
    with pytest.raises(LegalHoldError):
        collect(store, apply=True)
    assert _sources(store) == ["one.txt"]


@needs_postgres
def test_given_a_hold_then_the_load_test_seed_does_not_replace_a_document(provisioned_dsn, tmp_path):  # noqa: F811
    from scripts import seed_retrieval_load_corpus

    prefix = f"seed-{uuid.uuid4().hex[:8]}"
    arguments = ["--postgres-dsn", provisioned_dsn, "--count", "1", "--tenants", "1", "--tenant-prefix", prefix]
    store = _postgres_store(provisioned_dsn, tmp_path)
    store.tenant_id = seed_retrieval_load_corpus.tenant_ids(1, prefix=prefix)[0]
    try:
        assert seed_retrieval_load_corpus.main(arguments) == 0
        _place(store, None)
        with pytest.raises(LegalHoldError):
            seed_retrieval_load_corpus.main(arguments)
    finally:
        _drop_tenant(provisioned_dsn, store)


def _demo_ingest(monkeypatch, tmp_path, store):
    """The demo loader on this store, with one sample document of its own."""
    import ingest_all

    (tmp_path / "sample_guidelines").mkdir()
    (tmp_path / "sample_guidelines" / "sample.txt").write_text("a sample", encoding="utf-8")
    monkeypatch.setattr(ingest_all, "__file__", str(tmp_path / "ingest_all.py"))
    monkeypatch.setattr(ingest_all, "SQLiteVectorStore", lambda: store)
    monkeypatch.setattr(ingest_all, "EmbeddingEngine", lambda *a, **k: _Embedder())
    monkeypatch.delenv("LEGAL_HOLDS_FILE", raising=False)
    monkeypatch.delenv("TENANTS_FILE", raising=False)
    return ingest_all


@pytest.mark.parametrize("late", [False, True])
def test_given_a_hold_record_then_the_demo_ingest_clears_nothing(tmp_path, monkeypatch, late):
    store = _guarded(SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs")))
    ingest_all = _demo_ingest(monkeypatch, tmp_path, store)
    _add(store)
    records = records_for(store)
    monkeypatch.setattr(ingest_all, "records_for", lambda _store: records)
    if late:
        _before_the_lock(monkeypatch, records, lambda: _place(store))
    else:
        _place(store, "CLM-OTHER")
    with pytest.raises(SystemExit, match="there is a legal hold"):
        ingest_all.ingest_all()
    assert _texts(store) == ["evidence"]


def test_given_a_hold_placed_while_the_demo_ingest_indexes_then_a_held_document_is_not_replaced(tmp_path, monkeypatch):
    store = SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
    ingest_all = _demo_ingest(monkeypatch, tmp_path, store)

    def upload_and_hold(seeded, _engine):
        _add(seeded)
        _place(seeded)
        _add(seeded, text="the sample of the same name")

    monkeypatch.setattr(ingest_all, "seed_claim_documents", upload_and_hold)
    with pytest.raises(LegalHoldError):
        ingest_all.ingest_all()
    assert _texts(store) == ["evidence"]


# --- file, records, both, neither readable -----------------------------------


def test_given_stores_with_similar_names_then_each_has_its_own_holds_file(tmp_path):
    paths = [SqliteHoldRecords(tmp_path / name).path.name for name in ("claims.db", "claims.sqlite", "claims")]
    assert paths == ["claims.holds.db", "claims.sqlite.holds", "claims.holds"]


@pytest.mark.parametrize("name", ["claims.holds.db", "claims.holds"])
def test_given_a_store_named_like_a_holds_file_then_it_is_refused_and_not_created(tmp_path, name):
    with pytest.raises(ValueError, match="another name"):
        SQLiteVectorStore(db_path=str(tmp_path / name), storage_dir=str(tmp_path / "docs"))
    assert not (tmp_path / name).exists()


@pytest.mark.parametrize("table", ["documents", "Documents"])
def test_given_a_document_store_where_the_holds_file_belongs_then_it_is_not_written_to(tmp_path, table):
    store = SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
    with sqlite3.connect(tmp_path / "rag.holds.db") as conn:
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    conn.close()
    with pytest.raises(HoldRecordsUnavailable, match="document store"):
        records_for(store).prepare()
    with sqlite3.connect(tmp_path / "rag.holds.db") as conn:
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == [(table,)]
    conn.close()


def test_given_a_store_from_before_store_meta_then_its_holds_can_be_set_up(tmp_path):
    with sqlite3.connect(tmp_path / "old.db") as conn:
        conn.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY)")
    conn.close()
    records = SqliteHoldRecords(tmp_path / "old.db")
    records.prepare()
    assert records.recorded() and records.active() == []


@pytest.mark.parametrize("in_file,in_records", [(True, False), (False, True), (True, True), (False, False)])
def test_given_a_hold_in_either_place_then_the_document_is_held(store, tmp_path, in_file, in_records):
    path = tmp_path / "holds.json"
    path.write_text(json.dumps({"holds": ["CLM-1"] if in_file else []}), encoding="utf-8")
    if in_records:
        _place(store)
    holds = LegalHolds(path, records=records_for(store))
    assert holds.is_held("CLM-1") is (in_file or in_records) and not holds.is_held("CLM-2")
    assert not holds.hold_everything
    if in_file or in_records:
        with pytest.raises(LegalHoldError), holds.guarding("delete", "CLM-1"):
            raise AssertionError("the block must not run")


def test_given_a_missing_sqlite_holds_file_then_changes_are_refused_and_it_is_not_made_again(tmp_path):
    from app_factory import build_legal_holds
    from config import Settings

    store = _guarded(SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs")))
    _add(store)
    (tmp_path / "rag.holds.db").unlink()
    for _ in range(2):  # the second time is a restart
        with pytest.raises(LegalHoldError, match="missing"):
            store.delete_document("r.txt", "CLM-1")
        store._legal_holds = build_legal_holds(Settings.from_env({"APP_ENV": "test"}), store)
    assert store._legal_holds.is_held("CLM-1") and not (tmp_path / "rag.holds.db").exists()
    assert _texts(store) == ["evidence"]
    with pytest.raises(HoldRecordsUnavailable):
        _place(store)


def test_given_a_damaged_sqlite_holds_file_then_changes_are_refused(tmp_path):
    store = _guarded(SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs")))
    _add(store)
    (tmp_path / "rag.holds.db").write_bytes(b"not a database" * 100)
    with pytest.raises(LegalHoldError, match="cannot be"):
        store.delete_document("r.txt", "CLM-1")
    assert _texts(store) == ["evidence"]


def test_given_a_holds_lock_that_stays_busy_then_the_delete_rolls_back_and_can_be_retried(tmp_path, monkeypatch):
    from backend import hold_records

    monkeypatch.setattr(hold_records, "_SQLITE_TIMEOUT_SECONDS", 0.05)
    store = _guarded(SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs")))
    _add(store)
    with records_for(store).changing(), pytest.raises(sqlite3.OperationalError, match="locked"):
        store.delete_document("r.txt", "CLM-1")  # not a LegalHoldError, which the worker does not retry
    assert _texts(store) == ["evidence"] and store.delete_document("r.txt", "CLM-1")


def test_given_a_crash_between_the_two_files_then_the_next_start_finishes_the_setup(tmp_path):
    store = SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
    records = SqliteHoldRecords(store.db_path)
    records.prepare()
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DELETE FROM store_meta WHERE key = 'legal_holds_file'")
    conn.close()
    _place(store)
    assert not records.recorded()
    records.prepare()
    assert records.recorded() and records.scope_held("CLM-1") == "claim"


# --- a record is kept --------------------------------------------------------


def test_given_a_record_then_it_can_only_be_released_once(store):
    hold = _place(store)
    _release(store, hold)
    with pytest.raises(ValueError, match="no active hold"):
        _release(store, hold)
    kept = records_for(store).history()
    assert [(h.hold_id, h.reason, h.release_reason) for h in kept] == [(hold.hold_id, BY["reason"], "Matter closed")]
    assert records_for(store).active() == []


@pytest.mark.parametrize("statement", [
    "DELETE FROM legal_holds", "UPDATE legal_holds SET reason = 'other'", "UPDATE legal_holds SET claim_id = NULL",
    "UPDATE legal_holds SET released_at = placed_at, reason = 'other'", "UPDATE legal_holds SET released_at = placed_at",
    "UPDATE legal_holds SET released_at = placed_at, released_by = 'x', release_reason = 'y'",
])
def test_given_a_record_then_the_database_rejects_an_edit(store, statement):
    hold = _place(store)
    records = records_for(store)
    with pytest.raises(Exception, match="legal.hold"), records._reading() as conn:
        records._run(conn, statement)
    assert records.active() == [hold]


# --- Postgres only -----------------------------------------------------------


@needs_postgres
def test_given_two_tenants_then_a_hold_of_one_neither_protects_nor_blocks_the_other(provisioned_dsn, tmp_path):  # noqa: F811
    first, second = (_guarded(_postgres_store(provisioned_dsn, tmp_path / name)) for name in "ab")
    try:
        for store in (first, second):
            _add(store)
        _place(first, None)
        with records_for(first).changing():  # the lock of one tenant does not make the other wait
            assert second.delete_document("r.txt", "CLM-1")
        with pytest.raises(LegalHoldError):
            first.delete_document("r.txt", "CLM-1")
        assert records_for(second).history() == []
    finally:
        for store in (first, second):
            _drop_tenant(provisioned_dsn, store)


@needs_postgres
def test_given_a_stricter_isolation_level_then_the_check_refuses(store):
    if isinstance(store, SQLiteVectorStore):
        pytest.skip("Postgres only")
    conn = store._connect()
    try:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(LegalHoldError, match="READ COMMITTED"), \
                store._legal_holds.guarding("delete", "CLM-1", connection=conn):
            raise AssertionError("the block must not run")
    finally:
        conn.close()


@pytest.fixture
def own_database():
    """A database of its own, migrated by the test."""
    import psycopg
    from psycopg import sql

    def url(name):
        return urlunsplit(urlsplit(POSTGRES_DSN)._replace(path=f"/{name}"))

    name = f"holds_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(url("postgres"), autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    yield url(name)
    with psycopg.connect(url("postgres"), autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@needs_postgres
def test_given_the_migration_has_not_run_then_changes_are_refused_until_it_has(own_database, tmp_path):
    import psycopg

    _provision(own_database)
    with psycopg.connect(own_database, autocommit=True) as conn:
        conn.execute("DROP TABLE legal_holds")
        conn.execute("DROP FUNCTION legal_holds_keep_records()")
        conn.execute("UPDATE alembic_version SET version_num = '0007'")
    store = _guarded(_postgres_store(own_database, tmp_path))
    try:
        _add(store)
        for change in ("delete", "replace"):
            with pytest.raises(LegalHoldError, match="alembic upgrade head"):
                _change(store, change)
        assert store._legal_holds.is_held("CLM-1") and _texts(store) == ["evidence"]
        _provision(own_database)
        assert store.delete_document("r.txt", "CLM-1")
    finally:
        store.close()


@needs_postgres
def test_given_the_application_role_then_a_tenant_sees_and_writes_only_its_own_holds(own_database):
    import psycopg

    _provision(own_database)
    role = f"holds_app_{uuid.uuid4().hex[:8]}"
    insert = ("INSERT INTO legal_holds (hold_id, tenant_id, reason, placed_by, recorded_by, placed_at, source) "
              "VALUES (%s, %s, 'r', 'b', 'u', now(), 'command')")
    with psycopg.connect(own_database, autocommit=True) as conn:
        try:
            conn.execute(f"CREATE ROLE {role} NOLOGIN NOBYPASSRLS")
            conn.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON legal_holds TO {role}")
            conn.execute(f"SET ROLE {role}")
            for tenant in ("a", "b"):
                conn.execute("SELECT set_config('app.tenant_id', %s, false)", (tenant,))
                conn.execute(insert, (f"hold-{tenant}", tenant))
            assert conn.execute("SELECT hold_id FROM legal_holds").fetchall() == [("hold-b",)]
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(insert, ("forged", "a"))
            for statement in ("TRUNCATE legal_holds", "DELETE FROM legal_holds"):
                with pytest.raises(psycopg.errors.IntegrityConstraintViolation):
                    conn.execute(statement)
        finally:
            conn.execute("RESET ROLE")
            conn.execute(f"DROP OWNED BY {role}")
            conn.execute(f"DROP ROLE {role}")


# --- pg_migrate --------------------------------------------------------------


@pytest.fixture
def migration(provisioned_dsn, tmp_path, monkeypatch):  # noqa: F811
    """A SQLite store with three claims that Postgres has already; run() migrates again."""
    import pg_migrate

    monkeypatch.delenv("LEGAL_HOLDS_FILE", raising=False)
    monkeypatch.delenv("TENANTS_FILE", raising=False)
    source = _guarded(SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs")))
    target = _guarded(_postgres_store(provisioned_dsn, tmp_path))
    for claim_id in ("CLM-1", "CLM-2", "CLM-3"):
        _add(source, text="from sqlite", claim_id=claim_id)
        _add(target, text="in postgres", claim_id=claim_id)

    def run():
        return pg_migrate._migrate(provisioned_dsn, target.tenant_id, source.db_path, 384)

    yield source, target, run
    _drop_tenant(provisioned_dsn, target)


@needs_postgres
@pytest.mark.parametrize("held_in", ["postgres", "sqlite"])
def test_given_a_hold_accepted_before_the_migration_commits_then_nothing_is_replaced(migration, monkeypatch, held_in):
    from backend import hold_records

    source, target, run = migration
    calls = []
    # The SQLite lock is the first of the two that the migration takes.
    locked = hold_records.SqliteHoldRecords.locked

    @contextmanager
    def place_then_lock(records, connection=None):
        calls.append(1)
        if len(calls) == 1:
            _place(target if held_in == "postgres" else source, "CLM-2")
        with locked(records, connection) as conn:
            yield conn

    monkeypatch.setattr(hold_records.SqliteHoldRecords, "locked", place_then_lock)
    with pytest.raises(SystemExit, match="CLM-2.*legal hold"):
        run()
    assert calls and [_texts(target, f"CLM-{n}") for n in (1, 2, 3)] == [["in postgres"]] * 3


@needs_postgres
def test_given_sqlite_hold_records_then_the_migration_copies_them_once(migration):
    source, target, run = migration
    released = _place(source, "CLM-OLD")
    _release(source, released)
    active = _place(source, "CLM-NEW")
    assert run() == 0 and run() == 0
    assert records_for(target).history() == records_for(source).history()
    assert records_for(target).active() == [active]
    _add(target, claim_id="CLM-NEW")
    with pytest.raises(LegalHoldError):
        target.delete_document("r.txt", "CLM-NEW")


def _hold_in_sqlite_before_the_last_step(monkeypatch, source, claim_id):
    """Places the hold after the documents are written and before the migration takes its locks."""
    from backend import hold_records

    locked, calls = hold_records.SqliteHoldRecords.locked, []

    @contextmanager
    def place_then_lock(records, connection=None):
        calls.append(1)
        if len(calls) == 1:
            records_for(source).prepare()  # what the command does first
            _place(source, claim_id)
        with locked(records, connection) as conn:
            yield conn

    monkeypatch.setattr(hold_records.SqliteHoldRecords, "locked", place_then_lock)


@needs_postgres
def test_given_a_store_without_a_holds_file_then_its_first_hold_still_stops_the_migration(migration, monkeypatch):
    source, target, run = migration
    records_for(source).path.unlink()
    with sqlite3.connect(source.db_path) as conn:
        conn.execute("DELETE FROM store_meta WHERE key = 'legal_holds_file'")
    conn.close()
    _hold_in_sqlite_before_the_last_step(monkeypatch, source, "CLM-2")
    with pytest.raises(SystemExit, match="CLM-2.*legal hold"):
        run()
    assert _texts(target, "CLM-2") == ["in postgres"]


@needs_postgres
@pytest.mark.parametrize("copy_fails", [False, True])
def test_given_a_hold_on_a_new_document_then_both_arrive_together_or_not_at_all(migration, monkeypatch, copy_fails):
    from backend import hold_records

    source, target, run = migration
    _add(source, text="only in sqlite", claim_id="CLM-NEW")
    _hold_in_sqlite_before_the_last_step(monkeypatch, source, "CLM-NEW")
    if copy_fails:
        copy = hold_records.HoldChange.copy

        def broken(change, hold):
            if isinstance(change._records, hold_records.PostgresHoldRecords):
                raise OSError("connection lost")
            return copy(change, hold)

        monkeypatch.setattr(hold_records.HoldChange, "copy", broken)
        with pytest.raises(OSError):
            run()
        assert _texts(target, "CLM-NEW") == [] and _texts(target) == ["in postgres"]
        return
    assert run() == 0
    assert _texts(target, "CLM-NEW") == ["only in sqlite"]
    with pytest.raises(LegalHoldError):
        target.delete_document("r.txt", "CLM-NEW")


@needs_postgres
def test_given_a_hold_released_only_in_postgres_then_the_migration_stops(migration):
    source, target, run = migration
    hold = _place(source, "CLM-NEW")
    assert run() == 0
    _release(target, hold)
    _add(source, text="only in sqlite", claim_id="CLM-NEW")
    with pytest.raises(SystemExit, match="still active in SQLite.*CLM-NEW"):
        run()
    assert _texts(target, "CLM-NEW") == []
    _release(source, hold)
    assert run() == 0 and _texts(target, "CLM-NEW") == ["only in sqlite"]


@needs_postgres
def test_given_a_store_name_with_a_percent_sign_then_that_store_is_migrated(migration, tmp_path):
    import pg_migrate

    _, target, _ = migration
    named = SQLiteVectorStore(db_path=str(tmp_path / "a%2Db.db"), storage_dir=str(tmp_path / "docs-a"))
    other = SQLiteVectorStore(db_path=str(tmp_path / "a-b.db"), storage_dir=str(tmp_path / "docs-b"))
    _add(named, text="the right store", claim_id="CLM-NEW")
    _add(other, text="another store", claim_id="CLM-NEW")
    assert pg_migrate._migrate(POSTGRES_DSN, target.tenant_id, named.db_path, 384) in (0, 1)
    assert _texts(target, "CLM-NEW") == ["the right store"]


@needs_postgres
def test_given_a_store_link_that_moves_during_the_run_then_one_store_is_migrated(migration, monkeypatch, tmp_path):
    """The holds and the documents must come from the same store."""
    import pg_migrate

    source, target, _ = migration
    other = SQLiteVectorStore(db_path=str(tmp_path / "other.db"), storage_dir=str(tmp_path / "docs-other"))
    _add(source, text="the store the holds were read from", claim_id="CLM-NEW")
    _add(other, text="another store", claim_id="CLM-NEW")
    link = tmp_path / "link.db"
    link.symlink_to(source.db_path)
    copy_holds = pg_migrate._copy_holds

    def copy_then_move(records, target_records):
        copy_holds(records, target_records)
        link.unlink()
        link.symlink_to(other.db_path)

    monkeypatch.setattr(pg_migrate, "_copy_holds", copy_then_move)
    assert pg_migrate._migrate(POSTGRES_DSN, target.tenant_id, str(link), 384) in (0, 1)
    assert Path(link).resolve() == Path(other.db_path)
    assert _texts(target, "CLM-NEW") == ["the store the holds were read from"]


@needs_postgres
def test_given_a_missing_sqlite_holds_file_then_the_migration_does_not_start(migration):
    source, target, run = migration
    records_for(source).path.unlink()
    with pytest.raises(SystemExit, match="nothing was migrated"):
        run()
    assert _texts(target) == ["in postgres"]


# --- the command -------------------------------------------------------------


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=needs_postgres)])
def cli(request, tmp_path, monkeypatch, capsys):
    """run(*arguments) -> (exit code, printed JSON or None, stderr), and the store the command works on."""
    values = {"APP_ENV": "test", "RAG_DB_PATH": str(tmp_path / "rag.db"), "STORED_DOCUMENTS_DIR": str(tmp_path / "docs"),
              "JOBS_DB_PATH": str(tmp_path / "jobs.db"), "AUDIT_LOG_PATH": str(tmp_path / "audit.jsonl"),
              "QUEUE_PROVIDER": "in-process", "SIMULATION_MODE": "true", "VECTOR_STORE": request.param,
              "STATE_STORE": "local", "LEGAL_HOLDS_FILE": str(tmp_path / "holds.json"), "TENANT_ID": "tenant-a"}
    if request.param == "postgres":
        dsn = request.getfixturevalue("provisioned_dsn")
        store = _postgres_store(dsn, tmp_path)
        values.update(TENANT_ID=store.tenant_id, POSTGRES_DSN=dsn)
    else:
        store = SQLiteVectorStore(db_path=values["RAG_DB_PATH"], storage_dir=values["STORED_DOCUMENTS_DIR"])
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("TENANTS_FILE", raising=False)
    (tmp_path / "holds.json").write_text('{"holds": []}', encoding="utf-8")
    _add(store)

    def run(*arguments):
        code = command.main(list(arguments))
        printed = capsys.readouterr()
        return code, json.loads(printed.out) if printed.out.strip() else None, printed.err

    run.store, run.holds_file, run.audit_log = store, tmp_path / "holds.json", tmp_path / "audit.jsonl"
    yield run
    if request.param == "postgres":
        _drop_tenant(dsn, store)


def _events(cli):
    if not cli.audit_log.exists():
        return []
    return [json.loads(line) for line in cli.audit_log.read_text(encoding="utf-8").splitlines()]


PLACE = ("place", "CLM-1", "--reason", "Litigation", "--by", "counsel")


def test_given_place_then_the_hold_counts_and_a_repeat_does_not_add_one(cli):
    code, shown, _ = cli(*PLACE)
    assert (code, shown["accepted"], shown["already_in_force"], shown["documents"]) == (0, True, False, 1)
    code, again, _ = cli(*PLACE)
    assert code == 0 and again["already_in_force"] and again["hold"] == shown["hold"]
    with pytest.raises(LegalHoldError):
        _guarded(cli.store).delete_document("r.txt", "CLM-1")
    events = _events(cli)
    assert [(e["event"], e["outcome"], e["claim_id"], e["decided_by"]) for e in events] == [
        ("legal_hold_change", "placed", "CLM-1", "counsel")]
    assert events[0]["subject"].startswith("cli:")


def test_given_several_holds_on_a_claim_then_release_needs_the_one_that_is_meant(cli):
    first = cli(*PLACE)[1]["hold"]["hold_id"]
    cli("place", "CLM-1", "--reason", "Regulator", "--by", "counsel")
    release = ("release", "CLM-1", "--reason", "Closed", "--by", "counsel")
    code, _, err = cli(*release)
    assert code == 1 and first in err
    code, shown, _ = cli(*release, "--hold-id", first)
    assert code == 0 and shown["other_active_holds_on_it"] == 1
    assert _guarded(cli.store)._legal_holds.is_held("CLM-1")
    assert cli(*release)[0] == 0 and not _guarded(cli.store)._legal_holds.is_held("CLM-1")
    assert cli(*release)[0] == 1
    assert len(cli("list")[1]["holds"]) == 0 and len(cli("list", "--all")[1]["holds"]) == 2


def test_given_everything_then_place_and_release_work_on_the_whole_tenant(cli):
    _add(cli.store, "global.txt", claim_id=None)
    code, shown, _ = cli("place", "--everything", "--reason", "Regulator", "--by", "counsel")
    assert (code, shown["documents"], shown["hold"]["claim_id"]) == (0, 2, None)
    assert _guarded(cli.store)._legal_holds.hold_everything
    assert cli("release", "CLM-1", "--reason", "x", "--by", "y")[0] == 1
    assert cli("release", "--everything", "--reason", "x", "--by", "y")[0] == 0


def test_given_import_file_twice_then_each_hold_is_recorded_once_and_none_is_released(cli):
    cli.holds_file.write_text(json.dumps({"holds": [
        {"claim_id": "CLM-1", "reason": "Litigation", "placed_by": "counsel", "matter": "24-0871"}, "CLM-2"]}), encoding="utf-8")
    assert cli("list")[1]["only_in_file"] == ["CLM-1", "CLM-2"]
    assert sorted(cli("import-file")[1]["added"]) == ["CLM-1", "CLM-2"]
    assert cli("import-file")[1]["added"] == []
    entry = next(h for h in records_for(cli.store).active() if h.claim_id == "CLM-1")
    assert (entry.source, entry.placed_by, json.loads(entry.file_entry)["matter"]) == ("file", "counsel", "24-0871")

    code, _, err = cli("release", "CLM-1", "--reason", "Closed", "--by", "counsel")
    assert code == 0 and "STILL HELD" in err
    cli.holds_file.write_text('{"holds": []}', encoding="utf-8")
    code, shown, err = cli("import-file")
    assert (code, shown["added"], [hold["claim_id"] for hold in shown["recorded_but_not_in_file"]]) == (0, [], ["CLM-2"])
    assert "stay in force" in err and [e["outcome"] for e in _events(cli)] == ["imported", "released"]


def test_given_two_matters_on_one_claim_in_the_file_then_both_are_recorded(cli):
    def write(*matters):
        cli.holds_file.write_text(json.dumps({"holds": [{"claim_id": "CLM-1", "reason": m} for m in matters]}), encoding="utf-8")

    long = "x" * 400
    write(long + "1", long + "2")  # they differ only after the 300 characters a listing shows
    assert cli("import-file")[1]["added"] == ["CLM-1", "CLM-1"]
    for hold in records_for(cli.store).active():
        _release(cli.store, hold)
    write("A")
    assert cli("import-file")[1]["added"] == ["CLM-1"]
    write("B", "C")  # A has left the file, and two matters on one claim came
    assert cli("list")[1]["only_in_file"] == ["CLM-1", "CLM-1"]
    shown = cli("import-file")[1]
    assert shown["added"] == ["CLM-1", "CLM-1"] and [h["reason"] for h in shown["recorded_but_not_in_file"]] == ["A"]
    active = {hold.reason: hold.hold_id for hold in records_for(cli.store).active()}
    assert set(active) == {"A", "B", "C"}
    cli("release", "CLM-1", "--hold-id", active["A"], "--reason", "Closed", "--by", "counsel")
    assert _guarded(cli.store)._legal_holds.is_held("CLM-1")


def test_given_no_holds_file_then_import_does_not_claim_that_a_hold_was_accepted(cli, monkeypatch):
    monkeypatch.delenv("LEGAL_HOLDS_FILE")
    code, shown, err = cli("import-file")
    assert (code, shown["accepted"]) == (2, False) and "no hold was imported" in err
    code, shown, _ = cli("import-file", "--if-configured")
    assert (code, shown["accepted"]) == (0, False)
    if isinstance(cli.store, SQLiteVectorStore):  # the same answer when the hold records cannot be used
        records = records_for(cli.store)
        records.prepare()
        records.path.unlink()
        assert cli("import-file")[0] == 2 and cli("import-file", "--if-configured")[0] == 0


def test_given_a_delete_under_way_then_place_does_not_wait_for_it(tmp_path, monkeypatch, capsys):
    """The SQLite store is locked for the whole of a delete; the command must reach the holds before
    its commit, or it could never stop one."""
    store = _guarded(SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs")))
    _add(store)
    for name, value in {"APP_ENV": "test", "RAG_DB_PATH": store.db_path, "STORED_DOCUMENTS_DIR": store.storage_dir,
                        "JOBS_DB_PATH": str(tmp_path / "jobs.db"), "AUDIT_LOG_PATH": str(tmp_path / "audit.jsonl"),
                        "VECTOR_STORE": "sqlite", "STATE_STORE": "local", "TENANT_ID": "tenant-a"}.items():
        monkeypatch.setenv(name, value)
    for name in ("LEGAL_HOLDS_FILE", "TENANTS_FILE"):
        monkeypatch.delenv(name, raising=False)
    codes = []
    _before_the_lock(monkeypatch, store._legal_holds.records, lambda: codes.append(command.main(list(PLACE))))
    started = time.monotonic()
    with pytest.raises(LegalHoldError):
        store.delete_document("r.txt", "CLM-1")
    assert codes == [0] and time.monotonic() - started < 10 and _texts(store) == ["evidence"]
    assert json.loads(capsys.readouterr().out)["documents"] == 1


def test_given_a_broken_holds_file_then_place_still_works_and_import_does_not(cli):
    cli.holds_file.write_text("{", encoding="utf-8")
    assert cli("import-file")[0] == 1 and records_for(cli.store).active() == []
    assert cli(*PLACE)[0] == 0
    code, shown, _ = cli("list")
    assert code == 1 and "file_error" in shown and len(shown["holds"]) == 1


def test_given_an_audit_log_that_fails_then_the_hold_stands_and_the_operator_is_told(cli, monkeypatch):
    import app_factory

    def broken(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(app_factory, "_build_audit_sink", broken)
    code, shown, err = cli(*PLACE)
    assert code == 0 and shown["accepted"] and "audit event was not written" in err


def test_given_records_that_cannot_be_written_then_place_does_not_claim_success(cli, monkeypatch):
    from backend import hold_records

    def broken(*_args, **_kwargs):
        raise HoldRecordsUnavailable("down")

    monkeypatch.setattr(hold_records.HoldChange, "add", broken)
    code, shown, err = cli(*PLACE)
    assert code == 1 and shown is None and "FAILED" in err and records_for(cli.store).active() == []


@pytest.mark.parametrize("arguments", [
    ("place", "--reason", "r", "--by", "b"), ("place", "CLM-1", "--everything", "--reason", "r", "--by", "b"),
    ("place", "CLM-1", "--reason", " ", "--by", "b"), ("place", " CLM-1", "--reason", "r", "--by", "b"),
    ("place", "CLM/1", "--reason", "r", "--by", "b"), ("place", "CLM-1", "--reason", "r"),
])
def test_given_incomplete_arguments_then_nothing_is_placed(arguments, capsys):
    with pytest.raises(SystemExit) as stopped:
        command.main(list(arguments))
    assert stopped.value.code == 2


def test_given_several_tenants_and_none_named_then_the_command_does_not_guess(monkeypatch, capsys):
    from types import SimpleNamespace

    monkeypatch.setattr("config.get_settings", lambda: SimpleNamespace(tenant_ids=("a", "b")))
    monkeypatch.delenv("TENANT_ID", raising=False)
    assert command.main(["list"]) == 2 and "TENANT_ID" in capsys.readouterr().err


@pytest.mark.parametrize("arguments,allowed", [(["import-file"], True), (["list", "--all"], True),
                                               (["place", "CLM-1"], False), (["release", "CLM-1"], False), ([], False)])
def test_given_for_each_tenant_then_only_import_and_list_run(monkeypatch, arguments, allowed):
    from types import SimpleNamespace

    from scripts import for_each_tenant

    ran = []
    monkeypatch.setattr("config.get_settings", lambda: SimpleNamespace(tenant_ids=("a", "b")))
    monkeypatch.setattr(for_each_tenant.subprocess, "run", lambda *a, **k: ran.append(a) or SimpleNamespace(returncode=0))
    assert for_each_tenant.main(["legal_holds.py", *arguments]) == (0 if allowed else 2)
    assert len(ran) == (2 if allowed else 0)
