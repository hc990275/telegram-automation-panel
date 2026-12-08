"""Manual topic submission: reply to a packet message with "@提交" to analyze it
and post the analysis to a chosen forum topic via the notification bot.

Pure logic (trigger detection, deep analysis, machine round-trip) is testable
offline. Telegram I/O (fetch replied message, resolve topic, send) is injected.
Reuses button_forward's compose_analysis/machine footer so trial auto-fill can
read these records with the same parser.
"""
import asyncio
import json
import logging
import time
from types import SimpleNamespace as NS

from grab_engine import AttemptCache, message_buttons, button_action, normalized_label
from grab_review import split_report
from button_forward import (MACHINE_MARKER, RECORD_TYPE, compose_analysis,
                            classify, trial_lines)
from task_policy import AttemptLimiter
from at_analyze import (ENTITY_LIMIT, TEXT_LIMIT, media_fields, message_text_of,
                        normalize_entities, normalize_bio_status)

logger = logging.getLogger(__name__)

SUBMIT_TOKENS = frozenset(('@提交', '提交'))


def is_submit_command(message):
    """Pure: a message (incoming OR the account's own outgoing) whose stripped
    text is EXACTLY '@提交' or '提交'. Both forms are accepted by explicit
    request; the operator still has to REPLY to a target message (enforced in
    handle()). Any extra character means it is not a command, so a normal chat
    message can never trigger it. Outgoing is allowed because the operator
    posts the command from the very account the bot drives; the command message
    is retracted after consumption."""
    if message is None:
        return False
    text = str(getattr(message, 'message', '') or '').strip()
    return text in SUBMIT_TOKENS


def normalize_chat_peer(entity, ref):
    """Pure: chat peer usable by the bot. Telethon Channel.id drops -100;
    normalize positive supergroup ids back to -100 form."""
    cid = getattr(entity, 'id', None)
    if isinstance(cid, int) and cid < 0:
        return cid
    raw = str(ref).strip()
    if raw.lstrip('-').isdigit():
        value = int(raw)
        if value > 0 and value < 10 ** 12:
            return int('-100' + str(value))
        return value
    if isinstance(cid, int) and cid > 0 and cid < 10 ** 12:
        return -100 * cid
    return cid if cid is not None else ref


async def retract_command(client, chat_id, message_id):
    """Delete the operator's own '@提交' command message (fail-safe)."""
    if client is None or chat_id is None or message_id is None:
        return False
    deleter = getattr(client, 'delete_messages', None)
    if deleter is None:
        return False
    try:
        await asyncio.wait_for(deleter(chat_id, [message_id], revoke=True), timeout=10)
        return True
    except Exception as exc:
        logger.warning('manual submit command retract failed: %s', type(exc).__name__)
        return False


def button_call_info(button):
    """Pure: how a button would be invoked, WITHOUT exposing opaque payloads."""
    raw = getattr(button, 'button', button)
    text = str(getattr(button, 'text', getattr(raw, 'text', '')) or '')
    typ = type(raw).__name__
    info = {'text': text, 'type': typ}
    action = button_action(button)
    info['action'] = action[0] if action else None
    data = getattr(raw, 'data', None)
    if isinstance(data, (bytes, bytearray)):
        info['callback_bytes'] = len(data)  # length only; never dump payload
    if getattr(raw, 'url', None):
        info['url_type'] = 'start' if 'start' in str(raw.url) else 'external'
    return info


def deep_analysis(message, account, tasks, rule, chat_id=None, manual=True):
    """Return (text, machine). Richer than auto forward: adds button call modes,
    callback/popup hints, per-task trial lines. Machine footer stays compatible
    with button_forward.parse_machine so trial auto-fill reads both kinds."""
    text, machine = compose_analysis(message, account, tasks, rule,
                                     packet=bool(classify(message, tasks, rule)[1]),
                                     chat_id=chat_id)
    lines = [text]
    # Rebuild an extended human section by inserting extra lines before the
    # machine marker (keeps the auto-forward header/body/buttons/trial intact).
    idx = text.find(MACHINE_MARKER)
    head = text[:idx] if idx >= 0 else text
    extra = []
    labels = [str(getattr(b, 'text', '') or '') for row in message_buttons(message) for b in row]
    infos = [button_call_info(b) for row in message_buttons(message) for b in row]
    allowed = {'callback': None, 'text': None, 'start': None, 'password': None}
    if tasks:
        try:
            from grab_workflow import layered_options
            opt = layered_options(tasks[0], rule)
            allowed = {k: bool(opt.get('allow_' + k, False)) for k in allowed}
        except Exception:
            pass
    extra.append('▍调用方式 / 回调 / 弹窗线索')
    for i, info in enumerate(infos, 1):
        act = info.get('action')
        seg = '%d. 「%s」类型=%s，调用=%s' % (i, info.get('text') or '（无文字）',
                                              info.get('type'), act or '不可点击/不调用')
        if 'callback_bytes' in info:
            seg += '；回调数据=%d 字节（不展开）' % info['callback_bytes']
        if info.get('url_type'):
            seg += '；链接=%s' % info['url_type']
        if act in allowed and allowed.get(act) is False:
            seg += '；该动作在任务配置中被禁止（allow_%s=false）' % act
        extra.append(seg)
    extra.append('说明：回调答复/私聊弹窗需实际点击后由后续消息归类，本分析不代替点击、不保存题目或答案。')
    # enrich machine with analysis metadata (compatible superset)
    body = message_text_of(message)
    machine.update({'source': 'manual_submit' if manual else 'auto',
                    'buttons_info': infos, 'allow_actions': allowed,
                    'known_non_packet': classify(message, tasks, rule)[0]})
    # Same ad-guard shape as '@分析': normalized entities (no offsets), a
    # 1500-char body with an explicit truncation flag, rich text merged into
    # the body, and rich_blocks for rich messages.
    machine.update(media_fields(message))
    machine['entities'] = normalize_entities(message)[:ENTITY_LIMIT]
    machine['text'] = body[:TEXT_LIMIT]
    if len(body) > TEXT_LIMIT:
        machine['text_truncated'] = True
    else:
        machine.pop('text_truncated', None)
    if 'bio_status' in machine:
        machine['bio_status'] = normalize_bio_status(machine['bio_status'])
    machine_json = json.dumps(machine, ensure_ascii=False)
    # "#提交" is a plain-text tag at the very top of the posted report so
    # operators can spot/search these submissions. It stays before the human
    # section and outside the machine footer, so parse_machine() still works.
    out = '#提交\n' + head + '\n' + '\n'.join(extra) + '\n' + MACHINE_MARKER + '\n' + machine_json
    return out, machine


class ManualSubmitHandler:
    """Listens (via injected dispatcher) for reply+@提交, analyzes the replied
    message and posts to the configured topic via the notification bot."""

    def __init__(self, config_getter, bot_getter, resolve_chat=None, resolve_topic=None,
                 submit_getter=None, clock=time.monotonic, dedup_ttl=600, max_per_hour=60):
        self.config_getter = config_getter
        self.bot_getter = bot_getter
        self.resolve_chat = resolve_chat
        self.resolve_topic = resolve_topic
        self.submit_getter = submit_getter  # async () -> (tasks, rules)
        self.seen = AttemptCache(clock=clock, ttl=dedup_ttl, maximum=2000)
        self.limiter = AttemptLimiter(maximum_keys=1, clock=clock)
        self.clock = clock
        self._cooldown = 0
        self._lock = asyncio.Lock()
        self.counts = {k: 0 for k in ('delivered', 'duplicate', 'limited', 'ignored', 'failed')}

    def _config(self):
        c = self.config_getter()
        return c if isinstance(c, dict) else {}

    async def handle(self, account, client, event):
        """Called from the account dispatcher. Returns True if the event was a
        manual-submit command (consumed), so the engine should skip it."""
        msg = getattr(event, 'message', None)
        if not is_submit_command(msg):
            return False
        c = self._config()
        if not c.get('enabled', True):
            return False
        chat_id = getattr(event, 'chat_id', None)
        reply_to = getattr(msg, 'reply_to_msg_id', None)
        if reply_to is None:
            reply_to = getattr(getattr(msg, 'reply_to', None), 'reply_to_msg_id', None)
        if chat_id is None or reply_to is None:
            return False
        key = (chat_id, reply_to)
        if not self.seen.take(key):
            self.counts['duplicate'] += 1
            return True
        limit = c.get('max_per_hour', 60)
        if isinstance(limit, bool) or not isinstance(limit, int):
            limit = 60
        if limit > 0 and not self.limiter.allow('manual', limit, 3600):
            self.counts['limited'] += 1
            return True
        if self._cooldown > self.clock():
            self.counts['limited'] += 1
            return True
        # 命令消息秒撤回：去重/限频通过后立即删除 @提交 命令本身（fail-safe，删不掉不影响分析）
        await retract_command(client, chat_id, getattr(msg, 'id', None))
        try:
            async with self._lock:
                status = await asyncio.wait_for(
                    self._deliver(account, client, event, msg, reply_to, chat_id, c), timeout=45)
                self.counts[status] = self.counts.get(status, 0) + 1
                if status not in ('delivered',):
                    self._cooldown = self.clock() + 30
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.counts['failed'] += 1
            self._cooldown = self.clock() + 30
            logger.warning('manual submit failed without retry: %s: %s',
                           type(exc).__name__, str(exc)[:200])
        return True

    async def _deliver(self, account, client, event, command_msg, reply_to, chat_id, c):
        # 1) fetch the replied-to message via the account client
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
        tasks, rules = [], {}
        if self.submit_getter:
            try:
                tasks, rules = await self.submit_getter()
            except Exception:
                tasks, rules = [], {}
        if not isinstance(tasks, list):
            tasks = []
        if not isinstance(rules, dict):
            rules = {}
        rule = rules.get(account, {})
        text, machine = deep_analysis(target, account, tasks, rule, chat_id=chat_id, manual=True)
        bot = self.bot_getter()
        if bot is None or self.resolve_chat is None or self.resolve_topic is None:
            raise RuntimeError('notification_bot_unavailable')
        manual_cfg = self.config_getter()
        ref = str(manual_cfg.get('chat_ref') or '').strip()
        if not ref:
            return 'ignored'
        entity = await asyncio.wait_for(self.resolve_chat(bot, ref), timeout=15)
        if entity is None:
            raise RuntimeError('chat_resolve_failed')
        resolved_chat = normalize_chat_peer(entity, ref)
        topic_name = str(manual_cfg.get('topic_name') or '手动提交')
        thread_id = await asyncio.wait_for(self.resolve_topic(bot, entity, topic_name), timeout=15)
        if not isinstance(thread_id, int):
            raise RuntimeError('topic_resolve_failed')
        for part in split_report(text):
            sent = await bot.send_message(resolved_chat, part, parse_mode=None, link_preview=False,
                                          reply_to=thread_id)
            if sent is None:
                raise RuntimeError('topic_send_unconfirmed')
        self._record(machine)
        return 'delivered'

    def _record(self, machine):
        records_file = self._config().get('records_file')
        if not records_file:
            return
        import os
        import tempfile
        try:
            records = []
            if os.path.exists(records_file):
                try:
                    with open(records_file, 'r', encoding='utf-8') as fh:
                        loaded = json.load(fh)
                    if isinstance(loaded, list):
                        records = loaded
                except Exception:
                    records = []
            records.append(machine)
            del records[:max(0, len(records) - self._config().get('max_records', 1000))]
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(records_file) or '.', prefix='.msub.')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                    json.dump(records, fh, ensure_ascii=False)
                os.replace(tmp, records_file)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except Exception as exc:
            logger.warning('manual submit record store failed: %s', type(exc).__name__)
