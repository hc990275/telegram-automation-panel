"""Personal-account, per-message reply automation for Telethon clients.

The sending identity is always the TelegramClient passed by the account
manager. No notification bot is used. Every delete operation targets only the
message returned by that same account's send_message call.
"""
import asyncio
import collections
import datetime as dt
import json
import logging
import random
import time
from zoneinfo import ZoneInfo

from reply_policy import split_targets, validate_reply_rules, within_windows
from storage import read_json, write_json
from grab_engine import identifiers


LOGGER = logging.getLogger("personal_reply")
BEIJING = ZoneInfo("Asia/Shanghai")
# The monitored person's own messages are archived to the runtime state file so
# that an operator can review them later. This is bounded and never includes
# other group members' messages.
MAX_INTERACTIONS = 500
MAX_INTERACTION_TEXT = 2000
# Diagnostics are persisted so "why did this message not get a reply" survives a
# restart; the in-memory deque only lives for the current process.
MAX_OBSERVATIONS = 300


class PersonalReplyEngine:
    def __init__(self, rules_getter, state_path, sleep=asyncio.sleep, logger=None):
        self.rules_getter = rules_getter
        self.state_path = state_path
        self.sleep = sleep
        self.logger = logger or LOGGER
        self.pending = {}
        self.tasks = set()
        self.lock = asyncio.Lock()
        self.workers = asyncio.Semaphore(4)
        self.task_accounts = {}
        self.closed_accounts = set()
        self.last_events = {}
        self.cooldowns = {}
        try:
            state = read_json(state_path, {})
        except (OSError, ValueError):
            state = {}
        self.state = state if isinstance(state, dict) else {}
        self.state.setdefault("counts", {})
        self.state.setdefault("reply_group_counts", {})
        self.state.setdefault("reply_exclusions", {})
        self.state.setdefault("delete_logs", [])
        self.state.setdefault("interactions", [])
        self.state.setdefault("events", [])
        # Bounded in-memory diagnostics: why did (or didn't) a rule fire? Only
        # chat/sender ids and a result code are kept, never message text. The
        # same rows are persisted under state["events"] so a restart no longer
        # erases the evidence.
        self.observations = collections.deque(maxlen=MAX_OBSERVATIONS)

    def recent(self, limit=20):
        """Newest-first observations for the admin diagnostics panel."""
        rows = [row for row in self.state.get("events", []) if isinstance(row, dict)]
        if not rows:
            rows = list(self.observations)
        return list(reversed(rows[-limit:]))

    def interactions(self, limit=50):
        """Newest-first archive of the monitored person's own messages."""
        rows = [row for row in self.state.get("interactions", []) if isinstance(row, dict)]
        return list(reversed(rows[-limit:]))

    @staticmethod
    def _message_text(message):
        # ``caption`` carries the text of photo/document/video messages; without
        # it a media post is archived as "（无文字内容）" even when it says
        # plenty. Order matters: plain text, then Telethon's raw text, then the
        # media caption.
        for attribute in ("message", "raw_text", "caption"):
            value = getattr(message, attribute, None)
            if isinstance(value, str) and value:
                return value[:MAX_INTERACTION_TEXT]
        return ""

    async def _record_interaction(self, account_id, chat_id, sender_id, message, rule_id,
                                  result, event_kind="new", target=None):
        """Persist one message from the monitored person; other senders are ignored."""
        message_id = getattr(message, "id", None)
        if message_id is None:
            return
        media = getattr(message, "media", None)
        entry = {
            "time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "account": str(account_id),
            "chat": str(chat_id) if chat_id is not None else None,
            "sender": str(sender_id) if sender_id is not None else None,
            "message": int(message_id),
            "rule": rule_id,
            "event": event_kind,
            "text": self._message_text(message),
            "media": type(media).__name__ if media is not None else None,
            "result": result,
        }
        if target:
            # Which watched person produced this message; with several targets
            # sharing a rule the UI cannot tell otherwise.
            entry["target"] = str(target)
        try:
            async with self.lock:
                rows = self.state.setdefault("interactions", [])
                if event_kind == "edit":
                    # An edit is the same message, not a new one: update the
                    # existing row (keeping its send result) instead of adding
                    # a duplicate line to the archive.
                    for row in reversed(rows):
                        if (isinstance(row, dict)
                                and row.get("message") == entry["message"]
                                and row.get("chat") == entry["chat"]
                                and row.get("account") == entry["account"]):
                            row["text"] = entry["text"]
                            row["media"] = entry["media"]
                            row["edited"] = entry["time"]
                            self._save()
                            return
                rows.append(entry)
                del rows[:-MAX_INTERACTIONS]
                self._save()
        except Exception as exc:
            self.logger.error("个人回复互动存档失败: %s", type(exc).__name__)

    async def _update_interaction_result(self, account_id, chat_id, message_id, result):
        """Write the real send outcome back onto the archived message row."""
        try:
            async with self.lock:
                rows = self.state.get("interactions") or []
                for row in reversed(rows):
                    if (isinstance(row, dict) and row.get("message") == int(message_id)
                            and row.get("chat") == (str(chat_id) if chat_id is not None else None)
                            and row.get("account") == str(account_id)):
                        if row.get("result") != result:
                            row["result"] = result
                            self._save()
                        return
        except Exception as exc:
            self.logger.error("个人回复结果回写失败: %s", type(exc).__name__)

    def _observe(self, chat_id, sender_id, result, rule_id=None, *, account_id=None,
                 error_type=None, retry_after=None, item_id=None, quota_scope=None, target=None):
        row = {
            "time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "chat": str(chat_id) if chat_id is not None else None,
            "sender": str(sender_id) if sender_id is not None else None,
            "result": result,
            "rule": rule_id,
        }
        if account_id is not None:
            row['account'] = str(account_id)
        if target is not None:
            row['target'] = str(target)
        if error_type:
            row['error_type'] = str(error_type)
        if retry_after is not None:
            row['retry_after'] = max(0, int(retry_after))
        if item_id is not None:
            row['item'] = str(item_id)
        if quota_scope is not None:
            row['quota_scope'] = quota_scope
        self.observations.append(row)
        rows = self.state.setdefault("events", [])
        rows.append(dict(row))
        del rows[:-MAX_OBSERVATIONS]
        self._save()

    def listener_status(self):
        return {key: dict(value) for key, value in self.last_events.items()}

    def open_account(self, account_id):
        self.closed_accounts.discard(account_id)

    def _cooldown(self, account_id, chat_id, seconds):
        now = time.monotonic()
        self.cooldowns = {key: expiry for key, expiry in self.cooldowns.items() if expiry > now}
        self.cooldowns[(account_id, chat_id)] = now + seconds
        # A bounded account-wide fallback is safer than evicting an active wait.
        if len(self.cooldowns) > 256:
            expiry = max(self.cooldowns.values())
            self.cooldowns = {(None, None): expiry}

    def _current(self, rule):
        try:
            return any(row == rule and row['enabled'] for row in validate_reply_rules(self.rules_getter()))
        except (ValueError, TypeError, OSError):
            return False

    @staticmethod
    def _wait_seconds(exc):
        if type(exc).__name__ not in {'FloodWaitError', 'SlowModeWaitError'}:
            return None
        try:
            return max(1, int(getattr(exc, 'seconds', 0) or 0))
        except (TypeError, ValueError):
            return 1

    def _save(self):
        try:
            write_json(self.state_path, self.state)
        except Exception as exc:
            self.logger.error("个人回复状态保存失败: %s", type(exc).__name__)

    @staticmethod
    def _today():
        return dt.datetime.now(BEIJING).date().isoformat()

    @staticmethod
    def _key(rule_id, item_id, target=None):
        # Retain the per-person key for the optional @ message and legacy usage.
        base = f"{rule_id}:{item_id}"
        return f"{base}:{target}" if target is not None else base

    @staticmethod
    def _group_key(rule_id, item_id, chat_id):
        return json.dumps((rule_id, item_id, str(chat_id)), ensure_ascii=False, separators=(',', ':'))

    def _legacy_usage_in_group(self, rule_id, item_id, chat_id, today):
        # Old buckets lack a chat ID. Carry over only outcomes attributable to
        # this group in today's retained diagnostics; never copy a global total
        # into every group. Old "mention" IDs could mean the optional @ item.
        if item_id == 'mention':
            return 0
        base = self._key(rule_id, item_id)
        previous = sum(max(0, int(row.get('count', 0))) for key, row in self.state['counts'].items()
                       if (key == base or key.rpartition(':')[0] == base)
                       and isinstance(row, dict) and row.get('date') == today)
        if not previous:
            return 0
        attributable = 0
        for row in self.state.get('events', ()):
            if (not isinstance(row, dict) or row.get('quota_scope') == 'group'
                    or row.get('rule') != rule_id or row.get('item') != item_id
                    or row.get('chat') != str(chat_id) or row.get('result') not in {'sent', 'send_uncertain'}):
                continue
            try:
                stamp = dt.datetime.fromisoformat(row.get('time', ''))
            except (TypeError, ValueError):
                continue
            if stamp.tzinfo is not None and stamp.astimezone(BEIJING).date().isoformat() == today:
                attributable += 1
        return min(previous, attributable)

    async def _reserve(self, rule_id, item_id, limit, target=None, chat_id=None):
        if limit == 0:
            return ()
        async with self.lock:
            group = chat_id is not None
            store = 'reply_group_counts' if group else 'counts'
            key = self._group_key(rule_id, item_id, chat_id) if group else self._key(rule_id, item_id, target)
            counts = self.state[store]
            today = self._today()
            row = counts.get(key, {})
            if row.get("date") != today:
                initial = self._legacy_usage_in_group(rule_id, item_id, chat_id, today) if group else 0
                row = {"date": today, "count": initial}
                if initial >= limit:
                    # Keep the imported quota even when no new send is allowed,
                    # so later log rotation cannot reopen this day's allowance.
                    counts[key] = row
                    self._save()
                    return None
            if int(row.get("count", 0)) >= limit:
                return None
            row["count"] = int(row.get("count", 0)) + 1
            counts[key] = row
            self._save()
            return store, key, today

    async def _release(self, reservation):
        if not reservation:
            return
        store, key, date = reservation
        async with self.lock:
            row = self.state[store].get(key)
            if row and row.get("date") == date and int(row.get("count", 0)) > 0:
                row["count"] = int(row["count"]) - 1
                self._save()

    def _track(self, task, source_key=None, account_id=None):
        self.tasks.add(task)
        self.task_accounts[task] = account_id if account_id is not None else (source_key[0] if source_key else None)
        if source_key is not None:
            self.pending.setdefault(source_key, set()).add(task)
        def done(finished):
            self.tasks.discard(finished)
            account = self.task_accounts.pop(finished, None)
            if source_key is not None:
                bucket = self.pending.get(source_key, set())
                bucket.discard(finished)
                if not bucket:
                    self.pending.pop(source_key, None)
            if not finished.cancelled():
                exc = finished.exception()
                if exc is not None:
                    self.logger.error('个人回复后台处理失败: %s', type(exc).__name__)
                    self._observe(None, None, 'worker_failed', account_id=account,
                                  error_type=type(exc).__name__)
        task.add_done_callback(done)
        return task

    async def _source_exists(self, client, chat_id, message_id, account_id=None):
        try:
            result = await asyncio.wait_for(client.get_messages(chat_id, ids=message_id), 5)
            if isinstance(result, (list, tuple)):
                return bool(result and result[0] is not None)
            return result is not None
        except Exception as exc:
            # A transient lookup failure is fail-closed: do not send a reply
            # when we cannot prove that the source still exists.
            self.logger.warning("个人回复原消息存在性检查失败 chat=%s message=%s reason=%s",
                                chat_id, message_id, type(exc).__name__)
            seconds = self._wait_seconds(exc)
            if seconds is not None:
                self._cooldown(account_id, chat_id, seconds)
            self._observe(chat_id, None, 'flood_wait' if seconds is not None else 'source_lookup_failed',
                          account_id=account_id, error_type=type(exc).__name__, retry_after=seconds)
            return False

    async def _record_delete(self, entry):
        async with self.lock:
            logs = self.state.setdefault("delete_logs", [])
            logs.append(entry)
            del logs[:-500]
            self._save()

    async def _delete_with_retry(self, client, chat_id, message_id, delay, rule_id):
        errors = []
        attempt, in_flight, status, seconds = 0, False, 'failed', None
        try:
            await self.sleep(max(0, delay))
            for attempt in range(1, 5):
                if attempt > 1:
                    await self.sleep((0.25, 0.75, 1.5)[attempt - 2])
                try:
                    in_flight = True
                    await asyncio.wait_for(client.delete_messages(chat_id, [message_id]), 10)
                    in_flight = False
                    status = 'deleted'
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    in_flight = False
                    reason = type(exc).__name__
                    errors.append(reason)
                    self.logger.warning("个人回复撤回失败 chat=%s message=%s attempt=%s reason=%s",
                                        chat_id, message_id, attempt, reason)
                    seconds = self._wait_seconds(exc)
                    if seconds is not None:
                        account = getattr(client, '_abc1_account_id', '')
                        self._cooldown(account, chat_id, seconds)
                    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
                        status = 'uncertain'
                        break
                    if seconds is not None:
                        break
        except asyncio.CancelledError:
            status = 'uncertain' if in_flight else 'cancelled'
            await self._record_delete({"time": dt.datetime.now(dt.timezone.utc).isoformat(),
                                       "account": str(getattr(client, "_abc1_account_id", "")),
                                       "chat": str(chat_id), "message": int(message_id), "rule": rule_id,
                                       "attempt": attempt, "status": status, "errors": errors + ['CancelledError']})
            self._observe(chat_id, None, 'delete_' + status, rule_id,
                          account_id=getattr(client, '_abc1_account_id', None))
            raise
        await self._record_delete({"time": dt.datetime.now(dt.timezone.utc).isoformat(),
                                   "account": str(getattr(client, "_abc1_account_id", "")),
                                   "chat": str(chat_id), "message": int(message_id),
                                   "rule": rule_id, "attempt": attempt,
                                   "status": status, "errors": errors})
        self._observe(chat_id, None, 'deleted' if status == 'deleted' else 'delete_' + status, rule_id,
                      account_id=getattr(client, '_abc1_account_id', None),
                      error_type=errors[-1] if status != 'deleted' else None, retry_after=seconds)
        return status == 'deleted'

    async def _send_one(self, client, chat_id, source_id, rule, item, sender_id=None, target=None, *, quota_per_chat=True):
        rule_id, account_id = rule['id'], rule['account_id']
        context = dict(account_id=account_id, item_id=item['id'])
        if account_id in self.closed_accounts or not self._current(rule):
            self._observe(chat_id, sender_id, 'config_changed', rule_id, **context)
            return 'config_changed'
        wait = max(self.cooldowns.get((account_id, chat_id), 0),
                   self.cooldowns.get((None, None), 0)) - time.monotonic()
        if wait > 0:
            self._observe(chat_id, sender_id, 'flood_wait', rule_id, retry_after=int(wait) + 1, **context)
            return 'flood_wait'
        if len(self.tasks) >= 256:
            self._observe(chat_id, sender_id, 'queue_full', rule_id, **context)
            return 'queue_full'
        if not await self._source_exists(client, chat_id, source_id, account_id):
            self._observe(chat_id, sender_id, 'source_unavailable', rule_id, **context)
            return 'source_unavailable'
        if not self._current(rule):
            self._observe(chat_id, sender_id, 'config_changed', rule_id, **context)
            return 'config_changed'
        reservation = await self._reserve(rule_id, item["id"], item["daily_limit"],
                                          target, chat_id if quota_per_chat else None)
        if reservation is None:
            self._observe(chat_id, sender_id, 'daily_limit', rule_id, **context)
            return 'daily_limit'
        if account_id in self.closed_accounts or not self._current(rule):
            await self._release(reservation)
            self._observe(chat_id, sender_id, 'config_changed', rule_id, **context)
            return 'config_changed'
        try:
            sent = await asyncio.wait_for(client.send_message(
                chat_id, item["text"], parse_mode=None, link_preview=False,
                reply_to=source_id), 15)
        except asyncio.CancelledError:
            # A cancelled in-flight send may already have reached Telegram.
            self._observe(chat_id, sender_id, 'send_uncertain', rule_id,
                          quota_scope='group' if quota_per_chat else None, **context)
            raise
        except Exception as exc:
            uncertain = isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError))
            if not uncertain:
                await self._release(reservation)
            seconds = self._wait_seconds(exc)
            if seconds is not None:
                self._cooldown(account_id, chat_id, seconds)
            status = ('flood_wait' if seconds is not None else
                      ('send_uncertain' if uncertain else 'send_failed'))
            self._observe(chat_id, sender_id, status, rule_id,
                          error_type=type(exc).__name__, retry_after=seconds,
                          quota_scope='group' if quota_per_chat else None, **context)
            self.logger.warning("个人回复发送失败 chat=%s source=%s reason=%s",
                                chat_id, source_id, type(exc).__name__)
            return status
        self._observe(chat_id, sender_id, 'sent', rule_id,
                      quota_scope='group' if quota_per_chat else None, **context)
        sent_id = getattr(sent, "id", None)
        if sent_id is None:
            reason = "发送成功但 Telegram 未返回消息 ID，无法定位撤回对象"
            self.logger.error("个人回复撤回失败 rule=%s reason=%s", rule_id, reason)
            await self._record_delete({"time": dt.datetime.now(dt.timezone.utc).isoformat(),
                                       "account": str(getattr(client, "_abc1_account_id", "")),
                                       "chat": str(chat_id), "message": None, "rule": rule_id,
                                        "attempt": 0, "status": "failed", "errors": [reason]})
            self._observe(chat_id, sender_id, 'delete_failed', rule_id,
                          error_type='MissingMessageId', **context)
            return 'sent'
        task = asyncio.create_task(self._delete_with_retry(
            client, chat_id, sent_id, item["delete_after"], rule_id))
        self._track(task, account_id=account_id)
        return 'sent'

    @staticmethod
    def _aggregate(statuses):
        """Collapse per-reply outcomes into one archive result.

        ``sent`` only when at least one reply was attempted and every attempt
        succeeded; otherwise the first failing code is kept so the archive shows
        the real reason instead of a permanent ``matched``.
        """
        statuses = [status for status in statuses if status]
        if not statuses:
            return None
        for status in statuses:
            if status != 'sent':
                return status
        return 'sent'

    @staticmethod
    def _sender_is_target(sender, targets):
        """True only when the event sender really is one of the rule targets."""
        if isinstance(targets, str):
            targets = split_targets(targets)
        sender_id = getattr(sender, "id", None)
        username = str(getattr(sender, "username", None) or "").casefold()
        for target in targets or ():
            target = str(target)
            if target.isdigit():
                if sender_id is not None and str(sender_id) == target:
                    return True
            elif username and username == target.lstrip("@").casefold():
                return True
        return False

    @staticmethod
    def _matched_target(sender, sender_id, targets):
        """Return the configured target that produced this event, if any."""
        for target in targets or ():
            target = str(target)
            if target.isdigit():
                if sender_id is not None and str(sender_id) == target:
                    return target
            else:
                username = str(getattr(sender, "username", None) or "").casefold()
                if username and username == target.lstrip("@").casefold():
                    return target
        return None

    async def _target_username(self, client, event, targets):
        """Resolve the matching target's username, never the account's own.

        With several watched people the @ phrase must address the author of the
        triggering message, so the configured target that matches this sender
        wins. When the sender cannot be identified the phrase is skipped rather
        than guessed: @-ing the wrong person is worse than not @-ing at all.
        A single-target rule keeps the old fallback because there is no
        ambiguity.
        """
        if isinstance(targets, str):
            targets = split_targets(targets)
        try:
            sender = await asyncio.wait_for(event.get_sender(), 5)
        except Exception:
            sender = None
        sender_id = getattr(event, 'sender_id', None)
        matched = self._matched_target(sender, sender_id, targets)
        if matched and self._sender_is_target(sender, [matched]):
            username = getattr(sender, "username", None)
            if username:
                return username
        if matched:
            lookup = [matched]
        elif len(targets or ()) == 1:
            lookup = list(targets)
        else:
            self.logger.warning("个人回复附加 @ 跳过：无法确认发言者对应哪个监听目标")
            return None
        for target in lookup:
            try:
                target = str(target)
                entity = await asyncio.wait_for(
                    client.get_entity(int(target) if target.isdigit() else target.lstrip("@")), 5)
                username = getattr(entity, "username", None)
                if username:
                    return username
            except Exception:
                continue
        return None

    async def _handle_rule(self, rule, client, event, chat_id, source_id, target=None):
        """Send every configured reply and return the aggregate outcome."""
        statuses = []
        sender_id = getattr(event, 'sender_id', None)
        for item in rule["replies"]:
            if not self._current(rule):
                statuses.append('config_changed')
                return self._aggregate(statuses)
            statuses.append(await self._send_one(
                client, chat_id, source_id, rule, item, sender_id, target))
        mention = rule["mention"]
        if not mention["enabled"]:
            return self._aggregate(statuses)
        now = dt.datetime.now(BEIJING)
        if not within_windows(now.hour * 60 + now.minute, mention["windows"]):
            return self._aggregate(statuses)
        username = await self._target_username(client, event, rule["user"])
        if not username:
            self.logger.warning("个人回复附加 @ 跳过：目标用户没有可用 username rule=%s", rule["id"])
            self._observe(chat_id, sender_id, 'mention_unavailable', rule['id'],
                          account_id=rule['account_id'])
            return self._aggregate(statuses)
        text = f"@{username} {random.choice(mention['phrases'])}"
        statuses.append(await self._send_one(
            client, chat_id, source_id, rule,
            {**mention, 'id': 'mention', 'text': text}, sender_id, target, quota_per_chat=False))
        return self._aggregate(statuses)

    async def _chat_matches(self, event, rule):
        candidates = identifiers(getattr(event, "chat_id", None))
        # A rule may watch several groups; match against the union of their
        # exact IDs. `chats` is the canonical list (single-group rules keep a
        # one-item list, so the legacy `chat` field always matches too).
        chats = rule.get('chats') or ([rule['chat']] if rule.get('chat') else [])
        target = identifiers("\n".join(chats))
        if candidates & target:
            return True
        # Only fall back to resolving the event's chat entity when at least one
        # watched reference is a username (numeric IDs are exact and cannot
        # fuzzy-match, so skip the network lookup for pure-numeric rules).
        if all(str(item).lstrip('-').isdigit() for item in chats):
            return False
        chat = getattr(event, 'chat', None) or getattr(event, '_chat', None)
        if chat is None:
            chat = await asyncio.wait_for(event.get_chat(), 5)
        if chat is None:
            raise LookupError('chat_unavailable')
        candidates |= identifiers(getattr(chat, "id", None)) | identifiers(getattr(chat, "username", None))
        return bool(candidates & target)

    async def _user_matches(self, event, rule):
        """Return the configured target that authored this event, else None."""
        targets = [str(item) for item in split_targets(rule["user"])]
        sender_id = getattr(event, "sender_id", None)
        # Numeric targets resolve from sender_id only: no entity fetch, no
        # blocking of the sequential dispatcher.
        for target in targets:
            if target.isdigit() and sender_id is not None and str(sender_id) == target:
                return target
        if not any(not target.isdigit() for target in targets):
            return None
        sender = getattr(event, 'sender', None) or getattr(event, '_sender', None)
        if sender is None:
            sender = await asyncio.wait_for(event.get_sender(), 5)
        if sender is None:
            raise LookupError('sender_unavailable')
        sender_id = getattr(sender, "id", None)
        username = str(getattr(sender, "username", None) or "").casefold()
        for target in targets:
            if target.startswith("@"):
                if username and username == target[1:].casefold():
                    return target
            elif target.isdigit() and sender_id is not None and str(sender_id) == target:
                return target
        return None

    async def handle_event(self, account_id, client, event):
        """Handle a NewMessage-shaped event and cancel work on deletions."""
        if account_id in self.closed_accounts:
            return False
        previous = self.last_events.get(account_id, {})
        self.last_events[account_id] = {'last_event': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
                                      'events': previous.get('events', 0) + 1}
        deleted = getattr(event, "deleted_ids", None)
        if deleted is not None:
            chat_id = getattr(event, "chat_id", None)
            for message_id in deleted or ():
                keys = [key for key in self.pending if key[0] == account_id and key[2] == int(message_id)
                        and (chat_id is None or key[1] == chat_id)]
                for key in keys:
                    for task in list(self.pending.get(key, ())):
                        task.cancel()
            return False
        message = getattr(event, "message", None)
        if message is None or getattr(message, "out", False):
            return False
        original = getattr(event, "original_update", None)
        # Edits never trigger replies, but the monitored person's edited text is
        # still archived so the history stays complete.
        is_edit = "edit" in type(original).__name__.lower()
        try:
            rules = validate_reply_rules(self.rules_getter())
        except (ValueError, TypeError) as exc:
            self.logger.error("个人回复配置无效，已停用本轮处理: %s", type(exc).__name__)
            self._observe(getattr(event, "chat_id", None), getattr(event, "sender_id", None),
                          "config_invalid", account_id=account_id)
            return False
        chat_id = getattr(event, "chat_id", None)
        source_id = getattr(message, "id", None)
        if chat_id is None or source_id is None:
            return False
        own = [rule for rule in rules if rule["enabled"] and rule["account_id"] == account_id]
        if not own:
            return False
        sender_id = getattr(event, "sender_id", None)
        key = (account_id, chat_id, int(source_id))
        if key in self.pending:
            return False
        if len(self.tasks) >= 256:
            self._observe(chat_id, sender_id, 'queue_full', account_id=account_id)
            return False
        # No entity/network awaits in Telethon's sequential update dispatcher.
        self._track(asyncio.create_task(
            self._process_event(own, client, event, key, is_edit)), key)
        return False

    async def _process_event(self, own, client, event, key, is_edit=False):
        async with self.workers:
            await self._match_event(own, client, event, key, is_edit)

    async def _is_bot_echo(self, client, account_id, chat_id, message):
        """B-口径：一条消息同时满足「文本含『不足 50』」且「reply_to 指向的消息是
        本账号自己发的（out=True）」时，判定为 bot 伪回执。需实际读取被回复消息
        确认归属，读不到则不判定（宁可多回，不可误排除）。仅影响当前账号当前任务。
        """
        if message is None:
            return False
        text = self._message_text(message)
        if "不足 50" not in text:
            return False
        reply_to = getattr(message, "reply_to", None)
        if reply_to is None:
            return False
        replied = getattr(reply_to, "message", None)
        if replied is None:
            return False
        # Fetch the replied-to message to confirm it was sent by this account.
        try:
            rows = await asyncio.wait_for(
                client.get_messages(chat_id, ids=[replied.id]), 5)
        except Exception:
            return False
        rows = rows if isinstance(rows, (list, tuple)) else []
        for row in rows:
            if row is not None and getattr(row, "id", None) == getattr(replied, "id", None):
                return bool(getattr(row, "out", False))
        return False

    def _exclusion_key(self, account_id, rule_id, target, chat_id):
        return json.dumps((account_id, rule_id, str(target), str(chat_id)), ensure_ascii=False, separators=(',', ':'))

    def _target_excluded_today(self, account_id, rule_id, target, chat_id):
        store = self.state.setdefault("reply_exclusions", {})
        key = self._exclusion_key(account_id, rule_id, target, chat_id)
        row = store.get(key)
        return isinstance(row, dict) and row.get("date") == self._today()

    def _exclude_target_today(self, account_id, rule_id, target, chat_id):
        store = self.state.setdefault("reply_exclusions", {})
        key = self._exclusion_key(account_id, rule_id, target, chat_id)
        store[key] = {"date": self._today(), "target": str(target)}
        self._save()

    def _all_targets_excluded_today(self, account_id, rule, chat_id):
        targets = [str(item) for item in split_targets(rule["user"])]
        if not targets:
            return False
        return all(self._target_excluded_today(account_id, rule["id"], t, chat_id) for t in targets)

    async def _match_event(self, own, client, event, key, is_edit=False):
        account_id, chat_id, source_id = key
        sender_id = getattr(event, 'sender_id', None)
        message = getattr(event, 'message', None)
        for rule in own:
            if not self._current(rule):
                continue
            try:
                chat_matches = await self._chat_matches(event, rule)
            except Exception as exc:
                self._observe(chat_id, sender_id, 'chat_lookup_failed', rule['id'],
                              account_id=account_id, error_type=type(exc).__name__)
                continue
            if not chat_matches:
                # Other groups the account sits in are not part of this feature;
                # logging them would bury the monitored person's messages.
                continue
            try:
                target = await self._user_matches(event, rule)
            except Exception as exc:
                self._observe(chat_id, sender_id, 'user_lookup_failed', rule['id'],
                              account_id=account_id, error_type=type(exc).__name__)
                continue
            if not target:
                continue
            # B-口径 bot 伪回执：命中「不足 50」且 reply_to 本账号自己发的消息。
            # 把该监听对象拉进"当天排除名单"：不触发、不占额度、整天不再回；
            # 若所有监听对象都被排除，则当天任务结束。
            if not is_edit and target and await self._is_bot_echo(client, account_id, chat_id, message):
                self._exclude_target_today(account_id, rule["id"], target, chat_id)
                self._observe(chat_id, sender_id, 'bot_echo_excluded', rule['id'],
                              account_id=account_id, target=target)
                if self._all_targets_excluded_today(account_id, rule, chat_id):
                    self._observe(chat_id, sender_id, 'day_complete_all_excluded', rule['id'],
                                  account_id=account_id)
                continue
            if self._target_excluded_today(account_id, rule["id"], target, chat_id):
                self._observe(chat_id, sender_id, 'target_excluded_today', rule['id'],
                              account_id=account_id, target=target)
                continue
            await self._record_interaction(account_id, chat_id, sender_id, message, rule['id'],
                                           'edited' if is_edit else 'matched',
                                           'edit' if is_edit else 'new', target=target)
            if is_edit:
                return
            self._observe(chat_id, sender_id, "matched", rule['id'], account_id=account_id)
            status = await self._handle_rule(rule, client, event, chat_id, source_id, target)
            if status:
                # Replace the placeholder with the real send outcome so the
                # archive no longer claims a reply that never went out.
                await self._update_interaction_result(
                    account_id, chat_id, source_id, status)

    async def close_account(self, account_id):
        self.closed_accounts.add(account_id)
        tasks = [task for task, account in self.task_accounts.items() if account == account_id]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
