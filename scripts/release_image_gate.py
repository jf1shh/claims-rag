"""Refuse to publish a release image that would end up with the wrong visibility.

GitHub gives a package created by a workflow the visibility of the repository, so the
first push from this public repository would create a public package, and a public
package can never be made private again. This runs before anything is built or pushed:

    RELEASE_IMAGE_VISIBILITY  what the owner chose: `private` (also when unset) or `public`

It asks the registry what is there now and stops unless pushing keeps that choice. It also
stops when the ref is not a version tag. Standard library only; run by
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

VERSION_REF = re.compile(r"refs/tags/v\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?")
GUIDE = "docs/release-checklist.md, \"The container image\""


def _get(url: str, headers: dict[str, str]) -> tuple[int, bytes]:
    try:
        request = urllib.request.Request(url, headers=headers)  # noqa: S310 - registry URL built below
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310  # nosec B310
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""


def can_read(repo: str, login: str | None, get=_get) -> bool:
    """Whether the registry lets this login (None: anyone) list the package's tags."""
    headers = {"Authorization": "Basic " + base64.b64encode(login.encode()).decode()} if login else {}
    status, body = get(f"https://ghcr.io/token?service=ghcr.io&scope=repository:{repo}:pull", headers)
    if status == 200:
        token = json.loads(body)["token"]
        status, _ = get(f"https://ghcr.io/v2/{repo}/tags/list?n=1", {"Authorization": f"Bearer {token}"})
    if status == 200:
        return True
    if status in (401, 403, 404):
        return False
    raise RuntimeError(f"ghcr.io answered {status}")


def package_state(repo: str, login: str, get=_get) -> str:
    if can_read(repo, None, get):
        return "public"
    return "private" if can_read(repo, login, get) else "missing"


def problem(ref: str, wanted: str, state: str, repository_private: bool) -> str | None:
    """Why this run must not publish, or None when it may."""
    if not VERSION_REF.fullmatch(ref):
        return f"{ref} is not a version tag like v2.3.0. Start this workflow with --ref vX.Y.Z."
    if wanted not in ("private", "public"):
        return f"RELEASE_IMAGE_VISIBILITY is {wanted!r}; it must be private or public."
    if state == "missing":
        if wanted == "private" and not repository_private:
            return ("no package this workflow can read exists yet, and creating it from this public repository "
                    "would make it public for good. Create it privately and give this repository write access, "
                    "or set RELEASE_IMAGE_VISIBILITY to public.")
        if wanted == "public" and repository_private:
            return "the package would be created private. Create it, make it public, then run this again."
        return None
    if state != wanted:
        return f"the package is {state}, but RELEASE_IMAGE_VISIBILITY asks for {wanted}."
    return None


def main() -> int:
    env = os.environ
    repo = env["GITHUB_REPOSITORY"].lower()  # registry names are lower case
    wanted = env.get("RELEASE_IMAGE_VISIBILITY", "").strip().lower() or "private"
    try:
        state = package_state(repo, f"{env['GITHUB_ACTOR']}:{env['GITHUB_TOKEN']}")
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print(f"::error::Could not read ghcr.io/{repo}: {exc}. Nothing was published.")
        return 1
    print(f"ghcr.io/{repo}: {state}; wanted: {wanted}")
    # Only a clear "true" counts as a private repository; anything else gets the stricter answer.
    why = problem(env["GITHUB_REF"], wanted, state, env.get("REPOSITORY_PRIVATE") == "true")
    if why:
        print(f"::error::Nothing was published: {why} See {GUIDE}.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
