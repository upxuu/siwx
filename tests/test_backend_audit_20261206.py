"""后端审计优化（docs/archive/backend-audit-2026-12-06.md，P0–P3）回归测试。

覆盖：缓存失效/有界锁、统一 TaskSlot、原子写与 paths 收敛、核心层解耦、
导出增量写入器与单遍多格式扇出、SQLite 只读封装与查询合并、日志/任务
增量游标、解析/查询复用与跨平台条件、死代码清理。

全部使用合成临时数据与占位符（wxid_example_01 / wxid_example_02 等），
不读取真实聊天库或用户配置。
"""
from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from tests._base import ROOT, IsolatedRootCase

ACCOUNT = "wxid_example_01"
CHAT = "wxid_example_02"
ROOM = "123456789@chatroom"
TS = 1_700_000_000


# ── 合成数据构造 ────────────────────────────────────────────────

def _msg_table(chat: str) -> str:
    return "Msg_" + hashlib.md5(chat.encode()).hexdigest()


def _create_shard(path: Path, chat: str, rows):
    """建一个含 Msg_ 表 + Name2Id 的合成分片。

    rows 每项：(local_id, local_type, create_time, origin_source, content[, packed])
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    table = _msg_table(chat)
    conn.execute(
        f"CREATE TABLE [{table}] ("
        "local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, "
        "create_time INTEGER, origin_source INTEGER, real_sender_id INTEGER, "
        "message_content BLOB, packed_info_data BLOB)")
    conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (chat,))
    for row in rows:
        local_id, ltype, ts, origin, content = row[:5]
        packed = row[5] if len(row) > 5 else None
        if isinstance(content, str):
            content = content.encode("utf-8")
        conn.execute(
            f"INSERT INTO [{table}] VALUES (?,?,?,?,?,?,?,?)",
            (local_id, 1000 + local_id, ltype, ts, origin, 1, content, packed))
    conn.commit()
    conn.close()
    return table


def _make_account(tmp: Path, account: str = ACCOUNT, chat: str = CHAT,
                  shards=None) -> Path:
    """构造最小可用解密产物目录（output/<account>/）。"""
    if shards is None:
        shards = [[(1, 1, TS, 0, "example message")]]
    acc = tmp / "output" / account
    msg_dir = acc / "message"
    for i, rows in enumerate(shards):
        _create_shard(msg_dir / f"message_{i}.db", chat, rows)

    contact_db = acc / "contact" / "contact.db"
    contact_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(contact_db)
    conn.execute(
        "CREATE TABLE contact (username TEXT, remark TEXT, nick_name TEXT, "
        "alias TEXT, verify_flag INTEGER DEFAULT 0)")
    conn.execute(
        "INSERT INTO contact (username, remark, nick_name, alias) VALUES (?,?,?,?)",
        (chat, "示例联系人", "", ""))
    conn.execute(
        "INSERT INTO contact (username, remark, nick_name, alias) VALUES (?,?,?,?)",
        (account, "示例本人", "", ""))
    conn.commit()
    conn.close()

    session_db = acc / "session" / "session.db"
    session_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(session_db)
    conn.execute(
        "CREATE TABLE SessionTable (username TEXT, summary TEXT, "
        "sort_timestamp INTEGER)")
    conn.execute("INSERT INTO SessionTable VALUES (?,?,?)",
                 (chat, "你好", TS + 10))
    # 幽灵会话（无摘要无时间）应被 list_sessions 过滤
    conn.execute("INSERT INTO SessionTable VALUES (?,?,?)",
                 ("brandsessionholder", "", 0))
    conn.commit()
    conn.close()
    return acc


def _export_msg(local_id: int = 1, content: str = "hello",
                ts: int = TS, *, sender: str = ACCOUNT, is_send: int = 1,
                raw: str | None = None) -> dict:
    return {
        "localId": local_id,
        "createTime": ts,
        "localType": 1,
        "typeName": "文本",
        "senderUsername": sender,
        "senderDisplayName": "示例联系人",
        "isSend": is_send,
        "content": content,
        "rawContent": content if raw is None else raw,
        "mediaFile": "",
        "kind": "text",
    }


# ── P0：缓存正确性、并发锁、TaskSlot 与路径 ─────────────────────

class TestP0CacheAndPaths(IsolatedRootCase):

    def test_backup_index_invalidation_and_ttl_refresh(self):
        from siwx import media
        backup_root = self.tmp / "backup"
        sub = backup_root / "images"
        sub.mkdir(parents=True)
        md5_a = "a" * 32
        md5_b = "b" * 32
        md5_c = "c" * 32
        file_a = sub / f"{md5_a}_0.jpg"
        file_a.write_bytes(b"a")

        idx = media._backup_index_for(backup_root)
        self.assertEqual(idx.get(md5_a), [file_a])

        media.invalidate_backup_index(backup_root)
        self.assertNotIn(str(backup_root), media._BACKUP_INDEX)
        file_a.unlink()
        file_b = sub / f"{md5_b}_0.jpg"
        file_b.write_bytes(b"b")
        idx = media._backup_index_for(backup_root)
        self.assertIn(md5_b, idx)
        self.assertNotIn(md5_a, idx)

        # 缓存时间戳超过 TTL 时重建（不依赖显式失效）
        key = str(backup_root)
        sig, _ts, old_idx = media._BACKUP_INDEX[key]
        media._BACKUP_INDEX[key] = (
            sig, time.monotonic() - media._BACKUP_INDEX_TTL - 1, old_idx)
        file_c = sub / f"{md5_c}_0.jpg"
        file_c.write_bytes(b"c")
        idx = media._backup_index_for(backup_root)
        self.assertIn(md5_c, idx)

        media.invalidate_backup_index()
        self.assertEqual(media._BACKUP_INDEX, {})

    def test_chat_store_cache_bounds_and_stale_sig_cleanup(self):
        from siwx import chat_store
        missing_acc = self.tmp / "missing_account"
        with mock.patch.object(chat_store, "_CONTACT_EXISTS_MAX", 3):
            chat_store._CONTACT_EXISTS_CACHE.clear()
            for i in range(5):
                self.assertFalse(
                    chat_store._contact_exists(missing_acc, f"wxid_example_0{i}"))
            self.assertEqual(len(chat_store._CONTACT_EXISTS_CACHE), 3)
            self.assertNotIn((str(missing_acc), "wxid_example_00"),
                             chat_store._CONTACT_EXISTS_CACHE)
            self.assertIn((str(missing_acc), "wxid_example_04"),
                          chat_store._CONTACT_EXISTS_CACHE)

        with mock.patch.object(chat_store, "_CONTACT_CACHE_MAX", 2):
            chat_store._CONTACT_CACHE.clear()
            chat_store._contact_cache_put("/x", ("/x", "all"), (1, 1), {"a": "A"})
            chat_store._contact_cache_put("/x", ("/x", ("a",)), (1, 1), {"a": "A"})
            chat_store._contact_cache_put("/y", ("/y", "all"), (2, 2), {"b": "B"})
            self.assertEqual(len(chat_store._CONTACT_CACHE), 2)
            # 同库新签名写入时清理旧签名条目，且仍保持上限
            chat_store._contact_cache_put("/x", ("/x", "all"), (3, 3), {"a": "A2"})
            self.assertEqual(len(chat_store._CONTACT_CACHE), 2)
            for key, value in chat_store._CONTACT_CACHE.items():
                if key[0] == "/x":
                    self.assertEqual(value[0], (3, 3))
            self.assertIn(("/y", "all"), chat_store._CONTACT_CACHE)

    def test_media_cache_roots_copy_on_write(self):
        from siwx import media
        data_root = self.tmp / "wx_data"
        cache_dir = data_root / "cache"
        cache_dir.mkdir(parents=True)
        with mock.patch("siwx.discover.find_wechat_data_dirs",
                        return_value=[(ACCOUNT, data_root / "db_storage")]):
            media._CACHE_ROOTS_MEMO.clear()
            first = media._wechat_cache_roots(ACCOUNT)
            self.assertEqual(first, [cache_dir])
            first.append(Path("/tampered"))
            second = media._wechat_cache_roots(ACCOUNT)
            self.assertEqual(second, [cache_dir])

    def test_atomic_write_json_thread_safe_and_cleanup(self):
        from siwx import paths
        target = self.tmp / "cfg" / "data.json"
        lock = threading.Lock()
        errors = []

        def worker(n: int):
            try:
                for i in range(10):
                    paths.atomic_write_json(
                        target, {"worker": n, "i": i, "payload": "x" * 200},
                        lock=lock)
            except Exception as e:  # noqa: BLE001 测试收集线程错误
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        data = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"worker", "i", "payload"})
        self.assertEqual(list(target.parent.glob("*.tmp")), [])

    def test_paths_data_dir_convergence_and_auto_sync_migration(self):
        from siwx import api_settings, mcp_server, paths
        from siwx.plugins import loader
        from siwx.plugins import config as plugin_config

        data_dir = self.tmp / "data"
        self.assertEqual(paths.data_dir(), data_dir)
        self.assertEqual(api_settings._auto_sync_file(), data_dir / "auto_sync.json")
        self.assertEqual(mcp_server.config_path(), data_dir / "mcp_config.json")
        self.assertEqual(loader.plugins_root(), data_dir / "plugins")
        self.assertEqual(plugin_config.config_root(), data_dir / "plugin_config")

        legacy = api_settings._legacy_auto_sync_file()
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text(json.dumps({"enabled": True, "interval_minutes": 45}),
                          encoding="utf-8")
        loaded = api_settings.load_auto_sync()
        self.assertTrue(loaded["enabled"])
        self.assertEqual(loaded["interval_minutes"], 45)
        saved = api_settings.save_auto_sync({"interval_minutes": 15})
        self.assertEqual(saved["interval_minutes"], 15)
        self.assertTrue(api_settings._auto_sync_file().is_file())
        self.assertEqual(api_settings._auto_sync_file().parent, data_dir)

        mcp_server.update_config_tools({"list_sessions": False})
        self.assertFalse(mcp_server.tool_enabled("list_sessions"))
        self.assertEqual(mcp_server.load_config()["tools"],
                         {"list_sessions": False})

        plugin_config.save("demo_plug", {"flag": True})
        cfg_path = plugin_config.config_path("demo_plug")
        self.assertTrue(cfg_path.is_file())
        self.assertEqual(cfg_path.parent, data_dir / "plugin_config")


class TestP0TaskSlotAndApi(IsolatedRootCase):

    def test_task_slot_ring_since_masking_and_cancel(self):
        from siwx.task_slot import TaskSlot
        slot = TaskSlot(
            {"running": False, "done": False, "ok": False, "mode": None,
             "logs": [], "progress": {"pct": 0, "msg": ""}},
            max_logs=5, trim_batch=2)
        acquired, busy = slot.try_acquire({"mode": "sync"})
        self.assertTrue(acquired)
        self.assertEqual(busy, "")
        self.assertTrue(slot.state["running"])
        self.assertEqual(slot.state["mode"], "sync")

        acquired2, running_mode = slot.try_acquire({"mode": "export"})
        self.assertFalse(acquired2)
        self.assertEqual(running_mode, "sync")

        for i in range(6):
            slot.append_log([i, f"line{i}"])
        self.assertEqual(len(slot.state["logs"]), 4)
        self.assertEqual(slot._trimmed, 2)

        snap = slot.snapshot(lambda s: "m:" + s, since=4)
        self.assertEqual([x[1] for x in snap["logs"]], ["m:line4", "m:line5"])
        self.assertEqual(snap["next_since"], 6)
        self.assertEqual(len(slot.snapshot(lambda s: s, since=0)["logs"]), 4)

        mask_calls = []

        def mask(s: str) -> str:
            mask_calls.append(s)
            return s.upper()

        # 当前仍 running → 先结束再验证新版掩码缓存与取消语义
        accepted, reason, job_mode = slot.request_cancel(mode="export")
        self.assertFalse(accepted)
        self.assertEqual(reason, "mismatch")
        self.assertEqual(job_mode, "sync")
        accepted, reason, _mode = slot.request_cancel(mode="sync")
        self.assertTrue(accepted)
        self.assertEqual(reason, "")
        self.assertTrue(slot.cancel_event.is_set())
        slot.finish(ok=True)
        self.assertFalse(slot.state["running"])
        self.assertTrue(slot.state["done"])
        self.assertTrue(slot.state["ok"])
        self.assertFalse(slot.cancel_event.is_set())

        accepted, reason, _mode = slot.request_cancel()
        self.assertFalse(accepted)
        self.assertEqual(reason, "not_running")

        slot.try_acquire()
        slot.append_log([1, "abc"])
        slot.append_log([2, "abc"])
        first = slot.snapshot(mask)
        second = slot.snapshot(mask)
        self.assertEqual([x[1] for x in first["logs"]], ["ABC", "ABC"])
        self.assertEqual([x[1] for x in second["logs"]], ["ABC", "ABC"])
        self.assertEqual(mask_calls, ["abc"])

    def test_backup_api_uses_task_slots_and_masks_status(self):
        from siwx import api_backup, api_media_backup, server
        from siwx.task_slot import TaskSlot
        self.assertIsInstance(api_media_backup.BACKUP_SLOT, TaskSlot)
        self.assertIsInstance(api_backup.BACKUP_SLOT, TaskSlot)
        self.assertIsInstance(api_backup.RESTORE_SLOT, TaskSlot)
        self.assertIs(api_media_backup._backup_job,
                      api_media_backup.BACKUP_SLOT.state)

        fresh = TaskSlot(
            {"running": False, "done": False, "ok": False, "account": None,
             "out_dir": None, "logs": [], "report": None, "error": None},
            max_logs=10, trim_batch=2)
        fresh.try_acquire({"account": ACCOUNT, "out_dir": str(self.tmp)})
        fresh.append_log("token=example-secret")
        client = server.app.test_client()
        with mock.patch.object(api_media_backup, "BACKUP_SLOT", fresh), \
             mock.patch.object(api_media_backup.log, "desensitize_msg",
                               side_effect=lambda s: "MASKED"):
            body = client.get("/api/media/backup/status").get_json()
            self.assertTrue(body["running"])
            self.assertEqual(body["logs"], ["MASKED"])
            cancel = client.post("/api/media/backup/cancel")
            self.assertEqual(cancel.status_code, 200)
            self.assertTrue(cancel.get_json()["cancelling"])
            self.assertTrue(fresh.cancel_event.is_set())
            again = client.post("/api/media/backup/cancel")
            # 重复取消在任务仍 running 时也接受；finish 后才 409
            fresh.finish()
            stopped = client.post("/api/media/backup/cancel")
            self.assertEqual(stopped.status_code, 409)
            self.assertEqual(again.status_code, 200)


# ── P1：解耦、状态缓存、共享进程池与单遍扇出 ────────────────────

class TestP1DecouplingAndExport(IsolatedRootCase):

    def test_core_modules_do_not_pull_flask_or_api_chat(self):
        script = (
            "import sys\n"
            "import siwx.exporter, siwx.export_stream, siwx.mcp_server, "
            "siwx.media_worker, siwx.jobs\n"
            "assert 'flask' not in sys.modules, 'flask imported by core layer'\n"
            "assert 'siwx.api_chat' not in sys.modules, 'api_chat imported'\n"
            "import siwx.api_sns\n"
            "assert 'siwx.api_chat' not in sys.modules, 'api_sns pulls api_chat'\n"
            "print('ok')\n"
        )
        env = os.environ.copy()
        env["SIWX_ROOT"] = str(self.tmp)
        env["SIWX_DATA_DIR"] = str(self.tmp / "data")
        env["SIWX_NO_PLUGINS"] = "1"
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.run(
            [sys.executable, "-c", script], cwd=str(ROOT), env=env,
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0,
                         f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("ok", proc.stdout)

    def test_status_snapshot_ttl_cache(self):
        from siwx import app_factory
        cache = {"ts": 0.0, "value": None}
        calls = []

        def scanner():
            calls.append(1)
            return {"accounts": [{"wxid": ACCOUNT}], "stored_salts": 0,
                    "conflicts": []}

        with mock.patch.object(app_factory, "_STATUS_SCAN_TTL", 60.0):
            first = app_factory.get_status_snapshot(cache_dict=cache, scanner=scanner)
            second = app_factory.get_status_snapshot(cache_dict=cache, scanner=scanner)
            self.assertIs(first, second)
            self.assertEqual(len(calls), 1)
            cache["ts"] = time.monotonic() - 120
            third = app_factory.get_status_snapshot(cache_dict=cache, scanner=scanner)
            self.assertEqual(len(calls), 2)
            self.assertEqual(third["accounts"][0]["wxid"], ACCOUNT)

    def test_shared_pool_reuses_single_pool_across_calls(self):
        from siwx import exporter
        created = []

        class FakePool:
            def __init__(self, n):
                self.n = n
                self.closed = 0
                self.terminated = 0
                self.joined = 0
                created.append(self)

            def close(self):
                self.closed += 1

            def terminate(self):
                self.terminated += 1

            def join(self):
                self.joined += 1

        shared = exporter._SharedPool(max_workers=4)
        with mock.patch("multiprocessing.Pool", FakePool), \
             mock.patch("os.cpu_count", return_value=4):
            self.assertIsNone(shared.get(1))
            p1 = shared.get(3)
            p2 = shared.get(2)
            self.assertIs(p1, p2)
            self.assertEqual(len(created), 1)
            shared.close()
            self.assertIsNone(shared._pool)
            self.assertEqual((p1.closed, p1.joined), (1, 1))
            p3 = shared.get(2)
            self.assertIsNot(p3, p1)
            shared.terminate()
            self.assertIsNone(shared._pool)
            self.assertEqual((p3.terminated, p3.joined), (1, 1))

    def test_run_export_multi_format_single_stream_fanout(self):
        from siwx import exporter
        acc = _make_account(self.tmp, shards=[[
            (1, 1, TS, 0, "first message"),
            (2, 1, TS + 1, 1, "second message"),
        ]])
        real_stream = exporter.message_stream
        stream_calls = []

        def spy_stream(*args, **kwargs):
            stream_calls.append(1)
            yield from real_stream(*args, **kwargs)

        with mock.patch.object(exporter, "message_stream", new=spy_stream):
            res = exporter.run_export(
                acc, ACCOUNT, CHAT, "示例会话",
                ["json", "txt", "csv", "markdown"],
                want_messages=True, want_media=False, want_voice=False,
                want_avatars=False, export_root=self.tmp / "exports",
                pack="none", folder_name="fanout", progress=lambda *_: None)
        # 元数据扫描 1 遍 + 多格式共享同一次扇出 = 2 遍（不是 1+4 遍）
        self.assertEqual(len(stream_calls), 2)
        self.assertEqual(res["message_count"], 2)
        self.assertEqual(len(res["files"]), 4)
        for f in res["files"]:
            self.assertTrue(Path(f).is_file(), f)
        json_file = next(p for p in map(Path, res["files"]) if p.suffix == ".json")
        payload = json.loads(json_file.read_text(encoding="utf-8"))
        self.assertEqual(len(payload["messages"]), 2)
        self.assertEqual(payload["messages"][0]["content"], "first message")

    def test_incremental_stream_writers(self):
        from siwx.export_stream import (
            IncrementalCSVWriter, IncrementalJSONWriter, IncrementalMDWriter,
            IncrementalTXTWriter,
        )
        session = {"displayName": "示例会话", "type": "私聊",
                   "wxid": CHAT, "messageCount": 2}
        msg1 = _export_msg(1, "第一条", TS, sender=CHAT, is_send=0)
        msg2 = _export_msg(2, "第二条\n换行", TS + 1, sender=ACCOUNT, is_send=1)
        out = self.tmp / "writers"
        out.mkdir()

        txt = out / "chat.txt"
        w = IncrementalTXTWriter(txt, session)
        w.write_msg(msg1)
        w.write_msg(msg2)
        w.close()
        self.assertEqual(w.count, 2)
        self.assertIn("第一条", txt.read_text(encoding="utf-8"))

        csv_path = out / "chat.csv"
        w = IncrementalCSVWriter(csv_path)
        w.write_msg(msg1)
        w.write_msg(msg2)
        w.close()
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1][5], "第一条")

        md = out / "chat.md"
        w = IncrementalMDWriter(md, session)
        w.write_msg(msg1)
        w.write_msg(msg2)
        w.close()
        md_text = md.read_text(encoding="utf-8")
        self.assertIn("## ", md_text)
        self.assertIn("第一条", md_text)

        js = out / "chat.json"
        w = IncrementalJSONWriter(js, session)
        w.write_msg(msg1)
        w.write_msg(msg2)
        w.close()
        data = json.loads(js.read_text(encoding="utf-8"))
        self.assertEqual(len(data["messages"]), 2)

    def test_incremental_exporter_writers_and_sqlite_batch(self):
        from siwx import exporter
        session = {
            "wxid": CHAT, "nickname": "示例联系人", "displayName": "示例会话",
            "type": "私聊", "isGroup": False, "messageCount": 1,
            "firstTimestamp": TS, "lastTimestamp": TS, "ownerId": ACCOUNT,
        }
        out = self.tmp / "exporter_writers"
        out.mkdir()
        msg = _export_msg(1, "hello", TS)

        toml_path = out / "chat.toml"
        w = exporter.IncrementalTOMLWriter(toml_path, session)
        w.write_msg(msg)
        w.close()
        toml_text = toml_path.read_text(encoding="utf-8")
        self.assertIn("[[messages]]", toml_text)
        self.assertIn("isGroup = false", toml_text)
        self.assertIn("isSend = 1", toml_text)

        sqlite_path = out / "chat.db"
        w = exporter.IncrementalSQLiteWriter(sqlite_path, session)
        for i in range(1, 1006):
            w.write_msg(_export_msg(i, f"m{i}", TS + i))
        w.write_msg(_export_msg(2000, "big", TS + 2000, raw="r" * 8001))
        w.close()
        self.assertEqual(w.count, 1006)
        self.assertEqual(w.truncated, 1)
        conn = sqlite3.connect(sqlite_path)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1006)
            self.assertEqual(
                conn.execute("SELECT messageCount FROM session").fetchone()[0], 1)
            raw_len = conn.execute(
                "SELECT length(rawContent) FROM messages WHERE localId=2000"
            ).fetchone()[0]
            self.assertEqual(raw_len, exporter.SQLITE_RAW_CONTENT_LIMIT)
        finally:
            conn.close()

        html_path = out / "chat.html"
        w = exporter.IncrementalHTMLWriter(
            html_path, None, [], {}, names={CHAT: "示例联系人"},
            chat=CHAT, display="示例会话", account=ACCOUNT)
        w.write_msg({**msg, "senderUsername": CHAT, "senderDisplayName": "示例联系人",
                     "isSend": 0, "rawContent": "r" * 8001})
        w.close()
        self.assertEqual(w.count, 1)
        self.assertEqual(w.truncated, 1)
        html_text = html_path.read_text(encoding="utf-8")
        self.assertIn("示例会话", html_text)
        self.assertIn("</html>", html_text.lower())

        if importlib.util.find_spec("openpyxl") is None:
            return
        xlsx_path = out / "chat.xlsx"
        w = exporter.IncrementalXLSXWriter(xlsx_path)
        w.write_msg(_export_msg(1, "x" * (exporter.XLSX_CELL_LIMIT + 1)))
        w.close()
        self.assertEqual(w.count, 1)
        self.assertEqual(w.truncated, 1)
        self.assertGreater(xlsx_path.stat().st_size, 0)


# ── P2：只读连接、查询合并、媒体元数据缓存与日志/任务增量 ──────

class TestP2StorageAndPerformance(IsolatedRootCase):

    def test_open_readonly_db_prevents_creation_and_writes(self):
        from siwx import db_utils
        missing = self.tmp / "not_created.db"
        with self.assertRaises(sqlite3.OperationalError):
            with db_utils.open_readonly_db(missing):
                pass
        self.assertFalse(missing.exists())

        db = self.tmp / "sample.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        conn.close()

        with db_utils.open_readonly_db(db) as conn:
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA temp_store").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM t").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO t VALUES (2)")

        # pragmas=False 仍禁止写主库，但允许临时表（stats 聚合依赖）
        with db_utils.open_readonly_db(db, pragmas=False) as conn:
            conn.execute("CREATE TEMP TABLE tmp AS SELECT * FROM t")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tmp").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO t VALUES (3)")

        # 测试桩替换 sqlite3.connect 时回退原生路径参数 + query_only
        seen = []
        native_connect = sqlite3.connect

        def stub_connect(*args, **kwargs):
            seen.append((args, kwargs))
            return native_connect(*args, **kwargs)

        with mock.patch.object(db_utils.sqlite3, "connect", stub_connect):
            with db_utils.open_readonly_db(db) as conn:
                self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
        self.assertTrue(seen)
        self.assertIsInstance(seen[0][0][0], Path)

    def test_messages_single_open_has_newer_and_stats_single_query(self):
        from siwx import api_chat, server
        ts = TS
        acc = _make_account(self.tmp, shards=[[
            (1, 1, ts, 0, "m1"),
            (2, 1, ts, 0, "m2"),
            (3, 1, ts, 1, "m3"),
            (4, 1, ts + 1, 0, "m4"),
        ]])
        self.assertTrue((acc / "message" / "message_0.db").is_file())
        client = server.app.test_client()

        real_open = api_chat.open_readonly_db
        proxies = []

        class CountingConn:
            def __init__(self, inner):
                self._inner = inner
                self.queries = []

            def execute(self, sql, *args, **kwargs):
                self.queries.append(sql)
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        @contextmanager
        def spy_open(path, *args, **kwargs):
            with real_open(path, *args, **kwargs) as conn:
                proxy = CountingConn(conn)
                proxies.append(proxy)
                yield proxy

        with mock.patch.object(api_chat, "open_readonly_db", spy_open):
            r = client.get("/api/chat/messages", query_string={
                "account": ACCOUNT, "chat": CHAT, "before": ts + 1,
                "limit": 2})
            self.assertEqual(r.status_code, 200)
            body = r.get_json()
            # 同秒消息按 local_id 稳定排序，取更早窗口最后两条
            self.assertEqual([m["id"] for m in body["messages"]], [2, 3])
            self.assertTrue(body["has_more"])
            self.assertTrue(body["has_newer"], "存在不早于游标的消息")
            # has_newer 合并到首轮分片连接内，不再二次重开全部 shard
            self.assertEqual(len(proxies), 1)
            # _sender_map + 主查询 + 同连接内 has_newer 探测
            self.assertLessEqual(len(proxies[0].queries), 3)

            proxies.clear()
            r = client.get("/api/chat/messages", query_string={
                "account": ACCOUNT, "chat": CHAT, "after": ts, "after_id": 2,
                "limit": 2})
            self.assertEqual(r.status_code, 200)
            body = r.get_json()
            self.assertEqual([m["id"] for m in body["messages"]], [3, 4])
            self.assertFalse(body["has_more"])
            self.assertEqual(len(proxies), 1)

            r = client.get("/api/chat/messages", query_string={
                "account": ACCOUNT, "chat": CHAT, "before": "not_int"})
            self.assertEqual(r.status_code, 400)

            proxies.clear()
            r = client.get("/api/chat/stats", query_string={
                "account": ACCOUNT, "chat": CHAT})
            self.assertEqual(r.status_code, 200)
            stats = r.get_json()
            self.assertEqual(stats["total"], 4)
            self.assertEqual(stats["sent"], 1)
            self.assertEqual(stats["received"], 3)
            self.assertEqual(stats["active_days"], 1)
            # 单趟 GROUP BY 聚合：每分片仅一条查询
            self.assertEqual(len(proxies), 1)
            self.assertEqual(len(proxies[0].queries), 1)

    def test_media_hardlink_meta_and_key_file_memo(self):
        from siwx import media
        root = self.tmp / "wechat_storage"
        acc_dir = self.tmp / "media_acc"
        hl_dir = acc_dir / "hardlink"
        hl_dir.mkdir(parents=True)
        hl = hl_dir / "hardlink.db"
        md5 = "a" * 32
        conn = sqlite3.connect(hl)
        conn.execute(
            "CREATE TABLE image_hardlink_info_v4 "
            "(file_name TEXT, dir1 INTEGER, dir2 INTEGER, md5 TEXT)")
        conn.execute("CREATE TABLE dir2id (rowid INTEGER PRIMARY KEY, username TEXT)")
        conn.execute("CREATE TABLE db_info (Key TEXT, ValueStdStr TEXT)")
        conn.execute("INSERT INTO dir2id VALUES (1, ?)", (ACCOUNT,))
        conn.execute("INSERT INTO db_info VALUES ('uuid', ?)",
                     ("x_y_" + str(root),))
        conn.execute("INSERT INTO image_hardlink_info_v4 VALUES (?,?,?,?)",
                     (md5 + ".jpg", 1, 1, md5))
        conn.commit()
        conn.close()

        first = media.resolve_image_path(acc_dir, md5, ACCOUNT)
        self.assertEqual(len(first), 4)
        self.assertTrue(all(str(root) in str(p) for p in first))
        self.assertEqual(len(media._HARDLINK_META_CACHE), 1)
        cached_names, cached_root = next(iter(media._HARDLINK_META_CACHE.values()))
        self.assertEqual(cached_names, {1: ACCOUNT})
        self.assertEqual(cached_root, str(root))

        second = media.resolve_image_path(acc_dir, md5, ACCOUNT)
        self.assertEqual(second, first)
        self.assertEqual(len(media._HARDLINK_META_CACHE), 1)

        # 文件签名变化 → 重新读取 dir2id
        conn = sqlite3.connect(hl)
        conn.execute("UPDATE dir2id SET username=? WHERE rowid=1",
                     (ACCOUNT + "_longer",))
        conn.commit()
        conn.close()
        st = hl.stat()
        os.utime(hl, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        refreshed = media.resolve_image_path(acc_dir, md5, ACCOUNT)
        self.assertTrue(any(ACCOUNT + "_longer" in str(p) for p in refreshed))

        # media_key.json 按文件签名缓存：同签名不重读，签名变化才刷新
        key_file = media._key_file()
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text(json.dumps({
            "wxid_example": {"aes": "00" * 16, "xor": "ff"},
        }), encoding="utf-8")
        media._KEY_FILE_MEMO.update({"path": None, "sig": None, "data": None})
        loaded = media._load_key_cache()
        self.assertIn("wxid_example", loaded)
        st = key_file.stat()
        key_file.write_text(json.dumps({
            "wxid_example": {"aes": "11" * 16, "xor": "ee"},
        }), encoding="utf-8")
        os.utime(key_file, ns=(st.st_atime_ns, st.st_mtime_ns))
        cached = media._load_key_cache()
        self.assertEqual(cached["wxid_example"]["aes"], "00" * 16)
        key_file.write_text(json.dumps({
            "wxid_example": {"aes": "22" * 16, "xor": "dd", "extra": 1},
        }), encoding="utf-8")
        fresh = media._load_key_cache()
        self.assertEqual(fresh["wxid_example"]["aes"], "22" * 16)

    def test_kvcomm_memo_ttl(self):
        from siwx import media
        import glob
        calls = []

        def fake_glob(pattern):
            calls.append(pattern)
            return ["C:/fake/kvcomm/key_7_x.statistic"]

        fake_glob.__module__ = "glob"
        media._KVCOMM_CODES_MEMO.clear()
        with mock.patch.object(glob, "glob", fake_glob):
            codes1 = media.find_kvcomm_codes()
            n_after_first = len(calls)
            codes2 = media.find_kvcomm_codes()
        self.assertEqual(codes1, [7])
        self.assertEqual(codes2, [7])
        self.assertGreater(n_after_first, 0)
        self.assertEqual(len(calls), n_after_first, "TTL 内不应重复扫盘")

    def test_build_messages_tail_and_mcp_tools(self):
        from siwx import chat_parse, mcp_server
        acc = _make_account(self.tmp, shards=[
            [(1, 1, TS + 1, 0, "m1"), (2, 1, TS + 2, 0, "m2"),
             (3, 1, TS + 3, 0, "m3")],
            [(1, 1, TS + 4, 0, "m4"), (2, 1, TS + 5, 0, "m5")],
        ])
        msgs, total = chat_parse.build_messages_tail(
            acc, CHAT, account=ACCOUNT, limit=3)
        self.assertEqual(total, 5)
        self.assertEqual(len(msgs), 3)
        self.assertEqual([m["text"] for m in msgs], ["m3", "m4", "m5"])
        self.assertEqual(msgs, sorted(msgs, key=lambda m: m["createTime"]))

        payload = json.loads(mcp_server.tool_get_messages(
            {"account": ACCOUNT, "chat": CHAT, "limit": 2}))
        self.assertEqual(payload["total"], 5)
        self.assertEqual(payload["returned"], 2)
        self.assertEqual([m["content"] for m in payload["messages"]],
                         ["m4", "m5"])

        hits = json.loads(mcp_server.tool_search_messages(
            {"account": ACCOUNT, "chat": CHAT, "keyword": "m5"}))
        self.assertEqual(len(hits["matches"]), 1)
        self.assertIn("m5", hits["matches"][0]["content"])

        sessions = mcp_server._session_list(ACCOUNT)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["username"], CHAT)
        self.assertEqual(sessions[0]["display"], "示例联系人")

    def test_log_view_tail_cache_and_job_since_cursor(self):
        from siwx import jobs, log_view, paths, server
        log_view._TAIL_CACHE.clear()
        log_view._MASK_CACHE.clear()
        app_log = self.tmp / "logs" / "siwx.log"
        app_log.parent.mkdir(parents=True)
        line = "2026-10-23 12:00:00 [INFO] siwx: [api] marker-a"
        app_log.write_text(line + "\n", encoding="utf-8")

        with mock.patch.object(log_view, "_resolve_app_log_path", return_value=app_log):
            first = log_view._tail_app_log(10)
            self.assertEqual(len(first), 1)
            self.assertIn("marker-a", first[0][1])
            st = app_log.stat()
            app_log.write_text(line.replace("marker-a", "marker-b") + "\n",
                               encoding="utf-8")
            os.utime(app_log, ns=(st.st_atime_ns, st.st_mtime_ns))
            cached = log_view._tail_app_log(10)
            self.assertIn("marker-a", cached[0][1], "同签名应命中缓存")
            app_log.write_text(
                line.replace("marker-a", "marker-b") + "\n"
                "2026-10-23 12:00:01 [INFO] siwx: [api] marker-c\n",
                encoding="utf-8")
            refreshed = log_view._tail_app_log(10)
            joined = "\n".join(row[1] for row in refreshed)
            self.assertIn("marker-b", joined)
            self.assertIn("marker-c", joined)

        # MCP 日志 tail 由 api_mcp 与 log_view 共用
        mcp_log = self.tmp / "mcp" / "mcp.log"
        mcp_log.parent.mkdir(parents=True)
        mcp_log.write_text("2026-10-23 12:00:00 hello-mcp\n", encoding="utf-8")
        with mock.patch("siwx.mcp_server._mcp_log_path", return_value=mcp_log):
            p, lines = log_view.tail_mcp_log_lines(10)
            self.assertEqual(p, mcp_log)
            self.assertEqual(lines, ["2026-10-23 12:00:00 hello-mcp"])
            rows = log_view._tail_mcp_log(10)
            self.assertEqual(len(rows), 1)
            self.assertIn("hello-mcp", rows[0][1])
            mcp_log.write_text(
                "2026-10-23 12:00:00 hello-mcp\n"
                "2026-10-23 12:00:01 second-mcp\n", encoding="utf-8")
            rows2 = log_view._tail_mcp_log(10)
            self.assertEqual(len(rows2), 2)

        # 脱敏结果按文本缓存，重复行只脱敏一次
        mask_calls = []
        with mock.patch.object(log_view.log, "desensitize_msg",
                               side_effect=lambda s: mask_calls.append(s) or "M"):
            self.assertEqual(log_view._desensitize_cached("secret-line"), "M")
            self.assertEqual(log_view._desensitize_cached("secret-line"), "M")
        self.assertEqual(mask_calls, ["secret-line"])

        # /api/job 支持 ?since=<offset> 增量游标（TaskSlot 环形日志绝对偏移）
        slot = jobs.MAIN_SLOT
        client = server.app.test_client()
        with slot.lock:
            saved = (list(slot.state["logs"]), slot.state["running"],
                     slot.state["done"], slot.state["ok"], slot._trimmed)
            slot.state["logs"] = [
                [TS * 1000, "alpha"], [TS * 1000 + 1, "beta"],
                [TS * 1000 + 2, "gamma"],
            ]
            slot.state["running"] = False
            slot.state["done"] = True
            slot.state["ok"] = True
            slot._trimmed = 0
        try:
            full = client.get("/api/job").get_json()
            self.assertEqual(len(full["logs"]), 3)
            self.assertEqual(full["next_since"], 3)
            partial = client.get("/api/job?since=2").get_json()
            self.assertEqual(len(partial["logs"]), 1)
            self.assertIn("gamma", str(partial["logs"][0]))
            self.assertEqual(partial["next_since"], 3)
            tail = client.get("/api/job?since=3").get_json()
            self.assertEqual(tail["logs"], [])
            self.assertEqual(tail["next_since"], 3)
            self.assertEqual(client.get("/api/job?since=-1").status_code, 400)
            self.assertEqual(client.get("/api/job?since=abc").status_code, 400)
        finally:
            with slot.lock:
                slot.state["logs"] = saved[0]
                slot.state["running"] = saved[1]
                slot.state["done"] = saved[2]
                slot.state["ok"] = saved[3]
                slot._trimmed = saved[4]


# ── P3：发送者归一化复用、查询收口、跨平台条件与死代码 ──────────

class TestP3DedupeAndCleanup(IsolatedRootCase):

    def test_resolve_sender_cases(self):
        from siwx import chat_parse
        # 群聊消息前缀剥离
        text, sender, is_me = chat_parse.resolve_sender(
            f"{CHAT}:\n你好", 0, {}, 0, {}, ACCOUNT,
            frozenset({ACCOUNT}), True, ROOM)
        self.assertEqual(text, "你好")
        self.assertEqual(sender, CHAT)
        self.assertFalse(is_me)
        # 私聊 real_sender_id 映射
        text, sender, is_me = chat_parse.resolve_sender(
            "hi", 1, {1: CHAT}, 0, {CHAT: "联系人"}, ACCOUNT,
            frozenset({ACCOUNT}), False, CHAT)
        self.assertEqual((text, sender, is_me), ("hi", CHAT, False))
        # 私聊 origin_source=1 归本人
        text, sender, is_me = chat_parse.resolve_sender(
            "hi", 0, {}, 1, {ACCOUNT: "本人"}, ACCOUNT,
            frozenset({ACCOUNT}), False, CHAT)
        self.assertEqual((sender, is_me), (ACCOUNT, True))
        # 群聊 origin_source=1 且无前缀 → 本人
        text, sender, is_me = chat_parse.resolve_sender(
            "hi", 0, {}, 1, {}, ACCOUNT, frozenset({ACCOUNT}), True, ROOM)
        self.assertEqual((sender, is_me), (ACCOUNT, True))
        # 本人设备后缀变体归一到 my_base
        variant = ACCOUNT + "_abcd"
        _, sender, is_me = chat_parse.resolve_sender(
            f"{variant}:\nhi", 0, {}, 0, {ACCOUNT: "本人"}, ACCOUNT,
            frozenset({ACCOUNT, variant}), False, CHAT)
        self.assertTrue(is_me)
        self.assertEqual(sender, ACCOUNT)

    def test_list_accounts_sessions_and_self_aliases_shared(self):
        from siwx import api_sns, chat_store, media
        acc = _make_account(self.tmp)
        self.assertEqual(chat_store.list_accounts(self.tmp / "output"), [ACCOUNT])
        sessions = chat_store.list_sessions(acc, ACCOUNT)
        self.assertEqual([s["username"] for s in sessions], [CHAT])
        self.assertEqual(sessions[0]["display"], "示例联系人")
        self.assertEqual(sessions[0]["kind"], "chat")
        # 同一缓存对象供重复调用命中
        self.assertEqual(chat_store.list_sessions(acc, ACCOUNT), sessions)
        # 本人别名复用 media.wxid_key_variants 且不含自身
        expected = [c for c in media.wxid_key_variants(ACCOUNT) if c != ACCOUNT]
        self.assertEqual(api_sns._self_aliases(ACCOUNT, ACCOUNT), expected)
        self.assertEqual(api_sns._self_aliases(CHAT, ACCOUNT), [])

    def test_wechat_running_condition_not_windows_only(self):
        from siwx import discover
        from siwx.plugins import conditions
        for platform_name in ("Windows", "Darwin", "Linux"):
            with self.subTest(platform=platform_name):
                with mock.patch.object(conditions._platform, "system",
                                       return_value=platform_name), \
                     mock.patch.object(discover, "find_wechat_pids",
                                       return_value=[4321]):
                    ctx = conditions.ConditionContext.build({})
                self.assertTrue(ctx.wechat_running)
                with mock.patch.object(conditions._platform, "system",
                                       return_value=platform_name), \
                     mock.patch.object(discover, "find_wechat_pids",
                                       return_value=[]):
                    ctx = conditions.ConditionContext.build({})
                self.assertFalse(ctx.wechat_running)

    def test_shared_parse_helpers(self):
        from siwx import chat_parse, export_stream, exporter
        # 解析入口共用同一辅助函数
        self.assertIs(export_stream.resolve_sender, chat_parse.resolve_sender)
        self.assertTrue(callable(exporter._decrypt_one))


if __name__ == "__main__":
    unittest.main()
