<#
.SYNOPSIS
  Build Windows native Nginx (x64 or arm64) with statically linked ModSecurity-nginx
  connector and OWASP libModSecurity v3 DLL, then run a real 200/403 WAF smoke test.

.DESCRIPTION
  Verified on Windows 11 ARM64 (UTM) and Windows x64 (MSVC + Conan 2).
  ModSecurity-nginx on MSVC does not support dynamic Nginx modules, so the connector
  is compiled statically via --add-module and libModSecurity.dll is placed alongside
  nginx.exe (mapped into nginx/sbin/ by runtime-windows/repack_v2.py).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("x64", "arm64")]
    [string]$TargetArch,

    [Parameter(Mandatory = $true)]
    [string]$NginxSrcDir,

    [Parameter(Mandatory = $true)]
    [string]$WorkDir,

    [Parameter(Mandatory = $true)]
    [string]$InstallDir,

    [Parameter(Mandatory = $true)]
    [string]$VcvarsAll,

    [string]$ModSecurityVersion = "3.0.18",
    [string]$ModSecurityNginxVersion = "1.0.5",
    [string]$Pcre2Version = "10.45",
    [string]$ZlibVersion = "1.3.1",
    [string]$OpenSslVersion = "3.5.0"
)

$ErrorActionPreference = "Stop"

$NginxSrcDir = [System.IO.Path]::GetFullPath($NginxSrcDir)
$WorkDir = [System.IO.Path]::GetFullPath($WorkDir)
$InstallDir = [System.IO.Path]::GetFullPath($InstallDir)

New-Item -ItemType Directory -Force -Path $WorkDir, $InstallDir | Out-Null

if ($TargetArch -eq "arm64") {
    $vcvarsArch = "arm64"
    $conanArch = "armv8"
    $cmakeArch = "ARM64"
} else {
    $vcvarsArch = "amd64"
    $conanArch = "x86_64"
    $cmakeArch = "x64"
}

# Detect Visual Studio CMake generator from the exact VS installation owning $VcvarsAll
$vsMajor = "17"
$vsInstallDir = Split-Path (Split-Path (Split-Path (Split-Path $VcvarsAll -Parent) -Parent) -Parent) -Parent
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
if (Test-Path $vswhere) {
    $vsJson = (& $vswhere -products * -format json | ConvertFrom-Json)
    $matched = $vsJson | Where-Object { $_.installationPath -and ([System.IO.Path]::GetFullPath($_.installationPath).TrimEnd('\') -ieq [System.IO.Path]::GetFullPath($vsInstallDir).TrimEnd('\')) } | Select-Object -First 1
    if (-not $matched) {
        $matched = $vsJson | Select-Object -First 1
    }
    if ($matched -and $matched.installationVersion -match '^(\d+)\.') {
        $vsMajor = $Matches[1]
    }
}
$cmakeGenerator = switch ($vsMajor) {
    "18" { "Visual Studio 18 2026" }
    "17" { "Visual Studio 17 2022" }
    "16" { "Visual Studio 16 2019" }
    default { "Visual Studio 17 2022" }
}
Write-Host "==> Building Windows/${TargetArch} Nginx + libModSecurity v${ModSecurityVersion} (CMake generator: ${cmakeGenerator}, -A ${cmakeArch})"

# 1. Install Conan 2 for libModSecurity dependencies
Write-Host "==> Ensuring Conan 2 is installed..."
& python -m pip install --quiet --upgrade "conan==2.35.0"
if ($LASTEXITCODE -ne 0) { throw "Failed to install Conan 2" }

# 2. Fetch OWASP ModSecurity v3 (with submodules: libinjection + mbedtls) & ModSecurity-nginx connector
$modsecDir = Join-Path $WorkDir "ModSecurity"
$modsecNginxDir = Join-Path $WorkDir "ModSecurity-nginx"

if (-not (Test-Path $modsecDir)) {
    Write-Host "==> Cloning OWASP ModSecurity v${ModSecurityVersion} (with submodules)..."
    & git clone --depth 1 --branch "v${ModSecurityVersion}" --recurse-submodules --shallow-submodules "https://github.com/owasp-modsecurity/ModSecurity.git" $modsecDir
    if ($LASTEXITCODE -ne 0) { throw "git clone ModSecurity failed" }
}
if (-not (Test-Path $modsecNginxDir)) {
    Write-Host "==> Cloning ModSecurity-nginx v${ModSecurityNginxVersion} (LF line endings)..."
    # core.autocrlf=false is required so MSYS/Git bash ./configure parses ModSecurity-nginx/config cleanly
    & git clone -c core.autocrlf=false --depth 1 --branch "v${ModSecurityNginxVersion}" "https://github.com/owasp-modsecurity/ModSecurity-nginx.git" $modsecNginxDir
    if ($LASTEXITCODE -ne 0) { throw "git clone ModSecurity-nginx failed" }
}

# 3. Ensure CMake 3.31.6 (CMake 4.x removed CMP0026 OLD policy required by Conan yajl/2.1.0)
$cmakeVer = "3.31.6"
$cmakePkgArch = if ($TargetArch -eq "arm64") { "windows-arm64" } else { "windows-x86_64" }
$cmakeDir = Join-Path $WorkDir "cmake-${cmakeVer}"
$cmakeBinDir = Join-Path $cmakeDir "bin"
if (-not (Test-Path (Join-Path $cmakeBinDir "cmake.exe"))) {
    Write-Host "==> Downloading portable CMake ${cmakeVer} (${cmakePkgArch}) for Conan/yajl compatibility..."
    $cmakeZip = Join-Path $WorkDir "cmake-${cmakeVer}-${cmakePkgArch}.zip"
    Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/Kitware/CMake/releases/download/v${cmakeVer}/cmake-${cmakeVer}-${cmakePkgArch}.zip" -OutFile $cmakeZip
    $cmakeExtract = Join-Path $WorkDir "cmake-extract"
    if (Test-Path $cmakeExtract) { Remove-Item -Recurse -Force $cmakeExtract }
    Expand-Archive -Path $cmakeZip -DestinationPath $cmakeExtract -Force
    $sub = Get-ChildItem $cmakeExtract -Directory | Select-Object -First 1
    if (Test-Path $cmakeDir) { Remove-Item -Recurse -Force $cmakeDir }
    Move-Item $sub.FullName $cmakeDir -Force
    Remove-Item -Recurse -Force $cmakeExtract, $cmakeZip -ErrorAction SilentlyContinue
}

# 3.5. Build libModSecurity.dll via Conan 2 + CMake
$modsecWin32Dir = Join-Path $modsecDir "build\win32"
$modsecBuildDir = Join-Path $modsecWin32Dir "build"
$modsecReleaseDir = Join-Path $modsecBuildDir "Release"

$buildModsecCmd = @"
@echo off
call "$VcvarsAll" $vcvarsArch || exit /b 1
set "PATH=$cmakeBinDir;%PATH%"
cmake --version || exit /b 1
conan --version || exit /b 1
conan profile detect --force || exit /b 1
cd /d "$modsecWin32Dir" || exit /b 1
conan install . -s compiler.cppstd=17 --output-folder=build --build=missing --settings=build_type=Release --settings=arch=$conanArch || exit /b 1
cd /d "$modsecBuildDir" || exit /b 1
cmake --fresh .. -G "$cmakeGenerator" -A $cmakeArch -DCMAKE_TOOLCHAIN_FILE=conan_toolchain.cmake -DUSE_ASAN=OFF || exit /b 1
cmake --build . --config Release --target libModSecurity -- /m || exit /b 1
"@
$modsecCmdPath = Join-Path $WorkDir "build-libmodsecurity.cmd"
Set-Content -Path $modsecCmdPath -Value $buildModsecCmd -Encoding ascii
& cmd.exe /c $modsecCmdPath
if ($LASTEXITCODE -ne 0) { throw "libModSecurity (${TargetArch}) build failed" }

$libModsecDll = Join-Path $modsecReleaseDir "libModSecurity.dll"
$libModsecLib = Join-Path $modsecReleaseDir "libModSecurity.lib"
if (-not (Test-Path $libModsecDll) -or -not (Test-Path $libModsecLib)) {
    throw "Expected libModSecurity.dll / libModSecurity.lib missing in $modsecReleaseDir"
}

# 4. Fetch Nginx static deps (PCRE2, zlib, OpenSSL)
$depsDir = Join-Path $WorkDir "nginx-deps"
New-Item -ItemType Directory -Force -Path "$depsDir\pcre2", "$depsDir\zlib", "$depsDir\openssl" | Out-Null
Write-Host "==> Downloading Nginx static dependencies (PCRE2 ${Pcre2Version}, zlib ${ZlibVersion}, OpenSSL ${OpenSslVersion})..."
Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/PCRE2Project/pcre2/releases/download/pcre2-${Pcre2Version}/pcre2-${Pcre2Version}.tar.gz" -OutFile "$depsDir\pcre2.tar.gz"
Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/madler/zlib/releases/download/v${ZlibVersion}/zlib-${ZlibVersion}.tar.gz" -OutFile "$depsDir\zlib.tar.gz"
Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/openssl/openssl/releases/download/openssl-${OpenSslVersion}/openssl-${OpenSslVersion}.tar.gz" -OutFile "$depsDir\openssl.tar.gz"
& tar.exe -xzf "$depsDir\pcre2.tar.gz" -C "$depsDir\pcre2" --strip-components=1
& tar.exe -xzf "$depsDir\zlib.tar.gz" -C "$depsDir\zlib" --strip-components=1
& tar.exe -xzf "$depsDir\openssl.tar.gz" -C "$depsDir\openssl" --strip-components=1

# 5. Apply ARM64 patches when targeting arm64
if ($TargetArch -eq "arm64") {
    & python -c @"
from pathlib import Path
src = Path(r'$NginxSrcDir')
msvc = src / 'auto/cc/msvc'
if msvc.is_file():
    t = msvc.read_text(encoding='utf-8')
    if 'ARM64' not in t and 'x64' in t:
        t = t.replace('amd64|x64)', 'amd64|x64|ARM64|arm64)')
        msvc.write_text(t, encoding='utf-8')
ssl_conf = src / 'auto/lib/openssl/conf'
if ssl_conf.is_file():
    t = ssl_conf.read_text(encoding='utf-8')
    if 'VC-WIN64-ARM' not in t and 'VC-WIN64A' in t:
        t = t.replace('VC-WIN64A', 'VC-WIN64-ARM')
        ssl_conf.write_text(t, encoding='utf-8')
"@
    if ($LASTEXITCODE -ne 0) { throw "Failed to patch Nginx sources for ARM64" }
}

# 6. Configure and build Nginx with static ModSecurity-nginx connector
$bash = @("C:\Program Files\Git\usr\bin\bash.exe", "C:\Program Files\Git\bin\bash.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $bash) {
    $bash = (Get-Command bash.exe -ErrorAction Stop).Source
}
$cfg = if (Test-Path (Join-Path $NginxSrcDir "auto\configure")) { "auto/configure" } else { "./configure" }

$modsecIncPosix = (Join-Path $modsecDir "headers").Replace("\", "/")
$modsecLibPosix = $modsecReleaseDir.Replace("\", "/")
$modsecNginxPosix = $modsecNginxDir.Replace("\", "/")
$depsPosix = $depsDir.Replace("\", "/")

$buildNginxCmd = @"
@echo off
call "$VcvarsAll" $vcvarsArch || exit /b 1
if exist "C:\Strawberry\perl\bin\perl.exe" set "PATH=C:\Strawberry\perl\bin;C:\Strawberry\perl\site\bin;%PATH%"
set "MODSECURITY_INC=$modsecIncPosix"
set "MODSECURITY_LIB=$modsecLibPosix"
cd /d "$NginxSrcDir" || exit /b 1
"$bash" -c "$cfg --with-cc=cl --with-pcre=$depsPosix/pcre2 --with-zlib=$depsPosix/zlib --with-openssl=$depsPosix/openssl --with-openssl-opt='no-asm no-tests' --with-http_ssl_module --with-http_v2_module --with-http_addition_module --with-http_auth_request_module --with-http_dav_module --with-http_flv_module --with-http_gunzip_module --with-http_gzip_static_module --with-http_mp4_module --with-http_random_index_module --with-http_realip_module --with-http_secure_link_module --with-http_slice_module --with-http_stub_status_module --with-http_sub_module --with-mail --with-mail_ssl_module --with-stream --with-stream_realip_module --with-stream_ssl_module --with-stream_ssl_preread_module --add-module=$modsecNginxPosix"
if errorlevel 1 exit /b 1
nmake /NOLOGO || exit /b 1
"@
$nginxCmdPath = Join-Path $WorkDir "build-nginx-waf.cmd"
Set-Content -Path $nginxCmdPath -Value $buildNginxCmd -Encoding ascii
& cmd.exe /c $nginxCmdPath
if ($LASTEXITCODE -ne 0) { throw "Nginx (${TargetArch}) build failed" }

# 7. Stage nginx.exe, libModSecurity.dll, and default conf/
New-Item -ItemType Directory -Force -Path "$InstallDir\conf" | Out-Null
Copy-Item (Join-Path $NginxSrcDir "objs\nginx.exe") (Join-Path $InstallDir "nginx.exe") -Force
Copy-Item $libModsecDll (Join-Path $InstallDir "libModSecurity.dll") -Force
Copy-Item (Join-Path $NginxSrcDir "conf\*") (Join-Path $InstallDir "conf\") -Recurse -Force

# 8. Real runtime WAF smoke test (200 allow + 403 block)
Write-Host "==> Running Windows/${TargetArch} Nginx + ModSecurity runtime WAF smoke test..."
$smokeRoot = Join-Path $WorkDir "waf-smoke"
if (Test-Path $smokeRoot) { Remove-Item -Recurse -Force $smokeRoot }
New-Item -ItemType Directory -Force -Path "$smokeRoot\html", "$smokeRoot\logs", "$smokeRoot\temp\client_body_temp", "$smokeRoot\temp\proxy_temp", "$smokeRoot\temp\fastcgi_temp", "$smokeRoot\temp\uwsgi_temp", "$smokeRoot\temp\scgi_temp" | Out-Null
Set-Content -Path "$smokeRoot\html\index.html" -Value "ok" -NoNewline -Encoding ascii

$smokeRootPosix = $smokeRoot.Replace("\", "/")
$rulesConf = @"
SecRuleEngine On
SecRule REQUEST_URI "@contains /waf-block-test" "id:1001,deny,status:403,log,phase:1"
"@
Set-Content -Path "$smokeRoot\rules.conf" -Value $rulesConf -Encoding ascii

$nginxConf = @"
worker_processes 1;
error_log logs/error.log info;
pid logs/nginx.pid;
events { worker_connections 64; }
http {
  access_log logs/access.log;
  client_body_temp_path temp/client_body_temp;
  proxy_temp_path temp/proxy_temp;
  fastcgi_temp_path temp/fastcgi_temp;
  uwsgi_temp_path temp/uwsgi_temp;
  scgi_temp_path temp/scgi_temp;
  server {
    listen 127.0.0.1:18089;
    root html;
    modsecurity on;
    modsecurity_rules_file $smokeRootPosix/rules.conf;
    location / { try_files `$uri `$uri/ =404; }
  }
}
"@
Set-Content -Path "$smokeRoot\nginx.conf" -Value $nginxConf -Encoding ascii

$nginxExe = Join-Path $InstallDir "nginx.exe"
& $nginxExe -t -p "$smokeRootPosix/" -c "$smokeRootPosix/nginx.conf"
if ($LASTEXITCODE -ne 0) { throw "Nginx WAF smoke config test (-t) failed" }

$proc = Start-Process -FilePath $nginxExe -ArgumentList "-p", "$smokeRootPosix/", "-c", "$smokeRootPosix/nginx.conf" -PassThru -WindowStyle Hidden
try {
    Start-Sleep -Seconds 2
    $okResp = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:18089/index.html" -TimeoutSec 5
    if ($okResp.StatusCode -ne 200) {
        throw "Expected HTTP 200 for /index.html, got $($okResp.StatusCode)"
    }
    $blockedCode = 0
    try {
        $blkResp = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:18089/waf-block-test" -TimeoutSec 5
        $blockedCode = $blkResp.StatusCode
    } catch {
        if ($_.Exception.Response) {
            $blockedCode = [int]$_.Exception.Response.StatusCode
        }
    }
    if ($blockedCode -ne 403) {
        throw "Expected HTTP 403 for /waf-block-test, got $blockedCode"
    }
    Write-Host "==> Windows/${TargetArch} Nginx WAF smoke test PASSED (allow=200, blocked=403)"
} finally {
    try { & $nginxExe -p "$smokeRootPosix/" -c "$smokeRootPosix/nginx.conf" -s quit 2>$null } catch {}
    Start-Sleep -Milliseconds 500
    if ($proc -and -not $proc.HasExited) {
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
    }
    Remove-Item -Recurse -Force $smokeRoot -ErrorAction SilentlyContinue
}
