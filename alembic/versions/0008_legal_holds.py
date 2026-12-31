"""Legal hold records (2026-12-30).

Until this migration a hold was an entry in a JSON file, and nothing marked the
moment from which it counted: a hold saved between a delete's last check and its
commit was missed. Holds placed with `scripts/legal_holds.py` are rows here,
written under a per-tenant advisory lock that every delete and replacement also
takes between its last check and its commit (backend/hold_records.py). The holds
file keeps working and is read as well.

One row per hold; `claim_id` NULL freezes every document of the tenant. A row is
never deleted and never edited: releasing a hold stamps the four `release`
columns once. Triggers reject everything else, TRUNCATE included.

Tenant isolation is the forced row-level security every other tenant table has.

The application refuses deletes and replacements until this table exists.

Downgrading drops the table and every hold in it. Export the holds first
(`scripts/legal_holds.py list --all`) and put the active ones in LEGAL_HOLDS_FILE.
"""
from alembic import op

revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        """
        CREATE TABLE legal_holds (
            hold_id             text NOT NULL,
            tenant_id           text NOT NULL,
            claim_id            text,
            reason              text NOT NULL,
            placed_by           text NOT NULL,
            recorded_by         text NOT NULL,
            placed_at           timestamptz NOT NULL,
            source              text NOT NULL,
            file_entry          text,
            released_at         timestamptz,
            released_by         text,
            release_reason      text,
            release_recorded_by text,
            PRIMARY KEY (tenant_id, hold_id)
        )
        """
    )
    op.execute("CREATE INDEX ix_legal_holds_active ON legal_holds (tenant_id, claim_id) WHERE released_at IS NULL")
    op.execute(
        """
        CREATE FUNCTION legal_holds_keep_records() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            release_columns text[] := ARRAY['released_at', 'released_by', 'release_reason', 'release_recorded_by'];
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF OLD.released_at IS NULL AND NEW.released_at IS NOT NULL AND NEW.released_by IS NOT NULL
                   AND NEW.release_reason IS NOT NULL AND NEW.release_recorded_by IS NOT NULL
                   AND to_jsonb(NEW) - release_columns = to_jsonb(OLD) - release_columns THEN
                    RETURN NEW;
                END IF;
            END IF;
            RAISE EXCEPTION 'legal_holds keeps every record; a hold can only be released once (% rejected)', TG_OP
                USING ERRCODE = 'integrity_constraint_violation';
        END;
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER legal_holds_release_only BEFORE UPDATE OR DELETE ON legal_holds "
        "FOR EACH ROW EXECUTE FUNCTION legal_holds_keep_records()"
    )
    op.execute(
        "CREATE TRIGGER legal_holds_no_truncate BEFORE TRUNCATE ON legal_holds "
        "FOR EACH STATEMENT EXECUTE FUNCTION legal_holds_keep_records()"
    )
    op.execute("ALTER TABLE legal_holds ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE legal_holds FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY tenant_isolation_legal_holds ON legal_holds "
        "USING (tenant_id = current_setting('app.tenant_id', true)::text) "
        "WITH CHECK (tenant_id = current_setting('app.tenant_id', true)::text)"
    )


def downgrade():
    op.execute("DROP POLICY IF EXISTS tenant_isolation_legal_holds ON legal_holds")
    op.execute("DROP TABLE IF EXISTS legal_holds")
    op.execute("DROP FUNCTION IF EXISTS legal_holds_keep_records()")
