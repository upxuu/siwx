"""恢复到微信源库编排：analyze_wechat（只读 diff）与 apply_wechat（两阶段写入）。"""
import sqlite3

from siwx.restore.common import (
    MSG_COLUMNS,
    RestoreError,
    _out_root,
    _validated_account,
    msg_table_of,
    sid_i,
)
from siwx.restore.dedup import (
    _dedup_sid,
    _pack_table_stats,
    _shard_sender_map,
)
from siwx.restore.staging import (
    _display_names,
    _pack_msg_shards,
    _pack_tables,
    _reverse_usernames,
)


def analyze_wechat(stage: dict, log=print) -> dict:
    """对微信真库做只读 diff（要求微信退出）。"""
    from siwx import restore as _restore

    _restore._wechat_require_closed()
    payload = stage["dir"] / "payload"
    manifest = stage["manifest"]
    account = _validated_account(manifest.get("account") or "")
    store = _restore.keystore.load()
    db_dir = _restore._wechat_account_dir(account, store, log)
    work = stage["dir"] / "wechat_probe"
    snap = _restore._snapshot_wechat_tables(db_dir, store, work)
    pack_shards = _pack_msg_shards(payload, manifest)
    rev = _reverse_usernames(payload, manifest, pack_shards)
    names = _display_names(payload, _out_root() / account)

    # tbl → {"sids": >0 并集, "fps": 0/NULL 指纹并集, "rows": 总行数}
    # （对账口径与 analyze() 一致：0/NULL 按稳定指纹去重，重跑不重复计数）
    pack_tables = {}
    for sp in pack_shards:
        c = sqlite3.connect(str(sp))
        try:
            senders = _shard_sender_map(c)
            for (tbl,) in c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name LIKE 'Msg_%'"):
                st = pack_tables.setdefault(
                    tbl, {"sids": set(), "fps": set(), "rows": 0})
                sids, fps, rows = _pack_table_stats(c, tbl, senders)
                st["sids"] |= sids
                st["fps"] |= fps
                st["rows"] += rows
        finally:
            c.close()

    chats, total_pack, total_dup, total_new = [], 0, 0, 0
    for tbl, st in pack_tables.items():
        live = snap["tables"].get(tbl, {"sids": set(), "fps": set(),
                                        "shards": []})
        ins = (len(st["sids"] - live["sids"])
               + len(st["fps"] - live.get("fps", set())))
        dup = st["rows"] - ins          # 含包内重复 sid / 重复 0 值指纹
        username = rev.get(tbl, "")
        chats.append({
            "username": username,
            "display": names.get(username, username or tbl[:12] + "…"),
            "pack_rows": st["rows"],
            "existing": len(live["sids"]),
            "dup": dup,
            "to_insert": ins,
            "table_exists": bool(live["shards"]),
            "shards": [s for s, _m in live["shards"]],
        })
        total_pack += st["rows"]
        total_dup += dup
        total_new += ins
    chats.sort(key=lambda e: (-e["to_insert"], e["display"]))
    return {
        "stage_id": stage["id"],
        "account": account,
        "target": "wechat",
        "fresh": False,
        "pack_mode": manifest.get("mode"),
        "pack_created": manifest.get("created_at"),
        "chats": chats[:200],
        "chats_count": len(chats),
        "total_pack": total_pack,
        "total_dup": total_dup,
        "total_insert": total_new,
        "sessions_new": 0,
        "contacts_new": 0,
        "active_shard": snap["active"],
    }


def apply_wechat(stage: dict, chats=None, log=print, progress=None) -> dict:
    """把包内勾选会话的消息合并进微信源库。chats=None=全部会话。

    两阶段写入：阶段 1 为每个目标分片生成并校验同卷 .siwx.part 临时新库
    （原库不动）；全部就绪后阶段 2 逐个原子替换，任一失败按冷备回滚已
    替换分片。每行消息绑定其源分片的 Name2Id 映射，跨分片 rowid 不串。"""
    from siwx import restore as _restore

    prog = progress or (lambda pct, msg: None)
    _restore._wechat_require_closed()
    payload = stage["dir"] / "payload"
    manifest = stage["manifest"]
    account = _validated_account(manifest.get("account") or "")
    store = _restore.keystore.load()
    db_dir = _restore._wechat_account_dir(account, store, log)
    pack_shards = _pack_msg_shards(payload, manifest)
    rev = _reverse_usernames(payload, manifest, pack_shards)
    tbl_filter = None
    if chats is not None:
        tbl_filter = {msg_table_of(c) for c in chats}
        pack_tbls = _pack_tables(pack_shards)
        missing = [c for c in chats if msg_table_of(c) not in pack_tbls]
        if missing:
            log(f"[restore-wechat] ▲ {len(missing)} 个勾选会话在包内没有消息，跳过")

    # 包内行按表聚合：每行绑定其源分片的 sender 映射（分片 Name2Id 的
    # rowid 互不通用，禁止把所有分片拍平成一个 dict 再映射）
    pack_rows, pack_ddl = {}, {}
    seen_sids = {}
    _si = sid_i()
    for sp in pack_shards:
        c = sqlite3.connect(str(sp))
        try:
            shard_senders = _shard_sender_map(c)
            tables = [r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'Msg_%'")]
            for tbl in tables:
                if tbl_filter is not None and tbl not in tbl_filter:
                    continue
                if tbl not in pack_ddl:
                    ddl = c.execute(
                        "SELECT type, name, sql FROM sqlite_master "
                        "WHERE tbl_name=? AND sql IS NOT NULL "
                        "AND type IN ('table','index') "
                        "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END",
                        (tbl,)).fetchall()
                    if ddl:
                        pack_ddl[tbl] = ddl
                seen = seen_sids.setdefault(tbl, set())
                for row in c.execute(
                        f"SELECT {', '.join(MSG_COLUMNS)} FROM [{tbl}]"):
                    s = _dedup_sid(row, _si)
                    if s is not None:
                        if s in seen:
                            continue
                        seen.add(s)
                    # 0/NULL 行不去重：由 _merge_rows_into_plain 按稳定指纹去重
                    pack_rows.setdefault(tbl, []).append((row, shard_senders))
        finally:
            c.close()

    # 微信库快照
    work = stage["dir"] / "wechat_apply"
    snap = _restore._snapshot_wechat_tables(db_dir, store, work)
    active = snap["active"]

    # 每张表的目标分片：表已存在 → MAX(create_time) 最新的分片；不存在 → 活跃分片建表
    plan, created = {}, []
    for tbl, rows in pack_rows.items():
        live = snap["tables"].get(tbl)
        if live and live["shards"]:
            dest_rel = max(live["shards"], key=lambda s: s[1])[0]
        else:
            dest_rel = active
            if tbl not in created:
                created.append(tbl)
        user = rev.get(tbl, "")
        plan.setdefault(dest_rel, []).append(
            (tbl, user, rows, pack_ddl.get(tbl)))

    stats = {"inserted": 0, "dup": 0, "chats": {},
             "created_tables": list(created), "rewrote": [],
             "session_fixed": 0, "sender_unmapped": 0, "warnings": [],
             "sidecars": [], "sidecars_backed_up": [],
             "sidecars_removed": [], "sidecars_residual": [],
             "backup_dirs": []}
    preps = []
    prog(10, f"准备 {len(plan)} 个分片…")
    try:
        # 阶段 1：全部生成并校验临时新库，原库不动
        for i, (rel, items) in enumerate(sorted(plan.items())):
            entry = snap["entries"][rel]
            key = bytes.fromhex(store[entry.salt_hex]["key"])

            def mutate(plain, _items=items):
                acc = {"inserted": 0, "dup": 0, "chats": {},
                       "sender_unmapped": 0, "created": []}
                for tbl, user, rows, ddl in _items:
                    _restore._merge_rows_into_plain(
                        plain, tbl, rows, None, user, acc, ddl_sqls=ddl)
                return acc

            prep = _restore._prepare_wechat_rewrite(entry.path, key, mutate, log=log)
            prep["rel"] = rel
            preps.append(prep)
            prog(10 + int(40 * (i + 1) / len(plan)), f"已准备 {rel}")

        # 阶段 2：逐个替换；任一失败按冷备回滚已改写分片
        for i, prep in enumerate(preps):
            r = _restore._commit_wechat_rewrite(prep, log=log)
            stats["inserted"] += r.get("inserted", 0)
            stats["dup"] += r.get("dup", 0)
            stats["sender_unmapped"] += r.get("sender_unmapped", 0)
            for u, v in (r.get("chats") or {}).items():
                tgt = stats["chats"].setdefault(u, {"inserted": 0, "dup": 0})
                tgt["inserted"] += v.get("inserted", 0)
                tgt["dup"] += v.get("dup", 0)
            for tbl in r.get("created") or []:
                if tbl not in stats["created_tables"]:
                    stats["created_tables"].append(tbl)
            stats["sidecars"].append({
                "shard": prep["rel"],
                "backed_up": list(r.get("sidecars_backed_up") or []),
                "removed": list(r.get("sidecars_removed") or []),
                "residual": list(r.get("sidecars_residual") or []),
                "backup_dir": r.get("backup_dir", ""),
            })
            stats["sidecars_backed_up"].extend(
                f"{prep['rel']}:{n}"
                for n in (r.get("sidecars_backed_up") or []))
            stats["sidecars_removed"].extend(
                f"{prep['rel']}:{n}"
                for n in (r.get("sidecars_removed") or []))
            stats["sidecars_residual"].extend(
                f"{prep['rel']}:{n}"
                for n in (r.get("sidecars_residual") or []))
            if r.get("backup_dir"):
                stats["backup_dirs"].append(r["backup_dir"])
            stats["rewrote"].append(prep["rel"])
            prog(50 + int(42 * (i + 1) / len(preps)), f"已合并 {prep['rel']}")

        if stats["created_tables"]:
            prog(92, "修复会话列表…")
            stats["session_fixed"] = _restore._fix_wechat_session(
                db_dir, store, payload, rev, stats["created_tables"], log)
    except Exception:
        for prep in reversed(preps):
            if prep.get("replaced") and not prep.get("rolled_back"):
                try:
                    _restore._rollback_wechat_rewrite(prep, log=log)
                except RestoreError as e:
                    log(f"[restore-wechat] ▲ 回滚失败: {e}")
        raise
    finally:
        for prep in preps:
            _restore._cleanup_wechat_prep(prep)

    if stats["sender_unmapped"]:
        w = (f"{stats['sender_unmapped']} 条消息的 real_sender_id 无法映射到"
             " username，已显式置 0")
        stats["warnings"].append(w)
        log(f"[restore-wechat] ▲ {w}")
    prog(100, "恢复到微信完成")
    log(f"[restore-wechat] √ 消息 +{stats['inserted']}（重复 {stats['dup']}），"
        f"重写分片 {len(stats['rewrote'])}，重建表 "
        f"{len(stats['created_tables'])}，会话修复 {stats['session_fixed']}")
    return stats
