"""微信源库（SQLCipher 加密态）两阶段安全重写管线与辅助函数。"""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path

from siwx import paths as _paths
from siwx.restore.common import (
    INSERT_COLS,
    MSG_COLUMNS,
    RestoreError,
    _conn,
    _table_exists,
    _unique_dir,
)
from siwx.restore.dedup import (
    _SENDER_IDX,
    _dedup_sid,
    _row_fingerprint,
    _server_ids,
    _shard_sender_map,
    _zero_fps_from_conn,
)


# ══ 恢复到微信源库（diag_merge_to_wechat 实战验证管线的正式化）══
#
# 安全模型升级：目标是微信自己的数据库（SQLCipher 加密态）。
#   - 门禁：微信进程必须完全退出（api 层负责 needKill 两段式确认）；
#   - 每个被改写的分片文件先冷备 wechat_backup/<stamp>/；
#   - 写路径 = 副本解密 → 单事务合并 → integrity_check → 保 salt 重加密
#     → 解密回读哈希比对 → 同卷原子替换；
#   - 消息行 INSERT 不带 local_id（AUTOINCREMENT 重编号），去重靠 server_id，
#     排序靠 sort_seq；real_sender_id 经 Name2Id 按 username 重映射；
#   - 会话表被删（微信删会话会 DROP 表）时在活跃分片重建表 + 恢复
#     SessionTable 行 + 清 SessionDeleteTable（实验性，diag_restore_probe
#     副本级验证过，真库验收待用户小号）。
#   - FTS 索引不写（微信私有分词器）：恢复的消息在微信内搜索搜不到，
#     属预期；resource/媒体不动。


def _wechat_msg_shards(db_dir: Path) -> list:
    from siwx import restore as _restore

    return [e for e in _restore.collect_db_files(db_dir)
            if re.fullmatch(r"message/message_\d+\.db",
                            e.rel.replace("\\", "/"))]


def _decrypt_to(entry, key: bytes, dest: Path) -> Path:
    from siwx import restore as _restore

    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.is_file():
        _restore.decrypt_database(entry.path, dest, key)
    return dest


def _apply_ddl_statements(conn, ddl_sqls) -> None:
    """按包内 DDL（[type, name, sql]）在目标库重建表与索引。"""
    for typ, name, sql in ddl_sqls:
        if typ == "index":
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (name,)).fetchone()
            if exists:
                continue    # 索引已存在（幂等）
        conn.execute(sql)


def _merge_rows_into_plain(plain: Path, tbl: str, rows, pack_senders,
                           rev_tbl_user: str, stats: dict, ddl_sqls=None):
    """在明文微信库副本上合并行（自带事务）。

    rows 的每一项可以是行本身（用 pack_senders 单表映射，向后兼容）或
    ``(row, shard_senders)``——后者把每行绑定到其源分片的 Name2Id 映射，
    修复跨分片 rowid 不通用导致的发送者错配。

    ddl_sqls: 包内该表的建表/建索引语句；目标分片缺表时用于重建。"""
    from siwx import restore as _restore

    c = _conn(plain)
    clean = False
    try:
        c.execute("BEGIN IMMEDIATE")
        if not _table_exists(c, tbl):
            if not ddl_sqls:
                raise RestoreError(f"目标分片缺少表 {tbl} 且包内没有可重建的 DDL")
            _apply_ddl_statements(c, ddl_sqls)
            created = stats.setdefault("created", [])
            if tbl not in created:
                created.append(tbl)
        have = _server_ids(c, tbl)
        n2i = {u: rid for rid, u in c.execute(
            "SELECT rowid, user_name FROM Name2Id").fetchall()}
        rid_user = {rid: u for u, rid in n2i.items()}
        have_fps = _zero_fps_from_conn(c, tbl, rid_user)
        dst_si = INSERT_COLS.index("real_sender_id")
        sid_i = MSG_COLUMNS.index("server_id")
        for item in rows:
            if (isinstance(item, tuple) and len(item) == 2
                    and isinstance(item[1], dict)):
                row, senders = item
            else:
                row, senders = item, pack_senders
            sid = _dedup_sid(row, sid_i)
            u = (senders or {}).get(row[_SENDER_IDX])
            if not u:
                u = None    # 查不到 username：禁止沿用源 rowid
            if sid is not None and sid in have:
                stats["dup"] = stats.get("dup", 0) + 1
                continue
            if sid is not None:
                have.add(sid)
            else:
                fp = _row_fingerprint(row, u)
                if fp in have_fps:
                    stats["dup"] = stats.get("dup", 0) + 1
                    continue
                have_fps.add(fp)
            vals = [v for k, v in zip(MSG_COLUMNS, row) if k != "local_id"]
            if u is not None:
                if u not in n2i:
                    cur = c.execute(
                        "INSERT INTO Name2Id(user_name, is_session) "
                        "VALUES(?, ?)", (u, 0))
                    n2i[u] = cur.lastrowid
                vals[dst_si] = n2i[u]
            else:
                vals[dst_si] = 0    # 显式 0：显式落 0，不沿用源 rowid
                stats["sender_unmapped"] = stats.get("sender_unmapped", 0) + 1
            c.execute(
                f"INSERT INTO [{tbl}] ({', '.join(INSERT_COLS)}) "
                f"VALUES ({', '.join('?' * len(INSERT_COLS))})", vals)
            stats["inserted"] = stats.get("inserted", 0) + 1
            per = stats.setdefault("chats", {}).setdefault(
                rev_tbl_user or tbl[:12], {"inserted": 0, "dup": 0})
            per["inserted"] += 1
        mx = c.execute(f"SELECT MAX(local_id) FROM [{tbl}]").fetchone()[0] or 0
        cur = c.execute("UPDATE sqlite_sequence SET seq=? WHERE name=?",
                        (mx, tbl))
        if cur.rowcount == 0:
            c.execute("INSERT INTO sqlite_sequence(name, seq) VALUES(?, ?)",
                      (tbl, mx))
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except sqlite3.Error:
            pass  # 回滚失败不再添乱：原异常照常上抛
        raise
    finally:
        clean = _restore._finish(c)
    if clean:
        _restore.cleanup_sidecars(plain)


def _wechat_sidecars(db_path: Path) -> list:
    """目标库同目录的 SQLite 边车文件（-wal/-shm/-journal）。"""
    return [Path(str(db_path) + suf) for suf in ("-wal", "-shm", "-journal")]


def _prepare_wechat_rewrite(db_path: Path, key: bytes, mutate,
                            log=print) -> dict:
    """两阶段写路径·阶段 1：冷备（含边车）→ 副本解密 → 合并 → integrity
    → 保 salt 重加密到同卷 .siwx.part → 解密回读哈希比对。**不改原库**。

    明文工作目录每次唯一（防并发/残留），成功或失败都在 finally 清理。"""
    from siwx import restore as _restore

    db_path = Path(db_path)
    enc = db_path.with_name(db_path.name + ".siwx.part")
    work = None
    try:
        raw = db_path.read_bytes()
        salt = raw[:16]
        bdir = _unique_dir(_paths.data_dir() / "wechat_backup",
                           time.strftime("%Y%m%d_%H%M%S") + "_" + db_path.name)
        shutil.copy2(db_path, bdir / db_path.name)
        backed = []
        for sc in _wechat_sidecars(db_path):
            if not sc.exists():
                continue
            shutil.copy2(sc, bdir / sc.name)
            backed.append(sc.name)
        (bdir / "manifest.json").write_text(json.dumps({
            "original": str(db_path), "salt": salt.hex(),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "sidecars": backed,
            "time": datetime.now().isoformat(timespec="seconds"),
        }, ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"[restore-wechat] 冷备 {db_path.name} → {bdir.name}")

        work = _paths.data_dir() / "restore_wechat_work" / (
            f"{db_path.stem}_{uuid.uuid4().hex[:8]}")
        work.mkdir(parents=True, exist_ok=True)
        plain = work / (db_path.stem + "_plain.db")
        _restore.decrypt_database(db_path, plain, key)
        stats = mutate(plain)
        if not isinstance(stats, dict):
            stats = {} if stats is None else {"value": stats}
        ic = sqlite3.connect(str(plain))
        try:
            chk = ic.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            ic.close()
        if chk != "ok":
            raise RestoreError(f"明文 integrity_check 失败: {chk}")
        # 加密产物落目标同目录：os.replace 的原子性只在同一卷成立
        _restore.encrypt_database(plain, enc, key, salt=salt)
        if not _restore.verify_enc_key(key, enc.read_bytes()[:4096]):
            raise RestoreError("重加密产物 page-1 HMAC 校验失败")
        back = work / (db_path.stem + "_back.db")
        _restore.decrypt_database(enc, back, key)
        h1 = hashlib.sha256(plain.read_bytes()).hexdigest()
        h2 = hashlib.sha256(back.read_bytes()).hexdigest()
        if h1 != h2:
            raise RestoreError("解密回读与明文不一致（往返哈希不等）")
        # 明文副本不再需要：立即清理，止于 .siwx.part（密文）
        for p in (plain, back):
            p.unlink(missing_ok=True)
            _restore.cleanup_sidecars(p)
        shutil.rmtree(work, ignore_errors=True)
        work = None
        return {
            "db_path": db_path, "backup_dir": bdir,
            "backup_file": bdir / db_path.name,
            "sidecars_backed_up": backed, "stats": stats,
            "enc": enc, "replaced": False, "rolled_back": False,
            "sidecars_removed": [], "sidecars_residual": [],
        }
    except Exception:
        enc.unlink(missing_ok=True)
        raise
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)


def _commit_wechat_rewrite(prep: dict, log=print) -> dict:
    """两阶段写路径·阶段 2：移走旧边车 → 同卷原子替换 → 复核无残留边车。"""
    db_path = prep["db_path"]
    bdir = prep["backup_dir"]
    enc = prep["enc"]
    # 替换主库前：仍在目标目录的边车先冷备再移走（旧 -wal 属于旧库，
    # 留着会让新库打开时套用旧 WAL 帧 → 损坏/回滚）
    for sc in _wechat_sidecars(db_path):
        if not sc.exists():
            continue
        shutil.copy2(sc, bdir / sc.name)
        sc.unlink()
        if sc.name not in prep["sidecars_backed_up"]:
            prep["sidecars_backed_up"].append(sc.name)
        if sc.name not in prep["sidecars_removed"]:
            prep["sidecars_removed"].append(sc.name)
    os.replace(enc, db_path)
    prep["replaced"] = True
    # 替换后确认目标目录无残留边车（并发写入/杀软还原等）：就地移入冷备
    for sc in _wechat_sidecars(db_path):
        if sc.exists():
            try:
                shutil.copy2(sc, bdir / sc.name)
                sc.unlink()
            except OSError:
                pass  # 清理失败保留在 residual 列表并触发回滚
    residual = [sc.name for sc in _wechat_sidecars(db_path) if sc.exists()]
    prep["sidecars_residual"] = residual
    if residual:
        raise RestoreError(f"替换后目标目录仍有残留边车: {', '.join(residual)}")
    stats = prep["stats"]
    stats.update({
        "sidecars_backed_up": list(prep["sidecars_backed_up"]),
        "sidecars_removed": list(prep["sidecars_removed"]),
        "sidecars_residual": list(prep["sidecars_residual"]),
        "backup_dir": str(bdir),
    })
    log(f"[restore-wechat] {db_path.name} 重写完成 → 原子替换 √")
    return stats


def _rollback_wechat_rewrite(prep: dict, log=print) -> None:
    """按冷备回滚已替换的分片（主库 + 还原原始边车）。"""
    if prep.get("rolled_back") or not prep.get("replaced"):
        return
    db_path = prep["db_path"]
    bdir = prep["backup_dir"]
    tmp = db_path.with_name(db_path.name + ".siwx.rollback")
    try:
        shutil.copy2(prep["backup_file"], tmp)
        os.replace(tmp, db_path)
        for sc in _wechat_sidecars(db_path):
            if sc.exists():
                try:
                    sc.unlink()
                except OSError:
                    pass  # 删除失败尽量继续还原；残留记录在日志
            bak_sc = bdir / sc.name
            if bak_sc.is_file():
                shutil.copy2(bak_sc, sc)
        prep["rolled_back"] = True
        log(f"[restore-wechat] 回滚 {db_path.name} ← 冷备 {bdir.name}")
    except OSError as e:
        log(f"[restore-wechat] ▲ 回滚 {db_path.name} 失败: {e}")
        raise RestoreError(f"回滚 {db_path.name} 失败: {e}") from e
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass  # 回滚临时文件清理失败不影响主库状态


def _cleanup_wechat_prep(prep: dict) -> None:
    """清理阶段 1 产物：未消费的 .siwx.part 与明文工作目录。"""
    enc = prep.get("enc")
    if enc is not None:
        try:
            enc.unlink(missing_ok=True)
        except OSError:
            pass  # 临时加密产物清理失败不影响已提交结果


def _rewrite_wechat_db(db_path: Path, key: bytes, mutate, log=print) -> dict:
    """真库安全写路径：冷备 → 副本手术 → integrity → 保 salt 重加密 →
    回读哈希 → 同卷原子替换。任一失败按冷备回滚，原库不被破坏。"""
    from siwx import restore as _restore

    prep = None
    try:
        prep = _restore._prepare_wechat_rewrite(db_path, key, mutate, log=log)
        return _restore._commit_wechat_rewrite(prep, log=log)
    except Exception:
        if prep is not None and prep.get("replaced"):
            try:
                _restore._rollback_wechat_rewrite(prep, log=log)
            except RestoreError as e:
                log(f"[restore-wechat] ▲ 回滚失败: {e}")
        raise
    finally:
        if prep is not None:
            _restore._cleanup_wechat_prep(prep)


def _snapshot_wechat_tables(db_dir: Path, store: dict, work: Path) -> dict:
    """解密全部分片到 work（只读扫描用）。返回表分布/密钥/活跃分片。"""
    from siwx import restore as _restore

    entries = {e.rel.replace("\\", "/"): e
               for e in _restore.collect_db_files(db_dir)}
    shards = {rel: e for rel, e in entries.items()
              if re.fullmatch(r"message/message_\d+\.db", rel)}
    snap = {"tables": {}, "keys": {}, "entries": entries, "active": None}
    global_ct = {}
    for rel, e in sorted(shards.items()):
        key = bytes.fromhex(store[e.salt_hex]["key"])
        snap["keys"][rel] = store[e.salt_hex]["key"]
        plain = _decrypt_to(e, key, work / rel.replace("/", "_"))
        c = sqlite3.connect(str(plain))
        try:
            rid_user = _shard_sender_map(c)
            tables = [r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'Msg_%'")]
            for tbl in tables:
                mx = c.execute(
                    f"SELECT MAX(create_time) FROM [{tbl}]").fetchone()[0] or 0
                ent = snap["tables"].setdefault(
                    tbl, {"sids": set(), "fps": set(), "shards": []})
                ent["sids"] |= _server_ids(c, tbl)
                ent["fps"] |= _zero_fps_from_conn(c, tbl, rid_user)
                ent["shards"].append((rel, mx))
                global_ct[rel] = max(global_ct.get(rel, 0), mx)
        finally:
            c.close()
    snap["active"] = (max(global_ct, key=global_ct.get)
                      if global_ct else sorted(shards)[0])
    return snap


def _wechat_require_closed():
    from siwx.discover import find_wechat_pids
    pids = find_wechat_pids()
    if pids:
        raise RestoreError(f"微信正在运行 (pids={pids})——恢复到微信要求完全退出")


def _wechat_account_dir(account: str, store: dict, log=print) -> Path:
    """正身定位：同名多副本按（密钥覆盖, 库数, 最新 mtime）选优。"""
    from siwx import restore as _restore
    from siwx.discover import find_wechat_data_dirs

    hits = []
    for w, d in find_wechat_data_dirs():
        if w != account:
            continue
        try:
            es = _restore.collect_db_files(d)
        except Exception:
            continue
        covered = sum(1 for e in es if e.salt_hex in store)
        try:
            latest = max((e.path.stat().st_mtime for e in es), default=0)
        except OSError:
            latest = 0
        hits.append((covered, len(es), latest, d))
    if not hits:
        raise RestoreError(f"账号 {account[:3]}*** 不在本机微信数据目录中")
    hits.sort(key=lambda t: (t[0], t[1], t[2]), reverse=True)
    best = hits[0]
    if len(hits) > 1:
        log(f"[restore-wechat] ▲ 该账号有 {len(hits)} 个数据目录，"
            f"已选密钥覆盖最高的（{best[0]}/{best[1]} 库）")
    if not best[1] or best[0] < best[1]:
        raise RestoreError(
            f"微信库密钥覆盖 {best[0]}/{best[1]}——请先在控制台完成一次密钥提取")
    return best[3]


def _fix_wechat_session(db_dir: Path, store: dict, payload: Path,
                        rev: dict, created_tables: list, log=print) -> int:
    """被重建表的会话：SessionTable 行恢复 + SessionDeleteTable 清除。
    session.db 走同一冷备重写路径。"""
    from siwx import restore as _restore

    ps = payload / "session" / "session.db"
    if not ps.is_file():
        return 0
    c = sqlite3.connect(str(ps))
    try:
        cur = c.execute("SELECT * FROM SessionTable")
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
    finally:
        c.close()
    want_users = {rev[t] for t in created_tables if t in rev}
    rows = [r for r in rows
            if r[cols.index("username")] in want_users]
    if not rows:
        return 0
    ent = None
    for e in _restore.collect_db_files(db_dir):
        if e.rel.replace("\\", "/") == "session/session.db":
            ent = e
            break
    if ent is None:
        return 0
    key = bytes.fromhex(store[ent.salt_hex]["key"])
    n = 0

    def mutate(plain):
        nonlocal n
        cc = _conn(plain)
        clean = False
        try:
            cc.execute("BEGIN IMMEDIATE")
            for row in rows:
                u = row[cols.index("username")]
                cc.execute("DELETE FROM SessionTable WHERE username=?", (u,))
                colspec = ", ".join(f"[{x}]" for x in cols)
                cc.execute(
                    f"INSERT INTO SessionTable ({colspec}) "
                    f"VALUES ({', '.join('?' * len(cols))})", row)
                cc.execute("INSERT OR IGNORE INTO Name2Id(user_name) VALUES(?)",
                           (u,))
                cc.execute("DELETE FROM SessionDeleteTable WHERE username=?",
                           (u,))
                n += 1
            cc.execute("COMMIT")
        finally:
            clean = _restore._finish(cc)
        if clean:
            _restore.cleanup_sidecars(plain)

    _restore._rewrite_wechat_db(ent.path, key, mutate, log=log)
    return n
