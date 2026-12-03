#!/usr/bin/env bash
set -euo pipefail

readonly base_url=https://packages.infcraft.net
readonly keyring=/etc/apt/keyrings/storage-check-archive-keyring.gpg
readonly source_file=/etc/apt/sources.list.d/storage-check.sources

die() {
    printf 'Storage Check: %s\n' "$*" >&2
    exit 1
}

is_fingerprint() {
    [[ "$1" =~ ^([0-9A-F]{40}|[0-9A-F]{64})$ ]]
}

fingerprint_of() {
    gpg --no-options --batch --homedir "$work/gnupg" \
        --with-colons --show-keys --fingerprint -- "$1" |
        awk -F: '$1 == "pub" { primary = 1; next }
            $1 == "sub" { primary = 0 }
            $1 == "fpr" && primary { print $10; primary = 0 }'
}

write_file() {
    local input=$1 destination=$2
    if [[ -L "$destination" || ( -e "$destination" && ! -f "$destination" ) ]]; then
        die "caminho de destino inválido ($destination)."
    fi
    if cmp -s -- "$input" "$destination"; then
        chmod 0644 -- "$destination"
        return
    fi
    file_stage=$(mktemp "${destination}.XXXXXX")
    install -m 0644 -- "$input" "$file_stage"
    mv -fT -- "$file_stage" "$destination"
    file_stage=''
}

cleanup() {
    rm -f -- "$file_stage"
    rm -rf -- "$work"
}

main() {
    local expected='' package_info status version arch dependency fingerprint previous
    local -a missing=()

    if (( $# != 0 )); then
        [[ $# -eq 2 && "$1" == --fingerprint ]] || die 'uso: bash -s -- [--fingerprint FINGERPRINT]'
        expected=${2^^}
        is_fingerprint "$expected" || die 'fingerprint GPG inválido.'
    fi

    (( EUID == 0 )) || die 'execute o instalador como root no node Proxmox.'
    [[ -r /etc/os-release ]] || die 'distribuição Linux não identificada.'
    # shellcheck source=/etc/os-release
    . /etc/os-release
    [[ ${ID:-} == debian && ${VERSION_ID:-} == 13 && ${VERSION_CODENAME:-} == trixie ]] ||
        die 'o repositório exige Debian 13 (trixie).'

    package_info=$(dpkg-query -W -f='${db:Status-Status} ${Version}' pve-manager 2>/dev/null) ||
        die 'o pacote pve-manager precisa estar instalado.'
    read -r status version <<< "$package_info"
    version=${version#*:}
    [[ "$status" == installed && -n "$version" ]] &&
        dpkg --compare-versions "$version" ge '9.0' && dpkg --compare-versions "$version" lt '10~' ||
        die 'o repositório exige Proxmox VE 9.'
    arch=$(dpkg --print-architecture)
    [[ "$arch" == amd64 || "$arch" == arm64 ]] || die "arquitetura não suportada ($arch)."

    install -d -m 0755 -- "${keyring%/*}" "${source_file%/*}"
    exec 9>"${keyring%/*}/.storage-check-install.lock"
    flock 9

    for dependency in ca-certificates curl gpg; do
        if [[ $(dpkg-query -W -f='${db:Status-Status}' "$dependency" 2>/dev/null) != installed ]]; then
            missing+=("$dependency")
        fi
    done
    if (( ${#missing[@]} )); then
        apt-get -o APT::Update::Error-Mode=any update
        apt-get -y install --no-install-recommends "${missing[@]}"
    fi

    work=$(mktemp -d)
    file_stage=''
    trap cleanup EXIT
    mkdir -m 0700 -- "$work/gnupg"
    curl --proto '=https' --proto-redir '=https' --fail --silent --show-error --location \
        --connect-timeout 15 --max-time 90 --max-filesize 1048576 --retry 3 \
        --output "$work/key.asc" "$base_url/storage-check-archive-keyring.asc"

    fingerprint=$(fingerprint_of "$work/key.asc") || die 'chave pública GPG inválida.'
    is_fingerprint "$fingerprint" || die 'a chave pública deve conter uma única chave primária GPG.'
    [[ -z "$expected" || "$fingerprint" == "$expected" ]] || die 'a chave pública difere do fingerprint informado.'
    if [[ -e "$keyring" || -L "$keyring" ]]; then
        [[ -f "$keyring" && ! -L "$keyring" ]] || die "caminho de chave inválido ($keyring)."
        previous=$(fingerprint_of "$keyring") || die "chave já instalada inválida ($keyring)."
        [[ "$previous" == "$fingerprint" ]] ||
            die 'a chave publicada difere da chave instalada. Verifique a rotação com o mantenedor.'
    fi

    gpg --no-options --batch --homedir "$work/gnupg" --dearmor --output "$work/key.gpg" -- "$work/key.asc"
    cat > "$work/repo.sources" <<EOF
Types: deb
URIs: $base_url/
Suites: trixie
Components: main
Architectures: $arch
Signed-By: $keyring $fingerprint
By-Hash: force
EOF
    write_file "$work/key.gpg" "$keyring"
    write_file "$work/repo.sources" "$source_file"
    apt-get -o APT::Update::Error-Mode=any update
    printf 'Storage Check: repositório configurado. Chave GPG %s.\n' "$fingerprint"
    printf 'Para instalar ou atualizar o pacote: apt install proxmox-storage-dependencies\n'
}

main "$@"
