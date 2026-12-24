#!/usr/bin/env bash
# Push an image, sign it, attach its SBOM as a signed attestation, check both, and
# only then give it the version tag. A version tag in the registry therefore always
# means a complete, verified release, and an existing one is never overwritten.
#
#   SOURCE_IMAGE  local image to publish, e.g. claimsrag:ci
#   IMAGE_REPO    target, e.g. ghcr.io/jf1shh/claims-rag (sign in to it first)
#   VERSION       tag to publish, e.g. v2.3.0
#   BUILD_TAG     temporary tag used until the signature checks out
#   SBOM          SPDX JSON file describing SOURCE_IMAGE
#
# Signing is keyless: cosign exchanges the workflow's GitHub OIDC token for a
# short-lived certificate and records the signature in Sigstore's public log.
#   CERT_IDENTITY  the only certificate identity accepted when checking the result
# Rehearsal (.github/workflows/image.yml, every pull request) sets a throwaway key
# instead, so nothing reaches the public log:
#   REHEARSAL_KEY, REHEARSAL_PUB  cosign key pair files
#
# Called by .github/workflows/release-image.yml. Customers' side of it:
# docs/operations/verify-release-image.md.
set -euo pipefail
: "${SOURCE_IMAGE:?}" "${IMAGE_REPO:?}" "${VERSION:?}" "${BUILD_TAG:?}" "${SBOM:?}"
IMAGE_REPO="${IMAGE_REPO,,}" # registry names are lower case

if [ -n "${REHEARSAL_KEY:-}" ]; then
  : "${REHEARSAL_PUB:?}"
  no_log="$(mktemp)"
  trap 'rm -f "$no_log"' EXIT
  cosign signing-config create --out "$no_log" # names no services: no log, no timestamps
  sign=(--key "$REHEARSAL_KEY" --signing-config "$no_log")
  verify=(--key "$REHEARSAL_PUB" --rekor-threshold=0)
else
  : "${CERT_IDENTITY:?}"
  sign=()
  verify=(--certificate-identity "$CERT_IDENTITY"
    --certificate-oidc-issuer https://token.actions.githubusercontent.com)
fi

# The digest comes from what `docker push` itself reports. Asking the registry what a
# tag points to afterwards could answer with an image someone else moved there.
pushed_digest() { # print the digest in the `docker push` output given as $1
  sed -nE 's/^.*digest: (sha256:[0-9a-f]{64})( .*)?$/\1/p' <<< "$1"
}

docker tag "$SOURCE_IMAGE" "$IMAGE_REPO:$BUILD_TAG"
output="$(docker push "$IMAGE_REPO:$BUILD_TAG")"
echo "$output"
digest="$(pushed_digest "$output")"
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "error: no digest after the push: $digest" >&2; exit 1; }
image="$IMAGE_REPO@$digest"
echo "Pushed $image"

# Checked after the first push, when the repository is sure to exist, and before signing.
# Only a clear "not there" lets the publish go on; an unreachable registry must not.
if found="$(docker buildx imagetools inspect "$IMAGE_REPO:$VERSION" 2>&1)"; then
  echo "error: $IMAGE_REPO:$VERSION is already published and is never overwritten." >&2
  exit 1
elif ! grep -qiE 'not found|manifest[_ ]unknown|name[_ ]unknown' <<< "$found"; then
  echo "error: could not tell whether $IMAGE_REPO:$VERSION exists: $found" >&2
  exit 1
fi

cosign sign --yes "${sign[@]}" "$image"
cosign attest --yes "${sign[@]}" --type spdxjson --predicate "$SBOM" "$image"

cosign verify "${verify[@]}" "$image" > /dev/null
cosign verify-attestation "${verify[@]}" --type spdxjson "$image" > /dev/null

docker tag "$SOURCE_IMAGE" "$IMAGE_REPO:$VERSION"
output="$(docker push "$IMAGE_REPO:$VERSION")"
echo "$output"
tagged="$(pushed_digest "$output")"
if [ "$tagged" != "$digest" ]; then
  echo "error: $IMAGE_REPO:$VERSION is $tagged, but $digest was signed." >&2
  exit 1
fi

echo "Published, signed and verified: $IMAGE_REPO:$VERSION ($digest)"
if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "digest=$digest" >> "$GITHUB_OUTPUT"; fi
