"""fast_worker / agy 通道的共享 JSON Schema 子集校验（CC-06）。

本模块只做**离线、纯内存**的合法性校验，不联网、不引入任何第三方依赖：

* ``validate_agy_schema(schema)`` 校验调用方传入的动态任务卡 Schema，非法输入一律抛
  :class:`app.config.ConfigError`，并返回一份**稳定的深拷贝快照**——调用方事后修改原对象
  无法绕过校验（客户端在每次调用时重新校验并使用快照）；
* ``schema_allows_object_slot(schema, key)`` 判断某个返回槽位是否被 Schema **显式**声明为
  ``object``，供 ``AgyCliClient`` 决定是否接受 JSON 对象型结果。

支持的子集（其余关键字、``$ref`` / ``$defs`` 等外部引用、布尔 Schema 一律拒绝）：

``type`` / ``properties`` / ``required`` / ``additionalProperties`` / ``items`` / ``enum`` /
``const`` / ``default`` / ``examples`` / ``description`` / ``title`` / ``format`` / ``pattern`` /
``minimum`` / ``maximum`` / ``exclusiveMinimum`` / ``exclusiveMaximum`` /
``minLength`` / ``maxLength`` / ``minItems`` / ``maxItems`` / ``uniqueItems``。

硬性约束：根节点必须是**显式** ``{"type": "object"}``；``properties`` / ``required`` /
``additionalProperties`` 只能出现在声明为 object 的节点上，``items`` 只能出现在声明为 array 的
节点上；``additionalProperties`` 只接受布尔值；``items`` 只接受单个子 Schema；深度、节点数、单对象属性数、``required`` 条目数、
``pattern`` 长度与序列化体积均有上限；循环引用、非 JSON 值（tuple / set / bytes / 非有限浮点 / 非字符串键）一律拒绝。

``pattern`` 只接受能被 ``re.compile`` 接受的字符串（按本地 ``re`` 方言校验，校验失败的关键字一律拒绝）；
体积上限在遍历时按近似字节数**增量**计量，超限即刻拒绝，不会先对超大输入做完整序列化。
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from app.config import ConfigError

#: 嵌套 Schema 节点的最大深度（根节点深度为 1）。
MAX_SCHEMA_DEPTH = 12
#: 一次校验允许访问的容器（dict / list）总数上限。
MAX_SCHEMA_NODES = 1000
#: 单个 object 节点允许声明的 ``properties`` 条目数上限。
MAX_SCHEMA_PROPERTIES = 256
#: 单个 object 节点允许声明的 ``required`` 条目数上限。
MAX_REQUIRED_ITEMS = 256
#: 单个 ``pattern`` 关键字允许的字符数上限（在正则编译之前先行拒绝）。
MAX_PATTERN_CHARS = 256
#: 紧凑序列化后的 UTF-8 字节数上限。
MAX_SCHEMA_BYTES = 32 * 1024

_ALLOWED_TYPES = frozenset({"object", "array", "string", "integer", "number", "boolean", "null"})

_ALLOWED_KEYWORDS = frozenset({
    "type",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "const",
    "default",
    "examples",
    "description",
    "title",
    "format",
    "pattern",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "uniqueItems",
})

_STRING_KEYWORDS = frozenset({"description", "title", "format", "pattern"})
_BOOL_KEYWORDS = frozenset({"additionalProperties", "uniqueItems"})
_LENGTH_KEYWORDS = frozenset({"minLength", "maxLength", "minItems", "maxItems"})
_NUMBER_KEYWORDS = frozenset({"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"})
_OBJECT_KEYWORDS = frozenset({"properties", "required", "additionalProperties"})


class _Budget:
    """Mutable counters shared by one validation run."""

    __slots__ = ("nodes", "bytes")

    def __init__(self) -> None:
        self.nodes = 0
        self.bytes = 0

    def spend(self, path: str) -> None:
        self.nodes += 1
        if self.nodes > MAX_SCHEMA_NODES:
            raise ConfigError(f"agy json schema: {path}: too many nodes (limit {MAX_SCHEMA_NODES})")

    def charge(self, size: int, path: str) -> None:
        """Account ``size`` approximate serialized bytes, rejecting as soon as the limit is exceeded.

        The running total is a lower bound of the compact JSON encoding (keys, string values,
        punctuation and numeric literals), so an input that is already over budget is rejected
        before it is fully walked and never reaches the final ``json.dumps``.
        """
        self.bytes += size
        if self.bytes > MAX_SCHEMA_BYTES:
            raise ConfigError(
                f"agy json schema: {path}: serialized schema exceeds {MAX_SCHEMA_BYTES} bytes"
            )


def _json_string_size(value: str, *, path: str) -> int:
    """UTF-8 bytes of ``value`` as a compact JSON string literal (escapes counted conservatively)."""

    try:
        size = len(value.encode("utf-8")) + 2
    except UnicodeEncodeError as exc:
        raise ConfigError(f"agy json schema: {path}: string is not valid UTF-8") from exc
    for char, width in _ESCAPE_WIDTHS:
        size += value.count(char) * width
    return size


def _json_scalar_size(value: Any, *, path: str) -> int:
    """Approximate UTF-8 byte length of a compact JSON literal for a scalar value."""

    if value is None:
        return 4
    if value is True:
        return 4
    if value is False:
        return 5
    if isinstance(value, str):
        return _json_string_size(value, path=path)
    # Four bits per decimal digit is a conservative bound, even if Python's digit limit is off.
    if _is_int(value) and value.bit_length() > 4 * MAX_SCHEMA_BYTES:
        raise ConfigError(f"agy json schema: {path}: serialized schema exceeds {MAX_SCHEMA_BYTES} bytes")
    try:
        # JSON numeric literals are ASCII; repr can fail at Python's integer digit limit.
        return len(repr(value))
    except (ValueError, OverflowError) as exc:
        raise ConfigError(f"agy json schema: {path}: number cannot be serialized: {exc}") from exc


_ESCAPE_WIDTHS = (
    ('"', 1),
    ("\\", 1),
    ("\n", 1),
    ("\r", 1),
    ("\t", 1),
    ("\b", 1),
    ("\f", 1),
)


def _compile_pattern(value: str, *, path: str) -> str:
    """Validate a ``pattern`` keyword with the local ``re`` dialect and return it unchanged."""

    if len(value) > MAX_PATTERN_CHARS:
        raise ConfigError(
            f"agy json schema: {path}: pattern is {len(value)} characters (limit {MAX_PATTERN_CHARS})"
        )
    try:
        re.compile(value)
    except (re.error, OverflowError, RecursionError) as exc:
        raise ConfigError(f"agy json schema: {path}: pattern is not a valid regular expression: {exc}") from exc
    return value


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _copy_json(value: Any, *, path: str, depth: int, budget: _Budget, active: set[int]) -> Any:
    """Deep-copy a plain JSON value, rejecting cycles and non-JSON values."""

    if depth > MAX_SCHEMA_DEPTH:
        raise ConfigError(f"agy json schema: {path}: nesting deeper than {MAX_SCHEMA_DEPTH} levels")
    if value is None or isinstance(value, (bool, str)) or _is_int(value) or isinstance(value, float):
        budget.charge(_json_scalar_size(value, path=path), path)
    if value is None or isinstance(value, (bool, str)):
        return value
    if _is_int(value):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ConfigError(f"agy json schema: {path}: non-finite number is not valid JSON")
        return value
    if isinstance(value, list):
        budget.spend(path)
        budget.charge(2, path)
        marker = id(value)
        if marker in active:
            raise ConfigError(f"agy json schema: {path}: circular reference is not allowed")
        active.add(marker)
        try:
            copied_list: list[Any] = []
            for index, item in enumerate(value):
                if index:
                    budget.charge(1, path)
                copied_list.append(
                    _copy_json(item, path=f"{path}[{index}]", depth=depth + 1, budget=budget, active=active)
                )
            return copied_list
        finally:
            active.discard(marker)
    if isinstance(value, dict):
        budget.spend(path)
        budget.charge(2, path)
        marker = id(value)
        if marker in active:
            raise ConfigError(f"agy json schema: {path}: circular reference is not allowed")
        active.add(marker)
        try:
            copied: dict[str, Any] = {}
            for index, (key, item) in enumerate(value.items()):
                if not isinstance(key, str):
                    raise ConfigError(f"agy json schema: {path}: object keys must be strings")
                if index:
                    budget.charge(1, path)
                budget.charge(_json_string_size(key, path=path) + 1, path)
                copied[key] = _copy_json(
                    item, path=f"{path}.{key}", depth=depth + 1, budget=budget, active=active,
                )
            return copied
        finally:
            active.discard(marker)
    raise ConfigError(f"agy json schema: {path}: value of type {type(value).__name__} is not valid JSON")


def _declared_types(node: dict, *, path: str) -> frozenset[str]:
    declared = node.get("type")
    if isinstance(declared, str):
        if declared not in _ALLOWED_TYPES:
            raise ConfigError(f"agy json schema: {path}.type: unsupported type {declared!r}")
        return frozenset({declared})
    if isinstance(declared, list):
        if not declared:
            raise ConfigError(f"agy json schema: {path}.type: expected a non-empty list of types")
        names: set[str] = set()
        for index, item in enumerate(declared):
            if not isinstance(item, str):
                raise ConfigError(f"agy json schema: {path}.type[{index}]: expected a string")
            if item not in _ALLOWED_TYPES:
                raise ConfigError(f"agy json schema: {path}.type[{index}]: unsupported type {item!r}")
            if item in names:
                raise ConfigError(f"agy json schema: {path}.type[{index}]: duplicate type {item!r}")
            names.add(item)
        return frozenset(names)
    raise ConfigError(f"agy json schema: {path}.type: expected a string or a list of strings")


def _validate_node(node: Any, *, path: str, depth: int, budget: _Budget, active: set[int]) -> dict:
    if depth > MAX_SCHEMA_DEPTH:
        raise ConfigError(f"agy json schema: {path}: nesting deeper than {MAX_SCHEMA_DEPTH} levels")
    if not isinstance(node, dict):
        raise ConfigError(f"agy json schema: {path}: schema node must be a JSON object")
    budget.spend(path)
    budget.charge(2, path)
    marker = id(node)
    if marker in active:
        raise ConfigError(f"agy json schema: {path}: circular reference is not allowed")
    active.add(marker)
    try:
        for index, key in enumerate(node):
            if not isinstance(key, str):
                raise ConfigError(f"agy json schema: {path}: object keys must be strings")
            if key.startswith("$"):
                raise ConfigError(f"agy json schema: {path}.{key}: references are not supported")
            if key not in _ALLOWED_KEYWORDS:
                raise ConfigError(f"agy json schema: {path}.{key}: unsupported keyword")
            if index:
                budget.charge(1, path)
            budget.charge(_json_string_size(key, path=path) + 1, path)

        if "type" not in node:
            raise ConfigError(f"agy json schema: {path}: missing explicit \"type\"")
        types = _declared_types(node, path=path)
        if "properties" in node or "required" in node or "additionalProperties" in node:
            if "object" not in types:
                raise ConfigError(f"agy json schema: {path}: object keywords require type \"object\"")
        if "items" in node and "array" not in types:
            raise ConfigError(f"agy json schema: {path}.items: requires type \"array\"")

        snapshot: dict[str, Any] = {}
        for key, value in node.items():
            keyword_path = f"{path}.{key}"
            if key == "type":
                if isinstance(value, str):
                    budget.charge(_json_string_size(value, path=keyword_path), keyword_path)
                    snapshot[key] = value
                else:
                    budget.spend(keyword_path)
                    budget.charge(2 + max(len(value) - 1, 0), keyword_path)
                    for index, item in enumerate(value):
                        item_path = f"{keyword_path}[{index}]"
                        budget.charge(_json_string_size(item, path=item_path), item_path)
                    snapshot[key] = list(value)
            elif key == "properties":
                if not isinstance(value, dict):
                    raise ConfigError(f"agy json schema: {keyword_path}: expected a JSON object")
                # Explicit pre-limit on the entry count before any child is walked.
                if len(value) > MAX_SCHEMA_PROPERTIES:
                    raise ConfigError(
                        f"agy json schema: {keyword_path}: too many properties "
                        f"({len(value)} > limit {MAX_SCHEMA_PROPERTIES})"
                    )
                budget.spend(keyword_path)
                budget.charge(2 + max(len(value) - 1, 0), keyword_path)
                properties: dict[str, Any] = {}
                for name, child in value.items():
                    if not isinstance(name, str) or not name:
                        raise ConfigError(f"agy json schema: {keyword_path}: property names must be non-empty strings")
                    budget.charge(_json_string_size(name, path=keyword_path) + 1, keyword_path)
                    properties[name] = _validate_node(
                        child, path=f"{keyword_path}.{name}", depth=depth + 1, budget=budget, active=active,
                    )
                snapshot[key] = properties
            elif key == "required":
                if not isinstance(value, list):
                    raise ConfigError(f"agy json schema: {keyword_path}: expected a list of strings")
                # Explicit pre-limit on the entry count, then set-based duplicate detection (no
                # quadratic membership scans on long lists).
                if len(value) > MAX_REQUIRED_ITEMS:
                    raise ConfigError(
                        f"agy json schema: {keyword_path}: too many required entries "
                        f"({len(value)} > limit {MAX_REQUIRED_ITEMS})"
                    )
                budget.spend(keyword_path)
                budget.charge(2 + max(len(value) - 1, 0), keyword_path)
                names: list[str] = []
                seen: set[str] = set()
                for index, item in enumerate(value):
                    if not isinstance(item, str) or not item:
                        raise ConfigError(
                            f"agy json schema: {keyword_path}[{index}]: expected a non-empty string"
                        )
                    if item in seen:
                        raise ConfigError(f"agy json schema: {keyword_path}[{index}]: duplicate entry {item!r}")
                    seen.add(item)
                    names.append(item)
                    item_path = f"{keyword_path}[{index}]"
                    budget.charge(_json_string_size(item, path=item_path), item_path)
                if node.get("additionalProperties") is False:
                    declared_properties = node.get("properties")
                    known = declared_properties if isinstance(declared_properties, dict) else {}
                    for name in names:
                        if name not in known:
                            raise ConfigError(
                                f"agy json schema: {keyword_path}: {name!r} is not declared in properties"
                            )
                snapshot[key] = names
            elif key == "items":
                snapshot[key] = _validate_node(
                    value, path=keyword_path, depth=depth + 1, budget=budget, active=active,
                )
            elif key == "enum":
                if not isinstance(value, list) or not value:
                    raise ConfigError(f"agy json schema: {keyword_path}: expected a non-empty list")
                budget.spend(keyword_path)
                budget.charge(2 + max(len(value) - 1, 0), keyword_path)
                snapshot[key] = [
                    _copy_json(item, path=f"{keyword_path}[{index}]", depth=depth + 1, budget=budget, active=active)
                    for index, item in enumerate(value)
                ]
            elif key == "examples":
                if not isinstance(value, list):
                    raise ConfigError(f"agy json schema: {keyword_path}: expected a list")
                budget.spend(keyword_path)
                budget.charge(2 + max(len(value) - 1, 0), keyword_path)
                snapshot[key] = [
                    _copy_json(item, path=f"{keyword_path}[{index}]", depth=depth + 1, budget=budget, active=active)
                    for index, item in enumerate(value)
                ]
            elif key in ("const", "default"):
                # Scalars and containers are both charged precisely inside _copy_json.
                snapshot[key] = _copy_json(
                    value, path=keyword_path, depth=depth + 1, budget=budget, active=active,
                )
            elif key == "pattern":
                if not isinstance(value, str):
                    raise ConfigError(f"agy json schema: {keyword_path}: expected a string")
                budget.charge(_json_string_size(value, path=keyword_path), keyword_path)
                snapshot[key] = _compile_pattern(value, path=keyword_path)
            elif key in _STRING_KEYWORDS:
                if not isinstance(value, str):
                    raise ConfigError(f"agy json schema: {keyword_path}: expected a string")
                budget.charge(_json_string_size(value, path=keyword_path), keyword_path)
                snapshot[key] = value
            elif key in _BOOL_KEYWORDS:
                if not isinstance(value, bool):
                    raise ConfigError(f"agy json schema: {keyword_path}: expected a boolean")
                budget.charge(_json_scalar_size(value, path=keyword_path), keyword_path)
                snapshot[key] = value
            elif key in _LENGTH_KEYWORDS:
                if not _is_int(value) or value < 0:
                    raise ConfigError(f"agy json schema: {keyword_path}: expected a non-negative integer")
                budget.charge(_json_scalar_size(value, path=keyword_path), keyword_path)
                snapshot[key] = value
            elif key in _NUMBER_KEYWORDS:
                if not _is_number(value):
                    raise ConfigError(f"agy json schema: {keyword_path}: expected a finite number")
                if isinstance(value, float) and not math.isfinite(value):
                    raise ConfigError(f"agy json schema: {keyword_path}: expected a finite number")
                budget.charge(_json_scalar_size(value, path=keyword_path), keyword_path)
                snapshot[key] = value
            else:  # pragma: no cover - guarded by the allowlist check above
                raise ConfigError(f"agy json schema: {keyword_path}: unsupported keyword")
        return snapshot
    finally:
        active.discard(marker)


def validate_agy_schema(schema: Any) -> dict:
    """Validate ``schema`` against the supported subset and return a stable snapshot.

    Raises :class:`app.config.ConfigError` for any illegal input (non-object root, missing explicit
    ``type``, unsupported keyword, external reference, cycle, non-JSON value, or a breach of the
    depth / node / size limits). The returned dict is a fresh deep copy, so later mutation of the
    caller's object cannot bypass the validation performed here.
    """

    if not isinstance(schema, dict):
        raise ConfigError("agy json schema: expected a JSON object")
    budget = _Budget()
    snapshot = _validate_node(schema, path="$", depth=1, budget=budget, active=set())
    if _declared_types(snapshot, path="$") != frozenset({"object"}):
        raise ConfigError('agy json schema: $: root must declare type "object"')
    if budget.bytes > MAX_SCHEMA_BYTES:
        # Already rejected during the walk; kept as a guard so an over-budget input never reaches
        # the full serialization below.
        raise ConfigError(
            f"agy json schema: serialized schema exceeds {MAX_SCHEMA_BYTES} bytes"
        )
    # Measure exactly in case the incremental lower bound omitted some JSON escape bytes.
    try:
        encoded = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(f"agy json schema: not serializable: {exc}") from exc
    if len(encoded) > MAX_SCHEMA_BYTES:
        raise ConfigError(
            f"agy json schema: serialized schema is {len(encoded)} bytes (limit {MAX_SCHEMA_BYTES})"
        )
    return snapshot


def schema_allows_object_slot(schema: Any, key: str) -> bool:
    """Return True only when ``schema`` explicitly declares ``properties[key]`` as ``object``."""

    if not isinstance(schema, dict) or not isinstance(key, str) or not key:
        return False
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return False
    slot = properties.get(key)
    if not isinstance(slot, dict):
        return False
    declared = slot.get("type")
    if isinstance(declared, str):
        return declared == "object"
    if isinstance(declared, list):
        return any(isinstance(item, str) and item == "object" for item in declared)
    return False
