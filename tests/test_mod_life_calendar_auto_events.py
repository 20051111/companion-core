"""M8-B `life_calendar` · Stage 1：自动事件账本与幂等裁决（纯离线）。

口径：
- 全部用例走 ``tmp_path`` 隔离目录，**零真实网络 / 零真实 LLM / 零真实 embedding**；
- 只读仓库内 ``mods/life_calendar/**`` 源码，**不触碰** ``memory/`` / ``data/`` / 真实 ``modsdata/``；
- 手动清单文件在每个用例里都做「逐字节不变」校验（自动账本绝不写手动文件）。
"""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

import pytest

from mods.life_calendar import auto_events as lc_auto
from mods.life_calendar import events as lc_events

TODAY = date(2026, 3, 11)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """所有用例的工作目录都落在 ``tmp_path``。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.WARNING)
    return caplog


def _warnings(caplog):
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


def _data_dir(tmp_path: Path) -> Path:
    return tmp_path / "modsdata" / "life_calendar"


def _ledger_path(tmp_path: Path) -> Path:
    return _data_dir(tmp_path) / lc_auto.LEDGER_FILE_NAME


def _read_ledger(tmp_path: Path) -> dict:
    return json.loads(_ledger_path(tmp_path).read_text(encoding="utf-8"))


def _manual(tmp_path: Path, *specs) -> tuple:
    """写一份手动清单并返回 ``events.Event`` 元组。"""
    path = _data_dir(tmp_path) / lc_events.EVENTS_FILE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    for name, kind, start, end, major in specs:
        result = lc_events.add_event(path, name=name, kind=kind, date=start, end_date=end, major=major)
        assert result.ok is True, result.reason
    return lc_events.load_events(path)


def _add(name, start, *, end="", source="101", note="", major=True):
    return {
        "action": "add",
        "name": name,
        "date": start,
        "end_date": end,
        "old_date": "",
        "source_msg_id": source,
        "note": note,
        "major": major,
    }


def _reschedule(name, start, *, old="", end="", source="202"):
    return {
        "action": "reschedule",
        "name": name,
        "date": start,
        "end_date": end,
        "old_date": old,
        "source_msg_id": source,
    }


def _cancel(name, *, old="", source="303"):
    return {
        "action": "cancel",
        "name": name,
        "date": "",
        "end_date": "",
        "old_date": old,
        "source_msg_id": source,
    }


# --------------------------------------------------------------------------- ① 新增


def test_add_single_event_writes_readable_ledger(tmp_path):
    assert lc_auto.apply_actions(_data_dir(tmp_path), [_add("出差", "2026-03-20")], ()) is True

    ledger = _read_ledger(tmp_path)
    assert ledger["version"] == lc_auto.LEDGER_VERSION
    assert len(ledger["events"]) == 1
    entry = ledger["events"][0]
    assert entry["name"] == "出差"
    assert entry["kind"] == "single"
    assert entry["date"] == "2026-03-20"
    assert entry["end_date"] is None
    assert entry["status"] == lc_auto.STATUS_ACTIVE
    assert entry["source_msg_id"] == "101"
    assert entry["id"].startswith(lc_auto.ID_PREFIX)
    assert entry["history"][0]["action"] == "add"
    assert ledger["applied"]

    merged = lc_auto.merged_events(_data_dir(tmp_path), (), today=TODAY)
    assert len(merged) == 1
    assert isinstance(merged[0], lc_events.Event)
    assert merged[0].name == "出差"
    assert merged[0].date == date(2026, 3, 20)
    assert merged[0].major is True


def test_add_range_event_keeps_interval(tmp_path):
    assert lc_auto.apply_actions(
        _data_dir(tmp_path), [_add("旅行", "2026-04-01", end="2026-04-05")], ()
    ) is True
    entry = _read_ledger(tmp_path)["events"][0]
    assert entry["kind"] == "range"
    assert entry["end_date"] == "2026-04-05"

    merged = lc_auto.merged_events(_data_dir(tmp_path), (), today=TODAY)
    assert merged[0].kind == lc_events.KIND_RANGE
    assert merged[0].end_date == date(2026, 4, 5)


def test_add_dedups_same_name_and_start_date(tmp_path):
    actions = [_add("出差", "2026-03-20", source="1"), _add("出差", "2026-03-20", source="2")]
    assert lc_auto.apply_actions(_data_dir(tmp_path), actions, ()) is True
    assert len(_read_ledger(tmp_path)["events"]) == 1
    assert len(lc_auto.merged_events(_data_dir(tmp_path), (), today=TODAY)) == 1


def test_uncertain_or_illegal_actions_are_not_written(tmp_path, logs):
    """日期缺失 / 非法 / 结束早于开始 / 名称缺失 / 动作非法 → 一律不写入。"""
    actions = [
        _add("没日期", ""),
        _add("坏日期", "2026-13-45"),
        _add("乱写", "下周五"),
        _add("区间反了", "2026-05-10", end="2026-05-01"),
        {"action": "add", "name": "", "date": "2026-03-20"},
        {"action": "explode", "name": "出差", "date": "2026-03-20"},
        "不是映射",
    ]
    assert lc_auto.apply_actions(_data_dir(tmp_path), actions, ()) is True
    assert not _ledger_path(tmp_path).exists()
    assert lc_auto.merged_events(_data_dir(tmp_path), (), today=TODAY) == ()
    assert _warnings(logs) == []


# --------------------------------------------------------------------------- ② 改期 / 取消


def test_reschedule_updates_date_and_keeps_trail(tmp_path):
    assert lc_auto.apply_actions(_data_dir(tmp_path), [_add("出差", "2026-03-20")], ()) is True
    assert lc_auto.apply_actions(
        _data_dir(tmp_path), [_reschedule("出差", "2026-03-27", old="2026-03-20")], ()
    ) is True

    entry = _read_ledger(tmp_path)["events"][0]
    assert entry["date"] == "2026-03-27"
    assert entry["status"] == lc_auto.STATUS_ACTIVE
    assert [item["action"] for item in entry["history"]] == ["add", "reschedule"]
    assert entry["history"][-1]["old_date"] == "2026-03-20"

    merged = lc_auto.merged_events(_data_dir(tmp_path), (), today=TODAY)
    assert [event.date for event in merged] == [date(2026, 3, 27)]


def test_reschedule_keeps_interval_only_when_still_valid(tmp_path):
    """改期未给结束日期：原区间仍合法则保留，否则退化为单次（不猜结束日）。"""
    assert lc_auto.apply_actions(
        _data_dir(tmp_path),
        [_add("旅行", "2026-04-01", end="2026-04-05", source="1"),
         _add("出差", "2026-05-01", end="2026-05-05", source="2")],
        (),
    ) is True

    # 往前挪：原结束日仍不早于新起日 → 保留区间
    assert lc_auto.apply_actions(_data_dir(tmp_path), [_reschedule("旅行", "2026-03-30")], ()) is True
    # 往后挪：原结束日已早于新起日 → 退化为单次
    assert lc_auto.apply_actions(_data_dir(tmp_path), [_reschedule("出差", "2026-05-08")], ()) is True

    entries = {entry["name"]: entry for entry in _read_ledger(tmp_path)["events"]}
    assert entries["旅行"]["date"] == "2026-03-30"
    assert entries["旅行"]["end_date"] == "2026-04-05"
    assert entries["旅行"]["kind"] == "range"
    assert entries["出差"]["date"] == "2026-05-08"
    assert entries["出差"]["end_date"] is None
    assert entries["出差"]["kind"] == "single"


def test_cancel_removes_event_from_active_view(tmp_path):
    assert lc_auto.apply_actions(_data_dir(tmp_path), [_add("出差", "2026-03-20")], ()) is True
    assert lc_auto.apply_actions(_data_dir(tmp_path), [_cancel("出差")], ()) is True

    entry = _read_ledger(tmp_path)["events"][0]
    assert entry["status"] == lc_auto.STATUS_CANCELLED
    assert entry["history"][-1]["action"] == "cancel"
    assert lc_auto.merged_events(_data_dir(tmp_path), (), today=TODAY) == ()
    assert lc_auto.auto_events(_data_dir(tmp_path), today=TODAY) == ()


def test_ambiguous_or_missing_target_is_not_touched(tmp_path):
    assert lc_auto.apply_actions(
        _data_dir(tmp_path),
        [_add("出差", "2026-03-20", source="1"), _add("出差", "2026-04-20", source="2")],
        (),
    ) is True
    before = _read_ledger(tmp_path)

    # 同名两条且未给旧日期 → 歧义，不操作
    assert lc_auto.apply_actions(_data_dir(tmp_path), [_cancel("出差")], ()) is True
    assert _read_ledger(tmp_path)["events"] == before["events"]

    # 旧日期未命中 / 名称未命中 → 不操作
    assert lc_auto.apply_actions(
        _data_dir(tmp_path), [_cancel("出差", old="2026-05-20"), _cancel("不存在")], ()
    ) is True
    assert _read_ledger(tmp_path)["events"] == before["events"]

    # 给出旧日期即可唯一定位
    assert lc_auto.apply_actions(_data_dir(tmp_path), [_cancel("出差", old="2026-03-20")], ()) is True
    statuses = {entry["date"]: entry["status"] for entry in _read_ledger(tmp_path)["events"]}
    assert statuses == {"2026-03-20": lc_auto.STATUS_CANCELLED, "2026-04-20": lc_auto.STATUS_ACTIVE}


# --------------------------------------------------------------------------- ③ 幂等 / 重放


def test_replaying_the_same_batch_changes_nothing(tmp_path):
    actions = [_add("出差", "2026-03-20")]
    assert lc_auto.apply_actions(_data_dir(tmp_path), actions, ()) is True
    first = _read_ledger(tmp_path)
    assert lc_auto.apply_actions(_data_dir(tmp_path), actions, ()) is True
    assert _read_ledger(tmp_path) == first


def test_old_batch_replay_does_not_revive_cancelled_event(tmp_path):
    add_batch = [_add("出差", "2026-03-20", source="1")]
    assert lc_auto.apply_actions(_data_dir(tmp_path), add_batch, ()) is True
    assert lc_auto.apply_actions(_data_dir(tmp_path), [_cancel("出差", source="2")], ()) is True

    assert lc_auto.apply_actions(_data_dir(tmp_path), add_batch, ()) is True
    assert _read_ledger(tmp_path)["events"][0]["status"] == lc_auto.STATUS_CANCELLED
    assert lc_auto.merged_events(_data_dir(tmp_path), (), today=TODAY) == ()


def test_old_batch_replay_does_not_roll_back_reschedule(tmp_path):
    add_batch = [_add("出差", "2026-03-20", source="1")]
    assert lc_auto.apply_actions(_data_dir(tmp_path), add_batch, ()) is True
    assert lc_auto.apply_actions(
        _data_dir(tmp_path), [_reschedule("出差", "2026-03-27", old="2026-03-20", source="2")], ()
    ) is True

    assert lc_auto.apply_actions(_data_dir(tmp_path), add_batch, ()) is True
    assert _read_ledger(tmp_path)["events"][0]["date"] == "2026-03-27"


def test_new_source_id_is_not_treated_as_replay(tmp_path):
    assert lc_auto.apply_actions(_data_dir(tmp_path), [_add("出差", "2026-03-20", source="1")], ()) is True
    # 同名同日的「新」动作依旧按去重处理，不会写出第二条
    assert lc_auto.apply_actions(_data_dir(tmp_path), [_add("出差", "2026-03-20", source="9")], ()) is True
    assert len(_read_ledger(tmp_path)["events"]) == 1


# --------------------------------------------------------------------------- ④ 手动优先


def test_manual_entry_wins_and_manual_file_is_untouched(tmp_path):
    manual = _manual(tmp_path, ("出差", "single", "2026-03-20", None, True))
    manual_path = _data_dir(tmp_path) / lc_events.EVENTS_FILE_NAME
    before = manual_path.read_bytes()

    assert lc_auto.apply_actions(_data_dir(tmp_path), [_add("出差", "2026-03-20")], manual) is True
    assert _read_ledger(tmp_path)["events"] == []
    assert manual_path.read_bytes() == before

    merged = lc_auto.merged_events(_data_dir(tmp_path), manual, today=TODAY)
    assert len(merged) == 1
    assert merged[0] is manual[0]


def test_merge_keeps_manual_first_and_drops_duplicate_auto(tmp_path):
    manual = _manual(tmp_path, ("出差", "single", "2026-03-20", None, True))
    manual_path = _data_dir(tmp_path) / lc_events.EVENTS_FILE_NAME
    before = manual_path.read_bytes()

    assert lc_auto.apply_actions(
        _data_dir(tmp_path),
        [_add("考试", "2026-03-16", source="1"), _add("出差", "2026-03-20", source="2")],
        manual,
    ) is True
    assert manual_path.read_bytes() == before

    merged = lc_auto.merged_events(_data_dir(tmp_path), manual, today=TODAY)
    assert [event.name for event in merged] == ["出差", "考试"]
    assert merged[0] is manual[0]


def test_reschedule_and_cancel_never_touch_manual_entries(tmp_path):
    manual = _manual(tmp_path, ("出差", "single", "2026-03-20", None, True))
    manual_path = _data_dir(tmp_path) / lc_events.EVENTS_FILE_NAME
    before = manual_path.read_bytes()

    assert lc_auto.apply_actions(
        _data_dir(tmp_path),
        [_reschedule("出差", "2026-03-27", old="2026-03-20"), _cancel("出差")],
        manual,
    ) is True
    assert manual_path.read_bytes() == before
    assert _read_ledger(tmp_path)["events"] == []
    assert lc_auto.merged_events(_data_dir(tmp_path), manual, today=TODAY) == manual


# --------------------------------------------------------------------------- ⑤ 归档 / 降级


def test_expired_auto_events_leave_the_active_view(tmp_path):
    assert lc_auto.apply_actions(
        _data_dir(tmp_path),
        [_add("旧出差", "2026-03-01", source="1"), _add("新出差", "2026-03-20", source="2")],
        (),
    ) is True
    merged = lc_auto.merged_events(_data_dir(tmp_path), (), today=TODAY)
    assert [event.name for event in merged] == ["新出差"]
    assert len(lc_auto.auto_events(_data_dir(tmp_path), today=TODAY)) == 1
    # 账本里仍留有记录（可复核）
    assert len(_read_ledger(tmp_path)["events"]) == 2


def test_missing_ledger_returns_manual_list(tmp_path):
    manual = _manual(tmp_path, ("用户生日", "annual", "1998-05-20", None, True))
    assert not _ledger_path(tmp_path).exists()
    assert lc_auto.merged_events(_data_dir(tmp_path), manual, today=TODAY) == manual
    assert lc_auto.auto_events(_data_dir(tmp_path), today=TODAY) == ()
    assert lc_auto.load_ledger(_data_dir(tmp_path)) is None
    assert not _ledger_path(tmp_path).exists()


def test_broken_ledger_is_never_overwritten(tmp_path, logs):
    broken = "{ not json at all"
    path = _ledger_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(broken, encoding="utf-8")
    manual = _manual(tmp_path, ("用户生日", "annual", "1998-05-20", None, True))

    assert lc_auto.apply_actions(_data_dir(tmp_path), [_add("出差", "2026-03-20")], manual) is False
    assert path.read_text(encoding="utf-8") == broken
    assert lc_auto.merged_events(_data_dir(tmp_path), manual, today=TODAY) == manual
    assert lc_auto.load_ledger(_data_dir(tmp_path)) is None
    assert _warnings(logs)


def test_structurally_invalid_ledger_is_never_overwritten(tmp_path, logs):
    path = _ledger_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps({"version": 1, "events": [{"id": "auto_x", "name": "", "date": "乱写"}], "applied": []})
    path.write_text(raw, encoding="utf-8")

    assert lc_auto.apply_actions(_data_dir(tmp_path), [_add("出差", "2026-03-20")], ()) is False
    assert path.read_text(encoding="utf-8") == raw
    assert lc_auto.merged_events(_data_dir(tmp_path), (), today=TODAY) == ()
    assert _warnings(logs)


def test_invalid_inputs_degrade_without_raising(tmp_path, logs):
    assert lc_auto.apply_actions(None, [_add("出差", "2026-03-20")], ()) is False
    assert lc_auto.apply_actions(_data_dir(tmp_path), "不是列表", ()) is False
    assert lc_auto.apply_actions(_data_dir(tmp_path), None, ()) is True
    assert lc_auto.apply_actions(_data_dir(tmp_path), [], ()) is True
    assert not _ledger_path(tmp_path).exists()
    assert lc_auto.merged_events(None, ()) == ()
    assert lc_auto.auto_events(None) == ()
    assert _warnings(logs)


def test_empty_batch_does_not_create_ledger(tmp_path):
    assert lc_auto.apply_actions(_data_dir(tmp_path), [], ()) is True
    assert not _ledger_path(tmp_path).exists()
