"""Wave 2-2 缓存正确性 / 导出安全 / 媒体健壮性回归（2026-12-27）。

覆盖：
- 缓存：chat_store SQLite 瞬时失败不写入签名缓存、list_sessions 降级缓存
  键含分片目录签名；stats 原子写缓存与 partial 不落盘；wx_faces 空结果不缓存
- 导出：html_template 模板名路径穿越拒绝 + render_html 单遍收集；
  CSV/XLSX 公式注入防护（JSON 保留原值）；json_export_convert 畸形数据
  逐会话隔离、损坏 manifest 自动重建、mediaFile 目录边界校验
- 媒体：sns parse_timeline NULL/inf/nan、iter_timeline SQL 下推与逐行容错；
  sns_cdn 严格 CDN URL 校验、opener 仅 HTTP(S)、解压炸弹上限、唯一临时名、
  流式落盘、fetch_emoji 白名单；voice 不扫描 cwd/通用名 decoder 与错误
  文案临时目录脱敏；wx_maps 失败 TTL 恢复与瓦片签名/大小校验

全部使用临时隔离根与合成占位符（wxid_example_01 等），不读取真实数据、不联网。
"""
import base64
import email.message
import gzip
import hashlib
import io
import json
import os
import sqlite3
import ssl
import sys
import tempfile
import types
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from tests._base import IsolatedRootCase


def _to_signed64(v: int) -> int:
    v &= 0xFFFFFFFFFFFFFFFF
    return v - (1 << 64) if v >= (1 << 63) else v


def _clear_chat_store():
    from siwx import chat_store
    chat_store._CONTACT_CACHE.clear()
    chat_store._CONTACT_EXISTS_CACHE.clear()
    chat_store._SESSION_CACHE.clear()
    chat_store._SHARD_INDEX.clear()
    with chat_store._DECODED_CACHE_LOCK:
        chat_store._DECODED_CACHE.clear()
        chat_store._DECODED_CACHE_SIZES.clear()
        chat_store._DECODED_CACHE_BYTES = 0


# ── 1. 缓存正确性：瞬时失败不永久固化 ────────────────────────────────

class TestChatStoreTransientFailure(IsolatedRootCase):

    def setUp(self):
        super().setUp()
        _clear_chat_store()

    def tearDown(self):
        _clear_chat_store()
        super().tearDown()

    @staticmethod
    def _make_msg_db(path: Path, table: str, chat: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                f"CREATE TABLE [{table}] (local_id INTEGER PRIMARY KEY, "
                "server_id INTEGER, local_type INTEGER, create_time INTEGER, "
                "origin_source INTEGER, real_sender_id INTEGER, "
                "message_content BLOB, packed_info_data BLOB)")
            conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (chat,))
            conn.execute(
                f"INSERT INTO [{table}] VALUES (1,2,1,1700000000,0,1,?,NULL)",
                ("hello".encode("utf-8"),))
            conn.commit()
        finally:
            conn.close()

    def test_decoded_shard_sqlite_error_not_cached_then_retries(self):
        from siwx import chat_store
        table = "Msg_" + hashlib.md5(b"wxid_example_01").hexdigest()
        db = self.tmp / "message_0.db"
        self._make_msg_db(db, table, "wxid_example_01")
        with mock.patch.object(chat_store, "open_readonly_db",
                               side_effect=sqlite3.OperationalError("locked")):
            mode, rows, lows = chat_store._decoded_shard(db, table)
        self.assertEqual((mode, rows, lows), ("full", [], None))
        with chat_store._DECODED_CACHE_LOCK:
            self.assertEqual(chat_store._DECODED_CACHE, {},
                             "瞬时 SQLite 失败不得写入签名缓存")
        mode, rows, lows = chat_store._decoded_shard(db, table)
        self.assertEqual(mode, "full")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][6], "hello")
        with chat_store._DECODED_CACHE_LOCK:
            self.assertEqual(len(chat_store._DECODED_CACHE), 1)

    def test_contact_caches_skip_sqlite_error(self):
        from siwx import chat_store
        acc = self.tmp / "output" / "wxid_example_acc"
        cdir = acc / "contact"
        cdir.mkdir(parents=True, exist_ok=True)
        cdb = cdir / "contact.db"
        conn = sqlite3.connect(cdb)
        try:
            conn.execute("CREATE TABLE contact (username TEXT, remark TEXT, "
                         "nick_name TEXT, alias TEXT)")
            conn.execute("INSERT INTO contact VALUES (?,?,?,?)",
                         ("wxid_example_01", "示例备注", "", ""))
            conn.commit()
        finally:
            conn.close()
        p_str = str(cdb)
        with mock.patch.object(chat_store, "open_readonly_db",
                               side_effect=sqlite3.OperationalError("locked")):
            self.assertFalse(chat_store._contact_exists(acc, "wxid_example_01"))
            self.assertEqual(chat_store._contact_names(acc), {})
            self.assertEqual(
                chat_store._contact_names_for(acc, ["wxid_example_01"]),
                {"wxid_example_01": "wxid_example_01"})
        self.assertNotIn((str(acc), "wxid_example_01"),
                         chat_store._CONTACT_EXISTS_CACHE)
        self.assertNotIn((p_str, "all"), chat_store._CONTACT_CACHE)
        self.assertNotIn((p_str, ("wxid_example_01",)), chat_store._CONTACT_CACHE)
        # 故障恢复后同一进程内重试即可拿到正确结果
        self.assertTrue(chat_store._contact_exists(acc, "wxid_example_01"))
        self.assertEqual(chat_store._contact_names(acc),
                         {"wxid_example_01": "示例备注"})
        self.assertEqual(
            chat_store._contact_names_for(acc, ["wxid_example_01"]),
            {"wxid_example_01": "示例备注"})

    def test_list_sessions_degraded_cache_key_tracks_shards(self):
        from siwx import chat_store
        acc = self.tmp / "output" / "wxid_example_sessions"
        msg_dir = acc / "message"
        self._make_msg_db(msg_dir / "message_0.db",
                          "Msg_" + hashlib.md5(b"x").hexdigest(),
                          "wxid_example_01")
        first = chat_store.list_sessions(acc, "wxid_example_sessions")
        self.assertEqual([s["username"] for s in first], ["wxid_example_01"])
        # 新增分片：降级扫描结果必须随分片目录签名失效，不能停在旧缓存
        self._make_msg_db(msg_dir / "message_1.db",
                          "Msg_" + hashlib.md5(b"y").hexdigest(),
                          "wxid_example_02")
        second = chat_store.list_sessions(acc, "wxid_example_sessions")
        self.assertEqual(sorted(s["username"] for s in second),
                         ["wxid_example_01", "wxid_example_02"])


class TestStatsCacheCorrectness(IsolatedRootCase):

    def setUp(self):
        super().setUp()
        from siwx import stats
        with stats._CACHE_LOCK:
            stats._MEM_CACHE.clear()
            stats._CONTACT_NAME_CACHE.clear()
        self.account = "wxid_example_stats"
        self.acc = self.tmp / "output" / self.account

    def tearDown(self):
        from siwx import stats
        with stats._CACHE_LOCK:
            stats._MEM_CACHE.clear()
            stats._CONTACT_NAME_CACHE.clear()
        super().tearDown()

    def _make_shard(self, path: Path, with_name2id=True, rows=1):
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        try:
            table = "Msg_" + hashlib.md5(
                b"wxid_example_01").hexdigest()
            conn.execute(
                f"CREATE TABLE [{table}] (local_id INTEGER PRIMARY KEY, "
                "server_id INTEGER, local_type INTEGER, create_time INTEGER, "
                "origin_source INTEGER, real_sender_id INTEGER, "
                "message_content BLOB, packed_info_data BLOB)")
            for i in range(rows):
                conn.execute(
                    f"INSERT INTO [{table}] VALUES (?,?,1,?,0,1,?,NULL)",
                    (i + 1, 100 + i, 1700000000 + i, b"hi"))
            if with_name2id:
                conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
                conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)",
                             ("wxid_example_01",))
            conn.commit()
        finally:
            conn.close()

    def test_save_disk_cache_uses_atomic_write_json(self):
        from siwx import stats
        self.acc.mkdir(parents=True, exist_ok=True)
        sig = (("message_0.db", 10, 20),)
        called = []
        real = stats._paths.atomic_write_json

        def spy(path, data, **kw):
            called.append(Path(path))
            return real(path, data, **kw)

        with mock.patch.object(stats._paths, "atomic_write_json", side_effect=spy):
            stats._save_disk_cache(self.account, sig, {"total": 3, "partial": False})
        # Windows CI 的临时目录可能同时出现 8.3 短路径与长路径两种写法，
        # 断言路径时统一做 realpath + normcase，避免同一文件因表示形式不同失败。
        self.assertEqual(
            [os.path.normcase(os.path.realpath(str(p))) for p in called],
            [os.path.normcase(os.path.realpath(str(self.acc / ".siwx_stats.json")))],
        )
        data = json.loads((self.acc / ".siwx_stats.json").read_text(encoding="utf-8"))
        self.assertEqual(data["stats"]["total"], 3)
        self.assertEqual(data["sig"], [list(x) for x in sig])
        # 原子写使用唯一 .tmp，成功后不留残片
        self.assertEqual(list(self.acc.glob("*.tmp")), [])

    def test_partial_shard_not_cached(self):
        from siwx import stats
        self._make_shard(self.acc / "message" / "message_0.db")
        bad = self.acc / "message" / "message_bad.db"
        bad.write_bytes(b"this is not a sqlite database")
        raw = stats.compute_stats(self.account, force=True)
        self.assertTrue(raw.get("partial"), "存在失败分片时结果必须标 partial")
        self.assertEqual(raw["total"], 1)
        self.assertFalse((self.acc / ".siwx_stats.json").exists(),
                         "partial 结果不得写入磁盘缓存")
        with stats._CACHE_LOCK:
            self.assertNotIn(self.account, stats._MEM_CACHE)
        # 故障分片移除后重算：完整结果可以正常落盘缓存
        bad.unlink()
        raw2 = stats.compute_stats(self.account, force=False)
        self.assertFalse(raw2.get("partial"))
        self.assertTrue((self.acc / ".siwx_stats.json").is_file())
        with stats._CACHE_LOCK:
            self.assertIn(self.account, stats._MEM_CACHE)

    def test_scan_shard_marks_partial_on_open_failure(self):
        from siwx import stats
        db = self.acc / "message" / "message_0.db"
        self._make_shard(db)
        with mock.patch.object(stats, "connect_readonly",
                               side_effect=sqlite3.OperationalError("locked")):
            out = stats._scan_shard(db)
        self.assertTrue(out.get("partial"))
        self.assertEqual(out["total"], 0)


class TestWxFacesEmptyNotCached(IsolatedRootCase):

    def test_missing_assets_not_stickily_cached_and_warn_once(self):
        from siwx import wx_faces
        saved_cache = dict(wx_faces._CACHE)
        saved_warned = wx_faces._MISSING_WARNED
        saved_assets = wx_faces._ASSETS
        wx_faces._CACHE.clear()
        wx_faces._MISSING_WARNED = False
        warns = []
        try:
            missing_dir = self.tmp / "no_such_emoji_dir"
            with mock.patch.object(wx_faces, "_ASSETS", missing_dir):
                with mock.patch("siwx.logger.warn",
                                side_effect=lambda *a, **k: warns.append(a)):
                    self.assertEqual(wx_faces.load_faces(), {})
                    self.assertEqual(wx_faces.load_faces(), {})
            # 素材恢复后（空结果未被永久缓存）下一次调用能重新加载
            with mock.patch.object(wx_faces, "_ASSETS", saved_assets):
                faces = wx_faces.load_faces()
            self.assertGreater(len(faces), 0)
            self.assertEqual(len(warns), 1, "素材缺失只 warn 一次")
        finally:
            wx_faces._CACHE.clear()
            wx_faces._CACHE.update(saved_cache)
            wx_faces._MISSING_WARNED = saved_warned
            wx_faces._ASSETS = saved_assets


# ── 2. 导出安全与性能 ────────────────────────────────────────────────

class TestHtmlTemplateSecurity(IsolatedRootCase):

    def test_template_name_traversal_rejected(self):
        from siwx import html_template
        # 在模板根外放一个“看起来合法”的模板目录
        outside = self.tmp / "secret"
        outside.mkdir(parents=True)
        (outside / "manifest.json").write_text('{"name":"secret"}', encoding="utf-8")
        (outside / "head.html").write_text("HEAD", encoding="utf-8")
        (outside / "renderer.js").write_text("JS", encoding="utf-8")
        for bad in ("../secret", "..", ".", "a/b", "a\\b", "/etc", "",
                    "x/../../secret"):
            with self.subTest(name=bad):
                with self.assertRaises(RuntimeError):
                    html_template._load_template_cached(
                        bad, str(html_template.user_templates_root()))
        for bad in ("../secret", "..", "a/b", "a\\b", "/etc"):
            with self.subTest(api=bad):
                with self.assertRaises(RuntimeError):
                    html_template.get_template(bad)

    def test_user_template_still_loads(self):
        from siwx import html_template
        tdir = self.tmp / "templates" / "custom_w2"
        tdir.mkdir(parents=True)
        (tdir / "manifest.json").write_text(
            '{"name":"custom_w2","label":"自定义"}', encoding="utf-8")
        (tdir / "head.html").write_text("CUSTOM_HEAD", encoding="utf-8")
        (tdir / "renderer.js").write_text("var x=1;", encoding="utf-8")
        tpl = html_template.get_template("custom_w2")
        self.assertEqual(tpl.head, "CUSTOM_HEAD")
        self.assertEqual(tpl.label, "自定义")

    def test_render_html_single_pass_collects_faces_and_maps(self):
        from siwx import html_template, wx_faces, wx_maps
        raw = ('<msg><location x="22.540503" y="106.934175" '
               'poiname="示例地点"/></msg>')
        msgs = [{
            "createTime": 1, "senderUsername": "wxid_example_01",
            "senderDisplayName": "示例用户", "localType": 48,
            "content": "到达[微笑]", "rawContent": raw, "isSend": 0,
        }]
        session = {"wxid": "wxid_example_01", "displayName": "示例会话",
                   "isGroup": False, "firstTimestamp": 1, "lastTimestamp": 1,
                   "ownerId": "wxid_example_01", "messageCount": 1}
        data = html_template.build_chat_data(session, msgs, {})
        face_calls, map_calls = [], []
        orig_face = wx_faces.used_from_message
        orig_map = wx_maps.used_from_message

        def face_spy(m):
            face_calls.append(1)
            return orig_face(m)

        def map_spy(m):
            map_calls.append(1)
            return orig_map(m)

        with mock.patch.object(wx_faces, "used_from_message", side_effect=face_spy), \
                mock.patch.object(wx_maps, "used_from_message", side_effect=map_spy), \
                mock.patch.object(wx_faces, "datauris", return_value={}), \
                mock.patch.object(wx_maps, "datauris", return_value={}):
            html = html_template.render_html(data)
        self.assertIn("window.CHAT_DATA", html)
        self.assertEqual(len(face_calls), 1)
        self.assertEqual(len(map_calls), 1)


class TestFormulaInjectionProtection(IsolatedRootCase):

    def test_safe_cell_prefixes(self):
        from siwx.export_stream import safe_cell
        for bad in ("=1+1", "+cmd", "-2+3", "@SUM(A1)", "\t=1", " =1+1"):
            with self.subTest(bad=bad):
                self.assertEqual(safe_cell(bad), "'" + bad)
        self.assertEqual(safe_cell("普通文本"), "普通文本")
        self.assertEqual(safe_cell(""), "")
        self.assertEqual(safe_cell(None), None)
        self.assertEqual(safe_cell(123), 123)

    def test_csv_safe_json_keeps_raw(self):
        from siwx.export_stream import (
            IncrementalCSVWriter, IncrementalJSONWriter,
        )
        msg = {
            "localId": 1, "platformMessageId": "1", "createTime": 1700000000,
            "localType": 1, "typeName": "=FORMULA",
            "rawContent": "=1+1", "content": "=HYPERLINK(\"x\")",
            "isSend": 0, "senderUsername": "wxid_example_01",
            "senderDisplayName": "@sender", "mediaFile": "+media",
        }
        csv_path = self.tmp / "out.csv"
        w = IncrementalCSVWriter(csv_path)
        w.write_msg(msg)
        w.close()
        import csv as _csv
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            rows = list(_csv.reader(f))
        self.assertEqual(rows[1][2], "'=FORMULA")
        self.assertEqual(rows[1][3], "'@sender")
        self.assertEqual(rows[1][5], "'=HYPERLINK(\"x\")")
        self.assertEqual(rows[1][6], "'+media")

        js_path = self.tmp / "out.json"
        session = {"wxid": "wxid_example_01", "type": "私聊"}
        w2 = IncrementalJSONWriter(js_path, session)
        w2.write_msg(msg)
        w2.close()
        data = json.loads(js_path.read_text(encoding="utf-8"))
        self.assertEqual(data["messages"][0]["content"], "=HYPERLINK(\"x\")",
                         "JSON 必须保留原值不做前缀改写")

    def test_xlsx_safe_cell(self):
        try:
            import openpyxl  # noqa: F401
        except ImportError:
            self.skipTest("openpyxl 未安装")
        from siwx.exporter import IncrementalXLSXWriter
        from siwx import exporter
        path = self.tmp / "out.xlsx"
        w = IncrementalXLSXWriter(path)
        w.write_msg({
            "localId": 1, "createTime": 1700000000, "typeName": "=T",
            "senderDisplayName": "+S", "isSend": 0,
            "content": "=1+2", "mediaFile": "@m",
        })
        w.close()
        wb = openpyxl.load_workbook(path, data_only=False)
        try:
            sheet = wb.active
            values = [c.value for c in sheet[2]]
        finally:
            wb.close()
        self.assertEqual(values[2], "'=T")
        self.assertEqual(values[3], "'+S")
        self.assertEqual(values[5], "'=1+2")
        self.assertEqual(values[6], "'@m")
        self.assertTrue(hasattr(exporter, "XLSX_CELL_LIMIT"))


class TestJsonExportConvertHardening(IsolatedRootCase):

    def _msg(self, lid, ts, text, media=None, ltype=1):
        m = {
            "localId": lid, "platformMessageId": str(lid), "createTime": ts,
            "localType": ltype, "typeName": "文本",
            "rawContent": text, "content": text, "isSend": 0,
            "senderUsername": "wxid_example_01",
            "senderDisplayName": "示例用户",
            "md5": None, "bubbleMd5": None, "voice": None, "sticker": None,
            "channels": None, "quote": None, "link": None, "record": None,
        }
        if media is not None:
            m["mediaFile"] = media
        return m

    def _session_data(self, msgs):
        return {
            "exportInfo": {"version": "1.0"},
            "session": {"wxid": "wxid_example_01", "displayName": "示例会话",
                        "type": "私聊", "isGroup": False,
                        "ownerId": "wxid_example_01",
                        "firstTimestamp": 1000, "lastTimestamp": 2000,
                        "messageCount": len(msgs)},
            "messages": msgs,
        }

    def _write_dir(self, root: Path, name: str, data_text: str,
                   manifest_text='{"generator": "stories-in-wx"}'):
        d = root / name
        d.mkdir(parents=True)
        (d / "manifest.json").write_text(manifest_text, encoding="utf-8")
        (d / f"{name}.json").write_text(data_text, encoding="utf-8")
        return d

    def test_malformed_isolation_manifest_rebuild_and_media_boundary(self):
        from siwx import json_export_convert as J
        root = self.tmp / "export"
        root.mkdir()
        # 01：有效会话，含一个合法 mediaFile 与一个越界 mediaFile
        d1 = self._write_dir(root, "01_good", "{}")
        (d1 / "media").mkdir()
        (d1 / "media" / "ok.jpg").write_bytes(b"jpg")
        (root / "outside.jpg").write_bytes(b"secret")     # 会话目录之外的文件
        (d1 / "01_good.json").write_text(json.dumps(self._session_data([
            self._msg(1, 1000, "你好", "media/ok.jpg", ltype=3),
            self._msg(2, 2000, "越界", "../outside.jpg", ltype=3),
        ]), ensure_ascii=False), encoding="utf-8")
        # 02~04：畸形 JSON / 结构
        self._write_dir(root, "02_nondict", "[]")
        self._write_dir(root, "03_msgs", json.dumps({"messages": "x"}))
        self._write_dir(root, "04_item", json.dumps({"messages": [1, 2]}))
        # 05：manifest 损坏 → 自动重建
        self._write_dir(root, "05_bad_manifest", json.dumps(self._session_data(
            [self._msg(1, 1000, "正文")]), ensure_ascii=False), manifest_text="{broken")
        # 06：处理中抛异常 → 单会话失败隔离，不拖垮后续
        self._write_dir(root, "06_boom", json.dumps(self._session_data(
            [self._msg(1, 1000, "boom")]), ensure_ascii=False))
        # 07：在失败会话之后仍须正常完成
        self._write_dir(root, "07_after", json.dumps(self._session_data(
            [self._msg(1, 1000, "after")]), ensure_ascii=False))

        orig_check = J._check_media

        def flaky_check(session_dir, msgs):
            if session_dir.name == "06_boom":
                raise RuntimeError("synthetic boom")
            return orig_check(session_dir, msgs)

        logs = []
        with mock.patch.object(J, "_check_media", side_effect=flaky_check):
            rep = J.convert_dir_report(root, ["md", "html"], log=logs.append)

        self.assertEqual(rep["total"], 7)
        self.assertEqual(rep["failed"], 4)          # 02 03 04 06
        self.assertEqual(rep["ok"], 3)              # 01 05 07
        self.assertFalse(rep["cancelled"])
        # 01：越界 mediaFile 计入缺失并从产物中剔除
        self.assertEqual(rep["missing_media"], 1)
        md = (d1 / "01_good.md").read_text(encoding="utf-8")
        html = (d1 / "01_good.html").read_text(encoding="utf-8")
        self.assertIn("media/ok.jpg", md)
        self.assertNotIn("outside.jpg", md)
        self.assertNotIn("outside.jpg", html)
        mf1 = json.loads((d1 / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(mf1["converted"]["media_refs"], 2)
        self.assertEqual(mf1["converted"]["media_missing"], 1)
        # 05：损坏 manifest 重建为含 converted 段的合法 JSON
        mf5 = json.loads((root / "05_bad_manifest" / "manifest.json")
                         .read_text(encoding="utf-8"))
        self.assertIn("converted", mf5)
        self.assertEqual(mf5["converted"]["message_count"], 1)
        # 07：失败会话之后仍正常产出
        self.assertTrue((root / "07_after" / "07_after.md").is_file())
        # 未产生 .part 残留
        self.assertEqual(list(root.rglob("*.part")), [])

    def test_valid_manifest_fields_preserved(self):
        from siwx import json_export_convert as J
        root = self.tmp / "export2"
        root.mkdir()
        d = self._write_dir(
            root, "01_keep", json.dumps(self._session_data(
                [self._msg(1, 1000, "hi")]), ensure_ascii=False),
            manifest_text=json.dumps({"parse": {"quote_parsed": 1},
                                      "media": {"images_ok": 2}}))
        rep = J.convert_dir_report(root, ["md"], log=lambda *_a: None)
        self.assertEqual(rep["ok"], 1)
        mf = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(mf["parse"], {"quote_parsed": 1})
        self.assertEqual(mf["media"], {"images_ok": 2})
        self.assertIn("md", mf["converted"]["formats"])


# ── 3. 媒体/语音/朋友圈健壮性 ────────────────────────────────────────

class TestSnsParsingAndPushdown(IsolatedRootCase):

    @staticmethod
    def _make_db(path: Path, posts):
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path)
        try:
            con.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, "
                        "user_name TEXT, content TEXT, pack_info_buf TEXT)")
            for tid, user, content in posts:
                con.execute("INSERT INTO SnsTimeLine VALUES (?,?,?,?)",
                            (tid, user, content, ""))
            con.commit()
        finally:
            con.close()

    @staticmethod
    def _xml(i, text, user="wxid_example_01", ts=1700000000):
        return (f"<SnsDataItem><TimelineObject><id>{i}</id>"
                f"<username>{user}</username><createTime>{ts}</createTime>"
                f"<contentDesc>{text}</contentDesc>"
                "<ContentObject><type>1</type><mediaList/></ContentObject>"
                "</TimelineObject></SnsDataItem>")

    def test_num_int_null_inf_nan(self):
        from siwx import sns
        self.assertEqual(sns._num("1080.0"), 1080)
        self.assertEqual(sns._num("inf"), 0)
        self.assertEqual(sns._num("nan"), 0)
        self.assertEqual(sns._num("1e309"), 0)
        self.assertEqual(sns._int(float("nan")), 0)
        self.assertEqual(sns._int(float("inf")), 0)
        self.assertEqual(sns._int("12"), 12)
        self.assertIsNone(sns._meta_attr(None, "", "  ", "0", "none", "NULL"))
        self.assertEqual(sns._meta_attr("0", "42"), "42")
        # 含 inf/nan 数值字段的卡片 XML 不会抛异常
        xml = ("<SnsDataItem><TimelineObject><id>1</id><username>u</username>"
               "<createTime>1700000000</createTime><ContentObject><type>28</type>"
               "<finderFeed><nickname>占位主播</nickname><mediaList><media>"
               "<mediaType>4</mediaType><width>inf</width><height>nan</height>"
               "<videoPlayDuration>inf</videoPlayDuration>"
               "<coverUrl>http://h/cover</coverUrl></media></mediaList>"
               "</finderFeed></ContentObject></TimelineObject></SnsDataItem>")
        feed = sns.parse_timeline(xml)
        self.assertIsNotNone(feed)
        self.assertEqual(feed["card"]["finder"]["medias"][0]["width"], 0)
        self.assertEqual(feed["card"]["finder"]["medias"][0]["height"], 0)
        # 坏内容统一返回 None
        self.assertIsNone(sns.parse_timeline(None))
        self.assertIsNone(sns.parse_timeline(b"\xff\xfe\x00bad"))
        self.assertIsNone(sns.parse_timeline("<not xml"))

    def test_iter_timeline_sql_pushdown_and_row_tolerance(self):
        from siwx import sns
        base = (1700000000 * 1000) << 23
        t1, t2, t3, t4 = (base + 1, base + 2, base + 3, base + 4)
        db = self.tmp / "sns.db"
        self._make_db(db, [
            (_to_signed64(t1), "wxid_example_01", self._xml(1, "one")),
            (_to_signed64(t2), "wxid_example_02", self._xml(2, "two")),
            (_to_signed64(t3), "wxid_example_01", self._xml(3, "three")),
            (_to_signed64(t4), "wxid_example_03", b"<broken xml"),
        ])
        captured = []

        class _Proxy:
            def __init__(self, conn):
                self._c = conn

            @property
            def text_factory(self):
                return self._c.text_factory

            @text_factory.setter
            def text_factory(self, v):
                self._c.text_factory = v

            def execute(self, sql, *args):
                captured.append((sql, args))
                return self._c.execute(sql, *args)

        class _Ctx:
            def __init__(self, p):
                self.p = p
                self.conn = None

            def __enter__(self):
                self.conn = sqlite3.connect(self.p)
                return _Proxy(self.conn)

            def __exit__(self, *exc):
                self.conn.close()
                return False

        real_open = sns.open_readonly_db
        try:
            with mock.patch.object(sns, "open_readonly_db",
                                   side_effect=lambda p: _Ctx(p)):
                # 发布者过滤 + LIMIT 下推
                rows = list(sns.iter_timeline(db, username="wxid_example_01",
                                              limit=1))
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["tid"], _to_signed64(t3))
                sql, args = captured[-1]
                self.assertIn("WHERE user_name = ?", sql)
                self.assertIn("ORDER BY tid DESC", sql)
                self.assertIn("LIMIT ?", sql)
                self.assertEqual(args[0][-1], 1)

                # 多发布者 IN 下推
                rows = list(sns.iter_timeline(
                    db, usernames=["wxid_example_02", "wxid_example_03"]))
                self.assertEqual([r["tid"] for r in rows], [_to_signed64(t2)])
                self.assertIn("user_name IN", captured[-1][0])

                # tid 区间下推（含端点）
                rows = list(sns.iter_timeline(
                    db, start_tid=_to_signed64(t2), end_tid=_to_signed64(t3)))
                self.assertEqual([r["tid"] for r in rows],
                                 [_to_signed64(t3), _to_signed64(t2)])
                self.assertIn("tid >= ?", captured[-1][0])
                self.assertIn("tid <= ?", captured[-1][0])

                # 逐行容错：损坏 XML 行被跳过，其余正常产出
                rows = list(sns.iter_timeline(db))
                self.assertEqual(len(rows), 3)
        finally:
            sns.open_readonly_db = real_open


class _Resp:
    """最小 http 响应假对象（供 urllib opener mock 使用）。"""

    def __init__(self, body: bytes, headers=None, code: int = 200):
        self.headers = email.message.Message()
        for k, v in (headers or {}).items():
            self.headers[k] = v
        self._body = bytes(body)
        self.code = code

    def read(self, n=-1):
        if n is None or n < 0:
            out, self._body = self._body, b""
        else:
            out, self._body = self._body[:n], self._body[n:]
        return out

    def info(self):
        return self.headers

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeOpener:
    def __init__(self, body: bytes, headers=None):
        self.body = body
        self.headers = headers or {}

    def open(self, req, timeout=None):
        return _Resp(self.body, self.headers)


class TestSnsCdnHardening(IsolatedRootCase):

    def setUp(self):
        super().setUp()
        from siwx import sns_cdn
        self.cdn = sns_cdn

    def test_is_wechat_cdn_strict(self):
        c = self.cdn
        for ok in ("https://shmmsns.qpic.cn/mmsns/a/0",
                   "http://wxapp.tc.qq.com/251/stodownload?x=1",
                   "https://snsvideo.c2c.wechat.com/102/snsvideodownload",
                   "https://wx.qlogo.cn/x"):
            self.assertTrue(c.is_wechat_cdn(ok), ok)
        at = "@"   # 拆开拼接，避免测试源码里出现邮箱形态字面量
        userinfo_url = "https://" + "userinfo" + at + "shmmsns.qpic.cn/x"
        trick_url = "https://" + "mmsns.qpic.cn" + at + "evil.com/x"
        for bad in ("https://evil.com\\@mmsns.qpic.cn/x",
                    "ftp://shmmsns.qpic.cn/x",
                    userinfo_url,
                    trick_url,
                    "file:///etc/passwd",
                    "https://shmmsns.qpic.cn.evil.com/x",
                    "//shmmsns.qpic.cn/x",
                    "https://shmmsns.qpic.cn\\@evil.com/x",
                    "https://evil.com/qpic.cn/x",
                    ""):
            self.assertFalse(c.is_wechat_cdn(bad), bad)
        self.assertFalse(c.is_wechat_cdn(None))

    def test_opener_only_http_https(self):
        c = self.cdn
        opener = c._cdn_opener(ssl.create_default_context())
        self.assertNotIn("file", opener.handle_open)
        self.assertNotIn("ftp", opener.handle_open)
        self.assertNotIn("data", opener.handle_open)
        self.assertIn("http", opener.handle_open)
        self.assertIn("https", opener.handle_open)
        for h in opener.handlers:
            self.assertNotIsInstance(h, c.urllib.request.FileHandler)
            self.assertNotIsInstance(h, c.urllib.request.FTPHandler)

    def test_decompress_bomb_limited(self):
        c = self.cdn
        old = c.MAX_DECOMPRESS_BYTES
        c.MAX_DECOMPRESS_BYTES = 1000
        try:
            bomb_gz = gzip.compress(b"A" * 5000)
            with self.assertRaises(c.MediaTooLargeError):
                c._decompress(bomb_gz, "gzip")
            bomb_z = zlib.compress(b"B" * 5000)
            with self.assertRaises(c.MediaTooLargeError):
                c._decompress(bomb_z, "deflate")
            small = b"hello world" * 10
            self.assertEqual(c._decompress(gzip.compress(small), "gzip"), small)
            self.assertEqual(c._decompress(zlib.compress(small), "deflate"), small)
        finally:
            c.MAX_DECOMPRESS_BYTES = old

    def test_unique_temp_names_and_no_part_leftovers(self):
        c = self.cdn
        out = self.tmp / "unique"
        out.mkdir()
        names = []
        real_mkstemp = tempfile.mkstemp

        def spy_mkstemp(*a, **k):
            fd, name = real_mkstemp(*a, **k)
            names.append(os.path.basename(name))
            return fd, name

        with mock.patch.object(c.tempfile, "mkstemp", side_effect=spy_mkstemp):
            self.assertTrue(c._atomic_write(out / "same.jpg", b"one"))
            self.assertTrue(c._atomic_write(out / "same.jpg", b"two"))
            # 分块解密临时文件也走 mkstemp
            key = 12345
            plain = b"P" * 50_000
            ks = c.isaac.keystream(key, len(plain))
            enc = bytes(a ^ b for a, b in zip(plain, ks))
            src = out / "enc.bin"
            src.write_bytes(enc)
            c.decrypt_isaac_file(src, out / "dec.bin", key)
        self.assertEqual((out / "same.jpg").read_bytes(), b"two")
        self.assertEqual((out / "dec.bin").read_bytes(), plain)
        self.assertGreaterEqual(len(names), 3)
        self.assertEqual(len(set(names)), len(names), "并发临时名必须唯一")
        self.assertTrue(all(n.endswith(".part") for n in names))
        self.assertEqual(list(out.glob("*.part")), [])

    def test_concurrent_atomic_write(self):
        c = self.cdn
        out = self.tmp / "conc"
        out.mkdir()
        payloads = [f"payload-{i}-".encode() * 100 for i in range(8)]

        def worker(i):
            return c._atomic_write(out / "target.jpg", payloads[i])

        with ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(worker, range(8)))
        self.assertTrue(all(results))
        self.assertIn((out / "target.jpg").read_bytes(), payloads)
        self.assertEqual(list(out.glob("*.part")), [])

    def test_fetch_emoji_rejects_non_cdn_without_network(self):
        c = self.cdn
        called = []
        old_fetch = c.fetch
        c.fetch = lambda *a, **k: called.append(1) or (b"", {})
        try:
            r = c.fetch_emoji({"url": "http://evil.example.com/a.gif",
                               "encrypt_url": "https://evil.example.com/b"})
        finally:
            c.fetch = old_fetch
        self.assertFalse(r["ok"])
        self.assertIn("非微信 CDN", r["error"] or "")
        self.assertEqual(called, [], "非 CDN 地址不得发起下载")

    def test_fetch_dest_streams_to_file_and_fetch_media_caches(self):
        c = self.cdn
        jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 200 + b"\xff\xd9"
        old_fetch_obj = c.fetch
        try:
            # 1) fetch(dest=...) 流式落盘，返回 (None, headers)
            dest = self.tmp / "dl.bin"
            with mock.patch.object(c.urllib.request, "build_opener",
                                   return_value=_FakeOpener(jpeg)):
                body, headers = c.fetch("https://shmmsns.qpic.cn/mmsns/a/0",
                                        dest=dest)
            self.assertIsNone(body)
            self.assertEqual(dest.read_bytes(), jpeg)
            # 2) fetch_media 在 cache_dir + 原始 fetch 下走文件模式并落缓存
            cache = self.tmp / "sns_cache"
            with mock.patch.object(c.urllib.request, "build_opener",
                                   return_value=_FakeOpener(jpeg)):
                r = c.fetch_media("https://shmmsns.qpic.cn/mmsns/a/0?token=t",
                                  cache_dir=cache, hosts=1)
            self.assertTrue(r["ok"], r.get("error"))
            self.assertEqual(r["ext"], "jpg")
            self.assertEqual(r["data"], jpeg)
            self.assertTrue(list(cache.glob("*.jpg")))
            self.assertEqual(list(cache.glob("*.raw")), [])
            self.assertEqual(list(cache.glob("*.dec")), [])
            self.assertEqual(list(cache.glob("*.part")), [])
        finally:
            c.fetch = old_fetch_obj


class TestVoiceDiscoveryAndRedaction(IsolatedRootCase):

    def test_resource_roots_do_not_include_cwd(self):
        from siwx import voice
        old_cwd = os.getcwd()
        try:
            os.chdir(self.tmp)
            roots = [Path(r).resolve() for r in voice._resource_roots()]
        finally:
            os.chdir(old_cwd)
        self.assertNotIn(self.tmp.resolve(), roots)

    def test_generic_decoder_and_dot_not_discovered(self):
        from siwx import voice
        app = self.tmp / "app_generic"
        for sub in ("bin", "vendor", "vendor/silk-decoder"):
            d = app / sub
            d.mkdir(parents=True)
            for name in ("decoder", "decoder.exe"):
                (d / name).write_bytes(b"fake")
        with mock.patch.object(voice, "_resource_roots", lambda: [app]), \
                mock.patch.dict(os.environ, {"SIWX_SILK_DECODER": ""}), \
                mock.patch.object(voice.shutil, "which") as which:
            which.return_value = None
            cands = voice._decoder_candidates()
        self.assertEqual(cands, [], "通用名 decoder / '.' 目录不得被自动发现")
        names = [call.args[0] for call in which.call_args_list]
        self.assertNotIn("decoder", names)

    def test_named_bundled_decoder_discovered_and_cached(self):
        from siwx import voice
        app = self.tmp / "app_named"
        vendor = app / "vendor" / "silk-decoder" / "windows"
        vendor.mkdir(parents=True)
        exe = vendor / ("silk_v3_decoder.exe" if os.name == "nt"
                        else "silk_v3_decoder")
        exe.write_bytes(b"fake")
        with mock.patch.object(voice, "_resource_roots", lambda: [app]), \
                mock.patch.dict(os.environ, {"SIWX_SILK_DECODER": ""}), \
                mock.patch.object(voice.shutil, "which") as which:
            which.return_value = None
            c1 = voice._decoder_candidates()
            c2 = voice._decoder_candidates()
            self.assertEqual(which.call_count, 3, "候选列表应命中缓存")
        self.assertTrue(c1)
        self.assertEqual(c1[0][1], [str(exe)])
        self.assertTrue(c1[0][0].startswith("bundled:"))
        self.assertEqual(c1, c2)

    def test_error_text_redacts_temp_dir(self):
        from siwx import voice
        tmp_root = tempfile.gettempdir()
        msg = f"cannot open {tmp_root}/siwx_voice_x/input.silk"
        red = voice._redact_tmp_paths(msg)
        self.assertNotIn(tmp_root, red)
        self.assertIn("<tmp>", red)

        fake_pilk = types.ModuleType("pilk")

        def boom(src, dst):
            raise RuntimeError(f"decode failed: {src}")

        fake_pilk.decode = boom
        with mock.patch.dict(sys.modules, {"pilk": fake_pilk}):
            pcm, err, engine = voice._decode_silk_to_pcm_with_pilk(b"#!SILK_V3x")
        self.assertIsNone(pcm)
        self.assertEqual(engine, "pilk")
        self.assertNotIn(tmp_root, err)
        self.assertIn("<tmp>", err)


class TestWxMapsTtlAndValidation(IsolatedRootCase):

    def setUp(self):
        super().setUp()
        from siwx import wx_maps
        wx_maps.reset()

    def tearDown(self):
        from siwx import wx_maps
        wx_maps.reset()
        super().tearDown()

    def test_failure_ttl_recovery_not_permanent_none(self):
        from siwx import wx_maps
        clock = {"t": 1000.0}
        fake_time = types.SimpleNamespace(time=lambda: clock["t"])
        good = b"\x89PNG\r\n\x1a\n" + b"x" * 200
        calls = []

        def flaky(key):
            calls.append(key)
            if len(calls) == 1:
                raise OSError("offline")
            return good

        with mock.patch.object(wx_maps, "time", fake_time), \
                mock.patch.object(wx_maps, "_fetch_tile", side_effect=flaky):
            self.assertEqual(wx_maps.datauris({"15/1/2"}), {})
            # 失败不写 _CACHE（不永久缓存 None）
            self.assertNotIn("15/1/2", wx_maps._CACHE)
            # 冷却期内不重试
            self.assertEqual(wx_maps.datauris({"15/1/2"}), {})
            self.assertEqual(len(calls), 1)
            # TTL 到期后放行探测并恢复
            clock["t"] += wx_maps._DISABLE_COOLDOWN + 1
            out = wx_maps.datauris({"15/1/2"})
        self.assertIn("15/1/2", out)
        self.assertTrue(out["15/1/2"].startswith("data:image/png;base64,"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(base64.b64decode(out["15/1/2"].split(",", 1)[1]), good)

    def test_cache_capacity_bound(self):
        from siwx import wx_maps
        good = b"\x89PNG\r\n\x1a\n" + b"y" * 150
        with mock.patch.object(wx_maps, "_CACHE_MAX", 2), \
                mock.patch.object(wx_maps, "_fetch_tile", return_value=good):
            out = wx_maps.datauris({"15/1/1", "15/1/2", "15/1/3"})
        self.assertEqual(len(out), 3)
        self.assertLessEqual(len(wx_maps._CACHE), 2)
        self.assertNotIn("15/1/1", wx_maps._CACHE)   # 最早条目被 LRU 淘汰

    def test_fetch_tile_limits_size_and_checks_signature(self):
        from siwx import wx_maps
        valid = b"\x89PNG\r\n\x1a\n" + b"\x00" * 150
        with mock.patch.object(wx_maps, "_MAX_TILE_BYTES", 200):
            with mock.patch.object(wx_maps.urllib.request, "urlopen",
                                   return_value=_Resp(valid)):
                self.assertEqual(wx_maps._fetch_tile("15/1/2"), valid)
            html = b"<html>" + b"x" * 200
            with mock.patch.object(wx_maps.urllib.request, "urlopen",
                                   return_value=_Resp(html)):
                self.assertIsNone(wx_maps._fetch_tile("15/1/2"))
            big = b"\x89PNG\r\n\x1a\n" + b"\x00" * 400
            with mock.patch.object(wx_maps.urllib.request, "urlopen",
                                   return_value=_Resp(big)):
                self.assertIsNone(wx_maps._fetch_tile("15/1/2"))
        self.assertIsNone(wx_maps._fetch_tile("bad-key"))


if __name__ == "__main__":
    unittest.main()
