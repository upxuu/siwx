"""条款版本检查 API（启动时由前端调用）。

- `GET /api/legal/check`：比对远端 manifest 与本地版本；过时则下载并净化，
  结果写入 data_dir()/legal/；任何网络失败都返回 outdated=False（静默降级）。
- `GET /api/legal/text`：返回上次下载并净化过的条款片段（没有则 404）。
"""
from __future__ import annotations

import threading
import time

from flask import Blueprint, Response, jsonify, request

from siwx import legal

bp = Blueprint("legal_api", __name__, url_prefix="/api/legal")

# force=1 会绕过 legal 模块的 6h 缓存直连远端；限制最短触发间隔防高频打源
FORCE_MIN_INTERVAL = 10.0
_force_lock = threading.Lock()
_force_state = {"last": 0.0}


def _allow_force() -> bool:
    """节流 force 刷新：间隔内回退为普通 check（走进程内缓存）。"""
    now = time.monotonic()
    with _force_lock:
        if now - float(_force_state.get("last") or 0.0) < FORCE_MIN_INTERVAL:
            return False
        _force_state["last"] = now
        return True


@bp.get("/check")
def check():
    raw = request.args.get("force")
    if raw is not None and raw not in ("", "0", "1"):
        return jsonify({"error": "force 参数非法（仅支持 0/1）"}), 400
    force = raw == "1"
    if force and not _allow_force():
        force = False
    return jsonify(legal.check(force=force))


@bp.get("/text")
def text():
    got = legal.cached_text()
    if not got:
        return jsonify({"error": "尚无本地缓存的远端条款"}), 404
    version, body = got
    resp = Response(body, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Legal-Version"] = version
    return resp
