"""Shared operational state for multi-replica deployments (2026-12-04).

Until this migration the ingestion job records (`jobs.db`, SQLite), the rate
limiter (process memory) and the audit log (a local JSONL file) lived on one
node, so two API replicas disagreed about job status, each allowed the full
request allowance, and each wrote its own audit file. These tables move that
state into Postgres behind `STATE_STORE=postgres` (backend/pg_state.py).

Every table carries `tenant_id` with forced row-level security keyed on the
`app.tenant_id` GUC, the same isolation model as migrations 0001 and 0003.

`audit_events` is append-only: a trigger rejects UPDATE, DELETE and TRUNCATE,
and each row carries a SHA-256 hash chained to the previous row of the same
tenant, so an edit or a removed row is detectable by
`scripts/verify_audit_chain.py` even if someone drops the trigger first.
"""
from alembic import op

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None

_TABLES = ("ingestion_jobs", "rate_limit_hits", "audit_events")


def upgrade():
    # Ingestion jobs: the same record backend/job_store.py keeps in SQLite.
    # Timestamps are timestamptz so lease and retention comparisons use real
    # time ordering, not ISO-string ordering.
    # The key is (tenant_id, job_id), not job_id alone: one tenant's job id can
    # never collide with, or reveal the existence of, another tenant's.
    op.execute(
        """
        CREATE TABLE ingestion_jobs (
            job_id          text NOT NULL,
            tenant_id       text NOT NULL,
            document_id     text,
            claim_id        text,
            filename        text NOT NULL,
            checksum        text,
            idempotency_key text,
            status          text NOT NULL,
            progress        integer NOT NULL DEFAULT 0,
            retry_count     integer NOT NULL DEFAULT 0,
            error_code      text,
            error_message   text,
            created_at      timestamptz NOT NULL,
            updated_at      timestamptz NOT NULL,
            claimed_at      timestamptz,
            claim_token     text,
            PRIMARY KEY (tenant_id, job_id)
        )
        """
    )
    op.execute("CREATE INDEX ix_ingestion_jobs_dedupe ON ingestion_jobs (tenant_id, idempotency_key, created_at DESC)")
    op.execute("CREATE INDEX ix_ingestion_jobs_claim ON ingestion_jobs (tenant_id, claim_id)")
    op.execute("CREATE INDEX ix_ingestion_jobs_retention ON ingestion_jobs (tenant_id, updated_at)")

    # Rate limiting: one row per allowed request inside the sliding window.
    # Rows older than the window are pruned on every check, so the table holds
    # at most max_requests rows per active principal.
    op.execute(
        """
        CREATE TABLE rate_limit_hits (
            id        bigserial PRIMARY KEY,
            tenant_id text NOT NULL,
            key       text NOT NULL,
            hit_at    timestamptz NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX ix_rate_limit_hits_key ON rate_limit_hits (tenant_id, key, hit_at)")

    # Audit events. `payload` is the canonical JSON text that was hashed, kept
    # as text (not jsonb) because jsonb normalises key order and number
    # formatting and the hash must be reproducible from the stored bytes. Query
    # it with `payload::jsonb`.
    op.execute(
        """
        CREATE TABLE audit_events (
            seq         bigserial PRIMARY KEY,
            tenant_id   text NOT NULL,
            recorded_at timestamptz NOT NULL,
            event       text NOT NULL,
            request_id  text NOT NULL,
            payload     text NOT NULL,
            prev_hash   text NOT NULL,
            hash        text NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX ix_audit_events_tenant_seq ON audit_events (tenant_id, seq)")
    op.execute("CREATE INDEX ix_audit_events_request ON audit_events (tenant_id, request_id)")
    op.execute(
        """
        CREATE FUNCTION audit_events_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'audit_events is append-only (% rejected)', TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER audit_events_no_update_delete BEFORE UPDATE OR DELETE ON audit_events "
        "FOR EACH ROW EXECUTE FUNCTION audit_events_append_only()"
    )
    op.execute(
        "CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events "
        "FOR EACH STATEMENT EXECUTE FUNCTION audit_events_append_only()"
    )

    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation_{table} ON {table} "
            f"USING (tenant_id = current_setting('app.tenant_id', true)::text) "
            f"WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::text)"
        )


def downgrade():
    for table in reversed(_TABLES):
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{table} ON {table}")
    op.execute("DROP TABLE IF EXISTS audit_events")
    op.execute("DROP FUNCTION IF EXISTS audit_events_append_only()")
    op.execute("DROP TABLE IF EXISTS rate_limit_hits")
    op.execute("DROP TABLE IF EXISTS ingestion_jobs")
