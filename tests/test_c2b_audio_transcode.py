"""Offline C2b Stage 1 contract tests for ``app.media.audio_to_wav(data: bytes) -> bytes``.

Scope: the in-memory AMR -> WAV normalisation used by the QQ ``record`` path.
Everything here is offline: no network, no LLM, no embedding, no real ``memory/``
or ``data/``, and no transcode artefact may ever reach the filesystem.

PyAV is replaced by a controlled double for every AMR and failure case, and every
assertion checks the produced PCM (never merely the presence of a WAV header).
The only exceptions are the stdlib WAV/PCM round trip (which must work with the
real decoder whenever the implementation needs one) and the ``integration``
marked real AMR sample, which is skipped by the default verification command.
"""

from __future__ import annotations

import builtins
import io
import os
import struct
import sys
import wave
from fractions import Fraction
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

from app import media
from app.media import MediaError

try:  # numpy is a runtime dependency; the double only needs it for to_ndarray().
    import numpy as _numpy
except ImportError:  # pragma: no cover - defensive, requirements.txt pins numpy
    _numpy = None

_CANARY = b'C2BCANARY'
# C1 framing rules (app.media._check_audio): frame length includes the mode byte.
_AMR_SIZES = {False: (13, 14, 16, 18, 20, 21, 27, 32, 6),
              True: (18, 24, 33, 37, 41, 47, 51, 59, 61, 6)}
_AMR_MODE = {False: 7, True: 0}


def _to_wav(data):
    function = getattr(media, 'audio_to_wav', None)
    assert callable(function), 'app.media.audio_to_wav(data: bytes) -> bytes is not implemented'
    return function(data)


def _pcm(frames, channels=1, offset=0):
    """Deterministic, non-zero interleaved s16 samples (never an all-zero stub)."""
    values = [((index * 37 + 11 + offset) % 4096) - 2048 for index in range(frames * channels)]
    return struct.pack('<%dh' % len(values), *values)


def _wav(pcm, *, channels=1, framerate=8000, sampwidth=2):
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(sampwidth)
        handle.setframerate(framerate)
        handle.writeframes(pcm)
    return buffer.getvalue()


def _chunks(data):
    assert type(data) is bytes, 'audio_to_wav must return bytes'
    assert data[:4] == b'RIFF' and data[8:12] == b'WAVE', 'missing RIFF/WAVE header'
    assert struct.unpack('<I', data[4:8])[0] + 8 == len(data), 'RIFF size must cover the whole file'
    pos, found = 12, {}
    while pos < len(data):
        tag = data[pos:pos + 4]
        size = struct.unpack('<I', data[pos + 4:pos + 8])[0]
        assert pos + 8 + size <= len(data), 'truncated RIFF chunk'
        found[tag] = data[pos + 8:pos + 8 + size]
        pos += 8 + size + (size & 1)
    assert pos == len(data), 'trailing bytes after the last RIFF chunk'
    return found


def _read_wav(data):
    """Parse the produced WAV and return header fields plus the raw PCM payload."""
    chunks = _chunks(data)
    assert b'fmt ' in chunks and b'data' in chunks, 'a WAV needs both fmt and data chunks'
    with wave.open(io.BytesIO(data), 'rb') as handle:
        channels = handle.getnchannels()
        sampwidth = handle.getsampwidth()
        framerate = handle.getframerate()
        frames = handle.getnframes()
        pcm = handle.readframes(frames)
    assert len(chunks[b'data']) == frames * channels * sampwidth, 'data chunk must hold every frame'
    assert pcm == chunks[b'data'], 'stdlib and manual chunk reads must agree'
    return SimpleNamespace(channels=channels, sampwidth=sampwidth, framerate=framerate, frames=frames, pcm=pcm)


def _amr(*, wide=False, frames=3, canary=_CANARY):
    """Structurally valid AMR-NB/AMR-WB bytes that carry a canary inside the payload."""
    header = b'#!AMR-WB\n' if wide else b'#!AMR\n'
    size = _AMR_SIZES[wide][_AMR_MODE[wide]]
    body = bytes([_AMR_MODE[wide] << 3])
    padding = (canary * size)[:size - 1].ljust(size - 1, b'\0')
    return header + (body + padding) * frames


class _Plane:
    def __init__(self, data):
        self._data = bytes(data)
        self.updated = 0

    def __bytes__(self):
        return self._data

    def __len__(self):
        return len(self._data)

    def __getitem__(self, item):
        return self._data[item]

    @property
    def buffer(self):
        return memoryview(self._data)

    def to_bytes(self):
        return self._data

    def update(self, data=None):
        self.updated += 1


class _Frame:
    """A packed s16 PyAV-shaped audio frame; every access path returns the same PCM."""

    def __init__(self, pcm, *, sample_rate=8000, channels=1, pts=0):
        self._pcm = bytes(pcm)
        self.planes = [_Plane(self._pcm)]
        self.sample_rate = self.rate = sample_rate
        self.channels = channels
        self.samples = len(self._pcm) // (2 * channels)
        self.pts = self.dts = pts
        self.time_base = Fraction(1, sample_rate)
        self.format = SimpleNamespace(name='s16', bytes=2, bits=16, is_planar=False)
        self.layout = SimpleNamespace(name='mono' if channels == 1 else 'stereo',
                                      nb_channels=channels, channels=channels)

    def __bytes__(self):
        return self._pcm

    def to_bytes(self):
        return self._pcm

    def to_ndarray(self, **kwargs):
        if _numpy is None:
            pytest.fail('numpy is required by the PyAV double')
        return _numpy.frombuffer(self._pcm, dtype='<i2').reshape(-1, self.channels)

    def reformat(self, *args, **kwargs):
        # The double never resamples: the contract keeps the decoded PCM as-is.
        return self


class _Packet:
    def __init__(self, frames, stream):
        self.frames = list(frames)
        self.stream = stream
        self.pts = self.dts = 0
        self.duration = sum(frame.samples for frame in self.frames)
        self.time_base = stream.time_base

    def decode(self):
        return list(self.frames)


class _Stream:
    def __init__(self, frames, *, sample_rate, channels):
        self.frames = list(frames)
        self.type = 'audio'
        self.sample_rate = self.rate = sample_rate
        self.channels = channels
        self.time_base = Fraction(1, sample_rate)
        self.duration = sum(frame.samples for frame in self.frames)
        self.format = self.frames[0].format
        self.layout = self.frames[0].layout
        self.codec_context = SimpleNamespace(
            name='amr', sample_rate=sample_rate, channels=channels, layout=self.layout,
            format=self.format, time_base=self.time_base,
            decode=lambda packet=None: list(packet.frames) if packet is not None else list(self.frames))


class _Container:
    def __init__(self, frames, *, sample_rate, channels, failure=None):
        self.streams = SimpleNamespace(audio=[_Stream(frames, sample_rate=sample_rate, channels=channels)],
                                       video=[])
        self._frames = list(frames)
        self._failure = failure
        self.duration = int(sum(frame.samples for frame in self._frames) / sample_rate * 1_000_000)
        self.used = False
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False

    def close(self):
        self.closed = True

    def _check(self):
        self.used = True
        if self._failure is not None:
            raise self._failure

    def decode(self, *args, **kwargs):
        self._check()
        return iter(list(self._frames))

    def demux(self, *args, **kwargs):
        self._check()
        return iter([_Packet(self._frames, self.streams.audio[0])])


class _Resampler:
    def __init__(self, *args, **kwargs):
        self.calls = []

    def resample(self, frame=None):
        self.calls.append(frame)
        return [] if frame is None else [frame]


class _Fifo:
    def __init__(self, *args, **kwargs):
        self._frames = []

    def write(self, frame):
        self._frames.append(frame)

    def read(self, samples=None):
        frames, self._frames = self._frames, []
        return frames


def _from_ndarray(array, *, format='s16', layout='mono'):
    channels = 1 if layout == 'mono' else 2
    pcm = _numpy.ascontiguousarray(array).astype('<i2').tobytes()
    return _Frame(pcm, channels=channels)


def _install_fake_av(monkeypatch, *, frames=(), sample_rate=8000, channels=1,
                     open_error=None, decode_error=None):
    calls, containers = [], []

    def open(*args, **kwargs):
        source = args[0] if args else kwargs.get('file', kwargs.get('buffer'))
        payload = source.getvalue() if hasattr(source, 'getvalue') else bytes(source)
        calls.append(SimpleNamespace(payload=payload, format=kwargs.get('format'),
                                     mode=kwargs.get('mode'), options=kwargs.get('options')))
        if open_error is not None:
            raise open_error
        container = _Container(frames, sample_rate=sample_rate, channels=channels, failure=decode_error)
        containers.append(container)
        return container

    # ``audio_to_wav`` imports the resampler from ``av.audio.resampler``.  Register that
    # exact module path as well as the historical top-level double so an import-path
    # regression cannot be misreported as an AMR decoder failure.
    resampler_module = ModuleType('av.audio.resampler')
    resampler_module.AudioResampler = _Resampler
    audio_module = ModuleType('av.audio')
    audio_module.__path__ = []
    audio_module.resampler = resampler_module
    module = ModuleType('av')
    module.__path__ = []
    module.audio = audio_module
    module.open = open
    module.time_base = 1_000_000
    module.AudioResampler = _Resampler
    module.AudioFifo = _Fifo
    module.AudioFrame = SimpleNamespace(from_ndarray=_from_ndarray)
    monkeypatch.setitem(sys.modules, 'av', module)
    monkeypatch.setitem(sys.modules, 'av.audio', audio_module)
    monkeypatch.setitem(sys.modules, 'av.audio.resampler', resampler_module)
    return SimpleNamespace(calls=calls, containers=containers)


def _forbid_av(monkeypatch):
    def open(*args, **kwargs):
        pytest.fail('PyAV must not be reached for formats that magic sniffing cannot decode')

    monkeypatch.setitem(sys.modules, 'av', SimpleNamespace(open=open, time_base=1_000_000))


@pytest.fixture
def no_disk(tmp_path, monkeypatch):
    """audio_to_wav must stay in memory: fail on any file open and on any leftover file."""
    def forbidden(*args, **kwargs):
        pytest.fail('audio_to_wav must not touch the filesystem')

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(builtins, 'open', forbidden)
    monkeypatch.setattr(io, 'open', forbidden)
    monkeypatch.setattr(os, 'open', forbidden)
    return tmp_path


@pytest.mark.parametrize(('channels', 'framerate', 'frames'),
                         [(1, 8000, 400), (2, 16000, 300), (1, 44100, 128)])
def test_wav_round_trip_preserves_header_and_pcm(no_disk, channels, framerate, frames):
    pcm = _pcm(frames, channels)
    out = _to_wav(_wav(pcm, channels=channels, framerate=framerate))
    result = _read_wav(out)
    assert (result.channels, result.sampwidth, result.framerate, result.frames) == (channels, 2, framerate, frames)
    assert result.pcm == pcm, 'PCM content must survive, a WAV header alone is not enough'
    assert media.sniff_media(out).mime == 'audio/wav'
    assert list(no_disk.iterdir()) == []


@pytest.mark.parametrize(('wide', 'sample_rate'), [(False, 8000), (True, 16000)],
                         ids=['amr-nb', 'amr-wb'])
def test_amr_is_transcoded_to_wav_in_memory(no_disk, monkeypatch, wide, sample_rate):
    data = _amr(wide=wide)
    frames = [_Frame(_pcm(160, offset=index * 1000), sample_rate=sample_rate, pts=index * 160)
              for index in range(3)]
    fake = _install_fake_av(monkeypatch, frames=frames, sample_rate=sample_rate)

    out = _to_wav(data)
    result = _read_wav(out)

    assert out != data, 'AMR must be normalised, never passed through'
    assert (result.channels, result.sampwidth, result.framerate) == (1, 2, sample_rate)
    assert result.frames == 480
    assert result.pcm == b''.join(frame.to_bytes() for frame in frames), 'frame order and PCM must be preserved'
    assert media.sniff_media(out).mime == 'audio/wav'
    assert fake.calls and all(call.payload == data for call in fake.calls)
    assert all(call.format in (None, 'amr') for call in fake.calls), 'the container format must come from the magic'
    assert any(container.used for container in fake.containers), 'the AMR payload must really be decoded'
    assert list(no_disk.iterdir()) == []


def test_stereo_payload_keeps_interleaved_pcm(no_disk, monkeypatch):
    data = _amr(wide=True)
    first, second = _pcm(100, 2, 0), _pcm(100, 2, 1000)
    frames = [_Frame(first, sample_rate=16000, channels=2), _Frame(second, sample_rate=16000, channels=2)]
    _install_fake_av(monkeypatch, frames=frames, sample_rate=16000, channels=2)

    result = _read_wav(_to_wav(data))
    assert (result.channels, result.sampwidth, result.framerate, result.frames) == (2, 2, 16000, 200)
    assert result.pcm == first + second
    assert list(no_disk.iterdir()) == []


def test_missing_pyav_fails_closed(monkeypatch):
    monkeypatch.setitem(sys.modules, 'av', None)
    data = _amr()
    with pytest.raises(MediaError) as exc:
        _to_wav(data)
    assert str(exc.value) == 'audio metadata unavailable', 'missing PyAV must keep the C1 fail-closed wording'
    assert _CANARY.decode() not in str(exc.value), 'the rejection must not leak input bytes'


@pytest.mark.parametrize('stage', ['open', 'decode'])
def test_broken_demuxer_or_decoder_is_wrapped(monkeypatch, stage):
    data = _amr()
    frames = [_Frame(_pcm(160), sample_rate=8000)]
    if stage == 'open':
        fake = _install_fake_av(monkeypatch, frames=frames, open_error=RuntimeError('leaked input'))
    else:
        fake = _install_fake_av(monkeypatch, frames=frames, decode_error=RuntimeError('leaked input'))
    with pytest.raises(MediaError) as exc:
        _to_wav(data)
    assert 'leaked' not in str(exc.value)
    assert _CANARY.decode() not in str(exc.value)
    assert len(fake.calls) == 1, 'the supported AMR magic must reach av.open'
    assert fake.calls[0].payload == data, 'av.open must receive the original in-memory payload'
    if stage == 'open':
        assert fake.containers == [], 'an av.open failure must not fabricate a container'
    else:
        assert len(fake.containers) == 1, 'the decoder failure must come from the opened container'
        container = fake.containers[0]
        assert container.used, 'the failure must occur after entering container decoding'
        assert container.closed, 'the opened container must be closed on decoder failure'


@pytest.mark.parametrize('data', [
    b'#!SILK_V3' + bytes(16),
    b'\x02#!SILK_V3' + bytes(16),
    b'SILK' + bytes(16),
    b'\x02SILK_V3' + bytes(16),
    b'',
    b'#!AMR',
    b'#!AMR-WB',
    b'not-audio-at-all',
    b'PK\x03\x04' + bytes(16),
    b'\x02' + bytes(16),
], ids=['silk', 'silk-qq-prefix', 'silk-bare', 'silk-qq-bare', 'empty', 'amr-truncated', 'amr-wb-truncated',
        'unknown', 'zip', 'qq-prefix-only'])
def test_undecodable_magic_never_reaches_pyav(monkeypatch, data):
    _forbid_av(monkeypatch)
    with pytest.raises(MediaError):
        _to_wav(data)


def test_image_input_is_never_transcoded(monkeypatch):
    _install_fake_av(monkeypatch, frames=[_Frame(_pcm(160), sample_rate=8000)])
    with pytest.raises(MediaError):
        _to_wav(b'\x89PNG\r\n\x1a\n' + bytes(32))


def _encode_amr(av, codec, rate):
    """Build a real in-memory AMR sample; return None when this build has no encoder."""
    try:
        av.Codec(codec, 'w')
    except av.codec.codec.UnknownCodecError:
        return None

    buffer = io.BytesIO()
    with av.open(buffer, 'w', format='amr') as container:
        stream = container.add_stream(codec, rate=rate)
        stream.layout = 'mono'
        samples = _numpy.arange(rate // 10, dtype='<i2').reshape(1, -1) * 8
        frame = av.AudioFrame.from_ndarray(samples, format='s16', layout='mono')
        frame.sample_rate = rate
        for packet in stream.encode(frame):
            container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    sample = buffer.getvalue()
    assert sample, 'AMR encoder produced no output'
    return sample


_AMR_ENCODERS = (('amr_nb', 8000), ('libopencore_amrnb', 8000), ('amr_wb', 16000),
                 ('libopencore_amrwb', 16000), ('libvo_amrwbenc', 16000))


def _amr_sample(av):
    for codec, rate in _AMR_ENCODERS:
        sample = _encode_amr(av, codec, rate)
        if sample is not None:
            return sample, rate
    pytest.skip('this PyAV build exposes no in-memory AMR encoder')


class _UnknownCodecError(ValueError):
    pass


def test_amr_sample_skips_only_after_all_encoder_probes_fail():
    av = MagicMock()
    av.codec.codec.UnknownCodecError = _UnknownCodecError
    av.Codec.side_effect = _UnknownCodecError
    with pytest.raises(pytest.skip.Exception, match='no in-memory AMR encoder'):
        _amr_sample(av)
    assert av.Codec.call_args_list == [call(codec, 'w') for codec, _ in _AMR_ENCODERS]
    av.open.assert_not_called()


@pytest.mark.parametrize('stage', ['probe', 'frame', 'encode', 'flush', 'mux', 'close', 'empty'])
def test_amr_sample_does_not_hide_encoder_failures(stage):
    av = MagicMock()
    av.codec.codec.UnknownCodecError = _UnknownCodecError
    error = ValueError(stage)
    av.Codec.side_effect = [_UnknownCodecError(), error if stage == 'probe' else object()]
    context = av.open.return_value
    container = context.__enter__.return_value
    stream = container.add_stream.return_value
    make_frame = av.AudioFrame.from_ndarray
    if stage == 'frame':
        make_frame.side_effect = error
    elif stage == 'encode':
        stream.encode.side_effect = error
    elif stage == 'flush':
        stream.encode.side_effect = [[], error]
    elif stage == 'mux':
        stream.encode.return_value = [object()]
        container.mux.side_effect = error
    elif stage == 'close':
        context.__exit__.side_effect = error

    if stage == 'empty':
        with pytest.raises(AssertionError, match='produced no output'):
            _amr_sample(av)
    else:
        with pytest.raises(ValueError) as exc:
            _amr_sample(av)
        assert exc.value is error
    assert av.Codec.call_args_list == [call(codec, 'w') for codec, _ in _AMR_ENCODERS[:2]]
    if stage == 'probe':
        av.open.assert_not_called()
        return
    context.__exit__.assert_called_once()
    container.add_stream.assert_called_once_with('libopencore_amrnb', rate=8000)
    assert stream.layout == 'mono'
    samples, = make_frame.call_args.args
    assert samples.shape == (1, 800) and samples.dtype == _numpy.int16
    assert make_frame.call_args.kwargs == {'format': 's16', 'layout': 'mono'}
    if stage != 'frame':
        assert make_frame.return_value.sample_rate == 8000


@pytest.mark.integration
def test_real_amr_sample_decodes_through_pyav():
    import av

    sample, rate = _amr_sample(av)
    assert media.sniff_media(sample).mime in ('audio/amr', 'audio/amr-wb')
    result = _read_wav(_to_wav(sample))
    assert (result.channels, result.framerate) == (1, rate)
    assert result.sampwidth == 2 and result.frames > 0
    assert any(result.pcm), 'decoded PCM must not be an empty stub'
