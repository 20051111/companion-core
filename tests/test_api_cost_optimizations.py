"""Offline unit tests for main-chat API cost optimizations and nightly paging."""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from app.config import ConfigError, load_config
from app.context_builder import ContextBuilder, _HARD_FACT_BLOCK_CHARS
from app.core import CompanionCore, CoreError
from app.llm import GeminiClient, LLMError, OpenAICompatClient, main_chat_call_context
from app.memory_pager import MemoryPager
from app.mod_host import ModHost
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.store import Store


class _FakeEmbedder:
    def embed(self, texts: list[str]) -> np.ndarray:
        vecs = []
        for idx, text in enumerate(texts):
            v = np.zeros(8, dtype=np.float32)
            v[sum(ord(c) for c in text) % 8] = 1.0
            v[(idx + 1) % 8] += 0.25
            v /= np.linalg.norm(v)
            vecs.append(v)
        return np.asarray(vecs, dtype=np.float32)


class _FakePurifyClient:
    def __init__(self, facts: list[dict] | None = None) -> None:
        self.calls: list[str] = []
        self._facts = facts if facts is not None else [
            {"channel": "event", "fact": "用户喜欢喝美式", "category": "fact", "importance": 3, "ts": "2026-12-19"},
        ]

    def chat(self, *, system_instruction: str, history: list[dict], user_text: str) -> str:
        self.calls.append(user_text)
        return json.dumps(self._facts, ensure_ascii=False)


def _setup_memory(tmp_path, example_yaml_path, *, mod_host_enabled: bool = False):
    mem = tmp_path / "memory"
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "SOUL.md").write_text("静态人设", encoding="utf-8")
    (mem / "USER.md").write_text("静态画像", encoding="utf-8")
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    if mod_host_enabled:
        cfg = replace(cfg, mod_host=replace(cfg.mod_host, enabled=True, gate_enabled=True))
    raw_log = RawLog(mem / "raw_logs.jsonl", clock=lambda: 1_700_000_000)
    store = Store(tmp_path / "data" / "episodic.db", categories=cfg.pager.categories, clock=lambda: 1_700_000_000)
    return cfg, mem, raw_log, store


# --------------------------------------------------------------------------- Config validation


def test_new_optimization_config_leaves_validate(tmp_path, example_yaml_path):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    assert cfg.models.main_chat_thinking_budget == 0
    assert cfg.models.main_chat_adaptive_thinking is True
    assert cfg.models.main_chat_stream_cancel is True
    assert cfg.models.main_chat_prompt_cache == "none"
    assert cfg.window.nightly_evict_replaces_threshold is True

    # Invalid prompt_cache rejected
    bad_yaml = tmp_path / "bad_cache.yaml"
    bad_yaml.write_text(
        example_yaml_path.read_text(encoding="utf-8").replace(
            "main_chat_prompt_cache: none", "main_chat_prompt_cache: invalid_mode",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="models\\.main_chat_prompt_cache"):
        load_config(bad_yaml, repo_root=tmp_path)

    # Negative thinking_budget rejected
    bad_budget = tmp_path / "bad_budget.yaml"
    bad_budget.write_text(
        example_yaml_path.read_text(encoding="utf-8").replace(
            "main_chat_thinking_budget: 0", "main_chat_thinking_budget: -10",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="models\\.main_chat_thinking_budget"):
        load_config(bad_budget, repo_root=tmp_path)


# --------------------------------------------------------------------------- Nightly eviction


def test_nightly_suppression_skips_threshold_evict_but_allows_force_and_evict_up_to(tmp_path, example_yaml_path):
    cfg, _mem, raw_log, store = _setup_memory(tmp_path, example_yaml_path)
    # Set threshold so window (~79 tokens) is above hard_limit (50) but below the 2x safety cap (100).
    cfg = replace(cfg, window=replace(cfg.window, hard_limit_tokens=50, evict_target_tokens=20))
    purify = _FakePurifyClient()
    pager = MemoryPager(
        raw_log=raw_log, store=store, embedder=_FakeEmbedder(), client=purify,
        config=cfg, clock=lambda: 1_700_000_100, purify_instruction="purify",
        suppress_threshold_evict=lambda: True,
    )
    try:
        m1 = raw_log.append("user", "今天喝了冰美式，状态很好" * 3)
        m2 = raw_log.append("assistant", "挺不错的，注意别喝太晚")
        m3 = raw_log.append("user", "好呀晚安")
        m4 = raw_log.append("assistant", "晚安")
        m5 = raw_log.append("user", "半夜补充一句未回复")
        assert pager.should_evict() is True

        # Automatic threshold eviction is suppressed while night_digest manages paging.
        res = pager.evict()
        assert res.skipped is True and res.reason == "nightly_managed"
        assert store.get_active_cursor() == 0
        assert purify.calls == []

        # Nightly eviction up to m4 purifies & evicts m1..m4, keeping m5 intact.
        nightly = pager.evict_up_to(m4.msg_id)
        assert nightly.skipped is False and nightly.reason == "ok"
        assert nightly.evicted_count == 4
        assert nightly.cut is not None and nightly.cut.cut_msg_id == m4.msg_id
        assert store.get_active_cursor() == m4.msg_id
        assert [m.msg_id for m in raw_log.active_window(store.get_active_cursor())] == [m5.msg_id]
        assert len(store.all_memories()) == 1

        # Re-running with same end_id is a clean no-op.
        again = pager.evict_up_to(m4.msg_id)
        assert again.skipped is True and again.reason == "no_boundary"

        # Manual force=True still works even when nightly suppression is active.
        raw_log.append("assistant", "早上好")
        raw_log.append("user", "早安呀")
        raw_log.append("assistant", "今天打算做什么")
        forced = pager.evict(force=True)
        assert forced.skipped is False and forced.reason == "ok"
    finally:
        store.close()


def test_evict_up_to_respects_pending_floor(tmp_path, example_yaml_path):
    cfg, _mem, raw_log, store = _setup_memory(tmp_path, example_yaml_path, mod_host_enabled=True)
    purify = _FakePurifyClient()
    pager = MemoryPager(
        raw_log=raw_log, store=store, embedder=_FakeEmbedder(), client=purify,
        config=cfg, clock=lambda: 1_700_000_200, purify_instruction="purify",
        host_active=lambda: True,
    )
    try:
        m1 = raw_log.append("user", "第一轮")
        m2 = raw_log.append("assistant", "收到")
        m3 = raw_log.append("user", "睡着后发的未回复消息")
        m4 = raw_log.append("assistant", "跨过的回复")
        store.set_state("pending_inbox", str(m3.msg_id))

        res = pager.evict_up_to(m4.msg_id)
        assert res.skipped is False
        assert res.cut is not None and res.cut.cut_msg_id == m2.msg_id
        assert store.get_active_cursor() == m2.msg_id
        # Unanswered m3 remains in active window.
        remaining = [m.msg_id for m in raw_log.active_window(store.get_active_cursor())]
        assert m3.msg_id in remaining
    finally:
        store.close()


def test_mod_host_post_event_listener_runs_strictly_after_mod_subscribers(tmp_path, example_yaml_path):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    cfg = replace(cfg, mod_host=replace(cfg.mod_host, enabled=True))
    host = ModHost(tmp_path, cfg)
    order: list[str] = []

    sub_mod = SimpleNamespace(on_event=lambda name, payload: order.append(f"subscriber:{name}:{payload['end_id']}"))
    host._modules["night_digest"] = SimpleNamespace()
    host._modules["shared_shelf"] = sub_mod
    assert host.has_loaded("night_digest") is True
    assert host.has_loaded("nonexistent") is False

    host.bind_post_event_listener(lambda name, payload: order.append(f"post:{name}:{payload['end_id']}"))
    host.publish("night_digest", "on_night_digest_done", {"end_id": 42})

    assert order == ["subscriber:on_night_digest_done:42", "post:on_night_digest_done:42"]


# --------------------------------------------------------------------------- Prompt cache & 400 fallback


def test_openai_prompt_cache_modes_and_400_fallback(caplog):
    captured: list[dict] = []

    def make_sdk(fail_first_400: bool = False):
        calls = 0

        def create(**kwargs):
            nonlocal calls
            calls += 1
            captured.append(kwargs)
            if fail_first_400 and calls == 1:
                err = RuntimeError("400 Bad Request: unknown field cache_control")
                err.status_code = 400  # type: ignore[attr-defined]
                raise err
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="<bubble>好的</bubble>"))],
                usage=SimpleNamespace(
                    prompt_tokens=1000,
                    completion_tokens=40,
                    total_tokens=1040,
                    prompt_tokens_details=SimpleNamespace(cached_tokens=800),
                    completion_tokens_details=SimpleNamespace(reasoning_tokens=20),
                ),
            )

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    # "both" adds cache_control on system + last history row and prompt_cache_key in extra_body.
    client = OpenAICompatClient(
        api_key="k", model="gemini-helium", base_url="https://example.invalid/v1",
        client_factory=lambda **_: make_sdk(),
    )
    client.configure_main_chat(thinking_effort="low", reasoning_debug=False, prompt_cache="both")
    reply = client.chat(
        system_instruction="SYS",
        history=[{"role": "user", "text": "h1"}, {"role": "assistant", "text": "h2"}],
        user_text="tail",
    )
    assert reply == "<bubble>好的</bubble>"
    req = captured[-1]
    assert req["messages"][0]["content"] == [{"type": "text", "text": "SYS", "cache_control": {"type": "ephemeral"}}]
    assert req["messages"][1]["content"] == "h1"
    assert req["messages"][2]["content"] == [{"type": "text", "text": "h2", "cache_control": {"type": "ephemeral"}}]
    assert req["messages"][3]["content"] == "tail"
    assert req["extra_body"]["prompt_cache_key"].startswith("companion-")
    assert client.last_usage == {
        "prompt_tokens": 1000,
        "cached_tokens": 800,
        "completion_tokens": 40,
        "reasoning_tokens": 20,
        "total_tokens": 1040,
    }

    # 400 rejection auto-disables prompt_cache and retries cleanly.
    captured.clear()
    fallback_client = OpenAICompatClient(
        api_key="k", model="gemini-helium", base_url="https://example.invalid/v1",
        client_factory=lambda **_: make_sdk(fail_first_400=True),
    )
    fallback_client.configure_main_chat(thinking_effort="low", reasoning_debug=False, prompt_cache="openrouter")
    with caplog.at_level(logging.WARNING, logger="app.llm"):
        reply = fallback_client.chat(system_instruction="SYS", history=[], user_text="hi")
    assert reply == "<bubble>好的</bubble>"
    assert len(captured) == 2
    assert isinstance(captured[0]["messages"][0]["content"], list)
    assert captured[1]["messages"][0]["content"] == "SYS"
    assert fallback_client._prompt_cache == "none"


# --------------------------------------------------------------------------- Stream cancel


def test_openai_stream_cancel_closes_stream_mid_flight():
    cancel = threading.Event()
    state = {"closed": False, "yielded": 0}

    class _FakeStream:
        def __iter__(self):
            chunks = [
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="<bubble>第一"))], usage=None),
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="句</bubble>"))], usage=None),
                SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="不应读取"))], usage=None),
            ]
            for idx, chunk in enumerate(chunks):
                state["yielded"] += 1
                if idx == 1:
                    cancel.set()
                yield chunk

        def close(self):
            state["closed"] = True

    seen_kwargs = {}

    def create(**kwargs):
        seen_kwargs.update(kwargs)
        return _FakeStream()

    client = OpenAICompatClient(
        api_key="k", model="gemini-helium", base_url="https://example.invalid/v1",
        client_factory=lambda **_: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
    )
    client.configure_main_chat(thinking_effort="low", reasoning_debug=False, stream_cancel=True)

    with main_chat_call_context(cancel=cancel):
        with pytest.raises(LLMError) as exc_info:
            client.chat(system_instruction="SYS", history=[], user_text="hello")
    assert exc_info.value.kind == "cancelled"
    assert seen_kwargs["stream"] is True
    assert seen_kwargs["stream_options"] == {"include_usage": True}
    assert state["closed"] is True
    assert state["yielded"] == 2  # Stopped immediately on cancel, never read chunk 3.


def test_openai_stream_captures_usage_and_content():
    class _FakeStream:
        def __iter__(self):
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="<bubble>好"))], usage=None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="的</bubble>"))], usage=None)
            yield SimpleNamespace(
                choices=[],
                usage=SimpleNamespace(
                    prompt_tokens=500, completion_tokens=30, total_tokens=530,
                    prompt_tokens_details=SimpleNamespace(cached_tokens=400),
                    completion_tokens_details=SimpleNamespace(reasoning_tokens=15),
                ),
            )

        def close(self):
            pass

    client = OpenAICompatClient(
        api_key="k", model="gemini-helium", base_url="https://example.invalid/v1",
        client_factory=lambda **_: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_: _FakeStream())),
        ),
    )
    client.configure_main_chat(thinking_effort="low", reasoning_debug=False, stream_cancel=True)
    with main_chat_call_context(cancel=threading.Event()):
        reply = client.chat(system_instruction="SYS", history=[], user_text="hello")
    assert reply == "<bubble>好的</bubble>"
    assert client.last_usage == {
        "prompt_tokens": 500,
        "cached_tokens": 400,
        "completion_tokens": 30,
        "reasoning_tokens": 15,
        "total_tokens": 530,
    }


# --------------------------------------------------------------------------- Adaptive thinking & usage log


def test_adaptive_thinking_bypasses_trivial_chitchat_and_keeps_b6_guardrails(tmp_path, example_yaml_path, caplog):
    cfg, mem, raw_log, store = _setup_memory(tmp_path, example_yaml_path)
    cfg = replace(
        cfg,
        models=replace(
            cfg.models,
            main_chat="gemini-helium",
            main_chat_protocol="openai",
            main_chat_thinking_effort="low",
            main_chat_adaptive_thinking=True,
            main_chat_stream_cancel=False,
        ),
        logging=replace(cfg.logging, turn_diagnostics=True),
    )
    captured: list[dict] = []

    def create(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="<bubble>早安呀</bubble>"))],
            usage=SimpleNamespace(
                prompt_tokens=2000, completion_tokens=20, total_tokens=2020,
                prompt_tokens_details=SimpleNamespace(cached_tokens=1500),
                completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
            ),
        )

    client = OpenAICompatClient(
        api_key="k", model="gemini-helium", base_url="https://example.invalid/v1",
        client_factory=lambda **_: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
    )
    client.configure_main_chat(thinking_effort="low", reasoning_debug=False)
    embedder = _FakeEmbedder()
    retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=lambda: 1_700_000_000)
    builder = ContextBuilder(
        raw_log=raw_log, store=store, retriever=retriever, memory_dir=mem,
        timezone_name=cfg.timezone, clock=lambda: 1_700_000_000, bubble_contract=True,
    )
    pager = MemoryPager(
        raw_log=raw_log, store=store, embedder=embedder, client=_FakePurifyClient(),
        config=cfg, clock=lambda: 1_700_000_000, purify_instruction="p",
    )
    core = CompanionCore(
        config=cfg, raw_log=raw_log, store=store, retriever=retriever,
        context_builder=builder, client=client, pager=pager,
    )
    try:
        with caplog.at_level(logging.INFO, logger="app.core"):
            bubbles = core.handle_turn("早安")
        assert bubbles == ["早安呀"]
        assert captured[-1]["reasoning_effort"] == "none"
        assert captured[-1]["extra_body"] == {"thinking": {"type": "disabled"}}
        # Static head keeps B6 output_contract (prompt cache stable).
        assert "<output_contract>" in captured[-1]["messages"][0]["content"]
        # Usage diagnostic logged.
        usage_logs = [json.loads(r.getMessage()) for r in caplog.records if '"turn_usage"' in r.getMessage()]
        assert len(usage_logs) == 1
        assert usage_logs[0]["thinking_bypassed"] is True
        assert usage_logs[0]["cache_hit_ratio"] == 0.75

        # Question / reasoning cue keeps configured thinking effort ("low").
        core.handle_turn("帮我分析一下今天怎么安排？")
        assert captured[-1]["reasoning_effort"] == "low"
        assert "extra_body" not in captured[-1]
    finally:
        store.close()


def test_gemini_explicit_thinking_budget_and_usage():
    captured: list[dict] = []

    class _Models:
        def generate_content(self, **kwargs):
            captured.append(kwargs)
            return SimpleNamespace(
                text="<bubble>ok</bubble>",
                usage_metadata=SimpleNamespace(
                    prompt_token_count=900,
                    cached_content_token_count=700,
                    candidates_token_count=25,
                    thoughts_token_count=120,
                    total_token_count=1045,
                ),
            )

    client = GeminiClient(
        api_key="k", model="gemini-helium",
        client_factory=lambda **_: SimpleNamespace(models=_Models()),
    )
    client.configure_main_chat(thinking_effort="low", reasoning_debug=False, thinking_budget=384)
    assert client.chat(system_instruction="S", history=[], user_text="U") == "<bubble>ok</bubble>"
    assert captured[-1]["config"].thinking_config.thinking_budget == 384
    assert client.last_usage == {
        "prompt_tokens": 900,
        "cached_tokens": 700,
        "completion_tokens": 25,
        "reasoning_tokens": 120,
        "total_tokens": 1045,
    }


# --------------------------------------------------------------------------- Dynamic tail slimming


def test_recent_sessions_deduped_while_still_in_active_window(tmp_path, example_yaml_path):
    cfg, mem, raw_log, store = _setup_memory(tmp_path, example_yaml_path)
    embedder = _FakeEmbedder()
    retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=lambda: 1_700_000_000)
    builder = ContextBuilder(
        raw_log=raw_log, store=store, retriever=retriever, memory_dir=mem,
        timezone_name=cfg.timezone, clock=lambda: 1_700_000_500,
    )
    try:
        m1 = raw_log.append("user", "上午去跑步了")
        m2 = raw_log.append("assistant", "真棒")
        m3 = raw_log.append("user", "晚上吃什么")
        summary_file = mem / "session_summaries.jsonl"
        summary_file.write_text(
            json.dumps({
                "ts": 1_700_000_100, "first_msg_id": m1.msg_id, "last_msg_id": m2.msg_id,
                "user_turns": 3, "text": "用户上午去跑步了", "model": "w",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        # While m1..m2 are still verbatim in active_window, summary is deduplicated.
        ctx_in_window = builder.build("晚上吃什么")
        assert "<recent_sessions>" not in ctx_in_window.user_text

        # Once cursor advances past m1..m2 (e.g. after nightly eviction), summary appears!
        store.set_state("active_cursor_id", str(m2.msg_id))
        ctx_after_evict = builder.build("晚上吃什么")
        assert "<recent_sessions>" in ctx_after_evict.user_text
        assert "用户上午去跑步了" in ctx_after_evict.user_text
        assert _HARD_FACT_BLOCK_CHARS == 1600
    finally:
        store.close()
