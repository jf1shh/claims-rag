"""End-to-end test of the simulated production stack.

Drives a running ClaimsRAG (APP_ENV=production) through its public HTTP API the
way a client would, and then looks behind it at the emulated AWS services:

* authentication: no token, a forged token, a token for another tenant;
* role checks: an adjuster may not upload a global guideline;
* async ingestion: upload -> S3 staging -> SQS -> worker -> Postgres, polled
  through /api/jobs on the *other* replica when APP_URL_2 is set;
* retrieval and generation through the OpenAI-compatible model endpoint,
  buffered and streamed;
* download through a presigned S3 URL, byte for byte;
* the stored object is encrypted with the configured KMS key (SSE-KMS);
* the queue and its dead-letter queue are empty afterwards;
* /metrics refuses a request without its token and serves one with it;
* document currency: a retired document stays listed and downloadable and is
  never a source, on either replica, until its dates are cleared;
* two tenants in one deployment (when OIDC_SECOND_TENANT_CLIENT_ID is set): the
  same user, claim ids and filename in each, and neither sees, changes or is
  bound by anything of the other's;
* deletion removes the document from the index and the object from S3.

Everything is configured by environment variables so the same script runs
inside the Compose network (deploy/stack/docker-compose.yml) and against
processes on localhost. Exit code 0 when every check passed.

Needs `requests` and `boto3` (both are in the application image).
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
import uuid

import boto3
import requests

APP_URL = os.environ.get("APP_URL", "http://127.0.0.1:8000").rstrip("/")
APP_URL_2 = (os.environ.get("APP_URL_2") or APP_URL).rstrip("/")
TOKEN_URL = os.environ["OIDC_TOKEN_URL"]
CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "claimsrag-api")
# A second client of the same issuer whose tokens carry another tenant but name
# this API as their audience: correctly signed, and still not allowed in.
OTHER_TENANT_CLIENT_ID = os.environ.get("OIDC_OTHER_TENANT_CLIENT_ID", "other-tenant-portal")
# A client whose tokens carry the second tenant the deployment serves. Unset: it serves one.
SECOND_TENANT_CLIENT_ID = os.environ.get("OIDC_SECOND_TENANT_CLIENT_ID", "")
SECOND_TENANT = os.environ.get("SECOND_TENANT_ID", "")
PASSWORD = os.environ.get("STACK_USER_PASSWORD", "stack-test-password")
TENANT = os.environ.get("TENANT_ID", "acme-insurance")
AWS_ENDPOINT = os.environ["S3_ENDPOINT_URL"]
BUCKET = os.environ["OBJECT_STORAGE_BUCKET"]
KMS_KEY = os.environ["S3_SSE_KMS_KEY_ID"]
QUEUE_URL = os.environ["SQS_QUEUE_URL"]
DLQ_URL = os.environ["SQS_DLQ_URL"]
LLM_URL = os.environ.get("LLM_BASE_URL", "").rstrip("/")
METRICS_TOKEN = os.environ.get("METRICS_TOKEN", "")
CLAIMS_URL = os.environ.get("CLAIMS_API_URL", "").rstrip("/")
CLAIMS_TOKEN = os.environ.get("CLAIMS_API_TOKEN", "")
# A claim the stack's LEGAL_HOLDS_FILE names. Unset: the legal hold checks are skipped.
HELD_CLAIM_ID = os.environ.get("HELD_CLAIM_ID", "")
REGION = os.environ.get("S3_REGION", "us-east-1")
TIMEOUT = 30

_failures: list[str] = []
_passed = 0


def check(name: str, ok: bool, detail: object = "") -> bool:
    global _passed
    if ok:
        _passed += 1
        print(f"  ok    {name}")
    else:
        _failures.append(name)
        print(f"  FAIL  {name}: {str(detail)[:600]}")
    return ok


def token_for(username: str, client_id: str = CLIENT_ID, wait_seconds: float = 0) -> str:
    """Password grant against the identity provider. `wait_seconds` allows for
    an identity provider that is still starting (Keycloak imports its realm on
    first boot)."""
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            response = requests.post(TOKEN_URL, timeout=TIMEOUT, data={
                "grant_type": "password", "client_id": client_id, "username": username, "password": PASSWORD,
            })
            if response.status_code == 200:
                return response.json()["access_token"]
            problem = f"{response.status_code} {response.text[:300]}"
        except requests.RequestException as exc:
            problem = type(exc).__name__
        if time.monotonic() >= deadline:
            raise SystemExit(f"could not get a token for {username} from {TOKEN_URL}: {problem}")
        time.sleep(3)


def describe_token(headers: dict[str, str]) -> str:
    """The claims the API reads, unverified, for a failure message. Test identities only."""
    try:
        segment = headers["Authorization"].split(" ", 1)[1].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    except (KeyError, IndexError, ValueError):
        return "token could not be decoded"
    return json.dumps({name: claims.get(name) for name in ("iss", "aud", "sub", "roles", "tenant_id", "exp")})


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def wait_for_job(base: str, job_id: str, headers: dict[str, str], wanted: str, seconds: float = 90) -> dict:
    deadline = time.monotonic() + seconds
    job: dict = {}
    while time.monotonic() < deadline:
        response = requests.get(f"{base}/api/jobs/{job_id}", headers=headers, timeout=TIMEOUT)
        if response.status_code == 200:
            job = response.json()
            if job.get("status") in {wanted, "failed", "dead_lettered"}:
                return job
        time.sleep(1)
    return job


def claims_system(supervisor: dict[str, str], adjuster: dict[str, str]) -> None:
    """Claim records and assignments come from the claims system (CLAIMS_SOURCE=http,
    CLAIM_ACL_SOURCE=claims-source), not from the image's built-in demo claims."""
    print("claims system")
    system = bearer(CLAIMS_TOKEN)
    response = requests.get(f"{CLAIMS_URL}/claims", headers={"X-Tenant-ID": TENANT}, timeout=TIMEOUT)
    check("the claims system refuses a call without its token", response.status_code == 401, response.status_code)
    alice = requests.get(f"{APP_URL}/api/auth/me", headers=adjuster, timeout=TIMEOUT).json().get("subject")
    # A supervisor assigns one claim to the adjuster, in the claims system.
    response = requests.post(f"{CLAIMS_URL}/stub/assign", headers=system, timeout=TIMEOUT,
                             json={"claim_id": "STK-1001", "assignees": [alice]})
    check("the claim is assigned in the claims system", response.status_code == 200 and bool(alice), response.text)
    served_before = requests.get(f"{CLAIMS_URL}/stub/stats", timeout=TIMEOUT).json()["claim_requests"]

    for base in sorted({APP_URL, APP_URL_2}):
        response = requests.get(f"{base}/api/claims", headers=supervisor, timeout=TIMEOUT)
        queue = response.json() if response.status_code == 200 else []
        check(f"{base} serves the claims system's queue to a supervisor",
              sorted(c.get("id") for c in queue) == ["STK-1001", "STK-1002"], f"{response.status_code} {response.text[:300]}")
        check("and none of the built-in demo claims", not [c for c in queue if str(c.get("id", "")).startswith("#")],
              [c.get("id") for c in queue])
    response = requests.get(f"{APP_URL}/api/claims", headers=adjuster, timeout=TIMEOUT)
    queue = response.json() if response.status_code == 200 else []
    check("an adjuster sees only the claim assigned to them", [c.get("id") for c in queue] == ["STK-1001"],
          f"{response.status_code} {response.text[:300]}")
    check("the queue does not say who else is assigned", not [c for c in queue if "assignees" in c], queue)
    check("amounts sent as numbers are formatted", [c.get("totalEst") for c in queue] == ["$1,010.00"], queue)

    labor = "Is the labor rate on this estimate over the cap?"
    response = requests.post(f"{APP_URL}/api/chat", headers=adjuster, timeout=120,
                             json={"query": labor, "engine": "lm-studio", "claim_id": "STK-1002"})
    check("an adjuster cannot ask about a claim assigned to nobody", response.status_code == 403, response.status_code)
    response = requests.post(f"{APP_URL}/api/chat", headers=adjuster, timeout=120,
                             json={"query": labor, "engine": "lm-studio", "claim_id": "STK-UNKNOWN"})
    check("or about a claim the claims system does not have", response.status_code == 403, response.status_code)
    response = requests.post(f"{APP_URL_2}/api/chat", headers=adjuster, timeout=120,
                             json={"query": labor, "engine": "lm-studio", "claim_id": "STK-1001"})
    answer = str(response.json().get("answer", "")) if response.status_code == 200 else ""
    check("a question about the assigned claim is answered", response.status_code == 200,
          f"{response.status_code} {response.text[:300]}")
    check("with figures computed from the claims system's estimate", "$235" in answer or "235.00" in answer,
          answer[:600])
    served_after = requests.get(f"{CLAIMS_URL}/stub/stats", timeout=TIMEOUT).json()["claim_requests"]
    check("the claims system was called", served_after > served_before, (served_before, served_after))


def legal_hold(supervisor: dict[str, str], run: str) -> None:
    """A claim named in LEGAL_HOLDS_FILE keeps its documents: neither replica deletes, purges or
    replaces them. The document uploaded here therefore stays in the stack, on purpose."""
    print("legal hold")
    filename = f"stack_held_photo_log_{run}.txt"
    body = f"Photo log {run}: twelve photos of the tailgate, taken at the shop on arrival.\n".encode()
    response = requests.post(f"{APP_URL}/api/upload-claim-file", headers=supervisor, timeout=TIMEOUT,
                             data={"claim_id": HELD_CLAIM_ID}, files={"file": (filename, body, "text/plain")})
    accepted = check("a new document can be added to a held claim", response.status_code == 202,
                     f"{response.status_code} {response.text[:300]}")
    if accepted:
        job = wait_for_job(APP_URL_2, response.json()["job_id"], supervisor, "indexed")
        check("and it is indexed", job.get("status") == "indexed", job)
    for base in sorted({APP_URL, APP_URL_2}):
        response = requests.post(f"{base}/api/delete", headers=supervisor, timeout=TIMEOUT,
                                 json={"filename": filename, "claim_id": HELD_CLAIM_ID})
        check(f"{base} refuses to delete it", response.status_code == 409 and "legal hold" in response.text,
              f"{response.status_code} {response.text[:300]}")
    response = requests.post(f"{APP_URL_2}/api/upload-claim-file", headers=supervisor, timeout=TIMEOUT,
                             data={"claim_id": HELD_CLAIM_ID}, files={"file": (filename, b"Replaced.\n", "text/plain")})
    check("an upload that would replace it is refused", response.status_code == 409, f"{response.status_code} {response.text[:300]}")
    admin = bearer(token_for("admin-ada"))
    response = requests.delete(f"{APP_URL}/api/claims/{HELD_CLAIM_ID}", headers=admin, timeout=TIMEOUT)
    check("an admin cannot purge the claim", response.status_code == 409 and "legal hold" in response.text,
          f"{response.status_code} {response.text[:300]}")
    response = requests.get(f"{APP_URL_2}/api/documents/claim/{HELD_CLAIM_ID}", headers=supervisor, timeout=TIMEOUT)
    listed = [row.get("filename") for row in response.json()] if response.status_code == 200 else []
    check("the document is still there", filename in listed, f"{response.status_code} {listed}")


def document_currency(supervisor: dict[str, str], adjuster: dict[str, str], filename: str, question: str) -> None:
    """A retired document stays stored and listed, and stops being retrieved on every replica."""
    print("document currency (a retired document is kept but never cited)")

    def sources() -> list:
        response = requests.post(f"{APP_URL_2}/api/chat", headers=adjuster, timeout=120,
                                 json={"query": question, "engine": "lm-studio"})
        return [s.get("filename") for s in response.json().get("sources", [])] if response.status_code == 200 \
            else [f"chat failed: {response.status_code}"]

    retire = {"filename": filename, "effective_to": "2020-01-01"}
    response = requests.post(f"{APP_URL}/api/documents/currency", headers=adjuster, json=retire, timeout=TIMEOUT)
    check("an adjuster may not retire a document", response.status_code == 403, response.status_code)
    response = requests.post(f"{APP_URL}/api/documents/currency", headers=supervisor, timeout=TIMEOUT,
                             json={"filename": filename, "effective_from": "2021-01-01", "effective_to": "2020-01-01"})
    check("an end date before the start date is 400", response.status_code == 400, response.status_code)
    response = requests.post(f"{APP_URL}/api/documents/currency", headers=supervisor, json=retire, timeout=TIMEOUT)
    row = response.json() if response.status_code == 200 else {}
    check("a supervisor retires it", response.status_code == 200 and row.get("currency") == "retired",
          f"{response.status_code} {response.text}")
    found = sources()
    check("the retired document is not a source (asked on the other replica)", filename not in found, found)
    response = requests.get(f"{APP_URL_2}/api/documents", headers=adjuster, timeout=TIMEOUT)
    listed = {r.get("filename"): r.get("currency") for r in response.json()} if response.status_code == 200 else {}
    check("it is still listed, marked retired", listed.get(filename) == "retired", listed.get(filename))
    response = requests.get(f"{APP_URL_2}/api/documents/download/{filename}", headers=adjuster, timeout=TIMEOUT,
                            allow_redirects=False)
    check("and it can still be downloaded", response.status_code in {302, 307}, response.status_code)
    response = requests.post(f"{APP_URL_2}/api/documents/currency", headers=supervisor, json={"filename": filename},
                             timeout=TIMEOUT)
    row = response.json() if response.status_code == 200 else {}
    check("clearing the dates makes it current", response.status_code == 200 and row.get("currency") == "current",
          f"{response.status_code} {response.text}")
    found = sources()
    check("and it is a source again", filename in found, found)


def tenant_isolation(first: dict[str, str], s3, filename: str, marker: str, run: str) -> None:
    """The same person signs in for another tenant the deployment serves. Everything that could
    be confused is the same on purpose: subject, claim ids and the document's filename."""
    print("a second tenant in the same deployment")
    second = bearer(token_for("supervisor-sam", client_id=SECOND_TENANT_CLIENT_ID))
    me = {}
    for base in sorted({APP_URL, APP_URL_2}):
        # The header and the query name the first tenant. Neither may count.
        response = requests.get(f"{base}/api/auth/me", headers={**second, "X-Tenant-ID": TENANT},
                                params={"tenant_id": TENANT}, timeout=TIMEOUT)
        me = response.json() if response.status_code == 200 else {}
        check(f"{base} serves the tenant in the token", me.get("tenant_id") == SECOND_TENANT,
              f"{response.status_code} {response.text[:300]} token claims: {describe_token(second)}")
        response = requests.get(f"{base}/api/documents", headers=second, timeout=TIMEOUT)
        check("it does not list the first tenant's document", response.status_code == 200 and response.json() == [],
              f"{response.status_code} {response.text[:300]}")
    mine = requests.get(f"{APP_URL}/api/auth/me", headers=first, timeout=TIMEOUT).json()
    check("the subject is the same in both tenants", bool(mine.get("subject")) and mine["subject"] == me.get("subject"), (mine, me))
    for name, response in (
        ("read", requests.get(f"{APP_URL}/api/documents/content/{filename}", headers=second, timeout=TIMEOUT)),
        ("download", requests.get(f"{APP_URL_2}/api/documents/download/{filename}", headers=second, timeout=TIMEOUT,
                                  allow_redirects=False)),
        ("delete", requests.post(f"{APP_URL}/api/delete", headers=second, json={"filename": filename}, timeout=TIMEOUT)),
    ):
        check(f"it cannot {name} it", response.status_code == 404, f"{response.status_code} {response.text[:200]}")

    other_marker = f"HR-{run}"
    body = (f"Glass rider {other_marker}: the windshield deductible is 900 dollars for glass repair "
            "and replacement in the harbor test region.\n").encode()
    response = requests.post(f"{APP_URL}/api/upload", headers=second, files={"file": (filename, body)}, timeout=TIMEOUT)
    if not check("it uploads its own document under the same filename", response.status_code == 202,
                 f"{response.status_code} {response.text[:300]}"):
        return
    job_id = response.json()["job_id"]
    job = wait_for_job(APP_URL_2, job_id, second, "indexed")
    check("which is indexed", job.get("status") == "indexed", job)
    response = requests.get(f"{APP_URL}/api/jobs/{job_id}", headers=first, timeout=TIMEOUT)
    check("the first tenant cannot see that job", response.status_code == 404, response.status_code)

    question = {"query": "What does the glass document say about the windshield deductible?", "engine": "lm-studio"}
    for who, headers, own, foreign in (("first", first, marker, other_marker), ("second", second, other_marker, marker)):
        for base, path in ((APP_URL, "/api/chat"), (APP_URL_2, "/api/chat/stream")):
            response = requests.post(f"{base}{path}", headers=headers, json=question, timeout=120)
            check(f"{path} answers the {who} tenant from its own document only",
                  response.status_code == 200 and own in response.text and foreign not in response.text,
                  f"{response.status_code} {response.text[:500]}")

    owners = sorted(item["Key"].split("/")[0] for item in s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])
                    if item["Key"].endswith(f"/{filename}"))
    check("each tenant's object is under its own prefix", owners == sorted([TENANT, SECOND_TENANT]), owners)

    if CLAIMS_URL:
        insured = {}
        for who, headers in (("first", first), ("second", second)):
            response = requests.get(f"{APP_URL}/api/claims", headers=headers, timeout=TIMEOUT)
            insured[who] = {c.get("id"): c.get("insured") for c in response.json()} if response.status_code == 200 else {}
        check("the same claim ids are different claims in each tenant",
              set(insured["first"]) == set(insured["second"]) and bool(insured["first"])
              and not set(insured["first"].values()) & set(insured["second"].values()), insured)

    if HELD_CLAIM_ID:
        note = f"stack_second_tenant_note_{run}.txt"
        response = requests.post(f"{APP_URL}/api/upload-claim-file", headers=second, timeout=TIMEOUT,
                                 data={"claim_id": HELD_CLAIM_ID}, files={"file": (note, b"A note.\n", "text/plain")})
        if check("it adds a document to its claim of the held id", response.status_code == 202,
                 f"{response.status_code} {response.text[:300]}"):
            wait_for_job(APP_URL, response.json()["job_id"], second, "indexed")
            response = requests.post(f"{APP_URL_2}/api/delete", headers=second, timeout=TIMEOUT,
                                     json={"filename": note, "claim_id": HELD_CLAIM_ID})
            check("and may delete it: the hold is the first tenant's", response.status_code == 202,
                  f"{response.status_code} {response.text[:300]}")
            if response.status_code == 202:
                job = wait_for_job(APP_URL, response.json()["job_id"], second, "deleted")
                check("which the worker carries out", job.get("status") == "deleted", job)

    response = requests.post(f"{APP_URL_2}/api/delete", headers=second, json={"filename": filename}, timeout=TIMEOUT)
    job = wait_for_job(APP_URL, response.json()["job_id"], second, "deleted") if response.status_code == 202 else {}
    check("it deletes its document", job.get("status") == "deleted", f"{response.status_code} {job}")
    response = requests.get(f"{APP_URL}/api/documents/content/{filename}", headers=first, timeout=TIMEOUT)
    check("and the first tenant still has the one of the same name", response.status_code == 200 and marker in response.text,
          f"{response.status_code} {response.text[:300]}")


def queue_depth(sqs, url: str) -> int:
    attributes = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=[
        "ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])["Attributes"]
    return int(attributes["ApproximateNumberOfMessages"]) + int(attributes["ApproximateNumberOfMessagesNotVisible"])


def main() -> int:
    run = uuid.uuid4().hex[:8]
    filename = f"stack_glass_endorsement_{run}.txt"
    marker = f"GE-{run}"
    body = (f"Glass endorsement {marker}: the glass deductible is waived for windshield repair. "
            "Replacement carries a 100 dollar deductible in the stack test region.\n").encode()
    question = f"What does glass endorsement {marker} say about the windshield deductible?"
    aws = {"endpoint_url": AWS_ENDPOINT, "region_name": REGION}
    s3, sqs, kms = boto3.client("s3", **aws), boto3.client("sqs", **aws), boto3.client("kms", **aws)
    # The app may be configured with a key id, an ARN or an alias; S3 reports the key it used.
    key_metadata = kms.describe_key(KeyId=KMS_KEY)["KeyMetadata"]
    acceptable_keys = {KMS_KEY, key_metadata["Arn"], key_metadata["KeyId"]}

    print("health")
    for base in sorted({APP_URL, APP_URL_2}):
        response = requests.get(f"{base}/health/ready", timeout=TIMEOUT)
        check(f"{base} is ready", response.status_code == 200, response.text)

    print("authentication")
    supervisor = bearer(token_for("supervisor-sam", wait_seconds=180))
    adjuster = bearer(token_for("adjuster-alice"))
    response = requests.get(f"{APP_URL}/api/auth/me", timeout=TIMEOUT)
    check("no token is 401", response.status_code == 401, response.status_code)
    response = requests.get(f"{APP_URL}/api/auth/me", headers=bearer("not.a.token"), timeout=TIMEOUT)
    check("a malformed token is 401", response.status_code == 401, response.status_code)
    # Same claims as a real token, signed by a key the issuer does not have.
    header, payload, _signature = supervisor["Authorization"].split(" ", 1)[1].split(".")
    response = requests.get(f"{APP_URL}/api/auth/me", headers=bearer(f"{header}.{payload}.{'A' * 342}"), timeout=TIMEOUT)
    check("a token with a forged signature is 401", response.status_code == 401, response.status_code)
    response = requests.get(f"{APP_URL}/api/auth/me", headers=supervisor, timeout=TIMEOUT)
    me = response.json() if response.status_code == 200 else {}
    check("a supervisor token is accepted", response.status_code == 200,
          f"{response.status_code} {response.text} token claims: {describe_token(supervisor)}")
    check("tenant comes from the token", me.get("tenant_id") == TENANT, me)
    check("roles come from the token", me.get("roles") == ["supervisor"], me)
    check("it is not the development identity", me.get("is_development_identity") is False, me)
    outsider = bearer(token_for("admin-ada", client_id=OTHER_TENANT_CLIENT_ID))
    response = requests.get(f"{APP_URL}/api/auth/me", headers=outsider, timeout=TIMEOUT)
    check("a valid admin token for another tenant is 403", response.status_code == 403, response.status_code)
    response = requests.get(f"{APP_URL}/api/documents", headers=outsider, timeout=TIMEOUT)
    check("and it cannot list documents", response.status_code == 403, response.status_code)

    print("role checks")
    response = requests.post(f"{APP_URL}/api/upload", headers=adjuster, files={"file": (filename, body)},
                             timeout=TIMEOUT)
    check("an adjuster may not upload a global guideline", response.status_code == 403, response.status_code)
    response = requests.post(f"{APP_URL}/api/delete", headers=adjuster, json={"filename": filename}, timeout=TIMEOUT)
    check("an adjuster may not delete", response.status_code == 403, response.status_code)

    if CLAIMS_URL:
        claims_system(supervisor, adjuster)
    if HELD_CLAIM_ID:
        legal_hold(supervisor, run)

    print("async ingestion (S3 staging -> SQS -> worker -> Postgres)")
    response = requests.post(f"{APP_URL}/api/upload", headers=supervisor, files={"file": (filename, body)},
                             timeout=TIMEOUT)
    accepted = check("upload is accepted with 202", response.status_code == 202, f"{response.status_code} {response.text}")
    job_id = response.json().get("job_id") if accepted else None
    if not job_id:
        return finish()
    job = wait_for_job(APP_URL_2, job_id, supervisor, "indexed")
    check("the job reaches indexed (read from the other replica)", job.get("status") == "indexed", job)
    response = requests.get(f"{APP_URL_2}/api/documents", headers=adjuster, timeout=TIMEOUT)
    listed = [row.get("filename") for row in response.json()] if response.status_code == 200 else []
    check("the document is listed", filename in listed, listed)

    print("retrieval and generation")
    stub_before = requests.get(f"{LLM_URL}/stub/stats", timeout=TIMEOUT).json()["chat_completions"] if LLM_URL else 0
    response = requests.post(f"{APP_URL_2}/api/chat", headers=adjuster, timeout=120,
                             json={"query": question, "engine": "lm-studio"})
    answer = response.json() if response.status_code == 200 else {}
    check("chat answers", response.status_code == 200, f"{response.status_code} {response.text}")
    check("the answer came from the model endpoint, not the simulator",
          "simulat" not in str(answer.get("engine", "")).lower() and bool(answer.get("engine")), answer.get("engine"))
    check("the uploaded document is a source", filename in [s.get("filename") for s in answer.get("sources", [])],
          [s.get("filename") for s in answer.get("sources", [])])
    check("the answer cites it", filename in str(answer.get("answer", "")) and marker in str(answer.get("answer", "")),
          answer.get("answer"))
    if LLM_URL:
        stub_after = requests.get(f"{LLM_URL}/stub/stats", timeout=TIMEOUT).json()["chat_completions"]
        check("the model endpoint was called", stub_after > stub_before, (stub_before, stub_after))
    with requests.post(f"{APP_URL}/api/chat/stream", headers=adjuster, timeout=120, stream=True,
                       json={"query": question, "engine": "lm-studio"}) as stream:
        text = stream.text if stream.status_code == 200 else ""
        check("streamed chat completes", stream.status_code == 200 and "data: [DONE]" in text and marker in text,
              f"{stream.status_code} {text[-300:]}")

    print("download (presigned S3 URL)")
    response = requests.get(f"{APP_URL}/api/documents/download/{filename}", headers=adjuster, timeout=TIMEOUT,
                            allow_redirects=False)
    check("download redirects to the object store", response.status_code in {302, 307}, response.status_code)
    location = response.headers.get("Location", "")
    check("the redirect is a signed URL", "Signature" in location or "X-Amz-Signature" in location, location[:80])
    downloaded = requests.get(location, timeout=TIMEOUT) if location else None
    check("the bytes match the upload", downloaded is not None and downloaded.content == body,
          downloaded.status_code if downloaded is not None else "no redirect")

    print("object storage")
    objects = [item["Key"] for item in s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])]
    ours = [key for key in objects if filename in key]
    check("the object is in the bucket under the tenant prefix",
          len(ours) == 1 and TENANT in ours[0], objects)
    for key in ours:
        head = s3.head_object(Bucket=BUCKET, Key=key)
        check("the object is encrypted with SSE-KMS", head.get("ServerSideEncryption") == "aws:kms", head.get("ServerSideEncryption"))
        check("with the configured key", head.get("SSEKMSKeyId") in acceptable_keys, head.get("SSEKMSKeyId"))
    check("no staging object is left behind", not [key for key in objects if "staging" in key], objects)

    print("queue")
    check("the ingestion queue is drained", queue_depth(sqs, QUEUE_URL) == 0, queue_depth(sqs, QUEUE_URL))
    check("the dead-letter queue is empty", queue_depth(sqs, DLQ_URL) == 0, queue_depth(sqs, DLQ_URL))

    print("metrics")
    response = requests.get(f"{APP_URL}/metrics", timeout=TIMEOUT)
    check("/metrics without its token is refused", response.status_code in {401, 403}, response.status_code)
    if METRICS_TOKEN:
        response = requests.get(f"{APP_URL}/metrics", headers=bearer(METRICS_TOKEN), timeout=TIMEOUT)
        check("/metrics with its token is served", response.status_code == 200
              and "claimsrag_http_requests_total" in response.text, response.status_code)
        check("metrics carry no tenant, subject or filename",
              TENANT not in response.text and "supervisor-sam" not in response.text and filename not in response.text)

    document_currency(supervisor, adjuster, filename, question)

    if SECOND_TENANT_CLIENT_ID:
        tenant_isolation(supervisor, s3, filename, marker, run)

    print("deletion")
    response = requests.post(f"{APP_URL_2}/api/delete", headers=supervisor, json={"filename": filename}, timeout=TIMEOUT)
    deleted = check("delete is accepted with 202", response.status_code == 202, f"{response.status_code} {response.text}")
    if deleted:
        job = wait_for_job(APP_URL, response.json()["job_id"], supervisor, "deleted")
        check("the delete job reaches deleted", job.get("status") == "deleted", job)
    response = requests.get(f"{APP_URL}/api/documents", headers=adjuster, timeout=TIMEOUT)
    listed = [row.get("filename") for row in response.json()] if response.status_code == 200 else [filename]
    check("the document is no longer listed", filename not in listed, listed)
    remaining = [item["Key"] for item in s3.list_objects_v2(Bucket=BUCKET).get("Contents", []) if filename in item["Key"]]
    check("the object is gone from the bucket", not remaining, remaining)
    response = requests.post(f"{APP_URL}/api/chat", headers=adjuster, timeout=120,
                             json={"query": question, "engine": "lm-studio"})
    sources = [s.get("filename") for s in response.json().get("sources", [])] if response.status_code == 200 else [filename]
    check("a deleted document is never a source again", filename not in sources, sources)
    return finish()


def finish() -> int:
    print(f"\n{_passed} checks passed, {len(_failures)} failed")
    for name in _failures:
        print(f"  failed: {name}")
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.exit(main())
