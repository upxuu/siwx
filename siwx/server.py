"""Web 控制台入口与兼容门面 —— 组装 app_factory + TUI 状态栏 + run_server。"""
import sys
import threading
import time
import webbrowser

from siwx import logger as log
from siwx import loglevel as _loglevel
from siwx.logging_setup import install_crash_hooks, setup_file_logger

# 入口初始化：文件日志 + 崩溃钩子 + 恢复日志级别
_siwx_logger = setup_file_logger()
install_crash_hooks()
_loglevel.startup()

from siwx import app_factory as _factory  # noqa: E402
from siwx import jobs as _jobs  # noqa: E402
from siwx import log_view as _log_view  # noqa: E402

# 最小兼容导出：仅保留既有测试/外部调用仍依赖的共享可变状态与入口。
# 新代码请直接导入 siwx.jobs / siwx.app_factory / siwx.log_view / siwx.api_media_backup。
_lock = _jobs._lock
_job = _jobs._job
_cancel_event = _jobs._cancel_event
try_acquire_job = _jobs.try_acquire_job


def _merged_logs(limit: int, *, desensitize: bool = True,
                 start_ts=None, end_ts=None) -> list:
    """透传本模块上的可选测试覆写（_LOG_RING / _tail_app_log / _tail_mcp_log）。"""
    return _log_view._merged_logs(
        limit,
        desensitize=desensitize,
        start_ts=start_ts,
        end_ts=end_ts,
        ring_logs=globals().get("_LOG_RING"),
        tail_app=globals().get("_tail_app_log"),
        tail_mcp=globals().get("_tail_mcp_log"),
    )


app = _factory.create_app(load_plugins=True, compat_module=sys.modules[__name__])
PLUGIN_REPORT = app.extensions.get("siwx_plugin_report")


def _start_auto_sync_scheduler() -> None:
    _jobs.start_auto_sync_scheduler()


def run_server(host="127.0.0.1", port=8787, open_browser=True,
               trust_lan=False) -> None:
    """serve 模式：rich TUI 状态栏 + 日志流，Flask 完全静默。"""
    import logging

    from siwx import media, tui

    _factory._BOUND["host"] = host
    _factory._BOUND["trust_lan"] = bool(trust_lan)

    tui.banner()
    tui.log(f"控制台 http://{host}:{port} · 按 Ctrl+C 停止")

    _base_event = media.event
    media.event = lambda msg: (_base_event(msg), tui.log(msg))

    # 静默 werkzeug 日志（不再用全局 redirect_stdout/redirect_stderr 劫持主线程 TUI）
    _wz = logging.getLogger("werkzeug")
    _wz.handlers = []
    _wz.propagate = False
    _wz.setLevel(logging.CRITICAL)
    _wz.disabled = True

    _start_auto_sync_scheduler()

    url = f"http://{host}:{port}"
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    status_fail = {"n": 0}

    def _status_getter() -> dict:
        d = {}
        try:
            d["url"] = url
            # 复用 /api/status 的 8s TTL 缓存（账号扫描 + 进程枚举 + DPAPI 解密），
            # 避免 TUI 每秒全量枚举进程/扫盘
            snap = _factory.get_status_snapshot(
                cache_dict=_factory._status_scan_cache,
                scanner=_factory._scan_status_snapshot,
            )
            pids = snap.get("pids") if isinstance(snap, dict) else None
            if pids is None:
                pids = _factory._resolve_find_wechat_pids()()
            d["wechat"] = f"运行中({len(pids)})" if pids else "未运行"
            accs = snap.get("accounts") or []
            d["wxid"] = accs[0]["wxid"] if accs else "未检测"
            d["keys"] = str(snap.get("stored_salts", 0))
            with _jobs._lock:
                if _jobs._job["running"]:
                    d["job"] = f"{_jobs._job['mode']}…"
                elif _jobs._job["done"]:
                    d["job"] = "√完成" if _jobs._job["ok"] else "×失败"
                else:
                    d["job"] = "空闲"
            status_fail["n"] = 0
        except Exception as e:
            status_fail["n"] += 1
            if status_fail["n"] == 1 or status_fail["n"] % 60 == 0:
                log.warn("server", f"TUI 状态栏数据采集连续失败 {status_fail['n']} 次"
                                   f"（状态栏将长期显示 …）: {type(e).__name__}: {e}")
        return d

    server_state = {"error": None}
    server_stopped = threading.Event()

    def _run_flask():
        import socket as _socket
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with _socket.create_connection((host, port), timeout=0.5):
                    time.sleep(0.5)
            except OSError:
                break  # 连不上 = 端口已释放
        try:
            app.run(host=host, port=port, threaded=True,
                    debug=False, use_reloader=False)
        except Exception as e:  # noqa: BLE001 — 线程异常需回传主线程做早退检测
            server_state["error"] = f"{type(e).__name__}: {e}"
            _siwx_logger.exception("Web 服务线程异常退出: %s", e)
        finally:
            server_stopped.set()

    server_thread = threading.Thread(target=_run_flask, daemon=True,
                                     name="siwx-web")
    server_thread.start()

    tui_done = threading.Event()

    def _tui_main():
        try:
            tui.run_live_status(_status_getter, lambda: None)
        except Exception as e:  # noqa: BLE001 — TUI 异常退出时主线程需感知
            log.warn("server", f"TUI 状态栏异常退出: {type(e).__name__}: {e}")
        finally:
            tui_done.set()

    tui_thread = threading.Thread(target=_tui_main, daemon=True,
                                  name="siwx-tui")
    tui_thread.start()
    try:
        while True:
            if server_stopped.wait(0.25):
                err = server_state["error"] or "Web 服务线程意外退出"
                _siwx_logger.error("Web 服务线程提前退出: %s", err)
                log.error("server", f"Web 服务线程提前退出: {err}")
                try:
                    tui.log(f"✗ Web 服务已停止: {err}")
                except Exception:
                    pass  # 终端输出失败不掩盖主错误
                raise SystemExit(1)
            if tui_done.is_set():
                break
    except KeyboardInterrupt:
        return
