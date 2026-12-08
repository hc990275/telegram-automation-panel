"""12ZX wallet: scoped new messages, sequential one-shot redemptions."""
import asyncio
import hashlib
import re
import time
from urllib.parse import parse_qs, urlsplit

import aiohttp
from telethon.tl.types import PeerChannel, PeerChat, MessageEntityMention, MessageEntityMentionName
from storage import read_json, write_json

SITE = 'https://api.12zx.net'


class WalletLoginError(ValueError):
    """Only locally authored diagnostics; never include the response body."""


async def login_result(response):
    errors = {401:'12ZX 拒绝登录，请在官网确认账号密码',403:'12ZX 拒绝了登录请求（HTTP 403），不能据此判断密码错误',429:'12ZX 登录请求受限，请稍后再试'}
    if response.status != 200:
        raise WalletLoginError(errors.get(response.status, f'12ZX 登录接口返回 HTTP {response.status}'))
    try:
        result = await response.json()
    except (aiohttp.ContentTypeError, ValueError):
        raise WalletLoginError('12ZX 返回的不是登录 JSON，可能是验证页') from None
    if not isinstance(result,dict) or result.get('success') is not True:
        raise WalletLoginError('12ZX 未接受本次登录，请在官网核对登录方式')
    data = result.get('data') or {}
    if not isinstance(data,dict): raise WalletLoginError('12ZX 登录响应格式与预期不符')
    if data.get('require_2fa'): raise WalletLoginError('12ZX 要求二次验证；当前面板不支持这一步')
    return data
DEFAULT_GROUP = 'https://t.me/GRP_12ZX'
CODE = re.compile(r'(?<![A-Za-z0-9_!！])([a-fA-F0-9!！]+)\s*$')
FIRST_EMOJI = re.compile(r'^\s*奖励第一个(?:发送|发(?!送))\s*([\U0001F000-\U0001FAFF\u2600-\u27BF]\ufe0f?)\s*表情(?=[\s，,。！!]|$)')
FIRST_WORD = re.compile(r'^\s*奖励第一个(?:发送|发(?!送))\s*(?:[「“『]([\w\- ]{1,32})[」”』]|([\w\-]{1,32}))(?=\s|[，,。！!]|$)')
NAME_PROMPT = re.compile(r'(?:报上名来|请(?:发送|发|报上)(?:你的|您的)?用户名)[！!。\s]*$')
EMOJI_BASE = r'(?:[\U0001F1E6-\U0001F1FF]{2}|[0-9#*]\ufe0f?\u20e3|[\U0001F000-\U0001FAFF\u2600-\u27BF]\ufe0f?[\U0001F3FB-\U0001F3FF]?)'
EMOJI_TOKEN = re.compile(EMOJI_BASE + '(?:\u200d' + EMOJI_BASE + ')*')
REWARD_LIST = re.compile(r'^\s*(?:据说\s*)?(?:奖励\s*)?第一个(?:发送|发)\s*(.+?)\s*(?:的小可爱|的人|可以获得|即可获得|表情(?=[\s，,。！!]|$))')


def reward_answers(text):
    match = REWARD_LIST.match(text)
    if match and EMOJI_TOKEN.match(match[1]):
        return tuple(dict.fromkeys(EMOJI_TOKEN.findall(match[1])))
    single = FIRST_EMOJI.match(text) or FIRST_WORD.match(text)
    return tuple(s.strip() for s in single.groups() if s) if single else ()


def codes(text):
    found = []
    for line in (text or '').splitlines():
        match = CODE.search(line)
        if match:
            candidate = match[1].replace('!', '').replace('！', '')
            if len(candidate) == 32: found.append(candidate)
    return list(dict.fromkeys(found))


def reward_identity(message, identity):
    """Use MTProto peer types and entity text (UTF-16 offsets), never display names."""
    sender = getattr(message,'from_id',None)
    if getattr(message,'fwd_from',None) or not isinstance(sender,(PeerChannel,PeerChat)): return None,False
    issuer=('channel',sender.channel_id) if isinstance(sender,PeerChannel) else ('chat',sender.chat_id)
    uid,username=identity
    mentioned=any((isinstance(e,MessageEntityMentionName) and e.user_id==uid) or
                  (isinstance(e,MessageEntityMention) and username and text.casefold()=='@'+username.casefold())
                  for e,text in message.get_entities_text())
    return issuer,mentioned


def group_ref(raw):
    """Return an invite hash or a reference for the project's group resolver."""
    raw = raw.strip()
    if not raw or len(raw) > 512:
        raise ValueError('请填写有效群组')
    if raw.startswith('tg://'):
        u = urlsplit(raw); q = parse_qs(u.query)
        if u.netloc == 'join': raw = 'https://t.me/+' + q.get('invite', [''])[0]
        elif u.netloc == 'resolve': raw = '@' + q.get('domain', [''])[0]
        elif u.netloc == 'privatepost': raw = 'https://t.me/c/' + q.get('channel', [''])[0]
        else: raise ValueError('不支持的 Telegram 链接')
    raw = re.sub(r'^(?:https?://)?(?:www\.)?(?:telegram\.me|t\.me)/', 'https://t.me/', raw, flags=re.I)
    if raw.startswith('https://t.me/'):
        path = urlsplit(raw).path.strip('/')
        m = re.fullmatch(r'(?:\+|joinchat/)([A-Za-z0-9_-]+)', path)
        if m: return 'invite', m[1]
        raw = 'https://t.me/' + path.removeprefix('s/')
    return 'group', raw


class WalletMonitor:
    def __init__(self, path):
        self.path = path
        self.state = read_json(path, {'account':'', 'peer':0, 'seen':[]})
        self.session = None
        self.pending = asyncio.Queue(256)
        self.worker = None
        self.lock = asyncio.Lock()
        self.generation = 0
        self.last = '尚未登录'
        self.reward_tasks = set()
        self.reward_lock = asyncio.Lock()
        self.round = None
        self.identity = (None, '')

    def status(self):
        return {'account':self.state['account'], 'peer':self.state['peer'],
                'connected':self.session is not None, 'result':self.last}

    async def login(self, name, password):
        async with self.lock:
            self.configure('',0)
            if self.session:
                await self.session.close(); self.session=None
            self.last='未登录'
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12), trust_env=False)
            try:
                async with session.post(SITE+'/api/user/login',json={'username':name,'password':password},allow_redirects=False) as r:
                    data = await login_result(r)
                token = data.get('access_token')
                if isinstance(token,str) and token: session.headers['Authorization'] = 'Bearer '+token
                if not session.cookie_jar and not session.headers.get('Authorization'): raise WalletLoginError('12ZX 未签发可用的 Cookie 或令牌')
                self.session,session=session,None
                self.last='已登录，等待开启监听'
            except (aiohttp.ClientError, asyncio.TimeoutError):
                raise WalletLoginError('未取得完整的 12ZX 登录响应，请检查服务端网络或稍后重试') from None
            finally:
                if session is not None: await session.close()

    def configure(self, account, peer, emoji_reply=False, report_name='', identity=(None,'')):
        if report_name and not re.fullmatch(r'[\w.@-]{1,64}',report_name): raise ValueError('积分用户名无效')
        state={**self.state,'account':account,'peer':peer,'emoji_reply':emoji_reply,'report_name':report_name}; write_json(self.path,state); self.state=state
        self.round=None; self.identity=identity
        self.generation+=1

    def observe(self, account, peer, text, message_id=None, reply=None, issuer=None, mentioned=False):
        if not self.session or account!=self.state['account'] or peer!=self.state['peer']: return
        if self.state.get('emoji_reply') and issuer and message_id and reply:
            answer = reward_answers(text or '')
            prompt = mentioned and NAME_PROMPT.search(text or '') and self.state.get('report_name')
            if (answer or prompt) and len(self.reward_tasks)<32:
                job=asyncio.create_task(self.reward(self.generation,issuer,message_id,answer,reply));self.reward_tasks.add(job);job.add_done_callback(self.reward_tasks.discard)
        for value in codes(text):
            try: self.pending.put_nowait((self.generation,value))
            except asyncio.QueueFull: self.last='队列已满，部分码未提交'; break
        if not self.pending.empty() and (not self.worker or self.worker.done()):
            self.worker=asyncio.create_task(self.drain())

    def reserve(self,key):
        digest=hashlib.sha256(key.encode()).hexdigest()
        if digest in self.state['seen']: return False
        state={**self.state,'seen':(self.state['seen']+[digest])[-8192:]};write_json(self.path,state);self.state=state
        return True

    async def reward(self,generation,issuer,mid,answer,reply):
        async with self.reward_lock:
            if generation!=self.generation or not self.session: return
            try:
                if not answer:
                    if not self.round: return
                    sender,original,deadline=self.round
                    if issuer!=sender or mid<=original or time.monotonic()>deadline: return
                key=f"emoji:{self.state['account']}:{self.state['peer']}:{mid}"
                if not self.reserve(key): return
                self.round=None
                for value in answer or (self.state['report_name'],):
                    if generation!=self.generation or not self.session: return
                    await asyncio.wait_for(reply(value,parse_mode=None),10)
                    if generation!=self.generation: return
                    if answer: self.round=(issuer,mid,time.monotonic()+600)
                self.last='已抢答，等待点名' if answer else '已回报积分用户名，入账未确认'
            except Exception: self.last='回复未确认，不重发'

    async def drain(self):
        while not self.pending.empty():
            generation,code=self.pending.get_nowait()
            async with self.lock:
                if generation!=self.generation or not self.session: continue
                try:
                    if not self.reserve(code.lower()): continue
                    async with self.session.post(SITE+'/api/user/topup',json={'key':code},allow_redirects=False) as r:
                        if r.status in (401,403,429):
                            self.last='登录失效、受限或限流，已暂停';await self.session.close();self.session=None;self.generation+=1;continue
                        if r.status != 200: self.last='核销未确认，不重发';continue
                        result=await r.json();self.last='充值成功' if result.get('success') is True else '站点未确认充值'
                except Exception:
                    self.last='存储或核销未确认，不重发'

    async def close(self):
        jobs=list(self.reward_tasks)
        for job in jobs: job.cancel()
        await asyncio.gather(*jobs,return_exceptions=True)
        if self.worker:
            self.worker.cancel();await asyncio.gather(self.worker,return_exceptions=True)
        if self.session: await self.session.close()
