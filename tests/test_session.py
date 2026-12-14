"""Offline acceptance tests for the turn coordinator."""

import json
import re
import threading
import time
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from app.cli_chat import PURIFY_INSTRUCTION
from app.config import load_config
from app.context_builder import ContextBuilder
from app.core import CompanionCore
from app.embedder import FakeEmbedder
from app.llm import FakeClient, LLMError
from app.memory_pager import MemoryPager
from app.mod_host import OutboundMessage, TurnInfo
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.session import TurnCoordinator, compute_window
from app.store import Store


class RecordingClient(FakeClient):
    def __init__(self, replies, **kwargs):
        super().__init__(replies, **kwargs)
        self.call_times = []

    def chat(self, **kwargs):
        self.call_times.append(time.monotonic())
        return super().chat(**kwargs)


class BlockingClient(RecordingClient):
    def __init__(self, replies, **kwargs):
        super().__init__(replies, **kwargs)
        self.started = threading.Event()
        self.release = threading.Event()

    def chat(self, **kwargs):
        first = self.calls == 0
        reply = super().chat(**kwargs)
        if first:
            self.started.set()
            if not self.release.wait(timeout=5):
                raise LLMError("timed out waiting to release the first chat")
        return reply


def _clock():
    return 1765121400


@contextmanager
def _build_core(tmp_path, replies, *, client_type=RecordingClient, **client_kwargs):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "SOUL.md").write_text("静态角色", encoding="utf-8")
    (profiles / "USER.md").write_text("静态档案", encoding="utf-8")
    template = Path(__file__).resolve().parents[1] / "config.example.yaml"
    cfg = load_config(template, repo_root=tmp_path)
    # B6 (方案 A): pin the legacy reply path; guarded mode is covered by test_reply_boundary.py.
    cfg = replace(cfg, models=replace(cfg.models, main_chat_thinking_effort="none"))
    raw_log = RawLog(profiles / "raw_logs.jsonl", clock=_clock)
    embedder = FakeEmbedder(8)
    client = client_type(replies, **client_kwargs)
    purify_client = FakeClient(["[]"])
    with Store(tmp_path / "episodic.db", categories=cfg.pager.categories, clock=_clock) as store:
        retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=_clock)
        context_builder = ContextBuilder(
            raw_log=raw_log, store=store, retriever=retriever, memory_dir=profiles,
            timezone_name=cfg.timezone, clock=_clock,
        )
        pager = MemoryPager(
            raw_log=raw_log, store=store, embedder=embedder, client=purify_client,
            config=cfg, clock=_clock, purify_instruction=PURIFY_INSTRUCTION,
        )
        yield CompanionCore(
            config=cfg, raw_log=raw_log, store=store, retriever=retriever,
            context_builder=context_builder, client=client, pager=pager, purify_client=purify_client,
            clock=_clock,
        )


def _background(action):
    result = Future()

    def run():
        try:
            action()
        except BaseException as exc:
            result.set_exception(exc)
        else:
            result.set_result(None)

    threading.Thread(target=run, daemon=True).start()
    return result


def _wait_for(action):
    # Production barrier/close wait indefinitely; bound the test driver's wait.
    _background(action).result(timeout=5)


@pytest.fixture
def session(tmp_path):
    with ExitStack() as stack:
        def build(replies=("ok",), *, client_type=RecordingClient, base_window=0.05, **callbacks):
            core = stack.enter_context(_build_core(tmp_path, replies, client_type=client_type))
            coordinator = TurnCoordinator(core, base_window=base_window, **callbacks)
            stack.callback(_wait_for, coordinator.close)
            if isinstance(core.client, BlockingClient):
                stack.callback(core.client.release.set)
            return core, coordinator

        yield build


def _transcript(core):
    return [(message.role, message.text) for message in core.raw_log.read_all()]


def test_compute_window_rules():
    base = 2.0
    cases = (
        (0.5, ("你好吗？", "在干嘛！", "今天天气真不错啊你说是不是呢对吧", "字" * 15)),
        (2.0, ("", "   ", "[图片]", "【图片】", "在吗", "对了", "我想", "我在想一件事，", "等一下…",
               "在吗？", "字" * 15 + "...", " [图片] 【语音】 ")),
        (1.0, ("你好", "吃过了", "我今天很", "今天天气真不错啊你说是不是", "字" * 14)),
    )
    for factor, texts in cases:
        for text in texts:
            assert compute_window(text, base) == factor * base, text
            assert compute_window(text, 0.0) == compute_window(text, -1.0) == 0.0


def test_batch_merges_messages_within_window(session):
    raw_reply = "  first|||second\n"
    core, coordinator = session((raw_reply,))
    texts = ["对了", "还有一件事", "明天聊"]
    for text in texts:
        coordinator.submit(text)
    _wait_for(coordinator.barrier)

    assert core.client.calls == 1
    assert _transcript(core) == [("user", text) for text in texts] + [("assistant", raw_reply)]
    assert [message.msg_id for message in core.raw_log.read_all()] == [1, 2, 3, 4]


def test_new_message_resets_debounce(session):
    replied = threading.Event()
    core, coordinator = session(base_window=0.15, on_reply=lambda _: replied.set())
    coordinator.submit("你好")
    time.sleep(0.02)
    second_at = time.monotonic()
    coordinator.submit("继续说")
    assert replied.wait(timeout=5)
    _wait_for(coordinator.barrier)

    assert core.client.calls == 1
    assert core.client.call_times[0] >= second_at + 0.15
    assert _transcript(core) == [("user", "你好"), ("user", "继续说"), ("assistant", "ok")]


def test_preemption_cancels_in_flight_and_merges(session):
    replies = []
    core, coordinator = session(("discard", "keep"), client_type=BlockingClient, on_reply=replies.append)
    coordinator.submit("m1")
    coordinator.flush()
    assert core.client.started.wait(timeout=5)
    coordinator.submit("m2")
    assert _transcript(core) == [("user", "m1"), ("user", "m2")]

    core.client.release.set()
    _wait_for(coordinator.barrier)
    assert _transcript(core) == [("user", "m1"), ("user", "m2"), ("assistant", "keep")]
    assert replies == ["keep"]
    assert core.client.calls == 2
    _, history, user_text = core.client.call_log[1]
    assert user_text.splitlines()[-1] == "m2"
    assert {"role": "user", "text": "m1"} in [_strip_history_item(item) for item in history]


def test_commit_point_is_not_cancelled(session):
    first_log = []

    def on_reply(reply):
        if reply == "first":
            first_log.extend(_transcript(core))
            coordinator.submit("m2")

    core, coordinator = session(("first", "second"), on_reply=on_reply)
    coordinator.submit("m1")
    _wait_for(coordinator.barrier)

    assert first_log == [("user", "m1"), ("assistant", "first")]
    assert _transcript(core) == first_log + [("user", "m2"), ("assistant", "second")]
    assert core.client.calls == 2
    assert [text.splitlines()[-1] for _, _, text in core.client.call_log] == ["m1", "m2"]


def test_single_in_flight_task(session):
    class ConcurrentClient(BlockingClient):
        def __init__(self, replies):
            super().__init__(replies)
            self.lock = threading.Lock()
            self.active = self.max_concurrent = 0
            self.overlap = threading.Event()

        def chat(self, **kwargs):
            with self.lock:
                self.active += 1
                self.max_concurrent = max(self.max_concurrent, self.active)
                if self.active > 1:
                    self.overlap.set()
            try:
                return super().chat(**kwargs)
            finally:
                with self.lock:
                    self.active -= 1

    core, coordinator = session(("discard", "keep"), client_type=ConcurrentClient)
    coordinator.submit("m0")
    coordinator.flush()
    assert core.client.started.wait(timeout=5)
    for i in range(1, 5):
        coordinator.submit(f"m{i}")
    coordinator.flush()
    assert not core.client.overlap.wait(timeout=0.1)
    core.client.release.set()
    _wait_for(coordinator.barrier)

    assert core.client.calls == 2
    assert core.client.max_concurrent == 1


def test_flush_skips_remaining_wait(session):
    replied = threading.Event()
    core, coordinator = session(base_window=5.0, on_reply=lambda _: replied.set())
    coordinator.submit("你好")
    coordinator.flush()
    assert replied.wait(timeout=1)
    assert core.client.calls == 1


def test_flush_is_noop_when_nothing_pending(session):
    callbacks = []
    core, coordinator = session(
        on_user_message=callbacks.append, on_reply=callbacks.append, on_error=callbacks.append,
    )
    coordinator.flush()
    _wait_for(coordinator.close)
    assert callbacks == []
    assert core.client.calls == 0
    assert _transcript(core) == []


def test_barrier_waits_for_pending_commit(session):
    replies = []
    core, coordinator = session(base_window=10.0, on_reply=replies.append)
    coordinator.submit("你好")
    _wait_for(coordinator.barrier)
    assert _transcript(core) == [("user", "你好"), ("assistant", "ok")]
    assert replies == ["ok"]
    assert not coordinator.is_busy()


def test_barrier_abort_cancels_and_clears_without_llm(session, monkeypatch):
    # In legacy mode the second submit queues work without cancelling on its own.
    core, coordinator = session(("discard", "unexpected"), client_type=BlockingClient, base_window=0.0)
    coordinator.submit("m1")
    coordinator.flush()
    assert core.client.started.wait(timeout=5)
    coordinator.submit("m2")
    waiting = threading.Event()
    idle_wait = coordinator._idle.wait

    def observe_idle_wait():
        waiting.set()
        assert idle_wait(timeout=5)

    monkeypatch.setattr(coordinator._idle, "wait", observe_idle_wait)
    aborting = _background(lambda: coordinator.barrier(abort=True))
    try:
        assert waiting.wait(timeout=5), "abort did not reach its idle wait"
        assert not aborting.done()
    finally:
        core.client.release.set()
    aborting.result(timeout=5)

    assert core.client.calls == 1
    assert not coordinator.is_busy()
    assert _transcript(core) == [("user", "m1"), ("user", "m2")]


def test_retrieval_query_is_joined_batch_text(session, monkeypatch):
    core, coordinator = session()
    queries = []

    def search(query, *, mark_accessed):
        queries.append((query, mark_accessed))
        return []

    monkeypatch.setattr(core.retriever, "search", search)
    texts = ["路线关键字", "还有一件事", "结束"]
    for text in texts:
        coordinator.submit(text)
    _wait_for(coordinator.barrier)

    assert queries == [("\n".join(texts), False)]
    assert core.client.call_log[0][2].endswith("\n结束")


def test_mark_accessed_deferred_to_commit(session):
    core, coordinator = session(client_type=BlockingClient)
    query = "offline query"
    memory_id = core.store.insert("fixture memory", FakeEmbedder(8).embed([query])[0])
    coordinator.submit(query)
    coordinator.flush()
    assert core.client.started.wait(timeout=5)
    assert core.store.get(memory_id).access_count == 0
    core.client.release.set()
    _wait_for(coordinator.barrier)
    assert core.store.get(memory_id).access_count == 1


def test_close_waits_for_in_flight_and_leaves_no_thread(session):
    core, coordinator = session(client_type=BlockingClient)
    coordinator.submit("m1")
    coordinator.flush()
    assert core.client.started.wait(timeout=5)
    closing = _background(coordinator.close)
    try:
        with pytest.raises(TimeoutError):
            closing.result(timeout=0.05)
    finally:
        core.client.release.set()
    closing.result(timeout=5)
    assert not coordinator._worker.is_alive()
    assert _transcript(core) == [("user", "m1"), ("assistant", "ok")]


def test_zero_window_mode_never_merges_or_preempts(session):
    core, coordinator = session(("a1", "a2"), client_type=BlockingClient, base_window=0.0)
    coordinator.submit("m1")
    assert core.client.started.wait(timeout=5)
    coordinator.submit("m2")
    core.client.release.set()
    _wait_for(coordinator.close)

    assert core.client.calls == 2
    assert _transcript(core) == [("user", "m1"), ("user", "m2"), ("assistant", "a1"), ("assistant", "a2")]
    assert [message.msg_id for message in core.raw_log.read_all()] == [1, 2, 3, 4]


def test_error_is_reported_and_batch_kept_in_log(session):
    class FailOnceClient(RecordingClient):
        def chat(self, **kwargs):
            reply = super().chat(**kwargs)
            if self.calls == 1:
                raise LLMError("first request failed")
            return reply

    errors = []
    core, coordinator = session(("discard", "ok"), client_type=FailOnceClient, on_error=errors.append)
    coordinator.submit("m1")
    _wait_for(coordinator.barrier)
    assert errors == ["first request failed"]
    assert _transcript(core) == [("user", "m1")]

    coordinator.submit("m2")
    _wait_for(coordinator.barrier)
    assert core.client.calls == 2
    assert errors == ["first request failed"]
    assert _transcript(core) == [("user", "m1"), ("user", "m2"), ("assistant", "ok")]


def test_msg_ids_stay_unique_under_concurrent_ingest_and_commit(session, monkeypatch):
    core, coordinator = session(("discard", "batch", "last"), client_type=BlockingClient)
    coordinator.submit("initial")
    coordinator.flush()
    assert core.client.started.wait(timeout=5)

    commit_scanned = threading.Event()
    finish_commit = threading.Event()
    scan_ids = core.raw_log.max_msg_id

    def pause_first_commit():
        max_id = scan_ids()
        if threading.current_thread() is coordinator._worker and not commit_scanned.is_set():
            commit_scanned.set()
            assert finish_commit.wait(timeout=5), "commit was not released"
        return max_id

    monkeypatch.setattr(core.raw_log, "max_msg_id", pause_first_commit)

    def submit_ten():
        for i in range(10):
            coordinator.submit(f"queued {i}")
            time.sleep(0.005)

    try:
        _wait_for(submit_ten)
        core.client.release.set()
        coordinator.flush()
        assert commit_scanned.wait(timeout=5), "commit did not scan the raw log"
        # Force an ingest attempt while commit is between reading and writing the ID.
        ingesting = threading.Event()

        def submit_last():
            ingesting.set()
            coordinator.submit("concurrent")

        pending = _background(submit_last)
        assert ingesting.wait(timeout=5)
        with pytest.raises(TimeoutError):
            pending.result(timeout=0.05)
    finally:
        finish_commit.set()
    pending.result(timeout=5)
    _wait_for(coordinator.close)

    log = core.raw_log.read_all()
    assert len(log) == 14  # 12 user messages and 2 replies; the preempted reply is dropped.
    assert [message.msg_id for message in log] == list(range(1, len(log) + 1))


def _call_history(call):
    return [(item["role"], item["text"]) for item in call[1]]


_HISTORY_STAMP_RE = re.compile(r"^\[\d{2}-\d{2} \d{2}:\d{2}(?: · 距上一条 [^\]]*)?\] ")


def _strip_history_stamp(text: str, role: str = "user") -> str:
    """Remove the B1.5 time anchor from a *user* history row only.

    Assistant rows are never stamped (spec red line), so they pass through byte-for-byte:
    stripping them too would mask a violation instead of catching it.
    """
    if role != "user":
        return text
    return _HISTORY_STAMP_RE.sub("", text, count=1)


def _strip_history_item(item: dict) -> dict:
    """``{"role","text"}`` history row with the user time anchor removed; assistant rows unchanged."""
    return {**item, "text": _strip_history_stamp(item["text"], item["role"])}


def _strip_history_pair(pair: tuple) -> tuple:
    """``(role, text)`` pair (as returned by ``_call_history``) with the user anchor removed."""
    role, text = pair
    return (role, _strip_history_stamp(text, role))


def test_zero_window_history_excludes_messages_ingested_after_batch(session):
    core, coordinator = session(("a1", "a2", "a3"), client_type=BlockingClient, base_window=0.0)
    coordinator.submit("m1")
    coordinator.flush()
    assert core.client.started.wait(timeout=5)
    coordinator.submit("m2")
    coordinator.submit("m3")
    core.client.release.set()
    _wait_for(coordinator.barrier)

    assert core.client.calls == 3
    calls = core.client.call_log
    log = core.raw_log.read_all()
    msg_ids = {(message.role, message.text): message.msg_id for message in log}

    # Invariant: no turn's history carries a row logged after that turn's own input, and
    # the turn's input is never simultaneously inside its history.
    for index, call in enumerate(calls, start=1):
        history = _call_history(call)
        own_text = f"m{index}"
        assert call[2].splitlines()[-1] == own_text
        assert ("user", own_text) not in history
        stripped_history = [_strip_history_pair(pair) for pair in history]
        assert all(text != own_text for role, text in stripped_history if role == "user")  # 剥前缀后也不得出现本轮输入
        later_texts = {f"m{j}" for j in range(index + 1, 4)}
        assert all(text not in later_texts for _, text in history)
        assert all(text not in later_texts for _, text in stripped_history)
        # user 行带时间锚点，按剥前缀后的文本查 msg_id 表；assistant 行无前缀，恒等。
        history_ids = [msg_ids[(role, text)] for role, text in stripped_history]
        assert all(msg_id < msg_ids[("user", own_text)] for msg_id in history_ids)
        assert [pair for pair in stripped_history if pair[0] == "assistant"] == [
            ("assistant", f"a{j}") for j in range(1, index) if msg_ids[("assistant", f"a{j}")] < msg_ids[("user", own_text)]
        ]

    # The regression this guards: turn 2 must not see m3, nor carry m2 in both places.
    assert _call_history(calls[0]) == []
    assert [_strip_history_pair(pair) for pair in _call_history(calls[1])] == [("user", "m1")]
    assert [_strip_history_pair(pair) for pair in _call_history(calls[2])] == [("user", "m1"), ("user", "m2")]
    assert _transcript(core) == [
        ("user", "m1"), ("user", "m2"), ("user", "m3"), ("assistant", "a1"), ("assistant", "a2"), ("assistant", "a3"),
    ]
    assert [message.msg_id for message in log] == [1, 2, 3, 4, 5, 6]


def test_non_zero_window_preemption_keeps_whole_batch_in_window(session, monkeypatch):
    core, coordinator = session(("discard", "keep"), client_type=BlockingClient)
    observed = []
    build = core.context_builder.build

    def spy(user_text, **kwargs):
        ctx = build(user_text, **kwargs)
        observed.append((tuple(m.msg_id for m in core.raw_log.read_all() if m.role == "user"), ctx.window_msg_ids))
        return ctx

    monkeypatch.setattr(core.context_builder, "build", spy)
    coordinator.submit("m1")
    coordinator.flush()
    assert core.client.started.wait(timeout=5)
    coordinator.submit("m2")
    coordinator.submit("m3")
    core.client.release.set()
    _wait_for(coordinator.barrier)

    assert core.client.calls == 2
    assert observed == [((1,), (1,)), ((1, 2, 3), (1, 2, 3))]
    merged_history, merged_text = _call_history(core.client.call_log[1]), core.client.call_log[1][2]
    # Merged-batch semantics are unchanged: the batch rows already sit in the log, so the
    # window ends on the last row of the batch (m3) and it becomes the turn input; the
    # rows before it (m1, m2) are history. The joined query only feeds retrieval.
    assert [_strip_history_pair(pair) for pair in merged_history] == [("user", "m1"), ("user", "m2")]
    assert merged_text.splitlines()[-1] == "m3"
    assert _call_history(core.client.call_log[0]) == []
    assert _transcript(core) == [("user", "m1"), ("user", "m2"), ("user", "m3"), ("assistant", "keep")]


@pytest.mark.parametrize(("strip_bubbles", "expected_clean"), [
    (True, "第一条|||第二条 |"),
    (False, None),
], ids=["cleanup-enabled", "b41-default-bytes"])
def test_s10_reply_callback_matches_commit_and_last_raw_log_line(session, monkeypatch, strip_bubbles, expected_clean):
    raw_reply = "  第一条 \r\n\r\n  第二条 |  "
    expected = (raw_reply if expected_clean is None else expected_clean).encode("utf-8")
    replies, commits = [], []
    core, coordinator = session((raw_reply,), base_window=0.0, on_reply=replies.append)
    if strip_bubbles:
        core.config = replace(core.config, output=replace(core.config.output, strip_bubbles=True))
    original_commit = core.commit

    def capture_commit(ctx, reply):
        assert reply == raw_reply
        committed = original_commit(ctx, reply)
        commits.append(committed)
        return committed

    monkeypatch.setattr(core, "commit", capture_commit)
    coordinator.submit("测试展示文本")
    _wait_for(coordinator.barrier)

    last_row = json.loads(core.raw_log.path.read_bytes().splitlines()[-1])
    assert last_row["role"] == "assistant"
    assert [text.encode("utf-8") for text in replies] == [expected]
    assert [text.encode("utf-8") for text in commits] == [expected]
    assert last_row["text"].encode("utf-8") == expected


def test_prompt_preview_after_turn_coordinator_commit(session):
    core, coordinator = session(("r1", "r2"), base_window=0.0)
    coordinator.submit("第一条")
    _wait_for(coordinator.barrier)
    coordinator.submit("第二条")
    _wait_for(coordinator.barrier)

    preview = core.prompt_preview()
    system_instruction, history, user_text = core.client.call_log[-1]
    assert preview == {
        "system_instruction": system_instruction,
        "history": list(history),
        "user_text": user_text,
        "tags": ["soul", "user_profile", "recalled_memories", "turn_context"],
    }
    assert preview["user_text"].splitlines()[-1] == "第二条"
    stripped_history = [_strip_history_item(item) for item in preview["history"]]
    assert stripped_history == [{"role": "user", "text": "第一条"}, {"role": "assistant", "text": "r1"}]
    assert core.client.calls == 2


def test_sleeping_gate_saves_only_user_row_and_leaves_paging_available(session, monkeypatch):
    replies, errors = [], []
    core, coordinator = session(gate=lambda _: False, host=object(), on_reply=replies.append, on_error=errors.append)
    with monkeypatch.context() as patch:
        for obj, method in ((core, "prepare"), (core.retriever, "search"), (core.pager, "evict")):
            patch.setattr(obj, method, lambda *a, **kw: pytest.fail("gated turn must stop before prepare and paging"))
        coordinator.submit("m1")
        _wait_for(coordinator.barrier)

    assert _transcript(core) == [("user", "m1")]
    assert core.client.calls == 0 and replies == errors == []
    assert core.store.get_state("pending_inbox") == "1"
    assert core.pager.evict(force=True).reason in {"ok", "no_boundary"}
    assert core.stats().keys() == {
        "window_tokens", "active_cursor_id", "memory_count", "memories_event", "memories_glossary", "fallback_active",
    }


@pytest.mark.parametrize("base_window", [10.0, 0.0], ids=["debounced", "legacy"])
def test_awake_gate_merges_pending_without_reappending_user_rows(session, monkeypatch, base_window):
    sleeping = [True]
    turns, prompts, queries = [], [], []

    def gate(turn):
        turns.append(turn)
        return not sleeping[0]

    def inject(turn):
        prompts.append(turn)
        return ("mod & <hint>",)

    def search(query, *, mark_accessed):
        queries.append(query)
        return []

    core, coordinator = session(base_window=base_window, gate=gate, inject=inject, host=object(), now=_clock)
    monkeypatch.setattr(core.retriever, "search", search)
    coordinator.submit("m1")
    _wait_for(coordinator.barrier)
    assert not prompts and not queries and core.client.calls == 0
    sleeping[0] = False
    coordinator.submit("m2")
    _wait_for(coordinator.barrier)

    assert turns == [TurnInfo((1,), "m1", _clock()), TurnInfo((2,), "m2", _clock())]
    assert prompts == [TurnInfo((1, 2), "m1\nm2", _clock())]
    assert queries == ["m1\nm2"]
    assert _transcript(core) == [("user", "m1"), ("user", "m2"), ("assistant", "ok")]
    assert core.client.calls == 1
    call, = core.client.call_log
    assert [_strip_history_pair(pair) for pair in _call_history(call)] == [("user", "m1")]
    assert call[2].endswith("<injected_blocks>\nmod &amp; &lt;hint&gt;\n</injected_blocks>\nm2")
    assert call[0] == core.context_builder.system_instruction
    assert core.store.get_state("pending_inbox") == "0"
    assert [message.msg_id for message in core.history()] == [1, 2, 3]


def test_awake_and_failed_gate_keep_baseline_bytes(tmp_path, caplog):
    def broken_gate(_turn):
        raise RuntimeError("test gate error")

    results = []
    for index, gate in enumerate((None, lambda _: True, broken_gate)):
        root = tmp_path / str(index)
        root.mkdir()
        with _build_core(root, ("  ok\n|||fine  ",)) as core:
            # Seed a history with both roles so that the comparison covers all prompt parts.
            core.raw_log.append("user", "previous <question>")
            core.raw_log.append("assistant", "previous answer")
            replies = []
            coordinator = TurnCoordinator(core, gate=gate, on_reply=replies.append)
            try:
                coordinator.submit("new & <question>")
                _wait_for(coordinator.barrier)
                results.append((core.raw_log.path.read_bytes(), core.client.call_log, replies, core.stats()))
            finally:
                _wait_for(coordinator.close)
    assert results[0] == results[1] == results[2]
    record, = [record for record in caplog.records if record.name == "app.session"]
    assert record.levelname == "ERROR" and record.exc_info
    assert record.getMessage() == "Turn gate failed; allowing turn"


def test_pending_watermark_keeps_first_id_across_batches_and_abort(session):
    awake = threading.Event()
    core, coordinator = session(gate=lambda _: awake.is_set(), host=object(), base_window=10.0)
    for index in range(1, 4):
        coordinator.submit(f"m{index}")
        coordinator.flush()
        _wait_for(coordinator.barrier)
        assert core.store.get_state("pending_inbox") == "1"
    assert _transcript(core) == [("user", f"m{index}") for index in range(1, 4)]
    assert [message.msg_id for message in core.history()] == [1, 2, 3]
    assert core.client.calls == 0 and not coordinator.is_busy()

    _wait_for(lambda: coordinator.barrier(abort=True))
    assert tuple(coordinator._pending) == (1, 2, 3)
    assert core.store.get_state("pending_inbox") == "1"
    awake.set()
    coordinator.submit("m4")
    _wait_for(coordinator.barrier)
    assert core.client.calls == 1
    # Four user rows + one reply, with no duplicate appends or ID gaps.
    assert _transcript(core) == [("user", f"m{index}") for index in range(1, 5)] + [("assistant", "ok")]
    assert [message.msg_id for message in core.history()] == [1, 2, 3, 4, 5]
    assert [_strip_history_pair(pair) for pair in _call_history(core.client.call_log[0])] == [
        ("user", "m1"), ("user", "m2"), ("user", "m3"),
    ]
    assert core.store.get_state("pending_inbox") == "0"


def test_pending_inbox_is_rebuilt_on_restart(session, monkeypatch):
    core, before = session(gate=lambda _: False, host=object())
    before.submit("m1", ["fixture.png"])
    before.submit("m2")
    _wait_for(before.barrier)
    _wait_for(before.close)
    assert core.store.get_state("pending_inbox") == "1"
    assert core.client.calls == 0

    queries = []
    monkeypatch.setattr(core.retriever, "search", lambda query, **_: queries.append(query) or [])
    after = TurnCoordinator(core, gate=lambda _: True, host=object())
    try:
        assert after._pending == {1: ("m1", ["fixture.png"]), 2: ("m2", [])}
        after.submit("m3")
        _wait_for(after.barrier)
        assert queries == ["m1\nm2\nm3"]
        assert core.client.calls == 1
        assert _transcript(core) == [("user", "m1"), ("user", "m2"), ("user", "m3"), ("assistant", "ok")]
        assert [message.msg_id for message in core.history()] == [1, 2, 3, 4]
        assert core.store.get_state("pending_inbox") == "0"
    finally:
        _wait_for(after.close)


def test_gate_without_host_persists_pending_inbox_across_restart(session, monkeypatch):
    core, before = session(gate=lambda _: False, host=None)
    before.submit("pending")
    _wait_for(before.barrier)
    assert core.store.get_state("pending_inbox") == "1"
    assert core.client.calls == 0
    _wait_for(before.close)

    queries = []
    monkeypatch.setattr(core.retriever, "search", lambda query, **_: queries.append(query) or [])
    after = TurnCoordinator(core, gate=lambda _: True, host=None)
    try:
        after.submit("awake")
        _wait_for(after.barrier)
        assert queries == ["pending\nawake"]
        assert core.client.calls == 1
        assert _transcript(core) == [("user", "pending"), ("user", "awake"), ("assistant", "ok")]
        assert core.store.get_state("pending_inbox") == "0"
    finally:
        _wait_for(after.close)


def test_stale_pending_watermark_is_not_merged_if_log_ends_in_assistant(tmp_path, monkeypatch):
    with _build_core(tmp_path, ("ok",)) as core:
        core.raw_log.append("user", "m1")
        core.raw_log.append("assistant", "already answered")
        core.store.set_state("pending_inbox", "1")
        queries = []
        monkeypatch.setattr(core.retriever, "search", lambda query, **_: queries.append(query) or [])
        coordinator = TurnCoordinator(core, gate=lambda _: True, host=object())
        try:
            assert coordinator._pending == {}
            coordinator.submit("m3")
            _wait_for(coordinator.barrier)
            assert queries == ["m3"]  # m1 is ordinary history, not pending retrieval input.
            assert [_strip_history_pair(pair) for pair in _call_history(core.client.call_log[0])] == [
                ("user", "m1"), ("assistant", "already answered"),
            ]
            assert core.client.call_log[0][2].endswith("\nm3")
        finally:
            _wait_for(coordinator.close)


def test_bad_pending_watermark_warns_and_does_not_prevent_replies(tmp_path, caplog):
    with _build_core(tmp_path, ("ok",)) as core:
        core.store.set_state("pending_inbox", "not an integer")
        coordinator = TurnCoordinator(core, gate=lambda _: True, host=object())
        try:
            assert coordinator._pending == {}
            coordinator.submit("hello")
            _wait_for(coordinator.barrier)
        finally:
            _wait_for(coordinator.close)
        assert _transcript(core) == [("user", "hello"), ("assistant", "ok")]
    record, = [record for record in caplog.records if record.name == "app.session"]
    assert record.levelname == "WARNING" and record.getMessage() == "pending inbox watermark not restored"


def test_outbound_text_is_submitted_on_worker_before_taking_batch(session, monkeypatch):
    polls, users, replies, turns, synchronous_calls = [], [], [], [], []

    class Host:
        def collect_outbound(self):
            polls.append(threading.current_thread())
            return (OutboundMessage("hello"),) if len(polls) == 1 else ()

    def unexpected(*args):
        synchronous_calls.append(args)
        pytest.fail("Outbound messages must not bypass the coordinator")

    core, coordinator = session(
        host=Host(), base_window=10.0, on_user_message=users.append, on_reply=replies.append,
        gate=lambda turn: turns.append(turn) or True, now=_clock,
    )
    monkeypatch.setattr(core, "handle_turn", unexpected)
    coordinator.submit("trigger")
    _wait_for(coordinator.barrier)
    assert polls == [coordinator._worker] and synchronous_calls == []
    assert turns == [TurnInfo((1, 2), "trigger\nhello", _clock())]
    assert users == ["trigger", "hello"] and replies == ["ok"]
    assert _transcript(core) == [("user", "trigger"), ("user", "hello"), ("assistant", "ok")]
    assert core.client.calls == 1 and core.client.call_log[0][2].endswith("\nhello")


@pytest.mark.parametrize(("outbound", "error", "level", "notice"), [
    ((OutboundMessage("unexpected", media=("fixture.png",)),), None, "WARNING", "Outbound message rejected"),
    ((), RuntimeError("test poll error"), "ERROR", "Outbound poll failed"),
])
def test_bad_outbound_does_not_affect_current_or_next_turn(session, caplog, outbound, error, level, notice):
    polls = []

    class Host:
        def collect_outbound(self):
            polls.append(None)
            if len(polls) == 1:
                if error is not None:
                    raise error
                return outbound
            return ()

    core, coordinator = session(("a1", "a2"), host=Host())
    for text in ("m1", "m2"):
        coordinator.submit(text)
        _wait_for(coordinator.barrier)
    assert len(polls) == core.client.calls == 2
    assert _transcript(core) == [("user", "m1"), ("assistant", "a1"), ("user", "m2"), ("assistant", "a2")]
    record, = [record for record in caplog.records if record.name == "app.session"]
    assert record.levelname == level and record.getMessage() == notice
    assert bool(record.exc_info) == (error is not None)


def test_abort_during_outbound_poll_does_not_create_a_turn(session):
    poll_started, release_poll = threading.Event(), threading.Event()
    replies = []

    class Host:
        def collect_outbound(self):
            poll_started.set()
            assert release_poll.wait(timeout=5), "outbound poll was not released"
            return (OutboundMessage("must not run after abort"),)

    core, coordinator = session(base_window=10.0, host=Host(), on_reply=replies.append)
    coordinator.submit("m1")
    coordinator.flush()
    try:
        assert poll_started.wait(timeout=5)
        assert coordinator.is_busy()
        aborted = _background(lambda: coordinator.barrier(abort=True))
        assert coordinator._cancel.wait(timeout=5)
        assert not aborted.done()
    finally:
        release_poll.set()
    aborted.result(timeout=5)
    assert not coordinator.is_busy()
    assert _transcript(core) == [("user", "m1")]
    assert core.client.calls == 0 and not replies


@pytest.mark.parametrize("outcome", ["committed", "blocked", "cancelled", "failed", "callback-raises"])
def test_turn_lifecycle_ends_only_after_commit(session, caplog, outcome):
    observed, replies, errors = [], [], []

    class FailingClient(RecordingClient):
        def chat(self, **kwargs):
            super().chat(**kwargs)
            raise LLMError("test generation error")

    def lifecycle(name, args):
        observed.append((name, args, _transcript(core)))
        if outcome == "callback-raises":
            raise RuntimeError("test lifecycle error")

    client_type = {"cancelled": BlockingClient, "failed": FailingClient}.get(outcome, RecordingClient)
    core, coordinator = session(
        lifecycle=lifecycle, now=_clock, client_type=client_type,
        gate=(lambda _: False) if outcome == "blocked" else None,
        on_reply=replies.append, on_error=errors.append,
    )
    coordinator.submit("m1")
    if outcome == "cancelled":
        coordinator.flush()
        assert core.client.started.wait(timeout=5)
        aborted = _background(lambda: coordinator.barrier(abort=True))
        try:
            assert coordinator._cancel.wait(timeout=5), "in-flight turn not cancelled"
        finally:
            core.client.release.set()
        aborted.result(timeout=5)
    _wait_for(coordinator.barrier)

    turn = TurnInfo((1,), "m1", _clock())
    assert observed[0] == ("on_turn_start", (turn,), [("user", "m1")])
    if outcome in {"committed", "callback-raises"}:
        assert observed[1:] == [("on_turn_end", (turn, "ok"), [("user", "m1"), ("assistant", "ok")])]
        assert replies == ["ok"] and not errors
    else:
        assert len(observed) == 1 and replies == []
        assert bool(errors) == (outcome == "failed")
    records = [record for record in caplog.records if record.name == "app.session"]
    assert [record.getMessage() for record in records] == (
        ["Turn coordinator lifecycle callback failed"] * 2 if outcome == "callback-raises" else []
    )
