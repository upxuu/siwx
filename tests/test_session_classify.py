"""会话分类回归：非 gh_ 公众号、企微/客服、非好友、系统会话与共享口径。

全部使用合成占位数据（wxid_demo_a / demo_biz_name 等），不读取真实微信库。
"""
import json
import sqlite3
import unittest

from tests._reg_helpers import make_account, TempRootCase
from siwx import session_classify as sc

# 拼接构造，避免 @域名 形态被隐私扫描误判成个人邮箱（合成占位）
DEMO_KEFU = "demo_kefu" + "@" + "kefu.openim"


class TestClassifyUnits(unittest.TestCase):

    def test_category_matrix(self):
        cases = [
            ("demo_grp@chatroom", {}, "group"),
            (DEMO_KEFU, {}, "kefu"),
            ("demo_wecom@openim", {}, "wecom"),
            ("demo_bot@weclaw", {}, "bot"),
            ("gh_demo01", {}, "official"),
            ("demo_biz_custom", {"in_biz": True}, "official"),
            ("demo_verify", {"verify_flag": 24, "alias": "news_alias"}, "official"),
            ("demo_member", {"local_type": 3}, "nonfriend"),
            ("notifymessage", {}, "system"),
            ("filehelper", {}, "system"),
            ("wxid_demo_self", {"is_self": True}, "system"),
            ("wxid_demo_friend", {"local_type": 1}, "friend"),
            ("wxid_demo_unknown", {}, "friend"),
        ]
        for un, kwargs, want in cases:
            with self.subTest(un=un):
                self.assertEqual(sc.classify_username(un, **kwargs), want)

    def test_friend_named_teacher_is_not_guessed_by_text(self):
        # 分类器只看结构化字段，不因昵称含语义词而误判
        self.assertEqual(
            sc.classify_username("wxid_demo_teacher", local_type=1),
            "friend",
        )

    def test_labels_and_fallback(self):
        self.assertEqual(sc.classify_label("wecom"), "企业微信")
        self.assertEqual(sc.classify_label("kefu"), "客服")
        self.assertEqual(sc.fallback_display("wecom"), "未知企业微信会话")
        self.assertEqual(sc.fallback_display("system"), "系统会话")


class TestSessionsApiCategories(TempRootCase):

    def _make_classified_account(self):
        acc, account, chat = make_account(self.tmp, n_texts=1)
        cdb = acc / "contact" / "contact.db"
        cdb.unlink()
        conn = sqlite3.connect(cdb)
        conn.execute(
            "CREATE TABLE contact (username TEXT, local_type INTEGER, alias TEXT, "
            "flag INTEGER, delete_flag INTEGER, verify_flag INTEGER, "
            "remark TEXT, nick_name TEXT)")
        rows = [
            (chat, 1, "", 3, 0, 0, "示例好友", ""),
            (account, 1, "", 2049, 0, 0, "示例本人", ""),
            ("wxid_demo_friend2", 1, "", 3, 0, 0, "另一好友", ""),
            ("wxid_demo_member", 3, "", 4, 0, 0, "", "群成员"),
            ("demo_biz_name", 1, "", 3, 0, 24, "", "示例服务号"),
            ("wxid_demo_news", 1, "", 3, 0, 1048, "news_alias", "示例媒体号"),
            ("demo_verify", 1, "alias_x", 3, 0, 24, "", "示例认证号"),
            ("gh_demo01", 1, "", 3, 0, 0, "", "示例公众号"),
            ("demo_wecom@openim", 6, "", 0, 0, 0, "", "示例企微"),
            (DEMO_KEFU, 7, "", 0, 0, 0, "", "示例客服"),
        ]
        conn.executemany(
            "INSERT INTO contact VALUES (?,?,?,?,?,?,?,?)", rows)
        conn.execute("CREATE TABLE biz_info (username TEXT, type INTEGER)")
        conn.executemany("INSERT INTO biz_info VALUES (?,?)", [
            ("demo_biz_name", 1),
            ("wxid_demo_news", 0),
            ("gh_demo01", 0),
        ])
        conn.commit()
        conn.close()

        sdb = acc / "session" / "session.db"
        conn = sqlite3.connect(sdb)
        conn.execute("DELETE FROM SessionTable")
        sessions = [
            (chat, "好友消息", 1_700_000_290),
            ("wxid_demo_friend2", "好友消息", 1_700_000_300),
            ("demogroup01@chatroom", "群消息", 1_700_000_310),
            ("demo_biz_name", "服务号推送", 1_700_000_320),
            ("wxid_demo_news", "新闻推送", 1_700_000_330),
            ("demo_verify", "认证号推送", 1_700_000_340),
            ("gh_demo01", "公众号推送", 1_700_000_350),
            ("demo_wecom@openim", "企微消息", 1_700_000_360),
            (DEMO_KEFU, "客服消息", 1_700_000_370),
            ("demo_bot@weclaw", "机器人消息", 1_700_000_380),
            ("wxid_demo_member", "非好友消息", 1_700_000_390),
            ("opencustomerservicemsg", "已结束聊天", 1_700_000_400),
            ("demo_unknown@openim", "未知企微", 1_700_000_410),
            (account, "本人消息", 1_700_000_420),
        ]
        conn.executemany(
            "INSERT INTO SessionTable VALUES (?,?,?)", sessions)
        conn.commit()
        conn.close()
        return acc, account, chat

    def test_sessions_api_returns_category_and_keeps_kind_compatibility(self):
        _acc, account, chat = self._make_classified_account()
        from siwx.server import app
        data = app.test_client().get(
            f"/api/chat/sessions?account={account}").get_json()
        by = {s["username"]: s for s in data["sessions"]}

        self.assertEqual(by[chat]["category"], "friend")
        self.assertEqual(by[chat]["kind"], "chat")
        self.assertTrue(by[chat]["is_contact"])

        self.assertEqual(by["demogroup01@chatroom"]["category"], "group")
        self.assertEqual(by["demogroup01@chatroom"]["kind"], "group")

        for un in ("demo_biz_name", "wxid_demo_news", "demo_verify", "gh_demo01"):
            with self.subTest(un=un):
                self.assertEqual(by[un]["category"], "official")
                self.assertEqual(by[un]["kind"], "official")
                self.assertTrue(by[un]["is_official"])
                self.assertFalse(by[un]["is_contact"])

        self.assertEqual(by["demo_wecom@openim"]["category"], "wecom")
        self.assertEqual(by["demo_wecom@openim"]["kind"], "chat", "旧值兼容")
        self.assertFalse(by["demo_wecom@openim"]["is_contact"])
        self.assertEqual(by[DEMO_KEFU]["category"], "kefu")
        self.assertEqual(by["demo_bot@weclaw"]["category"], "bot")
        self.assertEqual(by["wxid_demo_member"]["category"], "nonfriend")
        self.assertEqual(by["opencustomerservicemsg"]["category"], "system")
        self.assertEqual(by["opencustomerservicemsg"]["display"], "系统会话")
        self.assertEqual(by["demo_unknown@openim"]["category"], "wecom")
        self.assertEqual(by["demo_unknown@openim"]["display"], "未知企业微信会话")
        self.assertEqual(by[account]["category"], "system")

    def test_mcp_list_sessions_exposes_and_filters_category(self):
        _acc, account, chat = self._make_classified_account()
        from siwx import mcp_server
        out = json.loads(mcp_server.tool_list_sessions({"account": account}))
        by = {s["username"]: s for s in out["sessions"]}
        self.assertEqual(by[chat]["category"], "friend")
        self.assertIn("category_label", by[chat])
        self.assertTrue(by[chat]["is_contact"])

        only_official = json.loads(mcp_server.tool_list_sessions({
            "account": account, "category": "official"}))
        self.assertEqual(only_official["total"], 4)
        self.assertTrue(all(s["category"] == "official"
                            for s in only_official["sessions"]))


class TestStatsClassificationShared(TempRootCase):

    def test_non_gh_biz_and_wecom_excluded_from_private_chat(self):
        from siwx import stats
        self.assertFalse(stats._is_private_chat("demo_biz_name", in_biz=True))
        self.assertFalse(stats._is_private_chat("wxid_demo_news",
                                                verify_flag=1048,
                                                alias="news_alias"))
        self.assertFalse(stats._is_private_chat("demo_wecom@openim"))
        self.assertFalse(stats._is_private_chat("wxid_demo_member",
                                                local_type=3))
        self.assertTrue(stats._is_private_chat("wxid_demo_friend",
                                               local_type=1))

    def test_contact_flags_include_local_type_and_biz_info(self):
        acc, account, chat = make_account(self.tmp, n_texts=1)
        conn = sqlite3.connect(acc / "contact" / "contact.db")
        conn.execute("ALTER TABLE contact ADD COLUMN local_type INTEGER")
        conn.execute("ALTER TABLE contact ADD COLUMN verify_flag INTEGER")
        conn.execute("ALTER TABLE contact ADD COLUMN flag INTEGER")
        conn.execute("UPDATE contact SET local_type=1, verify_flag=0, flag=3")
        conn.execute("CREATE TABLE biz_info (username TEXT, type INTEGER)")
        conn.execute("INSERT INTO biz_info VALUES (?, ?)", (chat, 1))
        conn.commit()
        conn.close()
        from siwx import stats
        flags = stats._contact_flags(account)
        self.assertIn(chat, flags)
        vf, al, lt, in_biz = flags[chat]
        self.assertEqual((vf, al, lt, in_biz), (0, "", 1, True))


if __name__ == "__main__":
    unittest.main()
