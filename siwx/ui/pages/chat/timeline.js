/* 时间轴模块：月份/日期懒加载索引、按日期跳转、图片加载完成后落点重新居中。 */
import { state, el, gone, esc, fetchJSON, toast } from './state.js';
import { loadMessages } from './messages.js';

export async function loadTimeline() {
  if (!state.currentChat) return;
  const chat = state.currentChat.username;      // 快速切换会话时丢弃过期响应
  const list = el('c-timeline-list');
  list.innerHTML = '<div class="tl-empty">正在生成月份索引…</div>';
  state.timelineDayCache.clear();
  try {
    const data = await fetchJSON(`/api/chat/timeline?account=${encodeURIComponent(state.account)}&chat=${encodeURIComponent(chat)}`);
    if (gone() || !state.currentChat || state.currentChat.username !== chat) return;
    state.timelineMonths = data.months || [];
    renderTimelineMonths();
  } catch (e) {
    if (gone() || !state.currentChat || state.currentChat.username !== chat) return;
    list.innerHTML = `<div class="tl-empty">时间轴加载失败：${esc(e.message)}</div>`;
  }
}

function renderTimelineMonths() {
  const list = el('c-timeline-list');
  if (!state.timelineMonths.length) {
    list.innerHTML = '<div class="tl-empty">这个会话暂无可跳转消息</div>';
    return;
  }
  list.innerHTML = state.timelineMonths.map(m => `
    <section class="tl-month" data-month="${esc(m.month)}">
      <button class="tl-month-btn" type="button" title="展开 ${esc(m.month)}">
        <span class="tl-dot"></span><span class="tl-month-label">${esc(monthLabel(m.month))}</span>
        <span class="tl-count">${m.count}</span><span class="tl-chevron">›</span>
      </button>
      <div class="tl-days"><div class="tl-days-inner"></div></div>
    </section>`).join('');

  list.querySelectorAll('.tl-month').forEach(section => {
    const open = () => expandTimelineMonth(section);
    section.querySelector('.tl-month-btn').addEventListener('click', () => {
      if (section.classList.contains('open')) section.classList.remove('open');
      else open();
    });
    // 悬停只展开已缓存月份；未缓存月份需点击展开——否则扫一遍时间轴
    // 会对每个月各打出一次聚合查询（实测 3 秒 30+ 条请求）
    section.addEventListener('mouseenter', () => {
      if (state.timelineDayCache.has(section.dataset.month)) expandTimelineMonth(section);
    }, { once: false });
  });
}

async function expandTimelineMonth(section) {
  if (!state.currentChat || !section) return;
  const month = section.dataset.month;
  document.querySelectorAll('.tl-month.open').forEach(n => {
    if (n !== section && !el('c-timeline').classList.contains('pinned')) n.classList.remove('open');
  });
  section.classList.add('open');
  const inner = section.querySelector('.tl-days-inner');
  if (state.timelineDayCache.has(month)) {
    renderTimelineDays(inner, state.timelineDayCache.get(month));
    return;
  }
  if (section.dataset.loading === '1') return;
  section.dataset.loading = '1';
  inner.innerHTML = '<div class="tl-empty">加载日期…</div>';
  try {
    const data = await fetchJSON(`/api/chat/timeline?account=${encodeURIComponent(state.account)}&chat=${encodeURIComponent(state.currentChat.username)}&month=${encodeURIComponent(month)}`);
    if (gone() || !section.isConnected) return;
    const days = data.days || [];
    state.timelineDayCache.set(month, days);
    renderTimelineDays(inner, days);
  } catch (e) {
    if (gone() || !section.isConnected) return;
    inner.innerHTML = `<div class="tl-empty">加载失败</div>`;
  } finally {
    section.dataset.loading = '0';
  }
}

function renderTimelineDays(inner, days) {
  inner.innerHTML = days.length ? days.map(d => `
    <button class="tl-day" type="button" data-ts="${d.first_ts || 0}" data-day="${esc(d.day)}" title="${esc(d.day)} · ${d.count} 条">
      <span>${esc(d.day.slice(8))}日</span><b>${d.count}</b>
    </button>`).join('') : '<div class="tl-empty">该月没有消息</div>';
  inner.querySelectorAll('.tl-day').forEach(btn => {
    // 跳转目标传日期字符串而非 first_ts——first_ts 是"当天第一条消息"时刻，
    // 以它 +24h 当窗口终点会把次日上午的消息算进窗口
    btn.addEventListener('click', () => jumpToTime(btn.dataset.day || ''));
  });
}

function monthLabel(month) {
  // 展示格式与全站统一为 YYYY-MM（时间轴月份标题；原「YYYY年M月」是页内
  // 自拼的另一套写法）。仍做一次补零规整，防上游改口径时出现 2026-1
  const [year, mon] = String(month || '').split('-');
  return year ? `${year}-${String(Number(mon) || 1).padStart(2, '0')}` : '';
}

async function jumpToTime(day) {
  if (!state.currentChat || !day) return;
  const chat = state.currentChat;
  // 由日期字符串计算次日零点（本机时区，与服务端 strftime localtime 语义
  // 一致）作为跳转窗口终点。原实现 endOfDay = first_ts + 24h 实际是
  // "当天第一条消息时刻 + 24 小时"：当天首条消息若发于 10:00，窗口会覆盖
  // 次日凌晨到上午的消息，次日上午消息多时当天内容被整个挤出窗口
  // （new Date 对 dd+1 的进月/进年由 Date 自动处理）。
  const [yy, mm, dd] = String(day).split('-').map(Number);
  if (!yy || !mm || !dd) return;
  const endOfDay = Math.floor(new Date(yy, mm - 1, dd + 1).getTime() / 1000);
  // 跳转期间清 hasMore，阻止滚动监听器在此期间再发出带旧游标的加载请求，
  // 与跳转请求形成三方竞态；绑定 loadSeq + 会话守卫防止切会话后误解锁/误写错误
  const seq = state.loadSeq + 1;
  state.loading = true;
  state.hasMore = false;
  el('c-msgs').innerHTML = '<div class="c-loading">正在跳转到所选时间…</div>';
  state.earliest = 0;
  let ok = false;
  try {
    ok = await loadMessages(true, { before: endOfDay, limit: 80 });
  } catch (e) {
    if (!gone() && state.loadSeq === seq && state.currentChat === chat) {
      el('c-msgs').innerHTML = `<div class="c-empty">跳转失败：${esc(e.message)}<br>` +
        '<button class="btn" id="c-jump-retry" type="button">重试</button></div>';
      el('c-jump-retry')?.addEventListener('click', () => jumpToTime(day));
      toast('跳转失败：' + (e.message || e), true);
    }
    return;
  } finally {
    if (state.loadSeq === seq && state.currentChat === chat) state.loading = false;
  }
  if (!ok || gone() || state.loadSeq !== seq || state.currentChat !== chat) return;
  const target = [...el('c-msgs').querySelectorAll('.m-row[data-ts]')]
    .find(n => Number(n.dataset.ts || 0) >= tsOfTarget(day)) || el('c-msgs').querySelector('.m-row[data-ts]');
  if (target) {
    target.classList.add('jump-hit');
    target.scrollIntoView({ behavior: 'smooth', block: 'center' });
    setTimeout(() => target.classList.remove('jump-hit'), 1400);
    recenterAfterImages(target);   // 图片懒加载会挤偏落点，加载后重新居中
  }
}

/** 当天零点（本地时区）时间戳，跳转定位用：窗口按"次日零点前"取，
 *  命中的第一条应 >= 当天零点。 */
function tsOfTarget(day) {
  const [yy, mm, dd] = String(day).split('-').map(Number);
  return Math.floor(new Date(yy, mm - 1, dd).getTime() / 1000);
}

/** 跳转定位靠一次性 scrollIntoView，而消息图片懒加载完成后内容高度
 *  持续变化，滚动结束时目标行已被挤离原位。这里对目标行附近尚未加载
 *  的图片改为立即加载，每次加载完成后把目标行重新滚回视野中心
 *  （与打开会话的贴底跟随同思路）；4 秒后停止。 */
function recenterAfterImages(target) {
  const box = el('c-msgs');
  const recenter = () => target.scrollIntoView({ block: 'center', behavior: 'auto' });
  const rows = [target];
  let sib = target.previousElementSibling;
  for (let n = 0; sib && n < 8; n++) { rows.push(sib); sib = sib.previousElementSibling; }
  sib = target.nextElementSibling;
  for (let n = 0; sib && n < 8; n++) { rows.push(sib); sib = sib.nextElementSibling; }
  let pending = 0;
  const timer = setTimeout(stop, 4000);
  function stop() { clearTimeout(timer); recenter(); }
  rows.forEach(row => {
    row.querySelectorAll('img[loading="lazy"]').forEach(img => {
      img.loading = 'eager';
      if (!img.complete) {
        pending++;
        img.addEventListener('load', onImg, { once: true });
        img.addEventListener('error', onImg, { once: true });
      }
    });
  });
  function onImg() {
    recenter();
    if (--pending <= 0) stop();
  }
  if (!pending) stop();
}
