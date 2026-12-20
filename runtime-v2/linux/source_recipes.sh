#!/usr/bin/env bash
# ServBay Linux v2 Source Package Build Recipes (Rocky Linux 8 / glibc 2.28 baseline)
#
# Builds compiled Linux services against the pinned ServBay Linux Runtime + Devlib v2
# base installed under SERVBAY_ROOT (default /opt/servbay), installs into STAGED_ROOT,
# strips debug symbols BEFORE rewriting DT_RUNPATH to pure $ORIGIN relative paths, and
# leaves a clean staged tree ready for runtime-v2/linux/build_linux_pkg.py.
set -euo pipefail

PKG="${1:?usage: source_recipes.sh <package> <version> <src_dir> <staged_root>}"
VERSION="${2:?usage: source_recipes.sh <package> <version> <src_dir> <staged_root>}"
SRC_DIR="$(cd "${3:?}" && pwd)"
STAGED_ROOT="$(mkdir -p "${4:?}" && cd "$4" && pwd)"

SERVBAY_ROOT="${SERVBAY_ROOT:-/opt/servbay}"
if [[ -d "${SERVBAY_ROOT}/packages/common" ]]; then
  COMMON="${SERVBAY_ROOT}/packages/common"
else
  COMMON="${SERVBAY_ROOT}/package/common"
fi
OPENSSL_PREFIX="${COMMON}/openssl/3.5"
JOBS="${JOBS:-$(nproc)}"

export PATH="${COMMON}/bin:${OPENSSL_PREFIX}/bin:${PATH}"
export LD_LIBRARY_PATH="${OPENSSL_PREFIX}/lib:${COMMON}/lib${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"
export PKG_CONFIG_PATH="${OPENSSL_PREFIX}/lib/pkgconfig:${COMMON}/lib/pkgconfig"
export CPPFLAGS="-I${COMMON}/include -I${OPENSSL_PREFIX}/include"
export CFLAGS="-O2 -fPIC ${CPPFLAGS}"
export CXXFLAGS="-O2 -fPIC ${CPPFLAGS}"
export LDFLAGS="-L${COMMON}/lib -L${OPENSSL_PREFIX}/lib -Wl,-rpath-link,${COMMON}/lib -Wl,-rpath-link,${OPENSSL_PREFIX}/lib -Wl,--disable-new-dtags"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

# Resolve canonical package_root from package_layout.py (single source of truth)
PACKAGE_ROOT="$(python3 - "${REPO_ROOT}" "${PKG}" "${VERSION}" <<'PY'
import importlib.util, sys
from pathlib import Path
root, pkg, ver = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
spec = importlib.util.spec_from_file_location("pl", root / "runtime/ci/package_layout.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
print(mod.package_layout(pkg, ver, os="linux", arch="x86_64")["package_root"])
PY
)"
DEST="${STAGED_ROOT}/${PACKAGE_ROOT}"
mkdir -p "${DEST}"

echo "==> Building Linux v2 source package: ${PKG} ${VERSION} -> ${DEST} (jobs=${JOBS})"

# Strip debug symbols BEFORE patchelf --set-rpath (critical aarch64 invariant)
strip_and_rewrite_origin() {
  local target_tree="$1"
  python3 - "${STAGED_ROOT}" "${target_tree}" <<'PY'
import os, posixpath, struct, subprocess, sys
from pathlib import Path

staged_pkg_root = Path(sys.argv[1]).resolve()
scan_root = Path(sys.argv[2]).resolve()
common_lib = staged_pkg_root / "common" / "lib"
openssl_lib = staged_pkg_root / "common" / "openssl" / "3.5" / "lib"

def is_dyn_elf(p):
    try:
        hdr = p.open("rb").read(20)
        return len(hdr) >= 20 and hdr[:4] == b"\x7fELF" and hdr[4] == 2 and hdr[5] == 1 and struct.unpack_from("<H", hdr, 16)[0] in (2, 3)
    except OSError:
        return False

def has_dynamic(p):
    r = subprocess.run(["readelf", "-l", str(p)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
    return r.returncode == 0 and "DYNAMIC" in r.stdout

def rel_origin(from_dir, to_dir):
    rel = posixpath.relpath(str(to_dir), str(from_dir))
    return "$ORIGIN" if rel == "." else "$ORIGIN/" + rel

count = 0
for dirpath, _, names in os.walk(str(scan_root)):
    for name in sorted(names):
        p = Path(dirpath) / name
        if p.is_symlink() or not p.is_file() or not is_dyn_elf(p):
            continue
        mode = p.stat().st_mode
        if not (mode & 0o200):
            os.chmod(str(p), mode | 0o200)
        subprocess.run(["strip", "--strip-unneeded", str(p)], stderr=subprocess.DEVNULL)
        if has_dynamic(p):
            cands = []
            if ".so" in p.name:
                cands.append("$ORIGIN")
            for sub in ("lib", "lib/private", "lib/mysqlrouter", "lib/mysqlrouter/private", "lib64"):
                sub_dir = scan_root / sub
                if sub_dir.is_dir():
                    cands.append(rel_origin(p.parent, sub_dir))
            rel_common = rel_origin(p.parent, common_lib)
            rel_openssl = rel_origin(p.parent, openssl_lib)
            cands.append(rel_common)
            cands.append(rel_openssl)
            # Also include one extra parent level so binaries installed under a
            # 4-level versioned layout (/opt/servbay/package/<pkg>/<series>/<ver>/bin)
            # resolve common/lib & openssl/3.5/lib via $ORIGIN just like 3-level v2 layout.
            if rel_common.startswith("$ORIGIN/"):
                cands.append("$ORIGIN/../" + rel_common[len("$ORIGIN/"):])
            if rel_openssl.startswith("$ORIGIN/"):
                cands.append("$ORIGIN/../" + rel_openssl[len("$ORIGIN/"):])
            ordered = list(dict.fromkeys(cands))
            # Use --force-rpath (DT_RPATH, takes precedence over LD_LIBRARY_PATH) so
            # package-private libraries (e.g. MySQL 8.4/9.x abseil/protobuf, PG libpq)
            # can NEVER be shadowed even if a legacy caller sets LD_LIBRARY_PATH=common/lib.
            r = subprocess.run(["patchelf", "--force-rpath", "--set-rpath", ":".join(ordered), str(p)], stderr=subprocess.PIPE, universal_newlines=True)
            if r.returncode != 0:
                if "SHT_NOTE" in (r.stderr or ""):
                    subprocess.run(["objcopy", "--remove-section=.note.gnu.property", str(p)], stderr=subprocess.DEVNULL)
                    subprocess.run(["patchelf", "--force-rpath", "--set-rpath", ":".join(ordered), str(p)], check=True)
                else:
                    raise subprocess.CalledProcessError(r.returncode, r.args, stderr=r.stderr)
            count += 1
        if not (mode & 0o200):
            os.chmod(str(p), mode)
print(f"Stripped & rewrote DT_RPATH on {count} ELF binaries under {scan_root}")
PY
}

# Pinned WAF dependency versions & SHA256 checksums (verified against upstream releases)
WAF_YAJL_VERSION="2.1.0"
WAF_YAJL_URL="https://github.com/lloyd/yajl/archive/refs/tags/${WAF_YAJL_VERSION}.tar.gz"
WAF_YAJL_SHA256="3fb73364a5a30efe615046d07e6db9d09fd2b41c763c5f7d3bfb121cd5c5ac5a"

WAF_MODSEC_V3_VERSION="3.0.18"
WAF_MODSEC_V3_URL="https://github.com/owasp-modsecurity/ModSecurity/releases/download/v${WAF_MODSEC_V3_VERSION}/modsecurity-v${WAF_MODSEC_V3_VERSION}.tar.gz"
WAF_MODSEC_V3_SHA256="971e764a456c5b8da431026cfc7bd879d972e25d446e199920722433bdf3f920"

WAF_MODSEC_NGINX_VERSION="1.0.5"
WAF_MODSEC_NGINX_URL="https://github.com/owasp-modsecurity/ModSecurity-nginx/releases/download/v${WAF_MODSEC_NGINX_VERSION}/ModSecurity-nginx-v${WAF_MODSEC_NGINX_VERSION}.tar.gz"
WAF_MODSEC_NGINX_SHA256="eb603f1e30c54121ce8eeb26c2d398e4d94f020a0a19cfbe77434fa95e22dd23"

WAF_MODSEC_V2_VERSION="2.9.16"
WAF_MODSEC_V2_URL="https://github.com/owasp-modsecurity/ModSecurity/releases/download/v${WAF_MODSEC_V2_VERSION}/modsecurity-v${WAF_MODSEC_V2_VERSION}.tar.gz"
WAF_MODSEC_V2_SHA256="e0b798bbbeaf301dc1731e584cafb74305995eb5e161214a8837681c3a7ea698"

fetch_verified_tarball() {
  local url="$1"
  local sha256="$2"
  local out="$3"
  curl -fsSL --retry 3 --retry-all-errors "${url}" -o "${out}"
  echo "${sha256}  ${out}" | sha256sum -c -
}

# Build static -fPIC libyajl.a + pkg-config metadata so ModSecurity v3/v2
# get full JSON body parsing with zero extra runtime .so dependencies.
build_static_yajl() {
  local prefix="$1"
  local work
  work="$(mktemp -d /tmp/servbay-yajl-XXXXXX)"
  (
    cd "${work}"
    fetch_verified_tarball "${WAF_YAJL_URL}" "${WAF_YAJL_SHA256}" "yajl.tar.gz"
    tar -xzf "yajl.tar.gz"
    cd "yajl-${WAF_YAJL_VERSION}"
    mkdir -p "${prefix}/include/yajl" "${prefix}/lib/pkgconfig"
    cp src/api/*.h "${prefix}/include/yajl/"
    sed -e 's/\${YAJL_MAJOR}/2/g; s/\${YAJL_MINOR}/1/g; s/\${YAJL_MICRO}/0/g' \
      src/api/yajl_version.h.cmake > "${prefix}/include/yajl/yajl_version.h"
    "${CC:-gcc}" -O2 -fPIC -I"${prefix}/include" -Isrc -c src/*.c
    ar rcs "${prefix}/lib/libyajl.a" ./*.o
    cat > "${prefix}/lib/pkgconfig/yajl.pc" <<EOF
prefix=${prefix}
exec_prefix=\${prefix}
libdir=\${prefix}/lib
includedir=\${prefix}/include

Name: yajl
Description: Yet Another JSON Library
Version: ${WAF_YAJL_VERSION}
Libs: -L\${libdir} -lyajl
Cflags: -I\${includedir}
EOF
  )
  rm -rf "${work}"
}

# Build OWASP libmodsecurity v3 shared library linking ServBay common pcre2/libxml2/curl + static yajl.
build_libmodsecurity() {
  local prefix="$1"
  local yajl_prefix="/tmp/servbay-waf-yajl"
  rm -rf "${yajl_prefix}"
  build_static_yajl "${yajl_prefix}"

  local work
  work="$(mktemp -d /tmp/servbay-libmodsec-XXXXXX)"
  (
    cd "${work}"
    fetch_verified_tarball "${WAF_MODSEC_V3_URL}" "${WAF_MODSEC_V3_SHA256}" "modsecurity-v3.tar.gz"
    tar -xzf "modsecurity-v3.tar.gz"
    cd "modsecurity-v${WAF_MODSEC_V3_VERSION}"
    local pc_path="${yajl_prefix}/lib/pkgconfig:${COMMON}/lib/pkgconfig:${OPENSSL_PREFIX}/lib/pkgconfig"
    env \
      PKG_CONFIG_LIBDIR="${pc_path}" \
      PKG_CONFIG_PATH="${pc_path}" \
      CPPFLAGS="-I${yajl_prefix}/include ${CPPFLAGS}" \
      LDFLAGS="-L${yajl_prefix}/lib ${LDFLAGS}" \
      ./configure \
        --prefix="${prefix}" \
        --enable-shared \
        --disable-static \
        --disable-examples \
        --disable-doxygen-doc \
        --disable-parser-generation \
        --without-geoip \
        --without-maxmind \
        --without-lmdb \
        --without-ssdeep \
        --without-lua \
        --without-pcre \
        --with-yajl="${yajl_prefix}" \
        --with-pcre2="${COMMON}" \
        --with-libxml="${COMMON}" \
        --with-curl="${COMMON}"
    make -C others -j"${JOBS}"
    make -C src -j"${JOBS}"
    make -C src install
    rm -f "${prefix}"/lib/*.la
  )
  rm -rf "${work}" "${yajl_prefix}"
}

build_nginx() {
  local modsec_prefix="/tmp/servbay-libmodsecurity"
  local modsec_nginx_work="/tmp/servbay-modsec-nginx"
  rm -rf "${modsec_prefix}" "${modsec_nginx_work}"
  echo "==> Building libmodsecurity v${WAF_MODSEC_V3_VERSION} for Nginx WAF..."
  build_libmodsecurity "${modsec_prefix}"

  mkdir -p "${modsec_nginx_work}"
  (
    cd "${modsec_nginx_work}"
    fetch_verified_tarball "${WAF_MODSEC_NGINX_URL}" "${WAF_MODSEC_NGINX_SHA256}" "modsec-nginx.tar.gz"
    tar -xzf "modsec-nginx.tar.gz"
  )
  local modsec_nginx_dir="${modsec_nginx_work}/ModSecurity-nginx-v${WAF_MODSEC_NGINX_VERSION}"

  cd "${SRC_DIR}"
  env \
    MODSECURITY_INC="${modsec_prefix}/include" \
    MODSECURITY_LIB="${modsec_prefix}/lib" \
    NGX_IGNORE_RPATH=YES \
    LD_LIBRARY_PATH="${modsec_prefix}/lib:${LD_LIBRARY_PATH}" \
    ./configure \
      --prefix="${DEST}" \
      --conf-path="${SERVBAY_ROOT}/etc/nginx/nginx.conf" \
      --pid-path="${SERVBAY_ROOT}/tmp/pids/nginx.pid" \
      --lock-path="${SERVBAY_ROOT}/tmp/nginx.lock" \
      --http-log-path="${SERVBAY_ROOT}/log/nginx/access.log" \
      --error-log-path="${SERVBAY_ROOT}/log/nginx/error.log" \
      --http-client-body-temp-path="${SERVBAY_ROOT}/tmp/nginx/client_body_temp" \
      --http-proxy-temp-path="${SERVBAY_ROOT}/tmp/nginx/proxy_temp" \
      --http-fastcgi-temp-path="${SERVBAY_ROOT}/tmp/nginx/fastcgi_temp" \
      --http-uwsgi-temp-path="${SERVBAY_ROOT}/tmp/nginx/uwsgi_temp" \
      --http-scgi-temp-path="${SERVBAY_ROOT}/tmp/nginx/scgi_temp" \
      --with-compat \
      --with-http_addition_module \
      --with-http_auth_request_module \
      --with-http_dav_module \
      --with-http_degradation_module \
      --with-http_flv_module \
      --with-http_gunzip_module \
      --with-http_gzip_static_module \
      --with-http_mp4_module \
      --with-http_random_index_module \
      --with-http_realip_module \
      --with-http_secure_link_module \
      --with-http_slice_module \
      --with-http_ssl_module \
      --with-http_stub_status_module \
      --with-http_sub_module \
      --with-http_v2_module \
      --with-http_v3_module \
      --with-mail \
      --with-mail_ssl_module \
      --with-pcre \
      --with-pcre-jit \
      --with-stream \
      --with-stream_realip_module \
      --with-stream_ssl_module \
      --with-stream_ssl_preread_module \
      --with-threads \
      --add-dynamic-module="${modsec_nginx_dir}" \
      --with-cc-opt="${CFLAGS}" \
      --with-ld-opt="${LDFLAGS} -Wl,-rpath-link,${modsec_prefix}/lib"
  make -j"${JOBS}"
  # /opt/servbay is mounted :ro in CI containers; install via DESTDIR so nginx's
  # compiled-in /opt/servbay/{etc,log,tmp} paths stay intact without writing to :ro mount.
  local ng_stage="/tmp/servbay-nginx-install"
  rm -rf "${ng_stage}"
  make DESTDIR="${ng_stage}" install
  cp -a "${ng_stage}${DEST}/." "${DEST}/"
  if [[ -d "${ng_stage}${SERVBAY_ROOT}/etc/nginx" ]]; then
    mkdir -p "${DEST}/conf"
    cp -a "${ng_stage}${SERVBAY_ROOT}/etc/nginx/." "${DEST}/conf/"
  fi
  mkdir -p "${DEST}/modules" "${DEST}/lib"
  install -m 0755 objs/ngx_http_modsecurity_module.so "${DEST}/modules/ngx_http_modsecurity_module.so"
  cp -a "${modsec_prefix}"/lib/libmodsecurity.so* "${DEST}/lib/"
  rm -rf "${ng_stage}" "${modsec_prefix}" "${modsec_nginx_work}"
  test -f "${DEST}/modules/ngx_http_modsecurity_module.so"
  test -e "${DEST}/lib/libmodsecurity.so.3"
}

build_redis() {
  cd "${SRC_DIR}"
  # Keep Redis's own bundled jemalloc/hiredis include order (do not shadow with COMMON/include)
  # and pass BUILD_TLS=yes + OPENSSL_PREFIX consistently to both build and install.
  (
    unset CPPFLAGS CFLAGS CXXFLAGS LDFLAGS
    make -j"${JOBS}" BUILD_TLS=yes USE_SYSTEMD=no OPENSSL_PREFIX="${OPENSSL_PREFIX}" \
      REDIS_LDFLAGS="-Wl,-rpath-link,${OPENSSL_PREFIX}/lib -Wl,--enable-new-dtags"
    make PREFIX="${DEST}" BUILD_TLS=yes USE_SYSTEMD=no OPENSSL_PREFIX="${OPENSSL_PREFIX}" install
  )
}

build_memcached() {
  cd "${SRC_DIR}"
  ./configure \
    --prefix="${DEST}" \
    --enable-tls \
    --with-libevent="${COMMON}" \
    --with-libssl="${OPENSSL_PREFIX}"
  make -j"${JOBS}"
  make install
}

build_git() {
  cd "${SRC_DIR}"
  [[ -x ./configure ]] || make configure
  ./configure \
    --prefix="${DEST}" \
    --with-openssl="${OPENSSL_PREFIX}" \
    --with-curl="${COMMON}" \
    --with-expat="${COMMON}" \
    --with-zlib="${COMMON}" \
    --with-libpcre2="${COMMON}" \
    --without-tcltk
  make -j"${JOBS}" RUNTIME_PREFIX=YesPlease gitexecdir=libexec/git-core template_dir=share/git-core/templates NO_GETTEXT=1 NO_RUST=1
  make RUNTIME_PREFIX=YesPlease gitexecdir=libexec/git-core template_dir=share/git-core/templates NO_GETTEXT=1 NO_RUST=1 install
}

# Prepare isolated Rocky 8 OpenSSL 1.1.1k prefix (headers + libs only, NO /usr/lib64 pollution)
# for legacy runtimes (Python 2.7/3.5-3.8, Ruby 2.4-3.0, PHP 5.3-5.6) verified on Rocky 8 UTM.
prepare_ssl11_prefix() {
  local ssl11="/tmp/servbay-ssl11-prefix"
  rm -rf "${ssl11}" && mkdir -p "${ssl11}/include" "${ssl11}/lib"
  cp -a /usr/include/openssl "${ssl11}/include/"
  cp -L /usr/lib64/libssl.so.1.1 /usr/lib64/libcrypto.so.1.1 "${ssl11}/lib/"
  ln -sf libssl.so.1.1 "${ssl11}/lib/libssl.so"
  ln -sf libcrypto.so.1.1 "${ssl11}/lib/libcrypto.so"
  echo "${ssl11}"
}

build_python() {
  cd "${SRC_DIR}"
  local series
  series="$(echo "${VERSION}" | awk -F. '{print $1"."$2}')"
  if [[ -f "Modules/getpath.py" ]]; then
    python3 - "Modules/getpath.py" <<'GETPATH_PY'
import sys
from pathlib import Path
p = Path(sys.argv[1])
s = p.read_text()
needle = "        if not exec_prefix and executable_dir:"
fix = (
    "        if not exec_prefix and prefix and isdir(joinpath(prefix, PLATSTDLIB_LANDMARK)):\n"
    "            exec_prefix = prefix\n"
    "        if not exec_prefix and real_executable_dir:\n"
    "            exec_prefix = search_up(real_executable_dir, PLATSTDLIB_LANDMARK, test=isdir)\n"
)
if fix not in s and needle in s:
    p.write_text(s.replace(needle, fix + needle, 1))
    print("Patched Modules/getpath.py for symlink-safe exec_prefix resolution")
GETPATH_PY
  fi
  case "${series}" in
    2.7|3.5|3.6|3.7|3.8)
      local ssl11
      ssl11="$(prepare_ssl11_prefix)"
      (
        # Legacy CPython 2.7/3.5/3.6 hits GCC 12 make-install SIGSEGV (Error 139);
        # use Rocky 8's native GCC 8.5 (/usr/bin/gcc) verified on Rocky 8 UTM.
        if [[ "${series}" == "2.7" || "${series}" == "3.5" || "${series}" == "3.6" ]]; then
          export CC=/usr/bin/gcc CXX=/usr/bin/g++
        fi
        export CPPFLAGS="-I${ssl11}/include -I${COMMON}/include -DNCURSES_OPAQUE=0"
        export CFLAGS="-O2 -fPIC -Wno-error=implicit-function-declaration -Wno-error=incompatible-pointer-types ${CPPFLAGS}"
        export LDFLAGS="-L${ssl11}/lib -L${COMMON}/lib -Wl,-rpath-link,${ssl11}/lib -Wl,-rpath-link,${COMMON}/lib -Wl,--enable-new-dtags"
        export PKG_CONFIG_PATH="${COMMON}/lib/pkgconfig"
        export LD_LIBRARY_PATH="${ssl11}/lib:${COMMON}/lib"
        local ssl_arg=()
        [[ "${series}" != "2.7" ]] && ssl_arg+=(--with-openssl="${ssl11}")
        LIBS="-ltinfow ${LIBS:-}" ./configure \
          --prefix="${DEST}" \
          --enable-shared \
          "${ssl_arg[@]}" \
          --with-system-ffi \
          --with-system-expat \
          --with-ensurepip=install
        make -j"${JOBS}"
        make install
        cp -L "${ssl11}/lib/libssl.so.1.1" "${ssl11}/lib/libcrypto.so.1.1" "${DEST}/lib/"
        chmod 0755 "${DEST}/lib/libssl.so.1.1" "${DEST}/lib/libcrypto.so.1.1"
      )
      ;;
    *)
      # Link -ltinfow so Modules/readline*.so resolves libreadline.so.8 termcap symbols via Devlib
      LIBS="-ltinfow ${LIBS:-}" ./configure \
        --prefix="${DEST}" \
        --enable-shared \
        --with-openssl="${OPENSSL_PREFIX}" \
        --with-system-ffi \
        --with-system-expat \
        --with-ensurepip=install
      make -j"${JOBS}"
      make install
      ;;
  esac
}

build_ruby() {
  local series
  series="$(echo "${VERSION}" | awk -F. '{print $1"."$2}')"
  local yaml_tmp
  yaml_tmp="$(mktemp -d)"
  (
    cd "${yaml_tmp}"
    curl -fsSL "https://github.com/yaml/libyaml/releases/download/0.2.5/yaml-0.2.5.tar.gz" -o yaml-0.2.5.tar.gz
    echo "c642ae9b75fee120b2d96c712538bd2cf283228d2337df2cf2988e3c02678ef4  yaml-0.2.5.tar.gz" | sha256sum -c -
    tar -xzf yaml-0.2.5.tar.gz
    cd yaml-0.2.5
    ./configure --prefix="${yaml_tmp}/prefix" --enable-static --disable-shared CFLAGS="-O2 -fPIC"
    make -j"${JOBS}"
    make install
  )
  cd "${SRC_DIR}"
  # Ruby 2.4-3.2 ext/readline/readline.c falls back to removed Readline < 8.2 symbol
  # username_completion_function when extconf.rb links -lreadline without -ltinfow.
  if [[ -f ext/readline/readline.c ]]; then
    sed -i 's/\busername_completion_function\b/rl_username_completion_function/g; s/\bfilename_completion_function\b/rl_filename_completion_function/g; s/\bcompletion_matches\b/rl_completion_matches/g' ext/readline/readline.c
  fi
  case "${series}" in
    2.4|2.5|2.6|2.7|3.0)
      if [[ "${series}" =~ ^(2\.[4-6])$ ]] && [[ -f ext/fiddle/closure.c ]]; then
        sed -i 's/ffi_prep_closure(pcl, cif, callback, (void \*)self)/ffi_prep_closure_loc(pcl, cif, callback, (void *)self, pcl)/' ext/fiddle/closure.c
      fi
      local ssl11
      ssl11="$(prepare_ssl11_prefix)"
      (
        export CPPFLAGS="-I${ssl11}/include -I${COMMON}/include"
        export CFLAGS="-O2 -fPIC -Wno-error=implicit-function-declaration -Wno-error=incompatible-pointer-types ${CPPFLAGS}"
        export LDFLAGS="-L${ssl11}/lib -L${COMMON}/lib -Wl,-rpath-link,${ssl11}/lib -Wl,-rpath-link,${COMMON}/lib -Wl,--enable-new-dtags"
        export PKG_CONFIG_PATH="${COMMON}/lib/pkgconfig"
        export LD_LIBRARY_PATH="${ssl11}/lib:${COMMON}/lib"
        LIBS="-ltinfow ${LIBS:-}" ./configure \
          --prefix="${DEST}" \
          --enable-shared \
          --enable-load-relative \
          --disable-install-doc \
          --with-openssl-dir="${ssl11}" \
          --with-libyaml-dir="${yaml_tmp}/prefix" \
          --with-opt-dir="${COMMON}"
        make -j"${JOBS}"
        make install
        cp -L "${ssl11}/lib/libssl.so.1.1" "${ssl11}/lib/libcrypto.so.1.1" "${DEST}/lib/"
        chmod 0755 "${DEST}/lib/libssl.so.1.1" "${DEST}/lib/libcrypto.so.1.1"
      )
      ;;
    *)
      LIBS="-ltinfow ${LIBS:-}" ./configure \
        --prefix="${DEST}" \
        --enable-shared \
        --enable-load-relative \
        --disable-install-doc \
        --with-openssl-dir="${OPENSSL_PREFIX}" \
        --with-libyaml-dir="${yaml_tmp}/prefix" \
        --with-opt-dir="${COMMON}"
      make -j"${JOBS}"
      make install
      ;;
  esac
  rm -rf "${yaml_tmp}"

  # Configure RubyGems to default to user's $HOME so global gems survive Ruby upgrades
  # while keeping bundled default gems searchable and honoring explicit GEM_HOME overrides.
  for rubygems_dir in "${DEST}"/lib/ruby/*/rubygems; do
    if [ -d "${rubygems_dir}" ]; then
      mkdir -p "${rubygems_dir}/defaults"
      cat <<'RUBY_OS_EOF' > "${rubygems_dir}/defaults/operating_system.rb"
# ServBay default: install gems into user $HOME so Ruby package upgrades never wipe user gems.
module Gem
  class << self
    alias_method :servbay_orig_default_dir, :default_dir unless method_defined?(:servbay_orig_default_dir)
    alias_method :servbay_orig_default_path, :default_path unless method_defined?(:servbay_orig_default_path)
    alias_method :servbay_orig_default_bindir, :default_bindir unless method_defined?(:servbay_orig_default_bindir)
    if method_defined?(:default_specifications_dir) && !method_defined?(:servbay_orig_default_specifications_dir)
      alias_method :servbay_orig_default_specifications_dir, :default_specifications_dir
    end

    def default_dir
      u = user_dir
      (u && !u.empty?) ? u : servbay_orig_default_dir
    rescue StandardError
      servbay_orig_default_dir
    end

    def default_bindir
      u = user_dir
      (u && !u.empty?) ? File.join(u, "bin") : servbay_orig_default_bindir
    rescue StandardError
      servbay_orig_default_bindir
    end

    def default_specifications_dir
      File.join(servbay_orig_default_dir, "specifications", "default")
    end

    def default_path
      paths = []
      u = begin
        user_dir
      rescue StandardError
        nil
      end
      paths << u if u && !u.empty?
      paths << servbay_orig_default_dir
      servbay_orig_default_path.each { |p| paths << p if p && !p.empty? }
      paths.uniq
    end
  end
end
RUBY_OS_EOF
    fi
  done

  LD_LIBRARY_PATH="${DEST}/lib:${COMMON}/lib:${OPENSSL_PREFIX}/lib" \
    "${DEST}/bin/ruby" -rrbconfig -rrubygems -ropenssl -rpsych -rsocket \
    -e 'puts "LINUX_RUBY_VERIFY_OK #{RUBY_VERSION} openssl=#{OpenSSL::OPENSSL_VERSION} psych=#{Psych::VERSION}"'
}

build_apache() {
  cd "${SRC_DIR}"
  ./configure \
    --prefix="${DEST}" \
    --sbindir="${DEST}/sbin" \
    --sysconfdir="${SERVBAY_ROOT}/etc/apache" \
    --localstatedir="${SERVBAY_ROOT}/var" \
    --runstatedir="${SERVBAY_ROOT}/tmp/pids" \
    --enable-so \
    --enable-mpms-shared=all \
    --enable-mods-shared=all \
    --enable-authnz-fcgi \
    --enable-cgi \
    --enable-deflate \
    --enable-cache \
    --enable-include \
    --enable-request \
    --enable-remoteip \
    --enable-proxy \
    --enable-proxy-connect \
    --enable-proxy-ftp \
    --enable-proxy-http \
    --enable-proxy-fcgi \
    --enable-proxy-scgi \
    --enable-proxy-uwsgi \
    --enable-proxy-fdpass \
    --enable-proxy-wstunnel \
    --enable-proxy-balancer \
    --enable-proxy-hcheck \
    --enable-session \
    --enable-ssl \
    --enable-http2 \
    --enable-proxy-http2 \
    --enable-dav \
    --enable-vhost-alias \
    --enable-rewrite \
    --enable-headers \
    --with-apr="${COMMON}/bin/apr-1-config" \
    --with-apr-util="${COMMON}/bin/apu-1-config" \
    --with-pcre="${COMMON}/bin/pcre2-config" \
    --with-ssl="${OPENSSL_PREFIX}" \
    --with-z="${COMMON}" \
    --with-nghttp2="${COMMON}" \
    --with-brotli="${COMMON}" \
    --with-curl="${COMMON}" \
    --with-jansson="${COMMON}" \
    --with-libxml2="${COMMON}"
  # APR in ServBay Linux Runtime v2 was built static-only, so its bundled
  # build-1/libtool has build_libtool_libs=no, which silently turns every
  # --enable-mods-shared=all module into a .a archive instead of a loadable .so.
  # Override SH_LIBTOOL/LIBTOOL with a patched copy that builds shared DSOs.
  local ap_libtool="/tmp/servbay-apache-libtool"
  sed -e 's/^build_libtool_libs=no/build_libtool_libs=yes/' \
      -e 's/^build_old_libs=yes/build_old_libs=no/' \
      "${COMMON}/build-1/libtool" > "${ap_libtool}"
  chmod 0755 "${ap_libtool}"
  sed -i -e "s|^LIBTOOL =.*|LIBTOOL = ${ap_libtool} --silent|" \
         -e "s|^SH_LIBTOOL =.*|SH_LIBTOOL = ${ap_libtool}|" \
         build/config_vars.mk
  make -j"${JOBS}"
  local ap_stage="/tmp/servbay-apache-install"
  rm -rf "${ap_stage}"
  make DESTDIR="${ap_stage}" install
  cp -a "${ap_stage}${DEST}/." "${DEST}/"
  if [[ -d "${ap_stage}${SERVBAY_ROOT}/etc/apache" ]]; then
    mkdir -p "${DEST}/conf"
    cp -a "${ap_stage}${SERVBAY_ROOT}/etc/apache/." "${DEST}/conf/"
  fi
  rm -rf "${ap_stage}" "${ap_libtool}"
  test -f "${DEST}/modules/mod_mpm_event.so"
  test -f "${DEST}/modules/mod_unique_id.so"

  # Build OWASP ModSecurity v2 (mod_security2.so) against the staged Apache apxs.
  # Do NOT invoke `apxs -i` because sysconfdir (/opt/servbay/etc/apache) is read-only.
  echo "==> Building ModSecurity v${WAF_MODSEC_V2_VERSION} (mod_security2.so) for Apache WAF..."
  local yajl_prefix="/tmp/servbay-apache-yajl"
  rm -rf "${yajl_prefix}"
  build_static_yajl "${yajl_prefix}"

  local modsec2_work
  modsec2_work="$(mktemp -d /tmp/servbay-modsec2-XXXXXX)"
  (
    cd "${modsec2_work}"
    fetch_verified_tarball "${WAF_MODSEC_V2_URL}" "${WAF_MODSEC_V2_SHA256}" "modsecurity-v2.tar.gz"
    tar -xzf "modsecurity-v2.tar.gz"
    cd "modsecurity-v${WAF_MODSEC_V2_VERSION}"
    local pc_path="${yajl_prefix}/lib/pkgconfig:${COMMON}/lib/pkgconfig:${OPENSSL_PREFIX}/lib/pkgconfig"
    env \
      PKG_CONFIG_LIBDIR="${pc_path}" \
      PKG_CONFIG_PATH="${pc_path}" \
      CPPFLAGS="-I${yajl_prefix}/include ${CPPFLAGS}" \
      LDFLAGS="-L${yajl_prefix}/lib ${LDFLAGS}" \
      ./configure \
        --with-apxs="${DEST}/bin/apxs" \
        --with-apr="${COMMON}/bin/apr-1-config" \
        --with-apu="${COMMON}/bin/apu-1-config" \
        --without-pcre \
        --with-pcre2="${COMMON}/bin/pcre2-config" \
        --with-libxml="${COMMON}" \
        --with-curl="${COMMON}/bin/curl-config" \
        --with-yajl="${yajl_prefix}" \
        --without-lua \
        --without-ssdeep \
        --disable-mlogc
    make -j"${JOBS}"
    local libexec_dir
    libexec_dir="$("${DEST}/bin/apxs" -q LIBEXECDIR)"
    mkdir -p "${libexec_dir}"
    install -m 0755 apache2/.libs/mod_security2.so "${libexec_dir}/mod_security2.so"
  )
  rm -rf "${modsec2_work}" "${yajl_prefix}"
  test -f "$("${DEST}/bin/apxs" -q LIBEXECDIR)/mod_security2.so"
}

build_postgresql() {
  cd "${SRC_DIR}"
  local major="${VERSION%%.*}"
  major="${major%%rc*}"
  major="${major%%beta*}"
  if (( major <= 10 )); then
    if ! grep -q '#undef bool' src/include/utils/pg_locale.h 2>/dev/null; then
      patch --batch --forward -p0 -i "${REPO_ROOT}/runtime-v2/patch/pgsql/icu-pg10.patch" || true
    fi
    patch --batch --forward -p1 -i "${REPO_ROOT}/runtime-v2/patch/pgsql/icu68.patch" || true
  fi
  local extra_cfg=()
  (( major >= 14 )) && extra_cfg+=(--with-lz4)
  (( major >= 15 )) && extra_cfg+=(--with-zstd)
  # Avoid shadowing PostgreSQL ecpg's own sqltypes.h with COMMON/include/sqltypes.h (unixODBC);
  # --with-includes appends external headers AFTER PostgreSQL's internal -I paths.
  (
    unset CPPFLAGS
    export CFLAGS="-O2 -fPIC"
    export CXXFLAGS="-O2 -fPIC"
    ./configure \
      --prefix="${DEST}" \
      --with-openssl \
      --with-icu \
      --with-libxml \
      --with-libxslt \
      --with-uuid=e2fs \
      "${extra_cfg[@]}" \
      --with-readline \
      --with-includes="${COMMON}/include:${COMMON}/include/libxml2:${OPENSSL_PREFIX}/include" \
      --with-libraries="${COMMON}/lib:${OPENSSL_PREFIX}/lib"
    make -j"${JOBS}" world-bin
    make install-world-bin
  )
}

build_php() {
  cd "${SRC_DIR}"
  local series
  series="$(echo "${VERSION}" | awk -F. '{print $1"."$2}')"
  local prep_dir="/tmp/servbay-php-prep"
  rm -rf "${prep_dir}" && mkdir -p "${prep_dir}"
  PKG_CONFIG="$(command -v pkg-config)" python3 "${REPO_ROOT}/runtime-v2/ci/php_source.py" \
    --source "${SRC_DIR}" \
    --version "${VERSION}" \
    --build-dir "${prep_dir}" \
    --common "${COMMON}"

  local patch_dir="${REPO_ROOT}/runtime-v2/patch"
  # Legacy PHP 5.3-5.6 branch (UTM Rocky 8 verified: GCC 8.5 + isolated OpenSSL 1.1.1k + ServBay patches)
  case "${series}" in
    5.3|5.4|5.5|5.6)
      local ssl11
      ssl11="$(prepare_ssl11_prefix)"
      local ft_shim="/tmp/servbay-php5-ft-shim"
      rm -rf "${ft_shim}" && mkdir -p "${ft_shim}/bin"
      ln -s "${COMMON}/include" "${ft_shim}/include"
      ln -s "${COMMON}/lib" "${ft_shim}/lib"
      cat > "${ft_shim}/bin/freetype-config" <<'FT_SHIM'
#!/bin/sh
case "$1" in
  --cflags) pkg-config --cflags freetype2 ;;
  --libs)   pkg-config --libs freetype2 ;;
  --ftversion) pkg-config --modversion freetype2 ;;
  *) echo "/opt/servbay/packages/common" ;;
esac
FT_SHIM
      chmod +x "${ft_shim}/bin/freetype-config"
      local p5_patches=()
      case "${series}" in
        5.3) p5_patches=( "php5.3/php5.3-servbay-complete.patch:p1" ) ;;
        5.4) p5_patches=( "php5.4/php5.4-servbay-complete.patch:p1" ) ;;
        5.5) p5_patches=( "php5.5/php5.5-servbay-complete.patch:p1" "php7.1/icu.patch:p1" ) ;;
        5.6) p5_patches=(
               "php5.6/php-5.6.x-intl_ICU_NAMESPACE.patch:p1"
               "php5.6/php-5.6.x-mail-header.patch:p1"
               "php5.6/php-5.6.x-OpenSSL-1.1.1.patch:p1"
               "php5.6/php-mbstring-onig.6.9.patch:p0"
               "php5.6/mbstring.patch:p0"
               "php5.6/opcache.patch:p1"
               "php7.1/icu.patch:p1"
               "php5.6/libxml.patch:p1"
               "php5.6/tidy-buffio-header.patch:p1"
             ) ;;
      esac
      for spec in "${p5_patches[@]}"; do
        local pf="${spec%%:*}"
        local pl="${spec##*:}"
        if [[ -f "${patch_dir}/${pf}" ]]; then
          echo "==> Applying PHP ${series} patch: ${pf} (-${pl})"
          patch --batch --forward "-${pl}" -i "${patch_dir}/${pf}" || true
        fi
      done
      cp -f /usr/share/automake-*/config.guess config.guess || true
      cp -f /usr/share/automake-*/config.sub config.sub || true
      (
        export CC=/usr/bin/gcc CXX=/usr/bin/g++
        export PATH="${prep_dir}/tmp/php-tools:${ft_shim}/bin:${COMMON}/bin:${PATH}"
        export FREETYPE2_CONFIG="${prep_dir}/tmp/php-tools/freetype-config"
        export PKG_CONFIG_PATH="${COMMON}/lib/pkgconfig"
        export CPPFLAGS="-I${ssl11}/include -I${COMMON}/include"
        export CFLAGS="-O2 -fPIC -fgnu89-inline -DTRUE=1 -DFALSE=0 -include stdbool.h ${CPPFLAGS}"
        export CXXFLAGS="-O2 -fPIC -std=c++17 -DU_USING_ICU_NAMESPACE=1 -DTRUE=1 -DFALSE=0 -include unistd.h ${CPPFLAGS}"
        export LDFLAGS="-L${ssl11}/lib -L${COMMON}/lib -Wl,-rpath-link,${ssl11}/lib -Wl,-rpath-link,${COMMON}/lib -Wl,--enable-new-dtags"
        export LIBS="-ltinfow -lm -lpthread"
        export LD_LIBRARY_PATH="${ssl11}/lib:${COMMON}/lib"
        if [[ "${series}" == "5.6" ]]; then
          sed -i 's/bison_version_exclude="3.0"/bison_version_exclude=""/g; s/php_bison_version_exclude="3.0"/php_bison_version_exclude=""/g' Zend/acinclude.m4 || true
          rm -f configure
          ./buildconf --force
          python3 -c 'from pathlib import Path; p=Path("configure"); p.write_text(p.read_text().replace("as_fn_error $? \"bison is required to build PHP/Zend when building a GIT checkout!\"", "echo skip"))'
        fi
        local p5_args=(
          "--prefix=${DEST}"
          "--sysconfdir=${SERVBAY_ROOT}/etc/php/${series}"
          "--with-config-file-path=${SERVBAY_ROOT}/etc/php/${series}"
          "--with-config-file-scan-dir=${SERVBAY_ROOT}/etc/php/${series}/conf.d"
          "--localstatedir=${SERVBAY_ROOT}/var"
          "--with-mysql-sock=${SERVBAY_ROOT}/tmp/socks/mysql.sock"
          "--enable-fpm"
          "--enable-bcmath"
          "--enable-calendar"
          "--enable-exif"
          "--enable-ftp"
          "--enable-intl"
          "--enable-mbstring"
          "--enable-mysqlnd"
          "--enable-pcntl"
          "--enable-shmop"
          "--enable-soap"
          "--enable-sockets"
          "--enable-sysvmsg"
          "--enable-sysvsem"
          "--enable-sysvshm"
          "--with-curl=${COMMON}"
          "--with-gettext"
          "--with-ldap=${COMMON}"
          "--with-openssl=${ssl11}"
          "--with-pgsql=${COMMON}"
          "--with-pdo-pgsql=${COMMON}"
          "--with-xsl=${COMMON}"
          "--with-zlib=${COMMON}"
          "--with-bz2=${COMMON}"
          "--with-gmp=${COMMON}"
          "--with-readline=${COMMON}"
          "--with-mysql=mysqlnd"
          "--with-mysqli=mysqlnd"
          "--with-pdo-mysql=mysqlnd"
          "--with-pdo-sqlite"
          "--with-sqlite3"
          "--with-gd"
          "--with-jpeg-dir=${COMMON}"
          "--with-png-dir=${COMMON}"
          "--with-freetype-dir=${ft_shim}"
          "--with-icu-dir=${COMMON}"
          "--with-libxml-dir=${COMMON}"
          "--enable-zip"
        )
        [[ "${series}" == "5.5" || "${series}" == "5.6" ]] && p5_args+=( "--enable-opcache" )
        [[ "${series}" == "5.6" ]] && p5_args+=( "--with-libzip=${COMMON}" "--with-onig=${COMMON}" )
        ./configure "${p5_args[@]}"
        python3 - Makefile "${ssl11}" <<'PHP5_MK'
import sys, re
from pathlib import Path
p = Path(sys.argv[1])
ssl11 = sys.argv[2]
s = p.read_text().replace("-std=c++11", "-std=c++17")
s = re.sub(r'-lzip\b', '-lzip -llzma -lzstd -lbz2 -lz', s)
def repl_extra(m):
    line = m.group(0)
    line = re.sub(r'(?<![\w/-])-lssl\b', f'{ssl11}/lib/libssl.so.1.1', line)
    line = re.sub(r'(?<![\w/-])-lcrypto\b', f'{ssl11}/lib/libcrypto.so.1.1', line)
    return line + " -ltinfow -lstdc++ -Wl,--allow-multiple-definition"
s = re.sub(r'^EXTRA_LIBS = .*$', repl_extra, s, flags=re.M)
s = re.sub(r'^EXTRA_LDFLAGS = ', f'EXTRA_LDFLAGS = -L{ssl11}/lib ', s, flags=re.M)
p.write_text(s)
PHP5_MK
        make -j"${JOBS}"
        # /opt/servbay is mounted :ro; override Makefile install dirs after compile so
        # compiled-in /opt/servbay/{etc,var} paths stay intact while files install into DEST.
        make sysconfdir="${DEST}/etc" localstatedir="${DEST}/var" install
        mkdir -p "${DEST}/lib"
        cp -L "${ssl11}/lib/libssl.so.1.1" "${ssl11}/lib/libcrypto.so.1.1" "${DEST}/lib/"
        chmod 0755 "${DEST}/lib/libssl.so.1.1" "${DEST}/lib/libcrypto.so.1.1"
      )
      rm -rf "${ft_shim}"
      return 0
      ;;
  esac

  local patches=()
  case "${series}" in
    7.0) patches=( "php-openssl3/openssl.patch:p1" "php7.0/icu.patch:p0" "php7.0/icu-2.patch:p1" "php7.0/zend-sprintf.patch:p1" "php7.0/gd-configure-runtime-test.patch:p1" "php7.0/tidy-buffio-header.patch:p1" ) ;;
    7.1) patches=( "php-openssl3/openssl.patch:p1" "php7.0/zend-sprintf.patch:p1" "php7.1/icu.patch:p1" "php7.1/gd-configure-runtime-test.patch:p1" ) ;;
    7.2) patches=( "php-openssl3/openssl.patch:p1" "php7.0/zend-sprintf.patch:p1" "php7.2/icu.patch:p1" "php7.2/gd-configure-runtime-test.patch:p1" ) ;;
    7.3) patches=( "php-openssl3/openssl.patch:p1" "php7.0/zend-sprintf.patch:p1" "php7.3/icu.patch:p1" "php7.3/gd-configure-runtime-test.patch:p1" ) ;;
    7.4) patches=( "php-openssl3/openssl.patch:p1" "php7.4/gd-configure-runtime-test.patch:p1" "php7.4/libxml.patch:p1" ) ;;
    8.0) patches=( "php-openssl3/openssl.patch:p1" "php-openssl3/openssl-2.patch:p1" "php8.0/libxml.patch:p1" ) ;;
    8.6) patches=( "php8.6/zend_portability-xtoffsetof.patch:p0" ) ;;
  esac
  for spec in "${patches[@]}"; do
    local pf="${spec%%:*}"
    local pl="${spec##*:}"
    if [[ -f "${patch_dir}/${pf}" ]]; then
      echo "==> Applying PHP ${series} patch: ${pf} (-${pl})"
      patch --batch --forward "-${pl}" -i "${patch_dir}/${pf}" || true
    fi
  done

  local cfg_args=(
    "--prefix=${DEST}"
    "--sysconfdir=${SERVBAY_ROOT}/etc/php/${series}"
    "--with-config-file-path=${SERVBAY_ROOT}/etc/php/${series}"
    "--with-config-file-scan-dir=${SERVBAY_ROOT}/etc/php/${series}/conf.d"
    "--localstatedir=${SERVBAY_ROOT}/var"
    "--with-mysql-sock=${SERVBAY_ROOT}/tmp/socks/mysql.sock"
    "--enable-fpm"
    "--enable-bcmath"
    "--enable-calendar"
    "--enable-exif"
    "--enable-ftp"
    "--enable-intl"
    "--enable-mbstring"
    "--enable-mysqlnd"
    "--enable-opcache"
    "--enable-pcntl"
    "--enable-shmop"
    "--enable-soap"
    "--enable-sockets"
    "--enable-sysvmsg"
    "--enable-sysvsem"
    "--enable-sysvshm"
    "--with-curl=${COMMON}"
    "--with-gettext"
    "--with-ldap=${COMMON}"
    "--with-openssl=${OPENSSL_PREFIX}"
    "--with-pgsql=${COMMON}"
    "--with-pdo-pgsql=${COMMON}"
    "--with-xsl=${COMMON}"
    "--with-zlib=${COMMON}"
    "--with-bz2=${COMMON}"
    "--with-gmp=${COMMON}"
    "--with-readline=${COMMON}"
    "--with-mysqli=mysqlnd"
    "--with-pdo-mysql=mysqlnd"
    "--with-pdo-sqlite"
    "--with-sqlite3"
  )
  case "${series}" in
    7.0|7.1|7.2|7.3)
      sed -i 's/-lwebp\b/-lwebp -lsharpyuv -lm -lpthread/g' configure
      cfg_args+=(
        "--with-gd"
        "--with-jpeg-dir=${COMMON}"
        "--with-png-dir=${COMMON}"
        "--with-freetype-dir=${COMMON}"
        "--with-webp-dir=${COMMON}"
        "--with-icu-dir=${COMMON}"
        "--with-libxml-dir=${COMMON}"
        "--enable-zip"
        "--with-libzip=${COMMON}"
      )
      if [[ "${series}" == "7.0" ]]; then
        cfg_args+=( "--with-onig=${COMMON}" )
        sed -i 's/rc->options != options || rc->enc != enc || rc->syntax != syntax/onig_get_options(rc) != options || onig_get_encoding(rc) != enc || onig_get_syntax(rc) != syntax/' ext/mbstring/php_mbregex.c
      fi
      [[ "${series}" == "7.2" || "${series}" == "7.3" ]] && cfg_args+=( "--with-sodium=${COMMON}" )
      [[ "${series}" == "7.3" ]] && cfg_args+=( "--without-pcre-jit" )
      ;;
    *)
      cfg_args+=(
        "--enable-gd"
        "--with-jpeg"
        "--with-webp"
        "--with-freetype"
        "--with-zip"
        "--with-ffi"
        "--with-sodium=${COMMON}"
      )
      ;;
  esac

  local extra_env=()
  if [[ -x "${prep_dir}/tmp/php-tools/freetype-config" ]]; then
    extra_env+=( "FREETYPE2_CONFIG=${prep_dir}/tmp/php-tools/freetype-config" )
  fi
  local php_cflags="${CFLAGS}"
  local php_cxxflags="${CXXFLAGS}"
  case "${series}" in
    7.0|7.1|7.2|7.3)
      php_cflags="${CFLAGS} -DTRUE=1 -DFALSE=0 -include stdbool.h"
      php_cxxflags="${CXXFLAGS} -std=c++17 -DTRUE=1 -DFALSE=0"
      ;;
    7.4|8.0)
      php_cxxflags="${CXXFLAGS} -std=c++17"
      ;;
  esac
  if [[ ! -x ./configure ]]; then
    ./buildconf --force
  fi
  env "${extra_env[@]}" \
    CFLAGS="${php_cflags}" \
    CXXFLAGS="${php_cxxflags}" \
    LIBS="-ltinfo -lsharpyuv -lm -lpthread ${LIBS:-}" \
    WEBP_CFLAGS="-I${COMMON}/include" \
    WEBP_LIBS="-L${COMMON}/lib -lwebpdemux -lwebpmux -lwebp -lsharpyuv -lm -lpthread" \
    LIBZIP_CFLAGS="-I${COMMON}/include" \
    LIBZIP_LIBS="-L${COMMON}/lib -lzip -llzma -lzstd -lbz2 -lz -L${OPENSSL_PREFIX}/lib -lcrypto" \
    ./configure "${cfg_args[@]}" || { grep -n -C 15 'WebPGetInfo' config.log >&2 || tail -n 60 config.log >&2; exit 1; }
  case "${series}" in
    7.*|8.0) sed -i 's/-std=c++11/-std=c++17/g' Makefile ;;
  esac
  sed -i 's/-lwebp\b/-lwebpdemux -lwebpmux -lwebp -lsharpyuv -lm -lpthread/g; s/-lzip\b/-lzip -llzma -lzstd -lbz2 -lz/g' Makefile
  make -j"${JOBS}"
  make sysconfdir="${DEST}/etc" localstatedir="${DEST}/var" install
}

build_mariadb() {
  local series
  series="$(echo "${VERSION}" | awk -F. '{print $1"."$2}')"
  # Fix libxml2 2.13+ const compatibility in CONNECT engine (MariaDB 10.x)
  if [[ -f "${SRC_DIR}/storage/connect/libdoc.cpp" ]] && grep -q 'xmlErrorPtr' "${SRC_DIR}/storage/connect/libdoc.cpp"; then
    sed -i -e 's/xmlErrorPtr/const xmlError */g' -e 's/xmlResetError([^)]*)/xmlResetLastError()/g' "${SRC_DIR}/storage/connect/libdoc.cpp"
  fi
  (
    local ssl_root="${OPENSSL_PREFIX}"
    local bundle_ssl11=0
    if [[ "${series}" == "10.4" ]]; then
      # UTM Rocky 8 verified: MariaDB 10.4 requires OpenSSL 1.1.x + Rocky 8 GCC 8.5
      export CC=/usr/bin/gcc CXX=/usr/bin/g++
      ssl_root="$(prepare_ssl11_prefix)"
      bundle_ssl11=1
      export CPPFLAGS="-I${ssl_root}/include -I${COMMON}/include"
      export CFLAGS="-O2 -fPIC ${CPPFLAGS}"
      export CXXFLAGS="-O2 -fPIC ${CPPFLAGS}"
      export LDFLAGS="-L${ssl_root}/lib -L${COMMON}/lib -Wl,-rpath-link,${ssl_root}/lib -Wl,-rpath-link,${COMMON}/lib -Wl,--enable-new-dtags"
      export LD_LIBRARY_PATH="${ssl_root}/lib:${COMMON}/lib"
    fi
    # Match mature macOS build_mariadb() flags:
    # -DWITH_READLINE=ON links Devlib readline without external libedit.so.0.
    cmake -S "${SRC_DIR}" -B "${SRC_DIR}/_build" -G Ninja \
      -DCMAKE_BUILD_TYPE=Release \
      -DCMAKE_INSTALL_PREFIX="${DEST}" \
      -DMYSQL_DATADIR="${SERVBAY_ROOT}/db/mariadb/${series}" \
      -DMYSQL_UNIX_ADDR="${SERVBAY_ROOT}/tmp/socks/mariadb-${series}.sock" \
      -DDEFAULT_SYSCONFDIR="${SERVBAY_ROOT}/etc/mariadb/${series}" \
      -DCMAKE_PREFIX_PATH="${ssl_root};${COMMON}" \
      -DEXTRA_CHARSETS=all \
      -DDEFAULT_CHARSET=utf8mb4 \
      -DDEFAULT_COLLATION=utf8mb4_general_ci \
      -DENABLED_LOCAL_INFILE=1 \
      -DPLUGIN_TOKUDB=NO \
      -DPLUGIN_ROCKSDB=NO \
      -DPLUGIN_DUCKDB=NO \
      -DWITH_READLINE=ON \
      -DWITH_SSL=system \
      -DOPENSSL_ROOT_DIR="${ssl_root}" \
      -DWITH_ZSTD=bundled \
      -DWITH_ZLIB=system \
      -DWITH_PCRE=bundled \
      -DWITH_EMBEDDED_SERVER=1 \
      -DWITH_DEBUG=0 \
      -DWITH_BIG_TABLES=1 \
      -DCONNECT_WITH_ODBC=OFF \
      -DCOMPILATION_COMMENT="ServBay.dev" \
      -DWITH_UNIT_TESTS=OFF \
      -DINSTALL_MYSQLTESTDIR="" \
      -DINSTALL_SQLBENCHDIR=""
    cmake --build "${SRC_DIR}/_build" -j"${JOBS}"
    cmake --install "${SRC_DIR}/_build"
    if [[ "${bundle_ssl11}" == "1" ]]; then
      mkdir -p "${DEST}/lib"
      cp -L "${ssl_root}/lib/libssl.so.1.1" "${ssl_root}/lib/libcrypto.so.1.1" "${DEST}/lib/"
      chmod 0755 "${DEST}/lib/libssl.so.1.1" "${DEST}/lib/libcrypto.so.1.1"
    fi
  )
  # Ensure both mysqld/mariadbd and mysql/mariadb entrypoints exist across 10.4..13.1
  if [[ ! -e "${DEST}/bin/mysqld" && -e "${DEST}/bin/mariadbd" ]]; then
    ln -sf mariadbd "${DEST}/bin/mysqld"
  fi
  if [[ ! -e "${DEST}/bin/mariadbd" && -e "${DEST}/bin/mysqld" ]]; then
    ln -sf mysqld "${DEST}/bin/mariadbd"
  fi
  if [[ ! -e "${DEST}/bin/mariadb" && -e "${DEST}/bin/mysql" ]]; then
    ln -sf mysql "${DEST}/bin/mariadb"
  fi
  # Verify bin/mariadb does NOT dynamically depend on libedit.so.0
  local cli_bin="${DEST}/bin/mariadb"
  [[ -e "${cli_bin}" ]] || cli_bin="${DEST}/bin/mysql"
  if [[ -e "${cli_bin}" ]] && readelf -d "${cli_bin}" | grep -q 'libedit\.so'; then
    echo "ERROR: ${cli_bin} unexpectedly links libedit dynamically!" >&2
    readelf -d "${cli_bin}" | grep NEEDED >&2
    exit 1
  fi
}

build_caddy() {
  local target_arch
  case "$(uname -m)" in
    x86_64|amd64) target_arch="x86_64" ;;
    aarch64|arm64) target_arch="arm64" ;;
    *) echo "Unsupported arch for caddy: $(uname -m)" >&2; exit 1 ;;
  esac
  mkdir -p "${DEST}/bin"
  bash "${REPO_ROOT}/runtime-v2/ci/build_caddy.sh" \
    --version "${VERSION}" \
    --os linux \
    --arch "${target_arch}" \
    --output "${DEST}/bin/caddy"
}

build_mysql() {
  local series
  series="$(echo "${VERSION}" | awk -F. '{print $1"."$2}')"
  (
    unset CPPFLAGS LDFLAGS LD_LIBRARY_PATH
    export CFLAGS="-O2 -fPIC"
    export CXXFLAGS="-O2 -fPIC"
    # Isolate ncurses headers into a dedicated directory so ${COMMON}/include
    # (which contains Devlib absl::lts_20240116 / protobuf) never shadows
    # MySQL's bundled abseil (lts_20230802) and protobuf headers.
    local curses_inc="${SRC_DIR}/_curses_inc"
    rm -rf "${curses_inc}" && mkdir -p "${curses_inc}"
    for h in "${COMMON}"/include/*curses*.h "${COMMON}"/include/term*.h "${COMMON}"/include/unctrl.h              "${COMMON}"/include/eti.h "${COMMON}"/include/form.h "${COMMON}"/include/menu.h              "${COMMON}"/include/panel.h "${COMMON}"/include/ncursesw; do
      [[ -e "${h}" ]] && ln -s "${h}" "${curses_inc}/$(basename "${h}")"
    done
    local extra_cmake=()
    local ssl_root="${OPENSSL_PREFIX}"
    local bundle_ssl11=0
    case "${series}" in
      5.1)
        # UTM Rocky 8 verified: GCC 8.5 + ./configure + bundled SSL + patched FIND_PROC
        cd "${SRC_DIR}"
        export CC=/usr/bin/gcc CXX=/usr/bin/g++
        export CFLAGS="-O2 -fPIC -I${COMMON}/include"
        export CXXFLAGS="-O2 -fPIC -std=gnu++98 -I${COMMON}/include"
        export LDFLAGS="-L${COMMON}/lib -Wl,-rpath-link,${COMMON}/lib"
        cp -f /usr/share/automake-*/config.guess config.guess || true
        cp -f /usr/share/automake-*/config.sub config.sub || true
        python3 - configure <<'MY51_CFG'
from pathlib import Path
p = Path("configure")
lines = p.read_text(errors="surrogateescape").splitlines(True)
out, i = [], 0
while i < len(lines):
    if 'Could not find the right ps and/or grep switches.' in lines[i]:
        out.append('FIND_PROC="ps -p \\$\\$PID | grep -v grep | grep mysqld > /dev/null"\n')
        while i < len(lines) and 'exit 1' not in lines[i]:
            i += 1
        i += 1
        continue
    out.append(lines[i])
    i += 1
p.write_text("".join(out), errors="surrogateescape")
MY51_CFG
        ./configure --prefix="${DEST}" --libexecdir="${DEST}/bin" \
          --sysconfdir="${SERVBAY_ROOT}/etc/mysql/${series}" \
          --with-unix-socket-path="${SERVBAY_ROOT}/tmp/socks/mysql-${series}.sock" \
          --with-extra-charsets=all --with-zlib-dir=bundled --with-pthread \
          --with-charset=utf8 --with-collation=utf8_general_ci --enable-local-infile \
          --with-ssl=bundled --without-embedded-server --without-debug \
          --with-named-curses-libs="${COMMON}/lib/libtinfow.so"
        make -j"${JOBS}"
        make install
        exit 0
        ;;
      5.5)
        # UTM Rocky 8 verified: GCC 8.5 + aarch64 va_list patch + bundled SSL/zlib
        export CC=/usr/bin/gcc CXX=/usr/bin/g++
        export CFLAGS="-O2 -fPIC -I${curses_inc}"
        export CXXFLAGS="-O2 -fPIC -std=gnu++98 -I${curses_inc}"
        if [[ -f "${SRC_DIR}/sql-common/client_plugin.c" ]]; then
          python3 - "${SRC_DIR}/sql-common/client_plugin.c" <<'MY55_VA'
import sys
from pathlib import Path
p = Path(sys.argv[1])
s = p.read_text()
s = s.replace("add_plugin(&mysql, *builtin, 0, 0, 0);", "{ va_list _dv; memset(&_dv, 0, sizeof(_dv)); add_plugin(&mysql, *builtin, 0, 0, _dv); }")
s = s.replace("plugin= add_plugin(mysql, plugin, 0, 0, 0);", "{ va_list _dv; memset(&_dv, 0, sizeof(_dv)); plugin= add_plugin(mysql, plugin, 0, 0, _dv); }")
p.write_text(s)
MY55_VA
        fi
        cmake -S "${SRC_DIR}" -B "${SRC_DIR}/_build" -G Ninja \
          -DCMAKE_BUILD_TYPE=Release \
          -DCMAKE_INSTALL_PREFIX="${DEST}" \
          -DMYSQL_DATADIR="${SERVBAY_ROOT}/db/mysql/${series}" \
          -DMYSQL_UNIX_ADDR="${SERVBAY_ROOT}/tmp/socks/mysql-${series}.sock" \
          -DSYSCONFDIR="${SERVBAY_ROOT}/etc/mysql/${series}" \
          -DDEFAULT_SYSCONFDIR="${SERVBAY_ROOT}/etc/mysql/${series}" \
          -DWITH_SSL=bundled \
          -DWITH_ZLIB=bundled \
          -DCURSES_LIBRARY="${COMMON}/lib/libtinfow.so" \
          -DCURSES_INCLUDE_PATH="${curses_inc}" \
          -DWITH_UNIT_TESTS=OFF \
          -DINSTALL_MYSQLTESTDIR=""
        cmake --build "${SRC_DIR}/_build" -j"${JOBS}"
        cmake --install "${SRC_DIR}/_build"
        exit 0
        ;;
      5.6)
        # UTM Rocky 8 verified: GCC 8.5 + isolated OpenSSL 1.1.1k + bundled zlib
        export CC=/usr/bin/gcc CXX=/usr/bin/g++
        export CFLAGS="-O2 -fPIC -I${curses_inc}"
        export CXXFLAGS="-O2 -fPIC -std=gnu++98 -I${curses_inc}"
        ssl_root="$(prepare_ssl11_prefix)"
        bundle_ssl11=1
        extra_cmake+=( "-DWITH_ZLIB=bundled" )
        ;;
      5.7)
        # UTM Rocky 8 verified: GCC 8.5 + Boost 1.59.0 + isolated OpenSSL 1.1.1k
        export CC=/usr/bin/gcc CXX=/usr/bin/g++
        ssl_root="$(prepare_ssl11_prefix)"
        bundle_ssl11=1
        local bdir="${SRC_DIR}/_boost"
        mkdir -p "${bdir}"
        curl -fsSL "https://archives.boost.io/release/1.59.0/source/boost_1_59_0.tar.gz" | tar -xz -C "${bdir}"
        extra_cmake+=(
          "-DWITH_BOOST=${bdir}/boost_1_59_0"
          "-DWITH_ZLIB=bundled"
          "-DWITH_LZ4=bundled"
          "-DWITHOUT_GROUP_REPLICATION=1"
        )
        ;;
      8.0|8.1|8.2)
        local bdir="${SRC_DIR}/_boost"
        mkdir -p "${bdir}"
        curl -fsSL "https://archives.boost.io/release/1.77.0/source/boost_1_77_0.tar.gz" | tar -xz -C "${bdir}"
        extra_cmake+=(
          "-DWITH_BOOST=${bdir}/boost_1_77_0"
          "-DWITH_ZLIB=bundled"
          "-DWITH_ZSTD=bundled"
          "-DWITH_LZ4=bundled"
          "-DWITH_ICU=bundled"
          "-DWITH_PROTOBUF=bundled"
        )
        ;;
      *)
        # MySQL 9.x requires explicit CMAKE_C/CXX_COMPILER on RHEL8/Rocky8 to avoid demanding gcc-toolset-13
        extra_cmake+=(
          "-DCMAKE_C_COMPILER=/opt/rh/gcc-toolset-12/root/usr/bin/gcc"
          "-DCMAKE_CXX_COMPILER=/opt/rh/gcc-toolset-12/root/usr/bin/g++"
          "-DWITH_AUTHENTICATION_WEBAUTHN=OFF"
          "-DWITH_ZLIB=bundled"
          "-DWITH_ZSTD=bundled"
          "-DWITH_LZ4=bundled"
          "-DWITH_ICU=bundled"
          "-DWITH_PROTOBUF=bundled"
        )
        ;;
    esac
    cmake -S "${SRC_DIR}" -B "${SRC_DIR}/_build" -G Ninja \
      -DCMAKE_BUILD_TYPE=Release \
      -DCMAKE_INSTALL_PREFIX="${DEST}" \
      -DMYSQL_DATADIR="${SERVBAY_ROOT}/db/mysql/${series}" \
      -DMYSQL_UNIX_ADDR="${SERVBAY_ROOT}/tmp/socks/mysql-${series}.sock" \
      -DSYSCONFDIR="${SERVBAY_ROOT}/etc/mysql/${series}" \
      -DDEFAULT_SYSCONFDIR="${SERVBAY_ROOT}/etc/mysql/${series}" \
      -DCMAKE_PREFIX_PATH="${ssl_root}" \
      -DWITH_SSL="${ssl_root}" \
      "${extra_cmake[@]}" \
      -DCURSES_LIBRARY="${COMMON}/lib/libtinfow.so" \
      -DCURSES_INCLUDE_PATH="${curses_inc}" \
      -DWITH_UNIT_TESTS=OFF \
      -DINSTALL_MYSQLTESTDIR=""
    cmake --build "${SRC_DIR}/_build" -j"${JOBS}"
    cmake --install "${SRC_DIR}/_build"
    if [[ "${bundle_ssl11}" == "1" ]]; then
      mkdir -p "${DEST}/lib"
      cp -L "${ssl_root}/lib/libssl.so.1.1" "${ssl_root}/lib/libcrypto.so.1.1" "${DEST}/lib/"
      chmod 0755 "${DEST}/lib/libssl.so.1.1" "${DEST}/lib/libcrypto.so.1.1"
    fi
  )
}

build_minio() {
  local go_arch
  case "$(uname -m)" in
    x86_64) go_arch="amd64" ;;
    aarch64|arm64) go_arch="arm64" ;;
    *) echo "Unsupported arch for minio: $(uname -m)" >&2; exit 1 ;;
  esac
  local go_ver="1.24.8"
  local go_dir="/tmp/servbay-go"
  rm -rf "${go_dir}" && mkdir -p "${go_dir}"
  curl -fsSL "https://go.dev/dl/go${go_ver}.linux-${go_arch}.tar.gz" | tar -xz -C "${go_dir}"
  mkdir -p "${DEST}/bin"
  (
    cd "${SRC_DIR}"
    export PATH="${go_dir}/go/bin:${PATH}"
    export CGO_ENABLED=0
    export GOTOOLCHAIN=local
    export GOPATH="/tmp/servbay-gopath"
    export GOCACHE="/tmp/servbay-gocache"
    local year
    year="$(date +%Y)"
    go build -trimpath -buildvcs=false \
      -ldflags="-s -w -X github.com/minio/minio/cmd.Version=${VERSION} -X github.com/minio/minio/cmd.ReleaseTag=RELEASE.${VERSION} -X github.com/minio/minio/cmd.CommitID=SERVBAY-${VERSION} -X github.com/minio/minio/cmd.CopyrightYear=${year}" \
      -o "${DEST}/bin/minio" .
  )
  chmod 0755 "${DEST}/bin/minio"
}

build_meilisearch() {
  mkdir -p "${DEST}/bin"
  (
    unset CFLAGS CXXFLAGS CPPFLAGS LDFLAGS PKG_CONFIG_PATH LD_LIBRARY_PATH
    export RUSTUP_HOME="/tmp/servbay-rustup"
    export CARGO_HOME="/tmp/servbay-cargo"
    curl -fsSL https://sh.rustup.rs | sh -s -- -y --no-modify-path --default-toolchain stable --profile minimal
    export PATH="${CARGO_HOME}/bin:${PATH}"
    cd "${SRC_DIR}"
    export CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
    cargo build --release --locked --bin meilisearch
    cp -f target/release/meilisearch "${DEST}/bin/meilisearch"
  )
  chmod 0755 "${DEST}/bin/meilisearch"
}

build_mono() {
  (
    unset CPPFLAGS CFLAGS CXXFLAGS LDFLAGS
    cd "${SRC_DIR}"
    local stage_dir="${SRC_DIR}/_stage"
    rm -rf "${stage_dir}"
    ./configure \
      --prefix="/opt/servbay/packages/${PACKAGE_ROOT}" \
      --disable-nls \
      --disable-silent-rules \
      --with-mcs-docs=no
    make -j"${JOBS}"
    make DESTDIR="${stage_dir}" install
    cp -a "${stage_dir}/opt/servbay/packages/${PACKAGE_ROOT}/." "${DEST}/"
  )
}

build_typesense() {
  local bazel_arch
  case "$(uname -m)" in
    x86_64) bazel_arch="amd64" ;;
    aarch64|arm64) bazel_arch="arm64" ;;
    *) echo "Unsupported arch for typesense: $(uname -m)" >&2; exit 1 ;;
  esac
  curl -fsSL -o /usr/local/bin/bazel \
    "https://github.com/bazelbuild/bazelisk/releases/download/v1.25.0/bazelisk-linux-${bazel_arch}"
  chmod 0755 /usr/local/bin/bazel
  mkdir -p "${DEST}/bin"
  (
    unset CFLAGS CXXFLAGS CPPFLAGS LDFLAGS PKG_CONFIG_PATH LD_LIBRARY_PATH
    cd "${SRC_DIR}"
    bazel build --verbose_failures --jobs="${JOBS}" \
      --define=TYPESENSE_VERSION="\"${VERSION}\"" \
      //:typesense-server
    cp -f bazel-bin/typesense-server "${DEST}/bin/typesense-server"
  )
  chmod 0755 "${DEST}/bin/typesense-server"
}

case "${PKG}" in
  nginx) build_nginx ;;
  caddy) build_caddy ;;
  redis) build_redis ;;
  memcached) build_memcached ;;
  git) build_git ;;
  python) build_python ;;
  ruby) build_ruby ;;
  apache) build_apache ;;
  postgresql) build_postgresql ;;
  php) build_php ;;
  mariadb) build_mariadb ;;
  mysql) build_mysql ;;
  minio) build_minio ;;
  meilisearch) build_meilisearch ;;
  mono) build_mono ;;
  typesense) build_typesense ;;
  *)
    echo "Unsupported Linux v2 source package: ${PKG}" >&2
    exit 1
    ;;
esac

if [[ "${PKG}" != "minio" && "${PKG}" != "caddy" ]]; then
  strip_and_rewrite_origin "${DEST}"
fi

# Convert any absolute symlinks pointing inside ${DEST} (e.g. PHP 5.3/5.4 bin/phar -> ${DEST}/bin/phar.phar)
# into relative symlinks so archives never contain external staging paths rejected by Uploader.
python3 - "${DEST}" <<'PY'
import os, sys
from pathlib import Path

dest = Path(sys.argv[1]).resolve()
fixed = 0
for dirpath, dirnames, filenames in os.walk(str(dest)):
    for name in list(dirnames) + list(filenames):
        p = Path(dirpath) / name
        if not p.is_symlink():
            continue
        target = os.readlink(p)
        if not os.path.isabs(target):
            continue
        resolved = Path(target).resolve()
        try:
            resolved.relative_to(dest)
        except ValueError:
            continue
        rel = os.path.relpath(str(resolved), str(p.parent))
        p.unlink()
        p.symlink_to(rel)
        fixed += 1
if fixed:
    print(f"Rewrote {fixed} absolute staging symlink(s) to relative under {dest}")
PY

# Rewrite temporary staging shebangs (e.g. #!/work/staged/python/3.13/bin/python3.13 or
# #!/work/staged/ruby/3.4/bin/ruby) into relocatable sibling-exec headers so pip3/gem/bundle
# work from any installation root without hardcoded staging paths.
python3 - "${DEST}" <<'PY'
import os, sys
from pathlib import Path

dest = Path(sys.argv[1]).resolve()
prefix = f"#!{dest}/bin/"
rewritten = 0
candidates = []
for sub in ("bin", "sbin"):
    d = dest / sub
    if d.is_dir():
        candidates.extend(sorted(d.iterdir()))
candidates.extend(sorted(dest.glob("lib/python*/config-*/python-config.py")))
for p in candidates:
    if True:
        if p.is_symlink() or not p.is_file():
            continue
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if not raw.startswith(b"#!"):
            continue
        nl = raw.find(b"\n")
        first_raw = raw if nl == -1 else raw[:nl]
        rest = b"" if nl == -1 else raw[nl:]
        try:
            first = first_raw.decode("utf-8").rstrip("\r")
        except UnicodeDecodeError:
            continue
        if not first.startswith(prefix):
            continue
        tail = first[len(prefix):].strip()
        parts = tail.split(None, 1)
        interp = parts[0]
        extra = (" " + parts[1]) if len(parts) > 1 else ""
        rel_interp = os.path.relpath(dest / "bin" / interp, p.parent)
        if interp.startswith("python"):
            header = f"#!/bin/sh\n'''exec' \"$(dirname \"$0\")/{rel_interp}\"{extra} \"$0\" \"$@\"\n' '''"
        elif interp.startswith("ruby"):
            header = f"#!/bin/sh\nexec \"$(dirname \"$0\")/{rel_interp}\"{extra} -x \"$0\" \"$@\"\n#!ruby"
        else:
            header = f"#!/usr/bin/env {interp}{extra}"
        mode = p.stat().st_mode
        p.write_bytes(header.encode("utf-8") + rest)
        os.chmod(str(p), mode)
        rewritten += 1
if rewritten:
    print(f"Rewrote {rewritten} staged script shebang(s) under {dest}")
PY

echo "==> Staged Linux v2 source package ${PKG} ${VERSION} cleanly at ${DEST}"
