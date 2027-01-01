"""导出引擎共享常量、异常、上下文数据类与纯工具函数。"""
from __future__ import annotations

import html as _html
import re
from dataclasses import dataclass, field

from siwx import logger
from siwx.chat_parse import COMPOSITE_49_LABELS, FALLBACK_LABEL, has_refermsg

GENERATOR = "stories-in-wx"
EXPORT_VERSION = "1.0"

# 文本截断阈值：各格式统一使用命名常量，并把每格式实际截断条数写进
# manifest["truncated"] 与 run_export 返回值。
# - HTML/SQLite 8000：html_template._msg_entry 对 rawContent 也按 8000 截断，
#   两处必须同步；超过 8000 字的单条消息实测极少。
# - XLSX 30000：Excel 单元格硬上限 32767 字符，留出余量。
# - CSV/JSON/TXT/Markdown/TOML 不截断（CSV 标准无单元格长度限制）。
HTML_RAW_CONTENT_LIMIT = 8000
SQLITE_RAW_CONTENT_LIMIT = 8000
XLSX_CELL_LIMIT = 30000

# 语音媒体在组合键 media_map 里的槽位前缀（与图片槽位隔离）
_VOICE_KEY = "\x00voice"
# 文件消息附件的槽位前缀（文件无 md5 定位键，用 (localId, ts) + 槽位隔离）
_FILE_KEY = "\x00file"
# 视频消息附件的槽位前缀（视频 md5 只用于磁盘定位，不进导出消息形状，
# media_map 键与图片 md5 键隔离）
_VIDEO_KEY = "\x00video"
# 视频海报（<md5>_thumb.jpg）槽位：与视频主体同 localId/ts、前缀隔离。
# 海报属可选增强——缺了 <video> 自出首帧，不算导出失败
_VPOST_KEY = "\x00vpost"

# 本地 Emoticon 缓存是微信私有封装解不开（api_chat.py /media/sticker 同结论），
# 本地图片管线解不出 47 消息时按消息 XML 的 cdnurl 下载明文表情落盘。
# 校验口径与 /media/sticker 一致：域名白名单 + 大小上限 + 图像签名。
_STICKER_MAX_BYTES = 10 * 1024 * 1024

_BUILTIN_EXTS = {
    "json": "json", "html": "html", "txt": "txt", "csv": "csv",
    "markdown": "md", "toml": "toml", "sqlite": "db", "xlsx": "xlsx",
}


class ExportCancelled(Exception):
    """协作式取消：should_cancel() 返回 True 时在最近的检查点抛出。

    取消是优雅停止：已完成会话的产物保留，报告带 cancelled=True；
    与异常失败（error 项）严格区分。"""


# 兜底文案精确集合（P2 修复）：判定"content 恰好等于兜底标签原文"才算兜底。
# 此前用 startswith 前缀匹配——合法解析成功的链接卡是 "[链接] 标题"、
# 转账是 "[转账] 标题"、合并转发是 "[聊天记录] 标题（N 条…）"，全部被误计
# 为兜底，manifest 的 fallback_labels 严重虚高且逐条刷噪声日志。
_FALLBACK_LABELS_EXACT = frozenset(
    set(FALLBACK_LABEL.values()) | set(COMPOSITE_49_LABELS.values())
    | {"[链接]", "[引用]", "[聊天记录]", "[系统消息]"})
# "[类型N]"（N 任意数字）是未知类型的兜底文案，正则精确匹配
_FALLBACK_TYPE_RE = re.compile(r"^\[类型\d+\]$")


# Windows 保留设备名，不能作为文件/目录名
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL",
                 *(f"COM{i}" for i in range(1, 10)),
                 *(f"LPT{i}" for i in range(1, 10))}

_FILE_MSG_RE = re.compile(r'<appmsg\b[^>]*\btype="6"|<type>\s*6\s*</type>'
                          r'|<fileext>|<totallen>')


def _safe_name(name: str) -> str:
    """把任意文本清洗为安全的文件/目录名。

    Bug 修复：原实现写作 `name = ch.replace(ch, "_")`，把 name 覆盖成了单个字符
    替换的结果（`ch` 只含一个字符，`ch.replace(ch, "_")` 恒等于 `"_"`），于是
    无论传入什么——包括联系人名称——都恒返回 `"_"`。这正是导出目录与文件名里
    会话名/联系人名永远为空的原因。
    """
    name = str(name or "")
    for ch in '<>:"/\\|?*':
        name = name.replace(ch, "_")
    for ch in "\r\n\t":
        name = name.replace(ch, " ")
    # Windows 不允许名称以点或空格结尾
    name = name[:48].strip().rstrip(".").strip()
    if not name:
        return "chat"
    if name.split(".")[0].upper() in _WIN_RESERVED:
        name = "_" + name
    return name


def _extract_file_ref(local_type, raw: str) -> tuple[str, int | None]:
    """文件消息提取 (落盘文件名, 预期字节大小)。"""
    if local_type not in (6, 49) or not raw:
        return "", None
    # 合并转发记录内嵌的文件子项（dataitem）也带 fileext/totallen，
    # 整条记录不是文件消息——先排除，防把记录标题当文件名
    if "<recordinfo>" in raw or re.search(r'<appmsg\b[^>]*\btype="19"', raw):
        return "", None
    if not _FILE_MSG_RE.search(raw):
        return "", None
    m = re.search(r"<title>(.*?)</title>", raw, re.S)
    if not m:
        return "", None
    title = _html.unescape(m.group(1)).strip()
    sm = re.search(r"<totallen>\s*(\d+)\s*</totallen>", raw)
    size = int(sm.group(1)) if sm else None
    return title, size


def _extract_file_title(local_type, raw: str) -> str:
    """文件消息（type 6 / 49 的 appmsg type=6）提取落盘文件名。"""
    title, _size = _extract_file_ref(local_type, raw)
    return title


def _voice_key(local_id, ts) -> tuple:
    """语音媒体的组合键（语音无 md5，用固定槽位前缀隔离）。"""
    return (_VOICE_KEY, int(local_id or 0), int(ts or 0))


def _file_key(local_id, ts) -> tuple:
    """文件消息附件的组合键（文件按原文件名落盘，无 md5 定位键）。"""
    return (_FILE_KEY, int(local_id or 0), int(ts or 0))


def _video_key(md5, local_id, ts) -> tuple:
    """视频消息附件的组合键（磁盘定位用内容 md5，media_map 键走独立槽位）。

    md5 进键：多分片会话 local_id 独立编号会撞号（图片侧实测 19210 撞号键），
    裸 (localId, ts) 同样存在跨分片互挂面；enrich_message_row 已统一提取视频
    md5（优先 packed_info_data field 8，其次 packed 首枚 32hex，最后回退 XML
    <videomsg md5=...>），白拿的定位精度不用白不用。
    """
    return (_VIDEO_KEY, (md5 or ""), int(local_id or 0), int(ts or 0))


def _vpost_key(local_id, ts) -> tuple:
    """视频海报槽位键：与视频主体同 (localId, ts)，前缀隔离。"""
    return (_VPOST_KEY, int(local_id or 0), int(ts or 0))


def _check_cancel(should_cancel) -> None:
    """协作式取消检查点：should_cancel() 为真就在当前阶段边界退出。"""
    if should_cancel is not None and should_cancel():
        raise ExportCancelled("导出已取消")


def _merge_count_dicts(dicts) -> dict:
    """把若干 {键: 计数} 按键求和（审计 B1：多会话 parse/truncated 聚合）。

    parse.type_counts 这类二级 dict（localType → 条数）也按二级键合并；
    非数值一律当 0 处理，坏数据不炸聚合。"""
    out: dict = {}
    for d in dicts:
        for k, v in (d or {}).items():
            if isinstance(v, dict):
                sub = out.setdefault(k, {})
                for sk, sv in v.items():
                    sub[sk] = sub.get(sk, 0) + (sv if isinstance(sv, int) else 0)
            else:
                out[k] = out.get(k, 0) + (v if isinstance(v, int) else 0)
    return out


class _ExportStats:
    """导出完整性统计：解析成功/兜底计数、媒体回填计数。

    计数写入 manifest.json，并经 run_export 返回值透传——pack="zip" 时
    export_dir 会被 rmtree、manifest 随之消失，返回值是唯一幸存通道。"""

    def __init__(self):
        self.type_counts = {}
        self.quote_ok = 0
        self.quote_fail = 0
        self.link_ok = 0
        self.record_count = 0
        self.record_items = 0
        self.fallback_labels = 0
        self.media_attached = 0
        self.truncated = 0      # 本格式实际截断的消息条数

    def observe(self, msg: dict) -> None:
        t = msg.get("localType")
        self.type_counts[t] = self.type_counts.get(t, 0) + 1
        if t == 57 or (t == 49 and has_refermsg(msg.get("rawContent") or "")):
            if msg.get("quote"):
                self.quote_ok += 1
            else:
                # 正文只记 hex 头 + 长度（_FILE_LOG 存未脱敏原文，正文截断落盘=明文落盘）
                raw = msg.get("rawContent") or ""
                logger.detailed(
                    "export",
                    f"quote解析失败 local_id={msg.get('localId')} "
                    f"ts={msg.get('createTime')} len={len(raw)} "
                    f"head={raw.encode('utf-8', 'replace')[:16].hex()}",
                    ring=False)
                self.quote_fail += 1
        elif msg.get("link"):
            self.link_ok += 1
        rec = msg.get("record")
        if rec:
            self.record_count += 1
            self.record_items += rec.get("count", 0)
        content = msg.get("content") or ""
        if content in _FALLBACK_LABELS_EXACT or _FALLBACK_TYPE_RE.match(content):
            logger.detailed(
                "export",
                f"兜底文案 local_id={msg.get('localId')} ts={msg.get('createTime')} "
                f"localType={t} len={len(content)} head={content[:32]!r}",
                ring=False)
            self.fallback_labels += 1
        if msg.get("mediaFile"):
            self.media_attached += 1

    def to_dict(self) -> dict:
        return {
            "type_counts": self.type_counts,
            "quote_parsed": self.quote_ok,
            "quote_failed": self.quote_fail,
            "link_parsed": self.link_ok,
            "merged_forward_messages": self.record_count,
            "merged_forward_items": self.record_items,
            "fallback_labels": self.fallback_labels,
            "media_attached": self.media_attached,
        }


@dataclass
class _ExportJob:
    """run_export 全程共享的入参与中间产物（各阶段函数的唯一上下文）。

    names/export_dir 等在扫描阶段一次性确定；头像、媒体、写文件、打包各
    阶段只读这些字段，阶段之间不通过它回传结果。"""

    acc_out_dir: object
    account: str
    chat: str
    display: str = ""
    fmts: list = field(default_factory=list)
    start_ts: object = None
    end_ts: object = None
    want_messages: bool = True
    want_media: bool = True
    want_voice: bool = False
    want_avatars: bool = True
    root: object = None
    pack: str = "zip"
    template: object = None
    progress: object = None
    should_cancel: object = None
    pool: object = None
    names: dict = field(default_factory=dict)
    export_dir: object = None
    fname: str = ""
    session: dict = field(default_factory=dict)
    senders: list = field(default_factory=list)
    members: list = field(default_factory=list)
    exported_at: str = ""
    truncated_details: dict = field(default_factory=dict)
    count: int = 0
    # 单遍逻辑条数：want_messages=False（仅元数据/媒体）时为 0
    output_count: int = 0


@dataclass
class _MediaOutcome:
    """媒体阶段产物：media_map（组合键 → 文件名）与各类计数。"""

    media_map: dict
    images_ok: int = 0
    image_failure_reasons: dict = field(default_factory=dict)
    voices_ok: int = 0
    stickers_ok: int = 0
    video_stats: dict = field(
        default_factory=lambda: {"requested": 0, "ok": 0, "skipped": 0})
    file_stats: dict = field(
        default_factory=lambda: {"requested": 0, "ok": 0, "skipped": 0})
