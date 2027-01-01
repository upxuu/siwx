"""回归测试（UI 与 HTML 渲染）：官方表情、位置地图、HTML 模板框架、渲染修复与 CSS 对比度。"""
import io
import json
import re
import sqlite3
import unittest
from pathlib import Path

from tests._reg_helpers import ROOT, _msg_table, make_shard, make_empty_shard, make_account, TempRootCase
from tests import fixtures as fx


LOCATION_RAW = ('<location poiname="腾讯滨海大厦" label="深圳市南山区科技园" '
                'x="22.540503" y="113.934428" scale="16"/>')


class TestWxFaces(unittest.TestCase):
    """wx_faces：官方表情名称表与素材一致性；文本扫描；按需 dataURI。"""

    def test_assets_complete(self):
        import base64 as _b64
        from siwx import wx_faces
        faces = wx_faces.load_faces()
        self.assertEqual(len(faces), len(wx_faces.NAMES))
        for name, b64 in faces.items():
            raw = _b64.b64decode(b64)
            self.assertTrue(raw.startswith(b"\x89PNG"), name)
        # 抽查核心名称在表里
        for n in ("[微笑]", "[破涕为笑]", "[旺柴]", "[吃瓜]", "[裂开]", "[666]"):
            self.assertIn(n, faces)

    def test_find_used(self):
        from siwx import wx_faces
        self.assertEqual(wx_faces.find_used("你好[微笑][破涕为笑]"),
                         {"[微笑]", "[破涕为笑]"})
        # 未知 [xxx] 不是表情
        self.assertEqual(wx_faces.find_used("[不存在的表情]"), set())
        # 引用块里的表情也被收集
        used = wx_faces.used_from_message(
            {"content": "[旺柴]", "quote": {"content": "[吃瓜]"}})
        self.assertEqual(used, {"[旺柴]", "[吃瓜]"})

    def test_datauris_filters_unknown(self):
        from siwx import wx_faces
        out = wx_faces.datauris(["[微笑]", "[不存在的]"])
        self.assertEqual(set(out), {"[微笑]"})
        self.assertTrue(out["[微笑]"].startswith("data:image/png;base64,"))


class TestHtmlFaceInjection(unittest.TestCase):
    """HTML 导出：[表情名] → 官方表情图（按需 base64 注入 window.WX_FACES）。"""

    def test_used_faces_embedded_only(self):
        from siwx.html_template import render_html
        data = self._chat_data("早[微笑]晚[破涕为笑]")
        html = render_html(data)
        self.assertIn("window.WX_FACES", html)
        # 只嵌入用到的 2 张
        self.assertEqual(html.count("data:image/png;base64,"), 2)
        # 渲染器把 [表情名] 替换为 wx-face 图片（静态契约）
        self.assertIn('class="wx-face"', html)
        self.assertNotIn('alt="[微笑]"', html)  # alt 由 JS 运行时生成

    def test_no_faces_no_injection(self):
        from siwx.html_template import render_html
        data = self._chat_data("普通文本消息")
        html = render_html(data)
        # 渲染器注释里含 WX_FACES 字样，这里断言的是注入语句本身
        self.assertNotIn("window.WX_FACES =", html)

    def test_stream_tail_injects_faces(self):
        import io
        from siwx.html_template import stream_html_tail
        from siwx import wx_faces
        buf = io.StringIO()
        stream_html_tail(buf, 3, "会话",
                         faces=wx_faces.datauris({"[微笑]"}))
        out = buf.getvalue()
        self.assertIn("window.WX_FACES =", out)
        self.assertIn("data:image/png;base64,", out)
        # faces 为空时不注入空对象
        buf2 = io.StringIO()
        stream_html_tail(buf2, 0, "会话")
        self.assertNotIn("window.WX_FACES =", buf2.getvalue())

    @staticmethod
    def _chat_data(content):
        from siwx.html_template import build_chat_data
        msgs = [{
            "createTime": 1, "senderUsername": "a", "senderDisplayName": "A",
            "localType": 1, "content": content, "rawContent": "", "isSend": 0,
        }]
        session = {"wxid": "room", "displayName": "会话", "isGroup": False,
                   "firstTimestamp": 1, "lastTimestamp": 1, "ownerId": "o",
                   "messageCount": 1}
        return build_chat_data(session, msgs, {})


class TestHtmlFacesEndToEnd(TempRootCase):
    """全链路：分片里带 [表情名] 的真实导出，WX_FACES 只含用到的表情。"""

    def test_export_embeds_used_faces(self):
        acc = self.tmp / "output" / fx.DEMO_SELF
        msg_dir = acc / "message"
        make_shard(msg_dir / "message_0.db", "wxid_demo_b",
                   ["带表情[微笑]", "再一个[旺柴]"])
        make_empty_shard(msg_dir / "media_0.db")
        make_empty_shard(msg_dir / "message_fts.db")
        self._make_contact_session(acc)
        from siwx.exporter import run_export
        res = run_export(acc, fx.DEMO_SELF, "wxid_demo_b", "测试会话", "html",
                         want_media=False, want_avatars=False,
                         export_root=self.tmp / "exports", pack="folder")
        html = Path(res["file"]).read_text(encoding="utf-8")
        self.assertIn("window.WX_FACES =", html)
        self.assertEqual(html.count("data:image/png;base64,"), 2)
        self.assertIn('"[微笑]"', html)
        self.assertIn('"[旺柴]"', html)
        # WX_FACES 对象本身合法 JSON
        blob = html.split("window.WX_FACES = ", 1)[1].split(";</script>", 1)[0]
        data = json.loads(blob)
        self.assertEqual(set(data), {"[微笑]", "[旺柴]"})

    @staticmethod
    def _make_contact_session(acc):
        (acc / "contact").mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(acc / "contact" / "contact.db")
        c.execute("CREATE TABLE contact (username TEXT, remark TEXT, "
                  "nick_name TEXT, alias TEXT)")
        c.execute("INSERT INTO contact VALUES (?,?,?,?)",
                  ("wxid_demo_b", "联系人B", "", ""))
        c.commit()
        c.close()
        (acc / "session").mkdir(parents=True, exist_ok=True)
        s = sqlite3.connect(acc / "session" / "session.db")
        s.execute("CREATE TABLE SessionTable (username TEXT, summary TEXT, "
                  "sort_timestamp INTEGER)")
        s.execute("INSERT INTO SessionTable VALUES (?,?,?)",
                  ("wxid_demo_b", "预览", 1_700_000_010))
        s.commit()
        s.close()


class TestWxMaps(unittest.TestCase):
    """wx_maps：瓦片键计算、位置消息解析、尽力下载与缓存/离线降级。"""

    def setUp(self):
        from siwx import wx_maps
        wx_maps.reset()

    def test_tile_key_known_values(self):
        from siwx import wx_maps
        self.assertEqual(wx_maps.tile_key(22.540503, 113.934428),
                         "15/26754/14277")
        self.assertEqual(wx_maps.tile_key(39.9042, 116.4074), "15/26979/12416")
        # 越界坐标收敛到合法瓦片范围
        k = wx_maps.tile_key(-85.2, 200.0)
        z, x, y = k.split("/")
        self.assertTrue(0 <= int(x) <= 32767 and 0 <= int(y) <= 32767)

    def test_used_from_message(self):
        from siwx import wx_maps
        self.assertEqual(wx_maps.used_from_message(
            {"localType": 48, "rawContent": LOCATION_RAW}),
            {"15/26754/14277"})
        # entry 形态（localType 缺省时回退 type 字段）
        self.assertEqual(wx_maps.used_from_message(
            {"type": 48, "rawContent": LOCATION_RAW}), {"15/26754/14277"})
        # 非 48 / 无坐标 / 坐标非法 → 空集
        self.assertEqual(wx_maps.used_from_message(
            {"localType": 1, "rawContent": LOCATION_RAW}), set())
        self.assertEqual(wx_maps.used_from_message(
            {"localType": 48, "rawContent": "<msg/>"}), set())
        self.assertEqual(wx_maps.used_from_message(
            {"localType": 48, "rawContent":
             '<location x="999" y="999"/>'}), set())

    def test_datauris_cache_and_offline(self):
        import base64 as _b64
        from siwx import wx_maps
        calls = []
        orig = wx_maps._fetch_tile
        wx_maps._fetch_tile = lambda key: (calls.append(key) or b"\x89PNGfake")
        try:
            out = wx_maps.datauris({"15/26754/14277", "15/26979/12416"})
            self.assertEqual(len(calls), 2)
            self.assertEqual(out["15/26754/14277"],
                             "data:image/png;base64," +
                             _b64.b64encode(b"\x89PNGfake").decode())
            # 命中缓存后重复调用不再下载
            wx_maps.datauris({"15/26754/14277"})
            self.assertEqual(len(calls), 2)
        finally:
            wx_maps._fetch_tile = orig

    def test_datauris_failure_sticky_offline(self):
        from siwx import wx_maps
        calls = []
        orig = wx_maps._fetch_tile
        def boom(key):
            calls.append(key)
            raise OSError("offline")
        wx_maps._fetch_tile = boom
        try:
            self.assertEqual(wx_maps.datauris({"15/26754/14277"}), {})
            # 首次失败后本进程内不再尝试（多会话导出不逐个付超时）
            self.assertEqual(wx_maps.datauris({"15/26979/12416"}), {})
            self.assertEqual(len(calls), 1)
        finally:
            wx_maps._fetch_tile = orig
        wx_maps.reset()
        wx_maps._fetch_tile = lambda key: b"\x89PNGfake"
        try:
            out = wx_maps.datauris({"15/26754/14277"})
            self.assertEqual(set(out), {"15/26754/14277"})
        finally:
            wx_maps._fetch_tile = orig


class TestHtmlMapInjection(unittest.TestCase):
    """HTML 注入契约：WX_MAPS 仅在有瓦片时注入；渲染器含缩略图分支。"""

    def test_stream_tail_injects_maps(self):
        import io
        from siwx.html_template import stream_html_tail
        buf = io.StringIO()
        stream_html_tail(buf, 1, "会话",
                         maps={"15/26754/14277": "data:image/png;base64,AA"})
        self.assertIn("window.WX_MAPS =", buf.getvalue())
        buf2 = io.StringIO()
        stream_html_tail(buf2, 0, "会话")
        self.assertNotIn("window.WX_MAPS =", buf2.getvalue())

    def test_render_html_injects_maps_for_location(self):
        from siwx.html_template import render_html
        from siwx import wx_maps
        wx_maps.reset()
        orig = wx_maps._fetch_tile
        wx_maps._fetch_tile = lambda key: b"\x89PNGfake"
        try:
            data = TestHtmlFaceInjection._chat_data("x")
            data["messages"][0]["type"] = 48
            data["messages"][0]["rawContent"] = LOCATION_RAW
            html = render_html(data)
            self.assertIn("window.WX_MAPS =", html)
            self.assertIn('"15/26754/14277"', html)
        finally:
            wx_maps._fetch_tile = orig
            wx_maps.reset()


class TestHtmlMapsEndToEnd(TempRootCase):
    """全链路：真实导出 → 位置消息命中的瓦片注入 WX_MAPS；离线回退文字卡。"""

    def _make_account_with_location(self):
        acc = self.tmp / "output" / fx.DEMO_SELF
        msg_dir = acc / "message"
        make_shard(msg_dir / "message_0.db", "wxid_demo_b",
                   ["到达附近了[微笑]"])
        conn = sqlite3.connect(msg_dir / "message_0.db")
        t = _msg_table("wxid_demo_b")
        conn.execute(f"INSERT INTO [{t}] VALUES (?,?,?,?,?,?,?,?)",
                     (2, 1001, 48, 1_700_000_001, 0, 1,
                      LOCATION_RAW.encode("utf-8"), None))
        conn.commit()
        conn.close()
        make_empty_shard(msg_dir / "media_0.db")
        make_empty_shard(msg_dir / "message_fts.db")
        TestHtmlFacesEndToEnd._make_contact_session(acc)
        return acc

    def _run_export(self, acc):
        from siwx.exporter import run_export
        return run_export(acc, fx.DEMO_SELF, "wxid_demo_b", "测试会话", "html",
                          want_media=False, want_avatars=False,
                          export_root=self.tmp / "exports", pack="folder")

    def setUp(self):
        super().setUp()
        from siwx import wx_maps
        wx_maps.reset()

    def test_export_embeds_location_tile(self):
        acc = self._make_account_with_location()
        from siwx import wx_maps
        orig = wx_maps._fetch_tile
        wx_maps._fetch_tile = lambda key: b"\x89PNGfake"
        try:
            res = self._run_export(acc)
        finally:
            wx_maps._fetch_tile = orig
        html = Path(res["file"]).read_text(encoding="utf-8")
        self.assertIn("window.WX_MAPS =", html)
        self.assertIn('"15/26754/14277"', html)
        # 渲染器分支与表情注入并存
        self.assertIn("window.WX_FACES =", html)
        self.assertIn('"[微笑]"', html)

    def test_export_offline_keeps_text_card(self):
        acc = self._make_account_with_location()
        from siwx import wx_maps
        orig = wx_maps._fetch_tile
        wx_maps._fetch_tile = lambda key: (_ for _ in ()).throw(OSError("x"))
        try:
            res = self._run_export(acc)
        finally:
            wx_maps._fetch_tile = orig
        html = Path(res["file"]).read_text(encoding="utf-8")
        self.assertNotIn("window.WX_MAPS =", html)
        # 坐标与跳转链接仍随 rawContent 在，渲染器回退文字卡 + marker 链接
        self.assertIn("22.540503", html)
        self.assertIn("apis.map.qq.com/uri/v1/marker", html)


class TestHtmlTemplateFramework(TempRootCase):
    """模板包解析：内置 default 可用、用户目录同名覆盖、缺失报错。"""

    def test_builtin_default_loads(self):
        from siwx.html_template import get_template, list_templates
        tpl = get_template("default")
        self.assertIn("<!DOCTYPE html>", tpl.head)
        self.assertIn("renderContent", tpl.renderer)
        names = [t["name"] for t in list_templates()]
        self.assertIn("default", names)
        self.assertTrue([t for t in list_templates() if t["name"] == "default"]
                        [0]["builtin"])

    def test_user_template_overrides_builtin(self):
        # TempRootCase 把 SIWX_ROOT 指向临时目录 → 用户模板根 <tmp>/templates
        root = self.tmp / "templates" / "mytpl"
        root.mkdir(parents=True)
        (root / "manifest.json").write_text(
            json.dumps({"name": "mytpl", "label": "我的模板"}, ensure_ascii=False),
            encoding="utf-8")
        (root / "head.html").write_text("<!DOCTYPE html><title>mytpl</title>",
                                        encoding="utf-8")
        (root / "renderer.js").write_text("// custom", encoding="utf-8")
        from siwx.html_template import get_template
        tpl = get_template("mytpl")
        self.assertEqual(tpl.label, "我的模板")
        self.assertIn("mytpl", tpl.head)
        # list 中标记为非内置
        from siwx.html_template import list_templates
        me = [t for t in list_templates() if t["name"] == "mytpl"][0]
        self.assertFalse(me["builtin"])

    def test_missing_template_raises(self):
        from siwx.html_template import get_template
        with self.assertRaises(RuntimeError):
            get_template("no_such_template")

    def test_stream_head_tail_use_template(self):
        import io
        from siwx.html_template import stream_html_head, stream_html_tail
        session = {"wxid": "c", "displayName": "会话", "isGroup": False,
                   "firstTimestamp": 0, "lastTimestamp": 0, "ownerId": "o",
                   "messageCount": 0}
        buf = io.StringIO()
        stream_html_head(buf, session, [], {}, template="default")
        stream_html_tail(buf, 0, "会话", template="default")
        self.assertIn("<!DOCTYPE html>", buf.getvalue())
        self.assertIn("MSG_COUNT = 0", buf.getvalue())

    def test_export_with_unknown_template_fails_clean(self):
        acc, account, chat = make_account(self.tmp, n_texts=2)
        from siwx.exporter import run_export
        with self.assertRaises(RuntimeError):
            run_export(acc, account, chat, "测试会话", "html",
                       want_media=False, want_avatars=False,
                       export_root=self.tmp / "exports", pack="folder",
                       template="no_such_template")

    def test_templates_api_endpoint(self):
        from siwx.server import app
        client = app.test_client()
        r = client.get("/api/export/templates")
        self.assertEqual(r.status_code, 200)
        names = [t["name"] for t in r.get_json()["templates"]]
        self.assertIn("default", names)


class TestHtmlRenderFixes(unittest.TestCase):
    """不足清单修复：record 透传与嵌套渲染。"""

    def test_render_record_html(self):
        from siwx.html_template import render_html
        rec = {"title": "甲和乙的聊天记录", "count": 2,
               "items": [{"sender": "甲", "ts": 1, "text": "你好[微笑]"},
                         {"sender": "乙", "ts": 2, "text": "[图片]"}]}
        msgs = [{"createTime": 1, "senderUsername": "a", "senderDisplayName": "A",
                 "localType": 49, "content": "[聊天记录] 甲和乙的聊天记录",
                 "rawContent": "<recordinfo/>", "isSend": 0, "record": rec}]
        html = render_html(self._chat_data(msgs))
        # record 数据完整进入 CHAT_DATA（渲染由 JS 运行时完成）
        self.assertIn('"record"', html)
        self.assertIn("甲和乙的聊天记录", html)

    @staticmethod
    def _chat_data(msgs):
        from siwx.html_template import build_chat_data
        session = {"wxid": "room", "displayName": "会话", "isGroup": False,
                   "firstTimestamp": 1, "lastTimestamp": 1, "ownerId": "o",
                   "messageCount": len(msgs)}
        return build_chat_data(session, msgs, {})


class TestChatCssContrast(unittest.TestCase):
    """P3-19：筛选文字在浅底上达到 AA（≥ 4.5:1）。"""

    @staticmethod
    def _contrast_ratio(fg: str, bg: str) -> float:
        def _lin(c: float) -> float:
            return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

        def _lum(hex_color: str) -> float:
            h = hex_color.lstrip("#")
            assert len(h) == 6, f"只接受 #rrggbb：{hex_color}"
            r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
            return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)

        a, b = _lum(fg), _lum(bg)
        hi, lo = max(a, b), min(a, b)
        return (hi + 0.05) / (lo + 0.05)

    @staticmethod
    def _light_token(hex_name: str) -> str:
        css = (ROOT / "siwx" / "ui" / "app.css").read_text(encoding="utf-8")
        m = re.search(r"--" + re.escape(hex_name) + r":\s*(#[0-9a-fA-F]{6})", css)
        assert m, f"app.css 缺少 --{hex_name} 的十六进制定义"
        return m.group(1)

    def test_contrast_meets_aa(self):
        fg = self._light_token("accent-fg")
        bg = self._light_token("accent-soft")
        self.assertGreaterEqual(self._contrast_ratio(fg, bg), 4.5,
                                f"{fg} on {bg} 未达 AA 4.5:1")


class TestCommonSessionHelpers(unittest.TestCase):
    """common.js：sessionAvatarHtml 向后兼容与 fetchSessions 缓存/并发去重/失效竞态。"""

    def test_avatar_and_session_cache_behavior(self):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node 不可用，跳过 JS 行为回归测试")
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
let calls = [];
let resolvers = [];
const ctx = {
  window: {},
  document: { getElementById: () => null },
  localStorage: { getItem: () => null, setItem: () => {} },
  navigator: {},
  fetch: (url) => new Promise((resolve) => { calls.push(url); resolvers.push(resolve); }),
  setTimeout, clearTimeout, Date, Map, Set, Promise, Math, Number, String, Array, JSON, Error, RegExp, encodeURIComponent,
};
ctx.window = ctx;
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
const SX = ctx.window.SX;

assert.strictEqual(SX.sessionAvatarHtml('acc1', 'wxid_example_01', new Set(), false), '');
assert.ok(SX.sessionAvatarHtml('acc1', 'wxid_example_01', new Set(), true).includes('<img'));
assert.ok(SX.sessionAvatarHtml('acc1', 'wxid_example_01', new Set(), undefined).includes('<img'));
assert.strictEqual(SX.sessionAvatarHtml('acc1', 'wxid_example_01', new Set(['wxid_example_01']), true), '');

(async () => {
  const p1 = SX.fetchSessions('acc_a');
  const p2 = SX.fetchSessions('acc_a');
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(p1, p2);
  resolvers[0]({ ok: true, json: async () => ({ sessions: [{ username: 'user_a' }] }) });
  const r1 = await p1;
  const r2 = await SX.fetchSessions('acc_a');
  assert.strictEqual(calls.length, 1);
  assert.deepStrictEqual(r1, r2);

  const p3 = SX.fetchSessions('acc_a', { force: true });
  assert.strictEqual(calls.length, 2);
  SX.invalidateSessions('acc_a');
  const p4 = SX.fetchSessions('acc_a');
  assert.strictEqual(calls.length, 3);
  resolvers[2]({ ok: true, json: async () => ({ sessions: [{ username: 'user_new' }] }) });
  const r4 = await p4;
  resolvers[1]({ ok: true, json: async () => ({ sessions: [{ username: 'user_stale' }] }) });
  await p3;
  const r5 = await SX.fetchSessions('acc_a');
  assert.strictEqual(r4.sessions[0].username, 'user_new');
  assert.strictEqual(r5.sessions[0].username, 'user_new');
  assert.strictEqual(calls.length, 3);
})().catch((e) => { console.error(e); process.exit(1); });
"""
        common_js = str(ROOT / "siwx" / "ui" / "common.js")
        proc = subprocess.run([node, "-e", script, common_js],
                              capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class TestExportHtmlContracts(TempRootCase):
    """HTML 导出数据契约、总览页相对路径与安全预览接口回归。"""

    def test_msg_entry_preserves_link_desc_and_durations(self):
        from siwx.html_template import _msg_entry
        m = {
            "createTime": 100,
            "senderUsername": "wxid_example_01",
            "senderDisplayName": "用户甲",
            "localType": 49,
            "content": "[链接] 示例",
            "rawContent": "<msg/>",
            "isSend": 0,
            "link": {"title": "示例", "url": "https://example.com", "desc": "摘要文字"},
            "video": {"duration": 42},
            "voice": {"durationMs": 3200},
        }
        entry = _msg_entry(m)
        self.assertEqual(entry["link"]["desc"], "摘要文字")
        self.assertEqual(entry["video"]["duration"], 42)
        self.assertEqual(entry["voice"]["durationMs"], 3200)

    def test_write_export_index_uses_encoded_relative_href_and_escapes(self):
        from siwx.html_template import write_export_index
        out_dir = self.tmp / "batch"
        sub = out_dir / "01_chat#1"
        sub.mkdir(parents=True)
        html_file = sub / "chat.html"
        html_file.write_text("<html></html>", encoding="utf-8")
        idx = write_export_index(out_dir, [
            {"chat": "wxid_example_01", "display": "示例</script>群",
             "file": str(html_file), "message_count": 12,
             "image_count": 2, "video_count": 1, "size_bytes": 4096},
        ])
        self.assertIsNotNone(idx)
        content = idx.read_text(encoding="utf-8")
        self.assertIn("01_chat%231/chat.html", content)
        self.assertNotIn("示例</script>群", content)
        self.assertIn("示例<\\/script>群", content)

    def test_sns_html_renders_liker_names_and_reply_time(self):
        from siwx import sns_export
        out = self.tmp / "sns.html"
        feeds = [{
            "tid": 123456, "id": "1", "ts": 1700000000,
            "user_name": "user_a", "content_desc": "测试动态",
            "content_kind": "text", "card": None, "private": False,
            "location": None,
            "likes": [{"nickname": "朋友甲", "username": "u1", "create_time": 1700000010}],
            "comments": [{"nickname": "朋友乙", "username": "u2",
                          "content": "不错", "create_time": 1700000020,
                          "ref_username": "朋友甲", "emojis": [], "images": []}],
            "medias": [],
        }]
        sns_export._write_html(out, feeds, {})
        html = out.read_text(encoding="utf-8")
        self.assertIn("朋友甲", html)
        self.assertIn('class="sns-ico"', html)
        self.assertNotIn("♡ 朋友甲", html)
        self.assertIn("回复 <b>朋友甲</b>", html)
        self.assertIn('data-theme', html)

    def test_open_dir_launch_restricts_to_html_in_exports_root(self):
        from siwx import api_export
        from unittest import mock
        from flask import Flask
        exp_root = self.tmp / "exports"
        exp_root.mkdir(parents=True)
        html_file = exp_root / "a.html"
        html_file.write_text("<html></html>", encoding="utf-8")
        txt_file = exp_root / "a.txt"
        txt_file.write_text("hi", encoding="utf-8")
        app = Flask(__name__)
        app.register_blueprint(api_export.bp)
        client = app.test_client()
        with mock.patch.object(api_export._paths, "exports_root", return_value=exp_root), \
                mock.patch.object(api_export, "_launch_html_file") as m_launch:
            r_bad = client.post("/api/export/open", json={"path": str(txt_file), "launch": True})
            self.assertEqual(r_bad.status_code, 400)
            m_launch.assert_not_called()
            r_ok = client.post("/api/export/open", json={"path": str(html_file), "launch": True})
            self.assertEqual(r_ok.status_code, 200)
            m_launch.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
