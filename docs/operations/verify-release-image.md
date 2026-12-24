# Verify a release image

Every GitHub release after v2.2.0 publishes one container image, `ghcr.io/jf1shh/claims-rag:<version>`, for `linux/amd64`. The release workflow signs the image and attaches a software bill of materials (SBOM). Check both before you deploy.

You need [cosign](https://docs.sigstore.dev/cosign/system_config/installation/) 3.x, Docker with Buildx and `jq`. If the package is private, run `docker login ghcr.io` first with a token that has `read:packages`.

## 1. Check the signature

```bash
VERSION=v2.3.0   # the release you are installing
REPO=ghcr.io/jf1shh/claims-rag
DIGEST=$(docker buildx imagetools inspect "$REPO:$VERSION" --format '{{.Manifest.Digest}}')

cosign verify "$REPO@$DIGEST" \
  --certificate-identity "https://github.com/jf1shh/claims-rag/.github/workflows/release-image.yml@refs/tags/$VERSION" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

The command exits 0 only if this repository's release workflow signed that exact image while running on that version's tag. A copy built elsewhere, an image from a pull request and another version's image all fail. To check the source commit too, add `--certificate-github-workflow-sha <commit>` with the commit shown on the release page.

There is no public key to download. The workflow gets a certificate that lasts a few minutes from [Sigstore](https://docs.sigstore.dev/about/overview/), and the signature is recorded in Sigstore's public log. The log entry shows the repository, workflow, tag, commit and image digest. It holds nothing from inside the image.

## 2. Read the SBOM

```bash
(
  set -euo pipefail
  tmp=$(mktemp claims-rag.spdx.json.XXXXXX)
  trap 'rm -f "$tmp"' EXIT

  cosign verify-attestation "$REPO@$DIGEST" --type spdxjson \
    --certificate-identity "https://github.com/jf1shh/claims-rag/.github/workflows/release-image.yml@refs/tags/$VERSION" \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com \
    | jq -e '.payload | @base64d | fromjson | .predicate' > "$tmp"
  mv "$tmp" claims-rag.spdx.json

  jq -r '.packages[] | "\(.name) \(.versionInfo // "")"' claims-rag.spdx.json | sort
)
```

The block stops with an error if the check fails, and leaves any earlier SBOM file as it was. The file is SPDX JSON and lists the Debian and Python packages in the image with their versions. Most scanners can read it, so you can check for new vulnerabilities later without pulling the image. The two machine learning models inside the image are not packages. The [model register](../governance/model-register.md) records their versions, sources and licences.

## 3. Deploy the digest you checked

Use the digest in your deployment, because a tag names whatever the registry holds today. In a Kubernetes overlay ([kubernetes.md](kubernetes.md)):

```yaml
images:
  - name: claimsrag
    newName: ghcr.io/jf1shh/claims-rag
    digest: sha256:...   # the value of $DIGEST
```

A private package also needs an `imagePullSecrets` entry on the `claimsrag` ServiceAccount. A cluster can enforce the signature check itself through an admission controller that supports Sigstore, such as Kyverno or the Sigstore policy controller. Give it the same identity and issuer as above. This repository does not ship or test a policy for one.

## What the signature does not tell you

It shows where the image came from and that nobody changed it. It does not say the software is free of vulnerabilities. The workflow refuses to publish an image with a HIGH or CRITICAL finding that has a fix, but new findings appear after a release, so keep scanning what you run.

The registry does not lock tags. The workflow never overwrites a version on purpose, but anyone with write access to the package can move or delete one. Deploy by digest.

Tags that start with `build-` are left from publishing and carry no promise. Use version tags only.
