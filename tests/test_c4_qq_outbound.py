"""C4' Stage 4：QQ 出站媒体段发送、降级纪律与关闭态零变更的离线契约。

范围（仅本 Stage）：宿主已校验并落盘的出站媒体如何真正送到终端侧。

* 正常路径：image → ``{"type": "image", ...}``、audio → ``{"type": "record", ...}``，
  ``data.file`` 为经网关自身 ``MediaLibrary`` 解析出的本地绝对路径；payload 与日志中
  绝不出现 Base64 / URL 凭据。
* 降级纪律：类型不支持 / 解析失败 / 超限 / 非 tuple 信封 / ``ws.send`` 抛错 → 恰好 1 条
  脱敏 WARNING（不带路径、原文、异常细节、不带 ``exc_info``），主链路与后续气泡不中断，
  且绝不吞异常伪装成功。
* 关闭态（``media.enabled=false`` / ``mod_host.enabled=false`` / 无注册后端 / 无 media_library）
  与基线逐字节一致：零额外 IO、零日志、零回调接线。

全部离线：``tmp_path`` + Fake WS + Fake 后端注册表，无真实网络 / 真实 LLM / 真实 embedding；
音频元数据走受控 PyAV 替身，绝不加载真实解码器。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import struct
import sys
import wave
import zlib
from contextlib import contextmanager
from dataclasses import replace
from fractions import Fraction
from types import SimpleNamespace

import pytest

from app.capabilities import MEDIA_OUT_IMAGE, MEDIA_OUT_TTS
from app.media_service import MediaService
from app.mod_host import OutboundMessage
from tests.test_qq_gateway import (  # noqa: F401  (fixtures are re-exported on purpose)
    _actions,
    _build_library,
    _enable_media,
    _event,
    _receive,
    _replies,
    _wait_for,
    attach,
    make_core,
)

_GATEWAY_LOGGER = "app.adapters.qq_gateway"
_SESSION_LOGGER = "app.session"


# --------------------------------------------------------------------------- 离线替身与样本


@pytest.fixture(autouse=True)
def _offline_av(monkeypatch):
    """音频时长元数据走受控 PyAV 替身：绝不打开真实解码器，也不触网。"""
    stream = SimpleNamespace(duration=1600, time_base=Fraction(1, 8000))

    @contextmanager
    def open_buffer(buffer, *, mode, format, options):
        assert mode == "r" and options == {"protocol_whitelist": "none"}
        yield SimpleNamespace(streams=SimpleNamespace(audio=[stream], video=[]), duration=1600)

    monkeypatch.setitem(sys.modules, "av", SimpleNamespace(open=open_buffer, time_base=1000000))


def _png():
    """结构合法的 2x2 RGB PNG（可过 app.media.inspect_media）。"""

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload))

    header = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(bytes(8))) + chunk(b"IEND", b""))


def _wav():
    """结构合法的单声道 8 kHz PCM WAV。"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setparams((1, 1, 8000, 0, "NONE", "not compressed"))
        handle.writeframes(bytes(1600))
    return buffer.getvalue()


class _Registry:
    """第 9 挂钩后端注册表的最小替身：只回答“有没有注册”，从不构造后端。"""

    def __init__(self, *names):
        self._names = frozenset(names)

    def get(self, name):
        return (lambda: None) if name in self._names else None


class _Host:
    """只暴露协调器真正读取的两个成员的出站宿主替身。"""

    def __init__(self, service, *groups):
        self.media_service = service
        self._groups = list(groups)
        self.polls = 0

    def collect_outbound(self):
        self.polls += 1
        return self._groups.pop(0) if self._groups else ()


def _enable_outbound(core):
    """打开媒体与 mod 宿主两个开关（关闭态对照用默认配置）。"""
    cfg = _enable_media(core)
    return replace(cfg, mod_host=replace(cfg.mod_host, enabled=True))


def _service(core, library, *names):
    return MediaService(
        config=core.config, registry=_Registry(*names), library_factory=lambda: library,
    )


def _gateway_warnings(caplog):
    return [
        record for record in caplog.records
        if record.name == _GATEWAY_LOGGER and record.levelno >= logging.WARNING
    ]


def _session_warnings(caplog):
    return [
        record for record in caplog.records
        if record.name == _SESSION_LOGGER and record.levelno >= logging.WARNING
    ]


def _messages(ws):
    return [item["params"]["message"] for item in _actions(ws)]


def _media_messages(ws):
    return [message for message in _messages(ws) if not isinstance(message, str)]


def _sentinel():
    # 凭据扫描哨兵一律运行期拼接，源码中不得出现形态字面量。
    return "sk-" + "0123456789abcdef" * 2


def _assert_clean(text, *, forbidden=()):
    for token in ("base64", "data:", "rkey", "://", _sentinel(), *forbidden):
        assert token not in text


def _segment(library, ref, kind):
    return [{"type": kind, "data": {"file": str((library.memory_dir / ref).absolute())}}]


# --------------------------------------------------------------------------- ① 正常路径


def test_outbound_media_sends_image_and_record_segments(make_core, attach, tmp_path, caplog):
    core = make_core(("unused",))
    core.config = _enable_media(core)
    library = _build_library(tmp_path)
    image = library.import_bytes(_png(), source="assistant").path
    audio = library.import_bytes(_wav(), source="assistant").path
    gateway, ws, sleep = attach(core, media_library=library)

    # 接线：媒体启用且有库时，协调器拿到网关自己的派发回调。
    assert gateway.media_library is library
    assert gateway.coordinator._on_outbound_media == gateway._on_outbound_media

    gateway._routing_target = ("private", 42)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=_GATEWAY_LOGGER):
        gateway._on_outbound_media("看图|||听声", (image, audio))

    actions = _actions(ws)
    assert [item["action"] for item in actions] == ["send_private_msg"] * 4
    assert [item["params"]["user_id"] for item in actions] == [42] * 4
    assert all(set(item["params"]) == {"user_id", "message"} for item in actions)
    assert all(item["echo"] for item in actions)
    messages = [item["params"]["message"] for item in actions]
    assert messages[:2] == ["看图", "听声"]
    assert messages[2] == _segment(library, image, "image")
    assert messages[3] == _segment(library, audio, "record")
    assert len(sleep.calls) == 1  # 仅两条 caption 气泡之间有一次延迟

    # 媒体段只带本地路径；payload 与日志都没有 Base64 / URL 凭据。
    payload = "".join(ws.sent)
    _assert_clean(payload)
    for blob in (_png(), _wav()):
        assert base64.b64encode(blob).decode("ascii") not in payload
    assert _gateway_warnings(caplog) == []
    gateway_log = "\n".join(
        record.getMessage() for record in caplog.records if record.name == _GATEWAY_LOGGER
    )
    _assert_clean(gateway_log, forbidden=(image, audio, str(tmp_path)))
    assert _sentinel() not in caplog.text


# --------------------------------------------------------------------------- ② 类型不支持


def test_unsupported_kind_warns_once_and_keeps_following_segment(make_core, attach, tmp_path, caplog, monkeypatch):
    core = make_core(("unused",))
    core.config = _enable_media(core)
    library = _build_library(tmp_path)
    good = library.import_bytes(_png(), source="assistant").path
    bad = library.import_bytes(_wav(), source="assistant").path
    gateway, ws, _ = attach(core, media_library=library)

    real_lookup = library.lookup_many

    def fake_lookup(refs):
        found = dict(real_lookup(refs))
        for ref in refs:
            if ref == bad:
                # 索引元数据谎报成网关不支持的 kind：只能降级，不能外发。
                found[ref] = SimpleNamespace(kind="video", path=ref)
        return found

    monkeypatch.setattr(library, "lookup_many", fake_lookup)
    gateway._routing_target = ("private", 42)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=_GATEWAY_LOGGER):
        gateway._on_outbound_media("说明", (bad, good))

    messages = _messages(ws)
    assert messages == ["说明", _segment(library, good, "image")]
    (record,) = _gateway_warnings(caplog)
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "outbound QQ media segment dropped"
    assert record.exc_info is None and record.stack_info is None
    _assert_clean(record.getMessage(), forbidden=(bad, good, str(tmp_path)))


# --------------------------------------------------------------------------- ③ 发送失败


def test_media_send_failure_warns_once_without_faking_success(make_core, attach, tmp_path, caplog, monkeypatch):
    core = make_core(("unused",))
    core.config = _enable_media(core)
    library = _build_library(tmp_path)
    ref = library.import_bytes(_png(), source="assistant").path
    gateway, ws, _ = attach(core, media_library=library)

    original = ws.send
    attempts = []
    detail = f"send failed {_sentinel()} {ref} data:image/png;base64,AAAA"

    def flaky_send(payload):
        message = json.loads(payload)["params"]["message"]
        if isinstance(message, list):
            attempts.append(message)
            raise OSError(detail)
        original(payload)

    monkeypatch.setattr(ws, "send", flaky_send)
    gateway._routing_target = ("private", 42)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=_GATEWAY_LOGGER):
        gateway._on_outbound_media("说明", (ref,))

    # 确实尝试过发送（没有静默跳过），且只留下 1 条脱敏 WARNING。
    assert len(attempts) == 1
    assert _messages(ws) == ["说明"]
    (record,) = _gateway_warnings(caplog)
    assert record.getMessage() == "failed to send QQ media segment"
    assert record.exc_info is None and record.stack_info is None
    gateway_log = "\n".join(
        record.getMessage() for record in caplog.records if record.name == _GATEWAY_LOGGER
    )
    assert detail not in gateway_log and detail not in caplog.text
    assert _sentinel() not in caplog.text
    assert str(library.memory_dir) not in gateway_log

    # 主链路未断：后续气泡照常走既有文本通道。
    gateway._on_reply("后续气泡")
    assert _messages(ws)[-1] == "后续气泡"


# --------------------------------------------------------------------------- ④ 解析失败 / 超限 / 非 tuple


@pytest.mark.parametrize(("refs", "expected"), [
    (("media/2026-01-01/" + "0" * 64 + ".png",), "outbound QQ media segment dropped"),
    (tuple(f"media/2026-01-01/{index:064d}.png" for index in range(5)),
     "outbound QQ media exceeds the item limit"),
    (["media/2026-01-01/" + "0" * 64 + ".png"], "outbound QQ media envelope rejected"),
])
def test_rejected_envelope_sends_no_media_and_warns_once(
    refs, expected, make_core, attach, tmp_path, caplog,
):
    core = make_core(("unused",))
    core.config = _enable_media(core)
    library = _build_library(tmp_path)
    library.import_bytes(_png(), source="assistant")
    gateway, ws, _ = attach(core, media_library=library)
    assert core.config.media.max_items == 4

    gateway._routing_target = ("private", 42)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=_GATEWAY_LOGGER):
        gateway._on_outbound_media("说明", refs)

    # caption 仍按既有 split_bubbles + meta guard 发送，媒体段一个都不外发。
    assert _messages(ws) == ["说明"]
    assert _media_messages(ws) == []
    (record,) = _gateway_warnings(caplog)
    assert record.levelno == logging.WARNING
    assert record.getMessage() == expected
    assert record.exc_info is None and record.stack_info is None
    _assert_clean(record.getMessage(), forbidden=(str(tmp_path),))


def test_empty_envelope_sends_caption_only(make_core, attach, tmp_path, caplog):
    core = make_core(("unused",))
    core.config = _enable_media(core)
    library = _build_library(tmp_path)
    gateway, ws, _ = attach(core, media_library=library)

    gateway._routing_target = ("private", 42)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=_GATEWAY_LOGGER):
        gateway._on_outbound_media("说明", ())

    assert _messages(ws) == ["说明"]
    assert _media_messages(ws) == []
    # 当前实现对空信封不外发任何媒体段，也不产生降级告警（协调器侧空信封走纯文本输入）。
    assert _gateway_warnings(caplog) == []


# --------------------------------------------------------------------------- ⑤ 关闭态零变更


def test_closed_state_wires_no_callback_and_keeps_baseline(make_core, attach, tmp_path, caplog):
    core = make_core(("第一句|||第二句",))
    assert core.config.media.enabled is False
    assert core.config.mod_host.enabled is False
    gateway, ws, _ = attach(core)

    # 关闭态：没有库、没有派发回调，因此没有派发、没有额外 IO、没有日志。
    assert gateway.media_library is None
    assert gateway.coordinator._on_outbound_media is None

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=_GATEWAY_LOGGER), \
            caplog.at_level(logging.DEBUG, logger=_SESSION_LOGGER):
        _receive(gateway, _event(text="你好"))
        _wait_for(gateway.coordinator.barrier)
        gateway._on_outbound_media("说明", ("media/2026-01-01/" + "0" * 64 + ".png",))

    assert _replies(ws) == ["第一句", "第二句"]
    assert _media_messages(ws) == []
    assert all(set(item["params"]) == {"user_id", "message"} for item in _actions(ws))
    assert _gateway_warnings(caplog) == []
    assert _session_warnings(caplog) == []
    assert not (tmp_path / "profiles" / "media").exists()


@pytest.mark.parametrize("case", ["no_backend", "mod_host_disabled"])
def test_no_output_capability_means_no_outbound_media(case, make_core, attach, tmp_path, caplog):
    core = make_core(("正常回复",), debounce_window=10.0)
    core.config = _enable_outbound(core)
    if case == "mod_host_disabled":
        core.config = replace(core.config, mod_host=replace(core.config.mod_host, enabled=False))
    library = _build_library(tmp_path)
    ref = library.import_bytes(_png(), source="assistant").path
    service = _service(core, library)  # 空注册表：宿主无任何默认输出实现
    assert service.has(MEDIA_OUT_IMAGE) is False and service.has(MEDIA_OUT_TTS) is False
    core.mod_host = _Host(service, (OutboundMessage("看图", (ref,)),))
    gateway, ws, _ = attach(core, media_library=library)

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=_GATEWAY_LOGGER), \
            caplog.at_level(logging.DEBUG, logger=_SESSION_LOGGER):
        _receive(gateway, _event(text="触发"))
        gateway.coordinator.flush()
        _wait_for(gateway.coordinator.barrier)

    assert _replies(ws) == ["正常回复"]
    assert _media_messages(ws) == []
    assert [row.media_refs for row in core.history()] == [(), ()]
    assert _gateway_warnings(caplog) == []
    (record,) = _session_warnings(caplog)
    assert record.getMessage() == "Outbound message rejected"
    assert record.exc_info is None


# --------------------------------------------------------------------------- ⑥ 端到端（有注册后端）


def test_committed_envelope_reaches_protocol_side(make_core, attach, tmp_path, caplog):
    core = make_core(("正常回复",), debounce_window=10.0)
    core.config = _enable_outbound(core)
    library = _build_library(tmp_path)
    image = library.import_bytes(_png(), source="assistant").path
    audio = library.import_bytes(_wav(), source="assistant").path
    service = _service(core, library, MEDIA_OUT_IMAGE, MEDIA_OUT_TTS)
    assert service.has(MEDIA_OUT_IMAGE) and service.has(MEDIA_OUT_TTS)
    core.mod_host = _Host(service, (OutboundMessage("看图", (image, audio)),))
    gateway, ws, _ = attach(core, media_library=library)

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=_GATEWAY_LOGGER), \
            caplog.at_level(logging.DEBUG, logger=_SESSION_LOGGER):
        _receive(gateway, _event(text="触发"))
        gateway.coordinator.flush()
        _wait_for(gateway.coordinator.barrier)

    messages = _messages(ws)
    assert messages == [
        "看图",
        _segment(library, image, "image"),
        _segment(library, audio, "record"),
        "正常回复",
    ]
    # 记账：assistant 行带 media_refs，raw_logs 只存本地路径。
    assert [(row.role, row.text, row.media_refs) for row in core.history()] == [
        ("user", "触发", ()),
        ("assistant", "看图", (image, audio)),
        ("assistant", "正常回复", ()),
    ]
    raw = core.raw_log.path.read_bytes()
    assert image.encode() in raw and audio.encode() in raw
    for blob in (_png(), _wav()):
        assert blob not in raw and base64.b64encode(blob) not in raw
    _assert_clean(raw.decode("utf-8"))
    _assert_clean("".join(ws.sent))
    assert _gateway_warnings(caplog) == []
    assert _session_warnings(caplog) == []
    assert _sentinel() not in caplog.text
