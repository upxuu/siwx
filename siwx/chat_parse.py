"""消息解析与富化：把原始行（local_type + 内容 + packed_info）变成可读字段。

- 内容解码（zstd）与分片读取在 siwx.chat_store，这里只处理解码后的文本；
- _fmt：按类型把消息格式化为 "[图片]" 等展示文案；TYPE_NAMES / KIND_MAP /
  COMPOSITE_49_LABELS 等映射表供网页端、导出流、MCP 共用；
- parse_quote_or_link / make_record_resolver：引用、链接、合并转发子项；
- enrich_message_row / _enrich_chat_row / build_messages：组装消息形状。

这里的名字经 siwx.api_chat 兼容再导出。
"""
import hashlib
import html
import re
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from siwx import logger as _logger
from siwx import media, voice
from siwx.db_utils import open_readonly_db
from siwx.chat_store import (
    _contact_names, _decode_content, _dir_signature, _sender_map, self_ids_for,
    shard_index, shards_for,
)

KIND_MAP = {3: "image", 6: "file", 34: "voice", 42: "card", 43: "video",
            47: "sticker", 48: "location", 50: "call", 19: "record"}


FALLBACK_LABEL = {3: "[图片]", 6: "[文件]", 34: "[语音]", 42: "[名片]",
                  43: "[视频]", 47: "[动画表情]", 48: "[位置]", 50: "[通话]",
                  19: "[聊天记录]", 66: "[企业名片]", 11000: "[信令消息]"}


SENDER_PREFIX_RE = re.compile(r"^([a-zA-Z0-9_.\-@]+):\n")


# ── 引用消息解析（审计 D1/D2/D3/D7/D8 修复）─────────────────────
# D1：refermsg 标签可能带属性（微信服务端形态不受本控），"<refermsg>"
# 包含判断对带属性形态全盲 → 统一用容忍属性的正则判定。
REFER_MSG_RE = re.compile(r"<refermsg[\s>]")


# 被引用消息类型 → 固定文案（精确类型开关：按 refermsg 的 type 字段全等
# 判定，绝不猜类型、每类有兜底；替换原 type="?3"? 宽松正则，D2/D3）
REFER_TYPE_LABELS = {
    3: "[图片]", 6: "[文件]", 34: "[语音]", 42: "[名片]", 43: "[视频]",
    47: "[表情包]", 48: "[位置]", 49: "[链接]", 50: "[通话]", 19: "[聊天记录]",
}


# 微信 4.x/5.0 packed_info 复合 localType：完整值 = 子类型 << 16 | 基本类型(49)
# （已知形态：244813135921=引用、266287972401=拍一拍、8594229559345=红包、
# 8589934592049=转账）。低 16 位折叠后都是 49，需按完整值区分子类型文案。
COMPOSITE_49_LABELS = {
    244813135921 >> 16: "[引用]",
    266287972401 >> 16: "[拍一拍]",
    8594229559345 >> 16: "[红包]",
    8589934592049 >> 16: "[转账]",
}


# 合并转发 recordinfo 的 dataitem datatype → 文案（无法识别的给 [消息] 兜底）
RECORD_DATATYPE_LABELS = {
    "1": "", "2": "[图片]", "3": "[图片]", "4": "[视频]", "5": "[链接]",
    "6": "[文件]", "8": "[动画表情]", "17": "[文件]",
}


# datatype → 语义类别（前端据此决定子消息的渲染方式；issue #31）
RECORD_DATATYPE_KINDS = {
    "1": "text", "2": "image", "3": "image", "4": "video", "5": "link",
    "6": "file", "8": "emoji", "17": "record",
}


def has_refermsg(text: str) -> bool:
    """refermsg 存在性判定：容忍标签属性（D1）。

    原实现 `"<refermsg>" in text` 对 `<refermsg type="3">` 等带属性形态
    全盲，引用关系静默丢失；服务端形态不受本控，判定必须容忍属性。
    """
    return bool(text) and bool(REFER_MSG_RE.search(text))


def composite_49_subtype(ltype) -> int:
    """packed_info 复合 localType 的子类型段（非复合或基本类型非 49 返回 0）。"""
    if not ltype or ltype <= 0xFFFF or (ltype & 0xFFFF) != 49:
        return 0
    return ltype >> 16


def _tag_text(src: str, tag: str) -> str:
    """提取 <tag>…</tag> 的原文（未命中返回空串，永不为 None）。"""
    m = re.search(rf"<{tag}>(.*?)</{tag}>", src or "", re.S)
    return m.group(1) if m else ""


_WCPAY_SUBTYPE_LABELS = {
    1: "发起",
    3: "已收款回执",
    4: "已退还",
    5: "已过期退还",
    7: "已退回",
}


_WCPAY_DIRECTION_NOTES = {
    1: "消息发送方为付款发起方",
    3: "收款回执：消息发送方为收款方，实际付款方为对方",
    4: "退还记录：非新增付款，需与原发起单核对",
    5: "退还记录：非新增付款，需与原发起单核对",
    7: "退还记录：非新增付款，需与原发起单核对",
}


_INLINE_HTML_TAG_RE = re.compile(
    r"</?(?:a|br|img|font|div|span|p|b|i|u|em|strong|small|sub|sup"
    r"|_wc_custom_link_)(?:\s[^>]*)?/?>",
    re.IGNORECASE,
)
_BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_XML_MARKUP_RE = re.compile(
    r"^\s*(?:<\?xml\b|<[a-zA-Z_][\w:-]*(?:\s[^>]*)?>.*</[a-zA-Z_][\w:-]*>\s*$"
    r"|<[a-zA-Z_][\w:-]*(?:\s[^>]*)?/>\s*$)",
    re.S,
)
_FINDER_LIVE_TAG_RE = re.compile(r"<finderLive(?:\s|>|/>)")
_LINK_TOKEN_RE = re.compile(r"<link\b([^>]*)>|</link>", re.S)


def _is_unsupported_placeholder(s: str | None) -> bool:
    """PC 微信写入的升级提示占位文案不具备展示价值。"""
    v = (s or "").strip()
    return (not v or v.startswith("当前版本不支持展示该内容")
            or v == "请升级最新版本")


def _clean_nullable_text(s: str | None) -> str:
    v = (s or "").strip()
    return "" if v.lower() in ("null", "none") else v


def _unescape_bounded(s: str, max_iters: int = 3) -> str:
    """有限次 html.unescape 收敛，修复二次转义导致的实体残留。"""
    cur = s
    for _ in range(max_iters):
        nxt = html.unescape(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _strip_inline_html(s: str) -> str:
    """把 <br/> 转为换行并安全剥离常见 HTML/微信内联标签，保留正文。"""
    out = _BR_TAG_RE.sub("\n", s)
    out = _INLINE_HTML_TAG_RE.sub("", out)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in out.splitlines()]
    out = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def _clean_display_text(s: str | None, strip_html: bool = False) -> str:
    """统一展示文本清洗：剥 CDATA → 有限次实体解码 → 可选去 HTML → 清洗 null/none。"""
    if not s:
        return ""
    out = _unescape_bounded(_xml_text(s) or "")
    if strip_html and "<" in out:
        out = _strip_inline_html(out)
    return _clean_nullable_text(out)


def _unescape_xml_field(s: str | None) -> str:
    if not s:
        return ""
    return _unescape_bounded(_xml_text(s) or "").strip()


def _url_hostname(url: str | None) -> str:
    safe = _safe_link_url(url)
    if not safe:
        return ""
    try:
        return (urlsplit(safe).hostname or "").strip()
    except ValueError:
        return ""


def _is_group_announcement(text: str) -> bool:
    """appmsg type=87 群公告形态判定。"""
    if not text:
        return False
    return ("<type>87</type>" in text
            or bool(re.search(r'<appmsg\b[^>]*type="87"', text))
            or "<textannouncement>" in text
            or "<announcement>" in text)


def _parse_group_announcement(text: str) -> str:
    """提取群公告可读正文（优先纯文本节点，避免把嵌套 XML 直出）。"""
    for tag in ("textannouncement", "announcement", "title", "content", "des", "datadesc"):
        raw = _tag_text(text, tag)
        if not raw:
            continue
        val = _clean_display_text(raw, strip_html=True)
        if not val or _is_unsupported_placeholder(val):
            continue
        if tag == "announcement" and _XML_MARKUP_RE.match(val):
            continue
        return re.sub(r"\s+", " ", val).strip()
    return ""


def _parse_finder_live_product(text: str) -> str:
    """<finderLiveProductShare> 直播商品标题提取。"""
    m = re.search(r"<finderLiveProductShare\b[^>]*>(.*?)</finderLiveProductShare>",
                  text, re.S)
    seg = m.group(1) if m else text
    for tag in ("productTitle", "title", "name", "platformName", "nickname"):
        val = _clean_display_text(_tag_text(seg, tag), strip_html=True)
        if val and not _is_unsupported_placeholder(val):
            return val
    return ""


def _parse_finder_live(text: str) -> str:
    """<finderLive> 视频号直播描述/昵称提取。"""
    m = re.search(r"<finderLive(?:\s[^>]*)?>(.*?)</finderLive>", text, re.S)
    seg = m.group(1) if m else text
    for tag in ("desc", "nickname", "bizNickname", "eventNickname"):
        val = _clean_display_text(_tag_text(seg, tag), strip_html=True)
        if val and not _is_unsupported_placeholder(val):
            return val.splitlines()[0].strip()
    return ""


def _parse_finder_namecard(text: str) -> str:
    """<findernamecard> 视频号名片昵称提取。"""
    m = re.search(r"<findernamecard\b[^>]*>(.*?)</findernamecard>", text, re.S)
    if not m:
        return ""
    val = _clean_display_text(_tag_text(m.group(1), "nickname"), strip_html=True)
    return "" if _is_unsupported_placeholder(val) else val


def _extract_nickname_or_attr(text: str) -> str:
    m = (re.search(r"<nickname>(.*?)</nickname>", text, re.S)
         or re.search(r'<msg\b[^>]*?\bnickname\s*=\s*"([^"]*)"', text))
    if not m:
        return ""
    return _clean_display_text(m.group(1))


def _parse_amount_num(fee_desc: str):
    if not fee_desc:
        return None
    m = re.search(r"(\d+(?:\.\d{1,2})?)", fee_desc.replace(",", ""))
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def parse_wcpayinfo(ltype: int, text: str):
    """解析转账/红包 XML 中的 <wcpayinfo> 字段。

    返回 (transfer, redpacket)：非转账/红包返回 (None, None)。
    """
    if not text or (ltype & 0xFFFF) != 49:
        return None, None
    subtype = composite_49_subtype(ltype)
    has_wcpay = "<wcpayinfo" in text
    is_transfer = (subtype == (8589934592049 >> 16))
    is_redpacket = (subtype == (8594229559345 >> 16))
    if not (has_wcpay and (is_transfer or is_redpacket)):
        return None, None

    def g(tag: str) -> str:
        return _unescape_xml_field(_tag_text(text, tag))

    fee_desc = g("feedesc")
    pay_memo = g("pay_memo") or g("memo")
    transfer_id = g("transferid")
    tx_id = g("transcationid") or g("transactionid")
    raw_pst = g("paysubtype")
    try:
        pay_subtype = int(raw_pst) if raw_pst else None
    except ValueError:
        pay_subtype = None

    if is_transfer:
        info = {
            "feeDesc": fee_desc,
            "amount": _parse_amount_num(fee_desc),
            "paySubType": pay_subtype,
            "statusLabel": _WCPAY_SUBTYPE_LABELS.get(pay_subtype, ""),
            "directionNote": _WCPAY_DIRECTION_NOTES.get(pay_subtype, ""),
            "transferId": transfer_id,
            "transactionId": tx_id,
            "memo": pay_memo,
            "beginTime": g("begintransfertime"),
            "invalidTime": g("invalidtime"),
        }
        return info, None

    sender_title = g("sendertitle")
    receiver_title = g("receivertitle")
    info = {
        "feeDesc": fee_desc,
        "amount": _parse_amount_num(fee_desc),
        "senderTitle": sender_title,
        "receiverTitle": receiver_title,
        "payMsgId": g("paymsgid"),
        "memo": pay_memo,
    }
    return None, info


def parse_call_meta(text: str):
    """type 50 通话消息：提取语音/视频类别与时长/提示文案。"""
    if not text or "<voipmsg" not in text:
        return None
    call_type = _unescape_xml_field(_tag_text(text, "calltype"))
    kind = "视频通话" if call_type == "2" else "语音通话"
    raw_dur = _unescape_xml_field(_tag_text(text, "duration"))
    try:
        duration = int(raw_dur) if raw_dur else None
    except ValueError:
        duration = None
    msg = _unescape_xml_field(_tag_text(text, "msg"))
    return {
        "callType": call_type or "",
        "kind": kind,
        "duration": duration if (duration is not None and duration > 0) else None,
        "text": msg,
    }


def parse_card_meta(text: str):
    """type 42 名片消息：兼容子元素与自闭合属性两种形态。"""
    if not text or "<" not in text:
        return None

    def g(key: str) -> str:
        val = _unescape_xml_field(_tag_text(text, key))
        if val:
            return val
        m = re.search(rf'<msg\b[^>]*?\b{key}\s*=\s*"([^"]*)"', text)
        return _unescape_xml_field(m.group(1)) if m else ""

    nick = g("nickname")
    alias = g("alias")
    username = g("username")
    province = g("province")
    city = g("city")
    sign = g("sign") or g("desc")
    if not any((nick, alias, username, province, city, sign)):
        return None
    return {
        "nickname": nick,
        "alias": alias,
        "username": username,
        "province": province,
        "city": city,
        "sign": sign,
    }


def _fmt(ltype: int, text: str) -> str:
    t = (ltype or 0) & 0xFFFF
    if t == 1:
        return text
    if t == 34:
        vm = voice.parse_voice_meta(text)
        tr = (vm or {}).get("transcript") or ""
        return f"[语音] {tr}".strip() if tr else FALLBACK_LABEL[34]
    if t == 50:
        cm = parse_call_meta(text)
        if cm:
            if cm["duration"]:
                mins, secs = divmod(cm["duration"], 60)
                return f"[{cm['kind']}] 通话时长 {mins}分{secs:02d}秒"
            if cm["text"]:
                return f"[{cm['kind']}] {cm['text']}"
            return f"[{cm['kind']}]"
        return FALLBACK_LABEL[50]
    if t == 57:
        # 引用消息：用户回复文本在 <title>，被引用部分由 quote 字段单独承载
        m = re.search(r"<title>(.*?)</title>", text, re.S)
        if m:
            return _unescape_xml_field(m.group(1)) or "[引用]"
        return text or "[引用]"
    if t in (10000, 10002):
        return _fmt_sysmsg(text) or "[系统消息]"
    if t in (42, 66):
        # 名片（42 个人 / 66 企业 OpenIM）：兼容属性式自闭合 <msg nickname="…"/>
        # 与子元素 <nickname>…</nickname> 两种形态。
        nick = _extract_nickname_or_attr(text)
        if nick:
            return f"{FALLBACK_LABEL[t]} {nick}"
        return FALLBACK_LABEL[t]
    if t == 49:
        if has_refermsg(text):
            # 引用消息（外层 49、内层 57）：与 t==57 同口径，只取回复文本，
            # 不带 "[链接]" 前缀；CDATA 由 _xml_text 一并剥离。
            # has_refermsg 容忍带属性形态（D1）。
            m = re.search(r"<title>(.*?)</title>", text, re.S)
            return (_clean_display_text(m.group(1), strip_html=True) if m else "") or "[引用]"
        # D5：appmsg type=19 合并转发（recordinfo）→ 逐条热解析，
        # 不再把内部消息整包丢弃、只显示 "[链接] 标题"
        if _is_recordinfo(text):
            rec = _parse_recordinfo(text)
            head = f"[聊天记录] {rec['title']}".rstrip()
            if rec["items"]:
                preview = "；".join(
                    f"{it['sender'] or '未知'}: {it['text']}"
                    for it in rec["items"][:3])
                tail = "…" if rec["count"] > 3 else ""
                return f"{head}（{rec['count']} 条：{preview}{tail}）"
            return head
        m = re.search(r"<title>(.*?)</title>", text, re.S)
        clean_title = _clean_display_text(m.group(1), strip_html=True) if m else ""
        if _is_unsupported_placeholder(clean_title):
            clean_title = ""
        # 视频号/直播/直播商品须排在 composite_49_subtype 之前——大数 ltype 会误命中
        if "<finderFeed>" in text:
            meta = _parse_finder_feed(text)
            desc = _clean_nullable_text((meta or {}).get("desc"))
            first_line = desc.splitlines()[0] if desc else ""
            if not first_line:
                first_line = _clean_nullable_text((meta or {}).get("nickname"))
            return f"[视频号] {first_line}".strip()
        if "<finderLiveProductShare" in text:
            prod = _parse_finder_live_product(text)
            return f"[直播商品] {prod}".strip()
        if _FINDER_LIVE_TAG_RE.search(text):
            live = _parse_finder_live(text)
            return f"[视频号直播] {live}".strip()
        if not clean_title and "<findernamecard>" in text:
            nc = _parse_finder_namecard(text)
            if nc:
                return f"[视频号名片] {nc}"
        if composite_49_subtype(ltype):
            transfer, redpacket = parse_wcpayinfo(ltype, text)
            if transfer and (transfer["feeDesc"] or transfer["memo"]
                             or transfer["paySubType"] in (3, 4, 5, 7)):
                tag = f"[转账-{transfer['statusLabel']}]" if transfer["statusLabel"] else "[转账]"
                body = transfer["feeDesc"]
                if transfer["memo"]:
                    body = f"{body}（{transfer['memo']}）" if body else transfer["memo"]
                if not body and clean_title:
                    body = clean_title
                return f"{tag} {body}".strip()
            if redpacket and (redpacket["feeDesc"] or redpacket["senderTitle"]):
                parts = [p for p in (redpacket["feeDesc"], redpacket["senderTitle"]) if p]
                return f"[红包] {' '.join(parts)}".strip()
            label = COMPOSITE_49_LABELS.get(composite_49_subtype(ltype), "[链接]")
        elif "<fileext>" in text or "<totallen>" in text:
            label = "[文件]"
        elif _is_group_announcement(text):
            ann = _parse_group_announcement(text)
            return f"[群公告] {ann}".strip()
        else:
            label = "[链接]"
        if clean_title:
            return f"{label} {clean_title}".rstrip()
        if label == "[链接]":
            for tag in ("des", "desc", "sourcedisplayname", "appname"):
                cand = _clean_display_text(_tag_text(text, tag), strip_html=True)
                if cand and not _is_unsupported_placeholder(cand):
                    cand_flat = re.sub(r"\s+", " ", cand).strip()
                    return f"{label} {cand_flat}"
            host = _url_hostname(_clean_display_text(_tag_text(text, "url")))
            if host:
                return f"{label} {host}"
        return label
    return FALLBACK_LABEL.get(t, f"[类型{t}]")


def _iter_link_blocks(text: str):
    """按嵌套深度切分顶层 <link> 块，产出 (name, attrs, clean_body)。

    嵌套 <link>（如 switch 内的 window_template/link_list）会被剥离出
    clean_body，防止提取 <title>/<plain> 时串读内层链接文案。
    """
    pos = 0
    while True:
        m = _LINK_TOKEN_RE.search(text or "", pos)
        if not m:
            return
        tok = m.group(0)
        if tok.startswith("</"):
            pos = m.end()
            continue
        attrs = m.group(1) or ""
        nm = re.search(r'\bname\s*=\s*"([^"]+)"', attrs)
        name = nm.group(1) if nm else ""
        if attrs.rstrip().endswith("/"):
            yield name, attrs, ""
            pos = m.end()
            continue
        depth = 1
        i = m.end()
        nested_spans = []
        nested_start = None
        close_start = len(text)
        pos = len(text)
        while depth:
            t = _LINK_TOKEN_RE.search(text, i)
            if not t:
                break
            if t.group(0).startswith("</"):
                depth -= 1
                if depth == 1 and nested_start is not None:
                    nested_spans.append((nested_start, t.end()))
                    nested_start = None
                if depth == 0:
                    close_start = t.start()
                    pos = t.end()
            else:
                na = t.group(1) or ""
                if not na.rstrip().endswith("/"):
                    if depth == 1:
                        nested_start = t.start()
                    depth += 1
            i = t.end()
        if nested_spans:
            parts = []
            cur = m.end()
            for ns, ne in nested_spans:
                parts.append(text[cur:ns])
                cur = ne
            parts.append(text[cur:close_start])
            clean_body = "".join(parts)
        else:
            clean_body = text[m.end():close_start]
        yield name, attrs, clean_body


def _sysmsg_link_text(name: str, attrs: str, body: str) -> str:
    """从单个 <link> 块按语义提取可读文案（无文本节点返回空串）。"""
    tm = re.search(r'\btype\s*=\s*"([^"]+)"', attrs)
    ltype_attr = tm.group(1) if tm else ""
    if name == "massend_msg_native_url":
        return _clean_display_text(_tag_text(body, "title"), strip_html=True)
    if name in ("ecs_img", "ecs_jump_info"):
        return (_clean_display_text(_tag_text(body, "content"), strip_html=True)
                or _clean_display_text(_tag_text(body, "title"), strip_html=True))
    if name == "revoke" or ltype_attr == "link_revoke":
        return (_clean_display_text(_tag_text(body, "title"), strip_html=True)
                or _clean_display_text(_tag_text(body, "plain"), strip_html=True))
    if name == "switch":
        direct = re.sub(r"<window_template\b.*?</window_template>", "", body, flags=re.S)
        return (_clean_display_text(_tag_text(direct, "title"), strip_html=True)
                or _clean_display_text(_tag_text(direct, "plain"), strip_html=True))
    if "<memberlist>" in body:
        nicks = [_clean_display_text(n) for n in re.findall(r"<nickname>(.*?)</nickname>", body, re.S)]
        nicks = [n for n in nicks if n]
        if nicks:
            sep = _clean_display_text(_tag_text(body, "separator")) or "、"
            return sep.join(nicks)
    for tag in ("nickname", "plain", "title", "content"):
        val = _clean_display_text(_tag_text(body, tag), strip_html=True)
        if val:
            return val
    return ""


def _fmt_sysmsg(text: str) -> str:
    """系统消息（type 10000/10002）渲染。

    content 大多是纯文本（拍一拍等）原样返回；XML/HTML 形态按子类型解析：
    - revokemsg：取 <replacemsg>/<content> 一句话；
    - sysmsgtemplate：按 <link> 块逐个提取可读文案（含嵌套剥离），替换
      <template> 中的 $name$ 占位符，未命中的变量名兜底清空；
    - mmchatroomtopmsg / paymsg / delchatroommember：提取摘要或给语义标签；
    - 含内联 HTML/微信标签的通知文本：剥标签保留正文；
    - 仅纯 XML 包装且无可读文本时收敛为 [系统消息]，普通文本含 '<' 原样返回。
    """
    if not text:
        return ""
    if "<" not in text:
        return text
    if "revokemsg" in text:
        for tag in ("replacemsg", "content"):
            val = _clean_display_text(_tag_text(text, tag), strip_html=True)
            if val:
                return val
        return "[撤回了一条消息]"
    if "<sysmsgtemplate>" in text:
        tmpl = _clean_display_text(_tag_text(text, "template"))
        if tmpl:
            ll_m = re.search(r"<link_list\b[^>]*>(.*)</link_list>", text, re.S)
            link_src = ll_m.group(1) if ll_m else text
            links = {}
            for name, attrs, body in _iter_link_blocks(link_src):
                if name:
                    links[name] = _sysmsg_link_text(name, attrs, body)
            rendered = re.sub(r"\$(\w+)\$", lambda mm: links.get(mm.group(1), ""), tmpl)
            return re.sub(r"[ \t]{2,}", " ", rendered).strip()
        return "[系统消息]"
    sm = re.search(r'<sysmsg\b[^>]*\btype\s*=\s*"([^"]+)"', text)
    if sm:
        stype = sm.group(1).strip()
        if stype == "mmchatroomtopmsg":
            for tag in ("replacemsg", "content", "title", "msg", "desc", "plain"):
                val = _clean_display_text(_tag_text(text, tag), strip_html=True)
                if val:
                    return val if "置顶" in val else f"[群置顶消息] {val}"
            return "[群置顶消息]"
        if stype == "paymsg":
            for tag in ("content", "title", "msg", "desc", "plain"):
                val = _clean_display_text(_tag_text(text, tag), strip_html=True)
                if val:
                    return val
            return "[支付通知]"
        if stype == "delchatroommember":
            for tag in ("plain", "text", "replacemsg", "content", "title"):
                val = _clean_display_text(_tag_text(text, tag), strip_html=True)
                if val:
                    return val
            return "[群成员移除]"
        for tag in ("replacemsg", "content", "plain", "title", "msg", "desc", "text"):
            val = _clean_display_text(_tag_text(text, tag), strip_html=True)
            if val:
                return val
        return "[系统消息]"
    if _INLINE_HTML_TAG_RE.search(text) or _BR_TAG_RE.search(text):
        cleaned = _clean_display_text(text, strip_html=True)
        return cleaned or "[系统消息]"
    if _XML_MARKUP_RE.match(text):
        return "[系统消息]"
    return text


def _is_recordinfo(text: str) -> bool:
    """appmsg type=19 合并转发（聊天记录）识别。

    三种形态：
    - <recordinfo> 元素（本地转发时微信内嵌全量子消息）；
    - <appmsg type="19"> 属性形态；
    - <type>19</type> 子元素形态（转发到服务器的历史记录，微信只下发
      标题 + <des> 预览摘要，无 dataitem 体——此前漏识别，整卡错挂成
      链接卡且预览被 8000 截断）。
    不做 "type=19" 子串匹配（会误中 datatype="19" 等无关属性）。"""
    if not text:
        return False
    return ("<recordinfo>" in text
            or bool(re.search(r'<appmsg\s[^>]*type="19"', text))
            or "<type>19</type>" in text)


TYPE_NAMES = {1: "文本消息", 3: "图片消息", 34: "语音消息", 42: "名片消息",
              43: "视频消息", 47: "动画表情", 48: "位置消息", 49: "链接/文件",
              50: "通话消息", 51: "状态消息", 57: "引用消息", 66: "企业名片",
              10000: "系统消息", 10002: "系统消息", 11000: "信令消息"}


def _xml_text(s):
    """剥掉 CDATA 包装并清理转义。"""
    if s is None:
        return None
    # 修复：原替换串是控制字符 0x01，而不是捕获组引用 \1，导致所有 CDATA
    # 字段（链接标题、引用正文等）被一个不可见字符替换而丢失内容。
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s, flags=re.S).strip()
    return s or None


def _parse_appmsg(text: str):
    """type 49/57 公共字段：title/url/des（有限次实体解码、去 HTML、清洗 null/none）。"""
    title = _clean_display_text(_tag_text(text, "title"), strip_html=True)
    if _is_unsupported_placeholder(title):
        title = ""
    url = _clean_display_text(_tag_text(text, "url"), strip_html=False)
    des = _clean_display_text(_tag_text(text, "des"), strip_html=True)
    return (title or None), (url or None), (des or None)


# 链接卡 url 由对端消息 XML 提供（type-49 appmsg），导出页 renderer.js 会直接当
# href 用。esc 只防属性越界、不防 scheme，javascript: 是合法 href → 点击即执行。
# 与 ui/common.js 的白名单保持同一条规则，源头过滤后插件/MCP 消费者一并受益。
_LINK_URL_RE = re.compile(r"^(?:https?:|/|\./|\.\./|#)", re.I)


def _safe_link_url(url):
    u = (url or "").strip()
    return u if u and _LINK_URL_RE.match(u) else None


def _parse_refer(text: str):
    """type 57 引用：refermsg → {displayname, content, ts}。

    修复（对照 docs/archive/audit-siwx-issues-2026-10-03.md）：
    - D1：refermsg 定位容忍标签属性（<refermsg type="3"> 不再全盲）；
    - D7：refermsg 无 <content>/content 为空时置空串兜底，不再对 None 做
      re.search（真实库 182 条命中：此前 TypeError 使全量导出丢整会话、
      聊天页 500）；
    - D8：微信把嵌套 XML 以 HTML 实体形态存储，提取后必须 html.unescape，
      否则 quote.content 是 "&lt;title&gt;…" 字面量（真实库 7358 条 / 23%）；
    - D2/D3：删除 type="?3"? 宽松正则；被引用类型改按 refermsg 的 type
      字段全等给固定文案，未识别类型剥标签兜底，绝不把嵌套 XML 原文直出。
    """
    m = re.search(r"<refermsg(\s[^>]*)?>(.*?)</refermsg>", text or "", re.S)
    if not m:
        return None
    attrs, blk = m.group(1) or "", m.group(2)
    dn = _xml_text(html.unescape(_tag_text(blk, "displayname")))
    # D7：content 缺失/为空 → 空串（原实现对 None 做 re.search 直接崩溃）
    content = _xml_text(html.unescape(_tag_text(blk, "content"))) or ""
    # 被引用内容本身可能是 XML（图片/链接卡片）→ 优先取其 <title> 作可读文本
    inner = re.search(r"<title>(.*?)</title>", content, re.S)
    if inner:
        content = _xml_text(inner.group(1)) or ""
    if not content.strip():
        content = _refer_type_label(attrs, blk) or ""
    elif re.match(r"<[a-zA-Z/?!]", content.lstrip()):
        # 无 <title> 可提取的嵌套 XML（视频/表情/未识别卡片）→ 不透传原文
        content = _refer_type_label(attrs, blk) or (
            re.sub(r"<[^>]+>", " ", content).strip() or "[引用]")
    try:
        ts = int((_tag_text(blk, "createtime") or "").strip() or 0)
    except ValueError:
        ts = 0
    return {"displayname": dn, "content": content[:500], "ts": ts}


def _refer_type_label(attrs: str, blk: str):
    """按 refermsg 的 type 字段全等判定被引用类型 → 固定文案（D2/D3）。

    先取标签属性 type="N"，缺失时回退内层 <type>N</type>；均缺失返回 None。"""
    tm = re.search(r'type\s*=\s*"(\d+)"', attrs)
    if not tm:
        tm = re.search(r"<type>\s*(\d+)\s*</type>", blk)
    return REFER_TYPE_LABELS.get(int(tm.group(1))) if tm else None


def _safe_parse_refer(text: str):
    """_parse_refer 的兜底包装：解析异常只丢弃该条引用并打详细日志，
    绝不让单条坏消息把整个会话的导出/聊天页拖垮（D7 调用点加固）。"""
    try:
        return _parse_refer(text)
    except Exception as e:
        _logger.detailed("parse",
                         f"[refer] 引用解析异常已兜底: {type(e).__name__}: {e}; "
                         f"raw={str(text)[:300]!r}")
        return None


def _iter_dataitem_blocks(text: str):
    """按嵌套深度切分 <dataitem> 块（issue #31）。

    合并转发的 datatype=17 条目内部可以再嵌一层 <recordinfo>/<dataitem>，
    原来的非贪婪正则 ``<dataitem…>(.*?)</dataitem>`` 会截断在外层块的
    第一个内层闭合标签上，导致外层条目的字段串成内层内容。这里用配平
    扫描：只有深度归零才算一个完整块。
    产出 (开标签, 块内文本)。
    """
    token_re = re.compile(r"<dataitem\b[^>]*>|</dataitem>", re.S)
    pos = 0
    while True:
        m = token_re.search(text or "", pos)
        if not m or m.group(0).startswith("</"):
            return
        depth = 1
        i = m.end()
        while depth:
            t = token_re.search(text, i)
            if not t:
                return
            depth += -1 if t.group(0).startswith("</") else 1
            i = t.end()
        yield m.group(0), text[m.end():t.start()]
        pos = i


def _parse_recordinfo(text: str, resolve_many=None, _depth: int = 0) -> dict:
    """appmsg type=19 合并转发热解析（D5，参照 forwardRecordParser 思路）。

    按 <dataitem datatype="N"> 逐条提取 sourcename/sourcetime/datadesc/
    datatitle。sourcetime 兼容两种历史形态：epoch 整数与
    "YYYY-MM-DD HH:MM" 字符串（字符串形态此前 int() 转换失败被静默
    吞掉，子消息时间全丢）。去重只折叠紧邻且完全相同的条目——全局
    去重会把"同一张图连发两次"这类合法重复也折叠掉（真实库 7→6）。
    服务器端形态（无 dataitem、只有 <des> 预览摘要）按行拆
    "发送者: 文本" 成子消息。

    issue #31：除文本外保留每条子消息的媒体引用与原始消息指针——
    - kind: text/image/video/link/file/emoji/record（RECORD_DATATYPE_KINDS）
    - title: 文件/链接的展示标题（datatitle）
    - srcMsgId / srcLocalId / srcCreateTime: 指回原始消息（fromnewmsgid 等）
    - 传入 resolve_many 时用原始消息补全 md5/bubbleMd5/原文，图片即可
      走正常媒体链路导出
    - datatype=17 内含下一层 <recordinfo> 时递归解析（最多 3 层）
    返回 {"title": str, "count": int, "items": [item...]}。
    """
    title = _clean_display_text(_tag_text(text, "title"), strip_html=True) or "聊天记录"
    items = []
    for open_tag, blk in _iter_dataitem_blocks(text or ""):
        dtm = re.search(r'datatype="(\d+)"', open_tag)
        dtype = dtm.group(1) if dtm else ""
        sender = _clean_display_text(_tag_text(blk, "sourcename"))
        time_s = ""
        try:
            ts = int((_tag_text(blk, "sourcetime") or "").strip() or 0)
        except ValueError:
            ts = 0
            # 字符串形态且被 HTML 实体转义（"2026-02-03&#x20;11:14:46"），
            # 还有 12 小时制（"2026-09-04 05:33 PM"）→ 统一归一为 24h 显示
            raw_t = _unescape_bounded(_tag_text(blk, "sourcetime") or "")
            m_t = re.match(r"\s*(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})"
                           r"(?::\d{2})?\s*([AaPp]\.?[Mm]\.?)?", raw_t)
            if m_t:
                y, mo, d, h, mi, ampm = m_t.groups()
                h = int(h)
                if ampm and ampm[0] in "Pp":
                    h = h % 12 + 12
                time_s = f"{y}-{int(mo):02d}-{int(d):02d} {h:02d}:{mi}"
        desc = _clean_display_text(_tag_text(blk, "datadesc"), strip_html=True)
        dtitle = _clean_display_text(_tag_text(blk, "datatitle"), strip_html=True)
        if not desc and not dtitle:
            # 少数版本只落 sourcedesc（文本子消息）
            desc = _clean_display_text(_tag_text(blk, "sourcedesc"), strip_html=True)
        kind = RECORD_DATATYPE_KINDS.get(dtype, "other")
        # 嵌套合并转发（datatype=17 内含下一层 recordinfo）：先解析，再从
        # 外层块里剥掉——否则内层的 datadesc 会冒领外层条目的文本
        nested = None
        if kind == "record" and _depth < 3 and "<recordinfo>" in blk:
            nested = _parse_recordinfo(blk, resolve_many, _depth + 1)
            if not nested.get("items"):
                nested = None
            else:
                blk = re.sub(r"<recordinfo>.*</recordinfo>", "", blk, flags=re.S)
                desc = _clean_display_text(_tag_text(blk, "datadesc"), strip_html=True)
                dtitle = _clean_display_text(_tag_text(blk, "datatitle"), strip_html=True)
        key = (dtype, sender, ts, desc, dtitle)
        # 仅折叠紧邻的完全重复（防解析瑕疵双计），其余保留
        if items and items[-1]["_key"] == key:
            continue
        body = (desc or dtitle or (nested["title"] if nested else "")
                or RECORD_DATATYPE_LABELS.get(dtype, "[消息]"))
        item = {"sender": sender, "ts": ts, "time": time_s,
                "text": body[:200], "datatype": dtype, "kind": kind}
        if dtitle:
            item["title"] = dtitle[:200]
        # 指回原始消息的引用（issue #31：图片/文件归属）
        src_id = _tag_text(blk, "fromnewmsgid").strip()
        if src_id.isdigit():
            item["srcMsgId"] = int(src_id)
        src_lid = _tag_text(blk, "srcMsgLocalid").strip()
        if src_lid.isdigit():
            item["srcLocalId"] = int(src_lid)
        src_ts = _tag_text(blk, "srcMsgCreateTime").strip()
        if src_ts.isdigit():
            item["srcCreateTime"] = int(src_ts)
        if nested is not None:
            item["record"] = nested
        items.append({**item, "_key": key})

    # 用原始消息补全 md5 / 原文（一次批量查询，避免逐条开库）
    if resolve_many is not None and items:
        ids = [it["srcMsgId"] for it in items if it.get("srcMsgId")]
        if ids:
            resolved = resolve_many(ids) or {}
            for it in items:
                r = resolved.get(it.get("srcMsgId"))
                if not r:
                    continue
                it["resolved"] = True
                if r.get("md5"):
                    it["md5"] = r["md5"]
                if r.get("bubbleMd5"):
                    it["bubbleMd5"] = r["bubbleMd5"]
                if r.get("video"):
                    # 合并转发子项里的视频：原始消息行的视频元数据直传
                    it["video"] = r["video"]
                if r.get("text"):
                    it["resolvedText"] = r["text"][:200]
                if r.get("type") is not None:
                    it["resolvedType"] = r["type"]
                # 媒体定位用原始消息的 local_id/create_time（attach 目录依赖）
                it["srcLocalId"] = r.get("localId") or it.get("srcLocalId")
                it["srcCreateTime"] = r.get("ts") or it.get("srcCreateTime")
                # 原始消息所在的会话（跨会话转发时 attach 目录按它算）
                if r.get("chat"):
                    it["srcChat"] = r["chat"]

    for it in items:
        it.pop("_key", None)
    if not items:
        # 服务器端形态：<des> 是 "发送者: 文本" 的多行预览
        des = _clean_display_text(_tag_text(text, "des"), strip_html=True)
        for line in des.splitlines():
            line = line.strip()
            if not line:
                continue
            m_c = re.match(r"^(.{1,40}?)[:：]\s*(.+)$", line, re.S)
            if m_c:
                items.append({"sender": m_c.group(1), "ts": 0, "time": "",
                              "text": m_c.group(2)[:200], "datatype": "1",
                              "kind": "text"})
            else:
                items.append({"sender": "", "ts": 0, "time": "",
                              "text": line[:200], "datatype": "1",
                              "kind": "text"})
    return {"title": title, "count": len(items), "items": items}


_RECORD_IDX_CACHE: dict = {}


_RECORD_IDX_LOCK = threading.Lock()


_RECORD_IDX_MAX_ROWS = 400_000


def _chats_by_md5(acc: Path) -> dict:
    """md5(会话 username) → username（合并转发跨会话回查用）。"""
    out = {}
    sdb = Path(acc) / "session" / "session.db"
    if not sdb.is_file():
        return out
    try:
        with open_readonly_db(sdb) as conn:
            for (un,) in conn.execute("SELECT username FROM SessionTable"):
                un = (un or "").strip()
                if un:
                    out[hashlib.md5(un.encode()).hexdigest()] = un
    except sqlite3.Error as e:
        _logger.detailed("parse", f"[record] 会话表读取失败: {e}")
    return out


def _record_id_index(acc: Path) -> dict:
    """server_id → (db_path, 会话 username) 的全账号索引（带签名缓存）。

    合并转发子项的原始消息大多不在当前会话里（真实库实测 1000/1392 跨会话），
    只查当前会话会漏掉绝大部分图片。索引只存 server_id 与定位信息，不加载
    正文；一次导出只建一次（约 4s / 10 万条），之后按目录签名命中缓存。
    超过 _RECORD_IDX_MAX_ROWS 时返回空 dict，调用方回退到同会话回查。
    """
    key = str(Path(acc).resolve())
    sig = _dir_signature(Path(acc) / "message")
    with _RECORD_IDX_LOCK:
        hit = _RECORD_IDX_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]
    idx = {}
    total = 0
    chat_by_md5 = _chats_by_md5(acc)
    for table, dbs in shard_index(Path(acc) / "message").items():
        chat = chat_by_md5.get(table[4:])
        if not chat:
            continue
        for db in dbs:
            try:
                with open_readonly_db(db) as conn:
                    for (sid,) in conn.execute(
                            f'SELECT server_id FROM [{table}] WHERE server_id>0'):
                        idx[int(sid)] = (str(db), chat)
                        total += 1
                        if total > _RECORD_IDX_MAX_ROWS:
                            _logger.warn("parse", "[record] 消息量超过跨会话索引上限，"
                                                  "回退到同会话回查")
                            with _RECORD_IDX_LOCK:
                                _RECORD_IDX_CACHE[key] = (sig, {})
                            return {}
            except sqlite3.Error:
                continue
    with _RECORD_IDX_LOCK:
        _RECORD_IDX_CACHE[key] = (sig, idx)
    return idx


def make_record_resolver(acc: Path, chat: str):
    """构造合并转发子项的原始消息解析器（issue #31）。

    返回 ``resolve_many(ids) -> {server_id: {...}}``：按 ``server_id`` 批量
    回查原始消息，取出类型/原文/媒体 md5 以及原始消息所在的会话（``chat``）。
    子消息的 ``fromnewmsgid`` 指向的就是原始消息的 server_id——命中后图片
    即可用正常媒体链路（attach/Bubble/Thumb）导出，而不是只剩 "[图片]" 占位。

    跨会话是常态（真实库 1000/1392），优先用全账号 server_id 索引；索引
    不可用（超大账号）时退回只查当前会话。未命中（原始消息已删除/不在本
    账号）时不返回条目，调用方保留占位文案——这是数据本身的边界，不编造。
    """
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    cache: dict = {}

    def _fetch(db: str, tbl: str, ids: list) -> dict:
        out = {}
        with open_readonly_db(db) as conn:
            for start in range(0, len(ids), 900):  # SQLite 变量上限内
                chunk = ids[start:start + 900]
                q = (f"SELECT server_id, local_id, create_time, local_type, "
                     f"message_content, packed_info_data FROM [{tbl}] "
                     f"WHERE server_id IN ({','.join('?' * len(chunk))})")
                for sid, lid, ts, ltype, content, packed in conn.execute(q, chunk):
                    t = (ltype or 0) & 0xFFFF
                    raw = _decode_content(content)
                    # 群聊原文带 "wxid:\n" 前缀，展示层不需要
                    m = SENDER_PREFIX_RE.match(raw[:100]) if raw else None
                    body = raw[m.end():] if m else raw
                    md5, bubble, _v, _s, _vm = enrich_message_row(t, raw, packed)
                    out[int(sid)] = {"localId": lid, "ts": ts or 0, "type": t,
                                     "text": body, "md5": md5, "bubbleMd5": bubble,
                                     "video": _vm}
        return out

    def resolve_many(ids) -> dict:
        want = [int(i) for i in ids if i]
        todo = [i for i in want if i not in cache]
        if todo:
            idx = _record_id_index(acc)
            if idx:
                groups: dict = {}
                for sid in todo:
                    hit = idx.get(sid)
                    if hit:
                        groups.setdefault(hit, []).append(sid)
                for (db, chat_orig), sids in groups.items():
                    tbl = "Msg_" + hashlib.md5(chat_orig.encode()).hexdigest()
                    try:
                        for sid, rec in _fetch(db, tbl, sids).items():
                            rec["chat"] = chat_orig
                            cache[sid] = rec
                    except sqlite3.Error as e:
                        _logger.detailed("parse", f"[record] 跨会话回查失败 "
                                                  f"db={Path(db).name}: {e}")
                todo = [i for i in todo if i not in cache]
            else:
                # 回退：只查当前会话
                for db in shards_for(acc, chat):
                    try:
                        for sid, rec in _fetch(str(db), table, todo).items():
                            rec["chat"] = chat
                            cache[sid] = rec
                    except sqlite3.Error as e:
                        _logger.detailed("parse", f"[record] 同会话回查失败 "
                                                  f"db={Path(db).name}: {e}")
                    todo = [i for i in todo if i not in cache]
                    if not todo:
                        break
            for i in todo:  # 查不到也缓存，避免同一次导出反复扫库
                cache[i] = None
        return {i: cache[i] for i in want if cache.get(i)}

    return resolve_many


def _parse_finder_feed(text: str):
    """appmsg type=51 视频号卡片：提取客户端展示所需的展示信息。

    PC 微信对这类消息只落了占位 title（"当前版本不支持展示该内容…"），
    真正的展示数据在 <finderFeed>：作者昵称/头像、视频描述、封面图、时长。
    播放不强求（无稳定的复现链接，scheme 无公开格式），只还原"客户端里
    能看到的信息"。coverUrl/thumbUrl 与 avatar 都是腾讯 CDN 公网直链。
    """
    if not text or "<finderFeed>" not in text:
        return None

    def _tag(tag):
        # 开标签名必须止于空白或 `>`，且不能自闭合：`<nickname[^>]*>` 会把
        # `<nicknameFlag/>`、带属性自闭合的 `<nickname … />`（findernamecard
        # 名片形态实测存在）误当开标签，捕获组一路吞到 <finderFeed> 深处
        # 真正的 </nickname>，整段 XML 进入展示字段（昵称位显示裸 XML）。
        m = re.search(rf"<{tag}(?:\s[^>]*?)?(?<!/)>(.*?)</{tag}>", text, re.S)
        if not m:
            return None
        # 字段常带 CDATA 包装（实测同一会话两种形态并存），剥壳并有限次解码实体
        return _clean_display_text(m.group(1))

    def _int(tag):
        v = _tag(tag)
        try:
            n = int(v)
        except (TypeError, ValueError):
            return None
        return n if n > 0 else None      # duration=-1 表示直播/无效

    nickname = _clean_nullable_text(_tag("nickname"))
    desc = _clean_nullable_text(_tag("desc"))
    cover = _clean_nullable_text(_tag("coverUrl")) or _clean_nullable_text(_tag("thumbUrl"))
    if not (nickname or desc or cover):
        return None
    return {
        "nickname": nickname,
        "desc": desc,
        "avatar": _clean_nullable_text(_tag("avatar")),
        "cover": cover,
        "duration": _int("duration"),
        "mediaCount": _int("mediaCount"),
        "nonce": _clean_nullable_text(_tag("objectNonceId")),
    }


def parse_quote_or_link(t: int, text: str, local_id=None, ts=None, resolve_many=None):
    """type 57 / 49 的引用与链接卡统一分流（公共函数）。

    build_messages / messages / export_stream._enrich_row 三处原先逐字重复
    同一段 md5/49-57 门控与引用分流逻辑，改类型判定必须三处同步——现收敛
    到这里。返回 (quote, link, record, channels)。

    local_id / ts 为可选定位上下文（审计 §4.3）：解析"无异常但返回 None"
    的兜底分支（即前端出现 [引用]/[链接] 文案的场景）会带这两个字段记
    detailed 日志；解析**异常**路径已由 _safe_parse_refer 记录，不重复埋点。

    resolve_many: 合并转发子项的原始消息解析器（issue #31），签名见
    make_record_resolver；不传则子项只有占位文案。
    """
    def _raw_head(s: str) -> str:
        # 正文只记 hex 头 + 长度（_FILE_LOG 存未脱敏原文，绝不透传正文）
        return (s or "").encode("utf-8", "replace")[:16].hex()

    quote = link = record = channels = None
    if t == 57:
        quote = _safe_parse_refer(text)
        if quote is None:
            # ring=False：逐条埋点只进文件轨，防大导出冲掉日志页环形缓冲
            _logger.detailed("parse", f"[quote] t=57 未匹配到 refermsg（将显示 [引用]）"
                                      f"local_id={local_id} ts={ts} "
                                      f"raw_len={len(text or '')} raw_head={_raw_head(text)}",
                             ring=False)
    elif t == 49:
        if has_refermsg(text):
            quote = _safe_parse_refer(text)
            if quote is None:
                _logger.detailed("parse", f"[quote] t=49 refermsg 解析为空（将显示 [引用]）"
                                          f"local_id={local_id} ts={ts} "
                                          f"raw_len={len(text or '')} raw_head={_raw_head(text)}",
                                 ring=False)
        elif _is_recordinfo(text):
            record = _parse_recordinfo(text, resolve_many)
        elif "<finderFeed>" in text:
            # 视频号卡片：占位 title/url（升级提示页）没有展示价值，不生成链接卡
            channels = _parse_finder_feed(text)
        elif "<finderLiveProductShare" in text or _FINDER_LIVE_TAG_RE.search(text):
            # 直播/直播商品：PC 微信占位 title 为“当前版本不支持展示该内容”，不生成无效链接卡
            pass
        else:
            title, url, des = _parse_appmsg(text)
            if not title and _is_group_announcement(text):
                title = _parse_group_announcement(text) or None
            if not title and "<findernamecard>" in text:
                raw_t = _clean_display_text(_tag_text(text, "title"), strip_html=True)
                if _is_unsupported_placeholder(raw_t):
                    return quote, None, record, channels
            safe_url = _safe_link_url(url)
            if safe_url and safe_url != url:
                _logger.detailed("parse", f"[link] t=49 url 非白名单协议已丢弃 "
                                          f"local_id={local_id} ts={ts}",
                                 ring=False)
            if title or safe_url:
                fallback_title = title or des or _url_hostname(safe_url) or "链接"
                link = {"title": fallback_title, "url": safe_url, "desc": des}
            else:
                _logger.detailed("parse", f"[link] t=49 无 title/url（将显示 [链接]）"
                                          f"local_id={local_id} ts={ts} "
                                          f"raw_len={len(text or '')} raw_head={_raw_head(text)}",
                                 ring=False)
    return quote, link, record, channels


def _parse_video_meta(text: str):
    """type 43 视频：从 <videomsg> 采集播放时长/体积，供前端角标与导出。

    属性形如 playlength="152"（秒）、length="4085923"（字节）；转发场景标签
    可多行，必须 re.S。两属性全缺（某些系统转发的空壳）返回 None。
    """
    if not text or "<videomsg" not in text:
        return None
    m = re.search(r"<videomsg\b[^>]*>", text, re.S)
    if not m:
        return None
    tag = m.group(0)

    def _int(attr: str):
        v = re.search(rf'\b{attr}\s*=\s*"(\d+)"', tag)
        return int(v.group(1)) if v else None

    dur = _int("playlength")
    size = _int("length")
    if dur is None and size is None:
        return None
    return {"duration": dur, "size": size}


def _parse_emoji_meta(text: str):
    """type 47 动画表情：从消息 XML 提取 CDN 直链与尺寸。

    本地 Emoticon 缓存是微信私有封装（非 V2 容器、无已知图像签名，实测 83 个
    全部解不开），而 XML 的 cdnurl 指向的 CDN 资源是明文 GIF/PNG（实测验证，
    aeskey 只用于 encrypturl 加密变体），所以表情包渲染走 CDN 下载。
    属性形如 `cdnurl = "..."` / `aeskey= "..."`，等号两侧空格不固定。
    """
    if not text or "<emoji" not in text:
        return None
    m = re.search(r'cdnurl\s*=\s*"([^"]+)"', text)
    if not m or not m.group(1):
        return None
    meta = {"url": m.group(1).replace("&amp;", "&")}
    for attr, key in (("width", "w"), ("height", "h")):
        sm = re.search(rf'{attr}\s*=\s*"(\d+)"', text)
        if sm:
            meta[key] = int(sm.group(1))
    return meta


def enrich_message_row(t: int, text: str, packed):
    """md5 / 气泡 md5 / 语音元数据 / 表情包元数据 / 视频元数据采集（原三处逐字重复逻辑收敛于此）。"""
    md5 = media.extract_md5_from_xml(text) if t in (3, 47) else None
    voice_meta = voice.parse_voice_meta(text) if t == 34 else None
    sticker = _parse_emoji_meta(text) if t == 47 else None
    video_meta = _parse_video_meta(text) if t == 43 else None
    bubble_md5 = None
    if t in (3, 47) and packed:
        m2 = re.search(rb"[0-9a-f]{32}", bytes(packed))
        bubble_md5 = m2.group().decode() if m2 else None
    if t == 43:
        # 4.x 视频的消息→文件关联键，优先级按实机命中率定：
        # ① packed_info_data 的 protobuf field 8（"\x42\x20"+32hex）——真库
        #    实测磁盘文件名跟的是它（155 个 mp4 里命中 9 个）；
        # ② field8 形态缺席时退 packed 首枚 32hex；
        # ③ XML <videomsg md5=...> 属性——实测与磁盘文件名不是同一个 md5
        #    （同一批消息 0 命中），仅作为上两种都缺时的兜底。
        # 与文件内容 md5 也无关（实测 5/5 均不同）。
        md5 = None
        if packed:
            pk = bytes(packed)
            m2 = re.search(rb"\x42\x20([0-9a-f]{32})", pk)
            if m2:
                md5 = m2.group(1).decode()
            else:
                m3 = re.search(rb"[0-9a-f]{32}", pk)
                md5 = m3.group().decode() if m3 else None
        if not md5:
            md5 = media.extract_md5_from_xml(text)
    return md5, bubble_md5, voice_meta, sticker, video_meta


def message_kind(t: int, quote, link, channels=None, record=None) -> str:
    """按类型与解析结果定 kind（原三处重复逻辑收敛于此）。"""
    if t == 57 or (t == 49 and quote):
        return "quote"
    if t == 49 and channels:
        return "channels"
    if t == 49 and record:
        # issue #31：合并转发单列一类，前端可单独筛选/渲染子消息
        return "record"
    if t == 49 and link and link.get("url"):
        return "link"
    return KIND_MAP.get(t, "text")


def resolve_sender(text: str, rsid, smap: dict, origin, names: dict,
                   my_base: str, self_ids, is_group: bool, chat: str,
                   is_sys: bool = False):
    """剥离发送者前缀并归一化 sender_wxid 与 is_me（网页/导出/MCP 共用）。

    is_sys=True（10000/10002 系统/撤回消息）时不做“未知即对方”的私聊回退，
    避免系统提示被误归属到好友名下。
    返回 ``(clean_text, sender_wxid, is_me)``。
    """
    sender_wxid = ""
    m = SENDER_PREFIX_RE.match(text[:100]) if text else None
    if m and (m.group(1).startswith("wxid_") or m.group(1).startswith("gh_")
              or m.group(1).endswith("@chatroom")):
        sender_wxid = m.group(1)
        text = text[m.end():]
    if not sender_wxid and rsid:
        sender_wxid = smap.get(int(rsid), "")
    if is_sys:
        if sender_wxid == chat:
            sender_wxid = ""
        is_me = bool(sender_wxid and sender_wxid in self_ids)
        return text, sender_wxid, is_me
    if not is_group:
        if sender_wxid and sender_wxid != chat:
            pass
        elif origin == 1:
            sender_wxid = my_base
        else:
            sender_wxid = chat
    if is_group and not sender_wxid and origin == 1:
        sender_wxid = my_base
    is_me = bool(sender_wxid in self_ids)
    # 本人发送者归一到展示用 wxid：设备后缀变体不在联系人表，
    # 不归一的话 sender_name/头像落不到本人身上
    if is_me and sender_wxid != my_base and sender_wxid not in names \
            and my_base in names:
        sender_wxid = my_base
    if is_group and not is_me and sender_wxid == chat:
        sender_wxid = ""
    return text, sender_wxid, is_me


def _build_dual_message(local_id, server_id, ltype, ts, origin, rsid,
                        content, packed, smap, names, my_base, self_ids,
                        is_group, chat, resolve_many=None) -> dict:
    """将单条原始行构造成兼具前端与导出形状的消息 dict。"""
    text = _decode_content(content)
    raw_text = text
    t = ltype & 0xFFFF
    is_sys = t in (10000, 10002)
    text, sender_wxid, is_me = resolve_sender(
        text, rsid, smap, origin, names, my_base, self_ids, is_group, chat,
        is_sys=is_sys)

    md5, bubble_md5, voice_meta, sticker, video_meta = enrich_message_row(
        t, text, packed)

    quote, link, record, channels = parse_quote_or_link(
        t, text, local_id=local_id, ts=ts, resolve_many=resolve_many)
    transfer, redpacket = parse_wcpayinfo(ltype, text)
    call_meta = parse_call_meta(text) if t == 50 else None
    card_meta = parse_card_meta(text) if t == 42 else None
    kind = message_kind(t, quote, link, channels, record)
    formatted = _fmt(ltype, text) if t != 1 else text
    if sender_wxid:
        sender_display = names.get(sender_wxid, sender_wxid)
        sender_name = sender_display
        sender_username = sender_wxid
    elif is_sys:
        sender_display = "系统"
        sender_name = ""
        sender_username = ""
    elif is_group:
        sender_display = ""
        sender_name = ""
        sender_username = ""
    else:
        sender_display = names.get(chat, chat)
        sender_name = sender_display
        sender_username = chat

    return {
        # 前端形状
        "id": local_id,
        "ts": ts or 0,
        "type": t,
        "kind": kind,
        "sender_wxid": sender_wxid,
        "sender_name": sender_name,
        "is_me": bool(is_me),
        "md5": md5,
        "bubble_md5": bubble_md5,
        "voice": voice_meta,
        "video": video_meta,
        "sticker": sticker,
        "channels": channels,
        "quote": quote,
        "link": link,
        "record": record,
        "transfer": transfer,
        "redpacket": redpacket,
        "call": call_meta,
        "card": card_meta,
        "text": formatted,
        # 导出形状（CipherTalk 风格）
        "localId": local_id,
        "platformMessageId": str(server_id or ""),
        "createTime": ts or 0,
        "localType": t,
        "rawLocalType": ltype,
        "originSource": origin,
        "typeName": TYPE_NAMES.get(t, f"类型{t}"),
        "rawContent": raw_text,
        "content": formatted,
        "isSend": 1 if is_me else 0,
        "senderUsername": sender_username,
        "senderDisplayName": sender_display,
    }


def build_messages(acc: Path, chat: str, start_ts=None, end_ts=None,
                   account: str = None):
    """读取一个会话的全部消息并富化。

    生产调用方只有 MCP（mcp_server.tool_search_messages）；
    导出走 export_stream.message_stream，API /messages 是端点内联查询。

    account: 数据库归属账号（wxid），用于判定 is_me；None 时从 acc 推断。
    返回 dict 列表，字段同时服务前端（id/ts/kind/...）与导出（CipherTalk 风格）。
    """
    account = account or acc.name
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    names = _contact_names(acc)
    my_base, self_ids = self_ids_for(acc, account)
    is_group = chat.endswith("@chatroom")
    # 合并转发子项 → 原始消息（issue #31）；惰性连接，只有遇到记录消息才查库
    resolve_many = make_record_resolver(acc, chat)

    rows = []
    # 用分片索引直接定位分片，避免每个会话都把十几个库全打开查一遍
    for db in shards_for(acc, chat):
        try:
            with open_readonly_db(db) as conn:
                smap = _sender_map(conn)
                for r in conn.execute(
                        f"SELECT local_id, server_id, local_type, create_time, "
                        f"origin_source, real_sender_id, message_content, "
                        f"packed_info_data FROM [{table}] "
                        f"ORDER BY create_time ASC, local_id ASC"):
                    rows.append(r + (smap,))
        except sqlite3.Error as e:
            # 生产调用方只有 MCP：该分片 0 条消息 → MCP 工具结果缺段（数据完整性）
            _logger.error("api", f"[build] 表查询失败 chat={chat} db={db.name}: {e}")

    rows.sort(key=lambda r: (r[3] or 0, r[0] or 0))
    msgs = []
    for local_id, server_id, ltype, ts, origin, rsid, content, packed, smap in rows:
        if start_ts and (ts or 0) < start_ts:
            continue
        if end_ts and (ts or 0) > end_ts:
            continue
        msgs.append(_build_dual_message(
            local_id, server_id, ltype, ts, origin, rsid, content, packed,
            smap, names, my_base, self_ids, is_group, chat,
            resolve_many=resolve_many))
    return msgs


def build_messages_tail(acc: Path, chat: str, account: str = None,
                        limit: int = 100) -> "tuple[list, int]":
    """只读取并解码最近 limit 条消息（MCP tool_get_messages 专用，避免全量构建切片）。

    返回 ``(msgs_asc, total_count)``：``msgs_asc`` 按时间正序最多 ``limit`` 条，
    ``total_count`` 为会话全分片总消息数。
    """
    account = account or acc.name
    limit = max(1, int(limit or 100))
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    names = _contact_names(acc)
    my_base, self_ids = self_ids_for(acc, account)
    is_group = chat.endswith("@chatroom")
    resolve_many = make_record_resolver(acc, chat)

    total = 0
    rows = []
    for db in reversed(shards_for(acc, chat)):
        try:
            with open_readonly_db(db) as conn:
                cnt_row = conn.execute(f"SELECT COUNT(*) FROM [{table}]").fetchone()
                total += int(cnt_row[0] or 0) if cnt_row else 0
                smap = _sender_map(conn)
                for r in conn.execute(
                        f"SELECT local_id, server_id, local_type, create_time, "
                        f"origin_source, real_sender_id, message_content, "
                        f"packed_info_data FROM [{table}] "
                        f"ORDER BY create_time DESC, local_id DESC LIMIT ?",
                        (limit,)):
                    rows.append(r + (smap,))
        except sqlite3.Error as e:
            _logger.error("api", f"[build_tail] 表查询失败 chat={chat} db={db.name}: {e}")

    rows.sort(key=lambda r: (r[3] or 0, r[0] or 0))
    tail_rows = rows[-limit:] if len(rows) > limit else rows
    msgs = [
        _build_dual_message(
            local_id, server_id, ltype, ts, origin, rsid, content, packed,
            smap, names, my_base, self_ids, is_group, chat,
            resolve_many=resolve_many)
        for (local_id, server_id, ltype, ts, origin, rsid,
             content, packed, smap) in tail_rows
    ]
    return msgs, total


def _enrich_chat_row(local_id, server_id, t, ts, origin, rsid, text, packed,
                     smap, names, my_base, self_ids, is_group, chat,
                     resolve_many=None) -> dict:
    """单条消息行 → 前端气泡形状。/messages 的富化逻辑，普通分页与筛选
    搜索两条路径共用；text 必须已经过 _decode_content。

    t 为原始 local_type（复合 49 保留高 16 位 subtype）。类型判定/富化按
    低 16 位基本类型进行；_fmt 收完整值才能输出 [转账]/[红包]/[拍一拍] 等
    细分文案，否则复合 49 会统一退化成 [链接]。

    resolve_many: 合并转发子项的原始消息解析器（issue #31），见
    make_record_resolver。"""
    base_t = (t or 0) & 0xFFFF
    is_sys = base_t in (10000, 10002)
    text, sender_wxid, is_me = resolve_sender(
        text, rsid, smap, origin, names, my_base, self_ids, is_group, chat,
        is_sys=is_sys)

    md5, bubble_md5, voice_meta, sticker, video_meta = enrich_message_row(base_t, text, packed)
    quote, link, record, channels = parse_quote_or_link(
        base_t, text, local_id=local_id, ts=ts, resolve_many=resolve_many)
    transfer, redpacket = parse_wcpayinfo(t, text)
    call_meta = parse_call_meta(text) if base_t == 50 else None
    card_meta = parse_card_meta(text) if base_t == 42 else None
    kind = message_kind(base_t, quote, link, channels, record)
    return {
        "id": local_id, "platformMessageId": str(server_id or ""),
        "ts": ts or 0, "type": base_t, "rawLocalType": t, "kind": kind,
        "sender_wxid": sender_wxid,
        "sender_name": names.get(sender_wxid, sender_wxid) if sender_wxid
        else ("系统" if is_sys else (names.get(chat, chat) if not is_group else "")),
        "is_me": bool(is_me), "md5": md5, "bubble_md5": bubble_md5,
        "voice": voice_meta, "video": video_meta, "sticker": sticker, "channels": channels,
        "quote": quote, "link": link, "record": record,
        "transfer": transfer, "redpacket": redpacket,
        "call": call_meta, "card": card_meta,
        "text": _fmt(t, text) if base_t != 1 else text,
    }


