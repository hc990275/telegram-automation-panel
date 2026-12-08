"""Bounded, message-driven grab execution; no Telegram imports or startup effects."""
import asyncio
import datetime
import logging
import os
import random
import re
import time
import unicodedata
from collections import OrderedDict
from urllib.parse import parse_qs, urlsplit

from task_policy import words
from workflow_policy import WORD_SEEDS

logger = logging.getLogger(__name__)
# 按钮领取词初值（可配置）：账号规则/任务按钮词缺省时的默认值，后台可改可清空。
DEFAULT_BUTTON_WORDS = list(WORD_SEEDS['button_keywords'])
COMMANDS = {prefix + command for prefix in ("", "@") for command in (
    "开启抢红包", "关闭抢红包", "发言", "开启发言", "关闭发言", "撤回", "开启撤回", "关闭撤回", "一键开启", "一键关闭", "开启复读", "关闭复读",
)}


def identifiers(value):
    """Normalize exact IDs/usernames. Never use fuzzy bot-name substring matching."""
    result = set()
    for item in re.split(r"[,，\n]", str(value or "")):
        item = item.strip().lower()
        if not item:
            continue
        item = re.sub(r"^https?://", "", item)
        item = re.sub(r"^(?:www\.)?t\.me/", "", item)
        if item.startswith("c/"):
            match = re.match(r"c/(\d+)(?:/|$)", item)
            if not match:
                continue
            item = "-100" + match.group(1)
        else:
            item = item.split("/", 1)[0].split("?", 1)[0].lstrip("@")
        if re.fullmatch(r"-?\d+", item):
            result.add(str(int(item)))
            plain = item[4:] if item.startswith("-100") else item.lstrip("-")
            result.update((plain, "-" + plain, "-100" + plain))
        elif re.fullmatch(r"[a-z][a-z0-9_]{3,31}", item):
            result.add(item)
    return result


def entity_identifiers(entity):
    return identifiers(getattr(entity, "id", None)) | identifiers(getattr(entity, "username", None))


def sleeping(rule, minute):
    if not rule.get("sleep_enable", False):
        return False
    def parse(value):
        hour, part = map(int, value.split(":"))
        if not 0 <= hour < 24 or not 0 <= part < 60:
            raise ValueError("Invalid sleep window")
        return hour * 60 + part
    start, end = parse(rule.get("sleep_start", "02:00")), parse(rule.get("sleep_end", "08:00"))
    if start == end:
        return True  # An enabled equal-boundary window pauses for the whole day.
    return start <= minute < end if start < end else minute >= start or minute < end


def callback_state(text, rejected_words=None):
    """回调答复分类：拒绝词表来自配置（None=默认初值，按 rejected∪failed∪end 并集判定）；成功/提交为结构化解析。"""
    text = str(text or '').casefold()
    if rejected_words is None:
        neg = [str(word).casefold() for key in ('rejected_words', 'failed_words', 'end_words') for word in WORD_SEEDS[key]]
    else:
        neg = [str(word).casefold() for word in rejected_words]
    if any(word and word in text for word in neg):
        return "rejected"
    if re.search(r"领取成功|抢到红包|抢红包成功|已获得|恭喜.*(?:获得|领取)|成功.*(?:获得|领取)|successfully (?:claimed|received)|you (?:received|won)", text):
        return "confirmed"
    return "submitted"


def normalized_label(text):
    return "".join(ch for ch in unicodedata.normalize("NFKC", str(text or "")).casefold()
                   if not ch.isspace() and ch not in "\u200b\u200c\u200d\u2060\ufeff\ufe0f")


def message_buttons(message):
    rows = getattr(message, "buttons", None)
    if not rows:
        rows = [getattr(row, "buttons", []) for row in getattr(getattr(message, "reply_markup", None), "rows", [])]
    return rows or []


def _neg_button_words(task, rule=None):
    """非红包按钮词：任务级 workflow → 账号规则 → 默认初值；空列表表示显式关闭过滤。"""
    wf = task.get('workflow') if isinstance(task, dict) and isinstance(task.get('workflow'), dict) else {}
    rule = rule if isinstance(rule, dict) else {}
    for cfg in (wf, rule):
        if isinstance(cfg.get('button_negative_words'), list):
            return cfg['button_negative_words']
    return WORD_SEEDS['button_negative_words']


def candidate_words_for(task, rule=None):
    """候选触发词并集（正文+按钮）：任务级优先 → 账号规则 → 缺省初值；旧 candidate_words 视为按钮词。"""
    wf = task.get('workflow') if isinstance(task, dict) and isinstance(task.get('workflow'), dict) else {}
    rule = rule if isinstance(rule, dict) else {}
    for cfg in (wf, rule):
        found, out = False, []
        if isinstance(cfg.get('candidate_body_words'), list):
            found = True; out.extend(cfg['candidate_body_words'])
        if isinstance(cfg.get('candidate_button_words'), list):
            found = True; out.extend(cfg['candidate_button_words'])
        legacy = cfg.get('candidate_words')
        if not found and isinstance(legacy, list):
            found = True; out.extend(legacy)
        if found:
            return [str(word) for word in dict.fromkeys(out)]
    return [str(word) for word in WORD_SEEDS['candidate_body_words'] + WORD_SEEDS['candidate_button_words']]


def non_packet_button(label, words=None):
    """按钮是否为"非红包领取"按钮。词表来自配置（None=用默认初值，[]=关闭该过滤）。"""
    label = normalized_label(label)
    words = WORD_SEEDS['button_negative_words'] if words is None else words
    return bool(words) and any(normalized_label(word) in label for word in words)


def known_non_packet(message, words=None, button_words=None):
    """仅依据配置词表识别明确的非领取活动；无说明文字本身不判负。"""
    words = WORD_SEEDS['negative_words'] if words is None else words
    button_words = WORD_SEEDS['button_negative_words'] if button_words is None else button_words
    text = getattr(message, 'message', '') or ''
    heading = next((normalized_label(line) for line in text.splitlines() if line.strip()), '')
    heading = re.sub(r'^[^\w\u3400-\u9fff]*', '', heading)
    neg = [normalized_label(word) for word in (words or [])]
    if any(word and word in heading for word in neg):
        return True
    labels = [normalized_label(getattr(button, 'text', '')) for row in message_buttons(message) for button in row]
    visible = [label for label in labels if label]
    is_negative = lambda label: bool(button_words) and any(normalized_label(word) in label for word in button_words)
    if visible and all(is_negative(label) for label in visible):
        return True
    body = normalized_label(text)
    # 复合结构：正文同时出现两个配置忽略词，且可见按钮全部是非领取按钮。
    if any(word and word in body for word in neg) and len([word for word in neg if word and word in body]) >= 2 \
            and visible and all(is_negative(label) for label in visible):
        return True
    return False


EXCLUDED_BUTTONS = {"KeyboardButtonUrlAuth", "InputKeyboardButtonUrlAuth", "KeyboardButtonBuy",
                    "KeyboardButtonRequestPhone", "KeyboardButtonRequestGeoLocation",
                    "KeyboardButtonWebView", "KeyboardButtonSimpleWebView",
                    "KeyboardButtonRequestPoll", "KeyboardButtonRequestPeer"}


def excluded_button(button):
    raw = getattr(button, "button", button)
    if type(raw).__name__ in EXCLUDED_BUTTONS or getattr(raw, "requires_password", False):
        return True
    # Known non-start URLs are intentionally outside this project's scope.
    return bool(getattr(raw, "url", None) or getattr(button, "url", None)) and button_action(button) is None


def button_action(button):
    raw = getattr(button, "button", button)
    if type(raw).__name__ in EXCLUDED_BUTTONS or getattr(raw, "requires_password", False):
        return None
    url = getattr(button, "url", None) or getattr(raw, "url", None)
    if url:
        try:
            parsed = urlsplit(url)
            if parsed.username or parsed.password or parsed.port not in (None, 80, 443):
                return None
            query = parse_qs(parsed.query)
            if parsed.scheme in ("http", "https") and parsed.hostname in ("t.me", "www.t.me"):
                bot = parsed.path.strip("/")
            elif parsed.scheme == "tg" and parsed.netloc == "resolve" and not parsed.path and len(query.get("domain", [])) == 1:
                bot = query["domain"][0]
            else:
                return None
        except (ValueError, TypeError):
            return None
        payloads = query.get("start", [])
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", bot) and len(payloads) == 1 and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", payloads[0]):
            return ("start", bot, payloads[0])
        return None
    if type(raw).__name__ == "KeyboardButton":
        text = getattr(raw, "text", "")
        return ("text", text) if isinstance(text, str) and 0 < len(text) <= 256 else None
    data = getattr(button, "data", None) or getattr(raw, "data", None)
    if type(raw).__name__ == "KeyboardButtonCallback" and isinstance(data, bytes) and 0 < len(data) <= 64:
        return ("callback", data)
    # Never automatically click login/location/phone/payment or unknown button types.
    return None


class AttemptCache:
    def __init__(self, clock=time.monotonic, ttl=600, maximum=5000):
        self.clock, self.ttl, self.maximum = clock, ttl, maximum
        self.entries = OrderedDict()

    def take(self, key):
        now = self.clock()
        while self.entries and next(iter(self.entries.values())) <= now:
            self.entries.popitem(last=False)
        if key in self.entries or len(self.entries) >= self.maximum:
            return False
        self.entries[key] = now + self.ttl
        return True


class GrabConfigCache:
    def __init__(self, task_path, rules_path, reader):
        self.task_path, self.rules_path, self.reader = task_path, rules_path, reader
        self.cached = {}

    def _load(self, path, default):
        try:
            st = os.stat(path)
            fingerprint = (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            fingerprint = None
        previous = self.cached.get(path)
        if previous is None or previous[0] != fingerprint:
            value = self.reader(path, default)
            if not isinstance(value, type(default)):
                raise ValueError("Invalid grab configuration shape")
            self.cached[path] = (fingerprint, value)
        return self.cached[path][1]

    def read(self):
        return self._load(self.task_path, []), self._load(self.rules_path, {})


class GrabEngine:
    def __init__(self, snapshot, notify, command, callback_factory, clock=time.monotonic, minute=None, review=None):
        self.snapshot, self.notify, self.command, self.callback_factory = snapshot, notify, command, callback_factory
        self.clock = clock
        self.minute = minute or self._beijing_minute
        self.attempts = AttemptCache(clock)
        self.cooldown_until = {}
        self.background = set()
        self.review = review
        self.followups = OrderedDict()

    def _followup(self, account, chat):
        now = self.clock()
        while self.followups and next(iter(self.followups.values()))["expires"] <= now:
            self.followups.popitem(last=False)
        return self.followups.get((account, chat))

    def _remember_followup(self, account, chat, sender_ids, task, message_id):
        key = (account, chat)
        self.followups[key] = {"expires": self.clock() + 120, "senders": frozenset(sender_ids),
                               "task": task.get("id"), "message_id": message_id}
        self.followups.move_to_end(key)
        while len(self.followups) > 512:
            self.followups.popitem(last=False)

    def _review(self, account, client, event, tasks, reason, response=""):
        if self.review:
            self._spawn(self.review(account, client, event, tasks, reason, response))

    @staticmethod
    def _beijing_minute():
        now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)
        return now.hour * 60 + now.minute

    def _spawn(self, coro):
        if len(self.background) >= 256:
            coro.close()
            logger.warning("grab background queue full")
            return
        task = asyncio.create_task(coro)
        self.background.add(task)
        def done(finished):
            self.background.discard(finished)
            if not finished.cancelled() and finished.exception():
                logger.warning("grab background operation failed: %s", type(finished.exception()).__name__)
        task.add_done_callback(done)

    async def _notify(self, state):
        labels = {"confirmed": "机器人明确回复领取成功", "rejected": "机器人回复领取失败或已结束", "submitted": "已提交领取请求，到账尚未确认", "error": "领取请求异常，结果不确定，未自动重复提交"}
        await asyncio.wait_for(self.notify(labels[state]), timeout=5)

    async def _delete_later(self, client, chat, message_id, delay):
        await asyncio.sleep(delay)
        await asyncio.wait_for(client.delete_messages(chat, [message_id]), timeout=10)

    def _enabled(self, task, rule):
        # Task.enabled is the only grab enable switch; legacy account enable_grab is ignored.
        return task.get("enabled", True) is True and not sleeping(rule, self.minute())

    def _still_enabled(self, account, task_id):
        tasks, rules = self.snapshot()
        return any(t.get("id") == task_id and t.get("account_id") == account and t.get("type") == "grab" and self._enabled(t, rules.get(account, {})) for t in tasks)

    async def handle(self, account, client, event):
        try:
            return await self._handle(account, client, event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            seconds = getattr(exc, "seconds", None)
            if isinstance(seconds, (int, float)) and seconds > 0:
                self.cooldown_until[account] = self.clock() + seconds
            logger.warning("grab request/configuration failed: %s", type(exc).__name__)
            return "error"

    async def _handle(self, account, client, event):
        message = getattr(event, "message", None)
        if not message:
            return "ignored"
        text = getattr(message, "message", "") or ""
        if account == "acc_admin_primary" and text.strip() in COMMANDS:
            await self.command(account, event)
            return "command"
        if getattr(event, "out", False) or getattr(message, "out", False):
            return "ignored"
        if known_non_packet(message):return "ignored"
        if self.cooldown_until.get(account, 0) > self.clock():
            return "cooldown"
        followup = self._followup(account, getattr(event, "chat_id", None))
        tasks, rules = self.snapshot()
        rule = rules.get(account, {})
        tasks = [t for t in tasks if t.get("type") == "grab" and t.get("account_id") == account and self._enabled(t, rule)]
        # 预过滤：候选触发词三层取值（任务级→账号规则→缺省初值）；无任务时用缺省初值兜底。
        triggers = [word.casefold() for task in tasks for word in candidate_words_for(task, rule)]
        if not tasks:
            triggers = [word.casefold() for key in ("candidate_body_words", "candidate_button_words") for word in WORD_SEEDS[key]]
        if not (getattr(message, "buttons", None) or getattr(message, "reply_markup", None) or
                any(word and word in text.casefold() for word in triggers) or followup):
            return "ignored"
        if not tasks:
            return "disabled"
        chat_ids = identifiers(getattr(event, "chat_id", None)) | entity_identifiers(getattr(event, "_chat", None))
        if not any(identifiers(t.get("target_chat")) & chat_ids for t in tasks):
            chat_ids |= entity_identifiers(await asyncio.wait_for(event.get_chat(), timeout=10))
        matched = [t for t in tasks if identifiers(t.get("target_chat")) & chat_ids]
        if not matched:
            return "ignored"
        sender = getattr(event, "_sender", None) or await asyncio.wait_for(event.get_sender(), timeout=10)
        sender_ids = entity_identifiers(sender)
        via = getattr(message, "via_bot_id", None)
        if via:
            sender_ids |= identifiers(via)
            if not any(identifiers(t.get("target_bot")) & sender_ids for t in matched):
                sender_ids |= entity_identifiers(await asyncio.wait_for(client.get_entity(via), timeout=10))
        is_bot = bool(getattr(sender, "bot", False) or via)
        review_tasks, review_reason = [], ""
        rows = message_buttons(message)
        for task in matched:
            allowed_bots = identifiers(task.get("target_bot"))
            if not (allowed_bots & sender_ids if allowed_bots else is_bot):
                continue
            # Only scoped bot messages with packet cues/keywords are diagnostic candidates.
            keywords = words(task.get("button_keywords"), DEFAULT_BUTTON_WORDS) or DEFAULT_BUTTON_WORDS
            msg_words = words(task.get("message_keywords"))
            neg_btn_words = words(_neg_button_words(task, rule))
            related = bool(followup and followup["task"] == task.get("id") and
                           followup["senders"] & sender_ids and followup["message_id"] != message.id)
            # 按钮命中红包词且不是用户配置的非红包按钮（如 🔨 竞拍）才算候选，避免把竞拍等消息当红包诊断。
            button_hit = any(
                normalized_label(word) in normalized_label(getattr(button, "text", ""))
                for row in rows for button in row for word in keywords
                if not non_packet_button(getattr(button, "text", ""), neg_btn_words))
            candidate = bool(related or
                             any(word and word.casefold() in text.casefold() for word in candidate_words_for(task, rule)) or
                             any(word.casefold() in text.casefold() for word in msg_words) or
                             button_hit)
            reviewable = candidate and (not rows or any(not excluded_button(b) and not non_packet_button(getattr(b, "text", ""), neg_btn_words)
                                                       for row in rows for b in row))
            if reviewable:
                review_tasks.append(task)
            if msg_words and not any(word.casefold() in text.casefold() for word in msg_words):
                if reviewable:
                    review_reason = "消息特征词未匹配，未执行领取"
                continue
            action = None
            for row in rows:
                for button in row:
                    if non_packet_button(getattr(button, 'text', '')):continue
                    if any(normalized_label(word) in normalized_label(getattr(button, "text", "")) for word in keywords):
                        action = button_action(button)
                        if action:
                            break
                if action:
                    break
            if not action:
                password = re.search(r"口令\s*[:：]\s*([^\r\n]+)", text)
                if password and 0 < len(password.group(1).strip()) <= 60:
                    action = ("password", password.group(1).strip())
            if not action:
                if reviewable:
                    review_reason = "未找到关键词匹配且受支持的领取按钮，也未提取到明确口令"
                    if related:
                        review_reason += "；关联前次领取消息 " + str(followup["message_id"])
                continue
            if action[0] == "start":
                bot = await asyncio.wait_for(client.get_entity(action[1]), timeout=10)
                if not getattr(bot, "bot", False) or (allowed_bots and not entity_identifiers(bot) & allowed_bots):
                    if reviewable:
                        review_reason = "领取链接指向非机器人或任务白名单以外的机器人"
                    continue
            key = (account, getattr(event, "chat_id", None), getattr(message, "id", None))
            if key[1] is None or key[2] is None:
                return "ignored"
            if not self.attempts.take(key):
                return "duplicate"
            chat = getattr(event, "chat_id", None)
            if task.get("enable_pre_speak", rule.get("enable_pre_speak", False)):
                triggers = words(task.get("trigger_words", rule.get("trigger_words")), ["1", "抢"])
                if not triggers:
                    return "ignored"
                sent = await asyncio.wait_for(client.send_message(chat, random.choice(triggers)), timeout=15)
                if task.get("enable_auto_delete", rule.get("enable_auto_delete", False)):
                    delay = task.get("delete_delay", rule.get("delete_delay", 0))
                    if isinstance(delay, bool) or not isinstance(delay, int) or not 0 <= delay <= 3600:
                        raise ValueError("Invalid delete delay")
                    self._spawn(self._delete_later(client, chat, sent.id, delay))
            if not self._still_enabled(account, task.get("id")):
                return "disabled"
            try:
                if action[0] == "start":
                    await asyncio.wait_for(client.send_message(action[1], "/start " + action[2]), timeout=15)
                    state = "submitted"
                elif action[0] in ("password", "text"):
                    await asyncio.wait_for(client.send_message(chat, action[1], parse_mode=None), timeout=15)
                    state = "submitted"
                else:
                    peer = getattr(event, "input_chat", None) or await asyncio.wait_for(client.get_input_entity(chat), timeout=10)
                    result = await asyncio.wait_for(client(self.callback_factory(peer=peer, msg_id=message.id, data=action[1])), timeout=15)
                    state = callback_state(getattr(result, "message", ""))
                    if state == "submitted":
                        self._review(account, client, event, [task], "回调回复无法确认领取结果，未重试", getattr(result, "message", "") or "")
            except Exception as exc:
                seconds = getattr(exc, "seconds", None)
                if isinstance(seconds, (int, float)) and seconds > 0:
                    self.cooldown_until[account] = self.clock() + seconds
                logger.warning("grab submission failed without retry: %s", type(exc).__name__)
                state = "error"
                self._review(account, client, event, [task], "领取请求异常，结果不确定且未重试：" + type(exc).__name__)
            if state in ("submitted", "error"):
                self._remember_followup(account, chat, sender_ids, task, message.id)
            self._spawn(self._notify(state))
            return state
        if review_tasks:
            self._review(account, client, event, review_tasks, review_reason)
        return "ignored"
