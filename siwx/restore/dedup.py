"""server_id 去重与 0/NULL server_id 稳定指纹统计。"""
import hashlib
import sqlite3
from pathlib import Path

from siwx.restore.common import MSG_COLUMNS
from siwx.restore.staging import _target_shards


def _dedup_sid(row, sid_i):
    """消息行 server_id 去重键（与 siwx/backup.py 同一口径）：
    仅 server_id>0 参与去重；0/NULL（系统类/未同步消息）返回 None，
    调用方必须放行——0 值在库中大量并存，按裸值去重会把同会话
    除首条外的 0 值消息全部静默塌缩。"""
    sid = row[sid_i]
    return sid if sid is not None and sid > 0 else None


def _server_ids(conn, table) -> set:
    """表内 server_id>0 的集合。0/NULL 不入集合：它们不参与去重
    （见 _dedup_sid），入集合只会让对账把多条 0 值行算成一条。"""
    try:
        return {r[0] for r in conn.execute(
            f"SELECT server_id FROM [{table}] WHERE server_id>0")}
    except sqlite3.Error:
        return set()


def _table_sid_stats(conn, table) -> tuple:
    """(server_id>0 集合, 总行数, server_id 0/NULL 行数)——对账口径：
    0/NULL 行不去重、永远算待插入，>0 行按集合差去重。"""
    sids, rows, zero = set(), 0, 0
    try:
        for (s,) in conn.execute(f"SELECT server_id FROM [{table}]"):
            rows += 1
            if s is not None and s > 0:
                sids.add(s)
            else:
                zero += 1
    except sqlite3.Error:
        pass  # 表读不动按 0 行计，对账不受阻
    return sids, rows, zero


# ── 0/NULL server_id 的稳定去重指纹 ─────────────────────────────
# 只按 server_id 去重时，server_id=0/NULL 的系统类/未同步消息无法区分
# 「重跑」与「包内多条 0 值行」：裸值去重会塌缩同会话多条消息，不去重则
# 每次重跑都重复插入。指纹取 (create_time, local_type, sender username,
# 内容摘要)——这些字段在备份包与目标库之间稳定一致（local_id 已重编号、
# real_sender_id 按分片独立编号，均不可用）。
_FP_CONTENT_COLS = ("message_content", "compress_content", "packed_info_data")
_FP_COL_IDX = {name: MSG_COLUMNS.index(name) for name in
               ("create_time", "local_type", "real_sender_id",
                "message_content", "compress_content", "packed_info_data")}
_SENDER_IDX = MSG_COLUMNS.index("real_sender_id")


def _content_digest(v) -> str:
    if isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
    elif v is None:
        b = b""
    else:
        b = str(v).encode("utf-8", "surrogatepass")
    return hashlib.sha256(b).hexdigest()


def _row_fp_values(create_time, local_type, sender_user,
                   content, compress, packed) -> tuple:
    h = hashlib.sha256()
    for v in (content, compress, packed):
        h.update(hashlib.sha256(_content_digest(v).encode()).digest())
    sender = "" if sender_user is None else str(sender_user)
    return (create_time, local_type, sender, h.hexdigest())


def _row_fingerprint(row, sender_user) -> tuple:
    return _row_fp_values(
        row[_FP_COL_IDX["create_time"]],
        row[_FP_COL_IDX["local_type"]],
        sender_user,
        row[_FP_COL_IDX["message_content"]],
        row[_FP_COL_IDX["compress_content"]],
        row[_FP_COL_IDX["packed_info_data"]],
    )


def _zero_fps_from_conn(conn, tbl: str, rid_user: dict = None) -> set:
    """目标库某表 server_id<=0/NULL 行的去重指纹集合。"""
    try:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info([{tbl}])")}
    except sqlite3.Error:
        return set()
    if not cols or "server_id" not in cols:
        return set()    # 表不存在或缺列：无指纹可算
    if rid_user is None:
        try:
            rid_user = {rid: u for rid, u in conn.execute(
                "SELECT rowid, user_name FROM Name2Id").fetchall()}
        except sqlite3.Error:
            rid_user = {}
    needed = ("local_type", "real_sender_id", "create_time",
              "message_content", "compress_content", "packed_info_data")
    sel = ["server_id"] + [col if col in cols else f"NULL AS {col}"
                           for col in needed]
    fps = set()
    try:
        cur = conn.execute(
            f"SELECT {', '.join(sel)} FROM [{tbl}] "
            "WHERE server_id IS NULL OR server_id <= 0")
        for row in cur:
            sid = row[0]
            if sid is not None and sid > 0:
                continue
            lt, rsid, ct, msg, comp, packed = row[1:7]
            fps.add(_row_fp_values(ct, lt, rid_user.get(rsid),
                                   msg, comp, packed))
    except sqlite3.Error:
        return fps   # 读到一半失败：返回已算部分的保守子集
    return fps


def _shard_sender_map(conn) -> dict:
    try:
        return {rid: u for rid, u in conn.execute(
            "SELECT rowid, user_name FROM Name2Id").fetchall()}
    except sqlite3.Error:
        return {}    # 分片缺 Name2Id：该分片发送者一律按未映射处理


def _pack_table_stats(conn, tbl: str, senders: dict) -> tuple:
    """包分片某表的 (server_id>0 集合, 0/NULL 指纹集合, 总行数)。"""
    sids, fps, rows = set(), set(), 0
    sid_idx = MSG_COLUMNS.index("server_id")
    for row in conn.execute(
            f"SELECT {', '.join(MSG_COLUMNS)} FROM [{tbl}]"):
        rows += 1
        s = _dedup_sid(row, sid_idx)
        if s is not None:
            sids.add(s)
        else:
            fps.add(_row_fingerprint(row, senders.get(row[_SENDER_IDX])))
    return sids, fps, rows


def _target_dedup_state(acc_dir: Path) -> tuple:
    """目标库各 Msg_% 表的去重状态：({表名: server_id>0 集合},
    {表名: 0/NULL 行指纹集合})。"""
    target_sids, target_fps = {}, {}
    for sp in _target_shards(acc_dir):
        try:
            c = sqlite3.connect(str(sp))
        except sqlite3.Error:
            continue
        try:
            rid_user = _shard_sender_map(c)
            for (tbl,) in c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name LIKE 'Msg_%'"):
                target_sids.setdefault(tbl, set()).update(
                    _server_ids(c, tbl))
                target_fps.setdefault(tbl, set()).update(
                    _zero_fps_from_conn(c, tbl, rid_user))
        finally:
            c.close()
    return target_sids, target_fps


def _target_server_ids(acc_dir: Path) -> dict:
    """目标库各 Msg_% 表已有的 server_id：{表名: set(server_id)}，供去重。"""
    return _target_dedup_state(acc_dir)[0]
