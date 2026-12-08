# -*- coding: utf-8 -*-
"""
 Telegram 多账号自动化与签到管理系统
- 支持 Telegram 原生 QR 扫码登录与 2FA 认证
- 支持多用户注册与管理员权限体系 (超级管理员 TG ID: 0)
- 全局共享 AI 视觉识图中枢 (后台可视化配置与即时测试)
- 多账号独立抢红包规则配置 (支持多群、多 Bot、自定义按钮关键词与发言设置)
- 支持按实例配置群组、机器人和管理入口
"""

import sys
import os

# 确保在 Windows GBK 控制台或极简容器下 print Emoji 不会触发 UnicodeEncodeError
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import subprocess
import importlib
import asyncio
import urllib.request
import json
import tempfile
import re
import datetime
import random
import time
import base64
import socket
import site
import hashlib
import secrets
import uuid
import logging
from logging.handlers import TimedRotatingFileHandler

class TelethonNoiseFilter(logging.Filter):
    """过滤 Telethon 底层已知的 Channel 更新过期死循环与网络瞬断日志，避免控制台刷屏"""
    def filter(self, record):
        msg = str(record.getMessage() or "")
        if "PersistentTimestampOutdatedError" in msg or "Persistent timestamp outdated" in msg:
            return False
        if "Server closed the connection: 0 bytes read on a total of 8 expected bytes" in msg:
            return False
        if "GetChannelDifferenceRequest" in msg and "internal issues" in msg:
            return False
        return True

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
_noise_filter = TelethonNoiseFilter()
for _h in logging.getLogger().handlers:
    _h.addFilter(_noise_filter)
_telethon_logger = logging.getLogger("telethon")
_telethon_logger.setLevel(logging.WARNING)
_telethon_logger.addFilter(_noise_filter)
logging.getLogger("telethon.client.users").addFilter(_noise_filter)
logging.getLogger("telethon.client.updates").addFilter(_noise_filter)

# ==================== 依赖环境与自装引擎 ====================
try:
    USER_SITE = site.getusersitepackages()
except Exception:
    USER_SITE = os.path.expanduser(f"~/.local/lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages")

if USER_SITE and USER_SITE not in sys.path:
    sys.path.insert(0, USER_SITE)

def install_and_import(package_name):
    try:
        return importlib.import_module(package_name)
    except ImportError:
        print(f"检测到未安装 [{package_name}]，正在自动安装至用户环境...")
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", "--user", "-U", package_name])
        except Exception as e:
            print(f"使用 --user 安装失败，尝试全局安装: {e}")
            subprocess.check_call([sys.executable, "-m", "pip", "install", "-U", package_name])
        if USER_SITE and USER_SITE not in sys.path:
            sys.path.insert(0, USER_SITE)
        return importlib.import_module(package_name)

install_and_import("aiohttp")
install_and_import("telethon")

import aiohttp
from aiohttp import web
from telethon import TelegramClient, events, errors, Button
from telethon.tl.functions.messages import GetBotCallbackAnswerRequest
from telethon.tl.types import MessageMediaWebPage, MessageMediaGame, MessageMediaUnsupported, MessageMediaPhoto, MessageMediaDocument
from grab_engine import GrabConfigCache, identifiers
from grab_review import GrabReview, require_notification_bot
from grab_workflow import WorkflowEngine, preview_match
from monitor_policy import validate_sources, task_sources, reference
from button_forward import UnknownButtonForwarder, extract_topic_id, RECORD_TYPE
from manual_submit import ManualSubmitHandler
from at_analyze import AtAnalyzeHandler
from quiz_solver import ask_ai as ask_grab_ai
from workflow_policy import DEFAULTS as WORKFLOW_DEFAULTS, WORD_SEEDS, validate_workflow
from storage import read_json as strict_read_json, write_json as atomic_write_json
from task_policy import Forbidden, account_for, task_for, validate_task, validate_rules, bridge_rules, seed_word_defaults, migrate_task_from_rule, AttemptLimiter
from reply_policy import validate_reply_rules, validate_reply_templates
from personal_reply import PersonalReplyEngine
from code_wallet import WalletMonitor, WalletLoginError, group_ref, reward_identity

AUTH_LIMITER = AttemptLimiter()

# ==================== 自动加载 .env 文件 ====================
if os.path.exists(".env"):
    try:
        with open(".env", "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    os.environ[_k.strip()] = _v.strip()
    except Exception as e:
        print(f"加载 .env 文件失败: {e}")

# ==================== 全局常量与凭据 ====================
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
PHONE_NUMBER = os.environ["PHONE_NUMBER"]
TWO_STEP_PASSWORD = os.getenv("TWO_STEP_PASSWORD", "")

SUPER_ADMIN_ID = int(os.environ["SUPER_ADMIN_ID"])
REVIEW_ADMIN_ID = int(os.getenv("ABC1_REVIEW_ADMIN_ID", os.environ["SUPER_ADMIN_ID"]))  # Notification only; never an authentication credential.
NOTIFY_BOT_TOKEN = os.environ["NOTIFY_BOT_TOKEN"]

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
try:
    _ABC1_LOG_DIR = os.environ.get("ABC1_LOG_DIR", BASE_DIR)
    os.makedirs(_ABC1_LOG_DIR, exist_ok=True)
    _ABC1_LOG_FILE = os.path.join(_ABC1_LOG_DIR, os.environ.get("ABC1_LOG_FILE", "app.log"))
    _file_handler = TimedRotatingFileHandler(
        _ABC1_LOG_FILE, when="midnight", interval=1, backupCount=1,
        encoding="utf-8", delay=True, utc=True)
    _file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    _file_handler.addFilter(_noise_filter)
    logging.getLogger().addHandler(_file_handler)

    class _LogWriter:
        """Mirror stdout/stderr into the rotating daily log without losing console output."""
        def __init__(self, logger, level, original):
            self.logger, self.level, self.original = logger, level, original
            self.buffer = ""
        def write(self, text):
            if text:
                self.original.write(text)
                self.original.flush()
                self.buffer += text
                while "\n" in self.buffer:
                    line, self.buffer = self.buffer.split("\n", 1)
                    if line.strip():
                        self.logger.log(self.level, line)
        def flush(self):
            if self.buffer.strip():
                self.logger.log(self.level, self.buffer)
                self.buffer = ""
            self.original.flush()
        def __getattr__(self, name):
            return getattr(self.original, name)

    sys.stdout = _LogWriter(logging.getLogger("stdout"), logging.INFO, sys.__stdout__)
    sys.stderr = _LogWriter(logging.getLogger("stderr"), logging.WARNING, sys.__stderr__)
    print(f"应用日志已启用，当前文件 {_ABC1_LOG_FILE}，按 UTC 午夜轮转并保留上一日")
except Exception as _abc1_log_error:
    print(f"应用日志文件初始化失败，继续仅控制台输出: {_abc1_log_error}")
DATA_DIR = os.path.join(BASE_DIR, "data")
SESSIONS_DIR = os.path.join(BASE_DIR, "sessions")
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(SESSIONS_DIR, exist_ok=True)

USERS_FILE = os.path.join(DATA_DIR, "users.json")
ACCOUNTS_FILE = os.path.join(DATA_DIR, "accounts.json")
GRAB_RULES_FILE = os.path.join(DATA_DIR, "grab_rules.json")
SYSTEM_CONFIG_FILE = os.path.join(DATA_DIR, "system_config.json")
CUSTOM_TASKS_FILE = os.path.join(DATA_DIR, "custom_tasks.json")
WORD_BANK_FILE = os.path.join(DATA_DIR, "word_bank.json")
PERSONAL_REPLY_STATE_FILE = os.path.join(DATA_DIR, "personal_reply_state.json")
CHAT_CLEANUP_PRESETS_FILE = os.path.join(DATA_DIR, "chat_cleanup_presets.json")
SIGN_TOPIC_NOTIFIER = None  # 由账号事件绑定时注入 UnknownButtonForwarder.send_sign_notice

FALLBACK_HITOKOTO = [
    "行而不辍，未来可期", "星光不问赶路人", "岁月静好，现世安稳",
    "追光的人终会光芒万丈", "万物皆有裂痕，那是光照进来的地方",
    "热爱可抵岁月漫长", "不忘初心，方得始终", "心之所向，素履以往",
    "心怀浪漫宇宙，也珍惜人间日常", "所有的美好都在路上"
]

def get_beijing_time():
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=8)

def extract_tg_identifiers(raw_text):
    """
    通用 TG 标识归一化提取器：
    支持多群/多Bot（逗号、换行分隔）
    支持各种输入格式自适应：
    - https://t.me/example_group -> example_group
    - t.me/example_group -> example_group
    - https://t.me/c/1234567890/123 -> 1234567890, -1001234567890
    - @example_bot -> example_bot
    - -1001234567890 -> -1001234567890, 1234567890
    - 1234567890 -> -1001234567890, 1234567890
    """
    return identifiers(raw_text)

def clean_single_tg_target(target):
    """用于自动化签到等单目标调用的实体清洗"""
    if not target:
        return ""
    # Use the same strict parser as monitored groups and personal targets;
    # this also accepts t.me/c/<channel-id>/<message-id>, @user and both
    # plain and -100-prefixed numeric group IDs without fuzzy matching.
    try:
        normalized = reference(str(target).strip(), bot=False)
        return int(normalized) if re.fullmatch(r'-?\d+', normalized) else normalized
    except ValueError:
        return ""

# ==================== 统一数据管理引擎 ====================
class DataManager:
    @staticmethod
    def read_json(path, default):
        return strict_read_json(path, default)

    @staticmethod
    def write_json(path, data):
        return atomic_write_json(path, data)

# ==================== 密码安全与认证模块 ====================
class AuthManager:
    active_tokens = {}  # token -> {"username": str, "role": str, "tg_id": int, "expires": float}

    @staticmethod
    def hash_password(password, salt=None):
        if not salt:
            salt = secrets.token_hex(16)
        pwd_hash = hashlib.sha256((password + salt).encode("utf-8")).hexdigest()
        return pwd_hash, salt

    @classmethod
    def init_users(cls):
        users = DataManager.read_json(USERS_FILE, [])
        admin_exists = any(u.get("role") == "admin" or str(u.get("tg_id")) == str(SUPER_ADMIN_ID) for u in users)
        if not admin_exists:
            pwd_hash, salt = cls.hash_password(os.environ["ABC1_INITIAL_ADMIN_PASSWORD"])
            admin_user = {
                "id": "u_admin",
                "username": os.environ["ABC1_INITIAL_ADMIN_USERNAME"],
                "password_hash": pwd_hash,
                "salt": salt,
                "role": "admin",
                "tg_id": SUPER_ADMIN_ID,
                "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }
            users.append(admin_user)
            DataManager.write_json(USERS_FILE, users)
            print("超级管理员初始化完成；身份值不输出到日志")

    @classmethod
    def register(cls, username, password, tg_id=None):
        users = DataManager.read_json(USERS_FILE, [])
        username = username.strip()
        if not 2 <= len(username) <= 64 or not 10 <= len(password) <= 256:
            return False, "用户名须为 2–64 位，密码须为 10–256 位"
        if any(u.get("username").lower() == username.lower() for u in users):
            return False, "用户名已存在"

        parsed_tg_id = None
        if tg_id:
            try:
                parsed_tg_id = int(str(tg_id).strip())
            except Exception:
                pass

        # 唯一性硬校验：任何 Telegram 数字 ID 全站唯一，绝对不允许重复绑定！
        if parsed_tg_id is not None:
            existing_user = next((u for u in users if u.get("tg_id") == parsed_tg_id), None)
            if existing_user:
                return False, f"该 Telegram ID ({parsed_tg_id}) 已被账号【{existing_user.get('username')}】绑定，不可重复绑定！"

        # Public registration never grants administrator privileges from self-reported identity.
        role = "user"

        pwd_hash, salt = cls.hash_password(password)
        new_user = {
            "id": f"u_{secrets.token_hex(6)}",
            "username": username,
            "password_hash": pwd_hash,
            "salt": salt,
            "role": role,
            "tg_id": parsed_tg_id,
            "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
        users.append(new_user)
        DataManager.write_json(USERS_FILE, users)
        return True, new_user

    @classmethod
    def login(cls, username, password):
        users = DataManager.read_json(USERS_FILE, [])
        username = username.strip()
        user = next((u for u in users if u.get("username").lower() == username.lower()), None)
        if not user:
            return False, "用户不存在"

        test_hash, _ = cls.hash_password(password, user.get("salt"))
        if not secrets.compare_digest(test_hash, str(user.get("password_hash", ""))):
            return False, "密码错误"

        cls.active_tokens = {key: info for key, info in cls.active_tokens.items() if info.get("expires", 0) > time.time()}
        if len(cls.active_tokens) >= 5000:
            return False, "登录请求繁忙"
        token = secrets.token_hex(24)
        expires = time.time() + 86400 * 7
        cls.active_tokens[token] = {
            "username": user.get("username"),
            "role": user.get("role", "user"),
            "tg_id": user.get("tg_id"),
            "expires": expires
        }
        return True, {
            "token": token,
            "username": user.get("username"),
            "role": user.get("role", "user"),
            "tg_id": user.get("tg_id")
        }

    @classmethod
    def authenticate_request(cls, request):
        auth_header = request.headers.get("Authorization", "")
        token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
        if not re.fullmatch(r"[0-9a-f]{48}", token):
            return None

        info = cls.active_tokens.get(token)
        if not info:
            return None
        if time.time() > info.get("expires", 0):
            cls.active_tokens.pop(token, None)
            return None
        current = next((u for u in DataManager.read_json(USERS_FILE, []) if u.get("username") == info.get("username")), None)
        if not current:
            cls.active_tokens.pop(token, None)
            return None
        return {**info, "role": current.get("role", "user"), "tg_id": current.get("tg_id")}

# 初始化系统用户
AuthManager.init_users()

# ==================== 全局配置中枢与多账号规则初始化 ====================

# --- 未识别按钮分析转发：Telegram 专属操作（聊天解析 / 话题创建），注入给 UnknownButtonForwarder ---
def _forum_request(name):
    """兼容 telethon 1.36（channels）与 1.44（messages）的论坛请求类位置。"""
    try:
        import telethon.tl.functions.channels as ch
        cls = getattr(ch, name, None)
        if cls is not None:
            return cls
    except Exception:
        pass
    import telethon.tl.functions.messages as ms
    return getattr(ms, name)


async def ub_resolve_chat(bot, ref):
    """把用户填的群引用（纯数字 / @用户名 / -100…）解析成可用 peer；裸数字优先 -100 超群。"""
    s = str(ref).strip()
    candidates = []
    if s.lstrip('-').isdigit():
        value = int(s)
        if not s.startswith('-'):
            candidates = [int('-100' + str(value)), value]   # 论坛超群几乎都是 -100…
        else:
            candidates = [value]
    else:
        candidates = [s]
    last = None
    for cand in candidates:
        try:
            entity = await bot.get_entity(cand)
            return entity
        except Exception as exc:
            last = exc
    if last is not None:
        raise last
    raise ValueError('unknown_button_forward.chat_ref 无法解析为群组，请检查机器人是否在该群')


async def ub_find_topic_id(bot, chat_entity, title):
    """名称只用于首次发现；重名或查询失败必须报错，不能当成不存在再创建。"""
    GetForumTopicsRequest = _forum_request("GetForumTopicsRequest")
    res = await bot(GetForumTopicsRequest(chat_entity, None, 0, 0, 100, q=str(title).strip()))
    matches = [getattr(t, 'id', None) for t in (getattr(res, 'topics', None) or [])
               if str(getattr(t, 'title', '')).strip() == str(title).strip() and getattr(t, 'id', None)]
    if len(matches) > 1:
        raise RuntimeError('topic_name_ambiguous: 请配置目标话题 ID')
    if getattr(res, 'count', 0) > len(getattr(res, 'topics', None) or []):
        raise RuntimeError('topic_lookup_incomplete: 请配置目标话题 ID')
    if matches:
        return matches[0]
    return None


async def ub_create_topic(bot, chat_entity, title):
    """定位/创建论坛话题，返回 message_thread_id（幂等，先找后建）。"""
    CreateForumTopicRequest = _forum_request("CreateForumTopicRequest")
    existing = await ub_find_topic_id(bot, chat_entity, title)
    if existing:
        return existing
    result = await bot(CreateForumTopicRequest(chat_entity, str(title)[:100]))
    topic_id = extract_topic_id(result)
    if not topic_id:
        raise RuntimeError('创建话题未返回 thread id（result=%s）；请确认群已开启论坛且机器人有管理话题权限'
                           % type(result).__name__)
    return topic_id


def ub_rpc_client(preferred=None):
    """话题查询/创建需 user 权限（bot 调 GetForumTopics 会被 BotMethodInvalid 拒绝）。
    优先用传入的账号 client，否则取任一在线账号 client；都不在线返回 None。"""
    if preferred is not None:
        return preferred
    for _cid, cl in (MultiAccountManager.active_clients or {}).items():
        try:
            if cl and cl.is_connected():
                return cl
        except Exception:
            continue
    return None


def ub_resolve_chat_via(bot=None):
    """注入给 manual handler 的 resolve_chat：强制用账号 client 解析，
    避免 bot 视角 entity 的 access_hash 传给账号 RPC 导致 ChannelInvalidError。"""
    async def _resolve(_client, ref):
        rpc = ub_rpc_client()
        return await ub_resolve_chat(rpc or _client, ref)
    return _resolve


def ub_create_topic_via(preferred=None, bot=None, lookup_only=False):
    """查询失败不创建、不切换身份重试；peer 在执行 RPC 的同一客户端解析。"""
    async def _create(_client, entity, title):
        rpc = ub_rpc_client(preferred) or _client or bot
        from telethon import utils
        peer = await ub_resolve_chat(rpc, utils.get_peer_id(entity))
        if lookup_only:
            return await ub_find_topic_id(rpc, peer, title)
        return await ub_create_topic(rpc, peer, title)
    return _create


def ub_config_getter():
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    return cfg.get('unknown_button_forward', {}) if isinstance(cfg, dict) else {}


def _at_analyze_config():
    """@分析 relay config, with the admin id injected for sender authorization."""
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    at = cfg.get('at_analyze', {}) if isinstance(cfg, dict) else {}
    at = dict(at) if isinstance(at, dict) else {}
    at.setdefault('admin_tg_id', SUPER_ADMIN_ID)
    return at


def monitor_sources_getter():
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    if 'monitor_sources' in cfg:
        return cfg['monitor_sources'] if isinstance(cfg['monitor_sources'], list) else []
    return None  # Until explicitly saved, keep account/task-local legacy filtering.


def personal_reply_rules_getter():
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    value = cfg.get('personal_replies', []) if isinstance(cfg, dict) else []
    return value if isinstance(value, list) else []


def personal_reply_templates_getter():
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    value = cfg.get('personal_reply_templates', []) if isinstance(cfg, dict) else []
    return value if isinstance(value, list) else []


# Group-dialog list is read on demand and cached briefly per account; Telegram
# only allows group enumeration through a user (not bot) client.
DIALOG_CACHE_TTL = 60.0
_dialog_cache = {}   # account_id -> {'ts': float, 'groups': [...]}


async def handle_personal_reply_dialogs(request):
    """List the selected account's Telegram groups so admins never hand-copy IDs."""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({'error': '未授权'}, status=401)
    if user.get('role') != 'admin':
        return web.json_response({'error': '仅管理员可获取群聊列表'}, status=403)
    account_id = str(request.query.get('account_id') or '').strip()
    if not account_id:
        return web.json_response({'error': '请先选择个人账号'}, status=400)
    client = MultiAccountManager.active_clients.get(account_id)
    if not client or not client.is_connected():
        return web.json_response({'error': '该账号当前未连接，请先启动账号'}, status=503)
    query = str(request.query.get('q') or '').strip().casefold()
    cache = _dialog_cache.get(account_id)
    now = time.monotonic()
    if not cache or now - cache['ts'] > DIALOG_CACHE_TTL:
        try:
            async def collect():
                groups = []
                async for dialog in client.iter_dialogs(limit=500):
                    if not getattr(dialog, 'is_group', False):
                        continue
                    groups.append({'chat_id': str(getattr(dialog, 'id', '')),
                                   'name': str(getattr(dialog, 'name', '') or '(无名称)'),
                                   'members': getattr(getattr(dialog, 'entity', None), 'participants_count', None)})
                return groups
            groups = await asyncio.wait_for(collect(), 30)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not cache:
                return web.json_response({'error': f'拉取群列表失败：{type(exc).__name__}'}, status=502)
            groups = cache['groups']  # serve the last good snapshot on a transient failure
        else:
            cache = {'ts': now, 'groups': groups}
            _dialog_cache[account_id] = cache
    watched = set()
    for rule in personal_reply_rules_getter():
        watched.update(identifiers(rule['chat']))
    results = []
    for group in cache['groups']:
        gid = str(group['chat_id'])
        if query and query not in group['name'].casefold() and query not in gid:
            continue
        results.append({**group, 'watched': bool(identifiers(gid) & watched)})
    results.sort(key=lambda row: (not row['watched'], -(row['members'] or 0), row['name']))
    return web.json_response({'groups': results, 'cached': bool(cache and now - cache['ts'] <= DIALOG_CACHE_TTL)})


async def handle_personal_reply_templates(request):
    """Named reusable reply presets, shared across accounts (admin only)."""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({'error': '未授权'}, status=401)
    if user.get('role') != 'admin':
        return web.json_response({'error': '仅管理员可管理回复模板'}, status=403)
    if request.method == 'GET':
        try:
            templates = validate_reply_templates(personal_reply_templates_getter())
        except (ValueError, TypeError) as exc:
            return web.json_response({'error': f'已保存的回复模板无效，已禁止覆盖：{type(exc).__name__}'}, status=500)
        return web.json_response({'templates': templates})
    try:
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {'templates'}:
            raise ValueError('请求须仅包含 templates')
        templates = validate_reply_templates(data['templates'])
    except (ValueError, TypeError) as exc:
        return web.json_response({'error': f'回复模板无效：{exc}'}, status=400)
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    cfg['personal_reply_templates'] = templates
    DataManager.write_json(SYSTEM_CONFIG_FILE, cfg)
    return web.json_response({'status': 'ok', 'templates': templates,
                              'message': '回复模板已保存，可在新规则中一键套用'})


async def handle_personal_replies(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({'error': '未授权'}, status=401)
    if user.get('role') != 'admin':
        return web.json_response({'error': '仅管理员可管理个人回复'}, status=403)
    if request.method == 'GET':
        try:
            rules = validate_reply_rules(personal_reply_rules_getter())
        except (ValueError, TypeError) as exc:
            return web.json_response({'error': f'已保存的个人回复配置无效，已禁止覆盖：{type(exc).__name__}'}, status=500)
        engine = MultiAccountManager.personal_reply_engine
        recent = engine.recent(20) if engine is not None else []
        interactions = engine.interactions(50) if engine is not None else []
        listeners = engine.listener_status() if engine is not None else {}
        accounts = [{'account_id': account_id, 'connected': client.is_connected(),
                     'handler_bound': account_id in MultiAccountManager.grab_handlers,
                     **listeners.get(account_id, {})}
                    for account_id, client in MultiAccountManager.active_clients.items()]
        return web.json_response({'rules': rules, 'timezone': 'Asia/Shanghai', 'default_daily_limit': 10,
                                  'default_delete_after': 0, 'recent': recent,
                                  'interactions': interactions, 'accounts': accounts})
    try:
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {'rules'}:
            raise ValueError('请求须仅包含 rules')
        rules = validate_reply_rules(data['rules'])
        account_ids = {str(a.get('id')) for a in DataManager.read_json(ACCOUNTS_FILE, [])}
        if any(row['account_id'] not in account_ids for row in rules):
            raise ValueError('个人回复规则绑定了不存在的账号')
    except (ValueError, TypeError) as exc:
        return web.json_response({'error': f'个人回复配置无效：{exc}'}, status=400)
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    cfg['personal_replies'] = rules
    DataManager.write_json(SYSTEM_CONFIG_FILE, cfg)
    return web.json_response({'status': 'ok', 'rules': rules,
                              'message': '个人回复规则已保存，使用绑定的个人账号热生效；每日次数按北京时间计算'})


def _flood_seconds(exc):
    """Telethon FloodWaitError exposes `.seconds`; duck-typed to avoid a hard import."""
    if type(exc).__name__ not in {'FloodWaitError', 'SlowModeWaitError'}:
        return None
    try:
        return max(1, int(getattr(exc, 'seconds', 0) or 0))
    except (TypeError, ValueError):
        return 1


async def resolve_cleanup_chat(client, chat):
    """Group-only resolution; never send numeric strings down the phone-number path."""
    normalized = reference(chat, bot=False)
    if normalized.lstrip('-').isdigit():
        value = int(normalized)
        candidates = [value] if value < 0 else [-int('100' + normalized), -value]
    else:
        candidates = [normalized]
    for candidate in candidates:
        try:
            peer = await asyncio.wait_for(client.get_input_entity(candidate), 5)
        except ValueError:
            continue
        if getattr(peer, 'chat_id', None) is not None:
            return peer
        if getattr(peer, 'channel_id', None) is not None:
            entity = await asyncio.wait_for(client.get_entity(peer), 5)
            if not getattr(entity, 'broadcast', False) and (getattr(entity, 'megagroup', False) or getattr(entity, 'gigagroup', False)):
                return peer
        raise ValueError('清理目标必须是群组，不能是频道或私聊')
    raise ValueError('无法解析群组：请检查该账号的群组访问权限或使用群组链接')


CLEANUP_PAGE_PAUSE = 1
MAX_CLEANUP_GROUPS = 20
MAX_CLEANUP_DAYS = 3650
CLEANUP_READ_BACKOFFS = (5, 30, 120)   # seconds: retry a failed read with exponential backoff
CLEANUP_READ_MAX_ATTEMPTS = 4          # 1 initial + 3 backoffs
CHAT_CLEANUP_JOBS = {}
CLEANUP_GROUP_SLOTS = asyncio.Semaphore(2)


def cleanup_plan(chats, days):
    if not isinstance(chats, list) or not 1 <= len(chats) <= MAX_CLEANUP_GROUPS:
        raise ValueError(f'请填写 1 至 {MAX_CLEANUP_GROUPS} 个群组')
    if days is not None and (type(days) is not int or not 1 <= days <= MAX_CLEANUP_DAYS):
        raise ValueError(f'最近天数须为 1 至 {MAX_CLEANUP_DAYS} 的整数')
    normalized = tuple(dict.fromkeys(reference(chat, bot=False) for chat in chats))
    return normalized, days


class CleanupHalt(Exception):
    def __init__(self, state, message, kind=None):
        super().__init__(message)
        self.state, self.kind = state, kind


class ChatCleanupGroup:
    def __init__(self, job, chat):
        self.job, self.chat, self.stop = job, chat, job.stop
        self.state, self.message = 'queued', '等待检查。'
        self.scanned = self.matched = self.deleted = 0
        self.wait_until = None
        self.inflight = False

    def ensure_running(self):
        self.job.ensure_running()

    def public(self):
        retry_after = max(0, int(self.wait_until - time.monotonic() + .999)) if self.wait_until else 0
        return {'chat': self.chat, 'status': self.state, 'message': self.message,
                'scanned': self.scanned, 'matched': self.matched, 'deleted': self.deleted,
                'retry_after': retry_after}


class ChatCleanupJob:
    def __init__(self, owner, account_id, chats, days):
        self.id = secrets.token_hex(12)
        self.owner, self.account_id = owner, account_id
        self.chats, self.days = chats, days
        self.chat = chats[0]
        self.groups = []
        self.requested_at = datetime.datetime.now(datetime.timezone.utc)
        self.cutoff = self.requested_at - datetime.timedelta(days=days) if days is not None else None
        self.state, self.message = 'queued', '已提交，等待核对账号和群组。'
        self.finished_at = None
        self.stop = asyncio.Event()
        self.stop_reason = None
        self.delete_lock = asyncio.Lock()

    @property
    def groups_total(self):
        return len(self.groups) or len(self.chats)

    @property
    def groups_done(self):
        return sum(group.state == 'complete' for group in self.groups)

    @property
    def scanned(self):
        return sum(group.scanned for group in self.groups)

    @property
    def matched(self):
        return sum(group.matched for group in self.groups)

    @property
    def deleted(self):
        return sum(group.deleted for group in self.groups)

    def public(self):
        groups = [group.public() for group in self.groups]
        retry_after = groups[0]['retry_after'] if len(groups) == 1 else 0
        return {'id': self.id, 'chat': self.chat, 'chats': list(self.chats), 'days': self.days,
                'groups': groups,
                'groups_done': self.groups_done, 'groups_total': self.groups_total,
                'status': self.state, 'message': self.message,
                'active': self.finished_at is None, 'stopping': self.stop.is_set(), 'retry_after': retry_after,
                'scanned': self.scanned, 'matched': self.matched, 'deleted': self.deleted}

    def ensure_running(self):
        if self.stop.is_set():
            raise CleanupHalt('stopped', self.stop_reason or '已停止，不会再撤回后续消息。')


async def _cleanup_delay(job, seconds):
    job.ensure_running()
    if seconds > 0:
        try:
            await asyncio.wait_for(job.stop.wait(), seconds)
        except asyncio.TimeoutError:
            pass
    job.ensure_running()


async def _cleanup_rpc(group, operation, before=None, *, stage='history', changing=False):
    # Retry only a known Telegram cooldown. Never replay an uncertain deletion.
    for attempt in range(3):
        if before:
            before()
        if changing:
            group.inflight = True
        try:
            return await asyncio.wait_for(operation(), 15)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            delay = _flood_seconds(exc)
            if delay is None:
                kind = type(exc).__name__
                logging.getLogger('history_cleanup').warning('群发言清理 RPC 未确认 stage=%s kind=%s', stage, kind)
                message = f'读取群历史失败（{kind}），该群未检查完。' if stage == 'history' else 'Telegram 请求未完成。'
                raise CleanupHalt('failed', message, kind) from None
            if changing:
                group.inflight = False  # Explicit flood wait declined the mutation.
            if attempt == 2:
                raise CleanupHalt('failed', f'Telegram 多次限流，已停止；至少等待 {delay} 秒后再试。') from None
            group.state, group.wait_until = 'waiting', time.monotonic() + delay
            group.message = 'Telegram 限流，等待后继续检查本群。'
            await _cleanup_delay(group, delay)
            group.state, group.wait_until = 'running', None
            group.message = '正在逐页检查群历史。'


async def clean_account_chat_history(client, peer, peer_id, account_tg_id, group, verify_binding):
    """Walk the group's visible history using an exclusive, descending message ID cursor."""
    job = group.job
    offset = 0
    page_limit = 100
    previous_date = None
    backoffs = globals().get('CLEANUP_READ_BACKOFFS', (5, 30, 120))
    max_attempts = globals().get('CLEANUP_READ_MAX_ATTEMPTS', 4)
    if backoffs == (0, 0, 0):
        backoffs = ()

    def before():
        job.ensure_running()
        verify_binding()

    while True:
        # No sender search or media filter: both are incomplete for this task.
        # Reads may hit a transient server-side difference fault (Telethon reports this
        # as ValueError in the updates log). Retry with exponential backoff so a large
        # "all visible history" sweep does not abandon the group on the first blip.
        rows = None
        for attempt in range(1, max_attempts + 1):
            try:
                rows = await _cleanup_rpc(group, lambda: client.get_messages(peer, limit=page_limit, offset_id=offset), before)
                break
            except CleanupHalt as exc:
                if exc.kind not in {'ValueError', 'TimeoutError', 'ConnectionError', 'OSError'}:
                    raise
                if attempt == max_attempts:
                    raise
                backoff = backoffs[attempt - 1] if attempt - 1 < len(backoffs) else (backoffs[-1] if backoffs else 0)
                # Keep the page at 50 for the next attempt so we stay well under any per-call pressure.
                page_limit = 50
                group.state, group.wait_until = 'waiting', time.monotonic() + backoff
                group.message = f'群历史读取暂时失败，约 {backoff} 秒后自动重试（第 {attempt}/{max_attempts - 1} 次重试，页 {page_limit}）。'
                try:
                    await _cleanup_delay(group, backoff)
                except CleanupHalt:
                    raise
                group.state, group.wait_until = 'running', None
        before()
        group.message = '正在逐页检查群历史。'
        if not isinstance(rows, (list, tuple)):
            raise CleanupHalt('failed', 'Telegram 未返回可核对的群历史，已停止。')
        if not rows:
            return
        row_ids = [getattr(message, 'id', None) for message in rows]
        if (len(row_ids) > page_limit or any(type(i) is not int or i <= 0 or (offset and i >= offset) for i in row_ids)
                or any(a <= b for a, b in zip(row_ids, row_ids[1:]))):
            raise CleanupHalt('failed', 'Telegram 返回的历史分页未能继续核对，已停止。')
        # Save the next offset before deletion, even when this entire page is removed.
        offset = row_ids[-1]
        page = list(zip(row_ids, rows))
        reached_cutoff = False
        if job.cutoff is not None:
            dates = [getattr(m, 'date', None) for m in rows]
            if any(not isinstance(d, datetime.datetime) or d.utcoffset() is None for d in dates):
                raise CleanupHalt('failed', '无法确认消息时间，已停止按日期清理。')
            if ((previous_date is not None and dates[0] > previous_date)
                    or any(a < b for a, b in zip(dates, dates[1:]))):
                raise CleanupHalt('failed', '无法核对群历史的时间顺序，已停止。')
            previous_date = dates[-1]
            reached_cutoff = previous_date < job.cutoff
            page = [entry for entry, d in zip(page, dates) if job.cutoff <= d <= job.requested_at]
        ids = [i for i, m in page
               if getattr(m, 'chat_id', None) == peer_id and getattr(m, 'sender_id', None) == account_tg_id
               and getattr(m, 'action', None) is None]
        group.scanned += len(rows)
        group.matched += len(ids)
        if ids:
            # Parallel reads, but only one delete/readback batch per account.
            async with job.delete_lock:
                try:
                    await _cleanup_rpc(group, lambda: client.delete_messages(peer, ids, revoke=True),
                                       before, stage='revoke', changing=True)
                    visible = await _cleanup_rpc(group, lambda: client.get_messages(peer, ids=ids),
                                                 verify_binding, stage='readback')
                    if (not isinstance(visible, (list, tuple)) or len(visible) != len(ids)
                            or any(m is not None and (getattr(m, 'id', None) != i or getattr(m, 'chat_id', None) != peer_id)
                                   for i, m in zip(ids, visible))):
                        raise CleanupHalt('uncertain', 'Telegram 回读未能核对本批结果。')
                    group.deleted += sum(m is None for m in visible)
                    group.inflight = False
                    if any(m is not None for m in visible):
                        raise CleanupHalt('failed', '本批仍有消息可见，未继续处理更早历史。')
                finally:
                    if group.inflight:
                        job.stop.set()  # Signal before releasing the account's delete lock.
        if reached_cutoff:
            return
        await _cleanup_delay(group, CLEANUP_PAGE_PAUSE)


def owned_cleanup_account(account_id, owner):
    return next((row for row in DataManager.read_json(ACCOUNTS_FILE, [])
                 if str(row.get('id')) == account_id and row.get('owner') == owner), None)


async def _run_cleanup_group(group, client, peer, peer_id, tg_id, verify_binding):
    job = group.job
    try:
        while CLEANUP_GROUP_SLOTS.locked():
            await _cleanup_delay(group, .25)
        job.ensure_running()
        async with CLEANUP_GROUP_SLOTS:
            job.ensure_running()
            group.state, group.message = 'running', '正在逐页检查群历史。'
            await clean_account_chat_history(client, peer, peer_id, tg_id, group, verify_binding)
            group.state = 'complete'
            group.message = '已检查完。' if group.deleted else '已检查完，未找到可确认归属的本人发言。'
    except asyncio.CancelledError:
        group.state, group.message = 'stopped', '服务中断，该群未完成。'
        raise
    except CleanupHalt as exc:
        group.state, group.message = exc.state, str(exc)
        if exc.state == 'stopped':
            job.stop_reason = job.stop_reason or str(exc)
            job.stop.set()
    except Exception as exc:
        logging.getLogger('history_cleanup').warning('群发言清理停止 kind=%s', type(exc).__name__)
        group.state, group.message = 'failed', '该群发生异常，未检查完。'
    finally:
        group.wait_until = None
        if group.inflight:
            group.state, group.message = 'uncertain', '最后一批撤回结果未确认，已停止，未自动重试。'
            job.stop.set()


async def run_chat_cleanup_job(job, client, tg_id):
    def verify_binding():
        try:
            account = owned_cleanup_account(job.account_id, job.owner)
        except (OSError, ValueError, TypeError):
            raise CleanupHalt('stopped', '暂时无法核实账号绑定，已停止。') from None
        if (not account or str(account.get('tg_id')) != str(tg_id)
                or MultiAccountManager.active_clients.get(job.account_id) is not client or not client.is_connected()):
            raise CleanupHalt('stopped', '账号绑定或连接发生变化，已停止。')

    try:
        job.ensure_running()
        verify_binding()
        me = await asyncio.wait_for(client.get_me(), 15)
        if getattr(me, 'id', None) != tg_id or getattr(me, 'bot', False):
            raise CleanupHalt('failed', '当前 Telegram 会话身份与所选账号不符，未撤回任何消息。')
        # Resolve every group before the first deletion; two aliases resolving
        # to the same peer must not scan (or act on) the same group twice.
        resolved = {}
        for chat in job.chats:
            job.ensure_running()
            verify_binding()
            job.chat = chat
            peer = await resolve_cleanup_chat(client, chat)
            peer_id = await asyncio.wait_for(client.get_peer_id(peer), 5)
            if type(peer_id) is not int or peer_id >= 0:
                raise CleanupHalt('failed', '无法核实目标群组，未撤回任何消息。')
            resolved.setdefault(peer_id, (chat, peer))
        work = [(ChatCleanupGroup(job, chat), peer_id, peer) for peer_id, (chat, peer) in resolved.items()]
        job.groups = [group for group, _, _ in work]
        job.chat = job.groups[0].chat
        job.state, job.message = 'running', '正在检查所选群，每个群分别显示结果。'
        await asyncio.gather(*(_run_cleanup_group(group, client, peer, peer_id, tg_id, verify_binding)
                               for group, peer_id, peer in work))
        if job.stop.is_set():
            job.state, job.message = 'stopped', job.stop_reason or '已停止，不会再撤回后续消息。'
        elif job.groups_done == job.groups_total:
            job.state = 'complete'
            scope = '已扫描到所选群可见历史的起点' if job.days is None else f'已核对所选群最近 {job.days} 天的历史'
            job.message = scope + ('。' if job.deleted else '，未找到可确认归属的本人发言。')
        else:
            job.state = 'partial' if job.groups_done else 'failed'
            job.message = job.groups[0].message if job.groups_total == 1 else '部分群未检查完，请查看各群结果。'
    except asyncio.CancelledError:
        job.state, job.message = 'stopped', '服务中断，任务已停止。'
        raise
    except CleanupHalt as exc:
        job.state, job.message = exc.state, str(exc)
    except ValueError:
        job.state, job.message = 'failed', '无法核实群组。请确认填写的是该账号可访问的群，而不是频道或私聊。'
    except Exception as exc:
        logging.getLogger('history_cleanup').warning('群发言清理停止 kind=%s', type(exc).__name__)
        job.state, job.message = 'failed', '暂时无法核实 Telegram 账号或群组，任务未完成。'
    finally:
        if any(group.inflight for group in job.groups):
            job.state, job.message = 'uncertain', '最后一批撤回结果未确认，已停止，未自动重试。'
        job.finished_at = time.monotonic()
        logging.getLogger('history_cleanup').info('群发言清理结束 status=%s scanned=%d matched=%d deleted=%d',
                                                  job.state, job.scanned, job.matched, job.deleted)


async def handle_clean_account_chat(request):
    user = AuthManager.authenticate_request(request)
    if not user or not user.get('username'):
        return web.json_response({'error': '登录已失效，请重新登录'}, status=401)
    owner = user['username']
    try:
        data = await request.json()
        if not isinstance(data, dict) or data.get('confirm') is not True:
            raise ValueError('必须明确勾选确认，并提供账号与群组')
        if set(data) == {'account_id', 'chat', 'confirm'}:
            chats, days = cleanup_plan([data['chat']], None)
        elif set(data) == {'account_id', 'chats', 'days', 'confirm'}:
            chats, days = cleanup_plan(data['chats'], data['days'])
        else:
            raise ValueError('请明确提供账号、群组及时间范围')
        account_id = str(data['account_id']).strip()
        account = owned_cleanup_account(account_id, owner)
        if not account:
            return web.json_response({'error': '只能清理自己绑定的 Telegram 账号发言'}, status=403)
        current = CHAT_CLEANUP_JOBS.get(account_id)
        if current and current.finished_at is None:
            if current.owner == owner and current.chats == chats and current.days == days:
                return web.json_response({'job': current.public()}, status=202)
            return web.json_response({'error': '该账号已有清理任务，请先查看任务进度。'}, status=409)
        client = MultiAccountManager.active_clients.get(account_id)
        if not client or not client.is_connected():
            raise ValueError('账号当前未连接')
        bound_id = str(account.get('tg_id') or '')
        if not re.fullmatch(r'[1-9][0-9]{0,18}', bound_id):
            raise ValueError('无法确认绑定的 Telegram 身份，请检查账号绑定')
        active = sum(j.finished_at is None for j in CHAT_CLEANUP_JOBS.values())
        if active >= 2:
            return web.json_response({'error': '后台清理任务已满，请等待现有任务结束。'}, status=429)
        finished = sorted((j.finished_at, a) for a, j in CHAT_CLEANUP_JOBS.items() if j.finished_at is not None)
        cutoff = time.monotonic() - 3600
        for at, a in finished:
            if at < cutoff or len(CHAT_CLEANUP_JOBS) >= 64:
                CHAT_CLEANUP_JOBS.pop(a)
        job = ChatCleanupJob(owner, account_id, chats, days)
        CHAT_CLEANUP_JOBS[account_id] = job
        # Register before scheduling. No Telegram I/O or deletion is awaited by the web request.
        job.task = asyncio.create_task(run_chat_cleanup_job(job, client, int(bound_id)))
        return web.json_response({'job': job.public()}, status=202)
    except (ValueError, TypeError) as exc:
        return web.json_response({'error': str(exc)}, status=400)


async def handle_chat_cleanup_preset(request):
    user = AuthManager.authenticate_request(request)
    if not user or not user.get('username'):
        return web.json_response({'error': '登录已失效，请重新登录'}, status=401)
    owner = user['username']
    try:
        saving = request.method == 'POST'
        if saving:
            data = await request.json()
            if not isinstance(data, dict) or set(data) != {'account_id', 'chats', 'days'}:
                raise ValueError('请提供账号、群组及时间范围')
            account_id = str(data['account_id']).strip()
            chats, days = cleanup_plan(data['chats'], data['days'])
        else:
            account_id = request.query.get('account_id', '')
        account = owned_cleanup_account(account_id, owner)
        if not account:
            return web.json_response({'error': '只能读取或保存本人绑定账号的清理设置'}, status=403)
        tg_id = str(account.get('tg_id') or '')
        if not re.fullmatch(r'[1-9][0-9]{0,18}', tg_id):
            raise ValueError('无法确认绑定的 Telegram 身份')
        presets = DataManager.read_json(CHAT_CLEANUP_PRESETS_FILE, {})
        if not isinstance(presets, dict):
            raise ValueError('清理设置格式有误，原文件未覆盖')
        if saving:
            preset = {'chats': list(chats), 'days': days}
            presets[account_id] = {**preset, 'owner': owner, 'tg_id': tg_id}
            DataManager.write_json(CHAT_CLEANUP_PRESETS_FILE, presets)
        else:
            row = presets.get(account_id)
            preset = None
            if isinstance(row, dict) and row.get('owner') == owner and row.get('tg_id') == tg_id:
                if 'days' not in row:
                    raise ValueError('清理设置缺少时间范围')
                chats, days = cleanup_plan(row.get('chats'), row['days'])
                preset = {'chats': list(chats), 'days': days}
        return web.json_response({'preset': preset}, headers={'Cache-Control': 'no-store'})
    except (ValueError, TypeError) as exc:
        return web.json_response({'error': str(exc)}, status=400)
    except OSError:
        return web.json_response({'error': '暂时无法保存清理设置，请稍后再试'}, status=503)


async def handle_chat_cleanup_inspect(request):
    """Read-only sender-identity inspector. Fetches a small recent slice of a group and
    reports how this account's own messages are labelled (sender_id, out flag, sender type),
    plus whether 'search own messages' is available. Never deletes anything."""
    user = AuthManager.authenticate_request(request)
    if not user or not user.get('username'):
        return web.json_response({'error': '登录已失效，请重新登录'}, status=401)
    owner = user['username']
    try:
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {'account_id', 'chat', 'limit'}:
            raise ValueError('请提供账号、群组和条数')
        limit = int(data.get('limit') or 50)
        if not 1 <= limit <= 200:
            raise ValueError('条数须为 1–200')
        chats, _ = cleanup_plan([data['chat']], None)
    except (ValueError, TypeError):
        return web.json_response({'error': '请提供账号、群组与 1–200 条数'}, status=400)
    account_id = str(data['account_id']).strip()
    account = owned_cleanup_account(account_id, owner)
    if not account:
        return web.json_response({'error': '只能核对本人绑定账号'}, status=403)
    tg_id = str(account.get('tg_id') or '')
    client = MultiAccountManager.active_clients.get(account_id)
    if not client or not client.is_connected():
        return web.json_response({'error': '账号当前未连接'}, status=409)
    try:
        peer = await resolve_cleanup_chat(client, chats[0])
        rows = await asyncio.wait_for(client.get_messages(peer, limit=limit), 30)
    except Exception as exc:
        return web.json_response({'error': f'读取群历史失败（{type(exc).__name__}）：{exc}'}, status=502)
    if not isinstance(rows, (list, tuple)):
        rows = []
    seen = {}
    own_count = 0
    for m in rows:
        sid = getattr(m, 'sender_id', None)
        key = str(sid)
        out = bool(getattr(m, 'out', False))
        sender_type = type(getattr(m, 'sender', None)).__name__
        if sid and str(sid) == tg_id:
            own_count += 1
        seen.setdefault(key, {'sender_id': sid, 'out': out, 'sender_type': sender_type, 'count': 0})
        seen[key]['count'] += 1
    sample = sorted(seen.values(), key=lambda x: -x['count'])[:20]
    return web.json_response({
        'account_id': account_id, 'tg_id': tg_id, 'chat_ref': chats[0],
        'fetched': len(rows), 'own_messages_in_sample': own_count,
        'sender_profiles': sample,
        'note': '仅只读核对发送者身份，不删除任何消息；own_messages_in_sample 为抽样中 sender_id 等于账号 tg_id 的条数。',
    }, headers={'Cache-Control': 'no-store'})


async def handle_chat_cleanup_search(request):
    """List this account's own messages in a group via messages.search(from_id=self), which
    avoids the full-group difference path that currently errors. Read-only; deletion is done
    separately by the normal cleanup job so ownership is re-verified before any revoke."""
    user = AuthManager.authenticate_request(request)
    if not user or not user.get('username'):
        return web.json_response({'error': '登录已失效，请重新登录'}, status=401)
    owner = user['username']
    try:
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {'account_id', 'chat', 'limit'}:
            raise ValueError('请提供账号、群组和条数')
        limit = int(data.get('limit') or 50)
        if not 1 <= limit <= 100:
            raise ValueError('条数须为 1–100')
        chats, _ = cleanup_plan([data['chat']], None)
    except (ValueError, TypeError):
        return web.json_response({'error': '请提供账号、群组与 1–100 条数'}, status=400)
    account_id = str(data['account_id']).strip()
    account = owned_cleanup_account(account_id, owner)
    if not account:
        return web.json_response({'error': '只能核对本人绑定账号'}, status=403)
    client = MultiAccountManager.active_clients.get(account_id)
    if not client or not client.is_connected():
        return web.json_response({'error': '账号当前未连接'}, status=409)
    try:
        from telethon.tl.functions.messages import SearchRequest
        from telethon.tl.types import InputMessagesFilterEmpty, InputPeerUser
        peer = await resolve_cleanup_chat(client, chats[0])
        me = await asyncio.wait_for(client.get_me(), 15)
        self_peer = InputPeerUser(me.id, me.access_hash)
        res = await asyncio.wait_for(client(
            SearchRequest(peer=peer, q='', filter=InputMessagesFilterEmpty(),
                          min_date=None, max_date=None, offset_id=0, add_offset=0,
                          limit=limit, max_id=0, min_id=0, hash=0, from_id=self_peer)), 30)
        msgs = list(getattr(res, 'messages', []) or [])
    except Exception as exc:
        return web.json_response({'error': f'搜索本人消息失败（{type(exc).__name__}）：{exc}'}, status=502)
    rows = [{'id': m.id, 'sender_id': str(getattr(m, 'sender_id', None)),
             'out': bool(getattr(m, 'out', False)), 'date': str(getattr(m, 'date', None))}
            for m in msgs]
    return web.json_response({'account_id': account_id, 'chat_ref': chats[0],
                             'own_messages_found': len(rows), 'messages': rows,
                             'note': '只读列出本人消息，未删除；确认后由清理任务执行撤回。'},
                            headers={'Cache-Control': 'no-store'})


async def handle_chat_cleanup_resolve(request):
    """Read-only peer resolution for saved/typed group references. Never reads history or
    deletes anything; it only reports which real peer an account resolves each reference to,
    so the user can tell whether a bare number and a link point at the same group."""
    user = AuthManager.authenticate_request(request)
    if not user or not user.get('username'):
        return web.json_response({'error': '登录已失效，请重新登录'}, status=401)
    owner = user['username']
    try:
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {'account_id', 'chats'}:
            raise ValueError('请提供账号和要核对的群组列表')
        chats, _ = cleanup_plan(data['chats'], None)
    except (ValueError, TypeError):
        return web.json_response({'error': '请提供账号与 1 至 20 个群组'}, status=400)
    account_id = str(data['account_id']).strip()
    if not owned_cleanup_account(account_id, owner):
        return web.json_response({'error': '只能核对本人绑定账号的群组'}, status=403)
    client = MultiAccountManager.active_clients.get(account_id)
    if not client or not client.is_connected():
        return web.json_response({'error': '账号当前未连接，请稍后再核对'}, status=409)
    results = []
    for chat in chats:
        item = {'ref': chat, 'normalized': reference(chat, bot=False), 'peer_id': None, 'error': None}
        try:
            peer = await resolve_cleanup_chat(client, chat)
            item['peer_id'] = await asyncio.wait_for(client.get_peer_id(peer), 15)
        except Exception as exc:
            item['error'] = f'{type(exc).__name__}: {exc}'
        results.append(item)
    return web.json_response({'results': results}, headers={'Cache-Control': 'no-store'})


async def handle_chat_cleanup_status(request):
    user = AuthManager.authenticate_request(request)
    if not user or not user.get('username'):
        return web.json_response({'error': '登录已失效，请重新登录'}, status=401)
    account_id = request.query.get('account_id', '')
    if not owned_cleanup_account(account_id, user['username']):
        return web.json_response({'error': '只能查看本人绑定账号的清理任务'}, status=403)
    job = CHAT_CLEANUP_JOBS.get(account_id)
    return web.json_response({'job': job.public() if job and job.owner == user['username'] else None},
                             headers={'Cache-Control': 'no-store'})


async def handle_stop_chat_cleanup(request):
    user = AuthManager.authenticate_request(request)
    if not user or not user.get('username'):
        return web.json_response({'error': '登录已失效，请重新登录'}, status=401)
    try:
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {'account_id', 'job_id'}:
            raise ValueError
    except (ValueError, TypeError):
        return web.json_response({'error': '缺少账号或待停止的任务'}, status=400)
    account_id = str(data['account_id']).strip()
    if not owned_cleanup_account(account_id, user['username']):
        return web.json_response({'error': '只能停止本人绑定账号的清理任务'}, status=403)
    job = CHAT_CLEANUP_JOBS.get(account_id)
    if not job or job.owner != user['username'] or job.id != data['job_id']:
        return web.json_response({'error': '任务已变化，请先刷新进度'}, status=409)
    if job.finished_at is None:
        job.stop.set()
    return web.json_response({'job': job.public()})


async def shutdown_chat_cleanup_jobs(_app):
    active = [job for job in CHAT_CLEANUP_JOBS.values() if job.finished_at is None]
    if not active:
        return
    for job in active:
        job.stop.set()
    tasks = [job.task for job in active]
    _, pending = await asyncio.wait(tasks, timeout=20)
    for task in pending:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def handle_monitor_sources(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({'error': '未授权'}, status=401)
    if user.get('role') != 'admin':
        return web.json_response({'error': '仅管理员可管理监控来源'}, status=403)
    if request.method == 'GET':
        cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
        sources = monitor_sources_getter()
        if sources is None:
            sources = task_sources(DataManager.read_json(CUSTOM_TASKS_FILE, []))
        return web.json_response({'sources': sources, 'legacy': 'monitor_sources' not in cfg})
    try:
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {'sources'}:
            raise ValueError('请求须仅包含 sources')
        sources = validate_sources(data['sources'])
    except (ValueError, TypeError):
        return web.json_response({'error': '监控配置无效：每组填一个群与至少一个机器人，不允许重复群；最多100组'}, status=400)
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    cfg['monitor_sources'] = sources
    DataManager.write_json(SYSTEM_CONFIG_FILE, cfg)
    return web.json_response({'status': 'ok', 'sources': sources, 'message': '监控来源已保存，群组与机器人逐组匹配（热生效）'})


async def ub_persist(resolved):
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    fwd = cfg.get('unknown_button_forward')
    if not isinstance(fwd, dict):
        fwd = {}
        cfg['unknown_button_forward'] = fwd
    stored = dict(fwd.get('resolved') or {})
    stored.update(resolved)
    fwd['resolved'] = stored
    DataManager.write_json(SYSTEM_CONFIG_FILE, cfg)


async def probe_forum_topics(bot=None):
    """启动时用账号客户端（user 权限）列出本项目目标群真实话题，落盘供核实/下拉，不阻塞启动。"""
    try:
        rpc = ub_rpc_client()
        if rpc is None:
            print("⚠ 话题探测跳过：无在线账号客户端（bot 无话题查询权限）")
            return
        cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
        refs = set()
        for key in ("unknown_button_forward", "manual_submit"):
            sec = cfg.get(key)
            if isinstance(sec, dict) and str(sec.get("chat_ref") or '').strip():
                refs.add(str(sec.get("chat_ref")).strip())
        if not refs:
            return
        out = {}
        for ref in refs:
            try:
                entity = await asyncio.wait_for(ub_resolve_chat(rpc, ref), timeout=15)
                GetForumTopicsRequest = _forum_request("GetForumTopicsRequest")
                res = await rpc(GetForumTopicsRequest(entity, None, 0, 0, 100))
                out[ref] = [{"id": getattr(t, 'id', None), "title": str(getattr(t, 'title', ''))}
                            for t in (getattr(res, 'topics', None) or []) if getattr(t, 'id', None)]
            except Exception as exc:
                out[ref] = {"error": type(exc).__name__ + ': ' + str(exc)[:120]}
        path = os.path.join(DATA_DIR, "forum_topics.json")
        fd, tmp = tempfile.mkstemp(dir=DATA_DIR, prefix='.ftopics.')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                json.dump(out, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        print("✅ 已探测目标群真实话题并写入 data/forum_topics.json（%d 个群）" % len(out))
    except Exception as exc:
        print("⚠ 话题探测失败（不影响启动）: %s" % type(exc).__name__)


def init_system_config():
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    changed = False

    # 平滑兼容旧版根目录下的 sign_config.json
    legacy_sign_config = os.path.join(BASE_DIR, "sign_config.json")
    if os.path.exists(legacy_sign_config):
        try:
            with open(legacy_sign_config, "r", encoding="utf-8") as f:
                old_c = json.load(f)
                for k in ["ai_vision_api_base", "ai_vision_api_key", "ai_vision_model", "ai_vision_timeout"]:
                    if k in old_c and k not in cfg:
                        cfg[k] = old_c[k]
                        changed = True
        except Exception:
            pass

    if "ai_vision_api_base" not in cfg:
        cfg["ai_vision_api_base"] = os.getenv("AI_VISION_API_BASE", "https://apihub.agnes-ai.com/v1")
        changed = True
    if "ai_vision_api_key" not in cfg:
        cfg["ai_vision_api_key"] = os.getenv("AI_VISION_API_KEY", os.getenv("ABC1_AI_API_KEY", ""))
        changed = True
    if "ai_vision_model" not in cfg:
        cfg["ai_vision_model"] = os.getenv("AI_VISION_MODEL", "agnes-2.0-flash")
        changed = True
    if "ai_vision_timeout" not in cfg:
        cfg["ai_vision_timeout"] = 15
        changed = True
    # 未识别按钮分析转发：新安装默认关闭，配置目标群后再启用。
    fwd = cfg.get("unknown_button_forward")
    if not isinstance(fwd, dict):
        fwd = {}
        cfg["unknown_button_forward"] = fwd
    fwd_defaults = {"enabled": False, "chat_ref": "", "packet_topic_name": "红包",
                    "nonpacket_topic_name": "非红包", "dedup": True, "max_per_hour": 20,
                    "auto_create": False, "resolved": {}}
    for key, value in fwd_defaults.items():
        if key not in fwd:
            fwd[key] = value
            changed = True
    # 手动提交：群内“回复消息 + @提交”→ 通知机器人分析并发到指定话题。
    msub = cfg.get("manual_submit")
    if not isinstance(msub, dict):
        msub = {}
        cfg["manual_submit"] = msub
    msub_defaults = {"enabled": False, "chat_ref": "", "topic_name": "手动提交",
                     "max_per_hour": 60, "records_file": os.path.join(DATA_DIR, "manual_submit_records.json")}
    for key, value in msub_defaults.items():
        if key not in msub:
            msub[key] = value
            changed = True
    # @分析：回复消息 + @分析 -> 管理员账号把机读 JSON 转发到广告机器人记录群。
    at = cfg.get("at_analyze")
    if not isinstance(at, dict):
        at = {}
        cfg["at_analyze"] = at
    at_defaults = {"enabled": False, "target": "", "account": "",
                   "max_per_hour": 60}
    for key, value in at_defaults.items():
        if key not in at:
            at[key] = value
            changed = True
    if changed:
        DataManager.write_json(SYSTEM_CONFIG_FILE, cfg)
    return cfg

def init_default_accounts():
    accounts = DataManager.read_json(ACCOUNTS_FILE, [])
    # Use a generic first-run session name; never ship a live session file.
    has_admin_account = any(a.get("id") == "acc_admin_primary" for a in accounts)
    session_file_name = "default_tg_session"
    legacy_session_path = os.path.join(BASE_DIR, f"{session_file_name}.session")

    if not has_admin_account and (os.path.exists(legacy_session_path) or not accounts):
        admin_acc = {
            "id": "acc_admin_primary",
            "owner": "admin",
            "name": "Primary Telegram account",
            "phone": PHONE_NUMBER,
            "tg_id": SUPER_ADMIN_ID,
            "session_file": session_file_name,
            "is_active": True,
            "is_primary": True,
            "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
        accounts.insert(0, admin_acc)
        DataManager.write_json(ACCOUNTS_FILE, accounts)
        print("✅ 已注册默认 Telegram 主账号")

    # 平滑继承旧版根目录 custom_tasks.json
    legacy_tasks_file = os.path.join(BASE_DIR, "custom_tasks.json")
    if os.path.exists(legacy_tasks_file) and not os.path.exists(CUSTOM_TASKS_FILE):
        try:
            with open(legacy_tasks_file, "r", encoding="utf-8") as f:
                old_tasks = json.load(f)
                for t in old_tasks:
                    if not t.get("account_id"):
                        t["account_id"] = "acc_admin_primary"
                DataManager.write_json(CUSTOM_TASKS_FILE, old_tasks)
                print(f"✅ 已平滑继承旧版 {len(old_tasks)} 个签到任务至多账号中枢")
        except Exception as e:
            print(f"继承旧版签到任务异常: {e}")

    # 初始化抢红包规则
    rules = DataManager.read_json(GRAB_RULES_FILE, {})
    if "acc_admin_primary" not in rules:
        # 优先读取旧版 sign_config.json 中的抢红包设定
        old_words = ["1", "哈哈", "6", "摸鱼", "滴滴", "抢"]
        old_pre_speak = False
        old_auto_delete = False
        old_delete_delay = 0
        legacy_cfg_path = os.path.join(BASE_DIR, "sign_config.json")
        if os.path.exists(legacy_cfg_path):
            try:
                with open(legacy_cfg_path, "r", encoding="utf-8") as f:
                    _sc = json.load(f)
                    if _sc.get("trigger_words"): old_words = _sc.get("trigger_words")
                    old_pre_speak = _sc.get("enable_pre_speak", False)
                    old_auto_delete = _sc.get("enable_auto_delete", False)
                    old_delete_delay = _sc.get("delete_delay", 0)
            except Exception:
                pass

        rules["acc_admin_primary"] = {
            "account_id": "acc_admin_primary",
            "enable_repeat": False,
            "target_chats": [],
            "target_bots": [],
            "button_keywords": ["开", "领", "抢", "红包", "点击领取"],
            "trigger_words": old_words,
            "enable_pre_speak": old_pre_speak,
            "enable_auto_delete": old_auto_delete,
            "delete_delay": old_delete_delay
        }
    # 词表配置迁移：为每个账号规则补齐可配置词表（默认初值=原内置词，后台可改可清空）。
    migrated = False
    for _acc, _rule in rules.items():
        before = json.dumps(_rule, sort_keys=True) if isinstance(_rule, dict) else None
        if isinstance(_rule, dict):
            seed_word_defaults(_rule)
        if isinstance(_rule, dict) and json.dumps(_rule, sort_keys=True) != before:
            migrated = True
    if migrated or "acc_admin_primary" not in rules:
        DataManager.write_json(GRAB_RULES_FILE, rules)
    # 各任务各自设置：把账号规则中各红包任务缺少的配置补进任务自身（只补缺失，不覆盖任务显式值；幂等）。
    task_rules = DataManager.read_json(GRAB_RULES_FILE, {})
    tasks_now = DataManager.read_json(CUSTOM_TASKS_FILE, [])
    tasks_migrated = False
    for t in tasks_now:
        if isinstance(t, dict) and t.get("type", "sign") == "grab":
            before = json.dumps(t, sort_keys=True, ensure_ascii=False)
            migrate_task_from_rule(t, task_rules.get(t.get("account_id"), {}))
            if json.dumps(t, sort_keys=True, ensure_ascii=False) != before:
                tasks_migrated = True
    if tasks_migrated:
        DataManager.write_json(CUSTOM_TASKS_FILE, tasks_now)


def init_default_tasks():
    tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])
    # 兼容老签到任务，若无 type 则赋予 sign
    for t in tasks:
        if "type" not in t:
            t["type"] = "sign"
        if not t.get("owner"):
            t["owner"] = "admin"

    # 移除旧的“emos 专属抢红包”默认任务（用户已改用普通抢红包任务）；幂等
    before = len(tasks)
    tasks = [t for t in tasks if t.get("id") != "task_emos_grab"]
    if len(tasks) != before:
        print("✅ 已移除旧的 emos 专属抢红包默认任务")
    DataManager.write_json(CUSTOM_TASKS_FILE, tasks)

init_system_config()
init_default_accounts()
init_default_tasks()

# ==================== 全局多模态 AI 视觉与一言引擎 ====================
async def fetch_hitokoto():
    urls = [
        "https://v1.hitokoto.cn/?c=a&c=b&c=c&c=d&c=h&c=i",
        "https://international.v1.hitokoto.cn/?c=a&c=b&c=c&c=d&c=h&c=i"
    ]
    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'application/json'
        }
        async with aiohttp.ClientSession(headers=headers) as session:
            for url in urls:
                try:
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=3)) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            word = (data.get('hitokoto') or '').strip().replace("\n", " ").replace("\r", "")
                            if len(word) > 10:
                                word = word[:10]
                            if word:
                                return word
                except Exception:
                    continue
    except Exception:
        pass
    return random.choice(FALLBACK_HITOKOTO)

async def call_ai_vision(image_bytes, options, caption="", custom_prompt=""):
    """所有账号共享全局 AI 视觉中枢配置"""
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    api_base = (cfg.get("ai_vision_api_base") or os.getenv("AI_VISION_API_BASE", "https://apihub.agnes-ai.com/v1")).rstrip("/")
    api_key = (cfg.get("ai_vision_api_key") or os.getenv("AI_VISION_API_KEY", "")).strip()
    model = (cfg.get("ai_vision_model") or os.getenv("AI_VISION_MODEL", "agnes-2.0-flash")).strip()
    timeout_sec = int(cfg.get("ai_vision_timeout", 15))

    if not api_key:
        raise ValueError("管理员未在后台配置全局 AI 视觉 API Key！请通知管理员在后台完成配置。")

    base64_img = base64.b64encode(image_bytes).decode('utf-8')
    url = f"{api_base}/chat/completions"

    prompt_text = (
        "你是一个高精度的验证码与图像识别助手。请仔细观察图片中的核心事物/场景/服装/物品，并从以下给定的候选项列表中，挑选出与图中事物最匹配的一项。\n\n"
    )
    if caption:
        prompt_text += f"【机器人题目说明】: {caption}\n"
    if custom_prompt:
        prompt_text += f"【自定义补充指令】: {custom_prompt}\n"

    prompt_text += (
        f"【候选项列表】: {json.dumps(options, ensure_ascii=False)}\n\n"
        "【严格输出要求】: 必须且只能输出【候选项列表】中的某一个完整选项文本！严禁输出任何多余字符、标点符号、解释、理由或思考过程！"
    )

    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt_text},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{base64_img}"
                        }
                    }
                ]
            }
        ],
        "max_tokens": 500,
        "temperature": 0.1
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }

    async with aiohttp.ClientSession(headers=headers) as session:
        async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=timeout_sec)) as resp:
            if resp.status == 200:
                res_json = await resp.json()
                msg = res_json.get("choices", [{}])[0].get("message", {})
                content = (msg.get("content") or "").strip()
                if not content and "reasoning_content" in msg:
                    reasoning = msg.get("reasoning_content") or ""
                    for opt in options:
                        if opt in reasoning:
                            content = opt
                            break
                return content
            else:
                err_text = await resp.text()
                raise ValueError(f"AI API 请求失败 (HTTP {resp.status}): {err_text}")

# ==================== 多账号 Telethon 客户端与抢红包引擎 ====================
class MultiAccountManager:
    active_clients = {}     # acc_id -> TelegramClient
    grab_handlers = {}      # acc_id -> handler_func
    qr_sessions = {}        # qr_session_id -> dict
    background_tasks = set() # 保持后台强引用，杜绝 Python 3.14 GC 销毁
    account_locks = {}      # acc_id -> asyncio.Lock()
    target_locks = {}       # f"{acc_id}:{target}" -> asyncio.Lock()，相同 Bot 防串台锁
    bot_client = None
    grab_engine = None
    personal_reply_engine = None
    wallet = None

    @classmethod
    def get_account_lock(cls, acc_id):
        if acc_id not in cls.account_locks:
            cls.account_locks[acc_id] = asyncio.Lock()
        return cls.account_locks[acc_id]

    @classmethod
    def get_target_lock(cls, acc_id, target):
        key = f"{acc_id}:{str(target or '').strip().lower()}"
        if key not in cls.target_locks:
            cls.target_locks[key] = asyncio.Lock()
        return cls.target_locks[key]

    @classmethod
    def spawn_task(cls, coro):
        task = asyncio.create_task(coro)
        cls.background_tasks.add(task)
        task.add_done_callback(cls.background_tasks.discard)
        return task

    @classmethod
    def get_session_path(cls, session_file):
        if not session_file:
            return os.path.join(BASE_DIR, "default_tg_session")
        if session_file.startswith("sessions/") or session_file.startswith("sessions\\"):
            return os.path.join(BASE_DIR, session_file)
        if os.path.exists(os.path.join(SESSIONS_DIR, f"{session_file}.session")):
            return os.path.join(SESSIONS_DIR, session_file)
        return os.path.join(BASE_DIR, session_file)

    @classmethod
    async def start_all_accounts(cls):
        accounts = DataManager.read_json(ACCOUNTS_FILE, [])
        for acc in accounts:
            if acc.get("is_active", True):
                try:
                    await cls.start_single_account(acc.get("id"))
                except Exception as e:
                    print(f"启动账号 [{acc.get('name')}] 异常: {e}")

    @classmethod
    async def start_single_account(cls, acc_id):
        accounts = DataManager.read_json(ACCOUNTS_FILE, [])
        acc = next((a for a in accounts if a.get("id") == acc_id), None)
        if not acc:
            return False, "未找到该账号"

        # 如果已经存在运行中的 client，先安全停止
        await cls.stop_single_account(acc_id)

        session_path = cls.get_session_path(acc.get("session_file"))
        print(f"[{get_beijing_time()}] 🚀 正在启动账号客户端 [{acc.get('name')}] (路径: {session_path})...")
        try:
            client = TelegramClient(
                session_path,
                API_ID,
                API_HASH,
                catch_up=False,               # 绝不盲目拉取过期历史 Channel 差异，根治 PersistentTimestampOutdatedError
                sequential_updates=True,      # 按时序分发更新，杜绝并发更新导致 pts 错乱
                flood_sleep_threshold=0,      # Let the engine honor server-requested cooldowns.
                connection_retries=5,         # Watchdog can retry later; startup is bounded.
                retry_delay=3,                # 重连间隔 3 秒
                auto_reconnect=True,
                timeout=15,
                request_retries=0             # Do not blindly replay a mutation after uncertainty.
            )
            await client.connect()
            if not await client.is_user_authorized():
                print(f"[{get_beijing_time()}] ⚠️ 账号 [{acc.get('name')}] 未授权或 Session 已失效")
                await client.disconnect()
                return False, "Session 未授权或已失效"

            me = await client.get_me()
            acc["tg_id"] = me.id
            acc["phone"] = getattr(me, "phone", "") or acc.get("phone", "")
            acc["username"] = getattr(me, "username", "") or acc.get("username", "")
            acc["first_name"] = getattr(me, "first_name", "") or ""
            acc["name"] = " ".join(part for part in (
                acc["first_name"] or "TG账号",
                f"(@{acc['username']})" if acc.get("username") else "",
                f"({me.id})",
            ) if part)
            DataManager.write_json(ACCOUNTS_FILE, accounts)

            cls.active_clients[acc_id] = client
            cls.bind_account_events(acc_id, client)
            print(f"[{get_beijing_time()}] ✅ 账号客户端 [{acc.get('name')}] (ID: {me.id}) 启动成功并上线")
            return True, "启动成功"
        except Exception as e:
            print(f"[{get_beijing_time()}] ❌ 账号 [{acc.get('name')}] 启动异常: {e}")
            return False, str(e)

    @classmethod
    async def stop_single_account(cls, acc_id):
        if cls.personal_reply_engine:
            await cls.personal_reply_engine.close_account(acc_id)
        if cls.grab_engine:
            await cls.grab_engine.close_account(acc_id)
        client = cls.active_clients.pop(acc_id, None)
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass
        cls.grab_handlers.pop(acc_id, None)

    @classmethod
    def bind_account_events(cls, acc_id, client):
        """Bind the tested engine once; snapshots hot-reload after atomic config writes."""
        if cls.grab_engine is None:
            cache = GrabConfigCache(CUSTOM_TASKS_FILE, GRAB_RULES_FILE, DataManager.read_json)
            ub_records = os.path.join(DATA_DIR, "unknown_button_records.json")
            udforwarder = UnknownButtonForwarder(ub_config_getter, lambda: cls.bot_client,
                                                  resolve_chat=ub_resolve_chat_via(), create_topic=ub_create_topic_via(),
                                                  find_topic=ub_create_topic_via(lookup_only=True),
                                                  persist=ub_persist, records_file=ub_records)
            globals()['SIGN_TOPIC_NOTIFIER'] = udforwarder.send_sign_notice
            review = GrabReview(REVIEW_ADMIN_ID, report_client=lambda: cls.bot_client,
                                error_notice=udforwarder.send_error_notice)
            cls.grab_engine = WorkflowEngine(cache.read, send_grab_notice, cls.handle_admin_quick_commands, GetBotCallbackAnswerRequest, review=review, solve=answer_grab_quiz,
                                             forwarder=udforwarder, topic_notice=udforwarder.send_notice,
                                             monitor_sources=monitor_sources_getter)
            cls.grab_engine.manual_submit = ManualSubmitHandler(
                lambda: DataManager.read_json(SYSTEM_CONFIG_FILE, {}).get("manual_submit", {}),
                lambda: cls.bot_client, resolve_chat=ub_resolve_chat_via(), resolve_topic=ub_create_topic_via(),
                submit_getter=cache.read)
            cls.grab_engine.at_analyze = AtAnalyzeHandler(
                lambda: _at_analyze_config(),
                lambda: cls.active_clients.get("acc_admin_primary") or client,
                account_id="acc_admin_primary")
            cls.grab_engine.journal.version = get_app_version()
        if cls.personal_reply_engine is None:
            cls.personal_reply_engine = PersonalReplyEngine(personal_reply_rules_getter, PERSONAL_REPLY_STATE_FILE)
        cls.personal_reply_engine.open_account(acc_id)
        # Keep the account identity explicit for deletion audit records. This
        # attribute is local-only metadata, not a Telegram credential.
        try:
            client._abc1_account_id = acc_id
        except Exception:
            pass
        @client.on(events.NewMessage())
        @client.on(events.MessageEdited())
        @client.on(events.MessageDeleted())
        async def account_message_dispatcher(event):
            wallet = getattr(cls, 'wallet', None)
            if (wallet and wallet.session and wallet.state['account'] == acc_id
                    and isinstance(event, events.NewMessage.Event) and not isinstance(event, events.MessageEdited.Event)
                    and not event.out and event.is_group):
                if wallet.state['peer'] == event.chat_id:
                    issuer,mentioned=reward_identity(event.message,wallet.identity) if wallet.state.get('emoji_reply') else (None,False)
                    wallet.observe(acc_id, event.chat_id, event.raw_text, event.id, event.reply, issuer, mentioned)
            accounts = DataManager.read_json(ACCOUNTS_FILE, [])
            account = next((a for a in accounts if a.get("id") == acc_id), {})
            msub = getattr(cls.grab_engine, "manual_submit", None) if cls.grab_engine else None
            atan = getattr(cls.grab_engine, "at_analyze", None) if cls.grab_engine else None
            if atan is not None:
                try:
                    if await atan.handle(acc_id, client, event):
                        return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logging.getLogger('at_analyze').warning('dispatcher error: %s', type(exc).__name__)
            if cls.personal_reply_engine is not None:
                try:
                    await cls.personal_reply_engine.handle_event(acc_id, client, event)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logging.getLogger('personal_reply').warning('dispatcher error: %s', type(exc).__name__)
            if msub is not None:
                try:
                    if await msub.handle(acc_id, client, event):
                        return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logging.getLogger('manual_submit').warning('dispatcher manual-submit error: %s', type(exc).__name__)
            await cls.grab_engine.handle(acc_id, client, event, account_name=account.get("name") or acc_id)

        cls.grab_handlers[acc_id] = account_message_dispatcher
        cls.grab_engine.register_account(acc_id, client)

    @classmethod
    async def handle_admin_quick_commands(cls, acc_id, event):
        if event.sender_id != SUPER_ADMIN_ID and not getattr(event.message, 'out', False):
            return
        cmd = (event.message.message or "").strip().lstrip("@")
        if cmd in {"开启抢红包", "关闭抢红包", "一键开启", "一键关闭"}:
            await event.reply("抢红包总开关已取消，请在 Web 自动化任务中心逐条启停任务。本指令未修改任何开关。")
            return
        changes = {
            "开启复读": {"enable_repeat": True}, "关闭复读": {"enable_repeat": False},
            "发言": {"enable_pre_speak": True}, "开启发言": {"enable_pre_speak": True}, "关闭发言": {"enable_pre_speak": False},
            "撤回": {"enable_auto_delete": True}, "开启撤回": {"enable_auto_delete": True}, "关闭撤回": {"enable_auto_delete": False},
        }.get(cmd)
        if changes is not None:
            update_account_rules(acc_id, changes)
            await event.reply("设置已保存，已同步到本账号抢红包执行策略。")

    @classmethod
    async def send_notification(cls, message):
        try:
            bot = await require_notification_bot(cls.bot_client)
            await bot.send_message(SUPER_ADMIN_ID, message)
        except Exception as e:
            print(f"发送通知机器人消息失败，未回退个人账号: {type(e).__name__}")

    # ==================== Telethon 原生 QR 码扫码登录 ====================
    @classmethod
    async def create_qr_session(cls, username):
        session_id = f"qr_{uuid.uuid4().hex[:12]}"
        tmp_session_file = os.path.join(SESSIONS_DIR, f"{session_id}.session")
        client = TelegramClient(tmp_session_file, API_ID, API_HASH)
        await client.connect()

        qr_login = await client.qr_login()
        item = {
            "session_id": session_id,
            "username": username,
            "client": client,
            "qr_login": qr_login,
            "url": qr_login.url,
            "status": "waiting",
            "expires_at": time.time() + 55,
            "error": None
        }
        cls.qr_sessions[session_id] = item

        # 后台异步等待扫码确认
        async def wait_qr_flow():
            try:
                user = await qr_login.wait(timeout=55)
                item["status"] = "success"
                item["tg_user"] = user
                await cls.finalize_qr_login(session_id)
            except errors.SessionPasswordNeededError:
                item["status"] = "need_2fa"
                print(f"[{get_beijing_time()}] 🔐 扫码账号需要输入 2FA 两步验证密码")
            except asyncio.TimeoutError:
                item["status"] = "expired"
                await client.disconnect()
            except Exception as e:
                item["status"] = "error"
                item["error"] = str(e)
                await client.disconnect()

        item["task"] = asyncio.create_task(wait_qr_flow())
        return session_id, qr_login.url, 55

    @classmethod
    async def check_qr_session(cls, session_id):
        item = cls.qr_sessions.get(session_id)
        if not item:
            return {"status": "expired", "message": "扫码会话已过期，请重新获取"}
        if item["status"] == "waiting" and time.time() > item["expires_at"]:
            item["status"] = "expired"
        return {
            "status": item["status"],
            "url": item.get("url"),
            "error": item.get("error")
        }

    @classmethod
    async def submit_qr_2fa(cls, session_id, password):
        item = cls.qr_sessions.get(session_id)
        if not item:
            return False, "会话已过期"
        if item["status"] != "need_2fa":
            return False, "当前会话无需 2FA 或状态异常"

        client = item["client"]
        try:
            await client.sign_in(password=password)
            item["status"] = "success"
            await cls.finalize_qr_login(session_id)
            return True, "2FA 验证成功，账号已绑定"
        except Exception as e:
            return False, f"2FA 验证失败: {str(e)}"

    @classmethod
    async def finalize_qr_login(cls, session_id):
        item = cls.qr_sessions.get(session_id)
        if not item:
            return
        client = item["client"]
        me = await client.get_me()
        user_name = item["username"]

        # 将临时 session 转正为稳定 session 文件并持久化写入磁盘
        acc_id = f"acc_{me.id}"
        stable_session_name = f"sessions/user_{acc_id}"

        # 1. 断开临时 client 确保 SQLite 缓存全部刷盘
        try:
            await client.disconnect()
        except Exception:
            pass

        # 2. 将临时 session 物理文件复制转移至永久目标路径
        target_stable_file = os.path.join(SESSIONS_DIR, f"user_{acc_id}.session")
        candidate_sources = [
            os.path.join(SESSIONS_DIR, f"{session_id}.session"),
            os.path.join(SESSIONS_DIR, f"{session_id}"),
            os.path.join(SESSIONS_DIR, f"{session_id}.session.session")
        ]

        for c_src in candidate_sources:
            if os.path.exists(c_src):
                try:
                    import shutil
                    shutil.copy2(c_src, target_stable_file)
                    print(f"[{get_beijing_time()}] 💾 已成功将临时授权 Session 持久化复制至: {target_stable_file}")
                    # 同步复制 journal 缓存如果存在
                    if os.path.exists(c_src + "-journal"):
                        try: shutil.copy2(c_src + "-journal", target_stable_file + "-journal")
                        except Exception: pass
                    break
                except Exception as e:
                    print(f"[{get_beijing_time()}] 持久化复制 Session 异常: {e}")

        # 3. 使用正式稳定的 session_file 启动正式常驻客户端
        try:
            stable_session_path = os.path.join(SESSIONS_DIR, f"user_{acc_id}")
            perm_client = TelegramClient(stable_session_path, API_ID, API_HASH)
            await perm_client.connect()
            if await perm_client.is_user_authorized():
                cls.active_clients[acc_id] = perm_client
                cls.bind_account_events(acc_id, perm_client)
                print(f"[{get_beijing_time()}] ✅ 账号 [{user_name}] ({me.first_name}) 持久化常驻客户端启动成功并已上线！")
            else:
                print(f"[{get_beijing_time()}] ⚠️ 持久化客户端授权未就绪，保留原内存连接")
                await perm_client.disconnect()
                await client.connect()
                cls.active_clients[acc_id] = client
                cls.bind_account_events(acc_id, client)
        except Exception as e:
            print(f"[{get_beijing_time()}] 启动正式持久化客户端异常: {e}")
            cls.active_clients[acc_id] = client
            cls.bind_account_events(acc_id, client)

        accounts = DataManager.read_json(ACCOUNTS_FILE, [])
        existing = next((a for a in accounts if a.get("id") == acc_id), None)
        if existing:
            existing["owner"] = user_name
            existing["name"] = f"{me.first_name or 'TG账号'} ({me.id})"
            existing["phone"] = getattr(me, "phone", "") or ""
            existing["tg_id"] = me.id
            existing["username"] = getattr(me, "username", "") or ""
            existing["session_file"] = stable_session_name
            existing["is_active"] = True
        else:
            new_acc = {
                "id": acc_id,
                "owner": user_name,
                "name": f"{me.first_name or 'TG账号'} ({me.id})",
                "phone": getattr(me, "phone", "") or "",
                "tg_id": me.id,
                "username": getattr(me, "username", "") or "",
                "session_file": stable_session_name,
                "is_active": True,
                "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }
            accounts.append(new_acc)
        DataManager.write_json(ACCOUNTS_FILE, accounts)

        # 初始化专属抢红包规则
        rules = DataManager.read_json(GRAB_RULES_FILE, {})
        if acc_id not in rules:
            rules[acc_id] = {
                "account_id": acc_id,
                "enable_repeat": False,
                "target_chats": [],
                "target_bots": [],
                "button_keywords": ["开", "领", "抢", "红包", "点击领取"],
                "trigger_words": ["1", "抢", "滴滴"],
                "enable_pre_speak": False,
                "enable_auto_delete": False,
                "delete_delay": 0
            }
            seed_word_defaults(rules[acc_id])
            DataManager.write_json(GRAB_RULES_FILE, rules)

        print(f"[{get_beijing_time()}] 🎉 用户 [{user_name}] 成功通过扫码绑定账号: {me.first_name} (ID: {me.id})")

# ==================== 管理员 Telegram 机器人专属交互面板 (emos 专属) ====================
async def answer_grab_quiz(question, task):
    config = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    return await ask_grab_ai(question, task, config, aiohttp)


async def send_grab_notice(message, parse_mode=None):
    bot = await require_notification_bot(MultiAccountManager.bot_client)
    await asyncio.wait_for(bot.send_message(
        REVIEW_ADMIN_ID, message, parse_mode=parse_mode, link_preview=False), timeout=10)


def get_app_version():
    try:
        with open(os.path.join(BASE_DIR, 'VERSION'), encoding='utf-8') as handle:
            return handle.read(40).strip()
    except OSError:
        return 'unknown'


def format_duration(seconds):
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    res = []
    if h > 0: res.append(f"{h}时")
    if m > 0 or h > 0: res.append(f"{m}分")
    res.append(f"{s}秒")
    return "".join(res)

def get_admin_rules():
    rules_map = DataManager.read_json(GRAB_RULES_FILE, {})
    rules = rules_map.get("acc_admin_primary")
    if not rules:
        rules = {
            "account_id": "acc_admin_primary",
            "enable_repeat": False,
            "target_chats": [],
            "target_bots": [],
            "button_keywords": ["开", "领", "抢", "红包", "点击领取"],
            "trigger_words": ["1", "哈哈", "6", "摸鱼", "滴滴", "抢"],
            "enable_pre_speak": False,
            "enable_auto_delete": False,
            "delete_delay": 0,
            "sleep_enable": False,
            "sleep_start": "02:00",
            "sleep_end": "08:00",
            "enable_sign": False,
            "sign_time": "08:30",
            "enable_delay": True,
            "delay_min": 60,
            "delay_max": 300,
            "sign_mode": "hitokoto"
        }
        seed_word_defaults(rules)
    return {key: value for key, value in rules.items() if key != "enable_grab"}

def update_account_rules(account_id, updates):
    updates = validate_rules(updates)
    rules_map = DataManager.read_json(GRAB_RULES_FILE, {})
    rules = dict(rules_map.get(account_id, {}))
    rules.pop("enable_grab", None)
    seed_word_defaults(rules)
    rules.update(updates)
    rules_map[account_id] = rules
    tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])
    DataManager.write_json(CUSTOM_TASKS_FILE, bridge_rules(tasks, account_id, updates))
    DataManager.write_json(GRAB_RULES_FILE, rules_map)
    return rules


def update_admin_rules(updates):
    return update_account_rules("acc_admin_primary", updates)

def get_settings_markup():
    r = get_admin_rules()
    btn_view_all = Button.inline("📋 查阅当前系统状态总览", b"view_all_settings")
    btn_usage_help = Button.inline("📖 系统全功能使用说明与指令手册", b"view_usage_help")

    chats = r.get("target_chats") or []
    target_chat = str(chats[0] or '').strip().lstrip('@') if chats else ''
    btn_goto_chat = (Button.url(f"🔗 一键回群看红包 (@{target_chat})", f"https://t.me/{target_chat}")
                     if target_chat else Button.inline("⚠️ 请先配置目标群", b"menu_web_admin"))

    btn_pre_speak_on = Button.inline("✅ 开启前置发言" if r.get("enable_pre_speak", False) else "开启前置发言", b"pre_speak_on")
    btn_pre_speak_off = Button.inline("✅ 关闭前置发言" if not r.get("enable_pre_speak", False) else "关闭前置发言", b"pre_speak_off")

    btn_auto_del_on = Button.inline("✅ 开启自动撤回" if r.get("enable_auto_delete", False) else "开启自动撤回", b"auto_del_on")
    btn_auto_del_off = Button.inline("✅ 关闭自动撤回" if not r.get("enable_auto_delete", False) else "关闭自动撤回", b"auto_del_off")

    btn_rep_on = Button.inline("✅ 开启复读" if r.get("enable_repeat", False) else "开启复读", b"rep_on")
    btn_rep_off = Button.inline("✅ 关闭复读" if not r.get("enable_repeat", False) else "关闭复读", b"rep_off")

    btn_sleep_on = Button.inline("✅ 开启防打扰" if r.get("sleep_enable", False) else "开启防打扰", b"sleep_on")
    btn_sleep_off = Button.inline("✅ 关闭防打扰" if not r.get("sleep_enable", False) else "关闭防打扰", b"sleep_off")
    btn_sleep_set = Button.inline(f"💤 休息时间: {r.get('sleep_start', '02:00')}~{r.get('sleep_end', '08:00')}", b"menu_sleep_picker")

    btn_sign_on = Button.inline("✅ 开启自动签到" if r.get("enable_sign", False) else "开启自动签到", b"sign_on")
    btn_sign_off = Button.inline("✅ 关闭自动签到" if not r.get("enable_sign", False) else "关闭自动签到", b"sign_off")

    btn_delay = Button.inline("✅ 开启延迟防封" if r.get("enable_delay", True) else "🚫 关闭延迟防封", b"sign_delay_toggle")
    mode_text = "一言版" if r.get("sign_mode", "hitokoto") == "hitokoto" else "纯净版"
    btn_sign_mode = Button.inline(f"模式: {mode_text}", b"sign_mode_toggle")

    web_port = int(os.getenv("PORT", os.getenv("SERVER_PORT", os.getenv("WEB_PORT", 20224))))
    web_admin_url = f"http://{get_public_ip()}:{web_port}/"
    btn_web_admin = Button.url("📝 打开 Web 后台，逐条启停任务", web_admin_url)

    return [
        [btn_view_all],
        [btn_usage_help],
        [btn_goto_chat],
        [btn_pre_speak_on, btn_pre_speak_off],
        [btn_auto_del_on, btn_auto_del_off],
        [btn_rep_on, btn_rep_off],
        [btn_sleep_on, btn_sleep_off],
        [btn_sleep_set],
        [btn_sign_on, btn_sign_off],
        [btn_sign_mode, btn_delay],
        [btn_web_admin]
    ]

def get_panel_text(panel_type="main"):
    r = get_admin_rules()
    if panel_type == "sleep_picker":
        return (
            "⚙️ **防打扰(休息)时间设置**\n\n"
            "在此时间段内，系统将暂停抢红包。\n"
            f"当前设置: {r.get('sleep_start', '02:00')} ~ {r.get('sleep_end', '08:00')}"
        )
    d_min_str = format_duration(int(r.get('delay_min', 60)))
    d_max_str = format_duration(int(r.get('delay_max', 300)))
    target_chats = r.get('target_chats') or []
    target_bots = r.get('target_bots') or []
    target_name = str(target_chats[0]).lstrip('@') if target_chats else '未配置'
    bot_name = str(target_bots[0]).lstrip('@') if target_bots else '未配置'
    return (
        "⚙️ **Telegram 监控与抢红包控制面板**\n\n"
        "抢红包请在 Web 自动化任务中心逐条启停；下方仅调整共享参数。\n"
        "〰️〰️〰️〰️〰️〰️〰️〰️〰️〰️〰️〰️\n"
        f"🎯 默认监控目标群: **{'@' + target_name if target_chats else target_name}**\n"
        f"🤖 默认目标机器人: **{'@' + bot_name if target_bots else bot_name}**\n"
        "🧧 抢红包启停: **按每条任务自己的开关执行**\n"
        f"💬 前置发言状态: **{'✅ 已开启' if r.get('enable_pre_speak', False) else '🚫 已关闭'}**\n"
        f"🕒 每天签到时间: **北京时间 {r.get('sign_time', '08:30')}**\n"
        f"⏳ 随机延迟防封: **{'启用' if r.get('enable_delay', True) else '禁用'}** ({d_min_str} ~ {d_max_str})"
    )

async def send_tg_notification(message, target_user_id=None, media=None, *, sign_result=False):
    """签到结果只投递签到话题；其他既有管理通知保持原私聊路由。"""
    try:
        bot = await require_notification_bot(MultiAccountManager.bot_client)
    except Exception as exc:
        print(f"[{get_beijing_time()}] 通知机器人不可用，未回退个人账号: {type(exc).__name__}")
        return
    if sign_result:
        sign_notifier = globals().get('SIGN_TOPIC_NOTIFIER')
        try:
            delivered = sign_notifier is not None and await asyncio.wait_for(sign_notifier(message), 12)
            if not delivered:
                print(f"[{get_beijing_time()}] 签到话题未配置或投递未确认；未回退私聊")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[{get_beijing_time()}] 签到结果写入话题失败，未回退私聊: {type(exc).__name__}")
        return

    send_targets = set()
    if target_user_id:
        try:
            send_targets.add(int(target_user_id))
        except:
            pass
    send_targets.add(SUPER_ADMIN_ID)

    for uid in send_targets:
        sent = False
        if media:
            try:
                await bot.send_message(uid, message, file=media)
                sent = True
            except Exception as me:
                print(f"[{get_beijing_time()}] 附带媒体推送至 {uid} 失败 ({me})，立即优雅降级为纯文本推送...")

        if not sent:
            try:
                await bot.send_message(uid, message)
            except Exception as e:
                print(f"[{get_beijing_time()}] 发送 TG 通知至 {uid} 失败: {e}")

# ==================== 自定义签到任务与多模态执行引擎 ====================
async def execute_custom_task(client, task, is_test=False):
    target = clean_single_tg_target(task.get("target"))
    mode_text = "【⚡ 测试执行】" if is_test else "【🚀 定时触发】"
    print(f"[{get_beijing_time()}] {mode_text} 开始执行任务: {task.get('name')} -> {target}")

    logs = []
    toast_messages = []

    if not is_test:
        delay_min = int(task.get("delay_min", 0))
        delay_max = int(task.get("delay_max", 0))
        if delay_max > 0 and delay_max >= delay_min:
            wait_sec = random.randint(delay_min, delay_max)
            await asyncio.sleep(wait_sec)

    def record_log(msg):
        logs.append(msg)
        print(f"[{get_beijing_time()}] 📌 [{task.get('name')}] {msg}")

    async def retract_sent_message(message_id, delay_seconds, action_no, send_no):
        def report(outcome):
            print(f"[{get_beijing_time()}] 🧹 [{task.get('name')}] 动作{action_no}-{send_no}: {outcome}")

        try:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            await client.delete_messages(target, [message_id], revoke=True)
        except asyncio.CancelledError:
            report("撤回未确认（已取消）")
            raise
        except Exception as exc:
            report(f"撤回调用失败（{type(exc).__name__}）")
        else:
            report("撤回接口已返回（未回查）")

    try:
        for idx, action in enumerate(task.get("actions", []), start=1):
            atype = action.get("type")
            content = action.get("content", "")
            if atype == "click_button" and content.strip().lower() in ["{{ai}}", "ai", "ai识图", "ai:"]:
                atype = "ai_vision_button"

            if atype == "send_command":
                await client.send_message(target, content)
                record_log(f"动作{idx}: 已发送命令「{content}」至 {target}")
                await asyncio.sleep(1)
            elif atype == "cmd_hitokoto":
                word = await fetch_hitokoto()
                full_cmd = f"{content} {word}".strip()
                await client.send_message(target, full_cmd)
                record_log(f"动作{idx}: 已发送一言命令「{full_cmd}」至 {target}")
                await asyncio.sleep(1)
            elif atype == "wait":
                ms = int(content) if content.isdigit() else 1000
                record_log(f"动作{idx}: 等待 {ms} 毫秒")
                await asyncio.sleep(ms / 1000.0)
            elif atype == "click_button":
                target_kw = content.strip().lower()
                record_log(f"动作{idx}: 检索并点击包含「{content}」的按钮")
                found = False
                matched_btn_text = ""

                for attempt in range(1, 6):
                    try:
                        messages = await client.get_messages(target, limit=8)
                        for msg in messages:
                            all_buttons = getattr(msg, 'buttons', None)
                            if all_buttons:
                                for row in all_buttons:
                                    for btn in row:
                                        # 安全提取按钮文本，彻底杜绝 NoneType.get 异常
                                        btn_text = getattr(btn, 'text', None)
                                        if not btn_text:
                                             sub_b = getattr(btn, 'button', None)
                                             if isinstance(sub_b, dict):
                                                 btn_text = sub_b.get('text', '')
                                             elif sub_b is not None:
                                                 btn_text = getattr(sub_b, 'text', '')
                                        btn_text = str(btn_text or '')
                                        cleaned_btn = btn_text.strip().lower()
                                        if target_kw and (target_kw in cleaned_btn or cleaned_btn in target_kw):
                                            matched_btn_text = btn_text
                                            try:
                                                click_res = await btn.click()
                                                if click_res and getattr(click_res, 'message', None):
                                                    toast_messages.append(click_res.message)
                                                found = True
                                                break
                                            except Exception:
                                                raw_data = getattr(btn, 'data', None)
                                                if not raw_data:
                                                    sub_b = getattr(btn, 'button', None)
                                                    if isinstance(sub_b, dict):
                                                        raw_data = sub_b.get('data')
                                                    elif sub_b is not None:
                                                        raw_data = getattr(sub_b, 'data', None)
                                                if raw_data:
                                                    peer = await client.get_input_entity(target)
                                                    cb_res = await client(GetBotCallbackAnswerRequest(peer=peer, msg_id=msg.id, data=raw_data))
                                                    if cb_res and getattr(cb_res, 'message', None):
                                                        toast_messages.append(cb_res.message)
                                                    found = True
                                                    break
                                    if found: break
                            if found: break
                    except Exception as e:
                        record_log(f"动作{idx} 尝试{attempt}异常: {e}")
                    if found:
                        break
                    await asyncio.sleep(1.5)

                if found:
                    record_log(f"动作{idx}: ✅ 成功识别并点击按钮「{matched_btn_text}」")
                else:
                    record_log(f"动作{idx}: ❌ 未在最近消息中找到匹配「{content}」的按钮")
            elif atype == "group_chat_points":
                # 💬 群聊自动刷积分高级动作
                messages_text = action.get("messages", "") or action.get("content", "")
                msgs_list = [m.strip() for m in str(messages_text).split("\n") if m.strip()]
                if not msgs_list:
                    msgs_list = ["签到", "打卡", "摸鱼", "早上好"]

                repeat_count = int(action.get("repeat_count", 1) or 1)
                interval = max(1, int(action.get("interval", 5) or 5))
                message_mode = action.get("message_mode", "random")
                random_at = bool(action.get("random_at", False))
                auto_delete = bool(action.get("auto_delete", False))
                delete_delay = int(action.get("delete_delay", 0) if action.get("delete_delay") is not None else 0)

                participants = []
                if random_at:
                    try:
                        participants = await client.get_participants(target, limit=200)
                        me = await client.get_me()
                        participants = [p for p in participants if getattr(p, 'bot', False) == False and getattr(p, 'id', None) != getattr(me, 'id', 0)]
                    except Exception as e:
                        record_log(f"拉取群成员异常: {e}")

                record_log(f"动作{idx}: 💬 启动群聊刷积分 (共 {repeat_count} 次发言)")
                for i in range(repeat_count):
                    if message_mode == "sequential":
                        final_msg = msgs_list[i % len(msgs_list)]
                    else:
                        final_msg = random.choice(msgs_list)

                    if random_at and participants:
                        random_user = random.choice(participants)
                        if getattr(random_user, 'username', None):
                            final_msg += f" @{random_user.username}"
                        else:
                            name = getattr(random_user, 'first_name', '') or "朋友"
                            final_msg += f" [{name}](tg://user?id={random_user.id})"

                    try:
                        sent_msg = await client.send_message(target, final_msg)
                        record_log(f"动作{idx}-{i+1}: 发送「{final_msg}」至 {target}")
                        if auto_delete and sent_msg:
                            MultiAccountManager.spawn_task(
                                retract_sent_message(sent_msg.id, delete_delay, idx, i + 1)
                            )
                    except Exception as e:
                        record_log(f"动作{idx}-{i+1}: 发送失败: {e}")

                    if i < repeat_count - 1:
                        await asyncio.sleep(interval)
            elif atype == "ai_vision_button":
                custom_prompt = content.strip()
                record_log(f"动作{idx}: 🤖 启动全局 AI 视觉识图选择按钮")
                found = False
                matched_btn_text = ""
                ai_answer = ""

                for attempt in range(1, 3):
                    try:
                        messages = await client.get_messages(target, limit=5)
                        for msg in messages:
                            if not getattr(msg, "media", None) or not getattr(msg, "buttons", None):
                                continue

                            all_options = []
                            btn_map = {}
                            for row in msg.buttons:
                                for btn in row:
                                    b_txt = (getattr(btn, "text", "") or "").strip()
                                    if b_txt:
                                        all_options.append(b_txt)
                                        btn_map[b_txt] = btn

                            if not all_options:
                                continue

                            # 直接内存下载图片，零磁盘写入
                            img_bytes = await client.download_media(msg.media, file=bytes)
                            caption = getattr(msg, "message", "") or ""
                            record_log(f"动作{idx}: 候选项 [{', '.join(all_options)}]，调用 AI 识别中...")

                            ai_answer = await call_ai_vision(img_bytes, all_options, caption, custom_prompt)
                            record_log(f"动作{idx}: AI 返回判断结果: 「{ai_answer}」")

                            # 匹配最佳按钮并点击
                            target_btn = None
                            if ai_answer in btn_map:
                                target_btn = btn_map[ai_answer]
                            else:
                                for opt_text, b_obj in btn_map.items():
                                    if opt_text in ai_answer or ai_answer in opt_text:
                                        target_btn = b_obj
                                        break

                            if target_btn:
                                matched_btn_text = getattr(target_btn, "text", "")
                                try:
                                    click_res = await target_btn.click()
                                    if click_res and getattr(click_res, 'message', None):
                                        toast_messages.append(click_res.message)
                                    found = True
                                    break
                                except Exception:
                                    raw_data = getattr(target_btn, 'data', None)
                                    if raw_data:
                                        peer = await client.get_input_entity(target)
                                        cb_res = await client(GetBotCallbackAnswerRequest(peer=peer, msg_id=msg.id, data=raw_data))
                                        if cb_res and getattr(cb_res, 'message', None):
                                            toast_messages.append(cb_res.message)
                                        found = True
                                        break
                        if found: break
                    except Exception as e:
                        record_log(f"AI 识图执行异常: {e}")
                    if found: break
                    await asyncio.sleep(2)

                if found:
                    record_log(f"动作{idx}: ✅ AI 识图成功！点击最佳选项「{matched_btn_text}」")
                else:
                    record_log(f"动作{idx}: ❌ 未能完成 AI 识图点击选项")

        # 精准甄别业务回执与多模态回执媒体
        receipt_text = ""
        reply_media = None
        try:
            await asyncio.sleep(2)
            recent_msgs = await client.get_messages(target, limit=6)
            for m in recent_msgs:
                t = (m.message or "").strip()
                if any(k in t for k in ["签到", "成功", "获得", "币", "余额", "失败"]):
                    receipt_text = t
                    if getattr(m, 'media', None) and not isinstance(m.media, (MessageMediaWebPage, MessageMediaGame, MessageMediaUnsupported)):
                        try:
                            reply_media = await client.download_media(m.media, file=bytes)
                        except Exception:
                            reply_media = None
                    break
            if not receipt_text and recent_msgs:
                receipt_text = (recent_msgs[0].message or "").strip()
                if getattr(recent_msgs[0], 'media', None) and not isinstance(recent_msgs[0].media, (MessageMediaWebPage, MessageMediaGame, MessageMediaUnsupported)):
                    try:
                        reply_media = await client.download_media(recent_msgs[0].media, file=bytes)
                    except Exception:
                        reply_media = None
        except Exception:
            pass

        print(f"[{get_beijing_time()}] 🏁 {mode_text} 任务 [{task.get('name')}] 执行结束 | 最新回执: {receipt_text[:50] if receipt_text else '无'}")

        # 🔔 发送 Telegram 通知 (原汁原味自然排版)
        target_display = str(target) if target else "未知对象"
        if target_display and not target_display.startswith("@") and not target_display.lstrip("-").isdigit():
            target_display = f"@{target_display}"

        notify_msg = f"✅ 任务【{task.get('name')}】({target_display}) 执行完毕。"
        if receipt_text:
            notify_msg += f"\n\n{receipt_text}"
        elif toast_messages:
            notify_msg += f"\n\n【弹窗提示】" + "\n".join(toast_messages)
        else:
            notify_msg += "\n\n*(未检测到机器人文本回复)*"

        owner_name = task.get("owner", "admin")
        owner_tg_id = None
        try:
            users = DataManager.read_json(USERS_FILE, [])
            u_obj = next((u for u in users if u.get("username") == owner_name), None)
            if u_obj and u_obj.get("tg_id"):
                owner_tg_id = u_obj.get("tg_id")
        except:
            pass

        await send_tg_notification(notify_msg, target_user_id=owner_tg_id, media=reply_media, sign_result=True)

        return {
            "status": "ok",
            "task_name": task.get("name"),
            "target": target,
            "logs": logs,
            "toast": toast_messages,
            "receipt": receipt_text
        }
    except Exception as e:
        print(f"[{get_beijing_time()}] ❌ {mode_text} 任务 [{task.get('name')}] 执行异常: {e}")
        target_display = str(target) if target else "未知对象"
        if target_display and not target_display.startswith("@") and not target_display.lstrip("-").isdigit():
            target_display = f"@{target_display}"
        err_notify = f"❌ 任务【{task.get('name')}】({target_display}) 执行异常: {e}"
        owner_name = task.get("owner", "admin")
        owner_tg_id = None
        try:
            users = DataManager.read_json(USERS_FILE, [])
            u_obj = next((u for u in users if u.get("username") == owner_name), None)
            if u_obj and u_obj.get("tg_id"):
                owner_tg_id = u_obj.get("tg_id")
        except:
            pass
        await send_tg_notification(err_notify, target_user_id=owner_tg_id, sign_result=True)
        return {"status": "error", "error": str(e), "logs": logs}

# ==================== 定时任务后台调度循环 ====================
async def background_scheduler():
    """高精度、零遗漏、防重复的定时任务调度引擎 (3秒高频微轮询 + 单账号串行平滑排队)"""
    print(f"[{get_beijing_time()}] ⏰ 高精度定时调度器引擎已就绪 (轮询精度: 3秒，自动防重防漏)")
    triggered_jobs = set()
    last_cleanup_day = ""

    while True:
        try:
            now = get_beijing_time()
            now_hm = now.strftime("%H:%M")
            today_str = now.strftime("%Y-%m-%d")

            # 跨天清理历史触发记录，杜绝内存持续增长
            if today_str != last_cleanup_day:
                triggered_jobs.clear()
                last_cleanup_day = today_str

            tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])

            matched_now_tasks = []
            for task in tasks:
                if not task.get("enabled", True):
                    continue
                cron_time = task.get("cron_time")
                if not cron_time:
                    continue

                # 规范化比对 (如 8:00 自动规范化为 08:00)
                norm_cron = cron_time.strip()
                if len(norm_cron) == 4 and norm_cron[1] == ':':
                    norm_cron = f"0{norm_cron}"

                if norm_cron == now_hm:
                    task_id = str(task.get("id") or task.get("name"))
                    job_key = f"{task_id}:{today_str} {now_hm}"

                    if job_key not in triggered_jobs:
                        triggered_jobs.add(job_key)
                        matched_now_tasks.append(task)

            # 同时命中的同时间任务全部并发一起启动！
            if matched_now_tasks:
                for idx, task in enumerate(matched_now_tasks):
                    async def safe_dispatch(t=task, launch_idx=idx):
                        acc_id = t.get("account_id") or "acc_admin_primary"
                        target = clean_single_tg_target(t.get("target"))

                        # 微量极速错峰启动 (仅相差 0.2 秒)，避免单 socket 毫秒级突发撞车，启动后各自完全并行！
                        if launch_idx > 0:
                            await asyncio.sleep(launch_idx * 0.2)

                        # 账号活性等待自愈（最多等待 30 秒，轮询 6 次）
                        client = None
                        for _ in range(6):
                            client = MultiAccountManager.active_clients.get(acc_id)
                            if client and client.is_connected():
                                break
                            await asyncio.sleep(5)

                        if not client:
                            print(f"[{get_beijing_time()}] ⚠️ 定时任务 [{t.get('name')}] 触发失败: 所属账号 [{acc_id}] 未在线且重连超时")
                            return

                        # 同一账号下指向完全相同 Bot 的任务按序防串台；不同 Bot 的任务完全同时并行执行！
                        target_lock = MultiAccountManager.get_target_lock(acc_id, target)
                        async with target_lock:
                            try:
                                await execute_custom_task(client, t, is_test=False)
                            finally:
                                # 相同目标完成后微冷却
                                await asyncio.sleep(0.5)

                    MultiAccountManager.spawn_task(safe_dispatch(task, idx))

            # 精确控制 3 秒微轮询休眠，绝无错过整分钟窗口的死角
            await asyncio.sleep(3)
        except Exception as e:
            print(f"[{get_beijing_time()}] ❌ 定时调度器主循环异常: {e}")
            await asyncio.sleep(5)

# ==================== 多账号保活看门狗 (Watchdog) ====================
async def account_watchdog():
    """每 60 秒轮询检测所有已启用的账号客户端活性，掉线自动静默重连"""
    print(f"[{get_beijing_time()}] 🐶 多账号自动保活看门狗 (Watchdog) 已就绪 (巡检周期: 60秒)")
    while True:
        try:
            await asyncio.sleep(60) # 缩短为 60 秒巡检一次，极速感知断线
            accounts = DataManager.read_json(ACCOUNTS_FILE, [])
            for acc in accounts:
                if not acc.get("is_active", True):
                    continue
                acc_id = acc.get("id")
                client = MultiAccountManager.active_clients.get(acc_id)
                need_reconnect = False
                if not client:
                    need_reconnect = True
                else:
                    try:
                        if not client.is_connected() or not await client.is_user_authorized():
                            need_reconnect = True
                    except Exception:
                        need_reconnect = True

                if need_reconnect:
                    print(f"[{get_beijing_time()}] 🐶 看门狗 Watchdog: 发现账号 [{acc.get('name')}] 离线，正在全自动静默重连...")
                    try:
                        ok, msg = await MultiAccountManager.start_single_account(acc_id)
                        if ok:
                            print(f"[{get_beijing_time()}] 🐶 看门狗 Watchdog: 账号 [{acc.get('name')}] 静默重连成功并已恢复在线！")
                        else:
                            print(f"[{get_beijing_time()}] 🐶 看门狗 Watchdog: 账号 [{acc.get('name')}] 重连未成功: {msg}")
                    except Exception as e:
                        print(f"[{get_beijing_time()}] 🐶 看门狗 Watchdog: 账号 [{acc.get('name')}] 重连异常: {e}")
        except Exception as loop_e:
            print(f"[{get_beijing_time()}] 🐶 看门狗巡检循环异常: {loop_e}")
            await asyncio.sleep(30)

# ==================== 自动化历史聊天清理引擎 ====================
async def clean_account_bot_history(client, days=1):
    """自动清理当前账号名下所有签到 Bot 历史对话记录 (默认清理 1 天前)"""
    now = datetime.datetime.now(datetime.timezone.utc)
    cutoff_time = now - datetime.timedelta(days=days)

    tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])
    bot_targets = set()
    for t in tasks:
        tgt = clean_single_tg_target(t.get("target"))
        # 排除普通大群 ID，针对与签到机器人的私聊
        if tgt and not str(tgt).lstrip("-").isdigit():
            bot_targets.add(tgt)

    deleted_stats = {}
    for bot in bot_targets:
        try:
            peer = await client.get_input_entity(bot)
            old_msg_ids = []
            async for msg in client.iter_messages(peer, offset_date=cutoff_time, limit=300):
                if msg.date < cutoff_time:
                    old_msg_ids.append(msg.id)
            if old_msg_ids:
                for i in range(0, len(old_msg_ids), 100):
                    chunk = old_msg_ids[i:i+100]
                    await client.delete_messages(peer, chunk)
                deleted_stats[str(bot)] = len(old_msg_ids)
                print(f"[{get_beijing_time()}] 🧹 已清理与 @{bot} {days}天前的历史记录共 {len(old_msg_ids)} 条")
        except Exception as e:
            pass
    return deleted_stats

async def auto_history_cleaner_loop():
    """每天凌晨 04:00 自动执行一次历史聊天清理看门狗"""
    print(f"[{get_beijing_time()}] 🧹 历史聊天自动清扫看门狗已就绪 (每天凌晨 04:00 自动清理一天前的 Bot 聊天记录)")
    last_clean_day = ""
    while True:
        try:
            now = get_beijing_time()
            today_str = now.strftime("%Y-%m-%d")
            # 每天凌晨 04:00 自动清理
            if now.hour == 4 and now.minute < 5 and today_str != last_clean_day:
                last_clean_day = today_str
                print(f"[{get_beijing_time()}] 🧹 触发每日凌晨定时清扫，正在清理所有账号 1 天前的 Bot 聊天记录...")
                for acc_id, client in list(MultiAccountManager.active_clients.items()):
                    try:
                        if client and client.is_connected():
                            await clean_account_bot_history(client, days=1)
                    except Exception:
                        pass
            await asyncio.sleep(60)
        except Exception as e:
            await asyncio.sleep(60)

async def handle_clean_history(request):
    """手动立即触发清理历史聊天 API"""
    user = AuthManager.authenticate_request(request)
    if not user or user.get("role") != "admin":
        return web.json_response({"error": "仅管理员可清理历史"}, status=403)
    try:
        data = {}
        if request.can_read_body:
            try:
                data = await request.json()
            except Exception:
                pass
        days = int(data.get("days", 1) or 1)
        if not 1 <= days <= 365:
            return web.json_response({"error": "清理天数须为 1–365"}, status=400)
        total_cleared = 0
        details = {}
        for acc_id, client in list(MultiAccountManager.active_clients.items()):
            if client and client.is_connected():
                stats = await clean_account_bot_history(client, days=days)
                details[acc_id] = stats
                total_cleared += sum(stats.values())
        return web.json_response({
            "status": "ok",
            "message": f"成功清理 {days} 天前历史聊天记录共 {total_cleared} 条",
            "total": total_cleared,
            "details": details
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)
async def handle_register(request):
    if not AUTH_LIMITER.allow(("register", request.remote), 10, 900):
        return web.json_response({"error": "注册请求过于频繁"}, status=429)
    try:
        data = await request.json()
        username = data.get("username", "").strip()
        password = data.get("password", "").strip()
        tg_id = data.get("tg_id")
        ok, res = AuthManager.register(username, password, tg_id)
        if not ok:
            return web.json_response({"error": res}, status=400)
        return web.json_response({"status": "ok", "message": "注册成功，请登录"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def handle_login(request):
    try:
        data = await request.json()
        username = data.get("username", "").strip()
        password = data.get("password", "").strip()
        if not all((AUTH_LIMITER.allow(("login-global",), 300, 60), AUTH_LIMITER.allow(("login-ip", request.remote), 60, 60), AUTH_LIMITER.allow(("login-name", username[:64].casefold()), 8, 300))):
            return web.json_response({"error": "登录尝试过于频繁"}, status=429)
        if len(username) > 64 or len(password) > 256:
            return web.json_response({"error": "用户名或密码错误"}, status=401)
        ok, res = AuthManager.login(username, password)
        if not ok:
            return web.json_response({"error": "用户名或密码错误"}, status=401)
        return web.json_response({"status": "ok", "data": res})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def handle_me(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    return web.json_response({"status": "ok", "user": user})

async def handle_get_accounts(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)

    accounts = DataManager.read_json(ACCOUNTS_FILE, [])
    # 普通用户仅返回自己的账号，超级管理员返回全部
    if user.get("role") != "admin":
        accounts = [a for a in accounts if a.get("owner") == user.get("username")]

    # 附带当前客户端在线状态
    for a in accounts:
        a["is_online"] = a.get("id") in MultiAccountManager.active_clients
    return web.json_response({"status": "ok", "accounts": accounts})

async def handle_qr_start(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        session_id, url, expires = await MultiAccountManager.create_qr_session(user.get("username"))
        return web.json_response({"status": "ok", "session_id": session_id, "url": url, "expires_in": expires})
    except Exception as e:
        return web.json_response({"error": f"生成扫码失败: {str(e)}"}, status=500)

async def handle_qr_check(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        data = await request.json()
        session_id = data.get("session_id")
        res = await MultiAccountManager.check_qr_session(session_id)
        return web.json_response({"status": "ok", "result": res})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def handle_qr_2fa(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        data = await request.json()
        session_id = data.get("session_id")
        password = data.get("password")
        ok, msg = await MultiAccountManager.submit_qr_2fa(session_id, password)
        if not ok:
            return web.json_response({"error": msg}, status=400)
        return web.json_response({"status": "ok", "message": msg})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def handle_toggle_account(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        data = await request.json()
        acc_id = data.get("account_id")
        accounts = DataManager.read_json(ACCOUNTS_FILE, [])
        acc = next((a for a in accounts if a.get("id") == acc_id), None)
        if not acc:
            return web.json_response({"error": "找不到账号"}, status=404)
        if user.get("role") != "admin" and acc.get("owner") != user.get("username"):
            return web.json_response({"error": "无权操作该账号"}, status=403)

        acc["is_active"] = not acc.get("is_active", True)
        DataManager.write_json(ACCOUNTS_FILE, accounts)

        if acc["is_active"]:
            ok, msg = await MultiAccountManager.start_single_account(acc_id)
            if not ok:
                return web.json_response({"status": "warn", "is_active": True, "message": f"已设为启用，但连接告警: {msg}"})
        else:
            await MultiAccountManager.stop_single_account(acc_id)
        return web.json_response({"status": "ok", "is_active": acc["is_active"]})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def handle_reconnect_account(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        data = await request.json()
        acc_id = data.get("account_id")
        accounts = DataManager.read_json(ACCOUNTS_FILE, [])
        acc = next((a for a in accounts if a.get("id") == acc_id), None)
        if not acc:
            return web.json_response({"error": "找不到账号"}, status=404)
        if user.get("role") != "admin" and acc.get("owner") != user.get("username"):
            return web.json_response({"error": "无权操作该账号"}, status=403)

        ok, msg = await MultiAccountManager.start_single_account(acc_id)
        if not ok:
            return web.json_response({"error": f"重连失败: {msg}"}, status=500)
        return web.json_response({"status": "ok", "message": f"账号 [{acc.get('name')}] 重连成功并已上线！"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def handle_save_rules(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        data = await request.json()
        acc_id = data.get("account_id")
        if not acc_id:
            return web.json_response({"error": "缺少 account_id"}, status=400)

        accounts = DataManager.read_json(ACCOUNTS_FILE, [])
        acc = next((a for a in accounts if a.get("id") == acc_id), None)
        if not acc:
            return web.json_response({"error": "账号不存在"}, status=404)
        account_for(user, accounts, acc_id)
        if "enable_grab" in data:
            return web.json_response({"error": "账号抢红包总开关已取消，本次未保存。请刷新页面，在自动化任务中心逐条启停；任务状态未改变。"}, status=400)
        update_account_rules(acc_id, validate_rules(data))
        return web.json_response({"status": "ok", "message": "规则保存成功，已即时热生效"})
    except Forbidden:
        return web.json_response({"error": "无权操作该账号"}, status=403)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    except Exception:
        return web.json_response({"error": "规则保存未完成，请重新读取配置确认状态"}, status=500)

async def handle_get_tasks(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    acc_id = request.query.get("account_id")
    tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])

    accounts = DataManager.read_json(ACCOUNTS_FILE, [])
    visible = []
    for task in tasks:
        if acc_id and task.get("account_id") != acc_id:
            continue
        try:
            task_for(user, accounts, task)
        except (Forbidden, ValueError):
            continue
        visible.append(task)
    tasks = visible

    return web.json_response({"status": "ok", "tasks": tasks, "version": get_app_version(), "workflow_defaults": WORKFLOW_DEFAULTS})


async def handle_get_task_logs(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        # Old clients may send limit; fixed page size cannot be overridden.
        limit = int(request.query.get('limit','10'))
        if not 1<=limit<=200:raise ValueError('记录条数参数无效；每页固定10条')
        page=int(request.query.get('page','1'))
        if not 1<=page<=100000:raise ValueError('页码必须为正整数')
        snapshot=request.query.get('snapshot')
        snapshot=int(snapshot) if snapshot is not None else None
        instance=request.query.get('instance')
        task_id = request.query.get('task_id')
        accounts = DataManager.read_json(ACCOUNTS_FILE, [])
        tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])
        visible = []
        for task in tasks:
            if task_id and str(task.get('id')) != task_id:
                continue
            try:
                task_for(user, accounts, task)
            except (Forbidden, ValueError):
                if task_id:
                    return web.json_response({"error": "无权查看该任务记录"}, status=403)
                continue
            visible.append(task)
        if task_id and not visible:
            return web.json_response({"error": "任务不存在"}, status=404)
        engine = MultiAccountManager.grab_engine
        entry_id=request.query.get('entry_id')
        if entry_id:
            row=engine.journal.detail(visible,entry_id) if engine else None
            if row is None:return web.json_response({'error':'记录已过期、被清理或服务已重启，请刷新列表'},status=404)
            return web.json_response({'status':'ok','entry':row,'version':get_app_version(),
                                      'privacy':'详情仅含受限操作元信息，不含正文、私聊题目答案或凭据'})
        data=engine.journal.page(visible,page,snapshot,instance) if engine else {
            'entries':[],'pagination':{'page':1,'per_page':10,'total':0,'total_pages':1,'has_prev':False,'has_next':False,'snapshot':0,'instance':''}}
        allowed = {task['id']: task for task in visible}
        active = []
        if engine:
            for job in list(engine.jobs.values()):
                task = allowed.get(job.task.get('id'))
                if task and task.get('account_id') == job.key[0] and task.get('owner') == job.task.get('owner'):
                    active.append({'task_id': task['id'], 'task_name': task.get('name', task['id']),
                                   'chat_id': job.key[1], 'message_id': job.key[2],
                                   'state': job.state, 'attempt': job.attempts})
        return web.json_response({'status': 'ok', **data, 'active': active,
                                  'version': get_app_version(), 'storage': 'bounded-memory',
                                  'privacy': '不保存完整群聊、私聊题目或答案；重启后记录清空'})
    except ValueError as exc:
        return web.json_response({'error': str(exc)}, status=400)

async def handle_save_tasks(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    if user.get("role") != "admin":
        return web.json_response({"error": "批量替换任务仅限管理员"}, status=403)
    try:
        data = await request.json()
        if not isinstance(data, list) or len(data) > 2000:
            raise ValueError("任务列表无效或超过上限")
        accounts = DataManager.read_json(ACCOUNTS_FILE, [])
        normalized, ids = [], set()
        for task in data:
            account = task_for(user, accounts, task)
            item = validate_task(task, account)
            if not item.get("id") or item["id"] in ids:
                raise ValueError("任务 ID 缺失或重复")
            ids.add(item["id"])
            normalized.append(item)
        existing = DataManager.read_json(CUSTOM_TASKS_FILE, [])
        if any(t.get("id") == "task_emos_grab" for t in existing) and "task_emos_grab" not in ids:
            raise ValueError("批量保存不能删除受保护任务")
        DataManager.write_json(CUSTOM_TASKS_FILE, normalized)
        return web.json_response({"status": "ok", "message": "任务列表保存成功"})
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    except Exception:
        return web.json_response({"error": "任务保存失败"}, status=500)

async def handle_add_button_keywords(request):
    """试算框“添加到词库”：把按钮文字并入指定抢红包任务的 button_keywords，原子写回。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体无效"}, status=400)
    task_id = data.get("task_id")
    keywords = data.get("keywords")
    if not task_id or not isinstance(keywords, list):
        return web.json_response({"error": "缺少 task_id 或 keywords"}, status=400)
    clean = [str(k).strip()[:100] for k in keywords if str(k).strip()][:100]
    if not clean:
        return web.json_response({"error": "没有可添加的按钮文字"}, status=400)
    tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])
    accounts = DataManager.read_json(ACCOUNTS_FILE, [])
    idx = next((i for i, t in enumerate(tasks) if str(t.get("id")) == str(task_id)), -1)
    if idx < 0:
        return web.json_response({"error": "任务不存在"}, status=404)
    try:
        task_for(user, accounts, tasks[idx])
    except Forbidden:
        return web.json_response({"error": "无权修改该任务"}, status=403)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    task = dict(tasks[idx])
    if task.get("type") != "grab":
        return web.json_response({"error": "仅抢红包任务可加按钮关键词"}, status=400)
    current = task.get("button_keywords")
    current = list(current) if isinstance(current, list) else []
    added = 0
    for kw in clean:
        if kw not in current:
            current.append(kw)
            added += 1
    task["button_keywords"] = current
    # 只校验本次改动的字段：关键词必须是非空字符串列表，整任务重校验会误伤历史遗留配置项
    if not isinstance(current, list) or any(not isinstance(k, str) or not k.strip() for k in current):
        return web.json_response({"error": "关键词格式无效"}, status=400)
    tasks[idx] = task
    DataManager.write_json(CUSTOM_TASKS_FILE, tasks)
    return web.json_response({"status": "ok", "message": "已加入 %d 个按钮关键词（已保存）" % added,
                              "button_keywords": current})


async def handle_preview_task(request):
    """匹配试算：按当前表单的任务+账号配置，纯预测给定正文/按钮的识别结果，不发任何消息。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体无效"}, status=400)
    task = data.get("task")
    if not isinstance(task, dict):
        return web.json_response({"error": "缺少任务数据"}, status=400)
    account_id = task.get("account_id") or data.get("account_id")
    accounts = DataManager.read_json(ACCOUNTS_FILE, [])
    account = next((a for a in accounts if a.get("id") == account_id), None)
    if not account:
        return web.json_response({"error": "账号不存在"}, status=404)
    try:
        account_for(user, accounts, account_id)
    except Forbidden:
        return web.json_response({"error": "无权查看该账号规则"}, status=403)
    task["type"] = task.get("type") or "grab"
    task["account_id"] = account_id
    text = data.get("text") or ""
    buttons = data.get("buttons") or []
    if not isinstance(text, str):
        text = str(text)
    if not isinstance(buttons, list):
        buttons = [buttons]
    try:
        if "workflow" in task and isinstance(task["workflow"], dict):
            task["workflow"] = validate_workflow(task["workflow"])
        result = preview_match(text, buttons, task, DataManager.read_json(GRAB_RULES_FILE, {}).get(account_id, {}))
    except ValueError as e:
        return web.json_response({"error": "配置无效：" + str(e)}, status=400)
    return web.json_response({"status": "ok", "result": result})


WORD_BANK_CATEGORIES = ('packet', 'non_packet', 'ignored')


def _clean_bank_words(value):
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        word = str(item).strip()[:100]
        if word and word not in out:
            out.append(word)
    return out[:500]


def word_bank_get():
    """三类词库统一读取：红包词/非红包词在 word_bank.json，忽略词沿用 system_config（兼容话题按钮写入）。"""
    data = DataManager.read_json(WORD_BANK_FILE, {})
    if not isinstance(data, dict):
        data = {}
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    fwd = cfg.get('unknown_button_forward') if isinstance(cfg, dict) else None
    ignored = fwd.get('ignored_buttons') if isinstance(fwd, dict) else None
    return {
        'packet': _clean_bank_words(data.get('packet')),
        'non_packet': _clean_bank_words(data.get('non_packet')),
        'ignored': _clean_bank_words(ignored),
    }


def word_bank_update(category, add=None, remove=None):
    """增量更新一类词库；忽略词写回 system_config，其它写 word_bank.json。返回更新后的词表。"""
    if category not in WORD_BANK_CATEGORIES:
        raise ValueError('词库类别无效')
    bank = word_bank_get()
    words = list(bank[category])
    for word in _clean_bank_words(remove):
        if word in words:
            words.remove(word)
    for word in _clean_bank_words(add):
        if word not in words:
            words.append(word)
    words = _clean_bank_words(words)
    if category == 'ignored':
        cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
        if not isinstance(cfg, dict):
            cfg = {}
        fwd = cfg.get('unknown_button_forward')
        if not isinstance(fwd, dict):
            fwd = {}
            cfg['unknown_button_forward'] = fwd
        fwd['ignored_buttons'] = words
        DataManager.write_json(SYSTEM_CONFIG_FILE, cfg)
    else:
        data = DataManager.read_json(WORD_BANK_FILE, {})
        if not isinstance(data, dict):
            data = {}
        data[category] = words
        DataManager.write_json(WORD_BANK_FILE, data)
    return words


async def handle_get_word_bank(request):
    """全局词库（读）：红包词 / 非红包词 / 忽略词。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    return web.json_response({"status": "ok", "bank": word_bank_get()})


async def handle_save_word_bank(request):
    """全局词库（写）：category + add/remove 增量更新。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体无效"}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"error": "请求体无效"}, status=400)
    try:
        words = word_bank_update(data.get('category'), data.get('add'), data.get('remove'))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"status": "ok", "message": "词库已保存（热生效）", "words": words, "bank": word_bank_get()})


async def handle_get_unknown_button_forward(request):
    """未识别按钮分析转发配置（读，仅管理员）。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    if user.get("role") != "admin":
        return web.json_response({"error": "仅管理员可查看"}, status=403)
    fwd = ub_config_getter()
    fwd = dict(fwd) if isinstance(fwd, dict) else {}
    fwd.setdefault("enabled", False)
    fwd.setdefault("chat_ref", "")
    entry = (fwd.get('resolved') or {}).get(str(fwd.get('chat_ref') or '').strip(), {})
    topics = entry.get('topics') or {}
    for role, default in (('packet', '红包'), ('nonpacket', '非红包'), ('error', '错误通知'), ('sign', '签到通知')):
        if not fwd.get(role + '_topic_id'):
            fwd[role + '_topic_id'] = topics.get(str(fwd.get(role + '_topic_name') or default))
    fwd.pop("resolved", None)
    return web.json_response({"status": "ok", "config": fwd})


async def handle_save_unknown_button_forward(request):
    """未识别按钮分析转发配置（写，仅管理员）。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    if user.get("role") != "admin":
        return web.json_response({"error": "仅管理员可修改"}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体无效"}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"error": "请求体无效"}, status=400)
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    fwd = cfg.get("unknown_button_forward")
    if not isinstance(fwd, dict):
        fwd = {}
        cfg["unknown_button_forward"] = fwd
    if "enabled" in data:
        fwd["enabled"] = bool(data["enabled"])
    for key in ("chat_ref", "packet_topic_name", "nonpacket_topic_name", "error_topic_name", "sign_topic_name"):
        if key in data:
            fwd[key] = str(data[key])[:200]
    for role in ('packet', 'nonpacket', 'error', 'sign'):
        key = role + '_topic_id'
        if key not in data:
            continue
        value = data[key]
        if value is None or value == '':
            fwd.pop(key, None)
        elif isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit() or not 1 <= int(value) <= 2147483647:
            return web.json_response({'error': key + ' 须为正整数话题 ID'}, status=400)
        else:
            fwd[key] = int(value)
    if "dedup" in data:
        fwd["dedup"] = bool(data["dedup"])
    if "auto_create" in data:
        fwd["auto_create"] = bool(data["auto_create"])
    if "max_per_hour" in data:
        value = data["max_per_hour"]
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 1000:
            return web.json_response({"error": "max_per_hour 须为 0–1000 的整数（0=不限）"}, status=400)
        fwd["max_per_hour"] = value
    if "ignored_buttons" in data:
        value = data["ignored_buttons"]
        if isinstance(value, list):
            fwd["ignored_buttons"] = [str(x).strip()[:100] for x in value if str(x).strip()][:500]
    DataManager.write_json(SYSTEM_CONFIG_FILE, cfg)
    return web.json_response({"status": "ok", "message": "未识别按钮分析转发配置已保存（热生效，无需重启）"})


async def handle_get_manual_submit(request):
    """手动提交配置（读，仅管理员）。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    if user.get("role") != "admin":
        return web.json_response({"error": "仅管理员可查看"}, status=403)
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    m = cfg.get("manual_submit", {})
    m = dict(m) if isinstance(m, dict) else {}
    m.pop("records_file", None)
    return web.json_response({"status": "ok", "config": m})


async def handle_save_manual_submit(request):
    """手动提交配置（写，仅管理员）。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    if user.get("role") != "admin":
        return web.json_response({"error": "仅管理员可修改"}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体无效"}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"error": "请求体无效"}, status=400)
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    m = cfg.get("manual_submit")
    if not isinstance(m, dict):
        m = {}
        cfg["manual_submit"] = m
    if "enabled" in data:
        m["enabled"] = bool(data["enabled"])
    for key in ("chat_ref", "topic_name"):
        if key in data:
            m[key] = str(data[key])[:200]
    if "max_per_hour" in data:
        v = data["max_per_hour"]
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 1000:
            return web.json_response({"error": "max_per_hour 须为 0–1000 整数"}, status=400)
        m["max_per_hour"] = v
    DataManager.write_json(SYSTEM_CONFIG_FILE, cfg)
    return web.json_response({"status": "ok", "message": "手动提交配置已保存（热生效）"})


async def handle_get_at_analyze(request):
    """@分析 转发配置（读）。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    at = _at_analyze_config()
    return web.json_response({"status": "ok", "config": at})


async def handle_save_at_analyze(request):
    """@分析 转发配置（写，仅管理员）。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    if user.get("role") != "admin":
        return web.json_response({"error": "仅管理员可修改"}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "请求体无效"}, status=400)
    if not isinstance(data, dict):
        return web.json_response({"error": "请求体无效"}, status=400)
    from at_analyze import normalize_target
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    at = cfg.get("at_analyze")
    if not isinstance(at, dict):
        at = {}
        cfg["at_analyze"] = at
    if "enabled" in data:
        at["enabled"] = bool(data["enabled"])
    if "target" in data:
        value = str(data["target"])[:200]
        if normalize_target(value) is None:
            return web.json_response({"error": "target 须为 @用户名 / t.me 链接 / 数字群 ID"}, status=400)
        at["target"] = value
    if "account" in data:
        at["account"] = str(data["account"])[:100]
    if "max_per_hour" in data:
        v = data["max_per_hour"]
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 1000:
            return web.json_response({"error": "max_per_hour 须为 0–1000 整数"}, status=400)
        at["max_per_hour"] = v
    DataManager.write_json(SYSTEM_CONFIG_FILE, cfg)
    return web.json_response({"status": "ok", "message": "@分析 转发配置已保存（热生效）"})


async def handle_list_forum_topics(request):
    """用通知机器人列出目标群的真实话题（管理员），供核实与下拉选择。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    ref = request.query.get('chat_ref') or ''
    if not ref:
        cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
        m = cfg.get("manual_submit", {}) if isinstance(cfg, dict) else {}
        ref = (m.get("chat_ref") if isinstance(m, dict) else '') or ''
    rpc = ub_rpc_client()
    if rpc is None:
        return web.json_response({"error": "无可用账号客户端（话题查询需 user 权限，bot 不可用）"}, status=503)
    try:
        entity = await asyncio.wait_for(ub_resolve_chat(rpc, ref), timeout=15)
        GetForumTopicsRequest = _forum_request("GetForumTopicsRequest")
        res = await rpc(GetForumTopicsRequest(entity, None, 0, 0, 100))
        topics = [{"id": getattr(t, 'id', None), "title": str(getattr(t, 'title', ''))}
                  for t in (getattr(res, 'topics', None) or []) if getattr(t, 'id', None)]
        return web.json_response({"status": "ok", "chat_ref": ref, "topics": topics})
    except Exception as exc:
        return web.json_response({"error": type(exc).__name__ + ': ' + str(exc)[:200]}, status=502)


async def handle_test_unknown_button_forward(request):
    """管理员自检：用合成消息跑一遍话题投递链路，返回可诊断结果。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    if user.get("role") != "admin":
        return web.json_response({"error": "仅管理员可测试"}, status=403)
    engine = MultiAccountManager.grab_engine
    forwarder = getattr(engine, "forwarder", None) if engine else None
    if forwarder is None or not getattr(forwarder, "selftest", None):
        return web.json_response({"error": "引擎未就绪"}, status=503)
    try:
        result = await forwarder.selftest()
    except Exception as exc:
        result = {'status': 'error', 'reason': type(exc).__name__ + ': ' + str(exc)[:200]}
    return web.json_response(result)


async def handle_preview_topic_messages(request):
    """试算自动填入源：拉取“红包/非红包”话题里已记录的分析消息，倒序（最新在上）。"""
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        limit = int(request.query.get("limit", "5"))
    except ValueError:
        limit = 5
    limit = max(1, min(limit, 200))
    engine = MultiAccountManager.grab_engine
    forwarder = getattr(engine, "forwarder", None) if engine else None
    if forwarder is None:
        return web.json_response({"status": "ok", "records": [], "note": "引擎未就绪或转发未启用，暂无已记录消息"})
    try:
        records = await forwarder.fetch_records(limit=limit) if forwarder else []
    except Exception:
        records = []
    # 合并手动提交记录（“@提交”），按 ts 倒序统一展示
    try:
        msub_cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {}).get("manual_submit", {})
        mfile = msub_cfg.get("records_file") if isinstance(msub_cfg, dict) else None
        if mfile and os.path.exists(mfile):
            with open(mfile, 'r', encoding='utf-8') as fh:
                mrecords = json.load(fh)
            if isinstance(mrecords, list):
                records = list(records) + [r for r in mrecords if isinstance(r, dict) and r.get('record') == RECORD_TYPE]
    except Exception:
        pass
    records.sort(key=lambda d: (d.get('ts') or 0, d.get('message_id') or 0), reverse=True)
    records = records[:limit]
    slim = []
    for rec in records:
        slim.append({
            "record_id": "%s-%s-%s" % (rec.get('source', 'auto'), rec.get('chat_id'), rec.get('message_id')),
            "source": rec.get('source', 'auto'),
            "packet": bool(rec.get('packet')),
            "chat_id": rec.get('chat_id'),
            "message_id": rec.get('message_id'),
            "account": rec.get('account'),
            "media_type": rec.get('media_type'),
            "text": rec.get('text', ""),
            "buttons": rec.get('buttons', []),
            "ts": rec.get('ts'),
        })
    return web.json_response({"status": "ok", "records": slim})


async def handle_save_single_task(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        data = await request.json()
        task = data.get("task")
        if not task:
            return web.json_response({"error": "缺少任务数据"}, status=400)

        if not isinstance(task, dict):
            raise ValueError("任务数据无效")
        task_id = task.get("id")
        tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])
        accounts = DataManager.read_json(ACCOUNTS_FILE, [])
        existing = next((t for t in tasks if str(t.get("id")) == str(task_id)), None) if task_id else None
        if existing:
            task_for(user, accounts, existing)
            if (existing.get('type')=='grab' and task.get('type','sign')=='grab' and
                    existing.get('account_id')==task.get('account_id') and 'workflow' in existing and 'workflow' not in task):
                task={**task,'workflow':existing['workflow']}
        account = task_for(user, accounts, task)
        task = validate_task(task, account)

        # 严格权限锁：非超级管理员禁止修改 emos 或伪造 is_admin_only
        if user.get("role") != "admin":
            if task_id == "task_emos_grab" or task.get("is_admin_only"):
                return web.json_response({"error": "无权操作管理员专属任务"}, status=403)
            task["owner"] = user.get("username")
            task["is_admin_only"] = False
        else:
            if not task.get("owner"):
                task["owner"] = "admin"

        if not task_id:
            task["id"] = f"task_{uuid.uuid4().hex[:8]}"
            task_id = task["id"]

        idx = next((i for i, t in enumerate(tasks) if str(t.get("id")) == str(task_id)), -1)
        if idx >= 0:
            if user.get("role") != "admin" and tasks[idx].get("is_admin_only"):
                return web.json_response({"error": "无权修改管理员专属任务"}, status=403)
            tasks[idx] = task
        else:
            tasks.append(task)
        DataManager.write_json(CUSTOM_TASKS_FILE, tasks)
        return web.json_response({"status": "ok", "task": task, "message": "任务保存成功"})
    except Forbidden:
        return web.json_response({"error": "无权修改该任务或账号"}, status=403)
    except ValueError as e:
        body = {"error": str(e)}
        if getattr(e, 'field', None) is not None and e.field in WORKFLOW_DEFAULTS:
            body['workflow_field'] = e.field
        return web.json_response(body, status=400)
    except Exception:
        return web.json_response({"error": "任务保存失败"}, status=500)

async def handle_delete_task(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        data = await request.json()
        task_id = data.get("taskId") or data.get("id")
        if not task_id:
            return web.json_response({"error": "缺少 taskId"}, status=400)

        # emos 专属抢红包任务禁止被删除
        if str(task_id) == "task_emos_grab":
            return web.json_response({"error": "emos 专属抢红包任务受系统保护，禁止删除！"}, status=403)

        tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])
        target_t = next((t for t in tasks if str(t.get("id")) == str(task_id)), None)
        if target_t:
            task_for(user, DataManager.read_json(ACCOUNTS_FILE, []), target_t)
            tasks = [t for t in tasks if str(t.get("id")) != str(task_id)]
            DataManager.write_json(CUSTOM_TASKS_FILE, tasks)
        return web.json_response({"status": "ok", "message": "任务已成功删除"})
    except Forbidden:
        return web.json_response({"error": "无权删除该任务"}, status=403)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    except Exception:
        return web.json_response({"error": "任务删除失败"}, status=500)

async def handle_test_task(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    try:
        data = await request.json()
        task = data.get("task")
        if not task:
            task_id = data.get("taskId") or data.get("id")
            if task_id:
                tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])
                task = next((t for t in tasks if str(t.get("id")) == str(task_id)), None)
        if not task:
            return web.json_response({"error": "未找到指定任务数据"}, status=400)
        accounts = DataManager.read_json(ACCOUNTS_FILE, [])
        if isinstance(task, dict) and task.get("id"):
            original = next((t for t in DataManager.read_json(CUSTOM_TASKS_FILE, []) if t.get("id") == task["id"]), None)
            if original:
                task_for(user, accounts, original)
        account = task_for(user, accounts, task)
        task = validate_task(task, account)
        acc_id = task["account_id"]

        client = MultiAccountManager.active_clients.get(acc_id)
        if not client or not client.is_connected():
            print(f"[{get_beijing_time()}] ⚠️ 账号客户端 [{acc_id}] 未连接或未就绪，测试终止")
            return web.json_response({"error": f"该账号客户端 [{acc_id}] 未连接或未就绪"}, status=500)

        # 抢红包任务测试
        if task.get("type") == "grab":
            keywords = task.get("button_keywords", [])
            kw_str = ", ".join(keywords) if isinstance(keywords, list) else str(keywords)
            return web.json_response({
                "status": "ok",
                "result": f"✅ 抢红包任务【{task.get('name')}】处于监听状态：账号 [{acc_id}] 正常，群组 [{task.get('target_chat')}]，Bot [{task.get('target_bot') or '全部'}]，关键词 [{kw_str}]"
            })

        # 签到任务测试
        result = await execute_custom_task(client, task, is_test=True)
        return web.json_response({"status": "ok", "result": result})
    except Forbidden:
        return web.json_response({"error": "无权测试该任务或账号"}, status=403)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    except Exception:
        return web.json_response({"error": "任务执行异常，未自动重试"}, status=500)

# 全局 AI 视觉中枢设置 (仅管理员有权修改)
async def handle_get_ai_config(request):
    user = AuthManager.authenticate_request(request)
    if not user:
        return web.json_response({"error": "未授权"}, status=401)
    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    # 非管理员隐藏具体 key 前半段
    if user.get("role") != "admin":
        key = cfg.get("ai_vision_api_key", "")
        masked_key = (key[:6] + "******" + key[-4:]) if len(key) > 10 else "******"
        return web.json_response({
            "status": "ok",
            "ai_vision_api_base": cfg.get("ai_vision_api_base"),
            "ai_vision_model": cfg.get("ai_vision_model"),
            "ai_vision_api_key_masked": masked_key,
            "is_admin": False
        })
    return web.json_response({"status": "ok", "config": cfg, "is_admin": True})

async def handle_save_ai_config(request):
    user = AuthManager.authenticate_request(request)
    if not user or user.get("role") != "admin":
        return web.json_response({"error": "仅超级管理员有权修改全局 AI 视觉中枢配置"}, status=403)
    try:
        data = await request.json()
        cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
        cfg.update(data)
        DataManager.write_json(SYSTEM_CONFIG_FILE, cfg)
        return web.json_response({"status": "ok", "message": "全局 AI 配置已保存并实时生效"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def handle_test_ai_vision(request):
    user = AuthManager.authenticate_request(request)
    if not user or user.get("role") != "admin":
        return web.json_response({"error": "仅超级管理员有权测试全局 AI 视觉中枢"}, status=403)
    try:
        data = await request.json()
    except Exception:
        data = {}

    cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
    api_base = (data.get("ai_vision_api_base") or cfg.get("ai_vision_api_base", "https://apihub.agnes-ai.com/v1")).rstrip("/")
    api_key = (data.get("ai_vision_api_key") or cfg.get("ai_vision_api_key", "")).strip()
    model = (data.get("ai_vision_model") or cfg.get("ai_vision_model", "agnes-2.0-flash")).strip()

    if not api_key:
        return web.json_response({"error": "API Key 不能为空"}, status=400)

    url = f"{api_base}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": model,
        "messages": [
            {"role": "user", "content": "从选项 [\"测试成功\", \"失败\"] 中选择一个，请直接输出选项文本。"}
        ],
        "max_tokens": 100
    }

    t0 = time.time()
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                elapsed = round((time.time() - t0) * 1000)
                if resp.status == 200:
                    res_json = await resp.json()
                    msg = res_json.get("choices", [{}])[0].get("message", {})
                    reply = (msg.get("content") or msg.get("reasoning_content") or "OK").strip()
                    return web.json_response({
                        "status": "ok",
                        "message": f"连接成功！延迟 {elapsed}ms，模型回复: {reply}",
                        "model": model,
                        "elapsed_ms": elapsed
                    })
                else:
                    err = await resp.text()
                    return web.json_response({"error": f"API 返回错误 (HTTP {resp.status}): {err}"}, status=400)
    except Exception as e:
        return web.json_response({"error": f"请求超时或网络异常: {str(e)}"}, status=500)

async def handle_admin_get_users(request):
    user = AuthManager.authenticate_request(request)
    if not user or user.get("role") != "admin":
        return web.json_response({"error": "仅超级管理员有权查看用户列表"}, status=403)
    users = DataManager.read_json(USERS_FILE, [])
    accounts = DataManager.read_json(ACCOUNTS_FILE, [])
    tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])

    safe_users = []
    for u in users:
        uname = u.get("username")
        u_accounts = [a for a in accounts if a.get("owner") == uname]
        u_acc_ids = {a.get("id") for a in u_accounts}

        u_grab_tasks = [
            t for t in tasks
            if (t.get("owner") == uname or t.get("account_id") in u_acc_ids) and t.get("type") == "grab"
        ]
        u_sign_tasks = [
            t for t in tasks
            if (t.get("owner") == uname or t.get("account_id") in u_acc_ids) and t.get("type") != "grab"
        ]

        is_super = (u.get("role") == "admin" and u.get("tg_id") == SUPER_ADMIN_ID) or u.get("id") == "u_admin"

        safe_users.append({
            "id": u.get("id"),
            "username": uname,
            "role": u.get("role"),
            "tg_id": u.get("tg_id"),
            "created_at": u.get("created_at"),
            "account_count": len(u_accounts),
            "grab_count": len(u_grab_tasks),
            "sign_count": len(u_sign_tasks),
            "total_tasks": len(u_grab_tasks) + len(u_sign_tasks),
            "is_super_admin": is_super
        })
    return web.json_response({"status": "ok", "users": safe_users})

async def handle_admin_delete_user(request):
    user = AuthManager.authenticate_request(request)
    if not user or user.get("role") != "admin":
        return web.json_response({"error": "仅超级管理员有权删除用户"}, status=403)
    try:
        data = await request.json()
        target_uid = data.get("userId") or data.get("id")
        target_uname = data.get("username")

        users = DataManager.read_json(USERS_FILE, [])
        target_user = next((u for u in users if u.get("id") == target_uid or (target_uname and u.get("username") == target_uname)), None)
        if not target_user:
            return web.json_response({"error": "目标用户不存在"}, status=404)

        # 保护系统核心超级管理员
        if target_user.get("id") == "u_admin" or target_user.get("tg_id") == SUPER_ADMIN_ID or target_user.get("username").lower() == "admin":
            return web.json_response({"error": "系统核心超级管理员受安全策略保护，禁止删除！"}, status=403)
        if target_user.get("username") == user.get("username"):
            return web.json_response({"error": "无法删除当前已登录的自身账号"}, status=400)

        target_uname = target_user.get("username")

        # 1. 级联停止并清理该用户绑定的所有 TG 账号
        accounts = DataManager.read_json(ACCOUNTS_FILE, [])
        user_accs = [a for a in accounts if a.get("owner") == target_uname]
        for acc in user_accs:
            acc_id = acc.get("id")
            await MultiAccountManager.stop_single_account(acc_id)
        accounts = [a for a in accounts if a.get("owner") != target_uname]
        DataManager.write_json(ACCOUNTS_FILE, accounts)

        # 2. 级联清理该用户的所有任务
        tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])
        user_acc_ids = {a.get("id") for a in user_accs}
        tasks = [t for t in tasks if t.get("owner") != target_uname and t.get("account_id") not in user_acc_ids]
        DataManager.write_json(CUSTOM_TASKS_FILE, tasks)

        # 3. 从用户列表中剔除
        users = [u for u in users if u.get("id") != target_user.get("id")]
        DataManager.write_json(USERS_FILE, users)

        print(f"[{get_beijing_time()}] 🗑️ 超级管理员已删除用户【{target_uname}】及其附属账号与任务")
        return web.json_response({"status": "ok", "message": f"用户【{target_uname}】及其下属账号与任务已成功清理"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def handle_admin_get_user_tasks(request):
    user = AuthManager.authenticate_request(request)
    if not user or user.get("role") != "admin":
        return web.json_response({"error": "仅超级管理员有权查看用户任务"}, status=403)
    target_uname = request.query.get("username")
    if not target_uname:
        return web.json_response({"error": "缺少 username 参数"}, status=400)

    accounts = DataManager.read_json(ACCOUNTS_FILE, [])
    tasks = DataManager.read_json(CUSTOM_TASKS_FILE, [])

    u_accounts = [a for a in accounts if a.get("owner") == target_uname]
    u_acc_ids = {a.get("id") for a in u_accounts}

    u_tasks = [t for t in tasks if t.get("owner") == target_uname or t.get("account_id") in u_acc_ids]
    return web.json_response({
        "status": "ok",
        "username": target_uname,
        "accounts": u_accounts,
        "tasks": u_tasks
    })

async def handle_code_wallet(request):
    user = AuthManager.authenticate_request(request)
    if not user or user.get('role') != 'admin':
        return web.json_response({'error':'仅管理员可操作'}, status=403 if user else 401)
    stage = '读取抢码监控状态'
    try:
        if MultiAccountManager.wallet is None:
            MultiAccountManager.wallet = WalletMonitor(os.path.join(DATA_DIR, 'code_wallet_state.json'))
        wallet = MultiAccountManager.wallet
        if request.method == 'POST':
            data = await request.json()
            action = data['action']
            if action == 'login':
                stage = '钱包登录：请确认账号和密码字段均已填写'
                name, password = data['username'], data['password']
                if not all(isinstance(x,str) and 0<len(x)<=512 for x in (name,password)): raise ValueError
                await wallet.login(name,password)
            elif action == 'stop':
                stage = '保存停止监听状态'
                wallet.configure('',0);wallet.last='监听已停止'
            elif action == 'start':
                from telethon import utils
                from telethon.tl.functions.messages import CheckChatInviteRequest
                from telethon.tl.types import ChatInviteAlready
                generation = wallet.generation
                stage = '选择在线 TG 账号'
                account = data['account']; client = MultiAccountManager.active_clients.get(account)
                if wallet.session is None or not client or not client.is_connected():
                    return web.json_response({'error':'请先登录钱包，并选择在线 TG 账号'},status=409)
                stage = '解析监听群：请检查群引用及所选 TG 账号是否已入群'
                kind, ref = group_ref(data['group'])
                if kind == 'invite':
                    invite = await asyncio.wait_for(client(CheckChatInviteRequest(ref)),8)
                    if not isinstance(invite,ChatInviteAlready): raise ValueError
                    ref = str(utils.get_peer_id(invite.chat))
                peer = await resolve_cleanup_chat(client,ref)
                reward_on=data.get('emoji_reply') is True
                name=data.get('report_name','') if reward_on else ''
                if not isinstance(name,str) or (name and not re.fullmatch(r'[\w.@-]{1,64}',name)):
                    return web.json_response({'error':'积分用户名限 1–64 个文字、数字、点、@、横线或下划线'},status=400)
                stage = '核对监听账号身份与当前会话'
                me=await asyncio.wait_for(client.get_me(),8) if reward_on else None
                if reward_on and not me: raise ValueError
                if generation != wallet.generation or not wallet.session: raise ValueError
                stage = '保存监听设置'
                wallet.configure(account,utils.get_peer_id(peer),reward_on,name,(me.id,me.username or '') if me else (None,''));wallet.last='监听中'
            else: raise ValueError
        return web.json_response(wallet.status(), headers={'Cache-Control':'no-store'})
    except WalletLoginError as exc:
        return web.json_response({'error':str(exc)},status=400)
    except Exception:
        return web.json_response({'error':f'未完成：{stage}'},status=400)


async def serve_admin_html(request):
    try:
        html_path = os.path.join(BASE_DIR, "web_admin.html")
        with open(html_path, "r", encoding="utf-8") as f:
            content = f.read()
        return web.Response(text=content, content_type='text/html')
    except Exception as e:
        return web.Response(text=f"web_admin.html 未找到或读取失败: {e}", status=404)

async def start_web_server():
    app = web.Application(client_max_size=1024 * 1024)
    # 页面路由
    app.router.add_get('/', serve_admin_html)
    app.router.add_get('/api/code-wallet',handle_code_wallet)
    app.router.add_post('/api/code-wallet',handle_code_wallet)

    # 鉴权
    app.router.add_post('/api/auth/register', handle_register)
    app.router.add_post('/api/auth/login', handle_login)
    app.router.add_get('/api/auth/me', handle_me)

    # 账号管理与扫码
    app.router.add_get('/api/accounts', handle_get_accounts)
    app.router.add_post('/api/accounts/qr/start', handle_qr_start)
    app.router.add_post('/api/accounts/qr/check', handle_qr_check)
    app.router.add_post('/api/accounts/qr/2fa', handle_qr_2fa)
    app.router.add_post('/api/accounts/toggle', handle_toggle_account)
    app.router.add_post('/api/accounts/reconnect', handle_reconnect_account)

    # 抢红包规则（规则页已物理删除；仅保留写接口，保存时仍拒绝遗留主开关字段）
    app.router.add_post('/api/rules', handle_save_rules)

    # 签到任务
    app.router.add_get('/api/tasks', handle_get_tasks)
    app.router.add_get('/api/tasks/logs', handle_get_task_logs)
    app.router.add_post('/api/tasks', handle_save_tasks)
    app.router.add_post('/api/tasks/save_single', handle_save_single_task)
    app.router.add_post('/api/tasks/preview', handle_preview_task)
    app.router.add_post('/api/tasks/add_button_keywords', handle_add_button_keywords)
    app.router.add_get('/api/tasks/preview/topic-messages', handle_preview_topic_messages)
    app.router.add_post('/api/tasks/delete', handle_delete_task)
    app.router.add_post('/api/tasks/test', handle_test_task)

    # 全局 AI 视觉中枢
    app.router.add_get('/api/system/ai_config', handle_get_ai_config)
    app.router.add_post('/api/system/ai_config', handle_save_ai_config)
    app.router.add_get('/api/system/word-bank', handle_get_word_bank)
    app.router.add_post('/api/system/word-bank', handle_save_word_bank)
    app.router.add_get('/api/system/unknown-button-forward', handle_get_unknown_button_forward)
    app.router.add_get('/api/system/monitor-sources', handle_monitor_sources)
    app.router.add_post('/api/system/monitor-sources', handle_monitor_sources)
    app.router.add_get('/api/system/personal-replies', handle_personal_replies)
    app.router.add_post('/api/system/personal-replies', handle_personal_replies)
    app.router.add_get('/api/system/personal-reply-dialogs', handle_personal_reply_dialogs)
    app.router.add_get('/api/system/personal-reply-templates', handle_personal_reply_templates)
    app.router.add_post('/api/system/personal-reply-templates', handle_personal_reply_templates)
    app.router.add_get('/api/history/clean-account-chat', handle_chat_cleanup_status)
    app.router.add_post('/api/history/clean-account-chat', handle_clean_account_chat)
    app.router.add_get('/api/history/clean-account-chat/preset', handle_chat_cleanup_preset)
    app.router.add_post('/api/history/clean-account-chat/preset', handle_chat_cleanup_preset)
    app.router.add_post('/api/history/clean-account-chat/stop', handle_stop_chat_cleanup)
    app.router.add_post('/api/history/clean-account-chat/resolve', handle_chat_cleanup_resolve)
    app.router.add_post('/api/history/clean-account-chat/inspect', handle_chat_cleanup_inspect)
    app.router.add_post('/api/history/clean-account-chat/search', handle_chat_cleanup_search)
    app.on_shutdown.append(shutdown_chat_cleanup_jobs)
    app.router.add_post('/api/system/unknown-button-forward', handle_save_unknown_button_forward)
    app.router.add_post('/api/system/unknown-button-forward/test', handle_test_unknown_button_forward)
    app.router.add_get('/api/system/manual-submit', handle_get_manual_submit)
    app.router.add_post('/api/system/manual-submit', handle_save_manual_submit)
    app.router.add_get('/api/system/at-analyze', handle_get_at_analyze)
    app.router.add_post('/api/system/at-analyze', handle_save_at_analyze)
    app.router.add_get('/api/system/forum-topics', handle_list_forum_topics)
    app.router.add_post('/api/ai/test', handle_test_ai_vision)

    # 用户管理 (超级管理员)
    app.router.add_get('/api/admin/users', handle_admin_get_users)
    app.router.add_post('/api/admin/users/delete', handle_admin_delete_user)
    app.router.add_get('/api/admin/users/tasks', handle_admin_get_user_tasks)

    # 自动化历史聊天清理
    app.router.add_post('/api/history/clean', handle_clean_history)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.getenv("PORT", os.getenv("SERVER_PORT", os.getenv("WEB_PORT", 20224))))
    site_server = web.TCPSite(runner, '0.0.0.0', port)
    await site_server.start()
    print(f"[{get_beijing_time()}] 🚀 Web 管理后台服务已就绪: http://0.0.0.0:{port}")

# ==================== 主入口程序 ====================
async def main():
    print("=" * 60)
    print("🌟 Telegram 多账号多群抢红包与全局 AI 视觉签到中枢启动中...")
    print("=" * 60)

    # 1. 启动 Web 服务
    await start_web_server()

    # 2. 启动并核验通知 Bot；不可用时不借用领取账号发送管理通知。
    bot_client = None
    try:
        bot_session = os.path.join(BASE_DIR, "notifier_bot")
        bot_client = TelegramClient(
            bot_session,
            API_ID,
            API_HASH,
            catch_up=False,
            sequential_updates=True,
            flood_sleep_threshold=60,
            connection_retries=None,
            retry_delay=3,
            auto_reconnect=True,
            timeout=15,
            request_retries=10
        )
        await bot_client.start(bot_token=NOTIFY_BOT_TOKEN)
        expected_bot_id = int(NOTIFY_BOT_TOKEN.split(':', 1)[0])
        await require_notification_bot(bot_client, expected_id=expected_bot_id)
        MultiAccountManager.bot_client = bot_client
        print("✅ Telegram 通知机器人启动成功（已核验 Bot 类型和配置身份，不输出身份值）")
        _probe = None

        # 启动时向号主提示底部设置键盘
        try:
            await bot_client.send_message(
                SUPER_ADMIN_ID,
                "✅ **监控系统已启动！**\n请使用下方底部的【设置】按钮调出控制面板。",
                buttons=[[Button.text("设置", resize=True)]]
            )
            print("✅ 通知机器人启动提示发送接口已返回（不代表用户已读）")
        except Exception as exc:
            print(f"⚠️ 通知机器人启动提示未确认，未使用个人账号补发: {type(exc).__name__}")

        @bot_client.on(events.NewMessage(chats=SUPER_ADMIN_ID, pattern=r"^(设置|⚙️|/start|/settings)$"))
        async def bot_settings_handler(event):
            await event.respond(get_panel_text("main"), buttons=get_settings_markup())

        @bot_client.on(events.CallbackQuery())
        async def bot_callback_handler(event):
            if event.sender_id != SUPER_ADMIN_ID:
                return
            data = event.data.decode('utf-8')
            if data.startswith('ubpos:'):
                # 非红包话题“✅ 这是红包”：把该按钮文字加入全局红包词库（所有任务新建可选）
                payload = data[len('ubpos:'):]
                if '|' in payload:
                    acc_id, word = payload.split('|', 1)
                    rules = DataManager.read_json(GRAB_RULES_FILE, {})
                    word = str(word or '').strip()[:100]
                    if isinstance(rules.get(acc_id), dict) and word:
                        word_bank_update('packet', add=[word])
                        await event.answer('已加入全局红包词库：' + word[:30] + '（新建任务可下拉选择导入）', alert=True)
                    else:
                        await event.answer('账号规则不存在或词为空，无法加入红包词库', alert=True)
                else:
                    await event.answer('无效的指定红包指令', alert=True)
                return
            if data.startswith('ubneg:'):
                # 非红包话题“我不认可这是红包”：把按钮文字加入账号忽略词表，永久静默
                payload = data[len('ubneg:'):]
                if '|' in payload:
                    acc_id, word = payload.split('|', 1)
                    rules = DataManager.read_json(GRAB_RULES_FILE, {})
                    if isinstance(rules.get(acc_id), dict):
                        # 独立忽略列表：只让转发静默，绝不写进抢包词表（否则该按钮永远不被抢）
                        cfg = DataManager.read_json(SYSTEM_CONFIG_FILE, {})
                        fwd = cfg.get('unknown_button_forward')
                        if not isinstance(fwd, dict):
                            fwd = {}
                            cfg['unknown_button_forward'] = fwd
                        ignored = fwd.setdefault('ignored_buttons', [])
                        if not isinstance(ignored, list):
                            ignored = []
                            fwd['ignored_buttons'] = ignored
                        if word not in ignored:
                            ignored.append(word)
                            DataManager.write_json(SYSTEM_CONFIG_FILE, cfg)
                        await event.answer('已加入忽略列表：' + word[:30] + '（该按钮以后不再提示；不影响抢红包）', alert=True)
                    else:
                        await event.answer('账号规则不存在，无法加入忽略词表', alert=True)
                else:
                    await event.answer('无效的忽略指令', alert=True)
                return
            if data in {"grab_on", "grab_off", "all_on", "all_off"}:
                await event.answer("抢红包总开关已取消，请在 Web 自动化任务中心逐条启停。本操作未修改任何开关。", alert=True)
                return
            r = get_admin_rules()
            port = int(os.getenv("PORT", os.getenv("SERVER_PORT", os.getenv("WEB_PORT", 20224))))

            if data == "view_all_settings":
                rep_str = "✅ 已开启" if r.get("enable_repeat", False) else "🚫 已关闭"
                pre_speak_str = "✅ 开启 (先发言再抢包)" if r.get("enable_pre_speak", False) else "🚫 关闭 (直接秒抢)"
                auto_del_str = f"✅ 开启 ({r.get('delete_delay', 0)}s 后撤回)" if r.get("enable_auto_delete", False) else "🚫 关闭 (不撤回)"
                words_count = len(r.get("trigger_words", []))
                d_min = format_duration(int(r.get('delay_min', 60)))
                d_max = format_duration(int(r.get('delay_max', 300)))

                msg = (
                    f"📊 【系统运行状态总览】\n\n"
                    f"🎯 监控群组：{(r.get('target_chats') or ['未配置'])[0]}\n"
                    f"🤖 目标机器人：{(r.get('target_bots') or ['未配置'])[0]}\n"
                    "🧧 抢红包启停：按每条任务自己的开关执行\n"
                    f"💬 前置保活发言：{pre_speak_str}\n"
                    f"🧹 发言自动撤回：{auto_del_str}\n"
                    f"📚 活跃词库词数：{words_count} 个短词\n"
                    f"🦜 复读机跟随：{rep_str}\n"
                    f"🕒 每天签到时间：北京时间 {r.get('sign_time', '08:30')}\n"
                    f"⏳ 防封延迟范围：{d_min} ~ {d_max}"
                )
                await event.answer(msg, alert=True)
                return

            if data == "view_usage_help":
                help_msg = (
                    "📖 **【系统全功能使用说明与口令手册】**\n\n"
                    "👑 **【专属号主权限防护】**\n"
                    f"系统内置底层数字 ID 鉴权锁（仅当前管理员 `{SUPER_ADMIN_ID}` 有权操作）。\n\n"
                    "⚡ **【全局群内 @ 快捷遥控口令】**\n"
                    "可在任何群聊/私聊直接发送：\n"
                    "• 抢红包任务启停请在 Web 自动化任务中心逐条设置\n"
                    "• `@发言` / `@关闭发言`\n"
                    "• `@撤回` / `@关闭撤回`\n"
                    "• 原总开关与一键启停指令已取消，不会修改任务状态\n\n"
                    "🎛️ **【核心按钮功能详解】**\n"
                    "• **一键回群看红包**: 快速直达已配置的目标群\n"
                    "• **抢红包任务**: 按各任务开关监听并处理匹配按钮/口令\n"
                    "• **前置发言**: 看见红包先发一句短词过活跃检测\n"
                    "• **自动撤回**: 抢包后按设定秒数自动无痕撤回发言\n"
                    "• **打开 Web 策略后台**: 在线进行多账号与多模态签到管理"
                )
                await event.edit(help_msg, buttons=[[Button.inline("⬅️ 返回主控制面板", b"menu_main")]])
                return

            if data == "menu_main":
                await event.edit(get_panel_text("main"), buttons=get_settings_markup())
                return

            if data == "menu_web_admin":
                link = f"http://{get_public_ip()}:{port}/"
                text = (
                    f"🌐 **Web 策略与多账号任务后台**\n\n"
                    f"🔗 [打开控制后台]({link})\n"
                    "请使用 Web 管理员密码登录；数字 TG ID 不再作为登录凭据。"
                )
                await event.edit(text, buttons=[[Button.inline("⬅️ 返回主控制面板", b"menu_main")]])
                return

            # 开关切换
            if data == "pre_speak_on": update_admin_rules({"enable_pre_speak": True})
            elif data == "pre_speak_off": update_admin_rules({"enable_pre_speak": False})
            elif data == "auto_del_on": update_admin_rules({"enable_auto_delete": True})
            elif data == "auto_del_off": update_admin_rules({"enable_auto_delete": False})
            elif data == "rep_on": update_admin_rules({"enable_repeat": True})
            elif data == "rep_off": update_admin_rules({"enable_repeat": False})
            elif data == "sleep_on": update_admin_rules({"sleep_enable": True})
            elif data == "sleep_off": update_admin_rules({"sleep_enable": False})
            elif data == "sign_on": update_admin_rules({"enable_sign": True})
            elif data == "sign_off": update_admin_rules({"enable_sign": False})
            elif data == "sign_delay_toggle": update_admin_rules({"enable_delay": not r.get("enable_delay", True)})
            elif data == "sign_mode_toggle":
                cur_m = r.get("sign_mode", "hitokoto")
                update_admin_rules({"sign_mode": "clean" if cur_m == "hitokoto" else "hitokoto"})

            try:
                await event.edit(get_panel_text("main"), buttons=get_settings_markup())
            except Exception:
                pass
    except Exception as e:
        MultiAccountManager.bot_client = None
        if bot_client is not None:
            try:
                await asyncio.wait_for(bot_client.disconnect(), timeout=10)
            except Exception:
                pass
        print(f"⚠️ 通知机器人启动跳过或异常，管理推送已暂停且不回退个人账号: {type(e).__name__}")

    # 3. 有序启动所有已启用的账号客户端 (杜绝并发冲突与 GC 回收)
    await MultiAccountManager.start_all_accounts()

    # 3.5 账号就绪后用 user 权限探测真实话题列表（bot 无话题查询权限）
    _probe_fn = globals().get('probe_forum_topics')
    if _probe_fn:
        _probe = asyncio.create_task(_probe_fn())
        _probe.add_done_callback(lambda t: t.exception() and print("⚠ 话题探测异常: %s" % type(t.exception()).__name__))

    # 4. 启动定时调度后台协程、自动保活看门狗与历史聊天清理看门狗
    MultiAccountManager.spawn_task(background_scheduler())
    MultiAccountManager.spawn_task(account_watchdog())
    MultiAccountManager.spawn_task(auto_history_cleaner_loop())

    # 保持主进程运行
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        if MultiAccountManager.wallet: await MultiAccountManager.wallet.close()

def get_public_ip():
    try:
        req = urllib.request.Request("https://api.ipify.org", headers={'User-Agent': 'Mozilla/5.0'})
        return urllib.request.urlopen(req, timeout=5).read().decode('utf8')
    except Exception:
        return "127.0.0.1"

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n服务已平滑退出")
