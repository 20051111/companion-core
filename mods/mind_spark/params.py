"""由 mind_spark 启用入口显式加载运行目录下的业务参数。"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Params:
    tick_seconds: int = 60
    online_start_hour: int = 8
    online_end_hour: int = 23
    conversation_cooldown_minutes: int = 12
    min_proactive_interval_minutes: int = 180
    unanswered_minutes: int = 120
    silence_hours: int = 12
    signal_cooldown_hours: int = 48
    loop_limit: int = 4
    loop_ttl_hours: int = 30
    note_ttl_hours: int = 12
    note_max_attempts: int = 3
    fact_scan_seconds: int = 300
    fact_window_hours: int = 24
    fact_followup_enabled: bool = False
    fact_followup_cooldown_hours: int = 24


DEFAULTS = Params()
_RULES = {
    'tick_seconds': (10, 600, '定时检查间隔（秒）'),
    'online_start_hour': (0, 23, '无作息状态时的在线开始整点（含）'),
    'online_end_hour': (1, 24, '在线结束整点（不含，须晚于开始）'),
    'conversation_cooldown_minutes': (1, 120, '双边对话冷却（分钟）'),
    'min_proactive_interval_minutes': (1, 1440, '两次主动开口的最短间隔（分钟）'),
    'unanswered_minutes': (1, 1440, '未回复结果判定等待时间（分钟，到时不解除熔断）'),
    'silence_hours': (1, 168, '长静默发酵的最短间隔（小时）'),
    'signal_cooldown_hours': (1, 168, '同类引信冷却（小时）'),
    'loop_limit': (1, 5, '活跃短期挂念上限（条）'),
    'loop_ttl_hours': (24, 36, '短期挂念有效期（小时）'),
    'note_ttl_hours': (1, 24, '滚动笔记有效期（小时）'),
    'note_max_attempts': (1, 3, '同一念头最多酝酿次数'),
    'fact_scan_seconds': (300, 3600, '近期事实扫描间隔（秒）'),
    'fact_window_hours': (1, 48, '事前提醒窗口（未来小时数）'),
    'fact_followup_cooldown_hours': (1, 168, '事后跟进独立冷却（小时）'),
}
_BOOL_RULES = {
    'fact_followup_enabled': '是否启用事后跟进',
}


def load_params(data_dir: Path) -> Params:
    path = Path(data_dir) / 'params.yaml'
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open('x', encoding='utf-8') as stream:
                for key, (low, high, description) in _RULES.items():
                    stream.write(f'# {description}，范围 {low}–{high}\n{key}: {getattr(DEFAULTS, key)}\n')
                for key, description in _BOOL_RULES.items():
                    default = str(getattr(DEFAULTS, key)).lower()
                    stream.write(f'# {description}（true/false）\n{key}: {default}\n')
            return DEFAULTS
        except FileExistsError:
            raw = yaml.safe_load(path.read_text(encoding='utf-8'))
        if not isinstance(raw, dict):
            raise ValueError('expected a mapping')
    except (OSError, ValueError, yaml.YAMLError):
        logger.warning('mind_spark: params.yaml 不可用，使用默认参数')
        return DEFAULTS

    values = {}
    for key, value in raw.items():
        if key in _BOOL_RULES:
            valid = type(value) is bool
        elif key in _RULES:
            low, high, _ = _RULES[key]
            valid = type(value) is int and low <= value <= high
        else:
            logger.warning('mind_spark: 忽略未知参数 %s', key)
            continue
        if valid:
            values[key] = value
        else:
            logger.warning('mind_spark: 参数 %s 无效，使用默认值', key)
    if values.get('online_start_hour', DEFAULTS.online_start_hour) >= values.get(
        'online_end_hour', DEFAULTS.online_end_hour
    ):
        logger.warning('mind_spark: 在线窗口无效，使用默认窗口')
        values.pop('online_start_hour', None)
        values.pop('online_end_hour', None)
    return Params(**values)
