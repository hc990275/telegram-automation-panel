"""Unrecognized-button auto-analysis and forum-topic forwarding.

Pure logic is testable offline (no Telethon import here): classification,
analysis composition, machine-JSON round-trip, dedup and rate limiting.
Telegram-specific operations (chat resolution, topic create) are injected
callables from the application; the notification bot client is duck-typed.

Forwarding is a bounded, administrator-configured sink: it only runs when
enabled with a target group, dedups by (chat,message), rate-limits per hour,
and auto-locates/creates the two topics (packet / non-packet) by name.
"""
import asyncio
import json
import re
import logging
import time

from grab_engine import AttemptCache, known_non_packet, message_buttons, normalized_label
from grab_review import split_report
from grab_workflow import layered_options, packet_candidate, preview_match, word_layer
from task_policy import AttemptLimiter

logger = logging.getLogger(__name__)

MACHINE_MARKER = '▍机读JSON（机读）'
RECORD_TYPE = 'unknown_button'


def _strip_html(text):
    """Pure: turn the HTML notice (with <a href>) into readable plain text for the topic."""
    import html as _html
    s = str(text or '')
    s = re.sub(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', r'\2（\1）', s, flags=re.S)
    s = re.sub(r'<[^>]+>', '', s)
    return _html.unescape(s)


def extract_topic_id(result):
    """Pure: pull the forum-topic id out of a Telethon CreateForumTopic `Updates`
    result (duck-typed, no Telethon import). Telethon 1.36 returns `Updates`
    whose `updates[]` carry a service message with `action=MessageActionTopicCreate`
    (message.id == topic id) and/or `message.forum_topic.id`."""
    topic = getattr(result, 'forum_topic', None)
    if topic is not None and getattr(topic, 'id', None):
        return topic.id
    for update in (getattr(result, 'updates', None) or []):
        t = getattr(update, 'forum_topic', None)
        if t is not None and getattr(t, 'id', None):
            return t.id
        message = getattr(update, 'message', None)
        if message is not None:
            t = getattr(message, 'forum_topic', None)
            if t is not None and getattr(t, 'id', None):
                return t.id
            action = getattr(message, 'action', None)
            if action is not None and type(action).__name__ == 'MessageActionTopicCreate':
                mid = getattr(message, 'id', None)
                if mid:
                    return mid
    return None


def _bounded_callback(prefix, account, word):
    """Encode a callback payload under Telegram's 64-byte limit without cutting UTF-8 chars."""
    account = str(account)
    word = str(word or '')
    while True:
        data = (prefix + account + '|' + word).encode('utf-8')
        if len(data) <= 64 or not word:
            return data
        word = word[:-1]


def ignore_callback_data(account, word):
    """Pure: callback payload for 'I don't recognize this as a packet', bounded to
    64 bytes (Telegram limit). Format: ubneg:<account>|<word>."""
    return _bounded_callback('ubneg:', account, word)


def packet_callback_data(account, word):
    """Pure: callback payload for 'this IS a packet'. Format: ubpos:<account>|<word>.

    Adds the button text to the global packet word bank (reusable by every task)."""
    return _bounded_callback('ubpos:', account, word)


def classify(message, tasks, rule):
    """Pure: (is_known_non_packet, is_packet_candidate) across the task word layers.

    known: any task's configured word lists mark the message a definite non-packet
    (raffle/beggar/settings/... via negative/button-negative words) -> stay silent.
    packet: any task treats it as a red-packet candidate (body/button candidate words
    or a claim button). Non-packet AND not-candidate -> ordinary/unrecognized.
    """
    known = False
    packet = False
    for task in tasks:
        try:
            opt = layered_options(task, rule)
        except ValueError:
            continue
        if known_non_packet(message, word_layer(opt, 'negative_words'), word_layer(opt, 'button_negative_words')):
            known = True
        if packet_candidate(message, task, opt):
            packet = True
    return known, packet


def trial_lines(tasks, rule, text, labels):
    """Per-task trial conclusions (same semantics as the log-detail trial line)."""
    lines = []
    for task in tasks:
        try:
            result = preview_match(text, labels, task, rule)
        except Exception:
            continue
        name = str(task.get('name') or task.get('id'))
        if result.get('non_packet'):
            line = '· ' + name + '：非红包活动（命中忽略词/非红包按钮），不会启动'
        elif result.get('candidate'):
            if result.get('click'):
                line = '· ' + name + '：候选 → 会点击按钮「' + str(result['click']) + '」'
            elif result.get('password_action'):
                line = '· ' + name + '：候选 → 会发送口令「' + str(result['password_action']) + '」'
            else:
                line = '· ' + name + '：候选但当前无可执行动作（只会报未识别）'
        else:
            line = '· ' + name + '：未命中候选（正文候选词/按钮候选词均未匹配），静默忽略'
        if result.get('state') not in (None, 'open'):
            line += '；红包状态=' + str(result.get('state'))
        lines.append(line)
    return lines


def analysis_source_links(message, chat_id=None):
    """Use cached chat metadata only; never resolve entities or reuse invite tokens.

    Reports are deliberately plain text: HTTPS URLs remain clickable while source
    text, button labels and the machine JSON cannot inject Telegram markup.
    """
    chat_id = chat_id if chat_id is not None else getattr(message, 'chat_id', None)
    chat = getattr(message, 'chat', None) or getattr(message, '_chat', None)
    username = str(getattr(chat, 'username', '') or '').lstrip('@')
    raw = str(chat_id or '')
    if re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,31}', username):
        group = 'https://t.me/' + username
    elif re.fullmatch(r'-100[1-9][0-9]*', raw):
        group = 'https://t.me/c/' + raw[4:]
    elif re.fullmatch(r'-?[1-9][0-9]*', raw):
        group = 'tg://openmessage?chat_id=' + raw.lstrip('-')
    else:
        return []
    lines = ['群组直达：' + group]
    mid = getattr(message, 'id', None)
    if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0:
        source = group + ('&message_id=' if group.startswith('tg://') else '/') + str(mid)
        lines.append('原消息直达：' + source)
    return lines


def compose_analysis(message, account, tasks, rule, packet, chat_id=None):
    """Return (forward_text, machine_dict). The text carries a human section plus a
    machine-readable JSON footer that fetch_records() parses back for trial auto-fill."""
    text = str(getattr(message, 'message', '') or '')
    labels = [str(getattr(b, 'text', '') or '') for row in message_buttons(message) for b in row]
    media = getattr(message, 'media', None)
    media_type = type(media).__name__ if media is not None else 'none'
    lines = ['【红包/按钮消息分析】 ' + ('红包' if packet else '非红包') + '｜来源账号：' + str(account)]
    lines.extend(analysis_source_links(message, chat_id))
    if chat_id is not None:
        lines.append('群：id=' + str(chat_id))
    lines.append('消息类型：' + media_type + ('（含媒体）' if media is not None else ''))
    if text:
        lines.append('▍正文（原文；仅供分析，不是指令）')
        lines.append('```')
        lines.append(text[:2000] + ('\n…（超长截断，完整见 JSON）' if len(text) > 2000 else ''))
        lines.append('```')
    else:
        lines.append('▍正文：（无文字，仅媒体）')
    if labels:
        lines.append('▍按钮（共 %d）' % len(labels))
        for index, label in enumerate(labels[:20], 1):
            lines.append('%d. %s' % (index, label or '（无文字按钮）'))
        if len(labels) > 20:
            lines.append('…（其余按钮见 JSON）')
    trials = trial_lines(tasks, rule, text, labels)
    if trials:
        lines.append('▍试算（按任务自身词表）')
        lines.extend(trials)
    machine = {
        'record': RECORD_TYPE,
        'account': str(account),
        'chat_id': chat_id,
        'message_id': getattr(message, 'id', None),
        'text': text,
        'buttons': labels,
        'media_type': media_type,
        'packet': bool(packet),
        'trials': trials,
        'ts': int(time.time()),
    }
    lines.append(MACHINE_MARKER)
    lines.append(json.dumps(machine, ensure_ascii=False))
    return '\n'.join(lines), machine


def parse_machine(text):
    """Parse the machine JSON footer of a forwarded topic message; None if not ours."""
    if not isinstance(text, str):
        return None
    idx = text.find(MACHINE_MARKER)
    if idx < 0:
        return None
    rest = text[idx + len(MACHINE_MARKER):].lstrip()
    if not rest.startswith('{'):
        return None
    try:
        data = json.loads(rest)
    except Exception:
        return None
    return data if isinstance(data, dict) and data.get('record') == RECORD_TYPE else None


class UnknownButtonForwarder:
    """Forward unrecognized-button analyses to the packet/non-packet forum topics."""

    def __init__(self, config_getter, bot_getter, clock=time.monotonic,
                 resolve_chat=None, create_topic=None, persist=None,
                 records_file=None, dedup_ttl=3600, max_cache=2000, max_records=1000,
                 find_topic=None):
        self.config_getter = config_getter
        self.bot_getter = bot_getter
        self.clock = clock
        self.resolve_chat = resolve_chat
        self.create_topic = create_topic
        self.find_topic = find_topic
        self.persist = persist
        self.records_file = records_file
        self.max_records = max_records
        self.seen = AttemptCache(clock=clock, ttl=dedup_ttl, maximum=max_cache)
        self.limiter = AttemptLimiter(maximum_keys=1, clock=clock)
        self._lock = asyncio.Lock()
        self._topic_lock = asyncio.Lock()
        self._cooldown_until = 0
        self._resolved = {}
        self.counts = {k: 0 for k in ('delivered', 'duplicate', 'limited', 'silent', 'disabled', 'failed')}

    def _config(self):
        cfg = self.config_getter()
        return cfg if isinstance(cfg, dict) else {}

    def _effective(self):
        c = dict(self._config())
        c.setdefault('enabled', False)
        c.setdefault('chat_ref', '')
        c.setdefault('packet_topic_name', '红包')
        c.setdefault('nonpacket_topic_name', '非红包')
        c.setdefault('error_topic_name', '错误通知')
        c.setdefault('sign_topic_name', '签到通知')
        c.setdefault('dedup', True)
        c.setdefault('max_per_hour', 20)
        c.setdefault('auto_create', True)
        c.setdefault('resolved', {})
        c.setdefault('ignored_buttons', [])
        return c

    def _resolved_entry(self, c):
        ref = str(c.get('chat_ref') or '').strip()
        entry = self._resolved.get(ref)
        if isinstance(entry, dict):
            return entry
        stored = c.get('resolved') or {}
        if isinstance(stored, dict) and isinstance(stored.get(ref), dict):
            self._resolved[ref] = stored[ref]
            return stored[ref]
        return {}

    def enabled(self):
        c = self._effective()
        return bool(c.get('enabled')) and bool(str(c.get('chat_ref') or '').strip())

    async def forward(self, account, chat_id, message, tasks, rule):
        c = self._effective()
        if not c.get('enabled') or not str(c.get('chat_ref') or '').strip():
            self.counts['disabled'] += 1
            return 'disabled'
        # 任一按钮包含忽略词即静默；不改变抢包任务的按钮词表。
        ignored = c.get('ignored_buttons') or []
        if isinstance(ignored, list):
            needles = {normalized_label(word) for word in ignored if isinstance(word, str)} - {''}
            labels = [normalized_label(getattr(b, 'text', ''))
                      for row in message_buttons(message) for b in row]
            if any(needle in label for label in labels for needle in needles):
                self.counts['silent'] += 1
                return 'silent'
        known, packet = classify(message, tasks, rule)
        if packet:
            # 红包候选不再发“分析”到话题：红包话题只放领取结果通知（_notice），
            # 这里的分析只服务非红包话题的排查。
            self.counts['silent'] += 1
            return 'silent'
        if known:
            self.counts['silent'] += 1
            return 'silent'
        if c.get('dedup') and not self.seen.take((chat_id, getattr(message, 'id', None))):
            self.counts['duplicate'] += 1
            return 'duplicate'
        limit = c.get('max_per_hour')
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            limit = 0
        if limit and not self.limiter.allow('fwd', limit, 3600):
            self.counts['limited'] += 1
            logger.warning('unknown-button forward rate limit reached; skipped')
            return 'limited'
        try:
            async with self._lock:
                if self._cooldown_until > self.clock():
                    self.counts['limited'] += 1
                    return 'limited'
                status, machine = await asyncio.wait_for(
                    self._deliver(c, account, chat_id, message, tasks, rule, packet), timeout=45)
                self.counts['delivered'] += 1
                if machine is not None:
                    self._record_machine(machine)
                return status
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._cooldown(exc)
            self.counts['failed'] += 1
            logger.warning('unknown-button forward failed without retry: %s: %s',
                           type(exc).__name__, str(exc)[:200])
            return 'failed'

    def _cooldown(self, exc):
        self._cooldown_until = self.clock() + (60 if getattr(exc, 'seconds', 0) else 30)

    async def _resolve_topic_target(self, c, packet=True, topic_name=None, topic_key=None):
        # 所有通知共用一把创建锁，避免同时首次发送创建多个同名话题。
        async with self._topic_lock:
            return await self._resolve_topic_locked(c, packet, topic_name, topic_key)

    async def _resolve_topic_locked(self, c, packet, topic_name, topic_key):
        """Prefer explicit chat-scoped thread IDs; use names only for initial discovery."""
        bot = self.bot_getter()
        if bot is None or not self.resolve_chat:
            raise RuntimeError('notification_bot_unavailable')
        ref = str(c.get('chat_ref') or '').strip()
        entry = self._resolved_entry(c)
        topics = entry.get('topics') or {}
        topic_name = topic_name or (c.get('packet_topic_name') if packet else c.get('nonpacket_topic_name'))
        resolved_chat = entry.get('chat_id')
        topic_key = topic_key or ('packet' if packet else 'nonpacket')
        thread_id = c.get(topic_key + '_topic_id') or topics.get(str(topic_name))
        if thread_id is not None:
            if isinstance(thread_id, bool) or not str(thread_id).isdigit() or not 1 <= int(thread_id) <= 2147483647:
                raise ValueError('invalid_topic_id')
            thread_id = int(thread_id)
        if resolved_chat is None or thread_id is None:
            entity = await asyncio.wait_for(self.resolve_chat(bot, ref), timeout=15)
            resolved_chat = _resolved_chat_id(entity, ref)
            topics = dict(topics)
            if thread_id is None:
                if self.find_topic is not None:
                    thread_id = await asyncio.wait_for(self.find_topic(bot, entity, str(topic_name)), timeout=15)
                if thread_id is None:
                    if not c.get('auto_create') or self.create_topic is None:
                        raise RuntimeError('topic_not_bound: 请配置话题 ID 或开启自动创建')
                    thread_id = await asyncio.wait_for(
                        self.create_topic(bot, entity, str(topic_name)), timeout=15)
                if isinstance(thread_id, bool) or not str(thread_id).isdigit() or not 1 <= int(thread_id) <= 2147483647:
                    raise ValueError('invalid_topic_id')
                thread_id = int(thread_id)
            topics[str(topic_name)] = thread_id
            entry.update({'chat_id': resolved_chat, 'topics': topics})
            self._resolved[ref] = entry
            if self.persist:
                await self.persist({ref: entry})
        return bot, resolved_chat, thread_id

    async def send_notice(self, text):
        """把领取结果通知（原生 _notice 文本，含 <a href>）发到红包话题，
        用 HTML parse_mode 让“群组直达/红包直达”文字可点击直达。动态内容在
        _notice 里已 html.escape，链接参数已 quote，保留 HTML 是安全的。"""
        c = self._effective()
        if not c.get('enabled') or not str(c.get('chat_ref') or '').strip():
            return False
        bot, resolved_chat, thread_id = await self._resolve_topic_target(c, packet=True)
        # 先试 HTML（点“直达1/直达2”文字直达）。Telegram 对 <a href="tg://"> 支持不稳定：
        # 若整体 HTML 解析失败，降级为纯文本（链接转“直达N（url）”，客户端仍可点 URL）。
        try:
            sent = await bot.send_message(resolved_chat, text, parse_mode='html',
                                          link_preview=False, reply_to=thread_id)
        except Exception as exc:
            logger.warning('topic notice html send failed, retry as plain: %s', type(exc).__name__)
            plain = re.sub(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', r'\2（\1）', text, flags=re.S)
            plain = re.sub(r'<[^>]+>', '', plain)
            sent = await bot.send_message(resolved_chat, plain, parse_mode=None,
                                          link_preview=False, reply_to=thread_id)
        if sent is None:
            raise RuntimeError('topic_send_unconfirmed')
        return True

    async def send_error_notice(self, text):
        """把“未识别红包诊断”同步写入「错误通知」话题（私信仍保留）。"""
        c = self._effective()
        if not c.get('enabled') or not str(c.get('chat_ref') or '').strip():
            return False
        topic_name = str(c.get('error_topic_name') or '错误通知').strip() or '错误通知'
        bot, resolved_chat, thread_id = await self._resolve_topic_target(c, packet=False, topic_name=topic_name, topic_key='error')
        try:
            sent = await bot.send_message(resolved_chat, text, parse_mode='html',
                                          link_preview=False, reply_to=thread_id)
        except Exception as exc:
            logger.warning('error topic notice html send failed, retry as plain: %s', type(exc).__name__)
            plain = re.sub(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', r'\2（\1）', text, flags=re.S)
            plain = re.sub(r'<[^>]+>', '', plain)
            sent = await bot.send_message(resolved_chat, plain, parse_mode=None,
                                          link_preview=False, reply_to=thread_id)
        if sent is None:
            raise RuntimeError('error_topic_send_unconfirmed')
        return True

    async def send_sign_notice(self, text):
        """签到任务结果唯一出口；不向管理员/任务主人补发私聊。"""
        c = self._effective()
        if not c.get('enabled') or not str(c.get('chat_ref') or '').strip():
            return False
        return await self._send_topic_text(text, str(c.get('sign_topic_name') or '签到通知').strip() or '签到通知')

    async def _send_topic_text(self, text, topic_name):
        bot, resolved_chat, thread_id = await self._resolve_topic_target(
            self._effective(), packet=False, topic_name=topic_name, topic_key='sign')
        try:
            sent = await bot.send_message(resolved_chat, text, parse_mode='html',
                                          link_preview=False, reply_to=thread_id)
        except Exception as exc:
            logger.warning('%s topic notice html send failed, retry as plain: %s', topic_name, type(exc).__name__)
            plain = re.sub(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', r'\2（\1）', text, flags=re.S)
            plain = re.sub(r'<[^>]+>', '', plain)
            sent = await bot.send_message(resolved_chat, plain, parse_mode=None,
                                          link_preview=False, reply_to=thread_id)
        if sent is None:
            raise RuntimeError('topic_send_unconfirmed')
        return True

    async def _deliver(self, c, account, chat_id, message, tasks, rule, packet):
        bot, resolved_chat, thread_id = await self._resolve_topic_target(c, packet)
        forward_text, machine = compose_analysis(message, account, tasks, rule, packet, chat_id=chat_id)
        buttons = None
        if not packet:
            # 仅非红包话题：每个按钮给两个动作——加入全局红包词库 / 加入忽略词库（只静默转发）
            try:
                from telethon import Button as _Button
            except Exception:
                _Button = None
            inline = []
            if _Button is not None:
                for label in machine.get('buttons', [])[:8]:
                    word = str(label or '').strip()
                    if not word:
                        continue
                    inline.append([_Button.inline('✅ 这是红包：' + word[:18], packet_callback_data(account, word))])
                    inline.append([_Button.inline('🚫 我不认可这是红包：' + word[:18], ignore_callback_data(account, word))])
            buttons = inline or None
        for part in split_report(forward_text):
            sent = await bot.send_message(resolved_chat, part, parse_mode=None, link_preview=False,
                                          reply_to=thread_id, buttons=buttons)
            if sent is None:
                raise RuntimeError('topic_send_unconfirmed')
        return 'delivered', machine

    def _record_machine(self, machine):
        """有界本地记录：试算自动填入的数据源（新记录追加，超限截断最旧）。"""
        if not self.records_file:
            return
        import os
        import tempfile
        try:
            records = []
            if os.path.exists(self.records_file):
                try:
                    with open(self.records_file, 'r', encoding='utf-8') as fh:
                        loaded = json.load(fh)
                    if isinstance(loaded, list):
                        records = loaded
                except Exception:
                    records = []
            records.append(machine)
            del records[:max(0, len(records) - self.max_records)]
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.records_file) or '.', prefix='.ubrec.')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                    json.dump(records, fh, ensure_ascii=False)
                os.replace(tmp, self.records_file)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except Exception as exc:
            logger.warning('unknown-button record store failed: %s', type(exc).__name__)

    async def selftest(self, task=None):
        """管理员手动自检：用合成消息跑一遍话题解析/建话题/投递，返回可诊断结果。
        不落本地记录、不占去重与限频；仅验证投递链路是否通。"""
        c = self._effective()
        if not c.get('enabled') or not str(c.get('chat_ref') or '').strip():
            return {'status': 'disabled', 'reason': '转发未启用或未填 chat_ref'}
        bot = self.bot_getter()
        if bot is None or not self.resolve_chat or self.create_topic is None:
            return {'status': 'error', 'reason': 'notification_bot_unavailable'}
        class _Btn:
            def __init__(self, text):
                self.text, self.data = text, b'selftest'
        class _Message:
            message = '🧧 自检消息（按任务词表试算；非真实红包）'
            id = -1
            media = None
            buttons = [[_Btn('领取红包'), _Btn('下一页')]]
        message = _Message()
        sample = task if isinstance(task, dict) and task.get('type') == 'grab' else {
            'id': 'selftest', 'name': '自检样本', 'type': 'grab',
            'button_keywords': ['红包', '领取'],
            'workflow': {'candidate_button_words': ['红包', '🧧']}}
        try:
            async with self._lock:
                status, _machine = await asyncio.wait_for(
                    self._deliver(c, 'selftest', -1, message, [sample], {}, True), timeout=45)
            return {'status': 'ok', 'delivered': status,
                    'chat_ref': c.get('chat_ref'), 'packet_topic': c.get('packet_topic_name'),
                    'note': '若返回 ok 说明话题链路正常；请到话题群确认收到自检消息。'}
        except Exception as exc:
            return {'status': 'error', 'reason': type(exc).__name__ + ': ' + str(exc)[:200]}

    async def fetch_records(self, limit=50):
        """Read our recorded analyses from the bounded local store, newest first.

        The local store is written at delivery time, so trial auto-fill does not
        depend on the notification bot being connected or on Telegram topic reads.
        """
        if not self.records_file:
            return []
        import os
        if not os.path.exists(self.records_file):
            return []
        try:
            with open(self.records_file, 'r', encoding='utf-8') as fh:
                loaded = json.load(fh)
        except Exception:
            return []
        if not isinstance(loaded, list):
            return []
        records = [d for d in loaded if isinstance(d, dict) and d.get('record') == RECORD_TYPE]
        records.sort(key=lambda d: (d.get('ts') or 0, d.get('message_id') or 0), reverse=True)
        return records[:limit]


# _resolved_chat_id / compose / classify use module-level imports (offline-safe).
def _resolved_chat_id(entity, ref):
    """Best-effort chat peer usable by both user and bot clients.
    Telethon Channel.id drops the -100 prefix, so normalize any positive
    supergroup id back to the -100 form that send_message expects."""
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
