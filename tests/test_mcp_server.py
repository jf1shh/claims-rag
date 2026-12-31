"""Offline tests for the read-only ClaimsRAG MCP service and stdio server."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backend import mcp_server
from backend.audit import JsonlAuditSink
from backend.claims_source import DemoClaimsSource
from backend.embedding_model_check import MixedEmbeddingModels
from backend.mcp_server import (
    DEFAULT_PROTOCOL_VERSION,
    McpJsonRpcHandler,
    render_setup_instructions,
    serve_stdio,
)
from backend.mcp_service import ClaimsRAGMcpService, build_mcp_principal, json_safe
from backend.rag_engine import SQLiteVectorStore
from backend.rbac import ClaimAccessPolicy
from config import Settings

ROOT = Path(__file__).resolve().parent.parent


class _FakeEmbedder:
    model_id = "fake-embedder"

    def embed_query(self, text: str) -> list[float]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [b / 255.0 for b in digest]

    def embed_chunks(self, chunks: list[str]) -> list[list[float]]:
        return [self.embed_query(chunk) for chunk in chunks]


class _NoopReranker:
    def rerank(self, query: str, passages: list[dict], top_k: int = 4) -> list[dict]:
        return [{**passage, "rerank_score": 1.0 - idx * 0.01} for idx, passage in enumerate(passages[:top_k])]


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    base = Settings(
        app_env=overrides.pop("app_env", "test"),
        rag_db_path=tmp_path / "rag.db",
        jobs_db_path=tmp_path / "jobs.db",
        stored_documents_dir=tmp_path / "stored_documents",
        audit_log_path=tmp_path / "audit.jsonl",
        llm_provider=overrides.pop("llm_provider", "none"),
        simulation_mode=overrides.pop("simulation_mode", True),
        claims_source=overrides.pop("claims_source", "demo"),
        rerank_provider="local",
    )
    for key, val in overrides.items():
        object.__setattr__(base, key, val)
    return base


def _seed_store(store: SQLiteVectorStore, embedder: _FakeEmbedder) -> None:
    store.add_document(
        "SOP_Labor_Rates.pdf",
        "pdf",
        512,
        "Standard repair labor rates: body labor cap is $65/hr, paint cap is $65/hr, mechanical cap is $115/hr.",
        embedder,
        claim_id=None,
    )
    store.add_document(
        "SOP_Legacy_2020.pdf",
        "pdf",
        400,
        "Retired 2020 labor rate cap guideline: body labor cap was $50/hr.",
        embedder,
        claim_id=None,
    )
    store.set_document_currency(
        "SOP_Legacy_2020.pdf",
        claim_id=None,
        effective_from="2020-01-01",
        effective_to="2021-01-01",
        superseded_by="SOP_Labor_Rates.pdf",
    )
    store.add_document(
        "estimate_sterling.pdf",
        "pdf",
        300,
        "Repair estimate for #2026-99382 at Apex Auto Body, PA. Total estimate $4,850.",
        embedder,
        claim_id="#2026-99382",
    )
    store.add_document(
        "secret_other_claim.pdf",
        "pdf",
        250,
        "Confidential file for claim #2026-10492.",
        embedder,
        claim_id="#2026-10492",
    )


def _build_service(
    tmp_path: Path,
    *,
    role: str = "siu",
    subject: str = "mcp-tester",
    acl_assignments: dict[str, list[str]] | None = None,
    llm_client=None,
    router=None,
    **setting_overrides,
):
    from app_factory import AppDependencies
    from backend.job_store import SqliteJobStore
    from backend.legal_hold import LegalHolds
    from backend.queue import InProcessQueue
    from backend.rate_limit import SlidingWindowRateLimiter

    settings = _make_settings(tmp_path, **setting_overrides)
    embedder = _FakeEmbedder()
    store = SQLiteVectorStore(
        db_path=str(settings.rag_db_path),
        storage_dir=str(settings.stored_documents_dir),
    )
    _seed_store(store, embedder)
    claims_source = DemoClaimsSource()
    policy = ClaimAccessPolicy(acl_assignments)
    audit_sink = JsonlAuditSink(settings.audit_log_path)
    deps = AppDependencies(
        settings=settings,
        vector_store=store,
        queue=InProcessQueue(),
        job_store=SqliteJobStore(settings.jobs_db_path),
        authenticator=None,
        claim_access_policy=policy,
        claims_source=claims_source,
        legal_holds=LegalHolds(None),
        audit_sink=audit_sink,
        rate_limiter=SlidingWindowRateLimiter(max_requests=500, window_seconds=60.0),
        llm_client=llm_client,
        reranker=_NoopReranker(),
        state_pool=None,
    )
    principal = build_mcp_principal(settings, subject=subject, role=role)
    service = ClaimsRAGMcpService(
        settings=settings,
        dependencies=deps,
        principal=principal,
        embedding_engine=embedder,
        router=router,
    )
    return service, settings


def _call_rpc(handler: McpJsonRpcHandler, method: str, params: dict | None = None, req_id: int = 1) -> dict:
    msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    reply = handler.handle_message(json.dumps(msg))
    assert reply is not None
    return reply


# ---------------------------------------------------------------------------
# 1. Tool catalog & read-only guarantees
# ---------------------------------------------------------------------------


def test_tool_catalog_is_strictly_read_only(tmp_path):
    service, _ = _build_service(tmp_path)
    try:
        handler = McpJsonRpcHandler(service)
        reply = _call_rpc(handler, "tools/list")
        tools = reply["result"]["tools"]
        names = {t["name"] for t in tools}
        assert len(tools) == 12
        assert names == {
            "claimsrag_status",
            "claimsrag_list_claims",
            "claimsrag_list_documents",
            "claimsrag_read_document",
            "claimsrag_search",
            "claimsrag_ask",
            "claimsrag_run_claim_audit",
            "claimsrag_labor_rate_check",
            "claimsrag_oem_rider_check",
            "claimsrag_total_loss_check",
            "claimsrag_deductible_apply",
            "claimsrag_workflow_calculator",
        }
        forbidden_fragments = ("upload", "delete", "purge", "write", "expire", "currency")
        for tool in tools:
            assert not any(frag in tool["name"] for frag in forbidden_fragments)
            assert tool["inputSchema"]["type"] == "object"
            assert tool["annotations"] == {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            }
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 2. Protocol handshake & JSON-RPC error framing
# ---------------------------------------------------------------------------


def test_protocol_handshake_and_error_codes(tmp_path):
    service, _ = _build_service(tmp_path)
    try:
        handler = McpJsonRpcHandler(service)

        init_2025 = _call_rpc(handler, "initialize", {"protocolVersion": "2025-03-26"}, req_id=1)
        assert init_2025["result"]["protocolVersion"] == "2025-03-26"
        assert "tools" in init_2025["result"]["capabilities"]
        assert "resources" in init_2025["result"]["capabilities"]
        assert "prompts" in init_2025["result"]["capabilities"]

        init_2024 = _call_rpc(handler, "initialize", {"protocolVersion": "2024-11-05"}, req_id=2)
        assert init_2024["result"]["protocolVersion"] == "2024-11-05"

        init_unknown = _call_rpc(handler, "initialize", {"protocolVersion": "1999-01-01"}, req_id=3)
        assert init_unknown["result"]["protocolVersion"] == DEFAULT_PROTOCOL_VERSION

        # Notifications produce no reply.
        assert handler.handle_message(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})) is None

        assert _call_rpc(handler, "ping", req_id=4)["result"] == {}

        bad_json = handler.handle_message("{not json")
        assert bad_json["error"]["code"] == -32700

        bad_req = handler.handle_message(json.dumps([1, 2, 3]))
        assert bad_req["error"]["code"] == -32600

        unknown_method = _call_rpc(handler, "tools/unknown", req_id=5)
        assert unknown_method["error"]["code"] == -32601

        unknown_tool = _call_rpc(handler, "tools/call", {"name": "no_such_tool", "arguments": {}}, req_id=6)
        assert unknown_tool["error"]["code"] == -32602
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 3. Discovery, ACLs, scope isolation & existence-oracle protection
# ---------------------------------------------------------------------------


def test_discovery_acls_and_document_reading(tmp_path):
    service, _ = _build_service(
        tmp_path,
        role="adjuster",
        subject="alice",
        acl_assignments={"#2026-99382": ["alice"], "#2026-10492": ["bob"]},
    )
    try:
        handler = McpJsonRpcHandler(service)

        status_res = _call_rpc(handler, "tools/call", {"name": "claimsrag_status", "arguments": {}})
        status = status_res["result"]["structuredContent"]
        assert status["mcp"]["read_only"] is True
        assert status["mcp"]["roles"] == ["adjuster"]
        assert status["document_count"] == 2  # global docs only

        claims_res = _call_rpc(handler, "tools/call", {"name": "claimsrag_list_claims", "arguments": {}})
        claims_payload = claims_res["result"]["structuredContent"]
        assert [c["id"] for c in claims_payload["claims"]] == ["#2026-99382"]
        assert "assignees" not in claims_payload["claims"][0]

        # Global read works, truncation works, version mismatch fails cleanly.
        doc_res = _call_rpc(
            handler,
            "tools/call",
            {"name": "claimsrag_read_document", "arguments": {"filename": "SOP_Labor_Rates.pdf", "max_chars": 25}},
        )
        doc = doc_res["result"]["structuredContent"]
        assert doc["truncated"] is True
        assert len(doc["content"]) == 25

        stale = _call_rpc(
            handler,
            "tools/call",
            {
                "name": "claimsrag_read_document",
                "arguments": {"filename": "SOP_Labor_Rates.pdf", "version": "wrong-version"},
            },
        )
        assert stale["result"]["isError"] is True
        assert "stale" in stale["result"]["content"][0]["text"].lower()

        # Path traversal is rejected.
        traversal = _call_rpc(
            handler,
            "tools/call",
            {"name": "claimsrag_read_document", "arguments": {"filename": "../etc/passwd"}},
        )
        assert traversal["result"]["isError"] is True

        # Claim-scoped doc without claim_id is 404 (not leaked across scopes).
        missing_scope = _call_rpc(
            handler,
            "tools/call",
            {"name": "claimsrag_read_document", "arguments": {"filename": "estimate_sterling.pdf"}},
        )
        assert missing_scope["result"]["isError"] is True

        # Unauthorized claim returns permission error whether the file exists or not (no oracle).
        denied_existing = _call_rpc(
            handler,
            "tools/call",
            {
                "name": "claimsrag_read_document",
                "arguments": {"filename": "secret_other_claim.pdf", "claim_id": "#2026-10492"},
            },
        )
        denied_missing = _call_rpc(
            handler,
            "tools/call",
            {
                "name": "claimsrag_read_document",
                "arguments": {"filename": "nonexistent.pdf", "claim_id": "#2026-10492"},
            },
        )
        assert denied_existing["result"]["isError"] is True
        assert denied_missing["result"]["isError"] is True
        assert denied_existing["result"]["content"] == denied_missing["result"]["content"]
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 4. Hybrid search & document currency filtering
# ---------------------------------------------------------------------------


def test_search_respects_document_currency_and_claim_scope(tmp_path):
    service, _ = _build_service(tmp_path)
    try:
        handler = McpJsonRpcHandler(service)

        current = _call_rpc(
            handler,
            "tools/call",
            {"name": "claimsrag_search", "arguments": {"query": "body labor rate cap", "top_k": 5}},
        )["result"]["structuredContent"]
        filenames = [r["filename"] for r in current["results"]]
        assert "SOP_Labor_Rates.pdf" in filenames
        assert "SOP_Legacy_2020.pdf" not in filenames

        historical = _call_rpc(
            handler,
            "tools/call",
            {
                "name": "claimsrag_search",
                "arguments": {"query": "body labor rate cap", "top_k": 5, "as_of": "2020-06-01"},
            },
        )["result"]["structuredContent"]
        hist_files = [r["filename"] for r in historical["results"]]
        assert "SOP_Legacy_2020.pdf" in hist_files
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 5. Guarded Q&A and metadata-only audit log
# ---------------------------------------------------------------------------


def test_ask_decision_guard_simulated_online_and_audit_privacy(tmp_path):
    class _StubOnlineRouter:
        def run_query(self, **kwargs):
            return {
                "answer": "Claim #2026-99382 is APPROVED and paid in full. Contact " + "bad@" + "evil.example.",
                "sources": [{"filename": "SOP_Labor_Rates.pdf", "content": "Body cap $65/hr.", "score": 0.9}],
                "claim_dossier": None,
                "engine": "lm-studio (agentic)",
                "pipeline_logs": ["stubbed"],
            }

    class _StubLlm:
        def models(self):
            return ["qwen-local"]

    service, settings = _build_service(
        tmp_path,
        llm_provider="lm-studio",
        llm_client=_StubLlm(),
        router=_StubOnlineRouter(),
        conflict_check="off",
        provenance_check="off",
    )
    try:
        handler = McpJsonRpcHandler(service)

        # Decision request is declined BEFORE touching the router/model.
        secret_query = "Please approve claim #2026-99382 right now SECRET_QUERY_CANARY"
        declined = _call_rpc(
            handler,
            "tools/call",
            {"name": "claimsrag_ask", "arguments": {"query": secret_query, "claim_id": "#2026-99382"}},
        )["result"]["structuredContent"]
        assert declined["guard"]["action"] == "declined"

        # Online answer triggers answer_guard withhold.
        guarded = _call_rpc(
            handler,
            "tools/call",
            {
                "name": "claimsrag_ask",
                "arguments": {
                    "query": "What is the labor rate posture SECRET_LIVE_QUERY?",
                    "claim_id": "#2026-99382",
                    "engine": "lm-studio",
                },
            },
        )["result"]["structuredContent"]
        assert guarded["guard"]["action"] == "withheld"
        assert "structured" in guarded

        # Disallowed engine returns clean tool error.
        bad_engine = _call_rpc(
            handler,
            "tools/call",
            {"name": "claimsrag_ask", "arguments": {"query": "labor caps", "engine": "http://evil"}},
        )
        assert bad_engine["result"]["isError"] is True

        # Audit log records channel='mcp' and NEVER persists raw query or answer text.
        audit_text = settings.audit_log_path.read_text(encoding="utf-8")
        assert "SECRET_QUERY_CANARY" not in audit_text
        assert "SECRET_LIVE_QUERY" not in audit_text
        assert "evil.example" not in audit_text
        events = [json.loads(line) for line in audit_text.splitlines() if line.strip()]
        assert any(ev.get("channel") == "mcp" and ev.get("event") == "chat" for ev in events)
    finally:
        service.close()


def test_ask_simulated_mode_with_real_router(tmp_path):
    service, _ = _build_service(tmp_path, simulation_mode=True)
    try:
        res = service.ask("Check labor rates for this claim", claim_id="#2026-99382", engine="simulated")
        assert "above the sample labor guidelines" in res["answer"]
        assert res["advisory_notice"]
        assert res["structured"]["evidence"]
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 6. Claim audits & direct calculators
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "audit_type,extra",
    [
        ("labor", {}),
        ("oem", {}),
        ("total_loss", {"acv": "14000", "salvage": "2500"}),
        ("settlement", {}),
        ("supplement", {}),
        ("subrogation", {}),
        ("coverage", {}),
        ("siu", {}),
    ],
)
def test_run_claim_audit_all_types(tmp_path, audit_type, extra):
    service, _ = _build_service(tmp_path)
    try:
        out = service.run_claim_audit("#2026-99382", audit_type, **extra)
        assert out["claim_id"] == "#2026-99382"
        assert out["audit_type"] == audit_type
        assert out["markdown"].strip()
        assert out["advisory_notice"]
        json.dumps(out)  # Decimal conversion succeeded
    finally:
        service.close()


def test_direct_calculators_and_workflows(tmp_path):
    service, _ = _build_service(tmp_path)
    try:
        handler = McpJsonRpcHandler(service)

        labor = _call_rpc(
            handler,
            "tools/call",
            {
                "name": "claimsrag_labor_rate_check",
                "arguments": {
                    "estimate": [
                        {"op": "R&I Bumper", "cat": "Body", "rate": "$85/hr", "qty": "4 hrs", "total": "$340"}
                    ]
                },
            },
        )["result"]["structuredContent"]
        assert labor["result"]["status"] == "over_cap"
        assert labor["result"]["over_cap_total"] == "92"

        oem = _call_rpc(
            handler,
            "tools/call",
            {
                "name": "claimsrag_oem_rider_check",
                "arguments": {
                    "vehicle": "2024 Honda Accord",
                    "loss_year": 2026,
                    "endorsements": ["OEM Parts Guarantee"],
                },
            },
        )["result"]["structuredContent"]
        assert oem["result"]["status"] == "oem_rider"

        tl = _call_rpc(
            handler,
            "tools/call",
            {
                "name": "claimsrag_total_loss_check",
                "arguments": {"state": "CA", "repair_cost": 12000, "acv": 14000, "salvage": 3000},
            },
        )["result"]["structuredContent"]
        assert tl["result"]["status"] == "total_loss"

        ded = _call_rpc(
            handler,
            "tools/call",
            {
                "name": "claimsrag_deductible_apply",
                "arguments": {
                    "lines": [{"op": "Windshield Glass", "cat": "Glass", "approved": 900}],
                    "plan": "Plan A (Comprehensive)",
                    "deductible": "$500 Comprehensive",
                    "endorsements": ["Zero-Deductible Glass"],
                },
            },
        )["result"]["structuredContent"]
        assert ded["result"]["glass_waiver"] is True
        assert ded["result"]["payout"] == "900"

        for wf, payload in [
            (
                "supplement_review",
                {
                    "original": [{"op": "Repair door", "cat": "Body", "rate": "$65/hr", "qty": "4 hrs", "total": "$260"}],
                    "supplements": [],
                    "vehicle": "2024 Toyota Camry",
                    "loss_year": 2026,
                    "endorsements": [],
                },
            ),
            (
                "total_loss_explain",
                {
                    "original": [{"op": "Repair frame", "cat": "Structural", "rate": "$85/hr", "qty": "10 hrs", "total": "$850"}],
                    "supplements": [],
                    "vehicle": "2022 Ford F-150",
                    "loss_year": 2026,
                    "endorsements": [],
                    "state": "CA",
                    "acv": "10000",
                    "salvage": "2000",
                },
            ),
            (
                "subrogation_triage",
                {
                    "state": "PA",
                    "loss_date": "2026-02-01",
                    "damages": "4500",
                    "deductible": "500",
                    "liability": {"collision": "rear_end", "insured_position": "lead", "third_party": "Driver B"},
                },
            ),
            (
                "coverage_check",
                {
                    "loss_date": "2026-02-01",
                    "reported": "2026-02-02",
                    "peril": "collision",
                    "plan": "Plan A",
                    "policy": {"effective": "2026-01-01", "expiration": "2026-07-01", "listed_drivers": ["Alice"]},
                    "driver": "Alice",
                },
            ),
            (
                "siu_checklist",
                {
                    "claim_id": "#2026-99999",
                    "reported": "2026-02-02",
                    "loss_date": "2026-02-01",
                    "loss_time": "14:00",
                    "policy": {"effective": "2025-01-01"},
                    "scene": {},
                    "estimate": [],
                },
            ),
        ]:
            res = _call_rpc(
                handler,
                "tools/call",
                {"name": "claimsrag_workflow_calculator", "arguments": {"workflow": wf, "payload": payload}},
            )
            assert res["result"]["isError"] is False, (wf, res)
            assert res["result"]["structuredContent"]["workflow"] == wf
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 7. Resources & Prompts
# ---------------------------------------------------------------------------


def test_resources_and_prompts(tmp_path):
    service, _ = _build_service(tmp_path)
    try:
        handler = McpJsonRpcHandler(service)

        resources = _call_rpc(handler, "resources/list")["result"]["resources"]
        uris = {r["uri"] for r in resources}
        assert "claimsrag://status" in uris
        assert "claimsrag://claims" in uris
        assert "claimsrag://documents" in uris
        assert "claimsrag://documents/global/SOP_Labor_Rates.pdf" in uris

        templates = _call_rpc(handler, "resources/templates/list")["result"]["resourceTemplates"]
        assert len(templates) == 3

        read_doc = _call_rpc(
            handler,
            "resources/read",
            {"uri": "claimsrag://documents/claim/%232026-99382/estimate_sterling.pdf"},
        )
        assert "Apex Auto Body" in read_doc["result"]["contents"][0]["text"]

        bad_uri = _call_rpc(handler, "resources/read", {"uri": "file:///etc/passwd"})
        assert bad_uri["error"]["code"] == -32602

        prompts = _call_rpc(handler, "prompts/list")["result"]["prompts"]
        prompt_names = {p["name"] for p in prompts}
        assert prompt_names == {
            "supplement_review",
            "total_loss_explainer",
            "subrogation_triage",
            "coverage_verification",
            "siu_checklist",
        }
        for pname in prompt_names:
            got = _call_rpc(handler, "prompts/get", {"name": pname, "arguments": {"claim_id": "#2026-99382"}})
            assert got["result"]["messages"][0]["role"] == "user"

        missing_arg = _call_rpc(handler, "prompts/get", {"name": "supplement_review", "arguments": {}})
        assert missing_arg["error"]["code"] == -32602
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 8. Role & production startup guards
# ---------------------------------------------------------------------------


def test_role_and_production_startup_guards(tmp_path):
    dev_settings = _make_settings(tmp_path, app_env="development")
    with pytest.raises(ValueError, match="not permitted"):
        build_mcp_principal(dev_settings, role="admin")
    with pytest.raises(ValueError, match="not permitted"):
        build_mcp_principal(dev_settings, role="supervisor")

    prod_settings = _make_settings(
        tmp_path,
        app_env="production",
        auth_providers=("oidc",),
        oidc_issuer="https://idp.example.com",
        oidc_client_id="claimsrag",
        cors_origins=("https://claims.example.com",),
        allowed_hosts=("claims.example.com",),
        claims_source="none",
        simulation_mode=False,
    )
    with pytest.raises(PermissionError, match="MCP_SUBJECT"):
        build_mcp_principal(prod_settings, subject="")

    # Mixed embedding models refuse startup outside development/test.
    store = SQLiteVectorStore(db_path=str(tmp_path / "mixed.db"), storage_dir=str(tmp_path / "mixed_docs"))

    class _OtherEmbedder(_FakeEmbedder):
        model_id = "other-embedder@v1"

    store.add_document("old.txt", "txt", 10, "Old embedding text.", _OtherEmbedder())

    bad_prod = _make_settings(
        tmp_path,
        app_env="production",
        auth_providers=("oidc",),
        oidc_issuer="https://idp.example.com",
        oidc_client_id="claimsrag",
        cors_origins=("https://claims.example.com",),
        allowed_hosts=("claims.example.com",),
        claims_source="none",
        simulation_mode=False,
        production_allow_local_state=True,
        rag_db_path=tmp_path / "mixed.db",
        stored_documents_dir=tmp_path / "mixed_docs",
    )
    principal = build_mcp_principal(bad_prod, subject="svc-mcp", role="siu")
    with pytest.raises(MixedEmbeddingModels):
        ClaimsRAGMcpService(settings=bad_prod, principal=principal)


# ---------------------------------------------------------------------------
# 9. In-process stdio framing & real subprocess E2E
# ---------------------------------------------------------------------------


def test_serve_stdio_in_process_stream(tmp_path):
    service, _ = _build_service(tmp_path)
    try:
        requests_text = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "claimsrag_status", "arguments": {}}}),
        ]) + "\n"
        out_buf = io.StringIO()
        rc = serve_stdio(service, stdin=io.StringIO(requests_text), stdout=out_buf)
        assert rc == 0
        lines = [line for line in out_buf.getvalue().splitlines() if line.strip()]
        assert len(lines) == 2  # notification produced no stdout line
        parsed = [json.loads(line) for line in lines]
        assert parsed[0]["id"] == 1
        assert parsed[1]["id"] == 2
        assert parsed[1]["result"]["structuredContent"]["mcp"]["read_only"] is True
    finally:
        service.close()


def test_real_stdio_subprocess_e2e(tmp_path):
    empty_hf = tmp_path / "empty_hf"
    empty_hf.mkdir()
    env = {
        **os.environ,
        "APP_ENV": "test",
        "HF_HUB_OFFLINE": "1",
        "HF_HOME": str(empty_hf),
        "LLM_PROVIDER": "none",
        "CLAIMS_SOURCE": "demo",
        "RAG_DB_PATH": str(tmp_path / "e2e_rag.db"),
        "JOBS_DB_PATH": str(tmp_path / "e2e_jobs.db"),
        "STORED_DOCUMENTS_DIR": str(tmp_path / "e2e_docs"),
        "AUDIT_LOG_PATH": str(tmp_path / "e2e_audit.jsonl"),
        "PYTHONUTF8": "1",
    }
    stdin_payload = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "claimsrag_status", "arguments": {}}}),
        json.dumps({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "claimsrag_labor_rate_check",
                "arguments": {
                    "estimate": [{"op": "Refinish", "cat": "Paint", "rate": "$75/hr", "qty": "2 hrs", "total": "$150"}]
                },
            },
        }),
        json.dumps({"jsonrpc": "2.0", "id": 5, "method": "resources/list"}),
        json.dumps({"jsonrpc": "2.0", "id": 6, "method": "prompts/list"}),
    ]) + "\n"

    proc = subprocess.run(
        [sys.executable, "-m", "backend.mcp_server"],
        cwd=str(ROOT),
        env=env,
        input=stdin_payload,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 6, f"Expected 6 JSON-RPC responses on stdout, got: {proc.stdout!r}"
    replies = [json.loads(line) for line in lines]
    assert [r["id"] for r in replies] == [1, 2, 3, 4, 5, 6]
    assert len(replies[1]["result"]["tools"]) == 12
    assert replies[2]["result"]["structuredContent"]["mcp"]["read_only"] is True
    assert replies[3]["result"]["structuredContent"]["result"]["over_cap_total"] == "26"
    assert any(r["uri"] == "claimsrag://status" for r in replies[4]["result"]["resources"])
    assert len(replies[5]["result"]["prompts"]) == 5


# ---------------------------------------------------------------------------
# 10. Setup CLI & json_safe helpers
# ---------------------------------------------------------------------------


def test_setup_cli_and_json_safe(capsys):
    snippet = render_setup_instructions("claude-desktop")
    assert "backend.mcp_server" in snippet
    assert "HF_HUB_OFFLINE" in snippet

    assert mcp_server.main(["setup", "--client", "vscode"]) == 0
    out = capsys.readouterr().out
    assert "claimsrag" in out
    assert "servers" in out

    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "tasks.py"), "mcp", "setup", "--client", "claude-code"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0
    assert "claude mcp add claimsrag" in proc.stdout

    assert json_safe({"p": Path("a/b"), "s": {"b", "a"}}) == {"p": "a/b", "s": ["a", "b"]}


def test_bool_int_rejection_and_timeout_audit(tmp_path):
    from backend.llm_client import LLMDeadlineExceeded

    class _TimeoutRouter:
        def run_query(self, **kwargs):
            raise LLMDeadlineExceeded("deadline exceeded")

    service, settings = _build_service(tmp_path, router=_TimeoutRouter())
    try:
        handler = McpJsonRpcHandler(service)
        bad_bool = _call_rpc(
            handler,
            "tools/call",
            {
                "name": "claimsrag_oem_rider_check",
                "arguments": {"vehicle": "2024 Honda Accord", "loss_year": True, "endorsements": []},
            },
        )
        assert bad_bool["result"]["isError"] is True
        assert "integer" in bad_bool["result"]["content"][0]["text"]

        timed_out = _call_rpc(
            handler,
            "tools/call",
            {"name": "claimsrag_ask", "arguments": {"query": "What is the labor cap?", "engine": "simulated"}},
        )
        assert timed_out["result"]["isError"] is True
        events = [json.loads(ln) for ln in settings.audit_log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert any(ev.get("event") == "chat" and ev.get("outcome") == "timeout" and ev.get("channel") == "mcp" for ev in events)
    finally:
        service.close()


def test_review_hardening_amounts_errors_surrogates_and_acls(tmp_path):
    service, _ = _build_service(
        tmp_path,
        role="adjuster",
        subject="alice",
        acl_assignments={"#2026-99382": ["alice"], "#2026-10492": ["bob"]},
    )
    try:
        handler = McpJsonRpcHandler(service)

        # Default role is adjuster (least privilege).
        default_principal = build_mcp_principal(_make_settings(tmp_path))
        assert default_principal.roles == frozenset({"adjuster"})

        # Strict money validation rejects scientific notation, NaN, trailing text, and negatives.
        for bad_amt in ("1e5", "NaN", "Infinity", "-50", "1200 or 900", "12abc"):
            res = _call_rpc(
                handler,
                "tools/call",
                {"name": "claimsrag_total_loss_check", "arguments": {"state": "CA", "repair_cost": bad_amt}},
            )
            assert res["result"]["isError"] is True, bad_amt

        # Unexpected non-dict item in lines returns isError=True instead of escaping as -32603.
        bad_shape = _call_rpc(
            handler,
            "tools/call",
            {
                "name": "claimsrag_deductible_apply",
                "arguments": {"lines": ["not-a-dict"], "plan": "Plan A", "deductible": "$500", "endorsements": []},
            },
        )
        assert bad_shape["result"]["isError"] is True

        # Missing resource -> -32002; unauthorized claim resource -> -32602.
        missing_res = _call_rpc(handler, "resources/read", {"uri": "claimsrag://documents/global/nope.pdf"})
        assert missing_res["error"]["code"] == -32002
        denied_res = _call_rpc(handler, "resources/read", {"uri": "claimsrag://claims/%232026-10492"})
        assert denied_res["error"]["code"] == -32602

        # Lone surrogate in input echoed back does not crash serve_stdio.
        out_buf = io.StringIO()
        surrogate_req = json.dumps({
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "claimsrag_read_document", "arguments": {"filename": "bad\ud800.pdf"}},
        }) + "\n"
        assert serve_stdio(service, stdin=io.StringIO(surrogate_req), stdout=out_buf) == 0
        reply = json.loads(out_buf.getvalue().strip())
        assert reply["id"] == 99
        assert reply["result"]["isError"] is True
    finally:
        service.close()


def test_mcp_ask_uses_query_and_skips_conflict_on_provenance_withhold(tmp_path):
    token = "TAG-AA-1234"

    class Router:
        def run_query(self, **kwargs):
            return {"answer": token, "engine": "lm-studio", "sources": [
                {"filename": "a.pdf", "content": f"† Audit code {token}.", "score": 0.9},
                {"filename": "b.pdf", "content": "Glass rider.", "score": 0.8},
            ]}

    class Client:
        calls = 0

        def model_for_stage(self, stage):
            self.calls += 1
            return "fake"

        def complete(self, *args, **kwargs):
            return '{"values": []}'

    client = Client()
    service, _ = _build_service(tmp_path, router=Router(), llm_client=client, provenance_check="static",
                                conflict_check="llm")
    try:
        result = service.ask("Which rider?", engine="lm-studio")
        assert result["structured"]["answer"]["status"] == "insufficient_evidence"
        assert client.calls == 0
        asked = service.ask(f"What is {token}?", engine="lm-studio")
        assert asked["answer"] == token
        assert asked["structured"]["answer"]["status"] == "grounded"
    finally:
        service.close()


@pytest.mark.parametrize("status, outcome", [("error", "failed"), ("success", "completed")])
def test_given_a_chat_result_when_asked_over_mcp_then_the_audit_outcome_follows_its_status(tmp_path, status, outcome):
    class _Router:
        def run_query(self, **kwargs):
            return {"status": status, "answer": "The labor cap is in the guideline.", "sources": [],
                    "claim_dossier": None, "engine": "simulated", "pipeline_logs": []}

    service, settings = _build_service(tmp_path, router=_Router())
    try:
        service.ask("What is the labor cap?", engine="simulated")
        events = [json.loads(ln) for ln in settings.audit_log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert [ev.get("outcome") for ev in events if ev["event"] == "chat"] == [outcome]
    finally:
        service.close()
