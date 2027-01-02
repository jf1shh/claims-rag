"""Publishing the container image of a release.

The push, the signatures and the SBOM attestation run for real in CI, against a throwaway
registry (image.yml, "Rehearse publishing"). These tests hold what that rehearsal cannot see:
who may publish, that a version tag only ever lands on a verified image, and that the
customer's instructions name the identity the workflow signs with."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
DIGEST = "sha256:" + "a" * 64
SWAPPED = "sha256:" + "b" * 64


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
    assert jobs["publish"]["outputs"] == {"digest": "${{ steps.publish.outputs.digest }}"}
    assert jobs["attach-release-assets"]["permissions"] == {"contents": "write"}
    for name, job in jobs.items():
        if name != "publish":
            perms = job.get("permissions", {})
            assert perms.get("packages") != "write", name
            assert perms.get("id-token") != "write", name
        if name not in ("publish", "attach-release-assets"):
            assert "write" not in job.get("permissions", {}).values(), name
    assert jobs["test"]["needs"] == "gate" and jobs["publish"]["needs"] == "test"
    assert jobs["attach-release-assets"]["needs"] == ["test", "publish"]
    for step in jobs["publish"]["steps"]:
        if "uses" in step:
            assert re.search(r"@[0-9a-f]{40}$", step["uses"]), f"{step['uses']} is not pinned to a commit"


def test_given_a_published_release_then_attach_release_assets_verifies_sbom_and_uploads_assets():
    workflow = _workflow("release-image.yml")
    attach = workflow["jobs"]["attach-release-assets"]
    assert attach["needs"] == ["test", "publish"]
    assert attach["permissions"] == {"contents": "write"}
    steps = attach["steps"]
    (download,) = [s for s in steps if s.get("uses", "").startswith("actions/download-artifact@")]
    isolated = "${{ runner.temp }}/release-image"
    assert download["with"]["name"] == "release-image"
    assert download["with"]["path"] == isolated
    verify_step = next(s for s in steps if s.get("name") == "Verify SBOM and write image digest record")
    assert verify_step["env"]["TESTED_SBOM_SHA256"] == "${{ needs.test.outputs.sbom-sha256 }}"
    assert verify_step["env"]["DIGEST"] == "${{ needs.publish.outputs.digest }}"
    assert verify_step["env"]["TAG"] == "${{ github.ref_name }}"
    assert "release-image-digest.txt" in verify_step["run"]
    assert "cosign verify" in verify_step["run"]
    upload_step = next(s for s in steps if s.get("name") == "Upload SBOM and image digest to GitHub Release")
    assert upload_step["env"]["TAG"] == "${{ github.ref_name }}"
    assert "${{" not in upload_step["run"]
    assert 'gh release view "$TAG" --repo "$GH_REPO" --json assets' in upload_step["run"]
    assert 'gh release download "$TAG" --repo "$GH_REPO" --pattern "$name" --dir "$EXISTING_DIR"' in upload_step["run"]
    assert 'gh release upload "$TAG"' in upload_step["run"]
    assert "--clobber" not in upload_step["run"]
    assert "delete-asset" not in upload_step["run"]


def test_given_release_please_workflow_then_it_uses_optional_pat_and_is_sha_pinned():
    workflow = _workflow("release-please.yml")
    steps = workflow["jobs"]["release-please"]["steps"]
    (rp,) = [s for s in steps if s.get("uses", "").startswith("googleapis/release-please-action@")]
    assert re.search(r"@[0-9a-f]{40}$", rp["uses"]), f"{rp['uses']} is not pinned to a commit"
    assert rp["with"]["token"] == "${{ secrets.RELEASE_PLEASE_TOKEN || github.token }}"


def test_given_a_release_then_the_published_image_is_the_one_the_image_workflow_tested():
    release, image = _workflow("release-image.yml"), _workflow("image.yml")
    assert release["jobs"]["test"]["uses"] == "./.github/workflows/image.yml"
    assert release["jobs"]["test"]["with"] == {"export-image": True}
    steps = image["jobs"]["build-scan"]["steps"]
    names = [step.get("name") for step in steps]
    assert names.index("Scan image for vulnerabilities") < names.index("Save the tested image")
    (exported,) = [step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert exported["if"] == "inputs.export-image"
    publish = release["jobs"]["publish"]["steps"]
    assert exported["with"]["name"] in [step.get("with", {}).get("name") for step in publish]
    (script,) = [step for step in publish if step.get("run") == "scripts/publish_image.sh"]
    assert script["env"]["SOURCE_IMAGE"] == image["env"]["IMAGE"]
    assert not any("docker build" in step.get("run", "") for step in publish)


@pytest.mark.parametrize("name", ["release-image.yml", "image.yml", "release-please.yml"])
def test_given_a_release_workflow_then_every_action_is_pinned_to_a_commit(name):
    used = [step["uses"] for job in _workflow(name)["jobs"].values()
            for step in job.get("steps", []) if "uses" in step]
    assert used
    for action in used:
        assert re.search(r"@[0-9a-f]{40}$", action), f"{action} is not pinned to a commit"


def test_given_the_publish_job_then_it_checks_what_it_downloaded_before_publishing():
    release, image = _workflow("release-image.yml"), _workflow("image.yml")
    publish = release["jobs"]["publish"]["steps"]
    (download,) = [s for s in publish if s.get("uses", "").startswith("actions/download-artifact@")]
    isolated = "${{ runner.temp }}/release-image"
    assert download["with"]["path"] == isolated

    names = [step.get("name") for step in publish]
    load = publish[names.index("Load the tested image")]
    assert load["env"] == {
        "DOWNLOAD": isolated,
        "TESTED_ID": "${{ needs.test.outputs.image-id }}",
        "TESTED_SBOM_SHA256": "${{ needs.test.outputs.sbom-sha256 }}",
    }
    assert "f image.tar\\nf sbom.spdx.json" in load["run"]
    assert 'docker load -i "$DOWNLOAD/image.tar"' in load["run"]
    assert '"$loaded" != "$TESTED_ID"' in load["run"]

    again = names.index("Check the tag, the release and the package's visibility again")
    assert publish[again]["run"] == "python3 scripts/release_image_gate.py"
    assert names.index("Load the tested image") < again < names.index("Sign in to ghcr.io")
    assert again < names.index("Publish, sign and verify")
    assert publish[names.index("Publish, sign and verify")]["env"]["SBOM"] == f"{isolated}/sbom.spdx.json"

    assert image["on"]["workflow_call"]["outputs"]["image-id"]["value"] == "${{ jobs.build-scan.outputs.image-id }}"
    assert image["on"]["workflow_call"]["outputs"]["sbom-sha256"]["value"] == "${{ jobs.build-scan.outputs.sbom-sha256 }}"
    job = image["jobs"]["build-scan"]
    assert job["outputs"] == {
        "image-id": "${{ steps.build.outputs.image-id }}",
        "sbom-sha256": "${{ steps.sbom.outputs.sha256 }}",
    }
    (build,) = [step for step in job["steps"] if step.get("id") == "build"]
    assert "docker image inspect --format '{{.Id}}'" in build["run"]


def test_given_a_failed_rehearsal_then_the_registry_and_keys_are_still_removed():
    steps = _workflow("image.yml")["jobs"]["build-scan"]["steps"]
    (rehearsal,) = [s for s in steps if s.get("name") == "Rehearse publishing, signing and verification"]
    (trap,) = [line for line in rehearsal["run"].splitlines() if line.startswith("trap ")]
    assert "docker rm -f rehearsal-registry" in trap and 'rm -rf "$keys"' in trap and trap.endswith("EXIT")
    assert rehearsal["run"].index("trap ") < rehearsal["run"].index("docker run")


def test_given_the_image_workflow_then_it_holds_no_publishing_rights():
    image = _workflow("image.yml")
    assert image["permissions"] == {"contents": "read"}
    assert all("permissions" not in job for job in image["jobs"].values())


def test_given_the_customer_guide_then_it_checks_the_identity_the_workflow_signs_with():
    guide = (ROOT / "docs" / "operations" / "verify-release-image.md").read_text(encoding="utf-8")
    assert "https://github.com/jf1shh/claims-rag/.github/workflows/release-image.yml@refs/tags/$VERSION" in guide
    cosign_blocks = 0
    for block in re.findall(r"```bash\n(.*?)```", guide, re.DOTALL):
        tokens = shlex.split(block, comments=True)
        if "cosign" not in tokens:
            continue
        cosign_blocks += 1
        block_issuers = []
        for index, token in enumerate(tokens):
            if token == "--certificate-oidc-issuer":
                assert index + 1 < len(tokens), "missing issuer value"
                block_issuers.append(tokens[index + 1])
            elif token.startswith("--certificate-oidc-issuer="):
                block_issuers.append(token.split("=", 1)[1])
        assert block_issuers, "cosign command is missing --certificate-oidc-issuer"
        assert set(block_issuers) == {"https://token.actions.githubusercontent.com"}
    assert cosign_blocks >= 2
    assert "ghcr.io/jf1shh/claims-rag" in guide
    pinned = {step["with"]["cosign-release"] for name in ("image.yml", "release-image.yml")
              for job in _workflow(name)["jobs"].values() for step in job.get("steps", [])
              if "cosign-installer" in step.get("uses", "")}
    assert len(pinned) == 1, "the rehearsal and the release use different cosign versions"


def test_given_a_failed_sbom_check_then_the_guide_s_commands_fail_and_keep_the_old_file(tmp_path):
    guide = (ROOT / "docs" / "operations" / "verify-release-image.md").read_text(encoding="utf-8")
    (block,) = [b for b in re.findall(r"```bash\n(.*?)```", guide, re.DOTALL) if "verify-attestation" in b]
    assert "set -euo pipefail" in block and "jq -e" in block
    if shutil.which("bash") is None or os.name == "nt":
        pytest.skip("needs bash")
    cosign = tmp_path / "cosign"
    cosign.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    cosign.chmod(0o700)
    sbom = tmp_path / "claims-rag.spdx.json"
    sbom.write_text("earlier", encoding="utf-8")
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
           "REPO": "ghcr.io/o/r", "DIGEST": DIGEST, "VERSION": "v2.3.0"}
    result = subprocess.run(["bash", "-c", block], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert sbom.read_text(encoding="utf-8") == "earlier"
    assert list(tmp_path.glob("claims-rag.spdx.json.*")) == []


# ---------------------------------------------------------------- the gate

TAG = "refs/tags/v2.3.0"


@pytest.mark.parametrize("ref, wanted, state, private_repo, allowed", [
    (TAG, "public", "public", False, True),
    (TAG, "private", "private", True, True),
    (TAG, "public", "missing", False, True),
    (TAG, "private", "missing", True, True),
    ("refs/tags/v2.3.0-rc.1", "private", "private", True, True),
    ("refs/tags/v2.3.0-rc-1", "public", "public", False, True),
    ("refs/tags/v2.3.0-alpha-1.2", "public", "public", False, True),
    ("refs/tags/v2.3.0-rc..1", "public", "public", False, False),
    ("refs/tags/v2.3.0-.rc-1", "public", "public", False, False),
    ("refs/tags/v2.3.0-rc.1.", "public", "public", False, False),
    ("refs/tags/v2.3.0-", "public", "public", False, False),
    (TAG, "private", "private", False, False),  # anyone signed in could download the artifact
    (TAG, "private", "missing", False, False),
    (TAG, "private", "public", False, False),
    ("refs/tags/v\u0662.3.0", "public", "public", False, False),  # a non-ASCII digit
    ("refs/tags/v2.3.0-" + "a" * 121, "public", "public", False, True),  # 128 characters
    ("refs/tags/v2.3.0-" + "a" * 122, "public", "public", False, False),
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
            if who in readable_by:
                return 200, json.dumps({"token": who}).encode()
            return (403, b"") if who == "anyone" else (200, json.dumps({"token": "login"}).encode())
        return (200 if headers["Authorization"].removeprefix("Bearer ") in readable_by else 404), b"{}"

    assert gate.package_state("o/r", "me:secret", get) == expected


def test_given_a_registry_outage_then_it_is_not_read_as_a_missing_package(gate):
    with pytest.raises(RuntimeError):
        gate.package_state("o/r", "me:secret", lambda url, headers: (503, b""))


def test_given_no_choice_was_made_then_the_gate_defaults_to_private(gate, monkeypatch, capsys):
    monkeypatch.setattr(gate, "package_state", lambda repo, login, get: "missing")
    for key, value in {"GITHUB_REPOSITORY": "o/r", "GITHUB_ACTOR": "me", "GITHUB_TOKEN": "secret-token",
                       "GITHUB_REF": TAG, "RELEASE_IMAGE_VISIBILITY": "", "REPOSITORY_PRIVATE": "false"}.items():
        monkeypatch.setenv(key, value)
    assert gate.main() == 1
    out = capsys.readouterr().out
    assert "Nothing was published" in out and "secret-token" not in out


@pytest.mark.parametrize("refused_at", ["/token?", "/tags/list"])
@pytest.mark.parametrize("status", [401, 403])
def test_given_the_registry_refuses_the_workflow_s_token_then_it_is_not_read_as_missing(gate, refused_at, status):
    def get(url, headers):
        if headers.get("Authorization", "").startswith("Basic"):
            return (status, b"") if refused_at in url else (200, b'{"token": "login"}')
        if headers.get("Authorization") == "Bearer login":
            return status, b""
        return 403, b""  # anonymous: not public

    with pytest.raises(RuntimeError):
        gate.package_state("o/r", "me:secret", get)


def test_given_404_at_tags_list_then_the_package_is_missing(gate):
    def get(url, headers):
        if "/token?" in url:
            return (200, b'{"token": "tok"}') if headers.get("Authorization") else (403, b"")
        return 404, b'{"errors": [{"code": "NAME_UNKNOWN"}]}'

    assert gate.package_state("o/r", "me:secret", get) == "missing"


@pytest.mark.parametrize("status, body", [
    (403, b'{"errors": [{"code": "NAME_UNKNOWN"}]}'),
    (401, b'{"errors": [{"code": "NAME_UNKNOWN"}]}'),
    (404, b""),
])
def test_given_authenticated_token_or_auth_error_with_name_unknown_then_it_fails_closed(gate, status, body):
    def get(url, headers):
        if headers.get("Authorization", "").startswith("Basic"):
            return (status, body) if status == 404 else (200, b'{"token": "tok"}')
        if headers.get("Authorization") == "Bearer tok":
            return status, body
        return 403, b""

    with pytest.raises(RuntimeError):
        gate.package_state("o/r", "me:secret", get)


@pytest.mark.parametrize("status, body, allowed", [
    (200, b'{"draft": false}', True),
    (200, b'{"draft": true}', False),
    (200, b"{}", False),
    (404, b"", False),
    (403, b"", False),
    (500, b"", False),
])
def test_given_a_tag_then_only_a_published_release_is_publishable(gate, monkeypatch, capsys, status, body, allowed):
    asked = []

    def get(url, headers):
        asked.append((url, headers))
        return status, body

    monkeypatch.setattr(gate, "package_state", lambda repo, login, get: "public")
    for key, value in {"GITHUB_REPOSITORY": "o/r", "GITHUB_ACTOR": "me", "GITHUB_TOKEN": "secret-token",
                       "GITHUB_REF": TAG, "RELEASE_IMAGE_VISIBILITY": "public",
                       "REPOSITORY_PRIVATE": "false"}.items():
        monkeypatch.setenv(key, value)
    assert (gate.main(get) == 0) is allowed
    assert asked == [("https://api.github.com/repos/o/r/releases/tags/v2.3.0",
                      {"Authorization": "Bearer secret-token", "Accept": "application/vnd.github+json"})]
    assert "secret-token" not in capsys.readouterr().out


# ---------------------------------------------------------------- the publish script

@pytest.fixture
def publish(tmp_path):
    """Run publish_image.sh with stand-ins for docker and cosign that log their calls."""
    if shutil.which("bash") is None or os.name == "nt":
        pytest.skip("needs bash")
    log = tmp_path / "calls.log"
    docker = f"""#!/usr/bin/env bash
echo "docker $*" >> {log}
if [ "$1" = push ]; then
  digest="{DIGEST}"
  if [ "$2" = "ghcr.io/o/r:v2.3.0" ]; then digest="$PROMOTED_DIGEST"; fi
  echo "The push refers to repository [ghcr.io/o/r]"
  echo "${{2##*:}}: digest: $digest size: 856"
fi
if [ "$1 ${{!#}}" = "$DOCKER_FAILS" ]; then exit 1; fi
if [ "$1 $2 $3" = "buildx imagetools inspect" ]; then
  # A tag that someone moved: asking the registry gives a different image.
  if [ "$#" -gt 4 ]; then echo "{SWAPPED}"; exit 0; fi
  case "$REGISTRY" in
    has-version) exit 0 ;;
    down) echo "connection refused" >&2; exit 1 ;;
    manifest-unknown) echo "MANIFEST_UNKNOWN: manifest unknown" >&2; exit 1 ;;
    name-unknown) echo "NAME_UNKNOWN: repository name not known" >&2; exit 1 ;;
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

    def run(registry="empty", cosign_fails="none", docker_fails="none", promoted=DIGEST,
            image_repo="ghcr.io/o/r", github_output=None):
        env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "SOURCE_IMAGE": "claimsrag:ci",
               "IMAGE_REPO": image_repo, "DOCKER_FAILS": docker_fails, "PROMOTED_DIGEST": promoted,
               "VERSION": "v2.3.0", "BUILD_TAG": "build-1", "SBOM": "sbom.json",
               "CERT_IDENTITY": "https://github.com/o/r/wf.yml@refs/tags/v2.3.0",
               "REGISTRY": registry, "COSIGN_FAILS": cosign_fails}
        for name in ("GITHUB_OUTPUT", "REHEARSAL_KEY", "REHEARSAL_PUB"):
            env.pop(name, None)
        if github_output:
            env["GITHUB_OUTPUT"] = str(github_output)
        result = subprocess.run(["bash", str(ROOT / "scripts" / "publish_image.sh")], env=env,
                                capture_output=True, text=True)
        return result.returncode, log.read_text(encoding="utf-8").splitlines()

    return run


VERSION_PUSH = "docker push ghcr.io/o/r:v2.3.0"


def test_given_a_moved_tag_then_the_pushed_digest_is_signed_and_reported(publish, tmp_path):
    output = tmp_path / "github_output"
    code, calls = publish(github_output=output)
    assert code == 0
    assert output.read_text(encoding="utf-8") == f"digest={DIGEST}\n"
    assert not any(SWAPPED in call for call in calls)
    assert not any("--format" in call for call in calls)  # never asks what a tag points to


@pytest.mark.parametrize("failing", ["tag ghcr.io/o/r:build-1", "push ghcr.io/o/r:build-1",
                                     "tag ghcr.io/o/r:v2.3.0", "push ghcr.io/o/r:v2.3.0"])
def test_given_docker_fails_then_the_publish_stops_at_once(publish, tmp_path, failing):
    output = tmp_path / "github_output"
    code, calls = publish(docker_fails=failing, github_output=output)
    assert code != 0 and not output.exists()
    command, target = failing.split()
    assert calls[-1].startswith(f"docker {command} ") and calls[-1].endswith(target)
    if target.endswith("build-1"):
        assert not any(call.startswith("cosign") for call in calls)


def test_given_the_version_tag_lands_on_another_digest_then_the_publish_fails(publish, tmp_path):
    output = tmp_path / "github_output"
    code, _ = publish(promoted=SWAPPED, github_output=output)
    assert code != 0 and not output.exists()


def test_given_a_mixed_case_repository_then_the_registry_name_is_lower_case(publish):
    code, calls = publish(image_repo="ghcr.io/O/R")
    assert code == 0 and VERSION_PUSH in calls
    assert not any("ghcr.io/O/R" in call for call in calls)


@pytest.mark.parametrize("registry", ["manifest-unknown", "name-unknown"])
def test_given_the_registry_says_unknown_then_the_version_is_free(publish, registry):
    code, calls = publish(registry=registry)
    assert code == 0 and VERSION_PUSH in calls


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


# ---------------------------------------------------------------- attach-release-assets

DEFAULT_SBOM = '{"spdxVersion": "SPDX-2.3", "name": "claims-rag"}\n'
DEFAULT_DIGEST_RECORD = f"Image: ghcr.io/o/r:v2.3.0\nDigest: ghcr.io/o/r@{DIGEST}\n"


def _attach_step_run(step_name: str) -> str:
    steps = _workflow("release-image.yml")["jobs"]["attach-release-assets"]["steps"]
    return next(s["run"] for s in steps if s.get("name") == step_name)


@pytest.fixture
def attach_upload(tmp_path):
    """Run the release-image.yml attach upload script against a mock `gh` CLI."""
    if os.name == "nt" or any(shutil.which(cmd) is None for cmd in ("bash", "jq", "sha256sum")):
        pytest.skip("needs bash, jq, and sha256sum")

    run_counter = 0

    def run(*, existing: dict[str, str] | None = None, local: dict[str, str] | None = None, tag: str = "v2.3.0"):
        nonlocal run_counter
        run_counter += 1
        case_dir = tmp_path / f"case-{run_counter}"
        bin_dir = case_dir / "bin"
        download_dir = case_dir / "download"
        remote_dir = case_dir / "remote"
        scratch_tmp = case_dir / "tmp"
        for directory in (bin_dir, download_dir, remote_dir, scratch_tmp):
            directory.mkdir(parents=True)

        local_files = (
            {
                "sbom.spdx.json": DEFAULT_SBOM,
                "release-image-digest.txt": DEFAULT_DIGEST_RECORD,
            }
            if local is None
            else local
        )
        for name, content in local_files.items():
            (download_dir / name).write_text(content, encoding="utf-8")

        for name, content in (existing or {}).items():
            (remote_dir / name).write_text(content, encoding="utf-8")

        calls_log = case_dir / "calls.jsonl"
        mock_py = case_dir / "mock_gh.py"
        mock_py.write_text(
            "import json, shutil, sys\n"
            "from pathlib import Path\n"
            f"remote = Path({str(remote_dir)!r})\n"
            f"log = Path({str(calls_log)!r})\n"
            "args = sys.argv[1:]\n"
            "with log.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(args) + '\\n')\n"
            "if args[:2] == ['release', 'view']:\n"
            "    names = sorted(p.name for p in remote.iterdir() if p.is_file())\n"
            "    print(json.dumps({'assets': [{'name': n} for n in names]}))\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['release', 'download']:\n"
            "    pattern = args[args.index('--pattern') + 1]\n"
            "    dest = Path(args[args.index('--dir') + 1])\n"
            "    src = remote / pattern\n"
            "    if not src.is_file():\n"
            "        sys.stderr.write(f'asset not found: {pattern}\\n')\n"
            "        sys.exit(1)\n"
            "    shutil.copyfile(src, dest / pattern)\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['release', 'upload']:\n"
            "    clobber = '--clobber' in args\n"
            "    files = []\n"
            "    i = 3\n"
            "    while i < len(args):\n"
            "        if args[i] == '--repo':\n"
            "            i += 2\n"
            "            continue\n"
            "        if args[i].startswith('-'):\n"
            "            i += 1\n"
            "            continue\n"
            "        files.append(Path(args[i]))\n"
            "        i += 1\n"
            "    for src in files:\n"
            "        target = remote / src.name\n"
            "        if target.exists() and not clobber:\n"
            "            sys.stderr.write(f'asset already exists: {src.name}\\n')\n"
            "            sys.exit(1)\n"
            "        shutil.copyfile(src, target)\n"
            "    sys.exit(0)\n"
            "sys.stderr.write(f'unexpected gh call: {args}\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        gh_bin = bin_dir / "gh"
        gh_bin.write_text(
            f"#!/usr/bin/env bash\nexec {shlex.quote(sys.executable)} {shlex.quote(str(mock_py))} \"$@\"\n",
            encoding="utf-8",
        )
        gh_bin.chmod(gh_bin.stat().st_mode | stat.S_IXUSR)

        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "TMPDIR": str(scratch_tmp),
            "GH_TOKEN": "test-token",
            "GH_REPO": "o/r",
            "TAG": tag,
            "DOWNLOAD": str(download_dir),
        }
        result = subprocess.run(
            ["bash", "-c", _attach_step_run("Upload SBOM and image digest to GitHub Release")],
            env=env,
            capture_output=True,
            text=True,
        )
        assert list(scratch_tmp.iterdir()) == [], "temporary download dir was not cleaned up by EXIT trap"
        calls = (
            [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
            if calls_log.exists()
            else []
        )
        return result, calls, remote_dir

    return run


def test_given_a_fresh_release_then_attach_assets_uploads_both_files_without_clobber(attach_upload):
    result, calls, remote = attach_upload()
    assert result.returncode == 0, result.stdout + result.stderr
    assert not any("--clobber" in call for call in calls)
    assert not any("delete" in " ".join(call) for call in calls)
    (upload_call,) = [call for call in calls if call[:2] == ["release", "upload"]]
    assert upload_call[2] == "v2.3.0"
    assert any(arg.endswith("/sbom.spdx.json") for arg in upload_call)
    assert any(arg.endswith("/release-image-digest.txt") for arg in upload_call)
    assert (remote / "sbom.spdx.json").read_text(encoding="utf-8") == DEFAULT_SBOM
    assert (remote / "release-image-digest.txt").read_text(encoding="utf-8") == DEFAULT_DIGEST_RECORD


def test_given_identical_existing_assets_then_attach_assets_skips_upload_and_deletes_nothing(attach_upload):
    existing = {"sbom.spdx.json": DEFAULT_SBOM, "release-image-digest.txt": DEFAULT_DIGEST_RECORD}
    result, calls, remote = attach_upload(existing=existing)
    assert result.returncode == 0, result.stdout + result.stderr
    assert [call[:2] for call in calls] == [["release", "view"], ["release", "download"], ["release", "download"]]
    assert not any(call[:2] == ["release", "upload"] or "delete" in " ".join(call) for call in calls)
    assert {p.name: p.read_text(encoding="utf-8") for p in remote.iterdir()} == existing


@pytest.mark.parametrize("existing", [
    {"sbom.spdx.json": "tampered\n", "release-image-digest.txt": DEFAULT_DIGEST_RECORD},
    {"release-image-digest.txt": "tampered\n"},
])
def test_given_a_differing_existing_asset_then_attach_assets_fails_without_modifying_release(attach_upload, existing):
    result, calls, remote = attach_upload(existing=existing)
    assert result.returncode != 0
    assert "refusing to overwrite published asset" in result.stdout
    assert not any(call[:2] == ["release", "upload"] for call in calls)
    assert not any("delete" in " ".join(call) for call in calls)
    assert {p.name: p.read_text(encoding="utf-8") for p in remote.iterdir()} == existing


def test_given_one_matching_existing_asset_then_attach_assets_uploads_only_the_missing_one(attach_upload):
    result, calls, remote = attach_upload(existing={"sbom.spdx.json": DEFAULT_SBOM})
    assert result.returncode == 0, result.stdout + result.stderr
    (upload_call,) = [call for call in calls if call[:2] == ["release", "upload"]]
    assert "--clobber" not in upload_call
    assert not any(arg.endswith("/sbom.spdx.json") for arg in upload_call)
    assert any(arg.endswith("/release-image-digest.txt") for arg in upload_call)
    assert (remote / "release-image-digest.txt").read_text(encoding="utf-8") == DEFAULT_DIGEST_RECORD


def test_given_prerelease_tags_then_attach_assets_matches_gate(gate, attach_upload, tmp_path):
    cases = (
        ("v2.3.0-rc-1", True),
        ("v2.3.0-alpha-1.2", True),
        ("v2.3.0-rc..1", False),
        ("v2.3.0-.rc-1", False),
        ("v2.3.0-rc.1.", False),
        ("v2.3.0-", False),
    )
    verify_run = _attach_step_run("Verify SBOM and write image digest record")
    sbom_sha = hashlib.sha256(DEFAULT_SBOM.encode("utf-8")).hexdigest()

    for idx, (tag, expected_ok) in enumerate(cases):
        assert (gate.problem(f"refs/tags/{tag}", "public", "public", False) is None) is expected_ok, tag

        dl = tmp_path / f"verify-{idx}"
        dl.mkdir()
        (dl / "image.tar").write_bytes(b"tar")
        (dl / "sbom.spdx.json").write_text(DEFAULT_SBOM, encoding="utf-8")
        verify_env = {
            **os.environ,
            "DOWNLOAD": str(dl),
            "TESTED_SBOM_SHA256": sbom_sha,
            "DIGEST": DIGEST,
            "TAG": tag,
            "IMAGE_REPO": "ghcr.io/O/R",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_SERVER_URL": "https://github.com",
        }
        verify_result = subprocess.run(["bash", "-c", verify_run], env=verify_env, capture_output=True, text=True)
        digest_file = dl / "release-image-digest.txt"
        upload_result, upload_calls, _ = attach_upload(tag=tag)
        if expected_ok:
            assert verify_result.returncode == 0, verify_result.stdout + verify_result.stderr
            assert f"ghcr.io/o/r:{tag}" in digest_file.read_text(encoding="utf-8")
            assert upload_result.returncode == 0, upload_result.stdout + upload_result.stderr
            assert any(call[:3] == ["release", "upload", tag] for call in upload_calls)
        else:
            assert verify_result.returncode != 0, tag
            assert "Invalid release tag" in verify_result.stdout
            assert not digest_file.exists()
            assert upload_result.returncode != 0, tag
            assert "Invalid release tag" in upload_result.stdout
            assert upload_calls == []
