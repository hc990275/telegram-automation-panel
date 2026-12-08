"""Pure, offline-testable account/task authorization and input validation."""
import copy
import time
from workflow_policy import validate_workflow, WORD_SEEDS, WORD_LAYER_KEYS


class Forbidden(ValueError):
    pass


class AttemptLimiter:
    def __init__(self, maximum_keys=2048, clock=time.monotonic):
        self.maximum_keys, self.clock, self.entries = maximum_keys, clock, {}

    def allow(self, key, limit, seconds):
        now = self.clock()
        if len(self.entries) >= self.maximum_keys:
            self.entries = {k: v for k, v in self.entries.items() if v[1] > now}
        count, until = self.entries.get(key, (0, now + seconds))
        if until <= now:
            count, until = 0, now + seconds
        if key not in self.entries and len(self.entries) >= self.maximum_keys:
            return False
        self.entries[key] = (count + 1, until)
        return count < limit


def account_for(user, accounts, account_id):
    account = next((a for a in accounts if a.get("id") == account_id), None)
    if not account:
        raise ValueError("账号不存在")
    if user.get("role") != "admin" and (
        account_id == "acc_admin_primary" or account.get("owner") != user.get("username")
    ):
        raise Forbidden("无权操作该账号")
    return account


def task_for(user, accounts, task):
    if not isinstance(task, dict):
        raise ValueError("任务数据无效")
    account = account_for(user, accounts, task.get("account_id"))
    if user.get("role") != "admin" and (
        task.get("is_admin_only") or task.get("id") == "task_emos_grab"
        or task.get("owner") not in (None, "", user.get("username"))
    ):
        raise Forbidden("无权操作该任务")
    return account


def words(value, default=()):
    if value is None:
        value = list(default)
    if isinstance(value, str):
        value = value.replace("，", ",").replace("\n", ",").split(",")
    if not isinstance(value, list) or len(value) > 50:
        raise ValueError("关键词/发言列表无效")
    if any(not isinstance(item, str) or len(item) > 200 for item in value):
        raise ValueError("关键词/发言长度无效")
    return list(dict.fromkeys(item.strip() for item in value if item.strip()))


def validate_rules(data):
    if not isinstance(data, dict):
        raise ValueError("规则数据无效")
    result = copy.deepcopy(data)
    # Old cached clients may still send this retired switch. It never changes tasks.
    result.pop("enable_grab", None)
    for name in ("enable_repeat", "enable_pre_speak", "enable_auto_delete", "sleep_enable", "enable_sign", "enable_delay"):
        if name in result and not isinstance(result[name], bool):
            raise ValueError("规则开关必须为布尔值")
    for name in ("button_keywords", "trigger_words", "target_chats", "target_bots"):
        if name in result:
            result[name] = words(result[name])
    for name in ("candidate_body_words", "candidate_button_words", "candidate_words",
                 "button_exclude_words", "button_negative_words", "negative_words",
                 "preparing_words", "end_words", "lock_words", "success_words", "retry_words",
                 "rejected_words", "failed_words"):
        if name in result:
            result[name] = words(result[name])
    if "delete_delay" in result:
        delay = result["delete_delay"]
        if isinstance(delay, bool) or not isinstance(delay, int) or not 0 <= delay <= 3600:
            raise ValueError("撤回延时须为 0–3600 秒")
    for name in ("sleep_start", "sleep_end"):
        if name in result:
            value = result[name]
            try:
                hour, minute = map(int, value.split(":"))
                if not 0 <= hour <= 23 or not 0 <= minute <= 59:
                    raise ValueError()
            except (ValueError, TypeError, AttributeError):
                raise ValueError("休眠时间须为 HH:MM") from None
    return result


def validate_task(task, account):
    if not isinstance(task, dict):
        raise ValueError("任务数据无效")
    result = copy.deepcopy(task)
    for name in ("id", "name", "account_id"):
        if name in result and (not isinstance(result[name], str) or len(result[name]) > 200):
            raise ValueError("任务标识或名称无效")
    if result.get("type", "sign") not in ("grab", "sign"):
        raise ValueError("任务类型无效")
    result.setdefault("type", "sign")
    for name in ("enabled", "is_admin_only", "enable_pre_speak", "enable_auto_delete"):
        if name in result and not isinstance(result[name], bool):
            raise ValueError("任务开关必须为布尔值")
    result["owner"] = account.get("owner") or "admin"
    if result.get("id") == "task_emos_grab":
        if account.get("id") != "acc_admin_primary":
            raise ValueError("受保护任务必须绑定管理员账号")
        result["is_admin_only"] = True
    if result["type"] == "grab":
        if 'workflow' in result:
            result['workflow'] = validate_workflow(result['workflow'])
        for name in ("target_chat", "target_bot"):
            if not isinstance(result.get(name, ""), str) or len(result.get(name, "")) > 2000:
                raise ValueError("任务目标无效")
        if not result.get("target_chat", "").strip():
            raise ValueError("抢红包任务必须指定目标群")
        for name in ("message_keywords", "button_keywords", "trigger_words"):
            if name in result:
                result[name] = words(result[name])
        if "delete_delay" in result:
            validate_rules({"delete_delay": result["delete_delay"]})
    else:
        if not isinstance(result.get("actions", []), list) or len(result.get("actions", [])) > 100:
            raise ValueError("任务动作列表无效")
    return result


def seed_word_defaults(rule):
    """给账号规则补齐可配置词表（缺省键=写默认初值；显式空表=关闭，不被覆盖）。
    旧 candidate_words 迁移为按钮候选词、正文候选词留空（需要时后台再填）。"""
    if not isinstance(rule, dict):
        return rule
    if ('candidate_body_words' not in rule and 'candidate_button_words' not in rule
            and isinstance(rule.get('candidate_words'), list)):
        rule['candidate_body_words'] = []
        rule['candidate_button_words'] = list(rule['candidate_words'])
    for key, seed in WORD_SEEDS.items():
        if key not in rule:
            rule[key] = list(seed)
    return rule


def migrate_task_from_rule(task, rule=None):
    """把账号规则中该红包任务缺少的配置补进任务自身（只补缺失，不覆盖任务显式值；幂等）。
    用途：各任务各自持有词表与前置设置，规则页隐藏后任务仍完整可用。"""
    if not isinstance(task, dict) or task.get("type", "sign") != "grab" or not isinstance(rule, dict):
        return task
    for key in ("button_keywords", "trigger_words", "message_keywords",
                "enable_pre_speak", "enable_auto_delete", "delete_delay"):
        if key not in task and key in rule:
            task[key] = copy.deepcopy(rule[key])
    wf = task.get("workflow")
    if not isinstance(wf, dict):
        wf = {}
    filled = []
    for key in WORD_LAYER_KEYS:
        if key not in wf and isinstance(rule.get(key), list):
            wf[key] = list(rule[key])
            filled.append(key)
    if filled:
        task["workflow"] = wf
    return task


def bridge_rules(tasks, account_id, updates):
    """Legacy controls update shared task fields, without enabling disabled tasks."""
    result = copy.deepcopy(tasks)
    for task in result:
        if task.get("type") != "grab" or task.get("account_id") != account_id:
            continue
        for field in ("button_keywords", "trigger_words", "enable_pre_speak", "enable_auto_delete", "delete_delay"):
            if field in updates:
                task[field] = copy.deepcopy(updates[field])
        # Do not rewrite the distinct targets of independently authored tasks.
        if task.get("id") == "task_emos_grab" or task.get("legacy_rules"):
            for source, target in (("target_chats", "target_chat"), ("target_bots", "target_bot")):
                if source in updates:
                    task[target] = ",".join(updates[source])
    return result
