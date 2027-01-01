"""回归测试（安全与审计）：文件安全名、script 安全 JSON、Host 头守卫与 2026-10-06 审计复核。"""
import hashlib
import json
import sqlite3
import unittest

from tests._reg_helpers import make_shard, make_account, TempRootCase
from siwx import chat_store
from siwx.exporter import _safe_name


class TestSafeName(unittest.TestCase):

    def test_keeps_contact_name(self):
        # 修复前：任何输入都返回 "_"
        self.assertEqual(_safe_name("群聊A（占位）"), "群聊A（占位）")
        self.assertEqual(_safe_name("联系人C"), "联系人C")
        self.assertEqual(_safe_name("文件传输助手"), "文件传输助手")

    def test_replaces_illegal_chars(self):
        self.assertEqual(_safe_name('a<b>c:d"e/f\\g|h?i*j'), "a_b_c_d_e_f_g_h_i_j")

    def test_strips_and_falls_back(self):
        self.assertEqual(_safe_name("  带空格  "), "带空格")
        self.assertEqual(_safe_name("结尾有点..."), "结尾有点")
        self.assertEqual(_safe_name(""), "chat")
        self.assertEqual(_safe_name(None), "chat")
        self.assertEqual(len(_safe_name("x" * 80)), 48)

    def test_windows_reserved(self):
        self.assertEqual(_safe_name("CON"), "_CON")
        self.assertEqual(_safe_name("nul.txt"), "_nul.txt")


class TestScriptSafeJson(unittest.TestCase):
    """消息或会话名含 </script> 会提前闭合 window.CHAT_DATA 的 script
    标签，导出的自包含网页损坏；含 <!-- 则令 script 进入双转义状态、
    模板写出的闭标签被吞。两者都必须转义。"""

    def test_closing_script_is_escaped(self):
        from siwx.html_template import render_html
        data = self._chat_data("</script><script>alert(1)</script>")
        html = render_html(data)
        blob = html.split("window.CHAT_DATA = ", 1)[1]
        # script 体里不允许再出现原始的 </script>（闭标签只有模板自己写的）
        body = blob[:blob.rindex(";</script>")]
        self.assertNotIn("</script>", body)
        import json
        self.assertEqual(json.loads(blob[:blob.index(";</script>")])
                         ["meta"]["sessionName"],
                         "</script><script>alert(1)</script>")

    def test_html_comment_is_escaped(self):
        # 只转义 </ 不转 <!-- 等于没修：<!-- 叠加 <script> 会令 HTML
        # 解析器吞掉模板写出的闭标签
        from siwx.html_template import render_html
        import json
        data = self._chat_data("<!--")
        html = render_html(data)
        blob = html.split("window.CHAT_DATA = ", 1)[1]
        self.assertEqual(json.loads(blob[:blob.index(";</script>")])
                         ["meta"]["sessionName"], "<!--")

    @staticmethod
    def _chat_data(name):
        from siwx.html_template import build_chat_data
        msgs = [{
            "createTime": 1, "senderUsername": "a", "senderDisplayName": "A",
            "localType": 1, "content": name, "rawContent": name, "isSend": 0,
        }]
        session = {"wxid": "room", "displayName": name, "isGroup": False,
                   "firstTimestamp": 1, "lastTimestamp": 1, "ownerId": "o",
                   "messageCount": 1}
        return build_chat_data(session, msgs, {})


class TestHostGuard(unittest.TestCase):
    def test_localhost_allowed(self):
        from siwx.server import app
        c = app.test_client()
        r = c.get("/api/update/current", headers={"Host": "127.0.0.1:8787"})
        self.assertEqual(r.status_code, 200)

    def test_evil_host_rejected(self):
        from siwx.server import app
        c = app.test_client()
        r = c.get("/api/update/current", headers={"Host": "evil.example.com"})
        self.assertEqual(r.status_code, 403)


class TestAuditFixes20261006(TempRootCase):
    """2026-10-06 审计复核结论的回归：信任边界、失败契约、导出页渲染、媒体定位。"""

    @staticmethod
    def _client():
        from siwx.server import app
        return app.test_client()

    # ── 信任边界 ──────────────────────────────────────────────

    def test_validate_account_rejects_traversal(self):
        from siwx import validate
        # 正则本身允许 "."（账号名里有它），穿越必须靠 resolve()+relative_to 兜住
        self.assertTrue(validate.valid_account(".."))
        self.assertIsNone(validate.account_dir(".."))
        self.assertIsNone(validate.account_dir("../x"))
        for bad in ("a/b", "a\\b", "", None, 123, "C:/Windows"):
            self.assertFalse(validate.valid_account(bad), bad)
            self.assertIsNone(validate.account_dir(bad), bad)
        self.assertTrue(validate.valid_account("wxid_abc_1234"))
        self.assertTrue(validate.valid_account("wxalias_example_01"))

    def test_settings_clear_rejects_path_wxid(self):
        """POST /api/settings/clear 的 wxid 此前裸拼路径，可 rmtree 任意目录。"""
        from siwx.server import app
        r = app.test_client().post("/api/settings/clear",
                                   json={"kind": "output", "wxid": "C:/Windows"})
        self.assertEqual(r.status_code, 400)

    def test_run_rejects_out_dir_outside_output_root(self):
        from siwx.server import app
        r = app.test_client().post("/api/run", json={
            "mode": "export", "out_dir": str(self.tmp / "elsewhere")})
        self.assertEqual(r.status_code, 400)
        self.assertIn("out_dir", r.get_json()["error"])

    def test_run_rejects_unrecognized_db_dir(self):
        from siwx.server import app
        r = app.test_client().post("/api/run", json={
            "mode": "auto", "db_dir": str(self.tmp / "not-a-wechat-dir")})
        self.assertEqual(r.status_code, 400)

    def test_sns_emoji_rejects_non_cdn_url(self):
        """表情 url 来自好友评论 XML，属于 GET 参数，必须过 CDN 白名单。"""
        import json as _json
        from siwx.server import app
        spec = _json.dumps({"url": "http://169.254.169.254/latest/meta-data/"})
        r = app.test_client().get("/api/sns/emoji", query_string={"emoji": spec})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json().get("reason"), "not-cdn")

    def test_version_field_must_be_semver(self):
        """version 会拼进文件名/安装目标/正则替换模板，必须严格校验。"""
        from siwx import auto_update
        self.assertTrue(auto_update.valid_version("5.0.7"))
        self.assertTrue(auto_update.valid_version("5.0.7-rc1"))
        for bad in ("9.9.9/../../../../Startup/evil", "5.0", "", None, "v5.0.7", ".."):
            self.assertFalse(auto_update.valid_version(bad), bad)

    # ── 失败契约 ──────────────────────────────────────────────

    def test_messages_rejects_non_numeric_cursor(self):
        """裸 int() 会把客户端参数错误变成 500 + 完整 traceback 回显。"""
        acc, account, chat = make_account(self.tmp, n_texts=1)
        c = self._client()
        for qs in ("before=abc", "before_id=abc", "after=abc", "after_id=abc", "limit=abc"):
            r = c.get(f"/api/chat/messages?account={account}&chat={chat}&{qs}")
            self.assertEqual(r.status_code, 400, qs)
            self.assertIn("参数无效", r.get_json()["error"])
        # 合法参数仍然 200
        self.assertEqual(c.get(
            f"/api/chat/messages?account={account}&chat={chat}&limit=10").status_code, 200)

    def test_logs_limit_non_numeric_400(self):
        self.assertEqual(self._client().get("/api/logs?limit=abc").status_code, 400)

    def test_logs_export_shares_log_page_sources(self):
        """日志导出与日志页同源（此前导出只有进程内 _FILE_LOG，重启即空）。"""
        from siwx import server, logger as _logger
        _logger.rough("test", "导出同源校验标记 XYZ")
        text = self._client().get("/api/logs/export").get_data(as_text=True)
        self.assertIn("XYZ", text)
        self.assertIn("] [", text)

    def test_sns_export_empty_is_not_a_failure(self):
        """"没有符合条件的动态"是空结果，不是失败（旧实现 ok=False → 红错态）。"""
        from siwx import sns_export
        old = sns_export._iter_feeds
        try:
            sns_export._iter_feeds = lambda *a, **k: iter(())
            res = sns_export.run_sns_export(self.tmp / "sns.db", "wxalias_example_01", fmt="json")
        finally:
            sns_export._iter_feeds = old
        self.assertTrue(res["ok"])
        self.assertTrue(res["empty"])
        self.assertEqual(res["count"], 0)

    # ── 数据正确性 ────────────────────────────────────────────

    def test_chat_count_dedupes_shards(self):
        """一个会话的表散在多个分片时，会话数只能算 1（旧实现 2.39× 虚高）。"""
        acc, account, chat = make_account(self.tmp, n_texts=3)
        make_shard(acc / "message" / "message_1.db", chat, ["另一个分片的同会话消息"],
                   start_ts=1_700_000_100)
        from siwx import stats
        raw = stats.compute_stats(account, force=True)
        self.assertEqual(raw["chat_count"], 1)
        self.assertEqual(stats.summarize(raw)["chat_count"], 1)

    def test_stats_range_filter_scopes_chat_count(self):
        """会话数必须跟随日期筛选（旧实现取全量值，无视区间）。"""
        from siwx import stats
        acc, account, chat = make_account(self.tmp, n_texts=3)
        # 另一个会话，时间戳落在 2020 年（默认夹具在 2023-11）
        make_shard(acc / "message" / "message_1.db", "wxid_other", ["别的时间段"],
                   start_ts=1_600_000_000)
        raw = stats.compute_stats(account, force=True)
        self.assertEqual(raw["chat_count"], 2)
        only_2023 = stats.summarize(raw, start="2023-01-01", end="2023-12-31")
        self.assertEqual(only_2023["chat_count"], 1)
        only_2020 = stats.summarize(raw, start="2020-01-01", end="2020-12-31")
        self.assertEqual(only_2020["chat_count"], 1)

    def test_voice_does_not_leak_across_sessions(self):
        """不同会话共享同一 local_id 时，跨分片查找不得捞到别的会话的语音。

        构造：目标语音在 media_0.db，media_1.db 里有一条 chat_name_id 属于别的
        会话、但 local_id 相同的记录。media_1 先被遍历（倒序 glob），带会话
        约束的查询不会命中诱饵（chat_name_id 不符），必须继续走到 media_0。

        注：两个分片的 Name2Id 都在——真实 media_*.db 一律携带 Name2Id；
        会话在某分片查不到映射时，宁可不命中也不能裸 local_id 串音
        （issue #40 的根因，见 TestVoiceMedia 的回归）。"""
        from siwx import voice
        acc, account, chat = make_account(self.tmp, n_texts=1)
        msg_dir = acc / "message"

        decoy = msg_dir / "media_1.db"
        conn = sqlite3.connect(decoy)
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (chat,))
        conn.execute("CREATE TABLE VoiceInfo (chat_name_id INTEGER, create_time INTEGER, "
                     "local_id INTEGER, svr_id INTEGER, voice_data BLOB, data_index TEXT)")
        conn.execute("INSERT INTO VoiceInfo VALUES (?,?,?,?,?,?)",
                     (2, 1_700_000_000, 9, 0, b"\x02#!SILK_V3WRONG", "0"))
        conn.commit(); conn.close()

        conn = sqlite3.connect(msg_dir / "media_0.db")
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (chat,))
        conn.execute("CREATE TABLE VoiceInfo (chat_name_id INTEGER, create_time INTEGER, "
                     "local_id INTEGER, svr_id INTEGER, voice_data BLOB, data_index TEXT)")
        conn.execute("INSERT INTO VoiceInfo VALUES (?,?,?,?,?,?)",
                     (1, 1_700_000_000, 9, 0, b"\x02#!SILK_V3RIGHT", "0"))
        conn.commit(); conn.close()

        data, _info = voice.get_voice(acc, chat=chat, local_id=9, svr_id=0, ts=0)
        self.assertEqual(data, b"#!SILK_V3RIGHT")

    def test_extract_md5_ignores_longer_attributes(self):
        """originsourcemd5 等属性名里含 md5=，必须有左边界。"""
        from siwx import media
        real, decoy = "b" * 32, "a" * 32
        self.assertEqual(
            media.extract_md5_from_xml(f'<msg originsourcemd5="{decoy}" md5="{real}"/>'),
            real)
        self.assertIsNone(media.extract_md5_from_xml(
            f'<msg originsourcemd5="{decoy}"/>'))
        self.assertIsNone(media.extract_md5_from_xml(f'<msg androidmd5="{decoy}"/>'))

    def test_bubble_paths_match_exact_local_id_and_ts(self):
        """<id>*.dat 会命中 91_… 等同目录兄弟文件，必须带下划线边界与 ts。"""
        from siwx import media
        root = self.tmp / "cache"
        target = hashlib.md5(b"wxid_demo_b").hexdigest()
        d = root / "2025-01" / "Message" / target / "Bubble"
        d.mkdir(parents=True, exist_ok=True)
        (d / "9_1700000000_b.dat").write_bytes(b"x")
        (d / "91_1700000000_b.dat").write_bytes(b"y")
        old_find = media._wechat_cache_roots
        media._CACHE_ROOTS_MEMO.clear()
        try:
            media._wechat_cache_roots = lambda _wxid: [root]
            got = media.bubble_paths("wxid_demo_b", "wxid_demo_b", 9, 1_700_000_000)
        finally:
            media._wechat_cache_roots = old_find
            media._CACHE_ROOTS_MEMO.clear()
        self.assertEqual([p.name for p in got], ["9_1700000000_b.dat"])

    def test_decode_content_degrades_visibly(self):
        from siwx import chat_store
        out = chat_store._decode_content(b"\xff\xfeabc")
        self.assertTrue(out)                      # 不再整条置空
        self.assertIn("abc", out)
        self.assertNotEqual(chat_store._decode_content(b"\x28\xb5\x2f\xfdbroken"), "")

    def test_redaction_masks_chinese_account_keys_and_preserves_punctuation(self):
        from siwx import redaction
        raw = "alias_abc12345"
        cases = [
            f"[sessions] 账号={raw}, 返回 10 个会话",
            f"[sessions] 账号={raw}，返回 10 个会话",
            f'{{"账号": "{raw}"}}',
            f"微信号：{raw}".replace("：", ":"),
        ]
        for s in cases:
            out = redaction.apply(s)
            self.assertNotIn(raw, out, s)
            self.assertIn("alia***", out, s)
            self.assertEqual(redaction.apply(out), out, s)
        self.assertIn("，返回", redaction.apply(f"账号={raw}，返回"))
        # 英文键名仍要求词边界
        self.assertEqual(redaction.apply("myaccount=alias_abc12345"), "myaccount=alias_abc12345")


if __name__ == "__main__":
    unittest.main(verbosity=2)
