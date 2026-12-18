"""M5 离线接线验收：真实 ModHost、规则总线和上下文构建，手动推进队列与回执。"""

import json
import sys
from concurrent.futures import Future
from dataclasses import replace
from datetime import datetime, timedelta
from shutil import copyfile
from types import SimpleNamespace

import pytest
import yaml

from app import fast_worker_queue
from app.config import load_config
from app.context_builder import ContextBuilder
from app.host_turn import HostTurnOutcome, HostTurnRequest
from app.mod_host import ModHost, TurnInfo
from app.rawlog import RawMessage

NAME = "routine_keeper"
PACKAGE = f"mods.{NAME}"
BASE = datetime(2026, 3, 11, 9)  # 周三，本地时间


class FakeWorker:
    """保留 CC-06 卡片校验和 CC-07 提交句柄，只替换实际执行器和模型。"""

    def __init__(self):
        self.jobs = []
        self.prompts = []
        self.answer = None

    def submit(self, callback, *, priority, timeout):
        receipt = Future()
        self.jobs.append((priority, callback, receipt))
        return receipt

    def client(self, name, *, json_schema, result_key, tail, validated_schema):
        assert name == NAME and validated_schema["properties"][result_key]["type"] == "object"

        def chat(*, system_instruction, history, user_text):
            self.prompts.append((result_key, user_text))
            assert self.answer is not None, "同步钩子不得调用模型"
            return json.dumps(self.answer, ensure_ascii=False)

        return SimpleNamespace(chat=chat)

    def run(self, slot, answer):
        (priority, callback, receipt), = self.jobs
        self.jobs.clear()
        if slot == "parse":
            assert priority == "high"
        previous = len(self.prompts)
        self.answer = answer
        try:
            receipt.set_result(callback())
        finally:
            self.answer = None
        (key, prompt), = self.prompts[previous:]
        assert key == slot
        return prompt

    def create(self, subject, time_rule, recurrence="once", words=()):
        return self.run("parse", {
            "operation": "create", "target": "", "subject": subject,
            "time_rule": time_rule, "recurrence": recurrence,
            "associated_words": list(words), "clarification": "",
        })


class Sandbox:
    def __init__(self, root, config, declaration):
        self.root = root
        self.config = config
        self.declaration = declaration
        self.data = root / "modsdata" / NAME
        self.now = BASE
        self.worker = FakeWorker()
        self.rows = []
        self.requests = []
        self.host = None

    def timestamp(self):
        return int(self.now.timestamp())

    def request(self, kind, brief, *, scene):
        receipt = Future()
        self.requests.append((kind, brief, scene, receipt))
        return receipt

    def stop(self):
        if self.host is not None:
            self.host.call_hook("on_process_stop")
            self.host.close()
            self.host = None

    def mount(self, *, enabled=True, worker=True):
        self.stop()
        declaration = self.declaration.copy()
        if enabled:
            declaration["enabled"] = True
        path = self.root / "config/mods/routine_keeper.yaml"
        path.write_text(yaml.safe_dump(declaration), encoding="utf-8")
        cfg = replace(self.config,
                      mod_host=replace(self.config.mod_host, enabled=True, gate_enabled=True, inject_enabled=True),
                      async_worker=replace(self.config.async_worker, enabled=worker))
        view = SimpleNamespace(active_window=lambda: tuple(self.rows), last_recalled=lambda: (),
                               system_state=lambda key: None)
        self.host = ModHost(self.root, cfg, view=view, clock=self.timestamp)
        self.host.background_client = self.worker.client
        self.host.bind_host_turn_requester(self.request)
        if enabled:
            assert set(self.host.mods()) == {NAME}
            # 绑定已创建 Runtime；在启动构造 Intake 和 Engine 之前共用同一个时钟。
            sys.modules[PACKAGE]._runtime.clock = lambda: self.now
        self.host.call_hook("on_process_start")
        return self.host

    def begin(self, text, msg_id=1):
        turn = TurnInfo((msg_id,), text, self.timestamp())
        self.host.call_hook("on_turn_start", turn)  # 宿主先分发 on_rule_hits
        assert self.host.gate_decision(turn)
        return turn

    def finish(self, turn):
        blocks = self.host.collect_dynamic_blocks(turn)
        self.host.call_hook("on_turn_end", turn, "收到")
        return blocks

    def command(self, args):
        return self.host.dispatch_mod_command("/remind", args, is_admin=True)

    def match(self, text):
        return self.host.dispatch_mod_command("/match", f"test {text}", is_admin=True)

    def tick(self):
        (interval, callback), = self.host.scheduled_jobs()
        assert interval > 0
        callback()


@pytest.fixture
def box(tmp_path, repo_root, monkeypatch):
    # ModHost 校验整个导入链的来源；用沙箱内的真实源码，不能复用仓库模块单例。
    def module_names():
        return [n for n in sys.modules if n in ("mods", PACKAGE) or n.startswith(PACKAGE + ".")]

    for name in module_names():
        monkeypatch.delitem(sys.modules, name)
    package = tmp_path / "mods" / NAME
    package.mkdir(parents=True)
    for source in (repo_root / "mods" / NAME).glob("*.py"):
        copyfile(source, package / source.name)
    (tmp_path / "ARCHITECTURE.md").touch()
    (tmp_path / "config/mods").mkdir(parents=True)
    example = copyfile(repo_root / "config.example.yaml", tmp_path / "config.example.yaml")
    template = repo_root / "config/mods/routine_keeper.example.yaml"
    sandbox = Sandbox(tmp_path, load_config(example, repo_root=tmp_path),
                      yaml.safe_load(template.read_text(encoding="utf-8")))
    monkeypatch.setattr(fast_worker_queue, "get_fast_worker_queue", lambda: sandbox.worker)
    try:
        yield sandbox
    finally:
        sandbox.stop()
        for name in module_names():
            sys.modules.pop(name, None)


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
        memory_dir=profile, timezone_name="Asia/Shanghai", clock=box.timestamp,
    )


def test_default_declaration_is_inert(box, builder):
    assert box.declaration["enabled"] is False and box.declaration["network"] is False
    host = box.mount(enabled=False)
    turn = box.begin("明早六点半叫我起床")
    blocks = box.finish(turn)
    assert not host.mods() and PACKAGE not in sys.modules
    assert blocks == host.mod_command_names() == host.scheduled_jobs() == host.collect_outbound() == ()
    assert box.command("status") is None and host.peer_state(NAME) == {}
    assert not box.data.exists() and not box.worker.jobs and not box.requests
    assert builder.build(turn.text, injected_blocks=blocks) == builder.build(turn.text)


def test_independent_entrustment_to_confirmed_delivery(box, builder):
    host = box.mount()
    assert (box.data / "params.yaml").is_file()
    assert box.finish(box.begin("以后真得早起背单词了")) == ()
    assert not box.worker.jobs
    turn = box.begin("明早六点半叫我起床", 2)
    assert len(box.worker.jobs) == 1 and not box.worker.prompts
    prompt = box.worker.create("起床", "2026-03-12T06:30:00")
    assert "routine_keeper_create" in prompt and turn.text in prompt
    blocks = box.finish(turn)
    assert not box.worker.jobs  # 规则分发和 on_turn_start 不得重复入队
    assert host.peer_state(NAME)["next_once_at"] == "2026-03-12T06:30:00"
    plain = builder.build(turn.text)
    injected = builder.build(turn.text, injected_blocks=blocks)
    assert injected.system_instruction == plain.system_instruction
    assert "已记下提醒：起床" in injected.user_text and "06:30" in injected.user_text
    assert injected.user_text.endswith(turn.text)

    box.now = datetime(2026, 3, 12, 6, 29, 59)
    box.tick()
    assert not box.requests
    box.now += timedelta(seconds=1)
    box.tick()
    box.tick()
    (kind, brief, scene, receipt), = box.requests
    assert kind == "proactive" and scene == NAME and "起床" in brief
    proactive = builder.build_host_turn(HostTurnRequest(brief=brief, scene=scene))
    assert proactive.system_instruction == plain.system_instruction
    assert brief in proactive.user_text and not proactive.history
    assert host.collect_outbound() == () and "起床" in box.command("list")
    receipt.set_result(HostTurnOutcome("ok"))
    assert "已归档 1 条" in box.command("status")
    box.mount()
    box.tick()
    assert "起床" not in box.command("list") and len(box.requests) == 1


def test_tomorrow_morning_creates_listed_once_reminder(box):
    host = box.mount()
    turn = box.begin("明天早上九点提醒我背单词")
    box.worker.create("背单词", "2026-03-12T09:00:00", recurrence="once")
    feedback, = box.finish(turn)
    assert "已记下提醒：背单词" in feedback
    assert host.peer_state(NAME)["next_once_at"] == "2026-03-12T09:00:00"
    assert "背单词" in box.command("list")


def test_repeated_entrustment_and_admin_add_share_original_card(box):
    box.mount()
    when = "2026-03-12T09:00:00"
    for msg_id in (1, 2):
        turn = box.begin("明天早上九点提醒我背单词", msg_id)
        box.worker.create("背单词", when)
        box.finish(turn)
        assert "未归档 1 条" in box.command("status")
        assert "#1 [启用] 单次 2026-03-12 09:00 背单词" in box.command("list")

    box.command(f"add 背单词 {when}")
    host = box.mount()
    assert host.peer_state(NAME)["active_once_count"] == 1
    assert "未归档 1 条（单次 1 / 周期 0）" in box.command("status")
    assert box.command("list").count("背单词") == 1
    saved = yaml.safe_load((box.data / "reminders.yaml").read_text(encoding="utf-8"))
    assert set(saved) == {"next_id", "reminders", "pending"}
    assert saved["next_id"] == 2 and saved["pending"] is None
    row, = saved["reminders"]
    assert (row["id"], row["text"], row["repeat"], row["date"], row["time"]) == (
        "1", "背单词", "once", "2026-03-12", "09:00")


def test_tomorrow_bare_hour_asks_despite_model_guess(box, caplog):
    host = box.mount()
    turn = box.begin("明天九点提醒我背单词")
    box.worker.create("背单词", "2026-03-12T09:00:00", recurrence="once")
    question, = box.finish(turn)
    assert "上午还是下午" in question and "已记下" not in question
    assert "routine_keeper: parse failed" not in caplog.text
    assert "待澄清托付：有" in box.command("status")
    assert host.peer_state(NAME)["active_once_count"] == 0
    assert "背单词" not in box.command("list")


def test_ambiguous_clock_does_not_accept_model_guess(box):
    host = box.mount()
    turn = box.begin("三点提醒我喝水")
    box.worker.create("喝水", "2026-03-11T15:00:00")
    question, = box.finish(turn)
    assert "上午还是下午" in question and "已记下" not in question
    assert host.peer_state(NAME)["active_once_count"] == 0
    assert "待澄清托付：有" in box.command("status")
    box.tick()
    assert not box.requests  # 当前轮已经展示过问题


def test_late_clarification_survives_restart_and_midnight_without_rule_hit(box):
    box.now = datetime(2026, 3, 11, 23, 58)
    box.mount()
    pending, = box.finish(box.begin("提醒我明天喝水"))
    assert "未确认生效" in pending and not box.worker.prompts
    box.worker.create("喝水", "2026-03-12T09:00:00")
    box.tick()
    (kind, question, scene, receipt), = box.requests
    assert kind == "proactive" and scene == "routine_keeper_feedback"
    assert "追问" in question and "已记下" not in question
    receipt.set_result(HostTurnOutcome("ok"))

    # 新宿主没有任何 CC-11 顺延窗口；追问仍须按昨日原始锚点解读“明天”。
    box.now += timedelta(minutes=4)
    host = box.mount()
    assert "待澄清托付：有" in box.command("status")
    assert box.match("早上六点半") == "无命中"
    answer = box.begin("早上六点半", 2)
    prompt = box.worker.create("喝水", "2026-03-12T06:30:00")
    assert "提醒我明天喝水" in prompt and answer.text in prompt
    assert "2026-03-11T23:58:00" in prompt
    confirmed, = box.finish(answer)
    assert "已记下提醒" in confirmed and "2026-03-12 06:30" in confirmed
    assert "待澄清托付：无" in box.command("status")
    assert host.peer_state(NAME)["active_once_count"] == 1
    assert not box.worker.jobs and len(box.requests) == 1


def test_sent_question_survives_conflicting_parse_until_real_answer(box):
    box.mount()
    first = "想让我哪天提醒？"
    other = "想让我几点提醒？"

    def ask(question):
        box.worker.run("parse", {
            "operation": "create", "target": "", "subject": "背单词",
            "time_rule": "", "recurrence": "none", "associated_words": [],
            "clarification": question,
        })

    box.finish(box.begin("早上九点提醒我背单词"))
    ask(first)
    box.tick()
    (_, brief, scene, receipt), = box.requests
    assert scene == "routine_keeper_feedback" and first in brief
    receipt.set_result(HostTurnOutcome("ok"))
    path = box.data / "reminders.yaml"
    original = yaml.safe_load(path.read_text(encoding="utf-8"))["pending"]
    assert original["question"] == first

    for msg_id, text in ((2, "我想想"), (3, "明天下午三点提醒我关火")):
        box.now += timedelta(minutes=1)
        turn = box.begin(text, msg_id)
        if msg_id == 2:
            ask(other)
        else:
            box.worker.create("关火", "2026-03-12T15:00:00")
        feedback = "".join(box.finish(turn))
        assert other not in feedback and "已记下" not in feedback
        box.tick()
        assert len(box.requests) == 1
        assert first in box.command("list")
        saved = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert saved["pending"] == original and saved["reminders"] == []

    host = box.mount()
    assert "待澄清托付：有" in box.command("status")
    assert first in box.command("list")
    answer = box.begin("明天", 4)
    box.worker.create("背单词", "2026-03-12T09:00:00")
    confirmed, = box.finish(answer)
    assert "已记下提醒：背单词" in confirmed and "2026-03-12 09:00" in confirmed
    assert "待澄清托付：无" in box.command("status")
    assert host.peer_state(NAME)["active_once_count"] == 1
    assert "关火" not in box.command("list")


def test_worker_disabled_never_promises_success(box):
    host = box.mount(worker=False)
    feedback, = box.finish(box.begin("明早六点半叫我起床"))
    assert "不可用" in feedback and "未生效" in feedback
    assert host.peer_state(NAME)["active_once_count"] == 0
    assert not box.worker.jobs and not box.worker.prompts and not box.requests
    assert "已记下提醒" in box.command("add 关火 2026-03-11T09:01:00")


def test_hook_failure_is_logged_and_next_turn_still_works(box, monkeypatch, caplog):
    box.mount()

    def fail(self, turn):
        raise RuntimeError("temporary failure")

    with monkeypatch.context() as patch:
        patch.setattr(sys.modules[PACKAGE].Runtime, "dynamic_blocks", fail)
        assert box.finish(box.begin("你好")) == ()
    assert any(NAME in record.name and "dynamic_blocks" in record.message for record in caplog.records)
    turn = box.begin("明早六点半叫我起床", 2)
    box.worker.create("起床", "2026-03-12T06:30:00")
    feedback, = box.finish(turn)
    assert "已记下提醒" in feedback


def test_manual_add_reloads_without_worker_jobs(box):
    box.mount()
    assert "已记下提醒" in box.command("add 背单词 2026-03-12T09:00:00")
    assert not box.worker.jobs and not box.worker.prompts
    host = box.mount()
    assert "背单词" in box.command("list")
    assert host.peer_state(NAME)["next_once_at"] == "2026-03-12T09:00:00"
    assert not box.worker.jobs and not box.worker.prompts


def test_modify_none_preserves_habit_repeat_across_reload(box):
    box.mount()
    assert "已记下周期习惯" in box.command("add 运动 19:30 daily")
    change = box.begin("修改习惯，把运动改成阅读")
    box.worker.run("parse", {
        "operation": "modify", "target": "运动", "subject": "阅读", "time_rule": "",
        "recurrence": "none", "associated_words": [], "clarification": "",
    })
    feedback, = box.finish(change)
    assert "已更新提醒：阅读" in feedback
    saved = (box.data / "reminders.yaml").read_text(encoding="utf-8")
    assert "none" not in saved
    row, = yaml.safe_load(saved)["reminders"]
    assert row["repeat"] == "daily"
    host = box.mount()
    habit, = host.peer_state(NAME)["habits"]
    assert (habit["text"], habit["time"], habit["repeat"]) == ("阅读", "19:30", "daily")


def test_admin_commands_and_receipts(box):
    host = box.mount()
    assert "/remind" in host.mod_command_names()
    assert host.dispatch_mod_command("/remind", "add 运动 19:30 daily", is_admin=False) is None
    assert "未归档 0 条" in box.command("status")
    assert "simulate" in box.command("help")
    assert "已记下周期习惯" in box.command("add 运动 19:30 daily")
    assert "跑步" in box.command("list")
    before = (box.data / "reminders.yaml").read_bytes()
    assert "not_yet" in box.command("simulate 1")
    assert (box.data / "reminders.yaml").read_bytes() == before and not box.requests
    assert "已暂停" in box.command("pause 运动")
    assert "已暂停" in box.command("fire 1") and not box.requests
    assert "已恢复" in box.command("resume 1")
    assert "未确认送达" in box.command("fire 1")
    assert "在途" in box.command("fire 1") and len(box.requests) == 1
    box.requests[0][-1].set_result(HostTurnOutcome("failed"))
    assert "未确认送达" in box.command("fire 1") and len(box.requests) == 2
    box.requests[1][-1].set_result(HostTurnOutcome("ok"))
    assert "已标记完成" in box.command("done 1")
    box.now = BASE.replace(hour=20)
    box.tick()
    assert "already_fired" in box.command("simulate 1") and len(box.requests) == 2
    assert "已删除" in box.command("del 运动")
    assert "运动" not in box.command("list") and not box.worker.jobs


def test_habit_vocabulary_registration_restore_and_removal(box):
    box.mount()
    assert box.match("爬楼训练") == "无命中"
    turn = box.begin("每天晚上八点提醒我运动")
    box.worker.create("运动", "20:00", "daily", ["爬楼训练"])
    feedback, = box.finish(turn)
    assert "已记下周期习惯" in feedback
    assert "routine_keeper_habit.1" in box.match("爬楼训练")
    assert "routine_keeper_habit.1" in box.match("撸铁")
    # 关联词命中和托付意图顺延都不构成新托付。
    assert box.finish(box.begin("今天去撸铁", 2)) == () and not box.worker.jobs
    host = box.mount()
    habit, = host.peer_state(NAME)["habits"]
    assert habit["text"] == "运动" and habit["time"] == "20:00"
    assert "routine_keeper_habit.1" in box.match("爬楼训练")
    assert "已暂停" in box.command("pause 1") and box.match("撸铁") == "无命中"
    assert "已恢复" in box.command("resume 1")
    assert "routine_keeper_habit.1" in box.match("爬楼训练")

    change = box.begin("修改习惯，把运动改成阅读", 3)
    prompt = box.worker.run("parse", {
        "operation": "modify", "target": "运动", "subject": "阅读", "time_rule": "",
        "recurrence": "", "associated_words": ["翻两页"], "clarification": "",
    })
    assert "routine_keeper_modify" in prompt
    updated, = box.finish(change)
    assert "已更新提醒：阅读" in updated
    assert box.match("撸铁") == "无命中" and box.match("爬楼训练") == "无命中"
    assert "routine_keeper_habit.1" in box.match("翻两页")
    assert "已删除" in box.command("del 1") and box.match("爬楼训练") == "无命中"
    assert box.match("翻两页") == "无命中"


@pytest.mark.parametrize(("answer", "status"), [
    ("已经做完啦", "completed"), ("今天不去了", "skipped"), ("打算等会儿去", "planned"),
])
def test_habit_only_assistant_matches_then_worker_reads_both_sides(box, answer, status):
    box.mount()
    assert "已记下周期习惯" in box.command("add 运动 09:01 daily")
    ts = box.timestamp()
    box.rows.extend([
        RawMessage(1, ts - 86400, "user", "昨天跑步了", ()),
        RawMessage(2, ts, "assistant", "今天去撸铁吗？", ()),
        RawMessage(3, ts, "user", answer, ()),
    ])
    box.now += timedelta(minutes=1)
    box.tick()
    box.tick()
    assert len(box.worker.jobs) == 1 and not box.worker.prompts and not box.requests
    prompt = box.worker.run("check", {"status": status, "reason": "用户明确回应", "evidence": answer})
    assert "助手：今天去撸铁吗？" in prompt and f"用户：{answer}" in prompt
    assert "昨天跑步了" not in prompt
    if status == "planned":
        (kind, brief, scene, receipt), = box.requests
        assert kind == "proactive" and scene == NAME and "运动" in brief
        receipt.set_result(HostTurnOutcome("ok"))
    box.tick()
    assert len(box.requests) == int(status == "planned") and not box.worker.jobs
    assert "already_fired" in box.command("simulate 1")


def test_sleep_allows_only_once_then_unrelated_window_needs_no_worker(box, monkeypatch):
    host = box.mount()
    states = {"sleep_rhythm": {"state": "SLEEPING"}}
    monkeypatch.setattr(host, "peer_state", lambda name: states.get(name, {}))
    assert "已记下提醒" in box.command("add 赶高铁 2026-03-11T09:01:00")
    assert "已记下周期习惯" in box.command("add 运动 09:01 workday")
    box.rows.extend([
        RawMessage(1, box.timestamp(), "user", "今天看书了", ()),
        RawMessage(2, box.timestamp(), "assistant", "看了哪本？", ()),
    ])
    box.now += timedelta(minutes=1)
    box.tick()
    (kind, brief, scene, receipt), = box.requests
    assert kind == "proactive" and scene == NAME
    assert "赶高铁" in brief and "不开启闲聊" in brief and "运动" not in brief
    receipt.set_result(HostTurnOutcome("ok"))
    box.tick()
    assert states["sleep_rhythm"]["state"] == "SLEEPING"
    assert "睡眠静音" in box.command("fire 2") and len(box.requests) == 1
    states["sleep_rhythm"]["state"] = "AWAKE"
    box.tick()
    assert len(box.requests) == 2 and "运动" in box.requests[1][1]
    box.requests[1][-1].set_result(HostTurnOutcome("ok"))
    box.tick()
    assert len(box.requests) == 2 and not box.worker.jobs and not box.worker.prompts


def test_workday_weekend_fallback_and_calendar_override(box, monkeypatch):
    host = box.mount()
    assert "已记下周期习惯" in box.command("add 写周报 09:01 workday")
    box.now = datetime(2026, 3, 14, 9, 1)  # 周六，无日历时休息
    box.tick()
    assert not box.requests and "not_today" in box.command("simulate 1")
    calendar = {"date": "2026-03-14", "is_rest_day": False}
    monkeypatch.setattr(host, "peer_state", lambda name: calendar if name == "life_calendar" else {})
    box.tick()
    assert len(box.requests) == 1 and "写周报" in box.requests[0][1]
    box.requests[0][-1].set_result(HostTurnOutcome("ok"))
    box.now += timedelta(days=2)  # 周一放假
    calendar.update(date="2026-03-16", is_rest_day=True)
    box.tick()
    assert len(box.requests) == 1 and "not_today" in box.command("simulate 1")
