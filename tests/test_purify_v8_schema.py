"""Offline tests for the isolated agy v8 contract and batch validator."""

import hashlib
import json
from copy import deepcopy

import pytest

from app import prompts
from app.hard_facts import HARD_FACT_KINDS
from app.profile_writer import SECTIONS
from app.prompts import validate_purify_v8_batch


HARD_FACT = {
    "route": "hard_fact", "action": "upsert", "kind": "日程约定", "text": "双方约定周六见面",
    "target_time": "2026-12-19T19:00:00+08:00", "valid_until": None,
}
PROFILE = {
    "route": "profile", "section": "Current_Context", "action": "update",
    "entry": "用户在准备演讲", "previous": "用户在确定演讲主题",
}
EVENT = {
    "route": "episode", "channel": "event", "fact": "用户完成了演讲", "category": "fact",
    "importance": 3, "ts": "2026-12-19",
}
GLOSSARY = {
    **EVENT, "channel": "glossary", "fact": "", "ts": "", "term": "晨间盘点",
    "aliases": ["盘点"], "definition": "用户早上回顾待办事项的流程",
}


def test_schema_locks_route_and_operation_specific_fields():
    schema = prompts.PURIFY_V8_JSON_SCHEMA
    assert schema["required"] == ["facts"] and schema["additionalProperties"] is False
    facts = schema["properties"]["facts"]
    assert facts["type"] == "array"
    item = facts["items"]
    assert item["required"] == ["route"]
    assert item["properties"]["route"]["enum"] == ["hard_fact", "profile", "episode"]
    branches = {}
    for branch in item["oneOf"]:
        assert branch["additionalProperties"] is False
        properties = branch["properties"]
        route, = properties["route"]["enum"]
        operation, = properties["channel" if route == "episode" else "action"]["enum"]
        branches[route, operation] = branch
    assert set(branches) == {
        ("hard_fact", "upsert"), ("hard_fact", "invalidate"),
        ("profile", "add"), ("profile", "update"), ("profile", "remove"),
        ("episode", "event"), ("episode", "glossary"),
    }
    upsert = branches["hard_fact", "upsert"]
    assert tuple(upsert["properties"]["kind"]["enum"]) == HARD_FACT_KINDS
    assert "fact_id" not in upsert["required"]
    assert "fact_id" in branches["hard_fact", "invalidate"]["required"]
    for field in ("target_time", "valid_until"):
        assert upsert["properties"][field]["type"] == ["string", "null"]
        assert upsert["properties"][field]["format"] == "date-time"
    update = branches["profile", "update"]
    assert tuple(update["properties"]["section"]["enum"]) == SECTIONS
    assert "previous" in update["required"]
    assert {"term", "aliases", "definition"} <= set(branches["episode", "glossary"]["required"])


def test_v8_prompt_states_incremental_contract_and_leaves_legacy_untouched():
    text = prompts.PURIFY_V8_INSTRUCTION
    for phrase in ("当前日期、星期和时区", "带 fact_id 的 active 事实清单", "增量比对", "禁止编造 ID",
                   "ISO 8601", "禁止输出 epoch", "09:00:00", "禁止输出全文", "glossary 仅走 episode", '{"facts":[]}'):
        assert phrase in text
    assert "禁止调用任何工具" in prompts.PURIFY_V8_AGY_TAIL
    assert prompts.PURIFY_V8_ENABLED is False
    # v0.3 A1：删除头部冲突 channel 句后全文指纹由 4517d9636ce9 刷新为实测值（契约更新）。
    assert hashlib.sha256(prompts.PURIFY_INSTRUCTION.encode()).hexdigest()[:12] == "c36ab20c85cb"
    assert prompts.PURIFY_AGY_TAIL == (
        "补充要求：禁止调用任何工具，只做文本提炼。输出 JSON 对象，"
        '键为 facts，值为上述提炼规则要求的数组；没有值得保留的内容时输出 {"facts":[]}。'
    )
    legacy = prompts.PURIFY_JSON_SCHEMA["properties"]["facts"]["items"]
    assert legacy["required"] == ["channel", "fact", "category", "importance", "ts"]
    assert legacy["properties"]["channel"]["enum"] == ["event", "glossary"]
    assert "route" not in legacy["properties"]


def test_empty_and_mixed_batches_roundtrip():
    assert validate_purify_v8_batch({"facts": []}) == []
    rows = [
        HARD_FACT, {**HARD_FACT, "fact_id": "rescheduled", "valid_until": "2026-12-20T00:00:00Z"},
        {"route": "hard_fact", "action": "invalidate", "fact_id": "canceled"},
        PROFILE, {**PROFILE, "action": "add", "previous": None},
        {**PROFILE, "action": "remove", "previous": None}, EVENT, GLOSSARY,
    ]
    payload = json.loads(json.dumps({"facts": rows}, ensure_ascii=False))
    checked = validate_purify_v8_batch(payload, active_fact_ids={"rescheduled", "canceled"})
    assert checked == rows
    checked[-1]["aliases"].append("新别名")
    assert payload == {"facts": rows}


@pytest.mark.parametrize("payload", [[], {}, {"facts": {}}, {"facts": [], "extra": True}])
def test_invalid_envelope(payload):
    with pytest.raises(ValueError, match="facts array"):
        validate_purify_v8_batch(payload)


@pytest.mark.parametrize("item", [
    None, {"channel": "event"}, {**EVENT, "route": "unknown"},
    {**EVENT, "channel": "profile"}, {**EVENT, "category": "unknown"},
    {**EVENT, "importance": True}, {**EVENT, "fact": " "},
    {**GLOSSARY, "aliases": [""]}, {**GLOSSARY, "fact": "不应填写"},
    {**GLOSSARY, "route": "hard_fact", "action": "upsert"},
    {**HARD_FACT, "kind": "其他"}, {**HARD_FACT, "action": "remove"},
    {**HARD_FACT, "fact_id": "invented"}, {"route": "hard_fact", "action": "invalidate"},
    {**PROFILE, "section": "Other"}, {**PROFILE, "action": "replace"},
    {**PROFILE, "previous": None}, {**PROFILE, "action": "add"},
    {**PROFILE, "entry": "[Current_Context]"}, {**PROFILE, "entry": "标题\n正文"},
])
def test_bad_item_rejects_whole_batch_without_mutating_input(item):
    first = {**PROFILE, "entry": "  用户准备演讲  "}
    payload = {"facts": [first, item]}
    original = deepcopy(payload)
    with pytest.raises(ValueError):
        validate_purify_v8_batch(payload)
    assert payload == original


@pytest.mark.parametrize("value", [1797678000, "1797678000", "2026-12-19", "2026-12-19T19:00:00",
                                   "2026-02-30T19:00:00Z", "2026-12-19T19:00:00+08:60"])
@pytest.mark.parametrize("field", ["target_time", "valid_until"])
def test_hard_fact_requires_real_timezone_aware_iso_time(field, value):
    with pytest.raises(ValueError, match=field):
        validate_purify_v8_batch({"facts": [{**HARD_FACT, field: value}]})


def test_repeated_active_id_is_rejected_before_dispatch():
    rows = [
        {**HARD_FACT, "fact_id": "one"},
        {"route": "hard_fact", "action": "invalidate", "fact_id": "one"},
    ]
    with pytest.raises(ValueError, match=r"facts\[1\]\.fact_id"):
        validate_purify_v8_batch({"facts": rows}, active_fact_ids={"one"})
