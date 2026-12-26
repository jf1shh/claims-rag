"""One deployment, several tenants (TENANTS_FILE).

The two tenants here are as alike as they can be: the same user names, claim ids and filenames.
Only the tenant in the verified identity differs, so anything that forgets it shows up as one
tenant's text in the other's response. The database cases connect as a role that owns the tables
and cannot bypass row-level security, which is how production connects.
"""
import ast
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

import pytest
from fastapi.testclient import TestClient

from backend import api
from backend.claims_source import ClaimsSourceError, ClaimsSourceUnavailable, HttpClaimsSource, validate_claim
from backend.ingestion_worker import INDEXED, MALFORMED, IngestionWorker, TenantIngestionWorker
from backend.queue import InProcessQueue
from backend.s3_events import S3EventIngestBridge
from config import Settings

REPO_ROOT = Path(__file__).resolve().parent.parent
POSTGRES_DSN = os.environ.get("POSTGRES_DSN")
needs_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="POSTGRES_DSN not set; needs a reachable Postgres")

ACME, HARBOR = "acme", "harbor"
CLAIM = "CLM-1"


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def write_tenants(folder, tenants):
    path = folder / "tenants.json"
    path.write_text(tenants if isinstance(tenants, str) else json.dumps({"tenants": tenants}), encoding="utf-8")
    return path


def settings_for(folder, tenants, **env):
    return Settings.from_env({
        "APP_ENV": "test", "TENANT_ID": ACME, "TENANTS_FILE": str(write_tenants(folder, tenants)),
        "VECTOR_STORE": "postgres", "STATE_STORE": "postgres", "POSTGRES_DSN": "postgresql://u@127.0.0.1:1/none",
        "LLM_PROVIDER": "none", "STORED_DOCUMENTS_DIR": str(folder / "docs"), **env,
    })


def test_given_no_tenants_file_then_the_deployment_serves_only_tenant_id():
    settings = Settings.from_env({"TENANT_ID": "solo"})
    assert (settings.multi_tenant, settings.tenant_ids, settings.tenant_concurrency_share) == (False, ("solo",), 1.0)
    assert settings.for_tenant("solo") is settings
    with pytest.raises(ValueError, match="not a tenant"):
        settings.for_tenant("other")


def test_given_a_tenants_file_then_each_tenant_has_its_own_settings_and_only_its_own_files(tmp_path):
    (tmp_path / "claims.json").write_text("{}")
    settings = settings_for(
        tmp_path,
        {ACME: {"legal_holds_file": "acme-holds.json", "claims_source": "file", "claims_file": "claims.json",
                "claim_acls_file": "/etc/acls.json"},
         HARBOR: {"claims_api_url": "https://claims.harbor.test/", "claims_api_token_env": "HARBOR_TOKEN",
                  "answer_guard_allowed_domains": ["Harbor.test"]}},
        CLAIMS_API_TOKEN="shared", HARBOR_TOKEN="harbors-own", ANSWER_GUARD_ALLOWED_DOMAINS="acme.test")
    assert settings.tenant_ids == (ACME, HARBOR) and settings.tenant_id == ACME
    # What a script or the MCP server sees without asking for a tenant is TENANT_ID's.
    assert settings.legal_holds_file == tmp_path / "acme-holds.json"
    assert settings.claims_file == tmp_path / "claims.json" and settings.claim_acls_file == Path("/etc/acls.json")

    harbor = settings.for_tenant(HARBOR)
    assert harbor.tenant_id == HARBOR and harbor.multi_tenant
    assert (harbor.legal_holds_file, harbor.claims_file, harbor.claim_acls_file) == (None, None, None)
    assert (harbor.claims_api_url, harbor.claims_api_token) == ("https://claims.harbor.test", "harbors-own")
    assert harbor.answer_guard_allowed_domains == {"harbor.test"}
    assert harbor.stored_documents_dir != settings.stored_documents_dir
    assert harbor.for_tenant(ACME) == settings
    assert "harbors-own" not in repr(settings.tenants)


def test_given_a_tenant_with_its_own_claims_system_then_it_is_not_sent_the_shared_token(tmp_path):
    settings = settings_for(tmp_path, {ACME: {}, HARBOR: {"claims_api_url": "https://claims.harbor.test"}},
                            CLAIMS_API_URL="https://claims.shared.test", CLAIMS_API_TOKEN="shared")
    assert settings.claims_api_token == "shared"
    assert settings.for_tenant(HARBOR).claims_api_token is None


@pytest.mark.parametrize("tenants, message", [
    ("{", "not valid JSON"),
    ('{"tenants": {"acme": {}, "acme": {"legal_holds_file": "h.json"}}}', "twice"),
    ('{"tenants": {"acme": {}}, "extra": 1}', "one key"),
    ('{"tenants": ["acme"]}', "one key"),
    ({}, "1 to 1000 tenants"),
    ({ACME: {}, "Acme": {}}, "upper and lower case"),
    ({ACME: {}, "a/b": {}}, "must be 1 to 64"),
    ({ACME: {}, "a:b": {}}, "must be 1 to 64"),
    ({ACME: {}, "..": {}}, "must be 1 to 64"),
    ({ACME: {}, "harbor\n": {}}, "must be 1 to 64"),
    ({ACME: {}, "": {}}, "must be 1 to 64"),
    ({ACME: {}, HARBOR: {"legal_hold_file": "h.json"}}, "unknown keys"),
    ({ACME: {}, HARBOR: {"legal_holds_file": ""}}, "non-empty text"),
    ({ACME: {}, HARBOR: []}, "must be an object"),
    ({ACME: {}, HARBOR: {"claims_api_token_env": "NOT_SET"}}, "which is not set"),
    ({ACME: {"claim_acls_file": "a.json"}, HARBOR: {"claim_acls_file": "./a.json"}}, "same file"),
    ({ACME: {"legal_holds_file": "h.json"}, HARBOR: {"legal_holds_file": "./h.json"}}, "same file"),
])
def test_given_a_tenants_file_that_is_not_right_then_it_is_refused(tmp_path, tenants, message):
    with pytest.raises(ValueError, match=message):
        settings_for(tmp_path, tenants)


@pytest.mark.parametrize("name", ["CLAIMS_FILE", "CLAIM_ACLS_FILE", "LEGAL_HOLDS_FILE"])
def test_given_a_deployment_wide_file_of_one_tenants_data_then_it_is_refused(tmp_path, name):
    with pytest.raises(ValueError, match=f"{name} cannot be set together with TENANTS_FILE"):
        settings_for(tmp_path, {ACME: {}, HARBOR: {}}, **{name: "/etc/one.json"})


@pytest.mark.parametrize("env, message", [
    ({"TENANT_ID": "someone-else"}, "must be one of the tenants"),
    ({"VECTOR_STORE": "sqlite"}, "VECTOR_STORE=postgres"),
    ({"STATE_STORE": "local"}, "STATE_STORE=postgres"),
    ({"APP_ENV": "staging"}, "OBJECT_STORAGE_PROVIDER=s3"),
    ({"MAX_TENANT_CONCURRENCY_SHARE": "1.5"}, "at most 1"),
    ({"MAX_TENANT_CONCURRENCY_SHARE": "nan"}, "positive and finite"),
    # Local state stays impossible even with the single-node override.
    ({"VECTOR_STORE": "sqlite", "PRODUCTION_ALLOW_LOCAL_STATE": "true"}, "VECTOR_STORE=postgres"),
])
def test_given_a_configuration_that_cannot_keep_tenants_apart_then_it_is_refused(tmp_path, env, message):
    settings_for(tmp_path, {ACME: {}, HARBOR: {}}).validate_for_environment()
    with pytest.raises(ValueError, match=message):
        settings_for(tmp_path, {ACME: {}, HARBOR: {}}, **env).validate_for_environment()


@pytest.mark.parametrize("share", ["nan", "inf", "-inf", "0", "-0.5", "1.5"])
def test_given_a_concurrency_share_that_is_not_a_part_then_it_is_refused(tmp_path, share):
    with pytest.raises(ValueError, match="MAX_TENANT_CONCURRENCY_SHARE"):
        settings_for(tmp_path, {ACME: {}, HARBOR: {}}, MAX_TENANT_CONCURRENCY_SHARE=share).validate_for_environment()
    # Settings built in code do not pass through the environment parser.
    with pytest.raises(ValueError, match="MAX_TENANT_CONCURRENCY_SHARE"):
        replace(Settings(), max_tenant_concurrency_share=float(share)).validate_for_environment()


def test_given_a_tenants_file_with_one_tenant_then_it_may_use_every_slot(tmp_path):
    assert settings_for(tmp_path, {ACME: {}}).tenant_concurrency_share == 1.0
    assert settings_for(tmp_path, {ACME: {}, HARBOR: {}}).tenant_concurrency_share == 0.75


class _RoleConnection:
    """Answers the role check, then the table check."""

    def __init__(self, unprotected):
        self.rows = [(False,), unprotected]
        self.statements = []

    def execute(self, statement, params=None):
        self.statements.append(statement)
        row = self.rows.pop(0)
        return SimpleNamespace(fetchone=lambda row=row: row)

    def commit(self):
        pass


def test_given_a_tenant_table_that_row_level_security_does_not_cover_then_the_role_is_refused():
    from backend.tenant_pool import RowLevelSecurityBypassed, SharedTenantPool

    SharedTenantPool._require_rls(_RoleConnection(None))
    connection = _RoleConnection(("documents",))
    with pytest.raises(RowLevelSecurityBypassed, match="FORCE ROW LEVEL SECURITY"):
        SharedTenantPool._require_rls(connection)
    assert "relforcerowsecurity" in connection.statements[-1]
    assert "to_regclass" in connection.statements[-1]


def test_given_a_message_for_no_tenant_then_it_still_gets_a_job_span():
    ended = []
    tracing = SimpleNamespace(start_job=lambda name, parent: (name, parent),
                              end_job=lambda span, **result: ended.append((span, result)))
    queue = InProcessQueue()
    worker = TenantIngestionWorker(queue, {ACME: _worker(queue, ACME, _RecordingStore())})
    worker.instrument(tracing=tracing)
    queue.enqueue({"action": "delete", "filename": "a.txt", "tenant_id": "stranger"})
    queue.enqueue({"action": ["delete"], "filename": "a.txt", "tenant_id": "stranger"})

    assert worker.process_message(queue.dequeue()) == MALFORMED
    assert worker.process_message(queue.dequeue()) == MALFORMED
    assert ended == [
        (("ingestion.job", None), {"outcome": MALFORMED, "attributes": {"claimsrag.job.action": "delete"}, "error_type": None}),
        (("ingestion.job", None), {"outcome": MALFORMED, "attributes": {"claimsrag.job.action": "other"}, "error_type": None}),
    ]
    assert worker.stats()["malformed"] == 2 and worker.stats()["processed"] == 2


def test_given_the_app_shuts_down_then_every_tenants_claims_source_is_closed(tmp_path, monkeypatch):
    from app_factory import create_app

    monkeypatch.setattr("backend.tenant_pool.SharedTenantPool.check_role", lambda self: None)
    monkeypatch.setattr("backend.embedding_model_check.check_at_startup", lambda *_: None)
    closed = []
    monkeypatch.setattr("backend.claims_source.build_claims_source", lambda settings: SimpleNamespace(
        close=lambda: closed.append(settings.tenant_id)))
    monkeypatch.setattr("backend.pg_state.PostgresJobStore.sweep_terminal", lambda *_: 0)
    app = create_app(settings_for(tmp_path, {ACME: {}, HARBOR: {}}))

    with TestClient(app):
        assert closed == []
    assert sorted(closed) == [ACME, HARBOR]


@needs_postgres
def test_given_a_table_owner_without_forced_row_level_security_then_the_role_is_refused(app_dsn):
    import psycopg

    from backend.tenant_pool import RowLevelSecurityBypassed, SharedTenantPool

    def alter(clause):
        with psycopg.connect(app_dsn, autocommit=True) as conn:
            conn.execute(f"ALTER TABLE documents {clause} ROW LEVEL SECURITY")

    alter("NO FORCE")
    try:
        with pytest.raises(RowLevelSecurityBypassed):
            SharedTenantPool(app_dsn).check_role()
    finally:
        alter("FORCE")
    SharedTenantPool(app_dsn).check_role()


def test_given_one_tenant_misconfigured_then_the_error_names_it(tmp_path):
    settings = settings_for(tmp_path, {ACME: {}, HARBOR: {"claims_source": "file"}})
    with pytest.raises(ValueError, match="tenant 'harbor': CLAIMS_FILE is required"):
        settings.validate_for_environment()


# --------------------------------------------------------------------------- #
# Parts that need no database
# --------------------------------------------------------------------------- #


def test_given_the_route_code_then_nothing_of_a_tenant_is_read_from_the_runtime():
    """`runtime.vector_store` in a handler would be TENANT_ID's store whoever is asking. Only the
    readiness probe, which reads no rows, may do that."""
    tree = ast.parse(Path(api.__file__).read_text(encoding="utf-8"))
    allowed = {id(node) for function in ast.walk(tree) if getattr(function, "name", None) == "health_ready"
               for node in ast.walk(function)}
    direct = [node.lineno for node in ast.walk(tree)
              if isinstance(node, ast.Attribute) and node.attr in api.TENANT_ATTRIBUTES
              and isinstance(node.value, ast.Name) and node.value.id == "runtime" and id(node) not in allowed]
    direct += [node.lineno for node in ast.walk(tree)
               if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "getattr"
               and getattr(node.args[0], "id", None) == "runtime"
               and getattr(node.args[1], "value", None) in api.TENANT_ATTRIBUTES]
    assert direct == [], f"backend/api.py lines {direct}: use scope_of(principal)"


def test_given_a_tenant_scope_then_every_attribute_of_it_is_declared_as_a_tenants(tmp_path):
    from app_factory import create_app

    app = create_app(settings_for(tmp_path, {ACME: {}, HARBOR: {}}))
    scope = app.state.runtime.tenant_scopes[HARBOR]
    assert set(vars(scope)) == api.TENANT_ATTRIBUTES | {"settings"}
    for name in api.TENANT_ATTRIBUTES:
        mine, theirs = getattr(app.state.runtime, name), getattr(scope, name)
        if name != "claims_source":  # the synthetic demo claims are one stateless object
            assert mine is not theirs, name


def _claim(**fields):
    return {"id": CLAIM, "status": "Open", "insured": "A", "vehicle": "V", "facility": "F", "totalEst": "$1",
            "plan": "P", "deductible": "$1", "estimate": [], **fields}


def test_given_a_claims_system_that_ignores_the_tenant_header_then_its_records_are_not_used():
    validate_claim(_claim(), tenant_id=HARBOR)  # one tenant per deployment: the field stays optional
    validate_claim(_claim(tenant_id=HARBOR), tenant_id=HARBOR, require_tenant=True)
    with pytest.raises(ClaimsSourceError, match="names no tenant_id"):
        validate_claim(_claim(), tenant_id=HARBOR, require_tenant=True)
    with pytest.raises(ClaimsSourceError, match="different tenant"):
        validate_claim(_claim(tenant_id=ACME), tenant_id=HARBOR, require_tenant=True)

    class Response:
        status_code = 200

        def __init__(self, body):
            self._body = body

        def iter_content(self, _size):
            return [json.dumps(self._body).encode()]

        def close(self):
            pass

    class Session:
        def get(self, url, **_):
            return Response({"claims": [_claim()]} if url.endswith("/claims") else {"claim": _claim()})

    source = HttpClaimsSource("https://c.test", tenant_id=HARBOR, session=Session(), require_tenant=True)
    with pytest.raises(ClaimsSourceUnavailable):
        source.get(CLAIM)
    with pytest.raises(ClaimsSourceUnavailable):
        source.list_claims()


def test_given_several_tenants_then_an_s3_event_is_queued_for_the_tenant_of_its_prefix():
    queue = InProcessQueue()
    bridge = S3EventIngestBridge(queue, "bucket", (ACME, HARBOR))

    def record(key):
        return {"eventName": "ObjectCreated:Put", "s3": {"bucket": {"name": "bucket"}, "object": {"key": key}}}

    keys = ["harbor/inbound/global/a.txt", "acme/inbound/CLM-1/a.txt", "stranger/inbound/global/a.txt"]
    assert bridge.handle_event([record(key) for key in keys]) == 2
    assert [(m["tenant_id"], m["claim_id"]) for m in (queue.dequeue().payload, queue.dequeue().payload)] == \
        [(HARBOR, None), (ACME, CLAIM)]
    with pytest.raises(ValueError):
        S3EventIngestBridge(queue, "bucket", ())


class _RecordingStore:
    def __init__(self):
        self.deleted = []

    def delete_document(self, filename, claim_id=None):
        self.deleted.append(filename)
        return True


def _worker(queue, tenant_id, store):
    return IngestionWorker(queue, store, blob_store=object(), embedding_engine_factory=object, tenant_id=tenant_id)


@pytest.mark.parametrize("tenant", ["stranger", None, "", 7, ["acme"], "ACME"])
def test_given_a_message_for_no_tenant_of_this_deployment_then_no_store_is_touched(tenant):
    queue, stores = InProcessQueue(), {ACME: _RecordingStore(), HARBOR: _RecordingStore()}
    worker = TenantIngestionWorker(queue, {name: _worker(queue, name, store) for name, store in stores.items()})
    message = {"action": "delete", "filename": "a.txt"}
    queue.enqueue(message if tenant is None else {**message, "tenant_id": tenant})
    assert worker.run_once() == 1
    assert [store.deleted for store in stores.values()] == [[], []]
    assert worker.stats()["malformed"] == 1 and worker.stats()["processed"] == 1

    queue.enqueue({**message, "tenant_id": HARBOR})
    worker.run_once()
    assert (stores[ACME].deleted, stores[HARBOR].deleted) == ([], ["a.txt"])
    assert worker.stats()["deleted"] == 1 and worker.stats()["processed"] == 2


def test_given_a_single_tenant_worker_on_a_shared_queue_then_anothers_message_is_not_carried_out():
    queue, store = InProcessQueue(), _RecordingStore()
    worker = _worker(queue, ACME, store)
    queue.enqueue({"action": "delete", "filename": "a.txt", "tenant_id": HARBOR})
    assert worker.process_message(queue.dequeue()) == MALFORMED
    assert store.deleted == []


# --------------------------------------------------------------------------- #
# The application, against Postgres
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def app_dsn():
    """A database of its own, owned by a login role that row-level security applies to."""
    import psycopg
    from alembic import command
    from alembic.config import Config
    from psycopg import sql

    suffix = uuid.uuid4().hex[:8]
    name, role, password = f"tenants_{suffix}", f"tenants_app_{suffix}", secrets.token_hex(12)
    parts = urlsplit(POSTGRES_DSN)

    def admin(statement, database=None):
        dsn = POSTGRES_DSN if database is None else urlunsplit(parts._replace(path=f"/{database}"))
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(statement)

    admin(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))
    admin(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(name), sql.Identifier(role)))
    admin("CREATE EXTENSION IF NOT EXISTS vector", name)
    host = parts.netloc.rpartition("@")[2]
    dsn = urlunsplit(parts._replace(netloc=f"{role}:{password}@{host}", path=f"/{name}"))
    os.environ["POSTGRES_DSN"] = dsn
    try:
        cfg = Config(str(REPO_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
        command.upgrade(cfg, "head")
        yield dsn
    finally:
        os.environ["POSTGRES_DSN"] = POSTGRES_DSN
        admin(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
        admin(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


class Embedder:
    model_id = "all-MiniLM-L6-v2"

    def embed_query(self, text):
        import hashlib

        import numpy as np

        vector = np.frombuffer(hashlib.sha256(text.encode()).digest() * 12, dtype=np.uint8).astype("float32")
        return vector / np.linalg.norm(vector)

    def embed_chunks(self, chunks):
        return [self.embed_query(text) for text in chunks]


@pytest.fixture
def deployment(app_dsn, tmp_path, monkeypatch):
    """Starts one app that serves two new tenants; gives a client and each one's headers."""
    from app_factory import create_app

    monkeypatch.setattr("backend.api.EmbeddingEngine", lambda **_: Embedder())
    monkeypatch.setattr("backend.reranker.LocalReranker.rerank", lambda self, query, documents: [0.0] * len(documents),
                        raising=False)
    running = []

    def start(tenants=None, **env):
        suffix = uuid.uuid4().hex[:8]
        acme, harbor = f"{ACME}-{suffix}", f"{HARBOR}-{suffix}"
        entries = {acme: {}, harbor: {}}
        for short, entry in (tenants or {}).items():
            entries[acme if short == ACME else harbor] = entry
        keys = {}
        for tenant in (acme, harbor, "stranger"):
            for role in ("admin", "adjuster"):  # the same subject in every tenant
                keys[f"{tenant}-{role}"] = {"subject": f"sam-{role}", "tenant_id": tenant, "roles": [role]}
        (tmp_path / "accounts.json").write_text(json.dumps(keys))
        settings = settings_for(tmp_path, entries, **{
            "TENANT_ID": acme, "POSTGRES_DSN": app_dsn, "AUTH_PROVIDERS": "service-accounts",
            "SERVICE_ACCOUNTS_FILE": str(tmp_path / "accounts.json"), "CLAIMS_SOURCE": "none",
            "METRICS_ENABLED": "true", "RATE_LIMIT_MAX_REQUESTS": "1000", "WORKER_POLL_INTERVAL_SECONDS": "3600",
            **env})
        app = create_app(settings)
        app.state.runtime._reranker = None
        client = TestClient(app)
        client.__enter__()
        running.append(client)
        return SimpleNamespace(
            app=app, runtime=app.state.runtime, client=client, settings=settings, acme=acme, harbor=harbor,
            headers=lambda tenant, role="admin": {"X-API-Key": f"{tenant}-{role}"})

    yield start
    for client in running:
        client.__exit__(None, None, None)


def upload(world, tenant, text, filename="guide.txt", claim_id=None):
    files = {"file": (filename, text.encode(), "text/plain")}
    if claim_id is None:
        return world.client.post("/api/upload", headers=world.headers(tenant), files=files)
    return world.client.post("/api/upload-claim-file", headers=world.headers(tenant), files=files,
                             data={"claim_id": claim_id})


QUESTION = "What is the glass deductible for windshield repair?"
ACME_TEXT = "Glass deductible for windshield repair: acmesecret pays 100 dollars."
HARBOR_TEXT = "Glass deductible for windshield repair: harborsecret pays 900 dollars."


def _read_everything(world, tenant, job_id):
    """Every way the API can show a tenant its data, as (route, response)."""
    client, headers = world.client, world.headers(tenant)
    chat = {"query": QUESTION, "engine": "simulated"}
    search = {"query": QUESTION, "mode": "hybrid", "claim_id": CLAIM}
    return [
        ("/api/auth/me", client.get("/api/auth/me", headers=headers)),
        ("/api/status", client.get("/api/status", headers=headers)),
        ("/api/documents", client.get("/api/documents", headers=headers)),
        ("/api/claims", client.get("/api/claims", headers=headers)),
        ("/api/documents/claim/{claim_id}", client.get(f"/api/documents/claim/{CLAIM}", headers=headers)),
        ("/api/documents/content/{filename}", client.get("/api/documents/content/guide.txt", headers=headers)),
        ("/api/documents/content/{filename}",
         client.get("/api/documents/content/note.txt", params={"claim_id": CLAIM}, headers=headers)),
        ("/api/documents/download/{filename}", client.get("/api/documents/download/guide.txt", headers=headers)),
        ("/api/jobs/{job_id}", client.get(f"/api/jobs/{job_id}", headers=headers)),
        ("/api/chat", client.post("/api/chat", json=chat, headers=headers)),
        ("/api/chat", client.post("/api/chat", json={**chat, "claim_id": CLAIM}, headers=headers)),
        ("/api/chat/stream", client.post("/api/chat/stream", json=chat, headers=headers)),
        ("/api/eval/search", client.post("/api/eval/search", json=search, headers=headers)),
        ("/api/eval/search", client.post("/api/eval/search", json={**search, "mode": "naive"}, headers=headers)),
    ]


_CHANGES = {"/api/upload", "/api/upload-claim-file", "/api/delete", "/api/documents/currency", "/api/claims/{claim_id}"}


@needs_postgres
@pytest.mark.parametrize("mode", ["exact", "hnsw"])
def test_given_two_tenants_with_the_same_names_then_each_route_shows_a_caller_only_their_own(deployment, mode):
    world = deployment(POSTGRES_VECTOR_SEARCH_MODE=mode)
    jobs = {}
    for tenant, text in ((world.acme, ACME_TEXT), (world.harbor, HARBOR_TEXT)):
        response = upload(world, tenant, text)
        assert response.status_code == 200, response.text
        jobs[tenant] = response.json()["job_id"]
        assert upload(world, tenant, text, "note.txt", CLAIM).status_code == 200

    covered = set(_CHANGES)
    for tenant, own, foreign in ((world.acme, "acmesecret", "harborsecret"), (world.harbor, "harborsecret", "acmesecret")):
        for route, response in _read_everything(world, tenant, jobs[tenant]):
            covered.add(route)
            assert response.status_code == 200, (route, response.text)
            assert foreign not in response.text, route
            if route not in {"/api/auth/me", "/api/status", "/api/claims", "/api/jobs/{job_id}", "/api/documents",
                             "/api/documents/claim/{claim_id}"}:
                assert own in response.text, route
        me = world.client.get("/api/auth/me", headers=world.headers(tenant)).json()
        assert (me["tenant_id"], me["subject"]) == (tenant, "sam-admin")
        # One each: the list and the count cover global documents, and both tenants have a guide.txt.
        listed = world.client.get("/api/documents", headers=world.headers(tenant)).json()
        assert [row["filename"] for row in listed] == ["guide.txt"]
        assert world.client.get("/api/status", headers=world.headers(tenant)).json()["database"]["document_count"] == 1

    # A job id is not a way into another tenant either.
    assert world.client.get(f"/api/jobs/{jobs[world.acme]}", headers=world.headers(world.harbor)).status_code == 404
    # A new route has to be added to this test.
    assert covered == {route.path for route in world.app.routes if route.path.startswith("/api/")}


@needs_postgres
def test_given_changes_in_one_tenant_then_the_other_keeps_its_documents(deployment):
    world = deployment()
    for tenant, text in ((world.acme, ACME_TEXT), (world.harbor, HARBOR_TEXT)):
        assert upload(world, tenant, text).status_code == 200
        assert upload(world, tenant, text, "note.txt", CLAIM).status_code == 200
    harbor, acme = world.headers(world.harbor), world.headers(world.acme)

    def acme_is_intact():
        assert "acmesecret" in world.client.get("/api/documents/content/guide.txt", headers=acme).text
        rows = (world.client.get("/api/documents", headers=acme).json()
                + world.client.get(f"/api/documents/claim/{CLAIM}", headers=acme).json())
        assert {row["filename"]: row["currency"] for row in rows} == {"guide.txt": "current", "note.txt": "current"}
        assert world.client.get("/api/documents/download/guide.txt", headers=acme).text == ACME_TEXT

    retire = {"filename": "guide.txt", "effective_to": "2020-01-01"}
    assert world.client.post("/api/documents/currency", json=retire, headers=harbor).json()["currency"] == "retired"
    acme_is_intact()
    assert upload(world, world.harbor, "Replaced by harbor.").status_code == 200
    acme_is_intact()
    assert world.client.post("/api/delete", json={"filename": "guide.txt"}, headers=harbor).status_code == 200
    acme_is_intact()
    purged = world.client.delete(f"/api/claims/{CLAIM}", headers=harbor)
    assert purged.status_code == 200 and purged.json()["documents_deleted"] == 1
    acme_is_intact()
    assert world.client.get("/api/documents", headers=harbor).json() == []
    assert world.client.post("/api/delete", json={"filename": "guide.txt"}, headers=harbor).status_code == 404


@needs_postgres
def test_given_a_caller_who_names_another_tenant_then_nothing_but_the_identity_counts(deployment):
    world = deployment()
    assert upload(world, world.acme, ACME_TEXT).status_code == 200
    headers = {**world.headers(world.harbor), "X-Tenant-ID": world.acme, "X-Forwarded-Tenant": world.acme,
               "Cookie": f"tenant_id={world.acme}"}
    params = {"tenant_id": world.acme, "tenant": world.acme}
    assert world.client.get("/api/auth/me", headers=headers, params=params).json()["tenant_id"] == world.harbor
    assert world.client.get("/api/documents", headers=headers, params=params).json() == []
    body = {"query": QUESTION, "engine": "simulated", "tenant_id": world.acme}
    answer = world.client.post("/api/chat", json=body, headers=headers, params=params)
    assert answer.status_code == 200 and "acmesecret" not in answer.text

    stranger = world.headers("stranger")
    for method, path in (("GET", "/api/auth/me"), ("GET", "/api/documents"), ("POST", "/api/chat")):
        response = world.client.request(method, path, headers=stranger, json=body if method == "POST" else None)
        assert (response.status_code, response.json()["detail"]) == (403, "Tenant access denied.")


@needs_postgres
def test_given_one_tenants_legal_hold_then_it_binds_that_tenant_only(deployment, tmp_path):
    (tmp_path / "holds.json").write_text(json.dumps({"holds": [{"claim_id": CLAIM}]}))
    world = deployment({ACME: {"legal_holds_file": "holds.json"}})
    for tenant in (world.acme, world.harbor):
        response = upload(world, tenant, "A note.", "note.txt", CLAIM)
        assert response.status_code == 200
    delete = {"filename": "note.txt", "claim_id": CLAIM}
    response = world.client.post("/api/delete", json=delete, headers=world.headers(world.acme))
    assert response.status_code == 409
    response = world.client.delete(f"/api/claims/{CLAIM}", headers=world.headers(world.acme))
    assert response.status_code == 409
    with pytest.raises(ValueError, match="legal hold"):
        world.runtime.vector_store.delete_document("note.txt", CLAIM)
    response = world.client.post("/api/delete", json=delete, headers=world.headers(world.harbor))
    assert response.status_code == 200


@needs_postgres
def test_given_one_tenants_claim_assignments_then_they_open_no_claim_in_another(deployment, tmp_path):
    # The same subject and claim id in both tenants, assigned in one.
    (tmp_path / "acls.json").write_text(json.dumps({CLAIM: ["sam-adjuster"]}))
    (tmp_path / "none.json").write_text("{}")
    world = deployment({ACME: {"claim_acls_file": "acls.json"}, HARBOR: {"claim_acls_file": "none.json"}})
    path = f"/api/documents/claim/{CLAIM}"
    assert world.client.get(path, headers=world.headers(world.acme, "adjuster")).status_code == 200
    assert world.client.get(path, headers=world.headers(world.harbor, "adjuster")).status_code == 403


@needs_postgres
def test_given_actions_in_two_tenants_then_each_has_its_own_verifiable_audit_log(deployment):
    world = deployment()
    for _ in range(2):
        for tenant in (world.acme, world.harbor):
            upload(world, tenant, f"Text of {tenant}.")
    upload(world, world.harbor, "One more.", "only-harbor.txt")
    sinks = {world.acme: world.runtime._audit_sink, world.harbor: world.runtime.tenant_scopes[world.harbor]._audit_sink}
    for tenant, expected in ((world.acme, 2), (world.harbor, 3)):
        events = sinks[tenant].read_events()
        assert len(events) == expected and {event["tenant_id"] for event in events} == {tenant}
        assert sinks[tenant].verify_chain() == {**sinks[tenant].verify_chain(), "ok": True, "events": expected}
    assert "only-harbor" not in json.dumps(sinks[world.acme].read_events())
    with pytest.raises(ValueError, match="tenant does not match"):
        sinks[world.acme].record({"event": "x", "request_id": "r", "tenant_id": world.harbor})


@needs_postgres
def test_given_one_tenant_at_its_rate_limit_then_the_same_user_name_elsewhere_is_not_limited(deployment):
    world = deployment(RATE_LIMIT_MAX_REQUESTS="2")
    search = {"query": "anything", "mode": "naive"}

    def ask(tenant):
        return world.client.post("/api/eval/search", json=search, headers=world.headers(tenant)).status_code

    assert [ask(world.acme) for _ in range(3)] == [200, 200, 429]
    assert [ask(world.harbor) for _ in range(3)] == [200, 200, 429]


@needs_postgres
def test_given_a_busy_tenant_then_it_leaves_slots_for_the_others(deployment, monkeypatch):
    world = deployment(MAX_CONCURRENT_CHAT="4", MAX_CONCURRENT_PER_PRINCIPAL="4")  # share 0.75: three each
    entered, leave = threading.Semaphore(0), threading.Event()

    def slow(**_):
        entered.release()
        assert leave.wait(20)
        return {"answer": "ok", "sources": [], "claim_dossier": None, "engine": "simulated", "pipeline_logs": []}

    for scope in (world.runtime, world.runtime.tenant_scopes[world.harbor]):
        monkeypatch.setattr(scope.agentic_router, "run_query", slow)

    def ask(tenant):
        return world.client.post("/api/chat", json={"query": "q", "engine": "simulated"},
                                 headers=world.headers(tenant)).status_code

    with ThreadPoolExecutor(4) as threads:
        try:
            busy = [threads.submit(ask, world.acme) for _ in range(3)]
            for _ in busy:
                assert entered.acquire(timeout=20)
            assert ask(world.acme) == 503  # its share is used up, although one slot is free
            other = threads.submit(ask, world.harbor)
            assert entered.acquire(timeout=20)
        finally:
            leave.set()
        assert [task.result() for task in (*busy, other)] == [200] * 4
    assert ask(world.acme) == 200  # every slot came back
    body = world.client.get("/metrics").text
    assert re.search(r'claimsrag_request_rejections_total\{reason="tenant_concurrency"\} 1\.0', body)


@needs_postgres
def test_given_queued_uploads_and_deletes_then_the_worker_files_each_under_its_own_tenant(deployment):
    world = deployment(INGESTION_MODE="async")
    worker = world.runtime._ingestion_worker
    assert isinstance(worker, TenantIngestionWorker)
    jobs = {}
    for tenant, text in ((world.acme, ACME_TEXT), (world.harbor, HARBOR_TEXT)):
        response = upload(world, tenant, text)
        assert response.status_code == 202, response.text
        jobs[tenant] = response.json()["job_id"]
    assert worker.run_once() == 2
    for tenant, own in ((world.acme, "acmesecret"), (world.harbor, "harborsecret")):
        assert world.client.get(f"/api/jobs/{jobs[tenant]}", headers=world.headers(tenant)).json()["status"] == INDEXED
        assert own in world.client.get("/api/documents/content/guide.txt", headers=world.headers(tenant)).text

    deleted = world.client.post("/api/delete", json={"filename": "guide.txt"}, headers=world.headers(world.harbor))
    assert deleted.status_code == 202 and worker.run_once() == 1
    assert world.client.get("/api/documents", headers=world.headers(world.harbor)).json() == []
    assert "acmesecret" in world.client.get("/api/documents/content/guide.txt", headers=world.headers(world.acme)).text


@needs_postgres
def test_given_both_tenants_at_once_on_two_connections_then_no_answer_is_ever_mixed(deployment):
    world = deployment(POSTGRES_POOL_MAX_SIZE="2", STATE_POOL_MAX_SIZE="2", MAX_CONCURRENT_PER_PRINCIPAL="50",
                       MAX_CONCURRENT_CHAT="50", MAX_CONCURRENT_UPLOADS="50")
    upload(world, world.acme, ACME_TEXT)
    upload(world, world.harbor, HARBOR_TEXT)

    def one(index):
        tenant, own, foreign = ((world.acme, "acmesecret", "harborsecret"), (world.harbor, "harborsecret", "acmesecret"))[index % 2]
        headers = world.headers(tenant)
        if index % 6 < 2:  # writes of the same filename, interleaved with the reads
            return upload(world, tenant, f"{own} revision {index}", "busy.txt").status_code == 200
        search = {"query": QUESTION, "mode": "hybrid"}
        response = (world.client.post("/api/eval/search", json=search, headers=headers) if index % 6 < 4
                    else world.client.get("/api/documents/content/guide.txt", headers=headers))
        return response.status_code == 200 and own in response.text and foreign not in response.text

    with ThreadPoolExecutor(12) as threads:
        results = list(threads.map(one, range(180)))
    assert all(results), [index for index, ok in enumerate(results) if not ok]
    for scope in (world.runtime, world.runtime.tenant_scopes[world.harbor]):
        assert scope._audit_sink.verify_chain()["ok"]


@needs_postgres
def test_given_several_tenants_then_metrics_add_them_up_and_name_none(deployment):
    world = deployment(POSTGRES_VECTOR_SEARCH_MODE="hnsw", INGESTION_MODE="async")
    for tenant in (world.acme, world.harbor):
        upload(world, tenant, "Some text.")
    world.runtime._ingestion_worker.run_once()
    world.runtime._rate_limiter.fallback_checks = 2
    world.runtime.tenant_scopes[world.harbor]._rate_limiter.fallback_checks = 3
    world.runtime.vector_store.hnsw_exact_fallbacks = 4
    world.runtime.tenant_scopes[world.harbor].vector_store.hnsw_exact_fallbacks = 5
    body = world.client.get("/metrics").text
    assert world.acme not in body and world.harbor not in body and "sam-admin" not in body
    for line in ("claimsrag_ingestion_worker_indexed 2.0", "claimsrag_rate_limit_fallback_checks 5.0",
                 "claimsrag_postgres_hnsw_exact_fallbacks 9.0"):
        assert line in body
    assert re.search(r"claimsrag_postgres_vector_store_pool_size [1-9]", body)
    assert re.search(r"claimsrag_postgres_state_pool_size [1-9]", body)


# --------------------------------------------------------------------------- #
# The shared connection pool
# --------------------------------------------------------------------------- #


@pytest.fixture
def pool(app_dsn):
    from backend.tenant_pool import SharedTenantPool

    shared = SharedTenantPool(app_dsn, vectors=True, max_size=1)  # one connection: every checkout reuses it
    yield shared
    shared.close()


def _documents(conn):
    # No tenant filter on purpose: only row-level security stands between the tenants here.
    return {row[0] for row in conn.execute("SELECT tenant_id FROM documents").fetchall()}


@needs_postgres
def test_given_one_connection_reused_by_two_tenants_then_row_level_security_follows_the_checkout(pool):
    first, second = f"p1-{uuid.uuid4().hex[:8]}", f"p2-{uuid.uuid4().hex[:8]}"
    for tenant in (first, second):
        with pool.connection(tenant) as conn:
            conn.execute("INSERT INTO documents (tenant_id, filename, file_type, file_size, uploaded_at) "
                         "VALUES (%s, 'a.txt', 'txt', 1, now())", (tenant,))
    for tenant in (first, second, first):
        with pool.connection(tenant) as conn:
            assert _documents(conn) == {tenant}
            conn.rollback()  # the binding outlives a rollback and a commit inside the checkout
            assert _documents(conn) == {tenant}
            conn.commit()
            assert _documents(conn) == {tenant}

    def fail_transaction():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"), pool.connection(first) as conn:
        conn.execute("DELETE FROM documents")
        fail_transaction()
    with pool._get_pool().connection() as unbound:  # nobody should do this; it must see nothing
        assert unbound.execute("SELECT current_setting('app.tenant_id')").fetchone() == ("",)
        assert _documents(unbound) == set()
    with pool.connection(first) as conn:
        assert _documents(conn) == {first}
    with pytest.raises(ValueError), pool.connection(""):
        pass


@needs_postgres
def test_given_a_binding_that_fails_then_the_caller_gets_no_connection(pool, monkeypatch):
    monkeypatch.setattr(pool, "_bind", lambda *_: (_ for _ in ()).throw(RuntimeError("no binding")))
    with pytest.raises(RuntimeError, match="no binding"), pool.connection(ACME):
        pytest.fail("an unbound connection was handed out")


@needs_postgres
def test_given_a_role_that_bypasses_row_level_security_then_several_tenants_are_not_served(tmp_path, app_dsn):
    from app_factory import create_app
    from backend.tenant_pool import RowLevelSecurityBypassed, SharedTenantPool

    superuser = SharedTenantPool(POSTGRES_DSN, timeout_seconds=1)
    with pytest.raises(RowLevelSecurityBypassed):
        superuser.check_role()
    from psycopg_pool import PoolTimeout

    with pytest.raises(PoolTimeout), superuser.connection(ACME):
        pytest.fail("a connection that skips row-level security was handed out")
    superuser.close()
    SharedTenantPool(app_dsn).check_role()

    env = {"APP_ENV": "staging", "OBJECT_STORAGE_PROVIDER": "s3", "OBJECT_STORAGE_BUCKET": "b",
           "POSTGRES_DSN": POSTGRES_DSN, "SIMULATION_MODE": "false"}
    app = create_app(settings_for(tmp_path, {ACME: {}, HARBOR: {}}, **env))
    with pytest.raises(RowLevelSecurityBypassed), TestClient(app):
        pytest.fail("the application started")


# --------------------------------------------------------------------------- #
# Command-line scripts
# --------------------------------------------------------------------------- #


@needs_postgres
def test_given_for_each_tenant_then_a_script_runs_once_per_tenant_and_a_failure_is_reported(deployment, tmp_path, app_dsn):
    world = deployment()
    upload(world, world.acme, "One.")
    upload(world, world.harbor, "One.")
    upload(world, world.harbor, "Two.", "two.txt")
    env = {**os.environ, "APP_ENV": "test", "TENANTS_FILE": str(tmp_path / "tenants.json"), "TENANT_ID": world.acme,
           "VECTOR_STORE": "postgres", "STATE_STORE": "postgres", "POSTGRES_DSN": app_dsn}

    def run(*arguments):
        return subprocess.run([sys.executable, "scripts/for_each_tenant.py", *arguments], cwd=REPO_ROOT, env=env,
                              capture_output=True, text=True, timeout=120)

    done = run("verify_audit_chain.py")
    assert done.returncode == 0, done.stderr
    results = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    assert [(r["tenant_id"], r["events"], r["ok"]) for r in results] == [(world.acme, 1, True), (world.harbor, 2, True)]

    failed = run("verify_audit_chain.py", "--expect-events", "2", "--expect-head", "0" * 64)
    assert failed.returncode == 1 and failed.stdout.count('"ok": false') == 2  # the second still ran
    refused = run("purge_claim.py", "--claim-id", CLAIM, "--yes")
    assert refused.returncode == 2 and "purge_claim.py is not" in refused.stderr
