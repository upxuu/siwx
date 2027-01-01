"""四源日志聚合与 /api/logs* 蓝图（文件轨 + 任务轨 + MCP 轨 + 结构化轨）。"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

from flask import Blueprint, Response, jsonify, request

from siwx import jobs as _jobs
from siwx import logger as log
from siwx import loglevel as _loglevel
from siwx import paths as _paths

bp = Blueprint("logs_api", __name__)

_TAIL_ERR_REPORTED = {"app": False, "mcp": False}
_TAIL_CACHE_LOCK = threading.Lock()
_TAIL_CACHE: dict = {}          # key -> (path_str, size, mtime_ns, limit, rows)
_MASK_CACHE_LOCK = threading.Lock()
_MASK_CACHE: OrderedDict[str, str] = OrderedDict()


def _desensitize_cached(s: str) -> str:
    with _MASK_CACHE_LOCK:
        hit = _MASK_CACHE.get(s)
        if hit is not None:
            _MASK_CACHE.move_to_end(s)
            return hit
    masked = log.desensitize_msg(s)
    with _MASK_CACHE_LOCK:
        _MASK_CACHE[s] = masked
        if len(_MASK_CACHE) > 4096:
            _MASK_CACHE.popitem(last=False)
    return masked


def _resolve_app_log_path() -> Path:
    for h in logging.getLogger("siwx").handlers:
        p = getattr(h, "baseFilename", None)
        if p:
            return Path(p)
    return _paths.logs_dir() / "siwx.log"


def _tail_app_log(limit: int = 800) -> list:
    """读取 siwx.log 文件末尾，按文件签名缓存以减少轮询重解析。"""
    p = _resolve_app_log_path()
    if not p.is_file():
        return []
    try:
        st = p.stat()
        sig = (str(p.resolve()), st.st_size, st.st_mtime_ns, limit)
    except OSError:
        sig = None
    if sig is not None:
        with _TAIL_CACHE_LOCK:
            hit = _TAIL_CACHE.get("app")
            if hit is not None and hit[0] == sig:
                return list(hit[1])
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            block = min(size, 256 * 1024)
            f.seek(-block, 2)
            tail = f.read(block).decode("utf-8", errors="replace")
        lines = [ln for ln in tail.splitlines() if ln.strip()][-limit:]
        out = []
        for ln in lines:
            if "404 Not Found" in ln:
                continue
            ts_ms = 0
            for fmt, n in (("%Y-%m-%d %H:%M:%S", 19),
                           ("%Y-%m-%d %H:%M:%S,%f", 23)):
                try:
                    ts_ms = int(datetime.strptime(ln[:n], fmt).timestamp() * 1000)
                    break
                except (ValueError, IndexError):
                    pass  # 匹配失败则尝试下一种时间格式
            out.append([ts_ms, ln])
        if sig is not None:
            with _TAIL_CACHE_LOCK:
                _TAIL_CACHE["app"] = (sig, out)
        return list(out)
    except Exception as e:
        if not _TAIL_ERR_REPORTED["app"]:
            _TAIL_ERR_REPORTED["app"] = True
            log.error("server", f"读取 siwx.log 失败（日志页文件日志缺失）: "
                                f"{type(e).__name__}: {e}")
        return []


def tail_mcp_log_lines(limit: int = 200) -> tuple[Path, list[str]]:
    """读取 mcp.log 末尾非空行（由 api_mcp.logs 与 _tail_mcp_log 共用）。"""
    from siwx.mcp_server import _mcp_log_path
    p = _mcp_log_path()
    if not p.is_file():
        return p, []
    with open(p, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        block = min(size, 64 * 1024)
        f.seek(-block, 2)
        tail = f.read(block).decode("utf-8", errors="replace")
    lines = [ln for ln in tail.splitlines() if ln.strip()][-limit:]
    return p, lines


def _tail_mcp_log(limit: int = 500) -> list:
    """读取 MCP 日志文件末尾，转换为 [ts_ms, message] 格式（带文件签名缓存）。"""
    from siwx.mcp_server import _mcp_log_path
    p = _mcp_log_path()
    if not p.is_file():
        return []
    try:
        st = p.stat()
        sig = (str(p.resolve()), st.st_size, st.st_mtime_ns, limit)
    except OSError:
        sig = None
    if sig is not None:
        with _TAIL_CACHE_LOCK:
            hit = _TAIL_CACHE.get("mcp")
            if hit is not None and hit[0] == sig:
                return list(hit[1])
    try:
        _p, lines = tail_mcp_log_lines(limit)
        result = []
        for ln in lines:
            try:
                dt = datetime.strptime(ln[:19], "%Y-%m-%d %H:%M:%S")
                ts_ms = int(dt.timestamp() * 1000)
            except (ValueError, IndexError):
                ts_ms = 0
            result.append([ts_ms, f"[MCP] {ln}"])
        if sig is not None:
            with _TAIL_CACHE_LOCK:
                _TAIL_CACHE["mcp"] = (sig, result)
        return list(result)
    except Exception as e:
        if not _TAIL_ERR_REPORTED["mcp"]:
            _TAIL_ERR_REPORTED["mcp"] = True
            log.error("server", f"读取 mcp.log 失败（日志页 MCP 日志缺失）: "
                                f"{type(e).__name__}: {e}")
        return []


def _log_item_text(item) -> str:
    return str(item[3] if len(item) >= 4 else item[1])


_FILE_LINE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:[,.]\d+)?\s*\[(\w+)\]\s*siwx:\s*(.*)$",
    re.DOTALL)


def _log_item_level(item) -> str:
    """混合形状日志条目的级别（粗略模式过滤用）。"""
    try:
        if len(item) >= 4:
            return str(item[1]).upper()
        m = _FILE_LINE_RE.match(str(item[1] or ""))
    except (TypeError, IndexError):
        return ""
    return m.group(1).upper() if m else ""


def _dedup_key(item) -> tuple:
    """跨轨归一化去重键（秒级时间 + 模块 + 消息正文）。"""
    if len(item) >= 4:
        return (int((item[0] or 0) // 1000), f"[{item[2]}] {item[3]}")
    text = str(item[1] or "")
    m = _FILE_LINE_RE.match(text)
    if m:
        return (int((item[0] or 0) // 1000), m.group(2))
    return (int((item[0] or 0) // 1000), text)


def _desensitize_item(item):
    """对单条日志条目的文本部分脱敏（不原地改底层条目）。"""
    if len(item) >= 4:
        return [item[0], item[1], item[2], _desensitize_cached(str(item[3]))]
    return [item[0], _desensitize_cached(str(item[1]))]


def _merged_logs(limit: int, *, desensitize: bool = True,
                 start_ts=None, end_ts=None,
                 ring_logs=None, tail_app=None, tail_mcp=None) -> list:
    """合并四源日志并按时间排序（日志页与日志导出共用同一份数据）。"""
    ring = _jobs.get_ring_logs() if ring_logs is None else list(ring_logs)
    app_logs = (tail_app or _tail_app_log)(max(800, limit))
    mcp_logs = (tail_mcp or _tail_mcp_log)(500)
    structured_logs = log.get_logs(limit=limit, desensitize=False)

    rough = log.get_level() == log.LogLevel.ROUGH
    seen = set()
    merged = []
    for item in sorted(app_logs + ring + mcp_logs + structured_logs,
                       key=lambda x: x[0] or 0):
        text = _log_item_text(item)
        if "404 Not Found" in text:
            continue
        if rough and _log_item_level(item) == "DEBUG":
            continue
        if start_ts and (item[0] or 0) < start_ts:
            continue
        if end_ts and (item[0] or 0) > end_ts:
            continue
        key = _dedup_key(item)
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    if desensitize:
        merged = [_desensitize_item(item) for item in merged]
    return merged


def _log_line_text(item) -> str:
    """合并条目 → 纯文本行（导出用）。"""
    ts = (item[0] if item else 0) or 0
    body = item[3] if len(item) >= 4 else (item[1] if len(item) > 1 else "")
    if len(item) >= 4:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts / 1000)) if ts else "-"
        return f"{stamp}.{ts % 1000 if ts else 0:03d} [{str(item[1]):7}] [{item[2]}] {body}"
    if not ts:
        return str(body)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts / 1000))
    return f"{stamp}.{ts % 1000:03d} {body}"


@bp.get("/api/logs")
def api_logs():
    """返回文件日志 + 环形任务日志 + MCP 调用日志（合并按时间排序）。"""
    try:
        limit = max(1, min(int(request.args.get("limit", "2000") or 2000), 5000))
    except (TypeError, ValueError):
        return jsonify({"error": "limit 参数无效（必须是整数）"}), 400
    merged = _merged_logs(limit)
    return jsonify({"logs": merged[-limit:], "level": log.get_level().value})


@bp.post("/api/logs/client")
def api_log_client():
    """前端 JS 异常上报。"""
    data = request.get_json(silent=True) or {}
    msg = str(data.get("message") or "")[:500]
    if not msg:
        return jsonify({"ok": False, "error": "message 为空"}), 400
    parts = [msg]
    src = str(data.get("source") or "")[:300]
    if src:
        loc = f"{data.get('line', '?')}:{data.get('col', '?')}"
        parts.append(f"{src}@{loc}")
    stack = str(data.get("stack") or "")[:2000]
    if stack:
        parts.append(stack)
    kind = str(data.get("kind") or "error")[:20]
    log.warn("ui", f"[前端{kind}] {log.desensitize_msg(' | '.join(parts))}")
    return jsonify({"ok": True})


@bp.get("/api/logs/settings")
def api_log_settings():
    return jsonify({"level": log.get_level().value})


@bp.post("/api/logs/settings")
def api_log_settings_save():
    data = request.get_json(silent=True) or {}
    level = data.get("level", "rough")
    if not isinstance(level, str):
        level = "rough"
    _loglevel.apply(level, persist=True)
    return jsonify({"level": log.get_level().value})


@bp.get("/api/logs/export")
def api_log_export():
    start_ts = request.args.get("start")
    end_ts = request.args.get("end")
    desensitize = request.args.get("desensitize", "1") == "1"
    try:
        start = int(start_ts) if start_ts else None
        end = int(end_ts) if end_ts else None
    except (TypeError, ValueError):
        return jsonify({"error": "start/end 参数无效（必须是整数毫秒时间戳）"}), 400
    items = _merged_logs(20000, desensitize=desensitize, start_ts=start, end_ts=end)
    text = "\n".join(_log_line_text(it) for it in items)
    return Response(text, mimetype="text/plain",
                    headers={"Content-Disposition": "attachment; filename=siwx_log.txt"})
