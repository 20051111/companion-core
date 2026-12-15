"""C2b ``media_note`` 通道：媒体降级/剥离说明必须真正进入发给模型的请求文本。

离线、tmp_path 隔离、FakeEmbedder/FakeClient，零真实网络 / LLM / embedding。
只断言 BuiltContext（实际请求文本）与 raw_logs 字节，不改动任何既有断言。
"""

from __future__ import annotations

import inspect
import itertools
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import pytest

from app.config import load_config
from app.context_builder import ContextBuildError, ContextBuilder
from app.core import CompanionCore
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.media import AUDIO_UNAVAILABLE_PLACEHOLDER, HISTORY_MEDIA_PLACEHOLDER
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.store import Store

NOW = 1765082340
SOUL = "静态角色 <voice>v</voice>"
USER = "静态档案 & <examples>e</examples>"
QUERY = "当前这一轮"
NOTE = AUDIO_UNAVAILABLE_PLACEHOLDER
_COUNTER = itertools.count()


def _clock() -> int:
    return NOW


@pytest.fixture
def make_workspace(tmp_path, example_yaml_path):
    """A fresh tmp workspace exposing the real builder plus its collaborators."""
    stores: list[Store] = []

    def build(rows=(), *, media_placeholder: bool = False):
        root = tmp_path / f"case-{next(_COUNTER)}"
        memory = root / "memory"
        memory.mkdir(parents=True)
        (memory / "SOUL.md").write_text(SOUL, encoding="utf-8")
        (memory / "USER.md").write_text(USER, encoding="utf-8")
        cfg = load_config(example_yaml_path, repo_root=root)
        store = Store(root / "episodic.db", categories=cfg.pager.categories, clock=_clock)
        stores.append(store)
        raw_log = RawLog(root / "raw_logs.jsonl", clock=_clock)
        for role, text, *rest in rows:
            raw_log.append(role, text, media_refs=list(rest[0]) if rest else None)
        retriever = Retriever(
            store=store, embedder=FakeEmbedder(8), retrieval_cfg=cfg.retrieval, clock=_clock,
        )
        builder = ContextBuilder(
            raw_log=raw_log, store=store, retriever=retriever, memory_dir=memory,
            timezone_name=cfg.timezone, clock=_clock, media_placeholder=media_placeholder,
        )
        return SimpleNamespace(
            builder=builder, raw_log=raw_log, cfg=cfg, store=store, retriever=retriever,
        )

    yield build
    for store in stores:
        store.close()


@pytest.fixture
def make_builder(make_workspace):
    """``(builder, raw_log, cfg)`` over a fresh tmp workspace."""
    def build(rows=(), *, media_placeholder: bool = False):
        workspace = make_workspace(rows, media_placeholder=media_placeholder)
        return workspace.builder, workspace.raw_log, workspace.cfg

    return build


def _seeded_rows():
    return [("user", "历史一句"), ("assistant", "历史回复"), ("user", QUERY)]


def test_note_reaches_request_text_when_window_ends_on_the_batch_user_row(make_builder):
    """常态分支：窗口最后一行就是本批 user 行，占位符也必须出现在请求文本里。"""
    builder, _raw_log, _cfg = make_builder(_seeded_rows())

    ctx = builder.build(QUERY, media_note=NOTE)

    assert ctx.user_text.endswith(f"{escape(QUERY)} {escape(NOTE)}")
    assert NOTE in ctx.user_text
    # 红线 4：静态头一个字节都不能带上动态 note；历史行同样不受影响。
    assert NOTE not in ctx.system_instruction
    assert all(NOTE not in row["text"] for row in ctx.history)


def test_note_reaches_request_text_when_window_has_no_final_user_row(make_builder):
    """window_user_text is None 分支（窗口不以 user 行结尾）同样必须生效。"""
    builder, _raw_log, _cfg = make_builder([("user", "历史一句"), ("assistant", "历史回复")])

    ctx = builder.build("手动传入的查询", media_note=NOTE)

    assert ctx.user_text.endswith(f"{escape('手动传入的查询')} {escape(NOTE)}")
    assert NOTE not in ctx.system_instruction
    assert all(NOTE not in row["text"] for row in ctx.history)


def test_note_never_rewrites_raw_logs(make_builder):
    """raw_logs.jsonl 只增不改：带 note 与不带 note 的构建都不得改动日志字节。"""
    builder, raw_log, _cfg = make_builder(_seeded_rows())
    before = raw_log.path.read_bytes()

    builder.build(QUERY, media_note=NOTE)
    after_note = raw_log.path.read_bytes()
    builder.build(QUERY)
    after_plain = raw_log.path.read_bytes()

    assert after_note == before == after_plain


def test_empty_and_omitted_note_are_byte_identical_to_baseline(make_builder):
    """默认空值 / 不传时，输出与基线逐字节相同（关闭态零回归）。"""
    builder, _raw_log, _cfg = make_builder(_seeded_rows())

    baseline = builder.build(QUERY)
    empty = builder.build(QUERY, media_note="")

    assert empty.user_text == baseline.user_text
    assert empty.system_instruction == baseline.system_instruction
    assert empty.history == baseline.history
    assert empty.window_msg_ids == baseline.window_msg_ids
    assert empty.recalled_ids == baseline.recalled_ids
    assert empty.cursor == baseline.cursor
    assert NOTE not in baseline.user_text


def test_note_is_xml_escaped_inside_the_request_text(make_builder):
    """note 与最终用户文本一样经 xml_escape；原文不得以未转义形态进入请求。"""
    builder, _raw_log, _cfg = make_builder(_seeded_rows())
    raw_note = '语音已降级 <audio src="x"> & 不可用'

    ctx = builder.build(QUERY, media_note=raw_note)

    assert ctx.user_text.endswith(f"{escape(QUERY)} {escape(raw_note)}")
    assert raw_note not in ctx.user_text
    assert "<audio" not in ctx.user_text
    # 整段请求文本仍是良构 XML（转义没有破坏结构）。
    root = ET.fromstring(f"<root>{ctx.user_text}</root>")
    assert raw_note in "".join(root.itertext())


def test_note_does_not_disturb_the_c2a_history_placeholder(make_builder):
    """C2a 历史占位机制原样保留：历史行仍只出占位符，note 只落在请求文本末段。"""
    rows = [("user", "带图历史", ["img/a.png"]), ("assistant", "收到"), ("user", QUERY)]
    builder, _raw_log, _cfg = make_builder(rows, media_placeholder=True)

    ctx = builder.build(QUERY, turn_msg_ids=(3,), media_note=NOTE)

    assert HISTORY_MEDIA_PLACEHOLDER in ctx.history[0]["text"]
    assert NOTE not in ctx.history[0]["text"]
    assert ctx.user_text.endswith(f"{escape(QUERY)} {escape(NOTE)}")


def test_note_must_be_a_string(make_builder):
    builder, _raw_log, _cfg = make_builder(_seeded_rows())

    with pytest.raises(ContextBuildError):
        builder.build(QUERY, media_note=object())


class _RecordingBuilder:
    """Proxy that records exactly which keyword arguments ``build`` receives."""

    def __init__(self, inner: ContextBuilder) -> None:
        self._inner = inner
        self.calls: list[dict] = []

    @property
    def system_instruction(self) -> str:
        return self._inner.system_instruction

    def build(self, user_text, **kwargs):
        self.calls.append(dict(kwargs))
        return self._inner.build(user_text, **kwargs)


@pytest.fixture
def make_core(make_workspace):
    def build(rows=(), *, recording: bool = False):
        workspace = make_workspace(rows)
        recorder = _RecordingBuilder(workspace.builder) if recording else workspace.builder
        core = CompanionCore(
            config=workspace.cfg, raw_log=workspace.raw_log, store=workspace.store,
            retriever=workspace.retriever, context_builder=recorder,
            client=FakeClient(("ok",)), pager=SimpleNamespace(),
        )
        return core, recorder, workspace.raw_log, workspace.builder

    return build


def test_prepare_turn_note_reaches_the_request_text(make_core):
    core, _recorder, _raw_log, _builder = make_core(_seeded_rows())

    ctx = core._prepare_turn(QUERY, media_note=NOTE)

    assert ctx is not None
    assert ctx.user_text.endswith(f"{escape(QUERY)} {escape(NOTE)}")
    assert NOTE not in ctx.system_instruction


def test_prepare_turn_forwards_note_only_when_non_empty(make_core):
    """既有 extra 纪律：空值一律不转发，build 收到的参数与基线完全相同。"""
    core, recorder, _raw_log, builder = make_core(_seeded_rows(), recording=True)

    core._prepare_turn(QUERY)
    core._prepare_turn(QUERY, media_note="")
    core._prepare_turn(QUERY, media_note=NOTE)

    assert recorder.calls[0] == {"mark_accessed": False, "last_msg_id": None}
    assert recorder.calls[1] == {"mark_accessed": False, "last_msg_id": None}
    assert recorder.calls[2] == {"mark_accessed": False, "last_msg_id": None, "media_note": NOTE}
    # 不转发时输出与直接调用 build 的基线逐字节一致。
    baseline = builder.build(QUERY, mark_accessed=False, last_msg_id=None)
    assert core._prepare_turn(QUERY).user_text == baseline.user_text


def test_prepare_turn_note_never_rewrites_raw_logs(make_core):
    core, _recorder, raw_log, _builder = make_core(_seeded_rows())
    before = raw_log.path.read_bytes()

    core._prepare_turn(QUERY, media_note=NOTE)

    assert raw_log.path.read_bytes() == before


def test_public_prepare_contract_is_unchanged(make_core):
    """公开 prepare() 签名与行为不变：不接受、也不转发 media_note。"""
    core, _recorder, _raw_log, builder = make_core(_seeded_rows())

    params = inspect.signature(core.prepare).parameters
    assert "media_note" not in params

    ctx = core.prepare(QUERY)
    assert ctx is not None
    assert ctx.user_text == builder.build(QUERY, mark_accessed=False, last_msg_id=None).user_text
    assert NOTE not in ctx.user_text
