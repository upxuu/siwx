/* 加密备份页 —— 一级入口「新建备份 / 恢复备份」。
   新建：与导出页同一套会话列表（e-list/e-sess + 头像），模式/过滤/密码双输，
        微信在跑则两段式 allowKill 确认。
   恢复：选包 → 输密码 → analyze（只读 diff 报告）→ 确认 → apply（任务槽）。
        消息合入专用恢复分片，不碰微信数据目录。 */
/* widgets.js 是 ESM：静态 import 语法插不了模板串，改用动态 import 带缓存戳 */
const { createDatePicker } = await import(`/widgets.js?v=${SX.uiVersion}`);

import { sessionRowHtml as renderSharedRow, renderFoldedSessions } from './session-list.js';

const {
  esc, debounce, fetchJSON, fmtSize, toast, getAccount, pollUntil, matchSession,
  bindDialogLightDismiss,
} = window.SX;

function el(id) { return document.getElementById(id); }

function gone() { return !document.getElementById('b-entry'); }

let account = null;
let sessions = [];
let selected = new Set();
let startPick = null;
let endPick = null;
let pollTimer = null;
let pendingPayload = null;      // 等待 kill 确认的备份请求体
let rStage = null;              // 恢复：analyze 返回的 stage_id
let rPollTimer = null;
let rTargetPack = null;         // 恢复：分析的包路径
let rPendingApply = null;       // 等待 kill 确认的恢复请求体
let killCtx = null;             // kill 弹窗归属：'backup' | 'restore'（不靠 !!rPendingApply 推断）
let backupBusy = false;         // startBackup 防双击锁
let restoreBusy = false;        // startRestoreApply 防双击锁
let killConfirmBusy = false;    // b-kill-yes 防双击锁
let pageGen = 0;                // 页面代次：resetState 递增，过期异步回调不得改新页状态
const avaFailed = new Set();
let foldOpen = {};
let searchRenderDebounced = null;
const bLogState = { lines: [] };  // 已渲染的备份日志行（增量追加基准）
const rLogState = { lines: [] };  // 已渲染的恢复日志行

function resetState() {
  pageGen++;
  const mask = el('b-kill-mask');
  killCtx = null;
  if (mask && mask.open) { try { mask.close(''); } catch (e) { /* 忽略 */ } }
  if (searchRenderDebounced) { searchRenderDebounced.cancel(); searchRenderDebounced = null; }
  if (pollTimer) { pollTimer.stop(); pollTimer = null; }
  if (rPollTimer) { rPollTimer.stop(); rPollTimer = null; }
  if (startPick) { startPick.destroy(); startPick = null; }
  if (endPick) { endPick.destroy(); endPick = null; }
  account = null;
  sessions = [];
  selected.clear();
  pendingPayload = null;
  rStage = null;
  rTargetPack = null;
  rPendingApply = null;
  backupBusy = false;
  restoreBusy = false;
  killConfirmBusy = false;
  bLogState.lines = [];
  rLogState.lines = [];
  avaFailed.clear();
  foldOpen = {};
}

/* ── 任务状态拉取（后端返回完整日志快照，不读取 ?since）──────── */
async function fetchStatus(url) {
  const r = await fetch(url);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || `服务返回 HTTP ${r.status}，请重试或到日志页查看详情`);
  return { ...d, logs: Array.isArray(d.logs) ? d.logs : [] };
}

function rTarget() {
  const r = document.querySelector('input[name="r-target"]:checked');
  return r ? r.value : 'cache';
}

/* ── 公共 ─────────────────────────────────────────── */

function rResultText(res) {
  if (res.mode === 'install') return `全新安装 ${res.files} 个文件，刷新聊天查看页可见`;
  const parts = [`消息 +${res.inserted}（跳过重复 ${res.dup}）`];
  if (res.rewrote) parts.push(`重写微信分片 ${res.rewrote.length} 个`);
  if (res.created_tables && res.created_tables.length) parts.push(`重建会话表 ${res.created_tables.length} 张`);
  if (res.session_fixed) parts.push(`会话列表修复 ${res.session_fixed}`);
  if (res.sessions != null) parts.push(`会话行 ${res.sessions}`);
  if (res.contacts != null) parts.push(`联系人 +${res.contacts}`);
  return parts.join(' · ');
}

function action() {
  const r = document.querySelector('input[name="b-action"]:checked');
  return r ? r.value : 'create';
}

function applyAction() {
  const create = action() === 'create';
  el('b-create-panel').classList.toggle('hidden', !create);
  el('b-restore-panel').classList.toggle('hidden', create);
}

/* ── 新建备份 ─────────────────────────────────────── */

function mode() {
  const r = document.querySelector('input[name="b-mode"]:checked');
  return r ? r.value : 'selective';
}

function applyMode() {
  const full = mode() === 'full';
  el('b-list').classList.toggle('b-disabled', full);
  el('b-list').toggleAttribute('inert', full);
  el('b-filter-block').classList.toggle('hidden', full);
  el('b-hint').textContent = full ? '整账号全量备份'
    : `已选 ${selected.size} 个会话${selected.size ? '' : '（不选=全部）'}`;
}

function sessionRowHtml(s) {
  return renderSharedRow(s, { account, selected, avaFailed });
}

function renderSessions() {
  const kw = el('b-search').value;
  const kwActive = !!(kw || '').trim();
  const list = sessions.filter(s => matchSession(s, kw));
  el('b-sessions').innerHTML = renderFoldedSessions(list, {
    flat: kwActive,
    kwActive,
    foldOpen,
    renderRow: sessionRowHtml,
  });
}

async function loadSessions() {
  if (!account) {
    el('b-run').disabled = true;
    el('b-sessions').innerHTML =
      '<div class="e-empty">还没有解密产物<br>' +
      '<button class="btn btn-primary" id="b-go-guide" type="button">去添加账号</button></div>';
    el('b-go-guide').addEventListener('click', () => window.__sxOnboarding?.open('add'));
    return;
  }
  el('b-sessions').innerHTML = '<div class="e-loading">加载会话…</div>';
  try {
    const { sessions: ss } = await SX.fetchSessions(account);
    if (gone()) return;
    sessions = ss || [];
    renderSessions();
    applyMode();
  } catch (e) {
    if (gone()) return;
    el('b-sessions').innerHTML = `<div class="e-empty">${esc(e.message)}</div>`;
  }
}

function selectedTypes() {
  return [...el('b-types').querySelectorAll('input:checked')]
    .map(i => parseInt(i.value, 10)).filter(n => !Number.isNaN(n));
}

function buildPayload(allowKill) {
  const m = mode();
  const chats = m === 'selective' && selected.size ? [...selected] : null;
  const types = m === 'selective' ? selectedTypes() : null;
  return {
    account,
    mode: m,
    chats,
    types: types && types.length ? types : null,
    start: m === 'selective' ? (startPick.value || null) : null,
    end: m === 'selective' ? (endPick.value || null) : null,
    password: el('b-pw1').value,
    allowKill: !!allowKill,
  };
}

function showKillDialog(pids, opts = {}) {
  killCtx = opts.ctx || null;
  el('b-kill-title').textContent = opts.title || '需要先退出微信';
  el('b-kill-text').innerHTML = '检测到微信正在运行（进程 <span class="b-kill-pids" id="b-kill-pids"></span>）。'
    + (opts.reason || '备份要求快照一致，必须先让微信完全退出。');
  el('b-kill-pids').textContent = (pids || []).join(', ');
  const mask = el('b-kill-mask');
  if (mask && !mask.open) mask.showModal();
}

/** 作废所有待确认的请求体与弹窗归属（取消 / Esc / 遮罩 / 切换入口时调用）。
 *  确认路径（b-kill-yes）先清 killCtx 再让 startBackup / startRestoreApply 同步取走请求体，
 *  因此随后的 dialog close 事件不会误清刚取走的包。 */
function clearKillPending() {
  pendingPayload = null;
  rPendingApply = null;
  killCtx = null;
}

function hideKillDialog() {
  // 只收弹窗，不清 pendingPayload/rPendingApply：确认回调（b-kill-yes）随后
  // 还要靠它们带上原请求体与 allowKill:true 重发；由 startBackup /
  // startRestoreApply 取走后自行清理。清空由 clearKillPending 在取消 / 外部
  // 关闭（Esc、遮罩）时显式执行。
  const mask = el('b-kill-mask');
  if (mask && mask.open) mask.close('');
}

async function startBackup(allowKill) {
  if (backupBusy) return;
  const gen = pageGen;
  backupBusy = true;
  try {
    const payload = allowKill && pendingPayload
      ? { ...pendingPayload, allowKill: true }
      : buildPayload(allowKill);
    pendingPayload = null;   // 取走即清：成功/失败都不留旧请求体
    const r = await fetchJSON('/api/backup/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (gone() || gen !== pageGen) return;
    if (r.needKill) {
      pendingPayload = payload;
      showKillDialog(r.pids || [], { ctx: 'backup' });
      return;
    }
    if (!r.started) throw new Error(r.error || '启动失败');
    hideKillDialog();
    el('b-progress-card').classList.remove('hidden');
    el('b-log').replaceChildren();
    bLogState.lines = [];
    el('b-result').replaceChildren();
    startPolling();
  } catch (e) {
    if (!gone()) toast(`备份启动失败：${e.message}`, true);
  } finally {
    if (gen === pageGen) backupBusy = false;
  }
}

function onRun() {
  const p1 = el('b-pw1').value, p2 = el('b-pw2').value;
  if (p1.length < 8) { toast('备份密码至少 8 位', true); return; }
  if (p1 !== p2) { toast('两次输入的密码不一致', true); return; }
  startBackup(false);
}

/** 增量同步日志框：只把新增行包进 DocumentFragment 追加一次，
 *  仅当用户本就贴底（或首次渲染）时滚底一次——上翻查看旧日志时不被抢滚。 */
function appendLogLines(box, lines, state) {
  const prev = state.lines;
  let isPrefix = prev.length <= lines.length;
  if (isPrefix) {
    for (let i = 0; i < prev.length; i++) {
      if (prev[i] !== lines[i]) { isPrefix = false; break; }
    }
  }
  if (!isPrefix) {
    box.replaceChildren();
    state.lines = [];
  }
  if (state.lines.length >= lines.length) return;
  const first = state.lines.length === 0;
  const stick = first || (box.scrollHeight - box.scrollTop - box.clientHeight < 48);
  const frag = document.createDocumentFragment();
  for (let i = state.lines.length; i < lines.length; i++) {
    const div = document.createElement('div');
    div.className = 'log-line';
    div.textContent = lines[i];
    frag.appendChild(div);
  }
  box.appendChild(frag);
  state.lines = lines.slice();
  if (stick) box.scrollTop = box.scrollHeight;
}

function renderResult(res) {
  if (!res) return;
  const st = res.stats || {};
  const parts = [`${fmtSize(res.size)} · ${res.files} 个文件 · ${res.mode === 'full' ? '全量' : '自定义'}`];
  if (st.chats_count != null) parts.push(`${st.chats_count} 个会话 / ${st.messages || 0} 条消息`);
  const wal = (res.wal || []).length;
  el('b-result').innerHTML = `
    <div class="b-ok">${SX.icon('ok', 13)} 备份完成：${esc(res.path.split(/[\\/]/).pop())}</div>
    <div class="hint">${esc(parts.join(' · '))}${wal ? ` · ${SX.icon('warn', 12)} ${wal} 个 -wal 残留（最新消息可能未包含）` : ''}</div>`;
}

function applyBackupStatus(st, fromPoll = false) {
  el('b-bar').style.width = (st.progress || 0) + '%';
  el('b-pct').textContent = `${st.progress || 0}% ${st.msg || ''}`;
  appendLogLines(el('b-log'), st.logs || [], bLogState);
  if (st.done) {
    setCancelVisible('backup', false);
    if (st.ok) renderResult(st.result);
    else el('b-result').innerHTML = `<div class="b-fail">${SX.icon('err', 13)} ${esc(st.error || '备份失败')}</div>`;
    if (fromPoll) {
      el('b-pw1').value = '';
      el('b-pw2').value = '';
      loadPacks();
    }
  }
}

/* ── 运行态取消（能力探测 + 404 优雅降级）────────────────────
 * 后端若提供 /api/backup/cancel 或 /api/backup/restore/cancel（/api/restore/cancel），
 * 按钮点击发协作式取消；端点 404 时提示当前版本不支持并隐藏按钮。 */
function ensureCancelButtons() {
  const defs = [
    ['b-progress-card', 'b-cancel-task', '取消备份', 'backup'],
    ['r-apply-card', 'r-cancel-task', '取消恢复', 'restore'],
  ];
  for (const [cardId, id, text, kind] of defs) {
    if (document.getElementById(id)) continue;
    const head = el(cardId)?.querySelector('.card-head');
    if (!head) continue;
    const btn = document.createElement('button');
    btn.id = id;
    btn.type = 'button';
    btn.className = 'mini-btn hidden';
    btn.textContent = text;
    btn.addEventListener('click', () => cancelTask(kind));
    head.appendChild(btn);
  }
}

function setCancelVisible(kind, show) {
  const btn = el(kind === 'backup' ? 'b-cancel-task' : 'r-cancel-task');
  if (!btn) return;
  btn.classList.toggle('hidden', !show);
  if (show) {
    btn.disabled = false;
    btn.textContent = kind === 'backup' ? '取消备份' : '取消恢复';
  }
}

async function cancelTask(kind) {
  const btn = el(kind === 'backup' ? 'b-cancel-task' : 'r-cancel-task');
  if (!btn || btn.disabled) return;
  const label = kind === 'backup' ? '取消备份' : '取消恢复';
  const urls = kind === 'backup'
    ? ['/api/backup/cancel']
    : ['/api/backup/restore/cancel', '/api/restore/cancel'];
  btn.disabled = true;
  btn.textContent = '正在取消…';
  let ok = false;
  let msg = '';
  let supported = true;
  for (const url of urls) {
    let r;
    try {
      r = await fetch(url, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ mode: kind }),
      });
    } catch (e) {
      msg = '取消请求失败：' + (e.message || e);
      break;
    }
    if (r.status === 404) continue;          // 端点不存在：继续探测或判定不支持
    const j = await r.json().catch(() => ({}));
    if (r.ok) { ok = true; msg = j.message || ''; break; }
    msg = j.error || '取消请求失败';
    break;
  }
  if (!ok && !msg) {
    supported = false;
    toast(`当前后端不支持${kind === 'backup' ? '取消备份' : '取消恢复'}任务`, true);
  } else if (ok) {
    toast(msg || '已请求取消，等待当前步骤收尾');
  } else {
    toast(msg, true);
  }
  if (gone()) return;
  if (!supported) {
    btn.classList.add('hidden');
    return;
  }
  btn.disabled = false;
  btn.textContent = ok ? '正在取消…' : label;
  if (ok) btn.disabled = true;
}

function startPolling() {
  if (pollTimer) { pollTimer.stop(); pollTimer = null; }
  setCancelVisible('backup', true);
  pollTimer = pollUntil(async () => {
    if (gone()) return true;
    const st = await fetchStatus('/api/backup/status');
    if (gone()) return true;
    applyBackupStatus(st, true);
    if (st.done) {
      pollTimer = null;
      return true;
    }
    return false;
  }, {
    interval: 900,
    maxFailures: 5,
    pauseHidden: true,
    immediate: true,
    onFail: (e) => {
      pollTimer = null;
      setCancelVisible('backup', false);
      if (!gone()) el('b-result').innerHTML =
        `<div class="b-fail">${SX.icon('err', 13)} 与后端失去联系（${esc(e.message)}），已停止轮询，请刷新重试</div>`;
    },
  });
}

async function loadWechatHint() {
  try {
    const st = await fetchJSON('/api/backup/wechat');
    let line = st.running
      ? '提示：微信正在运行，开始备份时会请求确认终止微信进程。'
      : '微信未运行，可以直接开始备份。';
    const cands = (st.accounts || []).filter(a => a.wxid === account)
      .sort((a, b) => b.keys - a.keys || b.dbs - a.dbs);
    const cur = cands[0];
    if (cands.length > 1) {
      line += `（该账号有 ${cands.length} 个数据目录，已选密钥最全的）`;
    }
    if (cur && cur.dbs > 0) {
      if (cur.keys >= cur.dbs) {
        line += ` 密钥 ${cur.keys}/${cur.dbs}（已齐）`;
      } else {
        line += ` 该账号密钥 ${cur.keys}/${cur.dbs}` +
          (st.running ? '——开始备份时会自动提取（只对当前登录账号有效）。'
                      : '——需先启动微信并登录该账号，备份才能自动提取密钥。');
      }
    }
    el('b-wechat').textContent = line;
  } catch (e) { /* 提示失败不影响主流程 */ }
}

/* ── 恢复备份 ─────────────────────────────────────── */

async function loadPacks() {
  try {
    const { packs } = await fetchJSON('/api/backup/list');
    if (gone()) return;
    el('b-packs').innerHTML = (packs && packs.length)
      ? packs.map(p => `
        <div class="b-pack" data-path="${esc(p.path)}">
          <div class="b-pack-main">
            <span class="b-pack-name">${esc(p.name)}</span>
            <span class="hint">${fmtSize(p.size)} · ${fmtListTs(p.mtime)}</span>
          </div>
          <button class="mini-btn" data-peek="${esc(p.path)}">信息</button>
          <button class="btn btn-sm" data-analyze="${esc(p.path)}">分析</button>
        </div>`).join('')
      : '<div class="b-empty-list">暂无备份包——先在「新建备份」创建一个，或把别处导出的 .siwxpack 放进 exports/ 目录</div>';
  } catch (e) {
    if (gone()) return;
    el('b-packs').innerHTML = `<div class="b-empty-list">备份列表加载失败：${esc(e.message)}</div>`;
  }
}

async function onPeek(path, btn) {
  try {
    const { info } = await fetchJSON('/api/backup/peek', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    });
    const k = info.kdf || {};
    btn.textContent = `v${info.format} · ${k.alg || '?'}`;
    btn.disabled = true;
  } catch (e) {
    toast(`读取失败：${e.message}`, true);
  }
}

async function onAnalyze(path, btn) {
  const pw = el('r-pw').value;
  if (!pw) { toast('请先输入备份密码', true); return; }
  btn.disabled = true;
  btn.textContent = '分析中…';
  try {
    const rep = await fetchJSON('/api/backup/restore/analyze', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path, password: pw, target: rTarget() }),
    });
    rTargetPack = path;
    renderReport(rep, path);
  } catch (e) {
    toast(`分析失败：${e.message}`, true);
  } finally {
    btn.disabled = false;
    btn.textContent = '分析';
  }
}

function rSelectedChats() {
  if (rTarget() !== 'wechat') return null;          // 缓存库恢复不勾选（全量语义）
  const boxes = [...document.querySelectorAll('.r-chat-sel')];
  if (!boxes.length) return null;                   // 没有勾选 UI = 全部
  const picked = boxes.filter(b => b.checked).map(b => b.dataset.u);
  return picked.length ? picked : [];               // 全不勾 = 明确的空选择
}

function renderReport(rep, path) {
  rStage = rep.stage_id;
  const wechat = rep.target === 'wechat';
  el('r-report-card').classList.remove('hidden');
  el('r-apply-card').classList.add('hidden');
  const meta = `${Path_name(path)} · ${rep.pack_mode === 'full' ? '全量' : '自定义'}包 · ${rep.pack_created || ''}`
    + (wechat ? ' · 目标：微信源库' : '');
  el('r-report-meta').textContent = meta;

  if (rep.fresh) {
    el('r-report-summary').innerHTML = `
      <div class="b-ok">目标账号（${esc(rep.account.slice(0, 6))}***）在本机还没有${wechat ? '微信数据目录' : '缓存库'}</div>
      <div class="hint">${wechat
        ? '全新微信设备场景：确认后将把包内数据<b>直接写入微信</b>（含会话列表修复）——实验性，建议先用小号验证。'
        : '确认后将<b>全新安装</b>：包内 ' + rep.total_pack + ' 条消息与全部会话/联系人直接落地为可浏览的档案账号。'}</div>`;
    el('r-report-chats').replaceChildren();
    return;
  }

  el('r-report-summary').innerHTML = `
    <div class="b-report-line">
      包内消息 <b>${rep.total_pack}</b> 条 ·
      <span class="b-dup">已存在（跳过）${rep.total_dup}</span> ·
      <span class="b-new">将恢复 ${rep.total_insert}</span>
      ${wechat ? '' : `· 新会话行 ${rep.sessions_new} · 新联系人 ${rep.contacts_new}`}
    </div>
    ${rep.total_insert === 0
      ? '<div class="hint">包内消息已全部存在于目标库——无需恢复（重复执行是安全的，结果不变）。</div>'
      : (wechat
        ? '<div class="hint">确认后：消息直接合并进微信源库对应分片（要求微信已退出，恢复期间 SIWX 会替你终止它）；被改写文件先自动冷备、可回滚。已在下方勾选有差异的联系人，可自行调整。</div>'
        : '<div class="hint">确认后：消息合入专用恢复分片（重新解密不会覆盖），会话摘要与联系人按用户名合并；被改写文件先自动冷备。</div>')}`;

  const rows = rep.chats || [];
  const rowCls = wechat ? 'b-report-row has-sel' : 'b-report-row';
  const willRestore = rows.filter(c => c.to_insert > 0).length;
  el('r-report-chats').innerHTML = rows.length ? `
    <div class="b-report-head">
      <span>${wechat
        ? `联系人（勾选要恢复的）· 共 ${rows.length} 个 · 将恢复 <b id="r-sel-count">${willRestore}</b> 个联系人`
        : `会话（按将恢复条数排序，共 ${rows.length}/${rep.chats_count ?? rows.length}）`}</span>
      ${wechat ? '<span class="b-report-bulk">' +
        '<button class="mini-btn" type="button" data-r-bulk="all">全选</button>' +
        '<button class="mini-btn" type="button" data-r-bulk="none">全不选</button></span>' : ''}
    </div>
    <div class="b-report-scroll">
      <div class="${rowCls} b-report-row-head">
        ${wechat ? '<span class="b-report-sel"></span>' : ''}
        <span>${wechat ? '联系人' : '会话'}</span><span>包内</span><span>已有</span><span>将恢复</span>
      </div>
      ${rows.map(c => `
      <div class="${rowCls}">
        ${wechat ? `<span class="b-report-sel"><input type="checkbox" class="r-chat-sel" data-u="${esc(c.username)}" ${c.to_insert > 0 ? 'checked' : ''}></span>` : ''}
        <span class="b-report-name">${esc(c.display)}</span>
        <span>${c.pack_rows}</span>
        <span class="b-dup">${c.dup}</span>
        <span class="b-new">${c.to_insert}</span>
      </div>`).join('')}
    </div>` : '';
}

function updateRestoreSelCount() {
  let n = 0;
  const box = el('r-report-chats');
  if (box) box.querySelectorAll('.r-chat-sel').forEach(b => { if (b.checked) n += 1; });
  const out = el('r-sel-count');
  if (out) out.textContent = String(n);
}

function Path_name(p) {
  return String(p).split(/[\\/]/).pop();
}

async function startRestoreApply(allowKill = false) {
  if (restoreBusy) return;
  let body;
  if (allowKill && rPendingApply) {
    body = { ...rPendingApply, allowKill: true };
  } else {
    if (!rStage) return;
    const chats = rSelectedChats();
    if (chats && chats.length === 0) {
      toast('没有勾选任何联系人——请至少勾选一个，或点取消', true);
      return;
    }
    body = { stage_id: rStage, target: rTarget(), chats, allowKill: !!allowKill };
  }
  const gen = pageGen;
  restoreBusy = true;
  rPendingApply = null;   // 取走即清；needKill 时下面会重新放回
  try {
    const r = await fetchJSON('/api/backup/restore/apply', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (gone() || gen !== pageGen) return;
    if (r.needKill) {
      rPendingApply = body;
      showKillDialog(r.pids || [], {
        ctx: 'restore',
        title: '恢复到微信需要先退出微信',
        reason: '把消息合并进微信源库必须在其完全退出后进行。',
      });
      return;
    }
    if (!r.started) throw new Error(r.error || '启动失败');
    hideKillDialog();
    el('r-apply-card').classList.remove('hidden');
    el('r-log').replaceChildren();
    rLogState.lines = [];
    el('r-result').replaceChildren();
    startRestorePolling();
  } catch (e) {
    if (!gone()) toast(`恢复启动失败：${e.message}`, true);
  } finally {
    if (gen === pageGen) restoreBusy = false;
  }
}

function onCancelRestore() {
  rStage = null;
  rPendingApply = null;
  if (killCtx === 'restore') killCtx = null;
  el('r-report-card').classList.add('hidden');
}

function rTargetHint() {
  return rTarget() === 'wechat'
    ? '恢复到微信源库：消息直接合并进微信对应分片（要求微信完全退出，分析/恢复前 SIWX 会提示确认）；被改写文件自动冷备、可回滚。目前仅恢复文本与包内已有类型，表情/媒体文件不回填。'
    : '恢复只写 SIWX 的缓存库（output/）：消息合入专用恢复分片（重新解密不会覆盖），会话与联系人按用户名合并；全程不读写微信数据目录。';
}

function applyRestoreStatus(st, fromPoll = false) {
  el('r-bar').style.width = (st.progress || 0) + '%';
  el('r-pct').textContent = `${st.progress || 0}% ${st.msg || ''}`;
  appendLogLines(el('r-log'), st.logs || [], rLogState);
  if (st.done) {
    setCancelVisible('restore', false);
    rStage = null;
    el('r-report-card').classList.add('hidden');
    const res = st.result || {};
    if (st.ok) {
      el('r-result').innerHTML = `
        <div class="b-ok">${SX.icon('ok', 13)} 恢复完成${res.target === 'wechat' || res.rewrote ? '（微信源库）' : ''}</div>
        <div class="hint">${esc(rResultText(res))}</div>`;
      if (fromPoll) {
        el('r-pw').value = '';
        SX.invalidateSessions(res.account || account);
      }
    } else {
      el('r-result').innerHTML = `<div class="b-fail">${SX.icon('err', 13)} ${esc(st.error || '恢复失败')}</div>`;
    }
  }
}

function startRestorePolling() {
  if (rPollTimer) { rPollTimer.stop(); rPollTimer = null; }
  setCancelVisible('restore', true);
  rPollTimer = pollUntil(async () => {
    if (gone()) return true;
    const st = await fetchStatus('/api/backup/restore/status');
    if (gone()) return true;
    applyRestoreStatus(st, true);
    if (st.done) {
      rPollTimer = null;
      return true;
    }
    return false;
  }, {
    interval: 900,
    maxFailures: 5,
    pauseHidden: true,
    immediate: true,
    onFail: (e) => {
      rPollTimer = null;
      setCancelVisible('restore', false);
      if (!gone()) el('r-result').innerHTML =
        `<div class="b-fail">${SX.icon('err', 13)} 与后端失去联系（${esc(e.message)}），已停止轮询，请刷新重试</div>`;
    },
  });
}

/* ── init / destroy ───────────────────────────────── */

async function init() {
  resetState();
  account = getAccount();
  ensureCancelButtons();
  startPick = createDatePicker({ placeholder: '不限', label: '开始日期', todayText: '今天', clearText: '不限' });
  endPick = createDatePicker({ placeholder: '不限', label: '结束日期', todayText: '今天', clearText: '不限' });
  el('b-start').appendChild(startPick.el);
  el('b-end').appendChild(endPick.el);

  document.querySelectorAll('input[name="b-action"]').forEach(r =>
    r.addEventListener('change', () => {
      // 切换一级入口：残留的待确认请求体一律作废
      clearKillPending();
      hideKillDialog();
      applyAction();
    }));
  document.querySelectorAll('input[name="r-target"]').forEach(r =>
    r.addEventListener('change', () => {
      el('r-target-hint').textContent = rTargetHint();
      // 切换恢复目标：备份/恢复两边的待确认请求体都作废，旧报告同步失效
      clearKillPending();
      hideKillDialog();
      onCancelRestore();
    }));
  document.querySelectorAll('input[name="b-mode"]').forEach(r =>
    r.addEventListener('change', applyMode));
  el('b-sessions').addEventListener('change', (e) => {
    const u = e.target.dataset && e.target.dataset.u;
    if (!u) return;
    if (e.target.checked) selected.add(u); else selected.delete(u);
    e.target.closest('.e-sess').classList.toggle('sel', e.target.checked);
    applyMode();
  });
  el('b-sessions').addEventListener('click', (e) => {
    const grp = e.target.closest('[data-group]');
    if (!grp) return;
    const key = grp.dataset.group;
    foldOpen[key] = !foldOpen[key];
    renderSessions();
  });
  el('b-sessions').addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const grp = e.target.closest('[data-group]');
    if (!grp) return;
    e.preventDefault();
    const key = grp.dataset.group;
    foldOpen[key] = !foldOpen[key];
    renderSessions();
  });
  el('b-sessions').addEventListener('error', (ev) => {
    const img = ev.target;
    if (img && img.tagName === 'IMG' && img.dataset.ava !== undefined) {
      avaFailed.add(img.dataset.ava);
      img.remove();
    }
  }, true);
  searchRenderDebounced = debounce(renderSessions, 140);
  el('b-search').addEventListener('input', searchRenderDebounced);
  el('b-selall').addEventListener('change', (e) => {
    const kw = el('b-search').value;
    for (const s of sessions.filter(s => matchSession(s, kw))) {
      if (e.target.checked) selected.add(s.username);
      else selected.delete(s.username);
    }
    renderSessions();
    applyMode();
  });
  el('b-run').addEventListener('click', onRun);
  bindDialogLightDismiss(el('b-kill-mask'));
  el('b-kill-mask').addEventListener('close', () => {
    // Esc / 遮罩 / 关闭按钮等未经确认的关闭：作废所有待确认请求体。
    // 确认路径在 b-kill-yes 中已先置空 killCtx 并让 start* 同步取走请求体，
    // 因此这里只在 killCtx 仍非空（非确认关闭）时清理。
    if (killCtx !== null) clearKillPending();
  });
  el('b-kill-yes').addEventListener('click', () => {
    if (killConfirmBusy) return;
    const ctx = killCtx;
    if (ctx !== 'backup' && ctx !== 'restore') {
      clearKillPending();
      hideKillDialog();
      return;
    }
    const gen = pageGen;
    killConfirmBusy = true;
    killCtx = null;           // 先清归属：随后的 close 事件不误清取走的请求体
    hideKillDialog();
    Promise.resolve(ctx === 'restore' ? startRestoreApply(true) : startBackup(true))
      .finally(() => { if (gen === pageGen) killConfirmBusy = false; });
  });
  el('b-kill-no').addEventListener('click', () => {
    const ctx = killCtx || (action() === 'restore' ? 'restore' : 'backup');
    clearKillPending();
    hideKillDialog();
    toast(ctx === 'restore'
      ? '请手动退出微信后再点「确认恢复」'
      : '请手动退出微信后再点「开始备份」');
  });
  el('b-packs').addEventListener('click', (e) => {
    const ana = e.target.closest('button[data-analyze]');
    if (ana) { onAnalyze(ana.dataset.analyze, ana); return; }
    const btn = e.target.closest('button[data-peek]');
    if (btn) onPeek(btn.dataset.peek, btn);
  });
  el('r-cancel').addEventListener('click', onCancelRestore);
  el('r-apply').addEventListener('click', () => startRestoreApply(false));
  el('r-report-chats').addEventListener('change', (e) => {
    const t = e.target;
    if (t && t.classList && t.classList.contains('r-chat-sel')) updateRestoreSelCount();
  });
  el('r-report-chats').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-r-bulk]');
    if (!btn) return;
    const on = btn.dataset.rBulk === 'all';
    el('r-report-chats').querySelectorAll('.r-chat-sel').forEach(b => { b.checked = on; });
    updateRestoreSelCount();
  });

  applyAction();
  applyMode();
  // 首屏独立请求并行：状态恢复 / 会话列表 / 历史包 / 微信提示
  const dataP = Promise.allSettled([loadSessions(), loadPacks(), loadWechatHint()]);
  const [bSt, rSt] = await Promise.all([
    fetchJSON('/api/backup/status').catch(() => null),
    fetchJSON('/api/backup/restore/status').catch(() => null),
  ]);
  if (gone()) return;
  if (bSt && bSt.running) {
    el('b-progress-card').classList.remove('hidden');
    startPolling();
  } else if (bSt && bSt.done) {
    el('b-progress-card').classList.remove('hidden');
    applyBackupStatus(bSt, false);
  }
  if (rSt && (rSt.running || rSt.done)) {
    // 恢复任务在跑（或刚结束）：先切到「恢复备份」入口再回显，否则回显落在隐藏面板里
    const rr = document.querySelector('input[name="b-action"][value="restore"]');
    if (rr) rr.checked = true;
    applyAction();
    el('r-apply-card').classList.remove('hidden');
    if (rSt.running) startRestorePolling();
    else applyRestoreStatus(rSt, false);
  }
  await dataP;
}

function destroy() {
  resetState();
}

export { init, destroy };
