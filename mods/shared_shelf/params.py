"""``shared_shelf`` 的启动期参数（``modsdata/shared_shelf/params.yaml``）。

口径与本仓其它 mod 的 params 模块一致（模块级零文件 IO、缺失即写带注释模板、非法值回退默认、永不抛异常）：

- **模块级零文件 IO**：只有 ``load_params`` 会碰磁盘，且只应在启动期调用一次（不热重载）。
- **缺失即写模板**：文件不存在 → 用默认值原子写出一份带中文注释的模板（每键一行
  ``# 说明（默认 X）``），并使用默认值。
- **只接受已知键**：未知键 → 忽略 + 1 条 WARNING（**只记键名，不记值**）。
- **类型 / 范围不符** → 该键回退默认 + 1 条 WARNING；**拒绝 bool 冒充 int / float**。
- **文件损坏 / 顶层非映射** → 全部回退默认 + 1 条 WARNING，**绝不覆盖已损坏的原文件**。
- **任何情况都不抛异常**。

业务参数（书架条目上限、别名数量、规则词表规模、注入条数、追问顺延窗口、字段长度上限、
别名黑名单开关）一律放这里；**声明文件 ``config/mods/shared_shelf.yaml`` 只放 enabled 等宿主字段，
不得放业务参数**。

运行时路径由调用方传入（固定为 ``modsdata/shared_shelf/params.yaml``）；本模块不定位仓库根、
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

# 宿主 CC-11 规则总线对单组字面词表的硬上限（词数 / 合计码点），本 Mod 不得越界。
HOST_MAX_KEYWORDS = 256
HOST_MAX_KEYWORD_CHARS = 8192


@dataclass(frozen=True, slots=True)
class Params:
    """外置参数全集（书架规模 / 别名与词表上限 / 注入上限 / 字段长度 / 开关）。"""

    # —— 书架规模 ——
    max_entries: int = 120
    max_aliases: int = 4
    # —— 注册到宿主规则总线的词表规模（受宿主上限约束） ——
    max_keywords: int = 200
    keyword_char_budget: int = 8000
    # —— 白天命中后的注入上限 ——
    max_inject_entries: int = 2
    max_inventory_entries: int = 6
    carry_turns: int = 2
    # —— 字段长度 ——
    min_alias_length: int = 2
    max_title_length: int = 64
    max_note_length: int = 200
    # —— 开关 ——
    alias_blocklist_enabled: bool = True


DEFAULTS = Params()

_DESCRIPTIONS: dict[str, str] = {
    "max_entries": "书架条目总数上限，超出按确定性规则淘汰最旧条目（1–500）",
    "max_aliases": "单个作品可保留的常用别名个数上限（0–8）",
    "max_keywords": "注册到宿主规则总线的作品名 + 别名词表条数上限（1–256，宿主硬上限 256）",
    "keyword_char_budget": "注册词表合计码点预算（1–8192，宿主硬上限 8192）",
    "max_inject_entries": "精准命中时单轮注入的词条条数上限（1–8）",
    "max_inventory_entries": "类别盘点命中时单轮注入的清单条数上限（1–20）",
    "carry_turns": "命中后的追问短窗口顺延轮数（0–10）",
    "min_alias_length": "别名最短长度，短于此的别名不入表以防误触（1–16）",
    "max_title_length": "作品全称最大长度（1–200）",
    "max_note_length": "预制词条文本最大长度（1–1000）",
    "alias_blocklist_enabled": "是否启用高频日常通用词别名黑名单过滤（true / false）",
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
    "max_entries": _bounded_int(1, 500),
    "max_aliases": _bounded_int(0, 8),
    "max_keywords": _bounded_int(1, HOST_MAX_KEYWORDS),
    "keyword_char_budget": _bounded_int(1, HOST_MAX_KEYWORD_CHARS),
    "max_inject_entries": _bounded_int(1, 8),
    "max_inventory_entries": _bounded_int(1, 20),
    "carry_turns": _bounded_int(0, 10),
    "min_alias_length": _bounded_int(1, 16),
    "max_title_length": _bounded_int(1, 200),
    "max_note_length": _bounded_int(1, 1000),
    "alias_blocklist_enabled": _parse_bool,
}

_EXPECTED: dict[str, str] = {
    "max_entries": "int in [1, 500]",
    "max_aliases": "int in [0, 8]",
    "max_keywords": f"int in [1, {HOST_MAX_KEYWORDS}]",
    "keyword_char_budget": f"int in [1, {HOST_MAX_KEYWORD_CHARS}]",
    "max_inject_entries": "int in [1, 8]",
    "max_inventory_entries": "int in [1, 20]",
    "carry_turns": "int in [0, 10]",
    "min_alias_length": "int in [1, 16]",
    "max_title_length": "int in [1, 200]",
    "max_note_length": "int in [1, 1000]",
    "alias_blocklist_enabled": "bool",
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
    """原子写出模板：先写同目录临时文件，再 ``os.replace`` 覆盖目标。"""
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


def _safe_key_name(key: object) -> str:
    """日志只允许出现键名：非字符串键只记类型名，避免把值带进日志。"""
    return key if type(key) is str else f"<{type(key).__name__} key>"


def load_params(path: Path | str, defaults: Params = DEFAULTS) -> Params:
    """读取 ``params.yaml``；**永不抛异常、永不记录文件内容**。

    - 缺失 → 原子写出带中文注释的模板，返回 ``defaults``。
    - 未知键 → 忽略，每键 1 条 WARNING（只记键名）。
    - 类型 / 范围不符 → 该键回退默认，每键 1 条 WARNING（只记键名与期望范围）。
    - 不可读 / 损坏 / 顶层非映射 → 全部默认 + 1 条 WARNING，**不覆盖已损坏文件**。
    """
    try:
        path = Path(path)
    except Exception:
        logger.warning("shared_shelf: invalid params.yaml path; using defaults")
        return defaults

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        try:
            _write_template(path, asdict(defaults))
        except Exception:
            logger.warning("shared_shelf: could not write params.yaml template; using defaults")
        return defaults
    except Exception:
        # 绝不记录解析细节：YAML 报错可能夹带源文件正文；损坏文件一律不覆盖。
        logger.warning("shared_shelf: unreadable params.yaml; using defaults")
        return defaults

    if not isinstance(raw, dict):
        logger.warning("shared_shelf: invalid params.yaml (not a mapping); using defaults")
        return defaults

    overrides: dict[str, object] = {}
    for key in sorted(raw.keys(), key=repr):
        # 非字符串键一律按未知键处理，绝不让查询本身抛异常。
        if type(key) is not str or key not in _PARSERS:
            logger.warning("shared_shelf: ignoring unknown params.yaml key %s; not a recognized setting",
                           _safe_key_name(key))
            continue
        parsed = _PARSERS[key](raw[key])
        if parsed is None:
            logger.warning("shared_shelf: invalid params.yaml key %s; expected %s; using default",
                           _safe_key_name(key), _EXPECTED[key])
            continue
        overrides[key] = parsed

    try:
        return replace(defaults, **overrides)
    except Exception:
        logger.warning("shared_shelf: inconsistent params.yaml settings; using defaults")
        return defaults
