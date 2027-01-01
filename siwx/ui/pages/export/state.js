/* 导出页共享状态、widgets 依赖、DOM/存储/排除判定工具。
   所有子模块统一通过 state 读取/写入可变状态，避免散落的模块级可变变量与循环依赖。 */
/* widgets.js 是 ESM：静态 import 语法插不了模板串，改用动态 import 带缓存戳 */
export const { createDropdown, createDatePicker } = await import(`/widgets.js?v=${SX.uiVersion}`);

export const {
  esc, debounce, fetchJSON, fmtListTs, toast, getAccount, setAccount, go,
  copyText, pollUntil, renderLogLines, isOfficialSession, sessionCategory,
  sessionCategoryLabel, SESSION_FOLD_GROUPS, matchSession,
  sessionAvatarHtml, bindDialogLightDismiss, confirmDialog,
} = window.SX;

export const state = {
  account: null,
  sessions: [],
  selected: new Set(),       // 已勾选 username 集合
  chatPreset: null,
  chatRange: null,           // 聊天页多选带入的范围 {account, chat, display, start, end, count}
  running: false,
  // 本页最近一次发起任务的 mode（export / convert）：取消前先核对，
  // 避免把别的页面（如设置页同步）发起的任务一并取消
  currentRunMode: null,
  pollTimer: null,
  fmtDrop: null,
  packDrop: null,
  tplDrop: null,
  startPick: null,
  endPick: null,
  // 名单模态框：排除正则（null = 没配；excludeInvalid = 输入了非法正则）
  excludeRe: null,
  excludeInvalid: false,
  overrides: new Map(),      // 手动勾选覆盖：username → 是否导出；仅存与默认判定不同的项
  rosterFilter: 'all',       // 名单筛选：all / in（将导出）/ ex（被排除）
  // 左侧列表：类型快捷筛选 + 折叠分组展开态
  listFilter: 'all',
  foldOpen: {},
  // 控制台：暂停时不渲染但仍缓存最新日志，恢复后一次刷齐
  logPaused: false,
  lastLogs: [],
  lastLogSig: '',            // 上次渲染的日志签名（轮询判重，无变化跳过重绘）
  hideCardTimer: null,       // 终局后隐藏进度卡的延时器（新任务开始时取消）
  // 本次运行的勾选/排除回显（页面刷新后丢失，仅当次会话展示）
  lastRunStats: null,
  // 最近一次导出/转换的目录与模板：结果面板"补生成格式"（方案 A）要用
  lastExportDir: null,
  lastTemplate: '',
  savedCfgTemplate: null,    // 从 localStorage 恢复的模板名，待 loadTemplates() 列表到位后再次校准
  // 最近一次发起任务的类型与参数：结果面板的"重试"按此分派，
  // 补生成失败重试补生成，只有导出失败才重跑一次全量导出
  lastTask: { mode: 'export' },
  // 任务日志增量游标：{ jid, since }——轮询带 ?since=<n>，jid 变更或回退时重置
  jobCursor: { jid: '', since: 0 },
  // 头像 404 标记：失败过的头像不再反复请求（与聊天页同一策略）
  avaFailed: new Set(),
  searchRenderDebounced: null,
  rosterSearchDebounced: null,
};

// 跨模块回调注册表（由 runner.js 注册），避免 result.js 反向 import runner.js
export const actions = {
  run: null,
  runConvert: null,
};

export function el(id) { return document.getElementById(id); }

/** 页面存活哨兵：视图被下一次导航换掉后，仍在飞的异步回调必须就此止步 */
export function gone() { return !document.getElementById('e-run'); }

export function store(k, v) {
  try {
    if (v == null) localStorage.removeItem(k);
    else localStorage.setItem(k, v);
  } catch (e) { /* localStorage 不可用则仅本次会话内生效 */ }
}

export function loadStore(k) {
  try { return localStorage.getItem(k); } catch (e) { return null; }
}

export function excludeStoreKey() { return `siwx-export-exclude:${state.account || ''}`; }
export function overrideStoreKey() { return `siwx-export-override:${state.account || ''}`; }
export function officialStoreKey() { return `siwx-export-noofficial:${state.account || ''}`; }
export function imStoreKey() { return `siwx-export-noim:${state.account || ''}`; }
export function systemStoreKey() { return `siwx-export-nosystem:${state.account || ''}`; }
export function nonfriendStoreKey() { return `siwx-export-nononfriend:${state.account || ''}`; }
export function foldStoreKey() { return `siwx-export-fold:${state.account || ''}`; }
export function cfgStoreKey() { return `siwx-export-cfg:${state.account || ''}`; }

export function kindMatch(s, f) {
  if (f === 'all') return true;
  const cat = sessionCategory(s);
  if (f === 'official') return cat === 'official';
  if (f === 'group') return cat === 'group';
  if (f === 'wecom') return cat === 'wecom' || cat === 'kefu';
  if (f === 'nonfriend') return cat === 'nonfriend';
  if (f === 'system') return cat === 'system' || cat === 'bot';
  return cat === 'friend';  // 兼容旧值 chat
}

/** 当前筛选条件下的可见会话（搜索框 + 类型快捷筛选） */
export function visibleSessions() {
  const kw = el('e-search').value;
  return state.sessions.filter(s => matchSession(s, kw) && kindMatch(s, state.listFilter));
}

/* ── 排除判定：正则 / 公众号开关 → 默认判定；手动覆盖优先 ─────── */

export function defaultExcluded(s) {
  const reHit = state.excludeRe instanceof RegExp &&
    (state.excludeRe.test(s.display || '') || state.excludeRe.test(s.username || ''));
  if (reHit) return true;
  const cat = sessionCategory(s);
  if (cat === 'official') return !!el('e-noofficial')?.checked;
  if (cat === 'wecom' || cat === 'kefu') return !!el('e-noim')?.checked;
  if (cat === 'system' || cat === 'bot') return !!el('e-nosystem')?.checked;
  if (cat === 'nonfriend') return !!el('e-nononfriend')?.checked;
  return false;
}

export function isExcluded(s) {
  if (state.overrides.has(s.username)) return !state.overrides.get(s.username);
  return defaultExcluded(s);
}

export function rosterList() {
  return state.sessions.filter(s => state.selected.has(s.username));
}

export function resetState() {
  if (state.searchRenderDebounced) { state.searchRenderDebounced.cancel(); state.searchRenderDebounced = null; }
  if (state.rosterSearchDebounced) { state.rosterSearchDebounced.cancel(); state.rosterSearchDebounced = null; }
  if (state.pollTimer) { state.pollTimer.stop(); state.pollTimer = null; }
  clearTimeout(state.hideCardTimer);
  state.hideCardTimer = null;
  if (state.fmtDrop) { state.fmtDrop.destroy(); state.fmtDrop = null; }
  if (state.packDrop) { state.packDrop.destroy(); state.packDrop = null; }
  if (state.tplDrop) { state.tplDrop.destroy(); state.tplDrop = null; }
  if (state.startPick) { state.startPick.destroy(); state.startPick = null; }
  if (state.endPick) { state.endPick.destroy(); state.endPick = null; }
  const rosterDlg = el('e-roster-modal');
  if (rosterDlg && rosterDlg.open) rosterDlg.close('');
  state.account = null;
  state.sessions = [];
  state.selected.clear();
  state.chatPreset = null;
  state.chatRange = null;
  state.running = false;
  state.currentRunMode = null;
  state.excludeRe = null;
  state.excludeInvalid = false;
  state.overrides.clear();
  state.rosterFilter = 'all';
  state.listFilter = 'all';
  state.foldOpen = {};
  state.logPaused = false;
  state.lastLogs = [];
  state.lastLogSig = '';
  state.lastRunStats = null;
  state.lastExportDir = null;
  state.lastTemplate = '';
  state.savedCfgTemplate = null;
  state.lastTask = { mode: 'export' };
  state.jobCursor = { jid: '', since: 0 };
  state.avaFailed.clear();
}
