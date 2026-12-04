"""Which embedding model produced a document's vectors (2026-12-04).

A query vector and a document vector can only be compared when the same model
produced both. Until now nothing recorded which model had embedded a document,
so changing `EMBEDDING_MODEL` or its pinned revision left old vectors in place,
searched with new queries, with no error: the dimensions agree and the
distances are noise.

    embedding_model   `name@revision` of the model that embedded the document's
                      chunks (the name alone when no revision is pinned).
                      NULL: indexed before this migration, or by an engine that
                      declares no id.

Per document, not per chunk: one call embeds all of a document's chunks with one
engine, and a re-embed rewrites them in one transaction.

No index: it is read by a count at startup and by the re-embed script, never by
a search.
"""
from alembic import op

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS embedding_model text")


def downgrade():
    op.execute("ALTER TABLE documents DROP COLUMN IF EXISTS embedding_model")
