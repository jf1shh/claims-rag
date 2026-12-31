"""Purges a whole claim: its indexed documents and ingestion job rows
(M12c-E, enterprise audit finding #6). Without --yes, prints what would be
deleted and exits without deleting. Also runs the job-retention sweep
on-demand with --sweep-jobs.
"""
import argparse
import getpass
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main(argv=None) -> int:
    from app_factory import build_dependencies
    from backend.claim_purge import ClaimPurgeConflict, purge_claim, validate_claim_id
    from backend.legal_hold import LegalHoldError
    from config import get_settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claim-id", help="Claim to purge.")
    parser.add_argument("--yes", action="store_true", help="Actually delete; without it this is a dry run.")
    parser.add_argument("--sweep-jobs", action="store_true", help="Run one job-retention sweep and exit.")
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Reclaim deleted rows' disk space (SQLite-only). Runs after a --yes purge, "
        "or alone if --claim-id/--sweep-jobs are not given.",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    deps = build_dependencies(settings)
    try:
        if args.sweep_jobs:
            cutoff = datetime.now(timezone.utc) - timedelta(days=settings.job_retention_days)
            count = deps.job_store.sweep_terminal(settings.tenant_id, cutoff)
            print(f"Swept {count} expired job row(s).")
            return 0

        if args.compact and not args.claim_id and not args.sweep_jobs:
            if not hasattr(deps.vector_store, "compact"):
                print("compact is SQLite-only; run VACUUM on Postgres")
                return 0
            deps.vector_store.compact()
            print("Compacted the vector store.")
            return 0

        if not args.claim_id:
            parser.error("--claim-id is required unless --sweep-jobs or a lone --compact is given")

        try:
            validate_claim_id(args.claim_id)
        except ValueError as exc:
            print(f"Invalid claim id: {exc}", file=sys.stderr)
            return 1

        if not args.yes:
            document_count = len(deps.vector_store.get_claim_documents(args.claim_id))
            job_count = deps.job_store.count_for_claim(settings.tenant_id, args.claim_id)
            print(
                f"Would delete {document_count} document(s) and {job_count} job row(s) "
                f"for claim {args.claim_id!r}. Re-run with --yes to delete."
            )
            return 0

        try:
            result = purge_claim(
                vector_store=deps.vector_store,
                job_store=deps.job_store,
                tenant_id=settings.tenant_id,
                claim_id=args.claim_id,
            )
        except LegalHoldError as exc:
            print(f"Refused: {exc}", file=sys.stderr)
            return 3
        except ValueError as exc:
            print(f"Invalid claim id: {exc}", file=sys.stderr)
            return 1
        except ClaimPurgeConflict as exc:
            print(f"Conflict: {exc}", file=sys.stderr)
            return 2

        cleanup = {"source_cleanup": "failed"} if result.cleanup_failed else {}
        deps.audit_sink.record(
            {
                "event": "claim_purge",
                "request_id": f"cli_{uuid.uuid4().hex}",
                "tenant_id": settings.tenant_id,
                "subject": f"cli:{getpass.getuser()}",
                "claim_id": args.claim_id,
                "outcome": "held" if result.held else "partial" if result.changed else "purged",
                "document_count": result.documents_deleted,
                "job_count": result.jobs_deleted,
                **cleanup,
            }
        )
        print(
            f"Deleted {result.documents_deleted} document(s) and {result.jobs_deleted} "
            f"job row(s) for claim {args.claim_id!r}."
        )

        if args.compact:
            if not hasattr(deps.vector_store, "compact"):
                print("compact is SQLite-only; run VACUUM on Postgres")
            else:
                deps.vector_store.compact()
                print("Compacted the vector store.")
        if result.cleanup_failed:
            print(f"{result.cleanup_failed} source file(s) could not be removed; an operator must clean them up.",
                  file=sys.stderr)
        if result.held:
            print("Stopped part way: a legal hold was placed while the purge ran. The rest is kept.", file=sys.stderr)
            return 3
        if result.changed:
            print("A document was added while the purge ran and was kept. Run the purge again to delete it.",
                  file=sys.stderr)
        return 1 if result.cleanup_failed or result.changed else 0
    finally:
        deps.queue.close()


if __name__ == "__main__":
    sys.exit(main())
