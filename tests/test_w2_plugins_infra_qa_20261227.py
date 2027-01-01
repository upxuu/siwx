"""Wave 2-3 插件系统 / 基础设施 / 工程门禁回归（全部离线、合成数据）。

覆盖：
- 隐私扫描：无结尾换行标记行号、新增二进制提醒；
- 静默 except：`except: ...`、显式 noqa、语法错误文件；
- 版本门禁：动态读取 common.js UI_VERSION、app_factory 硬编码版本检查；
- 插件加载器：并发锁重置清空、KeyboardInterrupt 放行、包插件无 pages 不回退源码；
- 插件契约：_is_duplicate 仅页面校验内置名、requires/api_version 类型、逐条隔离、
  不原地修改 PLUGIN 字典；
- 配置锁：apply_update 全程持锁；
- 注册表：装饰器拿 target 拷贝、stuck 告警节流；
- 条件求值：非 dict 失败关闭、嵌套深度限制、账号扫描短 TTL 缓存；
- API：静态资源白名单、POST 非 dict 400、主题函数异常不 500；
- 基础设施：atomic_write_json fsync + PermissionError 重试、相对 SIWX_ROOT、
  logs_dir、正反斜杠用户名打码、quiet 线程隔离；
- CLI：--help / --json 的 stdout 不被插件加载日志污染；
- TUI：断管/关闭 stdout 容错、run_live_status stop_event 优雅退出。
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests._base import IsolatedRootCase

ROOT = Path(__file__).resolve().parent.parent


def _load_script(name: str):
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"w2_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeModule:
    """契约解析用的轻量模块替身（不依赖 Flask）。"""

    def __init__(self, source="dir:/tmp/fake_plugin.py", **fns):
        self.__siwx_source__ = source
        self.__siwx_pages_dir__ = ""
        for k, v in fns.items():
            if k.startswith("__") and k.endswith("__"):
                continue
            setattr(self, k, v)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


class PluginInfraCase(IsolatedRootCase):
    """隔离插件目录 + 清空全局注册表/条件缓存。"""

    def setUp(self):
        super().setUp()
        os.environ.pop("SIWX_NO_PLUGINS", None)
        from siwx.plugins import conditions, loader, registry
        conditions.clear_cache()
        loader._reset_registry_state(registry)
        self.plugins_dir = Path(os.environ["SIWX_DATA_DIR"]) / "plugins"
        self.plugins_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        for name in [n for n in sys.modules if n.startswith("siwx_plugin_")]:
            sys.modules.pop(name, None)
        try:
            from siwx.plugins import conditions
            conditions.clear_cache()
        except Exception:
            pass
        super().tearDown()


# --- 1. privacy / scripts / gates ---

class TestPrivacyAndGates(unittest.TestCase):

    def test_redaction_comment_has_no_email_literal(self):
        text = (ROOT / "siwx" / "redaction.py").read_text(encoding="utf-8")
        self.assertNotIn("local@domain", text)
        from siwx import redaction
        line = [ln for ln in text.splitlines() if "个人邮箱" in ln][0]
        self.assertIsNone(redaction.EMAIL_RE.search(line))

    def test_privacy_scan_no_newline_marker_does_not_shift_lines(self):
        mod = _load_script("privacy_scan")
        diff = "\n".join([
            "+++ b/foo.txt",
            "@@ -1 +1 @@",
            "-old",
            "+new",
            "\\ No newline at end of file",
            "@@ -5 +6 @@",
            "-old2",
            "+new2",
        ])
        got = list(mod._iter_added_lines(diff))
        self.assertEqual(got, [("foo.txt", 1, "new"), ("foo.txt", 6, "new2")])

    def test_privacy_scan_warns_on_added_binary(self):
        mod = _load_script("privacy_scan")
        diff = "\n".join([
            "diff --git a/pics/demo.png b/pics/demo.png",
            "new file mode 100644",
            "index 0000000..1111111",
            "Binary files /dev/null and b/pics/demo.png differ",
        ])
        self.assertEqual(mod._binary_new_files(diff), ["pics/demo.png"])
        out = io.StringIO()
        with mock.patch.object(mod, "_git", return_value=diff), \
                mock.patch.object(sys, "argv",
                                  ["privacy_scan.py", "--range", "HEAD..HEAD"]), \
                contextlib.redirect_stdout(out):
            rc = mod.main()
        self.assertEqual(rc, 0)
        self.assertIn("pics/demo.png", out.getvalue())

    def test_silent_excepts_ellipsis_noqa_and_syntax(self):
        mod = _load_script("check_silent_excepts")
        with tempfile.TemporaryDirectory(prefix="siwx_w2_") as td:
            d = Path(td)
            ell = _write(d / "ell.py", """
                try:
                    x()
                except Exception:
                    ...
            """)
            self.assertEqual(mod.scan_file(ell), [4])

            noqa = _write(d / "noqa.py", """
                try:
                    x()
                except Exception: pass  # noqa: silent-except
            """)
            self.assertEqual(mod.scan_file(noqa), [])

            bad = _write(d / "bad.py", "def broken(:\n    pass\n")
            errors = []
            self.assertEqual(mod.scan_file(bad, errors=errors), [])
            self.assertEqual(len(errors), 1)
            with self.assertRaises(SyntaxError):
                mod.scan_file(bad)

    def test_version_consistency_dynamic_ui_version_and_factory(self):
        mod = _load_script("check_version_consistency")
        with tempfile.TemporaryDirectory(prefix="siwx_w2_ver_") as td:
            root = Path(td)
            _write(root / "siwx" / "__init__.py", '__version__ = "9.8.7"\n')
            _write(root / "README.md", "badge/version-9.8.7-x\n")
            _write(root / "docs" / "README.md", "> **版本**: v9.8.7\n")
            _write(root / "version.json", '{"version": "9.8.7"}\n')
            _write(root / "siwx" / "ui" / "common.js",
                   "const UI_VERSION = '2099123101';\n")
            _write(root / "siwx" / "ui" / "index.html",
                   '<script src="/app.js?v=2099123101"></script>\n')
            factory = root / "siwx" / "app_factory.py"
            _write(factory, "UI_DIR = None\n")
            with mock.patch.object(mod, "ROOT", root):
                versions = mod.collect()
                self.assertEqual(set(versions.values()), {"9.8.7"})
                ui, errs = mod.check_ui_version()
                self.assertEqual(ui, "2099123101")
                self.assertEqual(errs, [])
                self.assertEqual(mod.check_app_factory_version(ui), [])

                _write(factory, 'V = "9.8.7"\nSTAMP = "2099123101"\n')
                ferrs = mod.check_app_factory_version(ui)
                self.assertTrue(any("硬编码版本号" in e for e in ferrs))
                self.assertTrue(any("硬编码 UI_VERSION" in e for e in ferrs))

                _write(factory,
                       'from siwx import __version__ as _ver\n'
                       'TEXT = re.sub(r"\\?v=\\d+", _ver, src)\n')
                ferrs2 = mod.check_app_factory_version(ui)
                self.assertTrue(any("?v=" in e for e in ferrs2))

    def test_generate_version_json_uses_authoritative_scripts_url(self):
        mod = _load_script("generate_version_json")
        data = mod.build_version_json("", "Example/Repo")
        us = data["update_scripts"]
        self.assertTrue(us["windows"].startswith(
            "https://raw.githubusercontent.com/Example/Repo/main/"))
        self.assertTrue(us["macos"].startswith(
            "https://raw.githubusercontent.com/Example/Repo/main/"))
        self.assertNotIn("gh.1s.fan", json.dumps(data))


# --- 2. plugin loader / contract / config / registry / conditions ---

class TestPluginLoaderAndContract(PluginInfraCase):

    def test_reset_clears_namespaces_metas_report_and_modules(self):
        from siwx.plugins import loader
        from siwx.plugins.registry import registry
        _write(self.plugins_dir / "p1.py", """
            PLUGIN = {"name": "p1", "version": "1.0",
                      "settings": [{"key": "k", "type": "str", "default": "v"}]}
        """)
        rep = loader.load_all(reset=True)
        self.assertTrue(rep.has("p1"))
        self.assertIn("p1", registry.metas)
        self.assertEqual(len(registry.plugin_settings("p1")), 1)
        self.assertTrue(any(n.startswith("siwx_plugin_")
                            for n in sys.modules))
        (self.plugins_dir / "p1.py").unlink()
        rep2 = loader.load_all(reset=True)
        self.assertEqual(registry.metas, {})
        self.assertEqual(len(registry.plugin_settings()), 0)
        self.assertEqual(rep2.statuses, [])
        self.assertFalse(any(n.startswith("siwx_plugin_")
                             for n in sys.modules))

    def test_package_without_pages_does_not_expose_source_dir(self):
        from siwx.plugins import loader
        from siwx.plugins.registry import registry
        pkg = self.plugins_dir / "pkgplug"
        _write(pkg / "__init__.py", """
            PLUGIN = {"name": "pkgplug", "version": "1.0",
                      "pages": [{"name": "p", "title": "P"}]}
        """)
        self.assertEqual(loader._pages_dir_for("pkg", "pkgplug", pkg), "")
        loader.load_all(reset=True)
        page = registry.pages.get("p")
        self.assertIsNotNone(page)
        self.assertEqual(page.pages_dir, "")
        self.assertIsNone(loader.plugin_ui_dir("pkgplug"))

    def test_keyboard_interrupt_is_not_swallowed(self):
        from siwx.plugins import loader
        _write(self.plugins_dir / "kb.py", 'raise KeyboardInterrupt("stop")\n')
        with self.assertRaises(KeyboardInterrupt):
            loader.load_all(reset=True)

    def test_contract_builtin_names_only_protect_pages(self):
        from siwx.plugins import contract
        from siwx.plugins.registry import registry
        counts = contract.register_plugin(
            FakeModule(h=lambda a: 0), registry,
            {"name": "mix",
             "pages": [{"name": "chat", "title": "bad"},
                       {"name": "good", "title": "ok"}],
             "cli": [{"name": "export", "handler": "h"}],
             "mcp_tools": [{"name": "chat", "handler": "h"}]})
        self.assertEqual(counts.get("pages"), 1)
        self.assertEqual(counts.get("cli_commands"), 1)
        self.assertEqual(counts.get("mcp_tools"), 1)
        self.assertIsNone(registry.pages.get("chat"))
        self.assertIsNotNone(registry.pages.get("good"))

    def test_meta_validates_requires_and_api_version_types(self):
        from siwx.plugins import contract
        meta = contract.meta_from_dict(
            {"name": "x", "requires": "pyyaml", "api_version": "bad"})
        self.assertEqual(meta.requires, [])
        self.assertEqual(meta.api_version, 1)
        meta2 = contract.meta_from_dict(
            {"name": "y", "requires": [123, "foo>=1"], "api_version": True})
        self.assertEqual(meta2.requires, ["foo>=1"])
        self.assertEqual(meta2.api_version, 1)
        meta3 = contract.meta_from_dict({"name": "z", "api_version": 2})
        self.assertEqual(meta3.api_version, 2)

    def test_builders_isolate_bad_entries_and_keep_plugin_dict_untouched(self):
        from siwx.plugins import contract
        from siwx.plugins.registry import registry

        def fn(m, c):
            return {}

        data = {
            "name": "iso",
            "pages": [{"name": "bad", "order": "oops"},
                      {"name": "good", "title": "ok"}],
            "renderers": [{"local_types": ["x"], "render": "fn"},
                          {"local_types": [1], "render": "fn"}],
            "settings": [{"key": "bad", "choices": 123},
                         {"key": "ok", "type": "str"}],
        }
        snapshot = json.loads(json.dumps(data))
        counts = contract.register_plugin(FakeModule(fn=fn), registry, data)
        self.assertEqual(data, snapshot)
        self.assertNotIn("pages_dir", data["pages"][1])
        self.assertEqual(counts.get("pages"), 1)
        self.assertEqual(counts.get("renderers"), 1)
        self.assertEqual(counts.get("settings"), 1)
        self.assertIsNotNone(registry.pages.get("good"))
        self.assertIsNone(registry.pages.get("bad"))
        self.assertEqual(registry.renderers.items[0].local_types, [1])

    def test_apply_update_runs_entire_flow_under_plugin_lock(self):
        from siwx.plugins import config as pcfg
        schema = [{"key": "n", "type": "int", "default": 1, "min": 0}]
        lock = pcfg._lock_for(pcfg._safe_plugin_name("race"))
        seen = []
        original = pcfg.load_raw

        def spy(plugin):
            seen.append(lock.locked())
            return original(plugin)

        with mock.patch.object(pcfg, "load_raw", side_effect=spy):
            out = pcfg.apply_update("race", schema, {"n": 7})
        self.assertEqual(seen, [True])
        self.assertEqual(out["n"], 7)
        self.assertTrue(pcfg.config_path("race").is_file())

    def test_decorator_receives_target_copy_and_stuck_warn_throttled(self):
        from siwx.plugins.registry import Decorator, DecoratorNS

        def dec(target, ctx):
            target["injected"] = 1
            return {"patched": True}

        ns = DecoratorNS()
        ns.add(Decorator(decorate=dec, name="d", timeout_ms=500))
        original = {"a": 1}
        out = ns.apply(original, {})
        self.assertTrue(out["patched"])
        self.assertNotIn("injected", original)

        reg_mod = importlib.import_module("siwx.plugins.registry")
        ns2 = DecoratorNS()
        ns2.add(Decorator(decorate=lambda t, c: {}, name="d2"))
        ns2._stuck = {object() for _ in range(ns2._MAX_STUCK)}
        with mock.patch.object(reg_mod.log, "warn") as warn:
            ns2.apply({"a": 1}, {})
            first = warn.call_count
            ns2.apply({"a": 2}, {})
            second = warn.call_count
        self.assertEqual(first, 1)
        self.assertEqual(second, 1)

    def test_conditions_fail_closed_depth_limit_and_account_cache(self):
        from siwx import paths
        from siwx.plugins import conditions
        ctx = conditions.ConditionContext(decrypted_accounts=[], version="5.0.0")
        self.assertTrue(conditions.evaluate({}, ctx))
        self.assertTrue(conditions.evaluate(None, ctx))
        self.assertFalse(conditions.evaluate("bad", ctx))
        self.assertFalse(conditions.evaluate(123, ctx))

        cond = {"min_version": "0"}
        for _ in range(12):
            cond = {"any_of": [cond]}
        self.assertFalse(conditions.evaluate(cond, ctx))
        shallow = {"any_of": [{"any_of": [{"min_version": "0"}]}]}
        self.assertTrue(conditions.evaluate(shallow, ctx))

        acc1 = paths.out_root() / "wxid_example_01"
        (acc1 / "message").mkdir(parents=True, exist_ok=True)
        with mock.patch("siwx.discover.find_wechat_pids", return_value=[]), \
                mock.patch.object(conditions, "_CACHE_TTL", 60.0):
            conditions.clear_cache()
            first = conditions.ConditionContext.build({})
            self.assertIn("wxid_example_01", first.decrypted_accounts)
            acc2 = paths.out_root() / "wxid_example_02"
            (acc2 / "message").mkdir(parents=True, exist_ok=True)
            cached = conditions.ConditionContext.build({})
            self.assertNotIn("wxid_example_02", cached.decrypted_accounts)
            conditions.clear_cache()
            fresh = conditions.ConditionContext.build({})
            self.assertIn("wxid_example_02", fresh.decrypted_accounts)


# --- 3. plugins API hardening ---

class TestPluginsApiHardening(PluginInfraCase):

    def _client(self):
        from flask import Flask
        from siwx import api_plugins
        app = Flask(__name__)
        app.register_blueprint(api_plugins.bp)
        return app.test_client()

    def test_asset_whitelist_rejects_source_dotfiles_and_pycache(self):
        from siwx.plugins import contract
        from siwx.plugins.registry import registry
        assets = self.tmp / "plug_assets"
        _write(assets / "index.html", "<div>ok</div>")
        _write(assets / "app.js", "console.log(1);")
        _write(assets / "secret.py", "KEY = 'x'")
        _write(assets / ".hidden.js", "hidden")
        _write(assets / "__pycache__" / "x.js", "cache")
        _write(assets / "sub" / "data.json", "{}")
        contract.register_plugin(FakeModule(), registry, {
            "name": "plugx",
            "pages": [{"name": "pg", "title": "P",
                       "pages_dir": str(assets)}]})
        registry._loaded = True
        client = self._client()
        self.assertEqual(
            client.get("/api/plugins/assets/plugx/index.html").status_code, 200)
        self.assertEqual(
            client.get("/api/plugins/assets/plugx/app.js").status_code, 200)
        self.assertEqual(
            client.get("/api/plugins/assets/plugx/sub/data.json").status_code, 200)
        for bad in ("secret.py", ".hidden.js", "__pycache__/x.js"):
            r = client.get(f"/api/plugins/assets/plugx/{bad}")
            self.assertEqual(r.status_code, 404, bad)

    def test_post_settings_non_dict_body_returns_400(self):
        from siwx.plugins import contract
        from siwx.plugins.registry import registry
        contract.register_plugin(FakeModule(), registry, {
            "name": "cfg", "settings": [{"key": "k", "type": "str"}]})
        registry._loaded = True
        client = self._client()
        for body in (["not", "a", "dict"], "str", 123):
            r = client.post("/api/plugins/settings", json=body)
            self.assertEqual(r.status_code, 400, body)

    def test_theme_fn_exception_does_not_500(self):
        from siwx.plugins import contract
        from siwx.plugins.registry import registry

        def boom():
            raise RuntimeError("boom")

        contract.register_plugin(FakeModule(boom=boom, goodcss=lambda: ":root{}"),
                                 registry, {
            "name": "themep",
            "themes": [{"name": "bad", "css": "boom"},
                       {"name": "good", "css": "goodcss"}]})
        registry._loaded = True
        r = self._client().get("/api/plugins/themes")
        self.assertEqual(r.status_code, 200)
        by_name = {t["name"]: t for t in r.get_json()["themes"]}
        self.assertIsNone(by_name["bad"]["inline"])
        self.assertEqual(by_name["good"]["inline"], ":root{}")


# --- 4. paths / env_info / cli / tui ---

class TestInfraPathsEnv(IsolatedRootCase):

    def test_atomic_write_json_fsync_and_permission_retry(self):
        from siwx import paths
        target = self.tmp / "cfg" / "a.json"
        with mock.patch.object(paths.os, "fsync", wraps=os.fsync) as spy:
            paths.atomic_write_json(target, {"ok": 1})
        spy.assert_called_once()
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                         {"ok": 1})

        real_replace = os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] == 1:
                raise PermissionError("busy")
            return real_replace(src, dst)

        target2 = self.tmp / "cfg" / "b.json"
        with mock.patch.object(paths.os, "replace", side_effect=flaky):
            paths.atomic_write_json(target2, {"ok": 2})
        self.assertEqual(calls["n"], 2)
        self.assertEqual(json.loads(target2.read_text(encoding="utf-8")),
                         {"ok": 2})
        self.assertEqual(list(target2.parent.glob("*.tmp")), [])

    def test_relative_siwx_root_is_resolved_absolute(self):
        from siwx import paths
        relroot = self.tmp / "rel_root"
        relroot.mkdir()
        old_cwd = os.getcwd()
        try:
            os.chdir(self.tmp)
            os.environ["SIWX_ROOT"] = "rel_root"
            root = paths.app_root()
        finally:
            os.chdir(old_cwd)
            os.environ["SIWX_ROOT"] = str(self.tmp)
        self.assertTrue(root.is_absolute())
        self.assertEqual(root, relroot.resolve())

    def test_env_info_mask_path_and_logs_dir(self):
        from siwx import env_info, paths
        masked = env_info.mask_path(r"C:\Users\user_a\AppData\x")
        self.assertNotIn("user_a", masked)
        self.assertIn("<user>", masked)
        for raw in ("C:/Users/user_a/AppData/x", "/Users/user_a/x",
                    "/home/user_a/x", r"D:\Users\user_a"):
            out = env_info.mask_path(raw)
            self.assertNotIn("user_a", out, raw)
            self.assertIn("<user>", out, raw)
        target = self.tmp / "custom_logs"
        with mock.patch("siwx.paths.logs_dir", return_value=target):
            info = env_info.collect(quiet=True)
        self.assertEqual(info["日志目录"], env_info.mask_path(str(target)))
        self.assertEqual(info["日志目录"], env_info.mask_path(str(target)))
        self.assertEqual(paths.app_root(), self.tmp.resolve())

    def test_env_info_quiet_capture_is_thread_local(self):
        from siwx import env_info
        entered = threading.Event()
        release = threading.Event()
        results = {}

        def worker():
            try:
                with env_info._thread_quiet_stdout() as buf:
                    print("HIDDEN_THREAD_OUTPUT")
                    entered.set()
                    release.wait(2)
                results["buf"] = buf.getvalue()
            except Exception as e:  # noqa: BLE001 测试线程收集错误
                results["err"] = e

        main_buf = io.StringIO()
        with contextlib.redirect_stdout(main_buf):
            t = threading.Thread(target=worker)
            t.start()
            try:
                self.assertTrue(entered.wait(2))
                print("VISIBLE_MAIN_OUTPUT")
            finally:
                release.set()
                t.join(5)
        self.assertNotIn("err", results, results.get("err"))
        self.assertIn("HIDDEN_THREAD_OUTPUT", results["buf"])
        visible = main_buf.getvalue()
        self.assertIn("VISIBLE_MAIN_OUTPUT", visible)
        self.assertNotIn("HIDDEN_THREAD_OUTPUT", visible)


class TestCliPluginIsolation(PluginInfraCase):

    def _write_noisy_plugin(self):
        _write(self.plugins_dir / "noisy.py", """
            print("W2_PLUGIN_IMPORT_NOISE")
            PLUGIN = {"name": "noisy", "version": "1.0",
                      "cli": [{"name": "noisy-cmd", "handler": "run"}]}
            def run(args):
                return 0
        """)

    def test_help_and_json_stdout_not_polluted_by_plugin_load(self):
        from siwx import cli
        from siwx.plugins import loader, registry
        self._write_noisy_plugin()

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["siwx", "--help"]), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                cli.main()
        self.assertEqual(cm.exception.code, 0)
        self.assertNotIn("W2_PLUGIN_IMPORT_NOISE", out.getvalue())
        self.assertIn("usage:", out.getvalue().lower())

        loader._reset_registry_state(registry)
        out2, err2 = io.StringIO(), io.StringIO()
        with mock.patch.object(
                sys, "argv",
                ["siwx", "keys", "extract", "--json",
                 "--db-dir", str(self.tmp / "no_such_dir")]), \
                contextlib.redirect_stdout(out2), \
                contextlib.redirect_stderr(err2):
            rc = cli.main()
        self.assertEqual(rc, 1)
        self.assertNotIn("W2_PLUGIN_IMPORT_NOISE", out2.getvalue())
        self.assertEqual(out2.getvalue().strip(), "")
        self.assertIn("W2_PLUGIN_IMPORT_NOISE", err2.getvalue())


class TestTuiHardening(unittest.TestCase):

    def test_print_and_step_tolerate_broken_pipe_and_closed_stream(self):
        from rich.console import Console
        from siwx import tui

        attempts = []

        class BrokenOut(io.StringIO):
            encoding = "utf-8"

            def isatty(self):
                return False

            def write(self, s):
                attempts.append(s)
                raise BrokenPipeError("closed pipe")

        real = tui.console
        try:
            tui.console = Console(file=BrokenOut(), theme=tui.THEME)
            tui.print_line("hello")
            tui.step("title")
        finally:
            tui.console = real
        self.assertGreaterEqual(len(attempts), 2)

        closed = io.StringIO()
        closed.close()
        try:
            tui.console = Console(file=closed, theme=tui.THEME)
            tui.print_line("hello")
            tui.step("title")
        finally:
            tui.console = real
            closed.close()
        self.assertTrue(closed.closed)

    def test_run_live_status_supports_stop_event_and_broken_stdout(self):
        from siwx import tui

        class Sink:
            encoding = "utf-8"

            def isatty(self):
                return False

            def write(self, s):
                return len(s)

            def flush(self):
                pass

        class BrokenOut:
            encoding = "utf-8"

            def isatty(self):
                return False

            def write(self, s):
                raise BrokenPipeError("pipe closed")

            def flush(self):
                pass

        for sink in (Sink(), BrokenOut()):
            stop = threading.Event()
            started = threading.Event()
            with mock.patch.object(sys, "stdout", sink):
                t = threading.Thread(
                    target=tui.run_live_status,
                    args=(lambda: {"url": "http://127.0.0.1"},
                          lambda: started.set()),
                    kwargs={"stop_event": stop},
                    daemon=True)
                t.start()
                self.assertTrue(started.wait(2))
                time.sleep(0.1)
                stop.set()
                t.join(3)
            self.assertFalse(t.is_alive())
