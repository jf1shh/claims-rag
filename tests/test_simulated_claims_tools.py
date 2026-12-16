"""The simulated agent's claim answers take their numbers from backend/claims_tools.py."""
import time

import pytest

from backend.agentic_router import AgenticRAGRouter


class _Embedder:
    def embed_query(self, text):
        return [0.0]


class _Store:
    def search_similarity(self, *args, **kwargs):
        return []


def run(query, claim_id):
    logs = []
    result = AgenticRAGRouter()._run_simulated_agent(query, claim_id, _Store(), _Embedder(), None, logs, time.time())
    return result["answer"], logs


def test_labor_query_flags_rates_over_the_sop_caps():
    answer, logs = run("Audit the labor rates on this estimate", "#2026-99382")
    assert "**For review: $272.00 above the sample labor guidelines.**" in answer
    assert "SOP_Auto_Repair_Labor_Rates.pdf, 1. Standard Repair Labor Rates" in answer
    assert "Regional_Labor_Rates_2026.xlsx" not in answer
    assert any("[Tool] labor_rate_check" in line for line in logs)


def test_oem_query_uses_rider_check():
    answer, logs = run("Are OEM parts allowed?", "#2026-55912")
    assert "LKQ recycled or certified aftermarket parts" in answer
    assert "Rider_OEM_Parts_Guarantee.pdf" in answer
    assert any("[Tool] oem_rider_check: lkq" in line for line in logs)


@pytest.mark.parametrize("claim_id, payout", [
    ("#2026-99382", "$1,633.00"),
    ("#2026-10492", "$4,994.00"),
    ("#2026-30291", "$4,730.00"),
    ("#2026-55912", "$0.00"),
])
def test_settlement_letter_payout_is_computed(claim_id, payout):
    answer, logs = run("Draft the settlement letter", claim_id)
    assert f"**Draft net settlement: {payout}**" in answer
    assert "not a settlement decision" in answer
    assert "#### Tool inputs and citations" in answer
    assert any("[Tool] deductible_apply" in line for line in logs)


def test_total_loss_needs_acv_then_decides():
    answer, _ = run("Is this a total loss?", "#2026-55912")
    assert "NEEDS INPUT" in answer and "ACV" in answer
    answer, _ = run("Is this a total loss? ACV $14,000", "#2026-55912")
    assert "**Result: TOTAL LOSS**" in answer and "80% of ACV" in answer
    answer, _ = run("Total loss check, ACV $30,000 and salvage $5,000", "#2026-99382")
    assert "**Result: REPAIRABLE**" in answer


def test_unknown_state_has_no_total_loss_rule():
    answer, _ = run("total loss? ACV $9,000", "#2026-30291")
    assert "NO RULE" in answer


def test_fraud_query_runs_the_siu_checklist():
    answer, logs = run("Any SIU red flags?", "#2026-30291")
    assert "### 🔍 SIU Indicator Checklist: David Chen (#2026-30291)" in answer
    assert "Pre Existing Damage | PRESENT" in answer
    assert "refer to SIU within 3 business days" in answer
    assert any("[Tool] siu_checklist" in line for line in logs)


def test_global_scope_still_lists_references():
    answer, _ = run("labor rates", None)
    assert answer.startswith("### [Agentic RAG Assistant]")


@pytest.mark.parametrize("query", [
    "Compare the labor guidelines on this estimate",
    "Is the labor rate above the cap?",
    "Review the repair supplement",
    "Draft the settlement letter",
    "Is this a total loss? ACV $14,000",
])
def test_labor_comparisons_are_advisory(query):
    import re
    answer, logs = run(query, "#2026-99382")
    text = answer + "\n" + "\n".join(logs)
    assert "guideline" in answer.lower()
    assert not re.search(r"\bcap(?:s|ped)?\b|is not paid|allowable|over_cap|within_cap", text, re.I)
    if query.startswith(("Compare", "Is the labor")):
        assert all(value in answer for value in ("$272.00", "$78.00", "$75.00", "$62.00"))
        assert "adjuster" in answer.lower()


def test_no_hourly_lines_means_no_rate_comparison():
    router = AgenticRAGRouter()
    claim = {"id": "#2026-99382", "insured": "Sample", "totalEst": "$100",
             "estimate": [{"cat": "Glass", "op": "Glass", "rate": "Flat", "qty": "1 Unit", "total": "$100"}]}
    answer = "\n".join(router._computed_claim_answer(claim, "labor", "", []))
    assert "No comparable hourly lines" in answer
