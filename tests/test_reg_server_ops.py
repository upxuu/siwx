"""回归测试（服务与运维）：任务进度、自动同步设置、手动路径、日志/留存、CLI --json、版本与自动更新、环境信息、空配置加固。"""
import hashlib
import contextlib
import io
import json
import shutil
import tempfile
import time
import unittest
from unittest import mock
from contextlib import redirect_stdout
from pathlib import Path

from tests._reg_helpers import TempRootCase, _TempAppDirsCase


class TestJobProgressApi(TempRootCase):
    """/api/job 除日志外还暴露结构化 progress 字段，前端不再从日志
    文本里正则抠百分比（日志归日志、进度归进度）。"""

    def test_job_progress_defaults_when_missing(self):
        """老状态残留缺 progress 键时兜底返回零进度，前端拿到的形状恒定。"""
        from siwx.jobs import _job
        from siwx.server import app
        saved = _job.pop("progress", None)
        try:
            d = app.test_client().get("/api/job").get_json()
        finally:
            if saved is not None:
                _job["progress"] = saved
        self.assertEqual(d["progress"], {"pct": 0, "msg": ""})


class TestSettingsAutoSync(TempRootCase):

    def test_auto_sync_settings_roundtrip(self):
        from siwx.server import app
        c = app.test_client()
        r = c.post("/api/settings/auto-sync", json={"enabled": True, "interval_minutes": 5})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["enabled"])
        self.assertEqual(r.get_json()["interval_minutes"], 5)
        r2 = c.get("/api/settings/auto-sync")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["interval_minutes"], 5)

    def test_auto_sync_interval_is_clamped(self):
        from siwx.server import app
        r = app.test_client().post("/api/settings/auto-sync", json={"enabled": True, "interval_minutes": 99999})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["interval_minutes"], 1440)


class TestManualWechatPaths(TempRootCase):

    def test_validate_endpoint_persists_manual_path(self):
        db_dir = self.tmp / "custom" / "wxid_manual" / "db_storage"
        db_dir.mkdir(parents=True)
        from siwx.server import app
        from siwx.discover import load_manual_data_dirs, manual_paths_file
        r = app.test_client().post("/api/discover/validate", json={"path": str(db_dir)})
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d["ok"])
        self.assertTrue(d["saved"])
        self.assertTrue(manual_paths_file().is_file())
        self.assertIn(("wxid_manual", str(db_dir.resolve())), load_manual_data_dirs())

    def test_resolves_account_subdir_and_database_file(self):
        from siwx.discover import resolve_db_paths
        db_dir = self.tmp / "xwechat_files" / "wxid_one" / "db_storage"
        message = db_dir / "message"
        message.mkdir(parents=True)
        db_file = message / "message_0.db"
        db_file.write_bytes(b"")
        expected = [{"wxid": "wxid_one", "db_dir": str(db_dir.resolve())}]
        self.assertEqual(resolve_db_paths(str(db_dir.parent)), expected)
        self.assertEqual(resolve_db_paths(str(message)), expected)
        self.assertEqual(resolve_db_paths(str(db_file)), expected)

    def test_xwechat_root_finds_multiple_accounts(self):
        from siwx.discover import validate_db_path
        root = self.tmp / "xwechat_files"
        for wxid in ("wxid_a", "wxid_b"):
            (root / wxid / "db_storage").mkdir(parents=True)
        d = validate_db_path(str(root))
        self.assertTrue(d["ok"])
        self.assertEqual(d["account_count"], 2)
        self.assertEqual({a["wxid"] for a in d["accounts"]}, {"wxid_a", "wxid_b"})


class TestLogsApi(_TempAppDirsCase):
    """/api/logs 条目是**混合形状**的：

    旧/文件日志 → [ts_ms, text]；结构化日志（siwx.logger）→ [ts_ms, level, module, text]。
    因此断言必须走统一的取文本逻辑，不能假定固定长度（插件加载等会在启动期
    就写入结构化日志，使结构化条目非空）。
    """

    @staticmethod
    def _texts(data):
        items = data.get("logs", []) if isinstance(data, dict) else (data or [])
        return [str(it[3] if len(it) >= 4 else it[1]) for it in items]

    def test_api_logs_includes_file_logger_messages(self):
        """日志页不能只看内存 ring；普通 logger 写入的文件日志也要显示。"""
        from siwx import server
        marker = f"unit-log-marker-{int(time.time() * 1000)}"
        server._siwx_logger.info(marker)
        for h in server._siwx_logger.handlers:
            try:
                h.flush()
            except Exception:
                pass
        data = server.app.test_client().get("/api/logs").get_json()
        self.assertTrue(any(marker in m for m in self._texts(data)),
                        "文件日志没有出现在 /api/logs")

    def test_404_is_not_logged_as_uncaught_error(self):
        from siwx import server
        before = len(server.app.test_client().get("/api/logs").get_json().get("logs", []))
        r = server.app.test_client().get("/__definitely_missing__")
        self.assertEqual(r.status_code, 404)
        data = server.app.test_client().get("/api/logs").get_json()
        lines = self._texts(data)
        self.assertFalse(any("__definitely_missing__" in m or "404 Not Found" in m
                             for m in lines[-20:]))
        self.assertGreaterEqual(len(lines), before)

    def test_task_exception_is_persisted_to_file_logs(self):
        from siwx import logging_setup, server
        marker = "unit-task-failure-marker"
        try:
            raise RuntimeError(marker)
        except Exception as e:
            server._siwx_logger.exception("任务执行失败: %s", e)
            logging_setup.flush_logs()
        data = server.app.test_client().get("/api/logs").get_json()
        self.assertTrue(any(marker in m for m in self._texts(data)),
                        "任务异常没有落盘到 /api/logs")

    def test_all_log_items_are_renderable(self):
        """混合形状下的健壮性：每条日志都能取出文本，且前端可安全渲染。"""
        from siwx import server, logger as _log
        _log.info("plugin", "unit-mixed-shape-marker")
        items = server.app.test_client().get("/api/logs").get_json()["logs"]
        self.assertTrue(items, "日志不应为空")
        texts = self._texts(items)
        self.assertTrue(all(isinstance(t, str) and t for t in texts),
                        "存在无法取文本的日志条目")
        self.assertTrue(any("unit-mixed-shape-marker" in t for t in texts))


class TestCliJson(unittest.TestCase):

    def test_json_flag_emits_parseable_json(self):
        import argparse
        from siwx import cli, extract
        old = extract.extract_all
        extract.extract_all = lambda **kw: [
            {"wxid": "wxid_x", "db_count": 1, "total_salts": 2, "verified": 2,
             "cached": 0, "duration_ms": 1, "salts": []}]
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli.cmd_keys_extract(
                    argparse.Namespace(json=True, no_cache=False))
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(buf.getvalue())[0]["wxid"], "wxid_x")
        finally:
            extract.extract_all = old

    def test_json_flag_returns_1_when_no_accounts(self):
        import argparse
        from siwx import cli, extract
        old = extract.extract_all
        extract.extract_all = lambda **kw: []
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli.cmd_keys_extract(
                    argparse.Namespace(json=True, no_cache=False))
            self.assertEqual(code, 1)
        finally:
            extract.extract_all = old

    def test_db_dir_is_forwarded_not_ignored(self):
        """--db-dir 必须透传给 extract_all（PR #27：此前被静默忽略，
        多账号机器无法把 LLDB 断点捕获窗口留给目标账号）。"""
        import argparse
        from siwx import cli, extract
        captured = {}
        old = extract.extract_all
        extract.extract_all = lambda **kw: captured.update(kw) or [
            {"wxid": "wxid_x", "db_count": 1, "total_salts": 1, "verified": 1,
             "cached": 0, "duration_ms": 1, "salts": []}]
        tmp = Path(tempfile.mkdtemp(prefix="siwx_dbdir_"))
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli.cmd_keys_extract(
                    argparse.Namespace(json=True, no_cache=False,
                                       db_dir=str(tmp)))
            self.assertEqual(code, 0)
            self.assertEqual(captured.get("dirs"),
                             [(extract.wxid_of(str(tmp)), str(tmp))])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            extract.extract_all = old

    def test_db_dir_missing_returns_1(self):
        import argparse
        from siwx import cli, extract
        old = extract.extract_all
        calls = []
        extract.extract_all = lambda **kw: calls.append(kw) or []
        try:
            code = cli.cmd_keys_extract(
                argparse.Namespace(json=True, no_cache=False,
                                   db_dir="Z:/definitely/not/here"))
            self.assertEqual(code, 1)
            self.assertEqual(calls, [], "无效目录不应进入提取流程")
        finally:
            extract.extract_all = old


class TestVersionSource(unittest.TestCase):

    def test_current_version_comes_from_package_init(self):
        from siwx import __version__
        from siwx.auto_update import current_version
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+")
        self.assertEqual(current_version(), __version__)

    def test_remote_version_uses_newest_source_and_bypasses_cache(self):
        from siwx import auto_update

        seen = []

        def fake_urlopen(req, timeout):
            seen.append(req)
            version = "5.0.0" if "gh.1s.fan" in req.full_url else "5.0.1"
            return io.BytesIO(json.dumps({"version": version}).encode("utf-8"))

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            remote = auto_update.fetch_remote_version()

        self.assertEqual(remote["version"], "5.0.1")
        self.assertEqual(len(seen), len(auto_update.VERSION_URLS))
        for req in seen:
            self.assertIn("_siwx_update=", req.full_url)
            self.assertEqual(req.get_header("Cache-control"), "no-cache")
            self.assertEqual(req.get_header("Pragma"), "no-cache")

    def test_update_check_response_is_not_cached(self):
        from flask import Flask
        from siwx import api_update

        app = Flask(__name__)
        app.register_blueprint(api_update.bp)
        remote = {"version": "5.0.1", "notes": "update"}
        with mock.patch.object(api_update, "has_update",
                               return_value=(True, remote, "5.0.0")):
            response = app.test_client().get("/api/update/check")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["has_update"])
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["Pragma"], "no-cache")


class TestAutoUpdateInstall(unittest.TestCase):
    """自动更新安装环节：跨盘安全、带版本号文件名、失败可回滚。

    背景：os.replace 不能跨盘（WinError 17），且旧逻辑硬编码替换
    stories-in-wx.exe——用户目录里往往是按版本号命名的多个 exe，
    根本没有这个名字的文件。
    """

    @staticmethod
    def _write(dir_path: Path, name: str, content: bytes) -> Path:
        p = dir_path / name
        p.write_bytes(content)
        return p

    def _patch_common(self, auto_update, paths, app_dir, running):
        return [
            mock.patch.object(paths, "app_root", return_value=app_dir),
            mock.patch.object(auto_update.sys, "executable", str(running)),
            mock.patch.object(auto_update, "_schedule_exit"),
        ]

    def test_target_exe_name_versioned_bumps_version(self):
        from siwx.auto_update import _target_exe_name
        self.assertEqual(
            _target_exe_name("stories-in-wx-v5.0.4-windows-x64.exe",
                             "5.0.4", "5.0.5"),
            "stories-in-wx-v5.0.5-windows-x64.exe")

    def test_target_exe_name_plain_name_kept_inplace(self):
        from siwx.auto_update import _target_exe_name
        self.assertEqual(
            _target_exe_name("stories-in-wx.exe", "5.0.4", "5.0.5"),
            "stories-in-wx.exe")

    def test_target_exe_name_ignores_unrelated_versions(self):
        from siwx.auto_update import _target_exe_name
        # 文件名里的版本号与当前版本不符（用户改过名）→ 就地替换
        self.assertEqual(
            _target_exe_name("stories-in-wx-v0.4.0-windows-x64.exe",
                             "5.0.4", "5.0.5"),
            "stories-in-wx-v0.4.0-windows-x64.exe")
        # 版本号子串不能误伤（v5.0.4 ≠ v5.0.45）
        self.assertEqual(
            _target_exe_name("stories-in-wx-v5.0.45.exe", "5.0.4", "5.0.5"),
            "stories-in-wx-v5.0.45.exe")

    def test_install_copy_verifies_content(self):
        from siwx import auto_update
        with tempfile.TemporaryDirectory() as td:
            src = self._write(Path(td), "src.exe", b"A" * 4096)
            dst = Path(td) / "sub" / "dst.exe"
            dst.parent.mkdir()
            # 临时目录模拟不了真跨盘，但 copyfile 路径与盘符布局无关
            auto_update._install_copy(src, dst)
            self.assertEqual(dst.read_bytes(), b"A" * 4096)

    def test_install_copy_bad_sha_leaves_no_residue(self):
        from siwx import auto_update
        with tempfile.TemporaryDirectory() as td:
            src = self._write(Path(td), "src.exe", b"DATA")
            dst = Path(td) / "dst.exe"
            with self.assertRaises(RuntimeError):
                auto_update._install_copy(src, dst, expected_sha="0" * 64)
            self.assertFalse(dst.exists())

    def test_replace_windows_exe_writes_versioned_target(self):
        """用户实际场景：目录里全是带版本号的 exe，正在运行 v5.0.4。"""
        from siwx import auto_update, paths
        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td)
            running = self._write(app_dir, "stories-in-wx-v5.0.4-windows-x64.exe", b"OLD")
            new_exe = self._write(app_dir, "downloaded.exe", b"NEW")
            launched = []
            patches = self._patch_common(auto_update, paths, app_dir, running)
            patches += [
                mock.patch.object(auto_update, "current_version",
                                  return_value="5.0.4"),
                mock.patch.object(auto_update.subprocess, "Popen",
                                  side_effect=lambda cmd, **kw: launched.append(cmd)),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                result = auto_update._replace_windows_exe(new_exe, "5.0.5")

            self.assertTrue(result["ok"], result)
            target = app_dir / "stories-in-wx-v5.0.5-windows-x64.exe"
            self.assertEqual(target.read_bytes(), b"NEW")
            # 正在运行的旧 exe 不被触碰
            self.assertEqual(running.read_bytes(), b"OLD")
            self.assertEqual(launched[0][0], str(target))

    def test_replace_windows_exe_inplace_success_keeps_backup(self):
        from siwx import auto_update, paths
        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td)
            running = self._write(app_dir, "stories-in-wx.exe", b"OLD")
            new_exe = self._write(app_dir, "downloaded.exe", b"NEW")
            good_sha = hashlib.sha256(b"NEW").hexdigest()
            launched = []
            patches = self._patch_common(auto_update, paths, app_dir, running)
            patches += [
                mock.patch.object(auto_update, "current_version",
                                  return_value="5.0.5"),
                mock.patch.object(auto_update.subprocess, "Popen",
                                  side_effect=lambda cmd, **kw: launched.append(cmd)),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                result = auto_update._replace_windows_exe(new_exe, "5.0.6", good_sha)

            self.assertTrue(result["ok"], result)
            self.assertEqual((app_dir / "stories-in-wx.exe").read_bytes(), b"NEW")
            self.assertTrue((app_dir / "stories-in-wx.backup.exe").exists())
            self.assertEqual(launched[0][0], str(app_dir / "stories-in-wx.exe"))

    def test_replace_windows_exe_inplace_rollback_on_failure(self):
        """复制失败必须把改名出去的旧 exe 改回来，不能把程序变砖。"""
        from siwx import auto_update, paths
        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td)
            running = self._write(app_dir, "stories-in-wx.exe", b"OLD")
            new_exe = self._write(app_dir, "downloaded.exe", b"NEW")
            bad_sha = hashlib.sha256(b"NOT-THIS").hexdigest()
            patches = self._patch_common(auto_update, paths, app_dir, running)
            patches += [
                mock.patch.object(auto_update, "current_version",
                                  return_value="5.0.5"),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                result = auto_update._replace_windows_exe(new_exe, "5.0.6", bad_sha)

            self.assertFalse(result["ok"])
            self.assertEqual(running.read_bytes(), b"OLD")
            self.assertFalse((app_dir / "stories-in-wx.backup.exe").exists())
            self.assertFalse((app_dir / "stories-in-wx.exe.new").exists())


class TestEnvInfo(unittest.TestCase):
    """环境信息采集（供 bug 报告粘贴）：字段齐全、用户名打码、不污染 stdout。"""

    def test_collect_has_fields_required_by_issue_template(self):
        from siwx import __version__
        from siwx import env_info

        info = env_info.collect(quiet=True)
        # 这几个字段对应 issue 模板里要求用户填写的内容
        for key in ("siwx 版本", "运行模式", "操作系统", "系统版本",
                    "系统架构", "Python", "数据目录", "密钥库"):
            self.assertIn(key, info, f"缺少字段: {key}")
        self.assertEqual(info["siwx 版本"], __version__)
        self.assertIn(info["运行模式"], ("打包产物", "源码运行"))
        # 所有值都必须是可直接粘贴的字符串
        for key, value in info.items():
            self.assertIsInstance(value, str, f"{key} 不是字符串")

    def test_collect_has_machine_readable_system_key(self):
        # 审计 E2：前端平台判定改读服务端（/api/settings/env → info.system），
        # 不再看 navigator.platform；取值域必须封闭，前端按成员判断
        from siwx import env_info

        info = env_info.collect(quiet=True)
        self.assertIn("system", info)
        self.assertIn(info["system"], ("windows", "darwin", "linux", "unknown"))

    def test_format_text_skips_machine_readable_system(self):
        # 审计 E2：system 只给前端消费，issue 粘贴文本由「操作系统」行承担，
        # format_text 跳过该键避免冗余
        from siwx import env_info

        text = env_info.format_text(quiet=True)
        self.assertNotIn("system:", text)
        self.assertIn("- 操作系统: ", text)

    def test_mask_path_hides_username_on_all_platforms(self):
        from siwx.env_info import mask_path

        cases = [
            (r"C:\Users\alice\AppData\Local\stories-in-wx", "alice"),
            ("/Users/bob/Library/Application Support/stories-in-wx", "bob"),
            ("/home/carol/.local/share/stories-in-wx", "carol"),
        ]
        for raw, user in cases:
            masked = mask_path(raw)
            self.assertNotIn(user, masked, f"用户名未打码: {masked}")
            self.assertIn("<user>", masked)

    def test_format_text_masks_current_user(self):
        from siwx import env_info

        text = env_info.format_text(quiet=True)
        self.assertIn("### 环境信息", text)
        self.assertIn(f"- siwx 版本: {env_info.__version__}", text)
        user = Path.home().name
        if user and user not in ("root",):
            self.assertNotIn(f"\\Users\\{user}", text, "Windows 用户名未打码")
            self.assertNotIn(f"/Users/{user}", text, "macOS 用户名未打码")
            self.assertNotIn(f"/home/{user}", text, "Linux 用户名未打码")

    def test_collect_quiet_writes_nothing_to_stdout(self):
        from siwx import env_info

        buf = io.StringIO()
        with redirect_stdout(buf):
            info = env_info.collect(quiet=True)
        self.assertEqual(buf.getvalue(), "", "quiet=True 仍向 stdout 输出了内容")
        self.assertTrue(info)

    def test_settings_env_api(self):
        from flask import Flask
        from siwx import __version__
        from siwx import api_settings

        app = Flask(__name__)
        app.register_blueprint(api_settings.bp)
        response = app.test_client().get("/api/settings/env")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertIn("info", data)
        self.assertIn("text", data)
        self.assertEqual(data["info"]["siwx 版本"], __version__)
        self.assertIn("### 环境信息", data["text"])
        # 接口返回的文本同样必须打码
        user = Path.home().name
        if user and user not in ("root",):
            self.assertNotIn(f"\\Users\\{user}", data["text"])
            self.assertNotIn(f"/Users/{user}", data["text"])

    def test_cli_doctor_prints_paste_block(self):
        import argparse
        from siwx import cli

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.cmd_doctor(argparse.Namespace())

        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertIn("### 环境信息", out)
        self.assertIn("- siwx 版本:", out)
        self.assertIn("可直接粘贴到 GitHub issue", out)


class TestLogLevelSwitchAffectsFileLog(_TempAppDirsCase):
    """P0 留存改造后的语义：detailed 埋点始终写 siwx.log（文件通道恒
    DEBUG），"先开 Debug 再复现"的范式废弃——偶发问题事后可在文件里找到
    当时记录。开关只控制环形缓冲/UI 展示（logger.get_level）。"""

    def test_file_channel_stays_debug_in_both_modes(self):
        import logging as stdlib_logging
        from siwx.server import app
        c = app.test_client()
        c.post("/api/logs/settings", json={"level": "detailed"})
        self.assertEqual(stdlib_logging.getLogger("siwx").level,
                         stdlib_logging.DEBUG)
        c.post("/api/logs/settings", json={"level": "rough"})
        # 关键回归点：ROUGH 模式文件通道仍是 DEBUG（此前这里断言 INFO，
        # P0 后该断言反向——若回到 INFO，detailed 落盘会被整体掐掉）
        self.assertEqual(stdlib_logging.getLogger("siwx").level,
                         stdlib_logging.DEBUG)

    def test_switch_still_controls_ring_level(self):
        from siwx import logger as _logger
        from siwx.server import app
        c = app.test_client()
        c.post("/api/logs/settings", json={"level": "detailed"})
        self.assertEqual(_logger.get_level(), _logger.LogLevel.DETAILED)
        c.post("/api/logs/settings", json={"level": "rough"})
        self.assertEqual(_logger.get_level(), _logger.LogLevel.ROUGH)


class TestUpdateChainHardening(unittest.TestCase):
    """S1：更新校验 fail-closed、下载/哈希域名白名单。"""

    def test_verify_sha256_empty_expected_fails_closed(self):
        from siwx.auto_update import _verify_sha256
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "x.bin"
            f.write_bytes(b"hello")
            self.assertFalse(_verify_sha256(f, ""))          # 空期望 → 拒绝
            self.assertFalse(_verify_sha256(f, "0" * 64))    # 哈希不匹配 → 拒绝

    def test_proxy_domain_rejected_for_sha_and_assets(self):
        """P1-4：第三方反代 raw.gh.1s.fan 只用于版本号发现，出现在哈希或
        产物位置一律拒绝——代理投毒无法伪造可执行的更新内容。"""
        from siwx import auto_update
        proxy_sum = "https://raw.gh.1s.fan/ImUpXuu/SIWX/main/SHA256SUMS.txt"
        proxy_asset = "https://raw.gh.1s.fan/ImUpXuu/SIWX/main/x.exe"
        # 版本号发现仍保留反代（加速/可达性），仅限 version.json 位置
        self.assertIn("raw.gh.1s.fan", " ".join(auto_update.VERSION_URLS))
        self.assertNotIn("raw.gh.1s.fan", auto_update._ALLOWED_UPDATE_HOSTS)
        self.assertFalse(auto_update._manifest_url_allowed(proxy_sum))
        self.assertFalse(auto_update._manifest_url_allowed(proxy_asset))
        self.assertEqual(auto_update._get_asset_sha(
            {"version": "9.9.9", "sha256": proxy_sum}, "windows"), "")
        urls = auto_update._asset_urls(
            {"version": "9.9.9", "assets": {"windows": proxy_asset}}, "windows")
        self.assertEqual(len(urls), 1)  # 代理产物被剔除，只剩权威源兜底
        self.assertIn("github.com", urls[0])
        # 投毒 manifest 整体不通过下载/哈希地址检查（版本来源会被忽略）
        self.assertFalse(auto_update._manifest_download_urls_ok(
            {"version": "9.9.9", "sha256": proxy_sum}))

    def test_manifest_url_requires_https(self):
        """P2-4：明文 http 的 manifest URL 一律拒绝，防中间人整体替换。"""
        from siwx import auto_update
        for bad in (
            "http://github.com/ImUpXuu/SIWX/releases/download/v5.0.6/x.exe",
            "http://raw.githubusercontent.com/ImUpXuu/SIWX/main/SHA256SUMS.txt",
            "http://evil.com/x.exe",
        ):
            self.assertFalse(auto_update._manifest_url_allowed(bad), bad)

    def test_objects_githubusercontent_not_whitelisted(self):
        """P2-5：objects 域托管任意公开仓库 release 资产的签名 URL，攻击者
        用自己恶意仓库即可获得合法 URL，不得进白名单。github.com release
        直链 302 到该域由 urllib 自动跟随，无需显式放行。"""
        from siwx import auto_update
        self.assertNotIn("objects.githubusercontent.com",
                         auto_update._ALLOWED_UPDATE_HOSTS)
        self.assertFalse(auto_update._manifest_url_allowed(
            "https://objects.githubusercontent.com/s3-signed/x.exe"))
        self.assertEqual(auto_update._get_asset_sha(
            {"version": "9.9.9",
             "sha256": "https://objects.githubusercontent.com/s3-signed/SUMS"},
            "windows"), "")


class TestDetailedRetention(unittest.TestCase):
    """P0 回归：detailed 不再随 ROUGH 开关整体丢弃。

    - ROUGH 模式：detailed 进 _FILE_LOG（导出可见）但进不了 siwx.log 文件
      ——文件通道由 loglevel.apply 恒置 DEBUG 保证，此处不重复断言；
    - ring=False：逐条高频埋点只绕环形缓冲，不绕文件缓冲。"""

    def test_rough_mode_detailed_still_in_file_log(self):
        from siwx import logger as _logger
        _logger.set_level(_logger.LogLevel.ROUGH)
        before = len(_logger._FILE_LOG)
        _logger.detailed("test", "P0 留存断言标记 abc123")
        self.assertEqual(len(_logger._FILE_LOG), before + 1,
                         "ROUGH 模式 detailed 也必须进 _FILE_LOG（留存语义）")

    def test_ring_false_skips_ring_but_keeps_file_log(self):
        from siwx import logger as _logger
        _logger.set_level(_logger.LogLevel.DETAILED)
        ring_before = len(_logger._LOG_RING)
        file_before = len(_logger._FILE_LOG)
        _logger.detailed("test", "ring=False 断言标记", ring=False)
        self.assertEqual(len(_logger._LOG_RING), ring_before,
                         "ring=False 不得进环形缓冲")
        self.assertEqual(len(_logger._FILE_LOG), file_before + 1,
                         "ring=False 必须仍进文件缓冲")


class TestNullConfigHardening(TempRootCase):
    """手改 mcp_config.json 把 "tools" 写成 null 时，`.get("tools", {})`
    拿到的是 None（键存在值为 null，默认值不生效）→ 每一次 MCP 工具调用
    与 /api/mcp/info 都会 AttributeError。加固后必须正常降级。"""

    def _write_null_tools_config(self):
        import json as _json
        from siwx import mcp_server
        p = mcp_server.config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_json.dumps({"tools": None}), encoding="utf-8")

    def test_tool_enabled_with_null_tools(self):
        from siwx import mcp_server
        self._write_null_tools_config()
        self.assertTrue(mcp_server.tool_enabled("get_status"))

    def test_mcp_info_endpoint_with_null_tools(self):
        from siwx.server import app
        self._write_null_tools_config()
        c = app.test_client()
        r = c.get("/api/mcp/info")
        self.assertEqual(r.status_code, 200)
        self.assertIn("tools", r.get_json())


if __name__ == "__main__":
    unittest.main(verbosity=2)
