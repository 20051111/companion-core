"""Offline acceptance tests for the LLBot OneBot v11 QQ gateway."""

import hashlib
import io
import json
import logging
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import wave
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK, InvalidStatus

from app import qq_bot
from app.adapters.qq_gateway import QQGateway
from app.capabilities import MEDIA_IN_IMAGE
from app.cli_chat import PURIFY_INSTRUCTION, format_evict
from app.config import ConfigError, load_config
from app.context_builder import ContextBuilder
from app.core import CompanionCore, CoreError
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.media import HISTORY_MEDIA_PLACEHOLDER, QQ_FACE_PLACEHOLDER, MediaLibrary
from app.memory_pager import EvictResult, MemoryPager
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.store import Store


def _clock():
    return 1765121400


def _background(action):
    result = Future()

    def run():
        try:
            result.set_result(action())
        except BaseException as exc:
            result.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return result


def _wait_for(action):
    return _background(action).result(timeout=5)


@pytest.fixture
def make_core(tmp_path, example_yaml_path):
    with ExitStack() as stack:
        def build(replies=("ok",), *, admin=(1,), allow_private=True, allow_group_ids=(),
                  debounce_window=0.05, **cfg_overrides):
            profiles = tmp_path / "profiles"
            profiles.mkdir()
            (profiles / "SOUL.md").write_text("静态角色", encoding="utf-8")
            (profiles / "USER.md").write_text("静态档案", encoding="utf-8")
            cfg = load_config(example_yaml_path, repo_root=tmp_path)
            qq = replace(
                cfg.qq, admin_user_ids=admin, allow_private=allow_private,
                allow_group_ids=allow_group_ids, debounce_window=debounce_window, **cfg_overrides,
            )
            cfg = replace(cfg, qq=qq, paths=replace(cfg.paths, memory_dir=str(profiles)))
            log = RawLog(profiles / "raw_logs.jsonl", clock=_clock)
            store = stack.enter_context(Store(cfg.paths.db_path, categories=cfg.pager.categories, clock=_clock))
            embedder = FakeEmbedder(8)
            retriever = Retriever(store=store, embedder=embedder, retrieval_cfg=cfg.retrieval, clock=_clock)
            builder = ContextBuilder(
                raw_log=log, store=store, retriever=retriever, memory_dir=profiles,
                timezone_name=cfg.timezone, clock=_clock,
            )
            purify = FakeClient(["[]"])
            pager = MemoryPager(
                raw_log=log, store=store, embedder=embedder, client=purify,
                config=cfg, clock=_clock, purify_instruction=PURIFY_INSTRUCTION,
            )
            return CompanionCore(
                config=cfg, raw_log=log, store=store, retriever=retriever, context_builder=builder,
                client=FakeClient(replies), pager=pager, purify_client=purify, clock=_clock,
            )

        yield build


class FakeWS:
    def __init__(self, recv_queue=()):
        self.sent: list[str] = []
        self.recv_queue = queue.Queue()
        for item in recv_queue:
            self.recv_queue.put(item)
        self.closed = False

    def recv(self):
        try:
            item = self.recv_queue.get(timeout=5)
        except queue.Empty:
            raise ConnectionClosedOK(None, None) from None
        if isinstance(item, Exception):
            raise item
        return item

    def send(self, text):
        self.sent.append(text)

    def close(self):
        if not self.closed:
            self.closed = True
            self.recv_queue.put(ConnectionClosedOK(None, None))

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


class RecordingSleep:
    def __init__(self):
        self.calls: list[float] = []

    def __call__(self, value):
        self.calls.append(value)


def _unexpected(*args, **kwargs):
    pytest.fail("unexpected WebSocket connection or download")


def _build_library(tmp_path):
    return MediaLibrary(tmp_path / "profiles", clock=_clock)


def _enable_media(core):
    cfg = core.config
    return replace(
        cfg, media=replace(cfg.media, enabled=True), models=replace(cfg.models, main_chat_input=("image",)),
    )


@pytest.fixture
def attach():
    with ExitStack() as stack:
        def build(core, *, ws=None, sleep=None, ws_factory=_unexpected, downloader=_unexpected, media_library=None):
            ws = ws if ws is not None else FakeWS()
            sleep = sleep if sleep is not None else RecordingSleep()
            gateway = QQGateway(
                core, core.config, sleep=sleep, rng=random.Random(1234),
                ws_factory=ws_factory, downloader=downloader, media_library=media_library,
            )
            gateway._ws = ws
            stack.callback(_wait_for, gateway.stop)
            return gateway, ws, sleep

        yield build


def _event(user_id=1, text="你好", *, message_type="private", group_id=None):
    event = {
        "post_type": "message", "message_type": message_type, "user_id": user_id,
        "message": [{"type": "text", "data": {"text": text}}],
    }
    if group_id is not None:
        event["group_id"] = group_id
    return event


def _receive(gateway, event):
    gateway.handle_event(json.dumps(event))


def _actions(ws):
    return [json.loads(item) for item in ws.sent]


def _replies(ws):
    return [item["params"]["message"] for item in _actions(ws)]


def test_private_delivery_bubbles_and_delay(make_core, attach, monkeypatch):
    core = make_core(("a|||bb|||ccc",), admin=(234567890,))
    order = []
    gateway, ws, _ = attach(core, sleep=lambda delay: order.append(("sleep", delay)))
    send = ws.send

    def record_send(payload):
        order.append(("send", json.loads(payload)["params"]["message"]))
        send(payload)

    monkeypatch.setattr(ws, "send", record_send)
    _receive(gateway, _event(234567890, " 你好 "))
    _wait_for(gateway.coordinator.barrier)

    assert gateway.config is core.config
    assert [item.text for item in core.history() if item.role == "user"] == ["你好"]
    actions = _actions(ws)
    assert [item["action"] for item in actions] == ["send_private_msg"] * 3
    assert [item["params"] for item in actions] == [
        {"user_id": 234567890, "message": bubble} for bubble in ("a", "bb", "ccc")
    ]
    echoes = [item["echo"] for item in actions]
    assert all(echoes) and len(set(echoes)) == 3
    rng = random.Random(1234)
    second, third = [min(4.0, 0.6 + length * 0.04) * (1 + (rng.random() - 0.5) * 0.4) for length in (2, 3)]
    assert order == [
        ("send", "a"), ("sleep", pytest.approx(second)), ("send", "bb"),
        ("sleep", pytest.approx(third)), ("send", "ccc"),
    ]


@pytest.mark.parametrize(("options", "event", "expected"), [
    ({}, _event(2), None),
    ({}, _event(1, message_type="group", group_id=99), None),
    ({"allow_private": False}, _event(1), None),
    ({"admin": ()}, _event(42), {"user_id": 42, "message": "ok"}),
    ({}, _event(1), {"user_id": 1, "message": "ok"}),
    ({"allow_group_ids": (99,)}, _event(42, message_type="group", group_id=99),
     {"group_id": 99, "message": "ok"}),
])
def test_allowlist_and_group_routing(make_core, attach, options, event, expected):
    core = make_core(**options)
    gateway, ws, _ = attach(core)
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)

    actions = _actions(ws)
    if expected is None:
        assert actions == []
        assert core.history() == []
        assert core.client.calls == 0
    else:
        assert core.client.calls == 1
        assert [item.text for item in core.history() if item.role == "user"] == ["你好"]
        assert len(actions) == 1
        assert actions[0]["action"] == ("send_group_msg" if "group_id" in expected else "send_private_msg")
        assert actions[0]["params"] == expected


def test_admin_commands_barrier_precedes_send(make_core, attach, monkeypatch):
    core = make_core()
    gateway, ws, _ = attach(core)
    order = []
    barrier, send = gateway.coordinator.barrier, ws.send
    evict_calls = []

    def record_barrier():
        order.append("barrier")
        barrier()

    def record_send(payload):
        order.append("send")
        send(payload)

    def fake_evict(*, force=False):
        evict_calls.append(force)
        return EvictResult(
            cut=None, evicted_count=0, inserted_ids=(), updated_ids=(), skipped=True,
            reason="below threshold", backup_path=None,
        )

    monkeypatch.setattr(gateway.coordinator, "barrier", record_barrier)
    monkeypatch.setattr(ws, "send", record_send)
    monkeypatch.setattr(core, "evict", fake_evict)
    _wait_for(lambda: _receive(gateway, _event(text="/stats")))
    assert order == ["barrier", "send"]
    assert _replies(ws)[0] == (
        "window_tokens: 0\nactive_cursor_id: 0\nmemory_count: 0\n"
        "memories_event: 0; memories_glossary: 0\n"
        "fallback_active: 0"
    )
    _wait_for(lambda: _receive(gateway, _event(text="/evict")))
    assert evict_calls == [True]
    for command in ("/reset", "/stop", "/foo"):
        _wait_for(lambda command=command: _receive(gateway, _event(text=command)))
        assert _replies(ws)[-1].startswith("未知命令：")
        assert command in _replies(ws)[-1]
    assert core.client.calls == 0
    assert core.history() == []


def test_mod_command_host_reply_keeps_group_until_private_command_barrier(make_core, attach, monkeypatch):
    core = make_core(("主动回复", "普通回复"), allow_group_ids=(99,))
    generating = threading.Event()
    next_barrier = threading.Event()
    generate = core._generate_host_turn

    def delayed_generate(*args, **kwargs):
        generating.set()
        assert next_barrier.wait(5)
        return generate(*args, **kwargs)

    class Host:
        def bind_host_turn_requester(self, requester):
            self.request = requester

        def dispatch_mod_command(self, command, argument, *, is_admin):
            if argument == "fire":
                self.request("proactive", "发出提醒")
                return "已启动"
            return "已删除"

        def collect_outbound(self):
            return ()

    core.mod_host = Host()
    monkeypatch.setattr(core, "_generate_host_turn", delayed_generate)
    gateway, ws, _ = attach(core)
    _receive(gateway, _event(text="/demo fire", message_type="group", group_id=99))
    assert generating.wait(5)
    barrier = gateway.coordinator.barrier

    def drain():
        next_barrier.set()
        barrier()

    monkeypatch.setattr(gateway.coordinator, "barrier", drain)
    _wait_for(lambda: _receive(gateway, _event(text="/demo del")))
    _receive(gateway, _event())
    _wait_for(barrier)
    assert [action["params"] for action in _actions(ws)] == [
        {"group_id": 99, "message": "已启动"},
        {"group_id": 99, "message": "主动回复"},
        {"user_id": 1, "message": "已删除"},
        {"user_id": 1, "message": "普通回复"},
    ]


def test_admin_evict_forces_and_formats(make_core, attach, monkeypatch):
    core = make_core()
    gateway, ws, _ = attach(core)
    result = EvictResult(
        cut=None, evicted_count=0, inserted_ids=(), updated_ids=(), skipped=True,
        reason="below threshold", backup_path=None,
    )
    calls = []

    def fake_evict(*, force=False):
        calls.append(force)
        return result

    monkeypatch.setattr(core, "evict", fake_evict)
    _receive(gateway, _event(text="/evict"))
    assert calls == [True]
    assert _replies(ws) == [format_evict(result)]


@pytest.mark.parametrize("command", ["/exit", "/quit"])
def test_admin_exit_notifies_then_stops_in_background(make_core, attach, monkeypatch, command):
    core = make_core()
    sleep = RecordingSleep()
    gateway, ws, _ = attach(core, sleep=sleep)
    stops = []
    stopped = threading.Event()

    def fake_stop():
        stops.append(threading.current_thread().name)
        gateway._stopped = True
        gateway._stop_event.set()
        stopped.set()

    monkeypatch.setattr(gateway, "stop", fake_stop)
    send = ws.send
    observed_stops = []

    def record_send(payload):
        if json.loads(payload)["params"]["message"] == "QQ 网关已停止":
            observed_stops.append(len(stops))
        send(payload)

    monkeypatch.setattr(ws, "send", record_send)
    _receive(gateway, _event(text=command))
    assert _replies(ws) == ["QQ 网关已停止"]
    assert observed_stops == [0]
    assert stopped.wait(5)
    assert stops == ["qq-exit"]
    assert sleep.calls == [0.5]
    assert _wait_for(gateway.run) == 0


def test_admin_exit_thread_error_is_isolated(make_core, attach, monkeypatch):
    core = make_core()
    sleep = RecordingSleep()
    gateway, ws, _ = attach(core, sleep=sleep)
    failure_logged = threading.Event()

    def failing_stop():
        raise RuntimeError("stop failed")

    def record_exception(message):
        if message == "delayed QQ gateway stop failed":
            failure_logged.set()

    monkeypatch.setattr(gateway, "stop", failing_stop)
    monkeypatch.setattr("app.adapters.qq_gateway.logger.exception", record_exception)
    _receive(gateway, _event(text="/exit"))
    assert failure_logged.wait(5)
    assert sleep.calls == [0.5]
    _receive(gateway, _event(text="/stats"))
    assert "window_tokens:" in _replies(ws)[-1]


@pytest.mark.parametrize("command", ["/evict", "/exit"])
def test_non_admin_evict_exit_is_normal_chat(make_core, attach, monkeypatch, command):
    core = make_core(admin=(1,), allow_group_ids=(99,))
    gateway, ws, _ = attach(core)
    evict_calls, stop_calls = [], []
    monkeypatch.setattr(core, "evict", lambda **kwargs: evict_calls.append(kwargs))
    monkeypatch.setattr(gateway, "stop", lambda: stop_calls.append(True))
    _receive(gateway, _event(user_id=2, text=command, message_type="group", group_id=99))
    _wait_for(gateway.coordinator.barrier)
    assert [item.text for item in core.history() if item.role == "user"] == [command]
    assert _replies(ws) == ["ok"]
    assert evict_calls == []
    assert stop_calls == []


def test_admin_exit_notifies_group_when_from_group(make_core, attach, monkeypatch):
    core = make_core(allow_group_ids=(99,))
    gateway, ws, _ = attach(core)
    stopped = threading.Event()
    monkeypatch.setattr(gateway, "stop", stopped.set)
    _receive(gateway, _event(user_id=1, text="/exit", message_type="group", group_id=99))
    assert stopped.wait(5)
    assert len(_actions(ws)) == 1
    assert _actions(ws)[0]["action"] == "send_group_msg"
    assert _actions(ws)[0]["params"] == {"group_id": 99, "message": "QQ 网关已停止"}


def test_admin_evict_core_error_keeps_process_alive(make_core, attach, monkeypatch, caplog):
    core = make_core()
    gateway, ws, _ = attach(core)

    def fail_evict(*, force=False):
        raise CoreError("secret diagnostic")

    monkeypatch.setattr(core, "evict", fail_evict)
    _receive(gateway, _event(text="/evict"))
    assert _replies(ws) == ["刚才出了点问题，稍后再试"]
    assert "secret diagnostic" in caplog.text
    _receive(gateway, _event(text="/stats"))
    assert "window_tokens:" in _replies(ws)[-1]


@pytest.mark.parametrize(("options", "event"), [
    ({"admin": ()}, _event(2, "/stats")),
    ({"allow_group_ids": (99,)}, _event(2, "/stats", message_type="group", group_id=99)),
])
def test_non_admin_command_is_normal_chat(make_core, attach, options, event):
    core = make_core(**options)
    gateway, ws, _ = attach(core)
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    assert [item.text for item in core.history() if item.role == "user"] == ["/stats"]
    assert _replies(ws) == ["ok"]


def test_command_formats_and_history_cap(make_core, attach, monkeypatch):
    core = make_core()
    gateway, ws, _ = attach(core)
    evict_calls = []
    monkeypatch.setattr(core, "evict", lambda **kwargs: evict_calls.append(kwargs))
    core.ingest_user("history sample")
    limits = []
    history = core.history

    def record_history(limit):
        limits.append(limit)
        return history(limit)

    monkeypatch.setattr(core, "history", record_history)
    cases = {
        "/search": "用法：/search <关键词>",
        "/search 关键词": "未召回记忆",
        "/history nope": "用法：/history [正整数]，默认 20",
        "/history 0": "用法：/history [正整数]，默认 20",
        "/history 5": "history sample",
        "/history 1000": "history sample",
        "/history": "history sample",
        "/prompt": "system_instruction:",
        "/unknown args": "未知命令：/unknown",
        "/reset": "未知命令：/reset",
        "/stop": "未知命令：/stop",
    }
    for command, expected in cases.items():
        _wait_for(lambda: _receive(gateway, _event(text=command)))
        assert expected in _replies(ws)[-1]
    assert limits == [5, 500, 20]
    assert core.client.calls == 0
    assert evict_calls == []
    assert gateway._stop_scheduled is False


def test_command_error_details_stay_in_logs(make_core, attach, monkeypatch, caplog):
    core = make_core(allow_group_ids=(99,))
    gateway, ws, _ = attach(core)

    def fail_stats():
        raise CoreError("private diagnostic")

    monkeypatch.setattr(core, "stats", fail_stats)
    _wait_for(lambda: _receive(gateway, _event(1, "/stats", message_type="group", group_id=99)))
    assert "private diagnostic" in caplog.text
    assert _replies(ws) == ["刚才出了点问题，稍后再试"]
    assert _actions(ws)[0]["params"]["group_id"] == 99


def test_error_isolated_and_next_turn_works(make_core, attach):
    class FailingOnceClient(FakeClient):
        failed = False

        def chat(self, **kwargs):
            if not self.failed:
                self.failed = True
                raise RuntimeError("boom")
            return super().chat(**kwargs)

    core = make_core()
    core.client = FailingOnceClient(("next",))
    gateway, ws, _ = attach(core)
    _receive(gateway, _event(text="first"))
    _wait_for(gateway.coordinator.barrier)
    assert _replies(ws) == ["刚才出了点问题，稍后再试"]
    _receive(gateway, _event(text="second"))
    _wait_for(gateway.coordinator.barrier)
    assert _replies(ws) == ["刚才出了点问题，稍后再试", "next"]


def test_send_error_does_not_prevent_following_bubble(make_core, attach, monkeypatch):
    core = make_core(("first|||second",))
    gateway, ws, sleep = attach(core)
    send = ws.send

    def flaky_send(payload):
        if json.loads(payload)["params"]["message"] == "first":
            raise OSError("send failed")
        send(payload)

    monkeypatch.setattr(ws, "send", flaky_send)
    _receive(gateway, _event())
    _wait_for(gateway.coordinator.barrier)
    assert _replies(ws) == ["second"]
    assert len(sleep.calls) == 1


@pytest.mark.parametrize("next_user", [1, 2])
def test_message_queued_during_reply_keeps_its_destination(make_core, attach, monkeypatch, next_user):
    core = make_core(("first|||second", "next"), admin=())
    sending, release, intake = threading.Event(), threading.Event(), threading.Event()

    def pause(delay):
        sending.set()
        assert release.wait(5)

    gateway, ws, _ = attach(core, sleep=pause)
    barrier, submit = gateway.coordinator.barrier, gateway.coordinator.submit

    def record_intake(text, media, media_note=""):
        submit(text, media, media_note=media_note)
        intake.set()

    def record_switch():
        intake.set()
        barrier()

    _receive(gateway, _event(text="start"))
    gateway.coordinator.flush()
    try:
        assert sending.wait(5)
        monkeypatch.setattr(gateway.coordinator, "submit", record_intake)
        monkeypatch.setattr(gateway.coordinator, "barrier", record_switch)
        later = _background(lambda: _receive(gateway, _event(next_user, "later")))
        assert intake.wait(5)
    finally:
        release.set()
    later.result(timeout=5)
    _wait_for(barrier)
    assert [(action["params"]["user_id"], action["params"]["message"]) for action in _actions(ws)] == [
        (1, "first"), (1, "second"), (next_user, "next"),
    ]


def test_media_download_writes_relative_ref(make_core, attach, tmp_path):
    # Closed state (media.enabled=false): the legacy URL-extension path and ref shape are kept
    # byte-for-byte; no library is built and no index is written.
    content = b"\xff\xd8\xff\xe0fake"
    downloads = []

    def download(url):
        downloads.append(url)
        return content

    core = make_core()
    assert core.config.media.enabled is False
    gateway, _, _ = attach(core, downloader=download)
    assert gateway.media_library is None
    url = "https://example.invalid/a.jpg?query=unused"
    event = _event(text="部分一")
    event["message"].extend([
        {"type": "image", "data": {"url": url}},
        {"type": "face", "data": {"id": "4"}},  # Closed state still ignores faces.
        {"type": "text", "data": {"text": "部分二"}},
    ])
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    assert downloads == [url]
    user = core.history()[0]
    assert user.text == "部分一部分二"
    (path,) = user.media_refs
    prefix = hashlib.sha256(content).hexdigest()[:12]
    assert re.fullmatch(rf"profiles/media/\d{{4}}-\d{{2}}-\d{{2}}/{prefix}\.jpg", path)
    assert "data:" not in path and "base64," not in path
    assert (tmp_path / Path(path)).read_bytes() == content
    assert not (tmp_path / "profiles" / "media" / "index.jsonl").exists()

    _receive(gateway, dict(_event(), message=[{"type": "face", "data": {"id": "4"}}]))
    _wait_for(gateway.coordinator.barrier)
    assert downloads == [url]
    assert core.client.calls == 1
    assert core.history()[0] == user
    assert len(core.history()) == 2


def _png_bytes():
    # A structurally valid PNG (IHDR/IDAT/IEND with CRCs); the library rejects truncated data.
    import struct
    import zlib

    def chunk(tag, payload):
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload))

    header = struct.pack(">IIBBBBB", 3, 2, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(bytes(20))) + chunk(b"IEND", b""))


@pytest.mark.parametrize(("media_input", "model_input"), [
    (("image", "audio"), ()),
    (("image", "audio"), ("audio",)),
    (("audio",), ("image", "audio")),
], ids=["text-only-model", "audio-only-model", "audio-only-media"])
def test_undeclared_images_and_faces_leave_no_trace(
    make_core, attach, tmp_path, monkeypatch, caplog, media_input, model_input,
):
    core = make_core()
    cfg = core.config
    core.config = replace(
        cfg, media=replace(cfg.media, enabled=True, inbound_enabled=True, input=media_input),
        models=replace(cfg.models, main_chat_input=model_input),
    )
    library = _build_library(tmp_path)
    monkeypatch.setattr(library, "import_bytes", _unexpected)
    gateway, ws, _ = attach(core, downloader=_unexpected, media_library=library)
    submit = Mock(wraps=gateway.coordinator.submit)
    monkeypatch.setattr(gateway.coordinator, "submit", submit)
    image = {"type": "image", "data": {"url": "https://example.invalid/photo.png"}}
    face = {"type": "face", "data": {"id": "4"}}
    caplog.set_level(logging.DEBUG, logger="app.adapters.qq_gateway")
    caplog.clear()
    for segment in (image, face):
        _receive(gateway, dict(_event(), message=[segment]))
    submit.assert_not_called()
    assert core.history() == [] and core.client.calls == 0 and not ws.sent

    event = _event(text="只留文字")
    # Even a missing URL must be filtered before the gateway logs a diagnostic.
    event["message"].extend([image, face, {"type": "image", "data": {}}])
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    submit.assert_called_once_with("只留文字", None, media_note="")
    user = core.history()[0]
    assert user.text == "只留文字" and user.media_refs == ()
    assert _replies(ws) == ["ok"]
    assert not (tmp_path / "profiles" / "media").exists()
    assert not [r for r in caplog.records if r.name == "app.adapters.qq_gateway"]


@pytest.mark.parametrize("extra_bytes", [0, 1], ids=["at-limit", "over-limit"])
def test_default_image_download_is_bounded(make_core, attach, monkeypatch, caplog, extra_bytes):
    content = _png_bytes()
    limit = len(content)
    core = make_core()
    cfg = _enable_media(core)
    core.config = replace(cfg, media=replace(cfg.media, max_image_bytes=limit))
    core.client = FakeClient(("ok",), capabilities={MEDIA_IN_IMAGE})
    reads = []

    class Response(io.BytesIO):
        def read(self, size=-1):
            reads.append(size)
            return super().read(size)

    response = Response(content + b"x" * extra_bytes)
    monkeypatch.setattr("urllib.request.urlopen", Mock(return_value=response))
    gateway, ws, _ = attach(core, downloader=None)
    event = _event(text="看图")
    event["message"].append({"type": "image", "data": {"url": "https://example.invalid/x.png"}})
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)

    assert reads and all(0 < size <= limit + 1 for size in reads)
    user = core.history()[0]
    assert user.text == "看图" and _replies(ws) == ["ok"]
    if extra_bytes:
        assert user.media_refs == ()
        assert not gateway.media_library.root.exists()
        assert "failed to save QQ image" in caplog.text
    else:
        (path,) = user.media_refs
        assert gateway.media_library.read_bytes(path) == content
        (rich_call,) = core.client.rich_calls
        assert rich_call[2] == ({"kind": "image", "data": content, "mime": "image/png"},)


def test_media_enabled_imports_into_library_with_sanitized_index(make_core, attach, tmp_path):
    # Enabled state: QQ bytes go through MediaLibrary (sniff + sha256 dedupe + append-only index)
    # regardless of the URL extension; the ref is the canonical record.path and the index never
    # carries the URL, rkey, or Base64.
    content = _png_bytes()
    downloads = []

    def download(url):
        downloads.append(url)
        return content

    core = make_core(("ok", "ok"))
    core.config = _enable_media(core)
    library = _build_library(tmp_path)
    gateway, ws, _ = attach(core, downloader=download, media_library=library)
    assert gateway.media_library is library
    url = "https://example.invalid/a.jpg?rkey=SECRET-RKEY&term=2"
    event = _event(text="看图")
    event["message"].append({"type": "image", "data": {"url": url}})
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    assert downloads == [url]
    (path,) = core.history()[0].media_refs
    digest = hashlib.sha256(content).hexdigest()
    # The library clock is the test clock, so the date folder is deterministic.
    day = datetime.fromtimestamp(_clock(), timezone.utc).date().isoformat()
    assert path == f"media/{day}/{digest}.png"
    assert (tmp_path / "profiles" / path).read_bytes() == content
    indexed = library.lookup_many([path])
    assert set(indexed) == {path}
    assert (indexed[path].path, indexed[path].sha256, indexed[path].mime) == (path, digest, "image/png")
    assert (indexed[path].source, indexed[path].ts) == ("qq", _clock())
    rechecked = library.read(path)
    assert (rechecked.path, rechecked.sha256, rechecked.mime) == (path, digest, "image/png")
    assert (rechecked.source, rechecked.ts) == ("local", 0)
    assert library.read_bytes(path) == content
    index = (tmp_path / "profiles" / "media" / "index.jsonl").read_bytes()
    (record,) = [json.loads(line) for line in index.decode("utf-8").splitlines()]
    assert record["source"] == "qq" and record["sha256"] == digest and record["mime"] == "image/png"
    for token in ("http", "rkey", "SECRET", "base64", "data:", ".jpg"):
        assert token not in index.decode("utf-8")
    assert _replies(ws) == ["ok"]

    # The same bytes again: dedupe keeps one file and one index line, the ref is identical.
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    assert core.history()[2].media_refs == (path,)
    assert downloads == [url, url]
    assert _replies(ws) == ["ok", "ok"]
    assert (tmp_path / "profiles" / "media" / "index.jsonl").read_bytes() == index
    assert list(library.root.rglob("*.png")) == [tmp_path / "profiles" / path]
    assert not list((tmp_path / "profiles" / "media").rglob("*.jpg"))


def test_media_enabled_without_injected_library_builds_one_from_config(make_core, attach, tmp_path):
    core = make_core()
    core.config = _enable_media(core)
    assert core.media_library is None
    core.client = FakeClient(("ok",), capabilities={MEDIA_IN_IMAGE})
    content = _png_bytes()
    gateway, _, _ = attach(core, downloader=lambda _: content)
    assert isinstance(gateway.media_library, MediaLibrary)
    assert gateway.media_library.memory_dir == Path(tmp_path / "profiles")
    event = _event(text="hi")
    event["message"].append({"type": "image", "data": {"url": "https://example.invalid/x"}})
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    (path,) = core.history()[0].media_refs
    assert path.startswith("media/") and path.endswith(".png")
    assert (tmp_path / "profiles" / "media" / "index.jsonl").exists()
    (rich_call,) = core.client.rich_calls
    assert rich_call[2] == ({"kind": "image", "data": content, "mime": "image/png"},)


def test_media_enabled_prefers_library_exposed_by_core(make_core, attach, tmp_path):
    core = make_core()
    core.config = _enable_media(core)
    exposed = _build_library(tmp_path / "elsewhere")
    core._media_library = exposed
    gateway, _, _ = attach(core)
    assert gateway.media_library is exposed


@pytest.mark.parametrize("media_enabled", [False, True])
def test_media_failure_or_missing_url_does_not_block_text(make_core, attach, caplog, media_enabled):
    downloads = []

    def fail(url):
        downloads.append(url)
        raise OSError(f"private diagnostic: {url} data:image/png;base64,AAAA")

    core = make_core()
    if media_enabled:
        core.config = _enable_media(core)
    gateway, ws, _ = attach(core, downloader=fail)
    url = "https://example.invalid/image?rkey=SECRET-RKEY"
    event = _event(text="caption")
    event["message"].extend([
        {"type": "image", "data": {"file": "data:image/png;base64,BBBB"}},
        {"type": "image", "data": {"url": url}},
    ])
    with caplog.at_level(logging.INFO, logger="app.adapters.qq_gateway"):
        _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    assert downloads == [url]
    assert core.history()[0].text == "caption"
    assert core.history()[0].media_refs == ()
    assert _replies(ws) == ["ok"]
    assert "QQ image has no URL" in caplog.text
    assert "failed to save QQ image" in caplog.text
    for token in (url, "rkey", "SECRET-RKEY", "base64", "private diagnostic", "caption"):
        assert token not in caplog.text


def _wav_bytes():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(160))
    return buffer.getvalue()


@pytest.mark.parametrize(
    "content", [b"not-an-image", b"\x89PNG\xff\xffbroken", _wav_bytes()],
    ids=["unknown", "truncated", "valid-audio"],
)
def test_media_enabled_invalid_bytes_are_dropped_without_blocking_text(make_core, attach, tmp_path, content):
    # The image entry point rejects audio even when the library would accept it. Unknown and
    # invalid image payloads are also dropped; none of them should produce a file or index.
    core = make_core()
    core.config = _enable_media(core)
    library = _build_library(tmp_path)
    gateway, ws, _ = attach(core, downloader=lambda _: content, media_library=library)
    event = _event(text="caption")
    event["message"].append({"type": "image", "data": {"url": "https://example.invalid/x.png"}})
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    assert core.history()[0].text == "caption"
    assert core.history()[0].media_refs == ()
    assert _replies(ws) == ["ok"]
    assert not library.index_path.exists()
    assert not list((tmp_path / "profiles" / "media").rglob("*"))


def test_media_only_is_accepted_and_encoded_text_is_dropped(make_core, attach):
    core = make_core()
    gateway, ws, _ = attach(core, downloader=lambda _: b"\x89PNGfake")
    event = _event(text="data:image/png;base64,AAAA")
    event["message"].append({"type": "image", "data": {"url": "https://example.invalid/img"}})
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    assert core.history()[0].text == ""
    assert core.history()[0].media_refs[0].endswith(".png")
    assert _replies(ws) == ["ok"]


def test_media_enabled_ref_with_encoded_payload_is_rejected(make_core, attach, tmp_path, monkeypatch):
    # The ref filter is kept in the enabled state too: a ref that smuggles Base64 never reaches
    # the coordinator, even if a (hostile) library returned one.
    core = make_core()
    core.config = _enable_media(core)
    library = _build_library(tmp_path)
    gateway, ws, _ = attach(core, downloader=lambda _: _png_bytes(), media_library=library)
    monkeypatch.setattr(
        library, "import_bytes",
        lambda data, source: SimpleNamespace(path="media/2026-01-01/data:image/png;base64,AAAA.png"),
    )
    event = _event(text="caption")
    event["message"].append({"type": "image", "data": {"url": "https://example.invalid/x"}})
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    assert core.history()[0].text == "caption"
    assert core.history()[0].media_refs == ()
    assert _replies(ws) == ["ok"]


@pytest.mark.parametrize(("text", "expected"), [("你好", f"你好{QQ_FACE_PLACEHOLDER}"), ("", QQ_FACE_PLACEHOLDER)])
def test_face_segments_become_text_placeholder(make_core, attach, text, expected):
    # A QQ face is a system emoticon ID, never an image: no download, no media ref, no invented
    # semantics; the shared placeholder is appended to this turn's user text (also face-only).
    core = make_core()
    core.config = _enable_media(core)
    gateway, ws, _ = attach(core)
    event = _event(text=text)
    event["message"].extend([
        {"type": "face", "data": {"id": "14"}},
        {"type": "face", "data": {}},
        {"type": "face", "data": "not-a-dict"},
        {"type": "face"},
    ])
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    user = core.history()[0]
    assert user.text == expected
    assert user.media_refs == ()
    assert _replies(ws) == ["ok"]


def test_face_segments_are_text_even_when_media_is_enabled(make_core, attach, tmp_path):
    core = make_core()
    core.config = _enable_media(core)
    library = _build_library(tmp_path)
    gateway, ws, _ = attach(core, downloader=_unexpected, media_library=library)
    event = _event(text="")
    event["message"].insert(0, {"type": "face", "data": {"id": "5"}})
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    assert core.history()[0].text == QQ_FACE_PLACEHOLDER
    assert core.history()[0].media_refs == ()
    assert not core.client.rich_calls and core.client.calls == 1
    assert not library.index_path.exists()
    assert _replies(ws) == ["ok"]


def test_face_and_image_segments_coexist_in_one_turn(make_core, attach, tmp_path):
    core = make_core()
    core.config = _enable_media(core)
    gateway, ws, _ = attach(core, downloader=lambda _: _png_bytes())
    event = _event(text="前")
    event["message"].extend([
        {"type": "face", "data": {"id": "4"}},
        {"type": "image", "data": {"url": "https://example.invalid/pic"}},
        {"type": "text", "data": {"text": "后"}},
    ])
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    user = core.history()[0]
    assert user.text == f"前后{QQ_FACE_PLACEHOLDER}"
    assert len(user.media_refs) == 1 and user.media_refs[0].startswith("media/")
    assert _replies(ws) == ["ok"]


def test_media_enabled_keeps_legacy_unindexed_refs_readable(make_core, attach, tmp_path):
    # The coordinator normalizes old QQ refs with a custom memory directory prefix; the library
    # itself only needs the relative path and should never backfill the index during a read.
    content = _png_bytes()
    core = make_core()
    core.config = _enable_media(core)
    core.client = FakeClient(("old read", "ok"), capabilities={MEDIA_IN_IMAGE})
    digest = hashlib.sha256(content).hexdigest()
    legacy_rel = f"media/2025-01-01/{digest[:12]}.png"
    legacy_ref = f"profiles/{legacy_rel}"
    (tmp_path / legacy_ref).parent.mkdir(parents=True)
    (tmp_path / legacy_ref).write_bytes(content)
    core.raw_log.append("user", "earlier", [legacy_ref])
    original_log = core.raw_log.path.read_bytes()
    library = _build_library(tmp_path)
    assert not library.index_path.exists()
    assert library.read_bytes(legacy_rel) == content
    assert library.lookup_many([legacy_rel]) == {}  # not indexed: simply absent
    gateway, ws, _ = attach(core, downloader=lambda _: content, media_library=library)

    # Submit an old ref as live input through the coordinator (without writing any index entry).
    gateway._routing_target = ("private", 1)
    gateway.coordinator.submit("read legacy", [legacy_ref])
    _wait_for(gateway.coordinator.barrier)
    expected_media = ({"kind": "image", "data": content, "mime": "image/png"},)
    assert [call[2] for call in core.client.rich_calls] == [expected_media]
    assert not library.index_path.exists()

    event = _event(text="next")
    event["message"].append({"type": "image", "data": {"url": "https://example.invalid/next.jpg"}})
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    users = [m for m in core.history() if m.role == "user"]
    assert [m.text for m in users] == ["earlier", "read legacy", "next"]
    assert core.raw_log.path.read_bytes().startswith(original_log)
    assert users[0].media_refs == users[1].media_refs == (legacy_ref,)
    day = datetime.fromtimestamp(_clock(), timezone.utc).date().isoformat()
    assert users[2].media_refs == (f"media/{day}/{digest}.png",)
    assert _replies(ws) == ["old read", "ok"]
    (indexed,) = library.index_path.read_text(encoding="utf-8").splitlines()
    assert json.loads(indexed)["path"] == users[2].media_refs[0]
    assert [call[2] for call in core.client.rich_calls] == [expected_media, expected_media]
    history = core.client.rich_calls[-1][1]
    assert [entry["text"].partition("] ")[2] for entry in history if entry["role"] == "user"] == [
        f"earlier {HISTORY_MEDIA_PLACEHOLDER}", f"read legacy {HISTORY_MEDIA_PLACEHOLDER}",
    ]


def test_ignored_events_and_heartbeat(make_core, attach):
    core = make_core()
    gateway, ws, _ = attach(core)
    before = gateway.last_heartbeat
    for post_type in ("message_sent", "notice", "request", "meta_event"):
        event = _event()
        event.update(post_type=post_type, meta_event_type="heartbeat")
        _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    assert before is None and gateway.last_heartbeat is not None
    assert core.history() == []
    assert ws.sent == []


def test_invalid_frames_are_ignored_and_string_messages_are_not_parsed(make_core, attach):
    core = make_core()
    gateway, ws, _ = attach(core)
    gateway.handle_event("not json")
    gateway.handle_event("[]")
    for event in (_event(True), _event(1.5), _event(message_type=[]), _event(message_type="group"), _event(text=" ")):
        _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)
    assert core.history() == []
    assert ws.sent == []
    _receive(gateway, dict(_event(), message="[CQ:image,file=x] hi"))
    _wait_for(gateway.coordinator.barrier)
    assert core.history()[0].text == "[CQ:image,file=x] hi"


def test_reconnect_after_factory_failure_and_peer_disconnect(make_core, attach, monkeypatch):
    replied = threading.Event()
    disconnected = FakeWS([ConnectionClosedError(None, None)])
    healthy = FakeWS([json.dumps(_event())])
    send = healthy.send

    def record_reply(payload):
        send(payload)
        replied.set()

    monkeypatch.setattr(healthy, "send", record_reply)
    attempts = []

    def factory():
        attempts.append(True)
        if len(attempts) in (1, 3):
            raise ConnectionClosedError(None, None)
        return disconnected if len(attempts) == 2 else healthy

    gateway, _, sleep = attach(make_core(), ws_factory=factory)
    run = _background(gateway.run)
    assert replied.wait(5)
    _wait_for(gateway.stop)
    assert run.result(timeout=5) == 0
    assert _wait_for(gateway.run) == 0
    assert len(attempts) == 4
    assert disconnected.closed and healthy.closed
    assert _replies(healthy) == ["ok"]
    assert sleep.calls == [1.0, 1.0]


def test_reconnect_backoff_is_capped(make_core, attach):
    sleep = RecordingSleep()

    def factory():
        raise OSError("offline")

    def stop_after_seven(delay):
        sleep(delay)
        if len(sleep.calls) == 7:
            gateway.stop()

    gateway, _, _ = attach(make_core(), sleep=stop_after_seven, ws_factory=factory)
    assert _wait_for(gateway.run) == 0
    assert sleep.calls == [1, 2, 4, 8, 16, 32, 60]


@pytest.mark.parametrize("status", [401, 403])
def test_auth_rejection_does_not_retry(make_core, attach, status):
    def factory():
        raise InvalidStatus(SimpleNamespace(status_code=status))

    gateway, _, sleep = attach(make_core(), ws_factory=factory)
    assert _wait_for(gateway.run) == 2
    assert sleep.calls == []


@pytest.mark.parametrize("token", ["", "test-token"])
def test_default_factory_builds_handshake_without_network(make_core, attach, monkeypatch, token):
    attempts = []

    def fake_connect(uri, **kwargs):
        attempts.append((uri, kwargs))
        raise InvalidStatus(SimpleNamespace(status_code=403))

    monkeypatch.setattr("websockets.sync.client.connect", fake_connect)
    core = make_core(onebot_access_token=token)
    gateway, _, sleep = attach(core, ws_factory=None)
    assert _wait_for(gateway.run) == 2
    headers = {"Authorization": f"Bearer {token}"} if token else None
    assert attempts == [(core.config.qq.onebot_ws_url, {"additional_headers": headers, "max_size": None})]
    assert sleep.calls == []


@pytest.fixture
def configure_qq_entry(tmp_path, example_yaml_path, monkeypatch):
    def configure(*, enabled=False):
        raw = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
        raw["paths"] = {
            "memory_dir": str(tmp_path / "profiles"),
            "db_path": str(tmp_path / "episodic.db"),
        }
        if enabled:
            raw["qq"]["enabled"] = True
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(qq_bot, "load_config", lambda p: load_config(p, repo_root=tmp_path))
        return load_config(path, repo_root=tmp_path)

    return configure


def test_main_returns_zero_when_disabled(configure_qq_entry, monkeypatch, capsys):
    configure_qq_entry()
    monkeypatch.setattr(qq_bot, "build_core", lambda: pytest.fail("build_core must not run when disabled"))
    monkeypatch.setattr(qq_bot, "QQGateway", lambda *a, **k: pytest.fail("QQGateway must not be constructed when disabled"))

    assert qq_bot.main() == 0
    out, err = capsys.readouterr()
    assert "QQ 网关未启用" in out
    assert err == ""


@pytest.mark.parametrize("interrupted", [False, True], ids=["run-code", "ctrl-c"])
def test_main_wires_gateway_and_returns_run_code(configure_qq_entry, monkeypatch, interrupted):
    cfg = configure_qq_entry(enabled=True)
    calls = []

    @contextmanager
    def store():
        calls.append("enter store")
        try:
            yield
        finally:
            calls.append("exit store")

    core = SimpleNamespace(store=store(), config=cfg)

    def configure_logging(logging_cfg):
        assert logging_cfg is cfg.logging
        calls.append("configure logging")

    class FakeGateway:
        def __init__(self, actual_core, actual_cfg):
            assert actual_core is core
            assert actual_cfg is cfg
            calls.append("construct gateway")

        def run(self):
            calls.append("run")
            if interrupted:
                raise KeyboardInterrupt
            return 7

        def stop(self):
            calls.append("stop")

    monkeypatch.setattr(qq_bot, "build_core", lambda: core)
    monkeypatch.setattr(qq_bot, "_configure_logging", configure_logging)
    monkeypatch.setattr(qq_bot, "QQGateway", FakeGateway)

    assert qq_bot.main() == (0 if interrupted else 7)
    expected = ["enter store", "configure logging", "construct gateway", "run"]
    if interrupted:
        expected.append("stop")
    assert calls == [*expected, "exit store"]


@pytest.mark.parametrize("error", [CoreError, ConfigError, OSError])
def test_main_reports_startup_failure(configure_qq_entry, monkeypatch, capsys, error):
    configure_qq_entry(enabled=True)

    def fail():
        raise error("db locked")

    monkeypatch.setattr(qq_bot, "build_core", fail)
    assert qq_bot.main() == 1
    assert "启动失败：db locked" in capsys.readouterr().err


def test_qq_bot_module_has_no_print_and_entrypoint_guard(repo_root):
    source = (repo_root / "app" / "qq_bot.py").read_text(encoding="utf-8")
    assert "print(" not in source
    assert "raise SystemExit(main())" in source
    assert "if not __package__:" in source


def test_module_and_script_launch_import_same_main(tmp_path, repo_root):
    if (repo_root / "config.yaml").exists() or (repo_root / "config.yaml").is_symlink():
        # Outside the sandbox, use a config-free copy rather than the user's config.
        shutil.copytree(repo_root / "app", tmp_path / "app", ignore=shutil.ignore_patterns("__pycache__"))
        for marker in ("ARCHITECTURE.md", "config.example.yaml"):
            (tmp_path / marker).touch()
        repo_root = tmp_path

    for args in (["-m", "app.qq_bot"], ["app/qq_bot.py"]):
        result = subprocess.run(
            [sys.executable, *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            timeout=60,
        )
        assert result.returncode == 1, result.stderr
        assert "启动失败：" in result.stderr
        assert "cannot load config.yaml" in result.stderr


def test_mod_hooks_are_none_for_legacy_core(make_core, attach):
    core = make_core()
    gateway, _, _ = attach(core)
    assert gateway.coordinator._gate is None
    assert gateway.coordinator._inject is None
    assert gateway.coordinator._host is None
    assert gateway.coordinator._lifecycle is None


def test_qq_gate_defers_and_replays_without_duplicate_log_rows(make_core, attach):
    core = make_core()
    allowed = [False]
    core.gate = lambda turn: allowed[0]
    gateway, ws, _ = attach(core)
    _receive(gateway, _event(text="你好"))
    _wait_for(gateway.coordinator.barrier)
    assert [message.role for message in core.history()] == ["user"]
    assert core.client.calls == 0
    assert ws.sent == []
    assert core.store.get_state("pending_inbox") == "1"

    allowed[0] = True
    _receive(gateway, _event(text="继续"))
    _wait_for(gateway.coordinator.barrier)
    assert [message.msg_id for message in core.history()] == [1, 2, 3]
    assert _replies(ws) == ["ok"]
    assert core.client.calls == 1

    _receive(gateway, _event(text="/stats"))
    assert "window_tokens:" in _replies(ws)[-1]


@pytest.fixture
def make_independent_core(tmp_path, example_yaml_path):
    # The existing factory always creates profiles/ and a DB under its tmp_path.
    independent_path = tmp_path / "independent"
    independent_path.mkdir()
    with contextmanager(make_core.__wrapped__)(independent_path, example_yaml_path) as build:
        yield build


def test_qq_inject_is_user_prompt_only(make_core, make_independent_core, attach):
    core = make_core(("ok", "ok"))
    core.inject = lambda turn: ("mod & <hint>",)
    gateway, _, _ = attach(core)
    _receive(gateway, _event(text="你好"))
    _wait_for(gateway.coordinator.barrier)
    system, _, user_text = core.client.call_log[0]
    assert user_text.endswith("<injected_blocks>\nmod &amp; &lt;hint&gt;\n</injected_blocks>\n你好")
    assert system == core.context_builder.system_instruction

    core = make_independent_core(("ok",))
    core.inject = lambda turn: ()
    gateway, ws, _ = attach(core)
    _receive(gateway, _event(text="没有注入"))
    _wait_for(gateway.coordinator.barrier)
    assert "injected_blocks" not in core.client.call_log[-1][2]
    assert _replies(ws) == ["ok"]


def test_qq_lifecycle_receives_turn_info(make_core, attach):
    core = make_core()
    events = []
    core.lifecycle = lambda name, args: events.append((name, args))
    gateway, _, _ = attach(core)
    _receive(gateway, _event(text="你好"))
    _wait_for(gateway.coordinator.barrier)
    assert [item[0] for item in events] == ["on_turn_start", "on_turn_end"]
    start = events[0][1][0]
    end_turn, reply = events[1][1]
    assert start.msg_ids == (1,)
    assert start.text == "你好"
    assert isinstance(start.now, int)
    assert end_turn == start
    assert reply == "ok"


def _records_app_session(caplog, message):
    return [
        record for record in caplog.records
        if record.name == "app.session" and record.levelno == logging.WARNING
        and record.getMessage() == message
    ]


def test_qq_mod_outbound_is_routed_and_media_is_rejected(
    make_core, make_independent_core, attach, monkeypatch, caplog,
):
    from app.mod_host import OutboundMessage

    class Host:
        def __init__(self):
            self.calls = 0

        def collect_outbound(self):
            self.calls += 1
            return (OutboundMessage("mod says"),) if self.calls == 1 else ()

    core = make_core(("ok", "ok"), debounce_window=10.0)
    core.mod_host = Host()
    gateway, ws, _ = attach(core)
    monkeypatch.setattr(core, "handle_turn", lambda *args, **kwargs: pytest.fail("direct handle_turn"))
    submit = Mock(wraps=gateway.coordinator.submit)
    monkeypatch.setattr(gateway.coordinator, "submit", submit)
    _receive(gateway, _event(text="trigger"))
    gateway.coordinator.flush()
    _wait_for(gateway.coordinator.barrier)
    _receive(gateway, _event(text="second"))
    _wait_for(gateway.coordinator.barrier)
    assert _replies(ws) == ["mod says", "ok", "ok"]
    assert [(message.role, message.text) for message in core.history()] == [
        ("user", "trigger"), ("assistant", "mod says"), ("assistant", "ok"),
        ("user", "second"), ("assistant", "ok"),
    ]
    # The outbound assistant row is delivered before the ordinary reply and never re-enters
    # submit as a forged user input. It is also absent from the first turn's question.
    assert [call.args[0] for call in submit.call_args_list] == ["trigger", "second"]
    assert core.client.call_log[0][2].endswith("\ntrigger")
    assert "mod says" not in core.client.call_log[0][2]

    class MediaHost:
        def collect_outbound(self):
            return (OutboundMessage("x", media=("p.png",)),)

    media_core = make_independent_core(("ok",), debounce_window=10.0)
    media_core.mod_host = MediaHost()
    media_gateway, media_ws, _ = attach(media_core)
    with caplog.at_level(logging.WARNING, logger="app.session"):
        _receive(media_gateway, _event(text="next"))
        _wait_for(media_gateway.coordinator.barrier)
    assert len(_records_app_session(caplog, "Outbound message rejected")) == 1
    assert [m.text for m in media_core.history() if m.role == "user"] == ["next"]
    assert _replies(media_ws) == ["ok"]


def test_media_inbound_disabled_keeps_legacy_path_and_ignores_records(make_core, attach, tmp_path):
    # Inbound switch off (outbound still on): QQ media is no longer imported into the library —
    # images fall back to the legacy URL-extension path, voice and face segments are ignored.
    content = _png_bytes()
    downloads = []

    def download(url):
        downloads.append(url)
        return content

    core = make_core()
    cfg = _enable_media(core)
    core.config = replace(cfg, media=replace(cfg.media, inbound_enabled=False))
    library = _build_library(tmp_path)
    gateway, ws, _ = attach(core, downloader=download, media_library=library)
    event = _event(text="hi")
    event["message"].extend([
        {"type": "image", "data": {"url": "https://example.invalid/x.png"}},
        {"type": "record", "data": {"url": "https://example.invalid/voice"}},
        {"type": "face", "data": {"id": 1}},
    ])
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)

    user = core.history()[0]
    assert user.text == "hi"  # No face placeholder while inbound media is off.
    assert downloads == ["https://example.invalid/x.png"]  # The voice segment is never downloaded.
    (path,) = user.media_refs
    assert path.startswith("profiles/media/") and path.endswith(".png")
    assert not library.index_path.exists()  # Nothing was imported into the library.
    assert not core.client.rich_calls  # The coordinator does not direct-read either.
    assert _replies(ws) == ["ok"]


def test_media_outbound_disabled_keeps_inbound_import_but_drops_segments(make_core, attach, tmp_path):
    # Outbound switch off (inbound still on): QQ images are still imported and read directly, but
    # the gateway resolves no outbound attachment segment and wires no dispatch callback.
    content = _png_bytes()
    core = make_core()
    cfg = _enable_media(core)
    core.config = replace(cfg, media=replace(cfg.media, outbound_enabled=False))
    core.client = FakeClient(("ok",), capabilities={MEDIA_IN_IMAGE})
    library = _build_library(tmp_path)
    gateway, ws, _ = attach(core, downloader=lambda _: content, media_library=library)
    event = _event(text="hi")
    event["message"].append({"type": "image", "data": {"url": "https://example.invalid/x"}})
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)

    (path,) = core.history()[0].media_refs
    assert path.startswith("media/") and path.endswith(".png")
    (rich_call,) = core.client.rich_calls
    assert rich_call[2] == ({"kind": "image", "data": content, "mime": "image/png"},)
    assert gateway._outbound_segments((path,)) == []
    assert gateway.coordinator._on_outbound_media is None
    assert _replies(ws) == ["ok"]


def test_media_default_direction_switches_keep_current_behaviour(make_core, attach, tmp_path):
    core = make_core()
    core.config = _enable_media(core)
    core.client = FakeClient(("ok",), capabilities={MEDIA_IN_IMAGE})
    content = _png_bytes()
    library = _build_library(tmp_path)
    gateway, ws, _ = attach(core, downloader=lambda _: content, media_library=library)
    assert core.config.media.inbound_enabled and core.config.media.outbound_enabled

    event = _event(text="hi")
    event["message"].append({"type": "image", "data": {"url": "https://example.invalid/x"}})
    _receive(gateway, event)
    _wait_for(gateway.coordinator.barrier)

    (path,) = core.history()[0].media_refs
    (rich_call,) = core.client.rich_calls
    assert rich_call[2] == ({"kind": "image", "data": content, "mime": "image/png"},)
    segments = gateway._outbound_segments((path,))
    assert [segment["type"] for segment in segments] == ["image"]
    assert gateway.coordinator._on_outbound_media is not None
    assert _replies(ws) == ["ok"]


def test_b6_on_reply_drops_meta_bubbles_before_sending(make_core, attach):
    core = make_core(replies=("unused",))
    gateway, ws, _sleep = attach(core)
    gateway._routing_target = ("private", 42)

    gateway._on_reply("正常气泡|||turn_context 内部核查|||第二个正常气泡")
    assert _replies(ws) == ["正常气泡", "第二个正常气泡"]


def test_b6_on_reply_sends_nothing_when_every_bubble_is_meta(make_core, attach, caplog):
    core = make_core(replies=("unused",))
    gateway, ws, _sleep = attach(core)
    gateway._routing_target = ("private", 42)

    gateway._on_reply("生成回复 草稿|||让我看看历史")
    assert ws.sent == []
    assert any(record.levelno >= logging.ERROR for record in caplog.records)
