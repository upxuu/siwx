"""Flask 应用工厂（无导入期副作用）—— 中间件、蓝图注册、静态页面与状态缓存。"""
from __future__ import annotations

import html
import logging
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from flask import Flask, Response, abort, g, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

from siwx import jobs as _jobs
from siwx import keystore, logger as log
from siwx import paths as _paths
from siwx import validate
from siwx.api_media_backup import bp as media_backup_bp
from siwx.discover import (
    add_manual_data_dir, find_account_conflicts, find_wechat_data_dirs,
    find_wechat_pids, load_manual_data_dirs,
)
from siwx.log_view import bp as logs_bp
from siwx.logging_setup import flush_logs as _flush_logs
from siwx.sqlcipher import collect_db_files

_siwx_logger = logging.getLogger("siwx")

# /api/run 允许的任务模式（与 jobs._JOB_HANDLERS 的全部模式一致）
_RUN_MODES = frozenset({"keys", "decrypt", "auto", "sync", "export",
                        "convert", "sns_export"})
_WORKERS_MIN, _WORKERS_MAX = 1, 32


def _resolve_find_wechat_pids():
    """兼容测试对 siwx.app_factory / siwx.server / siwx.discover 的进程枚举打桩。"""
    if find_wechat_pids is not _ORIG_FIND_WECHAT_PIDS:
        return find_wechat_pids
    srv = sys.modules.get("siwx.server")
    if srv is not None:
        fn = getattr(srv, "find_wechat_pids", None)
        if fn is not None and fn is not _ORIG_FIND_WECHAT_PIDS:
            return fn
    disc = sys.modules.get("siwx.discover")
    if disc is not None:
        fn = getattr(disc, "find_wechat_pids", None)
        if fn is not None and fn is not _ORIG_FIND_WECHAT_PIDS:
            return fn
    return find_wechat_pids


_ORIG_FIND_WECHAT_PIDS = find_wechat_pids


def _ui_dir() -> Path:
    """PyInstaller 打包后资源在 _MEIPASS，源码运行时在 siwx/ui。"""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "ui"
    return Path(__file__).resolve().parent / "ui"


UI_DIR = _ui_dir()

_BOUND = {"host": "127.0.0.1", "trust_lan": False}
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})

# ── /api/status 与 TUI 状态栏共享的账号扫描短 TTL 缓存（8s）──────
_STATUS_SCAN_TTL = 8.0
_status_scan_cache = {"ts": 0.0, "value": None}
_status_scan_lock = threading.Lock()


def _invalidate_status_scan() -> None:
    """密钥/账号可能已变化（任务结束、手动目录增删）：下个状态查询重新扫描。"""
    with _status_scan_lock:
        _status_scan_cache["ts"] = 0.0
        _status_scan_cache["value"] = None


_jobs.register_job_finish_callback(_invalidate_status_scan)


def _scan_status_snapshot() -> dict:
    """全量账号扫描 + 微信进程检测（/api/status 与 TUI 状态栏共享）。"""
    accounts = []
    manual_set = {str(Path(db).resolve()).casefold()
                  for _wxid, db in load_manual_data_dirs()}
    store = keystore.load()
    from siwx.sqlcipher import parse_key, verify_enc_key
    all_dirs = find_wechat_data_dirs()
    pids = _resolve_find_wechat_pids()()
    for wxid, db in all_dirs:
        total = cached = 0
        try:
            for e in collect_db_files(db):
                total += 1
                rec = store.get(e.salt_hex)
                if rec:
                    try:
                        if verify_enc_key(parse_key(rec["key"]), e.page1):
                            cached += 1
                    except ValueError:
                        pass  # 损坏密钥条目按未命中计
        except Exception as e:
            log.detailed("server", f"[status] 账号={wxid} db 扫描失败: "
                                   f"{type(e).__name__}: {e}")
        try:
            is_manual = str(Path(db).resolve()).casefold() in manual_set
        except OSError:
            is_manual = str(db).casefold() in manual_set
        accounts.append({"wxid": wxid, "db_dir": db, "db_count": total,
                         "keys_cached": cached, "total_salts": total,
                         "manual": is_manual})
    return {"accounts": accounts, "stored_salts": len(store),
            "conflicts": find_account_conflicts(all_dirs),
            "pids": [int(p) for p in pids], "wechat_running": bool(pids)}


def get_status_snapshot(*, cache_dict=None, scanner=None) -> dict:
    """带 8 秒 TTL 锁保护的状态快照（/api/status 与 TUI _status_getter 共用）。"""
    cache = _status_scan_cache if cache_dict is None else cache_dict
    scan_fn = _scan_status_snapshot if scanner is None else scanner
    with _status_scan_lock:
        snap = cache.get("value")
        if snap is None or time.monotonic() - cache.get("ts", 0.0) >= _STATUS_SCAN_TTL:
            snap = scan_fn()
            cache["ts"] = time.monotonic()
            cache["value"] = snap
        return snap


def _request_hostname() -> str:
    try:
        from urllib.parse import urlsplit
        return (urlsplit(f"//{request.host or ''}").hostname or "").lower()
    except ValueError:
        return (request.host or "").lower()


def _parse_origin(origin: str):
    """解析 Origin 头，返回 netloc；非法（null / 解析失败 / 非 http(s)）返回 None。"""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(origin)
    except ValueError:
        return None
    if (parts.scheme or "").lower() not in ("http", "https"):
        return None
    netloc = (parts.netloc or "").lower()
    return netloc or None


def _plugin_theme_links() -> str:
    """插件主题 → <link> 标签串（按 priority 排序，内置主题之后加载）。"""
    try:
        from siwx.plugins import registry
    except Exception as e:
        log.warn("plugin", f"插件系统注册表导入失败，主题 CSS 注入失败: {e}")
        return ""
    if not registry.themes:
        return ""
    parts = []
    for _i, t in registry.themes.sorted_items():
        plugin = t.meta.name if t.meta else ""
        if not plugin or not t.key:
            continue
        plugin_s = str(plugin)
        key_s = str(t.key)
        if "/" in key_s or "\\" in key_s or ".." in key_s:
            continue
        href = (f"/plugin-pages/{quote(plugin_s, safe='')}/"
                f"{quote(key_s, safe='')}")
        parts.append('<link rel="stylesheet" href="'
                     f'{html.escape(href, quote=True)}">')
    return "\n".join(parts)


def register_plugin_blueprints(flask_app: Flask) -> None:
    """把插件声明的 api_blueprints 挂到 Flask 应用上。"""
    from siwx.plugins import registry
    if not registry.api_blueprints:
        return
    existing = set(flask_app.blueprints.keys())
    for _i, entry in registry.api_blueprints.sorted_items():
        plugin = entry.meta.name if entry.meta else "?"
        bp_obj = entry.bp
        try:
            if callable(bp_obj) and not hasattr(bp_obj, "register"):
                bp_obj = bp_obj()
            name = getattr(bp_obj, "name", None)
            if not name:
                log.warn("plugin", f"{plugin} 提供的对象不是 Blueprint，跳过")
                continue
            if name in existing:
                log.warn("plugin", f"{plugin} 的蓝图 {name} 与已注册重名，跳过")
                continue
            flask_app.register_blueprint(bp_obj)
            existing.add(name)
            log.info("plugin", f"已挂载插件蓝图 {name}")
        except Exception as e:
            log.error("plugin", f"{plugin} 蓝图挂载失败: {e}")


def create_app(*, load_plugins: bool = True, compat_module=None) -> Flask:
    """创建并配置 Flask 应用实例（不触发文件日志/崩溃钩子初始化）。"""
    flask_app = Flask(__name__, static_folder=None)

    def _compat(name: str, default):
        return getattr(compat_module, name, default) if compat_module is not None else default

    @flask_app.before_request
    def _access_log_t0():
        g._siwx_t0 = time.perf_counter()
        return None

    @flask_app.after_request
    def _access_log(response):
        try:
            if response.status_code != 404:
                ms = (time.perf_counter() - getattr(g, "_siwx_t0", time.perf_counter())) * 1000
                log.detailed("http", f"{request.method} {request.path} "
                                     f"{response.status_code} {ms:.0f}ms")
        except Exception:
            pass  # 埋点失败不影响 HTTP 响应返回
        # 本地控制台统一安全响应头（点击劫持 / MIME 嗅探 / Referrer 泄露）
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    @flask_app.before_request
    def _host_guard():
        bound = _compat("_BOUND", _BOUND)
        if bound["trust_lan"]:
            return None
        host = _request_hostname()
        if host in ("", "127.0.0.1", "localhost", "::1"):
            return None
        if host == (bound["host"] or "").lower():
            return None
        _siwx_logger.warning("拒绝非本机 Host 请求: %s", host)
        return jsonify({"error": f"Host 校验失败: {host} 不在允许列表内"}), 403

    @flask_app.before_request
    def _origin_guard():
        if request.method in _SAFE_METHODS:
            return None
        origin = (request.headers.get("Origin") or "").strip()
        fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if not origin and not fetch_site:
            return None
        if origin:
            netloc = _parse_origin(origin)
            if netloc is None:
                _siwx_logger.warning("拒绝非法 Origin 的写请求: %s %s",
                                     request.method, request.path)
                return jsonify({"error": "Origin 头非法，已拒绝请求"}), 403
            if netloc != (request.host or "").lower():
                _siwx_logger.warning("拒绝跨源写请求: %s %s origin=%s host=%s",
                                     request.method, request.path, netloc,
                                     request.host)
                return jsonify({"error": "跨源请求被拒绝（Origin 与 Host 不一致）"}), 403
        if fetch_site and fetch_site not in _ALLOWED_FETCH_SITES:
            _siwx_logger.warning("拒绝跨源写请求: %s %s Sec-Fetch-Site=%s",
                                 request.method, request.path, fetch_site)
            return jsonify({"error": f"跨源请求被拒绝（Sec-Fetch-Site={fetch_site}）"}), 403
        return None

    @flask_app.errorhandler(Exception)
    def _handle_exception(e):
        if isinstance(e, HTTPException):
            code = e.code or 500
            if code >= 500:
                rid = uuid.uuid4().hex[:12]
                _siwx_logger.error("HTTP %s [request_id=%s]: %s", code, rid, e)
                _flush_logs()
                return jsonify({"error": "服务器内部错误", "request_id": rid}), code
            return jsonify({"error": e.description, "code": code}), code

        import traceback
        rid = uuid.uuid4().hex[:12]
        tb = traceback.format_exc()
        # 详情只落服务端日志，响应仅返回通用文案 + 请求 ID（防泄露路径/堆栈）
        _siwx_logger.error("未捕获异常 [request_id=%s]: %s\n%s", rid, e, tb)
        _flush_logs()
        _jobs._append_job_log(f"[错误] 请求失败（request_id={rid}）")
        return jsonify({"error": "服务器内部错误", "request_id": rid}), 500

    # 注册业务 API 蓝图
    from siwx.api_chat import bp as chat_bp
    from siwx.api_settings import bp as settings_bp
    from siwx.api_export import bp as export_bp
    from siwx.api_mcp import bp as mcp_bp
    from siwx.api_update import bp as update_bp
    from siwx.api_plugins import bp as plugins_bp
    from siwx.api_stats import bp as stats_bp
    from siwx.api_sns import bp as sns_bp
    from siwx.api_backup import bp as backup_bp
    from siwx.api_legal import bp as legal_bp

    for bp_obj in (chat_bp, settings_bp, export_bp, mcp_bp, update_bp,
                   plugins_bp, stats_bp, sns_bp, backup_bp, legal_bp,
                   logs_bp, media_backup_bp):
        flask_app.register_blueprint(bp_obj)

    if load_plugins:
        from siwx.plugins import load_all as _load_plugins
        flask_app.extensions["siwx_plugin_report"] = _load_plugins()
        register_plugin_blueprints(flask_app)

    # ── 页面与静态资源路由 ─────────────────────────────────────────
    @flask_app.get("/")
    def index():
        page = (UI_DIR / "index.html").read_text(encoding="utf-8")
        links = _plugin_theme_links()
        if links:
            page = page.replace("</head>", f"{links}\n</head>", 1)
        resp = Response(page, mimetype="text/html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @flask_app.get("/app.css")
    def css():
        return send_from_directory(UI_DIR, "app.css", mimetype="text/css")

    @flask_app.get("/app.js")
    def js():
        return send_from_directory(UI_DIR, "app.js", mimetype="text/javascript")

    @flask_app.get("/common.js")
    def common_js():
        return send_from_directory(UI_DIR, "common.js", mimetype="text/javascript")

    @flask_app.get("/widgets.js")
    def widgets_js():
        return send_from_directory(UI_DIR, "widgets.js", mimetype="text/javascript")

    @flask_app.get("/onboarding.js")
    def onboarding_js():
        return send_from_directory(UI_DIR, "onboarding.js", mimetype="text/javascript")

    @flask_app.get("/commands.js")
    def commands_js():
        return send_from_directory(UI_DIR, "commands.js", mimetype="text/javascript")

    @flask_app.get("/pages/<path:filename>")
    def pages(filename: str):
        target = UI_DIR / "pages" / filename
        try:
            target.resolve().relative_to((UI_DIR / "pages").resolve())
        except (ValueError, OSError):
            abort(404)
        if not target.is_file():
            abort(404)
        return send_from_directory(UI_DIR / "pages", filename)

    @flask_app.get("/vendor/<path:filename>")
    def vendor(filename: str):
        root = UI_DIR / "vendor"
        try:
            (root / filename).resolve().relative_to(root.resolve())
        except (ValueError, OSError):
            abort(404)
        if not (root / filename).is_file():
            abort(404)
        return send_from_directory(root, filename)

    @flask_app.get("/plugin-pages/<plugin>/<path:filename>")
    def plugin_pages(plugin: str, filename: str):
        from siwx.plugins.loader import plugin_ui_dir
        root = plugin_ui_dir(plugin)
        if root is None:
            abort(404)
        try:
            target = (root / filename).resolve()
            target.relative_to(root.resolve())
        except (ValueError, OSError):
            abort(404)
        if not target.is_file():
            abort(404)
        return send_from_directory(root, filename)

    # ── 状态、任务控制与路径发现 API ───────────────────────────────
    @flask_app.get("/api/status")
    def status():
        cache = _compat("_status_scan_cache", _status_scan_cache)
        scanner = _compat("_scan_status_snapshot", _scan_status_snapshot)
        bound = _compat("_BOUND", _BOUND)
        snap = get_status_snapshot(cache_dict=cache, scanner=scanner)
        if isinstance(snap, dict) and "pids" in snap:
            pids = list(snap.get("pids") or [])
        else:
            # 兼容外部自定义 scanner（未携带 pids）的老调用方
            pids = _resolve_find_wechat_pids()()
        body = {k: v for k, v in (snap or {}).items()
                if k not in ("pids", "wechat_running")}
        body.update({
            "wechat_running": bool(pids),
            "pids": pids,
            "exposed": bool(bound.get("trust_lan")),
        })
        return jsonify(body)

    @flask_app.post("/api/run")
    def run():
        raw = request.get_json(silent=True)
        if raw is None:
            log.warn("server", "/api/run 请求体不是合法 JSON，已按空参数处理")
            data = {}
        elif not isinstance(raw, dict):
            return jsonify({"error": "请求体必须是 JSON 对象"}), 400
        else:
            data = raw
        mode = data.get("mode")
        if not isinstance(mode, str) or mode not in _RUN_MODES:
            return jsonify({"error": f"未知任务模式: {mode!r}"}), 400
        workers = data.get("workers")
        if workers is not None:
            if (isinstance(workers, bool) or not isinstance(workers, int)
                    or not (_WORKERS_MIN <= workers <= _WORKERS_MAX)):
                return jsonify({
                    "error": f"workers 必须为 {_WORKERS_MIN}-{_WORKERS_MAX} 的整数"
                }), 400
        export_opts = data.get("export_opts")
        if export_opts is None:
            export_opts = {}
        elif not isinstance(export_opts, dict):
            return jsonify({"error": "export_opts 必须是 JSON 对象"}), 400
        db_dir = data.get("db_dir")
        if db_dir is not None and not isinstance(db_dir, str):
            return jsonify({"error": "db_dir 必须为字符串"}), 400
        out_dir = data.get("out_dir")
        if out_dir is not None and not isinstance(out_dir, str):
            return jsonify({"error": "out_dir 必须为字符串"}), 400
        if db_dir:
            from siwx import discover
            v = discover.validate_db_path(str(db_dir))
            if not v.get("ok"):
                log.warn("server", f"/api/run 拒绝非法 db_dir: {v.get('error')}")
                return jsonify({"error": f"db_dir 无效：{v.get('error') or '未识别到微信数据目录'}"}), 400
        if out_dir:
            if not validate.within(out_dir, _paths.out_root()):
                log.warn("server", "/api/run 拒绝越界 out_dir（必须位于输出根目录内）")
                return jsonify({"error": "out_dir 必须位于输出根目录内"}), 400
        log.detailed("server", f"/api/run mode={mode} "
                               f"db_dir={db_dir or ''} "
                               f"out_dir={out_dir or ''} "
                               f"no_cache={bool(data.get('no_cache'))} "
                               f"workers={workers}")
        acquire_fn = _compat("try_acquire_job", _jobs.try_acquire_job)
        jid, running_mode = acquire_fn(mode)
        if jid is None:
            label = _jobs._JOB_MODE_LABELS.get(running_mode, running_mode or "未知")
            log.warn("server", f"任务被拒绝: 已有任务在运行（mode={running_mode}）")
            return jsonify({"error": f"已有任务在运行（{label}），请等它完成后再试"}), 409
        log.detailed("server", f"[{jid}] job 状态: running=True "
                               f"mode={mode} done=False")
        args = (mode, db_dir, out_dir,
                bool(data.get("no_cache")), workers,
                export_opts, jid)
        run_fn = _compat("_run_job", _jobs._run_job)
        try:
            threading.Thread(target=run_fn, args=args, daemon=True).start()
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            _jobs.abort_job_start(mode, err)
            log.error("server", f"[{jid}] 任务线程启动失败: {err}")
            return jsonify({"error": "任务启动失败"}), 500
        return jsonify({"started": True, "jid": jid})

    @flask_app.get("/api/job")
    def api_job():
        """返回当前任务状态，支持 ?since=<offset> 增量日志游标。"""
        since_raw = request.args.get("since")
        since = None
        if since_raw is not None and since_raw != "":
            try:
                since = int(since_raw)
                if since < 0:
                    raise ValueError("negative")
            except (TypeError, ValueError):
                return jsonify({"error": "since 参数无效（必须是非负整数）"}), 400
        return jsonify(_jobs.MAIN_SLOT.snapshot(
            log.desensitize_msg,
            since=since,
            default_progress={"pct": 0, "msg": ""},
        ))

    @flask_app.post("/api/job/cancel")
    def api_job_cancel():
        data = request.get_json(silent=True) or {}
        req_mode = data.get("mode") if isinstance(data, dict) else ""
        if not isinstance(req_mode, str):
            req_mode = ""
        accepted, reason, job_mode = _jobs.MAIN_SLOT.request_cancel(mode=req_mode)
        if not accepted:
            if reason == "mismatch":
                log.warn("server", f"拒绝取消请求: 运行中 mode={job_mode}, "
                                   f"请求 mode={req_mode}")
                return jsonify({
                    "cancelling": False,
                    "error": f"当前运行的是 {job_mode} 任务，不是本页面发起的任务",
                }), 409
            return jsonify({"cancelling": False, "error": "当前没有运行中的任务"}), 409
        _compat("_log", _jobs._log)(
            f"[{job_mode}] 收到取消请求——等待当前步骤收尾后停止（已完成部分保留）")
        return jsonify({"cancelling": True})

    @flask_app.post("/api/discover/validate")
    def api_validate_path():
        raw = request.get_json(silent=True)
        if raw is None:
            data = {}
        elif not isinstance(raw, dict):
            return jsonify({"error": "请求体必须是 JSON 对象"}), 400
        else:
            data = raw
        result = add_manual_data_dir(data.get("path", ""))
        if result.get("saved"):
            _invalidate_status_scan()
        return jsonify(result)

    return flask_app
