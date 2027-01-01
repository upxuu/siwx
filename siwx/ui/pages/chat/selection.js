/* 多选与统计模块：多选模式、连选/范围菜单、复制与按钮闪字、副标题、会话统计弹层。 */
import { state, el, gone, msgKey, openMenu, esc, fetchJSON, fmtTs, copyText, toast } from './state.js';
import { messageCopyText } from './render.js';

export function setSelectionMode(on) {
  state.selectionMode = !!on;
  if (!state.selectionMode) {
    state.selectedKeys.clear();
    state.rangeAnchorKey = null;
  }
  el('chat-wrap')?.classList.toggle('selecting', state.selectionMode);
  el('c-select')?.classList.toggle('hidden', state.selectionMode);
  el('c-copy-selected')?.classList.toggle('hidden', !state.selectionMode);
  el('c-cancel-select')?.classList.toggle('hidden', !state.selectionMode);
  refreshSelectionUI();
}

export function toggleMessageSelection(key, range) {
  if (!key) return;
  if (range && state.rangeAnchorKey) {
    const a = state.loadedMessages.findIndex(m => msgKey(m) === state.rangeAnchorKey);
    const b = state.loadedMessages.findIndex(m => msgKey(m) === key);
    if (a >= 0 && b >= 0) {
      const [lo, hi] = a < b ? [a, b] : [b, a];
      for (let i = lo; i <= hi; i++) state.selectedKeys.add(msgKey(state.loadedMessages[i]));
    }
  } else if (state.selectedKeys.has(key)) {
    state.selectedKeys.delete(key);
    state.rangeAnchorKey = key;
  } else {
    state.selectedKeys.add(key);
    state.rangeAnchorKey = key;
  }
  refreshSelectionUI();
}

export function refreshSelectionUI() {
  el('c-msgs')?.querySelectorAll('.m-row[data-key]').forEach(row => {
    row.classList.toggle('selected', state.selectedKeys.has(row.dataset.key));
  });
  // 「选择到这里」横线只在多选且有锚点时出现：没有起点，连选无意义
  el('chat-wrap')?.classList.toggle('has-anchor',
    !!state.selectionMode && !!state.rangeAnchorKey);
  const n = state.selectedKeys.size;
  const btn = el('c-copy-selected');
  if (btn) {
    btn.textContent = n ? `复制所选 ${n}` : '复制所选';
    btn.disabled = !n;
  }
  // 多选状态下把导出按钮变成「导出所选」，让范围联动可见
  const ex = el('c-export');
  if (ex) ex.textContent = (state.selectionMode && n) ? `导出所选 ${n}` : '导出';
}

/* ── 多选范围菜单（微信式「选择以上 / 以下」）────────────────── */
/** 「选择到这里」：把锚点到本条之间的消息整段选中。
 *
 *  规则（与微信多选的心智一致）：
 *   - 还没有锚点（刚进多选没点过）→ 这一下就成为起点，只选本条；
 *   - 已有锚点 → 选中 [锚点, 本条] 区间；若该区间**已全部选中**则整段取消，
 *     这样同一条横线反复点就是"选进来 / 退回去"；
 *   - 锚点保持不变，方便继续点更远的横线扩大范围。
 */
export function selectTo(key) {
  const b = state.loadedMessages.findIndex(m => msgKey(m) === key);
  if (b < 0) return;
  const anchor = state.rangeAnchorKey
    ? state.loadedMessages.findIndex(m => msgKey(m) === state.rangeAnchorKey)
    : -1;
  if (anchor < 0) {
    state.selectedKeys.add(key);
    state.rangeAnchorKey = key;
    refreshSelectionUI();
    return;
  }
  const lo = Math.min(anchor, b);
  const hi = Math.max(anchor, b);
  const keys = [];
  for (let i = lo; i <= hi; i++) keys.push(msgKey(state.loadedMessages[i]));
  const allPicked = keys.every(k => state.selectedKeys.has(k));
  keys.forEach(k => (allPicked ? state.selectedKeys.delete(k) : state.selectedKeys.add(k)));
  refreshSelectionUI();
}

function rangeSelect(key, dir, add) {
  const idx = state.loadedMessages.findIndex(m => msgKey(m) === key);
  if (idx < 0) return;
  const lo = dir === 'above' ? 0 : idx;
  const hi = dir === 'above' ? idx : state.loadedMessages.length - 1;
  for (let i = lo; i <= hi; i++) {
    const k = msgKey(state.loadedMessages[i]);
    if (add) state.selectedKeys.add(k);
    else state.selectedKeys.delete(k);
  }
  state.rangeAnchorKey = key;
  refreshSelectionUI();
}

export function openRangeMenu(key, x, y) {
  const idx = state.loadedMessages.findIndex(m => msgKey(m) === key);
  if (idx < 0) return;
  const picked = state.selectedKeys.has(key);
  const items = [
    { label: picked ? '取消选择这条' : '选择这条', onClick: () => toggleMessageSelection(key, false) },
    { label: '选择以上（含这条）', disabled: idx === 0, onClick: () => rangeSelect(key, 'above', true) },
    { label: '选择以下（含这条）', disabled: idx === state.loadedMessages.length - 1, onClick: () => rangeSelect(key, 'below', true) },
    { label: '取消以上', disabled: idx === 0, onClick: () => rangeSelect(key, 'above', false) },
    { label: '取消以下', disabled: idx === state.loadedMessages.length - 1, onClick: () => rangeSelect(key, 'below', false) },
    { label: `全选已载入（${state.loadedMessages.length} 条）`, onClick: () => {
        state.loadedMessages.forEach(m => state.selectedKeys.add(msgKey(m)));
        refreshSelectionUI();
      } },
  ];
  if (state.selectedKeys.size) {
    items.push({ label: '清空已选', onClick: () => { state.selectedKeys.clear(); state.rangeAnchorKey = null; refreshSelectionUI(); } });
  }
  if (state.hasMore) {
    items.push({ note: '更早的消息还没载入，范围仅对已载入部分生效；向上滚动可加载更早消息。' });
  }
  openMenu(items, x, y);
}

export async function copySelectedMessages() {
  const picked = state.loadedMessages.filter(m => state.selectedKeys.has(msgKey(m)));
  if (!picked.length) return;
  await copyWithFlash(el('c-copy-selected'), picked.map(messageCopyText).join('\n'), '已复制所选');
}

/** SX.copyText + 按钮闪字反馈；失败走全局 toast（不再 window.alert） */
export async function copyWithFlash(btn, text, doneText) {
  try {
    await copyText(text);
    flashButton(btn, doneText || '已复制');
  } catch (e) {
    toast('复制失败：' + (e.message || e), true);
  }
}

function flashButton(btn, text) {
  if (!btn) return;
  // 1 秒内重复闪字（如多选连点多条）：复位到基础文案再闪，避免「已复制」被当成基础文案永久残留
  if (btn._flashTimer) {
    clearTimeout(btn._flashTimer);
    btn.textContent = btn._flashBase ?? btn.textContent;
  }
  btn._flashBase = btn._flashBase ?? btn.textContent;
  btn.textContent = text;
  btn.classList.add('copied');
  btn._flashTimer = setTimeout(() => {
    btn._flashTimer = null;
    btn.textContent = btn._flashBase;
    delete btn._flashBase;
    btn.classList.remove('copied');
  }, 1000);
}

export function updateSubtitle() {
  if (!state.currentChat) return;
  const type = state.currentChat.is_group ? '群聊' : '私聊';
  let more = '';
  if (state.hasMore && state.hasNewer) more = ' · 两侧都有未载入消息';
  else if (state.hasMore) more = ' · 向上滚动加载更早';
  else if (state.hasNewer) more = ' · 点击底部按钮加载之后的消息';
  el('c-sub').textContent = `${type} · 已载入 ${state.loadedMessages.length} 条${more}`;
}

/* ── 会话统计弹层（原生 <dialog> + closedby="any"）─────────────── */
export async function openStatsModal() {
  if (!state.currentChat) return;
  const chat = state.currentChat;
  const seq = state.loadSeq;
  const modal = el('c-stats-modal');
  const body = el('c-stats-body');
  if (!modal.open) modal.showModal();
  body.innerHTML = '<div class="c-loading">正在统计这个会话…</div>';
  try {
    const d = await fetchJSON(`/api/chat/stats?account=${encodeURIComponent(state.account)}&chat=${encodeURIComponent(chat.username)}`);
    if (gone() || !modal.open || seq !== state.loadSeq || chat !== state.currentChat) return;
    body.innerHTML = renderStats(d);
  } catch (e) {
    if (!gone() && modal.open && seq === state.loadSeq && chat === state.currentChat) {
      body.innerHTML = `<div class="c-empty">统计失败：${esc(e.message)}</div>`;
    }
  }
}

export function closeStatsModal() {
  const modal = el('c-stats-modal');
  if (modal && modal.open) modal.close('');
}

function renderStats(d) {
  const typeRows = (d.types || []).slice(0, 8).map(x =>
    `<div class="stat-line"><span>${esc(x.label)}</span><b>${x.count}</b></div>`).join('');
  return `
    <div class="stat-grid">
      <div class="stat-card"><span>消息总数</span><b>${d.total || 0}</b></div>
      <div class="stat-card"><span>我发送</span><b>${d.sent || 0}</b></div>
      <div class="stat-card"><span>对方/群成员</span><b>${d.received || 0}</b></div>
      <div class="stat-card"><span>活跃天数</span><b>${d.active_days || 0}</b></div>
    </div>
    <div class="stat-section">
      <div class="stat-title">时间跨度</div>
      <p>${fmtTs(d.first_ts)} — ${fmtTs(d.last_ts)}</p>
      <p>最活跃日期：${esc(d.busiest_day?.day || '-')}（${d.busiest_day?.count || 0} 条）</p>
      <p>最活跃时段：${d.busiest_hour == null ? '-' : `${d.busiest_hour}:00`} 左右</p>
    </div>
    <div class="stat-section">
      <div class="stat-title">类型分布</div>
      ${typeRows || '<p class="dim">暂无类型数据</p>'}
    </div>`;
}
