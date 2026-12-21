import inspect
import json
import logging
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import pytest

from app import context_builder
from app.config import load_config
from app.context_builder import (
    ContextBuildError,
    ContextBuilder,
    format_gap,
    format_local_time,
    format_session_summaries,
    load_session_summaries,
    xml_escape,
)
from app.embedder import FakeEmbedder, FastEmbedEmbedder
from app.llm import FakeClient, GeminiClient, OpenAICompatClient
from app.media import HISTORY_MEDIA_PLACEHOLDER
from app.rawlog import RawLog
from app.retrieval import Hit, Retriever
from app.store import Store

NOW = 1765082340
SOUL = "  soul <voice>v</voice>\n<protocol>x &amp; y</protocol>"
USER = "\nprofile > rules <examples>e</examples> "
QUERY = "current query"
FACT = "fact & <tag>"
EMPTY_RECALL = "<recalled_memories></recalled_memories>"
PACE_REMINDER = (
    "回复节奏：简短回应或收尾直接 1 条（不用 |||），日常 1~2 条为主，仅在需要展开或分步解释时才用 3 条。"
)
USER_PREFIX = re.compile(r"^\[(\d{2}-\d{2} \d{2}:\d{2})(?: · 距上一条 ([^\]]+))?\] ", re.DOTALL)


def user_stamp(ts, tz="Asia/Shanghai"):
    """The immutable prefix a *user* history row carries, computed independently of the module."""
    return f"[{datetime.fromtimestamp(ts, ZoneInfo(tz)):%m-%d %H:%M}] "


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


def turn_context_lines(user_text):
    root = ET.fromstring(f"<root>{user_text}</root>")
    return root.find("turn_context").text.split("\n")[1:-1]


_COUNTER = iter(range(1, 10_000))


def make_builder(builder_args, rows, *, now=NOW, tz="Asia/Shanghai", turn_diagnostics=False):
    """A builder over a fresh log seeded with ``(role, text, ts)`` rows, whose clock returns ``now``."""
    stamps = iter(ts for _, _, ts in rows)
    # A fresh file per builder: RawLog.append only ever appends, so reusing one path would stack seeds.
    path = builder_args["raw_log"].path.with_name(f"seeded-{next(_COUNTER)}.jsonl")
    raw_log = RawLog(path, clock=lambda: next(stamps))
    messages = [raw_log.append(role, text) for role, text, _ in rows]
    builder = ContextBuilder(**(builder_args | {
        "raw_log": raw_log, "timezone_name": tz, "clock": lambda: now, "turn_diagnostics": turn_diagnostics,
    }))
    return builder, messages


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
    # Trusted static documents are spliced verbatim: nested tags survive, nothing is escaped.
    assert root.find("soul").text == "\n  soul "
    assert root.find("soul/voice").text == "v" and root.find("soul/protocol").text == "x & y"
    assert "".join(root.find("user_profile").itertext()) == "\n\nprofile > rules e \n"
    assert root.find("user_profile").text == "\n\nprofile > rules "
    assert root.find("user_profile/examples").text == "e"
    assert si == f"<soul>\n{SOUL}\n</soul>\n<user_profile>\n{USER}\n</user_profile>"


def test_dynamic_blocks_prepend_last_user_only(builder_args, store, embedder):
    raw_log = builder_args["raw_log"]
    raw_log.append("user", "earlier <question>")
    raw_log.append("assistant", "earlier answer & follow-up")
    text = "what < now & today >"
    raw_log.append("user", text)
    memory_id = add_matching_memory(store, embedder, text)

    ctx = ContextBuilder(**builder_args).build(text)

    assert ctx.history == [
        {"role": "user", "text": user_stamp(NOW) + "earlier <question>"},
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
            {"role": message.role, "text": user_stamp(message.ts) + message.text if message.role == "user" else message.text}
            for message in map(messages.__getitem__, (msg_id - 1 for msg_id in expected_ids))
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
        "voice", "protocol", "examples",  # nested tags that live inside the trusted static SOUL / USER
    }
    assert root.find("recalled_memories").text == f"\n- {FACT}\n"
    assert root.find("soul/protocol").text == "x & y" and root.find("user_profile/examples").text == "e"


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
    # Empty log: no previous message, so no silence line — only the time line and the pace reminder.
    assert root.find("turn_context").text == f"\n当前时间：{expected}\n{PACE_REMINDER}\n"
    assert len(root.find("turn_context")) == 0  # still a plain text node
    for formatter in (format_local_time, context_builder.format_history_stamp):
        with pytest.raises(ContextBuildError, match="invalid timezone"):
            formatter(NOW, "Not/AZone")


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


SEEDED_ROLES = ("user", "assistant", "user", "assistant", "user")


def _seed_alternating(raw_log, count=5):
    return [raw_log.append(role, f"t{i}") for i, role in enumerate(SEEDED_ROLES[:count], start=1)]


def _history_pairs(ctx):
    return [(item["role"], item["text"]) for item in ctx.history]


def _seed_pairs(k, ts=NOW):
    """Expected history for the first k seeded rows; the window ends on an assistant row, so all of
    them are history and only user rows carry the stamp (all ts equal → no silence marker)."""
    return [(role, f"{user_stamp(ts)}t{i}" if role == "user" else f"t{i}")
            for i, role in enumerate(SEEDED_ROLES, start=1) if i <= k]


def _truncated_builder(builder_args, tmp_path, k, clock=lambda: NOW):
    """A second builder over a log that physically holds only rows with msg_id <= k."""
    directory = tmp_path / f"truncated-{k}"
    directory.mkdir()
    truncated_log = RawLog(directory / "raw_logs.jsonl", clock=clock)
    for i, role in enumerate(SEEDED_ROLES, start=1):
        if i <= k:
            truncated_log.append(role, f"t{i}")
    return ContextBuilder(**(builder_args | {"raw_log": truncated_log}))


def test_build_last_msg_id_default_is_equivalent_to_omitted(builder_args):
    raw_log = builder_args["raw_log"]
    _seed_alternating(raw_log)
    builder = ContextBuilder(**builder_args)
    before = raw_log.path.read_bytes()

    explicit = builder.build(QUERY, last_msg_id=None)
    omitted = builder.build(QUERY)

    assert explicit == omitted
    assert explicit.window_msg_ids == omitted.window_msg_ids == (1, 2, 3, 4, 5)
    assert explicit.system_instruction is omitted.system_instruction is builder.system_instruction
    assert raw_log.path.read_bytes() == before


@pytest.mark.parametrize("k", [0, 1, 2, 3, 4, 5, 9])
def test_build_last_msg_id_equals_physically_truncated_log(builder_args, tmp_path, k):
    _seed_alternating(builder_args["raw_log"])
    full_builder = ContextBuilder(**builder_args)
    truncated_builder = _truncated_builder(builder_args, tmp_path, k)

    filtered = full_builder.build(QUERY, last_msg_id=k)
    physical = truncated_builder.build(QUERY)

    assert filtered == physical
    assert filtered.system_instruction is full_builder.system_instruction
    assert physical.system_instruction is truncated_builder.system_instruction
    assert all(msg_id <= k for msg_id in filtered.window_msg_ids)


def test_build_last_msg_id_equals_physically_truncated_log_with_staggered_timestamps(builder_args, tmp_path):
    # Same equivalence, but with real silence gaps in the log: the "previous message" used for both
    # the history marker and the <turn_context> line must be the predecessor inside the *filtered*
    # window, not the physical neighbour in the full log.
    # (t3 is 65 min after t2 → history marker; the last row sits 3 h before NOW → turn_context line.)
    offsets = (-3 * 3600 - 130 - 3600 - 60, -3 * 3600 - 130 - 3600, -3 * 3600 - 130, -3 * 3600, -60)
    stamps = iter(NOW + o for o in offsets)  # one shared iterator: each append consumes the next ts
    builder_args = builder_args | {"raw_log": RawLog(builder_args["raw_log"].path, clock=lambda: next(stamps))}
    _seed_alternating(builder_args["raw_log"])
    full_builder = ContextBuilder(**builder_args)
    for k in range(0, 6):
        stamps = iter(NOW + o for o in offsets)
        truncated_builder = _truncated_builder(builder_args, tmp_path, k, clock=lambda: next(stamps))
        assert full_builder.build(QUERY, last_msg_id=k) == truncated_builder.build(QUERY)
    ctx = full_builder.build(QUERY, last_msg_id=4)
    rows = builder_args["raw_log"].read_all()
    assert _history_pairs(ctx) == [
        ("user", f"{user_stamp(rows[0].ts)}t1"),
        ("assistant", "t2"),
        ("user", f"{user_stamp(rows[2].ts)[:-2]} · 距上一条 {format_gap(rows[2].ts - rows[1].ts)}] t3"),
        ("assistant", "t4"),
    ]
    assert turn_context_lines(ctx.user_text) == [
        f"当前时间：{format_local_time(NOW, 'Asia/Shanghai')}",
        f"上一条消息：{user_stamp(rows[3].ts)[1:-2]}（今天）",
        f"距上一条消息：{format_gap(NOW - rows[3].ts)}",
        PACE_REMINDER,
    ]


def test_build_last_msg_id_shapes_on_user_and_assistant_rows(builder_args):
    raw_log = builder_args["raw_log"]
    messages = _seed_alternating(raw_log)
    builder = ContextBuilder(**builder_args)

    at_user = builder.build(QUERY, last_msg_id=3)
    assert at_user.window_msg_ids == (1, 2, 3)
    assert _history_pairs(at_user) == _seed_pairs(2)
    assert at_user.user_text.rsplit("\n", 1)[-1] == xml_escape("t3")
    assert messages[2].text == "t3"

    at_assistant = builder.build(QUERY, last_msg_id=4)
    assert at_assistant.window_msg_ids == (1, 2, 3, 4)
    assert _history_pairs(at_assistant) == _seed_pairs(4)
    assert at_assistant.user_text.rsplit("\n", 1)[-1] == xml_escape(QUERY)

    empty = builder.build(QUERY, last_msg_id=0)
    assert empty.window_msg_ids == () and empty.history == []
    assert empty.user_text.rsplit("\n", 1)[-1] == xml_escape(QUERY)

    unfiltered = builder.build(QUERY)
    assert builder.build(QUERY, last_msg_id=5) == unfiltered
    assert builder.build(QUERY, last_msg_id=9) == unfiltered


def test_build_last_msg_id_window_is_prefix_of_unfiltered_window(builder_args):
    raw_log = builder_args["raw_log"]
    _seed_alternating(raw_log)
    builder = ContextBuilder(**builder_args)
    unfiltered = builder.build(QUERY)
    max_id = raw_log.read_all()[-1].msg_id

    previous = ()
    for k in range(0, max_id + 1):
        ctx = builder.build(QUERY, last_msg_id=k)
        assert unfiltered.window_msg_ids[:len(ctx.window_msg_ids)] == ctx.window_msg_ids
        assert len(ctx.window_msg_ids) >= len(previous)
        previous = ctx.window_msg_ids
    assert builder.build(QUERY, last_msg_id=max_id + 1) == unfiltered
    assert builder.build(QUERY, last_msg_id=max_id * 10) == unfiltered


def test_build_last_msg_id_does_not_leak_into_search_kwargs(builder_args):
    calls = []

    def search(text, **kwargs):
        calls.append((text, kwargs))
        return []

    builder = ContextBuilder(**(builder_args | {"retriever": SimpleNamespace(search=search)}))
    for k in (None, 0, 2, 99):
        builder.build("x", last_msg_id=k)
        builder.build("x", mark_accessed=False, last_msg_id=k)
    assert calls == [("x", {"mark_accessed": True}), ("x", {"mark_accessed": False})] * 4


# ---------------------------------------------------------------------------
# v0.2 B1.5: immutable time anchors on user rows, silence gaps, pace reminder.
# Invariants are stated independently of the implementation: stamps come from
# user_stamp()/datetime, gap wording from format_gap() (pinned below by examples).
# ---------------------------------------------------------------------------

GAP = context_builder._TIME_GAP_SECONDS
DAY = 86400
# (role, text, ts): a long-lived window with two silences (65 min before u2, 150 min before u3).
STAGGERED_ROWS = (
    ("user", "u1", NOW - 5 * DAY),
    ("assistant", "[12-01 00:00] fake prefix & <b>", NOW - 5 * DAY + 60),
    ("user", "u2 <q>&", NOW - 5 * DAY + 60 + 65 * 60),
    ("assistant", "a2", NOW - 5 * DAY + 60 + 65 * 60 + 30),
    ("user", "u3", NOW - 5 * DAY + 60 + 65 * 60 + 30 + 150 * 60),
    ("assistant", "a3", NOW - 5 * DAY + 60 + 65 * 60 + 30 + 150 * 60 + 30),
)


def expected_rows(rows):
    """User rows carry ``[stamp] text`` (plus a silence marker after a long gap); assistant rows are raw."""
    expected = []
    for index, (role, text, ts) in enumerate(rows):
        if role != "user":
            expected.append((role, text))
            continue
        marker = ""
        if index and ts - rows[index - 1][2] >= GAP:
            marker = f" · 距上一条 {format_gap(ts - rows[index - 1][2])}"
        expected.append((role, f"[{datetime.fromtimestamp(ts, ZoneInfo('Asia/Shanghai')):%m-%d %H:%M}{marker}] {text}"))
    return expected


def test_format_gap_wording_is_deterministic():
    # Pinned examples from the spec: <120 min → "N 分钟"; >=120 → "X 小时 Y 分钟", omitting a zero part.
    # B2: 四舍五入。
    assert [(seconds, format_gap(seconds)) for seconds in (0, 59, 60, 119 * 60 + 59, 120 * 60, 120 * 60 + 59,
                                                            150 * 60, 2 * 3600, 25 * 3600)] == [
        (0, "0 分钟"), (59, "1 分钟"), (60, "1 分钟"), (119 * 60 + 59, "2 小时"),
        (120 * 60, "2 小时"), (120 * 60 + 59, "2 小时 1 分钟"), (150 * 60, "2 小时 30 分钟"),
        (2 * 3600, "2 小时"), (25 * 3600, "25 小时"),
    ]
    assert format_gap(GAP) == "20 分钟"


def test_history_role_isolation_user_stamped_assistant_verbatim(builder_args):
    # A: every user row matches the stamp grammar and equals its original text once the prefix is stripped;
    #    assistant rows are byte-identical, never start with "[" and never carry a marker.
    builder, messages = make_builder(builder_args, STAGGERED_ROWS)
    ctx = builder.build("current turn")

    assert _history_pairs(ctx) == expected_rows(STAGGERED_ROWS)
    for item, message in zip(ctx.history, messages, strict=True):
        assert set(item) == {"role", "text"} and item["role"] == message.role
        if message.role == "user":
            match = USER_PREFIX.match(item["text"])
            assert match, item["text"]
            assert item["text"][match.end():] == message.text
            assert match.group(1) == user_stamp(message.ts)[1:-2]
        else:
            # Byte-for-byte untouched — even for the adversarial row that already looks timestamped.
            assert item["text"] == message.text
            if not message.text.startswith("["):
                assert not item["text"].startswith("[")
            if "距上一条" not in message.text:
                assert "距上一条" not in item["text"]
    # The first window row has no predecessor: it gets a stamp but never a marker, however old it is.
    assert ctx.history[0]["text"] == user_stamp(STAGGERED_ROWS[0][2]) + "u1"


@pytest.mark.parametrize("offset, marker", [
    (GAP - 1, None),            # 19:59 → below threshold
    (GAP, "20 分钟"),           # exactly 20:00 → threshold is inclusive
    (GAP + 59, "21 分钟"),      # B2: 四舍五入。
    (150 * 60, "2 小时 30 分钟"),
    (120 * 60, "2 小时"),
])
def test_silence_gap_threshold_boundary_in_history_and_turn_context(builder_args, offset, marker):
    # B: history marker (curr.ts - prev.ts) and <turn_context> line (now - prev.ts) share the same
    #    threshold (>= 20 min, inclusive) and the same wording; below it the whole line is absent.
    rows = (("user", "first", NOW - offset - 3600), ("assistant", "reply", NOW - offset), ("user", "second", NOW))
    builder, _ = make_builder(builder_args, rows, now=NOW)
    ctx = builder.build("second")

    history_marker = f" · 距上一条 {marker}" if marker else ""
    assert _history_pairs(ctx) == [
        ("user", user_stamp(rows[0][2]) + "first"),
        ("assistant", "reply"),
    ]
    # The window ends on "second" (this turn's input). Its predecessor is "reply": both the history
    # marker (second.ts - reply.ts) and the <turn_context> line (now - reply.ts) equal `offset`, so they
    # must agree on the inclusive threshold and on the wording; below it the whole line is absent.
    assert ctx.user_text.endswith("</turn_context>\nsecond")
    context_line = f"距上一条消息：{marker}" if marker else None
    assert turn_context_lines(ctx.user_text) == [
        f"当前时间：{format_local_time(NOW, 'Asia/Shanghai')}",
        f"上一条消息：{user_stamp(rows[1][2])[1:-2]}（今天）", *([context_line] if context_line else []), PACE_REMINDER,
    ]
    assert ("距上一条消息：" in ctx.user_text) == (offset >= GAP)
    # Make "second" a history row (append a later assistant reply): same gap, now spelled in the history.
    builder, _ = make_builder(builder_args, rows + (("assistant", "ack", NOW),), now=NOW)
    ctx = builder.build("current")
    assert _history_pairs(ctx) == [
        ("user", user_stamp(rows[0][2]) + "first"),
        ("assistant", "reply"),
        ("user", f"{user_stamp(NOW)[:-2]}{history_marker}] second"),
        ("assistant", "ack"),
    ]
    assert turn_context_lines(ctx.user_text) == [
        f"当前时间：{format_local_time(NOW, 'Asia/Shanghai')}", "上一条消息：12-07 12:39（今天）", PACE_REMINDER,
    ]


def test_turn_context_gap_line_uses_previous_row_and_threshold(builder_args):
    # B (turn_context side): prev = window[-2] when the window ends on the user row, else window[-1].
    base = NOW - 10_000
    ends_on_assistant = (
        ("user", "q", base - 3 * 3600), ("assistant", "a", base - 3 * 3600 + 60),
        ("assistant", "late reply", NOW - GAP),
    )
    builder, _ = make_builder(builder_args, ends_on_assistant, now=NOW)
    assert turn_context_lines(builder.build("current").user_text)[1:3] == [
        "上一条消息：12-07 12:19（今天）", "距上一条消息：20 分钟",
    ]

    builder, _ = make_builder(builder_args, ends_on_assistant, now=NOW - 1)
    assert turn_context_lines(builder.build("current").user_text) == [
        f"当前时间：{format_local_time(NOW - 1, 'Asia/Shanghai')}",
        "上一条消息：12-07 12:19（今天）", PACE_REMINDER,
    ]

    # Window of a single user row (that row *is* the input) and empty window: no previous row → no line.
    for rows in ((("user", "only", NOW - 30 * DAY),), ()):
        builder, _ = make_builder(builder_args, rows, now=NOW)
        ctx = builder.build("current")
        assert ctx.history == []
        assert turn_context_lines(ctx.user_text) == [f"当前时间：{format_local_time(NOW, 'Asia/Shanghai')}", PACE_REMINDER]


@pytest.mark.parametrize(("now", "prev", "expected_anchor", "gap_line"), [
    ("2025-12-07T00:10:00+08:00", "2025-12-07T00:09:00+08:00", "12-07 00:09（今天）", None),
    ("2025-12-07T00:10:00+08:00", "2025-12-06T23:55:00+08:00", "12-06 23:55（昨天）", None),
    ("2025-12-07T00:10:00+08:00", "2025-12-04T23:55:00+08:00", "12-04 23:55（3 天前）", "48 小时 15 分钟"),
    ("2025-12-07T00:10:00+08:00", "2025-12-07T00:11:00+08:00", "12-07 00:11", None),
    ("2026-01-01T00:10:00+08:00", "2025-12-31T23:50:00+08:00", "12-31 23:50", "20 分钟"),
    ("2025-12-07T00:10:00+08:00", None, None, None),
], ids=["today", "yesterday", "three-local-days", "clock-rollback", "year-boundary", "first-turn"])
def test_turn_context_previous_message_local_day(builder_args, now, prev, expected_anchor, gap_line):
    now_ts = int(datetime.fromisoformat(now).timestamp())
    rows = [("user", "current", now_ts)]
    if prev is not None:
        rows.insert(0, ("assistant", "previous", int(datetime.fromisoformat(prev).timestamp())))
    builder, _ = make_builder(builder_args, rows, now=now_ts)
    ctx = builder.build("current")

    expected_lines = [f"当前时间：{format_local_time(now_ts, 'Asia/Shanghai')}"]
    if expected_anchor is not None:
        expected_lines.append(f"上一条消息：{expected_anchor}")
    if gap_line is not None:
        expected_lines.append(f"距上一条消息：{gap_line}")
    assert turn_context_lines(ctx.user_text) == [*expected_lines, PACE_REMINDER]
    assert ctx.system_instruction.encode("utf-8") == f"<soul>\n{SOUL}\n</soul>\n<user_profile>\n{USER}\n</user_profile>".encode("utf-8")


@pytest.mark.parametrize(("cursor", "expected_window", "gap_seconds"), [
    (1, (2, 3), 901), (4, (), None),
])
def test_turn_diagnostics_logs_one_json_record_without_changing_prompt(
    builder_args, store, embedder, monkeypatch, caplog, cursor, expected_window, gap_seconds,
):
    memory_id = add_matching_memory(store, embedder)
    store.set_active_cursor(cursor)
    raw_log = builder_args["raw_log"]
    stamps = iter((NOW - 1200, NOW - 901, NOW - 150, NOW - 140))
    raw_log = RawLog(raw_log.path, clock=lambda: next(stamps))
    for role, text in (("user", "past"), ("assistant", "answer"), ("user", QUERY), ("assistant", "after cut")):
        raw_log.append(role, text)
    args = builder_args | {"raw_log": raw_log}
    old_log = raw_log.path.read_bytes()
    log_spy = Mock(wraps=context_builder.logger)
    monkeypatch.setattr(context_builder, "logger", log_spy)
    caplog.set_level(logging.INFO, logger="app.context_builder")

    disabled = ContextBuilder(**args).build(QUERY, mark_accessed=False, last_msg_id=3)
    assert log_spy.mock_calls == []
    assert not caplog.records
    builder = ContextBuilder(**args, turn_diagnostics=True)
    # Expected diagnostics are derived from observable facts rather than hard-coded guesses: the same
    # retriever, the same query and mark_accessed=False reproduce both the hits and the trace flags.
    probe_hits = builder._retriever.search(QUERY, mark_accessed=False)
    trace = {}
    builder._retriever.search(QUERY, mark_accessed=False, trace=trace)
    expected_channels = {
        channel: sum(1 for hit in probe_hits if hit.channel == channel)
        for channel in ("recent", "far", "decision", "neighbor", "glossary")
    }
    summary_rows = load_session_summaries(builder_args["memory_dir"] / "session_summaries.jsonl")
    for turn in (1, 2):
        enabled = builder.build(QUERY, mark_accessed=False, last_msg_id=3)
        assert enabled == disabled  # The full prompt and metadata are unchanged.
        assert enabled.window_msg_ids == expected_window and enabled.recalled_ids == (memory_id,)
        assert len(log_spy.mock_calls) == len(caplog.records) == turn
        record = caplog.records[-1]
        assert record.name == "app.context_builder" and record.levelno == logging.INFO
        message = record.getMessage()
        assert len(message.splitlines()) == 1
        window_ids = set(enabled.window_msg_ids)
        expected_summary_count = len([
            row for row in summary_rows
            if not (row["first_msg_id"] in window_ids and row["last_msg_id"] in window_ids)
        ])
        assert json.loads(message) == {
            "window_first": expected_window[0] if expected_window else None,
            "window_last": expected_window[-1] if expected_window else None,
            "window_count": len(expected_window),
            "cursor": cursor,
            "recalled_ids": list(enabled.recalled_ids),
            "gap_seconds": gap_seconds,
            "recalled_channels": expected_channels,
            "session_summary_count": expected_summary_count,
            "recall_hit": trace["recall_hit"],
            "decision_hit": trace["decision_hit"],
            "glossary_fts_count": trace["glossary_fts_count"],
        }
        for ctx in (enabled, disabled):
            assert '"window_count"' not in ctx.user_text + ctx.system_instruction
    assert raw_log.path.read_bytes() == old_log
    assert store.get(memory_id).access_count == 0


def test_history_prefix_is_invariant_to_now_but_turn_context_is_not(builder_args):
    # C: KV-cache prefix invariance — history depends only on stored ts, never on now.
    builder, _ = make_builder(builder_args, STAGGERED_ROWS)
    prev_ts = STAGGERED_ROWS[-1][2]
    builder._clock = lambda: prev_ts + 3 * DAY
    far = builder.build("current turn")
    builder._clock = lambda: prev_ts + 10 * 60
    near = builder.build("current turn")
    builder._clock = lambda: prev_ts + 20 * 60
    edge = builder.build("current turn")

    texts = lambda ctx: [item["text"] for item in ctx.history]  # noqa: E731
    assert texts(far) == texts(near) == texts(edge) == [text for _, text in expected_rows(STAGGERED_ROWS)]
    assert far.system_instruction is near.system_instruction is edge.system_instruction is builder.system_instruction
    assert len({far.user_text, near.user_text, edge.user_text}) == 3
    # now really differs between the calls, and the gap line tracks *now*, not any stored value.
    now_line = lambda ctx: turn_context_lines(ctx.user_text)[0]  # noqa: E731
    assert now_line(far) == f"当前时间：{format_local_time(prev_ts + 3 * DAY, 'Asia/Shanghai')}"
    assert now_line(near) == f"当前时间：{format_local_time(prev_ts + 600, 'Asia/Shanghai')}"
    gap_line = lambda ctx: [line for line in turn_context_lines(ctx.user_text) if line.startswith("距上一条消息：")]  # noqa: E731
    assert gap_line(far) == ["距上一条消息：72 小时"]
    assert gap_line(near) == []  # 10 min after prev.ts → below threshold, whole line absent
    assert gap_line(edge) == ["距上一条消息：20 分钟"]  # exactly at threshold → inclusive


def test_pace_reminder_placement_and_static_documents_are_not_escaped(builder_args, store, embedder):
    # D: the reminder lives verbatim inside <turn_context>, after the time line and before the closing
    #    tag; it never enters system_instruction; static SOUL/USER tags stay raw while dynamic areas stay escaped.
    text = "hello <tag> & bye"
    builder, _ = make_builder(builder_args, (("assistant", "earlier", NOW - 150 * 60),), now=NOW)
    add_matching_memory(store, embedder, text)
    ctx = builder.build(text)

    lines = turn_context_lines(ctx.user_text)
    assert lines == [
        f"当前时间：{format_local_time(NOW, 'Asia/Shanghai')}",
        "上一条消息：12-07 10:09（今天）",
        "距上一条消息：2 小时 30 分钟",  # prev = window[-1] (assistant), gap 150 min
        PACE_REMINDER,
    ]
    turn_context = ctx.user_text.split("<turn_context>\n", 1)[1].split("\n</turn_context>", 1)[0]
    assert turn_context.endswith("\n" + PACE_REMINDER) and PACE_REMINDER in turn_context
    assert ctx.user_text.index("当前时间：") < ctx.user_text.index(PACE_REMINDER) < ctx.user_text.index("</turn_context>")

    si = ctx.system_instruction
    assert si is builder.system_instruction
    assert si == ContextBuilder(**builder_args).build("other").system_instruction
    assert "&lt;" not in si and "&gt;" not in si
    assert "<voice>" in si and "<protocol>x &amp; y</protocol>" in si and "<examples>e</examples>" in si
    assert "节奏" not in si and "回复节奏" not in si and PACE_REMINDER not in si
    # Dynamic areas are still escaped.
    assert f"\n- {xml_escape(FACT)}\n" in ctx.user_text
    assert ctx.user_text.endswith(xml_escape(text))
    root = ET.fromstring(f"<root>{si}{''.join(escape(i['text']) for i in ctx.history)}{ctx.user_text}</root>")
    assert {node.tag for node in root.iter()} == {
        "root", "soul", "user_profile", "voice", "protocol", "examples", "recalled_memories", "turn_context",
    }


# v0.2 B2: recent session summaries and gap rounding.
_SUMMARY_FILE = "session_summaries.jsonl"


def summary_row(ts=NOW - DAY, text="近况摘要", *, first_msg_id=1):
    return {
        "ts": ts, "text": text, "first_msg_id": first_msg_id, "last_msg_id": first_msg_id + 5,
        "user_turns": 3, "model": "fake-worker",
    }


def summary_line(ts, text):
    stamp = datetime.fromtimestamp(ts, ZoneInfo("Asia/Shanghai"))
    return f"- [{stamp:%Y-%m-%d %H:%M}] {text}\n"


def test_recent_sessions_order_and_static_head(builder_args, store, embedder):
    text = "latest & <query>"
    builder, _ = make_builder(builder_args, [("user", text, NOW)])
    memory_id = add_matching_memory(store, embedder, text)
    baseline = builder.build(text)
    row = summary_row()
    (builder_args["memory_dir"] / _SUMMARY_FILE).write_text(json.dumps(row) + "\n", encoding="utf-8")

    ctx = builder.build(text)

    assert ctx.recalled_ids == (memory_id,)
    recall = ctx.user_text.index("<recalled_memories>")
    recent = ctx.user_text.index("<recent_sessions>")
    turn = ctx.user_text.index("<turn_context>")
    latest = ctx.user_text.index(xml_escape(text))
    assert recall < recent < turn < latest
    root = ET.fromstring(f"<root>{ctx.user_text}</root>")
    assert [child.tag for child in root] == ["recalled_memories", "recent_sessions", "turn_context"]
    assert root.find("recalled_memories").text == f"\n- {FACT}\n"
    assert root.find("recent_sessions").text == "\n" + summary_line(row["ts"], escape(row["text"]))
    assert root.find("turn_context").tail == f"\n{text}"
    si = ctx.system_instruction
    assert si.encode("utf-8") == baseline.system_instruction.encode("utf-8")
    assert si is baseline.system_instruction is builder.system_instruction
    assert "<recent_sessions>" not in si and "recent_sessions" not in si


def test_recent_sessions_reread_each_turn(builder_args):
    builder, _ = make_builder(builder_args, [])
    path = builder_args["memory_dir"] / _SUMMARY_FILE
    old = summary_row(NOW - 2 * DAY, "旧近况")
    new = summary_row(NOW - DAY, "新近况", first_msg_id=7)
    path.write_text(json.dumps(old) + "\n", encoding="utf-8")
    first = builder.build(QUERY)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(new) + "\n")
    second = builder.build(QUERY)

    old_line = summary_line(old["ts"], old["text"])
    new_line = summary_line(new["ts"], new["text"])
    first_root = ET.fromstring(f"<root>{first.user_text}</root>")
    second_root = ET.fromstring(f"<root>{second.user_text}</root>")
    assert first_root.find("recent_sessions").text == f"\n{old_line}"
    assert second_root.find("recent_sessions").text == f"\n{old_line}{new_line}"
    assert first.system_instruction.encode("utf-8") == second.system_instruction.encode("utf-8")
    assert first.system_instruction is second.system_instruction


def test_recent_sessions_bytes_do_not_depend_on_now(builder_args):
    builder, _ = make_builder(builder_args, [])
    row = summary_row()
    (builder_args["memory_dir"] / _SUMMARY_FILE).write_text(json.dumps(row) + "\n", encoding="utf-8")
    outputs = []
    blocks = []
    current_lines = []
    for now in (NOW, NOW + 60, NOW + DAY):
        builder._clock = lambda now=now: now
        ctx = builder.build(QUERY)
        stamp, reminder = turn_context_lines(ctx.user_text)
        assert reminder == PACE_REMINDER
        assert stamp == f"当前时间：{format_local_time(now, 'Asia/Shanghai')}"
        current_lines.append(stamp)
        outputs.append(ctx.user_text.replace(stamp, "当前时间：", 1))
        start = ctx.user_text.index("<recent_sessions>")
        end = ctx.user_text.index("<turn_context>")
        blocks.append(ctx.user_text[start:end].encode("utf-8"))

    expected = f"<recent_sessions>\n{summary_line(row['ts'], row['text'])}</recent_sessions>\n"
    assert blocks == [expected.encode("utf-8")] * 3
    assert outputs[0] == outputs[1] == outputs[2]
    assert len(set(current_lines)) == 3


@pytest.mark.parametrize("content", [None, "", "\n\n", "not json\n[]\n"], ids=["missing", "empty", "blank", "bad"])
def test_without_valid_summaries_preserves_old_user_text(builder_args, content):
    builder, _ = make_builder(builder_args, [])
    text = "latest & <query>"
    if content is not None:
        (builder_args["memory_dir"] / _SUMMARY_FILE).write_text(content, encoding="utf-8")

    actual = builder.build(text).user_text

    assert "<recent_sessions>" not in actual
    assert actual.startswith(EMPTY_RECALL)
    assert "</recalled_memories>\n<turn_context>" in actual
    assert actual.endswith("</turn_context>\n" + xml_escape(text))
    expected = (
        f"{EMPTY_RECALL}\n<turn_context>\n当前时间：2025-12-07 12:39:00 星期日\n"
        f"{PACE_REMINDER}\n</turn_context>\n{escape(text)}"
    )
    assert actual.encode("utf-8") == expected.encode("utf-8")


def test_recent_sessions_escape_summary_text(builder_args):
    text = '<b> & "q"'
    row = summary_row(text=text)
    (builder_args["memory_dir"] / _SUMMARY_FILE).write_text(json.dumps(row) + "\n", encoding="utf-8")
    builder, _ = make_builder(builder_args, [])

    ctx = builder.build(QUERY)

    expected = summary_line(row["ts"], xml_escape(text))
    assert f"<recent_sessions>\n{expected}</recent_sessions>\n" in ctx.user_text
    assert "<b>" not in ctx.user_text
    recent = ET.fromstring(f"<root>{ctx.user_text}</root>").find("recent_sessions")
    assert len(recent) == 0
    assert recent.text == "\n" + summary_line(row["ts"], text)


def test_recent_sessions_skip_bad_lines(builder_args, caplog):
    old = summary_row(NOW - 2 * DAY, "旧近况")
    new = summary_row(NOW - DAY, "新近况", first_msg_id=7)
    rows = [json.dumps(old), "not json", "[]", '{"ts":1}', json.dumps(new)]
    (builder_args["memory_dir"] / _SUMMARY_FILE).write_text("\n".join(rows) + "\n", encoding="utf-8")
    builder, _ = make_builder(builder_args, [])

    ctx = builder.build(QUERY)

    recent = ET.fromstring(f"<root>{ctx.user_text}</root>").find("recent_sessions")
    assert recent.text == "\n" + summary_line(old["ts"], old["text"]) + summary_line(new["ts"], new["text"])
    assert [record.levelno for record in caplog.records if record.name == context_builder.__name__] == [
        logging.WARNING, logging.WARNING, logging.WARNING,
    ]


def test_load_session_summaries_validates_schema_and_keeps_file_order(tmp_path, caplog):
    path = tmp_path / _SUMMARY_FILE
    assert load_session_summaries(str(path)) == []
    assert caplog.records == []
    row = summary_row()
    assert len(row) == 6
    valid = [row, summary_row(NOW - 2 * DAY, "older"), row, summary_row(NOW, "newer")]
    invalid = [
        {key: value for key, value in row.items() if key != "model"},
        row | {"extra": "unexpected"},
        row | {"ts": True},
        row | {"first_msg_id": 0},
        row | {"last_msg_id": -1},
        row | {"user_turns": 3.0},
        row | {"text": []},
        row | {"model": None},
    ]
    path.write_text("".join(json.dumps(item) + "\n" for item in [row, *invalid, *valid[1:]]), encoding="utf-8")

    assert load_session_summaries(path) == valid
    assert [record.levelno for record in caplog.records] == [logging.WARNING] * len(invalid)


def test_load_session_summaries_degrades_on_io_or_unicode_error(tmp_path, caplog):
    assert load_session_summaries(tmp_path) == []
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    caplog.clear()
    path = tmp_path / _SUMMARY_FILE
    path.write_bytes(json.dumps(summary_row()).encode("utf-8") + b"\n\xff\n")
    assert load_session_summaries(path) == []
    assert [record.levelno for record in caplog.records] == [logging.WARNING]


def test_format_session_summaries_exact_xml_and_invalid_time():
    assert format_session_summaries([], "Asia/Shanghai") == ""
    row = summary_row(NOW, '<b> & "q"')
    assert format_session_summaries([row], "Asia/Shanghai") == (
        '<recent_sessions>\n- [2025-12-07 12:39] &lt;b&gt; &amp; "q"\n</recent_sessions>\n'
    )
    with pytest.raises(ContextBuildError, match="invalid timezone"):
        format_session_summaries([row], "Not/AZone")
    with pytest.raises(ContextBuildError, match="invalid timestamp"):
        format_session_summaries([row | {"ts": 10**30}], "Asia/Shanghai")


def _recall_hit(channel, memory_id, fact_text):
    memory = SimpleNamespace(id=memory_id, fact_text=fact_text)
    return Hit(memory=memory, score=1.0, cosine=1.0, channel=channel)


def test_mixed_recall_blocks_keep_hit_order_and_static_head(builder_args):
    text = "latest & <query>"
    builder_args["raw_log"].append("user", text)
    row = summary_row()
    (builder_args["memory_dir"] / _SUMMARY_FILE).write_text(json.dumps(row) + "\n", encoding="utf-8")
    hits = []
    retriever = SimpleNamespace(search=lambda *_args, **_kwargs: hits)
    builder = ContextBuilder(**(builder_args | {"retriever": retriever}))
    baseline = builder.build(QUERY)
    hits.extend([
        _recall_hit("glossary", "g1", "first & <term>"),
        _recall_hit("far", "e1", "far & <event>"),
        _recall_hit("neighbor", "n1", "neighbor & <event>"),
        _recall_hit("glossary", "g2", "second term"),
        _recall_hit("decision", "e2", "decision event"),
        _recall_hit("recent", "e3", "recent event"),
    ])

    ctx = builder.build(QUERY)

    recall_prefix, tail = ctx.user_text.split("<recent_sessions>", 1)
    assert recall_prefix.encode("utf-8") == (
        "<recalled_memories>\n"
        "- far &amp; &lt;event&gt;\n"
        "- [邻居] neighbor &amp; &lt;event&gt;\n"
        "- decision event\n"
        "- recent event\n"
        "</recalled_memories>\n"
        "<glossary>\n"
        "- first &amp; &lt;term&gt;\n"
        "- second term\n"
        "</glossary>\n"
    ).encode("utf-8")
    assert "<recent_sessions>" + tail == baseline.user_text.removeprefix(EMPTY_RECALL + "\n")
    root = ET.fromstring(f"<root>{ctx.user_text}</root>")
    assert [child.tag for child in root] == ["recalled_memories", "glossary", "recent_sessions", "turn_context"]
    assert root.find("turn_context").tail == "\n" + text
    assert ctx.recalled_ids == ("g1", "e1", "n1", "g2", "e2", "e3")
    assert ctx.system_instruction.encode("utf-8") == baseline.system_instruction.encode("utf-8")


@pytest.mark.parametrize("glossary_only", [False, True], ids=["no-hits", "only-glossary"])
def test_empty_recalled_block_with_optional_glossary(builder_args, glossary_only):
    hits = [_recall_hit("glossary", "g1", "only term")] if glossary_only else []
    retriever = SimpleNamespace(search=lambda *_args, **_kwargs: hits)
    builder = ContextBuilder(**(builder_args | {"retriever": retriever}))
    row = summary_row()
    (builder_args["memory_dir"] / _SUMMARY_FILE).write_text(json.dumps(row) + "\n", encoding="utf-8")

    ctx = builder.build(QUERY)

    expected_glossary = "<glossary>\n- only term\n</glossary>\n" if glossary_only else ""
    recall_prefix = ctx.user_text.split("<recent_sessions>", 1)[0]
    assert recall_prefix.encode("utf-8") == (EMPTY_RECALL + "\n" + expected_glossary).encode("utf-8")
    root = ET.fromstring(f"<root>{ctx.user_text}</root>")
    expected_tags = ["recalled_memories", "recent_sessions", "turn_context"]
    if glossary_only:
        expected_tags.insert(1, "glossary")
    assert [child.tag for child in root] == expected_tags
    assert ctx.recalled_ids == (("g1",) if glossary_only else ())


def test_format_gap_round_half_up_boundaries():
    for seconds, expected in [
        (1229, "20 分钟"), (1230, "21 分钟"), (7199, "2 小时"), (7259, "2 小时 1 分钟"),
        (1200, "20 分钟"), (0, "0 分钟"), (29, "0 分钟"), (30, "1 分钟"), (59, "1 分钟"),
        (60, "1 分钟"), (7200, "2 小时"), (9000, "2 小时 30 分钟"), (90000, "25 小时"),
        (7229, "2 小时"), (7228, "2 小时"),
    ]:
        assert format_gap(seconds) == expected
    assert "round(" not in inspect.getsource(format_gap)


def test_empty_injected_blocks_preserve_entire_context(builder_args):
    builder, _ = make_builder(builder_args, STAGGERED_ROWS)
    assert builder.build(QUERY, injected_blocks=()) == builder.build(QUERY)


@pytest.mark.parametrize(("blocks", "expected"), [
    (("a & <b>",), "<injected_blocks>\na &amp; &lt;b&gt;\n</injected_blocks>\n"),
    (("a & <b>", "<soul>mod content</soul>"),
     "<injected_blocks>\na &amp; &lt;b&gt;\n</injected_blocks>\n"
     "<injected_blocks>\n&lt;soul&gt;mod content&lt;/soul&gt;\n</injected_blocks>\n"),
])
def test_injected_blocks_are_separate_escaped_and_before_the_latest_user(builder_args, blocks, expected):
    text = "latest & <question>"
    builder, _ = make_builder(builder_args, STAGGERED_ROWS + (("user", text, NOW),))
    baseline = builder.build(QUERY)
    injected = builder.build(QUERY, injected_blocks=blocks)
    assert baseline.user_text.endswith("</turn_context>\n" + escape(text))
    assert injected.user_text == baseline.user_text.removesuffix(escape(text)) + expected + escape(text)
    assert injected.system_instruction.encode("utf-8") == baseline.system_instruction.encode("utf-8")
    assert injected.history == baseline.history


# ---------------------------------------------------------------------------
# v0.3 C2a: history media is a shared placeholder, never re-sent as bytes.
# ---------------------------------------------------------------------------


def test_media_placeholder_marks_history_rows_but_not_the_live_turn(builder_args):
    raw_log = builder_args["raw_log"]
    first = raw_log.append("user", "看图", media_refs=["media/2020-01-01/a.png"])
    raw_log.append("assistant", "收到")
    live = raw_log.append("user", "再看看", media_refs=["media/2020-01-01/b.png"])
    builder = ContextBuilder(**(builder_args | {"media_placeholder": True}))
    before = raw_log.path.read_bytes()

    ctx = builder.build("再看看", turn_msg_ids=(live.msg_id,))

    # The historical row is rendered as the shared placeholder; assistant rows never carry one.
    assert ctx.history == [
        {"role": "user", "text": user_stamp(first.ts) + f"看图 {HISTORY_MEDIA_PLACEHOLDER}"},
        {"role": "assistant", "text": "收到"},
    ]
    # The live row of this turn keeps its own path: it is direct-read, not a placeholder.
    assert ctx.user_text.endswith("再看看")
    assert HISTORY_MEDIA_PLACEHOLDER not in ctx.user_text
    assert raw_log.path.read_bytes() == before  # raw_logs stay append-only and untouched.
    assert builder.system_instruction == ContextBuilder(**builder_args).system_instruction


def test_media_placeholder_is_off_by_default_and_comes_from_one_shared_constant(builder_args):
    raw_log = builder_args["raw_log"]
    raw_log.append("user", "看图", media_refs=["media/2020-01-01/a.png"])
    raw_log.append("assistant", "收到")

    plain = ContextBuilder(**builder_args).build("下一句")
    marked = ContextBuilder(**(builder_args | {"media_placeholder": True})).build("下一句")

    assert HISTORY_MEDIA_PLACEHOLDER not in plain.history[0]["text"]
    assert marked.history[0]["text"] == plain.history[0]["text"] + f" {HISTORY_MEDIA_PLACEHOLDER}"
    assert marked.history[1] == plain.history[1]
    assert marked.user_text == plain.user_text
    assert marked.system_instruction.encode("utf-8") == plain.system_instruction.encode("utf-8")
    # The placeholder text has exactly one definition: context_builder imports it, never repeats it.
    assert context_builder.HISTORY_MEDIA_PLACEHOLDER is HISTORY_MEDIA_PLACEHOLDER
    assert "历史消息附件未随上下文重发" not in Path(context_builder.__file__).read_text(encoding="utf-8")


def test_turn_diagnostics_trace_contract(builder_args, store, embedder, caplog):
    # The optional trace outlet must be absent when diagnostics are off and complete when they are on.
    add_matching_memory(store, embedder)
    real_search = builder_args["retriever"].search
    calls = []
    traces = []

    def spy(text, **kwargs):
        calls.append(dict(kwargs))
        result = real_search(text, **kwargs)
        if "trace" in kwargs:
            traces.append(kwargs["trace"])
        return result

    args = builder_args | {"retriever": SimpleNamespace(search=spy)}
    caplog.set_level(logging.INFO, logger="app.context_builder")

    off = ContextBuilder(**args).build(QUERY, mark_accessed=False)
    assert calls == [{"mark_accessed": False}]  # No trace kwarg at all with diagnostics off.
    assert not caplog.records

    on = ContextBuilder(**args, turn_diagnostics=True).build(QUERY, mark_accessed=False)

    assert on == off  # The trace outlet changes no prompt and no metadata.
    assert set(calls[1]) == {"mark_accessed", "trace"}
    (trace,) = traces
    assert set(trace) == {"recall_hit", "decision_hit", "glossary_fts_count"}
    payload = json.loads(caplog.records[-1].getMessage())
    assert isinstance(trace["recall_hit"], bool) and isinstance(trace["decision_hit"], bool)
    assert payload["recall_hit"] == trace["recall_hit"]
    assert payload["decision_hit"] == trace["decision_hit"]
    assert payload["glossary_fts_count"] == trace["glossary_fts_count"]
