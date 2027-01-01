#!/bin/bash
# stories-in-wx macOS 自动更新脚本
# 用法: bash scripts/update_mac.sh
#
# 信任模型：仅信任权威源 raw.githubusercontent.com / github.com；
# 第三方反代不再作为默认信任源。版本号严格校验后才允许拼 URL/路径；
# 所有下载强制 https 且限制重定向次数，禁止 https->http 降级。

set -euo pipefail

REPO="ImUpXuu/SIWX"
GITHUB_RAW="https://raw.githubusercontent.com/${REPO}/main"
GITHUB_RELEASE_BASE="https://github.com/${REPO}/releases/download"
DIR="$(cd "$(dirname "$0")/.." && pwd)"

CURL_SECURE=(-fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 --max-redirs 5)

echo "============================================"
echo "  stories-in-wx 自动更新 (macOS)"
echo "============================================"
echo ""

# ── 1. 获取远程版本信息（仅权威源 raw.githubusercontent.com）──
echo "[1/5] 检查新版本..."
REMOTE_JSON=$(curl "${CURL_SECURE[@]}" --connect-timeout 10 -m 30 "${GITHUB_RAW}/version.json" 2>/dev/null) || {
    echo "[错误] 无法获取版本信息，请检查网络连接"
    exit 1
}
NEW_VER=$(printf '%s' "${REMOTE_JSON}" | python3 -c '
import json, re, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(1)
v = data.get("version") if isinstance(data, dict) else None
if not isinstance(v, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", v):
    sys.exit(1)
print(v)
') || { echo "[错误] 远程版本号格式非法，已拒绝更新"; exit 1; }
if [ -z "${NEW_VER}" ]; then
    echo "[错误] 无法解析版本号，已拒绝更新"
    exit 1
fi
echo "      新版本: v${NEW_VER}"

# ── 2. 下载新产物（URL 固定为权威 github.com 本仓库 release 路径）──
ASSET_URL="${GITHUB_RELEASE_BASE}/v${NEW_VER}/stories-in-wx-v${NEW_VER}-macos.dmg"
DMG_NAME="stories-in-wx-v${NEW_VER}-macos.dmg"
DMG_FILE="${DIR}/${DMG_NAME}"

# 资产 URL 再做一次白名单/路径自检（防版本拼接异常）
python3 -c '
import sys
from urllib.parse import urlsplit
u = sys.argv[1]
p = urlsplit(u)
if (p.scheme != "https" or p.port not in (None, 443)
        or p.username is not None or p.password is not None
        or "@" in p.netloc or "\\" in u or ".." in u
        or (p.hostname or "").lower() != "github.com"
        or not p.path.startswith("/ImUpXuu/SIWX/releases/")
        or "//" in p.path or not p.path.endswith("macos.dmg")):
    sys.exit(1)
' "${ASSET_URL}" || { echo "[错误] 资产地址不在白名单，已拒绝更新"; exit 1; }

echo "[2/5] 下载新产物..."
EFFECTIVE_URL=$(curl "${CURL_SECURE[@]}" --connect-timeout 10 -m 300 -w '%{url_effective}' "${ASSET_URL}" -o "${DMG_FILE}" 2>/dev/null) || {
    rm -f "${DMG_FILE}"
    echo "[错误] 下载失败，请检查网络或手动下载"
    exit 1
}
case "${EFFECTIVE_URL}" in
    https://github.com/*|https://objects.githubusercontent.com/*|https://release-assets.githubusercontent.com/*) ;;
    *)
        rm -f "${DMG_FILE}"
        echo "[错误] 下载重定向到非白名单主机，已拒绝"
        exit 1
        ;;
esac
echo "      下载完成: ${DMG_FILE}"

# ── 3. 校验 SHA-256 ────────────────────────────
echo "[3/5] 校验文件完整性..."
SHA_URL=$(printf '%s' "${REMOTE_JSON}" | python3 -c '
import json, re, sys
from urllib.parse import urlsplit
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(1)
u = data.get("sha256") if isinstance(data, dict) else None
if not isinstance(u, str) or not u or not re.fullmatch(r"[A-Za-z0-9._~:/-]+", u):
    sys.exit(1)
if ".." in u or "\\" in u or "@" in u:
    sys.exit(1)
try:
    p = urlsplit(u)
    port = p.port
except ValueError:
    sys.exit(1)
host = (p.hostname or "").lower()
ok = (
    p.scheme == "https" and port in (None, 443)
    and p.username is None and p.password is None
    and host in ("github.com", "raw.githubusercontent.com")
    and "//" not in p.path
    and all(seg not in (".", "..") for seg in p.path.split("/"))
)
if host == "github.com":
    ok = ok and p.path.startswith("/ImUpXuu/SIWX/releases/")
else:
    ok = ok and p.path.startswith("/ImUpXuu/SIWX/")
if not ok:
    sys.exit(1)
print(u)
') || {
    rm -f "${DMG_FILE}"
    echo "[错误] SHA 清单地址不在白名单，已拒绝校验"
    exit 1
}

SHA_FILE="$(mktemp "${TMPDIR:-/tmp}/siwx_sha.XXXXXX")"
SHA_EFFECTIVE=$(curl "${CURL_SECURE[@]}" --connect-timeout 10 -m 30 -w '%{url_effective}' "${SHA_URL}" -o "${SHA_FILE}" 2>/dev/null) || {
    rm -f "${DMG_FILE}" "${SHA_FILE}"
    echo "[错误] SHA 清单下载失败"
    exit 1
}
case "${SHA_EFFECTIVE}" in
    https://github.com/*|https://raw.githubusercontent.com/*|https://objects.githubusercontent.com/*|https://release-assets.githubusercontent.com/*) ;;
    *)
        rm -f "${DMG_FILE}" "${SHA_FILE}"
        echo "[错误] SHA 清单重定向到非白名单主机，已拒绝"
        exit 1
        ;;
esac

EXPECTED_SHA=$(python3 -c '
import re, sys
name, path = sys.argv[1], sys.argv[2]
for line in open(path, encoding="utf-8", errors="replace"):
    parts = line.split()
    if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
        fname = parts[-1].lstrip("*").rsplit("/", 1)[-1]
        if fname == name:
            print(parts[0].lower())
            break
' "${DMG_NAME}" "${SHA_FILE}")
rm -f "${SHA_FILE}"
ACTUAL_SHA=$(shasum -a 256 "${DMG_FILE}" | awk '{print $1}' | tr 'A-F' 'a-f')
if [ -z "${EXPECTED_SHA}" ] || [ "${EXPECTED_SHA}" != "${ACTUAL_SHA}" ]; then
    rm -f "${DMG_FILE}"
    echo "[警告] SHA-256 校验失败"
    echo "  期望: ${EXPECTED_SHA}"
    echo "  实际: ${ACTUAL_SHA}"
    exit 1
fi
echo "      校验通过"

# ── 4. 挂载 DMG 并替换 ────────────────────────
echo "[4/5] 替换旧版本..."
# 杀掉旧进程
pkill -f "stories-in-wx" 2>/dev/null || true
sleep 2

# 挂载
MOUNT_POINT=$(hdiutil attach "${DMG_FILE}" -readonly -nobrowse | tail -1 | awk '{print $3}')
sleep 1

# 备份旧版本
if [ -d "${DIR}/stories-in-wx.app" ]; then
    cp -R "${DIR}/stories-in-wx.app" "${DIR}/stories-in-wx.backup.app" 2>/dev/null || true
fi

# 替换
rm -rf "${DIR}/stories-in-wx.app"
cp -R "${MOUNT_POINT}/stories-in-wx.app" "${DIR}/"

# 卸载
hdiutil detach "${MOUNT_POINT}" -quiet 2>/dev/null || true
echo "      替换完成"

# ── 5. 清理并启动 ──────────────────────────────
echo "[5/5] 启动新版本..."
rm -f "${DMG_FILE}"

echo ""
echo "============================================"
echo "  更新完成！正在启动 stories-in-wx..."
echo "============================================"
open "${DIR}/stories-in-wx.app" --args serve 2>/dev/null || true
sleep 3
exit 0
