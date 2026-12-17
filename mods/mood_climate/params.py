"""``mood_climate`` 的启动期参数（``modsdata/mood_climate/params.yaml``）。

口径与 ``mods/emoji_tone/params.py`` 一致：

- **模块级零文件 IO**：只有 ``load_params`` 会碰磁盘，且只应在 ``on_process_start`` 调用（不热重载）。
- **缺失即写模板**：文件不存在 → 用默认值原子写出一份带中文注释的模板（每键上方一行
  ``# 说明（默认 X）``），并使用默认值。
- **只接受已知键**：未知键 → 忽略 + 1 条 WARNING（**只记键名，不记值**）。
- **类型 / 范围不符** → 该键回退默认 + 1 条 WARNING；**拒绝 bool 冒充 int / float**。
- **文件损坏 / 顶层非映射** → 全部回退默认 + 1 条 WARNING，**绝不覆盖已损坏的原文件**。
- **任何情况都不抛异常**。

键集 = ``ClimateParams`` 全部字段（演化物理）+ 评估节流键（``window.select_batch`` 与调度用）。
跨字段约束（如「负向落差须快于正向回暖」）无法按单键判定：一旦组合非法，整组气候规则回退默认
并记 1 条 WARNING，节流键的合法覆盖仍然保留。

本模块不 import ``app`` 或其它 mod，不起线程 / 调度器。
"""
from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import asdict, dataclass, replace
from math import isfinite
from pathlib import Path

import yaml

from .climate import ClimateParams

logger = logging.getLogger(__name__)

PARAMS_FILE_NAME = "params.yaml"

#: 气候规则键（与 ``ClimateParams`` 字段一一对应）。
CLIMATE_KEYS: tuple[str, ...] = (
    "valence_base",
    "clinginess_base",
    "neutral_band",
    "half_life_seconds",
    "positive_step",
    "negative_step",
    "max_delta",
    "overnight_retention",
)
#: 评估节流 / 调度键。
THROTTLE_KEYS: tuple[str, ...] = (
    "cooldown_seconds",
    "long_chat_seconds",
    "min_turns",
    "tick_seconds",
    "overnight_hour",
)


@dataclass(frozen=True, slots=True)
class Params:
    """外置参数全集；``climate_params()`` 把它还原成 ``ClimateParams``。"""

    # —— 演化物理（ClimateParams）——
    valence_base: float = 50
    clinginess_base: float = 50
    neutral_band: float = 5
    half_life_seconds: float = 86400
    positive_step: float = 4
    negative_step: float = 7
    max_delta: float = 12
    overnight_retention: float = 0.3
    # —— 评估节流 / 调度 ——
    cooldown_seconds: int = 900
    long_chat_seconds: int = 3600
    min_turns: int = 8
    tick_seconds: int = 60
    overnight_hour: int = 4

    def climate_params(self) -> ClimateParams:
        """构造 ``ClimateParams``；本模块保证 ``load_params`` 返回的实例恒合法。"""
        return ClimateParams(**{key: getattr(self, key) for key in CLIMATE_KEYS})


DEFAULTS = Params()

_DESCRIPTIONS: dict[str, str] = {
    "valence_base": "心情基线（0–100，状态随时间向它回落）",
    "clinginess_base": "粘人度基线（0–100，状态随时间向它回落）",
    "neutral_band": "中心平稳带半宽（0–100；偏离不超过它即视为平稳、零注入）",
    "half_life_seconds": "自然衰减半衰期（秒，必须 > 0）",
    "positive_step": "单次正向变化步长（必须 > 0 且小于 negative_step）",
    "negative_step": "单次负向变化步长（必须 > positive_step，掉得快回暖慢）",
    "max_delta": "单次变化限幅（必须 > 2×positive_step 且 ≤ 100）",
    "overnight_retention": "隔夜沉淀后较深偏移的保留比例（0–1 之间，不含端点）",
    "cooldown_seconds": "回合冷却：对话安静超过该秒数才触发一次评估",
    "long_chat_seconds": "长聊兜底：距上次评估至少间隔该秒数才允许中途同步",
    "min_turns": "长聊兜底：新增双边片段至少要有这么多个完整轮次",
    "tick_seconds": "调度轻量检查间隔（秒，不做模型调用）",
    "overnight_hour": "本地固定隔夜沉淀时刻（0–23 的整点小时）",
}


def _is_number(value: object) -> bool:
    """有限数值；``bool`` 是 ``int`` 子类，必须显式排除。"""
    return type(value) in (int, float) and isfinite(value)


def _is_int(value: object) -> bool:
    return type(value) is int


def _bounded_number(low: float, high: float, *, low_open: bool = False, high_open: bool = False):
    def parse(value: object) -> float | int | None:
        if not _is_number(value):
            return None
        if (value <= low) if low_open else (value < low):
            return None
        if (value >= high) if high_open else (value > high):
            return None
        return value

    return parse


def _bounded_int(low: int, high: int):
    def parse(value: object) -> int | None:
        return value if _is_int(value) and low <= value <= high else None

    return parse


_PARSERS = {
    "valence_base": _bounded_number(0, 100),
    "clinginess_base": _bounded_number(0, 100),
    "neutral_band": _bounded_number(0, 100),
    "half_life_seconds": _bounded_number(0, float("inf"), low_open=True),
    "positive_step": _bounded_number(0, float("inf"), low_open=True),
    "negative_step": _bounded_number(0, float("inf"), low_open=True),
    "max_delta": _bounded_number(0, 100, low_open=True),
    "overnight_retention": _bounded_number(0, 1, low_open=True, high_open=True),
    "cooldown_seconds": _bounded_int(0, 86400),
    "long_chat_seconds": _bounded_int(0, 604800),
    "min_turns": _bounded_int(1, 1000),
    "tick_seconds": _bounded_int(1, 86400),
    "overnight_hour": _bounded_int(0, 23),
}

_EXPECTED: dict[str, str] = {
    "valence_base": "finite number in [0, 100]",
    "clinginess_base": "finite number in [0, 100]",
    "neutral_band": "finite number in [0, 100]",
    "half_life_seconds": "finite number > 0",
    "positive_step": "finite number > 0",
    "negative_step": "finite number > 0",
    "max_delta": "finite number in (0, 100]",
    "overnight_retention": "finite number strictly between 0 and 1",
    "cooldown_seconds": "int in [0, 86400]",
    "long_chat_seconds": "int in [0, 604800]",
    "min_turns": "int in [1, 1000]",
    "tick_seconds": "int in [1, 86400]",
    "overnight_hour": "int in [0, 23]",
}


def _describe_default(value: object) -> str:
    return str(value)


def _render_template(values: dict[str, object]) -> str:
    """每键一行 ``# 说明（默认 X）`` 注释，紧跟该键的设置行。"""
    blocks: list[str] = []
    for key, value in values.items():
        body = yaml.safe_dump({key: value}, sort_keys=False, allow_unicode=True,
                              default_flow_style=False)
        blocks.append(f"# {_DESCRIPTIONS[key]}（默认 {_describe_default(value)}）\n{body}")
    return "\n".join(blocks)


def _write_template(path: Path, values: dict[str, object]) -> None:
    body = _render_template(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".params-", suffix=".yaml",
                                         encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(body)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _is_linked(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def load_params(path: Path | str, defaults: Params = DEFAULTS) -> Params:
    """读取 ``params.yaml``；**永不抛异常、永不记录文件内容**。

    - 缺失 → 原子写出带中文注释的模板，返回 ``defaults``。
    - 未知键 → 忽略，每键 1 条 WARNING（只记键名）。
    - 类型 / 范围不符 → 该键回退默认，每键 1 条 WARNING。
    - 气候规则跨字段组合非法 → 整组气候规则回退默认，1 条 WARNING。
    - 不可读 / 损坏 / 顶层非映射 → 全部默认 + 1 条 WARNING，**不覆盖已损坏文件**。
    """
    try:
        path = Path(path)
    except Exception:
        logger.warning("mood_climate: invalid params.yaml path; using defaults")
        return defaults

    try:
        for entry in (path, path.parent, path.parent.parent):
            if _is_linked(entry):
                raise OSError("linked params path")
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        try:
            _write_template(path, asdict(defaults))
        except Exception:
            logger.warning("mood_climate: could not write params.yaml template; using defaults")
        return defaults
    except Exception:
        # 绝不记录解析细节：YAML 报错可能夹带源文件正文。
        raw = None

    if not isinstance(raw, dict):
        logger.warning("mood_climate: unreadable or invalid params.yaml; using defaults")
        return defaults

    overrides: dict[str, object] = {}
    for key in sorted(raw.keys(), key=repr):
        if key not in _PARSERS:
            logger.warning("mood_climate: ignoring unknown params.yaml key %r; not a recognized setting",
                           key)
            continue
        parsed = _PARSERS[key](raw[key])
        if parsed is None:
            logger.warning("mood_climate: invalid params.yaml key %s; expected %s; using default",
                           key, _EXPECTED[key])
            continue
        overrides[key] = parsed

    candidate = replace(defaults, **overrides)
    try:
        candidate.climate_params()
    except Exception:
        logger.warning("mood_climate: inconsistent params.yaml climate rules; using default rules")
        candidate = replace(candidate, **{key: getattr(defaults, key) for key in CLIMATE_KEYS})
        try:
            candidate.climate_params()
        except Exception:
            return defaults
    return candidate
