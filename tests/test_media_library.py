"""Offline C1 media tests: all filesystem state lives under tmp_path."""

import hashlib
import io
import json
import os
import struct
import sys
import wave
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict
from fractions import Fraction
from types import SimpleNamespace

import pytest

from app import media
from app.media import MediaError, MediaLibrary, inspect_media, sniff_media


def _png(width=3, height=2):
    def chunk(name, payload):
        return struct.pack('>I', len(payload)) + name + payload + struct.pack('>I', zlib.crc32(name + payload))

    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    pixels = bytes((width * 3 + 1) * height) if width * height <= 100 else b'\0'
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr) + chunk(b'IDAT', zlib.compress(pixels))
            + chunk(b'IEND', b''))


def _riff(kind, body):
    return b'RIFF' + struct.pack('<I', len(body) + 4) + kind + body


def _wav():
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as f:
        f.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        f.writeframes(bytes(4000))
    return buffer.getvalue()


# Minimal container / frame fixtures; C1 does not decode the compressed payloads.
_JPEG = bytes.fromhex('ff d8 ff e0 0004 0000 ff c0 000b 08 0002 0003 01 01 11 00 '
                      'ff da 0008 01 01 00 00 3f 00 00 ff d9')
_GIF = bytes.fromhex('474946383961 0100 0100 800000 000000 ffffff '
                     '2c 0000 0000 0100 0100 00 02 02 4401 00 3b')
_VP8L = b'VP8L\x06\0\0\0\x2f\x02\x40\0\0\0'
_WEBP = _riff(b'WEBP', _VP8L)
_IMAGES = [
    (_JPEG, 'image/jpeg', 'jpg', 3, 2), (_png(), 'image/png', 'png', 3, 2),
    (_GIF, 'image/gif', 'gif', 1, 1), (_WEBP, 'image/webp', 'webp', 3, 2),
    (_riff(b'WEBP', b'VP8X\x0a\0\0\0' + bytes(4) + b'\2\0\0\1\0\0' + _VP8L), 'image/webp', 'webp', 3, 2),
    (_riff(b'WEBP', b'VP8 \x0c\0\0\0\0\0\0\x9d\x01\x2a\x03\0\x02\0\0\0'), 'image/webp', 'webp', 3, 2),
]
_MP3 = b'\xff\xfb\x90\x64' + bytes(413)
_AIFF = b'AIFFCOMM\0\0\0\x12' + bytes(18) + b'SSND\0\0\0\x0a' + bytes(10)
_AUDIO = [
    (_wav(), 'audio/wav', 'wav'), (_MP3, 'audio/mpeg', 'mp3'),
    (b'ID3\x04' + bytes(6) + _MP3, 'audio/mpeg', 'mp3'),
    (b'\xff\xf1\x50\x80\x01\x1f\xfc\0', 'audio/aac', 'aac'),
    (b'OggS\0\x06' + bytes(20) + b'\x01\x08OpusHead', 'audio/ogg', 'ogg'),
    (b'fLaC\x80\0\0\x22' + bytes(34) + b'\xff\xf8' + bytes(6), 'audio/flac', 'flac'),
    (b'FORM' + struct.pack('>I', len(_AIFF)) + _AIFF, 'audio/aiff', 'aiff'),
    (b'#!AMR\n\x04' + bytes(12), 'audio/amr', 'amr'),
    (b'#!AMR-WB\n\x04' + bytes(17), 'audio/amr-wb', 'amr'),
]


@pytest.fixture
def fake_av(monkeypatch):
    stream = SimpleNamespace(duration=2000, time_base=Fraction(1, 8000))
    container = SimpleNamespace(streams=SimpleNamespace(audio=[stream], video=[]), duration=500000, calls=[])

    @contextmanager
    def open_buffer(buffer, *, mode, format, options):
        assert isinstance(buffer, io.BytesIO) and mode == 'r'
        assert options['protocol_whitelist'] == 'none'
        container.calls.append((format, buffer.getvalue()))
        yield container  # No decode, demux, or network-capable interface.

    monkeypatch.setitem(sys.modules, 'av', SimpleNamespace(open=open_buffer, time_base=1000000))
    return container


@pytest.mark.parametrize('data,mime,ext,width,height', _IMAGES, ids=['jpeg', 'png', 'gif', 'vp8l', 'vp8x', 'vp8'])
def test_image_headers_override_extension(tmp_path, data, mime, ext, width, height):
    lib = MediaLibrary(tmp_path / 'memory')
    external = tmp_path / 'untrusted.mp3'
    external.write_bytes(data)
    record = lib.import_file(external)
    assert (record.kind, record.mime, record.ext) == ('image', mime, ext)
    assert (record.width, record.height, record.duration_seconds) == (width, height, None)
    assert record.size == len(data) and record.path.endswith('.' + ext)
    assert lib.read_bytes(record.path) == data
    with pytest.raises(MediaError):
        lib.import_bytes(data[:-1])


@pytest.mark.parametrize('data,mime,ext', _AUDIO, ids=['wav', 'mp3', 'id3', 'aac', 'ogg', 'flac', 'aiff', 'amr', 'wb'])
def test_audio_metadata_only(tmp_path, fake_av, data, mime, ext):
    lib = MediaLibrary(tmp_path / 'memory')
    external = tmp_path / 'not-an-image.png'
    external.write_bytes(data)
    assert sniff_media(data).mime == mime
    record = lib.import_file(external)
    assert (record.kind, record.mime, record.ext) == ('audio', mime, ext)
    assert (record.width, record.height, record.duration_seconds) == (None, None, 0.25)
    assert fake_av.calls == [(ext, data)]
    assert lib.lookup_many([record.path]) == {record.path: record}
    assert len(fake_av.calls) == 1


def test_real_wav_metadata_when_pyav_is_installed(tmp_path):
    pytest.importorskip('av')
    lib = MediaLibrary(tmp_path / 'memory')
    assert lib.import_bytes(_wav()).duration_seconds == pytest.approx(0.25)


def test_audio_duration_fallback_and_fail_closed(tmp_path, fake_av):
    stream = fake_av.streams.audio[0]
    stream.duration = None
    assert inspect_media(_wav()).duration_seconds == 0.5
    lib = MediaLibrary(tmp_path / 'memory', max_audio_seconds=1)
    for value in (None, 0, -1, float('nan'), float('inf'), 1000001):
        fake_av.duration = value
        with pytest.raises(MediaError):
            lib.import_bytes(_wav())
    fake_av.duration = 1000000
    fake_av.streams.audio = []
    with pytest.raises(MediaError):
        lib.import_bytes(_wav())
    fake_av.streams.audio = [stream]
    for value in (0, -1, float('nan'), float('inf'), 8001):
        stream.duration = value
        with pytest.raises(MediaError):
            lib.import_bytes(_wav())
    assert not lib.root.exists()


def test_lazy_audio_dependency_and_broken_demuxer(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, 'av', None)
    lib = MediaLibrary(tmp_path / 'memory')
    assert lib.import_bytes(_png()).mime == 'image/png'
    with pytest.raises(MediaError, match='metadata'):
        lib.import_bytes(_wav())

    def broken(*args, **kwargs):
        raise RuntimeError('leaked input')

    monkeypatch.setitem(sys.modules, 'av', SimpleNamespace(open=broken))
    with pytest.raises(MediaError) as exc:
        lib.import_bytes(_wav())
    assert 'leaked' not in str(exc.value)


@pytest.mark.parametrize('data', [b'', b'unknown', b'#!SILK_V3', b'ID3', b'\xff\xe0\0\0', b'\xff\xf1\x50\x80\xff\xff\xfc',
                                  b'RIFF\0\0\0\0WEBP', b'\xff\xd8\xff\xc0\0\0\xff\xd9', b'GIF89a',
                                  _png(0, 1), _png()[:29] + b'bad!' + _png()[33:], b'#!AMR\n', b'#!AMR-WB\n\x04',
                                  b'OggS\0', b'fLaC', _MP3[:-1], _wav()[:-1], b'FORM\0\0\0\x04AIFF'])
def test_reject_malformed_before_publication(tmp_path, fake_av, data):
    lib = MediaLibrary(tmp_path / 'memory')
    with pytest.raises(MediaError):
        lib.import_bytes(data)
    assert not lib.root.exists() and not fake_av.calls


def test_byte_and_pixel_limits_before_processing(tmp_path, fake_av):
    lib = MediaLibrary(tmp_path / 'memory', max_image_bytes=len(_png()), max_image_pixels=6,
                       max_audio_bytes=len(_wav()) - 1)
    assert lib.import_bytes(_png()).width == 3
    with pytest.raises(MediaError, match='image too large'):
        lib.import_bytes(_png() + b'!')
    with pytest.raises(MediaError, match='dimensions'):
        inspect_media(_png(100000, 100000))
    with pytest.raises(MediaError, match='dimensions'):
        inspect_media(_png(), max_image_pixels=5)
    with pytest.raises(MediaError):
        lib.import_bytes(_wav())
    assert not fake_av.calls


def test_bounded_file_read_even_if_size_changes(tmp_path, monkeypatch):
    source = tmp_path / 'external'
    source.write_bytes(_png())
    lib = MediaLibrary(tmp_path / 'memory', max_image_bytes=256, max_audio_bytes=256)
    reads = []
    original = media._open_at

    @contextmanager
    def growing(*args):
        with original(*args) as real:
            def read(count):
                reads.append(count)
                return real.read(count) + b'!'
            yield SimpleNamespace(fileno=real.fileno, read=read)

    monkeypatch.setattr(media, '_open_at', growing)
    with pytest.raises(MediaError, match='changed'):
        lib.import_file(source)
    assert reads == [len(_png()) + 1]
    source.write_bytes(bytes(257))
    with pytest.raises(MediaError, match='size'):
        lib.import_file(source)
    assert len(reads) == 1


def test_smaller_category_limit_rejects_after_header(tmp_path, monkeypatch):
    path = tmp_path / 'not-a-wav.wav'
    path.write_bytes(_png())
    lib = MediaLibrary(tmp_path / 'memory', max_image_bytes=32)
    original = media._open_at
    reads = []

    @contextmanager
    def traced(*args):
        with original(*args) as handle:
            def read(n):
                reads.append(n)
                return handle.read(n)
            yield SimpleNamespace(fileno=handle.fileno, read=read)

    monkeypatch.setattr(media, '_open_at', traced)
    with pytest.raises(MediaError, match='size'):
        lib.import_file(path)
    assert reads == [12]


def test_hash_date_dedupe_append_only_private_index(tmp_path):
    root = tmp_path / 'memory'
    ticks = iter([0, 86400, 172800])
    lib = MediaLibrary(root, clock=lambda: next(ticks))
    external = tmp_path / 'private-user-text-rkey-credentials.jpeg'
    external.write_bytes(_png())
    first = lib.import_file(external, source='qq')
    digest = hashlib.sha256(_png()).hexdigest()
    assert first.path == f'media/1970-01-01/{digest}.png'
    assert first.sha256 == digest and (root / first.path).read_bytes() == _png()
    before = lib.index_path.read_bytes()
    assert before.endswith(b'\n') and len(before.splitlines()) == 1
    assert json.loads(before) == asdict(first) == {
        'ts': 0, 'path': first.path, 'sha256': digest, 'kind': 'image', 'mime': 'image/png',
        'size': len(_png()), 'width': 3, 'height': 2, 'duration_seconds': None, 'source': 'qq',
    }
    assert lib.import_bytes(_png()) == first
    assert lib.index_path.read_bytes() == before
    assert not (lib.root / '1970-01-02').exists()
    other = lib.import_bytes(_GIF)
    after = lib.index_path.read_bytes()
    assert after.startswith(before) and len(after.splitlines()) == 2
    assert json.loads(after[len(before):]) == asdict(other)
    assert lib.lookup_many([first.path, other.path, first.path]) == {first.path: first, other.path: other}
    restricted = MediaLibrary(root, max_image_pixels=1)
    assert restricted.lookup_many([first.path, other.path]) == {other.path: other}
    for source in ('https://host/?rkey=abc', 'data:image/png;base64,AAAA', 'private-user-text', 'qq\n'):
        with pytest.raises(MediaError):
            lib.import_bytes(_png(), source=source)
    assert lib.index_path.read_bytes() == after
    assert not any(token in after for token in (b'rkey', b'credentials', b'private', b'base64', b'https:'))


def test_concurrent_import_from_independent_instances(tmp_path):
    root = tmp_path / 'memory'

    def store(i):
        return MediaLibrary(root, clock=lambda: i * 86400).import_bytes(_png())

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(store, range(12)))
    assert len(set(results)) == 1
    assert list(root.rglob('*.png')) == [root / results[0].path]
    assert not list(root.rglob('*.tmp'))
    assert len((root / 'media/index.jsonl').read_bytes().splitlines()) == 1


def test_no_io_for_construction_empty_or_unsafe_lookups(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail('unexpected filesystem access')

    with monkeypatch.context() as patch:
        patch.setattr(media, '_directory', fail)
        patch.setattr(os, 'open', fail)
        patch.setattr(os, 'stat', fail)
        lib = MediaLibrary(tmp_path / 'memory')
        assert lib.lookup_many([]) == {}
        assert lib.lookup_many(iter(())) == {}
        assert lib.lookup_many(['https://bad', 'media/../../file', 'data:image/png;base64,AAA']) == {}


def test_corrupt_and_missing_index_are_nonfatal(tmp_path, monkeypatch):
    lib = MediaLibrary(tmp_path / 'memory', clock=lambda: 0)
    record = lib.import_bytes(_png())
    original = lib.index_path.read_bytes()
    lib.index_path.unlink()
    assert lib.lookup_many([record.path]) == {}
    assert lib.read(record.path).sha256 == record.sha256
    bad = [dict(asdict(record), **change) for change in (
        {'path': 'media/../../outside'}, {'sha256': '0' * 64}, {'width': True}, {'source': 'untrusted'},
        {'mime': 'image/gif'}, {'height': -5}, {'duration_seconds': float('nan')}, {'extra': 'secret'},
    )]
    damaged = b'\xff\n' + bytes(5000) + b'\n' + b''.join(json.dumps(r).encode() + b'\n' for r in bad)
    lib.index_path.write_bytes(damaged)
    assert lib.lookup_many([record.path]) == {}
    lib.index_path.write_bytes(damaged + original + b'{unfinished')
    with monkeypatch.context() as patch:
        patch.setattr(media, '_read_file', lambda *args: pytest.fail('index lookup opened media'))
        assert lib.lookup_many([record.path]) == {record.path: record}
    second = lib.import_bytes(_GIF)
    assert lib.index_path.read_bytes().startswith(damaged + original + b'{unfinished\n')
    assert lib.lookup_many([second.path]) == {second.path: second}


def test_external_import_only_and_library_reads(tmp_path):
    root = tmp_path / 'memory'
    lib = MediaLibrary(root)
    outside = tmp_path / 'outside.png'
    outside.write_bytes(_GIF)
    with pytest.raises(MediaError):
        lib.read(outside)
    imported = lib.import_file(outside)
    for ref in (imported.path, 'memory/' + imported.path, root / imported.path):
        assert lib.read_bytes(ref) == _GIF
    raw = lib.root / 'image.mp3'
    raw.write_bytes(_png())
    assert lib.read('media/image.mp3').mime == 'image/png'
    for ref in ('outside.png', 'media/../../outside.png', 'media/../media/image.mp3',
                r'media\..\..\outside.png', 'media/index.jsonl', lib.root, root / 'media-other' / 'file'):
        with pytest.raises(MediaError):
            lib.read(ref)


@pytest.mark.parametrize('value', ['http://host/path', 'file:///C:/media/image', 'DATA:image/png;base64,a',
                                   'media/image:stream', 'media/NUL.png', '//host/share/file',
                                   r'\\server\share\image.png', r'\\?\C:\image.png', 'media/image?rkey=x',
                                   'media/.. /outside', 'media/../outside', 'media/\0file'])
def test_unsafe_inputs_do_not_reach_filesystem(tmp_path, monkeypatch, value):
    lib = MediaLibrary(tmp_path / 'memory')
    monkeypatch.setattr(media, '_directory', lambda *args, **kw: pytest.fail('unsafe path accessed'))
    for method in (lib.import_file, lib.read):
        with pytest.raises(MediaError) as exc:
            method(value)
        assert value not in str(exc.value)


def _symlink(link, target):
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (NotImplementedError, OSError):
        pytest.skip('symlink creation unavailable')


def test_direct_and_import_reject_linked_files_and_parents(tmp_path):
    lib = MediaLibrary(tmp_path / 'memory')
    lib.root.mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    file = outside / 'sample'
    file.write_bytes(_png())
    _symlink(lib.root / 'link', file)
    _symlink(lib.root / 'parent', outside)
    for path in (lib.root / 'link', lib.root / 'parent' / 'sample'):
        with pytest.raises(MediaError):
            lib.read(path)
        with pytest.raises(MediaError):
            lib.import_file(path)
    assert not lib.index_path.exists()


@pytest.mark.parametrize('part', ['memory', 'media', '1970-01-01', 'target', 'index.jsonl'])
def test_no_publication_through_links(tmp_path, part):
    lib = MediaLibrary(tmp_path / 'memory', clock=lambda: 0)
    digest = hashlib.sha256(_png()).hexdigest()
    ref = f'media/1970-01-01/{digest}.png'
    paths = {'memory': lib.memory_dir, 'media': lib.root, '1970-01-01': lib.root / '1970-01-01',
             'target': lib.memory_dir / ref, 'index.jsonl': lib.index_path}
    link = paths[part]
    link.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / 'outside'
    if part in ('target', 'index.jsonl'):
        outside.write_bytes(b'untouched')
    else:
        outside.mkdir()
    _symlink(link, outside)
    with pytest.raises(MediaError):
        lib.import_bytes(_png())
    assert lib.lookup_many([ref]) == {}
    if outside.is_dir():
        assert not list(outside.iterdir())
    else:
        assert outside.read_bytes() == b'untouched'


def test_hardlinks_and_reparse_attribute(tmp_path):
    with pytest.raises(MediaError):
        media._plain(SimpleNamespace(st_mode=0o100600, st_file_attributes=0x400))
    lib = MediaLibrary(tmp_path / 'memory')
    lib.root.mkdir(parents=True)
    original = tmp_path / 'original'
    original.write_bytes(_png())
    os.link(original, lib.index_path)
    with pytest.raises(MediaError):
        lib.import_bytes(_png())
    assert original.read_bytes() == _png()


def test_conflicting_target_never_overwritten(tmp_path):
    lib = MediaLibrary(tmp_path / 'memory', clock=lambda: 0)
    record = lib.import_bytes(_png())
    target = lib.memory_dir / record.path
    target.write_bytes(_png(2, 3))
    original_index = lib.index_path.read_bytes()
    with pytest.raises(MediaError):
        lib.import_bytes(_png())
    with pytest.raises(MediaError, match='mismatch'):
        lib.read(record.path)
    assert target.read_bytes() == _png(2, 3)
    assert lib.index_path.read_bytes() == original_index
