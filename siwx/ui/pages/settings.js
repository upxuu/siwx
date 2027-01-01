/* 设置页 —— 版本与更新 / 数据源管理 / 缓存总览 / 清除 / 隐私与免责声明。
   本文件为入口模块（导出 init / destroy），具体职责拆分在 ./settings/*.js。 */
import {
  state, el, alive, createDropdown, confirmThen,
  fetchJSON, copyText, toast, serverSystem,
} from './settings/state.js';
import { bindSectionTabs, parseSectionFromHash, setSection, clearFlash } from './settings/tabs.js';
import { loadOverview, loadAutoSync, saveAutoSync, loadVersion } from './settings/overview.js';
import { loadPluginSettings } from './settings/plugins.js';
import { loadDatasources, resumeRunningExtract, bindDsManual } from './settings/datasource.js';
import { initBackupCard } from './settings/backup.js';

export async function init() {
  state.epoch++;
  const ep = state.epoch;
  state.statusPromise = null;
  state.dsRunning = false;
  state.autoSyncFromOverview = false;
  clearFlash();
  // 分区深链：#/settings/<section> → 首屏静默切到对应标签；后续 hashchange 显式跳转时闪一下（1200ms）
  bindSectionTabs();
  const parsed = parseSectionFromHash();
  setSection(parsed.sec || 'common', { flash: false });
  if (state.hashHandler) window.removeEventListener('hashchange', state.hashHandler);
  state.hashHandler = () => {
    if (!alive(ep)) return;
    if (!(location.hash || '').startsWith('#/settings')) return;
    const p = parseSectionFromHash();
    if (p.explicit && p.sec) setSection(p.sec, { flash: true });
    else setSection('common');
  };
  window.addEventListener('hashchange', state.hashHandler);
  // loadVersion() 内部先同步渲染本地信息再发起远端检测（最长 8s），
  // 放到后台不阻塞后续 autoSync 回落与按钮绑定
  loadVersion();
  await Promise.all([loadOverview(), loadPluginSettings()]);
  if (!alive(ep)) return;
  if (!state.autoSyncFromOverview) loadAutoSync();

  const saveBtn = el('s-auto-sync-save');
  saveBtn.addEventListener('click', async () => {
    saveBtn.disabled = true;
    try {
      await saveAutoSync();
      if (!alive(ep)) return;
      toast('自动刷新设置已保存');
    } catch (e) {
      if (!alive(ep)) return;
      toast('保存失败：' + e.message, true);
    } finally {
      if (saveBtn.isConnected) saveBtn.disabled = false;
    }
  });

  const clearOutput = el('s-clear-output');
  clearOutput.addEventListener('click', () =>
    confirmThen('确定删除全部解密输出？\n（密钥保留，重跑解密即可恢复）', async () => {
      if (!alive(ep)) return;
      clearOutput.disabled = true;
      try {
        await fetchJSON('/api/settings/clear', {
          method: 'POST', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ kind: 'output' }),
        });
        if (!alive(ep)) return;
        toast('已清除解密输出');
        loadOverview();
      } catch (e) {
        if (!alive(ep)) return;
        toast('清除失败：' + e.message, true);
      } finally {
        if (clearOutput.isConnected) clearOutput.disabled = false;
      }
    }, { danger: true, okText: '清除' }));

  const clearKeys = el('s-clear-keys');
  clearKeys.addEventListener('click', () =>
    confirmThen('确定清除密钥库？\n下次提取需要微信在线重新收割。', async () => {
      if (!alive(ep)) return;
      clearKeys.disabled = true;
      try {
        await fetchJSON('/api/settings/clear', {
          method: 'POST', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ kind: 'keys' }),
        });
        if (!alive(ep)) return;
        toast('已清除密钥库');
        loadOverview();
      } catch (e) {
        if (!alive(ep)) return;
        toast('清除失败：' + e.message, true);
      } finally {
        if (clearKeys.isConnected) clearKeys.disabled = false;
      }
    }, { danger: true, okText: '清除' }));

  el('s-rerun-wizard').addEventListener('click', () => {
    window.__sxOnboarding?.open('first');
  });

  el('s-view-disclaimer').addEventListener('click', () => {
    window.__sxDisclaimer?.open();
  });
  el('s-start-tour')?.addEventListener('click', () => {
    window.__sxTour?.start?.();
  });

  bindDsManual();
  const dsBox = el('s-ds-accounts');
  if (dsBox) {
    dsBox.addEventListener('error', (e) => {
      if (e.target && e.target.tagName === 'IMG') e.target.remove();
    }, true);
  }
  // 审计 E1：darwin 上把「60 秒窗口」提示常驻在「重新提取」入口上方
  //（windows 不显示）；loadDatasources 刷新不重建本条，此处只插一次
  serverSystem().then(sys => {
    if (!alive(ep)) return;
    const box = el('s-ds-accounts');
    if (sys !== 'darwin' || !box) return;
    if (box.previousElementSibling?.classList.contains('g-macos-hint')) return;
    box.insertAdjacentHTML('beforebegin', SX.macosKeyWindowHint());
  });
  loadDatasources();
  resumeRunningExtract(ep);          // 后台在跑 keys/decrypt/auto：自动回显进度与日志

  // ── 日志模式 ──────────────────────────────────────────
  state.logLevelDrop = createDropdown({
    options: [
      { value: 'rough', label: '粗略（默认）' },
      { value: 'detailed', label: '详细' },
    ],
    value: 'rough',
    label: '日志模式',
  });
  el('s-log-level').appendChild(state.logLevelDrop.el);
  state.logLevelDrop.onChange = async (v) => {
    try {
      await fetchJSON('/api/logs/settings', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ level: v }),
      });
      if (!alive(ep)) return;
      toast(`日志模式已切换为：${v === 'detailed' ? '详细' : '粗略'}`);
    } catch (e) {
      if (!alive(ep) || !state.logLevelDrop) return;
      toast('切换失败：' + e.message, true);
      state.logLevelDrop.value = v === 'detailed' ? 'rough' : 'detailed';   // 回滚下拉视觉
    }
  };

  async function loadLogSettings() {
    try {
      const s = await fetchJSON('/api/logs/settings');
      if (!alive(ep) || !state.logLevelDrop) return;
      state.logLevelDrop.value = s.level || 'rough';
    } catch (e) { /* ignore */ }
  }

  // ── 脱敏日志导出 ──────────────────────────────────────
  el('s-export-log').addEventListener('click', async () => {
    const btn = el('s-export-log');
    const desensitize = el('s-log-desensitize').checked;
    const url = `/api/logs/export?desensitize=${desensitize ? '1' : '0'}`;
    btn.disabled = true;
    try {
      const r = await fetch(url);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const blob = await r.blob();
      if (!alive(ep)) return;
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `siwx_log_${Date.now()}.txt`;
      a.click();
      URL.revokeObjectURL(a.href);
    } catch (e) {
      if (!alive(ep)) return;
      toast('导出失败：' + e.message, true);
    } finally {
      if (btn.isConnected) btn.disabled = false;
    }
  });

  // ── 复制环境信息（提 issue 用）────────────────────────
  el('s-copy-env').addEventListener('click', async () => {
    const status = el('s-copy-env-status');
    status.textContent = '';
    try {
      const d = await fetchJSON('/api/settings/env');
      if (!alive(ep) || !status.isConnected) return;
      const ok = await copyText(d.text || '');
      if (!alive(ep) || !status.isConnected) return;
      status.textContent = ok ? '已复制，可直接粘贴到 issue' : '复制失败，请手动选择';
      if (ok) toast('环境信息已复制');
    } catch (e) {
      if (!alive(ep) || !status.isConnected) return;
      status.textContent = '失败：' + e.message;
    }
  });

  // ── 全量媒体备份（media_backup）──────────────────────
  await initBackupCard();
  if (!alive(ep)) return;
  await loadLogSettings();
}

export function destroy() {
  state.epoch++;                       // 先作废旧代际，再清理轮询 / 下拉实例
  state.dsRunning = false;
  state.statusPromise = null;
  state.autoSyncFromOverview = false;
  clearFlash();
  if (state.hashHandler) { window.removeEventListener('hashchange', state.hashHandler); state.hashHandler = null; }
  if (state.dsStop) state.dsStop();                    // 切页后停止在飞的提取轮询
  state.dsStop = null;
  if (state.mbPoll) { state.mbPoll.stop(); state.mbPoll = null; }
  if (state.mbDrop) { state.mbDrop.destroy(); state.mbDrop = null; }
  for (const drop of state.plgChoiceDrop.values()) drop?.destroy?.();
  state.plgChoiceDrop.clear();                   // 释放已脱离 DOM 的下拉挂载引用
  if (state.logLevelDrop) { state.logLevelDrop.destroy(); state.logLevelDrop = null; }
}
