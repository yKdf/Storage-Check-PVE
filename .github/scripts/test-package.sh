#!/usr/bin/env bash
set -euo pipefail

fixtures=$(mktemp -d)
trap 'rm -rf -- "$fixtures"' EXIT
vendor_repo=https://download.proxmox.com/debian/pve/dists/trixie/pve-no-subscription/binary-amd64

while read -r checksum filename; do
    curl --fail --silent --show-error --location --retry 3 --proto '=https' --proto-redir '=https' \
        "$vendor_repo/$filename" --output "$fixtures/$filename"
    printf '%s  %s\n' "$checksum" "$fixtures/$filename" | sha256sum --check --status
    dpkg-deb --extract "$fixtures/$filename" "$fixtures/extracted"
done <<'FIXTURES'
0933ac46c734442d7f1c3ca69c7623b20c6dc94765224fa85747fdd4e31f9a6a pve-manager_9.2.28_all.deb
fbedb5765a53b84dc32acfd200bb76bebc79b54aa2bd0f7aeef61cbb0cd62eb8 libjs-extjs_7.0.0-9_all.deb
488fcb6b0f2c98ae5d4f369e0b0a33b28a448b2e3f9fb5afe34e74b09feb1533 proxmox-widget-toolkit_5.2.17_all.deb
FIXTURES

mkdir "$fixtures/web"
for filename in ext-all.js charts.js proxmoxlib.js pvemanagerlib.js; do
    asset=$(find "$fixtures/extracted" -type f -name "$filename" -print -quit)
    cp -- "${asset:?Missing $filename in Proxmox test fixtures}" "$fixtures/web/$filename"
done

export PVE_MANAGER_DEBS="$fixtures/pve-manager_9.2.28_all.deb"
export PVE_TEST_WEB_ASSETS="$fixtures/web"
PVE_TEST_BROWSER=$(command -v google-chrome)
export PVE_TEST_BROWSER

node --check web/storage-dependencies.js
make test
make deb

deb=dist/proxmox-storage-dependencies.deb
[[ $(dpkg-deb --field "$deb" Package) == proxmox-storage-dependencies ]]
[[ $(dpkg-deb --field "$deb" Architecture) == all ]]
version=$(dpkg-deb --field "$deb" Version)
dpkg --validate-version "$version"
if [[ -n ${PACKAGE_TAG:-} && $PACKAGE_TAG != "v$version" ]]; then
    printf 'Tag %s does not match the Debian package version %s.\n' "$PACKAGE_TAG" "$version" >&2
    exit 1
fi

(cd dist && sha256sum proxmox-storage-dependencies.deb > SHA256SUMS)
