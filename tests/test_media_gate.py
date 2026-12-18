"""Offline tests for the independent C1 config → main capability → file gate."""

import builtins
import io
import logging
import os
import struct
import sys
import wave
import zlib
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import media
from app.capabilities import MEDIA_IN_AUDIO, MEDIA_IN_IMAGE
from app.config import MediaCfg
from app.core import CompanionCore
from app.media import MediaCandidate, MediaLibrary, MediaRejectionReason as Reason, gate_media


def _config(*, main_input=('image', 'audio'), **media_settings):
    return SimpleNamespace(media=MediaCfg(**{'enabled': True, **media_settings}),
                           models=SimpleNamespace(main_chat_input=main_input))


def _png(comment=b'x' * 1024):
    def chunk(tag, payload):
        return struct.pack('>I', len(payload)) + tag + payload + struct.pack('>I', zlib.crc32(tag + payload))

    header = struct.pack('>IIBBBBB', 3, 2, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + chunk(b'tEXt', b'note\0' + comment)
            + chunk(b'IDAT', zlib.compress(bytes(20))) + chunk(b'IEND', b''))


def _wav():
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as handle:
        handle.setparams((1, 1, 8000, 0, 'NONE', 'not compressed'))
        handle.writeframes(bytes(8000))
    return buffer.getvalue()


@pytest.fixture
def library(tmp_path):
    return MediaLibrary(tmp_path / 'memory', clock=lambda: 0)


@pytest.fixture
def fake_av(monkeypatch):
    stream = SimpleNamespace(duration=8000, time_base=Fraction(1, 8000))
    calls = []

    @contextmanager
    def open_buffer(buffer, *, mode, format, options):
        assert mode == 'r' and format == 'wav' and options == {'protocol_whitelist': 'none'}
        calls.append(buffer.getvalue())
        yield SimpleNamespace(streams=SimpleNamespace(audio=[stream], video=[]))

    monkeypatch.setitem(sys.modules, 'av', SimpleNamespace(open=open_buffer))
    return stream, calls


def _put(library, filename, data):
    library.root.mkdir(parents=True, exist_ok=True)
    (library.root / filename).write_bytes(data)
    return 'media/' + filename


def _forbidden(*args, **kwargs):
    pytest.fail('a short-circuited operation ran')


def _block_file_layer(patch):
    for name in ('_reference', '_load', '_read', 'read', 'read_bytes', 'lookup_many', 'import_file', 'import_bytes'):
        patch.setattr(MediaLibrary, name, _forbidden)
    for name in ('_directory', '_open_at', '_read_file', 'sniff_media', 'inspect_media'):
        patch.setattr(media, name, _forbidden)
    for target, names in ((Path, ('stat', 'lstat', 'open', 'read_bytes', 'read_text')),
                          (os, ('stat', 'lstat', 'fstat', 'open', 'read', 'fdopen')),
                          (builtins, ('open',)), (io, ('open',))):
        for name in names:
            patch.setattr(target, name, _forbidden)


def _reasons(result):
    return [(entry.index, entry.reason) for entry in result.rejected]


@pytest.mark.parametrize('candidates', [None, [], ()])
def test_empty_batch_does_not_touch_config_capabilities_or_files(library, monkeypatch, candidates):
    class UnreadableConfig:
        media = property(_forbidden)

    with monkeypatch.context() as patch:
        _block_file_layer(patch)
        result = gate_media(candidates, config=UnreadableConfig(), main_input_capabilities=_forbidden,
                            library=library)
    assert result.accepted == result.rejected == ()


@pytest.mark.parametrize('cfg, candidates, reasons', [
    (_config(enabled=False), [MediaCandidate('image', 'https://unused/rkey'), None],
     [Reason.DISABLED, Reason.DISABLED]),
    (_config(input=()), [MediaCandidate('image', 'media/unused')], [Reason.INPUT_NOT_ALLOWED]),
    (_config(input=('audio',)), [MediaCandidate('image', 'media/unused')], [Reason.INPUT_NOT_ALLOWED]),
    (_config(main_input=('audio',)), [MediaCandidate('image', 'media/unused')], [Reason.INPUT_NOT_ALLOWED]),
    (_config(max_items=1), [MediaCandidate('video', 'ignored'), MediaCandidate('image', 'media/unused')],
     [Reason.INVALID_DECLARATION, Reason.TOO_MANY_ITEMS]),
    (_config(), [MediaCandidate([], 'ignored'), 'media/no-declaration'], [Reason.INVALID_DECLARATION] * 2),
])
def test_config_rejections_bypass_capabilities_and_every_file_operation(library, monkeypatch, cfg, candidates, reasons):
    with monkeypatch.context() as patch:
        _block_file_layer(patch)
        result = gate_media(candidates, config=cfg, main_input_capabilities=_forbidden, library=library)
    assert result.accepted == ()
    assert _reasons(result) == list(enumerate(reasons))


@pytest.mark.parametrize('broken', [False, True])
def test_capability_rejections_query_once_without_resolving_refs(library, monkeypatch, caplog, broken):
    calls = []

    def capabilities():
        calls.append('main')
        if broken:
            raise RuntimeError('https://private.example/?rkey=credential')
        return {MEDIA_IN_AUDIO}

    candidates = [MediaCandidate('image', None), MediaCandidate('image', 'media/private-user-text')]
    caplog.set_level(logging.WARNING, logger='app.media')
    with monkeypatch.context() as patch:
        _block_file_layer(patch)
        result = gate_media(candidates, config=_config(), main_input_capabilities=capabilities, library=library)
    reason = Reason.CAPABILITY_UNAVAILABLE if broken else Reason.UNSUPPORTED_CAPABILITY
    assert result.accepted == () and _reasons(result) == [(0, reason), (1, reason)]
    assert calls == ['main']
    assert caplog.messages == [f'Media candidate {i} rejected ({reason.value})' for i in range(2)]
    assert all(entry.exc_info is None for entry in caplog.records)


@pytest.mark.parametrize('main_supports', [False, True])
def test_gate_uses_core_main_capability_not_fallback(library, monkeypatch, main_supports):
    events = []

    class Main:
        protocol = 'openai' if main_supports else 'google'

        @property
        def capabilities(self):
            events.append('main')
            return {MEDIA_IN_IMAGE} if main_supports else set()

    class Fallback:
        @property
        def capabilities(self):
            events.append('fallback')
            return set() if main_supports else {MEDIA_IN_IMAGE}

    cfg = _config()
    core = object.__new__(CompanionCore)
    core.config = cfg
    core.client = Main()
    core.fallback_client = Fallback()
    core.fallback_active = 1
    ref = _put(library, 'image.mp3', _png())
    read_file = media._read_file

    def tracked_read(*args, **kwargs):
        events.append('file')
        return read_file(*args, **kwargs)

    monkeypatch.setattr(media, '_read_file', tracked_read)
    result = gate_media([MediaCandidate('image', ref)], config=cfg,
                        main_input_capabilities=core.main_input_capabilities, library=library)
    if main_supports:
        assert events == ['main', 'file']
        assert result.rejected == ()
        assert [(item.index, item.record.mime) for item in result.accepted] == [(0, 'image/png')]
    else:
        assert events == ['main']
        assert result.accepted == () and _reasons(result) == [(0, Reason.UNSUPPORTED_CAPABILITY)]


def test_default_item_limit_includes_fourth_but_never_touches_fifth(library, monkeypatch):
    ref = _put(library, 'image', _png())
    original_reference = library._reference
    refs = []
    queries = []

    def trace(path):
        refs.append(path)
        return original_reference(path)

    def capabilities():
        queries.append('main')
        return {MEDIA_IN_IMAGE}

    monkeypatch.setattr(library, '_reference', trace)
    candidates = [MediaCandidate('image', ref)] * 4 + [MediaCandidate('image', 'media/never-parse')]
    result = gate_media(candidates, config=_config(), main_input_capabilities=capabilities, library=library)
    assert [item.index for item in result.accepted] == [0, 1, 2, 3]
    assert _reasons(result) == [(4, Reason.TOO_MANY_ITEMS)]
    assert refs == [ref] * 4 and queries == ['main']


@pytest.mark.parametrize('kind, other_kind, limit_name, below_reason, data', [
    ('image', 'audio', 'max_image_bytes', Reason.IMAGE_BYTES, _png()),
    ('audio', 'image', 'max_audio_bytes', Reason.AUDIO_BYTES, _wav()),
])
def test_byte_limit_is_inclusive_and_checks_before_read(library, monkeypatch, fake_av,
                                                       kind, other_kind, limit_name, below_reason, data):
    ref = _put(library, 'sample', data)
    counts = []
    original = media._open_at

    @contextmanager
    def track_reads(*args):
        with original(*args) as real:
            def read(count):
                counts.append(count)
                return real.read(count)

            yield SimpleNamespace(fileno=real.fileno, read=read)

    monkeypatch.setattr(media, '_open_at', track_reads)
    candidate = [MediaCandidate(kind, ref)]
    options = dict(main_input_capabilities=lambda: {MEDIA_IN_IMAGE, MEDIA_IN_AUDIO}, library=library)
    accepted = gate_media(candidate, config=_config(**{limit_name: len(data)}), **options)
    below = _config(**{limit_name: len(data) - 1})
    rejected = gate_media(candidate, config=below, **options)
    forged = gate_media([MediaCandidate(other_kind, ref)], config=below, **options)
    assert accepted.rejected == () and accepted.accepted[0].record.size == len(data)
    assert rejected.accepted == () and _reasons(rejected) == [(0, below_reason)]
    assert forged.accepted == () and _reasons(forged) == [(0, Reason.KIND_MISMATCH)]
    assert counts == [len(data) + 1, 12]  # The forged declaration gets a header probe, not a full read.
    assert fake_av[1] == ([data] if kind == 'audio' else [])


def test_pixel_and_duration_limits_are_inclusive(library, fake_av):
    img = MediaCandidate('image', _put(library, 'image', _png()))
    snd = MediaCandidate('audio', _put(library, 'audio', _wav()))
    options = dict(main_input_capabilities=lambda: {MEDIA_IN_IMAGE, MEDIA_IN_AUDIO}, library=library)
    accepted = gate_media([img, snd], config=_config(max_image_pixels=6, max_audio_seconds=1), **options)
    assert accepted.rejected == ()
    image, audio = [entry.record for entry in accepted.accepted]
    assert (image.width, image.height, audio.duration_seconds) == (3, 2, 1.0)
    fake_av[0].duration += 1  # One sample over the limit.
    rejected = gate_media([img, snd], config=_config(max_image_pixels=5, max_audio_seconds=1), **options)
    assert rejected.accepted == ()
    assert _reasons(rejected) == [(0, Reason.IMAGE_PIXELS), (1, Reason.AUDIO_DURATION)]
    assert fake_av[1] == [_wav(), _wav()]


@pytest.mark.parametrize('kind, data, caps', [
    ('image', _wav(), {MEDIA_IN_IMAGE}),
    ('audio', _png(), {MEDIA_IN_AUDIO}),
    ('image', _wav(), {MEDIA_IN_IMAGE, MEDIA_IN_AUDIO}),
    ('audio', _png(), {MEDIA_IN_IMAGE, MEDIA_IN_AUDIO}),
])
def test_magic_must_match_authorized_declaration_before_metadata(library, monkeypatch, kind, data, caps):
    ref = _put(library, 'misleading.' + ('png' if kind == 'image' else 'wav'), data)
    monkeypatch.setattr(media, '_audio_duration', _forbidden)
    monkeypatch.setitem(media._IMAGE_SIZE, 'png', _forbidden)
    result = gate_media([MediaCandidate(kind, ref)], config=_config(),
                        main_input_capabilities=lambda: caps, library=library)
    assert result.accepted == () and _reasons(result) == [(0, Reason.KIND_MISMATCH)]


@pytest.mark.parametrize(('inbound_enabled', 'outbound_enabled'), [
    (True, True), (False, True), (True, False), (False, False),
])
def test_direction_switches_never_change_the_inbound_gate(library, inbound_enabled, outbound_enabled):
    """The C1 gate only reads ``media.enabled``: turning the outbound side off must never close
    the inbound gate, and the coordinator (not the gate) owns the inbound switch."""
    ref = _put(library, 'image', _png())
    cfg = _config(inbound_enabled=inbound_enabled, outbound_enabled=outbound_enabled)
    result = gate_media([MediaCandidate('image', ref)], config=cfg,
                        main_input_capabilities=lambda: {MEDIA_IN_IMAGE}, library=library)
    assert result.rejected == ()
    assert [(item.index, item.record.mime) for item in result.accepted] == [(0, 'image/png')]


def test_mixed_batch_isolates_errors_and_never_uses_index_as_file_proof(library, tmp_path, monkeypatch, caplog):
    stored = library.import_bytes(_png(), source='cli')
    gone = library.import_bytes(_png(b'second'))
    (library.memory_dir / gone.path).unlink()
    bad = _put(library, 'malformed.png', b'not media')
    external = tmp_path / 'outside.png'
    external.write_bytes(_png())
    before = library.index_path.read_bytes()
    original_open_at = media._open_at
    actual_reads = []

    @contextmanager
    def guarded_open(path, directory, mode):
        if path == library.index_path or mode != 'rb':
            _forbidden()
        actual_reads.append(path.name)
        if path.name == 'private-user-text.png':
            raise RuntimeError('https://private.example/?rkey=credential | secret body')
        with original_open_at(path, directory, mode) as handle:
            yield handle

    candidates = [MediaCandidate('image', ref) for ref in (
        'media/private-user-text.png', stored.path, bad, external, 'media/../outside.png',
        'https://private.example/?rkey=credential', 'data:image/png;base64,AAAA', 'iVBORw0KGgo=', gone.path,
    )]
    caplog.set_level(logging.WARNING, logger='app.media')
    with monkeypatch.context() as patch:
        patch.setattr(media, '_open_at', guarded_open)
        patch.setattr(library, 'lookup_many', _forbidden)
        patch.setattr(library, 'import_file', _forbidden)
        result = gate_media(candidates, config=_config(max_items=len(candidates)),
                            main_input_capabilities=lambda: {MEDIA_IN_IMAGE}, library=library)
    assert [(item.index, item.record.sha256) for item in result.accepted] == [(1, stored.sha256)]
    rejected_indices = [0, 2, 3, 4, 5, 6, 7, 8]
    assert _reasons(result) == [(index, Reason.INVALID_FILE) for index in rejected_indices]
    assert actual_reads == ['private-user-text.png', Path(stored.path).name, 'malformed.png', Path(gone.path).name]
    assert caplog.messages == [f'Media candidate {index} rejected (invalid_file)' for index in rejected_indices]
    assert all(entry.levelno == logging.WARNING and entry.exc_info is None for entry in caplog.records)
    assert library.index_path.read_bytes() == before
    assert library.lookup_many([stored.path, gone.path]) == {stored.path: stored, gone.path: gone}
