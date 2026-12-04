"""Audit checkpoints: the record left behind when old audit events are archived (2026-12-04).

`audit_events` is append-only and grows for ever, and a retention schedule
needs old events to leave the database at some point. They leave through
`scripts/archive_audit_log.py`: events up to a cutoff are written to an archive
file, and once that file has been verified they are deleted and one row is
written here.

A checkpoint is where a tenant's hash chain starts once its older events are
gone: `head_hash` is the hash of the last archived event, and
`events_archived` is how many events precede the first one still in the table.
`PostgresAuditSink` chains new events from it and `verify_chain()` starts from
it, so the chain stays verifiable end to end across the archive files and the
live table.

Like `audit_events`, the table is append-only (a trigger rejects UPDATE, DELETE
and TRUNCATE) and tenant-isolated by forced row-level security.
"""
from alembic import op

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        """
        CREATE TABLE audit_checkpoints (
            id              bigserial PRIMARY KEY,
            tenant_id       text NOT NULL,
            created_at      timestamptz NOT NULL,
            first_seq       bigint NOT NULL,
            through_seq     bigint NOT NULL,
            events          bigint NOT NULL CHECK (events > 0),
            events_archived bigint NOT NULL CHECK (events_archived >= events),
            start_hash      text NOT NULL,
            head_hash       text NOT NULL,
            archive_name    text NOT NULL,
            archive_sha256  text NOT NULL,
            CHECK (through_seq >= first_seq)
        )
        """
    )
    op.execute("CREATE INDEX ix_audit_checkpoints_tenant ON audit_checkpoints (tenant_id, id)")
    op.execute(
        """
        CREATE FUNCTION audit_checkpoints_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'audit_checkpoints is append-only (% rejected)', TG_OP
                USING ERRCODE = 'insufficient_privilege';
        END;
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER audit_checkpoints_no_update_delete BEFORE UPDATE OR DELETE ON audit_checkpoints "
        "FOR EACH ROW EXECUTE FUNCTION audit_checkpoints_append_only()"
    )
    op.execute(
        "CREATE TRIGGER audit_checkpoints_no_truncate BEFORE TRUNCATE ON audit_checkpoints "
        "FOR EACH STATEMENT EXECUTE FUNCTION audit_checkpoints_append_only()"
    )
    op.execute("ALTER TABLE audit_checkpoints ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE audit_checkpoints FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation_audit_checkpoints ON audit_checkpoints "
        "USING (tenant_id = current_setting('app.tenant_id', true)::text) "
        "WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::text)"
    )


def downgrade():
    op.execute("DROP POLICY IF EXISTS tenant_isolation_audit_checkpoints ON audit_checkpoints")
    op.execute("DROP TABLE IF EXISTS audit_checkpoints")
    op.execute("DROP FUNCTION IF EXISTS audit_checkpoints_append_only()")
