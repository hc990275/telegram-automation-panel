"""Bounded in-memory task events. Never store chat bodies, quiz text or answers."""
import time
import copy
import math
import re
import uuid
from collections import deque
from datetime import datetime, timezone

from workflow_policy import DEFAULTS, options

FUNCTIONS = {'WorkflowEngine.'+name for name in (
    'handle','_record','_log','_run','_submit','_action','_speak','_refresh','_update_job','_pause',
    '_wait_private','_private','_answer','_scan','_supervise','_stopped','_delete_sent','_delete_later',
    '_send_report','_send_notice','_quiz_click')}
APIS = {'GetBotCallbackAnswerRequest','TelegramClient.send_message','TelegramClient.get_messages',
        'TelegramClient.get_entity','TelegramClient.delete_messages','GrabReview.__call__','AI.solve'}
OPERATIONS = {'decision','classify','read','submit','wait','cancel','validate','notification','cleanup'}
PACKET_STATES = {'preparing','locked','open','ended','unknown'}
RESULTS = {'confirmed','already','ended','locked','cooldown','needs_speak','needs_quiz','answer_accepted',
           'throttled','retryable','rejected','submitted','private_timeout','quiz_failed','rpc_returned',
           'not_submitted','requesting','uncertain','validated','deleted','ignored','limited','failed','delivered','duplicate','unconfirmed'}
NUMERIC_PARAMETERS = {'peer_id','message_id','private_message_id','reply_to','data_bytes','text_length',
                      'question_length','answer_length','attempt','wait_seconds','timeout_seconds',
                      'duration_ms','button_count','message_count','max_attempts','max_seconds','retry_interval','quiz_limit'}


def safe_details(value):
    """Schema allowlist, not a partial redaction regex: never retain raw bodies/URLs/data."""
    if not isinstance(value,dict):return {}
    result={}
    for key,allowed in (('function',FUNCTIONS),('api',APIS),('operation',OPERATIONS),
                        ('packet_state',PACKET_STATES),('result',RESULTS),
                        ('event_type',{'new','edited','history','deleted'}),
                        ('action',{'callback','text','password','start'}),
                        ('next_action',{'retry_claim','wait_edit','stop','inspect','wait_private','none'}),
                        ('answer_format',{'number','choice','short_text'}),('mode',{'once','continuous'})):
        item=value.get(key)
        if isinstance(item,str) and item in allowed:result[key]=item
    error=value.get('error_type')
    if isinstance(error,str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}',error):result['error_type']=error
    for key in ('request_submitted','task_enabled','wait_unlock','listen_private','quiz_enabled',
                'trial_non_packet','trial_candidate','trial_password'):
        if isinstance(value.get(key),bool):result[key]=value[key]
    params=value.get('parameters')
    if isinstance(params,dict):
        result['parameters']={key:item for key,item in params.items() if key in NUMERIC_PARAMETERS
                              and not isinstance(item,bool) and isinstance(item,(int,float))
                              and abs(item)<=1e18 and math.isfinite(item)}
    return result


class ExecutionLog:
    def __init__(self, maximum=3000, clock=time.time):
        self.rows = deque(maxlen=maximum)
        self.clock, self.sequence = clock, 0
        self.instance = uuid.uuid4().hex
        self.version = 'unknown'

    def prune(self, tasks=()):
        now=self.clock();settings={}
        for task in tasks:
            try:settings[(task.get('id'),task.get('account_id'),task.get('owner'))]=options(task)
            except ValueError:pass
        kept=[]
        for row in self.rows:
            if row['_expires']<=now:continue
            opt=settings.get((row['task_id'],row['account_id'],row['_owner']))
            if opt and (not opt['log_enabled'] or now-row['_time']>opt['log_minutes']*60):continue
            kept.append(row)
        self.rows=deque(kept,maxlen=self.rows.maxlen)

    def add(self, task, state, *, account=None, chat=None, message=None, attempt=0, reason='', next_retry=None, details=None):
        try:opt = options(task)
        except ValueError:opt = DEFAULTS
        self.prune([task])
        if not opt['log_enabled']:
            return
        self.sequence += 1
        now = self.clock()
        self.rows.append({'seq': self.sequence, 'time': datetime.fromtimestamp(now, timezone.utc).isoformat(),
                          '_time': now, '_expires':now+opt['log_minutes']*60, '_owner': task.get('owner'),
                          'task_id': task.get('id'), 'account_id': account or task.get('account_id'),
                          'chat_id': chat, 'message_id': message, 'state': state,
                           'attempt': attempt, 'reason': str(reason)[:240], 'next_retry': next_retry,
                           'entry_id':f'{self.instance}:{self.sequence}', 'details':safe_details(details)})
        self.rows[-1]['version']=self.version

    def query(self, tasks, limit=100, snapshot=None):
        self.prune(tasks)
        allowed = {t.get('id'): t for t in tasks}
        counts, result, now = {}, [], self.clock()
        for row in reversed(self.rows):
            if snapshot is not None and row['seq']>snapshot:continue
            task = allowed.get(row['task_id'])
            if not task or row['account_id'] != task.get('account_id') or row['_owner'] != task.get('owner'):
                continue
            try:opt = options(task)
            except ValueError:opt = DEFAULTS
            if not opt['log_enabled'] or now - row['_time'] > opt['log_minutes'] * 60:
                continue
            counts[row['task_id']] = counts.get(row['task_id'], 0) + 1
            if counts[row['task_id']] > opt['log_limit']:
                continue
            public = copy.deepcopy({key: value for key, value in row.items() if not key.startswith('_')})
            public['task_name'] = task.get('name') or task.get('id')
            result.append(public)
            if len(result) >= limit:
                break
        return result

    def page(self,tasks,page=1,snapshot=None,instance=None):
        if isinstance(page,bool) or not isinstance(page,int) or not 1<=page<=100000:
            raise ValueError('页码必须为正整数')
        if instance is not None and instance!=self.instance:
            raise ValueError('记录已因服务重启重置，请刷新首页')
        if snapshot is None:snapshot=self.sequence
        if isinstance(snapshot,bool) or not isinstance(snapshot,int) or not 0<=snapshot<=self.sequence:
            raise ValueError('记录快照无效，请刷新首页')
        rows=self.query(tasks,limit=self.rows.maxlen,snapshot=snapshot)
        total=len(rows);pages=max(1,(total+9)//10);page=min(page,pages)
        summaries=[{key:value for key,value in row.items() if key!='details'} for row in rows[(page-1)*10:page*10]]
        return {'entries':summaries,'pagination':{'page':page,'per_page':10,'total':total,'total_pages':pages,
                'has_prev':page>1,'has_next':page<pages,'snapshot':snapshot,'instance':self.instance}}

    def detail(self,tasks,entry_id):
        if not isinstance(entry_id,str) or not re.fullmatch(r'[0-9a-f]{32}:[1-9][0-9]{0,9}',entry_id):
            raise ValueError('记录标识无效')
        if not entry_id.startswith(self.instance+':'):return None
        return next((row for row in self.query(tasks,limit=self.rows.maxlen) if row['entry_id']==entry_id),None)
