#!/usr/bin/env bash
set -euo pipefail

: "${PACKAGE_TAG:?Missing release tag}"
: "${GITHUB_REPOSITORY:?Missing GitHub repository}"
deb=proxmox-storage-dependencies.deb

if [[ ! $PACKAGE_TAG =~ ^v[0-9][0-9A-Za-z.+~-]*$ ]]; then
    printf 'Invalid package release tag: %s\n' "$PACKAGE_TAG" >&2
    exit 1
fi

draft=$(gh release view "$PACKAGE_TAG" --repo "$GITHUB_REPOSITORY" --json isDraft --jq .isDraft)
if [[ $draft != false ]]; then
    printf 'Publish the GitHub release %s before deploying its assets to APT.\n' "$PACKAGE_TAG" >&2
    exit 1
fi

mkdir -p dist
gh release download "$PACKAGE_TAG" --repo "$GITHUB_REPOSITORY" \
    --pattern "$deb" --pattern SHA256SUMS --dir dist

manifest=$(< dist/SHA256SUMS)
if [[ ! $manifest =~ ^([0-9a-f]{64})[[:blank:]]+proxmox-storage-dependencies\.deb$ ]]; then
    printf 'SHA256SUMS must identify exactly the Storage Check Debian package.\n' >&2
    exit 1
fi
(cd dist && printf '%s  %s\n' "${BASH_REMATCH[1]}" "$deb" | sha256sum --check --strict)

version=$(dpkg-deb --field "dist/$deb" Version)
if [[ $PACKAGE_TAG != "v$version" ]]; then
    printf 'Tag %s does not match the Debian package version %s.\n' "$PACKAGE_TAG" "$version" >&2
    exit 1
fi
