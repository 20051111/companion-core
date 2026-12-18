"""``sleep_rhythm`` 的启动期参数（``modsdata/sleep_rhythm/params.yaml``）。

口径与本仓其它 mod 的 params 模块一致：

- **模块级零文件 IO**：只有 :func:`load_params` 会碰磁盘，且只应在启动期调用一次（不热重载）。
- **缺失即写模板**：文件不存在 → 用默认值原子写出一份带中文注释的模板（每键上方一行
  ``# 说明（默认 X）``），并使用默认值。
- **只接受已知键**：未知键 → 忽略 + 1 条 WARNING（**只记键名，不记值**）。
- **类型 / 范围不符** → 该键回退默认 + 1 条 WARNING；**拒绝 bool 冒充 int / float**。
- **文件损坏 / 顶层非映射** → 全部回退默认 + 1 条 WARNING，**绝不覆盖已损坏的原文件**。
- **任何情况都不抛异常**。

业务参数（工作日 / 周末双基准、抖动幅度、硬上限与预告提前量、睡前冷却、道别软加速缓冲、
熬夜补偿比例与上限、积压条数安全上限、补课开关）一律放这里；**声明文件
``config/mods/sleep_rhythm.yaml`` 只放 enabled 等宿主字段，不得放业务参数**。

本模块不 import ``app`` 或其它 mod，不起任何后台执行体，不发起任何网络或模型调用。
"""
from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import asdict, dataclass, replace
from math import isfinite
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

PARAMS_FILE_NAME = "params.yaml"


@dataclass(frozen=True, slots=True)
class Params:
    """外置参数全集（作息基准 / 抖动 / 窗口与硬上限 / 冷却 / 熬夜补偿 / 积压与补课）。"""

    # —— 工作日 / 周末双基准（``HH:MM``；入睡时间若早于 12:00 视为次日凌晨）——
    workday_bedtime: str = "23:30"
    workday_wake_time: str = "07:00"
    weekend_bedtime: str = "00:30"
    weekend_wake_time: str = "09:00"
    # —— 每周期动态抖动幅度（± 分钟）——
    bedtime_jitter_minutes: int = 25
    wake_jitter_minutes: int = 20
    # —— 睡前窗口 / 冷却 / 道别软加速 ——
    wind_down_lead_minutes: int = 45
    cooldown_minutes: int = 20
    farewell_buffer_minutes: int = 3
    # —— 两段式最晚硬上限 ——
    hard_limit_grace_minutes: int = 60
    hard_limit_warning_minutes: int = 12
    # —— 熬夜单次补偿（只按昨晚单次偏差，不跨天滚雪球）——
    late_compensation_ratio: float = 0.5
    late_compensation_cap_minutes: int = 60
    # —— 积压安全上限与补课开关 ——
    max_pending_messages: int = 50
    enable_catchup: bool = True
    manual_wake_grace_minutes: int = 30


DEFAULTS = Params()

_DESCRIPTIONS: dict[str, str] = {
    "workday_bedtime": "工作日基准入睡时间（HH:MM，建议加引号；早于 12:00 视为次日凌晨）",
    "workday_wake_time": "工作日基准起床时间（HH:MM）",
    "weekend_bedtime": "周末 / 法定节假日基准入睡时间（HH:MM，早于 12:00 视为次日凌晨）",
    "weekend_wake_time": "周末 / 法定节假日基准起床时间（HH:MM）",
    "bedtime_jitter_minutes": "每周期入睡时间随机抖动幅度（± 分钟，0 表示不抖）",
    "wake_jitter_minutes": "每周期起床时间随机抖动幅度（± 分钟，0 表示不抖）",
    "wind_down_lead_minutes": "睡前过渡窗口提前量：距计划入睡多少分钟进入 WINDING_DOWN",
    "cooldown_minutes": "热聊粘滞冷却：对话停顿超过该分钟数才允许离线",
    "farewell_buffer_minutes": "显式道别后的软加速缓冲（分钟，缓冲一过即顺滑下线）",
    "hard_limit_grace_minutes": "最晚离线硬上限：计划入睡时间之后最多再顺延多少分钟",
    "hard_limit_warning_minutes": "硬上限临近预告提前量（分钟，到点前给主模型明确收尾信号）",
    "late_compensation_ratio": "熬夜单次补偿比例：昨晚晚睡偏移的百分之多少顺延到次日起床（0–1）",
    "late_compensation_cap_minutes": "熬夜单次补偿上限（分钟，防止滚雪球成阴间作息）",
    "max_pending_messages": "离线积压留言条数安全上限（超出的按时间顺序截断，避免溢出）",
    "enable_catchup": "是否启用醒来到点通读补课（true / false）",
    "manual_wake_grace_minutes": "手动唤醒（/sleep wake 或 /sleep wake_catchup）后保持清醒的宽限时间（1–180 分钟）",
}


def _is_int(value: object) -> bool:
    """严格 ``int``；``bool`` 是 ``int`` 子类，必须显式排除。"""
    return type(value) is int


def _is_number(value: object) -> bool:
    """有限数值；``bool`` 必须显式排除。"""
    return type(value) in (int, float) and isfinite(value)


def parse_clock(value: object) -> tuple[int, int] | None:
    """``"HH:MM"`` / ``"H:MM"`` → ``(时, 分)``；非法返回 ``None``（不做任何宽容猜测）。"""
    if type(value) is not str:
        return None
    text = value.strip()
    if not text or len(text) > 5 or text.count(":") != 1:
        return None
    hour_text, _, minute_text = text.partition(":")
    if not (hour_text.isdigit() and minute_text.isdigit()):
        return None
    if len(hour_text) > 2 or len(minute_text) != 2:
        return None
    hour, minute = int(hour_text), int(minute_text)
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def _parse_clock_text(value: object) -> str | None:
    parsed = parse_clock(value)
    if parsed is None:
        return None
    return f"{parsed[0]:02d}:{parsed[1]:02d}"


def clock_minutes(value: object, default: str) -> int:
    """把 ``HH:MM`` 换成当日分钟数；非法时回退 ``default``（供 ``schedule`` 使用）。"""
    parsed = parse_clock(value) or parse_clock(default)
    if parsed is None:  # pragma: no cover - 默认值恒合法
        return 0
    return parsed[0] * 60 + parsed[1]


def _bounded_int(low: int, high: int):
    def parse(value: object) -> int | None:
        return value if _is_int(value) and low <= value <= high else None

    return parse


def _parse_bool(value: object) -> bool | None:
    """只接受真正的 ``bool``（YAML 的 ``yes/no`` 会被解析成 bool，属于合法写法）。"""
    return value if type(value) is bool else None


_PARSERS = {
    "workday_bedtime": _parse_clock_text,
    "workday_wake_time": _parse_clock_text,
    "weekend_bedtime": _parse_clock_text,
    "weekend_wake_time": _parse_clock_text,
    "bedtime_jitter_minutes": _bounded_int(0, 240),
    "wake_jitter_minutes": _bounded_int(0, 240),
    "wind_down_lead_minutes": _bounded_int(0, 360),
    "cooldown_minutes": _bounded_int(0, 360),
    "farewell_buffer_minutes": _bounded_int(0, 60),
    "hard_limit_grace_minutes": _bounded_int(0, 360),
    "hard_limit_warning_minutes": _bounded_int(0, 120),
    "late_compensation_cap_minutes": _bounded_int(0, 360),
    "max_pending_messages": _bounded_int(1, 1000),
    "enable_catchup": _parse_bool,
    "manual_wake_grace_minutes": _bounded_int(1, 180),
}


def _parse_ratio(value: object) -> float | None:
    if not _is_number(value) or not (0 <= value <= 1):
        return None
    return float(value)


_PARSERS["late_compensation_ratio"] = _parse_ratio

_EXPECTED: dict[str, str] = {
    "workday_bedtime": "quoted 'HH:MM' string in [00:00, 23:59]",
    "workday_wake_time": "quoted 'HH:MM' string in [00:00, 23:59]",
    "weekend_bedtime": "quoted 'HH:MM' string in [00:00, 23:59]",
    "weekend_wake_time": "quoted 'HH:MM' string in [00:00, 23:59]",
    "bedtime_jitter_minutes": "int in [0, 240]",
    "wake_jitter_minutes": "int in [0, 240]",
    "wind_down_lead_minutes": "int in [0, 360]",
    "cooldown_minutes": "int in [0, 360]",
    "farewell_buffer_minutes": "int in [0, 60]",
    "hard_limit_grace_minutes": "int in [0, 360]",
    "hard_limit_warning_minutes": "int in [0, 120]",
    "late_compensation_ratio": "finite number in [0, 1]",
    "late_compensation_cap_minutes": "int in [0, 360]",
    "max_pending_messages": "int in [1, 1000]",
    "enable_catchup": "bool",
    "manual_wake_grace_minutes": "int in [1, 180]",
}


def _render_template(values: dict[str, object]) -> str:
    """每键一行 ``# 说明（默认 X）`` 注释，紧跟该键的设置行。"""
    blocks: list[str] = []
    for key, value in values.items():
        body = yaml.safe_dump({key: value}, sort_keys=False, allow_unicode=True,
                              default_flow_style=False)
        blocks.append(f"# {_DESCRIPTIONS[key]}（默认 {value}）\n{body}")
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


def _safe_key_name(key: object) -> str:
    """日志只允许出现键名：非字符串键只记类型名，避免把值带进日志。"""
    return key if type(key) is str else f"<{type(key).__name__} key>"


def load_params(path: Path | str, defaults: Params = DEFAULTS) -> Params:
    """读取 ``params.yaml``；**永不抛异常、永不记录文件内容**。

    - 缺失 → 原子写出带中文注释的模板，返回 ``defaults``。
    - 未知键 → 忽略，每键 1 条 WARNING（只记键名）。
    - 类型 / 范围不符 → 该键回退默认，每键 1 条 WARNING。
    - 不可读 / 损坏 / 顶层非映射 → 全部默认 + 1 条 WARNING，**不覆盖已损坏文件**。
    """
    try:
        path = Path(path)
    except Exception:
        logger.warning("sleep_rhythm: invalid params.yaml path; using defaults")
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
            logger.warning("sleep_rhythm: could not write params.yaml template; using defaults")
        return defaults
    except Exception:
        # 绝不记录解析细节：YAML 报错可能夹带源文件正文。
        raw = None

    if not isinstance(raw, dict):
        logger.warning("sleep_rhythm: unreadable or invalid params.yaml; using defaults")
        return defaults

    overrides: dict[str, object] = {}
    for key in sorted(raw.keys(), key=repr):
        # 非字符串键一律按未知键处理，绝不让查询本身抛异常。
        if type(key) is not str or key not in _PARSERS:
            logger.warning("sleep_rhythm: ignoring unknown params.yaml key %s; not a recognized setting",
                           _safe_key_name(key))
            continue
        parsed = _PARSERS[key](raw[key])
        if parsed is None:
            logger.warning("sleep_rhythm: invalid params.yaml key %s; expected %s; using default",
                           _safe_key_name(key), _EXPECTED[key])
            continue
        overrides[key] = parsed

    try:
        return replace(defaults, **overrides)
    except Exception:
        logger.warning("sleep_rhythm: inconsistent params.yaml settings; using defaults")
        return defaults
