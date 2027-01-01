"""免责声明（协议）版本检查：启动时比对远端版本，必要时下发新文本。

需求：应用每次启动都检查一次本地内置的条款版本是否过时；过时就把新版本
拉到本地，并让用户在应用内重新确认。

设计要点：

- **不阻塞启动**：检查是异步的，失败静默（离线/公司网络/镜像不可达都正常）；
- **白名单 + HTTPS**：只允许从本仓库的权威 GitHub 源（raw.githubusercontent.com /
  github.com）拉取，路径必须以 `/ImUpXuu/SIWX/` 开头（防 SSRF）；拒绝 `..`、
  编码点段、userinfo、非 443 端口，重定向逐跳重新校验（禁止 https->http 降级）；
  带大小上限与超时；第三方反代 raw.gh.1s.fan 不再作为 manifest 信任源
  （禁止镜像 manifest 与其自带 sha256 同源自证）；
- **服务端净化**：远端 HTML 只保留排版类标签（p/b/ul/li/h4/code/br 等），
  属性一律丢弃、script/style 连内容一起丢弃——远端内容永远不执行脚本；
- **完整性**：manifest 给出 sha256 时按其校验（普通换行归一化后计算，避免
  CRLF/LF 差异导致误判）；这一层用来防中间人替换；
- **落盘到 data_dir()**：只写用户数据目录，不改打包目录里的只读文件；
  `state.json` 与条款 HTML 均原子写入，版本号先严格正则校验。

manifest（仓库根 `legal.json`）字段：

    {"version": "20261205",
     "text_url": "https://raw.githubusercontent.com/ImUpXuu/SIWX/main/siwx/ui/pages/disclaimer.html",
     "sha256": "<64 位十六进制>"}
"""
from __future__ import annotations

import hashlib
import html as _html
import json
import os
import posixpath
import re
import tempfile
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

from siwx import logger as _slog

# 本地内置条款版本：必须与 siwx/ui/app.js 的 DISCLAIMER_VERSION 一致
# （tests/test_legal_check.py 守护两者相等）。
LOCAL_VERSION = "20261205"

# 与 auto_update 同口径：只信任权威源，第三方反代不再进入 manifest 来源
# （镜像 manifest 与其自带 sha256 同源即自证，无法提供任何可信保障）。
MANIFEST_URLS = (
    "https://raw.githubusercontent.com/ImUpXuu/SIWX/main/legal.json",
)
ALLOWED_HOSTS = frozenset({"raw.githubusercontent.com", "github.com"})
ALLOWED_PATH_PREFIX = "/ImUpXuu/SIWX/"
_REPO_RELEASES_PREFIX = "/ImUpXuu/SIWX/releases/"
TIMEOUT = 5.0
MAX_MANIFEST_BYTES = 64 * 1024
MAX_TEXT_BYTES = 512 * 1024
CACHE_TTL = 6 * 3600          # 同一进程内 6 小时内不重复请求
USER_AGENT = "stories-in-wx"

_ALLOWED_TAGS = frozenset({
    "p", "b", "strong", "em", "i", "u", "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "code", "br",
})
# 这些标签连同内容整体丢弃（不渲染其中文本）
_DROP_WITH_CONTENT = frozenset({"script", "style", "iframe", "object", "embed"})
_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_VERSION_RE = re.compile(r"^[0-9]{4,12}$")
# version 会被拼进文件名（disclaimer-<version>.html）：只允许安全版本字符，
# 拒绝路径分隔符、点段、空白、引号与命令元字符。
_SAFE_VERSION_RE = re.compile(
    r"^(?:[0-9]{4,12}|[0-9]+(?:\.[0-9]+){1,3}"
    r"(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?)$")

_state = {"ts": 0.0, "manifest": None, "source": ""}


# ── 基础工具 ────────────────────────────────────────────────────────

def valid_version(v) -> bool:
    """条款版本号是否可安全用于拼接文件名 / state.json。"""
    return (isinstance(v, str) and 1 <= len(v) <= 32
            and ".." not in v and bool(_SAFE_VERSION_RE.fullmatch(v)))


def version_tuple(v: str):
    """把日期型版本（如 20261205）或点分版本转成可比较元组；非法返回 ()。"""
    s = str(v or "").strip()
    if not s:
        return ()
    if _VERSION_RE.match(s):
        return tuple(int(c) for c in s)
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", s):
        return tuple(int(seg) for seg in s.split("."))
    return ()


def is_newer(remote: str, local: str) -> bool:
    a, b = version_tuple(remote), version_tuple(local)
    return bool(a) and bool(b) and a > b


def _normalize(data: bytes) -> bytes:
    """去掉 UTF-8 BOM，并把换行统一为 LF（sha256 按归一化结果计算）。"""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _path_is_clean(path: str) -> bool:
    """路径不得含 //、编码点段（%2e/%2f/%5c）、点段（. / ..）或反斜杠。"""
    if not path.startswith("/") or "//" in path:
        return False
    low = path.lower()
    if "%2e" in low or "%2f" in low or "%5c" in low:
        return False
    try:
        decoded = unquote(path)
    except Exception:  # noqa: BLE001 编码非法按不安全处理
        return False
    if "\\" in decoded or "//" in decoded:
        return False
    if any(seg in (".", "..") for seg in decoded.split("/")):
        return False
    decoded2 = unquote(decoded)
    if decoded2 != decoded and any(
            seg in (".", "..") for seg in decoded2.split("/")):
        return False
    return True


def _check_url(url: str) -> str | None:
    """白名单/协议/路径校验；不合法返回原因字符串。"""
    if not isinstance(url, str) or not url:
        return "URL 为空或类型非法"
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        return "URL 含空白或控制字符"
    if "\\" in url:
        return "URL 含反斜杠"
    try:
        parts = urlsplit(url)
    except ValueError:
        return "URL 解析失败"
    if (parts.scheme or "").lower() != "https":
        return "仅允许 https"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return "不允许 userinfo"
    try:
        port = parts.port
    except ValueError:
        return "端口非法"
    if port not in (None, 443):
        return "仅允许 443 端口"
    host = (parts.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        return f"主机不在白名单: {host}"
    path = parts.path or ""
    if not _path_is_clean(path):
        return f"路径含非法片段: {path}"
    norm = posixpath.normpath(unquote(path))
    if not norm.startswith("/") or norm.startswith("//"):
        return f"路径非法: {path}"
    if any(seg in (".", "..") for seg in norm.split("/")):
        return f"路径含点段: {path}"
    if host == "github.com":
        if not norm.startswith(_REPO_RELEASES_PREFIX):
            return f"路径不在允许前缀内: {path}"
    elif not norm.startswith(ALLOWED_PATH_PREFIX):
        return f"路径不在允许前缀内: {path}"
    return None


class _StrictRedirectHandler(urllib.request.HTTPRedirectHandler):
    """逐跳重定向白名单：目标必须重新通过 _check_url，禁止 https->http 降级。"""

    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        prev = getattr(req, "full_url", "") or ""
        target = urljoin(prev, newurl or "")
        reason = _check_url(target)
        if reason:
            _slog.warn("legal", f"拒绝不安全重定向: {prev} -> {target}（{reason}）")
            raise urllib.error.HTTPError(
                target, code, f"redirect rejected: {reason}", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, target)


def _https_get(url: str, limit: int, timeout: float = TIMEOUT) -> bytes:
    reason = _check_url(url)
    if reason:
        raise OSError(reason)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    opener = urllib.request.build_opener(_StrictRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"响应超过上限 {limit} 字节")
    return data


# ── HTML 净化 ───────────────────────────────────────────────────────

class _Sanitizer(HTMLParser):
    """只保留排版类标签与纯文本；所有属性、注释、脚本一概丢弃。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._drop_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _DROP_WITH_CONTENT:
            self._drop_depth += 1
            return
        if self._drop_depth:
            return
        if tag in _ALLOWED_TAGS:
            self.parts.append(f"<{tag}>")

    def handle_startendtag(self, tag, attrs):
        if self._drop_depth:
            return
        if tag.lower() in ("br",):
            self.parts.append("<br>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _DROP_WITH_CONTENT:
            if self._drop_depth:
                self._drop_depth -= 1
            return
        if self._drop_depth:
            return
        if tag in _ALLOWED_TAGS and tag not in ("br",):
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if self._drop_depth:
            return
        self.parts.append(_html.escape(data, quote=False))

    def handle_comment(self, data):
        return


def sanitize_html(raw: str) -> str:
    """远端 HTML → 安全片段（仅排版标签 + 转义文本）。"""
    p = _Sanitizer()
    p.feed(raw or "")
    p.close()
    out = "".join(p.parts)
    return out[:MAX_TEXT_BYTES]


# ── 远端 manifest 与文本 ────────────────────────────────────────────

def _cache_dir() -> Path:
    from siwx import paths
    return paths.data_dir() / "legal"


def _manifest(force: bool = False) -> dict | None:
    now = time.time()
    if not force and _state["manifest"] and now - _state["ts"] < CACHE_TTL:
        return _state["manifest"]
    for url in MANIFEST_URLS:
        # 源地址本身也必须过白名单（防被环境/local override 注入镜像源）
        reason = _check_url(url)
        if reason:
            _slog.warn("legal", f"manifest 源不在白名单，已跳过 {url}: {reason}")
            continue
        try:
            raw = _https_get(url, MAX_MANIFEST_BYTES)
        except Exception as e:  # noqa: BLE001 单源失败换下一个
            _slog.detailed("legal", f"manifest 拉取失败 {url}: {type(e).__name__}: {e}")
            continue
        try:
            data = json.loads(_normalize(raw).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            _slog.detailed("legal", f"manifest 解析失败 {url}: {e}")
            continue
        if not isinstance(data, dict) or not data.get("version"):
            _slog.detailed("legal", f"manifest 结构异常 {url}")
            continue
        if not valid_version(data.get("version")):
            _slog.warn("legal", f"manifest 版本号非法，已忽略 {url}: "
                                f"{data.get('version')!r}")
            continue
        _state.update({"ts": now, "manifest": data, "source": url})
        return data
    return None


def _atomic_write_text(path: Path, text: str) -> None:
    """同目录 mkstemp + os.replace 原子写文本（避免写半截损坏缓存）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent),
                                     prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass  # 临时文件清理失败不掩盖主异常
        raise


def _save_text(version: str, text: str) -> None:
    if not valid_version(version):
        raise ValueError(f"非法条款版本号，拒绝落盘: {version!r}")
    from siwx import paths
    d = _cache_dir()
    d.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(d / f"disclaimer-{version}.html", text)
    paths.atomic_write_json(d / "state.json", {
        "version": version,
        "saved_at": int(time.time()),
    })


def download_text(url: str, expect_sha: str | None) -> str:
    """拉取并净化远端条款；sha256 不符或内容异常时抛错（调用方放弃采用）。"""
    raw = _https_get(url, MAX_TEXT_BYTES)
    norm = _normalize(raw)
    if expect_sha:
        if not _SHA_RE.match(expect_sha):
            raise OSError("manifest 的 sha256 格式非法")
        got = hashlib.sha256(norm).hexdigest()
        if got.lower() != expect_sha.lower():
            raise OSError("条款文本 sha256 校验失败（可能被篡改或版本不匹配）")
    text = sanitize_html(norm.decode("utf-8", errors="replace"))
    if len(text.strip()) < 64:
        raise OSError("远端条款内容异常（过短），拒绝采用")
    return text


def check(local_version: str | None = None, force: bool = False) -> dict:
    """比对远端版本；过时则下载并落地。任何失败都静默降级（outdated=False）。"""
    local = local_version or LOCAL_VERSION
    out = {"local": local, "remote": None, "outdated": False, "error": ""}
    try:
        man = _manifest(force=force)
        if not man:
            out["error"] = "manifest 不可用（离线或网络受限）"
            return out
        remote = str(man.get("version") or "").strip()
        if not valid_version(remote):
            out["error"] = f"manifest 版本非法: {remote!r}"
            return out
        out["remote"] = remote
        if not is_newer(remote, local):
            return out
        text_url = str(man.get("text_url") or "")
        sha = man.get("sha256")
        text = download_text(text_url, sha if isinstance(sha, str) else None)
        _save_text(remote, text)
        out["outdated"] = True
        out["text_url"] = text_url
        return out
    except Exception as e:  # noqa: BLE001 启动路径绝不因网络问题报错
        out["error"] = f"{type(e).__name__}: {e}"
        _slog.detailed("legal", f"条款检查失败（静默降级）: {out['error']}")
        return out


def cached_text() -> tuple[str, str] | None:
    """读取上次下载并净化的条款 → (version, html)；没有则 None。

    state.json 损坏、非 dict 或版本号非法时安全返回 None（不抛 500）。"""
    d = _cache_dir()
    try:
        state = json.loads((d / "state.json").read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            return None
        version = state.get("version")
        if not isinstance(version, str) or not valid_version(version):
            return None
        p = d / f"disclaimer-{version}.html"
        from siwx import validate
        if not validate.within(p, d):
            return None
        if p.is_file():
            return version, p.read_text(encoding="utf-8")
    except (OSError, ValueError, TypeError):
        return None
    return None


def reset_cache() -> None:
    """测试用：清空进程内 manifest 缓存。"""
    _state.update({"ts": 0.0, "manifest": None, "source": ""})
