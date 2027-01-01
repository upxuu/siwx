/* 全量媒体备份卡片：账号下拉 → 启动 → 轮询状态 → 结果统计。 */
import {
  state, el, alive, getStatus, createDropdown, fetchJSON, toast, pollUntil,
} from './state.js';

export function renderBackupResult(st) {
  const statusEl = el('s-mb-status');
  if (!statusEl) return;
  if (st.report && st.report.cancelled) {
    statusEl.textContent = '备份已取消（已完成部分保留）';
  } else {
    statusEl.textContent = st.ok ? '备份完成' : `备份失败：${st.error || '未知错误'}`;
  }
  const cb = el('s-mb-cancel');
  if (!cb) return;
  cb.classList.add('hidden');
  cb.disabled = false;
  cb.textContent = '取消备份';
  const r = st.report;
  const resultEl = el('s-mb-result');
  const openRow = el('s-mb-open-row');
  if (!r || !resultEl) return;
  resultEl.innerHTML = `
    <div>图片：可预览 ${r.images?.ok_viewable ?? 0} · wxgf 留档 ${r.images?.ok_wxgf_preserved ?? 0} · 失败 ${r.images?.failed ?? 0}（共 ${r.images?.total ?? 0}）</div>
    <div>视频：成功 ${r.videos?.ok ?? 0} · 跳过 ${r.videos?.skipped ?? 0} · 失败 ${r.videos?.failed ?? 0}（共 ${r.videos?.total ?? 0}）</div>
    <div>文件：成功 ${r.files?.ok ?? 0} · 跳过 ${r.files?.skipped ?? 0} · 失败 ${r.files?.failed ?? 0}（共 ${r.files?.total ?? 0}）</div>`;
  if (openRow) openRow.classList.remove('hidden');
}

export function pollBackup(ep) {
  if (state.mbPoll) { state.mbPoll.stop(); state.mbPoll = null; }
  const logBox = el('s-mb-log');
  if (!logBox) return;
  logBox.classList.remove('hidden');
  state.mbPoll = pollUntil(async () => {
    if (!alive(ep)) return true;
    const st = await fetchJSON('/api/media/backup/status');
    if (!alive(ep) || !logBox.isConnected) return true;
    logBox.textContent = (st.logs || []).slice(-12).join('\n');
    logBox.scrollTop = logBox.scrollHeight;
    if (!st.running) {
      state.mbPoll = null;
      renderBackupResult(st);
      const sb = el('s-mb-start');
      if (sb) sb.disabled = false;
      return true;
    }
    return false;
  }, {
    interval: 1000,
    maxFailures: 5,
    pauseHidden: true,
    onFail: (e) => {
      state.mbPoll = null;
      if (!alive(ep)) return;
      const stEl = el('s-mb-status');
      if (stEl) stEl.textContent = `轮询中断：${e?.message || '连接失败'}`;
      const sb = el('s-mb-start');
      if (sb) sb.disabled = false;
    },
  });
}

export async function initBackupCard() {
  const ep = state.epoch;
  const mount = el('s-mb-account');
  const startBtn = el('s-mb-start');
  if (!mount || !startBtn) return;
  try {
    const s = await getStatus();
    if (!alive(ep) || !mount.isConnected) return;
    const accs = s.accounts || [];
    state.mbDrop = createDropdown({
      options: accs.map(a => ({ value: a.wxid, label: a.wxid })),
      value: accs.length ? accs[0].wxid : null,
      placeholder: '（无已解密账号）',
      label: '备份目标账号',
    });
    mount.appendChild(state.mbDrop.el);
    startBtn.disabled = !accs.length;
  } catch (e) {
    if (!alive(ep) || !mount.isConnected) return;
    state.mbDrop = createDropdown({
      options: [],
      value: null,
      placeholder: '账号列表加载失败',
      label: '备份目标账号',
    });
    mount.appendChild(state.mbDrop.el);
    startBtn.disabled = true;
  }
  startBtn.addEventListener('click', async () => {
    const btn = el('s-mb-start');
    const account = state.mbDrop ? state.mbDrop.value : null;
    if (!account || !btn) return;
    btn.disabled = true;
    el('s-mb-cancel').classList.remove('hidden');
    el('s-mb-result').replaceChildren();
    el('s-mb-open-row').classList.add('hidden');
    el('s-mb-log').textContent = '';
    try {
      await fetchJSON('/api/media/backup/start', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ account }),
      });
      if (!alive(ep) || !btn.isConnected) return;
      el('s-mb-status').textContent = '备份运行中…';
      pollBackup(ep);
    } catch (e) {
      if (!alive(ep) || !btn.isConnected) return;
      el('s-mb-status').textContent = '启动失败：' + e.message;
      btn.disabled = false;
      el('s-mb-cancel').classList.add('hidden');
    }
  });
  // 协作式取消：受理后等当前文件处理完（逐文件检查点），状态栏随轮询更新
  el('s-mb-cancel').addEventListener('click', async () => {
    const b = el('s-mb-cancel');
    b.disabled = true;
    try {
      await fetchJSON('/api/media/backup/cancel', { method: 'POST' });
      if (!alive(ep) || !b.isConnected) return;
      b.textContent = '正在取消…';
    } catch (e) {
      if (!alive(ep) || !b.isConnected) return;
      b.disabled = false;
      toast('取消失败：' + e.message, true);
    }
  });
  el('s-mb-open').addEventListener('click', async () => {
    try {
      await fetchJSON('/api/media/backup/open', { method: 'POST' });
    } catch (e) {
      if (!alive(ep)) return;
      toast('打开失败：' + e.message, true);
    }
  });
  // 页面刷新后恢复在跑任务的轮询
  try {
    const st = await fetchJSON('/api/media/backup/status');
    if (!alive(ep) || !startBtn.isConnected) return;
    if (st.running) {
      el('s-mb-status').textContent = '备份运行中…';
      startBtn.disabled = true;
      el('s-mb-cancel').classList.remove('hidden');
      pollBackup(ep);
    } else if (st.done) {
      renderBackupResult(st);
    }
  } catch (_) { /* 首次无状态 */ }
}
