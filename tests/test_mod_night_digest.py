"""M6 夜间联合反刍：活跃窗口增量、动态任务卡与纯离线宿主接线。"""

import ast
import copy
import importlib
import inspect
import json
import logging
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app import mod_host
from app.config import load_config
from app.rawlog import RawMessage

NOW = 1_800_000_000
IMPRESSION = "这几天双方持续讨论了周末安排与作息节奏。最近的对话还明确回应了尚未完成的事项。"
NEXT_IMPRESSION = (
    "这几天双方持续讨论了周末安排。昨天的约定已经在后续对话中得到回应。"
    "最近仍在协调更稳定的作息节奏。"
)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def _message(msg_id, at, role, text):
    return RawMessage(msg_id, at, role, text, ())


def _turn(start, end, at):
    return (
        _message(start, at - 10, "user", f"第{start}段：我们认真讨论了这几天的安排，还有之前没有说完的事情。"),
        _message(end, at, "assistant", f"第{end}段：我已经回应了刚才的安排，也记得之前约定好的事情。"),
    )


def _slot_schema():
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["items"],
        "properties": {
            "items": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
        },
    }


class _FakeQueue:
    """可控 CC-07 队列：只排队，由测试显式执行，不创建线程。"""

    def __init__(self):
        self.jobs = []

    def submit(self, job, *, priority):
        self.jobs.append((job, priority))
        return object()

    def run_next(self):
        assert self.jobs
        job, priority = self.jobs.pop(0)
        assert priority == "low"
        job()

    def run_all(self):
        while self.jobs:
            self.run_next()


class _FakeClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def chat(self, *, system_instruction, history, user_text):
        self.calls.append({
            "system_instruction": system_instruction,
            "history": history,
            "user_text": user_text,
        })
        if isinstance(self.payload, BaseException):
            raise self.payload
        return copy.deepcopy(self.payload)


class _FakeFactory:
    def __init__(self):
        self.payload = {"impression": IMPRESSION}
        self.responses = []
        self.kwargs = []
        self.clients = []

    def __call__(self, **kwargs):
        self.kwargs.append(copy.deepcopy(kwargs))
        payload = self.responses.pop(0) if self.responses else self.payload
        client = _FakeClient(payload)
        self.clients.append(client)
        return client

    @property
    def calls(self):
        return [call for client in self.clients for call in client.calls]


class _FakePeer:
    def __init__(self):
        self.events = []

    def publish(self, name, payload):
        self.events.append((name, copy.deepcopy(payload)))


@pytest.fixture
def wired_mod(tmp_path, monkeypatch):
    """完整宿主接线；仓库根、时钟、窗口、队列、模型和协作口均为隔离 Fake。"""
    module = importlib.import_module("mods.night_digest")
    module.on_process_stop()
    module.clear_digest_cards()
    monkeypatch.setattr(module, "find_repo_root", lambda source: tmp_path)
    clock = SimpleNamespace(value=NOW)
    monkeypatch.setattr(module, "_now", lambda: clock.value)
    view = SimpleNamespace(messages=())
    view.active_window = lambda: tuple(view.messages)
    view.last_recalled = lambda: ()
    view.system_state = lambda key: None
    queue = _FakeQueue()
    factory = _FakeFactory()
    peer = _FakePeer()
    module.on_process_start()
    module.bind_view(view)
    module.bind_fast_worker(queue.submit)
    module.bind_background_client_factory(factory)
    module.bind_peer(peer)
    data_dir = tmp_path / "modsdata" / "night_digest"
    env = SimpleNamespace(
        mod=module, root=tmp_path, clock=clock, view=view, queue=queue,
        factory=factory, peer=peer, data_dir=data_dir,
        params_path=data_dir / "params.yaml",
        state_path=data_dir / "impressions.json",
        history_path=data_dir / "history.jsonl",
    )
    try:
        yield env
    finally:
        module.on_process_stop()
        module.clear_digest_cards()
        module.bind_view(None)
        module.bind_fast_worker(None)
        module.bind_background_client_factory(None)
        module.bind_peer(None)


def _register_cards(module, count):
    for index in range(count):
        slot = f"slot{index}"
        assert module.register_digest_card(slot, f"提取槽位 {slot} 的客观条目；无依据时留空。", _slot_schema())


def _run_manual(env):
    calls_before = len(env.factory.calls)
    clients_before = len(env.factory.kwargs)
    assert "已提交" in env.mod._command("run")
    assert len(env.queue.jobs) == 1
    # 同步命令只投递：提交前后模型调用数与 client 构造数均不得增长（增量断言，不受历史累计影响），
    # 模型仅能在队列任务里调用。
    assert len(env.factory.calls) == calls_before
    assert len(env.factory.kwargs) == clients_before
    env.queue.run_next()


def test_cursor_slice_is_incremental_deduplicated_and_calendar_independent():
    module = importlib.import_module("mods.night_digest")
    old = _turn(1, 2, NOW - 4 * 86400)
    recent = _turn(3, 4, NOW - 120)
    pending = _message(5, NOW, "user", "跨凌晨后还有一段尚未得到回应的新内容，需要留到下一次。")
    # 乱序与重复行不会重复消费；不按午夜切片，隔多日仍只按水位取新增。
    unordered = (recent[1], old[0], pending, recent[0], old[1], recent[1])
    batch = module.select_batch(unordered, cursor=2)
    assert tuple(message.msg_id for message in batch.new) == (3, 4)
    assert (batch.start_id, batch.end_id) == (2, 4)
    assert module.select_batch(unordered, cursor=4) is None
    assert module.select_batch(old + recent, cursor=0).end_id == 4

    resumed = module.select_batch(
        unordered + (_message(6, NOW + 1, "assistant", "现在回应跨凌晨留下的那段内容，并接续之前的讨论。"),),
        cursor=4,
    )
    assert tuple(message.msg_id for message in resumed.new) == (5, 6)
    assert resumed.end_id == 6
    # 活跃窗口缩短后只分析仍可见的新增，不伪造或另开通道补读窗口外历史。
    visible_only = module.select_batch(recent, cursor=2)
    assert tuple(message.msg_id for message in visible_only.new) == (3, 4)


def test_host_cursor_never_repeats_and_next_prompt_contains_only_increment(wired_mod):
    env = wired_mod
    env.factory.responses = [{"impression": IMPRESSION}, {"impression": NEXT_IMPRESSION}]
    env.view.messages = _turn(1, 2, NOW - 1000)
    _run_manual(env)
    first = env.mod.exposed_state()
    assert first["cursor"] == 2 and first["impression"] == IMPRESSION
    assert len(env.factory.calls) == 1
    assert json.loads(env.state_path.read_text(encoding="utf-8"))["cursor"] == 2

    assert "未提交" in env.mod._command("run")
    env.queue.run_all()
    assert len(env.factory.calls) == 1
    assert env.mod.exposed_state() == first

    env.view.messages += _turn(3, 4, NOW - 800)
    _run_manual(env)
    assert len(env.factory.calls) == 2
    assert env.mod.exposed_state()["cursor"] == 4
    assert env.mod.exposed_state()["impression"] == NEXT_IMPRESSION
    first_prompt, second_prompt = (call["user_text"] for call in env.factory.calls)
    marker = "【本次游标后的新增双边对话（唯一新增事实来源）】"
    first_new = first_prompt.split(marker, 1)[1]
    second_new = second_prompt.split(marker, 1)[1]
    assert "#1 用户" in first_new and "#2 助手" in first_new
    assert "#3 用户" in second_new and "#4 助手" in second_new
    assert "#1 用户" not in second_new and "#2 助手" not in second_new
    assert IMPRESSION in second_prompt.split(marker, 1)[0]  # 旧印象仅供滚动覆盖。
    assert len(env.history_path.read_text(encoding="utf-8").splitlines()) == 2


def test_restart_after_multiple_days_preserves_cursor_and_consumes_visible_increment(wired_mod):
    env = wired_mod
    env.view.messages = _turn(1, 2, NOW - 4 * 86400)
    _run_manual(env)
    assert env.mod.exposed_state()["cursor"] == 2

    env.mod.on_process_stop()
    assert env.mod.exposed_state() == {}
    assert env.mod.dynamic_blocks(object()) == ()
    assert env.mod.scheduled_jobs() == ()
    env.clock.value = NOW + 3 * 86400
    env.view.messages = _turn(3, 4, env.clock.value - 3600)
    env.mod.on_process_start()
    assert env.mod.exposed_state()["cursor"] == 2

    _run_manual(env)
    assert env.mod.exposed_state()["cursor"] == 4
    assert len(env.factory.calls) == 2
    latest = env.factory.calls[-1]["user_text"].split("【本次游标后的新增双边对话", 1)[1]
    assert "#3 用户" in latest and "#4 助手" in latest
    assert "#1 用户" not in latest and "#2 助手" not in latest


@pytest.mark.parametrize("messages", [
    (),
    (_message(1, NOW, "user", "只有用户发言而没有任何助手回应，不能形成完整双边片段。"),),
    (_message(1, NOW, "assistant", "只有助手发言而没有新的用户上下文，不能形成完整双边片段。"),),
    (
        _message(1, NOW - 1, "user", "嗯？？？"),
        _message(2, NOW, "assistant", "哦！！！"),
    ),
    (
        _message(1, NOW - 1, "user", "🙂🙂🙂……"),
        _message(2, NOW, "assistant", "！！！……"),
    ),
])
def test_no_new_incomplete_or_trivial_dialogue_has_zero_model_and_zero_files(wired_mod, messages):
    env = wired_mod
    env.view.messages = messages
    assert "未提交" in env.mod._command("run")
    env.queue.run_all()
    assert env.factory.calls == []
    assert env.mod.exposed_state()["cursor"] == 0
    assert env.mod.dynamic_blocks(object()) == ()
    assert not env.state_path.exists() and not env.history_path.exists()


@pytest.mark.parametrize("count", [0, 4, 5, 9])
def test_default_skeleton_and_external_cards_are_grouped_without_overload(wired_mod, count, caplog):
    env = wired_mod
    _register_cards(env.mod, count)
    groups = env.mod.group_cards()
    assert len(groups) == max(1, (count + 3) // 4)
    assert all(len(group) <= 4 for group in groups)
    env.factory.responses = [
        {
            "impression": IMPRESSION,
            **{card.slot: {"items": [f"{card.slot}客观条目"]} for card in group},
        }
        for group in groups
    ]
    env.view.messages = _turn(1, 2, NOW)
    assert "已提交" in env.mod._command("run")
    assert len(env.queue.jobs) == 1  # 多分组也在同一个串行队列任务内完成。
    env.queue.run_next()

    assert len(env.factory.calls) == len(groups)
    assert env.factory.responses == []
    for group, kwargs, call in zip(groups, env.factory.kwargs, env.factory.calls):
        card = kwargs["json_schema"]
        assert card["type"] == "object" and card["additionalProperties"] is False
        assert card["required"] == ["result"]
        properties = card["properties"]["result"]["properties"]
        assert list(properties) == ["impression", *(item.slot for item in group)]
        assert kwargs["result_key"] == "result" and kwargs["tail"] == ""
        assert call["history"] == []
        for item in group:
            assert f"【外部任务卡槽位 {item.slot}】" in call["user_text"]
            assert item.prompt_fragment in call["user_text"]
    if count == 0:
        assert "【外部任务卡槽位" not in env.factory.calls[0]["user_text"]
    assert env.mod.exposed_state()["cursor"] == 2
    assert env.mod.exposed_state()["last_returned_slots"] == [f"slot{i}" for i in range(count)]
    assert len(env.peer.events) == 1
    assert set(env.peer.events[0][1]["slots"]) == {f"slot{i}" for i in range(count)}
    assert caplog.records == []


def test_single_invalid_card_is_dropped_with_one_warning_and_does_not_hurt_peers(wired_mod, caplog):
    env = wired_mod
    assert env.mod.register_digest_card("calendar", "提取明确日程；无依据留空。", _slot_schema())
    assert env.mod.register_digest_card("shelf", "提取明确作品；无依据留空。", _slot_schema())
    env.factory.payload = {
        "impression": NEXT_IMPRESSION,
        "calendar": {"items": ["周六短途安排"]},
        "shelf": {"items": [123]},  # 仅该槽位违反 string 数组成员约束。
    }
    env.view.messages = _turn(1, 2, NOW)
    assert "已提交" in env.mod._command("run")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="mods.night_digest"):
        env.queue.run_next()

    assert len(caplog.records) == 1
    assert "shelf" in caplog.records[0].getMessage()
    state = env.mod.exposed_state()
    assert state["impression"] == NEXT_IMPRESSION and state["cursor"] == 2
    assert state["last_returned_slots"] == ["calendar"]
    assert state["last_dropped_slots"] == ["shelf"]
    calendar_path = env.data_dir / "cache" / "results" / "calendar.json"
    assert json.loads(calendar_path.read_text(encoding="utf-8")) == {"items": ["周六短途安排"]}
    assert not (env.data_dir / "cache" / "results" / "shelf.json").exists()
    history = [json.loads(line) for line in env.history_path.read_text(encoding="utf-8").splitlines()]
    assert history[0]["summary"] == NEXT_IMPRESSION
    assert history[0]["slots"] == ["calendar"] and history[0]["dropped"] == ["shelf"]
    event = env.peer.events[0][1]
    assert event["slots"] == {"calendar": {"items": ["周六短途安排"]}}
    assert event["dropped"] == ["shelf"]


def test_slot_delivery_event_and_exposed_state_are_targeted_detached_and_json_safe(wired_mod):
    env = wired_mod
    assert env.mod.register_digest_card("calendar", "只提取明确日程。", _slot_schema())
    detached = env.mod.exposed_state()
    detached["impression"] = "伪造印象"
    detached["slots"].append("伪造槽位")
    assert env.mod.exposed_state()["impression"] == ""
    assert env.mod.exposed_state()["slots"] == ["calendar"]

    env.factory.payload = {"impression": IMPRESSION, "calendar": {"items": ["周日复诊"]}}
    env.view.messages = _turn(1, 2, NOW)
    _run_manual(env)
    state = env.mod.exposed_state()
    assert state["cursor"] == 2 and state["cursor_start"] == 0 and state["cursor_end"] == 2
    assert state["last_returned_slots"] == ["calendar"] and state["last_dropped_slots"] == []
    assert state["queued"] is False and "calendar" in state["last_summary"]
    json.dumps(state, ensure_ascii=False, allow_nan=False)
    changed = copy.deepcopy(state)
    changed["last_returned_slots"].append("shelf")
    assert env.mod.exposed_state()["last_returned_slots"] == ["calendar"]

    assert len(env.peer.events) == 1
    name, payload = env.peer.events[0]
    assert name == "on_night_digest_done"
    assert payload == {
        "trigger": "manual", "at": NOW, "start_id": 0, "end_id": 2,
        "impression": IMPRESSION,
        "slots": {"calendar": {"items": ["周日复诊"]}}, "dropped": [],
    }
    result_path = env.data_dir / "cache" / "results" / "calendar.json"
    assert json.loads(result_path.read_text(encoding="utf-8")) == {"items": ["周日复诊"]}
    history_text = env.history_path.read_text(encoding="utf-8")
    assert "第1段" not in history_text and "第2段" not in history_text  # 日结不留原始对话。


def test_none_peer_degrades_to_local_delivery_without_warning(wired_mod, caplog):
    env = wired_mod
    env.mod.bind_peer(None)
    assert env.mod.register_digest_card("calendar", "只提取明确日程。", _slot_schema())
    env.factory.payload = {"impression": IMPRESSION, "calendar": {"items": []}}
    env.view.messages = _turn(1, 2, NOW)
    assert "已提交" in env.mod._command("run")
    with caplog.at_level(logging.WARNING, logger="mods.night_digest"):
        env.queue.run_next()
    assert caplog.records == []
    assert env.peer.events == []
    assert env.mod.exposed_state()["cursor"] == 2
    assert (env.data_dir / "cache" / "results" / "calendar.json").is_file()


def test_impression_is_strictly_2_to_4_sentences_dynamic_only_and_can_be_blank(wired_mod, caplog):
    env = wired_mod
    assert env.mod.dynamic_blocks(object()) == ()
    env.view.messages = _turn(1, 2, NOW)
    _run_manual(env)
    block = env.mod.dynamic_blocks(object())
    assert isinstance(block, tuple) and len(block) == 1
    assert IMPRESSION in block[0]
    assert "仅作心里有数的背景底色" in block[0]
    assert "切忌主动提起" in block[0] and "反复复读" in block[0]
    first_system = env.factory.calls[0]["system_instruction"]
    assert IMPRESSION not in first_system and block[0] not in first_system

    # 本体槽非法只保留旧印象；水位与同组其它工作仍可正常完成。
    env.view.messages += _turn(3, 4, NOW + 60)
    env.factory.payload = {"impression": "只有一句，不符合阶段印象要求。"}
    assert "已提交" in env.mod._command("run")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="mods.night_digest"):
        env.queue.run_next()
    assert len(caplog.records) == 1
    assert env.mod.exposed_state()["cursor"] == 4
    assert env.mod.dynamic_blocks(object()) == block

    # 模型明确判断无明显跨天脉络时，滚动结果留空并完全停止注入。
    env.view.messages += _turn(5, 6, NOW + 120)
    env.factory.payload = {"impression": ""}
    caplog.clear()
    _run_manual(env)
    assert caplog.records == []
    assert env.mod.exposed_state()["impression"] == ""
    assert env.mod.dynamic_blocks(object()) == ()
    assert all(call["system_instruction"] == first_system for call in env.factory.calls)
    assert all(IMPRESSION not in call["system_instruction"] for call in env.factory.calls)


def test_impression_normalization_rejects_bad_shape_without_fabricated_truncation():
    module = importlib.import_module("mods.night_digest")
    assert module.digest.normalize_impression("") == ""
    assert module.digest.normalize_impression(" \n ") == ""
    for invalid in (None, 3, "只有一句。", "一。二。三。四。五。", "长" * 601):
        assert module.digest.normalize_impression(invalid) is None
        assert module.digest.render_dynamic_block(invalid) == ()
    for sentence_count in (2, 3, 4):
        text = "。".join(f"第{index}条客观脉络" for index in range(sentence_count)) + "。"
        assert module.digest.normalize_impression(text) == text
        assert text in module.digest.render_dynamic_block(text)[0]


def _local_time(hour, minute):
    return int(time.mktime((2027, 1, 8, hour, minute, 0, 0, 0, -1)))


def test_fixed_quiet_schedule_defers_model_to_queue_and_does_not_double_submit(wired_mod):
    env = wired_mod
    jobs = env.mod.scheduled_jobs()
    assert len(jobs) == 1
    interval, tick = jobs[0]
    assert interval == 60 and callable(tick)
    scheduled = _local_time(3, 0)
    env.clock.value = _local_time(2, 59)
    env.view.messages = _turn(1, 2, scheduled - 301)
    tick()
    assert env.queue.jobs == []  # 未到固定时刻。

    env.clock.value = scheduled
    env.view.messages = _turn(1, 2, scheduled - 10)
    tick()
    assert env.queue.jobs == []  # 到点但聊天尚未安静。
    env.view.messages = _turn(1, 2, scheduled - 301)
    tick()  # 没有 sleep_rhythm 事件，固定兜底仍独立可用。
    assert len(env.queue.jobs) == 1 and env.factory.calls == []
    tick()
    assert len(env.queue.jobs) == 1
    env.queue.run_next()
    assert len(env.factory.calls) == 1 and env.mod.exposed_state()["cursor"] == 2
    tick()
    assert env.queue.jobs == [] and len(env.factory.calls) == 1


def test_sleep_event_triggers_immediately_while_unrelated_event_is_inert(wired_mod):
    env = wired_mod
    env.view.messages = _turn(1, 2, NOW)  # 不安静、非固定时刻也不影响显式入睡事件。
    env.mod.on_event("unrelated", {})
    assert env.queue.jobs == []
    env.mod.on_event("on_entering_sleep", {})
    assert len(env.queue.jobs) == 1 and env.factory.calls == []
    env.mod.on_event("on_entering_sleep", {})
    assert len(env.queue.jobs) == 1
    env.queue.run_next()
    assert len(env.factory.calls) == 1
    env.mod.on_event("on_entering_sleep", {})
    assert env.queue.jobs == []
    assert env.peer.events[0][1]["trigger"] == "sleep_rhythm"


def test_sleep_event_deduplicates_across_minutes_by_cycle_id(wired_mod, monkeypatch):
    env = wired_mod
    clock = [NOW]
    monkeypatch.setattr(env.mod, "_now", lambda: clock[0])
    env.view.messages = _turn(1, 2, NOW)

    env.mod.on_event("on_entering_sleep", {"cycle_id": "2026-12-21"})
    assert len(env.queue.jobs) == 1
    env.queue.run_next()
    assert len(env.factory.calls) == 1

    # 跨分钟（甚至跨小时）再次收到同周期入睡事件，也不得重复触发反刍。
    clock[0] = NOW + 120
    env.view.messages = _turn(3, 4, clock[0])
    env.mod.on_event("on_entering_sleep", {"cycle_id": "2026-12-21"})
    assert env.queue.jobs == []
    assert len(env.factory.calls) == 1

    # 新周期的入睡事件正常触发。
    env.mod.on_event("on_entering_sleep", {"cycle_id": "2026-12-22"})
    assert len(env.queue.jobs) == 1


def test_digest_command_registration_status_and_force_run(wired_mod, caplog):
    env = wired_mod
    from app.command_names import RESERVED_COMMAND_NAMES

    attempted = []
    registrations = []

    def register(name, handler, *, usage):
        attempted.append(name)
        registrations.append((name, handler, usage))
        return True

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="mods.night_digest"):
        assert env.mod.bind_commands(register) is None
    # 单名契约：只尝试注册宿主允许的 /night_digest（不再尝试保留名 /digest）；
    # 注册被接受时启动期零 WARNING。
    assert attempted == [env.mod.COMMAND_NAME]
    assert env.mod.COMMAND_NAME == "/night_digest"
    assert len(registrations) == 1
    assert caplog.records == []
    name, handler, usage = registrations[0]
    assert name == "/night_digest" and re.fullmatch(r"/[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", name)
    assert name not in RESERVED_COMMAND_NAMES
    assert re.fullmatch(r"/[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", env.mod.COMMAND_NAME)
    assert env.mod.COMMAND_NAMES == ("/night_digest",)
    assert usage == env.mod.USAGE and callable(handler)
    assert env.mod.COMMAND_NAME in usage and "/digest" not in usage
    assert isinstance(handler("status"), str)
    assert handler("unknown") == usage
    env.view.messages = _turn(1, 2, NOW)
    assert isinstance(handler("run"), str) and len(env.queue.jobs) == 1
    env.queue.run_next()
    status = handler("status")
    assert isinstance(status, str) and IMPRESSION in status and "游标：0 → 2" in status
    source = inspect.getsource(env.mod.bind_commands) + inspect.getsource(env.mod._command)
    assert "is_admin" not in source and "admin_id" not in source

    # 宿主拒绝（register 返回 False）时：仍只尝试 1 次、恰 1 条 WARNING、不向宿主抛异常。
    refused = []

    def reject(command_name, handler, *, usage):
        refused.append(command_name)
        return False

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="mods.night_digest"):
        assert env.mod.bind_commands(reject) is None
    assert refused == [env.mod.COMMAND_NAME]
    assert len(caplog.records) == 1

    # 宿主抛异常时同样恰 1 条 WARNING、不向宿主抛异常，后台反刍照常可用。
    def explode(command_name, handler, *, usage):
        raise RuntimeError("host registry unavailable")

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="mods.night_digest"):
        assert env.mod.bind_commands(explode) is None
    assert len(caplog.records) == 1
    assert env.mod.scheduled_jobs() and isinstance(env.mod._command("status"), str)


def test_import_default_disabled_and_uninitialized_hooks_have_zero_io_or_logs(monkeypatch, caplog):
    module_name = "mods.night_digest"
    existing = {
        name: item for name, item in sys.modules.items()
        if name == module_name or name.startswith(module_name + ".")
    }
    for name in existing:
        sys.modules.pop(name, None)
    forbidden = {"open", "read_text", "read_bytes", "write_text", "write_bytes", "mkdir", "replace"}
    originals = {name: getattr(Path, name) for name in forbidden}
    for name in originals:
        def blocked(self, *args, **kwargs):
            raise AssertionError("module import or inert hook attempted file IO")
        monkeypatch.setattr(Path, name, blocked)
    caplog.clear()
    try:
        module = importlib.import_module(module_name)
        assert module.dynamic_blocks(object()) == ()
        assert module.scheduled_jobs() == ()
        assert module.exposed_state() == {}
        assert module.on_event("on_entering_sleep", {}) is None
        assert module._command("status") == "night_digest 未激活"
        assert caplog.records == []
    finally:
        for name in list(sys.modules):
            if name == module_name or name.startswith(module_name + "."):
                sys.modules.pop(name, None)
        sys.modules.update(existing)


def test_declaration_is_disabled_and_excludes_only_the_l1_cache():
    root = Path(__file__).parents[1]
    declaration = yaml.safe_load((root / "config" / "mods" / "night_digest.example.yaml").read_text(encoding="utf-8"))
    assert declaration["enabled"] is False
    assert declaration["module"] == "mods.night_digest"
    assert declaration["snapshot_exclude"] == ["modsdata/night_digest/cache"]


def test_dynamic_blocks_and_exposed_state_failures_have_exactly_one_log(wired_mod, monkeypatch, caplog):
    env = wired_mod
    with monkeypatch.context() as patch:
        patch.setattr(env.mod.digest, "render_dynamic_block", lambda value: (_ for _ in ()).throw(RuntimeError()))
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="mods.night_digest"):
            assert env.mod.dynamic_blocks(object()) == ()
        assert len(caplog.records) == 1
    with monkeypatch.context() as patch:
        patch.setattr(env.mod, "registered_slots", lambda: (_ for _ in ()).throw(RuntimeError()))
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="mods.night_digest"):
            assert env.mod.exposed_state() == {}
        assert len(caplog.records) == 1
    assert env.mod.dynamic_blocks(object()) == ()
    assert isinstance(env.mod.exposed_state(), dict)
    assert env.mod.scheduled_jobs() and isinstance(env.mod._command("status"), str)


def test_background_model_exception_is_contained_and_later_hooks_still_work(wired_mod, caplog):
    env = wired_mod
    env.view.messages = _turn(1, 2, NOW)
    env.factory.payload = RuntimeError("offline fake failure")
    assert "已提交" in env.mod._command("run")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="mods.night_digest"):
        env.queue.run_next()
    assert len(caplog.records) == 1
    state = env.mod.exposed_state()
    assert state["cursor"] == 0 and state["impression"] == "" and state["last_digest_at"] == 0
    assert not env.state_path.exists() and not env.history_path.exists()
    assert env.mod.dynamic_blocks(object()) == ()
    assert env.mod.scheduled_jobs() and isinstance(env.mod._command("status"), str)

    # 失败不推进游标，同一批新增可以在模型恢复后重新消费。
    env.factory.payload = {"impression": IMPRESSION}
    caplog.clear()
    _run_manual(env)
    assert caplog.records == []
    assert env.mod.exposed_state()["cursor"] == 2
    assert len(env.mod.dynamic_blocks(object())) == 1


def test_mod_source_has_no_proactive_delivery_or_kernel_imports():
    package = Path(__file__).parents[1] / "mods" / "night_digest"
    forbidden = {"poll_outbound", "gate_signal", "collect_outbound", "handle_turn"}
    for source_path in package.glob("*.py"):
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "app" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.level or (node.module or "").split(".")[0] != "app"
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.name not in forbidden
            elif isinstance(node, ast.Attribute):
                assert node.attr not in forbidden


def test_persistence_round_trip_uses_only_l0_text_files_and_l1_json_cache(wired_mod):
    env = wired_mod
    assert env.mod.register_digest_card("calendar", "只提取明确日程。", _slot_schema())
    env.factory.payload = {"impression": IMPRESSION, "calendar": {"items": ["周六出行"]}}
    env.view.messages = _turn(1, 2, NOW)
    _run_manual(env)
    files = sorted(
        path.relative_to(env.data_dir).as_posix()
        for path in env.data_dir.rglob("*") if path.is_file()
    )
    assert files == ["cache/results/calendar.json", "history.jsonl", "impressions.json", "params.yaml"]
    assert all(Path(name).suffix in {".json", ".jsonl", ".yaml"} for name in files)
    assert list(env.data_dir.rglob("*.sqlite*")) == []
    assert "# 本地固定安静兜底时刻" in env.params_path.read_text(encoding="utf-8")
    restored = env.mod.load_state(env.state_path)
    assert restored.cursor == 2 and restored.impression == IMPRESSION
    history = env.mod.load_history(env.history_path)
    assert len(history) == 1 and history[0]["end_id"] == 2 and history[0]["slots"] == ["calendar"]


def test_store_rejects_forbidden_paths_and_non_whitelisted_suffixes(tmp_path, caplog):
    module = importlib.import_module("mods.night_digest")
    cases = (
        (module.save_state, (tmp_path / "memory" / "impressions.json", module.DigestState())),
        (module.save_history, (tmp_path / "data" / "history.jsonl", [])),
        (module.save_slot_result, (tmp_path / "memory", "calendar", {"items": []})),
        (module.save_state, (tmp_path / "modsdata" / "night_digest" / "state.sqlite", module.DigestState())),
        (module.save_history, (tmp_path / "modsdata" / "night_digest" / "history.txt", [])),
    )
    for function, args in cases:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="mods.night_digest"):
            assert function(*args) is False
        assert len(caplog.records) == 1
    assert not (tmp_path / "memory").exists() and not (tmp_path / "data").exists()


def test_store_allows_workspace_under_data_parent_dir(tmp_path, caplog):
    """P0-3：工作区建在 tmp_path/data/ws 下时，night_digest 参数/状态/历史/槽位均正常持久化。"""
    module = importlib.import_module("mods.night_digest")
    data_dir = tmp_path / "data" / "ws" / "modsdata" / "night_digest"
    caplog.clear()
    params = module.load_params(data_dir / "params.yaml")
    assert (data_dir / "params.yaml").is_file()
    state = module.DigestState(impression=IMPRESSION, cursor=4, last_digest_at=NOW)
    assert module.save_state(data_dir / "impressions.json", state) is True
    assert module.load_state(data_dir / "impressions.json") == state
    assert module.save_slot_result(data_dir, "calendar", {"items": ["周六出行"]}) is True
    rec = {"at": NOW, "start_id": 1, "end_id": 4, "summary": IMPRESSION, "slots": ["calendar"], "dropped": []}
    assert module.save_history(data_dir / "history.jsonl", [rec]) is True
    assert len(module.load_history(data_dir / "history.jsonl")) == 1
    assert params.digest_hour == 3
    # modsdata 内越界仍拒绝
    assert module.save_state(data_dir / ".." / "memory" / "impressions.json", state) is False


# --- 真实宿主加载回归（app.mod_host 真加载 mods.night_digest，零 mock 宿主加载链） ---


class _HostView:
    """只读数据口替身：宿主只要求三个只读方法，绝不写入。"""

    def __init__(self):
        self.messages = ()

    def active_window(self):
        return tuple(self.messages)

    def last_recalled(self):
        return ()

    def system_state(self, key):
        return None


def _purge_mods_modules():
    saved = {
        name: module for name, module in sys.modules.items()
        if name == "mods" or name.startswith("mods.")
    }
    for name in saved:
        sys.modules.pop(name, None)
    return saved


def _restore_mods_modules(saved):
    for name in [name for name in sys.modules if name == "mods" or name.startswith("mods.")]:
        del sys.modules[name]
    sys.modules.update(saved)


def _repo_snapshot(repo_root):
    """仓库内可能被本次加载触碰的两棵目录树的文件清单（不存在记 None）。"""
    snapshot = {}
    for relative in ("mods/night_digest", "modsdata"):
        base = repo_root / relative
        if base.exists():
            snapshot[relative] = sorted(path.relative_to(repo_root).as_posix() for path in base.rglob("*"))
        else:
            snapshot[relative] = None
    return snapshot


@pytest.fixture
def real_host_factory(tmp_path, repo_root, example_yaml_path):
    """真实 ModHost + 真实 load_config + 真实 mods/night_digest 源码；只把声明/数据指向 tmp_path。"""
    saved = _purge_mods_modules()
    before = _repo_snapshot(repo_root)
    config_dir = tmp_path / "config" / "mods"
    config_dir.mkdir(parents=True, exist_ok=True)

    def build(*, enabled=True, host_enabled=True, async_worker=True):
        declaration = {
            "enabled": enabled,
            "module": "mods.night_digest",
            "snapshot_exclude": ["modsdata/night_digest/cache"],
        }
        (config_dir / "night_digest.yaml").write_text(yaml.safe_dump(declaration), encoding="utf-8")
        raw = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
        raw["mod_host"].update(
            enabled=host_enabled,
            config_dir=str(config_dir),
            data_dir=str(tmp_path / "modsdata"),
            inject_enabled=True,
            gate_enabled=True,
        )
        raw["async_worker"]["enabled"] = async_worker
        (tmp_path / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
        config = load_config("config.yaml", repo_root=tmp_path)
        return mod_host.ModHost(repo_root, config, view=_HostView())

    try:
        yield build
    finally:
        _restore_mods_modules(saved)
        # 加载与钩子不得在仓库内留下任何新文件（modsdata/night_digest 也不许被真实写入）。
        assert _repo_snapshot(repo_root) == before


def test_real_host_load_binds_every_hook_with_single_command_and_zero_warnings(
    real_host_factory, tmp_path, repo_root, caplog, monkeypatch
):
    caplog.set_level(logging.DEBUG)
    host = real_host_factory()

    # ① 真实声明解析：snapshot_exclude 被宿主接受。
    assert dict(host.mods()) == {
        "night_digest": mod_host.ModDeclaration(
            "night_digest", "mods.night_digest", ("modsdata/night_digest/cache",)
        ),
    }
    declaration = host.mods()["night_digest"]
    assert declaration.snapshot_exclude == ("modsdata/night_digest/cache",)

    # ② 真实 import：模块来自仓库源码，不是替身。
    module = sys.modules["mods.night_digest"]
    assert host._modules["night_digest"] is module
    assert Path(module.__file__).resolve() == (repo_root / "mods" / "night_digest" / "__init__.py").resolve()

    # ③ 命令注册恰 1 条 /night_digest；加载期零 WARNING/ERROR，尤其不得出现保留名告警。
    assert host.mod_command_names() == ("/night_digest",)
    assert "/digest" not in host.mod_command_names()
    assert host.dispatch_mod_command("/night_digest", "status", is_admin=True) == "night_digest 未激活"
    assert host.dispatch_mod_command("/night_digest", "status", is_admin=False) is None
    assert host.dispatch_mod_command("/digest", "status", is_admin=True) is None
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []
    assert "host rejected command registration" not in caplog.text

    # ④ 真实绑定：view / peer / fast worker / 动态任务卡工厂。
    assert isinstance(module._view, mod_host.ReadOnlyViewHandle)
    assert isinstance(module._peer, mod_host.Peer)
    assert callable(module._submit)
    assert callable(module._factory)

    # ⑤ 生命周期钩子与只读状态面全部可用；未声明的 on_turn_end 保持零调用、零日志。
    for hook in ("on_process_start", "on_process_stop", "on_event", "dynamic_blocks", "exposed_state", "scheduled_jobs"):
        assert callable(getattr(module, hook, None)), hook
    assert not hasattr(module, "on_turn_end")
    turn = mod_host.TurnInfo((1, 2), "hello", 42)
    assert host.call_hook("on_turn_end", turn) == ()

    monkeypatch.setattr(module, "find_repo_root", lambda source: tmp_path)
    assert host.call_hook("on_process_start") == ()
    jobs = host.scheduled_jobs()
    assert len(jobs) == 1 and jobs[0][0] == 60.0 and callable(jobs[0][1])
    assert host.peer_state("night_digest")["cursor"] == 0
    assert isinstance(module.exposed_state(), dict)
    assert host.call_hook("dynamic_blocks", turn) == ((),)  # 钩子真实被派发（当前零注入）。
    assert host.collect_dynamic_blocks(turn) == ()
    assert host.call_hook("on_event", "unrelated_event", {}) == ()
    host.publish("host_probe", "unrelated_event", {})
    assert host.call_hook("on_process_stop") == ()
    assert host.scheduled_jobs() == ()
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []
    assert (tmp_path / "modsdata" / "night_digest" / "params.yaml").is_file()


def test_real_host_disabled_declaration_is_not_imported_and_changes_nothing(real_host_factory, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    host = real_host_factory(enabled=False)

    assert dict(host.mods()) == {}
    assert "mods" not in sys.modules and "mods.night_digest" not in sys.modules
    assert host.mod_command_names() == ()
    assert host.dispatch_mod_command("/night_digest", "status", is_admin=True) is None
    turn = mod_host.TurnInfo((1, 2), "hello", 42)
    assert host.call_hook("on_process_start") == ()
    assert host.call_hook("on_turn_end", turn) == ()
    assert host.call_hook("on_event", "on_entering_sleep", {}) == ()
    assert host.call_hook("dynamic_blocks", turn) == ()
    assert host.scheduled_jobs() == ()
    assert host.collect_dynamic_blocks(turn) == ()
    assert host.peer_state("night_digest") == {}
    host.publish("host_probe", "on_entering_sleep", {})
    assert host.active_window() == () and host.last_recalled() == () and host.system_state("k") is None
    assert caplog.records == []
    assert not (tmp_path / "modsdata").exists()


def test_status_after_restart_does_not_contradict_persisted_digest(wired_mod):
    """验收报告 4.4：重启恢复持久化状态后，/night_digest status 不得同时显示最近反刍时间与“尚未执行夜间反刍”。"""
    env = wired_mod
    assert env.mod.register_digest_card("calendar", "只提取明确日程。", _slot_schema())
    env.view.messages = _turn(1, 2, NOW)
    env.factory.payload = {"impression": IMPRESSION, "calendar": {"items": ["周日复诊"]}}

    _run_manual(env)
    before = env.mod._command("status")
    assert "游标：0 → 2" in before and "尚未执行夜间反刍" not in before

    # 模拟进程重启：仅从磁盘重新加载 state，内存 last_summary 应与持久化记录一致。
    env.mod.on_process_stop()
    env.mod.on_process_start()
    after = env.mod._command("status")
    assert "游标：0 → 2" in after
    assert "尚未执行夜间反刍" not in after
    assert "calendar" in after
    assert "尚未执行夜间反刍" not in env.mod.exposed_state()["last_summary"]
