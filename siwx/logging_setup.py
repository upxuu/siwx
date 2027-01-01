"""siwx.log 文件日志与崩溃钩子（审计 §2.3 改法 3：独立模块）。

从 server.py 抽出：CLI 模式（keys/decrypt/auto/mcp/doctor）此前不装崩溃钩子、
不建 siwx.log——崩了没有 crash.log。run.py/cli.py main() 与 server 模块导入
统一走本模块。不塞进 logger.py：logger.py 保持零业务依赖的纯缓冲设计，
本模块依赖 siwx.paths 与标准 logging。
"""
import logging
import sys
import threading
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path

from siwx import logger as _log
from siwx import paths as _paths


class RedactFilter(logging.Filter):
    """日志落盘前脱敏（幂等挂载）。

    此前只有展示层（get_logs / 任务日志）调用 desensitize_msg；直接写
    logging 的 siwx.log / mcp.log 文件句柄绕过了脱敏，手机号/邮箱/wxid
    会明文落盘。本 Filter 把记录正文（含 exception/stack 文本）改写为脱敏
    后的字符串再交给 handler。
    """
    _siwx_redact_filter = True

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            redacted = _log.desensitize_msg(msg)
            if redacted != msg:
                record.msg = redacted
                record.args = None
            if record.exc_info:
                exc_text = logging.Formatter().formatException(record.exc_info)
                record.exc_text = _log.desensitize_msg(exc_text)
            if getattr(record, "stack_info", None):
                record.stack_info = _log.desensitize_msg(str(record.stack_info))
        except Exception:
            pass  # 脱敏失败不能阻塞日志落盘（fail-open 仅影响脱敏，不影响启动）
        return True


def attach_redact_filter(handler) -> logging.Handler:
    """给 handler 幂等挂上 RedactFilter（重复调用不叠加）。"""
    if not any(getattr(f, "_siwx_redact_filter", False)
               for f in getattr(handler, "filters", ())):
        handler.addFilter(RedactFilter())
    return handler


_SETUP_LOCK = threading.Lock()


def setup_file_logger() -> logging.Logger:
    with _SETUP_LOCK:
        log_dir = _paths.logs_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        logger = logging.getLogger("siwx")
        logger.setLevel(logging.DEBUG)
        # 避免重复添加（锁内二次检查，并发入口不会各挂一份 handler）
        if logger.handlers:
            for h in logger.handlers:
                if isinstance(h, RotatingFileHandler):
                    attach_redact_filter(h)
            return logger
        fh = RotatingFileHandler(log_dir / "siwx.log", maxBytes=10 * 1024 * 1024,
                                  backupCount=5, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"))
        attach_redact_filter(fh)
        logger.addHandler(fh)
        # 控制台也输出 INFO+；丢弃结构化轨桥接的记录（logger._bridge 带
        # _siwx_struct 标记）——结构化轨自己的 _cprint 已输出控制台，桥接只为
        # 落盘，不桥控制台会导致同一行打两遍
        ch = logging.StreamHandler()
        ch.setLevel(logging.INFO)
        ch.addFilter(lambda r: not getattr(r, "_siwx_struct", False))
        ch.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        logger.addHandler(ch)
        return logger


def flush_logs() -> None:
    """尽量把日志落盘；logging 的 handler 通常会自动 flush，异常路径兜底用。"""
    for h in logging.getLogger("siwx").handlers:
        try:
            h.flush()
        except Exception:
            pass


_CRASH_FH = None
_CRASH_WRITE_LOCK = threading.Lock()
_CRASH_INSTALL_LOCK = threading.Lock()


def _same_path(a, b) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except (OSError, TypeError, ValueError):
        return False


def _write_crash_log(text: str) -> None:
    """把未捕获异常（已脱敏）追加到 crash.log。

    faulthandler 的原生致命崩溃输出无法在 Python 层改写；但主线程/子线程
    excepthook 写入的异常与 traceback 可以在落盘前统一过 desensitize_msg，
    避免真实路径用户名/wxid/手机号进 crash.log。"""
    fh = _CRASH_FH
    if fh is None:
        return
    try:
        safe = _log.desensitize_msg(str(text))
        if not safe.endswith("\n"):
            safe += "\n"
        with _CRASH_WRITE_LOCK:
            fh.write(safe)
            fh.flush()
    except Exception:
        pass  # 崩溃日志写入失败不能掩盖原始异常处理


def _format_exc_safe(exc_type, exc, tb) -> str:
    try:
        raw = "".join(traceback.format_exception(exc_type, exc, tb))
    except Exception:
        raw = f"{exc_type.__name__ if exc_type else 'Exception'}: {exc}\n"
    try:
        return _log.desensitize_msg(raw)
    except Exception:
        return ""


def install_crash_hooks() -> None:
    """记录未捕获异常（主线程/子线程）和 Python fatal traceback → siwx.log + crash.log。

    幂等：重复调用（cli.main 与 server 导入各一次）不会重复打开/泄漏
    crash.log 文件句柄；若数据目录变化（测试隔离切换 SIWX_ROOT）则先关闭
    旧句柄再落到新目录，同样不泄漏 fd。
    """
    global _CRASH_FH
    log_dir = _paths.logs_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    target = log_dir / "crash.log"
    with _CRASH_INSTALL_LOCK:
        cur = _CRASH_FH
        cur_open = cur is not None and not getattr(cur, "closed", False)
        same_hook = getattr(sys.excepthook, "_siwx_crash_hook", False)
        if same_hook and cur_open and _same_path(getattr(cur, "name", None), target):
            return
        if cur_open:
            try:
                import faulthandler
                faulthandler.disable()
            except Exception:
                pass  # 关闭旧句柄前停用 faulthandler 失败不阻塞重建
            try:
                cur.close()
            except OSError:
                pass  # 旧句柄关闭失败不阻塞新句柄创建
            _CRASH_FH = None
        logger = logging.getLogger("siwx")

        def _sys_excepthook(exc_type, exc, tb):
            try:
                _write_crash_log(
                    f"[uncaught main] {_format_exc_safe(exc_type, exc, tb)}")
            except Exception:
                pass  # crash.log 写入失败不能影响 siwx.log 与默认 excepthook
            logger.critical("未捕获主线程异常", exc_info=(exc_type, exc, tb))
            flush_logs()
            sys.__excepthook__(exc_type, exc, tb)

        _sys_excepthook._siwx_crash_hook = True
        sys.excepthook = _sys_excepthook

        if hasattr(threading, "excepthook"):
            def _thread_excepthook(args):
                try:
                    _write_crash_log(
                        f"[uncaught thread {getattr(args.thread, 'name', '?')}] "
                        f"{_format_exc_safe(args.exc_type, args.exc_value, args.exc_traceback)}")
                except Exception:
                    pass  # 线程 crash.log 写入失败不能影响 siwx.log 记录
                logger.critical("未捕获线程异常: %s", args.thread.name,
                                exc_info=(args.exc_type, args.exc_value,
                                          args.exc_traceback))
                flush_logs()

            _thread_excepthook._siwx_crash_hook = True
            threading.excepthook = _thread_excepthook

        try:
            import faulthandler
            _CRASH_FH = open(target, "a", encoding="utf-8")
            faulthandler.enable(_CRASH_FH, all_threads=True)
        except Exception as e:
            _CRASH_FH = None
            # 审计 §5.1：faulthandler 启用失败静默 → 用户以为有崩溃记录实际没有
            _log.warn("server", f"crash.log 初始化失败: {e}")
