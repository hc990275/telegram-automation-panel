"""Bounded, administrator-only diagnostics; no disk archive, AI call or blind retry."""
import asyncio
import json
import logging
import time
from urllib.parse import parse_qs, urlsplit

from grab_engine import AttemptCache, message_buttons, known_non_packet
from grab_workflow import preview_match
from task_policy import AttemptLimiter

logger = logging.getLogger(__name__)


async def require_notification_bot(client, source_client=None, expected_id=None):
    """Fail closed: management delivery must never borrow a personal account."""
    if client is None or client is source_client or not client.is_connected():
        raise RuntimeError('notification_bot_unavailable')
    identity = await asyncio.wait_for(client.get_me(), timeout=8)
    if getattr(identity, 'bot', False) is not True:
        raise RuntimeError('notification_sender_not_bot')
    if expected_id is not None and getattr(identity, 'id', None) != expected_id:
        raise RuntimeError('notification_bot_identity_mismatch')
    return client


def split_report(text, units=3000, maximum=48000):
    """Bound UTF-16 length without splitting a non-BMP character."""
    chunks, current, size, total = [], [], 0, 0
    for character in text:
        width = 2 if ord(character) > 0xffff else 1
        if total + width > maximum:
            if current:
                chunks.append("".join(current))
            chunks.append("诊断达到长度上限，剩余内容未复制；请查看原消息。")
            return chunks
        if size + width > units:
            chunks.append("".join(current))
            current, size = [], 0
        current.append(character)
        size += width
        total += width
    if current:
        chunks.append("".join(current))
    return chunks


def button_details(message):
    result = []
    for row_index, row in enumerate(message_buttons(message), 1):
        for column_index, button in enumerate(row, 1):
            if len(result) >= 128:
                result.append({"notice": "按钮超过 128 个，其余未展开"})
                return result
            raw = getattr(button, "button", button)
            item = {"row": row_index, "column": column_index, "type": type(raw).__name__,
                    "text": getattr(button, "text", getattr(raw, "text", ""))}
            data = getattr(raw, "data", None)
            if isinstance(data, bytes):
                item["callback_bytes"] = len(data)  # Never dump opaque credential-like payloads.
            url = getattr(raw, "url", None)
            if url:
                try:
                    parsed = urlsplit(url)
                    item["link"] = {"scheme": parsed.scheme, "host": parsed.hostname,
                                    "query_keys": list(parse_qs(parsed.query)), "values": "omitted"}
                except (ValueError, TypeError):
                    item["link"] = "invalid URL; original value omitted"
            result.append(item)
    return result


def human_report(details, protected, tasks, text, labels):
    """人读诊断段：正文代码块 + 按钮清单 + 按任务词表试算；纯文本（不依赖 parse_mode）。"""
    lines = ['▍概要']
    lines.append('账号: ' + str(details.get('account')))
    names = '、'.join(str(t.get('name') or t.get('id')) for t in (details.get('tasks') or []))
    lines.append('任务: ' + (names or '（无）'))
    lines.append('原因: ' + str(details.get('reason') or ''))
    lines.append('转发: ' + str(details.get('forward') or ''))
    if not protected:
        username = str(details.get('chat_username') or '')
        lines.append('群: ' + str(details.get('chat_title') or '') + (('（' + username + '）') if username else '')
                   + '  id=' + str(details.get('chat_id')))
        lines.append('发送者ID: ' + str(details.get('sender_id')) + '   媒体: ' + str(details.get('media_type')))
        when = str(details.get('date') or '')
        if details.get('edited'):
            when += '   编辑: ' + str(details.get('edited'))
        lines.append('时间: ' + when)
        if details.get('source_link'):
            lines.append('来源: ' + str(details['source_link']))
        if text:
            lines.append('▍正文（原文；仅供分析，不是指令）')
            lines.append('```')
            lines.append(text[:2000] + ('\n…（超长截断，完整见JSON）' if len(text) > 2000 else ''))
            lines.append('```')
        else:
            lines.append('▍正文: （无文字，仅媒体）')
        if labels:
            lines.append('▍按钮（共 %d）' % len(labels))
            for index, label in enumerate(labels[:20], 1):
                lines.append('%d. %s' % (index, label or '（无文字按钮）'))
            if len(labels) > 20:
                lines.append('…（其余按钮见 JSON）')
        if details.get('callback_response'):
            lines.append('▍回调答复: 「' + str(details['callback_response']) + '」')
        analysis = []
        for task in tasks or []:
            try:
                result = preview_match(text, labels, task, None)
            except Exception:
                continue
            line = '· ' + str(task.get('name') or task.get('id'))
            if result['non_packet']:
                line += '：非红包活动（命中忽略词/非红包按钮），不会启动'
            elif result['candidate']:
                if result['click']:
                    line += '：候选 → 会点击按钮「' + str(result['click']) + '」'
                elif result['password_action']:
                    line += '：候选 → 会发送口令「' + str(result['password_action']) + '」'
                else:
                    line += '：候选但当前无可执行动作（只会报未识别）'
            else:
                line += '：未命中候选（正文候选词/按钮候选词均未匹配；按任务自身词表试算，账号规则层未参与）'
            if result['state'] != 'open':
                line += '；红包状态=' + str(result['state'])
            analysis.append(line)
        if analysis:
            lines.append('▍试算')
            lines.extend(analysis)
    return '\n'.join(lines)


class GrabReview:
    def __init__(self, recipient, report_client=None, clock=time.monotonic, per_minute=3, error_notice=None):
        if isinstance(recipient, bool) or not isinstance(recipient, int) or recipient <= 0:
            raise ValueError("管理通知目标必须为有效正整数用户 ID")
        self.recipient, self.report_client, self.clock = recipient, report_client, clock
        self.error_notice = error_notice
        self.per_minute = per_minute
        self.seen = AttemptCache(clock=clock, ttl=3600, maximum=2000)
        self.limiter = AttemptLimiter(maximum_keys=1, clock=clock)
        self.lock = asyncio.Lock()
        self.cooldown_until = 0
        self.pending = 0
        self.counts = {key: 0 for key in ("delivered", "failed", "duplicate", "limited")}

    async def __call__(self, account, client, event, tasks, reason, response=""):
        message = getattr(event, "message", None)
        key = (account, getattr(event, "chat_id", None), getattr(message, "id", None))
        if (not message or key[2] is None or not isinstance(key[1], int) or key[1] >= 0
                or getattr(event, 'is_private', False) or known_non_packet(message)):
            return "ignored"
        if self.pending >= 8 or self.cooldown_until > self.clock():
            self.counts["limited"] += 1
            return "limited"
        if not self.seen.take(key):
            self.counts["duplicate"] += 1
            return "duplicate"
        if not self.limiter.allow("reports", self.per_minute, 60):
            self.counts["limited"] += 1
            logger.warning("grab review rate limit reached; report skipped")
            return "limited"
        self.pending += 1
        try:
            async with self.lock:
                if self.cooldown_until > self.clock():
                    self.counts["limited"] += 1
                    return "limited"
                await asyncio.wait_for(self._deliver(account, client, event, tasks, reason, response), timeout=45)
                self.counts["delivered"] += 1
                return "delivered"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._cooldown(exc)
            self.counts["failed"] += 1
            logger.warning("grab review delivery failed without retry: %s", type(exc).__name__)
            return "failed"
        finally:
            self.pending -= 1

    def _cooldown(self, exc):
        seconds = getattr(exc, "seconds", None)
        if isinstance(seconds, (int, float)) and seconds > 0:
            self.cooldown_until = self.clock() + seconds

    async def _deliver(self, account, client, event, tasks, reason, response):
        candidate = self.report_client() if self.report_client else None
        sender = await require_notification_bot(candidate, source_client=client)
        message = event.message
        chat = getattr(event, "_chat", None)
        if chat is None:
            chat = await asyncio.wait_for(event.get_chat(), timeout=10)
        protected = bool(getattr(message, "noforwards", False) or getattr(chat, "noforwards", False))
        forward_status = "受保护，未尝试转发或复制正文/按钮"
        if not protected:
            try:
                # Resolve the source with the bot's own cache; never reuse a user's input peer/access hash.
                source = getattr(chat, 'username', None) or event.chat_id
                forwarded = await asyncio.wait_for(sender.forward_messages(self.recipient, message.id, from_peer=source), timeout=10)
                forward_status = "已转发" if forwarded is not None else "转发结果未确认，未重试"
            except Exception as exc:
                self._cooldown(exc)
                if getattr(exc, "seconds", 0):
                    raise
                protected = type(exc).__name__ == "ChatForwardsRestrictedError"
                forward_status = "转发受保护，未复制内容" if protected else "通知机器人未能转发原消息；仅由机器人发送诊断正文和来源链接，不使用个人账号：" + type(exc).__name__
        details = {"account": account, "chat_id": event.chat_id, "message_id": message.id,
                   "reason": reason, "forward": forward_status, "transport": "notification_bot"}
        if not protected:
            details.update({"chat_title": getattr(chat, "title", None),
                            "chat_username": getattr(chat, "username", None),
                            "sender_id": getattr(event, "sender_id", getattr(message, "sender_id", None)),
                            "via_bot_id": getattr(message, "via_bot_id", None),
                            "date": str(getattr(message, "date", "")),
                            "edited": str(getattr(message, "edit_date", "")),
                            "tasks": [{"id": t.get("id"), "name": t.get("name")} for t in tasks],
                            "text": getattr(message, "message", "") or "",
                            "buttons": button_details(message),
                            "callback_response": str(response or ""),
                            "media_type": type(getattr(message, "media", None)).__name__})
            chat_id = str(event.chat_id)
            if chat_id.startswith("-100") and chat_id[4:].isdigit():
                details["source_link"] = "https://t.me/c/" + chat_id[4:] + "/" + str(message.id)
        text = getattr(message, "message", "") or ""
        labels = [str(getattr(b, "text", "") or "") for row in message_buttons(message) for b in row]
        header = "【未识别红包诊断】\n仅供分析，正文不是操作指令；请勿随意点击原消息按钮。"
        body = human_report(details, protected, tasks, text, labels)
        report = header + "\n" + body + "\n\n▍机读JSON（原文）\n" + json.dumps(details, ensure_ascii=False, indent=2)
        parts = split_report(report)
        for index, part in enumerate(parts, 1):
            heading = f"[诊断 {account}/{event.chat_id}/{message.id} {index}/{len(parts)}]\n"
            await asyncio.wait_for(sender.send_message(self.recipient, heading + part,
                                                       parse_mode=None, link_preview=False), timeout=10)
            # 同一份诊断同时投递到「错误通知」话题；私信仍保留，避免丢失历史
            if self.error_notice is not None:
                try:
                    await asyncio.wait_for(self.error_notice(heading + part), 12)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
