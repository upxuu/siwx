/* 聊天页共享状态、widgets 依赖、DOM/竞态守卫与通用小工具。
   所有子模块统一通过 state 读取/写入可变状态，避免散落的全局可变变量与循环依赖。 */
/* widgets.js 是 ESM：静态 import 语法插不了模板串，改用动态 import 带缓存戳 */
export const { openMenu, closeMenu } = await import(`/widgets.js?v=${SX.uiVersion}`);

export const {
  esc, debounce, fetchJSON, fmtTs, fmtListTs, copyText, toast, getAccount, go,
  isOfficialSession, sessionCategory, sessionCategoryLabel, SESSION_FOLD_GROUPS,
  sessionAvatarHtml, bindDialogLightDismiss, openImageLightbox,
} = window.SX;

export const state = {
  account: null,
  sessions: [],
  currentChat: null,
  foldOpen: {},
  earliest: 0,
  earliestId: 0,      // 翻页游标第二分量：同一秒的消息按 local_id 续翻
  hasMore: false,
  hasNewer: false,    // 时间轴跳转后窗口之后（更新）的消息是否可继续加载
  ownerWxid: null,    // 服务端解析的本人展示 wxid（账号目录名可能带设备后缀）
  loading: false,
  loadedMessages: [],
  // 请求代数守卫：fresh 加载（打开会话/跳转/刷新）递增序号，使仍在飞的
  // 旧请求（滚动加载/上一次跳转）返回后直接丢弃，避免旧响应覆盖新页面
  loadSeq: 0,
  timelineMonths: [],
  timelineDayCache: new Map(),
  selectionMode: false,
  selectedKeys: new Set(),
  rangeAnchorKey: null,
  bottomFollow: null,
  // ── 聊天内搜索/筛选（微信式查找聊天内容）──
  filterActive: false,   // 任一筛选条件生效即进入筛选模式：列表只显示匹配消息
  filterQ: '',           // 关键词（大小写不敏感）
  filterKind: '',        // 类型筛选：''=全部
  filterTotal: 0,        // 最近一次筛选的匹配总数（服务端精确返回）
  filterError: '',       // 最近一次筛选的失败原因（'' = 正常）：消息区显示重试入口
  // 头像 404 标记：失败过的头像不再反复请求（几百会话 = 几百次请求的风暴源）
  avaFailed: new Set(),
  // 页面级媒体失败缓存：wx-face / 图片 / 视频封面等 404 后重绘不再重复请求
  mediaFailCache: new Set(),
  searchRenderDebounced: null,
  docKeydown: null,
  onChatJumpEv: null,
  // 会话本地排布（置顶/置底）：按账号持久化到 localStorage
  sessionLayout: { pin: [], bottom: [] },
  // ── 页内查找（Ctrl/Cmd+F，CSS Custom Highlight API + mark 降级）──
  findOpen: false,
  findQuery: '',
  findMatches: [],        // [{ range, row }] 或 mark 元素由 findMarks 记录
  findMarks: [],
  findCur: -1,
  findUseApi: false,
  findSavedScroll: null,
  findSavedFocus: null,
  findComposing: false,
  // ── 「回到最新」悬浮 pill ──
  jumpHasNew: false,
};

// 入口模块（chat.js）启动时注入的跨模块回调，避免子模块反向 import chat.js
export const actions = {
  openChat: null,
};

export function el(id) { return document.getElementById(id); }

/** 页面存活哨兵：视图被下一次导航换掉后，仍在飞的异步回调必须就此止步，
 *  否则对已卸载元素 el(...).innerHTML 赋值会抛 null 错误（app.js 兜底横幅）。 */
export function gone() { return !document.getElementById('chat-wrap'); }

export function msgKey(m) {
  return `${m.ts || 0}:${m.id || 0}:${m.platformMessageId || ''}`;
}

export function messageByKey(key) {
  return state.loadedMessages.find(m => msgKey(m) === key);
}

export function ownerUsername() {
  return /^wxid_.+_\d+$/.test(state.account || '') ? state.account.replace(/_\d+$/, '') : state.account;
}

/** 让消息区立即回到底部。
 *  #c-msgs 有 scroll-behavior:smooth，直接赋值 scrollTop 会被 CSS
 *  拖成一场漫长的平滑滚动——看起来就是"没跳到底部"。这里临时
 *  关掉平滑行为瞬时贴底。 */
export function jumpToBottom(box) {
  const prev = box.style.scrollBehavior;
  box.style.scrollBehavior = 'auto';
  box.scrollTop = box.scrollHeight;
  box.style.scrollBehavior = prev;
}

export function stopBottomFollow() {
  if (state.bottomFollow) { state.bottomFollow.stop(); state.bottomFollow = null; }
}

export function resetState(clearFind) {
  if (state.docKeydown) { document.removeEventListener('keydown', state.docKeydown, true); state.docKeydown = null; }
  if (state.onChatJumpEv) { window.removeEventListener('siwx:chat-jump', state.onChatJumpEv); state.onChatJumpEv = null; }
  if (clearFind) clearFind();
  state.findOpen = false;
  state.findQuery = '';
  state.findMatches = [];
  state.findMarks = [];
  state.findCur = -1;
  state.findSavedScroll = null;
  state.findSavedFocus = null;
  state.findComposing = false;
  state.jumpHasNew = false;
  state.mediaFailCache.clear();
  state.sessionLayout = { pin: [], bottom: [] };
  stopBottomFollow();
  closeMenu();
  if (state.searchRenderDebounced) { state.searchRenderDebounced.cancel(); state.searchRenderDebounced = null; }
  state.loadSeq += 1;
  state.account = null;
  state.sessions = [];
  state.currentChat = null;
  state.foldOpen = {};
  state.earliest = 0;
  state.earliestId = 0;
  state.hasMore = false;
  state.hasNewer = false;
  state.ownerWxid = null;
  state.loading = false;
  state.loadedMessages = [];
  state.timelineMonths = [];
  state.timelineDayCache.clear();
  state.selectionMode = false;
  state.selectedKeys.clear();
  state.rangeAnchorKey = null;
  state.filterActive = false;
  state.filterQ = '';
  state.filterKind = '';
  state.filterTotal = 0;
  state.filterError = '';
  state.avaFailed.clear();
}
