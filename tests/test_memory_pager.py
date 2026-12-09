"""Stage 4 acceptance tests for active-window paging."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from app import memory_pager
from app.config import load_config
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.memory_pager import (
    Boundary,
    MemoryPager,
    PagerError,
    TokenEstimator,
    boundary_score,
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
):
    cfg = _config(example_yaml_path, tmp_path, hard=hard, target=target)
    cfg = replace(cfg, paths=replace(cfg.paths, memory_dir=str(tmp_path if memory_dir is None else memory_dir)))
    if archive_backups is not None:
        cfg = replace(cfg, window=replace(cfg.window, archive_backups=archive_backups))
    now = [1765121400] if clock is None else clock
    raw = RawLog(tmp_path / "raw_logs.jsonl", clock=lambda: now[0])
    store = Store(tmp_path / "episodic.db", categories=cfg.pager.categories, clock=lambda: now[0])
    embedder = FakeEmbedder(dim=8, vectors=vectors)
    client = FakeClient(responses)
    pager = MemoryPager(
        raw_log=raw, store=store, embedder=embedder, client=client,
        config=cfg, clock=lambda: now[0], purify_instruction=purify_instruction,
    )
    return cfg, now, raw, store, embedder, client, pager


def _append_turns(raw, now, turns, *, step=60, text_size=80):
    for index in range(turns):
        now[0] += step
        raw.append("user", f"user-{index} " + "x" * text_size)
        now[0] += step
        raw.append("assistant", f"assistant-{index} " + "y" * text_size)


def _valid_facts(count=1):
    return json.dumps([
        {"fact": f"[2020-01-01] user fact {index}", "category": "fact", "importance": 3}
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
            {"fact": "[2020-01-01] old date", "category": "fact", "importance": 1},
            {"fact": "principle fact", "category": "principle", "importance": 5},
            {"fact": "lesson fact", "category": "lesson", "importance": 3},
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
    _, now, raw, store, _, client, pager = _pager(
        tmp_path, example_yaml_path, responses=["not json", _valid_facts()], hard=50, target=20,
    )
    _append_turns(raw, now, 4, text_size=100)
    assert not pager.evict().skipped
    assert client.calls == 2
    store.close()

    _, now, raw, store, _, client, pager = _pager(
        tmp_path / "failed", example_yaml_path, responses=["bad", "bad"], hard=50, target=20,
    )
    _append_turns(raw, now, 4, text_size=100)
    assert pager.evict().reason == "purify_failed"
    assert client.calls == 2
    assert store.count() == 0
    assert store.get_active_cursor() == 0
    store.close()


def test_dedup_threshold_boundary(tmp_path, example_yaml_path):
    base = np.array([1.0, 0, 0, 0, 0, 0, 0, 0], dtype=np.float32)
    def mix(value):
        return np.array([value, np.sqrt(1 - value * value), 0, 0, 0, 0, 0, 0], dtype=np.float32)
    cfg, now, raw, store, embedder, _, pager = _pager(
        tmp_path, example_yaml_path,
        responses=[json.dumps([{"fact": "covered", "category": "fact", "importance": 3}]),
                   json.dumps([{"fact": "inserted", "category": "fact", "importance": 3}])],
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
            {"fact": "one", "category": "fact", "importance": 3},
            {"fact": "two", "category": "fact", "importance": 3},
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
    _, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=["bad", "bad"])
    with store:
        _append_turns(raw, now, 2)
        original = _raw_payloads(raw)
        result = pager.evict(force=True)
        assert result.skipped and result.reason == "purify_failed"
        [backup] = (tmp_path / "archive").iterdir()
        assert result.cut is not None
        assert result.backup_path == str(backup)
        assert store.get_active_cursor() == store.count() == 0
        assert client.calls == 2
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
    _, now, raw, store, _, client, pager = _pager(
        tmp_path, example_yaml_path, responses=["bad", "bad", _valid_facts(), _valid_facts()],
    )
    with store:
        for _ in range(2):
            raw.append("user", "question")
            raw.append("assistant", "answer")
        ts = now[0]
        archive = tmp_path / "archive"
        first = pager.evict(force=True)
        assert first.skipped and first.reason == "purify_failed" and first.cut is not None
        assert store.get_active_cursor() == store.count() == 0
        assert client.calls == 2
        backup = archive / f"{ts}.json"
        assert first.backup_path == str(backup)
        before = backup.read_bytes()
        first_chunk = json.loads(before)["messages"]
        assert first_chunk == _raw_payloads(raw)[:first.cut.cut_index]

        raw.append("user", "question")
        raw.append("assistant", "answer")
        second = pager.evict(force=True)
        second_backup = archive / f"{ts}-1.json"
        assert not second.skipped and second.cut is not None
        assert second.backup_path == str(second_backup)
        second_chunk = _raw_payloads(raw)[:second.cut.cut_index]
        assert second_chunk != first_chunk
        assert _read_archive(second_backup)["messages"] == second_chunk
        assert backup.read_bytes() == before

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
        {"fact": "[2020-01-01] 火星项目", "category": "fact", "importance": 4},
        {"fact": "[2021-03-12] 睡前读书", "category": "lesson", "importance": 2},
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
                "fact": entry["fact"].split("] ", 1)[1], "category": entry["category"],
                "importance": entry["importance"], "stamped": memory.fact_text,
                "inserted_id": memory.id, "dedup": "insert",
            }
            assert (memory.category, memory.importance) == (record["category"], record["importance"])


def test_archive_update_dedup_records_existing_id(tmp_path, example_yaml_path):
    base = np.eye(8, dtype=np.float32)[0]
    _, now, raw, store, embedder, _, pager = _pager(
        tmp_path, example_yaml_path,
        responses=[json.dumps([{"fact": "covered", "category": "fact", "importance": 3}])],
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
            "fact": "covered", "category": "fact", "importance": 3, "stamped": store.get(existing).fact_text,
            "inserted_id": existing, "dedup": "update",
        }]
        assert store.get(existing).fact_text == stamp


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
        purify = pager._purify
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

        monkeypatch.setattr(pager, "_purify", inspect_placeholder)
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
    cfg, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[_valid_facts()])
    with store:
        _append_turns(raw, now, 2)

        def fail_chat(**kwargs):
            client.calls += 1
            raise RuntimeError("boom")

        monkeypatch.setattr(client, "chat", fail_chat)
        result = pager.evict(force=True)
        assert result.skipped and result.reason == "purify_failed"
        assert client.calls == 1 + cfg.pager.purify_max_retries
        archive = _read_archive(result.backup_path)
        assert archive["purify_error"] == "RuntimeError: boom"
        assert archive["purify_raw"] is None
        assert archive["facts"] == []
        assert store.count() == store.get_active_cursor() == 0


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
    response = json.dumps([{"fact": fact, "category": "fact", "importance": 3}])
    _, _, _, _, _, _, pager = _pager(tmp_path, example_yaml_path, responses=[response])
    normalized, raw = pager._purify([RawMessage(1, 1765121400, "user", "hi", ())])
    assert normalized == [{"fact": fact, "category": "fact", "importance": 3}]
    assert raw == response


def test_assistant_speech_failure_keeps_state_untouched(tmp_path, example_yaml_path):
    cfg, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[
        json.dumps([{"fact": "助手表示届时会翻记录对账", "category": "fact", "importance": 3}]),
    ] * 2)
    with store:
        _append_turns(raw, now, 2)
        before_raw = raw.path.read_bytes()
        original = _raw_payloads(raw)
        result = pager.evict(force=True)
        assert result.skipped and result.reason == "purify_failed"
        assert client.calls == 1 + cfg.pager.purify_max_retries == 2
        assert store.count() == store.get_active_cursor() == 0
        assert raw.path.read_bytes() == before_raw
        archive = _read_archive(result.backup_path)
        assert archive["messages"] == original[:result.cut.cut_index]
        assert archive["facts"] == []
        assert isinstance(archive["purify_error"], str) and archive["purify_error"]
        assert "assistant speech in fact" in archive["purify_error"]
        assert archive["purify_raw"] == json.dumps([{"fact": "助手表示届时会翻记录对账", "category": "fact", "importance": 3}])


def test_assistant_speech_retries_like_invalid_json(tmp_path, example_yaml_path):
    _, _, _, _, _, client, pager = _pager(
        tmp_path, example_yaml_path,
        responses=[json.dumps([{"fact": "AI 表示会记住", "category": "fact", "importance": 3}])] * 2,
    )
    chunk = [RawMessage(1, 1765121400, "user", "hi", ())]
    assert pager._purify(chunk) is None and client.calls == 2
    _, _, _, _, _, client, pager = _pager(tmp_path / "bad", example_yaml_path, responses=["not json", _valid_facts()])
    assert pager._purify(chunk) is not None and client.calls == 2


def test_purify_instruction_v5_fingerprint_changed():
    from app.cli_chat import PURIFY_INSTRUCTION

    assert hashlib.sha256(PURIFY_INSTRUCTION.encode("utf-8")).hexdigest()[:12] != "33f2b3fb4b48"
    assert "双方约定要写成「双方约定……」，不要弱化成「用户希望……」。" in PURIFY_INSTRUCTION
    assert "严禁记录 [assistant] 的任何表述、承诺、反应或后续行为" in PURIFY_INSTRUCTION


def test_purify_rejects_lone_surrogate_fact(tmp_path, example_yaml_path):
    response = json.dumps([{"fact": "emoji \ud83d", "category": "fact", "importance": 3}], ensure_ascii=False)
    assert any(0xD800 <= ord(char) <= 0xDFFF for char in response)  # ensure_ascii=False keeps it raw.
    cfg, _, _, _, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[response] * 2)
    chunk = [RawMessage(1, 1765121400, "user", "hi", ())]
    assert pager._purify(chunk) is None
    assert client.calls == 1 + cfg.pager.purify_max_retries
    assert pager._last_purify_error.startswith("ValueError: fact contains lone surrogate")

    # Control: a well-formed surrogate pair (real emoji) is not touched by the guard.
    emoji = "emoji \U0001F600"
    valid = json.dumps([{"fact": emoji, "category": "fact", "importance": 3}], ensure_ascii=False)
    _, _, _, _, _, client, pager = _pager(tmp_path / "emoji", example_yaml_path, responses=[valid])
    normalized, raw = pager._purify(chunk)
    assert normalized == [{"fact": emoji, "category": "fact", "importance": 3}]
    assert raw == valid and client.calls == 1
    store = pager._store
    store.close()


def test_evict_lone_surrogate_response_falls_back_to_purify_failed(tmp_path, example_yaml_path):
    response = json.dumps([{"fact": "emoji \ud83d", "category": "fact", "importance": 3}], ensure_ascii=False)
    cfg, now, raw, store, _, client, pager = _pager(tmp_path, example_yaml_path, responses=[response] * 2)
    with store:
        _append_turns(raw, now, 2)
        before_raw = raw.path.read_bytes()
        result = pager.evict(force=True)
        assert result.skipped and result.reason == "purify_failed"
        assert result.backup_path and Path(result.backup_path).is_file()
        assert client.calls == 1 + cfg.pager.purify_max_retries
        assert store.count() == 0 and store.get_active_cursor() == 0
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
