"""媒体文件定位：hardlink / attach / bubble / thumb / video 路径解析。"""
import glob
import hashlib
import sqlite3
import time
from pathlib import Path

from siwx import logger as _media_logger
from siwx.db_utils import open_readonly_db

from .cache import (
    _CACHE_ROOTS_LOCK,
    _CACHE_ROOTS_MEMO,
    _CACHE_ROOTS_TTL,
    _HARDLINK_META_CACHE,
    _HARDLINK_META_LOCK,
    _HARDLINK_META_MAX,
    _VIDEO_IDX_LOCK,
    _VIDEO_IDX_MEMO,
    _facade,
)
from .decrypt import _within_root, valid_md5


# ── 路径解析：消息 md5 → 磁盘 .dat ──────────────────────────────────

def _hardlink_meta(conn: sqlite3.Connection, hl: Path) -> tuple[dict, str]:
    """按 hardlink.db 文件签名缓存静态的 dir2id 映射表与 storage_root。"""
    m = _facade()
    lock = m._HARDLINK_META_LOCK if m is not None else _HARDLINK_META_LOCK
    cache = m._HARDLINK_META_CACHE if m is not None else _HARDLINK_META_CACHE
    max_entries = m._HARDLINK_META_MAX if m is not None else _HARDLINK_META_MAX
    try:
        st = hl.stat()
        sig = (st.st_size, st.st_mtime_ns)
    except OSError:
        sig = None
    key = (str(hl), sig)
    if sig is not None:
        with lock:
            hit = cache.get(key)
            if hit is not None:
                cache.move_to_end(key)
                return hit

    names: dict = {}
    try:
        for did, uname in conn.execute("SELECT rowid, username FROM dir2id"):
            if uname:
                names[did] = uname
    except sqlite3.Error:
        pass  # 兼容缺少 dir2id 表的精简测试库
    try:
        uuid_row = conn.execute(
            "SELECT ValueStdStr FROM db_info WHERE Key='uuid'").fetchone()
        storage_root = (uuid_row[0] or "").split("_", 2)[-1] if uuid_row else ""
    except sqlite3.Error:
        storage_root = ""

    val = (names, storage_root)
    if sig is not None:
        with lock:
            cache[key] = val
            cache.move_to_end(key)
            while len(cache) > max_entries:
                cache.popitem(last=False)
    return val


def resolve_image_path(acc_out_dir: Path, md5: str, wxid: str = None):
    """hardlink 链路：md5 → (file_name, dir1, dir2) → 绝对路径。"""
    m = _facade()
    valid_fn = m.valid_md5 if m is not None else valid_md5
    lg = m._media_logger if m is not None else _media_logger
    open_db = m.open_readonly_db if m is not None else open_readonly_db
    meta_fn = m._hardlink_meta if m is not None else _hardlink_meta
    data_roots_fn = m._wechat_data_roots if m is not None else _wechat_data_roots
    within_fn = m._within_root if m is not None else _within_root

    hl = acc_out_dir / "hardlink" / "hardlink.db"
    if not hl.is_file() or not valid_fn(md5):
        # 审计 §4.4：hardlink 链路不可用此前全静默
        try:
            lg.detailed(
                "media", f"hardlink不可用 db={hl.is_file()} md5_len={len(md5 or '')}")
        except Exception:
            pass  # 埋点失败不影响返回空列表
        return []
    with open_db(hl) as conn:
        rows = conn.execute(
            "SELECT file_name, dir1, dir2 FROM image_hardlink_info_v4 "
            "WHERE md5=? OR file_name LIKE ? "
            "ORDER BY CASE WHEN file_name LIKE '%\\_t\\_%' ESCAPE '\\' THEN 2 "
            "WHEN file_name LIKE '%\\_h%' ESCAPE '\\' THEN 3 ELSE 1 END",
            (md5, md5 + "%")).fetchall()
        names, storage_root = meta_fn(conn, hl)

    wxid = wxid or ""
    out = []
    search_bases = [Path(storage_root) / wxid / "msg" / "attach"]
    for data_root in data_roots_fn(wxid):
        alt = data_root / "msg" / "attach"
        if alt not in search_bases:
            search_bases.append(alt)
    for file_name, d1, d2 in rows:
        d1n, d2n = names.get(d1, ""), names.get(d2, "")
        for base in search_bases:
            for cand in (
                base / d1n / d2n / "Img" / file_name,
                base / d1n / d2n / "Img" / (file_name + ".dat"),
                base / d1n / d2n / file_name,
                base / d2n / "Img" / file_name,
            ):
                # DB 里的 file_name / dir 名同样不可信：凡解析后逃出 attach 根的
                # 拼接结果（绝对路径、..、符号链接）一律丢弃。
                if within_fn(cand, base) and cand not in out:
                    out.append(cand)
    return out


def _wechat_data_roots(wxid_full: str) -> list:
    """该账号 xwechat_files/<wxid> 根目录列表（不要求 cache/ 存在，TTL memo）。"""
    m = _facade()
    lock = m._CACHE_ROOTS_LOCK if m is not None else _CACHE_ROOTS_LOCK
    memo = m._CACHE_ROOTS_MEMO if m is not None else _CACHE_ROOTS_MEMO
    ttl = m._CACHE_ROOTS_TTL if m is not None else _CACHE_ROOTS_TTL
    now = time.time()
    key = ("data", wxid_full)
    with lock:
        hit = memo.get(key)
        if hit is not None and now - hit[0] < ttl:
            return list(hit[1])
    from siwx.discover import find_wechat_data_dirs
    out = []
    for wxid, db in find_wechat_data_dirs():
        if wxid != wxid_full:
            continue
        root = Path(db).parent
        if root not in out:
            out.append(root)
    with lock:
        memo[key] = (time.time(), out)
    return list(out)


def _wechat_cache_roots(wxid_full: str):
    """该账号的 cache/ 根目录列表（进程内 TTL memo，线程安全）。

    旧实现每张图都调一次 find_wechat_data_dirs()：26 个盘符 is_dir() + Users
    一层 iterdir，而且 discover 每次都无条件 detailed 打一条扫描日志——实测
    logs/siwx.log 里 42% 的行都是这条，把 UI 的 5000 行环形缓冲反复冲掉。
    """
    m = _facade()
    lock = m._CACHE_ROOTS_LOCK if m is not None else _CACHE_ROOTS_LOCK
    memo = m._CACHE_ROOTS_MEMO if m is not None else _CACHE_ROOTS_MEMO
    ttl = m._CACHE_ROOTS_TTL if m is not None else _CACHE_ROOTS_TTL
    data_roots_fn = m._wechat_data_roots if m is not None else _wechat_data_roots
    now = time.time()
    with lock:
        hit = memo.get(wxid_full)
        if hit is not None and now - hit[0] < ttl:
            return list(hit[1])
    out = [r / "cache" for r in data_roots_fn(wxid_full)
           if (r / "cache").is_dir()]
    with lock:
        memo[wxid_full] = (time.time(), out)
    return list(out)


def bubble_paths(wxid_full: str, chat: str, local_id: int, ts: int,
                 bubble_md5: str = None, xml_md5: str = None):
    """消息气泡缓存：cache/<月>/Message/<md5(chat)>/Bubble/<名>_b.dat。

    命名有两种实测形态：
      a) packed_info_data 内嵌的 md5（消息→气泡精确映射，优先）
      b) {local_id}_{ts} 消息定位
    目录名 = md5(会话username)，实测确认。
    """
    m = _facade()
    valid_fn = m.valid_md5 if m is not None else valid_md5
    cache_roots_fn = m._wechat_cache_roots if m is not None else _wechat_cache_roots
    within_fn = m._within_root if m is not None else _within_root

    target = hashlib.md5((chat or "").encode()).hexdigest()
    # 实测两种文件名形态：<md5>_b.dat 与 <local_id>_<ts>_b.dat。local_id 分支
    # 必须带下划线边界并带上 ts：旧写法 f"{local_id}*.dat" 里 local_id=9 会命中
    # 91_…、9abc… 等同目录的兄弟文件，先选错再缓存 → 同一张图反复显示错图。
    patterns = []
    for md5v in (bubble_md5, xml_md5):
        if valid_fn(md5v):
            patterns.append(f"{glob.escape(md5v)}*.dat")
    try:
        lid = int(local_id or 0)
    except (TypeError, ValueError):
        lid = 0
    try:
        tsn = int(ts or 0)
    except (TypeError, ValueError):
        tsn = 0
    if lid:
        patterns.append(f"{lid}_{tsn}_*.dat" if tsn else f"{lid}_*.dat")
    out = []
    for cache_root in cache_roots_fn(wxid_full):
        for pat in patterns:
            for f in cache_root.glob(f"*/Message/{target}/Bubble/{pat}"):
                if f.is_file() and within_fn(f, cache_root) and f not in out:
                    out.append(f)
    return out


def thumb_paths(wxid_full: str, chat: str, local_id: int, ts: int):
    """明文缩略图：cache/<月>/Message/<md5(chat)>/Thumb/{local_id}_{ts}_thumb.jpg

    命名实测统一为 {local_id}_{ts}_thumb.jpg，与 bubble_paths 同理必须带 ts：
    消息按月分库、local_id 每月重排，同会话不同年份会撞号（实测 local_id=45
    同时是 2020-03 的图片消息与 2025-09 的视频号消息）。裸 {local_id}_* 会把
    别的年份消息的缩略图配到本消息上——原图早已清理时三级来源只剩这里，
    错图会静默顶替正确结果；缺图好过错图，ts 缺失才退回裸前缀。
    """
    m = _facade()
    cache_roots_fn = m._wechat_cache_roots if m is not None else _wechat_cache_roots
    within_fn = m._within_root if m is not None else _within_root

    try:
        lid = int(local_id)
        tsn = int(ts) if ts else 0
    except (TypeError, ValueError):
        return []
    target = hashlib.md5((chat or "").encode()).hexdigest()
    pat = f"{lid}_{tsn}_*" if tsn else f"{lid}_*"
    out = []
    for cache_root in cache_roots_fn(wxid_full):
        for f in cache_root.glob(f"*/Message/{target}/Thumb/{pat}"):
            if f.is_file() and within_fn(f, cache_root) and f not in out:
                out.append(f)
    return out


# ── 视频（4.x 明文直存，无需解密）────────────────────────────────────
# 实测 WeChat 4.1.x：视频落盘即标准 MP4（ftyp mp42）、缩略图即 JPEG，均不加密，
# 与图片的 V0/V1/V2 加密完全不同。存放于 msg/video/<年-月>/<md5>.mp4 +
# <md5>_thumb.jpg；文件名 md5 来自消息 packed_info_data（protobuf field 8，
# "\x42\x20"+32hex），与视频内容 md5 无关（实测 5/5 均不同）。
# cache/**/VideoTemp/ 是流式临时目录，实测恒为空，不作为来源。

def video_index(wxid_full: str, extra_roots=()) -> dict:
    """该账号 msg/video/ 下 {md5: {"video": Path, "thumb": Path}} 索引（TTL memo）。

    月份目录未知（覆盖年份不定），一次全量扫描建索引（实测 749 文件毫秒级），
    之后按 md5 直查。多数据根（换盘/迁移残留）全合并：同 md5 取更大的文件，
    防半成品/中断下载的空壳顶掉完整文件。

    extra_roots：调用方已知的账号数据根（导出链路经 media_backup._account_root
    定位到的那一个）。与自动发现结果合并去重——这样"导出"与"网页预览"共用
    同一套选取规则（同 md5 取最大），不会再出现两边拿到不同副本的情况。
    """
    m = _facade()
    lock = m._VIDEO_IDX_LOCK if m is not None else _VIDEO_IDX_LOCK
    memo = m._VIDEO_IDX_MEMO if m is not None else _VIDEO_IDX_MEMO
    ttl = m._CACHE_ROOTS_TTL if m is not None else _CACHE_ROOTS_TTL

    extra = tuple(Path(r) for r in extra_roots)
    memo_key = (wxid_full, tuple(sorted(str(r) for r in extra)))
    now = time.time()
    with lock:
        hit = memo.get(memo_key)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
    from siwx.discover import find_wechat_data_dirs
    roots = []
    for wxid, db in find_wechat_data_dirs():
        if wxid != wxid_full:
            continue
        roots.append(Path(db).parent)
    roots.extend(extra)
    idx: dict = {}
    seen_roots = set()
    for root in roots:
        try:
            root_key = str(root.resolve()).casefold()
        except OSError:
            root_key = str(root).casefold()
        if root_key in seen_roots:
            continue
        seen_roots.add(root_key)
        video_root = root / "msg" / "video"
        if not video_root.is_dir():
            continue
        try:
            files = [p for p in video_root.rglob("*") if p.is_file()]
        except OSError:
            continue
        for f in files:
            name = f.name
            if name.endswith(".mp4"):
                md5, kind = name[:-4], "video"
            elif name.endswith("_thumb.jpg"):
                md5, kind = name[:-10], "thumb"
            else:
                continue
            ent = idx.setdefault(md5, {})
            old = ent.get(kind)
            try:
                if old is None or f.stat().st_size > old.stat().st_size:
                    ent[kind] = f
            except OSError:
                continue
    with lock:
        memo[memo_key] = (time.time(), idx)
    return idx


def locate_video(wxid_full: str, md5: str):
    """按 packed_info md5 定位视频与缩略图 → (video_path|None, thumb_path|None)。"""
    m = _facade()
    valid_fn = m.valid_md5 if m is not None else valid_md5
    idx_fn = m.video_index if m is not None else video_index
    if not valid_fn(md5):
        return None, None
    ent = idx_fn(wxid_full).get(md5.lower())
    if not ent:
        return None, None
    return ent.get("video"), ent.get("thumb")


def attach_paths(wxid_full: str, chat: str, xml_md5: str,
                 bubble_md5: str = None):
    """按消息 XML md5 直查原图目录：msg/attach/{md5(chat)}/**/Img/<md5>*.dat。

    返回按质量排序的候选：聊天显示版(.dat) → 高清(_h.dat) → 缩略(_t.dat)。
    （目录名 = md5(会话username)，与 hardlink 表解耦，覆盖其缺记录的情况。）

    实测 WeChat 4.x 的 attach 文件名取自消息 packed_info 的 md5（气泡 md5），
    与消息 XML 里的 md5 属性不是同一个值；两个前缀都要试，否则缩略图
    明明就在 attach 目录下也永远匹配不上（三级来源全空的实测根因）。

    P2-9：不再强依赖 cache/ 目录存在——先走 discover 的账号数据根
    （xwechat_files/<wxid>），只在定位不到时才回退 cache 根的父目录。
    """
    m = _facade()
    valid_fn = m.valid_md5 if m is not None else valid_md5
    data_roots_fn = m._wechat_data_roots if m is not None else _wechat_data_roots
    cache_roots_fn = m._wechat_cache_roots if m is not None else _wechat_cache_roots
    within_fn = m._within_root if m is not None else _within_root

    prefixes = []
    for mv in (xml_md5, bubble_md5):
        if valid_fn(mv) and mv not in prefixes:
            prefixes.append(mv)
    if not prefixes:
        return []
    target = hashlib.md5((chat or "").encode()).hexdigest()
    roots = list(data_roots_fn(wxid_full))
    for cache_root in cache_roots_fn(wxid_full):
        p = Path(cache_root).parent
        if p not in roots:
            roots.append(p)
    out = []
    seen = set()
    for root in roots:
        attach_root = root / "msg" / "attach" / target
        if not attach_root.is_dir():
            continue
        for prefix in prefixes:
            try:
                matches = attach_root.rglob(f"{glob.escape(prefix)}*.dat")
                for f in matches:
                    if not f.is_file() or not within_fn(f, attach_root):
                        continue
                    key = str(f)
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append(f)
            except OSError:
                continue

    def _rank(p: Path):
        n = p.name
        if "_t.dat" in n: return 2
        if "_h" in n: return 1     # 高清原图
        return 0                    # 聊天显示版
    return sorted(out, key=_rank)
