"""会话分类单一数据源：聊天页、导出页、统计与 MCP 共用同一套判定。

判定输入全部来自解密产物本身（会话 username、contact.db 的联系人字段、
biz_info 公众号注册表），不依赖昵称关键词，避免误伤昵称含“老师/客服”的
真实好友。前端只根据返回的 category 做分组展示，不重复实现业务规则。
"""

# 分类值（稳定的 API 契约；前端 common.js 里有一份展示用标签表）
CATEGORY_FRIEND = "friend"
CATEGORY_GROUP = "group"
CATEGORY_OFFICIAL = "official"
CATEGORY_WECOM = "wecom"
CATEGORY_KEFU = "kefu"
CATEGORY_BOT = "bot"
CATEGORY_SYSTEM = "system"
CATEGORY_NONFRIEND = "nonfriend"

CATEGORY_LABELS = {
    CATEGORY_FRIEND: "私聊",
    CATEGORY_GROUP: "群聊",
    CATEGORY_OFFICIAL: "公众号",
    CATEGORY_WECOM: "企业微信",
    CATEGORY_KEFU: "客服",
    CATEGORY_BOT: "机器人",
    CATEGORY_SYSTEM: "系统",
    CATEGORY_NONFRIEND: "非好友",
}

# 无联系人记录时的友好展示名（避免把内部 username 直接甩给用户）
FALLBACK_DISPLAY = {
    CATEGORY_OFFICIAL: "未知公众号",
    CATEGORY_WECOM: "未知企业微信会话",
    CATEGORY_KEFU: "未知客服会话",
    CATEGORY_BOT: "机器人会话",
    CATEGORY_SYSTEM: "系统会话",
    CATEGORY_NONFRIEND: "未知非好友",
}

# 系统/工具会话：不是真人联系人，也不属于公众号或企微/客服。
SYSTEM_USERNAMES = {
    "filehelper", "newsapp", "fmessage", "weibo", "qqmail",
    "floatbottle", "medianote", "tmessage", "qmessage",
    "officialaccounts", "notification_messages", "exmail_tool",
    "notifymessage", "masssendapp", "blogapp", "helper_entry",
    "weixin",
    "opencustomerservicemsg", "@opencustomerservicemsg",
    "wa_app_kefu_message",
    "brandsessionholder", "brandservicesessionholder",
    "@placeholder_foldgroup",
}


def _to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def classify_username(username: str, *, local_type=None, verify_flag=0,
                      alias: str = "", in_biz: bool = False,
                      is_self: bool = False) -> str:
    """按证据优先级返回会话 category。

    `in_biz` 表示是否出现在 contact.db::biz_info 公众号注册表中；
    旧库没有该表时传 False，仍由 gh_ / verify_flag+alias 等规则兜底。
    """
    un = (username or "").strip()
    if not un:
        return CATEGORY_SYSTEM
    if un.endswith("@chatroom"):
        return CATEGORY_GROUP
    if un.endswith("@kefu.openim"):
        return CATEGORY_KEFU
    if un.endswith("@openim"):
        return CATEGORY_WECOM
    if un.endswith("@weclaw"):
        return CATEGORY_BOT

    lt = None if local_type is None else _to_int(local_type)
    # 公众号/服务号：gh_ 前缀、biz_info 注册表、联系人表 local_type=4，
    # 或 stats 一贯使用的「认证标记 + 对外 alias」兜底（非 gh_ 的媒体号）。
    if (un.startswith("gh_")
            or bool(in_biz)
            or lt == 4
            or (_to_int(verify_flag) and (alias or "").strip())):
        return CATEGORY_OFFICIAL

    if is_self or un.lower() in SYSTEM_USERNAMES:
        return CATEGORY_SYSTEM
    if lt == 3:
        return CATEGORY_NONFRIEND
    return CATEGORY_FRIEND


def classify_label(category: str) -> str:
    return CATEGORY_LABELS.get(category or "", CATEGORY_LABELS[CATEGORY_FRIEND])


def fallback_display(category: str) -> str:
    return FALLBACK_DISPLAY.get(category or "", "")


def is_private_chat(username: str, verify_flag: int = 0, alias: str = "",
                    local_type=None, in_biz: bool = False) -> bool:
    """统计口径的「私聊」：分类必须严格等于普通好友（其余都不算私聊）。"""
    return classify_username(
        username, local_type=local_type, verify_flag=verify_flag,
        alias=alias, in_biz=in_biz,
    ) == CATEGORY_FRIEND
