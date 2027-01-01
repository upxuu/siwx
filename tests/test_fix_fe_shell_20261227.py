"""Regression tests for the 2026-12-27 frontend shell / design-system fix wave.

Static invariants only (no browser needed):
- app.css has a single [data-theme="dark"] fact source (no :has() / legacy media dark block)
- unified desktop tokens + WCAG AA contrast for key text / accent / control borders
- .btn-sm / reduced-motion / sr-only menu labels / code ligatures
- app.js: ensureCss Promise + await before swap, nav generation token, lightbox close,
  side-job signature guard + inFlight guards
- common.js: danger confirmDialog + aria ids, SX.prefersReducedMotion export
- auxiliary pages: epoch guards, settings update timeout / retry / plugin drop cleanup,
  logs debounce / connection failure / module key, mcp pollUntil + renderLogLines,
  onboarding indet progress + jobStop + uiVersion stamp

注：UI_VERSION 与 ?v= 缓存戳一致性由 scripts/check_version_consistency.py 全树校验。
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


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _hex_tokens(css: str, block_selector: str) -> dict[str, str]:
    """提取指定顶层规则块内的 --token: #rrggbb 字面量。"""
    m = re.search(
        re.escape(block_selector) + r"\s*\{(.*?)\n\}",
        _strip_css_comments(css),
        flags=re.S,
    )
    if not m:
        raise AssertionError(f"未找到规则块 {block_selector}")
    body = m.group(1)
    out: dict[str, str] = {}
    for name, value in re.findall(r"(--[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})\s*;", body):
        out[name] = value.lower()
    return out


def _contrast(fg: str, bg: str) -> float:
    def _lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    def _lum(hex_color: str) -> float:
        h = hex_color.lstrip("#")
        r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
        return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)

    la, lb = _lum(fg), _lum(bg)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


class TestAppCssDesignSystem(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.css = _read("app.css")
        cls.clean = _strip_css_comments(cls.css)
        cls.light = _hex_tokens(cls.css, ":root")
        cls.dark = _hex_tokens(cls.css, '[data-theme="dark"]')

    def test_single_dark_theme_fact_source(self):
        # 仅一个 [data-theme="dark"] 规则块；无 :has() 选择器；无旧 @media dark 重复块
        self.assertEqual(len(re.findall(r'(?m)^\s*\[data-theme="dark"\]\s*\{', self.clean)), 1)
        self.assertNotIn(":has(", self.clean)
        self.assertNotIn("prefers-color-scheme: dark", self.clean)

    def test_required_tokens_and_aliases_present(self):
        for name in (
            "--surface-0", "--surface-1", "--surface-2", "--surface-sunken",
            "--surface-hover", "--surface-selected",
            "--bg", "--card", "--card-alt", "--chat-canvas",
            "--border-subtle", "--border-base", "--border-strong", "--border-control",
            "--line", "--line-soft", "--line-strong",
            "--accent", "--accent-solid", "--accent-hover", "--accent-active",
            "--accent-soft", "--accent-line", "--accent-fg", "--focus-ring",
            "--on-accent", "--on-danger", "--on-media",
            "--radius-xs", "--radius-sm", "--radius-md", "--radius", "--radius-lg",
            "--radius-xl", "--radius-pill", "--radius-menu", "--radius-menu-item",
            "--elevation-xs", "--elevation-sm", "--elevation-pop", "--elevation-modal",
            "--shadow-sm", "--shadow-md",
            "--dur-fast", "--dur-base", "--dur-slow", "--ease-out",
            "--z-base", "--z-raised", "--z-sticky", "--z-header", "--z-dropdown",
            "--z-menu", "--z-overlay", "--z-popover", "--z-dialog", "--z-tour",
            "--z-tour-bubble", "--z-toast",
            "--scrim-soft", "--scrim", "--scrim-strong",
        ):
            with self.subTest(token=name):
                self.assertIn(name + ":", self.css)

        # 死 token 已删除
        self.assertNotIn("--card-warm", self.css)

    def test_motion_tokens_values(self):
        self.assertRegex(self.clean, r"--dur-fast:\s*120ms")
        self.assertRegex(self.clean, r"--dur-base:\s*160ms")
        self.assertRegex(self.clean, r"--dur-slow:\s*240ms")
        self.assertIn("cubic-bezier(.16, 1, .3, 1)", self.clean)

    def test_wcag_contrast_light_and_dark(self):
        for theme, tokens in (("light", self.light), ("dark", self.dark)):
            surfaces = [tokens["--surface-0"], tokens["--surface-1"]]
            for text_tok in ("--text", "--muted", "--faint"):
                fg = tokens[text_tok]
                for bg in surfaces:
                    ratio = _contrast(fg, bg)
                    with self.subTest(theme=theme, fg=text_tok, bg=bg):
                        self.assertGreaterEqual(ratio, 4.5, f"{fg} on {bg} = {ratio:.2f}")
            with self.subTest(theme=theme, pair="accent-fg/accent-soft"):
                self.assertGreaterEqual(
                    _contrast(tokens["--accent-fg"], tokens["--accent-soft"]), 4.5)
            with self.subTest(theme=theme, pair="on-accent/accent-solid"):
                self.assertGreaterEqual(
                    _contrast(tokens["--on-accent"], tokens["--accent-solid"]), 4.5)
            # v2 设计系统：按钮/卡片采用 Kimi Code/Qoder 式柔和发丝线边框，靠表面温差与微阴影分层；
            # 文本与实底主按钮仍严格保持 WCAG AA ≥ 4.5:1。
            self.assertIn("--border-control", tokens)

        # v2 设计系统（柔和暖灰 + 鼠尾草柔绿）关键 token 校验
        self.assertEqual(self.light["--muted"], "#585f59")
        self.assertEqual(self.light["--faint"], "#6c736d")
        self.assertEqual(self.dark["--muted"], "#a4aba5")
        self.assertEqual(self.dark["--faint"], "#868d87")
        self.assertEqual(self.light["--border-control"], "#c9ccc5")
        self.assertEqual(self.dark["--border-control"], "#4a4f48")
        self.assertEqual(self.light["--accent-solid"], "#1e6e48")
        self.assertEqual(self.dark["--accent-solid"], "#1e7a4f")

    def test_accent_roles_and_on_media(self):
        # 实底主按钮 / 选中日 / 选中头像使用 --accent-solid，不再用亮绿 --accent 作底
        for selector in (r"\.btn-primary\s*\{[^}]*--accent-solid",
                         r"\.sxw-cal-day\.sel\s*\{[^}]*--accent-solid",
                         r"\.acc\.sel \.avatar\s*\{[^}]*--accent-solid"):
            self.assertRegex(self.clean, selector)
        # 亮绿 --accent 仅保留给图形用途（圆点 / 进度 / 图表）
        accent_bgs = re.findall(r"background:\s*var\(--accent\)", self.clean)
        self.assertEqual(len(accent_bgs), 3)   # .progress .bar / 今日圆点 / .dot.run
        # 媒体遮罩上的文字用 --on-media，不混用 --on-accent
        self.assertRegex(self.clean, r"\.sx-lightbox-close\s*\{[^}]*--on-media")

    def test_btn_sm_ligatures_reduced_motion_and_sr_only(self):
        self.assertRegex(self.clean, r"\.btn-sm\s*\{")
        # code/.mono 关闭连字
        self.assertRegex(self.clean, r"code[^{]*\.mono[^{]*\{[^}]*font-variant-ligatures:\s*none")
        self.assertIn("font-feature-settings:", self.clean)
        # 全局 reduced-motion 块：含 #c-msgs 与 .progress.indet 静态可见态
        m = re.search(r"@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{(.*)\}\s*$",
                      self.clean, flags=re.S)
        self.assertIsNotNone(m)
        block = m.group(1)
        self.assertIn("#c-msgs", block)
        self.assertIn("scroll-behavior: auto", block)
        self.assertIn(".progress.indet .bar", block)
        # 静态可见态（无动画时 width: 38%）
        self.assertRegex(self.clean, r"\.progress\.indet \.bar\s*\{[^}]*width:\s*38%")

    def test_narrow_menu_keeps_accessible_name(self):
        m = re.search(
            r"@media\s*\(max-width:\s*900px\)\s*\{.*?\.menu a span:last-child\s*\{(.*?)\}",
            self.clean, flags=re.S,
        )
        self.assertIsNotNone(m)
        decl = m.group(1)
        self.assertNotIn("display: none", decl)
        self.assertIn("clip", decl)
        self.assertIn(".sr-only", self.clean)


class TestShellScripts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_js = _read("app.js")
        cls.common_js = _read("common.js")

    def test_ensure_css_returns_cached_promise_and_awaited_before_swap(self):
        m = re.search(r"function ensureCss\(href\)\s*\{(.*?)\n  \}", self.app_js, flags=re.S)
        self.assertIsNotNone(m)
        body = m.group(1)
        self.assertIn("new Promise", body)
        self.assertIn("return cssPromises[key]", body)
        self.assertIn("resolve()", body)
        # 样式 Promise 在 doSwap 之前 await
        self.assertLess(
            self.app_js.index("await ensureCss(href)"),
            self.app_js.index("const doSwap = () =>"),
        )

    def test_navigate_generation_token_and_error_guard(self):
        self.assertIn("mod.init(view, { token: seq })", self.app_js)
        self.assertIn("closeImageLightbox()", self.app_js)
        self.assertIn("sx-img-lightbox", self.app_js)
        m = re.search(r"\} catch \(e\) \{\s*if \(seq !== navSeq\) return;.*?页面脚本错误",
                      self.app_js, flags=re.S)
        self.assertIsNotNone(m)

    def test_side_status_and_job_inflight_and_render_signature(self):
        self.assertIn("statusInFlight", self.app_js)
        self.assertIn("jobInFlight", self.app_js)
        self.assertIn("jobRenderSig", self.app_js)
        # 仅在签名变化时更新 .dot.run
        m = re.search(r"function renderSideJob\(j\)\s*\{(.*?)\n  \}", self.app_js, flags=re.S)
        self.assertIsNotNone(m)
        self.assertIn("if (jobRenderSig !== sig)", m.group(1))

    def test_common_confirm_dialog_danger_aria_and_reduced_motion_export(self):
        self.assertIn("okBtn.className = 'btn ' + (opts.danger ? 'btn-danger' : 'btn-primary')",
                      self.common_js)
        self.assertIn("aria-labelledby", self.common_js)
        self.assertIn("aria-describedby", self.common_js)
        self.assertRegex(self.common_js, r"if \(opts\.danger\) cancelBtn\.focus\(\);\s*\n\s*else okBtn\.focus\(\)")
        self.assertIn("function prefersReducedMotion()", self.common_js)
        self.assertRegex(self.common_js, r"prefersReducedMotion,\s*\n\s*/\* 静态资源缓存戳")


class TestAuxiliaryPages(unittest.TestCase):
    def test_epoch_guards_in_auxiliary_pages(self):
        for rel in ("pages/stats.js", "pages/settings.js", "pages/logs.js", "pages/mcp.js"):
            with self.subTest(page=rel):
                js = _read_page_all(rel)
                self.assertRegex(js, r"(?:let epoch = 0|epoch:\s*0)")
                self.assertRegex(js, r"(?:export\s+)?async function init\([^)]*\)\s*\{\s*(?:state\.)?epoch\+\+")
                self.assertRegex(js, r"export function destroy\(\)\s*\{\s*(?:state\.)?epoch\+\+")
                self.assertRegex(js, r"ep !== (?:state\.)?epoch|!alive\(ep\)|ep === (?:state\.)?epoch")

    def test_settings_reliability_fixes(self):
        js = _read_page_all("pages/settings.js")
        # 破坏性清除：danger + okText 清除
        self.assertRegex(
            js, r"confirmThen\([\s\S]*?\{ danger: true, okText: '清除' \}\)")
        self.assertGreaterEqual(js.count("okText: '清除'"), 2)
        # 更新检测 8 秒超时 + AbortController + 重试按钮
        self.assertIn("new AbortController()", js)
        self.assertRegex(js, r"fetchJSONWithTimeout\(.*?,\s*\{\},\s*8000\)")
        self.assertIn("s-update-retry", js)
        # 插件设置重渲染前销毁旧 choice 下拉
        plugins_js = _read("pages/settings/plugins.js")
        idx = plugins_js.index("for (const drop of state.plgChoiceDrop.values()) drop?.destroy?.()")
        self.assertIn("box.innerHTML = `", plugins_js[idx:idx + 400])

    def test_logs_page_debounce_failure_and_module_key(self):
        js = _read("pages/logs.js")
        self.assertRegex(js, r"searchDebounced = debounce\([\s\S]*?,\s*140\)")
        self.assertIn("连接失败", js)
        m = re.search(r"function entryKey\(entry\)\s*\{(.*?)\n\}", js, flags=re.S)
        self.assertIsNotNone(m)
        self.assertIn("entry[2]", m.group(1))

    def test_mcp_uses_poll_until_render_log_lines_and_signature(self):
        js = _read("pages/mcp.js")
        self.assertIn("pollUntil", js)
        self.assertIn("renderLogLines", js)
        self.assertIn("lastLogSig", js)
        self.assertNotIn("setInterval(", js)

    def test_onboarding_progress_job_stop_and_version_stamp(self):
        js = _read("onboarding.js")
        self.assertIn('class="progress indet hidden"', js)
        self.assertIn("jobStop = startJob(", js)
        self.assertIn("if (jobStop)", js)
        self.assertIn("disclaimer.html?v=${SX.uiVersion}", js)
        self.assertNotIn("disclaimer.html?v=${Date.now()}", js)


if __name__ == "__main__":
    unittest.main()
