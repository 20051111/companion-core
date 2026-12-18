"""夜间日历任务卡：纯内存契约与逐项校验。"""
import pytest

from mods.life_calendar.digest_card import build_card, normalize_actions


def test_card_prompt_and_closed_schema():
    card = build_card()
    assert set(card) == {"slot", "prompt_fragment", "schema"}
    assert card["slot"] == "life_calendar"
    prompt = card["prompt_fragment"]
    assert len(prompt) <= 1600
    for term in ("双边", "用户", "重大事件", "助手建议", "琐碎日常", "不确定", "明确日期",
                 "时间段", "原消息日期", "相对日期", "改期", "取消", "source_msg_id", "空数组"):
        assert term in prompt

    schema = card["schema"]
    actions = schema["properties"]["actions"]
    assert actions["type"] == "array"
    item = actions["items"]
    for node in (schema, item):
        assert node["type"] == "object"
        assert node["additionalProperties"] is False
        assert set(node["required"]) == set(node["properties"])
    assert schema["required"] == ["actions"]
    fields = item["properties"]
    assert set(fields) == {"action", "name", "date", "end_date", "old_date", "source_msg_id"}
    assert fields["action"]["enum"] == ["add", "reschedule", "cancel"]
    assert fields["source_msg_id"]["type"] == "integer"


def test_actions_preserve_order_and_fill_optional_dates():
    add = {"action": "add", "name": " 出差 ", "source_msg_id": 11,
           "date": "2028-02-29", "end_date": "2028-03-02"}
    move = {"action": "reschedule", "name": "出差", "source_msg_id": 13,
            "old_date": "2028-02-29", "date": "2028-03-10"}
    cancel = {"action": "cancel", "name": "出差", "source_msg_id": 15}
    slot = {"actions": [add, None, {"action": "unknown"}, move, cancel]}
    assert normalize_actions(slot, 10, 15) == (
        {**add, "name": "出差", "old_date": ""},
        {**move, "end_date": ""},
        {**cancel, "date": "", "end_date": "", "old_date": ""},
    )


def test_move_without_old_date_and_cancel_with_date_constraint():
    move = {"action": "reschedule", "name": "答辩", "source_msg_id": 1, "date": "2027-06-01"}
    cancel = {**move, "action": "cancel", "source_msg_id": 2}
    assert normalize_actions({"actions": [move, cancel]}, 0, 2) == (
        {**move, "old_date": "", "end_date": ""},
        {**cancel, "date": "", "old_date": "2027-06-01", "end_date": ""},
    )


@pytest.mark.parametrize("change", [
    {"action": "skip"}, {"name": "  "}, {"date": ""}, {"date": "下周"},
    {"date": "2027-02-29"}, {"date": "20270301"}, {"end_date": "2027-02-28"},
    {"end_date": "月底"}, {"action": "reschedule", "date": ""},
    {"action": "cancel", "old_date": "下周五"},
    {"source_msg_id": 0}, {"source_msg_id": 3}, {"source_msg_id": True}, {"source_msg_id": "1"},
])
def test_bad_action_does_not_drop_valid_neighbor(change):
    valid = {"action": "add", "name": "面试", "source_msg_id": 1, "date": "2027-03-01"}
    slot = {"actions": [{**valid, **change}, valid]}
    assert normalize_actions(slot, 0, 2) == ({**valid, "end_date": "", "old_date": ""},)


def test_previous_cursor_is_exclusive():
    row = {"action": "cancel", "name": "出差", "source_msg_id": 10}
    assert normalize_actions({"actions": [row]}, 10, 12) == ()


@pytest.mark.parametrize("slot", [None, {}, [], {"actions": None}, {"actions": {}}, {"actions": []}])
def test_missing_or_empty_slot(slot):
    assert normalize_actions(slot, 0, 10) == ()
