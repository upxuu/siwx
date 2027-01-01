/* 日志页 —— 实时拉取服务端环形日志缓冲 */
/* widgets.js 是 ESM：静态 import 语法插不了模板串，改用动态 import 带缓存戳 */
const { createDropdown } = await import(`/widgets.js?v=${SX.uiVersion}`);

const { esc, fetchJSON, copyText, toast, timeStr, pollUntil, logMsg, logLevel, logClass, debounce } = window.SX;

let paused = false;
let autoScroll = true;
let lastSig = "";
let prevModeKey = "";
let prevKeys = [];
let pollTimer = null;
let clearMark = 0;          // 「清空」水位：只显示该时刻之后的日志，避免 1s 后整屏刷回来
let levelDrop = null;       // 级别筛选（自绘下拉，替代原生 select）
let epoch = 0;              // 页面代际：每次 init 递增，destroy 先递增再清理
let searchDebounced = null;
let connError = false;

function el(id) { return document.getElementById(id); }
function gone(ep) { return ep !== epoch || !el("log-box"); }

function resetState() {
  if (pollTimer) { pollTimer.stop(); pollTimer = null; }
  if (levelDrop) { levelDrop.destroy(); levelDrop = null; }
  if (searchDebounced) { searchDebounced.cancel(); searchDebounced = null; }
  paused = false;
  autoScroll = true;
  lastSig = "";
  prevModeKey = "";
  prevKeys = [];
  clearMark = 0;
  connError = false;
}

function levelClass(entry) {
  return `log-line ${logClass(entry)}`;
}

function entryKey(entry) {
  const mod = entry.length >= 4 ? (entry[2] || "") : "";
  return `${entry[0]}\t${logLevel(entry) || ''}\t${mod}\t${logMsg(entry)}`;
}

function renderRowHtml(entries, tsOn) {
  return entries.map((entry) => {
    const t = tsOn && entry[0] ? tsSpan(entry[0]) : "";
    return `<div class="${levelClass(entry)}">${t}${esc(logMsg(entry))}</div>`;
  }).join("");
}

function renderLogs(logs) {
  // 轮询可能在切页后仍在飞，视图已卸载时直接放弃本轮渲染
  const box = el("log-box");
  if (!box) return;
  const filter = (levelDrop && levelDrop.value) || "";
  const kw = (el("log-text")?.value || "").trim().toLowerCase();
  const tsOn = el("log-ts")?.checked || false;
  let shown = logs.filter(l => l[0] > clearMark);
  if (filter) shown = shown.filter(l => logLevel(l) === filter);
  if (kw) shown = shown.filter(l => logMsg(l).toLowerCase().includes(kw));
  shown = shown.slice(-1000);
  const last = shown[shown.length - 1];
  const sig = `${filter}:${kw}:${tsOn}:${shown.length ? `${shown.length}:${last[0]}:${logMsg(last)}` : "0"}`;
  if (sig === lastSig) return;
  lastSig = sig;
  const modeKey = `${filter}:${kw}:${tsOn}:${clearMark}`;
  const keys = shown.map(entryKey);

  // 仅尾部追加（或满 1000 条滚动窗口前移）时增量插入，避免整框 innerHTML 重建打断框选
  const wasNearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 48;
  let patched = false;
  if (modeKey === prevModeKey && prevKeys.length > 0 && keys.length > 0 && box.childElementCount === prevKeys.length) {
    const maxShift = prevKeys.length - 1;
    let shift = -1;
    for (let s = 0; s <= maxShift; s++) {
      if (prevKeys[s] === keys[0]) {
        const overlap = prevKeys.length - s;
        if (overlap <= keys.length) {
          let ok = true;
          for (let i = 1; i < overlap; i++) {
            if (prevKeys[s + i] !== keys[i]) { ok = false; break; }
          }
          if (ok) { shift = s; break; }
        }
      }
    }
    if (shift >= 0) {
      for (let i = 0; i < shift; i++) box.firstElementChild?.remove();
      const added = shown.slice(prevKeys.length - shift);
      if (added.length) box.insertAdjacentHTML("beforeend", renderRowHtml(added, tsOn));
      patched = true;
    }
  }
  if (!patched) {
    box.innerHTML = shown.length
      ? renderRowHtml(shown, tsOn)
      : `<div class="log-line dim is-empty">${filter || kw ? "没有匹配的日志…" : "暂无日志…"}</div>`;
  }
  prevModeKey = modeKey;
  prevKeys = keys;
  const cnt = el("log-count");
  if (cnt) {
    cnt.style.color = "";
    cnt.textContent = `最近 ${shown.length} 条`;
  }
  if (autoScroll && wasNearBottom) box.scrollTop = box.scrollHeight;
}

/* 时间戳列：与全局 SX.timeStr 同一份 HH:MM:SS（原页内自拼已收敛） */
function tsSpan(ms) {
  const d = new Date(ms);
  if (isNaN(d)) return "";
  return `<span class="t">${timeStr(ms)}</span>`;
}

/** 拉取 /api/logs（后端按时间合并去重并返回最近 limit 条，不读取 ?since） */
async function fetchLogs() {
  const r = await fetch("/api/logs");
  const d = await r.json().catch(() => ({}));
  if (!r.ok) {
    throw new Error(d.error || `服务返回 HTTP ${r.status}，请稍后重试`);
  }
  return Array.isArray(d.logs) ? d.logs : [];
}

async function poll(ep) {
  if (ep !== epoch || paused || document.hidden) return;
  try {
    const logs = await fetchLogs();
    if (ep !== epoch) return;
    if (connError) {
      connError = false;
      lastSig = "";             // 连接恢复后强制重绘一次，清掉错误提示
    }
    renderLogs(logs);
  } catch (e) {
    if (ep !== epoch) return;
    if (!connError) {
      connError = true;
      const cnt = el("log-count");
      if (cnt) {
        cnt.style.color = "var(--danger)";
        cnt.textContent = `连接失败：${e.message || "无法连接后端"}（自动重试中）`;
      }
    }
  }
}

export async function init(ctx) {
  epoch++;
  const ep = epoch;
  resetState();
  // 级别筛选下拉（替代原生 select）：选项与值口径与原 select 一致
  //（空串 = 全部；空值时按钮文案用 placeholder 保持「全部级别」）
  levelDrop = createDropdown({
    options: [
      { value: "", label: "全部级别" },
      { value: "ERROR", label: "仅错误" },
      { value: "WARN", label: "仅警告" },
      { value: "INFO", label: "仅信息" },
      { value: "DEBUG", label: "仅调试" },
    ],
    value: "",
    placeholder: "全部级别",
    label: "按级别筛选",
  });
  el("log-filter").appendChild(levelDrop.el);
  levelDrop.onChange = () => {
    if (ep !== epoch) return;
    lastSig = "";           // 换筛选条件后强制重渲染
    poll(ep);
  };
  // 文本搜索（140ms 防抖）/ 时间戳开关：只改渲染不改数据源，重渲染即可
  searchDebounced = debounce(() => {
    if (ep !== epoch) return;
    lastSig = "";
    poll(ep);
  }, 140);
  el("log-text")?.addEventListener("input", searchDebounced);
  el("log-ts")?.addEventListener("change", () => { if (ep !== epoch) return; lastSig = ""; poll(ep); });
  el("log-copy")?.addEventListener("click", async () => {
    // 复制当前筛选条件下展示的日志（与界面所见一致），而非全量缓冲
    const box = el("log-box");
    if (!box) return;
    const lines = [...box.querySelectorAll(".log-line:not(.is-empty)")]
      .map(n => n.textContent.trimStart()).filter(Boolean);
    if (!lines.length) { toast("日志为空", true); return; }
    const ok = await copyText(lines.join("\n"));
    if (ep !== epoch) return;
    toast(ok ? "已复制当前显示的日志" : "复制失败", !ok);
  });
  el("log-pause")?.addEventListener("click", () => {
    paused = !paused;
    el("log-pause").textContent = paused ? "继续" : "暂停";
    el("log-pause").setAttribute("aria-pressed", String(paused));
  });
  el("log-clear")?.addEventListener("click", () => {
    clearMark = Date.now() + 1;
    const box = el("log-box");
    if (box) box.replaceChildren();
    lastSig = "";
    prevModeKey = "";
    prevKeys = [];
    const cnt = el("log-count");
    if (cnt) cnt.textContent = "最近 0 条";
    toast("已清空当前视图（本地日志文件不受影响）", { key: "log-clear", duration: 2400 });
  });
  el("log-auto")?.addEventListener("change", (e) => {
    autoScroll = e.target.checked;
    if (autoScroll) {
      const box = el("log-box");
      if (box) box.scrollTop = box.scrollHeight;
    }
  });
  // 粗略/精细切换（此前是静态文案）：读写 /api/logs/settings，落盘口径不变，
  // 只改日志页展示——粗略隐藏 DEBUG 行（服务端 _merged_logs 同口径过滤）
  el("log-mode")?.addEventListener("click", async () => {
    const b = el("log-mode");
    const next = b.textContent.trim() === "简洁模式" ? "detailed" : "rough";
    b.disabled = true;
    try {
      const r = await fetchJSON("/api/logs/settings", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ level: next }),
      });
      if (ep !== epoch || !b.isConnected) return;
      b.textContent = r.level === "detailed" ? "详细模式" : "简洁模式";
      lastSig = "";         // 口径变了，强制重渲染
      await poll(ep);
    } catch (e) {
      if (ep !== epoch) return;
      toast("切换失败：" + e.message, true);
    } finally {
      if (b.isConnected) b.disabled = false;
    }
  });
  // 初始状态对齐服务端持久化的口径
  try {
    const s = await fetchJSON("/api/logs/settings");
    if (ep !== epoch) return;
    const b = el("log-mode");
    if (b) b.textContent = s.level === "detailed" ? "详细模式" : "简洁模式";
  } catch (_) {
    if (ep !== epoch) return;   /* 保持默认文案 */
  }
  if (ep !== epoch) return;
  await poll(ep);
  if (ep !== epoch) return;
  pollTimer = pollUntil(async () => {
    if (gone(ep) || !el("log-box")) return true;
    await poll(ep);
    return false;
  }, { interval: 1000, maxFailures: 0, pauseHidden: true });
}

export function destroy() {
  epoch++;                       // 先作废旧代际，再清理定时器与下拉
  resetState();
}
