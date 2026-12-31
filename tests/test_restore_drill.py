"""The backup-and-restore drill (scripts/restore_drill.py).

A drill that cannot fail proves nothing, so most of this file damages a restored copy in one
specific way and asserts that exactly the matching check goes red.

The database cases need a real Postgres with pgvector plus the `pg_dump` and `pg_restore`
client tools, and skip unless POSTGRES_DSN is set (the CI `postgres` job sets it). They build
their own source database, so the audit chains other test files break on purpose in the shared
database cannot reach them.
"""

import hashlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from scripts import restore_drill  # noqa: E402

POSTGRES_DSN = os.environ.get("POSTGRES_DSN")
needs_postgres = pytest.mark.skipif(
    not POSTGRES_DSN, reason="POSTGRES_DSN not set; the restore drill needs a reachable Postgres"
)
TENANTS = ("drill-tenant-a", "drill-tenant-b")


def _embed(text: str):
    digest = hashlib.md5(text.encode("utf-8")).digest()  # noqa: S324 -- a test vector, not a security hash
    vec = np.frombuffer(digest * 48, dtype=np.uint8)[:384].astype(np.float32) / 255.0
    vec += np.arange(384, dtype=np.float32) / 10000.0
    return vec / np.linalg.norm(vec)


class _Embedder:
    def embed_chunks(self, chunks):
        return [_embed(chunk) for chunk in chunks]

    def embed_query(self, query):
        return _embed(query)


def _database(dsn: str, name: str) -> str:
    return urlunsplit(urlsplit(dsn)._replace(path=f"/{name}"))


def _admin(statement, *params):
    import psycopg

    with psycopg.connect(_database(POSTGRES_DSN, "postgres"), autocommit=True) as conn:
        return conn.execute(statement, params or None)


def _migrate(dsn: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    previous = os.environ.get("POSTGRES_DSN")
    os.environ["POSTGRES_DSN"] = dsn
    try:
        command.upgrade(cfg, "head")
    finally:
        os.environ["POSTGRES_DSN"] = previous


def _record_events(dsn: str, tenant_id: str, count: int, label: str = "probe") -> None:
    from backend.pg_state import PgStatePool, PostgresAuditSink

    pool = PgStatePool(dsn, tenant_id, max_size=2)
    try:
        sink = PostgresAuditSink(pool)
        for index in range(count):
            sink.record({"event": label, "request_id": f"{label}-{index}", "tenant_id": tenant_id})
    finally:
        pool.close()


def _add_documents(dsn: str, tenant_id: str, storage_dir: Path, names: list[str]) -> None:
    from backend.postgres_store import PostgresVectorStore

    store = PostgresVectorStore(dsn=dsn, tenant_id=tenant_id, storage_dir=str(storage_dir), embedding_dimensions=384)
    try:
        for name in names:
            store.add_document(name, "txt", 40, f"{tenant_id} {name}: labor rate cap and rental limits.", _Embedder())
    finally:
        store.close()


@pytest.fixture(scope="module")
def source_dsn(tmp_path_factory):
    """A migrated database of its own with two tenants' documents and audit events."""
    from psycopg import sql

    name = f"drill_source_{uuid.uuid4().hex[:10]}"
    _admin(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    dsn = _database(POSTGRES_DSN, name)
    try:
        _migrate(dsn)
        storage = tmp_path_factory.mktemp("drill-docs")
        for tenant in TENANTS:
            _add_documents(dsn, tenant, storage / tenant, [f"guideline-{n}.txt" for n in range(3)])
            _record_events(dsn, tenant, 4)
        yield dsn
    finally:
        _admin(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture(scope="module")
def restored_dsn(source_dsn):
    """One restored copy, kept for the module. Tests damage it inside a rolled-back transaction."""
    from psycopg import sql

    name = f"drill_restored_{uuid.uuid4().hex[:10]}"
    result = restore_drill.run(source_dsn, scratch_db=name, keep=True)
    assert result["ok"], [item for item in result["checks"] if not item["ok"]]
    try:
        yield _database(POSTGRES_DSN, name)
    finally:
        _admin(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def live_dsn(source_dsn):
    """A copy of the source that a test may write to, standing in for "the live database later"."""
    from psycopg import sql

    name = f"drill_live_{uuid.uuid4().hex[:10]}"
    _admin(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
        sql.Identifier(name), sql.Identifier(urlsplit(source_dsn).path.lstrip("/"))))
    try:
        yield _database(POSTGRES_DSN, name)
    finally:
        _admin(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _failed(result: dict) -> set[str]:
    return {item["name"] for item in result["checks"] if not item["ok"]}


def _compare_after(source_dsn: str, restored_dsn: str, *damage: str, allow_older: bool = False) -> set[str]:
    """Names of the checks that fail once `damage` has been applied to the restored copy."""
    import psycopg

    with psycopg.connect(source_dsn, autocommit=True) as source, \
            psycopg.connect(restored_dsn, autocommit=True) as restored:
        with restored.transaction(force_rollback=True):
            for statement in damage:
                restored.execute(statement)
            return _failed(restore_drill.compare(source, restored, allow_older=allow_older))


# --------------------------------------------------------------------------- #
# A good restore
# --------------------------------------------------------------------------- #


@needs_postgres
def test_given_a_seeded_database_when_the_drill_runs_then_every_check_passes_and_the_scratch_copy_is_gone(source_dsn):
    result = restore_drill.run(source_dsn)

    assert result["ok"], _failed(result)
    assert result["mode"] == "exact-copy"
    assert result["rows"]["documents"] == 6
    assert result["rows"]["audit_events"] == 8
    assert {tenant: chain["events"] for tenant, chain in result["audit"].items()} == {t: 4 for t in TENANTS}
    assert result["dump_bytes"] > 0
    names = [item["name"] for item in result["checks"]]
    for expected in ("row-level security is enabled and forced on the same tables",
                     "an UPDATE of a restored audit event is rejected",
                     "every tenant's audit chain verifies in the restored copy",
                     "nearest-neighbour queries return the same rows",
                     "the restored vector index answers a query"):
        assert expected in names
    left = _admin("SELECT count(*) FROM pg_database WHERE datname LIKE 'claimsrag_restore_drill_%'").fetchone()[0]
    assert left == 0


@needs_postgres
def test_given_requests_arrive_while_the_drill_runs_then_it_still_compares_one_snapshot(live_dsn, monkeypatch):
    """The dump and the comparison read the same snapshot, so a live database gives no false alarm."""
    real_run = restore_drill._run

    def run_then_write(command, **kwargs):
        real_run(command, **kwargs)
        if "pg_dump" in command:  # an audit event lands after the dump, before the comparison
            _record_events(live_dsn, "drill-tenant-late", 1, label="late")

    monkeypatch.setattr(restore_drill, "_run", run_then_write)
    result = restore_drill.run(live_dsn)

    assert result["ok"], _failed(result)
    assert "drill-tenant-late" not in result["audit"]


@needs_postgres
def test_given_an_untouched_restored_copy_when_compared_then_nothing_fails(source_dsn, restored_dsn):
    assert _compare_after(source_dsn, restored_dsn) == set()


# --------------------------------------------------------------------------- #
# Each kind of damage turns its own check red
# --------------------------------------------------------------------------- #


@needs_postgres
@pytest.mark.parametrize("damage, expected", [
    (["DELETE FROM parent_chunks WHERE id = (SELECT min(id) FROM parent_chunks)"],
     "parent_chunks: rows and content match"),
    (["UPDATE documents SET filename = 'renamed.txt' WHERE id = (SELECT min(id) FROM documents)"],
     "documents: rows and content match"),
    (["ALTER TABLE documents NO FORCE ROW LEVEL SECURITY"],
     "row-level security is enabled and forced on the same tables"),
    (["ALTER TABLE audit_events DISABLE ROW LEVEL SECURITY"],
     "row-level security is enabled and forced on the same tables"),
    (["DROP POLICY tenant_isolation_documents ON documents"], "tenant policies are the same"),
    (["DROP TRIGGER audit_events_no_update_delete ON audit_events"], "triggers are the same and enabled"),
    (["ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_update_delete"],
     "an UPDATE of a restored audit event is rejected"),
    (["ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_update_delete",
      "UPDATE audit_events SET payload = replace(payload, 'probe-1', 'probe-X') WHERE request_id = 'probe-1'"],
     "every tenant's audit chain verifies in the restored copy"),
    (["ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_update_delete",
      "DELETE FROM audit_events WHERE seq = (SELECT max(seq) FROM audit_events WHERE tenant_id = 'drill-tenant-a')"],
     "audit chains end at the same head as in the source"),
    (["DROP INDEX ix_child_chunks_embedding_hnsw"], "indexes are the same"),
    (["ALTER TABLE documents DROP CONSTRAINT documents_effective_range"], "check constraints are the same"),
])
def test_given_a_damaged_restored_copy_then_the_matching_check_fails(source_dsn, restored_dsn, damage, expected):
    assert expected in _compare_after(source_dsn, restored_dsn, *damage)


# --------------------------------------------------------------------------- #
# A copy from an earlier moment (snapshot, point-in-time restore, an old dump file)
# --------------------------------------------------------------------------- #


@needs_postgres
def test_given_the_source_moved_on_then_an_exact_compare_fails_and_an_older_copy_compare_passes(
        live_dsn, restored_dsn, tmp_path):
    _record_events(live_dsn, TENANTS[0], 2, label="after-backup")
    _add_documents(live_dsn, TENANTS[1], tmp_path / "later", ["later.txt"])

    assert "audit chains end at the same head as in the source" in _compare_after(live_dsn, restored_dsn)
    assert _compare_after(live_dsn, restored_dsn, allow_older=True) == set()

    result = restore_drill.run(live_dsn, restored_dsn=restored_dsn, allow_older=True)
    assert result["ok"] and result["mode"] == "older-copy"
    assert result["audit"][TENANTS[0]]["events"] == 4


@needs_postgres
def test_given_an_older_copy_whose_audit_log_was_rewritten_then_the_prefix_check_fails(source_dsn, restored_dsn):
    """A consistent chain is not enough: it has to be the same history the live log starts with."""
    import psycopg

    from backend.pg_state import AUDIT_GENESIS_HASH, audit_event_hash

    with psycopg.connect(restored_dsn, autocommit=True) as conn:
        payload = conn.execute(
            "SELECT payload FROM audit_events WHERE tenant_id = %s ORDER BY seq LIMIT 1", (TENANTS[0],)).fetchone()[0]
    forged = json.dumps({**json.loads(payload), "request_id": "forged"}, sort_keys=True, separators=(",", ":"))
    forged_hash = audit_event_hash(AUDIT_GENESIS_HASH, forged)
    failed = _compare_after(
        source_dsn, restored_dsn,
        "ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_update_delete",
        f"DELETE FROM audit_events WHERE tenant_id = '{TENANTS[0]}' AND seq > "
        f"(SELECT min(seq) FROM audit_events WHERE tenant_id = '{TENANTS[0]}')",
        f"UPDATE audit_events SET payload = '{forged}', hash = '{forged_hash}' WHERE tenant_id = '{TENANTS[0]}'",
        "ALTER TABLE audit_events ENABLE TRIGGER audit_events_no_update_delete",  # cover the tracks
        allow_older=True)

    assert failed == {"each restored audit chain is a prefix of the source chain"}


# --------------------------------------------------------------------------- #
# Audit events that were archived out of the table (scripts/archive_audit_log.py)
# --------------------------------------------------------------------------- #


def _archive_everything(dsn: str, tenant_id: str, out_dir: Path) -> dict:
    """Archives and prunes every event the tenant has right now. Returns the manifest."""
    from datetime import datetime, timedelta, timezone

    from backend import audit_archive
    from backend.pg_state import PgStatePool

    pool = PgStatePool(dsn, tenant_id, max_size=2)
    try:
        manifest = audit_archive.export(pool, datetime.now(timezone.utc) + timedelta(days=1), out_dir)
        audit_archive.prune(pool, out_dir / manifest["archive_name"], min_age_days=0, guard=None)
        return manifest
    finally:
        pool.close()


@needs_postgres
def test_given_archived_audit_events_then_the_drill_verifies_each_chain_from_its_checkpoint(live_dsn, tmp_path):
    _archive_everything(live_dsn, TENANTS[0], tmp_path)
    _record_events(live_dsn, TENANTS[0], 2, label="after-archive")

    result = restore_drill.run(live_dsn)

    assert result["ok"], _failed(result)
    assert result["rows"]["audit_checkpoints"] == 1
    assert result["audit"][TENANTS[0]]["events"] == 6  # four in the archive, two in the table
    assert result["audit"][TENANTS[1]]["events"] == 4


@needs_postgres
def test_given_a_checkpoint_removed_from_a_restored_copy_then_its_chain_no_longer_verifies(live_dsn, tmp_path):
    from psycopg import sql

    _archive_everything(live_dsn, TENANTS[0], tmp_path)
    _record_events(live_dsn, TENANTS[0], 1, label="after-archive")
    name = f"drill_restored_{uuid.uuid4().hex[:10]}"
    assert restore_drill.run(live_dsn, scratch_db=name, keep=True)["ok"]
    try:
        failed = _compare_after(
            live_dsn, _database(POSTGRES_DSN, name),
            "ALTER TABLE audit_checkpoints DISABLE TRIGGER audit_checkpoints_no_update_delete",
            "DELETE FROM audit_checkpoints")
    finally:
        _admin(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))

    assert "every tenant's audit chain verifies in the restored copy" in failed
    assert "audit_checkpoints: rows and content match" in failed


@needs_postgres
def test_given_the_source_archived_since_the_backup_then_an_older_copy_still_matches_at_a_boundary_or_in_the_table(
        live_dsn, restored_dsn, tmp_path):
    """The restored copy holds four events per tenant and no checkpoint."""
    _record_events(live_dsn, TENANTS[1], 2, label="later")
    _archive_everything(live_dsn, TENANTS[0], tmp_path)  # tenant a: the restored head is an archive boundary

    assert _compare_after(live_dsn, restored_dsn, allow_older=True) == set()

    _record_events(live_dsn, TENANTS[0], 2, label="later")  # tenant a: boundary still on record after more events
    assert _compare_after(live_dsn, restored_dsn, allow_older=True) == set()


@needs_postgres
def test_given_the_source_archived_past_the_restored_head_in_one_archive_then_the_prefix_check_cannot_pass(
        live_dsn, restored_dsn, tmp_path):
    """Only the archive files can vouch for a copy that ends inside an archived range."""
    _record_events(live_dsn, TENANTS[0], 2, label="later")
    _archive_everything(live_dsn, TENANTS[0], tmp_path)  # one archive of six: the copy's head (event 4) is inside it

    assert _compare_after(live_dsn, restored_dsn, allow_older=True) == {
        "each restored audit chain is a prefix of the source chain"}


# --------------------------------------------------------------------------- #
# Who may run it, and how it reports
# --------------------------------------------------------------------------- #


@needs_postgres
def test_given_the_application_role_then_the_drill_refuses_instead_of_backing_up_one_tenant(source_dsn, capsys):
    from psycopg import sql

    role, password = f"drill_app_{uuid.uuid4().hex[:8]}", uuid.uuid4().hex
    _admin(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))
    try:
        parts = urlsplit(source_dsn)
        host = parts.hostname + (f":{parts.port}" if parts.port else "")
        app_dsn = urlunsplit(parts._replace(netloc=f"{role}:{password}@{host}"))
        with pytest.raises(RuntimeError, match="cannot read every tenant's rows"):
            restore_drill.run(app_dsn)
        assert restore_drill.main(["--source-dsn", app_dsn]) == 2
        error = capsys.readouterr().err
        assert "BYPASSRLS" in error and password not in error
    finally:
        _admin(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


@needs_postgres
def test_given_a_failing_check_then_the_exit_code_is_one_and_the_check_is_named(live_dsn, restored_dsn, capsys):
    _record_events(live_dsn, "drill-tenant-exit", 1)

    assert restore_drill.main(["--source-dsn", live_dsn, "--restored-dsn", restored_dsn]) == 1
    captured = capsys.readouterr()
    assert "FAILED: audit_events: rows and content match" in captured.err
    assert json.loads(captured.out)["ok"] is False


def test_given_a_password_in_the_dsn_then_it_reaches_the_client_tool_through_the_environment(monkeypatch):
    seen = {}

    def fake_run(command, env, **kwargs):
        seen.update(command=command, env=env)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(restore_drill.subprocess, "run", fake_run)
    dsn = "postgresql://backup:s3cret-value@db.internal:6543/claimsrag"
    restore_drill._run(["pg_dump", *restore_drill._connection_args(dsn), "claimsrag"], password_dsn=dsn)

    assert seen["env"]["PGPASSWORD"] == "s3cret-value"
    assert not any("s3cret-value" in part for part in seen["command"])
    assert seen["command"][1:7] == ["--host", "db.internal", "--port", "6543", "--username", "backup"]


def test_given_a_client_tool_fails_then_the_error_names_the_tool(monkeypatch):
    monkeypatch.setattr(restore_drill.subprocess, "run",
                        lambda command, **kwargs: subprocess.CompletedProcess(command, 1, b"", b"role does not exist"))
    with pytest.raises(RuntimeError, match="pg_restore failed: role does not exist"):
        restore_drill._run(["docker", "exec", "-i", "db", "pg_restore", "x"], password_dsn="postgresql://u@h/db")


def test_given_a_command_override_then_the_tool_runs_through_it(monkeypatch):
    monkeypatch.setenv("PG_DUMP_COMMAND", "docker exec -i -e PGPASSWORD my-postgres pg_dump")
    monkeypatch.delenv("PG_RESTORE_COMMAND", raising=False)

    assert restore_drill._tool("pg_dump") == ["docker", "exec", "-i", "-e", "PGPASSWORD", "my-postgres", "pg_dump"]
    assert restore_drill._tool("pg_restore") == ["pg_restore"]


@needs_postgres
@pytest.mark.parametrize("banner, expected", [
    ("pg_dump (PostgreSQL) 99.1 (Ubuntu 99.1-1)", "is version 99 and the server is version"),
    ("", "was not found"),
])
def test_given_client_tools_of_another_version_then_the_drill_says_so_before_it_dumps(
        source_dsn, monkeypatch, capsys, banner, expected):
    """A newer pg_restore writes settings an older server rejects; the reason must not be a failed restore."""
    real = subprocess.run

    def fake(command, **kwargs):
        if command[-1] == "--version":
            return subprocess.CompletedProcess(command, 0, banner, "")
        return real(command, **kwargs)

    monkeypatch.setattr(restore_drill.subprocess, "run", fake)

    with pytest.raises(RuntimeError, match=expected):
        restore_drill.run(source_dsn)
    assert restore_drill.main(["--source-dsn", source_dsn]) == 2
    assert "COMMAND" in capsys.readouterr().err
    left = _admin("SELECT count(*) FROM pg_database WHERE datname LIKE 'claimsrag_restore_drill_%'").fetchone()[0]
    assert left == 0


def test_given_no_dsn_then_the_command_line_says_what_is_missing(monkeypatch, capsys):
    monkeypatch.delenv("BACKUP_DSN", raising=False)
    monkeypatch.delenv("POSTGRES_DSN", raising=False)
    with pytest.raises(SystemExit) as stopped:
        restore_drill.main([])
    assert stopped.value.code == 2
    assert "--source-dsn" in capsys.readouterr().err


def test_given_an_unreachable_database_then_the_drill_exits_two_without_a_traceback(capsys):
    assert restore_drill.main(["--source-dsn", "postgresql://nobody:pw-not-shown@127.0.0.1:1/none"]) == 2
    error = capsys.readouterr().err
    assert json.loads(error)["ok"] is False
    assert "pw-not-shown" not in error
