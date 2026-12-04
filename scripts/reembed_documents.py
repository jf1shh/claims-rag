"""Brings the stored vectors to the embedding model this deployment is configured with.

Every document records the model that embedded it (`name@revision`). A query can only be
compared with vectors its own model produced, so after `EMBEDDING_MODEL` or
`EMBEDDING_MODEL_REVISION` changes, the application refuses to start (outside development)
until the documents recorded with the previous model are re-embedded. This script does that.
Run it with the application stopped: replicas still running the previous configuration would
search the re-embedded documents with the previous model's queries.

    # Report. Changes nothing.
    python scripts/reembed_documents.py

    # Re-embed every document recorded with another model.
    python scripts/reembed_documents.py --apply

    # Also re-embed documents with no model recorded (indexed before 2026-12-04).
    python scripts/reembed_documents.py --apply --include-unrecorded

Re-embedding reads each document's stored chunk text, embeds it again and replaces the
vectors, one document per transaction. The text, the chunks, the stored file, the dates a
document is in force and its id are not touched, so a legal hold does not block it. It can be
interrupted and run again: a finished document is recorded with the new model and skipped.

When the vectors are already the configured model's (the model was renamed, or a revision was
pinned to the one already in use), record that instead of computing them again:

    python scripts/reembed_documents.py --apply --stamp-unrecorded
    python scripts/reembed_documents.py --apply --stamp-from all-MiniLM-L6-v2

A stamp is your statement about those vectors; nothing checks it. It is recorded in the audit
log with your user name, like every run that changes something (`embedding_reembed`).

A model whose vectors have another dimension is refused before anything is written: that
needs a new vector column and every document re-indexed, not this script.

Prints JSON. Exit code 0: every document is recorded with the configured model, or would
need no change. 1: some documents still need work (dry run, a document that changed during
the run, or one that failed). 2: the run could not start.
"""
import argparse
import getpass
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def reembed(*, vector_store, embedding_engine, document_ids) -> dict:
    """Re-embeds each document. Returns counts; a dimension mismatch raises ValueError before
    that document is written."""
    done = changed = failed = 0
    for document_id in document_ids:
        try:
            if vector_store.reembed_document(document_id, embedding_engine):
                done += 1
            else:
                changed += 1  # deleted or replaced while it was being embedded
        except ValueError:
            raise
        except Exception:  # noqa: BLE001 - one document's failure must not stop the others
            failed += 1
    return {"reembedded": done, "changed_during_run": changed, "failed": failed}


def run(*, vector_store, audit_sink, tenant_id, configured_id, engine_factory, apply=False,
        include_unrecorded=False, stamp_unrecorded=False, stamp_from=(), limit=None, subject="cli") -> tuple[int, dict]:
    """The whole run, without argument parsing or dependency wiring. Returns (exit code, report)."""
    from backend.embedding_model_check import corpus_report
    from backend.rag_engine import engine_model_id

    if not configured_id:
        return 2, {"ok": False, "error": "no embedding model is configured (EMBEDDING_MODEL)"}
    stamp_from = sorted({name.strip() for name in stamp_from if name and name.strip()})
    if configured_id in stamp_from:
        return 2, {"ok": False, "error": "--stamp-from names the configured model"}
    if stamp_unrecorded and include_unrecorded:
        return 2, {"ok": False, "error": "choose one of --stamp-unrecorded and --include-unrecorded"}

    before = corpus_report(vector_store, configured_id)
    report = {"ok": True, "applied": bool(apply), "tenant_id": tenant_id, "configured_model": configured_id,
              "before": before["documents"], "other_models": before["other_models"]}

    stamped = 0
    if apply:
        if stamp_unrecorded:
            stamped += vector_store.stamp_embedding_model(configured_id)
        for name in stamp_from:
            stamped += vector_store.stamp_embedding_model(configured_id, recorded_as=name)
    report["stamped"] = stamped

    document_ids = vector_store.documents_embedded_by_other_than(configured_id, include_unrecorded=include_unrecorded)
    if not apply:
        # What --apply would stamp is not re-embedded, so leave it out of the count.
        would_stamp = (before["documents"]["unrecorded"] if stamp_unrecorded else 0)
        counts = vector_store.embedding_model_counts()
        would_stamp_named = sum(int(counts.get(name, 0)) for name in stamp_from)
        report["would_stamp"] = would_stamp + would_stamp_named
        report["would_reembed"] = max(0, len(document_ids) - would_stamp_named)
        pending = report["would_stamp"] + report["would_reembed"]
        return (1 if pending else 0), report

    if limit is not None:
        document_ids = document_ids[:limit]
    outcome = {"reembedded": 0, "changed_during_run": 0, "failed": 0}
    error = None
    if document_ids:
        engine = engine_factory()
        if engine_model_id(engine) != configured_id:
            return 2, {**report, "ok": False,
                       "error": "the embedding engine does not report the configured model; nothing was re-embedded"}
        try:
            outcome = reembed(vector_store=vector_store, embedding_engine=engine, document_ids=document_ids)
        except ValueError as exc:
            error = str(exc)[:300]
    report.update(outcome)

    after = corpus_report(vector_store, configured_id)
    report["after"] = after["documents"]
    remaining = len(vector_store.documents_embedded_by_other_than(configured_id, include_unrecorded=include_unrecorded))
    report["remaining"] = remaining
    if stamped or outcome["reembedded"] or outcome["failed"] or error:
        audit_sink.record({
            "event": "embedding_reembed", "request_id": f"cli_{uuid.uuid4().hex}", "tenant_id": tenant_id,
            "subject": subject, "outcome": "refused" if error else ("incomplete" if remaining else "completed"),
            "embedding_model": configured_id, "previous_models": before["other_models"],
            "document_count": outcome["reembedded"], "stamped_count": stamped,
            "stamped_unrecorded": bool(stamp_unrecorded), "stamped_from": stamp_from,
            "failed_count": outcome["failed"], "remaining_count": remaining,
        })
    if error:
        return 2, {**report, "ok": False, "error": error}
    report["ok"] = not outcome["failed"]
    return (1 if remaining else 0), report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="Change the store. Without it, only report.")
    parser.add_argument("--include-unrecorded", action="store_true",
                        help="Also re-embed documents that have no model recorded.")
    parser.add_argument("--stamp-unrecorded", action="store_true",
                        help="Record the configured model on documents that have none, without re-embedding them.")
    parser.add_argument("--stamp-from", action="append", default=[], metavar="MODEL_ID",
                        help="Record the configured model on documents recorded as MODEL_ID, without re-embedding "
                             "them. May be repeated.")
    parser.add_argument("--limit", type=int, default=None, help="Re-embed at most this many documents in this run.")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")

    from app_factory import build_dependencies
    from backend.embedding_model_check import configured_model_id
    from config import get_settings

    settings = get_settings()

    def engine_factory():
        from backend.rag_engine import EmbeddingEngine
        return EmbeddingEngine(model_name=settings.embedding_model, revision=settings.embedding_model_revision)

    deps = build_dependencies(settings)
    try:
        code, report = run(
            vector_store=deps.vector_store, audit_sink=deps.audit_sink, tenant_id=settings.tenant_id,
            configured_id=configured_model_id(settings), engine_factory=engine_factory, apply=args.apply,
            include_unrecorded=args.include_unrecorded, stamp_unrecorded=args.stamp_unrecorded,
            stamp_from=args.stamp_from, limit=args.limit, subject=f"cli:{getpass.getuser()}")
        print(json.dumps(report, indent=2, sort_keys=True), file=sys.stderr if code == 2 else sys.stdout)
        return code
    finally:
        if deps.claims_source is not None:
            deps.claims_source.close()
        deps.queue.close()


if __name__ == "__main__":
    raise SystemExit(main())
