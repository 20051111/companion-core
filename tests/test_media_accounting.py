"""Offline C1 accounting through the production core builder."""

import builtins
import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app import cli_chat, config, media, memory_pager
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.media import MediaLibrary
from tests.test_core import _write_profiles
from tests.test_media_library import _png, _wav, fake_av

_NOW = 1765121400
# The lone pipe must not touch the blank-line separator: split_bubbles first rewrites blank
# lines to "|||" and then splits on 3+ pipes, so "|" + "\r\n\r\n" would merge into one
# separator (locked by test_core.test_split_bubbles_rules: a|||||b -> [a, b]).
_REPLY = " \t中 文 |  \r\n\r\n下一句  "


@pytest.fixture
def build_accounting_core(tmp_path, example_yaml_path, monkeypatch):
    template = example_yaml_path.read_text(encoding="utf-8")
    monkeypatch.setattr(config, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cli_chat, "_now", lambda: _NOW)
    monkeypatch.setattr(cli_chat, "_default_client_factory", lambda *a, **kw: FakeClient([_REPLY]))
    monkeypatch.setattr(cli_chat, "AgyCliClient", lambda **kw: FakeClient(["[]"]))
    # One token per character: exact threshold fixtures without a tiktoken cache or download.
    monkeypatch.setattr(memory_pager, "_encoding", lambda _: SimpleNamespace(encode=lambda text: text))

    def build(directory, *, enabled):
        memory_dir = directory / "memory"
        if not memory_dir.exists():
            _write_profiles(memory_dir)
        cfg = yaml.safe_load(template)
        cfg["paths"] = {"memory_dir": str(memory_dir), "db_path": str(directory / "episodic.db")}
        cfg["api_keys"].update(gemini="fake-key", glm="fake-key")
        cfg["pager"]["boundary_buffer_turns"] = 0  # Isolate the 15k target from gap/semantic scoring.
        if enabled is None:  # Legacy text baseline: omit newly added configuration.
            cfg.pop("media")
            cfg["output"].pop("strip_rich_media", None)
        else:
            cfg["media"]["enabled"] = enabled
        path = directory / "test-config.yaml"
        path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        return cli_chat.build_core(path, embedder=FakeEmbedder(8))

    return build


def _guard_media_io(patch, root, *, index_only=False):
    """Fail on an attempted probe, even if production would swallow an I/O error."""
    def guarded(original):
        def call(file, *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)):
                path = Path(os.fsdecode(file))
                relative = None
                if path.is_relative_to(root):
                    relative = path.relative_to(root)
                elif path.is_relative_to("media"):
                    relative = path.relative_to("media")
                elif path == Path("index.jsonl"):  # dir_fd operations on the index
                    relative = path
                allowed = index_only and relative in (Path("."), Path("index.jsonl"))
                if relative is not None and not allowed:
                    pytest.fail(f"unexpected media I/O: {original.__name__}({path})")
            return original(file, *args, **kwargs)
        return call

    for owner, names in (
        (os, ("stat", "lstat", "open")),
        (builtins, ("open",)),
        (io, ("open",)),
        (media, ("_directory", "_open_at", "_windows_open")),
    ):
        for name in names:
            patch.setattr(owner, name, guarded(getattr(owner, name)))


def test_indexed_media_weight_drives_stats_and_paging(tmp_path, build_accounting_core, fake_av, monkeypatch):
    memory_dir = tmp_path / "memory"
    _write_profiles(memory_dir)
    library = MediaLibrary(memory_dir, clock=lambda: _NOW)
    image = library.import_bytes(_png(769, 769))  # Four tiles: 1032 tokens.
    audio = library.import_bytes(_wav())  # 0.25 s via fake PyAV: 8 tokens.
    assistant_image = library.import_bytes(_png())  # Valid index record, never charged.
    fake_av.calls.clear()

    with monkeypatch.context() as patch:
        _guard_media_io(patch, library.root, index_only=True)
        core = build_accounting_core(tmp_path, enabled=True)
        with core.store:
            injected_library = core.pager._media_library
            assert isinstance(injected_library, MediaLibrary)
            assert injected_library is not library and injected_library.index_path == library.index_path
            assert (core.config.window.hard_limit_tokens, core.config.window.evict_target_tokens) == (35000, 15000)

            raw = core.raw_log
            raw.append("user", "图", [image.path, audio.path])
            cut_turn = raw.append("assistant", "甲" * 13959, [assistant_image.path])
            # Alias the same hash in a later turn, including a duplicate within that message.
            raw.append("user", "图", [f"memory/{image.path}", image.path])
            raw.append("assistant", "乙" * 1499)
            raw.append("user", "尾" * 18499)
            assert core.pager.window_tokens() == core.stats()["window_tokens"] == 34999
            assert not core.pager.should_evict()
            assert core.evict().reason == "below_threshold"
            assert core.store.get_active_cursor() == core.purify_client.calls == 0

            raw.append("assistant", "丙")
            assert core.pager.window_tokens() == core.stats()["window_tokens"] == 35000
            assert core.pager.should_evict()
            # The first turn weighs 15k with media; text alone would favor the second cut (15460).
            result = core.evict()
            assert result.reason == "ok" and not result.skipped and result.evicted_count == 2
            assert result.cut is not None and result.cut.cut_msg_id == cut_turn.msg_id
            assert core.store.get_active_cursor() == core.stats()["active_cursor_id"] == cut_turn.msg_id
            # The image is still referenced by a kept user message, but the audio is gone.
            assert core.pager.window_tokens() == core.stats()["window_tokens"] == 20000 + 1032
            assert not core.pager.should_evict()
            assert core.purify_client.calls == 1 and core.client.calls == 0
            assert fake_av.calls == []


@pytest.mark.parametrize(
    "enabled,user_media,assistant_media",
    [(False, True, True), (True, False, True), (True, False, False)],
    ids=["disabled-with-refs", "assistant-only", "text-only"],
)
def test_zero_media_io_and_legacy_text_compatibility(
    tmp_path, build_accounting_core, monkeypatch, enabled, user_media, assistant_media,
):
    subject_dir = tmp_path / "subject"
    memory_dir = subject_dir / "memory"
    _write_profiles(memory_dir)
    library = MediaLibrary(memory_dir, clock=lambda: _NOW)
    indexed_ref = library.import_bytes(_png()).path
    user_refs = [indexed_ref] if user_media else None
    assistant_refs = [indexed_ref] if assistant_media else None
    prior_user, prior_reply, latest_user = "上一条用户消息", "上一条回复", " \u3000只聊文字 |\r\n "
    expected_tokens = sum(map(len, (prior_user, prior_reply, latest_user, _REPLY)))
    expected_stats = {
        "window_tokens": expected_tokens,
        "active_cursor_id": 0,
        "memory_count": 0,
        "memories_event": 0,
        "memories_glossary": 0,
        "fallback_active": 0,
    }
    expected_stats_bytes = (
        f"window_tokens: {expected_tokens}\nactive_cursor_id: 0\nmemory_count: 0\n"
        "memories_event: 0; memories_glossary: 0\nfallback_active: 0"
    ).encode("utf-8")

    def exercise(core, user_refs=None, assistant_refs=None):
        assert core.pager.window_tokens() == core.stats()["window_tokens"] == 0
        core.raw_log.append("user", prior_user, user_refs)
        core.raw_log.append("assistant", prior_reply, assistant_refs)
        assert core.handle_turn(latest_user) == ["中 文 |", "下一句"]
        assert core.pager.window_tokens() == expected_tokens
        stats = core.stats()
        assert stats == expected_stats
        assert cli_chat.format_stats(stats).encode("utf-8") == expected_stats_bytes
        assert core.purify_client.calls == 0 and core.client.rich_calls == []
        messages = core.raw_log.read_all()
        assert messages[0].media_refs == tuple(user_refs or ())
        assert messages[1].media_refs == tuple(assistant_refs or ())
        return [message.text.encode("utf-8") for message in messages]

    legacy = build_accounting_core(tmp_path / "legacy", enabled=None)
    with legacy.store:
        baseline = exercise(legacy)
        assert baseline == [text.encode("utf-8") for text in (prior_user, prior_reply, latest_user, _REPLY)]
        baseline_log = legacy.raw_log.path.read_bytes()

    with monkeypatch.context() as patch:
        # Seed a real index and payload first, then guard build, turn, and stats alike.
        _guard_media_io(patch, library.root)
        core = build_accounting_core(subject_dir, enabled=enabled)
        with core.store:
            if enabled:
                assert isinstance(core.pager._media_library, MediaLibrary)
            else:
                assert core.pager._media_library is None
            assert exercise(core, user_refs, assistant_refs) == baseline
            assert core.client.call_log == legacy.client.call_log
            if not (user_refs or assistant_refs):
                assert core.raw_log.path.read_bytes() == baseline_log
