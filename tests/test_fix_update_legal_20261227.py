"""Wave 1-1 安全修复回归：auto_update / legal 更新链加固 + 更新脚本静态检查。

全部离线（网络层用替身），不访问外部服务。
覆盖：URL 规范化拒绝 .. / 编码点段 / userinfo / 非 443 端口、重定向逐跳白名单与
禁止 https->http 降级、镜像自签 SHA 隔离、run_update 并发单飞与临时目录清理、
legal 非 dict state 安全返回与恶意 version 拒绝、脚本移除第三方镜像与元字符校验。
"""
import hashlib
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from tests._base import IsolatedRootCase

ROOT = Path(__file__).resolve().parent.parent
WIN_BAT = ROOT / "scripts" / "update_win.bat"
MAC_SH = ROOT / "scripts" / "update_mac.sh"

GOOD_RAW = ("https://raw.githubusercontent.com/ImUpXuu/SIWX/main/"
            "SHA256SUMS.txt")
GOOD_REL = ("https://github.com/ImUpXuu/SIWX/releases/download/"
            "v5.4.1/stories-in-wx-v5.4.1-windows-x64.exe")
GOOD_TEXT_URL = ("https://raw.githubusercontent.com/ImUpXuu/SIWX/main/"
                 "siwx/ui/pages/disclaimer.html")


class TestManifestUrlHardening(unittest.TestCase):

    def setUp(self):
        from siwx import auto_update
        self.au = auto_update

    def test_good_authoritative_urls_allowed(self):
        for good in (
            GOOD_RAW,
            GOOD_REL,
            "https://github.com:443/ImUpXuu/SIWX/releases/download/v5.4.1/x.exe",
            "https://raw.githubusercontent.com:443/ImUpXuu/SIWX/main/x.txt",
        ):
            self.assertTrue(self.au._manifest_url_allowed(good), good)

    def test_traversal_and_encoded_paths_rejected(self):
        bad = (
            "https://github.com/ImUpXuu/SIWX/releases/../Other/evil.exe",
            "https://github.com/ImUpXuu/SIWX/releases/./evil.exe",
            "https://github.com/ImUpXuu/SIWX/releases/%2e%2e/Other/evil.exe",
            "https://github.com/ImUpXuu/SIWX/releases/%2E%2E/Other/evil.exe",
            "https://github.com/ImUpXuu/SIWX/releases/%2fOther/evil.exe",
            "https://github.com/ImUpXuu/SIWX/releases/%5cOther/evil.exe",
            "https://github.com/ImUpXuu/SIWX/releases/..%5cOther/evil.exe",
            "https://github.com/ImUpXuu/SIWX/releases//evil.exe",
            "https://github.com/ImUpXuu/SIWX/releases/%252e%252e/evil.exe",
            "https://raw.githubusercontent.com/ImUpXuu/SIWX/../Other/x.txt",
            "https://raw.githubusercontent.com/ImUpXuu/SIWX/main/./x.txt",
            "https://raw.githubusercontent.com/ImUpXuu/SIWX%2fOther/x.txt",
            "https://github.com/ImUpXuu/SIWX/releases\\..\\Other\\evil.exe",
        )
        for u in bad:
            self.assertFalse(self.au._manifest_url_allowed(u), u)

    def test_userinfo_port_scheme_and_mirror_rejected(self):
        bad = (
            "https://" + "user" + ":" + "pass@" + "github.com/ImUpXuu/SIWX/releases/download/v5/x.exe",
            "https://" + "user@" + "raw.githubusercontent.com/ImUpXuu/SIWX/main/x.txt",
            "https://github.com:8443/ImUpXuu/SIWX/releases/download/v5/x.exe",
            "https://raw.githubusercontent.com:444/ImUpXuu/SIWX/main/x.txt",
            "http://github.com/ImUpXuu/SIWX/releases/download/v5/x.exe",
            "http://raw.githubusercontent.com/ImUpXuu/SIWX/main/x.txt",
            "https://raw.gh.1s.fan/ImUpXuu/SIWX/main/SHA256SUMS.txt",
            "https://raw.gh.1s.fan/ImUpXuu/SIWX/main/x.exe",
            "https://github.com/attacker/SIWX/releases/download/v5/x.exe",
            "https://raw.githubusercontent.com/Other/SIWX/main/x.txt",
            "",
            "not-a-url",
        )
        for u in bad:
            self.assertFalse(self.au._manifest_url_allowed(u), u)

    def test_manifest_download_urls_ok_requires_dict_assets(self):
        self.assertFalse(self.au._manifest_download_urls_ok(
            {"version": "9.9.9", "assets": ["https://github.com/x"]}))
        self.assertFalse(self.au._manifest_download_urls_ok(
            {"version": "9.9.9", "assets": "https://github.com/x"}))
        self.assertTrue(self.au._manifest_download_urls_ok(
            {"version": "9.9.9", "assets": {"windows": GOOD_REL},
             "sha256": GOOD_RAW}))


class TestMirrorShaIsolation(unittest.TestCase):

    def setUp(self):
        from siwx import auto_update
        self.au = auto_update

    def test_mirror_sha_and_assets_never_trusted(self):
        proxy = "https://raw.gh.1s.fan/ImUpXuu/SIWX/main"
        self.assertFalse(self.au._manifest_download_urls_ok(
            {"version": "9.9.9", "sha256": f"{proxy}/SHA256SUMS.txt"}))
        self.assertFalse(self.au._manifest_download_urls_ok(
            {"version": "9.9.9",
             "assets": {"windows": f"{proxy}/evil.exe"}}))
        # 白名单外哈希 URL 直接返回空，不发起任何网络请求
        with mock.patch.object(self.au, "_safe_opener",
                               side_effect=AssertionError("不应联网")):
            self.assertEqual(self.au._get_asset_sha(
                {"version": "9.9.9", "sha256": f"{proxy}/SHA256SUMS.txt"},
                "windows"), "")

    def test_mirror_manifest_sanitized_to_authoritative_urls(self):
        def fake_urlopen(req, timeout):
            if "gh.1s.fan" in req.full_url:
                body = {
                    "version": "5.0.3",
                    "notes": "mirror",
                    "sha256": "https://raw.gh.1s.fan/ImUpXuu/SIWX/main/SUMS",
                    "assets": {"windows":
                               "https://raw.gh.1s.fan/ImUpXuu/SIWX/main/x.exe"},
                }
            else:
                body = {"version": "5.0.1"}
            return io.BytesIO(json.dumps(body).encode("utf-8"))

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            remote = self.au.fetch_remote_version()
        # 镜像 manifest 带镜像自签 SHA/资产 -> 整个来源被拒绝，回落到权威源
        self.assertEqual(remote["version"], "5.0.1")

    def test_mirror_version_only_is_rebuilt_with_authoritative_paths(self):
        def fake_urlopen(req, timeout):
            if "gh.1s.fan" in req.full_url:
                body = {"version": "5.0.3"}
            else:
                body = {"version": "5.0.1"}
            return io.BytesIO(json.dumps(body).encode("utf-8"))

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            remote = self.au.fetch_remote_version()
        self.assertEqual(remote["version"], "5.0.3")
        self.assertNotIn("gh.1s.fan", json.dumps(remote))
        for u in [remote["sha256"]] + list(remote["assets"].values()):
            self.assertTrue(self.au._manifest_url_allowed(u), u)
            self.assertIn("github.com/ImUpXuu/SIWX/releases/", u)


class TestRedirectHardening(unittest.TestCase):

    def setUp(self):
        from siwx import auto_update
        self.au = auto_update
        self.handler = auto_update._SafeRedirectHandler()

    def _redirect(self, prev, newurl):
        req = urllib.request.Request(prev)
        return self.handler.redirect_request(
            req, None, 302, "Found", {}, newurl)

    def test_non_whitelist_redirect_rejected(self):
        for target in (
            "https://evil.example.com/payload.exe",
            "http://raw.githubusercontent.com/ImUpXuu/SIWX/main/x.exe",
            "https://raw.githubusercontent.com/ImUpXuu/SIWX/../Other/x.exe",
            "https://" + "user" + ":" + "pass@" + "github.com/ImUpXuu/SIWX/releases/download/v5/x.exe",
            "https://github.com:8443/ImUpXuu/SIWX/releases/download/v5/x.exe",
        ):
            with self.assertRaises(urllib.error.HTTPError, msg=target):
                self._redirect(GOOD_REL, target)

    def test_https_downgrade_rejected(self):
        with self.assertRaises(urllib.error.HTTPError):
            self._redirect(GOOD_REL, "http://github.com/ImUpXuu/SIWX/releases/download/v5/x.exe")

    def test_whitelisted_redirect_allowed(self):
        new_req = self._redirect(GOOD_RAW, GOOD_REL)
        self.assertEqual(new_req.full_url, GOOD_REL)

    def test_github_release_to_cdn_only_from_github(self):
        cdn = ("https://objects.githubusercontent.com/github-production-release-asset/"
               "abc?sig=example")
        new_req = self._redirect(GOOD_REL, cdn)
        self.assertEqual(new_req.full_url, cdn)
        # raw.githubusercontent.com 起点不允许跳到 CDN
        with self.assertRaises(urllib.error.HTTPError):
            self._redirect(GOOD_RAW, cdn)

    def test_download_file_uses_safe_opener_and_rejects_bad_url(self):
        from siwx import auto_update

        class _Resp:
            def __init__(self):
                self._chunks = [b"hello", b""]

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                return self._chunks.pop(0)

        class _Opener:
            def __init__(self):
                self.opened = []

            def open(self, req, timeout=None):
                self.opened.append(req.full_url)
                return _Resp()

        fake = _Opener()
        with tempfile.TemporaryDirectory(prefix="siwx_test_") as td:
            dest = Path(td) / "asset.bin"
            with mock.patch.object(auto_update, "_safe_opener", return_value=fake):
                self.assertTrue(auto_update._download_file(GOOD_REL, dest))
                self.assertFalse(auto_update._download_file(
                    "https://evil.example.com/x.exe", dest, attempts=1))
            self.assertEqual(dest.read_bytes(), b"hello")
        self.assertEqual(fake.opened, [GOOD_REL])


class TestRunUpdateHardening(IsolatedRootCase):

    def _base_patches(self):
        from siwx import auto_update
        return (
            mock.patch.object(auto_update, "is_frozen", return_value=True),
            mock.patch.object(auto_update, "system_platform",
                              return_value="windows"),
            mock.patch.object(auto_update, "current_version",
                              return_value="5.0.0"),
            mock.patch.object(auto_update.tempfile, "gettempdir",
                              return_value=str(self.tmp)),
        )

    def test_assets_non_dict_rejected_before_download(self):
        from siwx import auto_update
        patches = self._base_patches()
        with patches[0], patches[1], patches[2], patches[3], \
                mock.patch.object(auto_update, "_download_asset") as dl:
            result = auto_update.run_update(
                {"version": "5.0.13", "assets": ["x"]})
        self.assertFalse(result["ok"])
        self.assertIn("assets", result["message"])
        dl.assert_not_called()

    def test_concurrent_update_single_flight_and_tmp_cleanup(self):
        from siwx import auto_update
        entered = threading.Event()
        release = threading.Event()
        seen_dirs = []
        results = {}

        def blocking_download(remote, plat, dest):
            seen_dirs.append(dest.parent.name)
            entered.set()
            release.wait(10)
            return False

        patches = self._base_patches()
        try:
            with patches[0], patches[1], patches[2], patches[3], \
                    mock.patch.object(auto_update, "_download_asset",
                                      side_effect=blocking_download):
                t = threading.Thread(
                    target=lambda: results.__setitem__(
                        "first",
                        auto_update.run_update({"version": "5.0.13"})))
                t.start()
                self.assertTrue(entered.wait(5), "首个更新未进入下载阶段")
                second = auto_update.run_update({"version": "5.0.13"})
                self.assertFalse(second["ok"])
                self.assertIn("进行", second["message"])
                release.set()
                t.join(5)
            self.assertFalse(t.is_alive())
        finally:
            release.set()

        self.assertFalse(results["first"]["ok"])
        self.assertIn("下载失败", results["first"]["message"])
        self.assertTrue(seen_dirs and seen_dirs[0].startswith("siwx_update_"))
        self.assertEqual(list(self.tmp.glob("siwx_update_*")), [],
                         "临时目录应在完成/失败路径被清理")
        self.assertFalse(auto_update._UPDATE_LOCK.locked())


class TestLegalHardening(IsolatedRootCase):

    def setUp(self):
        super().setUp()
        from siwx import legal
        self.legal = legal
        self.legal.reset_cache()

    def tearDown(self):
        self.legal.reset_cache()
        super().tearDown()

    def test_check_url_rejects_traversal_encoded_and_mirror(self):
        self.assertIsNone(self.legal._check_url(GOOD_TEXT_URL))
        self.assertIsNone(self.legal._check_url(GOOD_REL))
        bad = (
            "https://raw.githubusercontent.com/ImUpXuu/SIWX/../Other/x.html",
            "https://raw.githubusercontent.com/ImUpXuu/SIWX/main/./x.html",
            "https://raw.githubusercontent.com/ImUpXuu/SIWX/main/%2e%2e/x.html",
            "https://raw.githubusercontent.com/ImUpXuu/SIWX/main/%2E%2E/x.html",
            "https://raw.githubusercontent.com/ImUpXuu/SIWX/main/%2fOther/x.html",
            "https://raw.githubusercontent.com/ImUpXuu/SIWX/main/%5cOther/x.html",
            "https://raw.githubusercontent.com/ImUpXuu/SIWX//main/x.html",
            "https://raw.githubusercontent.com/ImUpXuu/SIWX/main\\x.html",
            "https://" + "user" + ":" + "pass@" + "raw.githubusercontent.com/ImUpXuu/SIWX/main/x.html",
            "https://raw.githubusercontent.com:8443/ImUpXuu/SIWX/main/x.html",
            "https://raw.gh.1s.fan/ImUpXuu/SIWX/main/legal.json",
            "http://raw.githubusercontent.com/ImUpXuu/SIWX/main/x.html",
            "https://github.com/ImUpXuu/SIWX/main/x.html",
            "https://raw.githubusercontent.com/Other/Repo/main/x.html",
        )
        for u in bad:
            self.assertIsNotNone(self.legal._check_url(u), u)

    def test_manifest_urls_only_authoritative_hosts(self):
        for url in self.legal.MANIFEST_URLS:
            self.assertIsNone(self.legal._check_url(url), url)
            self.assertNotIn("gh.1s.fan", url)
        self.assertNotIn("raw.gh.1s.fan", self.legal.ALLOWED_HOSTS)

    def test_untrusted_mirror_manifest_never_fetched(self):
        mirror = "https://raw.gh.1s.fan/ImUpXuu/SIWX/main/legal.json"
        man = {"version": "20270101", "text_url": GOOD_TEXT_URL}
        with mock.patch.object(self.legal, "MANIFEST_URLS", (mirror,)), \
                mock.patch.object(self.legal, "_https_get",
                                  return_value=json.dumps(man).encode("utf-8")) as get:
            self.assertIsNone(self.legal._manifest(force=True))
        get.assert_not_called()

    def test_valid_version_rejects_path_and_metacharacters(self):
        for good in ("20261205", "5.4.1", "2026.12.05", "5.4.1-rc1"):
            self.assertTrue(self.legal.valid_version(good), good)
        for bad in ("../../evil", "20270101/../../x", "20270101;x",
                    "20270101&calc", "20270101|cat", "20270101\nX",
                    "20270101 X", "2027..0101", "", None, 20270101,
                    "../20270101"):
            self.assertFalse(self.legal.valid_version(bad), repr(bad))
        self.assertEqual(self.legal.version_tuple("bad"), ())

    def test_save_text_rejects_malicious_version(self):
        with self.assertRaises(ValueError):
            self.legal._save_text("../evil", "<p>x</p>")
        self.assertEqual(list((self.tmp / "data").glob("**/*evil*")), [])

    def test_save_text_uses_atomic_json_and_valid_state(self):
        from siwx import paths
        real_atomic = paths.atomic_write_json
        with mock.patch.object(paths, "atomic_write_json",
                               wraps=real_atomic) as spy:
            self.legal._save_text("20270101", "<p>ok</p>")
        spy.assert_called_once()
        state_path = self.legal._cache_dir() / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["version"], "20270101")
        self.assertIsInstance(state["saved_at"], int)
        self.assertEqual(self.legal.cached_text(), ("20270101", "<p>ok</p>"))
        # 不再留下写半截的临时文件
        self.assertEqual(list(self.legal._cache_dir().glob("*.tmp")), [])

    def test_check_rejects_malicious_manifest_version(self):
        man = {"version": "20270101/../../x", "text_url": GOOD_TEXT_URL}
        with mock.patch.object(self.legal, "_manifest",
                               return_value=man), \
                mock.patch.object(self.legal, "_https_get") as get:
            out = self.legal.check("20261205")
        self.assertFalse(out["outdated"])
        self.assertTrue(out["error"])
        get.assert_not_called()
        self.assertIsNone(self.legal.cached_text())

    def test_manifest_with_malicious_version_ignored(self):
        def fake_get(url, limit, timeout=5.0):
            return json.dumps({"version": "../../x",
                               "text_url": GOOD_TEXT_URL}).encode("utf-8")
        with mock.patch.object(self.legal, "_https_get", side_effect=fake_get):
            self.assertIsNone(self.legal._manifest(force=True))

    def test_cached_text_non_dict_state_returns_none(self):
        d = self.legal._cache_dir()
        d.mkdir(parents=True, exist_ok=True)
        for payload in ("[]", "null", '"20270101"', "123", "{bad json"):
            (d / "state.json").write_text(payload, encoding="utf-8")
            self.assertIsNone(self.legal.cached_text(), payload)
        # 非 dict 但结构合法 -> None；恶意 version 字符串 -> None
        (d / "state.json").write_text(
            json.dumps({"version": "../../evil"}), encoding="utf-8")
        self.assertIsNone(self.legal.cached_text())

    def test_redirect_handler_whitelist_and_no_downgrade(self):
        handler = self.legal._StrictRedirectHandler()
        req = urllib.request.Request(GOOD_TEXT_URL)

        def redir(target):
            return handler.redirect_request(req, None, 302, "Found", {}, target)

        for bad in ("https://evil.example.com/x.html",
                    "http://raw.githubusercontent.com/ImUpXuu/SIWX/main/x.html",
                    "https://raw.githubusercontent.com/ImUpXuu/SIWX/../Other/x.html"):
            with self.assertRaises(urllib.error.HTTPError, msg=bad):
                redir(bad)
        ok = redir(GOOD_REL)
        self.assertEqual(ok.full_url, GOOD_REL)


class TestScriptsHardening(unittest.TestCase):

    def test_scripts_do_not_trust_third_party_mirror(self):
        bat = WIN_BAT.read_text(encoding="utf-8")
        sh = MAC_SH.read_text(encoding="utf-8")
        for text, name in ((bat, "update_win.bat"), (sh, "update_mac.sh")):
            self.assertNotIn("raw.gh.1s.fan", text, name)
            self.assertNotIn("gh.1s.fan", text, name)
            self.assertIn("raw.githubusercontent.com", text, name)
            self.assertIn("github.com", text, name)
            self.assertIn("--proto-redir", text, name)

    def test_scripts_validate_version_strictly(self):
        bat = WIN_BAT.read_text(encoding="utf-8")
        sh = MAC_SH.read_text(encoding="utf-8")
        self.assertIn("fullmatch", bat)
        self.assertIn("fullmatch", sh)
        # 版本须过正则后才用于拼 URL / 文件路径
        self.assertIn("[0-9]+(?:[.][0-9]+){1,3}", bat)
        self.assertIn("[0-9]+(?:\\.[0-9]+){1,3}", sh)


if __name__ == "__main__":
    unittest.main()
