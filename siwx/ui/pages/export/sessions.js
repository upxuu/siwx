/* 导出页左侧会话列表、范围横幅、格式/模板下拉与配置记忆。 */
import {
  state, el, gone, store, loadStore, cfgStoreKey, foldStoreKey, visibleSessions, isExcluded,
  esc, fetchJSON,
} from './state.js';
import { sessionRowHtml as renderSharedRow, renderFoldedSessions } from '../session-list.js';

/** 聊天页多选范围的展示条：显示带入的范围，可一键清除；
 *  用户手动改了日期视为接管，范围自动失效。 */
export function renderRangeBanner() {
  const box = el('e-range-banner');
  if (!box) return;
  const applies = !!state.chatRange && state.selected.has(state.chatRange.chat);
  if (!applies) { box.classList.add('hidden'); box.replaceChildren(); return; }
  box.classList.remove('hidden');
  box.replaceChildren();
  const text = document.createElement('span');
  text.textContent = `聊天页多选已带入：${state.chatRange.display || state.chatRange.chat} · ${state.chatRange.count} 条消息 · ${state.chatRange.start} ~ ${state.chatRange.end}（按此日期范围导出）`;
  const btn = document.createElement('button');
  btn.className = 'mini-btn';
  btn.textContent = '清除';
  btn.addEventListener('click', () => {
    state.chatRange = null;
    sessionStorage.removeItem('siwx-export-range');
    state.startPick.value = null;
    state.endPick.value = null;
    renderRangeBanner();
  });
  box.append(text, btn);
}

/** 手动改动日期 = 用户接管范围；与带入范围不一致时自动解除 */
export function onManualDate() {
  if (state.chatRange) {
    const same = state.startPick.value === state.chatRange.start && state.endPick.value === state.chatRange.end;
    if (!same) {
      state.chatRange = null;
      sessionStorage.removeItem('siwx-export-range');
    }
  }
  renderRangeBanner();
}

/** 导出格式下拉 = 内置 + 插件（插件追加在内置之后，并标注来源） */
export async function loadFormats() {
  try {
    const { formats } = await fetchJSON('/api/export/formats');
    if (Array.isArray(formats) && formats.length) {
      state.fmtDrop.options = formats.map(f => ({
        value: f.fmt,
        label: `${f.label}${f.owner ? `（插件 ${f.owner}）` : ''}`,
      }));
    }
  } catch (e) { /* 保留默认项 */ }
}

/** HTML 模板下拉：仅在勾选 html 格式时有意义；加载失败保持默认项 */
export async function loadTemplates() {
  try {
    const { templates } = await fetchJSON('/api/export/templates');
    if (gone()) return;
    if (Array.isArray(templates) && templates.length) {
      state.tplDrop.options = templates.map(t => ({
        value: t.name,
        label: `${t.label}${t.builtin ? '' : '（自定义）'}`,
      }));
      if (state.savedCfgTemplate && templates.some(t => t.name === state.savedCfgTemplate)) {
        state.tplDrop.value = state.savedCfgTemplate;
      }
      state.savedCfgTemplate = null;
    }
  } catch (e) { /* 保留默认项 */ }
}

/** HTML 模板只在勾了 html 格式时显示，其余格式下隐藏整行 */
export function syncTplVisibility() {
  const fmts = Array.isArray(state.fmtDrop.value) ? state.fmtDrop.value : [state.fmtDrop.value];
  el('e-tpl').closest('.f-field, label')?.classList.toggle('hidden', !fmts.includes('html'));
}

/** 上次导出配置记忆：格式/打包/内容勾选按账号恢复（日期范围属临时意图，不记忆） */
export function restoreCfg() {
  let cfg = null;
  try { cfg = JSON.parse(loadStore(cfgStoreKey()) || 'null'); } catch (e) { cfg = null; }
  if (!cfg) return;
  try {
    if (Array.isArray(cfg.formats) && cfg.formats.length) state.fmtDrop.value = cfg.formats;
    if (cfg.pack) state.packDrop.value = cfg.pack;
    if (cfg.template) {
      state.savedCfgTemplate = String(cfg.template);
      state.tplDrop.value = state.savedCfgTemplate;
    }
    if (typeof cfg.msgs === 'boolean') el('e-msg').checked = cfg.msgs;
    if (typeof cfg.media === 'boolean') el('e-media').checked = cfg.media;
    if (typeof cfg.voice === 'boolean') el('e-voice').checked = cfg.voice;
    if (typeof cfg.ava === 'boolean') el('e-ava').checked = cfg.ava;
  } catch (e) { /* 配置残缺就保持默认 */ }
  syncTplVisibility();
}

export function saveCfg() {
  store(cfgStoreKey(), JSON.stringify({
    formats: Array.isArray(state.fmtDrop.value) ? state.fmtDrop.value : [state.fmtDrop.value],
    pack: state.packDrop.value,
    template: state.tplDrop.value || 'default',
    msgs: el('e-msg').checked,
    media: el('e-media').checked,
    voice: el('e-voice').checked,
    ava: el('e-ava').checked,
  }));
}

export async function loadSessions() {
  el('e-sessions').innerHTML = '<div class="e-loading">加载会话…</div>';
  try {
    const o = JSON.parse(loadStore(foldStoreKey()) || '{}');
    state.foldOpen = (o && typeof o === 'object' && !Array.isArray(o)) ? o : {};
  } catch (e) { state.foldOpen = {}; }
  try {
    const { sessions: ss } = await SX.fetchSessions(state.account);
    if (gone()) return;
    state.sessions = ss;
    // 聊天页跳转预选
    if (state.chatPreset && state.chatPreset.account === state.account && state.sessions.some(s => s.username === state.chatPreset.chat)) {
      state.selected.add(state.chatPreset.chat);
      sessionStorage.removeItem('siwx-export-preset');
      state.chatPreset = null;
    }
    // 聊天页多选范围：预选会话 + 预填日期
    if (state.chatRange && state.chatRange.account === state.account && state.sessions.some(s => s.username === state.chatRange.chat)) {
      state.selected.add(state.chatRange.chat);
      state.startPick.value = state.chatRange.start;
      state.endPick.value = state.chatRange.end;
    }
    renderSessions();
    updateCount();
  } catch (e) {
    if (gone()) return;
    el('e-sessions').innerHTML = `<div class="e-empty">${esc(e.message)}</div>`;
  }
}

export function sessionRowHtml(s) {
  return renderSharedRow(s, {
    account: state.account,
    selected: state.selected,
    avaFailed: state.avaFailed,
    excluded: isExcluded(s),
    previewFallback: '点击查看详情',
  });
}

function toggleFoldGroup(key) {
  state.foldOpen[key] = !state.foldOpen[key];
  store(foldStoreKey(), JSON.stringify(state.foldOpen));
  renderSessions();
}

export function bindSessionListEvents() {
  const box = el('e-sessions');
  if (!box || box.dataset.sxExportBound) return;
  box.dataset.sxExportBound = '1';
  box.addEventListener('change', (ev) => {
    const cb = ev.target;
    if (!cb || cb.tagName !== 'INPUT' || cb.type !== 'checkbox' || cb.dataset.u === undefined) return;
    if (cb.checked) state.selected.add(cb.dataset.u);
    else state.selected.delete(cb.dataset.u);
    cb.closest('.e-sess')?.classList.toggle('sel', cb.checked);
    updateCount();
  });
  box.addEventListener('click', (ev) => {
    const grp = ev.target.closest('[data-group]');
    if (!grp) return;
    toggleFoldGroup(grp.dataset.group);
  });
  box.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Enter' && ev.key !== ' ') return;
    const grp = ev.target.closest('[data-group]');
    if (!grp) return;
    ev.preventDefault();
    toggleFoldGroup(grp.dataset.group);
  });
}

export function renderSessions() {
  const list = visibleSessions();
  el('e-sessions').innerHTML = renderFoldedSessions(list, {
    flat: state.listFilter !== 'all',
    kwActive: !!(el('e-search')?.value || '').trim(),
    foldOpen: state.foldOpen,
    renderRow: sessionRowHtml,
  });
  updateCount();
}

export function updateCount() {
  const picked = state.sessions.filter(s => state.selected.has(s.username));
  const excludedN = picked.filter(isExcluded).length;
  const willExport = picked.length - excludedN;
  el('e-hint').textContent = `已选 ${picked.length} 个会话` +
    (excludedN ? ` · 将导出 ${willExport} 个（被排除 ${excludedN} 个）` : '');
  el('e-run').disabled = state.running || willExport === 0;
  // 全选框三态同步：手动逐个勾选后表头不能再显示空框
  const matched = visibleSessions();
  const sel = matched.filter(s => state.selected.has(s.username)).length;
  const selall = el('e-selall');
  selall.checked = matched.length > 0 && sel === matched.length;
  selall.indeterminate = sel > 0 && sel < matched.length;
  const sc = el('e-selcount');
  if (sc) sc.textContent = matched.length ? `已选 ${sel} / ${matched.length}` : '';
  renderRangeBanner();
}
