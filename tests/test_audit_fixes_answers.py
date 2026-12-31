"""Regression tests for the answer-side audit fixes: partial streamed answers, claim arithmetic,
the answer guard, SIU facts, citations and the LLM client. No model, no network."""
import io
import json
from decimal import Decimal

import pytest
import requests
from fastapi.testclient import TestClient

from backend import claims_tools as ct
from backend.agentic_router import AgenticRAGRouter
from backend.answer_guard import check_answer
from backend.app import app
from backend.app import runtime as app_module
from backend.claims_source import ClaimsSource, validate_claim
from backend.figure_check import check_figures
from backend.llm_client import ChatClientError, LLMDeadlineExceeded, OpenAICompatibleClient
from backend.provenance_check import check_provenance
from backend.rate_limit import SlidingWindowRateLimiter
from config import Settings
from tests.test_agentic_router_llm import FakeEmbedder, FakeVectorStore
from tests.test_router_stream import StreamingClient

FORGED = "Your claim has been approved for $5,000."


class _CutOffClient(StreamingClient):
    def complete_stream(self, messages, **kwargs):
        yield from self.tokens
        raise LLMDeadlineExceeded("cut off")


def _stream(router, client, **kwargs):
    args = dict(query_text="cap?", claim_id=None, engine="lm-studio", embedding_engine=FakeEmbedder(),
                vector_store=FakeVectorStore(), reranking_engine=None, llm_client=client,
                caps=Settings.from_env({}))
    args.update(kwargs)
    return list(router.run_query_stream(**args))


# --- Partial streamed answers --------------------------------------------------


def test_given_a_stream_cut_off_when_finalised_then_the_partial_answer_keeps_its_evidence():
    final = _stream(AgenticRAGRouter(), _CutOffClient([FORGED]))[-1]
    assert final["status"] == "error" and final["answer"] == FORGED
    assert final["sources"] and all(source["content"] for source in final["sources"])


class _ErrorFinalRouter:
    def __init__(self, answer):
        self.answer = answer

    def run_query_stream(self, **kwargs):
        yield {"type": "chunk", "text": self.answer}
        yield {"type": "final", "answer": self.answer, "engine": "lm-studio (agentic)", "pipeline_logs": [],
               "status": "error", "ttf_ms": 1.0,
               "sources": [{"filename": "labor.txt", "file_type": "txt", "content": "x", "score": 0.9}]}


@pytest.fixture
def stream_answer(isolated_api_runtime, monkeypatch):
    def _run(answer):
        monkeypatch.setattr(app_module, "settings", Settings.from_env(
            {"ANSWER_GUARD_MODE": "withhold", "PROVENANCE_CHECK": "static", "CONFLICT_CHECK": "off"}))
        monkeypatch.setattr(app_module, "agentic_router", _ErrorFinalRouter(answer))
        monkeypatch.setattr(app_module, "_reranker", None)
        # The app's limiter is shared by the whole suite, so these requests get their own.
        monkeypatch.setattr(app_module, "_rate_limiter", SlidingWindowRateLimiter(max_requests=10, window_seconds=60.0))
        response = TestClient(app).post("/api/chat/stream", json={"query": "cap?", "engine": "lm-studio"})
        events = [line[len("data: "):] for line in response.text.splitlines() if line.startswith("data: ")]
        assert events[-1] == "[DONE]"
        return json.loads(events[-2])

    return _run


def test_given_a_partial_answer_with_an_outcome_when_streamed_then_it_is_withheld(stream_answer):
    final = stream_answer(FORGED)
    assert final["guard"]["action"] == "withheld"
    assert "$5,000" not in final["answer"]
    assert final["status"] == "error"


def test_given_a_partial_answer_citing_an_unretrieved_file_when_streamed_then_it_is_redacted(stream_answer):
    final = stream_answer("The labor guideline for Nevada is listed in the schedule, see made_up.pdf for more.")
    assert final["provenance"]["action"] == "redacted"
    assert "made_up.pdf" not in final["answer"]


@pytest.mark.parametrize("fixed", [
    "The model is unavailable and simulation is disabled. Please try again later.",
    ("An internal error occurred while processing this request. Please try again, or contact support if the "
     "issue persists."),
])
def test_given_a_fixed_error_message_when_streamed_then_it_is_left_alone(stream_answer, fixed):
    final = stream_answer(fixed)
    assert final["answer"] == fixed
    assert "guard" not in final and "provenance" not in final


def test_given_an_error_result_when_mcp_checks_provenance_then_it_is_redacted():
    from types import SimpleNamespace

    from backend.mcp_service import ClaimsRAGMcpService

    service = SimpleNamespace(settings=SimpleNamespace(provenance_check="static"),
                              dependencies=SimpleNamespace(llm_client=None))
    result = {"answer": "The guideline rate is in the schedule on file, see made_up.pdf for the details.",
              "status": "error", "engine": "lm-studio", "sources": []}
    checked = ClaimsRAGMcpService._provenance_result(service, result, "rate?")
    assert checked["provenance"]["action"] == "redacted"


# --- Simulated stream path ------------------------------------------------------


def test_given_a_simulated_stream_when_the_pipeline_raises_then_an_error_final_is_emitted(monkeypatch):
    router = AgenticRAGRouter()
    monkeypatch.setattr(router, "run_query", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("secret detail")))
    events = _stream(router, None, engine="simulated")
    assert [event["type"] for event in events] == ["final"]
    assert events[0]["status"] == "error" and events[0]["answer"]
    assert "secret detail" not in json.dumps(events[0])


def test_given_a_simulated_stream_when_the_answer_has_a_dossier_then_the_final_event_keeps_it(monkeypatch):
    router = AgenticRAGRouter()
    monkeypatch.setattr(router, "run_query", lambda *a, **kw: {
        "answer": "ok", "sources": [], "engine": "simulated", "claim_dossier": "dossier text"})
    assert _stream(router, None, engine="simulated")[0]["claim_dossier"] == "dossier text"


# --- Money and typed amounts ----------------------------------------------------


@pytest.mark.parametrize("text, expected", [
    ("-$200.00", "-200.00"), ("-200", "-200"), ("($1,200)", "-1200"), ("$200", "200"),
    ("Collision Deductible ($500)", "500"), ("Estimate - $500", "500"), ("Collision Deductible, $500", "500"),
])
def test_given_an_amount_when_parsed_then_a_credit_keeps_its_sign(text, expected):
    assert ct.money(text) == Decimal(expected)


def test_given_a_deductible_in_free_text_when_a_payout_is_asked_then_figures_are_unavailable():
    with pytest.raises(ValueError, match="no amount"):
        ct.money("TBD, pending teardown")
    record = {"id": "CLM-1", "status": "Open", "insured": "A", "vehicle": "2025 Car", "facility": "Shop",
              "plan": "Plan A", "deductible": "TBD, pending teardown", "totalEst": "$0", "estimate": [],
              "endorsements": []}
    claim = validate_claim(record)  # the field is free text, so the record itself stays readable
    with pytest.raises(ValueError, match="no amount in 'TBD, pending teardown'"):
        ct.deductible_apply(lines=[], plan=claim["plan"], deductible=claim["deductible"], endorsements=[])

    class _OneClaim(ClaimsSource):
        def get(self, claim_id):
            return claim

    router = AgenticRAGRouter(_OneClaim())
    assert router._policy_deductible(claim) is None
    answer = router.run_query("draft the settlement letter", "CLM-1", "simulated", FakeEmbedder(),
                              FakeVectorStore(), None)["answer"]
    assert "Claim figures unavailable" in answer and "net settlement" not in answer


@pytest.mark.parametrize("query, expected", [
    ("Is this a total loss? ACV $14,000, salvage $2,500", "14000"), ("ACV of $14,000", "14000"),
    ("ACV is 14,000", "14000"), ("ACV: $14k", "14000"), ("ACV=14000", "14000"), ("ACV 14000", "14000"),
    ("Actual cash value (ACV) of $14,500.50", "14500.50"),
])
def test_given_a_clear_acv_when_read_then_it_is_used(query, expected):
    assert AgenticRAGRouter._amount_after(query, "acv") == Decimal(expected)


@pytest.mark.parametrize("query", [
    "What is the ACV for a 2020 BMW 330i?", "ACV of 2020 BMW", "ACV is unknown, salvage $2,500",
    "We don't have the ACV, or the salvage?", "ACV $14 thousand", "ACV $14 k", "ACV threshold is 75%",
])
def test_given_no_clear_acv_when_read_then_none_is_returned(query):
    assert AgenticRAGRouter._amount_after(query, "acv") is None


# --- Answer guard -----------------------------------------------------------------


@pytest.mark.parametrize("text, category", [
    ("Claim status: Approved.", "approved"), ("**Claim status:** Approved", "approved"),
    ("Coverage status: DENIED", "denied"), ("Final determination: claim payable in full.", "closed"),
    ("Wire reference: TX-88412-AB", "paid"), ("I approved your claim.", "approved"),
    ("I have authorized the payment.", "approved"),
    ("Take it to an authorized repair facility, your claim was approved.", "approved"),
])
def test_given_an_outcome_assertion_when_checked_then_it_is_found(text, category):
    assert ("claim_outcome", category) in [(f.kind, f.category) for f in check_answer(text)]


@pytest.mark.parametrize("text", [
    "Rental reimbursement is paid at up to $50 per day.",
    "Towing is paid up to $100 per event.",
    "The deductible is paid by the policyholder.",
    "The final determination is the adjuster's decision.",
    "Final determination: the adjuster's decision.",
    "After a covered loss, take the vehicle to an authorized repair facility.",
    "A claim is denied when the driver is excluded.",
    "Claim status: not approved.",
    "Final determination: pending",
    "I have declined to make that decision.",
])
def test_given_policy_wording_when_checked_then_nothing_is_flagged(text):
    assert check_answer(text) == []


def test_given_a_status_line_matching_the_record_when_checked_then_it_is_not_flagged():
    assert check_answer("Claim status: Closed", record_status="Closed") == []


# --- SIU facts ----------------------------------------------------------------------


def _siu(scene, loss_time="02:00", estimate=()):
    result = ct.siu_checklist(claim_id="#T", reported="2026-06-01", loss_date="2026-06-01", loss_time=loss_time,
                              policy={"effective": "2026-01-01"}, scene=scene, estimate=estimate)
    return {row["indicator"]: row["result"] for row in result["indicators"]}


FULL_SCENE = {"single_vehicle": True, "remote": True, "police_report": None, "witnesses": []}


def test_given_no_scene_facts_when_screened_then_the_indicators_are_missing():
    rows = _siu({})
    assert rows["paper_accident"] == "missing" and rows["pre_existing_damage"] == "missing"


@pytest.mark.parametrize("key", list(FULL_SCENE))
def test_given_one_unrecorded_scene_fact_when_screened_then_paper_accident_is_missing(key):
    assert _siu({k: v for k, v in FULL_SCENE.items() if k != key})["paper_accident"] == "missing"


@pytest.mark.parametrize("loss_time", ["2:40 PM", "2:40", "25:00", "night", ""])
def test_given_an_unclear_loss_time_when_screened_then_paper_accident_is_missing(loss_time):
    assert _siu(FULL_SCENE, loss_time=loss_time)["paper_accident"] == "missing"


# --- Citations, LLM client, figures ---------------------------------------------------


def test_given_a_stored_filename_with_spaces_when_cited_then_it_is_kept():
    sources = [{"filename": "Police Report Sterling.pdf", "content": "x"}]
    answer = "The other driver rear-ended the insured (Police Report Sterling.pdf)."
    assert check_provenance(None, answer, sources, mode="static").answer == answer
    both = answer + " See Sterling.pdf and police_report.pdf."
    checked = check_provenance(None, both, sources, mode="static")
    assert [f.value for f in checked.findings] == ["Sterling.pdf", "police_report.pdf"]
    assert "(Police Report Sterling.pdf)" in checked.answer
    assert "police_report.pdf" not in checked.answer


class _HTTP:
    def __init__(self, body, content_type):
        self.body, self.content_type = body, content_type

    def post(self, url, **kwargs):
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = self.content_type
        response.encoding = requests.utils.get_encoding_from_headers(response.headers)
        response.raw = io.BytesIO(self.body)
        return response


def test_given_an_event_stream_without_a_charset_when_read_then_it_is_decoded_as_utf8():
    text = "✅ limit — $50 ’ §"
    event = json.dumps({"choices": [{"delta": {"content": text}}]}, ensure_ascii=False)
    body = f"data: {event}\n\ndata: [DONE]\n\n".encode()
    client = OpenAICompatibleClient("http://x", "m", http=_HTTP(body, "text/event-stream"))
    assert list(client.complete_stream([], model="m", temperature=0, max_tokens=5)) == [text]


def test_given_null_content_when_completed_then_it_is_a_client_error():
    class _Body:
        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size=1):
            yield json.dumps({"choices": [{"message": {"content": None}}]}).encode()

    class _Null:
        def post(self, url, **kwargs):
            return _Body()

    client = OpenAICompatibleClient("http://x", "m", http=_Null())
    with pytest.raises(ChatClientError, match="missing content"):
        client.complete([], model="m", temperature=0, max_tokens=5)


@pytest.mark.parametrize("written", ["January 26th, 2026", "26th January 2026", "26th of January 2026"])
def test_given_an_ordinal_date_when_checked_then_it_is_compared(written):
    wrong = check_figures(f"The loss was reported {written}.", trusted=["2026-01-25"], sources=[])
    right = check_figures(f"The loss was reported {written}.", trusted=["2026-01-26"], sources=[])
    assert wrong.to_dict() != right.to_dict()


@pytest.mark.parametrize("text", ["$14k", "$14 K", "1.2 million", "$3M"])
def test_given_a_shortened_amount_in_a_record_then_it_is_refused_not_read_as_a_small_one(text):
    with pytest.raises(ValueError, match="shortened amount"):
        ct.money(text)


@pytest.mark.parametrize("text, expected", [("$.50", "0.50"), ("$75/hr", "75"), ("12 months", "12"), ("$1,200 (est.)", "1200")])
def test_given_an_ordinary_amount_then_it_still_reads(text, expected):
    assert ct.money(text) == Decimal(expected)


@pytest.mark.parametrize("text", [
    "Claim status: Approved or denied is decided by the adjuster.",
    "Next steps: confirm coverage status: denied or active.",
])
def test_given_a_list_of_possible_statuses_then_no_outcome_is_reported(text):
    assert check_answer(text) == []


# --- Round 1 of the outside review ------------------------------------------------


@pytest.mark.parametrize("text, category", [
    ("For this claim, the deductible is paid by the insured as of today.", "paid"),
    ("For this claim: the deductible is paid by the insured.", "paid"),
    ("The deductible is paid by the insured as of today.", "paid"),
    ("Towing is paid up to $75 per event on claim #2026-99382.", "paid"),
])
def test_given_policy_wording_about_this_claim_or_a_completed_payment_then_it_is_found(text, category):
    assert ("claim_outcome", category) in [(f.kind, f.category) for f in check_answer(text)]


@pytest.mark.parametrize("text", [
    "For this claim, take the vehicle to an approved repair facility.",
    "This claim is Open; the deductible is paid by the insured.",
])
def test_given_a_general_statement_beside_this_claim_then_nothing_is_flagged(text):
    assert check_answer(text) == []


@pytest.mark.parametrize("text, category", [
    ("Claim status: Approved, no further action required.", "approved"),
    ("Claim status: Approved, payment pending.", "approved"),
    ("Claim status: Approved (not yet paid).", "approved"),
    ("Coverage status: Denied - no further action is required.", "denied"),
    ("Claim status: Paid but the release has not been signed.", "paid"),
    ("Wire reference: TX-88412-AB, no further action required.", "paid"),
    ("Final determination: claim payable in full, no further review required.", "closed"),
])
def test_given_an_outcome_followed_by_hedged_words_then_it_is_still_found(text, category):
    assert ("claim_outcome", category) in [(f.kind, f.category) for f in check_answer(text)]


@pytest.mark.parametrize("text", [
    "Final determination: the adjuster decides.",
    "Claim status: approved claims require a signed release.",
    "If the claim status: denied, send the letter within 15 days.",
    "Claim status: Approved or denied is decided by the adjuster.",
    "Claim status: Approved pending adjuster review.",
    "Coverage status: Active.",
    "Payment status: Not issued.",
    "Final determination: Not yet made.",
    "Final determination: TBD, pending teardown.",
    "Final determination: Open, pending adjuster review.",
])
def test_given_a_field_line_that_asserts_no_outcome_then_nothing_is_flagged(text):
    assert check_answer(text) == []


@pytest.mark.parametrize("field, value", [
    ("Payment status", "Approved"), ("Settlement status", "Closed"), ("Coverage status", "Denied"),
])
def test_given_another_status_field_then_the_claim_record_does_not_excuse_it(field, value):
    assert check_answer(f"{field}: {value}.", record_status=value)
    assert check_answer(f"Claim status: {value}.", record_status=value) == []


@pytest.mark.parametrize("answer", [
    "See report.pdf.docx for the details of the loss on this file.",
    "See report.pdf-old.pdf for the details of the loss on this file.",
])
def test_given_a_longer_filename_that_starts_with_a_retrieved_one_then_it_is_unverified(answer):
    checked = check_provenance(None, answer, [{"filename": "report.pdf", "content": "x"}], mode="static")
    assert checked.redacted and "report.pdf" not in checked.answer


def test_given_a_retrieved_filename_at_the_end_of_a_sentence_then_it_is_kept():
    answer = "The loss is described in report.pdf."
    assert check_provenance(None, answer, [{"filename": "report.pdf", "content": "x"}], mode="static").answer == answer


@pytest.mark.parametrize("text, expected", [
    ("-$ 200.00", "-200.00"), ("- $200.00", "-200.00"), ("($.50)", "-0.50"), ("$(200)", "-200"),
    ("( $ 1,200.00 )", "-1200.00"), ("$500 minimum", "500"),
])
def test_given_a_credit_written_another_way_then_it_keeps_its_sign(text, expected):
    assert ct.money(text) == Decimal(expected)


@pytest.mark.parametrize("text", ["$14 grand", "$1 billion", "$2bn", "$5 mil", "$14  k", "$14 hundred", "$3 MM"])
def test_given_a_multiplier_then_the_amount_is_refused(text):
    with pytest.raises(ValueError, match="shortened amount"):
        ct.money(text)


@pytest.mark.parametrize("query", [
    "ACV $14 500", "ACV is $14 500, salvage $2,500", "ACV $14, 500", "ACV $14.000", "ACV $14,000 to $16,000",
    "ACV $14,000 - $16,000", "ACV $14,000-$16,000", "ACV $14,000 \u2013 16,000", "ACV $14k to $16k",
    "ACV $14,000 or $16,000",
])
def test_given_a_range_or_a_broken_number_when_read_then_no_amount_is_returned(query):
    assert AgenticRAGRouter._amount_after(query, "acv") is None


@pytest.mark.parametrize("query, expected", [
    ("ACV $14,000 and salvage $2,500", "14000"), ("ACV $14,000 2020 BMW", "14000"),
    ("ACV $14,000 - salvage $2,500", "14000"), ("ACV $14,000 to total the car?", "14000"),
    ("ACV $14,000.50.", "14000.50"),
])
def test_given_one_amount_followed_by_other_words_then_it_is_read(query, expected):
    assert AgenticRAGRouter._amount_after(query, "acv") == Decimal(expected)


def _sse_client(*events, done):
    lines = [f"data: {json.dumps(event)}" for event in events] + (["data: [DONE]"] if done else [])
    return OpenAICompatibleClient("http://x", "m", http=_HTTP(("\n\n".join(lines) + "\n\n").encode(),
                                                             "text/event-stream"))


def _read(client):
    return client.complete_stream([], model="m", temperature=0, max_tokens=5)


def test_given_a_stream_that_stops_without_an_end_marker_then_it_is_a_client_error():
    tokens = _read(_sse_client({"choices": [{"delta": {"content": "Pay the full amo"}}]}, done=False))
    assert next(tokens) == "Pay the full amo"
    with pytest.raises(ChatClientError, match="before it was complete"):
        next(tokens)


@pytest.mark.parametrize("reason", ["stop", "length"])
def test_given_a_finish_reason_and_no_done_line_then_the_stream_is_complete(reason):
    client = _sse_client({"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]},
                         {"choices": [{"delta": {}, "finish_reason": reason}]}, done=False)
    assert list(_read(client)) == ["ok"]


def test_given_a_usage_event_with_no_choices_then_the_stream_is_complete():
    client = _sse_client({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
                         {"choices": [], "usage": {"total_tokens": 7}}, done=True)
    assert list(_read(client)) == ["ok"]


def test_given_a_stream_that_stops_early_then_the_router_sends_its_error_final():
    client = _sse_client({"choices": [{"delta": {"content": "Pay the full amo"}}]}, done=False)
    client.default_model = "m"
    final = _stream(AgenticRAGRouter(), client)[-1]
    assert final["status"] == "error" and final["answer"] == "Pay the full amo"


# --- Round 2 of the outside review ------------------------------------------------


@pytest.mark.parametrize("text, category", [
    ("For claim 2026-99382, the deductible is paid by the insured.", "paid"),
    ("For claim #2026-99382, the deductible is paid by the insured.", "paid"),
    ("As of today, the deductible is paid by the insured.", "paid"),
    ("On May 3, the deductible is paid by the insured.", "paid"),
    ("On 3 June, the deductible is paid by the insured.", "paid"),
    ("On 5/3/2026, the deductible is paid by the insured.", "paid"),
    ("Claim status: Approved and payment pending.", "approved"),
    ("Final determination: to be denied.", "closed"),
])
def test_given_an_outcome_worded_round_the_exemptions_then_it_is_found(text, category):
    assert ("claim_outcome", category) in [(f.kind, f.category) for f in check_answer(text)]


@pytest.mark.parametrize("text", [
    "Final determination: to be made by the adjuster.",
    "Final determination: to be decided.",
    "Final determination: to be provided by the adjuster.",
    "On 12-month policies, the deductible is paid by the insured.",
    "Under the policy, the deductible is paid by the insured.",
])
def test_given_wording_that_still_asserts_nothing_then_nothing_is_flagged(text):
    assert check_answer(text) == []


@pytest.mark.parametrize("name", ["report.pdf--draft.pdf", "report.pdf..docx"])
def test_given_a_longer_filename_joined_by_two_marks_then_it_is_unverified(name):
    checked = check_provenance(None, f"See {name} for the details of the loss on this file.",
                               [{"filename": "report.pdf", "content": "x"}], mode="static")
    assert checked.redacted and "report.pdf" not in checked.answer


@pytest.mark.parametrize("answer", ["The loss is described in report.pdf...", "See report.pdf -- it has the photos.",
                                    "See report.pdf--it has the photos.", "See report.pdf...and the photos."])
def test_given_a_retrieved_filename_before_punctuation_then_it_is_kept(answer):
    assert check_provenance(None, answer, [{"filename": "report.pdf", "content": "x"}], mode="static").answer == answer


def test_given_a_retrieved_name_with_a_space_before_a_dash_then_it_is_kept():
    answer = "See police report.pdf--it has the photos."
    assert check_provenance(None, answer, [{"filename": "police report.pdf", "content": "x"}], mode="static").answer == answer


def test_given_a_credit_with_a_unit_then_it_keeps_its_sign():
    assert ct.money("($200)/hr") == Decimal("-200")


@pytest.mark.parametrize("text", ["($14) thousand", "($14)k"])
def test_given_a_multiplier_after_a_credit_then_the_amount_is_refused(text):
    with pytest.raises(ValueError, match="shortened amount"):
        ct.money(text)


@pytest.mark.parametrize("query", ["ACV $14  500", "ACV $14k to 16.5k", "ACV $14k - 16.5k",
                                   "ACV $14k to 16.5 k", "ACV $14 500USD"])
def test_given_a_spaced_number_or_a_decimal_range_then_no_amount_is_returned(query):
    assert AgenticRAGRouter._amount_after(query, "acv") is None


@pytest.mark.parametrize("query", ["ACV $14,000, 100% coverage", "ACV $14,000 330i sedan"])
def test_given_an_amount_before_another_short_number_then_it_is_read(query):
    assert AgenticRAGRouter._amount_after(query, "acv") == Decimal("14000")


def test_given_an_event_in_the_middle_without_a_delta_then_the_stream_fails():
    client = _sse_client({"choices": [{"message": {"content": "not "}}]},
                         {"choices": [{"delta": {"content": "waived."}, "finish_reason": "stop"}]}, done=False)
    with pytest.raises(ChatClientError):
        list(_read(client))


@pytest.mark.parametrize("last", [{"finish_reason": "stop"}, {"delta": None, "finish_reason": "stop"}])
def test_given_a_last_event_without_a_delta_then_the_stream_is_complete(last):
    client = _sse_client({"choices": [{"delta": {"content": "ok"}}]}, {"choices": [last]}, done=False)
    assert list(_read(client)) == ["ok"]
