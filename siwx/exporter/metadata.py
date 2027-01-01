"""第一遍元数据扫描与消息媒体回填（含合并转发递归子项）。"""
from __future__ import annotations

from siwx import logger, media
from siwx.media_worker import media_key as _media_key

from .common import (
    ExportCancelled,
    _check_cancel,
    _extract_file_ref,
    _file_key,
    _video_key,
    _voice_key,
    _vpost_key,
)


def _collect_metadata(acc_out_dir, chat, start_ts, end_ts, account, names=None,
                      should_cancel=None, activity_out: dict | None = None):
    """第一遍：轻量扫描，只采集计数/发送者/媒体引用。内存 O(发送者数 + 媒体数)。"""
    from siwx import exporter as _exporter

    stream_fn = _exporter.message_stream
    senders = set()
    images = []       # (md5, bubble_md5, localId, ts, srcChat) 引用
    image_seen = set()  # 按 _media_key 去重，使 images_requested 与 media_map 同口径
    voices = []       # (localId, serverId, ts, chat) 引用
    voice_seen = set()  # (chat, localId, ts) 去重——原始语音消息在本会话时，
                        # 顶层消息与合并转发子项会采到同一条语音
    stickers = []     # (md5, bubble_md5, localId, ts, cdnurl) 引用
    videos = []       # (md5, localId, ts) 引用（msg/video 按内容 md5 命名）
    file_refs = []    # (title, localId, ts) 引用（保持 3 元组兼容；大小另存 activity_out["file_sizes"]）
    file_sizes = {}   # (localId, ts) -> totallen
    rec_subitems = {"voice": 0, "video": 0, "file": 0}  # P2-3 子项计数留痕
    count = 0
    first_ts = last_ts = 0
    last_self_ts = last_peer_ts = 0
    _check_cancel(should_cancel)
    for msg in stream_fn(acc_out_dir, chat, start_ts, end_ts, account, names):
        count += 1
        if should_cancel is not None and count % 200 == 1 and should_cancel():
            raise ExportCancelled("导出已取消")
        ts = msg["createTime"] or 0
        if count == 1:
            first_ts = ts
        last_ts = ts
        if msg.get("localType") not in (10000, 10002):
            if msg.get("isSend"):
                last_self_ts = ts
            else:
                last_peer_ts = ts
        if msg.get("senderUsername"):
            senders.add(msg["senderUsername"])
        if msg.get("md5") or msg.get("bubbleMd5"):
            ik = _media_key(msg.get("md5"), msg.get("bubbleMd5"),
                            msg["localId"], ts)
            if ik not in image_seen:
                image_seen.add(ik)
                images.append((msg.get("md5"), msg.get("bubbleMd5"),
                               msg["localId"], ts, chat))
        # 合并转发子项里的图片/表情（issue #31）：定位键用原始消息的
        # local_id/create_time，原始消息可能属于别的会话（跨会话转发），
        # attach 目录必须按 srcChat 算
        if msg.get("record"):
            for it in _iter_record_media(msg["record"]):
                rlid = it.get("srcLocalId") or 0
                rts = it.get("srcCreateTime") or 0
                ik = _media_key(it.get("md5"), it.get("bubbleMd5"), rlid, rts)
                if ik not in image_seen:
                    image_seen.add(ik)
                    images.append((it.get("md5"), it.get("bubbleMd5"),
                                   rlid, rts, it.get("srcChat") or chat))
            # 语音子项走 get_voice(svr_id=fromnewmsgid) 链路补齐；
            # 视频子项有 md5 时随直拷链路导出；文件子项仅计数留痕。
            for it in _iter_record_items(msg["record"]):
                kind = it.get("kind")
                dtype = str(it.get("datatype") or "")
                if kind == "voice" or dtype == "34":
                    rec_subitems["voice"] += 1
                    v_chat = it.get("srcChat") or chat
                    v_lid = it.get("srcLocalId") or 0
                    v_ts = it.get("srcCreateTime") or 0
                    vk = (v_chat, v_lid, v_ts)
                    if vk not in voice_seen:
                        voice_seen.add(vk)
                        voices.append((v_lid, it.get("srcMsgId") or 0,
                                       v_ts, v_chat))
                elif kind == "video" or dtype == "4":
                    rec_subitems["video"] += 1
                    # 子项视频随直拷链路导出：md5 由 resolver 从原始消息行
                    # 回填（enrich 对 43 行统一提取），定位只需账号根目录
                    if it.get("md5"):
                        videos.append((it["md5"],
                                       it.get("srcLocalId") or 0,
                                       it.get("srcCreateTime") or 0))
                elif kind == "file" or dtype == "6":
                    rec_subitems["file"] += 1
        if msg.get("localType") == 34:
            vk = (chat, msg["localId"], ts)
            if vk not in voice_seen:
                voice_seen.add(vk)
                voices.append((msg["localId"],
                               msg.get("platformMessageId") or "", ts, chat))
        if msg.get("localType") == 47:
            url = (msg.get("sticker") or {}).get("url") or ""
            if url:
                stickers.append((msg.get("md5"), msg.get("bubbleMd5"),
                                 msg["localId"], ts, url))
        # P2-2：视频(43)/文件(6、49-appmsg type=6) 附件纳入导出范围
        if msg.get("localType") == 43:
            # enrich 已按实机命中率定优先级（packed field8 > XML 属性），
            # 直接用消息形状的 md5；XML 属性仅作 enrich 无果时的兜底。
            # 实机：XML 属性 md5 与磁盘文件名不是同一个值（155 个 mp4
            # 里 0 命中），packed field8 才是磁盘命名依据（命中 9 个）。
            vmd5 = msg.get("md5") or \
                media.extract_md5_from_xml(msg.get("rawContent") or "")
            if vmd5:
                videos.append((vmd5, msg["localId"], ts))
        else:
            ftitle, fsize = _extract_file_ref(msg.get("localType"),
                                              msg.get("rawContent") or "")
            if ftitle:
                file_refs.append((ftitle, msg["localId"], ts))
                if fsize is not None:
                    file_sizes[(msg["localId"], ts)] = fsize
    if activity_out is not None:
        activity_out["last_self_ts"] = last_self_ts
        activity_out["last_peer_ts"] = last_peer_ts
        activity_out["file_sizes"] = file_sizes
    return (count, first_ts, last_ts, senders, images, voices, stickers,
            videos, file_refs, rec_subitems)


def _iter_record_media(record):
    """递归遍历合并转发子项里带媒体引用的条目（issue #31）。

    只产出有 md5/bubbleMd5 的子项（图片/表情，以及 resolver 已回填 md5 的
    视频子项）；嵌套的下一层记录继续下钻。子项的 srcLocalId/srcCreateTime
    指向原始消息，是 attach/Bubble/Thumb 三级来源的定位键。语音子项无定位
    md5，走 _iter_record_voice_items。
    """
    for it in (record or {}).get("items") or []:
        if it.get("md5") or it.get("bubbleMd5"):
            yield it
        nested = it.get("record")
        if nested:
            yield from _iter_record_media(nested)


def _iter_record_items(record):
    """递归遍历合并转发记录的全部子项（含嵌套下一层）。"""
    for it in (record or {}).get("items") or []:
        yield it
        nested = it.get("record")
        if nested:
            yield from _iter_record_items(nested)


def _iter_record_voice_items(record):
    """递归遍历合并转发子项里的语音条目（datatype=34，P2-3）。

    语音子项无 md5/bubbleMd5（_parse_recordinfo 只为图片/表情补 md5），
    定位走 get_voice(svr_id=fromnewmsgid)：srcMsgId 即原始语音消息的
    server_id，srcLocalId/srcCreateTime/srcChat 由 resolver 从原始消息
    回填。
    """
    for it in _iter_record_items(record):
        if it.get("kind") == "voice" or str(it.get("datatype") or "") == "34":
            yield it


def _attach_record_media(record, media_map) -> None:
    """把已解密的媒体回填到合并转发子项（issue #31 + P2-3）。

    子项与顶层消息共用同一个 media_map：图片键是 (md5, 原始 local_id, ts)，
    与顶层消息的 local_id 天然不同，不会互挂；语音子项走独立的
    (\\x00voice, srcLocalId, srcCreateTime) 语音槽位（P2-3）。
    """
    for it in _iter_record_media(record):
        if it.get("kind") == "video" and it.get("md5"):
            # 子项视频走视频槽位键（md5 来自 resolver 回填的原始消息行）
            mf = media_map.get(_video_key(it["md5"],
                                          it.get("srcLocalId") or 0,
                                          it.get("srcCreateTime") or 0))
        else:
            mf = media_map.get(_media_key(it.get("md5"), it.get("bubbleMd5"),
                                          it.get("srcLocalId") or 0,
                                          it.get("srcCreateTime") or 0))
        if mf and "/voice_" not in mf:
            it["mediaFile"] = mf
            if "/video_" in mf:
                poster = media_map.get(_vpost_key(it.get("srcLocalId") or 0,
                                                  it.get("srcCreateTime") or 0))
                if poster:
                    it["videoPoster"] = poster
    # P2-3：语音子项回填。图片槽位与语音槽位互斥的语义不变——上面的
    # md5 键命中带 "/voice_" 前缀仍拒挂；这里显式按语音槽位键取。
    for it in _iter_record_voice_items(record):
        mf = media_map.get(_voice_key(it.get("srcLocalId") or 0,
                                      it.get("srcCreateTime") or 0))
        if mf and "/voice_" in mf:
            it["mediaFile"] = mf


def _attach_media(msg: dict, media_map: dict) -> None:
    """按消息类型回填 mediaFile，防跨分片 local_id 撞号错挂。

    导出管线产出的媒体文件与映射键：
    - 图片/表情(3/47)：(md5, localId, ts) 组合键；
    - 语音(34)：(\\x00voice, localId, ts) 槽位；
    - 视频(43)：(\\x00video, md5, localId, ts) 槽位；
    - 文件(6、49-appmsg type=6)：(\\x00file, localId, ts) 槽位（文件无 md5 定位键）。
    多分片会话中各分片的 local_id 独立编号会撞号——图片与视频靠 md5 组合键
    隔离；视频/文件/语音走独立槽位，与图片互不串型。
    文本/链接/系统消息不在类型门禁内，永不获媒体。

    合并转发（type 49）顶层仅文件消息回填附件；子项媒体（图片/视频/语音）
    先回填子项，再走顶层类型门禁。
    """
    rec = msg.get("record")
    if rec:
        _attach_record_media(rec, media_map)
    t = msg.get("localType")
    if t not in (3, 47, 34, 43, 6, 49):
        return
    ts = msg.get("createTime") or 0
    if t == 34:
        mf = media_map.get(_voice_key(msg.get("localId"), ts))
    elif t == 43:
        mf = media_map.get(_video_key(msg.get("md5"), msg.get("localId"), ts))
    elif t in (6, 49):
        mf = media_map.get(_file_key(msg.get("localId"), ts))
    else:
        mf = media_map.get(_media_key(msg.get("md5"), msg.get("bubbleMd5"),
                                      msg.get("localId"), ts))
    if not mf:
        # 审计 §4.1：媒体未回填正是"图丢了"的发生点，量=失败集合，可控。
        # ring=False：逐条埋点只进文件轨，防大导出冲掉日志页早期关键记录。
        # 视频/文件(43/6/49)的缺失已在 _export_video_media/_export_file_media
        # 的 skipped 口径聚合留痕，且 49 大多是链接/引用/聊天记录（无附件
        # 是常态），逐条埋点只会刷噪声——不再重复记。
        if t in (3, 47, 34):
            logger.detailed(
                "media",
                f"媒体未回填 localType={t} local_id={msg.get('localId')} ts={ts} "
                f"md5={(msg.get('md5') or '')[:8]} bm={(msg.get('bubbleMd5') or '')[:8]}",
                ring=False)
        return
    if (t == 34) != ("/voice_" in mf):
        logger.detailed(
            "media",
            f"媒体槽位不匹配 localType={t} local_id={msg.get('localId')} ts={ts} "
            f"mediaFile={mf}",
            ring=False)
        return
    msg["mediaFile"] = mf
    if t == 43:
        # 视频海报可选：缺了 <video> 自出首帧，不算失败
        poster = media_map.get(_vpost_key(msg.get("localId"), ts))
        if poster:
            msg["videoPoster"] = poster
