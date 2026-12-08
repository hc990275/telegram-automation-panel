"""Validation and normalization for personal-account reply rules.

This module has no Telegram or application imports so it can be tested without
credentials, sessions, network access, or starting the web application.
"""
import copy
import re

from monitor_policy import reference


MAX_RULES = 100
MAX_REPLIES = 50
MAX_PHRASES = 100
MAX_TEMPLATES = 100
# One rule may watch several people; the reply wording and limits stay shared.
MAX_TARGETS = 20
# One rule may watch several groups at once; each is an exact reference.
MAX_CHATS = 20
DEFAULT_DELETE_AFTER = 0
DEFAULT_DAILY_LIMIT = 10
_TARGET_SEPARATORS = re.compile(r"[,，;；、\s]+")


def split_targets(value):
    """Split a monitored-person field into individual references.

    Accepts a single entry, or several separated by comma (ASCII or Chinese),
    semicolon, enumeration comma or whitespace/newline. Returned items keep
    their original text; validation happens in ``validate_reply_rules``.
    """
    if isinstance(value, (list, tuple)):
        parts = (str(item) for item in value)
    else:
        parts = _TARGET_SEPARATORS.split(str(value or ""))
    return [part.strip() for part in parts if part and part.strip()]


def split_chats(value):
    """Split a monitored-group field into individual references.

    Accepts a single group, or several separated by comma / Chinese comma /
    semicolon / enumeration comma / whitespace or newline. Group references
    never contain whitespace, so a shared separator set is safe.
    """
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return split_targets(value)


# A template is a named, reusable rule preset. Account/chat/user may be blank
# so a template can hold only the reply wording; placeholders let the normal
# rule validator check the rest, then blanks are restored in the saved copy.
_TEMPLATE_FIELDS = {"id", "name", "account_id", "chat", "chats", "user", "replies", "mention"}
_PLACEHOLDER_RULE = {"account_id": "template-account-placeholder",
                     "chat": "-1000000000000", "chats": None, "user": "12345678"}


def _text(value, name, maximum=4000, required=True):
    if not isinstance(value, str):
        raise ValueError(f"{name}必须是文字")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{name}不能为空")
    if len(value) > maximum:
        raise ValueError(f"{name}过长")
    return value


def _non_negative_int(value, name, maximum):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= maximum:
        raise ValueError(f"{name}须为 0–{maximum} 的整数")
    return value


def _clock(value, name):
    if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}", value):
        raise ValueError(f"{name}须为 HH:MM")
    hour, minute = map(int, value.split(":"))
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError(f"{name}须为 HH:MM")
    return f"{hour:02d}:{minute:02d}"


def _windows(value):
    if not isinstance(value, list) or len(value) > 24:
        raise ValueError("时间段最多 24 个")
    result = []
    for row in value:
        if not isinstance(row, dict) or set(row) != {"start", "end"}:
            raise ValueError("时间段须包含 start 和 end")
        result.append({"start": _clock(row["start"], "开始时间"),
                       "end": _clock(row["end"], "结束时间")})
    return result


def _reply(value, index=0):
    if not isinstance(value, dict):
        raise ValueError("回复项无效")
    allowed = {"id", "text", "delete_after", "daily_limit"}
    if set(value) - allowed:
        raise ValueError("回复项包含未知字段")
    item = {
        "id": _text(str(value.get("id", f"reply-{index + 1}")), "回复 ID", 100),
        "text": _text(value.get("text", ""), "回复内容"),
        "delete_after": _non_negative_int(value.get("delete_after", DEFAULT_DELETE_AFTER), "撤回秒数", 3600),
        "daily_limit": _non_negative_int(value.get("daily_limit", DEFAULT_DAILY_LIMIT), "每日次数", 100000),
    }
    return item


def _mention(value):
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError("定时附加 @ 配置无效")
    allowed = {"enabled", "windows", "phrases", "delete_after", "daily_limit"}
    if set(value) - allowed:
        raise ValueError("定时附加 @ 配置包含未知字段")
    enabled = value.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("定时附加 @ 开关无效")
    windows = _windows(value.get("windows", []))
    phrases = value.get("phrases", [])
    if isinstance(phrases, str):
        phrases = re.split(r"[,，\n]", phrases)
    if not isinstance(phrases, list) or len(phrases) > MAX_PHRASES:
        raise ValueError("附加语句最多 100 条")
    phrases = list(dict.fromkeys(_text(item, "附加语句", 4000) for item in phrases if str(item).strip()))
    if enabled and (not windows or not phrases):
        raise ValueError("开启定时附加 @ 时，必须配置时间段和语句")
    return {
        "enabled": enabled,
        "windows": windows,
        "phrases": phrases,
        "delete_after": _non_negative_int(value.get("delete_after", DEFAULT_DELETE_AFTER), "附加语句撤回秒数", 3600),
        "daily_limit": _non_negative_int(value.get("daily_limit", DEFAULT_DAILY_LIMIT), "附加语句每日次数", 100000),
    }


def validate_reply_rules(value):
    """Return a canonical copy; invalid persisted or submitted data fails closed."""
    if not isinstance(value, list) or len(value) > MAX_RULES:
        raise ValueError("个人回复规则须为列表，最多 100 条")
    result = []
    seen = set()
    for index, raw in enumerate(value):
        if not isinstance(raw, dict):
            raise ValueError("个人回复规则无效")
        allowed = {"id", "enabled", "account_id", "chat", "chats", "user", "replies", "mention"}
        if set(raw) - allowed:
            raise ValueError("个人回复规则包含未知字段")
        account_id = _text(raw.get("account_id", ""), "个人账号", 200)
        # A rule may watch one or several groups. The legacy single `chat`
        # string and the new `chats` list are merged; each entry is an exact
        # reference (t.me link, @username or numeric ID), never several in one.
        raw_chats = split_chats(raw.get("chats") or raw.get("chat", ""))
        if not raw_chats:
            raise ValueError("监听群组不能为空")
        if len(raw_chats) > MAX_CHATS:
            raise ValueError(f"监听群组最多 {MAX_CHATS} 个")
        chats = []
        for item in raw_chats:
            target = reference(item, bot=False)
            if target not in chats:
                chats.append(target)
        chat = chats[0]
        # A target person may be supplied as a positive numeric ID or username.
        # Several people may share one rule, separated by comma/semicolon/space.
        raw_users = split_targets(raw.get("user", ""))
        if not raw_users:
            raise ValueError("监听个人不能为空")
        if len(raw_users) > MAX_TARGETS:
            raise ValueError(f"监听个人最多 {MAX_TARGETS} 个")
        users = []
        for item in raw_users:
            target = reference(item, bot=True)
            if str(target).startswith("-"):
                raise ValueError("监听个人不能使用负数 ID")
            if target not in users:
                users.append(target)
        user = ",".join(users)
        replies = raw.get("replies", [])
        if not isinstance(replies, list) or not 1 <= len(replies) <= MAX_REPLIES:
            raise ValueError("每条个人回复规则须配置 1–50 条回复")
        replies = [_reply(item, index) for index, item in enumerate(replies)]
        reply_ids = [item["id"] for item in replies]
        if len(set(reply_ids)) != len(reply_ids):
            raise ValueError("同一规则内回复 ID 不能重复")
        item_id = _text(str(raw.get("id", f"reply-rule-{index + 1}")), "规则 ID", 200)
        if item_id in seen:
            raise ValueError("个人回复规则 ID 不能重复")
        seen.add(item_id)
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("个人回复规则开关无效")
        result.append({"id": item_id, "enabled": enabled, "account_id": account_id,
                       "chat": chat, "chats": chats, "user": user, "replies": replies,
                       "mention": _mention(raw.get("mention"))})
    return result


def within_windows(now_minutes, windows):
    """Time windows use Beijing local minutes and support crossing midnight."""
    for row in windows:
        start = int(row["start"][:2]) * 60 + int(row["start"][3:])
        end = int(row["end"][:2]) * 60 + int(row["end"][3:])
        if start == end or (start < end and start <= now_minutes < end) or (start > end and (now_minutes >= start or now_minutes < end)):
            return True
    return False


def validate_reply_templates(value):
    """Canonical copy of reusable reply templates; blanks allowed for targets.

    Templates reuse the same reply/mention validation as rules (so wording and
    settings can never bypass the limits) while keeping the account/group/person
    fields optional. Those three fields, when set, are still validated with the
    normal ``reference`` rules.
    """
    if value is None:
        value = []
    if not isinstance(value, list) or len(value) > MAX_TEMPLATES:
        raise ValueError(f"回复模板须为列表，最多 {MAX_TEMPLATES} 个")
    result, seen = [], set()
    for index, raw in enumerate(value):
        if not isinstance(raw, dict):
            raise ValueError("回复模板无效")
        if set(raw) - _TEMPLATE_FIELDS:
            raise ValueError("回复模板包含未知字段")
        template_id = _text(str(raw.get("id", f"template-{index + 1}")), "模板 ID", 200)
        if template_id in seen:
            raise ValueError("回复模板 ID 不能重复")
        seen.add(template_id)
        name = _text(raw.get("name", ""), "模板名称", 100)
        # Build a rule-shaped dict: only the fields the rule validator knows.
        filled = {key: raw.get(key) for key in _PLACEHOLDER_RULE}
        filled['replies'] = raw.get('replies', [])
        filled['mention'] = raw.get('mention')
        restored = {}
        for key, placeholder in _PLACEHOLDER_RULE.items():
            if key == 'chats':
                # Blank means "no groups supplied"; keep it blank rather than
                # forcing the single-group placeholder into a list.
                if filled[key] in (None, ""):
                    restored['chats'] = []
                continue
            if filled[key] in (None, ""):
                filled[key] = placeholder
                restored[key] = ""
        rule = validate_reply_rules([{**filled, "id": template_id, "enabled": True}])[0]
        rule.pop("enabled", None)
        rule.pop("id", None)
        rule["name"] = name
        for key, blank in restored.items():
            rule[key] = blank
        # A template that supplied only the legacy single `chat` keeps a one-item
        # `chats`; one that left it blank ends up with an empty group list.
        if 'chats' not in rule:
            rule['chats'] = [rule['chat']] if rule.get('chat') else []
        # Stable field order for readable persisted JSON.
        result.append({"id": template_id, "name": name, "account_id": rule["account_id"],
                       "chat": rule["chat"], "chats": rule.get("chats", []), "user": rule["user"],
                       "replies": rule["replies"], "mention": rule["mention"]})
    return result
