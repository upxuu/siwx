"""HTML 导出模板 —— 数据驱动交互式查看器（参考 CipherTalk 风格）。

把消息数据嵌入 window.CHAT_DATA，JS 端渲染：
统计面板 / 类型筛选 / 日期范围 / 搜索 / 日期跳转 / 明暗主题 / 灯箱。
支持所有消息类型的微信风格渲染。

模板可替换框架：模板 = 模板包目录（manifest.json + head.html +
renderer.js），head.html 承载样式与页面骨架，renderer.js 承载渲染与
交互；数据契约（window.CHAT_DATA / WX_FACES / WX_MAPS / MSG_COUNT /
CHAT_TITLE）由本模块统一注入，模板不负责 JSON 拼装。解析顺序：
<SIWX_ROOT>/templates/<name>（用户自定义）→ siwx/templates/<name>（内置）。
"""
import functools
import json
import re
from datetime import datetime
from pathlib import Path

_BUILTIN_TEMPLATES = Path(__file__).parent / "templates"
_TEMPLATE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def user_templates_root() -> Path:
    """用户自定义模板根目录（<SIWX_ROOT>/templates/，同名覆盖内置）。"""
    from siwx import paths
    return paths.templates_root()


class TemplatePackage:
    """一个模板包：head.html（样式+骨架）+ renderer.js（渲染器）。"""

    def __init__(self, root: Path):
        mf = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        self.root = root
        self.name = mf.get("name") or root.name
        self.label = mf.get("label") or self.name
        self.version = mf.get("version") or ""
        self.head = (root / "head.html").read_text(encoding="utf-8")
        self.renderer = (root / "renderer.js").read_text(encoding="utf-8")


@functools.lru_cache(maxsize=8)
def _load_template_cached(name: str, user_root: str) -> TemplatePackage:
    # user_root 进缓存键：SIWX_ROOT 变化（测试/多实例）时失效缓存
    # 模板名来自 API 参数：严格白名单 + resolve 后必须仍在模板根内，
    # 防 ../ 路径穿越读取任意目录的 manifest.json/head.html/renderer.js。
    if (not isinstance(name, str) or not _TEMPLATE_NAME_RE.fullmatch(name)
            or name in (".", "..")):
        raise RuntimeError(f"非法模板名: {name!r}")
    for base in (Path(user_root), _BUILTIN_TEMPLATES):
        try:
            base_res = base.resolve()
            root = base_res / name
            root_res = root.resolve()
            root_res.relative_to(base_res)
        except (OSError, ValueError):
            continue
        if root_res == base_res:
            continue
        if (root_res / "manifest.json").is_file():
            return TemplatePackage(root_res)
    raise RuntimeError(
        f"HTML 模板不存在: {name}（内置可用: "
        f"{', '.join(p.name for p in _BUILTIN_TEMPLATES.iterdir() if p.is_dir())}）")


def get_template(name: str | None = None) -> TemplatePackage:
    name = name or "default"
    return _load_template_cached(name, str(user_templates_root()))


def list_templates() -> list:
    """可用模板（同名用户模板优先），供 UI 下拉与 CLI 列举。"""
    out, seen = [], set()
    for base, builtin in ((user_templates_root(), False),
                          (_BUILTIN_TEMPLATES, True)):
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            if not d.is_dir() or d.name in seen:
                continue
            mf = d / "manifest.json"
            if not mf.is_file():
                continue
            try:
                info = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            seen.add(d.name)
            out.append({"name": d.name,
                        "label": info.get("label") or d.name,
                        "version": info.get("version") or "",
                        "builtin": builtin})
    return out


def _fmt_time(ts):
    return datetime.fromtimestamp(ts or 0).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_date(ts):
    return datetime.fromtimestamp(ts or 0).strftime("%Y年%m月%d日")


def _msg_entry(m):
    """单条消息 → CHAT_DATA entry（build_chat_data 与流式写出共用）。"""
    entry = {
        "timestamp": m["createTime"],
        "sender": m["senderUsername"],
        "senderName": m["senderDisplayName"],
        "type": m["localType"],
        "content": m["content"],
        "rawContent": m["rawContent"][:8000],
        "isSend": m["isSend"],
    }
    if m.get("rawLocalType") is not None:
        entry["rawLocalType"] = m["rawLocalType"]
    if m.get("originSource") is not None:
        entry["originSource"] = m["originSource"]
    if m.get("mediaFile"):
        entry["mediaPath"] = m["mediaFile"]
    if m.get("videoPoster"):
        # 视频海报（<md5>_thumb.jpg）：缺了 <video> 自出首帧，属可选增强
        entry["videoPoster"] = m["videoPoster"]
    if m.get("quote"):
        entry["quote"] = {"sender": m["quote"]["displayname"],
                          "content": m["quote"]["content"],
                          "ts": m["quote"].get("ts") or 0}
    if m.get("link"):
        link_entry = {"title": m["link"]["title"],
                      "url": m["link"]["url"] or ""}
        if m["link"].get("desc"):
            link_entry["desc"] = m["link"]["desc"]
        entry["link"] = link_entry
    if m.get("video") and m["video"].get("duration"):
        entry["video"] = {"duration": m["video"]["duration"]}
    if m.get("voice") and m["voice"].get("durationMs"):
        entry["voice"] = {"durationMs": m["voice"]["durationMs"]}
    # D5 导出侧：合并转发（appmsg type=19 recordinfo）逐条结构，
    # 由 export_stream.parse_quote_or_link 预解析（全量原文，不受截断影响）
    if m.get("record"):
        entry["record"] = m["record"]
    # 视频号卡片（appmsg type=51 finderFeed）：作者/描述/封面/时长，
    # 与聊天页同口径；cover/avatar 是腾讯 CDN 公网直链，过期裂图不碍文字
    if m.get("channels"):
        entry["channels"] = m["channels"]
    if m.get("transfer"):
        entry["transfer"] = m["transfer"]
    if m.get("redpacket"):
        entry["redpacket"] = m["redpacket"]
    if m.get("call"):
        entry["call"] = m["call"]
    if m.get("card"):
        entry["card"] = m["card"]
    return entry


def build_chat_data(session, msgs, avatar_map):
    """把内部消息格式转为 CHAT_DATA 嵌入格式。"""
    members_map = {}
    members = []
    for m in msgs:
        un = m["senderUsername"]
        if un and un not in members_map:
            name = m["senderDisplayName"] or un
            members_map[un] = name
            members.append({"id": un, "name": name,
                            "avatar": avatar_map.get(un, "")})

    messages = [_msg_entry(m) for m in msgs]

    is_group = session.get("isGroup", False)
    return {
        "meta": {
            "sessionId": session["wxid"],
            "sessionName": session["displayName"],
            "isGroup": is_group,
            "exportTime": int(datetime.now().timestamp() * 1000),
            "messageCount": len(messages),
            "dateRange": {"start": session["firstTimestamp"],
                          "end": session["lastTimestamp"]},
            "ownerId": session.get("ownerId", ""),
        },
        "members": members,
        "avatarFiles": avatar_map,
        "messages": messages,
    }


def _export_time_ms(exported_at: str | None = None) -> int:
    if exported_at:
        try:
            return int(datetime.fromisoformat(exported_at).timestamp() * 1000)
        except ValueError:
            pass  # 非 ISO 时间串时回退到当前时间戳
    return int(datetime.now().timestamp() * 1000)


def _meta_dict(session, message_count, exported_at: str | None = None):
    is_group = session.get("isGroup", False)
    return {
        "sessionId": session["wxid"],
        "sessionName": session["displayName"],
        "isGroup": is_group,
        "exportTime": _export_time_ms(exported_at),
        "messageCount": message_count,
        "dateRange": {"start": session["firstTimestamp"],
                      "end": session["lastTimestamp"]},
        "ownerId": session.get("ownerId", ""),
    }


def stream_html_head(f, session, members, avatar_map, template=None,
                     exported_at: str | None = None):
    """流式渲染（P1 修复）：写 HTML 头 + CHAT_DATA 前缀。

    此前 _write_html_streaming 把全部消息 accumulate 成 lines 再一次性
    render_html，3 万条会话内存翻倍 + 单个巨型字符串，与"万条不 OOM"
    目标矛盾。现在消息体边消费边写文件句柄，内存 O(1)（除成员表）。
    约定：head 之后用 stream_html_msg 逐条写、stream_html_tail 收尾。
    """
    tpl = get_template(template)
    head_obj = {"meta": _meta_dict(session, session.get("messageCount", 0),
                                   exported_at=exported_at),
                "members": members, "avatarFiles": avatar_map}
    head = _script_safe_json(head_obj)
    # 去掉结尾 }，拼 ,"messages":[ —— 与 IncrementalJSONWriter 同手法
    f.write(tpl.head)
    f.write(f"\n<script>window.CHAT_DATA = {head[:-1]},\"messages\":[")
    f.flush()


def stream_html_msg(f, m, first: bool):
    """写单条消息 entry；first=False 时前置逗号。"""
    if not first:
        f.write(",")
    f.write(_script_safe_json(_msg_entry(m)))


def stream_html_tail(f, count: int, title: str, faces: dict | None = None,
                     maps: dict | None = None, template=None,
                     media_enabled: bool | None = None):
    """写 CHAT_DATA 收尾 + 渲染器脚本。count 为实际写出的消息数。

    faces: 本会话用到的微信小黄脸 name → dataURI（由 exporter 收集传入），
    注入 window.WX_FACES 供渲染器把 [表情名] 替换为内联官方表情图。
    maps: 位置消息瓦片键 → dataURI（wx_maps 尽力下载），注入
    window.WX_MAPS 供渲染器在位置卡显示地图缩略图。
    media_enabled: 本次导出是否启用媒体导出（run_export 的 want_media）。
    注入 window.MEDIA_EXPORT 供渲染器区分占位原因——"未启用媒体导出"
    与"解密失败/源缺失"在页面上应当有不同的解释；None（JSON 转换等
    无法得知原始开关的路径）不注入，渲染器用通用措辞。
    """
    tpl = get_template(template)
    f.write("]};</script>\n")
    if faces:
        f.write(f"\n<script>window.WX_FACES = {_script_safe_json(faces)};</script>\n")
    if maps:
        f.write(f"\n<script>window.WX_MAPS = {_script_safe_json(maps)};</script>\n")
    if media_enabled is not None:
        f.write("\n<script>window.MEDIA_EXPORT = "
                f"{_script_safe_json({'enabled': bool(media_enabled)})};</script>\n")
    f.write(f"\n<script>\nconst MSG_COUNT = {count};\n"
            f"const CHAT_TITLE = {_script_safe_json(title)};\n")
    f.write(tpl.renderer + "\n</script>\n</body>\n</html>")


def _script_safe_json(obj) -> str:
    """json.dumps 后转义会在 <script> 内提前终止/改变解析状态的序列：
    - `</`：消息含 `</script>` 会提前闭合 script 标签，导出的自包含
      网页从此损坏；
    - `<!--`：HTML 规范中 script 进入"双转义状态"，模板真正写出的
      </script> 闭标签会被吞掉——只转义 `</` 而不顾 `<!--` 等于没修。
    `\\/` 与 `\\u0021` 都是合法 JSON 转义，JSON.parse 结果与原文完全
    等价，正常数据零影响。"""
    return (json.dumps(obj, ensure_ascii=False)
            .replace("</", "<\\/")
            .replace("<!--", "<\\u0021--"))


def render_html(chat_data: dict, faces: dict | None = None,
                maps: dict | None = None, template=None) -> str:
    """生成自包含 HTML。data = CHAT_DATA dict。

    faces 为 name → dataURI；缺省时从 chat_data 自行扫描（非流式路径）。
    maps 为瓦片键 → dataURI；缺省时同样自行扫描并尽力下载。
    """
    if faces is None or maps is None:
        from siwx import wx_faces, wx_maps
        used: set = set()
        keys: set = set()
        # 单遍同时收集 faces / maps，避免大导出的消息列表被扫描两遍
        for m in chat_data.get("messages", []):
            if faces is None:
                used |= wx_faces.used_from_message(m)
            if maps is None:
                keys |= wx_maps.used_from_message(m)
        if faces is None:
            faces = wx_faces.datauris(used)
        if maps is None:
            maps = wx_maps.datauris(keys)
    tpl = get_template(template)
    data_json = _script_safe_json(chat_data)
    title = chat_data["meta"]["sessionName"]
    count = chat_data["meta"]["messageCount"]

    faces_script = (f"\n<script>window.WX_FACES = {_script_safe_json(faces)};</script>\n"
                    if faces else "")
    maps_script = (f"\n<script>window.WX_MAPS = {_script_safe_json(maps)};</script>\n"
                   if maps else "")
    return tpl.head + f"\n<script>window.CHAT_DATA = {data_json};</script>\n" + \
        faces_script + maps_script + \
        f"\n<script>\nconst MSG_COUNT = {count};\nconst CHAT_TITLE = {_script_safe_json(title)};\n" + \
        tpl.renderer + "\n</script>\n</body>\n</html>"


_INDEX_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="#fafaf8">
<title>导出会话总览 · stories-in-wx</title>
<script>
(function(){
  var s=null;try{s=localStorage.getItem('siwx-theme');}catch(e){}
  var d=(s==='dark')||(!s&&window.matchMedia&&matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.dataset.theme=d?'dark':'light';
  var tc=document.querySelector('meta[name="theme-color"]');
  if(tc)tc.content=d?'#111310':'#fafaf8';
})();
</script>
<style>
:root{
  color-scheme:light;
  --surface-0:#fafaf8;--surface-1:#ffffff;--surface-2:#f1f2ee;--surface-hover:#eaece7;
  --text:#1d211e;--muted:#585f59;--faint:#6c736d;--on-accent:#ffffff;
  --border-subtle:#eff0ec;--border-base:#e5e6e1;--border-strong:#d3d5cf;
  --accent:#259e63;--accent-solid:#1e6e48;--accent-soft:#e6f4ec;--accent-line:#c2e2d0;--accent-fg:#196140;
  --focus-halo:rgba(37,158,99,.18);
  --elevation-xs:0 1px 2px rgba(24,28,25,.04);--elevation-sm:0 1px 2px rgba(24,28,25,.04),0 3px 10px rgba(24,28,25,.035);
  --font-sans:"Inter","PingFang SC","Hiragino Sans GB",-apple-system,"Segoe UI","Microsoft YaHei UI","Microsoft YaHei",system-ui,sans-serif;
  --radius-sm:6px;--radius-md:8px;--radius-lg:12px;--radius-pill:999px;
}
[data-theme="dark"]{
  color-scheme:dark;
  --surface-0:#111310;--surface-1:#1a1c19;--surface-2:#222521;--surface-hover:#252824;
  --text:#e8eae5;--muted:#a4aba5;--faint:#868d87;--on-accent:#ffffff;
  --border-subtle:#232622;--border-base:#2d302b;--border-strong:#3c403a;
  --accent:#31c47b;--accent-solid:#1e7a4f;--accent-soft:#173023;--accent-line:#29533d;--accent-fg:#6cdba2;
  --focus-halo:rgba(49,196,123,.22);
  --elevation-xs:0 1px 2px rgba(0,0,0,.28);--elevation-sm:0 1px 3px rgba(0,0,0,.30),0 4px 12px rgba(0,0,0,.20);
}
*{margin:0;padding:0;box-sizing:border-box}
html{background:var(--surface-0);scrollbar-width:thin;scrollbar-color:var(--border-strong) transparent}
body{font-family:var(--font-sans);background:var(--surface-0);color:var(--text);font-size:14px;line-height:1.5;-webkit-font-smoothing:antialiased;padding:28px 18px 48px}
.wrap{max-width:920px;margin:0 auto}
.top{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:20px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:12px;min-width:0}
.logo{width:38px;height:38px;border-radius:10px;background:var(--accent-solid);color:var(--on-accent);display:flex;align-items:center;justify-content:center;font-size:18px;font-weight:700;flex-shrink:0}
h1{font-size:18px;font-weight:600;line-height:1.3}
.sub{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums;margin-top:2px}
.theme-btn{border:1px solid var(--border-base);background:var(--surface-1);color:var(--muted);border-radius:var(--radius-md);width:34px;height:34px;display:inline-flex;align-items:center;justify-content:center;cursor:pointer;transition:background .12s,color .12s,border-color .12s}
.theme-btn:hover{background:var(--surface-hover);color:var(--text);border-color:var(--border-strong)}
.theme-btn:focus-visible,input:focus-visible,a.card:focus-visible{outline:none;box-shadow:0 0 0 3px var(--focus-halo)}
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-bottom:18px}
.stat{background:var(--surface-1);border:1px solid var(--border-base);border-radius:var(--radius-lg);padding:14px 16px;box-shadow:var(--elevation-xs)}
.stat b{display:block;font-size:20px;font-weight:700;color:var(--accent-fg);font-variant-numeric:tabular-nums}
.stat span{font-size:12px;color:var(--muted)}
.search-row{margin-bottom:14px}
.search-row input{width:100%;height:38px;padding:0 12px;border:1px solid var(--border-base);border-radius:var(--radius-md);background:var(--surface-1);color:var(--text);font:inherit;font-size:13px}
.search-row input:focus{border-color:var(--accent-fg);outline:none;box-shadow:0 0 0 3px var(--focus-halo)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:10px}
a.card{display:flex;align-items:center;gap:12px;padding:13px 14px;background:var(--surface-1);border:1px solid var(--border-base);border-radius:var(--radius-lg);text-decoration:none;color:inherit;box-shadow:var(--elevation-xs);transition:border-color .12s,background .12s,transform .12s}
a.card:hover{border-color:var(--accent-line);background:var(--accent-soft);transform:translateY(-1px)}
.ava{width:38px;height:38px;border-radius:var(--radius-md);display:flex;align-items:center;justify-content:center;font-weight:600;color:#fff;flex-shrink:0;font-size:14px;background:var(--accent-solid)}
.info{min-width:0;flex:1}
.name{font-size:14px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.meta{font-size:12px;color:var(--muted);margin-top:2px;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.empty{text-align:center;color:var(--muted);padding:40px 12px;background:var(--surface-1);border:1px dashed var(--border-base);border-radius:var(--radius-lg)}
.foot{margin-top:24px;text-align:center;font-size:12px;color:var(--faint)}
@media(max-width:640px){.stats{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(prefers-reduced-motion:reduce){a.card{transition:none}a.card:hover{transform:none}}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div class="brand">
      <div class="logo" aria-hidden="true">✦</div>
      <div>
        <h1>导出会话总览</h1>
        <div class="sub" id="idxSub"></div>
      </div>
    </div>
    <button type="button" class="theme-btn" id="themeBtn" title="切换深浅主题" aria-label="切换深浅主题"></button>
  </header>
  <section class="stats" id="idxStats"></section>
  <div class="search-row"><input type="search" id="idxSearch" placeholder="按会话名称筛选…" aria-label="按会话名称筛选"></div>
  <main class="grid" id="idxGrid"></main>
  <footer class="foot">由 stories-in-wx 导出 · 仅限个人数据备份研究</footer>
</div>
<script>window.EXPORT_INDEX = __INDEX_DATA__;</script>
<script>
(function(){
  var data=window.EXPORT_INDEX||{sessions:[]};
  var sessions=data.sessions||[];
  function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;');}
  function fmtSize(n){if(!n)return '';if(n>=1048576)return (n/1048576).toFixed(1)+' MB';if(n>=1024)return Math.round(n/1024)+' KB';return n+' B';}
  function safeRel(p){var s=String(p||'').trim();if(!s||/^[a-z][a-z0-9+.-]*:/i.test(s)||s.slice(0,2)==='//')return '';return s;}
  var totalMsgs=0,totalImgs=0,totalSize=0;
  sessions.forEach(function(x){totalMsgs+=x.messageCount||0;totalImgs+=x.imageCount||0;totalSize+=x.sizeBytes||0;});
  document.getElementById('idxSub').textContent=(data.exportedAt?('导出于 '+data.exportedAt+' · '):'')+sessions.length+' 个会话';
  document.getElementById('idxStats').innerHTML=
    '<div class="stat"><b>'+sessions.length+'</b><span>会话数</span></div>'+
    '<div class="stat"><b>'+totalMsgs.toLocaleString()+'</b><span>消息总数</span></div>'+
    '<div class="stat"><b>'+totalImgs.toLocaleString()+'</b><span>图片数</span></div>'+
    '<div class="stat"><b>'+(fmtSize(totalSize)||'—')+'</b><span>产物大小</span></div>';
  var colors=['#1e6e48','#0e7490','#6d28d9','#0369a1','#047857','#be185d','#c2410c','#b91c1c'];
  function avaBg(id){var h=0,s=String(id||'');for(var i=0;i<s.length;i++)h=(h*31+s.charCodeAt(i))&0x7fffffff;return colors[h%colors.length];}
  var grid=document.getElementById('idxGrid');
  function render(q){
    var kw=(q||'').trim().toLowerCase();
    var list=kw?sessions.filter(function(x){return String(x.display||'').toLowerCase().indexOf(kw)>=0;}):sessions;
    if(!list.length){grid.innerHTML='<div class="empty" style="grid-column:1/-1">没有匹配的会话</div>';return;}
    grid.innerHTML=list.map(function(x){
      var href=safeRel(x.href);
      var parts=[(x.messageCount||0)+' 条消息'];
      if(x.imageCount)parts.push(x.imageCount+' 图');
      if(x.videoCount)parts.push(x.videoCount+' 视频');
      if(x.sizeBytes)parts.push(fmtSize(x.sizeBytes));
      var ch=String(x.display||'?').charAt(0);
      return '<a class="card" href="'+esc(href)+'">'+
        '<div class="ava" style="background:'+avaBg(x.chat||x.display)+'">'+esc(ch)+'</div>'+
        '<div class="info"><div class="name">'+esc(x.display||x.chat||'未命名会话')+'</div>'+
        '<div class="meta">'+esc(parts.join(' · '))+'</div></div></a>';
    }).join('');
  }
  render('');
  document.getElementById('idxSearch').addEventListener('input',function(){render(this.value);});
  var ICON_MOON='<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>';
  var ICON_SUN='<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M6.3 17.7l-1.4 1.4M19.1 4.9l-1.4 1.4"/></svg>';
  var btn=document.getElementById('themeBtn');
  function sync(){var dark=document.documentElement.dataset.theme==='dark';btn.innerHTML=dark?ICON_SUN:ICON_MOON;var tc=document.querySelector('meta[name="theme-color"]');if(tc)tc.content=dark?'#111310':'#fafaf8';}
  sync();
  btn.addEventListener('click',function(){
    var next=document.documentElement.dataset.theme==='dark'?'light':'dark';
    document.documentElement.dataset.theme=next;
    try{localStorage.setItem('siwx-theme',next);}catch(e){}
    sync();
  });
})();
</script>
</body>
</html>
"""


def write_export_index(total_dir: Path, results: list,
                       exported_at: str | None = None) -> Path | None:
    """为多会话 HTML 导出生成可离线浏览的 index.html 汇总导航页。

    仅在 total_dir 内存在至少 1 个已导出的 .html 会话文件时写出，所有链接
    均使用相对路径（POSIX 斜杠），整个目录打包 zip 或移动后仍可正常打开。
    """
    from urllib.parse import quote
    root = Path(total_dir).resolve()
    items = []
    for r in results:
        if r.get("error"):
            continue
        files = list(r.get("files") or [])
        if r.get("file"):
            files.append(r["file"])
        html_file = next((f for f in files if str(f).lower().endswith(".html")), None)
        if not html_file:
            continue
        try:
            rel = Path(html_file).resolve().relative_to(root).as_posix()
        except (OSError, ValueError):
            continue
        # 逐段编码保留 / 分隔，防会话名含 # ? % 时断链
        href = "/".join(quote(seg, safe="") for seg in rel.split("/"))
        items.append({
            "chat": r.get("chat") or "",
            "display": r.get("display") or r.get("chat") or "",
            "href": href,
            "messageCount": r.get("message_count") or 0,
            "imageCount": r.get("image_count") or 0,
            "videoCount": r.get("video_count") or 0,
            "voiceCount": r.get("voice_count") or 0,
            "sizeBytes": r.get("size_bytes") or 0,
        })
    if not items:
        return None
    payload = {
        "exportedAt": exported_at or datetime.now().strftime("%Y-%m-%d %H:%M"),
        "sessions": items,
    }
    html = _INDEX_HTML_TEMPLATE.replace("__INDEX_DATA__", _script_safe_json(payload))
    out = Path(total_dir) / "index.html"
    out.write_text(html, encoding="utf-8", newline="\n")
    return out
