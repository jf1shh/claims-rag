"""The model register (docs/governance/model-register.md) must describe the models that actually
run: the versions the image is built with, the same versions at build and at run time, and an
entry for every default model. Also covers the revision settings and the model fields on the chat
audit event. No model is loaded here."""

import json
import re
import sys
import types
from pathlib import Path

import pytest

from config import Settings

ROOT = Path(__file__).parents[1]
REGISTER = (ROOT / "docs" / "governance" / "model-register.md").read_text(encoding="utf-8")
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
COMMIT = re.compile(r"\b[0-9a-f]{40}\b")


def _image_revision(variable: str) -> str:
    match = re.search(rf"{variable}=([0-9a-f]{{40}})\b", DOCKERFILE)
    assert match, f"the Dockerfile does not pin {variable} to a full commit hash"
    return match.group(1)


# --- the register against the image and the configuration --------------------


@pytest.mark.parametrize("variable", ["EMBEDDING_MODEL_REVISION", "RERANKER_MODEL_REVISION"])
def test_given_the_image_then_it_pins_each_model_to_the_commit_the_register_records(variable):
    revision = _image_revision(variable)

    assert f"Commit `{revision}`" in REGISTER, f"the register does not record {variable}={revision}"


def test_given_the_register_then_it_names_no_commit_the_image_does_not_use():
    pinned = {_image_revision("EMBEDDING_MODEL_REVISION"), _image_revision("RERANKER_MODEL_REVISION")}

    assert set(COMMIT.findall(REGISTER)) == pinned


def test_given_the_image_then_the_pins_are_set_before_the_models_are_downloaded():
    assert DOCKERFILE.index("EMBEDDING_MODEL_REVISION=") < DOCKERFILE.index("RUN python scripts/precache_models.py")
    assert DOCKERFILE.index("RERANKER_MODEL_REVISION=") < DOCKERFILE.index("RUN python scripts/precache_models.py")


def test_given_the_default_models_then_each_has_a_register_entry_with_a_licence():
    defaults = Settings()

    assert f"sentence-transformers/{defaults.embedding_model}" in REGISTER
    assert defaults.reranker_model in REGISTER
    assert REGISTER.count("| Licence | Apache-2.0 (checked on the model card,") == 2


def test_given_the_precache_script_then_it_downloads_the_models_the_application_loads():
    from scripts import precache_models

    defaults = Settings()
    names = [name for name, _ in precache_models.MODELS]
    assert names == [f"sentence-transformers/{defaults.embedding_model}", defaults.reranker_model]
    assert precache_models.plan({}) == [(names[0], None), (names[1], None)]
    assert precache_models.plan({"EMBEDDING_MODEL_REVISION": "abc123", "RERANKER_MODEL_REVISION": " def456 "}) == [
        (names[0], "abc123"), (names[1], "def456")]


# --- the settings ------------------------------------------------------------


def test_given_no_revision_settings_then_nothing_is_pinned():
    settings = Settings.from_env({"APP_ENV": "test"})

    assert settings.embedding_model_revision is None and settings.reranker_model_revision is None


def test_given_revision_settings_then_they_are_read():
    settings = Settings.from_env({"APP_ENV": "test", "EMBEDDING_MODEL_REVISION": " 1110a243fdf4 ",
                                  "RERANKER_MODEL_REVISION": "refs/pr/4"})

    assert settings.embedding_model_revision == "1110a243fdf4"
    assert settings.reranker_model_revision == "refs/pr/4"


@pytest.mark.parametrize("value", ["main; rm -rf /", "a b", "x" * 101, "../$(id)"])
def test_given_a_revision_that_is_not_a_hash_tag_or_branch_then_startup_stops(value):
    with pytest.raises(ValueError, match="EMBEDDING_MODEL_REVISION"):
        Settings.from_env({"APP_ENV": "test", "EMBEDDING_MODEL_REVISION": value})


# --- the engines pass the revision on ----------------------------------------


@pytest.fixture
def fake_library(monkeypatch):
    """A stand-in for sentence_transformers that records how each model was requested."""
    calls = []

    class _Model:
        def __init__(self, name, **kwargs):
            calls.append((type(self).__name__, name, kwargs))

    library = types.ModuleType("sentence_transformers")
    library.SentenceTransformer = type("SentenceTransformer", (_Model,), {})
    library.CrossEncoder = type("CrossEncoder", (_Model,), {})
    monkeypatch.setitem(sys.modules, "sentence_transformers", library)
    monkeypatch.delenv("EMBEDDING_MODEL_REVISION", raising=False)
    monkeypatch.delenv("RERANKER_MODEL_REVISION", raising=False)
    return calls


def test_given_no_revision_then_the_models_are_requested_exactly_as_before(fake_library):
    from backend.rag_engine import EmbeddingEngine, RerankingEngine

    EmbeddingEngine("all-MiniLM-L6-v2")
    RerankingEngine("cross-encoder/ms-marco-MiniLM-L-6-v2", device="cpu")

    assert fake_library == [("SentenceTransformer", "all-MiniLM-L6-v2", {}),
                            ("CrossEncoder", "cross-encoder/ms-marco-MiniLM-L-6-v2", {"device": "cpu"})]


def test_given_a_revision_then_exactly_that_version_is_requested(fake_library):
    from backend.rag_engine import EmbeddingEngine, RerankingEngine

    embedder = EmbeddingEngine("all-MiniLM-L6-v2", revision="aaa111")
    reranker = RerankingEngine("cross-encoder/ms-marco-MiniLM-L-6-v2", device="cpu", revision="bbb222")

    assert fake_library[0][2] == {"revision": "aaa111"}
    assert fake_library[1][2] == {"device": "cpu", "revision": "bbb222"}
    assert (embedder.revision, reranker.revision) == ("aaa111", "bbb222")


def test_given_only_the_environment_then_scripts_that_build_engines_directly_are_pinned_too(fake_library, monkeypatch):
    from backend.rag_engine import EmbeddingEngine, RerankingEngine

    monkeypatch.setenv("EMBEDDING_MODEL_REVISION", "env111")
    monkeypatch.setenv("RERANKER_MODEL_REVISION", "env222")

    EmbeddingEngine()
    RerankingEngine(device="cpu")

    assert fake_library[0][2] == {"revision": "env111"}
    assert fake_library[1][2] == {"device": "cpu", "revision": "env222"}


def test_given_a_reranker_revision_setting_then_the_local_reranker_loads_that_version(monkeypatch):
    import backend.reranker as reranker_module

    loaded = []
    monkeypatch.setattr(reranker_module, "_load_engine",
                        lambda device="auto", model_name=None, revision=None: loaded.append((model_name, revision)) or object())

    reranker_module.LocalReranker(model_name="m", model_revision="ccc333")._engine_or_load()
    reranker_module.LocalReranker(model_name="m")._engine_or_load()

    assert loaded == [("m", "ccc333"), ("m", None)]


def test_given_the_settings_then_the_application_builds_its_reranker_with_the_revision(monkeypatch):
    from dataclasses import replace

    import app_factory

    reranker = app_factory._build_reranker(replace(Settings(), reranker_model_revision="ddd444"))
    local = getattr(reranker, "local", None) or getattr(reranker, "_local", None) or reranker

    assert local.model_revision == "ddd444"


# --- each answer names its models --------------------------------------------


def test_given_a_completed_chat_then_its_audit_event_names_the_models_and_their_versions(tmp_path, monkeypatch):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from backend.app import app
    from backend.app import runtime as app_module
    from backend.audit import JsonlAuditSink
    from backend.rag_engine import SQLiteVectorStore
    from backend.rate_limit import SlidingWindowRateLimiter

    class _FakeEmbedder:
        def embed_query(self, query):
            return [0.1] * 16

        def embed_chunks(self, chunks):
            return [[0.1] * 16 for _ in chunks]

    sink_path = tmp_path / "audit.jsonl"
    monkeypatch.setattr(app_module, "vector_store",
                        SQLiteVectorStore(db_path=str(tmp_path / "rag.db"), storage_dir=str(tmp_path / "docs")))
    monkeypatch.setattr(app_module, "_audit_sink", JsonlAuditSink(sink_path))
    monkeypatch.setattr(app_module, "_get_embedding_engine", lambda: _FakeEmbedder())
    monkeypatch.setattr(app_module, "_rate_limiter", SlidingWindowRateLimiter(max_requests=1000, window_seconds=60.0))
    monkeypatch.setattr(app_module, "settings", replace(
        app_module.settings, embedding_model_revision="1110a243", reranker_model_revision="233902d2",
        synthesis_model="reference-llm"))

    response = TestClient(app).post("/api/chat", json={"query": "What is the glass deductible?", "engine": "simulated"})

    assert response.status_code == 200
    chats = [event for event in map(json.loads, sink_path.read_text(encoding="utf-8").splitlines()) if event["event"] == "chat"]
    assert len(chats) == 1
    event = chats[0]
    assert (event["embedding_model"], event["embedding_model_revision"]) == (app_module.settings.embedding_model, "1110a243")
    assert (event["reranker_model"], event["reranker_model_revision"]) == (app_module.settings.reranker_model, "233902d2")
    assert event["llm_model"] == "reference-llm"
    assert "query" not in event and "answer" not in event
