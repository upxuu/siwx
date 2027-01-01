/* 设置分区：顶部标签 / #/settings/<section> 深链 / 1200ms 闪烁定位。 */
import { state, el } from './state.js';

export const SECTIONS = ['common', 'datasource', 'backup', 'plugins', 'danger'];

export const SECTION_ALIASES = {
  common: 'common', general: 'common', overview: 'common', logs: 'common', log: 'common',
  privacy: 'common', about: 'common',
  datasource: 'datasource', ds: 'datasource', data: 'datasource', source: 'datasource',
  extract: 'datasource', accounts: 'datasource',
  backup: 'backup', update: 'backup', updates: 'backup', media: 'backup', auto: 'backup',
  plugins: 'plugins', plugin: 'plugins',
  danger: 'danger', clear: 'danger', clearcache: 'danger', security: 'danger',
};

export const FLASH_MS = 1200;

/** 解析当前 hash 中的设置分区：{ sec, explicit }；非法分区回落到 null */
export function parseSectionFromHash() {
  const m = /^#\/settings(?:\/([^/?#]*))?/i.exec(location.hash || '');
  if (!m) return { sec: null, explicit: false };
  let raw = m[1] || '';
  try { raw = decodeURIComponent(raw); } catch (e) { /* 忽略非法转义 */ }
  raw = raw.trim().toLowerCase();
  if (!raw) return { sec: null, explicit: false };
  return { sec: SECTION_ALIASES[raw] || null, explicit: true };
}

export function clearFlash() {
  if (state.flashTimer) { clearTimeout(state.flashTimer); state.flashTimer = null; }
  document.querySelectorAll('.s-flash').forEach(n => n.classList.remove('s-flash'));
}

/** 高亮闪一下（1200ms）：标签 + 对应分区卡片 */
export function flashSection(sec) {
  clearFlash();
  const tab = el('s-tab-' + sec);
  const pane = el('s-sec-' + sec);
  if (tab) tab.classList.add('s-flash');
  if (pane) pane.classList.add('s-flash');
  state.flashTimer = setTimeout(() => {
    if (tab) tab.classList.remove('s-flash');
    if (pane) pane.classList.remove('s-flash');
    state.flashTimer = null;
  }, FLASH_MS);
}

/** 切换分区：tab aria-selected / roving tabindex / panel hidden 同步 */
export function setSection(sec, opts = {}) {
  if (!SECTIONS.includes(sec)) sec = 'common';
  const root = document.querySelector('.settings');
  if (root) root.dataset.sec = sec;
  document.querySelectorAll('.s-tab[data-sec]').forEach(btn => {
    const on = btn.dataset.sec === sec;
    btn.classList.toggle('on', on);
    btn.setAttribute('aria-selected', on ? 'true' : 'false');
    btn.tabIndex = on ? 0 : -1;
  });
  document.querySelectorAll('.s-pane[data-pane]').forEach(pane => {
    pane.hidden = pane.dataset.pane !== sec;
  });
  if (opts.flash) flashSection(sec);
  if (opts.focusTab) {
    const t = el('s-tab-' + sec);
    if (t) t.focus();
  }
}

export function selectSection(sec) {
  if (!SECTIONS.includes(sec)) return;
  // 普通点选标签只做克制切换，不触发卡片闪烁（深链直达仍保留 flash）
  setSection(sec, { flash: false });
  try {
    const target = `#/settings/${sec}`;
    if (location.hash !== target) history.replaceState(null, '', target);
  } catch (e) { /* 忽略 history 不可用 */ }
}

/** 绑定顶部标签点击 + 方向键 / Home / End 切换 */
export function bindSectionTabs() {
  const tabs = Array.from(document.querySelectorAll('.s-tab[data-sec]'));
  tabs.forEach((btn, idx) => {
    btn.addEventListener('click', () => selectSection(btn.dataset.sec));
    btn.addEventListener('keydown', (ev) => {
      let next = -1;
      if (ev.key === 'ArrowRight' || ev.key === 'ArrowDown') next = (idx + 1) % tabs.length;
      else if (ev.key === 'ArrowLeft' || ev.key === 'ArrowUp') next = (idx - 1 + tabs.length) % tabs.length;
      else if (ev.key === 'Home') next = 0;
      else if (ev.key === 'End') next = tabs.length - 1;
      if (next < 0) return;
      ev.preventDefault();
      const target = tabs[next];
      selectSection(target.dataset.sec);
      target.focus();
    });
  });
}
