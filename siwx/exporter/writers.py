"""增量导出格式写入器：HTML / TOML / SQLite / XLSX 及分批写入入口。"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from siwx import logger
from siwx.export_stream import safe_cell

from .common import (
    GENERATOR,
    HTML_RAW_CONTENT_LIMIT,
    SQLITE_RAW_CONTENT_LIMIT,
    XLSX_CELL_LIMIT,
)
from .metadata import _attach_media


class IncrementalHTMLWriter:
    """HTML 真流式写入器（支持单格式与多格式单遍扇出）。"""

    def __init__(self, path: Path, session: dict | None, senders, avatar_map: dict,
                 *, names: dict | None = None, chat: str = "", display: str | None = None,
                 account: str = "", template=None, media_enabled: bool = True,
                 exported_at: str | None = None):
        from siwx.html_template import stream_html_head
        from siwx import wx_faces, wx_maps
        self._wx_faces = wx_faces
        self._wx_maps = wx_maps
        self.template = template
        self.media_enabled = media_enabled
        if session is None:
            names = names or {}
            session = {"wxid": chat,
                       "displayName": display or names.get(chat, chat) or chat,
                       "isGroup": chat.endswith("@chatroom"),
                       "firstTimestamp": 0, "lastTimestamp": 0,
                       "ownerId": account, "messageCount": 0}
        self.session = session
        members = [{"id": un, "name": (names or {}).get(un, un) or un,
                    "avatar": avatar_map.get(un, "")}
                   for un in sorted(senders or ())]
        self.f = open(path, "w", encoding="utf-8", newline="\n")
        stream_html_head(self.f, session, members, avatar_map,
                         template=template, exported_at=exported_at)
        self.count = 0
        self.truncated = 0
        self.truncated_ids: list = []
        self.faces_used: set = set()
        self.map_keys: set = set()

    def write_msg(self, msg: dict) -> None:
        from siwx.html_template import stream_html_msg
        self.faces_used |= self._wx_faces.used_from_message(msg)
        self.map_keys |= self._wx_maps.used_from_message(msg)
        if len(msg.get("rawContent") or "") > HTML_RAW_CONTENT_LIMIT:
            self.truncated += 1
            if len(self.truncated_ids) < 200 and msg.get("localId") is not None:
                self.truncated_ids.append(msg["localId"])
        stream_html_msg(self.f, msg, first=(self.count == 0))
        self.count += 1
        if self.count % 500 == 0:
            self.f.flush()

    def close(self) -> None:
        if self.f is None:
            return
        from siwx.html_template import stream_html_tail
        try:
            stream_html_tail(self.f, self.count, self.session["displayName"],
                             faces=self._wx_faces.datauris(self.faces_used),
                             maps=self._wx_maps.datauris(self.map_keys),
                             template=self.template,
                             media_enabled=self.media_enabled)
        finally:
            self.f.close()
            self.f = None
        if self.truncated:
            logger.detailed("html",
                            f"HTML rawContent截断(>{HTML_RAW_CONTENT_LIMIT}字) "
                            f"{self.truncated}/{self.count} 条", ring=False)


class IncrementalTOMLWriter:
    """流式 TOML 写入器。"""

    def __init__(self, path: Path, session: dict):
        header = ["[exportInfo]", f'version = {_toml_value("1.0")}',
                  f'generator = {_toml_value(GENERATOR)}',
                  f'exportedAt = {_toml_value(int(time.time()))}',
                  "", "[session]"]
        for k, v in session.items():
            if not isinstance(v, dict):
                header.append(f'{k} = {_toml_value(v)}')
        header.append("")
        self.f = open(path, "w", encoding="utf-8")
        self.f.write("\n".join(header))
        self.f.write("\n")
        self.count = 0
        self.truncated = 0

    def write_msg(self, msg: dict) -> None:
        self.count += 1
        block = ["[[messages]]",
                 f"localId = {_toml_value(msg['localId'])}",
                 f"createTime = {_toml_value(datetime.fromtimestamp(msg['createTime']).strftime('%Y-%m-%d %H:%M:%S'))}",
                 f"type = {_toml_value(msg['typeName'])}",
                 f"sender = {_toml_value(msg['senderDisplayName'])}",
                 f"isSend = {_toml_value(msg['isSend'])}",
                 f"content = {_toml_value(msg['content'])}"]
        if msg.get("mediaFile"):
            block.append(f"mediaFile = {_toml_value(msg['mediaFile'])}")
        block.append("")
        self.f.write("\n".join(block))
        self.f.write("\n")

    def close(self) -> None:
        if self.f is not None:
            self.f.close()
            self.f = None


class IncrementalSQLiteWriter:
    """流式批量 SQLite 写入器：PRAGMA synchronous=OFF + 1000 条 executemany 批插入。"""

    _BATCH_SIZE = 1000

    def __init__(self, path: Path, session: dict):
        if path.exists():
            path.unlink()
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA synchronous = OFF")
        self.conn.execute("PRAGMA journal_mode = MEMORY")
        self.conn.executescript("""
            CREATE TABLE session (wxid TEXT, nickname TEXT, type TEXT, isGroup INTEGER,
                messageCount INTEGER, firstTimestamp INTEGER, lastTimestamp INTEGER);
            CREATE TABLE messages (localId INTEGER, createTime INTEGER, formattedTime TEXT,
                localType INTEGER, typeName TEXT, isSend INTEGER, senderUsername TEXT,
                senderDisplayName TEXT, content TEXT, rawContent TEXT, mediaFile TEXT);
            CREATE INDEX msg_idx ON messages(createTime);
        """)
        self.conn.execute("INSERT INTO session VALUES (?,?,?,?,?,?,?)",
                          (session["wxid"], session.get("nickname", ""), session["type"],
                           session["isGroup"], session["messageCount"],
                           session["firstTimestamp"], session["lastTimestamp"]))
        self.conn.commit()
        self.buf: list = []
        self.count = 0
        self.truncated = 0

    def _flush(self) -> None:
        if not self.buf:
            return
        self.conn.executemany(
            "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)", self.buf)
        self.conn.commit()
        self.buf.clear()

    def write_msg(self, msg: dict) -> None:
        self.count += 1
        raw = msg.get("rawContent") or ""
        if len(raw) > SQLITE_RAW_CONTENT_LIMIT:
            self.truncated += 1
        self.buf.append((
            msg["localId"], msg["createTime"],
            datetime.fromtimestamp(msg["createTime"]).strftime("%Y-%m-%d %H:%M:%S"),
            msg["localType"], msg["typeName"], msg["isSend"],
            msg["senderUsername"], msg["senderDisplayName"],
            msg["content"], raw[:SQLITE_RAW_CONTENT_LIMIT],
            msg.get("mediaFile"),
        ))
        if len(self.buf) >= self._BATCH_SIZE:
            self._flush()

    def close(self) -> None:
        if self.conn is None:
            return
        try:
            self._flush()
        finally:
            self.conn.close()
            self.conn = None
        if self.truncated:
            logger.detailed("export",
                            f"SQLite rawContent截断(>{SQLITE_RAW_CONTENT_LIMIT}字) "
                            f"{self.truncated}/{self.count} 条", ring=False)


class IncrementalXLSXWriter:
    """流式 write_only XLSX 写入器。"""

    def __init__(self, path: Path):
        from openpyxl import Workbook
        self.path = path
        self.wb = Workbook(write_only=True)
        self.ws = self.wb.create_sheet("聊天记录")
        self.ws.append(["localId", "时间", "类型", "发送者", "是否自己", "内容", "媒体文件"])
        self.count = 0
        self.truncated = 0

    def write_msg(self, msg: dict) -> None:
        self.count += 1
        if len(msg["content"]) > XLSX_CELL_LIMIT:
            self.truncated += 1
        self.ws.append([
            msg["localId"],
            datetime.fromtimestamp(msg["createTime"]).strftime("%Y-%m-%d %H:%M:%S"),
            safe_cell(msg["typeName"]), safe_cell(msg["senderDisplayName"]),
            "是" if msg["isSend"] else "否",
            safe_cell(msg["content"][:XLSX_CELL_LIMIT]),
            safe_cell(msg.get("mediaFile") or ""),
        ])

    def close(self) -> None:
        if self.wb is None:
            return
        try:
            self.wb.save(self.path)
        finally:
            self.wb = None
        if self.truncated:
            logger.detailed("export",
                            f"XLSX内容截断(>{XLSX_CELL_LIMIT}字) {self.truncated}/{self.count} 条，"
                            f"换 JSON/HTML 格式可得全文", ring=False)


def _write_html_streaming(path, acc_dir, chat, start_ts, end_ts, account,
                          names, media_map, avatar_map, progress=None,
                          display=None, stats=None, session=None, senders=None,
                          template=None, media_enabled=True, want_messages=True):
    """HTML 真流式导出（单格式入口，委托 IncrementalHTMLWriter）。"""
    from siwx import exporter as _exporter

    w = IncrementalHTMLWriter(
        path, session, senders, avatar_map,
        names=names, chat=chat, display=display, account=account,
        template=template, media_enabled=media_enabled)
    try:
        msgs = (_exporter.message_stream(acc_dir, chat, start_ts, end_ts, account, names)
                if want_messages else ())
        for msg in msgs:
            _attach_media(msg, media_map)
            if stats:
                stats.observe(msg)
            w.write_msg(msg)
            if w.count % 500 == 0 and progress:
                progress(0, f"已写出 {w.count} 条…")
    finally:
        w.close()
    if stats:
        stats.truncated = w.truncated
    logger.detailed(
        "html",
        f"HTML写出: msgs={w.count} media={stats.media_attached if stats else 0} "
        f"quote_fail={stats.quote_fail if stats else 0} "
        f"fallback_labels={stats.fallback_labels if stats else 0} "
        f"type_counts={stats.type_counts if stats else {}}")
    return w.count


def _write_batch(path, fmt, session, acc_dir, chat, start_ts, end_ts, account, names,
                 media_map, progress=None, stats=None, want_messages=True):
    """TOML/SQLite/XLSX 流式分批写入。"""
    if fmt == "toml":
        return _write_toml_batch(
            path, session, acc_dir, chat, start_ts, end_ts, account, names,
            media_map, progress, stats, want_messages)
    if fmt == "sqlite":
        return _write_sqlite_batch(
            path, session, acc_dir, chat, start_ts, end_ts, account, names,
            media_map, progress, stats, want_messages)
    if fmt == "xlsx":
        return _write_xlsx_batch(
            path, acc_dir, chat, start_ts, end_ts, account, names,
            media_map, progress, stats, want_messages)
    raise ValueError(f"未知格式: {fmt}")


def _toml_value(v) -> str:
    """TOML 标量序列化。

    TOML 只接受小写 ``true``/``false``，Python 的 ``str(True)`` 会拼出
    ``isGroup = True`` 让 ``tomllib`` 直接报错；数值原样输出；字符串走
    ``json.dumps``（JSON 字符串转义是 TOML basic string 的子集）；
    TOML 没有 null，None 退化为空字符串。调用方仍需跳过 dict 等复合值。
    """
    if v is None:
        return '""'
    if isinstance(v, bool):          # 必须在 int 之前：bool 是 int 的子类
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(str(v), ensure_ascii=False)


def _feed_incremental_writer(w, acc_dir, chat, start_ts, end_ts, account, names,
                             media_map, progress, stats, want_messages) -> int:
    from siwx import exporter as _exporter

    try:
        msgs = (_exporter.message_stream(acc_dir, chat, start_ts, end_ts, account, names)
                if want_messages else ())
        for msg in msgs:
            _attach_media(msg, media_map)
            if stats:
                stats.observe(msg)
            w.write_msg(msg)
            if w.count % 500 == 0 and progress:
                progress(0, f"已写入 {w.count} 条…")
    finally:
        w.close()
    if stats:
        stats.truncated = w.truncated
    return w.count


def _write_toml_batch(path, session, acc_dir, chat, start_ts, end_ts, account, names, media_map, progress, stats=None, want_messages=True):
    return _feed_incremental_writer(
        IncrementalTOMLWriter(path, session),
        acc_dir, chat, start_ts, end_ts, account, names,
        media_map, progress, stats, want_messages)


def _write_sqlite_batch(path, session, acc_dir, chat, start_ts, end_ts, account, names, media_map, progress, stats=None, want_messages=True):
    return _feed_incremental_writer(
        IncrementalSQLiteWriter(path, session),
        acc_dir, chat, start_ts, end_ts, account, names,
        media_map, progress, stats, want_messages)


def _write_xlsx_batch(path, acc_dir, chat, start_ts, end_ts, account, names, media_map, progress, stats=None, want_messages=True):
    return _feed_incremental_writer(
        IncrementalXLSXWriter(path),
        acc_dir, chat, start_ts, end_ts, account, names,
        media_map, progress, stats, want_messages)
