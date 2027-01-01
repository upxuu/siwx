"""导出层面已知问题修复回归测试（全部使用合成占位数据）。"""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from siwx.chat_parse import (  # noqa: E402
    _fmt, _fmt_sysmsg, _parse_appmsg, _parse_finder_feed,
    parse_call_meta, parse_card_meta, parse_wcpayinfo, resolve_sender,
)
from siwx.export_stream import (  # noqa: E402
    IncrementalJSONWriter, IncrementalMDWriter, IncrementalTXTWriter,
    _enrich_row, clean_text_for_plain,
)
from siwx import exporter, voice  # noqa: E402

L_TRANSFER = 8589934592049
L_REDPACKET = 8594229559345


class TestWcpayParsing(unittest.TestCase):
    def test_transfer_receipt_and_refund(self):
        xml_recv = (
            "<msg><appmsg><title><![CDATA[微信转账]]></title>"
            "<wcpayinfo><paysubtype>3</paysubtype>"
            "<feedesc><![CDATA[￥300.00]]></feedesc>"
            "<pay_memo><![CDATA[合成说明&#x20;测试]]></pay_memo>"
            "<transferid><![CDATA[tx_example_01]]></transferid>"
            "</wcpayinfo></appmsg></msg>"
        )
        tr, rp = parse_wcpayinfo(L_TRANSFER, xml_recv)
        self.assertIsNone(rp)
        self.assertEqual(tr["amount"], 300.0)
        self.assertEqual(tr["paySubType"], 3)
        self.assertEqual(tr["statusLabel"], "已收款回执")
        self.assertIn("实际付款方为对方", tr["directionNote"])
        self.assertEqual(tr["transferId"], "tx_example_01")
        self.assertEqual(tr["memo"], "合成说明 测试")
        fmt = _fmt(L_TRANSFER, xml_recv)
        self.assertIn("已收款回执", fmt)
        self.assertIn("￥300.00", fmt)
        self.assertIn("合成说明 测试", fmt)

        xml_refund = (
            "<msg><appmsg><title>微信转账</title>"
            "<wcpayinfo><paysubtype>4</paysubtype>"
            "<feedesc>￥4400.00</feedesc>"
            "<transferid>tx_example_02</transferid>"
            "</wcpayinfo></appmsg></msg>"
        )
        tr2, _ = parse_wcpayinfo(L_TRANSFER, xml_refund)
        self.assertEqual(tr2["statusLabel"], "已退还")
        self.assertIn("退还", _fmt(L_TRANSFER, xml_refund))

    def test_redpacket_with_amount(self):
        xml = (
            "<msg><appmsg><title>微信红包</title>"
            "<wcpayinfo><feedesc>￥8.88</feedesc>"
            "<sendertitle><![CDATA[恭喜发财]]></sendertitle>"
            "<paymsgid>rp_01</paymsgid></wcpayinfo></appmsg></msg>"
        )
        tr, rp = parse_wcpayinfo(L_REDPACKET, xml)
        self.assertIsNone(tr)
        self.assertEqual(rp["amount"], 8.88)
        self.assertEqual(rp["senderTitle"], "恭喜发财")
        fmt = _fmt(L_REDPACKET, xml)
        self.assertIn("￥8.88", fmt)
        self.assertIn("恭喜发财", fmt)


class TestAttributionAndSpecialTypes(unittest.TestCase):
    def test_group_unknown_sender_not_chatroom_id(self):
        row = (
            1, 100, 43, 1700000000, 0, 1, "<msg/>", None,
            {1: "123456@chatroom"},
        )
        msg = _enrich_row(
            row, {"123456@chatroom": "示例群"}, "wxid_example_me",
            frozenset({"wxid_example_me"}), True, "123456@chatroom",
            "wxid_example_me",
        )
        self.assertEqual(msg["senderUsername"], "")
        self.assertEqual(msg["senderDisplayName"], "")
        self.assertEqual(msg["rawLocalType"], 43)

    def test_sysmsg_revoke_replacemsg_and_private_chat_no_peer_attribution(self):
        xml = '<sysmsg type="revokemsg"><revokemsg><replacemsg><![CDATA["示例用户" 撤回了一条消息]]></replacemsg></revokemsg></sysmsg>'
        self.assertEqual(_fmt_sysmsg(xml), '"示例用户" 撤回了一条消息')
        _t, sw, is_me = resolve_sender(
            xml, 0, {}, 0, {"wxid_example_friend": "示例好友"},
            "wxid_example_me", frozenset({"wxid_example_me"}),
            False, "wxid_example_friend", is_sys=True,
        )
        self.assertEqual(sw, "")
        self.assertFalse(is_me)

    def test_call_card_voice_finder_and_entities(self):
        call_xml = "<voipmsg><calltype>2</calltype><duration>83</duration></voipmsg>"
        self.assertEqual(parse_call_meta(call_xml)["kind"], "视频通话")
        self.assertEqual(_fmt(50, call_xml), "[视频通话] 通话时长 1分23秒")

        card_xml = '<msg nickname="示例&#x20;名片" alias="alias_abc12345" province="广东" city="深圳" sign="签名"/>'
        cm = parse_card_meta(card_xml)
        self.assertEqual(cm["alias"], "alias_abc12345")
        self.assertEqual(cm["nickname"], "示例 名片")

        voice_xml = '<msg><voicemsg voicelength="3200" voicetrans="你好&#x20;世界"/></msg>'
        self.assertEqual(voice.parse_voice_meta(voice_xml)["transcript"], "你好 世界")
        self.assertEqual(_fmt(34, voice_xml), "[语音] 你好 世界")

        finder_xml = "<finderFeed><nickname>合成作者</nickname><desc>null</desc></finderFeed>"
        self.assertEqual(_parse_finder_feed(finder_xml)["desc"], "")
        self.assertEqual(_fmt(49, finder_xml), "[视频号] 合成作者")

        app_xml = "<appmsg><title>A&#x20;B&amp;C</title><des>D&#x20;E</des><url>https://example.com/?a=1&amp;b=2</url></appmsg>"
        self.assertEqual(_fmt(49, app_xml), "[链接] A B&C")
        self.assertEqual(_parse_appmsg(app_xml), ("A B&C", "https://example.com/?a=1&b=2", "D E"))

        self.assertEqual(_fmt(11000, ""), "[信令消息]")


class TestPlainEncodingAndJsonNewlines(unittest.TestCase):
    def test_clean_text_strips_nul_and_normalizes_breaks(self):
        raw = "a\x00b\r\nc\rd\u2028e\u2029f\x0bg\x0ch\x85i"
        cleaned = clean_text_for_plain(raw)
        self.assertNotIn("\x00", cleaned)
        self.assertEqual(cleaned.split("\n"), ["ab", "c", "d", "e", "f", "g", "h", "i"])

    def test_writers_lf_system_line_and_multiline_json(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            session = {
                "displayName": "示例会话", "type": "私聊", "isGroup": False,
                "wxid": "wxid_example_friend", "messageCount": 2,
                "lastSelfTimestamp": 1700000000, "lastPeerTimestamp": 1700000010,
            }
            m1 = {
                "localId": 1, "createTime": 1700000000, "localType": 1,
                "rawLocalType": 1, "typeName": "文本消息", "isSend": 1,
                "senderUsername": "wxid_example_me", "senderDisplayName": "我",
                "content": "hello\x00\u2028world",
            }
            m2 = {
                "localId": 2, "createTime": 1700000010, "localType": 10002,
                "rawLocalType": 10002, "typeName": "系统消息", "isSend": 0,
                "senderUsername": "", "senderDisplayName": "系统",
                "content": '"示例好友" 撤回了一条消息',
            }
            members = [{"username": "wxid_example_me", "displayName": "我"}]
            md = d / "a.md"
            w = IncrementalMDWriter(md, session, exported_at="2026-10-11T14:00:00",
                                    converted_at="2026-10-31T10:00:00", members=members)
            w.write_msg(m1)
            w.write_msg(m2)
            w.close()
            raw_md = md.read_bytes()
            self.assertNotIn(b"\x00", raw_md)
            self.assertNotIn(b"\r", raw_md)
            md_text = raw_md.decode("utf-8")
            self.assertIn("导出时间：2026-10-11 14:00:00", md_text)
            self.assertIn("转换时间：2026-10-31 10:00:00", md_text)
            self.assertIn("wxid_example_me", md_text)
            self.assertIn("> [系统]", md_text)

            txt = d / "a.txt"
            wt = IncrementalTXTWriter(txt, session, exported_at="2026-10-11T14:00:00")
            wt.write_msg(m1)
            wt.write_msg(m2)
            wt.close()
            self.assertNotIn(b"\x00", txt.read_bytes())
            self.assertIn("[系统]", txt.read_text(encoding="utf-8"))

            js = d / "a.json"
            wj = IncrementalJSONWriter(js, session, exported_at="2026-10-11T14:00:00")
            wj.write_msg(m1)
            wj.write_msg(m2)
            wj.close()
            js_text = js.read_text(encoding="utf-8")
            self.assertGreaterEqual(len(js_text.splitlines()), 3)
            parsed = json.loads(js_text)
            self.assertEqual(parsed["exportInfo"]["exportedAt"], "2026-10-11T14:00:00")
            self.assertEqual(len(parsed["messages"]), 2)


class TestFileDisambiguation(unittest.TestCase):
    def test_duplicate_filename_picked_by_size_and_month(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "wxid_example_01"
            p_small = root / "msg" / "file" / "2026-06" / "英语.pdf"
            p_big = root / "msg" / "file" / "2026-09" / "英语.pdf"
            p_small.parent.mkdir(parents=True)
            p_big.parent.mkdir(parents=True)
            small_bytes = b"S" * 100
            big_bytes = b"B" * 500
            p_small.write_bytes(small_bytes)
            p_big.write_bytes(big_bytes)
            dest = Path(td) / "out_media"
            media_map = {}
            refs = [
                ("英语.pdf", 1, 1782604800, len(small_bytes)),
                ("英语.pdf", 2, 1789132800, len(big_bytes)),
            ]
            with patch("siwx.exporter.media._wechat_data_roots", return_value=[root]), \
                 patch("siwx.exporter._account_msg_root", return_value=root):
                stats = exporter._export_file_media("wxid_example_01", refs, media_map, dest)
            self.assertEqual(stats["ok"], 2)
            f1 = dest / Path(media_map[exporter._file_key(1, 1782604800)]).name
            f2 = dest / Path(media_map[exporter._file_key(2, 1789132800)]).name
            self.assertEqual(f1.read_bytes(), small_bytes)
            self.assertEqual(f2.read_bytes(), big_bytes)

    def test_extract_file_ref_includes_size(self):
        xml = '<appmsg type="6"><title>英语&#x20;资料.pdf</title><totallen>216823</totallen></appmsg>'
        title, size = exporter._extract_file_ref(49, xml)
        self.assertEqual(title, "英语 资料.pdf")
        self.assertEqual(size, 216823)


if __name__ == "__main__":
    unittest.main()
