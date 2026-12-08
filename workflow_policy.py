"""Pure task-local workflow schema; omitted options retain conservative defaults."""
import copy
import math
import re

# 词表配置初值（不是匹配逻辑）：作为各词表缺省值与账号规则迁移默认值，后台可改可清空；
# 清空 = 该类过滤/触发关闭。匹配代码本身不含业务词。
WORD_SEEDS = {
    # 候选触发词拆两层：正文默认留空（只按按钮触发；需要时在后台自己填），按钮词保持原触发面。
    'candidate_body_words': [],
    'candidate_button_words': ['红包', '紅包', '🧧', '口令'],
    'button_keywords': ['领取红包', '領取紅包', '抢红包', '搶紅包', '拆红包', '拆紅包', '红包', '紅包', '🧧', '点击领取', '點擊領取', '立即领取', '立即領取'],
    'button_exclude_words': ['上一页', '下一页', '上一頁', '下一頁', '领取记录', '領取記錄', '查看名单', '查看名單', '解锁', '解鎖', '仅发起人', '僅發起人', 'unlock'],
    'button_negative_words': ['抽奖', '搶獎', '乞讨', '乞討', '打赏', '打賞', '设置', '設置', '設定', '官网', '官網', '面板', '下一页', '下一頁', '上一页', '上一頁', '返回'],
    'negative_words': ['抽奖活动', '乞讨', '乞討', '中奖人数', '开奖条件', '设置面板', '設置面板', '設定面板', '积分历史流水', '积分流水', '积分历史'],
    'preparing_words': ['正在准备红包', '准备红包', '生成红包', '红包正在准备', '稍等', '请等待', '请稍后', '稍候'],
    'end_words': ['已领完', '被领完', '已被领完', '已領完', '已被領完', '已抢完', '被抢完', '已被抢完', '已搶完', '已被搶完',
                   '已被领光', '已被搶光', '已被抢光', '已经被抢光', '已經被搶光', '已经领取完毕', '已經領取完畢',
                   '已过期', '过期', '已過期', '過期', '已失效', '失效', '已作废', '作废', '已作廢', '已结束', '结束', '已結束', '結束', 'expired'],
    'lock_words': ['红包已锁定', '尚未解锁', '红包未解锁', '解锁', '解鎖', '仅发起人', '僅發起人', 'only creator', 'only sender'],
    # 硬性拒绝词：命中=条件不满足，停止领取（无权限/不足/不能…）。
    'rejected_words': ['回答错误', '回答錯誤', '答错', '答錯', '无权限', '没有权限', '不能', '不能领取', '不足',
                       '无法', '尚未', '资格', '資格', 'not eligible', 'denied'],
    # 失败/可重试词：命中=本次未领成，允许稍后重试（领取失败/未领取…）；回调答复路径按拒绝处理。
    'failed_words': ['失败', '领取失败', '领取失敗', '未成功', '未领取', '未領取', '未获得', '未獲得',
                     '没有领到', '未领到', 'already claimed', 'failed', 'error'],
}
# 匹配层实际读取的键：任务级覆盖 → 账号规则 → 缺省初值。
WORD_LAYER_KEYS = ('candidate_body_words', 'candidate_button_words', 'button_exclude_words', 'button_negative_words',
                   'negative_words', 'preparing_words', 'end_words', 'lock_words',
                   'rejected_words', 'failed_words')

DEFAULTS = {
    'mode': 'once', 'wait_unlock': False, 'retry_interval': 1.0, 'cooldown_resume': True, 'retry_unknown': True,
    'callback_poll_interval': 0.2, 'callback_poll_attempts': 4,
    'allow_callback': True, 'allow_text': True, 'allow_start': True, 'allow_password': True,
    'prespeak_timing': 'before_claim', 'prespeak_mode': 'random', 'prespeak_repeat': False,
    'prespeak_delay': 0.0, 'retract_timing': 'delay', 'reply_mode': 'plain',
    'scan_recent': False, 'history_limit': 20, 'history_minutes': 15,
    'listen_private': False, 'quiz_enabled': False, 'quiz_bot': '', 'quiz_format': 'number', 'quiz_timeout': 60,
    'quiz_limit': 1, 'quiz_words': [], 'max_attempts': 0, 'max_seconds': 0,
    'notify_unknown': True, 'notify_error': True, 'notify_success': True, 'notify_already': True, 'notify_end': True,
    'log_enabled': True, 'log_limit': 200, 'log_minutes': 1440,
    'lock_words': list(WORD_SEEDS['lock_words']), 'end_words': list(WORD_SEEDS['end_words']),
    'success_words': [], 'retry_words': [],
    'candidate_body_words': list(WORD_SEEDS['candidate_body_words']), 'candidate_button_words': list(WORD_SEEDS['candidate_button_words']),
    'button_exclude_words': list(WORD_SEEDS['button_exclude_words']),
    'button_negative_words': list(WORD_SEEDS['button_negative_words']), 'negative_words': list(WORD_SEEDS['negative_words']),
    'preparing_words': list(WORD_SEEDS['preparing_words']), 'rejected_words': list(WORD_SEEDS['rejected_words']),
    'failed_words': list(WORD_SEEDS['failed_words']),
}
ENUMS = {'mode': {'once', 'continuous'}, 'prespeak_timing': {'arrival', 'before_claim', 'required'},
         'prespeak_mode': {'random', 'sequential'}, 'retract_timing': {'delay', 'success'},
         'reply_mode': {'plain', 'reply'}, 'quiz_format': {'number', 'choice', 'short_text'}}
BOUNDS = {'retry_interval': (0, 3600), 'prespeak_delay': (0, 3600),
           'callback_poll_interval': (0.05, 2), 'callback_poll_attempts': (0, 20),
           'history_limit': (1, 100), 'history_minutes': (1, 1440), 'quiz_timeout': (5, 300),
           'quiz_limit': (1, 3), 'max_attempts': (0, 100000), 'max_seconds': (0, 86400),
           'log_limit': (20, 500), 'log_minutes': (1, 10080)}
NUMBER_LABELS = {'retry_interval': ('连续尝试间隔', '秒'), 'prespeak_delay': ('发言后等待', '秒'),
                 'callback_poll_interval': ('回调轮询间隔', '秒'), 'callback_poll_attempts': ('回调轮询次数', '次'),
                 'history_limit': ('补查消息数', '条'), 'history_minutes': ('补查时间范围', '分钟'),
                 'quiz_timeout': ('私聊题目/结果等待', '秒'), 'quiz_limit': ('每个红包最多处理题目数', '题'),
                 'max_attempts': ('最多尝试次数', '次'), 'max_seconds': ('最长尝试时间', '秒'),
                 'log_limit': ('最多展示记录条数', '条'), 'log_minutes': ('记录保留时间', '分钟')}


class WorkflowValidationError(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


def validate_workflow(value):
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError('领取流程包含无效配置项')
    result = copy.deepcopy(value)
    for name, item in result.items():
        default = DEFAULTS[name]
        if isinstance(default, bool):
            if not isinstance(item, bool):
                raise ValueError('流程选项必须为布尔值：' + name)
        elif name in ENUMS:
            if not isinstance(item, str) or item not in ENUMS[name]:
                raise ValueError('流程模式无效：' + name)
        elif name in BOUNDS:
            low, high = BOUNDS[name]
            label, unit = NUMBER_LABELS[name]
            if isinstance(item, bool) or not isinstance(item, (int, float)) or not low <= item <= high or not math.isfinite(item):
                raise WorkflowValidationError(name, f'{label}（{name}）须为 {low}–{high} {unit}，请检查对应输入框')
            if isinstance(default, int) and not isinstance(item, int):
                raise WorkflowValidationError(name, f'{label}（{name}）必须为整数')
        elif isinstance(default, list):
            if not isinstance(item, list) or len(item) > 40 or any(not isinstance(s, str) or not any(not c.isspace() and c not in '\u200b\u200c\u200d\u2060\ufeff\ufe0f' for c in s) or len(s) > 80 for s in item):
                raise ValueError('流程状态关键词无效：' + name)
        elif name == 'quiz_bot':
            if not isinstance(item, str) or len(item) > 200:
                raise ValueError('答题机器人配置无效')
            if item and not re.fullmatch(r'@?[A-Za-z][A-Za-z0-9_]{3,31}|\d{1,20}', item):
                raise ValueError('答题机器人只允许一个用户名或数字 ID')
    return result


def options(task):
    return {**copy.deepcopy(DEFAULTS), **validate_workflow(task.get('workflow', {}))}
