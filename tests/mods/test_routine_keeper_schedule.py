"""M5 ``routine_keeper`` · Stage 2 确定性时间解析与调度底座（纯离线、纯函数）。

口径：
- 固定时钟（``NOW`` = 2026-03-11 周三 09:00），全部用例零时钟依赖；
- 零真实网络 / 零真实 LLM / 零真实 embedding / 零文件 IO（本模块不碰磁盘）；
- 只读 ``mods/routine_keeper/schedule.py`` 源码；**不依赖并行开发的 ``state.py`` / ``params.py``**。
"""

from __future__ import annotations

import ast
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from mods.routine_keeper import schedule as rk

MODULE_PATH = Path(__file__).resolve().parents[2] / "mods" / "routine_keeper" / "schedule.py"

#: 固定「现在」：2026-03-11（周三）09:00。
NOW = datetime(2026, 3, 11, 9, 0)

#: 源码里不得出现的联网 / 线程 / 子进程 / 模型符号（纯文本扫描）。
_FORBIDDEN_SOURCE_TOKENS = (
    "socket",
    "urllib",
    "requests",
    "http.client",
    "subprocess",
    "threading",
    "start_new_thread",
    "multiprocessing",
    "asyncio",
    "os.system",
    "popen",
    "openai",
    "httpx",
)


# ───────────────────────────── 源码护栏 ─────────────────────────────


def test_source_has_no_network_or_model_symbols():
    source = MODULE_PATH.read_text(encoding="utf-8")
    for token in _FORBIDDEN_SOURCE_TOKENS:
        assert token not in source, f"schedule.py 不得出现 {token}"


def test_module_imports_only_stdlib_and_no_sibling_state():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
            assert node.level == 0, "schedule.py 不得相对 import 并行开发的 state.py / params.py"
    assert imported <= {"re", "dataclasses", "datetime", "math", "__future__"}


# ───────────────────────────── 解析：主链路 ─────────────────────────────


@pytest.mark.parametrize(
    "text, kind, day, hour, minute, weekdays",
    [
        ("今天下午3点提醒我", rk.KIND_ONCE, date(2026, 3, 11), 15, 0, ()),
        ("今晚8点", rk.KIND_ONCE, date(2026, 3, 11), 20, 0, ()),
        ("明天早上7点半", rk.KIND_ONCE, date(2026, 3, 12), 7, 30, ()),
        ("明早7点", rk.KIND_ONCE, date(2026, 3, 12), 7, 0, ()),
        ("后天晚上9点", rk.KIND_ONCE, date(2026, 3, 13), 21, 0, ()),
        ("大后天上午8点", rk.KIND_ONCE, date(2026, 3, 14), 8, 0, ()),
        ("2026年3月20日下午2点", rk.KIND_ONCE, date(2026, 3, 20), 14, 0, ()),
        ("3月20日 14:30", rk.KIND_ONCE, date(2026, 3, 20), 14, 30, ()),
        ("2026-04-01 09:15", rk.KIND_ONCE, date(2026, 4, 1), 9, 15, ()),
        ("周五下午5点", rk.KIND_ONCE, date(2026, 3, 13), 17, 0, ()),
        ("每天早上7点", rk.KIND_DAILY, None, 7, 0, (1, 2, 3, 4, 5, 6, 7)),
        ("工作日早上7点", rk.KIND_WORKDAYS, None, 7, 0, (1, 2, 3, 4, 5)),
        ("周末上午10点", rk.KIND_WEEKENDS, None, 10, 0, (6, 7)),
        ("每周一三五晚上8点", rk.KIND_WEEKLY, None, 20, 0, (1, 3, 5)),
    ],
)
def test_parse_time_expression_ok(text, kind, day, hour, minute, weekdays):
    result = rk.parse_time_expression(text, NOW)
    assert result.ok is True
    assert result.need_ask is False
    spec = result.spec
    assert spec is not None
    assert spec.kind == kind
    assert spec.date == day
    assert (spec.hour, spec.minute) == (hour, minute)
    assert spec.weekdays == weekdays


@pytest.mark.parametrize(
    "text, minutes",
    [("10分钟后", 10), ("半小时后", 30), ("1小时30分钟后", 90), ("两小时后", 120)],
)
def test_parse_relative_duration(text, minutes):
    result = rk.parse_time_expression(text, NOW)
    assert result.ok is True
    assert rk.once_fire_at(result.spec) == NOW + timedelta(minutes=minutes)


def test_parse_is_deterministic_and_accepts_epoch():
    first = rk.parse_time_expression("明天早上7点半", NOW)
    second = rk.parse_time_expression("明天早上7点半", int(NOW.timestamp()))
    assert first == second


# ───────────────────────────── 解析：拿不准就追问 ─────────────────────────────


@pytest.mark.parametrize(
    "text, reason",
    [
        ("3点提醒我", rk.ASK_AMBIGUOUS_TIME),
        ("晚上12点提醒我", rk.ASK_AMBIGUOUS_TIME),
        ("今天提醒我", rk.ASK_MISSING_TIME),
        ("明天中午", rk.ASK_MISSING_TIME),
        ("9点半", rk.ASK_AMBIGUOUS_TIME),
        ("9:30", rk.ASK_MISSING_ANCHOR),
        ("2月30日下午3点", rk.ASK_INVALID_DATE),
        ("今天上午8点", rk.ASK_EXPIRED),
        ("昨天上午10点", rk.ASK_EXPIRED),
        ("周三上午8点", rk.ASK_WEEKDAY_PASSED),
        ("每周一今天下午3点", rk.ASK_CONFLICT),
        ("0分钟后", rk.ASK_UNKNOWN),
        ("50000分钟后", rk.ASK_OUT_OF_RANGE),
        ("10秒后", rk.ASK_MISSING_TIME),
    ],
)
def test_parse_need_ask(text, reason):
    result = rk.parse_time_expression(text, NOW)
    assert result.ok is False
    assert result.need_ask is True
    assert result.spec is None
    assert result.reason == reason


@pytest.mark.parametrize("text", [None, 123, "", "   "])
def test_parse_invalid_input(text):
    result = rk.parse_time_expression(text, NOW)
    assert result.ok is False
    assert result.reason == rk.ASK_INVALID_INPUT


def test_expired_once_is_not_rolled_to_tomorrow():
    result = rk.parse_time_expression("今天上午8点", NOW)
    assert result.reason == rk.ASK_EXPIRED
    assert result.spec is None


# ───────────────────────────── 结构化入口 ─────────────────────────────


def test_build_spec_once_ok_and_expired():
    ok = rk.build_spec(rk.KIND_ONCE, now=NOW, hour=10, minute=30, date="2026-03-12")
    assert ok.ok is True
    assert ok.spec.date == date(2026, 3, 12)
    expired = rk.build_spec(rk.KIND_ONCE, now=NOW, hour=8, minute=0, date=date(2026, 3, 11))
    assert expired.reason == rk.ASK_EXPIRED


@pytest.mark.parametrize(
    "kwargs, reason",
    [
        ({"kind": rk.KIND_ONCE, "hour": 10, "minute": 0}, rk.ASK_MISSING_ANCHOR),
        ({"kind": rk.KIND_ONCE, "hour": 10, "minute": 0, "date": "2026-02-30"},
         rk.ASK_INVALID_DATE),
        ({"kind": rk.KIND_WEEKLY, "hour": 10, "minute": 0}, rk.ASK_MISSING_ANCHOR),
        ({"kind": rk.KIND_WEEKLY, "hour": 10, "minute": 0, "weekdays": (0,)},
         rk.ASK_MISSING_ANCHOR),
        ({"kind": rk.KIND_DAILY, "hour": True, "minute": 0}, rk.ASK_MISSING_TIME),
        ({"kind": rk.KIND_DAILY, "hour": 24, "minute": 0}, rk.ASK_INVALID_TIME),
        ({"kind": "hourly", "hour": 10, "minute": 0}, rk.ASK_INVALID_INPUT),
    ],
)
def test_build_spec_need_ask(kwargs, reason):
    result = rk.build_spec(now=NOW, **kwargs)
    assert result.ok is False
    assert result.reason == reason


def test_normalize_weekdays():
    assert rk.normalize_weekdays(("三", "一", "一")) == (1, 3)
    assert rk.normalize_weekdays(["周一", "星期日"]) == (1, 7)
    assert rk.normalize_weekdays([1, 7]) == (1, 7)
    assert rk.normalize_weekdays([]) is None
    assert rk.normalize_weekdays(["八"]) is None


# ───────────────────────────── 调度：单次 ─────────────────────────────


def _once(hour=10, minute=0, day=date(2026, 3, 11)):
    result = rk.build_spec(rk.KIND_ONCE, now=NOW, hour=hour, minute=minute, date=day)
    assert result.ok is True
    return result.spec


def test_once_not_yet_then_due_then_delivered():
    spec = _once()
    assert rk.evaluate_due(spec, datetime(2026, 3, 11, 9, 59)).reason == rk.NOT_YET
    decision = rk.evaluate_due(spec, datetime(2026, 3, 11, 10, 0))
    assert decision.fire is True
    assert decision.reason == rk.DUE
    assert decision.fire_at == datetime(2026, 3, 11, 10, 0)
    delivered = rk.evaluate_due(spec, datetime(2026, 3, 11, 10, 5), once_delivered=True)
    assert delivered.fire is False
    assert delivered.reason == rk.ALREADY_FIRED


def test_once_penetrates_sleep_silence():
    decision = rk.evaluate_due(spec=_once(), now=datetime(2026, 3, 11, 10, 0), sleeping=True)
    assert decision.fire is True
    assert decision.penetrate_sleep is True


def test_once_only_applies_on_target_day():
    spec = _once()
    assert rk.day_applies(spec, date(2026, 3, 11)) is True
    assert rk.day_applies(spec, date(2026, 3, 12)) is False


# ───────────────────────────── 调度：周期 ─────────────────────────────


def _cycle(kind, hour=7, minute=0, weekdays=None):
    result = rk.build_spec(kind, now=NOW, hour=hour, minute=minute, weekdays=weekdays)
    assert result.ok is True
    return result.spec


def test_daily_fires_once_per_day():
    spec = _cycle(rk.KIND_DAILY)
    early = rk.evaluate_due(spec, datetime(2026, 3, 11, 6, 59))
    assert early.fire is False and early.reason == rk.NOT_YET
    due = rk.evaluate_due(spec, datetime(2026, 3, 11, 7, 0))
    assert due.fire is True and due.reason == rk.DUE and due.catchup is False
    again = rk.evaluate_due(spec, datetime(2026, 3, 11, 20, 0), last_fired_day=date(2026, 3, 11))
    assert again.fire is False and again.reason == rk.ALREADY_FIRED


def test_daily_wake_up_catchup_same_day_only():
    spec = _cycle(rk.KIND_DAILY)
    deferred = rk.evaluate_due(spec, datetime(2026, 3, 11, 8, 0), sleeping=True)
    assert deferred.fire is False and deferred.reason == rk.SLEEP_DEFERRED
    awake = rk.evaluate_due(spec, datetime(2026, 3, 11, 11, 0))
    assert awake.fire is True and awake.catchup is True
    # 跨日不重复追发：昨天漏发不会在今天补发两次，今天只判今天这一次。
    next_day = rk.evaluate_due(spec, datetime(2026, 3, 12, 6, 0),
                               last_fired_day=date(2026, 3, 10))
    assert next_day.fire is False and next_day.reason == rk.NOT_YET


def test_workdays_default_weekend_rule():
    spec = _cycle(rk.KIND_WORKDAYS)
    assert rk.day_applies(spec, date(2026, 3, 11)) is True          # 周三
    assert rk.day_applies(spec, date(2026, 3, 14)) is False         # 周六
    assert rk.evaluate_due(spec, datetime(2026, 3, 14, 8, 0)).reason == rk.NOT_TODAY


def test_workdays_calendar_override():
    spec = _cycle(rk.KIND_WORKDAYS)
    holiday = {"date": "2026-03-11", "day_kind": "holiday"}
    assert rk.day_applies(spec, date(2026, 3, 11), holiday) is False
    makeup = {"date": "2026-03-14", "day_kind": "makeup_workday"}
    assert rk.day_applies(spec, date(2026, 3, 14), makeup) is True
    stale = {"date": "2026-03-10", "is_rest_day": True}
    assert rk.calendar_rest_override(date(2026, 3, 11), stale) is None
    assert rk.day_applies(spec, date(2026, 3, 11), stale) is True


def test_weekends_calendar_override():
    spec = _cycle(rk.KIND_WEEKENDS)
    assert rk.day_applies(spec, date(2026, 3, 14)) is True
    assert rk.day_applies(spec, date(2026, 3, 14), {"date": "2026-03-14",
                                                    "is_rest_day": False}) is False
    assert rk.day_applies(spec, date(2026, 3, 11), {"date": "2026-03-11",
                                                    "day_kind": "holiday"}) is True


def test_weekly_ignores_calendar_and_uses_explicit_weekdays():
    spec = _cycle(rk.KIND_WEEKLY, weekdays=("一", "五"))
    assert rk.day_applies(spec, date(2026, 3, 13)) is True          # 周五
    assert rk.day_applies(spec, date(2026, 3, 12)) is False         # 周四
    assert rk.day_applies(spec, date(2026, 3, 13), {"date": "2026-03-13",
                                                     "is_rest_day": True}) is True


def test_max_lateness_blocks_stale_recurring():
    spec = _cycle(rk.KIND_DAILY)
    late = rk.evaluate_due(spec, datetime(2026, 3, 11, 20, 0), max_lateness_minutes=120)
    assert late.fire is False and late.reason == rk.TOO_LATE
    fresh = rk.evaluate_due(spec, datetime(2026, 3, 11, 8, 0), max_lateness_minutes=120)
    assert fresh.fire is True


def test_last_fired_day_accepts_iso_string():
    spec = _cycle(rk.KIND_DAILY)
    decision = rk.evaluate_due(spec, datetime(2026, 3, 11, 9, 0), last_fired_day="2026-03-11")
    assert decision.reason == rk.ALREADY_FIRED


# ───────────────────────────── 描述 ─────────────────────────────


@pytest.mark.parametrize(
    "text, expected",
    [
        ("明天早上7点半", "单次 2026-03-12 07:30"),
        ("每天早上7点", "每日 07:00"),
        ("工作日早上7点", "工作日 07:00"),
        ("周末上午10点", "周末 10:00"),
        ("每周一三五晚上8点", "每周一、三、五 20:00"),
    ],
)
def test_describe_spec(text, expected):
    result = rk.parse_time_expression(text, NOW)
    assert result.ok is True
    assert rk.describe_spec(result.spec) == expected
