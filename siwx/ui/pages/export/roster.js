/* 导出名单模态框：排除正则、公众号开关、逐人手动覆盖与三态筛选。 */
import {
  state, el, store, loadStore, excludeStoreKey, overrideStoreKey,
  officialStoreKey, imStoreKey, systemStoreKey, nonfriendStoreKey,
  defaultExcluded, isExcluded, rosterList,
  esc, debounce, toast, copyText, sessionCategory, sessionCategoryLabel,
  bindDialogLightDismiss,
} from './state.js';
import { renderSessions, updateCount } from './sessions.js';

export function updateRosterSummary() {
  const list = rosterList();
  const excludedN = list.filter(isExcluded).length;
  const overN = state.overrides.size;
  el('e-roster-count').textContent =
    `共 ${list.length} 人 · 将导出 ${list.length - excludedN} 人` +
    (excludedN ? ` · 排除 ${excludedN} 人` : '') +
    (overN ? ` · 手动改判 ${overN} 人` : '');
  const hint = el('e-roster-hint');
  hint.textContent = state.excludeInvalid ? '正则语法有误，暂不生效'
    : (state.excludeRe ? '排除正则已生效' : '');
  hint.classList.toggle('bad', state.excludeInvalid);
}

export function renderRoster() {
  const list = rosterList();
  const kw = (el('e-roster-search').value || '').trim().toLowerCase();
  const rows = list.filter(s =>
    !kw || (s.display || '').toLowerCase().includes(kw) ||
    (s.username || '').toLowerCase().includes(kw))
    .filter(s => state.rosterFilter === 'all' ||
      (state.rosterFilter === 'in' && !isExcluded(s)) ||
      (state.rosterFilter === 'ex' && isExcluded(s)));
  el('e-roster-list').innerHTML = rows.length ? rows.map(s => {
    const ex = isExcluded(s);
    const over = state.overrides.has(s.username);
    const kindTag = sessionCategory(s) === 'friend' ? '' : sessionCategoryLabel(s);
    let tag = '';
    if (ex) tag = '<span class="tag">已排除</span>';
    else if (over && defaultExcluded(s)) tag = '<span class="tag back">已勾回</span>';
    return `<label class="e-rost${ex ? ' excl' : ''}">` +
      `<input type="checkbox" data-u="${esc(s.username)}" ${ex ? '' : 'checked'}>` +
      `<span class="nm">${esc(s.display || s.username)}</span>` +
      `<span class="uid">${esc(s.username)}</span>` +
      (kindTag ? `<span class="kind">${kindTag}</span>` : '') +
      tag +
      '</label>';
  }).join('') : `<div class="e-empty">${list.length ? '没有匹配的联系人' : '先在左侧勾选要导出的会话'}</div>`;
  updateRosterSummary();
}

/** 编译输入框里的排除正则并刷新列表；顺带持久化到 localStorage */
export function applyExclude() {
  const input = el('e-roster-re');
  const src = input.value.trim();
  state.excludeInvalid = false;
  state.excludeRe = null;
  if (src) {
    try { state.excludeRe = new RegExp(src, 'i'); }
    catch (e) { state.excludeInvalid = true; }
  }
  store(excludeStoreKey(), src && !state.excludeInvalid ? src : null);
  renderRoster();
  updateCount();
}

export function setupRosterModal() {
  const modal = el('e-roster-modal');
  el('e-roster-btn').addEventListener('click', () => {
    renderRoster();
    if (!modal.open) modal.showModal();
  });
  const close = () => { if (modal.open) modal.close(''); };
  el('e-roster-close').addEventListener('click', close);
  bindDialogLightDismiss(modal);
  el('e-roster-re').value = loadStore(excludeStoreKey()) || '';
  el('e-roster-re').addEventListener('input', applyExclude);
  state.rosterSearchDebounced = debounce(renderRoster, 140);
  el('e-roster-search').addEventListener('input', state.rosterSearchDebounced);
  el('e-roster-list').addEventListener('change', (ev) => {
    const cb = ev.target;
    if (!cb || cb.tagName !== 'INPUT' || cb.type !== 'checkbox') return;
    const u = cb.dataset.u;
    const s = rosterList().find(x => x.username === u);
    if (!s) return;
    // 只存与默认判定不同的覆盖项：勾回默认状态时自动移除，避免 Map 越积越大
    if (cb.checked !== !defaultExcluded(s)) state.overrides.set(s.username, cb.checked);
    else state.overrides.delete(s.username);
    store(overrideStoreKey(), JSON.stringify([...state.overrides]));
    const row = cb.closest('.e-rost');
    if (row) {
      const ex = isExcluded(s);
      const over = state.overrides.has(s.username);
      row.classList.toggle('excl', ex);
      row.querySelector('.tag')?.remove();
      if (ex) row.insertAdjacentHTML('beforeend', '<span class="tag">已排除</span>');
      else if (over && defaultExcluded(s)) row.insertAdjacentHTML('beforeend', '<span class="tag back">已勾回</span>');
      // 「将导出 / 被排除」筛选态下改判后该行不再匹配：立即移除，空则补空态
      if (state.rosterFilter !== 'all') {
        const stillMatches = state.rosterFilter === 'in' ? !ex : ex;
        if (!stillMatches) {
          row.remove();
          const box = el('e-roster-list');
          if (box && !box.querySelector('.e-rost')) {
            box.innerHTML = `<div class="e-empty">${rosterList().length ? '没有匹配的联系人' : '先在左侧勾选要导出的会话'}</div>`;
          }
        }
      }
    }
    updateRosterSummary();
    updateCount();
  });
  el('e-roster-chips').querySelectorAll('.chip').forEach(c => {
    c.addEventListener('click', () => {
      state.rosterFilter = c.dataset.f;
      el('e-roster-chips').querySelectorAll('.chip')
        .forEach(x => x.classList.toggle('on', x === c));
      renderRoster();
    });
  });
  el('e-roster-reset').addEventListener('click', () => {
    if (!state.overrides.size) { toast('没有手动改判记录'); return; }
    state.overrides.clear();
    store(overrideStoreKey(), null);
    renderRoster();
    updateCount();
    toast('已清除全部手动改判，恢复默认判定');
  });
  el('e-roster-copy').addEventListener('click', async () => {
    const lines = rosterList().filter(s => !isExcluded(s))
      .map(s => s.display || s.username);
    if (!lines.length) { toast('名单为空，先在左侧勾选会话', true); return; }
    const ok = await copyText(lines.join('\n'));
    toast(ok ? `已复制 ${lines.length} 个联系人（每行一个）` : '复制失败', !ok);
  });
  try { state.overrides = new Map(JSON.parse(loadStore(overrideStoreKey()) || '[]')); }
  catch (e) { state.overrides = new Map(); }
  applyExclude();  // 恢复上次的正则并渲染计数
}

/** 类型排除开关：按账号持久化，改动即刻反映到名单与左侧标记 */
export function applyExcludeToggles() {
  const defs = [
    ['e-noofficial', officialStoreKey],
    ['e-noim', imStoreKey],
    ['e-nosystem', systemStoreKey],
    ['e-nononfriend', nonfriendStoreKey],
  ];
  for (const [id, keyFn] of defs) {
    const cb = el(id);
    if (!cb) continue;
    const saved = loadStore(keyFn());
    cb.checked = saved == null ? true : saved === '1';
    cb.addEventListener('change', () => {
      store(keyFn(), cb.checked ? '1' : '0');
      renderSessions();
      renderRoster();
      updateCount();
    });
  }
  // 恢复持久化值发生在名单首次渲染之后，这里补一次刷新让判定与开关同步
  renderRoster();
  updateCount();
}
