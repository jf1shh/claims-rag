"""Document currency: when a document is in force (2026-12-04).

A guideline or an endorsement is replaced over time, and an answer must not cite
a version that has been retired. Three nullable columns on `documents` record
when a document applies:

    effective_from   the first day it is in force (NULL: always was)
    effective_to     the first day it is no longer in force (NULL: still is)
    superseded_by    the filename of the document that replaced it, for people

Search leaves out a document that is not in force on the search's as-of date
(today unless the caller says otherwise). The document itself is kept: it can
still be listed, read and downloaded. Rows that existed before this migration
have no dates and are therefore in force, exactly as before.

No index: the filter runs after the tenant and claim filters on rows the query
already reads, and almost every document has no dates.
"""
from alembic import op

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        """
        ALTER TABLE documents
            ADD COLUMN IF NOT EXISTS effective_from date,
            ADD COLUMN IF NOT EXISTS effective_to date,
            ADD COLUMN IF NOT EXISTS superseded_by text
        """
    )
    op.execute(
        """
        ALTER TABLE documents
            ADD CONSTRAINT documents_effective_range
            CHECK (effective_from IS NULL OR effective_to IS NULL OR effective_from < effective_to)
        """
    )


def downgrade():
    op.execute("ALTER TABLE documents DROP CONSTRAINT IF EXISTS documents_effective_range")
    op.execute("ALTER TABLE documents DROP COLUMN IF EXISTS superseded_by")
    op.execute("ALTER TABLE documents DROP COLUMN IF EXISTS effective_to")
    op.execute("ALTER TABLE documents DROP COLUMN IF EXISTS effective_from")
