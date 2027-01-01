"""回归测试（核心导出）：多格式导出、want_messages 关闭、zip 路径、server_id 透传、流式 HTML、取消、补生成与完整性报告。"""
import json
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from tests._reg_helpers import tomllib, _msg_table, make_account, TempRootCase
from siwx import exporter
from tests import fixtures as fx


class TestExport(TempRootCase):

    def _export(self, fmt, **kw):
        acc, account, chat = self.acc, self.account, self.chat
        return exporter.run_export(
            acc, account, chat, self.display, fmt,
            want_messages=True, want_media=kw.pop("media", False),
            want_avatars=kw.pop("avatars", False),
            export_root=self.tmp / "exports", pack="none",
            progress=lambda p, m: None)

    def setUp(self):
        super().setUp()
        self.acc, self.account, self.chat = make_account(self.tmp, n_texts=12)
        self.display = "测试会话名ABC"

    def test_all_formats_embed_display_name(self):
        for fmt in ("json", "html", "txt", "csv", "markdown",
                    "toml", "sqlite", "xlsx"):
            with self.subTest(fmt=fmt):
                res = self._export(fmt)
                self.assertIn(self.display, Path(res["export_dir"]).name)
                self.assertIn(self.display, Path(res["file"]).name)
                self.assertTrue(Path(res["file"]).is_file())
                self.assertEqual(res["message_count"], 12)

    def test_html_export_not_broken(self):
        """修复前会抛 KeyError: 'displayName'。"""
        res = self._export("html")
        html = Path(res["file"]).read_text(encoding="utf-8")
        self.assertIn("window.CHAT_DATA", html)
        i = html.index("window.CHAT_DATA = ") + len("window.CHAT_DATA = ")
        data, _ = json.JSONDecoder().raw_decode(html[i:])
        meta = data["meta"]
        self.assertEqual(meta["sessionName"], self.display)
        self.assertEqual(meta["sessionId"], self.chat)
        self.assertGreater(meta["dateRange"]["start"], 0)
        self.assertGreater(meta["dateRange"]["end"], 0)
        self.assertEqual(meta["messageCount"], len(data["messages"]))

    def test_json_session_has_no_internal_keys(self):
        res = self._export("json")
        d = json.loads(Path(res["file"]).read_text(encoding="utf-8"))
        self.assertNotIn("_avatar_map", d["session"])
        for k in d["session"]:
            self.assertFalse(k.startswith("_"), f"内部键泄漏: {k}")

    def test_toml_export_is_parseable(self):
        """P1-4：旧实现把 bool 拼成 Python 的 True/False，tomllib 直接报错。"""
        if tomllib is None:
            self.skipTest("tomllib 需要 Python 3.11+")
        res = self._export("toml")
        data = tomllib.loads(Path(res["file"]).read_text(encoding="utf-8"))
        self.assertIs(data["session"]["isGroup"], False)
        self.assertEqual(data["session"]["messageCount"], 12)
        self.assertEqual(len(data["messages"]), 12)
        for msg in data["messages"]:
            self.assertIsInstance(msg["isSend"], int)
            self.assertIsInstance(msg["localId"], int)
            self.assertIn("第 ", msg["content"])
        self.assertIn("第 0 条消息", [m["content"] for m in data["messages"]])

    def test_toml_group_session_keeps_boolean_type(self):
        """群聊 isGroup=true 必须是 TOML 布尔，而不是被序列化成字符串。"""
        if tomllib is None:
            self.skipTest("tomllib 需要 Python 3.11+")
        acc, account, chat = make_account(
            self.tmp / "group_root", chat=fx.DEMO_GROUP_IDS[0], n_texts=3)
        res = exporter.run_export(
            acc, account, chat, "群聊A", "toml",
            want_messages=True, want_media=False, want_avatars=False,
            export_root=self.tmp / "toml_group", pack="none")
        data = tomllib.loads(Path(res["file"]).read_text(encoding="utf-8"))
        self.assertIs(data["session"]["isGroup"], True)
        self.assertEqual(len(data["messages"]), 3)
        self.assertTrue(all(isinstance(m["isSend"], int)
                            for m in data["messages"]))

    def test_multi_export_creates_separate_dirs(self):
        """修复前所有会话都写进同一个 "_" 目录。"""
        acc, account, chat = self.acc, self.account, self.chat
        res = exporter.run_export_multi(
            acc, account,
            [{"chat": chat, "display": "会话甲"}, {"chat": chat, "display": "会话乙"}],
            fmt="json", want_media=False, want_avatars=False,
            export_root=self.tmp / "multi", pack="folder")
        self.assertEqual(res["ok_count"], 2)
        names = sorted(p.name for p in Path(res["total_dir"]).iterdir() if p.is_dir())
        self.assertEqual(len(names), 2, f"目录未按会话隔离: {names}")

    def test_multi_format_export_writes_all_files(self):
        """fmt 传列表时应一次写出多种格式，统计与清单口径不翻倍。"""
        res = self._export(["json", "html"])
        files = [Path(f) for f in res["files"]]
        self.assertEqual([f.suffix for f in files], [".json", ".html"])
        for f in files:
            self.assertTrue(f.is_file(), f"缺产物: {f}")
        # P2-1：message_count 是单遍逻辑条数（12），不是两种格式之和；
        # 实际写入总量另由 written_total 给出（24）
        self.assertEqual(res["message_count"], 12)
        self.assertEqual(res["written_total"], 24)
        manifest = json.loads(
            (Path(res["export_dir"]) / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["files"]), 2)
        self.assertEqual(manifest["collected_count"], 12)
        self.assertEqual(manifest["written_count"], 12)
        self.assertEqual(manifest["written_total"], 24)
        # 解析统计按消息数计（12 条），不随格式数翻倍
        self.assertEqual(sum(manifest["parse"]["type_counts"].values()), 12)

    def test_multi_format_via_run_export_multi(self):
        """run_export_multi 透传格式列表。"""
        acc, account, chat = self.acc, self.account, self.chat
        res = exporter.run_export_multi(
            acc, account, [{"chat": chat, "display": self.display}],
            fmt=["json", "txt"], want_media=False, want_avatars=False,
            export_root=self.tmp / "multi_fmt", pack="folder")
        self.assertEqual(res["ok_count"], 1)
        sess = res["sessions"][0]
        self.assertEqual(len(sess["files"]), 2)
        self.assertTrue(all(Path(f).is_file() for f in sess["files"]))
        # P2-1：多格式聚合也按单遍条数计，不随格式数翻倍
        self.assertEqual(sess["message_count"], 12)
        self.assertEqual(res["message_count"], 12)

    def test_multi_report_includes_size_duration_and_zip_size(self):
        """报告逐会话带产物大小与耗时；整体 zip 带大小（前端结果面板展示用）。"""
        acc, account, chat = self.acc, self.account, self.chat
        res = exporter.run_export_multi(
            acc, account, [{"chat": chat, "display": self.display}],
            fmt="json", want_media=False, want_avatars=False,
            export_root=self.tmp / "multi_report", pack="single")
        sess = res["sessions"][0]
        self.assertGreater(sess["size_bytes"], 0)
        self.assertGreaterEqual(sess["duration_ms"], 0)
        self.assertTrue(res["zip"])
        self.assertGreater(res["zip_size"], 0)


class TestExportWantMessagesOff(TempRootCase):
    """P2-3 回归：want_messages=False（UI 取消"消息记录"）时不能只透传——
    8 种格式都不得写出消息正文，但仍要生成可用的产物（文件头/表结构/
    成员表）与会话元数据，计数口径与 P2-1 的单遍条数一致（0）。"""

    def setUp(self):
        super().setUp()
        self.acc, self.account, self.chat = make_account(self.tmp, n_texts=6)
        self.display = "测试会话名ABC"

    def _export(self, fmt):
        return exporter.run_export(
            self.acc, self.account, self.chat, self.display, fmt,
            want_messages=False, want_media=False, want_avatars=False,
            export_root=self.tmp / "exports", pack="none",
            progress=lambda p, m: None)

    def test_json_messages_empty_and_counts_zero(self):
        res = self._export("json")
        self.assertEqual(res["message_count"], 0)
        self.assertEqual(res["written_total"], 0)
        d = json.loads(Path(res["file"]).read_text(encoding="utf-8"))
        self.assertEqual(d["messages"], [])
        self.assertEqual(d["session"]["messageCount"], 0)
        manifest = json.loads(
            (Path(res["export_dir"]) / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["written_count"], 0)
        self.assertEqual(manifest["written_total"], 0)
        self.assertEqual(manifest["collected_count"], 6)

    def test_html_keeps_frame_but_no_message_body(self):
        """非流式格式（HTML）仍写头/尾/成员表，只是没有消息。"""
        res = self._export("html")
        html = Path(res["file"]).read_text(encoding="utf-8")
        blob = html.split("window.CHAT_DATA = ", 1)[1].split(";</script>", 1)[0]
        data = json.loads(blob)
        self.assertEqual(data["messages"], [])
        self.assertEqual(data["meta"]["messageCount"], 0)
        self.assertTrue(data["members"], "成员表应仍由第一遍 senders 生成")
        self.assertIn("const MSG_COUNT = 0;", html)
        self.assertNotIn("第 0 条消息", html)

    def test_toml_parseable_without_messages(self):
        if tomllib is None:
            self.skipTest("tomllib 需要 Python 3.11+")
        res = self._export("toml")
        text = Path(res["file"]).read_text(encoding="utf-8")
        data = tomllib.loads(text)
        self.assertEqual(data["session"]["messageCount"], 0)
        self.assertNotIn("messages", data)
        self.assertNotIn("第 0 条消息", text)

    def test_all_formats_write_file_with_zero_count(self):
        for fmt in ("json", "html", "txt", "csv", "markdown", "toml",
                    "sqlite", "xlsx"):
            with self.subTest(fmt=fmt):
                res = self._export(fmt)
                self.assertEqual(res["message_count"], 0)
                self.assertTrue(Path(res["file"]).is_file(), f"缺产物: {fmt}")

    def test_sqlite_keeps_schema_without_rows(self):
        res = self._export("sqlite")
        conn = sqlite3.connect(res["file"])
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM session").fetchone()[0], 1)
        finally:
            conn.close()

    def test_xlsx_keeps_header_only(self):
        from openpyxl import load_workbook
        res = self._export("xlsx")
        wb = load_workbook(res["file"], read_only=True)
        try:
            rows = list(wb.active.iter_rows(values_only=True))
        finally:
            wb.close()
        # write_only 产物没有 dimension，max_row 为 None，按实际行数断言
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][:3], ("localId", "时间", "类型"))


class TestZipPackFileDeadLink(TempRootCase):
    """run_export 打包 zip 后删除整个导出目录，但返回值 file 仍指向
    目录内已删除的文件。「每会话一个 ZIP」（pack="each" → 每会话
    run_export(pack="zip")）模式下前端拿它渲染"下载文件"链接，点击
    必然 404。打包后 file 必须置空。"""

    def test_zip_pack_file_is_none_and_zip_exists(self):
        acc, account, chat = make_account(self.tmp)
        from siwx.exporter import run_export
        res = run_export(acc, account, chat, "联系人B", "json",
                         export_root=self.tmp / "exports", pack="zip")
        self.assertIsNone(res["file"], "zip 打包删除目录后 file 不应再指向死路径")
        self.assertTrue(Path(res["zip"]).is_file())
        # 不打包时 file 正常返回
        res2 = run_export(acc, account, chat, "联系人B", "json",
                          export_root=self.tmp / "exports", pack="none")
        self.assertTrue(Path(res2["file"]).is_file())


class TestExportServerIdPassthrough(TempRootCase):
    """P1-1 回归：_shard_iter 此前解包出 server_id 却丢弃，
    message_stream 重组 row 时写死 None——导出 platformMessageId 恒空串、
    语音导出 svr_id 恒 0（voice.get_voice 少一条命中路径）。"""

    def test_platform_message_id_not_empty(self):
        acc, account, chat = make_account(self.tmp, n_texts=5)
        from siwx.export_stream import message_stream
        msgs = list(message_stream(acc, chat, account=account))
        self.assertEqual(len(msgs), 5)
        for m in msgs:
            self.assertTrue(m["platformMessageId"],
                            "platformMessageId 不应再恒为空串")


class TestHtmlStreamingExport(TempRootCase):
    """P1-2 回归：HTML 导出改真流式后，产出与全量 build_chat_data 路线
    数据等价（CHAT_DATA JSON 可解析、消息数一致、正文完整）。"""

    def test_streamed_html_data_matches(self):
        import json as _json
        import re as _re
        acc, account, chat = make_account(self.tmp, n_texts=8)
        from siwx.exporter import run_export
        res = run_export(acc, account, chat, "测试会话", "html",
                         want_media=False, want_avatars=False,
                         export_root=self.tmp / "exports", pack="folder")
        html = Path(res["file"]).read_text(encoding="utf-8")
        # 真流式产出的 CHAT_DATA 仍是合法 JSON（meta/members/messages 完整）
        blob = html.split("window.CHAT_DATA = ", 1)[1].split(";</script>", 1)[0]
        data = _json.loads(blob)
        self.assertEqual(data["meta"]["messageCount"], 8)
        self.assertEqual(len(data["messages"]), 8)
        self.assertEqual(data["messages"][0]["content"], "第 0 条消息")
        # JS 渲染器依赖的头部/尾部结构未被流式改写破坏
        self.assertIn("const MSG_COUNT = 8;", html)
        self.assertIn("</html>", html)


class TestExportCancel(unittest.TestCase):
    """协作式取消（台账 §二-2）：多会话导出优雅停止，报告带 cancelled，
    已完成会话的产物语义保留（以假 run_export 验证循环与报告逻辑）。"""

    def test_cancelled_midway_raises_and_reports(self):
        """第 2 个会话抛 ExportCancelled → 停止循环，cancelled=True、ok_count=1。"""
        from siwx import exporter
        calls = []

        def fake_run(*a, **k):
            calls.append(k.get("folder_name"))
            if len(calls) == 1:
                return {"message_count": 5, "duration_ms": 1}
            raise exporter.ExportCancelled("导出已取消")

        with mock.patch.object(exporter, "run_export", side_effect=fake_run), \
             tempfile.TemporaryDirectory() as td:
            res = exporter.run_export_multi(
                Path(td), "wxid_test_owner",
                [{"chat": "wxid_test_a", "display": "A"},
                 {"chat": "wxid_test_b", "display": "B"},
                 {"chat": "wxid_test_c", "display": "C"}],
                fmt="json", progress=lambda p, m: None)
        self.assertTrue(res["cancelled"])
        self.assertEqual(res["ok_count"], 1)
        self.assertEqual(len(res["sessions"]), 1)
        self.assertEqual(calls, ["01_A", "02_B"])  # 会话 2 执行中取消，会话 3 未启动

    def test_flag_checked_before_each_chat(self):
        """取消探针在每个会话开始前检查：置位后剩余会话不启动。"""
        from siwx import exporter
        n = {"v": 0}

        def fake_run(*a, **k):
            return {"message_count": 1, "duration_ms": 1}

        def probe():
            n["v"] += 1
            return n["v"] > 2                   # 会话 1、2 放行，3 取消

        with mock.patch.object(exporter, "run_export", side_effect=fake_run), \
             tempfile.TemporaryDirectory() as td:
            res = exporter.run_export_multi(
                Path(td), "wxid_test_owner",
                [{"chat": "a"}, {"chat": "b"}, {"chat": "c"}],
                fmt="json", progress=lambda p, m: None, should_cancel=probe)
        self.assertTrue(res["cancelled"])
        self.assertEqual(res["ok_count"], 2)

    def test_decrypt_serial_cancel(self):
        """串行媒体解密逐张检查取消探针。"""
        from siwx import exporter
        with self.assertRaises(exporter.ExportCancelled):
            exporter._decrypt_media_serial(
                Path("acc"), "wxid_test_owner", "wxid_test_peer",
                [("a" * 32, None, 1, 1, "wxid_test_peer")],
                Path("dest"), None, should_cancel=lambda: True)


class TestChannelsExportEntry(unittest.TestCase):
    """视频号卡片导出透传（台账 §二-3）：_msg_entry 携带 channels，
    渲染分支由 renderer.js renderFinder 承担（前端）。"""

    CHANNELS = {"nickname": "合成频道", "desc": "合成描述",
                "cover": "https://cdn.invalid/c.jpg", "avatar": "",
                "duration": 75, "mediaCount": 1, "nonce": "nonce_x"}

    def _msg(self):
        return {"createTime": 1, "senderUsername": "wxid_test_friend",
                "senderDisplayName": "测试好友", "localType": 49,
                "content": "[视频号] 合成描述",
                "rawContent": '<msg><appmsg type="51"></appmsg></msg>',
                "isSend": 0, "channels": self.CHANNELS}

    def test_msg_entry_carries_channels(self):
        from siwx.html_template import _msg_entry
        e = _msg_entry(self._msg())
        self.assertEqual(e["channels"]["nickname"], "合成频道")
        self.assertEqual(e["channels"]["duration"], 75)

    def test_msg_entry_without_channels_omits_key(self):
        from siwx.html_template import _msg_entry
        m = self._msg()
        m["channels"] = None
        self.assertNotIn("channels", _msg_entry(m))


class TestConvertDirReport(unittest.TestCase):
    """方案 A（结果面板一键补生成）：结构化报告 + 取消 + CLI int 契约不变。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "export"
        sess = self.root / "01_测试会话"
        sess.mkdir(parents=True)
        (sess / "测试会话_20261011_120000_000.json").write_text(json.dumps({
            "session": {"wxid": "wxid_test_friend",
                        "displayName": "测试会话", "type": "私聊",
                        "platform": "wechat", "isGroup": False,
                        "ownerId": "wxid_test_owner",
                        "firstTimestamp": 1000, "lastTimestamp": 2000,
                        "messageCount": 1},
            "messages": [{"localId": 1, "platformMessageId": "1",
                          "createTime": 1000, "localType": 1,
                          "typeName": "文本", "rawContent": "你好",
                          "content": "你好", "isSend": 0,
                          "senderUsername": "wxid_test_friend",
                          "senderDisplayName": "测试好友",
                          "md5": None, "bubbleMd5": None, "voice": None,
                          "sticker": None, "channels": None, "quote": None,
                          "link": None, "record": None}],
        }, ensure_ascii=False), encoding="utf-8")
        (sess / "manifest.json").write_text(json.dumps({
            "generator": "stories-in-wx", "written_count": 1,
            "parse": {}, "media": {},
        }, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_report_structured(self):
        from siwx.json_export_convert import convert_dir_report
        r = convert_dir_report(self.root, ["md"])
        self.assertEqual((r["total"], r["ok"], r["failed"], r["skipped"]),
                         (1, 1, 0, 0))
        self.assertFalse(r["cancelled"])
        self.assertTrue((self.root / "01_测试会话"
                         / "测试会话_20261011_120000_000.md").is_file())

    def test_report_cancelled_gracefully(self):
        from siwx.json_export_convert import convert_dir_report
        r = convert_dir_report(self.root, ["md"], overwrite=True,
                               should_cancel=lambda: True)
        self.assertTrue(r["cancelled"])
        self.assertEqual(r["ok"], 0)

    def test_cli_int_contract_unchanged(self):
        """convert_dir 对 CLI/旧调用方仍返回 int（0=无失败）。"""
        from siwx.json_export_convert import convert_dir
        self.assertEqual(convert_dir(self.root, ["md"]), 0)


class TestExportIntegrityPassthrough(TempRootCase):
    """审计 B1：parse（兜底文案/引用解析失败等）与 media（requested/ok/skipped）
    计数此前只进 manifest.json——pack="zip" 时 export_dir 被 rmtree，manifest
    随之消失，结果面板什么都显示不出来。修复后返回值是唯一幸存通道；
    run_export_multi 的 per-session results 此前还缺 truncated（前端死信号）。"""

    def test_run_export_zip_keeps_parse_and_media(self):
        """zip 打包删除 export_dir 后，返回值仍带 parse/media 完整计数。"""
        acc, account, chat = make_account(self.tmp, n_texts=12, include_images=True)
        res = exporter.run_export(acc, account, chat, "联系人B", "json",
                                  want_media=True, want_avatars=False,
                                  export_root=self.tmp / "exports", pack="zip")
        # zip 路径下 manifest.json 已随 export_dir 被删，只剩返回值
        self.assertTrue(Path(res["zip"]).is_file())
        self.assertFalse((Path(res["export_dir"]) / "manifest.json").exists())
        # parse：12 条消息（9 文本 + 3 图片位）；"[图片]" 占位计入兜底文案
        self.assertEqual(sum(res["parse"]["type_counts"].values()), 12)
        self.assertEqual(res["parse"]["fallback_labels"], 3)
        self.assertEqual(res["parse"]["quote_failed"], 0)
        # media：键名与 manifest 现有字段一致；include_images 每 5 条 1 张图
        # （i=0,5,10 → 3 张），无真实密钥全部解不出 → requested=3 / ok=0
        m = res["media"]
        self.assertEqual(m["images_requested"], 3)
        self.assertEqual(m["images_ok"], 0)
        self.assertEqual(m["videos_requested"], 0)
        self.assertEqual(m["files_requested"], 0)

    def test_run_export_multi_sessions_and_aggregate(self):
        """批量路径：per-session results 带 parse/media/truncated，聚合求和。"""
        acc, account, chat = make_account(self.tmp, n_texts=12)
        res = exporter.run_export_multi(
            acc, account,
            [{"chat": chat, "display": "会话甲"}, {"chat": chat, "display": "会话乙"}],
            fmt="json", export_root=self.tmp / "multi", pack="folder")
        for s in res["sessions"]:
            self.assertEqual(s["message_count"], 12)
            # truncated 此前整体缺失 → 前端截断提示在批量路径是死信号
            # （P3-8 口径：无截断也按格式记 0）
            self.assertEqual(s["truncated"], {"json": 0})
            self.assertEqual(s["parse"]["fallback_labels"], 0)
            self.assertIn("images_requested", s["media"])
        # 聚合：parse 各键跨会话求和（12 条 × 2 会话 = 24）
        self.assertEqual(sum(res["parse"]["type_counts"].values()), 24)
        self.assertEqual(res["parse"]["fallback_labels"], 0)
        self.assertEqual(res["media"]["images_requested"], 0)
        self.assertEqual(res["truncated"], {"json": 0})

    def test_truncated_propagates_through_multi_report(self):
        """截断计数走通全链路：xlsx 单元格超限 → per-session 与聚合都可见。"""
        acc, account, chat = make_account(self.tmp, n_texts=1)
        conn = sqlite3.connect(acc / "message" / "message_0.db")
        # XLSX_CELL_LIMIT=30000：塞一条 30001 字符消息触发截断
        conn.execute("INSERT INTO " + _msg_table(chat) +
                     " VALUES (99, 1099, 1, 1700000099, 0, 1, ?, NULL)",
                     ("超" * 30001,))
        conn.commit()
        conn.close()
        res = exporter.run_export_multi(acc, account, [{"chat": chat}],
                                        fmt="xlsx",
                                        export_root=self.tmp / "trunc",
                                        pack="folder")
        self.assertEqual(res["sessions"][0]["truncated"], {"xlsx": 1})
        self.assertEqual(res["truncated"], {"xlsx": 1})


if __name__ == "__main__":
    unittest.main(verbosity=2)
