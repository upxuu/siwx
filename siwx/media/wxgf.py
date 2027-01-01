"""wxgf → 图片转码（Windows VoipEngine.dll 子进程隔离 / macOS LLDB 兜底）。"""
import platform

from siwx import logger as _media_logger

from .cache import _facade
from .decrypt import _image_sig, event

# ── wxgf → 图片：调用微信自带的 VoipEngine.dll（wxam_dec_wxam2pic_5） ──
# 实测该 DLL 在长驻进程内会随机 access violation（crash.log 2026-10-05 21:51：
# 两线程同入 DLL，整个服务进程被带走；同一输入在干净进程里必成功）。
# 因此转码固定在一次性子进程进行：崩溃只死子进程，主服务无感，且可安全重试。

_VOIP_DLL_MISSING = False   # 审计 §4.4：DLL 缺失告警每进程只发一次

_WXGF_WORKER = r'''
import base64, ctypes, os, sys

dll_path = sys.argv[1]
data = sys.stdin.buffer.read()
os.add_dll_directory(os.path.dirname(dll_path))
voip = ctypes.WinDLL(dll_path)
fn = voip.wxam_dec_wxam2pic_5
fn.argtypes = [ctypes.c_int64, ctypes.c_int, ctypes.c_int64,
               ctypes.POINTER(ctypes.c_int), ctypes.c_int64]
fn.restype = ctypes.c_int64

class _Cfg(ctypes.Structure):
    _fields_ = [("mode", ctypes.c_int), ("reserved", ctypes.c_int)]

# 只接受转码产物；wxgf→wxgf 无意义（透传正是要消灭的行为）
_SIGS = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"RIFF")
max_out = 52 * 1024 * 1024
for mode in (0, 3):
    cfg = _Cfg(mode, 0)
    in_buf = ctypes.create_string_buffer(data, len(data))
    out_buf = ctypes.create_string_buffer(max_out)
    out_sz = ctypes.c_int(max_out)
    try:
        ret = fn(ctypes.addressof(in_buf), len(data),
                 ctypes.addressof(out_buf), ctypes.byref(out_sz),
                 ctypes.addressof(cfg))
    except Exception:
        continue
    if ret == 0 and out_sz.value > 0:
        cand = out_buf.raw[:out_sz.value]
        if cand.startswith(_SIGS):
            sys.stdout.buffer.write(base64.b64encode(cand))
            sys.exit(0)
sys.exit(1)
'''


def _find_voip_dll():
    import glob
    pats = [
        r"C:\Program Files\Tencent\Weixin\*\VoipEngine.dll",
        r"C:\Program Files\Tencent\WeChat\*\VoipEngine.dll",
        r"C:\Program Files (x86)\Tencent\WeChat\*\VoipEngine.dll",
    ]
    for pat in pats:
        hits = sorted(glob.glob(pat), reverse=True)   # 取最新版本
        if hits:
            return hits[0]
    return None


def _wxgf_worker_cmd(dll):
    """wxgf 转码 worker 子进程的命令行。

    源码态：`python -c <worker 源码> <dll>`，worker 源码是唯一事实来源。
    PyInstaller 打包后 sys.executable 是本程序的 exe，`-c` 会被 CLI 的
    argparse 当成未知参数（P1-1：打包版 wxgf 转码永远失败），因此改走
    run.py 里的 `--wxgf-worker` 独立入口——不带 `-c`，参数原样透传给
    run.py 执行的同一个 `_WXGF_WORKER` 字符串。
    """
    import sys as _sys
    m = _facade()
    worker_src = m._WXGF_WORKER if m is not None else _WXGF_WORKER
    if getattr(_sys, "frozen", False):
        return [_sys.executable, "--wxgf-worker", str(dll)]
    return [_sys.executable, "-c", worker_src, str(dll)]


def convert_wxgf(data: bytes):
    """wxgf → JPEG/PNG（微信官方解码器，子进程隔离）。失败返回 None。

    子进程内失败/崩溃自动重试一次（每次都是干净 DLL 状态，重试有意义）。
    """
    import base64
    import subprocess
    import sys as _sys

    global _VOIP_DLL_MISSING
    m = _facade()
    find_dll = m._find_voip_dll if m is not None else _find_voip_dll
    cmd_fn = m._wxgf_worker_cmd if m is not None else _wxgf_worker_cmd
    lg = m._media_logger if m is not None else _media_logger

    frozen = bool(getattr(_sys, "frozen", False))
    dll = find_dll()
    if dll is None:
        missing = m._VOIP_DLL_MISSING if m is not None else _VOIP_DLL_MISSING
        if not missing:
            if m is not None:
                m._VOIP_DLL_MISSING = True
            else:
                _VOIP_DLL_MISSING = True
            try:
                lg.warn("media", "VoipEngine.dll 未找到，wxgf 将无法转码")
            except Exception:
                pass  # 告警失败不影响按转码失败返回 None
        return None
    for attempt in (1, 2):
        try:
            proc = subprocess.run(
                cmd_fn(dll),
                input=data, capture_output=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as e:
            try:
                lg.detailed(
                    "media",
                    f"wxgf 转码子进程异常: {type(e).__name__} frozen={frozen}")
            except Exception:
                pass  # 埋点失败不影响继续尝试下一候选
            continue
        if proc.returncode == 0 and proc.stdout:
            try:
                return base64.b64decode(proc.stdout) or None
            except Exception:
                pass  # stdout 不是合法 base64：按转码失败走下方留痕
        try:
            lg.detailed(
                "media",
                f"wxgf 转码失败(第{attempt}次) frozen={frozen} rc={proc.returncode} "
                f"{len(data)}B stderr={proc.stderr[:120]!r}", ring=False)
        except Exception:
            pass  # 埋点失败不影响重试/返回 None
    return None


def _finalize(body: bytes, ext: str, ctype: str):
    """wxgf 统一转码为浏览器可显示格式；转不出来返回 None。

    旧实现把转码失败的原始 wxgf 字节透传（200 + image/wxgf），浏览器解码
    失败被前端误判为"原图未下载"，且坏结果进了缓存导致重试永远失败 ——
    现在失败统一返回 None，由调用方落到下一级候选或按失败处理。
    """
    m = _facade()
    conv_fn = m.convert_wxgf if m is not None else convert_wxgf
    plat = m.platform if m is not None else platform
    ev = m.event if m is not None else event
    sig_fn = m._image_sig if m is not None else _image_sig
    if ext == "wxgf":
        converted = conv_fn(body)
        if not converted and plat.system() == "Darwin":
            # Windows 走 VoipEngine.dll（上面 convert_wxgf），macOS 没有对应
            # 独立 DLL，走活体微信进程 + LLDB 调用的专属转码路径（原理见
            # media_wxgf_macos.py 顶部说明）。需要微信正在运行且 SIP 关闭，
            # 任一不满足就优雅返回 None，走"转码失败"的既有兜底，不影响
            # 其余图片的正常展示。（P0-1，吸收自 PR #28）
            #
            # P1-2：导入/调用整段兜异常——macOS .app 打包后没有 .py 源文件，
            # 旧实现在模块导入时执行 inspect.getsource 直接抛 OSError，会把
            # 单图请求打成 500。这里降级为"转码失败"（返回 None），由调用方
            # 落到下一级候选或按失败处理。
            try:
                from siwx import media_wxgf_macos
                result = media_wxgf_macos.convert_wxgf_for_web(body, log=ev)
            except Exception as e:
                result = None
                try:
                    ev(f"macOS wxgf 转码模块异常，按转码失败处理: "
                       f"{type(e).__name__}: {e}")
                except Exception:
                    pass  # 事件回调失败不影响按转码失败处理
            if result:
                jpeg_body, jpeg_ctype = result
                return jpeg_body, "jpeg", jpeg_ctype
        if not converted:
            return None
        ext, ctype = sig_fn(converted) or (None, None)
        if ext is None:
            return None
        body = converted
    return body, ext, ctype
