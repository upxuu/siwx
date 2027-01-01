"""回归测试（聊天 API 与统计）：分片索引、会话列表、消息流、翻页、筛选、自身身份与统计。"""
import shutil
import sqlite3
from pathlib import Path
import unittest

from tests._reg_helpers import _msg_table, make_shard, make_account, TempRootCase
from siwx import chat_store


class TestShardIndex(TempRootCase):

    def test_index_finds_only_real_shards(self):
        acc, _account, chat = make_account(self.tmp, n_texts=3)
        shards = chat_store.shards_for(acc, chat)
        self.assertEqual([p.name for p in shards], ["message_0.db"])
        # 不含 Msg_ 表的库不应出现在索引里
        idx = chat_store.shard_index(acc / "message")
        self.assertNotIn("media_0.db", [p.name for ps in idx.values() for p in ps])

    def test_unknown_chat_returns_empty(self):
        acc, _account, _chat = make_account(self.tmp)
        self.assertEqual(chat_store.shards_for(acc, "wxid_nobody"), [])

    def test_index_is_cached(self):
        acc, _account, chat = make_account(self.tmp)
        chat_store.shards_for(acc, chat)
        first = chat_store.shard_index(acc / "message")
        second = chat_store.shard_index(acc / "message")
        self.assertIs(first, second, "第二次调用应命中缓存（同一对象）")

    def test_message_tables_by_shard(self):
        acc, _account, chat = make_account(self.tmp)
        by_shard = chat_store.message_tables_by_shard(acc)
        only = acc / "message" / "message_0.db"
        self.assertEqual(len(by_shard), 1)
        self.assertIn(only, by_shard)
        self.assertEqual(by_shard[only], [_msg_table(chat)])


class TestSessionsApi(TempRootCase):

    def test_filters_ghost_sessions_and_marks_official_accounts(self):
        acc, account, chat = make_account(self.tmp, n_texts=3)
        sdb = acc / "session" / "session.db"
        conn = sqlite3.connect(sdb)
        conn.executemany("INSERT INTO SessionTable VALUES (?,?,?)", [
            ("gh_live", "公众号摘要", 1_700_000_100),
            ("gh_empty", "", 0),
            ("brandsessionholder", "聚合入口", 1_700_000_200),
            ("@placeholder_foldgroup", "占位入口", 1_700_000_201),
        ])
        conn.commit(); conn.close()
        cdb = acc / "contact" / "contact.db"
        conn = sqlite3.connect(cdb)
        conn.execute("INSERT INTO contact VALUES (?,?,?,?)",
                     ("gh_live", "公众号A", "", ""))
        conn.commit(); conn.close()

        from siwx.server import app
        data = app.test_client().get(f"/api/chat/sessions?account={account}").get_json()
        usernames = {s["username"]: s for s in data["sessions"]}
        self.assertIn(chat, usernames)
        self.assertIn("gh_live", usernames)
        self.assertTrue(usernames["gh_live"]["is_official"])
        self.assertEqual(usernames["gh_live"]["kind"], "official")
        self.assertEqual(usernames["gh_live"]["display"], "公众号A")
        self.assertNotIn("gh_empty", usernames)
        self.assertNotIn("brandsessionholder", usernames)
        self.assertNotIn("@placeholder_foldgroup", usernames)

    def test_sessions_api_uses_cache_after_first_call(self):
        acc, account, _chat = make_account(self.tmp, n_texts=3)
        from siwx.server import app
        client = app.test_client()
        self.assertEqual(client.get(f"/api/chat/sessions?account={account}").status_code, 200)

        opened = []
        real_connect = sqlite3.connect
        def spy(path, *a, **k):
            opened.append(Path(path).name)
            return real_connect(path, *a, **k)
        sqlite3.connect = spy
        try:
            r = client.get(f"/api/chat/sessions?account={account}")
        finally:
            sqlite3.connect = real_connect
        self.assertEqual(r.status_code, 200)
        self.assertEqual(opened, [], "会话列表缓存命中时不应再打开 contact/session 数据库")

    def test_sessions_api_includes_has_avatar_and_invalidates_on_head_image_db(self):
        acc, account, chat = make_account(self.tmp, n_texts=2)
        sdb = acc / "session" / "session.db"
        conn = sqlite3.connect(sdb)
        conn.execute("INSERT INTO SessionTable VALUES (?,?,?)",
                     ("wxid_no_avatar", "无头像", 1_700_000_050))
        conn.commit(); conn.close()
        from siwx.server import app
        client = app.test_client()
        d1 = client.get(f"/api/chat/sessions?account={account}").get_json()
        s1 = {s["username"]: s for s in d1["sessions"]}
        self.assertFalse(s1[chat]["has_avatar"])
        self.assertFalse(s1["wxid_no_avatar"]["has_avatar"])

        # 新增 head_image.db 后应使会话缓存失效并正确标记 has_avatar
        hi_dir = acc / "head_image"
        hi_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(hi_dir / "head_image.db")
        conn.execute("CREATE TABLE head_image(username TEXT PRIMARY KEY, md5 TEXT, image_buffer BLOB, update_time INTEGER)")
        conn.execute("INSERT INTO head_image VALUES (?,?,?,?)",
                     (chat, "a" * 32, b"\xff\xd8\xff\xd9", 1))
        conn.commit(); conn.close()

        d2 = client.get(f"/api/chat/sessions?account={account}").get_json()
        s2 = {s["username"]: s for s in d2["sessions"]}
        self.assertTrue(s2[chat]["has_avatar"])
        self.assertFalse(s2["wxid_no_avatar"]["has_avatar"])


class TestMessageStream(TempRootCase):

    def test_stream_yields_all_in_order(self):
        acc, account, chat = make_account(self.tmp, n_texts=12)
        from siwx.export_stream import message_stream
        msgs = list(message_stream(acc, chat, account=account))
        self.assertEqual(len(msgs), 12)
        ts = [m["createTime"] for m in msgs]
        self.assertEqual(ts, sorted(ts), "必须按时间正序")
        self.assertEqual(msgs[0]["content"], "第 0 条消息")
        self.assertEqual(msgs[0]["senderDisplayName"], "联系人B")

    def test_count_matches_stream(self):
        acc, account, chat = make_account(self.tmp, n_texts=7)
        from siwx.export_stream import count_messages, message_stream
        self.assertEqual(count_messages(acc, chat),
                         len(list(message_stream(acc, chat, account=account))))

    def test_shard_scan_is_avoided(self):
        """索引建好之后，不含 Msg_ 表的库不应再被打开。

        索引本身需要扫一遍目录（这是必要的一次性成本）；收益体现在后续调用：
        每个会话的两遍导出、多会话批量、聊天页都直接命中缓存。
        """
        acc, account, chat = make_account(self.tmp, n_texts=3)
        from siwx.export_stream import message_stream

        # 预热：第一次会扫全部 *.db 建立索引
        list(message_stream(acc, chat, account=account))

        opened = []
        real_connect = sqlite3.connect

        def spy(path, *a, **k):
            opened.append(Path(path).name)
            return real_connect(path, *a, **k)

        sqlite3.connect = spy
        try:
            list(message_stream(acc, chat, account=account))
        finally:
            sqlite3.connect = real_connect

        self.assertNotIn("media_0.db", opened, "索引未生效：仍在打开无关分片")
        self.assertNotIn("message_fts.db", opened, "索引未生效：仍在打开无关分片")
        self.assertIn("message_0.db", opened)

    def test_index_survives_dir_change(self):
        """目录内容变化后索引应自动失效并重建。

        签名含文件名集合（_dir_signature: (name, size, mtime_ns)），
        新增分片必然改变签名，无需等待 mtime 推进。
        """
        acc, account, chat = make_account(self.tmp, n_texts=3)
        self.assertEqual(len(chat_store.shards_for(acc, chat)), 1)
        make_shard(acc / "message" / "message_1.db", chat, ["后加的"])
        self.assertEqual(len(chat_store.shards_for(acc, chat)), 2)


class TestStatsApi(TempRootCase):
    """聊天统计：跨分片聚合、类型分布、时间维度、缓存与过滤。"""

    @staticmethod
    def _make_stats_account(root: Path, account="wxid_demo_a"):
        """构造含多分片、多类型、多发送者的统计样本。"""
        acc = root / "output" / account
        msg_dir = acc / "message"
        msg_dir.mkdir(parents=True, exist_ok=True)
        # 固定基准时间（本地时区正午）：任何时区下这 6 条消息的本地日期都是
        # 2023-11-15。此前硬编码 epoch（=2023-11-15 06:13 +08:00），在 UTC 的
        # CI 上跨到 11-14/11-15 两天，日期过滤用例把 6 条过滤成了 1 条。
        from datetime import datetime
        base = int(datetime(2023, 11, 15, 12, 0, 0).timestamp())

        def shard(name, chat, rows):
            conn = sqlite3.connect(msg_dir / name)
            t = _msg_table(chat)
            conn.execute(f"""CREATE TABLE [{t}] (
                local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER,
                create_time INTEGER, origin_source INTEGER, real_sender_id INTEGER,
                message_content BLOB, packed_info_data BLOB)""")
            for i, (ltype, ts, sid) in enumerate(rows):
                conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                             (i + 1, 100 + i, ltype, ts, 0, sid, b"x", None))
            conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (chat,))
            conn.commit()
            conn.close()

        # 分片 0：文本 + 图片，发送者 1
        shard("message_0.db", "wxid_demo_b",
              [(1, base, 1), (1, base + 3600, 1), (3, base + 7200, 1)])
        # 分片 1：表情 + 语音，发送者 2
        shard("message_1.db", "wxid_demo_c",
              [(47, base + 100, 2), (34, base + 200, 2)])
        # 分片 2：系统消息 + 一年前的文本
        shard("message_2.db", "wxid_demo_d",
              [(10000, base + 300, 0), (1, base - 400 * 86400, 1)])

        # 三个不同会话 → chat_count 应为 3；联系人库用于验证排行显示昵称。
        (acc / "contact").mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(acc / "contact" / "contact.db")
        c.execute("CREATE TABLE contact (username TEXT, remark TEXT, nick_name TEXT, "
                  "alias TEXT, verify_flag INTEGER)")
        c.executemany("INSERT INTO contact VALUES (?,?,?,?,?)", [
            ("wxid_demo_b", "联系人B", "", "", 0),
            ("wxid_demo_c", "", "联系人C", "", 0),
            ("wxid_demo_d", "", "联系人D", "", 0),
            ("gh_demo01", "", "公众号A", "news_alias", 1053),
            ("demogroup01@chatroom", "", "群聊A", "", 0),
        ])
        c.commit()
        c.close()
        return acc, account

    def test_overview_totals_and_types(self):
        self._make_stats_account(self.tmp)
        from siwx.server import app
        r = app.test_client().get("/api/stats/overview?account=wxid_demo_a")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertEqual(d["total"], 7)
        self.assertEqual(d["chat_count"], 3)
        self.assertEqual(d["shards"], 3)
        # 类型分组：文本 3、图片 1、表情 1、语音 1、系统 1（合计 7）
        groups = {g["label"]: g["count"] for g in d["type_groups"]}
        self.assertEqual(groups.get("文本"), 3)
        self.assertEqual(groups.get("图片"), 1)
        self.assertEqual(groups.get("表情"), 1)
        self.assertEqual(groups.get("语音"), 1)
        self.assertEqual(groups.get("系统"), 1)
        # 分组之和必须等于总量，否则图表会缺数据
        self.assertEqual(sum(groups.values()), d["total"])

    def test_hour_and_weekday_histograms(self):
        self._make_stats_account(self.tmp)
        from siwx.server import app
        d = app.test_client().get("/api/stats/overview?account=wxid_demo_a").get_json()
        self.assertEqual(len(d["by_hour"]), 24)
        self.assertEqual(len(d["by_weekday"]), 7)
        # 直方图总量应等于消息总数（每条消息恰好落进一个小格）
        self.assertEqual(sum(d["by_hour"]), d["total"])
        self.assertEqual(sum(d["by_weekday"]), d["total"])

    def test_month_series_spans_multiple_months(self):
        self._make_stats_account(self.tmp)
        from siwx.server import app
        d = app.test_client().get("/api/stats/overview?account=wxid_demo_a").get_json()
        # 样本含一年前的消息 → 至少两个不同月份
        self.assertGreaterEqual(len(d["by_month"]), 2)
        self.assertEqual(sum(m["count"] for m in d["by_month"]), d["total"])

    def test_top_senders_only_private_and_resolves_nickname(self):
        acc, _account = self._make_stats_account(self.tmp)
        # 群聊与公众号给更多消息，若未过滤会排到第一。
        msg_dir = acc / "message"
        def add_shard(name, chat, n):
            conn = sqlite3.connect(msg_dir / name)
            t = _msg_table(chat)
            conn.execute(f"""CREATE TABLE [{t}] (
                local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER,
                create_time INTEGER, origin_source INTEGER, real_sender_id INTEGER,
                message_content BLOB, packed_info_data BLOB)""")
            for i in range(n):
                conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                             (i + 1, 200 + i, 1, 1_700_000_000 + i, 0, 1, b"x", None))
            conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (chat,))
            conn.commit()
            conn.close()
        add_shard("message_3.db", "demogroup01@chatroom", 20)
        add_shard("message_4.db", "gh_demo01", 30)

        from siwx import stats
        stats.clear_cache()
        from siwx.server import app
        d = app.test_client().get("/api/stats/overview?account=wxid_demo_a&refresh=1").get_json()
        top = {s["wxid"]: s for s in d["top_senders"]}
        self.assertNotIn("demogroup01@chatroom", top)
        self.assertNotIn("gh_demo01", top)
        # 排行按私聊会话聚合，且展示联系人备注/昵称。
        self.assertEqual(top["wxid_demo_b"]["count"], 3)
        self.assertEqual(top["wxid_demo_b"]["name"], "联系人B")
        self.assertEqual(top["wxid_demo_c"]["name"], "联系人C")

    def test_date_filter_narrows_all_statistics(self):
        self._make_stats_account(self.tmp)
        from siwx.server import app
        c = app.test_client()
        full = c.get("/api/stats/overview?account=wxid_demo_a").get_json()
        filtered = c.get(
            "/api/stats/overview?account=wxid_demo_a&start=2023-11-15&end=2023-11-15"
        ).get_json()
        # 样本里 6 条在 2023-11-15，1 条在 400 天前；过滤应影响整页指标。
        self.assertEqual(full["total"], 7)
        self.assertEqual(filtered["total"], 6)
        self.assertEqual(sum(m["count"] for m in filtered["by_month"]), 6)
        self.assertEqual(sum(filtered["by_hour"]), 6)
        self.assertEqual(sum(filtered["by_weekday"]), 6)
        groups = {g["label"]: g["count"] for g in filtered["type_groups"]}
        self.assertEqual(groups.get("文本"), 2)
        top = {s["wxid"]: s["count"] for s in filtered["top_senders"]}
        # wxid_demo_d 在当天只有 1 条系统消息；一年前那条文本不应混进范围内。
        self.assertEqual(top.get("wxid_demo_d"), 1)

    def test_cache_hit_after_first_compute(self):
        acc, account = self._make_stats_account(self.tmp)
        from siwx import stats
        stats.clear_cache()
        stats.compute_stats(account)
        self.assertTrue((acc / ".siwx_stats.json").is_file())
        sig = stats.signature(account)
        self.assertIsNotNone(sig)
        # 磁盘缓存可被读取（内容与签名匹配）
        cached = stats._load_disk_cache(account, sig)
        self.assertIsNotNone(cached)
        self.assertEqual(cached["total"], 7)

    def test_cache_invalidated_when_shard_changes(self):
        acc, account = self._make_stats_account(self.tmp)
        from siwx import stats
        stats.clear_cache()
        stats.compute_stats(account)
        old_sig = stats.signature(account)
        # 追加一个分片 → 签名必须变化，否则统计会永久停在旧结果
        conn = sqlite3.connect(acc / "message" / "message_9.db")
        t = _msg_table("wxid_new")
        conn.execute(f"""CREATE TABLE [{t}] (
            local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER,
            create_time INTEGER, origin_source INTEGER, real_sender_id INTEGER,
            message_content BLOB, packed_info_data BLOB)""")
        conn.execute(f"INSERT INTO [{t}] VALUES (1,1,1,1700000500,0,1,?,NULL)", (b"x",))
        conn.commit()
        conn.close()
        new_sig = stats.signature(account)
        self.assertNotEqual(old_sig, new_sig)
        self.assertIsNone(stats._load_disk_cache(account, new_sig))
        self.assertEqual(stats.compute_stats(account)["total"], 8)

    def test_accounts_endpoint_lists_only_decrypted(self):
        self._make_stats_account(self.tmp)
        (self.tmp / "output" / "wxid_no_msg").mkdir(parents=True, exist_ok=True)
        from siwx.server import app
        d = app.test_client().get("/api/stats/accounts").get_json()
        names = [a["wxid"] for a in d["accounts"]]
        self.assertIn("wxid_demo_a", names)
        self.assertNotIn("wxid_no_msg", names)

    def test_overview_requires_account(self):
        from siwx.server import app
        self.assertEqual(app.test_client().get("/api/stats/overview").status_code, 400)

    def test_overview_unknown_account_is_404(self):
        from siwx.server import app
        r = app.test_client().get("/api/stats/overview?account=wxid_missing")
        self.assertEqual(r.status_code, 404)

    def test_refresh_endpoint_recomputes(self):
        self._make_stats_account(self.tmp)
        from siwx.server import app
        r = app.test_client().post("/api/stats/refresh", json={"account": "wxid_demo_a"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual(r.get_json()["total"], 7)

    def test_empty_account_returns_zeroes(self):
        acc = self.tmp / "output" / "wxid_empty"
        (acc / "message").mkdir(parents=True, exist_ok=True)
        from siwx.server import app
        d = app.test_client().get("/api/stats/overview?account=wxid_empty").get_json()
        self.assertEqual(d["total"], 0)
        self.assertEqual(d["chat_count"], 0)
        self.assertEqual(d["type_groups"], [])


class TestLimitGuard(TempRootCase):

    def test_negative_limit_is_clamped(self):
        acc, account, chat = make_account(self.tmp, n_texts=30)
        from siwx.server import app
        c = app.test_client()
        r = c.get(f"/api/chat/messages?account={account}&chat={chat}&limit=-1")
        self.assertEqual(r.status_code, 200)
        n = len(r.get_json()["messages"])
        self.assertLessEqual(n, 300)
        self.assertGreater(n, 0)


class TestChatTimelineAndStats(TempRootCase):

    def test_timeline_and_conversation_stats(self):
        _acc, account, chat = make_account(self.tmp, n_texts=6)
        from siwx.server import app
        c = app.test_client()
        tl = c.get(f"/api/chat/timeline?account={account}&chat={chat}")
        self.assertEqual(tl.status_code, 200)
        self.assertEqual(tl.get_json()["total"], 6)
        self.assertTrue(tl.get_json()["months"])
        month = tl.get_json()["months"][0]["month"]
        days = c.get(f"/api/chat/timeline?account={account}&chat={chat}&month={month}")
        self.assertEqual(days.status_code, 200)
        self.assertEqual(days.get_json()["total"], 6)
        self.assertTrue(days.get_json()["days"])

        st = c.get(f"/api/chat/stats?account={account}&chat={chat}")
        self.assertEqual(st.status_code, 200)
        d = st.get_json()
        self.assertEqual(d["total"], 6)
        self.assertEqual(d["types"][0]["label"], "文本消息")
        self.assertGreaterEqual(d["active_days"], 1)


class TestSameSecondPagination(TempRootCase):
    """向上翻页原来只按 `create_time < before` 取数：翻页边界落在同一秒的
    一批消息中间时，剩余同秒消息会被永久跳过。升级为 (create_time,
    local_id) 组合游标后必须能全部翻出；只传 before 时保持旧语义。"""

    def _make_same_second_account(self):
        acc, account, chat = make_account(self.tmp, n_texts=0)
        db = acc / "message" / "message_0.db"
        t = _msg_table(chat)
        conn = sqlite3.connect(db)
        # ts=100 同秒 4 条（id 1~4，新→旧写入），ts=50 两条（id 5~6）
        for lid, ts in [(1, 100), (2, 100), (3, 100), (4, 100), (5, 50), (6, 50)]:
            content = f"消息 {lid}".encode("utf-8")
            conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                         (lid, 1000 + lid, 1, ts, 0, 1, content, None))
        conn.commit()
        conn.close()
        chat_store._SHARD_INDEX.clear()
        return account, chat

    def test_same_second_messages_are_not_skipped(self):
        from siwx.server import app
        account, chat = self._make_same_second_account()
        client = app.test_client()
        base = f"/api/chat/messages?account={account}&chat={chat}&limit=3"

        page1 = client.get(base).get_json()
        self.assertEqual([m["id"] for m in page1["messages"]], [2, 3, 4])
        self.assertTrue(page1["has_more"])

        cursor = page1["messages"][0]
        url = (f"{base}&before={cursor['ts']}&before_id={cursor['id']}")
        page2 = client.get(url).get_json()
        # 修复前：before=100 只按 `ts < 100` 取 → id=1（同秒）永久丢失
        self.assertEqual(sorted(m["id"] for m in page2["messages"]), [1, 5, 6])
        self.assertFalse(page2["has_more"])

    def test_legacy_before_only_cursor_still_works(self):
        from siwx.server import app
        account, chat = self._make_same_second_account()
        client = app.test_client()
        page = client.get(
            f"/api/chat/messages?account={account}&chat={chat}&limit=10&before=100"
        ).get_json()
        self.assertEqual(sorted(m["id"] for m in page["messages"]), [5, 6])


class TestOwnerBase(TempRootCase):
    """is_me 依赖"从账号目录名 wxid_xxx_<uin> 推断本人原始 wxid"。
    原实现 split("_6")[0] 赌 uin 以 6 开头、且是任意子串匹配：
    uin 不以 6 开头时 is_me 全灭；wxid 本体含 6 开头段（如
    wxid_6abc_6001）时直接得到 "wxid"。也不能改用 media.clean_wxid()
    ——它对 wxid_a_b_1234 会切错，且语义被 MMKV 密钥派生依赖。"""

    def test_owner_base_matrix(self):
        from siwx.chat_store import owner_base
        cases = [
            ("wxid_abc_6001", "wxid_abc"),      # 常规：uin 以 6 开头
            ("wxid_abc_123456", "wxid_abc"),    # uin 不以 6 开头（旧实现切错）
            ("wxid_a_b_1234", "wxid_a_b"),      # wxid 本体含下划线
            ("wxid_6abc_6001", "wxid_6abc"),    # wxid 本体含 6 开头段
            ("my_custom_id", "my_custom_id"),   # 自定义账号 ID（无数字后缀）
            ("wxid_abc", "wxid_abc"),           # 无 uin 后缀
            ("", ""),
            (None, ""),
        ]
        for inp, want in cases:
            self.assertEqual(owner_base(inp), want, f"owner_base({inp!r})")

    def test_is_me_uses_owner_base(self):
        # uin 不以 6 开头的账号目录，自己发的消息 is_me / isSend 必须正确
        acc, account, chat = make_account(self.tmp, account="wxid_me_123456",
                                          chat="wxid_demo_b")
        db = acc / "message" / "message_0.db"
        t = _msg_table(chat)
        conn = sqlite3.connect(db)
        content = "wxid_me_123456:\n自己发的消息".encode("utf-8")
        conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                     (999, 1999, 1, 1_700_000_500, 1, None, content, None))
        conn.commit()
        conn.close()
        chat_store._SHARD_INDEX.clear()
        from siwx.export_stream import message_stream
        msgs = list(message_stream(acc, chat, account=account))
        mine = [m for m in msgs if m["localId"] == 999]
        self.assertTrue(mine and mine[0]["isSend"] == 1,
                        "uin 不以 6 开头时 is_me 判定失败")


class TestSelfIdentity(TempRootCase):
    """is_me 判定：账号目录名带十六进制设备后缀（wxid_xxx_d901）时，
    本人消息（发送者为不带后缀的原始 wxid）不得被错判为对方。
    实测案例：743 条本人文本落左侧、15 条通话错落右侧。"""

    def _make_hex_account(self, contacts):
        """账号目录名 wxid_abc_d901；contacts 是放进 contact 表的 username 列表。"""
        acc = self.tmp / "output" / "wxid_abc_d901"
        if acc.exists():
            shutil.rmtree(acc)
        msg_dir = acc / "message"
        msg_dir.mkdir(parents=True, exist_ok=True)
        (acc / "contact").mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(acc / "contact" / "contact.db")
        c.execute("CREATE TABLE contact (username TEXT, remark TEXT, "
                  "nick_name TEXT, alias TEXT)")
        for u in contacts:
            c.execute("INSERT INTO contact VALUES (?,?,?,?)", (u, u, u, ""))
        c.commit(); c.close()
        # Name2Id: 1=peer, 2=原始 wxid, 3=设备后缀变体；三条消息各指一个
        chat = "wxid_peer"
        t = _msg_table(chat)
        conn = sqlite3.connect(msg_dir / "message_0.db")
        conn.execute(f"""CREATE TABLE [{t}] (
            local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER,
            create_time INTEGER, origin_source INTEGER, real_sender_id INTEGER,
            message_content BLOB, packed_info_data BLOB)""")
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        for i, u in enumerate((chat, "wxid_abc", "wxid_abc_d901"), start=1):
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (?,?)",
                         (i, u))
        for i, (ts, rsid) in enumerate([(1_700_000_001, 2),   # 本人（原始 wxid）
                                        (1_700_000_002, 1),   # 对方
                                        (1_700_000_003, 3),   # 本人（后缀变体）
                                        (1_700_000_004, 2)]):  # 本人（原始 wxid）
            conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                         (i + 1, 1000 + i, 1, ts, 0, rsid,
                          f"消息{i}".encode("utf-8"), None))
        conn.commit(); conn.close()
        return acc, chat

    def test_message_stream_marks_self_correctly(self):
        acc, chat = self._make_hex_account(["wxid_abc", "wxid_peer"])
        from siwx.export_stream import message_stream
        msgs = list(message_stream(acc, chat, None, None,
                                   "wxid_abc_d901", None))
        self.assertEqual([(m["isSend"], m["senderUsername"]) for m in msgs],
                         [(1, "wxid_abc"),      # 原始 wxid → 本人
                          (0, "wxid_peer"),     # 对方不受影响
                          (1, "wxid_abc"),      # 设备后缀变体 → 本人，归一到原始 wxid
                          (1, "wxid_abc")])
        # 归一后本人名字可解析
        self.assertEqual(msgs[2]["senderDisplayName"], "wxid_abc")

    def test_self_ids_gating(self):
        """剥十六进制后缀必须有联系人佐证：目录名与 base 都存在 → 不剥。"""
        from siwx.chat_store import self_ids_for
        acc, _chat = self._make_hex_account(["wxid_abc", "wxid_peer"])
        preferred, ids = self_ids_for(acc, "wxid_abc_d901")
        self.assertEqual(preferred, "wxid_abc")
        self.assertEqual(set(ids), {"wxid_abc", "wxid_abc_d901"})
        # 完整目录名也是联系人（罕见但可能是真实 wxid）→ 不剥离
        acc2, _ = self._make_hex_account(["wxid_abc", "wxid_abc_d901"])
        preferred2, ids2 = self_ids_for(acc2, "wxid_abc_d901")
        self.assertEqual(preferred2, "wxid_abc_d901")
        self.assertEqual(set(ids2), {"wxid_abc_d901"})
        # 联系人表里谁都不存在 → 维持旧行为（不剥离）
        acc3, _ = self._make_hex_account([])
        preferred3, ids3 = self_ids_for(acc3, "wxid_abc_d901")
        self.assertEqual(preferred3, "wxid_abc_d901")
        self.assertEqual(set(ids3), {"wxid_abc_d901"})

    def test_messages_api_forward_paging_and_owner(self):
        """/api/chat/messages：after 正向翻页、has_newer、owner 字段。"""
        acc, account, chat = make_account(self.tmp, n_texts=6)
        from siwx.server import app
        client = app.test_client()
        base = (f"/api/chat/messages?account={account}&chat={chat}")
        r1 = client.get(f"{base}&limit=2").get_json()
        self.assertEqual(len(r1["messages"]), 2)          # 最新的 2 条
        self.assertFalse(r1["has_newer"])                 # 打开会话=最新窗口
        self.assertEqual(r1["owner"], account)            # 本人 wxid（无后缀场景）
        # 反向翻页带游标 → 窗口之后还有消息
        before_ts = r1["messages"][0]["ts"]
        r2 = client.get(f"{base}&limit=2&before={before_ts}").get_json()
        self.assertTrue(r2["has_newer"])
        # 正向从 r2 页尾继续 → 回到 r1 的内容；6 条消息 limit 2 时
        # r3 已是最后一页，has_more=False
        last = r2["messages"][-1]
        r3 = client.get(f"{base}&limit=2&after={last['ts']}"
                        f"&after_id={last['id']}").get_json()
        self.assertEqual([m["id"] for m in r3["messages"]],
                         [m["id"] for m in r1["messages"]])
        self.assertFalse(r3["has_more"])
        # 越过最后一页 → 空页且 has_more=False
        last3 = r3["messages"][-1]
        r4 = client.get(f"{base}&limit=2&after={last3['ts']}"
                        f"&after_id={last3['id']}").get_json()
        self.assertEqual(r4["messages"], [])
        self.assertFalse(r4["has_more"])


class TestChatMessageFilter(TempRootCase):
    """/api/chat/messages 的 q/kind/start/end 筛选。

    message_content 可能是 zstd 压缩 BLOB，SQL LIKE 对压缩行失明——
    关键词匹配必须在 Python 层解码后做；本类用压缩+明文混合样本验证
    完整性、精确总数、类型/日期过滤与游标分页语义。"""

    def _seed(self):
        """在 make_account 的会话里铺多类型样本 + 1 条 zstd 压缩文本。"""
        acc, account, chat = make_account(self.tmp, n_texts=0)
        conn = sqlite3.connect(acc / "message" / "message_0.db")
        t = _msg_table(chat)
        base = 1_700_000_000
        rows = [
            (1, 1, base, "普通的第 1 条"),
            (2, 1, base + 10, "开会啦，会议纪要在群里"),
            (3, 3, base + 20, ""),                       # 图片
            (4, 34, base + 30, ""),                      # 语音
            (5, 43, base + 40, ""),                      # 视频
            (6, 47, base + 50, ""),                      # 表情
            (7, 49, base + 60, "<msg><title>周报链接</title></msg>"),
            (8, 10000, base + 70, "有人进了群"),
            (9, 1, base + 80, "第二场会议纪要已同步"),
            (11, 1, base + 100, "Project Phoenix kickoff"),
        ]
        for lid, ltype, ts, content in rows:
            conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                         (lid, 1000 + lid, ltype, ts, 0, 1,
                          content.encode("utf-8"), None))
        # zstd 压缩行：SQL LIKE 不可见，只有 Python 解码路径能搜到；
        # 时间戳放到次日（+25h），日期过滤两侧都可测
        try:
            import zstandard
            comp = zstandard.ZstdCompressor().compress(
                "这份机密文件请查收".encode("utf-8"))
            conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                         (10, 1009, 1, base + 90000, 0, 1, comp, None))
        except ImportError:
            pass
        conn.commit()
        conn.close()
        from datetime import datetime
        self.day = datetime.fromtimestamp(base).strftime("%Y-%m-%d")
        self.late_day = datetime.fromtimestamp(base + 90000).strftime("%Y-%m-%d")
        return acc, account, chat

    def _get(self, account, chat, query=""):
        from siwx.server import app
        return app.test_client().get(
            f"/api/chat/messages?account={account}&chat={chat}{query}").get_json()

    def test_keyword_search_total_and_content(self):
        acc, account, chat = self._seed()
        r = self._get(account, chat, "&q=%E4%BC%9A%E8%AE%AE%E7%BA%AA%E8%A6%81")
        self.assertTrue(r["filtered"])
        self.assertEqual(r["total"], 2)
        self.assertEqual(len(r["messages"]), 2)
        self.assertTrue(all("会议纪要" in m["text"] for m in r["messages"]))
        self.assertFalse(r["has_more"])
        self.assertFalse(r["has_newer"])
        # 英文关键词大小写不敏感
        r2 = self._get(account, chat, "&q=phoenix")
        self.assertEqual(r2["total"], 1)
        self.assertIn("Phoenix", r2["messages"][0]["text"])

    def test_keyword_search_finds_zstd_row(self):
        acc, account, chat = self._seed()
        r = self._get(account, chat, "&q=%E6%9C%BA%E5%AF%86")
        self.assertEqual(r["total"], 1)
        self.assertIn("机密", r["messages"][0]["text"])

    def test_kind_cursor_paging_semantics(self):
        """筛选模式游标分页与普通分页同语义：不重不漏、total 稳定。"""
        acc, account, chat = self._seed()
        base = "/api/chat/messages?account=%s&chat=%s" % (account, chat)
        from siwx.server import app
        c = app.test_client()
        r1 = c.get(f"{base}&kind=text&limit=2").get_json()
        self.assertEqual(r1["total"], 5)           # 3 条明文 + 英文行 + 压缩行
        self.assertEqual(len(r1["messages"]), 2)
        self.assertTrue(r1["has_more"])
        self.assertFalse(r1["has_newer"])          # 打开会话 = 最新匹配窗口
        # 反向翻页：total 不变，翻到最旧后 has_more=False，游标不重不漏
        seen, cur = [m["id"] for m in r1["messages"]], r1["messages"][0]
        while True:
            r = c.get(f"{base}&kind=text&limit=2"
                      f"&before={cur['ts']}&before_id={cur['id']}").get_json()
            if not r["messages"]:
                break
            seen.extend(m["id"] for m in r["messages"])
            self.assertEqual(r["total"], r1["total"])
            cur = r["messages"][0]
            if not r["has_more"]:
                break
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(len(seen), 5)
        # 正向：after 游标从最旧处继续 → 有更新的匹配
        r2 = c.get(f"{base}&kind=text&limit=2"
                   f"&after={cur['ts']}&after_id={cur['id']}").get_json()
        self.assertTrue(r2["messages"])
        self.assertTrue(r2["has_newer"])

    def test_kind_filter_maps_to_type_groups(self):
        acc, account, chat = self._seed()
        for kind, ltype in (("image", 3), ("voice", 34), ("video", 43),
                            ("sticker", 47), ("link", 49), ("system", 10000)):
            r = self._get(account, chat, f"&kind={kind}")
            self.assertEqual(r["total"], 1, kind)
            self.assertEqual(r["messages"][0]["type"], ltype, kind)
        # 文本 = 3 条明文 + 英文行 + 压缩行
        r = self._get(account, chat, "&kind=text")
        self.assertEqual(r["total"], 5)
        # 非法 kind → 400
        from siwx.server import app
        resp = app.test_client().get(
            f"/api/chat/messages?account={account}&chat={chat}&kind=bogus")
        self.assertEqual(resp.status_code, 400)

    def test_date_range_filter(self):
        acc, account, chat = self._seed()
        r = self._get(account, chat, f"&start={self.day}&end={self.day}")
        self.assertEqual(r["total"], 10)     # 首日样本 10 条（压缩行在次日）
        r2 = self._get(account, chat, f"&start={self.late_day}")
        self.assertEqual(r2["total"], 1)     # 次日只有压缩行
        # 非法日期 → 400
        from siwx.server import app
        resp = app.test_client().get(
            f"/api/chat/messages?account={account}&chat={chat}&start=abc")
        self.assertEqual(resp.status_code, 400)

    def test_too_long_keyword_rejected(self):
        acc, account, chat = self._seed()
        from siwx.server import app
        resp = app.test_client().get(
            f"/api/chat/messages?account={account}&chat={chat}&q={'x' * 201}")
        self.assertEqual(resp.status_code, 400)

    def test_unfiltered_response_keeps_legacy_shape(self):
        acc, account, chat = self._seed()
        r = self._get(account, chat, "&limit=3")
        self.assertNotIn("filtered", r)
        self.assertNotIn("total", r)
        self.assertEqual(len(r["messages"]), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
