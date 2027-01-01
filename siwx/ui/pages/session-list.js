/* 导出页 / 备份页共用的会话行与折叠分组渲染。 */
const { esc, fmtListTs, sessionCategory, sessionCategoryLabel, SESSION_FOLD_GROUPS, sessionAvatarHtml } = window.SX;

export function sessionRowHtml(s, { account, selected, avaFailed, excluded = false, previewFallback = '' }) {
  const initials = (s.display || s.username || '?').slice(0, 2).toUpperCase();
  const cat = sessionCategory(s);
  const kindTag = cat === 'friend' ? '' : sessionCategoryLabel(s);
  const isSel = selected.has(s.username);
  const isEx = excluded && isSel;
  const exTag = isEx ? '<span class="tag excl-tag">已排除</span>' : '';
  return `
    <label class="e-sess ${isSel ? 'sel' : ''}${isEx ? ' is-excl' : ''}">
      <input type="checkbox" data-u="${esc(s.username)}" ${isSel ? 'checked' : ''}>
      <div class="ava"><span>${esc(initials)}</span>${sessionAvatarHtml(account, s.username, avaFailed, s.has_avatar)}</div>
      <div class="e-body">
        <div class="e-row-top">
          <span class="name">${esc(s.display)}${exTag}</span>
          <span class="tm">${fmtListTs(s.last_time)}</span>
        </div>
        <div class="e-row-bot">
          <span class="prev">${esc(s.preview || previewFallback)}</span>
          ${kindTag ? `<span class="tag kind-tag">${kindTag}</span>` : ''}
        </div>
      </div>
    </label>`;
}

export function renderFoldedSessions(list, { flat = false, kwActive = false, foldOpen = {}, renderRow }) {
  if (!list.length) return '<div class="e-empty">没有匹配的会话</div>';
  if (flat) return list.map(renderRow).join('');
  const folded = {};
  const catToGroup = {};
  for (const g of SESSION_FOLD_GROUPS) {
    folded[g.key] = [];
    for (const c of g.cats) catToGroup[c] = g.key;
  }
  const normal = [];
  for (const s of list) {
    const gk = catToGroup[sessionCategory(s)];
    if (gk) folded[gk].push(s);
    else normal.push(s);
  }
  const lines = [];
  for (const g of SESSION_FOLD_GROUPS) {
    const items = folded[g.key];
    if (!items.length) continue;
    const open = kwActive || !!foldOpen[g.key];
    const latest = Math.max(...items.map(s => s.last_time || 0));
    lines.push(`
      <div class="e-sess e-grp ${open ? 'open' : ''}" data-group="${g.key}"
           tabindex="0" role="button" aria-label="${esc(g.label)}分组，点击${open ? '收起' : '展开'}">
        <div class="ava"><span>${esc(g.icon)}</span></div>
        <div class="e-body">
          <div class="e-row-top">
            <span class="name">${esc(g.label)}</span>
            <span class="tm">${fmtListTs(latest)}</span>
          </div>
          <div class="e-row-bot">
            <span class="prev">${items.length} ${esc(g.unit)} · 点击${open ? '收起' : '展开'}</span>
          </div>
        </div>
      </div>`);
    if (open) lines.push(...items.map(renderRow));
  }
  lines.push(...normal.map(renderRow));
  return lines.join('');
}
