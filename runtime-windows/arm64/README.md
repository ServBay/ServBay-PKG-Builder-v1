# Windows ARM64 (`windows/arm64`) Verified Build Recipes (ServBay Yes!)

All recipes below were verified end-to-end on native Windows 11 ARM64 (`10.0.26300`) with Visual Studio 2022 Build Tools (`MSVC 14.44` ARM64 + Windows SDK `10.0.26100.0`), CMake 3.31 ARM64, Ninja 1.12 ARM64, `jom 1.1.4`, Meson 1.12, Strawberry Perl 5.40, and MSYS2 `CLANGARM64` (LLVM 23).

**Stack-wide invariant**: Unified **OpenSSL 3.5 LTS** across every package (including MySQL 5.7.44 — zero OpenSSL 1.1.1).

## 1. OpenSSL 3.5.x (`OpenSSL-Windows-Portable`)
- Configure: `perl Configure VC-WIN64-ARM --prefix=E:/out/openssl no-tests`
- Parallel MSVC build (<60s): `set CL=/FS` + `jom /J 16` + `nmake install_sw`
- Verify: `verify_pe_arm64.py --root E:/out/openssl --arch arm64`

## 2. Nginx 1.29+
- 2 minimal patches:
  1. `auto/cc/msvc`: recognize ARM64 compiler banner → `NGX_MACHINE=arm64`
  2. `auto/lib/openssl/conf`: select `VC-WIN64-ARM` when `NGX_MACHINE=arm64`
- Configure with `--with-openssl-opt="no-asm no-tests"` so OpenSSL tests are skipped.
- Links PCRE2 10.45 + zlib 1.3.1 + OpenSSL 3.5 statically into a single `nginx.exe` (PE `0xAA64`).

## 3. MariaDB (10.6 – 12.x)
- **0 patches** (verified `10.6.25` & `11.8.6`, ~2m45s each).
- CMake + Ninja + MSVC ARM64 with native Windows Schannel TLS.

## 4. MySQL (5.7 / 8.0 / 8.4 / 9.x — ALL on OpenSSL 3.5 LTS)
- Common 3 patches (`8.4` / `9.x` / `8.0` / `5.7`):
  1. `cmake/ssl.cmake`: add `-arm64` to `SSL_MSVC_ARCH_SUFFIX`
  2. `storage/innobase/include/os0atomic.h`: real ARM64 memory barriers `__dmb(_ARM64_BARRIER_ISHLD)` / `__dmb(_ARM64_BARRIER_ISHST)`
  3. `storage/innobase/include/ut0crc32.h`: `#if defined(_M_ARM64)` → `CRC32_DEFAULT` (skip x86 `<nmmintrin.h>`)
  4. Optional polish: fix `MACHINE_TYPE` version string in `CMakeLists.txt` (`ARM64` instead of `x86_64`).
- Extra 1-line patch for `8.0.x` (Boost 1.77): `boost/multiprecision/cpp_int/intel_intrinsics.hpp` → `#undef BOOST_MP_HAS_IMMINTRIN_H` under `_M_ARM64`.
- Extra patches for `5.7.x` (Boost 1.59 + MSVC 14.44, linked directly to **OpenSSL 3.5.0**):
  - Include `<functional>` where `std::binary_function` is used;
  - Add `defined(_M_ARM64)` in `boost/predef/architecture/arm.h` & `boost/predef/other/endian.h` (`BOOST_ENDIAN_LITTLE_BYTE`).

## 5. PostgreSQL (10 – 19) + Extensions
- **PG 16–19 (Meson + Ninja + MSVC ARM64)** — verified `18.1` + `pgvector 0.8.1`:
  1. `src/tools/msvc_gendef.pl`: accept `aarch64` alongside `x86_64` (both single- and double-quoted checks)
  2. `src/include/storage/s_lock.h`: `#if defined(_M_ARM64)` → `__yield()`
  - `pgvector 0.8.1+`: 0 patches (`vector.dll` PE `0xAA64`).
- **PG 10–15 (MSYS2 `CLANGARM64` + Autotools)** — verified `15.15` (`initdb` + live SQL):
  1. `src/include/c.h`: exclude `__clang__` / `__aarch64__` from `__builtin_setjmp` macro (use standard `setjmp`)
  2. `src/bin/pgevent/exports.txt`: strip 32-bit stdcall `@0` suffix from `DllRegisterServer`/`DllUnregisterServer`

## 6. PHP (8.0 – 8.6) + Third-Party PECL (`PHP-Windows-Portable`)
- Official upstream deps already published at `downloads.php.net/~windows/php-sdk/deps/vs17/arm64` (176 zips) and `vs16/arm64` (146 zips).
- Use `phpsdk-vs17-arm64.bat` (`vs16` for PHP 8.0–8.3); append `brotlidec.lib brotlicommon.lib` when linking static `libcurl_a.lib`.
- PECL extensions (verified `phpredis 6.1.0` in 12s, 0 patches) build against `php-*-devel-vs17-arm64-NEON`.

## 7. Apache HTTPd 2.4.x (`Apache-Windows`)
- CMake + MSVC ARM64 (`PLATFORM=arm64`), OpenSSL 3.5 (`VC-WIN64-ARM`), APR with `-DAPR_INSTALL_PRIVATE_H=ON`, skip legacy `apr-iconv` `.mak` on ARM64.
- 2 minimal patches (already integrated into `Apache-Windows/build_all.bat`):
  1. `support/ab.c`: guard `#include <openssl/applink.c>` with `#if !defined(_M_ARM64)` (`VC-WIN64-ARM` builds `no-uplink`).
  2. `CMakeLists.txt`: replace `/base:@BaseAddr.ref,...` with `/DYNAMICBASE` (MSVC ARM64 linker rejects base addresses < 4GB with `LNK1355`).
- Verified `2.4.63`: 136/136 PE binaries (`httpd.exe`, `libhttpd.dll`, `mod_*.so`, APR/OpenSSL DLLs) pass `0xAA64` + isolated-PATH `httpd.exe -v`.

## 8. Memcached (`Memcached-Windows-Portable`)
- MSYS2 `CLANGARM64`: drop `-Werror`, add `-lcrypt32` for static OpenSSL 3 → standalone 5.6 MB `memcached.exe` (PE `0xAA64`, TLS + extstore, zero third-party DLLs).

## 9. .NET SDK (`dotnetsdk`)
- Official upstream archives: `dotnet-sdk-{ver}-win-arm64.zip` (6.0–10.0) & `dotnet-sdk-{ver}-win-x64.zip` (2.1–10.0); layout entrypoint `dotnet.exe`.

## 10. Verified Prism x64 Fallback Packages
- `redis` (`redis-windows` MSYS2 x64): live-verified on Win11 ARM64 including `BGSAVE` (`fork()` RDB persistence). Run PE checker with `--allow-prism-x64`.

## 11. Explicitly Excluded on `windows/arm64`
- `mongodb`, `mongosh`, `mongotools` (not supported on Windows ARM64 per product scope).
- `ai-gateway`, `disk-cleaner`, `mcp`, local DNS (`dnsmasq`/`unbound`) — built directly into ServBay Yes! (DNS via Rust `hickory-dns`).
- `ngrok`, `pinggy` — dropped from ServBay Yes! (v2) product scope.
