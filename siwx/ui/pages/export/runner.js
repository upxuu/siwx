/* 导出任务调度：增量日志轮询、现场恢复、协作取消、全量导出与格式补生成。 */
import {
  state, actions, el, gone, isExcluded, esc, toast, pollUntil, confirmDialog,
} from './state.js';
import { renderSessions, saveCfg, updateCount } from './sessions.js';
import { renderProgress, renderLogsIfChanged, renderResult } from './result.js';

/** 拉取 /api/job 增量日志：携带 ?since=<n>，兼容无 next_since/jid 的旧后端。
 *  返回对象的 logs 始终是完整日志数组（供 renderResult / 控制台复用）。 */
export async function fetchJobDelta() {
  const since = Number(state.jobCursor.since) || 0;
  let forcedFull = false;
  let r = await fetch(`/api/job?since=${since}`);
  if (!r.ok) {
    // 旧后端若拒绝未知参数：回退无参全量，并强制按全量语义处理
    forcedFull = true;
    r = await fetch('/api/job');
    if (!r.ok) throw new Error(`服务返回 HTTP ${r.status}，请重试或到日志页查看详情`);
  }
  let job = await r.json().catch(() => ({}));
  if (forcedFull || typeof job.next_since !== 'number') {
    state.jobCursor = {
      jid: job.jid || '',
      since: forcedFull && typeof job.next_since === 'number' ? job.next_since : 0,
    };
    state.lastLogs = Array.isArray(job.logs) ? job.logs.slice() : [];
    return { ...job, logs: state.lastLogs };
  }
  const jid = job.jid || '';
  const reset = (state.jobCursor.jid && jid && jid !== state.jobCursor.jid) || job.next_since < since;
  if (reset) {
    const r2 = await fetch('/api/job?since=0');
    if (!r2.ok) {
      state.jobCursor = { jid: jid || state.jobCursor.jid, since: 0 };
      state.lastLogs = [];
      return { ...job, logs: state.lastLogs };
    }
    const full = await r2.json().catch(() => ({}));
    if (typeof full.next_since !== 'number') {
      state.jobCursor = { jid: full.jid || jid, since: 0 };
      state.lastLogs = Array.isArray(full.logs) ? full.logs.slice() : [];
      return { ...full, logs: state.lastLogs };
    }
    state.lastLogs = Array.isArray(full.logs) ? full.logs.slice() : [];
    state.jobCursor = { jid: full.jid || jid, since: full.next_since };
    return { ...full, logs: state.lastLogs };
  }
  const delta = Array.isArray(job.logs) ? job.logs : [];
  state.lastLogs = since === 0 ? delta.slice() : state.lastLogs.concat(delta);
  if (state.lastLogs.length > 4000) state.lastLogs = state.lastLogs.slice(-4000);
  state.jobCursor = { jid: jid || state.jobCursor.jid, since: job.next_since };
  return { ...job, logs: state.lastLogs };
}

export async function fetchJobFull() {
  let r = await fetch('/api/job?since=0');
  if (!r.ok) r = await fetch('/api/job');
  if (!r.ok) throw new Error(`服务返回 HTTP ${r.status}`);
  return r.json();
}

/** 切页/刷新后的任务现场恢复：/api/job 在任务终局后仍持久保留 report 与
 *  日志（_job 直到下一次 /api/run 才重置），init 拉一次把界面重新挂上——
 *  导出期间切页再回来，结果与"打开目录"不再丢失。
 *  只接管 export / convert 两种任务（同步、引导提取等由发起页负责）；
 *  后端离线时维持页面现状，用户操作时自会看到报错。 */
export async function restoreJob() {
  let job;
  try { job = await fetchJobFull(); }
  catch (e) { return; }
  if (gone() || state.running) return;
  const mode = job.mode;
  if (mode !== 'export' && mode !== 'convert') return;
  // 恢复出的初始游标：后续轮询只拉新增日志
  state.jobCursor = {
    jid: job.jid || '',
    since: typeof job.next_since === 'number' ? job.next_since : 0,
  };
  state.lastLogs = Array.isArray(job.logs) ? job.logs.slice() : [];
  if (job.running) {
    // 进行中：恢复进度卡与轮询（复用 poll，任务终局自动渲染结果面板）
    state.running = true;
    state.currentRunMode = mode;
    state.lastTask = { mode };
    updateCount();
    el('e-progress-card').classList.remove('hidden');
    resetCancelButton();
    renderLogsIfChanged(state.lastLogs);
    renderProgress(job);
    poll();
    return;
  }
  if (!job.done || (!job.report && !job.error)) return;
  // 已终局：直接走现有渲染（export/convert 两种 report 都认得）。
  // 失败任务的输出目录由后端随 _job.export_dir 带回，顺手恢复——
  // 补生成失败后的"重试"也依赖它才能落回正确目录。
  if (job.export_dir) state.lastExportDir = job.export_dir;
  state.lastTask = { mode };
  if (mode === 'export' && (job.error || !(job.report && job.report.sessions))) {
    try {
      const saved = JSON.parse(sessionStorage.getItem('siwx-last-export') || 'null');
      if (saved && saved.account === state.account && Array.isArray(saved.chats)) {
        for (const u of saved.chats) {
          if (state.sessions.some(s => s.username === u)) state.selected.add(u);
        }
        if (saved.lastRunStats) state.lastRunStats = saved.lastRunStats;
        renderSessions();
        updateCount();
      }
    } catch (e) { /* 忽略 */ }
  }
  renderResult(job);
}

export function resetCancelButton() {
  const b = el('e-cancel');
  b.classList.remove('hidden');
  b.disabled = false;
  b.textContent = '取消任务';
}

/** 协作式取消：请求受理后等任务走到最近检查点才真正停止（优雅停止，
 *  已完成会话保留）。409 = 任务刚好结束，无需处理。
 *  取消是全局的：POST 前必须先核对当前任务的 mode，避免误杀其他页面
 *  发起的任务（设置页同步、MCP 等）。 */
export async function requestCancel() {
  const b = el('e-cancel');
  b.disabled = true;
  b.textContent = '正在取消…';
  try {
    const job = await (await fetch('/api/job')).json();
    if (!job.running) { resetCancelButton(); return; }
    if (state.currentRunMode && job.mode && job.mode !== state.currentRunMode) {
      toast('当前运行的任务不是本页面发起的，未取消', true);
      resetCancelButton();
      return;
    }
    const r = await fetch('/api/job/cancel', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ mode: state.currentRunMode }),
    });
    if (r.status === 409) { resetCancelButton(); return; }
    if (!r.ok) throw new Error('取消请求失败');
  } catch (e) {
    resetCancelButton();
    toast(`取消请求失败：${e.message}`, true);
  }
}

/** 启动失败（409 / 网络错误）后的回收：进度卡与取消按钮随任务一起消失，
 *  日志里保留错误行，避免界面上留下一个指向别的任务的取消按钮。 */
function clearRunUiOnStartFailure(message) {
  if (gone()) return;
  resetCancelButton();
  el('e-cancel').classList.add('hidden');
  el('e-progress-card').classList.add('hidden');
  el('e-log').innerHTML = `<div class="log-line err">${esc(message)}</div>`;
}

/** 方案 A：对最近一次 JSON 导出目录就地补生成格式（不重跑解密）。 */
export async function runConvert(formats, overwrite = false) {
  if (state.running || !state.lastExportDir) return;
  clearTimeout(state.hideCardTimer);
  state.hideCardTimer = null;
  state.lastLogSig = '';
  state.running = true;
  state.currentRunMode = 'convert';
  state.lastTask = { mode: 'convert', formats, overwrite };
  state.jobCursor = { jid: '', since: 0 };
  state.lastLogs = [];
  updateCount();
  el('e-log').replaceChildren();
  el('e-result').replaceChildren();
  el('e-result-card')?.classList.add('hidden');
  el('e-progress-card').classList.remove('hidden');
  el('e-bar').style.width = '0%';
  el('e-prog-text').textContent = '准备补生成…';
  resetCancelButton();
  const body = {
    mode: 'convert',
    export_opts: {
      dir: state.lastExportDir,
      formats,
      overwrite,
      template: state.lastTemplate || undefined,
    },
  };
  try {
    const r = await fetch('/api/run', {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (r.status === 409) throw new Error('已有任务在运行');
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      throw new Error(j.error || '启动失败');
    }
    poll();
  } catch (e) {
    state.running = false;
    state.currentRunMode = null;
    updateCount();
    clearRunUiOnStartFailure(e.message);
  }
}

export async function run() {
  if (state.running) return;
  clearTimeout(state.hideCardTimer);
  state.hideCardTimer = null;
  // 常规路径「开始导出」按钮在未勾选时本就置灰；走到这里的还有结果面板的
  // 「↻ 重试」（restoreJob 恢复的失败结果，切页回来后 selected 已为空）——
  // 静默 return 会让重试点了没反应，必须给出提示（审计任务4复核发现的缺陷）
  if (!state.selected.size) { toast('请先勾选要导出的会话', true); return; }
  const fmts = Array.isArray(state.fmtDrop.value) ? state.fmtDrop.value : [state.fmtDrop.value];
  if (!fmts.length) { toast('请至少选择一种导出格式', true); return; }
  const picked = state.sessions.filter(s => state.selected.has(s.username));
  const excludedN = picked.filter(isExcluded).length;
  const chats = picked.filter(s => !isExcluded(s))
    .map(s => ({ chat: s.username, display: s.display }));
  if (excludedN) toast(`排除规则已剔除 ${excludedN} 个会话，不参与导出`);
  if (!chats.length) { toast('排除后没有可导出的会话', true); return; }
  // 大批量 + 媒体的组合可能要跑很久，先确认再开工
  const heavy = el('e-media').checked || el('e-voice').checked || el('e-ava').checked;
  if ((chats.length >= 30 && heavy) || chats.length >= 80) {
    if (!(await confirmDialog(`即将导出 ${chats.length} 个会话${heavy ? '（含媒体处理，耗时较长）' : ''}，确定开始？`))) return;
  }
  saveCfg();
  state.lastRunStats = { picked: picked.length, excluded: excludedN, export: chats.length };
  try {
    sessionStorage.setItem('siwx-last-export', JSON.stringify({
      account: state.account,
      chats: [...state.selected],
      lastRunStats: state.lastRunStats,
    }));
  } catch (e) { /* 忽略 */ }
  const body = {
    mode: 'export',
    export_opts: {
      account: state.account,
      chats,
      format: fmts,
      pack: state.packDrop.value,
      template: state.tplDrop.value,
      start: state.startPick.value || null,
      end: state.endPick.value || null,
      messages: el('e-msg').checked,
      media: el('e-media').checked,
      voice: el('e-voice').checked,
      avatars: el('e-ava').checked,
    },
  };
  state.running = true;
  state.currentRunMode = 'export';
  state.lastTask = { mode: 'export' };
  state.lastLogSig = '';
  updateCount();
  state.lastTemplate = state.tplDrop.value || '';
  state.jobCursor = { jid: '', since: 0 };
  state.lastLogs = [];
  el('e-log').replaceChildren();
  el('e-result').replaceChildren();
  el('e-result-card')?.classList.add('hidden');
  el('e-progress-card').classList.remove('hidden');
  el('e-bar').style.width = '0%';
  el('e-prog-text').textContent = '准备中…';
  resetCancelButton();
  try {
    const r = await fetch('/api/run', {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (r.status === 409) throw new Error('已有任务在运行');
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      throw new Error(j.error || '启动失败');
    }
    poll();
  } catch (e) {
    state.running = false;
    state.currentRunMode = null;
    updateCount();
    clearRunUiOnStartFailure(e.message);
  }
}

export function poll() {
  if (state.pollTimer) { state.pollTimer.stop(); state.pollTimer = null; }
  state.pollTimer = pollUntil(async () => {
    if (gone()) return true;
    const job = await fetchJobDelta();
    if (gone()) return true;
    window.__sxSideJob?.feed(job);
    state.lastLogs = job.logs || [];
    if (!state.logPaused) renderLogsIfChanged(state.lastLogs);
    renderProgress(job);
    if (!job.running) {
      state.pollTimer = null;
      state.running = false;
      state.currentRunMode = null;
      updateCount();
      el('e-cancel').classList.add('hidden');
      el('e-bar').style.width = '100%';
      const card = el('e-progress-card');
      clearTimeout(state.hideCardTimer);
      state.hideCardTimer = setTimeout(() => {
        state.hideCardTimer = null;
        // 600ms 内用户可能已开始新一轮任务：此时不能把新任务的进度卡藏掉
        if (state.running) return;
        if (card.isConnected) card.classList.add('hidden');
      }, 600);
      renderResult(job);
      el('e-result-card')?.classList.remove('hidden');
      el('e-result-card')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      const kind = job.report && job.report.kind;
      // 取消的任务 ok 仍为 true（已完成部分算成功），终局文案必须先看 cancelled，
      // 否则取消后还会提示"导出完成"
      const cancelled = !!(job.report && job.report.cancelled);
      if (job.ok) {
        if (cancelled) {
          toast(kind === 'convert'
            ? '格式补生成已取消（已完成部分保留）'
            : '导出已取消（已完成部分保留）');
        } else {
          toast(kind === 'convert' ? '格式补生成完成' : '导出完成');
        }
      } else {
        toast(job.error || '导出失败', true);
      }
      return true;
    }
    return false;
  }, {
    interval: 600,
    maxFailures: 5,
    pauseHidden: true,
    isJobPoll: true,
    onFail: (e) => {
      // 服务端重启/挂掉：连续失败就停下来给出错误态，进度条不再永久冻结
      state.pollTimer = null;
      state.running = false;
      state.currentRunMode = null;
      if (!gone()) {
        updateCount();
        el('e-cancel').classList.add('hidden');
        el('e-log').insertAdjacentHTML('beforeend',
          `<div class="log-line err">与后端失去联系（${esc(e.message)}），已停止轮询，请刷新重试</div>`);
      }
    },
  });
}

// 注入结果面板重试/补生成回调，避免 result.js 反向依赖 runner.js
actions.run = run;
actions.runConvert = runConvert;
