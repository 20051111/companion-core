"""夜间挂卡与完成事件：假句柄、真实协议和隔离的自动账本。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mods import life_calendar as calendar
from mods.life_calendar import auto_events, digest_card

DONE = "on_night_digest_done"


def action(source=11, kind="add", day="2027-03-01", old=""):
    return {"action": kind, "source_msg_id": source, "name": "出差",
            "date": day, "old_date": old, "end_date": ""}


def batch(*items):
    return {"trigger": "sleep", "at": 1800000000, "impression": "当日复盘",
            "start_id": 10, "end_id": 18, "dropped": ["other"],
            "slots": {"life_calendar": {"actions": list(items)}}}


@pytest.fixture
def active(tmp_path, monkeypatch):
    directory = tmp_path / "modsdata" / "life_calendar"
    directory.mkdir(parents=True)
    runtime = Mock(spec=["apply_digest_actions"])
    runtime.apply_digest_actions.side_effect = lambda actions: auto_events.apply_actions(directory, actions)
    view = Mock(spec=["active_window"])
    view.active_window.return_value = (
        SimpleNamespace(msg_id=11, role="user", text="3月1日出差"),
        SimpleNamespace(msg_id=12, role="assistant", text="记下了"),
        SimpleNamespace(msg_id=13, role="user", text="出差改到3月5日"),
        {"msg_id": 15, "role": "user", "text": "出差取消了"},
        SimpleNamespace(msg_id=17, role="user", text="  "),
    )
    monkeypatch.setattr(calendar, "_runtime", runtime)
    monkeypatch.setattr(calendar, "_view", view)
    return SimpleNamespace(apply=runtime.apply_digest_actions, window=view.active_window,
                           ledger=directory / auto_events.LEDGER_FILE_NAME)


def test_register_public_three_argument_card(active, caplog):
    register = Mock(return_value=True)
    assert calendar.bind_digest_card(register) is True
    card = digest_card.build_card()
    register.assert_called_once_with("life_calendar", card["prompt_fragment"], card["schema"])
    for result in (False, None):
        assert calendar.bind_digest_card(Mock(return_value=result)) is False
    assert calendar.bind_digest_card(Mock(side_effect=RuntimeError("private detail"))) is False
    assert "RuntimeError" in caplog.text and "private detail" not in caplog.text
    active.window.assert_not_called()


def test_delivery_and_replay(active):
    actions = (action(), action(13, "reschedule", "2027-03-05", "2027-03-01"),
               action(15, "cancel", "", "2027-03-05"))
    payload = batch(*actions)
    calendar.on_event(DONE, payload)
    active.apply.assert_called_once_with(actions)
    saved = active.ledger.read_bytes()
    calendar.on_event(DONE, payload)
    assert active.ledger.read_bytes() == saved


def test_only_visible_user_text_in_batch_is_accepted(active):
    calendar.on_event(DONE, batch(action(10), action(12), action(14), action(17), action(19),
                                  action(day="下周"), action(day="2027-02-29")))
    active.apply.assert_not_called()
    assert not active.ledger.exists()
    calendar.on_event(DONE, batch(action(12), action(), action(17)))
    active.apply.assert_called_once_with((action(),))


def test_no_delivery_or_missing_registration_is_silent(active, monkeypatch, caplog):
    assert calendar.bind_digest_card(None) is False
    calendar.on_event("spark_signal", batch(action()))
    for payload in (None, {}, batch(), dict(batch(action()), slots={"other": {}}),
                    dict(batch(action()), dropped=["life_calendar"])):
        calendar.on_event(DONE, payload)
    monkeypatch.setattr(calendar, "_view", None)
    calendar.on_event(DONE, batch(action()))
    active.window.assert_not_called()
    active.apply.assert_not_called()
    assert not caplog.records


def test_inactive_never_registers_or_reads(active, monkeypatch, caplog):
    monkeypatch.setattr(calendar, "_runtime", None)
    register = Mock(return_value=True)
    assert calendar.bind_digest_card(register) is False
    calendar.on_event(DONE, batch(action()))
    register.assert_not_called()
    active.window.assert_not_called()
    active.apply.assert_not_called()
    assert not caplog.records


@pytest.mark.parametrize("broken", ["window", "apply"])
def test_delivery_failure_is_isolated(active, broken, caplog):
    getattr(active, broken).side_effect = RuntimeError("private detail")
    calendar.on_event(DONE, batch(action()))
    assert "RuntimeError" in caplog.text and "private detail" not in caplog.text
    assert not active.ledger.exists()
