#!/usr/bin/env bash
# Canonical ServBay Caddy builder via xcaddy with the full ServBay plugin set.
# Matches mature macOS runtime-v2/scripts/build_package.sh build_caddy() 1:1.
#
# Usage:
#   build_caddy.sh --version 2.11.7 --os linux --arch arm64 --output /path/to/caddy
#   build_caddy.sh --version 2.11.7 --os windows --arch arm64 --output /path/to/caddy.exe
set -euo pipefail

VERSION=""
TARGET_OS=""
TARGET_ARCH=""
OUTPUT=""
GO_VERSION="${GO_VERSION:-1.26.11}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION="$2"; shift 2 ;;
    --os) TARGET_OS="$2"; shift 2 ;;
    --arch) TARGET_ARCH="$2"; shift 2 ;;
    --output) OUTPUT="$2"; shift 2 ;;
    --go-version) GO_VERSION="$2"; shift 2 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "${VERSION}" || -z "${TARGET_OS}" || -z "${TARGET_ARCH}" || -z "${OUTPUT}" ]]; then
  echo "Usage: $0 --version <ver> --os <linux|windows|darwin> --arch <x86_64|x64|amd64|arm64> --output <path>" >&2
  exit 2
fi

case "${TARGET_ARCH}" in
  x86_64|x64|amd64) GOARCH_VAL="amd64" ;;
  arm64|aarch64) GOARCH_VAL="arm64" ;;
  *) echo "Unsupported target arch: ${TARGET_ARCH}" >&2; exit 2 ;;
esac

case "${TARGET_OS}" in
  linux|windows|darwin) GOOS_VAL="${TARGET_OS}" ;;
  *) echo "Unsupported target os: ${TARGET_OS}" >&2; exit 2 ;;
esac

# Ensure Go >= 1.26 is available (download official toolchain if absent or older)
ensure_go() {
  if command -v go >/dev/null 2>&1; then
    local cur
    cur="$(go env GOVERSION 2>/dev/null || true)"
    if [[ "${cur}" =~ ^go1\.(2[6-9]|[3-9][0-9]) ]]; then
      echo "==> Using existing Go toolchain: ${cur} ($(command -v go))"
      return 0
    fi
  fi
  local host_arch
  case "$(uname -m)" in
    x86_64|amd64) host_arch="amd64" ;;
    aarch64|arm64) host_arch="arm64" ;;
    *) echo "Unsupported host arch for Go download: $(uname -m)" >&2; exit 1 ;;
  esac
  local host_os
  host_os="$(uname -s | tr '[:upper:]' '[:lower:]')"
  local go_dir="/tmp/servbay-go-${GO_VERSION}"
  if [[ ! -x "${go_dir}/go/bin/go" ]]; then
    echo "==> Downloading Go ${GO_VERSION} (${host_os}/${host_arch})..."
    rm -rf "${go_dir}" && mkdir -p "${go_dir}"
    curl -fsSL "https://go.dev/dl/go${GO_VERSION}.${host_os}-${host_arch}.tar.gz" | tar -xz -C "${go_dir}"
  fi
  export PATH="${go_dir}/go/bin:${PATH}"
  echo "==> Using downloaded Go toolchain: $(go version)"
}

unset CFLAGS CXXFLAGS CPPFLAGS LDFLAGS PKG_CONFIG_PATH LD_LIBRARY_PATH
ensure_go

export GOPATH="${GOPATH:-/tmp/servbay-gopath}"
export GOCACHE="${GOCACHE:-/tmp/servbay-gocache}"
export GOMODCACHE="${GOMODCACHE:-${GOPATH}/pkg/mod}"
export PATH="${GOPATH}/bin:${PATH}"
export GOTOOLCHAIN=local
mkdir -p "${GOPATH}/bin" "${GOCACHE}" "$(dirname "${OUTPUT}")"

echo "==> Installing xcaddy..."
go install github.com/caddyserver/xcaddy/cmd/xcaddy@latest

# github.com/caddy-dns/azure@v0.7.0 bumps its minimum Caddy requirement to v2.11.9;
# pin to v0.6.0/v0.5.0 when building older Caddy versions (e.g. 2.11.7).
AZURE_PLUGIN="github.com/caddy-dns/azure"
SECURITY_PLUGIN="github.com/greenpau/caddy-security"
if python3 -c "import sys; v=tuple(int(x) for x in sys.argv[1].split('.')[:3]); sys.exit(0 if v < (2,11,9) else 1)" "${VERSION}" 2>/dev/null; then
  AZURE_PLUGIN="github.com/caddy-dns/azure@v0.6.0"
  SECURITY_PLUGIN="github.com/greenpau/caddy-security@v1.1.43"
fi

CORAZA_PLUGIN="${CORAZA_PLUGIN:-github.com/corazawaf/coraza-caddy/v2@v2.7.0}"

echo "==> Building Caddy v${VERSION} (${GOOS_VAL}/${GOARCH_VAL}) with full ServBay plugin set (including Coraza WAF)..."
build_ok=0
for attempt in 1 2 3; do
  if CGO_ENABLED=0 GOOS="${GOOS_VAL}" GOARCH="${GOARCH_VAL}" xcaddy build "v${VERSION}" \
    --output "${OUTPUT}" \
    --with github.com/caddy-dns/cloudflare \
    --with github.com/caddy-dns/dnspod \
    --replace github.com/libdns/dnspod=github.com/naizhao/caddy-dnspod@c534e5a8a624 \
    --with github.com/caddy-dns/route53 \
    --with github.com/caddy-dns/godaddy \
    --with github.com/caddy-dns/googleclouddns \
    --with "${AZURE_PLUGIN}" \
    --with github.com/caddy-dns/alidns \
    --with github.com/caddy-dns/tencentcloud \
    --with github.com/caddy-dns/he \
    --with github.com/caddy-dns/duckdns \
    --with github.com/caddy-dns/digitalocean \
    --with github.com/caddy-dns/namecheap \
    --with github.com/caddy-dns/hetzner \
    --with github.com/caddy-dns/porkbun \
    --with github.com/caddy-dns/ovh \
    --with github.com/caddy-dns/gandi \
    --with github.com/caddy-dns/powerdns \
    --with github.com/caddy-dns/netlify \
    --with github.com/caddy-dns/linode \
    --with github.com/caddy-dns/vultr \
    --with github.com/caddy-dns/easydns \
    --with github.com/caddy-dns/dnsimple \
    --with github.com/caddy-dns/cloudns \
    --with github.com/ueffel/caddy-brotli \
    --with github.com/caddyserver/transform-encoder \
    --with github.com/caddyserver/replace-response \
    --with github.com/mholt/caddy-webdav \
    --with "${SECURITY_PLUGIN}" \
    --with github.com/mholt/caddy-dynamicdns \
    --with github.com/caddyserver/nginx-adapter \
    --with github.com/caddy-dns/namesilo \
    --with "${CORAZA_PLUGIN}"; then
    build_ok=1
    break
  fi
  echo "WARN: xcaddy build attempt ${attempt}/3 failed; retrying in 5s..." >&2
  sleep 5
done
if [[ "${build_ok}" -ne 1 ]]; then
  echo "ERROR: xcaddy build failed after 3 attempts" >&2
  exit 1
fi

chmod 0755 "${OUTPUT}"

echo "==> Verifying embedded ServBay Caddy plugins via go version -m..."
build_info="$(go version -m "${OUTPUT}")"
required_modules=(
  "github.com/caddyserver/transform-encoder"
  "github.com/ueffel/caddy-brotli"
  "github.com/caddyserver/replace-response"
  "github.com/mholt/caddy-webdav"
  "github.com/greenpau/caddy-security"
  "github.com/mholt/caddy-dynamicdns"
  "github.com/caddyserver/nginx-adapter"
  "github.com/caddy-dns/cloudflare"
  "github.com/caddy-dns/alidns"
  "github.com/caddy-dns/dnspod"
  "github.com/caddy-dns/tencentcloud"
  "github.com/caddy-dns/route53"
  "github.com/corazawaf/coraza-caddy/v2"
)
for mod in "${required_modules[@]}"; do
  if ! grep -Fq "${mod}" <<< "${build_info}"; then
    echo "ERROR: Built Caddy binary is missing required module: ${mod}" >&2
    exit 1
  fi
done

host_os_lc="$(uname -s | tr '[:upper:]' '[:lower:]')"
case "$(uname -m)" in
  x86_64|amd64) host_goarch="amd64" ;;
  aarch64|arm64) host_goarch="arm64" ;;
  *) host_goarch="" ;;
esac
if [[ "${GOOS_VAL}" == "${host_os_lc}" && "${GOARCH_VAL}" == "${host_goarch}" ]]; then
  echo "==> Running native Caddy list-modules smoke test..."
  mods="$("${OUTPUT}" list-modules)"
  for expected_id in \
    "caddy.logging.encoders.transform" \
    "http.handlers.replace_response" \
    "http.handlers.webdav" \
    "http.handlers.waf" \
    "dns.providers.cloudflare" \
    "dns.providers.alidns" \
    "dns.providers.dnspod"; do
    if ! grep -Eq "^${expected_id}([[:space:]]|$)" <<< "${mods}"; then
      echo "ERROR: Caddy list-modules missing required module id: ${expected_id}" >&2
      exit 1
    fi
  done
  echo "==> Native Caddy version: $("${OUTPUT}" version)"
fi

echo "==> Caddy v${VERSION} (${GOOS_VAL}/${GOARCH_VAL}) verified successfully at ${OUTPUT}"
