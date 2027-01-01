"""Regression tests for docs/archive/frontend-audit-2026-12-06.md fixes (backend + UI invariants)."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from _base import IsolatedRootCase, ROOT


UI_DIR = ROOT / "siwx" / "ui"


class TestBackendAuditFixes(IsolatedRootCase):
    """P0-1 / P1-4 后端回归测试。"""

    def setUp(self):
        super().setUp()
        from siwx import server
        self._saved_job = dict(server._job)

    def tearDown(self):
        from siwx import server
        with server._lock:
            server._job.clear()
            server._job.update(self._saved_job)
            server._cancel_event.clear()
        super().tearDown()

    def test_try_acquire_job_resets_stale_fields_and_guards_409(self):
        from siwx import server
        with server._lock:
            server._job.update({
                "running": False,
                "mode": "export",
                "done": True,
                "ok": False,
                "error": "stale error from previous run",
                "export_dir": "/stale/path",
                "progress": {"pct": 42, "msg": "stale progress"},
                "report": {"kind": "export"},
            })
            server._cancel_event.set()

        jid, busy = server.try_acquire_job("sns_export")
        self.assertIsNotNone(jid)
        self.assertIsNone(busy)
        self.assertTrue(server._job["running"])
        self.assertEqual(server._job["mode"], "sns_export")
        self.assertFalse(server._job["done"])
        self.assertIsNone(server._job["error"])
        self.assertIsNone(server._job["export_dir"])
        self.assertEqual(server._job["progress"], {"pct": 0, "msg": ""})
        self.assertIsNone(server._job["report"])
        self.assertFalse(server._cancel_event.is_set())

        # 任务运行中再次抢占应返回 (None, "sns_export")（对应 HTTP 409）
        jid2, busy2 = server.try_acquire_job("export")
        self.assertIsNone(jid2)
        self.assertEqual(busy2, "sns_export")

    def test_sns_accounts_exposes_cdn_hosts_single_source_of_truth(self):
        from siwx import server, sns_cdn
        c = server.app.test_client()
        r = c.get("/api/sns/accounts")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertEqual(d.get("cdn_hosts"), list(sns_cdn._CDN_SUFFIXES))


class TestFrontendAuditStaticInvariants(unittest.TestCase):
    """前端结构与规范不变量回归（主题防闪烁 / 原生 dialog / 无 window.confirm / CSS 无 @import）。"""

    def test_index_has_color_scheme_meta_and_early_sync(self):
        html = (UI_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('<meta name="color-scheme" content="light dark">', html)
        self.assertIn("localStorage.getItem('siwx-theme')", html)
        self.assertLess(
            html.index('<meta name="color-scheme"'),
            html.index('/app.css?v='),
        )

    def test_modals_use_native_dialog_with_closedby(self):
        for rel in ("chat.html", "export.html", "backup.html", "sns.html"):
            with self.subTest(page=rel):
                html = (UI_DIR / "pages" / rel).read_text(encoding="utf-8")
                self.assertIn("<dialog ", html)
                self.assertIn('closedby="any"', html)
                self.assertNotIn('role="dialog"', html)
                self.assertNotIn('aria-modal="true"', html)

    def test_no_css_import_in_pages(self):
        for css in (UI_DIR / "pages").glob("*.css"):
            with self.subTest(css=css.name):
                text = css.read_text(encoding="utf-8")
                self.assertNotRegex(text, r"(?m)^\s*@import\b")

    def test_no_window_confirm_in_ui(self):
        for path in UI_DIR.rglob("*"):
            if not path.is_file() or path.suffix not in (".js", ".html"):
                continue
            if path.name == "vue.global.prod.js":
                continue
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"\bwindow\.confirm\s*\(", str(path))


if __name__ == "__main__":
    unittest.main()
