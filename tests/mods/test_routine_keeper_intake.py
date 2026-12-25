"""M5 ``routine_keeper`` · Stage 3 托付受理引擎（全离线、零真实模型）。

口径：
- 固定时钟（``NOW`` = 2026-03-11 周三 09:00），零时钟依赖；
- 零真实网络 / 零真实 LLM / 零真实 embedding；后台 client 与串行队列全部用 Fake 注入；
- 持久化只落 ``tmp_path``，绝不触碰真实 ``memory/`` / ``data/`` / ``modsdata/``。
"""

from __future__ import annotations

import json
from concurrent.futures import Future
from datetime import datetime, timedelta

import pytest
import yaml

from mods.routine_keeper import analysis, intake, schedule, vocab
from mods.routine_keeper.state import PendingClarification, ReminderStore

NOW = datetime(2026, 3, 11, 9, 0)


# ───────────────────────────── 测试替身 ─────────────────────────────


class FakeQueue:
    """宿主串行队列替身：只记录提交，按需在测试线程里执行一次任务。"""

    def __init__(self, *, error: Exception | None = None, reject: bool = False):
        self.submitted: list[tuple[object, str, object]] = []
        self._pending: list[tuple[object, Future]] = []
        self.error = error
        self.reject = reject

    def __call__(self, job, *, priority="normal", timeout=None):
        if self.error is not None:
            raise self.error
        self.submitted.append((job, priority, timeout))
        if self.reject:
            return None
        future: Future = Future()
        self._pending.append((job, future))
        return future

    def run_next(self) -> None:
        job, future = self._pending.pop(0)
        try:
            future.set_result(job())
        except Exception as exc:  # noqa: BLE001 - 交给被测引擎隔离
            future.set_exception(exc)


class FakeClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls: list[tuple[str, str]] = []

    def chat(self, *, system_instruction, history, user_text):
        self.calls.append((system_instruction, user_text))
        if isinstance(self.payload, Exception):
            raise self.payload
        if isinstance(self.payload, str):
            return self.payload
        return json.dumps(self.payload, ensure_ascii=False)


class FakeFactory:
    def __init__(self, payload):
        self.payload = payload
        self.client = FakeClient(payload)
        self.cards: list[tuple[object, object, object]] = []

    def __call__(self, *, json_schema, result_key, tail=""):
        self.cards.append((json_schema, result_key, tail))
        self.client.payload = self.payload
        return self.client


class Clock:
    def __init__(self, moment: datetime = NOW):
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment


def _parse(**changes):
    value = {
        "operation": "create",
        "target": "",
        "subject": "起床",
        "time_rule": "2026-03-12T06:30:00",
        "recurrence": "once",
        "associated_words": [],
        "clarification": "",
    }
    value.update(changes)
    return {"parse": value}


def _build(tmp_path, payload, *, clock=None, queue=None, factory=None, **kwargs):
    store = ReminderStore(tmp_path)
    queue = queue if queue is not None else FakeQueue()
    factory = factory if factory is not None else FakeFactory(payload)
    refreshed: list[str] = []
    engine = intake.Intake(
        store,
        clock=clock if clock is not None else Clock(),
        submit=queue,
        client_factory=factory,
        refresh_rules=refreshed.append,
        timezone_name="Asia/Shanghai",
        **kwargs,
    )
    return engine, store, queue, factory, refreshed


def _turn(engine, queue, text, *, rule_ids=()):
    outcome = engine.receive(text, rule_ids=rule_ids)
    if outcome.status == intake.STATUS_QUEUED and outcome.reason == "submitted":
        queue.run_next()
        return engine.poll()
    return outcome


# ───────────────────────────── 纯函数 ─────────────────────────────


def test_spec_from_fields_converts_every_supported_rule():
    once = intake.spec_from_fields("2026-03-12T06:30:00", "once", now=NOW)
    assert once.ok and once.spec.kind == schedule.KIND_ONCE
    assert once.spec.date.isoformat() == "2026-03-12" and once.spec.clock_text == "06:30"
    for recurrence, kind in (("daily", schedule.KIND_DAILY),
                             ("weekdays", schedule.KIND_WORKDAYS),
                             ("weekends", schedule.KIND_WEEKENDS)):
        result = intake.spec_from_fields("20:00", recurrence, now=NOW)
        assert result.ok and result.spec.kind == kind
    weekly = intake.spec_from_fields("20:00", "weekly:0", now=NOW)
    assert weekly.ok and weekly.spec.weekdays == (1,)
    assert intake.spec_from_fields("20:00", "weekly:6", now=NOW).spec.weekdays == (7,)


@pytest.mark.parametrize("time_rule,recurrence", [
    ("2026-03-12T06:30", "once"),
    ("2026-02-30T06:30:00", "once"),
    ("2026-03-10T06:30:00", "once"),
    ("8:00", "daily"),
    ("25:00", "daily"),
    ("20:00", "weekly:7"),
    ("20:00", "monthly"),
    ("", "once"),
])
def test_spec_from_fields_never_guesses(time_rule, recurrence):
    result = intake.spec_from_fields(time_rule, recurrence, now=NOW)
    assert result.ok is False and result.reason


def test_specs_match_and_reminder_fields_are_deterministic():
    left = intake.spec_from_fields("20:00", "weekly:2", now=NOW).spec
    right = intake.spec_from_fields("20:00", "weekly:2", now=NOW).spec
    other = intake.spec_from_fields("21:00", "weekly:2", now=NOW).spec
    assert intake.specs_match(left, right) and not intake.specs_match(left, other)
    assert intake.specs_match(None, left) is False
    fields = intake.reminder_fields(left, subject="运动", keywords=("跑步",),
                                    start_date="2026-03-11")
    assert fields == {"text": "运动", "date": "2026-03-11", "time": "20:00",
                      "repeat": "weekly", "weekdays": (2,), "keywords": ("跑步",)}
    once_fields = intake.reminder_fields(
        intake.spec_from_fields("2026-03-12T06:30:00", "once", now=NOW).spec, subject="起床")
    assert once_fields["date"] == "2026-03-12" and once_fields["weekdays"] == ()


# ───────────────────────────── 明确托付与随口感叹 ─────────────────────────────


def test_clear_entrustment_is_queued_then_created(tmp_path):
    engine, store, queue, factory, refreshed = _build(tmp_path, _parse())
    queued = engine.receive("明早六点半叫我起床", rule_ids=[vocab.CREATE_RULE_ID])
    assert queued.status == intake.STATUS_QUEUED and queued.feedback == ""
    assert queue.submitted[0][1] == "high"
    assert engine.poll() is None  # 未完成前绝不阻塞、绝不落地
    assert store.list() == ()

    queue.run_next()
    outcome = engine.poll()
    assert outcome.status == intake.STATUS_CREATED
    item = outcome.reminder
    assert (item.text, item.date, item.time, item.repeat) == ("起床", "2026-03-12", "06:30", "once")
    assert item.keywords == () and item.active
    assert outcome.feedback == "已记下提醒：起床（单次 2026-03-12 06:30）"
    assert refreshed == [item.id]
    assert store.pending is None
    assert ReminderStore(tmp_path).get(item.id) == item
    assert factory.cards[0][1] == analysis.PARSE_RESULT_KEY
    assert factory.client.calls and "明早六点半叫我起床" in factory.client.calls[0][1]


@pytest.mark.parametrize("second_subject", ["提交项目周报", "提交项目周报表"])
def test_same_anchor_reuses_active_card_after_restart(tmp_path, second_subject):
    hits = [vocab.CREATE_RULE_ID]
    engine, _, queue, _, _ = _build(tmp_path, _parse(subject="提交项目周报"))
    first = _turn(engine, queue, "明早六点半提醒我提交项目周报", rule_ids=hits)
    assert first.status == intake.STATUS_CREATED

    engine, store, queue, _, _ = _build(tmp_path, _parse(subject=second_subject))
    second = _turn(engine, queue, f"明早六点半提醒我{second_subject}", rule_ids=hits)
    assert second.status in (intake.STATUS_UPDATED, intake.STATUS_IGNORED)
    item, = store.list(include_archived=True)
    assert item.active and item.id == first.reminder.id
    assert (item.date, item.time) == ("2026-03-12", "06:30")
    raw = yaml.safe_load((tmp_path / "reminders.yaml").read_text(encoding="utf-8"))
    assert set(raw) == {"next_id", "reminders", "pending"}
    assert raw["next_id"] == 2 and raw["pending"] is None
    row, = raw["reminders"]
    assert set(row) == {
        "id", "text", "date", "time", "repeat", "weekdays", "keywords", "paused",
        "archived", "last_handled", "last_result", "ignored_count",
    }
    assert row["id"] == item.id and row["repeat"] == "once"


def test_repeated_daily_request_keeps_id_across_days(tmp_path):
    clock = Clock()
    engine, store, queue, _, _ = _build(
        tmp_path, _parse(subject="背单词", time_rule="20:00", recurrence="daily"), clock=clock)
    text = "每天晚上八点提醒我背单词"
    first = _turn(engine, queue, text, rule_ids=[vocab.CREATE_RULE_ID])
    assert first.status == intake.STATUS_CREATED
    clock.moment += timedelta(days=1)
    second = _turn(engine, queue, text, rule_ids=[vocab.CREATE_RULE_ID])
    assert second.status in (intake.STATUS_UPDATED, intake.STATUS_IGNORED)
    item, = store.list(include_archived=True)
    assert (item.id, item.repeat, item.time) == (first.reminder.id, "daily", "20:00")
    assert item.active and "背单词" in item.keywords


@pytest.mark.parametrize("manual_first", [True, False])
def test_manual_and_parsed_requests_share_one_card(tmp_path, manual_first):
    engine, _, queue, _, _ = _build(tmp_path, _parse())

    def manual():
        return engine.manual_add("起床", time_rule="2026-03-12T06:30:00")

    def parsed():
        return _turn(engine, queue, "明早六点半叫我起床", rule_ids=[vocab.CREATE_RULE_ID])

    create, repeat = (manual, parsed) if manual_first else (parsed, manual)
    first = create()
    assert first.status == intake.STATUS_CREATED
    assert repeat().status in (intake.STATUS_UPDATED, intake.STATUS_IGNORED)
    item, = ReminderStore(tmp_path).list(include_archived=True)
    assert item.active and item.id == first.reminder.id


def test_different_subject_or_anchor_creates_distinct_cards(tmp_path):
    engine, store, queue, _, _ = _build(tmp_path, _parse())
    first = _turn(engine, queue, "明早六点半叫我起床", rule_ids=[vocab.CREATE_RULE_ID])
    assert first.status == intake.STATUS_CREATED
    for subject, anchor in [("喝水", "2026-03-12T06:30:00"), ("起床", "2026-03-12T07:30:00"),
                            ("起床", "2026-03-13T06:30:00")]:
        assert engine.manual_add(subject, time_rule=anchor).status == intake.STATUS_CREATED
    assert len({item.id for item in store.list()}) == 4
    assert store.get(first.reminder.id) == first.reminder


def test_casual_wish_never_reaches_the_queue(tmp_path):
    engine, store, queue, _, refreshed = _build(tmp_path, _parse())
    outcome = engine.receive("以后真得早起背单词了")
    assert outcome.status == intake.STATUS_IGNORED and outcome.reason == "no_intent"
    assert queue.submitted == [] and store.list() == () and refreshed == []
    assert engine.receive("  ") .status == intake.STATUS_IGNORED
    assert engine.receive(None).status == intake.STATUS_IGNORED


def test_model_reported_non_entrustment_is_ignored(tmp_path):
    engine, store, queue, _, _ = _build(
        tmp_path, _parse(operation="none", subject="", time_rule="", recurrence=""))
    outcome = _turn(engine, queue, "提醒我这个词挺常用", rule_ids=[vocab.CREATE_RULE_ID])
    assert outcome.status == intake.STATUS_IGNORED
    assert store.list() == () and store.pending is None


def test_habit_words_are_merged_persisted_and_refreshed(tmp_path):
    engine, store, queue, _, refreshed = _build(tmp_path, _parse(
        subject="背单词", time_rule="20:00", recurrence="daily",
        associated_words=["复习单词", " 复习单词 ", "默写"]))
    outcome = _turn(engine, queue, "每天晚上八点提醒我背单词", rule_ids=[vocab.CREATE_RULE_ID])
    assert outcome.status == intake.STATUS_CREATED
    item = outcome.reminder
    assert item.repeat == "daily" and item.time == "20:00" and item.recurring
    assert item.keywords[0] == "背单词"
    for expected in ("英语单词", "单词", "复习单词", "默写"):
        assert expected in item.keywords
    assert len(set(item.keywords)) == len(item.keywords)
    assert refreshed == [item.id]
    assert ReminderStore(tmp_path).get(item.id).keywords == item.keywords


def test_weekly_and_workday_habits_land_on_the_right_weekdays(tmp_path):
    engine, store, queue, _, _ = _build(tmp_path, _parse(
        subject="运动", time_rule="19:30", recurrence="weekly:0", associated_words=["跑步"]))
    outcome = _turn(engine, queue, "每周一晚上七点半督促我运动", rule_ids=[vocab.CREATE_RULE_ID])
    assert outcome.status == intake.STATUS_CREATED
    assert outcome.reminder.repeat == "weekly" and outcome.reminder.weekdays == (0,)

    engine, store, queue, _, _ = _build(tmp_path, _parse(
        subject="写周报", time_rule="18:00", recurrence="weekdays"))
    outcome = _turn(engine, queue, "工作日下午六点提醒我写周报", rule_ids=[vocab.CREATE_RULE_ID])
    assert outcome.status == intake.STATUS_CREATED and outcome.reminder.repeat == "workday"


# ───────────────────────────── 时间歧义与追问顺延 ─────────────────────────────


def test_ambiguous_time_asks_instead_of_trusting_the_model(tmp_path):
    engine, store, queue, _, refreshed = _build(tmp_path, _parse(
        subject="喝水", time_rule="2026-03-11T15:00:00", recurrence="once"))
    outcome = _turn(engine, queue, "三点提醒我喝水", rule_ids=[vocab.CREATE_RULE_ID])
    assert outcome.status == intake.STATUS_ASK and outcome.pending is True
    assert outcome.reason == schedule.ASK_AMBIGUOUS_TIME
    assert "上午还是下午" in outcome.feedback
    assert store.list() == () and refreshed == []
    pending = store.pending
    assert pending is not None and pending.text == "三点提醒我喝水"
    assert pending.created_at == "2026-03-11T09:00:00"
    assert ReminderStore(tmp_path).pending == pending


def test_model_time_conflicting_with_the_text_asks(tmp_path):
    engine, store, queue, _, _ = _build(tmp_path, _parse(
        subject="起床", time_rule="2026-03-12T07:30:00", recurrence="once"))
    outcome = _turn(engine, queue, "明早六点半叫我起床", rule_ids=[vocab.CREATE_RULE_ID])
    assert outcome.status == intake.STATUS_ASK and outcome.reason == "time_conflict"
    assert store.list() == () and store.pending is not None


def test_missing_time_asks_with_the_model_question(tmp_path):
    engine, store, queue, _, _ = _build(tmp_path, _parse(
        subject="喝水", time_rule="", recurrence="",
        clarification="想让我几点提醒你喝水？"))
    outcome = _turn(engine, queue, "提醒我明天喝水", rule_ids=[vocab.CREATE_RULE_ID])
    assert outcome.status == intake.STATUS_ASK
    assert outcome.question == "想让我几点提醒你喝水？"
    assert store.list() == () and store.pending is not None


def test_pending_survives_interruption_and_restart_until_valid_answer(tmp_path):
    clock = Clock()
    engine, store, queue, factory, _ = _build(
        tmp_path, _parse(subject="喝水", time_rule="", recurrence="none", clarification="几点喝水？"),
        clock=clock, clarification_minutes=1440)
    hits = [vocab.CREATE_RULE_ID]
    first = _turn(engine, queue, "提醒我明天喝水", rule_ids=hits)
    assert first.status == intake.STATUS_ASK
    pending = store.pending
    assert pending is not None and pending.question == "几点喝水？"
    raw = yaml.safe_load(store.path.read_text(encoding="utf-8"))
    assert set(raw["pending"]) == {"text", "question", "created_at", "reminder_id"}

    clock.moment += timedelta(minutes=5)
    factory.payload = _parse(subject="喝水", time_rule="", recurrence="none", clarification="哪一天？")
    unclear = _turn(engine, queue, "还没想好")
    assert unclear.question in ("", pending.question)
    assert store.pending == pending and store.list() == ()

    factory.payload = _parse()
    unrelated = _turn(engine, queue, "明早六点半叫我起床", rule_ids=hits)
    assert unrelated.status != intake.STATUS_CREATED
    assert store.pending == pending and store.list() == ()
    manual = engine.manual_add("关火", time_rule="2026-03-11T18:03:00")
    assert manual.status != intake.STATUS_CREATED
    assert store.pending == pending and store.list() == ()

    clock.moment = datetime(2026, 3, 12, 1, 0)
    engine, store, queue, _, _ = _build(
        tmp_path, _parse(subject="喝水"), clock=clock, clarification_minutes=1440)
    assert engine.pending() == pending and store.list() == ()
    answer = _turn(engine, queue, "早上六点半")
    assert answer.status == intake.STATUS_CREATED
    saved = ReminderStore(tmp_path)
    assert saved.pending is None
    item, = saved.list(include_archived=True)
    assert (item.text, item.date, item.time) == ("喝水", "2026-03-12", "06:30")


def test_followup_answer_reuses_the_original_time_anchor(tmp_path):
    clock = Clock()
    engine, store, queue, factory, _ = _build(
        tmp_path, _parse(subject="喝水", time_rule="2026-03-12T09:00:00", recurrence="once"),
        clock=clock, clarification_minutes=1440)
    first = _turn(engine, queue, "提醒我明天喝水", rule_ids=[vocab.CREATE_RULE_ID])
    assert first.status == intake.STATUS_ASK and store.list() == ()

    # 补充回答不带规则命中；真实时钟已跨到第二天，锚点仍取原始托付时刻。
    clock.moment = datetime(2026, 3, 12, 1, 0)
    factory.payload = _parse(subject="喝水", time_rule="2026-03-12T06:30:00", recurrence="once")
    outcome = _turn(engine, queue, "早上六点半")
    assert outcome.status == intake.STATUS_CREATED
    assert (outcome.reminder.date, outcome.reminder.time) == ("2026-03-12", "06:30")
    assert store.pending is None
    assert "提醒我明天喝水" in factory.client.calls[-1][1]


def test_followup_answer_alone_can_carry_the_anchor(tmp_path):
    engine, store, queue, factory, _ = _build(
        tmp_path, _parse(subject="喝水", time_rule="", recurrence="", clarification="几点？"),
        clarification_minutes=1440)
    assert _turn(engine, queue, "提醒我喝水", rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_ASK
    factory.payload = _parse(subject="喝水", time_rule="2026-03-12T06:30:00", recurrence="once")
    outcome = _turn(engine, queue, "明天早上六点半")
    assert outcome.status == intake.STATUS_CREATED
    assert outcome.reminder.date == "2026-03-12"


def test_followup_candidates_that_disagree_ask_again(tmp_path):
    engine, store, _, _, _ = _build(tmp_path, _parse(
        subject="喝水", time_rule="2026-03-12T21:00:00", recurrence="once"))
    request = intake.ParseRequest(
        text="明天晚上八点提醒我喝水\n晚上九点",
        original="明天晚上八点提醒我喝水",
        anchor=NOW,
        followup=True,
    )
    outcome = engine.apply(_parse(subject="喝水", time_rule="2026-03-12T21:00:00"), request)
    assert outcome.status == intake.STATUS_ASK and outcome.reason == "time_conflict"
    assert store.list() == () and store.pending is not None


def test_expired_pending_is_dropped_and_no_longer_merges(tmp_path):
    clock = Clock()
    engine, store, queue, _, _ = _build(
        tmp_path, _parse(subject="喝水", time_rule="", recurrence="", clarification="几点？"),
        clock=clock, clarification_minutes=15)
    assert _turn(engine, queue, "提醒我喝水", rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_ASK
    clock.moment = NOW + timedelta(minutes=16)
    outcome = engine.receive("早上六点半")
    assert outcome.status == intake.STATUS_IGNORED
    assert store.pending is None and len(queue.submitted) == 1


def test_new_request_can_create_immediately_after_pending_expires(tmp_path):
    clock = Clock()
    engine, store, queue, factory, _ = _build(
        tmp_path, _parse(subject="喝水", time_rule="", recurrence="none", clarification="几点？"),
        clock=clock, clarification_minutes=15)
    hits = [vocab.CREATE_RULE_ID]
    assert _turn(engine, queue, "提醒我喝水", rule_ids=hits).status == intake.STATUS_ASK
    clock.moment += timedelta(minutes=16)
    factory.payload = _parse()
    created = _turn(engine, queue, "明早六点半叫我起床", rule_ids=hits)
    assert created.status == intake.STATUS_CREATED and created.reminder.text == "起床"
    assert store.pending is None and store.list() == (created.reminder,)


def test_unparsable_payload_asks_without_creating(tmp_path):
    engine, store, queue, _, _ = _build(tmp_path, "not json")
    outcome = _turn(engine, queue, "明早六点半叫我起床", rule_ids=[vocab.CREATE_RULE_ID])
    assert outcome.status == intake.STATUS_ASK and outcome.reason == "unparsable"
    assert store.list() == () and store.pending is not None


# ───────────────────────────── 变更管理 ─────────────────────────────


def test_modify_time_and_words_of_an_existing_habit(tmp_path):
    engine, store, queue, _, refreshed = _build(tmp_path, _parse(
        operation="modify", target="运动", subject="", time_rule="21:00", recurrence="",
        associated_words=["夜跑"]))
    item = store.add(text="运动", date="2026-03-11", time="20:00", repeat="daily",
                     keywords=("跑步",))
    outcome = _turn(engine, queue, "把运动提醒改到晚上九点", rule_ids=[vocab.MODIFY_RULE_ID])
    assert outcome.status == intake.STATUS_UPDATED
    updated = outcome.reminder
    assert updated.id == item.id and updated.time == "21:00" and updated.repeat == "daily"
    assert "夜跑" in updated.keywords and "跑步" in updated.keywords
    assert refreshed == [item.id]
    assert ReminderStore(tmp_path).get(item.id).keywords == updated.keywords


def test_ambiguous_modify_time_asks_and_keeps_the_reminder(tmp_path):
    engine, store, queue, _, refreshed = _build(tmp_path, _parse(
        operation="modify", target="运动", subject="", time_rule="09:00", recurrence=""))
    item = store.add(text="运动", date="2026-03-11", time="20:00", repeat="daily")
    outcome = _turn(engine, queue, "把提醒改到九点", rule_ids=[vocab.MODIFY_RULE_ID])
    assert outcome.status == intake.STATUS_ASK
    assert store.get(item.id) == item and refreshed == []
    assert store.pending is not None and store.pending.reminder_id == item.id


def test_modify_can_switch_the_recurrence(tmp_path):
    engine, store, queue, _, _ = _build(tmp_path, _parse(
        operation="modify", target="运动", subject="", time_rule="20:00", recurrence="weekly:2"))
    item = store.add(text="运动", date="2026-03-11", time="20:00", repeat="daily")
    outcome = _turn(engine, queue, "把运动改成每周三晚上八点", rule_ids=[vocab.MODIFY_RULE_ID])
    assert outcome.status == intake.STATUS_UPDATED
    assert outcome.reminder.repeat == "weekly" and outcome.reminder.weekdays == (2,)
    assert outcome.reminder.time == "20:00" and outcome.reminder.id == item.id


def test_pause_resume_cancel_and_complete_are_deterministic(tmp_path):
    engine, store, queue, _, refreshed = _build(tmp_path, _parse(
        operation="pause", target="运动", subject="", time_rule="", recurrence=""))
    item = store.add(text="运动", date="2026-03-11", time="20:00", repeat="daily")
    paused = _turn(engine, queue, "暂停运动提醒", rule_ids=[vocab.PAUSE_RULE_ID])
    assert paused.status == intake.STATUS_PAUSED and paused.reminder.paused is True
    assert store.get(item.id).paused is True

    resumed = engine.manage("resume", item.id)
    assert resumed.status == intake.STATUS_RESUMED and resumed.reminder.active is True

    once = store.add(text="关火", date="2026-03-11", time="18:00")
    done = engine.manage("complete", once.id)
    assert done.status == intake.STATUS_COMPLETED and done.reminder.archived is True

    cancelled = engine.manage("cancel", item.id)
    assert cancelled.status == intake.STATUS_CANCELLED
    assert store.get(item.id) is None
    assert refreshed[-2:] == [once.id, item.id]


def test_ambiguous_or_missing_target_asks_instead_of_guessing(tmp_path):
    engine, store, queue, _, _ = _build(tmp_path, _parse(
        operation="cancel", target="运动", subject="", time_rule="", recurrence=""))
    store.add(text="运动", date="2026-03-11", time="20:00", repeat="daily")
    store.add(text="运动", date="2026-03-12", time="21:00")
    outcome = _turn(engine, queue, "取消运动提醒", rule_ids=[vocab.CANCEL_RULE_ID])
    assert outcome.status == intake.STATUS_ASK and outcome.reason == "target_ambiguous"
    assert len(store.list()) == 2
    assert engine.manage("cancel", "不存在").status == intake.STATUS_REJECTED
    assert engine.manage("explode", "运动").status == intake.STATUS_REJECTED


def test_management_rule_hit_starts_a_fresh_request(tmp_path):
    engine, store, queue, factory, _ = _build(
        tmp_path, _parse(subject="喝水", time_rule="", recurrence="", clarification="几点？"),
        clarification_minutes=1440)
    assert _turn(engine, queue, "提醒我喝水", rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_ASK
    item = store.add(text="运动", date="2026-03-11", time="20:00", repeat="daily")
    factory.payload = _parse(operation="pause", target="运动", subject="", time_rule="",
                             recurrence="")
    outcome = _turn(engine, queue, "暂停运动提醒", rule_ids=[vocab.PAUSE_RULE_ID])
    assert outcome.status == intake.STATUS_PAUSED and store.get(item.id).paused is True
    assert "提醒我喝水" not in factory.client.calls[-1][1]  # 追问原文未混入新请求


# ───────────────────────────── 队列不可用与异常隔离 ─────────────────────────────


def test_queue_unavailable_never_creates_a_reminder(tmp_path):
    text, hits = "明早六点半叫我起床", [vocab.CREATE_RULE_ID]

    store = ReminderStore(tmp_path)
    engine = intake.Intake(store, clock=Clock(), submit=None,
                           client_factory=FakeFactory(_parse()))
    outcome = engine.receive(text, rule_ids=hits)
    assert outcome.status == intake.STATUS_UNAVAILABLE and outcome.feedback == ""
    assert store.list() == () and engine.busy is False

    store = ReminderStore(tmp_path)
    engine = intake.Intake(store, clock=Clock(), submit=FakeQueue(reject=True),
                           client_factory=FakeFactory(_parse()))
    assert engine.receive(text, rule_ids=hits).status == intake.STATUS_UNAVAILABLE
    assert store.list() == ()

    store = ReminderStore(tmp_path)
    engine = intake.Intake(store, clock=Clock(),
                           submit=FakeQueue(error=RuntimeError("queue down")),
                           client_factory=FakeFactory(_parse()))
    assert engine.receive(text, rule_ids=hits).status == intake.STATUS_UNAVAILABLE
    assert store.list() == ()

    store = ReminderStore(tmp_path)
    engine = intake.Intake(store, clock=Clock(), submit=FakeQueue(), client_factory=None)
    assert engine.receive(text, rule_ids=hits).status == intake.STATUS_UNAVAILABLE
    assert store.list() == ()


def test_background_client_failure_is_isolated(tmp_path):
    engine, store, queue, factory, _ = _build(tmp_path, _parse())
    factory.payload = RuntimeError("agy down")
    outcome = _turn(engine, queue, "明早六点半叫我起床", rule_ids=[vocab.CREATE_RULE_ID])
    assert outcome.status == intake.STATUS_FAILED and outcome.reason == "parse_failed"
    assert store.list() == () and engine.busy is False

    engine, store, queue, factory, _ = _build(tmp_path, None)
    outcome = _turn(engine, queue, "明早六点半叫我起床", rule_ids=[vocab.CREATE_RULE_ID])
    assert outcome.status == intake.STATUS_ASK and outcome.reason == "unparsable"
    assert store.list() == ()


def test_store_failure_is_isolated_and_rule_refresh_failure_is_isolated(tmp_path):
    def broken_refresh(_reminder_id):
        raise RuntimeError("rule bus down")

    engine, store, queue, _, _ = _build(tmp_path, _parse())
    engine._refresh_rules = broken_refresh
    outcome = _turn(engine, queue, "明早六点半叫我起床", rule_ids=[vocab.CREATE_RULE_ID])
    assert outcome.status == intake.STATUS_CREATED

    class BrokenStore:
        pending = None

        def list(self):
            return ()

        def add(self, **fields):
            raise ValueError("reminders.yaml 格式无效")

        def set_pending(self, pending):
            return None

    queue = FakeQueue()
    engine = intake.Intake(BrokenStore(), clock=Clock(), submit=queue,
                           client_factory=FakeFactory(_parse()))
    assert engine.receive("明早六点半叫我起床",
                          rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_QUEUED
    queue.run_next()
    outcome = engine.poll()
    assert outcome is not None and outcome.status == intake.STATUS_FAILED
    assert outcome.reason == "store_failed"


def test_only_one_parse_is_in_flight_and_poll_never_blocks(tmp_path):
    engine, store, queue, _, _ = _build(tmp_path, _parse())
    first = engine.receive("明早六点半叫我起床", rule_ids=[vocab.CREATE_RULE_ID])
    assert first.status == intake.STATUS_QUEUED and engine.busy is True
    second = engine.receive("每天晚上八点提醒我背单词", rule_ids=[vocab.CREATE_RULE_ID])
    assert second.status == intake.STATUS_QUEUED and second.reason == "busy"
    assert len(queue.submitted) == 1
    assert engine.poll() is None
    queue.run_next()
    assert engine.poll().status == intake.STATUS_CREATED
    assert engine.poll() is None and engine.busy is False


def test_stalled_parse_is_dropped_after_the_timeout(tmp_path):
    clock = Clock()
    engine, store, queue, _, _ = _build(tmp_path, _parse(), clock=clock,
                                        parse_timeout_seconds=30.0)
    assert engine.receive("明早六点半叫我起床",
                          rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_QUEUED
    clock.moment = NOW + timedelta(seconds=31)
    outcome = engine.poll()
    assert outcome is not None and outcome.status == intake.STATUS_FAILED
    assert outcome.reason == "parse_timeout" and engine.busy is False
    assert store.list() == ()


# ───────────────────────────── 确定性手动建卡 ─────────────────────────────


def test_manual_add_is_deterministic_and_reuses_the_same_path(tmp_path):
    engine, store, _, _, refreshed = _build(tmp_path, _parse())
    once = engine.manual_add("关火", time_rule="2026-03-11T18:03:00")
    assert once.status == intake.STATUS_CREATED
    assert (once.reminder.date, once.reminder.time, once.reminder.repeat) == (
        "2026-03-11", "18:03", "once")
    habit = engine.manual_add("运动", time_rule="20:00", recurrence="weekly:0",
                              keywords=["夜跑"])
    assert habit.status == intake.STATUS_CREATED
    assert habit.reminder.repeat == "weekly" and habit.reminder.weekdays == (0,)
    assert "夜跑" in habit.reminder.keywords and "跑步" in habit.reminder.keywords
    assert refreshed == [once.reminder.id, habit.reminder.id]

    rejected = engine.manual_add("关火", time_rule="2026-03-10T18:03:00")
    assert rejected.status == intake.STATUS_REJECTED and rejected.reason == schedule.ASK_EXPIRED
    assert engine.manual_add("  ", time_rule="20:00").status == intake.STATUS_REJECTED
    assert len(store.list()) == 2


def test_stale_followup_receipt_keeps_the_newer_question(tmp_path):
    """迟到的补答回执不得结清已被更新的追问（仅有效补答或同一目标才结清）。"""
    engine, store, queue, _, _ = _build(
        tmp_path, _parse(subject="喝水", time_rule="", recurrence="none", clarification="几点喝水？"))
    assert _turn(engine, queue, "提醒我喝水",
                 rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_ASK
    item = store.add(text="运动", date="2026-03-11", time="20:00", repeat="daily")
    newer = PendingClarification(text="提醒我喝水", question="哪一天喝水？",
                                 created_at="2026-03-11T08:55:00")
    store.set_pending(newer)

    stale = intake.ParseRequest(text="提醒我喝水\n早上六点半", original="提醒我喝水",
                                anchor=NOW, followup=True)
    paused = engine.apply(_parse(operation="pause", target="运动", subject="", time_rule="",
                                 recurrence=""), stale)
    assert paused.status == intake.STATUS_PAUSED
    assert store.get(item.id).paused is True
    assert store.pending == newer
    assert len(store.list()) == 1 and store.list()[0].id == item.id


@pytest.mark.parametrize("answer", ["十一点", "11点呀"])
def test_followup_reuses_evening_and_question_date_anchor(tmp_path, answer):
    """复现真实故障：原话带“晚上”、追问带“今晚”，用户只回“十一点”或“11点呀”。"""
    clock = Clock(datetime(2026, 12, 19, 7, 23, 11))
    engine, store, queue, factory, _ = _build(
        tmp_path,
        _parse(subject="曼城比赛", time_rule="", recurrence="none",
               clarification="请问今晚几点提醒你曼城比赛？"),
        clock=clock,
    )
    first = _turn(engine, queue, "记得提醒我晚上的曼城比赛", rule_ids=[vocab.CREATE_RULE_ID])
    assert first.status == intake.STATUS_ASK and store.pending is not None

    clock.moment = datetime(2026, 12, 19, 7, 25, 22)
    factory.payload = _parse(subject="曼城比赛", time_rule="2026-12-19T23:00:00", recurrence="once")
    outcome = _turn(engine, queue, answer)
    assert outcome.status == intake.STATUS_CREATED
    assert (outcome.reminder.text, outcome.reminder.date, outcome.reminder.time) == (
        "曼城比赛", "2026-12-19", "23:00")
    assert store.pending is None
    assert "请问今晚几点提醒你曼城比赛？" in factory.client.calls[-1][1]


@pytest.mark.parametrize("answer,expected_date,expected_time", [
    ("上午11点", "2026-12-19", "11:00"),
    ("明晚十一点", "2026-12-20", "23:00"),
    ("明天上午十一点", "2026-12-20", "11:00"),
    ("11:00", "2026-12-19", "11:00"),
])
def test_followup_context_hints_never_override_explicit_answer_fields(
    tmp_path, answer, expected_date, expected_time
):
    clock = Clock(datetime(2026, 12, 19, 7, 23, 11))
    engine, store, queue, factory, _ = _build(
        tmp_path,
        _parse(subject="曼城比赛", time_rule="", recurrence="none",
               clarification="请问今晚几点提醒你曼城比赛？"),
        clock=clock,
    )
    assert _turn(engine, queue, "记得提醒我晚上的曼城比赛",
                 rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_ASK

    factory.payload = _parse(
        subject="曼城比赛",
        time_rule=f"{expected_date}T{expected_time}:00",
        recurrence="once",
    )
    outcome = _turn(engine, queue, answer)
    assert outcome.status == intake.STATUS_CREATED
    assert (outcome.reminder.date, outcome.reminder.time) == (expected_date, expected_time)


def test_followup_without_date_hint_defaults_today_if_future_and_asks_if_passed(tmp_path):
    """选项 A：明确时段+钟点缺日期词时，当天未过默认今天；当天已过绝不滚明天，追问哪一天。"""
    clock = Clock(datetime(2026, 12, 19, 7, 23, 11))
    engine, store, queue, factory, _ = _build(
        tmp_path,
        _parse(subject="曼城比赛", time_rule="", recurrence="none", clarification="几点？"),
        clock=clock,
    )
    assert _turn(engine, queue, "记得提醒我晚上的曼城比赛",
                 rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_ASK

    factory.payload = _parse(subject="曼城比赛", time_rule="2026-12-19T23:00:00", recurrence="once")
    outcome = _turn(engine, queue, "十一点")
    assert outcome.status == intake.STATUS_CREATED
    assert (outcome.reminder.date, outcome.reminder.time) == ("2026-12-19", "23:00")

    # 当天已过时刻（09:30 说早上八点）绝不擅自滚明天，必须追问哪一天并透出原因。
    clock2 = Clock(datetime(2026, 12, 19, 9, 30, 0))
    engine2, store2, queue2, factory2, _ = _build(
        tmp_path / "passed",
        _parse(subject="曼城比赛", time_rule="", recurrence="none", clarification="几点？"),
        clock=clock2,
    )
    assert _turn(engine2, queue2, "记得提醒我早上的曼城比赛",
                 rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_ASK
    factory2.payload = _parse(subject="曼城比赛", time_rule="2026-12-20T08:00:00", recurrence="once")
    outcome2 = _turn(engine2, queue2, "八点")
    assert outcome2.status == intake.STATUS_ASK
    assert outcome2.reason == schedule.ASK_MISSING_ANCHOR
    assert outcome2.question == "几点？"
    assert "哪一天" in outcome2.feedback and store2.list() == ()


def test_bare_clock_then_evening_or_passed_morning_followup_via_fast_path(tmp_path):
    """复现真实对话：20:42 说“十一点记得提醒我看球赛呀”→“晚上呀”0ms 落今晚 23:00；→“上午呀”0ms 追问哪天→“明天”落明早 11:00。"""
    from types import SimpleNamespace
    from app.host_turn import HostTurnOutcome
    from mods.routine_keeper.runtime import Runtime

    class FakeHostTurn:
        def __init__(self):
            self.pushes = []

        def request_proactive(self, brief, *, scene):
            future = Future()
            future.set_result(HostTurnOutcome("ok"))
            self.pushes.append((scene, brief))
            return future

    # 子例 1: 20:42 “十一点记得提醒我看球赛呀” -> “晚上呀” -> 0ms 落今晚 23:00
    clock = Clock(datetime(2026, 12, 19, 20, 42, 11))
    queue = FakeQueue()
    factory = FakeFactory(_parse(subject="看球赛", time_rule="2026-12-19T23:00:00", recurrence="once"))
    ht = FakeHostTurn()
    rt = Runtime(tmp_path / "eve", clock=clock, submit=queue, factory=factory, host_turn=ht)

    t1 = SimpleNamespace(text="十一点记得提醒我看球赛呀", msg_ids=(1,), now=int(clock.moment.timestamp()))
    rt.on_turn_start(t1, rule_ids=(vocab.CREATE_RULE_ID,))
    b1 = rt.dynamic_blocks(t1)
    assert b1 and "上午还是晚上" in b1[0]
    rt.on_turn_end(t1, "顺口再确认一下，是上午还是晚上十一点呀？")
    queue.run_next()
    rt.tick()
    assert rt.store.pending is not None and ht.pushes == []

    clock.moment += timedelta(seconds=29)
    t2 = SimpleNamespace(text="晚上呀", msg_ids=(2,), now=int(clock.moment.timestamp()))
    rt.on_turn_start(t2)
    b2 = rt.dynamic_blocks(t2)
    assert b2 and "已记下提醒：看球赛" in b2[0] and "2026-12-19 23:00" in b2[0]
    rt.on_turn_end(t2, "好，今晚十一点喊你看球赛～")
    rt.tick()
    item, = rt.store.list()
    assert (item.text, item.date, item.time) == ("看球赛", "2026-12-19", "23:00")
    assert rt.store.pending is None and ht.pushes == [] and len(queue.submitted) == 1

    # 子例 2: 20:42 “十一点记得提醒我看球赛呀” -> “上午呀”(今天已过) -> 0ms 精化追问哪天 -> “明天” -> 0ms 落明早 11:00
    clock2 = Clock(datetime(2026, 12, 19, 20, 42, 11))
    queue2 = FakeQueue()
    factory2 = FakeFactory(_parse(subject="看球赛", time_rule="2026-12-19T23:00:00", recurrence="once"))
    ht2 = FakeHostTurn()
    rt2 = Runtime(tmp_path / "am", clock=clock2, submit=queue2, factory=factory2, host_turn=ht2)

    t1b = SimpleNamespace(text="十一点记得提醒我看球赛呀", msg_ids=(1,), now=int(clock2.moment.timestamp()))
    rt2.on_turn_start(t1b, rule_ids=(vocab.CREATE_RULE_ID,))
    rt2.dynamic_blocks(t1b)
    rt2.on_turn_end(t1b, "上午还是晚上十一点呀？")
    queue2.run_next()
    rt2.tick()

    clock2.moment += timedelta(seconds=29)
    t2b = SimpleNamespace(text="上午呀", msg_ids=(2,), now=int(clock2.moment.timestamp()))
    rt2.on_turn_start(t2b)
    b2b = rt2.dynamic_blocks(t2b)
    assert b2b and "已经过了" in b2b[0] and "哪一天" in b2b[0]
    assert rt2.store.list() == () and rt2.store.pending is not None
    rt2.on_turn_end(t2b, "今天上午十一点已经过了，想改到哪天呀？")

    clock2.moment += timedelta(seconds=10)
    t3b = SimpleNamespace(text="明天", msg_ids=(3,), now=int(clock2.moment.timestamp()))
    rt2.on_turn_start(t3b)
    b3b = rt2.dynamic_blocks(t3b)
    assert b3b and "已记下提醒：看球赛" in b3b[0] and "2026-12-20 11:00" in b3b[0]
    item2, = rt2.store.list()
    assert (item2.text, item2.date, item2.time) == ("看球赛", "2026-12-20", "11:00")
    assert rt2.store.pending is None and len(queue2.submitted) == 1


def test_followup_with_create_rule_hit_for_same_subject_still_creates(tmp_path):
    clock = Clock(datetime(2026, 12, 19, 7, 23, 11))
    engine, store, queue, factory, _ = _build(
        tmp_path,
        _parse(subject="曼城比赛", time_rule="", recurrence="none",
               clarification="请问今晚几点提醒你曼城比赛？"),
        clock=clock,
    )
    assert _turn(engine, queue, "记得提醒我晚上的曼城比赛",
                 rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_ASK

    factory.payload = _parse(subject="曼城比赛", time_rule="2026-12-19T23:00:00", recurrence="once")
    outcome = _turn(engine, queue, "记得提醒我今晚十一点", rule_ids=[vocab.CREATE_RULE_ID])
    assert outcome.status == intake.STATUS_CREATED
    assert (outcome.reminder.date, outcome.reminder.time) == ("2026-12-19", "23:00")


def test_runtime_dedups_repeated_clarification_push_and_reports_expiry(tmp_path):
    from types import SimpleNamespace
    from app.host_turn import HostTurnOutcome
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 7, 23, 11))
    queue = FakeQueue()
    payload = _parse(subject="曼城比赛", time_rule="", recurrence="none",
                     clarification="请问今晚几点提醒你曼城比赛？")
    factory = FakeFactory(payload)
    pushes = []

    class FakeHostTurn:
        def request_proactive(self, brief, *, scene):
            future = Future()
            future.set_result(HostTurnOutcome("ok"))
            pushes.append((scene, brief))
            return future

    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory, host_turn=FakeHostTurn())
    rt.on_turn_start(SimpleNamespace(text="记得提醒我晚上的曼城比赛", msg_ids=(1,)),
                     rule_ids=(vocab.CREATE_RULE_ID,))
    queue.run_next()
    rt.tick()
    assert len(pushes) == 1

    # 无关回复后模型再次返回相同追问：不得重复主动刷屏。
    rt.on_turn_start(SimpleNamespace(text="你自己查一下吧", msg_ids=(2,)))
    queue.run_next()
    rt.tick()
    assert len(pushes) == 1

    # 超过 clarification_minutes 后静默清除应留下一次性客观过期提示。
    clock.moment += timedelta(minutes=16)
    rt.tick()
    assert rt.store.pending is None
    blocks = rt.dynamic_blocks()
    assert blocks and "已超时未确认" in blocks[0] and "曼城比赛" in blocks[0]
    assert rt.dynamic_blocks() == ()


def test_runtime_busy_waiting_replay_followup_creates_reminder(tmp_path):
    """busy 期间抢发明确补答进 _waiting：默认快路径 0ms 同步落卡且抑制过时旧追问。"""
    from types import SimpleNamespace
    from app.host_turn import HostTurnOutcome
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    queue = FakeQueue()
    factory = FakeFactory(_parse(
        subject="测试比赛", time_rule="", recurrence="none",
        clarification="请问今晚几点提醒你测试比赛？",
    ))
    pushes = []

    class FakeHostTurn:
        def request_proactive(self, brief, *, scene):
            future = Future()
            future.set_result(HostTurnOutcome("ok"))
            pushes.append((scene, brief))
            return future

    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory, host_turn=FakeHostTurn())
    first = SimpleNamespace(
        text="记得提醒我晚上的测试比赛", msg_ids=(1,), now=int(clock.moment.timestamp()),
    )
    rt.on_turn_start(first, rule_ids=(vocab.CREATE_RULE_ID,))
    assert rt.intake.busy is True

    # B1 尚未返回时用户发出含时间线索的补答：应进入 _waiting 且动态区提示正在解析。
    clock.moment += timedelta(seconds=10)
    reply = SimpleNamespace(text="明晚十一点", msg_ids=(2,), now=int(clock.moment.timestamp()))
    queued = rt.on_turn_start(reply)
    assert queued.status == intake.STATUS_QUEUED and queued.reason == "busy"
    assert len(rt._waiting) == 1
    blocks = rt.dynamic_blocks(reply)
    assert blocks and "未确认生效" in blocks[0]

    # B1 返回待澄清后，重放“明晚十一点”命中 0ms 确定性快路径直接落卡，无需第二次模型调用。
    clock.moment += timedelta(seconds=8)
    queue.run_next()
    rt.tick()

    item, = rt.store.list()
    assert (item.text, item.date, item.time) == ("测试比赛", "2026-12-20", "23:00")
    assert rt.store.pending is None
    assert len(queue.submitted) == 1
    assert len(pushes) == 1 and "已记下提醒：测试比赛" in pushes[0][1]


def test_runtime_async_followup_prompt_splits_original_question_and_answer(tmp_path):
    """非快路径（如含新文本或关闭快路径）走异步补答时，发给模型的 Prompt 清晰分栏。"""
    from types import SimpleNamespace
    from app.host_turn import HostTurnOutcome
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    queue = FakeQueue()
    factory = FakeFactory(_parse(
        subject="测试比赛", time_rule="", recurrence="none",
        clarification="请问今晚几点提醒你测试比赛？",
    ))
    pushes = []

    class FakeHostTurn:
        def request_proactive(self, brief, *, scene):
            future = Future()
            future.set_result(HostTurnOutcome("ok"))
            pushes.append((scene, brief))
            return future

    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory,
                 host_turn=FakeHostTurn(), fast_followup=False)
    rt.on_turn_start(SimpleNamespace(text="记得提醒我晚上的测试比赛", msg_ids=(1,),
                                     now=int(clock.moment.timestamp())),
                     rule_ids=(vocab.CREATE_RULE_ID,))
    clock.moment += timedelta(seconds=10)
    rt.on_turn_start(SimpleNamespace(text="明晚十一点", msg_ids=(2,),
                                     now=int(clock.moment.timestamp())))
    queue.run_next()
    rt.tick()
    assert rt.store.pending is not None and rt.intake.busy is True and pushes == []

    factory.payload = _parse(
        subject="测试比赛", time_rule="2026-12-20T23:00:00", recurrence="once",
    )
    queue.run_next()
    rt.tick()
    item, = rt.store.list()
    assert (item.text, item.date, item.time) == ("测试比赛", "2026-12-20", "23:00")
    sent_prompt = factory.client.calls[-1][1]
    assert "原始托付（待澄清）：记得提醒我晚上的测试比赛" in sent_prompt
    assert "上一轮待澄清问题：请问今晚几点提醒你测试比赛？" in sent_prompt
    assert "用户本轮补充回答" in sent_prompt and sent_prompt.strip().endswith("明晚十一点")


@pytest.mark.parametrize("meridiem_reply,expected_time", [
    ("早上", "09:00"),
    ("上午", "09:00"),
    ("晚上", "21:00"),
    ("明早", "09:00"),
    ("明晚", "21:00"),
    ("早上九点", "09:00"),
])
def test_runtime_busy_waiting_replay_cross_day_ambiguous_refines_question_and_accepts_short_reply(
    tmp_path, meridiem_reply, expected_time
):
    """跨日改口“明天九点”不得强行继承前一日“晚上”，应 0ms 精化追问并支持用户仅回“早上/晚上”0ms 落卡。"""
    from types import SimpleNamespace
    from app.host_turn import HostTurnOutcome
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    queue = FakeQueue()
    factory = FakeFactory(_parse(
        subject="给电动车拔充电器", time_rule="", recurrence="none",
        clarification="请问今晚几点提醒你给电动车拔充电器？",
    ))
    pushes = []

    class FakeHostTurn:
        def request_proactive(self, brief, *, scene):
            future = Future()
            future.set_result(HostTurnOutcome("ok"))
            pushes.append((scene, brief))
            return future

    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory, host_turn=FakeHostTurn())
    rt.on_turn_start(SimpleNamespace(text="记得提醒我晚上给电动车拔充电器", msg_ids=(1,),
                                     now=int(clock.moment.timestamp())),
                     rule_ids=(vocab.CREATE_RULE_ID,))
    clock.moment += timedelta(seconds=4)
    reply = SimpleNamespace(text="明天九点", msg_ids=(2,), now=int(clock.moment.timestamp()))
    rt.on_turn_start(reply)
    blocks = rt.dynamic_blocks(reply)
    assert blocks and "上午还是晚上" in blocks[0]
    # 模拟本轮主模型未代问，验证后台仍会兜底推送精化追问。
    rt.on_turn_end(reply, "好嘞我看看")

    queue.run_next()
    rt.tick()

    assert rt.store.list() == ()
    assert rt.store.pending is not None and "明天九点" in rt.store.pending.text
    assert len(pushes) == 1
    assert "明天九点" in pushes[0][1] and "上午还是下午" in pushes[0][1]
    assert "今晚几点" not in pushes[0][1]

    # 用户只回“早上/晚上”等简短时段词，0ms 直接同步落卡并注入本轮动态区（零多余主动回音）。
    clock.moment += timedelta(seconds=15)
    t3 = SimpleNamespace(text=meridiem_reply, msg_ids=(3,), now=int(clock.moment.timestamp()))
    rt.on_turn_start(t3)
    confirm_blocks = rt.dynamic_blocks(t3)
    assert confirm_blocks and "已记下提醒：给电动车拔充电器" in confirm_blocks[0]
    rt.on_turn_end(t3, "好嘞定好了")
    rt.tick()

    item, = rt.store.list()
    assert (item.text, item.date, item.time) == ("给电动车拔充电器", "2026-12-20", expected_time)
    assert rt.store.pending is None
    assert len(queue.submitted) == 1  # 全程只调了首轮 1 次后台模型
    assert len(pushes) == 1  # 本轮已通过 dynamic_blocks 确认，不再发重复回音


def test_runtime_suppresses_proactive_ask_when_main_reply_already_asked(tmp_path):
    """首轮预检提示主模型已自然问过“几点”时，后台写好 pending 后应静默不再复读追问。"""
    from types import SimpleNamespace
    from app.host_turn import HostTurnOutcome
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    queue = FakeQueue()
    factory = FakeFactory(_parse(
        subject="给阳台绿萝浇水", time_rule="", recurrence="none",
        clarification="请问今晚几点提醒你给阳台绿萝浇水？",
    ))
    pushes = []

    class FakeHostTurn:
        def request_proactive(self, brief, *, scene):
            future = Future()
            future.set_result(HostTurnOutcome("ok"))
            pushes.append((scene, brief))
            return future

    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory, host_turn=FakeHostTurn())
    t1 = SimpleNamespace(text="记得提醒我晚上给阳台绿萝浇水", msg_ids=(1,),
                         now=int(clock.moment.timestamp()))
    rt.on_turn_start(t1, rule_ids=(vocab.CREATE_RULE_ID,))
    blocks = rt.dynamic_blocks(t1)
    assert blocks and "具体几点" in blocks[0]
    rt.on_turn_end(t1, "好呀，晚上几点叫你浇水呀？")

    clock.moment += timedelta(seconds=18)
    queue.run_next()
    rt.tick()

    assert rt.store.pending is not None
    assert pushes == []  # 主模型已自然问过，不再发第二遍重复追问

    # 用户直接回“9点呀”，0ms 落卡并注入本轮动态区。
    clock.moment += timedelta(seconds=10)
    t2 = SimpleNamespace(text="9点呀", msg_ids=(2,), now=int(clock.moment.timestamp()))
    rt.on_turn_start(t2)
    b2 = rt.dynamic_blocks(t2)
    assert b2 and "已记下提醒：给阳台绿萝浇水" in b2[0] and "21:00" in b2[0]
    rt.on_turn_end(t2, "好嘞，定好今晚9点喊你浇水～")
    rt.tick()
    assert pushes == [] and rt.store.pending is None
    item, = rt.store.list()
    assert (item.text, item.date, item.time) == ("给阳台绿萝浇水", "2026-12-19", "21:00")


def test_runtime_busy_waiting_replay_conflict_surfaces_reason_once(tmp_path):
    """_waiting 异步重放后若模型与确定性锚点冲突，应带出未存上原因且不重复拼接旧追问。"""
    from types import SimpleNamespace
    from app.host_turn import HostTurnOutcome
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    queue = FakeQueue()
    factory = FakeFactory(_parse(
        subject="测试比赛", time_rule="", recurrence="none",
        clarification="请问今晚几点提醒你测试比赛？",
    ))
    pushes = []

    class FakeHostTurn:
        def request_proactive(self, brief, *, scene):
            future = Future()
            future.set_result(HostTurnOutcome("ok"))
            pushes.append((scene, brief))
            return future

    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory,
                 host_turn=FakeHostTurn(), fast_followup=False)
    rt.on_turn_start(SimpleNamespace(text="记得提醒我晚上的测试比赛", msg_ids=(1,),
                                     now=int(clock.moment.timestamp())),
                     rule_ids=(vocab.CREATE_RULE_ID,))
    clock.moment += timedelta(seconds=10)
    rt.on_turn_start(SimpleNamespace(text="11点呀", msg_ids=(2,),
                                     now=int(clock.moment.timestamp())))
    queue.run_next()
    rt.tick()
    assert pushes == []

    # 模拟模型返回错误日期/时间 2026-12-20T23:00:00 与同日确定性锚点 2026-12-19 23:00 冲突。
    factory.payload = _parse(
        subject="测试比赛", time_rule="2026-12-20T23:00:00", recurrence="once",
    )
    queue.run_next()
    rt.tick()

    assert rt.store.list() == () and rt.store.pending is not None
    assert len(pushes) == 1
    assert "本次未存上" in pushes[0][1]
    assert pushes[0][1].count("请问今晚几点提醒你测试比赛？") == 1


def test_runtime_dedups_repeated_clarification_across_none_and_model_ask(tmp_path):
    """已有待澄清时收到闲聊，无论模型返回 operation=none 还是旧追问，都不重复刷屏。"""
    from types import SimpleNamespace
    from app.host_turn import HostTurnOutcome
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    queue = FakeQueue()
    factory = FakeFactory(_parse(
        subject="测试比赛", time_rule="", recurrence="none",
        clarification="请问今晚几点提醒你测试比赛？",
    ))
    pushes = []

    class FakeHostTurn:
        def request_proactive(self, brief, *, scene):
            future = Future()
            future.set_result(HostTurnOutcome("ok"))
            pushes.append((scene, brief))
            return future

    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory, host_turn=FakeHostTurn())
    rt.on_turn_start(SimpleNamespace(text="记得提醒我晚上的测试比赛", msg_ids=(1,)),
                     rule_ids=(vocab.CREATE_RULE_ID,))
    queue.run_next()
    rt.tick()
    assert len(pushes) == 1

    factory.payload = _parse(operation="none", subject="", time_rule="", recurrence="none")
    rt.on_turn_start(SimpleNamespace(text="你自己查一下吧", msg_ids=(2,)))
    queue.run_next()
    rt.tick()
    assert len(pushes) == 1


@pytest.mark.parametrize("original,question,answer,expected_date,expected_time", [
    ("记得提醒我晚上的测试比赛", "请问今晚几点提醒你测试比赛？", "那就十一点吧", "2026-12-19", "23:00"),
    ("记得提醒我晚上的测试比赛", "请问今晚几点提醒你测试比赛？", "大概十一点", "2026-12-19", "23:00"),
    ("记得提醒我晚上的测试比赛", "请问今晚几点提醒你测试比赛？", "今天的十一点", "2026-12-19", "23:00"),
    ("记得提醒我晚上的测试比赛", "请问今晚几点提醒你测试比赛？", "明早11点", "2026-12-20", "11:00"),
    ("记得提醒我晚上的测试比赛", "请问是今天上午还是晚上几点提醒你测试比赛？", "十一点", "2026-12-19", "23:00"),
    ("记得提醒我明天晚上的测试比赛", "请问明天几点提醒你测试比赛？", "明天的十一点", "2026-12-20", "23:00"),
    ("记得提醒我明天晚上的测试比赛", "请问明天几点提醒你测试比赛？", "明天差不多十一点", "2026-12-20", "23:00"),
])
def test_followup_enriched_candidate_handles_fillers_and_noisy_question(
    tmp_path, original, question, answer, expected_date, expected_time
):
    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    engine, store, queue, factory, _ = _build(
        tmp_path,
        _parse(subject="测试比赛", time_rule="", recurrence="none", clarification=question),
        clock=clock,
    )
    assert _turn(engine, queue, original,
                 rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_ASK

    factory.payload = _parse(
        subject="测试比赛", time_rule=f"{expected_date}T{expected_time}:00", recurrence="once",
    )
    outcome = _turn(engine, queue, answer)
    assert outcome.status == intake.STATUS_CREATED
    assert (outcome.reminder.date, outcome.reminder.time) == (expected_date, expected_time)
    assert store.pending is None


@pytest.mark.parametrize("subject,should_create", [
    ("测试比赛", True),
    ("看测试比赛", True),
    ("今晚测试比赛", True),
    ("关火", False),
    ("起床", False),
])
def test_followup_subject_matching_tolerates_leading_verb_or_time_word(
    tmp_path, subject, should_create
):
    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    engine, store, queue, factory, _ = _build(
        tmp_path,
        _parse(subject="测试比赛", time_rule="", recurrence="none",
               clarification="请问今晚几点提醒你测试比赛？"),
        clock=clock,
    )
    assert _turn(engine, queue, "记得提醒我晚上的测试比赛",
                 rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_ASK

    factory.payload = _parse(
        subject=subject, time_rule="2026-12-19T23:00:00", recurrence="once",
    )
    outcome = _turn(engine, queue, "11点呀")
    if should_create:
        assert outcome.status == intake.STATUS_CREATED
        assert store.pending is None
    else:
        assert outcome.status == intake.STATUS_ASK
        assert store.list() == () and store.pending is not None


def test_progressive_clarification_absorbs_clock_meridiem_and_cycle_without_loop(tmp_path):
    """复现验收报告 4.1：首问 → 补钟点 → 补时段 → 补周期 三步链应逐步吸收并最终落卡。"""
    clock = Clock(datetime(2026, 12, 19, 20, 0, 0))
    engine, store, queue, factory, _ = _build(
        tmp_path,
        _parse(subject="喝水", time_rule="", recurrence="none",
               clarification="请问几点提醒你喝水？是一次性的还是每天？"),
        clock=clock,
    )
    o1 = _turn(engine, queue, "提醒我喝水", rule_ids=[vocab.CREATE_RULE_ID])
    assert o1.status == intake.STATUS_ASK and store.pending is not None
    assert store.pending.text == "提醒我喝水"

    # 第 2 轮只补钟点：必须吸收“八点”并更新待澄清问题，绝不丢弃退回首问。
    factory.payload = _parse(
        subject="喝水", time_rule="", recurrence="none",
        clarification="请问是早上八点还是晚上八点？一次性的还是每天？",
    )
    o2 = _turn(engine, queue, "八点")
    assert o2.status == intake.STATUS_ASK and o2.pending is True
    assert "八点" in store.pending.text
    assert store.pending.question == "请问是早上八点还是晚上八点？一次性的还是每天？"
    assert o2.feedback == store.pending.question

    # 第 3 轮只补时段：必须合并出“早上八点”并更新待澄清问题。
    factory.payload = _parse(
        subject="喝水", time_rule="", recurrence="none",
        clarification="请问是单次还是每天早上八点提醒你喝水？",
    )
    o3 = _turn(engine, queue, "早上")
    assert o3.status == intake.STATUS_ASK and o3.pending is True
    assert "早上八点" in store.pending.text
    assert store.pending.question == "请问是单次还是每天早上八点提醒你喝水？"
    sent_to_model = factory.client.calls[-1][1]
    assert "（补充：八点）" in sent_to_model

    # 第 4 轮补周期“每天”：模型与确定性锚点逐字段一致，成功建卡并结清 pending。
    factory.payload = _parse(
        subject="喝水", time_rule="08:00", recurrence="daily", associated_words=["喝了水"],
    )
    o4 = _turn(engine, queue, "每天")
    assert o4.status == intake.STATUS_CREATED
    assert (o4.reminder.text, o4.reminder.repeat, o4.reminder.time) == ("喝水", "daily", "08:00")
    assert store.pending is None


@pytest.mark.parametrize("steps", [
    ("每天", "八点", "早上"),
    ("早上", "八点", "每天"),
    ("每天", "早上", "八点"),
])
def test_progressive_clarification_different_orders_converge_to_daily(tmp_path, steps):
    """不同顺序分轮补齐周期/时段/钟点，均应逐步吸收并最终创建每日提醒。"""
    clock = Clock(datetime(2026, 12, 19, 20, 0, 0))
    engine, store, queue, factory, _ = _build(
        tmp_path,
        _parse(subject="喝水", time_rule="", recurrence="none", clarification="几点？单次还是每天？"),
        clock=clock,
    )
    assert _turn(engine, queue, "提醒我喝水", rule_ids=[vocab.CREATE_RULE_ID]).status == intake.STATUS_ASK

    factory.payload = _parse(subject="喝水", time_rule="", recurrence="none", clarification="还需要补充时间信息？")
    assert _turn(engine, queue, steps[0]).status == intake.STATUS_ASK
    factory.payload = _parse(subject="喝水", time_rule="", recurrence="none", clarification="再确认一下最后一项？")
    assert _turn(engine, queue, steps[1]).status == intake.STATUS_ASK

    factory.payload = _parse(subject="喝水", time_rule="08:00", recurrence="daily")
    outcome = _turn(engine, queue, steps[2])
    assert outcome.status == intake.STATUS_CREATED
    assert (outcome.reminder.text, outcome.reminder.repeat, outcome.reminder.time) == ("喝水", "daily", "08:00")
    assert store.pending is None


def test_runtime_progressive_clarification_surfaces_new_question_and_creates(tmp_path):
    """Runtime 默认快路径下：提醒我喝水 → 八点 → 早上 → 每天，每轮明确追问、不被去重吞掉、最终落卡。"""
    from types import SimpleNamespace
    from app.host_turn import HostTurnOutcome
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 20, 0, 0))
    queue = FakeQueue()
    factory = FakeFactory(_parse(
        subject="喝水", time_rule="", recurrence="none",
        clarification="请问几点提醒你喝水？是一次性的还是每天？",
    ))
    pushes = []

    class FakeHostTurn:
        def request_proactive(self, brief, *, scene):
            future = Future()
            future.set_result(HostTurnOutcome("ok"))
            pushes.append((scene, brief))
            return future

    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory, host_turn=FakeHostTurn())

    t1 = SimpleNamespace(text="提醒我喝水", msg_ids=(1,), now=int(clock.moment.timestamp()))
    rt.on_turn_start(t1, rule_ids=(vocab.CREATE_RULE_ID,))
    b1 = rt.dynamic_blocks(t1)
    assert b1 and "具体几点" in b1[0]
    rt.on_turn_end(t1, "几点提醒你喝水呀？")
    queue.run_next()
    rt.tick()
    assert rt.store.pending is not None

    # 第 2 轮补“八点”：0ms 立即精化并在当轮动态区明确追问上午/晚上，不留假确认空隙。
    clock.moment += timedelta(seconds=15)
    t2 = SimpleNamespace(text="八点", msg_ids=(2,), now=int(clock.moment.timestamp()))
    rt.on_turn_start(t2)
    b2 = rt.dynamic_blocks(t2)
    assert b2 and "尚未设置或更改提醒" in b2[0] and "上午还是下午/晚上" in b2[0]
    assert "八点" in rt.store.pending.text
    rt.on_turn_end(t2, "是上午八点还是晚上八点呀？")

    # 第 3 轮补“早上”：20:00 时今天早上八点已过，0ms 精化追问哪一天（或周期）。
    clock.moment += timedelta(seconds=15)
    t3 = SimpleNamespace(text="早上", msg_ids=(3,), now=int(clock.moment.timestamp()))
    rt.on_turn_start(t3)
    b3 = rt.dynamic_blocks(t3)
    assert b3 and "尚未设置或更改提醒" in b3[0] and "哪一天" in b3[0]
    assert "早上八点" in rt.store.pending.text
    rt.on_turn_end(t3, "今天早上八点已经过了，改到明天还是每天？")

    # 第 4 轮补“每天”：交由后台模型提取习惯关键词并落盘。
    clock.moment += timedelta(seconds=15)
    factory.payload = _parse(
        subject="喝水", time_rule="08:00", recurrence="daily", associated_words=["喝了水"],
    )
    t4 = SimpleNamespace(text="每天", msg_ids=(4,), now=int(clock.moment.timestamp()))
    rt.on_turn_start(t4)
    queue.run_next()
    rt.tick()
    item, = rt.store.list()
    assert (item.text, item.repeat, item.time) == ("喝水", "daily", "08:00")
    assert rt.store.pending is None
    assert pushes and "已记下周期习惯：喝水" in pushes[-1][1]


# ───────────────────── A-17（窄口径）· A-22 硬禁令 ─────────────────────


class _RecordingHostTurn:
    """只记录主动补发；成功确认与追问必须仍走这里。"""

    def __init__(self):
        self.pushes: list[tuple[str, str]] = []

    def request_proactive(self, brief, *, scene):
        from app.host_turn import HostTurnOutcome

        future: Future = Future()
        future.set_result(HostTurnOutcome("ok"))
        self.pushes.append((scene, brief))
        return future


def test_late_failed_receipt_never_pushes_proactively_and_defers_to_next_turn(tmp_path):
    """A-17：迟到 FAILED 回执经 tick 后不得主动补发，改由下一轮 dynamic_blocks 注入。"""
    from types import SimpleNamespace
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    queue = FakeQueue()
    factory = FakeFactory(RuntimeError("background parse exploded"))
    ht = _RecordingHostTurn()
    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory, host_turn=ht)

    t1 = SimpleNamespace(text="明早八点提醒我喝水", msg_ids=(1,), now=int(clock.moment.timestamp()))
    rt.on_turn_start(t1, rule_ids=(vocab.CREATE_RULE_ID,))
    assert rt.intake.busy is True
    # 本轮动态区已构建完毕，回执属于“迟到”。
    assert rt.dynamic_blocks(t1)
    rt.on_turn_end(t1, "好呀")

    queue.run_next()  # 后台解析抛错 → STATUS_FAILED
    rt.tick()

    assert ht.pushes == []  # 宿主回合绝不伪造 user 行：失败回执不主动补发
    assert rt.store.list() == ()

    blocks = rt.dynamic_blocks()
    text = "".join(blocks)
    assert blocks and "处理失败" in text and "未确认生效" in text
    assert "还没确认生效" in text


def test_late_unavailable_receipt_never_pushes_proactively_and_defers_to_next_turn(tmp_path):
    """A-17：迟到 UNAVAILABLE 回执同样只压 _fallback，不产生主动补发。"""
    from types import SimpleNamespace
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    queue = FakeQueue(reject=True)  # 队列拒收 → STATUS_UNAVAILABLE
    factory = FakeFactory(_parse())
    ht = _RecordingHostTurn()
    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory, host_turn=ht)

    t1 = SimpleNamespace(text="明早八点提醒我喝水", msg_ids=(1,), now=int(clock.moment.timestamp()))
    outcome = rt.on_turn_start(t1, rule_ids=(vocab.CREATE_RULE_ID,))
    assert outcome.status == intake.STATUS_UNAVAILABLE

    rt.tick()
    assert ht.pushes == []
    assert rt.store.list() == ()

    blocks = rt.dynamic_blocks()
    text = "".join(blocks)
    assert blocks and "不可用" in text and "未生效" in text and "还没确认生效" in text


def test_failure_receipt_in_same_batch_still_lets_success_confirmation_push_once(tmp_path):
    """A-17：同批含成功确认时，恰好 1 次 proactive 且内容不变；失败文案留给下一轮动态区。"""
    from types import SimpleNamespace
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    queue = FakeQueue()
    factory = FakeFactory(_parse(subject="关火", time_rule="2026-12-20T23:00:00", recurrence="once"))
    ht = _RecordingHostTurn()
    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory, host_turn=ht)

    # 第 1 轮：队列拒收 → 失败类回执进入同一批 notes。
    queue.reject = True
    rt.on_turn_start(SimpleNamespace(text="明早八点提醒我喝水", msg_ids=(1,),
                                     now=int(clock.moment.timestamp())),
                     rule_ids=(vocab.CREATE_RULE_ID,))
    # 第 2 轮：队列恢复 → 正常提交并成功建卡。
    queue.reject = False
    rt.on_turn_start(SimpleNamespace(text="明晚十一点提醒我关火", msg_ids=(2,),
                                     now=int(clock.moment.timestamp())),
                     rule_ids=(vocab.CREATE_RULE_ID,))
    queue.run_next()
    rt.tick()

    item, = rt.store.list()
    assert (item.text, item.date, item.time) == ("关火", "2026-12-20", "23:00")
    assert len(ht.pushes) == 1
    assert "已记下提醒：关火" in ht.pushes[0][1]
    assert "不可用" not in ht.pushes[0][1]

    text = "".join(rt.dynamic_blocks())
    assert "不可用" in text and "还没确认生效" in text


def test_failure_receipt_in_same_batch_still_lets_clarification_ask_push_once(tmp_path):
    """A-17：同批含 STATUS_ASK 追问时，恰好 1 次 proactive 且追问内容不变。"""
    from types import SimpleNamespace
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    queue = FakeQueue()
    factory = FakeFactory(_parse(subject="喝水", time_rule="", recurrence="none",
                                 clarification="请问几点提醒你喝水？"))
    ht = _RecordingHostTurn()
    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory, host_turn=ht)

    queue.reject = True
    rt.on_turn_start(SimpleNamespace(text="明早八点提醒我喝水", msg_ids=(1,),
                                     now=int(clock.moment.timestamp())),
                     rule_ids=(vocab.CREATE_RULE_ID,))
    queue.reject = False
    rt.on_turn_start(SimpleNamespace(text="提醒我喝水", msg_ids=(2,),
                                     now=int(clock.moment.timestamp())),
                     rule_ids=(vocab.CREATE_RULE_ID,))
    queue.run_next()
    rt.tick()

    assert rt.store.list() == () and rt.store.pending is not None
    assert len(ht.pushes) == 1
    assert "尚未设置或更改提醒" in ht.pushes[0][1]
    assert "请问几点提醒你喝水？" in ht.pushes[0][1]
    assert "不可用" not in ht.pushes[0][1]

    text = "".join(rt.dynamic_blocks())
    assert "不可用" in text


def test_time_conflict_ask_still_pushes_once_when_failure_note_shares_the_batch(tmp_path):
    """A-17：time_conflict「本次未存上」追问仍走 proactive，失败回执同批也不改变其内容。"""
    from types import SimpleNamespace
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 17, 10, 0))
    queue = FakeQueue()
    factory = FakeFactory(_parse(subject="测试比赛", time_rule="", recurrence="none",
                                 clarification="请问今晚几点提醒你测试比赛？"))
    ht = _RecordingHostTurn()
    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory,
                 host_turn=ht, fast_followup=False)

    rt.on_turn_start(SimpleNamespace(text="记得提醒我晚上的测试比赛", msg_ids=(1,),
                                     now=int(clock.moment.timestamp())),
                     rule_ids=(vocab.CREATE_RULE_ID,))
    rt.on_turn_start(SimpleNamespace(text="11点呀", msg_ids=(2,),
                                     now=int(clock.moment.timestamp())))
    queue.run_next()
    rt.tick()
    assert ht.pushes == []  # 追问仍在等补答解析，先不补发

    # 模型返回的时间与同日确定性锚点冲突 → time_conflict 追问。
    factory.payload = _parse(subject="测试比赛", time_rule="2026-12-20T23:00:00", recurrence="once")
    queue.run_next()
    # 同批再压一条失败类回执，验证它不会挤掉或污染追问补发。
    rt._notes.append(intake.IntakeOutcome(intake.STATUS_UNAVAILABLE, reason="queue_unavailable"))
    rt.tick()

    assert rt.store.list() == () and rt.store.pending is not None
    assert len(ht.pushes) == 1
    assert "本次未存上" in ht.pushes[0][1]
    assert ht.pushes[0][1].count("请问今晚几点提醒你测试比赛？") == 1
    assert "不可用" not in ht.pushes[0][1]

    text = "".join(rt.dynamic_blocks())
    assert "不可用" in text


def test_failure_and_unavailable_messages_carry_false_confirmation_hard_ban():
    """A-22：失败/不可用文案必须含硬禁令关键片段，且保留既有「未确认生效 / 不可用 / 未生效」。"""
    from mods.routine_keeper import runtime

    unavailable = runtime._message(
        intake.IntakeOutcome(intake.STATUS_UNAVAILABLE, reason="queue_unavailable"))
    failed = runtime._message(
        intake.IntakeOutcome(intake.STATUS_FAILED, reason="parse_failed"))

    for text in (unavailable, failed):
        assert "已设好" in text and "已记下" in text
        assert "收到你的提醒" in text and "已安排" in text
        assert "还没确认生效" in text and "视为错误" in text
    assert "不可用" in unavailable and "未生效" in unavailable
    assert "处理失败" in failed and "未确认生效" in failed


def test_queued_hint_carries_false_confirmation_hard_ban(tmp_path):
    """A-22：queued 分支提示词同样升级为硬禁令，且保留「未确认生效」。"""
    from types import SimpleNamespace
    from mods.routine_keeper.runtime import Runtime

    clock = Clock(datetime(2026, 12, 19, 20, 0, 0))
    queue = FakeQueue()
    factory = FakeFactory(_parse())
    rt = Runtime(tmp_path, clock=clock, submit=queue, factory=factory)

    turn = SimpleNamespace(text="提醒我喝水", msg_ids=(1,), now=int(clock.moment.timestamp()))
    rt.on_turn_start(turn, rule_ids=(vocab.CREATE_RULE_ID,))
    assert rt.intake.busy is True

    text = "".join(rt.dynamic_blocks(turn))
    assert "未确认生效" in text
    assert "已设好" in text and "收到你的提醒" in text
    assert "还没确认生效" in text and "视为错误" in text


def test_intake_recovers_asked_habit_on_keyword_or_continue_reply(tmp_path):
    """P1-6：asked 冻结态下，用户后续对话命中习惯关键词或自然语言说继续/不用暂停，自动重置 ignored_count=0 与 last_result='sent'。"""
    store = ReminderStore(tmp_path)
    clock = Clock(datetime(2026, 12, 19, 20, 0, 0))
    engine = intake.Intake(store, clock=clock)
    item = store.add(text="运动", date="2026-12-10", time="09:00", repeat="daily",
                     keywords=("运动", "跑步"))
    store.update(item.id, last_handled="2026-12-18", last_result="asked", ignored_count=2)

    # 1) 命中习惯关键词（无需意图规则）→ 自动解除冻结
    engine.receive("今天去跑步了")
    refreshed = store.get(item.id)
    assert refreshed.ignored_count == 0 and refreshed.last_result == "sent"

    # 2) 再次进入 asked → 用户自然语言答复「不用暂停，继续提醒」→ 解除冻结并给清晰反馈
    store.update(item.id, last_handled="2026-12-19", last_result="asked", ignored_count=2)
    outcome = engine.receive("不用暂停，继续提醒我")
    refreshed = store.get(item.id)
    assert refreshed.ignored_count == 0 and refreshed.last_result == "sent"
    assert outcome.status == intake.STATUS_RESUMED and "已恢复" in outcome.feedback
