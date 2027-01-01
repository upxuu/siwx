/* stories-in-wx 共享工具（window.SX）—— 页面模块通过它复用，不直接碰 DOM 全局 */
(function () {
  /* 静态资源缓存戳（页面模块动态 import widgets.js 也共用它）。改了 ui/ 下的
     js/css 就 +1，并同步 siwx/ui/index.html 的 ?v=（由
     scripts/check_version_consistency.py 断言一致性）。 */
  const UI_VERSION = '2027010107';

  const _ESC_RE = /[&<>"']/g;
  const _ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  function esc(s) {
    return s == null ? '' : String(s).replace(_ESC_RE, c => _ESC_MAP[c]);
  }
  function debounce(fn, delay = 140) {
    let t = null;
    const d = (...args) => {
      clearTimeout(t);
      t = setTimeout(() => { t = null; fn(...args); }, delay);
    };
    d.cancel = () => { clearTimeout(t); t = null; };
    return d;
  }
  function timeStr(t) {
    const d = new Date(Number(t));
    const p = (n) => String(n).padStart(2, '0');
    return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }
  function fmtTs(t) {
    if (!t) return '';
    const d = new Date(Number(t) * 1000);
    if (Number.isNaN(d.getTime())) return '';   // 非法时间戳返回空，调用方自行兜底
    const p = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  /* 展示用日期 'YYYY-MM-DD'（本地时区）：入参为 unix 秒或 Date 对象。
     各页自拼日期（describeRange / 统计口径行 / 时间轴月份等）统一走这里；
     提交给后端的参数（如 DatePicker 的 'YYYY-MM-DD' 值）格式不受影响。 */
  function fmtDate(t) {
    if (!t && !(t instanceof Date)) return '';
    const d = t instanceof Date ? t : new Date(Number(t) * 1000);
    if (Number.isNaN(d.getTime())) return '';
    const p = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  }
  /* 会话列表用的智能短时间（微信风格）：今天 → HH:MM，昨天 → 昨天，
     一周内 → 周X，今年 → MM-DD，更早 → YYYY/MM/DD。
     会话行右侧只预留了窄窄一列，全长 "YYYY-MM-DD HH:MM" 会把标题
     挤得与时间戳重叠——这里是治本的一招。 */
  function fmtListTs(t) {
    if (!t) return '';
    const d = new Date(Number(t) * 1000);
    if (Number.isNaN(d.getTime())) return '';
    const now = new Date();
    const p = (n) => String(n).padStart(2, '0');
    const dayStart = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
    const days = Math.round((dayStart(now) - dayStart(d)) / 86400000);
    if (days <= 0) return `${p(d.getHours())}:${p(d.getMinutes())}`;
    if (days === 1) return '昨天';
    if (days < 7) return '周' + '日一二三四五六'[d.getDay()];
    if (d.getFullYear() === now.getFullYear()) return `${p(d.getMonth() + 1)}-${p(d.getDate())}`;
    return `${d.getFullYear()}/${p(d.getMonth() + 1)}/${p(d.getDate())}`;
  }
  async function fetchJSON(url, opts) {
    const r = await fetch(url, opts);
    const j = await r.json().catch(() => ({}));
    if (!r.ok) {
      // 后端错误响应自带中文文案，优先透传；响应体不是 JSON（后端未起 /
      // 代理 502 等）时不再透出英文 statusText（Not Found 等），换成可
      // 行动的中文提示（审计 §4.10）。
      throw new Error(j.error || `服务返回 HTTP ${r.status}，请重试或到日志页查看详情`);
    }
    return j;
  }

  /* ── 平台判定（服务端 info.system，模块级缓存只取一次）────────── */
  let _systemPromise = null;
  function serverSystem() {
    if (!_systemPromise) {
      _systemPromise = fetchJSON('/api/settings/env')
        .then(d => {
          const s = (d.info && d.info.system) || '';
          return ['windows', 'darwin', 'linux'].includes(s) ? s : '';
        })
        .catch(() => '');
    }
    return _systemPromise;
  }

  /* ── 通用轮询器（防重入 + 后台标签暂停 + 连续失败熔断）────────── */
  function pollUntil(fn, { interval = 800, maxFailures = 5, pauseHidden = true,
                           immediate = false, onFail = null, isJobPoll = false } = {}) {
    let stopped = false;
    let timer = null;
    let inFlight = false;
    let failStreak = 0;
    if (isJobPoll && window.__sxSideJob) window.__sxSideJob.beginPoll();
    const onVis = () => { if (!document.hidden) tick(); };
    const stop = () => {
      if (stopped) return;
      stopped = true;
      if (timer) { clearInterval(timer); timer = null; }
      if (pauseHidden) document.removeEventListener('visibilitychange', onVis);
      if (isJobPoll && window.__sxSideJob) window.__sxSideJob.endPoll();
    };
    const tick = async () => {
      if (stopped || inFlight || (pauseHidden && document.hidden)) return;
      inFlight = true;
      try {
        const done = await fn();
        if (stopped) return;
        failStreak = 0;
        if (done === true || done === 'stop') stop();
      } catch (e) {
        if (stopped) return;
        if (maxFailures > 0 && ++failStreak >= maxFailures) {
          stop();
          if (onFail) onFail(e);
        }
      } finally {
        inFlight = false;
      }
    };
    if (pauseHidden) document.addEventListener('visibilitychange', onVis);
    timer = setInterval(tick, interval);
    if (immediate) tick();
    return { stop };
  }

  /* 任务：POST /api/run + 轮询 /api/job；返回 stop()。 */
  function startJob(body, onLog, onDone) {
    let stop = false;
    let poller = null;
    (async () => {
      try {
        const r = await fetch('/api/run', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify(body),
        });
        const j = await r.json().catch(() => ({}));
        if (stop) return;
        if (r.status === 409) { onDone && onDone({ error: j.error || '已有任务在运行' }); return; }
        if (!r.ok) { onDone && onDone({ error: j.error || '启动失败' }); return; }
        poller = pollUntil(async () => {
          const job = await (await fetch('/api/job')).json();
          if (stop) return true;
          if (window.__sxSideJob) window.__sxSideJob.feed(job);
          if (onLog) onLog(job.logs || []);
          if (!job.running) {
            onDone && onDone(job);
            return true;
          }
          return false;
        }, {
          interval: 600,
          maxFailures: 5,
          pauseHidden: true,
          immediate: true,
          isJobPoll: true,
          onFail: () => { onDone && onDone({ error: '与后端失去联系，请刷新页面后重试' }); },
        });
      } catch (e) {
        onDone && onDone({ error: String(e) });
      }
    })();
    return () => { stop = true; if (poller) { poller.stop(); poller = null; } };
  }

  const _FILE_LEVEL_RE = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[,.]?\d*\s*\[(\w+)\]/;
  function logMsg(entry) {
    return String(entry.length >= 4 ? entry[3] : (entry[1] || ''));
  }
  function logLevel(entry) {
    if (entry.length >= 4) return String(entry[1] || '').toUpperCase();
    const m = _FILE_LEVEL_RE.exec(String(entry[1] || ''));
    return m ? m[1].toUpperCase() : null;
  }
  function logClass(entry) {
    const lv = logLevel(entry);
    if (lv === 'ERROR') return 'err';
    if (lv === 'WARN') return 'warn';
    if (lv === 'INFO') return 'ok';
    if (lv === 'DEBUG') return 'dim';
    const msg = logMsg(entry);
    if (msg.includes('[错误]') || msg.includes('✗') || msg.includes('失败')) return 'err';
    if (msg.includes('✔') || msg.includes('成功') || msg.includes('完成') || msg.includes('已验证')) return 'ok';
    if (msg.includes('⚠') || msg.includes('跳过') || msg.includes('缺失')) return 'warn';
    return 'dim';
  }
  function renderLogLines(logs, opts = {}) {
    const clsOverride = opts.cls || '';
    const withTime = opts.timestamps !== false;
    return logs.map(entry => {
      const msg = logMsg(entry);
      let t = '';
      if (withTime && entry[0]) {
        const d = new Date(entry[0]);
        if (!Number.isNaN(d.getTime())) t = `<span class="t">${timeStr(entry[0])}</span>`;
      }
      return `<div class="log-line ${clsOverride || logClass(entry)}">${t}${esc(msg)}</div>`;
    }).join('');
  }

  function renderLog(el, logs) {
    el.innerHTML = renderLogLines(logs) || '<div class="log-line dim">…</div>';
    el.scrollTop = el.scrollHeight;
  }

  const SESSION_CATEGORY_LABELS = {
    friend: '私聊', group: '群聊', official: '公众号',
    wecom: '企业微信', kefu: '客服', nonfriend: '非好友',
    system: '系统', bot: '机器人',
  };
  const SESSION_FOLD_GROUPS = [
    { key: 'official', label: '公众号', icon: '公', cats: ['official'], unit: '个公众号会话' },
    { key: 'wecom_kefu', label: '企业微信与客服', icon: '企', cats: ['wecom', 'kefu'], unit: '个会话' },
    { key: 'nonfriend', label: '非好友/群成员', icon: '陌', cats: ['nonfriend'], unit: '个会话' },
    { key: 'system', label: '系统与服务', icon: '系', cats: ['system', 'bot'], unit: '个会话' },
  ];
  function sessionCategory(s) {
    if (!s) return 'friend';
    const c = s.category;
    if (typeof c === 'string' && SESSION_CATEGORY_LABELS[c]) return c;
    // 兼容旧后端/插件：只返回 is_official/is_group/kind 时退化到旧口径
    if (isOfficialSession(s)) return 'official';
    if (s.is_group || /@chatroom$/.test(s.username || '')) return 'group';
    return 'friend';
  }
  function sessionCategoryLabel(s) {
    return SESSION_CATEGORY_LABELS[sessionCategory(s)] || '私聊';
  }
  function isOfficialSession(s) {
    return !!(s && (s.category === 'official' || s.is_official ||
      s.kind === 'official' || /^gh_/.test(s.username || '')));
  }
  function matchSession(s, kw) {
    const k = (kw || '').toLowerCase();
    return !k || (s.display || '').toLowerCase().includes(k) || (s.username || '').toLowerCase().includes(k);
  }
  function sessionAvatarHtml(acc, username, avaFailed, hasAvatar) {
    if (hasAvatar === false) return '';
    if (avaFailed && avaFailed.has(username)) return '';
    const src = `/api/chat/avatar?account=${encodeURIComponent(acc)}` +
                `&username=${encodeURIComponent(username)}`;
    return `<img loading="lazy" src="${src}" data-ava="${esc(username)}" alt="">`;
  }

  /* ── 按账号共享会话列表缓存（并发去重 + 手动失效）────────── */
  const _sessCache = new Map();
  const _sessInflight = new Map();
  function fetchSessions(account, { force = false } = {}) {
    const key = String(account || '');
    if (!key) return Promise.resolve({ sessions: [] });
    if (force) {
      _sessCache.delete(key);
      _sessInflight.delete(key);
    }
    if (_sessCache.has(key)) return Promise.resolve(_sessCache.get(key));
    if (_sessInflight.has(key)) return _sessInflight.get(key);
    const p = fetchJSON(`/api/chat/sessions?account=${encodeURIComponent(key)}`)
      .then(d => {
        if (_sessInflight.get(key) === p) {
          _sessCache.set(key, d);
          _sessInflight.delete(key);
        }
        return d;
      })
      .catch(e => {
        if (_sessInflight.get(key) === p) _sessInflight.delete(key);
        throw e;
      });
    _sessInflight.set(key, p);
    return p;
  }
  function invalidateSessions(account) {
    if (account == null || account === '') {
      _sessCache.clear();
      _sessInflight.clear();
      return;
    }
    const key = String(account);
    _sessCache.delete(key);
    _sessInflight.delete(key);
  }

  function go(hash) { location.hash = hash; }
  function setupDone() { return localStorage.getItem('siwx-setup-done') === '1'; }
  function setSetupDone() { localStorage.setItem('siwx-setup-done', '1'); }

  /* 图片解密失败占位 → 点击重试（在微信中打开图片下载原图后再点） */
  const _imgFailCache = new Map();
  const _imgFailInflight = new Map();

  function _applyImgFailReason(span, d) {
    if (!d || !d.reason) return;
    if (d.reason === 'no_decoder_on_platform') {
      const kept = (d.error || '').indexOf('留档') >= 0
        ? '，原始文件已留档到输出目录 wxgf_archive/' : '';
      span.textContent = '[微信专有 wxgf 格式 · 本平台暂无法解码' + kept +
        ' · 重启微信后点此重试]';
    } else if (d.reason === 'decrypt_failed') {
      span.textContent = '[原图解密失败 · 可点此重试]';
    }
  }

  function _fetchImgFailReason(retrySrc) {
    if (_imgFailCache.has(retrySrc)) return Promise.resolve(_imgFailCache.get(retrySrc));
    if (_imgFailInflight.has(retrySrc)) return _imgFailInflight.get(retrySrc);
    const p = fetch(retrySrc)
      .then(r => (r.status === 404 ? r.json().catch(() => null) : null))
      .then(d => {
        if (_imgFailCache.size >= 500) {
          const oldest = _imgFailCache.keys().next().value;
          if (oldest !== undefined) _imgFailCache.delete(oldest);
        }
        _imgFailCache.set(retrySrc, d || null);
        return d || null;
      })
      .catch(() => null)
      .finally(() => { _imgFailInflight.delete(retrySrc); });
    _imgFailInflight.set(retrySrc, p);
    return p;
  }

  function imgFallback(img, retrySrc) {
    const span = document.createElement('span');
    span.className = 'm-retry';
    span.textContent = '[原图未下载 · 在微信中打开该图片后点此重试]';
    /* 后端 404 带结构化 reason：同页内存缓存 + 并发去重，避免重绘时双倍请求 */
    _fetchImgFailReason(retrySrc).then(d => {
      if (span.isConnected) _applyImgFailReason(span, d);
    });
    span.addEventListener('click', () => {
      _imgFailCache.delete(retrySrc);
      const img2 = document.createElement('img');
      img2.className = 'm-img';
      img2.loading = 'lazy';
      img2.src = retrySrc + '&r=' + Date.now();
      img2.onerror = () => {
        img2.replaceWith(span);
      };
      span.replaceWith(img2);
    });
    img.replaceWith(span);
  }

  /* 打开导出目录/文件（资源管理器），仅限 exports 根内；launch=true 时用默认浏览器预览 HTML */
  async function openPath(path, opts) {
    const payload = { path };
    if (opts && opts.launch) payload.launch = true;
    let r;
    try {
      r = await fetch('/api/export/open', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify(payload),
      });
    } catch (e) {
      toast((opts && opts.launch ? '打开预览失败：' : '打开目录失败：') + e.message, true);
      return;
    }
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      toast((opts && opts.launch ? '打开预览失败：' : '打开目录失败：') + (j.error || `HTTP ${r.status}`), true);
    }
  }

  /* ── 插件渲染器：结构化节点树 → HTML ─────────────────────────────
   * 插件**不返回 HTML 字符串**，而是返回节点树，从根上杜绝 XSS：
   *   { t: 'text',  v: '...' }                         纯文本（自动转义）
   *   { t: 'el',    tag: 'div', cls: 'x', v: '文本',
   *                 a: { href: '...' }, c: [子节点] }   元素
   *   { t: 'img',   src: '...', alt: '...', cls: '...' } 图片（src 仅允许 http/https/相对/#，与 <a> 同用 safeUrl）
   *   { t: 'a',     href: '...', v: '文本' }            链接（仅 http/https/相对/#）
   *   { t: 'raw',   v: '<b>x</b>' }                     显式 HTML —— 被忽略（安全）
   * 数组即多个节点。非法节点被静默跳过，不会破坏整条消息。
   */
  const ALLOWED_TAGS = new Set(['span', 'div', 'b', 'i', 'em', 'strong', 'code',
                                'pre', 'p', 'br', 'ul', 'ol', 'li', 'small',
                                'table', 'thead', 'tbody', 'tr', 'th', 'td']);
  const ALLOWED_ATTRS = new Set(['class', 'title', 'style', 'colspan', 'rowspan']);

  function safeUrl(u) {
    const s = String(u == null ? '' : u).trim();
    if (!s) return '';
    if (/^(https?:|\/(?!\/)|\.\/|\.\.\/|#)/i.test(s)) return s;
    return '';                       // 拒绝 javascript: / data: / 协议相对 //
  }

  function safeStyle(v) {
    // 只放行无 url()/expression 的简单声明，防 CSS 注入
    const s = String(v == null ? '' : v);
    if (/url\s*\(|expression|javascript:/i.test(s)) return '';
    return s;
  }

  function renderNodes(node) {
    if (node == null || node === false) return '';
    if (Array.isArray(node)) return node.map(renderNodes).join('');
    if (typeof node === 'string' || typeof node === 'number') return esc(node);
    if (typeof node !== 'object') return '';
    const t = node.t || (node.tag ? 'el' : 'text');
    if (t === 'text') return esc(node.v);
    if (t === 'raw') return '';                      // 显式拒绝 HTML 注入
    if (t === 'img') {
      const src = safeUrl(node.src);
      if (!src) return '';
      return `<img class="m-img ${esc(node.cls || '')}" loading="lazy" src="${esc(src)}" alt="${esc(node.alt || '')}">`;
    }
    if (t === 'a') {
      const href = safeUrl(node.href);
      const body = node.c != null ? renderNodes(node.c) : esc(node.v);
      if (!href) return `<span>${body}</span>`;
      return `<a href="${esc(href)}" target="_blank" rel="noreferrer">${body}</a>`;
    }
    // t === 'el'
    let tag = String(node.tag || 'span').toLowerCase();
    if (!ALLOWED_TAGS.has(tag)) tag = 'span';
    let attrs = '';
    const a = node.a || {};
    let hasCls = false;
    Object.keys(a).forEach(k => {
      if (k === 'href' || k === 'src' || k.indexOf('on') === 0) return;   // 事件/URL 一律拒绝
      if (!ALLOWED_ATTRS.has(k)) return;
      let v = k === 'style' ? safeStyle(a[k]) : String(a[k]);
      if (!v) return;
      if (k === 'class') hasCls = true;
      attrs += ` ${k}="${esc(v)}"`;
    });
    if (node.cls && !hasCls) attrs += ` class="${esc(node.cls)}"`;
    if (tag === 'br') return '<br>';
    const body = node.c != null ? renderNodes(node.c) : esc(node.v);
    return `<${tag}${attrs}>${body}</${tag}>`;
  }

  /** 复制文本到剪贴板；非安全上下文或权限被拒时回退到 execCommand。返回是否成功。 */
  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (e) { /* 无用户激活/权限被拒：走下面的兜底 */ }
    }
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  }

  /* ── 常用 SVG 图标辅助：统一线条风格，减少纯文字按钮/提示 ────── */
  const _ICONS = {
    search: '<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>',
    command: '<path d="M9 6a3 3 0 1 0-3 3h12a3 3 0 1 0-3-3v12a3 3 0 1 0 3-3H6a3 3 0 1 0 3 3z"/>',
    page: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/>',
    file: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h5"/>',
    link: '<path d="M10 13a5 5 0 0 0 7.07 0l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.07 0l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
    image: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9.5" r="1.5"/><path d="M21 15l-5-5L5 20"/>',
    video: '<rect x="2" y="6" width="14" height="12" rx="2"/><path d="M16 10l6-3v10l-6-3z"/>',
    mic: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3M8 21h8"/>',
    smile: '<circle cx="12" cy="12" r="9"/><path d="M8 14s1.5 2 4 2 4-2 4-2M9 9h.01M15 9h.01"/>',
    phone: '<path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.8 19.8 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.12 4.18 2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72c.13.96.36 1.9.7 2.81a2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45c.91.34 1.85.57 2.81.7A2 2 0 0 1 22 16.92z"/>',
    pin: '<path d="M21 10c0 7-9 13-9 13S3 17 3 10a9 9 0 1 1 18 0z"/><circle cx="12" cy="10" r="3"/>',
    swap: '<path d="M7 16V4m0 0L3 8m4-4l4 4M17 8v12m0 0l4-4m-4 4l-4-4"/>',
    gift: '<rect x="3" y="8" width="18" height="4" rx="1"/><path d="M12 8v13M5 12v7a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-7M7.5 8a2.5 2.5 0 0 1 0-5C10 3 12 8 12 8s2-5 4.5-5a2.5 2.5 0 0 1 0 5"/>',
    folder: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
    download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="M7 10l5 5 5-5M12 15V3"/>',
    chat: '<path d="M20 4H4a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h4v4l5-4h7a1 1 0 0 0 1-1V5a1 1 0 0 0-1-1z"/>',
    box: '<path d="M21 8l-9-5-9 5v8l9 5 9-5z"/><path d="M3 8l9 5 9-5M12 13v8"/>',
    chart: '<path d="M3 21h18"/><path d="M7 21v-8M12 21V5M17 21V10"/>',
    log: '<path d="M8.5 6H21M8.5 12H21M8.5 18H21"/><path d="M3.5 6h.01M3.5 12h.01M3.5 18h.01"/>',
    puzzle: '<path d="M19 13h-1.5a1.5 1.5 0 0 1 0-3H19a2 2 0 0 0 0-4h-3V4.5a2.5 2.5 0 0 0-5 0V6H7a2 2 0 0 0-2 2v3h1.5a1.5 1.5 0 0 1 0 3H5v3a2 2 0 0 0 2 2h3v-1.5a1.5 1.5 0 0 1 3 0V19h4a2 2 0 0 0 2-2z"/>',
    heart: '<path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78L12 21.23l8.84-8.84a5.5 5.5 0 0 0 0-7.78z"/>',
    music: '<path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>',
    tv: '<rect x="2" y="7" width="20" height="14" rx="2"/><path d="M17 2l-5 5-5-5"/>',
    note: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M9 15l2 2 4-4"/>',
    stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>',
    help: '<circle cx="12" cy="12" r="9"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3M12 17h.01"/>',
    user: '<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>',
    ok: '<path d="M20 6L9 17l-5-5"/>',
    err: '<circle cx="12" cy="12" r="9"/><path d="M15 9l-6 6M9 9l6 6"/>',
    warn: '<path d="M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
    close: '<path d="M18 6L6 18M6 6l12 12"/>',
    chevron: '<path d="M9 18l6-6-6-6"/>',
    theme: '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>',
    sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M6.3 17.7l-1.4 1.4M19.1 4.9l-1.4 1.4"/>',
    keyboard: '<rect x="2" y="6" width="20" height="12" rx="2"/><path d="M6 10h.01M10 10h.01M14 10h.01M18 10h.01M8 14h8"/>',
    settings: '<path d="M21 6h-6M9 6H3M21 12h-9M6 12H3M21 18h-3M12 18H3"/><circle cx="12" cy="6" r="2"/><circle cx="15" cy="12" r="2"/><circle cx="15" cy="18" r="2"/>',
  };
  function icon(name, size = 14) {
    const inner = _ICONS[name] || _ICONS.info;
    const px = Number(size) > 0 ? Number(size) : 14;
    return `<svg class="sx-ico" width="${px}" height="${px}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${inner}</svg>`;
  }

  /* ── 骨架屏片段：复用 .sk 呼吸样式，调用方直接塞进 innerHTML ───── */
  function skeletonRows(n = 4) {
    const count = Math.max(1, Math.min(Number(n) || 4, 20));
    const widths = [42, 36, 48, 32, 44];
    let out = '<div class="sk-list" aria-hidden="true">';
    for (let i = 0; i < count; i++) {
      out += '<div class="sk-row" aria-hidden="true">' +
        '<span class="sk sk-dot"></span>' +
        '<span class="sk-line">' +
          `<span class="sk sk-main" style="width:${widths[i % widths.length]}%"></span>` +
          `<span class="sk sk-sub" style="width:${widths[(i + 2) % widths.length] + 20}%"></span>` +
        '</span>' +
        '</div>';
    }
    return out + '</div>';
  }
  function skeletonBubbles(n = 4) {
    const count = Math.max(1, Math.min(Number(n) || 4, 20));
    let out = '<div class="sk-bubbles" aria-hidden="true">';
    for (let i = 0; i < count; i++) {
      const right = i % 2 === 1;
      const short = i % 3 === 2;
      out += `<div class="sk-bubble-row${right ? ' right' : ''}" aria-hidden="true">` +
        `<span class="sk sk-bubble${short ? ' short' : ''}"></span></div>`;
    }
    return out + '</div>';
  }

  /* ── 全局 toast：非阻断轻反馈，替代 window.alert ─────────────
   * SX.toast(text, opts)；兼容旧签名 SX.toast(text, true)（错误色）。
   * opts: { kind: 'ok'|'err'|'warn'|'info', key, duration, action: { label, onClick } }
   * - 最多同时堆叠 3 条，超出时最先的自动退场；
   * - 错误 role="alert" 默认停留 5.5s，可手动关闭；
   * - hover / focus 暂停计时，离开后按剩余时长恢复；
   * - 同 key 替换旧提示（如连续保存同一设置）。 */
  const TOAST_MAX = 3;
  const TOAST_KINDS = ['ok', 'err', 'warn', 'info'];
  const _toasts = [];
  function _toastBox() {
    let box = document.getElementById('sx-toast-box');
    if (!box) {
      box = document.createElement('div');
      box.id = 'sx-toast-box';
      box.setAttribute('aria-live', 'polite');
      box.setAttribute('aria-atomic', 'false');
      document.body.appendChild(box);
    }
    return box;
  }
  function _removeToast(rec) {
    if (!rec || rec.dead) return;
    rec.dead = true;
    clearTimeout(rec.timer);
    const i = _toasts.indexOf(rec);
    if (i >= 0) _toasts.splice(i, 1);
    rec.el.classList.add('out');
    setTimeout(() => rec.el.remove(), 200);
  }
  function _startToastTimer(rec) {
    if (rec.paused || rec.dead || rec.remaining <= 0) return;
    rec.startedAt = Date.now();
    rec.timer = setTimeout(() => _removeToast(rec), rec.remaining);
  }
  function _pauseToast(rec) {
    if (rec.paused || rec.dead) return;
    rec.paused = true;
    clearTimeout(rec.timer);
    rec.remaining = Math.max(0, rec.remaining - (Date.now() - rec.startedAt));
  }
  function _resumeToast(rec) {
    if (!rec.paused || rec.dead) return;
    rec.paused = false;
    _startToastTimer(rec);
  }
  function toast(text, opts) {
    let o = {};
    if (opts === true) o = { kind: 'err' };
    else if (opts === false || opts == null) o = {};
    else if (typeof opts === 'string') o = { kind: opts };
    else if (typeof opts === 'object') o = opts;
    const kind = TOAST_KINDS.includes(o.kind) ? o.kind : (o.err ? 'err' : 'info');
    const duration = typeof o.duration === 'number'
      ? o.duration
      : (kind === 'err' ? 5500 : (kind === 'warn' ? 3600 : 2600));
    const box = _toastBox();

    // 同 key 替换：先移除旧提示，再把新提示插回原位置
    let insertAt = -1;
    if (o.key != null) {
      const old = _toasts.find(r => r.key === String(o.key));
      if (old) {
        insertAt = _toasts.indexOf(old);
        old.dead = true;
        clearTimeout(old.timer);
        old.el.remove();
        _toasts.splice(insertAt, 1);
      }
    }

    const t = document.createElement('div');
    t.className = `sx-toast ${kind}`;
    if (o.key != null) t.dataset.toastKey = String(o.key);
    if (kind === 'err') t.setAttribute('role', 'alert');
    else t.setAttribute('role', 'status');

    const ico = document.createElement('span');
    ico.className = 'sx-toast-ico';
    ico.setAttribute('aria-hidden', 'true');
    ico.innerHTML = icon(kind === 'ok' ? 'ok' : (kind === 'err' ? 'err' : (kind === 'warn' ? 'warn' : 'info')), 15);
    const msg = document.createElement('span');
    msg.className = 'sx-toast-msg';
    msg.textContent = String(text == null ? '' : text);
    t.append(ico, msg);

    if (o.action && o.action.label) {
      const act = document.createElement('button');
      act.type = 'button';
      act.className = 'sx-toast-act';
      act.textContent = String(o.action.label);
      act.addEventListener('click', () => {
        _removeToast(rec);
        try { if (typeof o.action.onClick === 'function') o.action.onClick(); } catch (e) { /* 忽略回调异常 */ }
      });
      t.appendChild(act);
    }

    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'sx-toast-close';
    close.setAttribute('aria-label', '关闭提示');
    close.innerHTML = icon('close', 13);
    close.addEventListener('click', () => _removeToast(rec));
    t.appendChild(close);

    const rec = {
      el: t, key: o.key != null ? String(o.key) : null, kind, duration,
      remaining: duration, paused: false, timer: null, startedAt: 0, dead: false,
    };
    if (insertAt >= 0 && insertAt <= box.children.length) {
      box.insertBefore(t, box.children[insertAt] || null);
    } else {
      box.appendChild(t);
    }
    if (insertAt >= 0) _toasts.splice(insertAt, 0, rec);
    else _toasts.push(rec);
    while (_toasts.length > TOAST_MAX) _removeToast(_toasts[0]);

    t.addEventListener('mouseenter', () => _pauseToast(rec));
    t.addEventListener('mouseleave', () => _resumeToast(rec));
    t.addEventListener('focusin', () => _pauseToast(rec));
    t.addEventListener('focusout', (ev) => {
      if (!t.contains(ev.relatedTarget)) _resumeToast(rec);
    });
    _startToastTimer(rec);
    return { dismiss: () => _removeToast(rec), el: t };
  }

  /* ── macOS 密钥 60 秒窗口提示（审计 E1：文案单一事实源）────────
   * 首启向导与设置页「重新提取」入口共用同一段提示；样式为
   * .g-macos-hint（app.css）。平台判定走服务端（审计 E2），调用方负责。 */
  function macosKeyWindowHint() {
    return '<div class="g-macos-hint">macOS 提示：密钥在微信<b>登录期间</b>抓取——若密钥未缓存，请点击「提取并解密」后 <b>60 秒内重新登录微信</b>（完全退出再登录），已登录跑着的微信不会再触发。</div>';
  }

  /* ── 全局账号（状态本体在 app.js，这里做惰性转发）──────────────
   * 页面用法：init 时 const account = SX.getAccount()；账号变化由壳层
   * 统一重载页面，页面内不需要订阅事件。 */
  function getAccount() { return window.__sxAccount ? window.__sxAccount.get() : null; }
  function listAccounts() { return window.__sxAccount ? window.__sxAccount.list() : []; }
  function setAccount(wxid, opts) { if (window.__sxAccount) window.__sxAccount.set(wxid, opts); }

  /* ── 原生 <dialog> 轻退与确认弹窗（替代 window.confirm / 手写遮罩）────── */
  function bindDialogLightDismiss(dlg, onClose) {
    if (!dlg || dlg.dataset.sxLightBound) return;
    dlg.dataset.sxLightBound = '1';
    if (!('closedBy' in HTMLDialogElement.prototype)) {
      let downOutside = false;
      dlg.addEventListener('pointerdown', (e) => {
        if (e.target !== dlg) { downOutside = false; return; }
        const r = dlg.getBoundingClientRect();
        downOutside = e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      });
      dlg.addEventListener('click', (e) => {
        if (!downOutside || e.target !== dlg) { downOutside = false; return; }
        downOutside = false;
        const r = dlg.getBoundingClientRect();
        if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) {
          dlg.close('');
        }
      });
    }
    if (onClose) dlg.addEventListener('close', onClose);
  }

  let _confirmSeq = 0;
  function confirmDialog(message, opts = {}) {
    return new Promise((resolve) => {
      const uid = ++_confirmSeq;
      const titleId = `sx-confirm-title-${uid}`;
      const msgId = `sx-confirm-msg-${uid}`;
      const dlg = document.createElement('dialog');
      dlg.className = 'sx-confirm-dialog';
      dlg.setAttribute('closedby', 'any');
      dlg.setAttribute('aria-labelledby', titleId);
      dlg.setAttribute('aria-describedby', msgId);

      const card = document.createElement('div');
      card.className = 'sx-confirm-card';

      const title = document.createElement('h3');
      title.id = titleId;
      title.className = 'sx-confirm-title';
      title.textContent = opts.title || '请确认';

      const body = document.createElement('p');
      body.id = msgId;
      body.className = 'sx-confirm-msg';
      body.textContent = String(message || '');

      const btns = document.createElement('div');
      btns.className = 'sx-confirm-btns';

      const cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'btn';
      cancelBtn.textContent = opts.cancelText || '取消';
      cancelBtn.addEventListener('click', () => dlg.close('cancel'));

      const okBtn = document.createElement('button');
      okBtn.type = 'button';
      okBtn.className = 'btn ' + (opts.danger ? 'btn-danger' : 'btn-primary');
      okBtn.textContent = opts.okText || '确定';
      okBtn.addEventListener('click', () => dlg.close('ok'));

      btns.append(cancelBtn, okBtn);
      card.append(title, body, btns);
      dlg.appendChild(card);
      document.body.appendChild(dlg);

      let settled = false;
      bindDialogLightDismiss(dlg, () => {
        if (settled) return;
        settled = true;
        const accepted = dlg.returnValue === 'ok';
        dlg.returnValue = '';
        dlg.remove();
        resolve(accepted);
      });
      dlg.showModal();
      // 危险操作默认聚焦「取消」，避免误按回车直接执行破坏性动作
      if (opts.danger) cancelBtn.focus();
      else okBtn.focus();
    });
  }

  /** 用户是否开启「减少动态效果」 */
  function prefersReducedMotion() {
    return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  /** 字节数格式化：非法或缺失输入返回空串（全控制台单一数据源） */
  function fmtSize(n) {
    if (n === null || n === undefined || n === '') return '';
    n = Number(n);
    if (!Number.isFinite(n) || n < 0) return '';
    if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
    if (n >= 1024) return (n / 1024).toFixed(1) + ' KB';
    return n + ' B';
  }

  let _lbState = { items: [], index: 0 };

  function _lbRender() {
    const dlg = document.getElementById('sx-img-lightbox');
    if (!dlg) return;
    const item = _lbState.items[_lbState.index];
    if (!item) return;
    const img = dlg.querySelector('img');
    const vid = dlg.querySelector('video');
    if (vid) {
      vid.pause();
      vid.removeAttribute('src');
      vid.load();
    }
    if (item.video) {
      img.hidden = true;
      img.removeAttribute('src');
      vid.hidden = false;
      vid.src = item.src;
    } else {
      vid.hidden = true;
      img.hidden = false;
      img.src = item.src;
      img.alt = item.alt || '图片预览';
    }
    const multi = _lbState.items.length > 1;
    dlg.querySelector('.sx-lb-prev').hidden = !multi;
    dlg.querySelector('.sx-lb-next').hidden = !multi;
    const cnt = dlg.querySelector('.sx-lb-count');
    cnt.hidden = !multi;
    if (multi) cnt.textContent = `${_lbState.index + 1} / ${_lbState.items.length}`;
  }

  function _lbStep(delta) {
    if (_lbState.items.length <= 1) return;
    _lbState.index = (_lbState.index + delta + _lbState.items.length) % _lbState.items.length;
    _lbRender();
  }

  /** 全局统一灯箱：兼容单图 openImageLightbox(src, alt) 与画廊 openImageLightbox({ items, index }) */
  function openImageLightbox(srcOrOpts, alt = '图片预览') {
    let items = [];
    let index = 0;
    if (srcOrOpts && typeof srcOrOpts === 'object') {
      items = (srcOrOpts.items || []).filter(x => x && x.src);
      index = Math.max(0, Math.min(items.length - 1, Number(srcOrOpts.index) || 0));
    } else if (srcOrOpts) {
      items = [{ src: String(srcOrOpts), alt, video: false }];
    }
    if (!items.length) return;
    let dlg = document.getElementById('sx-img-lightbox');
    if (!dlg) {
      dlg = document.createElement('dialog');
      dlg.id = 'sx-img-lightbox';
      dlg.className = 'sx-lightbox';
      dlg.setAttribute('closedby', 'any');
      dlg.setAttribute('aria-label', '媒体预览');
      const img = document.createElement('img');
      img.addEventListener('click', (e) => e.stopPropagation());
      const vid = document.createElement('video');
      vid.controls = true;
      vid.playsInline = true;
      vid.hidden = true;
      vid.addEventListener('click', (e) => e.stopPropagation());
      const closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.className = 'sx-lightbox-close';
      closeBtn.setAttribute('aria-label', '关闭预览');
      closeBtn.innerHTML = icon('close', 18);
      closeBtn.addEventListener('click', () => dlg.close(''));
      const prevBtn = document.createElement('button');
      prevBtn.type = 'button';
      prevBtn.className = 'sx-lb-nav sx-lb-prev';
      prevBtn.setAttribute('aria-label', '上一张');
      prevBtn.innerHTML = '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14.5 18l-6-6 6-6"/></svg>';
      prevBtn.addEventListener('click', (e) => { e.stopPropagation(); _lbStep(-1); });
      const nextBtn = document.createElement('button');
      nextBtn.type = 'button';
      nextBtn.className = 'sx-lb-nav sx-lb-next';
      nextBtn.setAttribute('aria-label', '下一张');
      nextBtn.innerHTML = '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9.5 18l6-6-6-6"/></svg>';
      nextBtn.addEventListener('click', (e) => { e.stopPropagation(); _lbStep(1); });
      const count = document.createElement('span');
      count.className = 'sx-lb-count';
      count.addEventListener('click', (e) => e.stopPropagation());
      dlg.append(img, vid, closeBtn, prevBtn, nextBtn, count);
      document.body.appendChild(dlg);
      bindDialogLightDismiss(dlg, () => {
        dlg.returnValue = '';
        const v = dlg.querySelector('video');
        if (v) { v.pause(); v.removeAttribute('src'); v.load(); }
        dlg.querySelector('img')?.removeAttribute('src');
        _lbState = { items: [], index: 0 };
      });
      dlg.addEventListener('click', (e) => {
        if (e.target === dlg) dlg.close('');
      });
      dlg.addEventListener('keydown', (e) => {
        if (e.target && e.target.tagName === 'VIDEO') return;
        if (e.key === 'ArrowLeft') { e.preventDefault(); _lbStep(-1); }
        else if (e.key === 'ArrowRight') { e.preventDefault(); _lbStep(1); }
      });
    }
    _lbState = { items, index };
    _lbRender();
    if (!dlg.open) dlg.showModal();
  }

  window.SX = { esc, debounce, timeStr, fmtTs, fmtDate, fmtListTs, fmtSize, fetchJSON, startJob, pollUntil,
                serverSystem, logMsg, logLevel, logClass, renderLogLines, renderLog,
                isOfficialSession, sessionCategory, sessionCategoryLabel,
                SESSION_FOLD_GROUPS, matchSession, sessionAvatarHtml,
                fetchSessions, invalidateSessions, go,
                setupDone, setSetupDone, imgFallback, openPath,
                renderNodes, copyText, toast, getAccount, listAccounts, setAccount,
                macosKeyWindowHint, bindDialogLightDismiss, confirmDialog, openImageLightbox,
                icon, skeletonRows, skeletonBubbles,
                prefersReducedMotion,
                /* 静态资源缓存戳：页面模块动态 import 时拼 ?v= 用 */
                uiVersion: UI_VERSION,
                /* 朋友圈卡片等页面级链接也要过同一份 scheme 白名单（P2-1） */
                safeUrl };
})();
