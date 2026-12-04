"""Creates the AWS resources the simulated production stack needs, against an
emulator endpoint (moto server): the versioned document bucket, a KMS key for SSE-KMS,
and the ingestion queue with its dead-letter queue.

Prints the values the app needs as KEY=value lines (an env file).
Idempotent: a second run finds the same resources.

Run: python init_aws.py --endpoint http://moto:5000 [--out stack.env]
"""
from __future__ import annotations

import argparse
import json

import boto3

BUCKET = "claimsrag-documents"
KEY_ALIAS = "alias/claimsrag-documents"
QUEUE = "claimsrag-ingestion"
DLQ = "claimsrag-ingestion-dlq"


def ensure_bucket(s3) -> None:
    if BUCKET not in [bucket["Name"] for bucket in s3.list_buckets()["Buckets"]]:
        s3.create_bucket(Bucket=BUCKET)
    s3.put_public_access_block(Bucket=BUCKET, PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    # Versioned, as docs/operations/backup-restore.md asks of a real bucket: a delete made outside
    # the application leaves a delete marker that scripts/reconcile_storage.py can remove, while
    # the application's own deletes remove every version (a purge stays final).
    s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    common = {"endpoint_url": args.endpoint, "region_name": args.region}

    ensure_bucket(boto3.client("s3", **common))

    kms = boto3.client("kms", **common)
    aliases = {alias["AliasName"]: alias.get("TargetKeyId") for alias in kms.list_aliases()["Aliases"]}
    key_id = aliases.get(KEY_ALIAS)
    if not key_id:
        key_id = kms.create_key(Description="ClaimsRAG document encryption (stack test)")["KeyMetadata"]["KeyId"]
        kms.create_alias(AliasName=KEY_ALIAS, TargetKeyId=key_id)
    key_arn = kms.describe_key(KeyId=key_id)["KeyMetadata"]["Arn"]

    sqs = boto3.client("sqs", **common)
    dlq_url = sqs.create_queue(QueueName=DLQ)["QueueUrl"]
    dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    queue_url = sqs.create_queue(QueueName=QUEUE, Attributes={
        "VisibilityTimeout": "60",
        "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "5"}),
    })["QueueUrl"]

    # S3_SSE_KMS_KEY_ID may also be the alias (KEY_ALIAS), which survives a key rotation.
    lines = [f"OBJECT_STORAGE_BUCKET={BUCKET}", f"S3_SSE_KMS_KEY_ID={key_arn}",
             f"SQS_QUEUE_URL={queue_url}", f"SQS_DLQ_URL={dlq_url}"]
    text = "\n".join(lines) + "\n"
    print(text, end="")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
