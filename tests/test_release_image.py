"""Publishing the container image of a release.

The push, the signatures and the SBOM attestation run for real in CI, against a throwaway
registry (image.yml, "Rehearse publishing"). These tests hold what that rehearsal cannot see:
who may publish, that a version tag only ever lands on a verified image, and that the
customer's instructions name the identity the workflow signs with."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
DIGEST = "sha256:" + "a" * 64


def _workflow(name: str) -> dict:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    data["on"] = data.pop(True)  # YAML 1.1 reads the key `on` as a boolean
    return data


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("release_image_gate", ROOT / "scripts" / "release_image_gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- the workflow

def test_given_a_published_release_then_only_the_publish_job_can_push_or_sign():
    workflow = _workflow("release-image.yml")
    assert workflow["on"]["release"] == {"types": ["published"]}
    assert "pull_request" not in workflow["on"] and "push" not in workflow["on"]
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    assert jobs["publish"]["permissions"] == {"contents": "read", "packages": "write", "id-token": "write"}
    for name, job in jobs.items():
        if name != "publish":
            assert "write" not in job.get("permissions", {}).values(), name
    assert jobs["test"]["needs"] == "gate" and jobs["publish"]["needs"] == "test"
    for step in jobs["publish"]["steps"]:
        if "uses" in step:
            assert re.search(r"@[0-9a-f]{40}$", step["uses"]), f"{step['uses']} is not pinned to a commit"


def test_given_a_release_then_the_published_image_is_the_one_the_image_workflow_tested():
    release, image = _workflow("release-image.yml"), _workflow("image.yml")
    assert release["jobs"]["test"]["uses"] == "./.github/workflows/image.yml"
    assert release["jobs"]["test"]["with"] == {"export-image": True}
    steps = image["jobs"]["build-scan"]["steps"]
    names = [step.get("name") for step in steps]
    assert names.index("Scan image for vulnerabilities") < names.index("Save the tested image")
    exported = steps[-1]
    assert exported["if"] == "inputs.export-image"
    publish = release["jobs"]["publish"]["steps"]
    assert exported["with"]["name"] in [step.get("with", {}).get("name") for step in publish]
    (script,) = [step for step in publish if step.get("run") == "scripts/publish_image.sh"]
    assert script["env"]["SOURCE_IMAGE"] == image["env"]["IMAGE"]
    assert not any("docker build" in step.get("run", "") for step in publish)


def test_given_the_image_workflow_then_it_holds_no_publishing_rights():
    image = _workflow("image.yml")
    assert image["permissions"] == {"contents": "read"}
    assert all("permissions" not in job for job in image["jobs"].values())


def test_given_the_customer_guide_then_it_checks_the_identity_the_workflow_signs_with():
    guide = (ROOT / "docs" / "operations" / "verify-release-image.md").read_text(encoding="utf-8")
    assert "https://github.com/jf1shh/claims-rag/.github/workflows/release-image.yml@refs/tags/$VERSION" in guide
    assert "https://token.actions.githubusercontent.com" in guide
    assert "ghcr.io/jf1shh/claims-rag" in guide
    pinned = {step["with"]["cosign-release"] for name in ("image.yml", "release-image.yml")
              for job in _workflow(name)["jobs"].values() for step in job.get("steps", [])
              if "cosign-installer" in step.get("uses", "")}
    assert len(pinned) == 1, "the rehearsal and the release use different cosign versions"


# ---------------------------------------------------------------- the gate

TAG = "refs/tags/v2.3.0"


@pytest.mark.parametrize("ref, wanted, state, private_repo, allowed", [
    (TAG, "public", "public", False, True),
    (TAG, "private", "private", False, True),
    (TAG, "public", "missing", False, True),
    (TAG, "private", "missing", True, True),
    ("refs/tags/v2.3.0-rc.1", "private", "private", False, True),
    (TAG, "private", "missing", False, False),  # GitHub would create it public, for good
    (TAG, "private", "public", False, False),
    (TAG, "public", "private", False, False),
    (TAG, "public", "missing", True, False),
    (TAG, "internal", "public", False, False),
    ("refs/heads/main", "public", "public", False, False),
    ("refs/tags/nightly", "public", "public", False, False),
])
def test_given_the_owners_choice_then_nothing_is_published_against_it(gate, ref, wanted, state, private_repo, allowed):
    assert (gate.problem(ref, wanted, state, private_repo) is None) is allowed


@pytest.mark.parametrize("readable_by, expected", [
    ({"anyone", "login"}, "public"), ({"login"}, "private"), (set(), "missing")])
def test_given_the_registry_s_answers_then_the_package_state_follows(gate, readable_by, expected):
    def get(url, headers):
        who = "login" if headers.get("Authorization", "").startswith("Basic") else "anyone"
        if "/token?" in url:
            return (200, json.dumps({"token": who}).encode()) if who in readable_by else (403, b"")
        return (200 if headers["Authorization"].removeprefix("Bearer ") in readable_by else 404), b"{}"

    assert gate.package_state("o/r", "me:secret", get) == expected


def test_given_a_registry_outage_then_it_is_not_read_as_a_missing_package(gate):
    with pytest.raises(RuntimeError):
        gate.package_state("o/r", "me:secret", lambda url, headers: (503, b""))


def test_given_no_choice_was_made_then_the_gate_defaults_to_private(gate, monkeypatch, capsys):
    monkeypatch.setattr(gate, "package_state", lambda repo, login: "missing")
    for key, value in {"GITHUB_REPOSITORY": "o/r", "GITHUB_ACTOR": "me", "GITHUB_TOKEN": "secret-token",
                       "GITHUB_REF": TAG, "RELEASE_IMAGE_VISIBILITY": "", "REPOSITORY_PRIVATE": "false"}.items():
        monkeypatch.setenv(key, value)
    assert gate.main() == 1
    out = capsys.readouterr().out
    assert "Nothing was published" in out and "secret-token" not in out


# ---------------------------------------------------------------- the publish script

@pytest.fixture
def publish(tmp_path):
    """Run publish_image.sh with stand-ins for docker and cosign that log their calls."""
    if shutil.which("bash") is None or os.name == "nt":
        pytest.skip("needs bash")
    log = tmp_path / "calls.log"
    docker = f"""#!/usr/bin/env bash
echo "docker $*" >> {log}
if [ "$1 $2 $3" = "buildx imagetools inspect" ]; then
  if [ "$#" -gt 4 ]; then echo "{DIGEST}"; exit 0; fi
  case "$REGISTRY" in
    has-version) exit 0 ;;
    down) echo "connection refused" >&2; exit 1 ;;
    *) echo "ERROR: $4: not found" >&2; exit 1 ;;
  esac
fi
"""
    cosign = f"""#!/usr/bin/env bash
echo "cosign $*" >> {log}
[ "$1" != "$COSIGN_FAILS" ]
"""
    for name, body in (("docker", docker), ("cosign", cosign)):
        path = tmp_path / name
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def run(registry="empty", cosign_fails="none"):
        env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "SOURCE_IMAGE": "claimsrag:ci",
               "IMAGE_REPO": "ghcr.io/o/r", "VERSION": "v2.3.0", "BUILD_TAG": "build-1", "SBOM": "sbom.json",
               "CERT_IDENTITY": "https://github.com/o/r/wf.yml@refs/tags/v2.3.0",
               "REGISTRY": registry, "COSIGN_FAILS": cosign_fails}
        for name in ("GITHUB_OUTPUT", "REHEARSAL_KEY", "REHEARSAL_PUB"):
            env.pop(name, None)
        result = subprocess.run(["bash", str(ROOT / "scripts" / "publish_image.sh")], env=env,
                                capture_output=True, text=True)
        return result.returncode, log.read_text(encoding="utf-8").splitlines()

    return run


VERSION_PUSH = "docker push --quiet ghcr.io/o/r:v2.3.0"


def test_given_a_release_then_the_version_tag_comes_after_every_check(publish):
    code, calls = publish()
    assert code == 0
    assert [call.split()[1] for call in calls if call.startswith("cosign")] == [
        "sign", "attest", "verify", "verify-attestation"]
    verified = max(i for i, call in enumerate(calls) if call.startswith("cosign"))
    assert calls.index(VERSION_PUSH) > verified
    for call in calls:
        if call.startswith("cosign"):
            assert call.endswith(f"ghcr.io/o/r@{DIGEST}")  # by digest, never by a tag that can move
            assert "rekor-threshold" not in call and "--key" not in call


@pytest.mark.parametrize("step", ["sign", "attest", "verify", "verify-attestation"])
def test_given_a_failed_signing_step_then_there_is_no_version_tag(publish, step):
    code, calls = publish(cosign_fails=step)
    assert code != 0 and VERSION_PUSH not in calls


@pytest.mark.parametrize("registry", ["has-version", "down"])
def test_given_a_version_that_exists_or_cannot_be_checked_then_nothing_is_signed(publish, registry):
    code, calls = publish(registry=registry)
    assert code != 0 and VERSION_PUSH not in calls
    assert not any(call.startswith("cosign") for call in calls)
