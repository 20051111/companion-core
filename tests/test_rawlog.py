"""Stage 1 acceptance tests for the append-only log."""

import builtins
import io
from itertools import count
from pathlib import Path

import pytest

from app.rawlog import RawLog, RawLogError, RawMessage


@pytest.fixture
def raw_path(tmp_path):
    return tmp_path / "raw_logs.jsonl"


@pytest.fixture
def fake_clock():
    return count(1765082340).__next__


def test_append_then_read_roundtrip(raw_path, fake_clock):
    log = RawLog(raw_path, clock=fake_clock)
    written = [log.append(role, text) for role, text in (
        ("user", "刚到家"), ("assistant", "欢迎回来"), ("user", "你好"), ("assistant", "晚安"),
    )]
    records = log.read_all()
    assert records == written
    assert [m.msg_id for m in records] == [1, 2, 3, 4]
    assert [m.ts for m in records] == list(range(1765082340, 1765082344))
    assert all(m.media_refs == () for m in records)
    assert raw_path.read_bytes().splitlines(keepends=True)[0] == (
        '{"msg_id":1,"ts":1765082340,"role":"user","text":"刚到家","media_refs":[]}\n'
    ).encode("utf-8")


def test_append_only_bytes_invariant(raw_path, fake_clock):
    log = RawLog(raw_path, clock=fake_clock)
    for index in range(3):
        log.append("user", str(index))
    before = raw_path.read_bytes()
    records_before = log.read_all()
    for index in range(3, 5):
        log.append("assistant", str(index))
    assert raw_path.read_bytes().startswith(before)
    assert log.read_all()[:3] == records_before


def test_msg_id_strictly_consecutive_and_idempotent_across_instances(raw_path, fake_clock):
    logs = [RawLog(raw_path, clock=fake_clock) for _ in range(2)]
    ids = [logs[index % 2].append("user", str(index)).msg_id for index in range(5)]
    assert ids == [1, 2, 3, 4, 5]
    reopened = RawLog(raw_path, clock=fake_clock)
    assert reopened.append("assistant", "ok").msg_id == 6
    before = raw_path.read_bytes()
    assert reopened.read_all() == reopened.read_all()
    assert raw_path.read_bytes() == before


def test_sequential_appends_across_instances_have_no_gaps(raw_path):
    logs = [RawLog(raw_path, clock=lambda: 1) for _ in range(3)]
    written = [
        logs[index % 3].append(role, str(index))
        for index, role in enumerate(("user", "assistant", "user", "assistant", "user", "assistant"))
    ]
    records = RawLog(raw_path).read_all()
    assert [message.msg_id for message in records] == [1, 2, 3, 4, 5, 6]
    assert [message.role for message in records] == [message.role for message in written]


@pytest.mark.parametrize(("text", "media"), [
    ("data:image/png;base64,AAAA", None), ("xxx base64, yyy", None),
    ("看图", ["data:image/png;base64,AAAA"]),
])
def test_base64_rejected_before_write(raw_path, fake_clock, text, media):
    log = RawLog(raw_path, clock=fake_clock)
    with pytest.raises(RawLogError):
        log.append("user", text, media)
    assert not raw_path.exists()
    log.append("assistant", "ok")
    before = raw_path.read_bytes()
    with pytest.raises(RawLogError):
        log.append("user", text, media)
    assert raw_path.read_bytes() == before


@pytest.mark.parametrize("media", ["a.png", [123], [""], ("a.png",)])
def test_media_refs_must_be_local_path_strings(raw_path, fake_clock, media):
    with pytest.raises(RawLogError):
        RawLog(raw_path, clock=fake_clock).append("user", "x", media)
    assert not raw_path.exists()


def test_media_paths_are_never_opened(raw_path, fake_clock, tmp_path, monkeypatch):
    paths = [tmp_path / "a.png", tmp_path / "b.png"]
    opened = []

    def track(opener):
        def wrapper(path, *args, **kwargs):
            opened.append(Path(path))
            return opener(path, *args, **kwargs)
        return wrapper

    monkeypatch.setattr(builtins, "open", track(builtins.open))
    monkeypatch.setattr(io, "open", track(io.open))
    log = RawLog(raw_path, clock=fake_clock)
    media = [str(path) for path in paths]
    assert log.append("user", "看图", media).media_refs == tuple(media)
    assert log.read_all()[0].media_refs == tuple(media)
    assert raw_path in opened
    assert set(paths).isdisjoint(opened)


def test_invalid_role_rejected(raw_path, fake_clock):
    with pytest.raises(RawLogError):
        RawLog(raw_path, clock=fake_clock).append("system", "x")
    with pytest.raises(RawLogError):
        RawMessage(1, 1, "tool", "x", ())


@pytest.mark.parametrize("timestamp", ["123", True])
def test_clock_must_return_int(raw_path, timestamp):
    with pytest.raises(RawLogError):
        RawLog(raw_path, clock=lambda: timestamp).append("user", "x")


def test_media_none_equals_empty(raw_path, fake_clock):
    log = RawLog(raw_path, clock=fake_clock)
    log.append("user", "a", None)
    log.append("assistant", "b", [])
    assert all(b'"media_refs":[]' in line for line in raw_path.read_bytes().splitlines())


def test_active_window_cursor_boundaries(raw_path, fake_clock):
    log = RawLog(raw_path, clock=fake_clock)
    for index in range(5):
        log.append("user", str(index))
    assert [m.msg_id for m in log.active_window(0)] == [1, 2, 3, 4, 5]
    assert [m.msg_id for m in log.active_window(2)] == [3, 4, 5]
    assert log.active_window(5) == []
    assert log.active_window(99) == []


def test_max_msg_id_empty_file(raw_path):
    log = RawLog(raw_path)
    assert log.max_msg_id() == 0
    raw_path.touch()
    assert log.max_msg_id() == 0
    assert log.read_all() == []


def test_corrupt_line_raises(raw_path, fake_clock):
    log = RawLog(raw_path, clock=fake_clock)
    log.append("user", "ok")
    with raw_path.open("ab") as handle:
        handle.write(b"not json\n")
    with pytest.raises(RawLogError, match="line 2"):
        log.read_all()


def test_no_print_no_third_party_logging(repo_root):
    source = (repo_root / "app" / "rawlog.py").read_text(encoding="utf-8")
    assert all(token not in source for token in ("print(", "loguru", "structlog", "logbook"))
