"""M8-B 夜间回传端到端离线冒烟：真实 ``Runtime`` + Fake 视图 / 协作口 + 公开 ``on_event``。

- 全程只用 ``tmp_path``；零真实网络 / LLM / embedding；不读写真实 ``memory/`` 与 ``data/``。
- 完成事件按 ``mods/night_digest`` 的 ``_publish`` 实际形状构造（``trigger`` / ``at`` /
  ``start_id`` / ``end_id`` / ``impression`` / ``slots`` / ``dropped``），经公开
  ``life_calendar.on_event`` 投递；**不 import 兄弟 mod**。
- Fake 注册回调只用于验证 ``bind_digest_card`` / ``bind_commands`` 的公开契约，
  **不代表宿主已实现自动挂载**。
"""

from datetime import date
from types import SimpleNamespace

import pytest

from mods import life_calendar as calendar
from mods.life_calendar import auto_events, digest_card, events, vocab
from mods.life_calendar.runtime import Runtime

TODAY = date(2026, 3, 11)
DONE = "on_night_digest_done"

#: ``night_digest._publish`` 实际投递的键集合（形状一致性自检）。
PUBLISH_KEYS = {"trigger", "at", "start_id", "end_id", "impression", "slots", "dropped"}


class FakeView:
    """只读活跃窗口；行形态混用 dict 与对象，覆盖两种宿主实现。"""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = 0

    def active_window(self):
        self.calls += 1
        return tuple(self.rows)


class FakePeer:
    def __init__(self):
        self.published = []

    def publish(self, name, payload):
        self.published.append((name, payload))


def window_rows():
    return [
        {"msg_id": 11, "role": "user", "text": "3月20日要出差"},
        SimpleNamespace(msg_id=12, role="assistant", text="记下了"),
        {"msg_id": 13, "role": "user", "text": "出差改到25号"},
        {"msg_id": 14, "role": "user", "text": "   "},
        {"msg_id": 15, "role": "user", "text": "算了，出差取消"},
    ]


def action(kind, source, day="", old="", name="出差", end=""):
    return {"action": kind, "name": name, "source_msg_id": source,
            "date": day, "end_date": end, "old_date": old}


def payload(*actions, start_id=10, end_id=15, slots=None, dropped=()):
    """与 ``night_digest._publish`` 同形状的完成事件。"""
    return {
        "trigger": "sleep",
        "at": 1_800_000_000.0,
        "start_id": start_id,
        "end_id": end_id,
        "impression": "当日复盘",
        "slots": {"life_calendar": {"actions": list(actions)}} if slots is None else slots,
        "dropped": list(dropped),
    }


@pytest.fixture
def flow(tmp_path, monkeypatch):
    data_dir = tmp_path / "modsdata" / "life_calendar"
    data_dir.mkdir(parents=True)
    runtime = Runtime(data_dir, clock=lambda: TODAY)
    view = FakeView(window_rows())
    commands = {}

    def register(name, handler, **kwargs):
        commands[name] = handler
        return True

    monkeypatch.setattr(calendar, "_runtime", runtime)
    monkeypatch.setattr(calendar, "_data_dir", data_dir)
    monkeypatch.setattr(calendar, "_view", view)
    monkeypatch.setattr(calendar, "_peer", FakePeer())
    monkeypatch.setattr(calendar, "_hit_key", None)
    monkeypatch.setattr(calendar, "_discussed_day", None)
    calendar.bind_commands(register)
    return SimpleNamespace(
        runtime=runtime,
        view=view,
        data_dir=data_dir,
        ledger=data_dir / auto_events.LEDGER_FILE_NAME,
        manual=data_dir / events.EVENTS_FILE_NAME,
        command=lambda argument: commands[calendar.COMMAND_NAME](argument),
    )


def test_published_payload_shape_is_the_one_we_consume():
    assert set(payload()) == PUBLISH_KEYS
    assert set(payload()["slots"]["life_calendar"]) == {"actions"}


def test_add_duplicate_reschedule_cancel_and_old_batch_replay(flow):
    add = payload(action("add", 11, "2026-03-20"), start_id=10, end_id=13)
    calendar.on_event(DONE, add)
    assert [event.name for event in auto_events.auto_events(flow.data_dir, TODAY)] == ["出差"]
    assert [event.date for event in flow.runtime.events()] == [date(2026, 3, 20)]
    saved = flow.ledger.read_bytes()

    calendar.on_event(DONE, add)  # 同一批重复回传
    assert flow.ledger.read_bytes() == saved

    move = payload(action("reschedule", 13, "2026-03-25", "2026-03-20"), start_id=12, end_id=15)
    calendar.on_event(DONE, move)
    assert [event.date for event in flow.runtime.events()] == [date(2026, 3, 25)]
    listing = flow.command("list")
    assert "出差" in listing and "2026-03-25" in listing and "auto_" in listing

    cancel = payload(action("cancel", 15, old="2026-03-25"), start_id=14, end_id=15)
    calendar.on_event(DONE, cancel)
    assert auto_events.auto_events(flow.data_dir, TODAY) == ()
    assert flow.runtime.events() == ()
    settled = flow.ledger.read_bytes()

    for replay in (add, move, cancel):  # 旧批次重放：不复活取消、不回滚改期
        calendar.on_event(DONE, replay)
    assert flow.ledger.read_bytes() == settled
    assert flow.runtime.events() == ()
    assert "清单为空" in flow.command("list")


def test_digest_actions_reach_blocks_state_and_keep_manual_file(flow):
    assert events.add_event(flow.manual, name="考试", kind="single",
                            date="2026-03-12", major=True).ok
    manual_bytes = flow.manual.read_bytes()
    calendar.on_event(DONE, payload(action("add", 11, "2026-03-20")))
    assert flow.manual.read_bytes() == manual_bytes

    turn = SimpleNamespace(msg_ids=(21,), now=1_800_000_000)
    calendar.on_rule_hits(turn, (SimpleNamespace(rule_id=vocab.RULE_ID),))
    blocks = calendar.dynamic_blocks(turn)
    assert len(blocks) == 2
    assert "考试" in blocks[0] and "出差" not in blocks[0]  # 被动块只看预热窗口
    assert "出差" in blocks[1] and "2026-03-20" in blocks[1]  # 按需块看 14 天

    state = calendar.exposed_state()
    assert state["date"] == TODAY.isoformat()
    assert [item["name"] for item in state["upcoming_events"]] == ["考试"]
    assert "出差" in flow.command("list") and "考试" in flow.command("list")


def test_unverifiable_sources_and_uncertain_dates_are_not_written(flow):
    calendar.on_event(DONE, payload(
        action("add", 12, "2026-03-20"),   # 助手发言
        action("add", 14, "2026-03-20"),   # 空正文
        action("add", 19, "2026-03-20"),   # 不在活跃窗口
        action("add", 10, "2026-03-20"),   # 游标之前
        action("add", 11, "下周"),         # 日期不确定
        action("add", 11, "2026-02-30"),   # 日期非法
        start_id=10, end_id=15,
    ))
    assert not flow.ledger.exists()
    assert flow.runtime.events() == ()


def test_failed_or_absent_delivery_keeps_manual_calendar(flow):
    assert events.add_event(flow.manual, name="考试", kind="single",
                            date="2026-03-12", major=True).ok
    manual_bytes = flow.manual.read_bytes()
    good = action("add", 11, "2026-03-20")

    for body in (
        payload(good, slots={}),                                   # 无本槽位
        payload(good, slots={"other": {"actions": [good]}}),       # 只有别的槽位
        payload(good, slots={"life_calendar": {}}),                # 槽位缺 actions
        payload(good, slots={"life_calendar": {"actions": "模型没按格式返回"}}),
        payload(good, dropped=["life_calendar"]),                  # 提取失败被隔离丢弃
    ):
        calendar.on_event(DONE, body)
    calendar.on_event("on_night_digest_started", payload(good))    # 不是完成事件
    calendar.on_event(DONE, None)

    assert not flow.ledger.exists()
    assert flow.manual.read_bytes() == manual_bytes
    assert flow.runtime.events() == events.load_events(flow.manual)
    assert "考试" in flow.runtime.on_demand_block()


def test_inactive_module_is_silent_and_registers_nothing(flow, monkeypatch):
    assert events.add_event(flow.manual, name="考试", kind="single", date="2026-03-12").ok
    manual_bytes = flow.manual.read_bytes()
    monkeypatch.setattr(calendar, "_runtime", None)

    calls = []

    def register(slot, prompt_fragment, schema):
        calls.append(slot)
        return True

    assert calendar.bind_digest_card(register) is False
    assert calls == []
    calendar.on_event(DONE, payload(action("add", 11, "2026-03-20")))
    assert calendar.dynamic_blocks(SimpleNamespace(msg_ids=(1,), now=1)) == ()
    assert calendar.exposed_state() == {}
    assert calendar.scheduled_jobs() == ()
    assert not flow.ledger.exists()
    assert flow.manual.read_bytes() == manual_bytes


def test_manual_same_day_same_name_wins(flow):
    assert events.add_event(flow.manual, name="出差", kind="single",
                            date="2026-03-20", major=True).ok
    manual_bytes = flow.manual.read_bytes()

    calendar.on_event(DONE, payload(action("add", 11, "2026-03-20")))

    assert flow.manual.read_bytes() == manual_bytes
    assert auto_events.load_ledger(flow.data_dir)["events"] == []
    assert auto_events.auto_events(flow.data_dir, TODAY) == ()
    assert flow.runtime.events() == events.load_events(flow.manual)
    lines = flow.command("list").splitlines()
    assert len(lines) == 2
    assert lines[0] == "共 1 条："
    assert lines[1].split("｜")[1:] == ["出差", "single", "2026-03-20", "重大"]


def test_hook_failures_are_isolated(flow, monkeypatch, caplog):
    class BrokenView:
        def active_window(self):
            raise RuntimeError("private detail")

    monkeypatch.setattr(calendar, "_view", BrokenView())
    calendar.on_event(DONE, payload(action("add", 11, "2026-03-20")))
    assert calendar.dynamic_blocks(SimpleNamespace(msg_ids=(1,), now=1)) == ()
    assert not flow.ledger.exists()
    assert "RuntimeError" in caplog.text and "private detail" not in caplog.text

    def boom(*args, **kwargs):
        raise OSError("ledger unavailable")

    monkeypatch.setattr(calendar, "_view", FakeView(window_rows()))
    monkeypatch.setattr(flow.runtime, "apply_digest_actions", boom)
    calendar.on_event(DONE, payload(action("add", 11, "2026-03-20")))
    assert not flow.ledger.exists()
    assert "OSError" in caplog.text and "ledger unavailable" not in caplog.text


def test_card_is_registered_only_when_explicitly_bound(flow):
    calls = []

    def register(slot, prompt_fragment, schema):
        calls.append((slot, prompt_fragment, schema))
        return True

    assert calendar.bind_digest_card(register) is True
    slot, fragment, schema = calls[0]
    card = digest_card.build_card()
    assert slot == calendar.MOD_NAME == "life_calendar"
    assert fragment == card["prompt_fragment"]
    assert schema == card["schema"]
    assert len(calls) == 1

    assert calendar.bind_digest_card(None) is False
    assert calendar.bind_digest_card(lambda *args: False) is False
    assert len(calls) == 1
    assert calendar.digest_mount()["implemented"] is False
    assert not flow.ledger.exists()
