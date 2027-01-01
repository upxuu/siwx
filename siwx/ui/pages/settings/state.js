/* 设置页共享状态、widgets 依赖、代际守卫与通用请求工具。 */
/* widgets.js 是 ESM：静态 import 语法插不了模板串，改用动态 import 带缓存戳 */
export const { createDropdown } = await import(`/widgets.js?v=${SX.uiVersion}`);

export const {
  esc, fetchJSON, copyText, toast, startJob, renderLog, fmtTs,
  serverSystem, pollUntil, confirmDialog,
} = window.SX;

export const state = {
  epoch: 0,                   // 页面代际：每次 init 递增，destroy 先递增再清理
  statusPromise: null,
  logLevelDrop: null,
  plgChoiceDrop: new Map(),   // 挂载元素 → choice 类插件设置的下拉实例
  hashHandler: null,
  flashTimer: null,
  autoSyncFromOverview: false,
  dsRunning: false,
  dsStop: null,               // startJob 的 stop 句柄，destroy 时停掉轮询
  mbPoll: null,
  mbDrop: null,               // 备份账号自绘下拉（原为原生 select）
};

export function el(id) { return id ? document.getElementById(id) : null; }

export function alive(ep) { return ep === state.epoch; }

export function isWinPlatform() {
  return serverSystem().then(sys => sys
    ? sys === 'windows'
    : /^Win/i.test(navigator.platform || ''));
}

/** 带超时的 fetchJSON（AbortController）：供可能访问外网的更新检测使用 */
export async function fetchJSONWithTimeout(url, opts = {}, ms = 8000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), ms);
  try {
    return await fetchJSON(url, { ...opts, signal: ctrl.signal });
  } catch (e) {
    if (e && e.name === 'AbortError') {
      const err = new Error(`请求超时（${Math.round(ms / 1000)} 秒）`);
      err.name = 'TimeoutError';
      throw err;
    }
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

export function getStatus(force = false) {
  if (force || !state.statusPromise) {
    state.statusPromise = fetchJSON('/api/status').catch(err => {
      state.statusPromise = null;
      throw err;
    });
  }
  return state.statusPromise;
}

export async function confirmThen(msg, fn, opts) {
  if (await confirmDialog(msg, opts)) fn();
}
