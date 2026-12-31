"""Removes the documents of claims that are past their retention period.

A claim's documents expire together, when the newest of them was uploaded more than
`--older-than-days` ago. Global documents (guidelines, endorsements, state codes) are reference
material and are never expired here.

    # Report what would be removed. Deletes nothing.
    python scripts/expire_documents.py --older-than-days 2555

    # Only claims the claims system reports as closed, and delete.
    python scripts/expire_documents.py --older-than-days 2555 --require-status closed --apply

A claim is left alone, and reported, when:

  held            it is under legal hold (LEGAL_HOLDS_FILE), or every delete is frozen
  busy            it has an upload or delete still in progress
  changed         its documents changed between the plan and the purge
  status          --require-status was given and the claims system reports another status
  status_unknown  --require-status was given and the claims system does not know the claim
  undated         its upload date cannot be read

With --require-status, a claims system that cannot be reached stops the run before anything is
deleted: a guess about whether a claim is closed is not good enough to delete on.

Each claim removed is recorded as a `claim_purge` audit event with `reason: "retention"`. The
removal goes through the same purge the admin API uses, so the indexed text, the embeddings, the
stored source file (every version, on a versioned bucket) and the job rows all go.

Prints JSON. Exit code 0: the run finished. 1: at least one claim could not be removed, or a
removed claim left a source file that an operator must clean up (`source_cleanup: failed`).
2: the run could not start.
"""
import argparse
import getpass
import json
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_DATE_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d")


def _parse_uploaded_at(value) -> datetime | None:
    """The stores write `uploaded_at` as local time text without a zone."""
    if not isinstance(value, str):
        return None
    text = value.strip()[:19]
    for pattern in _DATE_FORMATS:
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    return None


def plan(*, vector_store, job_store, legal_holds, claims_source, tenant_id: str, older_than_days: int,
         require_status=(), now: datetime | None = None) -> list[dict]:
    """One decision per claim that has documents. Deletes nothing.

    Raises ClaimsSourceUnavailable when a status is required and the claims system cannot answer.
    """
    cutoff = (now or datetime.now()) - timedelta(days=older_than_days)
    wanted = {status.strip().lower() for status in require_status if status.strip()}
    decisions = []
    for row in vector_store.claim_document_summary():
        claim_id = row["claim_id"]
        decision = {"claim_id": claim_id, "documents": row["documents"], "newest_uploaded_at": row["newest_uploaded_at"]}
        newest = _parse_uploaded_at(row["newest_uploaded_at"])
        if newest is None:
            decision["decision"] = "undated"
        elif newest >= cutoff:
            decision["decision"] = "keep"
        elif legal_holds is not None and legal_holds.is_held(claim_id):
            decision["decision"] = "held"
        elif job_store.active_jobs_for_claim(tenant_id, claim_id) > 0:
            decision["decision"] = "busy"
        elif wanted:
            status = claims_source.status(claim_id) if claims_source is not None else None
            if status is None:
                decision["decision"] = "status_unknown"
            elif str(status).strip().lower() not in wanted:
                decision["decision"], decision["status"] = "status", str(status)[:60]
            else:
                decision["decision"], decision["status"] = "expire", str(status)[:60]
        else:
            decision["decision"] = "expire"
        decisions.append(decision)
    return decisions


def apply(decisions: list[dict], *, vector_store, job_store, legal_holds, audit_sink, tenant_id: str,
          older_than_days: int, subject: str) -> list[dict]:
    """Purges every claim marked `expire` and records it. Returns the decisions with the outcome."""
    from backend.claim_purge import ClaimPurgeConflict, purge_claim
    from backend.legal_hold import LegalHoldError

    for decision in decisions:
        if decision["decision"] != "expire":
            continue
        claim_id = decision["claim_id"]
        # A plan over many claims takes a while; a document uploaded since then keeps the claim.
        # The versions to delete are noted before that check, so an upload that finishes after it
        # is not among them.
        # A document already gone has no key, and is left out: no key would mean "delete whatever is there".
        try:
            planned = vector_store.claim_blob_keys(claim_id)
            current = next((row for row in vector_store.claim_document_summary() if row["claim_id"] == claim_id), None)
            # The count too: a document copied in with its old date does not change the newest one.
            if (current is None or current["newest_uploaded_at"] != decision["newest_uploaded_at"]
                    or current["documents"] != decision.get("documents", current["documents"])):
                decision["decision"] = "changed"
                continue
            result = purge_claim(vector_store=vector_store, job_store=job_store, tenant_id=tenant_id,
                                 claim_id=claim_id, legal_holds=legal_holds, planned=planned)
        except LegalHoldError:
            decision["decision"] = "held"  # placed between the plan and the purge
            continue
        except ClaimPurgeConflict:
            decision["decision"] = "busy"
            continue
        except Exception as exc:  # noqa: BLE001 - one claim's failure must not stop the others
            decision["decision"], decision["error"] = "error", type(exc).__name__
            continue
        if result.changed and not result.documents_deleted:
            decision["decision"] = "changed"
            continue
        outcome = "held" if result.held else "partial" if result.changed else "purged"
        cleanup = {"source_cleanup": "failed"} if result.cleanup_failed else {}
        decision.update(cleanup)
        audit_sink.record({
            "event": "claim_purge", "request_id": f"cli_{uuid.uuid4().hex}", "tenant_id": tenant_id,
            "subject": subject, "claim_id": claim_id, "outcome": outcome,
            "reason": "retention", "retention_days": older_than_days,
            "newest_uploaded_at": decision["newest_uploaded_at"],
            "document_count": result.documents_deleted, "job_count": result.jobs_deleted, **cleanup,
        })
        decision["decision"] = {"held": "held", "partial": "changed", "purged": "expired"}[outcome]
        decision["documents_deleted"], decision["jobs_deleted"] = result.documents_deleted, result.jobs_deleted
    return decisions


def _summary(decisions: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for decision in decisions:
        counts[decision["decision"]] = counts.get(decision["decision"], 0) + 1
    return dict(sorted(counts.items()))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--older-than-days", type=int, required=True,
                        help="Retention period: a claim expires when its newest document is older than this.")
    parser.add_argument("--require-status", action="append", default=[], metavar="STATUS",
                        help="Only expire claims the claims system reports with this status. May be repeated.")
    parser.add_argument("--apply", action="store_true", help="Delete. Without it, only report.")
    args = parser.parse_args(argv)
    if args.older_than_days < 1:
        parser.error("--older-than-days must be at least 1")

    from app_factory import build_dependencies
    from backend.claims_source import ClaimsSourceUnavailable
    from config import get_settings

    settings = get_settings()
    if args.require_status and settings.resolved_claims_source == "none":
        print(json.dumps({"ok": False, "error": "--require-status needs a claims system (CLAIMS_SOURCE)"}), file=sys.stderr)
        return 2
    deps = build_dependencies(settings)
    try:
        common = {"vector_store": deps.vector_store, "job_store": deps.job_store, "legal_holds": deps.legal_holds,
                  "tenant_id": settings.tenant_id, "older_than_days": args.older_than_days}
        try:
            decisions = plan(claims_source=deps.claims_source, require_status=args.require_status, **common)
        except ClaimsSourceUnavailable:
            print(json.dumps({"ok": False, "error": "the claims system is unavailable; nothing was deleted"}), file=sys.stderr)
            return 2
        if args.apply:
            decisions = apply(decisions, audit_sink=deps.audit_sink, subject=f"cli:{getpass.getuser()}", **common)
        acted = [d for d in decisions if d["decision"] != "keep"]
        failed = any(d["decision"] == "error" or "source_cleanup" in d for d in decisions)
        print(json.dumps({
            "ok": not failed,
            "applied": args.apply, "tenant_id": settings.tenant_id, "older_than_days": args.older_than_days,
            "require_status": sorted({s.strip().lower() for s in args.require_status}),
            "claims_with_documents": len(decisions), "summary": _summary(decisions), "claims": acted,
        }, indent=2, sort_keys=True))
        return 1 if failed else 0
    finally:
        if deps.claims_source is not None:
            deps.claims_source.close()
        deps.queue.close()


if __name__ == "__main__":
    raise SystemExit(main())
