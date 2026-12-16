"""C4' host media boundaries: offline backends and a real, isolated MediaLibrary."""

import base64
import hashlib
import io
import json
import logging
import struct
import sys
import wave
import zlib
from contextlib import nullcontext
from dataclasses import asdict
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.capabilities import MEDIA_DESCRIBE, MEDIA_OUT_IMAGE, MEDIA_OUT_TTS
from app.config import MediaCfg
from app.media import MediaLibrary
from app.media_service import MediaService, MediaServiceError
from app.mod_host import BackendRegistry


_PORTS = {'describe': MEDIA_DESCRIBE, 'render': MEDIA_OUT_IMAGE, 'speak': MEDIA_OUT_TTS}
_MARKER = 'private-original-' + 'c4-test'
_SECRET = 'sk-' + 'privateTestValue' * 2
_URL = 'https://example.invalid/file?' + 'rkey' + '=' + _SECRET


def _png():
    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data))

    header = struct.pack('>IIBBBBB', 2, 1, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header)
            + chunk(b'tEXt', b'note\0' + _MARKER.encode() + b'x' * 1024)
            + chunk(b'IDAT', zlib.compress(bytes(7))) + chunk(b'IEND', b''))


def _wav():
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as audio:
        audio.setparams((1, 1, 8000, 0, 'NONE', 'not compressed'))
        audio.writeframes(_MARKER.encode().ljust(16000, b'\0'))
    return buf.getvalue()


@pytest.fixture
def sandbox(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.DEBUG)
    stream = SimpleNamespace(duration=16000, time_base=Fraction(1, 8000))
    container = SimpleNamespace(streams=SimpleNamespace(audio=[stream], video=[]))
    monkeypatch.setitem(sys.modules, 'av', SimpleNamespace(open=lambda *a, **kw: nullcontext(container)))

    def setup(port, backend, **limits):
        # Keep library defaults permissive so it cannot mask missing service limits.
        library = MediaLibrary(tmp_path / 'memory', clock=lambda: 0)
        config = SimpleNamespace(media=MediaCfg(enabled=True, **limits), mod_host=SimpleNamespace(enabled=True))
        registry = BackendRegistry()
        assert registry.register(_PORTS[port], lambda: backend)
        service = MediaService(config=config, registry=registry, library_factory=lambda: library)
        return getattr(service, port), library

    return setup


def _assert_clean(text):
    for forbidden in (_SECRET, _MARKER, 'rkey' + '=', 'base64,',
                      base64.b64encode(_png()).decode()[:32], base64.b64encode(_wav()).decode()[:32]):
        assert forbidden not in text


@pytest.mark.parametrize('port,case,limits', [
    ('render', 'text', {}), ('speak', 'text', {}),
    ('render', 'forged', {}), ('speak', 'forged', {}),
    ('render', 'audio', {}), ('speak', 'image', {}),
    ('render', 'image', {'max_image_bytes': 1024}),
    ('render', 'image', {'max_image_pixels': 1}),
    ('speak', 'audio', {'max_audio_bytes': 1024}),
    ('speak', 'audio', {'max_audio_seconds': 1}),
    ('render', 'error', {}), ('speak', 'error', {}),
])
def test_rejects_unsafe_output_before_storage(sandbox, tmp_path, caplog, port, case, limits):
    def generate(prompt):
        if case == 'error':
            raise RuntimeError(f'{_URL} {_MARKER} {base64.b64encode(_png()).decode()}')
        if case == 'forged':
            magic = b'RIFF' if port == 'speak' else b'\x89PNG\r\n\x1a\n'
            return magic + _MARKER.encode()
        return {'text': _URL, 'image': _png(), 'audio': _wav()}[case]

    backend = Mock(side_effect=generate)
    call, _ = sandbox(port, backend, **limits)
    with pytest.raises(MediaServiceError) as caught:
        call('sample')
    backend.assert_called_once_with('sample')
    _assert_clean(str(caught.value) + caplog.text)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert not [p for p in tmp_path.rglob('*') if p.is_file()]


def test_describe_never_forwards_untrusted_refs(sandbox, tmp_path, caplog):
    backend = Mock(return_value='unexpected')
    describe, library = sandbox('describe', backend)
    outside = tmp_path / 'outside.png'
    outside.write_bytes(_png())
    archived = library.import_qq_record(_png())
    assert library.is_archived(archived)
    encoded = base64.b64encode(_png()).decode()
    for ref in (str(outside), 'media/../../outside.png', _URL, encoded, 'data:image/png;base64,' + encoded, archived):
        with pytest.raises(MediaServiceError) as caught:
            describe(ref)
        _assert_clean(str(caught.value))
    backend.assert_not_called()
    _assert_clean(caplog.text)


@pytest.mark.parametrize('port,make_data,ext', [('render', _png, 'png'), ('speak', _wav, 'wav')])
def test_duplicate_output_only_stores_original_and_metadata(sandbox, tmp_path, caplog, port, make_data, ext):
    data = make_data()
    backend = Mock(return_value=data)
    call, library = sandbox(port, backend)
    digest = hashlib.sha256(data).hexdigest()
    ref = f'media/1970-01-01/{digest}.{ext}'
    assert call('first') == ref
    assert call('second') == ref
    assert backend.call_count == 2
    original = library.memory_dir / ref
    assert original.read_bytes() == data
    index = library.index_path.read_text(encoding='utf-8')
    assert [json.loads(line) for line in index.splitlines()] == [asdict(library.read(ref))]
    _assert_clean(index + caplog.text)
    assert {p for p in tmp_path.rglob('*') if p.is_file()} == {original, library.index_path}
