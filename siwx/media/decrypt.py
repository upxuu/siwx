"""媒体解密原语、派生密钥缓存与格式识别。

- V2 = AES-128-ECB 头部 + 16 字节分隔 + 单字节 XOR 尾部；账号级密钥由
  MMKV kvcomm 文件名的 code 离线派生：MD5(str(code)+清洗后wxid)[:16]。
- V1 = 固定 key；V0 = 单字节 XOR 自动检测。
"""
import hashlib
import json
import os
import platform
import re
import struct
import tempfile
import time
from pathlib import Path

from Crypto.Cipher import AES

from siwx import logger as _media_logger

from .cache import (
    _CACHE_ROOTS_TTL,
    _KEY_CACHE_LOCK,
    _KEY_FILE_MEMO,
    _KVCOMM_CODES_MEMO,
    _KVCOMM_LOCK,
    _facade,
)

V2_MAGIC = b"\x07\x08V2\x08\x07"
V1_MAGIC = b"\x07\x08V1\x08\x07"
V1_FIXED_KEY = b"cfcd208495d565ef"          # 社区已知固定 key（原项目记录）
DEFAULT_XOR = 0xC9

# 账号/消息 md5 参数的唯一合法形态（小写或大写 32 位 hex）。所有拼进路径
# 的 md5（md5 / bubble_md5 / xml_md5）必须先过这一关，杜绝通配符/分隔符注入。
_MD5_RE = re.compile(r"[0-9a-fA-F]{32}")


def valid_md5(value) -> bool:
    """是否为 32 位 hex md5（HTTP 边界与媒体入口统一校验）。"""
    return isinstance(value, str) and bool(_MD5_RE.fullmatch(value))


def _within_root(path: Path, root: Path) -> bool:
    """path 解析（含符号链接）后是否仍落在 root 内。"""
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def _safe_child(root: Path, *parts: str) -> Path | None:
    """按 parts 拼到 root 下并强制 resolve().relative_to(root)；越界返回 None。"""
    try:
        root_r = Path(root).resolve()
        cand = root_r.joinpath(*parts).resolve()
        cand.relative_to(root_r)
        return cand
    except (OSError, ValueError, RuntimeError):
        return None


def _default_event(msg: str) -> None:
    """媒体诊断事件默认进结构化轨（审计 §2.2）：CLI/serve 下开 Debug 均可见，
    不再是 no-op。serve 模式由 server 再叠加 TUI 实时输出。
    ring=False：图片三级来源诊断是逐张埋点，只进文件轨防冲环形缓冲。"""
    m = _facade()
    lg = m._media_logger if m is not None else _media_logger
    try:
        lg.detailed("media", str(msg), ring=False)
    except Exception:
        pass  # 埋点失败不能反噬主流程（事件钩子尽力而为）


# 事件钩子：默认结构化轨；serve 模式下由 server 注入 TUI 双写
event = _default_event

_IMAGE_SIGS = (
    (b"\xff\xd8\xff", "jpeg", "image/jpeg"),
    (b"\x89PNG", "png", "image/png"),
    (b"GIF8", "gif", "image/gif"),
    (b"RIFF", "webp", "image/webp"),
    (b"wxgf", "wxgf", "image/wxgf"),
)

# 派生密钥持久缓存（只有密钥，没有明文）
_KEY_FILE_NAME = "media_key.json"
# 已成功收紧到 0600 的 media_key 路径（P3-22；_tighten_key_perms 的 memo）
_KEY_PERMS_TIGHTENED = set()


def _tighten_key_perms(p: Path) -> None:
    """非 Windows 把 media_key.json 收紧到 0600（P3-22，失败只留痕）。

    Windows 无 POSIX 权限位（见 _save_key_cache 的残余风险说明），
    P3-22 决策是"不做 DPAPI，只收紧权限"，因此这里直接跳过。
    成功收紧过的路径记进 memo：candidate_keys 每张图都会调 _key_file()，
    不必每次都 chmod 一遍。
    """
    if os.name == "nt":
        return
    m = _facade()
    tightened = m._KEY_PERMS_TIGHTENED if m is not None else _KEY_PERMS_TIGHTENED
    key = str(p)
    if key in tightened:
        return
    try:
        if p.is_file():
            p.chmod(0o600)
            tightened.add(key)
    except OSError as e:
        lg = m._media_logger if m is not None else _media_logger
        try:
            lg.detailed(
                "media", f"media_key 权限收紧失败 {p}: {type(e).__name__}: {e}")
        except Exception:
            pass  # 权限收紧埋点失败不必理会，原 OSError 照常上抛


def _key_file() -> Path:
    """派生密钥缓存位置：系统数据目录（与 cwd / 安装位置解耦，issue #11）。"""
    m = _facade()
    tighten_fn = m._tighten_key_perms if m is not None else _tighten_key_perms
    try:
        from siwx.paths import data_dir
        p = data_dir() / "media_key.json"
    except Exception:
        base = (os.environ.get("LOCALAPPDATA")
                or os.environ.get("USERPROFILE")
                or str(Path(tempfile.gettempdir())))
        p = Path(base) / "stories-in-wx" / "media_key.json"
    # P3-22：旧版本落下的文件权限可能是 0644，定位到之后顺手收紧一次
    tighten_fn(p)
    return p


def _load_key_cache() -> dict:
    m = _facade()
    key_file_fn = m._key_file if m is not None else _key_file
    lock = m._KEY_CACHE_LOCK if m is not None else _KEY_CACHE_LOCK
    memo = m._KEY_FILE_MEMO if m is not None else _KEY_FILE_MEMO
    p = key_file_fn()
    try:
        st = p.stat()
        sig = (st.st_size, st.st_mtime_ns)
    except FileNotFoundError:
        with lock:
            memo.update({"path": str(p), "sig": None, "data": {}})
        return {}
    except OSError:
        sig = None

    with lock:
        if (sig is not None
                and memo.get("path") == str(p)
                and memo.get("sig") == sig
                and isinstance(memo.get("data"), dict)):
            return dict(memo["data"])

    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
        with lock:
            memo.update({"path": str(p), "sig": sig, "data": dict(data)})
        return data
    except FileNotFoundError:
        return {}
    except Exception as e:
        # 审计 §4.4：区分"缓存损坏"与"缓存没坏但密钥不对"——损坏只是少了一条
        # 密钥来源（candidate_keys 还有 kvcomm 派生兜底），但要可见
        lg = m._media_logger if m is not None else _media_logger
        try:
            lg.detailed("media", f"密钥缓存读取失败: {type(e).__name__}")
        except Exception:
            pass  # 埋点失败不影响按"缓存没坏但密钥不对"返回空
        return {}


def _save_key_cache(cache: dict) -> None:
    """原子写入密钥缓存：唯一临时名 + os.replace。

    旧实现用固定 media_key.tmp：导出是多进程（每会话重建 Pool）、Web API 是
    threading=True，两个写者会抢同一个临时文件（os.replace 抛
    FileNotFoundError / Windows PermissionError），或交错写出半个 JSON ——
    缓存损坏后所有账号的派生密钥一起丢，下次全部走"V2 密钥未命中"。
    唯一临时名把"多个写者"这一条彻底消掉；os.replace 本身仍是原子的。

    P3-22 残余风险：文件内容仍是明文 {"aes":…,"xor":…}（Windows 不做 DPAPI，
    决策见 docs/archive/fix-list-2026-10-23.md）。非 Windows 保存后 chmod 0600；
    Windows 只能依赖 %LOCALAPPDATA% 的 ACL —— 同机同用户进程可读，这是
    已接受的残余风险，授权模型见 THREAT_MODEL.md。
    """
    m = _facade()
    key_file_fn = m._key_file if m is not None else _key_file
    tighten_fn = m._tighten_key_perms if m is not None else _tighten_key_perms
    lock = m._KEY_CACHE_LOCK if m is not None else _KEY_CACHE_LOCK
    memo = m._KEY_FILE_MEMO if m is not None else _KEY_FILE_MEMO
    p = key_file_fn()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cache, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(dir=str(p.parent),
                                    prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp_name, p)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass  # 临时文件清理失败不追：主异常照常上抛
        raise
    tighten_fn(p)
    try:
        st = p.stat()
        sig = (st.st_size, st.st_mtime_ns)
    except OSError:
        sig = None
    with lock:
        memo.update({"path": str(p), "sig": sig, "data": dict(cache)})


def clean_wxid(wxid: str) -> str:
    parts = wxid.split("_")
    if wxid.startswith("wxid_") and len(parts) >= 3:
        return "_".join(parts[:2])
    return wxid


def wxid_key_variants(wxid_full: str) -> list:
    """媒体密钥派生用的账号名候选（去重保序）。

    WeChat 4.x 数据目录名是 `<username>_<4位hex>`（如 wxid_demo_d29b、
    alias_9d93），密钥按真实 username 派生。wxid_ 前缀账号由 clean_wxid
    剥前两段即可；自定义微信号（alias_9d93 这类）此前不做任何清洗，
    按目录名派生必然错号 → 该账号全部图片 V2 解密失败。这里统一给出
    [clean, 剥尾部4位hex, 原样] 三个候选，多试一个 md5 的代价远小于漏。
    """
    m = _facade()
    clean_fn = m.clean_wxid if m is not None else clean_wxid
    out = [clean_fn(wxid_full)]
    mt = re.match(r"^(.+)_[0-9a-f]{4}$", wxid_full)
    if mt and mt.group(1) not in out:
        out.append(mt.group(1))
    if wxid_full not in out:
        out.append(wxid_full)
    return out


def find_kvcomm_codes() -> list:
    """扫全部 kvcomm 目录提取 code（带进程内 TTL 缓存）。"""
    import glob

    m = _facade()
    plat = m.platform if m is not None else platform
    path_cls = m.Path if m is not None else Path
    lock = m._KVCOMM_LOCK if m is not None else _KVCOMM_LOCK
    memo = m._KVCOMM_CODES_MEMO if m is not None else _KVCOMM_CODES_MEMO
    ttl = m._CACHE_ROOTS_TTL if m is not None else _CACHE_ROOTS_TTL

    use_cache = getattr(glob.glob, "__module__", "") == "glob"
    cache_key = (
        plat.system(),
        os.environ.get("APPDATA", ""),
        str(path_cls.home()),
    )
    now = time.monotonic()
    if use_cache:
        with lock:
            hit = memo.get(cache_key)
            if hit is not None and (now - hit[0]) < ttl:
                return list(hit[1])

    codes = set()
    # net_1/net_2 等多网络配置文件目录与 net/ 平级，各账号的 code 可能
    # 落在不同 net* 下（实测一账号 code 只在 net_1/kvcomm → 此前恒扫不到，
    # 该账号全部图片解不开）。
    #
    # P3-4：硬编码 C:/Users/*/AppData 只在"微信装在 C 盘默认用户目录"时成立
    # （用户目录在 D 盘、漫游目录被重定向都扫不到）。优先用 %APPDATA% 拼真实
    # Tencent 路径；环境变量缺失/为空时才退回旧通配符兜底。
    pats = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        tencent = appdata.replace("\\", "/").rstrip("/") + "/Tencent"
        pats += [
            f"{tencent}/xwechat/net*/kvcomm/key_*_*.statistic",
            f"{tencent}/xwechat/ilink/kvcomm/key_*_*.statistic",
            f"{tencent}/WeChat/*/kvcomm/key_*_*.statistic",
        ]
    pats += [
        r"C:/Users/*/AppData/Roaming/Tencent/xwechat/net*/kvcomm/key_*_*.statistic",
        r"C:/Users/*/AppData/Roaming/Tencent/xwechat/ilink/kvcomm/key_*_*.statistic",
        r"C:/Users/*/AppData/Roaming/Tencent/WeChat/*/kvcomm/key_*_*.statistic",
    ]
    if plat.system() == "Darwin":
        # macOS 的 kvcomm 落盘位置在各 WeChat 沙箱容器下，文件名格式与
        # Windows 版一致（key_<code>_<...>.statistic）。此前只扫 Windows
        # 路径 → macOS 上本函数恒空集 → candidate_keys() 恒无候选 →
        # 账号级媒体密钥永远推导不出来，所有聊天/朋友圈图片都解不开
        # （P0-1，吸收自 PR #28）。容器名按含 "wechat" 匹配而非硬编码，
        # 与 discover.find_wechat_data_dirs() 一致，兼容改名/马甲包。
        containers = path_cls.home() / "Library" / "Containers"
        try:
            entries = [e for e in containers.iterdir()
                       if e.is_dir() and "wechat" in e.name.lower()]
        except OSError:
            entries = []
        for entry in entries:
            data = entry / "Data"
            pats += [
                str(data / "Documents" / "app_data" / "net" / "kvcomm" / "key_*_*.statistic"),
                str(data / "Documents" / "app_data" / "ilink" / "kvcomm" / "key_*_*.statistic"),
                str(data / "Documents" / "app_data" / "roam" / "ilink" / "kvcomm" / "key_*_*.statistic"),
                str(data / "Documents" / "app_data" / "radium" / "ilink" / "*" / "kvcomm" / "key_*_*.statistic"),
                str(data / ".wxapplet" / "ilink" / "*" / "kvcomm" / "key_*_*.statistic"),
            ]
    for pat in pats:
        for f in glob.glob(pat):
            mt = re.match(r".*[\\/]key_(\d+)_", f.replace("\\", "/"))
            if mt:
                codes.add(int(mt.group(1)))
    res = sorted(codes)
    if use_cache:
        with lock:
            memo[cache_key] = (time.monotonic(), res)
    return list(res)


def _image_sig(data: bytes):
    for sig, ext, ctype in _IMAGE_SIGS:
        if data.startswith(sig):
            return ext, ctype
    return None, None


def _xor_table(xor_key: int) -> bytes:
    return bytes(i ^ xor_key for i in range(256))


def decrypt_v2_body(data: bytes, aes_key: bytes, xor_key: int):
    """V2 整文件解密 → (bytes, ext) 或 (None, None)。

    审计 §4.4（方案②）：三处失败在函数内部直接 detailed 区分原因
    （too-short / bad-aes-size / head-not-image），不改返回签名、
    不动 5 个解包调用点。head-not-image 是"密钥错或密文损坏"的混合信号
    （V2 无签名字段，用 reason 码 head-not-image 而非 sig-miss）。"""
    m = _facade()
    lg = m._media_logger if m is not None else _media_logger
    sig_fn = m._image_sig if m is not None else _image_sig
    xor_fn = m._xor_table if m is not None else _xor_table
    if len(data) < 31:
        try:
            lg.detailed("media", f"V2解密失败 too-short len={len(data)}")
        except Exception:
            pass  # 埋点失败不影响返回解密失败
        return None, None
    aes_size = struct.unpack("<I", data[6:10])[0]
    if aes_size <= 0 or 15 + aes_size + 16 > len(data):
        try:
            lg.detailed(
                "media", f"V2解密失败 bad-aes-size aes_size={aes_size} len={len(data)}")
        except Exception:
            pass  # 埋点失败不影响返回解密失败
        return None, None
    head = AES.new(aes_key, AES.MODE_ECB).decrypt(data[15: 15 + aes_size])
    ext, ctype = sig_fn(head)
    if ext is None:
        try:
            lg.detailed(
                "media", f"V2解密失败 head-not-image head={head[:8].hex()}")
        except Exception:
            pass  # 埋点失败不影响返回解密失败
        return None, None
    tail = data[15 + aes_size + 16: 15 + aes_size + 16 + struct.unpack(
        "<I", data[10:14])[0]]
    table = xor_fn(xor_key)
    return head + tail.translate(table), ctype


def candidate_keys(wxid_full: str):
    """生成候选 (aes_key, xor_key)：持久缓存优先，其次 kvcomm 派生。

    派生账号名用 wxid_key_variants()：目录名 `<username>_<4hex>` 的自定义
    微信号账号按原样派生必错号（见该函数注释），多一个候选只是多一次 md5。
    """
    m = _facade()
    load_fn = m._load_key_cache if m is not None else _load_key_cache
    clean_fn = m.clean_wxid if m is not None else clean_wxid
    codes_fn = m.find_kvcomm_codes if m is not None else find_kvcomm_codes
    variants_fn = m.wxid_key_variants if m is not None else wxid_key_variants
    lg = m._media_logger if m is not None else _media_logger
    out = []
    cache = load_fn().get(clean_fn(wxid_full))
    if cache:
        try:
            out.append((bytes.fromhex(cache["aes"]), int(cache["xor"], 16)))
        except (KeyError, ValueError):
            try:
                lg.detailed(
                    "media", f"缓存密钥格式非法 wx={clean_fn(wxid_full)}")
            except Exception:
                pass  # 埋点失败不影响继续从 kvcomm 派生密钥
    for code in codes_fn():
        for wx in variants_fn(wxid_full):
            aes = hashlib.md5(f"{code}{wx}".encode()).hexdigest()[:16].encode()
            out.append((aes, code & 0xFF))
    # 去重保序
    seen, uniq = set(), []
    for k in out:
        if k not in seen:
            seen.add(k)
            uniq.append(k)
    return uniq


def _plausible_image(body: bytes) -> bool:
    """解密产物完整性快检：头部签名已验，补尾部特征。

    拦掉半截下载或解密错尾的坏文件（实测例：白熊图 _h.dat 头部 JPEG 完好、
    尾部缺失，浏览器无法解码）。尾部窗口放宽到 64B：VoipEngine 转码产物
    会在 FFD9 后附一小段填充（实测 26B），不能按"绝对末尾"判。wxgf 不做
    强校验，由转码环节把关。
    """
    if body.startswith(b"\xff\xd8\xff"):
        return body.rfind(b"\xff\xd9") >= len(body) - 64
    if body.startswith(b"\x89PNG"):
        return b"IEND" in body[-64:]
    if body.startswith(b"GIF8"):
        return b"\x3b" in body[-8:]
    return True


def _decrypt_any(data: bytes, wxid: str):
    """按文件头分派解密 → (bytes, ctype) 或 (None, None)。"""
    if not data:
        # 0 字节 .dat（下载中断/磁盘满）：下面 V0 分支的 data[0] 会 IndexError，
        # 网页端没有 try 兜 → 500 + 完整 traceback 回显
        return None, None
    m = _facade()
    cand_fn = m.candidate_keys if m is not None else candidate_keys
    dec_v2 = m.decrypt_v2_body if m is not None else decrypt_v2_body
    remember_fn = m._remember_key if m is not None else _remember_key
    xor_fn = m._xor_table if m is not None else _xor_table
    sig_fn = m._image_sig if m is not None else _image_sig
    head = data[:6]
    if head == V2_MAGIC:
        for aes_key, xor_key in cand_fn(wxid):
            body, ctype = dec_v2(data, aes_key, xor_key)
            if body:
                remember_fn(wxid, aes_key, xor_key)
                return body, ctype
        return None, None
    if head == V1_MAGIC:
        return dec_v2(data, V1_FIXED_KEY, DEFAULT_XOR)
    for known, ext, ctype in _IMAGE_SIGS:
        xk = data[0] ^ known[0]
        body = data.translate(xor_fn(xk))
        ext2, _ct = sig_fn(body)
        if ext2:
            return body, ctype
    return None, None


def _remember_key(wxid_full: str, aes_key: bytes, xor_key: int) -> None:
    """把验证成功的派生 key 记下来（只存密钥，不存明文）。

    写缓存失败绝不能影响图片本身：静态目录里多个导出进程/请求线程会同时
    读改写这个文件，旧实现把异常一路上抛——已经成功解密的图片被记成
    ok=False（导出）或直接 500（网页端）。这里吞掉 OSError 只留痕。
    线程内用锁串行化"读-改-写"，跨进程靠唯一临时名（_save_key_cache）。
    """
    m = _facade()
    clean_fn = m.clean_wxid if m is not None else clean_wxid
    lock = m._KEY_CACHE_LOCK if m is not None else _KEY_CACHE_LOCK
    load_fn = m._load_key_cache if m is not None else _load_key_cache
    save_fn = m._save_key_cache if m is not None else _save_key_cache
    lg = m._media_logger if m is not None else _media_logger
    try:
        wx_clean = clean_fn(wxid_full)
        rec = {"aes": aes_key.hex(), "xor": f"{xor_key:02x}"}
        with lock:
            cache = load_fn()
            if cache.get(wx_clean) == rec:
                return
            cache[wx_clean] = rec
            save_fn(cache)
    except OSError as e:
        try:
            lg.warn("media", f"派生密钥缓存写入失败（本次解密不受影响）: "
                             f"{type(e).__name__}: {e}")
        except Exception:
            pass  # 埋点失败不影响本次解密


def extract_md5_from_xml(text: str):
    # 左边界：真实 XML 里并存 originsourcemd5 / androidmd5 / cdnthumbmd5 等属性，
    # 裸 `md5\s*=` 只靠"真实 md5 属性恰好排在前面"才不误命中（实测 4343 条 0 例，
    # 但那是运气）。加左边界后与属性顺序无关。
    m = re.search(r'(?<![0-9A-Za-z_])md5\s*=\s*["\']([0-9a-fA-F]{32})["\']', text)
    return m.group(1).lower() if m else None
