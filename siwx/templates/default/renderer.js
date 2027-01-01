
(function() {
  var data = window.CHAT_DATA;
  var messages = data.messages || [];
  var isGroup = !!data.meta.isGroup;
  var members = {};
  (data.members || []).forEach(function(m) { members[m.id] = m; });
  var avatarFiles = data.avatarFiles || {};
  var ownerId = data.meta.ownerId || '';

  var chatBody = document.getElementById('chatBody');
  var container = document.getElementById('msgContainer');
  var filtered = messages;
  var BATCH = 50, MAX_ROWS = 1200;
  var renderStart = 0, renderEnd = 0, isLoading = false;
  var activeKinds = new Set();       // 按 msgKind 细分过滤（解决 49 类型全合并成“链接”）
  var activeSender = '';             // 按发送者 wxid 过滤
  var searchKw = '', fStart = 0, fEnd = 0;
  var searchPos = -1;
  var rendererSyncTypeTags = null;
  var searchTimer = null;
  var gallery = [];
  var lbPos = 0;
  var lbZoomed = false, lbPanX = 0, lbPanY = 0, lbDrag = null;
  var stickBottom = true;
  var timelineCache = null;

  var KIND_ORDER = [
    'text', 'image', 'video', 'voice', 'sticker', 'link', 'file',
    'record', 'channels', 'quote', 'transfer', 'redpacket',
    'card', 'location', 'call', 'system', 'revoke',
  ];
  var KIND_LABELS = {
    text: '文本', image: '图片', video: '视频', voice: '语音', sticker: '表情',
    link: '链接', file: '文件', record: '聊天记录', channels: '视频号',
    quote: '引用', transfer: '转账', redpacket: '红包', card: '名片',
    location: '位置', call: '通话', system: '系统', revoke: '撤回',
  };
  var ICONS = {
    image: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9.5" r="1.5"/><path d="M21 15l-5-5L5 20"/>',
    video: '<rect x="2" y="6" width="14" height="12" rx="2"/><path d="M16 10l6-3v10l-6-3z"/>',
    sticker: '<circle cx="12" cy="12" r="9"/><path d="M8 14s1.5 2 4 2 4-2 4-2M9 9h.01M15 9h.01"/>',
    voice: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3M8 21h8"/>',
    file: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h5"/>',
    link: '<path d="M10 13a5 5 0 0 0 7.07 0l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.07 0l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
    phone: '<path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.8 19.8 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.12 4.18 2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72c.13.96.36 1.9.7 2.81a2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45c.91.34 1.85.57 2.81.7A2 2 0 0 1 22 16.92z"/>',
    pin: '<path d="M21 10c0 7-9 13-9 13S3 17 3 10a9 9 0 1 1 18 0z"/><circle cx="12" cy="10" r="3"/>',
    swap: '<path d="M7 16V4m0 0L3 8m4-4l4 4M17 8v12m0 0l4-4m-4 4l-4-4"/>',
    gift: '<rect x="3" y="8" width="18" height="4" rx="1"/><path d="M12 8v13M5 12v7a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-7M7.5 8a2.5 2.5 0 0 1 0-5C10 3 12 8 12 8s2-5 4.5-5a2.5 2.5 0 0 1 0 5"/>',
    user: '<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>',
    help: '<circle cx="12" cy="12" r="9"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3M12 17h.01"/>',
    close: '<path d="M18 6L6 18M6 6l12 12"/>',
  };
  function svgIco(name, size) {
    var px = size || 18;
    return '<svg width="' + px + '" height="' + px + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + (ICONS[name] || ICONS.help) + '</svg>';
  }
  var PH_META = {
    image: ['image', '图片'], video: ['video', '视频'], sticker: ['sticker', '表情'],
    voice: ['voice', '语音'], file: ['file', '文件'],
  };

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function safeUrl(u) {
    var s = String(u == null ? '' : u).trim();
    if (!s) return '';
    if (/^(https?:|\/(?!\/)|\.\/|\.\.\/|#)/i.test(s)) return s;
    return '';
  }
  function safeMedia(u) {
    var raw = String(u == null ? '' : u).trim();
    if (!raw) return '';
    if (/^data:image\/(png|jpe?g|webp|gif);base64,/i.test(raw)) return raw;
    var s = safeUrl(raw);
    if (s) return s;
    if (/^[a-z][a-z0-9+.-]*:/i.test(raw) || raw.slice(0, 2) === '//') return '';
    return raw;
  }
  function extFromPath(u) {
    var clean = String(u || '').split('?')[0].split('#')[0];
    var m = clean.match(/\.([a-zA-Z0-9]{1,5})$/);
    return m ? '.' + m[1].toLowerCase() : '.jpg';
  }
  function pad2(n) { return String(n).padStart(2, '0'); }
  function fmtDate(ts) {
    var d = new Date(ts * 1000);
    return d.getFullYear() + '年' + (d.getMonth() + 1) + '月' + d.getDate() + '日';
  }
  function fmtTime(ts) {
    var d = new Date(ts * 1000);
    return pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }
  function fmtFull(ts) { return fmtDate(ts) + ' ' + fmtTime(ts); }
  function fmtISO(ts) {
    var d = new Date(ts * 1000);
    return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
  }
  function fmtSize(n) {
    if (!isFinite(n) || n <= 0) return '';
    var units = ['B', 'KB', 'MB', 'GB'], i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return (i === 0 ? n : n.toFixed(1)) + ' ' + units[i];
  }
  function fmtDurSec(s) {
    var n = Number(s || 0);
    if (!isFinite(n) || n <= 0) return '';
    return Math.floor(n / 60) + ':' + pad2(Math.floor(n % 60));
  }
  function avatarColor(id) {
    var h = 0;
    for (var i = 0; i < id.length; i++) h = (h * 31 + id.charCodeAt(i)) & 0x7fffffff;
    return 'c' + (h % 8);
  }
  function avaFile(un) { return avatarFiles[un] || ''; }
  function senderLabel(msg) {
    var mem = members[msg.sender];
    return mem ? mem.name : (msg.senderName || msg.sender || '');
  }

  function xmlDec(s) {
    return s.replace(/&(?:amp|lt|gt|quot|apos|#x?[0-9a-fA-F]+);/g, function(e) {
      var name = e.slice(1, -1);
      if (name === 'amp') return '&';
      if (name === 'lt') return '<';
      if (name === 'gt') return '>';
      if (name === 'quot') return '"';
      if (name === 'apos') return "'";
      var cp = name.charAt(0) === 'x' || name.charAt(0) === 'X'
        ? parseInt(name.slice(1), 16) : parseInt(name.slice(1), 10);
      return cp > 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : e;
    });
  }
  function xmlVal(raw, tag) {
    var m = (raw || '').match(new RegExp('<' + tag + '>(.*?)</' + tag + '>', 's'));
    if (!m) return '';
    return xmlDec(m[1].replace(/<!\[CDATA\[([\s\S]*?)\]\]>/g, '$1').trim());
  }
  function xmlAttr(raw, tag, attr) {
    var m = (raw || '').match(new RegExp('<' + tag + '\\b[^>]*?\\s' + attr + '\\s*=\\s*"([^"]*)"', 's'));
    return m ? xmlDec(m[1]) : '';
  }

  function isRevokeMsg(msg) {
    return Number(msg && msg.type) === 10002;
  }
  function isSysType(t, msg) {
    t = Number(t);
    var rawT = msg && msg.rawLocalType != null ? Number(msg.rawLocalType) : t;
    return t === 10000 || t === 10002 || rawT === 266287972401;
  }
  function isFileMsg(msg) {
    var t = Number(msg.type);
    if (t === 6) return true;
    if (t !== 49) return false;
    var raw = msg.rawContent || '';
    var c = msg.content || '';
    if (msg.record || msg.channels || msg.quote || msg.transfer || msg.redpacket) return false;
    return /^\[文件\]/.test(c) ||
      /<appmsg\b[^>]*\btype\s*=\s*"6"/i.test(raw) ||
      /<type>\s*6\s*<\/type>/.test(raw) ||
      /<fileext>|<totallen>/.test(raw);
  }
  function msgKind(msg) {
    var t = Number(msg.type);
    if (!isFinite(t)) t = 0;
    if (isRevokeMsg(msg)) return 'revoke';
    if (isSysType(t, msg)) return 'system';
    if (t === 1) return 'text';
    if (t === 3) return 'image';
    if (t === 34) return 'voice';
    if (t === 43) return 'video';
    if (t === 47) return 'sticker';
    if (t === 42) return 'card';
    if (t === 48) return 'location';
    if (t === 50) return 'call';
    if (t === 57) return 'quote';
    if (t === 6) return 'file';
    var raw = msg.rawContent || '';
    var c = msg.content || '';
    if (msg.transfer || (/^\[转账(?:-[^\]]+)?\]\s+/.test(c) && raw.indexOf('<wcpayinfo') >= 0)) return 'transfer';
    if (msg.redpacket || (/^\[红包\]/.test(c) && raw.indexOf('<wcpayinfo') >= 0)) return 'redpacket';
    if (msg.record) return 'record';
    if (msg.channels) return 'channels';
    if (msg.quote) return 'quote';
    if (isFileMsg(msg)) return 'file';
    if (t === 49) return 'link';
    if (/^\[位置\]/.test(c)) return 'location';
    return 'text';
  }
  function hasActiveFilter() {
    return activeKinds.size > 0 || !!activeSender || !!fStart || !!fEnd || !!searchKw;
  }

  function tileKey(lat, lng) {
    var z = 15, n = Math.pow(2, z);
    lat = Math.max(-85.05112878, Math.min(85.05112878, parseFloat(lat)));
    lng = Math.max(-180, Math.min(180, parseFloat(lng)));
    if (!isFinite(lat) || !isFinite(lng)) return '';
    var x = Math.max(0, Math.min(n - 1, Math.floor((lng + 180) / 360 * n)));
    var lr = lat * Math.PI / 180;
    var y = Math.max(0, Math.min(n - 1, Math.floor((1 - Math.log(Math.tan(lr) + 1 / Math.cos(lr)) / Math.PI) / 2 * n)));
    return z + '/' + x + '/' + y;
  }
  function voiceTrans(raw) {
    return xmlVal(raw, 'voicetrans') || xmlAttr(raw, 'voicemsg', 'voicetrans');
  }
  function voiceDurLabel(msg) {
    var ms = msg.voice && Number(msg.voice.durationMs);
    if (!ms || !isFinite(ms)) {
      ms = parseInt(xmlAttr(msg.rawContent || '', 'voicemsg', 'voicelength'), 10);
    }
    return (isFinite(ms) && ms > 0) ? (ms / 1000).toFixed(1) + ' 秒' : '';
  }
  function videoDurLabel(msg) {
    var sec = msg.video && Number(msg.video.duration);
    if (!sec || !isFinite(sec)) {
      sec = parseInt(xmlAttr(msg.rawContent || '', 'videomsg', 'playlength'), 10);
    }
    return fmtDurSec(sec);
  }

  var FACES = window.WX_FACES || {};
  var MAPS = window.WX_MAPS || {};
  var mediaEnabled = window.MEDIA_EXPORT ? window.MEDIA_EXPORT.enabled !== false : null;

  function phReason(kind) {
    if (kind === 'video') return mediaEnabled === false ? '本次导出未包含媒体' : '视频文件缺失或已被微信清理';
    if (kind === 'sticker') return mediaEnabled === false ? '本次导出未包含媒体' : '表情源不可用';
    if (kind === 'file') return mediaEnabled === false ? '本次导出未包含附件' : '附件文件缺失或未导出';
    if (mediaEnabled === false) return '本次导出未包含媒体文件';
    if (kind === 'image') return '源文件缺失或解密失败';
    if (kind === 'voice') return '语音文件缺失';
    return '未包含在导出中';
  }
  function phCard(kind) {
    var meta = PH_META[kind] || ['help', '媒体'];
    return '<div class="ph-card"><div class="ph-icon">' + svgIco(meta[0], 17) + '</div>' +
           '<div class="ph-body"><div class="ph-label">' + meta[1] + '</div>' +
           '<div class="ph-reason">' + esc(phReason(kind)) + '</div></div></div>';
  }

  function markKwText(raw) {
    var s = String(raw == null ? '' : raw);
    if (!searchKw || !s) return esc(s);
    var kw = searchKw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    var re = new RegExp(kw, 'gi');
    var out = '', last = 0, m;
    while ((m = re.exec(s))) {
      if (!m[0].length) { re.lastIndex++; continue; }
      if (m.index > last) out += esc(s.slice(last, m.index));
      out += '<mark>' + esc(m[0]) + '</mark>';
      last = m.index + m[0].length;
    }
    return out + esc(s.slice(last));
  }
  function markKw(h) {
    // 兼容已传 esc() 后文本的调用方：反转义回原文再安全高亮，避免撕裂 HTML 实体
    return markKwText(xmlDec(String(h == null ? '' : h)));
  }
  function fmtText(s) {
    var str = String(s == null ? '' : s);
    var out = '', last = 0, m;
    var re = /\[[^\[\]\n]{1,20}\]/g;
    while ((m = re.exec(str))) {
      if (m.index > last) out += markKwText(str.slice(last, m.index));
      var tok = m[0];
      var u = FACES[tok];
      out += u ? '<img class="wx-face" alt="' + esc(tok) + '" title="' + esc(tok) + '" src="' + u + '">' : markKwText(tok);
      last = m.index + tok.length;
    }
    if (last < str.length) out += markKwText(str.slice(last));
    return out;
  }

  // 消息分组：同发送者、同一天、间隔 ≤5 分钟
  function isContRow(i) {
    if (i <= 0) return false;
    var m = filtered[i], p = filtered[i - 1];
    if (isSysType(m.type, m) || isSysType(p.type, p)) return false;
    if (m.sender !== p.sender || !!m.isSend !== !!p.isSend) return false;
    if (fmtDate(m.timestamp) !== fmtDate(p.timestamp)) return false;
    return m.timestamp >= p.timestamp && m.timestamp - p.timestamp <= 300;
  }

  function isBareContent(msg, kind) {
    if (kind === 'quote') return false;
    if (kind === 'image' || kind === 'video' || kind === 'sticker' ||
        kind === 'link' || kind === 'file' || kind === 'record' ||
        kind === 'channels' || kind === 'transfer' || kind === 'redpacket' ||
        kind === 'card' || kind === 'location' || kind === 'call') {
      return !msg.quote;
    }
    return false;
  }

  function rowHTML(i) {
    var msg = filtered[i];
    var prev = i > 0 ? filtered[i - 1] : null;
    var next = i < filtered.length - 1 ? filtered[i + 1] : null;
    var html = '';
    if (i === 0 || i === renderStart ||
        (prev && fmtDate(msg.timestamp) !== fmtDate(prev.timestamp))) {
      html += '<div class="date-divider" data-date="' + fmtISO(msg.timestamp) + '">' +
              '<span title="点击打开时间轴">' + fmtDate(msg.timestamp) + '</span></div>';
    }
    var kind = msgKind(msg);
    if (kind === 'system' || kind === 'revoke') {
      var sc = msg.content || '';
      if (kind === 'revoke' && sc.indexOf('<') === 0) {
        sc = xmlVal(sc, 'replacemsg') || sc.replace(/<[^>]+>/g, '');
      }
      html += '<div class="system-msg" data-idx="' + i + '"><span>' + fmtText(sc) + '</span></div>';
      return html;
    }
    var name = senderLabel(msg);
    var avaRel = safeMedia(avaFile(msg.sender));
    var colorCls = avatarColor(String(msg.sender == null ? '' : msg.sender));
    var cont = isContRow(i);
    var contNext = next !== null && !isSysType(next.type, next) && isContRow(i + 1);
    var bare = isBareContent(msg, kind) && !(kind === 'voice' && voiceTrans(msg.rawContent || ''));

    html += '<div class="msg-row' + (cont ? ' cont' : '') + (msg.isSend ? ' sent' : '') + '" data-idx="' + i + '">';
    html += '<div class="msg-avatar ' + (cont ? 'ghost' : colorCls) + '">';
    if (!cont) {
      if (avaRel) html += '<img src="' + esc(avaRel) + '" data-ava-fallback="' + esc(name.charAt(0)) + '" alt="">';
      else html += esc(name.charAt(0));
    }
    html += '</div>';
    html += '<div class="msg-bubble">';
    if (isGroup && !msg.isSend && !cont && name) {
      html += '<div class="msg-sender" data-filter-sender="' + esc(msg.sender || '') + '" title="点击只看 TA 的消息">' + esc(name) + '</div>';
    }
    html += '<div class="bubble-body' + (bare ? ' is-bare' : '') + '" title="' + fmtFull(msg.timestamp) + '">';
    if (msg.quote) {
      var qSender = msg.quote.sender || msg.quote.displayname || '';
      var qTs = msg.quote.ts || 0;
      html += '<div class="msg-quote" data-quote-ts="' + esc(qTs) + '" data-quote-text="' + esc((msg.quote.content || '').slice(0, 40)) + '" title="点击尝试定位原消息">' +
              '<div class="qn">' + markKw(esc(qSender)) +
              (qTs ? '<span class="qt">' + fmtDate(qTs) + '</span>' : '') + '</div>' +
              '<div class="msg-quote-t">' + fmtText(msg.quote.content || '') + '</div></div>';
    }
    html += renderContent(msg, i, kind);
    html += '</div>';
    if (!contNext) {
      html += '<div class="msg-time" title="' + fmtFull(msg.timestamp) + '">' + fmtTime(msg.timestamp) + '</div>';
    }
    html += '</div>';
    html += '<div class="msg-actions">';
    html += '<button type="button" class="msg-act-btn" data-copy-idx="' + i + '" title="复制消息文本">复制</button>';
    if (hasActiveFilter()) {
      html += '<button type="button" class="msg-act-btn" data-ctx-idx="' + i + '" title="清除筛选并定位到前后上下文">上下文</button>';
    }
    html += '</div></div>';
    return html;
  }

  function renderFileCard(msg, mp) {
    var raw = msg.rawContent || '';
    var flk = msg.link || {};
    var ftitle = flk.title || xmlVal(raw, 'title') || (msg.content || '').replace(/^\[文件\]\s*/, '') || '附件文件';
    var flen = parseInt(xmlVal(raw, 'totallen'), 10);
    var fext = xmlVal(raw, 'fileext');
    var finfo = '';
    if (isFinite(flen) && flen > 0) finfo = (fext ? fext.toUpperCase() + ' · ' : '') + fmtSize(flen);
    else if (fext) finfo = fext.toUpperCase();
    var sub = mp
      ? (finfo ? finfo + ' · 点击打开' : '点击打开附件')
      : (finfo || '附件文件');
    var miss = mp ? '' : '<div class="wx-card-miss">' + esc(phReason('file')) + '</div>';
    var fextBadge = fext ? '<span class="wx-file-ext">' + esc(fext.slice(0, 4).toUpperCase()) + '</span>' : '';
    var card = '<div class="wx-card"><div class="wx-card-left">' + svgIco('file', 18) + fextBadge + '</div><div class="wx-card-right">' +
      '<div class="wx-card-title">' + markKw(esc(ftitle)) + '</div>' +
      '<div class="wx-card-sub">' + esc(sub) + '</div>' + miss + '</div></div>';
    if (mp) {
      return '<a class="wx-card-link" href="' + esc(encodeURI(mp).replace(/#/g, '%23')) + '" target="_blank" rel="noopener">' + card + '</a>';
    }
    return card;
  }

  function renderContent(msg, i, kind) {
    var content = msg.content || '';
    var raw = msg.rawContent || '';
    var mp = msg.mediaPath ? safeMedia(msg.mediaPath) : '';

    if (mp) {
      var p = esc(mp);
      if (kind === 'image') {
        return '<img class="msg-image" src="' + p + '" loading="lazy" data-lb-idx="' + i + '" data-ts="' + esc(msg.timestamp) + '" onerror="window.__imgErr(this)" alt="图片">';
      }
      if (kind === 'video') {
        var poster = msg.videoPoster ? safeMedia(msg.videoPoster) : '';
        var vdur = videoDurLabel(msg);
        return '<div class="msg-video-wrap"><video class="msg-video" controls preload="metadata" src="' + p + '"' +
          (poster ? ' poster="' + esc(poster) + '"' : '') + '></video>' +
          (vdur ? '<span class="msg-video-dur">' + esc(vdur) + '</span>' : '') + '</div>';
      }
      if (kind === 'sticker') {
        return '<img class="msg-emoji" src="' + p + '" loading="lazy" data-lb-idx="' + i + '" onerror="window.__stickerErr(this)" alt="表情">';
      }
      if (kind === 'voice') {
        var vt2 = voiceTrans(raw);
        var d2 = voiceDurLabel(msg);
        return '<div class="msg-voice">' +
          (d2 ? '<span class="msg-voice-dur">' + esc(d2) + '</span>' : '') +
          '<audio controls preload="metadata" src="' + p + '"></audio></div>' +
          (vt2 ? '<div class="msg-vtrans">' + fmtText(vt2) + '</div>' : '');
      }
      if (kind === 'file') return renderFileCard(msg, mp);
      return '<div class="bubble-text">' + (fmtText(content) || '<em style="opacity:.5">无内容</em>') + '</div>';
    }

    if (kind === 'image') return phCard('image');
    if (kind === 'video') return phCard('video');
    if (kind === 'file') return renderFileCard(msg, '');
    if (kind === 'sticker') {
      var cdn = safeMedia(xmlAttr(raw, 'emoji', 'cdnurl'));
      if (cdn) return '<img class="msg-emoji" src="' + esc(cdn) + '" loading="lazy" data-lb-idx="' + i + '" onerror="window.__stickerErr(this)" alt="表情">';
      return phCard('sticker');
    }
    if (kind === 'voice') {
      var vt = voiceTrans(raw);
      return phCard('voice') + (vt ? '<div class="msg-vtrans">' + fmtText(vt) + '</div>' : '');
    }
    if (kind === 'call') {
      var cm = msg.call || {};
      var vKind = cm.kind || (xmlVal(raw, 'calltype') === '2' ? '视频通话' : '语音通话');
      var vSub = cm.text || content.replace(/^\[(?:通话|语音通话|视频通话)\]\s*/, '');
      if (!vSub) {
        var vDur = cm.duration != null ? Number(cm.duration) : parseInt(xmlVal(raw, 'duration'), 10);
        vSub = (!isNaN(vDur) && vDur > 0) ? ('通话时长 ' + Math.floor(vDur / 60) + '分' + (vDur % 60) + '秒') : '通话';
      }
      return '<div class="wx-card"><div class="wx-card-left">' + svgIco('phone', 17) + '</div><div class="wx-card-right">' +
        '<div class="wx-card-title">' + esc(vKind) + '</div><div class="wx-card-sub">' + markKw(esc(vSub)) + '</div></div></div>';
    }
    if (kind === 'location') {
      var lat = xmlAttr(raw, 'location', 'x'), lng = xmlAttr(raw, 'location', 'y');
      var poi = xmlAttr(raw, 'location', 'poiname') || xmlAttr(raw, 'location', 'label') ||
                content.replace(/^\[位置\]\s*/, '');
      var addr = xmlAttr(raw, 'location', 'label');
      var mapUrl = (lat && lng) ? safeMedia(MAPS[tileKey(lat, lng)] || '') : '';
      var lCard = '<div class="wx-card wx-card-pin' + (mapUrl ? ' wx-card-mapleft' : '') + '"><div class="wx-card-left">' +
        (mapUrl ? '<img class="wx-map" src="' + esc(mapUrl) + '" alt="位置缩略图">' : svgIco('pin', 18)) +
        '</div><div class="wx-card-right"><div class="wx-card-title">' + markKw(esc(poi || '位置')) +
        '</div><div class="wx-card-sub">' + markKw(esc(addr && addr !== poi ? addr : '点击查看地图')) + '</div></div></div>';
      var lHref = '';
      var vLat = parseFloat(lat), vLng = parseFloat(lng);
      if (lat && lng && isFinite(vLat) && isFinite(vLng)) {
        var mv = 'coord:' + vLat + ',' + vLng + ';title:' + (poi || addr || '位置') + ';addr:' + (addr || '');
        lHref = 'https://apis.map.qq.com/uri/v1/marker?marker=' + encodeURIComponent(mv) + '&referer=SIWX';
      } else if (poi) {
        lHref = 'https://apis.map.qq.com/uri/v1/search?keyword=' + encodeURIComponent(poi) + '&referer=SIWX';
      }
      return lHref ? '<a class="wx-card-link" href="' + esc(lHref) + '" target="_blank" rel="noopener">' + lCard + '</a>' : lCard;
    }
    if (kind === 'transfer') {
      var tr = msg.transfer || {};
      var trTitle = tr.feeDesc || xmlVal(raw, 'feedesc') || content.replace(/^\[转账(?:-[^\]]+)?\]\s+/, '') || '微信转账';
      var trSubParts = ['微信转账' + (tr.statusLabel ? ' · ' + tr.statusLabel : '')];
      var trMemo = tr.memo || xmlVal(raw, 'pay_memo');
      if (trMemo) trSubParts.push(trMemo);
      if (tr.directionNote) trSubParts.push(tr.directionNote);
      return '<div class="wx-card wx-transfer"><div class="wx-card-left">' + svgIco('swap', 18) + '</div><div class="wx-card-right">' +
        '<div class="wx-card-title">' + markKw(esc(trTitle)) + '</div>' +
        '<div class="wx-card-sub">' + markKw(esc(trSubParts.join(' · '))) + '</div></div></div>';
    }
    if (kind === 'redpacket') {
      var rp = msg.redpacket || {};
      var rpFee = rp.feeDesc || xmlVal(raw, 'feedesc');
      var rpTitle = rp.senderTitle || xmlVal(raw, 'sendertitle') || content;
      var rpSub = '微信红包' + (rpFee ? ' · ' + rpFee : '');
      return '<div class="wx-card wx-redpacket"><div class="wx-card-left">' + svgIco('gift', 18) + '</div><div class="wx-card-right">' +
        '<div class="wx-card-title">' + markKw(esc(rpTitle)) + '</div>' +
        '<div class="wx-card-sub">' + markKw(esc(rpSub)) + '</div></div></div>';
    }
    if (kind === 'record') return renderRecord(msg.record, i);
    if (kind === 'channels') return renderFinder(msg.channels);
    if (kind === 'quote') return '<div class="bubble-text">' + (fmtText(content) || '<em style="opacity:.5">引用</em>') + '</div>';
    if (kind === 'link') {
      var lk = msg.link || {};
      var title = lk.title || xmlVal(raw, 'title') || content;
      var url = lk.url || xmlVal(raw, 'url');
      var des = lk.desc || xmlVal(raw, 'des');
      var card = '<div class="wx-card"><div class="wx-card-left">' + svgIco('link', 17) + '</div><div class="wx-card-right">' +
        '<div class="wx-card-title">' + markKw(esc(title)) + '</div>' +
        (des ? '<div class="wx-card-sub">' + markKw(esc(des.substring(0, 120))) + '</div>' : '') +
        '</div></div>';
      var href = safeUrl(url);
      return href ? '<a class="wx-card-link" href="' + esc(href) + '" target="_blank" rel="noopener">' + card + '</a>' : card;
    }
    if (kind === 'card') {
      var cd = msg.card || {};
      var cnick = cd.nickname || xmlVal(raw, 'nickname') || xmlAttr(raw, 'msg', 'nickname') ||
                  content.replace(/^\[名片\]\s*/, '') || '个人名片';
      var csub = [];
      if (cd.alias) csub.push('微信号 ' + cd.alias);
      var cprov = ((cd.province || xmlVal(raw, 'province') || xmlAttr(raw, 'msg', 'province')) + ' ' +
                   (cd.city || xmlVal(raw, 'city') || xmlAttr(raw, 'msg', 'city'))).trim();
      if (cprov) csub.push(cprov);
      var csign = cd.sign || xmlVal(raw, 'desc') || xmlVal(raw, 'sign') ||
                  xmlAttr(raw, 'msg', 'desc') || xmlAttr(raw, 'msg', 'sign');
      if (csign) csub.push(csign.length > 40 ? csign.substring(0, 40) + '…' : csign);
      return '<div class="wx-card"><div class="wx-card-left">' + svgIco('user', 18) + '</div><div class="wx-card-right">' +
        '<div class="wx-card-title">' + markKw(esc(cnick)) + '</div>' +
        '<div class="wx-card-sub">' + markKw(esc(csub.join(' · ') || '个人名片')) + '</div></div></div>';
    }
    if (!content) return '<em style="opacity:.5">无内容</em>';
    return '<div class="bubble-text">' + fmtText(content) + '</div>';
  }

  function recordItemTime(it) {
    if (it.time) return it.time;
    if (it.ts) return fmtDate(it.ts) + ' ' + fmtTime(it.ts);
    return '';
  }
  function renderRecord(rec, msgIdx) {
    var items = (rec && rec.items) || [];
    var h = '<div class="msg-record"><div class="msg-record-title">' + markKw(esc((rec && rec.title) || '聊天记录')) + '</div>';
    h += '<div class="msg-record-items">';
    items.forEach(function(it) {
      var t = recordItemTime(it);
      var rt = t ? '<span class="rt">' + esc(t) + '</span>' : '';
      var rs = '<span class="rs">' + markKw(esc(it.sender || '')) + '</span>';
      if (it.kind === 'image' && it.mediaFile && safeMedia(it.mediaFile)) {
        var rsrc = safeMedia(it.mediaFile);
        h += '<div class="msg-record-item">' + rs +
          '<div class="rt-text"><img class="msg-record-img" src="' + esc(rsrc) + '" alt="图片" loading="lazy" data-lb-src="' + esc(rsrc) + '" data-lb-label="' + esc((it.sender || '') + (t ? ' · ' + t : '')) + '"></div>' + rt + '</div>';
      } else if (it.kind === 'video' && it.mediaFile && safeMedia(it.mediaFile)) {
        var rposter = it.videoPoster ? safeMedia(it.videoPoster) : '';
        h += '<div class="msg-record-item">' + rs +
          '<div class="rt-text"><video class="msg-video msg-record-video" controls preload="metadata" src="' + esc(safeMedia(it.mediaFile)) + '"' +
          (rposter ? ' poster="' + esc(rposter) + '"' : '') + '></video></div>' + rt + '</div>';
      } else if (it.kind === 'voice' && it.mediaFile && safeMedia(it.mediaFile)) {
        h += '<div class="msg-record-item">' + rs +
          '<div class="rt-text"><audio controls preload="metadata" src="' + esc(safeMedia(it.mediaFile)) + '"></audio></div>' + rt + '</div>';
      } else if (it.kind === 'sticker' && it.mediaFile && safeMedia(it.mediaFile)) {
        h += '<div class="msg-record-item">' + rs +
          '<div class="rt-text"><img class="msg-emoji" loading="lazy" src="' + esc(safeMedia(it.mediaFile)) + '" alt="表情"></div>' + rt + '</div>';
      } else if (it.kind === 'record' && it.record) {
        h += '<div class="msg-record-item msg-record-nested">' + rs + renderRecord(it.record, msgIdx) + rt + '</div>';
      } else {
        h += '<div class="msg-record-item">' + rs + '<span class="rt-text">' + fmtText(it.title || it.text || '') + '</span>' + rt + '</div>';
      }
    });
    if (!items.length) h += '<div class="msg-record-item"><span class="rt-text" style="color:var(--muted)">子消息详情未包含在导出数据中</span></div>';
    var recCount = Number(rec && rec.count);
    if (!isFinite(recCount)) recCount = items.length;
    h += '</div><div class="msg-record-count">' + esc(recCount) + ' 条消息</div></div>';
    return h;
  }

  function renderFinder(ch) {
    var dur = fmtDurSec(ch.duration);
    var durHtml = dur ? '<span class="finder-dur">' + esc(dur) + '</span>' : '';
    var coverSrc = ch.cover ? safeMedia(ch.cover) : '';
    var cover = coverSrc ? '<div class="finder-cover">' +
      '<img loading="lazy" src="' + esc(coverSrc) + '" alt="" onerror="this.parentNode.style.display=\'none\'">' +
      '<span class="finder-play">▶</span>' + durHtml + '</div>' : '';
    var avaSrc = ch.avatar ? safeMedia(ch.avatar) : '';
    var ava = avaSrc ? '<img class="finder-ava" loading="lazy" src="' + esc(avaSrc) + '" alt="" onerror="this.style.display=\'none\'">' : '';
    var mc = Number(ch.mediaCount);
    var nick = (ch.nickname && String(ch.nickname).trim().toLowerCase() !== 'null') ? ch.nickname : '';
    var author = nick ? '<div class="finder-author">' + ava + '视频号 · ' + markKw(esc(nick)) +
      ((isFinite(mc) && mc > 1) ? ' · ' + esc(mc) + ' 个视频' : '') + (dur && !coverSrc ? ' · ' + esc(dur) : '') + '</div>' : '';
    var dtxt = (ch.desc && String(ch.desc).trim().toLowerCase() !== 'null') ? ch.desc : '';
    var desc = dtxt ? '<div class="finder-desc">' + markKw(esc(dtxt)) + '</div>' : '';
    return '<div class="finder-card">' + cover + '<div class="finder-body">' + desc + author + '</div></div>';
  }

  // ── 窗口式渲染引擎 ──
  function showLoading() { document.getElementById('loadingIndicator').style.display = 'block'; }
  function hideLoading() { document.getElementById('loadingIndicator').style.display = 'none'; }
  function syncFabState() {
    var atTop = chatBody.scrollTop <= 40 && renderStart <= 0;
    var atBottom = (chatBody.scrollHeight - chatBody.scrollTop - chatBody.clientHeight <= 40) && renderEnd >= filtered.length;
    document.getElementById('fabTop').classList.toggle('is-dim', atTop);
    document.getElementById('fabLatest').classList.toggle('is-dim', atBottom);
  }
  function renderWindow(start, end) {
    renderStart = start; renderEnd = end;
    var html = '';
    for (var i = start; i < end; i++) html += rowHTML(i);
    container.innerHTML = html;
    hideLoading();
    syncFabState();
  }
  function scrollBottom() { chatBody.scrollTop = chatBody.scrollHeight; syncFabState(); }

  function appendBatch(done) {
    if (isLoading || renderEnd >= filtered.length) { hideLoading(); if (done) done(); return; }
    isLoading = true; showLoading();
    setTimeout(function() {
      var end2 = Math.min(renderEnd + BATCH, filtered.length);
      var html = '';
      for (var i = renderEnd; i < end2; i++) html += rowHTML(i);
      container.insertAdjacentHTML('beforeend', html);
      renderEnd = end2; isLoading = false;
      trimTop(); hideLoading(); syncFabState();
      if (done) done();
    }, 0);
  }
  function prependBatch(done) {
    if (isLoading || renderStart <= 0) { if (done) done(); return; }
    isLoading = true;
    setTimeout(function() {
      var start2 = Math.max(0, renderStart - BATCH);
      var html = '';
      for (var i = start2; i < renderStart; i++) html += rowHTML(i);
      var oldFirst = container.firstElementChild;
      var before = chatBody.scrollTop, hBefore = chatBody.scrollHeight;
      container.insertAdjacentHTML('afterbegin', html);
      if (oldFirst && oldFirst.classList.contains('date-divider') &&
          oldFirst.dataset.date === fmtISO(filtered[renderStart - 1].timestamp)) {
        oldFirst.remove();
      }
      renderStart = start2;
      chatBody.scrollTop = before + (chatBody.scrollHeight - hBefore);
      isLoading = false; trimBottom(); syncFabState();
      if (done) done();
    }, 0);
  }
  function trimTop() {
    while (renderEnd - renderStart > MAX_ROWS && container.firstElementChild) {
      while (container.firstElementChild) {
        var el = container.firstElementChild;
        var counted = el.dataset.idx != null;
        el.remove();
        if (counted) { renderStart++; break; }
      }
    }
  }
  function trimBottom() {
    while (renderEnd - renderStart > MAX_ROWS && container.lastElementChild) {
      var el = container.lastElementChild;
      var counted = el.dataset.idx != null;
      el.remove();
      if (counted) renderEnd--;
    }
  }

  function renderAll() {
    searchPos = -1;
    buildGallery();
    if (!filtered.length) {
      container.innerHTML = '<div class="no-result">没有匹配的消息</div>';
      hideLoading(); syncFabState(); syncSearchCount();
      return;
    }
    if (hasActiveFilter()) {
      stickBottom = false;
      renderWindow(0, Math.min(BATCH, filtered.length));
      chatBody.scrollTop = 0;
    } else {
      stickBottom = true;
      renderWindow(Math.max(0, filtered.length - BATCH), filtered.length);
      scrollBottom();
    }
    syncSearchCount();
  }

  chatBody.addEventListener('scroll', function() {
    if (chatBody.scrollTop < 500 && renderStart > 0) prependBatch();
    if (chatBody.scrollTop + chatBody.clientHeight >= chatBody.scrollHeight - 600) appendBatch();
    stickBottom = chatBody.scrollTop + chatBody.clientHeight >= chatBody.scrollHeight - 40;
    syncFabState();
  });
  document.addEventListener('load', function(e) {
    if (!stickBottom || !e.target || e.target.tagName !== 'IMG') return;
    if (!e.target.closest || !e.target.closest('#chatBody')) return;
    scrollBottom();
  }, true);

  // ── 灯箱（含合并转发子图、修复双击放大被 click 误关、支持拖拽平移）──
  function collectRecordImgs(rec, out) {
    if (!rec || !rec.items) return;
    rec.items.forEach(function(it) {
      if (it.kind === 'image' && it.mediaFile) {
        var rs = safeMedia(it.mediaFile);
        if (rs) out.push({src: rs, label: (it.sender || '') + (recordItemTime(it) ? ' · ' + recordItemTime(it) : ''), name: 'siwx_record_' + (it.ts || Date.now()) + extFromPath(rs)});
      } else if (it.kind === 'record' && it.record) {
        collectRecordImgs(it.record, out);
      }
    });
  }
  function buildGallery() {
    gallery.length = 0;
    for (var i = 0; i < filtered.length; i++) {
      var m = filtered[i], src = null, kind = '';
      var mt = Number(m.type);
      if (mt === 3 && m.mediaPath) { src = safeMedia(m.mediaPath); kind = 'image'; }
      else if (mt === 47) {
        src = safeMedia(m.mediaPath) || safeMedia(xmlAttr(m.rawContent || '', 'emoji', 'cdnurl'));
        if (src) kind = 'sticker';
      }
      if (src) {
        var nm = senderLabel(m);
        gallery.push({
          idx: i, src: src,
          label: (nm ? nm + ' · ' : '') + fmtFull(m.timestamp),
          name: 'siwx_' + kind + '_' + m.timestamp + extFromPath(src),
        });
      }
      if (m.record) {
        var recImgs = [];
        collectRecordImgs(m.record, recImgs);
        recImgs.forEach(function(r) { gallery.push({idx: -1, src: r.src, label: r.label, name: r.name}); });
      }
    }
  }
  function applyLbTransform() {
    var img = document.getElementById('lightboxImg');
    img.classList.toggle('lb-zoom', lbZoomed);
    img.style.transform = lbZoomed
      ? 'translate(' + lbPanX + 'px,' + lbPanY + 'px) scale(1.9)'
      : '';
  }
  function resetLbZoom() {
    lbZoomed = false; lbPanX = 0; lbPanY = 0; lbDrag = null;
    applyLbTransform();
  }
  window.__lbAt = function(i) {
    for (var g = 0; g < gallery.length; g++) {
      if (gallery[g].idx === i) { showLb(g); return; }
    }
  };
  function openLbBySrc(src, label) {
    for (var g = 0; g < gallery.length; g++) {
      if (gallery[g].src === src) { showLb(g); return; }
    }
    gallery.push({idx: -1, src: src, label: label || '', name: 'siwx_image' + extFromPath(src)});
    showLb(gallery.length - 1);
  }
  function showLb(pos) {
    if (!gallery.length) return;
    lbPos = (pos + gallery.length) % gallery.length;
    var it = gallery[lbPos];
    var src = safeMedia(it.src);
    var img = document.getElementById('lightboxImg');
    var dl = document.getElementById('lbDownload');
    resetLbZoom();
    if (src) {
      img.src = src;
      dl.href = src;
      dl.setAttribute('download', it.name);
      dl.style.display = '';
    } else {
      img.removeAttribute('src'); dl.removeAttribute('href'); dl.removeAttribute('download'); dl.style.display = 'none';
    }
    document.getElementById('lbCounter').textContent = (lbPos + 1) + ' / ' + gallery.length;
    document.getElementById('lbCaption').textContent = it.label;
    var one = gallery.length <= 1;
    document.getElementById('lbPrev').style.display = one ? 'none' : '';
    document.getElementById('lbNext').style.display = one ? 'none' : '';
    document.getElementById('lightbox').classList.add('active');
  }
  function hideLb() {
    resetLbZoom();
    document.getElementById('lightbox').classList.remove('active');
    document.getElementById('lightboxImg').src = '';
  }
  var lightbox = document.getElementById('lightbox');
  var lbImg = document.getElementById('lightboxImg');
  document.getElementById('lbPrev').addEventListener('click', function() { showLb(lbPos - 1); });
  document.getElementById('lbNext').addEventListener('click', function() { showLb(lbPos + 1); });
  document.getElementById('lbClose').addEventListener('click', hideLb);
  document.getElementById('lbZoomBtn').addEventListener('click', function() {
    lbZoomed = !lbZoomed;
    if (!lbZoomed) { lbPanX = 0; lbPanY = 0; }
    applyLbTransform();
  });
  // 仅点黑色背景才关闭，点图片本体不再误关（修复双击放大失效）
  lightbox.addEventListener('click', function(e) {
    if (e.target === lightbox) hideLb();
  });
  lbImg.addEventListener('dblclick', function(e) {
    e.preventDefault();
    lbZoomed = !lbZoomed;
    if (!lbZoomed) { lbPanX = 0; lbPanY = 0; }
    applyLbTransform();
  });
  lbImg.addEventListener('pointerdown', function(e) {
    if (!lbZoomed) return;
    lbDrag = {x: e.clientX - lbPanX, y: e.clientY - lbPanY};
    lbImg.classList.add('dragging');
    lbImg.setPointerCapture(e.pointerId);
  });
  lbImg.addEventListener('pointermove', function(e) {
    if (!lbDrag) return;
    lbPanX = e.clientX - lbDrag.x;
    lbPanY = e.clientY - lbDrag.y;
    applyLbTransform();
  });
  lbImg.addEventListener('pointerup', function() { lbDrag = null; lbImg.classList.remove('dragging'); });
  lbImg.addEventListener('pointercancel', function() { lbDrag = null; lbImg.classList.remove('dragging'); });

  window.__imgErr = function(img) {
    console.warn('[img-err]', img.getAttribute('src'), 'ts=' + (img.getAttribute('data-ts') || ''));
    replaceWithPh(img, 'image');
  };
  window.__stickerErr = function(img) {
    console.warn('[sticker-err]', img.getAttribute('src'));
    replaceWithPh(img, 'sticker');
  };
  function replaceWithPh(img, kind) {
    var tmp = document.createElement('div');
    tmp.innerHTML = phCard(kind);
    img.replaceWith(tmp.firstChild);
  }
  document.addEventListener('error', function(ev) {
    var img = ev.target;
    if (!img || img.tagName !== 'IMG' || img.dataset.avaFallback === undefined) return;
    img.parentElement.textContent = img.dataset.avaFallback;
  }, true);

  // ── 全字段搜索文本收集 ──
  function collectRecordText(rec, parts) {
    if (!rec) return;
    if (rec.title) parts.push(rec.title);
    (rec.items || []).forEach(function(it) {
      if (it.sender) parts.push(it.sender);
      if (it.title) parts.push(it.title);
      if (it.text) parts.push(it.text);
      if (it.record) collectRecordText(it.record, parts);
    });
  }
  function searchBlob(m) {
    var parts = [m.content || '', senderLabel(m)];
    var raw = m.rawContent || '';
    if (m.link) {
      parts.push(m.link.title || '', m.link.desc || '', m.link.url || '');
    }
    if (m.quote) parts.push(m.quote.sender || '', m.quote.content || '');
    if (m.record) collectRecordText(m.record, parts);
    if (m.channels) parts.push(m.channels.nickname || '', m.channels.desc || '');
    if (m.transfer) parts.push(m.transfer.feeDesc || '', m.transfer.statusLabel || '', m.transfer.memo || '', m.transfer.directionNote || '');
    if (m.redpacket) parts.push(m.redpacket.senderTitle || '', m.redpacket.feeDesc || '');
    if (m.card) parts.push(m.card.nickname || '', m.card.alias || '', m.card.sign || '');
    if (Number(m.type) === 48) parts.push(xmlAttr(raw, 'location', 'poiname'), xmlAttr(raw, 'location', 'label'));
    if (Number(m.type) === 34) parts.push(voiceTrans(raw));
    if (Number(m.type) === 49) parts.push(xmlVal(raw, 'des'), xmlVal(raw, 'title'));
    return parts.join('\n').toLowerCase();
  }

  function applyFilter() {
    var kw = searchKw ? searchKw.toLowerCase() : '';
    filtered = messages.filter(function(m) {
      if (activeKinds.size > 0 && !activeKinds.has(msgKind(m))) return false;
      if (activeSender && m.sender !== activeSender) return false;
      if (fStart && m.timestamp < fStart) return false;
      if (fEnd && m.timestamp > fEnd) return false;
      if (kw && searchBlob(m).indexOf(kw) < 0) return false;
      return true;
    });
    renderAll();
    syncChips();
  }

  function syncSearchCount() {
    var el = document.getElementById('searchCount');
    if (!searchKw) { el.textContent = ''; return; }
    if (!filtered.length) { el.textContent = '0 / 0'; return; }
    el.textContent = (searchPos >= 0 ? (searchPos + 1) + ' / ' : '') + filtered.length + ' 条';
  }

  function syncChips() {
    var box = document.getElementById('filterChips');
    var chips = [];
    activeKinds.forEach(function(k) {
      chips.push({label: '类型: ' + (KIND_LABELS[k] || k), fn: function() {
        activeKinds.delete(k);
        if (rendererSyncTypeTags) rendererSyncTypeTags();
        applyFilter();
      }});
    });
    if (activeSender) {
      var sn = (members[activeSender] && members[activeSender].name) || activeSender;
      chips.push({label: '发送者: ' + sn, fn: function() {
        activeSender = '';
        var sel = document.getElementById('fSender');
        if (sel) sel.value = '';
        applyFilter();
      }});
    }
    if (fStart || fEnd) {
      chips.push({label: '日期: ' + (fStart ? fmtDate(fStart) : '…') + ' ~ ' + (fEnd ? fmtDate(fEnd) : '…'), fn: function() {
        document.getElementById('fStart').value = '';
        document.getElementById('fEnd').value = '';
        fStart = fEnd = 0;
        applyFilter();
      }});
    }
    if (searchKw && !document.getElementById('searchBar').classList.contains('active')) {
      chips.push({label: '搜索: ' + searchKw, fn: function() {
        document.getElementById('searchInput').value = '';
        searchKw = '';
        applyFilter();
      }});
    }
    if (!chips.length) { box.className = 'filter-chips'; box.innerHTML = ''; return; }
    var html = '';
    chips.forEach(function(c, i) {
      html += '<span class="chip"><span class="chip-label">' + esc(c.label) + '</span>' +
              '<button type="button" class="chip-x" data-chip="' + i + '" title="移除该条件" aria-label="移除该条件">' + svgIco('close', 11) + '</button></span>';
    });
    if (chips.length > 1) html += '<button type="button" class="chip-clear-all" id="clearAllChips">清除全部</button>';
    box.innerHTML = html;
    box.className = 'filter-chips active';
    box.querySelectorAll('.chip-x').forEach(function(btn) {
      btn.addEventListener('click', function() { chips[Number(btn.dataset.chip)].fn(); });
    });
    var clr = document.getElementById('clearAllChips');
    if (clr) clr.addEventListener('click', resetAllFilters);
  }

  function resetAllFilters() {
    activeKinds.clear();
    activeSender = '';
    fStart = fEnd = 0;
    searchKw = '';
    document.getElementById('fStart').value = '';
    document.getElementById('fEnd').value = '';
    document.getElementById('searchInput').value = '';
    var sel = document.getElementById('fSender');
    if (sel) sel.value = '';
    if (rendererSyncTypeTags) rendererSyncTypeTags();
    applyFilter();
  }

  // ── 媒体缺失汇总条（含文件消息；排除有 CDN 回退的动画表情）──
  function renderMediaBanner() {
    var counts = {};
    messages.forEach(function(m) {
      var k = msgKind(m);
      if (!PH_META[k] || m.mediaPath) return;
      if (k === 'sticker' && safeMedia(xmlAttr(m.rawContent || '', 'emoji', 'cdnurl'))) return;
      counts[k] = (counts[k] || 0) + 1;
    });
    var box = document.getElementById('mediaBanner');
    var kinds = Object.keys(counts);
    if (!kinds.length) { box.style.display = 'none'; return; }
    var html = '<div class="mb-items"><span class="mb-title">部分媒体/附件未包含在导出中：</span>';
    kinds.sort(function(a, b) { return counts[b] - counts[a]; }).forEach(function(k) {
      html += '<button type="button" class="mb-chip" data-kind="' + esc(k) + '">' +
              esc(PH_META[k][1]) + ' ' + esc(counts[k]) + ' 条' +
              '<span class="mb-reason">(' + esc(phReason(k)) + ')</span></button>';
    });
    html += '</div><button type="button" class="mb-close" title="收起" aria-label="收起提示">' + svgIco('close', 13) + '</button>';
    box.innerHTML = html;
    box.style.display = 'flex';
    box.querySelectorAll('.mb-chip').forEach(function(chip) {
      chip.addEventListener('click', function() {
        activeKinds.clear();
        activeKinds.add(chip.dataset.kind);
        if (rendererSyncTypeTags) rendererSyncTypeTags();
        applyFilter();
      });
    });
    box.querySelector('.mb-close').addEventListener('click', function() { box.style.display = 'none'; });
  }

  // ── 统计面板（对齐控制台：概览 4 卡 + 时间跨度 + 类型分布 + 活跃成员）──
  function renderStats() {
    var kinds = {}, byDay = {}, byHour = new Array(24).fill(0), bySender = {};
    var sent = 0, recv = 0;
    messages.forEach(function(m) {
      var k = msgKind(m);
      kinds[k] = (kinds[k] || 0) + 1;
      if (k !== 'system' && k !== 'revoke') {
        if (m.isSend) sent++; else recv++;
        var sk = m.sender || '';
        if (sk) bySender[sk] = (bySender[sk] || 0) + 1;
      }
      var day = fmtISO(m.timestamp);
      byDay[day] = (byDay[day] || 0) + 1;
      var hr = new Date(m.timestamp * 1000).getHours();
      if (hr >= 0 && hr < 24) byHour[hr]++;
    });
    var days = Object.keys(byDay);
    var busiestDay = '-', busiestDayCount = 0;
    days.forEach(function(d) { if (byDay[d] > busiestDayCount) { busiestDay = d; busiestDayCount = byDay[d]; } });
    var busiestHour = 0, busiestHourCount = 0;
    byHour.forEach(function(c, h) { if (c > busiestHourCount) { busiestHour = h; busiestHourCount = c; } });
    var range = data.meta.dateRange || {};

    var html = '<div class="stats-grid">' +
      '<div class="stat-card"><div class="stat-num">' + esc(messages.length) + '</div><div class="stat-label">总消息</div></div>' +
      '<div class="stat-card"><div class="stat-num">' + esc(sent) + '</div><div class="stat-label">我发送</div></div>' +
      '<div class="stat-card"><div class="stat-num">' + esc(recv) + '</div><div class="stat-label">对方/成员</div></div>' +
      '<div class="stat-card"><div class="stat-num">' + esc(days.length) + '</div><div class="stat-label">活跃天数</div></div></div>';

    html += '<div class="stat-section"><div class="stat-title">时间跨度</div><div class="stat-meta-list">' +
      '<div>' + esc(range.start ? fmtFull(range.start) : '—') + ' — ' + esc(range.end ? fmtFull(range.end) : '—') + '</div>' +
      '<div>最活跃日期：' + esc(busiestDay) + '（' + busiestDayCount + ' 条）</div>' +
      '<div>最活跃时段：' + pad2(busiestHour) + ':00 左右（' + busiestHourCount + ' 条）</div></div></div>';

    html += '<div class="stat-section"><div class="stat-title">类型分布（点击筛选）</div><div class="stats-grid">';
    Object.keys(kinds).sort(function(a, b) { return kinds[b] - kinds[a]; }).forEach(function(k) {
      html += '<div class="stat-card clickable" data-kind="' + esc(k) + '" title="点击筛选该类型">' +
              '<div class="stat-num">' + esc(kinds[k]) + '</div><div class="stat-label">' + esc(KIND_LABELS[k] || k) + '</div></div>';
    });
    html += '</div></div>';

    var topSenders = Object.keys(bySender).sort(function(a, b) { return bySender[b] - bySender[a]; }).slice(0, 6);
    if (topSenders.length > 1) {
      html += '<div class="stat-section"><div class="stat-title">发言排行（点击只看 TA）</div>';
      topSenders.forEach(function(id) {
        var nm = (members[id] && members[id].name) || id;
        html += '<button type="button" class="stat-rank-row" data-sender="' + esc(id) + '"><span>' + esc(nm) + '</span><b>' + bySender[id] + ' 条</b></button>';
      });
      html += '</div>';
    }

    var body = document.getElementById('statsBody');
    body.innerHTML = html;
    body.querySelectorAll('.stat-card.clickable').forEach(function(card) {
      card.addEventListener('click', function() {
        activeKinds.clear();
        activeKinds.add(card.dataset.kind);
        if (rendererSyncTypeTags) rendererSyncTypeTags();
        applyFilter();
        document.getElementById('statsPanel').close();
      });
    });
    body.querySelectorAll('.stat-rank-row').forEach(function(btn) {
      btn.addEventListener('click', function() {
        activeSender = btn.dataset.sender || '';
        var sel = document.getElementById('fSender');
        if (sel) sel.value = activeSender;
        applyFilter();
        document.getElementById('statsPanel').close();
      });
    });
  }

  // ── 筛选弹窗（细分子类型 + 发送者 + 时间范围）──
  function renderTypeFilters() {
    var counts = {};
    messages.forEach(function(m) {
      var k = msgKind(m);
      counts[k] = (counts[k] || 0) + 1;
    });
    var box = document.getElementById('typeFilters');
    var html = '<button type="button" class="type-tag active" data-kind="all">全部</button>';
    KIND_ORDER.forEach(function(k) {
      if (!counts[k]) return;
      html += '<button type="button" class="type-tag" data-kind="' + k + '">' + esc(KIND_LABELS[k] || k) +
              ' <span class="tag-count">' + esc(counts[k]) + '</span></button>';
    });
    box.innerHTML = html;
    function syncTypeTags() {
      box.querySelectorAll('.type-tag').forEach(function(t) {
        t.classList.toggle('active', t.dataset.kind === 'all'
          ? activeKinds.size === 0 : activeKinds.has(t.dataset.kind));
      });
    }
    box.querySelectorAll('.type-tag').forEach(function(tag) {
      tag.addEventListener('click', function() {
        var k = tag.dataset.kind;
        if (k === 'all') activeKinds.clear();
        else if (activeKinds.has(k)) activeKinds.delete(k);
        else activeKinds.add(k);
        syncTypeTags();
        applyFilter();
      });
    });
    rendererSyncTypeTags = syncTypeTags;

    // 发送者下拉
    var sel = document.getElementById('fSender');
    var wrap = document.getElementById('senderFilterWrap');
    var senderIds = Object.keys(members);
    if (senderIds.length <= 1) {
      wrap.style.display = 'none';
    } else {
      sel.innerHTML = '<option value="">全部成员（' + senderIds.length + '）</option>' +
        senderIds.map(function(id) {
          return '<option value="' + esc(id) + '">' + esc(members[id].name || id) + '</option>';
        }).join('');
    }
  }

  // ── 时间轴（按月份→日期聚合，显示每日消息数）──
  function buildTimeline() {
    if (timelineCache) return timelineCache;
    var months = {};
    messages.forEach(function(m) {
      var iso = fmtISO(m.timestamp);
      var ym = iso.slice(0, 7);
      if (!months[ym]) months[ym] = {count: 0, days: {}};
      months[ym].count++;
      months[ym].days[iso] = (months[ym].days[iso] || 0) + 1;
    });
    timelineCache = months;
    return months;
  }
  function renderTimeline(openYm) {
    var months = buildTimeline();
    var keys = Object.keys(months).sort().reverse();
    var list = document.getElementById('tlList');
    if (!keys.length) { list.innerHTML = '<div class="loading">暂无消息</div>'; return; }
    list.innerHTML = keys.map(function(ym, idx) {
      var open = openYm ? (ym === openYm) : (idx === 0);
      var dayKeys = Object.keys(months[ym].days).sort();
      var daysHtml = dayKeys.map(function(d) {
        return '<button type="button" class="tl-day" data-day="' + d + '" title="' + d + ' · ' + months[ym].days[d] + ' 条">' +
               d.slice(8) + '日<b>' + months[ym].days[d] + '</b></button>';
      }).join('');
      return '<section class="tl-month' + (open ? ' open' : '') + '">' +
        '<button type="button" class="tl-month-btn"><span class="tl-dot"></span>' +
        '<span class="tl-month-label">' + ym + '</span>' +
        '<span class="tl-count">' + months[ym].count + '</span>' +
        '<span class="tl-chevron">›</span></button>' +
        '<div class="tl-days">' + daysHtml + '</div></section>';
    }).join('');
    list.querySelectorAll('.tl-month-btn').forEach(function(btn) {
      btn.addEventListener('click', function() { btn.parentElement.classList.toggle('open'); });
    });
    list.querySelectorAll('.tl-day').forEach(function(btn) {
      btn.addEventListener('click', function() {
        jumpToDate(btn.dataset.day);
        document.getElementById('datePop').classList.remove('active');
      });
    });
  }

  // ── 弹窗 / 主题 / 搜索 / 快捷键 ──
  document.getElementById('statsToggle').addEventListener('click', function() {
    document.getElementById('statsPanel').showModal();
  });
  document.getElementById('filterToggle').addEventListener('click', function() {
    document.getElementById('filterPanel').showModal();
  });
  ['statsPanel', 'filterPanel'].forEach(function(id) {
    var dlg = document.getElementById(id);
    dlg.addEventListener('click', function(e) { if (e.target === dlg) dlg.close(); });
  });
  document.querySelectorAll('.modal-close').forEach(function(btn) {
    btn.addEventListener('click', function() { document.getElementById(btn.dataset.close).close(); });
  });

  var ICON_MOON = '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>';
  var ICON_SUN = '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M6.3 17.7l-1.4 1.4M19.1 4.9l-1.4 1.4"/></svg>';
  var themeBtn = document.getElementById('themeToggle');
  function syncThemeIcon() {
    var dark = document.documentElement.dataset.theme === 'dark';
    themeBtn.innerHTML = dark ? ICON_SUN : ICON_MOON;
    var tc = document.querySelector('meta[name="theme-color"]');
    if (tc) tc.content = dark ? '#111310' : '#fafaf8';
  }
  syncThemeIcon();
  themeBtn.addEventListener('click', function() {
    var next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem('siwx-theme', next); } catch (e) {}
    syncThemeIcon();
  });

  function openSearchBar() {
    var bar = document.getElementById('searchBar');
    bar.classList.add('active');
    document.getElementById('searchToggle').classList.add('is-active');
    var input = document.getElementById('searchInput');
    input.focus(); input.select();
    syncChips();
  }
  function closeSearchBar() {
    clearTimeout(searchTimer);
    searchTimer = null;
    var bar = document.getElementById('searchBar');
    bar.classList.remove('active');
    document.getElementById('searchToggle').classList.remove('is-active');
    if (searchKw) {
      document.getElementById('searchInput').value = '';
      searchKw = '';
      applyFilter();
    } else syncChips();
    syncSearchCount();
  }
  document.getElementById('searchToggle').addEventListener('click', function() {
    if (document.getElementById('searchBar').classList.contains('active')) closeSearchBar();
    else openSearchBar();
  });
  document.getElementById('searchClose').addEventListener('click', closeSearchBar);
  document.getElementById('searchInput').addEventListener('input', function() {
    var v = this.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(function() {
      searchKw = v;
      applyFilter();
    }, 220);
  });

  function ensureRendered(idx, cb) {
    if (idx >= renderStart && idx < renderEnd) { cb(); return; }
    stickBottom = false;
    var start = Math.max(0, Math.min(idx - 10, Math.max(0, filtered.length - BATCH)));
    renderWindow(start, Math.min(start + BATCH, filtered.length));
    cb();
  }
  function flashRow(idx) {
    ensureRendered(idx, function() {
      var el = container.querySelector('[data-idx="' + idx + '"]');
      if (!el) return;
      el.scrollIntoView({block: 'center'});
      if (el.classList.contains('msg-row')) {
        el.classList.remove('flash');
        void el.offsetWidth;
        el.classList.add('flash');
        setTimeout(function() { el.classList.remove('flash'); }, 1600);
      }
    });
  }
  function jumpSearch(dir) {
    if (!searchKw || !filtered.length) return;
    searchPos = (searchPos + dir + filtered.length) % filtered.length;
    syncSearchCount();
    flashRow(searchPos);
  }
  document.getElementById('searchPrev').addEventListener('click', function() { jumpSearch(-1); });
  document.getElementById('searchNext').addEventListener('click', function() { jumpSearch(1); });
  document.getElementById('searchInput').addEventListener('keydown', function(e) {
    if (e.key === 'Enter') { e.preventDefault(); jumpSearch(e.shiftKey ? -1 : 1); }
    else if (e.key === 'Escape') { e.preventDefault(); closeSearchBar(); }
  });

  // 全局快捷键：Ctrl/Cmd+F 搜索、Esc 关闭弹层、灯箱方向键
  document.addEventListener('keydown', function(ev) {
    if (lightbox.classList.contains('active')) {
      if (ev.key === 'Escape') hideLb();
      else if (ev.key === 'ArrowLeft') showLb(lbPos - 1);
      else if (ev.key === 'ArrowRight') showLb(lbPos + 1);
      return;
    }
    if ((ev.ctrlKey || ev.metaKey) && !ev.altKey && (ev.key === 'f' || ev.key === 'F')) {
      if (!document.querySelector('dialog[open]')) {
        ev.preventDefault();
        openSearchBar();
      }
      return;
    }
    if (ev.key === 'Escape') {
      var dp = document.getElementById('datePop');
      if (dp.classList.contains('active')) { dp.classList.remove('active'); return; }
      if (document.getElementById('searchBar').classList.contains('active')) { closeSearchBar(); }
    }
  });

  // 筛选弹窗 Apply（自动关闭）/ Reset
  document.getElementById('fApply').addEventListener('click', function() {
    var s = document.getElementById('fStart').value;
    var e = document.getElementById('fEnd').value;
    fStart = s ? new Date(s + 'T00:00:00').getTime() / 1000 : 0;
    fEnd = e ? new Date(e + 'T23:59:59').getTime() / 1000 : 0;
    if (fStart && fEnd && fStart > fEnd) {
      var tmp = fStart; fStart = fEnd; fEnd = tmp;
      document.getElementById('fStart').value = e;
      document.getElementById('fEnd').value = s;
    }
    var sel = document.getElementById('fSender');
    activeSender = sel ? sel.value : '';
    applyFilter();
    document.getElementById('filterPanel').close();
  });
  document.getElementById('fReset').addEventListener('click', function() {
    resetAllFilters();
  });

  // 悬浮导航 + 时间轴开关
  function goLatest() {
    stickBottom = true;
    renderWindow(Math.max(0, filtered.length - BATCH), filtered.length);
    scrollBottom();
  }
  function goEarliest() {
    stickBottom = false;
    renderWindow(0, Math.min(BATCH, filtered.length));
    chatBody.scrollTop = 0; syncFabState();
  }
  function firstIndexOnOrAfter(ts) {
    var lo = 0, hi = filtered.length;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (filtered[mid].timestamp < ts) lo = mid + 1; else hi = mid;
    }
    return lo;
  }
  function jumpToDate(str) {
    if (!str || !filtered.length) return;
    var ts = new Date(str + 'T00:00:00').getTime() / 1000;
    var i = firstIndexOnOrAfter(ts);
    if (i >= filtered.length) { goLatest(); return; }
    stickBottom = false;
    renderWindow(Math.max(0, i), Math.min(i + BATCH, filtered.length));
    chatBody.scrollTop = 0; syncFabState();
  }
  document.getElementById('fabLatest').addEventListener('click', goLatest);
  document.getElementById('fabTop').addEventListener('click', goEarliest);
  var datePop = document.getElementById('datePop');
  document.getElementById('fabDate').addEventListener('click', function(e) {
    e.stopPropagation();
    if (datePop.classList.toggle('active')) {
      renderTimeline();
    }
  });
  document.getElementById('tlClose').addEventListener('click', function() { datePop.classList.remove('active'); });
  document.addEventListener('click', function(e) {
    if (datePop.classList.contains('active') && !datePop.contains(e.target) && !e.target.closest('#fabDate') && !e.target.closest('.date-divider')) {
      datePop.classList.remove('active');
    }
  });

  // ── 消息区事件委托：灯箱 / 复制 / 定位上下文 / 点引用跳转 / 点群昵称筛选 / 点吸顶日期 ──
  function copyToClipboard(text, btn) {
    function done() {
      var orig = btn.textContent;
      btn.textContent = '已复制';
      btn.classList.add('copied');
      setTimeout(function() { btn.textContent = orig; btn.classList.remove('copied'); }, 1000);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, fallback);
    } else fallback();
    function fallback() {
      var ta = document.createElement('textarea');
      ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); done(); } catch (e) {}
      ta.remove();
    }
  }
  function copyTextOf(msg) {
    if (msg.content) return msg.content;
    return '[' + (KIND_LABELS[msgKind(msg)] || '消息') + ']';
  }
  container.addEventListener('click', function(e) {
    var d = e.target.closest ? e.target.closest('.date-divider') : null;
    if (d && d.dataset.date) {
      renderTimeline(d.dataset.date.slice(0, 7));
      datePop.classList.add('active');
      return;
    }
    var lbIdx = e.target.closest ? e.target.closest('[data-lb-idx]') : null;
    if (lbIdx) { window.__lbAt(Number(lbIdx.dataset.lbIdx)); return; }
    var lbSrc = e.target.closest ? e.target.closest('[data-lb-src]') : null;
    if (lbSrc) { openLbBySrc(lbSrc.dataset.lbSrc, lbSrc.dataset.lbLabel || ''); return; }
    var cpBtn = e.target.closest ? e.target.closest('[data-copy-idx]') : null;
    if (cpBtn) {
      var cm = filtered[Number(cpBtn.dataset.copyIdx)];
      if (cm) copyToClipboard(copyTextOf(cm), cpBtn);
      return;
    }
    var ctxBtn = e.target.closest ? e.target.closest('[data-ctx-idx]') : null;
    if (ctxBtn) {
      var targetMsg = filtered[Number(ctxBtn.dataset.ctxIdx)];
      if (!targetMsg) return;
      var origIdx = messages.indexOf(targetMsg);
      resetAllFilters();
      if (origIdx >= 0) flashRow(origIdx);
      return;
    }
    var sFilter = e.target.closest ? e.target.closest('[data-filter-sender]') : null;
    if (sFilter && sFilter.dataset.filterSender) {
      activeSender = sFilter.dataset.filterSender;
      var sel = document.getElementById('fSender');
      if (sel) sel.value = activeSender;
      applyFilter();
      return;
    }
    var qBox = e.target.closest ? e.target.closest('.msg-quote') : null;
    if (qBox) {
      var qts = Number(qBox.dataset.quoteTs || 0);
      var qtx = (qBox.dataset.quoteText || '').trim();
      var found = -1;
      if (qts) {
        for (var qi = 0; qi < filtered.length; qi++) {
          if (filtered[qi].timestamp === qts) { found = qi; break; }
        }
      }
      if (found < 0 && qtx) {
        for (var qj = 0; qj < filtered.length; qj++) {
          if ((filtered[qj].content || '').indexOf(qtx) >= 0) { found = qj; break; }
        }
      }
      if (found >= 0) flashRow(found);
    }
  });

  // 初始化
  document.getElementById('chatTitle').textContent = data.meta.sessionName;
  document.title = data.meta.sessionName + ' · 聊天记录';
  var range = data.meta.dateRange || {};
  document.getElementById('chatMeta').textContent =
    data.meta.messageCount + ' 条消息 · ' + fmtDate(range.start) + ' - ' + fmtDate(range.end);
  var headerAva = document.getElementById('headerAva');
  var ownAva = avaFile(data.meta.sessionId) || avaFile(ownerId);
  var ownAvaSrc = ownAva ? safeMedia(ownAva) : '';
  if (ownAvaSrc) headerAva.innerHTML = '<img src="' + esc(ownAvaSrc) + '" alt="">';
  else headerAva.textContent = (data.meta.sessionName || '?').charAt(0);
  renderStats();
  renderTypeFilters();
  renderMediaBanner();
  renderAll();
})();
