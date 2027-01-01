"""媒体解密内存缓存、锁与离线备份索引（单实例可变状态中心）。

所有进程内缓存字典/锁均在此处创建一次，再由 ``siwx.media`` 门面原样再导出；
可变标量（如 ``_IMG_CACHE_BYTES``）经 ``_facade()`` 读写 ``siwx.media``，
避免拆分后出现两份各自演化的副本。
"""
import os
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path


def _facade():
    """返回已加载的 ``siwx.media`` 门面模块，供子模块解析可被 patch 的符号。"""
    return sys.modules.get("siwx.media")


# ── 内存缓存（程序关闭即释放，不落盘） ──────────────────────────────
_IMG_CACHE: "OrderedDict[str, tuple[bytes, str]]" = OrderedDict()
_IMG_CACHE_MAX = 200            # 条数上限（第二道闸；字节预算才是主闸）
# P1-7：字节预算。条数上限挡不住大图——聊天页每张都带 hq=1 高清原图
# （中位几百 KB、可达数 MB），200 张 × 数 MB 就是数百 MB 到 GB 级常驻。
# 缓存条目存转码后的编码字节串，len(body) 即真实主体占用；hq 高清与
# 缩略图走同一缓存、同一口径。与 chat_store._decoded_cache_put（256MB）
# 同一套"字节预算 + LRU"先例。
_IMG_CACHE_MAX_BYTES = 128 * 1024 * 1024
_IMG_CACHE_BYTES = 0            # 当前缓存字节总量（受 _IMG_CACHE_LOCK 保护）
# LRU OrderedDict 的 move_to_end / popitem 并发调用会损坏内部链表
# （最坏返回错误图片字节），Web API 多线程访问必须持锁
_IMG_CACHE_LOCK = threading.Lock()


def _img_cache_put(cache_key: str, body: bytes, ctype: str) -> None:
    """写入图片缓存并维持条数 + 字节双预算（P1-7）。

    同键替换先扣旧占用再计新占用；超预算按 LRU 淘汰。单条就超预算时
    会被自身淘汰（缓存为空）——与 _decoded_cache_put 同策略：预算是硬闸，
    不因单条超限放水，GB 级单图本就不该常驻。
    """
    global _IMG_CACHE_BYTES
    m = _facade()
    lock = m._IMG_CACHE_LOCK if m is not None else _IMG_CACHE_LOCK
    cache = m._IMG_CACHE if m is not None else _IMG_CACHE
    max_entries = m._IMG_CACHE_MAX if m is not None else _IMG_CACHE_MAX
    max_bytes = m._IMG_CACHE_MAX_BYTES if m is not None else _IMG_CACHE_MAX_BYTES
    with lock:
        cur_bytes = m._IMG_CACHE_BYTES if m is not None else _IMG_CACHE_BYTES
        old = cache.pop(cache_key, None)
        if old is not None:
            cur_bytes -= len(old[0])
        cache[cache_key] = (body, ctype)
        cur_bytes += len(body)
        while cache and (
                len(cache) > max_entries
                or cur_bytes > max_bytes):
            _k, (_b, _ct) = cache.popitem(last=False)
            cur_bytes -= len(_b)
        if cur_bytes < 0:      # 防御：计数永不为负
            cur_bytes = 0
        if m is not None:
            m._IMG_CACHE_BYTES = cur_bytes
        else:
            _IMG_CACHE_BYTES = cur_bytes


# media_key.json 的"读-改-写"可重入线程锁（_remember_key 持锁调 _load_key_cache/_save_key_cache）
_KEY_CACHE_LOCK = threading.RLock()
_KEY_FILE_MEMO: dict = {"path": None, "sig": None, "data": None}

# media_backup.py 全量备份目录的 md5 → 文件路径索引。全量导出/批量浏览
# 时同一个备份目录会被反复查（同一张图可能被多条消息引用），每次都现场
# rglob 六种扩展名等于把整棵目录树重新遍历一遍。按 backup_root 路径缓存
# 索引，带目录签名与短 TTL，并在备份完成时主动失效。
_BACKUP_INDEX: dict = {}
_BACKUP_INDEX_LOCK = threading.Lock()
_BACKUP_INDEX_TTL = 10.0


def _backup_dir_sig(backup_root: Path):
    """backup_root 轻量签名：(root_mtime_ns, 子目录计数, 最大子目录 mtime_ns)。"""
    try:
        st = backup_root.stat()
        sub_count = 0
        max_mtime = st.st_mtime_ns
        with os.scandir(backup_root) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False):
                    sub_count += 1
                    try:
                        mt = e.stat(follow_symlinks=False).st_mtime_ns
                        if mt > max_mtime:
                            max_mtime = mt
                    except OSError:
                        pass  # 并发删除的子目录跳过
        return (st.st_mtime_ns, sub_count, max_mtime)
    except OSError:
        return None


def invalidate_backup_index(backup_root: Path | None = None) -> None:
    """全量媒体备份写入/完成后主动失效备份索引。"""
    m = _facade()
    lock = m._BACKUP_INDEX_LOCK if m is not None else _BACKUP_INDEX_LOCK
    index = m._BACKUP_INDEX if m is not None else _BACKUP_INDEX
    with lock:
        if backup_root is None:
            index.clear()
        else:
            index.pop(str(backup_root), None)


def _backup_index_for(backup_root: Path) -> dict:
    m = _facade()
    lock = m._BACKUP_INDEX_LOCK if m is not None else _BACKUP_INDEX_LOCK
    index = m._BACKUP_INDEX if m is not None else _BACKUP_INDEX
    ttl = m._BACKUP_INDEX_TTL if m is not None else _BACKUP_INDEX_TTL
    dir_sig_fn = m._backup_dir_sig if m is not None else _backup_dir_sig
    key = str(backup_root)
    now = time.monotonic()
    sig = dir_sig_fn(backup_root)
    with lock:
        hit = index.get(key)
        if hit is not None:
            h_sig, h_ts, h_idx = hit
            if h_sig == sig and (now - h_ts) < ttl:
                return h_idx
        idx: dict = {}
        for p in backup_root.rglob("*"):
            if not p.is_file():
                continue
            name = p.name
            if len(name) >= 32:
                md5 = name[:32]
                if all(c in "0123456789abcdef" for c in md5):
                    idx.setdefault(md5, []).append(p)
        index[key] = (dir_sig_fn(backup_root), time.monotonic(), idx)
        return idx


# cache 根目录 / kvcomm / video / hardlink 元数据的进程内并发安全缓存
_CACHE_ROOTS_MEMO: dict = {}
_CACHE_ROOTS_LOCK = threading.Lock()
_CACHE_ROOTS_TTL = 60.0

_KVCOMM_CODES_MEMO: dict = {}
_KVCOMM_LOCK = threading.Lock()

_HARDLINK_META_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_HARDLINK_META_LOCK = threading.Lock()
_HARDLINK_META_MAX = 16

_VIDEO_IDX_MEMO: dict = {}
_VIDEO_IDX_LOCK = threading.Lock()
