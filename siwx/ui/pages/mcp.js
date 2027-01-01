/* MCP 配置页 —— 服务器信息 / 工具开关 / 调用日志 */
const { esc, fetchJSON, toast } = window.SX;

function el(id) { return document.getElementById(id); }

let pollTimer = null;      // SX.pollUntil 返回的 { stop } 句柄
let epoch = 0;             // 页面代际：每次 init 递增，destroy 先递增再清理
let lastLogSig = '';       // 日志内容签名：未变化时跳过 DOM 重绘
let lastLogMeta = '';

function alive(ep) { return ep === epoch; }

/** 单个工具开关行（内置与插件工具同形状） */
function toolRow(t) {
  return `
    <label class="m-tool">
      <input type="checkbox" data-t="${esc(t.name)}" ${t.enabled ? 'checked' : ''}>
      <div><b>${esc(t.name)}</b><span>${esc(t.description)}</span></div>
    </label>`;
}

async function load(ep) {
  let info;
  try {
    info = await fetchJSON('/api/mcp/info');
    if (!alive(ep)) return;
  } catch (e) {
    if (!alive(ep)) return;
    const tools = el('m-tools');
    if (tools) tools.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
    return;
  }
  const cmd = info.command;
  el('m-cmd').textContent = `"${cmd.command}" ${cmd.args.join(' ')}`;
  el('m-json').textContent = info.client_config;
  el('m-path').textContent = info.config_path;
  // 审计 A2：插件工具与内置工具分区展示——插件工具的权限等同插件本身
  // （任意 Python 执行），必须让用户看清来源区别
  const builtin = info.tools.filter(t => t.owner !== 'plugin');
  const plugin = info.tools.filter(t => t.owner === 'plugin');
  el('m-tools').innerHTML = info.tools.length
    ? (builtin.map(toolRow).join('') +
      (plugin.length ? `
    <div class="m-plugin-zone">
      <div class="m-plugin-head">以下工具由插件提供，权限等同插件本身（任意 Python 执行）</div>
      ${plugin.map(toolRow).join('')}
    </div>` : ''))
    : '<div class="empty">暂无注册工具</div>';

  el('m-save').addEventListener('click', () => save(ep));
  el('m-all').addEventListener('click', () => setAllTools(true));
  el('m-none').addEventListener('click', () => setAllTools(false));
  document.querySelectorAll('.copy-btn').forEach(b => {
    b.addEventListener('click', () => copy(ep, b.dataset.target, b));
  });

  // 启动 MCP 调用日志轮询（SX.pollUntil：防重入 + 后台暂停 + 失败熔断）
  startLogPoll(ep);
}

function setAllTools(on) {
  const tools = el('m-tools');
  if (!tools) return;
  tools.querySelectorAll('input[type=checkbox]').forEach(cb => {
    cb.checked = on;
  });
}

async function save(ep) {
  const tools = {};
  el('m-tools').querySelectorAll('input[type=checkbox]').forEach(cb => {
    tools[cb.dataset.t] = cb.checked;
  });
  const btn = el('m-save');
  btn.disabled = true;
  try {
    await fetchJSON('/api/mcp/config', {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ tools }),
    });
    if (!alive(ep)) return;
    const msg = el('m-save-msg');
    if (msg) {
      msg.textContent = '已保存';
      setTimeout(() => { if (msg.isConnected) msg.textContent = ''; }, 3000);
    }
    toast('MCP 工具配置已保存');
  } catch (e) {
    if (!alive(ep)) return;
    toast('保存失败：' + e.message, true);
  } finally {
    if (btn.isConnected) btn.disabled = false;
  }
}

async function copy(ep, target, btn) {
  const text = el(target)?.textContent ?? '';
  const ok = await window.SX.copyText(text);
  if (!alive(ep) || !btn.isConnected) return;
  if (ok) {
    btn.textContent = '已复制';
    setTimeout(() => { if (btn.isConnected) btn.textContent = '复制'; }, 1500);
  } else {
    toast('复制失败，请手动选择', true);
  }
}

// ── MCP 调用日志 ───────────────────────────────────────────────

function renderLogs(d) {
  const box = el('m-log');
  if (!box) return;
  const lines = d.logs || [];
  const meta = el('m-log-meta');
  const metaText = `日志文件: ${d.path || ''} · 共 ${d.total || 0} 行（最近）`;
  if (meta && metaText !== lastLogMeta) {
    meta.textContent = metaText;
    lastLogMeta = metaText;
  }
  const sig = `${d.path || ''}\u0000${d.total || 0}\u0000${lines.join('\n')}`;
  if (sig === lastLogSig) return;              // 内容无变化：不重建日志 DOM
  lastLogSig = sig;
  // 复用 SX.renderLogLines：把纯文本行映射为条目（含 [ERROR] 的标为错误级）
  const entries = lines.map(ln => {
    const s = String(ln);
    return s.includes('[ERROR]') ? [0, 'ERROR', 'mcp', s] : [0, s];
  });
  const html = SX.renderLogLines(entries) || '<div class="log-line dim">暂无日志…</div>';
  // 用户上翻阅读时不再强制拽回底部（距底 >40px 视为正在阅读）
  const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  box.innerHTML = html;
  if (stick) box.scrollTop = box.scrollHeight;
}

function stopLogPoll() {
  if (pollTimer) {
    pollTimer.stop();
    pollTimer = null;
  }
}

function startLogPoll(ep) {
  stopLogPoll();
  pollTimer = SX.pollUntil(async () => {
    let d;
    try {
      d = await fetchJSON('/api/mcp/logs?limit=200');
    } catch (e) {
      if (!alive(ep)) return true;
      const box = el('m-log');
      if (box) box.innerHTML = `<div class="log-line">获取日志失败: ${esc(e.message)}</div>`;
      lastLogSig = '';
      throw e;                               // 交给 pollUntil 统计连续失败并熔断
    }
    if (!alive(ep)) return true;
    renderLogs(d);
    return false;
  }, {
    interval: 2000,
    maxFailures: 5,
    pauseHidden: true,
    immediate: true,
    onFail: (e) => {
      if (!alive(ep)) return;
      lastLogMeta = '';                      // 下次成功轮询时恢复元信息文案
      const meta = el('m-log-meta');
      if (meta) meta.textContent = `日志刷新已停止：${e?.message || '连接失败'}（切页重进可重试）`;
    },
  });
}

export async function init(ctx) {
  epoch++;
  const ep = epoch;
  stopLogPoll();
  lastLogSig = '';
  lastLogMeta = '';
  await load(ep);
}

export function destroy() {
  epoch++;                                   // 先作废旧代际，再清理轮询
  stopLogPoll();
  lastLogSig = '';
  lastLogMeta = '';
}
