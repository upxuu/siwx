"""朋友圈导出。

**独立于 `exporter/`** —— 聊天导出链路有「零插件模式下行为字节级一致」的红线，
朋友圈的数据形状（动态 + 互动 + CDN 媒体）与聊天消息差异很大，因此单独成模块，
只复用 `_safe_name` 与原子写模式，不触碰聊天导出路径。

支持格式：``json`` / ``markdown`` / ``txt`` / ``html``

媒体（可选）：按需从 CDN 下载并 ISAAC64 解密，落盘为
``media/<postId>_<index>.<ext>``。
"""
from __future__ import annotations

import html as _html
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from . import logger as _logger
from . import sns
from . import sns_cdn
from . import wx_faces
from .exporter import _safe_name

# 媒体下载失败要有地方查（logs/siwx.log，“运行日志”页会 tail 它）
_file_log = logging.getLogger("siwx")

FORMATS = ("json", "markdown", "txt", "html")

_EXT = {"json": "json", "markdown": "md", "txt": "txt", "html": "html"}

# 媒体并发上限。微信 CDN 对高并发不友好，实测 5 路稳定；
# 调太高可能被限流（表现为大量超时/失败），调太低则导出很慢。
DEFAULT_CONCURRENCY = 5
MAX_CONCURRENCY = 16


def clamp_concurrency(v) -> int:
    """把并发数夹到 [1, MAX_CONCURRENCY]；非法值回退默认。"""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return DEFAULT_CONCURRENCY
    return max(1, min(n, MAX_CONCURRENCY))


def _ts(sec: int) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(sec))
    except (OSError, ValueError):
        return str(sec)


def _iter_feeds(db_path, usernames=None, start=None, end=None, desc=True,
                keyword=None, limit=None, should_cancel=None):
    """按条件迭代动态（全部走 tid 索引，不解析 XML 排序）。

    SQL 下推：发布者（user_name）与时间范围（tid 区间）直接进 WHERE，
    无关键词且 limit 为正整数时 LIMIT 一并下推；关键词匹配需解析 XML，
    命中数达到 limit 立即早停（不再全表扫描）。"""
    if isinstance(usernames, str):
        users = {usernames}
    else:
        users = set(usernames) if usernames else None
    kw = (keyword or "").strip().lower()
    limit_n = None
    try:
        if limit is not None and int(limit) > 0:
            limit_n = int(limit)
    except (TypeError, ValueError):
        limit_n = None
    # 时间范围 → tid 区间下推（跨 2004-11 正负分界时回退 Python 过滤）
    start_tid, end_tid = sns.ts_to_tid_bounds(start, end)
    if (start_tid is not None and end_tid is not None
            and (start_tid >= 0) != (end_tid >= 0)):
        start_tid = end_tid = None
    # 关键词过滤在 Python 侧（卡片字段需解析 XML），不能把 limit 下推成
    # SQL LIMIT，否则会漏掉更早的命中；无关键词时 LIMIT 安全下推。
    sql_limit = limit_n if (limit_n is not None and not kw) else None
    emitted = 0
    for i, feed in enumerate(sns.iter_timeline(
            db_path, desc=desc, limit=sql_limit, usernames=users,
            start_tid=start_tid, end_tid=end_tid), 1):
        if should_cancel is not None and i % 200 == 0 and should_cancel():
            return
        ts = feed.get("ts") or 0
        if start and ts < start:
            continue
        if end and ts > end:
            continue
        if users and feed.get("user_name") not in users:
            continue
        # 与 Web 搜索口径一致：标题/歌手/视频号昵称等卡片文本也算命中
        if kw and kw not in sns.search_text(feed):
            continue
        yield feed
        emitted += 1
        if limit_n is not None and emitted >= limit_n:
            return


def _card_to_dict(card: dict | None) -> dict | None:
    """卡片对外形状 —— 统一复用 ``sns.public_card``（API 与导出同一份）。

    保留一个薄封装是为了让导出侧的调用点集中，将来若要给导出加字段只改这里。
    """
    return sns.public_card(card)


def _feed_to_dict(feed: dict, media_map: dict | None = None) -> dict:
    raw_tid = feed.get("tid")
    # tid 是 int64（近期动态 ~3e18），超出 JS Number 2^53 安全范围：JSON 导出
    # 统一字符串化。media_map 查询同时容忍 int/str 两种 tid 形态（兼容从
    # 已导出 JSON 回读、或调用方手动构造的 feed）。
    lookup_tids = [raw_tid]
    if isinstance(raw_tid, str):
        try:
            lookup_tids.append(int(raw_tid))
        except ValueError:  # 非数字 tid 仅保留原始字符串键
            pass
    elif raw_tid is not None:
        lookup_tids.append(str(raw_tid))

    def _media_local(idx, suffix):
        if not media_map:
            return None
        for t in lookup_tids:
            v = media_map.get((t, idx, suffix))
            if v:
                return v
        return None

    d = {
        "tid": str(raw_tid) if raw_tid is not None else None,
        "id": feed.get("id"),
        "time": feed.get("ts"),
        "timeText": _ts(feed.get("ts") or 0),
        "author": feed.get("user_name") or feed.get("username"),
        "text": feed.get("content_desc") or "",
        "kind": feed.get("content_kind"),
        "card": _card_to_dict(feed.get("card")),
        "private": bool(feed.get("private")),
        "location": feed.get("location"),
        "likes": [{"name": x.get("nickname") or x.get("username"),
                   "username": x.get("username"),
                   "time": x.get("create_time")} for x in feed.get("likes", [])],
        "comments": [{"name": x.get("nickname") or x.get("username"),
                      "username": x.get("username"),
                      "text": x.get("content") or "",
                      "time": x.get("create_time"),
                      "replyTo": x.get("ref_username") or "",
                      "deleted": bool(x.get("deleted")),
                      "emojis": [{"md5": e.get("md5"), "url": e.get("url"),
                                  "width": e.get("width"), "height": e.get("height")}
                                 for e in (x.get("emojis") or [])],
                      # 评论图与主图同构（sns._parse_media_el），有 token 时顺带
                      # 拼出可下载链接；表情没有 token，保持原始 url。
                      "images": [{"md5": i.get("md5"), "url": i.get("url"),
                                  "token": i.get("token"),
                                  "downloadUrl": (
                                      sns_cdn.build_media_url(i.get("url") or "",
                                                              i.get("token"))
                                      if i.get("token") else "")}
                                 for i in (x.get("images") or [])]}
                     for x in feed.get("comments", [])],
        "media": [],
    }
    for i, m in enumerate(feed.get("medias", [])):
        is_video = m.get("type") == 6
        url = m.get("url") or ""
        thumb = m.get("thumb_url") or ""
        item = {
            "index": i,
            "type": "video" if is_video else "image",
            "width": m.get("width"), "height": m.get("height"),
            "url": url, "thumb": thumb,
            # CDN 原图必须带 token（缺了会 400/裂图），downloadUrl 是可直接打开的
            # 版本；无 token 时至少补上 https 与图片原图路径。
            "downloadUrl": (sns_cdn.build_media_url(url, m.get("token"),
                                                    is_video=is_video)
                            if url else ""),
            # 缩略图保持原尺寸：is_video=True 只是跳过 /0 原图改写，仍会追加 token
            "thumbDownloadUrl": (sns_cdn.build_media_url(thumb, m.get("thumb_token"),
                                                         is_video=True)
                                 if thumb else ""),
            "md5": m.get("md5"),
            # token/key 是 CDN 凭据，仅留在本地导出里供事后补下载，勿外发
            "token": m.get("token"),
            "thumb_token": m.get("thumb_token"),
            "key": m.get("key"),
        }
        if media_map:
            local = _media_local(i, "")
            if local:
                item["localFile"] = local
            else:
                # 审计 §4.7：media_map 无键时导出页静默显示死图（CDN URL 常已过期）
                _logger.detailed("sns",
                                 f"媒体未落盘 tid={raw_tid} idx={i} live=False")
        if m.get("live_photo"):
            lp = m["live_photo"]
            lurl = lp.get("url") or ""
            live = {"md5": lp.get("md5"), "url": lurl,
                    "downloadUrl": (sns_cdn.build_media_url(lurl, lp.get("token"),
                                                            is_video=True)
                                    if lurl else ""),
                    "token": lp.get("token"), "key": lp.get("key"),
                    "duration": lp.get("video_duration"),
                    "stillMs": lp.get("live_still_ms"),
                    "width": lp.get("width"), "height": lp.get("height")}
            if media_map:
                local_live = _media_local(i, "_live")
                if local_live:
                    live["localFile"] = local_live
                else:
                    _logger.detailed("sns",
                                     f"媒体未落盘 tid={raw_tid} idx={i} live=True")
            item["livePhoto"] = live
        d["media"].append(item)
    return d


def _render_src(item: dict) -> str:
    """媒体渲染取址优先级：本地文件 → 带 token 的下载链接 → 原始 URL。

    默认导出（不下载媒体）时没有 localFile，原始 URL 缺 token 会 400（图片全裂），
    因此 downloadUrl 必须排在 url 前面；已落盘时优先本地文件（离线可看）。
    """
    return (item.get("localFile") or item.get("downloadUrl")
            or item.get("url") or "")


# ── 卡片渲染（txt / markdown / html 共用）────────────────────────────

def _dur(sec) -> str:
    """秒 → ``m:ss``。"""
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    return f"{sec // 60}:{sec % 60:02d}"


def _card_lines(card: dict | None) -> list[str]:
    """卡片 → 纯文本行（空行会被过滤）。"""
    if not card:
        return []
    kind = card.get("kind")
    if kind == "music":
        m = card.get("music") or {}
        head = "🎵 " + (m.get("album") or card.get("title") or "音乐")
        who = m.get("singer") or card.get("description") or ""
        if who:
            head += f" — {who}"
        d = _dur((m.get("duration_ms") or 0) // 1000)
        if d:
            head += f"（{d}）"
        return [head, card.get("url") or ""]
    if kind == "finder":
        f = card.get("finder") or {}
        head = f"📹 视频号 @{f.get('nickname') or ''}"
        d = _dur(card.get("duration"))
        if d:
            head += f"（{d}）"
        return [head, card.get("description") or ""]
    if kind == "live":
        lv = card.get("live") or {}
        return [f"📺 直播 @{lv.get('nickname') or ''}", lv.get("desc") or ""]
    if kind == "note":
        nt = card.get("note") or {}
        return ["📝 笔记", nt.get("text") or card.get("title") or ""]
    # link
    src = card.get("source") or ""
    head = "🔗 " + (card.get("title") or "")
    if src:
        head += f"（{src}）"
    return [head, card.get("description") or "", card.get("url") or ""]


# 卡片链接 scheme 白名单：与 api_chat._safe_link_url / ui/common.js safeUrl 同一条
# 规则（http/https、相对 / 与 ./ ../、锚点 #）。card.url 源自朋友圈 XML 里联系人
# 可控的 content_url，javascript: / data: / vbscript: 等伪协议必须在这里拦下，
# 不得直通导出 HTML 的 href 或 Markdown 链接（存储型 XSS，P2-1）。
_LINK_URL_RE = re.compile(r"^(?:https?:|/|\./|\.\./|#)", re.I)


def _safe_link_url(url):
    """白名单外的链接返回 None（含空串），放行时原样返回 strip 后的地址。"""
    u = (url or "").strip()
    return u if u and _LINK_URL_RE.match(u) else None


_HTML_ICONS = {
    "music": '<path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>',
    "finder": '<rect x="2" y="6" width="14" height="12" rx="2"/><path d="M16 10l6-3v10l-6-3z"/>',
    "live": '<rect x="2" y="7" width="20" height="14" rx="2"/><path d="M17 2l-5 5-5-5"/>',
    "note": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M9 15l2 2 4-4"/>',
    "link": '<path d="M10 13a5 5 0 0 0 7.07 0l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.07 0l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
    "pin": '<path d="M21 10c0 7-9 13-9 13S3 17 3 10a9 9 0 1 1 18 0z"/><circle cx="12" cy="10" r="3"/>',
    "heart": '<path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78L12 21.23l8.84-8.84a5.5 5.5 0 0 0 0-7.78z"/>',
}


def _svg_ico(name: str, size: int = 13) -> str:
    body = _HTML_ICONS.get(name, _HTML_ICONS["link"])
    return (f'<svg class="sns-ico" width="{size}" height="{size}" viewBox="0 0 24 24" '
            'fill="none" stroke="currentColor" stroke-width="1.8" '
            f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{body}</svg>')


def _html_card(card: dict | None) -> str:
    """卡片 → HTML 片段。url 不在 scheme 白名单内时降级为纯文本，绝不生成可点链接。"""
    if not card:
        return ""

    def _a(url, text):
        safe = _safe_link_url(url)
        text = str(text or "")
        if not safe:
            # 白名单外（javascript:/data:/vbscript: 等伪协议或空地址）降级为纯文本
            return f'<span class="card-title-text">{_html.escape(text)}</span>'
        return f'<a href="{_html.escape(safe, quote=True)}" target="_blank" rel="noreferrer">{_html.escape(text)}</a>'

    kind = card.get("kind")
    cover = str(card.get("cover") or "")
    cov = (f'<img class="card-cover" loading="lazy" src="{_html.escape(cover, quote=True)}" alt="">'
           if cover else "")

    if kind == "music":
        m = card.get("music") or {}
        d = _dur((m.get("duration_ms") or 0) // 1000)
        title = m.get("album") or card.get("title") or "音乐"
        return (f'<div class="card card--music">{cov}<div class="card-body">'
                f'<div class="card-tag">{_svg_ico("music")} 音乐</div>'
                f'<div class="card-title">{_a(card.get("url"), title)}</div>'
                f'<div class="card-sub">{_html.escape(m.get("singer") or card.get("description") or "")}'
                f'{" · " + d if d else ""}</div></div></div>')

    if kind == "finder":
        f = card.get("finder") or {}
        d = _dur(card.get("duration"))
        mc = f.get("media_count")
        mc_txt = f"{mc} 个作品" if mc else ""
        sub = " · ".join(x for x in [mc_txt, d] if x)
        return (f'<div class="card card--finder">{cov}<div class="card-body">'
                f'<div class="card-tag">{_svg_ico("finder")} 视频号</div>'
                f'<div class="card-title">{_html.escape(f.get("nickname") or "")}</div>'
                + (f'<div class="card-sub">{sub}</div>' if sub else '')
                + f'<div class="card-desc">{_html.escape(card.get("description") or "")}</div>'
                f'</div></div>')

    if kind == "live":
        lv = card.get("live") or {}
        return (f'<div class="card card--live">{cov}<div class="card-body">'
                f'<div class="card-tag">{_svg_ico("live")} 视频号直播</div>'
                f'<div class="card-title">{_html.escape(lv.get("nickname") or "")}</div>'
                f'<div class="card-desc">{_html.escape(lv.get("desc") or "")}</div>'
                f'</div></div>')

    if kind == "note":
        nt = card.get("note") or {}
        return ('<div class="card card--note"><div class="card-body">'
                f'<div class="card-tag">{_svg_ico("note")} 笔记</div>'
                f'<div class="card-desc">{_html.escape(nt.get("text") or card.get("title") or "")}</div>'
                '</div></div>')
    # link（封面已在媒体网格里出现过，这里不重复放图）
    # 标题兜底也用过滤后的地址：白名单外的原始 url 不得出现在输出里（哪怕是文本）
    url = _safe_link_url(card.get("url"))
    sub = card.get("source") or ""
    return ('<div class="card card--link"><div class="card-body">'
            f'<div class="card-tag">{_svg_ico("link")} 链接</div>'
            f'<div class="card-title">{_a(url, card.get("title") or url)}</div>'
            f'<div class="card-sub">{_html.escape(sub)}</div>'
            f'<div class="card-desc">{_html.escape(card.get("description") or "")}</div>'
            '</div></div>')


# ── 媒体下载 ────────────────────────────────────────────────────────

def download_media(feeds, media_dir: Path, cache_dir=None,
                   want_images=True, want_videos=True, want_livephotos=True,
                   progress=None, concurrency: int = DEFAULT_CONCURRENCY,
                   should_cancel=None) -> dict:
    """并发下载动态里的媒体，返回 ``{(tid, index): 相对路径}`` 与统计。

    媒体文件命名：``<postId>_<index>.<ext>``，实况照片加 ``_live`` 后缀。
    should_cancel 触发时取消尚未开始的任务并提前返回（已完成结果保留，
    统计带 cancelled=True）。单个任务异常只计失败，不影响其余任务。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    media_dir.mkdir(parents=True, exist_ok=True)
    tasks = []
    for feed in feeds:
        for i, m in enumerate(feed.get("medias", [])):
            if not m.get("url"):
                continue
            is_video = m.get("type") == 6
            if is_video and not want_videos:
                continue
            if not is_video and not want_images:
                continue
            tasks.append((feed.get("tid"), i, m, ""))
            # 实况照片：主图之外再下一段短视频（key 在 <enc key>）
            lp = m.get("live_photo")
            if lp and lp.get("url") and want_livephotos:
                tasks.append((feed.get("tid"), i, lp, "_live"))

    media_map: dict = {}
    stat = {"ok": 0, "fail": 0, "bytes": 0, "total": len(tasks),
            "live_ok": 0, "live_fail": 0, "reasons": {}, "fail_samples": []}
    if not tasks:
        return {"map": media_map, **stat}

    def _one(task):
        tid, idx, m, suffix = task
        if should_cancel is not None and should_cancel():
            return tid, idx, suffix, None, 0, "已取消", "cancelled"
        try:
            # tid/idx 归属随下载链路传给 _log_media_ok（成功 detailed 带定位维度）
            r = sns_cdn.fetch_media(m.get("url"), key=m.get("key"),
                                    token=m.get("token"), cache_dir=cache_dir,
                                    tid=tid, idx=idx)
            if not r["ok"]:
                return tid, idx, suffix, None, 0, r.get("error"), r.get("reason")
            name = f"{tid}_{idx}{suffix}.{r['ext']}"
            if r.get("file"):
                # 审计 D2：大文件已在磁盘缓存里（data=None），整文件直拷到导出
                # 目录，不再读回内存。视频没有微信尾部，strip_wechat_tail 不适用。
                src = Path(r["file"])
                try:
                    shutil.copyfile(src, media_dir / name)
                    # stat 放进 try：缓存文件被并发清理时按写失败处理而不是炸线程
                    nbytes = src.stat().st_size
                except OSError as e:
                    return tid, idx, suffix, None, 0, f"write: {e}", "write-error"
                return tid, idx, suffix, f"media/{name}", nbytes, None, None
            data = sns_cdn.strip_wechat_tail(r["data"])
            try:
                (media_dir / name).write_bytes(data)
            except OSError as e:
                return tid, idx, suffix, None, 0, f"write: {e}", "write-error"
            return tid, idx, suffix, f"media/{name}", len(data), None, None
        except Exception as e:  # noqa: BLE001 单任务异常隔离
            return tid, idx, suffix, None, 0, f"{type(e).__name__}: {e}", "worker-error"

    done = 0

    def _record(tid, idx, suffix, rel, nbytes, err, reason):
        nonlocal done
        done += 1
        if rel:
            media_map[(tid, idx, suffix)] = rel
            stat["ok"] += 1
            stat["bytes"] += nbytes
            if suffix == "_live":
                stat["live_ok"] += 1
        else:
            stat["fail"] += 1
            if suffix == "_live":
                stat["live_fail"] += 1
            # 失败原因要有地方看：明细进 stat，前 30 条进日志（避免刷爆）
            key = reason or "unknown"
            stat["reasons"][key] = stat["reasons"].get(key, 0) + 1
            if len(stat["fail_samples"]) < 30:
                stat["fail_samples"].append(
                    {"tid": tid, "index": idx, "live": suffix == "_live",
                     "reason": key, "error": err})
                _file_log.warning("[sns-media] 导出下载失败 tid=%s idx=%s live=%s "
                                  "reason=%s err=%s", tid, idx, suffix == "_live", key, err)
            else:
                # 审计 §4.7：超出 30 条上限的失败明细走 detailed（防刷爆）
                _logger.detailed("sns",
                                 f"[sns-media] 导出下载失败 tid={tid} idx={idx} "
                                 f"live={suffix == '_live'} reason={key} err={err}")

    workers = clamp_concurrency(concurrency)
    cancelled = False
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_one, t) for t in tasks]
        for fu in as_completed(futs):
            if should_cancel is not None and should_cancel():
                cancelled = True
                for f in futs:
                    f.cancel()
                break
            try:
                tid, idx, suffix, rel, nbytes, err, reason = fu.result()
            except Exception as e:  # noqa: BLE001 单 future 异常隔离
                _record(None, None, "", None, 0,
                        f"{type(e).__name__}: {e}", "worker-error")
                continue
            _record(tid, idx, suffix, rel, nbytes, err, reason)
            if progress:
                try:
                    progress(done, stat["total"], f"媒体 {done}/{stat['total']}")
                except Exception as e:  # noqa: BLE001
                    # 进度回调里的取消信号（jobs._JobCancelled）需要向上传播
                    if type(e).__name__ == "_JobCancelled":
                        raise
    if cancelled:
        stat["cancelled"] = True
    if stat["fail"]:
        _file_log.warning("[sns-media] 导出媒体失败 %d/%d，原因分布 %s",
                          stat["fail"], stat["total"], stat["reasons"])
    return {"map": media_map, **stat}


# ── 各格式写出 ──────────────────────────────────────────────────────

def _atomic_sns_write(path: Path, emit) -> int:
    """写同目录唯一临时文件（mkstemp）成功后 os.replace；失败清理临时文件。

    旧实现直接写目标路径：中途失败会留下半截 .json/.md/.txt/.html，而
    下次 skip-existing 判断会把它当成品。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".part")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        result = emit(tmp)
        os.replace(tmp_name, path)
        return result
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:  # 临时文件清理失败不掩盖主异常
            pass
        raise


def _write_json(path: Path, feeds, media_map, meta: dict) -> int:
    """增量写 JSON，避免把所有动态一次性堆在内存里（临时文件 + 原子替换）。"""
    def _emit(tmp: Path) -> int:
        with tmp.open("w", encoding="utf-8") as f:
            f.write("{\n  \"meta\": ")
            json.dump(meta, f, ensure_ascii=False, indent=2)
            f.write(",\n  \"posts\": [\n")
            n = 0
            for feed in feeds:
                if n:
                    f.write(",\n")
                json.dump(_feed_to_dict(feed, media_map), f, ensure_ascii=False)
                n += 1
            f.write("\n  ]\n}\n")
        return n
    return _atomic_sns_write(path, _emit)


def _write_txt(path: Path, feeds, media_map, meta=None) -> int:
    def _emit(tmp: Path) -> int:
        n = 0
        with tmp.open("w", encoding="utf-8") as f:
            for feed in feeds:
                d = _feed_to_dict(feed, media_map)
                f.write(f"[{d['timeText']}] {d['author']}\n")
                if d["text"]:
                    f.write(d["text"] + "\n")
                for line in _card_lines(d.get("card")):
                    if line:
                        f.write("  " + line + "\n")
                for m in d["media"]:
                    f.write(f"  <{m['type']}> {_render_src(m)}\n")
                    if m.get("livePhoto"):
                        f.write(f"  <livephoto> {_render_src(m['livePhoto'])}\n")
                if d["location"]:
                    loc = d["location"]
                    f.write("  📍 " + " ".join(
                        x for x in [loc.get("name") or "", loc.get("address") or ""] if x) + "\n")
                if d["likes"]:
                    f.write("  赞：" + "、".join(x["name"] or "" for x in d["likes"]) + "\n")
                for c in d["comments"]:
                    f.write(f"  {c['name']}：{c['text']}\n")
                    for e in (c.get("emojis") or []):
                        f.write(f"    <表情> {e.get('url') or ''}\n")
                    for im in (c.get("images") or []):
                        f.write(f"    <评论图> {im.get('downloadUrl') or im.get('url') or ''}\n")
                f.write("\n")
                n += 1
        return n
    return _atomic_sns_write(path, _emit)


def _write_markdown(path: Path, feeds, media_map, meta=None) -> int:
    def _emit(tmp: Path) -> int:
        n = 0
        with tmp.open("w", encoding="utf-8") as f:
            f.write("# 朋友圈导出\n\n")
            for feed in feeds:
                d = _feed_to_dict(feed, media_map)
                f.write(f"## {d['timeText']} · {d['author']}\n\n")
                if d["text"]:
                    f.write(d["text"] + "\n\n")
                card = d.get("card") or {}
                lines = [ln for ln in _card_lines(card) if ln]
                if lines:
                    # 卡片用引用块呈现；有链接时写成 Markdown 链接（可点）。
                    # url 须先过 scheme 白名单（联系人可控）：不合规（javascript: 等）
                    # 时去掉链接只留标题文本，原始 url 行也从正文里剔除。
                    kind = card.get("kind")
                    raw_url = card.get("url") or ""
                    url = _safe_link_url(raw_url)
                    head, rest = lines[0], lines[1:]
                    if raw_url:
                        rest = [x for x in rest if x != raw_url]
                    if kind == "link" and url:
                        head = f"🔗 [{card.get('title') or url}]({url})"
                    elif url:
                        head += f"（[打开]({url})）" if kind == "music" else ""
                    f.write(f"> {head}\n")
                    for ln in rest:
                        f.write(f"> {ln}\n")
                    if kind in ("finder", "live") and card.get("cover"):
                        f.write(f"> ![封面]({card['cover']})\n")
                    f.write("\n")
                for m in d["media"]:
                    src = _render_src(m)
                    f.write(f"![{m['type']}]({src})\n\n" if m["type"] == "image"
                            else f"[视频]({src})\n\n")
                    lp = m.get("livePhoto")
                    if lp:
                        f.write(f"[实况照片]({_render_src(lp)})\n\n")
                if d["location"]:
                    loc = d["location"]
                    f.write(f"📍 {loc.get('name') or ''} {loc.get('address') or ''}\n\n")
                if d["likes"]:
                    f.write("**赞**：" + "、".join(x["name"] or "" for x in d["likes"]) + "\n\n")
                for c in d["comments"]:
                    who = c["name"] or ""
                    emo = "".join(f"![{e['md5'][:8]}]({e.get('url') or ''})" for e in (c.get("emojis") or []))
                    imgs = "".join(f"![评论图]({im.get('downloadUrl') or im.get('url') or ''})"
                                   for im in (c.get("images") or []))
                    f.write(f"- **{who}**：{c['text']}{emo}{imgs}\n")
                if d["comments"]:
                    f.write("\n")
                f.write("---\n\n")
                n += 1
        return n
    return _atomic_sns_write(path, _emit)


_FACE_TOKEN_RE = re.compile(r"\[[^\[\]\n]{1,20}\]")


def _face_html(text) -> str:
    """HTML 导出：把已知 ``[表情名]`` 换成官方小黄脸（base64 内联，保持自包含）。

    先整体 ``html.escape`` 再替换 token，所以文本里的 ``<``/``&`` 不会变成标签；
    只注入本文本实际用到的表情（146 个全量塞进去会让文件膨胀 ~1MB）。
    未知名标签与 markdown/json/txt 导出一样，保留 ``[表情名]`` 原文。
    """
    s = _html.escape(str(text or ""))
    if not s:
        return ""
    uris = wx_faces.datauris(wx_faces.find_used(s))
    if not uris:
        return s

    def _sub(m):
        tok = m.group(0)
        uri = uris.get(tok)
        if not uri:
            return tok
        alt = _html.escape(tok)
        return (f'<img class="wx-face" alt="{alt}" title="{alt}" '
                f'src="{uri}">')

    return _FACE_TOKEN_RE.sub(_sub, s)


_HTML_HEAD = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="#fafaf8">
<title>朋友圈导出</title>
<script>
(function(){
  var s=null;try{s=localStorage.getItem('siwx-theme');}catch(e){}
  var sys=window.matchMedia&&matchMedia('(prefers-color-scheme: dark)').matches;
  var d=(s==='dark')||(s!=='light'&&sys);
  document.documentElement.dataset.theme=d?'dark':'light';
  var tc=document.querySelector('meta[name="theme-color"]');
  if(tc)tc.content=d?'#111310':'#fafaf8';
})();
</script>
<style>
/* 与控制台同一套设计系统（docs/ui-tokens.md / siwx/ui/app.css / sns.css） */
:root{
  color-scheme:light;
  --surface-0:#fafaf8;--surface-1:#ffffff;--surface-2:#f1f2ee;--surface-hover:#eaece7;
  --text:#1d211e;--muted:#585f59;--faint:#6c736d;
  --border-subtle:#eff0ec;--border-base:#e5e6e1;--border-strong:#d3d5cf;--border-control:#c9ccc5;
  --accent:#259e63;--accent-solid:#1e6e48;--accent-soft:#e6f4ec;--accent-line:#c2e2d0;--accent-fg:#196140;
  --wx-link:#4b6584;--wx-inter:var(--surface-2);--focus-halo:rgba(37,158,99,.18);
  --elevation-xs:0 1px 2px rgba(24,28,25,.04);--scrim-strong:rgba(15,16,14,.88);
  --font-sans:"Inter","PingFang SC","Hiragino Sans GB",-apple-system,"Segoe UI","Microsoft YaHei UI","Microsoft YaHei",system-ui,sans-serif;
  --radius-sm:6px;--radius-md:8px;--radius-lg:12px;--radius-pill:999px;
}
[data-theme="dark"]{
  color-scheme:dark;
  --surface-0:#111310;--surface-1:#1a1c19;--surface-2:#222521;--surface-hover:#252824;
  --text:#e8eae5;--muted:#a4aba5;--faint:#868d87;
  --border-subtle:#232622;--border-base:#2d302b;--border-strong:#3c403a;--border-control:#4a4f48;
  --accent:#31c47b;--accent-solid:#1e7a4f;--accent-soft:#173023;--accent-line:#29533d;--accent-fg:#6cdba2;
  --wx-link:#8aa9c8;--wx-inter:var(--surface-2);--focus-halo:rgba(49,196,123,.22);
  --elevation-xs:0 1px 2px rgba(0,0,0,.28);--scrim-strong:rgba(0,0,0,.90);
}
*,*::before,*::after{box-sizing:border-box}
html{background:var(--surface-0);scrollbar-width:thin;scrollbar-color:var(--border-strong) transparent}
body{margin:0;padding:0 16px 40px;background:var(--surface-0);color:var(--text);
 font:14px/1.65 var(--font-sans);-webkit-font-smoothing:antialiased}
button,input,select{font:inherit;color:inherit}
button:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible{
 outline:none;box-shadow:0 0 0 3px var(--focus-halo)}
.wrap{max-width:740px;margin:0 auto}
.sns-top{position:sticky;top:0;z-index:20;margin:0 -16px 14px;padding:12px 16px;
 background:var(--surface-1);border-bottom:1px solid var(--border-base);
 display:flex;flex-direction:column;gap:8px;box-shadow:var(--elevation-xs)}
.sns-top-row{display:flex;align-items:center;justify-content:space-between;gap:10px}
.sns-top-title{min-width:0}
.sns-top-title h1{margin:0;font-size:16px;font-weight:600;line-height:1.3}
.sns-top-sub{font-size:12px;color:var(--faint);font-variant-numeric:tabular-nums}
.theme-btn{width:32px;height:32px;border-radius:var(--radius-md);border:1px solid var(--border-base);
 background:var(--surface-1);color:var(--muted);cursor:pointer;
 display:inline-flex;align-items:center;justify-content:center;flex:none}
.theme-btn:hover{background:var(--surface-hover);color:var(--text);border-color:var(--border-strong)}
.sns-tools{display:flex;gap:8px;flex-wrap:wrap}
.sns-tools input{flex:1;min-width:160px;height:32px;padding:0 10px;
 border:1px solid var(--border-control);border-radius:var(--radius-md);
 background:var(--surface-0);color:var(--text);font-size:13px}
.sns-tools select{height:32px;padding:0 8px;border:1px solid var(--border-control);
 border-radius:var(--radius-md);background:var(--surface-0);color:var(--text);font-size:13px;max-width:200px}
.post{background:var(--surface-1);border:1px solid var(--border-base);
 border-radius:var(--radius-lg);padding:16px;margin:0 0 12px;box-shadow:var(--elevation-xs)}
.post[hidden]{display:none!important}
.head{display:flex;justify-content:space-between;align-items:baseline;gap:10px;margin-bottom:8px}
.who{font-weight:600;color:var(--wx-link);font-size:14px}
.time{color:var(--faint);font-size:12px;font-variant-numeric:tabular-nums;white-space:nowrap}
.text{white-space:pre-wrap;word-break:break-word;font-size:14px;line-height:1.6}
.grid{display:grid;gap:6px;margin-top:10px}
.grid.g1{grid-template-columns:minmax(0,320px)}
.grid.g2{grid-template-columns:repeat(2,minmax(0,220px))}
.grid.g3{grid-template-columns:repeat(3,minmax(0,1fr))}
.grid img,.grid video{width:100%;aspect-ratio:1;object-fit:cover;border-radius:var(--radius-sm);
 background:var(--surface-2);border:1px solid var(--border-subtle);display:block}
.grid img{cursor:zoom-in}
.grid video{cursor:default}
.grid-cell{display:flex;flex-direction:column;gap:4px;min-width:0}
.grid-cell video{aspect-ratio:auto;max-height:200px}
.grid.g1 img,.grid.g1 video{aspect-ratio:auto;max-height:380px;object-fit:contain}
.loc{margin-top:8px;color:var(--wx-link);font-size:12px;display:inline-flex;align-items:center;gap:4px}
.card{display:flex;gap:10px;margin-top:10px;padding:10px 12px;
 border:1px solid var(--border-base);border-radius:var(--radius-md);background:var(--surface-2)}
.card-cover{width:88px;height:88px;object-fit:cover;border-radius:var(--radius-sm);
 background:var(--surface-1);flex:none}
.card-body{min-width:0;flex:1}
.sns-ico{display:inline-block;vertical-align:-2px;flex:none}
.card-tag{color:var(--faint);font-size:11.5px;display:inline-flex;align-items:center;gap:4px}
.card-title{font-weight:600;margin-top:2px;word-break:break-word;font-size:13.5px}
.card-title a{color:var(--wx-link);text-decoration:none}
.card-title a:hover{text-decoration:underline}
.card-sub{color:var(--muted);font-size:12px;margin-top:2px}
.card-desc{color:var(--muted);font-size:12.5px;margin-top:4px;white-space:pre-wrap;word-break:break-word}
.inter{margin-top:10px;background:var(--wx-inter);border-radius:var(--radius-md);padding:8px 11px}
.likes{font-size:12.5px;color:var(--wx-link);line-height:1.5;word-break:break-word}
.likes + .cm{margin-top:7px;padding-top:7px;border-top:1px solid var(--border-base)}
.cm{font-size:13px;display:flex;flex-direction:column;gap:4px}
.cm-row{word-break:break-word;line-height:1.5}
.cm b{color:var(--wx-link);font-weight:600}
.cm-time{color:var(--faint);font-size:11px;margin-left:6px;font-variant-numeric:tabular-nums}
.cm .e{width:20px;height:20px;vertical-align:-4px;margin-left:2px}
.cm-img{max-width:120px;max-height:120px;border-radius:4px;vertical-align:middle;margin-left:4px;cursor:zoom-in}
.act{margin-top:8px;color:var(--faint);font-size:11.5px;font-variant-numeric:tabular-nums}
.wx-face{width:20px;height:20px;vertical-align:-4px;margin:0 1px}
.sns-empty{text-align:center;color:var(--muted);padding:48px 16px;display:none}
.sns-foot{text-align:center;color:var(--faint);font-size:11.5px;margin-top:20px}
.lightbox{display:none;position:fixed;inset:0;z-index:100;background:var(--scrim-strong);
 align-items:center;justify-content:center}
.lightbox.active{display:flex}
.lightbox img{max-width:92vw;max-height:88vh;object-fit:contain;border-radius:var(--radius-sm)}
.lb-top{position:absolute;top:14px;right:14px;z-index:2;display:flex;gap:6px}
.lb-btn{width:38px;height:38px;padding:0;margin:0;line-height:1;box-sizing:border-box;
 border:none;border-radius:var(--radius-md);
 background:rgba(255,255,255,.14);color:#fff;cursor:pointer;
 display:inline-flex;align-items:center;justify-content:center;text-decoration:none}
.lb-btn svg{display:block}
.lb-btn:hover{background:rgba(255,255,255,.26)}
.lb-btn:focus-visible,.lb-nav:focus-visible{outline:none;box-shadow:0 0 0 2px rgba(255,255,255,.72)}
.lb-count{position:absolute;left:50%;bottom:18px;transform:translateX(-50%);
 color:rgba(255,255,255,.88);font-size:13px;font-variant-numeric:tabular-nums;
 background:rgba(0,0,0,.48);border-radius:var(--radius-pill);padding:4px 12px}
.lb-nav{position:absolute;top:50%;transform:translateY(-50%);width:42px;height:42px;padding:0;box-sizing:border-box;
 border:1px solid rgba(255,255,255,.22);border-radius:50%;background:rgba(255,255,255,.12);color:#fff;cursor:pointer;
 display:flex;align-items:center;justify-content:center}
.lb-nav svg{display:block}
.lb-nav:hover{background:rgba(255,255,255,.28)}
.lb-prev{left:14px}.lb-next{right:14px}
@media(max-width:560px){.grid.g1{grid-template-columns:1fr}.grid.g2{grid-template-columns:repeat(2,1fr)}}
</style></head><body><div class="wrap">
<header class="sns-top">
  <div class="sns-top-row">
    <div class="sns-top-title">
      <h1>朋友圈导出</h1>
      <div class="sns-top-sub" id="snsSub"></div>
    </div>
    <button type="button" class="theme-btn" id="themeBtn" title="切换深浅主题" aria-label="切换深浅主题"></button>
  </div>
  <div class="sns-tools">
    <input type="search" id="snsQ" placeholder="搜索动态正文、作者、评论…" aria-label="搜索动态">
    <select id="snsAuthor" aria-label="按作者筛选"><option value="">全部作者</option></select>
  </div>
</header>
<main id="snsList">
"""

_HTML_TAIL = """</main>
<div class="sns-empty" id="snsEmpty">没有匹配的动态</div>
<footer class="sns-foot">由 stories-in-wx 导出 · 仅限个人数据备份研究</footer>
</div>
<div class="lightbox" id="snsLb" role="dialog" aria-modal="true" aria-label="图片预览">
  <div class="lb-top">
    <a class="lb-btn" id="snsLbDl" download title="下载" aria-label="下载"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="M7 10l5 5 5-5M12 15V3"/></svg></a>
    <button type="button" class="lb-btn" id="snsLbClose" title="关闭 (Esc)" aria-label="关闭"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6L6 18M6 6l12 12"/></svg></button>
  </div>
  <img id="snsLbImg" alt="图片大图预览">
  <span class="lb-count" id="snsLbCount"></span>
  <button type="button" class="lb-nav lb-prev" id="snsLbPrev" aria-label="上一张"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 18l-6-6 6-6"/></svg></button>
  <button type="button" class="lb-nav lb-next" id="snsLbNext" aria-label="下一张"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9.5 18l6-6-6-6"/></svg></button>
</div>
<script>
(function(){
  var posts=[].slice.call(document.querySelectorAll('#snsList .post'));
  var authorSel=document.getElementById('snsAuthor');
  var authors=Object.create(null);
  posts.forEach(function(p){var a=p.dataset.author||'';if(a)authors[a]=1;});
  var authorNames=Object.keys(authors).sort(function(a,b){return a.localeCompare(b,'zh-CN');});
  authorNames.forEach(function(a){
    var o=document.createElement('option');o.value=a;o.textContent=a;authorSel.appendChild(o);
  });
  if(authorNames.length<=1)authorSel.style.display='none';
  function syncSub(shown){
    document.getElementById('snsSub').textContent=shown===posts.length
      ? posts.length+' 条动态' : ('显示 '+shown+' / '+posts.length+' 条动态');
    document.getElementById('snsEmpty').style.display=shown?'none':'block';
  }
  syncSub(posts.length);
  var qTimer=null;
  function apply(){
    var q=(document.getElementById('snsQ').value||'').trim().toLowerCase();
    var a=authorSel.value;
    var shown=0;
    posts.forEach(function(p){
      var ok=(!a||p.dataset.author===a)&&(!q||p.textContent.toLowerCase().indexOf(q)>=0);
      p.hidden=!ok;if(ok)shown++;
    });
    syncSub(shown);
  }
  document.getElementById('snsQ').addEventListener('input',function(){
    clearTimeout(qTimer);qTimer=setTimeout(apply,150);
  });
  authorSel.addEventListener('change',apply);
  var ICON_MOON='<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>';
  var ICON_SUN='<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M6.3 17.7l-1.4 1.4M19.1 4.9l-1.4 1.4"/></svg>';
  var tb=document.getElementById('themeBtn');
  function syncTheme(){
    var d=document.documentElement.dataset.theme==='dark';
    tb.innerHTML=d?ICON_SUN:ICON_MOON;
    var tc=document.querySelector('meta[name="theme-color"]');
    if(tc)tc.content=d?'#111310':'#fafaf8';
  }
  syncTheme();
  tb.addEventListener('click',function(){
    var next=document.documentElement.dataset.theme==='dark'?'light':'dark';
    document.documentElement.dataset.theme=next;
    try{localStorage.setItem('siwx-theme',next);}catch(e){}
    syncTheme();
  });
  var lb=document.getElementById('snsLb'),lbImg=document.getElementById('snsLbImg'),dl=document.getElementById('snsLbDl');
  var lbCount=document.getElementById('snsLbCount'),lbClose=document.getElementById('snsLbClose');
  var lbPrev=document.getElementById('snsLbPrev'),lbNext=document.getElementById('snsLbNext');
  var gallery=[],pos=0,prevFocus=null,prevOverflow='';
  function isCrossOrigin(u){
    if(!/^https?:/i.test(u))return false;
    try{return new URL(u,location.href).origin!==location.origin;}catch(e){return true;}
  }
  function show(i){
    if(!gallery.length)return;
    pos=(i+gallery.length)%gallery.length;
    var src=gallery[pos].currentSrc||gallery[pos].getAttribute('src')||'';
    lbImg.src=src;dl.href=src;
    if(isCrossOrigin(src)){
      dl.removeAttribute('download');dl.target='_blank';dl.rel='noopener';
      dl.title='打开原图';dl.setAttribute('aria-label','打开原图');
    }else{
      var ext=(src.split('?')[0].match(/\\.([a-zA-Z0-9]{1,5})$/)||['','jpg'])[1];
      dl.removeAttribute('target');dl.removeAttribute('rel');
      dl.setAttribute('download','sns_'+pos+'.'+ext);
      dl.title='下载';dl.setAttribute('aria-label','下载');
    }
    var multi=gallery.length>1;
    lbPrev.style.display=multi?'':'none';
    lbNext.style.display=multi?'':'none';
    lbCount.style.display=multi?'':'none';
    if(multi)lbCount.textContent=(pos+1)+' / '+gallery.length;
    if(!lb.classList.contains('active')){
      prevFocus=document.activeElement;
      prevOverflow=document.body.style.overflow;
      document.body.style.overflow='hidden';
      lb.classList.add('active');
      lbClose.focus();
    }
  }
  function hide(){
    if(!lb.classList.contains('active'))return;
    lb.classList.remove('active');
    lbImg.removeAttribute('src');
    dl.removeAttribute('href');dl.removeAttribute('download');
    document.body.style.overflow=prevOverflow;
    if(prevFocus&&prevFocus.focus)prevFocus.focus();
    prevFocus=null;
  }
  document.getElementById('snsList').addEventListener('click',function(e){
    if(e.target&&e.target.tagName==='IMG'&&(e.target.closest('.grid')||e.target.classList.contains('cm-img'))){
      gallery=[].slice.call(document.querySelectorAll('#snsList .post:not([hidden]) .grid img, #snsList .post:not([hidden]) .cm-img'));
      var idx=gallery.indexOf(e.target);if(idx>=0)show(idx);
    }
  });
  lbClose.addEventListener('click',hide);
  lbPrev.addEventListener('click',function(){show(pos-1);});
  lbNext.addEventListener('click',function(){show(pos+1);});
  lb.addEventListener('click',function(e){if(e.target===lb)hide();});
  document.addEventListener('keydown',function(e){
    if(!lb.classList.contains('active'))return;
    if(e.key==='Escape')hide();
    else if(e.key==='ArrowLeft'&&gallery.length>1)show(pos-1);
    else if(e.key==='ArrowRight'&&gallery.length>1)show(pos+1);
  });
})();
</script>
</body></html>
"""


def _write_html_body(path: Path, feeds, media_map, meta=None) -> int:
    n = 0
    with path.open("w", encoding="utf-8") as f:
        f.write(_HTML_HEAD)
        for feed in feeds:
            d = _feed_to_dict(feed, media_map)
            author = str(d["author"] or "")
            f.write(f'<article class="post" data-author="{_html.escape(author, quote=True)}">')
            f.write(f'<div class="head"><span class="who">{_html.escape(author)}</span>'
                    f'<span class="time">{_html.escape(d["timeText"])}</span></div>')
            if d["text"]:
                f.write(f'<div class="text">{_face_html(d["text"])}</div>')
            f.write(_html_card(d.get("card")))
            if d["media"]:
                mcount = sum(1 for m in d["media"] if _render_src(m))
                gcls = "g1" if mcount == 1 else ("g2" if mcount in (2, 4) else "g3")
                f.write(f'<div class="grid {gcls}">')
                for m in d["media"]:
                    src = _html.escape(_render_src(m))
                    if not src:
                        continue
                    # 没有本地文件时链接指向 CDN（token 会过期），用 title 标注
                    remote = "" if m.get("localFile") else ' title="远程 CDN 链接，可能过期"'
                    lp = m.get("livePhoto")
                    lsrc = _html.escape(_render_src(lp)) if lp else ""
                    if lsrc:
                        f.write('<div class="grid-cell">')
                    if m["type"] == "video":
                        f.write(f'<video controls preload="metadata"{remote} '
                                f'src="{src}"></video>')
                    else:
                        f.write(f'<img loading="lazy"{remote} src="{src}" alt="">')
                    if lsrc:
                        ltitle = ("实况照片" if lp.get("localFile")
                                  else "实况照片（远程 CDN 链接，可能过期）")
                        f.write(f'<video controls preload="metadata" '
                                f'title="{ltitle}" src="{lsrc}"></video></div>')
                f.write("</div>")
            if d["location"]:
                loc = d["location"]
                f.write('<div class="loc">{} {}{}</div>'.format(
                    _svg_ico("pin", 13),
                    _html.escape(str(loc.get("name") or "")),
                    (" " + _html.escape(str(loc.get("address") or ""))) if loc.get("address") else ""))
            if d["likes"] or d["comments"]:
                f.write('<div class="inter">')
                if d["likes"]:
                    names = "、".join(_html.escape(str(x.get("name") or "")) for x in d["likes"])
                    f.write(f'<div class="likes">{_svg_ico("heart", 13)} {names}</div>')
                if d["comments"]:
                    f.write('<div class="cm">')
                    for c in d["comments"]:
                        emo = "".join(
                            f'<img class="e" loading="lazy" src="{_html.escape(str(e.get("url") or ""))}" alt="">'
                            for e in (c.get("emojis") or []) if e.get("url"))
                        cimg = "".join(
                            f'<img class="cm-img" loading="lazy" src="{_html.escape(str(im.get("downloadUrl") or im.get("url") or ""))}" alt="评论图">'
                            for im in (c.get("images") or []) if (im.get("downloadUrl") or im.get("url")))
                        reply_to = str(c.get("replyTo") or "")
                        who_html = f'<b>{_html.escape(str(c["name"] or ""))}</b>'
                        if reply_to:
                            who_html += f' 回复 <b>{_html.escape(reply_to)}</b>'
                        ct = _ts(c["time"]) if c.get("time") else ""
                        ct_html = f'<span class="cm-time">{_html.escape(ct)}</span>' if ct else ""
                        f.write(f'<div class="cm-row">{who_html}：'
                                f'{_face_html(c["text"])}{emo}{cimg}{ct_html}</div>')
                    f.write("</div>")
                f.write("</div>")
            else:
                f.write(f'<div class="act">赞 {len(d["likes"])} · 评论 {len(d["comments"])}</div>')
            f.write("</article>\n")
            n += 1
        f.write(_HTML_TAIL)
    return n


def _write_html(path: Path, feeds, media_map, meta=None) -> int:
    return _atomic_sns_write(
        path, lambda tmp: _write_html_body(tmp, feeds, media_map, meta))


_WRITERS = {"json": _write_json, "markdown": _write_markdown,
            "txt": _write_txt, "html": _write_html}


# ── 主入口 ──────────────────────────────────────────────────────────

def run_sns_export(db_path: Path, account: str, fmt: str = "json",
                   export_root: Path | None = None,
                   usernames=None, start=None, end=None,
                   want_media: bool = False, want_images: bool = True,
                   want_videos: bool = True,                    want_livephotos: bool = True,
                   cache_dir=None,
                   progress=None, limit: int | None = None,
                   keyword: str | None = None,
                   concurrency: int = DEFAULT_CONCURRENCY,
                   should_cancel=None) -> dict:
    """导出朋友圈动态。

    :param fmt: ``json`` / ``markdown`` / ``txt`` / ``html``
    :return: 结果 dict（含 file / count / media 统计）
    """
    if fmt not in _WRITERS:
        return {"ok": False, "error": f"不支持的格式: {fmt}"}

    t0 = time.time()
    # limit <= 0 不做负切片（旧实现 feeds[:limit] 会意外丢掉末尾动态）：
    # 非正 limit 视作"不限"。
    limit_n = None
    try:
        if limit is not None and int(limit) > 0:
            limit_n = int(limit)
    except (TypeError, ValueError):
        limit_n = None
    feeds = list(_iter_feeds(db_path, usernames, start, end, keyword=keyword,
                             limit=limit_n, should_cancel=should_cancel))
    if should_cancel is not None and should_cancel():
        return {"ok": False, "cancelled": True,
                "error": "已取消", "count": 0, "file": None}
    if not feeds:
        # "筛选后没有动态"不是失败：旧实现返回 ok=False，server 把它当 RuntimeError
        # 抛出（job.ok=False），前端显示成红色的"导出失败"，用户以为程序坏了。
        # 现在作为空结果成功返回，由 UI 明确呈现空态。
        return {"ok": True, "empty": True, "count": 0, "file": None,
                "error": None, "message": "没有符合条件的动态"}

    stamp = time.strftime("%Y%m%d_%H%M%S")
    folder = _safe_name(f"{account}_朋友圈_{stamp}")
    if export_root is None:
        from . import paths as _paths
        export_root = _paths.exports_root()
    root = Path(export_root)
    out_dir = root / folder
    out_dir.mkdir(parents=True, exist_ok=True)

    media_stat = {"ok": 0, "fail": 0, "bytes": 0, "total": 0,
                  "live_ok": 0, "live_fail": 0}
    media_map = {}
    if want_media:
        got = download_media(feeds, out_dir / "media", cache_dir=cache_dir,
                             want_images=want_images, want_videos=want_videos,
                             want_livephotos=want_livephotos,
                             progress=progress,
                             concurrency=clamp_concurrency(concurrency),
                             should_cancel=should_cancel)
        media_map = got.pop("map")
        media_stat = got
        if got.get("cancelled"):
            return {"ok": False, "cancelled": True, "count": 0,
                    "file": None, "media": media_stat,
                    "error": "已取消"}

    if should_cancel is not None and should_cancel():
        return {"ok": False, "cancelled": True, "count": 0,
                "file": None, "media": media_stat, "error": "已取消"}

    meta = {
        "account": account, "exportedAt": _ts(int(time.time())),
        "count": len(feeds), "format": fmt,
        "range": {"start": feeds[-1].get("ts"), "end": feeds[0].get("ts")},
        "media": media_stat,
    }
    ext = _EXT[fmt]
    path = out_dir / f"{_safe_name(account)}_朋友圈.{ext}"
    n = _WRITERS[fmt](path, feeds, media_map, meta)

    return {
        "ok": True, "file": str(path), "export_dir": str(out_dir),
        "count": n, "media": media_stat,
        "duration_ms": int((time.time() - t0) * 1000),
    }
