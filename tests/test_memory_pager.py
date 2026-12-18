"""Stage 4 acceptance tests for active-window paging."""

from __future__ import annotations

import builtins
import hashlib
import io
import json
import logging
import os
import re
import struct
import sys
import urllib.error
import urllib.request
import zlib
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from app import memory_pager
from app.config import load_config
from app.embedder import FakeEmbedder
from app.llm import FakeClient, LLMError
from app.media import MediaLibrary
from app.memory_pager import (
    Boundary,
    EvictResult,
    MemoryPager,
    PagerError,
    TokenEstimator,
    boundary_score,
    estimate_media_tokens,
    estimate_tokens,
)
from app.rawlog import RawLog, RawMessage
from app.store import Store


PURIFY_INSTR = "test purify instruction"


def _config(example_yaml_path, tmp_path, *, hard=400, target=150):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    return replace(cfg, window=replace(
        cfg.window, hard_limit_tokens=hard, evict_target_tokens=target,
    ))


def _pager(
    tmp_path, example_yaml_path, *, responses, hard=400, target=150, vectors=None, clock=None,
    archive_backups=None, memory_dir=None, purify_instruction=PURIFY_INSTR,
    sleep=None, probe=None, alert_callback=None, client=None, backend_overrides=None, pager_overrides=None,
):
    cfg = _config(example_yaml_path, tmp_path, hard=hard, target=target)
    cfg = replace(cfg, paths=replace(cfg.paths, memory_dir=str(tmp_path if memory_dir is None else memory_dir)))
    if pager_overrides is not None:
        cfg = replace(cfg, pager=replace(cfg.pager, **pager_overrides))
    if archive_backups is not None:
        cfg = replace(cfg, window=replace(cfg.window, archive_backups=archive_backups))
    if backend_overrides is not None:
        cfg = replace(cfg, purify_backend=replace(cfg.purify_backend, **backend_overrides))
    now = [1765121400] if clock is None else clock
    raw = RawLog(tmp_path / "raw_logs.jsonl", clock=lambda: now[0])
    store = Store(tmp_path / "episodic.db", categories=cfg.pager.categories, clock=lambda: now[0])
    embedder = FakeEmbedder(dim=8, vectors=vectors)
    client = FakeClient(responses) if client is None else client
    sleeps: list[float] = []
    pager = MemoryPager(
        raw_log=raw, store=store, embedder=embedder, client=client,
        config=cfg, clock=lambda: now[0], purify_instruction=purify_instruction,
        sleep=sleeps.append if sleep is None else sleep, probe=probe, alert_callback=alert_callback,
    )
    return cfg, now, raw, store, embedder, client, pager


class _ScriptedClient:
    name = model = "scripted-fake"

    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = 0
        self.call_log = []

    def chat(self, **kwargs):
        self.calls += 1
        self.call_log.append(kwargs)
        response = next(self.responses, None)
        if response is None:
            pytest.fail("unexpected scripted client call")
        if isinstance(response, Exception):
            raise response
        return response


def _append_turns(raw, now, turns, *, step=60, text_size=80):
    for index in range(turns):
        now[0] += step
        raw.append("user", f"user-{index} " + "x" * text_size)
        now[0] += step
        raw.append("assistant", f"assistant-{index} " + "y" * text_size)


def _valid_facts(count=1):
    return json.dumps([
        {"channel": "event", "fact": f"[2020-01-01] user fact {index}", "category": "fact", "importance": 3}
        for index in range(count)
    ])


def _read_archive(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _raw_payloads(raw):
    return [json.loads(line) for line in raw.path.read_text(encoding="utf-8").splitlines()]


def test_hard_alignment_prefix_of_complete_turns(tmp_path, example_yaml_path):
    cfg, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], hard=100, target=50,
        vectors={"user-0 " + "x" * 80: np.array([1, 0, 0, 0, 0, 0, 0, 0]),
                 "assistant-0 " + "y" * 80: np.array([1, 0, 0, 0, 0, 0, 0, 0])},
    )
    _append_turns(raw, now, 10, text_size=80)
    result = pager.evict()
    assert not result.skipped
    assert result.evicted_count % 2 == 0
    original = raw.active_window(0)
    chunk = original[: result.cut.cut_index]
    assert all((chunk[i].role, chunk[i + 1].role) == ("user", "assistant") for i in range(0, len(chunk), 2))
    assert all(chunk[i + 1].msg_id == chunk[i].msg_id + 1 for i in range(0, len(chunk), 2))
    assert raw.active_window(result.cut.cut_msg_id)[0].role == "user"
    store.close()


@pytest.mark.parametrize("dt, cos", [(0, 1), (10, 0.2), (1800, 0), (3600, 0.75), (100, -0.5)])
def test_boundary_score_formula_independent_recompute(dt, cos):
    cap = 1800
    expected = 0.5 * min(dt / cap, 1.0) + 0.5 * (1 - cos)
    assert abs(boundary_score(dt, cos, gap_cap_seconds=cap) - expected) <= 1e-6
    assert boundary_score(0, 1, gap_cap_seconds=cap) == 0.0
    assert boundary_score(cap, cos, gap_cap_seconds=cap) == 0.5 + 0.5 * (1 - cos)
    assert boundary_score(10 * cap, cos, gap_cap_seconds=cap) == boundary_score(cap, cos, gap_cap_seconds=cap)


def test_soft_alignment_within_buffer_band(tmp_path, example_yaml_path):
    cfg, _, _, store, embedder, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], hard=100, target=100,
        vectors={"same": np.ones(8, dtype=np.float32), "other": np.r_[1.0, np.zeros(7)]},
    )
    messages = []
    timestamp = 1000
    for turn in range(30):
        messages.extend([
            RawMessage(2 * turn + 1, timestamp, "user", "same", ()),
            RawMessage(2 * turn + 2, timestamp + 1, "assistant", "same", ()),
        ])
        timestamp += 60
    # Make a very distant perfect boundary outside the ±5-turn band.
    messages[2 * 20 + 1] = RawMessage(2 * 20 + 2, timestamp + 3600, "assistant", "other", ())
    messages[2 * 20 + 2] = RawMessage(2 * 20 + 3, timestamp + 7200, "user", "same", ())
    result = pager.find_boundary(messages)
    assert result is not None
    selected_turn = result.cut_index // 2
    target_turn = min(range(1, 30), key=lambda turn: abs(turn * 2 * 1 - cfg.window.evict_target_tokens))
    assert abs(selected_turn - target_turn) <= cfg.pager.boundary_buffer_turns
    assert selected_turn != 21
    store.close()


def test_trigger_threshold_and_idempotence(tmp_path, example_yaml_path):
    cfg, now, raw, store, _, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], hard=400, target=150,
    )
    _append_turns(raw, now, 1, text_size=10)
    before = (store.count(), store.get_active_cursor())
    assert not pager.should_evict()
    assert pager.evict().reason == "below_threshold"
    assert pager.evict().reason == "below_threshold"
    assert (store.count(), store.get_active_cursor()) == before
    for _ in range(20):
        _append_turns(raw, now, 1, text_size=80)
        if pager.should_evict():
            break
    result = pager.evict()
    assert result.evicted_count > 0
    assert client.calls == 1
    assert pager.evict().reason == "below_threshold"
    store.close()


def test_purify_contract_shape(tmp_path, example_yaml_path):
    cfg, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path,
        responses=[json.dumps([
            {"channel": "event", "fact": "[2020-01-01] old date", "category": "fact", "importance": 1},
            {"channel": "event", "fact": "principle fact", "category": "principle", "importance": 5},
            {"channel": "event", "fact": "lesson fact", "category": "lesson", "importance": 3},
        ])],
        hard=50, target=20,
        vectors={
            "[2025-12-07] old date": np.array([1, 0, 0, 0, 0, 0, 0, 0], dtype=np.float32),
            "[2025-12-07] principle fact": np.array([0, 1, 0, 0, 0, 0, 0, 0], dtype=np.float32),
            "[2025-12-07] lesson fact": np.array([0, 0, 1, 0, 0, 0, 0, 0], dtype=np.float32),
        },
    )
    _append_turns(raw, now, 4, text_size=100)
    result = pager.evict()
    assert not result.skipped
    memories = store.all_memories()
    assert len(memories) == 3
    assert all(re.match(r"^\[\d{4}-\d{2}-\d{2}\] ", memory.fact_text) for memory in memories)
    assert all(memory.category in cfg.pager.categories and 1 <= memory.importance <= 5 for memory in memories)
    assert all("2020-01-01" not in memory.fact_text for memory in memories)
    store.close()


def test_d11_cross_midnight_date_stamp(tmp_path, example_yaml_path):
    _, _, _, store, _, _, pager = _pager(tmp_path, example_yaml_path, responses=[_valid_facts()])
    a = 1765121400
    b = 1765125000
    assert pager._stamp_date("fact", a) == f"[{datetime.fromtimestamp(a, ZoneInfo('Asia/Shanghai')):%Y-%m-%d}] fact"
    assert pager._stamp_date("fact", b) == f"[{datetime.fromtimestamp(b, ZoneInfo('Asia/Shanghai')):%Y-%m-%d}] fact"
    assert pager._stamp_date("fact", a) != pager._stamp_date("fact", b)
    store.close()


def test_purify_retry_once_then_give_up(tmp_path, example_yaml_path):
    """B1.6 新语义：第二次成功即停止；三次耗尽则归档并推进游标。"""
    sleeps = []
    cfg, now, raw, store, _, client, pager = _pager(
        tmp_path, example_yaml_path, responses=["not json", _valid_facts()], hard=50, target=20,
        sleep=sleeps.append,
    )
    with store:
        _append_turns(raw, now, 4, text_size=100)
        result = pager.evict()
        assert result.skipped is result.deferred is False
        assert client.calls == 2
        assert sleeps == list(cfg.purify_backend.backoff_seconds[:1])
        assert store.count() == 1
        assert _read_archive(result.backup_path).get("pending", False) is False

    sleeps.clear()
    cfg, now, raw, store, _, client, pager = _pager(
        tmp_path / "failed", example_yaml_path, responses=["bad"] * 3, hard=50, target=20,
        sleep=sleeps.append,
    )
    with store:
        _append_turns(raw, now, 4, text_size=100)
        result = pager.evict()
        assert result.reason == "deferred"
        assert result.deferred is True and result.skipped is False
        assert result.evicted_count == len(raw.active_window(0)[:result.cut.cut_index])
        assert result.inserted_ids == result.updated_ids == ()
        archive = _read_archive(result.backup_path)
        assert archive["pending"] is True and archive["attempts"] == 3
        assert client.calls == 3
        assert sleeps == list(cfg.purify_backend.backoff_seconds[:2])
        assert store.count() == 0
        assert store.get_active_cursor() == result.cut.cut_msg_id


def test_dedup_threshold_boundary(tmp_path, example_yaml_path):
    base = np.array([1.0, 0, 0, 0, 0, 0, 0, 0], dtype=np.float32)
    def mix(value):
        return np.array([value, np.sqrt(1 - value * value), 0, 0, 0, 0, 0, 0], dtype=np.float32)
    cfg, now, raw, store, embedder, _, pager = _pager(
        tmp_path, example_yaml_path,
        responses=[json.dumps([{"channel": "event", "fact": "covered", "category": "fact", "importance": 3}]),
                   json.dumps([{"channel": "event", "fact": "inserted", "category": "fact", "importance": 3}])],
        hard=50, target=20, vectors={"covered": mix(0.881), "inserted": mix(0.879),
                                      "base": base},
    )
    existing = store.insert("old", base, created_at=123)
    store.mark_accessed([existing], accessed_at=456)
    before = store.get(existing)
    _append_turns(raw, now, 4, text_size=100)
    # First fact is encoded as its stamped text, so map the actual stamped forms.
    date = pager._stamp_date("covered", raw.active_window(0)[-2].ts)
    embedder._vectors[date] = mix(0.881)
    result = pager.evict()
    assert existing in result.updated_ids
    assert store.count() == 1
    updated = store.get(existing)
    assert updated.created_at == before.created_at == 123
    assert updated.access_count == before.access_count == 1
    assert updated.last_accessed == now[0] > before.last_accessed
    assert updated.fact_text == date
    store.close()


def test_cursor_advances_to_cut(tmp_path, example_yaml_path):
    cfg, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], hard=400, target=150,
    )
    for index in range(20):
        # Make the cut after turn two score highest, but leave exactly 400 tokens.
        now[0] += cfg.pager.boundary_gap_cap_seconds if index == 4 else 60
        raw.append("user" if index % 2 == 0 else "assistant", " x" * 25)
    assert pager.window_tokens() == 500

    result = pager.evict()
    assert result.deferred is False
    assert store.count() == 1
    assert _read_archive(result.backup_path).get("pending", False) is False
    assert store.get_active_cursor() == result.cut.cut_msg_id
    assert result.cut.cut_msg_id == raw.active_window(0)[result.cut.cut_index - 1].msg_id
    assert result.cut.cut_index == 6
    assert pager.window_tokens() < 400
    store.close()


def test_oversized_window_falls_back_to_earliest_in_band(tmp_path, example_yaml_path, caplog):
    cfg, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], hard=400, target=150,
    )
    for index in range(34):
        now[0] += 60
        raw.append("user" if index % 2 == 0 else "assistant", " x" * 25)
    before = pager.window_tokens()
    assert before == cfg.window.hard_limit_tokens + 3 * cfg.window.evict_target_tokens

    result = pager.evict()
    assert not result.skipped
    # The target is turn three. The largest prefix in the band ends five turns later.
    expected_turn = 3 + cfg.pager.boundary_buffer_turns
    assert result.cut.cut_index == 2 * expected_turn
    assert pager.window_tokens() == before - 50 * expected_turn < before
    assert caplog.messages.count("buffer band exhausted, cutting at earliest feasible hard boundary") == 1
    store.close()


def test_transaction_atomicity_on_failure(tmp_path, example_yaml_path, monkeypatch):
    _, now, raw, store, embedder, _, pager = _pager(
        tmp_path, example_yaml_path,
        responses=[json.dumps([
            {"channel": "event", "fact": "one", "category": "fact", "importance": 3},
            {"channel": "event", "fact": "two", "category": "fact", "importance": 3},
        ])],
        hard=50, target=20,
    )
    _append_turns(raw, now, 4, text_size=100)
    before = Path(raw.path).read_bytes()
    original = embedder.embed
    calls = [0]
    def failing(texts):
        if texts and texts[0].startswith("["):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError("injected")
        return original(texts)
    monkeypatch.setattr(embedder, "embed", failing)
    with pytest.raises(PagerError):
        pager.evict()
    assert store.count() == 0
    assert store.get_active_cursor() == 0
    assert Path(raw.path).read_bytes() == before
    store.close()


def test_no_extra_llm_and_profile_files_untouched(tmp_path, example_yaml_path):
    _, now, raw, store, _, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], hard=50, target=20,
    )
    _append_turns(raw, now, 4, text_size=100)
    soul = tmp_path / "memory" / "SOUL.md"
    user = tmp_path / "memory" / "USER.md"
    soul.parent.mkdir()
    soul.write_bytes(b"soul")
    user.write_bytes(b"user")
    before = (soul.read_bytes(), user.read_bytes())
    pager.evict()
    assert client.calls == 1
    assert (soul.read_bytes(), user.read_bytes()) == before
    store.close()


def test_estimate_tokens_d13(tmp_path, example_yaml_path):
    cfg = _config(example_yaml_path, tmp_path)
    assert estimate_tokens("hello world", token_estimator="tiktoken", tiktoken_encoding="cl100k_base") > 0
    with pytest.raises(PagerError):
        estimate_tokens("x", token_estimator="network", tiktoken_encoding="cl100k_base")
    estimator = TokenEstimator(
        token_estimator=cfg.window.token_estimator,
        tiktoken_encoding=cfg.window.tiktoken_encoding,
    )
    assert estimator("x") == estimate_tokens(
        "x", token_estimator=cfg.window.token_estimator, tiktoken_encoding=cfg.window.tiktoken_encoding,
    )
    for name in ("context_builder.py", "core.py", "cli_chat.py"):
        source_path = Path("app") / name
        if source_path.exists():
            assert "def estimate_tokens" not in source_path.read_text(encoding="utf-8")
    assert hasattr(__import__("app.memory_pager", fromlist=["estimate_tokens"]), "estimate_tokens")


def test_no_print_no_third_party_logging():
    source = Path("app/memory_pager.py").read_text(encoding="utf-8")
    assert "print(" not in source
    assert all(name not in source for name in ("loguru", "structlog", "logbook"))


def test_force_evict_below_threshold(tmp_path, example_yaml_path, monkeypatch):
    cfg, now, raw, store, _, _, pager = _pager(tmp_path, example_yaml_path, responses=[_valid_facts()])
    with store:
        _append_turns(raw, now, 2)
        assert 0 < pager.window_tokens() < cfg.window.hard_limit_tokens // 2
        assert pager.evict().reason == "below_threshold"
        monkeypatch.setattr(pager, "should_evict", lambda: pytest.fail("force checked the threshold"))
        result = pager.evict(force=True)
        assert not result.skipped
        assert result.evicted_count > 0 and result.cut is not None
        assert store.get_active_cursor() == result.cut.cut_msg_id
        assert store.count() > 0


def test_automatic_evict_keeps_threshold(tmp_path, example_yaml_path):
    _, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[_valid_facts()])
    with store:
        _append_turns(raw, now, 2)
        assert not pager.should_evict()
        result = pager.evict()
        assert result.skipped and result.reason == "below_threshold"
        assert result.backup_path is None
        assert store.get_active_cursor() == store.count() == client.calls == 0
        assert not (tmp_path / "archive").exists()


def test_archive_backup_matches_raw_chunk(tmp_path, example_yaml_path):
    memory_dir = tmp_path / "archives_home"
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], memory_dir=memory_dir,
    )
    with store:
        raw.append("user", "图片\n说明", media_refs=["a.png"])
        raw.append("assistant", "看到了|||不错")
        _append_turns(raw, now, 1)
        original = _raw_payloads(raw)
        result = pager.evict(force=True)
        assert not result.skipped and result.cut is not None
        assert result.backup_path == str(memory_dir / "archive" / f"{now[0]}.json")
        path = Path(result.backup_path)
        assert path.is_absolute()
        archive = _read_archive(path)
        assert list(archive) == [
            "archived_at", "cut_msg_id", "evicted_count", "model", "purify_instruction_sha",
            "messages", "purify_raw", "facts", "purify_error",
        ]
        assert archive["messages"] == original[:result.cut.cut_index]
        assert archive["archived_at"] == now[0]
        assert archive["cut_msg_id"] == result.cut.cut_msg_id
        assert archive["evicted_count"] == result.cut.cut_index
        assert archive["model"] == "fake"
        assert archive["purify_instruction_sha"] == hashlib.sha256(PURIFY_INSTR.encode("utf-8")).hexdigest()[:12]
        assert archive["purify_raw"] == _valid_facts()
        assert archive["purify_error"] is None
        [fact] = archive["facts"]
        assert fact["inserted_id"] in result.inserted_ids
        assert fact["dedup"] == "insert"
        assert fact["stamped"] == store.get(fact["inserted_id"]).fact_text


def test_backup_fsync_failure_aborts_before_purification(tmp_path, example_yaml_path, monkeypatch):
    _, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[_valid_facts()])
    with store:
        _append_turns(raw, now, 2)

        def fail_fsync(_fd):
            raise OSError("injected backup fsync failure")

        monkeypatch.setattr(memory_pager.os, "fsync", fail_fsync)
        with pytest.raises(PagerError, match="injected backup fsync failure") as error:
            pager.evict(force=True)
        assert isinstance(error.value.__cause__, OSError)
        assert store.get_active_cursor() == store.count() == client.calls == 0
        assert not list((tmp_path / "archive").iterdir())


def test_backfill_fsync_failure_keeps_placeholder_and_committed_data(tmp_path, example_yaml_path, monkeypatch):
    _, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[_valid_facts()])
    with store:
        _append_turns(raw, now, 2)
        original = _raw_payloads(raw)
        archive_dir = tmp_path / "archive"
        backup = archive_dir / f"{now[0]}.json"
        original_fsync = memory_pager.os.fsync
        calls = 0

        def fail_backfill_fsync(fd):
            nonlocal calls
            calls += 1
            if calls == 1:
                assert not backup.exists()
                assert (archive_dir / f"{backup.name}.tmp").is_file()
                original_fsync(fd)
            else:
                assert store.count() > 0 and store.get_active_cursor() == original[1]["msg_id"]
                raise OSError("injected backfill fsync failure")

        monkeypatch.setattr(memory_pager.os, "fsync", fail_backfill_fsync)
        with pytest.raises(PagerError, match="injected backfill fsync failure") as error:
            pager.evict(force=True)
        assert isinstance(error.value.__cause__, OSError)
        assert calls == 2 and client.calls == 1
        assert store.count() == 1 and store.get_active_cursor() == original[1]["msg_id"]
        assert set(archive_dir.iterdir()) == {backup}
        payload = _read_archive(backup)
        assert payload["messages"] == original[:2]
        assert payload["purify_raw"] is None
        assert payload["facts"] == []
        assert payload["purify_error"] is None


def test_evict_does_not_modify_raw_log(tmp_path, example_yaml_path):
    _, now, raw, store, _, _, pager = _pager(tmp_path, example_yaml_path, responses=[_valid_facts()])
    with store:
        _append_turns(raw, now, 2)
        before = raw.path.read_bytes()
        count = len(raw.read_all())
        assert not pager.evict(force=True).skipped
        assert raw.path.read_bytes() == before
        assert len(raw.read_all()) == count


def test_purify_failure_keeps_complete_backup(tmp_path, example_yaml_path):
    """B1.6 新语义：三次失败后归档完整，游标推进但不入库。"""
    _, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=["bad"] * 3)
    with store:
        _append_turns(raw, now, 2)
        original = _raw_payloads(raw)
        result = pager.evict(force=True)
        assert result.deferred is True and result.skipped is False and result.reason == "deferred"
        [backup] = (tmp_path / "archive").iterdir()
        assert result.cut is not None
        assert result.backup_path == str(backup)
        assert store.get_active_cursor() == result.cut.cut_msg_id
        assert store.count() == 0
        assert client.calls == 3
        assert backup.suffix == ".json"
        archive = _read_archive(backup)
        assert archive["messages"] == original[:result.cut.cut_index]
        assert isinstance(archive["purify_error"], str) and archive["purify_error"]
        assert archive["facts"] == []
        assert archive["purify_raw"] == "bad"


@pytest.mark.parametrize(("keep", "timestamps"), [(2, (100, 9, 10)), (3, (100, 1, 20, 9, 10))])
def test_archive_retention_uses_numeric_timestamps(tmp_path, example_yaml_path, keep, timestamps):
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=["[]"] * len(timestamps), archive_backups=keep,
    )
    with store:
        _append_turns(raw, now, 2)
        archive = tmp_path / "archive"
        archive.mkdir()
        legacy = archive / "raw_logs.1.jsonl"
        legacy.write_bytes(b"legacy fixture")
        for ts in timestamps:
            now[0] = ts
            store.set_active_cursor(0)
            assert not pager.evict(force=True).skipped
        assert {path.name for path in archive.iterdir()} == {
            f"{ts}.json" for ts in sorted(timestamps)[-keep:]
        } | {legacy.name}
        assert legacy.read_bytes() == b"legacy fixture"


def test_archive_prune_ignores_unrelated_names(tmp_path, example_yaml_path):
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], archive_backups=1,
    )
    with store:
        _append_turns(raw, now, 2)
        archive = tmp_path / "archive"
        archive.mkdir()
        unrelated = ("notes.txt", "abc.json", "1.jsonl", "raw_logs.1.jsonl")
        for name in unrelated:
            (archive / name).write_bytes(b"fixture")
        assert not pager.evict(force=True).skipped
        assert {path.name for path in archive.iterdir()} == {*unrelated, f"{now[0]}.json"}
        for name in unrelated:
            assert (archive / name).read_bytes() == b"fixture"


def test_same_timestamp_does_not_overwrite_existing_backup(tmp_path, example_yaml_path):
    """B1.6 新语义：首次 defer 推进游标；碰撞时自动补齐旧归档，不覆盖旧块。"""
    _, now, raw, store, _, client, pager = _pager(
        tmp_path, example_yaml_path, responses=["bad"] * 3 + ["[]", _valid_facts(), _valid_facts()],
    )
    with store:
        for _ in range(2):
            raw.append("user", "question")
            raw.append("assistant", "answer")
        ts = now[0]
        archive = tmp_path / "archive"
        first = pager.evict(force=True)
        assert first.deferred is True and first.skipped is False and first.reason == "deferred"
        assert first.cut is not None
        assert store.get_active_cursor() == first.cut.cut_msg_id
        assert store.count() == 0
        assert client.calls == 3
        backup = archive / f"{ts}.json"
        assert first.backup_path == str(backup)
        before = _read_archive(backup)
        first_chunk = before["messages"]
        assert first_chunk == _raw_payloads(raw)[:first.cut.cut_index]

        raw.append("user", "question")
        raw.append("assistant", "answer")
        second = pager.evict(force=True)
        second_backup = archive / f"{ts}-1.json"
        assert not second.skipped and second.cut is not None
        assert second.backup_path == str(second_backup)
        start = first.cut.cut_index
        second_chunk = _raw_payloads(raw)[start:start + second.cut.cut_index]
        assert second_chunk != first_chunk
        assert _read_archive(second_backup)["messages"] == second_chunk
        assert _read_archive(backup) == {
            **before, "purify_raw": "[]", "purify_error": None, "pending": False, "drained_at": ts,
        }
        assert client.calls == 5

        now[0] += 1
        raw.append("user", "question")
        raw.append("assistant", "answer")
        third = pager.evict(force=True)
        third_backup = archive / f"{ts + 1}.json"
        assert not third.skipped and third.backup_path == str(third_backup)
        assert set(archive.iterdir()) == {backup, second_backup, third_backup}


def test_same_second_backups_sort_newest_last(tmp_path, example_yaml_path):
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=["[]"] * 3, archive_backups=2,
    )
    archive = tmp_path / "archive"
    paths = [archive / f"{now[0]}{suffix}.json" for suffix in ("", "-1", "-2")]
    chunks = []
    with store:
        raw.append("user", "question")
        raw.append("assistant", "answer")
        for path in paths:
            raw.append("user", "question")
            raw.append("assistant", "answer")
            store.set_active_cursor(0)
            result = pager.evict(force=True)
            assert not result.skipped and result.cut is not None
            assert result.backup_path == str(path)
            chunks.append(_raw_payloads(raw)[:result.cut.cut_index])

        assert set(archive.iterdir()) == set(paths[1:])
        assert len({json.dumps(chunk) for chunk in chunks}) == 3
        assert [_read_archive(path)["messages"] for path in paths[1:]] == chunks[1:]


def test_backup_name_overflow_raises(tmp_path, example_yaml_path, monkeypatch):
    _, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=["[]"])
    with store:
        _append_turns(raw, now, 2)
        original_open = Path.open
        attempts = []

        def occupied(path, mode="r", *args, **kwargs):
            if mode == "x":
                assert path.name.endswith(".json.tmp")
                attempts.append(path.name.removesuffix(".tmp"))
                if len(attempts) > 1001:
                    pytest.fail("continued trying backup names past suffix -1000")
                raise FileExistsError(path.name)
            return original_open(path, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", occupied)
        with pytest.raises(PagerError, match="all names for timestamp"):
            pager.evict(force=True)
        assert attempts == [f"{now[0]}.json"] + [
            f"{now[0]}-{n}.json" for n in range(1, 1001)
        ]
        assert store.get_active_cursor() == store.count() == client.calls == 0
        assert not list((tmp_path / "archive").iterdir())


def test_archive_pairs_raw_response_with_inserted_facts(tmp_path, example_yaml_path):
    response = " \n" + json.dumps([
        {"channel": "event", "fact": "[2020-01-01] 火星项目", "category": "fact", "importance": 4},
        {"channel": "event", "fact": "[2021-03-12] 睡前读书", "category": "lesson", "importance": 2},
    ], indent=2, ensure_ascii=False) + "\r\n "
    _, now, raw, store, embedder, client, pager = _pager(
        tmp_path, example_yaml_path, responses=["not json", response],
    )
    with store:
        _append_turns(raw, now, 2)
        original = _raw_payloads(raw)
        for text, vector in zip(("火星项目", "睡前读书"), np.eye(8, dtype=np.float32)):
            embedder._vectors[pager._stamp_date(text, original[0]["ts"])] = vector
        result = pager.evict(force=True)
        assert not result.skipped and result.cut is not None
        assert client.calls == 2
        archive = _read_archive(result.backup_path)
        assert archive["purify_raw"].encode("utf-8") == response.encode("utf-8")
        assert archive["purify_error"] is None
        assert archive["messages"] == original[:result.cut.cut_index]
        assert archive["archived_at"] == now[0]
        assert len(archive["facts"]) == 2
        assert tuple(fact["inserted_id"] for fact in archive["facts"]) == result.inserted_ids
        assert len(set(result.inserted_ids)) == 2
        for record, entry in zip(archive["facts"], json.loads(response), strict=True):
            memory = store.get(record["inserted_id"])
            assert record == {
                "channel": "event", "fact": entry["fact"].split("] ", 1)[1], "category": entry["category"],
                "importance": entry["importance"], "ts": "", "stamped": memory.fact_text,
                "inserted_id": memory.id, "dedup": "insert", "chunk_id": memory.chunk_id,
            }
            assert (memory.category, memory.importance) == (record["category"], record["importance"])


def test_archive_update_dedup_records_existing_id(tmp_path, example_yaml_path):
    base = np.eye(8, dtype=np.float32)[0]
    _, now, raw, store, embedder, _, pager = _pager(
        tmp_path, example_yaml_path,
        responses=[json.dumps([{"channel": "event", "fact": "covered", "category": "fact", "importance": 3}])],
    )
    with store:
        existing = store.insert("old", base, created_at=123)
        _append_turns(raw, now, 2)
        stamp = pager._stamp_date("covered", raw.read_all()[0].ts)
        embedder._vectors[stamp] = base
        result = pager.evict(force=True)
        assert result.updated_ids == (existing,)
        assert result.inserted_ids == ()
        assert store.count() == 1
        assert _read_archive(result.backup_path)["facts"] == [{
            "channel": "event", "fact": "covered", "category": "fact", "importance": 3,
            "ts": "", "stamped": store.get(existing).fact_text,
            "inserted_id": existing, "dedup": "update", "chunk_id": store.get(existing).chunk_id,
        }]
        assert store.get(existing).fact_text == stamp


@pytest.mark.parametrize("channel_fields", [{}, {"channel": "other"}], ids=["missing", "non-event"])
def test_invalid_channel_defers_after_backend_attempts(tmp_path, example_yaml_path, channel_fields):
    response = " \n" + json.dumps([
        {"channel": "event", "fact": "valid fact", "category": "fact", "importance": 3, "ts": ""},
        {**channel_fields, "fact": "invalid channel fact", "category": "fact", "importance": 3, "ts": ""},
    ]) + "\n"
    max_attempts = 4
    cfg, now, raw, store, _, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[response] * (2 * max_attempts),
        backend_overrides={"max_attempts": max_attempts},
    )
    with store:
        _append_turns(raw, now, 2)
        assert pager._purify(raw.read_all()[:2]) is None
        assert client.calls == cfg.purify_backend.max_attempts

        before_calls = client.calls
        before_cursor, before_count = store.get_active_cursor(), store.count()
        before_raw = raw.path.read_bytes()
        result = pager.evict(force=True)
        assert result.reason == "deferred" and result.deferred is True
        assert client.calls - before_calls == cfg.purify_backend.max_attempts
        assert store.count() == before_count
        assert store.get_active_cursor() == result.cut.cut_msg_id > before_cursor
        assert raw.path.read_bytes() == before_raw
        archive = _read_archive(result.backup_path)
        assert archive["pending"] is True
        assert archive["attempts"] == cfg.purify_backend.max_attempts
        assert archive["purify_error"] == f"ValueError: invalid channel: {channel_fields.get('channel')!r}"
        assert archive["purify_raw"] == response
        assert archive["facts"] == []


def _glossary_fact(**overrides):
    return {
        "channel": "glossary", "fact": "", "category": "fact", "importance": 3, "ts": "",
        "term": "晨间盘点", "aliases": [], "definition": "早晨回顾待办事项的流程", **overrides,
    }


@pytest.mark.parametrize("field, value", [
    pytest.param("term", None, id="missing-term"),
    pytest.param("term", "", id="empty-term"),
    pytest.param("term", 42, id="non-string-term"),
    pytest.param("definition", None, id="missing-definition"),
    pytest.param("definition", "  ", id="blank-definition"),
    pytest.param("definition", [], id="non-string-definition"),
    pytest.param("aliases", "盘点", id="non-list-aliases"),
    pytest.param("aliases", ["盘点", 42], id="non-string-alias"),
    pytest.param("aliases", [""], id="empty-alias"),
    pytest.param("fact", 42, id="non-string-fact"),
    pytest.param("fact", "[2024-02-29] 助手表示会提醒", id="assistant-speech"),
    pytest.param("fact", "光\ud800", id="surrogate-fact"),
    pytest.param("term", "光\ud800", id="surrogate-term"),
    pytest.param("definition", "光\ud800", id="surrogate-definition"),
    pytest.param("aliases", ["光\ud800"], id="surrogate-alias"),
    pytest.param("category", "other", id="invalid-category"),
    pytest.param("importance", True, id="invalid-importance"),
])
def test_invalid_glossary_defers_after_backend_attempts(tmp_path, example_yaml_path, field, value):
    glossary = _glossary_fact()
    if value is None:
        del glossary[field]
    else:
        glossary[field] = value
    response = " \n" + json.dumps([*json.loads(_valid_facts()), glossary]) + "\r\n "
    max_attempts = 4
    cfg, now, raw, store, _, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[response] * (2 * max_attempts),
        backend_overrides={"max_attempts": max_attempts},
    )
    with store:
        _append_turns(raw, now, 2)
        assert pager._purify(raw.read_all()[:2]) is None
        assert client.calls == cfg.purify_backend.max_attempts

        before_calls = client.calls
        before_cursor, before_count = store.get_active_cursor(), store.count()
        before_raw = raw.path.read_bytes()
        result = pager.evict(force=True)
        assert result.reason == "deferred" and result.deferred is True
        assert result.inserted_ids == result.updated_ids == ()
        assert client.calls - before_calls == cfg.purify_backend.max_attempts
        assert store.count() == before_count
        assert store.get_active_cursor() == result.cut.cut_msg_id > before_cursor
        assert raw.path.read_bytes() == before_raw
        archive = _read_archive(result.backup_path)
        assert archive["pending"] is True
        assert archive["attempts"] == cfg.purify_backend.max_attempts
        assert archive["purify_error"].startswith("ValueError: ")
        assert archive["purify_raw"] == response
        assert archive["facts"] == []


@pytest.mark.parametrize("aliases_value", [None, "omitted"], ids=["null-aliases", "missing-aliases"])
def test_glossary_without_aliases_defaults_to_empty_list(tmp_path, example_yaml_path, aliases_value):
    # v0.3 A3：aliases 键缺失或显式为 None 时不再整批 defer，按 [] 入库；
    # term / definition 缺失或非法仍走 defer（见 test_invalid_glossary_defers_after_backend_attempts）。
    glossary = _glossary_fact()
    if aliases_value is None:
        glossary["aliases"] = None
    else:
        del glossary["aliases"]
    response = json.dumps([glossary], ensure_ascii=False)
    expected_text = "词条：晨间盘点｜别名：（无）｜定义：早晨回顾待办事项的流程"
    vector = np.eye(8, dtype=np.float32)[0]
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[response], vectors={expected_text: vector},
    )
    with store:
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        assert result.reason == "ok" and result.deferred is False
        (identifier,) = result.inserted_ids
        assert result.updated_ids == ()
        assert store.count() == 1
        memory = store.get(identifier)
        assert (memory.channel, memory.term, memory.chunk_id, memory.ts) == ("glossary", "晨间盘点", None, None)
        assert memory.aliases == "[]"
        assert memory.fact_text == expected_text
        np.testing.assert_array_equal(memory.embedding, vector)
        archive = _read_archive(result.backup_path)
        assert archive["purify_error"] is None
        assert archive["purify_raw"] == response
        (fact,) = archive["facts"]
        assert fact["aliases"] == [] and fact["dedup"] == "insert" and fact["inserted_id"] == identifier


@pytest.mark.parametrize("aliases, expected_aliases, expected_text, omit_fact", [
    ([], [], "词条：晨间盘点｜别名：（无）｜定义：早晨回顾待办事项的流程", False),
    (["盘点", "晨检", "盘点"], ["盘点", "晨检"], "词条：晨间盘点｜别名：盘点、晨检｜定义：早晨回顾待办事项的流程", True),
], ids=["no-aliases", "multiple-aliases"])
def test_glossary_insert_and_archive(tmp_path, example_yaml_path, aliases, expected_aliases, expected_text, omit_fact):
    glossary = _glossary_fact(term=" 晨间盘点 ", aliases=aliases, definition="早晨回顾待办事项的流程  ", ts="2024-02-29")
    if omit_fact:
        del glossary["fact"]
    response = " \n" + json.dumps([glossary], indent=2, ensure_ascii=False) + "\r\n "
    vector = np.eye(8, dtype=np.float32)[0]
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[response], vectors={expected_text: vector},
    )
    with store:
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        assert result.reason == "ok" and result.updated_ids == ()
        (identifier,) = result.inserted_ids
        assert store.count() == 1
        memory = store.get(identifier)
        assert (memory.channel, memory.term, memory.chunk_id, memory.ts) == ("glossary", "晨间盘点", None, None)
        assert memory.aliases == json.dumps(expected_aliases, ensure_ascii=False)
        assert memory.fact_text == expected_text
        np.testing.assert_array_equal(memory.embedding, vector)
        archive = _read_archive(result.backup_path)
        assert set(archive) == {
            "archived_at", "cut_msg_id", "evicted_count", "model", "purify_instruction_sha", "messages",
            "purify_raw", "facts", "purify_error",
        }
        assert archive["purify_error"] is None
        assert archive["purify_raw"] == response
        assert archive["facts"] == [{
            "channel": "glossary", "fact": "", "category": "fact", "importance": 3, "ts": "",
            "term": " 晨间盘点 ", "aliases": expected_aliases, "definition": "早晨回顾待办事项的流程  ",
            "stamped": expected_text, "inserted_id": identifier, "dedup": "insert", "chunk_id": None,
        }]


def test_glossary_strips_mixed_unicode_term_for_storage_and_embedding(tmp_path, example_yaml_path):
    term = "\u3000\tAI 词条 \u3000"
    text = "词条：AI 词条｜别名：（无）｜定义：示例"
    vector = np.eye(8, dtype=np.float32)[0]
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[json.dumps([_glossary_fact(term=term, definition="示例")])],
        vectors={text: vector},
    )
    with store:
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        (identifier,) = result.inserted_ids
        memory = store.get(identifier)
        assert memory.term == "AI 词条"
        assert memory.fact_text == text
        np.testing.assert_array_equal(memory.embedding, vector)
        assert _read_archive(result.backup_path)["facts"][0]["term"] == term


def test_glossary_upsert_normalized_term_across_evictions(tmp_path, example_yaml_path):
    first = _glossary_fact(term="Straße", aliases=["旧称"], definition="旧定义")
    second = _glossary_fact(term="  STRASSE ", aliases=["新称", "新称"], definition="新定义", category="lesson", importance=5)
    first_text = "词条：Straße｜别名：旧称｜定义：旧定义"
    second_text = "词条：STRASSE｜别名：新称｜定义：新定义"
    old_vector, new_vector = np.eye(8, dtype=np.float32)[:2]
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[json.dumps([item]) for item in (first, second)],
        vectors={first_text: old_vector, second_text: new_vector},
    )
    with store:
        _append_turns(raw, now, 2)
        first_result = pager.evict(force=True)
        (identifier,) = first_result.inserted_ids
        before = store.get(identifier)
        assert before.fact_text == first_text and before.aliases == '["旧称"]'
        np.testing.assert_array_equal(before.embedding, old_vector)
        _append_turns(raw, now, 1)
        result = pager.evict(force=True)
        assert result.updated_ids == (identifier,) and result.inserted_ids == ()
        assert store.count() == 1
        after = store.get(identifier)
        assert after.created_at == before.created_at
        assert after.last_accessed == now[0] > before.last_accessed
        assert (after.channel, after.term, after.chunk_id, after.ts) == ("glossary", "STRASSE", None, None)
        assert (after.category, after.importance) == ("lesson", 5)
        assert after.fact_text == second_text and after.aliases == '["新称"]'
        np.testing.assert_array_equal(after.embedding, new_vector)
        assert _read_archive(result.backup_path)["facts"] == [{
            **second, "aliases": ["新称"], "stamped": second_text, "inserted_id": identifier,
            "dedup": "update", "chunk_id": None,
        }]


@pytest.mark.parametrize("threshold, vector_index, should_update", [
    (0.88, 0, True), (0.88, 1, False), (1.0, 0, False),
], ids=["above", "below", "equal"])
def test_glossary_upsert_uses_strict_configured_cosine_threshold(
    tmp_path, example_yaml_path, threshold, vector_index, should_update,
):
    text = "词条：晨间盘点｜别名：（无）｜定义：早晨回顾待办事项的流程"
    basis = np.eye(8, dtype=np.float32)
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[json.dumps([_glossary_fact()])],
        vectors={text: basis[vector_index]}, pager_overrides={
            "glossary_upsert_threshold": threshold, "glossary_upsert_cross_term_threshold": threshold,
        },
    )
    with store:
        existing = store.insert("旧词条", basis[0], channel="glossary", term="其他词", created_at=123)
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        if should_update:
            assert result.updated_ids == (existing,) and result.inserted_ids == ()
            assert store.count() == 1
            assert store.get(existing).created_at == 123
            assert store.get(existing).fact_text == text
            assert store.get(existing).term == "晨间盘点"
        else:
            assert result.updated_ids == ()
            (identifier,) = result.inserted_ids
            assert store.count() == 2
            assert store.get(existing).fact_text == "旧词条"
            assert store.get(identifier).fact_text == text


@pytest.mark.parametrize("stored_term, similarity, pager_overrides, should_update", [
    (" A I 晨间盘点 ", 0.0, None, True),
    ("其他词", 0.90, None, False),
    ("其他词", 0.95, None, False),
    ("其他词", 0.96, None, True),
    ("其他词", 0.90, {"glossary_upsert_threshold": 0.88, "glossary_upsert_cross_term_threshold": 0.88}, True),
], ids=["same-term-ignores-cosine", "between-thresholds", "equal-to-cross-term", "above-cross-term", "legacy-threshold"])
def test_glossary_upsert_cross_term_threshold(
    tmp_path, example_yaml_path, monkeypatch, stored_term, similarity, pager_overrides, should_update,
):
    # Inject the exact cosine, especially at the strict 0.95 boundary (float32 embeddings round).
    monkeypatch.setattr(memory_pager, "cosine", lambda a, b: similarity)
    vector = np.eye(8, dtype=np.float32)[0]
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[json.dumps([_glossary_fact(term="a i 晨间盘点")])],
        pager_overrides=pager_overrides,
    )
    with store:
        existing = store.insert(
            "旧词条", vector, channel="glossary", term=stored_term, created_at=123, chunk_id="old-chunk", ts=456,
        )
        before = store.get(existing)
        assert (before.chunk_id, before.ts) == ("old-chunk", 456)
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        text = "词条：a i 晨间盘点｜别名：（无）｜定义：早晨回顾待办事项的流程"
        if should_update:
            assert result.updated_ids == (existing,) and result.inserted_ids == ()
            assert store.count() == 1
            memory = store.get(existing)
            assert (memory.channel, memory.term, memory.fact_text) == ("glossary", "a i 晨间盘点", text)
            assert (memory.created_at, memory.chunk_id, memory.ts) == (123, None, None)
        else:
            assert result.updated_ids == ()
            (identifier,) = result.inserted_ids
            assert store.count() == 2
            assert store.get(existing).fact_text == "旧词条"
            memory = store.get(identifier)
            assert (memory.channel, memory.term, memory.fact_text) == ("glossary", "a i 晨间盘点", text)


def test_glossary_upsert_uses_first_match_by_creation_time_then_id(tmp_path, example_yaml_path):
    text = "词条：晨间盘点｜别名：（无）｜定义：早晨回顾待办事项的流程"
    unit, other = np.eye(8, dtype=np.float32)[:2]
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[json.dumps([_glossary_fact()])], vectors={text: unit},
    )
    with store:
        for identifier, created_at, term, vector in (
            ("z-old", 123, "晨间盘点", unit),
            ("0-new", 124, "晨间盘点", unit),
            ("a-old", 123, "其他词", 0.96 * unit + 0.28 * other),
        ):
            store.insert(identifier, vector, channel="glossary", term=term, memory_id=identifier, created_at=created_at)
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        assert result.updated_ids == ("a-old",) and result.inserted_ids == ()
        assert {memory.id: memory.fact_text for memory in store.all_memories()} == {
            "a-old": text, "z-old": "z-old", "0-new": "0-new",
        }


@pytest.mark.parametrize("glossary_first", [False, True], ids=["event-first", "glossary-first"])
def test_glossary_and_event_never_deduplicate_each_other(tmp_path, example_yaml_path, glossary_first):
    glossary = _glossary_fact()
    event = {"channel": "event", "fact": "晨间盘点完成", "category": "fact", "importance": 3, "ts": "2024-02-29"}
    facts = [glossary, event] if glossary_first else [event, glossary]
    glossary_text = "词条：晨间盘点｜别名：（无）｜定义：早晨回顾待办事项的流程"
    vector = np.eye(8, dtype=np.float32)[0]
    _, now, raw, store, embedder, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[json.dumps(facts)], vectors={glossary_text: vector},
    )
    with store:
        _append_turns(raw, now, 2)
        event_text = pager._stamp_date(event["fact"], raw.read_all()[0].ts)
        embedder._vectors[event_text] = vector
        result = pager.evict(force=True)
        assert result.updated_ids == () and len(result.inserted_ids) == 2
        assert store.count() == 2
        assert {memory.channel: memory.fact_text for memory in store.all_memories()} == {
            "event": event_text, "glossary": glossary_text,
        }
        for memory in store.all_memories():
            np.testing.assert_array_equal(memory.embedding, vector)


def test_glossary_upsert_sees_new_rows_in_same_batch(tmp_path, example_yaml_path):
    facts = [_glossary_fact(definition="最初定义"), _glossary_fact(definition="最终定义")]
    first_text = "词条：晨间盘点｜别名：（无）｜定义：最初定义"
    last_text = "词条：晨间盘点｜别名：（无）｜定义：最终定义"
    first_vector, last_vector = np.eye(8, dtype=np.float32)[:2]
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[json.dumps(facts)], vectors={first_text: first_vector, last_text: last_vector},
    )
    with store:
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        (identifier,) = result.inserted_ids
        assert result.updated_ids == (identifier,)
        assert store.count() == 1
        assert store.get(identifier).fact_text == last_text
        np.testing.assert_array_equal(store.get(identifier).embedding, last_vector)
        assert _read_archive(result.backup_path)["facts"] == [
            {**facts[0], "stamped": first_text, "inserted_id": identifier, "dedup": "insert", "chunk_id": None},
            {**facts[1], "stamped": last_text, "inserted_id": identifier, "dedup": "update", "chunk_id": None},
        ]


@pytest.mark.parametrize("drain", [False, True], ids=["evict", "drain"])
@pytest.mark.parametrize("success", [True, False], ids=["success", "defer"])
def test_purification_logs_one_summary_per_chunk(tmp_path, example_yaml_path, caplog, drain, success):
    events = json.loads(_valid_facts(count=2))
    for event in events:
        event["ts"] = "2024-02-29"
    response = json.dumps([*events, _glossary_fact()])
    attempts = ["not JSON", response] if success else ["not JSON"] * 3
    responses = ["not JSON"] * 3 + attempts if drain else attempts
    _, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=responses)
    with store:
        _append_turns(raw, now, 2)
        if drain:
            result = pager.evict(force=True)
            assert result.deferred is True and pager.pending_count() == 1
            caplog.clear()
        before_calls = client.calls
        with caplog.at_level(logging.INFO, logger=memory_pager.__name__):
            if drain:
                assert pager.drain_pending() == ((1, 0) if success else (0, 1))
            else:
                result = pager.evict(force=True)
                assert result.deferred is (not success)
        assert client.calls - before_calls == len(attempts)
        archive = _read_archive(result.backup_path)
        assert len(archive["messages"]) == result.evicted_count == 2
        records = [record for record in caplog.records if record.name == memory_pager.__name__]
        (summary,) = [record for record in records if record.getMessage().startswith("memory purification summary:")]
        assert summary.levelno == (logging.INFO if success else logging.WARNING)
        counts = "facts=3 event=2 glossary=1" if success else "facts=0 event=0 glossary=0"
        assert summary.getMessage() == (
            f"memory purification summary: {counts} attempts={len(attempts)} "
            f"deferred={not success} chunk_messages=2"
        )
        attempt_failures = [record for record in records if record.getMessage().startswith(
            "memory purification attempt failed:"
        )]
        assert [record.levelno for record in attempt_failures] == [logging.WARNING] * (1 if success else 3)
        if success and not drain:
            assert list(archive) == [
                "archived_at", "cut_msg_id", "evicted_count", "model", "purify_instruction_sha", "messages",
                "purify_raw", "facts", "purify_error",
            ]


@pytest.mark.parametrize("ts_fields, expected_local", [
    ({"ts": "2024-02-29"}, datetime(2024, 2, 29)),
    ({"ts": "2024-02-29 13:45"}, datetime(2024, 2, 29, 13, 45)),
    ({"ts": ""}, None),
    ({"ts": "2024-02-29T13:45"}, None),
    ({}, None),
    ({"ts": 1700000000}, None),
], ids=["date", "minute", "empty", "invalid", "missing", "non-string"])
def test_event_timestamp_parses_or_falls_back(tmp_path, example_yaml_path, caplog, ts_fields, expected_local):
    response = json.dumps([
        {"channel": "event", "fact": "event detail", "category": "fact", "importance": 3, **ts_fields},
    ])
    cfg, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[response])
    zone = ZoneInfo(cfg.timezone)
    with store:
        _append_turns(raw, now, 2)
        chunk_ts = raw.read_all()[0].ts  # The only user message in the evictable first turn.
        with caplog.at_level("WARNING", logger=memory_pager.__name__):
            result = pager.evict(force=True)
        assert result.reason == "ok" and result.deferred is False
        assert client.calls == 1
        (identifier,) = result.inserted_ids
        memory = store.get(identifier)
        warnings = [record for record in caplog.records if record.name == memory_pager.__name__]
        if expected_local is None:
            assert memory.ts == chunk_ts
            assert len(warnings) == 1
            assert "using chunk timestamp" in warnings[0].getMessage()
        else:
            assert memory.ts == int(expected_local.replace(tzinfo=zone).timestamp())
            assert warnings == []
        assert memory.created_at == chunk_ts
        assert memory.fact_text == f"[{datetime.fromtimestamp(chunk_ts, zone):%Y-%m-%d}] event detail"
        archive = _read_archive(result.backup_path)
        ts_raw = ts_fields.get("ts")
        assert archive["facts"][0]["ts"] == (ts_raw if isinstance(ts_raw, str) else "")


def test_event_chunk_id_and_timestamp_shared_by_insert_and_dedup_batch(tmp_path, example_yaml_path):
    response = json.dumps([
        {"channel": "event", "fact": "updated event", "category": "fact", "importance": 3, "ts": "2024-01-02"},
        {"channel": "event", "fact": "new event", "category": "fact", "importance": 3, "ts": "2024-01-03"},
    ])
    cfg, now, raw, store, embedder, _, pager = _pager(tmp_path, example_yaml_path, responses=[response])
    zone = ZoneInfo(cfg.timezone)
    old_vector, new_vector = np.eye(8, dtype=np.float32)[:2]
    with store:
        old_id = store.insert("old event", old_vector, created_at=123, chunk_id="old-chunk", ts=456)
        _append_turns(raw, now, 2)
        chunk_ts = raw.read_all()[0].ts
        date = datetime.fromtimestamp(chunk_ts, zone).strftime("%Y-%m-%d")
        embedder._vectors[f"[{date}] updated event"] = old_vector
        embedder._vectors[f"[{date}] new event"] = new_vector

        result = pager.evict(force=True)
        assert result.reason == "ok"
        assert result.updated_ids == (old_id,)
        (new_id,) = result.inserted_ids
        updated, inserted = store.get(old_id), store.get(new_id)
        assert store.count() == 2
        assert updated.channel == inserted.channel == "event"
        assert updated.aliases == inserted.aliases == "[]"
        assert updated.chunk_id == inserted.chunk_id != "old-chunk"
        assert re.fullmatch(r"[0-9a-f]{32}", inserted.chunk_id)
        assert updated.ts == int(datetime(2024, 1, 2, tzinfo=zone).timestamp())
        assert inserted.ts == int(datetime(2024, 1, 3, tzinfo=zone).timestamp())
        assert updated.created_at == 123
        assert inserted.created_at == chunk_ts
        assert [fact["chunk_id"] for fact in _read_archive(result.backup_path)["facts"]] == [inserted.chunk_id] * 2


def test_purify_instruction_sha_tracks_instruction(tmp_path, example_yaml_path):
    fingerprints = []
    for index, instruction in enumerate((PURIFY_INSTR, "修订后的提纯指令", PURIFY_INSTR)):
        _, now, raw, store, _, _, pager = _pager(
            tmp_path / str(index), example_yaml_path, responses=["[]"], purify_instruction=instruction,
        )
        with store:
            _append_turns(raw, now, 2)
            archive = _read_archive(pager.evict(force=True).backup_path)
            fingerprints.append(archive["purify_instruction_sha"])
            assert fingerprints[-1] == hashlib.sha256(instruction.encode("utf-8")).hexdigest()[:12]
    assert fingerprints[0] == fingerprints[2] != fingerprints[1]


def test_archive_placeholder_written_before_purify_call(tmp_path, example_yaml_path, monkeypatch):
    _, now, raw, store, _, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], archive_backups=1,
    )
    with store:
        _append_turns(raw, now, 2)
        original = _raw_payloads(raw)
        archive_dir = tmp_path / "archive"
        archive_dir.mkdir()
        (archive_dir / "1.json").write_text("{}", encoding="utf-8")
        backup = archive_dir / f"{now[0]}.json"
        # B1.6 新语义：evict 走能记录尝试次数的提纯入口。
        purify = pager._purify_with_attempts
        seen = []

        def inspect_placeholder(chunk):
            assert set(archive_dir.iterdir()) == {backup}
            payload = _read_archive(backup)
            assert payload["messages"] == original[:len(chunk)]
            assert payload["purify_raw"] is None
            assert payload["facts"] == []
            assert payload["purify_error"] is None
            assert store.count() == store.get_active_cursor() == client.calls == 0
            seen.append(backup)
            return purify(chunk)

        monkeypatch.setattr(pager, "_purify_with_attempts", inspect_placeholder)
        result = pager.evict(force=True)
        assert not result.skipped and seen == [Path(result.backup_path)]


def test_legacy_jsonl_backups_are_untouched(tmp_path, example_yaml_path):
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=["[]", "[]"], archive_backups=1,
    )
    with store:
        archive = tmp_path / "archive"
        archive.mkdir()
        legacy = {archive / f"raw_logs.{part}.jsonl": part.encode() for part in ("100", "200", "abc")}
        for path, contents in legacy.items():
            path.write_bytes(contents)
        _append_turns(raw, now, 2)
        first = pager.evict(force=True)
        _append_turns(raw, now, 1)
        second = pager.evict(force=True)
        assert not first.skipped and not second.skipped and first.backup_path != second.backup_path
        assert set(archive.iterdir()) == {*legacy, Path(second.backup_path)}
        assert {path: path.read_bytes() for path in legacy} == legacy


@pytest.mark.parametrize("keep", [2, 1])
def test_clock_rollback_keeps_current_archive_within_limit(tmp_path, example_yaml_path, keep):
    response = _valid_facts()
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=["[]", "[]", response], archive_backups=keep,
    )
    with store:
        _append_turns(raw, now, 2)
        archive_dir = tmp_path / "archive"
        for ts in (200, 201):
            now[0] = ts
            store.set_active_cursor(0)
            assert not pager.evict(force=True).skipped
        assert {path.name for path in archive_dir.iterdir()} == ({"201.json", "200.json"} if keep == 2 else {"201.json"})

        now[0] = 50
        store.set_active_cursor(0)
        result = pager.evict(force=True)
        assert not result.skipped and result.cut is not None
        assert {path.name for path in archive_dir.iterdir()} == ({"201.json", "50.json"} if keep == 2 else {"50.json"})
        assert result.backup_path == str(archive_dir / "50.json")
        archive = _read_archive(result.backup_path)
        assert archive["archived_at"] == 50
        assert archive["purify_raw"] == response and archive["purify_error"] is None
        assert archive["messages"] == _raw_payloads(raw)[:result.cut.cut_index]
        [record] = archive["facts"]
        assert result.inserted_ids == (record["inserted_id"],)
        assert record["dedup"] == "insert"
        assert record["stamped"] == store.get(record["inserted_id"]).fact_text


def test_purify_call_exception_records_error_and_null_raw(tmp_path, example_yaml_path, monkeypatch):
    """B1.6 新语义：调用异常耗尽新重试上限后推进游标并缓存。"""
    cfg, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[_valid_facts()])
    with store:
        _append_turns(raw, now, 2)

        def fail_chat(**kwargs):
            client.calls += 1
            raise RuntimeError("boom")

        monkeypatch.setattr(client, "chat", fail_chat)
        result = pager.evict(force=True)
        assert result.deferred is True and result.skipped is False and result.reason == "deferred"
        assert client.calls == cfg.purify_backend.max_attempts
        archive = _read_archive(result.backup_path)
        assert archive["purify_error"] == "RuntimeError: boom"
        assert archive["purify_raw"] is None
        assert archive["facts"] == []
        assert store.count() == 0
        assert store.get_active_cursor() == result.cut.cut_msg_id


def test_transaction_rollback_leaves_no_facts_in_archive(tmp_path, example_yaml_path, monkeypatch):
    _, now, raw, store, embedder, _, pager = _pager(tmp_path, example_yaml_path, responses=[_valid_facts(2)])
    with store:
        _append_turns(raw, now, 2)
        embed = embedder.embed
        fact_calls = 0

        def failing(texts):
            nonlocal fact_calls
            if texts and texts[0].startswith("["):
                fact_calls += 1
                if fact_calls == 2:
                    raise RuntimeError("injected")
            return embed(texts)

        monkeypatch.setattr(embedder, "embed", failing)
        with pytest.raises(PagerError, match="injected"):
            pager.evict(force=True)
        assert store.count() == store.get_active_cursor() == 0
        [backup] = (tmp_path / "archive").iterdir()
        archive = _read_archive(backup)
        assert archive["messages"] == _raw_payloads(raw)[:2]
        assert archive["facts"] == []
        assert archive["purify_raw"] is None
        assert archive["purify_error"] is None


def test_model_field_prefers_client_model_attribute(tmp_path, example_yaml_path):
    _, now, raw, store, _, _, pager = _pager(tmp_path, example_yaml_path, responses=["[]"])
    with store:
        _append_turns(raw, now, 2)
        pager._client = FakeClient(["[]"], name="glm-x")
        first = pager.evict(force=True)
        assert _read_archive(first.backup_path)["model"] == "glm-x"
        _append_turns(raw, now, 1)
        client = FakeClient(["[]"], name="glm-x")
        client.model = "m"
        pager._client = client
        second = pager.evict(force=True)
        assert _read_archive(second.backup_path)["model"] == "m"


@pytest.mark.parametrize("fact", [
    "助手表示届时会翻记录对账",
    "assistant 会翻记录对账",
    "AI 表示会记住",
])
def test_assistant_speech_facts_are_rejected(tmp_path, example_yaml_path, fact):
    response = json.dumps([
        {"fact": f"[2020-01-01] {fact}", "category": "fact", "importance": 3},
        {"fact": "[2020-01-01] 用户喜欢在冬天看雪", "category": "fact", "importance": 3},
    ])
    _, _, _, _, _, _, pager = _pager(tmp_path, example_yaml_path, responses=[response])
    assert pager._purify([RawMessage(1, 1765121400, "user", "hi", ())]) is None


@pytest.mark.parametrize("fact", [
    "用户向 AI 承诺：那趟看雪旅行会带上 AI",
    "用户承诺带助手一起去看雪",
    "用户与助手相处亲昵，会称助手为宝宝",
    "用户认为 AI 时代老师讲课不如 LLM 讲得明白",
    "双方约定 assistant 要提醒用户复习并抽查",
    "用户希望助手提醒其复习",
    "蛋白质组学老师的办公室在生命楼 D214",
])
def test_user_facts_pass_assistant_speech_guard(tmp_path, example_yaml_path, fact):
    response = json.dumps([{"channel": "event", "fact": fact, "category": "fact", "importance": 3}])
    _, _, _, _, _, _, pager = _pager(tmp_path, example_yaml_path, responses=[response])
    normalized, raw = pager._purify([RawMessage(1, 1765121400, "user", "hi", ())])
    assert normalized == [{"channel": "event", "fact": fact, "category": "fact", "importance": 3, "ts": ""}]
    assert raw == response


def test_assistant_speech_failure_keeps_state_untouched(tmp_path, example_yaml_path):
    """B1.6 新语义：仍拒绝助手发言，不改日志或入库，仅推进游标。"""
    cfg, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[
        json.dumps([{"fact": "助手表示届时会翻记录对账", "category": "fact", "importance": 3}]),
    ] * 3)
    with store:
        _append_turns(raw, now, 2)
        before_raw = raw.path.read_bytes()
        original = _raw_payloads(raw)
        result = pager.evict(force=True)
        assert result.deferred is True and result.skipped is False and result.reason == "deferred"
        assert client.calls == cfg.purify_backend.max_attempts == 3
        assert store.count() == 0
        assert store.get_active_cursor() == result.cut.cut_msg_id
        assert raw.path.read_bytes() == before_raw
        archive = _read_archive(result.backup_path)
        assert archive["messages"] == original[:result.cut.cut_index]
        assert archive["facts"] == []
        assert isinstance(archive["purify_error"], str) and archive["purify_error"]
        assert "assistant speech in fact" in archive["purify_error"]
        assert archive["purify_raw"] == json.dumps([{"fact": "助手表示届时会翻记录对账", "category": "fact", "importance": 3}])


def test_assistant_speech_retries_like_invalid_json(tmp_path, example_yaml_path):
    """B1.6 新语义：校验失败按后端配置共尝试三次。"""
    _, _, _, _, _, client, pager = _pager(
        tmp_path, example_yaml_path,
        responses=[json.dumps([{"fact": "AI 表示会记住", "category": "fact", "importance": 3}])] * 3,
    )
    chunk = [RawMessage(1, 1765121400, "user", "hi", ())]
    assert pager._purify(chunk) is None and client.calls == 3
    _, _, _, _, _, client, pager = _pager(tmp_path / "bad", example_yaml_path, responses=["not json", _valid_facts()])
    assert pager._purify(chunk) is not None and client.calls == 2


def test_purify_instruction_v5_fingerprint_changed():
    from app.cli_chat import PURIFY_INSTRUCTION

    assert hashlib.sha256(PURIFY_INSTRUCTION.encode("utf-8")).hexdigest()[:12] != "33f2b3fb4b48"
    assert "双方约定要写成「双方约定……」，不要弱化成「用户希望……」。" in PURIFY_INSTRUCTION
    assert "严禁记录 [assistant] 的任何表述、承诺、反应或后续行为" in PURIFY_INSTRUCTION


def test_purify_rejects_lone_surrogate_fact(tmp_path, example_yaml_path):
    """B1.6 新语义：所有后端尝试均校验并拒绝孤立代理项。"""
    response = json.dumps([{"fact": "emoji \ud83d", "category": "fact", "importance": 3}], ensure_ascii=False)
    assert any(0xD800 <= ord(char) <= 0xDFFF for char in response)  # ensure_ascii=False keeps it raw.
    cfg, _, _, _, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[response] * 3)
    chunk = [RawMessage(1, 1765121400, "user", "hi", ())]
    assert pager._purify(chunk) is None
    assert client.calls == cfg.purify_backend.max_attempts
    assert pager._last_purify_error.startswith("ValueError: fact contains lone surrogate")

    # Control: a well-formed surrogate pair (real emoji) is not touched by the guard.
    emoji = "emoji \U0001F600"
    valid = json.dumps([{"channel": "event", "fact": emoji, "category": "fact", "importance": 3}], ensure_ascii=False)
    _, _, _, _, _, client, pager = _pager(tmp_path / "emoji", example_yaml_path, responses=[valid])
    normalized, raw = pager._purify(chunk)
    assert normalized == [{"channel": "event", "fact": emoji, "category": "fact", "importance": 3, "ts": ""}]
    assert raw == valid and client.calls == 1
    store = pager._store
    store.close()


def test_evict_lone_surrogate_response_falls_back_to_purify_failed(tmp_path, example_yaml_path):
    """B1.6 新语义：原样缓存失败响应，只推进游标，不入库。"""
    response = json.dumps([{"fact": "emoji \ud83d", "category": "fact", "importance": 3}], ensure_ascii=False)
    cfg, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[response] * 3)
    with store:
        _append_turns(raw, now, 2)
        before_raw = raw.path.read_bytes()
        result = pager.evict(force=True)
        assert result.deferred is True and result.skipped is False and result.reason == "deferred"
        assert result.backup_path and Path(result.backup_path).is_file()
        assert client.calls == cfg.purify_backend.max_attempts
        assert store.count() == 0 and store.get_active_cursor() == result.cut.cut_msg_id
        assert raw.path.read_bytes() == before_raw
        archive = _read_archive(result.backup_path)
        assert archive["facts"] == []
        assert archive["purify_error"].startswith("ValueError: fact contains lone surrogate")
        assert archive["purify_raw"] == response  # Round-trips the lone surrogate verbatim.
        assert archive["messages"] == _raw_payloads(raw)[:result.cut.cut_index]
        assert list((tmp_path / "archive").glob("*.tmp")) == []


def test_atomic_write_json_is_byte_identical_for_clean_text(tmp_path):
    samples = [
        " \n" + json.dumps([{"fact": "[2020-01-01] 火星项目", "category": "fact", "importance": 4}],
                           indent=2, ensure_ascii=False) + "\r\n ",
        "emoji \U0001F600 pair",
        "",
        "plain\r\n",
        '[{"fact":"中文","category":"fact","importance":3}]',
    ]
    for index, sample in enumerate(samples):
        actual = tmp_path / f"actual-{index}.json"
        expected = tmp_path / f"expected-{index}.json"
        assert MemoryPager._atomic_write_json(actual, {"purify_raw": sample}, replace_existing=False)
        with expected.open("x", encoding="utf-8", newline="\n") as handle:  # strict UTF-8 text stream
            json.dump({"purify_raw": sample}, handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")
        assert actual.read_bytes() == expected.read_bytes(), index
        assert json.loads(actual.read_text(encoding="utf-8"))["purify_raw"] == sample
        assert list(tmp_path.glob("*.tmp")) == []


def _seed_pending(archive, name, *, archived_at, text="deferred user", deferred_at=None):
    archive.mkdir(exist_ok=True)
    path = archive / name
    payload = {
        "archived_at": archived_at, "pending": True, "attempts": 1,
        "deferred_at": archived_at if deferred_at is None else deferred_at,
        "messages": [
            {"msg_id": 1, "ts": archived_at - 2, "role": "user", "text": text, "media_refs": ["a.png"]},
            {"msg_id": 2, "ts": archived_at - 1, "role": "assistant", "text": "reply", "media_refs": []},
        ],
        "facts": [], "purify_raw": None, "purify_error": "offline",
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.parametrize("kind", ["auth", "quota", "region", "not_found"])
def test_non_retryable_purification_errors_defer_without_sleep(tmp_path, example_yaml_path, kind):
    sleeps = []
    client = _ScriptedClient([LLMError("unavailable", kind=kind), _valid_facts()])
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[], client=client, sleep=sleeps.append,
    )
    with store:
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        assert result.deferred is True and result.reason == "deferred" and result.skipped is False
        assert store.get_active_cursor() == result.cut.cut_msg_id and store.count() == 0
        assert client.calls == 1 and sleeps == []
        archive = _read_archive(result.backup_path)
        assert archive["pending"] is True and archive["attempts"] == 1
        assert archive["last_error"] == f"LLMError: {kind}"
        assert archive["last_error_detail"] == "unavailable"


def test_purification_uses_last_delay_when_backoff_is_shorter(tmp_path, example_yaml_path):
    sleeps = []
    _, now, raw, store, _, client, pager = _pager(
        tmp_path, example_yaml_path, responses=["bad"] * 4, sleep=sleeps.append,
        backend_overrides={"max_attempts": 4, "backoff_seconds": (0.125,)},
    )
    with store:
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        assert result.deferred is True and client.calls == 4
        assert sleeps == [0.125] * 3
        assert _read_archive(result.backup_path)["attempts"] == 4


def test_drain_reads_archive_only_and_does_not_replay_completed_work(tmp_path, example_yaml_path, monkeypatch):
    client = _ScriptedClient([LLMError("offline", kind="auth"), _valid_facts()])
    _, now, raw, store, _, _, pager = _pager(tmp_path, example_yaml_path, responses=[], client=client)
    with store:
        raw.append("user", "影像\n说明", media_refs=["a.png"])
        now[0] += 60
        raw.append("assistant", "收到")
        _append_turns(raw, now, 1)
        raw_before = raw.path.read_bytes()
        result = pager.evict(force=True)
        archived = _read_archive(result.backup_path)
        cursor = result.cut.cut_msg_id
        assert store.get_active_cursor() == cursor and pager.pending_count() == 1
        assert archived["pending"] is True and store.count() == 0

        def forbid_raw_read(*args):
            pytest.fail("drain must reconstruct the chunk only from the pending archive")

        monkeypatch.setattr(raw, "active_window", forbid_raw_read)
        monkeypatch.setattr(raw, "read_all", forbid_raw_read)
        now[0] += 100
        assert pager.drain_pending() == (1, 0)
        assert pager.pending_count() == 0 and store.get_active_cursor() == cursor
        assert client.call_log[-1]["user_text"] == "[user] 影像\n说明\n[assistant] 收到"
        drained = _read_archive(result.backup_path)
        assert drained["pending"] is False and drained["drained_at"] == now[0]
        assert drained["purify_raw"] == _valid_facts() and drained["purify_error"] is None
        [fact] = drained["facts"]
        [memory] = store.all_memories()
        assert fact["inserted_id"] == memory.id and fact["stamped"] == memory.fact_text
        assert memory.created_at == archived["messages"][0]["ts"]
        assert memory.fact_text == pager._stamp_date("user fact 0", memory.created_at)
        drained_before = Path(result.backup_path).read_bytes()

        assert pager.drain_pending() == (0, 0)
        assert client.calls == 2 and store.count() == 1
        assert store.get_active_cursor() == cursor and raw.path.read_bytes() == raw_before
        assert Path(result.backup_path).read_bytes() == drained_before


def test_drain_failure_adds_attempts_and_preserves_deferred_at(tmp_path, example_yaml_path):
    sleeps = []
    detail = "offline " * 100
    client = _ScriptedClient([LLMError("not signed in", kind="auth"), "bad", "bad",
                              LLMError(detail, kind="api_error")])
    cfg, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[], client=client, sleep=sleeps.append,
    )
    with store:
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        before = _read_archive(result.backup_path)
        assert before["attempts"] == 1 and before["deferred_at"] == now[0]
        now[0] += 60
        assert pager.drain_pending() == (0, 1)
        assert client.calls == 4 and sleeps == list(cfg.purify_backend.backoff_seconds[:2])
        assert pager.pending_count() == 1 and store.count() == 0
        assert store.get_active_cursor() == result.cut.cut_msg_id
        assert _read_archive(result.backup_path) == {
            **before, "attempts": 4, "last_error": "LLMError: api_error", "last_error_detail": detail[:500],
            "purify_raw": None, "purify_error": f"LLMError: {detail}",
        }


def test_drain_orders_by_archived_at_then_numeric_name(tmp_path, example_yaml_path, caplog):
    client = _ScriptedClient(["[]"] * 4)
    _, now, _, store, _, _, pager = _pager(tmp_path, example_yaml_path, responses=[], client=client)
    with store:
        archive = tmp_path / "archive"
        for name, age, label in (
            ("9-10.json", 100, "suffix 10"), ("9-2.json", 100, "suffix 2"),
            ("1.json", 0, "last"), ("500.json", 200, "first"),
        ):
            _seed_pending(archive, name, archived_at=now[0] - age, text=label)
        (archive / "2.json").write_bytes(b"invalid JSON")
        (archive / "3.json").write_bytes(b"[]")
        ignored = _seed_pending(archive, "pending.json", archived_at=now[0])
        assert pager.pending_count() == 4
        assert pager.drain_pending() == (4, 0)
        assert [call["user_text"] for call in client.call_log] == [
            f"[user] {label}\n[assistant] reply" for label in ("first", "suffix 2", "suffix 10", "last")
        ]
        assert pager.pending_count() == 0 and _read_archive(ignored)["pending"] is True
        assert all(name in caplog.text for name in ("2.json", "3.json"))


def test_defer_writes_pending_before_cursor_and_preserves_messages(tmp_path, example_yaml_path, monkeypatch):
    client = _ScriptedClient([LLMError("offline", kind="auth")])
    _, now, raw, store, _, _, pager = _pager(tmp_path, example_yaml_path, responses=[], client=client)
    with store:
        raw.append("user", "图片\n说明", media_refs=["a.png"])
        raw.append("assistant", "收到")
        _append_turns(raw, now, 1)
        backfill = pager._backfill
        serialized = []

        def inspect_backfill(path, **kwargs):
            assert store.get_active_cursor() == 0
            serialized.append(json.dumps(_read_archive(path)["messages"], ensure_ascii=False).encode("utf-8"))
            backfill(path, **kwargs)
            assert store.get_active_cursor() == 0 and _read_archive(path)["pending"] is True

        monkeypatch.setattr(pager, "_backfill", inspect_backfill)
        result = pager.evict(force=True)
        assert serialized == [json.dumps(_read_archive(result.backup_path)["messages"],
                                         ensure_ascii=False).encode("utf-8")]
        assert store.get_active_cursor() == result.cut.cut_msg_id


def test_failed_pending_backfill_does_not_advance_cursor(tmp_path, example_yaml_path, monkeypatch):
    client = _ScriptedClient([LLMError("offline", kind="auth")])
    _, now, raw, store, _, _, pager = _pager(tmp_path, example_yaml_path, responses=[], client=client)
    with store:
        _append_turns(raw, now, 2)
        before = pager.window_tokens()
        write_json = pager._atomic_write_json

        def fail_pending(path, payload, *, replace_existing):
            if replace_existing:
                assert payload["pending"] is True
                raise OSError("injected pending write failure")
            return write_json(path, payload, replace_existing=replace_existing)

        monkeypatch.setattr(pager, "_atomic_write_json", fail_pending)
        with pytest.raises(PagerError, match="injected pending write failure"):
            pager.evict(force=True)
        assert pager.window_tokens() == before and store.get_active_cursor() == store.count() == 0
        [path] = (tmp_path / "archive").iterdir()
        assert _read_archive(path)["messages"] == _raw_payloads(raw)[:2]
        assert pager.pending_count() == 0


def test_cursor_transaction_failure_keeps_durable_pending_archive(tmp_path, example_yaml_path):
    client = _ScriptedClient([LLMError("offline", kind="auth")])
    _, now, raw, store, _, _, pager = _pager(tmp_path, example_yaml_path, responses=[], client=client)
    with store:
        _append_turns(raw, now, 2)
        store._conn.execute("""
            CREATE TRIGGER fail_cursor BEFORE INSERT ON system_state
            BEGIN SELECT RAISE(ABORT, 'injected cursor failure'); END
        """)
        with pytest.raises(PagerError, match="injected cursor failure"):
            pager.evict(force=True)
        assert store._conn.in_transaction is False
        assert store.get_active_cursor() == store.count() == 0
        [path] = (tmp_path / "archive").iterdir()
        assert _read_archive(path)["pending"] is True
        assert _read_archive(path)["messages"] == _raw_payloads(raw)[:2]


def test_drain_rolls_back_partial_facts_and_continues(tmp_path, example_yaml_path, monkeypatch):
    client = _ScriptedClient([_valid_facts(2), "[]"])
    _, now, _, store, embedder, _, pager = _pager(tmp_path, example_yaml_path, responses=[], client=client)
    with store:
        archive = tmp_path / "archive"
        failed = _seed_pending(archive, "1.json", archived_at=now[0] - 1)
        succeeded = _seed_pending(archive, "2.json", archived_at=now[0])
        original = failed.read_bytes()
        store.set_active_cursor(7)
        embed = embedder.embed

        def fail_second(texts):
            if texts[0].endswith("user fact 1"):
                raise RuntimeError("injected drain failure")
            return embed(texts)

        monkeypatch.setattr(embedder, "embed", fail_second)
        assert pager.drain_pending() == (1, 1)
        assert store.count() == 0 and store.get_active_cursor() == 7
        assert failed.read_bytes() == original and _read_archive(succeeded)["pending"] is False


@pytest.mark.parametrize("probe_result", [True, False, RuntimeError("probe failed")])
def test_periodic_drain_gates_backend_calls(tmp_path, example_yaml_path, probe_result, caplog):
    probes = []

    def probe():
        probes.append(True)
        if isinstance(probe_result, Exception):
            raise probe_result
        return probe_result

    _, now, _, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[_valid_facts()], probe=probe)
    with store:
        _seed_pending(tmp_path / "archive", "1.json", archived_at=now[0])
        success = int(probe_result is True)
        assert pager.periodic_drain() == (success, 0)
        assert probes == [True] and client.calls == store.count() == success
        assert pager.pending_count() == 1 - success
        if isinstance(probe_result, Exception):
            assert "probe failed" in caplog.text


@pytest.mark.parametrize(("error", "reachable"), [
    (None, True),
    (urllib.error.HTTPError("https://unused.invalid", 403, "forbidden", {}, None), True),
    (urllib.error.URLError("offline"), False), (OSError("offline"), False),
    (TimeoutError("timed out"), False), (RuntimeError("test network disabled"), False),
])
def test_default_connectivity_probe_classifies_transport(monkeypatch, error, reachable, caplog):
    requests = []

    def fake_urlopen(request, *, timeout):
        requests.append((request.get_method(), request.full_url, request.data, request.headers, timeout))
        if error is not None:
            raise error
        return nullcontext()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert memory_pager.default_connectivity_probe() is reachable
    assert requests == [("POST", "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
                         b"{}", {"Content-type": "application/json"}, 10.0)]
    if isinstance(error, RuntimeError):
        assert "test network disabled" in caplog.text


def test_pending_alert_threshold_and_callback_isolation(tmp_path, example_yaml_path, caplog):
    messages = []

    def alert(message):
        messages.append(message)
        raise RuntimeError("injected alert failure")

    error = LLMError("offline", kind="auth")
    client = _ScriptedClient([error] * 10)
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[], client=client, alert_callback=alert,
    )
    with store:
        for index in range(1, memory_pager.PENDING_ALERT_COUNT):
            _seed_pending(tmp_path / "archive", f"{index}.json", archived_at=now[0])
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        # Its pre-evict drain sees four recent archives and does not alert.
        assert client.calls == 5 and result.deferred is True
        assert pager.pending_count() == 5
        assert messages == ["记忆提纯仍有 5 条归档待补齐，最老已等待 0.1 小时。"]
        assert pager.drain_pending() == (0, 5)
        assert client.calls == 10
        assert messages == [messages[0]] * 2
        assert "injected alert failure" in caplog.text


@pytest.mark.parametrize("keep", [1, 2])
def test_archive_prune_keeps_pending_outside_completed_quota(tmp_path, example_yaml_path, keep):
    client = _ScriptedClient([LLMError("offline", kind="auth"), _valid_facts()])
    _, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[], client=client, archive_backups=keep,
    )
    with store:
        archive = tmp_path / "archive"
        pending = _seed_pending(archive, "100.json", archived_at=now[0])
        for ts in (1, 2, 3):
            (archive / f"{ts}.json").write_text("{}", encoding="utf-8")
        unreadable = archive / "4.json"
        unreadable.write_text("not json", encoding="utf-8")
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        assert result.deferred is False and store.count() == 1
        assert _read_archive(pending)["pending"] is True and _read_archive(pending)["attempts"] == 2
        assert set(archive.iterdir()) == {
            pending, unreadable, Path(result.backup_path), *(archive / f"{ts}.json" for ts in range(4 - keep, 4)),
        }


def test_empty_archive_and_evict_result_defaults(tmp_path, example_yaml_path):
    _, _, _, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=["[]"])
    with store:
        assert pager.drain_pending() == (0, 0) and pager.pending_count() == client.calls == 0
        assert not (tmp_path / "archive").exists()
        result = EvictResult(cut=None, evicted_count=0, inserted_ids=(), updated_ids=(), skipped=True,
                             reason="no_boundary", backup_path=None)
        assert result.deferred is False


def test_pre_evict_drain_error_is_isolated(tmp_path, example_yaml_path, monkeypatch, caplog):
    _, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[_valid_facts()])
    with store:
        calls = []

        def fail_drain():
            calls.append(True)
            raise RuntimeError("injected drain error")

        monkeypatch.setattr(pager, "drain_pending", fail_drain)
        assert pager.evict().reason == "below_threshold" and calls == []
        assert pager.evict(force=True).reason == "no_boundary" and calls == [True]
        _append_turns(raw, now, 2)
        result = pager.evict(force=True)
        assert result.reason == "ok" and result.deferred is False
        assert calls == [True, True] and client.calls == store.count() == 1
        assert "injected drain error" in caplog.text


def test_d3_offline_defer_shrinks_window_and_recovers(tmp_path, example_yaml_path):
    sleeps, alerts = [], []
    client = _ScriptedClient([LLMError("network offline", kind="api_error")] * 3)
    cfg, now, raw, store, _, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[], client=client, sleep=sleeps.append,
        alert_callback=alerts.append, probe=lambda: False,
    )
    with store:
        _append_turns(raw, now, 2)
        before = pager.window_tokens()
        result = pager.evict(force=True)
        assert result.deferred is True and result.reason == "deferred"
        assert client.calls == 3 and sleeps == list(cfg.purify_backend.backoff_seconds[:2])
        assert _read_archive(result.backup_path)["pending"] is True
        cursor = result.cut.cut_msg_id
        assert store.get_active_cursor() == cursor and store.count() == 0
        [user, assistant] = raw.active_window(cursor)
        assert pager.window_tokens() == pager._estimator(user.text) + pager._estimator(assistant.text) < before

        now[0] += memory_pager.PENDING_ALERT_AGE_SECONDS
        assert pager.periodic_drain() == (0, 0) and alerts == []
        now[0] += 360
        assert pager.periodic_drain() == (0, 0) and client.calls == 3
        assert alerts == ["记忆提纯仍有 1 条归档待补齐，最老已等待 24.1 小时。"]

        pager._client = _ScriptedClient([_valid_facts()])
        assert pager.drain_pending() == (1, 0)
        assert pager._client.calls == 1 and pager.pending_count() == 0
        assert store.get_active_cursor() == cursor and store.count() == 1


import yaml

from app import cli_chat
from app.llm import AgyCliClient, GeminiClient, OpenAICompatClient
from app.prompts import PURIFY_AGY_TAIL
from tests.test_core import _write_profiles


@pytest.fixture
def build_core_with_purify_config(tmp_path, example_yaml_path, monkeypatch):
    profiles = tmp_path / "profiles"
    _write_profiles(profiles)
    cfg = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    cfg["paths"] = {"memory_dir": str(profiles), "db_path": str(tmp_path / "episodic.db")}
    cfg["api_keys"].update(gemini="unused-test-key", glm="unused-test-key")
    cfg["models"].update(main_chat="test-main", fast_worker_a="test-purify")
    cfg["purify_backend"]["workdir"] = str(tmp_path / "agy-workdir")

    def blocked(*args, **kwargs):
        pytest.fail("Wiring tests must not construct FastEmbed or call a real chat client")

    monkeypatch.setattr(cli_chat, "FastEmbedEmbedder", blocked)
    for client_type in (AgyCliClient, GeminiClient, OpenAICompatClient):
        monkeypatch.setattr(client_type, "chat", blocked)

    def build(*, effort=None, **backend_overrides):
        if effort is not None:
            cfg["models"]["fast_worker_a_effort"] = effort
        cfg["purify_backend"].update(backend_overrides)
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        return cli_chat.build_core(path, embedder=FakeEmbedder(8))

    return build


def test_build_core_wires_agy_cli_purify_client(build_core_with_purify_config):
    core = build_core_with_purify_config()
    with core.store:
        assert isinstance(core.purify_client, AgyCliClient)
        assert core.pager._client is core.purify_client
        # AgyCliClient 未暴露公开 model，用 _model 等价断言（L2 已核实）
        assert core.purify_client._model == core.config.models.fast_worker_a == "test-purify"
        assert core.config.purify_backend.kind == "agy_cli"


def test_build_core_wires_agy_cli_effort_and_tail(build_core_with_purify_config):
    core = build_core_with_purify_config(effort="medium")
    with core.store:
        assert core.purify_client._effort == "medium"
        assert core.purify_client._tail == PURIFY_AGY_TAIL
        assert PURIFY_AGY_TAIL not in core.pager._purify_instruction
        # C6d① 契约变更同步：PURIFY_INSTRUCTION 追加事实/玩笑界限与系统占位标记声明后，
        # 全文 sha256 前 12 位由 "52fab6c25f14" 变为 "4517d9636ce9"；
        # v0.3 A1 删除头部冲突 channel 句后刷新为实测值 "c36ab20c85cb"（仍为硬编码等值断言）。
        assert core.pager._purify_instruction_sha == "c36ab20c85cb"


def test_build_core_wires_agy_cli_workdir_and_timeouts(build_core_with_purify_config):
    core = build_core_with_purify_config(command="test-agy", timeout_seconds=42, print_timeout="30s")
    with core.store:
        assert str(core.purify_client._workdir) == core.config.purify_backend.workdir
        assert core.purify_client._timeout_seconds == core.config.purify_backend.timeout_seconds
        assert core.purify_client._print_timeout == core.config.purify_backend.print_timeout
        assert core.purify_client._command == (core.config.purify_backend.command,)


def test_build_core_wires_agy_cli_openai_kind_still_selectable(build_core_with_purify_config):
    core = build_core_with_purify_config(kind="openai")
    with core.store:
        assert isinstance(core.purify_client, OpenAICompatClient)
        assert core.purify_client.model == "test-purify"


def test_build_core_wires_agy_cli_pager_has_alert_callback(build_core_with_purify_config):
    core = build_core_with_purify_config()
    with core.store:
        assert core.pager._alert_callback is not None
        assert callable(core.pager._alert_callback)


# ---------- v0.3 C1：媒体 token 入账（唯一实现在 app/memory_pager.py） ----------

from app import media as app_media

def _png_bytes(width=3, height=2):
    def chunk(name, payload):
        return struct.pack('>I', len(payload)) + name + payload + struct.pack('>I', zlib.crc32(name + payload))

    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    pixels = bytes((width * 3 + 1) * height) if width * height <= 100 else b'\0'
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr) + chunk(b'IDAT', zlib.compress(pixels))
            + chunk(b'IEND', b''))


def _wav_bytes():
    frames = bytes(4000)  # 0.25 s of 8 kHz 16-bit mono PCM.
    body = b'WAVEfmt ' + struct.pack('<IHHIIHH', 16, 1, 1, 8000, 16000, 2, 16) + b'data' + struct.pack('<I', len(frames)) + frames
    # RIFF size counts everything after the size field itself, i.e. the whole body.
    return b'RIFF' + struct.pack('<I', len(body)) + body


@pytest.fixture
def fake_av(monkeypatch):
    stream = SimpleNamespace(duration=None, time_base=None)
    container = SimpleNamespace(streams=SimpleNamespace(audio=[stream], video=[]), calls=[])

    @contextmanager
    def open_buffer(buffer, *, mode, format, options):
        assert isinstance(buffer, io.BytesIO) and mode == 'r'
        assert options['protocol_whitelist'] == 'none'
        container.calls.append(format)
        # 16-bit mono PCM: report the true frame count of the `data` chunk so a
        # 4000-byte payload is 0.25 s at 8 kHz (header bytes are not samples).
        payload = buffer.getvalue()
        start = payload.index(b'data', 12) + 4
        stream.duration = struct.unpack('<I', payload[start:start + 4])[0] // 2
        stream.time_base = Fraction(1, 8000)
        yield container  # No decode, demux, or network-capable interface.

    monkeypatch.setitem(sys.modules, 'av', SimpleNamespace(open=open_buffer, time_base=1000000))
    return container


def _tile_image(width, height):
    return {'kind': 'image', 'width': width, 'height': height, 'duration_seconds': None}


def _audio(seconds):
    return {'kind': 'audio', 'width': None, 'height': None, 'duration_seconds': seconds}


@pytest.mark.parametrize("record, expected", [
    (_tile_image(1, 1), 258),
    (_tile_image(768, 768), 258),
    (_tile_image(769, 769), 258 * 4),
    (_tile_image(1536, 1536), 258 * 4),
    (_tile_image(1537, 1), 258 * 3),  # 1537 = 2 full tiles + a partial one -> 3 tiles
    (_tile_image(100, 769), 258 * 2),
    (_audio(1.0), 32),
    (_audio(1.01), 33),
    (_audio(0.004), 1),
    (_audio(0.03125), 1),
    (_audio(0.03126), 2),
    (_audio(2.5), 80),
    ({'kind': 'image'}, 0),
    (_tile_image(None, None), 0),
    (_tile_image(0, 768), 0),
    (_tile_image(-5, 10), 0),
    (_tile_image(768, 0), 0),
    (_tile_image(0.5, 0.5), 258),  # fractional but positive: still one tile
    (_tile_image(float('inf'), 5), 0),
    (_tile_image(float('nan'), 5), 0),
    (_tile_image('wide', 5), 0),
    ({'kind': 'audio'}, 0),
    (_audio(None), 0),
    (_audio(-1.5), 0),
    (_audio(0), 0),
    (_audio(True), 32),  # bool is an int subclass: True reads as 1.0 s
    (_audio(float('inf')), 0),
    (_audio(float('nan')), 0),
    (_audio('1.0'), 0),
    ({'kind': 'video', 'width': 1920, 'height': 1080, 'duration_seconds': 9.9}, 0),
    # bool is an int subclass: the estimator reads it as 1, never as "missing".
    ({'kind': 'image', 'width': True, 'height': True}, 258),
    ({'width': 768, 'height': 768}, 0),
    ({}, 0),
    (None, 0),
    ('image', 0),
    (42, 0),
])
def test_estimate_media_tokens_formula(record, expected):
    assert estimate_media_tokens(record) == expected


def test_estimate_media_tokens_is_the_only_media_estimator_and_offline(tmp_path, monkeypatch):
    for name in ('context_builder.py', 'core.py', 'cli_chat.py', 'media.py'):
        source = (Path('app') / name).read_text(encoding='utf-8')
        assert 'def estimate_media_tokens' not in source
        assert 'def estimate_tokens' not in source
    source = Path('app/memory_pager.py').read_text(encoding='utf-8')
    assert source.count('def estimate_media_tokens') == 1
    # Pure metadata arithmetic: any filesystem attempt is a failure.
    def blocked(*args, **kwargs):
        pytest.fail('estimate_media_tokens must stay pure')

    monkeypatch.setattr(memory_pager.os, 'open', blocked)
    assert estimate_media_tokens(_tile_image(800, 800)) == 258 * 4
    assert estimate_media_tokens(SimpleNamespace(kind='audio', width=None, height=None, duration_seconds=2.5)) == 80


def _media_pager(tmp_path, example_yaml_path, library, *, enabled=True, responses=None, **kwargs):
    cfg, now, raw, store, embedder, client, pager = _pager(
        tmp_path, example_yaml_path, responses=responses if responses is not None else [_valid_facts()], **kwargs,
    )
    cfg = replace(cfg, media=replace(cfg.media, enabled=enabled))
    pager = MemoryPager(
        raw_log=raw, store=store, embedder=embedder, client=client, config=cfg,
        clock=lambda: now[0], purify_instruction=PURIFY_INSTR, sleep=lambda _: None,
        probe=lambda: False, media_library=library,
    )
    return cfg, now, raw, store, pager


def _messages(*specs):
    messages, msg_id, ts = [], 0, 1765121400
    for role, text, refs in specs:
        msg_id += 1
        ts += 60
        messages.append(RawMessage(msg_id, ts, role, text, tuple(refs)))
    return messages


def test_media_library_wiring_requires_enabled_config(tmp_path, example_yaml_path):
    library = SimpleNamespace()
    cfg, _, _, _, pager = _media_pager(tmp_path, example_yaml_path, library, enabled=False)
    assert cfg.media.enabled is False and pager._media_library is None
    cfg, _, _, store, pager = _media_pager(tmp_path / 'on', example_yaml_path, library, enabled=True)
    assert pager._media_library is library
    store.close()
    # No config.media attribute at all (legacy config object): nothing is kept.
    legacy = replace(cfg, media=None)
    pager = MemoryPager(
        raw_log=RawLog(tmp_path / 'legacy.jsonl'), store=Store(tmp_path / 'legacy.db', categories=cfg.pager.categories),
        embedder=FakeEmbedder(dim=8), client=FakeClient(['[]']), config=legacy, clock=lambda: 0,
        purify_instruction=PURIFY_INSTR, media_library=library,
    )
    assert pager._media_library is None
    pager._store.close()


def test_pager_charges_only_user_media_by_index_metadata(tmp_path, example_yaml_path, fake_av):
    library = MediaLibrary(tmp_path / 'memory', clock=lambda: 0)
    image = library.import_bytes(_png_bytes())
    audio = library.import_bytes(_wav_bytes())
    assert (image.kind, image.width, image.height) == ('image', 3, 2)
    assert (audio.kind, audio.duration_seconds) == ('audio', 0.25)  # ceil(0.25 * 32) = 8
    assert image.path != audio.path
    index = Path(library.index_path)
    index_before = index.read_bytes()
    # Snapshot the media library itself: the pager's own store/log files are created
    # afterwards and are not part of what accounting may or may not touch.
    media_root = Path(library.root)
    files_before = sorted(
        (p.relative_to(media_root).as_posix(), p.read_bytes()) for p in media_root.rglob('*') if p.is_file()
    )
    cfg, _, _, store, pager = _media_pager(tmp_path, example_yaml_path, library)
    lookups = []
    original = library.lookup_many

    def spy(refs):
        lookups.append(list(refs))
        return original(refs)

    library.lookup_many = spy
    messages = [
        RawMessage(1, 100, 'user', 'first', (image.path,)),
        RawMessage(2, 200, 'assistant', 'reply', (image.path, audio.path)),  # assistant refs never count
        RawMessage(3, 300, 'user', 'again', (image.path, audio.path)),  # image already charged, audio new
        RawMessage(4, 400, 'user', 'last', (image.path,)),
    ]
    text = [pager._estimator(message.text) for message in messages]
    assert pager._media_tokens(messages) == [258, 0, 8, 0]
    assert pager._message_tokens(messages) == [text[0] + 258, text[1], text[2] + 8, text[3]]
    assert sum(pager._message_tokens(messages)) == sum(text) + 258 + 8
    # Exactly one batch lookup per accounting call, carrying only user refs (duplicates included).
    expected_refs = [image.path, image.path, audio.path, image.path]
    assert len(lookups) == 3 and all(entry == expected_refs for entry in lookups)
    assert fake_av.calls == ['wav']  # one probe at import time; accounting never re-decodes
    assert index.read_bytes() == index_before  # append-only index untouched by accounting
    assert sorted(
        (p.relative_to(media_root).as_posix(), p.read_bytes()) for p in media_root.rglob('*') if p.is_file()
    ) == files_before
    store.close()


def test_pager_media_lookup_miss_and_failure_count_zero(tmp_path, example_yaml_path, caplog):
    missing = 'media/2099-01-01/' + '0' * 64 + '.png'
    messages = _messages(('user', 'with media', [missing]), ('assistant', 'reply', []), ('user', 'again', [missing]))
    estimator = TokenEstimator(token_estimator='tiktoken', tiktoken_encoding='cl100k_base')
    text = [estimator(m.text) for m in messages]

    # 1) The real index has no such record: a miss weighs zero.
    library = MediaLibrary(tmp_path / 'memory', clock=lambda: 0)
    assert library.lookup_many([missing]) == {}
    cfg, _, _, store, pager = _media_pager(tmp_path, example_yaml_path, library)
    assert pager._media_tokens(messages) == [0, 0, 0]
    assert pager._message_tokens(messages) == text
    store.close()

    # 2) lookup raising anything at all: zero, never propagated, no path leaked into logs.
    def lookup_boom(refs):
        raise OSError('index corrupted ' + missing)

    cfg, _, _, store, pager = _media_pager(
        tmp_path / 'b', example_yaml_path, SimpleNamespace(lookup_many=lookup_boom),
    )
    with caplog.at_level(logging.DEBUG):
        assert pager._media_tokens(messages) == [0, 0, 0]
        assert pager._message_tokens(messages) == text
        assert pager.window_tokens() == 0  # empty raw log: still no exception
        assert pager.find_boundary(messages) is not None
        assert pager.evict().reason == 'below_threshold'
    assert missing not in caplog.text and '.png' not in caplog.text
    assert pager._media_tokens(messages) == [0, 0, 0]  # repeated failures stay harmless
    store.close()

    # 3) Non-dict payloads, records without a path, and junk records are harmless.
    payloads = iter([[object()], None, {'x': 7}, {missing: SimpleNamespace()}, {missing: object()}])
    cfg, _, _, store, pager = _media_pager(
        tmp_path / 'c', example_yaml_path, SimpleNamespace(lookup_many=lambda refs: next(payloads)),
    )
    for _ in range(4):
        assert pager._media_tokens(_messages(('user', 'u', ['x']), ('assistant', 'a', ['x']))) == [0, 0]
    # A record whose only sin is a missing attribute: 0, not an exception.
    assert pager._media_tokens(_messages(('user', 'u', [missing]))) == [0]
    store.close()


def test_pager_without_user_media_never_calls_lookup(tmp_path, example_yaml_path):
    library = SimpleNamespace(lookup_many=lambda refs: pytest.fail('no user media refs: lookup must not be called'))
    cfg, now, raw, store, pager = _media_pager(tmp_path, example_yaml_path, library)
    _append_turns(raw, now, 3, text_size=40)
    raw.append('assistant', 'assistant-only refs', ['media/2099-01-01/' + '0' * 64 + '.png'])
    baseline = sum(pager._estimator(m.text) for m in raw.read_all())
    assert pager._media_library is library
    assert pager._media_tokens(raw.read_all()) == [0] * 7
    assert pager.window_tokens() == baseline
    assert pager.find_boundary(raw.read_all()) is not None
    store.close()


def test_pager_media_disabled_is_zero_io_and_baseline_identical(tmp_path, example_yaml_path, caplog):
    cfg, now, raw, store, _, _, pager = _pager(tmp_path, example_yaml_path, responses=[_valid_facts()])
    _append_turns(raw, now, 4, text_size=80)
    raw.append('user', 'with media', ['media/2099-01-01/' + '0' * 64 + '.png'])
    now[0] += 60
    raw.append('assistant', 'reply')
    window = raw.read_all()
    baseline = sum(pager._estimator(m.text) for m in window)
    baseline_cut = pager.find_boundary(window)
    assert baseline_cut is not None and cfg.media.enabled is False

    # Media enabled in config but no library injected: still no media accounting.
    enabled = replace(cfg, media=replace(cfg.media, enabled=True))
    no_library = MemoryPager(
        raw_log=raw, store=store, embedder=FakeEmbedder(dim=8), client=FakeClient(['[]']), config=enabled,
        clock=lambda: now[0], purify_instruction=PURIFY_INSTR, sleep=lambda _: None,
        probe=lambda: False, media_library=None,
    )
    # Disabled config with a library that explodes on any touch: the library is dropped at wiring.
    lethal = SimpleNamespace(
        lookup_many=lambda refs: pytest.fail('disabled media must not consult the index'),
    )
    # The same non-empty raw log as the baseline: an empty log would compare 0 against
    # the baseline and prove nothing.
    disabled = replace(cfg, media=replace(cfg.media, enabled=False))
    pager2 = MemoryPager(
        raw_log=raw, store=store, embedder=FakeEmbedder(dim=8), client=FakeClient(['[]']), config=disabled,
        clock=lambda: now[0], purify_instruction=PURIFY_INSTR, sleep=lambda _: None,
        probe=lambda: False, media_library=lethal,
    )
    for subject in (pager, no_library, pager2):
        assert subject._media_library is None
        assert subject.window_tokens() == baseline
        assert subject.find_boundary(window) == baseline_cut
    assert pager2.evict().reason == (
        'below_threshold' if baseline < cfg.window.hard_limit_tokens else 'ok'
    )
    assert 'index' not in caplog.text and '.png' not in caplog.text
    store.close()


def test_pager_accounting_never_opens_media_files(tmp_path, example_yaml_path, fake_av, monkeypatch):
    library = MediaLibrary(tmp_path / 'memory', clock=lambda: 0)
    record = library.import_bytes(_png_bytes())
    cfg, _, _, store, pager = _media_pager(tmp_path, example_yaml_path, library)
    messages = _messages(('user', 'look', [record.path]), ('assistant', 'reply', []))
    # Spy at the media module's own open helper: it is the single funnel for both
    # the index and every media object, on every platform (os.open/builtins.open
    # are bypassed on Windows, where the library pins handles via ctypes).
    opened = []
    real_open_at = app_media._open_at

    @contextmanager
    def spy_open_at(path, directory, mode):
        opened.append(str(path))
        with real_open_at(path, directory, mode) as handle:
            yield handle

    monkeypatch.setattr(app_media, '_open_at', spy_open_at)
    for name in ('read', 'read_bytes', 'import_bytes', 'import_file'):
        monkeypatch.setattr(
            library, name,
            lambda *args, **kwargs: pytest.fail(f'accounting must not call MediaLibrary.{name}'),
        )
    fake_av.calls.clear()
    assert pager._media_tokens(messages) == [258, 0]
    # Only the index may be read; the media object and the decoder are never touched.
    assert opened and all(path.endswith('index.jsonl') for path in opened)
    assert not [path for path in opened if record.sha256 in path]
    assert fake_av.calls == []
    store.close()


def _media_record(sha, *, width=768, height=768):
    """One indexed image record: 768x768 is exactly one tile -> 258 tokens."""
    return SimpleNamespace(kind='image', width=width, height=height, duration_seconds=None,
                           sha256=sha, path=f'media/1970-01-01/{sha}.png')


def test_pager_media_same_medium_different_refs_charged_once(tmp_path, example_yaml_path):
    sha = 'a' * 64
    ref_a, ref_b = f'media/1970-01-01/{sha}.png', f'media/1970-01-01/{"b" * 64}.png'
    table = {ref_a: _media_record(sha), ref_b: _media_record(sha)}
    lookups = []

    def lookup_many(refs):
        lookups.append(list(refs))
        return {ref: table[ref] for ref in refs if ref in table}

    cfg, _, _, store, pager = _media_pager(tmp_path, example_yaml_path, SimpleNamespace(lookup_many=lookup_many))
    messages = _messages(
        ('user', 'first', [ref_a]),
        ('assistant', 'reply', [ref_a]),      # assistant refs are never charged
        ('user', 'again', [ref_b]),           # same sha256 through another ref: already charged
        ('user', 'last', [ref_a, ref_b]),     # both refs already charged
    )
    assert pager._media_tokens(messages) == [258, 0, 0, 0]
    expected_refs = [ref_a, ref_b, ref_a, ref_b]  # user refs only, duplicates included
    assert lookups and all(entry == expected_refs for entry in lookups)
    text = [pager._estimator(message.text) for message in messages]
    assert pager._message_tokens(messages) == [text[0] + 258, text[1], text[2], text[3]]
    store.close()


def test_pager_media_without_identity_is_charged_per_reference(tmp_path, example_yaml_path):
    # A record with neither sha256 nor path cannot be de-duplicated, so every
    # user reference is charged (documented in MemoryPager._media_weights).
    record = SimpleNamespace(kind='audio', width=None, height=None, duration_seconds=1.0)
    cfg, _, _, store, pager = _media_pager(
        tmp_path, example_yaml_path, SimpleNamespace(lookup_many=lambda refs: {ref: record for ref in refs}),
    )
    messages = _messages(('user', 'first', ['media/x.png']), ('user', 'second', ['media/x.png']))
    assert pager._media_tokens(messages) == [32, 32]
    store.close()


def test_media_weight_changes_should_evict_boundary_and_evict(tmp_path, example_yaml_path):
    sha = 'c' * 64
    ref_early, ref_late = f'media/1970-01-01/{sha}.png', f'media/1970-01-01/{"d" * 64}.png'
    record = _media_record(sha)
    table = {ref_early: record, ref_late: record}
    lookups = []

    def lookup_many(refs):
        lookups.append(list(refs))
        return {ref: table[ref] for ref in refs if ref in table}

    # cut=2 (after "assistant zero") is a strong boundary: a saturated gap and
    # unrelated text. cut=4 (after "assistant one") is a weak one: no gap, identical text.
    unit = np.eye(8, dtype=np.float32)
    vectors = {"assistant zero": unit[0], "user one": unit[1],
               "assistant one": unit[0], "user two": unit[0]}
    cfg, now, raw, store, pager = _media_pager(
        tmp_path, example_yaml_path, SimpleNamespace(lookup_many=lookup_many),
        hard=400, target=150, responses=[_valid_facts()], vectors=vectors,
    )
    client = pager._client
    now[0] = 1000
    raw.append('user', 'user zero', [ref_early])
    now[0] = 1001
    raw.append('assistant', 'assistant zero')
    now[0] += 10 * cfg.pager.boundary_gap_cap_seconds
    raw.append('user', 'user one')
    now[0] += 60
    raw.append('assistant', 'assistant one')
    raw.append('user', 'user two', [ref_late])  # same ts as the previous message: dt = 0
    now[0] += 60
    raw.append('assistant', 'assistant two')

    window = raw.read_all()
    assert [message.role for message in window] == ['user', 'assistant'] * 3
    text = [pager._estimator(message.text) for message in window]
    # Charged once per active window, on the first user reference.
    assert pager._media_tokens(window) == [258, 0, 0, 0, 0, 0]
    assert lookups[0] == [ref_early, ref_late]
    assert pager.window_tokens() == sum(text) + 258

    # The medium is referenced again after both cuts, so the retained weight keeps
    # charging it. Pin the hard limit one token above the weight kept by cut=4.
    kept_cut4 = text[4] + text[5] + 258
    cfg_low = replace(cfg, window=replace(
        cfg.window, hard_limit_tokens=kept_cut4 + 1, evict_target_tokens=150,
    ))
    pager._config = cfg_low
    plain_store = Store(tmp_path / 'plain.db', categories=cfg.pager.categories, clock=lambda: now[0])
    plain = MemoryPager(  # media disabled -> text-only accounting
        raw_log=raw, store=plain_store, embedder=FakeEmbedder(dim=8, vectors=vectors),
        client=FakeClient(['[]']), config=cfg_low, clock=lambda: now[0], purify_instruction=PURIFY_INSTR,
        sleep=lambda _: None, probe=lambda: False, media_library=None,
    )
    assert plain.window_tokens() == sum(text) < cfg_low.window.hard_limit_tokens <= pager.window_tokens()
    assert not plain.should_evict() and pager.should_evict()
    assert plain.evict().reason == 'below_threshold'

    weighted_cut = pager.find_boundary(window)
    plain_cut = plain.find_boundary(window)
    assert plain_cut is not None and weighted_cut is not None
    # Text-only: both candidates fit, so the stronger boundary wins.
    assert plain_cut.cut_index == 2
    # Weighted: cut=2 would retain the re-referenced medium on top of the suffix
    # text and no longer fits under the hard limit, so only cut=4 stays feasible.
    assert weighted_cut.cut_index == 4
    assert weighted_cut.cut_msg_id == window[3].msg_id

    result = pager.evict()
    assert not result.skipped and result.reason == 'ok' and result.cut == weighted_cut
    assert result.evicted_count == 4 and client.calls == 1
    assert store.get_active_cursor() == window[3].msg_id

    # Cursor advanced: the window is re-metered and the medium is charged again there.
    remaining = raw.active_window(store.get_active_cursor())
    assert [message.text for message in remaining] == ['user two', 'assistant two']
    assert pager._media_tokens(remaining) == [258, 0]
    assert pager.window_tokens() == kept_cut4 < cfg_low.window.hard_limit_tokens
    assert plain._message_tokens(remaining) == [text[4], text[5]]
    plain_store.close()
    store.close()


# ---------- v0.3 C1 Stage 2：候选断点的保留权重 = 移动游标后的实际窗口权重 ----------


def _media_audio_record(sha, seconds):
    """One indexed audio record; 1.0 s -> ceil(1.0 * 32) = 32 tokens."""
    return SimpleNamespace(kind='audio', width=None, height=None, duration_seconds=seconds,
                           sha256=sha, path=f'media/1970-01-01/{sha}.wav')


def _suffix_first_media_window(raw, now, cfg, shared_ref, suffix_ref):
    """Six messages with exactly two candidate cuts and media split across them.

    * ``shared_ref`` is first charged at index 0 (inside the prefix of cut=2) and
      referenced again at index 2, so it must stay charged after cut=2.
    * ``suffix_ref`` has its *first* user reference at index 4, i.e. only inside
      the kept suffix of both cuts; it must be charged exactly once there.
    * Assistant refs (indexes 1 and 3) are never charged.
    """
    now[0] = 1000
    raw.append('user', 'user zero', [shared_ref])
    now[0] += 60
    raw.append('assistant', 'assistant zero', [shared_ref, suffix_ref])
    now[0] += 10 * cfg.pager.boundary_gap_cap_seconds  # saturated gap: cut=2 scores high
    raw.append('user', 'user one', [shared_ref])
    now[0] += 60
    raw.append('assistant', 'assistant one', [suffix_ref])
    raw.append('user', 'user two', [suffix_ref, suffix_ref])  # same ts as above: dt = 0 -> cut=4 scores 0
    now[0] += 60
    raw.append('assistant', 'assistant two')
    return raw.read_all()


def _suffix_first_media_setup(tmp_path, example_yaml_path):
    shared_sha, suffix_sha = 'a' * 64, 'b' * 64
    shared_ref = f'media/1970-01-01/{shared_sha}.png'
    suffix_ref = f'media/1970-01-01/{suffix_sha}.wav'
    table = {shared_ref: _media_record(shared_sha), suffix_ref: _media_audio_record(suffix_sha, 1.0)}
    lookups = []

    def lookup_many(refs):
        lookups.append(list(refs))
        return {ref: table[ref] for ref in refs if ref in table}

    unit = np.eye(8, dtype=np.float32)
    cfg, now, raw, store, pager = _media_pager(
        tmp_path, example_yaml_path, SimpleNamespace(lookup_many=lookup_many),
        hard=400, target=150, responses=[_valid_facts()],
        vectors={'assistant zero': unit[0], 'user one': unit[1],
                 'assistant one': unit[2], 'user two': unit[2]},
    )
    window = _suffix_first_media_window(raw, now, cfg, shared_ref, suffix_ref)
    return cfg, raw, store, pager, window, lookups, shared_ref, suffix_ref


def test_find_boundary_charges_suffix_first_media_once(tmp_path, example_yaml_path, caplog):
    """A medium whose first reference lives only in the kept suffix is charged once.

    Regression: computing the retained weight as "window total minus evicted
    prefix" and then re-adding every medium still referenced by the suffix
    double-charges a medium that is *first* referenced in that suffix.
    """
    cfg, raw, store, pager, window, lookups, shared_ref, suffix_ref = _suffix_first_media_setup(
        tmp_path, example_yaml_path)
    text = [pager._estimator(message.text) for message in window]
    # Charged once per active window, on the first user reference.
    assert pager._media_tokens(window) == [258, 0, 0, 0, 32, 0]
    candidates = [
        index + 1 for index in range(len(window) - 1)
        if window[index].role == 'assistant' and window[index + 1].role == 'user'
    ]
    assert candidates == [2, 4]  # two candidates: wrong accounting can pick the wrong one

    kept_cut2 = sum(text[2:]) + 258 + 32   # shared re-charged at index 2, suffix-only charged once
    kept_cut4 = sum(text[4:]) + 32
    double_charged_cut2 = kept_cut2 + 32   # the bug: suffix-only medium added on top of the base
    hard_limit = kept_cut2 + 1
    # Correct weight strictly below the hard limit; the double-charged weight is not.
    assert kept_cut4 < kept_cut2 < hard_limit <= double_charged_cut2
    pager._config = replace(cfg, window=replace(cfg.window, hard_limit_tokens=hard_limit))

    lookups.clear()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=memory_pager.__name__):
        boundary = pager.find_boundary(window)
    assert boundary is not None
    # cut=2 stays feasible and outscores cut=4 (saturated gap + orthogonal vectors).
    assert boundary.cut_index == 2 and boundary.cut_msg_id == window[1].msg_id
    assert 'buffer band exhausted' not in caplog.text
    # One batched index lookup for the whole candidate scan: no per-candidate re-reads.
    assert lookups == [[shared_ref, shared_ref, suffix_ref, suffix_ref]]

    # Moving the cursor to the chosen cut re-meters the kept window exactly as assumed.
    store.set_active_cursor(boundary.cut_msg_id)
    kept = raw.active_window(store.get_active_cursor())
    assert [message.msg_id for message in kept] == [message.msg_id for message in window[2:]]
    assert pager._media_tokens(kept) == [258, 0, 32, 0]
    assert pager.window_tokens() == kept_cut2 < hard_limit
    store.close()


@pytest.mark.parametrize("cut_index", [2, 4], ids=["shared-plus-suffix-only", "suffix-only"])
def test_find_boundary_retained_weight_equals_post_cursor_window(
    tmp_path, example_yaml_path, caplog, cut_index,
):
    """Feasibility of each candidate must match the weight of the window it leaves."""
    cfg, raw, store, pager, window, lookups, shared_ref, suffix_ref = _suffix_first_media_setup(
        tmp_path, example_yaml_path)
    other = 4 if cut_index == 2 else 2
    text = [pager._estimator(message.text) for message in window]
    expected_retained = (sum(text[2:]) + 258 + 32) if cut_index == 2 else (sum(text[4:]) + 32)
    retained = sum(pager._message_tokens(window[cut_index:]))
    other_retained = sum(pager._message_tokens(window[other:]))
    # Each medium once: shared after cut=2, suffix-only after either cut.
    assert retained == expected_retained
    assert other_retained == (
        (sum(text[4:]) + 32) if cut_index == 2 else (sum(text[2:]) + 258 + 32)
    )

    # (a) Hard limit one token above the retained weight: the cut must stay feasible.
    pager._config = replace(cfg, window=replace(cfg.window, hard_limit_tokens=retained + 1))
    lookups.clear()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=memory_pager.__name__):
        feasible = pager.find_boundary(window)
    assert len(lookups) == 1  # a single find_boundary reads the index exactly once
    assert feasible is not None and feasible.cut_index == cut_index
    assert 'buffer band exhausted' not in caplog.text

    # (b) Hard limit exactly at the retained weight: the cut must be treated as infeasible.
    pager._config = replace(cfg, window=replace(cfg.window, hard_limit_tokens=retained))
    lookups.clear()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=memory_pager.__name__):
        strict = pager.find_boundary(window)
    assert len(lookups) == 1
    if other_retained < retained:
        assert strict is not None and strict.cut_index == other
        assert 'buffer band exhausted' not in caplog.text
    else:
        assert 'buffer band exhausted' in caplog.text

    # (c) The retained weight the decision used equals the window after moving the cursor.
    store.set_active_cursor(window[cut_index - 1].msg_id)
    kept = raw.active_window(store.get_active_cursor())
    assert [message.msg_id for message in kept] == [message.msg_id for message in window[cut_index:]]
    assert pager._media_tokens(kept) == ([258, 0, 32, 0] if cut_index == 2 else [32, 0])
    assert pager.window_tokens() == retained
    store.close()

