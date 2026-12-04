"""Index and document storage agree (scripts/reconcile_storage.py).

The database and the object storage are backed up and restored separately, so after a restore
they can disagree. The reconciliation is what tells an operator which source documents to
bring back from storage versioning.
"""

import json
import sys
from dataclasses import replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app_factory import create_app  # noqa: E402
from config import Settings  # noqa: E402
from scripts.reconcile_storage import main, reconcile  # noqa: E402


class _Embedder:
    def embed_chunks(self, chunks):
        return [[1.0] + [0.0] * 383 for _ in chunks]

    def embed_query(self, query):
        return [1.0] + [0.0] * 383


def _settings(tmp_path) -> Settings:
    return replace(Settings(), rag_db_path=tmp_path / "rag.db", stored_documents_dir=tmp_path / "docs",
                   jobs_db_path=tmp_path / "jobs.db", audit_log_path=tmp_path / "audit.jsonl", llm_provider="none")


def _store(tmp_path):
    store = create_app(_settings(tmp_path)).state.runtime.vector_store
    store.add_document("policy.txt", "txt", 6, "POLICY", _Embedder())
    store.add_document("estimate.txt", "txt", 8, "ESTIMATE", _Embedder(), claim_id="claim-1")
    return store


def test_given_every_source_is_in_storage_then_the_index_and_storage_agree(tmp_path):
    result = reconcile(_store(tmp_path))

    assert result == {"ok": True, "documents_with_a_source": 2, "objects_in_storage": 2,
                      "missing": [], "unreferenced": 0}


def test_given_a_source_object_was_lost_then_it_is_reported_by_key(tmp_path):
    from backend.source_storage import source_store

    store = _store(tmp_path)
    lost = store.get_blob_key("policy.txt")
    source_store(store).delete(lost)

    result = reconcile(store)

    assert result["ok"] is False
    assert result["missing"] == [lost]
    assert result["documents_with_a_source"] == 2 and result["objects_in_storage"] == 1


def test_given_an_object_no_document_points_at_then_it_is_counted_but_not_a_failure(tmp_path):
    from backend.source_storage import stage_source

    store = _store(tmp_path)
    stage_source(store, "orphan.txt", "txt", "ORPHAN")

    result = reconcile(store)

    assert result["ok"] is True
    assert result["unreferenced"] == 1 and result["missing"] == []


def test_given_a_lost_source_then_the_command_exits_one_and_prints_the_tenant(tmp_path, monkeypatch, capsys):
    from backend.source_storage import source_store

    store = _store(tmp_path)
    lost = store.get_blob_key("estimate.txt", claim_id="claim-1")
    source_store(store).delete(lost)
    monkeypatch.setattr("config.get_settings", lambda: _settings(tmp_path))

    assert main([]) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["missing"] == [lost]
    assert printed["tenant_id"] == Settings().tenant_id


# --------------------------------------------------------------------------- #
# A versioned S3 bucket: bring back what was deleted outside the application
# --------------------------------------------------------------------------- #


def _versioned_s3_store(tmp_path):
    import boto3

    from backend.blob_store import S3DocumentBlobStore
    from backend.rag_engine import SQLiteVectorStore

    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket="drill-bucket")
    client.put_bucket_versioning(Bucket="drill-bucket", VersioningConfiguration={"Status": "Enabled"})
    blobs = S3DocumentBlobStore(bucket="drill-bucket", tenant_id="tenant-a")
    store = SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"), blob_store=blobs)
    store.add_document("policy.txt", "txt", 6, "POLICY", _Embedder())
    return client, store


def test_given_an_object_deleted_outside_the_application_then_restore_deleted_brings_it_back(tmp_path):
    from moto import mock_aws

    from scripts.reconcile_storage import restore_deleted

    with mock_aws():
        client, store = _versioned_s3_store(tmp_path)
        key = store.get_blob_key("policy.txt")
        client.delete_object(Bucket="drill-bucket", Key=f"tenant-a/{key}")  # leaves a delete marker
        assert reconcile(store)["missing"] == [key]

        assert restore_deleted(store, [key]) == [key]

        assert reconcile(store)["ok"] is True
        assert store.get_document_content("policy.txt") == "POLICY"


def test_given_a_document_deleted_through_the_application_then_nothing_is_left_to_restore(tmp_path):
    """A delete or a purge must be final, even on a bucket that keeps versions."""
    from moto import mock_aws

    from backend.source_storage import source_store
    from scripts.reconcile_storage import restore_deleted

    with mock_aws():
        client, store = _versioned_s3_store(tmp_path)
        key = store.get_blob_key("policy.txt")
        source_store(store).delete(key)

        assert restore_deleted(store, [key]) == []
        listing = client.list_object_versions(Bucket="drill-bucket", Prefix=f"tenant-a/{key}")
        assert not listing.get("Versions") and not listing.get("DeleteMarkers")


def test_given_local_disk_storage_then_restore_deleted_says_it_needs_versioned_s3(tmp_path, monkeypatch, capsys):
    from backend.source_storage import source_store

    store = _store(tmp_path)
    source_store(store).delete(store.get_blob_key("policy.txt"))
    monkeypatch.setattr("config.get_settings", lambda: _settings(tmp_path))

    assert main(["--restore-deleted"]) == 2
    assert "versioned S3" in capsys.readouterr().err
