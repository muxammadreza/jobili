#!/bin/sh
# Install pinned source-policy tools under .tools/bin/.
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# shellcheck disable=SC1091
. "${SCRIPT_DIR}/tool-versions.env"

TOOLS_BASE_URL="${TOOLS_BASE_URL:-https://github.com}"
TOOLS_DIR="${TOOLS_DIR:-${PROJECT_ROOT}/.tools/bin}"
TMP_DIR="${TMPDIR:-/tmp}/jobili-bootstrap-$$"
mkdir -p "${TOOLS_DIR}" "${TMP_DIR}"
trap 'rm -rf "${TMP_DIR}"' EXIT HUP INT TERM

log() { printf '[bootstrap] %s\n' "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

os_name() {
    value="${TOOLS_OS:-$(uname -s)}"
    case "${value}" in
        Linux|linux) printf 'linux' ;;
        Darwin|darwin) printf 'darwin' ;;
        *) die "Unsupported OS: ${value}. Only Linux and macOS are supported." ;;
    esac
}

arch_name() {
    value="${TOOLS_ARCH:-$(uname -m)}"
    case "${value}" in
        x86_64|amd64) printf 'amd64' ;;
        aarch64|arm64) printf 'arm64' ;;
        *) die "Unsupported architecture: ${value}. Only amd64/arm64 are supported." ;;
    esac
}

verify_sha256() {
    file="$1"
    expected="$2"
    if command -v sha256sum >/dev/null 2>&1; then
        actual=$(sha256sum "${file}" | awk '{print $1}')
    elif command -v shasum >/dev/null 2>&1; then
        actual=$(shasum -a 256 "${file}" | awk '{print $1}')
    else
        die "No sha256sum or shasum found"
    fi
    [ "${actual}" = "${expected}" ] || die "Checksum mismatch for ${file}: expected ${expected}, got ${actual}"
}

reports_version() {
    expected="$1"
    shift
    "$@" 2>/dev/null | awk -v expected="${expected}" '
        {
            for (i = 1; i <= NF; i++) {
                token = $i
                gsub(/[^0-9.]/, "", token)
                if (token == expected) found = 1
            }
        }
        END { exit(found ? 0 : 1) }
    '
}

download() {
    url="$1"
    destination="$2"
    log "Downloading $(basename "${destination}") ..."
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --connect-timeout 10 --max-time 300 --retry 3 --retry-delay 2 -o "${destination}" "${url}"
    elif command -v wget >/dev/null 2>&1; then
        wget -q --timeout=300 -O "${destination}" "${url}"
    else
        die "Neither curl nor wget found"
    fi
}

actionlint_checksum() {
    case "$1" in
        linux_amd64) printf '%s' '8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8' ;;
        linux_arm64) printf '%s' '325e971b6ba9bfa504672e29be93c24981eeb1c07576d730e9f7c8805afff0c6' ;;
        darwin_amd64) printf '%s' '5b44c3bc2255115c9b69e30efc0fecdf498fdb63c5d58e17084fd5f16324c644' ;;
        darwin_arm64) printf '%s' 'aba9ced2dee8d27fecca3dc7feb1a7f9a52caefa1eb46f3271ea66b6e0e6953f' ;;
        *) die "actionlint: unsupported platform $1" ;;
    esac
}

shellcheck_checksum() {
    case "$1" in
        linux_x86_64) printf '%s' '8c3be12b05d5c177a04c29e3c78ce89ac86f1595681cab149b65b97c4e227198' ;;
        linux_aarch64) printf '%s' '12b331c1d2db6b9eb13cfca64306b1b157a86eb69db83023e261eaa7e7c14588' ;;
        darwin_x86_64) printf '%s' '3c89db4edcab7cf1c27bff178882e0f6f27f7afdf54e859fa041fca10febe4c6' ;;
        darwin_aarch64) printf '%s' '56affdd8de5527894dca6dc3d7e0a99a873b0f004d7aabc30ae407d3f48b0a79' ;;
        *) die "shellcheck: unsupported platform $1" ;;
    esac
}

install_actionlint() {
    bin="${TOOLS_DIR}/actionlint"
    version="${ACTIONLINT_VERSION#v}"
    if [ -x "${bin}" ] && reports_version "${version}" "${bin}" -version; then
        log "actionlint ${ACTIONLINT_VERSION} already installed; skipping"
        return
    fi
    platform="$(os_name)_$(arch_name)"
    filename="actionlint_${version}_${platform}.tar.gz"
    archive="${TMP_DIR}/${filename}"
    download "${TOOLS_BASE_URL}/rhysd/actionlint/releases/download/${ACTIONLINT_VERSION}/${filename}" "${archive}"
    verify_sha256 "${archive}" "$(actionlint_checksum "${platform}")"
    tar -xzf "${archive}" -C "${TMP_DIR}" actionlint
    chmod 755 "${TMP_DIR}/actionlint"
    mv "${TMP_DIR}/actionlint" "${bin}"
    log "installed actionlint ${ACTIONLINT_VERSION}"
}

install_shellcheck() {
    bin="${TOOLS_DIR}/shellcheck"
    version="${SHELLCHECK_VERSION#v}"
    if [ -x "${bin}" ] && reports_version "${version}" "${bin}" --version; then
        log "shellcheck ${SHELLCHECK_VERSION} already installed; skipping"
        return
    fi
    os="$(os_name)"
    arch="$(arch_name)"
    case "${arch}" in
        amd64) asset_arch=x86_64 ;;
        arm64) asset_arch=aarch64 ;;
    esac
    platform="${os}_${asset_arch}"
    filename="shellcheck-${SHELLCHECK_VERSION}.${os}.${asset_arch}.tar.xz"
    archive="${TMP_DIR}/${filename}"
    download "${TOOLS_BASE_URL}/koalaman/shellcheck/releases/download/${SHELLCHECK_VERSION}/${filename}" "${archive}"
    verify_sha256 "${archive}" "$(shellcheck_checksum "${platform}")"
    tar -xJf "${archive}" -C "${TMP_DIR}" "shellcheck-${SHELLCHECK_VERSION}/shellcheck"
    chmod 755 "${TMP_DIR}/shellcheck-${SHELLCHECK_VERSION}/shellcheck"
    mv "${TMP_DIR}/shellcheck-${SHELLCHECK_VERSION}/shellcheck" "${bin}"
    log "installed shellcheck ${SHELLCHECK_VERSION}"
}

log "Installing source-policy tools to ${TOOLS_DIR}"
install_actionlint
install_shellcheck
log "Tool bootstrap complete"
