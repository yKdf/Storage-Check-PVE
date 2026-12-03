#!/usr/bin/env bash
set -euo pipefail

: "${PACKAGE_TAG:?Missing release tag}"
: "${GITHUB_REPOSITORY:?Missing GitHub repository}"
deb=dist/proxmox-storage-dependencies.deb
sums=dist/SHA256SUMS
(cd dist && sha256sum --check --strict SHA256SUMS)

version=$(dpkg-deb --field "$deb" Version)
if [[ ! $PACKAGE_TAG =~ ^v[0-9][0-9A-Za-z.+~-]*$ || $PACKAGE_TAG != "v$version" ]]; then
    printf 'Tag %s does not match the Debian package version %s.\n' "$PACKAGE_TAG" "$version" >&2
    exit 1
fi

tag_commit=$(gh api "repos/$GITHUB_REPOSITORY/commits/tags/$PACKAGE_TAG" --jq .sha)
if [[ $tag_commit != "$(git rev-parse HEAD)" ]]; then
    printf 'Tag %s no longer matches the commit that was built.\n' "$PACKAGE_TAG" >&2
    exit 1
fi

if ! release=$(gh release view "$PACKAGE_TAG" --repo "$GITHUB_REPOSITORY" --json assets,isDraft); then
    gh release create "$PACKAGE_TAG" "$deb" "$sums" --repo "$GITHUB_REPOSITORY" \
        --verify-tag --generate-notes --title "Storage Check $PACKAGE_TAG"
    exit 0
fi

downloaded=$(mktemp -d)
trap 'rm -rf -- "$downloaded"' EXIT
missing_assets=()
for asset in "$deb" "$sums"; do
    name=${asset##*/}
    if jq -e --arg name "$name" 'any(.assets[]; .name == $name)' <<< "$release" >/dev/null; then
        gh release download "$PACKAGE_TAG" --repo "$GITHUB_REPOSITORY" --pattern "$name" --dir "$downloaded"
        if ! cmp -s -- "$asset" "$downloaded/$name"; then
            printf 'Release %s already contains different content for %s. Use a new package version.\n' "$PACKAGE_TAG" "$name" >&2
            exit 1
        fi
    else
        missing_assets+=("$asset")
    fi
done

if (( ${#missing_assets[@]} )); then
    gh release upload "$PACKAGE_TAG" "${missing_assets[@]}" --repo "$GITHUB_REPOSITORY"
fi

if jq -e '.isDraft' <<< "$release" >/dev/null; then
    gh release edit "$PACKAGE_TAG" --repo "$GITHUB_REPOSITORY" --draft=false
fi
