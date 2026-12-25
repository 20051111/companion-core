"""M1 双轴演化与活跃窗口切片：固定时钟，纯离线。"""

import ast
import copy
import importlib
import inspect
import json
import logging
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.rawlog import RawMessage
from mods.mood_climate.climate import (
    ClimateParams, ClimateState, apply_assessment, apply_proactive_outcome, decay, dynamic_blocks,
    initial_state, overnight, snapshot,
)
from mods.mood_climate.window import select_batch

NOW = 1_800_000_000
REASON = "对方明确提出暂停聊天"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def params():
    return ClimateParams()


def _state(v, c):
    return ClimateState(valence=v, clinginess=c, reason=REASON, cursor=7,
                        updated_at=NOW, last_eval_at=NOW)


def _assessment(v, c):
    return {"valence": v, "clinginess": c, "reason": REASON}


def test_personal_baselines_and_decay():
    p = ClimateParams(valence_base=65, clinginess_base=35)
    base = initial_state(p, NOW)
    assert (base.valence, base.clinginess, base.cursor) == (65, 35, 0)
    assert not base.reason and not dynamic_blocks(base, p)
    state = _state(20, 80)
    assert decay(state, p, NOW - 3600) == state
    later = decay(state, p, NOW + 3600)
    assert 20 < later.valence <= 65 and 35 <= later.clinginess < 80
    assert (later.cursor, later.last_eval_at) == (7, NOW)
    settled = decay(state, p, NOW + 30 * 86400)
    assert not settled.reason and not dynamic_blocks(settled, p)


def test_direction_damping_and_cursor(params):
    base = initial_state(params, NOW)
    down = apply_assessment(base, params, _assessment(-2, 0), 7, NOW)
    up = apply_assessment(base, params, _assessment(2, 0), 7, NOW)
    assert 0 < up.valence - 50 < 50 - down.valence < 50
    assert 50 - down.valence <= params.max_delta
    assert down.clinginess == up.clinginess == 50
    assert (down.cursor, down.last_eval_at, down.reason) == (7, NOW, REASON)
    assert apply_assessment(down, params, _assessment(2, 2), 7, NOW) == down
    cleared = apply_assessment(down, params, _assessment(0, 0), 8, NOW)
    assert not cleared.reason and cleared.valence == down.valence
    mixed = apply_assessment(base, params, _assessment(-1, 1), 9, NOW)
    assert mixed.valence < 50 < mixed.clinginess


@pytest.mark.parametrize("direction", [-2, 2])
def test_repeated_changes_stay_bounded(params, direction):
    state = initial_state(params, NOW)
    for end in range(1, 101):
        state = apply_assessment(state, params, _assessment(direction, direction), end, NOW)
        assert 0 <= state.valence <= 100 and 0 <= state.clinginess <= 100


@pytest.mark.parametrize("bad", [
    {}, _assessment(-3, 0), _assessment(0, 3), _assessment(True, 1),
    _assessment(1, 0.5), _assessment("2", 0), {**_assessment(1, 1), "reason": []},
])
def test_invalid_assessment_is_atomic(params, bad):
    state = _state(20, 30)
    with pytest.raises(ValueError):
        apply_assessment(state, params, bad, 8, NOW + 60)
    assert state == _state(20, 30)


@pytest.mark.parametrize("v,c", [(-2, 0), (0, 1)])
@pytest.mark.parametrize("reason", ["", "   "])
def test_nonzero_direction_requires_reason_before_advancing(params, v, c, reason):
    state = _state(20, 30)
    result = {**_assessment(v, c), "reason": reason}
    with pytest.raises(ValueError, match="原因"):
        apply_assessment(state, params, result, 8, NOW + 60)
    assert state == _state(20, 30)
    assert apply_assessment(state, params, result, 7, NOW + 60) is state


@pytest.mark.parametrize("reason", ["", "   "])
def test_zero_directions_allow_blank_reason(params, reason):
    result = {**_assessment(0, 0), "reason": reason}
    state = apply_assessment(_state(20, 30), params, result, 8, NOW + 60)
    assert (state.cursor, state.last_eval_at, state.reason) == (8, NOW + 60, "")


def test_overnight_clears_minor_reason_but_preserves_deep_residue(params):
    morning = NOW + 8 * 3600
    mild = overnight(_state(47, 53), params, morning)
    assert (mild.valence, mild.clinginess) == (50, 50)
    assert not mild.reason and not dynamic_blocks(mild, params)
    deep = overnight(_state(5, 10), params, morning)
    assert 5 < deep.valence < 50 and 10 < deep.clinginess < 50
    assert deep.cursor == 7


def test_snapshot_is_detached_and_dynamic_text_hides_scores(params):
    neutral = initial_state(params, NOW)
    assert not dynamic_blocks(neutral, params)
    state = _state(17, 23)
    view = snapshot(state, params)
    assert (view["valence"], view["clinginess"], view["reason"]) == (17, 23, REASON)
    assert (view["valence_label"], view["clinginess_label"]) == ("闷", "收着")
    view["valence"] = 99
    assert snapshot(state, params)["valence"] == 17
    text = "".join(dynamic_blocks(state, params))
    assert REASON in text and not any(ch.isdigit() for ch in text)


def _turn(start, end, at):
    return [
        RawMessage(start, at - 10, "user", "我想认真聊聊昨天讨论的那件事，之前还有些话没说完。", ()),
        RawMessage(end, at, "assistant", "好，我们接着昨天的话题聊，先从你没说完的部分开始。", ()),
    ]


def test_force_requires_fresh_bilateral_evidence():
    pair = _turn(2, 5, NOW)
    for messages in ([], pair[:1], pair[1:]):
        assert select_batch(messages, cursor=0, now=NOW, force=True) is None
    assert select_batch(pair, cursor=5, now=NOW, force=True) is None
    assert select_batch(pair, cursor=2, now=NOW, force=True) is None


def test_context_gaps_and_unanswered_tail():
    old = _turn(10, 14, NOW - 60)
    fresh = _turn(21, 32, NOW - 30)
    tail = _turn(40, 49, NOW)
    messages = old + fresh + tail[:1]
    batch = select_batch(messages, cursor=14, now=NOW, force=True)
    assert list(batch.context) == old and list(batch.new) == fresh
    assert batch.end_id == 32
    assert select_batch(messages, cursor=batch.end_id, now=NOW, force=True) is None
    resumed = select_batch(messages + tail[1:], cursor=batch.end_id, now=NOW, force=True)
    assert list(resumed.new) == tail and resumed.end_id == 49
    truncated = select_batch(fresh, cursor=3, now=NOW, force=True)
    assert not truncated.context and list(truncated.new) == fresh


def test_quiet_cooldown_and_trivial_exchange():
    pair = _turn(1, 2, NOW - 60) + _turn(3, 4, NOW)
    assert select_batch(pair, cursor=0, now=NOW + 899) is None
    ready = select_batch(pair, cursor=0, now=NOW + 901)
    assert list(ready.new) == pair and ready.end_id == 4
    assert select_batch(pair, cursor=ready.end_id, now=NOW + 1800) is None
    short = [RawMessage(1, NOW - 10, "user", "几点？", ()),
             RawMessage(2, NOW, "assistant", "三点。", ())]
    assert select_batch(short, cursor=0, now=NOW + 901) is None


def test_active_chat_requires_elapsed_interval_and_enough_new_turns():
    messages = []
    for i in range(8):
        messages.extend(_turn(2 * i + 1, 2 * i + 2, NOW - (7 - i) * 520))
    assert select_batch(messages, cursor=0, now=NOW, last_eval_at=NOW - 3599) is None
    assert select_batch(messages, cursor=2, now=NOW, last_eval_at=NOW - 3700) is None
    ready = select_batch(messages, cursor=0, now=NOW, last_eval_at=NOW - 3700)
    assert list(ready.new) == messages and ready.end_id == 16
    assert select_batch(messages, cursor=0, now=NOW).end_id == 16


@pytest.mark.parametrize("users,replies", [(8, 1), (1, 8), (8, 8)])
def test_same_role_runs_count_as_one_thin_turn(users, replies):
    roles = ["user"] * users + ["assistant"] * replies
    messages = [RawMessage(i, NOW, role, "嗯", ()) for i, role in enumerate(roles, 1)]
    assert select_batch(messages, cursor=0, now=NOW, last_eval_at=NOW - 3600) is None
    assert select_batch(messages, cursor=0, now=NOW + 900) is None
    forced = select_batch(messages, cursor=0, now=NOW, force=True)
    assert list(forced.new) == messages and forced.end_id == len(messages)


def test_complete_turns_preserve_groups_in_context_and_new_slice():
    roles = ["user", "user", "assistant", "assistant"] * 12 + ["user", "user"]
    messages = [RawMessage(i, NOW, role, "嗯", ()) for i, role in enumerate(roles, 1)]
    unordered = messages[::-1] + messages[4:20]
    assert select_batch(unordered, cursor=20, now=NOW, last_eval_at=NOW - 3600) is None
    ready = select_batch(unordered, cursor=16, now=NOW, last_eval_at=NOW - 3600)
    assert list(ready.context) == messages[4:16]
    assert list(ready.new) == messages[16:48] and ready.end_id == 48
    reply = RawMessage(51, NOW, "assistant", "好", ())
    resumed = select_batch(unordered + [reply], cursor=ready.end_id, now=NOW, force=True)
    assert list(resumed.new) == messages[48:] + [reply]


@pytest.mark.parametrize("fraction,ready", [(0.25, False), (0.5, True), (0.75, True)])
def test_fractional_assessment_time_anchors_long_chat(params, fraction, ready):
    at = NOW - 3600 + 0.5
    state = apply_assessment(initial_state(params, at), params, _assessment(0, 0), 2, at)
    assert state.last_eval_at == at
    messages = []
    for i in range(8):
        messages.extend(_turn(2 * i + 3, 2 * i + 4, NOW - (7 - i) * 60))
    now = NOW + fraction
    assert select_batch(messages, cursor=state.cursor, now=now) is None
    batch = select_batch(messages, cursor=state.cursor, now=now, last_eval_at=state.last_eval_at)
    assert (batch is not None) is ready


@pytest.mark.parametrize("bad", [True, False, float("nan"), float("inf"), -float("inf")])
def test_invalid_evaluation_times_are_rejected(params, bad):
    pair = _turn(1, 2, NOW)
    assert select_batch(pair, cursor=0, now=bad, force=True) is None
    assert select_batch(pair, cursor=0, now=NOW, last_eval_at=bad, force=True) is None
    with pytest.raises(ValueError):
        apply_assessment(initial_state(params, NOW), params, _assessment(0, 0), 2, bad)


class _FakeQueue:
    """可控的 CC-07 队列：只排队，由测试显式执行，不起线程。"""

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
        self.payload = _assessment(1, -1)
        self.kwargs = []
        self.clients = []

    def __call__(self, **kwargs):
        self.kwargs.append(copy.deepcopy(kwargs))
        client = _FakeClient(self.payload)
        self.clients.append(client)
        return client

    @property
    def calls(self):
        return [call for client in self.clients for call in client.calls]


@pytest.fixture
def wired_mod(tmp_path, monkeypatch):
    """完整接线，但仓库根、时钟、窗口、模型与队列全部为隔离 Fake。"""
    module = importlib.import_module("mods.mood_climate")
    module.on_process_stop()
    monkeypatch.setattr(module, "find_repo_root", lambda source: tmp_path)
    clock = SimpleNamespace(value=NOW)
    monkeypatch.setattr(module, "_now", lambda: clock.value)
    view = SimpleNamespace(messages=())
    view.active_window = lambda: tuple(view.messages)
    view.system_state = lambda key: None
    queue = _FakeQueue()
    factory = _FakeFactory()
    module.on_process_start()
    module.bind_view(view)
    module.bind_fast_worker(queue.submit)
    module.bind_background_client_factory(factory)
    env = SimpleNamespace(
        mod=module, root=tmp_path, clock=clock, view=view, queue=queue, factory=factory,
        params_path=tmp_path / "modsdata" / "mood_climate" / "params.yaml",
        state_path=tmp_path / "modsdata" / "mood_climate" / "state.json",
    )
    try:
        yield env
    finally:
        module.on_process_stop()
        module.bind_view(None)
        module.bind_fast_worker(None)
        module.bind_background_client_factory(None)
        module.bind_peer(None)


def test_import_and_uninitialized_hooks_are_inert(monkeypatch, caplog):
    """关闭态不 import mod；重导入与未启动挂钩均无 IO、日志或隐式启动。"""
    module_name = "mods.mood_climate"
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
            raise AssertionError("module import attempted file IO")
        monkeypatch.setattr(Path, name, blocked)
    caplog.clear()
    try:
        module = importlib.import_module(module_name)
        assert not caplog.records
        assert module.dynamic_blocks(object()) == ()
        assert module.scheduled_jobs() == ()
        assert module.exposed_state() == {}
        assert caplog.records == []
    finally:
        sys.modules.pop(module_name, None)
        sys.modules.update(existing)


def test_host_evaluation_advances_cursor_once_and_never_repeats(wired_mod):
    env = wired_mod
    env.factory.payload = _assessment(1, -1)
    pair = _turn(1, 2, NOW - 1000)
    env.view.messages = pair

    reply = env.mod._command("eval")
    assert "已提交" in reply and len(env.queue.jobs) == 1
    assert env.factory.calls == []  # 同步命令只投递，模型只在 CC-07 任务内调用
    env.queue.run_next()
    first = env.mod.exposed_state()
    assert first["cursor"] == 2
    assert (first["valence_value"], first["clinginess_value"]) == (54, 43)
    assert len(env.factory.calls) == 1
    assert json.loads(env.state_path.read_text(encoding="utf-8"))["cursor"] == 2

    before = copy.deepcopy(first)
    assert "未提交" in env.mod._command("eval")
    env.queue.run_all()
    assert env.mod.exposed_state() == before
    assert len(env.factory.calls) == 1

    env.view.messages = pair + _turn(3, 4, NOW - 800)
    env.mod._command("eval")
    env.queue.run_all()
    assert env.mod.exposed_state()["cursor"] == 4
    assert len(env.factory.calls) == 2
    first_prompt, second_prompt = (call["user_text"] for call in env.factory.calls)
    first_new = first_prompt.split("【本次新增双边片段", 1)[1]
    second_new = second_prompt.split("【本次新增双边片段", 1)[1]
    assert "#1 用户" in first_new and "#2 我" in first_new
    assert "#3 用户" in second_new and "#4 我" in second_new
    assert "#1 用户" not in second_new and "#2 我" not in second_new
    assert "#1 用户" in second_prompt.split("【本次新增双边片段", 1)[0]  # 仅作只读前情


@pytest.mark.parametrize("messages", [
    [],
    _turn(1, 2, NOW - 1000)[:1],
    _turn(1, 2, NOW - 1000)[1:],
])
def test_force_without_complete_new_bilateral_slice_has_zero_model_calls(wired_mod, messages):
    env = wired_mod
    env.view.messages = messages
    env.mod._command("eval")
    env.queue.run_all()
    assert env.factory.calls == []
    assert env.mod.exposed_state()["cursor"] == 0


def test_eval_reply_distinguishes_every_rejection_reason(wired_mod):
    """``/mood eval`` 未投递时必须回报**真实原因**，不得再混成一句笼统的「评估未提交」。"""
    env = wired_mod

    env.view.messages = ()
    reply = env.mod._command("eval")
    assert "未提交" in reply and "窗口为空" in reply
    assert env.queue.jobs == []

    env.mod.bind_view(None)
    reply = env.mod._command("eval")
    assert "未提交" in reply and "视图未绑定" in reply
    env.mod.bind_view(env.view)

    def broken_view():
        raise RuntimeError("host view offline")
    original = env.view.active_window
    env.view.active_window = broken_view
    reply = env.mod._command("eval")
    assert "未提交" in reply and "读取失败" in reply
    env.view.active_window = original

    env.view.messages = _turn(1, 2, NOW - 1000)
    env.mod.bind_fast_worker(None)
    reply = env.mod._command("eval")
    assert "未提交" in reply and "队列不可用" in reply
    assert "async_worker.enabled=false" in reply
    assert "评估功能不可用" in reply
    assert "详见 config.yaml" in reply
    env.mod.bind_fast_worker(env.queue.submit)

    env.view.messages = _turn(1, 2, NOW - 1000)[:1]
    reply = env.mod._command("eval")
    assert "未提交" in reply and "完整双边轮次" in reply
    assert env.queue.jobs == [] and env.factory.calls == []

    env.view.messages = _turn(1, 2, NOW - 1000)
    assert "已提交" in env.mod._command("eval")
    assert len(env.queue.jobs) == 1
    reply = env.mod._command("eval")
    assert "未提交" in reply and "排队" in reply
    env.queue.run_next()
    assert len(env.factory.calls) == 1

    reply = env.mod._command("eval")
    assert "未提交" in reply and "无新增" in reply
    assert env.queue.jobs == [] and len(env.factory.calls) == 1


def test_eval_reports_queue_rejection_and_never_sticks(wired_mod, caplog):
    """宿主队列拒投 / 抛异常时回报原因，且不得把 pending 水位卡死。"""
    env = wired_mod
    env.view.messages = _turn(1, 2, NOW - 1000)

    def no_handle(job, *, priority):
        assert priority == "low"
        return None
    env.mod.bind_fast_worker(no_handle)
    reply = env.mod._command("eval")
    assert "未提交" in reply and "未返回任务句柄" in reply

    def raising(job, *, priority):
        raise RuntimeError("queue closed")
    env.mod.bind_fast_worker(raising)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=env.mod.__name__):
        reply = env.mod._command("eval")
    assert "未提交" in reply and "拒绝" in reply
    assert len(caplog.records) == 1

    env.mod.bind_fast_worker(env.queue.submit)
    assert "已提交" in env.mod._command("eval")
    env.queue.run_next()
    assert len(env.factory.calls) == 1
    assert env.mod.exposed_state()["cursor"] == 2


def test_scheduled_tick_honours_cooldown_and_defers_model_to_queue(wired_mod):
    env = wired_mod
    before = env.mod.exposed_state()
    env.view.messages = _turn(1, 2, NOW - 30) + _turn(3, 4, NOW)
    jobs = env.mod.scheduled_jobs()
    assert len(jobs) == 1
    interval, tick = jobs[0]
    assert interval == 60 and callable(tick)

    tick()
    env.clock.value = NOW + 899
    tick()
    assert env.queue.jobs == [] and env.factory.calls == []
    env.clock.value = NOW + 900
    tick()
    assert len(env.queue.jobs) == 1 and env.factory.calls == []
    tick()  # 排队期间不重复投递
    assert len(env.queue.jobs) == 1
    env.queue.run_next()
    assert len(env.factory.calls) == 1
    assert env.mod.exposed_state()["cursor"] == 4
    env.clock.value += 3600
    tick()  # 已消费的水位不因后续冷却重新计分
    assert env.queue.jobs == []
    assert env.mod.exposed_state() != before


def test_long_chat_fallback_submits_only_after_interval_and_turn_threshold(wired_mod):
    env = wired_mod
    for index in range(8):
        env.view.messages += tuple(_turn(2 * index + 1, 2 * index + 2, NOW + index * 450))
    jobs = env.mod.scheduled_jobs()
    assert len(jobs) == 1
    interval, tick = jobs[0]
    assert interval == 60 and callable(tick)
    env.clock.value = NOW + 3599
    tick()
    assert env.queue.jobs == []
    env.clock.value = NOW + 3600
    tick()
    assert len(env.queue.jobs) == 1
    env.queue.run_next()
    assert env.mod.exposed_state()["cursor"] == 16
    assert len(env.factory.calls) == 1

    # force 跳过等待，不跳过游标；等待新的完整双边轮次后立即可评。
    assert "未提交" in env.mod._command("eval")
    env.view.messages += tuple(_turn(17, 18, NOW + 4000))
    env.mod._command("eval")
    env.queue.run_next()
    assert env.mod.exposed_state()["cursor"] == 18
    assert len(env.factory.calls) == 2


def test_cc06_task_card_schema_and_dict_or_list_results(wired_mod):
    env = wired_mod
    env.view.messages = _turn(1, 2, NOW - 1000)
    card = env.mod.evaluator.build_task_card()
    assert card["type"] == "object" and card["additionalProperties"] is False
    assert card["required"] == [env.mod.evaluator.RESULT_KEY]
    slot = card["properties"][env.mod.evaluator.RESULT_KEY]
    assert slot["type"] == "object"
    assert slot["properties"]["valence"]["minimum"] == -2
    assert slot["properties"]["valence"]["maximum"] == 2

    for end, payload in ((2, _assessment(2, -2)), (4, [_assessment(-2, 1)])):
        if end == 4:
            env.view.messages += tuple(_turn(3, 4, NOW - 800))
        env.factory.payload = payload
        env.mod._command("eval")
        env.queue.run_next()
        assert env.mod.exposed_state()["cursor"] == end
    assert len(env.factory.kwargs) == 2
    for kwargs in env.factory.kwargs:
        assert kwargs["json_schema"] == card
        assert kwargs["result_key"] == "assessment"
        assert kwargs["tail"] == ""
    for call in env.factory.calls:
        assert call["history"] == []
        assert "本次新增双边片段" in call["user_text"]
        assert "valence_value" not in call["system_instruction"]


@pytest.mark.parametrize("payload", [
    {},
    {"valence": 1, "clinginess": 0},
    {"valence": 3, "clinginess": 0, "reason": REASON},
    {"valence": 0, "clinginess": -3, "reason": REASON},
    {"valence": 1, "clinginess": 0, "reason": []},
    {"valence": 1, "clinginess": 0, "reason": "长" * 61},
    [_assessment(1, 0), _assessment(0, 1)],
    {"valence": 1, "clinginess": 0, "reason": ""},
])
def test_invalid_cc06_results_abandon_round_without_state_or_cursor_change(wired_mod, payload, caplog):
    env = wired_mod
    env.view.messages = _turn(1, 2, NOW - 1000)
    before = env.mod.exposed_state()
    env.factory.payload = payload
    caplog.clear()
    env.mod._command("eval")
    with caplog.at_level(logging.WARNING, logger=env.mod.evaluator.__name__):
        env.queue.run_next()
    assert len(caplog.records) == 1
    assert len(env.factory.calls) == 1
    assert env.mod.exposed_state() == before
    assert not env.state_path.exists()
    # 自动周期检查仍受 blocked_end_id 保护，避免同一批次无限重试；手动 /mood eval（force=True）忽略放弃水位。
    assert env.mod._runtime.submit_evaluation(force=False) == "no_new"
    assert "已提交" in env.mod._command("eval")


def test_command_overnight_is_pure_rules_and_preserves_deep_residue(wired_mod, monkeypatch, caplog):
    env = wired_mod
    assert "已设定" in env.mod._command("set 10 10 对方明确提出暂停聊天")
    assert env.mod._command("overnight") == "已执行一次隔夜沉淀"
    deep = env.mod.exposed_state()
    assert deep["mood"] == "闷" and deep["clinginess"] == "收着"
    assert deep["reason"] == REASON
    assert env.factory.calls == [] and env.queue.jobs == []

    def no_model(*args, **kwargs):
        raise AssertionError("overnight must not invoke a model")
    monkeypatch.setattr(env.mod.evaluator, "evaluate", no_model)
    caplog.clear()
    mild = env.mod._command("set 平 贴近 对方认真回应了刚才的话题")
    assert mild.startswith("已设定")
    before = env.mod.exposed_state()
    assert before["clinginess"] == "贴近"
    assert env.mod._command("overnight") == "已执行一次隔夜沉淀"
    after = env.mod.exposed_state()
    assert after["mood"] == "平" and after["clinginess"] == "常态"
    assert after["reason"] == "" and after["cursor"] == before["cursor"]
    assert not env.state_path.read_text(encoding="utf-8").count("_wal")
    assert env.factory.calls == [] and caplog.records == []


def test_woke_up_event_is_isolated_and_model_free(wired_mod):
    env = wired_mod
    env.mod._command("set 10 10 对方明确提出暂停聊天")
    env.mod.on_event("on_woke_up", {})
    settled = env.mod.exposed_state()
    assert settled["mood"] == "闷" and settled["clinginess"] == "收着"
    assert settled["reason"] and settled["cursor"] == 0
    env.mod.on_event("unrelated", {})
    assert env.mod.exposed_state() == settled
    assert env.factory.calls == [] and env.queue.jobs == []


OUTCOME_REASON = "上一条主动消息发出后长时间未收到新用户回复"
ENGAGED_REASON = "用户明确回应了上一条主动消息"


def _outcome(outcome, **extra):
    payload = {"outcome": outcome, "at": NOW, "sent_at": NOW - 3600, "reason": OUTCOME_REASON}
    payload.update(extra)
    return payload


def test_proactive_outcome_pure_function_is_bounded_and_rejects_bad_input(params):
    state = _state(20, 30)
    down = apply_proactive_outcome(state, params, direction=-1, reason=REASON, now=NOW)
    up = apply_proactive_outcome(state, params, direction=1, reason=REASON, now=NOW)
    assert down.clinginess == 30 - params.positive_step
    assert up.clinginess == 30 + params.positive_step
    assert (down.valence, down.cursor, down.last_eval_at, down.reason) == (20, 7, NOW, REASON)
    for bad in ({"direction": 0}, {"direction": True}, {"reason": ""}, {"reason": "   "},
                {"reason": "x" * 61}, {"reason": "第一行\n第二行"}, {"now": float("nan")}):
        with pytest.raises(ValueError):
            apply_proactive_outcome(state, params, **{"direction": -1, "reason": REASON, "now": NOW, **bad})
    assert state == _state(20, 30)


def test_unanswered_outcome_pulls_clinginess_back_and_persists_real_reason(wired_mod):
    env = wired_mod
    before = env.mod._runtime.state
    env.mod.on_event("on_proactive_outcome", _outcome("unanswered"))
    after = env.mod._runtime.state
    assert after is not before and after.clinginess < before.clinginess
    assert after.reason == OUTCOME_REASON
    assert (after.valence, after.cursor, after.last_eval_at) == (before.valence, before.cursor,
                                                                 before.last_eval_at)
    saved = json.loads(env.state_path.read_text(encoding="utf-8"))
    assert saved["clinginess"] == after.clinginess and saved["reason"] == OUTCOME_REASON
    assert env.factory.calls == [] and env.queue.jobs == []


def test_engaged_outcome_nudges_clinginess_up(wired_mod):
    env = wired_mod
    before = env.mod._runtime.state.clinginess
    env.mod.on_event("on_proactive_outcome", _outcome("engaged", reason=ENGAGED_REASON))
    after = env.mod._runtime.state
    assert after.clinginess > before and after.reason == ENGAGED_REASON
    assert json.loads(env.state_path.read_text(encoding="utf-8"))["clinginess"] == after.clinginess


@pytest.mark.parametrize("payload", [
    None, "unanswered", [], {}, {"at": NOW}, {"outcome": "unanswered"},
    {"outcome": "unanswered", "at": "x"}, {"outcome": "unanswered", "at": float("nan")},
    {"outcome": "ignored", "at": NOW},
])
def test_invalid_proactive_outcome_payload_changes_nothing(wired_mod, payload):
    env = wired_mod
    before = env.mod._runtime.state
    env.mod.on_event("on_proactive_outcome", payload)
    assert env.mod._runtime.state is before
    assert not env.state_path.exists()
    assert env.factory.calls == [] and env.queue.jobs == []


def test_outcome_reason_is_truncated_or_replaced_by_objective_text(wired_mod):
    env = wired_mod
    env.mod.on_event("on_proactive_outcome", _outcome("unanswered", reason="长" * 80))
    assert env.mod._runtime.state.reason == "长" * 60
    env.mod.on_event("on_proactive_outcome", _outcome("engaged", reason="第一行\n第二行"))
    assert env.mod._runtime.state.reason == ENGAGED_REASON
    env.mod.on_event("on_proactive_outcome", _outcome("unanswered", reason="   "))
    assert env.mod._runtime.state.reason == OUTCOME_REASON


def test_exposed_state_is_deepcopyable_detached_and_machine_consumable(wired_mod):
    env = wired_mod
    assert isinstance(env.mod.exposed_state(), dict)
    env.mod._command("set 闷 收着 对方明确提出暂停聊天")
    state = env.mod.exposed_state()
    assert (state["mood"], state["clinginess"]) == ("闷", "收着")
    assert state["reason"] == REASON and state["cursor"] == 0
    assert isinstance(state["updated_at"], (int, float))
    json.dumps(state, ensure_ascii=False, allow_nan=False)
    detached = copy.deepcopy(state)
    detached["mood"] = "暖"
    detached["reason"] = "伪造原因"
    detached["cursor"] = 999
    assert env.mod.exposed_state() == state


def test_dynamic_blocks_only_expose_real_reason_and_no_numbers(wired_mod):
    env = wired_mod
    assert env.mod.dynamic_blocks(object()) == ()
    assert "已设定" in env.mod._command("set 闷 收着 对方明确提出暂停聊天")
    blocks = env.mod.dynamic_blocks(object())
    assert isinstance(blocks, tuple) and len(blocks) == 1
    assert REASON in blocks[0] and not any(char.isdigit() for char in blocks[0])
    assert "不揣测心理" in blocks[0]

    task = env.mod.evaluator.build_task_card()
    system_instruction, _ = env.mod.evaluator.build_prompt(
        context=(), new=_turn(1, 2, NOW), state_view=env.mod.exposed_state(),
    )
    assert blocks[0] not in system_instruction
    assert "valence_value" not in system_instruction
    assert task["type"] == "object" and task["additionalProperties"] is False


def test_dynamic_block_failure_is_contained_with_one_log(wired_mod, monkeypatch, caplog):
    env = wired_mod
    monkeypatch.setattr(env.mod, "_climate_blocks", lambda *args: (_ for _ in ()).throw(RuntimeError()))
    with caplog.at_level(logging.WARNING, logger=env.mod.__name__):
        assert env.mod.dynamic_blocks(object()) == ()
    assert len(caplog.records) == 1
    assert env.mod.exposed_state()["mood"] == "平"


def test_command_registration_and_all_admin_actions_return_strings(wired_mod):
    env = wired_mod
    registrations = []

    def register(name, handler, *, usage):
        registrations.append((name, handler, usage))
    env.mod.bind_commands(register)
    assert len(registrations) == 1
    name, handler, usage = registrations[0]
    assert name == "/mood" and re.fullmatch(r"/[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", name)
    assert usage == env.mod.USAGE and callable(handler)
    env.view.messages = _turn(1, 2, NOW - 1000)
    for argument in ("status", "eval", "set 闷 收着 对方明确提出暂停聊天", "overnight"):
        result = handler(argument)
        assert isinstance(result, str) and result
    env.queue.run_next()
    assert len(env.factory.calls) == 1
    source = inspect.getsource(env.mod.bind_commands) + inspect.getsource(env.mod._command)
    assert "is_admin" not in source and "admin_id" not in source


def test_background_client_exception_is_contained_and_cursor_stays(wired_mod, caplog):
    env = wired_mod
    env.view.messages = _turn(1, 2, NOW - 1000)
    env.factory.payload = RuntimeError("offline fake failure")
    before = env.mod.exposed_state()
    env.mod._command("eval")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=env.mod.evaluator.__name__):
        env.queue.run_next()
    assert len(caplog.records) == 1
    assert env.mod.exposed_state() == before
    assert env.mod.scheduled_jobs() and env.mod._command("status")


def test_store_failure_preserves_state_cursor_and_allows_following_hooks(wired_mod, monkeypatch, caplog):
    env = wired_mod
    env.view.messages = _turn(1, 2, NOW - 1000)
    monkeypatch.setattr(env.mod, "save_state", lambda path, state: False)
    before = env.mod.exposed_state()
    env.mod._command("eval")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=env.mod.__name__):
        env.queue.run_next()
    assert len(caplog.records) == 1
    assert env.mod.exposed_state() == before
    assert env.mod.exposed_state()["cursor"] == 0
    assert env.mod.dynamic_blocks(object()) == ()
    assert "写入失败" in env.mod._command("set 闷 收着 对方明确提出暂停聊天")


def test_corrupt_params_fall_back_without_overwriting_or_raising(tmp_path, monkeypatch, caplog):
    module = importlib.import_module("mods.mood_climate")
    module.on_process_stop()
    data_dir = tmp_path / "modsdata" / "mood_climate"
    data_dir.mkdir(parents=True)
    params_path = data_dir / "params.yaml"
    params_path.write_text("cooldown_seconds: [损坏", encoding="utf-8")
    params_bytes = params_path.read_bytes()
    monkeypatch.setattr(module, "find_repo_root", lambda source: tmp_path)
    monkeypatch.setattr(module, "_now", lambda: NOW)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        module.on_process_start()
    try:
        assert len(caplog.records) == 1
        assert module.exposed_state()["mood"] == "平"
        assert module.dynamic_blocks(object()) == ()
        assert params_path.read_bytes() == params_bytes
        assert not (data_dir / "state.json").exists()
    finally:
        module.on_process_stop()


def test_corrupt_state_falls_back_once_without_overwriting(tmp_path, caplog):
    module = importlib.import_module("mods.mood_climate")
    path = tmp_path / "modsdata" / "mood_climate" / "state.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"cursor":', encoding="utf-8")
    original = path.read_bytes()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=module.__name__):
        state = module.load_state(path, ClimateParams(), NOW)
    assert state.cursor == 0 and state.valence == 50
    assert path.read_bytes() == original
    assert len(caplog.records) == 1


def test_mod_source_has_no_proactive_delivery_or_kernel_imports():
    package = Path(__file__).parents[1] / "mods" / "mood_climate"
    for source_path in package.glob("*.py"):
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(source_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(not alias.name.split(".")[0] == "app" for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.level or (node.module or "").split(".")[0] != "app"
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.name not in {"poll_outbound", "gate_signal", "collect_outbound"}
            elif isinstance(node, ast.Attribute):
                assert node.attr not in {"poll_outbound", "collect_outbound", "gate_signal"}


def test_atomic_params_template_and_state_round_trip(wired_mod):
    env = wired_mod
    assert env.params_path.is_file()
    text = env.params_path.read_text(encoding="utf-8")
    assert "# 心情基线" in text and "cooldown_seconds: 900" in text
    env.mod._command("set 闷 收着 对方明确提出暂停聊天")
    assert env.state_path.suffix == ".json"
    assert sorted(path.name for path in env.state_path.parent.iterdir()) == ["params.yaml", "state.json"]
    saved = json.loads(env.state_path.read_text(encoding="utf-8"))
    restored = env.mod.load_state(env.state_path, env.mod._runtime.climate, NOW)
    assert restored.cursor == saved["cursor"]
    assert restored.reason == REASON
    assert list(env.state_path.parent.glob("*.sqlite*")) == []


def test_store_rejects_forbidden_paths_and_non_json_suffix(tmp_path, caplog):
    module = importlib.import_module("mods.mood_climate")
    for path in (tmp_path / "memory" / "state.json", tmp_path / "data" / "state.json",
                 tmp_path / "modsdata" / "mood_climate" / "state.sqlite"):
        caplog.clear()
        assert module.save_state(path, ClimateState()) is False
        assert not path.exists() and len(caplog.records) == 1


def test_store_allows_workspace_under_data_or_memory_parent_dir(tmp_path, caplog):
    """P0-3：工作区部署在含 data/ 或 memory/ 的父目录下时，modsdata 正常读写且仍拦截越界。"""
    module = importlib.import_module("mods.mood_climate")
    ws = tmp_path / "data" / "ws"
    valid = ws / "modsdata" / "mood_climate" / "state.json"
    saved = ClimateState(valence=62, clinginess=58, reason="聊得很开心", cursor=5, updated_at=NOW, last_eval_at=NOW)
    caplog.clear()
    assert module.save_state(valid, saved) is True
    assert module.load_state(valid, ClimateParams(), NOW) == saved
    assert caplog.records == []
    # modsdata 内嵌套 memory/data 或 .. 越界仍被拦截。
    for bad in (ws / "modsdata" / "mood_climate" / "memory" / "state.json",
                ws / "modsdata" / ".." / "memory" / "state.json"):
        assert module.save_state(bad, saved) is False
