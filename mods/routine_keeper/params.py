"""仅在显式加载时读写传入的 routine_keeper 数据目录。"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Params:
    tick_seconds: int = 10
    ignore_threshold: int = 3
    clarification_minutes: int = 15


DEFAULTS = Params()
_RULES = {
    'tick_seconds': (1, 60, '到点检查间隔（秒）'),
    'ignore_threshold': (1, 30, '连续无回应多少次后询问是否暂停习惯'),
    'clarification_minutes': (1, 1440, '等待补充托付信息的有效期（分钟）'),
}


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf-8',
                                delete=False, suffix='.yaml')
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(text)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def load_params(data_dir: Path) -> Params:
    path = Path(data_dir) / 'params.yaml'
    try:
        if not path.exists():
            template = ''.join(
                f'# {description}，范围 {low}–{high}\n{name}: {getattr(DEFAULTS, name)}\n'
                for name, (low, high, description) in _RULES.items()
            )
            atomic_write(path, template)
            return DEFAULTS
        raw = yaml.safe_load(path.read_text(encoding='utf-8'))
        if not isinstance(raw, dict):
            raise ValueError('expected a mapping')
    except (OSError, ValueError, yaml.YAMLError):
        logger.warning('routine_keeper: params.yaml 不可用，使用默认参数')
        return DEFAULTS

    values = {}
    for key, value in raw.items():
        if key not in _RULES:
            logger.warning('routine_keeper: 忽略未知参数 %s', key)
            continue
        low, high, _ = _RULES[key]
        if type(value) is int and low <= value <= high:
            values[key] = value
        else:
            logger.warning('routine_keeper: 参数 %s 无效，使用默认值', key)
    return Params(**values)
