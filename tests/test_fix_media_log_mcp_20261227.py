"""Wave 1-4 媒体安全 / 日志脱敏 / MCP 加固回归（2026-12-27）。

覆盖：
- 媒体：md5 / bubble_md5 HTTP 400、media 入口空结果、attach/bubble 路径校验与
  防越界、_archive_wxgf 防穿越、first_err 保留（wxgf 留档 / V2 密钥未命中）、
  hq=True 时 hardlink 优先 _h、attach 不强依赖 cache/ 目录
- 日志：siwx.log / mcp.log 落盘 Filter 脱敏与幂等、crash hooks 幂等 + crash.log
  脱敏、redaction 家目录路径、通用域名邮箱、JSON 形态账号键值
- loglevel：非对象 JSON 启动不崩、apply(persist=True) 原子写
- MCP：chat_allowlist 覆盖 list_sessions preview、插件工具默认拒绝、单会话搜索
  SCAN_CAP/早停/truncated、limit 夹紧 [1,max]、严格布尔解析、配置顶层/tools 校验、
  /api/mcp/logs 脱敏、导出工具返回相对路径、JSON-RPC -32700/-32602/协议版本协商

全部使用临时隔离根与合成占位符（wxid_test_* / wxalias_*/ user_a 等），
不读取真实微信数据、不联网、不扫描真实用户目录。
"""
import hashlib
import io
import json
import logging
import os
from logging.handlers import RotatingFileHandler
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests._base import IsolatedRootCase

JPEG_A = b"\xff\xd8\xff\xe0" + b"\x00" * 40 + b"\xff\xd9"
JPEG_B = b"\xff\xd8\xff\xe0" + b"\x01" * 40 + b"\xff\xd9"


def make_account(*args, **kwargs):
    from tests._reg_helpers import make_account as impl
    return impl(*args, **kwargs)


# ── 媒体：md5 校验 / 路径安全 / first_err / hq ─────────────────────

class TestMediaSecurity(IsolatedRootCase):

    def setUp(self):
        super().setUp()
        from siwx import media
        self.media = media
        self.out = self.tmp / "out"
        self.account = "wxid_test_acc"
        self.chat = "wxid_test_peer"

    def test_http_rejects_invalid_md5_and_bubble_md5(self):
        from siwx.server import app
        client = app.test_client()
        bad_qs = [
            "md5=../etc/passwd",
            "md5=" + "a" * 31,
            "md5=" + "g" * 32,
            "bubble_md5=" + "*" * 32,
            "bubble_md5=" + "b" * 33,
        ]
        for qs in bad_qs:
            r = client.get(f"/api/chat/media/image?account={self.account}&{qs}")
            self.assertEqual(r.status_code, 400, qs)
        # 合法 md5 但账号不存在 → 404（不是 400）
        r = client.get(f"/api/chat/media/image?account={self.account}&md5={'a' * 32}")
        self.assertEqual(r.status_code, 404)

    def test_media_entry_rejects_invalid_md5(self):
        body, reason = self.media.get_image(
            self.account, "../evil", self.out)
        self.assertIsNone(body)
        self.assertIn("非法", reason)
        body, reason = self.media.get_image(
            self.account, "a" * 32, self.out, bubble_md5="*" * 32)
        self.assertIsNone(body)
        self.assertIn("非法", reason)
        # locate_video 同样校验
        self.assertEqual(self.media.locate_video(self.account, "../x"), (None, None))

    def test_attach_paths_without_cache_dir_and_glob_escape(self):
        root = self.tmp / "xwechat_files" / self.account
        target = hashlib.md5(self.chat.encode()).hexdigest()
        attach = root / "msg" / "attach" / target / "2026-01" / "Img"
        attach.mkdir(parents=True)
        md5v = "a" * 32
        hit = attach / f"{md5v}.dat"
        hit.write_bytes(b"x")
        self.assertFalse((root / "cache").exists())
        with mock.patch("siwx.discover.find_wechat_data_dirs",
                        return_value=[(self.account, str(root / "db_storage"))]):
            got = self.media.attach_paths(self.account, self.chat, md5v)
            self.assertIn(hit, got)
            # 非 32 位 hex / 通配符 / 穿越路径一律空结果
            self.assertEqual(
                self.media.attach_paths(self.account, self.chat, "*" * 32), [])
            self.assertEqual(
                self.media.attach_paths(self.account, self.chat, "../" + "a" * 29), [])

    def test_bubble_paths_reject_traversal_and_match_exact(self):
        root = self.tmp / "cache"
        target = hashlib.md5(self.chat.encode()).hexdigest()
        bdir = root / "2026-01" / "Message" / target / "Bubble"
        bdir.mkdir(parents=True)
        md5v = "b" * 32
        f = bdir / f"{md5v}_b.dat"
        f.write_bytes(b"x")
        with mock.patch.object(self.media, "_wechat_cache_roots",
                               return_value=[root]):
            got = self.media.bubble_paths(
                self.account, self.chat, 9, 1700000000, bubble_md5=md5v)
            self.assertEqual(got, [f])
            # 通配符/越界 md5 不会被当成 glob 模式
            self.assertEqual(self.media.bubble_paths(
                self.account, self.chat, 9, 1700000000,
                bubble_md5="../../../*"), [])

    def test_archive_wxgf_blocks_path_escape(self):
        fetch = self.media._ImageFetch(
            self.account, None, self.out, "wxid_test_chat", 7, 0,
            None, False, "k")
        self.assertIsNone(fetch._archive_wxgf("../evil", b"x"))
        self.assertIsNone(fetch._archive_wxgf("..", b"x"))
        self.assertIsNone(fetch._archive_wxgf("a/b/c", b"x"))
        self.assertFalse((self.tmp / "evil.wxgf").exists())
        self.assertFalse((self.out / "evil.wxgf").exists())
        ok = fetch._archive_wxgf("safe_key", b"wxgf")
        self.assertIsNotNone(ok)
        self.assertTrue(ok.is_file())
        ok.resolve().relative_to((self.out / "wxgf_archive").resolve())

    def test_first_err_keeps_wxgf_archive_reason(self):
        root = self.tmp / "acc_root"
        cache = root / "cache"
        cache.mkdir(parents=True)
        target = hashlib.md5(self.chat.encode()).hexdigest()
        attach = root / "msg" / "attach" / target / "Img"
        attach.mkdir(parents=True)
        md5v = "d" * 32
        raw = b"wxgf" + b"\x00" * 32
        (attach / f"{md5v}.dat").write_bytes(raw)
        # 存在一个坏缩略图：旧实现末尾会把原因覆盖成"本地无原图/气泡/缩略图"
        thumb = cache / "2026-01" / "Message" / target / "Thumb"
        thumb.mkdir(parents=True)
        (thumb / "9_1700000000_thumb.jpg").write_bytes(b"not-an-image")
        with mock.patch("siwx.discover.find_wechat_data_dirs", return_value=[]), \
             mock.patch.object(self.media, "_wechat_cache_roots",
                               return_value=[cache]), \
             mock.patch.object(self.media, "_decrypt_any",
                               return_value=(raw, "image/wxgf")), \
             mock.patch.object(self.media, "convert_wxgf", return_value=None):
            body, info = self.media.get_image(
                self.account, md5v, self.out, chat=self.chat,
                local_id=9, ts=1700000000)
        self.assertIsNone(body)
        self.assertIn("留档", info)
        archived = self.out / "wxgf_archive" / f"{md5v}.wxgf"
        self.assertTrue(archived.is_file())

    def test_first_err_keeps_v2_key_miss_reason(self):
        root = self.tmp / "acc_root2"
        cache = root / "cache"
        cache.mkdir(parents=True)
        target = hashlib.md5(self.chat.encode()).hexdigest()
        thumb = cache / "2026-01" / "Message" / target / "Thumb"
        thumb.mkdir(parents=True)
        (thumb / "9_1700000000_thumb.jpg").write_bytes(b"not-an-image")
        hl = self.tmp / "hl_v2.dat"
        hl.write_bytes(self.media.V2_MAGIC + b"\x00" * 40)
        md5v = "c" * 32
        with mock.patch("siwx.discover.find_wechat_data_dirs", return_value=[]), \
             mock.patch.object(self.media, "_wechat_cache_roots",
                               return_value=[cache]), \
             mock.patch.object(self.media, "resolve_image_path",
                               return_value=[hl]), \
             mock.patch.object(self.media, "candidate_keys", return_value=[]):
            body, info = self.media.get_image(
                self.account, md5v, self.out, chat=self.chat,
                local_id=9, ts=1700000000)
        self.assertIsNone(body)
        self.assertIn("V2 密钥未命中", info)

    def test_hardlink_hq_prefers_high_res_version(self):
        main = self.tmp / "aaa_main.jpg"
        high = self.tmp / "aaa_h.jpg"
        main.write_bytes(JPEG_A)
        high.write_bytes(JPEG_B)
        md5v = "e" * 32
        with mock.patch.object(self.media, "resolve_image_path",
                               return_value=[main, high]):
            body_hq, ctype_hq = self.media.get_image(
                self.account, md5v, self.out, hq=True)
            body_std, _ctype = self.media.get_image(
                self.account, md5v, self.out, hq=False)
        self.assertEqual(body_hq, JPEG_B)
        self.assertEqual(ctype_hq, "image/jpeg")
        self.assertEqual(body_std, JPEG_A)


# ── 日志：redaction / 落盘 Filter / crash hooks / loglevel ─────────

class TestLoggingAndRedaction(IsolatedRootCase):

    def test_redaction_home_dir_email_json_account(self):
        from siwx.logger import desensitize_msg
        for path in ("C:\\Users\\user_a", "C:\\Users\\user_a\\",
                     "/home/user_a", "/Users/user_a", "/Users/user_a/"):
            out = desensitize_msg(path)
            self.assertEqual(out, "<user>", path)
            self.assertNotIn("user_a", out)
        # 更深路径仍保留末段（不回归旧行为）
        self.assertEqual(
            desensitize_msg("C:\\Users\\user_a\\docs\\a.txt"), "a.txt")
        # 通用域名邮箱（非 .com）同样掩码
        raw_mail = "bob.test" + "@" + "company.io"
        out = desensitize_msg(f"mail {raw_mail}")
        self.assertNotIn(raw_mail, out)
        self.assertIn("b***@company.io", out)
        # JSON 形态账号键值（忽略大小写）
        raw_acc = "wxalias_abc12345"
        text = ('{"account": "' + raw_acc + '", "Chat": "wxalias_other99"}')
        out = desensitize_msg(text)
        self.assertNotIn(raw_acc, out)
        self.assertNotIn("wxalias_other99", out)
        self.assertIn('"account": "wxal***"', out)
        self.assertIn('"Chat": "wxal***"', out)
        # 幂等
        self.assertEqual(desensitize_msg(out), out)

    def test_siwx_log_file_redacted_and_idempotent(self):
        from siwx import logging_setup, paths
        lg = logging.getLogger("siwx")
        old_handlers, old_level = list(lg.handlers), lg.level

        def _restore():
            for h in list(lg.handlers):
                if h not in old_handlers:
                    try:
                        h.close()
                    except Exception:
                        pass
            lg.handlers = old_handlers
            lg.setLevel(old_level)
        self.addCleanup(_restore)
        lg.handlers = []
        l1 = logging_setup.setup_file_logger()
        l2 = logging_setup.setup_file_logger()
        logging_setup.setup_file_logger()
        self.assertIs(l1, l2)
        fhs = [h for h in lg.handlers if isinstance(h, RotatingFileHandler)]
        self.assertEqual(len(fhs), 1, "重复调用不得叠加 file handler")
        self.assertEqual(
            sum(1 for f in fhs[0].filters
                if getattr(f, "_siwx_redact_filter", False)), 1,
            "脱敏 Filter 必须幂等挂载")
        raw_phone = "136" + "11112222"
        raw_mail = "carol" + "@" + "company.io"
        raw_acc = "wxalias_abc12345"
        lg.info("probe %s %s account=%s", raw_phone, raw_mail, raw_acc)
        for h in lg.handlers:
            h.flush()
        text = (paths.logs_dir() / "siwx.log").read_text(encoding="utf-8")
        self.assertIn("probe", text)
        self.assertNotIn(raw_phone, text)
        self.assertNotIn(raw_mail, text)
        self.assertNotIn(raw_acc, text)

    def test_mcp_log_file_redacted_and_idempotent(self):
        from siwx import mcp_server
        mlog = logging.getLogger("siwx.mcp")
        old_handlers = list(mlog.handlers)

        def _restore():
            for h in list(mlog.handlers):
                if h not in old_handlers:
                    try:
                        h.close()
                    except Exception:
                        pass
            mlog.handlers = old_handlers
        self.addCleanup(_restore)
        mlog.handlers = []
        target = self.tmp / "mcp_filter_test.log"
        with mock.patch.object(mcp_server, "_mcp_log_path", return_value=target):
            m1 = mcp_server._setup_mcp_logger()
            m2 = mcp_server._setup_mcp_logger()
            self.assertIs(m1, m2)
            fhs = [h for h in mlog.handlers
                   if isinstance(h, RotatingFileHandler)]
            self.assertEqual(len(fhs), 1)
            self.assertEqual(
                sum(1 for f in fhs[0].filters
                    if getattr(f, "_siwx_redact_filter", False)), 1)
            raw_phone = "136" + "11112222"
            mlog.info("tx %s", raw_phone)
            fhs[0].flush()
        text = target.read_text(encoding="utf-8")
        self.assertIn("tx", text)
        self.assertNotIn(raw_phone, text)

    def test_crash_hooks_idempotent_and_redacted(self):
        import faulthandler
        from siwx import logging_setup, paths
        old_fh = logging_setup._CRASH_FH
        old_sys_hook = sys.excepthook
        old_thr_hook = getattr(threading, "excepthook", None)
        logging_setup._CRASH_FH = None

        def _restore():
            try:
                faulthandler.disable()
            except Exception:
                pass
            cur = logging_setup._CRASH_FH
            if cur is not None and cur is not old_fh:
                try:
                    cur.close()
                except Exception:
                    pass
            logging_setup._CRASH_FH = old_fh
            sys.excepthook = old_sys_hook
            if old_thr_hook is not None:
                threading.excepthook = old_thr_hook
            if old_fh is not None and not getattr(old_fh, "closed", False):
                try:
                    faulthandler.enable(old_fh, all_threads=True)
                except Exception:
                    pass
        self.addCleanup(_restore)

        logging_setup.install_crash_hooks()
        fh1 = logging_setup._CRASH_FH
        self.assertIsNotNone(fh1)
        logging_setup.install_crash_hooks()
        self.assertIs(logging_setup._CRASH_FH, fh1,
                      "重复安装不得重新打开 crash.log")

        raw_phone = "136" + "11112222"
        try:
            raise RuntimeError("boom account=wxalias_abc12345 phone " + raw_phone)
        except RuntimeError as exc:
            exc_type, exc_val, tb = type(exc), exc, exc.__traceback__
        with mock.patch.object(sys, "__excepthook__"):
            sys.excepthook(exc_type, exc_val, tb)
        fh1.flush()
        text = (paths.logs_dir() / "crash.log").read_text(encoding="utf-8")
        self.assertIn("uncaught main", text)
        self.assertNotIn("wxalias_abc12345", text)
        self.assertNotIn(raw_phone, text)

    def test_loglevel_non_dict_json_and_atomic_persist(self):
        from siwx import loglevel, logger as logmod, paths
        old_level = logmod.get_level()
        self.addCleanup(logmod.set_level, old_level)
        old_env = os.environ.pop("SIWX_LOG_LEVEL", None)
        if old_env is not None:
            self.addCleanup(os.environ.__setitem__, "SIWX_LOG_LEVEL", old_env)
        sf = loglevel._settings_file()
        sf.parent.mkdir(parents=True, exist_ok=True)
        for payload in ("[]", "null", "123", '"str"'):
            sf.write_text(payload, encoding="utf-8")
            self.assertEqual(loglevel.startup(), "rough", payload)
        sf.write_text('{"level": "detailed"}', encoding="utf-8")
        self.assertEqual(loglevel.startup(), "detailed")
        with mock.patch.object(paths, "atomic_write_json",
                               wraps=paths.atomic_write_json) as aw:
            self.assertEqual(loglevel.apply("rough", persist=True), "rough")
            aw.assert_called_once()
        self.assertEqual(json.loads(sf.read_text(encoding="utf-8")),
                         {"level": "rough"})
        self.assertEqual(list(sf.parent.glob("*.tmp")), [])


# ── MCP 安全加固 ───────────────────────────────────────────────────

class TestMcpSecurity(IsolatedRootCase):

    def setUp(self):
        super().setUp()
        from siwx import mcp_server
        self.M = mcp_server
        self.acc, self.account, self.chat = make_account(self.tmp, n_texts=6)

    def call(self, fn, args):
        out = fn(args)
        self.assertIsInstance(out, str)
        return json.loads(out)

    def test_allowlist_blanks_unauthorized_list_sessions_preview(self):
        base = self.call(self.M.tool_list_sessions, {"account": self.account})
        base_row = next(s for s in base["sessions"]
                        if s["username"] == self.chat)
        self.assertTrue(base_row["preview"])

        self.M.save_config({"chat_allowlist": [
            {"account": self.account, "chat": "wxid_other_peer"}]})
        data = self.call(self.M.tool_list_sessions, {"account": self.account})
        row = next(s for s in data["sessions"] if s["username"] == self.chat)
        self.assertEqual(row["preview"], "")

        self.M.save_config({"chat_allowlist": [
            {"account": self.account, "chat": self.chat[:6]}]})
        allowed = self.call(self.M.tool_list_sessions, {"account": self.account})
        row2 = next(s for s in allowed["sessions"]
                    if s["username"] == self.chat)
        self.assertEqual(row2["preview"], base_row["preview"])

    def test_plugin_tool_denied_under_allowlist_by_default(self):
        self.M.save_config({"chat_allowlist": [
            {"account": self.account, "chat": self.chat}]})

        def handler(_args):
            return "plugin-ok"

        tool = SimpleNamespace(handler=handler, input_schema={})
        with mock.patch.object(self.M, "_plugin_tool_entry", return_value=tool):
            with self.assertRaises(self.M.ChatNotAllowed):
                self.M._tool_call("plugin_custom", {})
            # 显式声明"不访问聊天内容"的插件工具放行
            handler._siwx_no_chat_content = True
            self.assertEqual(self.M._tool_call("plugin_custom", {}), "plugin-ok")

    def test_search_messages_single_chat_cap_early_stop_and_truncated(self):
        old_cap = self.M.SCAN_CAP
        try:
            self.M.SCAN_CAP = 3
            data = self.call(self.M.tool_search_messages, {
                "account": self.account, "chat": self.chat, "keyword": "消息"})
            self.assertLessEqual(data["scanned"], 3)
            self.assertTrue(data["truncated"])
        finally:
            self.M.SCAN_CAP = old_cap
        data2 = self.call(self.M.tool_search_messages, {
            "account": self.account, "chat": self.chat,
            "keyword": "消息", "limit": 2})
        self.assertEqual(len(data2["matches"]), 2)
        self.assertTrue(data2["truncated"])
        self.assertLessEqual(data2["scanned"], 6)
        # 未触限时 truncated=False
        data3 = self.call(self.M.tool_search_messages, {
            "account": self.account, "chat": self.chat,
            "keyword": "第 2 条消息"})
        self.assertFalse(data3["truncated"])
        self.assertEqual(len(data3["matches"]), 1)

    def test_limit_clamped_and_strict_booleans(self):
        # 负 limit 夹紧到 1（旧实现 ss[:-5] 会返回空/截掉尾部）
        msgs = self.call(self.M.tool_get_messages, {
            "account": self.account, "chat": self.chat, "limit": -5})
        self.assertEqual(len(msgs["messages"]), 1)
        sessions = self.call(self.M.tool_list_sessions, {
            "account": self.account, "limit": -1})
        self.assertEqual(len(sessions["sessions"]), 1)
        hits = self.call(self.M.tool_search_messages, {
            "account": self.account, "chat": self.chat,
            "keyword": "消息", "limit": -3})
        self.assertEqual(len(hits["matches"]), 1)
        # 严格布尔："false" 不为真
        captured = {}

        def fake_export(*args, **kwargs):
            captured.update(kwargs)
            return {"ok": True, "file": "x.json"}

        with mock.patch("siwx.exporter.run_export", side_effect=fake_export):
            self.call(self.M.tool_export_chat, {
                "account": self.account, "chat": self.chat,
                "media": "false", "voice": "False", "avatars": "0"})
        self.assertIs(captured["want_media"], False)
        self.assertIs(captured["want_voice"], False)
        self.assertIs(captured["want_avatars"], False)
        self.assertFalse(self.M.parse_bool("false"))
        self.assertFalse(self.M.parse_bool("0"))
        self.assertTrue(self.M.parse_bool("true"))
        self.assertTrue(self.M.parse_bool(True))
        # 非 dict arguments 统一拒绝
        with self.assertRaises(ValueError):
            self.M._tool_call("list_accounts", [])
        with self.assertRaises(ValueError):
            self.M.tool_list_sessions("not-a-dict")
        # 配置开关值也走严格布尔
        self.M.update_config_tools({"list_sessions": "false"})
        self.assertFalse(self.M.tool_enabled("list_sessions"))

    def test_config_non_dict_and_api_validation(self):
        cfg = self.M.config_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        for payload in ("[]", "null", "123"):
            cfg.write_text(payload, encoding="utf-8")
            self.assertEqual(self.M.load_config(), {}, payload)
            self.assertTrue(self.M.tool_enabled("get_status"))
        cfg.write_text('{"tools": []}', encoding="utf-8")
        self.assertTrue(self.M.tool_enabled("get_status"))
        cfg.write_text("{}", encoding="utf-8")

        from siwx.server import app
        client = app.test_client()
        self.assertEqual(client.post("/api/mcp/config",
                                     json={"tools": []}).status_code, 400)
        self.assertEqual(client.post("/api/mcp/config",
                                     json=["not-dict"]).status_code, 400)
        r = client.post("/api/mcp/config",
                        json={"tools": {"list_sessions": "false"}})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(self.M.tool_enabled("list_sessions"))
        info = client.get("/api/mcp/info").get_json()
        row = next(t for t in info["tools"] if t["name"] == "list_sessions")
        self.assertFalse(row["enabled"])

    def test_mcp_logs_endpoint_redacts_lines(self):
        from siwx import server
        p = self.tmp / "mcp_api_test.log"
        raw_phone = "136" + "11112222"
        p.write_text(
            "2026-12-27 10:00:00 line account=wxalias_abc12345 phone "
            + raw_phone + "\n", encoding="utf-8")
        with mock.patch.object(self.M, "_mcp_log_path", return_value=p), \
             mock.patch("siwx.api_mcp._mcp_log_path", return_value=p):
            r = server.app.test_client().get("/api/mcp/logs?limit=10")
        self.assertEqual(r.status_code, 200)
        joined = "\n".join(r.get_json()["logs"])
        self.assertIn("line", joined)
        self.assertNotIn("wxalias_abc12345", joined)
        self.assertNotIn(raw_phone, joined)

    def test_export_tool_result_paths_relative_to_exports_root(self):
        from siwx import paths
        out_dir = paths.exports_root() / "20261227_demo"
        out_dir.mkdir(parents=True)
        f = out_dir / "chat.json"
        f.write_text("{}", encoding="utf-8")
        fake = {"ok": True, "file": str(f), "export_dir": str(out_dir),
                "files": [str(f)], "zip": None, "message_count": 1}
        with mock.patch("siwx.exporter.run_export", return_value=fake):
            raw = self.M._tool_call("export_chat", {
                "account": self.account, "chat": self.chat})
        data = json.loads(raw)
        self.assertEqual(data["file"], "20261227_demo/chat.json")
        self.assertEqual(data["export_dir"], "20261227_demo")
        self.assertEqual(data["files"], ["20261227_demo/chat.json"])
        self.assertFalse(os.path.isabs(data["file"]))
        self.assertNotIn(str(self.tmp), raw)

    def test_jsonrpc_parse_error_invalid_params_and_protocol_version(self):
        lines = [
            "{bad json",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                        "params": []}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": "list_accounts",
                                   "arguments": []}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "initialize",
                        "params": {"protocolVersion": "2099-01-01"}}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "initialize",
                        "params": {"protocolVersion": self.M.PROTOCOL_VERSION}}),
        ]
        stdin = io.StringIO("\n".join(lines) + "\n")
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(sys, "stdin", stdin), \
             mock.patch.object(sys, "stdout", stdout), \
             mock.patch.object(sys, "stderr", stderr):
            self.M.run_mcp_server()
        replies = [json.loads(ln) for ln in stdout.getvalue().splitlines()
                   if ln.strip()]
        by_id = {r.get("id"): r for r in replies}
        self.assertEqual(by_id[None]["error"]["code"], -32700)
        self.assertEqual(by_id[1]["error"]["code"], -32602)
        self.assertEqual(by_id[2]["error"]["code"], -32602)
        self.assertEqual(by_id[3]["result"]["protocolVersion"],
                         self.M.PROTOCOL_VERSION)
        self.assertNotEqual(by_id[3]["result"]["protocolVersion"], "2099-01-01")
        self.assertEqual(by_id[4]["result"]["protocolVersion"],
                         self.M.PROTOCOL_VERSION)


if __name__ == "__main__":
    unittest.main()
