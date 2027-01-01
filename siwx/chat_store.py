"""聊天数据访问层：分片索引、解码缓存、联系人/会话查询。

读的是解密产物（output/<wxid>/ 下的 message_*.db、contact.db、session.db）。
本模块里的缓存都是进程级内存缓存，程序关闭即消失：

- 分片索引 _SHARD_INDEX：会话 → [(shard, table)]，按文件签名失效；
- 解码缓存 _DECODED_CACHE：整分片的解码行，字节预算 + LRU 淘汰，
  超预算的分片降级为 _TextOnlyShard（只留文本列与小写列）；
- 联系人 / 会话缓存 _CONTACT_CACHE / _SESSION_CACHE。

消息文本的解析与富化在 siwx.chat_parse。这里的名字经 siwx.api_chat
兼容再导出；本模块不 import api_chat（无环）。
"""
import hashlib
import os
import re
import sqlite3
import threading
from collections import OrderedDict
from pathlib import Path

from siwx import logger as _logger
from siwx import paths as _paths
from siwx.db_utils import open_readonly_db
from siwx.session_classify import (
    classify_label, classify_username, fallback_display,
)

# ── 分片索引（表名 → 分片路径）──────────────────────────────────
# message/ 下有十几个 *.db，而一个会话的 Msg_ 表通常只落在 1~2 个分片里；每个会话
# 却要把全部库打开查一遍 sqlite_master。实测这一步占导出总耗时的 99.5%
# （12k 条会话：close 3.1s + master 1.2s，真正的数据读取只有 78ms）。
# 这里按目录 mtime_ns 缓存索引，扫一次后：两遍导出、多会话批量、聊天页、MCP 共用。
#
# 索引覆盖 message/ 下全部 *.db（含 biz_message_*.db）：聊天页、导出、MCP
# 同一口径，不漏会话。
_SHARD_INDEX: dict = {}


_CONTACT_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_CONTACT_CACHE_MAX = 64


_SESSION_CACHE: dict = {}


_SHARD_LOCK = threading.Lock()


_CACHE_LOCK = threading.Lock()


_HOLDER_SESSIONS = {"brandsessionholder", "brandservicesessionholder", "@placeholder_foldgroup"}


# ── 聊天内搜索/筛选 ────────────────────────────────────────────
# message_content 可能是 zstd 压缩 BLOB，SQL LIKE 会漏掉全部压缩行——
# 关键词匹配必须在 Python 层解码后做。解码按 (库, 签名, 表名) 缓存，
# 逐行 zstd 解码的成本摊到第一次查询，之后同分片的搜索/翻页纯内存扫描。
_DECODED_CACHE: "OrderedDict[tuple, object]" = OrderedDict()


_DECODED_CACHE_LOCK = threading.Lock()


_DECODED_CACHE_MAX_SHARDS = 12   # 有界 LRU：大库全文缓存最多留 12 个分片


# 字节预算：条数上限挡不住「单分片几十万行」，估算总占用超过该值同样
# 按 LRU 淘汰。估算口径见 _estimate_rows_bytes。
_DECODED_CACHE_MAX_BYTES = 256 * 1024 * 1024


_DECODED_CACHE_SIZES: dict = {}   # sig -> 估算字节数（与 _DECODED_CACHE 同步维护）


_DECODED_CACHE_BYTES = 0          # 当前估算总字节（受 _DECODED_CACHE_LOCK 保护）


_ROW_OVERHEAD_BYTES = 200         # 每行元组/整数/None 的固定开销估算


# 缓存条目结构版本号，拼进缓存签名：条目结构一变就 bump——新旧条目键不同，
# 进程内留存的旧条目不会被新代码误读。
_DECODED_CACHE_VERSION = 2


class _TextOnlyShard:
    """超预算分片的降级缓存条目。

    packed 字节通常占解码结果的大头，整分片塞不进预算时改为只缓存
    文本列（packed 置 None）＋预算内多存一列预折叠小写文本（lower 在
    解码时做一次，而不是每次搜索每行分配一个新串）。搜索/筛选在缓存
    条目上跑，命中行翻页时再按页从库里补取 packed（见 _refetch_packed），
    富化结果与全文缓存路径逐字段一致。
    """

    __slots__ = ("rows", "lows")

    def __init__(self, rows, lows):
        self.rows = rows        # 行形状同全文缓存，但 packed 恒为 None
        self.lows = lows        # 与 rows 平行的小写文本列


def _dir_signature(msg_dir: Path):
    """基于目录内 *.db 的 (文件名, 大小, mtime_ns) 生成签名；失败返回 None。

    注意：不能用目录自身的 mtime 做缓存键 —— 实测本机 G: 盘的目录 mtime 会随
    墙钟时间自行推进（比目录内最新文件还新），导致索引每次都被判为失效并重建，
    反而比不做缓存更慢。文件的时间戳是稳定的，因此以文件签名为准。
    18 个分片一次 scandir 约 1ms，且不需要打开数据库。
    """
    try:
        with os.scandir(msg_dir) as it:
            items = []
            for e in it:
                if e.name.endswith(".db"):
                    st = e.stat()
                    items.append((e.name, st.st_size, st.st_mtime_ns))
    except OSError:
        return None
    items.sort()
    return tuple(items)


def shard_index(msg_dir: Path) -> dict:
    """建立 {Msg_ 表名: [分片路径]}，按分片文件签名自动失效。"""
    key = str(msg_dir)
    stamp = _dir_signature(msg_dir)
    if stamp is None:
        return {}
    with _SHARD_LOCK:
        hit = _SHARD_INDEX.get(key)
        if hit is not None and hit[0] == stamp:
            return hit[1]

    index: dict = {}
    failed = 0
    first_error = None
    for db in sorted(msg_dir.glob("*.db")):
        try:
            with open_readonly_db(db) as conn:
                names = [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")]
        except sqlite3.Error as e:
            # 分片打不开即被剔除索引 → 该库里的会话在聊天页/MCP 里"消失"
            failed += 1
            first_error = first_error or e
            _logger.detailed("api", f"[shard] 分片读取失败 db={db.name}: {e}")
            continue
        for t in names:
            if t.startswith("Msg_"):
                index.setdefault(t, []).append(db)

    if failed:
        # 不完整的索引绝不入缓存：否则在目录签名变化前，失败分片里的会话会
        # 一直"消失"（进程重启才能恢复）。瞬时失败（文件锁/杀软占用）应由
        # 下一次请求自愈，所以顺带清掉该 key 的旧条目，强制重建。
        _logger.warn("api", f"[shard] 分片读取失败 failed={failed} "
                            f"err={type(first_error).__name__}，本次索引不入缓存，"
                            f"下次请求重建 dir={msg_dir.name}")
        with _SHARD_LOCK:
            _SHARD_INDEX.pop(key, None)
        return index

    with _SHARD_LOCK:
        _SHARD_INDEX[key] = (stamp, index)
    return index


def shards_for(acc: Path, chat: str) -> list:
    """包含该会话 Msg_ 表的分片路径；不存在时返回空列表。"""
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    return shard_index(Path(acc) / "message").get(table, [])


def message_tables_by_shard(acc: Path) -> dict:
    """{分片路径: [Msg_ 表名]}，供全库搜索按分片遍历（已排序）。"""
    out: dict = {}
    for table, dbs in shard_index(Path(acc) / "message").items():
        for db in dbs:
            out.setdefault(db, []).append(table)
    return {db: sorted(t) for db, t in sorted(out.items())}


try:
    import zstandard as _zstd
    _ZCTX = _zstd.ZstdDecompressor()
except ImportError:
    _ZCTX = None


# ZstdDecompressor is not thread-safe: concurrent Flask request threads
# decoding shards through the shared instance segfault the process.
_ZCTX_LOCK = threading.Lock()


ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def _file_signature(p: Path):
    """轻量缓存签名：文件不存在返回 None。"""
    try:
        st = p.stat()
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _is_official_account(username: str) -> bool:
    """微信 4.x 公众号 username 通常以 gh_ 开头。"""
    return (username or "").startswith("gh_")


# ── 本人身份集合：is_me 判定的单一数据源 ─────────────────────────
# 微信 4.x 的 xwechat_files 账号目录名 = <wxid>_<十六进制段>（如
# wxid_example_01_d29b、wxalias_example_01），owner_base 的"纯数字 uin"
# 规则剥不掉十六进制段；而消息里本人发送者是不带后缀的原始 wxid，不剥
# 的话本人消息会整体被判成对方（气泡左右错位）。剥十六进制段必须有数据
# 佐证：剥出的 wxid 真实存在于联系人表、而完整目录名不存在（目录名来自
# 磁盘文件夹命名，不是真实 wxid），避免把恰好以 _hex 结尾的真实 wxid
# 错误剥离——规则见 self_ids_for。
def owner_base(account: str) -> str:
    """从账号目录名推断本人原始 wxid：剥掉末尾的纯数字 uin 段。

    目录名形如 wxid_xxx_<uin>。不能用 `split("_6")`（uin 不以 6 开头、或
    wxid 本体含 6 开头段时会把 is_me 判定整体切错），也不能用
    media.clean_wxid()（它取第一段下划线前缀，对 wxid_a_b_1234 会切错，
    且其语义被 MMKV 密钥派生与图片路径查找依赖，不能改动）。
    与前端 chat.js::ownerUsername() 的"只剥尾部纯数字段"规则保持一致。
    """
    s = (account or "").strip()
    if re.fullmatch(r"wxid_.+_\d+", s):
        return re.sub(r"_\d+$", "", s)
    return s


_HEX_SUFFIX_RE = re.compile(r"^(.+)_[0-9a-fA-F]{1,16}$")


_CONTACT_EXISTS_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_CONTACT_EXISTS_MAX = 4096


def _contact_exists(acc, username: str) -> bool:
    """username 是否在联系人表中（进程内有界缓存，锁保护，签名变化失效）。"""
    db = Path(acc) / "contact" / "contact.db"
    try:
        sig = _file_signature(db)
    except OSError:
        sig = None
    key = (str(acc), username)
    with _CACHE_LOCK:
        cached = _CONTACT_EXISTS_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            _CONTACT_EXISTS_CACHE.move_to_end(key)
            return cached[1]
    exists = False
    failed = False
    if sig is not None and username:
        try:
            with open_readonly_db(db) as conn:
                row = conn.execute(
                    "SELECT 1 FROM contact WHERE username = ? LIMIT 1",
                    (username,)).fetchone()
                exists = row is not None
        except sqlite3.Error as e:
            failed = True
            _logger.detailed("api", f"[self] contact 查询失败 {username}: {e}")
    if not failed:
        # 瞬时失败（库被占用/损坏）绝不写签名缓存，否则在 contact.db 变更前
        # 会把一次失败固化成永久的"不是联系人"；下次请求应重试。
        with _CACHE_LOCK:
            _CONTACT_EXISTS_CACHE[key] = (sig, exists)
            _CONTACT_EXISTS_CACHE.move_to_end(key)
            while len(_CONTACT_EXISTS_CACHE) > _CONTACT_EXISTS_MAX:
                _CONTACT_EXISTS_CACHE.popitem(last=False)
    return exists


def self_ids_for(acc, account: str) -> "tuple[str, frozenset]":
    """(本人展示用 wxid, 本人 wxid 全集)。

    展示用 wxid 优先取联系人表里存在的原始 wxid（设备后缀变体不在
    联系人表，归一到它 sender_name/头像才能落到本人身上）。
    """
    account = (account or "").strip()
    ids = {account}
    base = owner_base(account)
    if base != account:
        ids.add(base)                      # 纯数字 uin 后缀：沿用既有规则
        return base, frozenset(ids)
    m = _HEX_SUFFIX_RE.match(account)
    cand = m.group(1) if m else ""
    if cand and _contact_exists(acc, cand) and not _contact_exists(acc, account):
        ids.add(cand)
        return cand, frozenset(ids)
    return account, frozenset(ids)


def _is_ghost_session(username: str, summary: str, ts: int) -> bool:
    """过滤 SessionTable 中的折叠占位/空壳会话。

    这些行通常来自微信自己的折叠入口或已注销/从未实际打开的公众号：
    没有时间、没有摘要，点开后也没有可读消息，用户会感知为“幽灵会话”。
    """
    username = (username or "").strip()
    if not username or username in _HOLDER_SESSIONS:
        return True
    if not int(ts or 0) and not (summary or "").strip():
        return True
    return False


def _contact_cache_put(p_str: str, key: tuple, sig, value: dict) -> None:
    """在 _CACHE_LOCK 外或内写入联系人缓存，清理同库旧签名并按 LRU 控制上限。"""
    with _CACHE_LOCK:
        stale = [k for k, v in _CONTACT_CACHE.items()
                 if k[0] == p_str and v[0] != sig]
        for k in stale:
            _CONTACT_CACHE.pop(k, None)
        _CONTACT_CACHE[key] = (sig, value)
        _CONTACT_CACHE.move_to_end(key)
        while len(_CONTACT_CACHE) > _CONTACT_CACHE_MAX:
            _CONTACT_CACHE.popitem(last=False)


def _contact_names(acc_dir: Path) -> dict:
    p = acc_dir / "contact" / "contact.db"
    names = {}
    sig = _file_signature(p)
    if sig is None:
        return names
    p_str = str(p)
    key = (p_str, "all")
    with _CACHE_LOCK:
        hit = _CONTACT_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            _CONTACT_CACHE.move_to_end(key)
            return hit[1]
    failed = False
    try:
        with open_readonly_db(p) as conn:
            try:
                for un, remark, nick, alias in conn.execute(
                        "SELECT username, remark, nick_name, alias FROM contact"):
                    un = (un or "").strip()
                    if not un:
                        continue
                    best = un
                    for v in (remark, nick, alias):
                        v = (v or "").strip()
                        if v and v != un and "\ufffd" not in v:
                            best = v
                            break
                    names[un] = best
            except sqlite3.Error as e:
                # schema 不匹配 → 降级到仅 username
                failed = True
                _logger.detailed("api", f"[contact] contact.db schema 降级（仅 username）"
                                        f"db={p.name}: {e}")
                try:
                    for (un,) in conn.execute("SELECT username FROM contact"):
                        if (un or "").strip():
                            names[(un or "").strip()] = (un or "").strip()
                except sqlite3.Error as e2:
                    _logger.detailed("api", f"[contact] contact.db 降级查询也失败"
                                            f"db={p.name}: {e2}")
    except Exception as e:
        # 数据库损坏 / 无法打开 → 返回空（不阻塞会话列表），但不写缓存：
        # 瞬时失败不应固化为永久空联系人表，下次请求重试自愈。
        failed = True
        _logger.warn("api", f"[contact] contact.db 打不开，联系人名降级为空 db={p.name}: "
                            f"{type(e).__name__}: {e}")
    if not failed:
        _contact_cache_put(p_str, key, sig, names)
    return names


def _contact_classify_meta(acc_dir: Path) -> dict:
    """username → (local_type, verify_flag, alias, in_biz) 分类元数据缓存。

    与联系人名缓存共用 _CONTACT_CACHE，按 contact.db 文件签名失效；biz_info
    也在同一个库里，因此无需单独签名。旧 schema 缺列/缺表时逐级降级，
    查询失败不写缓存，随后重试可自愈。
    """
    p = acc_dir / "contact" / "contact.db"
    sig = _file_signature(p)
    if sig is None:
        return {}
    p_str = str(p)
    key = (p_str, "classify_meta")
    with _CACHE_LOCK:
        hit = _CONTACT_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            _CONTACT_CACHE.move_to_end(key)
            return hit[1]
    meta = {}
    biz = set()
    failed = False
    try:
        with open_readonly_db(p) as conn:
            try:
                for un, lt, vf, al in conn.execute(
                        "SELECT username, local_type, verify_flag, alias FROM contact"):
                    un = (un or "").strip()
                    if un:
                        meta[un] = (lt, vf, al or "", False)
            except sqlite3.Error as e:
                _logger.detailed("api", f"[contact] 分类字段 schema 降级 db={p.name}: {e}")
                try:
                    for un, vf, al in conn.execute(
                            "SELECT username, verify_flag, alias FROM contact"):
                        un = (un or "").strip()
                        if un:
                            meta[un] = (None, vf, al or "", False)
                except sqlite3.Error as e2:
                    _logger.detailed("api", f"[contact] 分类字段二次降级 db={p.name}: {e2}")
                    try:
                        for (un,) in conn.execute("SELECT username FROM contact"):
                            un = (un or "").strip()
                            if un:
                                meta[un] = (None, 0, "", False)
                    except sqlite3.Error as e3:
                        failed = True
                        _logger.warn("api", f"[contact] 分类元数据读取失败 db={p.name}: {e3}")
            try:
                for (un,) in conn.execute("SELECT username FROM biz_info"):
                    un = (un or "").strip()
                    if un:
                        biz.add(un)
            except sqlite3.Error as e:
                # 旧库/裁剪库没有 biz_info 表：正常降级，仍由 gh_ 等规则判定
                _logger.detailed("api", f"[contact] biz_info 读取失败（按无表降级）"
                                        f"db={p.name}: {e}")
    except Exception as e:
        failed = True
        _logger.warn("api", f"[contact] 分类元数据打开失败 db={p.name}: "
                            f"{type(e).__name__}: {e}")
    if failed:
        return {}
    for un in biz:
        if un in meta:
            lt, vf, al, _ = meta[un]
            meta[un] = (lt, vf, al, True)
        else:
            meta[un] = (None, 0, "", True)
    _contact_cache_put(p_str, key, sig, meta)
    return meta


def _contact_names_for(acc_dir: Path, usernames) -> dict:
    """只读取指定 username 的联系人名，避免会话列表首次加载全表扫描 contact.db。"""
    wanted = sorted({(u or "").strip() for u in usernames if (u or "").strip()})
    if not wanted:
        return {}
    p = acc_dir / "contact" / "contact.db"
    sig = _file_signature(p)
    if sig is None:
        return {}
    p_str = str(p)
    # 若全量缓存已存在，直接从中取子集。
    with _CACHE_LOCK:
        full = _CONTACT_CACHE.get((p_str, "all"))
        if full is not None and full[0] == sig:
            _CONTACT_CACHE.move_to_end((p_str, "all"))
            all_names = full[1]
            return {u: all_names.get(u, u) for u in wanted}
        key = (p_str, tuple(wanted))
        hit = _CONTACT_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            _CONTACT_CACHE.move_to_end(key)
            return hit[1]

    names = {u: u for u in wanted}
    failed = False
    try:
        with open_readonly_db(p) as conn:
            try:
                for i in range(0, len(wanted), 400):
                    chunk = wanted[i:i + 400]
                    marks = ",".join("?" for _ in chunk)
                    sql = ("SELECT username, remark, nick_name, alias FROM contact "
                           f"WHERE username IN ({marks})")
                    for un, remark, nick, alias in conn.execute(sql, chunk):
                        un = (un or "").strip()
                        best = un
                        for v in (remark, nick, alias):
                            v = (v or "").strip()
                            if v and v != un and "\ufffd" not in v:
                                best = v
                                break
                        if un:
                            names[un] = best
            except sqlite3.Error as e:
                # schema 不匹配时退回全量函数，保持兼容性。
                failed = True
                _logger.detailed("api", f"[contact] contact.db schema 降级（回退全量读取）"
                                        f"db={p.name}: {e}")
                all_names = _contact_names(acc_dir)
                names = {u: all_names.get(u, u) for u in wanted}
    except Exception as e:
        failed = True
        _logger.warn("api", f"[contact] contact.db 打不开，联系人名降级 db={p.name}: "
                            f"{type(e).__name__}: {e}")
    if not failed:
        _contact_cache_put(p_str, (p_str, tuple(wanted)), sig, names)
    return names


def _decode_content(content) -> str:
    """zstd 魔数解压 + UTF-8 解码。

    失败时不再静默返回空串：空串在模板里渲染成「无内容」，
    用户无法区分「解码失败」与「这条消息本来就是空的」，也没有任何计数/日志
    （只有 detailed 埋点，默认不可见）。
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    raw = bytes(content)
    if raw[:4] == ZSTD_MAGIC and _ZCTX is not None:
        try:
            with _ZCTX_LOCK:
                raw = _ZCTX.decompressobj().decompress(raw)
        except Exception as e:
            # 只记 hex 头 + 长度，绝不透传正文（_FILE_LOG 存未脱敏原文）
            _logger.detailed("parse", f"[content] zstd 解压失败 len={len(raw)} "
                                      f"head={raw[:16].hex()}: {type(e).__name__}")
            return "[内容解压失败]"
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        _logger.detailed("parse", f"[content] UTF-8 解码失败 len={len(raw)} "
                                  f"head={raw[:16].hex()}")
        # 容错解码：丢掉个别坏字节，回收整条消息（而不是整条置空）
        return raw.decode("utf-8", "replace")


def _sender_map(conn, strict: bool = False) -> dict:
    """real_sender_id(rowid) → wxid（分片内有效）。

    strict=True 时 Name2Id 读取失败直接抛 sqlite3.Error（供需要区分「完整成功」
    与「分片失败」的缓存路径使用，避免把不完整解码结果写进签名缓存）。"""
    try:
        return {rid: un for rid, un in conn.execute("SELECT rowid, user_name FROM Name2Id")}
    except sqlite3.Error as e:
        if strict:
            raise
        # 静默归零 → 群消息发送者只能显示为空/会话名
        _logger.detailed("api", f"[sender] Name2Id 读取失败，发送者映射降级为空: {e}")
        return {}


def _estimate_rows_bytes(rows) -> int:
    """估算解码行列表的常驻内存（P3-13 字节预算用）。

    行形状: (ts, local_id, server_id, local_type, origin, rsid, text, packed, smap)。
    text 是 Python str（中文按 2 字节/字符估算，另加对象头），packed 是 bytes
    （长度即主体占用），其余字段按固定开销计。只求量级正确，不做精确测量。
    """
    total = 0
    for r in rows:
        total += _ROW_OVERHEAD_BYTES
        text = r[6] if len(r) > 6 else None
        packed = r[7] if len(r) > 7 else None
        if isinstance(text, str) and text:
            total += len(text) * 2 + 64
        if isinstance(packed, (bytes, bytearray)) and packed:
            total += len(packed)
    return total


def _cache_put(sig, entry, size: int) -> None:
    """插入解码缓存条目并维持分片数 + 字节预算（P3-13/P1-8；调用方不持锁）。

    entry 是全文行列表或 _TextOnlyShard，size 由调用方按各自口径估算。
    """
    global _DECODED_CACHE_BYTES
    with _DECODED_CACHE_LOCK:
        if _DECODED_CACHE.pop(sig, None) is not None:
            # 同签名替换：先扣掉旧占用再加新占用
            _DECODED_CACHE_BYTES -= _DECODED_CACHE_SIZES.pop(sig, 0)
        _DECODED_CACHE[sig] = entry
        _DECODED_CACHE_SIZES[sig] = size
        _DECODED_CACHE_BYTES += size
        while _DECODED_CACHE and (
                len(_DECODED_CACHE) > _DECODED_CACHE_MAX_SHARDS
                or _DECODED_CACHE_BYTES > _DECODED_CACHE_MAX_BYTES):
            # 按 LRU 淘汰并扣减；单条就超预算时连它自己也会被淘汰（缓存为空）
            old_sig, _old_rows = _DECODED_CACHE.popitem(last=False)
            _DECODED_CACHE_BYTES -= _DECODED_CACHE_SIZES.pop(old_sig, 0)
        if _DECODED_CACHE_BYTES < 0:      # 防御：计数永不为负
            _DECODED_CACHE_BYTES = 0


def _decoded_cache_put(sig, rows) -> None:
    """插入全文解码缓存并维持分片数 + 字节预算（P3-13；调用方不持锁）。"""
    _cache_put(sig, rows, _estimate_rows_bytes(rows))


def _estimate_textonly_bytes(rows, lows) -> int:
    """降级条目（_TextOnlyShard）的估算口径：文本列 + 小写列 + 行开销。

    小写列是纯增量内存（约等于文本列再翻一倍）；换来的收益是每次搜索
    不再对每行分配一个新 lower() 串。降级路径本身省掉了 packed 大头，
    加上小写列后仍远小于整分片全文缓存。
    """
    total = _ROW_OVERHEAD_BYTES * len(rows) + 64      # +64: lows 列表对象本身
    for r, low in zip(rows, lows):
        text = r[6] if len(r) > 6 else None
        if isinstance(text, str) and text:
            total += len(text) * 2 + 64
        if isinstance(low, str) and low:
            total += len(low) * 2 + 64
    return total


def _decoded_cache_put_textonly(sig, rows, lows) -> None:
    """插入降级缓存条目（P1-8；调用方不持锁）。

    若连文本列 + 小写列都超预算，_cache_put 会把它自身淘汰（缓存为空），
    搜索退化为每次全量解码——这与旧版行为一致，是预算硬闸的既定代价。
    """
    _cache_put(sig, _TextOnlyShard(rows, lows),
               _estimate_textonly_bytes(rows, lows))


def _decoded_shard(db: Path, table: str):
    """分片解码缓存：文本行按 (库, 文件签名+版本, 表名) 缓存，搜索零重复解码。

    message_content 可能是 zstd 压缩 BLOB，SQL LIKE 对压缩行完全失明，
    关键词匹配必须在 Python 层解码后做；把逐行解码的成本摊到第一次
    查询，之后同分片的搜索/翻页是纯内存扫描。有界 LRU 防大库吃穿内存。
    行形状: (ts, local_id, server_id, local_type, origin, rsid, text, packed, smap)。
    local_type 保留原始完整值（复合 49 的高 16 位 subtype 不能丢），
    类型判定时再由 _enrich_chat_row / 筛选路径取低 16 位基本类型。

    返回 ("full", rows, None) 或 ("textonly", rows, lows)：
    - full：整分片在字节预算内，rows 即缓存行（packed 在列）；
    - textonly（P1-8）：估算超过预算的分片整片塞不进缓存（旧版会在
      写入后被自身淘汰 → 每次搜索全量重解码），降级为只缓存文本列
      （packed 置 None），并预存一列小写文本供大小写不敏感匹配复用；
      命中行翻页时由 _filtered_messages_response 按页补取 packed。
    """
    try:
        st = db.stat()
        sig = (str(db), st.st_mtime_ns, st.st_size, table,
               _DECODED_CACHE_VERSION)
    except OSError:
        sig = (str(db), 0, 0, table, _DECODED_CACHE_VERSION)
    with _DECODED_CACHE_LOCK:
        hit = _DECODED_CACHE.get(sig)
        if hit is not None:
            _DECODED_CACHE.move_to_end(sig)
            if isinstance(hit, _TextOnlyShard):
                return "textonly", hit.rows, hit.lows
            return "full", hit, None
    rows = []
    ok = True
    try:
        with open_readonly_db(db) as conn:
            smap = _sender_map(conn, strict=True)
            for r in conn.execute(
                    f"SELECT local_id, server_id, local_type, create_time, "
                    f"origin_source, real_sender_id, message_content, "
                    f"packed_info_data FROM [{table}]"):
                ts = r[3] or 0
                rows.append((ts, r[0] or 0, r[1], r[2], r[4], r[5],
                             _decode_content(r[6]), r[7], smap))
            rows.sort(key=lambda x: (x[0], x[1]))
    except sqlite3.Error as e:
        # 瞬时失败（文件锁/杀软占用）不得写入签名缓存：否则在分片变更前
        # 空结果会永久固化（搜索/翻页一直显示无消息）。本次返回空，下次重试。
        ok = False
        rows = []
        _logger.detailed("api", f"[msg] 分片解码失败，本次不入缓存 "
                                f"db={db.name} table={table}: {e}")
    if not ok:
        return "full", [], None
    if _estimate_rows_bytes(rows) <= _DECODED_CACHE_MAX_BYTES:
        _decoded_cache_put(sig, rows)
        return "full", rows, None
    # P1-8 降级：去掉 packed 大头，小写列在解码时只算一次
    low_rows = [(ts, lid, sid, t, origin, rsid, text, None, smap)
                for (ts, lid, sid, t, origin, rsid, text, _pk, smap) in rows]
    lows = [(r[6] or "").lower() for r in low_rows]
    _decoded_cache_put_textonly(sig, low_rows, lows)
    return "textonly", low_rows, lows


def _refetch_packed(db: Path, table: str, local_ids) -> dict:
    """降级缓存路径（P1-8）：按页补取命中行的 packed_info_data。

    只对当页（≤limit 行）做一次按 local_id 的点查，packed 大头依旧不进
    常驻缓存；行取不到（库已变化/被删）或查询失败时该行按无 packed
    处理，与库里本来就没有 packed 的行同形，不影响其余命中行。
    """
    out = {}
    if not local_ids:
        return out
    try:
        with open_readonly_db(db) as conn:
            q = (f"SELECT local_id, packed_info_data FROM [{table}] "
                 f"WHERE local_id IN ({','.join('?' * len(local_ids))})")
            for lid, packed in conn.execute(q, list(local_ids)):
                out[(str(db), lid)] = packed
    except sqlite3.Error as e:
        _logger.detailed("api", f"[msg] packed 补取失败 db={db.name}: {e}")
    return out


def list_accounts(out_root: Path | None = None) -> list:
    """枚举已完成解密（含 message/ 目录）的账号名，Web 与 MCP 同源消费。"""
    root = out_root if out_root is not None else _paths.out_root()
    out = []
    if root.is_dir():
        for d in sorted(root.iterdir()):
            if (d / "message").is_dir():
                out.append(d.name)
    return out


def _self_avatar_aliases(username: str, account: str) -> list:
    """本人 wxid 的候选写法（与 api_chat.avatar 统一走 media.wxid_key_variants）。"""
    if username != account:
        return []
    from siwx import media
    return [cand for cand in media.wxid_key_variants(account) if cand != username]


def avatar_usernames(acc_dir: Path | None, usernames) -> set:
    """批量查 head_image.db，返回确实有头像的 username 集合（SNS 与聊天会话同源）。"""
    if acc_dir is None or not usernames:
        return set()
    db = Path(acc_dir) / "head_image" / "head_image.db"
    if not db.is_file():
        return set()
    wanted = [u for u in usernames if u]
    if not wanted:
        return set()
    acc_name = Path(acc_dir).name
    query_keys = list(dict.fromkeys(
        k
        for u in wanted
        for k in (u, *_self_avatar_aliases(u, acc_name))
    ))
    db_found = set()
    try:
        with open_readonly_db(db) as con:
            for i in range(0, len(query_keys), 400):
                chunk = query_keys[i:i + 400]
                marks = ",".join("?" * len(chunk))
                for (u,) in con.execute(
                        f"SELECT username FROM head_image WHERE username IN ({marks})",
                        chunk):
                    if u:
                        db_found.add(u)
    except sqlite3.Error as e:
        _logger.detailed("api", f"[avatar] head_image.db 批量查询失败 db={db.name}: {e}")
        return set()
    found = {u for u in wanted if u in db_found}
    for u in wanted:
        if u in found:
            continue
        if any(cand in db_found for cand in _self_avatar_aliases(u, acc_name)):
            found.add(u)
    return found


def list_sessions(acc: Path, account: str = "") -> list:
    """会话列表（Web 与 MCP 同源）：带 _is_ghost_session 过滤、Name2Id 降级与缓存。"""
    acc = Path(acc)
    account = account or acc.name
    sdb = acc / "session" / "session.db"
    contact_db = acc / "contact" / "contact.db"
    head_db = acc / "head_image" / "head_image.db"
    cache_key = str(acc)
    # 降级扫描 message/ 分片时结果依赖分片目录内容；头像存在标记依赖 head_image.db。
    cache_sig = (_file_signature(sdb), _file_signature(contact_db),
                 _file_signature(head_db), _dir_signature(acc / "message"))
    with _CACHE_LOCK:
        hit = _SESSION_CACHE.get(cache_key)
        if hit is not None and hit[0] == cache_sig:
            return hit[1]

    items: dict = {}
    if sdb.is_file():
        try:
            with open_readonly_db(sdb) as conn:
                try:
                    for un, summary, ts in conn.execute(
                            "SELECT username, summary, sort_timestamp FROM SessionTable"):
                        un = (un or "").strip()
                        summary = (summary or "").strip()
                        ts = ts or 0
                        if un and not _is_ghost_session(un, summary, ts):
                            items[un] = {"username": un, "summary": summary,
                                         "last_time": ts}
                except sqlite3.Error as e:
                    _logger.warn("api", f"[sessions] SessionTable 读取失败，降级 Name2Id "
                                        f"account={account}: {e}")
                    try:
                        for (un,) in conn.execute("SELECT user_name FROM Name2Id"):
                            if un and un not in items:
                                items[un] = {"username": un, "summary": "", "last_time": 0}
                    except sqlite3.Error as e2:
                        _logger.warn("api", f"[sessions] Name2Id 降级也失败 account={account}: {e2}")
        except sqlite3.Error as e:
            _logger.warn("api", f"[sessions] session.db 打开失败 account={account}: {e}")

    if not items:
        _logger.warn("api", f"[sessions] session.db 无会话，降级扫描 message 分片 "
                            f"account={account}")
        msg_dir = acc / "message"
        if msg_dir.is_dir():
            for db in sorted(msg_dir.glob("*.db")):
                try:
                    with open_readonly_db(db) as conn:
                        for (un,) in conn.execute("SELECT user_name FROM Name2Id"):
                            if un and un not in items:
                                items[un] = {"username": un, "summary": "", "last_time": 0}
                except sqlite3.Error as e:
                    _logger.warn("api", f"[sessions] 分片 Name2Id 读取失败 account={account} "
                                        f"db={db.name}: {e}")

    try:
        names = _contact_names_for(acc, items.keys())
    except Exception as e:
        _logger.info("api", f"[sessions] _contact_names_for 失败: {e}")
        names = {}
    try:
        meta = _contact_classify_meta(acc)
    except Exception as e:
        _logger.info("api", f"[sessions] _contact_classify_meta 失败: {e}")
        meta = {}
    try:
        _my_base, self_ids = self_ids_for(acc, account)
    except Exception as e:
        _logger.info("api", f"[sessions] self_ids_for 失败: {e}")
        self_ids = frozenset()
    with_avatar = avatar_usernames(acc, list(items.keys()))

    out = []
    for it in items.values():
        un = (it.get("username") or "").strip()
        if not un:
            continue
        lt, vf, al, in_biz = meta.get(un, (None, 0, "", False))
        category = classify_username(
            un, local_type=lt, verify_flag=vf, alias=al,
            in_biz=in_biz, is_self=(un in self_ids),
        )
        display = (names.get(un) or "").strip()
        if not display:
            display = fallback_display(category) or un
        elif display == un and category != "friend":
            display = fallback_display(category) or display
        if not display:
            continue
        is_official = category == "official"
        is_group = category == "group"
        out.append({
            "username": un, "display": display,
            "is_group": is_group,
            "is_official": is_official,
            "is_contact": category == "friend",
            "kind": "official" if is_official else ("group" if is_group else "chat"),
            "category": category,
            "category_label": classify_label(category),
            "preview": (it.get("summary") or "")[:60],
            "last_time": it.get("last_time", 0),
            "has_avatar": un in with_avatar,
        })
    out.sort(key=lambda x: x["last_time"], reverse=True)
    with _CACHE_LOCK:
        _SESSION_CACHE[cache_key] = (cache_sig, out)
    return out


