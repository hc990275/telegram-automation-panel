"""Generic task-local packet workflows. No Telegram imports or startup side effects."""
import asyncio
import html
import copy
import hashlib
import json
import logging
import random
import re
import sys
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from execution_log import ExecutionLog
from grab_engine import (GrabEngine, AttemptCache, DEFAULT_BUTTON_WORDS, COMMANDS, button_action,
                         entity_identifiers, identifiers, message_buttons, normalized_label,
                         known_non_packet, non_packet_button)
from quiz_solver import exact_answer, is_verification, error_label, arithmetic_value
from task_policy import words
from workflow_policy import options, WORD_SEEDS, WORD_LAYER_KEYS
from monitor_policy import matching_sources, validate_sources

logger = logging.getLogger(__name__)


def word_layer(opt, key):
    """取某词表的有效值：显式空表=关闭；缺省(None/缺键)=用默认初值。"""
    value = opt.get(key) if isinstance(opt, dict) else None
    return WORD_SEEDS[key] if not isinstance(value, list) else value


def candidate_pair(cfg):
    """单层候选词：显式 body/button 优先（空表=关闭）；旧 candidate_words 迁移为按钮词、正文留空。"""
    if not isinstance(cfg, dict):
        return {}
    out = {}
    if isinstance(cfg.get('candidate_body_words'), list):
        out['candidate_body_words'] = list(cfg['candidate_body_words'])
    if isinstance(cfg.get('candidate_button_words'), list):
        out['candidate_button_words'] = list(cfg['candidate_button_words'])
    legacy = cfg.get('candidate_words')
    if isinstance(legacy, list) and not out:
        out = {'candidate_body_words': [], 'candidate_button_words': list(legacy)}
    return out


def layered_options(task, rule=None):
    """词表取值：任务级优先 → 账号规则（空表=关闭）→ 缺省初值。匹配层不内置业务词。"""
    opt = options(task)
    wf = task.get('workflow') if isinstance(task, dict) and isinstance(task.get('workflow'), dict) else {}
    rule = rule if isinstance(rule, dict) else {}
    for key in WORD_LAYER_KEYS:
        if key in ('candidate_body_words', 'candidate_button_words'):
            continue
        value = wf.get(key)
        if isinstance(value, list) and value:
            opt[key] = list(value)
        else:
            value = rule.get(key)
            opt[key] = list(value) if isinstance(value, list) else None
    wf_cand, rule_cand = candidate_pair(wf), candidate_pair(rule)
    for key in ('candidate_body_words', 'candidate_button_words'):
        if key in wf_cand:
            opt[key] = wf_cand[key]
        elif key in rule_cand:
            opt[key] = rule_cand[key]
        else:
            opt[key] = None
    button_kw = words(task.get('button_keywords')) if isinstance(task, dict) else []
    if not button_kw and isinstance(rule, dict):
        raw = rule.get('button_keywords')
        button_kw = list(raw) if isinstance(raw, list) else (words(raw) if isinstance(raw, str) else [])
    opt['button_keywords'] = button_kw if button_kw is not None else list(DEFAULT_BUTTON_WORDS)
    return opt


def effective_button_keywords(task, opt):
    """按钮领取词：任务级 → 账号规则 → 缺省初值；显式空表=关闭。"""
    value = opt.get('button_keywords') if isinstance(opt, dict) else None
    if isinstance(value, list):
        return value
    return words(task.get('button_keywords'), DEFAULT_BUTTON_WORDS) or list(DEFAULT_BUTTON_WORDS)


def terminal_packet_text(text, words=()):
    """结束状态判定：词表来自配置；空词表不再内置结束词。"""
    text = normalized_label(text)
    return any(normalized_label(word) and normalized_label(word) in text for word in words)


def preparing_packet(message, words=()):
    """准备中判定：无按钮且正文命中配置的准备词。"""
    if message_buttons(message):
        return False
    text = normalized_label(getattr(message, 'message', ''))
    return any(normalized_label(word) and normalized_label(word) in text for word in words)


def select_action(message, task, opt):
    """Pick one allowed action for this message, or None. Pure: no side effects.

    领取词、排除词、非领取按钮词均来自配置（任务级→账号规则→默认初值）。"""
    text = getattr(message, 'message', '') or ''
    keywords = effective_button_keywords(task, opt)
    exclude = word_layer(opt, 'button_exclude_words')
    negbtn = word_layer(opt, 'button_negative_words')
    for row in message_buttons(message):
        for button in row:
            label = normalized_label(getattr(button, 'text', ''))
            if any(normalized_label(word) and normalized_label(word) in label for word in negbtn):
                continue
            if any(normalized_label(word) and normalized_label(word) in label for word in exclude):
                continue
            if not any(normalized_label(word) and normalized_label(word) in label for word in keywords):
                continue
            action = button_action(button)
            if action and opt['allow_' + {'callback': 'callback', 'text': 'text', 'start': 'start'}[action[0]]]:
                return action
    password = re.search(r'口令\s*[:：]\s*([^\r\n]+)', text)
    if opt['allow_password'] and password and 0 < len(password.group(1).strip()) <= 60:
        return ('password', password.group(1).strip())
    return None


def packet_candidate(message, task, opt):
    """候选触发：正文候选词（默认空）→ 按钮候选词 → 领取按钮兜底；词表来自配置，代码不含业务词。"""
    if known_non_packet(message, word_layer(opt, 'negative_words'), word_layer(opt, 'button_negative_words')):
        return False
    text = normalized_label(getattr(message, 'message', '') or '')
    body = [normalized_label(word) for word in word_layer(opt, 'candidate_body_words') if word]
    if any(word in text for word in body):
        return True
    buttons = [normalized_label(word) for word in word_layer(opt, 'candidate_button_words') if word]
    negbtn = word_layer(opt, 'button_negative_words')
    for row in message_buttons(message):
        for button in row:
            label = normalized_label(getattr(button, 'text', ''))
            if any(word and word in label for word in buttons) and not non_packet_button(label, negbtn):
                return True
    # 无说明文字的图片红包：用任务自身匹配到的安全按钮兜底（词表同样来自配置）。
    return select_action(message, task, opt) is not None


def preview_match(text, button_labels, task, rule=None):
    """试算（纯函数，无副作用）：按当前任务+账号配置预测给定正文/按钮是否为候选、
    红包状态、会点击哪个按钮或发送哪条口令。词表取值与真实匹配路径一致。"""
    opt = layered_options(task, rule)
    text = str(text or '')
    labels = [str(x).strip() for x in (button_labels or []) if str(x).strip()][:20]
    if labels:
        class _PreviewCallbackButton:
            pass
        _PreviewCallbackButton.__name__ = 'KeyboardButtonCallback'
        rows = []
        for label in labels:
            btn = _PreviewCallbackButton()
            btn.text, btn.data = label, b'preview'
            rows.append([btn])
    else:
        rows = []
    msg = SimpleNamespace(message=text, buttons=rows, reply_markup=None)
    non_packet = known_non_packet(msg, word_layer(opt, 'negative_words'), word_layer(opt, 'button_negative_words'))
    state = packet_state(msg, opt)
    candidate = packet_candidate(msg, task, opt)
    clicked, password_action = None, None
    keywords = effective_button_keywords(task, opt)
    exclude = word_layer(opt, 'button_exclude_words')
    negbtn = word_layer(opt, 'button_negative_words')
    for row in rows:
        for button in row:
            label = normalized_label(getattr(button, 'text', ''))
            if any(normalized_label(word) and normalized_label(word) in label for word in negbtn):
                continue
            if any(normalized_label(word) and normalized_label(word) in label for word in exclude):
                continue
            if not any(normalized_label(word) and normalized_label(word) in label for word in keywords):
                continue
            action = button_action(button)
            if action and opt['allow_' + {'callback': 'callback', 'text': 'text', 'start': 'start'}[action[0]]]:
                clicked = getattr(button, 'text', '')
                break
        if clicked:
            break
    if clicked is None:
        pw = re.search(r'口令\s*[:：]\s*([^\r\n]+)', text)
        if opt['allow_password'] and pw and 0 < len(pw.group(1).strip()) <= 60:
            password_action = pw.group(1).strip()
    return {'candidate': candidate, 'non_packet': non_packet, 'state': state,
            'click': clicked, 'password_action': password_action}


def trial_conclusion(message, task, opt):
    """执行记录用紧凑试算结论：只存派生分类（是否非红包/候选/正文发现口令），
    不存正文、按钮文本或口令值；供“未识别”条目详情展示，免翻诊断消息。"""
    text = str(getattr(message, 'message', '') or '')
    password = re.search(r'口令\s*[:：]\s*([^\r\n]+)', text)
    return {
        'trial_non_packet': known_non_packet(message, word_layer(opt, 'negative_words'), word_layer(opt, 'button_negative_words')),
        'trial_candidate': packet_candidate(message, task, opt),
        'trial_password': bool(password and 0 < len(password.group(1).strip()) <= 60),
    }


OPTION_MARKER = re.compile(r'^\s*(?:\(([a-zA-Z]|[0-9]{1,2})\)|([a-zA-Z]|[0-9]{1,2})[)、:：]|([a-zA-Z])\.|([0-9]{1,2})\.\s+)\s*')
OPTION_NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)')
OPTION_CIRCLES = '①②③④⑤⑥⑦⑧⑨⑩'


def quiz_options(message):
    """Only ordinary callback options; never export or inspect callback payload content."""
    result = []
    for row in message_buttons(message):
        for button in row:
            action = button_action(button)
            if not action or action[0] != 'callback':continue
            label = getattr(button, 'text', '')
            if not isinstance(label, str) or not label.strip() or len(label) > 200:
                raise ValueError('quiz_options_unsupported')
            if re.fullmatch(r'返回(?:群组|群組|群|首页|首頁|菜单|菜單)?|取消|上一[页頁]|下一[页頁]|换题|換題|重新[出拿]题|领取记录|領取記錄', normalized_label(label)):
                continue
            result.append((label, action))
            if len(result) > 20:raise ValueError('quiz_options_unsupported')
    return result


def quiz_option_parts(label):
    raw = label.strip()
    if raw and raw[0] in OPTION_CIRCLES:
        return str(OPTION_CIRCLES.index(raw[0])+1), normalized_label(raw[1:])
    plain = unicodedata.normalize('NFKC', raw)
    marker = OPTION_MARKER.match(plain)
    if marker:
        return normalized_label(next(item for item in marker.groups() if item)), normalized_label(plain[marker.end():])
    return '', normalized_label(plain)


def quiz_action(message, answer, opt):
    """Pick a unique exact safe option. Ambiguity never authorizes a guess or text fallback."""
    target = normalized_label(answer)
    if not target or not opt['allow_callback']:
        return None
    choice = opt['quiz_format'] == 'choice'
    number = not choice and OPTION_NUMBER.fullmatch(target)
    target_value = Decimal(target) if number else None
    hits = []
    for text, action in quiz_options(message):
        marker, core = quiz_option_parts(text)
        label = normalized_label(text)
        if choice:
            matched = (marker == target) if marker else (label == target)
        else:
            matched = False
            for candidate in (core,) if marker else (label,):
                if candidate == target:
                    matched = True;break
                if number and len(candidate) <= 80 and OPTION_NUMBER.fullmatch(candidate):
                    try:
                        if Decimal(candidate) == target_value:
                            matched = True;break
                    except InvalidOperation:pass
        if matched:hits.append(action)
    return hits[0] if len(hits) == 1 else None


def packet_state(message, opt):
    text = getattr(message, 'message', '') or ''
    norm = normalized_label(text)
    end = word_layer(opt, 'end_words')
    if any(normalized_label(word) and normalized_label(word) in norm for word in end):
        return 'ended'
    lock = word_layer(opt, 'lock_words')
    labels = [normalized_label(getattr(b, 'text', '')) for row in message_buttons(message) for b in row]
    if any(word and word in label for word in [normalized_label(w) for w in lock] for label in labels):
        return 'locked'
    if any(word and word in norm for word in [normalized_label(w) for w in lock]):
        return 'locked'
    if preparing_packet(message, word_layer(opt, 'preparing_words')):
        return 'preparing'
    return 'open'


def outcome(text, opt=None):
    """机器人答复分类：拒绝/失败/结束/锁定词表来自配置（opt 缺省用默认初值）；结构/数字解析保留在代码。"""
    opt = opt if isinstance(opt, dict) else {}
    text = str(text or '')
    norm = normalized_label(text)
    rejected_norm = [normalized_label(word) for word in word_layer(opt, 'rejected_words')]
    if any(word and word in norm for word in rejected_norm):return 'rejected', 0
    if re.search(r'已领取过|已经领取|你已领取|您已领取|already claimed', text, re.I):return 'already', 0
    if any(word and word in norm for word in [normalized_label(w) for w in word_layer(opt, 'end_words')]):return 'ended', 0
    failed_norm = [normalized_label(word) for word in word_layer(opt, 'failed_words')]
    negative = bool(any(word and word in norm for word in failed_norm))
    if not negative and re.search(r'(?:^|[，,；;。\n])[^\w\u3400-\u9fff]*(?:已领取|已領取)\s*[+＋]\s*\d+(?:\.\d+)?', text):return 'confirmed', 0
    if not negative and re.search(r'领取成功|領取成功|抢到红包|已获得|领取到了|領取到了|领到了|領到了|抢到了|搶到了|成功领取|恭喜[^。]{0,20}领取|恭喜.*获得|successfully (?:claimed|received)|you (?:received|won)', text, re.I):return 'confirmed', 0
    if any(word and word in norm for word in [normalized_label(w) for w in word_layer(opt, 'lock_words')]):return 'locked', 0
    if re.search(r'等待|冷却|冷卻|稍后|稍後|间隔|間隔|wait|cooldown|try again in|每.{0,20}(?:秒|s\b|分钟|分鐘).{0,15}(?:领|領|claim)|\d+\s*秒.{0,10}(?:才能|只能).{0,8}(?:领|領)', text, re.I):
        match = re.search(r'(\d+(?:\.\d+)?)\s*(秒|seconds?|secs?|s\b|分钟|分鐘|minutes?|mins?)', text, re.I)
        if match:
            seconds = float(match[1]) * (60 if re.match(r'分|分鐘|min', match[2], re.I) else 1)
            return 'cooldown', max(1, seconds)
    if re.search(r'先.*(?:发言|發言|说话|說話)|请.*(?:发一句|發一句)', text):return 'needs_speak', 0
    if re.search(r'回答正确|回答正確|答对|答對', text):return 'answer_accepted', 0
    if re.search(r'答题|答題|私聊.*(?:题|題)|(?:题目|題目)已(?:私聊|私信)(?:发|發)|answer.*question', text, re.I):return 'needs_quiz', 0
    if re.search(r'操作.*频繁|操作.*頻繁|too many requests|rate limit', text, re.I):return 'throttled', 0
    if re.search(r'稍后|稍後|再试|再試|未到|还没轮到|還沒輪到|繁忙|not yet|try again|busy', text, re.I):return 'retryable', 0
    if negative:return 'retryable', 0
    return 'submitted', 0


def asks_group_claim(text):
    """An acknowledgement alone does not instruct a second claim."""
    return bool(re.search(
        r'(?:^|[，,。！!：:\n；;])\s*(?:请|請)?\s*(?:返回|回到|回)(?:原)?群(?:组|組|聊|里|裡|中)?'
        r'\s*[，,]?\s*(?:继续|繼續|重新|再次|再)?\s*'
        r'(?:(?:领取|領取)(?:红包|紅包)?|[抢搶](?:红包|紅包)|点(?:击)?\s*[「“]?(?:领取|領取|抢|搶)(?:红包|紅包)[」”]?)'
        r'[ \t]*(?:$|[。！!；;\n])', text))


def private_receipt_summary(text):
    """Only export an explicit payout amount, not the surrounding private message."""
    match = re.search(
        r'(?:领取成功|領取成功|成功领取|成功領取|已领取|已領取|已获得|已獲得|(?:抢|搶|领|領)到了?)'
        r'[：:，, \t]*[+＋]?[ \t]*([0-9]{1,18}(?:\.[0-9]{1,8})?)'
        r'(?:[ \t]*([\u3400-\u9fff]{0,5}(?:币|幣|积分|積分)|元|分|点|點|个|個|[A-Z]{2,8}))?(?=$|[\s，,。；;！!、])',
        unicodedata.normalize('NFKC', text))
    if not match:
        return '🧧 领取成功'
    amount, unit = match.groups()
    return f'🧧 领取成功，+{amount}' + (f' {unit}' if unit else '')


def signature(task):
    return json.dumps({k: v for k, v in task.items() if k != 'name'}, sort_keys=True, ensure_ascii=False)


def revision(message):
    buttons = [(type(getattr(b,'button',b)).__name__, getattr(b,'text',''),
                getattr(getattr(b,'button',b),'data',None), getattr(getattr(b,'button',b),'url',None))
               for row in message_buttons(message) for b in row]
    return hashlib.sha256(repr((getattr(message,'message',''),getattr(message,'edit_date',None),buttons)).encode()).digest()


@dataclass
class Job:
    key: tuple
    task: dict
    opt: dict
    client: object
    event: object
    bot: object
    born: float
    config_signature: str
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    private_wake: asyncio.Event = field(default_factory=asyncio.Event)
    state: str = 'received'
    attempts: int = 0
    spoke: bool = False
    sent_message: object = None
    questions: set = field(default_factory=set)
    question_token: tuple = None
    quiz_count: int = 0
    private_state: str = ''
    private_receipt: str = ''
    resume_group_claim: bool = False
    bot_key: tuple = None
    runner: object = None
    refreshed: float = 0
    require_edit: bool = False
    revision: bytes = b''
    answer_requests: int = 0
    answers_applied: int = 0
    spoke_attempt: int = -1
    sent_ids: list = field(default_factory=list)
    children: set = field(default_factory=set)
    quiz_expected: bool = False
    account_name: str = ''
    last_popup: str = ''
    popups: list = field(default_factory=list)  # 仅群内领取弹窗与匹配的群回复
    chat_title: str = ''
    chat_username: str = ''
    result_wake: asyncio.Event = field(default_factory=asyncio.Event)
    result_state: str = ''
    result_text: str = ''
    waiting_result: bool = False
    private_delay: float = 0
    saw_locked: bool = False
    missing_reported: bool = False


class WorkflowEngine(GrabEngine):
    def __init__(self, *args, solve=None, journal=None, forwarder=None, topic_notice=None, monitor_sources=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.solve = solve
        self.forwarder = forwarder
        self.monitor_sources = monitor_sources
        self.topic_notice = topic_notice
        self.journal = journal if journal is not None else ExecutionLog()
        self.jobs, self.accounts, self.pending = {}, {}, {}
        self.bot_locks = OrderedDict()
        self.owners = {}
        self.history_slots = asyncio.Semaphore(1)
        self.quiz_slots = asyncio.Semaphore(2)
        self.completed = AttemptCache(clock=self.clock,ttl=86400,maximum=5000)
        self.closed_accounts = set()
        self.shutting_down = False

    def _field(self, job, key, default=None):
        if key in job.task:return job.task[key]
        return self.snapshot()[1].get(job.key[0], {}).get(key, default)

    def _spawn(self, coro, account=None):
        if self.shutting_down or account in self.closed_accounts:
            coro.close();return None
        if len(self.background) >= 256:
            coro.close();logger.warning('workflow background queue full');return None
        task = asyncio.create_task(coro);self.background.add(task);self.owners[task] = account
        def done(finished):
            self.background.discard(finished);self.owners.pop(finished, None)
            if not finished.cancelled() and finished.exception():logger.warning('workflow background failed: %s', type(finished.exception()).__name__)
        task.add_done_callback(done)
        return task

    def register_account(self, account, client):
        self.closed_accounts.discard(account)
        self.accounts[account] = client
        self._spawn(self._supervise(account), account)

    async def close_account(self, account):
        self.closed_accounts.add(account)
        self.accounts.pop(account, None)
        tasks = [t for t in list(self.background) if self.owners.get(t) == account and t is not asyncio.current_task()]
        for task in tasks:task.cancel()
        if tasks:await asyncio.gather(*tasks, return_exceptions=True)

    async def shutdown(self):
        self.shutting_down = True
        for task in list(self.background):task.cancel()
        if self.background:await asyncio.gather(*list(self.background), return_exceptions=True)
        self.accounts.clear()

    def _live(self, job):
        tasks, rules = self.snapshot()
        current = next((t for t in tasks if t.get('id') == job.task.get('id') and t.get('account_id') == job.key[0]), None)
        connected = not hasattr(job.client, 'is_connected') or job.client.is_connected()
        timed_out = bool(job.opt['max_seconds'] and self.clock()-job.born >= job.opt['max_seconds'])
        return bool(current and connected and not timed_out and self._enabled(current, rules.get(job.key[0], {})) and signature(current) == job.config_signature)

    def _stopped(self,job,notify=True):
        if job.opt['max_seconds'] and self.clock()-job.born >= job.opt['max_seconds']:
            self._record(job,'limit_reached','达到用户配置的最长流程时间')
            if notify:self._notice(job,'limit_reached')
        else:self._record(job,'stopped','任务已关闭、配置变化、休眠或账号断开')

    def _log(self, task, state, event=None, attempt=0, reason='', next_retry=None, details=None):
        message=getattr(event,'message',None)
        metadata={'function':'WorkflowEngine.'+sys._getframe(1).f_code.co_name,'operation':'decision',
                  'event_type':'history' if getattr(event,'_workflow_task_id',None) else 'edited' if getattr(message,'edit_date',None) else 'new',
                  'task_enabled':task.get('enabled',True) is True,'parameters':{'attempt':attempt}}
        if message:
            try:metadata['packet_state']=packet_state(message,options(task))
            except ValueError:metadata['packet_state']='unknown'
            metadata['parameters']['button_count']=sum(len(row) for row in message_buttons(message))
        if details:
            metadata['parameters'].update(details.get('parameters',{}))
            metadata.update({key:value for key,value in details.items() if key!='parameters'})
        self.journal.add(task, state, chat=getattr(event, 'chat_id', None), message=getattr(message,'id',None),
                         attempt=attempt, reason=reason, next_retry=next_retry,details=metadata)

    def _record(self, job, state, reason='', next_retry=None, details=None):
        opt=job.opt
        metadata={'function':'WorkflowEngine.'+sys._getframe(1).f_code.co_name,'mode':opt['mode'],
                  'wait_unlock':opt['wait_unlock'],'listen_private':opt['listen_private'],'quiz_enabled':opt['quiz_enabled'],
                  'parameters':{'retry_interval':opt['retry_interval'],'max_attempts':opt['max_attempts'],'max_seconds':opt['max_seconds']}}
        if next_retry is not None:
            metadata.update(operation='wait',next_action='retry_claim' if opt['mode']=='continuous' else 'inspect')
            metadata['parameters']['wait_seconds']=next_retry
        if details:
            metadata['parameters'].update(details.get('parameters',{}))
            metadata.update({key:value for key,value in details.items() if key!='parameters'})
        job.state = state;self._log(job.task,state,job.event,job.attempts,reason,next_retry,details=metadata)

    def _update_job(self, job, event):
        changed = revision(event.message)
        if changed != job.revision and packet_state(event.message,job.opt) == 'open':job.require_edit=False
        if changed!=job.revision:
            self._log(job.task,'message_updated',event,job.attempts,'原消息/按钮更新，重新判定是否结束或可领取',
                      details={'operation':'classify','parameters':{'message_id':job.key[2]}})
        job.revision = changed;job.event = event;job.wake.set()

    def _report(self, task, account, client, event, reason, error=False, response=''):
        opt = options(task)
        if self.review and opt['notify_error' if error else 'notify_unknown']:
            self._spawn(self._send_report(task,account,client,event,reason,response),account)

    async def _send_report(self,task,account,client,event,reason,response=''):
        try:
            if packet_state(event.message,options(task)) in ('ended','preparing'):
                self._log(task,'diagnostic_ignored',event,reason='投递前重新判定为准备/结束状态，不发送未识别误报',
                          details={'operation':'classify','result':'ignored'});return
            result=await self.review(account,client,event,[task],reason,response)
            status=result if result in ('delivered','failed','limited','duplicate','ignored') else 'unconfirmed'
            self._log(task,'diagnostic_'+status,event,reason='管理诊断投递状态：'+status,
                      details={'api':'GrabReview.__call__','operation':'notification','result':status})
        except asyncio.CancelledError:raise
        except Exception as exc:self._log(task,'diagnostic_failed',event,reason='管理诊断异常：'+type(exc).__name__)

    def _notice_links(self, job):
        """返回 (t.me群链接, tg群链接, t.me红包链接, tg红包链接)，没有的为 None。
        t.me 链接：有 username 用 t.me/@u，-100 超群用 t.me/c/<id>；
        tg 链接：tg://openmessage 指向群或具体消息（客户端可直达）。"""
        chat = str(job.key[1])
        msg = str(job.key[2])
        pos = chat.lstrip('-')
        group_tg = 'tg://openmessage?chat_id=' + pos
        packet_tg = group_tg + '&message_id=' + msg
        username = getattr(job, 'chat_username', '') or ''
        if username:
            base = 'https://t.me/' + username.strip().lstrip('@')
            return base, group_tg, base + '/' + msg, packet_tg
        if chat.startswith('-100') and chat[4:].isdigit():
            base = 'https://t.me/c/' + chat[4:]
            return base, group_tg, base + '/' + msg, packet_tg
        # 私密群：无 t.me 链接，只有 tg://
        return None, group_tg, None, packet_tg

    def _source_link(self, chat_id, message_id):
        chat = str(chat_id)
        if chat.startswith("-100") and chat[4:].isdigit():
            return f"https://t.me/c/{chat[4:]}/{message_id}"
        return None

    @staticmethod
    def _add_popup(job, text):
        """保留最近 4 条领取弹窗或群回复，供通知展示。"""
        text = str(text or '').strip()
        if not text:
            return
        text = text[:200]
        if job.popups and job.popups[-1] == text:
            return
        job.popups.append(text)
        del job.popups[:-4]
        job.last_popup = text

    def _notice(self, job, state):
        if state == 'confirmed':
            flag = 'notify_success'
        elif state == 'already':
            flag = 'notify_already'
        elif state == 'ended':
            flag = 'notify_end'
        else:
            flag = 'notify_error'
        if not job.opt.get(flag, False):
            return
        task = job.task or {}
        account = getattr(job, 'account_name', '') or job.key[0]
        mode = '持续/秒抢' if job.opt.get('mode') == 'continuous' else '单次'
        popup = getattr(job, 'last_popup', '') or ''
        group_http, group_tg, packet_http, packet_tg = self._notice_links(job)
        group_name = job.chat_title or (job.chat_username and ('@' + job.chat_username)) or str(job.key[1])
        def _a(url, text):
            return f"<a href=\"{html.escape(url, quote=True)}\">{html.escape(text)}</a>"
        # 直达只保留可点击文字：公开群用 t.me，私密群用 tg://；不再显示“直达1/直达2”文字
        if group_http:
            group_direct = _a(group_http, group_name)
            packet_direct = _a(packet_http, '红包')
        else:
            group_direct = _a(group_tg, group_name)
            packet_direct = _a(packet_tg, '红包')
        lines = [
            f"任务：{html.escape(str(task.get('name') or task.get('id')))} ({html.escape(str(task.get('id')))})",
            f"账号：{html.escape(str(account))}",
            f"群组直达：{group_direct}",
            f"红包直达：{packet_direct}",
        ]
        lines.append(f"状态：{html.escape(str(state))}")
        lines.append(f"类型：{html.escape(mode)}")
        lines.append(f"尝试：{job.attempts} 次")
        popups = list(getattr(job, 'popups', []) or [])
        if popup and (not popups or popups[-1] != popup):
            popups.append(popup)
        for item in popups:
            lines.append(f"弹窗：{html.escape(str(item)[:200])}")
        if state == 'confirmed' and getattr(job, 'private_receipt', ''):
            lines.append(f"机器人回复：{html.escape(job.private_receipt)}")
        elif state == 'private_timeout' and getattr(job, 'private_state', '') == 'answer_accepted':
            lines.append('机器人回复：已答对，未收到到账回执')
        self._spawn(self._send_notice(job, "\n".join(lines), parse_mode='html'), job.key[0])

    async def _send_notice(self,job,text,parse_mode=None):
        try:
            if getattr(self, 'topic_notice', None):
                await asyncio.wait_for(self.topic_notice(text), 12)
            else:
                await asyncio.wait_for(self.notify(text, parse_mode=parse_mode),10)
            self._log(job.task,'notice_submitted',job.event,job.attempts,reason='管理通知请求已完成，不代表用户已读')
        except asyncio.CancelledError:raise
        except Exception as exc:self._log(job.task,'notice_failed',job.event,job.attempts,reason='管理通知失败：'+type(exc).__name__)

    async def handle(self, account, client, event, account_name=None):
        try:
            if self.shutting_down or account in self.closed_accounts:return 'stopped'
            deleted = getattr(event, 'deleted_ids', None)
            if deleted is not None:
                for key, job in list(self.jobs.items()):
                    if key[0] == account and key[1] == getattr(event, 'chat_id', None) and key[2] in deleted:
                        self._record(job, 'ended', '原红包消息已删除');self._notice(job,'ended');job.runner.cancel()
                return 'deleted'
            message = getattr(event, 'message', None)
            if not message:return 'ignored'
            text = getattr(message, 'message', '') or ''
            if account == 'acc_admin_primary' and text.strip() in COMMANDS:
                await self.command(account, event);return 'command'
            if getattr(event, 'out', False) or getattr(message, 'out', False):return 'ignored'
            if getattr(event, 'is_private', False):return await self._private(account, client, event)
            key = (account, getattr(event, 'chat_id', None), getattr(message, 'id', None))
            if key[1] is None or key[2] is None:return 'ignored'
            if self.completed.entries.get(key,0)>self.clock():return 'duplicate'
            existing = self.jobs.get(key)
            if existing:
                if getattr(event, '_workflow_task_id', existing.task.get('id')) != existing.task.get('id'):return 'duplicate'
                self._update_job(existing,event)
                if known_non_packet(event.message, word_layer(existing.opt, 'negative_words'), word_layer(existing.opt, 'button_negative_words')):
                    self._record(existing,'stopped','原消息已改为明确的非红包活动，停止跟踪，不点击或上报',
                                 details={'operation':'cancel','result':'not_submitted','next_action':'none'})
                    existing.private_wake.set();existing.runner.cancel();return 'ignored'
                if packet_state(event.message,existing.opt)=='ended':
                    self._record(existing,'ended','原消息已明确领完/抢光/过期；停止本红包，不再点击或答题',
                                 details={'operation':'cancel','next_action':'stop','result':'ended'})
                    self._notice(existing,'ended');existing.private_wake.set();existing.runner.cancel()
                return 'updated'
            tasks, rules = self.snapshot()
            tasks = [t for t in tasks if t.get('type') == 'grab' and t.get('account_id') == account]
            only_task = getattr(event, '_workflow_task_id', None)
            if only_task:tasks = [t for t in tasks if t.get('id') == only_task]
            sources = self.monitor_sources() if self.monitor_sources else None
            if sources is not None:
                try:sources = validate_sources(sources)
                except ValueError:sources = []
            if not tasks and not sources:return 'ignored'
            if not message_buttons(message):
                # 预过滤：无按钮且正文不含任何候选触发词（任务级→账号规则→缺省初值）时直接忽略，不消耗网络调用。
                triggers = [normalized_label(word) for key in ('candidate_body_words', 'candidate_button_words')
                            for word in WORD_SEEDS[key]]
                for t in tasks:
                    try:opt_t = layered_options(t, rules.get(account, {}))
                    except ValueError:continue
                    triggers.extend(word for key in ('candidate_body_words', 'candidate_button_words')
                                    for word in (word_layer(opt_t, key) or []) if word)
                norm_text = normalized_label(text)
                if not any(word and word in norm_text for word in triggers):return 'ignored'
            chat_entity = getattr(event, '_chat', None)
            chat_ids = identifiers(key[1]) | entity_identifiers(chat_entity)
            sender = getattr(event, '_sender', None)
            via = getattr(message, 'via_bot_id', None)
            # 并发解析实体：聊天/发送者/via 机器人互不依赖，避免串行网络往返拖慢点击
            need_chat = not (any(identifiers(t.get('target_chat')) & chat_ids for t in tasks)
                             or matching_sources(sources or [], chat_ids))
            if sources and not matching_sources(sources, chat_ids):
                need_chat = True
            need_sender = sender is None
            # via 只在任务按“用户名”限定发包 Bot 时才需要联网拿 username；
            # 纯数字 ID 或未限定 Bot 时用自带 id 即可，省一次网络往返。
            via_username_needed = bool(via) and any(
                re.search(r'[A-Za-z]', str(value)) for value in
                [t.get('target_bot') or '' for t in tasks] +
                [bot for row in matching_sources(sources or [], chat_ids) for bot in row['bots']] +
                [bot for row in (sources or []) if need_chat and isinstance(row, dict)
                 for bot in row.get('bots', []) if isinstance(row.get('bots'), list)])
            fetches = []
            if need_chat:
                fetches.append(('chat', asyncio.wait_for(event.get_chat(), 8)))
            if need_sender:
                fetches.append(('sender', asyncio.wait_for(event.get_sender(), 8)))
            if via_username_needed:
                fetches.append(('via', asyncio.wait_for(client.get_entity(via), 8)))
            resolved = {}
            if fetches:
                results = await asyncio.gather(*(coro for _, coro in fetches), return_exceptions=True)
                for (name, _), value in zip(fetches, results):
                    if not isinstance(value, BaseException):
                        resolved[name] = value
            if need_chat and 'chat' in resolved:
                chat_entity = resolved['chat']
                chat_ids |= entity_identifiers(chat_entity)
            matched = [t for t in tasks if identifiers(t.get('target_chat')) & chat_ids]
            if not matched and not matching_sources(sources or [], chat_ids):return 'ignored'
            if need_sender:
                sender = resolved.get('sender')
            source_bot = sender
            sender_ids = entity_identifiers(sender)
            if via:
                via_entity = resolved.get('via') or SimpleNamespace(id=via, bot=True)
                source_bot = via_entity
                sender_ids |= identifiers(via)
                sender_ids |= entity_identifiers(via_entity)
            for job in list(self.jobs.values()):
                if not getattr(job, 'waiting_result', False):continue
                if job.key[0] != account or job.key[1] != key[1] or job.key[2] == key[2]:continue
                if not (sender_ids & entity_identifiers(job.bot)):continue
                result_state, delay = outcome(text, job.opt)
                if result_state not in ('confirmed', 'already', 'rejected', 'answer_accepted', 'ended', 'locked'):
                    continue
                job.result_state = result_state
                job.result_text = text
                if result_state == 'answer_accepted':
                    job.resume_group_claim = asks_group_claim(text)
                self._add_popup(job, text)
                job.private_delay = delay
                job.result_wake.set()
                self._log(job.task, 'group_result', event, job.attempts,
                          '同群机器人回复已归类：'+result_state+'；不保存正文',
                          details={'operation':'classify','result':result_state,
                                   'parameters':{'peer_id':job.key[1],'message_id':key[2],'wait_seconds':delay}})
                return 'group_result'
            candidate = None
            # 分析只接受本群任务明确设置的监控机器人；未设置来源不表示监控全群。
            # inline 消息的按钮归 via Bot，不能因发送者恰好匹配而放行其他 via Bot。
            button_source_ids = entity_identifiers(source_bot)
            analysis_tasks = [t for t in matched if getattr(source_bot, 'bot', False)
                              and identifiers(t.get('target_bot')) & button_source_ids]
            if sources is not None:
                pairs = matching_sources(sources, chat_ids, button_source_ids) if getattr(source_bot, 'bot', False) else []
                # Standalone monitoring must not require or create an executable grab task.
                analysis_tasks = analysis_tasks if pairs else []
                if pairs and not analysis_tasks:
                    analysis_tasks = [{'id': 'monitor-only', 'type': 'grab', 'account_id': account,
                                       'name': '管理员监控来源', 'target_chat': pairs[0]['chat'],
                                       'target_bot': ','.join(pairs[0]['bots']), 'button_keywords': []}]
            if self.forwarder is not None and self.forwarder.enabled() and analysis_tasks and message_buttons(message):
                self._spawn(self.forwarder.forward(account, key[1], message, analysis_tasks, rules.get(account, {})), account)
            for task in matched:
                allowed = identifiers(task.get('target_bot'))
                if not (allowed & sender_ids if allowed else getattr(source_bot, 'bot', False)):
                    self._log(task,'source_filtered',event,reason='群已匹配，但机器人来源未匹配；不执行或转发');continue
                try:opt = layered_options(task, rules.get(account, {}))
                except ValueError:
                    self._log(task,'invalid_flow',event,reason='流程配置无效，请编辑任务后重新保存');continue
                if not packet_candidate(message,task,opt):continue
                filters = words(task.get('message_keywords'))
                text_ok = not filters or any(word.casefold() in text.casefold() for word in filters)
                message_state=packet_state(message,opt)
                if not self._enabled(task, rules.get(account, {})):
                    # Off/sleeping: record only messages that would have been claimable, not every button message.
                    if text_ok and message_state not in ('ended','preparing') and select_action(message,task,opt):
                        self._log(task,'disabled',event,reason='任务已停用或当前处于休眠时段；本条本可领取，未执行',
                                  details={'operation':'decision','result':'not_submitted','request_submitted':False,'next_action':'none'})
                    continue
                self._log(task, 'received', event, reason='收到配置范围内的机器人消息')
                if message_state=='preparing':
                    self._log(task,'preparing',event,reason='机器人正在准备红包；暂无领取动作，等待真正红包，不报警或发言',
                              details={'operation':'classify','result':'not_submitted','request_submitted':False,'next_action':'none'});continue
                if message_state == 'ended':
                    self._log(task,'ended',event,reason='消息已明确领完/抢光/过期，不把获奖名单当作本账号领取成功',
                              details={'operation':'classify','result':'ended','request_submitted':False,'next_action':'stop'})
                    self.completed.take(key);return 'ended'
                if not text_ok:
                    self._log(task, 'filtered', event, reason='消息正文/图片说明未匹配特征词；按钮文字不算正文')
                    candidate = (task, '消息正文特征词未匹配，未执行领取');continue
                if message_state == 'locked' and not opt['wait_unlock']:
                    self._log(task, 'locked_skipped', event, reason='尚未解锁；任务未选择等待解锁');continue
                if len(self.jobs) >= 64:
                    self._log(task, 'queue_full', event, reason='活动流程已达上限');return 'queue_full'
                if not self.attempts.take(key):return 'duplicate'
                job = Job(key, copy.deepcopy(task), opt, client, event, source_bot, self.clock(), signature(task))
                job.account_name = account_name or account
                if chat_entity is not None:
                    job.chat_title = str(getattr(chat_entity, 'title', '') or '')
                    job.chat_username = str(getattr(chat_entity, 'username', '') or '')
                job.revision = revision(message)
                self.jobs[key] = job;job.runner = self._spawn(self._run(job), account)
                if job.runner is None:
                    self.jobs.pop(key, None);self._log(task,'queue_full',event,reason='后台任务达到上限，未启动领取');return 'queue_full'
                return 'scheduled'
            if candidate:self._report(candidate[0], account, client, event, candidate[1])
            return 'ignored'
        except asyncio.CancelledError:raise
        except Exception as exc:
            logger.warning('workflow event failed: %s', type(exc).__name__)
            return 'error'

    async def _pause(self, job, seconds):
        until = self.clock() + seconds
        while self.clock() < until:
            if not self._live(job):raise asyncio.CancelledError()
            if packet_state(job.event.message, job.opt) == 'ended':return
            job.wake.clear()
            try:await asyncio.wait_for(job.wake.wait(), min(1, until-self.clock()))
            except asyncio.TimeoutError:pass

    async def _refresh(self, job, force=False):
        if not hasattr(job.client,'get_messages'):return False
        if not force and self.clock()-job.refreshed<10:return True
        job.refreshed = self.clock()
        metadata={'api':'TelegramClient.get_messages','operation':'read',
                  'parameters':{'peer_id':job.key[1],'message_id':job.key[2],'timeout_seconds':10}}
        try:message = await asyncio.wait_for(job.client.get_messages(job.key[1], ids=job.key[2]), 10)
        except Exception as exc:
            self._log(job.task,'operation_error',job.event,job.attempts,'回读红包消息失败；不猜测旧按钮是否仍有效',
                      details={**metadata,'error_type':type(exc).__name__,'result':'uncertain'})
            raise
        if message is None:
            self._record(job, 'ended', '原消息已删除');self._notice(job,'ended');raise asyncio.CancelledError()
        updated = SimpleNamespace(message=message, chat_id=job.key[1], input_chat=getattr(job.event, 'input_chat', None),
                                  _chat=getattr(job.event, '_chat', None), get_chat=job.event.get_chat,
                                  get_sender=job.event.get_sender)
        self._update_job(job,updated)
        self._log(job.task,'message_refreshed',updated,job.attempts,'已回读原红包消息，并重新判定状态',
                  details=metadata)
        return True

    def _action(self, job):
        return select_action(job.event.message, job.task, job.opt)

    async def _speak(self, job):
        if not self._live(job):raise asyncio.CancelledError()
        if packet_state(job.event.message,job.opt) in ('ended','preparing'):return
        if len(job.sent_ids)>=1000:
            self._record(job,'prespeak_limit','前置发言达到客户端安全上限，停止该流程');raise ValueError('prespeak_capacity')
        choices = words(self._field(job, 'trigger_words'), ['1'])
        if not choices:raise ValueError('empty_prespeak_pool')
        word = choices[job.attempts % len(choices)] if job.opt['prespeak_mode'] == 'sequential' else random.choice(choices)
        kwargs = {'parse_mode': None}
        if job.opt['reply_mode'] == 'reply':kwargs['reply_to'] = job.key[2]
        info={'api':'TelegramClient.send_message','operation':'submit','result':'requesting',
              'parameters':{'peer_id':job.key[1],'text_length':len(word),'timeout_seconds':15}}
        if 'reply_to'in kwargs:info['parameters']['reply_to']=kwargs['reply_to']
        self._log(job.task,'prespeak_request',job.event,job.attempts,'提交前置发言；只记录目的和长度，不保存发言正文',details=info)
        try:sent = await asyncio.wait_for(job.client.send_message(job.key[1], word, **kwargs), 15)
        except Exception as exc:
            self._log(job.task,'operation_error',job.event,job.attempts,'前置发言请求失败或结果不确定，不自动重放',
                      details={**info,'error_type':type(exc).__name__,'result':'uncertain'})
            raise
        job.spoke = True;job.spoke_attempt=job.attempts;job.sent_message = sent
        if sent.id not in job.sent_ids:job.sent_ids.append(sent.id)
        self._record(job,'prespoke','前置发言发送接口已返回；不代表领取成功',details={**info,'result':'rpc_returned','request_submitted':True,'parameters':{'peer_id':job.key[1],'message_id':sent.id}})
        if self._field(job, 'enable_auto_delete', False) and job.opt['retract_timing'] == 'delay':
            self._spawn(self._delete_sent(job,[sent.id]),job.key[0])
        if job.opt['prespeak_delay']:await self._pause(job, job.opt['prespeak_delay'])

    def _lock(self, key):
        if key not in self.bot_locks:
            active = {j.bot_key for j in self.jobs.values()}
            if len(self.bot_locks) >= 256:
                stale = next((k for k in self.bot_locks if k not in active), None)
                if stale is None:raise ValueError('bot_lock_capacity')
                del self.bot_locks[stale]
            self.bot_locks[key] = asyncio.Lock()
        return self.bot_locks[key]

    async def _resolve_bot(self, job, action):
        bot = job.bot
        if action[0] == 'start':
            bot = await asyncio.wait_for(job.client.get_entity(action[1]), 8)
            allowed = identifiers(job.task.get('target_bot'))
            if not getattr(bot, 'bot', False) or (allowed and not entity_identifiers(bot) & allowed):raise ValueError('start_bot_not_allowed')
        if job.opt['quiz_bot']:
            target = job.opt['quiz_bot']
            target = int(target) if target.isdigit() else target.lstrip('@')
            bot = await asyncio.wait_for(job.client.get_entity(target), 8)
            if not getattr(bot, 'bot', False):raise ValueError('quiz_target_not_bot')
        if not getattr(bot, 'id', None):raise ValueError('bot_identity_missing')
        job.bot_key = (job.key[0], bot.id)

    async def _submit(self, job, action):
        if not self._live(job):raise asyncio.CancelledError()
        if known_non_packet(job.event.message, word_layer(job.opt, 'negative_words'), word_layer(job.opt, 'button_negative_words')):return 'non_packet',0
        packet = packet_state(job.event.message,job.opt)
        if packet != 'open':return packet,0
        if self._action(job)!=action:return 'action_changed',0
        if action[0] == 'callback':
            peer = getattr(job.event, 'input_chat', None) or await asyncio.wait_for(job.client.get_input_entity(job.key[1]), 8)
            if not self._live(job):raise asyncio.CancelledError()
            if known_non_packet(job.event.message, word_layer(job.opt, 'negative_words'), word_layer(job.opt, 'button_negative_words')):return 'non_packet',0
            if self._action(job)!=action:return 'action_changed',0
            metadata={'api':'GetBotCallbackAnswerRequest','operation':'submit','action':'callback','result':'requesting',
                      'parameters':{'peer_id':job.key[1],'message_id':job.key[2],'data_bytes':len(action[1]),'timeout_seconds':15}}
            job.attempts += 1;self._record(job,'attempting',f'第 {job.attempts} 次领取：提交回调按钮，不同时发送其他领取动作',details=metadata)
            try:result = await asyncio.wait_for(job.client(self.callback_factory(peer=peer, msg_id=job.key[2], data=action[1])), 15)
            except Exception as exc:
                self._log(job.task,'operation_error',job.event,job.attempts,'领取回调请求未正常返回，不宣称已领到',
                          details={**metadata,'error_type':type(exc).__name__,'result':'uncertain'})
                raise
            response = getattr(result, 'message', '') or ''
            poll_attempts = getattr(self, 'callback_poll_attempts',
                                    job.opt.get('callback_poll_attempts', 4))
            poll_interval = getattr(self, 'callback_poll_interval',
                                    job.opt.get('callback_poll_interval', 0.2))
            if not response:
                for _ in range(max(0, int(poll_attempts))):
                    await asyncio.sleep(max(0.02, float(poll_interval)))
                    retry = await asyncio.wait_for(job.client(self.callback_factory(
                        peer=peer, msg_id=job.key[2], data=action[1])), 5)
                    response = getattr(retry, 'message', '') or ''
                    if response:
                        break
            self._add_popup(job, response)
            state, delay = outcome(response, job.opt)
            if state == 'answer_accepted':
                job.resume_group_claim = job.resume_group_claim or asks_group_claim(response)
            if state == 'submitted' and any(normalized_label(word) == normalized_label(response) for word in job.opt['success_words']):state = 'confirmed'
            if state == 'submitted' and any(normalized_label(word) in normalized_label(response) for word in job.opt['retry_words']):state = 'retryable'
            self._log(job.task,'callback_result',job.event,job.attempts,'回调接口已返回；业务结果分类：'+state,
                      details={**metadata,'result':state,'request_submitted':True,'parameters':{'wait_seconds':delay}})
            return state, delay
        metadata={'api':'TelegramClient.send_message','operation':'submit','action':action[0],'result':'requesting',
                  'parameters':{'peer_id':job.bot_key[1] if action[0]=='start' else job.key[1],
                                'text_length':len('/start '+action[2]) if action[0]=='start' else len(action[1]),'timeout_seconds':15}}
        if job.opt['reply_mode']=='reply' and action[0]!='start':metadata['parameters']['reply_to']=job.key[2]
        job.attempts += 1;self._record(job,'attempting',f'第 {job.attempts} 次领取：发送选定的文字/start/口令，不保存正文',details=metadata)
        try:
            if action[0] == 'start':await asyncio.wait_for(job.client.send_message(action[1], '/start '+action[2], parse_mode=None), 15)
            else:
                kwargs = {'parse_mode': None}
                if job.opt['reply_mode'] == 'reply':kwargs['reply_to'] = job.key[2]
                await asyncio.wait_for(job.client.send_message(job.key[1], action[1], **kwargs), 15)
        except Exception as exc:
            self._log(job.task,'operation_error',job.event,job.attempts,'文字/start/口令发送未正常返回，结果不确定',
                      details={**metadata,'error_type':type(exc).__name__,'result':'uncertain'})
            raise
        self._log(job.task,'send_result',job.event,job.attempts,'发送接口已返回，尚未确认是否领取成功',details={**metadata,'result':'submitted','request_submitted':True})
        return 'submitted', 0

    async def _wait_result(self, job, seconds=None):
        """Wait for the bot's group reply when the callback answer carried no result."""
        seconds = getattr(self, 'result_wait_seconds', 12) if seconds is None else seconds
        if seconds <= 0:
            return 'submitted'
        job.waiting_result = True
        job.result_wake.clear()
        end = self.clock() + seconds
        try:
            while self.clock() < end:
                if not self._live(job):return 'stopped'
                if job.result_wake.is_set():return job.result_state
                try:await asyncio.wait_for(job.result_wake.wait(), min(1, end-self.clock()))
                except asyncio.TimeoutError:pass
            return 'submitted'
        finally:
            job.waiting_result = False

    async def _wait_private(self, job):
        self.pending[job.bot_key] = job;self._record(job, 'waiting_private', '仅等待关联机器人结果/普通题；不转交题目')
        end = self.clock() + job.opt['quiz_timeout']
        try:
            while self.clock() < end:
                if not self._live(job):raise asyncio.CancelledError()
                if known_non_packet(job.event.message, word_layer(job.opt, 'negative_words'), word_layer(job.opt, 'button_negative_words')):return 'non_packet'
                if packet_state(job.event.message, job.opt) == 'ended':return 'ended'
                job.private_wake.clear()
                if job.private_state in ('confirmed', 'already', 'ended', 'rejected', 'quiz_failed','locked','retryable','needs_speak','cooldown','throttled'):
                    return job.private_state
                if job.private_state == 'answer_accepted' and job.resume_group_claim:
                    return job.private_state
                try:await asyncio.wait_for(job.private_wake.wait(), min(1, end-self.clock()))
                except asyncio.TimeoutError:pass
            return 'private_timeout'
        finally:
            if self.pending.get(job.bot_key) is job:self.pending.pop(job.bot_key, None)

    async def _run(self, job):
        try:
            self._record(job, 'started', '任务流程已建立；每个账号/红包只有一个流程')
            if known_non_packet(job.event.message, word_layer(job.opt, 'negative_words'), word_layer(job.opt, 'button_negative_words')):
                self._record(job,'stopped','消息已变为明确的非红包活动，不执行或上报');return
            if self._field(job, 'enable_pre_speak', False) and job.opt['prespeak_timing'] == 'arrival':await self._speak(job)
            while self._live(job):
                if job.opt['max_seconds'] and self.clock()-job.born >= job.opt['max_seconds']:
                    self._record(job, 'limit_reached', '达到用户配置的最长尝试时间');self._notice(job, 'limit_reached');return
                await self._refresh(job)
                if known_non_packet(job.event.message, word_layer(job.opt, 'negative_words'), word_layer(job.opt, 'button_negative_words')):
                    self._record(job,'stopped','原消息已变为明确的非红包活动，不执行或上报');return
                packet = packet_state(job.event.message, job.opt)
                if packet == 'ended':self._record(job, 'ended', '红包已领完/过期');self._notice(job, 'ended');return
                if packet=='preparing':
                    if job.state!='preparing':self._record(job,'preparing','原消息正在准备，暂停动作；等待真实红包/按钮更新',details={'operation':'wait','result':'not_submitted','next_action':'wait_edit'})
                    await self._pause(job,1);continue
                if job.require_edit:
                    await self._pause(job, 1);continue
                if packet == 'locked':
                    job.saw_locked=True
                    if not job.opt['wait_unlock']:self._record(job, 'locked_skipped', '不代替发起人解锁');return
                    if job.state != 'waiting_unlock':self._record(job, 'waiting_unlock', '等待原消息变为可领取；不会点击解锁按钮')
                    await self._pause(job, 1);continue
                if job.opt['max_attempts'] and job.attempts >= job.opt['max_attempts']:
                    self._record(job, 'limit_reached', '达到用户配置的尝试次数');self._notice(job, 'limit_reached');return
                action = self._action(job)
                if not action:
                    if job.opt['mode']=='continuous' and (job.attempts>0 or job.saw_locked):
                        if job.state!='waiting_button':self._record(job,'waiting_button','原红包按钮暂不可用；只等待本消息更新，不点击其他按钮')
                        if not job.missing_reported:
                            self._report(job.task,job.key[0],job.client,job.event,'跟踪中的红包暂未识别到领取按钮')
                            job.missing_reported=True
                        await self._pause(job,1);continue
                    self._record(job, 'unrecognized', '未找到允许且匹配的领取动作',
                                 details=trial_conclusion(job.event.message, job.task, job.opt))
                    self._report(job.task, job.key[0], job.client, job.event, '未找到允许且匹配的领取动作');return
                await self._resolve_bot(job, action)
                async with self._lock(job.bot_key):
                    cooldown = self.cooldown_until.get(job.key[0], 0)-self.clock()
                    if cooldown > 0:await self._pause(job, cooldown)
                    speak_now = ((job.opt['prespeak_timing']=='before_claim' and not job.spoke) or
                                 (job.spoke and job.opt['prespeak_repeat'] and job.spoke_attempt!=job.attempts))
                    if self._field(job, 'enable_pre_speak', False) and speak_now:await self._speak(job)
                    listen_private=job.opt['listen_private'] or job.opt['quiz_enabled']
                    job.resume_group_claim = False
                    if listen_private:
                        job.private_state = '';job.private_delay=0;self.pending[job.bot_key] = job
                    try:
                        try:state, delay = await self._submit(job, action)
                        except Exception as exc:
                            seconds = getattr(exc, 'seconds', None)
                            if not isinstance(seconds, (int, float)) or seconds <= 0:raise
                            self._log(job.task,'rpc_wait',job.event,job.attempts,'RPC明确要求等待，不将本次请求当作成功',
                                      details={'operation':'wait','error_type':type(exc).__name__,'result':'cooldown','parameters':{'wait_seconds':seconds}})
                            state, delay = 'cooldown', seconds
                        if state=='needs_quiz':job.quiz_expected=True
                        if state in ('needs_quiz', 'submitted') and listen_private:
                            state = await self._wait_private(job);delay=job.private_delay
                    finally:
                        if self.pending.get(job.bot_key) is job:self.pending.pop(job.bot_key, None)
                if state == 'submitted':
                    group_state = await self._wait_result(job)
                    if group_state != 'submitted':
                        state = group_state
                        delay = job.private_delay
                if state=='non_packet':
                    self._record(job,'stopped','提交前消息变为明确的非红包活动，未执行或上报');return
                if state in ('confirmed', 'already'):
                    self._record(job, state, '机器人明确确认成功或已领过；停止本红包');self._notice(job, state)
                    if job.sent_message and self._field(job, 'enable_auto_delete', False) and job.opt['retract_timing'] == 'success':
                        self._spawn(self._delete_sent(job), job.key[0])
                    return
                if state == 'ended':self._record(job, 'ended', '红包已结束');self._notice(job, 'ended');return
                if state=='preparing':
                    self._record(job,'preparing','提交前状态变为准备中，等待消息更新，不点击');await self._pause(job,1);continue
                if state=='action_changed':
                    self._record(job,'button_updated','按钮在等待期间已变化，重新识别后再提交');await asyncio.sleep(0);continue
                if state == 'needs_speak' and self._field(job, 'enable_pre_speak', False) and job.opt['prespeak_timing'] == 'required' and not job.spoke:
                    await self._speak(job)
                    self._record(job,'requirement_met','已完成机器人明确要求的前置发言，继续本次领取流程')
                    await self._pause(job,job.opt['retry_interval']);continue
                if (state == 'answer_accepted' and job.resume_group_claim
                        and (job.quiz_expected or job.answer_requests > job.answers_applied)):
                    job.answers_applied = job.answer_requests
                    job.quiz_expected=False
                    self._record(job,'requirement_met','机器人确认答题完成，继续本次领取流程')
                    await self._pause(job,job.opt['retry_interval']);continue
                if state == 'locked' and job.opt['wait_unlock']:
                    job.saw_locked=True
                    job.require_edit = True
                    self._record(job, 'waiting_unlock', '机器人明确回复尚未解锁，等待消息更新');job.wake.clear()
                    try:await asyncio.wait_for(job.wake.wait(), 10)
                    except asyncio.TimeoutError:pass
                    continue
                if state in ('cooldown', 'throttled'):
                    if state == 'throttled':delay = min(60, max(5, job.opt['retry_interval']) * (2 ** min(job.attempts-1, 4)))
                    self.cooldown_until[job.key[0]] = self.clock()+delay
                    self._record(job, 'cooldown', '机器人明确要求等待；不会绕过', delay)
                    if job.opt['mode'] != 'continuous' or not job.opt['cooldown_resume']:return
                    await self._pause(job, delay);continue
                if state == 'retryable' and job.opt['mode'] == 'continuous':
                    self._record(job, 'retry_wait', '尚未成功；按配置间隔继续', job.opt['retry_interval'])
                    await self._pause(job, job.opt['retry_interval']);continue
                if state=='submitted' and action[0]=='callback' and job.opt['mode']=='continuous' and job.opt['retry_unknown']:
                    # A successful RPC with no final business result differs from a transport timeout.
                    if await self._refresh(job,force=True):
                        self._record(job,'retry_wait','有效回调未确认成功，已核对原红包状态，继续按间隔尝试',job.opt['retry_interval'])
                        await self._pause(job,job.opt['retry_interval']);continue
                reason = ('已答对，但等待到账回执超时；未确认领取，不再次点击' if state=='private_timeout' and job.private_state=='answer_accepted' else
                          '领取动作已提交，未确认成功；当前方式/选项不自动重放' if state=='submitted' else
                          '等待关联机器人私聊超时；请确认该账号已开启机器人私聊且结果/出题机器人配置正确' if state=='private_timeout' else
                          '当前条件不能安全继续，未自动变更任务设置')
                self._record(job,state,reason)
                # 未确认/失败也要在话题留一条带“弹窗”的结果通知（成功/失败都展示点击后弹窗）
                self._notice(job, state)
                self._report(job.task, job.key[0], job.client, job.event, '流程暂停：'+state,
                             error=state in ('quiz_failed','private_timeout','rejected'),
                             response=getattr(job,'last_popup',''))
                return
            self._stopped(job)
        except asyncio.CancelledError:
            if job.state != 'ended':self._stopped(job,notify=False)
            raise
        except Exception as exc:
            delay = getattr(exc, 'seconds', None)
            if isinstance(delay, (int, float)) and delay > 0:self.cooldown_until[job.key[0]] = self.clock()+delay
            self._record(job,'error','请求或处理异常；结果未确认，不自动重放：'+type(exc).__name__,
                         details={'error_type':type(exc).__name__,'result':'uncertain','next_action':'inspect'})
            self._report(job.task, job.key[0], job.client, job.event, '请求结果不确定：'+type(exc).__name__, error=True)
        finally:
            if job.state in ('confirmed','already','ended'):
                self.completed.take(job.key)
            elif job.attempts==0 and not job.spoke and job.answer_requests==0:
                self.attempts.entries.pop(job.key,None)
            if self.pending.get(job.bot_key) is job:self.pending.pop(job.bot_key, None)
            if self.jobs.get(job.key) is job:self.jobs.pop(job.key, None)
            children=[task for task in list(job.children) if task is not asyncio.current_task()]
            for child in children:child.cancel()
            if children:await asyncio.gather(*children,return_exceptions=True)

    async def _delete_sent(self,job,ids=None):
        delay=self._field(job,'delete_delay',0)
        ids=list(job.sent_ids if ids is None else ids)
        self._log(job.task,'retract_wait',job.event,job.attempts,'按配置等待后，仅撤回本任务自己发送的消息',delay,
                  details={'operation':'wait','parameters':{'wait_seconds':delay,'message_count':len(ids)}})
        await asyncio.sleep(delay)
        metadata={'api':'TelegramClient.delete_messages','operation':'cleanup','parameters':{'peer_id':job.key[1],'message_count':len(ids),'timeout_seconds':10}}
        try:
            await asyncio.wait_for(job.client.delete_messages(job.key[1],ids),10)
            self._log(job.task,'retracted',job.event,job.attempts,'自己发送的消息撤回接口已返回；不代表领取结果',details={**metadata,'result':'deleted'})
        except Exception as exc:
            self._log(job.task,'operation_error',job.event,job.attempts,'本任务发言撤回失败，未删除他人消息',
                      details={**metadata,'error_type':type(exc).__name__,'result':'uncertain'})

    @staticmethod
    def _set_private_result(job, state, delay, text):
        if job.private_state in ('confirmed', 'already', 'ended', 'rejected'):
            return
        if state == 'confirmed':
            job.private_receipt = private_receipt_summary(text)
        elif state == 'answer_accepted':
            job.resume_group_claim = job.resume_group_claim or asks_group_claim(text)
        job.private_state = state
        job.private_delay = delay
        job.private_wake.set()

    async def _private(self, account, client, event):
        sender = getattr(event, '_sender', None) or await asyncio.wait_for(event.get_sender(), 8)
        if not getattr(sender, 'bot', False):return 'ignored'
        job = self.pending.get((account, getattr(sender, 'id', None)))
        if not job or not self._live(job):return 'ignored'
        if packet_state(job.event.message,job.opt)=='ended':
            job.private_state='ended';job.private_wake.set();return 'ended'
        text = getattr(event.message, 'message', '') or ''
        state, private_delay = outcome(text, job.opt)
        question_like=bool(re.search(r'[?？]|计算|計算|题目|題目|问题|問題|多少|等于|等於|\bquestion\b|\bcalculate\b|\d\s*[+*/×÷-]\s*\d',text,re.I) or
                           any(normalized_label(word) in normalized_label(text) for word in job.opt['quiz_words']))
        strong_receipt=bool(re.search(r'^(?:[✅🎉红包🧧\s]*)(?:领取成功|領取成功|你已领取|您已领取|红包已被领完|红包已过期|回答正确|回答正確|答对了|答對了|回答错误|回答錯誤)(?:[，,！!。\s]|$)',text))
        if state=='submitted' and any(normalized_label(word)==normalized_label(text) for word in job.opt['success_words']):
            state='confirmed';strong_receipt=True
        if state=='submitted' and not question_like:
            if any(normalized_label(word) and normalized_label(word) in normalized_label(text) for word in word_layer(job.opt, 'end_words')):state='ended'
            elif any(normalized_label(word) and normalized_label(word) in normalized_label(text) for word in word_layer(job.opt, 'lock_words')):state='locked'
            elif any(normalized_label(word) in normalized_label(text) for word in job.opt['retry_words']):state='retryable'
        if state in ('confirmed', 'already', 'ended', 'answer_accepted', 'rejected','locked','retryable','needs_speak','cooldown','throttled') and (not question_like or strong_receipt):
            self._log(job.task,'private_result',job.event,job.attempts,'收到关联机器人私聊结果，分类：'+state+'；不保存私聊正文',
                      details={'function':'WorkflowEngine._private','operation':'classify','result':state,
                               'parameters':{'peer_id':job.bot_key[1],'private_message_id':event.message.id,'wait_seconds':private_delay}})
            self._set_private_result(job, state, private_delay, text);return 'private_result'
        if job.private_state in ('confirmed', 'already', 'ended', 'answer_accepted', 'rejected', 'quiz_failed'):return 'ignored'
        if not job.opt['quiz_enabled']:
            if question_like:self._record(job,'quiz_disabled','收到关联题目，但任务未开启自动答题；题目不转交')
            return 'ignored'
        if not text.strip() and getattr(event.message,'media',None):
            self._record(job,'quiz_failed','当前仅支持普通文字题，图片/媒体题未外发')
            job.private_state='quiz_failed';job.private_wake.set();return 'unsupported'
        if is_verification(text):
            self._record(job, 'quiz_manual', '检测到明确验证类提示，不自动代答；不转交题文');job.private_state='quiz_failed';job.private_wake.set();return 'manual'
        if not question_like:return 'ignored'
        if len(text) > 4000:job.private_state='quiz_failed';job.private_wake.set();return 'unsupported'
        token = (event.message.id, revision(event.message))
        if token in job.questions:return 'duplicate_question'
        job.question_token = token
        if job.quiz_count >= job.opt['quiz_limit']:
            self._record(job, 'quiz_limit', '达到该红包的答题数量上限；不转交题文');job.private_state='quiz_failed';job.private_wake.set();return 'limited'
        job.quiz_count += 1
        job.questions.add(token)
        self._record(job, 'quiz_received', '收到关联的普通文字题；题文与答案不记日志、不转管理 TG')
        child=self._spawn(self._answer(job, event, text, token), account)
        if child:
            job.children.add(child);child.add_done_callback(job.children.discard)
        else:
            job.private_state='quiz_failed';job.private_wake.set()
        return 'quiz_queued'

    def _question_live(self, job, event, token):
        return (self._live(job) and self.pending.get(job.bot_key) is job and job.question_token == token
                and revision(event.message) == token[1]
                and job.private_state not in ('confirmed','already','ended','answer_accepted','rejected','quiz_failed')
                and not known_non_packet(job.event.message, word_layer(job.opt, 'negative_words'), word_layer(job.opt, 'button_negative_words'))
                and packet_state(job.event.message,job.opt) != 'ended')

    async def _answer(self, job, event, question, token):
        operation_api = None
        try:
            if not self._question_live(job, event, token):return
            if is_verification(question):raise ValueError('unsupported_question')
            choices = quiz_options(event.message)
            if message_buttons(event.message):
                if not job.opt['allow_callback']:raise ValueError('quiz_callback_disabled')
                if not choices:raise ValueError('quiz_options_unsupported')
            fmt = job.opt['quiz_format']
            value = arithmetic_value(question) if fmt == 'number' else None
            if value is not None:
                numeric = format(value, 'f')
                answer = exact_answer(numeric.rstrip('0').rstrip('.') if '.' in numeric else numeric, question, fmt)
                self._log(job.task,'quiz_local',job.event,job.attempts,'已在本地计算并校验，不调用 AI',
                          details={'operation':'validate','result':'validated','answer_format':fmt,
                                   'parameters':{'question_length':len(question),'button_count':len(choices)}})
            else:
                operation_api = 'AI.solve'
                if not self.solve:raise ValueError('ai_not_configured')
                prompt = question + ('\n\n可选答案（按钮文字）：\n' + '\n'.join(label for label, _ in choices) if choices else '')
                if len(prompt) > 4000:raise ValueError('quiz_options_unsupported')
                async with self.quiz_slots:
                    if not self._question_live(job,event,token):return
                    self._log(job.task,'ai_request',job.event,job.attempts,'调用已配置AI处理关联普通文字题；只记录长度，不记录题文',
                               details={'operation':'submit','api':'AI.solve','answer_format':fmt,
                                        'parameters':{'question_length':len(prompt),'button_count':len(choices),'private_message_id':event.message.id,'timeout_seconds':25}})
                    answer = await asyncio.wait_for(self.solve(prompt, job.task), 25)
                answer = exact_answer(answer, question, fmt)
                self._log(job.task,'ai_validated',job.event,job.attempts,'答案通过严格格式及适用的算术检查；不会附加解释',
                          details={'operation':'validate','result':'validated','answer_format':fmt,'parameters':{'answer_length':len(answer)}})
            if not self._question_live(job,event,token):return
            action = quiz_action(event.message, answer, job.opt)
            if action:
                operation_api='GetBotCallbackAnswerRequest'
                await self._quiz_click(job, event, action, answer, token)
                return
            if message_buttons(event.message):raise ValueError('quiz_option_unmatched')
            job.answer_requests += 1
            operation_api='TelegramClient.send_message'
            await asyncio.wait_for(job.client.send_message(job.bot_key[1], answer, parse_mode=None, link_preview=False), 15)
            self._record(job,'quiz_answered','最终答案发送接口已返回；等待出题机器人确认，不保存答案',
                         details={'api':'TelegramClient.send_message','operation':'submit','result':'rpc_returned',
                                  'request_submitted':True,'parameters':{'peer_id':job.bot_key[1],'answer_length':len(answer),'timeout_seconds':15}})
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._record(job,'quiz_failed',error_label(exc),details={'api':operation_api,
                         'error_type':type(exc).__name__,'result':'uncertain','next_action':'inspect'})
            if job.private_state not in ('confirmed','already','ended','answer_accepted'):job.private_state='quiz_failed'
            job.private_wake.set()

    async def _quiz_click(self, job, event, action, answer, token):
        metadata={'api':'GetBotCallbackAnswerRequest','operation':'submit','action':'callback','result':'requesting',
                  'parameters':{'peer_id':job.bot_key[1],'message_id':event.message.id,
                                'data_bytes':len(action[1]),'timeout_seconds':15}}
        if not self._question_live(job,event,token):
            job.private_wake.set();return
        peer = getattr(event, 'input_chat', None) or await asyncio.wait_for(job.client.get_input_entity(job.bot_key[1]), 8)
        if not self._question_live(job,event,token):
            job.private_wake.set();return
        if quiz_action(event.message,answer,job.opt) != action:raise ValueError('quiz_option_unmatched')
        job.answer_requests += 1
        result = await asyncio.wait_for(job.client(self.callback_factory(peer=peer, msg_id=event.message.id, data=action[1])), 15)
        response = getattr(result, 'message', '') or ''
        state, delay = outcome(response, job.opt)
        self._record(job,'quiz_answered','已点击与答案匹配的选项按钮；选项与答案不记日志、不转管理 TG',
                     details={**metadata,'result':state,'request_submitted':True,
                              'parameters':{**metadata['parameters'],'wait_seconds':delay}})
        if state in ('answer_accepted','confirmed','rejected','ended','already','locked','cooldown','throttled'):
            self._set_private_result(job, state, delay, response)

    async def _supervise(self, account):
        scanned,loaded = {},{}
        while account in self.accounts:
            tasks, rules = self.snapshot()
            self.journal.prune([t for t in tasks if t.get('account_id')==account])
            for task in tasks:
                if task.get('type')=='grab' and task.get('account_id')==account and loaded.get(task.get('id'))!=signature(task):
                    loaded[task.get('id')]=signature(task)
                    self._log(task,'config_loaded',reason='任务配置已加载；等待匹配消息' if self._enabled(task,rules.get(account,{})) else '任务已停用或处于休眠')
            if len(loaded)>2000:loaded={}
            active = [t for t in tasks if t.get('type') == 'grab' and t.get('account_id') == account and self._enabled(t, rules.get(account, {}))]
            for job in list(self.jobs.values()):
                if job.key[0] == account and not self._live(job):job.runner.cancel()
            alive = {t.get('id') for t in active}
            scanned = {k:v for k,v in scanned.items() if k in alive}
            for task in active:
                try:opt=options(task)
                except ValueError:
                    if scanned.get(task.get('id'))!='invalid':self._log(task,'invalid_flow',reason='流程配置无效，请编辑任务后重新保存')
                    scanned[task.get('id')]='invalid';continue
                if opt['scan_recent'] and scanned.get(task.get('id')) != signature(task):
                    scanned[task.get('id')] = signature(task)
                    self._spawn(self._scan(account, self.accounts[account], copy.deepcopy(task)), account)
            await asyncio.sleep(1)

    async def _scan(self, account, client, task):
        _, scan_rules = self.snapshot()
        opt = layered_options(task, scan_rules.get(account, {}))
        def active():
            tasks,rules=self.snapshot()
            current=next((t for t in tasks if t.get('id')==task.get('id') and t.get('account_id')==account),None)
            return bool(current and signature(current)==signature(task) and self._enabled(current,rules.get(account,{})))
        if not active():return
        if self.cooldown_until.get(account, 0) > self.clock():
            self._log(task, 'history_paused', reason='账号当前处于服务要求的冷却期');return
        async with self.history_slots:
            try:
                for target in re.split(r'[,，\n]', task.get('target_chat',''))[:5]:
                    if not active():return
                    target = target.strip()
                    if not target:continue
                    peers = [int('-100'+target),-int(target)] if target.isdigit() else [int(target) if re.fullmatch(r'-\d+',target) else target]
                    entity = None
                    for peer in peers:
                        try:entity = await asyncio.wait_for(client.get_entity(peer),10);break
                        except ValueError:continue
                    if entity is None or getattr(entity,'bot',False):continue
                    if type(entity).__name__ not in {'Chat','Channel'} and not hasattr(entity,'megagroup'):
                        self._log(task,'history_skipped',reason='补查目标不是群/频道，不读取私人聊天历史');continue
                    messages = await asyncio.wait_for(client.get_messages(entity, limit=opt['history_limit']), 15)
                    for message in reversed(messages):
                        if not active():return
                        date = getattr(message,'date',None)
                        if not date:continue
                        if date.tzinfo is None:date=date.replace(tzinfo=timezone.utc)
                        if (datetime.now(timezone.utc)-date).total_seconds()>opt['history_minutes']*60:continue
                        event = SimpleNamespace(message=message,chat_id=getattr(message,'chat_id',None),input_chat=None,
                                                _chat=entity,_sender=None,out=getattr(message,'out',False),is_private=False,
                                                get_chat=message.get_chat,get_sender=message.get_sender,_workflow_task_id=task.get('id'))
                        await self.handle(account,client,event)
                self._log(task,'history_checked',reason='仅补查用户配置的近期条数与时间范围')
            except asyncio.CancelledError:raise
            except Exception as exc:
                delay = getattr(exc, 'seconds', None)
                if isinstance(delay, (int, float)) and delay > 0:self.cooldown_until[account] = self.clock()+delay
                self._log(task,'history_error',reason=type(exc).__name__)
