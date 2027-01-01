"""聊天查看 API —— 路由层（/api/chat/*）：读取解密产物的 HTTP 端点。

本文件只负责请求参数校验、端点组装与响应；底层数据访问与解析分别在：
- siwx.chat_store：分片索引、解码缓存、联系人/会话查询；
- siwx.chat_parse：消息文本解析与富化、类型映射表。

调用方应直接从 siwx.chat_store / siwx.chat_parse 导入数据与解析接口。
"""
import bisect
import hashlib
import re
import sqlite3
import threading
from collections import OrderedDict
from datetime import datetime as _dt
from pathlib import Path

from flask import Blueprint, Response, jsonify, request, send_from_directory

from siwx import logger as _logger
from siwx import media, sns_cdn, validate, voice
from siwx import paths as _paths
from siwx.db_utils import open_readonly_db
from siwx.plugins import chat_bridge as _plugins
from siwx.chat_store import (
    _contact_names, _decode_content, _decoded_shard, _refetch_packed,
    _sender_map, list_accounts, list_sessions, self_ids_for, shards_for,
)
from siwx.chat_parse import (
    TYPE_NAMES, _enrich_chat_row, _is_recordinfo, make_record_resolver,
)


def _out_root() -> Path:
    return _paths.out_root()


def _accounts() -> list:
    return list_accounts(_out_root())


def _acc_dir_or_none(account: str) -> Path | None:
    """请求里的 account → out_root 下的目录；非法/越界/未解密返回 None。

    各处此前直接 `_out_root() / account`，没有账号名校验；`..` 或绝对路径
    能上跳/顶掉 out_root（读向任意目录）。统一走 siwx.validate。
    """
    p = validate.account_dir(account, must_exist=False)
    if p is None or not (p / "message").is_dir():
        return None
    return p


def _int_arg(name: str, default=None):
    """query 参数 → int；缺省返回 default，非法返回 None（调用方据此 400）。

    裸 int(request.args.get(...)) 会让 ?before=abc 抛 ValueError → 全局 handler
    回 500 + 把完整 traceback 回显给客户端；而这是典型的客户端参数错误。
    """
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


# ── 前端筛选 kind → SQL 层可判定的 local_type 集合（& 0xFFFF 后的值）────
# 引用/合并转发等富文本卡片归入 link 组——它们的判定要解析 XML，
# SQL 层只按类型族粗筛，细粒度留给前端。
_KIND_TYPES = {
    "text": (1,),
    "image": (3,),
    "voice": (34,),
    "video": (43,),
    "sticker": (47,),
    "link": (48, 49, 50, 51, 57),
    "system": (10000, 10002),
    # 合并转发与普通 49 卡片同 type，筛选时需再解析内容区分
    "record": (49,),
}

bp = Blueprint("chat_api", __name__, url_prefix="/api/chat")


@bp.get("/accounts")
def accounts():
    _logger.detailed("api", "[accounts] 请求")
    out = []
    for acc in _accounts():
        d = _out_root() / acc
        sessions = 0
        sdb = d / "session" / "session.db"
        if sdb.is_file():
            try:
                with open_readonly_db(sdb) as conn:
                    sessions = conn.execute("SELECT COUNT(*) FROM SessionTable").fetchone()[0]
            except sqlite3.Error as e:
                _logger.detailed("api", f"[accounts] session.db 读取失败 "
                                        f"account={acc}: {e}")
        out.append({"wxid": acc, "sessions": sessions})
    return jsonify({"accounts": out})


@bp.get("/sessions")
def sessions():
    """轻量会话列表：只读 session.db（最新预览+排序时间），带进程内缓存。"""
    account = request.args.get("account", "")
    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404

    out = list_sessions(acc, account)
    if _plugins.has_session_hooks():
        out = _apply_session_plugins([dict(s) for s in out], account)
    _logger.info("api", f"[sessions] 账号={account}, 返回 {len(out)} 个会话")
    return jsonify({"account": account, "sessions": out})


def _apply_session_plugins(sessions: list, account: str) -> list:
    """把插件层应用到会话列表（装饰器 + 过滤器）。无插件时原样返回。"""
    if not sessions or not _plugins.has_session_hooks():
        return sessions
    ctx = _plugins.chat_ctx(account, "", False)
    for s in sessions:
        _plugins.decorate_session(s, ctx, hot=False)
    return _plugins.filter_sessions(sessions, ctx)


_INF = float("inf")


def _collect_filtered_matches(acc, chat, table, q_low, kind, type_set,
                             start_ts, end_ts):
    """在会话全部分片上筛选，返回 (matches, match_srcs)。

    matches 每行为 (ts, local_id, server_id, t, origin, rsid, text, packed, smap)；
    match_srcs 与之平行：None=全文缓存行；Path=降级分片来源（packed 待补取）。
    返回顺序即分片顺序，排序与分页由调用方负责。"""
    matches, match_srcs = [], []
    for db in shards_for(acc, chat):
        mode, rows, lows = _decoded_shard(db, table)
        textonly = mode != "full"
        for i, (ts, local_id, server_id, t, origin, rsid, text, packed,
                smap) in enumerate(rows):
            # t 是完整 local_type：复合 49 的高 16 位 subtype 必须保留给
            # _enrich_chat_row → _fmt；筛选比较只取低 16 位基本类型。
            base_t = (t or 0) & 0xFFFF
            if kind == "record":
                # 合并转发与普通 49 卡片同 type，必须解析内容才能区分
                if base_t != 49 or not _is_recordinfo(text):
                    continue
            elif type_set and base_t not in type_set:
                continue
            if start_ts and ts < start_ts:
                continue
            if end_ts and ts > end_ts:
                continue
            # 降级分片用预存小写列（解码时 lower 一次），不逐行分配新串
            if q_low and q_low not in (lows[i] if textonly else text.lower()):
                continue
            matches.append((ts, local_id, server_id, t, origin, rsid, text,
                            packed, smap))
            match_srcs.append(db if textonly else None)
    return matches, match_srcs


def _page_filtered_matches(matches, match_srcs, before, before_id, after,
                          after_id, limit):
    """对已排序的筛选结果做内存游标分页。

    返回 (page, page_srcs, has_more, has_newer)：before=取更早窗口，
    after=取更晚窗口；游标语义与普通分页一致。"""
    total = len(matches)
    keys = [(m[0], m[1]) for m in matches]
    if after:
        lo = (bisect.bisect_right(keys, (after, after_id)) if after_id
              else bisect.bisect_right(keys, (after, _INF)))
        page = matches[lo:lo + limit]
        page_srcs = match_srcs[lo:lo + limit]
        has_more = lo + limit < total     # after 模式：has_more = 还有更新的
        has_newer = has_more
    else:
        if before:
            hi = (bisect.bisect_left(keys, (before, before_id)) if before_id
                  else bisect.bisect_left(keys, (before,)))
        else:
            hi = total
        start = max(0, hi - limit)
        page = matches[start:hi]
        page_srcs = match_srcs[start:hi]
        has_more = start > 0
        has_newer = hi < total
    return page, page_srcs, has_more, has_newer


def _filtered_messages_response(acc, account, chat, table, names, my_base,
                                self_ids, is_group, q, kind, start_ts, end_ts,
                                before, before_id, after, after_id, limit):
    """筛选/搜索模式：Python 层匹配 + 内存游标分页。

    类型与日期在缓存行上过滤，关键词大小写不敏感；总数精确返回。
    超预算分片走降级缓存（_TextOnlyShard）：命中行翻页后按页补取 packed，
    富化结果与全文缓存路径一致。"""
    q_low = q.lower() if q else ""
    type_set = _KIND_TYPES.get(kind, ()) if kind else ()
    resolve_many = make_record_resolver(acc, chat)
    matches, match_srcs = _collect_filtered_matches(
        acc, chat, table, q_low, kind, type_set, start_ts, end_ts)
    order = sorted(range(len(matches)),
                   key=lambda i: (matches[i][0], matches[i][1]))
    matches = [matches[i] for i in order]
    match_srcs = [match_srcs[i] for i in order]
    total = len(matches)
    page, page_srcs, has_more, has_newer = _page_filtered_matches(
        matches, match_srcs, before, before_id, after, after_id, limit)
    # 降级分片的命中行补取 packed：按来源分片分组、一次 IN 点查/分片
    fetched = {}
    need = {}
    for m, src in zip(page, page_srcs):
        if src is not None and m[7] is None:
            entry = need.setdefault(str(src), (src, set()))
            entry[1].add(m[1])
    for src, lids in need.values():
        fetched.update(_refetch_packed(src, table, sorted(lids)))
    msgs = []
    for (ts, local_id, server_id, t, origin, rsid, text, packed, smap), src \
            in zip(page, page_srcs):
        if packed is None and src is not None:
            packed = fetched.get((str(src), local_id))
        msgs.append(_enrich_chat_row(
            local_id, server_id, t, ts, origin, rsid, text, packed, smap,
            names, my_base, self_ids, is_group, chat,
            resolve_many=resolve_many))
    display = names.get(chat, chat)
    _logger.info("api", f"[msg] 筛选返回 {len(msgs)}/{total} 条, q={'有' if q else '无'}, "
                        f"kind={kind or '全部'}, has_more={has_more}, has_newer={has_newer}")
    return jsonify({"account": account, "chat": chat, "display": display,
                    "is_group": is_group, "owner": my_base,
                    "messages": msgs, "has_more": has_more,
                    "has_newer": has_newer, "filtered": True, "total": total})


@bp.get("/messages")
def messages():
    """分页加载聊天消息：游标分页（before/before_id、after/after_id + limit），不载入全部消息。"""
    account = request.args.get("account", "")
    chat = request.args.get("chat", "")
    # 全是 query 参数：裸 int() 遇到 ?before=abc 会 500（并回显 traceback）。
    # 非法一律 400，且报出具体哪个参数。
    before = _int_arg("before", 0)
    before_id = _int_arg("before_id", 0)
    after = _int_arg("after", 0)
    after_id = _int_arg("after_id", 0)
    limit_raw = _int_arg("limit", 100)
    for _n, _v in (("before", before), ("before_id", before_id),
                   ("after", after), ("after_id", after_id), ("limit", limit_raw)):
        if _v is None:
            return jsonify({"error": f"{_n} 参数无效（必须是整数）"}), 400
    # 游标升级为 (create_time, local_id) 组合：只用时间戳做 `<` 条件时，
    # 翻页边界落在同一秒的一批消息中间（连发消息、消息与系统提示同秒很
    # 常见），剩余同秒消息会被永久跳过。before_id 与 before 配套使用；
    # 只传 before 时保持旧语义（向后兼容旧前端）。
    # 正向游标（after/after_id）：时间轴跳转加载的是"某日之前的窗口"，
    # 窗口之后（更新）的消息此前没有任何入口可载入。语义与 before/
    # before_id 对称：create_time > after 或（同秒时）local_id > after_id，
    # 取最早的 limit 条。
    forward = bool(after)
    # 修复：limit 只做了上限、没做下限。负数会被直接拼进 SQL，而 SQLite 的
    # LIMIT -2 等同「无限制」，一次请求就能把整个会话读进内存。
    limit = max(1, min(limit_raw, 300))
    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404

    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    names = _contact_names(acc)
    my_base, self_ids = self_ids_for(acc, account)
    is_group = chat.endswith("@chatroom")
    _logger.info("api", f"[msg] 查询消息: account={account}, chat={chat}, table={table}, "
                        f"before={before}, before_id={before_id}, after={after}, limit={limit}")

    # ── 聊天内搜索/筛选（微信式）：q=关键词 kind=类型 start/end=日期 ──
    q = (request.args.get("q") or "").strip()
    kind = (request.args.get("kind") or "").strip()
    start_d = (request.args.get("start") or "").strip()
    end_d = (request.args.get("end") or "").strip()
    if len(q) > 200:
        return jsonify({"error": "q 参数过长（≤200 字符）"}), 400
    if kind and kind not in _KIND_TYPES:
        return jsonify({"error": f"kind 参数无效: {kind}"}), 400

    def _day_ts(s, end=False):
        try:
            base = _dt.strptime(s, "%Y-%m-%d")
        except ValueError:
            return None
        return int(base.timestamp()) + (86399 if end else 0)

    start_ts = _day_ts(start_d) if start_d else None
    end_ts = _day_ts(end_d, end=True) if end_d else None
    if (start_d and start_ts is None) or (end_d and end_ts is None):
        return jsonify({"error": "start/end 参数无效（格式 YYYY-MM-DD）"}), 400
    if q or kind or start_ts or end_ts:
        return _filtered_messages_response(
            acc, account, chat, table, names, my_base, self_ids, is_group,
            q, kind, start_ts, end_ts,
            before, before_id, after, after_id, limit)

    # 用分片索引只打开真正含该会话的分片（原来是把十几个库全扫一遍）。
    # 反向取最新的 limit 条（DESC），正向取最早的 limit 条（ASC）。
    # 同时在首次遍历时顺带判定 has_newer，避免第二次重开全部分片。
    candidates = []
    shard_idx = 0
    has_newer = False
    for db in reversed(shards_for(acc, chat)):
        shard_idx += 1
        try:
            with open_readonly_db(db) as conn:
                smap = _sender_map(conn)
                sql = (f"SELECT local_id, server_id, local_type, create_time, "
                       f"origin_source, real_sender_id, message_content, "
                       f"packed_info_data FROM [{table}]")
                params = []
                if forward:
                    if after_id:
                        sql += (" WHERE (create_time > ?) "
                                "OR (create_time = ? AND local_id > ?)")
                        params = [after, after, after_id]
                    else:
                        sql += " WHERE create_time > ?"
                        params.append(after)
                    sql += " ORDER BY create_time ASC, local_id ASC LIMIT ?"
                    params.append(limit * 2)
                else:
                    if before:
                        if before_id:
                            sql += (" WHERE (create_time < ?) "
                                    "OR (create_time = ? AND local_id < ?)")
                            params = [before, before, before_id]
                        else:
                            sql += " WHERE create_time < ?"
                            params.append(before)
                    sql += " ORDER BY create_time DESC, local_id DESC LIMIT ?"
                    params.append(limit * 2)
                rows = list(conn.execute(sql, params))
                if rows:
                    _logger.info("api", f"[msg] 分片{shard_idx} {db.name}: 取 {len(rows)} 条候选")
                for r in rows:
                    candidates.append((r, smap))
                if not forward and before and not has_newer:
                    if conn.execute(
                            f"SELECT 1 FROM [{table}] WHERE create_time >= ? LIMIT 1",
                            (before,)).fetchone():
                        has_newer = True
        except sqlite3.Error as e:
            _logger.detailed("api", f"[msg] 分片查询失败 account={account} chat={chat} "
                                    f"db={db.name}: {e}")

    _logger.info("api", f"[msg] 候选总数: {len(candidates)}, 分片数: {shard_idx}")

    # 合并排序（ASC 旧→新）。反向取最后 limit 条（最新），正向取最前
    # limit 条（最早，即游标之后紧接着的消息）。
    candidates.sort(key=lambda x: (x[0][3] or 0, x[0][0] or 0))
    page = candidates[-limit:] if not forward else candidates[:limit]
    has_more = len(candidates) > limit

    if forward:
        has_newer = has_more

    msgs = []
    resolve_many = make_record_resolver(acc, chat)
    for (local_id, server_id, ltype, ts, origin, rsid, content, packed), smap in page:
        msgs.append(_enrich_chat_row(
            local_id, server_id, ltype, ts, origin, rsid,
            _decode_content(content), packed, smap,
            names, my_base, self_ids, is_group, chat, resolve_many=resolve_many))

    # ── 插件层（无插件时零开销）──────────────────────────────
    if msgs and _plugins.has_message_hooks():
        pctx = _plugins.chat_ctx(account, chat, is_group, names=names)
        for m in msgs:
            # 装饰器默认不进热路径：仅 hot=True 的插件生效（带超时熔断）
            _plugins.decorate_message(m, pctx, hot=False)
            # 渲染器可替换 kind / 追加结构化 render 节点树
            _plugins.apply_renderer(m, pctx)
            if m.get("text"):
                m["text"] = _plugins.transform_content(m["text"], m, pctx)

    display = names.get(chat, chat)
    _logger.info("api", f"[msg] 返回 {len(msgs)} 条消息, has_more={has_more}, has_newer={has_newer}")
    return jsonify({"account": account, "chat": chat, "display": display,
                    "is_group": is_group, "owner": my_base,
                    "messages": msgs, "has_more": has_more,
                    "has_newer": has_newer})


@bp.get("/timeline")
def timeline():
    """单个会话时间轴：默认只聚合月份，展开时才查询指定月的日期。"""
    account = request.args.get("account", "")
    chat = request.args.get("chat", "")
    month = (request.args.get("month") or "").strip()
    _logger.detailed("api", f"[timeline] account={account} chat={chat} month={month or '全部'}")
    if month and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        return jsonify({"error": "month 参数格式应为 YYYY-MM"}), 400
    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    key_name = "day" if month else "month"
    fmt = "%Y-%m-%d" if month else "%Y-%m"
    buckets = {}
    total = 0
    ts_min = ts_max = 0
    for db in shards_for(acc, chat):
        try:
            with open_readonly_db(db) as conn:
                where = "create_time > 0"
                params = []
                if month:
                    where += " AND strftime('%Y-%m', create_time, 'unixepoch', 'localtime') = ?"
                    params.append(month)
                sql = (f"SELECT strftime('{fmt}', create_time, 'unixepoch', 'localtime') AS k, "
                       f"COUNT(*), MIN(create_time), MAX(create_time) FROM [{table}] "
                       f"WHERE {where} GROUP BY k")
                for key, cnt, mn, mx in conn.execute(sql, params):
                    if not key:
                        continue
                    item = buckets.setdefault(key, {key_name: key, "count": 0,
                                                    "first_ts": 0, "last_ts": 0})
                    item["count"] += int(cnt or 0)
                    if mn and (not item["first_ts"] or mn < item["first_ts"]):
                        item["first_ts"] = int(mn)
                    if mx and mx > item["last_ts"]:
                        item["last_ts"] = int(mx)
                    total += int(cnt or 0)
                    if mn and (not ts_min or mn < ts_min):
                        ts_min = int(mn)
                    if mx and mx > ts_max:
                        ts_max = int(mx)
        except sqlite3.Error as e:
            _logger.detailed("api", f"[timeline] 分片查询失败 account={account} "
                                    f"chat={chat} db={db.name}: {e}")
    result = {"account": account, "chat": chat, "total": total,
              "ts_min": ts_min, "ts_max": ts_max}
    result["days" if month else "months"] = [buckets[k] for k in sorted(buckets, reverse=True)]
    if month:
        result["month"] = month
    return jsonify(result)


@bp.get("/stats")
def conversation_stats():
    """单个会话统计：供聊天页右上角弹窗使用。"""
    account = request.args.get("account", "")
    chat = request.args.get("chat", "")
    acc = _acc_dir_or_none(account)
    if acc is None:
        return jsonify({"error": "账号不存在或未解密"}), 404
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    names = _contact_names(acc)
    type_counts = {}
    by_day = {}
    by_hour = [0] * 24
    total = sent = 0
    ts_min = ts_max = 0
    _logger.detailed("api", f"[stats] account={account} chat={chat}")
    for db in shards_for(acc, chat):
        try:
            with open_readonly_db(db) as conn:
                # 单趟全表扫描：同时聚合总量、发送数、起止时间、类型/日/小时分布
                sql = (
                    f"SELECT (local_type & 65535), "
                    f"strftime('%Y-%m-%d', create_time, 'unixepoch', 'localtime'), "
                    f"CAST(strftime('%H', create_time, 'unixepoch', 'localtime') AS INTEGER), "
                    f"COUNT(*), "
                    f"SUM(CASE WHEN origin_source = 1 THEN 1 ELSE 0 END), "
                    f"MIN(create_time), MAX(create_time) "
                    f"FROM [{table}] WHERE create_time > 0 "
                    f"GROUP BY 1, 2, 3"
                )
                for t, day, hour, cnt, sent_cnt, mn, mx in conn.execute(sql):
                    cnt = int(cnt or 0)
                    total += cnt
                    sent += int(sent_cnt or 0)
                    if mn and (not ts_min or mn < ts_min):
                        ts_min = int(mn)
                    if mx and mx > ts_max:
                        ts_max = int(mx)
                    bt = int(t or 0)
                    type_counts[bt] = type_counts.get(bt, 0) + cnt
                    if day:
                        by_day[day] = by_day.get(day, 0) + cnt
                    if hour is not None:
                        by_hour[int(hour)] += cnt
        except sqlite3.Error as e:
            _logger.detailed("api", f"[stats] 分片查询失败 account={account} "
                                    f"chat={chat} db={db.name}: {e}")
    received = max(0, total - sent)
    busiest_day = {"day": "", "count": 0}
    if by_day:
        day, cnt = max(by_day.items(), key=lambda x: x[1])
        busiest_day = {"day": day, "count": cnt}
    busiest_hour = max(range(24), key=lambda h: by_hour[h]) if any(by_hour) else None
    types = [{"type": t, "label": TYPE_NAMES.get(t, f"类型{t}"), "count": c}
             for t, c in sorted(type_counts.items(), key=lambda x: -x[1])]
    return jsonify({"account": account, "chat": chat,
                    "display": names.get(chat, chat), "total": total,
                    "sent": sent, "received": received,
                    "first_ts": ts_min, "last_ts": ts_max,
                    "active_days": len(by_day), "busiest_day": busiest_day,
                    "busiest_hour": busiest_hour, "types": types})


@bp.get("/avatar")
def avatar():
    """联系人头像：head_image.db 的 image_buffer 为明文 JPEG。

    内置实现优先；查不到时询问插件头像解析器（插件可按需给出缓存/远程头像）。
    """
    account = request.args.get("account", "")
    username = request.args.get("username", "")
    _logger.detailed("api", f"[avatar] account={account} username={username}")

    def _plugin_avatar():
        if not username:
            return None
        return _plugins.resolve_avatar(username, account,
                                       {"out_root": str(_out_root())})

    base = validate.account_dir(account, must_exist=False)
    db = (base / "head_image" / "head_image.db") if base else None
    if not username:
        return jsonify({"error": "无头像"}), 404
    if not db or not db.is_file():
        data = _plugin_avatar()
        if data:
            return Response(data, mimetype="image/jpeg",
                            headers={"Cache-Control": "private, max-age=86400"})
        return jsonify({"error": "无头像"}), 404
    try:
        with open_readonly_db(db) as conn:
            candidates = [username]
            # 输出目录名通常是 wxid_xxx_6409 这类带后缀的账号目录，而头像库里的
            # 本人 username 是原始 wxid_xxx。给“自己的头像”做一次兼容回退。
            if username == account:
                # 输出目录名 = <真实username>_<4位hex>；媒体模块的
                # wxid_key_variants 已统一处理 wxid_ 前缀与自定义微信号两种
                # 形态（自定义 ID 此前 rsplit 回退漏网 → 本人头像 404）。
                for cand in media.wxid_key_variants(account):
                    if cand not in candidates:
                        candidates.append(cand)
            row = None
            for u in candidates:
                row = conn.execute(
                    "SELECT image_buffer FROM head_image WHERE username=?",
                    (u,)).fetchone()
                if row and row[0]:
                    break
    except sqlite3.Error as e:
        # 非 pass：降级到插件头像解析器再 404，缺的是日志而非处理
        _logger.detailed("api", f"[avatar] head_image.db 读取失败，降级插件解析器 "
                                f"account={account} username={username}: {e}")
        data = _plugin_avatar()
        if data:
            return Response(data, mimetype="image/jpeg",
                            headers={"Cache-Control": "private, max-age=86400"})
        return jsonify({"error": "无头像"}), 404
    if not row or not row[0]:
        data = _plugin_avatar()
        if data:
            return Response(data, mimetype="image/jpeg",
                            headers={"Cache-Control": "private, max-age=86400"})
        return jsonify({"error": "无头像"}), 404
    return Response(row[0], mimetype="image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400"})


@bp.get("/faces")
def faces():
    """聊天查看页内联小黄脸：返回权威名称表（不带方括号）。

    与导出管线共用 siwx/wx_faces.py 的素材；前端据此把正文/引用/系统
    消息里的 [表情名] 替换成 /api/chat/face 的内联图。"""
    from siwx import wx_faces
    return jsonify({"names": [n[1:-1] for n in wx_faces.load_faces()]})


@bp.get("/face")
def face():
    """单个表情 PNG。名字先查权威表再定文件序号，不拼用户路径。"""
    from siwx import wx_faces
    p = wx_faces.face_file(request.args.get("name", ""))
    if not p:
        return jsonify({"error": "未知表情"}), 404
    return send_from_directory(p.parent, p.name, mimetype="image/png",
                               max_age=86400)


@bp.get("/media/voice")
def media_voice():
    """读取或转码解密后的语音数据。

    默认保持向后兼容，返回原始 SILK；传 format=wav 时尝试用本机可选解码器
    转成浏览器可播放的 WAV。项目不新增强制外部依赖，缺少解码器时返回 415。
    """
    account = request.args.get("account", "")
    chat = request.args.get("chat", "")
    fmt = (request.args.get("format") or request.args.get("fmt") or "silk").lower()
    try:
        local_id = int(request.args.get("local_id", "0") or 0)
        ts = int(request.args.get("ts", "0") or 0)
        svr_id = int(request.args.get("svr_id", "0") or request.args.get("server_id", "0") or 0)
    except ValueError:
        local_id = ts = svr_id = 0
        # 参数非法静默归零 → 后续按 local_id=0 查询，大概率误导性 404
        _logger.detailed("api", f"[voice] local_id/ts/svr_id 参数非法，已归零 "
                                f"account={account} chat={chat}")
    if not account:
        return jsonify({"error": "参数缺失"}), 400
    acc_dir = validate.account_dir(account, must_exist=False)
    if acc_dir is None:
        return jsonify({"error": "账号不存在或未解密"}), 404
    _logger.detailed("api", f"[voice] account={account} chat={chat} "
                            f"local_id={local_id} ts={ts} fmt={fmt}")
    body, info = voice.get_voice(acc_dir, chat=chat,
                                 local_id=local_id, svr_id=svr_id, ts=ts)
    if body is None:
        return jsonify({"error": info}), 404

    if fmt in ("wav", "wave"):
        wav, meta = voice.transcode_voice(body, "wav")
        if wav is None:
            return jsonify({"error": meta, "fallback": "silk"}), 415
        filename = f"voice_{local_id or info.get('localId') or 'msg'}.wav"
        return Response(wav, mimetype=meta["mimetype"], headers={
            "Cache-Control": "private, max-age=86400",
            "Content-Disposition": f'inline; filename="{filename}"',
            "X-SIWX-Voice-Format": meta["format"],
            "X-SIWX-Voice-Transcoder": meta.get("engine", ""),
            "X-SIWX-Voice-Source": str(info.get("db", "")),
        })

    if fmt not in ("silk", "raw", "original"):
        return jsonify({"error": f"暂不支持的语音格式: {fmt}"}), 400
    filename = f"voice_{local_id or info.get('localId') or 'msg'}.silk"
    return Response(body, mimetype=info.get("mimetype", "audio/silk"), headers={
        "Cache-Control": "private, max-age=86400",
        "Content-Disposition": f'inline; filename="{filename}"',
        "X-SIWX-Voice-Format": str(info.get("format", "unknown")),
        "X-SIWX-Voice-Source": str(info.get("db", "")),
    })


def _image_fail_reason(info) -> str:
    """图片失败原因归类（P2-7）：此前一切失败坍缩成一个 404 文案，前端只有
    「原图未下载」一种提示——macOS 上因 wxgf 无法解码而反复点重试的用户
    永远不会生效。前端按 reason 选文案。"""
    s = info or ""
    if "wxgf" in s:
        return "no_decoder_on_platform"
    if ("未找到" in s or "不存在" in s or "为空" in s or "无原图" in s):
        return "missing_local"
    return "decrypt_failed"


@bp.get("/media/image")
def media_image():
    """按需解密单张图片：三级来源（hardlink 原图 → Bubble 气泡缓存 → Thumb 缩略图）。

    P3-1：media.get_image 已对每个候选来源逐级兜底，但端点自身（参数拼接、
    路径校验、Response 构造）仍有意外异常面。这里整体再包一层，任何未预期
    异常都返回现有 404 JSON（而不是 Flask 的 500），失败原因照常带 reason。
    """
    account = request.args.get("account", "")
    md5 = request.args.get("md5", "")
    chat = request.args.get("chat", "")
    bubble_md5 = request.args.get("bubble_md5", "")
    hq = request.args.get("hq", "") in ("1", "true")
    try:
        local_id = int(request.args.get("local_id", "0") or 0)
        ts = int(request.args.get("ts", "0") or 0)
    except ValueError:
        local_id = ts = 0
        # 参数非法静默归零 → 后续按 local_id=0 查询，大概率误导性 404
        _logger.detailed("api", f"[image] local_id/ts 参数非法，已归零 "
                                f"account={account} chat={chat} md5={(md5 or '')[:8]}")
    try:
        if not account:
            return jsonify({"error": "参数缺失"}), 400
        # md5 / bubble_md5 只允许 32 位 hex：此前直接拼进 glob/路径，通配符或
        # ../ 可越界探测本机文件。非法值在 HTTP 边界直接 400。
        for _name, _val in (("md5", md5), ("bubble_md5", bubble_md5)):
            if _val and not media.valid_md5(_val):
                return jsonify({"error": f"{_name} 参数非法"}), 400
        acc_dir = validate.account_dir(account, must_exist=False)
        if acc_dir is None:
            return jsonify({"error": "账号不存在或未解密"}), 404
        # 高频端点：detailed 天然节流（仅详细模式可见）
        _logger.detailed("api", f"[image] account={account} chat={chat} "
                                f"local_id={local_id} ts={ts} md5={(md5 or '')[:8]} hq={hq}")
        body, info = media.get_image(account, md5, acc_dir,
                                     chat=chat or None, local_id=local_id or None,
                                     ts=ts or None, bubble_md5=bubble_md5 or None,
                                     hq=hq)
        if body is None:
            return jsonify({"error": info,
                            "reason": _image_fail_reason(info)}), 404
        return Response(body, mimetype=info,
                        headers={"Cache-Control": "private, max-age=86400"})
    except Exception as e:  # noqa: BLE001 端点级兜底：单图失败不能升级成 500
        _logger.detailed("api", f"[image] 未预期异常 account={account} "
                                f"md5={(md5 or '')[:8]} local_id={local_id} "
                                f"ts={ts}: {type(e).__name__}: {e}")
        return jsonify({"error": f"图片读取失败: {type(e).__name__}",
                        "reason": "decrypt_failed"}), 404


@bp.get("/media/video")
def media_video():
    """视频（type 43）与缩略图按需投递（4.x 明文 MP4，无解密环节）。

    4.x 视频落盘于微信数据目录 msg/video/<月>/<md5>.mp4（md5 = 消息
    packed_info_data 的 field 8），本端点只做定位与文件流式回传：
    - send_file(conditional=True) 自带 Range/206——<video> 拖进度条必需；
    - thumb=1 回缩略图（poster 用），download=1 走附件下载。
    本机无此文件（从未点开播放/已被微信清理）返回 404 JSON + reason，
    前端据此显示"视频未在本机"占位而不是无限转圈。
    """
    from flask import send_file
    account = request.args.get("account", "")
    md5 = (request.args.get("md5", "") or "").lower().strip()
    want_thumb = request.args.get("thumb", "") in ("1", "true")
    download = request.args.get("download", "") in ("1", "true")
    try:
        if not account or not md5:
            return jsonify({"error": "参数缺失"}), 400
        if not re.fullmatch(r"[0-9a-f]{32}", md5):
            return jsonify({"error": "md5 参数非法"}), 400
        vp, tp = media.locate_video(account, md5)
        path = tp if want_thumb else vp
        if path is None or not path.is_file():
            _logger.detailed("api", f"[video] 本机无文件 account={account} "
                                    f"md5={md5[:8]} thumb={want_thumb}")
            return jsonify({"error": "视频未在本机",
                            "reason": "not_on_disk"}), 404
        if want_thumb:
            return send_file(path, mimetype="image/jpeg", conditional=True)
        # 大文件（实测单个 35MB+）：整读进内存会拖垮 UI 进程，必须文件流
        resp = send_file(path, mimetype="video/mp4", conditional=True,
                         as_attachment=download,
                         download_name=f"siwx_video_{md5[:8]}.mp4")
        resp.headers["Cache-Control"] = "private, max-age=86400"
        return resp
    except Exception as e:  # noqa: BLE001 端点级兜底：单视频失败不能升级成 500
        _logger.detailed("api", f"[video] 未预期异常 account={account} "
                                f"md5={md5[:8]}: {type(e).__name__}: {e}")
        return jsonify({"error": f"视频读取失败: {type(e).__name__}",
                        "reason": "read_failed"}), 404


# ── 动画表情（type 47）───────────────────────────────────────────────
# 本地 Emoticon 缓存是微信私有封装（非 V2 容器、无已知图像签名），解不开；
# 消息 XML 的 cdnurl 指向的 CDN 资源实测是明文 GIF/PNG，按需拉取。
# 与 media/ 同口径：明文只进内存缓存，不落盘。

_STICKER_CACHE: "OrderedDict[str, tuple[bytes, str]]" = OrderedDict()
_STICKER_CACHE_MAX = 150
_STICKER_CACHE_LOCK = threading.Lock()
_STICKER_MAX_BYTES = 10 * 1024 * 1024      # 表情包上限（实测最大约 0.7MB）


@bp.get("/media/sticker")
def media_sticker():
    """按消息 XML 的 cdnurl 拉取动画表情 → (bytes, content_type) 或 404。

    安全：域名白名单复用 sns_cdn.is_wechat_cdn（只放腾讯自家 CDN，防 SSRF），
    大小上限 _STICKER_MAX_BYTES，下载失败返回 404 由前端回退为文字。
    """
    account = request.args.get("account", "")
    md5 = (request.args.get("md5", "") or "").lower()
    url = request.args.get("url", "")
    if not account or not md5 or not url:
        return jsonify({"error": "参数缺失"}), 400
    if not sns_cdn.is_wechat_cdn(url):
        return jsonify({"error": "非微信 CDN 域名"}), 403
    cache_key = f"{account}:{md5}"
    with _STICKER_CACHE_LOCK:
        if cache_key in _STICKER_CACHE:
            _STICKER_CACHE.move_to_end(cache_key)
            body, ctype = _STICKER_CACHE[cache_key]
            return Response(body, mimetype=ctype,
                            headers={"Cache-Control": "private, max-age=86400"})
    try:
        body, _hdrs = sns_cdn.fetch(url, timeout=15.0)
    except Exception as e:
        # 埋点进文件轨：cdnurl 会过期，过期后前端回退文字属预期行为
        _logger.detailed("api", f"[sticker] 下载失败 md5={md5} "
                                f"url={sns_cdn.safe_url(url)}: {type(e).__name__}",
                         ring=False)
        return jsonify({"error": "表情下载失败"}), 404
    if not body or len(body) > _STICKER_MAX_BYTES:
        return jsonify({"error": "表情数据异常"}), 404
    ext, ctype = media._image_sig(body)
    if not ext:
        _logger.detailed("api", f"[sticker] 非图像签名 md5={md5} "
                                f"head={body[:6].hex()}", ring=False)
        return jsonify({"error": "表情数据无法识别"}), 404
    with _STICKER_CACHE_LOCK:
        _STICKER_CACHE[cache_key] = (body, ctype)
        if len(_STICKER_CACHE) > _STICKER_CACHE_MAX:
            _STICKER_CACHE.popitem(last=False)
    return Response(body, mimetype=ctype,
                    headers={"Cache-Control": "private, max-age=86400"})
