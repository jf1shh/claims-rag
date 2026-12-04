"""The Kubernetes manifests (deploy/k8s) are applied to a kind cluster in the
`image` workflow, which is the only place they run. These tests keep them
consistent with the application and with each other without a cluster."""
import json
from pathlib import Path

import pytest
import yaml

from config import Settings

ROOT = Path(__file__).parents[1]
BASE = ROOT / "deploy" / "k8s" / "base"
KIND = ROOT / "deploy" / "k8s" / "overlays" / "kind"
APP_LABELS = {"app.kubernetes.io/name": "claimsrag"}


def _docs(path: Path) -> list[dict]:
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


def _one(path: Path) -> dict:
    (doc,) = _docs(path)
    return doc


@pytest.fixture(scope="module")
def deployment():
    return _one(BASE / "deployment.yaml")


@pytest.fixture(scope="module")
def container(deployment):
    (only,) = deployment["spec"]["template"]["spec"]["containers"]
    return only


@pytest.fixture(scope="module")
def base_config():
    return _one(BASE / "configmap.yaml")["data"]


def test_given_each_kustomization_then_every_resource_and_patch_exists():
    for folder in (BASE, KIND):
        kustomization = _one(folder / "kustomization.yaml")
        for entry in kustomization["resources"] + [patch["path"] for patch in kustomization.get("patches", [])]:
            assert (folder / entry).exists(), f"{folder.name}: {entry}"


def test_given_the_base_config_then_it_holds_no_secret_and_marks_what_must_change(base_config):
    for key in base_config:
        assert not any(word in key for word in ("DSN", "TOKEN", "SECRET", "PASSWORD", "API_KEY")), key
    assert base_config["TENANT_ID"] == "CHANGE-ME"
    # Nothing in the base points at an emulator: those keys belong to the overlay.
    assert "S3_ENDPOINT_URL" not in base_config and "SQS_ENDPOINT_URL" not in base_config
    assert "OIDC_JWKS_URL" not in base_config  # found through discovery


def test_given_the_kind_overlay_then_the_merged_configuration_is_valid_for_production(base_config):
    patch = _one(KIND / "config-patch.yaml")["data"]
    secret = _one(KIND / "secret.yaml")["stringData"]
    environment = {**base_config, **patch, **secret}

    settings = Settings.from_env(environment)
    settings.validate_for_environment()

    assert "CHANGE-ME" not in " ".join(str(value) for value in environment.values())
    assert settings.app_env == "production" and settings.production_allow_local_state is False
    assert settings.simulation_mode is False and settings.auth_providers == ("oidc",)
    assert (settings.vector_store, settings.state_store, settings.object_storage_provider, settings.queue_provider) == (
        "postgres", "postgres", "s3", "sqs")
    # The base serves no claim records until an installation names its claims system; the
    # overlay points at the stand-in, the same way the Compose stack does.
    assert Settings.from_env({**base_config, "TENANT_ID": "t", "CORS_ORIGINS": "https://c.example.com"}).resolved_claims_source == "none"
    assert (settings.resolved_claims_source, settings.claim_acl_source) == ("http", "claims-source")
    assert settings.claims_api_url == "http://claims:8002" and settings.claims_api_token


def test_given_the_deployment_then_the_container_is_locked_down(deployment, container):
    pod = deployment["spec"]["template"]["spec"]
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert pod["securityContext"]["runAsNonRoot"] is True
    assert f"--uid {pod['securityContext']['runAsUser']} appuser" in dockerfile  # the image's own user
    assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    assert pod["automountServiceAccountToken"] is False
    assert pod["enableServiceLinks"] is False
    context = container["securityContext"]
    assert context["readOnlyRootFilesystem"] is True
    assert context["allowPrivilegeEscalation"] is False
    assert context["capabilities"]["drop"] == ["ALL"]
    assert "limits" in container["resources"] and "requests" in container["resources"]


def test_given_a_read_only_root_then_every_path_the_app_writes_is_on_a_scratch_volume(deployment, container, base_config):
    volumes = {volume["name"]: volume for volume in deployment["spec"]["template"]["spec"]["volumes"]}
    mounts = [mount["mountPath"] for mount in container["volumeMounts"]]
    assert all("emptyDir" in volumes[mount["name"]] for mount in container["volumeMounts"])
    assert "/tmp" in mounts  # uploads are parsed from temporary files
    for key in ("RAG_DB_PATH", "JOBS_DB_PATH", "AUDIT_LOG_PATH", "STORED_DOCUMENTS_DIR"):
        assert any(base_config[key].startswith(mount + "/") for mount in mounts), key


def test_given_the_probes_then_they_call_routes_the_api_serves_and_liveness_ignores_dependencies(container):
    api = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    (port,) = container["ports"]
    assert f"EXPOSE {port['containerPort']}" in dockerfile
    for probe in ("startupProbe", "livenessProbe", "readinessProbe"):
        path = container[probe]["httpGet"]["path"]
        assert f'@app.get("{path}")' in api, probe
    # A database outage must take the pod out of rotation, not restart it.
    assert container["livenessProbe"]["httpGet"]["path"] == "/health/live"
    assert container["readinessProbe"]["httpGet"]["path"] == "/health/ready"


def test_given_the_deployment_then_it_reads_its_config_and_secret_and_survives_a_rollout(deployment, container):
    sources = [next(iter(source.values()))["name"] for source in container["envFrom"]]
    assert sources == ["claimsrag-config", "claimsrag-secrets"]
    assert deployment["spec"]["replicas"] >= 2
    assert deployment["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
    assert deployment["spec"]["selector"]["matchLabels"] == APP_LABELS
    assert deployment["spec"]["template"]["metadata"]["labels"] == APP_LABELS


def test_given_the_supporting_objects_then_they_select_the_application_pods():
    assert _one(BASE / "service.yaml")["spec"]["selector"] == APP_LABELS
    assert _one(BASE / "pdb.yaml")["spec"]["selector"]["matchLabels"] == APP_LABELS
    assert _one(BASE / "networkpolicy.yaml")["spec"]["podSelector"]["matchLabels"] == APP_LABELS
    hpa = _one(BASE / "hpa.yaml")["spec"]
    assert hpa["scaleTargetRef"]["name"] == "claimsrag" and hpa["minReplicas"] >= 2
    service_port = _one(BASE / "service.yaml")["spec"]["ports"][0]
    assert service_port["targetPort"] == "http"


def test_given_the_migration_job_then_it_runs_alembic_with_the_same_configuration_and_restrictions(container):
    job = _one(BASE / "migrate-job.yaml")
    (migrate,) = job["spec"]["template"]["spec"]["containers"]
    assert migrate["command"] == ["alembic", "upgrade", "head"]
    assert migrate["image"] == container["image"]
    assert migrate["envFrom"] == container["envFrom"]
    assert migrate["securityContext"] == container["securityContext"]
    assert job["spec"]["template"]["spec"]["enableServiceLinks"] is False


def test_given_the_network_policy_then_the_end_to_end_job_is_an_admitted_client():
    policy = _one(BASE / "networkpolicy.yaml")["spec"]
    allowed = policy["ingress"][0]["from"][0]["podSelector"]["matchLabels"]
    job = _one(KIND / "e2e-job.yaml")
    labels = job["spec"]["template"]["metadata"]["labels"]
    assert allowed.items() <= labels.items()
    assert policy["ingress"][0]["ports"][0]["port"] == 8000


def test_given_the_kind_overlay_then_its_emulators_are_the_compose_stack_s_images():
    compose = yaml.safe_load((ROOT / "deploy" / "stack" / "docker-compose.yml").read_text(encoding="utf-8"))
    compose_images = {name: compose["services"][name]["image"] for name in ("postgres", "moto", "keycloak", "llm", "claims")}
    emulators = {doc["metadata"]["name"]: doc for doc in _docs(KIND / "emulators.yaml") if doc["kind"] == "Deployment"}

    assert set(emulators) == set(compose_images)
    for name, image in compose_images.items():
        pod = emulators[name]["spec"]["template"]["spec"]
        assert pod["containers"][0]["image"] == image, name
        # A Service named `moto` would inject MOTO_PORT=tcp://..., which moto reads as its port.
        assert pod["enableServiceLinks"] is False, name
    workflow = (ROOT / ".github" / "workflows" / "image.yml").read_text(encoding="utf-8")
    for image in compose_images.values():
        assert image in workflow, f"{image} is not loaded into the kind cluster"


def test_given_the_end_to_end_job_then_it_reaches_the_app_through_the_service():
    job = _one(KIND / "e2e-job.yaml")
    (e2e,) = job["spec"]["template"]["spec"]["containers"]
    environment = {item["name"]: item["value"] for item in e2e["env"]}
    service = _one(BASE / "service.yaml")
    assert environment["APP_URL"] == f"http://{service['metadata']['name']}"
    assert service["spec"]["ports"][0]["port"] == 80
    issuer = _one(KIND / "config-patch.yaml")["data"]["OIDC_ISSUER"]
    assert environment["OIDC_TOKEN_URL"].startswith(issuer)
    assert job["spec"]["backoffLimit"] == 0  # a failed run is a failure, not a retry


def test_given_the_kind_overlay_then_every_replica_reads_the_stack_s_legal_holds_file(base_config):
    """Holds were proven on Compose only. The overlay mounts the same file from the ConfigMap
    the workflow creates, and the end-to-end Job is told which claim it holds."""
    assert "LEGAL_HOLDS_FILE" not in base_config  # an installation mounts its own
    patch = _one(KIND / "legal-holds-patch.yaml")
    spec = patch["spec"]["template"]["spec"]
    (mount,) = spec["containers"][0]["volumeMounts"]
    (volume,) = spec["volumes"]
    assert spec["containers"][0]["name"] == "app" and mount["name"] == volume["name"] and mount["readOnly"] is True
    (item,) = volume["configMap"]["items"]
    assert volume["configMap"]["name"] == "stack-files" and item["key"] == "legal_holds.json"
    configured = _one(KIND / "config-patch.yaml")["data"]["LEGAL_HOLDS_FILE"]
    assert configured == f"{mount['mountPath']}/{item['path']}"
    assert "legal-holds-patch.yaml" in [entry["path"] for entry in _one(KIND / "kustomization.yaml")["patches"]]

    # The ConfigMap is created by hand before the overlay is applied: the file must be in it.
    for path in (ROOT / ".github" / "workflows" / "image.yml", ROOT / "docs" / "operations" / "kubernetes.md",
                 KIND / "kustomization.yaml"):
        assert "--from-file=deploy/stack/legal_holds.json" in path.read_text(encoding="utf-8"), path.name

    (e2e,) = _one(KIND / "e2e-job.yaml")["spec"]["template"]["spec"]["containers"]
    held = {item["name"]: item["value"] for item in e2e["env"]}["HELD_CLAIM_ID"]
    holds = json.loads((ROOT / "deploy" / "stack" / "legal_holds.json").read_text(encoding="utf-8"))
    assert held in [hold["claim_id"] for hold in holds["holds"]]
    compose = (ROOT / "deploy" / "stack" / "docker-compose.yml").read_text(encoding="utf-8")
    assert f"HELD_CLAIM_ID: {held}" in compose  # the same claim as the Compose run
