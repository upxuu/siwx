/* 朋友圈页共享响应式状态（store）、生命周期句柄（state）、widgets 依赖与 URL/表情/灯箱工具。 */
import { pad, resetCdnHosts } from './utils.js';

/* widgets.js 是 ESM：静态 import 语法插不了模板串，改用动态 import 带缓存戳 */
export const { createDropdown, openMenu } = await import(`/widgets.js?v=${SX.uiVersion}`);

export const {
  fetchJSON, copyText, fmtTs, fmtDate, safeUrl, esc, pollUntil,
  bindDialogLightDismiss, confirmDialog, openImageLightbox,
} = window.SX;

/* 轻反馈走全局 toast（壳层统一体系）；store.notice 只承载常驻提示
   （如"本地朋友圈图片只包含已下载资源"这类说明性文案） */
export function toast(text, err) {
  window.SX.toast(text, err);
}

/* ── 非响应式实例/生命周期状态 ── */
export const state = {
  app: null,
  vm: null,
  pollTimer: null,
  docClick: null,
  keyDown: null,
  kwTimer: null,
  io: null,
  initSeq: 0,      // 页面实例代次：init/destroy 递增，destroy 后在飞异步一律作废
  loadSeq: 0,      // 列表加载代次：筛选快切时旧响应不落地（不闪旧结果）
  // 导出任务日志增量游标：{ jid, since }——轮询带 ?since=<n>，兼容旧后端
  jobCursor: { jid: '', since: 0 },
  exportLogs: [],
  faceNames: new Set(),
};

export function alive(seq) {
  return seq === state.initSeq;
}

/* ══ 响应式共享状态 ═══════════════════════════════════════════ */

export const store = Vue.reactive({
  account: '',
  accounts: [],                // /api/sns/accounts：用于校验全局账号有无朋友圈库
  friends: [],
  friendsLoaded: false,
  friendsLoading: false,
  friendsError: '',

  timeline: [],
  before: null,
  hasMore: false,
  loading: false,
  loadFailed: false,
  _pendingLoad: false,
  _pendingReset: false,
  emptyText: '没有符合条件的动态',
  notice: '',

  kwInput: '',
  keyword: '',
  username: '',
  start: null,
  end: null,
  rangeKey: 'all',
  rangeLabel: '全部时间',

  pops: { range: false, user: false, export: false },
  draft: { start: null, end: null },
  cal: { y: 0, m: 0, jump: null },
  userQuery: '',
  userSort: 'count-desc',

  lightbox: { visible: false, src: '', video: false, items: [], index: 0 },
  modal: { visible: false, post: null, error: '' },
  meAvaOk: false,

  exportFmt: 'json',
  exportMedia: false,
  exportConc: 5,
  exportState: 'idle',     // idle | running | ok | error
  exportProgress: '',
  exportResult: null,
  exportError: '',
  exportCancelling: false,
});

export const friendMap = Vue.computed(() => {
  const m = new Map();
  for (const f of store.friends) m.set(f.username, f);
  return m;
});

export function nameOf(username) {
  const f = friendMap.value.get(username);
  return (f && f.display) || username || '';
}

/** 昵称优先，其次回退（评论里 XML 自带 nickname） */
export function displayOf(username, fallback) {
  const f = friendMap.value.get(username);
  return (f && f.display) || fallback || username || '';
}

export function avaUrl(username) {
  return `/api/chat/avatar?account=${encodeURIComponent(store.account)}&username=${encodeURIComponent(username)}`;
}

export function mediaUrl(m) {
  const q = new URLSearchParams({ account: store.account, url: m.url || '', key: m.key || '', token: m.token || '' });
  return `/api/sns/media?${q}`;
}

/** 视频封面缩略图：朋友圈视频封面同样经过 ISAAC64 加密，必须一并传 key。 */
export function videoThumbUrl(m) {
  if (!m || !m.thumb_url) return '';
  const q = new URLSearchParams({
    account: store.account,
    url: m.thumb_url || '',
    key: m.key || '',
    token: m.thumb_token || '',
  });
  return `/api/sns/media?${q}`;
}

export function proxyUrl(url) {
  return `/api/sns/media?${new URLSearchParams({ account: store.account, url: url || '' })}`;
}

export function emojiUrl(e) {
  const q = new URLSearchParams({
    account: store.account,
    emoji: JSON.stringify({ url: e.url || '', encrypt_url: e.encrypt_url || '', aes_key: e.aes_key || '' }),
  });
  return `/api/sns/emoji?${q}`;
}

export function fmtDur(sec) {
  const n = Math.floor(Number(sec) || 0);
  if (n <= 0) return '';
  return `${Math.floor(n / 60)}:${pad(n % 60)}`;
}

/* ── 小黄脸（微信内置表情）────────────────────────────────────
 * 朋友圈正文/评论里存的是 [庆祝] 这类文本标签，这里把它们替换成官方表情图。
 * 名单来自 /api/sns/faces（与聊天页、导出共用 wx_faces.py 的权威表），
 * 名单未到或后端缺失时保持纯文本；未知名标签原样保留（不能吞掉原文）。
 * 替换发生在 esc() 之后，所以文本里的 < > & 已被转义，不存在 XSS 面。 */
export async function loadFaceNames() {
  const seq = state.initSeq;
  try {
    const d = await fetchJSON('/api/sns/faces');
    if (seq !== state.initSeq) return;            // 页面已销毁/重建：不写新页面的名单
    state.faceNames = new Set(d.names || []);
  } catch (e) {
    if (seq === state.initSeq) state.faceNames = new Set();   // 后端不支持时退化为纯文本
  }
}

const FACE_TOKEN_RE = /\[[^\[\]\n]{1,20}\]/g;
export function faceHtml(text) {
  const s = esc(text || '');
  if (!state.faceNames.size) return s;
  return s.replace(FACE_TOKEN_RE, tok => {
    const name = tok.slice(1, -1);
    if (!state.faceNames.has(name)) return tok;
    return `<img class="wx-face" alt="${tok}" title="${tok}" loading="lazy"`
         + ` src="/api/sns/face?name=${encodeURIComponent(name)}">`;
  });
}

/* ── 灯箱翻页（模块级：卡片组件与页面级键盘导航共用）────────── */
export function lbSync() {
  const lb = store.lightbox;
  const cur = lb.items[lb.index];
  if (cur) { lb.src = cur.src; lb.video = cur.video; }
}

export function lbStep(delta) {
  const lb = store.lightbox;
  const next = lb.index + delta;
  if (next < 0 || next >= lb.items.length) return;
  lb.index = next;
  lbSync();
}

/** 媒体加载失败：**必须可见**（以前是静默隐藏，用户只看到空白）。
 *  不改 DOM（直接 remove 会与 Vue v-for 补丁冲突），只在对应响应式对象上打标记，
 *  由模板渲染占位条。 */
export function markMediaFail(obj, isVideo) {
  if (!obj || typeof obj !== 'object') return;
  obj._bad = true;
  if (isVideo) obj._badVideo = true;
}

/* 最近一条任务日志的可读文案（/api/job 日志条目兼容 2 元与 4 元形态） */
export function lastJobLogMsg(logs) {
  const arr = logs || [];
  if (!arr.length) return '';
  const last = arr[arr.length - 1];
  return String(last.length >= 4 ? last[3] : last[1]);
}

export function resetState() {
  if (state.pollTimer) { state.pollTimer.stop(); state.pollTimer = null; }
  clearTimeout(state.kwTimer);
  state.kwTimer = null;
  resetCdnHosts();
  state.faceNames = new Set();
  state.jobCursor = { jid: '', since: 0 };
  state.exportLogs = [];
  Object.assign(store, {
    account: '',
    accounts: [],
    friends: [],
    friendsLoaded: false,
    friendsLoading: false,
    friendsError: '',
    timeline: [],
    before: null,
    hasMore: false,
    loading: false,
    loadFailed: false,
    _pendingLoad: false,
    _pendingReset: false,
    emptyText: '没有符合条件的动态',
    notice: '',
    kwInput: '',
    keyword: '',
    username: '',
    start: null,
    end: null,
    rangeKey: 'all',
    rangeLabel: '全部时间',
    pops: { range: false, user: false, export: false },
    draft: { start: null, end: null },
    cal: { y: 0, m: 0, jump: null },
    userQuery: '',
    userSort: 'count-desc',
    modal: { visible: false, post: null, error: '' },
    meAvaOk: false,
    exportFmt: 'json',
    exportMedia: false,
    exportConc: 5,
    exportState: 'idle',
    exportProgress: '',
    exportResult: null,
    exportError: '',
    exportCancelling: false,
  });
}
