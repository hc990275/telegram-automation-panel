"""Super-admin '@分析' relay: reply to a message + @分析, forward a machine-readable
JSON snapshot to the ad-guard record group using the admin's own account.

This is a third, independent feature. It does NOT touch the existing '@提交'
(manual topic submission) or the automatic packet/non-packet analysis forwarder.

Pure logic (trigger detection, JSON/Markdown build, target validation) is testable
offline; Telegram I/O is injected so no session, credential or live message is read
during tests.
"""
import asyncio
import html
import json
import logging
import time

from task_policy import AttemptLimiter
from grab_engine import AttemptCache, message_buttons, button_action

logger = logging.getLogger(__name__)

ANALYZE_TOKENS = frozenset(('@分析', '分析'))

# bio_status is a closed three-value enum, emitted in ASCII for the ad-guard
# consumer: ok / empty / failed. "failed" must stay distinct from "empty": the
# former means we do not know, the latter means we know it is empty. No user
# identity (channel posts / anonymous admins) also reports failed so a consumer
# never mistakes "could not read" for "confirmed no bio".
BIO_STATUS_READ = 'ok'
BIO_STATUS_EMPTY = 'empty'
BIO_STATUS_FAILED = 'failed'
BIO_STATUSES = frozenset((BIO_STATUS_READ, BIO_STATUS_EMPTY, BIO_STATUS_FAILED))
# Legacy Chinese labels are accepted on input and folded into the ASCII enum so
# an older caller (or a stale config) cannot reintroduce a fourth value.
BIO_STATUS_LEGACY = {'已读取': BIO_STATUS_READ,
                     '空简介': BIO_STATUS_EMPTY,
                     '读取失败': BIO_STATUS_FAILED}

# Ad-guard entity types. Only identity-bearing entities survive; formatting
# entities (bold/italic/code/pre/underline/...) carry no ad signal and are
# dropped so the record stays small and stable.
ENTITY_TYPE_MAP = {
    'MessageEntityMention': 'mention',
    'MessageEntityUrl': 'url',
    'MessageEntityTextUrl': 'text_link',
    'MessageEntityEmail': 'email',
    'MessageEntityPhone': 'phone_number',
    'MessageEntityTextMention': 'text_mention',
    'MessageEntityMentionName': 'text_mention',
}
ENTITY_LIMIT = 50
TEXT_LIMIT = 1500


def normalize_bio_status(value):
    """Fold any input into the closed ASCII enum; unknown -> failed."""
    status = str(value or '')
    if status in BIO_STATUSES:
        return status
    return BIO_STATUS_LEGACY.get(status, BIO_STATUS_FAILED)



def is_analyze_command(message):
    """True when stripped text is EXACTLY '@分析' or '分析' (incoming or outgoing).

    Both the @-prefixed and bare-word forms are accepted by explicit request;
    the operator still has to REPLY to a target message (enforced in handle()).
    Any extra character means it is not a command. Deliberately distinct from
    '@提交'/'提交'.
    """
    if message is None:
        return False
    text = str(getattr(message, 'message', '') or '').strip()
    return text in ANALYZE_TOKENS


def normalize_target(value):
    """Normalize a configured target to a Telegram peer usable by the admin client.

    Accepts @username, t.me links, plain numeric IDs and -100... IDs. Returns None
    for anything else so a misconfiguration cannot send to an unintended chat.
    """
    if value is None or isinstance(value, bool):
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.startswith('https://') or s.startswith('http://'):
        s = s.split('://', 1)[1]
    if s.startswith('t.me/') or s.startswith('www.t.me/'):
        s = s.split('t.me/', 1)[1]
    s = s.lstrip('@').split('/', 1)[0].split('?', 1)[0].strip()
    if s.startswith('c/') and s[2:].isdigit():
        return '-100' + s[2:]
    if s.lstrip('-').isdigit():
        return str(int(s))
    if s and len(s) <= 64 and all(c.isalnum() or c == '_' for c in s) and s[0].isalpha():
        return '@' + s
    return None


def sender_id_of(message):
    """Return the numeric sender ID of a Telethon message (0 only if absent).

    Telethon resolves ``from_id`` into ``sender_id`` at construction time
    (custom/message.py); ``sender`` / ``from_user`` / ``sender_chat`` are
    resolved entities and may be None when the entity is not cached (channel
    posts, anonymous admins). Reading ``from_user.id`` therefore produced 0.
    ``sender_id`` is the documented integer accessor and always set when a
    sender exists. Fallbacks cover older Telethon and injected test doubles.
    """
    sid = getattr(message, 'sender_id', None)
    if sid is not None:
        return sid
    from_id = getattr(message, 'from_id', None)
    if from_id is not None:
        for attr in ('user_id', 'channel_id', 'chat_id'):
            value = getattr(from_id, attr, None)
            if value:
                return value
    for attr in ('from_user', 'sender_chat', 'sender'):
        entity = getattr(message, attr, None)
        if entity is not None:
            value = getattr(entity, 'id', None)
            if value:
                return value
    peer = getattr(message, 'peer_id', None)
    if peer is not None:
        for attr in ('user_id', 'channel_id', 'chat_id'):
            value = getattr(peer, attr, None)
            if value:
                return value
    return 0


def _buttons_info(message):
    infos = []
    for row in message_buttons(message):
        for button in row:
            raw = getattr(button, 'button', button)
            text = str(getattr(button, 'text', getattr(raw, 'text', '')) or '')
            action = button_action(button)
            info = {'text': text, 'type': type(raw).__name__,
                    'action': action[0] if action else None}
            data = getattr(raw, 'data', None)
            if isinstance(data, (bytes, bytearray)):
                info['callback_bytes'] = len(data)  # length only, never the payload
            if getattr(raw, 'url', None):
                info['url_type'] = 'start' if 'start' in str(raw.url) else 'external'
            infos.append(info)
    return infos


def sender_profile(message):
    """Return (full_name, username) from the resolved sender entity, if any.

    Channel posts / anonymous admins may have no User entity; both stay empty.
    Telethon's raw ``User`` TLObject has NO ``full_name`` property (only
    ``first_name``/``last_name``), so reading ``full_name`` always produced ''
    while ``username`` was populated. Compose the name explicitly and keep a
    ``full_name`` fallback for injected test doubles / future Telethon versions.
    """
    entity = getattr(message, 'from_user', None) or getattr(message, 'sender', None)
    if entity is None:
        return '', ''
    full_name = str(getattr(entity, 'full_name', '') or '')
    if not full_name:
        first = str(getattr(entity, 'first_name', '') or '').strip()
        last = str(getattr(entity, 'last_name', '') or '').strip()
        full_name = ' '.join(part for part in (first, last) if part)
    username = str(getattr(entity, 'username', '') or '')
    return full_name[:200], username[:64]


def _utf16_slice(text, offset, length):
    """Slice ``text`` using Telegram's UTF-16 code-unit offsets.

    Telegram counts entity offsets in UTF-16 code units, so an astral
    character (emoji, some CJK ext) occupies TWO units while Python indexes it
    as ONE char. Slicing the Python string directly misaligns every entity
    after an emoji. Round-trip through UTF-16-LE to get the same window
    Telegram means. Never raises: a malformed window yields ''.
    """
    if not isinstance(text, str) or not text:
        return ''
    try:
        offset = int(offset)
        length = int(length)
    except (TypeError, ValueError):
        return ''
    if offset < 0 or length <= 0:
        return ''
    raw = text.encode('utf-16-le')
    start, end = offset * 2, (offset + length) * 2
    if start >= len(raw):
        return ''
    chunk = raw[start:end]
    # A cut through a surrogate pair yields an undecodable tail; drop it.
    return chunk.decode('utf-16-le', 'ignore')


# Entity types whose visible text is the mention/link label itself.
_TEXT_BEARING_ENTITIES = frozenset((
    'MessageEntityMention', 'MessageEntityHashtag', 'MessageEntityCashtag',
    'MessageEntityBotCommand', 'MessageEntityUrl', 'MessageEntityEmail',
    'MessageEntityPhone', 'MessageEntityTextUrl', 'MessageEntityMentionName',
    'MessageEntityBankCard',
))
# Kept for callers that still import it; formatting-only entities are dropped
# in normalize_entities and never reach the record.
_DROPPED_ENTITY_TYPES = frozenset((
    'MessageEntityBold', 'MessageEntityItalic', 'MessageEntityCode',
    'MessageEntityPre', 'MessageEntityUnderline', 'MessageEntityStrike',
    'MessageEntitySpoiler', 'MessageEntityBlockquote', 'MessageEntityHashtag',
    'MessageEntityCashtag', 'MessageEntityBotCommand',
    'MessageEntityBankCard',
))


def _entity_user_id(entity):
    """Resolve a user id from either ``user_id`` or the nested ``user`` object."""
    uid = getattr(entity, 'user_id', None)
    if uid is None:
        user = getattr(entity, 'user', None)
        uid = getattr(user, 'id', None) if user is not None else None
    return uid if isinstance(uid, int) and uid else None


def normalize_entities(message, entities=None):
    """Reduce Telegram entities to the ad-guard shape: type + text (+url/user_id).

    ``offset``/``length`` are deliberately REMOVED: the consumer has the body in
    ``text`` and only needs to know which @mention/URL the ad used, not where it
    sat. Leaving UTF-16 offsets in the record invited consumers to slice the
    wrong string (and an emoji shifted every later offset).

    Order: slice the visible text by UTF-16 offsets, map the class to a short
    type, drop formatting-only entities, then dedupe on (type, text, url).
    """
    body = str(getattr(message, 'message', '') or '')
    out = []
    seen = set()
    for ent in (entities if entities is not None
                else (getattr(message, 'entities', None) or [])):
        kind = ENTITY_TYPE_MAP.get(type(ent).__name__)
        if kind is None:
            # Already-normalized dict from an upstream caller.
            if isinstance(ent, dict):
                kind = ENTITY_TYPE_MAP.get(str(ent.get('type') or ''), ent.get('type'))
                if kind not in ENTITY_TYPE_MAP.values():
                    continue
            else:
                continue
        if isinstance(ent, dict):
            text = str(ent.get('text') or '')[:500]
            url = ent.get('url')
            uid = ent.get('user_id')
        else:
            text = _utf16_slice(body, getattr(ent, 'offset', None),
                                getattr(ent, 'length', None))[:500]
            url = getattr(ent, 'url', None)
            uid = _entity_user_id(ent)
        item = {'type': kind}
        if text:
            item['text'] = text
        if kind == 'text_link':
            if not url:
                continue  # a text_link without its destination is useless
            item['url'] = str(url)[:500]
        elif kind in ('url', 'email', 'phone_number', 'mention'):
            if not text:
                continue
        if kind == 'text_mention':
            if not isinstance(uid, int) or not uid:
                continue
            item['user_id'] = uid
        key = (item['type'], item.get('text', ''), item.get('url', ''))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
        if len(out) >= ENTITY_LIMIT:
            break
    if not out:
        # Rich messages carry their links inside RichMessage.blocks and expose
        # NO legacy entities, so an empty list would hide every @mention/URL in
        # an ad. Emit those targets as entity-shaped items so downstream checks
        # still see what the message points at.
        out = _rich_link_entities(message)
    return out


def serialize_entities(message):
    """Backwards-compatible alias for :func:`normalize_entities`."""
    return normalize_entities(message)


def _rich_link_entities(message):
    """Entity-shaped entries for links found in a rich message's blocks."""
    _text, links = rich_message_text(message)
    if not links:
        return []
    out = []
    seen = set()
    for target in links[:ENTITY_LIMIT]:
        if target in seen:
            continue
        seen.add(target)
        if target.startswith('tg://user?id='):
            uid = target.split('=', 1)[1]
            if not uid.isdigit():
                continue
            item = {'type': 'text_mention', 'user_id': int(uid)}
        elif target.startswith('@'):
            item = {'type': 'mention', 'text': target[:500]}
        else:
            item = {'type': 'url', 'text': target[:500], 'url': target[:500]}
        key = (item['type'], item.get('text', ''), item.get('url', ''))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
        if len(out) >= ENTITY_LIMIT:
            break
    return out



def build_machine(message, account, chat_id, message_id, user_id, full_text,
                  known_non_packet=False, packet=False, trials=None, now=None,
                  full_name='', username='', bio='', bio_status=BIO_STATUS_FAILED,
                  entities=None):
    """Build the machine-readable record with the ad-guard compatible fields.

    ``full_text`` should already be the resolved body (see ``message_text_of``),
    so rich messages arrive with their block text instead of ''. Only additive
    changes here: existing keys keep their meaning, new keys appear only when
    they carry information (``text_truncated``, ``rich_blocks``).
    """
    body = str(full_text or '')
    fields = media_fields(message)
    if fields['media_type'] == 'unsupported':
        logger.info('@分析 machine record unsupported media message_id=%s',
                    message_id)
    record = {
        'record': 'manual_submit',
        'account': str(account or 'configured_account'),
        'chat_id': chat_id,
        'message_id': message_id,
        'user_id': user_id,
        'full_name': str(full_name or '')[:200],
        'username': str(username or '')[:64],
        'bio': str(bio or '')[:1500],
        'bio_status': normalize_bio_status(bio_status),
        'entities': (list(entities) if entities is not None
                     else normalize_entities(message))[:ENTITY_LIMIT],
        'text': body[:TEXT_LIMIT],
        'buttons': [str(getattr(b, 'text', '') or '')
                    for row in message_buttons(message) for b in row][:20],
        'media_type': fields['media_type'],
        'packet': bool(packet),
        'trials': list(trials or []),
        'ts': int(now if now is not None else time.time()),
        'source': 'manual_submit',
        'buttons_info': _buttons_info(message)[:20],
        'allow_actions': {'callback': None, 'text': None, 'start': None, 'password': None},
        'known_non_packet': bool(known_non_packet),
    }
    if len(body) > TEXT_LIMIT:
        record['text_truncated'] = True
    if 'rich_blocks' in fields:
        record['rich_blocks'] = fields['rich_blocks']
    return record


def _rich_text_plain(value, depth=0):
    """Flatten a Telegram rich-text node (TLObject OR dict) into visible text.

    Telegram's rich messages carry their body in ``RichMessage.blocks``
    (``PageBlock*``) instead of ``message``/``entities``, so ``msg.message`` is
    '' and naive readers report an empty body.

    This deliberately does NOT switch on class names. An earlier version
    matched a hard-coded list of ``PageBlock*``/``Text*`` names and silently
    dropped text whenever a real message used a block it had not enumerated
    (``PageBlockCover``, ``PageBlockUnsupported``, nested/anchor blocks) or when
    ``rich_message`` arrived as a serialized ``dict`` instead of a TLObject.
    That produced exactly the reported symptom: ``media_type="rich"`` with
    ``text=""``. Instead we walk the structure generically:

    * ``str`` -> itself
    * dict/TLObject -> visit its fields, collecting visible text
    * list/tuple -> visit each element

    Text-bearing field names are read directly; link-bearing fields are
    collected as targets so a downstream ad check still sees the destination
    even when the visible label differs.

    Returns (text, links).
    """
    if depth > 24 or value is None:
        return '', []

    if isinstance(value, str):
        return value, []
    if isinstance(value, bool):
        return '', []
    if isinstance(value, (int, float)):
        return '', []

    if isinstance(value, (list, tuple)):
        parts, links = [], []
        for item in value[:1000]:
            part, sub = _rich_text_plain(item, depth + 1)
            if part:
                parts.append(part)
            links.extend(sub)
        # Newline-join block sequences so distinct paragraphs do not run
        # together; TextConcat handles its own inline concatenation.
        return '\n'.join(parts), links

    # Normalize a TLObject to a field mapping without depending on its name.
    if isinstance(value, dict):
        fields = value
        kind = str(value.get('_') or '')
    else:
        fields = getattr(value, '__dict__', None)
        if fields is None:
            # Slotted TLObject: use the generated ``to_dict`` when available.
            to_dict = getattr(value, 'to_dict', None)
            if callable(to_dict):
                try:
                    value = to_dict()
                    return _rich_text_plain(value, depth + 1)
                except Exception:
                    return '', []
            fields = {}
        kind = type(value).__name__

    # Links are collected from any field that names a destination.
    links = []
    for key in ('url', 'email', 'phone'):
        raw = fields.get(key)
        if isinstance(raw, str) and raw:
            links.append(raw)
    uid = fields.get('user_id')
    if uid:
        links.append(f'tg://user?id={uid}')

    # TextConcat is an INLINE run of styled fragments: join with no separator,
    # otherwise "发消息给 " + "@ooqxdzxg" would gain a newline in the middle.
    if kind == 'TextConcat' or ('texts' in fields and isinstance(fields.get('texts'), (list, tuple))):
        parts = []
        for sub in (fields.get('texts') or [])[:1000]:
            part, sub_links = _rich_text_plain(sub, depth + 1)
            if part:
                parts.append(part)
            links.extend(sub_links)
        return ''.join(parts), links

    # Image/emoji placeholders so a photo-only block is not mistaken for empty.
    if kind == 'TextImage' or 'document_id' in fields and not fields.get('text'):
        if kind == 'TextCustomEmoji':
            alt = fields.get('alt')
            return (str(alt) if alt else ''), links
        if kind == 'TextImage':
            return '[图片]', links

    # Direct text carriers, checked in a stable order.
    for key in ('text', 'source', 'alt', 'title'):
        raw = fields.get(key)
        if isinstance(raw, str):
            if key == 'text':
                # A string ``text`` is the leaf content; still gather siblings.
                return raw, links
            if raw:
                return raw, links

    # Otherwise recurse into every remaining field, in declaration order, so
    # nested blocks/texts are never lost regardless of the class name.
    parts = []
    for key, raw in fields.items():
        if key in ('_', 'url', 'email', 'phone', 'user_id'):
            continue
        part, sub = _rich_text_plain(raw, depth + 1)
        if part:
            parts.append(part)
        links.extend(sub)
    return '\n'.join(parts), links


def _rich_block_text(block, depth=0):
    """Flatten one rich-message block into text (kept for API compatibility)."""
    return _rich_text_plain(block, depth)


def _rich_block_list_text(blocks, depth=0):
    """Flatten a list of rich-message blocks into text."""
    return _rich_text_plain(blocks, depth)


def rich_message_text(message):
    """Return (text, links) for a rich message, or ('', []) if not rich.

    Accepts ``rich_message`` as a Telethon TLObject, a plain dict (Bot API /
    serialized shape), or an object exposing ``blocks``. Reads the whole rich
    tree rather than only ``blocks`` so wrapper blocks (cover/collage/details)
    still yield their text.
    """
    rich = getattr(message, 'rich_message', None)
    if rich is None:
        return '', []
    if isinstance(rich, dict):
        # Some paths hand us the serialized form; strip envelope keys that are
        # not body content (media lists/rtl/part) so they do not pollute text.
        body = {k: v for k, v in rich.items()
                if k not in ('photos', 'documents', 'rtl', 'part')}
        text, links = _rich_text_plain(body)
        return text.strip(), links
    if not getattr(rich, 'blocks', None) and not hasattr(rich, 'to_dict'):
        return '', []
    text, links = _rich_text_plain(rich)
    return text.strip(), links


def todo_list_text(message):
    """Flatten a Telegram To-Do list (``MessageMediaToDo``) into plain text.

    Telegram's checklist media keeps its content in ``media.todo`` (a
    ``TodoList`` with a title and ``TodoItem`` rows), so ``message.message`` is
    '' and the ad body looked empty. Render the title plus each item title so
    the record carries what the checklist actually says.
    """
    media = getattr(message, 'media', None)
    if media is None:
        return ''
    todo = media.get('todo') if isinstance(media, dict) else getattr(media, 'todo', None)
    if todo is None:
        return ''
    if isinstance(todo, dict):
        title = todo.get('title')
        items = todo.get('list') or []
    else:
        title = getattr(todo, 'title', None)
        items = getattr(todo, 'list', None) or []
    parts = []
    if title:
        parts.append(str(title))
    for item in items[:200]:
        label = (item.get('title') if isinstance(item, dict)
                 else getattr(item, 'title', None))
        if label:
            parts.append('• ' + str(label))
    return '\n'.join(parts)


def message_text_of(message):
    """Full visible body: legacy text/caption, rich content, or checklist rows.

    Rich messages supersede the legacy fields, so prefer the flattened rich
    tree and fall back to ``message``/``caption``. Checklist (To-Do) media keeps
    its rows in ``media.todo`` and also leaves ``message`` empty. Newlines are
    preserved so the downstream prompt still sees line-structured ad copy.
    """
    rich_text, _ = rich_message_text(message)
    if rich_text:
        return rich_text
    legacy = str(getattr(message, 'message', '') or getattr(message, 'caption', '') or '')
    if legacy:
        return legacy
    todo = todo_list_text(message)
    if todo:
        return todo
    # A rich message that yields no text is worth one diagnostic line: it
    # means the block shape is one this reader still does not understand.
    rich = getattr(message, 'rich_message', None)
    if rich is not None:
        try:
            shape = (type(rich).__name__ if not isinstance(rich, dict)
                     else 'dict')
            keys = (sorted(rich.keys())[:12] if isinstance(rich, dict)
                    else sorted(getattr(rich, '__dict__', {}) or {})[:12])
            logger.info('@分析 rich message yielded no text shape=%s keys=%s',
                        shape, keys)
        except Exception:
            pass
    return legacy


def rich_block_count(message):
    """Number of ``rich_message.blocks`` entries, or 0 when not a rich message."""
    rich = getattr(message, 'rich_message', None)
    if rich is None:
        return 0
    blocks = rich.get('blocks') if isinstance(rich, dict) else getattr(rich, 'blocks', None)
    try:
        return len(blocks or [])
    except TypeError:
        return 0


def _media_type(message):
    """Classify the message body for the ad-guard record.

    Rich content wins over the legacy media class; '' body with no media and no
    rich blocks is reported as ``unsupported`` (never ``none``) so a consumer can
    tell "we could not classify this" apart from "this is plain text".
    """
    if rich_block_count(message) > 0:
        return 'rich'
    media = getattr(message, 'media', None)
    if media is None:
        return 'text' if (getattr(message, 'message', None) or getattr(message, 'caption', None)) else 'unsupported'
    return type(media).__name__


def media_fields(message):
    """Media part of the machine record: ``media_type`` plus ``rich_blocks``."""
    kind = _media_type(message)
    out = {'media_type': kind}
    if kind == 'rich':
        out['rich_blocks'] = rich_block_count(message)
    return out



def build_markdown(machine):
    """Render the machine record as a JSON code block for Telegram.

    Uses Telegram's HTML parse mode with <pre><code class="language-json">,
    which is what the ad-guard's own builder emits. Markdown fences are NOT
    usable here: Telethon's client-side Markdown parser consumes the ``` fence
    and leaks the bare language tag ("json") into the message body, so the
    receiver would get "json\n{...}" instead of pure JSON. The "#分析" tag is
    plain text before the block (outside the JSON entity), so the receiver's
    parse_json_loose() still extracts the {...} payload. HTML parse mode yields
    the tag line plus the JSON text and a MessageEntityPre(language="json").
    """
    payload = json.dumps(machine, ensure_ascii=False, separators=(',', ':'))
    return ('#分析\n<pre><code class="language-json">'
            + html.escape(payload, quote=True) + '</code></pre>')


class AtAnalyzeHandler:
    """Reply + @分析 -> send the machine JSON (markdown) to a configured group."""

    def __init__(self, config_getter, client_getter, account_id=None,
                 clock=time.monotonic, dedup_ttl=600, max_per_hour=60):
        self.config_getter = config_getter
        self.client_getter = client_getter
        self.account_id = account_id
        self.clock = clock
        self.seen = AttemptCache(clock=clock, ttl=dedup_ttl, maximum=2000)
        self.limiter = AttemptLimiter(maximum_keys=1, clock=clock)
        self._cooldown = 0
        self._lock = asyncio.Lock()
        self.counts = {k: 0 for k in ('delivered', 'duplicate', 'limited', 'ignored', 'failed')}

    def _config(self):
        c = self.config_getter()
        return c if isinstance(c, dict) else {}

    async def handle(self, account, client, event):
        """Return True if the event was an @分析 command (consumed)."""
        msg = getattr(event, 'message', None)
        if not is_analyze_command(msg):
            return False
        cfg = self._config()
        if cfg.get('enabled', True) is False:
            return False
        # Only the admin account may trigger the relay.
        admin_id = cfg.get('admin_tg_id')
        sender_id = getattr(event, 'sender_id', None)
        if sender_id is None:
            sender = getattr(msg, 'from_user', None) or getattr(getattr(msg, 'from_id', None), 'user_id', None)
            sender_id = getattr(sender, 'id', sender)
        if admin_id is not None and str(sender_id) != str(admin_id):
            return False
        chat_id = getattr(event, 'chat_id', None)
        reply_to = getattr(msg, 'reply_to_msg_id', None)
        if chat_id is None or reply_to is None:
            await self._retract(client, chat_id, getattr(msg, 'id', None))
            return True
        key = (chat_id, reply_to)
        if not self.seen.take(key):
            self.counts['duplicate'] += 1
            await self._retract(client, chat_id, getattr(msg, 'id', None))
            return True
        limit = cfg.get('max_per_hour', 60)
        if isinstance(limit, bool) or not isinstance(limit, int):
            limit = 60
        if limit > 0 and not self.limiter.allow('at_analyze', limit, 3600):
            self.counts['limited'] += 1
            await self._retract(client, chat_id, getattr(msg, 'id', None))
            return True
        if self._cooldown > self.clock():
            self.counts['limited'] += 1
            await self._retract(client, chat_id, getattr(msg, 'id', None))
            return True
        # Retract the command immediately (fail-safe).
        await self._retract(client, chat_id, getattr(msg, 'id', None))
        try:
            async with self._lock:
                status = await asyncio.wait_for(
                    self._deliver(account, client, event, chat_id, reply_to, cfg), timeout=45)
                self.counts[status] = self.counts.get(status, 0) + 1
                if status != 'delivered':
                    self._cooldown = self.clock() + 30
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.counts['failed'] += 1
            self._cooldown = self.clock() + 30
            logger.warning('@分析 relay failed without retry: %s: %s',
                           type(exc).__name__, str(exc)[:200])
        return True

    async def _retract(self, client, chat_id, message_id):
        if client is None or chat_id is None or message_id is None:
            return False
        deleter = getattr(client, 'delete_messages', None)
        if deleter is None:
            return False
        try:
            await asyncio.wait_for(deleter(chat_id, [message_id], revoke=True), timeout=10)
            return True
        except Exception as exc:
            logger.warning('@分析 command retract failed: %s', type(exc).__name__)
            return False

    @staticmethod
    async def _read_bio(client, user_id):
        """Read a user's profile bio via Telegram; never fabricate on failure.

        Uses the triggering (authorized) account's client so the request stays
        within the account that received the message. Returns (bio, status)
        from the closed three-value ASCII enum defined at module scope:
        ok / empty / failed. There is no fourth state: a missing user
        identity (channel post, anonymous admin) or a failed API call both
        report failed, because in both cases the bio is UNKNOWN — reporting
        empty there would tell the consumer "confirmed no bio", which is a lie.
        """
        if not isinstance(user_id, int) or not user_id:
            return '', BIO_STATUS_FAILED
        try:
            from telethon.tl.functions.users import GetFullUserRequest
            result = await asyncio.wait_for(client(GetFullUserRequest(user_id)), timeout=6)
            full = getattr(result, 'full_user', None)
            bio = str(getattr(full, 'about', None) or '')
            return bio[:1500], (BIO_STATUS_READ if bio else BIO_STATUS_EMPTY)
        except Exception as exc:
            logger.info('@分析 bio read failed user=%s error=%s', user_id, type(exc).__name__)
            return '', BIO_STATUS_FAILED

    async def _deliver(self, account, client, event, chat_id, reply_to, cfg):
        target = None
        getter = getattr(event, 'get_reply_message', None)
        if getter:
            try:
                target = await asyncio.wait_for(getter(), timeout=12)
            except Exception:
                target = None
        if target is None and getattr(client, 'get_messages', None):
            try:
                target = await asyncio.wait_for(client.get_messages(chat_id, ids=reply_to), timeout=12)
            except Exception:
                target = None
        if target is None:
            return 'ignored'

        user_id = sender_id_of(target)
        full_name, username = sender_profile(target)
        # Rich messages keep their body in rich_message.blocks, so read the
        # resolved body rather than the legacy field (which stays '').
        full_text = message_text_of(target)
        bio, bio_status = await self._read_bio(client, user_id)
        entities = serialize_entities(target)
        machine = build_machine(target, cfg.get('account') or account, chat_id,
                                getattr(target, 'id', reply_to), user_id, full_text,
                                full_name=full_name, username=username,
                                bio=bio, bio_status=bio_status, entities=entities)
        markdown = build_markdown(machine)

        target_peer = normalize_target(cfg.get('target') or '')
        if target_peer is None:
            raise RuntimeError('at_analyze.target_invalid')
        sender_client = self.client_getter() or client
        send = getattr(sender_client, 'send_message', None)
        if send is None:
            raise RuntimeError('admin_client_unavailable')
        sent = await asyncio.wait_for(
            send(target_peer, markdown, parse_mode='html', link_preview=False), timeout=20)
        if sent is None:
            raise RuntimeError('relay_send_unconfirmed')
        return 'delivered'
