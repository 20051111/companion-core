"""Regression tests for v0.3.1 kernel & host fixes (S1)."""

from __future__ import annotations

import json
import logging
import sqlite3
import struct
import threading
import time
import zlib
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import yaml

from app import cli_chat, config as config_mod, llm, media_descriptions, memory_pager, qq_bot, reembed, session_digest
from app.adapters.qq_gateway import QQGateway
from app.agy_schema import validate_agy_schema
from app.async_worker import RedlineGuardClient, scan_redline
from app.bootstrap import build_runtime
from app.capabilities import MEDIA_IN_IMAGE
from app.config import OutputCfg, load_config
from app.core import CompanionCore, CoreError, parse_guarded_reply
from app.embedder import FakeEmbedder
from app.llm import (
    FakeClient,
    GeminiClient,
    LLMError,
    OpenAICompatClient,
    build_background_openai_client,
    main_chat_call_context,
    parse_json_lenient,
)
from app.media import MediaLibrary
from app.media_descriptions import MediaDescriptionError, MediaDescriptionLog, _sanitize_description_text
from app.memory_pager import MemoryPager, default_connectivity_probe
from app.mod_host import ModHost
from app.profile_queue import ProfileQueue
from app.profile_settlement import SettlementResult, settle_profiles
from app.profile_writer import ProfileDelta
from app.prompts import PURIFY_V8_JSON_SCHEMA, _V8_BRANCHES, purify_v8_api_schema
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.session import TurnCoordinator
from app.store import Store
from app.tool_search import run_tool_search


def _tiny_png() -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


# ===========================================================================
# Group 1: Multimodal image turn crash & C3 short descriptions
# ===========================================================================


def test_direct_media_description_uses_media_library_and_never_blocks_evict(tmp_path, example_yaml_path, monkeypatch):
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "SOUL.md").write_text("静态人设", encoding="utf-8")
    (mem / "USER.md").write_text("静态画像", encoding="utf-8")
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    cfg = replace(
        cfg,
        media=replace(cfg.media, enabled=True, inbound_enabled=True, input=("image",)),
        models=replace(cfg.models, main_chat_thinking_effort="none", main_chat_input=("image",)),
    )
    lib = MediaLibrary(mem, clock=lambda: 1_700_000_000)
    rec = lib.import_bytes(_tiny_png(), source="local")
    raw_log = RawLog(mem / "raw_logs.jsonl", clock=lambda: 1_700_000_000)
    store = Store(tmp_path / "data" / "episodic.db", categories=cfg.pager.categories, clock=lambda: 1_700_000_000)
    evict_calls: list[bool] = []
    submitted: list = []

    class _Pager:
        def evict(self):
            evict_calls.append(True)

    from app.context_builder import ContextBuilder
    from app import fast_worker_queue

    embedder = FakeEmbedder(8)
    retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=lambda: 1_700_000_000)
    builder = ContextBuilder(
        raw_log=raw_log, store=store, retriever=retriever, memory_dir=mem,
        timezone_name=cfg.timezone, clock=lambda: 1_700_000_000, media_placeholder=True,
    )
    client = FakeClient(["看到了红色小方块", "第二轮也正常"], capabilities={MEDIA_IN_IMAGE})
    core = CompanionCore(
        config=cfg, raw_log=raw_log, store=store, retriever=retriever,
        context_builder=builder, client=client, pager=_Pager(), media_library=lib,
    )
    core._media_describer = lambda data: "一张红色小方块图片"

    class _FakeQueue:
        def submit(self, fn, *, priority="normal"):
            submitted.append((fn, priority))

    monkeypatch.setattr(fast_worker_queue, "get_fast_worker_queue", lambda: _FakeQueue())
    errors: list[str] = []
    replies: list[str] = []
    try:
        with closing(TurnCoordinator(
            core, base_window=0.01, on_reply=replies.append, on_error=errors.append,
        )) as coordinator:
            coordinator.submit("看看图", media=[rec.path])
            coordinator.barrier()
            assert errors == []
            assert replies == ["看到了红色小方块"]
            assert len(evict_calls) == 1
            assert len(submitted) == 1
            fn, priority = submitted[0]
            assert priority == "low"
            assert fn() == 1
            assert MediaDescriptionLog(mem).lookup_many([rec.path]) == {rec.path: "一张红色小方块图片"}

            # Even if fast_worker_queue raises, main turn & pager.evict() still complete cleanly.
            monkeypatch.setattr(
                fast_worker_queue, "get_fast_worker_queue",
                lambda: (_ for _ in ()).throw(RuntimeError("queue unavailable")),
            )
            coordinator.submit("再发一张", media=[rec.path])
            coordinator.barrier()
            assert errors == []
            assert len(evict_calls) == 2
    finally:
        store.close()


def test_build_core_wires_independent_thinking_off_describer_client(tmp_path, example_yaml_path):
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "SOUL.md").write_text("静态人设", encoding="utf-8")
    (mem / "USER.md").write_text("静态画像", encoding="utf-8")
    raw = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    raw["paths"] = {"memory_dir": "memory", "db_path": "data/episodic.db"}
    raw["api_keys"]["gemini"] = "sk-test-main-key"
    raw["endpoints"]["gemini"] = "https://example.invalid/v1"
    raw["models"]["main_chat_protocol"] = "openai"
    raw["models"]["main_chat_thinking_effort"] = "medium"
    raw["models"]["main_chat_web_search"] = True
    raw["purify_backend"]["kind"] = "openai"
    raw["media"]["enabled"] = True
    raw["media"]["input"] = ["image"]
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    core = cli_chat.build_core(cfg_path, embedder=FakeEmbedder(8))
    try:
        assert isinstance(core.client, OpenAICompatClient)
        assert core.client.web_search is False
        assert core.client._main_chat_effort == "medium"

        describer_client = getattr(core, "_media_describer_client", None)
        assert isinstance(describer_client, OpenAICompatClient)
        assert describer_client is not core.client
        assert describer_client._main_chat_effort is None
        assert describer_client.disable_thinking_kwargs is True
        assert describer_client.web_search is False
        assert describer_client._thinking_kwargs() == {
            "reasoning_effort": "none",
            "extra_body": {"thinking": {"type": "disabled"}},
        }
    finally:
        core.store.close()


def test_media_description_sanitize_strips_think_and_bubble_and_allows_plain_data_colon(tmp_path):
    raw = "<think>分析一下图片</think><bubble>截图里包含 data: 123 和 json 字段</bubble>"
    cleaned = _sanitize_description_text(raw)
    assert cleaned == "截图里包含 data: 123 和 json 字段"

    log = MediaDescriptionLog(tmp_path, clock=lambda: 1_700_000_000)
    rec = log.append(ref="media/2026-12/a.png", kind="image", text=cleaned)
    assert rec.text == cleaned

    # Real data-URI base64 and bare base64, markers are still strictly rejected.
    for bad in ("data:image/png;base64,AAAA", "data:application/octet-stream;base64,BBBB", "base64,CCCC"):
        assert _sanitize_description_text(bad) == ""
        with pytest.raises(MediaDescriptionError):
            log.append(ref="media/2026-12/b.png", kind="image", text=bad)


# ===========================================================================
# Group 2: Lenient JSON parsing + v8 API schema union + profile tolerant fold
# ===========================================================================


def test_parse_json_lenient_handles_think_fences_and_surrounding_text():
    assert parse_json_lenient('<think>思考 [1]</think>\n```json\n{"facts": [{"a": 1}]}\n```') == {
        "facts": [{"a": 1}],
    }
    assert parse_json_lenient('结果如下：\n[{"channel": "event"}]\n已完成。') == [{"channel": "event"}]
    assert parse_json_lenient('说明：[提示]\n{"digest": "今天状态不错"}\n完毕') == {"digest": "今天状态不错"}
    with pytest.raises(ValueError):
        parse_json_lenient("totally not json")


def test_structured_background_client_parses_fenced_and_think_wrapped_json(tmp_path, example_yaml_path):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    cfg = replace(
        cfg,
        api_keys=replace(cfg.api_keys, gemini="k"),
        endpoints=replace(cfg.endpoints, gemini="https://example.invalid/v1"),
    )
    replies = [
        '<think>先想一下</think>\n```json\n{"facts": [{"x": 1}]}\n```',
        '好的，摘要如下：{"facts": "wrong-type"}',
    ]

    def create(**_kw):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=replies.pop(0)))])

    client = build_background_openai_client(
        cfg,
        json_schema={"type": "object", "required": ["facts"], "properties": {"facts": {"type": "array"}}},
        result_key="facts",
        client_factory=lambda **_: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
    )
    assert json.loads(client.chat(system_instruction="S", history=[], user_text="U")) == [{"x": 1}]
    with pytest.raises(LLMError) as exc_info:
        client.chat(system_instruction="S", history=[], user_text="U")
    assert exc_info.value.kind == "bad_output"


def test_purify_v8_api_schema_contains_all_branch_fields_and_passes_strict_validator():
    schema = purify_v8_api_schema()
    validate_agy_schema(schema)
    items = schema["properties"]["facts"]["items"]
    assert "oneOf" not in items
    expected_fields = {
        field
        for route_branches in _V8_BRANCHES.values()
        for branch in route_branches.values()
        for field in branch["properties"]
    }
    assert set(items["properties"]) == expected_fields
    assert len(expected_fields) >= 16
    assert items["properties"]["previous"]["type"] == ["null", "string"] or set(items["properties"]["previous"]["type"]) == {"string", "null"}
    assert items["properties"]["aliases"]["type"] == "array"
    assert items["properties"]["importance"]["type"] == "integer"
    assert set(items["properties"]["route"]["enum"]) == {"hard_fact", "profile", "episode"}


def test_profile_settlement_tolerant_fold_and_sqlite_unlocked_during_backup(tmp_path, monkeypatch):
    import hashlib
    import subprocess
    from datetime import datetime
    from zoneinfo import ZoneInfo

    root = tmp_path / "memory"
    (root / ".git").mkdir(parents=True)
    user = root / "USER.md"
    initial = b"[Current_Context]\n- \xe5\x9c\xa8\xe6\x9d\xad\xe5\xb7\x9e\n"
    user.write_bytes(initial)
    db_path = tmp_path / "queue.db"
    cfg = SimpleNamespace(
        c7_enabled=True,
        purify_backend=SimpleNamespace(kind="openai"),
        timezone="Asia/Shanghai",
        paths=SimpleNamespace(memory_dir=root, db_path=db_path),
    )

    state = {"head": None, "staged": None, "commits": 0, "db_writable_during_backup": False}

    def fake_run(argv, *, cwd, check, **kwargs):
        cmd = argv[3]
        out = b""
        if cmd == "status":
            if state["head"] != user.read_bytes():
                out = b" M USER.md\n"
        elif cmd == "add":
            state["staged"] = user.read_bytes()
        elif cmd == "commit":
            state["commits"] += 1
            state["head"] = state["staged"]
        elif cmd == "rev-parse":
            out = hashlib.sha256(state["head"]).hexdigest().encode()
        elif cmd == "hash-object":
            out = hashlib.sha256(kwargs["input"]).hexdigest().encode()
        return subprocess.CompletedProcess(argv, 0, stdout=out)

    monkeypatch.setattr(subprocess, "run", fake_run)
    now = datetime(2026, 12, 25, 3, 30, tzinfo=ZoneInfo("Asia/Shanghai"))

    def commit_memory():
        # Prove no SQLite write lock is held while Git backup executes.
        with closing(sqlite3.connect(db_path, timeout=1.0)) as probe_conn, probe_conn:
            probe_conn.execute(
                "INSERT OR REPLACE INTO system_state (key, value) VALUES ('probe_during_backup', 'ok')"
            )
            state["db_writable_during_backup"] = True
        from app.async_worker import AsyncWorker

        AsyncWorker(SimpleNamespace(config=cfg))._commit_memory()

    with Store(db_path, categories=["fact"]) as store:
        q = ProfileQueue(store._require_open())
        with q.conn:
            # 1) update with missing previous -> degrades to add
            # 2) add("临时项") followed by remove("临时项") -> folds to no-op
            # 3) remove("不存在") -> idempotent skip
            # 4) update where entry already exists ("在杭州") -> idempotent skip
            q.enqueue(
                [
                    ProfileDelta("Current_Context", "update", "准备去上海", previous="旧的缺失条目"),
                    ProfileDelta("Hard_Constraints", "add", "临时项"),
                    ProfileDelta("Hard_Constraints", "remove", "临时项"),
                    ProfileDelta("Current_Context", "remove", "不存在"),
                    ProfileDelta("Current_Context", "update", "在杭州", previous="早已不存在"),
                ],
                source_msg_ids=[1],
                created_at=int(now.timestamp()),
            )

        res = settle_profiles(cfg, commit_memory=commit_memory, clock=now.timestamp)
        assert res == SettlementResult("updated", 5, 5)
        assert q.pending() == []
        assert state["commits"] == 1
        assert state["db_writable_during_backup"] is True
        text = user.read_text(encoding="utf-8")
        assert "- 在杭州" in text
        assert "- 准备去上海" in text
        assert "临时项" not in text
        assert "[Hard_Constraints]" not in text


# ===========================================================================
# Group 3: Tool search cancel/error boundaries + LLM complete cache/adaptive + guardrails
# ===========================================================================


def test_openai_complete_prompt_cache_400_fallback_reasoning_reset_and_adaptive_floor(caplog):
    calls: list[dict] = []

    class _BadReq(Exception):
        def __init__(self, msg: str):
            super().__init__(msg)
            self.status_code = 400

    script: list[object] = [
        _BadReq("400 Bad Request: requires adaptive thinking (2013)"),
        _BadReq("400 Bad Request: unknown field cache_control"),
        SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="答复1", reasoning_content="内部思考", tool_calls=None))],
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20, total_tokens=120),
        ),
        SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="答复2", tool_calls=None))],
            usage=None,
        ),
    ]

    def create(**kwargs):
        calls.append(kwargs)
        item = script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    client = OpenAICompatClient(
        api_key="k", model="m", base_url="https://example.invalid/v1",
        client_factory=lambda **_: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))),
    )
    client.configure_main_chat(thinking_effort="medium", reasoning_debug=True, prompt_cache="both")

    messages = client.build_messages(
        system_instruction="SYS", history=[{"role": "user", "text": "h1"}], user_text="hi",
    )
    assert isinstance(messages[0]["content"], list)
    assert messages[0]["content"][0]["cache_control"] == {"type": "ephemeral"}

    with caplog.at_level(logging.DEBUG, logger="app.llm"):
        with main_chat_call_context(thinking_override="none"):
            text, tool_calls = client.complete(messages)
    assert text == "答复1" and tool_calls == []
    assert client.last_reasoning_seen is True
    assert "内部思考" in caplog.text
    assert calls[0]["reasoning_effort"] == "none"
    assert calls[1]["reasoning_effort"] == "low"
    assert "prompt_cache_key" in calls[1]["extra_body"]
    assert calls[2]["reasoning_effort"] == "low"
    assert "extra_body" not in calls[2]
    assert calls[2]["messages"][0]["content"] == "SYS"
    assert client._prompt_cache == "none"

    # Next call without override preserves configured "medium" tier and resets last_reasoning_seen.
    text2, _ = client.complete(client.build_messages(system_instruction="SYS", history=[], user_text="q"))
    assert text2 == "答复2"
    assert client.last_reasoning_seen is False
    assert calls[3]["reasoning_effort"] == "medium"


def test_tool_search_cancel_and_non_protocol_errors_never_fallback_to_plain_chat():
    class _Client:
        def __init__(self, script):
            self._script = list(script)
            self.chat_called = 0

        def build_messages(self, *, system_instruction, history, user_text):
            return [{"role": "user", "content": user_text}]

        def complete(self, messages, *, tools=None):
            item = self._script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        def chat(self, *, system_instruction, history, user_text):
            self.chat_called += 1
            return "fallback"

    # Pre-cancelled before complete()
    cancel = threading.Event()
    cancel.set()
    c1 = _Client([("never", [])])
    with main_chat_call_context(cancel=cancel):
        with pytest.raises(LLMError) as exc_info:
            run_tool_search(c1, system_instruction="S", history=[], user_text="U", executor=lambda q: "r")
    assert exc_info.value.kind == "cancelled"
    assert c1.chat_called == 0

    # Cancelled right before tool execution
    cancel2 = threading.Event()
    tool_ran = []

    def complete_then_cancel():
        cancel2.set()
        return ("", [{"id": "c1", "name": "web_search", "arguments": '{"query":"x"}'}])

    class _CancelMidway(_Client):
        def complete(self, messages, *, tools=None):
            return complete_then_cancel()

    c2 = _CancelMidway([])
    with main_chat_call_context(cancel=cancel2):
        with pytest.raises(LLMError) as exc_info:
            run_tool_search(c2, system_instruction="S", history=[], user_text="U", executor=lambda q: tool_ran.append(q) or "r")
    assert exc_info.value.kind == "cancelled"
    assert tool_ran == []
    assert c2.chat_called == 0

    # Non-protocol errors (401, 429, 503, timeout) propagate to caller instead of falling back.
    for err in (
        LLMError("401 Unauthorized", kind="auth"),
        LLMError("429 Rate Limit", kind="quota"),
        RuntimeError("503 Service Unavailable"),
        TimeoutError("request timed out"),
    ):
        c3 = _Client([err])
        with pytest.raises(type(err)):
            run_tool_search(c3, system_instruction="S", history=[], user_text="U", executor=lambda q: "r")
        assert c3.chat_called == 0


def test_parse_guarded_reply_rejects_unclosed_think_and_fallback_usage_logged(tmp_path, example_yaml_path, caplog):
    cfg_out = OutputCfg()
    assert parse_guarded_reply("<think>未闭合思考内容", cfg_out, log=False) is None
    assert parse_guarded_reply("<think>ok</think><think>第二段未闭合<bubble>hi</bubble>", cfg_out, log=False) is None
    assert parse_guarded_reply("<think>ok</think><bubble>正常回复</bubble>", cfg_out, log=False) == "正常回复"

    # Fallback active reads usage & reasoning_seen from fallback_client.
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "SOUL.md").write_text("S", encoding="utf-8")
    (mem / "USER.md").write_text("U", encoding="utf-8")
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    cfg = replace(
        cfg,
        models=replace(cfg.models, main_chat_thinking_effort="none"),
        logging=replace(cfg.logging, turn_diagnostics=True),
        fallback=replace(cfg.fallback, enabled=True, max_consecutive_failures=1),
    )
    raw_log = RawLog(mem / "raw_logs.jsonl", clock=lambda: 1_700_000_000)
    store = Store(tmp_path / "data" / "episodic.db", categories=cfg.pager.categories, clock=lambda: 1_700_000_000)
    embedder = FakeEmbedder(8)
    retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=lambda: 1_700_000_000)
    from app.context_builder import ContextBuilder

    builder = ContextBuilder(
        raw_log=raw_log, store=store, retriever=retriever, memory_dir=mem,
        timezone_name=cfg.timezone, clock=lambda: 1_700_000_000,
    )

    class _FailingMain:
        last_usage = {"prompt_tokens": 999}
        last_reasoning_seen = False

        def chat(self, **_kw):
            raise LLMError("main down")

    class _Fallback:
        last_usage = {"prompt_tokens": 123, "cached_tokens": 60, "total_tokens": 150}
        last_reasoning_seen = True

        def chat(self, **_kw):
            return "兜底回复"

    pager = SimpleNamespace(evict=lambda: None)
    core = CompanionCore(
        config=cfg, raw_log=raw_log, store=store, retriever=retriever,
        context_builder=builder, client=_FailingMain(), pager=pager, fallback_client=_Fallback(),
    )
    try:
        with caplog.at_level(logging.INFO, logger="app.core"):
            assert core.handle_turn("你好") == ["兜底回复"]
        records = [json.loads(r.getMessage()) for r in caplog.records if '"turn_usage"' in r.getMessage()]
        assert len(records) == 1
        assert records[0]["usage"] == _Fallback.last_usage
        assert records[0]["b6_reasoning_seen"] is True
    finally:
        store.close()


def test_openai_and_gemini_clients_close_safely():
    closed = []

    sdk_openai = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_: SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))], usage=None,
        ))),
        close=lambda: closed.append("openai"),
    )
    o = OpenAICompatClient(api_key="k", model="m", client_factory=lambda **_: sdk_openai)
    o.chat(system_instruction="S", history=[], user_text="U")
    o.close()
    o.close()
    assert closed == ["openai"]

    sdk_gemini = SimpleNamespace(
        models=SimpleNamespace(generate_content=lambda **_: SimpleNamespace(text="ok")),
        close=lambda: closed.append("gemini"),
    )
    g = GeminiClient(api_key="k", model="m", client_factory=lambda **_: sdk_gemini)
    g.chat(system_instruction="S", history=[], user_text="U")
    g.close()
    g.close()
    assert closed == ["openai", "gemini"]


# ===========================================================================
# Group 4: Pager, Redline, Concurrency, Runtime close, Reembed, ModHost, Wheel
# ===========================================================================


def test_pager_drain_short_circuits_empty_skips_google_probe_for_openai_and_enforces_2x_cap(tmp_path, example_yaml_path):
    mem = tmp_path / "memory"
    mem.mkdir()
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    cfg = replace(
        cfg,
        purify_backend=replace(cfg.purify_backend, kind="openai", max_attempts=1),
        window=replace(cfg.window, hard_limit_tokens=20, evict_target_tokens=8),
    )
    raw_log = RawLog(mem / "raw_logs.jsonl", clock=lambda: 1_700_000_000)
    store = Store(tmp_path / "data" / "episodic.db", categories=cfg.pager.categories, clock=lambda: 1_700_000_000)
    probes: list[bool] = []
    client = FakeClient([
        '```json\n[{"channel":"event","fact":"用户喜欢喝乌龙茶","category":"fact","importance":3,"ts":"2026-12-25"}]\n```',
        '[{"channel":"event","fact":"用户养了一只猫","category":"fact","importance":3,"ts":"2026-12-25"}]',
    ])
    pager = MemoryPager(
        raw_log=raw_log, store=store, embedder=FakeEmbedder(8), client=client,
        config=cfg, clock=lambda: 1_700_000_000, purify_instruction="p",
        probe=lambda: probes.append(True) or True,
        suppress_threshold_evict=lambda: True,
    )
    try:
        # Default redline is mounted!
        assert pager._redline is scan_redline
        # Empty pending archives short-circuits BEFORE probing.
        assert pager.periodic_drain() == (0, 0)
        assert probes == []

        # OpenAI backend with default probe skips daily-cloudcode-pa probe when pending archive exists.
        pager._probe = default_connectivity_probe
        archive_dir = mem / "archive"
        archive_dir.mkdir()
        (archive_dir / "1700000000.json").write_text(
            json.dumps({
                "archived_at": 1_700_000_000,
                "pending": True,
                "messages": [{"msg_id": 1, "ts": 1_700_000_000, "role": "user", "text": "我喜欢喝乌龙茶", "media_refs": []}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        assert pager.periodic_drain() == (1, 0)
        assert store.count() == 1

        # 2x hard_limit safety cap forces eviction even when suppress_threshold_evict returns True.
        raw_log.append("user", "今天聊了很多关于养猫和日常安排的话题" * 5)
        raw_log.append("assistant", "听起来很充实呢" * 3)
        raw_log.append("user", "是的，周末还打算整理房间")
        raw_log.append("assistant", "好呀")
        assert pager.window_tokens() >= 2 * cfg.window.hard_limit_tokens
        evicted = pager.evict()
        assert evicted.skipped is False and evicted.reason == "ok"
    finally:
        store.close()


def test_store_busy_timeout_and_concurrent_store_and_rawlog_access(tmp_path):
    store = Store(tmp_path / "db.sqlite", categories=("fact",))
    raw_log = RawLog(tmp_path / "raw_logs.jsonl", clock=lambda: 1_700_000_000)
    try:
        timeout_ms = store._require_open().execute("PRAGMA busy_timeout").fetchone()[0]
        assert timeout_ms == 15000
        errors: list[Exception] = []

        def worker(idx: int):
            try:
                for step in range(10):
                    raw_log.append("user", f"t{idx}-{step}")
                    store.set_state(f"k-{idx}-{step}", str(step))
                    assert store.get_state(f"k-{idx}-{step}") == str(step)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert errors == []
        assert len(raw_log.read_all()) == 40
    finally:
        store.close()


def test_runtime_close_abort_in_flight_cancels_immediately_and_closes_client(tmp_path, example_yaml_path, monkeypatch):
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "SOUL.md").write_text("静态人设", encoding="utf-8")
    (mem / "USER.md").write_text("静态画像", encoding="utf-8")
    (tmp_path / "data").mkdir()
    raw = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    raw["paths"] = {"memory_dir": "memory", "db_path": "data/episodic.db"}
    raw["api_keys"]["gemini"] = "k"
    raw["models"]["main_chat_thinking_effort"] = "none"
    raw["async_worker"].update(enabled=False, mod_jobs_enabled=False, git_commit_interval_seconds=0)
    raw["session_digest"]["enabled"] = True
    cfg_path = (tmp_path / "config.yaml").resolve()
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    started = threading.Event()
    cancelled_seen = threading.Event()
    closed = []

    class _BlockingClient:
        capabilities = frozenset()

        def chat(self, **_kw):
            started.set()
            cancel = getattr(llm._chat_request, "cancel", None)
            if cancel is not None and cancel.wait(5):
                cancelled_seen.set()
                raise LLMError("cancelled", kind="cancelled")
            return "too late"

        def close(self):
            closed.append("main")

    monkeypatch.setattr(cli_chat, "_default_client_factory", lambda *a, **k: _BlockingClient())
    monkeypatch.setattr(cli_chat, "AgyCliClient", lambda **k: FakeClient(["[]"]))
    monkeypatch.delenv("COMPANION_SESSION_DIGEST", raising=False)

    runtime = build_runtime(cfg_path, embedder=FakeEmbedder(8), base_window=0.01)
    assert runtime.timer_stop is not None
    assert runtime.digest_stop is not None
    runtime.coordinator.submit("你好")
    assert started.wait(5)
    runtime.close(abort_in_flight=True)
    assert cancelled_seen.is_set()
    assert closed == ["main"]
    assert runtime.core.store.closed


def test_ensure_embedding_lock_empty_store_auto_updates_unless_rebuilding(tmp_path):
    with Store(tmp_path / "db.sqlite", categories=("fact",)) as store:
        reembed.ensure_embedding_lock(store, "model-a", 4)
        assert (store.get_state("embedding_model"), store.get_state("embedding_dim")) == ("model-a", "4")

        # Empty store seamlessly adopts new model & dimension.
        reembed.ensure_embedding_lock(store, "model-b", 16)
        assert (store.get_state("embedding_model"), store.get_state("embedding_dim")) == ("model-b", "16")

        # Interrupted rebuild still refuses startup even when empty.
        store.set_state("embedding_rebuilding", "1")
        with pytest.raises(CoreError, match="上次向量重建未完成"):
            reembed.ensure_embedding_lock(store, "model-b", 16)


def test_mod_host_publish_thread_local_command_refresh_and_bundled_mods_fallback(tmp_path, example_yaml_path):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    cfg = replace(cfg, mod_host=replace(cfg.mod_host, enabled=True))
    host = ModHost(tmp_path, cfg)
    # Without <tmp_path>/mods, ModHost falls back to bundled mods/ and enables workspace bridge.
    assert host._explicit_mods_root is True
    assert host._mods_root == Path(config_mod.__file__).resolve().parent.parent / "mods"

    # Concurrent threads publishing the same event name must not drop each other.
    entered = threading.Barrier(2)
    received: list[tuple[int, str]] = []
    lock = threading.Lock()

    def on_event(name, payload):
        entered.wait(timeout=5)
        with lock:
            received.append((payload["tid"], name))

    host._modules["sub"] = SimpleNamespace(on_event=on_event)
    t1 = threading.Thread(target=host.publish, args=("pub1", "ping", {"tid": 1}))
    t2 = threading.Thread(target=host.publish, args=("pub2", "ping", {"tid": 2}))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert sorted(received) == [(1, "ping"), (2, "ping")]

    # dispatch_mod_command refreshes peer_state immediately after mod command execution.
    state_val = {"v": "before"}
    host._modules["demo"] = SimpleNamespace(exposed_state=lambda: dict(state_val))
    host._refresh_states()
    assert host.peer_state("demo") == {"v": "before"}

    def cmd_handler(arg: str) -> str:
        state_val["v"] = f"after:{arg}"
        return "done"

    host.register_host_command("/match", cmd_handler)
    assert host.dispatch_mod_command("/match", "x", is_admin=True) == "done"
    assert host.peer_state("demo") == {"v": "after:x"}
    host.close()


def test_wheel_find_repo_root_cwd_fallback_and_cli_qq_config_arg_and_gateway_snapshot_root(tmp_path, example_yaml_path, monkeypatch):
    # find_repo_root() falls back to cwd when markers absent from package parents and cwd/config.yaml exists.
    fake_pkg = tmp_path / "site-packages" / "app" / "config.py"
    fake_pkg.parent.mkdir(parents=True)
    fake_pkg.write_text("", encoding="utf-8")
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "config.yaml").write_text("timezone: Asia/Shanghai\n", encoding="utf-8")
    monkeypatch.setattr(config_mod, "__file__", str(fake_pkg))
    monkeypatch.chdir(ws)
    assert config_mod.find_repo_root() == ws.resolve()

    # cli_chat.main(["--config", ...]) and qq_bot.main(["--config", ...]) forward config_path and skip duplicate timers when async_worker.enabled=True.
    raw = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    raw["paths"] = {"memory_dir": "memory", "db_path": "data/episodic.db"}
    raw["qq"]["enabled"] = True
    raw["async_worker"]["enabled"] = True
    cfg_file = ws / "custom.yaml"
    cfg_file.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    loaded_cfg = load_config(cfg_file, repo_root=ws)

    seen_cli: dict = {}

    class _DummyStore:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    fake_core = SimpleNamespace(store=_DummyStore(), config=loaded_cfg, pager=SimpleNamespace(), _workspace_root=ws)
    monkeypatch.setattr(cli_chat, "build_core", lambda p=None: (seen_cli.setdefault("cfg", p), fake_core)[1])
    monkeypatch.setattr(cli_chat, "_configure_logging", lambda _: None)
    monkeypatch.setattr(cli_chat, "set_interactive", lambda _: None)
    monkeypatch.setattr(cli_chat, "_start_purify_drain_timer", lambda _: pytest.fail("duplicate timer must not start"))
    monkeypatch.setattr(cli_chat, "start_idle_digest", lambda *a, **k: pytest.fail("duplicate digest must not start"))
    monkeypatch.setattr(cli_chat, "AsyncWorker", lambda *a, **k: SimpleNamespace(start=lambda: None, stop=lambda: None))
    monkeypatch.setattr(cli_chat, "build_snapshot_service", lambda _c, root: seen_cli.setdefault("snap_root", root))
    monkeypatch.setattr(cli_chat, "run_repl", lambda *a, **k: None)
    assert cli_chat.main(["--config", str(cfg_file)]) == 0
    assert seen_cli["cfg"] == cfg_file.resolve()
    assert seen_cli["snap_root"] == ws.resolve()

    # qq_bot.main(["--config", ...]) skips duplicate timers when async_worker.enabled=True.
    seen_qq: dict = {}
    monkeypatch.setattr(qq_bot, "build_core", lambda p=None: (seen_qq.setdefault("cfg", p), fake_core)[1])
    monkeypatch.setattr(qq_bot, "_configure_logging", lambda _: None)
    monkeypatch.setattr(qq_bot, "_bind_profile_backup", lambda *a: None)
    monkeypatch.setattr(qq_bot, "_start_purify_drain_timer", lambda _: pytest.fail("duplicate timer must not start"))
    monkeypatch.setattr(qq_bot, "start_idle_digest", lambda *a, **k: pytest.fail("duplicate digest must not start"))
    monkeypatch.setattr(qq_bot, "AsyncWorker", lambda *a, **k: SimpleNamespace(start=lambda: None, stop=lambda: None))
    monkeypatch.setattr(qq_bot, "QQGateway", lambda *a: SimpleNamespace(coordinator=SimpleNamespace(is_busy=lambda: False), run=lambda: 0, stop=lambda: None))
    assert qq_bot.main(["--config", str(cfg_file)]) == 0
    assert seen_qq["cfg"] == cfg_file.resolve()

    # QQGateway derives snapshot root from workspace root, not Path(__file__).parents[2].
    snap_roots: list[Path] = []
    from app.adapters import qq_gateway as qq_gw_mod

    monkeypatch.setattr(
        qq_gw_mod, "build_snapshot_service",
        lambda _c, root: (snap_roots.append(Path(root)), SimpleNamespace(is_configured=False))[1],
    )
    gw = QQGateway(fake_core, loaded_cfg, ws_factory=lambda: None)
    try:
        assert snap_roots == [ws]
    finally:
        gw.coordinator.close()


def test_night_digest_channel_available_and_session_digest_lock_and_redline(tmp_path, example_yaml_path):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    host_loaded = SimpleNamespace(
        has_loaded=lambda name: name == "night_digest",
        _mod_openai_backend=lambda: False,
        _mod_backend=lambda: cfg.purify_backend,
    )
    # async_worker disabled -> False even if night_digest is loaded.
    cfg_off = replace(cfg, async_worker=replace(cfg.async_worker, enabled=False, mod_jobs_enabled=False))
    assert cli_chat._night_digest_channel_available(host_loaded, cfg_off) is False

    # async_worker enabled + purify_backend=openai without mod_backend=openai -> False!
    cfg_byok_mismatch = replace(
        cfg,
        async_worker=replace(cfg.async_worker, enabled=True),
        purify_backend=replace(cfg.purify_backend, kind="openai"),
    )
    host_mismatch = SimpleNamespace(
        has_loaded=lambda name: name == "night_digest",
        _mod_openai_backend=lambda: False,
        _mod_backend=lambda: cfg_byok_mismatch.purify_backend,
    )
    assert cli_chat._night_digest_channel_available(host_mismatch, cfg_byok_mismatch) is False

    # async_worker enabled + explicit mod_backend=openai + key -> True!
    cfg_byok_ok = replace(
        cfg_byok_mismatch,
        api_keys=replace(cfg.api_keys, gemini="sk-test"),
    )
    host_ok = SimpleNamespace(
        has_loaded=lambda name: name == "night_digest",
        _mod_openai_backend=lambda: True,
        _mod_backend=lambda: cfg_byok_ok.purify_backend,
    )
    assert cli_chat._night_digest_channel_available(host_ok, cfg_byok_ok) is True

    # build_digest_client wraps with RedlineGuardClient and blocks redline output.
    digest_cfg = replace(
        cfg,
        purify_backend=replace(cfg.purify_backend, kind="openai"),
        api_keys=replace(cfg.api_keys, gemini="k"),
        endpoints=replace(cfg.endpoints, gemini="https://example.invalid/v1"),
    )
    dclient = session_digest.build_digest_client(digest_cfg)
    assert isinstance(dclient, RedlineGuardClient)
    dclient._client = FakeClient(['"这里泄露了 sk-secret123456"'])
    with pytest.raises(LLMError) as exc_info:
        dclient.chat(system_instruction="S", history=[], user_text="U")
    assert exc_info.value.kind == "redline"

    # run_session_digest serializes concurrent calls via module lock.
    raw_log = RawLog(tmp_path / "raw_logs.jsonl", clock=lambda: 1_700_000_000)
    for idx in range(3):
        raw_log.append("user", f"消息 {idx}")
    active = 0
    max_active = 0
    lock = threading.Lock()

    class _SlowDigestClient:
        model = "fake"

        def chat(self, **_kw):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return '"正常的第三人称摘要"'

    fake_core = SimpleNamespace(
        config=replace(cfg, paths=replace(cfg.paths, memory_dir=str(tmp_path))),
        raw_log=raw_log,
    )
    results: list[str] = []
    t1 = threading.Thread(target=lambda: results.append(session_digest.run_session_digest(fake_core, client=_SlowDigestClient())))
    t2 = threading.Thread(target=lambda: results.append(session_digest.run_session_digest(fake_core, client=_SlowDigestClient())))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert max_active == 1
    assert sorted(results) == ["ok", "too_few_turns"]
