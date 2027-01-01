/* stories-in-wx 自绘控件（零依赖）—— 下拉选择 + 日期选择 + 右键菜单
 *
 * 背景：原生 <select> / <input type="date"> 与控制台的黑白描边设计不搭，
 * 弹出的系统面板也无法跟随主题。这里用纯 DOM 自绘替代，样式集中在
 * app.css 的「自绘组件」段，颜色全部走 CSS 变量，深浅主题自动适配。
 *
 * 页面用法（ESM；静态 import 语法插不了模板串，用动态 import 带缓存戳）：
 *   const { createDropdown, createDatePicker, openMenu } =
 *     await import(`/widgets.js?v=${SX.uiVersion}`);
 *   const dd = createDropdown({ options, value, onChange, label });
 *   mount.replaceChildren(dd.el);   dd.value = 'x';  dd.options = [...];
 */

/* ── 小工具 ─────────────────────────────────────────────── */
function h(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

const PAD = (n) => String(n).padStart(2, '0');

/** 'YYYY-MM-DD' → 当天零点的 Date；解析失败返回 null */
function parseDay(s) {
  if (!s) return null;
  const m = /^(\d{4})-(\d{1,2})-(\d{1,2})$/.exec(String(s));
  if (!m) return null;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  return Number.isNaN(d.getTime()) ? null : d;
}

function fmtDay(s) {
  const d = parseDay(s);
  return d ? `${d.getFullYear()}-${PAD(d.getMonth() + 1)}-${PAD(d.getDate())}` : '';
}

function isoOfDate(d) {
  return `${d.getFullYear()}-${PAD(d.getMonth() + 1)}-${PAD(d.getDate())}`;
}
function addDays(d, n) {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate() + n);
}
function addMonths(d, n) {
  return new Date(d.getFullYear(), d.getMonth() + n, d.getDate());
}

const CAL_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="5" width="17" height="16" rx="2"/><path d="M8 3v4M16 3v4M3.5 10h17"/></svg>';

/* ── 弹层视口碰撞处理────────────────────────────────────────
 * 统一用 fixed 定位锚在触发按钮上：下方空间不足时向上翻转，水平方向
 * 夹在视口 8px 边距内；fixed 不参与外层滚动算高，不会把外层滚出空白。 */
let _popSeq = 0;
function nextPopId(prefix) {
  _popSeq += 1;
  return `${prefix}-${_popSeq}`;
}

export function placePop(pop, anchor, gap = 6, opts = {}) {
  pop.style.position = 'fixed';
  pop.style.top = '0px';
  pop.style.left = '0px';
  pop.style.right = 'auto';
  pop.style.bottom = 'auto';
  pop.style.maxHeight = '';
  const vw = document.documentElement.clientWidth;
  const vh = document.documentElement.clientHeight;
  const ar = anchor.getBoundingClientRect();
  if (opts.matchWidth) {
    const minW = Math.max(ar.width, opts.minWidth || 0, 0);
    pop.style.minWidth = Math.min(minW, Math.max(120, vw - 16)) + 'px';
    pop.style.maxWidth = Math.max(160, vw - 16) + 'px';
  }
  const pr = pop.getBoundingClientRect();
  const w = pr.width;
  const hgt = pr.height;

  // 垂直：下方放不下且上方更宽敞 → 向上翻转
  const spaceBelow = vh - ar.bottom - gap - 8;
  const spaceAbove = ar.top - gap - 8;
  let up = false;
  let top;
  if (hgt > spaceBelow && spaceAbove > spaceBelow) {
    up = true;
    top = ar.top - gap - hgt;
  } else {
    top = ar.bottom + gap;
  }
  top = Math.max(8, Math.min(top, Math.max(8, vh - 8 - hgt)));

  // 水平：左对齐触发按钮，右侧溢出或越界时夹取
  let left = ar.left;
  if (left + w > vw - 8) left = vw - 8 - w;
  if (left < 8) left = 8;

  pop.style.top = Math.round(top) + 'px';
  pop.style.left = Math.round(left) + 'px';
  pop.classList.toggle('pop-up', up);
  return { up, top, left };
}

/* ── 下拉选择 ─────────────────────────────────────────────
 * 替代原生 <select>：触发按钮 + 列表弹层，键盘 ↑↓/Home/End/Enter/Esc 可用。
 * multi: true 时为多选——value 为字符串数组，点选项切换选中态且弹层不关闭。 */
export function createDropdown({ options = [], value = null, onChange = null,
                                 label = '', placeholder = '请选择',
                                 multi = false } = {}) {
  let opts = (options || []).slice();
  let val = multi
    ? (Array.isArray(value) ? value.map(String) : (value ? [String(value)] : []))
    : value;
  let open = false;
  let activeIdx = -1;

  const root = h('div', 'sxw-dd');
  if (label) { root.setAttribute('role', 'group'); root.setAttribute('aria-label', label); }
  const btn = h('button', 'sxw-dd-btn');
  btn.type = 'button';
  btn.setAttribute('aria-haspopup', 'listbox');
  btn.setAttribute('aria-expanded', 'false');
  const txt = h('span', 'sxw-dd-txt');
  const caret = h('span', 'sxw-dd-caret', '▾');
  caret.setAttribute('aria-hidden', 'true');
  btn.append(txt, caret);
  const pop = h('div', 'sxw-pop sxw-dd-pop');
  pop.id = nextPopId('sxw-dd-pop');
  pop.setAttribute('role', 'listbox');
  btn.setAttribute('aria-controls', pop.id);
  root.append(btn, pop);

  function labelOf(v) {
    const o = opts.find(o => String(o.value) === String(v));
    return o ? o.label : (v == null || v === '' ? '' : String(v));
  }
  function isOn(v) {
    return multi ? val.includes(String(v)) : String(val ?? '') === String(v);
  }
  function renderBtn() {
    const empty = multi ? (!val || !val.length) : (val == null || val === '');
    txt.textContent = empty ? placeholder
      : (multi ? val.map(labelOf).join('、') : labelOf(val));
    txt.classList.toggle('is-empty', empty);
  }
  function scrollActiveIntoView() {
    const t = pop.children[activeIdx];
    if (t && t.scrollIntoView) t.scrollIntoView({ block: 'nearest' });
  }
  function renderPop() {
    pop.replaceChildren();
    pop.removeAttribute('aria-activedescendant');
    opts.forEach((o, i) => {
      const on = isOn(o.value);
      const item = h('div', 'sxw-opt' + (on ? ' on' : '') + (i === activeIdx ? ' focus' : ''),
                     (multi ? (on ? '✓ ' : '　') : '') + o.label);
      item.id = `${pop.id}-opt-${i}`;
      item.setAttribute('role', 'option');
      item.setAttribute('aria-selected', String(on));
      if (i === activeIdx) pop.setAttribute('aria-activedescendant', item.id);
      item.addEventListener('click', () => {
        if (multi) {
          const v = String(o.value);
          val = val.includes(v) ? val.filter(x => x !== v) : [...val, v];
          renderBtn();
          renderPop();
          if (api.onChange) api.onChange(val.slice());
        } else {
          setValue(o.value, true); close(true);
        }
      });
      pop.appendChild(item);
    });
  }
  function reposition() {
    if (!open) return;
    placePop(pop, btn, 6, { matchWidth: true, minWidth: 210 });
  }
  function onRepos(ev) {
    if (ev && ev.target && pop.contains(ev.target)) return;
    reposition();
  }
  function onDocDown(ev) { if (!root.contains(ev.target)) close(false); }
  function onDocKey(ev) {
    if (ev.key === 'Escape') { close(true); ev.preventDefault(); return; }
    if (ev.key === 'Home' || ev.key === 'End') {
      ev.preventDefault();
      if (!opts.length) return;
      activeIdx = ev.key === 'Home' ? 0 : opts.length - 1;
      renderPop();
      scrollActiveIntoView();
      return;
    }
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      ev.preventDefault();
      if (!opts.length) return;
      activeIdx = ev.key === 'ArrowDown'
        ? Math.min(opts.length - 1, activeIdx + 1)
        : Math.max(0, activeIdx - 1);
      renderPop();
      scrollActiveIntoView();
    } else if (ev.key === 'Enter') {
      ev.preventDefault();
      if (activeIdx >= 0 && activeIdx < opts.length) {
        if (multi) {
          const v = String(opts[activeIdx].value);
          val = val.includes(v) ? val.filter(x => x !== v) : [...val, v];
          renderBtn(); renderPop();
          if (api.onChange) api.onChange(val.slice());
        } else { setValue(opts[activeIdx].value, true); close(true); }
      }
    }
  }
  function openPop() {
    if (open) return;
    open = true;
    activeIdx = multi
      ? Math.max(0, opts.findIndex(o => val.includes(String(o.value))))
      : Math.max(0, opts.findIndex(o => String(o.value) === String(val)));
    if (activeIdx < 0) activeIdx = opts.length ? 0 : -1;
    root.classList.add('open');
    btn.setAttribute('aria-expanded', 'true');
    renderPop();
    reposition();
    document.addEventListener('pointerdown', onDocDown, true);
    document.addEventListener('keydown', onDocKey, true);
    window.addEventListener('resize', onRepos);
    window.addEventListener('scroll', onRepos, true);
  }
  function close(restoreFocus) {
    if (!open) return;
    open = false;
    root.classList.remove('open');
    btn.setAttribute('aria-expanded', 'false');
    document.removeEventListener('pointerdown', onDocDown, true);
    document.removeEventListener('keydown', onDocKey, true);
    window.removeEventListener('resize', onRepos);
    window.removeEventListener('scroll', onRepos, true);
    if (restoreFocus) {
      try { btn.focus({ preventScroll: true }); } catch (e) { /* 忽略 */ }
    }
  }
  btn.addEventListener('click', () => (open ? close(false) : openPop()));
  btn.addEventListener('keydown', (ev) => {
    if (open) return;
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      ev.preventDefault();
      openPop();
    }
  });

  /* onChange 从实例上读取（api.onChange），页面可以在构造之后再赋值/换绑 */
  function setValue(v, fire) {
    if (multi) {
      val = Array.isArray(v) ? v.map(String) : (v ? [String(v)] : []);
    } else {
      val = v;
    }
    renderBtn();
    if (fire && api.onChange) api.onChange(multi ? val.slice() : val);
  }

  const api = {
    onChange: onChange || null,
    el: root,
    get value() { return multi ? val.slice() : val; },
    set value(v) { setValue(v, false); },
    get options() { return opts.slice(); },
    /** 替换选项；当前值不在新选项里时回落到第一项 */
    set options(list) {
      opts = (list || []).slice();
      if (multi) {
        val = val.filter(v => opts.some(o => String(o.value) === v));
      } else if (!opts.some(o => String(o.value) === String(val))) {
        val = opts.length ? opts[0].value : null;
      }
      renderBtn();
      if (open) { renderPop(); reposition(); }
    },
    focus() { btn.focus(); },
    destroy() { close(false); },
  };
  renderBtn();
  return api;
}

/* ── 日期选择 ─────────────────────────────────────────────
 * 替代原生 <input type="date">：按钮 + 自绘月历弹层。
 * 值与原生一致使用 'YYYY-MM-DD'，空值用 null 表示。
 * 弹层 role="grid" + roving tabindex：方向键移动日期、Home/End 一周首尾、
 * PageUp/PageDown 切月，Esc 关闭并归还触发按钮焦点。 */
export function createDatePicker({ value = null, onChange = null,
                                   placeholder = '选择日期', label = '',
                                   clearText = '清除', todayText = '今天' } = {}) {
  let val = value || null;              // 'YYYY-MM-DD' | null
  let view = null;                      // 弹层当前展示的 {y, m}
  let open = false;
  let focusIso = null;                  // roving tabindex 当前焦点日期

  const root = h('div', 'sxw-date');
  if (label) root.setAttribute('aria-label', label);
  const btn = h('button', 'sxw-date-btn');
  btn.type = 'button';
  btn.setAttribute('aria-haspopup', 'dialog');
  btn.setAttribute('aria-expanded', 'false');
  const ico = h('span', 'sxw-date-ico');
  ico.setAttribute('aria-hidden', 'true');
  ico.innerHTML = CAL_SVG;
  const txt = h('span', 'sxw-date-txt');
  btn.append(ico, txt);

  const prevBtn = h('button', 'sxw-cal-nav', '‹'); prevBtn.type = 'button'; prevBtn.title = '上个月';
  prevBtn.setAttribute('aria-label', '上个月');
  const nextBtn = h('button', 'sxw-cal-nav', '›'); nextBtn.type = 'button'; nextBtn.title = '下个月';
  nextBtn.setAttribute('aria-label', '下个月');
  const title = h('span', 'sxw-cal-title');
  const head = h('div', 'sxw-cal-head');
  head.append(prevBtn, title, nextBtn);

  const week = h('div', 'sxw-cal-week');
  week.setAttribute('aria-hidden', 'true');
  for (const c of ['日', '一', '二', '三', '四', '五', '六']) week.appendChild(h('span', '', c));

  const grid = h('div', 'sxw-cal-grid');
  grid.id = nextPopId('sxw-cal-grid');
  grid.setAttribute('role', 'grid');
  grid.setAttribute('aria-label', '选择日期');

  const clearBtn = h('button', 'sxw-cal-link', clearText); clearBtn.type = 'button';
  const todayBtn = h('button', 'sxw-cal-link', todayText); todayBtn.type = 'button';
  const foot = h('div', 'sxw-cal-foot');
  foot.append(clearBtn, todayBtn);

  const pop = h('div', 'sxw-pop sxw-cal');
  pop.id = nextPopId('sxw-cal');
  pop.setAttribute('role', 'dialog');
  pop.setAttribute('aria-label', label || '选择日期');
  btn.setAttribute('aria-controls', pop.id);
  pop.append(head, week, grid, foot);
  root.append(btn, pop);

  function renderBtn() {
    const empty = !val;
    txt.textContent = empty ? placeholder : fmtDay(val);
    txt.classList.toggle('is-empty', empty);
  }
  function renderGrid() {
    if (!view) {
      const base = parseDay(val) || new Date();
      view = { y: base.getFullYear(), m: base.getMonth() };
    }
    title.textContent = `${view.y} 年 ${view.m + 1} 月`;
    const first = new Date(view.y, view.m, 1);
    const start = new Date(view.y, view.m, 1 - first.getDay());
    const today = new Date();
    const cells = [];
    for (let i = 0; i < 42; i++) {
      const d = new Date(start.getFullYear(), start.getMonth(), start.getDate() + i);
      cells.push({
        d,
        out: d.getMonth() !== view.m,
        iso: isoOfDate(d),
      });
    }
    // roving focus 落点：保持原焦点日期；不在当前 42 格内则落回当月 1 日
    if (!focusIso || !cells.some(c => c.iso === focusIso)) {
      focusIso = isoOfDate(new Date(view.y, view.m, 1));
    }
    grid.replaceChildren();
    cells.forEach(c => {
      const cell = h('button', 'sxw-cal-day'
        + (c.out ? ' out' : '')
        + (c.iso === val ? ' sel' : '')
        + (c.d.getFullYear() === today.getFullYear() && c.d.getMonth() === today.getMonth()
           && c.d.getDate() === today.getDate() ? ' today' : ''),
        String(c.d.getDate()));
      cell.type = 'button';
      cell.title = c.iso;
      cell.dataset.iso = c.iso;
      cell.setAttribute('role', 'gridcell');
      cell.setAttribute('aria-selected', String(c.iso === val));
      cell.tabIndex = c.iso === focusIso ? 0 : -1;
      cell.addEventListener('click', () => { setValue(c.iso, true); close(true); });
      grid.appendChild(cell);
    });
  }
  function focusCell(iso) {
    const d = parseDay(iso);
    if (!d) return;
    focusIso = iso;
    if (!view || d.getFullYear() !== view.y || d.getMonth() !== view.m) {
      view = { y: d.getFullYear(), m: d.getMonth() };
    }
    renderGrid();
    const cell = grid.querySelector(`[data-iso="${iso}"]`);
    if (cell) {
      cell.tabIndex = 0;
      try { cell.focus({ preventScroll: true }); } catch (e) { cell.focus(); }
    }
  }
  function reposition() {
    if (!open) return;
    placePop(pop, btn, 6);
  }
  function onRepos(ev) {
    if (ev && ev.target && pop.contains(ev.target)) return;
    reposition();
  }
  function onDocDown(ev) { if (!root.contains(ev.target)) close(false); }
  function onDocKey(ev) {
    if (ev.key === 'Escape') {
      close(true);
      ev.preventDefault();
      ev.stopPropagation();
    }
  }
  grid.addEventListener('keydown', (ev) => {
    if (!open) return;
    if (ev.isComposing || ev.keyCode === 229) return;
    const cur = parseDay(focusIso) || parseDay(val) || new Date();
    let next = null;
    switch (ev.key) {
      case 'ArrowLeft': next = addDays(cur, -1); break;
      case 'ArrowRight': next = addDays(cur, 1); break;
      case 'ArrowUp': next = addDays(cur, -7); break;
      case 'ArrowDown': next = addDays(cur, 7); break;
      case 'Home': next = addDays(cur, -cur.getDay()); break;
      case 'End': next = addDays(cur, 6 - cur.getDay()); break;
      case 'PageUp': next = addMonths(cur, -1); break;
      case 'PageDown': next = addMonths(cur, 1); break;
      default: return;
    }
    ev.preventDefault();
    focusCell(isoOfDate(next));
  });
  grid.addEventListener('focusin', (ev) => {
    const iso = ev.target && ev.target.dataset && ev.target.dataset.iso;
    if (!iso || iso === focusIso) return;
    focusIso = iso;
    grid.querySelectorAll('[data-iso]').forEach(c => {
      c.tabIndex = c.dataset.iso === focusIso ? 0 : -1;
    });
  });
  function openPop() {
    if (open) return;
    open = true;
    view = null;                          // 每次打开回到已选值（或今天）所在月份
    focusIso = val && parseDay(val) ? val : isoOfDate(new Date());
    root.classList.add('open');
    btn.setAttribute('aria-expanded', 'true');
    renderGrid();
    reposition();
    document.addEventListener('pointerdown', onDocDown, true);
    document.addEventListener('keydown', onDocKey, true);
    window.addEventListener('resize', onRepos);
    window.addEventListener('scroll', onRepos, true);
    const active = grid.querySelector(`[data-iso="${focusIso}"]`) || grid.querySelector('[tabindex="0"]');
    if (active) {
      try { active.focus({ preventScroll: true }); } catch (e) { active.focus(); }
    }
  }
  function close(restoreFocus) {
    if (!open) return;
    open = false;
    root.classList.remove('open');
    btn.setAttribute('aria-expanded', 'false');
    document.removeEventListener('pointerdown', onDocDown, true);
    document.removeEventListener('keydown', onDocKey, true);
    window.removeEventListener('resize', onRepos);
    window.removeEventListener('scroll', onRepos, true);
    if (restoreFocus) {
      try { btn.focus({ preventScroll: true }); } catch (e) { /* 忽略 */ }
    }
  }
  btn.addEventListener('click', () => (open ? close(false) : openPop()));
  btn.addEventListener('keydown', (ev) => {
    if (open) return;
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      ev.preventDefault();
      openPop();
    }
  });
  prevBtn.addEventListener('click', () => { view = view ? shift(view, -1) : null; renderGrid(); });
  nextBtn.addEventListener('click', () => { view = view ? shift(view, 1) : null; renderGrid(); });
  todayBtn.addEventListener('click', () => {
    const t = new Date();
    setValue(isoOfDate(t), true);
    close(true);
  });
  clearBtn.addEventListener('click', () => { setValue(null, true); close(true); });

  function shift(v, delta) {
    return { y: v.y + Math.floor((v.m + delta) / 12), m: (v.m + delta + 12) % 12 };
  }
  /* onChange 从实例上读取（api.onChange），页面可以在构造之后再赋值/换绑 */
  function setValue(v, fire) {
    val = v || null;
    renderBtn();
    if (fire && api.onChange) api.onChange(val);
  }

  const api = {
    onChange: onChange || null,
    el: root,
    get value() { return val; },
    set value(v) { setValue(v, false); if (open) renderGrid(); },
    focus() { btn.focus(); },
    destroy() { close(false); },
  };
  renderBtn();
  return api;
}

/* ── 轻量弹出菜单（右键 / 长按触发）──────────────────────────
 * openMenu(items, x, y, opts) → 关闭函数。
 * items: [{ label, onClick?, disabled?, note?, danger?, checked?, divider? }]，
 * note 仅作说明文字，divider 为分隔线。opts.align === 'right'：x 作为
 * 菜单**右缘**定位（贴锚点右对齐）。opts.trigger 可指定归还焦点的触发元素。
 * 键盘：打开即聚焦首项，↑↓/Home/End 移动，Enter 触发，Esc 关闭并归还焦点。 */
export function openMenu(items, x, y, opts = {}) {
  closeMenu(false);
  const prevFocus = opts.trigger || document.activeElement;
  const menu = h('div', 'sxw-menu');
  menu.setAttribute('role', 'menu');
  menu.tabIndex = -1;

  const entries = [];
  for (const it of items || []) {
    if (!it) continue;
    if (it.divider) {
      const sep = h('div', 'sxw-menu-sep');
      sep.setAttribute('role', 'separator');
      menu.appendChild(sep);
      continue;
    }
    if (it.note) { menu.appendChild(h('div', 'sxw-menu-note', it.note)); continue; }
    const hasChecked = it.checked !== undefined && it.checked !== null;
    const b = h('button', 'sxw-menu-item' + (it.danger ? ' danger' : '') + (it.checked ? ' checked' : ''));
    b.type = 'button';
    b.setAttribute('role', hasChecked ? 'menuitemcheckbox' : 'menuitem');
    if (hasChecked) b.setAttribute('aria-checked', String(!!it.checked));
    if (hasChecked) {
      const ck = h('span', 'sxw-menu-ck', it.checked ? '✓' : '');
      ck.setAttribute('aria-hidden', 'true');
      b.appendChild(ck);
    }
    b.appendChild(h('span', 'sxw-menu-label', it.label));
    if (it.disabled) b.disabled = true;
    b.addEventListener('click', () => {
      closeMenu(true);
      if (it.onClick) it.onClick();
    });
    entries.push(b);
    menu.appendChild(b);
  }
  document.body.appendChild(menu);

  // 先挂载量尺寸，再防止贴出视口（下方不足时翻到上方）
  const r = menu.getBoundingClientRect();
  const vw = document.documentElement.clientWidth;
  const vh = document.documentElement.clientHeight;
  let left = opts.align === 'right' ? x - r.width : x;
  left = Math.max(8, Math.min(left, Math.max(8, vw - r.width - 8)));
  let top = y;
  if (top + r.height > vh - 8) {
    const above = y - r.height - 8;
    top = above >= 8 ? above : Math.max(8, vh - r.height - 8);
  }
  menu.style.left = `${Math.round(left)}px`;
  menu.style.top = `${Math.round(top)}px`;

  const enabledItems = () => entries.filter(b => !b.disabled);
  const focusFirst = () => {
    const first = enabledItems()[0];
    if (first) {
      try { first.focus({ preventScroll: true }); } catch (e) { first.focus(); }
    } else {
      try { menu.focus({ preventScroll: true }); } catch (e) { /* 忽略 */ }
    }
  };
  focusFirst();

  menu.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') {
      ev.preventDefault();
      ev.stopPropagation();
      closeMenu(true);
      return;
    }
    const list = enabledItems();
    if (!list.length) return;
    const cur = list.indexOf(document.activeElement);
    let next = -1;
    if (ev.key === 'ArrowDown') next = cur < 0 ? 0 : (cur + 1) % list.length;
    else if (ev.key === 'ArrowUp') next = cur < 0 ? list.length - 1 : (cur - 1 + list.length) % list.length;
    else if (ev.key === 'Home') next = 0;
    else if (ev.key === 'End') next = list.length - 1;
    if (next >= 0) {
      ev.preventDefault();
      list[next].focus();
    }
  });

  const onDocDown = (ev) => { if (!menu.contains(ev.target)) closeMenu(false); };
  const onDocKey = (ev) => {
    if (ev.key === 'Escape') { closeMenu(true); ev.preventDefault(); }
  };
  const onScroll = (ev) => {
    if (ev && ev.target && menu.contains(ev.target)) return;   // 菜单内部滚动不关闭
    closeMenu(false);
  };
  let closed = false;
  setTimeout(() => {                    // 等触发事件冒泡完再监听，避免立即自关
    if (closed) return;
    document.addEventListener('pointerdown', onDocDown, true);
    document.addEventListener('keydown', onDocKey, true);
    window.addEventListener('scroll', onScroll, true);
    window.addEventListener('resize', onScroll);
  }, 0);
  window.__sxwMenuClose = (restoreFocus) => {
    closed = true;
    menu.remove();
    document.removeEventListener('pointerdown', onDocDown, true);
    document.removeEventListener('keydown', onDocKey, true);
    window.removeEventListener('scroll', onScroll, true);
    window.removeEventListener('resize', onScroll);
    window.__sxwMenuClose = null;
    if (restoreFocus && prevFocus && prevFocus.isConnected && typeof prevFocus.focus === 'function') {
      try { prevFocus.focus({ preventScroll: true }); } catch (e) { /* 忽略 */ }
    }
  };
  return closeMenu;
}

export function closeMenu(restoreFocus = false) {
  if (typeof window.__sxwMenuClose === 'function') window.__sxwMenuClose(!!restoreFocus);
}
