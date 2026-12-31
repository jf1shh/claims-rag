"""The simulated production stack (deploy/stack) can only run where Docker can,
which is CI. These tests keep its files consistent with the application
without Docker: the Compose environment must pass production validation, the
Keycloak realm must issue the claims the API reads, and the model stub must
answer the requests the pipeline makes."""
import importlib.util
import json
from pathlib import Path

import pytest
import yaml

from backend.tenant_context import VALID_ROLES
from config import Settings

STACK = Path(__file__).parents[1] / "deploy" / "stack"


@pytest.fixture(scope="module")
def compose():
    return yaml.safe_load((STACK / "docker-compose.yml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def app_environment(compose):
    return {key: str(value) for key, value in compose["x-app-environment"].items()}


@pytest.fixture(scope="module")
def realm():
    return json.loads((STACK / "keycloak" / "claimsrag-realm.json").read_text(encoding="utf-8"))


def _load(name):
    spec = importlib.util.spec_from_file_location(f"stack_{name}", STACK / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_given_the_stack_environment_then_it_is_a_valid_production_configuration(app_environment):
    settings = Settings.from_env(app_environment)
    settings.validate_for_environment()

    assert settings.app_env == "production"
    assert settings.production_allow_local_state is False  # no single-node override
    assert (settings.vector_store, settings.state_store) == ("postgres", "postgres")
    assert (settings.object_storage_provider, settings.queue_provider) == ("s3", "sqs")
    assert settings.s3_sse_kms_key_id
    assert settings.auth_providers == ("oidc",)
    assert settings.simulation_mode is False
    # Claim records and assignments come from the claims system, not the built-in demo claims.
    assert (settings.resolved_claims_source, settings.claim_acl_source) == ("http", "claims-source")


def test_given_the_stack_then_both_replicas_and_the_test_share_that_environment(compose, app_environment):
    services = compose["services"]
    assert services["init"]["environment"] == compose["x-app-environment"]
    for name in ("app", "app2"):
        # The replicas add only the tenants file, which they also mount.
        assert services[name]["environment"] == {**compose["x-app-environment"],
                                                 "TENANTS_FILE": "/stack/tenants.json"}, name
        assert "./tenants.json:/stack/tenants.json:ro" in services[name]["volumes"], name
    e2e = services["e2e"]["environment"]
    for key in ("OBJECT_STORAGE_BUCKET", "S3_SSE_KMS_KEY_ID", "SQS_QUEUE_URL", "SQS_DLQ_URL", "S3_ENDPOINT_URL",
                "TENANT_ID", "METRICS_TOKEN", "LLM_BASE_URL", "OIDC_CLIENT_ID", "CLAIMS_API_URL",
                "CLAIMS_API_TOKEN"):
        assert str(e2e[key]) == app_environment[key], key
    assert e2e["OIDC_TOKEN_URL"].startswith(app_environment["OIDC_ISSUER"])
    assert services["e2e"]["profiles"] == ["test"]  # `up` must not start the test
    assert not any("ports" in service for service in services.values())  # nothing is published


def test_given_the_stack_then_the_replicas_serve_two_tenants_the_test_can_sign_in_to(compose, app_environment, realm):
    settings = Settings.from_env({**app_environment, "TENANTS_FILE": str(STACK / "tenants.json")})
    settings.validate_for_environment()
    e2e = compose["services"]["e2e"]["environment"]
    second = e2e["SECOND_TENANT_ID"]
    assert settings.tenant_ids == (app_environment["TENANT_ID"], second)
    assert compose["services"]["claims"]["environment"]["CLAIMS_STUB_SECOND_TENANT"] == second
    # The hold the test checks is the first tenant's alone.
    assert settings.legal_holds_file == STACK / "legal_holds.json"
    assert settings.for_tenant(second).legal_holds_file is None

    issued = {client["clientId"]: config["claim.value"] for client in realm["clients"]
              for config in (mapper["config"] for mapper in client["protocolMappers"]) if "claim.value" in config}
    assert issued[e2e["OIDC_SECOND_TENANT_CLIENT_ID"]] == second
    assert issued[e2e["OIDC_OTHER_TENANT_CLIENT_ID"]] not in settings.tenant_ids  # still refused


def test_given_the_database_init_then_the_app_role_cannot_bypass_row_level_security(app_environment):
    sql = (STACK / "init_db.sql").read_text(encoding="utf-8")
    role = app_environment["POSTGRES_DSN"].split("//", 1)[1].split(":", 1)[0]
    assert f"CREATE ROLE {role} " in sql
    assert "NOSUPERUSER NOBYPASSRLS" in sql
    assert role != "postgres"


def test_given_the_keycloak_realm_then_tokens_carry_the_claims_the_api_reads(realm, app_environment):
    settings = Settings.from_env(app_environment)
    clients = {client["clientId"]: client for client in realm["clients"]}
    api = clients[settings.oidc_client_id]
    mappers = {mapper["protocolMapper"]: mapper["config"] for mapper in api["protocolMappers"]}

    assert f"/realms/{realm['realm']}" in settings.oidc_issuer
    assert mappers["oidc-audience-mapper"]["included.client.audience"] == settings.oidc_client_id
    assert mappers["oidc-usermodel-realm-role-mapper"]["claim.name"] == settings.oidc_roles_claim
    assert mappers["oidc-usermodel-realm-role-mapper"]["multivalued"] == "true"
    assert mappers["oidc-hardcoded-claim-mapper"]["claim.name"] == settings.oidc_tenant_claim
    assert mappers["oidc-hardcoded-claim-mapper"]["claim.value"] == settings.tenant_id
    for config in mappers.values():
        assert config["access.token.claim"] == "true"


def test_given_the_keycloak_realm_then_the_other_tenant_client_differs_only_by_tenant(realm, app_environment, compose):
    settings = Settings.from_env(app_environment)
    other_id = compose["services"]["e2e"]["environment"]["OIDC_OTHER_TENANT_CLIENT_ID"]
    other = next(client for client in realm["clients"] if client["clientId"] == other_id)
    mappers = {mapper["protocolMapper"]: mapper["config"] for mapper in other["protocolMappers"]}

    # Its tokens pass signature, issuer and audience checks; only the tenant is wrong.
    assert mappers["oidc-audience-mapper"]["included.client.audience"] == settings.oidc_client_id
    assert mappers["oidc-hardcoded-claim-mapper"]["claim.value"] != settings.tenant_id


def test_given_the_keycloak_realm_then_users_hold_application_roles_and_can_use_the_password_grant(realm):
    assert {role["name"] for role in realm["roles"]["realm"]} == set(VALID_ROLES)
    usernames = {user["username"] for user in realm["users"]}
    assert {"supervisor-sam", "adjuster-alice", "admin-ada"} <= usernames
    for user in realm["users"]:
        assert set(user["realmRoles"]) <= VALID_ROLES
        # Keycloak refuses the password grant ("Account is not fully set up")
        # for a user with a pending action or an incomplete profile.
        assert user["enabled"] and user["emailVerified"] and user["requiredActions"] == []
        assert user["email"] and user["firstName"] and user["lastName"]
        assert user["credentials"][0]["temporary"] is False


def test_given_a_planning_request_then_the_model_stub_returns_a_plan_the_router_accepts():
    stub = _load("llm_stub")
    reply = stub.reply_for({"messages": [
        {"role": "system", "content": 'Respond ONLY with a JSON object ... "sub_queries": ["query 1"]}'},
        {"role": "user", "content": "Claim ID: None\nClaims Query: glass deductible"},
    ]})
    plan = json.loads(reply)
    assert plan["sub_queries"] == ["glass deductible"]
    assert plan["needs_global_policies"] is True


def test_given_a_judge_request_then_the_model_stub_answers_yes_with_logprobs():
    stub = _load("llm_stub")
    from backend.llm_client import yes_share

    choice = stub.completion({"messages": [{"role": "user", "content": "Is it answerable?"}],
                              "logprobs": True, "top_logprobs": 10})["choices"][0]
    assert choice["message"]["content"] == "Yes"
    assert yes_share(choice["logprobs"]["content"][0]["top_logprobs"]) > 0.9


def test_given_extra_source_attributes_then_the_model_stub_cites_the_filename():
    stub = _load("llm_stub")
    user = ('<source file="rental terms.txt" page="2" score="0.800">\n'
            'Rental upgrades\nneed approval.\n</source>')
    reply = stub.reply_for({"messages": [{"role": "user", "content": user}]})
    assert reply == 'According to rental terms.txt: "Rental upgrades need approval." [rental terms.txt]'


def test_given_a_synthesis_request_then_the_model_stub_quotes_and_cites_the_matching_source():
    stub = _load("llm_stub")
    user = ('<source file="other.txt" score="0.900">\nGlass repairs need approval.\n</source>\n'
            '<source file="glass.txt" score="0.100">\nThe glass deductible is waived.\n</source>\n'
            '<user_query>GLASS deductible</user_query>')
    reply = stub.reply_for({"messages": [{"role": "system", "content": "You are a claims assistant."},
                                         {"role": "user", "content": user}]})
    assert reply == 'According to glass.txt: "The glass deductible is waived." [glass.txt]'


@pytest.mark.parametrize("messages", [[], [{"role": "user", "content": "<user_query>anything</user_query>"}]])
def test_given_no_sources_then_the_model_stub_does_not_invent_an_answer(messages):
    stub = _load("llm_stub")
    reply = stub.reply_for({"messages": messages})
    assert reply == "The provided sources do not answer this question."


def test_given_pathological_tag_repetitions_then_model_stub_finishes_in_linear_time():
    import time

    stub = _load("llm_stub")
    no_answer = "The provided sources do not answer this question."
    cases = [
        ('<source file="">\n' * 10000 + "tail", no_answer),
        ('<source file=""' * 10000 + ">no-newline", no_answer),
        ('<source file="a' * 10000 + '">no-newline', no_answer),
        ('<source file="ok.txt">\nAnswer.\n</source>' + ("<user_query>a" * 10000),
         'According to ok.txt: "Answer." [ok.txt]'),
    ]
    started = time.monotonic()
    for content, expected in cases:
        assert stub.reply_for({"messages": [{"role": "user", "content": content}]}) == expected
    assert time.monotonic() - started < 1.0


def test_given_the_claims_stub_then_its_records_pass_the_validation_production_applies(compose, app_environment):
    from backend.claims_source import clean_tree, validate_claim

    stub = _load("claims_stub")
    service = compose["services"]["claims"]["environment"]
    assert service["CLAIMS_STUB_TOKEN"] == app_environment["CLAIMS_API_TOKEN"]
    assert service["CLAIMS_STUB_TENANT"] == app_environment["TENANT_ID"] == stub.TENANT
    assert app_environment["CLAIMS_API_URL"] == "http://claims:8002"
    assert "8002" in compose["services"]["claims"]["command"]
    for claim_id, record in stub.CLAIMS.items():
        cleaned = validate_claim(record, tenant_id=app_environment["TENANT_ID"])
        assert cleaned["id"] == claim_id and cleaned["assignees"] == []
        assert not claim_id.startswith("#")  # cannot be mistaken for a demo claim
        assert clean_tree(stub.EVIDENCE[claim_id]) == stub.EVIDENCE[claim_id]


def test_given_the_claims_stub_then_it_serves_the_contract_and_refuses_calls_without_the_token():
    import threading
    from http.server import ThreadingHTTPServer

    import requests

    from backend.claims_source import ClaimsSourceUnavailable, HttpClaimsSource

    stub = _load("claims_stub")
    server = ThreadingHTTPServer(("127.0.0.1", 0), stub.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        source = HttpClaimsSource(base, tenant_id=stub.TENANT, token=stub.TOKEN, cache_seconds=0, stale_seconds=0)
        assert sorted(c["id"] for c in source.list_claims()) == sorted(stub.CLAIMS)
        assert source.get("STK-1001")["totalEst"] == "$1,010.00"
        assert source.get("STK-NOPE") is None
        assert source.assignees("STK-1001") == frozenset()
        response = requests.post(f"{base}/stub/assign", json={"claim_id": "STK-1001", "assignees": ["u-1"]},
                                 headers={"Authorization": f"Bearer {stub.TOKEN}"}, timeout=5)
        assert response.status_code == 200 and source.assignees("STK-1001") == frozenset({"u-1"})
        assert requests.get(f"{base}/stub/stats", timeout=5).json()["claim_requests"] >= 4
        for wrong in (HttpClaimsSource(base, tenant_id=stub.TENANT, token="wrong"),
                      HttpClaimsSource(base, tenant_id="other-tenant", token=stub.TOKEN)):
            with pytest.raises(ClaimsSourceUnavailable):
                wrong.list_claims()
    finally:
        stub.CLAIMS["STK-1001"]["assignees"] = []
        server.shutdown()
        server.server_close()


def test_given_the_image_then_it_contains_what_the_stack_runs_inside_it():
    dockerfile = (STACK.parents[1] / "Dockerfile").read_text(encoding="utf-8")
    assert "scripts/verify_audit_chain.py" in dockerfile  # run by the CI step and by operators
    assert "COPY alembic/ alembic/" in dockerfile  # the init service runs the migrations from the image


def test_given_the_image_then_it_contains_the_backup_tools_the_ci_drill_runs():
    dockerfile = (STACK.parents[1] / "Dockerfile").read_text(encoding="utf-8")
    workflow = (STACK.parents[1] / ".github" / "workflows" / "image.yml").read_text(encoding="utf-8")
    for script in ("scripts/restore_drill.py", "scripts/reconcile_storage.py", "scripts/collect_source_garbage.py",
                   "scripts/archive_audit_log.py", "scripts/purge_claim.py", "scripts/expire_documents.py",
                   "scripts/for_each_tenant.py", "scripts/legal_holds.py"):
        assert script in dockerfile, f"{script} is not copied into the image"
    for script in ("scripts/restore_drill.py", "scripts/reconcile_storage.py"):
        # Directly, or once per tenant.
        assert any(f"python {command}" in workflow for command in (script, f"scripts/for_each_tenant.py {Path(script).name}")), \
            f"the image workflow no longer runs {script}"
    # The image has no pg_dump, so the workflow must hand the drill a copy that is already restored.
    assert "--restored-dsn" in workflow and "pg_restore" in workflow


def test_given_the_stack_bucket_then_it_is_versioned_like_the_backup_guide_asks():
    import boto3
    from moto import mock_aws

    init_aws = _load("init_aws")
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        init_aws.ensure_bucket(s3)
        init_aws.ensure_bucket(s3)  # idempotent
        assert s3.get_bucket_versioning(Bucket=init_aws.BUCKET).get("Status") == "Enabled"
        assert s3.get_public_access_block(Bucket=init_aws.BUCKET)["PublicAccessBlockConfiguration"]["BlockPublicAcls"]


def test_given_the_stack_then_both_replicas_enforce_the_legal_hold_the_test_checks(compose):
    from backend.legal_hold import LegalHolds

    services = compose["services"]
    held = services["e2e"]["environment"]["HELD_CLAIM_ID"]
    for name in ("app", "app2"):
        assert "./legal_holds.json:/stack/legal_holds.json:ro" in services[name]["volumes"], name
    holds = LegalHolds(STACK / "legal_holds.json")
    assert holds.is_held(held) and not holds.hold_everything
    # The held claim must be one the claims system serves, or the upload to it is refused first.
    assert f'"{held}"' in (STACK / "claims_stub.py").read_text(encoding="utf-8")
    assert json.loads((STACK / "legal_holds.json").read_text(encoding="utf-8"))["holds"][0]["claim_id"] == held
    e2e = (STACK / "e2e.py").read_text(encoding="utf-8")
    assert 'os.environ.get("HELD_CLAIM_ID", "")' in e2e and "legal_hold(supervisor, run)" in e2e
