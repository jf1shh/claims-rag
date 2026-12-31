"""Shared operational state in Postgres (STATE_STORE=postgres, migration 0004).

Most cases need a real database and skip unless POSTGRES_DSN is set (the CI
`postgres` job sets it). The rate limiter's database-outage fallback and the
config/factory wiring need no database and run everywhere.

Each test uses its own tenant id, because `audit_events` is append-only and
cannot be cleaned between tests.
"""

import json
import os
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from backend.ingestion import IngestionJob, IngestionStatus  # noqa: E402
from backend.pg_state import (  # noqa: E402
    AUDIT_GENESIS_HASH,
    PgStatePool,
    PostgresAuditSink,
    PostgresJobStore,
    PostgresRateLimiter,
    audit_event_hash,
)
from backend.rate_limit import RateLimitExceeded  # noqa: E402
from config import Settings  # noqa: E402

POSTGRES_DSN = os.environ.get("POSTGRES_DSN")
needs_postgres = pytest.mark.skipif(
    not POSTGRES_DSN, reason="POSTGRES_DSN not set; shared-state tests need a reachable Postgres"
)


@pytest.fixture(scope="module")
def dsn():
    """Runs `alembic upgrade head` once, so migration 0004 is itself exercised."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    command.upgrade(cfg, "head")
    return POSTGRES_DSN


@pytest.fixture
def tenant():
    return f"test-state-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def make_pool(dsn):
    """Builds pools that are closed at teardown. Each call is one "replica"."""
    pools = []

    def _make(tenant_id):
        pool = PgStatePool(dsn, tenant_id, max_size=4)
        pools.append(pool)
        return pool

    yield _make
    for pool in pools:
        pool.close()


def _job(tenant_id, job_id=None, status=IngestionStatus.queued, **overrides):
    now = datetime.now(timezone.utc)
    fields = dict(
        job_id=job_id or f"job_{uuid.uuid4().hex[:12]}",
        tenant_id=tenant_id,
        document_id="pending_x",
        claim_id=None,
        filename="labor.txt",
        checksum="sha256:deadbeef",
        idempotency_key=None,
        status=status,
        created_at=now,
        updated_at=now,
    )
    fields.update(overrides)
    return IngestionJob(**fields)


# --------------------------------------------------------------------------- #
# Job store
# --------------------------------------------------------------------------- #


@needs_postgres
def test_given_job_created_on_one_replica_then_another_replica_reads_it(make_pool, tenant):
    replica_a = PostgresJobStore(make_pool(tenant))
    replica_b = PostgresJobStore(make_pool(tenant))
    created = replica_a.create(_job(tenant, job_id="job_shared"))
    seen = replica_b.get("job_shared", tenant)
    assert seen == created
    assert seen.status is IngestionStatus.queued
    assert seen.created_at.tzinfo is not None


@needs_postgres
def test_given_missing_job_when_get_then_key_error(make_pool, tenant):
    with pytest.raises(KeyError):
        PostgresJobStore(make_pool(tenant)).get("job_nope", tenant)


@needs_postgres
def test_given_job_of_another_tenant_then_it_reads_as_missing_and_its_id_stays_free(make_pool, tenant):
    owner = PostgresJobStore(make_pool(tenant))
    job = owner.create(_job(tenant, job_id="job_same_id", filename="owner.txt"))
    other_tenant = f"{tenant}-other"
    other = PostgresJobStore(make_pool(other_tenant))
    # Same error as a job that does not exist: no cross-tenant existence oracle.
    with pytest.raises(KeyError):
        other.get(job.job_id, other_tenant)
    with pytest.raises(KeyError):
        other.update(job.job_id, other_tenant, progress=99)
    with pytest.raises(KeyError):
        other.claim(job.job_id, other_tenant, "worker-x", 60)
    # The other tenant can use the same id for its own job without touching the owner's.
    mine = other.create(_job(other_tenant, job_id="job_same_id", filename="other.txt"))
    assert mine.filename == "other.txt"
    assert owner.get("job_same_id", tenant).filename == "owner.txt"
    assert owner.get("job_same_id", tenant).progress == 0


@needs_postgres
def test_given_replayed_create_then_existing_row_is_returned_unchanged(make_pool, tenant):
    store = PostgresJobStore(make_pool(tenant))
    first = store.create(_job(tenant, job_id="job_replay", filename="first.txt"))
    again = store.create(_job(tenant, job_id="job_replay", filename="second.txt"))
    assert again.filename == "first.txt"
    assert again == first


@needs_postgres
def test_given_same_dedupe_key_twice_then_newest_job_is_found(make_pool, tenant):
    store = PostgresJobStore(make_pool(tenant))
    now = datetime.now(timezone.utc)
    store.create(_job(tenant, job_id="job_old", idempotency_key="k1", created_at=now - timedelta(hours=1)))
    store.create(_job(tenant, job_id="job_new", idempotency_key="k1", created_at=now))
    assert store.find_by_dedupe_key(tenant, "k1").job_id == "job_new"
    assert store.find_by_dedupe_key(tenant, "missing") is None


@needs_postgres
def test_given_a_key_prefix_then_the_newest_job_of_that_exact_prefix_is_returned(make_pool, tenant):
    store = PostgresJobStore(make_pool(tenant))
    now = datetime.now(timezone.utc)
    for job_id, key, age in (
        ("job_old", "s3:inbound/global/a_1.txt:e1", 3),
        ("job_new", "s3:inbound/global/a_1.txt:e2", 2),
        ("job_longer_name", "s3:inbound/global/a_1.txt:x:e3", 1),
        ("job_wildcard", "s3:inbound/global/ab1.txt:e4", 0),
    ):
        store.create(_job(tenant, job_id=job_id, idempotency_key=key, created_at=now - timedelta(hours=age)))
    assert store.find_latest_by_dedupe_prefix(tenant, "s3:inbound/global/a_1.txt:").job_id == "job_new"
    assert store.find_latest_by_dedupe_prefix(tenant, "s3:inbound/global/missing:") is None


@needs_postgres
def test_given_job_states_when_failing_only_if_unclaimed_then_only_a_free_queued_job_changes(make_pool, tenant):
    store = PostgresJobStore(make_pool(tenant))
    for job_id in ("job_free", "job_live", "job_lapsed", "job_own"):
        store.create(_job(tenant, job_id=job_id))
    store.create(_job(tenant, job_id="job_done", status=IngestionStatus.indexed))
    store.claim("job_live", tenant, "other", 120)
    store.claim("job_lapsed", tenant, "other", 120, now=datetime.now(timezone.utc) - timedelta(hours=1))
    store.claim("job_own", tenant, "me", 120)

    changed = [store.fail_if_unclaimed(job_id, tenant, "CODE", "why", 120, claim_token="me")
               for job_id in ("job_free", "job_live", "job_lapsed", "job_own", "job_done")]

    assert changed == [True, False, True, True, False]
    assert store.fail_if_unclaimed("job_live", tenant, "CODE", "why", 120) is False  # no token of its own
    assert store.get("job_live", tenant).status is IngestionStatus.queued
    assert store.get("job_free", tenant).error_code == "CODE"


@needs_postgres
def test_given_update_then_fields_change_and_unknown_fields_are_rejected(make_pool, tenant):
    store = PostgresJobStore(make_pool(tenant))
    job = store.create(_job(tenant))
    updated = store.update(job.job_id, tenant, status=IngestionStatus.embedding, progress=60, retry_count=1)
    assert updated.status is IngestionStatus.embedding
    assert updated.progress == 60
    assert updated.retry_count == 1
    assert updated.updated_at >= job.updated_at
    with pytest.raises(ValueError, match="non-updatable"):
        store.update(job.job_id, tenant, filename="renamed.txt")
    with pytest.raises(KeyError):
        store.update("job_nope", tenant, progress=1)


@needs_postgres
def test_given_claim_then_lease_token_and_terminal_rules_hold(make_pool, tenant):
    store = PostgresJobStore(make_pool(tenant))
    job = store.create(_job(tenant))
    t0 = datetime.now(timezone.utc)
    assert store.claim(job.job_id, tenant, "worker-a", 60, now=t0) == "claimed"
    # A different worker is held while the lease is live...
    assert store.claim(job.job_id, tenant, "worker-b", 60, now=t0 + timedelta(seconds=10)) == "held"
    # ...the holder renews...
    assert store.claim(job.job_id, tenant, "worker-a", 60, now=t0 + timedelta(seconds=20)) == "claimed"
    # ...and the other worker takes over once the renewed lease lapses.
    assert store.claim(job.job_id, tenant, "worker-b", 60, now=t0 + timedelta(seconds=90)) == "claimed"
    store.update(job.job_id, tenant, status=IngestionStatus.indexed)
    assert store.claim(job.job_id, tenant, "worker-c", 60, now=t0 + timedelta(hours=1)) == "duplicate"
    with pytest.raises(KeyError):
        store.claim("job_nope", tenant, "worker-a", 60)


@needs_postgres
def test_given_eight_workers_race_for_one_job_then_exactly_one_claims_it(make_pool, tenant):
    pool = make_pool(tenant)
    store = PostgresJobStore(pool)
    job = store.create(_job(tenant))
    barrier = threading.Barrier(8)

    def attempt(n):
        barrier.wait(timeout=10)
        return PostgresJobStore(pool).claim(job.job_id, tenant, f"worker-{n}", 300)

    with ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = list(executor.map(attempt, range(8)))
    assert outcomes.count("claimed") == 1
    assert outcomes.count("held") == 7


@needs_postgres
def test_given_claim_purge_helpers_then_counts_scrub_and_delete_are_scoped(make_pool, tenant):
    store = PostgresJobStore(make_pool(tenant))
    store.create(_job(tenant, job_id="c1_done", claim_id="#2026-1", status=IngestionStatus.indexed, filename="a.pdf"))
    store.create(_job(tenant, job_id="c1_live", claim_id="#2026-1", status=IngestionStatus.embedding, filename="b.pdf"))
    store.create(_job(tenant, job_id="c2_done", claim_id="#2026-2", status=IngestionStatus.indexed, filename="a.pdf"))
    store.create(_job(tenant, job_id="global", claim_id=None, status=IngestionStatus.indexed, filename="a.pdf"))

    assert store.count_for_claim(tenant, "#2026-1") == 2
    assert store.active_jobs_for_claim(tenant, "#2026-1") == 1
    assert store.active_jobs_for_claim(tenant, "#2026-2") == 0

    # Scrub is scoped by (claim, filename); NULL claim means global scope only.
    assert store.scrub_document(tenant, None, "a.pdf") == 1
    scrubbed = store.get("global", tenant)
    assert scrubbed.filename == "[deleted]"
    assert scrubbed.checksum is None
    assert store.get("c2_done", tenant).filename == "a.pdf"

    # A purge keeps what is still running and the jobs of files that are still there.
    now = datetime.now(timezone.utc)
    assert store.delete_for_claim(tenant, "#2026-1", finished_by=now, keep_files=["a.pdf"]) == 0
    assert store.delete_for_claim(tenant, "#2026-1", finished_by=now) == 1
    assert store.delete_for_claim(tenant, "#2026-1") == 1
    assert store.count_for_claim(tenant, "#2026-1") == 0
    assert store.count_for_claim(tenant, "#2026-2") == 1


@needs_postgres
def test_given_retention_sweep_then_only_old_terminal_jobs_are_deleted(make_pool, tenant):
    store = PostgresJobStore(make_pool(tenant))
    old = datetime.now(timezone.utc) - timedelta(days=40)
    store.create(_job(tenant, job_id="old_done", status=IngestionStatus.indexed, updated_at=old))
    store.create(_job(tenant, job_id="old_live", status=IngestionStatus.parsing, updated_at=old))
    store.create(_job(tenant, job_id="new_done", status=IngestionStatus.indexed))
    assert store.sweep_terminal(tenant, datetime.now(timezone.utc) - timedelta(days=30)) == 1
    with pytest.raises(KeyError):
        store.get("old_done", tenant)
    assert store.get("old_live", tenant).status is IngestionStatus.parsing
    assert store.get("new_done", tenant).status is IngestionStatus.indexed


# --------------------------------------------------------------------------- #
# Rate limiter
# --------------------------------------------------------------------------- #


@needs_postgres
def test_given_two_replicas_then_they_enforce_one_allowance(make_pool, tenant):
    replica_a = PostgresRateLimiter(make_pool(tenant), max_requests=3, window_seconds=60)
    replica_b = PostgresRateLimiter(make_pool(tenant), max_requests=3, window_seconds=60)
    key = f"{tenant}:adjuster-1"
    replica_a.check(key)
    replica_b.check(key)
    replica_a.check(key)
    with pytest.raises(RateLimitExceeded):
        replica_b.check(key)
    with pytest.raises(RateLimitExceeded):
        replica_a.check(key)
    # Another principal has its own allowance.
    replica_b.check(f"{tenant}:adjuster-2")
    assert replica_a.fallback_checks == 0 and replica_b.fallback_checks == 0


@needs_postgres
def test_given_window_elapses_then_requests_are_allowed_again_and_rejections_are_not_counted(make_pool, tenant):
    now = [datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)]
    limiter = PostgresRateLimiter(make_pool(tenant), max_requests=2, window_seconds=10, clock=lambda: now[0])
    key = f"{tenant}:adjuster-1"
    assert limiter.allow(key)
    now[0] += timedelta(seconds=4)
    assert limiter.allow(key)
    now[0] += timedelta(seconds=1)
    assert not limiter.allow(key)  # rejected, and must not extend the window
    now[0] += timedelta(seconds=5)  # t=10: the t=0 hit has left the window
    assert limiter.allow(key)
    assert not limiter.allow(key)
    now[0] += timedelta(seconds=4)  # t=14: the t=4 hit has left the window
    assert limiter.allow(key)


@needs_postgres
def test_given_concurrent_requests_then_exactly_the_allowance_is_admitted(make_pool, tenant):
    pool = make_pool(tenant)
    key = f"{tenant}:adjuster-1"
    barrier = threading.Barrier(12)

    def attempt(_):
        barrier.wait(timeout=10)
        return PostgresRateLimiter(pool, max_requests=5, window_seconds=60).allow(key)

    with ThreadPoolExecutor(max_workers=12) as executor:
        outcomes = list(executor.map(attempt, range(12)))
    assert outcomes.count(True) == 5


@needs_postgres
def test_given_stored_hits_then_the_table_holds_a_digest_not_the_subject(make_pool, tenant):
    pool = make_pool(tenant)
    PostgresRateLimiter(pool, max_requests=5, window_seconds=60).check(f"{tenant}:jane.doe@example.com")
    with pool.transaction() as conn:
        keys = [row["key"] for row in conn.execute("SELECT key FROM rate_limit_hits WHERE tenant_id = %s", (tenant,))]
    assert len(keys) == 1
    assert "jane" not in keys[0]
    assert len(keys[0]) == 64


def test_given_database_unreachable_then_limiter_falls_back_to_per_node_and_still_limits():
    # Port 1 refuses connections; no Postgres is needed for this test.
    pool = PgStatePool(
        "postgresql://nobody@127.0.0.1:1/none", "tenant-a", connect_timeout_seconds=1, timeout_seconds=0.3
    )
    clock = [100.0]
    limiter = PostgresRateLimiter(pool, max_requests=2, window_seconds=60, monotonic=lambda: clock[0])
    try:
        limiter.check("tenant-a:u1")  # shared check fails, fallback admits
        assert limiter.fallback_checks == 1
        limiter.check("tenant-a:u1")  # inside the retry window: no second connection attempt
        with pytest.raises(RateLimitExceeded):
            limiter.check("tenant-a:u1")
        assert limiter.fallback_checks == 3
        assert limiter._retry_shared_at == 100.0 + PostgresRateLimiter.SHARED_RETRY_SECONDS
    finally:
        pool.close()


# --------------------------------------------------------------------------- #
# Audit sink
# --------------------------------------------------------------------------- #


def _event(tenant, n, **extra):
    return {"event": "chat", "request_id": f"req-{n}", "tenant_id": tenant, "subject": "adjuster-1", **extra}


@needs_postgres
def test_given_events_from_two_replicas_then_one_ordered_chain_is_recorded(make_pool, tenant):
    replica_a = PostgresAuditSink(make_pool(tenant))
    replica_b = PostgresAuditSink(make_pool(tenant))
    replica_a.record(_event(tenant, 1, outcome="answered"))
    replica_b.record(_event(tenant, 2, outcome="answered"))
    replica_a.record(_event(tenant, 3, outcome="refused"))

    events = replica_b.read_events()
    assert [event["request_id"] for event in events] == ["req-1", "req-2", "req-3"]
    assert all(event["tenant_id"] == tenant and "recorded_at" in event for event in events)

    result = replica_a.verify_chain()
    assert result["ok"] is True
    assert result["events"] == 3
    assert result["first_bad_seq"] is None
    assert replica_a.hash_at(0) == AUDIT_GENESIS_HASH
    assert replica_a.hash_at(3) == result["head_hash"]
    assert replica_a.hash_at(4) is None


@needs_postgres
def test_given_stored_event_then_hash_is_reproducible_from_the_stored_payload(make_pool, tenant):
    pool = make_pool(tenant)
    PostgresAuditSink(pool).record(_event(tenant, 1, sources=["SOP_Total_Loss.pdf"], top_k=4))
    with pool.transaction() as conn:
        row = conn.execute(
            "SELECT payload, prev_hash, hash, event, request_id FROM audit_events WHERE tenant_id = %s", (tenant,)
        ).fetchone()
    assert row["prev_hash"] == AUDIT_GENESIS_HASH
    assert row["hash"] == audit_event_hash(AUDIT_GENESIS_HASH, row["payload"])
    assert (row["event"], row["request_id"]) == ("chat", "req-1")
    # Canonical form: sorted keys, compact separators -- the JSONL sink's format.
    assert row["payload"] == json.dumps(json.loads(row["payload"]), sort_keys=True, separators=(",", ":"))


@needs_postgres
def test_given_incomplete_or_foreign_tenant_event_then_it_is_rejected(make_pool, tenant):
    sink = PostgresAuditSink(make_pool(tenant))
    with pytest.raises(ValueError, match="missing fields"):
        sink.record({"event": "chat", "tenant_id": tenant})
    with pytest.raises(ValueError, match="tenant"):
        sink.record(_event("some-other-tenant", 1))
    assert sink.read_events() == []
    assert sink.verify_chain() == {
        "ok": True, "events": 0, "head_hash": AUDIT_GENESIS_HASH, "first_bad_seq": None, "reason": None,
        "archived_events": 0,
    }


@needs_postgres
def test_given_concurrent_appends_then_the_chain_stays_intact(make_pool, tenant):
    pool = make_pool(tenant)

    def append(n):
        PostgresAuditSink(pool).record(_event(tenant, n))

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(append, range(40)))
    result = PostgresAuditSink(pool).verify_chain()
    assert result["ok"] is True
    assert result["events"] == 40


@needs_postgres
def test_given_audit_table_then_update_delete_and_truncate_are_rejected(make_pool, tenant):
    import psycopg

    pool = make_pool(tenant)
    PostgresAuditSink(pool).record(_event(tenant, 1))
    for statement in (
        "UPDATE audit_events SET payload = '{}' WHERE tenant_id = %(t)s",
        "DELETE FROM audit_events WHERE tenant_id = %(t)s",
        "TRUNCATE audit_events",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            with pool.transaction() as conn:
                conn.execute(statement, {"t": tenant})
    assert len(PostgresAuditSink(pool).read_events()) == 1


@pytest.fixture
def tamper(dsn):
    """Runs one statement with the append-only trigger disabled, the way a
    database administrator bent on editing the log would."""

    def _tamper(statement, params):
        import psycopg

        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_update_delete")
            try:
                conn.execute(statement, params)
            finally:
                conn.execute("ALTER TABLE audit_events ENABLE TRIGGER audit_events_no_update_delete")

    return _tamper


@needs_postgres
def test_given_an_edited_event_then_verify_chain_names_the_row(make_pool, tenant, tamper):
    pool = make_pool(tenant)
    sink = PostgresAuditSink(pool)
    for n in range(1, 5):
        sink.record(_event(tenant, n, outcome="answered"))
    with pool.transaction() as conn:
        seqs = [r["seq"] for r in conn.execute("SELECT seq FROM audit_events WHERE tenant_id = %s ORDER BY seq", (tenant,))]
    tamper(
        "UPDATE audit_events SET payload = replace(payload, 'answered', 'refused') WHERE seq = %s", (seqs[1],)
    )
    result = sink.verify_chain()
    assert result["ok"] is False
    assert result["first_bad_seq"] == seqs[1]
    assert result["reason"] == "payload does not match hash"
    assert result["events"] == 1


@needs_postgres
def test_given_a_removed_event_then_verify_chain_names_the_next_row(make_pool, tenant, tamper):
    pool = make_pool(tenant)
    sink = PostgresAuditSink(pool)
    for n in range(1, 5):
        sink.record(_event(tenant, n))
    head_before = sink.verify_chain()["head_hash"]
    with pool.transaction() as conn:
        seqs = [r["seq"] for r in conn.execute("SELECT seq FROM audit_events WHERE tenant_id = %s ORDER BY seq", (tenant,))]

    tamper("DELETE FROM audit_events WHERE seq = %s", (seqs[2],))
    result = sink.verify_chain()
    assert result["ok"] is False
    assert result["first_bad_seq"] == seqs[3]
    assert result["reason"] == "broken link to previous event"

    # Removing the newest rows leaves a valid shorter chain; only a head hash
    # recorded outside the database catches that.
    tamper("DELETE FROM audit_events WHERE seq = %s", (seqs[3],))
    truncated = sink.verify_chain()
    assert truncated["ok"] is True and truncated["events"] == 2
    assert sink.hash_at(4) != head_before


@needs_postgres
def test_given_restricted_role_then_row_level_security_hides_other_tenants_state(make_pool, tenant, dsn):
    """As a non-owner role with the GUC set to tenant A, tenant B's job, rate
    limit and audit rows are invisible even to a query that asks for them."""
    import psycopg
    from psycopg import sql

    other = f"{tenant}-b"
    for tenant_id in (tenant, other):
        pool = make_pool(tenant_id)
        PostgresJobStore(pool).create(_job(tenant_id))
        PostgresRateLimiter(pool, max_requests=5, window_seconds=60).check(f"{tenant_id}:u1")
        PostgresAuditSink(pool).record(_event(tenant_id, 1))

    role = "rag_test_state_reader"
    with psycopg.connect(dsn, autocommit=True) as conn:
        if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone() is None:
            conn.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(role)))
        for table in ("ingestion_jobs", "rate_limit_hits", "audit_events"):
            conn.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(sql.Identifier(table), sql.Identifier(role)))
        try:
            conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
            conn.execute("SELECT set_config('app.tenant_id', %s, false)", (tenant,))
            for table in ("ingestion_jobs", "rate_limit_hits", "audit_events"):
                query = sql.SQL("SELECT count(*) FROM {} WHERE tenant_id = %s").format(sql.Identifier(table))
                assert conn.execute(query, (tenant,)).fetchone()[0] == 1, table
                assert conn.execute(query, (other,)).fetchone()[0] == 0, f"{table} leaked across tenants"
        finally:
            conn.execute("RESET ROLE")


# --------------------------------------------------------------------------- #
# Config and factory wiring
# --------------------------------------------------------------------------- #


def test_given_no_state_store_setting_then_local_is_the_default():
    settings = Settings.from_env({"APP_ENV": "development"})
    assert settings.state_store == "local"
    assert settings.state_pool_max_size == 5
    settings.validate_for_environment()


def test_given_unknown_state_store_then_validation_fails():
    with pytest.raises(ValueError, match="STATE_STORE must be local or postgres"):
        Settings.from_env({"STATE_STORE": "redis"}).validate_for_environment()


def test_given_postgres_state_store_without_dsn_then_validation_fails():
    with pytest.raises(ValueError, match="POSTGRES_DSN is required when STATE_STORE is postgres"):
        Settings.from_env({"STATE_STORE": "postgres"}).validate_for_environment()


def test_given_local_state_store_then_factory_builds_the_local_adapters(tmp_path):
    from app_factory import build_dependencies
    from backend.audit import JsonlAuditSink
    from backend.job_store import SqliteJobStore
    from backend.rate_limit import SlidingWindowRateLimiter

    deps = build_dependencies(
        Settings.from_env(
            {
                "RAG_DB_PATH": str(tmp_path / "rag.db"),
                "STORED_DOCUMENTS_DIR": str(tmp_path / "docs"),
                "JOBS_DB_PATH": str(tmp_path / "jobs.db"),
                "AUDIT_LOG_PATH": str(tmp_path / "audit.jsonl"),
            }
        )
    )
    assert deps.state_pool is None
    assert isinstance(deps.job_store, SqliteJobStore)
    assert isinstance(deps.rate_limiter, SlidingWindowRateLimiter)
    assert isinstance(deps.audit_sink, JsonlAuditSink)


def test_given_postgres_state_store_then_factory_builds_the_shared_adapters_without_connecting(tmp_path):
    from app_factory import build_dependencies

    deps = build_dependencies(
        Settings.from_env(
            {
                "STATE_STORE": "postgres",
                # Unreachable on purpose: building the adapters must not connect.
                "POSTGRES_DSN": "postgresql://nobody@127.0.0.1:1/none",
                "RATE_LIMIT_MAX_REQUESTS": "7",
                "RAG_DB_PATH": str(tmp_path / "rag.db"),
                "STORED_DOCUMENTS_DIR": str(tmp_path / "docs"),
                "JOBS_DB_PATH": str(tmp_path / "jobs.db"),
                "AUDIT_LOG_PATH": str(tmp_path / "audit.jsonl"),
            }
        )
    )
    assert isinstance(deps.state_pool, PgStatePool)
    assert isinstance(deps.job_store, PostgresJobStore)
    assert isinstance(deps.rate_limiter, PostgresRateLimiter)
    assert deps.rate_limiter.max_requests == 7
    assert isinstance(deps.audit_sink, PostgresAuditSink)
    assert not (tmp_path / "jobs.db").exists()
    assert not (tmp_path / "audit.jsonl").exists()


@needs_postgres
def test_given_two_app_replicas_on_shared_state_then_audit_jobs_and_readiness_agree(tmp_path, dsn, tenant):
    from fastapi.testclient import TestClient

    from app_factory import create_app

    def replica(name):
        return create_app(
            Settings.from_env(
                {
                    "APP_ENV": "development",
                    "TENANT_ID": tenant,
                    "STATE_STORE": "postgres",
                    "POSTGRES_DSN": dsn,
                    "RATE_LIMIT_MAX_REQUESTS": "3",
                    "RAG_DB_PATH": str(tmp_path / name / "rag.db"),
                    "STORED_DOCUMENTS_DIR": str(tmp_path / name / "docs"),
                    "JOBS_DB_PATH": str(tmp_path / name / "jobs.db"),
                    "AUDIT_LOG_PATH": str(tmp_path / name / "audit.jsonl"),
                }
            )
        )

    app_a, app_b = replica("a"), replica("b")
    with TestClient(app_a) as client_a, TestClient(app_b) as client_b:
        ready = client_a.get("/health/ready")
        assert ready.status_code == 200, ready.text

        # An audited action on each replica lands in one shared, valid chain.
        files = {"file": ("malware.exe", b"MZ", "application/octet-stream")}
        assert client_a.post("/api/upload", files=files).status_code == 400
        assert client_b.post("/api/upload", files=files).status_code == 400
        sink_a = app_a.state.dependencies.audit_sink
        events = sink_a.read_events()
        assert [(e["event"], e["outcome"]) for e in events] == [("upload", "failed"), ("upload", "failed")]
        assert len({e["request_id"] for e in events}) == 2
        assert sink_a.verify_chain()["ok"] is True
        assert not (tmp_path / "a" / "audit.jsonl").exists()

        # A job recorded by replica A is served by replica B.
        job = app_a.state.dependencies.job_store.create(_job(tenant, status=IngestionStatus.indexed))
        seen = client_b.get(f"/api/jobs/{job.job_id}")
        assert seen.status_code == 200, seen.text
        assert seen.json()["status"] == "indexed"
