"""夜间动作与 A 阶段日历共用同一个实时视图。"""

from datetime import date

from mods.life_calendar import almanac, auto_events, events
from mods.life_calendar.runtime import Runtime


DAY = date(2026, 3, 11)
ADD = {"action": "add", "name": "出差", "date": DAY.isoformat(), "source_msg_id": 101}


def test_digest_changes_reach_queries_blocks_and_sparks(tmp_path):
    runtime = Runtime(tmp_path, clock=lambda: DAY)
    assert runtime.apply_digest_actions([ADD])
    assert [event.name for event in runtime.active_events()] == ["出差"]
    assert "出差" in runtime.passive_block()
    assert any("出差" in s["fact"] for s in runtime.spark_signals(now=1000))

    move = {"action": "reschedule", "name": "出差", "old_date": DAY.isoformat(),
            "date": "2026-03-20", "source_msg_id": 102}
    assert runtime.apply_digest_actions([move])
    assert [event.date for event in runtime.events()] == [date(2026, 3, 20)]
    assert runtime.exposed()["upcoming_events"] == []
    assert "出差" not in runtime.passive_block()
    assert "2026-03-20" in runtime.on_demand_block()
    # 超出冷却窗口，确保旧日引信消失不是因为冷却。
    assert runtime.spark_signals(now=1_000_000) == []

    assert runtime.simulate(move["date"])
    assert runtime.exposed()["upcoming_events"][0]["start"] == move["date"]
    assert any("出差" in s["fact"] for s in runtime.spark_signals(now=2_000_000))
    cancel = {"action": "cancel", "name": "出差", "old_date": move["date"], "source_msg_id": 103}
    assert runtime.apply_digest_actions([cancel])
    runtime = Runtime(tmp_path, clock=lambda: date(2026, 3, 20))
    assert runtime.apply_digest_actions([ADD, move, cancel])
    assert runtime.events() == runtime.active_events() == ()
    assert runtime.exposed()["upcoming_events"] == []
    assert "出差" not in runtime.passive_block() + runtime.on_demand_block() + runtime.summary()
    assert not any("出差" in s["fact"] for s in runtime.spark_signals(now=3_000_000))
    assert not (tmp_path / "events.yaml").exists()


def test_manual_priority_at_write_and_when_manual_added_later(tmp_path):
    runtime = Runtime(tmp_path, clock=lambda: DAY)
    path = tmp_path / "events.yaml"
    assert events.add_event(path, name="出差", kind="single", date=DAY.isoformat(), major=False).ok
    before = path.read_bytes()
    assert runtime.apply_digest_actions([ADD, dict(ADD, name="答辩", source_msg_id=104)])
    assert path.read_bytes() == before
    assert [e.name for e in auto_events.auto_events(tmp_path, DAY)] == ["答辩"]
    assert events.add_event(path, name="答辩", kind="single", date=DAY.isoformat(), major=False).ok
    assert runtime.events() == events.load_events(path)
    assert runtime.spark_signals() == []


def test_broken_ledger_preserves_manual_calendar_and_holidays(tmp_path):
    runtime = Runtime(tmp_path, clock=lambda: DAY)
    path = tmp_path / "events.yaml"
    assert events.add_event(path, name="考试", kind="single", date=DAY.isoformat(), major=True).ok
    before = path.read_bytes()
    ledger = tmp_path / auto_events.LEDGER_FILE_NAME
    ledger.write_bytes(b"{")
    assert not runtime.apply_digest_actions([ADD])
    assert ledger.read_bytes() == b"{"
    assert path.read_bytes() == before
    assert runtime.events() == events.load_events(path)
    assert "考试" in runtime.on_demand_block()
    assert any("考试" in s["fact"] for s in runtime.spark_signals())
    assert runtime.simulate("2026-01-01")
    assert runtime.exposed()["holiday_name"] == "元旦"
    assert runtime.simulate("2026-02-28")
    assert runtime.exposed()["day_kind"] == almanac.DAY_KIND_MAKEUP_WORKDAY


def test_ledger_exception_does_not_hide_manual_events(tmp_path, monkeypatch):
    runtime = Runtime(tmp_path, clock=lambda: DAY)
    path = tmp_path / "events.yaml"
    assert events.add_event(path, name="考试", kind="single", date=DAY.isoformat()).ok

    def unavailable(*args, **kwargs):
        raise OSError("ledger unavailable")

    monkeypatch.setattr(auto_events, "apply_actions", unavailable)
    monkeypatch.setattr(auto_events, "merged_events", unavailable)
    assert not runtime.apply_digest_actions([ADD])
    assert runtime.events() == events.load_events(path)
    assert runtime.exposed()["upcoming_events"][0]["name"] == "考试"
