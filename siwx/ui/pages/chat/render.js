/* 消息渲染模块：合并去重、列表渲染、时间 chip 去重、头像/时长/小黄脸、合并转发、气泡。 */
import {
  state, msgKey, ownerUsername,
  esc, fetchJSON, fmtTs, sessionAvatarHtml,
} from './state.js';

export function mergeMessages(a, b) {
  const seen = new Set();
  return [...a, ...b].filter(m => {
    const k = msgKey(m);
    if (seen.has(k)) return false;
    seen.add(k);
    return true;
  }).sort((x, y) => (x.ts || 0) - (y.ts || 0) || (x.id || 0) - (y.id || 0));
}

export function renderMessageList(msgs) {
  return msgs.map((m, i) => {
    const prev = i > 0 ? msgs[i - 1] : null;
    const showTime = !prev || (m.ts || 0) - (prev.ts || 0) > 300;
    // 多选「选择到这里」：每条消息前挂一条可点击横线（微信式范围连选）。
    // 横线随消息一起渲染，多选时由 CSS 显示；点它 = 从上次点选的那条
    // 连选到这条（含），再点同一条可整段取消。
    const gap = `<div class="sel-gap" data-gap-key="${esc(msgKey(m))}"` +
                ` title="选择到这里"><span>选择到这里</span></div>`;
    return gap + (showTime ? `<div class="m-time-chip">${fmtTs(m.ts)}</div>` : '') + bubble(m);
  }).join('');
}

/** 相邻去重时间 chip：一条 chip 只在它与上一条消息间隔 >300s 时保留。
 *  分批追加/前插后，批次接缝处会渲染出间隔很近的两个 chip。 */
export function dedupeTimeChips(box) {
  let prevTs = null;
  let pendingChip = null;
  [...box.children].forEach(n => {
    if (n.classList.contains('m-time-chip')) { pendingChip = n; return; }
    const ts = Number(n.dataset?.ts || 0);
    if (pendingChip) {
      if (prevTs != null && ts - prevTs <= 300) pendingChip.remove();
      pendingChip = null;
    }
    if (n.classList.contains('m-row')) prevTs = ts;
  });
}

function avaHtml(username, letters) {
  return `<div class="m-ava"><span>${esc(letters)}</span>` + sessionAvatarHtml(state.account, username, state.avaFailed) + `</div>`;
}

function voiceDuration(v) {
  const ms = Number(v && v.durationMs || 0);
  return ms > 0 ? `${(ms / 1000).toFixed(1)} 秒` : '语音';
}

function videoDuration(s) {
  // playlength 是秒（videomsg XML 属性）；0/缺省返回空串（角标不渲染）
  const n = Number(s || 0);
  if (!(n > 0)) return '';
  const mm = Math.floor(n / 60);
  const ss = Math.round(n % 60);
  return `${mm}:${String(ss).padStart(2, '0')}`;
}

/* ── 小黄脸：与导出管线共用 siwx/wx_faces.py 素材表 ──────────────
 * 后端 /api/chat/faces 给名称表、/api/chat/face 给 PNG；
 * 正文/引用/系统消息里的已知 [表情名] 替换为内联图，未知名原样保留。 */
let faceNames = null;
export async function loadFaces() {
  try {
    const d = await fetchJSON('/api/chat/faces');
    faceNames = new Set(d.names || []);
  } catch (e) {
    faceNames = new Set();               // 后端不支持时维持纯文本
  }
}
const FACE_TOKEN_RE = /\[[^\[\]\n]{1,20}\]/g;
function faceFailKey(name) { return 'face:' + name; }
export function faceText(escaped) {
  if (!faceNames || !faceNames.size) return escaped;
  return escaped.replace(FACE_TOKEN_RE, tok => {
    const name = tok.slice(1, -1);
    if (!faceNames.has(name)) return tok;
    const key = faceFailKey(name);
    if (state.mediaFailCache.has(key)) return tok;   // 已 404 的小黄脸回退字面量，重绘不再打请求
    return `<img class="wx-face" alt="${tok}" title="${tok}" loading="lazy"` +
           ` data-face="${esc(name)}" data-fail-key="${esc(key)}"` +
           ` src="/api/chat/face?name=${encodeURIComponent(name)}">`;
  });
}

/** 页面级缓存命中后的图片占位：点击由 #c-msgs 委托重建 <img> 重试 */
function imageRetryHtml(src) {
  return `<span class="m-retry" data-retry-src="${esc(src)}">[原图未下载 · 点此重试]</span>`;
}

/** 复制用的纯文本：正文优先（保留 [表情名] 字面量）；媒体/特殊类型回退可读占位 */
export function messageCopyText(m) {
  if (m.text) return m.text;
  const fallback = {
    image: '[图片]', file: '[文件]', voice: '[语音]', card: '[名片]',
    video: '[视频]', sticker: '[动画表情]', location: '[位置]', call: '[通话]',
    record: '[聊天记录]', channels: '[视频号卡片]',
  }[m.kind];
  return fallback || (m.link && m.link.url) || `[${m.type ?? '消息'}]`;
}

/** 合并转发子项渲染（issue #31）：文本 / 图片 / 嵌套记录分别处理。
 *  图片子项在回查原始消息成功时带 md5+srcLocalId+srcCreateTime，
 *  直接走与普通图片气泡相同的媒体接口；未回查到的保留占位文案。 */
function recordItemHtml(it) {
  const t = it.time || (it.ts ? fmtTs(it.ts) : '');
  const time = t ? `<span class="rt">${esc(t)}</span>` : '';
  const sender = `<span class="rs">${esc(it.sender || '')}</span>`;
  if (it.kind === 'image' && it.md5) {
    const src = `/api/chat/media/image?account=${encodeURIComponent(state.account)}` +
                `&md5=${encodeURIComponent(it.md5)}` +
                (it.bubbleMd5 ? `&bubble_md5=${encodeURIComponent(it.bubbleMd5)}` : '') +
                `&chat=${encodeURIComponent(state.currentChat.username)}` +
                `&local_id=${it.srcLocalId || 0}&ts=${it.srcCreateTime || it.ts || 0}`;
    return `<div class="m-record-item">${sender}` +
           (state.mediaFailCache.has(src)
             ? imageRetryHtml(src)
             : `<img class="m-record-img" loading="lazy" src="${esc(src)}" alt="图片" data-retry="${esc(src)}">`) +
           time + `</div>`;
  }
  if (it.kind === 'video' && it.md5) {
    // 合并转发子项视频：md5 由解析器从原始消息行回填，端点与主消息流同
    const vurl = `/api/chat/media/video?account=${encodeURIComponent(state.account)}` +
                 `&md5=${encodeURIComponent(it.md5)}`;
    const pv = vurl + '&thumb=1';
    const dur = videoDuration(it.video && it.video.duration);
    return `<div class="m-record-item">${sender}` +
           `<div class="m-video" data-vsrc="${esc(vurl)}" tabindex="0" role="button" aria-label="播放视频">` +
           (state.mediaFailCache.has(pv) ? '' :
             `<img class="m-video-poster" loading="lazy" data-video-poster="1" data-fail-key="${esc(pv)}" src="${esc(pv)}" alt="视频">`) +
           `<span class="m-video-play"><svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="M8 5.5v13l11-6.5z" fill="currentColor"/></svg></span>` +
           (dur ? `<span class="m-video-dur">${esc(dur)}</span>` : '') +
           `</div>` + time + `</div>`;
  }
  if (it.kind === 'record' && it.record) {
    return `<div class="m-record-item m-record-nested">${sender}` +
           `<div class="m-record-inner">${recordHtml(it.record)}</div>${time}</div>`;
  }
  const body = it.title || it.text || '';
  return `<div class="m-record-item">${sender}` +
         `<span class="rt-text">${faceText(esc(body))}</span>` + time + `</div>`;
}

/** 合并转发（recordinfo）逐条展开的 HTML。子消息时间：服务端形态是
 *  "YYYY-MM-DD HH:MM" 字符串（item.time），本地形态是 epoch（item.ts）。 */
function recordHtml(rec) {
  const items = (rec && rec.items) || [];
  const rows = items.map(recordItemHtml).join('');
  return `<div class="m-record">` +
    `<div class="m-record-title">${esc((rec && rec.title) || '聊天记录')}</div>` +
    `<div class="m-record-items">${rows || '<div class="m-record-item"><span class="rt">子消息详情未包含在数据中</span></div>'}</div>` +
    `<div class="m-record-count">${(rec && rec.count) || items.length} 条消息</div></div>`;
}

export function bubble(m) {
  if (m.type === 10000 || m.type === 10002) {
    return `<div class="m-row sys" data-key="${esc(msgKey(m))}" data-ts="${m.ts || 0}"><div class="m-bubble">${faceText(esc(m.text))}</div><button class="m-copy">复制</button></div>`;
  }
  const who = m.is_me ? 'me' : '';
  // 本人头像用服务端解析的 owner wxid：账号目录名可能带设备后缀，
  // 直接用 ownerUsername() 剥不干净（微信 4.x 后缀是十六进制段）
  const avaUser = m.is_me ? (state.ownerWxid || ownerUsername())
                          : (m.sender_wxid || state.currentChat.username);
  const ava = `<div class="cell-ava">${avaHtml(avaUser, (m.sender_name || '?').slice(0, 2).toUpperCase())}</div>`;
  const name = (!m.is_me && state.currentChat && state.currentChat.is_group && m.sender_name)
    ? `<div class="m-name">${esc(m.sender_name)}</div>` : '';
  let inner = '';
  if (m.render) {
    inner = SX.renderNodes(m.render);
  } else if (m.kind === 'quote' && m.quote) {
    inner = `<div class="m-quote"><div class="m-quote-n">${esc(m.quote.displayname)}</div>` +
            `<div class="m-quote-t">${faceText(esc(m.quote.content))}</div></div>` + faceText(esc(m.text));
  } else if (m.kind === 'channels' && m.channels) {
    // 视频号卡片：还原客户端可见信息（作者/描述/封面），播放不强求
    const ch = m.channels;
    const dur = ch.duration
      ? `<span class="m-finder-dur">${Math.floor(ch.duration / 60)}:${String(ch.duration % 60).padStart(2, '0')}</span>`
      : '';
    const cover = ch.cover && !state.mediaFailCache.has(ch.cover)
      ? `<div class="m-finder-cover"><img loading="lazy" src="${esc(ch.cover)}" alt="" data-finder="1" data-fail-key="${esc(ch.cover)}"><span class="m-finder-play">▶</span>${dur}</div>`
      : '';
    const desc = ch.desc ? `<div class="m-finder-desc">${esc(ch.desc)}</div>` : '';
    const ava = ch.avatar && !state.mediaFailCache.has(ch.avatar)
      ? `<img class="m-finder-ava" loading="lazy" src="${esc(ch.avatar)}" alt="" data-finder="1" data-fail-key="${esc(ch.avatar)}">` : '';
    const author = ch.nickname
      ? `<div class="m-finder-author">${ava}视频号 · ${esc(ch.nickname)}${ch.mediaCount > 1 ? ` · ${ch.mediaCount} 个视频` : ''}</div>` : '';
    inner = `<div class="m-finder">${cover}<div class="m-finder-body">${desc}${author}</div></div>`;
  } else if (m.record) {
    // 合并转发（appmsg type=19 recordinfo）：与导出 HTML 同口径逐条展开。
    // 此前只显示单行 [聊天记录] 预览（后端还产了 record 字段没人用）。
    inner = recordHtml(m.record);
  } else if (m.kind === 'link' && m.link) {
    // 与 common.js/renderer.js 同一白名单：http(s)/相对/锚点原样；裸域名补 https://；
    // 其余（javascript:、data: 等）丢弃，避免拼接出的伪协议被当可点击链接执行。
    const raw = (m.link.url || '').trim();
    const candidate = /^[\w.-]+\.[a-z]{2,}(?::\d+)?(?:[/?#]|$)/i.test(raw) ? 'https://' + raw : raw;
    const full = window.SX.safeUrl(candidate);
    let host = '';
    try { host = new URL(full).hostname; } catch (e) {}
    // desc（如「"xx"邀请你加入群聊"群名"…」）此前整段丢弃 → 邀请卡只剩标题
    // 没有群名（用户实测反馈）。截断 120 字防长摘要撑爆气泡。
    const ldesc = (m.link.desc || '').trim();
    const descHtml = ldesc ? `<div class="m-link-desc">${esc(ldesc.slice(0, 120))}</div>` : '';
    inner = full
      ? `<div class="m-link"><a href="${esc(full)}" target="_blank" rel="noreferrer">${esc(m.link.title)}</a>` +
        descHtml +
        (host ? `<div class="m-link-host">${esc(host)}</div>` : '') + `</div>`
      : `<div class="m-link">${esc(m.link.title)}${descHtml}</div>`;
  } else if (m.kind === 'voice') {
    const base = `/api/chat/media/voice?account=${encodeURIComponent(state.account)}` +
                 `&chat=${encodeURIComponent(state.currentChat.username)}` +
                 `&local_id=${m.id || 0}&svr_id=${encodeURIComponent(m.platformMessageId || '')}&ts=${m.ts || 0}`;
    const wav = base + '&format=wav';
    const silk = base + '&format=silk';
    inner = `<div class="m-voice"><span>${esc(voiceDuration(m.voice))}</span>` +
            `<audio controls preload="none" src="${wav}"></audio>` +
            `<a href="${silk}" download="voice_${m.id || 'msg'}.silk">下载 SILK</a></div>`;
  } else if (m.kind === 'video') {
    // 4.x 视频明文直存（msg/video/<月>/<md5>.mp4）：缩略图 poster，点击才换成
    // <video>——列表里几十个视频不能一进来就拉流量。本机无文件时 video 端点
    // 404 → error 委托显示"未在本机"占位（从未点开播放/已被微信清理）
    const vurl = `/api/chat/media/video?account=${encodeURIComponent(state.account)}` +
                 `&md5=${encodeURIComponent(m.md5 || '')}`;
    const pv = vurl + '&thumb=1';
    const dur = videoDuration(m.video && m.video.duration);
    inner = `<div class="m-video" data-vsrc="${esc(vurl)}" tabindex="0" role="button" aria-label="播放视频">` +
            (state.mediaFailCache.has(pv) ? '' :
              `<img class="m-video-poster" loading="lazy" data-video-poster="1" data-fail-key="${esc(pv)}" src="${esc(pv)}" alt="视频">`) +
            `<span class="m-video-play"><svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><path d="M8 5.5v13l11-6.5z" fill="currentColor"/></svg></span>` +
            (dur ? `<span class="m-video-dur">${esc(dur)}</span>` : '') +
            `</div>`;
  } else if (m.kind === 'image') {
    // hq=1：本地有 _h 高清原图时直接取高清（issue #34）。此前聊天页按默认
    // 排序取"聊天显示版"（实测中位 38KB vs 高清 437KB），画面发糊；本地
    // 回环无带宽代价，浏览器按气泡宽度缩放显示
    const src = `/api/chat/media/image?account=${encodeURIComponent(state.account)}` +
                (m.md5 ? `&md5=${encodeURIComponent(m.md5)}` : '') +
                (m.bubble_md5 ? `&bubble_md5=${encodeURIComponent(m.bubble_md5)}` : '') +
                `&chat=${encodeURIComponent(state.currentChat.username)}` +
                `&local_id=${m.id || 0}&ts=${m.ts || 0}&hq=1`;
    // 失败重试由捕获级 error 委托接管，重试 URL 放 data-retry（不带 r 参数，
    // imgFallback 会自行拼缓存穿透参数）；点击查看大图由 click 委托处理。
    // 已失败过的 URL 命中页面级缓存：直接渲染占位，重绘不重复打 404。
    inner = state.mediaFailCache.has(src)
      ? imageRetryHtml(src)
      : `<img class="m-img" loading="lazy" src="${src}" alt="图片" data-retry="${esc(src)}">`;
  } else if (m.kind === 'sticker') {
    if (m.sticker && m.sticker.url) {
      // 动画表情：本地 Emoticon 缓存是微信私有封装解不开，走 CDN 直链
      // （/media/sticker 内置腾讯域名白名单；加载失败回退 [动画表情] 文案）
      const ssrc = `/api/chat/media/sticker?account=${encodeURIComponent(state.account)}` +
                   `&md5=${encodeURIComponent(m.md5 || '')}` +
                   `&url=${encodeURIComponent(m.sticker.url)}`;
      inner = state.mediaFailCache.has(ssrc)
        ? '[动画表情]'
        : `<img class="m-img m-sticker" loading="lazy" src="${ssrc}"` +
          ` alt="动画表情" data-sticker="1" data-fail-key="${esc(ssrc)}">`;
    } else {
      inner = '[动画表情]';
    }
  } else {
    inner = faceText(esc(m.text));
  }
  let quoteHtml = '';
  if (m.quote && m.kind !== 'quote') {
    quoteHtml = `<div class="m-quote"><div class="m-quote-n">${esc(m.quote.displayname)}</div>` +
                `<div class="m-quote-t">${esc(m.quote.content)}</div></div>`;
  }
  const selected = state.selectedKeys.has(msgKey(m));
  return `
    <div class="m-row ${who} ${selected ? 'selected' : ''}" data-key="${esc(msgKey(m))}" data-ts="${m.ts || 0}">
      <div class="m-check">✓</div>
      ${ava}
      <div class="cell-body">
        ${name}
        <div class="m-bubble">${quoteHtml}${inner}</div>
        <div class="m-time">${fmtTs(m.ts)}</div>
      </div>
      <button class="m-copy" title="复制这条消息">复制</button>
    </div>`;
}
