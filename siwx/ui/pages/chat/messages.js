/* 消息加载与筛选模块：贴底跟随、滚动锚点、分页加载（旧/新）、聊天内搜索筛选、回到最新 pill。 */
import { state, el, gone, jumpToBottom, stopBottomFollow, esc, fetchJSON, toast } from './state.js';
import { mergeMessages, renderMessageList, dedupeTimeChips } from './render.js';
import { refreshFindOnRender } from './find.js';
import { refreshSelectionUI, updateSubtitle } from './selection.js';

/** 打开会话后的"贴底跟随"：图片懒加载就位后内容高度还会持续增长，
 *  每次都把视口按回底部；用户一旦明显向上滚动（距底超过 2/3 视口）
 *  或发出滚轮/触摸手势，立即停止跟随让位给用户。 */
function startBottomFollow(box) {
  stopBottomFollow();
  let following = true;
  let pinning = false;
  const pin = () => {
    if (!following) return;
    pinning = true;
    jumpToBottom(box);
    requestAnimationFrame(() => { pinning = false; });
  };
  const onScroll = () => {
    if (!following || pinning) return;
    const dist = box.scrollHeight - box.scrollTop - box.clientHeight;
    if (dist > box.clientHeight * 0.66) stopBottomFollow();
  };
  const onLoad = (ev) => { if (ev.target && ev.target.tagName === 'IMG') pin(); };
  const onGesture = () => stopBottomFollow();
  box.addEventListener('scroll', onScroll);
  box.addEventListener('load', onLoad, true);   // load 不冒泡，捕获阶段接
  box.addEventListener('wheel', onGesture, { passive: true });
  box.addEventListener('touchstart', onGesture, { passive: true });
  state.bottomFollow = {
    stop() {
      following = false;
      box.removeEventListener('scroll', onScroll);
      box.removeEventListener('load', onLoad, true);
      box.removeEventListener('wheel', onGesture);
      box.removeEventListener('touchstart', onGesture);
    },
  };
}

/** 重载前列出视口顶部第一条消息的 key（用于刷新后恢复浏览位置）。 */
export function viewportAnchorKey(box) {
  if (!box) return null;
  const top = box.getBoundingClientRect().top;
  for (const row of box.querySelectorAll('.m-row[data-key]')) {
    if (row.getBoundingClientRect().bottom > top) return row.dataset.key;
  }
  return null;
}

/** 重载后把锚点消息滚回视口顶部；锚点不在新窗口内则保持现状。 */
export function restoreScrollAnchor(key) {
  const box = el('c-msgs');
  if (!box || !key) return;
  const target = box.querySelector(`.m-row[data-key="${CSS.escape(key)}"]`);
  if (!target) return;
  // #c-msgs 有 scroll-behavior:smooth，直接 scrollIntoView 会被拖成一场
  // 从顶部滑到锚点的动画；临时关掉平滑行为瞬时归位（与 jumpToBottom 同一手法）
  const prev = box.style.scrollBehavior;
  box.style.scrollBehavior = 'auto';
  target.scrollIntoView({ block: 'start' });
  box.style.scrollBehavior = prev;
}

export async function loadMessages(fresh, opts = {}) {
  const s = state.currentChat;
  if (!s) return false;
  if (fresh) {
    state.loadSeq++;               // fresh 加载使所有在飞旧请求失效
    state.loading = false;         // fresh 入口统一复位 loading（旧请求 finally 因代数不符不再解锁）
  }
  const seq = state.loadSeq;
  const before = opts.before || (!fresh && state.earliest ? state.earliest : 0);
  // 游标为 (ts, localId) 组合：同一秒多条消息只按时间戳 `<` 翻页会被跳过
  const beforeId = (!fresh && !opts.before && before && state.earliestId) ? state.earliestId : 0;
  // 正向翻页（时间轴跳转后继续往后看）：游标取已载入的最后一条
  const after = opts.after || 0;
  const afterId = after ? (opts.afterId || 0) : 0;
  const limit = opts.limit || 80;
  const url = `/api/chat/messages?account=${encodeURIComponent(state.account)}` +
    `&chat=${encodeURIComponent(s.username)}` +
    (before ? `&before=${before}` : '') +
    (beforeId ? `&before_id=${beforeId}` : '') +
    (after ? `&after=${after}` : '') +
    (afterId ? `&after_id=${afterId}` : '') +
    `&limit=${limit}` +
    (state.filterActive ? `&q=${encodeURIComponent(state.filterQ)}` : '') +
    (state.filterActive && state.filterKind ? `&kind=${encodeURIComponent(state.filterKind)}` : '');
  const data = await fetchJSON(url);
  if (gone() || seq !== state.loadSeq || s !== state.currentChat) return false;   // 过期响应，丢弃
  const box = el('c-msgs');
  state.ownerWxid = data.owner || state.ownerWxid;
  if (fresh) {
    state.selectedKeys.clear();
    state.rangeAnchorKey = null;
    state.loadedMessages = data.messages.slice();
    if (data.filtered) state.filterTotal = data.total || 0;
    state.filterError = '';        // 成功的筛选响应即清除失败态（含“先打开会话”的提示）
    const emptyText = state.filterActive
      ? '没有匹配的消息<br><span class="c-empty-sub">换个关键词或类型，退出筛选看全部</span>'
      : '这个会话没有消息';
    const html = renderMessageList(state.loadedMessages) || `<div class="c-empty">${emptyText}</div>`;
    // 筛选高亮在离屏 template 上一次性完成，避免插入后再遍历整棵实时 DOM
    box.replaceChildren(buildMessageFragment(html, state.filterActive && !!state.filterQ));
    if (state.filterActive) {
      // 计数用本次响应写回的 filterTotal：runFilteredLoad 在请求前刷过一次，
      // 不在这里再刷就会一直显示上一次（首次为 0）的数字
      updateFilterInfo();
    }
    if (opts.stick) {
      state.jumpHasNew = false;
      startBottomFollow(box);
      jumpToBottom(box);
      // 首屏图片尚未就位时高度还会变，下一帧再校准一次
      requestAnimationFrame(() => { if (state.bottomFollow) jumpToBottom(box); });
    } else {
      stopBottomFollow();
    }
  } else if (after) {
    // 正向追加：新消息接在尾部，视口跳到新内容
    const prevLast = state.loadedMessages[state.loadedMessages.length - 1];
    state.loadedMessages = mergeMessages(data.messages, state.loadedMessages);
    const added = data.messages.filter(m => prevLast && (m.ts > prevLast.ts ||
      (m.ts === prevLast.ts && (m.id || 0) > (prevLast.id || 0))));
    if (added.length) {
      const wasAtBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 48;
      box.appendChild(buildMessageFragment(renderMessageList(added), state.filterActive && !!state.filterQ));
      dedupeTimeChips(box);
      refreshSelectionUI();
      if (!wasAtBottom) state.jumpHasNew = true;
    }
  } else {
    state.loadedMessages = mergeMessages(data.messages, state.loadedMessages);
    box.insertBefore(buildMessageFragment(renderMessageList(data.messages), state.filterActive && !!state.filterQ),
      box.firstChild);
    dedupeTimeChips(box);
    refreshSelectionUI();
  }
  if (after) {
    state.hasNewer = !!data.has_more;          // 正向：has_more 表示还有更新的
  } else {
    // 反向/跳转：has_more 表示还有更早的；has_newer 由服务端判定
    // （跳转窗口的次日零点游标之后是否仍有消息）
    state.hasMore = data.has_more;
    state.hasNewer = fresh ? !!data.has_newer : state.hasNewer;
    state.earliest = state.loadedMessages.length ? state.loadedMessages[0].ts : state.earliest;
    state.earliestId = state.loadedMessages.length ? (state.loadedMessages[0].id || 0) : state.earliestId;
  }
  refreshNewerButton();
  updateSubtitle();
  updateJumpBottom();
  if (state.findOpen && state.findQuery) refreshFindOnRender();
  return true;
}

/** 底部"加载之后的消息"按钮：时间轴跳转只载入窗口内消息，窗口之后
 *  （更新）的消息此前无入口可达——滑到底就断了。有更晚消息时渲染按钮。 */
function refreshNewerButton() {
  const box = el('c-msgs');
  if (!box) return;
  box.querySelectorAll('.c-newer').forEach(n => n.remove());
  if (state.hasNewer && state.loadedMessages.length) {
    box.insertAdjacentHTML('beforeend',
      '<div class="c-newer"><button class="c-load-newer" type="button">加载之后的消息 ↓</button></div>');
  }
}

export async function loadNewer() {
  const box = el('c-msgs');
  const chat = state.currentChat;
  const last = state.loadedMessages[state.loadedMessages.length - 1];
  if (!last || !state.hasNewer || state.loading || !chat) return;
  const seq = state.loadSeq;
  state.loading = true;
  box.insertAdjacentHTML('beforeend',
    '<div class="c-loading" id="newer-tip">加载之后的消息…</div>');
  try {
    const ok = await loadMessages(false, { after: last.ts || 0, afterId: last.id || 0 });
    if (!ok || gone() || seq !== state.loadSeq || chat !== state.currentChat) return;
    state.jumpHasNew = false;
    jumpToBottom(box);
    updateJumpBottom();
  } catch (e) {
    if (!gone() && seq === state.loadSeq && chat === state.currentChat) {
      toast('加载失败: ' + (e.message || e), true);
    }
  } finally {
    // 仅当仍是同一次加载且会话未变时，才移除提示条并解锁 loading
    if (!gone() && seq === state.loadSeq && chat === state.currentChat) {
      const tip = box.querySelector('#newer-tip');
      if (tip) tip.remove();
      state.loading = false;
    }
  }
}

// ── 聊天内搜索/筛选（微信式）────────────────────────────
// 关键词 + 类型双条件，任一生效即进入筛选模式；点结果气泡退出筛选，
// 跳回该消息的原文上下文（服务端游标定位，目标必在窗口内）。
export function bindFilterBar() {
  const qInput = el('c-msg-q');
  if (!qInput) return;
  const apply = () => {
    state.filterQ = qInput.value.trim();
    if (state.filterQ || state.filterKind) { state.filterActive = true; runFilteredLoad(); }
    else exitFilter(true);
  };
  qInput.addEventListener('keydown', (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === 'Enter') { e.preventDefault(); apply(); }
    if (e.key === 'Escape') exitFilter(true);
  });
  el('c-msg-search').addEventListener('click', apply);
  el('c-filter-exit').addEventListener('click', () => exitFilter(true));
  el('c-kind-chips').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip');
    if (!chip) return;
    el('c-kind-chips').querySelectorAll('.chip').forEach(n => n.classList.remove('on'));
    chip.classList.add('on');
    state.filterKind = chip.dataset.kind || '';
    state.filterQ = el('c-msg-q').value.trim();
    if (state.filterQ || state.filterKind) { state.filterActive = true; runFilteredLoad(); }
    else exitFilter(true);
  });
}

function runFilteredLoad() {
  state.filterError = '';
  el('c-filter')?.classList.remove('hidden');
  el('c-filter-toggle')?.setAttribute('aria-expanded', 'true');
  el('c-filter-toggle')?.classList.add('is-on');
  el('c-filter-exit').classList.remove('hidden');
  updateFilterInfo();
  if (!state.currentChat) {
    // 没开会话时 loadMessages 会直接返回 false（不是抛错），不拦就会停在这里的“搜索中…”
    state.filterError = '请先打开一个会话';
    el('c-msgs').innerHTML = '<div class="c-empty">请先从左侧选择一个会话，再搜索聊天记录</div>';
    updateFilterInfo();
    return;
  }
  el('c-msgs').innerHTML = '<div class="c-loading">搜索中…</div>';
  const pending = loadMessages(true);
  const seq = state.loadSeq;      // loadMessages 已同步递增代数：过期失败不得覆盖新搜索
  pending.catch((e) => {
    if (gone() || seq !== state.loadSeq) return;
    state.filterError = (e && e.message) || String(e) || '未知错误';
    // 失败也不能停在“搜索中…”：消息区给空态 + 重试入口，筛选条保持原样，
    // 不静默切回未筛选列表
    el('c-msgs').innerHTML = `<div class="c-empty">搜索失败：${esc(state.filterError)}<br>` +
      '<button class="btn" id="c-filter-retry" type="button">重试</button></div>';
    el('c-filter-retry')?.addEventListener('click', () => runFilteredLoad());
    updateFilterInfo();
    toast('搜索失败: ' + state.filterError, true);
  });
}

function exitFilter(reload) {
  state.filterActive = false;
  state.filterQ = '';
  state.filterKind = '';
  state.filterError = '';
  el('c-msg-q').value = '';
  el('c-filter-exit').classList.add('hidden');
  el('c-filter-info').classList.add('hidden');
  el('c-kind-chips').querySelectorAll('.chip').forEach(n =>
    n.classList.toggle('on', !n.dataset.kind));
  if (reload && state.currentChat) {
    loadMessages(true, { stick: true }).catch(() => {});
  }
}

function updateFilterInfo() {
  const info = el('c-filter-info');
  if (!state.filterActive) { info.classList.add('hidden'); return; }
  if (state.filterError) {
    info.innerHTML = `搜索失败：${esc(state.filterError)} · 可重试或退出筛选`;
    info.classList.remove('hidden');
    return;
  }
  const parts = [];
  if (state.filterQ) parts.push(`“${esc(state.filterQ)}”`);
  if (state.filterKind) {
    const chip = el('c-kind-chips').querySelector(`.chip[data-kind="${state.filterKind}"]`);
    if (chip) parts.push(chip.textContent);
  }
  info.innerHTML = `找到 <b>${state.filterTotal}</b> 条匹配（${parts.join(' · ') || '全部'}）` +
    ' · 点击消息查看上下文';
  info.classList.remove('hidden');
}

function highlightMatches(box) {
  if (!state.filterQ) return;
  const qLow = state.filterQ.toLowerCase();
  const walker = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
  const targets = [];
  while (walker.nextNode()) {
    const n = walker.currentNode;
    if (n.parentElement && n.parentElement.closest('.m-copy, .m-time-chip, .c-newer, button, a, script, style')) continue;
    if (n.nodeValue && n.nodeValue.toLowerCase().includes(qLow)) targets.push(n);
  }
  for (const n of targets) {
    const frag = document.createDocumentFragment();
    let rest = n.nodeValue;
    let idx = rest.toLowerCase().indexOf(qLow);
    while (idx !== -1) {
      if (idx) frag.append(rest.slice(0, idx));
      const mark = document.createElement('mark');
      mark.className = 'm-hit';
      mark.textContent = rest.slice(idx, idx + state.filterQ.length);
      frag.append(mark);
      rest = rest.slice(idx + state.filterQ.length);
      idx = rest.toLowerCase().indexOf(qLow);
    }
    if (rest) frag.append(rest);
    n.replaceWith(frag);
  }
}

/** 离屏 template → DocumentFragment：筛选高亮在插入前一次性完成（减少二次遍历实时 DOM） */
function buildMessageFragment(html, doHighlight) {
  const tpl = document.createElement('template');
  tpl.innerHTML = html;
  if (doHighlight && state.filterQ) highlightMatches(tpl.content);
  return tpl.content;
}

/* ── 「回到最新」悬浮 pill ────────────────────────────────── */
export function updateJumpBottom() {
  const box = el('c-msgs');
  const pill = el('c-jump-bottom');
  if (!box || !pill) return;
  const dist = box.scrollHeight - box.scrollTop - box.clientHeight;
  if (dist <= 24) state.jumpHasNew = false;
  const threshold = Math.max(160, Math.min(360, box.clientHeight * 0.5));
  const show = !!state.currentChat && state.loadedMessages.length > 0 && dist > threshold;
  pill.classList.toggle('hidden', !show);
  if (!show) { pill.classList.remove('has-new'); return; }
  pill.classList.toggle('has-new', state.jumpHasNew);
  const label = el('c-jump-label');
  if (label) label.textContent = state.jumpHasNew ? '有新消息 · 回到最新 ↓' : '回到最新 ↓';
}

export function scrollToLatest() {
  const box = el('c-msgs');
  if (!box) return;
  const reduced = typeof SX.prefersReducedMotion === 'function' ? SX.prefersReducedMotion() : false;
  stopBottomFollow();
  state.jumpHasNew = false;
  if (reduced) {
    jumpToBottom(box);
    startBottomFollow(box);
    updateJumpBottom();
    return;
  }
  let settled = false;
  const finish = () => {
    if (settled || gone()) return;
    settled = true;
    updateJumpBottom();
    if (box.scrollHeight - box.scrollTop - box.clientHeight < 80) startBottomFollow(box);
  };
  box.addEventListener('scrollend', finish, { once: true });
  setTimeout(finish, 700);
  try {
    box.scrollTo({ top: box.scrollHeight, behavior: 'smooth' });
  } catch (e) {
    jumpToBottom(box);
    startBottomFollow(box);
    updateJumpBottom();
  }
  updateJumpBottom();
}

export async function jumpToTs(ts, key) {
  // 退出筛选并回到该消息上下文：加载 ts 之前的窗口（目标必在窗口内），
  // 再按 data-key 定位滚动 + 高亮闪烁；窗口之后的消息走"加载之后的消息"
  state.filterActive = false;
  state.filterQ = '';
  state.filterKind = '';
  state.filterError = '';
  el('c-msg-q').value = '';
  el('c-filter-exit').classList.add('hidden');
  el('c-filter-info').classList.add('hidden');
  el('c-kind-chips').querySelectorAll('.chip').forEach(n =>
    n.classList.toggle('on', !n.dataset.kind));
  const ok = await loadMessages(true, { before: ts + 1, limit: 80 });
  if (!ok) return;
  const box = el('c-msgs');
  const target = (key && box.querySelector(`.m-row[data-key="${CSS.escape(key)}"]`))
    || [...box.querySelectorAll('.m-row')].reverse()
      .find(n => (Number(n.dataset.ts) || 0) <= ts);
  if (target) {
    target.scrollIntoView({ block: 'center' });
    target.classList.add('m-flash');
    setTimeout(() => target.classList.remove('m-flash'), 1800);
  }
}
