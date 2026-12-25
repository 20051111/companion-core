"""M3-A `life_calendar` · Stage 1 底座：日历判定 / 农历 / 清单读写 / 参数（纯离线）。

口径：
- 全部用例走 ``tmp_path`` 隔离目录，**零真实网络 / 零真实 LLM / 零真实 embedding**；
  ``tests/conftest.py`` 已全局封禁 socket。
- 只读仓库内 ``mods/life_calendar/**`` 源码，**不触碰** ``memory/`` 与 ``data/``。
- 后续 Stage 只在本文件**追加**用例，不得删改已有断言。
"""

from __future__ import annotations

import ast
import json
import logging
from dataclasses import asdict
from datetime import date, datetime, time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import mods.life_calendar as lc_host
from mods.life_calendar import MOD_NAME
from mods.life_calendar import almanac as lc_almanac
from mods.life_calendar import events as lc_events
from mods.life_calendar import params as lc_params
from mods.life_calendar import rules as lc_rules
from mods.life_calendar import runtime as lc_runtime
from mods.life_calendar import vocab as lc_vocab

PACKAGE = Path(__file__).resolve().parents[1] / "mods" / "life_calendar"


# --------------------------------------------------------------------------- 夹具与工具


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """所有用例的工作目录都落在 ``tmp_path``，绝不写仓库内任何位置。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.WARNING)
    return caplog


def _warnings(caplog):
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- ① 节假日 / 调休判定


def test_day_kind_four_categories():
    """普通工作日 / 普通周末 / 法定节假日 / 调休补班 四类各一例。"""
    assert lc_almanac.day_kind("2026-03-11") == lc_almanac.DAY_KIND_WORKDAY
    assert lc_almanac.day_kind("2026-03-14") == lc_almanac.DAY_KIND_WEEKEND
    assert lc_almanac.day_kind("2026-10-01") == lc_almanac.DAY_KIND_HOLIDAY
    assert lc_almanac.day_kind("2026-02-28") == lc_almanac.DAY_KIND_MAKEUP_WORKDAY


def test_is_rest_day_matches_kind():
    """「是否按休息日作息」：节假日与周末为真，调休补班与工作日为假。"""
    assert lc_almanac.is_rest_day("2026-03-11") is False
    assert lc_almanac.is_rest_day("2026-03-14") is True
    assert lc_almanac.is_rest_day("2026-10-01") is True
    assert lc_almanac.is_rest_day("2026-02-28") is False
    # 周末落在法定假期内仍按节假日算
    assert lc_almanac.day_kind("2026-10-03") == lc_almanac.DAY_KIND_HOLIDAY
    assert lc_almanac.is_rest_day("2026-10-03") is True


def test_holiday_name_and_makeup_priority():
    assert lc_almanac.describe_date("2026-01-01")["holiday_name"] == "元旦"
    # 补班日落在周六：判工作日，且没有节假日名
    info = lc_almanac.describe_date("2026-02-28")
    assert info["day_kind"] == lc_almanac.DAY_KIND_MAKEUP_WORKDAY
    assert info["holiday_name"] is None
    assert info["weekday_name"] == "周六"


def test_day_kind_invalid_input_returns_none():
    assert lc_almanac.day_kind("not-a-date") is None
    assert lc_almanac.day_kind(None) is None
    assert lc_almanac.is_rest_day(12345) is None
    assert lc_almanac.describe_date("2026-13-45") is None


def test_describe_date_is_json_friendly():
    desc = lc_almanac.describe_date(date(2026, 10, 1))
    assert desc is not None
    payload = json.loads(json.dumps(desc.to_dict()))
    assert payload["date"] == "2026-10-01"
    assert payload["day_kind"] == lc_almanac.DAY_KIND_HOLIDAY
    assert payload["is_rest_day"] is True
    assert payload["weekday"] == 3
    assert payload["weekday_name"] == "周四"
    assert payload["lunar"]["month_name"]
    assert payload["lunar_text"]


def test_out_of_holiday_table_year_degrades_safely():
    """缺表年份安全降级：周末即休息日、无节假日、不抛异常。"""
    assert lc_almanac.day_kind("2035-03-14") == lc_almanac.DAY_KIND_WORKDAY
    assert lc_almanac.day_kind("2035-03-17") == lc_almanac.DAY_KIND_WEEKEND
    assert lc_almanac.is_rest_day("2035-03-17") is True
    assert lc_almanac.describe_date("2035-10-01")["holiday_name"] is None


# --------------------------------------------------------------------------- ② 农历换算


def test_solar_to_lunar_known_dates():
    """若干已知公历 ↔ 农历对应日。"""
    spring_2025 = lc_almanac.solar_to_lunar("2025-01-29")
    assert (spring_2025.year, spring_2025.month, spring_2025.day) == (2025, 1, 1)
    assert spring_2025.is_leap_month is False

    spring_2026 = lc_almanac.solar_to_lunar("2026-02-17")
    assert (spring_2026.year, spring_2026.month, spring_2026.day) == (2026, 1, 1)

    lantern = lc_almanac.solar_to_lunar("2025-02-12")
    assert (lantern.month, lantern.day) == (1, 15)

    dragon_boat = lc_almanac.solar_to_lunar("2025-05-31")
    assert (dragon_boat.month, dragon_boat.day) == (5, 5)

    mid_autumn = lc_almanac.solar_to_lunar("2025-10-06")
    assert (mid_autumn.month, mid_autumn.day) == (8, 15)

    assert lc_almanac.solar_to_lunar("1900-01-31").to_dict()["day_name"] == "初一"
    assert lc_almanac.solar_to_lunar("2025-01-29").month_name == "正月"
    assert lc_almanac.solar_to_lunar("2025-01-29").day_name == "初一"


def test_lunar_to_solar_roundtrip():
    for iso in ("2024-02-10", "2025-01-29", "2026-02-17", "2025-10-06", "2030-06-01"):
        lunar = lc_almanac.solar_to_lunar(iso)
        assert lunar is not None
        back = lc_almanac.lunar_to_solar(lunar.year, lunar.month, lunar.day, lunar.is_leap_month)
        assert back == date.fromisoformat(iso)


def test_leap_month_exists_and_roundtrips():
    """2023 年存在闰二月，闰月首日可双向换算。"""
    leap_first_days = []
    cursor = date(2023, 1, 1)
    while cursor.year == 2023:
        lunar = lc_almanac.solar_to_lunar(cursor)
        if lunar is not None and lunar.is_leap_month:
            leap_first_days.append((cursor, lunar))
        cursor = date.fromordinal(cursor.toordinal() + 1)
    assert leap_first_days, "2023 年应存在闰月"
    first_day, first_lunar = leap_first_days[0]
    assert first_lunar.month == 2
    assert first_lunar.day == 1
    assert first_lunar.month_name.startswith("闰")
    assert lc_almanac.lunar_to_solar(2023, 2, 1, True) == first_day
    # 无闰月的年份请求闰月 → None（不静默落到普通月）
    assert lc_almanac.lunar_to_solar(2024, 2, 1, True) is None


def test_lunar_out_of_range_returns_none():
    assert lc_almanac.solar_to_lunar("1899-12-31") is None
    assert lc_almanac.solar_to_lunar("2101-01-01") is None
    assert lc_almanac.solar_to_lunar("nonsense") is None
    assert lc_almanac.lunar_to_solar(1899, 1, 1) is None
    assert lc_almanac.lunar_to_solar(2100, 1, 1) is None
    assert lc_almanac.lunar_to_solar(2025, 13, 1) is None
    assert lc_almanac.lunar_to_solar(2025, 1, 0) is None
    assert lc_almanac.lunar_to_solar(2025, 1, 31) is None
    assert lc_almanac.lunar_to_solar(True, 1, 1) is None
    assert lc_almanac.lunar_to_solar("x", 1, 1) is None


def test_traditional_festivals():
    assert lc_almanac.traditional_festival("2025-01-29") == "春节"
    assert lc_almanac.traditional_festival("2025-01-28") == "除夕"
    assert lc_almanac.traditional_festival("2025-02-12") == "元宵节"
    assert lc_almanac.traditional_festival("2025-05-31") == "端午节"
    assert lc_almanac.traditional_festival("2025-10-06") == "中秋节"
    assert lc_almanac.traditional_festival("2025-12-31") == "跨年"
    assert lc_almanac.traditional_festival("2025-12-21") == "冬至"
    assert lc_almanac.traditional_festival("2026-03-11") is None
    assert lc_almanac.traditional_festival("nonsense") is None


# --------------------------------------------------------------------------- ③ 假期节点


def test_holiday_nodes():
    assert lc_almanac.holiday_nodes("2026-09-30") == (lc_almanac.NODE_HOLIDAY_EVE,)
    assert lc_almanac.holiday_nodes("2026-10-01") == (lc_almanac.NODE_HOLIDAY_FIRST_DAY,)
    assert lc_almanac.holiday_nodes("2026-10-03") == (lc_almanac.NODE_HOLIDAY_MIDDLE,)
    assert lc_almanac.holiday_nodes("2026-10-07") == (lc_almanac.NODE_HOLIDAY_LAST_DAY,)
    assert lc_almanac.holiday_nodes("2026-03-11") == ()
    assert lc_almanac.holiday_nodes("nonsense") == ()


def test_makeup_workday_can_be_holiday_eve():
    """调休补班日仍可同时是放假前夕（明天是假期首日）。"""
    assert lc_almanac.day_kind("2026-02-14") == lc_almanac.DAY_KIND_MAKEUP_WORKDAY
    assert lc_almanac.holiday_nodes("2026-02-14") == (lc_almanac.NODE_HOLIDAY_EVE,)
    assert lc_almanac.holiday_nodes("2026-02-15") == (lc_almanac.NODE_HOLIDAY_FIRST_DAY,)


# --------------------------------------------------------------------------- ④ 覆盖表生效


def test_override_mapping_takes_effect():
    overrides = {
        "holidays": {"2026-03-11": "自定义假"},
        "makeup_workdays": ["2026-03-14"],
        "cancel_holidays": ["2026-10-01"],
    }
    custom = lc_almanac.describe_date("2026-03-11", overrides)
    assert custom["day_kind"] == lc_almanac.DAY_KIND_HOLIDAY
    assert custom["holiday_name"] == "自定义假"
    assert custom["is_rest_day"] is True
    assert custom["overridden"] is True

    makeup = lc_almanac.describe_date("2026-03-14", overrides)
    assert makeup["day_kind"] == lc_almanac.DAY_KIND_MAKEUP_WORKDAY
    assert makeup["is_rest_day"] is False

    cancelled = lc_almanac.describe_date("2026-10-01", overrides)
    assert cancelled["day_kind"] == lc_almanac.DAY_KIND_WORKDAY
    assert cancelled["holiday_name"] is None
    assert cancelled["is_rest_day"] is False


def test_override_spans_and_illegal_entries():
    overrides = {
        "spans": [
            {"start": "2026-03-11", "end": "2026-03-13", "name": "公司年假"},
            {"start": "2026-04-10", "end": "2026-04-01", "name": "非法区间"},
            "不是映射",
        ],
        "holidays": {"乱写": "忽略", "13-45": "忽略"},
    }
    assert lc_almanac.day_kind("2026-03-11", overrides) == lc_almanac.DAY_KIND_HOLIDAY
    assert lc_almanac.holiday_nodes("2026-03-10", overrides) == (lc_almanac.NODE_HOLIDAY_EVE,)
    assert lc_almanac.holiday_nodes("2026-03-11", overrides) == (lc_almanac.NODE_HOLIDAY_FIRST_DAY,)
    assert lc_almanac.holiday_nodes("2026-03-12", overrides) == (lc_almanac.NODE_HOLIDAY_MIDDLE,)
    assert lc_almanac.holiday_nodes("2026-03-13", overrides) == (lc_almanac.NODE_HOLIDAY_LAST_DAY,)
    # 非法条目静默忽略，绝不抛异常
    assert lc_almanac.day_kind("2026-04-10", overrides) == lc_almanac.DAY_KIND_WORKDAY
    assert lc_almanac.day_kind("2026-03-11", "不是映射") == lc_almanac.DAY_KIND_WORKDAY


# --------------------------------------------------------------------------- ⑤ params.yaml


def test_params_missing_file_generates_template(tmp_path):
    target = tmp_path / "modsdata" / "life_calendar" / "params.yaml"
    assert not target.exists()
    result = lc_params.load_params(target)
    assert result == lc_params.DEFAULTS
    assert target.exists()
    parsed = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert parsed == asdict(lc_params.DEFAULTS)
    assert "# " in target.read_text(encoding="utf-8")


def test_params_valid_values_are_honored(tmp_path):
    target = _write(tmp_path / "params.yaml", "event_lead_days: 5\nmax_upcoming_events: 2\nenable_lunar: false\n")
    result = lc_params.load_params(target)
    assert result.event_lead_days == 5
    assert result.max_upcoming_events == 2
    assert result.enable_lunar is False
    assert result.holiday_lead_days == lc_params.DEFAULTS.holiday_lead_days


def test_params_unknown_key_logs_key_name_only(tmp_path, logs):
    target = _write(tmp_path / "params.yaml", "secret_token: super-secret-value\nenable_holidays: true\n")
    result = lc_params.load_params(target)
    assert result == lc_params.Params(enable_holidays=True)
    records = _warnings(logs)
    assert records, "未知键应记 1 条 WARNING"
    joined = "\n".join(record.getMessage() for record in records)
    assert "secret_token" in joined
    assert "super-secret-value" not in joined


def test_params_illegal_values_fall_back(tmp_path, logs):
    target = _write(
        tmp_path / "params.yaml",
        "event_lead_days: 999\ncarry_turns: true\nenable_lunar: 1\n",
    )
    result = lc_params.load_params(target)
    assert result == lc_params.DEFAULTS
    joined = "\n".join(record.getMessage() for record in _warnings(logs))
    for key in ("event_lead_days", "carry_turns", "enable_lunar"):
        assert key in joined


def test_params_broken_file_not_overwritten(tmp_path, logs):
    broken = "{{{ not yaml at all\n"
    target = _write(tmp_path / "params.yaml", broken)
    result = lc_params.load_params(target)
    assert result == lc_params.DEFAULTS
    assert target.read_text(encoding="utf-8") == broken
    assert _warnings(logs)


def test_params_top_level_not_mapping(tmp_path, logs):
    target = _write(tmp_path / "params.yaml", "- 1\n- 2\n")
    assert lc_params.load_params(target) == lc_params.DEFAULTS
    assert _warnings(logs)


# --------------------------------------------------------------------------- ⑥ events.yaml 增删改查


def test_events_add_list_update_remove(tmp_path):
    target = tmp_path / "events.yaml"

    added = lc_events.add_event(
        target, name="用户生日", kind="annual", date="1998-05-20", note="蛋糕", major=True
    )
    assert added.ok is True
    assert added.event is not None
    event_id = added.event.id

    listed = lc_events.list_events(target)
    assert len(listed) == 1
    assert listed[0].name == "用户生日"
    assert listed[0].major is True
    assert listed[0].date == date(1998, 5, 20)

    updated = lc_events.update_event(target, event_id, name="用户生日（新）", major=False)
    assert updated.ok is True
    after = lc_events.list_events(target)
    assert after[0].name == "用户生日（新）"
    assert after[0].major is False
    assert after[0].note == "蛋糕"

    removed = lc_events.remove_event(target, event_id)
    assert removed.ok is True
    assert lc_events.list_events(target) == ()


def test_events_missing_file_is_empty_and_not_created(tmp_path):
    target = tmp_path / "events.yaml"
    assert lc_events.load_events(target) == ()
    assert not target.exists()


def test_events_add_rejects_illegal_input(tmp_path):
    target = tmp_path / "events.yaml"
    assert lc_events.add_event(target, name="", kind="annual", date="2026-01-01").ok is False
    assert lc_events.add_event(target, name="x", kind="weekly", date="2026-01-01").ok is False

    bad_date = lc_events.add_event(target, name="坏日期", kind="single", date="2026-13-45")
    assert bad_date.ok is False
    assert "日期" in bad_date.reason

    bad_range = lc_events.add_event(
        target, name="坏区间", kind="range", date="2026-05-10", end_date="2026-05-01"
    )
    assert bad_range.ok is False
    assert "结束日期" in bad_range.reason

    assert lc_events.add_event(target, name="x", kind="single", date="2026-01-01", major="yes").ok is False
    assert lc_events.load_events(target) == ()


def test_events_id_conflict_and_bad_id(tmp_path):
    target = tmp_path / "events.yaml"
    first = lc_events.add_event(
        target, name="生日", kind="annual", date="05-20", event_id="bday"
    )
    assert first.ok is True
    conflict = lc_events.add_event(
        target, name="另一个生日", kind="annual", date="06-20", event_id="bday"
    )
    assert conflict.ok is False
    assert "bday" in conflict.reason
    assert len(lc_events.load_events(target)) == 1

    bad_id = lc_events.add_event(
        target, name="坏 id", kind="annual", date="05-20", event_id="bad id!"
    )
    assert bad_id.ok is False
    assert "id" in bad_id.reason

    assert lc_events.remove_event(target, "不存在").ok is False
    assert lc_events.update_event(target, "不存在", name="x").ok is False


def test_events_annual_rolls_across_years(tmp_path):
    target = tmp_path / "events.yaml"
    assert lc_events.add_event(
        target, name="生日", kind="annual", date="05-20", event_id="bday"
    ).ok is True
    events = lc_events.load_events(target)

    today = date(2026, 12, 20)
    found = lc_events.upcoming_occurrences(events, today, days=200)
    assert len(found) == 1
    assert found[0].start == date(2027, 5, 20)
    assert found[0].days_until == (date(2027, 5, 20) - today).days

    # annual 永不归档
    assert lc_events.is_archived(events[0], today) is False
    assert lc_events.active_events(events, today) == events


def test_events_annual_leap_day_falls_back(tmp_path):
    target = tmp_path / "events.yaml"
    assert lc_events.add_event(
        target, name="闰日纪念", kind="annual", date="02-29", event_id="leap"
    ).ok is True
    events = lc_events.load_events(target)
    found = lc_events.upcoming_occurrences(events, date(2025, 1, 1), days=60)
    assert len(found) == 1
    assert found[0].start == date(2025, 2, 28)


def test_events_single_and_range_archiving(tmp_path):
    target = tmp_path / "events.yaml"
    assert lc_events.add_event(
        target, name="旧考试", kind="single", date="2020-01-01", event_id="old"
    ).ok is True
    assert lc_events.add_event(
        target, name="旧出差", kind="range", date="2020-03-01", end_date="2020-03-05", event_id="old_range"
    ).ok is True
    assert lc_events.add_event(
        target, name="新考试", kind="single", date="2026-03-20", event_id="new"
    ).ok is True

    events = lc_events.load_events(target)
    today = date(2026, 3, 11)
    active = lc_events.active_events(events, today)
    archived = lc_events.archived_events(events, today)
    assert {event.id for event in active} == {"new"}
    assert {event.id for event in archived} == {"old", "old_range"}
    assert lc_events.upcoming_occurrences(events, today, days=30)[0].event.id == "new"


def test_events_range_ongoing(tmp_path):
    target = tmp_path / "events.yaml"
    assert lc_events.add_event(
        target, name="出差", kind="range", date="2026-03-10", end_date="2026-03-20", event_id="trip"
    ).ok is True
    events = lc_events.load_events(target)
    found = lc_events.upcoming_occurrences(events, date(2026, 3, 12), days=2)
    assert len(found) == 1
    assert found[0].ongoing is True
    assert found[0].days_until == 0
    assert found[0].is_today is True


def test_events_broken_file_returns_empty(tmp_path, logs):
    broken = "events: [\n"
    target = _write(tmp_path / "events.yaml", broken)
    assert lc_events.load_events(target) == ()
    assert target.read_text(encoding="utf-8") == broken
    assert _warnings(logs)


def test_events_top_level_and_entries_validation(tmp_path):
    not_mapping = _write(tmp_path / "a.yaml", "- 1\n- 2\n")
    assert lc_events.load_events(not_mapping) == ()

    mixed = _write(
        tmp_path / "b.yaml",
        "events:\n"
        "  - id: ok\n    name: 正常\n    kind: annual\n    date: '05-20'\n"
        "  - id: bad\n    name: ''\n    kind: annual\n    date: '05-20'\n"
        "  - id: ok\n    name: 重复\n    kind: annual\n    date: '06-20'\n",
    )
    loaded = lc_events.load_events(mixed)
    assert len(loaded) == 1
    assert loaded[0].id == "ok"


def test_events_upcoming_helper_edges():
    event = lc_events.Event(id="x", name="x", kind="single", date=date(2026, 3, 20))
    assert lc_events.upcoming_occurrences((event,), "2026-03-11") == ()
    assert lc_events.upcoming_occurrences((event,), date(2026, 3, 11), days=-1) == ()
    assert lc_events.upcoming_events((event,), date(2026, 3, 11), days=30) == (event,)
    assert lc_events.window_end(date(2026, 3, 11), 2) == date(2026, 3, 13)


# --------------------------------------------------------------------------- ⑦ 源码纪律


_FORBIDDEN_SOURCE_TOKENS = (
    "subprocess",
    "threading",
    "multiprocessing",
    "asyncio",
    "concurrent",
    "socket",
    "urllib",
    "requests",
    "http.client",
    "os.system",
    "popen",
    "start_new_thread",
    "import app",
    "from app",
    "weather_sense",
    "mood_climate",
    "sleep_rhythm",
    "night_digest",
    "emoji_tone",
)

_FORBIDDEN_MODULE_LEVEL_CALLS = {
    "open",
    "read_text",
    "write_text",
    "read_bytes",
    "write_bytes",
    "mkdir",
    "unlink",
    "rmdir",
    "replace",
    "safe_load",
    "safe_dump",
    "Path",
    "system",
    "popen",
    "Popen",
    "run",
    "Thread",
    "urlopen",
    "connect",
}


def _module_level_call_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            func = sub.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def test_package_skeleton_is_import_only():
    assert MOD_NAME == "life_calendar"
    source = (PACKAGE / "__init__.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imports = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
    assert imports == [], "本阶段包骨架不得 import 任何模块（模块级零 IO）"


def test_sources_have_no_forbidden_tokens():
    files = sorted(PACKAGE.glob("*.py"))
    assert files, "mods/life_calendar 下应存在源码"
    for path in files:
        text = path.read_text(encoding="utf-8")
        lowered = text.lower()
        for token in _FORBIDDEN_SOURCE_TOKENS:
            assert token.lower() not in lowered, f"{path.name} 不得出现 {token}"


def test_sources_have_no_module_level_io():
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        hits = _module_level_call_names(tree) & _FORBIDDEN_MODULE_LEVEL_CALLS
        assert not hits, f"{path.name} 模块级不得执行 IO / 后台调用：{sorted(hits)}"


def test_sources_do_not_import_host_or_siblings():
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("app", "mods.")), f"{path.name} 不得 import {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith(("app", "mods.")), f"{path.name} 不得 import {module}"
                assert node.level == 0, f"{path.name} 不得使用相对 import 兄弟 mod"


# =========================================================================== Stage 2 · 宿主挂钩 / 按需 / 引信
#
# 口径：全部用例 ``tmp_path`` + Fake view / peer / rule handle；零真实网络、零真实 LLM、
# 零真实 embedding；绝不读写仓库内真实的 ``memory/`` / ``data/`` / ``modsdata/``。
# 仓库根一律被替换成 ``tmp_path``，运行态只落在 ``tmp_path/modsdata/life_calendar/``。

#: 固定「现在」（秒），引信与冷却断言用。
NOW = 1_800_000_000


def _data_dir(tmp_path: Path) -> Path:
    return tmp_path / "modsdata" / "life_calendar"


def _turn(msg_ids=(1,), now=NOW):
    """最小回合对象（与宿主 ``TurnInfo`` 同字段：``msg_ids`` / ``text`` / ``now``）。"""
    return SimpleNamespace(msg_ids=tuple(msg_ids), text="今天几号", now=now)


def _hit(rule_id=None):
    """最小规则命中对象（与宿主 ``RuleHit`` 同字段）。"""
    return SimpleNamespace(
        owner="life_calendar",
        rule_id=lc_vocab.RULE_ID if rule_id is None else rule_id,
        carried=False,
        fragment=None,
    )


class _RecordingPeer:
    """只记录投递的假协作口；``error`` 非空时 ``publish`` 抛异常。"""

    def __init__(self, error=None):
        self.error = error
        self.events = []

    def publish(self, name, payload):
        if self.error is not None:
            raise self.error
        self.events.append((name, payload))


class _RecordingRuleHandle:
    """与宿主 ``RuleHandle.register`` 同签名的假句柄。"""

    def __init__(self, accepted=True, error=None):
        self.accepted = accepted
        self.error = error
        self.calls = []

    def register(self, rule_id, *, keywords=(), regexes=(), carry_turns=0):
        self.calls.append((rule_id, tuple(keywords), carry_turns))
        if self.error is not None:
            raise self.error
        return self.accepted


class _BrokenRuntime:
    """任何属性访问都抛异常的假运行态（验证钩子级失败隔离）。"""

    def __getattr__(self, name):
        raise RuntimeError("broken-runtime-secret")


@pytest.fixture
def host():
    """宿主入口模块：每个用例前后都把模块级运行态 / 句柄清干净。"""
    lc_host.on_process_stop()
    lc_host.bind_view(None)
    lc_host.bind_peer(None)
    try:
        yield lc_host
    finally:
        lc_host.on_process_stop()
        lc_host.bind_view(None)
        lc_host.bind_peer(None)


@pytest.fixture
def active(host, tmp_path, monkeypatch):
    """开启态：仓库根指向 ``tmp_path``，经 ``on_process_start`` 真实加载 ``params.yaml`` 模板。"""
    monkeypatch.setattr(host, "find_repo_root", lambda source: tmp_path)
    host.on_process_start()
    return SimpleNamespace(mod=host, root=tmp_path, data_dir=_data_dir(tmp_path))


def _install_runtime(host, tmp_path, monkeypatch, today):
    """直接装一个带固定时钟的运行态（``today`` 由测试指定，避免依赖真实日期）。"""
    data_dir = _data_dir(tmp_path)
    data_dir.mkdir(parents=True, exist_ok=True)
    runtime = lc_runtime.Runtime(data_dir, clock=lambda: today)
    monkeypatch.setattr(host, "_runtime", runtime, raising=False)
    monkeypatch.setattr(host, "_data_dir", data_dir, raising=False)
    monkeypatch.setattr(host, "_hit_key", None, raising=False)
    monkeypatch.setattr(host, "_discussed_day", None, raising=False)
    return runtime


def _messages(caplog):
    return "\n".join(record.getMessage() for record in _warnings(caplog))


# --------------------------------------------------------------------------- ① 未激活 / 默认关闭态


def test_inactive_hooks_return_safe_defaults_without_io(host, tmp_path, logs):
    """未激活（= 宿主默认关闭不加载）时：全部钩子安全默认值、零日志、零 IO。"""
    turn = _turn()
    assert host.dynamic_blocks(turn) == ()
    assert host.exposed_state() == {}
    assert host.scheduled_jobs() == ()
    assert host.on_rule_hits(turn, (_hit(),)) is None
    assert host._command("status") == "life_calendar 未激活"
    assert host._command("") == "life_calendar 未激活"
    assert _warnings(logs) == []
    assert not (tmp_path / "modsdata").exists()


def test_digest_mount_is_a_pure_placeholder(host, tmp_path):
    """M8-B 挂载点只回常量，不实现、不订阅、不写任何文件。"""
    mount = host.digest_mount()
    assert mount == {
        "extraction_hint": host.DIGEST_EXTRACTION_HINT,
        "feedback_event": host.DIGEST_FEEDBACK_EVENT,
        "implemented": False,
    }
    assert not (tmp_path / "modsdata").exists()


def test_on_process_start_without_repo_root_stays_inactive(host, monkeypatch, logs):
    """找不到仓库根 → 记 1 条脱敏 WARNING 并保持未激活，不抛异常。"""
    monkeypatch.setattr(host, "find_repo_root", lambda source: None)
    host.on_process_start()
    assert host.exposed_state() == {}
    assert host.scheduled_jobs() == ()
    assert host.dynamic_blocks(_turn()) == ()
    assert "repository root not found" in _messages(logs)


def test_on_process_start_generates_params_template(active):
    """开启态启动即自生成 ``modsdata/life_calendar/params.yaml`` 模板。"""
    assert active.mod.exposed_state() != {}
    params_path = active.data_dir / "params.yaml"
    assert params_path.exists()
    assert yaml.safe_load(params_path.read_text(encoding="utf-8")) == asdict(lc_params.DEFAULTS)


def test_on_process_stop_releases_runtime(host, tmp_path, monkeypatch):
    """进程结束：运行态释放，钩子回到安全默认值。"""
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    assert host.exposed_state() != {}
    host.on_process_stop()
    assert host.exposed_state() == {}
    assert host.dynamic_blocks(_turn()) == ()
    assert host.scheduled_jobs() == ()


# --------------------------------------------------------------------------- ② 开启态：普通日零注入


def test_active_ordinary_workday_injects_nothing(host, tmp_path, monkeypatch, logs):
    """普通工作日且无临近节点：零注入、零日志。"""
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 3, 11))
    assert host.dynamic_blocks(_turn()) == ()
    state = host.exposed_state()
    assert state["day_kind"] == lc_almanac.DAY_KIND_WORKDAY
    assert state["is_rest_day"] is False
    assert state["upcoming_events"] == []
    assert _warnings(logs) == []


def test_active_ordinary_weekend_injects_nothing(host, tmp_path, monkeypatch):
    """普通周末同样保持沉默（不做打卡式注入）。"""
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 3, 14))
    assert host.dynamic_blocks(_turn()) == ()
    assert host.exposed_state()["day_kind"] == lc_almanac.DAY_KIND_WEEKEND


# --------------------------------------------------------------------------- ② 开启态：节点 / 节日 / 事件


def test_active_holiday_passive_block_states_objective_facts(host, tmp_path, monkeypatch):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    blocks = host.dynamic_blocks(_turn())
    assert len(blocks) == 1
    text = blocks[0]
    assert "2026-10-01" in text
    assert "法定节假日：国庆节" in text
    assert "假期首日" in text
    assert lc_rules.PASSIVE_GUARD in text
    assert all(isinstance(block, str) for block in blocks)


def test_active_makeup_workday_passive_block(host, tmp_path, monkeypatch):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 2, 28))
    blocks = host.dynamic_blocks(_turn())
    assert len(blocks) == 1
    assert "调休补班日" in blocks[0]
    assert host.exposed_state()["is_rest_day"] is False


def test_active_traditional_festival_passive_block(host, tmp_path, monkeypatch):
    _install_runtime(host, tmp_path, monkeypatch, date(2025, 12, 21))
    blocks = host.dynamic_blocks(_turn())
    assert len(blocks) == 1
    assert "今日为冬至" in blocks[0]


def test_active_event_today_and_upcoming_passive_block(host, tmp_path, monkeypatch):
    """当天 / 临近的个人事件：被动块只陈述清单里的客观事实。"""
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 3, 11))
    path = _data_dir(tmp_path) / "events.yaml"
    assert lc_events.add_event(path, name="考试", kind="single", date="2026-03-11", major=True).ok
    assert lc_events.add_event(path, name="出差", kind="single", date="2026-03-13", major=False).ok

    text = "\n".join(host.dynamic_blocks(_turn()))
    assert "今日：考试" in text
    assert "距「出差」还有 2 天（2026-03-13）" in text


# --------------------------------------------------------------------------- ② 按需命中


def test_rule_hit_produces_on_demand_block_for_the_current_turn(host, tmp_path, monkeypatch):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 3, 11))
    turn = _turn()
    host.on_rule_hits(turn, (_hit(),))
    blocks = host.dynamic_blocks(turn)
    assert len(blocks) == 1
    text = blocks[0]
    assert "客观日历信息" in text
    assert "2026-03-11" in text
    assert "周三" in text
    assert "农历" in text
    assert "未来 14 天内清单中暂无个人重大事件" in text
    assert lc_rules.ON_DEMAND_GUARD in text
    # 标记只在本轮有效
    assert host.dynamic_blocks(turn) == ()


def test_on_demand_block_covers_countdown_and_upcoming(host, tmp_path, monkeypatch):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 3, 11))
    path = _data_dir(tmp_path) / "events.yaml"
    assert lc_events.add_event(path, name="考试", kind="single", date="2026-03-16", major=True).ok
    turn = _turn()
    host.on_rule_hits(turn, ({"rule_id": lc_vocab.RULE_ID},))
    text = "\n".join(host.dynamic_blocks(turn))
    assert "近期安排" in text
    assert "距「考试」还有 5 天（2026-03-16）" in text


def test_stale_rule_hit_marker_is_dropped(host, tmp_path, monkeypatch):
    """跨轮残留的命中标记必须被丢弃，且丢弃后不再重复产出。"""
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 3, 11))
    first = _turn(msg_ids=(1,), now=1)
    host.on_rule_hits(first, (_hit(),))
    second = _turn(msg_ids=(2,), now=2)
    assert host.dynamic_blocks(second) == ()
    assert host.dynamic_blocks(first) == ()


def test_other_rule_ids_do_not_arm_the_calendar(host, tmp_path, monkeypatch):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    turn = _turn()
    host.on_rule_hits(turn, (_hit("other_rule"),))
    blocks = host.dynamic_blocks(turn)
    assert len(blocks) == 1  # 只剩被动块
    assert "客观日历信息" not in blocks[0]


# --------------------------------------------------------------------------- ③ 只进动态区


def _docstring_constant_ids(tree: ast.AST) -> set:
    ids: set = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)):
            ids.add(id(first.value))
    return ids


def test_hooks_never_touch_the_static_system_instruction():
    """除文档字符串外，源码里不得出现任何写静态头部的字面量。"""
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = _docstring_constant_ids(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if id(node) in docstrings:
                continue
            assert "system_instruction" not in node.value, f"{path.name} 不得写入静态头部"


def test_dynamic_blocks_only_returns_plain_strings(host, tmp_path, monkeypatch):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    blocks = host.dynamic_blocks(_turn())
    assert isinstance(blocks, tuple)
    assert all(isinstance(block, str) and block.strip() for block in blocks)


# --------------------------------------------------------------------------- ④ 钩子异常隔离


def test_broken_runtime_is_isolated_in_every_hook(host, monkeypatch, logs):
    monkeypatch.setattr(host, "_runtime", _BrokenRuntime(), raising=False)
    monkeypatch.setattr(host, "_data_dir", None, raising=False)

    assert host.dynamic_blocks(_turn()) == ()
    assert host.exposed_state() == {}
    assert host.on_rule_hits(_turn(), (_hit(),)) is None
    jobs = host.scheduled_jobs()
    assert len(jobs) == 1 and callable(jobs[0][1])
    jobs[0][1]()  # tick 内部异常已隔离
    assert host._command("status") == "life_calendar 命令执行失败（详见日志）"

    messages = _messages(logs)
    assert _warnings(logs)
    assert "RuntimeError" in messages
    assert "broken-runtime-secret" not in messages


def test_view_failure_is_isolated(host, tmp_path, monkeypatch, logs):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))

    def boom():
        raise RuntimeError("view-secret")

    host.bind_view(SimpleNamespace(active_window=boom))
    blocks = host.dynamic_blocks(_turn())
    assert len(blocks) == 1  # 被动块照常产出
    messages = _messages(logs)
    assert "active window unavailable" in messages
    assert "view-secret" not in messages


def test_peer_publish_failure_is_isolated(host, tmp_path, monkeypatch, logs):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    host.bind_peer(_RecordingPeer(error=RuntimeError("peer-secret")))
    text = host._command("sim 2026-10-01")
    assert isinstance(text, str)
    assert "引信：未投递" in text
    messages = _messages(logs)
    assert "spark publish failed" in messages
    assert "peer-secret" not in messages


# --------------------------------------------------------------------------- ⑤ /cal 子命令


def test_cal_command_status_list_add_del(active):
    mod = active.mod
    assert mod._command("") == mod.USAGE
    assert mod._command("nonsense") == mod.USAGE

    status = mod._command("status")
    assert isinstance(status, str)
    assert "life_calendar 状态" in status
    assert "按休息日作息：" in status
    assert mod._command("list") == "清单为空（可用 /cal add 新增）"

    added = mod._command("add 用户生日|annual|1998-05-20|蛋糕|true")
    assert added.startswith("已新增：")
    assert "annual" in added and "1998-05-20" in added

    listed = mod._command("list")
    assert "共 1 条" in listed
    assert "用户生日" in listed and "重大" in listed and "蛋糕" in listed

    # 同名再增：自动避让 id，不覆盖既有条目
    again = mod._command("add 用户生日|annual|1999-06-21||false")
    assert again.startswith("已新增：")
    assert "共 2 条" in mod._command("list")

    assert mod._command("del 用户生日") == "已删除：用户生日"
    assert "共 1 条" in mod._command("list")
    assert mod._command("del 不存在").startswith("删除失败：")


def test_cal_add_rejects_illegal_input(active):
    mod = active.mod
    assert mod._command("add") == mod.USAGE
    assert "参数不足" in mod._command("add 名称|single")
    assert "重大标记" in mod._command("add 名称|single|2026-01-01|备注|也许")
    bad_date = mod._command("add 名称|single|2026-13-45|备注|true")
    assert bad_date.startswith("新增失败：")
    assert "日期" in bad_date
    assert mod._command("list") == "清单为空（可用 /cal add 新增）"


def test_cal_sim_switches_day_attributes_and_resets(active):
    mod = active.mod
    assert mod._command("sim") == mod.USAGE
    assert mod._command("sim 乱写") == "模拟失败：日期需为 YYYY-MM-DD"

    holiday = mod._command("sim 2026-10-01")
    assert "已模拟日期：2026-10-01" in holiday
    assert "法定节假日" in holiday
    assert "还原：/cal sim reset" in holiday
    state = mod.exposed_state()
    assert state["date"] == "2026-10-01"
    assert state["day_kind"] == lc_almanac.DAY_KIND_HOLIDAY
    assert state["is_rest_day"] is True
    assert state["simulated"] is True

    workday = mod._command("sim 2026-03-11")
    assert "已模拟日期：2026-03-11" in workday
    assert "被动注入预览：（无注入）" in workday
    state = mod.exposed_state()
    assert state["day_kind"] == lc_almanac.DAY_KIND_WORKDAY
    assert state["is_rest_day"] is False

    mod._command("sim 2026-02-28")
    state = mod.exposed_state()
    assert state["day_kind"] == lc_almanac.DAY_KIND_MAKEUP_WORKDAY
    assert state["is_rest_day"] is False

    reset = mod._command("sim reset")
    assert reset.startswith("已还原真实日期：")
    assert mod.exposed_state()["simulated"] is False


# --------------------------------------------------------------------------- ⑥ spark_signal


def test_major_festival_delivers_spark_signal_once_within_cooldown(host, tmp_path, monkeypatch):
    runtime = _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    monkeypatch.setattr(host, "_now", lambda: float(NOW))
    peer = _RecordingPeer()
    host.bind_peer(peer)

    assert host._publish_sparks(runtime) == 1
    assert len(peer.events) == 1
    name, payload = peer.events[0]
    assert name == host.SPARK_EVENT == lc_rules.SIGNAL_NAME
    assert payload["signal"] == "spark_signal"
    assert payload["source"] == lc_rules.SOURCE_NAME
    assert payload["kind"] == lc_rules.KIND_FESTIVAL
    assert payload["cooldown_label"] == lc_rules.cooldown_label_for(lc_rules.KIND_FESTIVAL)
    assert payload["fact"] == "今天是国庆节"
    assert json.loads(json.dumps(payload)) == payload  # 纯 JSON 载荷

    # 同类长冷却内不重复投递
    assert host._publish_sparks(runtime) == 0
    assert len(peer.events) == 1
    cooldown = json.loads((_data_dir(tmp_path) / "cooldown.json").read_text(encoding="utf-8"))
    assert lc_rules.cooldown_label_for(lc_rules.KIND_FESTIVAL) in cooldown["spark"]


def test_major_event_delivers_spark_and_minor_event_does_not(host, tmp_path, monkeypatch):
    runtime = _install_runtime(host, tmp_path, monkeypatch, date(2026, 3, 11))
    monkeypatch.setattr(host, "_now", lambda: float(NOW))
    path = _data_dir(tmp_path) / "events.yaml"
    assert lc_events.add_event(path, name="用户生日", kind="annual", date="03-11", major=True).ok
    assert lc_events.add_event(path, name="普通考试", kind="single", date="2026-03-11", major=False).ok

    peer = _RecordingPeer()
    host.bind_peer(peer)
    assert host._publish_sparks(runtime) == 1
    assert [payload["kind"] for _, payload in peer.events] == [lc_rules.KIND_BIRTHDAY]
    assert "用户生日" in peer.events[0][1]["fact"]


def test_spark_delivery_degrades_silently_without_peer(host, tmp_path, monkeypatch, logs):
    """无协作通道 / 无 ``publish``：静默降级、不消费冷却、不记日志。"""
    runtime = _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    monkeypatch.setattr(host, "_now", lambda: float(NOW))
    cooldown_path = _data_dir(tmp_path) / "cooldown.json"

    host.bind_peer(None)
    assert host._publish_sparks(runtime) == 0
    host.bind_peer(object())
    assert host._publish_sparks(runtime) == 0
    assert not cooldown_path.exists()
    assert _warnings(logs) == []

    # 之前的降级没有消耗冷却：挂上订阅者后仍可正常投递
    peer = _RecordingPeer()
    host.bind_peer(peer)
    assert host._publish_sparks(runtime) == 1
    assert len(peer.events) == 1


def test_scheduled_tick_refreshes_and_publishes(host, tmp_path, monkeypatch):
    runtime = _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    monkeypatch.setattr(host, "_now", lambda: float(NOW))
    peer = _RecordingPeer()
    host.bind_peer(peer)

    jobs = host.scheduled_jobs()
    assert len(jobs) == 1
    interval, job = jobs[0]
    assert interval == host._TICK_SECONDS
    assert callable(job)
    job()
    assert len(peer.events) == 1
    assert runtime.describe()["date"] == "2026-10-01"


# --------------------------------------------------------------------------- ⑦ exposed_state


def test_exposed_state_is_json_friendly_for_downstream_mods(host, tmp_path, monkeypatch):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    path = _data_dir(tmp_path) / "events.yaml"
    assert lc_events.add_event(path, name="考试", kind="single", date="2026-10-02", major=True).ok

    state = host.exposed_state()
    assert state["date"] == "2026-10-01"
    assert state["weekday_name"] == "周四"
    assert state["day_kind"] == lc_almanac.DAY_KIND_HOLIDAY
    assert state["is_rest_day"] is True
    assert state["holiday_name"] == "国庆节"
    assert state["holiday_nodes"] == [lc_almanac.NODE_HOLIDAY_FIRST_DAY]
    assert state["simulated"] is False
    assert state["rule_hit_pending"] is False
    assert state["upcoming_events"]
    first = state["upcoming_events"][0]
    assert first["name"] == "考试"
    assert first["days_until"] == 1
    assert first["major"] is True
    assert json.loads(json.dumps(state)) == state


# --------------------------------------------------------------------------- 双边视角防复读


def test_bilateral_discussion_suppresses_passive_injection(host, tmp_path, monkeypatch):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    stamp = datetime.combine(date(2026, 10, 1), time(12, 0)).timestamp()
    host.bind_view(SimpleNamespace(active_window=lambda: (
        SimpleNamespace(role="user", text="今天几号呀", ts=stamp),
    )))
    assert host.dynamic_blocks(_turn()) == ()
    cooldown = json.loads((_data_dir(tmp_path) / "cooldown.json").read_text(encoding="utf-8"))
    assert "2026-10-01" in cooldown["mentions"]


def test_bilateral_check_only_counts_today(host, tmp_path, monkeypatch):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    stamp = datetime.combine(date(2026, 9, 30), time(12, 0)).timestamp()
    host.bind_view(SimpleNamespace(active_window=lambda: (
        SimpleNamespace(role="user", text="今天几号呀", ts=stamp),
    )))
    assert len(host.dynamic_blocks(_turn())) == 1


def test_bilateral_check_ignores_untrustworthy_timestamps(host, tmp_path, monkeypatch):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    host.bind_view(SimpleNamespace(active_window=lambda: (
        SimpleNamespace(role="user", text="今天几号呀", ts="2026-10-01"),
    )))
    assert len(host.dynamic_blocks(_turn())) == 1


# --------------------------------------------------------------------------- 规则 / 命令注册


def test_bind_rules_registers_the_calendar_vocabulary(host, tmp_path, monkeypatch):
    _install_runtime(host, tmp_path, monkeypatch, date(2026, 3, 11))
    path = _data_dir(tmp_path) / "events.yaml"
    assert lc_events.add_event(path, name="考试", kind="single", date="2026-03-20", major=True).ok

    handle = _RecordingRuleHandle()
    host.bind_rules(handle)
    assert len(handle.calls) == 1
    rule_id, keywords, carry = handle.calls[0]
    assert rule_id == lc_vocab.RULE_ID
    assert set(lc_vocab.RULE_KEYWORDS) <= set(keywords)
    assert "考试" in keywords
    assert carry == lc_vocab.CARRY_TURNS == lc_params.DEFAULTS.carry_turns


def test_bind_rules_and_commands_rejections_are_isolated(host, logs):
    host.bind_rules(None)
    host.bind_rules(_RecordingRuleHandle(error=RuntimeError("reg-secret")))
    host.bind_rules(_RecordingRuleHandle(accepted=False))

    registered = []

    def register(name, handler, **kwargs):
        registered.append((name, handler, kwargs))
        return True

    host.bind_commands(register)
    assert len(registered) == 1
    assert registered[0][0] == host.COMMAND_NAME == "/cal"
    assert callable(registered[0][1])
    assert registered[0][2]["usage"] == host.USAGE

    host.bind_commands(None)

    def failing(*args, **kwargs):
        raise RuntimeError("cmd-secret")

    host.bind_commands(failing)
    host.bind_commands(lambda *args, **kwargs: False)

    messages = _messages(logs)
    assert "rule" in messages and "command" in messages
    assert "reg-secret" not in messages
    assert "cmd-secret" not in messages


# --------------------------------------------------------------------------- 数据隔离


def test_runtime_data_stays_inside_the_mod_data_directory(host, tmp_path, monkeypatch):
    runtime = _install_runtime(host, tmp_path, monkeypatch, date(2026, 10, 1))
    monkeypatch.setattr(host, "_now", lambda: float(NOW))
    host.bind_peer(_RecordingPeer())
    host._publish_sparks(runtime)
    assert host._command("add 考试|single|2026-10-01||true").startswith("已新增：")

    data_dir = _data_dir(tmp_path)
    assert {item.name for item in data_dir.iterdir()} <= {
        "params.yaml", "events.yaml", "cooldown.json", "holidays_override.yaml",
    }
    names = {item.name for item in tmp_path.iterdir()}
    assert "modsdata" in names
    assert "memory" not in names
    assert "data" not in names


# --------------------------------------------------------------------------- A-38 节气链路断头修复


def _desc(date_text="2025-12-21", **overrides):
    """纯字典日期描述（零 IO / 零时钟），供规则层纯函数直测。"""
    desc = {
        "date": date_text,
        "weekday_name": "周日",
        "day_kind": lc_almanac.DAY_KIND_WEEKEND,
        "holiday_name": None,
        "festival": None,
        "holiday_nodes": (),
        "lunar_text": "冬月初一",
    }
    desc.update(overrides)
    return desc


def test_date_line_renders_festival_when_present():
    """date_line 末尾补渲传统节日（冬至不再被丢）。"""
    line = lc_rules.date_line(_desc(festival="冬至"))
    assert "2025-12-21" in line
    assert line.endswith("，冬至")


def test_date_line_omits_festival_when_absent_or_duplicated():
    """无节日 / 与法定节假日名重复时，date_line 输出不含节日片段。"""
    plain = lc_rules.date_line(_desc(date_text="2026-03-11", weekday_name="周三"))
    assert "冬至" not in plain
    duplicated = lc_rules.date_line(_desc(
        date_text="2026-10-01",
        weekday_name="周四",
        day_kind=lc_almanac.DAY_KIND_HOLIDAY,
        holiday_name="国庆节",
        festival="国庆节",
    ))
    assert duplicated.count("国庆节") == 1


def test_on_demand_block_renders_festival_and_solar_term_disclaimer():
    """按需块补渲节日事实行，并携带节气免责行。"""
    block = lc_rules.on_demand_block(_desc(festival="冬至"))
    assert "今日为冬至" in block
    assert "本 Mod 不提供节气判定，节气请勿据本块推断" in block
    assert lc_rules.ON_DEMAND_GUARD in block
    # 节日只在事实行出现一次，不与摘要行重复
    assert block.count("冬至") == 1


def test_on_demand_block_without_festival_still_carries_disclaimer():
    block = lc_rules.on_demand_block(_desc(date_text="2026-03-11", weekday_name="周三"))
    assert "今日为" not in block
    assert "本 Mod 不提供节气判定，节气请勿据本块推断" in block


def test_passive_block_keeps_single_festival_line_and_silent_on_plain_day():
    """被动块保留独立「今日为{festival}」行；普通日仍返回空串。"""
    block = lc_rules.passive_block(_desc(festival="冬至"))
    assert "今日为冬至" in block
    assert block.count("冬至") == 1
    assert lc_rules.PASSIVE_GUARD in block
    assert lc_rules.passive_block(_desc(date_text="2026-03-11", weekday_name="周三")) == ""


# --------------------------------------------------------------------------- P1-5 回归


def test_builtin_holidays_and_makeup_never_overlap_and_2027_cny_is_holiday():
    """P1-5：2027-02-06（农历正月初一）为春节法定假期而非补班；所有年份 holidays 与 makeup 零交集。"""
    from datetime import timedelta

    assert lc_almanac.day_kind("2027-02-06") == lc_almanac.DAY_KIND_HOLIDAY
    assert lc_almanac.is_rest_day("2027-02-06") is True
    for year, block in lc_almanac._HOLIDAY_TABLE.items():
        holidays = set()
        for start_md, end_md, _name in block["holidays"]:
            cur = date(year, start_md[0], start_md[1])
            end = date(year, end_md[0], end_md[1])
            while cur <= end:
                holidays.add(cur)
                cur += timedelta(days=1)
        makeup = {date(year, m, d) for m, d in block["makeup"]}
        assert holidays.isdisjoint(makeup), f"{year} 年节假日与补班日存在重叠：{sorted(holidays & makeup)}"


def test_bind_rules_hot_refreshes_on_start_add_del_and_del_auto_event(tmp_path, monkeypatch):
    """P1-5：bind_rules 保留句柄，on_process_start / /cal add / /cal del / on_event 均热刷新；/cal del 支持删 auto_* 事件。"""
    lc = lc_host
    registered = []

    class FakeRuleHandle:
        def register(self, rule_id, *, keywords, carry_turns):
            registered.append((rule_id, tuple(keywords), carry_turns))
            return True

    data_dir = tmp_path / "modsdata" / "life_calendar"
    data_dir.mkdir(parents=True)
    (data_dir / "params.yaml").write_text("carry_turns: 4\n", encoding="utf-8")

    monkeypatch.setattr(lc, "find_repo_root", lambda source: tmp_path)
    lc.on_process_stop()
    try:
        lc.bind_rules(FakeRuleHandle())
        assert len(registered) == 1
        # on_process_start 触发热刷新，载入 params.yaml 中的 carry_turns=4
        lc.on_process_start()
        assert len(registered) == 2 and registered[-1][2] == 4

        # /cal add 触发热刷新，新增事件名进入词表
        add_reply = lc._command("add 毕业答辩|single|2099-06-15|重要|true")
        assert "已新增" in add_reply
        assert "毕业答辩" in registered[-1][1]

        # /cal del 删除手动事件并热刷新
        event_id = add_reply.split("已新增：", 1)[1].split("（", 1)[0]
        del_reply = lc._command(f"del {event_id}")
        assert "已删除" in del_reply
        assert "毕业答辩" not in registered[-1][1]

        # 写入一条自动事件，验证 /cal del auto_* 可删除且热刷新
        from mods.life_calendar import auto_events as lc_auto
        assert lc_auto.apply_actions(data_dir, [{
            "action": "add", "name": "上海出差", "date": "2099-07-10",
            "end_date": "", "old_date": "", "note": "", "major": True, "source_msg_id": "99",
        }]) is True
        auto_id = [e.id for e in lc._runtime.events() if e.name == "上海出差"][0]
        assert auto_id.startswith("auto_")
        del_auto = lc._command(f"del {auto_id}")
        assert f"已删除：{auto_id}" in del_auto
        assert all(e.id != auto_id for e in lc._runtime.events())
    finally:
        lc.on_process_stop()
