/* 导出页 —— 左侧多选会话列表 + 右侧配置/日志/结果，全部走全局设计 token。
   账号来自全局账号卡（SX.getAccount）；聊天页带入的预选若属于其他账号，
   会先经 SX.setAccount 切过去再加载。
   排除体系三层叠加：正则（按账号持久化）→ 分类排除开关（公众号 / 企微·客服 /
   系统·机器人 / 非好友，按账号持久化）→ 名单弹窗里的手动勾选覆盖（默认判定
   后的逐人改判，同样持久化），手动勾选优先级最高，且只在与默认判定不同时才落盘。
   本文件为入口模块（导出 init / destroy），具体职责拆分在 ./export/*.js。 */
import {
  state, el, resetState, visibleSessions, createDropdown, createDatePicker,
  debounce, toast, getAccount, setAccount, copyText,
} from './export/state.js';
import {
  onManualDate, loadFormats, loadTemplates, syncTplVisibility,
  restoreCfg, saveCfg, loadSessions, bindSessionListEvents, renderSessions, updateCount,
} from './export/sessions.js';
import { setupRosterModal, applyExcludeToggles } from './export/roster.js';
import { renderLogsIfChanged } from './export/result.js';
import { restoreJob, requestCancel, run } from './export/runner.js';

async function init() {
  resetState();
  state.account = getAccount();
  try { state.chatPreset = JSON.parse(sessionStorage.getItem('siwx-export-preset') || 'null'); }
  catch (e) { state.chatPreset = null; }
  // URL 深链预选：?chat=<username>（可配 ?account=<wxid>）——与聊天页右键
  // 「快捷导出该会话」及外部跳转无缝衔接；已有同会话预选时保留其 display。
  try {
    const qs = new URLSearchParams(location.search || '');
    const qChat = (qs.get('chat') || '').trim();
    const qAccount = (qs.get('account') || '').trim();
    if (qChat && (!state.chatPreset || state.chatPreset.chat !== qChat)) {
      state.chatPreset = {
        account: qAccount || (state.chatPreset && state.chatPreset.account) || state.account,
        chat: qChat,
        display: qChat,
      };
    }
  } catch (e) { /* 非标准 URL 环境忽略 */ }
  // 预选会话属于另一个微信号：全局账号是身份，切过去（不触发页面重载）。
  // 必须先切账号再初始化名单/开关，排除相关的按账号持久化才能落到正确账号。
  if (state.chatPreset && state.chatPreset.account && state.chatPreset.account !== state.account) {
    setAccount(state.chatPreset.account, { reload: false });
    state.account = state.chatPreset.account;
  }
  setupRosterModal();
  if (!state.account) {
    el('e-sessions').innerHTML =
      '<div class="e-empty">还没有解密产物<br>' +
      '<button class="btn btn-primary" id="e-go-guide" type="button">去添加账号</button></div>';
    el('e-go-guide').addEventListener('click', () => window.__sxOnboarding?.open('add'));
    return;
  }

  state.fmtDrop = createDropdown({
    options: [
      { value: 'json', label: 'JSON（结构化全量）' },
      { value: 'html', label: 'HTML（自包含网页）' },
      { value: 'txt', label: 'TXT（纯文本）' },
      { value: 'csv', label: 'CSV（表格）' },
      { value: 'xlsx', label: 'XLSX（Excel）' },
      { value: 'markdown', label: 'Markdown' },
      { value: 'toml', label: 'TOML' },
      { value: 'sqlite', label: 'SQLite 数据库' },
    ],
    value: ['json'],
    multi: true,
    label: '导出格式',
  });
  el('e-fmt').appendChild(state.fmtDrop.el);
  state.packDrop = createDropdown({
    options: [
      { value: 'folder', label: '仅文件夹（每会话一个子文件夹）' },
      { value: 'single', label: '单个 ZIP（全部会话打包一个）' },
      { value: 'each', label: '每会话一个 ZIP' },
    ],
    value: 'folder',
    label: '打包方式',
  });
  el('e-pack').appendChild(state.packDrop.el);
  state.tplDrop = createDropdown({
    options: [{ value: 'default', label: '默认 · 微信风格' }],
    value: 'default',
    label: 'HTML 模板',
  });
  el('e-tpl').appendChild(state.tplDrop.el);
  state.startPick = createDatePicker({ placeholder: '不限', label: '开始日期', todayText: '今天', clearText: '不限' });
  el('e-start').appendChild(state.startPick.el);
  state.endPick = createDatePicker({ placeholder: '不限', label: '结束日期', todayText: '今天', clearText: '不限' });
  el('e-end').appendChild(state.endPick.el);
  state.startPick.onChange = onManualDate;
  state.endPick.onChange = onManualDate;
  state.fmtDrop.onChange = () => { syncTplVisibility(); saveCfg(); };
  state.packDrop.onChange = saveCfg;
  state.tplDrop.onChange = () => { state.savedCfgTemplate = null; saveCfg(); };
  restoreCfg();
  syncTplVisibility();
  applyExcludeToggles();
  // 4 个内容勾选变化即持久化（与格式/打包/模板同口径写 cfgStoreKey）
  for (const id of ['e-msg', 'e-media', 'e-voice', 'e-ava']) {
    el(id).addEventListener('change', saveCfg);
  }

  loadFormats();
  loadTemplates();
  // 聊天页带过来的预选 + 多选范围：预选是一次性的，范围持续到清除为止
  if (state.chatPreset) {
    if (state.chatPreset.range) {
      state.chatRange = { ...state.chatPreset.range, account: state.chatPreset.account, chat: state.chatPreset.chat, display: state.chatPreset.display };
      sessionStorage.setItem('siwx-export-range', JSON.stringify(state.chatRange));
    } else {
      sessionStorage.removeItem('siwx-export-range');
      state.chatRange = null;
    }
    sessionStorage.removeItem('siwx-export-preset');
  } else {
    try { state.chatRange = JSON.parse(sessionStorage.getItem('siwx-export-range') || 'null'); }
    catch (e) { state.chatRange = null; }
  }
  await loadSessions();

  bindSessionListEvents();
  state.searchRenderDebounced = debounce(renderSessions, 140);
  el('e-search').addEventListener('input', state.searchRenderDebounced);
  // 头像加载失败：error 不冒泡，捕获阶段接管（与聊天页同一套处理）
  el('e-sessions').addEventListener('error', (ev) => {
    const img = ev.target;
    if (img && img.tagName === 'IMG' && img.dataset.ava !== undefined) {
      state.avaFailed.add(img.dataset.ava);
      img.remove();
    }
  }, true);
  el('e-selall').addEventListener('change', (e) => {
    for (const s of visibleSessions()) {
      if (e.target.checked) state.selected.add(s.username);
      else state.selected.delete(s.username);
    }
    renderSessions();
    updateCount();
  });
  el('e-filter-chips').querySelectorAll('.chip').forEach(c => {
    c.addEventListener('click', () => {
      state.listFilter = c.dataset.f;
      el('e-filter-chips').querySelectorAll('.chip')
        .forEach(x => x.classList.toggle('on', x === c));
      renderSessions();
    });
  });
  el('e-log-pause').addEventListener('click', () => {
    state.logPaused = !state.logPaused;
    const b = el('e-log-pause');
    b.textContent = state.logPaused ? '继续' : '暂停';
    b.setAttribute('aria-pressed', String(state.logPaused));
    if (!state.logPaused) { state.lastLogSig = ''; renderLogsIfChanged(state.lastLogs); }
  });
  el('e-cancel').addEventListener('click', requestCancel);
  el('e-log-copy').addEventListener('click', async () => {
    const text = state.lastLogs.map(entry => entry.length >= 4 ? entry[3] : entry[1]).join('\n');
    if (!text) { toast('日志为空', true); return; }
    const ok = await copyText(text);
    toast(ok ? '已复制运行日志' : '复制失败', !ok);
  });
  el('e-run').addEventListener('click', run);
  restoreJob();
}

export function destroy() {
  resetState();
}

export { init };
