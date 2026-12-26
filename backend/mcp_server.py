"""Stdio Model Context Protocol (MCP) server for ClaimsRAG.

Exposes read-only discovery, document reading, hybrid retrieval, guarded Q&A,
deterministic ``claims_tools`` calculators, resources, and prompt templates
over newline-delimited JSON-RPC 2.0 on stdin/stdout.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import sys
from pathlib import Path
from typing import Any, Callable, TextIO
from urllib.parse import quote, unquote

from backend.claims_source import ClaimsSourceUnavailable
from backend.llm_client import LLMDeadlineExceeded
from backend.mcp_service import (
    ALLOWED_MCP_ROLES,
    DEFAULT_MCP_ROLE,
    DEFAULT_READ_CHARS,
    MAX_READ_CHARS,
    VALID_AUDIT_TYPES,
    VALID_ENGINES,
    VALID_WORKFLOWS,
    ClaimsRAGMcpService,
    build_mcp_principal,
)
from config import get_settings

SERVER_NAME = "claimsrag"
SERVER_VERSION = "2.1.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

logger = logging.getLogger(__name__)


def _tool_definitions() -> list[dict[str, Any]]:
    """Return MCP tool descriptors; every tool is strictly read-only."""
    return [
        {
            "name": "claimsrag_status",
            "description": (
                "Inspect ClaimsRAG health, vector store backend, document count, embedding model "
                "consistency, local LLM status, and active MCP read-only identity."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "claimsrag_list_claims",
            "description": (
                "List structured claims visible to the active MCP principal (filtered by claim ACLs, "
                "with assignee lists stripped)."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "claimsrag_list_documents",
            "description": (
                "List indexed global guidelines/SOPs (when claim_id is omitted) or documents attached "
                "to a specific claim_id, including effective/retired currency status."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "claim_id": {
                        "type": "string",
                        "description": "Optional claim ID (for example '#2026-99382'). Omit for global reference docs.",
                    }
                },
                "additionalProperties": False,
            },
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "claimsrag_read_document",
            "description": (
                "Read the indexed text content of a global or claim-scoped document with optional "
                "version check and character limit."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "Document filename (basename only)."},
                    "claim_id": {"type": "string", "description": "Optional claim ID for claim-scoped files."},
                    "version": {"type": "string", "description": "Optional expected document_version hash."},
                    "max_chars": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200000,
                        "default": DEFAULT_READ_CHARS,
                        "description": "Maximum characters to return.",
                    },
                },
                "required": ["filename"],
                "additionalProperties": False,
            },
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "claimsrag_search",
            "description": (
                "Run hybrid retrieval (vector + FTS5 + RRF + cross-encoder reranking) over global "
                "guidelines and optional claim-scoped documents, filtering by document currency."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query text."},
                    "claim_id": {"type": "string", "description": "Optional claim ID to include claim documents."},
                    "top_k": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                        "default": 5,
                        "description": "Maximum number of ranked passages to return.",
                    },
                    "as_of": {
                        "type": "string",
                        "description": "Optional YYYY-MM-DD effective date override for document currency.",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "claimsrag_ask",
            "description": (
                "Ask a claims or guideline question through ClaimsRAG's guarded RAG router, returning "
                "an advisory answer with citations, answer guard, provenance, conflict, and figure checks."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Claims or guideline question."},
                    "claim_id": {"type": "string", "description": "Optional claim ID scope."},
                    "engine": {
                        "type": "string",
                        "enum": sorted(VALID_ENGINES),
                        "default": "auto",
                        "description": "Inference mode: auto, lm-studio, or simulated.",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "claimsrag_run_claim_audit",
            "description": (
                "Run a deterministic advisory claim audit directly against a stored claim record "
                "using ClaimsRAG's tested claims_tools calculators."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "claim_id": {"type": "string", "description": "Claim ID (for example '#2026-99382')."},
                    "audit_type": {
                        "type": "string",
                        "enum": sorted(VALID_AUDIT_TYPES),
                        "description": "Audit workflow to compute.",
                    },
                    "acv": {"type": ["string", "number"], "description": "Optional Actual Cash Value for total_loss."},
                    "salvage": {"type": ["string", "number"], "description": "Optional salvage value for total_loss."},
                },
                "required": ["claim_id", "audit_type"],
                "additionalProperties": False,
            },
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "claimsrag_labor_rate_check",
            "description": "Compare hourly shop rates with labor guidelines for adjuster review.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "estimate": {
                        "type": "array",
                        "description": "Estimate line items with op, cat, rate, qty, and total.",
                        "items": {"type": "object"},
                    }
                },
                "required": ["estimate"],
                "additionalProperties": False,
            },
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "claimsrag_oem_rider_check",
            "description": "Determine parts standard (OEM rider, SOP safety-parts rule, or LKQ/aftermarket).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "vehicle": {"type": "string", "description": "Vehicle string including model year."},
                    "loss_year": {"type": "integer", "description": "Four-digit loss year."},
                    "endorsements": {"type": "array", "items": {"type": "string"}},
                    "mileage": {"type": "integer", "description": "Optional odometer mileage."},
                },
                "required": ["vehicle", "loss_year", "endorsements"],
                "additionalProperties": False,
            },
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "claimsrag_total_loss_check",
            "description": "Evaluate state total-loss threshold or total-loss formula from repair cost, ACV, and salvage.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "state": {"type": ["string", "null"], "description": "Two-letter state code."},
                    "repair_cost": {"type": ["string", "number"], "description": "Repair cost amount."},
                    "acv": {"type": ["string", "number", "null"], "description": "Actual Cash Value."},
                    "salvage": {"type": ["string", "number", "null"], "description": "Optional salvage value."},
                },
                "required": ["state", "repair_cost"],
                "additionalProperties": False,
            },
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "claimsrag_deductible_apply",
            "description": "Compute net payout after exclusions, custom-equipment limits, glass waiver, and deductible.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "lines": {
                        "type": "array",
                        "description": "Approved estimate lines with op, cat, and approved (or total).",
                        "items": {"type": "object"},
                    },
                    "plan": {"type": "string"},
                    "deductible": {"type": "string"},
                    "endorsements": {"type": "array", "items": {"type": "string"}},
                    "custom_ops": {"type": "array", "items": {"type": "string"}, "default": []},
                    "custom_source": {"type": ["string", "null"]},
                    "excluded": {"type": ["object", "null"], "additionalProperties": {"type": "string"}},
                },
                "required": ["lines", "plan", "deductible", "endorsements"],
                "additionalProperties": False,
            },
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "claimsrag_workflow_calculator",
            "description": (
                "Run a multi-step claims workflow calculator directly (supplement_review, total_loss_explain, "
                "subrogation_triage, coverage_check, or siu_checklist)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workflow": {"type": "string", "enum": sorted(VALID_WORKFLOWS)},
                    "payload": {"type": "object", "description": "Workflow input parameters matching claims_tools."},
                },
                "required": ["workflow", "payload"],
                "additionalProperties": False,
            },
            "annotations": dict(READ_ONLY_ANNOTATIONS),
        },
    ]


def _prompt_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "supplement_review",
            "description": "Advisory supplement review checklist for a claim.",
            "arguments": [{"name": "claim_id", "description": "Target claim ID.", "required": True}],
        },
        {
            "name": "total_loss_explainer",
            "description": "Advisory total-loss threshold walkthrough for a claim.",
            "arguments": [
                {"name": "claim_id", "description": "Target claim ID.", "required": True},
                {"name": "acv", "description": "Optional Actual Cash Value.", "required": False},
                {"name": "salvage", "description": "Optional salvage value.", "required": False},
            ],
        },
        {
            "name": "subrogation_triage",
            "description": "Advisory subrogation screening and recovery math for a claim.",
            "arguments": [{"name": "claim_id", "description": "Target claim ID.", "required": True}],
        },
        {
            "name": "coverage_verification",
            "description": "Advisory policy period, driver, peril, and notice check for a claim.",
            "arguments": [{"name": "claim_id", "description": "Target claim ID.", "required": True}],
        },
        {
            "name": "siu_checklist",
            "description": "Advisory four-point SIU indicator checklist for a claim.",
            "arguments": [{"name": "claim_id", "description": "Target claim ID.", "required": True}],
        },
    ]


def _resource_templates() -> list[dict[str, Any]]:
    return [
        {
            "uriTemplate": "claimsrag://claims/{claim_id}",
            "name": "Claim Record",
            "description": "Structured claim record and attached document listing.",
            "mimeType": "application/json",
        },
        {
            "uriTemplate": "claimsrag://documents/global/{filename}",
            "name": "Global Reference Document",
            "description": "Indexed text of a global guideline or SOP.",
            "mimeType": "text/plain",
        },
        {
            "uriTemplate": "claimsrag://documents/claim/{claim_id}/{filename}",
            "name": "Claim Document",
            "description": "Indexed text of a claim-scoped document.",
            "mimeType": "text/plain",
        },
    ]


class _JsonRpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class McpJsonRpcHandler:
    """Synchronous JSON-RPC 2.0 dispatcher for ClaimsRAG MCP requests."""

    def __init__(self, service: ClaimsRAGMcpService) -> None:
        self.service = service
        self._tools = _tool_definitions()
        self._tool_map = {tool["name"]: tool for tool in self._tools}
        self._prompts = {prompt["name"]: prompt for prompt in _prompt_definitions()}

    def handle_message(self, raw_line: str) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 line and return a response dict (or None for notifications)."""
        try:
            payload = json.loads(raw_line)
        except json.JSONDecodeError:
            return self._error_response(None, -32700, "Parse error: invalid JSON")

        if not isinstance(payload, dict):
            return self._error_response(None, -32600, "Invalid Request: expected JSON object")

        req_id = payload.get("id")
        if payload.get("jsonrpc") != "2.0" or not isinstance(payload.get("method"), str):
            return self._error_response(req_id, -32600, "Invalid Request: missing jsonrpc '2.0' or method")

        method = payload["method"]
        params = payload.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            return self._error_response(req_id, -32602, "Invalid params: expected JSON object")

        # Notifications carry no id (or use notifications/* naming). Never emit a reply for them.
        if "id" not in payload or method.startswith("notifications/"):
            return None

        try:
            result = self._dispatch(method, params)
        except _JsonRpcError as exc:
            return self._error_response(req_id, exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 -- keep stdio server resilient without leaking tracebacks
            logger.warning("Unhandled MCP method error on %s: %s", method, type(exc).__name__)
            return self._error_response(req_id, -32603, f"Internal error ({type(exc).__name__})")

        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            client_version = params.get("protocolVersion")
            chosen = client_version if client_version in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return {
                "protocolVersion": chosen,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "ClaimsRAG is a read-only local assistant for auto claims research and deterministic "
                    "calculations. Always preserve advisory-only wording and cite the returned sources."
                ),
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self._tools}
        if method == "tools/call":
            return self._call_tool(params)
        if method == "resources/list":
            return self._list_resources()
        if method == "resources/templates/list":
            return {"resourceTemplates": _resource_templates()}
        if method == "resources/read":
            return self._read_resource(params)
        if method == "prompts/list":
            return {"prompts": list(self._prompts.values())}
        if method == "prompts/get":
            return self._get_prompt(params)
        raise _JsonRpcError(-32601, f"Method not found: {method}")

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise _JsonRpcError(-32602, "Invalid params: tool 'name' is required")
        tool_def = self._tool_map.get(name)
        if tool_def is None:
            raise _JsonRpcError(-32602, f"Unknown tool: {name}")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        elif not isinstance(arguments, dict):
            raise _JsonRpcError(-32602, "Invalid params: 'arguments' must be an object")

        missing = [req for req in tool_def["inputSchema"].get("required", ()) if req not in arguments]
        if missing:
            return {
                "content": [{"type": "text", "text": f"Error: missing required argument(s): {', '.join(missing)}"}],
                "isError": True,
            }

        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "claimsrag_status": lambda a: self.service.status(),
            "claimsrag_list_claims": lambda a: self.service.list_claims(),
            "claimsrag_list_documents": lambda a: self.service.list_documents(claim_id=a.get("claim_id")),
            "claimsrag_read_document": lambda a: self.service.read_document(
                filename=a["filename"],
                claim_id=a.get("claim_id"),
                version=a.get("version"),
                max_chars=a.get("max_chars", DEFAULT_READ_CHARS),
            ),
            "claimsrag_search": lambda a: self.service.search_documents(
                query=a["query"],
                claim_id=a.get("claim_id"),
                top_k=a.get("top_k", 5),
                as_of=a.get("as_of"),
            ),
            "claimsrag_ask": lambda a: self.service.ask(
                query=a["query"],
                claim_id=a.get("claim_id"),
                engine=a.get("engine", "auto"),
            ),
            "claimsrag_run_claim_audit": lambda a: self.service.run_claim_audit(
                claim_id=a["claim_id"],
                audit_type=a["audit_type"],
                acv=a.get("acv"),
                salvage=a.get("salvage"),
            ),
            "claimsrag_labor_rate_check": lambda a: self.service.calc_labor_rate_check(estimate=a["estimate"]),
            "claimsrag_oem_rider_check": lambda a: self.service.calc_oem_rider_check(
                vehicle=a["vehicle"],
                loss_year=a["loss_year"],
                endorsements=a["endorsements"],
                mileage=a.get("mileage"),
            ),
            "claimsrag_total_loss_check": lambda a: self.service.calc_total_loss_check(
                state=a.get("state"),
                repair_cost=a["repair_cost"],
                acv=a.get("acv"),
                salvage=a.get("salvage"),
            ),
            "claimsrag_deductible_apply": lambda a: self.service.calc_deductible_apply(
                lines=a["lines"],
                plan=a["plan"],
                deductible=a["deductible"],
                endorsements=a["endorsements"],
                custom_ops=a.get("custom_ops", ()),
                custom_source=a.get("custom_source"),
                excluded=a.get("excluded"),
            ),
            "claimsrag_workflow_calculator": lambda a: self.service.calc_workflow(
                workflow=a["workflow"],
                payload=a["payload"],
            ),
        }

        try:
            payload = handlers[name](arguments)
        except (
            PermissionError,
            FileNotFoundError,
            ValueError,
            ClaimsSourceUnavailable,
            LLMDeadlineExceeded,
            RuntimeError,
        ) as exc:
            return {
                "content": [{"type": "text", "text": f"Error: {exc}"}],
                "isError": True,
            }
        except Exception as exc:  # noqa: BLE001 -- report tool failures via isError without leaking internals
            logger.warning("Tool %s failed with %s", name, type(exc).__name__)
            return {
                "content": [{"type": "text", "text": f"Error: tool execution failed ({type(exc).__name__})."}],
                "isError": True,
            }
        return {
            "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
            "structuredContent": payload,
            "isError": False,
        }

    def _list_resources(self) -> dict[str, Any]:
        resources: list[dict[str, Any]] = [
            {
                "uri": "claimsrag://status",
                "name": "ClaimsRAG Status",
                "description": "Current backend, embedding, and LLM readiness status.",
                "mimeType": "application/json",
            },
            {
                "uri": "claimsrag://claims",
                "name": "Claims Queue",
                "description": "Structured claims visible to this principal.",
                "mimeType": "application/json",
            },
            {
                "uri": "claimsrag://documents",
                "name": "Global Reference Documents",
                "description": "List of global SOPs, riders, and guidelines.",
                "mimeType": "application/json",
            },
        ]
        try:
            for claim in self.service.list_claims().get("claims", []):
                cid = claim["id"]
                resources.append({
                    "uri": f"claimsrag://claims/{quote(cid, safe='')}",
                    "name": f"Claim {cid}",
                    "description": f"{claim.get('insured', 'Claim')} ({claim.get('vehicle', '')})",
                    "mimeType": "application/json",
                })
        except (PermissionError, FileNotFoundError, ClaimsSourceUnavailable):
            # Claims not readable or not available: list the other resources without them.
            pass
        try:
            for doc in self.service.list_documents().get("documents", []):
                fname = doc["filename"]
                resources.append({
                    "uri": f"claimsrag://documents/global/{quote(fname, safe='')}",
                    "name": fname,
                    "description": f"Global document ({doc.get('currency', 'current')})",
                    "mimeType": "text/plain",
                })
        except (PermissionError, FileNotFoundError):
            # Global documents not readable or missing: return what was listed so far.
            pass
        return {"resources": resources}

    def _read_resource(self, params: dict[str, Any]) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri.startswith("claimsrag://"):
            raise _JsonRpcError(-32602, "Invalid params: uri must start with 'claimsrag://'")

        path = uri[len("claimsrag://"):]
        try:
            if path == "status":
                data = self.service.status()
                return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, indent=2)}]}
            if path == "claims":
                data = self.service.list_claims()
                return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, indent=2)}]}
            if path == "documents":
                data = self.service.list_documents()
                return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, indent=2)}]}
            if path.startswith("claims/"):
                claim_id = unquote(path[len("claims/"):])
                if not claim_id or "/" in claim_id:
                    raise _JsonRpcError(-32602, f"Invalid claim resource URI: {uri}")
                data = self.service.get_claim(claim_id)
                return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(data, indent=2)}]}
            if path.startswith("documents/global/"):
                filename = unquote(path[len("documents/global/"):])
                if not filename or "/" in filename:
                    raise _JsonRpcError(-32602, f"Invalid global document URI: {uri}")
                data = self.service.read_document(filename, max_chars=MAX_READ_CHARS)
                return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": self._resource_text(data)}]}
            if path.startswith("documents/claim/"):
                rest = path[len("documents/claim/"):]
                if "/" not in rest:
                    raise _JsonRpcError(-32602, f"Invalid claim document URI: {uri}")
                raw_cid, raw_file = rest.split("/", 1)
                if not raw_cid or not raw_file or "/" in raw_file:
                    raise _JsonRpcError(-32602, f"Invalid claim document URI: {uri}")
                data = self.service.read_document(unquote(raw_file), claim_id=unquote(raw_cid), max_chars=MAX_READ_CHARS)
                return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": self._resource_text(data)}]}
        except FileNotFoundError as exc:
            raise _JsonRpcError(-32002, str(exc)) from None
        except (PermissionError, ValueError, ClaimsSourceUnavailable) as exc:
            raise _JsonRpcError(-32602, str(exc)) from None
        raise _JsonRpcError(-32602, f"Unknown resource URI: {uri}")

    @staticmethod
    def _resource_text(data: dict[str, Any]) -> str:
        text = str(data.get("content") or "")
        if data.get("truncated"):
            total = data.get("total_chars", len(text))
            text += f"\n\n[Truncated at {len(text)} of {total} characters; use claimsrag_read_document for bounded reading.]"
        return text

    def _get_prompt(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or name not in self._prompts:
            raise _JsonRpcError(-32602, f"Unknown prompt: {name!r}")
        prompt = self._prompts[name]
        args = params.get("arguments")
        if args is None:
            args = {}
        elif not isinstance(args, dict):
            raise _JsonRpcError(-32602, "Invalid params: 'arguments' must be an object")

        for arg in prompt["arguments"]:
            if arg.get("required") and not str(args.get(arg["name"], "")).strip():
                raise _JsonRpcError(-32602, f"Prompt {name!r} requires argument {arg['name']!r}")

        claim_id = str(args["claim_id"]).strip()
        if name == "supplement_review":
            text = (
                f"Run an advisory supplement review for claim {claim_id}. Call "
                f"claimsrag_run_claim_audit(claim_id={claim_id!r}, audit_type='supplement') and "
                "claimsrag_search on the supplement SOP if supporting policy details are needed. "
                "Keep all findings advisory and cite every tool input and source."
            )
        elif name == "total_loss_explainer":
            extra = []
            if args.get("acv") is not None:
                extra.append(f"acv={args['acv']!r}")
            if args.get("salvage") is not None:
                extra.append(f"salvage={args['salvage']!r}")
            suffix = (", " + ", ".join(extra)) if extra else ""
            text = (
                f"Explain the total-loss threshold math for claim {claim_id}. Call "
                f"claimsrag_run_claim_audit(claim_id={claim_id!r}, audit_type='total_loss'{suffix}). "
                "Report missing inputs plainly without guessing, and state that total-loss declaration "
                "remains an adjuster decision."
            )
        elif name == "subrogation_triage":
            text = (
                f"Screen claim {claim_id} for subrogation potential by calling "
                f"claimsrag_run_claim_audit(claim_id={claim_id!r}, audit_type='subrogation'). "
                "Cite all liability evidence and recovery math, and frame referral as an adjuster decision."
            )
        elif name == "coverage_verification":
            text = (
                f"Verify policy period, listed/excluded drivers, peril coverage, and notice of loss for "
                f"claim {claim_id} using claimsrag_run_claim_audit(claim_id={claim_id!r}, audit_type='coverage'). "
                "Report checks as advisory findings only, never a coverage denial or approval."
            )
        else:  # siu_checklist
            text = (
                f"Run the four-point SIU indicator checklist for claim {claim_id} using "
                f"claimsrag_run_claim_audit(claim_id={claim_id!r}, audit_type='siu'). "
                "Cite every indicator and SOP section; referral to SIU remains the adjuster's decision."
            )
        return {
            "description": prompt["description"],
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }


def _reconfigure_utf8(stream: TextIO, *, is_output: bool = False) -> None:
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        if is_output:
            reconfigure(encoding="utf-8", errors="replace", newline="\n")
        else:
            reconfigure(encoding="utf-8", errors="replace")


def serve_stdio(
    service: ClaimsRAGMcpService,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Serve newline-delimited JSON-RPC 2.0 MCP traffic over stdio."""
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    _reconfigure_utf8(in_stream, is_output=False)
    _reconfigure_utf8(out_stream, is_output=True)

    handler = McpJsonRpcHandler(service)
    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        response = handler.handle_message(line)
        if response is not None:
            out_stream.write(json.dumps(response, ensure_ascii=True) + "\n")
            out_stream.flush()
    return 0


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _python_for_config(root: Path) -> str:
    unix_py = root / ".venv" / "bin" / "python"
    if unix_py.exists():
        return str(unix_py)
    win_py = root / ".venv" / "Scripts" / "python.exe"
    if win_py.exists():
        return str(win_py)
    return sys.executable


def render_setup_instructions(client: str = "all", *, root: Path | None = None) -> str:
    """Render copy-paste MCP client configuration snippets without modifying any files."""
    repo_root = (root or _repo_root()).resolve()
    py_exe = _python_for_config(repo_root)
    server_entry = {
        "command": py_exe,
        "args": ["-m", "backend.mcp_server"],
        "cwd": str(repo_root),
        "env": {
            "PYTHONUTF8": "1",
            "HF_HUB_OFFLINE": "1",
        },
    }
    json_block = json.dumps({"mcpServers": {"claimsrag": server_entry}}, indent=2)
    vscode_block = json.dumps({"servers": {"claimsrag": server_entry}}, indent=2)
    claude_code_cmd = (
        f"claude mcp add claimsrag -e PYTHONUTF8=1 -e HF_HUB_OFFLINE=1 -- "
        f"{shlex.quote(py_exe)} -m backend.mcp_server"
    )

    sections: list[str] = []
    if client in {"all", "claude-desktop", "cursor", "antigravity"}:
        label = {
            "all": "Claude Desktop / Cursor / Antigravity (mcpServers JSON)",
            "claude-desktop": "Claude Desktop (claude_desktop_config.json)",
            "cursor": "Cursor (.cursor/mcp.json)",
            "antigravity": "Antigravity / Gemini CLI (mcp_config.json)",
        }[client]
        sections.append(f"# {label}\n{json_block}")
    if client in {"all", "vscode"}:
        sections.append(f"# VS Code (.vscode/mcp.json)\n{vscode_block}")
    if client in {"all", "claude-code"}:
        sections.append(f"# Claude Code (run from {repo_root})\n{claude_code_cmd}")
    return "\n\n".join(sections)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.mcp_server",
        description="ClaimsRAG read-only Model Context Protocol (MCP) stdio server.",
    )
    parser.add_argument(
        "--role",
        choices=sorted(ALLOWED_MCP_ROLES),
        default=None,
        help=f"Read-only RBAC role for this session (default: {DEFAULT_MCP_ROLE}).",
    )
    parser.add_argument(
        "--subject",
        default=None,
        help="Principal subject for audit logs (required outside development/test).",
    )
    sub = parser.add_subparsers(dest="subcommand")
    serve = sub.add_parser("serve", help="Run the stdio MCP server (default).")
    serve.add_argument("--role", choices=sorted(ALLOWED_MCP_ROLES), default=argparse.SUPPRESS)
    serve.add_argument("--subject", default=argparse.SUPPRESS)
    setup = sub.add_parser("setup", help="Print ready-to-paste client configuration snippets.")
    setup.add_argument(
        "--client",
        choices=("all", "claude-desktop", "claude-code", "cursor", "vscode", "antigravity"),
        default="all",
        help="Target MCP client format.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.subcommand == "setup":
        print(render_setup_instructions(args.client))
        return 0

    # Save fd 1 for JSON-RPC frames and point fd 1 + sys.stdout + logging to stderr
    # so no downstream Python print or C-level output can corrupt JSON-RPC framing.
    saved_stdout_fd = os.dup(1)
    os.dup2(2, 1)
    real_stdout = os.fdopen(saved_stdout_fd, "w", encoding="utf-8", errors="replace", newline="\n")
    prev_stdout = sys.stdout
    sys.stdout = sys.stderr
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    settings = get_settings()
    principal = build_mcp_principal(settings, subject=args.subject, role=args.role)
    service = ClaimsRAGMcpService(settings=settings, principal=principal)
    try:
        return serve_stdio(service, stdin=sys.stdin, stdout=real_stdout)
    finally:
        service.close()
        real_stdout.close()
        sys.stdout = prev_stdout


if __name__ == "__main__":
    raise SystemExit(main())
