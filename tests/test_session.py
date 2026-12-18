"""Offline acceptance tests for the turn coordinator."""

import base64
import json
import re
import threading
import time
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from app.capabilities import MEDIA_IN_IMAGE, MEDIA_OUT_IMAGE
from app.cli_chat import PURIFY_INSTRUCTION
from app.config import MediaCfg, load_config
from app.context_builder import ContextBuilder
from app.core import CompanionCore
from app.embedder import FakeEmbedder
from app.llm import FakeClient, LLMError
from app.media import HISTORY_MEDIA_PLACEHOLDER, MediaLibrary
from app.media_service import MediaService
from app.memory_pager import MemoryPager
from app.mod_host import OutboundMessage, TurnInfo
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.session import TurnCoordinator, compute_window
from app.store import Store
from tests.test_media_library import _png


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
def _build_core(tmp_path, replies, *, client_type=RecordingClient, media_enabled=False,
                omit_media_config=False, **client_kwargs):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "SOUL.md").write_text("静态角色", encoding="utf-8")
    (profiles / "USER.md").write_text("静态档案", encoding="utf-8")
    template = Path(__file__).resolve().parents[1] / "config.example.yaml"
    if omit_media_config:
        raw = yaml.safe_load(template.read_text(encoding="utf-8"))
        del raw["media"]
        template = tmp_path / "legacy-config.yaml"
        template.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    cfg = load_config(template, repo_root=tmp_path)
    # B6 (方案 A): pin the legacy reply path; guarded mode is covered by test_reply_boundary.py.
    cfg = replace(cfg, models=replace(cfg.models, main_chat_thinking_effort="none"))
    if media_enabled:
        # C2a: the main client declares image input; the placeholder is bound to media.enabled.
        cfg = replace(cfg, media=MediaCfg(enabled=True))
        client_kwargs.setdefault("capabilities", {MEDIA_IN_IMAGE})
    raw_log = RawLog(profiles / "raw_logs.jsonl", clock=_clock)
    embedder = FakeEmbedder(8)
    client = client_type(replies, **client_kwargs)
    purify_client = FakeClient(["[]"])
    with Store(tmp_path / "episodic.db", categories=cfg.pager.categories, clock=_clock) as store:
        retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=_clock)
        context_builder = ContextBuilder(
            raw_log=raw_log, store=store, retriever=retriever, memory_dir=profiles,
            timezone_name=cfg.timezone, clock=_clock, media_placeholder=cfg.media.enabled,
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
        def build(replies=("ok",), *, client_type=RecordingClient, base_window=0.05, media=False, **callbacks):
            library = None
            if media:
                library = MediaLibrary(tmp_path / "profiles", clock=_clock)
                callbacks.setdefault("media_library", library)
            core = stack.enter_context(
                _build_core(tmp_path, replies, client_type=client_type, media_enabled=bool(media))
            )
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
        for obj, method in ((core, "prepare"), (core, "_prepare_turn"),
                            (core.retriever, "search"), (core.pager, "evict")):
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


def test_outbound_text_is_committed_and_dispatched_on_worker_before_taking_batch(session, monkeypatch):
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
    assert turns == [TurnInfo((1,), "trigger", _clock())]
    assert users == ["trigger"] and replies == ["hello", "ok"]
    assert _transcript(core) == [
        ("user", "trigger"), ("assistant", "hello"), ("assistant", "ok"),
    ]
    assert core.client.calls == 1
    assert core.client.call_log[0][2].endswith("\ntrigger")
    assert "\nhello" not in core.client.call_log[0][2]


@pytest.mark.parametrize(("outbound", "error", "level", "notice"), [
    # C4' contract change: an envelope carrying media is no longer rejected *because* it carries
    # media. What is still rejected is an envelope whose references are illegal or were never
    # validated by the host — here the coordinator runs with media disabled and no library, so
    # nothing can be verified and the whole message must be dropped, exactly as before.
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
    if error is not None:
        assert str(error) not in caplog.text and str(error) not in str(record.exc_info[1])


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
        cancel = coordinator._cancel
        assert cancel is not None
        assert not aborted.done()
    finally:
        release_poll.set()
    assert coordinator._idle.wait(timeout=5)
    assert cancel.is_set() and not coordinator.is_busy()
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


# ---------------------------------------------------------------- C2a: current-turn media direct read
#
# The library lives at ``tmp_path / "profiles"`` so that the gateway's canonical
# ``media/<date>/<digest>.<ext>`` refs resolve relative to the memory directory.


def _import_image(core, coordinator, data=None):
    library = coordinator._media_library
    record = library.import_bytes(_png() if data is None else data)
    return record


def _session_warnings(caplog):
    return [
        (record.levelname, record.getMessage()) for record in caplog.records
        if record.name == "app.session" and record.levelname == "WARNING"
    ]


def _forbidden(*args, **kwargs):
    pytest.fail("a media operation ran while media is disabled")


def test_current_turn_image_bytes_reach_chat_rich(session):
    core, coordinator = session(("ok", "ok2"), media=True)
    record = _import_image(core, coordinator)
    coordinator.submit("看图", [record.path])
    _wait_for(coordinator.barrier)

    assert core.client.calls == 1 and not core.client.call_log
    rich, = core.client.rich_calls
    system_instruction, history, media, user_text = rich
    assert media == ({"kind": "image", "data": _png(), "mime": "image/png"},)
    assert history == ()
    assert user_text.splitlines()[-1] == "看图"
    assert system_instruction == core.context_builder.system_instruction
    assert HISTORY_MEDIA_PLACEHOLDER not in user_text  # The live row keeps its own path.
    assert _transcript(core) == [("user", "看图"), ("assistant", "ok")]
    assert core.raw_log.read_all()[0].media_refs == (record.path,)
    # The request never leaks into the next turn.
    assert core._rich_request == ()
    coordinator.submit("下一句")
    _wait_for(coordinator.barrier)
    assert len(core.client.rich_calls) == 1 and core.client.calls == 2
    assert core.client.call_log[0][2].splitlines()[-1] == "下一句"
    assert _transcript(core)[-1] == ("assistant", "ok2")


def test_batch_media_keeps_input_order_and_multiple_images(session):
    core, coordinator = session(media=True, base_window=10.0)
    first = _import_image(core, coordinator, _png(3, 2))
    second = _import_image(core, coordinator, _png(4, 5))
    coordinator.submit("甲", [first.path])
    coordinator.submit("乙", [second.path, first.path])
    _wait_for(coordinator.barrier)

    rich, = core.client.rich_calls
    media = rich[2]
    assert [(item["kind"], item["mime"], item["data"]) for item in media] == [
        ("image", "image/png", _png(3, 2)), ("image", "image/png", _png(4, 5)), ("image", "image/png", _png(3, 2)),
    ]
    assert rich[3].splitlines()[-1] == "乙"
    assert [_strip_history_pair(pair) for pair in _call_history(rich)] == [("user", "甲")]
    # The earlier batch row carries media but is live input (turn_msg_ids), so no placeholder.
    assert all(HISTORY_MEDIA_PLACEHOLDER not in text for _, text in _call_history(rich))


def test_history_media_rows_render_placeholder_and_are_never_resent(session):
    core, coordinator = session(("ok", "ok2", "ok3"), media=True, base_window=0.0)
    record = _import_image(core, coordinator)
    coordinator.submit("第一张", [record.path])
    _wait_for(coordinator.barrier)
    assert len(core.client.rich_calls) == 1

    coordinator.submit("纯文字")
    _wait_for(coordinator.barrier)
    assert core.client.calls == 2 and len(core.client.rich_calls) == 1  # Plain text path.
    history = _call_history(core.client.call_log[0])
    assert len(history) == 2 and history[0][0] == "user" and history[1] == ("assistant", "ok")
    assert _strip_history_stamp(history[0][1]) == f"第一张 {HISTORY_MEDIA_PLACEHOLDER}"
    assert core.client.call_log[0][2].splitlines()[-1] == "纯文字"
    assert HISTORY_MEDIA_PLACEHOLDER not in core.client.call_log[0][2]

    # A later turn that itself carries an image still sees the earlier row as a placeholder only.
    coordinator.submit("第二张", [record.path])
    _wait_for(coordinator.barrier)
    rich = core.client.rich_calls[-1]
    assert [item["data"] for item in rich[2]] == [_png()]  # Exactly one image: the current one.
    assert [_strip_history_pair(pair) for pair in _call_history(rich)] == [
        ("user", f"第一张 {HISTORY_MEDIA_PLACEHOLDER}"), ("assistant", "ok"),
        ("user", "纯文字"), ("assistant", "ok2"),
    ]
    assert rich[3].splitlines()[-1] == "第二张"
    # raw_logs are append-only and keep their original refs.
    assert [m.media_refs for m in core.raw_log.read_all()] == [(record.path,), (), (), (), (record.path,), ()]


def test_pending_media_merged_later_is_placeholder_not_resent(session):
    awake = threading.Event()
    core, coordinator = session(
        ("ok", "ok2"), media=True, gate=lambda _: awake.is_set(), host=object(), base_window=10.0,
    )
    record = _import_image(core, coordinator)
    coordinator.submit("先看图", [record.path])
    coordinator.flush()
    _wait_for(coordinator.barrier)
    assert core.client.calls == 0
    assert core.store.get_state("pending_inbox") == "1"

    awake.set()
    coordinator.submit("醒了", [record.path])
    _wait_for(coordinator.barrier)
    rich, = core.client.rich_calls
    # Only the awake turn's own row is sent as bytes; the pending row is history with a placeholder.
    assert [item["data"] for item in rich[2]] == [_png()]
    assert [_strip_history_pair(pair) for pair in _call_history(rich)] == [
        ("user", f"先看图 {HISTORY_MEDIA_PLACEHOLDER}"),
    ]
    assert rich[3].splitlines()[-1] == "醒了"

    # A text-only awake turn after pending media must not go rich at all.
    awake.clear()
    coordinator.submit("再挂起", [record.path])
    coordinator.flush()
    _wait_for(coordinator.barrier)
    assert core.store.get_state("pending_inbox") == "4"
    assert [(m.msg_id, m.role, m.text) for m in core.raw_log.read_all()] == [
        (1, "user", "先看图"), (2, "user", "醒了"), (3, "assistant", "ok"), (4, "user", "再挂起"),
    ]
    assert core.client.calls == 1
    awake.set()
    coordinator.submit("又醒了")
    _wait_for(coordinator.barrier)
    assert core.client.calls == 2 and len(core.client.rich_calls) == 1
    text_call = core.client.call_log[-1]
    assert [_strip_history_pair(pair) for pair in _call_history(text_call)] == [
        ("user", f"先看图 {HISTORY_MEDIA_PLACEHOLDER}"), ("user", f"醒了 {HISTORY_MEDIA_PLACEHOLDER}"),
        ("assistant", "ok"), ("user", f"再挂起 {HISTORY_MEDIA_PLACEHOLDER}"),
    ]
    assert text_call[2].splitlines()[-1] == "又醒了"


def test_pending_media_only_text_turn_after_restart_uses_placeholder(session):
    core, before = session(media=True, gate=lambda _: False, host=object())
    record = _import_image(core, before)
    before.submit("挂起图", [record.path])
    _wait_for(before.barrier)
    _wait_for(before.close)
    assert core.store.get_state("pending_inbox") == "1" and core.client.calls == 0

    after = TurnCoordinator(core, gate=lambda _: True, host=object(), media_library=before._media_library)
    try:
        after.submit("恢复")
        _wait_for(after.barrier)
        assert core.client.calls == 1 and not core.client.rich_calls
        history = _call_history(core.client.call_log[0])
        assert [_strip_history_pair(pair) for pair in history] == [("user", f"挂起图 {HISTORY_MEDIA_PLACEHOLDER}")]
        assert core.client.call_log[0][2].splitlines()[-1] == "恢复"
    finally:
        _wait_for(after.close)


def test_rejected_media_falls_back_to_plain_text_with_safe_warning(session, caplog):
    core, coordinator = session(media=True)
    # A missing path in the library must be treated as a file rejection.
    coordinator.submit("看图", ["media/not-there.png"])
    _wait_for(coordinator.barrier)

    assert core.client.calls == 1 and not core.client.rich_calls
    assert core.client.call_log[0][2].splitlines()[-1] == "看图"
    assert _transcript(core) == [("user", "看图"), ("assistant", "ok")]
    warning, = _session_warnings(caplog)
    assert warning == ("WARNING", "Turn media stripped (1 rejected, 0 non-image; reasons: invalid_file)")
    assert core._rich_request == ()


def test_non_image_accepted_media_is_stripped_when_audio_is_not_declared(session, caplog, monkeypatch):
    import app.session as session_module
    from dataclasses import asdict
    from app.media import MediaAcceptance, MediaGateResult, MediaRecord

    core, coordinator = session(media=True)
    # C2a parity: while the audio modality is not declared, the coordinator still declares every
    # ref as an image candidate, so an audio record that some gate accepted anyway is stripped.
    core.config = replace(
        core.config, models=replace(core.config.models, main_chat_input=("image",)),
    )
    record = _import_image(core, coordinator)
    fields = {**asdict(record), "kind": "audio", "mime": "audio/wav", "duration_seconds": 1.0,
              "width": None, "height": None}
    audio = MediaRecord(**fields)
    monkeypatch.setattr(
        session_module, "gate_media",
        lambda *a, **kw: MediaGateResult((MediaAcceptance(0, audio), MediaAcceptance(1, record)), ()),
    )
    coordinator.submit("语音", [record.path])
    _wait_for(coordinator.barrier)
    rich, = core.client.rich_calls
    assert [item["data"] for item in rich[2]] == [_png()]
    warning, = _session_warnings(caplog)
    assert warning == ("WARNING", "Turn media stripped (0 rejected, 1 non-image; reasons: none)")


def test_mixed_batch_sends_good_images_and_strips_bad_ones(session, caplog):
    core, coordinator = session(media=True, base_window=10.0)
    good = _import_image(core, coordinator)
    coordinator.submit("好图", [good.path])
    coordinator.submit("坏图", ["media/2020-01-01/" + "0" * 64 + ".png"])
    _wait_for(coordinator.barrier)

    rich, = core.client.rich_calls
    assert [item["data"] for item in rich[2]] == [_png()]
    warning, = _session_warnings(caplog)
    assert warning == ("WARNING", "Turn media stripped (1 rejected, 0 non-image; reasons: invalid_file)")


@pytest.mark.parametrize("case", ["url-only", "all-invalid", "mixed", "pending"])
def test_submit_filters_private_refs_before_logging_queueing_and_gating(session, caplog, monkeypatch, case):
    import app.session as session_module

    awake = threading.Event()
    if case != "pending":
        awake.set()
    replies, errors = [], []
    core, coordinator = session(
        media=True, base_window=60.0, gate=lambda _: awake.is_set(),
        on_reply=replies.append, on_error=errors.append,
    )
    url = "https://example.invalid/a.png?rkey=SECRET-URL"
    unsafe = [
        url, "https://example.invalid/plain.png", "rkey=SECRET-KEY", "token=SECRET-TOKEN", "Bearer SECRET-AUTH",
        "base64,cHJpdmF0ZQ==", "data:image/png;base64,c2VjcmV0", "c2VjcmV0" * 16,
    ]
    if case == "url-only":
        unsafe = [url]
    safe, expected_gate = [], []
    if case == "mixed":
        first = _import_image(core, coordinator, _png(3, 2))
        second = _import_image(core, coordinator, _png(4, 5))
        safe = [f"profiles/{first.path}", second.path]
        # Legacy prefix normalization is for the gate only, never for raw_logs.
        expected_gate = [[first.path, second.path]]
    elif case == "pending":
        # Opaque Windows drive paths must survive filtering even on a non-Windows test host.
        safe = [r"C:\sandbox\profiles\media\2020-01-01\0123456789ab.png", "memory/media/old.png"]
    refs = [unsafe[0], *safe[:1], *unsafe[1:], *safe[1:]]
    gated = []
    gate_media = session_module.gate_media

    def observe_gate(candidates, **kwargs):
        gated.append([candidate.path for candidate in candidates])
        return gate_media(candidates, **kwargs)

    monkeypatch.setattr(session_module, "gate_media", observe_gate)
    caplog.set_level("DEBUG", logger="app")
    coordinator.submit("私密正文", refs)
    # submit is synchronous through the append; no later gate can undo a leaked log row.
    before = core.raw_log.path.read_bytes()
    assert json.loads(before)["media_refs"] == safe
    refs.append("rkey=SECRET-LATE")  # The queue must not retain the caller's mutable list.
    with coordinator._lock:
        (text, queued, msg_id), = coordinator._buffer
        assert (text, tuple(queued or ()), msg_id) == ("私密正文", tuple(safe), 1)
    _wait_for(coordinator.barrier)
    if case == "pending":
        assert coordinator._pending == {1: ("私密正文", safe)}
        assert not gated and not core.client.calls
        awake.set()
        coordinator.submit("继续")
        _wait_for(coordinator.barrier)
        assert not coordinator._pending

    assert gated == expected_gate
    assert replies == ["ok"] and not errors and core.client.calls == 1
    if case == "mixed":
        rich, = core.client.rich_calls
        assert [item["data"] for item in rich[2]] == [_png(3, 2), _png(4, 5)]
    else:
        assert not core.client.rich_calls
        call, = core.client.call_log
        assert call[2].splitlines()[-1] == ("继续" if case == "pending" else "私密正文")
    rows = core.raw_log.read_all()
    assert [row.media_refs for row in rows] == [tuple(safe)] + [()] * (2 if case == "pending" else 1)
    raw = core.raw_log.path.read_bytes()
    assert raw.startswith(before)
    warning, = [r for r in caplog.records if r.levelname == "WARNING"]
    assert warning.getMessage() == f"Unsafe user media references stripped ({len(unsafe)} item(s))"
    assert not warning.exc_info
    for forbidden in (*unsafe, "example.invalid", "SECRET-", "rkey=", "token=", "base64,", "cHJpdmF0ZQ", "c2VjcmV0"):
        assert forbidden.encode() not in raw
        assert forbidden not in caplog.text
    assert all(value not in caplog.text for value in ("私密正文", *safe))


def test_media_warning_never_leaks_path_url_or_credential(session, caplog, monkeypatch):
    caplog.set_level("WARNING", logger="app.media")
    caplog.set_level("WARNING", logger="app.session")
    core, coordinator = session(media=True)
    secret = "https://private.example/?rkey=SECRET-TOKEN"
    encoded = "data:image/png;base64,c2VjcmV0"
    refs = ["media/2020-01-01/local.png", "media/2020-01-01/" + "f" * 64 + ".png"]

    def unreadable(path, **kwargs):
        raise OSError(f"could not read {path}: {secret} {encoded}")

    monkeypatch.setattr(coordinator._media_library, "_load", unreadable)
    coordinator.submit("正文内容", refs)
    _wait_for(coordinator.barrier)
    assert core.client.calls == 1 and not core.client.rich_calls
    warning, = _session_warnings(caplog)
    assert "SECRET-TOKEN" not in warning[1] and "private.example" not in warning[1]
    assert warning[1] == "Turn media stripped (2 rejected, 0 non-image; reasons: invalid_file)"
    assert core.raw_log.read_all()[0].media_refs == tuple(refs)  # The gate never rewrites the log.
    raw = core.raw_log.path.read_bytes()
    for leaked in (secret, encoded, "rkey", "c2VjcmV0"):
        assert leaked.encode("utf-8") not in raw
        assert leaked not in caplog.text
    assert all(leaked not in caplog.text for leaked in ("正文内容", *refs))
    # The user's turn emits one aggregate warning, not that warning plus per-candidate warnings.
    media_warnings = [
        (r.levelname, r.getMessage()) for r in caplog.records
        if r.name in {"app.session", "app.media"} and r.levelname == "WARNING"
    ]
    assert media_warnings == [warning]


def test_media_failure_in_library_never_breaks_the_main_chain(session, monkeypatch, caplog):
    core, coordinator = session(("ok", "ok2"), media=True)
    record = _import_image(core, coordinator)

    def explode(*args, **kwargs):
        raise OSError("disk on fire")

    monkeypatch.setattr(MediaLibrary, "read_bytes", explode)
    coordinator.submit("看图", [record.path])
    _wait_for(coordinator.barrier)
    assert core.client.calls == 1 and not core.client.rich_calls
    assert _transcript(core) == [("user", "看图"), ("assistant", "ok")]
    warning, = _session_warnings(caplog)
    assert warning == ("WARNING", "Turn media stripped (0 rejected, 1 non-image; reasons: none)")

    # The gate is the only reader of the file layer now: a real read failure is a plain
    # rejection (no pre-lookup exists any more), the turn still answers as text.
    monkeypatch.setattr(MediaLibrary, "_load", explode)
    caplog.clear()
    coordinator.submit("再看", [record.path])
    _wait_for(coordinator.barrier)
    assert core.client.calls == 2 and not core.client.rich_calls
    assert _transcript(core)[-1] == ("assistant", "ok2")
    warning, = _session_warnings(caplog)
    assert warning[1] == "Turn media stripped (1 rejected, 0 non-image; reasons: invalid_file)"


def test_gate_media_failure_is_isolated_and_turn_still_answers(session, monkeypatch, caplog):
    import app.session as session_module

    core, coordinator = session(media=True)
    record = _import_image(core, coordinator)

    def explode(*args, **kwargs):
        raise RuntimeError("gate exploded")

    monkeypatch.setattr(session_module, "gate_media", explode)
    coordinator.submit("看图", [record.path])
    _wait_for(coordinator.barrier)
    assert core.client.calls == 1 and not core.client.rich_calls
    assert _transcript(core) == [("user", "看图"), ("assistant", "ok")]
    warning, = _session_warnings(caplog)
    assert warning[1] == "Turn media could not be prepared (1 item(s) stripped)"
    assert core._rich_request == ()


def test_rich_request_is_reset_after_failed_turn(session):
    errors = []

    class FailingRichClient(RecordingClient):
        def chat_rich(self, **kwargs):
            reply = super().chat_rich(**kwargs)
            if len(self.rich_calls) == 1:
                raise LLMError("rich failed")
            return reply

    core, coordinator = session(
        ("discard", "ok"), client_type=FailingRichClient, media=True, on_error=errors.append,
    )
    record = _import_image(core, coordinator)
    coordinator.submit("看图", [record.path])
    _wait_for(coordinator.barrier)
    assert errors == ["rich failed"] and core._rich_request == ()
    assert _transcript(core) == [("user", "看图")]

    coordinator.submit("再来", [record.path])
    _wait_for(coordinator.barrier)
    assert len(core.client.rich_calls) == 2 and core._rich_request == ()
    assert errors == ["rich failed"]
    assert _transcript(core) == [("user", "看图"), ("user", "再来"), ("assistant", "ok")]


def test_rich_request_is_reset_after_in_flight_cancellation(session):
    started, release = threading.Event(), threading.Event()
    replies, errors = [], []

    class BlockingRichClient(RecordingClient):
        def chat_rich(self, **kwargs):
            reply = super().chat_rich(**kwargs)
            started.set()
            if not release.wait(timeout=5):
                raise LLMError("test did not release rich request")
            return reply

    core, coordinator = session(
        ("discard", "ok"), client_type=BlockingRichClient, media=True, base_window=0.0,
        on_reply=replies.append, on_error=errors.append,
    )
    record = _import_image(core, coordinator)
    try:
        coordinator.submit("看图", [record.path])
        assert started.wait(timeout=5)
        assert core._rich_request == ({"kind": "image", "data": _png(), "mime": "image/png"},)
        cancel = coordinator._cancel
        assert cancel is not None
        aborted = _background(lambda: coordinator.barrier(abort=True))
        assert cancel.wait(timeout=5)
        assert not aborted.done()
    finally:
        release.set()
    aborted.result(timeout=5)
    assert core._rich_request == () and not coordinator.is_busy()
    assert replies == errors == []
    assert _transcript(core) == [("user", "看图")]

    coordinator.submit("只有文字")
    _wait_for(coordinator.barrier)
    assert len(core.client.rich_calls) == len(core.client.call_log) == 1
    assert core.client.call_log[0][2].splitlines()[-1] == "只有文字"
    assert core._rich_request == () and replies == ["ok"] and not errors
    assert _transcript(core) == [("user", "看图"), ("user", "只有文字"), ("assistant", "ok")]


def test_disabled_media_skips_every_library_call_and_keeps_baseline_bytes(tmp_path, monkeypatch, caplog):
    results = []
    for name, omit_media, inject_library in (
        ("explicit-with-library", False, True), ("omitted", True, True), ("explicit-no-library", False, False),
    ):
        root = tmp_path / name
        root.mkdir()
        with monkeypatch.context() as patch:
            for method in ("lookup_many", "read", "read_bytes", "_read", "_reference", "import_bytes", "import_file"):
                patch.setattr(MediaLibrary, method, _forbidden)
            patch.setattr("app.session.gate_media", _forbidden)
            patch.setattr("app.media._open_at", _forbidden)
            patch.setattr(CompanionCore, "main_input_capabilities", _forbidden)
            with _build_core(root, ("ok", "ok"), omit_media_config=omit_media) as core:
                library = MediaLibrary(root / "profiles", clock=_clock) if inject_library else None
                assert (core.config.media.enabled, library is not None) == (False, inject_library)
                coordinator = TurnCoordinator(core, media_library=library, base_window=0.0)
                try:
                    coordinator.submit("看图", ["fixture.png"])
                    _wait_for(coordinator.barrier)
                    assert core.client.calls == 1 and not core.client.rich_calls
                    assert core.client.call_log[0][2].splitlines()[-1] == "看图"
                    assert HISTORY_MEDIA_PLACEHOLDER not in core.client.call_log[0][2]
                    assert core._rich_request == ()
                    coordinator.submit("第二句")
                    _wait_for(coordinator.barrier)
                    assert core.client.calls == 2 and not core.client.rich_calls
                    assert [_strip_history_pair(pair) for pair in _call_history(core.client.call_log[1])] == [
                        ("user", "看图"), ("assistant", "ok"),
                    ]
                    results.append((core.raw_log.path.read_bytes(), core.client.call_log, core.stats()))
                finally:
                    _wait_for(coordinator.close)
        assert not (root / "profiles" / "media").exists()
        assert not _session_warnings(caplog)
    # Every disabled combination is byte-identical: no placeholder, no rich call, same transcript.
    assert results[0] == results[1] == results[2]
    assert _transcript(core) == [("user", "看图"), ("assistant", "ok"), ("user", "第二句"), ("assistant", "ok")]


def test_disabled_media_turn_is_byte_identical_to_pre_c2a_coordinator(tmp_path):
    """Compare the live coordinator against C0's serialized text-only prepare/generate/commit path."""
    results = []
    turns = (("new & <question>", ["profiles/media/2020-01-01/current.png"]), ("second", None))
    fake_replies = ("  ok\n|||fine  ", "  follow-up\r\n  ")
    static_head = "<soul>\n静态角色\n</soul>\n<user_profile>\n静态档案\n</user_profile>".encode("utf-8")
    for mode in ("pre-c2a", "explicitly-disabled", "omitted"):
        root = tmp_path / mode
        root.mkdir()
        with _build_core(root, fake_replies, omit_media_config=mode == "omitted") as core:
            assert not core.config.media.enabled
            core.raw_log.append("user", "previous <question>", ["memory/media/2020-01-01/old.png"])
            core.raw_log.append("assistant", "previous answer")
            replies = []
            if mode == "pre-c2a":
                # C0 forwarded only these args and discarded media after ingesting its path refs.
                for text, refs in turns:
                    row = core.ingest_user(text, refs)
                    cancel = threading.Event()
                    ctx = CompanionCore.prepare(core, text, mark_accessed=False, cancel=cancel, last_msg_id=row.msg_id)
                    assert ctx is not None
                    replies.append(core.commit(ctx, core.generate(ctx, cancel=cancel)))
                    core.pager.evict()
            else:
                library = MediaLibrary(root / "profiles", clock=_clock)
                coordinator = TurnCoordinator(core, base_window=0.0, media_library=library, on_reply=replies.append)
                try:
                    for text, refs in turns:
                        coordinator.submit(text, refs)
                        _wait_for(coordinator.barrier)
                finally:
                    _wait_for(coordinator.close)

            calls = core.client.call_log
            assert core.client.calls == len(calls) == 2 and not core.client.rich_calls
            assert _strip_history_pair(_call_history(calls[0])[0]) == ("user", "previous <question>")
            assert [head.encode("utf-8") for head, _, _ in calls] == [static_head, static_head]
            prompt_bytes = [(head.encode("utf-8"), json.dumps(history, ensure_ascii=False).encode("utf-8"),
                             user_text.encode("utf-8")) for head, history, user_text in calls]
            reply_bytes = [reply.encode("utf-8") for reply in replies]
            assert reply_bytes == [reply.encode("utf-8") for reply in fake_replies]
            results.append((core.raw_log.path.read_bytes(), prompt_bytes, reply_bytes, core.stats()))
    assert results[0] == results[1] == results[2]


def test_media_library_default_is_none_and_construction_does_no_io(session, monkeypatch):
    with monkeypatch.context() as patch:
        for name in ("lookup_many", "read", "read_bytes", "_read", "_reference"):
            patch.setattr(MediaLibrary, name, _forbidden)
        core, coordinator = session()
        assert coordinator._media_library is None
        coordinator.submit("纯文字", ["fixture.png"])
        _wait_for(coordinator.barrier)
        assert core.client.calls == 1 and not core.client.rich_calls


def test_enabled_media_without_any_library_keeps_serving_text(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("app.session.gate_media", _forbidden)
    monkeypatch.setattr("app.media._open_at", _forbidden)
    with _build_core(tmp_path, ("ok",), media_enabled=True) as core:
        coordinator = TurnCoordinator(core, base_window=0.0)
        try:
            assert core.config.media.enabled and core.media_library is None
            assert coordinator._media_library is None
            coordinator.submit("只有文字", ["media/2020-01-01/local.png"])
            _wait_for(coordinator.barrier)
        finally:
            _wait_for(coordinator.close)
        assert core.client.calls == 1 and not core.client.rich_calls
        assert core._rich_request == ()
        assert _transcript(core) == [("user", "只有文字"), ("assistant", "ok")]
    assert not _session_warnings(caplog)


@pytest.mark.parametrize("restart", [False, True], ids=["in-memory", "restored"])
def test_enabled_without_library_marks_history_and_pending_but_not_live_batch(tmp_path, monkeypatch, restart):
    # Build directly: the session fixture automatically supplies a library when media=True.
    forbidden = Mock(side_effect=AssertionError("no media IO or rich requests without a library"))
    for target in ("app.session.gate_media", "app.media._open_at", "app.media._read_file"):
        monkeypatch.setattr(target, forbidden)
    for method in ("lookup_many", "read", "read_bytes", "_read", "_load"):
        monkeypatch.setattr(MediaLibrary, method, forbidden)
    with _build_core(tmp_path, ("收到", "好"), media_enabled=True) as core:
        assert core.config.media.enabled and core.media_library is None
        monkeypatch.setattr(core.client, "chat_rich", forbidden)
        static_head = core.context_builder.system_instruction.encode("utf-8")
        awake = threading.Event()
        awake.set()
        coordinator = TurnCoordinator(core, base_window=60.0, gate=lambda _: awake.is_set())
        try:
            assert coordinator._media_library is None
            coordinator.submit("历史图", ["media/history.png"])
            _wait_for(coordinator.barrier)
            awake.clear()
            coordinator.submit("挂起图", ["media/pending.png"])
            _wait_for(coordinator.barrier)
            assert core.client.calls == 1 and core.store.get_state("pending_inbox") == "3"
            if restart:
                _wait_for(coordinator.close)
                coordinator = TurnCoordinator(core, base_window=60.0, gate=lambda _: awake.is_set())
                assert coordinator._media_library is None
            assert coordinator._pending == {3: ("挂起图", ["media/pending.png"])}
            awake.set()
            # The first live row also appears in history, but is not historical media.
            coordinator.submit("当轮甲", ["media/live-a.png"])
            coordinator.submit("当轮乙", ["media/live-b.png"])
            _wait_for(coordinator.barrier)
            assert not coordinator._pending and core.store.get_state("pending_inbox") == "0"
        finally:
            _wait_for(coordinator.close)

        forbidden.assert_not_called()
        assert core.client.calls == 2 and not core.client.rich_calls and core._rich_request == ()
        first, merged = core.client.call_log
        assert first[0].encode("utf-8") == merged[0].encode("utf-8") == static_head
        assert first[2].splitlines()[-1] == "历史图"
        assert [_strip_history_pair(pair) for pair in _call_history(merged)] == [
            ("user", f"历史图 {HISTORY_MEDIA_PLACEHOLDER}"), ("assistant", "收到"),
            ("user", f"挂起图 {HISTORY_MEDIA_PLACEHOLDER}"), ("user", "当轮甲"),
        ]
        assert merged[2].splitlines()[-1] == "当轮乙"
        assert HISTORY_MEDIA_PLACEHOLDER not in first[2] + merged[2]
        assert _transcript(core) == [
            ("user", "历史图"), ("assistant", "收到"), ("user", "挂起图"),
            ("user", "当轮甲"), ("user", "当轮乙"), ("assistant", "好"),
        ]


def test_prepare_receives_turn_msg_ids_of_the_batch_only(session, monkeypatch):
    seen = []
    prepare = CompanionCore._prepare_turn

    def spy(self, joined, **kwargs):
        seen.append(kwargs.get("turn_msg_ids"))
        return prepare(self, joined, **kwargs)

    monkeypatch.setattr(CompanionCore, "_prepare_turn", spy)
    core, coordinator = session(("ok", "ok2"), media=True)
    record = _import_image(core, coordinator)
    coordinator.submit("甲", [record.path])
    _wait_for(coordinator.barrier)
    coordinator.submit("乙")
    _wait_for(coordinator.barrier)
    assert seen == [(1,), (3,)]
    assert _transcript(core) == [("user", "甲"), ("assistant", "ok"), ("user", "乙"), ("assistant", "ok2")]


def test_legacy_unindexed_media_path_is_still_readable_via_fallback(session):
    """Old gateway paths have no index entry; the kind falls back to a validated read."""
    core, coordinator = session(media=True)
    library = coordinator._media_library
    record = library.import_bytes(_png())
    # Simulate a pre-index gateway ref under a memory directory not named "memory".
    legacy = library.root / "2020-01-01" / "legacy.png"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    data = library.read_bytes(record.path)
    legacy.write_bytes(data)
    library.index_path.unlink()
    ref = f"{library.memory_dir.name}/media/2020-01-01/legacy.png"

    coordinator.submit("老图", [ref])
    _wait_for(coordinator.barrier)
    rich, = core.client.rich_calls
    assert [item["data"] for item in rich[2]] == [data]
    assert core.raw_log.read_all()[0].media_refs == (ref,)  # Normalize in memory, not in the log.
    assert not library.index_path.exists()  # Reading never re-creates the index.


@pytest.mark.parametrize("thinking", ["none", "low"])
def test_direct_read_coexists_with_b6_guard_states(tmp_path, thinking):
    """thinking=none keeps the legacy path; thinking≠none routes the rich reply through the guard."""
    root = tmp_path / thinking
    root.mkdir()
    with _build_core(root, ("<bubble>看好了</bubble>",), media_enabled=True) as core:
        core.config = replace(core.config, models=replace(core.config.models, main_chat_thinking_effort=thinking))
        core._guarded = thinking != "none"
        core.context_builder._bubble_contract = thinking != "none"
        library = MediaLibrary(root / "profiles", clock=_clock)
        record = library.import_bytes(_png())
        coordinator = TurnCoordinator(core, media_library=library, base_window=0.0)
        try:
            coordinator.submit("看图", [record.path])
            _wait_for(coordinator.barrier)
            assert len(core.client.rich_calls) == 1 and core.client.calls == 1
            assert core._rich_request == ()
            assert _transcript(core)[-1] == ("assistant", "看好了" if thinking != "none" else "<bubble>看好了</bubble>")
        finally:
            _wait_for(coordinator.close)


# ---------------------------------------------------------------- C4': outbound media dispatch
#
# A host-validated envelope that carries attachments is a *finished* assistant message: it is
# committed by ``_poll_outbound`` before the optional ``_on_outbound_media`` delivery callback.
# It never forges a user row or reaches the model. Illegal or unverified references are
# still rejected as a whole, and the closed state keeps the pre-C4' behaviour byte for byte.


class _OutboundHost:
    def __init__(self):
        self.polls = 0
        self.pending = ()
        self.sent = Mock()

    def queue(self, core, coordinator, text, refs):
        config = replace(core.config, mod_host=replace(core.config.mod_host, enabled=True))
        self.media_service = MediaService(
            config=config, registry={MEDIA_OUT_IMAGE: _forbidden},
            library_factory=lambda: coordinator._media_library,
        )
        self.pending = (OutboundMessage(text, media=refs),)
        coordinator._on_outbound_media = self.sent

    def collect_outbound(self):
        self.polls += 1
        messages, self.pending = self.pending, ()
        return messages


def test_outbound_media_private_exit_commits_a_finished_assistant_row(session, caplog):
    users = []
    host = _OutboundHost()
    core, coordinator = session(("ok",), media=True, host=host, on_user_message=users.append)
    record = _import_image(core, coordinator)
    host.queue(core, coordinator, "成品回复", (record.path,))

    coordinator._poll_outbound(threading.Event())
    _wait_for(coordinator.barrier)

    rows = core.raw_log.read_all()
    assert host.polls == 1
    host.sent.assert_called_once_with("成品回复", (record.path,))
    assert [(message.role, message.text) for message in rows] == [("assistant", "成品回复")]
    assert rows[0].media_refs == (record.path,)
    assert [message.msg_id for message in rows] == [1]
    # No forged user row, no extra model call, no request-only state left behind.
    assert users == [] and core.client.calls == 0 and not core.client.rich_calls
    assert core._rich_request == ()
    assert not _session_warnings(caplog)
    # raw_logs keep local paths only; the original never becomes Base64.
    raw = core.raw_log.path.read_bytes()
    assert json.loads(raw.splitlines()[-1])["media_refs"] == [record.path]
    assert b"base64" not in raw
    assert base64.b64encode(_png()) not in raw + caplog.text.encode()


def test_outbound_media_poll_dispatches_without_user_row_or_model_call(session, caplog):
    host = _OutboundHost()
    core, coordinator = session(("a1", "a2"), media=True, host=host)
    record = _import_image(core, coordinator)
    host.queue(core, coordinator, "看这个", (record.path,))
    for text in ("m1", "m2"):
        coordinator.submit(text)
        _wait_for(coordinator.barrier)

    # Both ordinary turns still run exactly once; the attachment costs no extra model call.
    assert host.polls == core.client.calls == 2 and not core.client.rich_calls
    host.sent.assert_called_once_with("看这个", (record.path,))
    rows = core.raw_log.read_all()
    assert len(rows) == 5
    assert [message.msg_id for message in rows] == list(range(1, len(rows) + 1))
    assert [(m.text, m.media_refs) for m in rows if m.role == "assistant" and m.media_refs] == [
        ("看这个", (record.path,)),
    ]
    assert [text for role, text in _transcript(core) if role == "user"] == ["m1", "m2"]
    assert ("user", "看这个") not in _transcript(core)
    assert [text for role, text in _transcript(core) if role == "assistant" and text in {"a1", "a2"}] == ["a1", "a2"]
    # C1 accounting: only user rows are charged, so the assistant attachment is never re-charged.
    assert all(not m.media_refs for m in rows if m.role == "user")
    assert not _session_warnings(caplog)


@pytest.mark.parametrize("kind", ["rkey", "token", "base64"])
def test_outbound_media_rejects_sensitive_body_before_commit(session, monkeypatch, caplog, kind):
    host = _OutboundHost()
    core, coordinator = session(media=True, host=host)
    refs = (_import_image(core, coordinator).path,)
    secret = "private" * 5
    encoded = base64.b64encode(_png()).decode("ascii")
    payload = {
        "rkey": "https://example.invalid/a?rkey=" + secret,
        "token": "sk-" + secret,
        "base64": "data:image/png;base64," + encoded,
    }[kind]
    host.queue(core, coordinator, "拒绝整包：" + payload, refs)
    assert host.media_service.validate_outbound(refs) is not None
    commit = Mock(wraps=core.commit)
    monkeypatch.setattr(core, "commit", commit)
    coordinator._poll_outbound(threading.Event())
    _wait_for(coordinator.barrier)
    commit.assert_not_called()
    host.sent.assert_not_called()
    assert not core.raw_log.read_all() and not core.client.calls and not core.client.rich_calls
    warning, = [r for r in caplog.records if r.levelname == "WARNING"]
    assert warning.name == "app.session" and warning.getMessage() == "Outbound message rejected"
    assert not warning.exc_info and not warning.stack_info

    host.queue(core, coordinator, "安全回复", refs)
    coordinator.submit("继续")
    _wait_for(coordinator.barrier)
    host.sent.assert_called_once_with("安全回复", refs)
    assert host.polls == commit.call_count == 2
    assert core.client.calls == 1 and not core.client.rich_calls
    assert _transcript(core) == [("user", "继续"), ("assistant", "安全回复"), ("assistant", "ok")]
    assert core.raw_log.read_all()[1].media_refs == refs
    assert _session_warnings(caplog) == [("WARNING", "Outbound message rejected")]
    observed = core.raw_log.path.read_text(encoding="utf-8") + caplog.text + repr(core.client.call_log)
    for marker in ("拒绝整包", payload, secret, "example.invalid", "rkey=", "base64,", encoded):
        assert marker not in observed


@pytest.mark.parametrize("count", [1, 2])
def test_pending_restart_skips_trailing_outbound_media(session, monkeypatch, count):
    host = _OutboundHost()
    core, before = session(("答复", "下一轮"), media=True, host=host, gate=lambda _: False)
    incoming = _import_image(core, before, _png(3, 2)).path
    outgoing = _import_image(core, before, _png(4, 5)).path
    before.submit("先看图", [incoming])
    _wait_for(before.barrier)
    host.queue(core, before, "独立回复1", (outgoing,))
    if count == 2:
        host.pending += (OutboundMessage("独立回复2", media=(outgoing,)),)
    before.submit("再补充")
    _wait_for(before.barrier)
    _wait_for(before.close)

    sent = [(f"独立回复{i}", (outgoing,)) for i in range(1, count + 1)]
    assert [call.args for call in host.sent.call_args_list] == sent
    assert core.client.calls == 0 and core.store.get_state("pending_inbox") == "1"
    prefix = [("user", "先看图", (incoming,)), ("user", "再补充", ())]
    prefix.extend(("assistant", text, refs) for text, refs in sent)
    assert [(m.role, m.text, m.media_refs) for m in core.raw_log.read_all()] == prefix
    queries = []
    monkeypatch.setattr(core.retriever, "search", lambda query, **_: queries.append(query) or [])
    after = TurnCoordinator(core, gate=lambda _: True, host=host, media_library=before._media_library)
    after._on_outbound_media = host.sent
    try:
        assert after._pending == {1: ("先看图", [incoming]), 2: ("再补充", [])}
        for text in ("恢复", "继续"):
            after.submit(text)
            _wait_for(after.barrier)
            assert not after._pending and core.store.get_state("pending_inbox") == "0"
        assert queries == ["先看图\n再补充\n恢复", "继续"]
        assert core.client.calls == 2 and not core.client.rich_calls
        assert [call.args for call in host.sent.call_args_list] == sent
        rows = core.raw_log.read_all()
        assert [m.msg_id for m in rows] == list(range(1, len(rows) + 1))
        assert [(m.role, m.text, m.media_refs) for m in rows] == prefix + [
            ("user", "恢复", ()), ("assistant", "答复", ()),
            ("user", "继续", ()), ("assistant", "下一轮", ()),
        ]
    finally:
        _wait_for(after.close)


def test_trailing_outbound_media_does_not_revive_answered_turn(session, monkeypatch):
    host = _OutboundHost()
    core, before = session(("已答复", "新答复"), media=True, host=host, gate=lambda _: True)
    before.submit("旧问题")
    _wait_for(before.barrier)
    refs = (_import_image(core, before).path,)
    host.queue(core, before, "独立回复", refs)
    before._poll_outbound(threading.Event())
    _wait_for(before.close)
    assert _transcript(core) == [("user", "旧问题"), ("assistant", "已答复"), ("assistant", "独立回复")]
    core.store.set_state("pending_inbox", "1")
    queries = []
    monkeypatch.setattr(core.retriever, "search", lambda query, **_: queries.append(query) or [])
    after = TurnCoordinator(core, gate=lambda _: True, host=host, media_library=before._media_library)
    try:
        assert not after._pending
        after.submit("新问题")
        _wait_for(after.barrier)
        assert queries == ["新问题"] and core.client.calls == 2
        host.sent.assert_called_once_with("独立回复", refs)
    finally:
        _wait_for(after.close)


def test_unverified_outbound_media_reference_is_rejected(session, caplog):
    host = _OutboundHost()
    core, coordinator = session(("a1", "a2"), media=True, host=host)
    # Well-shaped but never indexed by the host library.
    host.queue(core, coordinator, "unexpected", ("media/2020-01-01/" + "0" * 64 + ".png",))
    for text in ("m1", "m2"):
        coordinator.submit(text)
        _wait_for(coordinator.barrier)

    assert host.polls == core.client.calls == 2
    host.sent.assert_not_called()
    assert _transcript(core) == [("user", "m1"), ("assistant", "a1"), ("user", "m2"), ("assistant", "a2")]
    assert all(not message.media_refs for message in core.raw_log.read_all())
    record, = [r for r in caplog.records if r.name == "app.session"]
    assert record.levelname == "WARNING" and not record.exc_info
    assert record.getMessage().startswith("Outbound message rejected")


def test_outbound_media_dispatch_failure_is_isolated(session, caplog, monkeypatch):
    host = _OutboundHost()
    core, coordinator = session(("a1", "a2"), media=True, host=host)
    record = _import_image(core, coordinator)
    host.queue(core, coordinator, "成品", (record.path,))
    secret = "sk-" + "private" * 5
    append = Mock(side_effect=RuntimeError("disk on fire: rkey=" + secret))
    with monkeypatch.context() as patch:
        patch.setattr(core.raw_log, "append", append)
        coordinator._poll_outbound(threading.Event())  # Must not propagate.
        _wait_for(coordinator.barrier)
    append.assert_called_once_with("assistant", "成品", media_refs=[record.path])
    assert core.raw_log.read_all() == [] and core.client.calls == 0
    host.sent.assert_not_called()
    failure, = [r for r in caplog.records if r.name == "app.session"]
    assert failure.levelname == "WARNING" and failure.getMessage() == "Outbound media commit failed"
    assert not failure.exc_info and not failure.stack_info
    for marker in (secret, "disk on fire", "rkey=", record.path, "成品"):
        assert marker not in caplog.text

    coordinator.submit("m1")
    _wait_for(coordinator.barrier)
    assert core.client.calls == 1 and host.polls == 2
    assert _transcript(core) == [("user", "m1"), ("assistant", "a1")]
    assert [row.msg_id for row in core.raw_log.read_all()] == [1, 2]
    host.sent.assert_not_called()


def test_abort_during_outbound_media_poll_does_not_dispatch(session):
    poll_started, release_poll = threading.Event(), threading.Event()
    replies = []

    class Host(_OutboundHost):
        def collect_outbound(self):
            poll_started.set()
            assert release_poll.wait(timeout=5), "outbound poll was not released"
            return super().collect_outbound()

    host = Host()
    core, coordinator = session(base_window=10.0, media=True, host=host, on_reply=replies.append)
    record = _import_image(core, coordinator)
    host.queue(core, coordinator, "must not run after abort", (record.path,))
    assert host.media_service.validate_outbound((record.path,)) == (record,)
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
    assert all(not message.media_refs for message in core.raw_log.read_all())
    assert core.client.calls == 0 and not replies
    assert host.polls == 1
    host.sent.assert_not_called()


def test_closed_state_outbound_media_is_rejected_without_any_io(session, monkeypatch, caplog):
    polls = []

    class Host:
        def collect_outbound(self):
            polls.append(None)
            if len(polls) == 1:
                return (OutboundMessage("unexpected", media=("media/2020-01-01/local.png",)),)
            return ()

    with monkeypatch.context() as patch:
        for method in ("lookup_many", "read", "read_bytes", "_read", "_load", "_reference",
                       "import_bytes", "import_file"):
            patch.setattr(MediaLibrary, method, _forbidden)
        patch.setattr("app.session.gate_media", _forbidden)
        patch.setattr("app.media._open_at", _forbidden)
        core, coordinator = session(("a1", "a2"), host=Host())
        assert coordinator._media_library is None
        for text in ("m1", "m2"):
            coordinator.submit(text)
            _wait_for(coordinator.barrier)

    assert len(polls) == core.client.calls == 2 and not core.client.rich_calls
    assert _transcript(core) == [("user", "m1"), ("assistant", "a1"), ("user", "m2"), ("assistant", "a2")]
    assert all(not message.media_refs for message in core.raw_log.read_all())
    record, = [r for r in caplog.records if r.name == "app.session"]
    assert record.levelname == "WARNING" and record.getMessage() == "Outbound message rejected"
    assert not record.exc_info


def test_outbound_media_unsafe_refs_never_reach_log_or_warning(session, caplog):
    secret = "SECRET-" + "private" * 3
    unsafe = (
        "https://example.invalid/a.png?rkey=" + secret + "-URL",
        "data:image/png;base64,c2VjcmV0",
        "rkey=" + secret + "-KEY",
        "c2VjcmV0" * 16,
    )
    host = _OutboundHost()
    core, coordinator = session(("a1", "a2"), media=True, host=host)
    host.queue(core, coordinator, "正文内容", unsafe)
    for text in ("m1", "m2"):
        coordinator.submit(text)
        _wait_for(coordinator.barrier)

    assert host.polls == core.client.calls == 2
    host.sent.assert_not_called()
    assert _transcript(core) == [("user", "m1"), ("assistant", "a1"), ("user", "m2"), ("assistant", "a2")]
    assert all(not message.media_refs for message in core.raw_log.read_all())
    raw = core.raw_log.path.read_bytes()
    for forbidden in (*unsafe, "example.invalid", "SECRET-", "rkey=", "base64,", "c2VjcmV0"):
        assert forbidden.encode("utf-8") not in raw
        assert forbidden not in caplog.text
    assert "正文内容" not in caplog.text
    records = [r for r in caplog.records if r.name == "app.session"]
    assert len(records) == 1 and records[0].levelname == "WARNING"


# ------------------------------------------------- inbound / outbound media direction switches
#
# ``media.enabled`` stays the master switch; ``media.inbound_enabled`` (default true) gates the
# coordinator's inbound direct read, while the outbound/service port follows
# ``media.outbound_enabled`` (default true) inside ``app.media_service``.


@contextmanager
def _directional_core(root, replies=("ok",), **media_fields):
    with _build_core(root, replies, media_enabled=True) as core:
        core.config = replace(core.config, media=replace(core.config.media, **media_fields))
        yield core


def test_default_direction_switches_keep_both_sides_on(tmp_path):
    root = tmp_path / "default"
    root.mkdir()
    with _directional_core(root) as core:
        assert core.config.media.inbound_enabled and core.config.media.outbound_enabled
        library = MediaLibrary(root / "profiles", clock=_clock)
        record = library.import_bytes(_png())
        host = _OutboundHost()
        coordinator = TurnCoordinator(core, media_library=library, host=host, base_window=0.0)
        try:
            coordinator.submit("看图", [record.path])
            _wait_for(coordinator.barrier)
            rich, = core.client.rich_calls
            assert rich[2] == ({"kind": "image", "data": _png(), "mime": "image/png"},)

            host.queue(core, coordinator, "成品回复", (record.path,))
            assert host.media_service.validate_outbound((record.path,)) == (record,)
            coordinator._poll_outbound(threading.Event())
            _wait_for(coordinator.barrier)
            host.sent.assert_called_once_with("成品回复", (record.path,))
        finally:
            _wait_for(coordinator.close)


def test_inbound_disabled_skips_direct_read_but_outbound_still_flows(tmp_path, monkeypatch):
    root = tmp_path / "inbound-off"
    root.mkdir()
    with _directional_core(root, inbound_enabled=False) as core:
        library = MediaLibrary(root / "profiles", clock=_clock)
        record = library.import_bytes(_png())
        host = _OutboundHost()
        monkeypatch.setattr("app.session.gate_media", _forbidden)
        coordinator = TurnCoordinator(core, media_library=library, host=host, base_window=0.0)
        try:
            coordinator.submit("看图", [record.path])
            _wait_for(coordinator.barrier)

            # Inbound direct read is closed: no gate, no rich request, the turn still answers.
            assert core.client.calls == 1 and not core.client.rich_calls
            assert core._rich_request == ()
            assert _transcript(core) == [("user", "看图"), ("assistant", "ok")]

            # The outbound/service port is untouched.
            host.queue(core, coordinator, "成品回复", (record.path,))
            assert host.media_service.validate_outbound((record.path,)) == (record,)
            coordinator._poll_outbound(threading.Event())
            _wait_for(coordinator.barrier)
            host.sent.assert_called_once_with("成品回复", (record.path,))
            assert core.raw_log.read_all()[-1].media_refs == (record.path,)
        finally:
            _wait_for(coordinator.close)


def test_outbound_disabled_keeps_inbound_direct_read(tmp_path, caplog):
    root = tmp_path / "outbound-off"
    root.mkdir()
    with _directional_core(root, outbound_enabled=False) as core:
        library = MediaLibrary(root / "profiles", clock=_clock)
        record = library.import_bytes(_png())
        host = _OutboundHost()
        coordinator = TurnCoordinator(core, media_library=library, host=host, base_window=0.0)
        try:
            coordinator.submit("看图", [record.path])
            _wait_for(coordinator.barrier)

            # Inbound still reads the image directly.
            rich, = core.client.rich_calls
            assert rich[2] == ({"kind": "image", "data": _png(), "mime": "image/png"},)

            # The service port is closed, so a validated envelope can no longer be committed.
            host.queue(core, coordinator, "成品回复", (record.path,))
            assert host.media_service.validate_outbound((record.path,)) is None
            coordinator._poll_outbound(threading.Event())
            _wait_for(coordinator.barrier)
            host.sent.assert_not_called()
            assert _transcript(core) == [("user", "看图"), ("assistant", "ok")]
            assert all(not message.media_refs for message in core.raw_log.read_all() if message.role == "assistant")
            assert _session_warnings(caplog) == [("WARNING", "Outbound message rejected")]
        finally:
            _wait_for(coordinator.close)
