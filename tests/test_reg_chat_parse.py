"""回归测试（消息解析）：CDATA、引用消息、合并转发 recordinfo、视频号卡片、原始消息回查与兜底匹配。"""
import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tests._reg_helpers import _msg_table, make_account, TempRootCase
from siwx import chat_parse, chat_store


_QUOTE_49_XML = (
    '<appmsg type="57"><title><![CDATA[这是回复文本]]></title><type>57</type>'
    '<refermsg><displayname><![CDATA[张三]]></displayname>'
    '<content><![CDATA[被引用的原话]]></content>'
    '<createtime>1700000000</createtime></refermsg></appmsg>')


_LINK_49_XML = ('<appmsg type="5"><title>文章标题</title>'
                '<url>https://example.com/a</url><des>摘要</des></appmsg>')


class TestCdata(unittest.TestCase):

    def test_cdata_content_is_preserved(self):
        """修复前 CDATA 会被替换成一个 0x01 控制字符。"""
        got = chat_parse._xml_text("<![CDATA[标题内容]]>")
        self.assertEqual(got, "标题内容")
        self.assertNotIn("\x01", got or "")

    def test_appmsg_title_from_cdata(self):
        xml = ('<appmsg><title><![CDATA[一个链接标题]]></title>'
               '<url><![CDATA[https://example.com/x]]></url></appmsg>')
        title, url, _des = chat_parse._parse_appmsg(xml)
        self.assertEqual(title, "一个链接标题")
        self.assertEqual(url, "https://example.com/x")


class TestQuoteInType49(TempRootCase):
    """微信 5.0 库里引用消息外层 local_type=49、引用信息在内层 <refermsg>；
    原实现只在外层 57 时解析 → quote 恒为 null（实测 0/31437 条）。修复后
    49 + refermsg 必须走引用分支：quote 有值、link 为空、content 为纯回复
    文本；真链接消息（49 无 refermsg）不受影响。"""

    def _make(self):
        # 每个用例独立的子目录，避免 make_shard 重复建表冲突
        acc, account, chat = make_account(self.tmp / self._testMethodName,
                                          n_texts=0)
        db = acc / "message" / "message_0.db"
        t = _msg_table(chat)
        conn = sqlite3.connect(db)
        conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                     (1, 1001, 49, 1_700_000_100, 0, None,
                      _QUOTE_49_XML.encode("utf-8"), None))
        conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                     (2, 1002, 49, 1_700_000_200, 0, None,
                      _LINK_49_XML.encode("utf-8"), None))
        conn.commit()
        conn.close()
        chat_store._SHARD_INDEX.clear()
        return acc, account, chat

    def test_type49_with_refermsg_yields_quote(self):
        from siwx.export_stream import message_stream
        acc, account, chat = self._make()
        msgs = list(message_stream(acc, chat, account=account))
        q = next(m for m in msgs if m["localId"] == 1)
        self.assertIsNotNone(q["quote"])
        self.assertEqual(q["quote"]["displayname"], "张三")
        self.assertEqual(q["quote"]["content"], "被引用的原话")
        self.assertEqual(q["quote"]["ts"], 1700000000)
        self.assertIsNone(q["link"])
        self.assertEqual(q["content"], "这是回复文本")

    def test_type49_link_still_works(self):
        from siwx.export_stream import message_stream
        acc, account, chat = self._make()
        msgs = list(message_stream(acc, chat, account=account))
        lk = next(m for m in msgs if m["localId"] == 2)
        self.assertIsNone(lk["quote"])
        self.assertIsNotNone(lk["link"])
        self.assertEqual(lk["link"]["title"], "文章标题")
        self.assertEqual(lk["content"], "[链接] 文章标题")

    def test_build_messages_quote_for_web(self):
        acc, account, chat = self._make()
        data = chat_parse.build_messages(acc, chat, account=account)
        q = next(m for m in data if m["localId"] == 1)
        self.assertIsNotNone(q["quote"])
        self.assertEqual(q["quote"]["displayname"], "张三")
        self.assertEqual(q["kind"], "quote")

    def test_html_renderer_shows_quote_not_undefined(self):
        from siwx.html_template import build_chat_data, render_html
        from siwx.export_stream import message_stream
        acc, account, chat = self._make()
        msgs = list(message_stream(acc, chat, account=account))
        session = {"wxid": chat, "displayName": "测试", "isGroup": False,
                   "firstTimestamp": 1, "lastTimestamp": 2, "ownerId": "o",
                   "messageCount": len(msgs)}
        html = render_html(build_chat_data(session, msgs, {}))
        self.assertIn('class="msg-quote"', html)
        self.assertIn("张三", html)
        self.assertIn("这是回复文本", html)
        blob = html.split("window.CHAT_DATA = ", 1)[1]
        self.assertNotIn("undefined", blob.split(";</script>")[0])


class TestFmtCdataStrip(unittest.TestCase):
    """type 49 截取 <title> 时不剥 CDATA → content 出现 <![CDATA[...]]> 原文
    （实测某会话 835 条链接消息中 45 条含 CDATA）；引用消息（外层 49）的
    content 也不应带 "[链接]" 前缀。"""

    def test_link_title_cdata_stripped(self):
        from siwx.chat_parse import _fmt
        self.assertEqual(
            _fmt(49, "<appmsg><title><![CDATA[标题A]]></title></appmsg>"),
            "[链接] 标题A")

    def test_quote_title_cdata_stripped(self):
        from siwx.chat_parse import _fmt
        self.assertEqual(
            _fmt(57, "<msg><title><![CDATA[回复B]]></title></msg>"), "回复B")

    def test_refermsg_49_content_is_plain_title(self):
        from siwx.chat_parse import _fmt
        self.assertEqual(_fmt(49, _QUOTE_49_XML), "这是回复文本")


class TestParseReferHardening(unittest.TestCase):
    """_parse_refer 健壮性：D1 容忍属性、D7 空 content 不崩溃、
    D8 实体转义还原、D2/D3 精确类型开关。"""

    def test_d7_empty_content_no_crash(self):
        """refermsg 无 <content> / content 为空：此前对 None 做 re.search
        抛 TypeError（真实库 182 条，整会话导出失败 / 聊天页 500）。"""
        from siwx.chat_parse import _parse_refer, parse_quote_or_link
        xml = ('<appmsg><title>回复</title><refermsg>'
               '<displayname>张三</displayname><createtime>1</createtime>'
               '</refermsg></appmsg>')
        q = _parse_refer(xml)
        self.assertIsNotNone(q)
        self.assertEqual(q["content"], "")
        # 空 content 且全空 text 也不崩溃
        self.assertIsNone(_parse_refer(""))
        self.assertIsNone(parse_quote_or_link(49, "<other/>")[0])

    def test_d1_refermsg_with_attributes(self):
        """<refermsg type="3"> 带属性形态：引用关系不再静默丢失。"""
        from siwx.chat_parse import has_refermsg, _parse_refer
        xml = ('<appmsg><title>回复</title>'
               '<refermsg type="3" svrid="123">'
               '<displayname>张三</displayname>'
               '<content>&lt;msg&gt;&lt;img aeskey="k"/&gt;&lt;/msg&gt;</content>'
               '<createtime>1700000000</createtime></refermsg></appmsg>')
        self.assertTrue(has_refermsg(xml))
        q = _parse_refer(xml)
        self.assertIsNotNone(q)
        self.assertEqual(q["displayname"], "张三")
        self.assertEqual(q["content"], "[图片]")   # type=3 精确开关
        self.assertEqual(q["ts"], 1700000000)

    def test_d8_entity_escaped_nested_xml(self):
        """嵌套 XML 以 HTML 实体存储：quote.content 不再是 &lt;title&gt; 字面量
        （真实库 7358 条 / 23% 的"引用乱码"根因）。"""
        from siwx.chat_parse import _parse_refer
        inner = ('&lt;msg&gt;&lt;appmsg&gt;&lt;title&gt;被引用的链接标题'
                 '&lt;/title&gt;&lt;/appmsg&gt;&lt;/msg&gt;')
        xml = ('<appmsg><title>回复</title><refermsg>'
               '<displayname>张三</displayname>'
               f'<content>{inner}</content>'
               '<createtime>1</createtime></refermsg></appmsg>')
        q = _parse_refer(xml)
        self.assertEqual(q["content"], "被引用的链接标题")

    def test_d3_video_refer_label(self):
        """引用视频：不再把嵌套 XML 原文直出，按 type=43 给 [视频]。"""
        from siwx.chat_parse import _parse_refer
        xml = ('<refermsg><displayname>李四</displayname>'
               '<content>&lt;msg&gt;&lt;videomsg aeskey="v"/&gt;&lt;/msg&gt;</content>'
               '<type>43</type></refermsg>')
        q = _parse_refer(xml)
        self.assertEqual(q["content"], "[视频]")

    def test_d2_no_loose_regex_misjudge(self):
        """datatype="3" 等子串不再误判为图片：refermsg type 全等才给 [图片]。"""
        from siwx.chat_parse import _parse_refer
        inner = ('&lt;recordinfo&gt;&lt;dataitem datatype="3"&gt;x'
                 '&lt;/dataitem&gt;&lt;/recordinfo&gt;')
        xml = ('<refermsg><displayname>群</displayname>'
               f'<content>{inner}</content>'
               '<type>19</type></refermsg>')
        q = _parse_refer(xml)
        self.assertEqual(q["content"], "[聊天记录]")


class TestRecordinfoParsing(unittest.TestCase):
    """appmsg type=19 合并转发：逐条 dataitem 热解析，不再整包丢弃
    （真实库 2252 条 / 1206 条 datadesc 丢弃）。"""

    XML = ('<appmsg type="19"><title>张三和李四的聊天记录</title><recordinfo>'
           '<dataitem datatype="1" dataid="1"><sourcename>张三</sourcename>'
           '<sourcetime>1700000001</sourcetime>'
           '<datadesc><![CDATA[你好]]></datadesc></dataitem>'
           '<dataitem datatype="2" dataid="2"><sourcename>李四</sourcename>'
           '<sourcetime>1700000002</sourcetime>'
           '<datadesc><![CDATA[[图片]]></datadesc></dataitem>'
           '<dataitem datatype="1" dataid="3"><sourcename>张三</sourcename>'
           '<sourcetime>1700000001</sourcetime>'
           '<datadesc><![CDATA[你好]]></datadesc></dataitem>'
           '</recordinfo></appmsg>')

    def test_parse_recordinfo_items(self):
        from siwx.chat_parse import _parse_recordinfo
        rec = _parse_recordinfo(self.XML)
        self.assertEqual(rec["title"], "张三和李四的聊天记录")
        # 非相邻的合法重复（同图连发两次）不再被全局去重折叠（微信原样显示）
        self.assertEqual(rec["count"], 3)
        self.assertEqual(rec["items"][0]["sender"], "张三")
        self.assertEqual(rec["items"][0]["text"], "你好")
        self.assertEqual(rec["items"][0]["time"], "")   # epoch sourcetime → 走 ts
        self.assertEqual(rec["items"][0]["ts"], 1700000001)

    def test_parse_recordinfo_adjacent_dedup(self):
        """仅紧邻的完全重复折叠（防解析瑕疵双计）。"""
        from siwx.chat_parse import _parse_recordinfo
        xml = ('<appmsg type="19"><title>t</title><recordinfo>'
               '<dataitem datatype="1"><sourcename>a</sourcename>'
               '<sourcetime>1</sourcetime><datadesc><![CDATA[x]]></datadesc></dataitem>'
               '<dataitem datatype="1"><sourcename>a</sourcename>'
               '<sourcetime>1</sourcetime><datadesc><![CDATA[x]]></datadesc></dataitem>'
               '</recordinfo></appmsg>')
        self.assertEqual(_parse_recordinfo(xml)["count"], 1)

    def test_parse_recordinfo_sourcetime_string(self):
        """sourcetime 为 "YYYY-MM-DD HH:MM" 字符串（服务器端形态）不再丢时间。"""
        from siwx.chat_parse import _parse_recordinfo
        xml = ('<appmsg type="19"><title>t</title><recordinfo>'
               '<dataitem datatype="8" dataid="x"><sourcename>张三</sourcename>'
               '<sourcetime>2025-12-20 19:47</sourcetime>'
               '<datatitle>资料.pdf</datatitle></dataitem>'
               '</recordinfo></appmsg>')
        it = _parse_recordinfo(xml)["items"][0]
        self.assertEqual(it["ts"], 0)
        self.assertEqual(it["time"], "2025-12-20 19:47")
        self.assertEqual(it["text"], "资料.pdf")

    def test_parse_recordinfo_server_side_des(self):
        """服务器端合并记录（<type>19</type> 无 dataitem）→ des 逐行拆子消息。"""
        from siwx.chat_parse import _parse_recordinfo, _is_recordinfo, parse_quote_or_link
        xml = ('<?xml version="1.0"?>\n<msg>\n<appmsg appid="" sdkver="0">\n'
               '\t<title>张三和李四的聊天记录</title>\n'
               '\t<des>张三: 你好呀\n李四: [图片]\n没有冒号的行</des>\n'
               '\t<type>19</type>\n</appmsg></msg>')
        self.assertTrue(_is_recordinfo(xml))
        quote, link, record, _ch = parse_quote_or_link(49, xml)
        self.assertIsNone(link)
        self.assertIsNotNone(record)
        self.assertEqual(record["title"], "张三和李四的聊天记录")
        self.assertEqual([(i["sender"], i["text"]) for i in record["items"]],
                         [("张三", "你好呀"), ("李四", "[图片]"), ("", "没有冒号的行")])

    def test_fmt_49_recordinfo_summary(self):
        from siwx.chat_parse import _fmt
        out = _fmt(49, self.XML)
        self.assertTrue(out.startswith("[聊天记录] 张三和李四的聊天记录"))
        self.assertIn("张三: 你好", out)
        self.assertIn("3 条", out)

    def test_fmt_49_file_label(self):
        """带 fileext/totallen 的 49 是文件消息，content 前缀不再误标 [链接]。"""
        from siwx.chat_parse import _fmt
        xml = ('<appmsg appid="" sdkver="0"><title>新建文档.docx</title>'
               '<totallen>14260</totallen><fileext>docx</fileext></appmsg>')
        out = _fmt(49, xml)
        self.assertTrue(out.startswith("[文件]"), out)

    def test_fmt_49_transfer_composite_label(self):
        """packed_info 复合 localType（转账 8589934592049）不再标成 [链接]。"""
        from siwx.chat_parse import _fmt
        out = _fmt(8589934592049,
                   '<appmsg><title><![CDATA[转账给张三]]></title></appmsg>')
        self.assertEqual(out, "[转账] 转账给张三")


class TestFinderFeedParsing(unittest.TestCase):
    """appmsg type=51 视频号卡片：findernamecard（转发名片）里带属性/自闭合
    形态的 <nickname … /> 曾被 `<nickname[^>]*>` 前缀误当开标签，捕获组一路
    吞到 <finderFeed> 深处真正的 </nickname>，整段 XML 进入展示字段——
    聊天页"视频号 · "后面显示裸 XML。开标签必须止于空白或 `>` 且非自闭合。"""

    # 合成结构：名片段的自闭合 nickname 在前，finderFeed 段的真昵称在后
    XML = ('<msg><appmsg type="51"><title>当前版本不支持展示该内容</title>'
           '<findernamecard>'
           '<nickname alias="1" />'
           '<avatar /><auth_job /><ecSource /><username />'
           '</findernamecard>'
           '<finderFeed>'
           '<mediaList><media><mediaType>4</mediaType></media></mediaList>'
           '<nickname>合成频道名</nickname>'
           '<desc><![CDATA[合成视频描述]]></desc>'
           '<duration>75</duration>'
           '<objectNonceId>nonce_synthetic</objectNonceId>'
           '</finderFeed>'
           '</appmsg></msg>')

    def test_nickname_not_polluted_by_self_closing_namecard_tag(self):
        from siwx.chat_parse import _parse_finder_feed
        meta = _parse_finder_feed(self.XML)
        self.assertIsNotNone(meta)
        self.assertEqual(meta["nickname"], "合成频道名")
        self.assertNotIn("<", meta["nickname"])
        self.assertEqual(meta["desc"], "合成视频描述")
        self.assertEqual(meta["duration"], 75)
        self.assertEqual(meta["nonce"], "nonce_synthetic")

    def test_nickname_with_attributes_still_parses(self):
        """带属性的常规开标签（<nickname flag="2">名</nickname>）不受影响。"""
        from siwx.chat_parse import _parse_finder_feed
        xml = ('<finderFeed><nickname flag="2">属性形态频道</nickname>'
               '<desc>d</desc></finderFeed>')
        self.assertEqual(_parse_finder_feed(xml)["nickname"], "属性形态频道")

    def test_self_closing_alone_yields_empty_not_xml(self):
        """只有自闭合 nickname、无真 </nickname> 时取不到就是空串，不吐 XML。"""
        from siwx.chat_parse import _parse_finder_feed
        xml = '<finderFeed><nickname alias="1" /><avatar /><desc>d</desc></finderFeed>'
        meta = _parse_finder_feed(xml)
        self.assertEqual(meta["nickname"], "")

    def test_parse_quote_or_link_channels_kind(self):
        from siwx.chat_parse import parse_quote_or_link, message_kind
        quote, link, record, channels = parse_quote_or_link(49, self.XML)
        self.assertIsNone(quote)
        self.assertIsNone(link)
        self.assertIsNone(record)
        self.assertEqual(channels["nickname"], "合成频道名")
        self.assertEqual(message_kind(49, quote, link, channels), "channels")
        # content 文案取 finderFeed 的描述首行，而不是被污染的昵称
        from siwx.chat_parse import _fmt
        self.assertEqual(_fmt(49, self.XML), "[视频号] 合成视频描述")


class TestRecordinfoRefsAndMedia(unittest.TestCase):
    """issue #31：合并转发子项的媒体引用、嵌套记录与原始消息回查。

    此前子项只有文本占位（图片永远显示 "[图片]"），且 datatype=17 的嵌套
    记录被当成普通文件丢弃。现在解析器保留 kind/title/srcMsgId 等字段，
    并可用原始消息补全 md5——图片因此能走正常媒体链路导出。
    """

    XML = ('<appmsg type="19"><title>聊天记录</title><recordinfo>'
           '<dataitem datatype="2" dataid="1"><sourcename>张三</sourcename>'
           '<sourcetime>1700000001</sourcetime>'
           '<datadesc><![CDATA[[图片]]></datadesc>'
           '<fromnewmsgid>900001</fromnewmsgid>'
           '<srcMsgLocalid>42</srcMsgLocalid>'
           '<srcMsgCreateTime>1700000001</srcMsgCreateTime>'
           '</dataitem>'
           '<dataitem datatype="17" dataid="2"><sourcename>李四</sourcename>'
           '<sourcetime>1700000002</sourcetime>'
           '<recordinfo><title>嵌套记录</title><datalist count="1">'
           '<dataitem datatype="1"><sourcename>王五</sourcename>'
           '<sourcetime>1700000003</sourcetime>'
           '<datadesc><![CDATA[嵌套文本]]></datadesc></dataitem>'
           '</datalist></recordinfo></dataitem>'
           '</recordinfo></appmsg>')

    def test_kind_and_source_refs(self):
        from siwx.chat_parse import _parse_recordinfo
        rec = _parse_recordinfo(self.XML)
        img = rec["items"][0]
        self.assertEqual(img["kind"], "image")
        self.assertEqual(img["datatype"], "2")
        self.assertEqual(img["srcMsgId"], 900001)
        self.assertEqual(img["srcLocalId"], 42)
        self.assertEqual(img["srcCreateTime"], 1700000001)

    def test_nested_record_recurses(self):
        from siwx.chat_parse import _parse_recordinfo
        nested = _parse_recordinfo(self.XML)["items"][1]
        self.assertEqual(nested["kind"], "record")
        self.assertIn("record", nested)
        self.assertEqual(nested["record"]["title"], "嵌套记录")
        self.assertEqual(nested["record"]["items"][0]["text"], "嵌套文本")

    def test_resolve_many_fills_media(self):
        from siwx.chat_parse import _parse_recordinfo
        calls = []

        def resolve(ids):
            calls.append(list(ids))
            return {900001: {"md5": "a" * 32, "bubbleMd5": "", "text": "",
                             "type": 3, "localId": 42, "ts": 1700000001}}

        img = _parse_recordinfo(self.XML, resolve)["items"][0]
        self.assertTrue(img.get("resolved"))
        self.assertEqual(img["md5"], "a" * 32)
        self.assertEqual(calls, [[900001]])  # 一次批量查询，不逐条开库

    def test_kind_record_for_filter(self):
        """合并转发单列 record 类，不再混进链接/文件（issue #31）。"""
        from siwx.chat_parse import message_kind
        self.assertEqual(message_kind(49, None, None, None, {"items": []}), "record")
        self.assertEqual(message_kind(49, None, {"url": "https://x"}, None, None), "link")


class TestRecordResolver(unittest.TestCase):
    """make_record_resolver：按 fromnewmsgid 回查原始消息（issue #31）。"""

    def _make_acc(self, td, chat, other_chat=None):
        """临时账号目录：session.db 提供 md5(chat) 反查，message_0.db 放消息。"""
        import hashlib
        import sqlite3
        from pathlib import Path
        acc = Path(td) / "acc"
        (acc / "message").mkdir(parents=True)
        (acc / "session").mkdir(parents=True)
        sdb = acc / "session" / "session.db"
        con = sqlite3.connect(sdb)
        con.execute("CREATE TABLE SessionTable (username TEXT)")
        for u in filter(None, (chat, other_chat)):
            con.execute("INSERT INTO SessionTable VALUES (?)", (u,))
        con.commit()
        con.close()

        db = acc / "message" / "message_0.db"
        con = sqlite3.connect(db)
        for u in filter(None, (chat, other_chat)):
            table = "Msg_" + hashlib.md5(u.encode()).hexdigest()
            con.execute(
                f'CREATE TABLE "{table}" (local_id INTEGER, server_id INTEGER, '
                f'local_type INTEGER, create_time INTEGER, origin_source INTEGER, '
                f'real_sender_id INTEGER, message_content TEXT, packed_info_data BLOB)')
        con.commit()
        con.close()
        return acc

    @staticmethod
    def _insert(acc, chat, sid, lid, ts, md5):
        import hashlib
        import sqlite3
        table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
        con = sqlite3.connect(acc / "message" / "message_0.db")
        con.execute(f'INSERT INTO "{table}" VALUES (?, ?, 3, ?, 0, 0, ?, NULL)',
                    (lid, sid, ts, f'<msg><img md5="{md5}" /></msg>'))
        con.commit()
        con.close()

    def test_resolves_original_message_md5(self):
        import tempfile
        from siwx import chat_parse

        chat = "wxid_peer"
        md5 = "b" * 32
        with tempfile.TemporaryDirectory() as td:
            acc = self._make_acc(td, chat)
            self._insert(acc, chat, 900001, 7, 1700000001, md5)
            resolve = chat_parse.make_record_resolver(acc, chat)
            got = resolve([900001, 123456])
            self.assertIn(900001, got)
            self.assertEqual(got[900001]["md5"], md5)
            self.assertEqual(got[900001]["localId"], 7)
            self.assertEqual(got[900001]["chat"], chat)
            self.assertNotIn(123456, got)  # 原始消息不存在时不编造
            # 二次调用命中缓存（不再查库）
            self.assertIn(900001, resolve([900001]))

    def test_resolves_cross_chat_original(self):
        """原始消息在别的会话（真实库 1000/1392）：必须跨会话解析并带上 srcChat。"""
        import tempfile
        from siwx import chat_parse

        chat, other = "wxid_peer", "wxid_other"
        md5 = "c" * 32
        with tempfile.TemporaryDirectory() as td:
            acc = self._make_acc(td, chat, other)
            self._insert(acc, other, 910001, 9, 1700000002, md5)
            got = chat_parse.make_record_resolver(acc, chat)([910001])
            self.assertIn(910001, got)
            self.assertEqual(got[910001]["md5"], md5)
            self.assertEqual(got[910001]["chat"], other)


class TestFallbackExactMatch(unittest.TestCase):
    """P2-1 回归：合法链接卡 "[链接] 标题"、合并转发 "[聊天记录] 标题（N 条…）"
    曾被 startswith 前缀判定误计为兜底文案；修复后只有恰等于兜底标签原文
    （解析真失败）或 "[类型N]" 才计数。"""

    def _observe(self, content, t=49):
        from siwx.exporter import _ExportStats
        st = _ExportStats()
        st.observe({"localType": t, "content": content, "localId": 1,
                    "createTime": 0, "rawContent": ""})
        return st.fallback_labels

    def test_prefixed_success_not_fallback(self):
        self.assertEqual(self._observe("[链接] 文章标题"), 0)
        self.assertEqual(self._observe("[聊天记录] 群聊的聊天记录（3 条：a: b）"), 0)
        self.assertEqual(self._observe("[转账] 请收款"), 0)

    def test_exact_label_is_fallback(self):
        self.assertEqual(self._observe("[链接]"), 1)
        self.assertEqual(self._observe("[引用]", t=57), 1)

    def test_unknown_type_pattern_is_fallback(self):
        self.assertEqual(self._observe("[类型4321]", t=4321), 1)


class TestSysmsgAndAppmsgFixes(unittest.TestCase):
    """PARSE-1~8 回归：sysmsgtemplate 逐块解析、系统通知去标签、直播卡片、null/HTML/实体清洗、公告与 type=66。"""

    def test_parse1_sysmsgtemplate_per_link_block_and_nested(self):
        from siwx.chat_parse import _fmt_sysmsg
        # 非 nickname 链接：plain/title/嵌套 switch/结构化 ecs_img/ecs_jump_info 不泄漏 $...$
        xml = (
            '<sysmsg type="sysmsgtemplate"><sysmsgtemplate>'
            '<content_template type="tmpl_type_profile">'
            '<template><![CDATA[你通过群发助手向 $names$ 发出了消息，备注 $remark$。'
            '$massend_msg_native_url$ $ecs_img$ $ecs_jump_info$ $missing_var$]]></template>'
            '<link_list>'
            '<link name="names" type="link_profile"><memberlist>'
            '<member><nickname><![CDATA[张三]]></nickname></member>'
            '<member><nickname><![CDATA[李四]]></nickname></member>'
            '</memberlist></link>'
            '<link name="remark" type="link_plain"><plain>老同学</plain></link>'
            '<link name="massend_msg_native_url" type="link_massend">'
            '<title></title><masssend_newxml_info><newmsgid>1</newmsgid></masssend_newxml_info></link>'
            '<link name="ecs_img" type="link_ecs_img"><url>https://example.com/i.png</url></link>'
            '<link name="ecs_jump_info" type="link_ecs_jump"><ecsjumpinfo><content>查看订单</content></ecsjumpinfo></link>'
            '</link_list></content_template></sysmsgtemplate></sysmsg>'
        )
        out = _fmt_sysmsg(xml)
        self.assertIn("张三、李四", out)
        self.assertIn("老同学", out)
        self.assertIn("查看订单", out)
        self.assertNotIn("$massend_msg_native_url$", out)
        self.assertNotIn("$remark$", out)
        self.assertNotIn("$ecs_img$", out)
        self.assertNotIn("$ecs_jump_info$", out)
        self.assertNotIn("$missing_var$", out)

    def test_parse1_nested_link_does_not_steal_sibling_text(self):
        from siwx.chat_parse import _fmt_sysmsg
        xml = (
            '<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template>'
            '<template><![CDATA[已切换 $switch$，原名 $originname$，其他 $others$]]></template>'
            '<link_list>'
            '<link name="switch" type="link_switch">'
            '<title>切换群管理</title>'
            '<window_template><link_list>'
            '<link name="inner" type="link_plain"><plain>内层干扰</plain></link>'
            '</link_list></window_template>'
            '</link>'
            '<link name="originname" type="link_plain"><plain>旧名A</plain></link>'
            '<link name="others" type="link_plain"><plain>等2人</plain></link>'
            '</link_list></content_template></sysmsgtemplate></sysmsg>'
        )
        out = _fmt_sysmsg(xml)
        self.assertIn("切换群管理", out)
        self.assertIn("旧名A", out)
        self.assertIn("等2人", out)
        self.assertNotIn("内层干扰", out)
        self.assertNotIn("$switch$", out)
        self.assertNotIn("$originname$", out)
        self.assertNotIn("$others$", out)

    def test_parse1_no_cdata_and_revoke_link(self):
        from siwx.chat_parse import _fmt_sysmsg
        xml = (
            '<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template>'
            '<template>你邀请 $username$ 加入了群聊 $revoke$</template>'
            '<link_list>'
            '<link name="username" type="link_profile"><nickname>王五</nickname></link>'
            '<link name="revoke" type="link_revoke"><title>撤销</title></link>'
            '</link_list></content_template></sysmsgtemplate></sysmsg>'
        )
        self.assertEqual(_fmt_sysmsg(xml), "你邀请 王五 加入了群聊 撤销")

    def test_parse2_sysmsg_types_html_and_literal_lt(self):
        from siwx.chat_parse import _fmt_sysmsg
        self.assertEqual(
            _fmt_sysmsg('<sysmsg type="mmchatroomtopmsg"><mmchatroomtopmsg><op>1</op></mmchatroomtopmsg></sysmsg>'),
            "[群置顶消息]",
        )
        self.assertEqual(
            _fmt_sysmsg('<sysmsg type="paymsg"><paymsg><content>收款成功</content></paymsg></sysmsg>'),
            "收款成功",
        )
        self.assertEqual(
            _fmt_sysmsg('<sysmsg type="delchatroommember"><delchatroommember><plain>移除了成员</plain></delchatroommember></sysmsg>'),
            "移除了成员",
        )
        html_note = '你已添加了张三，<a href="weixin://x">打个招呼</a><br/><img src="x"/>'
        self.assertEqual(_fmt_sysmsg(html_note), "你已添加了张三，打个招呼")
        wc_note = '点击<_wc_custom_link_ href="weixin://x">查看详情</_wc_custom_link_>'
        self.assertEqual(_fmt_sysmsg(wc_note), "点击查看详情")
        # 普通文本里含字面量 '<' 不应折叠为 [系统消息]
        self.assertEqual(_fmt_sysmsg("价格 < 100 元"), "价格 < 100 元")
        # 无可读正文的纯 XML 包装仍收敛为 [系统消息]
        self.assertEqual(_fmt_sysmsg('<sysmsg type="unknown"><x attr="1"/></sysmsg>'), "[系统消息]")

    def test_parse3_finder_live_and_product_share(self):
        from siwx.chat_parse import _fmt, parse_quote_or_link
        prod_xml = (
            '<msg><appmsg type="63"><title>当前版本不支持展示该内容</title>'
            '<finderLiveProductShare>'
            '<productTitle><![CDATA[测试商品A]]></productTitle>'
            '</finderLiveProductShare></appmsg></msg>'
        )
        self.assertEqual(_fmt(49, prod_xml), "[直播商品] 测试商品A")
        self.assertIsNone(parse_quote_or_link(49, prod_xml)[1])

        live_xml = (
            '<msg><appmsg type="63"><title>当前版本不支持展示该内容</title>'
            '<finderLive><nickname>主播A</nickname><desc>今晚直播\n第二行</desc></finderLive>'
            '</appmsg></msg>'
        )
        self.assertEqual(_fmt(49, live_xml), "[视频号直播] 今晚直播")
        self.assertIsNone(parse_quote_or_link(49, live_xml)[1])

        namecard_xml = (
            '<msg><appmsg type="50"><title>当前版本不支持展示该内容</title>'
            '<findernamecard><nickname>视频号名片A</nickname></findernamecard>'
            '</appmsg></msg>'
        )
        self.assertEqual(_fmt(49, namecard_xml), "[视频号名片] 视频号名片A")
        self.assertIsNone(parse_quote_or_link(49, namecard_xml)[1])

    def test_parse4_null_and_none_cleaned_in_appmsg(self):
        from siwx.chat_parse import _fmt, _parse_appmsg, parse_quote_or_link
        xml = '<appmsg type="5"><title>null</title><des>None</des><url>null</url></appmsg>'
        self.assertEqual(_parse_appmsg(xml), (None, None, None))
        self.assertEqual(_fmt(49, xml), "[链接]")
        self.assertIsNone(parse_quote_or_link(49, xml)[1])

    def test_parse5_group_announcement_and_hostname_fallback(self):
        from siwx.chat_parse import _fmt, parse_quote_or_link
        ann_xml = (
            '<msg><appmsg><type>87</type>'
            '<textannouncement><![CDATA[本周五开会]]></textannouncement>'
            '<url>https://example.com/notice</url></appmsg></msg>'
        )
        self.assertEqual(_fmt(49, ann_xml), "[群公告] 本周五开会")
        lk = parse_quote_or_link(49, ann_xml)[1]
        self.assertEqual(lk["title"], "本周五开会")

        host_xml = '<appmsg type="5"><url>https://docs.example.com/path</url></appmsg>'
        self.assertEqual(_fmt(49, host_xml), "[链接] docs.example.com")
        self.assertEqual(parse_quote_or_link(49, host_xml)[1]["title"], "docs.example.com")

    def test_parse6_and_parse7_html_tags_and_double_entities(self):
        from siwx.chat_parse import _fmt, _parse_appmsg, _parse_recordinfo
        xml = (
            '<appmsg type="5">'
            '<title>&amp;quot;测试&amp;amp;标题&amp;quot;</title>'
            '<des>&lt;a class="normal_text_link" href="https://example.com"&gt;查看&lt;/a&gt;&lt;br/&gt;说明</des>'
            '<url>https://example.com/a</url></appmsg>'
        )
        title, _url, des = _parse_appmsg(xml)
        self.assertEqual(title, '"测试&标题"')
        self.assertEqual(des, "查看\n说明")
        self.assertEqual(_fmt(49, xml), '[链接] "测试&标题"')

        rec_xml = (
            '<appmsg type="19"><title>聊天记录</title><recordinfo>'
            '<dataitem datatype="1"><sourcename>user_a</sourcename>'
            '<sourcetime>1700000001</sourcetime>'
            '<datadesc>&amp;lt;标签&amp;gt; &amp;amp; 内容</datadesc></dataitem>'
            '</recordinfo></appmsg>'
        )
        self.assertEqual(_parse_recordinfo(rec_xml)["items"][0]["text"], "<标签> & 内容")

    def test_parse8_type66_openim_card(self):
        from siwx.chat_parse import _fmt, TYPE_NAMES
        xml = '<msg username="user_a" nickname="企业联系人A" openimappid="3552365301" />'
        self.assertEqual(TYPE_NAMES[66], "企业名片")
        self.assertEqual(_fmt(66, xml), "[企业名片] 企业联系人A")
        self.assertEqual(_fmt(66, "<msg />"), "[企业名片]")


if __name__ == "__main__":
    unittest.main(verbosity=2)
