/* 聊天查看 —— 微信风格气泡 + 时间轴 + 消息选择/复制。
   账号来自全局账号卡（SX.getAccount），本页不再自选；
   复制/提示统一走 SX.copyText / SX.toast；图片交互用事件委托，无内联事件。
   本文件为入口模块（导出 init / destroy），具体职责拆分在 ./chat/*.js。 */
import {
  state, actions, el, gone, msgKey, messageByKey, resetState,
  esc, debounce, toast, getAccount, bindDialogLightDismiss, openImageLightbox,
} from './chat/state.js';
import {
  EMPTY_CTA, bindGuideCta, showSyncStatus, loadSessions, loadSessionLayout,
  activateSessionRow, openSessionMenu, openSessionMenuForRow, renderSessions,
} from './chat/sessions.js';
import { loadFaces, messageCopyText } from './chat/render.js';
import { clearFindHighlights, closeFindBar, initFindBar } from './chat/find.js';
import { loadTimeline } from './chat/timeline.js';
import {
  setSelectionMode, toggleMessageSelection, selectTo, openRangeMenu,
  copySelectedMessages, copyWithFlash, openStatsModal, closeStatsModal,
} from './chat/selection.js';
import {
  viewportAnchorKey, restoreScrollAnchor, loadMessages, loadNewer,
  bindFilterBar, updateJumpBottom, scrollToLatest, jumpToTs,
} from './chat/messages.js';

async function openChat(s) {
  if (gone()) return;
  if (state.findOpen) closeFindBar(false);
  state.currentChat = s;
  el('c-timeline')?.classList.remove('pinned');
  document.querySelectorAll('#c-sessions .sess.sel').forEach(n => n.classList.remove('sel'));
  document.querySelectorAll('#c-sessions .sess[data-u]').forEach(n => {
    if (n.dataset.u === s.username) n.classList.add('sel');
  });
  state.earliest = 0;
  state.earliestId = 0;
  state.hasMore = false;
  state.hasNewer = false;
  state.ownerWxid = null;
  state.loadSeq++;               // 使切换会话前仍在飞的旧请求失效
  state.loading = false;
  state.loadedMessages = [];
  state.jumpHasNew = false;
  setSelectionMode(false);
  el('chat-wrap').classList.add('open');
  el('c-title').textContent = s.display;
  const typeLabel = SX.sessionCategoryLabel(s);
  el('c-sub').textContent = `${typeLabel} · 加载中`;
  el('c-msgs').innerHTML = (SX && SX.skeletonBubbles)
    ? SX.skeletonBubbles(5)
    : '<div class="c-loading">加载消息…</div>';
  updateJumpBottom();
  el('c-filter-toggle').disabled = false;
  el('c-select').disabled = false;
  el('c-stats').disabled = false;
  el('c-export').disabled = false;
  let seq;
  try {
    const msgsP = loadMessages(true, { stick: true });
    seq = state.loadSeq;               // fresh 加载已同步递增代数
    await Promise.all([msgsP, loadTimeline()]);
  } catch (e) {
    // 仅当代数未变且仍是当前会话时，才把错误写到消息区（切走后不污染新会话）
    if (gone() || seq !== state.loadSeq || s !== state.currentChat) return;
    el('c-msgs').innerHTML = `<div class="c-empty">加载失败：${esc(e.message)}<br>` +
      '<button class="btn" id="c-msgs-retry" type="button">重试</button></div>';
    el('c-msgs-retry')?.addEventListener('click', () => openChat(s));
    el('c-sub').textContent = `${SX.sessionCategoryLabel(s)} · 加载失败`;
  }
}

actions.openChat = openChat;

async function init() {
  resetState(clearFindHighlights);
  state.account = getAccount();
  if (!state.account) {
    el('c-sessions').innerHTML = EMPTY_CTA;
    bindGuideCta();
    return;
  }
  state.sessionLayout = loadSessionLayout();

  state.searchRenderDebounced = debounce(() => renderSessions(el('c-search')?.value || ''), 140);
  el('c-search').addEventListener('input', state.searchRenderDebounced);
  el('c-sessions').addEventListener('error', (ev) => {
    const img = ev.target;
    if (img && img.tagName === 'IMG' && img.dataset.ava !== undefined) {
      state.avaFailed.add(img.dataset.ava);
      img.remove();
    }
  }, true);
  // 会话列表事件委托（一次绑定，不再随 renderSessions 逐行挂监听）
  el('c-sessions').addEventListener('click', (ev) => {
    const row = ev.target.closest('.sess');
    if (row) activateSessionRow(row);
  });
  el('c-sessions').addEventListener('keydown', (ev) => {
    const row = ev.target.closest('.sess');
    if (!row) return;
    if (ev.key === 'Enter' || ev.key === ' ') {
      ev.preventDefault();
      activateSessionRow(row);
    } else if ((ev.key === 'F10' && ev.shiftKey) || ev.key === 'ContextMenu') {
      ev.preventDefault();
      openSessionMenuForRow(row);
    }
  });
  el('c-sessions').addEventListener('contextmenu', (ev) => {
    const row = ev.target.closest('.sess');
    if (!row || row.dataset.group) return;
    const s = state.sessions.find(x => x.username === row.dataset.u);
    if (!s) return;
    ev.preventDefault();
    openSessionMenu(s, ev.clientX, ev.clientY);
  });
  initFindBar();
  el('c-jump-bottom')?.addEventListener('click', scrollToLatest);
  el('c-back').addEventListener('click', () => el('chat-wrap').classList.remove('open'));
  el('c-refresh').addEventListener('click', async () => {
    const btn = el('c-refresh');
    btn.disabled = true;
    // 语境是当前账号，但服务端 sync 分支忽略账号、遍历全部微信数据目录
    // （审计 §4.2）——明示出来，多账号机器上不再显得"卡住"或"怎么这么久"。
    showSyncStatus('增量同步中（将同步全部账号）…');
    try {
      const r = await fetch('/api/run', {
        method: 'POST', headers: {'content-type': 'application/json'},
        body: JSON.stringify({ mode: 'sync', export_opts: { account: state.account } }),
      });
      if (r.status === 409) {
        const j = await r.json().catch(() => ({}));
        toast(j.error || '已有任务在运行，稍后再试', true);
        await loadSessions();              // 恢复列表，不再停留在一行字
        return;
      }
      if (!r.ok) throw new Error('启动失败');
      // 轮询到任务终态为止，接入 SX.pollUntil：后台标签自动暂停（pauseHidden）、
      // 连续失败 5 次熔断、isJobPoll 与壳层侧栏任务提示互斥并喂日志。
      // 增量日志：携带 ?since=<n>，jid 变更或 next_since < since 时自动回退全量重拉。
      const syncCursor = { jid: '', since: 0 };
      let syncLogs = [];
      const job = await new Promise((resolve, reject) => {
        SX.pollUntil(async () => {
          if (gone()) { resolve(null); return true; }
          let j = await (await fetch(`/api/job?since=${syncCursor.since}`)).json();
          if (gone()) { resolve(null); return true; }
          if (typeof j.next_since !== 'number') {
            // 旧后端不支持 since：返回的是全量日志
            syncCursor.jid = j.jid || '';
            syncCursor.since = 0;
            syncLogs = Array.isArray(j.logs) ? j.logs.slice() : [];
          } else {
            const jid = j.jid || '';
            const reset = (syncCursor.jid && jid && jid !== syncCursor.jid) ||
              j.next_since < syncCursor.since;
            if (reset) {
              const full = await (await fetch('/api/job?since=0')).json();
              syncLogs = Array.isArray(full.logs) ? full.logs.slice() : [];
              syncCursor.jid = full.jid || jid;
              syncCursor.since = typeof full.next_since === 'number' ? full.next_since : 0;
              j = { ...full, logs: syncLogs };
            } else {
              const delta = Array.isArray(j.logs) ? j.logs : [];
              syncLogs = syncCursor.since === 0 ? delta.slice() : syncLogs.concat(delta);
              if (syncLogs.length > 2000) syncLogs = syncLogs.slice(-2000);
              syncCursor.jid = jid || syncCursor.jid;
              syncCursor.since = j.next_since;
              j = { ...j, logs: syncLogs };
            }
          }
          window.__sxSideJob?.feed(j);
          if (!j.running) { resolve(j); return true; }
          if (j.logs && j.logs.length) {
            const entry = j.logs[j.logs.length - 1];
            const msg = String(entry.length >= 4 ? entry[3] : entry[1]);
            showSyncStatus(msg.substring(0, 60) + (msg.length > 60 ? '…' : ''), true);
          } else {
            showSyncStatus('增量同步中（将同步全部账号）…', true);
          }
          return false;
        }, {
          interval: 1000,
          maxFailures: 5,
          pauseHidden: true,
          immediate: true,
          isJobPoll: true,
          onFail: () => reject(new Error('与后端失去联系，请刷新页面后重试')),
        });
      });
      if (gone()) return;
      if (job && job.error) toast(`增量同步失败：${job.error}`, true);
      else if (job && job.report && job.report.cancelled) {
        toast('增量同步已取消（已完成部分保留）');
      }
      // 同步会遍历全部已配置账号，刷新前先清空跨账号会话缓存
      SX.invalidateSessions();
      await loadSessions({ force: true });
      if (gone()) return;
      if (state.currentChat) {
        // 增量同步后重渲染：先记下浏览位置——原本贴底就跟底，否则记下
        // 视口顶部那条消息做锚点，渲染完按 key 滚回去（旧实现一律不跟底，
        // 于是从中间翻看的人被弹回窗口顶部）
        const box = el('c-msgs');
        const atBottom = !box ||
          box.scrollHeight - box.scrollTop - box.clientHeight < 40;
        const anchor = atBottom ? null : viewportAnchorKey(box);
        const lastPrev = state.loadedMessages[state.loadedMessages.length - 1];
        const prevLastKey = lastPrev ? msgKey(lastPrev) : '';
        await Promise.all([loadMessages(true, { stick: atBottom }), loadTimeline()]);
        if (anchor) restoreScrollAnchor(anchor);
        if (!atBottom && prevLastKey && state.loadedMessages.length &&
            msgKey(state.loadedMessages[state.loadedMessages.length - 1]) !== prevLastKey) {
          state.jumpHasNew = true;   // 同步带来了更新的消息且用户不在底部：pill 给出提示
        }
        updateJumpBottom();
      }
    } catch (e) {
      if (!gone()) {
        el('c-sessions').innerHTML = `<div class="c-empty">刷新失败: ${esc(e.message)}</div>`;
        toast('刷新失败：' + (e.message || e), true);
      }
    } finally {
      if (!gone()) btn.disabled = false;
    }
  });
  el('c-select').addEventListener('click', () => setSelectionMode(true));
  el('c-cancel-select').addEventListener('click', () => setSelectionMode(false));
  el('c-copy-selected').addEventListener('click', copySelectedMessages);
  el('c-stats').addEventListener('click', openStatsModal);
  el('c-stats-close').addEventListener('click', closeStatsModal);
  bindDialogLightDismiss(el('c-stats-modal'));
  el('c-timeline-trigger').addEventListener('click', (ev) => {
    ev.stopPropagation();
    el('c-timeline').classList.toggle('pinned');
  });
  el('c-main')?.addEventListener('click', (ev) => {
    const tl = el('c-timeline');
    if (tl && tl.classList.contains('pinned') && !tl.contains(ev.target)) {
      tl.classList.remove('pinned');
    }
  });

  // 跳转导出页并预选当前会话；若处于多选状态，把所选范围一并带过去
  el('c-export').addEventListener('click', () => {
    if (!state.currentChat) { toast('先在左侧打开一个会话', true); return; }
    const preset = { account: state.account, chat: state.currentChat.username, display: state.currentChat.display };
    if (state.selectionMode && state.selectedKeys.size) {
      const tss = [...state.selectedKeys]
        .map(k => messageByKey(k)).filter(Boolean)
        .map(m => m.ts || 0).filter(Boolean);
      if (tss.length) {
        const day = (ts) => {
          const d = new Date(ts * 1000);
          return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
        };
        preset.range = {
          start: day(Math.min(...tss)),
          end: day(Math.max(...tss)),
          count: state.selectedKeys.size,
        };
      }
    }
    sessionStorage.setItem('siwx-export-preset', JSON.stringify(preset));
    location.hash = '#/export';
  });

  // 消息区事件委托：复制单条、图片查看、选择/范围选择、多选范围菜单（右键 / 长按）
  el('c-msgs').addEventListener('click', async (ev) => {
    if (ev.target.closest('.c-load-newer')) {
      loadNewer();
      return;
    }
    // 「选择到这里」横线：从锚点连选到这条（优先于行点击，横线不属于任何行）
    const gapEl = ev.target.closest('.sel-gap');
    if (gapEl) {
      if (state.selectionMode) {
        ev.preventDefault();
        selectTo(gapEl.dataset.gapKey);
      }
      return;
    }
    // 多选模式下点击链接只做选中，不触发跳转
    if (state.selectionMode && ev.target.closest('a')) ev.preventDefault();
    const copyBtn = ev.target.closest('.m-copy');
    if (copyBtn) {
      ev.stopPropagation();
      const row = copyBtn.closest('.m-row');
      const msg = messageByKey(row?.dataset.key);
      if (msg) await copyWithFlash(copyBtn, messageCopyText(msg), '已复制');
      return;
    }
    // 缓存占位后的图片重试：清掉失败缓存并重新挂 <img>（失败由捕获级 error 接管）
    const retrySpan = ev.target.closest('.m-retry[data-retry-src]');
    if (retrySpan) {
      const src = retrySpan.dataset.retrySrc;
      state.mediaFailCache.delete(src);
      const img2 = document.createElement('img');
      img2.className = 'm-img';
      img2.loading = 'lazy';
      img2.alt = '图片';
      img2.dataset.retry = src;
      img2.src = src + (src.includes('?') ? '&' : '?') + 'r=' + Date.now();
      retrySpan.replaceWith(img2);
      return;
    }
    const img = ev.target.closest('.m-img');
    if (img && !state.selectionMode) {
      const hqSrc = img.src.includes('hq=1') ? img.src : `${img.src}${img.src.includes('?') ? '&' : '?'}hq=1`;
      openImageLightbox(hqSrc, img.alt || '图片预览');
      return;
    }
    const finderImg = ev.target.closest('.m-finder-cover img');
    if (finderImg) {
      // 视频号卡片不承诺播放；点击封面看大图是唯一合理的后备操作
      openImageLightbox(finderImg.src, finderImg.alt || '封面大图');
      return;
    }
    const row = ev.target.closest('.m-row[data-key]');
    if (!row || !state.selectionMode) return;
    toggleMessageSelection(row.dataset.key, ev.shiftKey);
  });
  // 图片加载失败：error 不冒泡，捕获阶段接管；重试 URL 放 dataset，
  // 不再用内联 onerror（兼容 CSP no-unsafe-inline），头像失败同时记入标记
  el('c-msgs').addEventListener('error', (ev) => {
    const img = ev.target;
    if (!img || img.tagName !== 'IMG') return;
    if (img.dataset.videoPoster !== undefined) {
      // 视频海报缺失（本机没有该视频文件）：隐藏 img，卡片走 CSS 暗色占位，
      // 播放按钮仍在——点击后 <video> 的 404 会给出明确文案
      state.mediaFailCache.add(img.dataset.failKey || img.src);
      img.classList.add('m-video-noposter');
      return;
    }
    if (img.dataset.ava !== undefined) {
      state.avaFailed.add(img.dataset.ava);
      img.remove();
    } else if (img.dataset.face !== undefined) {
      // 小黄脸缺失：记入页面级缓存，重绘直接回退为字面量 [名称]
      state.mediaFailCache.add(img.dataset.failKey || ('face:' + img.dataset.face));
      const tok = img.alt || `[${img.dataset.face}]`;
      img.replaceWith(document.createTextNode(tok));
    } else if (img.dataset.finder !== undefined) {
      // 视频号封面/头像加载失败（CDN 过期）：隐藏图片保留文字信息
      state.mediaFailCache.add(img.dataset.failKey || img.src);
      img.remove();
    } else if (img.dataset.sticker !== undefined) {
      // 动画表情加载失败（CDN 过期/离线）：回退为文字，不显示重试占位
      state.mediaFailCache.add(img.dataset.failKey || img.src);
      const span = document.createElement('span');
      span.className = 'm-sticker-text';
      span.textContent = '[动画表情]';
      img.replaceWith(span);
    } else if (img.dataset.retry) {
      state.mediaFailCache.add(img.dataset.failKey || img.dataset.retry);
      SX.imgFallback(img, img.dataset.retry);
    }
  }, true);
  // 缩略图标识：本机没有 _h 高清、只有 _t 缩略图的图（微信里从未
  // 点开过原图），加载完成后加角标提示——按宽度 ≤320px 识别缩略图（实测
  // _t 约 120-260px，显示版一般 ≥600px）。load 不冒泡，与 error 同走捕获。
  el('c-msgs').addEventListener('load', (ev) => {
    const img = ev.target.closest('.m-img');
    if (!img || img.dataset.badged) return;
    if (!(img.naturalWidth > 0 && img.naturalWidth <= 320)) return;
    img.dataset.badged = '1';
    const badge = document.createElement('span');
    badge.className = 'm-img-badge';
    badge.textContent = '缩略图 · 在微信中点开原图后重新导出可得高清';
    (img.closest('.m-bubble') || img.parentElement)?.appendChild(badge);
  }, true);
  el('c-msgs').addEventListener('contextmenu', (ev) => {
    if (!state.selectionMode) return;
    const row = ev.target.closest('.m-row[data-key]');
    if (!row) return;
    ev.preventDefault();
    openRangeMenu(row.dataset.key, ev.clientX, ev.clientY);
  });
  // 视频气泡：点击 poster 换成 <video controls autoplay>（只有点开的视频才
  // 拉流量）。加载失败（文件不在本机）给出可操作文案，与图片占位口径一致
  el('c-msgs').addEventListener('click', (ev) => {
    if (state.selectionMode) return;
    const card = ev.target.closest('.m-video');
    if (!card || card.dataset.playing) return;
    ev.preventDefault();
    card.dataset.playing = '1';
    const v = document.createElement('video');
    v.className = 'm-video-el';
    v.controls = true;
    v.autoplay = true;
    v.playsInline = true;
    v.preload = 'auto';
    v.src = card.dataset.vsrc || '';
    v.addEventListener('error', () => {
      const tip = document.createElement('span');
      tip.className = 'm-video-miss';
      tip.textContent = '视频未在本机 · 在微信中播放一次后再试';
      card.replaceChildren(tip);
      card.classList.add('m-video-missed');
    });
    card.replaceChildren(v);
  });
  el('c-msgs').addEventListener('keydown', (ev) => {
    if (state.selectionMode) return;
    if (ev.key !== 'Enter' && ev.key !== ' ') return;
    const card = ev.target.closest('.m-video');
    if (!card || card.dataset.playing) return;
    ev.preventDefault();
    card.click();
  });
  // 触屏长按 500ms = 右键；菜单弹出后随后的 click 不再翻转选中
  let pressTimer = null;
  let suppressNextRowClick = false;
  el('c-msgs').addEventListener('touchstart', (ev) => {
    if (!state.selectionMode) return;
    const row = ev.target.closest('.m-row[data-key]');
    if (!row) return;
    const touch = ev.touches[0];
    pressTimer = setTimeout(() => {
      pressTimer = null;
      suppressNextRowClick = true;
      openRangeMenu(row.dataset.key, touch.clientX, touch.clientY);
    }, 500);
  }, { passive: true });
  const cancelPress = () => { if (pressTimer) { clearTimeout(pressTimer); pressTimer = null; } };
  el('c-msgs').addEventListener('touchmove', cancelPress, { passive: true });
  el('c-msgs').addEventListener('touchend', (ev) => {
    cancelPress();
    // 长按刚弹出菜单时吞掉紧随的 click，防止菜单下方消息被误选中
    if (suppressNextRowClick) {
      ev.preventDefault();
      suppressNextRowClick = false;
    }
  });

  // 滚动到顶部自动加载更早消息
  el('c-msgs').addEventListener('scroll', async () => {
    const box = el('c-msgs');
    updateJumpBottom();
    if (box.scrollTop <= 4 && state.hasMore && !state.loading && state.currentChat) {
      state.loading = true;
      const keep = box.scrollHeight;
      const seq = state.loadSeq;
      const chat = state.currentChat;
      box.insertAdjacentHTML('afterbegin', '<div class="c-loading" data-older-tip="1">加载更早消息…</div>');
      try {
        await loadMessages(false);
      } catch (e) {
        if (!gone() && seq === state.loadSeq && chat === state.currentChat) {
          toast('加载更早消息失败：' + (e.message || e), true);
        }
      } finally {
        // 仅当代数未变且会话未切换时，才回收自己的提示条、校正 scrollTop、解锁 loading
        if (!gone() && seq === state.loadSeq && chat === state.currentChat) {
          const tip = box.querySelector('[data-older-tip]');
          if (tip) tip.remove();
          // 锚定视口：直接赋值会被 scroll-behavior:smooth 拖成动画滚动
          const prev = box.style.scrollBehavior;
          box.style.scrollBehavior = 'auto';
          box.scrollTop = box.scrollHeight - keep;
          box.style.scrollBehavior = prev;
          state.loading = false;
          updateJumpBottom();
        }
      }
    }
  });

  el('c-msgs').addEventListener('click', (ev) => {
    if (!state.filterActive || state.selectionMode) return;
    const hit = ev.target.closest('.m-row');
    // 语音/视频播控（audio/video/.m-voice）不触发跳回上下文
    if (!hit || ev.target.closest('button, a, img, audio, video, .m-voice, .m-copy, .m-video, .m-retry')) return;
    jumpToTs(Number(hit.dataset.ts) || 0, hit.dataset.key || '')
      .catch(e => toast('跳转失败：' + (e.message || e), true));
  });
  el('c-filter-toggle')?.addEventListener('click', () => {
    const f = el('c-filter');
    const b = el('c-filter-toggle');
    if (!f || !b) return;
    const willOpen = f.classList.contains('hidden');
    f.classList.toggle('hidden', !willOpen);
    b.setAttribute('aria-expanded', String(willOpen));
    b.classList.toggle('is-on', willOpen);
    if (willOpen) el('c-msg-q')?.focus();
  });
  bindFilterBar();

  // 首屏两个独立请求并行（小黄脸名单 + 会话列表）
  await Promise.all([loadFaces(), loadSessions()]);
}

export function destroy() {
  closeStatsModal();
  resetState(clearFindHighlights);
}

export { init };
