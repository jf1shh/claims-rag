"""One-time migration of the SQLite corpus (`rag_store.db`) into Postgres + pgvector.

Phase 1 (docs/enterprise-migration.md, milestone 1.3) data-plane migration tool:
copies each document's metadata, parent chunks, child chunks, and embeddings from
the SQLite store into `documents`/`parent_chunks`/`child_chunks` under the
configured tenant, preserving the original embeddings (it does NOT re-embed --
that keeps the corpus stable across the cutover). Upserts are idempotent:
re-running replaces an already-migrated (tenant, claim, filename) scope. A document under
legal hold (a hold record of either database, LEGAL_HOLDS_FILE, or the tenant's own file in
TENANTS_FILE) is never replaced: the run aborts and writes no document.

The hold records of the SQLite store (`rag_store.holds.db`) are copied before anything else, and again
in the transaction that commits the documents, while no hold can be placed in either database. So a
migrated document is never in Postgres without its holds. A hold is only ever added: one released in
SQLite after an earlier run stays active in Postgres until it is released there. A hold placed in
SQLite after the run is not copied: from then on place holds in Postgres.

The SQLite file must be writable. A store that has no holds file yet gets one, or a hold placed
during the run could not be seen.

Run after `alembic upgrade head`:

    POSTGRES_DSN=postgresql://user:pass@host:5432/rag \
    TENANT_ID=local-development .venv/bin/python pg_migrate.py [--db rag_store.db]

Exits non-zero if any checksum gate fails (row-count drift, embedding
dimension mismatch, or orphaned children/parents in the migrated tenant).

Moves only the database-facing index; the physical source files already live in
stored_documents/ and keep being served from there.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent

import numpy as np  # noqa: E402


_CARRIED_COLUMNS = ("storage_key", "document_version", "effective_from", "effective_to", "superseded_by",
                    "embedding_model")


def _holds_file(tenant_id: str):
    """The holds file the application uses for this tenant."""
    if not (os.environ.get("TENANTS_FILE") or "").strip():
        return os.environ.get("LEGAL_HOLDS_FILE")
    from config import Settings

    return Settings.from_env().for_tenant(tenant_id).legal_holds_file


def _copy_into(change, records) -> int:
    """Adds the hold records that Postgres does not have yet. A hold that is active in SQLite and
    released in Postgres stops the run: a released record never becomes active again, so its
    documents would arrive without protection."""
    copied = sum(change.copy(record) for record in records)
    active = {record.hold_id for record in change.active()}
    released = [record for record in records if record.released_at is None and record.hold_id not in active]
    if released:
        names = ", ".join(f"{record.hold_id} ({record.claim_id or 'everything'})" for record in released[:20])
        raise SystemExit(f"legal hold(s) released in Postgres are still active in SQLite: {names}. Release them "
                         "there too, or place them in Postgres again; aborting without commit")
    return copied


def _copy_holds(source, target) -> None:
    records = source.history()
    if not records:
        return
    with target.changing() as change:
        copied = _copy_into(change, records)
    print(f"Copied {copied} legal hold record(s); {len(records) - copied} were there already")


def _migrate(dsn: str, tenant_id: str, db_path: str, embedding_dimensions: int) -> int:
    import psycopg
    from pgvector.psycopg import register_vector

    from backend.hold_records import HoldRecordsUnavailable, PostgresHoldRecords, SqliteHoldRecords
    from backend.legal_hold import LegalHoldError, LegalHolds

    def connect():
        connection = psycopg.connect(dsn, autocommit=False)
        connection.execute("SELECT set_config(%s, %s, false)", ("app.tenant_id", tenant_id))
        return connection

    # Read first: holds that cannot be read stop the run before anything is written.
    # One resolved, escaped name for both reads: a symlink that moves, or a "%" or "?" in the name, must
    # not pair the holds of one store with the documents of another.
    source_path = Path(db_path).expanduser().resolve()
    source_records = SqliteHoldRecords(source_path)
    target_records = PostgresHoldRecords(tenant_id, connect)
    holds = LegalHolds(_holds_file(tenant_id), records=target_records)
    source_holds = LegalHolds(None, records=source_records)
    try:
        source_records.prepare()
        _copy_holds(source_records, target_records)
    except HoldRecordsUnavailable as exc:
        raise SystemExit(f"the legal hold records cannot be copied ({exc}); nothing was migrated") from None

    src = sqlite3.connect(f"{source_path.as_uri()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row

    # Which source file a document points at, when it is in force and which model embedded it.
    # A database last opened by an old version may lack some of these columns.
    present = {row["name"] for row in src.execute("PRAGMA table_info(documents)")}
    carried = ", ".join(name if name in present else f"NULL AS {name}" for name in _CARRIED_COLUMNS)
    docs = src.execute(
        f"SELECT id, filename, file_type, file_size, uploaded_at, claim_id, {carried} FROM documents"  # nosec B608
    ).fetchall()
    parents = {
        doc_id: src.execute(
            "SELECT id, chunk_index, content FROM parent_chunks WHERE document_id = ? ORDER BY chunk_index",
            (doc_id,),
        ).fetchall()
        for doc_id in {row["id"] for row in docs}
    }
    children = {
        p_id: src.execute(
            "SELECT id, parent_id, content, embedding FROM child_chunks WHERE parent_id = ?",
            (p_id,),
        ).fetchall()
        for doc_parents in parents.values()
        for p_id in (row["id"] for row in doc_parents)
    }
    src.close()

    conn = connect()
    register_vector(conn)

    doc_count = parent_count = child_count = 0
    new_doc_ids, replaced_claims = set(), set()

    try:
        for d in docs:
            # Idempotent scope overwrite: drop any prior (tenant, claim, filename).
            replaced = conn.execute(
                """
                DELETE FROM documents
                WHERE tenant_id = %s AND filename = %s AND claim_id IS NOT DISTINCT FROM %s
                RETURNING id
                """,
                (tenant_id, d["filename"], d["claim_id"]),
            ).fetchone()
            if replaced:
                holds.ensure_not_held(d["claim_id"], "replacing its documents", fresh=True, connection=conn)
                replaced_claims.add(d["claim_id"])
            new_doc_id = conn.execute(
                """
                INSERT INTO documents (tenant_id, filename, file_type, file_size, uploaded_at, claim_id,
                                       storage_key, document_version, effective_from, effective_to,
                                       superseded_by, embedding_model)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::date, %s::date, %s, %s) RETURNING id
                """,
                (tenant_id, d["filename"], d["file_type"], d["file_size"],
                 d["uploaded_at"], d["claim_id"], *(d[name] or None for name in _CARRIED_COLUMNS)),
            ).fetchone()[0]
            new_doc_ids.add(new_doc_id)
            doc_count += 1

            for p in parents[d["id"]]:
                new_parent_id = conn.execute(
                    """
                    INSERT INTO parent_chunks (tenant_id, document_id, chunk_index, content)
                    VALUES (%s, %s, %s, %s) RETURNING id
                    """,
                    (tenant_id, new_doc_id, p["chunk_index"], p["content"]),
                ).fetchone()[0]
                parent_count += 1

                for c in children[p["id"]]:
                    vec = np.frombuffer(c["embedding"], dtype=np.float32)
                    if vec.shape[0] != embedding_dimensions:
                        conn.rollback()
                        raise SystemExit(
                            f"child embedding dim {vec.shape[0]} != {embedding_dimensions} "
                            f"(doc {d['filename']!r}, child {c['id']}); aborting without commit"
                        )
                    conn.execute(
                        """
                        INSERT INTO child_chunks (tenant_id, parent_id, content, embedding)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (tenant_id, new_parent_id, c["content"], vec),
                    )
                    child_count += 1

        # A hold can arrive, in either database, while the documents are copied. The last check, the
        # copy of the holds and the commit happen under both holds locks, so none can be accepted
        # between them. `changing` commits the documents and the holds together.
        with source_records.locked() as source_conn, target_records.changing(conn) as change:
            for claim_id in replaced_claims:
                for checked, connection in ((source_holds, source_conn), (holds, conn)):
                    checked.ensure_not_held(claim_id, "replacing its documents", fresh=True, connection=connection)
            _copy_into(change, source_records.history(source_conn))
    except LegalHoldError as exc:
        conn.rollback()
        raise SystemExit(f"a document in Postgres would be replaced and {exc}; aborting without commit") from None
    except HoldRecordsUnavailable as exc:
        conn.rollback()
        raise SystemExit(f"the legal hold records cannot be used ({exc}); aborting without commit") from None
    except BaseException:  # an interruption (Ctrl-C) must not leave the transaction and its locks open
        conn.rollback()
        raise

    print("The legal holds of the SQLite store were copied with the documents. Place new ones in Postgres.")
    print(f"Migrated {doc_count} documents / {parent_count} parent chunks / {child_count} child "
          f"chunks (tenant {tenant_id!r})")

    # --- Checksum gates ----------------------------------------------------- #
    ok = True
    for label, got, want in (
        ("documents", _pg_count(conn, "SELECT count(*) FROM documents WHERE tenant_id = %s", tenant_id), doc_count),
        ("parent chunks", _pg_count(conn, "SELECT count(*) FROM parent_chunks WHERE tenant_id = %s", tenant_id), parent_count),
        ("child chunks", _pg_count(conn, "SELECT count(*) FROM child_chunks WHERE tenant_id = %s", tenant_id), child_count),
    ):
        status = "OK " if got == want else "FAIL"
        if got != want:
            ok = False
        print(f"  {status} {label}: migrated {got} == inserted {want}")

    orphans = _pg_count(
        conn,
        """
        SELECT count(*)
        FROM child_chunks c
        WHERE c.tenant_id = %s
          AND (NOT EXISTS (SELECT 1 FROM parent_chunks p WHERE p.id = c.parent_id)
               OR NOT EXISTS (SELECT 1 FROM parent_chunks p JOIN documents d ON p.document_id = d.id
                              WHERE p.id = c.parent_id))
        """,
        tenant_id,
    )
    status = "OK " if orphans == 0 else "FAIL"
    if orphans != 0:
        ok = False
    print(f"  {status} orphaned child chunks: {orphans}")

    conn.close()
    print(f"\nMIGRATION {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def _pg_count(conn, sql, tenant_id):
    return conn.execute(sql, (tenant_id,)).fetchone()[0]


def main():
    parser = argparse.ArgumentParser(description="Migrate rag_store.db into Postgres + pgvector.")
    parser.add_argument("--db", default=str(REPO_ROOT / "rag_store.db"), help="source SQLite database path")
    parser.add_argument("--dimensions", type=int, default=384, help="embedding dimensions (must match vector(N) column)")
    args = parser.parse_args()

    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        sys.exit("POSTGRES_DSN is required (postgresql+psycopg:// or postgresql:// URL)")
    tenant = os.environ.get("TENANT_ID", "local-development")
    if not os.path.exists(args.db):
        sys.exit(f"source database not found: {args.db}")

    sys.exit(_migrate(dsn, tenant, args.db, args.dimensions))


if __name__ == "__main__":
    main()
