"""外部夜间任务卡注册、分组、CC-06 动态 Schema 与逐槽位解包。

模块级只保存内存注册表，不读写文件、不访问宿主、不 import 其它 Mod 或模型 SDK。
``register_digest_card(slot, prompt_fragment, schema)`` 是外部 Mod 的挂载口；参数在注册时
深拷贝并校验。每次反刍按注册顺序分组，每组至多四张外部卡；组内再加本体 ``impression``
槽位，通过宿主唯一的 ``result`` 对象槽一次联合提取。
"""
from __future__ import annotations

import copy
import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Iterable

logger = logging.getLogger(__name__)

__all__ = (
    "CARDS_PER_GROUP", "MAX_IMPRESSION_CHARS", "RESULT_KEY", "TASK_TAIL",
    "DigestCard", "GroupResult", "build_task_card", "clear_digest_cards", "count_sentences",
    "group_cards", "normalize_impression", "parse_group_result", "register_digest_card",
    "registered_cards",
)

CARDS_PER_GROUP = 4
RESULT_KEY = "result"
TASK_TAIL = ""
MAX_IMPRESSION_CHARS = 600
_MAX_FRAGMENT_CHARS = 1600
_MAX_SCHEMA_BYTES = 6000
_SLOT = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
_SCHEMA_KEYS = frozenset({
    "type", "properties", "required", "additionalProperties", "items", "enum", "const",
    "default", "examples", "description", "title", "format", "pattern", "minimum", "maximum",
    "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength", "minItems", "maxItems",
    "uniqueItems",
})
_RESERVED_SLOTS = frozenset({"result", "impression"})
_cards: dict[str, "DigestCard"] = {}


@dataclass(frozen=True, slots=True)
class DigestCard:
    slot: str
    prompt_fragment: str
    schema: dict


@dataclass(frozen=True, slots=True)
class GroupResult:
    """``impression=None`` 表示本体槽损坏；空字符串表示模型明确判断近期无脉络。"""

    impression: str | None
    slots: dict
    dropped: tuple[str, ...]


def count_sentences(text: object) -> int:
    """统计中英文句末标点；无标点的一段文本按一句计。"""
    if not isinstance(text, str) or not text.strip():
        return 0
    marks = len(re.findall(r"[。！？!?](?:[”’」』】）)]*)", text))
    return marks if marks else 1


def normalize_impression(value: object) -> str | None:
    """只接受明确留空或严格 2–4 句；不截断模型文本来伪造合格结果。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return ""
    if len(text) > MAX_IMPRESSION_CHARS:
        return None
    if any(not char.isprintable() and char not in "\n\r\t" for char in text):
        return None
    text = " ".join(part.strip().lstrip("-•· ") for part in text.splitlines() if part.strip())
    return text if 2 <= count_sentences(text) <= 4 else None


def _warn(slot: object, reason: str) -> None:
    # 不记录任务正文或模型返回，避免把对话原文写进日志。
    logger.warning("night_digest: digest card %s rejected (%s); slot dropped", slot, reason)


def _json_copy(value: object) -> object:
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def _schema_shape(node: object, *, depth: int = 0) -> bool:
    """注册期复刻 CC-06 子集门；宿主在每次构造 client 时仍做权威校验。"""
    if depth > 9 or not isinstance(node, dict) or "type" not in node:
        return False
    if any(not isinstance(key, str) or key not in _SCHEMA_KEYS for key in node):
        return False
    kind = node.get("type")
    if isinstance(kind, list) and (not kind or len(set(kind)) != len(kind)
                                  or any(not isinstance(item, str) for item in kind)):
        return False
    kinds = {kind} if isinstance(kind, str) else set(kind) if isinstance(kind, list) else set()
    allowed = {"object", "array", "string", "integer", "number", "boolean", "null"}
    if not kinds or not kinds.issubset(allowed):
        return False
    for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        if key in node and (type(node[key]) not in (int, float) or not math.isfinite(node[key])):
            return False
    for key in ("minLength", "maxLength", "minItems", "maxItems"):
        if key in node and (type(node[key]) is not int or node[key] < 0):
            return False
    if "uniqueItems" in node and type(node["uniqueItems"]) is not bool:
        return False
    if "additionalProperties" in node and type(node["additionalProperties"]) is not bool:
        return False
    if "pattern" in node:
        if not isinstance(node["pattern"], str) or len(node["pattern"]) > 256:
            return False
        try:
            re.compile(node["pattern"])
        except (re.error, OverflowError, RecursionError):
            return False
    if "enum" in node and (not isinstance(node["enum"], list) or not node["enum"]):
        return False
    if "examples" in node and not isinstance(node["examples"], list):
        return False
    if "object" in kinds:
        if node.get("additionalProperties") is not False:
            return False
        properties = node.get("properties")
        if not isinstance(properties, dict) or not properties:
            return False
        required = node.get("required", [])
        if (not isinstance(required, list) or any(not isinstance(key, str) or not key for key in required)
                or len(set(required)) != len(required)):
            return False
        if any(key not in properties for key in required):
            return False
        if any(not isinstance(key, str) or not key for key in properties):
            return False
        if any(not _schema_shape(child, depth=depth + 1) for child in properties.values()):
            return False
    elif any(key in node for key in ("properties", "required", "additionalProperties")):
        return False
    if "array" in kinds:
        if "items" not in node or not _schema_shape(node.get("items"), depth=depth + 1):
            return False
    elif "items" in node:
        return False
    return True


def register_digest_card(slot: object, prompt_fragment: object, schema: object) -> bool:
    """注册或替换同名外部卡；非法卡返回 ``False`` + 恰 1 条 WARNING，不抛给外部 Mod。

    外部槽位必须返回 object 且禁止未声明字段；``impression`` / ``result`` 为本体保留名。
    替换同名卡保留原分组位置，便于订阅 Mod 重启后更新提取规则。
    """
    try:
        valid_slot = isinstance(slot, str) and bool(_SLOT.fullmatch(slot)) and slot not in _RESERVED_SLOTS
        valid_fragment = (
            isinstance(prompt_fragment, str) and bool(prompt_fragment.strip())
            and len(prompt_fragment) <= _MAX_FRAGMENT_CHARS
            and all(char.isprintable() or char in "\n\r\t" for char in prompt_fragment)
        )
        if (not valid_slot or not valid_fragment or not isinstance(schema, dict)
                or schema.get("type") != "object" or not _schema_shape(schema)):
            raise ValueError("invalid declaration")
        copied = _json_copy(schema)
        encoded = json.dumps(copied, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > _MAX_SCHEMA_BYTES:
            raise ValueError("schema too large")
        card = DigestCard(slot=slot, prompt_fragment=prompt_fragment.strip(), schema=copied)
    except Exception:
        _warn(slot if isinstance(slot, str) else "***", "invalid-declaration")
        return False
    _cards[slot] = card
    return True


def registered_cards() -> tuple[DigestCard, ...]:
    """当前注册表的只读快照；返回深拷贝，调用方不能改写内部 Schema。"""
    return tuple(copy.deepcopy(card) for card in _cards.values())


def clear_digest_cards() -> None:
    """清空内存挂载表（供宿主重载或隔离测试使用；无文件副作用）。"""
    _cards.clear()


def group_cards(cards: Iterable[DigestCard] | None = None, *, max_per_group: int = CARDS_PER_GROUP) -> tuple[tuple[DigestCard, ...], ...]:
    """按注册顺序稳定分组，默认每组最多四张；空注册表仍有一组本体任务。"""
    if type(max_per_group) is not int or not 1 <= max_per_group <= CARDS_PER_GROUP:
        raise ValueError("max_per_group must be in 1..4")
    source = tuple(_cards.values()) if cards is None else tuple(cards)
    if not source:
        return ((),)
    return tuple(source[index:index + max_per_group] for index in range(0, len(source), max_per_group))


def build_task_card(cards: Iterable[DigestCard] | None = None) -> dict:
    """构造一组 CC-06 任务卡：object 根 + 唯一 object 结果槽 + 独立外部对象槽。"""
    group = tuple(_cards.values())[:CARDS_PER_GROUP] if cards is None else tuple(cards)
    if len(group) > CARDS_PER_GROUP:
        raise ValueError("one task card group accepts at most four external cards")
    properties = {
        "impression": {
            "type": "string",
            "maxLength": MAX_IMPRESSION_CHARS,
            "description": "滚动覆盖近 3–5 日、严格 2–4 句的客观阶段印象；无明显跨天脉络时为空字符串。",
        }
    }
    seen = {"impression", "result"}
    for card in group:
        if not isinstance(card, DigestCard) or card.slot in seen:
            raise ValueError("duplicate or invalid digest card")
        seen.add(card.slot)
        properties[card.slot] = copy.deepcopy(card.schema)
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [RESULT_KEY],
        "properties": {
            RESULT_KEY: {
                "type": "object",
                "additionalProperties": False,
                "required": list(properties),
                "properties": properties,
            }
        },
    }


def _matches(value: object, schema: dict, *, depth: int = 0) -> bool:
    """按本 Mod 接受的 JSON Schema 子集校验单卡结果；绝不信任模型自报成功。"""
    if depth > 12 or not isinstance(schema, dict):
        return False
    declared = schema.get("type")
    kinds = [declared] if isinstance(declared, str) else declared if isinstance(declared, list) else []
    if not kinds:
        return False

    def of(kind: str) -> bool:
        if kind == "object":
            return isinstance(value, dict)
        if kind == "array":
            return isinstance(value, list)
        if kind == "string":
            return isinstance(value, str)
        if kind == "integer":
            return type(value) is int
        if kind == "number":
            return type(value) in (int, float) and math.isfinite(value)
        if kind == "boolean":
            return type(value) is bool
        if kind == "null":
            return value is None
        return False

    if not any(of(kind) for kind in kinds):
        return False
    if "const" in schema and value != schema["const"]:
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", math.inf):
            return False
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            try:
                if re.search(pattern, value) is None:
                    return False
            except (re.error, OverflowError, RecursionError):
                return False
    if type(value) in (int, float):
        if value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf):
            return False
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            return False
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            return False
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if any(key not in value for key in required):
            return False
        if schema.get("additionalProperties") is False and any(key not in properties for key in value):
            return False
        for key, child in properties.items():
            if key in value and not _matches(value[key], child, depth=depth + 1):
                return False
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", math.inf):
            return False
        if schema.get("uniqueItems") is True:
            try:
                encoded = [json.dumps(item, ensure_ascii=False, sort_keys=True, allow_nan=False) for item in value]
                if len(set(encoded)) != len(encoded):
                    return False
            except Exception:
                return False
        if "items" in schema and any(not _matches(item, schema["items"], depth=depth + 1) for item in value):
            return False
    return True


def _unwrap(payload: object) -> dict | None:
    try:
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode("utf-8")
        if isinstance(payload, str):
            payload = json.loads(payload)
        if isinstance(payload, list) and len(payload) == 1:
            payload = payload[0]
        if not isinstance(payload, dict):
            return None
        # 同时兼容 Fake/旧通道的完整根对象与 CC-06 已解包的 result 对象。
        if RESULT_KEY in payload and "impression" not in payload:
            payload = payload[RESULT_KEY]
        if not isinstance(payload, dict):
            return None
        return _json_copy(payload)
    except Exception:
        return None


def parse_group_result(payload: object, cards: Iterable[DigestCard]) -> GroupResult | None:
    """逐槽位解包；单卡异常只丢该卡并记恰 1 条 WARNING，不连累其它槽位。"""
    group = tuple(cards)
    result = _unwrap(payload)
    if result is None:
        logger.warning("night_digest: combined result rejected; group slots dropped")
        return None
    impression = normalize_impression(result.get("impression"))
    if impression is None:
        logger.warning("night_digest: impression slot rejected; previous impression retained")
    values = {}
    dropped = []
    for card in group:
        try:
            value = result[card.slot]
            if not isinstance(value, dict) or not _matches(value, card.schema):
                raise ValueError("schema mismatch")
            values[card.slot] = value
        except Exception as exc:
            dropped.append(card.slot)
            _warn(card.slot, type(exc).__name__)
    return GroupResult(impression=impression, slots=values, dropped=tuple(dropped))
