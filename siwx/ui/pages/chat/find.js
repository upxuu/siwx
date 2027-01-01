/* 页内查找（Ctrl/Cmd+F）：CSS Custom Highlight API + mark 降级，以及跨页跳转事件绑定。 */
import { state, actions, el, gone } from './state.js';

const FIND_SKIP_SEL = '.m-copy, .m-time-chip, .m-time, .sel-gap, .c-newer, .c-loading, ' +
  '.c-empty, .m-video, .m-finder-play, button, a, script, style, .c-find-hit';

function canUseHighlightApi() {
  return typeof CSS !== 'undefined' && !!CSS.highlights && typeof Highlight === 'function';
}

export function clearFindHighlights() {
  try {
    if (typeof CSS !== 'undefined' && CSS.highlights) {
      CSS.highlights.delete('c-find');
      CSS.highlights.delete('c-find-current');
    }
  } catch (e) { /* 忽略 */ }
  if (state.findMarks.length) {
    const parents = new Set();
    for (const mark of state.findMarks) {
      const parent = mark.parentNode;
      if (!parent) continue;
      parent.replaceChild(document.createTextNode(mark.textContent || ''), mark);
      parents.add(parent);
    }
    parents.forEach(p => { try { p.normalize(); } catch (e) { /* 忽略 */ } });
  }
  state.findMarks = [];
  state.findMatches = [];
  state.findCur = -1;
}

function collectFindTextNodes(root) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const targets = [];
  while (walker.nextNode()) {
    const n = walker.currentNode;
    const parent = n.parentElement;
    if (!parent || parent.closest(FIND_SKIP_SEL)) continue;
    if (!n.nodeValue || !n.nodeValue.trim()) continue;
    targets.push(n);
  }
  return targets;
}

function findMatchRow(m) {
  if (!m) return null;
  if (m.row) return m.row;
  return (m.closest && m.closest('.m-row')) || m.parentElement || null;
}

function paintFindCurrent() {
  if (state.findUseApi) {
    try {
      if (state.findCur >= 0 && state.findMatches[state.findCur]) {
        CSS.highlights.set('c-find-current', new Highlight(state.findMatches[state.findCur].range));
      } else {
        CSS.highlights.delete('c-find-current');
      }
    } catch (e) { /* 保留全量高亮即可 */ }
  } else {
    state.findMarks.forEach((mk, i) => mk.classList.toggle('cur', i === state.findCur));
  }
  const cnt = el('c-find-count');
  if (cnt) cnt.textContent = `${state.findMatches.length ? state.findCur + 1 : 0}/${state.findMatches.length}`;
}

function scrollToFindCurrent() {
  const m = state.findMatches[state.findCur];
  if (!m) return;
  const target = findMatchRow(m);
  if (!target || !target.scrollIntoView) return;
  const reduced = typeof SX.prefersReducedMotion === 'function' ? SX.prefersReducedMotion() : false;
  target.scrollIntoView({ block: 'center', behavior: reduced ? 'auto' : 'smooth' });
}

function stepFind(delta) {
  if (!state.findMatches.length) return;
  state.findCur = (state.findCur + delta + state.findMatches.length) % state.findMatches.length;
  paintFindCurrent();
  scrollToFindCurrent();
}

function currentFindRowKey() {
  const m = state.findMatches[state.findCur];
  if (!m) return null;
  const row = findMatchRow(m);
  return row && row.dataset ? (row.dataset.key || null) : null;
}

function runFind(q, opts = {}) {
  const savedKey = opts.keepKey ? currentFindRowKey() : null;
  const savedIdx = state.findCur;
  clearFindHighlights();
  state.findQuery = q || '';
  const count = el('c-find-count');
  const box = el('c-msgs');
  if (!state.findQuery || !box) {
    if (count) count.textContent = '0/0';
    return;
  }
  const qLow = state.findQuery.toLowerCase();
  const qLen = state.findQuery.length;
  state.findUseApi = canUseHighlightApi();
  if (state.findUseApi) {
    const matches = [];
    for (const n of collectFindTextNodes(box)) {
      const low = n.nodeValue.toLowerCase();
      let idx = low.indexOf(qLow);
      while (idx !== -1) {
        const range = document.createRange();
        range.setStart(n, idx);
        range.setEnd(n, idx + qLen);
        matches.push({ range, row: n.parentElement.closest('.m-row') || n.parentElement });
        idx = low.indexOf(qLow, idx + qLen);
      }
    }
    state.findMatches = matches;
    if (matches.length) {
      try {
        const hl = new Highlight();
        matches.forEach(m => hl.add(m.range));
        CSS.highlights.set('c-find', hl);
      } catch (e) {
        state.findUseApi = false;      // 构造/注册失败：降级到 mark
      }
    }
  }
  if (!state.findUseApi) {
    const marks = [];
    for (const n of collectFindTextNodes(box)) {
      const low = n.nodeValue.toLowerCase();
      if (low.indexOf(qLow) === -1) continue;
      const frag = document.createDocumentFragment();
      let rest = n.nodeValue;
      let idx = rest.toLowerCase().indexOf(qLow);
      while (idx !== -1) {
        if (idx) frag.append(rest.slice(0, idx));
        const mk = document.createElement('mark');
        mk.className = 'c-find-hit';
        mk.textContent = rest.slice(idx, idx + qLen);
        frag.append(mk);
        marks.push(mk);
        rest = rest.slice(idx + qLen);
        idx = rest.toLowerCase().indexOf(qLow);
      }
      if (rest) frag.append(rest);
      n.replaceWith(frag);
    }
    state.findMarks = marks;
    state.findMatches = marks;
  }
  if (!state.findMatches.length) {
    state.findCur = -1;
    paintFindCurrent();
    return;
  }
  let nextIdx = 0;
  if (opts.keepKey) {
    if (savedKey) {
      const i = state.findMatches.findIndex(m => {
        const row = findMatchRow(m);
        return row && row.dataset && row.dataset.key === savedKey;
      });
      if (i >= 0) nextIdx = i;
      else if (savedIdx >= 0) nextIdx = Math.min(savedIdx, state.findMatches.length - 1);
    } else if (savedIdx >= 0) {
      nextIdx = Math.min(savedIdx, state.findMatches.length - 1);
    }
  }
  state.findCur = nextIdx;
  paintFindCurrent();
  if (opts.scroll !== false) scrollToFindCurrent();
}

export function refreshFindOnRender() {
  if (!state.findOpen || !state.findQuery) {
    clearFindHighlights();
    const cnt = el('c-find-count');
    if (cnt) cnt.textContent = '0/0';
    return;
  }
  runFind(state.findQuery, { keepKey: true, scroll: false });
}

function openFindBar() {
  if (gone()) return;
  const bar = el('c-find-bar');
  const input = el('c-find-input');
  if (!bar || !input) return;
  if (!state.findOpen) {
    state.findOpen = true;
    const box = el('c-msgs');
    state.findSavedScroll = box ? box.scrollTop : null;
    state.findSavedFocus = document.activeElement;
  }
  bar.classList.remove('hidden');
  input.focus();
  try { input.select(); } catch (e) { /* 忽略 */ }
  if (input.value !== state.findQuery) runFind(input.value);
  else if (state.findQuery) runFind(state.findQuery, { keepKey: true });
}

export function closeFindBar(restore) {
  if (!state.findOpen) return;
  state.findOpen = false;
  clearFindHighlights();
  state.findQuery = '';
  const bar = el('c-find-bar');
  if (bar) bar.classList.add('hidden');
  const cnt = el('c-find-count');
  if (cnt) cnt.textContent = '0/0';
  if (restore && state.findSavedScroll != null) {
    const box = el('c-msgs');
    if (box) {
      const prev = box.style.scrollBehavior;
      box.style.scrollBehavior = 'auto';
      box.scrollTop = state.findSavedScroll;
      box.style.scrollBehavior = prev;
    }
  }
  if (restore && state.findSavedFocus && state.findSavedFocus.isConnected && state.findSavedFocus.focus) {
    try { state.findSavedFocus.focus(); } catch (e) { /* 忽略 */ }
  }
  state.findSavedScroll = null;
  state.findSavedFocus = null;
}

export function initFindBar() {
  const bar = el('c-find-bar');
  const input = el('c-find-input');
  if (!bar || !input) return;
  input.addEventListener('compositionstart', () => { state.findComposing = true; });
  input.addEventListener('compositionend', () => {
    state.findComposing = false;
    runFind(input.value);
  });
  input.addEventListener('input', () => {
    if (state.findComposing) return;
    runFind(input.value);
  });
  input.addEventListener('keydown', (ev) => {
    if (ev.isComposing || ev.keyCode === 229) return;
    if (ev.key === 'Enter') {
      ev.preventDefault();
      stepFind(ev.shiftKey ? -1 : 1);
    } else if (ev.key === 'Escape') {
      ev.preventDefault();
      ev.stopPropagation();
      closeFindBar(false);
    }
  });
  el('c-find-prev')?.addEventListener('click', () => stepFind(-1));
  el('c-find-next')?.addEventListener('click', () => stepFind(1));
  el('c-find-close')?.addEventListener('click', () => closeFindBar(false));
  if (state.docKeydown) document.removeEventListener('keydown', state.docKeydown, true);
  state.docKeydown = (ev) => {
    if (gone() || !state.currentChat) return;
    if (document.querySelector('dialog[open], .disc-overlay, .ob-overlay, .tour-overlay')) return;
    if ((ev.ctrlKey || ev.metaKey) && !ev.altKey && (ev.key === 'f' || ev.key === 'F')) {
      ev.preventDefault();
      openFindBar();
    }
  };
  document.addEventListener('keydown', state.docKeydown, true);
  if (state.onChatJumpEv) window.removeEventListener('siwx:chat-jump', state.onChatJumpEv);
  state.onChatJumpEv = (ev) => {
    if (gone()) return;
    const u = ev && ev.detail;
    if (!u) return;
    const hit = state.sessions.find(x => x.username === u);
    if (hit) {
      try { sessionStorage.removeItem('siwx-chat-jump-u'); } catch (e) { /* 忽略 */ }
      if (actions.openChat) actions.openChat(hit);
    }
  };
  window.addEventListener('siwx:chat-jump', state.onChatJumpEv);
}
