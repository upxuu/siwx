/* 朋友圈页纯函数与常量（不碰 DOM，便于脚本化验证与复用）。 */

export const pad = n => String(n).padStart(2, '0');
export const nowSec = () => Math.floor(Date.now() / 1000);

/** 微信式相对时间：刚刚 / N分钟前 / N小时前 / 昨天 HH:mm / M月D日 / YYYY年M月D日 */
export function relTime(ts, now) {
  if (!ts) return '';
  now = now || nowSec();
  const diff = now - ts;
  if (diff < 0) return fullTime(ts);
  if (diff < 60) return '刚刚';
  if (diff < 3600) return `${Math.floor(diff / 60)}分钟前`;
  const d = new Date(ts * 1000), n = new Date(now * 1000);
  if (d.toDateString() === n.toDateString()) return `${Math.floor(diff / 3600)}小时前`;
  const y = new Date(n.getTime());
  y.setDate(y.getDate() - 1);
  if (d.toDateString() === y.toDateString()) return `昨天 ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (d.getFullYear() === n.getFullYear()) return `${d.getMonth() + 1}月${d.getDate()}日`;
  return `${d.getFullYear()}年${d.getMonth() + 1}月${d.getDate()}日`;
}

/** 完整时间（详情弹层 / title 提示用）：与全站 fmtTs 同一份 YYYY-MM-DD HH:MM */
export function fullTime(ts) {
  return window.SX.fmtTs(ts);
}

/** 日历网格（周日起始，固定 6 行 42 格）；ts 为**本地零点**的 unix 秒 */
export function monthCells(year, month) {
  const first = new Date(year, month, 1);
  const start = new Date(year, month, 1 - first.getDay());
  const out = [];
  for (let i = 0; i < 42; i++) {
    const d = new Date(start.getFullYear(), start.getMonth(), start.getDate() + i);
    out.push({
      y: d.getFullYear(), m: d.getMonth(), d: d.getDate(),
      ts: Math.floor(d.getTime() / 1000),
      out: d.getMonth() !== month,
    });
  }
  return out;
}

/** 快捷范围 → {start, end, label}；无效 key 返回 null */
export function rangeFromKey(key, now) {
  now = now || nowSec();
  const d = new Date(now * 1000);
  const midnight = Math.floor(new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime() / 1000);
  const day = 86400;
  if (key === 'all') return { start: null, end: null, label: '全部时间' };
  if (key === 'today') return { start: midnight, end: now, label: '今天' };
  if (key === 'thisyear') {
    return { start: Math.floor(new Date(d.getFullYear(), 0, 1).getTime() / 1000), end: now, label: '今年' };
  }
  const n = Number(key);
  if (!Number.isFinite(n) || n <= 0) return null;
  return { start: midnight - (n - 1) * day, end: now, label: `最近 ${n} 天` };
}

/** 拼音排序器（浏览器 ICU 自带拼音 collation；失败回退默认比较） */
let _collator = null;
export function pinyinCompare(a, b) {
  if (!_collator) {
    try {
      _collator = new Intl.Collator('zh-Hans-CN', { collation: 'pinyin', numeric: true, sensitivity: 'base' });
    } catch (e) {
      _collator = new Intl.Collator('zh-Hans-CN');
    }
  }
  return _collator.compare(a, b);
}

/** 发布者排序：发送量 / 名称拼音 / 最近发布 / 最早发布。同级用拼音兜底，保证稳定 */
export function sortFriends(list, mode) {
  const name = f => f.display || f.username || '';
  const byName = (a, b) => pinyinCompare(name(a), name(b))
    || String(a.username).localeCompare(String(b.username));
  const cmp = {
    'count-desc': (a, b) => (b.count - a.count) || byName(a, b),
    'count-asc': (a, b) => (a.count - b.count) || byName(a, b),
    'name-asc': byName,
    'name-desc': (a, b) => -byName(a, b),
    'recent-desc': (a, b) => ((b.last_ts || 0) - (a.last_ts || 0)) || byName(a, b),
    'oldest-asc': (a, b) => ((a.first_ts || 0) - (b.first_ts || 0)) || byName(a, b),
  }[mode] || ((a, b) => (b.count - a.count) || byName(a, b));
  return list.toSorted(cmp);
}

/** 发布者搜索：昵称 / 备注 / 微信号（大小写不敏感） */
export function matchFriend(f, q) {
  const s = String(q || '').trim().toLowerCase();
  if (!s) return true;
  return `${f.display || ''} ${f.username || ''}`.toLowerCase().includes(s);
}

/** 九宫格列数：1 张大图，2 张 2 列，3 张 3 列，4 张 2×2，其余 3 列 */
export function mediaCols(n) {
  if (n <= 1) return 'sns-media--1';
  if (n === 2) return 'sns-media--2';
  if (n === 3) return 'sns-media--3';
  if (n === 4) return 'sns-media--4';
  return 'sns-media--n';
}

/** 微信/腾讯 CDN 域名后缀：朋友圈 XML 里的媒体一定在这些域上。
 *  默认内置兜底，运行时由 /api/sns/accounts 下发 cdn_hosts 覆盖（单一真源 sns_cdn._CDN_SUFFIXES）。 */
export const DEFAULT_CDN_HOSTS = [
  'qpic.cn', 'qlogo.cn', 'video.qq.com', 'tc.qq.com',
  'weixin.qq.com', 'weixin.com', 'wechat.com', 'gtimg.com',
];
let _cdnHosts = DEFAULT_CDN_HOSTS.slice();

export function setCdnHosts(hosts) {
  if (Array.isArray(hosts) && hosts.length) _cdnHosts = hosts.slice();
}

export function resetCdnHosts() {
  _cdnHosts = DEFAULT_CDN_HOSTS.slice();
}

/** 是否微信 CDN 媒体地址（外链卡片不是媒体，请求只会 400） */
export function isCdnMedia(url) {
  try {
    const h = new URL(String(url), location.origin).hostname.toLowerCase();
    return _cdnHosts.some(s => h === s || h.endsWith('.' + s));
  } catch (e) {
    return false;
  }
}

/** 导出/失败提示里的原因文案（与后端 sns_cdn.fetch_media 的 reason 对齐） */
const REASON_TEXT = {
  'http-404': 'CDN 已无此图',
  'http-403': 'CDN 拒绝访问（token 可能过期）',
  'http-400': 'CDN 拒绝请求（token 可能过期）',
  'http-500': 'CDN 服务端错误',
  'undecodable': '解密后格式异常',
  'not-cdn': '外链不是媒体',
  'network': '网络失败',
  'write-error': '写文件失败',
  'empty-url': '缺少 URL',
  'unknown': '未知原因',
};

export function reasonText(reason) {
  return REASON_TEXT[reason] || reason || '未知原因';
}

export const MEDIA_FAIL_HINT = '微信 CDN 上已经没有这个资源（原图可能被清理或已过期）。'
  + '详细原因见「运行日志」里的 [sns-media] 记录。';

export const QUICK_RANGES = [
  { key: 'all', label: '全部' },
  { key: 'today', label: '今天' },
  { key: '7', label: '最近 7 天' },
  { key: '30', label: '最近 30 天' },
  { key: '90', label: '最近 90 天' },
  { key: '365', label: '最近一年' },
  { key: 'thisyear', label: '今年' },
];

/* 发布者排序 / 导出格式下拉选项（与原 select 的 option 一一对应） */
export const SORT_OPTIONS = [
  { value: 'count-desc', label: '发送量 多 → 少' },
  { value: 'count-asc', label: '发送量 少 → 多' },
  { value: 'name-asc', label: '名称拼音 A → Z' },
  { value: 'name-desc', label: '名称拼音 Z → A' },
  { value: 'recent-desc', label: '最近发布' },
  { value: 'oldest-asc', label: '最早发布' },
];

export const FMT_OPTIONS = [
  { value: 'json', label: 'JSON' },
  { value: 'markdown', label: 'Markdown' },
  { value: 'html', label: 'HTML' },
  { value: 'txt', label: 'TXT' },
];
