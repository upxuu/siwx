"""导出媒体阶段：头像、图片并行/串行解密、语音、视频、文件、表情。"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from siwx import logger, media, sns_cdn, voice
from siwx.db_utils import open_readonly_db
from siwx.media_worker import (
    decrypt_one_worker as _decrypt_one,
    media_key as _media_key,
    try_decrypt_image as _try_decrypt,
)

from .common import (
    ExportCancelled,
    _STICKER_MAX_BYTES,
    _ExportJob,
    _MediaOutcome,
    _check_cancel,
    _file_key,
    _safe_name,
    _video_key,
    _voice_key,
    _vpost_key,
)


def collect_avatars(acc_out_dir: Path, usernames: list, dest: Path, progress=None,
                    should_cancel=None):
    """从 head_image.db 提取头像 → avatars/<md5(username)>.jpg。

    审计 §4.1：写失败原为未处理异常，会让 run_export 的头像阶段整体崩溃；
    现逐条包 try + 计数，结束时汇总一条 detailed。

    P3-7：连接与查询同样包 `sqlite3.Error`——head_image.db 损坏/被占用时
    只降级为「没有头像」（返回已收集的 mapping），不再让整个会话导出失败。"""
    db = acc_out_dir / "head_image" / "head_image.db"
    mapping = {}
    if not db.is_file():
        logger.detailed("export", f"头像库不存在: {db.name}")
        return mapping
    hit = fail = 0
    try:
        with open_readonly_db(db) as conn:
            for i, un in enumerate(usernames):
                if should_cancel is not None and should_cancel():
                    raise ExportCancelled("导出已取消")
                row = conn.execute(
                    "SELECT image_buffer FROM head_image WHERE username=?", (un,)).fetchone()
                if row and row[0]:
                    fn = hashlib.md5(un.encode()).hexdigest() + ".jpg"
                    try:
                        (dest / fn).write_bytes(row[0])
                        mapping[un] = f"avatars/{fn}"
                        hit += 1
                    except OSError as e:
                        fail += 1
                        logger.detailed("export", f"头像写入失败 username={un}: {e}")
                if (i + 1) % 50 == 0 and progress:
                    progress(0, f"头像 {i + 1}/{len(usernames)}")
    except sqlite3.Error as e:
        # 库损坏（file is not a database）/被锁：保留已收集的头像，继续导出
        logger.warn("export",
                    f"头像库读取失败，本次导出降级为无头像"
                    f"（已收集 {len(mapping)} 个，用户数 {len(usernames)}）: "
                    f"{db.name}: {e}")
    logger.detailed("export",
                    f"头像提取: db_exists=True 用户数={len(usernames)} "
                    f"命中={hit} 写失败={fail}")
    return mapping


def _log_media_failures(kind: str, failures: list, total: int) -> dict:
    """聚合记录媒体失败（原因分布 + 逐条定位明细），返回原因分布 dict。"""
    if not failures:
        return {}
    reasons = {}
    for _md5, _lid, _ts, r in failures:
        reasons[r] = reasons.get(r, 0) + 1
    top = "; ".join(f"{k} ×{v}" for k, v in
                    sorted(reasons.items(), key=lambda kv: -kv[1])[:3])
    logger.warn("export",
                f"[export] {kind}处理失败 {len(failures)}/{total}: {top}")
    for md5, local_id, ts, reason in failures:
        logger.detailed("export",
                        f"{kind}失败 local_id={local_id} ts={ts} "
                        f"md5={(md5 or '')[:8]} {reason}",
                        ring=False)
    return reasons


class _SharedPool:
    """跨会话复用的懒创建进程池：多会话导出只冷启动一次 worker 子进程。

    池大小按首次 wanted 创建并只增不减：后续会话需要更多 worker 时终止旧池
    并按更大的 n 重建；需要更少或相等时直接复用既有池，避免频繁重启开销。"""

    def __init__(self, max_workers: int = 8):
        self._max_workers = max_workers
        self._pool = None
        self._size = 0

    def get(self, wanted: int):
        n = min(os.cpu_count() or 4, wanted, self._max_workers)
        if n <= 1:
            return None
        if self._pool is not None and self._size >= n:
            return self._pool
        if self._pool is not None:
            # 已有池小于本次所需：终止后按更大的 n 重建（只增不减，避免抖动）
            self.terminate()
        from multiprocessing import Pool
        self._pool = Pool(n)
        self._size = n
        return self._pool

    def terminate(self) -> None:
        if self._pool is not None:
            try:
                self._pool.terminate()
                self._pool.join()
            finally:
                self._pool = None
                self._size = 0

    def close(self) -> None:
        if self._pool is not None:
            try:
                self._pool.close()
                self._pool.join()
            finally:
                self._pool = None
                self._size = 0


def _decrypt_media_parallel(acc_out_dir, account, chat, images, dest, progress=None,
                            should_cancel=None, pool: _SharedPool = None,
                            reasons_out: dict | None = None):
    """并行解密媒体图片。CPU 密集型 AES → 多进程池。

    images 每项是 (md5, bubble_md5, local_id, ts, msg_chat)——msg_chat 是该
    媒体所属的会话（顶层消息就是 chat；合并转发子项可能是原始消息所在的
    另一个会话，issue #31），attach/Bubble/Thumb 三级来源都按它定位。
    should_cancel：协作式取消探针，在结果消费循环里逐批检查。
    """
    dest.mkdir(parents=True, exist_ok=True)
    if not images:
        return {}

    # 任务元组：(acc_dir, account, chat, md5, bubble_md5, local_id, ts, dst)
    # chat / ts 必须带上：media.get_image() 的 attach 原图目录、Bubble 气泡缓存、
    # Thumb 缩略图三级来源都依赖它们，缺了就只剩 hardlink 一条路，大量图片解不出。
    tasks = []
    for i, (md5, bubble_md5, local_id, ts, msg_chat) in enumerate(images):
        fn = f"{i:04d}_{(md5 or 'img')[:12]}.jpg"
        dst = dest / fn
        tasks.append((str(acc_out_dir), account, msg_chat or chat, md5, bubble_md5,
                      local_id, ts, str(dst)))

    # 多进程并行解密
    n = min(os.cpu_count() or 4, len(tasks), 8)
    if n <= 1:
        # 串行兜底
        return _decrypt_media_serial(acc_out_dir, account, chat, images, dest,
                                     progress, should_cancel=should_cancel,
                                     reasons_out=reasons_out)

    media_map = {}
    failures = []

    def _consume(pool_obj, own_pool: bool):
        for i, result in enumerate(pool_obj.imap_unordered(_decrypt_one, tasks)):
            if should_cancel is not None and should_cancel():
                if own_pool:
                    pool_obj.terminate()
                else:
                    pool.terminate()
                raise ExportCancelled("媒体解密已取消")
            key, rel_path, ok, reason = result
            if ok:
                media_map[key] = rel_path
            else:
                # 失败项与串行分支同形 (md5, local_id, ts, reason)：key 即
                # _media_key(md5, bubble_md5, local_id, ts)，自带定位信息
                failures.append((*key, reason))
            if (i + 1) % 10 == 0 and progress:
                progress(0, f"媒体 {i + 1}/{len(images)}")

    shared = pool.get(len(tasks)) if pool is not None else None
    if shared is not None:
        _consume(shared, False)
    else:
        from multiprocessing import Pool
        with Pool(n) as local_pool:
            _consume(local_pool, True)
    reasons = _log_media_failures("图片", failures, len(images))
    if reasons_out is not None:
        reasons_out.update(reasons)
    return media_map


def _decrypt_media_serial(acc_out_dir, account, chat, images, dest, progress=None,
                          should_cancel=None, reasons_out: dict | None = None):
    """串行解密（单核兜底）。"""
    media_map = {}
    failures = []
    for i, (md5, bubble_md5, local_id, ts, msg_chat) in enumerate(images):
        if should_cancel is not None and should_cancel():
            raise ExportCancelled("媒体解密已取消")
        fn = f"{i:04d}_{(md5 or 'img')[:12]}.jpg"
        dst = dest / fn
        out, reason = _try_decrypt(acc_out_dir, account, msg_chat or chat, md5,
                                   bubble_md5, local_id, ts, dst)
        if out:
            media_map[_media_key(md5, bubble_md5, local_id, ts)] = f"media/{out.name}"
        else:
            failures.append((*_media_key(md5, bubble_md5, local_id, ts), reason))
        if (i + 1) % 10 == 0 and progress:
            progress(0, f"媒体 {i + 1}/{len(images)}")
    reasons = _log_media_failures("图片", failures, len(images))
    if reasons_out is not None:
        reasons_out.update(reasons)
    return media_map


def _export_voice_media(acc_out_dir, account, chat, voices, dest, progress=None,
                        should_cancel=None):
    """导出语音媒体：优先 WAV，缺少解码器时保留 SILK。

    voices 各项为 (local_id, svr_id, ts, chat)：chat 缺省回落到当前导出
    会话（顶层语音）；合并转发语音子项（P2-3）带原始消息所在会话。
    """
    dest.mkdir(parents=True, exist_ok=True)
    media_map = {}
    failures = []
    for i, (local_id, svr_id, ts, *rest) in enumerate(voices):
        if should_cancel is not None and should_cancel():
            raise ExportCancelled("语音导出已取消")
        vchat = rest[0] if rest else chat
        out, reason = _try_export_voice(acc_out_dir, vchat or chat, local_id,
                                        svr_id, ts,
                                        dest / f"voice_{i:04d}_{local_id or 'msg'}")
        if out:
            media_map[_voice_key(local_id, ts)] = f"media/{out.name}"
        else:
            # 语音无 md5，首元组位留空（_log_media_failures 的定位口径统一）
            failures.append(("", local_id, ts, reason))
        if (i + 1) % 10 == 0 and progress:
            progress(0, f"语音 {i + 1}/{len(voices)}")
    _log_media_failures("语音", failures, len(voices))
    return media_map


def _account_msg_root(account: str):
    """msg/video、msg/file 所在的账号数据根（复用 media_backup 的定位链路）。

    失败返回 None——账号数据目录不存在（如纯解密产物目录）时视频/文件
    附件按"全部缺失"计数，不阻塞导出。
    """
    try:
        from siwx.media_backup import _account_root
        return _account_root(account)
    except Exception as e:  # noqa: BLE001 定位失败等同目录不存在
        logger.detailed("export", f"账号数据目录定位失败: {type(e).__name__}: {e}")
        return None


def _export_video_media(account, videos, media_map, dest, progress=None,
                        should_cancel=None):
    """复制消息引用的视频附件（msg/video/**，明文 MP4 未加密）→ media/。

    复用 media_backup 的原子复制链路（_atomic_copyfile：源文件只读，
    copyfile 不拷元数据 + .part 原子落盘）。定位键 = enrich_message_row 提取
    的视频 md5（优先 packed_info_data field 8，其次 packed 首枚 32hex，最后才
    回退 XML <videomsg md5=...>）↔ 磁盘文件名 <md5>.mp4。文件缺失（微信自动清理旧视频正文）按 skipped 计数留痕，
    不阻塞导出。返回 {"requested", "ok", "skipped"}。

    索引复用 media.video_index：它与网页预览（api_chat.media_video）同口径，
    合并全部账号数据根、同 md5 取**更大**的文件。旧实现只扫单个根且用
    setdefault「先到先得」——换盘/迁移残留或中断下载的半成品可能顶掉完整
    文件，导致同一视频"网页里清楚、导出却糊"（issue #51 反馈的副本问题）。
    """
    from siwx import exporter as _exporter

    stats = {"requested": len(videos), "ok": 0, "skipped": 0}
    if not videos:
        return stats
    dest.mkdir(parents=True, exist_ok=True)
    try:
        from siwx import media as _media
        root = _exporter._account_msg_root(account)
        index = _media.video_index(
            account, extra_roots=(root,) if root is not None else ())
    except Exception as e:  # noqa: BLE001 索引失败等同全部缺失，不阻塞导出
        index = {}
        logger.detailed("export", f"视频索引构建失败: {type(e).__name__}: {e}")
    failures = []
    for i, (md5, local_id, ts) in enumerate(videos):
        if should_cancel is not None and should_cancel():
            raise ExportCancelled("视频导出已取消")
        ent = index.get((md5 or "").lower()) or {}
        src = ent.get("video")
        if src is None:
            stats["skipped"] += 1
            failures.append((md5, local_id, ts,
                             "视频文件未找到（可能已被微信自动清理）"))
            continue
        dst = dest / f"video_{i:04d}_{(md5 or 'vid')[:12]}.mp4"
        try:
            from siwx.media_backup import _atomic_copyfile
            _atomic_copyfile(src, dst)
        except Exception as e:  # noqa: BLE001 单文件失败不阻塞导出
            stats["skipped"] += 1
            failures.append((md5, local_id, ts, f"{type(e).__name__}: {e}"))
            continue
        stats["ok"] += 1
        media_map[_video_key(md5, local_id, ts)] = f"media/{dst.name}"
        # 海报成对拷贝（可选）：名字与视频本体同前缀，缺了不影响导出
        tsrc = ent.get("thumb")
        if tsrc is not None:
            tdst = dest / f"video_{i:04d}_{(md5 or 'vid')[:12]}_thumb.jpg"
            try:
                _atomic_copyfile(tsrc, tdst)
                media_map[_vpost_key(local_id, ts)] = f"media/{tdst.name}"
            except Exception as e:  # noqa: BLE001 海报可选，失败只留痕
                logger.detailed("media", f"视频海报拷贝失败 "
                                         f"md5={(md5 or '')[:8]}: {e}", ring=False)
        if (i + 1) % 50 == 0 and progress:
            progress(0, f"视频 {i + 1}/{len(videos)}")
    reasons = _log_media_failures("视频", failures, len(videos))
    if reasons:
        stats["failure_reasons"] = reasons
    return stats


def _pick_file_candidate(title: str, expected_size: int | None, ts: int,
                         by_name: dict, by_size: dict):
    """同名文件消歧：精确文件名 → 字节大小 → 月份目录 → 最大副本；
    同名缺失时再按微信重命名规律 stem(N).ext / stem_N.ext + 精确大小回退。"""
    month = datetime.fromtimestamp(ts).strftime("%Y-%m") if ts else ""
    cands = list(by_name.get(title) or ())
    safe_t = _safe_name(title)
    if safe_t != title:
        for p in by_name.get(safe_t) or ():
            if p not in cands:
                cands.append(p)
    if not cands and expected_size and expected_size > 0:
        stem = Path(title).stem
        suffix = Path(title).suffix.lower()
        dup_re = re.compile(rf"^{re.escape(stem)}(?:\(\d+\)|_\d+)$", re.I)
        for p in by_size.get(expected_size) or ():
            if p.suffix.lower() == suffix and dup_re.match(p.stem):
                cands.append(p)
    if not cands:
        return None

    def _score(p: Path):
        try:
            sz = p.stat().st_size
        except OSError:
            sz = -1
        size_match = 1 if (expected_size is not None and sz == expected_size) else 0
        month_match = 1 if (month and month in p.parts) else 0
        return (size_match, month_match, sz)

    return max(cands, key=_score)


def _export_file_media(account, file_refs, media_map, dest, progress=None,
                       should_cancel=None, file_sizes: dict | None = None):
    """复制消息引用的文件附件（msg/file/**，未加密）→ media/file_<序号>_<安全名>。

    合并全部账号数据根，按精确文件名 → (精确大小, 月份目录) → 最大副本消歧；
    同名缺失时按 stem(N).ext / stem_N.ext + 精确大小回退。缺失/复制失败按
    skipped 计数留痕。"""
    from siwx import exporter as _exporter

    stats = {"requested": len(file_refs), "ok": 0, "skipped": 0}
    if not file_refs:
        return stats
    dest.mkdir(parents=True, exist_ok=True)
    roots = []
    try:
        roots.extend(media._wechat_data_roots(account))
    except Exception as e:  # noqa: BLE001 多根枚举失败回退单根
        logger.detailed("export", f"多数据根定位失败: {type(e).__name__}: {e}")
    single = _exporter._account_msg_root(account)
    if single is not None and single not in roots:
        roots.append(single)

    by_name: dict[str, list[Path]] = {}
    by_size: dict[int, list[Path]] = {}
    seen_roots = set()
    for root in roots:
        try:
            rk = str(Path(root).resolve()).casefold()
        except OSError:
            rk = str(root).casefold()
        if rk in seen_roots:
            continue
        seen_roots.add(rk)
        file_root = Path(root) / "msg" / "file"
        if not file_root.is_dir():
            continue
        # 与 media_backup.backup_files 同口径：跳过 "." 开头的元数据文件
        for f in file_root.rglob("*"):
            if f.is_file() and not f.name.startswith("."):
                by_name.setdefault(f.name, []).append(f)
                try:
                    by_size.setdefault(f.stat().st_size, []).append(f)
                except OSError:
                    continue  # 并发删除或权限受限的文件跳过大小索引

    failures = []
    for i, ref in enumerate(file_refs):
        if should_cancel is not None and should_cancel():
            raise ExportCancelled("文件附件导出已取消")
        title, local_id, ts = ref[0], ref[1], ref[2]
        expected_size = (ref[3] if len(ref) > 3
                         else (file_sizes or {}).get((local_id, ts)))
        src = _pick_file_candidate(title, expected_size, ts, by_name, by_size)
        if src is None:
            stats["skipped"] += 1
            failures.append((title, local_id, ts, "附件文件未找到（可能已被清理或未下载）"))
            continue
        dst = dest / f"file_{i:04d}_{_safe_name(title) or 'file'}"
        try:
            from siwx.media_backup import _atomic_copyfile
            _atomic_copyfile(src, dst)
        except Exception as e:  # noqa: BLE001 单文件失败不阻塞导出
            stats["skipped"] += 1
            failures.append((title, local_id, ts, f"{type(e).__name__}: {e}"))
            continue
        stats["ok"] += 1
        media_map[_file_key(local_id, ts)] = f"media/{dst.name}"
        if (i + 1) % 50 == 0 and progress:
            progress(0, f"文件 {i + 1}/{len(file_refs)}")
    reasons = _log_media_failures("文件", failures, len(file_refs))
    if reasons:
        stats["failure_reasons"] = reasons
    return stats


def _try_export_voice(acc_dir, chat, local_id, svr_id, ts, dst_base):
    """读取并尝试转码一条语音。成功返回 (实际写出的 Path, "")，失败返回 (None, 原因)。

    转码失败不算失败：无本地解码器时保留清理后的 SILK 原文，供用户后续转换。"""
    try:
        body, info = voice.get_voice(Path(acc_dir), chat=chat or "",
                                     local_id=local_id or 0,
                                     svr_id=int(svr_id or 0), ts=ts or 0)
        if body is None:
            return None, "语音数据未找到"
        wav, meta = voice.transcode_voice(body, "wav")
        if wav is not None:
            dst = Path(dst_base).with_suffix(".wav")
            dst.write_bytes(wav)
            return dst, ""
        # 无本地解码器时不阻塞导出，保留清理后的 SILK 原文，供用户后续转换。
        dst = Path(dst_base).with_suffix(".silk")
        dst.write_bytes(body)
        return dst, ""
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def _export_sticker_media(dest, stickers, media_map, progress=None,
                          should_cancel=None):
    """CDN 下载兜底导出动画表情，写好的映射并入 media_map。"""
    dest.mkdir(parents=True, exist_ok=True)
    todo = [(md5, bm, lid, ts, url) for md5, bm, lid, ts, url in stickers
            if url and sns_cdn.is_wechat_cdn(url)
            and _media_key(md5, bm, lid, ts) not in media_map]
    if not todo:
        return 0
    failures = []
    ok = 0
    for i, (md5, bm, lid, ts, url) in enumerate(todo):
        if should_cancel is not None and should_cancel():
            raise ExportCancelled("表情导出已取消")
        try:
            r = sns_cdn.fetch_emoji({"url": url}, timeout=15.0)
        except Exception as e:  # noqa: BLE001
            r = {"ok": False, "data": None, "ext": None,
                 "error": f"{type(e).__name__}: {e}"}
        if r.get("ok") and r.get("data") and len(r["data"]) <= _STICKER_MAX_BYTES:
            dst = dest / f"emoji_{i:04d}_{(md5 or 'stk')[:12]}.{r['ext']}"
            try:
                dst.write_bytes(r["data"])
                media_map[_media_key(md5, bm, lid, ts)] = f"media/{dst.name}"
                ok += 1
            except OSError as e:
                failures.append((md5 or bm or "", lid, ts,
                                 f"{type(e).__name__}: {e}"))
        else:
            failures.append((md5 or bm or "", lid, ts,
                             r.get("error") or "表情下载失败"))
        if (i + 1) % 10 == 0 and progress:
            progress(0, f"表情 {i + 1}/{len(todo)}")
    _log_media_failures("表情", failures, len(todo))
    return ok


def _export_avatars(job: _ExportJob):
    """提取发送者头像到 export_dir/avatars，返回 (avatar_map, 头像数)。

    没有消息时 senders 为空，整段跳过。"""
    if not (job.want_avatars and job.count > 0):
        return {}, 0
    from siwx import exporter as _exporter

    _check_cancel(job.should_cancel)
    job.progress(15, "提取头像…")
    dest = job.export_dir / "avatars"
    dest.mkdir(exist_ok=True)
    avatar_map = _exporter.collect_avatars(job.acc_out_dir, list(job.senders), dest,
                                           job.progress, should_cancel=job.should_cancel)
    n = len(avatar_map)
    job.progress(30, f"头像 {n}/{len(job.senders)}")
    return avatar_map, n


def _export_media(job: _ExportJob, images, voices, stickers, videos,
                  file_refs, file_sizes: dict | None = None) -> _MediaOutcome:
    """媒体阶段：图片并行解密、语音转 WAV、表情 CDN 下载兜底、视频/文件复制。

    各类媒体依次处理并分别推进进度；缺失的视频/文件附件记 skipped，
    不阻塞导出。"""
    out = _MediaOutcome(media_map={})
    progress, should_cancel = job.progress, job.should_cancel
    acc_out_dir, account, chat = job.acc_out_dir, job.account, job.chat
    want_media, want_voice = job.want_media, job.want_voice
    if not ((want_media and (images or stickers or videos or file_refs))
            or (want_voice and voices)):
        return out
    from siwx import exporter as _exporter

    _check_cancel(should_cancel)
    media_dest = job.export_dir / "media"
    img_total = len(images) if want_media else 0
    voice_total = len(voices) if want_voice else 0
    if want_media and images:
        progress(35, f"解密图片（{len(images)} 张）…")
        image_map = _exporter._decrypt_media_parallel(acc_out_dir, account, chat, images,
                                                      media_dest, progress,
                                                      should_cancel=should_cancel,
                                                      pool=job.pool,
                                                      reasons_out=out.image_failure_reasons)
        out.media_map.update(image_map)
        out.images_ok = len(image_map)
    if want_voice and voices:
        _check_cancel(should_cancel)
        progress(55, f"转码语音（{len(voices)} 条）…")
        voice_map = _exporter._export_voice_media(acc_out_dir, account, chat, voices,
                                                  media_dest, progress,
                                                  should_cancel=should_cancel)
        out.media_map.update(voice_map)
        out.voices_ok = len(voice_map)
    if want_media and stickers:
        _check_cancel(should_cancel)
        progress(65, f"下载表情（{len(stickers)} 个）…")
        out.stickers_ok = _exporter._export_sticker_media(media_dest, stickers,
                                                          out.media_map, progress,
                                                          should_cancel=should_cancel)
    if want_media and videos:
        _check_cancel(should_cancel)
        progress(66, f"复制视频（{len(videos)} 个）…")
        out.video_stats = _exporter._export_video_media(account, videos, out.media_map,
                                                        media_dest, progress,
                                                        should_cancel=should_cancel)
    if want_media and file_refs:
        _check_cancel(should_cancel)
        progress(68, f"复制文件附件（{len(file_refs)} 个）…")
        out.file_stats = _exporter._export_file_media(account, file_refs, out.media_map,
                                                      media_dest, progress,
                                                      should_cancel=should_cancel,
                                                      file_sizes=file_sizes)
    progress(70, f"媒体处理完成: 图片 {out.images_ok}/{img_total}，"
                 f"语音 {out.voices_ok}/{voice_total}，"
                 f"表情 {out.stickers_ok}/{len(stickers) if want_media else 0}，"
                 f"视频 {out.video_stats['ok']}/{out.video_stats['requested']}，"
                 f"文件 {out.file_stats['ok']}/{out.file_stats['requested']}")
    logger.detailed(
        "export",
        f"媒体完成 img={out.images_ok}/{img_total} "
        f"voice={out.voices_ok}/{voice_total} "
        f"sticker={out.stickers_ok}/{len(stickers) if want_media else 0} "
        f"video={out.video_stats['ok']}/{out.video_stats['requested']}"
        f"(skip={out.video_stats['skipped']}) "
        f"file={out.file_stats['ok']}/{out.file_stats['requested']}"
        f"(skip={out.file_stats['skipped']})")
    return out
