"""Offline tests for heartbeat detection, persistence and real host registration."""
from __future__ import annotations

import json
import logging
import sqlite3
import sys
from contextlib import closing
from io import IOBase
from typing import Any
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from shutil import copytree
from zoneinfo import ZoneInfo

import pytest
import yaml

from app.config import load_config
from app.mod_host import ModHost, OutboundMessage, TurnInfo
from mods.heartbeat_mind import outbound
from mods.heartbeat_mind.anchors import Message, Parameters, scan_anchors
from mods.heartbeat_mind.outbound import HeartbeatMind, sanitize_outbound_text
from mods.heartbeat_mind.sources import read_messages
from mods.heartbeat_mind.store import append_anchor, load_anchors

TZ = ZoneInfo("Asia/Shanghai")
NOW = 2_000_000
PARAMS = Parameters()
REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "mods" / "heartbeat_mind"


def local(hour: int, minute: int = 0, day: int = 1, tz: ZoneInfo = TZ) -> int:
    return int(datetime(2026, 1, day, hour, minute, tzinfo=tz).timestamp())

def user(msg_id: int = 731, ts: int = NOW - 1800, text: str = "继续讨论交稿计划") -> Message:
    return Message(msg_id, ts, "user", text)

def reply(ts: int = NOW - 1700, msg_id: int = 732) -> Message:
    return Message(msg_id, ts, "assistant", "收到")

class Sandbox:
    def __init__(self, root: Path) -> None:
        self.raw = root / "feeds" / "raw_logs.jsonl"
        self.raw.parent.mkdir()
        self.db = root / "test.db"
        self.data = root / "modsdata" / "heartbeat_mind"
        self.records = self.data / "anchors.jsonl"
        self.now = NOW

    def write(self, *messages: Message) -> None:
        self.raw.write_text("\n".join(json.dumps({**asdict(msg), "media_refs": []}) for msg in messages), encoding="utf-8")

    def mind(self, params: Parameters = PARAMS) -> HeartbeatMind:
        return HeartbeatMind(data_dir=self.data, raw_log_path=self.raw, db_path=self.db,
                             timezone=TZ, clock=lambda: self.now, params=params)

@pytest.fixture
def box(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path)


def test_assistant_last_no_anchor(box: Sandbox) -> None:
    box.write(user(), reply())
    assert scan_anchors((user(), reply()), NOW, TZ, PARAMS) == ()
    mind = box.mind(); mind.scan()
    assert mind.poll_outbound() == () and not box.records.exists()


def test_open_topic_silence_boundaries() -> None:
    anchor, = scan_anchors((user(text="  讨论  " + "事" * 50),), NOW, TZ, PARAMS)
    assert anchor.anchor_id == "open:731" and anchor.silence_sec == 1800 and len(anchor.excerpt) == 40
    for silence in (1799, PARAMS.stale_threshold_sec):
        assert scan_anchors((user(ts=NOW - silence),), NOW, TZ, PARAMS) == ()


def test_scan_persists_exactly_one_traceable_message(box: Sandbox) -> None:
    box.write(user()); mind = box.mind(); mind.scan(); mind.scan()
    message, = mind.poll_outbound()
    assert mind.poll_outbound() == ()
    record, = load_anchors(box.records)
    assert "msg 731" in message.text and message.media == ()
    assert record["anchor_id"] == "open:731" and record["sent_at"] == NOW and record["text"] == message.text


@pytest.mark.parametrize("restart", [False, True])
def test_deduplication_independent_of_rate_limit(box: Sandbox, restart: bool) -> None:
    opts = replace(PARAMS, min_outbound_gap_sec=0)
    box.write(user()); mind = box.mind(opts); mind.scan()
    assert len(mind.poll_outbound()) == 1
    mind = box.mind(opts) if restart else mind
    mind.scan()
    assert mind.poll_outbound() == () and len(load_anchors(box.records)) == 1


@pytest.mark.parametrize("restart", [False, True])
def test_rate_limit_survives_restart_and_opens_at_six_hours(box: Sandbox, restart: bool) -> None:
    box.write(user()); mind = box.mind(); mind.scan()
    assert mind.poll_outbound()
    mind = box.mind() if restart else mind
    box.now += 3600; box.write(user(733, box.now - 1800)); mind.scan()
    assert mind.poll_outbound() == ()
    box.now = NOW + PARAMS.min_outbound_gap_sec
    box.write(user(734, box.now - 1800)); mind.scan()
    message, = mind.poll_outbound()
    assert "msg 734" in message.text


def test_time_mention_due_at_eight_pm(box: Sandbox) -> None:
    box.write(user(ts=local(15), text="今晚 8 点交稿"), reply(local(15, 1)))
    mind = box.mind(); box.now = local(20) - 1; mind.scan()
    assert mind.poll_outbound() == ()
    box.now += 1; mind.scan()
    message, = mind.poll_outbound()
    assert "msg 731" in message.text
    assert load_anchors(box.records)[0]["anchor_id"] == "time:731:今晚"


def test_no_time_word_or_synthetic_input_never_creates_time_anchor() -> None:
    for text in ("今天天气不错", "[heartbeat] 用户曾提到今晚 8 点", "下周三 3 点交稿", "今晚 28 点交稿"):
        assert scan_anchors((user(ts=local(19), text=text), reply(local(19, 1))), local(20), TZ, PARAMS) == ()
    assert scan_anchors((user(text="[heartbeat] synthetic"),), NOW, TZ, PARAMS) == ()


def test_time_max_age_and_stale_are_independent() -> None:
    start = local(0, 30)
    rows = (user(ts=start, text="明天下午 3 点开会"), reply(start + 60))
    assert scan_anchors(rows, local(15, day=2), TZ, replace(PARAMS, stale_threshold_sec=48 * 3600)) == ()
    rows = (user(ts=local(14), text="今晚"), reply(local(14, 1)))
    assert scan_anchors(rows, local(20), TZ, PARAMS) == ()


def test_open_topic_priority_and_single_dispatch(box: Sandbox) -> None:
    box.write(user(ts=local(16), text="今晚 8 点交稿"), reply(local(16, 1)), user(733, local(19)))
    box.now = local(20); mind = box.mind(); mind.scan()
    message, = mind.poll_outbound()
    assert "msg 733" in message.text and load_anchors(box.records)[0]["kind"] == "open_topic"


def test_sanitize_nested_actions_whitespace_and_length() -> None:
    assert sanitize_outbound_text(" 甲（(笑)） 乙 (笑)\n *抬头* 丙 ") == "甲 乙 丙"
    assert sanitize_outbound_text("字" * 210 + "（笑）") == "字" * 200
    assert sanitize_outbound_text("甲（截断") == "甲"


@pytest.mark.parametrize("text", ["（笑）*抬头* 我想你，在干嘛，好无聊", "刚更新 API_KEY=examplecredential123456789"])
def test_notices_have_no_first_person_actions_or_credentials(box: Sandbox, text: str) -> None:
    box.write(user(text=text)); mind = box.mind(); mind.scan()
    message, = mind.poll_outbound()
    assert all(term not in message.text for term in ("我", "在干嘛", "好无聊", "笑", "抬头", "*"))
    assert "examplecredential" not in box.records.read_text(encoding="utf-8")


def test_missing_and_damaged_history(box: Sandbox) -> None:
    assert load_anchors(box.records) == []
    box.data.mkdir(parents=True); box.records.write_bytes(b'{"anchor_id":"first"}\n\xfd\n{"anchor_id":"last"}\n{')
    box.write(user()); box.mind().scan()
    assert [entry["anchor_id"] for entry in load_anchors(box.records)] == ["first", "last", "open:731"]


def test_large_history_keeps_only_500_valid_tail_records(box: Sandbox) -> None:
    box.data.mkdir(parents=True)
    box.records.write_text("".join(json.dumps({"id": i, "pad": "a" * 2000}) + "\n" for i in range(600)), encoding="utf-8")
    assert [entry["id"] for entry in load_anchors(box.records)] == list(range(100, 600))


def test_append_failure_logs_and_does_not_queue(box: Sandbox, caplog: pytest.LogCaptureFixture) -> None:
    box.records.mkdir(parents=True)
    record = {"anchor_id": "open:731", "kind": "open_topic", "msg_id": 731, "ts": NOW, "silence_sec": 0,
              "excerpt": "", "sent_at": NOW, "text": "notice"}
    assert not append_anchor(box.records, record) and "could not append" in caplog.text
    box.write(user()); mind = box.mind(); mind.scan()
    assert mind.poll_outbound() == ()


def test_timezone_controls_wall_clock_wake_time() -> None:
    utc = ZoneInfo("UTC")
    rows = (user(ts=local(11, tz=utc), text="今晚"), reply(local(11, 1, tz=utc)))
    params = replace(PARAMS, stale_threshold_sec=12 * 3600)
    cn, = scan_anchors(rows, local(20, tz=utc), TZ, params)
    other, = scan_anchors(rows, local(20, tz=utc), utc, params)
    assert cn.wake_at == local(20) and other.wake_at == local(20, tz=utc)


def test_cursor_filter_and_raw_log_sorting(box: Sandbox) -> None:
    box.write(user(731), reply(msg_id=730))
    with closing(sqlite3.connect(box.db)) as conn, conn:
        conn.execute("CREATE TABLE system_state (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO system_state VALUES ('active_cursor_id', '731')")
    with box.raw.open("ab") as stream:
        stream.write(b"\n\xff\nnot json\n")
    assert [msg.msg_id for msg in read_messages(box.raw, 0)] == [730, 731]
    mind = box.mind(); mind.scan()
    assert mind.poll_outbound() == ()

def fail() -> None:
    raise RuntimeError("heartbeat test probe")

def test_scheduled_jobs_catches_failures(box: Sandbox, monkeypatch: pytest.MonkeyPatch,
                                         caplog: pytest.LogCaptureFixture) -> None:
    ((interval, job),) = box.mind(replace(PARAMS, scan_interval_sec=1)).scheduled_jobs()
    monkeypatch.setattr(outbound, "scan_anchors", lambda *_: fail()); job()
    assert isinstance(interval, float) and interval == 60.0 and "scheduled scan failed" in caplog.text

def test_real_host_import_start_poll_and_isolation(tmp_path: Path, box: Sandbox, example_yaml_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    declaration = tmp_path / "config/mods/heartbeat_mind.yaml"
    declaration.parent.mkdir(parents=True)
    declaration.write_text("enabled: true\nmodule: mods.heartbeat_mind\n", encoding="utf-8")
    copytree(SOURCE, tmp_path / "mods/heartbeat_mind", ignore=lambda _, names: [n for n in names if n == "__pycache__"])
    for marker in ("ARCHITECTURE.md", "config.example.yaml"):
        (tmp_path / marker).touch()
    raw = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    raw["mod_host"]["enabled"] = True
    raw["paths"].update(memory_dir="feeds", db_path="test.db")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    config = load_config(config_path, repo_root=tmp_path)
    with monkeypatch.context() as patch:
        for name in tuple(sys.modules):
            if name == "mods" or name.startswith("mods.heartbeat_mind"):
                patch.delitem(sys.modules, name)
        with monkeypatch.context() as spy:
            original = Path.open
            def check(path: Path, *args: Any, **kwargs: Any) -> IOBase:
                assert path.name not in {"config.yaml", "raw_logs.jsonl", "anchors.jsonl", "test.db"}
                return original(path, *args, **kwargs)
            spy.setattr(Path, "open", check)
            host = ModHost(tmp_path, config)
        assert host.collect_outbound() == host.scheduled_jobs() == () and not box.data.exists()
        host.call_hook("on_process_start")
        module = sys.modules["mods.heartbeat_mind"]
        patch.setattr(sys.modules["mods.heartbeat_mind.outbound"]._instance, "_clock", lambda: NOW)
        box.write(user()); ((interval, job),) = host.scheduled_jobs(); job()
        message, = host.collect_outbound()
        assert interval == 1800.0 and isinstance(message, OutboundMessage) and message.media == ()
        patch.setattr(module, "poll_outbound", fail)
        assert host.collect_outbound() == ()
        assert [r.name for r in caplog.records if r.levelno == logging.ERROR] == ["app.mod_host"]
        disabled = ModHost(tmp_path, replace(config, mod_host=replace(config.mod_host, enabled=False)))
        assert disabled.collect_outbound() == disabled.scheduled_jobs() == ()
        assert disabled.gate_decision(TurnInfo((), "", NOW)) is True

def test_example_declaration_and_hook_shim() -> None:
    example = yaml.safe_load((REPO / "config/mods/heartbeat_mind.example.yaml").read_text(encoding="utf-8"))
    assert example == {"enabled": False, "module": "mods.heartbeat_mind", "snapshot_exclude": []}
    assert len((SOURCE / "__init__.py").read_text(encoding="utf-8").splitlines()) <= 30
