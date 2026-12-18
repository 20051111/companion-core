"""M7 离线验收：真实 ModHost、规则与事件总线；手动执行队列并确认主动回合。"""

import json
import sys
from concurrent.futures import Future
from dataclasses import replace
from datetime import datetime
from shutil import copyfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from app import fast_worker_queue
from app.config import load_config
from app.context_builder import ContextBuilder
from app.host_turn import HostTurnOutcome, HostTurnRequest
from app.mod_host import ModHost, TurnInfo
from app.rawlog import RawMessage

NAME = "mind_spark"
PEERS = ("mood_climate", "sleep_rhythm", "weather_sense")
PLAN = "今天下午有个汇报好紧张"
PASS = {"authentic": True, "natural": True, "necessary": True}


class Sandbox:
    def __init__(self, root, repo):
        self.root = root
        self.repo = repo
        self.now = int(datetime(2026, 5, 12, 12).timestamp())
        self.rows = []
        self.jobs = []
        self.prompts = []
        self.requests = []
        self.host = None
        self.answer = None

    def clock(self):
        return self.now

    def submit(self, callback, *, priority, timeout):
        receipt = Future()
        self.jobs.append((callback, receipt))
        return receipt

    def client(self, name, *, json_schema, result_key, tail, validated_schema):
        assert name == NAME and result_key in validated_schema["properties"]

        def chat(*, system_instruction, history, user_text):
            self.prompts.append((result_key, user_text))
            assert self.answer is not None, "不得在同步钩子中调用模型"
            return json.dumps(self.answer, ensure_ascii=False)

        return SimpleNamespace(chat=chat)

    def run(self, slot="verdict", answer=PASS):
        (callback, receipt), = self.jobs
        self.jobs.clear()
        before = len(self.prompts)
        self.answer = answer
        try:
            receipt.set_result(callback())
        finally:
            self.answer = None
        (key, prompt), = self.prompts[before:]
        assert key == slot
        return prompt

    def request(self, kind, brief, *, scene):
        receipt = Future()
        self.requests.append((kind, brief, scene, receipt))
        return receipt

    def mount(self, *, enabled=True, linked=False):
        names = (NAME, *PEERS) if linked else (NAME,)
        for name in names:
            package = self.root / "mods" / name
            package.mkdir(parents=True)
            for source in (self.repo / "mods" / name).glob("*.py"):
                copyfile(source, package / source.name)
            template = self.repo / f"config/mods/{name}.example.yaml"
            declaration = yaml.safe_load(template.read_text(encoding="utf-8"))
            if name == NAME:
                assert declaration["enabled"] is False and declaration["network"] is False
            if enabled:
                declaration["enabled"] = True
            (self.root / f"config/mods/{name}.yaml").write_text(yaml.safe_dump(declaration), encoding="utf-8")

        cfg = load_config(self.root / "config.example.yaml", repo_root=self.root)
        cfg = replace(cfg, mod_host=replace(cfg.mod_host, enabled=True, gate_enabled=True, inject_enabled=True),
                      async_worker=replace(cfg.async_worker, enabled=True))
        view = SimpleNamespace(active_window=lambda: tuple(self.rows), last_recalled=lambda: (),
                               system_state=lambda key: None)
        host = self.host = ModHost(self.root, cfg, view=view, clock=self.clock)
        host.background_client = self.client
        host.bind_host_turn_requester(self.request)
        host.publish = Mock(wraps=host.publish)  # 旁听真实总线，不替代订阅方
        assert set(host.mods()) == (set(names) if enabled else set())
        if enabled:
            sys.modules["mods.mind_spark"]._runtime.clock = self.clock
        if linked:
            for name in PEERS:
                sys.modules[f"mods.{name}"]._now = self.clock
        host.call_hook("on_process_start")
        if linked:
            # 模拟预报的生成时间和运行层判断缓存新鲜度的时钟必须一致。
            weather = sys.modules["mods.weather_sense"]._runtime
            weather._clock = self.clock
            weather._opener = Mock(side_effect=AssertionError("unexpected weather request"))
        return host

    def command(self, args, name="/spark"):
        return self.host.dispatch_mod_command(name, args, is_admin=True)

    def turn(self, text, reply):
        mid = len(self.rows) + 1
        self.rows.append(RawMessage(mid, self.now, "user", text, ()))
        turn = TurnInfo((mid,), text, self.now)
        self.host.call_hook("on_turn_start", turn)
        assert self.host.gate_decision(turn)
        blocks = self.host.collect_dynamic_blocks(turn)
        self.rows.append(RawMessage(mid + 1, self.now, "assistant", reply, ()))
        self.host.call_hook("on_turn_end", turn, reply)
        return blocks

    def weather(self, kind):
        before = self.host.publish.call_count
        assert "引信：已投递" in self.command(f"sim {kind}", "/weather")
        signals = [call.args[2] for call in self.host.publish.call_args_list[before:]
                   if call.args[:2] == ("weather_sense", "spark_signal")]
        assert signals[0]["kind"] == kind and signals[0]["generated_at"] == self.now
        return signals[0]["fact"]


@pytest.fixture
def box(tmp_path, repo_root, monkeypatch):
    # 宿主校验模块来源；包括延迟导入的同包模块也不能复用仓库单例。
    def modules():
        packages = {f"mods.{name}" for name in (NAME, *PEERS)}
        return [key for key in sys.modules if key == "mods" or ".".join(key.split(".")[:2]) in packages]

    for key in modules():
        monkeypatch.delitem(sys.modules, key)
    (tmp_path / "ARCHITECTURE.md").touch()
    (tmp_path / "config/mods").mkdir(parents=True)
    copyfile(repo_root / "config.example.yaml", tmp_path / "config.example.yaml")
    sandbox = Sandbox(tmp_path, repo_root)
    monkeypatch.setattr(fast_worker_queue, "get_fast_worker_queue", lambda: sandbox)
    try:
        yield sandbox
    finally:
        if sandbox.host is not None:
            sandbox.host.call_hook("on_process_stop")
            sandbox.host.close()
        for key in modules():
            sys.modules.pop(key, None)


@pytest.fixture
def builder(box):
    profile = box.root / "profile"
    profile.mkdir()
    (profile / "SOUL.md").write_text("静态人设", encoding="utf-8")
    (profile / "USER.md").write_text("静态资料", encoding="utf-8")
    return ContextBuilder(
        raw_log=SimpleNamespace(active_window=lambda cursor: []),
        store=SimpleNamespace(get_active_cursor=lambda: 0),
        retriever=SimpleNamespace(search=lambda query, mark_accessed: []),
        memory_dir=profile, timezone_name="Asia/Shanghai", clock=box.clock,
    )


def test_default_off_keeps_context_and_host_inert(box, builder):
    host = box.mount(enabled=False)
    blocks = box.turn(PLAN, "慢慢说")
    assert blocks == host.scheduled_jobs() == host.mod_command_names() == host.collect_outbound() == ()
    assert box.command("status") is None and host.peer_state(NAME) == {}
    assert "mods.mind_spark" not in sys.modules and not (box.root / "modsdata" / NAME).exists()
    assert not box.jobs and not box.requests and not box.prompts
    assert builder.build(PLAN, injected_blocks=blocks) == builder.build(PLAN)


def test_standalone_echo_receipt_and_reply_context(box, builder):
    host = box.mount()
    assert (box.root / "modsdata/mind_spark/params.yaml").is_file()
    assert all(host.peer_state(name) == {} for name in PEERS)
    assert box.turn(PLAN, "慢慢说") == ()
    (interval, tick), = host.scheduled_jobs()
    assert interval > 0
    tick()
    assert not box.jobs and not box.prompts
    box.now += 12 * 60
    tick()
    assert not box.prompts and not box.requests
    prompt = box.run("loop", {"msg_id": 1, "evidence": PLAN, "topic": "汇报", "delay_minutes": 30})
    assert PLAN in prompt and "慢慢说" in prompt and PLAN in box.command("status")
    box.now += 18 * 60
    tick()
    assert PLAN in box.run()
    (kind, brief, scene, receipt), = box.requests
    assert kind == "proactive" and scene == "echo" and PLAN in brief
    plain = builder.build(PLAN)
    proactive = builder.build_host_turn(HostTurnRequest(brief=brief, scene=scene))
    assert proactive.system_instruction == plain.system_instruction
    assert brief in proactive.user_text and host.collect_outbound() == ()
    assert "未回复熔断：未生效" in box.command("status")
    receipt.set_result(HostTurnOutcome("ok"))
    status = box.command("status")
    assert "未回复熔断：生效中" in status and "短期挂念：无" in status
    assert "awaiting_reply" in box.command("trigger 普通")
    box.rows.append(RawMessage(3, box.now, "assistant", "汇报怎么样了？", ()))
    box.now += 60
    text = "谢谢你还记得，顺利结束了"
    blocks = box.turn(text, "真好")
    block, = blocks
    assert "上一条主动消息" in block
    injected = builder.build(text, injected_blocks=blocks)
    assert injected.system_instruction == builder.build(text).system_instruction
    assert block in injected.user_text and injected.user_text.endswith(text)
    assert host.peer_state(NAME)["last_replied"] and not host.peer_state(NAME)["awaiting_reply"]
    assert any(call.args[:2] == (NAME, "on_proactive_outcome") and call.args[2]["outcome"] == "engaged"
               for call in host.publish.call_args_list)
    assert box.turn("嗯", "好") == () and len(box.requests) == 1


def test_admin_controls_and_hook_isolation(box, monkeypatch, caplog):
    host = box.mount()
    assert "/spark" in host.mod_command_names()
    assert host.dispatch_mod_command("/spark", "trigger", is_admin=False) is None
    assert "reset_lock" in box.command("help")
    assert "同类冷却" in box.command("status")
    assert "无未回复熔断" in box.command("reset_lock")
    assert "no_recent_chat" in box.command("trigger 早安")
    assert "no_chat_today" in box.command("trigger 晚安")
    runtime = sys.modules["mods.mind_spark"]._runtime
    with monkeypatch.context() as patch:
        patch.setattr(runtime, "dynamic_blocks", Mock(side_effect=RuntimeError("temporary failure")))
        assert box.turn(PLAN, "慢慢说") == ()
    assert any(NAME in record.name and "dynamic_blocks" in record.message for record in caplog.records)
    assert "已入队" in box.command("extract") and not box.prompts
    assert PLAN in box.run("loop", {"msg_id": 1, "evidence": PLAN, "topic": "汇报", "delay_minutes": 30})
    assert PLAN in box.command("status") and not box.requests


def test_real_weather_signal_obeys_sleep_even_after_farewell(box):
    host = box.mount(linked=True)
    box.rows.extend([RawMessage(1, box.now - 1800, "user", "晚安", ()),
                     RawMessage(2, box.now - 1790, "assistant", "好梦，晚安", ())])
    assert "SLEEPING" in box.command("sleep", "/sleep")
    assert host.peer_state("sleep_rhythm")["state"] == "SLEEPING"
    box.weather("severe")
    assert "sleeping" in box.command("trigger 普通")
    assert not box.jobs and not box.prompts and not box.requests


def test_real_weather_signal_fuses_until_user_replies(box):
    host = box.mount(linked=True)
    assert host.peer_state("sleep_rhythm")["state"] == "AWAKE"
    mood = host.peer_state("mood_climate")
    box.rows.extend([RawMessage(1, box.now - 1800, "user", "看了本书", ()),
                     RawMessage(2, box.now - 1790, "assistant", "哪本呀", ())])
    fact = box.weather("severe")
    assert not box.prompts and not box.requests
    prompt = box.run()
    assert fact in prompt and f'{mood["mood"]}、{mood["clinginess"]}' in prompt
    (kind, brief, scene, receipt), = box.requests
    assert kind == "proactive" and scene == "signal" and fact in brief
    receipt.set_result(HostTurnOutcome("ok"))
    box.rows.append(RawMessage(3, box.now, "assistant", "今天有雷雨预警。", ()))
    # 越过主动间隔，再投另一类引信，排除同类冷却和对话冷却的干扰。
    box.now += 4 * 3600
    box.weather("cliff_drop")
    assert "awaiting_reply" in box.command("trigger")
    assert not box.jobs and len(box.requests) == 1
    box.turn("谢谢提醒", "好")
    assert not host.peer_state(NAME)["awaiting_reply"]
    assert any(call.args[:2] == (NAME, "on_proactive_outcome") and call.args[2]["outcome"] == "unanswered"
               for call in host.publish.call_args_list)
    box.now += 20 * 3600  # 前一条未消费的天气引信也已过期
    fresh = box.weather("cliff_rise")
    assert fresh in box.run()
    assert len(box.requests) == 2 and fresh in box.requests[-1][1]
    box.requests[-1][-1].set_result(HostTurnOutcome("ok"))
    assert "未回复熔断：生效中" in box.command("status")
