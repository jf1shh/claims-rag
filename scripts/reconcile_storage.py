"""Checks that the index and the document storage agree, for the configured tenant.

The database and the object storage are backed up and restored separately, so after a restore
(or a bucket lifecycle rule, or a manual delete) they can disagree:

* **missing**: the index points at a source document that is not in storage. Citations still
  show the indexed text, but downloading the original fails. On a versioned S3 bucket,
  `--restore-deleted` brings back every missing object whose newest version is a delete marker
  (a delete made outside the application). Otherwise delete the document and upload it again.
* **unreferenced**: an object no index row points at. Harmless; remove it with
  `scripts/collect_source_garbage.py --apply` (with the API and workers stopped).

Exit code 0 when nothing is missing, 1 otherwise. Prints JSON.

    python scripts/reconcile_storage.py
    python scripts/reconcile_storage.py --restore-deleted
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def reconcile(store) -> dict:
    from scripts.collect_source_garbage import inventory

    referenced, stored = inventory(store)
    missing = sorted(referenced - stored)
    return {
        "ok": not missing,
        "documents_with_a_source": len(referenced),
        "objects_in_storage": len(stored),
        "missing": missing,
        "unreferenced": len(stored - referenced),
    }


def restore_deleted(store, keys) -> list[str]:
    """Removes the delete marker from each key whose newest version is one. Returns the keys restored.

    The application deletes every version of an object on purpose (a document delete or a claim
    purge must be final), so a delete marker means the object was deleted some other way: a
    lifecycle rule, the console, another credential. Keys with no versions left stay missing.
    """
    from backend.blob_store import S3DocumentBlobStore
    from backend.source_storage import source_store

    blobs = source_store(store)
    if not isinstance(blobs, S3DocumentBlobStore):
        raise ValueError("--restore-deleted needs versioned S3 storage; this deployment stores documents on local disk")
    restored = []
    for key in keys:
        object_key = blobs._object_key(key)
        listing = blobs._client.list_object_versions(Bucket=blobs.bucket, Prefix=object_key)
        markers = [marker for marker in listing.get("DeleteMarkers", [])
                   if marker["Key"] == object_key and marker.get("IsLatest")]
        has_content = any(version["Key"] == object_key for version in listing.get("Versions", []))
        if not markers or not has_content:
            continue
        blobs._client.delete_object(Bucket=blobs.bucket, Key=object_key, VersionId=markers[0]["VersionId"])
        restored.append(key)
    return restored


def main(argv=None) -> int:
    from app_factory import build_dependencies
    from config import get_settings

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--restore-deleted", action="store_true",
                        help="Remove the delete marker from missing objects in a versioned S3 bucket, then check again.")
    args = parser.parse_args(argv)
    settings = get_settings()
    dependencies = build_dependencies(settings)
    try:
        result = {"tenant_id": settings.tenant_id, **reconcile(dependencies.vector_store)}
        if args.restore_deleted and result["missing"]:
            restored = restore_deleted(dependencies.vector_store, result["missing"])
            result = {"tenant_id": settings.tenant_id, **reconcile(dependencies.vector_store), "restored": restored}
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    finally:
        dependencies.queue.close()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
