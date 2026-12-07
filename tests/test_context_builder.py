import re
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import pytest

from app import context_builder
from app.config import load_config
from app.context_builder import ContextBuildError, ContextBuilder, format_local_time, xml_escape
from app.embedder import FakeEmbedder, FastEmbedEmbedder
from app.llm import FakeClient, GeminiClient, OpenAICompatClient
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.store import Store

NOW = 1765082340
SOUL = "  soul & <voice>\n"
USER = "\nprofile > rules  "
QUERY = "current query"
FACT = "fact & <tag>"
EMPTY_RECALL = "<recalled_memories></recalled_memories>"


class GuardedEmbedder:
    def __init__(self):
        self.backend = FakeEmbedder()
        self.calls = []

    def embed(self, texts):
        if type(self.backend) is not FakeEmbedder:
            pytest.fail("context building must use only FakeEmbedder")
        self.calls.append(tuple(texts))
        return self.backend.embed(texts)


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "episodic.db", categories=("fact",), clock=lambda: NOW) as db:
        yield db


@pytest.fixture
def embedder():
    return GuardedEmbedder()


@pytest.fixture
def builder_args(tmp_path, example_yaml_path, store, embedder):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "SOUL.md").write_text(SOUL, encoding="utf-8")
    (memory / "USER.md").write_text(USER, encoding="utf-8")
    return {
        "raw_log": RawLog(tmp_path / "raw_logs.jsonl", clock=lambda: NOW),
        "store": store,
        "retriever": Retriever(
            store=store, embedder=embedder, retrieval_cfg=cfg.retrieval,
            clock=lambda: NOW, anchor_phrases=((), ()),
        ),
        "memory_dir": memory,
        "timezone_name": "Asia/Shanghai",
        "clock": lambda: NOW,
    }


def add_matching_memory(store, embedder, query=QUERY):
    vector = embedder.backend.embed([query])[0]
    return store.insert(FACT, vector, memory_id="m1")


def test_build_passes_mark_accessed_flag(builder_args):
    calls = []

    def search(text, **kwargs):
        calls.append((text, kwargs))
        return []

    builder = ContextBuilder(**(builder_args | {"retriever": SimpleNamespace(search=search)}))
    builder.build("x")
    builder.build("x", mark_accessed=False)
    assert calls == [("x", {"mark_accessed": True}), ("x", {"mark_accessed": False})]


def test_system_instruction_byte_identical_across_turns(builder_args, store, embedder):
    memory_id = add_matching_memory(store, embedder)
    times = iter((NOW, NOW + 86400))
    builder = ContextBuilder(**(builder_args | {"clock": lambda: next(times)}))

    first = builder.build(QUERY)
    store.delete(memory_id)
    second = builder.build(QUERY)

    assert first.recalled_ids == (memory_id,)
    assert second.recalled_ids == ()
    assert "2025-12-07 12:39:00" in first.user_text
    assert "2025-12-08 12:39:00" in second.user_text
    si = first.system_instruction
    assert si.encode("utf-8") == second.system_instruction.encode("utf-8")
    assert si is second.system_instruction is builder.system_instruction
    assert not re.search(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}", si)
    assert "recalled_memories" not in si
    assert "turn_context" not in si


def test_system_instruction_contains_soul_and_profile_once(builder_args):
    si = ContextBuilder(**builder_args).build(QUERY).system_instruction
    root = ET.fromstring(f"<root>{si}</root>")
    assert [child.tag for child in root] == ["soul", "user_profile"]
    assert root.find("soul").text == "\n" + SOUL + "\n"
    assert root.find("user_profile").text == "\n" + USER + "\n"
    assert si == f"<soul>\n{xml_escape(SOUL)}\n</soul>\n<user_profile>\n{xml_escape(USER)}\n</user_profile>"


def test_dynamic_blocks_prepend_last_user_only(builder_args, store, embedder):
    raw_log = builder_args["raw_log"]
    raw_log.append("user", "earlier <question>")
    raw_log.append("assistant", "earlier answer & follow-up")
    text = "what < now & today >"
    raw_log.append("user", text)
    memory_id = add_matching_memory(store, embedder, text)

    ctx = ContextBuilder(**builder_args).build(text)

    assert ctx.history == [
        {"role": "user", "text": "earlier <question>"},
        {"role": "assistant", "text": "earlier answer & follow-up"},
    ]
    for item in ctx.history:
        assert "<recalled_memories>" not in item["text"]
        assert "<turn_context>" not in item["text"]
    assert ctx.user_text.startswith("<recalled_memories>")
    assert "</recalled_memories>\n<turn_context>" in ctx.user_text
    assert ctx.user_text.endswith(f"</turn_context>\n{xml_escape(text)}")
    assert ctx.recalled_ids == (memory_id,)


def test_history_cursor_boundaries(builder_args, store):
    raw_log = builder_args["raw_log"]
    messages = [
        raw_log.append(role, f"message {i}")
        for i, role in enumerate(("user", "assistant") * 3, start=1)
    ]
    builder = ContextBuilder(**builder_args)

    for cursor, expected_ids in ((0, (1, 2, 3, 4, 5, 6)), (6, ()), (3, (4, 5, 6))):
        store.set_active_cursor(cursor)
        ctx = builder.build(QUERY)
        assert ctx.cursor == cursor
        assert ctx.window_msg_ids == expected_ids
        assert all(msg_id > cursor for msg_id in ctx.window_msg_ids)
        assert ctx.history == [
            {"role": messages[msg_id - 1].role, "text": messages[msg_id - 1].text}
            for msg_id in expected_ids
        ]


def test_empty_recall_keeps_header_unchanged(builder_args, store, embedder):
    memory_id = add_matching_memory(store, embedder)
    builder = ContextBuilder(**builder_args)
    with_recall = builder.build(QUERY)
    assert with_recall.recalled_ids == (memory_id,)
    assert EMPTY_RECALL not in with_recall.user_text

    store.delete(memory_id)
    assert store.count() == 0
    without_recall = builder.build(QUERY)
    assert without_recall.recalled_ids == ()
    assert without_recall.user_text.startswith(EMPTY_RECALL)
    assert without_recall.system_instruction.encode("utf-8") == with_recall.system_instruction.encode("utf-8")


def test_all_xml_tags_closed_and_whitelisted(builder_args, store, embedder):
    builder_args["raw_log"].append("assistant", "earlier <answer> & context")
    add_matching_memory(store, embedder)
    ctx = ContextBuilder(**builder_args).build(QUERY)

    history = "".join(escape(item["text"]) for item in ctx.history)
    root = ET.fromstring(f"<root>{ctx.system_instruction}{history}{ctx.user_text}</root>")
    assert {node.tag for node in root.iter()} == {
        "root", "soul", "user_profile", "recalled_memories", "turn_context",
    }
    assert root.find("recalled_memories").text == f"\n- {FACT}\n"


def test_zero_network_zero_llm(builder_args, embedder, monkeypatch):
    client = FakeClient(["never"])

    def chat_spy(_self, **kwargs):
        return client.chat(**kwargs)

    def forbid_real_embedding(*args, **kwargs):
        pytest.fail("real embedding is forbidden during context building")

    monkeypatch.setattr(GeminiClient, "chat", chat_spy)
    monkeypatch.setattr(OpenAICompatClient, "chat", chat_spy)
    monkeypatch.setattr(FastEmbedEmbedder, "embed", forbid_real_embedding)
    embedder.calls.clear()

    ContextBuilder(**builder_args).build(QUERY)

    assert client.calls == 0
    assert embedder.calls == [(QUERY,)]


def test_turn_context_uses_local_timezone(builder_args):
    expected = "2025-12-07 12:39:00 星期日"
    assert format_local_time(NOW, "Asia/Shanghai") == expected
    ctx = ContextBuilder(**builder_args).build(QUERY)
    root = ET.fromstring(f"<root>{ctx.user_text}</root>")
    assert root.find("turn_context").text == f"\n当前时间：{expected}\n"
    with pytest.raises(ContextBuildError, match="invalid timezone"):
        format_local_time(NOW, "Not/AZone")


def test_xml_escape_in_dynamic_text(builder_args):
    text = "a < b & c > d"
    ctx = ContextBuilder(**builder_args).build(text)
    assert ctx.user_text.endswith("a &lt; b &amp; c &gt; d")
    root = ET.fromstring(f"<root>{ctx.user_text}</root>")
    assert root.find("turn_context").tail == "\n" + text
    user_node_text = ctx.user_text.rsplit("\n", 1)[-1]
    assert ET.fromstring(f"<text>{user_node_text}</text>").text == text


def test_soul_user_file_read_once(builder_args, monkeypatch):
    profile_paths = {builder_args["memory_dir"] / name for name in ("SOUL.md", "USER.md")}
    reads = Counter()
    read_text = Path.read_text

    def count_reads(path, *args, **kwargs):
        if path in profile_paths:
            reads[path] += 1
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", count_reads)
    builder = ContextBuilder(**builder_args)
    for _ in range(3):
        builder.build(QUERY)
    assert reads == Counter({path: 1 for path in profile_paths})


def test_missing_soul_file_raises(builder_args):
    (builder_args["memory_dir"] / "SOUL.md").unlink()
    with pytest.raises(ContextBuildError, match="SOUL\\.md"):
        ContextBuilder(**builder_args)


def test_no_print_no_third_party_logging():
    source = Path(context_builder.__file__).read_text(encoding="utf-8")
    for forbidden in ("print(", "loguru", "structlog", "logbook"):
        assert forbidden not in source


def test_history_has_no_media_refs_key(builder_args):
    raw_log = builder_args["raw_log"]
    raw_log.append("user", "attached an image", media_refs=["fixture.png"])
    raw_log.append("assistant", "image received")
    ctx = ContextBuilder(**builder_args).build(QUERY)
    assert len(ctx.history) == 2
    assert all(set(item) == {"role", "text"} for item in ctx.history)
