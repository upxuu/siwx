/* stories-in-wx 命令面板 + 全局快捷键注册表（窗口级，零依赖）
 *
 * 对标 OpenCode switcher / Kimi keymap：
 *   - 动作注册表：register({ id, scope, label, keys, keywords, run })；
 *   - 全局键盘守卫：忽略 e.defaultPrevented / IME 组合输入 / e.repeat，
 *     以及模态弹层（dialog[open]、免责声明、向导、导览、账号弹层）打开时的
 *     冲突快捷键；
 *   - 快捷键：Ctrl/Cmd+K 命令面板、Ctrl/Cmd+P 快速切页/账号、
 *     Ctrl/Cmd+B 折叠侧栏、Ctrl/Cmd+, 打开设置、/ 聚焦当前页搜索框、
 *     Alt+1..8 直达内置页面；
 *   - 面板使用原生 <dialog>：轻量 fuzzy 过滤，分组（最近使用 / 页面 / 账号 /
 *     快捷动作），支持 > 仅动作、@ 仅账号，方向键 / Home / End / Enter / Esc，
 *     关闭时归还焦点，底部 <kbd> 键帽提示。
 *
 * 依赖 common.js 暴露的 window.SX（icon/toast/listAccounts/getAccount/setAccount），
 * 与 app.js 的 window.__sxSidebar（折叠侧栏）、window.__sxOnboarding、
 * window.__sxDisclaimer、window.__sxTour 协作；未加载时均安全降级。
 */
(function () {
  'use strict';

  const isMac = /Mac|iPhone|iPad|iPod/i.test((navigator.platform || '') + ' ' + (navigator.userAgent || ''));
  const MOD_LABEL = isMac ? '⌘' : 'Ctrl';
  const RECENT_KEY = 'siwx-cmd-recent';
  const MAX_RECENT = 5;
  const BUILTIN_PAGES = ['chat', 'sns', 'stats', 'export', 'backup', 'mcp', 'logs', 'settings'];
  const PAGE_LABELS = {
    chat: '聊天查看', sns: '朋友圈', stats: '聊天统计', export: '导出',
    backup: '加密备份', mcp: 'MCP', logs: '日志', settings: '设置',
  };
  const SETTINGS_SECTIONS = [
    { id: 'common', label: '常用', hint: '日志、缓存、导览与关于', keywords: 'common general logs cache privacy tour about 常用 日志 缓存 导览 隐私 关于' },
    { id: 'datasource', label: '数据源与提取', hint: '数据目录与账号提取', keywords: 'datasource data source extract accounts 数据源 提取 账号 目录' },
    { id: 'backup', label: '备份与更新', hint: '更新、自动同步与媒体备份', keywords: 'backup update version media auto sync 备份 更新 版本 媒体 自动刷新 同步' },
    { id: 'plugins', label: '插件', hint: '管理已安装插件', keywords: 'plugins plugin 插件 设置' },
    { id: 'danger', label: '数据清理', hint: '清理本地缓存与密钥', keywords: 'danger clear cache keys 清理 清除 缓存 密钥 重置' },
  ];
  let sessionCache = { account: null, items: [], loading: false, loaded: false, reqSeq: 0 };

  let actions = [];          // 注册表：[{ id, scope, label, keys, keywords, hint, icon, run }]
  let recentIds = [];
  let palette = null;        // 懒建的 <dialog> 结构
  let lastFocus = null;
  let optSeq = 0;

  function sx() { return window.SX || null; }

  /* ── 动作注册表 ───────────────────────────────────────────── */
  function register(def) {
    if (!def || !def.id || typeof def.run !== 'function') return () => {};
    const action = {
      id: String(def.id),
      scope: def.scope || 'action',
      label: String(def.label || def.id),
      keys: def.keys || '',
      keywords: def.keywords || '',
      hint: def.hint || '',
      icon: def.icon || 'command',
      run: def.run,
    };
    const i = actions.findIndex(a => a.id === action.id);
    if (i >= 0) actions[i] = action;
    else actions.push(action);
    return () => unregister(action.id);
  }
  function unregister(id) {
    const key = String(id || '');
    actions = actions.filter(a => a.id !== key);
  }

  /* ── 最近使用（localStorage 持久化）──────────────────────── */
  function loadRecent() {
    try {
      const arr = JSON.parse(localStorage.getItem(RECENT_KEY) || '[]');
      if (Array.isArray(arr)) recentIds = arr.filter(x => typeof x === 'string').slice(0, MAX_RECENT);
    } catch (e) { recentIds = []; }
  }
  function rememberRecent(id) {
    if (!id) return;
    recentIds = [String(id), ...recentIds.filter(x => x !== String(id))].slice(0, MAX_RECENT);
    try { localStorage.setItem(RECENT_KEY, JSON.stringify(recentIds)); } catch (e) { /* 忽略 */ }
  }

  /* ── 轻量 fuzzy 过滤：子串命中优先，否则按子序列打分 ───────── */
  function fuzzyScore(text, query) {
    const t = String(text || '').toLowerCase();
    const q = String(query || '').toLowerCase().trim();
    if (!q) return 1;
    const idx = t.indexOf(q);
    if (idx >= 0) return 1000 - idx * 4 - (t.length - q.length);
    let ti = 0;
    let streak = 0;
    let score = 0;
    for (let qi = 0; qi < q.length; qi++) {
      const ch = q[qi];
      if (ch === ' ') { streak = 0; continue; }
      const found = t.indexOf(ch, ti);
      if (found < 0) return -1;
      streak++;
      score += streak * 3 - Math.min(found - ti, 8);
      ti = found + 1;
    }
    return score;
  }

  function parseQuery(raw) {
    const s = String(raw || '').trim();
    if (s.startsWith('>')) return { filter: 'action', q: s.slice(1).trim() };
    if (s.startsWith('@')) return { filter: 'account', q: s.slice(1).trim() };
    return { filter: 'all', q: s };
  }

  /* ── 动作/页面/账号条目构建（每次打开实时读取，插件页与账号自动刷新）── */
  function cleanWxid(wxid) {
    try {
      if (window.__sxAccount && typeof window.__sxAccount.clean === 'function') {
        return window.__sxAccount.clean(wxid);
      }
    } catch (e) { /* 忽略 */ }
    return String(wxid || '');
  }

  function menuLabel(a, id) {
    const spans = Array.from(a.querySelectorAll('span'));
    const hit = spans.find(s => !s.classList.contains('ico') && !s.classList.contains('nav-badge'));
    const txt = hit ? hit.textContent.trim() : '';
    return txt || PAGE_LABELS[id] || id;
  }

  function buildItems() {
    const items = [];
    const seenPages = new Set();
    document.querySelectorAll('#menu a[data-page]').forEach(a => {
      const id = a.dataset.page;
      if (!id || seenPages.has(id)) return;
      seenPages.add(id);
      const bi = BUILTIN_PAGES.indexOf(id);
      items.push({
        id: 'page:' + id, kind: 'page', label: menuLabel(a, id),
        sub: a.dataset.plugin === '1' ? '插件页面' : '跳转页面',
        keys: bi >= 0 ? `Alt+${bi + 1}` : '',
        keywords: `${id} ${PAGE_LABELS[id] || ''} 页面 跳转 打开`,
        icon: 'page',
        run: () => goPage(id),
      });
    });
    // 菜单尚未渲染时兜底内置页面
    BUILTIN_PAGES.forEach((id, bi) => {
      if (seenPages.has(id)) return;
      items.push({
        id: 'page:' + id, kind: 'page', label: PAGE_LABELS[id] || id,
        sub: '跳转页面', keys: `Alt+${bi + 1}`,
        keywords: `${id} ${PAGE_LABELS[id] || ''} 页面 跳转 打开`,
        icon: 'page', run: () => goPage(id),
      });
    });

    const S = sx();
    let curAcc = null;
    try { curAcc = (S && typeof S.getAccount === 'function') ? S.getAccount() : null; } catch (e) { curAcc = null; }
    if (S && typeof S.listAccounts === 'function') {
      let accounts = [];
      try { accounts = S.listAccounts() || []; } catch (e) { accounts = []; }
      accounts.forEach(a => {
        const wxid = a && typeof a === 'object' ? a.wxid : a;
        if (!wxid) return;
        const clean = cleanWxid(wxid) || String(wxid);
        const isCur = String(wxid) === String(curAcc || '');
        items.push({
          id: 'account:' + wxid, kind: 'account', label: clean,
          sub: isCur ? `当前账号 · ${wxid}` : String(wxid),
          keywords: `${wxid} ${clean} 账号 切换 微信号`,
          icon: 'user',
          run: () => { if (S && typeof S.setAccount === 'function') S.setAccount(wxid); },
        });
      });
    }

    actions.forEach(a => {
      const isAction = a.scope !== 'page' && a.scope !== 'account';
      if (!isAction) return;
      items.push({
        id: a.id, kind: 'action', label: a.label, sub: a.hint || '',
        keys: a.keys || '', keywords: a.keywords || '', icon: a.icon || 'command',
        run: a.run,
      });
    });

    // 会话快速直达（严格校验账号归属，切换账号后绝不显示旧账号会话）
    if (curAcc && sessionCache.account === curAcc && sessionCache.items.length) {
      sessionCache.items.forEach(s => {
        if (!s || !s.username) return;
        const name = s.display || s.username;
        const catLabel = (window.SX && window.SX.sessionCategoryLabel)
          ? window.SX.sessionCategoryLabel(s) : (s.is_group ? '群聊' : '私聊');
        items.push({
          id: 'chat:' + s.username, kind: 'chat', label: name,
          sub: `${catLabel} · 打开对话`,
          keywords: `${name} ${s.username} 会话 聊天`,
          icon: 'page',
          run: () => {
            try { sessionStorage.setItem('siwx-chat-jump-u', s.username); } catch (e) { /* 忽略 */ }
            if (location.hash === '#/chat') {
              window.dispatchEvent(new CustomEvent('siwx:chat-jump', { detail: s.username }));
            } else {
              goPage('chat');
            }
          },
        });
      });
    }
    return items;
  }

  /* ── 面板 DOM（原生 <dialog>，懒建一次）──────────────────── */
  function ensurePalette() {
    if (palette) return palette;
    const S = sx();
    const iconHtml = (name, size) => (S && S.icon ? S.icon(name, size) : '');

    const dlg = document.createElement('dialog');
    dlg.className = 'cmd-palette';
    dlg.setAttribute('closedby', 'any');
    dlg.setAttribute('aria-label', '命令面板');

    const card = document.createElement('div');
    card.className = 'cmd-card';

    const searchRow = document.createElement('div');
    searchRow.className = 'cmd-search';
    const searchIco = document.createElement('span');
    searchIco.className = 'cmd-search-ico';
    searchIco.setAttribute('aria-hidden', 'true');
    searchIco.innerHTML = iconHtml('search', 16);
    const input = document.createElement('input');
    input.type = 'text';
    input.id = 'cmd-input';
    input.className = 'cmd-input';
    input.setAttribute('role', 'combobox');
    input.setAttribute('aria-expanded', 'true');
    input.setAttribute('aria-controls', 'cmd-list');
    input.setAttribute('aria-autocomplete', 'list');
    input.setAttribute('aria-label', '搜索命令、页面或账号');
    input.setAttribute('autocomplete', 'off');
    input.spellcheck = false;
    input.placeholder = '搜索页面、账号或操作…';
    searchRow.append(searchIco, input);

    const list = document.createElement('div');
    list.id = 'cmd-list';
    list.className = 'cmd-list';
    list.setAttribute('role', 'listbox');
    list.setAttribute('aria-label', '命令列表');

    const empty = document.createElement('div');
    empty.className = 'cmd-empty';
    empty.hidden = true;
    empty.textContent = '没有匹配项';

    const foot = document.createElement('div');
    foot.className = 'cmd-foot';
    foot.setAttribute('aria-hidden', 'true');
    foot.innerHTML =
      '<span><kbd>↑</kbd><kbd>↓</kbd> 选择</span>' +
      '<span><kbd>Home</kbd><kbd>End</kbd> 首尾</span>' +
      '<span><kbd>↵</kbd> 执行</span>' +
      '<span><kbd>Esc</kbd> 关闭</span>' +
      '<span><kbd>&gt;</kbd> 仅动作</span>' +
      '<span><kbd>@</kbd> 仅账号</span>';

    card.append(searchRow, list, empty, foot);
    dlg.appendChild(card);
    document.body.appendChild(dlg);

    palette = {
      dlg, input, list, empty, foot,
      mode: 'all', activeIndex: -1, flat: [], pendingRestore: true,
    };

    let composing = false;
    input.addEventListener('compositionstart', () => { composing = true; });
    input.addEventListener('compositionend', () => {
      composing = false;
      if (!palette) return;
      renderPalette();
      setActive(0);
    });
    input.addEventListener('input', (ev) => {
      if (!palette || composing || ev.isComposing) return;
      renderPalette();
      setActive(0);
    });
    input.addEventListener('keydown', onPaletteKey);
    dlg.addEventListener('cancel', (ev) => {
      ev.preventDefault();
      closePalette(true);
    });
    dlg.addEventListener('close', () => {
      document.documentElement.classList.remove('cmd-open');
      const restore = palette ? palette.pendingRestore !== false : true;
      if (palette) palette.pendingRestore = true;
      const target = lastFocus;
      lastFocus = null;
      if (restore && target && target.isConnected && typeof target.focus === 'function') {
        try { target.focus({ preventScroll: true }); } catch (e) { /* 忽略 */ }
      }
    });
    dlg.addEventListener('click', (ev) => {
      if (ev.target === dlg) closePalette(true);
    });
    if (S && typeof S.bindDialogLightDismiss === 'function') {
      try { S.bindDialogLightDismiss(dlg); } catch (e) { /* 忽略 */ }
    }
    return palette;
  }

  function renderPalette() {
    if (!palette) return;
    const all = buildItems();
    const raw = palette.input.value;
    const { filter, q } = parseQuery(raw);

    let pool = all;
    if (filter === 'action') pool = all.filter(it => it.kind === 'action');
    else if (filter === 'account') pool = all.filter(it => it.kind === 'account');
    else if (palette.mode === 'switch') pool = all.filter(it => it.kind === 'page' || it.kind === 'account');

    const scored = [];
    pool.forEach(it => {
      const hay = `${it.label} ${it.sub || ''} ${it.keywords || ''}`;
      const score = fuzzyScore(hay, q);
      if (score >= 0) scored.push({ it, score });
    });
    if (q) scored.sort((a, b) => b.score - a.score || a.it.label.localeCompare(b.it.label));
    const ordered = scored.map(x => x.it);

    const groups = [];
    if (!q && filter === 'all') {
      const recent = [];
      const seen = new Set();
      recentIds.forEach(id => {
        const it = ordered.find(x => x.id === id);
        if (it && !seen.has(it.id)) { recent.push(it); seen.add(it.id); }
      });
      if (recent.length) groups.push({ name: '最近使用', items: recent.slice(0, MAX_RECENT) });
    }
    [['page', '页面'], ['account', '账号'], ['action', '快捷动作']].forEach(([kind, name]) => {
      const list = ordered.filter(it => it.kind === kind);
      if (list.length) groups.push({ name, items: list });
    });
    if (q && filter === 'all') {
      const chats = ordered.filter(it => it.kind === 'chat').slice(0, 8);
      if (chats.length) groups.unshift({ name: '会话', items: chats });
    }

    palette.flat = [];
    palette.list.replaceChildren();
    let idx = 0;
    groups.forEach(g => {
      const hdr = document.createElement('div');
      hdr.className = 'cmd-group';
      hdr.setAttribute('role', 'presentation');
      hdr.textContent = g.name;
      palette.list.appendChild(hdr);
      g.items.forEach(it => {
        const myIdx = idx++;
        const row = document.createElement('button');
        row.type = 'button';
        row.className = 'cmd-item';
        row.id = `cmd-opt-${++optSeq}`;
        row.setAttribute('role', 'option');
        row.setAttribute('tabindex', '-1');
        row.setAttribute('aria-selected', 'false');
        row.dataset.idx = String(myIdx);

        const ico = document.createElement('span');
        ico.className = 'cmd-item-ico';
        ico.setAttribute('aria-hidden', 'true');
        const S = sx();
        ico.innerHTML = (S && S.icon) ? S.icon(it.icon || 'command', 15) : '';

        const label = document.createElement('span');
        label.className = 'cmd-item-label';
        label.textContent = it.label;
        const sub = document.createElement('span');
        sub.className = 'cmd-item-sub';
        sub.textContent = it.sub || '';

        row.append(ico, label, sub);
        if (it.keys) {
          const k = document.createElement('kbd');
          k.textContent = it.keys;
          row.appendChild(k);
        }
        row.addEventListener('mousemove', (ev) => {
          if (!palette) return;
          if (palette.lastMx === ev.clientX && palette.lastMy === ev.clientY) return;
          palette.lastMx = ev.clientX;
          palette.lastMy = ev.clientY;
          if (palette.activeIndex !== myIdx) setActive(myIdx);
        });
        row.addEventListener('click', () => runFlat(myIdx));
        palette.flat.push({ item: it, node: row });
        palette.list.appendChild(row);
      });
    });

    const none = palette.flat.length === 0;
    palette.empty.hidden = !none;
    palette.empty.textContent = raw.trim()
      ? `没有与「${raw.trim()}」匹配的命令`
      : '暂无可选项';
    if (none) {
      palette.input.removeAttribute('aria-activedescendant');
      palette.activeIndex = -1;
    }
  }

  function setActive(i) {
    if (!palette) return;
    const flat = palette.flat;
    if (!flat.length) {
      palette.activeIndex = -1;
      palette.input.removeAttribute('aria-activedescendant');
      return;
    }
    const next = ((i % flat.length) + flat.length) % flat.length;
    palette.activeIndex = next;
    flat.forEach((f, k) => {
      const on = k === next;
      f.node.classList.toggle('on', on);
      f.node.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    const cur = flat[next];
    palette.input.setAttribute('aria-activedescendant', cur.node.id);
    if (cur.node.scrollIntoView) {
      try { cur.node.scrollIntoView({ block: 'nearest' }); } catch (e) { /* 忽略 */ }
    }
  }

  function onPaletteKey(ev) {
    if (!palette) return;
    const flat = palette.flat;
    if (ev.isComposing || ev.keyCode === 229) return;
    if (ev.key === 'Escape') {
      ev.preventDefault();
      ev.stopPropagation();
      closePalette(true);
      return;
    }
    if (ev.key === 'ArrowDown') {
      ev.preventDefault();
      setActive(palette.activeIndex < 0 ? 0 : palette.activeIndex + 1);
      return;
    }
    if (ev.key === 'ArrowUp') {
      ev.preventDefault();
      setActive(palette.activeIndex < 0 ? flat.length - 1 : palette.activeIndex - 1);
      return;
    }
    if (ev.key === 'Home') { ev.preventDefault(); setActive(0); return; }
    if (ev.key === 'End') { ev.preventDefault(); setActive(flat.length - 1); return; }
    if (ev.key === 'Enter') {
      ev.preventDefault();
      if (palette.activeIndex >= 0 && flat[palette.activeIndex]) runFlat(palette.activeIndex);
      return;
    }
    if (ev.key === 'Tab') {
      ev.preventDefault();
      palette.input.focus();
    }
  }

  function runFlat(index) {
    if (!palette) return;
    const entry = palette.flat[index];
    if (!entry) return;
    rememberRecent(entry.item.id);
    // 传 false：避免 <dialog>.close() 的异步 close 事件把焦点抢回旧元素
    closePalette(false);
    try { entry.item.run(); } catch (e) { /* 动作失败不影响面板 */ }
  }

  function openPalette(mode = 'all') {
    ensurePalette();
    lastFocus = document.activeElement;
    palette.mode = mode === 'switch' ? 'switch' : 'all';
    palette.input.value = '';
    palette.input.placeholder = palette.mode === 'switch'
      ? '快速切换页面或账号…'
      : '搜索页面、账号或操作…';
    palette.dlg.setAttribute('aria-label', palette.mode === 'switch' ? '快速切换' : '命令面板');
    palette.activeIndex = -1;
    if (!palette.dlg.open) {
      try { palette.dlg.showModal(); } catch (e) { return; }
    }
    document.documentElement.classList.add('cmd-open');
    renderPalette();
    setActive(0);
    palette.input.focus();
    if (palette.input.select) palette.input.select();
    ensureSessionsLoaded();
  }

  async function ensureSessionsLoaded() {
    const S = sx();
    const acc = S && typeof S.getAccount === 'function' ? S.getAccount() : null;
    if (!acc) return;
    if (sessionCache.account === acc && (sessionCache.loaded || sessionCache.loading)) return;
    // 切换账号时立即清空旧会话，防止面板短暂显示旧账号数据
    if (sessionCache.account !== acc) {
      sessionCache.items = [];
      sessionCache.loaded = false;
      sessionCache.account = acc;
    }
    const seq = ++sessionCache.reqSeq;
    sessionCache.loading = true;
    try {
      const r = await fetch(`/api/chat/sessions?account=${encodeURIComponent(acc)}`);
      if (!r.ok) return;
      const d = await r.json();
      const nowAcc = S && typeof S.getAccount === 'function' ? S.getAccount() : null;
      if (seq !== sessionCache.reqSeq || nowAcc !== acc) return;
      sessionCache.items = Array.isArray(d && d.sessions) ? d.sessions.slice(0, 120) : [];
      sessionCache.loaded = true;
      if (palette && palette.dlg && palette.dlg.open) {
        const prevIdx = palette.activeIndex;
        renderPalette();
        setActive(prevIdx >= 0 ? prevIdx : 0);
      }
    } catch (e) {
      /* 忽略：下次打开面板可重试 */
    } finally {
      if (seq === sessionCache.reqSeq) sessionCache.loading = false;
    }
  }

  function closePalette(restore = true) {
    if (!palette || !palette.dlg.open) return;
    palette.pendingRestore = restore !== false;
    palette.dlg.close('close');
  }

  /* ── 快捷动作实现 ─────────────────────────────────────────── */
  function goPage(name) {
    const target = '#/' + name;
    if (location.hash === target) return;
    location.hash = target;
  }

  function jumpSettingsSection(sec) {
    if (!SETTINGS_SECTIONS.some(x => x.id === sec)) return;
    const target = `#/settings/${sec}`;
    if (location.hash === target) {
      try { window.dispatchEvent(new HashChangeEvent('hashchange')); }
      catch (e) { window.dispatchEvent(new Event('hashchange')); }
      return;
    }
    // 已处于设置页时只改 hash，由 settings.js 监听 hashchange 切区并高亮
    if (location.hash && location.hash.startsWith('#/settings')) {
      location.hash = target;
      return;
    }
    location.hash = target;
  }

  function toggleSidebar() {
    if (window.__sxSidebar && typeof window.__sxSidebar.toggle === 'function') {
      window.__sxSidebar.toggle();
      return;
    }
    const collapsed = document.documentElement.dataset.side === 'collapsed';
    document.documentElement.dataset.side = collapsed ? '' : 'collapsed';
    try { localStorage.setItem('siwx-side-collapsed', collapsed ? '0' : '1'); } catch (e) { /* 忽略 */ }
  }

  function toggleTheme() {
    const btn = document.getElementById('side-theme');
    if (btn) btn.click();
  }

  function isEditable(el) {
    if (!el || !el.tagName) return false;
    const tag = el.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
    if (el.isContentEditable) return true;
    return false;
  }

  function findSearchInput() {
    const view = document.getElementById('view');
    if (!view) return null;
    const selectors = [
      'input[type="search"]',
      'input[data-search]',
      'input[id$="-search"]',
      'input[placeholder*="搜索"]',
      'input[aria-label*="搜索"]',
    ];
    for (const sel of selectors) {
      const els = Array.from(view.querySelectorAll(sel)).filter(el => {
        if (el.disabled || el.hidden) return false;
        if (el.closest('[hidden]')) return false;
        return el.getClientRects().length > 0 || el.offsetParent !== null;
      });
      if (els.length) return els[0];
    }
    return null;
  }

  function focusSearch() {
    const target = findSearchInput();
    if (!target) return;
    target.focus();
    if (typeof target.select === 'function') target.select();
  }

  function anyModalOpen() {
    if (document.querySelector('dialog[open], .disc-overlay, .ob-overlay, .tour-overlay')) return true;
    const pop = document.getElementById('acc-pop');
    if (pop && !pop.hidden) return true;
    return false;
  }

  /* ── 全局键盘守卫 ─────────────────────────────────────────── */
  function onGlobalKey(e) {
    if (!e) return;
    if (e.defaultPrevented) return;
    if (e.isComposing || e.keyCode === 229) return;
    if (e.repeat) return;
    if (palette && palette.dlg && palette.dlg.open) return;   // 面板内按键自行处理
    if (anyModalOpen()) return;

    const mod = (e.ctrlKey || e.metaKey) && !e.altKey;
    const key = (e.key || '').toLowerCase();

    if (mod && !e.shiftKey && key === 'k') {
      e.preventDefault();
      openPalette('all');
      return;
    }
    if (mod && !e.shiftKey && key === 'p') {
      e.preventDefault();
      openPalette('switch');
      return;
    }
    if (mod && !e.shiftKey && key === 'b') {
      if (isEditable(e.target)) return;                        // 输入态保留 Ctrl+B 原义
      e.preventDefault();
      toggleSidebar();
      return;
    }
    if (mod && !e.shiftKey && key === ',') {
      e.preventDefault();
      goPage('settings');
      return;
    }
    if (e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey) {
      const m = /^(?:Digit|Numpad)([1-8])$/.exec(e.code || '');
      const num = m ? Number(m[1]) : (/^[1-8]$/.test(e.key || '') ? Number(e.key) : 0);
      if (num) {
        e.preventDefault();
        goPage(BUILTIN_PAGES[num - 1]);
      }
      return;
    }
    if (!mod && !e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey && e.key === '/') {
      if (isEditable(e.target)) return;                        // 输入态 / 就是普通字符
      const target = findSearchInput();
      if (!target) return;
      e.preventDefault();
      focusSearch();
    }
  }

  /* ── 默认动作注册 ─────────────────────────────────────────── */
  function registerDefaults() {
    register({
      id: 'palette:open', scope: 'action', label: '打开命令面板', keys: `${MOD_LABEL}+K`,
      keywords: 'command palette 命令 面板 搜索 快捷', icon: 'command',
      run: () => openPalette('all'),
    });
    register({
      id: 'palette:switch', scope: 'action', label: '快速切换页面 / 账号', keys: `${MOD_LABEL}+P`,
      keywords: 'quick switch 快速 切换 页面 账号', icon: 'page',
      run: () => openPalette('switch'),
    });
    register({
      id: 'sidebar:toggle', scope: 'action', label: '折叠 / 展开侧栏', keys: `${MOD_LABEL}+B`,
      keywords: 'sidebar collapse toggle 侧栏 折叠 展开', icon: 'chevron',
      run: toggleSidebar,
    });
    register({
      id: 'settings:open', scope: 'action', label: '打开设置', keys: `${MOD_LABEL}+,`,
      keywords: 'settings 设置 选项', icon: 'settings',
      run: () => goPage('settings'),
    });
    register({
      id: 'search:focus', scope: 'action', label: '聚焦当前页搜索框', keys: '/',
      keywords: 'search focus 搜索 聚焦', icon: 'search',
      run: focusSearch,
    });
    register({
      id: 'theme:cycle', scope: 'action', label: '切换主题',
      keywords: 'theme dark light system 主题 深色 浅色', icon: 'theme',
      run: toggleTheme,
    });
    register({
      id: 'onboarding:open', scope: 'action', label: '重新运行首启向导',
      keywords: 'onboarding wizard setup 向导 引导 配置', icon: 'command',
      run: () => { if (window.__sxOnboarding) window.__sxOnboarding.open('first'); },
    });
    register({
      id: 'disclaimer:open', scope: 'action', label: '查看免责声明全文',
      keywords: 'legal disclaimer 免责声明 条款 隐私', icon: 'page',
      run: () => { if (window.__sxDisclaimer) window.__sxDisclaimer.open(); },
    });
    register({
      id: 'tour:open', scope: 'action', label: '打开使用导览',
      keywords: 'tour guide help 导览 引导 帮助 新手', icon: 'command',
      run: () => { if (window.__sxTour) window.__sxTour.start(); },
    });
    SETTINGS_SECTIONS.forEach(sec => {
      register({
        id: 'settings:sec:' + sec.id, scope: 'settings',
        label: '设置 · ' + sec.label, hint: sec.hint || '',
        keywords: `settings 设置 ${sec.label} ${sec.keywords}`,
        icon: 'settings',
        run: () => jumpSettingsSection(sec.id),
      });
    });
  }

  /* ── 对外接口 + 启动 ──────────────────────────────────────── */
  function runAction(id) {
    const a = actions.find(x => x.id === id);
    if (!a) return false;
    try { a.run(); return true; } catch (e) { return false; }
  }

  window.SXCommands = {
    register,
    unregister,
    open: openPalette,
    openSwitch: () => openPalette('switch'),
    close: closePalette,
    toggle: () => (palette && palette.dlg.open ? closePalette(true) : openPalette('all')),
    run: runAction,
    list: () => actions.map(a => ({ id: a.id, scope: a.scope, label: a.label, keys: a.keys })),
    shortcutLabel: MOD_LABEL,
  };

  loadRecent();
  registerDefaults();

  if (!window.__sxCommandsKeyBound) {
    window.__sxCommandsKeyBound = true;
    window.addEventListener('keydown', onGlobalKey);
  }
})();
