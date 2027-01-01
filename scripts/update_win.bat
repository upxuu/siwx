@echo off
chcp 65001 >nul 2>&1
setlocal EnableExtensions DisableDelayedExpansion
title stories-in-wx 自动更新

echo ============================================
echo   stories-in-wx 自动更新
echo ============================================
echo.

set "REPO=ImUpXuu/SIWX"
set "GH_RAW=https://raw.githubusercontent.com/%REPO%/main"
set "GH_RELEASE=https://github.com/%REPO%/releases/download"
set "VJSON=%TEMP%\siwx_version.json"
set "VER_TXT=%TEMP%\siwx_newver.txt"
set "SHA_URL_TXT=%TEMP%\siwx_sha_url.txt"
set "SHA_FILE=%TEMP%\siwx_sha256.txt"

REM ── 1. 获取远程版本信息（仅权威源 raw.githubusercontent.com）─────
echo [1/5] 检查新版本...
call :fetch_version_json "%VJSON%"
if errorlevel 1 goto :no_version

REM 严格校验版本号：仅允许数字与单个点，拒绝 .. / & / | / 换行等元字符
python -c "import json,re,sys; d=json.load(open(sys.argv[1],encoding='utf-8')); v=d.get('version') if isinstance(d,dict) else None; ok=isinstance(v,str) and bool(re.fullmatch(r'[0-9]+(?:[.][0-9]+){1,3}',v)); sys.exit(0) if ok else 1" "%VJSON%"
if errorlevel 1 goto :bad_version
python -c "import json,sys; d=json.load(open(sys.argv[1],encoding='utf-8')); print(d['version'])" "%VJSON%" > "%VER_TXT%"
set /p NEW_VER=<"%VER_TXT%"
if not defined NEW_VER goto :bad_version
echo       新版本: v%NEW_VER%

REM ── 2. 下载新产物（URL 固定为权威 github.com 本仓库 release 路径）──
set "ASSET_URL=%GH_RELEASE%/v%NEW_VER%/stories-in-wx-v%NEW_VER%-windows-x64.exe"
set "DEST=%~dp0..\stories-in-wx-v%NEW_VER%-windows-x64.exe"

echo [2/5] 下载新产物...
curl -fsSL --proto "=https" --proto-redir "=https" --tlsv1.2 --max-redirs 5 --connect-timeout 10 -m 300 "%ASSET_URL%" -o "%DEST%" 2>nul
if errorlevel 1 goto :bad_download
echo       下载完成: %DEST%

REM ── 3. 校验 SHA-256 ────────────────────────────
echo [3/5] 校验文件完整性...
call :fetch_version_json "%VJSON%"
if errorlevel 1 goto :no_version

REM SHA 清单 URL 必须落在权威白名单且路径不含 .. / 编码点段 / 元字符
python -c "import json,re,sys; from urllib.parse import urlsplit; d=json.load(open(sys.argv[1],encoding='utf-8')); u=d.get('sha256') if isinstance(d,dict) else None; ok=isinstance(u,str) and bool(u) and bool(re.fullmatch(r'[A-Za-z0-9._~:/-]+',u)) and '..' not in u and '@' not in u and chr(92) not in u and chr(37) not in u; p=urlsplit(u) if ok else None; host=(p.hostname or '').lower() if p else ''; ok=ok and p.scheme=='https' and p.port in (None,443) and p.username is None and p.password is None and host in ('github.com','raw.githubusercontent.com') and '//' not in p.path and all(s not in ('.','..') for s in p.path.split('/')); ok=ok and (p.path.startswith('/ImUpXuu/SIWX/releases/') if host=='github.com' else p.path.startswith('/ImUpXuu/SIWX/')); sys.exit(0) if ok else 1" "%VJSON%"
if errorlevel 1 goto :bad_sha_url
python -c "import json,sys; d=json.load(open(sys.argv[1],encoding='utf-8')); print(d['sha256'])" "%VJSON%" > "%SHA_URL_TXT%"
set /p SHA_URL=<"%SHA_URL_TXT%"
if not defined SHA_URL goto :bad_sha_url

curl -fsSL --proto "=https" --proto-redir "=https" --tlsv1.2 --max-redirs 5 --connect-timeout 10 -m 30 "%SHA_URL%" -o "%SHA_FILE%" 2>nul
if errorlevel 1 goto :bad_download

set "DL_HASH="
for /f "tokens=1" %%h in ('certutil -hashfile "%DEST%" SHA256 ^| findstr /v /i "hash"') do if not defined DL_HASH set "DL_HASH=%%h"
if not defined DL_HASH goto :bad_sha
if not "%DL_HASH:~63%"=="" goto :hash_len_ok
goto :bad_sha
:hash_len_ok
if not "%DL_HASH:~64%"=="" goto :bad_sha
echo %DL_HASH%| findstr /r "^[0-9a-fA-F][0-9a-fA-F]*$" >nul || goto :bad_sha
findstr /i /c:"%DL_HASH%" "%SHA_FILE%" >nul 2>&1
if errorlevel 1 goto :bad_sha
echo       校验通过

REM ── 4. 替换旧版本 ──────────────────────────────
echo [4/5] 替换旧版本...
taskkill /f /im stories-in-wx*.exe /t 2>nul
timeout /t 2 /nobreak >nul

REM 备份旧版本
if exist "%~dp0..\stories-in-wx.exe" (
    copy /y "%~dp0..\stories-in-wx.exe" "%~dp0..\stories-in-wx.backup.exe" >nul 2>&1
)

REM 替换
copy /y "%DEST%" "%~dp0..\stories-in-wx.exe" >nul 2>&1
if errorlevel 1 (
    echo [错误] 替换失败，可能需要管理员权限
    pause
    exit /b 1
)
echo       替换完成

REM ── 5. 清理并启动 ──────────────────────────────
echo [5/5] 启动新版本...
del "%DEST%" 2>nul
del "%VJSON%" 2>nul
del "%VER_TXT%" 2>nul
del "%SHA_FILE%" 2>nul
del "%SHA_URL_TXT%" 2>nul

echo.
echo ============================================
echo   更新完成！正在启动 stories-in-wx...
echo ============================================
start "" "%~dp0..\stories-in-wx.exe" serve
timeout /t 3 /nobreak >nul
exit /b 0

REM ── 错误出口 ───────────────────────────────────
:no_version
echo [错误] 无法获取版本信息，请检查网络连接
pause
exit /b 1

:bad_version
echo [错误] 远程版本号格式非法，已拒绝更新
pause
exit /b 1

:bad_sha_url
echo [错误] SHA 清单地址不在白名单，已拒绝校验
pause
exit /b 1

:bad_download
echo [错误] 下载失败，请检查网络或手动下载
pause
exit /b 1

:bad_sha
echo [警告] SHA-256 校验失败，文件可能损坏
pause
exit /b 1

REM ── 子程序：取 version.json（仅权威源 raw.githubusercontent.com）──
:fetch_version_json
set "SIWX_VJSON_OUT=%~1"
curl -fsSL --proto "=https" --proto-redir "=https" --tlsv1.2 --max-redirs 5 --connect-timeout 10 -m 30 "%GH_RAW%/version.json" -o "%SIWX_VJSON_OUT%" 2>nul
if errorlevel 1 exit /b 1
exit /b 0
