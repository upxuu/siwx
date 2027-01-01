/* 设置页总览、自动刷新配置与版本更新检测。 */
import {
  state, el, alive, isWinPlatform, fetchJSONWithTimeout,
  esc, fetchJSON, toast, fmtTs, confirmDialog,
} from './state.js';

// 审计 D1：两套媒体缓存占用展示（只读，无独立清理入口）
export function fmtMb(b) { return ((b || 0) / 1048576).toFixed(1); }

export function mediaCacheRows(mc) {
  if (!mc) return '';
  const rows = [];
  if (mc.chat) {
    rows.push(`
      <div class="ov-row">
        <span>聊天图片缓存（内存）</span>
        <span class="dim">${fmtMb(mc.chat.bytes)} / ${fmtMb(mc.chat.max_bytes)} MB · ${mc.chat.entries} 张</span>
        <span class="pill pill-gray">进程内 · 关闭即释放</span>
      </div>`);
  }
  if (mc.sns_media) {
    rows.push(`
      <div class="ov-row">
        <span>朋友圈媒体缓存（磁盘）</span>
        <span class="dim">${fmtMb(mc.sns_media.bytes)} / ${fmtMb(mc.sns_media.max_bytes)} MB</span>
        <span class="pill pill-gray">超预算自动淘汰</span>
      </div>`);
  }
  return rows.join('');
}

export function fmtLastRun(ts) {
  // 展示格式与全站统一（YYYY-MM-DD HH:MM）；原 toLocaleString() 随浏览器
  // 语言变化，与其它页面的时间列不一致
  if (!ts) return '未运行';
  return fmtTs(ts) || '未运行';
}

export function applyAutoSync(cfg) {
  const status = el('s-auto-sync-status');
  const enabledEl = el('s-auto-sync-enabled');
  const intervalEl = el('s-auto-sync-interval');
  if (!status || !enabledEl || !intervalEl || !cfg) return false;
  enabledEl.checked = !!cfg.enabled;
  intervalEl.value = cfg.interval_minutes || 30;
  const ok = cfg.last_ok === null || cfg.last_ok === undefined ? '' : (cfg.last_ok ? ' · 上次成功' : ' · 上次失败');
  // 从未运行时 last_message 只是重复「未运行」，不再拼接
  const lm = cfg.last_run && cfg.last_message ? ` · ${cfg.last_message}` : '';
  status.textContent = `状态：${cfg.enabled ? '已开启' : '未开启'} · 间隔 ${cfg.interval_minutes || 30} 分钟 · 上次：${fmtLastRun(cfg.last_run)}${ok}${lm}`;
  return true;
}

export async function loadOverview() {
  const ep = state.epoch;
  const box = el('s-overview');
  if (!box) return;
  try {
    // 审计 E2：DPAPI/明文 JSON 标签按服务端系统判定，不再看浏览器 UA
    const isWin = await isWinPlatform();
    if (!alive(ep) || !box.isConnected) return;
    const o = await fetchJSON('/api/settings/overview');
    if (!alive(ep) || !box.isConnected) return;
    // 复用 overview 返回的 auto_sync，避免初始化时再单独请求 /api/settings/auto-sync
    if (o && o.auto_sync && applyAutoSync(o.auto_sync)) state.autoSyncFromOverview = true;
    const rows = o.outputs.length ? o.outputs.map(x => `
      <div class="ov-row">
        <span>${esc(x.wxid)}</span>
        <span class="dim">${x.size_mb} MB · ${x.manifest ? `${SX.icon('ok', 11)} 解密缓存` : '无缓存清单'}</span>
        <span class="pill pill-gray">明文产物</span>
      </div>`).join('')
      : '<div class="empty">还没有解密输出</div>';
    box.innerHTML = `
      <div class="ov-row">
        <span>密钥库（${isWin ? 'DPAPI 加密' : '明文 JSON 文件'}）</span>
        <span class="dim">${esc(o.keystore.path)}</span>
        <span class="pill pill-green">${o.keystore.count} 条密钥</span>
      </div>
      ${mediaCacheRows(o.media_cache)}
      ${rows}`;
  } catch (e) {
    if (!alive(ep) || !box.isConnected) return;
    box.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
}

export async function loadAutoSync() {
  const ep = state.epoch;
  const status = el('s-auto-sync-status');
  if (!status) return;
  try {
    const cfg = await fetchJSON('/api/settings/auto-sync');
    // 切页后视图已卸载，在飞回调直接放弃（否则对 null 赋值报错）
    if (!alive(ep) || !status.isConnected || !el('s-auto-sync-enabled')) return;
    applyAutoSync(cfg);
  } catch (e) {
    if (!alive(ep) || !status.isConnected) return;
    status.textContent = e.message;
  }
}

export async function saveAutoSync() {
  const ep = state.epoch;
  const enabled = el('s-auto-sync-enabled').checked;
  const raw = Number(el('s-auto-sync-interval').value || 30);
  const interval = Math.max(1, Math.min(raw, 1440));
  if (raw !== interval) toast(`间隔超出范围，已按 ${interval} 分钟保存`);
  const cfg = await fetchJSON('/api/settings/auto-sync', {
    method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ enabled, interval_minutes: interval }),
  });
  if (!alive(ep) || !el('s-auto-sync-interval')) return;   // 切页后视图已卸载
  el('s-auto-sync-interval').value = cfg.interval_minutes || interval;
  await loadAutoSync();
  if (!alive(ep)) return;
}

export async function loadVersion() {
  const ep = state.epoch;
  const box = el('s-version');
  const meta = el('s-version-meta');
  if (!box) return;
  let cur;
  try {
    cur = await fetchJSON('/api/update/current');
    if (!alive(ep) || !box.isConnected) return;
  } catch (e) {
    if (!alive(ep) || !box.isConnected) return;
    box.innerHTML = `<div class="empty">${esc(e.message)}</div>` +
      '<button class="btn btn-sm" id="s-update-retry" type="button">重试</button>';
    if (meta) meta.textContent = '版本信息加载失败';
    el('s-update-retry')?.addEventListener('click', () => { if (alive(ep)) loadVersion(); });
    return;
  }

  const baseLines = [
    `<div class="ov-row"><span>当前版本</span><span class="pill pill-green">v${esc(cur.version)}</span></div>`,
    `<div class="ov-row"><span>运行模式</span><span class="dim">${cur.frozen ? '打包产物' : '源码运行'}</span></div>`,
    `<div class="ov-row"><span>平台</span><span class="dim">${esc(cur.platform)}</span></div>`,
  ];
  box.innerHTML = baseLines.join('') + `<div class="ov-row"><span>状态</span><span class="dim">检查更新中…</span></div>`;
  if (meta) meta.textContent = '';

  try {
    // 远端检测最多等 8 秒：超时/离线不把版本卡片永久卡在「检查更新中…」
    const chk = await fetchJSONWithTimeout(`/api/update/check?_=${Date.now()}`, {}, 8000);
    if (!alive(ep) || !box.isConnected) return;
    const lines = [...baseLines];

    if (chk.has_update && chk.remote) {
      const rv = chk.remote.version;
      const notes = esc((chk.remote.notes || "").slice(0, 200));
      lines.push(`<div class="ov-row"><span>最新版本</span><span class="pill pill-amber">v${esc(rv)} ↗</span></div>`);
      lines.push(`<div class="ov-row"><span>更新内容</span><span class="dim">${notes}</span></div>`);
      if (chk.update_available) {
        lines.push(`<div class="ov-row"><button class="btn btn-primary" id="s-do-update">更新到 v${esc(rv)}</button></div>`);
      } else {
        lines.push(`<div class="ov-row"><span class="dim">源码运行模式，请手动 git pull 更新</span></div>`);
      }
    } else {
      lines.push(`<div class="ov-row"><span>状态</span><span class="pill pill-green">已是最新</span></div>`);
    }
    box.innerHTML = lines.join('');

    const btn = el('s-do-update');
    if (btn) {
      btn.addEventListener('click', async () => {
        if (!(await confirmDialog('确定更新？应用将自动重启。')) || !alive(ep)) return;
        btn.disabled = true;
        btn.textContent = '更新中…';
        try {
          const r = await fetchJSON('/api/update/do', {
            method: 'POST', headers: { 'content-type': 'application/json' },
            body: JSON.stringify(chk.remote || {}),
          });
          if (!alive(ep) || !btn.isConnected) return;
          if (r.ok) {
            toast(r.message || '更新已启动，应用将重启');
          } else {
            toast('更新失败：' + (r.message || '未知错误'), true);
            btn.disabled = false;
            btn.textContent = `更新到 v${esc(chk.remote?.version || '')}`;
          }
        } catch (e) {
          if (!alive(ep) || !btn.isConnected) return;
          toast('更新失败：' + e.message, true);
          btn.disabled = false;
          btn.textContent = `更新到 v${chk.remote?.version || ''}`;
        }
      });
    }
  } catch (e) {
    if (!alive(ep) || !box.isConnected) return;
    const errMsg = (e && e.name === 'TimeoutError') ? e.message : ((e && e.message) || String(e));
    box.innerHTML = baseLines.join('') +
      `<div class="ov-row"><span>更新检测</span><span class="dim">检测失败（${esc(errMsg)}）</span>` +
      '<button class="btn btn-sm" id="s-update-retry" type="button">重试</button></div>';
    if (meta) meta.textContent = '更新检测失败';
    el('s-update-retry')?.addEventListener('click', () => { if (alive(ep)) loadVersion(); });
  }
}
