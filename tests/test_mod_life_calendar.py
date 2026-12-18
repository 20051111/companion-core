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
from datetime import date
from pathlib import Path

import pytest
import yaml

from mods.life_calendar import MOD_NAME
from mods.life_calendar import almanac as lc_almanac
from mods.life_calendar import events as lc_events
from mods.life_calendar import params as lc_params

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
