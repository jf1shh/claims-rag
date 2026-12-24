"""A stand-in for a claims system in the simulated production stack.

It serves the small REST contract `CLAIMS_SOURCE=http` reads
(docs/operations/claims-source.md), so the stack test can show production reading claim
records and assignments from a claims system instead of the built-in demo claims:

* ``GET /claims?limit=N``  -> ``{"claims": [...]}``
* ``GET /claims/{id}``     -> ``{"claim": {...}, "evidence": {...}, "related_claims": [...]}`` or 404

Both need ``Authorization: Bearer <CLAIMS_STUB_TOKEN>`` and ``X-Tenant-ID: <CLAIMS_STUB_TENANT>``.
With ``CLAIMS_STUB_SECOND_TENANT`` set, that tenant is served too: the same claim ids, other people's
claims.

Test-only, same token: ``POST /stub/assign`` with ``{"claim_id": ..., "assignees": [...]}``
plays the part of a supervisor reassigning a claim in the claims system. ``GET /stub/stats``
(no token) reports how many claim requests were served.

The two claims are synthetic. Standard library only, so it runs in a bare `python:3.12-slim`.

Run: python claims_stub.py [--host 0.0.0.0] [--port 8002]
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

TOKEN = os.environ.get("CLAIMS_STUB_TOKEN", "stack-test-claims-token")
TENANT = os.environ.get("CLAIMS_STUB_TENANT", "acme-insurance")
SECOND_TENANT = os.environ.get("CLAIMS_STUB_SECOND_TENANT", "")

CLAIMS: dict[str, dict] = {
    "STK-1001": {
        "id": "STK-1001", "tenant_id": TENANT, "status": "Under Review", "insured": "Priya Okafor",
        "vehicle": "2021 Toyota Camry", "facility": "Stack Test Collision (Phoenix, AZ)",
        "totalEst": 1010, "plan": "Plan A (Standard)", "deductible": "$1,000 Collision Deductible",
        "endorsements": ["Rental Reimbursement"],
        "estimate": [
            {"cat": "Body", "op": "Replace Front Bumper Cover", "rate": "$60/hr", "qty": "5.0 hrs", "total": "$300"},
            {"cat": "Paint", "op": "Refinish Front Bumper", "rate": "$60/hr", "qty": "4.0 hrs", "total": "$240"},
            {"cat": "Mechanical", "op": "Replace Radiator Support", "rate": "$235/hr", "qty": "2.0 hrs", "total": "$470"},
        ],
        "assignees": [],
    },
    "STK-1002": {
        "id": "STK-1002", "tenant_id": TENANT, "status": "Open", "insured": "Marcus Lindqvist",
        "vehicle": "2019 Ford F-150", "facility": "Stack Test Collision (Phoenix, AZ)",
        "totalEst": "$640", "plan": "Plan B (Premium)", "deductible": "$500 Collision Deductible",
        "endorsements": [],
        "estimate": [
            {"cat": "Body", "op": "Repair Tailgate Dent", "rate": "$60/hr", "qty": "6.0 hrs", "total": "$360"},
            {"cat": "Paint", "op": "Refinish Tailgate", "rate": "$56/hr", "qty": "5.0 hrs", "total": "$280"},
        ],
        "assignees": [],
    },
}
EVIDENCE: dict[str, dict] = {
    "STK-1001": {"loss_year": 2026, "loss_date": "2026-11-02", "reported": "2026-11-03", "peril": "collision",
                 "driver": "Priya Okafor"},
    "STK-1002": {"loss_year": 2026, "loss_date": "2026-11-10", "reported": "2026-11-10", "peril": "collision",
                 "driver": "Marcus Lindqvist"},
}
CLAIMS_BY_TENANT = {TENANT: CLAIMS}
if SECOND_TENANT:
    CLAIMS_BY_TENANT[SECOND_TENANT] = {
        claim_id: {**claim, "tenant_id": SECOND_TENANT, "insured": insured, "assignees": []}
        for (claim_id, claim), insured in zip(CLAIMS.items(), ("Ingrid Solheim", "Tomas Reyes"), strict=True)
    }
_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    requests_seen = 0  # claim requests served; read by the stack test at /stub/stats

    def log_message(self, format, *args):  # noqa: A002 - signature fixed by the base class
        return

    def _json(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        sent = self.headers.get("Authorization") or ""
        if not hmac.compare_digest(sent.encode(), f"Bearer {TOKEN}".encode()):
            self._json(401, {"error": "a bearer token is required"})
            return False
        return True

    def do_GET(self):  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/")
        if path == "/stub/stats":
            self._json(200, {"claim_requests": Handler.requests_seen})
            return
        if not self._authorized():
            return
        claims = CLAIMS_BY_TENANT.get(self.headers.get("X-Tenant-ID") or "")
        if claims is None:
            self._json(403, {"error": "unknown tenant"})
            return
        with _lock:
            Handler.requests_seen += 1
            if path == "/claims":
                self._json(200, {"claims": list(claims.values())})
            elif path.startswith("/claims/") and unquote(path[len("/claims/"):]) in claims:
                claim_id = unquote(path[len("/claims/"):])
                self._json(200, {"claim": claims[claim_id], "evidence": {} if claims is not CLAIMS else EVIDENCE.get(claim_id, {}),
                                 "related_claims": []})
            else:
                self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if urlsplit(self.path).path != "/stub/assign":
            self._json(404, {"error": "not found"})
            return
        if not self._authorized():
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            claim_id, assignees = body["claim_id"], [str(subject) for subject in body["assignees"]]
        except (ValueError, KeyError, TypeError):
            self._json(400, {"error": 'expected {"claim_id": ..., "assignees": [...]}'})
            return
        with _lock:
            if claim_id not in CLAIMS:
                self._json(404, {"error": "not found"})
                return
            CLAIMS[claim_id]["assignees"] = assignees
        self._json(200, {"claim_id": claim_id, "assignees": assignees})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8002)
    args = parser.parse_args()
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
