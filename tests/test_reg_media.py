"""回归测试（媒体与语音）：语音/SILK、头像、视频、wxgf 子进程与归档、macOS kvcomm、缩略图边界与媒体全量备份。"""
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from tests._reg_helpers import _msg_table, make_account, TempRootCase
from siwx import exporter


class TestVoiceMedia(TempRootCase):

    def test_parse_voice_meta_and_read_silk_blob(self):
        from siwx import voice
        acc, account, chat = make_account(self.tmp, n_texts=1)
        db = acc / "message" / "media_0.db"
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE unrelated")
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (chat,))
        conn.execute("CREATE TABLE VoiceInfo (chat_name_id INTEGER, create_time INTEGER, "
                     "local_id INTEGER, svr_id INTEGER, voice_data BLOB, data_index TEXT)")
        raw = b"\x02#!SILK_V3\x00\x01voice"
        conn.execute("INSERT INTO VoiceInfo VALUES (?,?,?,?,?,?)",
                     (1, 1700000000, 9, 123456789, raw, "0"))
        conn.commit(); conn.close()
        meta = voice.parse_voice_meta('<msg><voicemsg voicelength="2429" length="3990" voiceformat="4" /></msg>')
        self.assertEqual(meta["durationMs"], 2429)
        body, info = voice.get_voice(acc, chat=chat, local_id=9, svr_id=123456789, ts=1700000000)
        self.assertEqual(body, b"#!SILK_V3\x00\x01voice")
        self.assertEqual(info["silkOffset"], 1)

    def test_voice_api_serves_silk(self):
        acc, account, chat = make_account(self.tmp, n_texts=1)
        db = acc / "message" / "media_0.db"
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE unrelated")
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (chat,))
        conn.execute("CREATE TABLE VoiceInfo (chat_name_id INTEGER, create_time INTEGER, "
                     "local_id INTEGER, svr_id INTEGER, voice_data BLOB, data_index TEXT)")
        conn.execute("INSERT INTO VoiceInfo VALUES (?,?,?,?,?,?)",
                     (1, 1700000000, 9, 123456789, b"\x02#!SILK_V3abc", "0"))
        conn.commit(); conn.close()
        from siwx.server import app
        r = app.test_client().get(
            f"/api/chat/media/voice?account={account}&chat={chat}&local_id=9&svr_id=123456789&ts=1700000000")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, b"#!SILK_V3abc")
        self.assertEqual(r.headers.get("X-SIWX-Voice-Format"), "silk")

    def test_pcm_to_wav_uses_stdlib_container(self):
        from siwx import voice
        wav = voice.pcm_to_wav(b"\x00\x00\x01\x00", sample_rate=24000)
        self.assertTrue(wav.startswith(b"RIFF"))
        self.assertIn(b"WAVE", wav[:16])
        self.assertGreater(len(wav), 44)

    def test_transcode_prefers_pilk_backend(self):
        from siwx import voice
        seen = []
        old_pilk = voice._decode_silk_to_pcm_with_pilk
        old_cmd = voice._decode_silk_to_pcm_with_command
        try:
            voice._decode_silk_to_pcm_with_pilk = lambda data: (seen.append("pilk") or b"\x00\x00", "", "pilk")
            voice._decode_silk_to_pcm_with_command = lambda data, rate: (seen.append("cmd") or b"\x01\x00", "", "cmd")
            body, meta = voice.transcode_voice(b"#!SILK_V3abc", "wav")
        finally:
            voice._decode_silk_to_pcm_with_pilk = old_pilk
            voice._decode_silk_to_pcm_with_command = old_cmd
        self.assertEqual(seen, ["pilk"])
        self.assertTrue(body.startswith(b"RIFF"))
        self.assertEqual(meta["engine"], "pilk")

    def test_bundled_decoder_path_is_available_as_fallback(self):
        from siwx import voice
        vendor = self.tmp / "siwx" / "vendor" / "silk-decoder" / "windows"
        vendor.mkdir(parents=True, exist_ok=True)
        exe = vendor / ("silk_v3_decoder.exe" if os.name == "nt" else "silk_v3_decoder")
        exe.write_bytes(b"fake")
        old_roots = voice._resource_roots
        try:
            voice._resource_roots = lambda: [self.tmp / "siwx"]
            candidates = voice._decoder_candidates()
        finally:
            voice._resource_roots = old_roots
        self.assertTrue(candidates)
        self.assertEqual(candidates[0][1], [str(exe)])
        self.assertTrue(candidates[0][0].startswith("bundled:"))

    def test_voice_api_transcodes_wav_when_decoder_available(self):
        acc, account, chat = make_account(self.tmp, n_texts=1)
        db = acc / "message" / "media_0.db"
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE unrelated")
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (chat,))
        conn.execute("CREATE TABLE VoiceInfo (chat_name_id INTEGER, create_time INTEGER, "
                     "local_id INTEGER, svr_id INTEGER, voice_data BLOB, data_index TEXT)")
        conn.execute("INSERT INTO VoiceInfo VALUES (?,?,?,?,?,?)",
                     (1, 1700000000, 9, 123456789, b"\x02#!SILK_V3abc", "0"))
        conn.commit(); conn.close()
        from siwx import voice
        from siwx.server import app
        old = voice.transcode_voice
        try:
            voice.transcode_voice = lambda data, target="wav": (
                b"RIFFxxxxWAVEfmt ", {"format": "wav", "mimetype": "audio/wav", "ext": "wav", "engine": "fake"})
            r = app.test_client().get(
                f"/api/chat/media/voice?account={account}&chat={chat}&local_id=9&svr_id=123456789&ts=1700000000&format=wav")
        finally:
            voice.transcode_voice = old
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, "audio/wav")
        self.assertEqual(r.headers.get("X-SIWX-Voice-Format"), "wav")
        self.assertEqual(r.headers.get("X-SIWX-Voice-Transcoder"), "fake")

    def test_voice_never_crosses_chat_when_name2id_missing_in_shard(self):
        """回归 #40：会话在某分片的 Name2Id 里缺席时，不得用裸 local_id
        把别的会话的语音串进来。

        场景：好友的语音都在 media_1（她的名字只在 media_1 的 Name2Id 里），
        media_0 里只有别人的语音、且 local_id 撞号（VoiceInfo 的 local_id 是
        每会话独立编号，跨会话撞号是常态）。修复前 media_0 的裸
        ``local_id=?`` 降级查询首中即返回，别人的语音被当成好友的。"""
        from siwx import voice
        acc, account, chat = make_account(self.tmp, n_texts=1)
        other = "wxid_demo_b"

        def _voice_db(path, name2id, rows):
            conn = sqlite3.connect(path)
            conn.execute("DROP TABLE IF EXISTS unrelated")
            conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
            for rid, name in name2id:
                conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (?,?)", (rid, name))
            conn.execute("CREATE TABLE VoiceInfo (chat_name_id INTEGER, create_time INTEGER, "
                         "local_id INTEGER, svr_id INTEGER, voice_data BLOB, data_index TEXT)")
            for r in rows:
                conn.execute("INSERT INTO VoiceInfo VALUES (?,?,?,?,?,?)", r)
            conn.commit()
            conn.close()

        silk_other = b"\x02#!SILK_V3other-chat-voice"
        silk_mine = b"\x02#!SILK_V3my-voice"
        # media_0：只有 wxid_demo_b 的语音，local_id=9 与好友撞号，同秒
        _voice_db(acc / "message" / "media_0.db", [(1, other)],
                  [(1, 1700000000, 9, 777, silk_other, "0")])
        # media_1：好友的语音（Name2Id rowid 恰好也是 1——分片间本就各自编号）
        _voice_db(acc / "message" / "media_1.db", [(1, chat)],
                  [(1, 1700000000, 9, 888, silk_mine, "0")])

        body, info = voice.get_voice(acc, chat=chat, local_id=9,
                                     svr_id=888, ts=1700000000)
        self.assertEqual(body, b"#!SILK_V3my-voice", info)

        # 无 svr_id：同样不允许串音，应正确命中好友自己的那条
        body, info = voice.get_voice(acc, chat=chat, local_id=9,
                                     svr_id=0, ts=1700000000)
        self.assertEqual(body, b"#!SILK_V3my-voice", info)

        # 请求方拿不出 svr_id 且本会话没有这条语音时，宁可未命中也不串音
        body, info = voice.get_voice(acc, chat=chat, local_id=99,
                                     svr_id=0, ts=1700000000)
        self.assertIsNone(body)

    def test_voice_unscoped_query_trusts_svr_id_only(self):
        """会话未知（chat 为空）时只允许 svr_id 精确命中；裸 local_id 一律禁用。"""
        from siwx import voice
        acc, account, chat = make_account(self.tmp, n_texts=1)
        db = acc / "message" / "media_0.db"
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE unrelated")
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_demo_b')")
        conn.execute("CREATE TABLE VoiceInfo (chat_name_id INTEGER, create_time INTEGER, "
                     "local_id INTEGER, svr_id INTEGER, voice_data BLOB, data_index TEXT)")
        conn.execute("INSERT INTO VoiceInfo VALUES (?,?,?,?,?,?)",
                     (1, 1700000000, 9, 777, b"\x02#!SILK_V3other", "0"))
        conn.commit()
        conn.close()
        # svr_id 精确命中（会话未知也允许）
        body, _ = voice.get_voice(acc, chat="", local_id=0, svr_id=777, ts=1700000000)
        self.assertEqual(body, b"#!SILK_V3other")
        # 同 local_id 同 ts 但 svr_id 不符：宁可未命中，不返回别人的语音
        body, _ = voice.get_voice(acc, chat="", local_id=9, svr_id=0, ts=1700000000)
        self.assertIsNone(body)


class TestAvatarApi(TempRootCase):

    def test_owner_avatar_falls_back_to_clean_wxid(self):
        """输出目录名可能带 _数字后缀，但头像库里本人是原始 wxid。"""
        acc, account, _chat = make_account(self.tmp, account="wxid_owner_1234", n_texts=1)
        (acc / "head_image").mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(acc / "head_image" / "head_image.db")
        conn.execute("CREATE TABLE head_image (username TEXT PRIMARY KEY, md5 TEXT, image_buffer BLOB, update_time INTEGER)")
        conn.execute("INSERT INTO head_image VALUES (?,?,?,?)",
                     ("wxid_owner", "m", b"JPEGDATA", 1))
        conn.commit(); conn.close()
        from siwx.server import app
        r = app.test_client().get("/api/chat/avatar?account=wxid_owner_1234&username=wxid_owner_1234")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data, b"JPEGDATA")


class TestVideoMedia(TempRootCase):
    """4.x 视频链路：packed_info field8 md5 → msg/video/<月>/<md5>.mp4。

    实测依据：4.1.x 视频落盘即标准 MP4（无加密），文件名 md5 来自消息
    packed_info_data 的 protobuf field 8（"\x42\x20"+32hex），与内容 md5 无关。
    """

    MD5 = "ab" * 16
    VIDEO_XML = ('<msg><videomsg aeskey="k" cdnvideourl="305f" length="4085923" '
                 'playlength="152" fromusername="wxid_demo_a" compress="2" '
                 'cameratype="2" source="0"/></msg>')
    PACKED = b"\x08\x1d\x10\x02\x22\x22\x42\x20" + ("ab" * 16).encode() + b"\x58\x00"

    def setUp(self):
        super().setUp()
        from siwx import media
        media._VIDEO_IDX_MEMO.clear()   # TTL memo 必须逐用例清空

    def _fake_wechat(self, account):
        """假微信数据根：<tmp>/wxroot/<account>/{db_storage, msg/video/2025-01}。"""
        root = self.tmp / "wxroot" / account
        db_dir = root / "db_storage"
        db_dir.mkdir(parents=True, exist_ok=True)
        vdir = root / "msg" / "video" / "2025-01"
        vdir.mkdir(parents=True, exist_ok=True)
        return db_dir, vdir

    def test_enrich_extracts_video_md5_and_meta(self):
        from siwx.chat_parse import enrich_message_row
        md5, bubble, voice_meta, sticker, video_meta = enrich_message_row(
            43, self.VIDEO_XML, self.PACKED)
        self.assertEqual(md5, self.MD5)
        self.assertIsNone(bubble)
        self.assertIsNone(voice_meta)
        self.assertEqual(video_meta, {"duration": 152, "size": 4085923})
        # 空壳（无 packed / 无属性）不炸
        md5b, _, _, _, vm2 = enrich_message_row(43, "<msg><videomsg/></msg>", None)
        self.assertIsNone(md5b)
        self.assertIsNone(vm2)
        # field8 形态缺席时退回首枚 32hex
        md5c, _, _, _, _ = enrich_message_row(43, self.VIDEO_XML,
                                              b"\x08\x01" + ("cd" * 16).encode())
        self.assertEqual(md5c, "cd" * 16)
        # packed field8 优先于 XML 属性（实机：磁盘文件名跟 packed，XML
        # 属性是另一个 md5；155 个 mp4 实测 XML 0 命中 / packed 命中 9）
        xml_md5 = "ef" * 16
        md5d, _, _, _, _ = enrich_message_row(
            43, self.VIDEO_XML.replace('cdnvideourl="305f"',
                                       f'cdnvideourl="305f" md5="{xml_md5}"'),
            self.PACKED)
        self.assertEqual(md5d, self.MD5)   # packed field8 的 ab*16
        # packed 全缺时仍可用 XML 属性兜底（v5.3.0 老数据的形态）
        md5e, _, _, _, _ = enrich_message_row(
            43, self.VIDEO_XML.replace('cdnvideourl="305f"',
                                       f'cdnvideourl="305f" md5="{xml_md5}"'),
            None)
        self.assertEqual(md5e, xml_md5)

    def test_locate_video_finds_file_and_thumb(self):
        from siwx import media
        acc, account, chat = make_account(self.tmp, n_texts=1)
        db_dir, vdir = self._fake_wechat(account)
        (vdir / f"{self.MD5}.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"v" * 64)
        (vdir / f"{self.MD5}_thumb.jpg").write_bytes(b"\xff\xd8\xff" + b"t" * 32)
        with mock.patch("siwx.discover.find_wechat_data_dirs",
                        return_value=[(account, db_dir)]):
            vp, tp = media.locate_video(account, self.MD5)
            self.assertTrue(vp and vp.is_file() and vp.name.endswith(".mp4"))
            self.assertTrue(tp and tp.name.endswith("_thumb.jpg"))
            self.assertEqual(media.locate_video(account, "ff" * 16), (None, None))
            self.assertEqual(media.locate_video(account, ""), (None, None))

    def test_video_endpoint_serves_range_and_thumb(self):
        acc, account, chat = make_account(self.tmp, n_texts=1)
        db_dir, vdir = self._fake_wechat(account)
        body = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256))
        (vdir / f"{self.MD5}.mp4").write_bytes(body)
        (vdir / f"{self.MD5}_thumb.jpg").write_bytes(b"\xff\xd8\xffthumb")
        from siwx.server import app
        c = app.test_client()
        with mock.patch("siwx.discover.find_wechat_data_dirs",
                        return_value=[(account, db_dir)]):
            r = c.get(f"/api/chat/media/video?account={account}&md5={self.MD5}")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data, body)
            self.assertEqual(r.headers.get("Content-Type"), "video/mp4")
            # Range：<video> 拖进度条必需（conditional=True 走 206）
            r2 = c.get(f"/api/chat/media/video?account={account}&md5={self.MD5}",
                       headers={"Range": "bytes=0-99"})
            self.assertEqual(r2.status_code, 206)
            self.assertEqual(len(r2.data), 100)
            r3 = c.get(f"/api/chat/media/video?account={account}&md5={self.MD5}&thumb=1")
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.data, b"\xff\xd8\xffthumb")
            # 参数守卫 + 文件不在本机
            self.assertEqual(
                c.get(f"/api/chat/media/video?account={account}&md5=xyz").status_code,
                400)
            r4 = c.get(f"/api/chat/media/video?account={account}&md5={'ff' * 16}")
            self.assertEqual(r4.status_code, 404)
            self.assertEqual(r4.get_json().get("reason"), "not_on_disk")

    def test_export_copies_video_and_fills_media_file(self):
        acc, account, chat = make_account(self.tmp, n_texts=2)
        db = acc / "message" / "message_0.db"
        t = _msg_table(chat)
        conn = sqlite3.connect(db)
        conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                     (99, 5555, 43, 1_700_000_100, 0, 1,
                      self.VIDEO_XML.encode("utf-8"), self.PACKED))
        conn.commit()
        conn.close()
        db_dir, vdir = self._fake_wechat(account)
        (vdir / f"{self.MD5}.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42vid")
        (vdir / f"{self.MD5}_thumb.jpg").write_bytes(b"\xff\xd8\xffth")
        # 合并后的定位链路走 media_backup._account_root（经 _account_msg_root）
        wx_root = self.tmp / "wxroot" / account
        with mock.patch.object(exporter, "_account_msg_root",
                               lambda acc: wx_root):
            res = exporter.run_export(
                acc, account, chat, "联系人B", "html",
                want_messages=True, want_media=True, want_avatars=False,
                export_root=self.tmp / "exports", pack="none",
                progress=lambda p, m: None)
        out = Path(res["export_dir"]) / "media"
        vids = sorted(out.glob("video_*.mp4"))
        thumbs = sorted(out.glob("video_*_thumb.jpg"))
        self.assertEqual(len(vids), 1)
        self.assertEqual(vids[0].read_bytes(), b"\x00\x00\x00\x18ftypmp42vid")
        self.assertEqual(len(thumbs), 1)
        self.assertEqual(res["video_count"], 1)
        manifest = json.loads(
            (Path(res["export_dir"]) / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["media"]["videos_ok"], 1)
        self.assertEqual(manifest["media"]["videos_skipped"], 0)
        html = Path(res["file"]).read_text(encoding="utf-8")
        self.assertIn(f"media/{vids[0].name}", html)
        self.assertIn(f"media/{thumbs[0].name}", html)

    def test_attach_video_slot_isolation(self):
        """视频槽位与图片互斥：图片消息吃不到 video_ 前缀的媒体映射。"""
        from siwx import exporter
        img = {"localType": 3, "localId": 9, "createTime": 100,
               "md5": self.MD5, "bubbleMd5": None}
        exporter._attach_media(img, {exporter._video_key(self.MD5, 9, 100):
                                     "media/video_x.mp4"})
        self.assertNotIn("mediaFile", img)
        vid = {"localType": 43, "localId": 9, "createTime": 100,
               "md5": self.MD5}
        exporter._attach_media(vid, {exporter._video_key(self.MD5, 9, 100):
                                     "media/video_x.mp4",
                                     exporter._vpost_key(9, 100):
                                     "media/video_x_thumb.jpg"})
        self.assertEqual(vid["mediaFile"], "media/video_x.mp4")
        self.assertEqual(vid["videoPoster"], "media/video_x_thumb.jpg")


class TestWxgfSubprocessAndIntegrity(unittest.TestCase):
    """wxgf 转码子进程隔离 + 解密产物完整性（2026-10-06 家族群占位符排查）。

    背景：VoipEngine.dll 在长驻进程内随机 access violation（crash.log
    2026-10-05 21:51 整进程崩溃），旧实现把转码失败的原始 wxgf 以 200 +
    image/wxgf 透传且写入缓存 → 浏览器解码失败显示"原图未下载"、重试无效。
    """

    def test_finalize_wxgf_failure_returns_none(self):
        """转码失败必须返回 None，绝不透传 wxgf 字节。"""
        from siwx import media
        orig = media.convert_wxgf
        media.convert_wxgf = lambda data: None
        try:
            self.assertIsNone(media._finalize(b"wxgf\x13\x00", "wxgf", "image/wxgf"))
        finally:
            media.convert_wxgf = orig

    def test_finalize_wxgf_success(self):
        from siwx import media
        orig = media.convert_wxgf
        media.convert_wxgf = lambda data: b"\xff\xd8\xff\xd9"
        try:
            body, ext, ctype = media._finalize(b"wxgf\x13\x00", "wxgf", "image/wxgf")
            self.assertEqual((body, ext, ctype), (b"\xff\xd8\xff\xd9", "jpeg", "image/jpeg"))
        finally:
            media.convert_wxgf = orig

    def test_plausible_image_jpeg_tail(self):
        from siwx import media
        self.assertTrue(media._plausible_image(b"\xff\xd8\xff" + b"\x00" * 100 + b"\xff\xd9"))
        # 转码产物尾部带填充（实测 DLL 在 FFD9 后附 26B）仍应通过
        padded = b"\xff\xd8\xff" + b"\x00" * 100 + b"\xff\xd9" + b"\x00" * 26
        self.assertTrue(media._plausible_image(padded))
        # 半截文件（白熊图 _h.dat 形态：头好尾坏）必须拒绝
        self.assertFalse(media._plausible_image(b"\xff\xd8\xff" + b"\x00" * 100))

    def test_plausible_image_png_gif(self):
        from siwx import media
        self.assertTrue(media._plausible_image(b"\x89PNG" + b"\x00" * 50 + b"IEND" + b"\x00" * 4))
        self.assertFalse(media._plausible_image(b"\x89PNG" + b"\x00" * 64))
        self.assertTrue(media._plausible_image(b"GIF89a" + b"\x00" * 20 + b"\x3b"))
        self.assertFalse(media._plausible_image(b"GIF89a" + b"\x00" * 20))


class TestFindKvcommCodesMacOS(unittest.TestCase):
    """find_kvcomm_codes() 此前只扫 Windows 路径 (C:/Users/*/AppData/...)，
    macOS 上恒返回空列表 → candidate_keys() 恒无候选 → 账号级媒体密钥永远
    推导不出来 → 所有聊天/朋友圈图片解密失败（P0-1，吸收自 PR #28）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="siwx_test_kvcomm_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_macos_container_kvcomm_discovered(self):
        from siwx import media
        kv = (self.tmp / "Library" / "Containers" / "com.tencent.xinWeChat" /
              "Data" / "Documents" / "app_data" / "net" / "kvcomm")
        kv.mkdir(parents=True)
        (kv / "key_3377726147_4066647381_1_1_1_3600_input.statistic").write_bytes(b"")
        # 非数字 code 的同名兄弟文件不应被误当成 code 命中
        (kv / "key_reportnow_1_2_3_4_5_input.statistic").write_bytes(b"")

        def fake_glob(pat):
            # 本机真实 kvcomm 文件会污染断言，只放行打中夹具目录的模式
            return [str(f) for f in kv.glob("key_*_*.statistic")] \
                if str(kv) in pat else []

        with mock.patch("siwx.media.platform.system", return_value="Darwin"), \
             mock.patch("siwx.media.Path.home", return_value=self.tmp), \
             mock.patch("glob.glob", side_effect=fake_glob):
            codes = media.find_kvcomm_codes()
        self.assertEqual(codes, [3377726147])


class TestImageFailReason(TempRootCase):
    """P2-7：/api/chat/media/image 的 404 必须带结构化 reason，前端据此
    区分「没下载原图 / 解密失败 / 本平台无法解码」，不再只有一种文案。"""

    def setUp(self):
        super().setUp()
        self.acc, self.account, self.chat = make_account(self.tmp, n_texts=6)

    def test_reason_field_classifies_failures(self):
        from siwx import media
        from siwx.server import app
        cases = [
            ("未找到文件", "missing_local"),
            ("文件不存在: x.dat", "missing_local"),
            ("本地无原图/气泡/缩略图", "missing_local"),
            ("wxgf 转码失败（原始文件已留档: wxgf_archive/a.wxgf）",
             "no_decoder_on_platform"),
            ("V2 密钥未命中（请确认微信已登录过该账号）", "decrypt_failed"),
            ("解密产物不完整", "decrypt_failed"),
        ]
        old = media.get_image
        try:
            for err, want in cases:
                media.get_image = lambda *a, **kw: (None, err)
                r = app.test_client().get(
                    f"/api/chat/media/image?account={self.account}&md5={'a' * 32}")
                self.assertEqual(r.status_code, 404)
                self.assertEqual(r.get_json()["reason"], want, err)
        finally:
            media.get_image = old


class TestWxgfArchiveOnDecodeFailure(TempRootCase):
    """P0-1②：wxgf 解码失败时，已解密的原始字节必须留档到输出目录
    （wxgf_archive/）而不是直接丢弃，失败原因需带留档位置透传给用户。"""

    def setUp(self):
        super().setUp()
        self.acc, self.account, self.chat = make_account(self.tmp, n_texts=6)

    def test_decode_failure_archives_raw_wxgf(self):
        import hashlib
        from siwx import media
        root = self.tmp / "acc_root"
        (root / "cache").mkdir(parents=True)
        attach = (root / "msg" / "attach"
                  / hashlib.md5(self.chat.encode()).hexdigest() / "Img")
        attach.mkdir(parents=True)
        raw = b"wxgf" + b"\x00" * 32
        (attach / ("d" * 32 + ".dat")).write_bytes(raw)

        old_roots, old_dec, old_conv = (media._wechat_cache_roots,
                                        media._decrypt_any, media.convert_wxgf)
        media._wechat_cache_roots = lambda wxid: [root / "cache"]
        media._decrypt_any = lambda data, wxid: (raw, "image/wxgf")
        media.convert_wxgf = lambda data: None
        try:
            body, info = media.get_image(self.account, "d" * 32,
                                         self.tmp / "out", chat=self.chat)
            self.assertIsNone(body)
            self.assertIn("留档", info)
            archived = self.tmp / "out" / "wxgf_archive" / ("d" * 32 + ".wxgf")
            self.assertTrue(archived.is_file())
            self.assertEqual(archived.read_bytes(), raw)
        finally:
            media._wechat_cache_roots = old_roots
            media._decrypt_any = old_dec
            media.convert_wxgf = old_conv

    def test_decode_success_does_not_archive(self):
        """解码成功时不应产生留档文件。"""
        import hashlib
        from siwx import media
        root = self.tmp / "acc_root"
        (root / "cache").mkdir(parents=True)
        attach = (root / "msg" / "attach"
                  / hashlib.md5(self.chat.encode()).hexdigest() / "Img")
        attach.mkdir(parents=True)
        raw = b"wxgf" + b"\x00" * 32
        (attach / ("e" * 32 + ".dat")).write_bytes(raw)

        old_roots, old_dec, old_conv = (media._wechat_cache_roots,
                                        media._decrypt_any, media.convert_wxgf)
        media._wechat_cache_roots = lambda wxid: [root / "cache"]
        media._decrypt_any = lambda data, wxid: (raw, "image/wxgf")
        media.convert_wxgf = lambda data: b"\xff\xd8\xff" + b"\x00" * 40
        try:
            body, info = media.get_image(self.account, "e" * 32,
                                         self.tmp / "out", chat=self.chat)
            self.assertIsNotNone(body)
            out_dir = self.tmp / "out" / "wxgf_archive"
            self.assertFalse(out_dir.exists())
        finally:
            media._wechat_cache_roots = old_roots
            media._decrypt_any = old_dec
            media.convert_wxgf = old_conv


class TestMediaBackup(unittest.TestCase):
    """按文件系统枚举的全量备份：不依赖消息解析，保证文件级 100% 覆盖。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="siwx_test_mediabackup_"))
        self.wxid = "wxid_demo_b"
        self.account_root = self.tmp / "xwechat_files" / self.wxid
        (self.account_root / "cache").mkdir(parents=True)
        self.attach_root = (self.account_root / "msg" / "attach" / "chatmd5"
                            / "2026-01" / "Img")
        self.attach_root.mkdir(parents=True)
        self.video_root = self.account_root / "msg" / "video" / "2026-01"
        self.video_root.mkdir(parents=True)
        self.file_root = self.account_root / "msg" / "file" / "2026-01"
        self.file_root.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _patch_roots(self):
        return mock.patch("siwx.media._wechat_cache_roots",
                          return_value=[self.account_root / "cache"])

    def test_images_classified_by_content_type(self):
        """可预览(jpeg) / wxgf 转码失败后原样保留 / 真失败，三种结果各自
        正确归类，wxgf 不被误标成打不开的假 jpg。"""
        from siwx import media_backup
        (self.attach_root / "a.dat").write_bytes(b"fake-jpeg-bytes")
        (self.attach_root / "b.dat").write_bytes(b"fake-wxgf-bytes")
        (self.attach_root / "c.dat").write_bytes(b"fake-fail-bytes")

        def fake_decrypt_any(data, wxid):
            if data == b"fake-jpeg-bytes":
                return b"\xff\xd8\xff" + b"\x00" * 10, "image/jpeg"
            if data == b"fake-wxgf-bytes":
                return b"wxgf" + b"\x00" * 10, "image/wxgf"
            return None, None

        with self._patch_roots(), \
             mock.patch("siwx.media._decrypt_any", side_effect=fake_decrypt_any), \
             mock.patch("siwx.media_backup.platform.system", return_value="Linux"), \
             mock.patch("siwx.media.convert_wxgf", return_value=None):
            stats = media_backup.backup_images(self.wxid, self.tmp / "out_images",
                                               log=None)

        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["ok_viewable"], 1)
        self.assertEqual(stats["ok_wxgf_preserved"], 1)
        self.assertEqual(stats["failed"], 1)
        out_dir = self.tmp / "out_images" / "chatmd5" / "2026-01" / "Img"
        self.assertTrue((out_dir / "a.jpeg").is_file())
        self.assertTrue((out_dir / "b.wxgf").is_file())
        self.assertFalse((out_dir / "c.jpeg").exists())
        self.assertFalse((out_dir / "c.wxgf").exists())

    def test_videos_copied_without_decryption(self):
        """视频实测未加密（ISO Media/MP4 容器），原样复制，不经 media._decrypt_any。"""
        from siwx import media_backup
        raw = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 20
        (self.video_root / "x.mp4").write_bytes(raw)

        with self._patch_roots():
            stats = media_backup.backup_videos(self.wxid, self.tmp / "out_videos",
                                               log=None)

        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["ok"], 1)
        self.assertEqual(stats["failed"], 0)
        out_file = self.tmp / "out_videos" / "2026-01" / "x.mp4"
        self.assertTrue(out_file.is_file())
        self.assertEqual(out_file.read_bytes(), raw)

    def test_rerun_on_readonly_source_video_does_not_fail(self):
        """实测踩坑：微信落盘的源视频本身只读。copy2() 连权限位一起拷到
        目标后，重跑备份对同名只读目标再 copy2() 就是 PermissionError
        （实测 1926 个视频 1913 个这样假性失败）。必须按大小跳过。"""
        from siwx import media_backup
        raw = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 20
        src = self.video_root / "x.mp4"
        src.write_bytes(raw)
        src.chmod(0o444)  # 源文件只读，与微信实测落盘权限一致
        dst = self.tmp / "out_videos" / "2026-01" / "x.mp4"
        dst.parent.mkdir(parents=True)
        dst.write_bytes(raw)
        dst.chmod(0o444)  # 模拟第一次备份后、被 copy2() 带只读的旧产物

        with self._patch_roots():
            stats = media_backup.backup_videos(self.wxid, self.tmp / "out_videos",
                                               log=None)

        self.assertEqual(stats["failed"], 0)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(dst.read_bytes(), raw)

    def test_backup_all_combines_images_and_videos(self):
        from siwx import media_backup
        (self.attach_root / "a.dat").write_bytes(b"fake-jpeg-bytes")
        (self.video_root / "x.mp4").write_bytes(b"videobytes")
        (self.file_root / "report.pdf").write_bytes(b"%PDF-1.7 fake pdf bytes")

        with self._patch_roots(), \
             mock.patch("siwx.media._decrypt_any",
                        return_value=(b"\xff\xd8\xff" + b"\x00" * 10, "image/jpeg")):
            report = media_backup.backup_all(self.wxid, self.tmp / "out_all", log=None)

        self.assertEqual(report["images"]["ok_viewable"], 1)
        self.assertEqual(report["videos"]["ok"], 1)
        self.assertEqual(report["files"]["ok"], 1)

    def test_files_copied_without_decryption_keeps_original_name(self):
        """msg/file 下的文件消息附件未加密、原文件名/扩展名原样保留在磁盘上，
        直接复制即可，不经 media._decrypt_any。"""
        from siwx import media_backup
        raw = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n" + b"\x00" * 20
        (self.file_root / "示例文档(1).pdf").write_bytes(raw)

        with self._patch_roots():
            stats = media_backup.backup_files(self.wxid, self.tmp / "out_files",
                                              log=None)

        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["ok"], 1)
        self.assertTrue((self.tmp / "out_files" / "2026-01" / "示例文档(1).pdf").is_file())


class TestMediaBackupApi(TempRootCase):
    """/api/media/backup/* 端点：启动 → 轮询 → 目录打开的面子。"""

    def setUp(self):
        super().setUp()
        self.acc, self.account, self.chat = make_account(self.tmp, n_texts=6)

    def test_start_rejects_unknown_account(self):
        from siwx.server import app
        r = app.test_client().post("/api/media/backup/start",
                                   json={"account": "wxid_nope"})
        self.assertEqual(r.status_code, 404)

    def test_start_rejects_missing_account_param(self):
        from siwx.server import app
        r = app.test_client().post("/api/media/backup/start", json={})
        self.assertEqual(r.status_code, 400)

    def test_backup_job_runs_to_done(self):
        from siwx import server, validate
        from unittest import mock as _mock
        client = app = server.app.test_client()
        # 账号目录里没有 cache/ 也没有 msg/*：P2-9 后必须显式失败，
        # 不能再以 0/0 统计伪装成“备份完成”。
        with _mock.patch.object(validate, "account_dir",
                                return_value=self.tmp / "out" / self.account):
            r = client.post("/api/media/backup/start", json={"account": self.account})
            self.assertEqual(r.status_code, 200)
            for _ in range(50):
                st = client.get("/api/media/backup/status").get_json()
                if not st["running"]:
                    break
                time.sleep(0.05)
        self.assertTrue(st["done"])
        self.assertFalse(st["ok"], "缺账号数据目录时不得报告成功")
        self.assertIn("未找到账号数据目录", st.get("error") or "")
        self.assertIn("images", st["report"])
        self.assertEqual(st["report"]["images"]["total"], 0)


class TestThumbTsGuard(TempRootCase):
    """cache Thumb 命名实测统一为 {local_id}_{ts}_thumb.jpg，但消息按月分库、
    local_id 每月重排：同会话不同年份会撞号（真实事故：local_id=45 同时是
    2020-03 的图片消息与 2025-09 的视频号消息）。旧实现裸 {local_id}_* 在
    原图三级来源全部清理后，把 2025 年视频号封面静默配给了 2020 年的图片
    消息（错图比缺图严重）。与 bubble_paths 同族缺陷，同修。"""

    WRONG_TS = 1_752_000_000   # 另一年那条撞号消息的 ts
    RIGHT_TS = 1_583_000_000   # 本消息 ts

    def setUp(self):
        super().setUp()
        from siwx import media
        self.media = media
        chat = "wxid_test_friend"
        self.chat = chat
        self.cache = self.tmp / "cache"
        thumb_dir = (self.cache / "2099-01" / "Message" /
                     hashlib.md5(chat.encode()).hexdigest() / "Thumb")
        thumb_dir.mkdir(parents=True)
        self.wrong = thumb_dir / f"45_{self.WRONG_TS}_thumb.jpg"
        self.right = thumb_dir / f"45_{self.RIGHT_TS}_thumb.jpg"
        # 内容随意：thumb_paths 只做文件级匹配
        self.wrong.write_bytes(b"\xff\xd8\xffwrong")
        self.right.write_bytes(b"\xff\xd8\xffright")
        ro = mock.patch.object(media, "_wechat_cache_roots",
                               return_value=[self.cache])
        ro.start()
        self.addCleanup(ro.stop)

    def test_same_local_id_other_year_is_not_matched(self):
        """local_id 撞号：只允许命中同 ts 的缩略图。"""
        got = self.media.thumb_paths("wxid_test_me", self.chat, 45, self.RIGHT_TS)
        self.assertEqual([p.name for p in got], [self.right.name])

    def test_missing_thumb_never_falls_back_to_wrong_year(self):
        """本消息缩略图不存在时返回空——宁缺勿错，不许拿别年消息的顶替。"""
        self.right.unlink()
        got = self.media.thumb_paths("wxid_test_me", self.chat, 45, self.RIGHT_TS)
        self.assertEqual(got, [])

    def test_ts_missing_keeps_bare_prefix_fallback(self):
        """ts 缺失（无法消歧）维持旧裸前缀行为，与 bubble_paths 对齐。"""
        got = self.media.thumb_paths("wxid_test_me", self.chat, 45, None)
        self.assertEqual(sorted(p.name for p in got),
                         sorted([self.wrong.name, self.right.name]))


class TestMediaBackupCancel(unittest.TestCase):
    """全量媒体备份的协作式取消：逐文件检查，已完成部分保留。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="siwx_test_mbcancel_"))
        self.wxid = "wxid_demo_b"
        self.account_root = self.tmp / "xwechat_files" / self.wxid
        (self.account_root / "cache").mkdir(parents=True)
        attach = self.account_root / "msg" / "attach" / "md5" / "2026-01" / "Img"
        attach.mkdir(parents=True)
        (attach / "a.dat").write_bytes(b"x")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _patch_roots(self):
        return mock.patch("siwx.media._wechat_cache_roots",
                          return_value=[self.account_root / "cache"])

    def test_backup_images_cancel(self):
        from siwx import media_backup
        with self._patch_roots():
            stats = media_backup.backup_images(
                self.wxid, self.tmp / "out", log=None,
                should_cancel=lambda: True)
        self.assertTrue(stats["cancelled"])
        self.assertEqual(stats["ok_viewable"], 0)   # 未处理任何文件

    def test_backup_all_propagates_cancel(self):
        """首段取消后不再进入后续段，顶层报告 cancelled=True。"""
        from siwx import media_backup
        with self._patch_roots():
            report = media_backup.backup_all(
                self.wxid, self.tmp / "out", log=None,
                should_cancel=lambda: True)
        self.assertTrue(report["cancelled"])
        self.assertTrue(report["images"]["cancelled"])
        self.assertTrue(report["videos"]["cancelled"])
        self.assertTrue(report["files"]["cancelled"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
