"""Archiving and expiring old audit events (backend/audit_archive.py, migration 0005).

The log must stay verifiable end to end after old events leave the database, and nothing here
may become a quiet way to shorten it. These tests need a real Postgres and skip unless
POSTGRES_DSN is set. They build their own database: the shared one holds chains other test
files broke on purpose, and a prune needs to own the table.
"""

import gzip
import hashlib
import json
import os
import sys
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from backend import audit_archive, pg_state  # noqa: E402
from backend.audit_archive import AuditArchiveError, manifest_path  # noqa: E402
from backend.pg_state import AUDIT_GENESIS_HASH, PgStatePool, PostgresAuditSink  # noqa: E402
from config import Settings  # noqa: E402

POSTGRES_DSN = os.environ.get("POSTGRES_DSN")
pytestmark = pytest.mark.skipif(
    not POSTGRES_DSN, reason="POSTGRES_DSN not set; audit archive tests need a reachable Postgres"
)
NOW = datetime.now(timezone.utc)  # the command line uses the real clock, so the tests do too


def _database(name: str) -> str:
    return urlunsplit(urlsplit(POSTGRES_DSN)._replace(path=f"/{name}"))


def _admin(statement, *params):
    import psycopg

    with psycopg.connect(_database("postgres"), autocommit=True) as conn:
        return conn.execute(statement, params or None)


@pytest.fixture(scope="module")
def dsn():
    from alembic import command
    from alembic.config import Config
    from psycopg import sql

    name = f"audit_archive_{uuid.uuid4().hex[:10]}"
    _admin(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    previous = os.environ["POSTGRES_DSN"]
    os.environ["POSTGRES_DSN"] = _database(name)
    try:
        command.upgrade(cfg, "head")
        yield _database(name)
    finally:
        os.environ["POSTGRES_DSN"] = previous
        _admin(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def tenant():
    return f"archive-{uuid.uuid4().hex[:10]}"


@pytest.fixture
def pool(dsn, tenant):
    pool = PgStatePool(dsn, tenant, max_size=3)
    yield pool
    pool.close()


@pytest.fixture
def record(pool, tenant, monkeypatch):
    """record(n, days_ago) appends n events that were recorded `days_ago` days before NOW."""
    sink = PostgresAuditSink(pool)
    counter = iter(range(1, 10_000))

    def _record(count: int, days_ago: int):
        for _ in range(count):
            number = next(counter)
            recorded_at = NOW - timedelta(days=days_ago) + timedelta(seconds=number)
            monkeypatch.setattr(pg_state, "_utcnow", lambda recorded_at=recorded_at: recorded_at)
            sink.record({"event": "probe", "request_id": f"req-{number}", "tenant_id": tenant, "subject": "alice"})
        monkeypatch.setattr(pg_state, "_utcnow", lambda: NOW)

    return _record


def _live(pool) -> int:
    with pool.transaction() as conn:
        return conn.execute("SELECT count(*) AS n FROM audit_events WHERE tenant_id = %s", (pool.tenant_id,)).fetchone()["n"]


def _export(pool, tmp_path, older_than_days: int) -> tuple[Path, dict]:
    manifest = audit_archive.export(pool, NOW - timedelta(days=older_than_days), tmp_path)
    return tmp_path / manifest["archive_name"], manifest


def _rewrite(archive: Path, change) -> None:
    """Rewrites an archive's lines through `change(rows) -> rows` and re-signs the manifest's SHA-256."""
    with gzip.open(archive, "rt", encoding="utf-8") as lines:
        rows = change([json.loads(line) for line in lines])
    with gzip.open(archive, "wt", encoding="utf-8") as out:
        for row in rows:
            out.write(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n")
    manifest = json.loads(manifest_path(archive).read_text(encoding="utf-8"))
    manifest["archive_sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest_path(archive).write_text(json.dumps(manifest), encoding="utf-8")


# --------------------------------------------------------------------------- #
# Export and offline verification
# --------------------------------------------------------------------------- #


def test_given_old_and_recent_events_when_exported_then_only_the_old_ones_are_archived_and_nothing_is_deleted(
        pool, record, tenant, tmp_path):
    record(4, days_ago=800)
    record(3, days_ago=10)

    archive, manifest = _export(pool, tmp_path, older_than_days=365)

    assert manifest["events"] == 4 and manifest["events_before"] == 0 and manifest["events_archived"] == 4
    assert manifest["start_hash"] == AUDIT_GENESIS_HASH
    assert manifest["tenant_id"] == tenant and manifest["archive_name"] == archive.name
    assert _live(pool) == 7
    checked = audit_archive.verify_archive(archive)
    assert checked["ok"], checked["reason"]
    with gzip.open(archive, "rt", encoding="utf-8") as lines:
        rows = [json.loads(line) for line in lines]
    assert [json.loads(row["payload"])["request_id"] for row in rows] == ["req-1", "req-2", "req-3", "req-4"]


def test_given_no_event_old_enough_then_export_writes_nothing(pool, record, tmp_path):
    record(2, days_ago=5)

    assert audit_archive.export(pool, NOW - timedelta(days=365), tmp_path) is None
    assert list(tmp_path.iterdir()) == []


def test_given_an_archive_already_written_then_a_second_export_does_not_overwrite_it(pool, record, tmp_path):
    record(2, days_ago=800)
    archive, _ = _export(pool, tmp_path, 365)
    before = archive.read_bytes()

    with pytest.raises(AuditArchiveError, match="never overwritten"):
        _export(pool, tmp_path, 365)
    assert archive.read_bytes() == before
    assert not list(tmp_path.glob("*.partial"))


def test_given_the_same_events_then_two_exports_are_byte_identical(pool, record, tmp_path):
    record(3, days_ago=800)

    first, _ = _export(pool, tmp_path / "a", 365)
    second, _ = _export(pool, tmp_path / "b", 365)

    assert first.read_bytes() == second.read_bytes()


@pytest.mark.parametrize("change, reason", [
    (lambda rows: [{**rows[0], "payload": rows[0]["payload"].replace("alice", "mallory")}, *rows[1:]],
     "payload does not match hash"),
    (lambda rows: rows[:-1], "event count or sequence range differs"),
    (lambda rows: [rows[0], *rows[2:]], "broken link to previous event"),
    (lambda rows: [rows[1], rows[0], *rows[2:]], "broken link to previous event"),
])
def test_given_an_altered_archive_with_a_matching_checksum_then_verification_still_fails(
        pool, record, tmp_path, change, reason):
    """The SHA-256 only proves the file is the one the manifest describes. The chain proves the content."""
    record(4, days_ago=800)
    archive, _ = _export(pool, tmp_path, 365)
    _rewrite(archive, change)

    checked = audit_archive.verify_archive(archive)

    assert not checked["ok"] and reason in checked["reason"]


def test_given_a_changed_or_missing_file_then_verification_says_which(pool, record, tmp_path):
    record(2, days_ago=800)
    archive, _ = _export(pool, tmp_path, 365)

    archive.write_bytes(archive.read_bytes() + b"x")
    assert "SHA-256" in audit_archive.verify_archive(archive)["reason"]
    archive.unlink()
    assert "missing" in audit_archive.verify_archive(archive)["reason"]
    manifest_path(archive).write_text("{}", encoding="utf-8")
    with pytest.raises(AuditArchiveError, match="not an audit archive manifest"):
        audit_archive.verify_archive(archive)


# --------------------------------------------------------------------------- #
# Prune
# --------------------------------------------------------------------------- #


def test_given_a_verified_archive_when_pruned_then_exactly_its_events_leave_and_the_chain_still_verifies(
        pool, record, tmp_path):
    record(4, days_ago=800)
    record(3, days_ago=10)
    sink = PostgresAuditSink(pool)
    head_before = sink.verify_chain()["head_hash"]
    archive, manifest = _export(pool, tmp_path, 365)

    assert audit_archive.plan_prune(pool, archive, min_age_days=365, now=NOW)["events"] == 4
    assert _live(pool) == 7  # the plan deletes nothing
    audit_archive.prune(pool, archive, min_age_days=365, now=NOW, guard=None)

    assert _live(pool) == 3
    chain = sink.verify_chain()
    assert chain == {"ok": True, "events": 7, "head_hash": head_before, "first_bad_seq": None, "reason": None,
                     "archived_events": 4}
    assert sink.archived_events() == 4
    assert sink.hash_at(4) == manifest["head_hash"]  # where the archive ended
    assert sink.hash_at(7) == head_before
    assert sink.hash_at(2) is None  # inside the archive: answered by the archive file, not the table
    assert sink.hash_at(8) is None


def test_given_a_prune_then_the_table_is_still_append_only_and_the_checkpoint_cannot_be_edited(pool, record, tmp_path):
    import psycopg

    record(2, days_ago=800)
    record(1, days_ago=1)
    archive, _ = _export(pool, tmp_path, 365)
    audit_archive.prune(pool, archive, min_age_days=365, now=NOW, guard=None)

    for statement in ("UPDATE audit_events SET event = 'x' WHERE tenant_id = %s",
                      "DELETE FROM audit_events WHERE tenant_id = %s",
                      "UPDATE audit_checkpoints SET events_archived = 0 WHERE tenant_id = %s",
                      "DELETE FROM audit_checkpoints WHERE tenant_id = %s"):
        with pytest.raises(psycopg.Error, match="append-only"):
            with pool.transaction() as conn:
                conn.execute(statement, (pool.tenant_id,))
    with pool.transaction() as conn:
        enabled = conn.execute(
            "SELECT tgenabled::text AS state FROM pg_trigger WHERE tgname = 'audit_events_no_update_delete'").fetchone()
    assert enabled["state"] == "O"


def test_given_every_event_was_archived_then_the_next_event_chains_from_the_checkpoint(pool, record, tmp_path, tenant):
    record(3, days_ago=800)
    archive, manifest = _export(pool, tmp_path, 365)
    audit_archive.prune(pool, archive, min_age_days=365, now=NOW, guard=None)
    assert _live(pool) == 0

    record(1, days_ago=0)

    with pool.transaction() as conn:
        row = conn.execute("SELECT prev_hash FROM audit_events WHERE tenant_id = %s", (tenant,)).fetchone()
    assert row["prev_hash"] == manifest["head_hash"]
    chain = PostgresAuditSink(pool).verify_chain()
    assert chain["ok"] and chain["events"] == 4 and chain["archived_events"] == 3


def test_given_events_deleted_without_a_checkpoint_then_the_chain_does_not_verify(pool, record, dsn, tenant):
    """The checkpoint is the only sanctioned way out of the table."""
    import psycopg

    record(4, days_ago=800)
    with psycopg.connect(dsn, autocommit=True) as conn, conn.transaction():
        conn.execute("ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_update_delete")
        conn.execute("DELETE FROM audit_events WHERE tenant_id = %s AND seq = "
                     "(SELECT min(seq) FROM audit_events WHERE tenant_id = %s)", (tenant, tenant))
        conn.execute("ALTER TABLE audit_events ENABLE TRIGGER audit_events_no_update_delete")

    chain = PostgresAuditSink(pool).verify_chain()

    assert not chain["ok"] and chain["reason"] == "broken link to previous event"


def test_given_events_newer_than_the_minimum_age_then_prune_refuses(pool, record, tmp_path):
    record(3, days_ago=40)
    archive, _ = _export(pool, tmp_path, 30)

    with pytest.raises(AuditArchiveError, match="keeps events newer than 365"):
        audit_archive.prune(pool, archive, min_age_days=365, now=NOW, guard=None)
    assert _live(pool) == 3
    audit_archive.prune(pool, archive, min_age_days=30, now=NOW, guard=None)
    assert _live(pool) == 0


def test_given_an_archive_that_does_not_verify_then_prune_deletes_nothing(pool, record, tmp_path):
    record(3, days_ago=800)
    archive, _ = _export(pool, tmp_path, 365)
    _rewrite(archive, lambda rows: rows[:-1])

    with pytest.raises(AuditArchiveError, match="does not verify"):
        audit_archive.prune(pool, archive, min_age_days=365, now=NOW, guard=None)
    assert _live(pool) == 3


def test_given_an_archive_already_pruned_then_a_second_prune_refuses(pool, record, tmp_path):
    record(3, days_ago=800)
    record(2, days_ago=700)
    archive, _ = _export(pool, tmp_path, 750)
    audit_archive.prune(pool, archive, min_age_days=365, now=NOW, guard=None)

    with pytest.raises(AuditArchiveError, match="does not start where the live log starts"):
        audit_archive.prune(pool, archive, min_age_days=365, now=NOW, guard=None)
    assert _live(pool) == 2


def test_given_another_tenants_archive_then_prune_refuses(dsn, pool, record, tmp_path):
    record(2, days_ago=800)
    archive, _ = _export(pool, tmp_path, 365)
    other = PgStatePool(dsn, "archive-someone-else", max_size=1)
    try:
        with pytest.raises(AuditArchiveError, match="another tenant"):
            audit_archive.prune(other, archive, min_age_days=365, now=NOW, guard=None)
    finally:
        other.close()
    assert _live(pool) == 2


def test_given_a_live_log_that_was_edited_then_neither_export_nor_prune_goes_ahead(pool, record, dsn, tenant, tmp_path):
    """An archive of a damaged log would launder the damage."""
    import psycopg

    record(3, days_ago=800)
    archive, _ = _export(pool, tmp_path / "good", 365)
    with psycopg.connect(dsn, autocommit=True) as conn, conn.transaction():
        conn.execute("ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_update_delete")
        conn.execute("UPDATE audit_events SET payload = replace(payload, 'alice', 'mallory') WHERE tenant_id = %s "
                     "AND seq = (SELECT min(seq) FROM audit_events WHERE tenant_id = %s)", (tenant, tenant))
        conn.execute("ALTER TABLE audit_events ENABLE TRIGGER audit_events_no_update_delete")

    with pytest.raises(AuditArchiveError, match="does not verify at seq"):
        _export(pool, tmp_path / "bad", 365)
    assert not list((tmp_path / "bad").glob("*"))
    with pytest.raises(AuditArchiveError, match="does not verify at seq"):
        audit_archive.prune(pool, archive, min_age_days=365, now=NOW, guard=None)
    assert _live(pool) == 3


# --------------------------------------------------------------------------- #
# The whole history: archives, then the table
# --------------------------------------------------------------------------- #


def test_given_two_archives_in_a_row_then_they_verify_as_one_history_and_a_gap_is_reported(pool, record, tmp_path):
    record(3, days_ago=900)
    record(2, days_ago=600)
    record(1, days_ago=1)
    first, _ = _export(pool, tmp_path, 800)
    audit_archive.prune(pool, first, min_age_days=365, now=NOW, guard=None)
    second, second_manifest = _export(pool, tmp_path, 400)
    audit_archive.prune(pool, second, min_age_days=365, now=NOW, guard=None)

    history = audit_archive.verify_history([second, first])  # any order
    assert history["ok"] and history["from_first_event"]
    assert history["events_archived"] == 5 and history["head_hash"] == second_manifest["head_hash"]
    assert second_manifest["events_before"] == 3

    only_second = audit_archive.verify_history([second])
    assert only_second["ok"] and not only_second["from_first_event"]

    chain = PostgresAuditSink(pool).verify_chain()
    assert chain["ok"] and chain["events"] == 6 and chain["archived_events"] == 5


def _settings(dsn: str, tenant: str) -> Settings:
    # Vectors in Postgres too, so that the command reads no hold records from a local rag_store.db.
    return replace(Settings(), state_store="postgres", vector_store="postgres", postgres_dsn=dsn, tenant_id=tenant)


def test_given_the_command_line_then_export_verify_and_prune_work_end_to_end(
        dsn, pool, record, tenant, tmp_path, monkeypatch, capsys):
    from scripts import archive_audit_log, verify_audit_chain

    record(3, days_ago=800)
    record(2, days_ago=3)
    monkeypatch.setattr("config.get_settings", lambda: _settings(dsn, tenant))
    monkeypatch.setattr(pg_state, "_utcnow", lambda: datetime.now(timezone.utc))

    assert archive_audit_log.main(["export", "--older-than-days", "365", "--out-dir", str(tmp_path)]) == 0
    exported = json.loads(capsys.readouterr().out)
    archive = tmp_path / exported["archive_name"]
    assert exported["archived"] and not exported["deleted"] and _live(pool) == 5

    assert archive_audit_log.main(["verify", str(archive)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]

    assert archive_audit_log.main(["prune", str(archive)]) == 0  # dry run
    assert json.loads(capsys.readouterr().out)["would_delete_events"] == 3 and _live(pool) == 5

    assert archive_audit_log.main(["prune", str(archive), "--yes"]) == 0
    pruned = json.loads(capsys.readouterr().out)
    assert pruned["pruned"] and pruned["deleted_events"] == 3
    assert pruned["chain"]["ok"] and pruned["chain"]["archived_events"] == 3
    events = PostgresAuditSink(pool).read_events()
    assert events[-1]["event"] == "audit_archive" and events[-1]["archive_sha256"] == exported["archive_sha256"]
    assert _live(pool) == 3  # two recent events and the record of the prune

    assert verify_audit_chain.main(["--archive", str(archive)]) == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["full_history_verified"] and verified["events"] == 6 and verified["archives"] == 1

    assert archive_audit_log.main(["prune", str(archive), "--yes"]) == 1  # already pruned
    assert "does not start where the live log starts" in capsys.readouterr().err


def test_given_every_delete_is_frozen_by_a_legal_hold_then_prune_refuses_and_export_still_works(
        dsn, pool, record, tenant, tmp_path, monkeypatch, capsys):
    from dataclasses import replace

    from scripts import archive_audit_log

    record(3, days_ago=800)
    holds = tmp_path / "holds.json"
    holds.write_text(json.dumps({"hold_everything": True, "holds": []}), encoding="utf-8")
    monkeypatch.setattr("config.get_settings", lambda: replace(_settings(dsn, tenant), legal_holds_file=holds))
    monkeypatch.setattr(pg_state, "_utcnow", lambda: datetime.now(timezone.utc))

    assert archive_audit_log.main(["export", "--older-than-days", "365", "--out-dir", str(tmp_path)]) == 0
    archive = tmp_path / json.loads(capsys.readouterr().out)["archive_name"]

    assert archive_audit_log.main(["prune", str(archive), "--yes"]) == 1
    assert "legal hold" in capsys.readouterr().err
    assert _live(pool) == 3


def test_given_a_hold_on_everything_accepted_before_the_prune_commits_then_no_event_is_deleted(
        dsn, pool, record, tenant, tmp_path, monkeypatch, capsys):
    from contextlib import contextmanager

    from backend.hold_records import PostgresHoldRecords
    from scripts import archive_audit_log

    record(3, days_ago=800)
    archive, _ = _export(pool, tmp_path, 365)
    monkeypatch.setattr("config.get_settings", lambda: _settings(dsn, tenant))
    monkeypatch.setattr(pg_state, "_utcnow", lambda: datetime.now(timezone.utc))
    locked = PostgresHoldRecords.locked

    @contextmanager
    def place_then_lock(records, connection=None):
        with records.changing() as change:
            change.add(claim_id=None, reason="r", placed_by="counsel", recorded_by="operator")
        with locked(records, connection) as conn:
            yield conn

    monkeypatch.setattr(PostgresHoldRecords, "locked", place_then_lock)
    assert archive_audit_log.main(["prune", str(archive), "--yes"]) == 1
    assert "legal hold" in capsys.readouterr().err
    assert _live(pool) == 3


def test_given_a_missing_archive_then_the_chain_check_says_the_history_is_incomplete(
        dsn, pool, record, tenant, tmp_path, monkeypatch, capsys):
    from scripts import verify_audit_chain

    record(2, days_ago=900)
    record(2, days_ago=600)
    first, _ = _export(pool, tmp_path, 800)
    audit_archive.prune(pool, first, min_age_days=365, now=NOW, guard=None)
    second, _ = _export(pool, tmp_path, 400)
    audit_archive.prune(pool, second, min_age_days=365, now=NOW, guard=None)
    monkeypatch.setattr("config.get_settings", lambda: _settings(dsn, tenant))

    assert verify_audit_chain.main([]) == 0  # the live part alone still verifies
    assert json.loads(capsys.readouterr().out)["archived_events"] == 4

    assert verify_audit_chain.main(["--archive", str(first)]) == 1  # the second archive is missing
    assert "do not end where the live log starts" in json.loads(capsys.readouterr().out)["reason"]

    assert verify_audit_chain.main(["--archive", str(second)]) == 0  # verifies, but not from the first event
    assert json.loads(capsys.readouterr().out)["full_history_verified"] is False

    assert verify_audit_chain.main(["--archive", str(first), str(second)]) == 0
    assert json.loads(capsys.readouterr().out)["full_history_verified"] is True


def test_given_the_schema_then_checkpoints_are_tenant_isolated_like_the_audit_log(dsn):
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        flags = conn.execute(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'audit_checkpoints'").fetchone()
        policies = [row[0] for row in conn.execute(
            "SELECT policyname FROM pg_policies WHERE tablename = 'audit_checkpoints'").fetchall()]
        triggers = {row[0] for row in conn.execute(
            "SELECT tgname FROM pg_trigger WHERE tgrelid = 'audit_checkpoints'::regclass AND NOT tgisinternal").fetchall()}
    assert flags == (True, True)
    assert policies == ["tenant_isolation_audit_checkpoints"]
    assert triggers == {"audit_checkpoints_no_update_delete", "audit_checkpoints_no_truncate"}


# --------------------------------------------------------------------------- #
# As production runs it: a table owner that row-level security applies to
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def owner_dsn():
    """A database owned and migrated by a role that is neither superuser nor BYPASSRLS
    (the layout of deploy/stack/init_db.sql)."""
    import psycopg
    from alembic import command
    from alembic.config import Config
    from psycopg import sql

    suffix = uuid.uuid4().hex[:10]
    name, role, password = f"audit_owner_{suffix}", f"audit_owner_{suffix}", uuid.uuid4().hex
    _admin(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOBYPASSRLS").format(
        sql.Identifier(role), sql.Literal(password)))
    _admin(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(name), sql.Identifier(role)))
    with psycopg.connect(_database(name), autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")  # needs a superuser
    parts = urlsplit(_database(name))
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    dsn = urlunsplit(parts._replace(netloc=f"{role}:{password}@{host}"))
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    previous = os.environ["POSTGRES_DSN"]
    os.environ["POSTGRES_DSN"] = dsn
    try:
        command.upgrade(cfg, "head")
        yield dsn
    finally:
        os.environ["POSTGRES_DSN"] = previous
        _admin(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
        _admin(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def test_given_the_application_role_owns_the_table_then_it_prunes_its_own_tenant_and_no_other(
        owner_dsn, tmp_path, monkeypatch):
    mine, theirs = PgStatePool(owner_dsn, "owner-tenant-a", max_size=2), PgStatePool(owner_dsn, "owner-tenant-b", max_size=2)
    try:
        monkeypatch.setattr(pg_state, "_utcnow", lambda: NOW - timedelta(days=800))
        for pool in (mine, theirs):
            for number in range(3):
                PostgresAuditSink(pool).record(
                    {"event": "probe", "request_id": f"req-{number}", "tenant_id": pool.tenant_id})
        monkeypatch.setattr(pg_state, "_utcnow", lambda: NOW)

        archive, manifest = _export(mine, tmp_path, 365)
        assert manifest["events"] == 3  # row-level security hid the other tenant's events from the export
        audit_archive.prune(mine, archive, min_age_days=365, now=NOW, guard=None)

        assert _live(mine) == 0 and _live(theirs) == 3
        assert PostgresAuditSink(mine).verify_chain()["archived_events"] == 3
        other_chain = PostgresAuditSink(theirs).verify_chain()
        assert other_chain["ok"] and other_chain["events"] == 3 and other_chain["archived_events"] == 0
        with theirs.transaction() as conn:  # the other tenant cannot see the checkpoint either
            assert conn.execute("SELECT count(*) AS n FROM audit_checkpoints").fetchone()["n"] == 0
    finally:
        mine.close()
        theirs.close()


def test_given_a_role_that_does_not_own_the_table_then_prune_fails_and_deletes_nothing(owner_dsn, tmp_path, monkeypatch):
    """Disabling the trigger needs the owner. A read-write role cannot use prune as a way to delete."""
    import psycopg
    from psycopg import sql

    role, password = f"audit_writer_{uuid.uuid4().hex[:8]}", uuid.uuid4().hex
    database = urlsplit(owner_dsn).path.lstrip("/")
    _admin(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOBYPASSRLS").format(
        sql.Identifier(role), sql.Literal(password)))
    try:
        with psycopg.connect(_database(database), autocommit=True) as conn:
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}").format(
                sql.Identifier(role)))
            conn.execute(sql.SQL("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {}").format(sql.Identifier(role)))
        parts = urlsplit(_database(database))
        host = parts.hostname + (f":{parts.port}" if parts.port else "")
        pool = PgStatePool(urlunsplit(parts._replace(netloc=f"{role}:{password}@{host}")), "writer-tenant", max_size=2)
        try:
            monkeypatch.setattr(pg_state, "_utcnow", lambda: NOW - timedelta(days=800))
            for number in range(2):
                PostgresAuditSink(pool).record({"event": "probe", "request_id": f"req-{number}", "tenant_id": "writer-tenant"})
            monkeypatch.setattr(pg_state, "_utcnow", lambda: NOW)
            archive, _ = _export(pool, tmp_path, 365)

            with pytest.raises(psycopg.Error, match="must be owner"):
                audit_archive.prune(pool, archive, min_age_days=365, now=NOW, guard=None)
            assert _live(pool) == 2
            assert PostgresAuditSink(pool).verify_chain()["archived_events"] == 0
        finally:
            pool.close()
    finally:
        with psycopg.connect(_database(database), autocommit=True) as conn:
            conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        _admin(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
