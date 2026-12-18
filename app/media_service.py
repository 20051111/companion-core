"""Host-owned media services. Registry lookups never instantiate a backend."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from functools import cached_property
from typing import TYPE_CHECKING, Protocol

from app.capabilities import MEDIA_DESCRIBE, MEDIA_OUT_IMAGE, MEDIA_OUT_TTS
from app.media import MediaLibrary, MediaRecord, inspect_media, is_local_media_ref

if TYPE_CHECKING:
    from app.config import Config

logger = logging.getLogger(__name__)
_SERVICES = (MEDIA_DESCRIBE, MEDIA_OUT_TTS, MEDIA_OUT_IMAGE)


class _Registry(Protocol):
    def get(self, name: str) -> Callable[..., object] | None: ...


class MediaServiceError(RuntimeError):
    """A service failed without exposing backend details or media contents."""


class MediaCapabilityError(MediaServiceError):
    """The requested service is disabled or has no registered factory."""


class MediaService:
    def __init__(self, *, config: Config, registry: _Registry,
                 library_factory: Callable[[], MediaLibrary]):
        self._config = config
        self._registry = registry
        self._library_factory = library_factory

    @cached_property
    def _library(self) -> MediaLibrary:
        return self._library_factory()

    def _factory(self, name: str) -> Callable[..., object] | None:
        # The service port is the outbound/service side of media: it needs the master switch,
        # the host, and ``media.outbound_enabled`` (default true, so the default state is
        # byte-identical to the previous single-switch behaviour). A missing field counts as on.
        media = self._config.media
        if name not in _SERVICES or not (
            media.enabled and self._config.mod_host.enabled
            and getattr(media, "outbound_enabled", True)
        ):
            return None
        return self._registry.get(name)

    def has(self, name: str) -> bool:
        return callable(self._factory(name))

    def capabilities(self) -> frozenset[str]:
        return frozenset(name for name in _SERVICES if self.has(name))

    def validate_outbound(self, refs: tuple[str, ...]) -> tuple[MediaRecord, ...] | None:
        """Return ordered metadata or reject the whole envelope; the caller logs once."""
        if type(refs) is not tuple:
            return None
        if not refs:
            return ()
        try:
            cfg = self._config.media
            if len(refs) > cfg.max_items or not (self.has(MEDIA_OUT_IMAGE) or self.has(MEDIA_OUT_TTS)):
                return None
            if any(type(ref) is not str or not ref.startswith('media/') or not is_local_media_ref(ref)
                   for ref in refs):
                return None

            # Index membership alone neither excludes path aliases nor proves file integrity.
            indexed = self._library.lookup_many(refs)
            for ref in dict.fromkeys(refs):
                record = indexed.get(ref)
                if record is None or record.path != ref:
                    return None
                port = {'image': MEDIA_OUT_IMAGE, 'audio': MEDIA_OUT_TTS}.get(record.kind)
                if port is None or not self.has(port):
                    return None
                # Same bounded safe open, inspect_media and digest check as the C1 gate.
                actual = self._library._read(ref, gate_cfg=cfg, expected_kind=record.kind)[0]
                if replace(actual, ts=record.ts, source=record.source) != record:
                    return None
            return tuple(indexed[ref] for ref in refs)
        except Exception:
            return None

    def describe(self, ref: str) -> str:
        return self._invoke(MEDIA_DESCRIBE, ref)

    def speak(self, text: str) -> str:
        return self._invoke(MEDIA_OUT_TTS, text)

    def render(self, text: str) -> str:
        return self._invoke(MEDIA_OUT_IMAGE, text)

    def _invoke(self, name: str, value: str) -> str:
        factory = self._factory(name)
        if not callable(factory):
            logger.error("media capability unavailable: %s", name)
            raise MediaCapabilityError(f"media capability unavailable: {name}")

        try:
            if type(value) is not str or not value.strip():
                raise ValueError
            argument: bytes | str = value
            if name == MEDIA_DESCRIBE:
                if not is_local_media_ref(value):
                    raise ValueError
                argument = self._library.read_bytes(value)

            backend = factory()
            if not callable(backend):
                raise TypeError
            result = backend(argument)
            if name == MEDIA_DESCRIBE:
                if type(result) is not str or not result.strip():
                    raise ValueError
                return result

            if type(result) is not bytes:
                raise TypeError
            cfg = self._config.media
            inspect_media(result, expected_kind="audio" if name == MEDIA_OUT_TTS else "image",
                          max_image_bytes=cfg.max_image_bytes, max_image_pixels=cfg.max_image_pixels,
                          max_audio_bytes=cfg.max_audio_bytes, max_audio_seconds=cfg.max_audio_seconds)
            return self._library.import_bytes(result).path
        except MediaCapabilityError:
            # The nested service already logged the missing capability.
            raise
        except Exception:
            # Raise outside the handler so even __context__ cannot leak backend errors.
            pass
        raise MediaServiceError(f"media service failed: {name}")
