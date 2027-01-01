"""阶段 2/3（缓存库）：analyze（只读 diff）与 apply（写入 output/<wxid>/）。"""
import json
import os
import shutil
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path

from siwx import logger as _slog
from siwx import paths as _paths
from siwx import validate as _validate
from siwx.restore.common import (
    MSG_COLUMNS,
    RESTORE_SHARD,
    RestoreError,
    _clone_ddl,
    _conn,
    _ensure_backup,
    _out_root,
    _unique_dir,
    _validated_account,
)
from siwx.restore.dedup import (
    _dedup_sid,
    _pack_table_stats,
    _row_fingerprint,
    _server_ids,
    _shard_sender_map,
    _target_dedup_state,
    _zero_fps_from_conn,
)
from siwx.restore.staging import (
    _display_names,
    _pack_msg_shards,
    _reverse_usernames,
    _target_shards,
)


# ── 阶段 2：analyze（只读 diff 报告）──────────────────────────


def analyze(stage: dict, out_root: Path = None) -> dict:
    """只读对比：包 vs 目标缓存库。不写任何文件。"""
    payload = stage["dir"] / "payload"
    manifest = stage["manifest"]
    # manifest 的 account 制包者可控：与 apply 同源校验，防 ../.. 越界读/写
    account = _validated_account(manifest.get("account") or "")
    root = _out_root(out_root).resolve()
    acc_dir = (root / account).resolve()
    try:
        acc_dir.relative_to(root)    # 兜底：单段分量已挡，防 resolve 差异
    except ValueError:
        raise RestoreError(
            f"包 manifest 的 account 落点越界: {account[:3]}***")
    fresh = not acc_dir.is_dir()

    pack_shards = _pack_msg_shards(payload, manifest)
    if not pack_shards:
        raise RestoreError("包里没有可恢复的消息库（manifest.files 缺 message/*.db）")
    rev = _reverse_usernames(payload, manifest, pack_shards)
    names = _display_names(payload, acc_dir)
    target_shards = [] if fresh else _target_shards(acc_dir)

    # 目标侧各表的 server_id 全集 + 0/NULL 指纹（含恢复分片自身 → 幂等）
    tgt_sids, tgt_fps = {}, {}
    for sp in target_shards:
        try:
            c = sqlite3.connect(str(sp))
        except sqlite3.Error:
            continue
        try:
            rid_user = _shard_sender_map(c)
            for (tbl,) in c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name LIKE 'Msg_%'"):
                tgt_sids.setdefault(tbl, set()).update(_server_ids(c, tbl))
                tgt_fps.setdefault(tbl, set()).update(
                    _zero_fps_from_conn(c, tbl, rid_user))
        finally:
            c.close()

    chats, total_pack, total_dup, total_new = [], 0, 0, 0
    # tbl → {"sids": >0 并集, "fps": 0/NULL 指纹并集, "rows": 总行数}
    # （同表跨包内分片聚合；0/NULL 行按稳定指纹去重，重跑不重复计数）
    pack_tables = {}
    for sp in pack_shards:
        c = sqlite3.connect(str(sp))
        try:
            senders = _shard_sender_map(c)
            tables = [r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'Msg_%'")]
            for tbl in tables:
                st = pack_tables.setdefault(
                    tbl, {"sids": set(), "fps": set(), "rows": 0})
                sids, fps, rows = _pack_table_stats(c, tbl, senders)
                st["sids"] |= sids
                st["fps"] |= fps
                st["rows"] += rows
        finally:
            c.close()

    for tbl, st in pack_tables.items():
        existing = tgt_sids.get(tbl, set())
        existing_fps = tgt_fps.get(tbl, set())
        insert = (len(st["sids"] - existing)
                  + len(st["fps"] - existing_fps))
        dup = st["rows"] - insert       # 含包内 >0 重复 sid / 重复 0 值指纹
        username = rev.get(tbl, "")
        chats.append({
            "table": tbl[:10] + "…",
            "username": username,
            "display": names.get(username, username or tbl[:12] + "…"),
            "pack_rows": st["rows"],
            "existing": len(existing),
            "dup": dup,
            "to_insert": insert,
        })
        total_pack += st["rows"]
        total_dup += dup
        total_new += insert
    chats.sort(key=lambda e: (-e["to_insert"], e["display"]))

    # session / contact 增量
    sessions_new = contacts_new = 0
    if not fresh:
        ps = payload / "session" / "session.db"
        ts = acc_dir / "session" / "session.db"
        if ps.is_file() and ts.is_file():
            try:
                c1, c2 = sqlite3.connect(str(ps)), sqlite3.connect(str(ts))
                have = {r[0] for r in c2.execute(
                    "SELECT username FROM SessionTable")}
                sessions_new = sum(
                    1 for (u,) in c1.execute(
                        "SELECT username FROM SessionTable") if u not in have)
                c1.close()
                c2.close()
            except sqlite3.Error:
                pass  # 增量计数失败只归零展示，不阻断合并本身
        pc = payload / "contact" / "contact.db"
        tc = acc_dir / "contact" / "contact.db"
        if pc.is_file() and tc.is_file():
            try:
                c1, c2 = sqlite3.connect(str(pc)), sqlite3.connect(str(tc))
                have = {r[0] for r in c2.execute(
                    "SELECT username FROM contact")}
                contacts_new = sum(
                    1 for (u,) in c1.execute(
                        "SELECT username FROM contact") if u and u not in have)
                c1.close()
                c2.close()
            except sqlite3.Error:
                pass  # 增量计数失败只归零展示，不阻断合并本身

    return {
        "stage_id": stage["id"],
        "account": account,
        "fresh": fresh,
        "pack_mode": manifest.get("mode"),
        "pack_created": manifest.get("created_at"),
        "chats": chats[:200],
        "chats_count": len(chats),
        "total_pack": total_pack,
        "total_dup": total_dup,
        "total_insert": total_new,
        "sessions_new": sessions_new,
        "contacts_new": contacts_new,
    }


# ── 阶段 3：apply（写目标缓存库）─────────────────────────────


def _merge_session(payload: Path, acc_dir: Path, backup_dir: Path,
                   rev: dict, log) -> dict:
    from siwx import restore as _restore

    ps = payload / "session" / "session.db"
    ts = acc_dir / "session" / "session.db"
    if not ps.is_file() or not ts.is_file():
        return {"merged": 0}
    backup_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ts, backup_dir / ts.name)
    src = sqlite3.connect(str(ps))
    dst = _conn(ts)
    n = 0
    try:
        cur = src.execute("SELECT * FROM SessionTable")
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        colspec = ", ".join(f"[{c}]" for c in cols)
        qmarks = ", ".join("?" * len(cols))
        lts = cols.index("last_timestamp") if "last_timestamp" in cols else None
        dst.execute("BEGIN IMMEDIATE")
        for row in rows:
            u = row[cols.index("username")] if "username" in cols else None
            if not u:
                continue
            # 只在包内行更新（last_timestamp 更大）或目标无行时覆盖——
            # 无脑 REPLACE 会把缓存里较新的会话摘要回退成包里的旧状态
            if lts is not None:
                old = dst.execute(
                    "SELECT last_timestamp FROM SessionTable WHERE username=?",
                    (u,)).fetchone()
                if old and (row[lts] or 0) <= (old[0] or 0):
                    continue
            dst.execute("DELETE FROM SessionTable WHERE username=?", (u,))
            dst.execute(
                f"INSERT INTO SessionTable ({colspec}) VALUES ({qmarks})", row)
            try:
                dst.execute("INSERT OR IGNORE INTO Name2Id(user_name) VALUES(?)",
                            (u,))
            except sqlite3.Error:
                pass  # 映射写入失败不断行：该会话行照常插入
            n += 1
        dst.execute("COMMIT")
    except Exception:
        try:
            dst.execute("ROLLBACK")
        except sqlite3.Error:
            pass  # 回滚失败不再添乱：原异常照常上抛
        raise
    finally:
        src.close()
        clean = _restore._finish(dst)
    if clean:
        _restore.cleanup_sidecars(ts)
    return {"merged": n}


def _merge_contact(payload: Path, acc_dir: Path, backup_dir: Path,
                   log) -> dict:
    from siwx import restore as _restore

    pc = payload / "contact" / "contact.db"
    tc = acc_dir / "contact" / "contact.db"
    if not pc.is_file() or not tc.is_file():
        return {"added": 0, "rooms": 0}
    backup_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(tc, backup_dir / tc.name)
    src = sqlite3.connect(str(pc))
    dst = _conn(tc)
    added = rooms = 0
    try:
        dst.execute("BEGIN IMMEDIATE")
        have = {r[0] for r in dst.execute("SELECT username FROM contact")}
        # username → 目标 id 映射（新联系人插入后捕获自增 id）
        idmap = {}
        cur = src.execute("SELECT * FROM contact")
        cols = [d[0] for d in cur.description]
        for row in cur.fetchall():
            u = row[cols.index("username")]
            if not u:
                continue
            hit = dst.execute(
                "SELECT id FROM contact WHERE username=?", (u,)).fetchone()
            if hit:
                idmap[u] = hit[0]
                continue
            colspec = ", ".join(f"[{c}]" for c in cols if c != "id")
            qmarks = ", ".join("?" * (len(cols) - 1))
            vals = [v for c, v in zip(cols, row) if c != "id"]
            c2 = dst.execute(
                f"INSERT INTO contact ({colspec}) VALUES ({qmarks})", vals)
            idmap[u] = c2.lastrowid
            added += 1
        # chat_room / chatroom_member 按 username 重建映射
        try:
            room_cur = src.execute("SELECT * FROM chat_room")
            rcols = [d[0] for d in room_cur.description]
            for row in room_cur.fetchall():
                u = row[rcols.index("username")]
                if not u:
                    continue
                hit = dst.execute(
                    "SELECT id FROM chat_room WHERE username=?", (u,)).fetchone()
                if hit:
                    room_id = hit[0]
                else:
                    colspec = ", ".join(f"[{c}]" for c in rcols if c != "id")
                    qmarks = ", ".join("?" * (len(rcols) - 1))
                    vals = [v for c, v in zip(rcols, row) if c != "id"]
                    c3 = dst.execute(
                        f"INSERT INTO chat_room ({colspec}) VALUES ({qmarks})",
                        vals)
                    room_id = c3.lastrowid
                rooms += 1
                # 成员：包内 member_id → 包内 username → 目标 id
                src_room = src.execute(
                    "SELECT id FROM chat_room WHERE username=?", (u,)).fetchone()
                if not src_room:
                    continue
                for (mid,) in src.execute(
                        "SELECT member_id FROM chatroom_member WHERE room_id=?",
                        (src_room[0],)):
                    mu = src.execute(
                        "SELECT username FROM contact WHERE id=?", (mid,)).fetchone()
                    if mu and mu[0] in idmap:
                        dst.execute(
                            "INSERT OR IGNORE INTO chatroom_member"
                            "(room_id, member_id) VALUES(?, ?)",
                            (room_id, idmap[mu[0]]))
        except sqlite3.Error as e:
            _slog.detailed("restore", f"chat_room 合并跳过: {e}")
        dst.execute("COMMIT")
    except Exception:
        try:
            dst.execute("ROLLBACK")
        except sqlite3.Error:
            pass  # 回滚失败不再添乱：原异常照常上抛
        raise
    finally:
        src.close()
        clean = _restore._finish(dst)
    if clean:
        _restore.cleanup_sidecars(tc)
    return {"added": added, "rooms": rooms}


def _install_fresh(acc_dir: Path, payload: Path, manifest: dict, log) -> dict:
    """全新安装：目标账号目录不存在，包内文件直接落盘，无需合并。

    采用「同卷临时目录 → .install_complete 标记 → 原子重命名」：任何中途
    失败都不会在 output 下留下半截账号目录（否则下次重试看到目录存在会误
    走合并分支）。-wal/-shm 边车文件跳过。"""
    root = acc_dir.parent
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / f".{acc_dir.name}.install_tmp_{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True, exist_ok=False)
    n = 0
    try:
        for ent in manifest.get("files", []):
            rel = ent["rel"]
            src = payload / Path(*rel.split("/"))
            if not src.is_file() or rel.endswith(("-wal", "-shm")):
                continue
            dst = tmp / Path(*rel.split("/"))
            # 包内 rel 同样制包者可控：逐项断言落点在临时账号目录内
            if not _validate.within(dst, tmp):
                raise RestoreError(f"包内文件落点越界: {rel}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            n += 1
        (tmp / ".install_complete").write_text(json.dumps({
            "files": n,
            "time": datetime.now().isoformat(timespec="seconds"),
        }, ensure_ascii=False), encoding="utf-8")
        try:
            os.rename(tmp, acc_dir)
        except OSError as e:
            raise RestoreError(
                f"安装目录落位失败（目标可能已存在）: {type(e).__name__}") from e
        tmp = None
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
    log(f"[restore] √ 全新安装：{n} 个文件 → {acc_dir.name[:3]}***")
    return {"mode": "install", "files": n, "inserted": 0, "dup": 0,
            "sessions": 0, "contacts": 0, "chats": {}}


def _clone_restore_base(pack_shard: Path, rd) -> None:
    """恢复分片自身的 DDL 基底：Name2Id（克隆首个包分片）。"""
    sc0 = sqlite3.connect(str(pack_shard))
    try:
        _clone_ddl(sc0, "Name2Id", rd)
    except (ValueError, sqlite3.OperationalError):
        pass  # 基底已存在/不可克隆时跳过，后续写入有 OR IGNORE 兜底
    finally:
        sc0.close()


def _calibrate_sequence(rd, tbl: str) -> None:
    """恢复分片 AUTOINCREMENT 校准：sqlite_sequence.seq 对齐到 MAX(local_id)。"""
    mx = rd.execute(
        f"SELECT MAX(local_id) FROM [{tbl}]").fetchone()[0] or 0
    cur = rd.execute(
        "UPDATE sqlite_sequence SET seq=? WHERE name=?", (mx, tbl))
    if cur.rowcount == 0:
        rd.execute(
            "INSERT INTO sqlite_sequence(name, seq) VALUES(?, ?)", (tbl, mx))


class _MergeState:
    """合并消息时的跨分片共享状态。

    target_sids / target_fps：去重集合（>0 按 server_id，0/NULL 按稳定
    指纹），写入恢复分片时同步追加；sender_map：username → 恢复分片
    Name2Id.rowid（real_sender_id 按它重映射，分片内 rowid 不通用）；
    tbl_created：本次已建过的表；inserted / dup / per_chat：计数。"""

    def __init__(self, rd, rev, target_sids, target_fps=None):
        self.rd = rd
        self.rev = rev
        self.target_sids = target_sids
        self.target_fps = target_fps if target_fps is not None else {}
        self.sender_map = {u: rid for rid, u in rd.execute(
            "SELECT rowid, user_name FROM Name2Id").fetchall()}
        self.insert_cols = [c for c in MSG_COLUMNS if c != "local_id"]
        self.colspec = ", ".join(self.insert_cols)
        self.qmarks = ", ".join("?" * len(self.insert_cols))
        self.src_si = MSG_COLUMNS.index("real_sender_id")
        self.dst_si = self.insert_cols.index("real_sender_id")
        self.sid_i = MSG_COLUMNS.index("server_id")
        self.tbl_created = set()
        self.inserted = 0
        self.dup = 0
        self.per_chat = {}
        self.sender_unmapped = 0

    def write_row(self, sc, tbl: str, username: str, shard_senders: dict,
                  have: set, row) -> bool:
        """去重后把一行写入恢复分片。返回 False 表示源表缺 DDL，整表跳过。

        have 是该表 server_id>0 的去重集合（target_sids[tbl]）。"""
        s = _dedup_sid(row, self.sid_i)
        u = (shard_senders or {}).get(row[self.src_si])
        if not u:
            u = None    # 查不到 username：不沿用源 rowid，显式落 0
        if s is not None and s in have:
            self.dup += 1
            return True
        fps = None
        if s is None:
            fp = _row_fingerprint(row, u)
            fps = self.target_fps.setdefault(tbl, set())
            if fp in fps:
                self.dup += 1
                return True
        if tbl not in self.tbl_created:
            # 惰性建表：全部重复（同机重放）时不留空表壳
            try:
                _clone_ddl(sc, tbl, self.rd)
            except sqlite3.OperationalError:
                pass        # 恢复分片里已存在（幂等二跑）
            except ValueError:
                return False    # 源缺 DDL
            self.tbl_created.add(tbl)
        if s is not None:
            have.add(s)
        elif fps is not None:
            # 0/NULL 行按稳定指纹去重后落库（同包/重跑不重复插入）
            fps.add(_row_fingerprint(row, u))
        vals = [v for k, v in zip(MSG_COLUMNS, row) if k != "local_id"]
        if u is not None:
            if u not in self.sender_map:
                cur = self.rd.execute(
                    "INSERT INTO Name2Id(user_name, is_session) "
                    "VALUES(?, 0)", (u,))
                self.sender_map[u] = cur.lastrowid
            vals[self.dst_si] = self.sender_map[u]
        else:
            vals[self.dst_si] = 0   # 无法映射发送者：显式 0，避免张冠李戴
            self.sender_unmapped += 1
        self.rd.execute(
            f"INSERT INTO [{tbl}] ({self.colspec}) VALUES ({self.qmarks})", vals)
        self.inserted += 1
        ent = self.per_chat.setdefault(username or tbl[:12],
                                       {"inserted": 0, "dup": 0})
        ent["inserted"] += 1
        return True


def _merge_pack_shard(st: _MergeState, sc) -> None:
    """把一个包分片的全部 Msg_% 表合入恢复分片（调用方已开启事务）。"""
    tables = [r[0] for r in sc.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name LIKE 'Msg_%'")]
    shard_senders = _shard_sender_map(sc)
    for tbl in tables:
        username = st.rev.get(tbl, "")
        have = st.target_sids.setdefault(tbl, set())
        skip_tbl = False
        for row in sc.execute(
                f"SELECT {', '.join(MSG_COLUMNS)} FROM [{tbl}]"):
            if not st.write_row(sc, tbl, username, shard_senders, have, row):
                skip_tbl = True
                break
        if not skip_tbl and tbl in st.tbl_created:
            _calibrate_sequence(st.rd, tbl)


def _merge_messages(acc_dir: Path, rshard: Path, backup_dir: Path,
                    pack_shards: list, rev: dict) -> tuple:
    """包内各消息分片 → 专用恢复分片，单事务写入。

    恢复分片被追加前先冷备。返回 (inserted, dup, per_chat)；没有包分片
    时什么都不做。"""
    from siwx import restore as _restore

    if not pack_shards:
        return 0, 0, {}
    if rshard.is_file():
        _ensure_backup(backup_dir, rshard)   # 恢复分片也冷备（追加合并前）
    rd = _conn(rshard)
    clean = False
    try:
        _clone_restore_base(pack_shards[0], rd)
        target_sids, target_fps = _target_dedup_state(acc_dir)
        st = _MergeState(rd, rev, target_sids, target_fps)
        rd.execute("BEGIN IMMEDIATE")
        try:
            for sp in pack_shards:
                sc = sqlite3.connect(str(sp))
                try:
                    _merge_pack_shard(st, sc)
                finally:
                    sc.close()
            rd.execute("COMMIT")
        except Exception:
            rd.execute("ROLLBACK")
            raise
    finally:
        clean = _restore._finish(rd)
    if clean:
        _restore.cleanup_sidecars(rshard)
    return st.inserted, st.dup, st.per_chat


def apply(stage: dict, out_root: Path = None, log=print,
          progress=None) -> dict:
    """把暂存的包合入目标缓存库。

    - 包不合法（缺 account / 落点越界）→ RestoreError；
    - 全新安装：目标账号目录不存在，直接落盘（_install_fresh）；
    - 合并：消息 → 专用恢复分片（_merge_messages）；session/contact 按
      username 合并（_merge_session / _merge_contact）。被改写文件先冷备。"""
    prog = progress or (lambda pct, msg: None)
    payload = stage["dir"] / "payload"
    manifest = stage["manifest"]
    account = manifest.get("account") or ""
    if not account:
        raise RestoreError("包 manifest 缺少 account（旧版包？重新备份一次）")
    account = _validated_account(account)
    root = _out_root(out_root).resolve()
    acc_dir = (root / account).resolve()
    try:
        acc_dir.relative_to(root)    # 兜底：单段分量已挡，防 resolve 差异
    except ValueError:
        raise RestoreError(
            f"包 manifest 的 account 落点越界: {account[:3]}***")

    # ── 全新安装：目标账号目录不存在 → 直接落盘，无需合并 ──
    if not acc_dir.is_dir():
        return _install_fresh(acc_dir, payload, manifest, log)

    pack_shards = _pack_msg_shards(payload, manifest)
    rev = _reverse_usernames(payload, manifest, pack_shards)

    backup_dir = _unique_dir(_paths.data_dir() / "restore_backup",
                             time.strftime("%Y%m%d_%H%M%S"))
    msg_dir = acc_dir / "message"
    msg_dir.mkdir(parents=True, exist_ok=True)
    rshard = msg_dir / RESTORE_SHARD

    prog(5, "合并消息 → 恢复分片…")
    inserted, dup, per_chat = _merge_messages(
        acc_dir, rshard, backup_dir, pack_shards, rev)

    prog(70, "合并 session / contact…")
    sess = _merge_session(payload, acc_dir, backup_dir / "session", rev, log)
    cont = _merge_contact(payload, acc_dir, backup_dir / "contact", log)
    log(f"[restore] √ 完成：消息 +{inserted}（重复 {dup}），"
        f"session {sess['merged']}，contact +{cont['added']}")
    return {"mode": "merge", "inserted": inserted, "dup": dup,
            "sessions": sess["merged"], "contacts": cont["added"],
            "chats": per_chat, "shard": str(rshard),
            "backup_dir": str(backup_dir)}
