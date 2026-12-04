"""Document currency: a document that is not in force on the search date is never retrieved, in
either store and on every retrieval path, and stays listed and readable. Store tests run against
SQLite always and against Postgres when POSTGRES_DSN is set, with the same assertions."""

import base64
import hashlib
import json
import os
import sqlite3
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.app import app
from backend.app import runtime as app_module
from backend.audit import JsonlAuditSink
from backend.rag_engine import SQLiteVectorStore, clean_iso_date, currency_status
from backend.rate_limit import SlidingWindowRateLimiter

REPO_ROOT = Path(__file__).resolve().parents[1]
POSTGRES_DSN = os.environ.get("POSTGRES_DSN")
TODAY = date.today()
YESTERDAY, TOMORROW = (TODAY - timedelta(days=1)).isoformat(), (TODAY + timedelta(days=1)).isoformat()
LAST_YEAR, NEXT_YEAR = (TODAY - timedelta(days=365)).isoformat(), (TODAY + timedelta(days=365)).isoformat()

OLD_RULE = "Glass endorsement: the windshield deductible is waived for repair. This is the 2024 rule."
NEW_RULE = "Glass endorsement: the windshield deductible is fifty dollars for repair. This is the 2026 rule."
QUESTION = "What is the windshield deductible under the glass endorsement?"


def _hash_embed(text: str):
    digest = hashlib.md5(text.encode("utf-8")).digest()
    vec = np.frombuffer(digest * 48, dtype=np.uint8)[:384].astype(np.float32) / 255.0
    vec += np.arange(384, dtype=np.float32) / 10000.0
    return vec / np.linalg.norm(vec)


class _Embedder:
    def embed_chunks(self, chunks):
        return [_hash_embed(c) for c in chunks]

    def embed_query(self, query):
        return _hash_embed(query)


class _Reranker:
    """Keeps every candidate, in order: enough to exercise the rerank, claim-candidate and
    named-document paths."""

    def rerank(self, query, passages, top_k=4):
        return [dict(p, rerank_score=float(len(passages) - i)) for i, p in enumerate(passages)][:top_k]


def _provision(dsn: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    old = os.environ.get("POSTGRES_DSN")
    os.environ["POSTGRES_DSN"] = dsn
    try:
        command.upgrade(cfg, "head")
    finally:
        if old is None:
            os.environ.pop("POSTGRES_DSN", None)
        else:
            os.environ["POSTGRES_DSN"] = old


@pytest.fixture(scope="module")
def provisioned_dsn():
    _provision(POSTGRES_DSN)
    return POSTGRES_DSN


def _postgres_store(dsn, tmp_path, mode="exact"):
    from backend.postgres_store import PostgresVectorStore

    return PostgresVectorStore(dsn=dsn, tenant_id=f"cur-{uuid.uuid4().hex[:10]}", storage_dir=str(tmp_path / "pgdocs"),
                               embedding_dimensions=384, vector_search_mode=mode)


def _drop_tenant(dsn, store):
    import psycopg

    store.close()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM documents WHERE tenant_id = %s", (store.tenant_id,))


needs_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="POSTGRES_DSN not set")


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=needs_postgres),
                        pytest.param("postgres-hnsw", marks=needs_postgres)])
def store(request, tmp_path):
    if request.param == "sqlite":
        yield SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs"))
        return
    dsn = request.getfixturevalue("provisioned_dsn")
    built = _postgres_store(dsn, tmp_path, mode="hnsw" if request.param.endswith("hnsw") else "exact")
    yield built
    _drop_tenant(dsn, built)


@pytest.fixture
def rules(store):
    """An old and a new version of the same rule, both in force until a test says otherwise."""
    store.add_document("glass_endorsement_2024.txt", "txt", 10, OLD_RULE, _Embedder())
    store.add_document("glass_endorsement_2026.txt", "txt", 10, NEW_RULE, _Embedder())
    return store


def _found(store, **kwargs):
    matches = store.search_similarity(_Embedder().embed_query(QUESTION), QUESTION, **kwargs)
    return sorted({m["filename"] for m in matches})


BOTH = ["glass_endorsement_2024.txt", "glass_endorsement_2026.txt"]


# --- pure helpers ------------------------------------------------------------


@pytest.mark.parametrize("starts,ends,expected", [
    (None, None, "current"), (LAST_YEAR, None, "current"), (None, NEXT_YEAR, "current"),
    (None, YESTERDAY, "retired"), (TOMORROW, None, "scheduled"),
    (None, TODAY.isoformat(), "retired"),      # effective_to is the first day it no longer applies
    (TODAY.isoformat(), None, "current"),      # effective_from is the first day it applies
])
def test_given_dates_then_the_status_follows_them(starts, ends, expected):
    assert currency_status(starts, ends) == expected


@pytest.mark.parametrize("value", ["2026-13-01", "2026-02-30", "12/04/2026", "2026-1-1", "tomorrow", 20261204])
def test_given_something_that_is_not_a_date_then_it_is_rejected(value):
    with pytest.raises(ValueError):
        clean_iso_date(value, "effective_to")


def test_given_no_date_then_none():
    assert clean_iso_date(None, "x") is None and clean_iso_date("", "x") is None


# --- both stores -------------------------------------------------------------


def test_given_no_dates_then_every_document_is_found_and_listed_as_current(rules):
    assert _found(rules) == BOTH
    rows = {row["filename"]: row for row in rules.get_all_documents()}
    assert {row["currency"] for row in rows.values()} == {"current"}
    assert rows["glass_endorsement_2024.txt"]["effective_to"] is None


def test_given_a_retired_document_then_no_retrieval_path_returns_it(rules):
    row = rules.set_document_currency("glass_endorsement_2024.txt", effective_to=YESTERDAY,
                                      superseded_by="glass_endorsement_2026.txt")

    assert (row["currency"], row["effective_to"], row["superseded_by"]) == ("retired", YESTERDAY, "glass_endorsement_2026.txt")
    new_only = ["glass_endorsement_2026.txt"]
    assert _found(rules) == new_only                                   # hybrid
    assert _found(rules, use_fts=False) == new_only                    # vector only
    assert _found(rules, reranking_engine=_Reranker()) == new_only     # reranked
    named = "Per the glass endorsement 2024 guideline, what is the windshield deductible?"
    matches = rules.search_similarity(_Embedder().embed_query(named), named, reranking_engine=_Reranker())
    assert {m["filename"] for m in matches} == set(new_only)           # naming it does not pin it back


def test_given_a_retired_document_then_it_is_still_listed_and_readable(rules):
    rules.set_document_currency("glass_endorsement_2024.txt", effective_to=YESTERDAY)

    listed = {row["filename"]: row["currency"] for row in rules.get_all_documents()}
    assert listed == {"glass_endorsement_2024.txt": "retired", "glass_endorsement_2026.txt": "current"}
    assert "2024 rule" in rules.get_document_content("glass_endorsement_2024.txt")


def test_given_a_document_that_takes_effect_later_then_it_is_not_found_until_that_day(rules):
    rules.set_document_currency("glass_endorsement_2026.txt", effective_from=TOMORROW)

    assert _found(rules) == ["glass_endorsement_2024.txt"]
    assert _found(rules, as_of=TOMORROW) == BOTH
    assert {r["filename"]: r["currency"] for r in rules.get_all_documents()}["glass_endorsement_2026.txt"] == "scheduled"


def test_given_an_as_of_date_then_the_version_in_force_on_that_date_is_found(rules):
    switch = (TODAY - timedelta(days=30)).isoformat()
    rules.set_document_currency("glass_endorsement_2024.txt", effective_to=switch)
    rules.set_document_currency("glass_endorsement_2026.txt", effective_from=switch)

    assert _found(rules) == ["glass_endorsement_2026.txt"]
    assert _found(rules, as_of=LAST_YEAR) == ["glass_endorsement_2024.txt"]
    assert _found(rules, as_of=switch) == ["glass_endorsement_2026.txt"]   # the switch day belongs to the new one
    day_before = (date.fromisoformat(switch) - timedelta(days=1)).isoformat()
    assert _found(rules, as_of=day_before, use_fts=False) == ["glass_endorsement_2024.txt"]


def test_given_cleared_dates_then_the_document_is_in_force_again(rules):
    rules.set_document_currency("glass_endorsement_2024.txt", effective_to=YESTERDAY)
    assert _found(rules) == ["glass_endorsement_2026.txt"]

    row = rules.set_document_currency("glass_endorsement_2024.txt")

    assert (row["currency"], row["effective_to"]) == ("current", None)
    assert _found(rules) == BOTH


def test_given_a_retired_document_uploaded_again_then_it_stays_retired(rules):
    rules.set_document_currency("glass_endorsement_2024.txt", effective_to=YESTERDAY,
                                superseded_by="glass_endorsement_2026.txt")

    rules.add_document("glass_endorsement_2024.txt", "txt", 10, OLD_RULE + " Typo corrected.", _Embedder())

    row = {r["filename"]: r for r in rules.get_all_documents()}["glass_endorsement_2024.txt"]
    assert (row["currency"], row["effective_to"], row["superseded_by"]) == ("retired", YESTERDAY, "glass_endorsement_2026.txt")
    assert _found(rules) == ["glass_endorsement_2026.txt"]


def test_given_the_same_filename_in_a_claim_then_only_the_named_scope_is_retired(rules):
    rules.add_document("glass_endorsement_2024.txt", "txt", 10, OLD_RULE + " Copy in the claim file.", _Embedder(),
                       claim_id="CLM-1")

    rules.set_document_currency("glass_endorsement_2024.txt", effective_to=YESTERDAY)

    assert rules.get_claim_documents("CLM-1")[0]["currency"] == "current"
    in_claim = rules.search_similarity(_Embedder().embed_query(QUESTION), QUESTION, claim_id="CLM-1",
                                       reranking_engine=_Reranker())
    assert {(m["filename"], m["claim_id"]) for m in in_claim} == {
        ("glass_endorsement_2026.txt", None), ("glass_endorsement_2024.txt", "CLM-1")}


def test_given_a_retired_claim_document_then_the_claim_candidates_leave_it_out(rules):
    rules.add_document("adjuster_note.txt", "txt", 10, "Adjuster note: windshield deductible discussed with insured.",
                       _Embedder(), claim_id="CLM-1")

    rules.set_document_currency("adjuster_note.txt", "CLM-1", effective_to=YESTERDAY)

    matches = rules.search_similarity(_Embedder().embed_query(QUESTION), QUESTION, claim_id="CLM-1",
                                      reranking_engine=_Reranker())
    assert "adjuster_note.txt" not in {m["filename"] for m in matches}
    assert rules.get_claim_documents("CLM-1")[0]["currency"] == "retired"


def test_given_a_document_that_does_not_exist_then_nothing_is_changed(rules):
    assert rules.set_document_currency("absent.txt", effective_to=YESTERDAY) is None
    assert _found(rules) == BOTH


def test_given_an_as_of_that_is_not_a_date_then_the_search_refuses(rules):
    with pytest.raises(ValueError, match="as_of"):
        rules.search_similarity(_Embedder().embed_query(QUESTION), QUESTION, as_of="last tuesday")


# --- SQLite only -------------------------------------------------------------


def test_given_a_database_from_before_this_change_then_it_gains_the_columns_and_keeps_its_documents(tmp_path):
    db_path = str(tmp_path / "old.db")
    first = SQLiteVectorStore(db_path=db_path, storage_dir=str(tmp_path / "docs"))
    first.add_document("glass_endorsement_2024.txt", "txt", 10, OLD_RULE, _Embedder())
    with sqlite3.connect(db_path) as conn:
        for column in ("effective_from", "effective_to", "superseded_by"):
            conn.execute(f"ALTER TABLE documents DROP COLUMN {column}")

    reopened = SQLiteVectorStore(db_path=db_path, storage_dir=str(tmp_path / "docs"))

    assert _found(reopened) == ["glass_endorsement_2024.txt"]
    assert reopened.set_document_currency("glass_endorsement_2024.txt", effective_to=YESTERDAY)["currency"] == "retired"
    assert _found(reopened) == []


def test_given_two_store_objects_on_one_database_then_a_retirement_reaches_the_other_ones_cache(tmp_path):
    db_path, docs = str(tmp_path / "shared.db"), str(tmp_path / "docs")
    writer = SQLiteVectorStore(db_path=db_path, storage_dir=docs)
    reader = SQLiteVectorStore(db_path=db_path, storage_dir=docs)
    writer.add_document("glass_endorsement_2024.txt", "txt", 10, OLD_RULE, _Embedder())
    assert _found(reader, use_fts=False) == ["glass_endorsement_2024.txt"]   # reader's cache is now warm

    writer.set_document_currency("glass_endorsement_2024.txt", effective_to=YESTERDAY)

    assert _found(reader, use_fts=False) == []


# --- Postgres only -----------------------------------------------------------


@needs_postgres
def test_given_two_tenants_then_retiring_a_document_touches_one(provisioned_dsn, tmp_path):
    ours, theirs = _postgres_store(provisioned_dsn, tmp_path), _postgres_store(provisioned_dsn, tmp_path)
    try:
        for tenant_store in (ours, theirs):
            tenant_store.add_document("glass_endorsement_2024.txt", "txt", 10, OLD_RULE, _Embedder())

        ours.set_document_currency("glass_endorsement_2024.txt", effective_to=YESTERDAY)

        assert _found(ours) == [] and _found(theirs) == ["glass_endorsement_2024.txt"]
        assert theirs.get_all_documents()[0]["currency"] == "current"
    finally:
        _drop_tenant(provisioned_dsn, ours)
        _drop_tenant(provisioned_dsn, theirs)


@needs_postgres
def test_given_a_range_that_ends_before_it_starts_then_the_database_itself_refuses(provisioned_dsn, tmp_path):
    import psycopg

    built = _postgres_store(provisioned_dsn, tmp_path)
    try:
        built.add_document("glass_endorsement_2024.txt", "txt", 10, OLD_RULE, _Embedder())
        with pytest.raises(psycopg.errors.CheckViolation):
            built.set_document_currency("glass_endorsement_2024.txt", effective_from=TOMORROW, effective_to=YESTERDAY)
        assert built.get_all_documents()[0]["currency"] == "current"
    finally:
        _drop_tenant(provisioned_dsn, built)


# --- the API -----------------------------------------------------------------


@pytest.fixture
def api(tmp_path, monkeypatch):
    built = SQLiteVectorStore(db_path=str(tmp_path / "api.db"), storage_dir=str(tmp_path / "api_docs"))
    sink_path = tmp_path / "audit.jsonl"
    monkeypatch.setattr(app_module, "vector_store", built)
    monkeypatch.setattr(app_module, "_audit_sink", JsonlAuditSink(sink_path))
    monkeypatch.setattr(app_module, "_get_embedding_engine", lambda: _Embedder())
    monkeypatch.setattr(app_module, "_reranker", None)  # no model weights in the test environment
    monkeypatch.setattr(app_module, "_rate_limiter", SlidingWindowRateLimiter(max_requests=1000, window_seconds=60.0))
    built.add_document("glass_endorsement_2024.txt", "txt", 10, OLD_RULE, _Embedder())
    built.add_document("glass_endorsement_2026.txt", "txt", 10, NEW_RULE, _Embedder())

    def events():
        lines = sink_path.read_text(encoding="utf-8").splitlines() if sink_path.exists() else []
        return [e for e in map(json.loads, lines) if e["event"] == "document_currency"]

    return TestClient(app), built, events


def _retire(client, **overrides):
    body = {"filename": "glass_endorsement_2024.txt", "effective_to": YESTERDAY,
            "superseded_by": "glass_endorsement_2026.txt", **overrides}
    return client.post("/api/documents/currency", json=body)


def test_given_a_retirement_through_the_api_then_the_document_is_no_longer_a_source(api):
    client, built, events = api

    response = _retire(client)

    assert response.status_code == 200
    assert response.json()["currency"] == "retired" and response.json()["superseded_by"] == "glass_endorsement_2026.txt"
    assert _found(built) == ["glass_endorsement_2026.txt"]
    listed = {row["filename"]: row["currency"] for row in client.get("/api/documents").json()}
    assert listed == {"glass_endorsement_2024.txt": "retired", "glass_endorsement_2026.txt": "current"}
    event = events()[0]
    assert (event["outcome"], event["filename"], event["effective_to"], event["currency"]) == (
        "updated", "glass_endorsement_2024.txt", YESTERDAY, "retired")


def test_given_a_retired_document_then_a_chat_answer_does_not_cite_it(api):
    client, _, _ = api
    _retire(client)

    response = client.post("/api/chat", json={"query": QUESTION, "engine": "simulated"})

    assert response.status_code == 200
    sources = {source["filename"] for source in response.json().get("sources", [])}
    assert "glass_endorsement_2024.txt" not in sources
    assert "glass_endorsement_2026.txt" in sources


@pytest.mark.parametrize("overrides,detail", [
    ({"effective_to": "12/04/2026"}, "YYYY-MM-DD"),
    ({"effective_to": "2026-02-30"}, "not a real date"),
    ({"effective_from": TOMORROW, "effective_to": YESTERDAY}, "later than"),
    ({"effective_from": YESTERDAY, "effective_to": YESTERDAY}, "later than"),
    ({"superseded_by": "glass_endorsement_2024.txt"}, "supersede itself"),
    ({"superseded_by": "no_such_document.txt"}, "not in the same scope"),
])
def test_given_a_request_that_makes_no_sense_then_400_and_nothing_changes(api, overrides, detail):
    client, built, events = api

    response = _retire(client, **overrides)

    assert response.status_code == 400
    assert detail in response.json()["detail"]
    assert _found(built) == BOTH
    assert [e["outcome"] for e in events()] == ["invalid"]


def test_given_a_document_that_does_not_exist_then_404(api):
    client, _, events = api

    response = _retire(client, filename="absent.txt")

    assert response.status_code == 404
    assert [e["outcome"] for e in events()] == ["not_found"]


def test_given_null_dates_then_the_document_is_in_force_again(api):
    client, built, _ = api
    _retire(client)

    response = client.post("/api/documents/currency", json={"filename": "glass_endorsement_2024.txt"})

    assert response.status_code == 200 and response.json()["currency"] == "current"
    assert _found(built) == BOTH


def test_given_a_claim_under_legal_hold_then_its_document_can_be_retired_but_not_deleted(api, tmp_path, monkeypatch):
    from backend.legal_hold import LegalHoldError, LegalHolds, guard_store

    client, built, _ = api
    holds_file = tmp_path / "holds.json"
    holds_file.write_text(json.dumps({"holds": [{"claim_id": "CLM-HELD"}]}), encoding="utf-8")
    holds = LegalHolds(str(holds_file))
    guard_store(built, holds)
    monkeypatch.setattr(app_module, "legal_holds", holds, raising=False)
    built.add_document("estimate.txt", "txt", 10, OLD_RULE, _Embedder(), claim_id="CLM-HELD")

    body = {"filename": "estimate.txt", "claim_id": "CLM-HELD", "effective_to": YESTERDAY}
    response = client.post("/api/documents/currency", json=body)

    assert response.status_code == 200 and response.json()["currency"] == "retired"
    assert "estimate.txt" not in _found(built, claim_id="CLM-HELD")
    with pytest.raises(LegalHoldError):
        built.delete_document("estimate.txt", "CLM-HELD")
    assert [d["filename"] for d in built.get_claim_documents("CLM-HELD")] == ["estimate.txt"]


def test_given_an_adjuster_then_they_may_not_change_when_a_document_is_in_force(api, monkeypatch):
    import jwt as pyjwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from backend.authn import OIDCAuthenticator
    from backend.rbac import ClaimAccessPolicy

    client, built, events = api
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = key.public_key().public_numbers()

    def b64(value):
        return base64.urlsafe_b64encode(value.to_bytes((value.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()

    jwks = {"keys": [{"kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256", "n": b64(numbers.n), "e": b64(numbers.e)}]}
    issuer, audience = "https://idp.example.com", "claimsrag-app"
    monkeypatch.setattr(app_module, "_authenticator", OIDCAuthenticator(
        issuer=issuer, client_id=audience, jwks_url=f"{issuer}/jwks", jwks_fetcher=lambda url: jwks, clock=lambda: 1000.0))
    monkeypatch.setattr(app_module, "_claim_access_policy", ClaimAccessPolicy())
    from dataclasses import replace
    monkeypatch.setattr(app_module, "settings", replace(app_module.settings, tenant_id="tenant-a"))

    def token(roles):
        payload = {"sub": "user-1", "tenant_id": "tenant-a", "roles": roles, "iss": issuer, "aud": audience,
                   "exp": datetime.now(timezone.utc) + timedelta(hours=1)}
        return {"Authorization": "Bearer " + pyjwt.encode(payload, key, algorithm="RS256", headers={"kid": "k1"})}

    body = {"filename": "glass_endorsement_2024.txt", "effective_to": YESTERDAY}
    assert client.post("/api/documents/currency", json=body, headers=token(["adjuster"])).status_code == 403
    assert client.post("/api/documents/currency", json=body).status_code == 401
    assert _found(built) == BOTH
    assert client.post("/api/documents/currency", json=body, headers=token(["supervisor"])).status_code == 200
    assert _found(built) == ["glass_endorsement_2026.txt"]
