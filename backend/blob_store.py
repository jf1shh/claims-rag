from __future__ import annotations

import logging
import os
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path
from urllib.parse import quote

import boto3
import botocore

logger = logging.getLogger(__name__)

# Lowered from 3600s (audit finding F): a presigned download URL is bearer
# proof of access for its whole lifetime once minted -- a short TTL limits
# how long a leaked/logged URL stays usable.
PRESIGN_EXPIRES_SECONDS = 300


class DocumentBlobStore(ABC):
    @abstractmethod
    def put(self, key: str, content: bytes, content_type: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def get(self, key: str) -> bytes:
        raise NotImplementedError

    @abstractmethod
    def delete(self, key: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def create_download_url(self, key: str, expires_seconds: int, filename: str | None = None) -> str:
        raise NotImplementedError


class LocalDocumentBlobStore(DocumentBlobStore):
    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        if not key or "\x00" in key:
            raise ValueError("invalid blob key")
        if any(part in {"", ".", ".."} for part in Path(key).parts):
            raise ValueError("blob key contains an invalid path segment")
        candidate = (self.root / key).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError("blob key escapes storage root") from exc
        return candidate

    def put(self, key: str, content: bytes, content_type: str) -> None:
        del content_type  # reserved for the object-storage adapter
        destination = self._path(key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def get(self, key: str) -> bytes:
        path = self._path(key)
        if not path.is_file():
            raise FileNotFoundError(key)
        return path.read_bytes()

    def delete(self, key: str) -> None:
        path = self._path(key)
        if path.exists():
            path.unlink()

    def create_download_url(self, key: str, expires_seconds: int, filename: str | None = None) -> str:
        del filename  # served through the API's own content-disposition, not a direct URL
        if expires_seconds <= 0:
            raise ValueError("expires_seconds must be positive")
        self._path(key)
        return f"/api/blobs/{key}"


class S3DocumentBlobStore(DocumentBlobStore):
    """Object-storage adapter backed by an S3-compatible service (AWS S3, MinIO,
    LocalStack, …). Keys are addressed under a tenant-scoped prefix so one bucket
    can host many tenants/claims without cross-tenant key collisions.

    The client honors the standard AWS credential chain (env vars, shared config,
    IAM role) and is therefore usable unchanged against a real bucket or a
    mock -- moto for hermetic tests, or MinIO/LocalStack via ``S3_ENDPOINT_URL``.
    """

    def __init__(
        self,
        bucket: str,
        tenant_id: str,
        region: str = "us-east-1",
        endpoint_url: str | None = None,
        sse_kms_key_id: str | None = None,
    ):
        if not bucket.strip():
            raise ValueError("S3 bucket name must not be empty")
        if not tenant_id.strip():
            raise ValueError("tenant_id must not be empty")
        self.bucket = bucket
        self.tenant_id = tenant_id
        self.endpoint_url = endpoint_url
        self.sse_kms_key_id = sse_kms_key_id
        client_kwargs: dict = {"region_name": region, "endpoint_url": endpoint_url} if endpoint_url else {"region_name": region}
        self._client = boto3.client("s3", **client_kwargs)

    def _object_key(self, key: str) -> str:
        if not key or "\x00" in key or key.startswith("/"):
            raise ValueError("invalid blob key")
        if any(part in {"", ".", ".."} for part in key.split("/")):
            raise ValueError("blob key contains an invalid path segment")
        # Namespace every object under the tenant so one bucket never mixes tenants.
        return f"{self.tenant_id}/{key}"

    def put(self, key: str, content: bytes, content_type: str) -> None:
        params: dict = {
            "Bucket": self.bucket,
            "Key": self._object_key(key),
            "Body": content,
            "ContentType": content_type or "application/octet-stream",
        }
        if self.sse_kms_key_id:
            params["ServerSideEncryption"] = "aws:kms"
            params["SSEKMSKeyId"] = self.sse_kms_key_id
        self._client.put_object(**params)

    def get(self, key: str) -> bytes:
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=self._object_key(key))
        except botocore.exceptions.ClientError as exc:
            # As the local store reports it; anything else may be an outage worth a retry.
            if exc.response["Error"]["Code"] == "NoSuchKey":
                raise FileNotFoundError(key) from exc
            raise
        try:
            return response["Body"].read()
        finally:
            response["Body"].close()

    def delete(self, key: str) -> None:
        # S3/DC delete is idempotent; deleting a missing object is a no-op,
        # mirroring LocalDocumentBlobStore.delete.
        object_key = self._object_key(key)
        try:
            to_delete = self._list_versions(object_key)
        except botocore.exceptions.ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code", "Unknown")
            if error_code not in {"AccessDenied", "NotImplemented"}:
                raise
            logger.warning(
                "Falling back to plain delete; version listing failed (%s)", error_code
            )
            self._client.delete_object(Bucket=self.bucket, Key=object_key)
            return

        if not to_delete:
            self._client.delete_object(Bucket=self.bucket, Key=object_key)
            return

        for start in range(0, len(to_delete), 1000):
            batch = to_delete[start : start + 1000]
            response = self._client.delete_objects(
                Bucket=self.bucket, Delete={"Objects": batch}
            )
            errors = response.get("Errors") or []
            if errors:
                raise botocore.exceptions.ClientError(
                    {"Error": errors[0]}, "DeleteObjects"
                )

    def _list_versions(self, object_key: str) -> list[dict]:
        paginator = self._client.get_paginator("list_object_versions")
        to_delete: list[dict] = []
        for page in paginator.paginate(Bucket=self.bucket, Prefix=object_key):
            for version in page.get("Versions", []):
                if version["Key"] == object_key:
                    to_delete.append({"Key": object_key, "VersionId": version["VersionId"]})
            for marker in page.get("DeleteMarkers", []):
                if marker["Key"] == object_key:
                    to_delete.append({"Key": object_key, "VersionId": marker["VersionId"]})
        return to_delete

    def create_download_url(self, key: str, expires_seconds: int, filename: str | None = None) -> str:
        if expires_seconds <= 0:
            raise ValueError("expires_seconds must be positive")
        params = {"Bucket": self.bucket, "Key": self._object_key(key)}
        if filename:
            encoded = quote(filename, safe="")
            params["ResponseContentDisposition"] = f"attachment; filename*=UTF-8''{encoded}"
        return self._client.generate_presigned_url(
            "get_object",
            Params=params,
            ExpiresIn=expires_seconds,
        )
