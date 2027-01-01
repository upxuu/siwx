/* 会话列表模块：骨架屏、会话加载、置顶/置底持久化、关键词/正则筛选、会话行与右键菜单。 */
import {
  state, actions, el, gone, openMenu,
  esc, fetchJSON, fmtListTs, copyText, toast, go,
  sessionCategory, sessionCategoryLabel, SESSION_FOLD_GROUPS, sessionAvatarHtml,
} from './state.js';

export const EMPTY_CTA = '<div class="c-empty">还没有解密产物<br>' +
  '<button class="btn btn-primary" id="c-go-guide" type="button">去添加账号</button></div>';

export function bindGuideCta() {
  el('c-go-guide')?.addEventListener('click', () => window.__sxOnboarding?.open('add'));
}

/* 增量同步期间把会话列表换成一行状态。cancellable=true 时附取消入口：
 * 服务端 sync 分支在各账号间响应 /api/job/cancel（已完成账号的产物保留）。 */
export function showSyncStatus(msg, cancellable) {
  if (gone()) return;
  el('c-sessions').innerHTML =
    `<div class="c-loading">${esc(msg)}${cancellable ? ' <button class="btn" id="c-sync-cancel" type="button">取消</button>' : ''}</div>`;
  el('c-sync-cancel')?.addEventListener('click', async () => {
    try {
      const r = await fetch('/api/job/cancel', {
        method: 'POST', headers: {'content-type': 'application/json'},
        body: JSON.stringify({ mode: 'sync' }),
      });
      const j = await r.json().catch(() => ({}));
      toast(r.ok ? '已请求取消，等当前账号收尾后停止' : (j.error || '取消失败'), !r.ok);
    } catch (e) {
      toast('取消失败：' + (e.message || e), true);
    }
  });
}

/** 会话列表骨架屏：优先壳层 SX.skeletonRows，缺失时回退本地 .sk 结构 */
export function sessionsSkeletonHtml(n = 8) {
  try {
    if (typeof SX.skeletonRows === 'function') {
      const html = SX.skeletonRows(n, { avatar: true, lines: 2 });
      if (typeof html === 'string' && html) return html;
    }
  } catch (e) { /* 壳层能力异常时使用本地回退 */ }
  let out = '';
  for (let i = 0; i < n; i++) {
    out += '<div class="sk sess-skel" aria-hidden="true">' +
      '<span class="sk sk-ava"></span>' +
      '<span class="sk sk-line sk-w60"></span>' +
      '<span class="sk sk-line sk-w35"></span></div>';
  }
  return out;
}

export async function loadSessions(opts) {
  if (gone()) return;
  el('c-sessions').innerHTML = sessionsSkeletonHtml();
  loadFoldOpen();
  try {
    const { sessions: ss } = await SX.fetchSessions(state.account, opts);
    if (gone()) return;
    state.sessions = ss;
    // 保留搜索框当前筛选词：刷新完成后不把用户正在看的筛选结果清掉
    renderSessions(el('c-search')?.value || '');
    if (el('c-sub') && !state.currentChat) el('c-sub').textContent = `${ss.length} 个会话`;
    // 支持命令面板跨页直达指定会话
    let jumpU = null;
    try {
      jumpU = sessionStorage.getItem('siwx-chat-jump-u');
      if (jumpU) sessionStorage.removeItem('siwx-chat-jump-u');
    } catch (e) { /* 忽略 */ }
    if (jumpU) {
      const hit = state.sessions.find(x => x.username === jumpU);
      if (hit && actions.openChat) actions.openChat(hit);
    }
  } catch (e) {
    if (gone()) return;
    el('c-sessions').innerHTML = `<div class="c-empty">加载失败：${esc(e.message)}<br>` +
      '<button class="btn" id="c-sess-retry" type="button">重试</button></div>';
    el('c-sess-retry')?.addEventListener('click', loadSessions);
  }
}

/* ── 会话折叠分组展开态（localStorage 按账号持久化）────────────── */
function foldStoreKey() { return `siwx-chat-fold:${state.account || ''}`; }

function loadFoldOpen() {
  try {
    const o = JSON.parse(localStorage.getItem(foldStoreKey()) || '{}');
    state.foldOpen = (o && typeof o === 'object' && !Array.isArray(o)) ? o : {};
  } catch (e) { state.foldOpen = {}; }
}

function saveFoldOpen() {
  try { localStorage.setItem(foldStoreKey(), JSON.stringify(state.foldOpen)); }
  catch (e) { /* localStorage 不可用时仅本次会话内生效 */ }
}

/* ── 会话本地置顶/置底（localStorage 按账号持久化）────────────── */
function layoutStoreKey() { return `siwx-chat-layout:${state.account || ''}`; }

export function loadSessionLayout() {
  try {
    const o = JSON.parse(localStorage.getItem(layoutStoreKey()) || '{}');
    return {
      pin: Array.isArray(o.pin) ? o.pin.filter(x => typeof x === 'string') : [],
      bottom: Array.isArray(o.bottom) ? o.bottom.filter(x => typeof x === 'string') : [],
    };
  } catch (e) { return { pin: [], bottom: [] }; }
}

function saveSessionLayout() {
  try { localStorage.setItem(layoutStoreKey(), JSON.stringify(state.sessionLayout)); }
  catch (e) { /* localStorage 不可用时仅本次会话内生效 */ }
}

export function activateSessionRow(row) {
  const g = row.dataset.group;
  if (g) {
    state.foldOpen[g] = !state.foldOpen[g];
    saveFoldOpen();
    renderSessions(el('c-search').value);
    return;
  }
  const s = state.sessions.find(x => x.username === row.dataset.u);
  if (s && actions.openChat) actions.openChat(s);
}

function toggleSessionOrder(s, kind) {
  const other = kind === 'pin' ? 'bottom' : 'pin';
  const list = state.sessionLayout[kind];
  const idx = list.indexOf(s.username);
  if (idx >= 0) list.splice(idx, 1);
  else {
    const oi = state.sessionLayout[other].indexOf(s.username);
    if (oi >= 0) state.sessionLayout[other].splice(oi, 1);
    list.push(s.username);
  }
  saveSessionLayout();
  renderSessions(el('c-search')?.value || '');
  toast(idx >= 0
    ? (kind === 'pin' ? '已取消置顶' : '已取消置底')
    : (kind === 'pin' ? '已置顶（仅本机）' : '已置底（仅本机）'));
}

function quickExportSession(s) {
  const preset = { account: state.account, chat: s.username, display: s.display };
  sessionStorage.setItem('siwx-export-preset', JSON.stringify(preset));
  go('#/export');
}

export function openSessionMenu(s, x, y) {
  if (!s) return;
  const isPin = state.sessionLayout.pin.includes(s.username);
  const isBottom = state.sessionLayout.bottom.includes(s.username);
  const items = [
    { label: '打开会话', onClick: () => actions.openChat && actions.openChat(s) },
    { label: '复制昵称', onClick: async () => {
        const ok = await copyText(s.display || s.username || '');
        toast(ok ? '已复制昵称' : '复制失败', !ok);
      } },
  ];
  const cat = sessionCategory(s);
  if (cat === 'friend' || cat === 'group') {
    items.push({ label: isPin ? '取消置顶' : '置顶会话', onClick: () => toggleSessionOrder(s, 'pin') });
    items.push({ label: isBottom ? '取消置底' : '置底会话', onClick: () => toggleSessionOrder(s, 'bottom') });
  }
  items.push({ label: '快捷导出该会话', onClick: () => quickExportSession(s) });
  openMenu(items, x, y);
}

export function openSessionMenuForRow(row) {
  if (!row || row.dataset.group) return;
  const s = state.sessions.find(x => x.username === row.dataset.u);
  if (!s) return;
  const r = row.getBoundingClientRect();
  openSessionMenu(s, r.left + 16, r.bottom - 8);
}

function sessionRow(s, extra = '', pinState = '') {
  const initials = (s.display || s.username || '?').slice(0, 2).toUpperCase();
  const cat = sessionCategory(s);
  const selected = state.currentChat && state.currentChat.username === s.username;
  const tag = cat === 'group' ? '群聊'
    : cat !== 'friend' ? sessionCategoryLabel(s)
    : (pinState === 'pin' ? '置顶' : (pinState === 'bottom' ? '置底' : ''));
  return `
    <div class="sess ${extra} ${pinState ? 'sess-' + pinState : ''} ${selected ? 'sel' : ''}" data-u="${esc(s.username)}"
         tabindex="0" role="button" aria-label="会话 ${esc(s.display)}">
      <div class="ava"><span>${esc(initials)}</span>${sessionAvatarHtml(state.account, s.username, state.avaFailed, s.has_avatar)}</div>
      <span class="name">${esc(s.display)}</span>
      <span class="prev">${esc(s.preview || '点击查看详情')}</span>
      <span class="tm">${fmtListTs(s.last_time)}</span>
      <span class="tag">${tag}</span>
    </div>`;
}

/** 搜索关键词解析：默认纯文本子串匹配（忽略大小写），避免昵称含 () / . / + 时误判。
 *  仅显式输入 /pattern/ 或 /pattern/i 语法时按正则解析。 */
function compileKw(kw) {
  const k = (kw || '').trim();
  if (!k) return { type: 'none' };
  const rm = /^\/(.+)\/([i]?)$/.exec(k);
  if (rm) {
    try { return { type: 're', re: new RegExp(rm[1], rm[2] || 'i') }; }
    catch (e) { return { type: 'bad' }; }
  }
  return { type: 'sub', k: k.toLowerCase() };
}

function kwHit(s, ck) {
  if (ck.type === 'none') return true;
  if (ck.type === 'bad') return false;
  if (ck.type === 'sub') {
    return s.display.toLowerCase().includes(ck.k) || s.username.toLowerCase().includes(ck.k);
  }
  return ck.re.test(s.display || '') || ck.re.test(s.username || '');
}

export function renderSessions(kw) {
  const ck = compileKw(kw);
  const kwActive = ck.type !== 'none';
  const visible = state.sessions.filter(s => kwHit(s, ck));
  const normal = [];
  const folded = {};
  SESSION_FOLD_GROUPS.forEach(g => { folded[g.key] = []; });
  const catToGroup = {};
  SESSION_FOLD_GROUPS.forEach(g => g.cats.forEach(c => { catToGroup[c] = g.key; }));
  for (const s of visible) {
    const gk = catToGroup[sessionCategory(s)];
    if (gk) folded[gk].push(s);
    else normal.push(s);
  }
  const pinSet = new Set(state.sessionLayout.pin);
  const bottomSet = new Set(state.sessionLayout.bottom);
  const pinned = normal.filter(s => pinSet.has(s.username))
    .sort((a, b) => state.sessionLayout.pin.indexOf(a.username) - state.sessionLayout.pin.indexOf(b.username));
  const bottomed = normal.filter(s => bottomSet.has(s.username))
    .sort((a, b) => state.sessionLayout.bottom.indexOf(a.username) - state.sessionLayout.bottom.indexOf(b.username));
  const middle = normal.filter(s => !pinSet.has(s.username) && !bottomSet.has(s.username));
  const lines = [];
  lines.push(...pinned.map(s => sessionRow(s, '', 'pin')));
  for (const g of SESSION_FOLD_GROUPS) {
    const items = folded[g.key];
    if (!items.length) continue;
    const open = kwActive || !!state.foldOpen[g.key];
    const latest = Math.max(...items.map(s => s.last_time || 0));
    lines.push(`
      <div class="sess sess-group ${open ? 'open' : ''}" data-group="${g.key}"
           tabindex="0" role="button" aria-label="${esc(g.label)}分组，点击${open ? '收起' : '展开'}">
        <div class="ava"><span>${esc(g.icon)}</span></div>
        <span class="name">${esc(g.label)}</span>
        <span class="prev">${items.length} ${esc(g.unit)} · 点击${open ? '收起' : '展开'}</span>
        <span class="tm">${fmtListTs(latest)}</span>
        <span class="tag">${open ? '收起' : '展开'}</span>
      </div>`);
    if (open) lines.push(...items.map(s => sessionRow(s, 'sess-folded')));
  }
  lines.push(...middle.map(s => sessionRow(s)));
  lines.push(...bottomed.map(s => sessionRow(s, '', 'bottom')));
  el('c-sessions').innerHTML = lines.length ? lines.join('')
    : `<div class="c-empty">${ck.type === 'bad' ? '正则语法有误，请检查表达式' : '没有匹配的会话'}</div>`;
}
