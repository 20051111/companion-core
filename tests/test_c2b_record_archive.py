"""Offline C2b Stage 1 tests: the QQ ``record`` archive entry of MediaLibrary.

Scope is the media library only: no gateway, no coordinator, no network, no LLM and no
embedding. Everything lives under ``tmp_path`` and PyAV is always a controlled stub.

Contract exercised here (Stage 1): ``MediaLibrary.import_qq_record(data: bytes) -> str``
returns a local reference to the *untouched original*, archived by content address even
when the strict C1 validation would reject it (over-limit bytes/duration, SILK, unknown or
non-audio magic, missing PyAV). Valid audio stays readable, gate-acceptable and indexed
with its real duration. Only rejected originals are quarantined: unreadable, rejected by
the gate and excluded from ``lookup_many``. In both cases the appended index entry carries
``source='qq'`` and no external URL / rkey / Base64, and never a fabricated duration.
"""

import base64
import hashlib
import io
import json
import struct
import sys
import wave
import zlib
from contextlib import contextmanager
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import media
from app.capabilities import MEDIA_IN_AUDIO, MEDIA_IN_IMAGE
from app.config import MediaCfg
from app.media import (MediaCandidate, MediaError, MediaLibrary, MediaRejectionReason,
                       gate_media, is_local_media_ref)

_FORBIDDEN_INDEX_TOKENS = (b'rkey', b'http', b'://', b'base64', b'data:', b'Bearer', b'token')


def _wav(frames=4000, rate=8000):
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as handle:
        handle.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        handle.writeframes(bytes(frames))
    return buffer.getvalue()


def _png(width=3, height=2):
    def chunk(tag, payload):
        return struct.pack('>I', len(payload)) + tag + payload + struct.pack('>I', zlib.crc32(tag + payload))

    header = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header)
            + chunk(b'IDAT', zlib.compress(bytes((width * 3 + 1) * height))) + chunk(b'IEND', b''))


_SILK_V3 = b'#!SILK_V3' + bytes(64)
_SILK_PLAIN = b'SILK' + bytes(64)
_SILK_QQ = b'\x02#!SILK_V3' + bytes(64)
_UNKNOWN = b'unknown-container' + bytes(48)
_UNKNOWN_WITH_CREDENTIALS = b'\x00\x01?rkey=secret-credential&url=https://host/record.bin' + bytes(32)


@pytest.fixture
def fake_av(monkeypatch):
    """Controlled PyAV stub: metadata only, never a real demuxer or decoder."""
    stream = SimpleNamespace(duration=2000, time_base=Fraction(1, 8000))
    calls = []

    @contextmanager
    def open_buffer(buffer, *, mode, format, options):
        assert isinstance(buffer, io.BytesIO) and mode == 'r'
        assert options['protocol_whitelist'] == 'none'
        calls.append((format, buffer.getvalue()))
        yield SimpleNamespace(streams=SimpleNamespace(audio=[stream], video=[]), duration=250000)

    monkeypatch.setitem(sys.modules, 'av', SimpleNamespace(open=open_buffer, time_base=1000000))
    return SimpleNamespace(stream=stream, calls=calls)


@pytest.fixture
def library(tmp_path):
    return MediaLibrary(tmp_path / 'memory', clock=lambda: 0)


def _index_bytes(lib):
    return lib.index_path.read_bytes() if lib.index_path.exists() else b''


def _index_entries(raw):
    entries = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line.decode('utf-8')))
        except (UnicodeDecodeError, ValueError):
            continue
    return entries


def _stored_bytes(lib, ref):
    assert isinstance(ref, str) and ref, 'import_qq_record must return a non-empty str reference'
    candidates = [lib.memory_dir / ref, lib.memory_dir / ref.removeprefix('memory/')]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_bytes()
    pytest.fail(f'archived original not found for reference {ref!r}')


def _assert_safe_reference(ref):
    assert isinstance(ref, str)
    assert is_local_media_ref(ref), 'archive reference must be log-safe'
    for token in ('rkey', 'http', '://', 'base64', 'data:'):
        assert token not in ref.lower()


def _audio_gate(lib, ref):
    cfg = SimpleNamespace(media=MediaCfg(enabled=True),
                          models=SimpleNamespace(main_chat_input=('image', 'audio')))
    return gate_media([MediaCandidate('audio', ref)], config=cfg,
                      main_input_capabilities=lambda: {MEDIA_IN_IMAGE, MEDIA_IN_AUDIO},
                      library=lib, log_rejections=False)


def _gate(lib, path, kind):
    """Gate one candidate with both inputs declared and available: the library alone decides."""
    cfg = SimpleNamespace(media=MediaCfg(enabled=True),
                          models=SimpleNamespace(main_chat_input=('image', 'audio')))
    capabilities = {MEDIA_IN_IMAGE, MEDIA_IN_AUDIO}
    return gate_media([MediaCandidate(kind, path)], config=cfg,
                      main_input_capabilities=lambda: capabilities, library=lib, log_rejections=False)


def _assert_readable_wav(lib, ref, data):
    record = lib.read(ref)
    assert record.kind == 'audio' and record.mime == 'audio/wav'
    assert record.duration_seconds == 2000 / 8000
    assert lib.read_bytes(ref) == data
    indexed = lib.lookup_many([ref])[ref]
    assert indexed.source == 'qq' and indexed.path == ref
    assert indexed.kind == record.kind and indexed.mime == record.mime
    assert indexed.duration_seconds == record.duration_seconds
    assert indexed.sha256 == record.sha256 == hashlib.sha256(data).hexdigest()
    result = _audio_gate(lib, ref)
    assert result.rejected == ()
    assert [(item.index, item.record) for item in result.accepted] == [(0, record)]


def _assert_quarantined(lib, ref):
    """A rejected original is neither strictly readable, gate-acceptable nor billable."""
    with pytest.raises(MediaError):
        lib.read(ref)
    with pytest.raises(MediaError):
        lib.read_bytes(ref)
    assert lib.lookup_many([ref]) == {}
    result = _audio_gate(lib, ref)
    assert result.accepted == ()
    assert [entry.index for entry in result.rejected] == [0]
    assert isinstance(result.rejected[0].reason, MediaRejectionReason)


def _import_original(lib, data):
    ref = lib.import_qq_record(data)
    _assert_safe_reference(ref)
    assert hashlib.sha256(data).hexdigest() in ref, 'archive must be content addressed'
    assert _stored_bytes(lib, ref) == data, 'archived original must be byte identical'
    assert not list(lib.memory_dir.rglob('*.tmp'))
    return ref


def _assert_archive(lib, data):
    ref = _import_original(lib, data)
    _assert_quarantined(lib, ref)
    return ref


def test_valid_qq_wav_is_byte_identical_readable_and_accepted(library, fake_av):
    data = _wav()
    before = _index_bytes(library)
    ref = _import_original(library, data)
    _assert_readable_wav(library, ref, data)

    # The archived original stays a real, offline verifiable PCM/WAV file.
    with wave.open(io.BytesIO(_stored_bytes(library, ref)), 'rb') as handle:
        assert handle.getnchannels() == 1 and handle.getsampwidth() == 2
        assert handle.getframerate() == 8000 and handle.getnframes() == 2000
        assert handle.readframes(2000) == bytes(4000)

    raw = _index_bytes(library)
    assert raw.startswith(before) and raw.endswith(b'\n')
    appended = _index_entries(raw[len(before):])
    assert appended and all(entry.get('source') == 'qq' for entry in appended)
    for token in _FORBIDDEN_INDEX_TOKENS:
        assert token.lower() not in raw.lower()
    assert base64.b64encode(data)[:32] not in raw


def test_strict_import_still_works_for_legal_audio(tmp_path, fake_av):
    strict = MediaLibrary(tmp_path / 'strict', clock=lambda: 0)
    record = strict.import_bytes(_wav(), source='qq')
    assert record.kind == 'audio' and record.source == 'qq'
    assert strict.lookup_many([record.path]) == {record.path: record}
    assert strict.read_bytes(record.path) == _wav()


def test_valid_png_is_importable_as_image_but_quarantined_as_qq_record(library, fake_av):
    data = _png()
    image = library.import_bytes(data, source='qq')
    assert image.kind == 'image' and image.mime == 'image/png'
    with pytest.raises(MediaError) as exc:
        media.inspect_media(data, expected_kind='audio')
    assert exc.value.reason is MediaRejectionReason.KIND_MISMATCH

    before = _index_bytes(library)
    ref = _assert_archive(library, data)
    assert ref != image.path
    assert library.read_bytes(image.path) == data
    assert library.lookup_many([image.path, ref]) == {image.path: image}
    raw = _index_bytes(library)
    assert raw.startswith(before) and raw.endswith(b'\n')
    appended = _index_entries(raw[len(before):])
    assert len(appended) == 1 and appended[0]['source'] == 'qq'
    for token in _FORBIDDEN_INDEX_TOKENS:
        assert token.lower() not in raw.lower()


@pytest.mark.parametrize('suffix,upper_digest', [
    ('BIN', False), ('BiN', False), ('bin', True), ('bIn', True),
])
def test_archive_case_aliases_rejected_before_loading_png(library, monkeypatch, suffix, upper_digest):
    data = _png()
    image = library.import_bytes(data, source='qq')
    ref = _import_original(library, data)
    folder, filename = ref.rsplit('/', 1)
    digest = filename.removesuffix('.bin')
    assert digest == image.sha256
    alias = f'{folder}/{digest.upper() if upper_digest else digest}.{suffix}'
    assert alias != ref

    cfg = SimpleNamespace(media=MediaCfg(enabled=True),
                          models=SimpleNamespace(main_chat_input=('image', 'audio')))

    def image_gate(path):
        return gate_media([MediaCandidate('image', path)], config=cfg,
                          main_input_capabilities=lambda: {MEDIA_IN_IMAGE},
                          library=library, log_rejections=False)

    assert library.read_bytes(image.path) == data
    assert image_gate(image.path).accepted[0].record == library.read(image.path)
    # Model a case-insensitive filesystem even on Linux: any attempted load would succeed.
    load = Mock(return_value=data)
    monkeypatch.setattr(library, '_load', load)
    with pytest.raises(MediaError):
        library.read(alias)
    with pytest.raises(MediaError):
        library.read_bytes(alias)
    result = image_gate(alias)
    assert result.accepted == ()
    assert [item.index for item in result.rejected] == [0]
    assert library.lookup_many([alias, ref, image.path]) == {image.path: image}
    load.assert_not_called()


def _short_names(ref):
    """Windows 8.3 aliases that resolve to the very same archived original on NTFS.

    Built from the real archive reference only: no real short-name generation and no
    external resource is involved, the aliases are plain strings handed to the library.
    """
    folder, filename = ref.rsplit('/', 1)
    digest = filename.removesuffix('.bin')
    base = digest[:6]
    day = folder.rsplit('/', 1)[1]
    short_day = f'{day[:6]}~1'
    return {
        'file-upper': f'{folder}/{base}~1.BIN',
        'file-lower': f'{folder}/{base}~1.bin',
        'file-mixed': f'{folder}/{base.upper()}~1.BiN',
        'file-multi-digit': f'{folder}/{base}~12.BIN',
        'file-multi-digit-lower': f'{folder}/{base.upper()}~123.bin',
        'parent-short': f'media/{short_day}/{digest}.bin',
        'parent-and-file-short': f'media/{short_day}/{base}~1.BIN',
    }


@pytest.mark.parametrize('alias_id', [
    'file-upper', 'file-lower', 'file-mixed', 'file-multi-digit',
    'file-multi-digit-lower', 'parent-short', 'parent-and-file-short',
])
def test_windows_short_name_aliases_rejected_before_loading_png(library, monkeypatch, alias_id):
    """An 8.3 short name of an archived original must stay quarantined before any file IO."""
    data = _png()
    image = library.import_bytes(data, source='qq')
    ref = _import_original(library, data)
    alias = _short_names(ref)[alias_id]
    assert alias != ref and alias.lower() != ref.lower()
    # The alias bypasses the path based quarantines, so only a leaf-name rejection before any
    # file IO can keep the archived original out of the strict reader and the gate.
    assert not media._ARCHIVE_PATH.fullmatch(alias.lower())
    assert not media._CANONICAL.fullmatch(alias)
    leaf = alias.rsplit('/', 1)[-1].lower()
    # Exactly one leaf rule fires: the digest-leaf rule for parent-short (the archived leaf is
    # kept under a short parent) or the 8.3 short-name rule for every file-level alias.
    rules = (media._ARCHIVE_SHORT_NAME, media._ARCHIVE_DIGEST_LEAF)
    assert [bool(rule.fullmatch(leaf)) for rule in rules].count(True) == 1

    cfg = SimpleNamespace(media=MediaCfg(enabled=True),
                          models=SimpleNamespace(main_chat_input=('image', 'audio')))

    def image_gate(path):
        return gate_media([MediaCandidate('image', path)], config=cfg,
                          main_input_capabilities=lambda: {MEDIA_IN_IMAGE},
                          library=library, log_rejections=False)

    # The same-hash strict PNG keeps its canonical path and stays readable and acceptable.
    assert library.read_bytes(image.path) == data
    assert image_gate(image.path).accepted[0].record == library.read(image.path)
    assert library.lookup_many([image.path]) == {image.path: image}

    # Model a volume that resolves 8.3 aliases: any attempted load would succeed.
    load = Mock(return_value=data)
    monkeypatch.setattr(library, '_load', load)
    with pytest.raises(MediaError):
        library.read(alias)
    with pytest.raises(MediaError):
        library.read_bytes(alias)
    result = image_gate(alias)
    assert result.accepted == ()
    assert [item.index for item in result.rejected] == [0]
    assert library.lookup_many([alias, ref, image.path]) == {image.path: image}
    load.assert_not_called()


@pytest.mark.parametrize('alias_id', [
    'truncated-date-dir', 'date-dir-suffix', 'plain-dir', 'nested-dir',
    'short-date-dir-memory', 'short-date-dir-absolute',
])
def test_digest_leaf_bin_under_non_date_parent_rejected_before_loading_png(library, monkeypatch, alias_id):
    """A ``<64 hex>.bin`` leaf is archive-only whatever its parent directory or spelling is.

    These parents are neither full-length date directories nor 8.3 short leaves, so none of
    ``_ARCHIVE_PATH``, ``_CANONICAL`` or ``_ARCHIVE_SHORT_NAME`` fires: only the digest-leaf rule
    keeps the alias out of the strict reader and the gate, and it does so before any file IO.
    """
    data = _png()
    image = library.import_bytes(data, source='qq')
    before = _index_bytes(library)
    ref = _import_original(library, data)
    day = ref.split('/')[1]
    digest = ref.rsplit('/', 1)[1].removesuffix('.bin')
    assert day == image.path.split('/')[1] and digest == image.sha256 and len(digest) == 64
    parents = {
        'truncated-date-dir': f'media/{day[:7]}',
        'date-dir-suffix': f'media/{day}-copy',
        'plain-dir': 'media/inbox',
        'nested-dir': f'media/{day}/{day}',
        'short-date-dir': f'media/{day[:6]}~1',
    }
    base_id = alias_id.removesuffix('-memory').removesuffix('-absolute')
    normalized = f'{parents[base_id]}/{digest}.bin'
    if alias_id.endswith('-memory'):
        alias = f'memory/{normalized}'
    elif alias_id.endswith('-absolute'):
        alias = library.memory_dir / normalized
    else:
        alias = normalized
    assert str(alias) != ref and str(alias).lower() != ref.lower()

    leaf = normalized.rsplit('/', 1)[-1]
    assert media._ARCHIVE_DIGEST_LEAF.fullmatch(leaf)
    assert not media._ARCHIVE_PATH.fullmatch(normalized)
    assert not media._CANONICAL.fullmatch(normalized)
    assert not media._ARCHIVE_SHORT_NAME.fullmatch(leaf)

    # The same-hash strict PNG keeps its canonical path and stays readable and acceptable.
    assert library.read_bytes(image.path) == data
    assert _gate(library, image.path, 'image').accepted[0].record == library.read(image.path)
    assert library.lookup_many([image.path]) == {image.path: image}

    # Model a volume that resolves every alias: any attempted load would succeed.
    load = Mock(return_value=data)
    monkeypatch.setattr(library, '_load', load)
    with pytest.raises(MediaError):
        library.read(alias)
    with pytest.raises(MediaError):
        library.read_bytes(alias)
    result = _gate(library, alias, 'image')
    assert result.accepted == ()
    assert [(item.index, item.reason) for item in result.rejected] == [(0, MediaRejectionReason.INVALID_FILE)]
    assert library.lookup_many([alias, ref, image.path]) == {image.path: image}
    load.assert_not_called()

    # Index: append-only since the image import, legal source, and no URL / rkey / Base64.
    raw = _index_bytes(library)
    assert raw.startswith(before) and raw.endswith(b'\n')
    appended, = _index_entries(raw[len(before):])
    assert appended['source'] == 'qq' and appended['archived'] is True
    assert appended['path'] == ref and appended['sha256'] == digest
    for token in _FORBIDDEN_INDEX_TOKENS:
        assert token.lower() not in raw.lower()
    assert base64.b64encode(data)[:32] not in raw


def test_non_canonical_non_archive_name_still_reads_by_magic(library):
    """C1 contract: a non-canonical, non-archive filename is still read by magic."""
    data = _png()
    image = library.import_bytes(data, source='qq')
    relative = f"{image.path.rsplit('/', 1)[0]}/manual-note.png"
    target = library.memory_dir / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)

    record = library.read(relative)
    assert record.kind == 'image' and record.mime == 'image/png' and record.path == relative
    assert record.sha256 == image.sha256
    assert library.read_bytes(relative) == data
    assert relative != image.path


@pytest.mark.parametrize('payload_id', ['png', 'wav'])
@pytest.mark.parametrize('name_id', ['manual-note', 'manual-note-upper', 'digest-prefix'])
def test_non_archive_bin_name_still_reads_by_magic(library, fake_av, name_id, payload_id):
    """C1 contract: a ``.bin`` leaf that is neither a full digest nor an 8.3 short name reads by magic."""
    data, kind, mime = (_png(), 'image', 'image/png') if payload_id == 'png' else (_wav(), 'audio', 'audio/wav')
    strict = library.import_bytes(data, source='qq')
    names = {
        'manual-note': 'manual-note.bin',
        'manual-note-upper': 'MANUAL-NOTE.BIN',
        'digest-prefix': f'{strict.sha256[:63]}.bin',
    }
    relative = f"{strict.path.rsplit('/', 1)[0]}/{names[name_id]}"
    target = library.memory_dir / relative
    target.write_bytes(data)
    leaf = relative.rsplit('/', 1)[-1].lower()
    assert not media._ARCHIVE_PATH.fullmatch(relative.lower())
    assert not media._ARCHIVE_SHORT_NAME.fullmatch(leaf)
    assert not media._ARCHIVE_DIGEST_LEAF.fullmatch(leaf)

    record = library.read(relative)
    assert (record.kind, record.mime, record.path, record.source) == (kind, mime, relative, 'local')
    assert record.sha256 == strict.sha256
    assert library.read_bytes(relative) == data
    assert relative != strict.path
    assert library.lookup_many([relative]) == {}, 'a hand-written name is not an indexed record'
    result = _gate(library, relative, kind)
    assert result.rejected == ()
    assert [(item.index, item.record) for item in result.accepted] == [(0, record)]
    raw = _index_bytes(library)
    for token in _FORBIDDEN_INDEX_TOKENS:
        assert token.lower() not in raw.lower()


@pytest.mark.parametrize('data', [_SILK_V3, _SILK_PLAIN, _SILK_QQ, _UNKNOWN, _UNKNOWN_WITH_CREDENTIALS],
                         ids=['silk-v3', 'silk', 'silk-qq-0x02', 'unknown', 'unknown-credentials'])
def test_undecodable_payloads_are_archived_but_never_strictly_imported(tmp_path, fake_av, data):
    strict = MediaLibrary(tmp_path / 'strict', clock=lambda: 0)
    with pytest.raises(MediaError):
        strict.import_bytes(data, source='qq')
    assert not strict.root.exists()

    lib = MediaLibrary(tmp_path / 'archive', clock=lambda: 0)
    _assert_archive(lib, data)
    raw = _index_bytes(lib)
    assert all(entry.get('source') == 'qq' for entry in _index_entries(raw))
    for token in _FORBIDDEN_INDEX_TOKENS:
        assert token.lower() not in raw.lower()


def test_response_bytes_over_limit_are_preserved(tmp_path, fake_av):
    data = _wav()
    strict = MediaLibrary(tmp_path / 'strict', max_audio_bytes=len(data) - 1, clock=lambda: 0)
    with pytest.raises(MediaError) as exc:
        strict.import_bytes(data, source='qq')
    assert exc.value.reason is MediaRejectionReason.AUDIO_BYTES

    lib = MediaLibrary(tmp_path / 'archive', max_audio_bytes=len(data) - 1, clock=lambda: 0)
    ref = _assert_archive(lib, data)
    assert len(_stored_bytes(lib, ref)) == len(data)


def test_duration_over_limit_is_preserved(tmp_path, fake_av):
    data = _wav()
    strict = MediaLibrary(tmp_path / 'strict', max_audio_seconds=1, clock=lambda: 0)
    fake_av.stream.duration = 8001  # one sample over the limit
    with pytest.raises(MediaError) as exc:
        strict.import_bytes(data, source='qq')
    assert exc.value.reason is MediaRejectionReason.AUDIO_DURATION

    lib = MediaLibrary(tmp_path / 'archive', max_audio_seconds=1, clock=lambda: 0)
    ref = _assert_archive(lib, data)
    assert _stored_bytes(lib, ref) == data
    assert lib.lookup_many([ref]) == {}


def test_archive_works_without_pyav_and_never_fabricates_duration(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, 'av', None)
    lib = MediaLibrary(tmp_path / 'memory', clock=lambda: 0)
    data = _wav()
    ref = _assert_archive(lib, data)
    assert _stored_bytes(lib, ref) == data
    appended = _index_entries(_index_bytes(lib))
    assert appended
    for entry in appended:
        assert entry.get('duration_seconds') is None, 'archive must not invent a duration'


@pytest.mark.parametrize('data', [_wav(), _SILK_V3], ids=['valid-wav', 'quarantined-silk'])
def test_repeated_qq_record_neither_rewrites_nor_reappends_index(library, fake_av, data):
    first = library.import_qq_record(data)
    before = _index_bytes(library)
    second = library.import_qq_record(data)
    assert second == first
    assert _index_bytes(library) == before
    assert len(_index_entries(before)) == len({json.dumps(entry, sort_keys=True) for entry in _index_entries(before)})


@pytest.mark.parametrize('source', [['qq'], {'name': 'qq'}], ids=['array', 'object'])
def test_bad_archive_source_skipped_without_losing_later_entries(tmp_path, library, fake_av, source):
    # Use the same digest as the next import: the damaged row must not count as a duplicate.
    template = MediaLibrary(tmp_path / 'template', clock=lambda: 0)
    expected_ref = template.import_qq_record(_SILK_V3)
    valid, = _index_entries(_index_bytes(template))
    assert valid['archived'] is True and valid['path'] == expected_ref
    assert valid['sha256'] == hashlib.sha256(_SILK_V3).hexdigest()
    prefix = json.dumps(dict(valid, source=source)).encode('ascii') + b'\n'
    library.root.mkdir(parents=True)
    library.index_path.write_bytes(prefix)

    wav = _import_original(library, _wav())
    before = _index_bytes(library)
    assert before.startswith(prefix)
    assert _assert_archive(library, _SILK_V3) == expected_ref
    after = _index_bytes(library)
    assert after.startswith(before)
    assert _index_entries(after[len(before):]) == [valid]
    _assert_readable_wav(library, wav, _wav())
    assert library.import_qq_record(_SILK_V3) == expected_ref
    assert library.import_qq_record(_wav()) == wav
    assert _index_bytes(library) == after


def test_wav_and_quarantined_silk_append_only_and_stay_distinct(library, fake_av):
    first = library.import_qq_record(_wav())
    before = _index_bytes(library)
    second = library.import_qq_record(_SILK_V3)
    raw = _index_bytes(library)
    assert first != second
    assert raw.startswith(before) and raw.endswith(b'\n')
    assert _stored_bytes(library, first) == _wav()
    assert _stored_bytes(library, second) == _SILK_V3
    _assert_readable_wav(library, first, _wav())
    _assert_quarantined(library, second)


def test_archive_never_logs_credentials_from_payload(library, fake_av):
    _assert_archive(library, _UNKNOWN_WITH_CREDENTIALS)
    raw = _index_bytes(library)
    for token in (b'rkey', b'secret-credential', b'https://host', b'base64'):
        assert token.lower() not in raw.lower()


def test_persistence_failure_is_a_safe_media_error(tmp_path, fake_av, monkeypatch):
    lib = MediaLibrary(tmp_path / 'memory', clock=lambda: 0)

    def failing(*args, **kwargs):
        raise OSError('disk full for https://host/?rkey=secret-credential')

    monkeypatch.setattr(media, '_publish', failing)
    with pytest.raises(MediaError) as exc:
        lib.import_qq_record(_wav())
    message = str(exc.value)
    for token in ('rkey', 'secret-credential', 'https://host', 'disk full'):
        assert token not in message
    assert _index_bytes(lib) == b''
    leftovers = list((tmp_path / 'memory').rglob('*.tmp')) if (tmp_path / 'memory').exists() else []
    assert leftovers == []


def test_existing_image_import_and_index_records_are_untouched(tmp_path, fake_av):
    lib = MediaLibrary(tmp_path / 'memory', clock=lambda: 0)
    image = lib.import_bytes(_png(), source='cli')
    before = _index_bytes(lib)

    ref = _assert_archive(lib, _SILK_V3)
    raw = _index_bytes(lib)
    assert raw.startswith(before) and raw.endswith(b'\n')

    # Pre-existing strict records keep working and stay billable.
    assert lib.lookup_many([image.path]) == {image.path: image}
    assert lib.read_bytes(image.path) == _png()
    assert lib.read(image.path).mime == 'image/png'

    # Normal strict import still appends a valid record after an archive entry.
    other = lib.import_bytes(_png(4, 4), source='cli')
    assert lib.lookup_many([other.path]) == {other.path: other}
    assert lib.read_bytes(other.path) == _png(4, 4)
    assert lib.lookup_many([ref]) == {}
