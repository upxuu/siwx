/* 朋友圈导出任务：增量日志拉取、启动/取消/轮询与刷新恢复。 */
import {
  state, store, alive, toast, pollUntil, confirmDialog, lastJobLogMsg,
} from './state.js';

export async function fetchJobFull() {
  let r = await fetch('/api/job?since=0');
  if (!r.ok) r = await fetch('/api/job');
  if (!r.ok) throw new Error(`服务返回 HTTP ${r.status}`);
  return r.json();
}

/** 拉取 /api/job 增量日志：jid 变更或 next_since < since 时重置游标为 0 重拉全量；
 *  返回对象 logs 始终是完整日志数组（供 lastJobLogMsg 等使用）。 */
export async function fetchJobDelta() {
  const since = Number(state.jobCursor.since) || 0;
  let forcedFull = false;
  let r = await fetch(`/api/job?since=${since}`);
  if (!r.ok) {
    forcedFull = true;
    r = await fetch('/api/job');
    if (!r.ok) throw new Error(`服务返回 HTTP ${r.status}`);
  }
  let job = await r.json().catch(() => ({}));
  if (forcedFull || typeof job.next_since !== 'number') {
    state.jobCursor = {
      jid: job.jid || '',
      since: forcedFull && typeof job.next_since === 'number' ? job.next_since : 0,
    };
    state.exportLogs = Array.isArray(job.logs) ? job.logs.slice() : [];
    return { ...job, logs: state.exportLogs };
  }
  const jid = job.jid || '';
  const reset = (state.jobCursor.jid && jid && jid !== state.jobCursor.jid) || job.next_since < since;
  if (reset) {
    let full;
    try { full = await fetchJobFull(); }
    catch (e) {
      state.jobCursor = { jid: jid || state.jobCursor.jid, since: 0 };
      state.exportLogs = [];
      return { ...job, logs: [] };
    }
    state.exportLogs = Array.isArray(full.logs) ? full.logs.slice() : [];
    state.jobCursor = {
      jid: full.jid || jid,
      since: typeof full.next_since === 'number' ? full.next_since : 0,
    };
    return { ...full, logs: state.exportLogs };
  }
  const delta = Array.isArray(job.logs) ? job.logs : [];
  state.exportLogs = since === 0 ? delta.slice() : state.exportLogs.concat(delta);
  if (state.exportLogs.length > 2000) state.exportLogs = state.exportLogs.slice(-2000);
  state.jobCursor = { jid: jid || state.jobCursor.jid, since: job.next_since };
  return { ...job, logs: state.exportLogs };
}

/* 混入 SnsPage.methods 的导出相关方法（保持 this 调用语义一致） */
export const exportMethods = {
  async doExport() {
    const myInit = state.initSeq;
    if (store.exportMedia && !(await confirmDialog('下载媒体会逐张访问 CDN，可能耗时较久，确定继续？'))) return;
    if (myInit !== state.initSeq) return;
    // 手输并发不受 min/max 属性拦截，这里统一钳制
    store.exportConc = Math.min(16, Math.max(1, Number(store.exportConc) || 5));
    store.exportState = 'running';
    store.exportProgress = '';
    store.exportError = '';
    store.exportResult = null;
    store.exportCancelling = false;
    state.jobCursor = { jid: '', since: 0 };
    state.exportLogs = [];
    try {
      const body = {
        account: store.account, format: store.exportFmt, media: store.exportMedia,
        concurrency: Number(store.exportConc) || 5,
        keyword: store.keyword || undefined,
        username: store.username || undefined,
        start: store.start || undefined,
        end: store.end || undefined,
      };
      const r = await fetch('/api/sns/export', {
        method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body),
      });
      if (myInit !== state.initSeq) return;
      if (r.status === 409) throw new Error('已有任务在运行，请稍后再试');
      if (!r.ok) {
        const j = await r.json().catch(() => ({}));
        if (myInit !== state.initSeq) return;
        throw new Error(j.error || '启动失败');
      }
      this.pollExport();
    } catch (e) {
      if (myInit !== state.initSeq) return;
      store.exportState = 'error';
      store.exportError = e.message;
    }
  },

  /** 切页/刷新后回显：/api/job 若仍是本页的 sns_export 任务（运行中或刚结束），
   *  恢复进度/结果/下载入口；运行中接回轮询并可取消。 */
  async restoreExportJob() {
    const myInit = state.initSeq;
    let job;
    try { job = await fetchJobFull(); }
    catch (e) { return; }
    if (!alive(myInit)) return;
    if (!job || job.mode !== 'sns_export') return;
    state.jobCursor = {
      jid: job.jid || '',
      since: typeof job.next_since === 'number' ? job.next_since : 0,
    };
    state.exportLogs = Array.isArray(job.logs) ? job.logs.slice() : [];
    window.__sxSideJob?.feed(job);
    if (job.running) {
      store.exportState = 'running';
      store.exportCancelling = false;
      store.exportError = '';
      store.exportResult = null;
      store.exportProgress = lastJobLogMsg(job.logs) || '';
      this.pollExport();
      return;
    }
    if (!job.done) return;
    store.exportCancelling = false;
    const rep = job.report || {};
    if (job.ok && rep.kind === 'sns_export') {
      store.exportState = 'ok';
      store.exportResult = rep;
    } else {
      store.exportState = 'error';
      store.exportError = job.error
        || (rep.kind && rep.kind !== 'sns_export' ? '导出被其他任务打断，请重试' : '')
        || lastJobLogMsg(job.logs) || '导出失败';
    }
  },

  /** 运行态取消：协作式取消，任务走到最近检查点后停止 */
  async cancelExport() {
    if (store.exportCancelling || store.exportState !== 'running') return;
    const myInit = state.initSeq;
    store.exportCancelling = true;
    try {
      const r = await fetch('/api/job/cancel', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ mode: 'sns_export' }),
      });
      if (myInit !== state.initSeq) return;
      const j = await r.json().catch(() => ({}));
      if (myInit !== state.initSeq) return;
      if (!r.ok) {
        store.exportCancelling = false;
        toast(j.error || '取消失败', true);
      } else {
        toast('已请求取消，等待当前步骤收尾');
      }
    } catch (e) {
      if (myInit !== state.initSeq) return;
      store.exportCancelling = false;
      toast('取消失败：' + (e.message || e), true);
    }
  },

  pollExport() {
    if (state.pollTimer) { state.pollTimer.stop(); state.pollTimer = null; }
    const myInit = state.initSeq;
    state.pollTimer = pollUntil(async () => {
      if (!state.app || !alive(myInit)) return true;
      const job = await fetchJobDelta();
      if (!state.app || !alive(myInit)) return true;
      window.__sxSideJob?.feed(job);
      const last = lastJobLogMsg(job.logs);
      if (job.running) { store.exportProgress = last || ''; return false; }
      state.pollTimer = null;
      store.exportCancelling = false;
      const rep = job.report || {};
      if (job.ok && rep.kind === 'sns_export') {
        store.exportState = 'ok';
        store.exportResult = rep;
      } else {
        store.exportState = 'error';
        // 任务槽是全局单槽：report 不是本导出时说明被其他任务占了位，别拿别人的报错
        store.exportError = job.error
          || (rep.kind && rep.kind !== 'sns_export' ? '导出被其他任务打断，请重试' : '')
          || last || '导出失败';
      }
      return true;
    }, {
      interval: 800,
      maxFailures: 5,
      pauseHidden: true,
      isJobPoll: true,
      onFail: () => {
        state.pollTimer = null;
        if (myInit !== state.initSeq) return;
        store.exportCancelling = false;
        store.exportState = 'error';
        store.exportError = '与后端失去联系，请刷新页面后重试';
      },
    });
  },

  openExportDir() {
    const dir = store.exportResult && store.exportResult.export_dir;
    if (dir) window.SX.openPath(dir);
  },
};
