"""``life_calendar`` 的启动期参数（``modsdata/life_calendar/params.yaml``）。

口径与本仓其它 mod 的 params 模块一致（模块级零文件 IO、缺失即写带注释模板、非法值回退默认、永不抛异常）：

- **模块级零文件 IO**：只有 ``load_params`` 会碰磁盘，且只应在启动期调用一次（不热重载）。
- **缺失即写模板**：文件不存在 → 用默认值原子写出一份带中文注释的模板（每键上方一行
  ``# 说明（默认 X）``），并使用默认值。
- **只接受已知键**：未知键 → 忽略 + 1 条 WARNING（**只记键名，不记值**）。
- **类型 / 范围不符** → 该键回退默认 + 1 条 WARNING；**拒绝 bool 冒充 int / float**。
- **文件损坏 / 顶层非映射** → 全部回退默认 + 1 条 WARNING，**绝不覆盖已损坏的原文件**。
- **任何情况都不抛异常**。

业务参数（临近预热天数、注入条数上限、规则顺延窗口、spark_signal 长冷却、防复读窗口、
农历 / 节假日判定开关）一律放这里；**声明文件 ``config/mods/life_calendar.yaml`` 只放
enabled 等宿主字段，不得放业务参数**。

运行时路径由调用方传入（固定为 ``modsdata/life_calendar/params.yaml``）；本模块不定位仓库根、
不写仓库内文件、不 import ``app`` 或其它 mod、不起任何后台执行体。
"""
from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

PARAMS_FILE_NAME = "params.yaml"


@dataclass(frozen=True, slots=True)
class Params:
    """外置参数全集（预热天数 / 注入上限 / 冷却与防复读 / 判定开关）。"""

    # —— 临近节点预热 ——
    event_lead_days: int = 2
    holiday_lead_days: int = 1
    # —— 按需匹配与注入上限 ——
    near_term_horizon_days: int = 14
    max_upcoming_events: int = 3
    carry_turns: int = 2
    # —— 冷却与防复读 ——
    spark_cooldown_seconds: int = 86400
    daily_mention_lock_seconds: int = 86400
    # —— 判定开关 ——
    enable_lunar: bool = True
    enable_holidays: bool = True


DEFAULTS = Params()

_DESCRIPTIONS: dict[str, str] = {
    "event_lead_days": "个人重大事件 / 纪念日提前预热天数（0–30；0 表示只在当天提示）",
    "holiday_lead_days": "大节与假期节点提前预热天数（0–30，含放假前夕 / 收假日）",
    "near_term_horizon_days": "被问到“近期安排”时向前扫描的天数（1–366）",
    "max_upcoming_events": "单轮注入的个人重大事件条数上限（1–20）",
    "carry_turns": "按需匹配命中后的追问短窗口顺延轮数（0–10）",
    "spark_cooldown_seconds": "重大日 spark_signal 的同类长冷却（秒，0 表示不冷却）",
    "daily_mention_lock_seconds": "当日提及防复读窗口（秒，窗口内不再重复注入同一节点）",
    "enable_lunar": "是否启用农历日期与传统节日判定（true / false）",
    "enable_holidays": "是否启用法定节假日与调休补班判定（true / false）",
}


def _is_int(value: object) -> bool:
    """严格 ``int``；``bool`` 是 ``int`` 子类，必须显式排除（拒绝 bool 冒充 int）。"""
    return type(value) is int


def _bounded_int(low: int, high: int):
    def parse(value: object) -> int | None:
        return value if _is_int(value) and low <= value <= high else None

    return parse


def _parse_bool(value: object) -> bool | None:
    """只接受真正的 ``bool``（YAML 的 ``yes/no`` 会被解析成 bool，属于合法写法）。"""
    return value if type(value) is bool else None


_PARSERS = {
    "event_lead_days": _bounded_int(0, 30),
    "holiday_lead_days": _bounded_int(0, 30),
    "near_term_horizon_days": _bounded_int(1, 366),
    "max_upcoming_events": _bounded_int(1, 20),
    "carry_turns": _bounded_int(0, 10),
    "spark_cooldown_seconds": _bounded_int(0, 2592000),
    "daily_mention_lock_seconds": _bounded_int(0, 2592000),
    "enable_lunar": _parse_bool,
    "enable_holidays": _parse_bool,
}

_EXPECTED: dict[str, str] = {
    "event_lead_days": "int in [0, 30]",
    "holiday_lead_days": "int in [0, 30]",
    "near_term_horizon_days": "int in [1, 366]",
    "max_upcoming_events": "int in [1, 20]",
    "carry_turns": "int in [0, 10]",
    "spark_cooldown_seconds": "int in [0, 2592000]",
    "daily_mention_lock_seconds": "int in [0, 2592000]",
    "enable_lunar": "bool",
    "enable_holidays": "bool",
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
        logger.warning("life_calendar: invalid params.yaml path; using defaults")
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
            logger.warning("life_calendar: could not write params.yaml template; using defaults")
        return defaults
    except Exception:
        # 绝不记录解析细节：YAML 报错可能夹带源文件正文。
        raw = None

    if not isinstance(raw, dict):
        logger.warning("life_calendar: unreadable or invalid params.yaml; using defaults")
        return defaults

    overrides: dict[str, object] = {}
    for key in sorted(raw.keys(), key=repr):
        # 非字符串键（含 YAML 复杂键这类不可哈希键）一律按未知键处理，绝不让查询本身抛异常。
        if type(key) is not str or key not in _PARSERS:
            logger.warning("life_calendar: ignoring unknown params.yaml key %s; not a recognized setting",
                           _safe_key_name(key))
            continue
        parsed = _PARSERS[key](raw[key])
        if parsed is None:
            logger.warning("life_calendar: invalid params.yaml key %s; expected %s; using default",
                           _safe_key_name(key), _EXPECTED[key])
            continue
        overrides[key] = parsed

    try:
        return replace(defaults, **overrides)
    except Exception:
        logger.warning("life_calendar: inconsistent params.yaml settings; using defaults")
        return defaults
