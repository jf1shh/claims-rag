"""Refuse to publish a release image that would end up with the wrong visibility.

GitHub gives a package created by a workflow the visibility of the repository, so the
first push from this public repository would create a public package, and a public
package can never be made private again. This runs before anything is built, and again
right before anything is pushed:

    RELEASE_IMAGE_VISIBILITY  what the owner chose: `private` (also when unset) or `public`

A public repository can only publish a public image: the built image travels between jobs
as an Actions artifact, which any signed-in GitHub user can download. It asks the registry
what is there now and stops unless pushing keeps that choice. It also stops when the ref is
not a version tag or has no published GitHub release. Standard library only; run by
.github/workflows/release-image.yml.
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.request

VERSION_REF = re.compile(r"refs/tags/v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?", re.ASCII)
MAX_TAG_LENGTH = 128  # Docker's limit for an image tag
GUIDE = "docs/release-checklist.md, \"The container image\""


def _get(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
    try:
        request = urllib.request.Request(url, headers=headers)  # noqa: S310 - registry URL built below
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310  # nosec B310
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def can_read(repo: str, login: str | None, get=_get) -> bool:
    """Whether the registry lets this login (None: anyone) list the package's tags.

    A refused login is an error, not a missing package: only 404 at the tags endpoint means that."""
    headers = {"Authorization": "Basic " + base64.b64encode(login.encode()).decode()} if login else {}
    status, body = get(f"https://ghcr.io/token?service=ghcr.io&scope=repository:{repo}:pull", headers)
    if status in (401, 403):
        if login is None:
            return False  # not public
        raise RuntimeError(f"ghcr.io refused this workflow's token ({status}); give the repository access "
                           "to the package")
    if status != 200:
        raise RuntimeError(f"ghcr.io token endpoint answered {status}")
    token = json.loads(body)["token"]
    status, _ = get(f"https://ghcr.io/v2/{repo}/tags/list?n=1", {"Authorization": f"Bearer {token}"})
    if status == 200:
        return True
    if status in (401, 403):
        if login is None:
            return False  # not public
        raise RuntimeError(f"ghcr.io refused this workflow's token ({status}); give the repository access "
                           "to the package")
    if status == 404:
        return False
    raise RuntimeError(f"ghcr.io answered {status}")


def package_state(repo: str, login: str, get=_get) -> str:
    if can_read(repo, None, get):
        return "public"
    return "private" if can_read(repo, login, get) else "missing"


def problem(ref: str, wanted: str, state: str, repository_private: bool) -> str | None:
    """Why this run must not publish, or None when it may."""
    tag = ref.removeprefix("refs/tags/")
    if not VERSION_REF.fullmatch(ref):
        return f"{ref} is not a version tag like v2.3.0. Start this workflow with --ref vX.Y.Z."
    if len(tag) > MAX_TAG_LENGTH:
        return f"the version tag is longer than {MAX_TAG_LENGTH} characters, Docker's limit."
    if wanted not in ("private", "public"):
        return f"RELEASE_IMAGE_VISIBILITY is {wanted!r}; it must be private or public."
    if wanted == "private" and not repository_private:
        return ("a private image cannot be built from a public repository: it is handed between jobs as a GitHub "
                "Actions artifact, which any signed-in GitHub user can download. Set RELEASE_IMAGE_VISIBILITY "
                "to public, or publish from a private repository.")
    if state == "missing":
        if wanted == "public" and repository_private:
            return "the package would be created private. Create it, make it public, then run this again."
        return None
    if state != wanted:
        return f"the package is {state}, but RELEASE_IMAGE_VISIBILITY asks for {wanted}."
    return None


def release_problem(repo: str, version: str, token: str, get=_get) -> str | None:
    """Why the tag does not count as released, or None when a published release exists."""
    status, body = get(f"https://api.github.com/repos/{repo}/releases/tags/{version}",
                       {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    if status == 404:
        return f"there is no published GitHub release for {version}."
    if status != 200:
        return f"GitHub answered {status} when asked for the release {version}."
    release = json.loads(body)
    if not isinstance(release, dict) or release.get("draft") is not False:
        return f"the GitHub release {version} is not published (it is a draft)."
    return None


def main(get=_get) -> int:
    env = os.environ
    repo = env["GITHUB_REPOSITORY"].lower()  # registry names are lower case
    wanted = env.get("RELEASE_IMAGE_VISIBILITY", "").strip().lower() or "private"
    try:
        state = package_state(repo, f"{env['GITHUB_ACTOR']}:{env['GITHUB_TOKEN']}", get)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print(f"::error::Could not read ghcr.io/{repo}: {exc}. Nothing was published.")
        return 1
    print(f"ghcr.io/{repo}: {state}; wanted: {wanted}")
    # Only a clear "true" counts as a private repository; anything else gets the stricter answer.
    why = problem(env["GITHUB_REF"], wanted, state, env.get("REPOSITORY_PRIVATE") == "true")
    if not why:
        version = env["GITHUB_REF"].removeprefix("refs/tags/")
        try:
            why = release_problem(env["GITHUB_REPOSITORY"], version, env["GITHUB_TOKEN"], get)
        except (OSError, ValueError) as exc:
            why = f"could not check the GitHub release {version}: {exc}."
    if why:
        print(f"::error::Nothing was published: {why} See {GUIDE}.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
