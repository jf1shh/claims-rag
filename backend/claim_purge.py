"""Claim purge (M12c-E, enterprise audit finding #6): deletes a whole claim --
its indexed documents and ingestion job rows -- used by both the admin API
(DELETE /api/claims/{claim_id}) and the CLI (scripts/purge_claim.py)."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from backend.legal_hold import LegalHoldError
from backend.source_storage import SourceCleanupError

logger = logging.getLogger(__name__)

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class ClaimPurgeConflict(Exception):
    """Raised when the claim has ingestion jobs still in progress -- no
    document or job row is deleted when this is raised."""


@dataclass(frozen=True)
class PurgeResult:
    documents_deleted: int
    jobs_deleted: int
    # The claim still holds a document or a running job: one that was not planned, or one that
    # arrived while the purge ran.
    changed: bool = False
    # Documents that are deleted but whose source file is still in storage.
    cleanup_failed: int = 0
    # A hold placed while the purge ran stopped it: what it deleted before that is gone.
    held: bool = False


def validate_claim_id(claim_id: str) -> None:
    if not isinstance(claim_id, str) or not claim_id:
        raise ValueError("claim_id must be a non-empty string")
    if len(claim_id) > 128:
        raise ValueError("claim_id must be at most 128 characters")
    if _CONTROL_CHARS.search(claim_id):
        raise ValueError("claim_id must not contain control characters")
    if "/" in claim_id or "\\" in claim_id:
        raise ValueError("claim_id must not contain path separators")


def purge_claim(*, vector_store, job_store, tenant_id: str, claim_id: str, legal_holds=None,
                planned: dict[str, str] | None = None) -> PurgeResult:
    """Deletes every document attached to ``claim_id`` and then its job rows.

    Refuses (``ClaimPurgeConflict``, nothing deleted) while any ingestion job
    for the claim is still in flight, and (``LegalHoldError``, nothing deleted)
    while the claim is under legal hold. A hold that arrives after a document is gone stops the
    purge there, and the result says ``held``. Idempotent: a claim with no documents
    and no jobs returns zeros rather than erroring.

    ``planned`` (filename to storage key, as ``get_blob_key`` gave it) limits the purge to those
    versions: a document that is new or was replaced since stays, the job rows stay with it, and
    the result says ``changed``. Without it, everything in the claim goes, except what is uploaded
    while the purge runs, a new version of a listed file included: that keeps its job row, and the
    result says ``changed`` too.
    """
    validate_claim_id(claim_id)
    # Checked before the first delete, so a held claim is never half purged. The holds the store
    # was built with are used when the caller passes none.
    holds = legal_holds if legal_holds is not None else getattr(vector_store, "_legal_holds", None)
    if holds is not None:
        holds.ensure_not_held(claim_id, "purge", fresh=True)
    if job_store.active_jobs_for_claim(tenant_id, claim_id) > 0:
        raise ClaimPurgeConflict(f"claim {claim_id!r} has ingestion jobs in progress")

    documents_deleted = cleanup_failed = 0
    listed = [document["filename"] for document in vector_store.get_claim_documents(claim_id)]
    if planned is None:
        # Noted before the first delete. A document that is already gone has no key and is left out.
        versions = {name: key for name in listed if (key := vector_store.get_blob_key(name, claim_id))}
    else:
        versions = {name: planned[name] for name in listed if name in planned}
    for filename, key in versions.items():
        try:
            documents_deleted += bool(vector_store.delete_document(filename, claim_id, only_key=key))
        except SourceCleanupError as exc:
            # The row is already gone: stopping here would leave the claim half purged and unrecorded.
            logger.error("source file left after purge (%s); operator cleanup required", type(exc).__name__)
            documents_deleted += 1
            cleanup_failed += 1
        except LegalHoldError:
            if not documents_deleted:
                raise
            return PurgeResult(documents_deleted=documents_deleted, jobs_deleted=0, held=True,
                               cleanup_failed=cleanup_failed)
    # What was added meanwhile stays, and so do its job rows. Jobs are read before documents: one
    # that finishes between the two reads then shows as a document.
    checked = datetime.now(timezone.utc)
    running = job_store.active_jobs_for_claim(tenant_id, claim_id) > 0
    kept = [document["filename"] for document in vector_store.get_claim_documents(claim_id)]
    changed = running or bool(kept)
    jobs_deleted = 0
    # A job that was running can finish before the rows are deleted, and its document is not in `kept`.
    if not running and (planned is None or not changed):
        if holds is not None:
            try:
                holds.ensure_not_held(claim_id, "purge", fresh=True)
            except LegalHoldError:
                if not documents_deleted:
                    raise
                return PurgeResult(documents_deleted=documents_deleted, jobs_deleted=0, held=True,
                                   cleanup_failed=cleanup_failed)
        jobs_deleted = job_store.delete_for_claim(tenant_id, claim_id, finished_by=checked, keep_files=kept)
    return PurgeResult(documents_deleted=documents_deleted, jobs_deleted=jobs_deleted, changed=changed,
                       cleanup_failed=cleanup_failed)
