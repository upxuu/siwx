/* 导出页进度条、增量日志渲染与结果面板（含补生成 / 重试 / 打开目录绑定）。 */
import { state, actions, el, gone, esc, toast, copyText, renderLogLines } from './state.js';

/** 进度条 + 文字：优先用后端结构化 progress，旧后端回退到日志正则解析 */
export function renderProgress(job) {
  let pct = 0, msg = '';
  if (job.progress && typeof job.progress.pct === 'number') {
    pct = job.progress.pct;
    msg = job.progress.msg || '';
  } else {
    for (const entry of state.lastLogs) {
      const m = /^\[export\] (\d+)% ?(.*)$/.exec(
        String(entry.length >= 4 ? entry[3] : entry[1] || ''));
      if (m) { pct = +m[1]; msg = m[2]; }
    }
  }
  el('e-bar').style.width = pct + '%';
  el('e-prog-text').textContent = msg ? `${pct}% · ${msg}` : (pct ? `${pct}%` : '');
}

export function logsSig(logs) {
  const n = logs.length;
  if (!n) return '0';
  return `${n}|${JSON.stringify(logs[0])}|${JSON.stringify(logs[n - 1])}`;
}

/** 轮询判重：日志无变化（条数 + 首尾条目一致）时跳过整块重绘 */
export function renderLogsIfChanged(logs) {
  const sig = logsSig(logs);
  if (sig === state.lastLogSig) return;
  state.lastLogSig = sig;
  renderLogs(logs);
}

export function renderLogs(logs) {
  if (gone()) return;
  const box = el('e-log');
  // 贴底判定要在替换内容前做：换完 innerHTML 后 scrollHeight 已变，判断就失真了
  const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 48;
  box.innerHTML = renderLogLines(logs) || '<div class="log-line dim">…</div>';
  // 用户本就停在底部才跟随滚动；往上翻看错误时不被刷走
  if (stick) box.scrollTop = box.scrollHeight;
}

export const fmtSize = window.SX.fmtSize;

/** 媒体成功计数段（审计 B1）：requested > ok 时追加"（请求 N，缺 M）"，
 *  数据来自 run_export 透传的 media 计数；某类计数全为 0 就不显示 */
export function mediaLine(s) {
  const m = s.media || {};
  const seg = (label, ok, req) => {
    if (!ok && !req) return '';
    const miss = req > (ok || 0) ? `（请求 ${req}，缺 ${req - (ok || 0)}）` : '';
    return ` · ${label} ${ok || 0}${miss}`;
  };
  return seg('图片', s.image_count, m.images_requested) +
    seg('语音', s.voice_count, m.voices_requested) +
    seg('视频', s.video_count, m.videos_requested) +
    seg('文件', s.file_count, m.files_requested);
}

/** 单个会话结果行：成功带下载链接与耗时/大小，失败标红带原因和复制按钮 */
export function sessionResultLine(s) {
  if (s.error) {
    return `<div class="res-meta res-err">${SX.icon('err', 13)} ${esc(s.display)}：${esc(s.error)}` +
      ` <a href="#" class="copy-err" data-err="${esc(s.display)}: ${esc(s.error)}">复制错误</a></div>`;
  }
  const fileList = (Array.isArray(s.files) && s.files.length)
    ? s.files : (s.file ? [s.file] : []);
  const dl = fileList.length ? ' · ' + fileList.map((f, i) => {
    const suffix = fileList.length > 1 ? `(${i + 1})` : '';
    const preview = String(f).toLowerCase().endsWith('.html')
      ? `<a href="#" data-preview-path="${esc(f)}">预览${suffix}</a> / ` : '';
    return `${preview}<a href="/api/export/download?path=${encodeURIComponent(f)}">下载文件${suffix}</a>`;
  }).join(' / ') : '';
  const media = mediaLine(s);
  const size = s.size_bytes ? ` · ${fmtSize(s.size_bytes)}` : '';
  const dur = s.duration_ms ? ` · ${(s.duration_ms / 1000).toFixed(1)}s` : '';
  return `<div class="res-meta">${SX.icon('ok', 13)} ${esc(s.display)} — ${s.message_count} 条消息${media}${size}${dur}${dl}</div>`;
}

/** 结果面板"重试"要回到哪条路径：最近一次是补生成就重试补生成，
 *  否则才重跑全量导出（convert 失败点重试却跑一次解密导出是旧缺陷） */
export function retryMode() {
  return state.lastTask.mode === 'convert' ? 'convert' : 'export';
}

/** 结果面板共用的"目录 + 打开入口"：目录未知（空/None）就不渲染任何东西。
 *  路径只放 data 属性，点击时再从 dataset 读取——内联 onclick 拼
 *  Windows 路径会被 JS 转义吃掉反斜杠（D:\x → D:x），后端必然拒绝。 */
export function dirActionsHtml(dir) {
  if (!dir) return '';
  return `<div class="res-meta">目录：<span class="mono">${esc(dir)}</span></div>` +
    `<div class="res-actions"><a class="btn" href="#" data-open-path="${esc(dir)}">${SX.icon('folder', 14)} 打开目录</a></div>`;
}

/** 任务级失败时的目录回退：优先后端随失败状态带回的本次输出目录
 *  （_job.export_dir——打包失败时全部会话产物已完整落盘）；补生成任务的
 *  目标目录前端本就握着（lastExportDir）。普通导出失败且目录尚未创建时
 *  不回退到 lastExportDir——那是上一次导出的目录，标成本次的会误导。 */
export function failedJobDir(job) {
  if (job && job.export_dir) return job.export_dir;
  return retryMode() === 'convert' ? state.lastExportDir : null;
}

export function renderResult(job) {
  if (gone()) return;
  const box = el('e-result');
  el('e-result-card')?.classList.remove('hidden');
  const logs = job.logs || [];
  const lines = [];
  const echo = state.lastRunStats
    ? `<div class="res-meta">本次勾选 ${state.lastRunStats.picked} · 排除 ${state.lastRunStats.excluded} · 实际导出 ${state.lastRunStats.export} 个会话</div>`
    : '';
  if (job.error) {
    const mode = retryMode();
    lines.push(`<div class="res-row res-err">${SX.icon('err', 14)} ${mode === 'convert' ? '格式补生成' : '导出'}失败：${esc(job.error)}</div>`);
    if (echo) lines.push(echo);
    lines.push(dirActionsHtml(failedJobDir(job)));
    lines.push(`<div class="res-actions"><a class="btn" href="#" data-retry data-retry-mode="${mode}">↻ 重试</a></div>`);
    lines.push(`<details class="res-logs-detail" open><summary>运行日志（${logs.length} 条）</summary>`);
    lines.push(renderLogLines(logs, { cls: 'dim' }));
    lines.push('</details>');
    box.innerHTML = lines.join('');
    bindResultActions(box);
    return;
  }
  const r = job.report || {};
  if (r.kind === 'convert') {
    // 方案 A 结果：转换摘要 + 继续补其他格式/覆盖重跑的入口
    state.lastExportDir = r.dir || state.lastExportDir;
    const st = r.cancelled
      ? `<div class="res-row res-part">${SX.icon('stop', 14)} 已取消：本次补生成 ${r.ok} 个会话（已完成部分保留）</div>`
      : `<div class="res-row ${r.failed ? 'res-part' : 'res-ok'}">` +
        `${SX.icon('ok', 14)} 补生成完成：${r.ok}/${r.total} 个会话` +
        (r.skipped ? `，已有跳过 ${r.skipped}` : '') +
        (r.failed ? `，失败 ${r.failed}` : '') + '</div>';
    lines.push(st);
    if (r.missing_media) {
      lines.push(`<div class="res-meta res-part">${SX.icon('warn', 13)} 媒体引用缺失 ${r.missing_media} 处（导出时未下载成功或目录被改动），对应位置会显示占位</div>`);
    }
    // 目录已知（r.dir / lastExportDir）：补生成产物就落在导出目录里
    lines.push(dirActionsHtml(state.lastExportDir));
    if (r.failed) {
      lines.push(`<div class="res-actions"><a class="btn" href="#" data-convert="md,html" data-convert-ow="1">↻ 覆盖重跑（含失败会话）</a></div>`);
    }
    lines.push(convertActionsHtml(['md', 'html']));
    lines.push(`<details class="res-logs-detail"><summary>运行日志（${logs.length} 条）</summary>`);
    lines.push(renderLogLines(logs, { cls: 'dim' }));
    lines.push('</details>');
    box.innerHTML = lines.join('');
    bindResultActions(box);
    return;
  }
  if (!r.sessions) {
    // 任务完成了却没有 report：多半是后端异常或任务被别的操作打断，重试可直接再来一次
    lines.push(`<div class="res-row res-err">${SX.icon('warn', 14)} 无导出结果</div>`);
    lines.push(dirActionsHtml(job.export_dir || state.lastExportDir));
    lines.push(`<div class="res-actions"><a class="btn" href="#" data-retry data-retry-mode="${retryMode()}">↻ 重试</a></div>`);
    lines.push(`<details class="res-logs-detail" open><summary>运行日志（${logs.length} 条）</summary>`);
    lines.push(renderLogLines(logs, { cls: 'dim' }));
    lines.push('</details>');
    box.innerHTML = lines.join('');
    bindResultActions(box);
    return;
  }
  const failed = r.sessions.filter(s => s.error);
  const dur = ((r.duration_ms || 0) / 1000).toFixed(1);
  state.lastExportDir = r.total_dir || state.lastExportDir;
  lines.push(`<div class="res-row ${r.cancelled ? 'res-part' : (failed.length ? 'res-part' : 'res-ok')}">` +
    (r.cancelled ? `${SX.icon('stop', 14)} 已取消：` : `${SX.icon('ok', 14)} 导出完成：`) +
    `${r.ok_count}/${r.sessions.length} 个会话` +
    (failed.length ? `（${failed.length} 个失败）` : '') +
    `，共 ${r.message_count} 条消息，图片 ${r.image_count || 0}，语音 ${r.voice_count || 0}，视频 ${r.video_count || 0}，头像 ${r.avatar_count}（${dur}s）` +
    (r.cancelled ? '（已完成部分的产物保留）' : '') + '</div>');
  if (echo) lines.push(echo);
  // P3-8：截断不是失败，但必须让用户看见（各格式阈值不同，按格式列出）
  const truncEntries = Object.entries(r.truncated || {}).filter(([, n]) => n > 0);
  if (truncEntries.length) {
    lines.push(`<div class="res-meta res-part">${SX.icon('warn', 13)} 内容截断：` +
      truncEntries.map(([fmt, n]) => `${esc(fmt)} ${n} 条`).join(' · ') +
      '（长消息超出该格式上限，完整内容请改用 JSON/CSV/TXT）</div>');
  }
  // 审计 B1：解析兜底/引用失败计数透传（run_export_multi 已跨会话求和）。
  // 全为 0 时不显示，避免每次导出都多一行噪音。
  const fallback = (r.parse && r.parse.fallback_labels) || 0;
  const quoteFail = (r.parse && r.parse.quote_failed) || 0;
  if (fallback || quoteFail) {
    lines.push(`<div class="res-meta res-part">${SX.icon('warn', 13)} 本次兜底文案 ${fallback} 条 / 引用解析失败 ${quoteFail} 条` +
      '（对应位置以占位文案导出，明细见导出目录 manifest.json）</div>');
  }
  lines.push(dirActionsHtml(r.total_dir));
  if (r.index_html) {
    lines.push(`<div class="res-actions"><a class="btn btn-primary" href="#" data-preview-path="${esc(r.index_html)}">${SX.icon('globe', 14)} 打开总览页</a></div>`);
  }
  // 方案 A：本次导出含 JSON 时，结果面板可就地补生成 Markdown/HTML
  // （转换器吃的是会话 JSON；不含 JSON 的导出没有可转换对象，不显示）
  const fmts = Array.isArray(r.format) ? r.format : [r.format];
  if (r.total_dir && fmts.some(f => String(f).toLowerCase() === 'json')) {
    lines.push(convertActionsHtml(['md', 'html']));
  }
  if (r.zip) {
    lines.push(`<div class="res-actions"><a class="btn" href="/api/export/download?path=${encodeURIComponent(r.zip)}">${SX.icon('download', 14)} 下载整体 ZIP${r.zip_size ? `（${fmtSize(r.zip_size)}）` : ''}</a></div>`);
  }
  if (r.zips && r.zips.length) {
    lines.push(`<div class="res-meta">共 ${r.zips.length} 个会话 ZIP（位于导出目录内）</div>`);
  }
  // 失败的会话单独分区置顶，成功/失败不再混排
  if (failed.length) {
    lines.push(`<details class="res-logs-detail res-failed" open><summary>失败会话（${failed.length}）</summary>`);
    failed.forEach(s => lines.push(sessionResultLine(s)));
    lines.push('</details>');
  }
  const okSessions = r.sessions.filter(s => !s.error);
  if (okSessions.length) {
    lines.push('<details class="res-logs-detail" open><summary>各会话结果</summary>');
    okSessions.forEach(s => lines.push(sessionResultLine(s)));
    lines.push('</details>');
  }
  lines.push(`<details class="res-logs-detail"><summary>运行日志（${logs.length} 条）</summary>`);
  lines.push(renderLogLines(logs, { cls: 'dim' }));
  lines.push('</details>');
  box.innerHTML = lines.join('');
  bindResultActions(box);
}

/** 方案 A 入口按钮组：从当前导出目录补生成 Markdown / HTML */
export function convertActionsHtml(formats) {
  const btns = formats.map(f =>
    `<a class="btn" href="#" data-convert="${f}">${f === 'md' ? `${SX.icon('note', 14)} 补生成 Markdown` : `${SX.icon('globe', 14)} 补生成 HTML`}</a>`
  ).join('');
  return `<div class="res-actions">${btns}` +
    `<a class="btn" href="#" data-convert="md,html" data-convert-ow="1">↻ 覆盖重跑两种</a></div>`;
}

export function bindResultActions(box) {
  box.querySelectorAll('[data-retry]').forEach(a => {
    a.addEventListener('click', (ev) => {
      ev.preventDefault();
      // 按重试按钮标注的 mode 分派：补生成失败不会退化成全量导出
      const mode = a.dataset.retryMode || retryMode();
      if (mode === 'convert') {
        if (state.lastExportDir) actions.runConvert?.(state.lastTask.formats || ['md', 'html'], !!state.lastTask.overwrite);
        else toast('导出目录未知，无法重试补生成', true);
      } else {
        actions.run?.();
      }
    });
  });
  box.querySelectorAll('[data-convert]').forEach(a => {
    a.addEventListener('click', (ev) => {
      ev.preventDefault();
      actions.runConvert?.(a.dataset.convert.split(','), a.dataset.convertOw === '1');
    });
  });
  box.querySelectorAll('[data-open-path]').forEach(a => {
    a.addEventListener('click', (ev) => {
      ev.preventDefault();
      SX.openPath(a.dataset.openPath);
    });
  });
  box.querySelectorAll('[data-preview-path]').forEach(a => {
    a.addEventListener('click', (ev) => {
      ev.preventDefault();
      SX.openPath(a.dataset.previewPath, { launch: true });
    });
  });
  box.querySelectorAll('.copy-err').forEach(a => {
    a.addEventListener('click', (ev) => {
      ev.preventDefault();
      copyText(a.dataset.err).then(ok => toast(ok ? '已复制错误信息' : '复制失败', !ok));
    });
  });
}
