"""``link_reader`` 的启动期参数（``modsdata/link_reader/params.yaml``）。

口径与 ``mods/weather_sense/params.py`` 等既有 Mod 一致：

- **模块级零文件 IO / 零日志输出**：只有 ``load_params`` 会碰磁盘，且只应在 ``on_process_start`` 调用（不热重载）。
- **缺失即写模板**：文件不存在 → 用默认值原子写出一份带中文注释的模板（每键上方一行 ``# 说明（默认 X）``），并使用默认值。
- **只接受已知键**：未知键 → 忽略 + 1 条 WARNING（**只记键名，不记值**）。
- **类型 / 范围不符** → 该键回退默认 + 1 条 WARNING；**拒绝 bool 冒充 int / float**。
- **文件损坏 / 顶层非映射 / 不可读** → 全部回退默认 + 1 条 WARNING，**绝不覆盖已损坏的原文件**。
- **任何情况都不抛异常**。

业务参数（追问窗口、探索条数、缓存与注入上限）一律放这里，
**声明文件 ``config/mods/link_reader.yaml`` 只放 enabled / network 等宿主字段，不得放业务参数**。

本模块不 import ``app`` 或其它 mod，不起任何后台执行体。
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
    """外置参数全集（追问窗口 / 取回上限 / 缓存与注入体积）。"""

    #: 命中规则后顺延保留摘要的追问轮数（0 表示只在当轮有效）。
    carry_turns: int = 2
    #: 每次探索最多采纳的结果条数（宿主硬上限 5）。
    max_results: int = 1
    #: 单次探索的等待超时（秒）。
    timeout_seconds: float = 45.0
    #: 取回结果在本地缓存中的有效期（秒）。
    result_ttl_seconds: int = 1800
    #: 注入动态区的纯文本块字符上限。
    max_block_chars: int = 1200
    #: 一轮内最多标注多少条「未读」的其余链接。
    max_unread_notes: int = 3
    #: 本地缓存最多保留多少条记录。
    cache_max_entries: int = 20


DEFAULTS = Params()

_DESCRIPTIONS: dict[str, str] = {
    "carry_turns": "命中链接规则后顺延保留摘要的追问轮数（0–10）",
    "max_results": "每次探索最多采纳的结果条数（1–5）",
    "timeout_seconds": "单次探索的等待超时（秒，必须 > 0 且 ≤ 60）",
    "result_ttl_seconds": "取回结果在本地缓存中的有效期（秒，至少 60）",
    "max_block_chars": "注入动态区的纯文本块字符上限（200–2000）",
    "max_unread_notes": "一轮内最多标注多少条未读的其余链接（0–8）",
    "cache_max_entries": "本地缓存最多保留多少条记录（1–100）",
}


def _is_number(value: object) -> bool:
    """有限数值；``bool`` 是 ``int`` 子类，必须显式排除。"""
    return type(value) in (int, float) and isfinite(value)


def _is_int(value: object) -> bool:
    return type(value) is int


def _bounded_number(low: float, high: float, *, low_open: bool = False):
    def parse(value: object) -> float | int | None:
        if not _is_number(value):
            return None
        if (value <= low) if low_open else (value < low):
            return None
        if value > high:
            return None
        return value

    return parse


def _bounded_int(low: int, high: int):
    def parse(value: object) -> int | None:
        return value if _is_int(value) and low <= value <= high else None

    return parse


_PARSERS = {
    "carry_turns": _bounded_int(0, 10),
    "max_results": _bounded_int(1, 5),
    "timeout_seconds": _bounded_number(0, 60, low_open=True),
    "result_ttl_seconds": _bounded_int(60, 604800),
    "max_block_chars": _bounded_int(200, 2000),
    "max_unread_notes": _bounded_int(0, 8),
    "cache_max_entries": _bounded_int(1, 100),
}

_EXPECTED: dict[str, str] = {
    "carry_turns": "int in [0, 10]",
    "max_results": "int in [1, 5]",
    "timeout_seconds": "finite number in (0, 60]",
    "result_ttl_seconds": "int in [60, 604800]",
    "max_block_chars": "int in [200, 2000]",
    "max_unread_notes": "int in [0, 8]",
    "cache_max_entries": "int in [1, 100]",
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
        logger.warning("link_reader: invalid params.yaml path; using defaults")
        return defaults

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        try:
            _write_template(path, asdict(defaults))
        except Exception:
            logger.warning("link_reader: could not write params.yaml template; using defaults")
        return defaults
    except Exception:
        # 绝不记录解析细节：YAML 报错可能夹带源文件正文。
        raw = None

    if not isinstance(raw, dict):
        logger.warning("link_reader: unreadable or invalid params.yaml; using defaults")
        return defaults

    overrides: dict[str, object] = {}
    for key in sorted(raw.keys(), key=repr):
        if not isinstance(key, str):
            # 非字符串键只记类型，绝不把它的内容打进日志。
            logger.warning("link_reader: ignoring unknown params.yaml key of type %s",
                           type(key).__name__)
            continue
        if key not in _PARSERS:
            logger.warning("link_reader: ignoring unknown params.yaml key %r; not a recognized setting",
                           key)
            continue
        parsed = _PARSERS[key](raw[key])
        if parsed is None:
            logger.warning("link_reader: invalid params.yaml key %s; expected %s; using default",
                           key, _EXPECTED[key])
            continue
        overrides[key] = parsed

    try:
        return replace(defaults, **overrides)
    except Exception:
        logger.warning("link_reader: inconsistent params.yaml settings; using defaults")
        return defaults
