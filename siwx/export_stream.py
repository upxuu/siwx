"""流式导出管线 —— 解决万条聊天 OOM 问题。

核心策略：
1. 流式读取：heapq.merge 做多分片 K 路归并，不加载全部消息
2. 增量写入：JSON/TXT/CSV/MD 直接写文件句柄，不构建巨型字符串
3. 并行媒体：multiprocessing.Pool 并行解密图片（CPU 密集型 AES）
"""
import csv
import heapq
import hashlib
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from siwx import logger
from siwx.db_utils import open_readonly_db
from siwx.chat_store import (
    _contact_names, _decode_content, _sender_map, self_ids_for, shards_for,
)
from siwx.chat_parse import (
    TYPE_NAMES, _fmt, enrich_message_row, make_record_resolver,
    parse_call_meta, parse_card_meta, parse_quote_or_link, parse_wcpayinfo,
    resolve_sender,
)

# 文本格式（Markdown/TXT）写盘清洗：剥除 NUL 字节，把所有非 LF 换行控制符
# 归一为 \n，避免 bytes.splitlines() 与 LF 行号工具出现行号偏移。
_NON_LF_BREAK_RE = re.compile(r"\r\n|\r|[\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")


def clean_text_for_plain(text) -> str:
    """清洗纯文本/Markdown 正文：去 NUL 字节并统一换行为 LF。"""
    s = str(text if text is not None else "")
    if "\x00" in s:
        s = s.replace("\x00", "")
    return _NON_LF_BREAK_RE.sub("\n", s)

# 分批大小
BATCH_SIZE = 500

# CSV/XLSX 公式注入（DDE/公式执行）触发前缀：用户可控单元格以这些字符开头时
# 前置单引号强制为文本；JSON 等结构化格式保留原值，不做改写。
_FORMULA_PREFIX_CHARS = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(v):
    """对用户可控的表格单元格做公式注入防护（非字符串原样返回）。"""
    if not isinstance(v, str) or not v:
        return v
    stripped = v.lstrip(" \t\r\n")
    if v[0] in _FORMULA_PREFIX_CHARS or (stripped and stripped[0] in "=+-@"):
        return "'" + v
    return v


def _enrich_row(row, names, my_base, self_ids, is_group, chat, account,
                resolve_many=None):
    """把一行原始数据精简为导出用 dict。"""
    local_id, server_id, ltype, ts, origin, rsid, content, packed, smap = row
    text = _decode_content(content)
    raw_text = text
    t = ltype & 0xFFFF
    is_sys = t in (10000, 10002)
    text, sender_wxid, is_me = resolve_sender(
        text, rsid, smap, origin, names, my_base, self_ids, is_group, chat,
        is_sys=is_sys)

    md5, bubble_md5, voice_meta, sticker, video_meta = enrich_message_row(t, text, packed)

    if t in (3, 47) and not md5 and not bubble_md5:
        # 审计 §4.2：三级来源全靠 local_id+ts，成功率骤降但此前无日志
        logger.detailed("media",
                        f"图片无md5可定位 local_id={local_id} ts={ts} localType={t}",
                        ring=False)

    quote, link, record, channels = parse_quote_or_link(
        t, text, resolve_many=resolve_many)
    transfer, redpacket = parse_wcpayinfo(ltype, text)
    call_meta = parse_call_meta(text) if t == 50 else None
    card_meta = parse_card_meta(text) if t == 42 else None

    # 只埋"无异常但返回 None"的兜底——引用解析**异常**路径已有
    # chat_parse._safe_parse_refer 的日志，勿重复埋点
    if quote is None and t == 57:
        logger.detailed(
            "parse",
            f"引用解析为空 local_id={local_id} ts={ts} len={len(text or '')} "
            f"head={(text or '').encode('utf-8', 'replace')[:16].hex()}",
            ring=False)

    if t not in TYPE_NAMES:
        logger.detailed(
            "parse",
            f"未知类型 t={t} local_id={local_id} ts={ts} len={len(text or '')} "
            f"head={(text or '').encode('utf-8', 'replace')[:16].hex()}",
            ring=False)

    if sender_wxid:
        sender_username = sender_wxid
        sender_display = names.get(sender_wxid, sender_wxid)
    elif is_sys:
        sender_username = ""
        sender_display = "系统"
    elif is_group:
        # 群聊里未知发送者不再回退为 xxx@chatroom，避免占位群 ID 被误当发言人
        sender_username = ""
        sender_display = ""
    else:
        sender_username = chat
        sender_display = names.get(chat, chat)

    return {
        "localId": local_id,
        "platformMessageId": str(server_id or ""),
        "createTime": ts or 0,
        "localType": t,
        "rawLocalType": ltype,
        "originSource": origin,
        "typeName": TYPE_NAMES.get(t, f"类型{t}"),
        "rawContent": raw_text,
        "content": _fmt(ltype, text) if t != 1 else text,
        "isSend": 1 if is_me else 0,
        "senderUsername": sender_username,
        "senderDisplayName": sender_display,
        "md5": md5,
        "bubbleMd5": bubble_md5,
        "voice": voice_meta,
        "video": video_meta,
        "sticker": sticker,
        "channels": channels,
        "quote": quote,
        "link": link,
        "record": record,
        "transfer": transfer,
        "redpacket": redpacket,
        "call": call_meta,
        "card": card_meta,
    }


def count_messages(acc, chat):
    """统计消息总数（不加载全部消息到内存）。"""
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    total = 0
    for db in shards_for(acc, chat):
        try:
            with open_readonly_db(db) as conn:
                total += conn.execute(
                    f'SELECT COUNT(*) FROM [{table}]').fetchone()[0]
        except sqlite3.Error as e:
            logger.warn("export", f"[export] 分片打开失败，该分片消息可能缺失: "
                                  f"{Path(db).name}: {e}")
    return total


def message_stream(acc: Path, chat: str, start_ts=None, end_ts=None,
                   account=None, names=None):
    """流式生成器：按 create_time 顺序逐条产出消息，内存 O(分片数)。

    使用 heapq.merge 做 K 路归并，每个分片内已按 create_time 有序。
    搜索所有 *.db（含 biz_message_*.db），不遗漏任何消息。

    参数:
        names: 联系人名 dict，不传则自动加载（建议外部缓存传入以避免重复加载）
    """
    account = account or acc.name
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    if names is None:
        names = _contact_names(acc)
    my_base, self_ids = self_ids_for(acc, account)
    is_group = chat.endswith("@chatroom")
    # 合并转发子项 → 原始消息（issue #31）；惰性连接，只有遇到记录消息才查库
    resolve_many = make_record_resolver(acc, chat)

    # 分片索引：只打开真正含该会话的分片。原先每次调用都要把 message/ 下全部
    # *.db 逐个打开查 sqlite_master，实测占导出总耗时的 99.5%。
    # 审计 §4.2：分片打开/查询包 try——单分片损坏从"中断整个导出"改为
    # "部分导出" + warn 对账（缺失由 run_export 的 count-vs-written 兜底）。
    iterators = []
    failed_shards = 0
    for db in shards_for(acc, chat):
        ctx_cm = None
        try:
            ctx_cm = open_readonly_db(db)
            conn = ctx_cm.__enter__()
            smap = _sender_map(conn)
            cur = conn.execute(
                f"SELECT local_id, server_id, local_type, create_time, "
                f"origin_source, real_sender_id, message_content, packed_info_data "
                f"FROM [{table}] ORDER BY create_time, local_id")
        except sqlite3.Error as e:
            if ctx_cm is not None:
                try:
                    ctx_cm.__exit__(type(e), e, None)
                except Exception:  # noqa: BLE001  关闭失败不影响主流程
                    pass
            failed_shards += 1
            logger.warn("export", f"[export] 流式读取分片失败，消息可能缺失: "
                                  f"{Path(db).name}: {e}")
            continue
        iterators.append(_shard_iter(cur, ctx_cm, smap))

    logger.detailed("export",
                    f"message_stream: shards={len(iterators)} "
                    f"failed={failed_shards} table={table}")

    if not iterators:
        return

    try:
        merged = heapq.merge(*iterators, key=lambda x: (x[0] or 0, x[1] or 0))
        for ts, local_id, (ltype, server_id, origin, rsid, content, packed,
                           smap) in merged:
            if start_ts and (ts or 0) < start_ts:
                continue
            if end_ts and (ts or 0) > end_ts:
                continue
            row = (local_id, server_id, ltype, ts, origin, rsid, content, packed,
                   smap)
            yield _enrich_row(row, names, my_base, self_ids, is_group, chat,
                              account, resolve_many=resolve_many)
    finally:
        for it in iterators:
            try:
                it.close()
            except Exception:  # noqa: BLE001  迭代器关闭清理
                pass


def _shard_iter(cursor, ctx_cm, smap):
    """分片迭代器：yield (ts, local_id, row_tuple)。

    row_tuple 第二元素是 server_id——P1 修复：此前 SELECT 取出了它却在
    这里丢弃，导致导出 platformMessageId 恒为空串、语音导出 svr_id 恒 0
    （voice.get_voice 少一条查询命中路径）。"""
    try:
        for row in cursor:
            local_id, server_id, ltype, ts, origin, rsid, content, packed = row
            yield (ts, local_id, (ltype, server_id, origin, rsid, content,
                                  packed, smap))
    finally:
        ctx_cm.__exit__(None, None, None)


# ── 增量写入器 ──────────────────────────────────────────────────

class IncrementalJSONWriter:
    """流式写 JSON：session 头 → 逐条换行写出 messages → 尾。内存 O(1)。

    每条消息独占一行（合法 JSON 数组，零额外内存），方便 Read/grep/按行定位。"""

    def __init__(self, path: Path, session: dict, exported_at: str | None = None):
        self.f = open(path, "w", encoding="utf-8", newline="\n")
        session_copy = {k: v for k, v in session.items() if k != "messages"}
        ts_str = exported_at or datetime.now().isoformat(timespec="seconds")
        head = json.dumps({"exportInfo": {"version": "1.0", "generator": "stories-in-wx",
                                          "exportedAt": ts_str},
                           "session": session_copy}, ensure_ascii=False)
        # 去掉末尾的 }，准备拼接 messages（首条前换行，便于按行检索）
        self.f.write(head[:-1] + ',"messages":[\n')
        self.first = True
        self.count = 0
        self.truncated = 0

    def write_msg(self, msg: dict):
        if not self.first:
            self.f.write(",\n")
        self.f.write(json.dumps(msg, ensure_ascii=False))
        self.first = False
        self.count += 1

    def close(self, session_extra: dict = None):
        if self.f is None:
            return
        try:
            self.f.write("\n]" if not self.first else "]")
            if session_extra:
                self.f.write("," + json.dumps(session_extra, ensure_ascii=False)[1:])
            self.f.write("}")
        finally:
            self.f.close()
            self.f = None


def _fmt_ts_label(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _normalize_export_time(exported_at: str | None) -> str:
    return (exported_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")).replace("T", " ")


class IncrementalTXTWriter:
    """流式写 TXT（支持单格式调用与多格式单遍扇出）。"""

    def __init__(self, path: Path, session: dict,
                 exported_at: str | None = None,
                 converted_at: str | None = None):
        self.f = open(path, "w", encoding="utf-8", newline="\n")
        self.f.write(f"聊天记录：{session['displayName']}（{session['type']}）\n")
        meta = (f"消息数：{session.get('messageCount') or '未知（流式导出）'}    "
                f"导出时间：{_normalize_export_time(exported_at)}")
        if converted_at:
            meta += f"    转换时间：{_normalize_export_time(converted_at)}"
        self.f.write(meta + "\n")
        self.f.write("=" * 60 + "\n\n")
        self.count = 0
        self.truncated = 0

    def write_msg(self, msg: dict):
        ts = _fmt_ts_label(msg["createTime"])
        body = clean_text_for_plain(msg["content"])
        media = f" [媒体: {msg['mediaFile']}]" if msg.get("mediaFile") else ""
        if msg.get("localType") in (10000, 10002):
            self.f.write(f"[{ts}] [系统] {body}{media}\n")
        else:
            who = "我" if msg["isSend"] else (msg.get("senderDisplayName") or "未知")
            self.f.write(f"[{ts}] {who}: {body}{media}\n")
        self.count += 1

    def close(self):
        if self.f is not None:
            self.f.close()
            self.f = None


class IncrementalCSVWriter:
    """流式写 CSV（支持单格式调用与多格式单遍扇出）。"""

    def __init__(self, path: Path):
        self.f = open(path, "w", encoding="utf-8-sig", newline="")
        self.w = csv.writer(self.f)
        self.w.writerow(["localId", "时间", "类型", "发送者", "是否自己", "内容", "媒体文件"])
        self.count = 0
        self.truncated = 0

    def write_msg(self, msg: dict):
        self.w.writerow([
            msg["localId"],
            datetime.fromtimestamp(msg["createTime"]).strftime("%Y-%m-%d %H:%M:%S"),
            safe_cell(msg["typeName"]), safe_cell(msg["senderDisplayName"]),
            msg["isSend"], safe_cell(msg["content"]),
            safe_cell(msg.get("mediaFile") or ""),
        ])
        self.count += 1

    def close(self):
        if self.f is not None:
            self.f.close()
            self.f = None


class IncrementalMDWriter:
    """流式写 Markdown（支持单格式调用与多格式单遍扇出）。"""

    def __init__(self, path: Path, session: dict,
                 exported_at: str | None = None,
                 converted_at: str | None = None,
                 members: list | None = None):
        self.f = open(path, "w", encoding="utf-8", newline="\n")
        self.f.write(f"# 聊天记录：{session['displayName']}\n\n")
        self.f.write(f"- 导出时间：{_normalize_export_time(exported_at)}\n")
        if converted_at:
            self.f.write(f"- 转换时间：{_normalize_export_time(converted_at)}\n")
        if not session.get("isGroup"):
            if session.get("lastSelfTimestamp"):
                self.f.write(f"- 我方最后发言：{_fmt_ts_label(session['lastSelfTimestamp'])}\n")
            if session.get("lastPeerTimestamp"):
                self.f.write(f"- 对方最后发言：{_fmt_ts_label(session['lastPeerTimestamp'])}\n")
        if members:
            self.f.write("\n<details><summary>参与者映射（当前显示名 ↔ wxid）</summary>\n\n")
            self.f.write("| 显示名 | username (wxid) |\n|---|---|\n")
            for mem in members:
                dn = clean_text_for_plain(mem.get("displayName") or mem.get("name") or "").replace("|", "\\|")
                un = clean_text_for_plain(mem.get("username") or mem.get("id") or "").replace("|", "\\|")
                if un:
                    self.f.write(f"| {dn} | `{un}` |\n")
            self.f.write("\n</details>\n")
        self.f.write("\n---\n\n")
        self.last_day = ""
        self.count = 0
        self.truncated = 0

    def write_msg(self, msg: dict):
        day = datetime.fromtimestamp(msg["createTime"]).strftime("%Y-%m-%d")
        if day != self.last_day:
            self.f.write(f"## {day}\n\n")
            self.last_day = day
        hms = datetime.fromtimestamp(msg["createTime"]).strftime("%H:%M:%S")
        body = clean_text_for_plain(msg["content"]).replace("\n", "  \n")
        if msg.get("mediaFile"):
            body += f"  \n[媒体文件]({msg['mediaFile']})"
        if msg.get("localType") in (10000, 10002):
            self.f.write(f"> [系统] `{hms}`：{body}\n\n")
        else:
            who = "我" if msg["isSend"] else (msg.get("senderDisplayName") or "未知")
            self.f.write(f"**{who}** `{hms}`：{body}\n\n")
        self.count += 1

    def close(self):
        if self.f is not None:
            self.f.close()
            self.f = None


def _run_stream_writer(w, msg_iter, progress=None) -> int:
    try:
        for msg in msg_iter:
            w.write_msg(msg)
            if w.count % 500 == 0 and progress:
                progress(0, f"已写入 {w.count} 条…")
    finally:
        w.close()
    return w.count


def stream_export_json(path: Path, session: dict, msg_iter, progress=None):
    """流式导出 JSON。返回消息数。"""
    return _run_stream_writer(IncrementalJSONWriter(path, session), msg_iter, progress)


def stream_export_txt(path: Path, session: dict, msg_iter, progress=None):
    """流式导出 TXT。"""
    return _run_stream_writer(IncrementalTXTWriter(path, session), msg_iter, progress)


def stream_export_csv(path: Path, msg_iter, progress=None):
    """流式导出 CSV。

    P3-8：CSV 不再截断内容（旧实现截 2000 字）。CSV 标准没有单元格长度限制，
    截断只会静默丢消息正文；需要限制长度的格式（HTML/SQLite/XLSX）各自
    用命名常量并在 manifest["truncated"] 里留痕。"""
    return _run_stream_writer(IncrementalCSVWriter(path), msg_iter, progress)


def stream_export_md(path: Path, session: dict, msg_iter, progress=None,
                     exported_at: str | None = None,
                     converted_at: str | None = None,
                     members: list | None = None):
    """流式导出 Markdown。"""
    return _run_stream_writer(
        IncrementalMDWriter(path, session, exported_at=exported_at,
                            converted_at=converted_at, members=members),
        msg_iter, progress)
