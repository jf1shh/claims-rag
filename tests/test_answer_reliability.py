"""Replay real December source excerpts with an intentionally unhelpful synthesis client."""
import json
from pathlib import Path

import pytest

from backend.agentic_router import AgenticRAGRouter
from backend.provenance_check import check_provenance
from tests.test_agentic_router_llm import FakeEmbedder, FakeVectorStore, RecordingClient


@pytest.fixture(scope="module")
def rows():
    path = Path(__file__).resolve().parents[1] / "eval/answers-2026-12-05.json"
    return {row["id"]: row for row in json.loads(path.read_text(encoding="utf-8"))["rows"]}


def run_case(row, *, stream=False, query=None, change=None):
    class Store(FakeVectorStore):
        def search_similarity(self, *args, **kwargs):
            content = next(s for s in row["answer_contexts"] if "Endorsement Form 402:" in s) \
                if row["id"] == "chen-custom-equipment-cap" else row["answer_contexts"][0]
            if row["id"] == "jenkins-subrogation-no-indicator":
                return super().search_similarity(*args, **kwargs)
            return [dict(filename=row["source"][0], content=change(content) if change else content,
                         file_type=row["source"][0].split(".")[-1], score=0.95, claim_id=None)]

        def get_claim_chunks(self, claim_id):
            return [dict(filename="receipt.xlsx", content=s, file_type="xlsx", score=1., claim_id=claim_id)
                    for s in row["answer_contexts"] if s.startswith("Receipt:")]

    client = RecordingClient()
    router = AgenticRAGRouter()
    kwargs = dict(query_text=query or row["query"], claim_id=row["claim_id"], engine="lm-studio",
                  embedding_engine=FakeEmbedder(), vector_store=Store(), reranking_engine=None, llm_client=client)
    if stream:
        events = list(router.run_query_stream(**kwargs))
        result = events[-1]
        assert result["status"] == "ok"
        assert "".join(e["text"] for e in events if e["type"] == "chunk") == result["answer"]
    else:
        result = router.run_query(**kwargs)
    assert result["sources"]
    return result, client


@pytest.mark.parametrize("case,required,excluded", [
    ("plan-a-comprehensive-deductible", ["$500", "Actual Cash Value"], ["$75", "towing"]),
    ("rental-upgrade-rider", ["$30", "$50", "active repairs"], []),
    ("labor-body-paint-caps", ["Sheet Metal Repair: $62", "Frame Alignment: $75", "Painting: $62",
                              "$42 per refinish hour", "guidelines"], ["cap", "maximum"]),
    ("labor-mechanical-cap", ["$110", "per hour", "guideline"], ["$62", "$75", "cap is"]),
    ("chen-custom-equipment-cap", ["$5,900", "$3,500", "$5,000", "$900", "$2,400", "confirm"], ["will pay"]),
    ("jenkins-subrogation-no-indicator", ["no subrogation indicator", "no recovery", "deductible reimbursement"],
     ["payout", "$6,300"]),
])
@pytest.mark.parametrize("stream", [False, True])
def test_replay(rows, case, required, excluded, stream):
    result, client = run_case(rows[case], stream=stream)
    assert not check_provenance(None, result["answer"], result["sources"], mode="static").redacted
    answer = result["answer"].lower()
    for term in required:
        assert term.lower() in answer
    for term in excluded:
        assert term.lower() not in answer
    assert not client.synthesis
    if case.startswith("jenkins"):
        assert "Criteria checked" in result["tool_section"]
    else:
        assert rows[case]["source"][0].lower() in answer


def test_selects_plan_and_coverage(rows):
    result, _ = run_case(rows["plan-a-comprehensive-deductible"], query="What is the comprehensive deductible for Plan B?")
    assert "$250" in result["answer"] and "$500" not in result["answer"]


@pytest.mark.parametrize("query,change", [
    ("Compare Plan A and Plan B comprehensive deductibles", None),
    ("What is the Plan A comprehensive deductible in Oregon?", None),
    (None, lambda s: s.replace("Standard Deductible", "Other Limit")),
    (None, lambda s: s + "\n" + s.replace("500 ", "700 ")),
])
def test_no_shortcut_for_ambiguity(rows, query, change):
    _, client = run_case(rows["plan-a-comprehensive-deductible"], query=query, change=change)
    assert client.synthesis


def test_changed_deductible_and_towing_values(rows):
    result, _ = run_case(rows["plan-a-comprehensive-deductible"],
                         change=lambda s: s.replace("500 ", "725 ").replace("$75/event", "$90/event"))
    assert "$725" in result["answer"] and "$90" not in result["answer"]


def test_table_labels_survive_in_general_synthesis(rows):
    _, client = run_case(rows["plan-a-comprehensive-deductible"], query="Compare the plans")
    prompt = client.synthesis[0]["messages"][1]["content"]
    assert "Standard Deductible ($): 500 | Towing &amp; Roadside Assistance: Capped at $75/event" in prompt


@pytest.mark.parametrize("case,query,expected", [
    ("rental-upgrade-rider", "What's the daily limit for the rental upgrade rider?", "$50"),
    ("labor-mechanical-cap", "What is the frame alignment hourly cap?", "$75"),
    ("plan-a-comprehensive-deductible", "Show Plan C collision deductible", "$2,000"),
])
def test_other_phrasings(rows, case, query, expected):
    result, _ = run_case(rows[case], query=query)
    assert expected in result["answer"]


@pytest.mark.parametrize("case,change", [
    ("rental-upgrade-rider", lambda s: s.split("2. Period")[0]),
    ("labor-mechanical-cap", lambda s: s.replace("2026", "2025")),
    ("chen-custom-equipment-cap", lambda s: s.replace("$5,000", "$8,000")),
])
def test_incomplete_or_changed_terms_fall_back(rows, case, change):
    _, client = run_case(rows[case], change=change)
    assert client.synthesis


def test_no_comparison_on_wrong_claim_or_bad_receipt(rows):
    from backend import claims_tools as ct
    from backend.evidence_lookup import lookup_answer

    row = rows["chen-custom-equipment-cap"]
    form = next(s for s in row["answer_contexts"] if "Endorsement Form 402:" in s)
    receipt = next(s for s in row["answer_contexts"] if s.startswith("Receipt:"))
    claims = AgenticRAGRouter().claims
    for scope, text in [(None, receipt), ("wrong", receipt),
                        (row["claim_id"], receipt.replace("$5,900", "$6,500"))]:
        matches = [dict(filename=ct.CPE_FORM, content=form),
                   dict(filename="receipt.xlsx", content=text, claim_id=scope)]
        assert lookup_answer(row["query"], matches, row["claim_id"], claims) is None



def test_gold_reference_distinguishes_declared_and_standard_limits():
    from eval.golden_queries import GOLDEN_QUERIES

    reference = next(q["reference"] for q in GOLDEN_QUERIES if q["id"] == "chen-custom-equipment-cap")
    assert "$3,500 declared limit" in reference
    assert "$5,000 standard limit" in reference


@pytest.mark.parametrize("query", [
    "Does the custom equipment exceed the deductible?",
    "Does the custom equipment exceed $6,000?",
    "Would the custom equipment exceed the cap if the wheels were excluded?",
])
def test_no_equipment_comparison_for_unrelated_thresholds(rows, query):
    _, client = run_case(rows["chen-custom-equipment-cap"], query=query)
    assert client.synthesis


@pytest.mark.parametrize("heading", ["capped hourly labor rates", "hourly labor guidelines"])
@pytest.mark.parametrize("term", ["cap", "guideline"])
def test_old_and_new_labor_documents_give_guidance(heading, term):
    from backend import claims_tools as ct
    from backend.evidence_lookup import _labor

    text = f"{heading} for the 2026 calendar year: Mechanical Work: $110 per hour"
    answer = _labor(f"what is the mechanical work labor rate {term}",
                    [{"filename": ct.LABOR_SOP, "content": text}])
    assert "guideline is $110 per hour" in answer
    assert "cap" not in answer and ct.LABOR_SOP in answer

@pytest.mark.parametrize("change", ["$85", "missing"])
def test_group_labor_lookup_requires_every_rate(rows, change):
    row = rows["labor-body-paint-caps"]
    _, client = run_case(row, change=lambda s: s.replace("$75", change))
    assert client.synthesis


def test_group_labor_guidelines_new_document(rows):
    result, client = run_case(
        rows["labor-body-paint-caps"], query="What are the labor guidelines for frame alignment and sheet metal repair?",
        change=lambda s: s.replace("capped hourly labor rates", "hourly labor guidelines"))
    assert not client.synthesis
    assert "Frame Alignment: $75" in result["answer"] and "Sheet Metal Repair: $62" in result["answer"]
    assert "Painting" not in result["answer"]
