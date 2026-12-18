"""C4' Stage 1 offline contract tests for the host media service object.

Scope (Stage 1 only): the host-side service that backs the 10th hook "媒体服务口".
It is exercised through one unified interface::

    MediaService(*, config, registry, library_factory)
        capabilities() -> collection of registered service capabilities
        has(name) -> bool
        describe(ref) -> backend description (original bytes stay host-side)
        speak(text) -> canonical library path
        render(text) -> canonical library path

The host ships **no default output backend**: an empty registry means no output
capability at all. Backends are registered through the real ``BackendRegistry``
with the capability keys ``MEDIA_DESCRIBE`` / ``MEDIA_OUT_TTS`` / ``MEDIA_OUT_IMAGE``
(a zero-argument factory returning a single-argument callable).

Everything here is offline: no network, no LLM, no embedding, no real model, no
real ``memory/`` or ``data/`` — every path lives under ``tmp_path``, PyAV is a
controlled double, and the image/audio fixtures are tiny valid byte strings.
"""

from __future__ import annotations

import importlib
import io
import logging
import re
import struct
import sys
import wave
import zlib
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.capabilities import MEDIA_DESCRIBE, MEDIA_OUT_IMAGE, MEDIA_OUT_TTS
from app.config import MediaCfg, ModHostCfg, OutputCfg
from app.media import MediaLibrary, is_local_media_ref
from app.mod_host import BackendRegistry

# The host media service is a new module; resolve it without pinning one file name so
# the contract (not a file layout) is what these tests assert. Collection fails loudly
# when no host module exports the service at all.
_SERVICE_MODULES = (
    "app.media_service",
    "app.media_out",
    "app.outbound_media",
    "app.media",
    "app.mod_host",
)


def _resolve(name: str, modules: tuple[str, ...]):
    for module_name in modules:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        found = getattr(module, name, None)
        if found is not None:
            return found
    raise ImportError(f"C4' host media service: {name} is not exported by any of {modules}")


MediaService = _resolve("MediaService", _SERVICE_MODULES)
MediaCapabilityError = _resolve("MediaCapabilityError", _SERVICE_MODULES + ("app.capabilities",))

_SERVICE_CAPABILITIES = (MEDIA_DESCRIBE, MEDIA_OUT_TTS, MEDIA_OUT_IMAGE)
_CANONICAL_PATH = re.compile(r"media/\d{4}-\d{2}-\d{2}/[0-9a-f]{64}\.(png|wav)")
# Anything that could smuggle payload or credentials into a log line.
_UNSAFE_LOG = re.compile(r"base64|rkey|bearer|api[_-]?key|token|password|sk-[a-z0-9]", re.IGNORECASE)


def _png():
    """A minimal but structurally valid 2x2 RGB PNG (passes app.media.inspect_media)."""

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload))

    header = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(bytes(8))) + chunk(b"IEND", b""))


def _wav():
    """A minimal but structurally valid mono 8 kHz PCM WAV."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setparams((1, 1, 8000, 0, "NONE", "not compressed"))
        handle.writeframes(bytes(1600))
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def _fake_av(monkeypatch):
    """Keep audio metadata offline: a controlled PyAV double, never a real decoder."""
    stream = SimpleNamespace(duration=1600, time_base=Fraction(1, 8000))

    @contextmanager
    def open_buffer(buffer, *, mode, format, options):
        assert mode == "r" and options == {"protocol_whitelist": "none"}
        yield SimpleNamespace(streams=SimpleNamespace(audio=[stream], video=[]), duration=1600)

    monkeypatch.setitem(sys.modules, "av", SimpleNamespace(open=open_buffer, time_base=1000000))


def _config(*, media_enabled=True, mod_host_enabled=True, memory_dir=None):
    """A minimal config surface: only the leaves the media service may read."""
    return SimpleNamespace(
        media=MediaCfg(enabled=media_enabled),
        mod_host=ModHostCfg(enabled=mod_host_enabled),
        models=SimpleNamespace(main_chat_input=("image", "audio")),
        output=OutputCfg(),
        paths=SimpleNamespace(memory_dir=str(memory_dir) if memory_dir is not None else ""),
    )


class _Backend:
    """A zero-argument factory returning a single-argument callable, with call tracking."""

    def __init__(self, result):
        self.result = result
        self.constructed = 0
        self.calls = []

    def factory(self):
        self.constructed += 1

        def backend(payload):
            self.calls.append(payload)
            return self.result

        return backend


class _LibraryFactory:
    """Counts constructions; tolerates an optional argument so only laziness is asserted."""

    def __init__(self, memory_dir: Path):
        self.calls = 0
        self.memory_dir = memory_dir

    def __call__(self, *args, **kwargs):
        self.calls += 1
        return MediaLibrary(self.memory_dir, clock=lambda: 0)


def _service(tmp_path, *, registry=None, media_enabled=True, mod_host_enabled=True):
    memory_dir = tmp_path / "memory"
    factory = _LibraryFactory(memory_dir)
    service = MediaService(
        config=_config(media_enabled=media_enabled, mod_host_enabled=mod_host_enabled, memory_dir=memory_dir),
        registry=registry if registry is not None else BackendRegistry(),
        library_factory=factory,
    )
    return service, factory, memory_dir


def _errors(caplog):
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


# --------------------------------------------------------------------------- capability queries


def test_empty_registry_reports_no_capability_and_touches_nothing(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    service, factory, memory_dir = _service(tmp_path)
    caplog.clear()

    assert set(service.capabilities()) == set()
    for name in _SERVICE_CAPABILITIES:
        assert service.has(name) is False

    assert factory.calls == 0, "a passive query must not build the media library"
    assert not (memory_dir / "media").exists(), "a passive query must not create the media directory"
    assert caplog.records == [], "a passive query must stay silent"


def test_registered_capabilities_are_reported_without_constructing_backends(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    registry = BackendRegistry()
    describe, tts = _Backend("a description"), _Backend(_wav())
    assert registry.register(MEDIA_DESCRIBE, describe.factory) is True
    assert registry.register(MEDIA_OUT_TTS, tts.factory) is True
    service, factory, memory_dir = _service(tmp_path, registry=registry)
    caplog.clear()

    assert set(service.capabilities()) == {MEDIA_DESCRIBE, MEDIA_OUT_TTS}
    assert service.has(MEDIA_DESCRIBE) is True
    assert service.has(MEDIA_OUT_TTS) is True
    assert service.has(MEDIA_OUT_IMAGE) is False

    assert describe.constructed == 0 and tts.constructed == 0, "a query must not construct a backend"
    assert factory.calls == 0
    assert not (memory_dir / "media").exists()
    assert caplog.records == []


def test_dynamic_registration_is_visible_to_later_queries(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    registry = BackendRegistry()
    service, factory, _ = _service(tmp_path, registry=registry)
    assert service.has(MEDIA_OUT_IMAGE) is False
    assert set(service.capabilities()) == set()

    image = _Backend(_png())
    assert registry.register(MEDIA_OUT_IMAGE, image.factory) is True
    caplog.clear()

    assert service.has(MEDIA_OUT_IMAGE) is True
    assert set(service.capabilities()) == {MEDIA_OUT_IMAGE}
    assert image.constructed == 0
    assert factory.calls == 0
    assert caplog.records == []


@pytest.mark.parametrize("disabled", [
    {"media_enabled": False},
    {"mod_host_enabled": False},
    {"media_enabled": False, "mod_host_enabled": False},
])
def test_disabled_states_are_silent_and_inert(tmp_path, caplog, disabled):
    caplog.set_level(logging.DEBUG)
    registry = BackendRegistry()
    backend = _Backend(_wav())
    assert registry.register(MEDIA_OUT_TTS, backend.factory) is True
    service, factory, memory_dir = _service(tmp_path, registry=registry, **disabled)
    caplog.clear()

    assert set(service.capabilities()) == set()
    for name in _SERVICE_CAPABILITIES:
        assert service.has(name) is False

    assert factory.calls == 0, "a disabled host must not build the media library"
    assert backend.constructed == 0 and backend.calls == [], "a disabled host must not call a backend"
    assert not (memory_dir / "media").exists()
    assert caplog.records == [], "a disabled host must not log on passive queries"


# --------------------------------------------------------------------------- missing capability


@pytest.mark.parametrize("name, method, argument, echo_forbidden", [
    # The describe reference does not exist on disk: the capability check must come first.
    (MEDIA_DESCRIBE, "describe", "media/2026-01-01/" + "0" * 64 + ".png", False),
    (MEDIA_OUT_TTS, "speak", "a private sentence", True),
    (MEDIA_OUT_IMAGE, "render", "a private sentence", True),
])
def test_missing_capability_raises_with_exactly_one_sanitized_error(
    tmp_path, caplog, name, method, argument, echo_forbidden
):
    caplog.set_level(logging.DEBUG)
    registry = BackendRegistry()
    # The other two capabilities are present: only the queried one is missing.
    for key, payload in ((MEDIA_DESCRIBE, "d"), (MEDIA_OUT_TTS, _wav()), (MEDIA_OUT_IMAGE, _png())):
        if key != name:
            assert registry.register(key, _Backend(payload).factory) is True
    service, _, _ = _service(tmp_path, registry=registry)
    assert service.has(name) is False
    caplog.clear()

    with pytest.raises(MediaCapabilityError):
        getattr(service, method)(argument)

    errors = _errors(caplog)
    assert len(errors) == 1, f"expected exactly one ERROR for a missing capability, got {len(errors)}"
    message = errors[0].getMessage()
    assert message.strip(), "the ERROR must not be empty"
    assert not _UNSAFE_LOG.search(message), "the ERROR must not carry payload or credential shapes"
    if echo_forbidden:
        assert argument not in message, "the ERROR must not echo the caller text"


# --------------------------------------------------------------------------- registered backends


def test_describe_receives_only_the_library_original_bytes(tmp_path):
    registry = BackendRegistry()
    describe = _Backend("a red square")
    assert registry.register(MEDIA_DESCRIBE, describe.factory) is True
    service, factory, memory_dir = _service(tmp_path, registry=registry)

    library = MediaLibrary(memory_dir, clock=lambda: 0)
    original = _png()
    record = library.import_bytes(original, source="user")

    result = service.describe(record.path)

    assert result == "a red square"
    assert describe.calls == [original], "describe must receive exactly the stored original bytes"
    assert describe.constructed == 1
    assert factory.calls >= 1


@pytest.mark.parametrize("name, method, payload_factory, extension", [
    (MEDIA_OUT_TTS, "speak", _wav, "wav"),
    (MEDIA_OUT_IMAGE, "render", _png, "png"),
])
def test_output_services_return_a_canonical_path_holding_the_backend_original(
    tmp_path, name, method, payload_factory, extension
):
    registry = BackendRegistry()
    generated = payload_factory()
    backend = _Backend(generated)
    assert registry.register(name, backend.factory) is True
    service, _, memory_dir = _service(tmp_path, registry=registry)

    path = getattr(service, method)("please say something")

    assert isinstance(path, str)
    assert _CANONICAL_PATH.fullmatch(path), f"{method} must return a canonical library path, got {path!r}"
    assert path.endswith("." + extension)
    assert is_local_media_ref(path), "the returned reference must be a safe local media ref"
    assert backend.calls == ["please say something"], "the backend must receive exactly the requested text"
    assert backend.constructed == 1

    library = MediaLibrary(memory_dir, clock=lambda: 0)
    assert library.read_bytes(path) == generated, "the stored original must equal the backend output"
    assert (memory_dir / path).read_bytes() == generated


# ------------------------------------------------------- inbound / outbound direction switches
#
# The service port is the outbound/service side of media: it follows ``media.enabled`` AND
# ``media.outbound_enabled`` (default true). ``media.inbound_enabled`` must never influence it.


def _directional_service(tmp_path, *, registry=None, **media_fields):
    memory_dir = tmp_path / "memory"
    factory = _LibraryFactory(memory_dir)
    config = SimpleNamespace(
        media=MediaCfg(enabled=True, **media_fields),
        mod_host=ModHostCfg(enabled=True),
        models=SimpleNamespace(main_chat_input=("image", "audio")),
        output=OutputCfg(),
        paths=SimpleNamespace(memory_dir=str(memory_dir)),
    )
    service = MediaService(
        config=config, registry=registry if registry is not None else BackendRegistry(),
        library_factory=factory,
    )
    return service, factory, memory_dir


def test_default_direction_switches_keep_the_service_port_open(tmp_path):
    registry = BackendRegistry()
    assert registry.register(MEDIA_OUT_IMAGE, _Backend(_png()).factory) is True
    service, _, memory_dir = _directional_service(tmp_path, registry=registry)

    media = service._config.media
    assert (media.inbound_enabled, media.outbound_enabled) == (True, True)
    assert service.has(MEDIA_OUT_IMAGE) is True
    assert set(service.capabilities()) == {MEDIA_OUT_IMAGE}

    library = MediaLibrary(memory_dir, clock=lambda: 0)
    record = library.import_bytes(_png(), source="user")
    assert service.validate_outbound((record.path,)) == (record,)


def test_outbound_disabled_closes_the_service_port_silently(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    registry = BackendRegistry()
    image, describe = _Backend(_png()), _Backend("a description")
    assert registry.register(MEDIA_OUT_IMAGE, image.factory) is True
    assert registry.register(MEDIA_DESCRIBE, describe.factory) is True
    service, factory, memory_dir = _directional_service(
        tmp_path, registry=registry, outbound_enabled=False,
    )
    caplog.clear()

    assert set(service.capabilities()) == set()
    for name in _SERVICE_CAPABILITIES:
        assert service.has(name) is False
    assert factory.calls == 0, "a closed service port must not build the media library"
    assert image.constructed == 0 and describe.constructed == 0
    assert not (memory_dir / "media").exists()
    assert caplog.records == [], "a passive query must stay silent"

    library = MediaLibrary(memory_dir, clock=lambda: 0)
    record = library.import_bytes(_png(), source="user")
    assert service.validate_outbound((record.path,)) is None

    with pytest.raises(MediaCapabilityError):
        service.render("a private sentence")
    assert image.calls == []


def test_inbound_disabled_leaves_the_service_port_untouched(tmp_path):
    registry = BackendRegistry()
    assert registry.register(MEDIA_OUT_IMAGE, _Backend(_png()).factory) is True
    service, _, memory_dir = _directional_service(tmp_path, registry=registry, inbound_enabled=False)

    library = MediaLibrary(memory_dir, clock=lambda: 0)
    record = library.import_bytes(_png(), source="user")

    assert service.has(MEDIA_OUT_IMAGE) is True
    assert set(service.capabilities()) == {MEDIA_OUT_IMAGE}
    assert service.validate_outbound((record.path,)) == (record,)
