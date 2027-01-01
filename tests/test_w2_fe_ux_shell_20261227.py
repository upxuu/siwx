"""Static invariants for the Wave 2-4 frontend UX shell upgrade (2026-12-27).

Covers:
- commands.js command palette + global shortcut registry wired into index.html
- sidebar collapse, skip-link, account popover keyboard, dialog aria/focus
- SX.toast stack / kinds / pause / action / key replacement + skeleton helpers
- widgets.js keyboard navigation and viewport collision handling
- settings page section tabs, #/settings/<section> deep links, auto_sync reuse,
  running job auto-echo

注：UI_VERSION / ?v= 缓存戳一致性由 scripts/check_version_consistency.py 全树校验；
dark 主题单一事实源与 accent 约束由 test_fix_fe_shell_20261227.py 覆盖。
"""
from __future__ import annotations

import re
import unittest

from _base import ROOT


UI_DIR = ROOT / "siwx" / "ui"


def _read(rel: str) -> str:
    return (UI_DIR / rel).read_text(encoding="utf-8")


def _read_page_all(rel: str) -> str:
    parts = [_read(rel)]
    if rel.endswith(".js"):
        mod_dir = UI_DIR / rel[:-3]
        if mod_dir.is_dir():
            parts.extend(p.read_text(encoding="utf-8") for p in sorted(mod_dir.glob("*.js")))
    return "\n".join(parts)


class TestVersionAndWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.common = _read("common.js")
        cls.index = _read("index.html")
        cls.commands = _read("commands.js")

    def test_commands_js_is_new_and_loaded_before_app_js(self):
        self.assertTrue((UI_DIR / "commands.js").is_file())
        m = re.search(r"UI_VERSION\s*=\s*'([^']+)'", self.common)
        self.assertIn(f'/commands.js?v={m.group(1)}', self.index)
        self.assertLess(
            self.index.index('/common.js?v='),
            self.index.index('/commands.js?v='),
        )
        self.assertLess(
            self.index.index('/commands.js?v='),
            self.index.index('/app.js?v='),
        )


class TestCommandPalette(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = _read("commands.js")

    def test_registry_and_guard(self):
        for needle in (
            "window.SXCommands",
            "function register(def)",
            "scope:",
            "keywords:",
            "e.defaultPrevented",
            "e.isComposing",
            "e.keyCode === 229",
            "e.repeat",
            "function anyModalOpen()",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.js)

    def test_shortcuts(self):
        for key in ("'k'", "'p'", "'b'", "','", "'/'"):
            with self.subTest(key=key):
                self.assertIn(f"key === {key}", self.js)
        self.assertIn("Digit|Numpad", self.js)
        self.assertIn("BUILTIN_PAGES", self.js)
        self.assertEqual(self.js.count("'chat', 'sns', 'stats', 'export', 'backup', 'mcp', 'logs', 'settings'"), 1)

    def test_native_dialog_palette_and_groups(self):
        self.assertIn("document.createElement('dialog')", self.js)
        self.assertIn("showModal()", self.js)
        self.assertIn("closedby", self.js)
        self.assertIn("fuzzyScore", self.js)
        for group in ("最近使用", "页面", "账号", "快捷动作"):
            with self.subTest(group=group):
                self.assertIn(f"'{group}'", self.js)
        for needle in ("ArrowDown", "ArrowUp", "Home", "End", "Escape", "aria-activedescendant", "<kbd>", "siwx-cmd-recent"):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.js)

    def test_settings_deep_link_actions(self):
        for sec in ("common", "datasource", "backup", "plugins", "danger"):
            with self.subTest(sec=sec):
                self.assertIn(f"id: '{sec}'", self.js)
        self.assertIn("location.hash = target", self.js)
        self.assertIn("HashChangeEvent", self.js)


class TestShellA11yAndSidebar(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = _read("index.html")
        cls.app_js = _read("app.js")
        cls.css = _read("app.css")

    def test_skip_link_and_view_focus_target(self):
        self.assertIn('class="skip-link"', self.index)
        self.assertIn('href="#view"', self.index)
        self.assertIn('<main id="view" class="view" tabindex="-1">', self.index)
        self.assertIn(".skip-link", self.css)
        self.assertIn(".skip-link:focus", self.css)
        self.assertIn("skip-link", self.app_js)
        self.assertIn("ev.preventDefault()", self.app_js)

    def test_sidebar_collapse_structure(self):
        self.assertIn('id="side-toggle"', self.index)
        self.assertIn("aria-controls=\"side\"", self.index)
        self.assertIn("siwx-side-collapsed", self.index)
        self.assertIn("--side-w: 228px", self.css)
        self.assertIn("--side-w-collapsed: 56px", self.css)
        self.assertIn('html[data-side="collapsed"]', self.css)
        self.assertIn("siwx-side-collapsed", self.app_js)
        self.assertIn("window.__sxSidebar", self.app_js)
        # 折叠态保留 title 提示
        for title in ('title="聊天查看"', 'title="朋友圈"', 'title="设置"'):
            with self.subTest(title=title):
                self.assertIn(title, self.index)

    def test_account_pop_keyboard(self):
        self.assertIn("function accPopItems", self.app_js)
        self.assertIn("function focusAccPopItem", self.app_js)
        for needle in ("ArrowDown", "ArrowUp", "Home", "End", "Escape", "restoreFocus"):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.app_js)

    def test_dialog_aria_and_focus_return(self):
        self.assertIn("aria-modal", self.app_js)
        self.assertIn("aria-labelledby", self.app_js)
        self.assertIn("function restoreFocus", self.app_js)
        self.assertIn("function decorateOnboardingDialog", self.app_js)
        self.assertIn("ob-dialog-title", self.app_js)
        self.assertIn("disc-title", self.app_js)
        self.assertIn("role', 'dialog'", self.app_js)

    def test_design_utilities(self):
        for needle in (
            "kbd {", "tabular-nums", "scrollbar-gutter", "::-webkit-scrollbar-thumb",
            ".sx-ico", ".cmd-palette", ".cmd-card", ".cmd-foot",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.css)


class TestToastAndSkeleton(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = _read("common.js")
        cls.css = _read("app.css")

    def test_toast_stack_kinds_pause_action(self):
        for needle in (
            "const TOAST_MAX = 3",
            "['ok', 'err', 'warn', 'info']",
            "5500",
            "role', 'alert'",
            "_pauseToast",
            "_resumeToast",
            "mouseenter",
            "focusin",
            "o.action",
            "o.key",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.js)
        self.assertIn("function toast(text, opts)", self.js)
        self.assertIn(".sx-toast.warn", self.css)
        self.assertIn(".sx-toast-act", self.css)

    def test_skeleton_helpers(self):
        self.assertIn("function skeletonRows(n = 4)", self.js)
        self.assertIn("function skeletonBubbles(n = 4)", self.js)
        self.assertIn('aria-hidden="true"', self.js)
        self.assertIn(".sk-list", self.css)
        self.assertIn(".sk-bubble", self.css)
        self.assertIn("icon, skeletonRows, skeletonBubbles", self.js)


class TestWidgetsUpgrade(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = _read("widgets.js")
        cls.css = _read("app.css")

    def test_open_menu_keyboard_and_item_kinds(self):
        for needle in (
            "it.divider", "it.danger", "it.checked",
            "ArrowDown", "ArrowUp", "Home", "End", "Escape",
            "prevFocus.focus", "focusFirst",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.js)
        self.assertIn("max-height", self.css)
        self.assertIn(".sxw-menu-item.danger", self.css)
        self.assertIn(".sxw-menu-sep", self.css)

    def test_dropdown_collision_and_aria(self):
        for needle in (
            "aria-activedescendant", "aria-controls", "Home", "End",
            "placePop(", "pop-up", "matchWidth",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.js)
        self.assertIn(".sxw-pop.pop-up", self.css)

    def test_date_picker_grid_roving_tabindex(self):
        for needle in (
            "setAttribute('role', 'grid')",
            "tabIndex", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown",
            "PageUp", "PageDown", "placePop(", "close(true)",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.js)


class TestSettingsSections(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read("pages/settings.html")
        cls.css = _read("pages/settings.css")
        cls.js = _read_page_all("pages/settings.js")

    def test_section_tabs_and_panes(self):
        self.assertIn('role="tablist"', self.html)
        self.assertEqual(self.html.count('role="tab"'), 5)
        self.assertEqual(self.html.count('role="tabpanel"'), 5)
        for label in ("常用", "数据源与提取", "备份与更新", "插件", "数据清理"):
            with self.subTest(label=label):
                self.assertIn(label, self.html)
        for sec in ("common", "datasource", "backup", "plugins", "danger"):
            with self.subTest(sec=sec):
                self.assertIn(f'data-sec="{sec}"', self.html)
                self.assertIn(f'data-pane="{sec}"', self.html)
        # 关键控件 id 全部保留
        for cid in ("s-ds-run", "s-overview", "s-auto-sync-save", "s-clear-output",
                    "s-clear-keys", "s-plugins-card", "s-mb-start", "s-version"):
            with self.subTest(cid=cid):
                self.assertIn(f'id="{cid}"', self.html)

    def test_section_css_flash_1200(self):
        for needle in (".s-tabs", ".s-tab", ".s-pane", ".s-flash", "1200ms"):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.css)

    def test_deep_link_and_auto_sync_reuse(self):
        for needle in (
            "FLASH_MS = 1200",
            "parseSectionFromHash",
            "SECTION_ALIASES",
            "#\\/settings",
            "hashchange",
            "flashSection",
            "o.auto_sync",
            "autoSyncFromOverview",
            "applyAutoSync",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.js)

    def test_running_job_auto_echo(self):
        self.assertIn("const DS_JOB_MODES = ['keys', 'decrypt', 'auto']", self.js)
        self.assertIn("resumeRunningExtract", self.js)
        self.assertIn("/api/job", self.js)
        self.assertIn("renderDsOutcome", self.js)
        self.assertIn("s-ds-run", self.js)


if __name__ == "__main__":
    unittest.main()
