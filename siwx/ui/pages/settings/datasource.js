/* 数据源管理：账号列表 / 手动目录验证 / 重新提取与在飞任务自动回显。 */
import {
  state, el, alive, getStatus, esc, fetchJSON, toast,
  startJob, renderLog, serverSystem, pollUntil,
} from './state.js';
import { parseSectionFromHash, setSection } from './tabs.js';

export const DS_JOB_MODES = ['keys', 'decrypt', 'auto'];

/* 审计 E1：darwin 上提取失败 / 0 命中时在结果区追加「60 秒窗口」点破。
 * 已拍板不做倒计时条（YAGNI）。job.error 是自由文本、无法表达 0 命中，
 * 失败分支 darwin 一律附加；0 命中走 report.accounts 的 verified==0 精确分支。 */
function appendMacWindowHint(resBox) {
  serverSystem().then(sys => {
    if (sys !== 'darwin' || !resBox || !resBox.isConnected) return;
    resBox.insertAdjacentHTML('beforeend',
      '<div class="dim">窗口可能已过：点击「提取并解密」后 60 秒内重新登录微信，重来一次即可</div>');
  });
}

function dsBadge(cached, total) {
  if (!total) return '<span class="badge badge-none">无数据</span>';
  if (cached >= total) return `<span class="badge badge-full">${SX.icon('ok', 11)} 缓存 ${cached}/${total}</span>`;
  if (cached > 0) return `<span class="badge badge-part">缓存 ${cached}/${total}</span>`;
  return '<span class="badge badge-none">未提取</span>';
}

export async function loadDatasources(force = false) {
  const ep = state.epoch;
  const box = el('s-ds-accounts');
  if (!box) return;
  try {
    const s = await getStatus(force);
    if (!alive(ep) || !box.isConnected) return;
    const accs = s.accounts || [];
    if (!accs.length) {
      box.innerHTML = '<div class="empty">未发现数据目录 —— 可用下方「手动添加数据目录」指定</div>';
      return;
    }
    box.innerHTML = accs.map((a, i) => {
      const initials = esc((a.wxid || '').replace(/^wxid_/, '').slice(0, 2).toUpperCase());
      // 真实头像优先（head_image.db 本人头像，端点内含带后缀目录名回退），
      // 加载失败由容器 capture error 监听移除 img 露出底下的首字母占位。
      const ava = `/api/chat/avatar?account=${encodeURIComponent(a.wxid)}&username=${encodeURIComponent(a.wxid)}`;
      return `
      <div class="acc" data-i="${i}">
        <div class="avatar">
          <img class="acc-ava-img" src="${ava}" alt="" loading="lazy">
          <span>${initials}</span>
        </div>
        <div class="acc-main"><b>${esc(a.wxid)}</b><span>${a.db_count || '?'} 个数据库</span></div>
        ${dsBadge(a.keys_cached, a.total_salts)}
        <button class="btn btn-sm" data-ds-run="${i}"${state.dsRunning ? ' disabled' : ''}>重新提取</button>
      </div>`;
    }).join('');
    box.querySelectorAll('[data-ds-run]').forEach(btn => {
      btn.addEventListener('click', () => runExtract(accs[Number(btn.dataset.dsRun)], btn));
    });
  } catch (e) {
    if (!alive(ep) || !box.isConnected) return;
    box.innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`;
  }
}

/** 渲染提取/解密任务结果与提示；返回是否保留日志区 */
export function renderDsOutcome(job, resBox, acc) {
  let keepLog = false;
  if (!resBox) return keepLog;
  if (job.error) {
    keepLog = true;
    resBox.innerHTML = `<span class="badge badge-none">提取失败：${esc(job.error)}</span>`;
    toast('提取失败：' + job.error, { kind: 'err', key: 'ds-job' });
    appendMacWindowHint(resBox);       // 审计 E1：darwin 失败点破窗口
    return keepLog;
  }
  const accs = (job.report && job.report.accounts) || [];
  const mine = (acc && accs.find(a => a.db_dir === acc.db_dir)) || accs[0];
  if (mine) {
    const full = mine.verified >= mine.total_salts;
    const dec = mine.decrypt;
    resBox.innerHTML =
      `<span class="badge ${full ? 'badge-full' : 'badge-part'}">密钥 ${mine.verified}/${mine.total_salts}</span>` +
      (dec ? ` <span class="badge badge-full">解密 ${dec.ok} 库（缓存 ${dec.cached || 0}）</span>` : '');
    // 审计 B2：部分命中要点破——未解密的库对应会话会静默缺失，
    // 只给徽章用户不会知道原因，必须在旁边说清现象与下一步
    if (!full && (mine.warnings || []).length) {
      keepLog = true;
      resBox.innerHTML +=
        `<div class="ds-partial-warn">${SX.icon('warn', 13)} ${mine.verified}/${mine.total_salts} 命中，` +
        `其余库未解密，会话会缺失；在微信中打开对应聊天后点「重新提取」。</div>`;
      toast(`密钥部分命中 ${mine.verified}/${mine.total_salts}，部分会话会缺失`, { kind: 'warn', key: 'ds-job' });
    }
    // 审计 E1：darwin 0 命中（report 可精确判断）大概率是错过 60 秒窗口
    if (mine.verified === 0 && (mine.total_salts || 0) > 0) {
      keepLog = true;
      appendMacWindowHint(resBox);
    }
  } else {
    resBox.innerHTML = '<span class="badge badge-full">完成</span>';
  }
  toast('提取并解密完成', { kind: 'ok', key: 'ds-job' });
  return keepLog;
}

function updateDsProgress(job) {
  const bar = el('s-ds-bar');
  const wrap = bar && bar.parentElement;
  if (!wrap) return;
  const pct = job && job.progress && Number(job.progress.pct) > 0
    ? Math.min(100, Number(job.progress.pct)) : 0;
  if (pct > 0) {
    wrap.classList.remove('indet');
    bar.style.width = pct + '%';
  } else {
    wrap.classList.add('indet');
    bar.style.width = '';
  }
}

function finishDsUi(ep, keepLog) {
  if (!alive(ep)) return;
  state.dsRunning = false;
  state.dsStop = null;
  const runBox = el('s-ds-run'), progBox = el('s-ds-prog'), logBox = el('s-ds-log'), resBox = el('s-ds-result');
  if (progBox) progBox.hidden = true;
  if (logBox) logBox.hidden = !keepLog;
  if (runBox) runBox.hidden = !(resBox && resBox.innerHTML.trim()) && !keepLog;
  loadDatasources(true);
}

/** 进入设置页时若后台已在跑 keys/decrypt/auto 任务，自动回显 #s-ds-run 进度与日志 */
export async function resumeRunningExtract(ep) {
  if (state.dsRunning) return;
  let job;
  try {
    const r = await fetch('/api/job');
    if (!r.ok) return;
    job = await r.json();
  } catch (e) { return; }
  if (!alive(ep) || !job || !job.running) return;
  if (!DS_JOB_MODES.includes(job.mode)) return;
  const runBox = el('s-ds-run'), progBox = el('s-ds-prog'), logBox = el('s-ds-log'), resBox = el('s-ds-result');
  if (!runBox || !logBox || !resBox) return;
  state.dsRunning = true;
  runBox.hidden = false;
  if (progBox) progBox.hidden = false;
  logBox.hidden = false;
  resBox.replaceChildren();
  renderLog(logBox, job.logs || []);
  updateDsProgress(job);
  // 未带显式分区深链时，自动切到「数据源与提取」让进度可见
  const parsed = parseSectionFromHash();
  if (!parsed.explicit) setSection('datasource', { flash: true });
  document.querySelectorAll('#s-ds-accounts [data-ds-run]').forEach(b => { b.disabled = true; });
  const runAcc = { db_dir: null };
  const poller = pollUntil(async () => {
    if (!alive(ep)) return true;
    const cur = await fetchJSON('/api/job');
    if (!alive(ep) || !el('s-ds-log')) return true;
    if (window.__sxSideJob) window.__sxSideJob.feed(cur);
    renderLog(el('s-ds-log'), cur.logs || []);
    updateDsProgress(cur);
    if (!cur.running) {
      const keepLog = renderDsOutcome(cur, el('s-ds-result'), runAcc);
      finishDsUi(ep, keepLog);
      return true;
    }
    return false;
  }, {
    interval: 800,
    maxFailures: 5,
    pauseHidden: true,
    isJobPoll: true,
    onFail: (e) => {
      if (!alive(ep)) return;
      const out = el('s-ds-result');
      if (out) out.innerHTML = `<span class="badge badge-none">连接中断：${esc(e && e.message ? e.message : '轮询失败')}</span>`;
      finishDsUi(ep, true);
    },
  });
  // destroy 约定调用 state.dsStop()，包装成与 startJob 相同的函数句柄
  state.dsStop = () => { poller.stop(); };
}

export async function runExtract(acc, btn) {
  if (state.dsRunning || !acc) {
    if (state.dsRunning) toast('已有提取任务在运行，请等它结束', true);
    return;
  }
  const ep = state.epoch;
  state.dsRunning = true;
  const runBox = el('s-ds-run'), progBox = el('s-ds-prog'), logBox = el('s-ds-log'), resBox = el('s-ds-result');
  if (!runBox || !logBox || !resBox) { state.dsRunning = false; return; }
  runBox.hidden = false;
  if (progBox) progBox.hidden = false;
  logBox.hidden = false;
  logBox.replaceChildren();
  resBox.replaceChildren();
  btn.disabled = true;
  const oldText = btn.textContent;
  btn.textContent = '提取中…';
  let keepLog = false;
  try {
    await new Promise(resolve => {
      state.dsStop = startJob({ mode: 'auto', db_dir: acc.db_dir },
        logs => { if (alive(ep) && el('s-ds-log')) renderLog(logBox, logs); },
        job => {
          if (!alive(ep)) { resolve(); return; }
          keepLog = renderDsOutcome(job, resBox, acc);
          resolve();
        });
    });
  } finally {
    if (!alive(ep)) return;                    // 切页/换代：清理由 destroy 完成
    state.dsRunning = false;
    state.dsStop = null;
    if (progBox) progBox.hidden = true;
    if (logBox) logBox.hidden = !keepLog;
    if (runBox) runBox.hidden = !resBox.innerHTML.trim() && !keepLog;
    btn.disabled = false;
    btn.textContent = oldText;
    loadDatasources(true);                     // 刷新缓存徽标
  }
}

export function bindDsManual() {
  el('s-ds-manual-toggle').addEventListener('click', () => {
    el('s-ds-manual-box').classList.toggle('hidden');
  });
  el('s-ds-refresh').addEventListener('click', () => loadDatasources(true));
  el('s-ds-manual-add').addEventListener('click', async () => {
    const ep = state.epoch;
    const input = el('s-ds-manual-path'), msg = el('s-ds-manual-msg'), add = el('s-ds-manual-add');
    const path = input.value.trim();
    if (!path) {
      msg.textContent = '请输入路径';
      msg.className = 'g-manual-msg err';
      return;
    }
    add.disabled = true;
    add.textContent = '验证中…';
    msg.textContent = '';
    try {
      const r = await fetch('/api/discover/validate', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ path }),
      });
      const d = await r.json();
      if (!alive(ep) || !msg.isConnected) return;
      if (d.ok) {
        const names = (d.accounts?.length ? d.accounts.map(a => a.wxid) : [d.wxid]).join('、');
        msg.textContent = `已保存 ${d.accounts?.length || 1} 个账号：${names}`;
        msg.className = 'g-manual-msg ok';
        input.value = '';
        loadDatasources(true);
      } else {
        msg.textContent = d.error;
        msg.className = 'g-manual-msg err';
      }
    } catch (e) {
      if (!alive(ep) || !msg.isConnected) return;
      msg.textContent = `验证失败: ${e.message}`;
      msg.className = 'g-manual-msg err';
    } finally {
      if (add.isConnected) {
        add.disabled = false;
        add.textContent = '验证并保存';
      }
    }
  });
}
