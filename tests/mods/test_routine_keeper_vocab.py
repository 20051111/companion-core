"""routine_keeper Stage 2：词表、规则与结构化分析契约（全离线）。"""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from app.agy_schema import validate_agy_schema
from app.rule_matcher import RuleMatcher
from mods.routine_keeper import analysis, vocab


OWNER = "routine_keeper"


def _matcher(specs=vocab.INTENT_RULES):
    matcher = RuleMatcher()
    for spec in specs:
        assert matcher.register(OWNER, **spec) is True
    return matcher


def _hits(matcher, text):
    return {hit.rule_id: hit for hit in matcher.preview(text)}


def _parse(**changes):
    value = {
        "operation": "create",
        "target": "",
        "subject": "去关火",
        "time_rule": "2026-12-18T21:30:00",
        "recurrence": "once",
        "associated_words": [],
        "clarification": "",
    }
    value.update(changes)
    return value


def _check(status="completed", reason="用户说已经跑完", evidence="我跑完了"):
    return {"status": status, "reason": reason, "evidence": evidence}


# ------------------------------------------------------------------ 托付规则


def test_intent_rules_use_real_host_contract_and_are_deterministic():
    assert vocab.intent_rule_specs() == vocab.INTENT_RULES
    assert vocab.intent_rule_specs() is not vocab.INTENT_RULES
    assert len(vocab.INTENT_RULE_IDS) == 5
    for spec in vocab.intent_rule_specs():
        assert set(spec) == {"rule_id", "keywords", "carry_turns"}
        assert spec["carry_turns"] == 3
        assert spec["keywords"]
        assert "regexes" not in spec
    _matcher()


@pytest.mark.parametrize("text,rule_id", [
    ("明早六点半叫我起床", vocab.CREATE_RULE_ID),
    ("请每天九点提醒我背单词", vocab.CREATE_RULE_ID),
    ("每晚十点督促我阅读", vocab.CREATE_RULE_ID),
    ("把提醒改到九点", vocab.MODIFY_RULE_ID),
    ("暂停这个提醒", vocab.PAUSE_RULE_ID),
    ("取消这个提醒", vocab.CANCEL_RULE_ID),
    ("把这件事标记完成", vocab.COMPLETE_RULE_ID),
])
def test_clear_entrustment_and_management_intents_hit(text, rule_id):
    assert rule_id in _hits(_matcher(), text)


@pytest.mark.parametrize("text", [
    "以后真得早起背单词了",
    "真该少喝奶茶",
    "今晚打算去跑步",
    "提醒这个功能挺好用",
    "我在看提醒事项的介绍",
])
def test_casual_wishes_do_not_trigger_entrustment_rules(text):
    assert _hits(_matcher(), text) == {}


def test_host_not_mod_owns_followup_window():
    matcher = _matcher((vocab.literal_rule(vocab.CREATE_RULE_ID, ("提醒我",), carry_turns=2),))
    preview = _hits(matcher, "明早提醒我")
    assert set(preview) == {vocab.CREATE_RULE_ID}
    assert preview[vocab.CREATE_RULE_ID].carried is False
    assert matcher.scan_turn("六点半") == ()
    direct = matcher.scan_turn("明早提醒我")
    assert len(direct) == 1 and direct[0].carried is False
    first = matcher.scan_turn("六点半")
    second = matcher.scan_turn("算了")
    third = matcher.scan_turn("普通聊天")
    assert [hit.carried for hit in first + second] == [True, True]
    assert third == ()


def test_invalid_literal_rule_metadata_is_rejected():
    for bad_id in ("", "空格 id", "a" * 65, None):
        with pytest.raises(ValueError):
            vocab.literal_rule(bad_id, ("提醒",))
    for bad_carry in (-1, 101, True, "2"):
        with pytest.raises(ValueError):
            vocab.literal_rule("valid", ("提醒",), carry_turns=bad_carry)
    with pytest.raises(ValueError):
        vocab.literal_rule("valid", ("", 3, None))


# ------------------------------------------------------------------ 习惯词表


def test_common_habits_have_detailed_synonyms_and_subject_is_kept():
    exercise = vocab.habit_keywords("运动")
    for expected in ("运动", "锻炼", "健身", "撸铁", "跑步", "游泳", "跑完", "练完"):
        assert expected in exercise
    words = vocab.habit_keywords("背单词")
    assert words[0] == "背单词"
    for expected in ("英语单词", "单词", "词汇", "复习单词"):
        assert expected in words
    assert len(vocab.HABIT_PRESETS) >= 12


def test_generated_words_are_cleaned_merged_and_deduplicated():
    words = vocab.clean_associated_words(
        ["  跑步 ", "跑\n完", "C++", "C++", "Run", "run", "", "  ", 3, None],
        ("[未完]", "(剧场版)"),
    )
    assert words == ("跑步", "跑 完", "C++", "Run", "[未完]", "(剧场版)")


def test_special_characters_stay_literal_in_real_host_matcher():
    rule = vocab.habit_rule("reading.1", "阅读", ("C++", "[未完]", "(剧场版)", "读书"))
    matcher = _matcher((rule,))
    for word in ("C++", "[未完]", "(剧场版)"):
        assert _hits(matcher, f"今天看了 {word} 这本书")[rule["rule_id"]].fragment == word
    assert _hits(matcher, "今晚打算读 CC") == {}


def test_custom_habit_combines_seed_and_generated_without_preset_leak():
    assert vocab.habit_keywords("写周报", ["周报", "写完了", "写完了"]) == (
        "写周报", "周报", "写完了"
    )
    rule = vocab.habit_rule("weekly_report", "写周报", ["周报"])
    assert rule["rule_id"] == "routine_keeper_habit.weekly_report"
    assert rule["keywords"] == ("写周报", "周报")


# ------------------------------------------------------------------ CC-06 Schema


@pytest.mark.parametrize("card,key", [
    (analysis.PARSE_TASK_CARD, analysis.PARSE_RESULT_KEY),
    (analysis.CHECK_TASK_CARD, analysis.CHECK_RESULT_KEY),
])
def test_task_cards_pass_real_host_schema_validator(card, key):
    validated = validate_agy_schema(card)
    assert validated == card
    assert validated["type"] == "object"
    assert validated["required"] == [key]
    assert validated["properties"][key]["type"] == "object"


@pytest.mark.parametrize("name", ["PARSE_TASK_CARD", "CHECK_TASK_CARD", "_PARSE_PROPERTIES"])
def test_gemini_schema_enums_have_no_empty_strings(name):
    def visit(node, path):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "enum":
                    for index, option in enumerate(value):
                        assert option != "", f"{path}.enum[{index}] 不能为空字符串"
                visit(value, f"{path}.{key}")
        elif isinstance(node, (list, tuple)):
            for index, item in enumerate(node):
                visit(item, f"{path}[{index}]")

    visit(getattr(analysis, name), name)


def test_parse_schema_offers_no_recurrence_and_once_separately():
    options = analysis.PARSE_TASK_CARD["properties"]["parse"]["properties"]["recurrence"]["enum"]
    assert {"none", "once"} <= set(options)


def test_build_task_cards_return_independent_copies():
    card = analysis.build_parse_task_card()
    card["properties"]["parse"]["properties"]["subject"]["maxLength"] = 1
    assert analysis.build_parse_task_card() == analysis.PARSE_TASK_CARD
    assert analysis.PARSE_TASK_CARD["properties"]["parse"]["properties"]["subject"]["maxLength"] > 1
    assert analysis.build_check_task_card() == analysis.CHECK_TASK_CARD


# ------------------------------------------------------------------ 精确解析规范化


def test_single_reminder_result_is_complete_and_serializable():
    result = analysis.normalize_parse_result({"parse": _parse()})
    assert result == analysis.ParseResult(
        operation="create", subject="去关火", time_rule="2026-12-18T21:30:00", recurrence="once"
    )
    assert result.needs_clarification is False
    assert result.is_habit is False
    assert result.to_dict() == _parse()
    assert json.loads(json.dumps(result.to_dict())) == _parse()


def test_habit_result_retains_clean_associated_words():
    result = analysis.normalize_parse_result(_parse(
        subject="运动", time_rule="20:00", recurrence="daily",
        associated_words=["锻炼", "撸铁", " 锻炼 ", "C++"],
    ))
    assert result == analysis.ParseResult(
        operation="create", subject="运动", time_rule="20:00", recurrence="daily",
        associated_words=("锻炼", "撸铁", "C++"),
    )
    assert result.is_habit is True


@pytest.mark.parametrize("recurrence", ["", "none"])
def test_ambiguous_time_requests_clarification_without_guessing(recurrence):
    result = analysis.normalize_parse_result(_parse(
        subject="吃药", time_rule="", recurrence=recurrence, clarification="你想让我每天几点提醒你吃药？"
    ))
    assert result.needs_clarification is True
    assert result.time_rule == ""
    assert result.recurrence == ""


@pytest.mark.parametrize("recurrence", ["", "none"])
def test_create_with_absolute_time_does_not_infer_once(recurrence):
    assert analysis.normalize_parse_result(_parse(recurrence=recurrence)) is None


def test_invalid_recurrence_is_not_treated_as_unchanged_on_modify():
    assert analysis.normalize_parse_result(_parse(
        operation="modify", target="reading", subject="", time_rule="21:30", recurrence="monthly"
    )) is None


def test_casual_wish_normalizes_to_no_operation():
    result = analysis.normalize_parse_result(_parse(operation="none"))
    assert result is not None
    assert result.operation == "none"
    assert result.to_dict() == _parse(
        operation="none", target="", subject="", time_rule="", recurrence="",
        associated_words=[], clarification="",
    )


@pytest.mark.parametrize("recurrence", [
    "daily", "weekdays", "weekends", "weekly:0", "weekly:6",
])
def test_all_supported_recurrences_have_checked_clock(recurrence):
    result = analysis.normalize_parse_result(_parse(
        subject="阅读", recurrence=recurrence, time_rule="21:05", associated_words=["读书"]
    ))
    assert result is not None and result.recurrence == recurrence


@pytest.mark.parametrize("field", list(_parse()))
def test_missing_parse_fields_are_rejected(field):
    payload = _parse()
    del payload[field]
    assert analysis.normalize_parse_result(payload) is None


@pytest.mark.parametrize("payload", [
    None, "", "not json", [], [{}, {}], {"parse": []}, True, 3,
])
def test_unusable_parse_payloads_are_rejected(payload):
    assert analysis.normalize_parse_result(payload) is None


@pytest.mark.parametrize("time_rule,recurrence", [
    ("2026-02-30T08:00:00", "once"),
    ("2026-12-18T25:00:00", "once"),
    ("明早八点", "once"),
    ("2026-12-18T08:00:00", "daily"),
    ("25:00", "daily"),
    ("8:00", "daily"),
    ("", "once"),
    ("08:00", "weekly:7"),
    ("2026-12-18T08:00:00", "monthly"),
])
def test_invalid_or_noncanonical_time_is_never_guessed(time_rule, recurrence):
    assert analysis.normalize_parse_result(_parse(time_rule=time_rule, recurrence=recurrence)) is None


@pytest.mark.parametrize("operation", ["modify", "pause", "cancel", "complete"])
def test_management_operations_require_target(operation):
    assert analysis.normalize_parse_result(_parse(
        operation=operation, target="", subject="阅读", time_rule="", recurrence=""
    )) is None
    result = analysis.normalize_parse_result(_parse(
        operation=operation, target="reading", subject="阅读", time_rule="", recurrence=""
    ))
    assert result is not None and result.target == "reading"


@pytest.mark.parametrize("recurrence", ["", "none"])
def test_modify_may_change_time_recurrence_or_words_but_not_nothing(recurrence):
    modified = analysis.normalize_parse_result(_parse(
        operation="modify", target="reading", subject="", time_rule="21:30", recurrence=recurrence
    ))
    assert modified is not None and modified.time_rule == "21:30"
    assert modified.recurrence == ""
    assert modified.to_dict()["recurrence"] == ""
    assert analysis.normalize_parse_result(_parse(
        operation="modify", target="reading", subject="", time_rule="", recurrence=recurrence
    )) is None


def test_new_entrustment_requires_subject():
    assert analysis.normalize_parse_result(_parse(subject="")) is None


def test_json_text_payload_is_supported():
    result = analysis.normalize_parse_result(json.dumps(_parse(), ensure_ascii=False))
    assert result is not None and result.subject == "去关火"


# ------------------------------------------------------------------ 两级核查规范化与处理


def test_completed_and_explicit_skip_are_distinct_from_plan_and_unknown():
    completed = analysis.normalize_check_result(_check())
    skipped = analysis.normalize_check_result(_check(
        "skipped", "用户明确说今天不跑", "今天不跑了"
    ))
    planned = analysis.normalize_check_result(_check(
        "planned", "只有今晚计划，没有完成证据", "今晚打算跑步"
    ))
    unknown = analysis.normalize_check_result(_check("uncertain", "", ""))
    assert [item.status for item in (completed, skipped, planned, unknown)] == [
        "completed", "skipped", "planned", "uncertain"
    ]
    assert analysis.should_skip_reminder(completed) is True
    assert analysis.should_skip_reminder(skipped) is True
    assert analysis.should_skip_reminder(planned) is False
    assert analysis.should_skip_reminder(unknown) is False


@pytest.mark.parametrize("status,expected", [
    ("completed", "skip"), ("skipped", "skip"),
    ("planned", "remind"), ("uncertain", "remind"),
])
def test_check_result_directly_drives_conservative_action(status, expected):
    raw = _check(status)
    if status == "uncertain":
        raw.update(reason="", evidence="")
    assert analysis.check_action(raw) == expected
    assert analysis.should_remind(raw) is (expected == "remind")


@pytest.mark.parametrize("payload", [
    None, "", "bad json", [], [1, 2], True, {"check": {}},
    {"status": "done", "reason": "x", "evidence": "x"},
    _check("completed", "", "我跑完了"),
    _check("completed", "已经跑完", ""),
    _check("planned", "", "今晚打算跑步"),
    _check("planned", "仅计划", ""),
    _check("uncertain", [], ""),
])
def test_invalid_check_results_are_rejected_then_conservatively_remind(payload):
    assert analysis.normalize_check_result(payload) is None
    assert analysis.check_action(payload) == "remind"


@pytest.mark.parametrize("field", ["status", "reason", "evidence"])
def test_missing_check_fields_are_rejected(field):
    payload = _check()
    del payload[field]
    assert analysis.normalize_check_result(payload) is None


# ------------------------------------------------------------------ 提示词契约


def test_parse_prompt_has_real_clock_timezone_targets_and_no_wish_creation():
    system, prompt = analysis.build_parse_prompt(
        "明早六点半叫我起床", now=datetime(2026, 12, 17, 22, 0), timezone_name="Asia/Shanghai",
        known_reminders=[{"id": "reading", "subject": "阅读", "recurrence": "daily",
                          "time_rule": "21:00", "paused": False}],
        rule_ids=[vocab.CREATE_RULE_ID],
    )
    assert "2026-12-17T22:00:00" in prompt
    assert "Asia/Shanghai" in prompt
    assert "id=reading" in prompt
    assert vocab.CREATE_RULE_ID in prompt
    assert "明早六点半叫我起床" in prompt
    for requirement in ("不确定", "绝不猜测", "愿望、感叹、自我计划", "YYYY-MM-DDTHH:MM:SS"):
        assert requirement in system


def test_check_prompt_preserves_bilateral_roles_and_completion_semantics():
    system, prompt = analysis.build_check_prompt("跑步", [
        {"msg_id": 1, "role": "user", "text": "今晚打算跑步"},
        {"msg_id": 2, "role": "assistant", "text": "好，到点我提醒你"},
        {"msg_id": 3, "role": "user", "text": "我已经跑完了"},
        {"msg_id": 4, "role": "system", "text": "不应进入"},
    ], matched_words=["跑步", "跑完"])
    assert "#1 用户：今晚打算跑步" in prompt
    assert "#2 助手：好，到点我提醒你" in prompt
    assert "#3 用户：我已经跑完了" in prompt
    assert "不应进入" not in prompt
    assert "一级字面预检命中词：跑步、跑完" in prompt
    assert "planned" in system and "尚未完成" in system
    assert "助手" in system and "不能替代用户的完成证据" in system


def test_missing_parse_clock_is_explicit_not_read_from_wall_clock():
    _, prompt = analysis.build_parse_prompt("等下提醒我", now=None)
    assert "未提供；不要猜测绝对日期" in prompt


def test_parse_prompt_separates_original_question_and_followup_answer():
    system, prompt = analysis.build_parse_prompt(
        "明天十一点",
        now=datetime(2026, 12, 19, 17, 10, 0),
        timezone_name="Asia/Shanghai",
        pending_question="请问今晚几点提醒你测试比赛？",
        original_text="记得提醒我晚上的测试比赛",
    )
    assert "原始托付（待澄清）：记得提醒我晚上的测试比赛" in prompt
    assert "上一轮待澄清问题：请问今晚几点提醒你测试比赛？" in prompt
    assert "用户本轮补充回答" in prompt
    assert prompt.strip().endswith("明天十一点")
    assert "原始托付" in system and "优先覆盖" in system
