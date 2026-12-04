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


def test_given_the_stack_then_both_replicas_and_the_test_share_that_environment(compose, app_environment):
    services = compose["services"]
    for name in ("app", "app2", "init"):
        assert services[name]["environment"] == compose["x-app-environment"], name
    e2e = services["e2e"]["environment"]
    for key in ("OBJECT_STORAGE_BUCKET", "S3_SSE_KMS_KEY_ID", "SQS_QUEUE_URL", "SQS_DLQ_URL", "S3_ENDPOINT_URL",
                "TENANT_ID", "METRICS_TOKEN", "LLM_BASE_URL", "OIDC_CLIENT_ID"):
        assert str(e2e[key]) == app_environment[key], key
    assert e2e["OIDC_TOKEN_URL"].startswith(app_environment["OIDC_ISSUER"])
    assert services["e2e"]["profiles"] == ["test"]  # `up` must not start the test
    assert not any("ports" in service for service in services.values())  # nothing is published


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


def test_given_a_synthesis_request_then_the_model_stub_quotes_and_cites_the_matching_source():
    stub = _load("llm_stub")
    user = ('<source file="other.txt" score="0.900">\nRental upgrades need approval.\n</source>\n'
            '<source file="glass.txt" score="0.100">\nThe glass deductible is waived.\n</source>\n'
            '<user_query>What is the glass deductible?</user_query>')
    reply = stub.reply_for({"messages": [{"role": "system", "content": "You are a claims assistant."},
                                         {"role": "user", "content": user}]})
    assert "The glass deductible is waived." in reply
    assert "[glass.txt]" in reply and "other.txt" not in reply


def test_given_no_sources_then_the_model_stub_does_not_invent_an_answer():
    stub = _load("llm_stub")
    reply = stub.reply_for({"messages": [{"role": "user", "content": "<user_query>anything</user_query>"}]})
    assert "do not answer" in reply


def test_given_the_image_then_it_contains_what_the_stack_runs_inside_it():
    dockerfile = (STACK.parents[1] / "Dockerfile").read_text(encoding="utf-8")
    assert "scripts/verify_audit_chain.py" in dockerfile  # run by the CI step and by operators
    assert "COPY alembic/ alembic/" in dockerfile  # the init service runs the migrations from the image
