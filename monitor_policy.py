"""Admin-defined group/bot pairs for analysis only; no Telegram I/O."""
import re
from urllib.parse import urlsplit
from grab_engine import identifiers


def reference(value, bot=False):
    if not isinstance(value, str):
        raise ValueError('群组和机器人须填写 ID 或 @用户名')
    value = value.strip()
    if len(value) > 200:
        raise ValueError('来源标识过长')
    if re.search(r'\s', value):
        raise ValueError('每个标识须单独填写，不能包含空格或换行')
    if re.fullmatch(r'-?[1-9]\d{0,15}', value):
        if bot and value.startswith('-'):
            raise ValueError('机器人 ID 须为正整数')
        return value

    link = value
    if re.match(r'(?i)^(?:www\.)?t\.me/', link):
        link = 'https://' + link
    if re.match(r'(?i)^https?://', link):
        try:
            parsed = urlsplit(link)
            if (parsed.scheme.lower() not in {'http', 'https'}
                    or parsed.hostname is None
                    or parsed.hostname.lower() not in {'t.me', 'www.t.me'}
                    or parsed.username is not None or parsed.password is not None
                    or parsed.port is not None):
                raise ValueError
        except ValueError:
            raise ValueError('仅支持 Telegram t.me 链接、用户名或数字 ID') from None
        internal = re.fullmatch(r'/c/([1-9][0-9]{0,12})(?:/[1-9][0-9]*){0,2}/?', parsed.path)
        if internal:
            if bot:
                raise ValueError('机器人 ID 须为正整数，不能填写群组内部链接')
            return '-100' + internal[1]
        public = re.fullmatch(r'/([A-Za-z][A-Za-z0-9_]{3,31})(?:/[1-9][0-9]*){0,2}/?', parsed.path)
        value = public[1] if public else ''
    else:
        value = re.sub(r'^@', '', value)

    match = re.fullmatch(r'([A-Za-z][A-Za-z0-9_]{3,31})/?', value)
    if match:
        return '@' + match[1].lower()
    raise ValueError('每组只填一个群组；支持 t.me 链接、@用户名或数字 ID，机器人 ID 须为正数')


def validate_sources(value):
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError('监控来源须为列表，最多 100 个群组')
    out, seen = [], set()
    for row in value:
        if not isinstance(row, dict) or set(row) != {'chat', 'bots'}:
            raise ValueError('每组须包含 chat 和 bots')
        chat = reference(row['chat'])
        ids = identifiers(chat)
        if ids & seen:
            raise ValueError('同一群组请合并为一组，避免机器人对应关系不明确')
        seen.update(ids)
        bots = row['bots']
        if not isinstance(bots, list) or not 1 <= len(bots) <= 100:
            raise ValueError('每个群组须指定 1–100 个机器人，空白不代表全部')
        bots = list(dict.fromkeys(reference(bot, bot=True) for bot in bots))
        out.append({'chat': chat, 'bots': bots})
    return out


def task_sources(tasks):
    """Compatibility only: preserve each legacy task's own group/bot pairing."""
    rows = {}
    for task in tasks:
        if task.get('type') != 'grab':
            continue
        chats = [x.strip() for x in re.split(r'[,，\n]', str(task.get('target_chat') or '')) if x.strip()]
        bots = [x.strip() for x in re.split(r'[,，\n]', str(task.get('target_bot') or '')) if x.strip()]
        for chat in chats:
            try:
                chat = reference(chat)
                valid = [reference(bot, bot=True) for bot in bots]
            except ValueError:
                continue
            if valid:
                rows.setdefault(chat, []).extend(valid)
    return [{'chat': chat, 'bots': list(dict.fromkeys(bots))} for chat, bots in rows.items()]


def matching_sources(sources, chat_ids, bot_ids=None):
    # Invalid persisted data fails closed, rather than broadening the scope.
    try:
        sources = validate_sources(sources)
    except ValueError:
        return []
    return [row for row in sources if identifiers(row['chat']) & chat_ids
            and (bot_ids is None or any(identifiers(bot) & bot_ids for bot in row['bots']))]
