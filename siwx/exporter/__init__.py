"""流式导出引擎 —— 万条聊天不 OOM。

核心改进（对比旧版）：
1. message_stream() 流式读取：heapq.merge K 路归并，内存 O(分片数)
2. 增量写入 JSON/TXT/CSV/MD：直接写文件句柄，不构建巨型字符串
3. 并行媒体解密：multiprocessing.Pool 多进程 AES 解密
4. 双遍扫描：第一遍轻量采集元数据（计数/发送者/图片引用），第二遍流式写出
"""
import hashlib
import html as _html
import json
import os
import re
import shutil
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from siwx import logger, media, sns_cdn, voice
from siwx import paths as _paths
from siwx.chat_parse import COMPOSITE_49_LABELS, FALLBACK_LABEL, has_refermsg
from siwx.chat_store import _contact_names
from siwx.db_utils import open_readonly_db
from siwx.export_stream import (
    IncrementalCSVWriter, IncrementalJSONWriter, IncrementalMDWriter,
    IncrementalTXTWriter, message_stream, safe_cell, stream_export_csv,
    stream_export_json, stream_export_md, stream_export_txt,
)
from siwx.media_worker import (
    decrypt_one_worker as _decrypt_one,
    media_key as _media_key,
    try_decrypt_image as _try_decrypt,
)

from .common import (
    EXPORT_VERSION,
    GENERATOR,
    HTML_RAW_CONTENT_LIMIT,
    SQLITE_RAW_CONTENT_LIMIT,
    XLSX_CELL_LIMIT,
    ExportCancelled,
    _BUILTIN_EXTS,
    _FALLBACK_LABELS_EXACT,
    _FALLBACK_TYPE_RE,
    _FILE_KEY,
    _FILE_MSG_RE,
    _STICKER_MAX_BYTES,
    _VIDEO_KEY,
    _VOICE_KEY,
    _VPOST_KEY,
    _WIN_RESERVED,
    _ExportJob,
    _ExportStats,
    _MediaOutcome,
    _check_cancel,
    _extract_file_ref,
    _extract_file_title,
    _file_key,
    _merge_count_dicts,
    _safe_name,
    _video_key,
    _voice_key,
    _vpost_key,
)
from .media_export import (
    _SharedPool,
    _account_msg_root,
    _decrypt_media_parallel,
    _decrypt_media_serial,
    _export_avatars,
    _export_file_media,
    _export_media,
    _export_sticker_media,
    _export_video_media,
    _export_voice_media,
    _log_media_failures,
    _pick_file_candidate,
    _try_export_voice,
    collect_avatars,
)
from .metadata import (
    _attach_media,
    _attach_record_media,
    _collect_metadata,
    _iter_record_items,
    _iter_record_media,
    _iter_record_voice_items,
)
from .writers import (
    IncrementalHTMLWriter,
    IncrementalSQLiteWriter,
    IncrementalTOMLWriter,
    IncrementalXLSXWriter,
    _feed_incremental_writer,
    _toml_value,
    _write_batch,
    _write_html_streaming,
    _write_sqlite_batch,
    _write_toml_batch,
    _write_xlsx_batch,
)


def _open_builtin_writer(one_fmt: str, out_file: Path, job: _ExportJob,
                         avatar_map: dict):
    """为内置导出格式创建增量写入器（支持单遍多格式扇出）。"""
    session = job.session
    exported_at = job.exported_at or None
    if one_fmt == "json":
        return IncrementalJSONWriter(out_file, session, exported_at=exported_at)
    if one_fmt == "html":
        return IncrementalHTMLWriter(
            out_file, session, job.senders, avatar_map,
            names=job.names, chat=job.chat, display=job.display,
            account=job.account, template=job.template,
            media_enabled=job.want_media, exported_at=exported_at)
    if one_fmt == "txt":
        return IncrementalTXTWriter(out_file, session, exported_at=exported_at)
    if one_fmt == "csv":
        return IncrementalCSVWriter(out_file)
    if one_fmt == "markdown":
        return IncrementalMDWriter(out_file, session, exported_at=exported_at,
                                   members=job.members)
    if one_fmt == "toml":
        return IncrementalTOMLWriter(out_file, session)
    if one_fmt == "sqlite":
        return IncrementalSQLiteWriter(out_file, session)
    if one_fmt == "xlsx":
        return IncrementalXLSXWriter(out_file)
    raise ValueError(f"未知格式: {one_fmt}")


def _write_export_formats(job: _ExportJob, avatar_map, media_map):
    """第二遍：多内置格式在单次 message_stream 内扇出写出，不再重复回放 N 遍。

    返回 (files, written_total, truncated_by_fmt, stats_manifest)。
    stats_manifest 为全部内置格式共享的完整性统计；仅请求插件格式时取首个
    插件格式的统计，其 truncated 字段按 job.fmts[0] 回填。
    """
    want_messages = job.want_messages
    (acc_out_dir, chat, start_ts, end_ts, account, names, progress,
     should_cancel) = (
        job.acc_out_dir, job.chat, job.start_ts, job.end_ts, job.account,
        job.names, job.progress, job.should_cancel)
    session, count = job.session, job.count
    files: list[str] = []
    written_total = 0
    truncated_by_fmt: dict = {}
    stats_manifest = None

    builtin_specs = []   # (index, fmt, out_file, writer)
    plugin_specs = []    # (index, fmt, out_file, plugin_writer)
    for fi, one_fmt in enumerate(job.fmts):
        plugin_writer = _plugin_export_format(one_fmt)
        if plugin_writer is not None:
            ext = plugin_writer.ext or one_fmt
            out_file = job.export_dir / f"{job.fname}.{ext}"
            plugin_specs.append((fi, one_fmt, out_file, plugin_writer))
        elif one_fmt in _BUILTIN_EXTS:
            out_file = job.export_dir / f"{job.fname}.{_BUILTIN_EXTS[one_fmt]}"
            builtin_specs.append((fi, one_fmt, out_file))
        else:
            raise ValueError(f"未知格式: {one_fmt}")

    # 1. 所有内置格式一次流式扇出
    builtin_results: dict = {}
    if builtin_specs:
        _check_cancel(should_cancel)
        progress(75, f"写入文件（{', '.join(f for _, f, _ in builtin_specs)}）…")
        stats_shared = _ExportStats()
        if stats_manifest is None:
            stats_manifest = stats_shared
        opened = []
        try:
            for fi, one_fmt, out_file in builtin_specs:
                opened.append((fi, one_fmt, out_file,
                               _open_builtin_writer(one_fmt, out_file, job, avatar_map)))
            if want_messages:
                for n_seen, msg in enumerate(
                        message_stream(acc_out_dir, chat, start_ts, end_ts,
                                       account, names), 1):
                    _attach_media(msg, media_map)
                    stats_shared.observe(msg)
                    for _fi, _fmt, _of, w in opened:
                        w.write_msg(msg)
                    if n_seen % 500 == 0:
                        _check_cancel(should_cancel)
                        progress(75 + min(11, int(n_seen * 11 / max(count, 1))),
                                 f"已写出 {n_seen} 条…")
        finally:
            for _fi, _fmt, _of, w in opened:
                w.close()

        for fi, one_fmt, out_file, w in opened:
            builtin_results[fi] = (one_fmt, out_file, w.count, w.truncated)

    # 2. 插件格式（独立拉取式 stream 契约）
    plugin_results: dict = {}
    for fi, one_fmt, out_file, plugin_writer in plugin_specs:
        _check_cancel(should_cancel)
        progress(75 + int(fi * 12 / len(job.fmts)),
                 f"写入文件（{one_fmt}，{fi + 1}/{len(job.fmts)}）…")
        p_stats = _ExportStats()
        if stats_manifest is None:
            stats_manifest = p_stats

        def export_stream_with_media(_stats=p_stats):
            if not want_messages:
                return
            for n_seen, msg in enumerate(
                    message_stream(acc_out_dir, chat, start_ts, end_ts,
                                   account, names), 1):
                if n_seen % 200 == 0:
                    _check_cancel(should_cancel)
                _attach_media(msg, media_map)
                _stats.observe(msg)
                yield msg

        stream = export_stream_with_media() if want_messages else iter(())
        _check_cancel(should_cancel)
        written = _run_plugin_writer(plugin_writer, out_file, session,
                                     stream, media_map, progress,
                                     acc_out_dir, chat, start_ts, end_ts,
                                     account, names,
                                     should_cancel=should_cancel)
        _check_cancel(should_cancel)
        plugin_results[fi] = (one_fmt, out_file, written, p_stats.truncated)

    # 3. 按 job.fmts 原始顺序汇总输出
    truncated_details: dict = {}
    for fi in range(len(job.fmts)):
        one_fmt, out_file, written, trunc = (
            builtin_results[fi] if fi in builtin_results else plugin_results[fi])
        files.append(str(out_file))
        written_total += written
        truncated_by_fmt[one_fmt] = trunc
        if fi in builtin_results:
            w_obj = next(w for idx, _f, _of, w in opened if idx == fi)
            tids = getattr(w_obj, "truncated_ids", None)
            if trunc and tids:
                truncated_details[one_fmt] = {
                    "field": "rawContent" if one_fmt in ("html", "sqlite") else "content",
                    "count": trunc,
                    "sample_local_ids": tids,
                }
        if fi == 0 and stats_manifest is not None:
            stats_manifest.truncated = trunc
        progress(87, f"写入完成（{one_fmt}）: {written} 条")
        logger.detailed("export",
                        f"{logger.job_prefix()}写出完成 fmt={one_fmt} "
                        f"written={written} collected={count} "
                        f"messages={want_messages}")
        if want_messages and count and written != count:
            logger.warn("export",
                        f"[export] 条数对账不一致 (fmt={one_fmt}): 采集 {count} 条 vs 实际写出 "
                        f"{written} 条（可能有分片读取失败、消息缺失，详见上方日志）")
    job.truncated_details = truncated_details
    return files, written_total, truncated_by_fmt, stats_manifest


def _build_media_manifest(rec_subitems, want_media, want_voice, images, voices,
                          stickers, mo: _MediaOutcome) -> dict:
    """媒体完整性计数。未请求的类别 requested 记 0，而非实际采集数。"""
    out = {
        "images_requested": len(images) if want_media else 0,
        "images_ok": mo.images_ok,
        "voices_requested": len(voices) if want_voice else 0,
        "voices_ok": mo.voices_ok,
        "stickers_requested": len(stickers) if want_media else 0,
        "stickers_ok": mo.stickers_ok,
        # 视频/文件附件（msg/video、msg/file，明文未加密直接复制）：
        # skipped = 文件缺失（微信自动清理/未下载）+ 复制失败，不阻塞导出
        "videos_requested": mo.video_stats["requested"] if want_media else 0,
        "videos_ok": mo.video_stats["ok"],
        "videos_skipped": mo.video_stats["skipped"] if want_media else 0,
        "files_requested": mo.file_stats["requested"] if want_media else 0,
        "files_ok": mo.file_stats["ok"],
        "files_skipped": mo.file_stats["skipped"] if want_media else 0,
        # 合并转发子项留痕：语音子项已随 want_voice 导出（计入 voices_*）；
        # 视频子项有 md5 时已随直拷链路导出（计入 videos_*）；文件子项仅计数
        "record_subitem_voices": rec_subitems["voice"],
        "record_subitem_videos": rec_subitems["video"],
        "record_subitem_files": rec_subitems["file"],
    }
    if mo.image_failure_reasons:
        out["image_failure_reasons"] = mo.image_failure_reasons
    if mo.video_stats.get("failure_reasons"):
        out["video_failure_reasons"] = mo.video_stats["failure_reasons"]
    if mo.file_stats.get("failure_reasons"):
        out["file_failure_reasons"] = mo.file_stats["failure_reasons"]
    return out


def _write_export_manifest(job: _ExportJob, manifest: dict,
                           stats_manifest) -> None:
    """落盘 manifest.json 并留痕；写失败只告警，不影响导出产物。"""
    if stats_manifest is None:
        return
    try:
        (job.export_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=1),
            encoding="utf-8")
        logger.info("export",
                    f"[export] manifest.json 已生成: 引用解析 {stats_manifest.quote_ok}"
                    f"{'/失败 ' + str(stats_manifest.quote_fail) if stats_manifest.quote_fail else ''}, "
                    f"链接 {stats_manifest.link_ok}, 合并转发 {stats_manifest.record_count}"
                    f"（{stats_manifest.record_items} 条子消息）, 兜底文案 {stats_manifest.fallback_labels}")
        logger.detailed("export", f"type_counts={stats_manifest.type_counts}")
    except OSError as e:
        logger.warn("export", f"[export] manifest.json 写入失败: {e}")


def _pack_export(job: _ExportJob, export_result: dict):
    """按 pack 策略打包，返回 (zip_path, file_path, files_out)。

    export_result 是传给插件 after_zip 钩子的快照：zip 打包后目录被删除，
    钩子里只提供 zip 路径。"""
    zip_path = None
    file_path = export_result["file"]
    files_out = list(export_result["files"])
    if job.pack != "zip":
        return zip_path, file_path, files_out
    job.progress(92, "打包 zip…")
    zip_path = shutil.make_archive(
        str(job.root / f"{job.fname}_{'_'.join(job.fmts)}"), "zip",
        root_dir=job.export_dir)
    shutil.rmtree(job.export_dir, ignore_errors=True)
    # 目录已删，file 若仍指向目录内路径就是死链：「每会话一个 ZIP」
    # （pack="each" → 每会话 run_export(pack="zip")）模式下前端拿它
    # 渲染"下载文件"链接，点击必然 404。置空，前端对空值不渲染链接。
    file_path = None
    files_out = []
    export_result["file"] = None
    export_result["files"] = []
    # after_zip 钩子在目录删除之后运行，此时 export_dir 已不存在
    _run_after_export("after_zip", {
        **export_result, "export_dir": None, "zip": zip_path,
        "account": job.account, "chat": job.chat, "display": job.display,
        "progress": job.progress,
    })
    return zip_path, file_path, files_out


def run_export(acc_out_dir: Path, account: str, chat: str, display: str,
               fmt: "str | list[str]", start_ts=None, end_ts=None,
               want_messages=True, want_media=True, want_voice=False,
               want_avatars=True,
               export_root: Path = None, pack: str = "zip",
               folder_name: str = None,
               template: str | None = None,
               progress=lambda pct, msg: None,
               should_cancel=None,
               _pool: _SharedPool = None) -> dict:
    """单会话导出，五个阶段依次进行：

    1. 扫描：轻量采集元数据（条数/时间范围/发送者/媒体引用）
    2. 头像 → 3. 媒体（图片/语音/表情/视频/文件）
    4. 写文件：多内置格式在单次遍历内扇出写出
    5. 清单与打包：manifest.json → 插件钩子 → 按 pack 策略处理

    每个阶段边界检查一次 should_cancel；取消时已完成阶段的产物保留。"""
    t0 = time.time()
    _check_cancel(should_cancel)
    fmts = ([str(f).lower() for f in fmt] if isinstance(fmt, (list, tuple))
            else [str(fmt).lower()])
    job = _ExportJob(acc_out_dir=acc_out_dir, account=account, chat=chat,
                     display=display, fmts=fmts, start_ts=start_ts,
                     end_ts=end_ts, want_messages=want_messages,
                     want_media=want_media, want_voice=want_voice,
                     want_avatars=want_avatars, pack=pack, template=template,
                     progress=progress, should_cancel=should_cancel,
                     pool=_pool)
    progress(1, f"开始导出: 账号={account}, 会话={chat}, 格式={fmt}")
    logger.detailed(
        "export",
        f"{logger.job_prefix()}开始导出 chat={chat} fmt={fmt} "
        f"range=[{start_ts},{end_ts}] "
        f"messages={want_messages} media={want_media} voice={want_voice} "
        f"avatars={want_avatars}")

    # ── 1. 扫描：联系人缓存全流程只加载一次，供两遍扫描共用 ──
    now_dt = datetime.now()
    job.exported_at = now_dt.isoformat(timespec="seconds")
    job.names = _contact_names(acc_out_dir)
    progress(3, "扫描消息元数据…")
    activity: dict = {}
    (count, first_ts, last_ts, senders, images, voices, stickers,
     videos, file_refs, rec_subitems) = _collect_metadata(
        acc_out_dir, chat, start_ts, end_ts, account, job.names,
        should_cancel=should_cancel, activity_out=activity)
    job.count, job.senders = count, sorted(senders)
    job.members = [
        {"username": un, "displayName": job.names.get(un, un)}
        for un in job.senders if un
    ]
    # message_count / manifest written_count 都用单遍逻辑条数，不按格式数累加
    job.output_count = count if want_messages else 0
    progress(10, f"共 {count} 条消息，{len(images)} 张图片，{len(voices)} 条语音")
    logger.detailed(
        "export",
        f"扫描: msgs={count} images={len(images)} voices={len(voices)} "
        f"stickers={len(stickers)} videos={len(videos)} files={len(file_refs)} "
        f"record_subitems={rec_subitems} "
        f"senders={len(senders)} range=[{first_ts},{last_ts}]")

    # 输出目录：时间戳到毫秒——秒级精度下同一会话一秒内两次导出（批量/
    # 重试）会产生同名 zip，后者 make_archive 静默覆盖前者
    job.display = display or job.names.get(chat, chat) or chat
    safe = _safe_name(job.display)
    stamp = now_dt.strftime("%Y%m%d_%H%M%S_%f")[:-3]
    job.root = export_root or _paths.exports_root()
    job.export_dir = job.root / _safe_name(folder_name or f"{stamp}_{safe}")
    job.export_dir.mkdir(parents=True, exist_ok=True)
    job.fname = f"{safe}_{stamp}"
    job.session = {
        "wxid": chat, "nickname": job.names.get(chat, chat),
        "displayName": job.display,
        "type": "群聊" if chat.endswith("@chatroom") else "私聊",
        "platform": "wechat", "isGroup": chat.endswith("@chatroom"),
        "ownerId": account,
        "firstTimestamp": first_ts, "lastTimestamp": last_ts,
        "lastSelfTimestamp": activity.get("last_self_ts", 0),
        "lastPeerTimestamp": activity.get("last_peer_ts", 0),
        # 仅元数据模式不产出消息，会话头计数与之保持一致
        "messageCount": job.output_count,
    }

    # ── 2. 头像 ──
    avatar_map, stats_ava = _export_avatars(job)
    # ── 3. 媒体 ──
    mo = _export_media(job, images, voices, stickers, videos, file_refs,
                       file_sizes=activity.get("file_sizes"))
    # ── 4. 逐格式写出 ──
    files, written_total, truncated_by_fmt, stats_manifest = \
        _write_export_formats(job, avatar_map, mo.media_map)

    # ── 5. 清单与打包 ──
    # 完整性计数同时进 manifest 与返回值：pack="zip" 时 export_dir 会被
    # rmtree、manifest.json 随之消失，返回值是前端拿到计数的唯一通道。
    media_manifest = _build_media_manifest(
        rec_subitems, want_media, want_voice, images, voices, stickers, mo)
    manifest_payload = {
        "generator": GENERATOR, "export_version": EXPORT_VERSION,
        "created_at": job.exported_at,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "chat": chat, "display": job.display,
        "lastSelfTimestamp": activity.get("last_self_ts", 0),
        "lastPeerTimestamp": activity.get("last_peer_ts", 0),
        "members": job.members,
        # written_count 是单遍逻辑条数（多格式不翻倍）；written_total 是
        # 多格式实际写入总量（对账/排查用）
        "collected_count": count, "written_count": job.output_count,
        "written_total": written_total,
        "truncated": truncated_by_fmt,
        "files": files,
        "parse": stats_manifest.to_dict() if stats_manifest else {},
        "media": media_manifest,
        "avatar_count": stats_ava,
    }
    if job.truncated_details:
        manifest_payload["truncated_details"] = job.truncated_details
    _write_export_manifest(job, manifest_payload, stats_manifest)

    # 插件 after_export 的 before_zip 阶段必须在打包 **之前**运行：
    # zip 一旦生成会 rmtree 掉 export_dir，那之后只剩 zip 文件可操作。
    export_result = {
        "export_dir": str(job.export_dir),
        "file": files[0] if files else None,
        "files": list(files),
        "format": fmt, "pack": pack,
        "message_count": job.output_count,
        "written_total": written_total,
    }
    _run_after_export("before_zip", {
        **export_result, "account": account, "chat": chat,
        "display": job.display, "names": job.names, "media_map": mo.media_map,
        "progress": progress,
    })
    zip_path, file_path, files_out = _pack_export(job, export_result)

    progress(100, "导出完成")
    return {
        "export_dir": str(job.root) if pack == "zip" else str(job.export_dir),
        "zip": zip_path,
        "file": file_path,
        "files": files_out,
        "format": fmt, "pack": pack,
        "message_count": job.output_count, "written_total": written_total,
        "truncated": truncated_by_fmt,
        "parse": stats_manifest.to_dict() if stats_manifest else {},
        "media": media_manifest,
        "media_count": mo.images_ok + mo.voices_ok,
        "image_count": mo.images_ok, "voice_count": mo.voices_ok,
        "video_count": mo.video_stats["ok"],
        "file_count": mo.file_stats["ok"],
        "avatar_count": stats_ava,
        "duration_ms": int((time.time() - t0) * 1000),
    }


# ── 插件桥接（无插件时零开销）────────────────────────────────

def _plugin_export_format(fmt: str):
    """按 fmt 取插件声明的导出格式（内置格式优先，插件只补新格式）。"""
    try:
        from siwx.plugins import ensure_loaded, registry
        ensure_loaded()
        return registry.find_export_format(fmt)
    except Exception as e:
        logger.warn("plugin", f"导出格式查询失败: {e}")
        return None


def _run_plugin_writer(w, path, session, stream, media_map, progress,
                       acc_out_dir, chat, start_ts, end_ts, account, names,
                       should_cancel=None) -> int:
    """调用插件导出写入器。

    插件契约：`writer(path, ctx) -> int`（返回写入条数）。

    ctx 关键字段
    ------------
    stream : 惰性消息生成器（**导出形状**，非前端形状），每项字段：
             localId / platformMessageId / createTime / localType / typeName /
             rawContent / content / isSend / senderUsername / senderDisplayName /
             md5 / bubbleMd5 / voice / quote / link / mediaFile
             ``content`` 已按类型格式化（图片为 "[图片]" 等）。
    session / names / media_map / account / chat / start_ts / end_ts
    out_dir / progress / fmt / ext

    media_map 键为 (md5, localId, ts) 组合键（语音为 (\\x00voice, localId, ts)，
    见 _media_key/_voice_key）——旧版裸 localId 键在多分片会话下会跨分片撞号
    互挂图片。stream 只能迭代一次；需要多次遍历请自行 list() 缓存。
    """
    from siwx import logger as log
    plugin = w.meta.name if w.meta else "?"
    ctx = {
        "session": session, "stream": stream, "media_map": media_map,
        "account": account, "chat": chat, "start_ts": start_ts,
        "end_ts": end_ts, "names": names, "out_dir": str(acc_out_dir),
        "progress": progress, "fmt": w.fmt, "ext": w.ext,
        "should_cancel": should_cancel,
    }
    try:
        n = w.writer(path, ctx)
        _check_cancel(should_cancel)
        return int(n) if isinstance(n, (int, float)) else 0
    except Exception as e:
        log.error("plugin", f"{plugin} 导出格式 {w.fmt} 写入失败: {e}")
        raise


def _run_after_export(when: str, ctx: dict) -> None:
    """运行 when 阶段的插件后处理钩子（逐插件隔离，不阻塞导出）。"""
    try:
        from siwx.plugins import ensure_loaded, registry
        ensure_loaded()
        hooks = registry.after_export
    except Exception as e:
        logger.warn("plugin", f"after_export 钩子加载失败: {e}")
        return
    if not hooks:
        return
    from siwx import logger as log
    for _i, h in hooks.sorted_items():
        if (h.when or "before_zip") != when:
            continue
        plugin = h.meta.name if h.meta else (h.name or "?")
        try:
            h.run(dict(ctx))
        except Exception as e:
            log.warn("plugin", f"{plugin}.after_export({when}) 失败: {e}")


def run_export_multi(acc_out_dir: Path, account: str, chats: list,
                     fmt: "str | list[str]" = "json",
                     start_ts=None, end_ts=None,
                     want_messages=True, want_media=False, want_voice=False,
                     want_avatars=False,
                     export_root: Path = None, pack: str = "folder",
                     template: str | None = None,
                     progress=lambda pct, msg: None,
                     should_cancel=None) -> dict:
    """多会话批量导出。should_cancel：协作式取消探针——每个会话开始前、
    每个阶段检查点生效；取消是优雅停止，已完成会话的产物保留。"""
    t0 = time.time()
    n = max(len(chats), 1)
    # P3：毫秒级时间戳，防同秒批量导出目录名冲突（同因 as run_export）
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    root = Path(export_root or _paths.exports_root())
    total_dir = root / f"export_{stamp}"
    total_dir.mkdir(parents=True, exist_ok=True)
    progress(1, f"共 {n} 个会话 · 输出目录 {total_dir.name}/ · 打包={pack}")

    results, ok_n = [], 0
    cancelled = False
    shared_pool = _SharedPool()
    try:
        for i, item in enumerate(chats):
            if should_cancel is not None and should_cancel():
                cancelled = True
                progress(int(100 * i / n), f"已取消（完成 {i}/{n}）")
                break
            chat = item.get("chat") if isinstance(item, dict) else str(item)
            display = (item.get("display") or "") if isinstance(item, dict) else ""
            base, endp = int(100 * i / n), int(100 * (i + 1) / n)

            def sub(pct, msg, _b=base, _e=endp, _i=i):
                progress(_b + int(pct * (_e - _b) / 100), f"[{_i + 1}/{n}] {msg}")

            try:
                res = run_export(acc_out_dir, account, chat, display, fmt,
                                 start_ts, end_ts,
                                 want_messages=want_messages,
                                 want_media=want_media,
                                 want_voice=want_voice,
                                 want_avatars=want_avatars,
                                 export_root=total_dir,
                                 folder_name=f"{i + 1:02d}_{display or chat}",
                                 pack=("zip" if pack == "each" else "none"),
                                 template=template,
                                 progress=sub,
                                 should_cancel=should_cancel,
                                 _pool=shared_pool)
                ok_n += 1
                files_out = list(res.get("files") or [])
                if res.get("file"):
                    files_out.append(res["file"])
                # 产物总大小：报告里给个数，前端就能标"哪个会话拖慢/撑大了导出"
                size_bytes = 0
                for f in files_out:
                    try:
                        size_bytes += Path(f).stat().st_size
                    except OSError:
                        pass  # 产物文件可能已被移动或无权读取，不影响大小统计
                results.append({"chat": chat, "display": display or chat,
                                "message_count": res.get("message_count", 0),
                                "media_count": res.get("media_count", 0),
                                "image_count": res.get("image_count", 0),
                                "voice_count": res.get("voice_count", 0),
                                "video_count": res.get("video_count", 0),
                                "file_count": res.get("file_count", 0),
                                "avatar_count": res.get("avatar_count", 0),
                                "file": res.get("file"),
                                "files": res.get("files", []),
                                "size_bytes": size_bytes,
                                "duration_ms": res.get("duration_ms", 0),
                                # 审计 B1：完整性计数逐会话抄传（truncated 此前
                                # 缺失导致前端截断提示在批量路径是死信号）
                                "parse": res.get("parse") or {},
                                "media": res.get("media") or {},
                                "truncated": res.get("truncated") or {}})
                progress(endp, f"[{i + 1}/{n}] √ {display or chat} ({res.get('message_count', 0)} 条)")
            except ExportCancelled:
                cancelled = True
                progress(endp, f"[{i + 1}/{n}] 已取消（会话 {display or chat} 未完成）")
                break
            except Exception as e:
                logger.error("export",
                             f"{logger.job_prefix()}会话导出失败 chat={chat}: "
                             f"{type(e).__name__}: {e}")
                results.append({"chat": chat, "display": display or chat, "error": str(e)})
                progress(endp, f"[{i + 1}/{n}] × {display or chat}: {e}")
    finally:
        shared_pool.close()

    index_html = None
    if not cancelled and pack != "each":
        try:
            from siwx.html_template import write_export_index
            idx_path = write_export_index(total_dir, results)
            if idx_path is not None:
                index_html = str(idx_path)
        except OSError as e:
            logger.warn("export", f"生成导出总览 index.html 失败: {e}")

    zip_path, zips = None, []
    if not cancelled:
        if pack == "each":
            zips = sorted(str(p) for p in total_dir.glob("*.zip"))
            progress(97, f"每会话 zip 共 {len(zips)} 个")
        elif pack == "single":
            progress(96, "打包整体 zip…")
            try:
                zip_path = shutil.make_archive(str(root / total_dir.name), "zip",
                                               root_dir=total_dir)
            except Exception as e:
                # 打包失败时全部会话产物已完整落在 total_dir：把目录随异常
                # 带回（server 塞进 _job["export_dir"]，/api/job 透传），前端
                # 失败分支据此渲染「打开目录」，而不是只给"失败 + 重试"。
                try:
                    e.export_dir = str(total_dir)
                except Exception:
                    pass  # 异常对象可能不允许动态挂载属性，继续原样抛出
                raise
            progress(98, f"zip 完成: {Path(zip_path).stat().st_size / 1048576:.1f} MB")

    progress(100, "已取消，已完成部分保留" if cancelled else "导出完成")
    zip_size = None
    if zip_path:
        try:
            zip_size = Path(zip_path).stat().st_size
        except OSError:
            zip_size = None
    # 审计 B1：完整性计数跨会话聚合——parse 各键求和（type_counts 按二级键
    # 合并）、media 各项 requested/ok/skipped 求和、truncated 按格式求和
    # （前端 Object.entries 过滤 >0，求和后口径不变）
    return {
        "total_dir": str(total_dir), "index_html": index_html,
        "zip": zip_path, "zips": zips,
        "zip_size": zip_size,
        "pack": pack, "format": fmt, "sessions": results, "ok_count": ok_n,
        "cancelled": cancelled,
        "message_count": sum(r.get("message_count", 0) for r in results),
        "media_count": sum(r.get("media_count", 0) for r in results),
        "image_count": sum(r.get("image_count", 0) for r in results),
        "voice_count": sum(r.get("voice_count", 0) for r in results),
        "video_count": sum(r.get("video_count", 0) for r in results),
        "file_count": sum(r.get("file_count", 0) for r in results),
        "avatar_count": sum(r.get("avatar_count", 0) for r in results),
        "parse": _merge_count_dicts(r.get("parse") for r in results),
        "media": _merge_count_dicts(r.get("media") for r in results),
        "truncated": _merge_count_dicts(r.get("truncated") for r in results),
        "duration_ms": int((time.time() - t0) * 1000),
    }
