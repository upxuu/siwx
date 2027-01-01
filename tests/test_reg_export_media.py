"""回归测试（导出媒体附件）：表情包、媒体导出、类型门禁、合并转发子项媒体/语音与视频/文件附件导出。"""
import json
import sqlite3
import unittest
from unittest import mock
from pathlib import Path

from tests._reg_helpers import _msg_table, make_account, TempRootCase
from siwx import exporter


class TestStickerExport(TempRootCase):
    """47 消息本地缓存解不开（微信私有封装），导出端按 cdnurl 下载兜底；
    渲染器侧 raw XML 的 &amp; 必须解码，否则表情 URL 带 &amp; 请求 → 400。"""

    GIF = b"GIF89a" + b"\x00" * 16

    def test_collect_metadata_gathers_sticker_urls(self):
        acc, account, chat = make_account(self.tmp, n_texts=1)
        db = acc / "message" / "message_0.db"
        conn = sqlite3.connect(db)
        raw = ('<msg><emoji md5="a" cdnurl="http://wxapp.tc.qq.com/x?m=1&amp;filekey=2" '
               'width="240" height="240" /></msg>').encode("utf-8")
        conn.execute("INSERT INTO " + _msg_table(chat) +
                     " VALUES (13, 1013, 47, 1700000012, 0, 1, ?, NULL)", (raw,))
        conn.commit(); conn.close()
        from siwx.exporter import _collect_metadata
        res = _collect_metadata(acc, chat, None, None, account, None)
        stickers = res[6]
        self.assertEqual(len(stickers), 1)
        md5, bm, lid, ts, url = stickers[0]
        self.assertEqual((lid, ts), (13, 1700000012))
        # Python 端解析已把 &amp; 还原为 &；渲染器侧同样要解码（模板已含 xmlDec）
        self.assertEqual(url, "http://wxapp.tc.qq.com/x?m=1&filekey=2")

    def test_sticker_download_fallback(self):
        from siwx.exporter import _export_sticker_media, _media_key
        stickers = [
            ("a" * 32, "", 1, 1700000001, "http://wxapp.tc.qq.com/s1"),
            ("b" * 32, "", 2, 1700000002, "http://wxapp.tc.qq.com/s2"),
            ("c" * 32, "", 3, 1700000003, "http://evil.example.com/s3"),
        ]
        media_map = {_media_key("b" * 32, "", 2, 1700000002): "media/already.jpg"}

        def fake_fetch(spec, timeout=None, **kw):
            self.assertEqual(spec["url"], "http://wxapp.tc.qq.com/s1")
            return {"ok": True, "data": self.GIF, "ext": "gif"}

        dest = self.tmp / "media"
        with mock.patch.object(exporter.sns_cdn, "fetch_emoji", fake_fetch):
            ok = _export_sticker_media(dest, stickers, media_map)
        self.assertEqual(ok, 1)
        f = dest / ("emoji_0000_" + "a" * 12 + ".gif")
        self.assertTrue(f.is_file())
        self.assertEqual(f.read_bytes(), self.GIF)
        # 白名单外域名跳过、已有媒体的跳过
        self.assertEqual(len(list(dest.iterdir())), 1)
        self.assertNotIn(_media_key("c" * 32, "", 3, 1700000003), media_map)

    def test_sticker_download_failure_recorded(self):
        from siwx.exporter import _export_sticker_media
        stickers = [("d" * 32, "", 4, 1700000004, "http://wxapp.tc.qq.com/s4")]
        with mock.patch.object(exporter.sns_cdn, "fetch_emoji",
                               lambda spec, **kw: {"ok": False, "error": "下载失败"}):
            ok = _export_sticker_media(self.tmp / "media", stickers, {})
        self.assertEqual(ok, 0)
        self.assertFalse((self.tmp / "media").exists() and
                         any((self.tmp / "media").iterdir()))


class TestMediaExport(TempRootCase):

    def setUp(self):
        super().setUp()
        self.acc, self.account, self.chat = make_account(self.tmp, n_texts=6)

    def test_extension_follows_actual_content(self):
        """扩展名必须取自 ctype 子类型（如 image/png -> .png, image/webp -> .webp）。"""
        from siwx import exporter as ex

        cases = [
            ("image/png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, ".png"),
            ("image/webp", b"RIFF" + b"\x00" * 32, ".webp"),
        ]
        old = ex.media.get_image
        try:
            dest = self.tmp / "media_out"
            dest.mkdir(parents=True, exist_ok=True)
            for ctype, payload, suffix in cases:
                with self.subTest(ctype=ctype):
                    ex.media.get_image = lambda *a, p=payload, c=ctype, **kw: (p, c)
                    out, reason = ex._try_decrypt(
                        str(self.acc), self.account, self.chat,
                        "a" * 32, None, 1, 1_700_000_000,
                        dest / "0000_aaaaaaaaaaaa.jpg")
                    self.assertIsNotNone(out)
                    self.assertEqual(reason, "")
                    self.assertEqual(out.suffix, suffix)
                    self.assertTrue(out.is_file())
        finally:
            ex.media.get_image = old

    def test_unknown_ctype_fails_explicitly(self):
        """无法识别的 ctype 显式失败，不静默落成 .jpg。"""
        from siwx import exporter as ex

        old = ex.media.get_image
        ex.media.get_image = lambda *a, **kw: (b"\x00" * 32, "application/json")
        try:
            out, reason = ex._try_decrypt(str(self.acc), self.account, self.chat,
                                          "a" * 32, None, 1, 1_700_000_000,
                                          self.tmp / "0000_aaaaaaaaaaaa.jpg")
            self.assertIsNone(out)
            self.assertIn("未知媒体类型", reason)
        finally:
            ex.media.get_image = old

    def test_chat_and_ts_are_forwarded(self):
        """修复前未传 chat/ts，attach/Bubble/Thumb 三级来源全部失效。"""
        from siwx import exporter as ex
        seen = {}

        def fake_get_image(account, md5, acc_dir, **kw):
            seen.update(kw)
            return None, "nope"

        old = ex.media.get_image
        ex.media.get_image = fake_get_image
        try:
            ex._try_decrypt(str(self.acc), self.account, self.chat,
                            "b" * 32, "c" * 32, 42, 1_700_000_123,
                            self.tmp / "x.jpg")
        finally:
            ex.media.get_image = old
        self.assertEqual(seen.get("chat"), self.chat)
        self.assertEqual(seen.get("ts"), 1_700_000_123)
        self.assertEqual(seen.get("local_id"), 42)
        self.assertEqual(seen.get("bubble_md5"), "c" * 32)

    def _add_voice_message(self, local_id=99, svr_id=123456789, ts=1_700_000_099):
        t = _msg_table(self.chat)
        conn = sqlite3.connect(self.acc / "message" / "message_0.db")
        conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                     (local_id, svr_id, 34, ts, 0, 1,
                      b'<msg><voicemsg voicelength="1000" length="12" /></msg>', None))
        conn.commit(); conn.close()

        db = self.acc / "message" / "media_0.db"
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE unrelated")
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (self.chat,))
        conn.execute("CREATE TABLE VoiceInfo (chat_name_id INTEGER, create_time INTEGER, "
                     "local_id INTEGER, svr_id INTEGER, voice_data BLOB, data_index TEXT)")
        conn.execute("INSERT INTO VoiceInfo VALUES (?,?,?,?,?,?)",
                     (1, ts, local_id, svr_id, b"\x02#!SILK_V3abc", "0"))
        conn.commit(); conn.close()

    def test_all_formats_can_reference_exported_voice(self):
        from siwx import exporter as ex
        self._add_voice_message(local_id=77, svr_id=777, ts=1_700_000_077)
        old = ex.voice.transcode_voice
        try:
            ex.voice.transcode_voice = lambda data, target="wav": (
                b"RIFFxxxxWAVEfmt ", {"format": "wav", "mimetype": "audio/wav", "ext": "wav", "engine": "fake"})
            for fmt in ("json", "html", "txt", "csv", "markdown", "toml", "sqlite", "xlsx"):
                with self.subTest(fmt=fmt):
                    res = ex.run_export(self.acc, self.account, self.chat, "联系人B",
                                        fmt=fmt, want_media=False, want_voice=True,
                                        want_avatars=False, export_root=self.tmp / "voice_formats",
                                        folder_name=f"voice_{fmt}", pack="none")
                    out_file = Path(res["file"])
                    voice_file = out_file.parent / "media" / "voice_0000_77.wav"
                    self.assertTrue(voice_file.is_file())
                    self.assertEqual(res["voice_count"], 1)
                    if fmt == "sqlite":
                        conn = sqlite3.connect(out_file)
                        vals = [r[0] for r in conn.execute("SELECT mediaFile FROM messages WHERE mediaFile IS NOT NULL")]
                        conn.close()
                        self.assertIn("media/voice_0000_77.wav", vals)
                    elif fmt == "xlsx":
                        from openpyxl import load_workbook
                        wb = load_workbook(out_file, read_only=True)
                        vals = [row[-1] for row in wb.active.iter_rows(values_only=True)]
                        self.assertIn("media/voice_0000_77.wav", vals)
                    else:
                        self.assertIn("voice_0000_77.wav", out_file.read_text(encoding="utf-8"))
        finally:
            ex.voice.transcode_voice = old


class TestMediaAttachTypeGate(unittest.TestCase):
    """媒体映射以 (md5, localId, ts) 组合键为索引（语音为 (\x00voice, localId, ts)），
    多分片会话的 local_id 独立编号会撞号：文本/链接/系统消息不能被挂上属于
    其它消息的 mediaFile（实测 885 条）；跨分片同 localId 的图片之间由 md5
    区分（真实库 19210 个撞号键 / 350 会话）；图片槽位与语音槽位互斥。
    所有回填点必须走 _attach_media 门禁。"""

    MEDIA_MAP = {
        ("abc123", 5, 100): "media/0001_abc.jpg",
        ("def456", 5, 200): "media/0002_def.jpg",       # 同 localId 不同 md5
        ("\x00voice", 7, 300): "media/voice_0003_7.wav",
    }

    def _attach(self, msg):
        from siwx.exporter import _attach_media
        msg = dict(msg)
        _attach_media(msg, self.MEDIA_MAP)
        return msg.get("mediaFile")

    def test_gate_matrix(self):
        cases = [
            ({"localId": 5, "localType": 1, "md5": "abc123", "createTime": 100}, None),      # 文本撞号 → 不挂
            ({"localId": 5, "localType": 49, "md5": "abc123", "createTime": 100}, None),     # 链接撞号 → 不挂
            ({"localId": 5, "localType": 10000, "md5": "abc123", "createTime": 100}, None),  # 系统消息 → 不挂
            ({"localId": 5, "localType": 3, "md5": "abc123", "createTime": 100}, "media/0001_abc.jpg"),
            ({"localId": 5, "localType": 47, "md5": "abc123", "createTime": 100}, "media/0001_abc.jpg"),
            # 组合键根治跨分片互挂：同 localId、不同 md5 → 各挂各的图
            ({"localId": 5, "localType": 3, "md5": "def456", "createTime": 200}, "media/0002_def.jpg"),
            ({"localId": 7, "localType": 34, "createTime": 300}, "media/voice_0003_7.wav"),
            ({"localId": 7, "localType": 3, "createTime": 300}, None),      # 图片消息撞语音键 → 不挂
            ({"localId": 9, "localType": 3, "md5": "abc123", "createTime": 100}, None),      # 键不存在 → 不挂
            ({"localId": 5, "localType": 3, "md5": "abc123"}, None),        # ts 缺失 → 键不匹配 → 不挂
        ]
        for msg, want in cases:
            self.assertEqual(self._attach(msg), want, msg)


class TestRecordMediaExport(unittest.TestCase):
    """导出器把合并转发子项的图片纳入媒体收集与回填（issue #31）。"""

    def test_iter_record_media_walks_nested(self):
        from siwx.exporter import _iter_record_media
        rec = {"items": [
            {"kind": "image", "md5": "a" * 32, "srcLocalId": 1, "srcCreateTime": 10},
            {"kind": "text", "text": "hi"},
            {"kind": "record", "record": {"items": [
                {"kind": "image", "md5": "b" * 32, "srcLocalId": 2, "srcCreateTime": 20},
            ]}},
        ]}
        got = [it["md5"] for it in _iter_record_media(rec)]
        self.assertEqual(got, ["a" * 32, "b" * 32])

    def test_attach_media_fills_record_item(self):
        from siwx import exporter
        md5 = "c" * 32
        rec = {"title": "t", "count": 1, "items": [
            {"sender": "a", "kind": "image", "md5": md5,
             "srcLocalId": 42, "srcCreateTime": 1700000001}]}
        msg = {"localType": 49, "localId": 100, "createTime": 1700000002,
               "record": rec}
        media_map = {exporter._media_key(md5, None, 42, 1700000001):
                     "media/0000_cccccccccccc.jpg"}
        exporter._attach_media(msg, media_map)
        self.assertEqual(rec["items"][0]["mediaFile"],
                         "media/0000_cccccccccccc.jpg")

    def test_attach_media_ignores_voice_slot_for_record(self):
        """子项只回填图片槽位，语音槽位（\\x00voice 前缀）不会串到记录里。"""
        from siwx import exporter
        md5 = "d" * 32
        rec = {"items": [{"kind": "image", "md5": md5,
                          "srcLocalId": 5, "srcCreateTime": 30}]}
        msg = {"localType": 49, "record": rec}
        media_map = {exporter._media_key(md5, None, 5, 30):
                     "media/voice_0001.wav"}
        exporter._attach_media(msg, media_map)
        self.assertNotIn("mediaFile", rec["items"][0])


class TestVideoFileAttachmentExport(TempRootCase):
    """P2-2：聊天导出纳入视频(43)与文件(6/49-appmsg type=6)附件。

    磁盘文件复用 media_backup 的未加密复制链路：msg/video/**/<md5>.mp4、
    msg/file/**/<原文件名>。manifest 新增 videos_*/files_* 计数口径；
    文件缺失按 skipped 留痕，不阻塞导出。"""

    VIDEO_MD5 = "e" * 32

    def setUp(self):
        super().setUp()
        self.acc, self.account, self.chat = make_account(self.tmp, n_texts=2)
        conn = sqlite3.connect(self.acc / "message" / "message_0.db")
        t = _msg_table(self.chat)
        video_xml = ('<msg><videomsg aeskey="k" cdnvideourl="x" '
                     f'md5="{self.VIDEO_MD5}" length="100" /></msg>').encode()
        file_xml = ('<msg><appmsg appid="" sdkver="0"><title>报告.pdf</title>'
                    '<totallen>10</totallen><fileext>pdf</fileext></appmsg>'
                    '</msg>').encode()
        legacy_file_xml = ('<msg><appmsg type="6" title="data.zip">'
                           '<title>data.zip</title></appmsg></msg>').encode()
        # local_id 顺延（make_account 已写 1/2 两条文本）
        conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                     (3, 1003, 43, 1_700_000_003, 0, 1, video_xml, None))
        conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                     (4, 1004, 49, 1_700_000_004, 0, 1, file_xml, None))
        conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                     (5, 1005, 6, 1_700_000_005, 0, 1, legacy_file_xml, None))
        conn.commit()
        conn.close()
        # 假账号数据根：msg/video、msg/file 假文件（合成内容）
        self.wx_root = self.tmp / "wxdata" / self.account
        vdir = self.wx_root / "msg" / "video" / "2026-10"
        vdir.mkdir(parents=True)
        self.video_src = vdir / f"{self.VIDEO_MD5}.mp4"
        self.video_src.write_bytes(b"fake-mp4-bytes")
        fdir = self.wx_root / "msg" / "file" / "2026-10"
        fdir.mkdir(parents=True)
        self.file_src = fdir / "报告.pdf"
        self.file_src.write_bytes(b"%PDF-1.4 fake")
        (fdir / "data.zip").write_bytes(b"PK\x03\x04 fake-zip")

    def _export(self, **kw):
        with mock.patch.object(exporter, "_account_msg_root",
                               lambda account: self.wx_root):
            return exporter.run_export(
                self.acc, self.account, self.chat, "联系人B", "json",
                want_messages=True, want_media=True, want_avatars=False,
                export_root=self.tmp / "exports", pack="none",
                progress=lambda p, m: None)

    def test_video_and_file_attachments_exported(self):
        res = self._export()
        out_dir = Path(res["export_dir"])
        media = out_dir / "media"
        videos = sorted(media.glob("video_*.mp4"))
        files = sorted(media.glob("file_*"))
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0].read_bytes(), b"fake-mp4-bytes")
        self.assertEqual(len(files), 2)
        blobs = {f.read_bytes() for f in files}
        self.assertEqual(blobs, {b"%PDF-1.4 fake", b"PK\x03\x04 fake-zip"})
        # 消息体回填 mediaFile，格式产物可引用
        d = json.loads((out_dir / Path(res["files"][0]).name)
                       .read_text(encoding="utf-8"))
        by_type = {m["localType"]: m for m in d["messages"]}
        self.assertEqual(by_type[43]["mediaFile"], f"media/{videos[0].name}")
        pdf = next(f for f in files if f.suffix == ".pdf")
        zipf = next(f for f in files if f.suffix == ".zip")
        self.assertEqual(by_type[49]["mediaFile"], f"media/{pdf.name}")
        self.assertEqual(by_type[6]["mediaFile"], f"media/{zipf.name}")
        # manifest 计数口径
        manifest = json.loads((out_dir / "manifest.json")
                              .read_text(encoding="utf-8"))
        m = manifest["media"]
        self.assertEqual(m["videos_requested"], 1)
        self.assertEqual(m["videos_ok"], 1)
        self.assertEqual(m["videos_skipped"], 0)
        self.assertEqual(m["files_requested"], 2)
        self.assertEqual(m["files_ok"], 2)
        self.assertEqual(m["files_skipped"], 0)
        self.assertEqual(res["video_count"], 1)
        self.assertEqual(res["file_count"], 2)

    def test_missing_attachments_counted_as_skipped(self):
        """微信会自动清理旧视频正文：磁盘缺失按 skipped 留痕，导出不失败。"""
        self.video_src.unlink()
        res = self._export()
        manifest = json.loads(
            (Path(res["export_dir"]) / "manifest.json").read_text(encoding="utf-8"))
        m = manifest["media"]
        self.assertEqual(m["videos_requested"], 1)
        self.assertEqual(m["videos_ok"], 0)
        self.assertEqual(m["videos_skipped"], 1)
        self.assertEqual(m["files_ok"], 2)

    def test_metadata_scan_gathers_video_md5_and_file_title(self):
        from siwx.exporter import _collect_metadata
        res = _collect_metadata(self.acc, self.chat, None, None,
                                self.account, None)
        videos, file_refs = res[7], res[8]
        self.assertEqual(videos, [(self.VIDEO_MD5, 3, 1_700_000_003)])
        self.assertEqual([(t, lid, ts) for t, lid, ts in file_refs],
                         [("报告.pdf", 4, 1_700_000_004),
                          ("data.zip", 5, 1_700_000_005)])


class TestRecordVoiceSubitemExport(TempRootCase):
    """P2-3：合并转发子项的语音走 get_voice(svr_id=fromnewmsgid) 导出；
    视频/文件子项暂不在导出范围，manifest 计数留痕。"""

    def setUp(self):
        super().setUp()
        self.acc, self.account, self.chat = make_account(self.tmp, n_texts=1)
        # 原始语音消息：server_id=910100，VoiceInfo 与之对应
        t = _msg_table(self.chat)
        conn = sqlite3.connect(self.acc / "message" / "message_0.db")
        voice_xml = b'<msg><voicemsg voicelength="1000" length="12" /></msg>'
        conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                     (2, 910100, 34, 1_700_000_002, 0, 1, voice_xml, None))
        record_xml = (
            '<msg><appmsg type="19"><title>聊天记录</title><recordinfo>'
            '<dataitem datatype="34" dataid="1"><sourcename>张三</sourcename>'
            '<sourcetime>1700000002</sourcetime><datadesc>[语音]</datadesc>'
            '<fromnewmsgid>910100</fromnewmsgid>'
            '<srcMsgLocalid>2</srcMsgLocalid>'
            '<srcMsgCreateTime>1700000002</srcMsgCreateTime></dataitem>'
            '<dataitem datatype="4" dataid="2"><sourcename>张三</sourcename>'
            '<sourcetime>1700000003</sourcetime><datadesc>[视频]</datadesc>'
            '</dataitem>'
            '<dataitem datatype="6" dataid="3"><sourcename>李四</sourcename>'
            '<sourcetime>1700000004</sourcetime><datadesc>[文件]</datadesc>'
            '</dataitem>'
            '</recordinfo></appmsg></msg>').encode()
        conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                     (3, 1003, 49, 1_700_000_010, 0, 1, record_xml, None))
        conn.commit()
        conn.close()
        db = self.acc / "message" / "media_0.db"
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE unrelated")
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)",
                     (self.chat,))
        conn.execute("CREATE TABLE VoiceInfo (chat_name_id INTEGER, "
                     "create_time INTEGER, local_id INTEGER, svr_id INTEGER, "
                     "voice_data BLOB, data_index TEXT)")
        conn.execute("INSERT INTO VoiceInfo VALUES (?,?,?,?,?,?)",
                     (1, 1_700_000_002, 2, 910100, b"\x02#!SILK_V3subitem", "0"))
        conn.commit()
        conn.close()

    def test_voice_subitem_exported_and_media_file_attached(self):
        from siwx import exporter as ex
        old = ex.voice.transcode_voice
        try:
            ex.voice.transcode_voice = lambda data, target="wav": (
                b"RIFFxxxxWAVEfmt ", {"format": "wav", "mimetype": "audio/wav",
                                      "ext": "wav", "engine": "fake"})
            res = ex.run_export(self.acc, self.account, self.chat, "联系人B",
                                fmt="json", want_media=False, want_voice=True,
                                want_avatars=False,
                                export_root=self.tmp / "exports", pack="none")
        finally:
            ex.voice.transcode_voice = old
        out_dir = Path(res["export_dir"])
        voices = sorted((out_dir / "media").glob("voice_*.wav"))
        self.assertEqual(len(voices), 1, "语音子项应经 get_voice 导出")
        self.assertEqual(voices[0].read_bytes(), b"RIFFxxxxWAVEfmt ")
        self.assertEqual(res["voice_count"], 1)
        d = json.loads((out_dir / Path(res["files"][0]).name)
                       .read_text(encoding="utf-8"))
        rec_msg = next(m for m in d["messages"] if m["localType"] == 49)
        items = rec_msg["record"]["items"]
        voice_item = next(it for it in items if it["datatype"] == "34")
        self.assertEqual(voice_item["mediaFile"], f"media/{voices[0].name}")
        # manifest：语音子项计入 voices 口径；视频/文件子项计数留痕
        manifest = json.loads((out_dir / "manifest.json")
                              .read_text(encoding="utf-8"))
        m = manifest["media"]
        self.assertEqual(m["voices_requested"], 1)
        self.assertEqual(m["voices_ok"], 1)
        self.assertEqual(m["record_subitem_voices"], 1)
        self.assertEqual(m["record_subitem_videos"], 1)
        self.assertEqual(m["record_subitem_files"], 1)

    def test_attach_record_voice_uses_voice_slot(self):
        """语音子项按语音槽位键回填；图片槽位命中 voice_ 文件名仍拒挂
        （原有互斥语义不变）。"""
        from siwx import exporter as ex
        rec = {"items": [
            {"kind": "voice", "datatype": "34", "srcLocalId": 2,
             "srcCreateTime": 1_700_000_002},
            {"kind": "image", "md5": "f" * 32, "srcLocalId": 5,
             "srcCreateTime": 30},
        ]}
        msg = {"localType": 49, "localId": 3, "createTime": 1_700_000_010,
               "record": rec}
        media_map = {
            ex._voice_key(2, 1_700_000_002): "media/voice_0000_2.wav",
            # 图片键错挂语音文件：必须拒挂（槽位互斥）
            ex._media_key("f" * 32, None, 5, 30): "media/voice_0001.wav",
        }
        ex._attach_media(msg, media_map)
        self.assertEqual(rec["items"][0]["mediaFile"], "media/voice_0000_2.wav")
        self.assertNotIn("mediaFile", rec["items"][1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
