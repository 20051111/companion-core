"""M5 ``routine_keeper`` · Stage 4 管理员命令 ``/remind``（全离线、零真实模型）。

口径：
- 固定时钟（``NOW`` = 2026-03-11 周三 09:00），零时钟依赖；
- 零真实网络 / 零真实 LLM / 零真实 embedding；``fire`` 只验证「命令层把请求交给引擎并如实转写回执」，
  引擎本身用 Fake 替身，绝不发起主动回合；
- 持久化只落 ``tmp_path``，绝不触碰真实 ``memory/`` / ``data/`` / ``modsdata/``；
- ``runtime`` 按 ``commands`` 模块声明的入口适配契约用 Fake 组装，不依赖未完成的 ``runtime.py``。
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
import yaml

from mods.routine_keeper import commands, intake
from mods.routine_keeper.state import PendingClarification, ReminderStore

NOW = datetime(2026, 3, 11, 9, 0)
TODAY = "2026-03-11"


# ───────────────────────────── 测试替身 ─────────────────────────────


class FakeEngine:
    """``ReminderEngine.fire`` 替身：只记录调用并返回预设回执码。"""

    def __init__(self, status: str = "submitted", error: Exception | None = None):
        self.status = status
        self.error = error
        self.calls: list[str] = []

    def fire(self, reminder_id: str) -> str:
        self.calls.append(reminder_id)
        if self.error is not None:
            raise self.error
        return self.status


class RecordingIntake:
    """只记录 ``manage`` 调用的最小替身（用于验证动作映射，不触碰持久化）。"""

    def __init__(self, feedback: str = "已暂停：喝水"):
        self.feedback = feedback
        self.calls: list[tuple[str, object]] = []
        self.busy = False

    def manage(self, action, target, *, request=None, now=None):
        self.calls.append((action, target))
        return intake.IntakeOutcome("paused", feedback=self.feedback)


class Runtime:
    """按 commands 模块声明的适配契约组装；缺失的属性即 ``None``。"""

    def __init__(self, *, store=None, intake_obj=None, engine=None, now=None, simulate=None):
        self.store = store
        self.intake = intake_obj
        self.engine = engine
        self.now = now if now is not None else (lambda: NOW)
        self.simulate = simulate


class Exploding:
    """属性读取即抛异常：验证命令层失败隔离。"""

    def __init__(self, name: str):
        self._name = name

    def __getattr__(self, item):
        if item == self._name:
            raise RuntimeError("boom")
        return None


@pytest.fixture()
def store(tmp_path):
    return ReminderStore(tmp_path)


@pytest.fixture()
def real_intake(store):
    return intake.Intake(store, clock=lambda: NOW)


def run(runtime, args: str) -> str:
    return commands.handle_command(runtime, args)


# ───────────────────────────── 帮助与常规错误 ─────────────────────────────


def test_empty_and_help_return_usage(store, real_intake):
    runtime = Runtime(store=store, intake_obj=real_intake)
    assert run(runtime, "") == commands.USAGE
    assert run(runtime, "   ") == commands.USAGE
    assert run(runtime, "help") == commands.USAGE
    assert run(runtime, "帮助") == commands.USAGE


def test_unknown_subcommand_keeps_usage(store, real_intake):
    text = run(Runtime(store=store, intake_obj=real_intake), "explode")
    assert text.startswith("未知子命令：explode")
    assert commands.USAGE in text


def test_leading_command_name_is_tolerated(store, real_intake):
    runtime = Runtime(store=store, intake_obj=real_intake)
    assert run(runtime, "/remind status") == run(runtime, "status")


def test_non_string_argument_is_safe(store, real_intake):
    assert run(Runtime(store=store, intake_obj=real_intake), None) == commands.USAGE


def test_missing_runtime_parts_report_inactive():
    assert "未激活" in run(Runtime(), "status")
    assert "未激活" in run(Runtime(), "list")
    assert "未激活" in run(Runtime(), "add 喝水 08:00 daily")
    assert "未激活" in run(Runtime(), "pause 1")
    assert "未激活" in run(Runtime(), "fire 1")


def test_failures_are_isolated(store):
    assert "命令执行失败" in run(Exploding("store"), "status")
    assert "命令执行失败" in run(Exploding("intake"), "pause 1")
    assert "命令执行失败" in run(Exploding("engine"), "fire 1")


# ───────────────────────────── status / list ─────────────────────────────


def test_status_counts(store, real_intake):
    runtime = Runtime(store=store, intake_obj=real_intake)
    assert "当前没有提醒" in run(runtime, "list")
    assert "未归档 0 条" in run(runtime, "status")

    run(runtime, "add 关火 2026-03-12 08:00 once")
    run(runtime, "add 背单词 08:00 daily")
    once = [item for item in store.list() if item.repeat == "once"][0]
    store.mark_handled(once.id, TODAY)  # 单次送达后归档
    store.pause([item for item in store.list() if item.repeat == "daily"][0].id)

    text = run(runtime, "status")
    assert "未归档 1 条（单次 0 / 周期 1），其中暂停 1 条；已归档 1 条" in text
    assert "待澄清托付：无" in text
    assert "在途解析：无" in text


def test_list_shows_keywords_and_pending(store, real_intake):
    runtime = Runtime(store=store, intake_obj=real_intake)
    run(runtime, "add 运动 08:00 daily")
    store.set_pending(PendingClarification(
        text="提醒我", question="想让我几点提醒？",
        created_at=NOW.isoformat(timespec="seconds")))

    text = run(runtime, "list")
    assert text.startswith("共 1 条：")
    assert "#1 [启用] 每日 08:00 运动" in text
    assert "关联词表：" in text and "跑步" in text
    assert "待澄清托付：想让我几点提醒？" in text


def test_list_read_failure_is_reported(store):
    class Broken:
        def list(self, *, include_archived=False):
            raise ValueError("broken")

    assert "读取失败" in run(Runtime(store=Broken()), "list")
    assert "读取失败" in run(Runtime(store=Broken()), "status")


def test_list_without_items_still_reports_pending_clarification(store, real_intake):
    """空清单时 list 仍要交代未决澄清，不得被「当前没有提醒或习惯」早退吞掉。"""
    runtime = Runtime(store=store, intake_obj=real_intake)
    store.set_pending(PendingClarification(
        text="提醒我", question="想让我哪天提醒？",
        created_at=NOW.isoformat(timespec="seconds")))

    text = run(runtime, "list")
    assert "当前没有提醒或习惯" in text
    assert "待澄清托付：想让我哪天提醒？" in text
    assert "待澄清托付：有" in run(runtime, "status")


def test_list_without_items_and_without_pending_keeps_today_text(store, real_intake):
    """无条目且无 pending 时文案与今天完全一致（零行为变更）。"""
    runtime = Runtime(store=store, intake_obj=real_intake)
    assert store.pending is None
    assert run(runtime, "list") == "当前没有提醒或习惯"


# ───────────────────────────── add ─────────────────────────────


def test_add_once_reminder(store, real_intake):
    text = run(Runtime(store=store, intake_obj=real_intake), "add 关火 2026-03-12 08:00 once")
    assert "已记下提醒：关火（单次 2026-03-12 08:00）" in text
    item = store.list()[0]
    assert (item.repeat, item.date, item.time) == ("once", "2026-03-12", "08:00")
    assert item.keywords == ()


@pytest.mark.parametrize("when", ["2026-03-12 08:00", "2026-03-12 08:00:00 once"])
def test_add_once_preserves_spaced_subject_and_datetime(store, real_intake, when):
    runtime = Runtime(store=store, intake_obj=real_intake)
    assert "已记下提醒" in run(runtime, f"add 提交 项目报告 {when}")
    item, = store.list()
    assert (item.id, item.text, item.repeat) == ("1", "提交 项目报告", "once")
    assert (item.date, item.time) == ("2026-03-12", "08:00")


def test_add_once_accepts_iso_and_defaults_recurrence(store, real_intake):
    text = run(Runtime(store=store, intake_obj=real_intake), "add 抢票 2026-03-12T09:30:00")
    assert "已记下提醒：抢票" in text
    assert store.list()[0].time == "09:30"


def test_add_habit_builds_vocabulary(store, real_intake):
    text = run(Runtime(store=store, intake_obj=real_intake), "add 运动 08:00 daily")
    assert "已记下周期习惯：运动（每日 08:00）" in text
    item = store.list()[0]
    assert item.recurring and "运动" in item.keywords and "跑步" in item.keywords


def test_add_weekly_uses_monday_zero(store, real_intake):
    run(Runtime(store=store, intake_obj=real_intake), "add 拉伸 21:00 weekly:0")
    assert store.list()[0].weekdays == (0,)
    run(Runtime(store=store, intake_obj=real_intake), "add 拉伸 21:00 每周日")
    assert store.list()[-1].weekdays == (6,)


def test_add_without_recurrence_asks_instead_of_guessing(store, real_intake):
    text = run(Runtime(store=store, intake_obj=real_intake), "add 喝水 08:00")
    assert "周期" in text and commands.ADD_USAGE in text
    assert store.list() == ()


def test_add_missing_arguments_returns_usage(store, real_intake):
    runtime = Runtime(store=store, intake_obj=real_intake)
    assert run(runtime, "add") == commands.ADD_USAGE
    assert run(runtime, "add 喝水") == commands.ADD_USAGE
    assert store.list() == ()


def test_add_invalid_time_asks_and_creates_nothing(store, real_intake):
    text = run(Runtime(store=store, intake_obj=real_intake), "add 关火 2026-02-30 08:00 once")
    assert text and "已记下" not in text
    assert store.list() == ()


def test_add_expired_once_asks_and_creates_nothing(store, real_intake):
    text = run(Runtime(store=store, intake_obj=real_intake), "add 关火 2026-03-10 08:00 once")
    assert "已记下" not in text
    assert store.list() == ()


def test_add_never_calls_a_model(store, real_intake, monkeypatch):
    def explode(*args, **kwargs):  # pragma: no cover - 触发即失败
        raise AssertionError("命令层不得调用模型")

    monkeypatch.setattr(intake.Intake, "_submit_parse", explode)
    assert "已记下" in run(Runtime(store=store, intake_obj=real_intake), "add 关火 2026-03-12 08:00 once")


# ───────────────────────────── pause / resume / del / done ─────────────────────────────


def test_manage_actions_map_to_intake():
    recorder = RecordingIntake()
    runtime = Runtime(intake_obj=recorder)
    assert run(runtime, "pause 3") == "已暂停：喝水"
    run(runtime, "resume 3")
    run(runtime, "del 3")
    run(runtime, "delete 3")
    run(runtime, "done 3")
    run(runtime, "完成 3")
    assert recorder.calls == [("pause", "3"), ("resume", "3"), ("cancel", "3"),
                              ("cancel", "3"), ("complete", "3"), ("complete", "3")]


def test_manage_target_keeps_spaces():
    recorder = RecordingIntake()
    run(Runtime(intake_obj=recorder), "pause 每天 背单词")
    assert recorder.calls == [("pause", "每天 背单词")]


def test_manage_without_target_returns_hint():
    assert run(Runtime(intake_obj=RecordingIntake()), "pause") == "用法：/remind pause <编号或事项名>"


def test_manage_round_trip_on_real_intake(store, real_intake):
    runtime = Runtime(store=store, intake_obj=real_intake)
    run(runtime, "add 运动 08:00 daily")
    item = store.list()[0]

    assert run(runtime, f"pause {item.id}") == "已暂停：运动"
    assert store.get(item.id).paused is True
    assert run(runtime, f"resume {item.id}") == "已恢复：运动"
    assert store.get(item.id).paused is False
    assert run(runtime, f"done {item.id}") == "已标记完成：运动"
    assert store.get(item.id).last_result == "done"
    assert run(runtime, f"del {item.id}") == "已删除：运动"
    assert store.list() == ()


def test_manage_unknown_target_reports_question(store, real_intake):
    text = run(Runtime(store=store, intake_obj=real_intake), "pause 不存在的提醒")
    assert text == intake.QUESTION_TARGET_MISSING


def test_manage_failure_is_reported(store):
    class Broken:
        def manage(self, action, target, *, request=None, now=None):
            return intake.IntakeOutcome(intake.STATUS_FAILED, reason="store_failed")

    assert run(Runtime(intake_obj=Broken()), "pause 1") == "操作失败（详见日志）"


# ───────────────────────────── fire ─────────────────────────────


def test_fire_delegates_and_reports_receipt(store, real_intake):
    run(Runtime(store=store, intake_obj=real_intake), "add 关火 2026-03-12 08:00 once")
    engine = FakeEngine("submitted")
    text = run(Runtime(store=store, intake_obj=real_intake, engine=engine), "fire 1")
    assert engine.calls == ["1"]
    assert text == "#1：已递交宿主主动回合，结果未回（未确认送达）"


def test_fire_never_reports_success_for_unknown_receipt(store, real_intake):
    run(Runtime(store=store, intake_obj=real_intake), "add 关火 2026-03-12 08:00 once")
    engine = FakeEngine("weird_status")
    text = run(Runtime(store=store, intake_obj=real_intake, engine=engine), "fire 1")
    assert "未确认送达" in text and "已送达" not in text


def test_fire_known_receipts_are_translated(store, real_intake):
    run(Runtime(store=store, intake_obj=real_intake), "add 关火 2026-03-12 08:00 once")
    for status, expected in (("paused", "已暂停"), ("delivered", "已送达"),
                             ("no_queue", "async_worker"), ("checking", "二级核查")):
        engine = FakeEngine(status)
        text = run(Runtime(store=store, intake_obj=real_intake, engine=engine), "fire 1")
        assert expected in text


def test_fire_unknown_target_does_not_touch_engine(store, real_intake):
    engine = FakeEngine()
    assert run(Runtime(store=store, intake_obj=real_intake, engine=engine), "fire 9") == "没有这条提醒：9"
    assert engine.calls == []


def test_fire_accepts_unique_subject(store, real_intake):
    run(Runtime(store=store, intake_obj=real_intake), "add 关火 2026-03-12 08:00 once")
    engine = FakeEngine()
    run(Runtime(store=store, intake_obj=real_intake, engine=engine), "fire 关火")
    assert engine.calls == ["1"]


def test_fire_ambiguous_subject_asks_for_id(store, real_intake):
    runtime = Runtime(store=store, intake_obj=real_intake)
    run(runtime, "add 关火 2026-03-12 08:00 once")
    run(runtime, "add 关火 2026-03-13 08:00 once")
    engine = FakeEngine()
    text = run(Runtime(store=store, intake_obj=real_intake, engine=engine), "fire 关火")
    assert "请用编号" in text
    assert engine.calls == []


def test_fire_argument_count_is_checked():
    engine = FakeEngine()
    assert run(Runtime(engine=engine), "fire") == "用法：/remind fire <编号>（一次只触发一条）"
    assert run(Runtime(engine=engine), "fire 1 2") == "用法：/remind fire <编号>（一次只触发一条）"
    assert engine.calls == []


def test_fire_engine_failure_is_isolated(store, real_intake):
    run(Runtime(store=store, intake_obj=real_intake), "add 关火 2026-03-12 08:00 once")
    engine = FakeEngine(error=RuntimeError("boom"))
    assert "命令执行失败" in run(Runtime(store=store, intake_obj=real_intake, engine=engine), "fire 1")


# ───────────────────────────── simulate ─────────────────────────────


def test_simulate_is_read_only(store, real_intake):
    runtime = Runtime(store=store, intake_obj=real_intake)
    run(runtime, "add 运动 08:00 daily")
    before = store.get("1")
    engine = FakeEngine()

    text = run(Runtime(store=store, intake_obj=real_intake, engine=engine), "simulate 1")
    assert "模拟（只读预览，不发送、不改状态）" in text
    assert "状态：启用" in text
    assert f"今日（{TODAY}）已处理：否" in text
    assert "关联词表：" in text
    assert engine.calls == []
    assert store.get("1") == before


def test_simulate_reports_today_handled(store, real_intake):
    runtime = Runtime(store=store, intake_obj=real_intake)
    run(runtime, "add 运动 08:00 daily")
    store.mark_handled("1", TODAY, "sent")
    text = run(Runtime(store=store, intake_obj=real_intake), "sim 1")
    assert f"今日（{TODAY}）已处理：是" in text


def test_simulate_prefers_injected_callback(store, real_intake):
    run(Runtime(store=store, intake_obj=real_intake), "add 运动 08:00 daily")
    seen: list[str] = []

    def simulate(reminder_id: str) -> str:
        seen.append(reminder_id)
        return "外部模拟结果"

    assert run(Runtime(store=store, intake_obj=real_intake, simulate=simulate), "simulate 1") == "外部模拟结果"
    assert seen == ["1"]


def test_simulate_callback_failure_is_isolated(store, real_intake):
    run(Runtime(store=store, intake_obj=real_intake), "add 运动 08:00 daily")

    def simulate(reminder_id: str) -> str:
        raise RuntimeError("boom")

    assert run(Runtime(store=store, intake_obj=real_intake, simulate=simulate), "simulate 1") == "模拟失败（详见日志）"


def test_simulate_argument_and_target_errors(store, real_intake):
    runtime = Runtime(store=store, intake_obj=real_intake)
    assert run(runtime, "simulate") == "用法：/remind simulate <编号>"
    assert run(runtime, "simulate 9") == "没有这条提醒：9"


def test_simulate_without_store_reports_inactive():
    assert "未激活" in run(Runtime(), "simulate 1")


# ───────────────────────────── 幂等去重与澄清互斥 ─────────────────────────────


def test_add_same_entrustment_twice_creates_one_card(store, real_intake):
    """同一托付（相同事项 + 相同时间锚点）重复提交只留一张卡，且不再写盘。"""
    runtime = Runtime(store=store, intake_obj=real_intake)
    first = run(runtime, "add 背单词 2026-03-12 09:00 once")
    assert "已记下提醒：背单词（单次 2026-03-12 09:00）" in first
    before = store.path.read_text(encoding="utf-8")

    second = run(runtime, "add 背单词 2026-03-12 09:00 once")
    assert "提醒已存在" in second and "已记下" not in second
    assert store.path.read_text(encoding="utf-8") == before  # 未新建、next_id 不递增

    item, = store.list(include_archived=True)
    assert (item.id, item.text, item.date, item.time, item.repeat) == (
        "1", "背单词", "2026-03-12", "09:00", "once")
    raw = yaml.safe_load(before)
    assert set(raw) == {"next_id", "reminders", "pending"}
    assert raw["next_id"] == 2 and raw["pending"] is None
    row, = raw["reminders"]
    assert set(row) == {
        "id", "text", "date", "time", "repeat", "weekdays", "keywords", "paused",
        "archived", "last_handled", "last_result", "ignored_count",
    }


def test_add_highly_overlapping_subject_reuses_the_original_card(store, real_intake):
    """高度重合的事项复用原卡；时间锚点或事项不同才允许新建。"""
    runtime = Runtime(store=store, intake_obj=real_intake)
    assert "已记下提醒：提交项目周报（单次 2026-03-12 09:00）" in run(
        runtime, "add 提交项目周报 2026-03-12 09:00 once")
    before = store.path.read_text(encoding="utf-8")

    text = run(runtime, "add 提醒我提交项目周报表 2026-03-12 09:00 once")
    assert "提醒已存在" in text and "已记下" not in text
    assert store.path.read_text(encoding="utf-8") == before
    item, = store.list(include_archived=True)
    assert (item.id, item.text, item.date, item.time) == ("1", "提交项目周报", "2026-03-12", "09:00")

    # 去重不得误并：换一天或换一件事仍是新卡。
    assert "已记下提醒" in run(runtime, "add 提交项目周报 2026-03-13 09:00 once")
    assert "已记下提醒" in run(runtime, "add 喝水 2026-03-12 09:00 once")
    assert len(store.list(include_archived=True)) == 3


def test_add_is_blocked_while_a_clarification_is_pending(store, real_intake):
    """存在未决澄清时 /remind add 不建卡，也不覆盖已发出的问题。"""
    runtime = Runtime(store=store, intake_obj=real_intake)
    pending = PendingClarification(text="提醒我喝水", question="想让我几点提醒？",
                                   created_at=NOW.isoformat(timespec="seconds"))
    store.set_pending(pending)

    text = run(runtime, "add 关火 2026-03-12 08:00 once")
    assert "上一项托付尚未澄清" in text and pending.question in text
    assert "已记下" not in text
    assert store.list(include_archived=True) == ()
    assert store.pending == pending  # 原问题原样保留
    assert "待澄清托付：有" in run(runtime, "status")
    raw = yaml.safe_load(store.path.read_text(encoding="utf-8"))
    assert raw["reminders"] == [] and raw["next_id"] == 1
    assert raw["pending"] == {"text": "提醒我喝水", "question": "想让我几点提醒？",
                              "created_at": "2026-03-11T09:00:00", "reminder_id": None}

    # 澄清结清后同一命令照常建卡，互斥不会变成永久拦截。
    store.set_pending(None)
    assert "已记下提醒：关火（单次 2026-03-12 08:00）" in run(runtime, "add 关火 2026-03-12 08:00 once")
    assert store.pending is None


def test_subcommands_keep_working_with_dedup_and_pending_guards(store, real_intake):
    """既有 status/list/pause/resume/done/del/fire/simulate 行为不回归。"""
    runtime = Runtime(store=store, intake_obj=real_intake)
    assert "已记下周期习惯" in run(runtime, "add 运动 08:00 daily")
    assert "已记下提醒" in run(runtime, "add 关火 2026-03-12 08:00 once")
    assert "未归档 2 条（单次 1 / 周期 1）" in run(runtime, "status")
    listed = run(runtime, "list")
    assert "#1 [启用] 每日 08:00 运动" in listed and "#2 [启用] 单次 2026-03-12 08:00 关火" in listed

    assert run(runtime, "pause 1") == "已暂停：运动"
    assert run(runtime, "resume 1") == "已恢复：运动"
    engine = FakeEngine("submitted")
    with_engine = Runtime(store=store, intake_obj=real_intake, engine=engine)
    assert "未确认送达" in run(with_engine, "fire 1")
    assert engine.calls == ["1"]
    assert "模拟（只读预览，不发送、不改状态）" in run(with_engine, "simulate 2")

    assert run(runtime, "done 2") == "已标记完成：关火"
    assert run(runtime, "del 1") == "已删除：运动"
    assert store.list() == ()


# ───────────────────────────── 入口契约 ─────────────────────────────


def test_runtime_contract_is_documented():
    """入口适配契约必须在模块文档里写明，避免 runtime.py 落地时猜接口。"""
    doc = commands.__doc__ or ""
    for name in ("store", "intake", "engine", "manual_add", "manage", "fire", "simulate"):
        assert name in doc


def test_handle_command_always_returns_text():
    for args in ("", "status", "list", "add", "fire", "simulate", "pause"):
        assert isinstance(commands.handle_command(SimpleNamespace(), args), str)


def test_status_and_list_show_awaiting_response_state(store, real_intake):
    """P1-6：/remind status 与 /remind list 清晰展示「等待确认是否暂停」状态。"""
    runtime = Runtime(store=store, intake_obj=real_intake)
    run(runtime, "add 运动 08:00 daily")
    store.update("1", last_handled=TODAY, last_result="asked", ignored_count=2)

    status_text = run(runtime, "status")
    list_text = run(runtime, "list")
    assert "等待确认是否暂停：1 条" in status_text
    assert "[等待确认是否暂停]" in list_text
