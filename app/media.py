"""Local, content-addressed media. Only import_file accepts external paths.

References are relative to the injected memory directory. No filesystem access
at construction, no network, and no image decoding in this module. Audio
transcoding (audio_to_wav) is lazy, in-memory and never writes files or index rows.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import re
import secrets
import stat
import threading
import time
import zlib
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from enum import StrEnum
from functools import cache
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, BinaryIO

from app.capabilities import MEDIA_IN_AUDIO, MEDIA_IN_IMAGE, declared_capabilities

if TYPE_CHECKING:
    from app.config import Config, MediaCfg

logger = logging.getLogger(__name__)
_INPUT_CAPABILITIES = {'image': MEDIA_IN_IMAGE, 'audio': MEDIA_IN_AUDIO}

# C2a placeholder texts (v0.3). These are the ONLY definitions: every module must import them
# instead of hardcoding a variant. History rows that carry media are rendered as this text and
# never re-sent as bytes; QQ <face> segments are system emoticon IDs, not image files, so they
# are folded into the user text as this marker without inventing any emoticon semantics.
HISTORY_MEDIA_PLACEHOLDER = '[图片/媒体：历史消息附件未随上下文重发]'
QQ_FACE_PLACEHOLDER = '[QQ表情]'
# C2b placeholder (v0.3). Audio that is degraded or stripped in the current turn renders as this
# text only; it never claims that the audio was heard. Same rule as the C2a constants above:
# import this definition instead of hardcoding a variant.
AUDIO_UNAVAILABLE_PLACEHOLDER = '[语音：未随本轮发送]'
# C2b: audio formats a multimodal main model reads directly from the original bytes. Anything
# else that still passes the gate (e.g. AMR) must be transcoded in memory to WAV before it is
# sent; the decision is made from the indexed mime only, never from the file name.
DIRECT_READ_AUDIO_MIMES = frozenset({
    'audio/wav', 'audio/mpeg', 'audio/aac', 'audio/ogg', 'audio/flac', 'audio/aiff',
})


class MediaRejectionReason(StrEnum):
    DISABLED = 'disabled'
    TOO_MANY_ITEMS = 'too_many_items'
    INVALID_DECLARATION = 'invalid_declaration'
    INPUT_NOT_ALLOWED = 'input_not_allowed'
    CAPABILITY_UNAVAILABLE = 'capability_unavailable'
    UNSUPPORTED_CAPABILITY = 'unsupported_capability'
    INVALID_FILE = 'invalid_file'
    KIND_MISMATCH = 'kind_mismatch'
    IMAGE_BYTES = 'image_bytes'
    IMAGE_PIXELS = 'image_pixels'
    AUDIO_BYTES = 'audio_bytes'
    AUDIO_DURATION = 'audio_duration'


class MediaError(ValueError):
    """A safe rejection reason; never include a path or input bytes."""

    def __init__(self, message: str, *, reason: MediaRejectionReason = MediaRejectionReason.INVALID_FILE):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class MediaFormat:
    kind: str
    mime: str
    ext: str


@dataclass(frozen=True, slots=True)
class MediaInfo:
    kind: str
    mime: str
    size: int
    width: int | None
    height: int | None
    duration_seconds: float | None

    @property
    def ext(self) -> str:
        return _FORMATS[self.mime].ext


@dataclass(frozen=True, slots=True)
class MediaRecord(MediaInfo):
    ts: int
    sha256: str
    path: str
    source: str


@dataclass(frozen=True, slots=True)
class MediaCandidate:
    kind: str
    path: str | Path


@dataclass(frozen=True, slots=True)
class MediaAcceptance:
    index: int
    record: MediaRecord


@dataclass(frozen=True, slots=True)
class MediaRejection:
    index: int
    reason: MediaRejectionReason


@dataclass(frozen=True, slots=True)
class MediaGateResult:
    accepted: tuple[MediaAcceptance, ...] = ()
    rejected: tuple[MediaRejection, ...] = ()


_FORMATS = {mime: MediaFormat(mime.split('/')[0], mime, ext) for mime, ext in (
    ('image/jpeg', 'jpg'), ('image/png', 'png'), ('image/gif', 'gif'), ('image/webp', 'webp'),
    ('audio/wav', 'wav'), ('audio/mpeg', 'mp3'), ('audio/aac', 'aac'), ('audio/ogg', 'ogg'),
    ('audio/flac', 'flac'), ('audio/aiff', 'aiff'), ('audio/amr', 'amr'), ('audio/amr-wb', 'amr'),
)}
_PNG = b'\x89PNG\r\n\x1a\n'
_SOURCES = frozenset({'local', 'cli', 'qq', 'import', 'user', 'assistant'})


def _require(condition: bool, message: str = 'invalid or truncated media', *,
             reason: MediaRejectionReason = MediaRejectionReason.INVALID_FILE) -> None:
    if not condition:
        raise MediaError(message, reason=reason)


def _check_byte_limit(size: int, kind: str, limit: int) -> None:
    reason = MediaRejectionReason.IMAGE_BYTES if kind == 'image' else MediaRejectionReason.AUDIO_BYTES
    _require(size <= limit, f'{kind} too large', reason=reason)


def _le(data: bytes) -> int:
    return int.from_bytes(data, 'little')


def _be(data: bytes) -> int:
    return int.from_bytes(data, 'big')


def _mpeg_type(data: bytes) -> str:
    pos = 0
    if data.startswith(b'ID3'):
        _require(len(data) >= 10 and data[3] in (2, 3, 4) and max(data[6:10]) < 128)
        for byte in data[6:10]:
            pos = pos * 128 + byte
        pos += 10
    head = data[pos:pos + 7]
    _require(len(head) == 7 and head[0] == 255 and head[1] & 0xe0 == 0xe0)
    if head[1] & 0xf6 == 0xf0:  # ADTS: layer 00, unlike MPEG Layer III
        size = (_be(head[3:6]) >> 5) & 0x1fff
        _require((head[2] >> 2) & 15 < 13 and 7 < size <= len(data) - pos)
        return 'audio/aac'
    _require(head[1] & 6 == 2 and head[1] & 24 != 8 and head[2] & 12 != 12)
    bitrate = head[2] >> 4
    _require(0 < bitrate < 15)
    version = (head[1] >> 3) & 3
    rate = (44100, 48000, 32000)[(head[2] >> 2) & 3] >> {3: 0, 2: 1, 0: 2}[version]
    rates = ((32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320) if version == 3 else
             (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160))
    size = (144000 if version == 3 else 72000) * rates[bitrate - 1] // rate + ((head[2] >> 1) & 1)
    _require(pos + size <= len(data))
    return 'audio/mpeg'


def _image_type(prefix: bytes) -> str | None:
    if prefix.startswith(_PNG):
        return 'image/png'
    if prefix.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if prefix.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if prefix.startswith(b'RIFF') and prefix[8:12] == b'WEBP':
        return 'image/webp'
    return None


def sniff_media(data: bytes) -> MediaFormat:
    """Classify by signatures; use inspect_media for structural checks and limits."""
    _require(isinstance(data, bytes))
    image = _image_type(data)
    if image:
        return _FORMATS[image]
    if data.startswith(b'RIFF') and data[8:12] == b'WAVE':
        mime = 'audio/wav'
    elif data.startswith(b'FORM') and data[8:12] in (b'AIFF', b'AIFC'):
        mime = 'audio/aiff'
    elif data.startswith(b'OggS\x00'):
        mime = 'audio/ogg'
    elif data.startswith(b'fLaC'):
        mime = 'audio/flac'
    elif data.startswith(b'#!AMR-WB\n'):
        mime = 'audio/amr-wb'
    elif data.startswith(b'#!AMR\n'):
        mime = 'audio/amr'
    elif data.startswith((b'ID3', b'\xff')):
        mime = _mpeg_type(data)
    else:
        raise MediaError('unknown media format')
    return _FORMATS[mime]


def _png_size(data: bytes) -> tuple[int, int]:
    _require(data[8:16] == b'\0\0\0\rIHDR' and len(data) >= 33)
    width, height = _be(data[16:20]), _be(data[20:24])
    depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
    _require(data[24] in depths.get(data[25], ()) and data[26:28] == b'\0\0' and data[28] <= 1)
    pos, payload = 8, 0
    while pos + 12 <= len(data):
        size, tag = _be(data[pos:pos + 4]), data[pos + 4:pos + 8]
        end = pos + 8 + size
        _require(end + 4 <= len(data) and (tag != b'IHDR' or pos == 8))
        _require(zlib.crc32(data[pos + 4:end]) == _be(data[end:end + 4]))
        if tag == b'IDAT':
            payload += size
        if tag == b'IEND':
            _require(not size and payload > 0 and end + 4 == len(data))
            return width, height
        pos = end + 4
    raise MediaError('incomplete PNG')


def _jpeg_size(data: bytes) -> tuple[int, int]:
    _require(data.endswith(b'\xff\xd9'))
    pos = 2
    dimensions = None
    while pos + 4 <= len(data):
        _require(data[pos] == 255)
        pos += 1
        if data[pos] == 255:  # fill byte
            continue
        marker = data[pos]
        pos += 1
        size = _be(data[pos:pos + 2])
        _require(size >= 2 and pos + size <= len(data) - 2)
        if 0xc0 <= marker <= 0xcf and marker not in (0xc4, 0xc8, 0xcc):
            _require(dimensions is None and size >= 11 and size == 8 + 3 * data[pos + 7])
            dimensions = _be(data[pos + 5:pos + 7]), _be(data[pos + 3:pos + 5])
        if marker == 0xda and dimensions is not None:
            _require(size >= 8 and size == 6 + 2 * data[pos + 2] and pos + size < len(data) - 2)
            return dimensions
        pos += size
    raise MediaError('incomplete JPEG')


def _gif_size(data: bytes) -> tuple[int, int]:
    def table_size(flags: int) -> int:
        return 6 << (flags & 7) if flags & 128 else 0

    _require(len(data) >= 14)
    width, height = _le(data[6:8]), _le(data[8:10])
    pos, frame = 13 + table_size(data[10]), False
    while pos < len(data):
        tag = data[pos]
        if tag == 0x3b:
            _require(frame and pos + 1 == len(data))
            return width, height
        if tag == 0x2c:
            _require(pos + 10 <= len(data))
            w, h = _le(data[pos + 5:pos + 7]), _le(data[pos + 7:pos + 9])
            _require(0 < w <= width - _le(data[pos + 1:pos + 3]))
            _require(0 < h <= height - _le(data[pos + 3:pos + 5]))
            pos += 10 + table_size(data[pos + 9])
            _require(pos + 1 < len(data) and 2 <= data[pos] <= 8 and data[pos + 1] > 0)
            pos += 1
            frame = True
        else:
            _require(tag == 0x21)
            pos += 2
        while pos < len(data) and data[pos]:
            pos += 1 + data[pos]
        pos += 1
    raise MediaError('incomplete GIF')


def _chunks(data: bytes, pos: int, end: int, *, big: bool = False) -> Iterator[tuple[bytes, int, int]]:
    """RIFF and AIFF use padded, length-prefixed chunks."""
    while pos < end:
        _require(pos + 8 <= end)
        size = (_be if big else _le)(data[pos + 4:pos + 8])
        _require(pos + 8 + size <= end)
        yield data[pos:pos + 4], pos + 8, size
        pos += 8 + size + (size & 1)


def _webp_frame(data: bytes, tag: bytes, pos: int, size: int) -> tuple[int, int]:
    if tag == b'VP8 ':
        _require(size > 10 and data[pos + 3:pos + 6] == b'\x9d\x01\x2a')
        return _le(data[pos + 6:pos + 8]) & 0x3fff, _le(data[pos + 8:pos + 10]) & 0x3fff
    _require(tag == b'VP8L' and size > 5 and data[pos] == 0x2f)
    bits = _le(data[pos + 1:pos + 5])
    _require(bits >> 29 == 0)
    return 1 + (bits & 0x3fff), 1 + ((bits >> 14) & 0x3fff)


def _webp_size(data: bytes) -> tuple[int, int]:
    _require(_le(data[4:8]) + 8 == len(data))
    canvas = None
    found = False
    for tag, pos, size in _chunks(data, 12, len(data)):
        if tag == b'VP8X':
            _require(pos == 20 and size == 10)
            canvas = 1 + _le(data[pos + 4:pos + 7]), 1 + _le(data[pos + 7:pos + 10])
        elif tag == b'ANMF':
            _require(size > 24 and data[12:16] == b'VP8X' and data[20] & 2)
            expected = 1 + _le(data[pos + 6:pos + 9]), 1 + _le(data[pos + 9:pos + 12])
            for offset, length, bound in zip((pos, pos + 3), expected, canvas):
                _require(2 * _le(data[offset:offset + 3]) + length <= bound)
            frame = None
            for chunk, start, count in _chunks(data, pos + 16, pos + size):
                if chunk in (b'VP8 ', b'VP8L'):
                    _require(frame is None)
                    frame = _webp_frame(data, chunk, start, count)
            _require(frame == expected)
            found = True
        elif tag in (b'VP8 ', b'VP8L'):
            dims = _webp_frame(data, tag, pos, size)
            _require(not found and canvas in (None, dims))
            canvas, found = dims, True
    if not found or canvas is None:
        raise MediaError('incomplete WebP')
    return canvas


_IMAGE_SIZE = {'png': _png_size, 'jpg': _jpeg_size, 'gif': _gif_size, 'webp': _webp_size}


def _check_audio(data: bytes, fmt: MediaFormat) -> None:
    # Reject truncated framing even when a demuxer can estimate a duration.
    if fmt.ext in ('wav', 'aiff'):
        big = fmt.ext == 'aiff'
        _require((_be if big else _le)(data[4:8]) + 8 == len(data))
        header = samples = False
        for tag, _, size in _chunks(data, 12, len(data), big=big):
            if tag == (b'COMM' if big else b'fmt '):
                header = size >= (18 if big else 16)
            elif tag == (b'SSND' if big else b'data'):
                samples = size > (8 if big else 0)
        _require(header and samples)
    elif fmt.ext == 'flac':
        _require(len(data) > 42 and data[4] & 127 == 0 and _be(data[5:8]) == 34)
        pos = 4
        while True:
            _require(pos + 4 <= len(data))
            last = data[pos] & 128
            pos += 4 + _be(data[pos + 1:pos + 4])
            if last:
                break
        _require(pos + 8 <= len(data) and _be(data[pos:pos + 2]) & 0xfffe == 0xfff8)
    elif fmt.ext == 'ogg':
        pos = 0
        while pos < len(data):
            _require(pos + 27 <= len(data) and data[pos:pos + 5] == b'OggS\0')
            end = pos + 27 + data[pos + 26]
            pos = end + sum(data[pos + 27:end])
        _require(pos == len(data))
    elif fmt.ext == 'amr':
        wide = fmt.mime == 'audio/amr-wb'
        sizes = (18, 24, 33, 37, 41, 47, 51, 59, 61, 6) if wide else (13, 14, 16, 18, 20, 21, 27, 32, 6)
        pos = 9 if wide else 6
        _require(pos < len(data))
        while pos < len(data):
            mode = (data[pos] >> 3) & 15
            _require(not data[pos] & 0x83 and (mode < len(sizes) or mode == 15))
            pos += 1 if mode == 15 else sizes[mode]
        _require(pos == len(data))


def _audio_duration(data: bytes, fmt: MediaFormat) -> float:
    _check_audio(data, fmt)
    try:
        import av

        # Do not let FFmpeg probe for playlists or open any nested resources.
        with av.open(io.BytesIO(data), mode='r', format=fmt.ext,
                     options={'protocol_whitelist': 'none'}) as container:
            audio = container.streams.audio
            _require(len(audio) == 1 and not container.streams.video, 'invalid audio streams')
            stream = audio[0]
            if stream.duration is not None and stream.time_base is not None:
                seconds = float(stream.duration * stream.time_base)
            else:
                seconds = float(container.duration / av.time_base)
    except Exception:
        raise MediaError('audio metadata unavailable') from None
    _require(math.isfinite(seconds) and seconds > 0, 'invalid audio duration')
    return seconds


def inspect_media(data: bytes, *, max_image_bytes: int = 10485760, max_audio_bytes: int = 10485760,
                  max_image_pixels: int = 40000000, max_audio_seconds: int = 60,
                  expected_kind: str | None = None) -> MediaInfo:
    _require(isinstance(data, bytes) and len(data) <= max(max_image_bytes, max_audio_bytes), 'invalid media size')
    fmt = sniff_media(data)
    _require(expected_kind is None or fmt.kind == expected_kind, 'unexpected media kind',
             reason=MediaRejectionReason.KIND_MISMATCH)
    if fmt.kind == 'image':
        _check_byte_limit(len(data), fmt.kind, max_image_bytes)
        width, height = _IMAGE_SIZE[fmt.ext](data)
        _require(width > 0 and height > 0, 'invalid image dimensions')
        _require(width * height <= max_image_pixels, 'invalid image dimensions',
                 reason=MediaRejectionReason.IMAGE_PIXELS)
        return MediaInfo(fmt.kind, fmt.mime, len(data), width, height, None)
    _check_byte_limit(len(data), fmt.kind, max_audio_bytes)
    duration = _audio_duration(data, fmt)
    _require(duration <= max_audio_seconds, 'audio too long', reason=MediaRejectionReason.AUDIO_DURATION)
    return MediaInfo(fmt.kind, fmt.mime, len(data), None, None, duration)


def _wav_container(pcm: bytes, rate: int, channels: int) -> bytes:
    """Pure Python RIFF/WAVE header around interleaved s16 PCM. No files, no index."""
    block = channels * 2
    _require(rate > 0 and channels > 0 and len(pcm) > 0 and len(pcm) % block == 0, 'invalid audio payload')
    return (b'RIFF' + (36 + len(pcm)).to_bytes(4, 'little') + b'WAVEfmt '
            + (16).to_bytes(4, 'little') + (1).to_bytes(2, 'little') + channels.to_bytes(2, 'little')
            + rate.to_bytes(4, 'little') + (rate * block).to_bytes(4, 'little')
            + block.to_bytes(2, 'little') + (16).to_bytes(2, 'little')
            + b'data' + len(pcm).to_bytes(4, 'little') + pcm)


def _frame_pcm(frame) -> bytes:
    """Exact s16 sample bytes of one frame, without any plane padding."""
    width = frame.format.bytes
    if frame.format.is_planar:
        return b''.join(bytes(plane)[:frame.samples * width] for plane in frame.planes)
    return bytes(frame.planes[0])[:frame.samples * width * frame.layout.nb_channels]


def audio_to_wav(data: bytes) -> bytes:
    """Return the payload as PCM s16 WAV bytes, entirely in memory.

    A WAV original is returned unchanged. Any other supported signature is decoded with PyAV
    (imported lazily) from an in-memory stream opened with an explicit format; nothing is written
    to disk or to the media index. Missing PyAV raises the C1 wording ``audio metadata
    unavailable``; unknown/SILK signatures and decode failures raise a MediaError that carries no
    payload, path or underlying exception detail.
    """
    _require(isinstance(data, bytes) and len(data) > 0, 'invalid audio payload')
    try:
        fmt = sniff_media(data)
    except MediaError:
        raise MediaError('unsupported audio format') from None
    _require(fmt.kind == 'audio', 'unexpected media kind', reason=MediaRejectionReason.KIND_MISMATCH)
    if fmt.mime == 'audio/wav':
        return data
    try:
        import av
        # Public PyAV surface only: importing the private av.audio.resampler submodule would
        # break controlled offline doubles that expose av.AudioResampler.
        resampler_type = av.AudioResampler
    except Exception:
        raise MediaError('audio metadata unavailable') from None
    try:
        # Do not let FFmpeg probe for playlists or open any nested resources.
        with av.open(io.BytesIO(data), mode='r', format=fmt.ext,
                     options={'protocol_whitelist': 'none'}) as container:
            audio = container.streams.audio
            _require(len(audio) == 1 and not container.streams.video, 'invalid audio streams')
            stream = audio[0]
            layout = stream.layout.name if getattr(stream, 'layout', None) is not None else 'mono'
            rate = int(getattr(stream, 'rate', None) or 0)
            _require(rate > 0, 'invalid audio rate')
            resampler = resampler_type(format='s16', layout=layout, rate=rate)
            pcm = bytearray()
            out_rate = out_channels = 0

            def collect(frames) -> None:
                nonlocal out_rate, out_channels
                if frames is None:
                    return
                if not isinstance(frames, (list, tuple)):
                    frames = (frames,)
                for converted in frames:
                    pcm.extend(_frame_pcm(converted))
                    out_rate = int(getattr(converted, 'sample_rate', None) or getattr(converted, 'rate', None)
                                   or rate)
                    out_channels = converted.layout.nb_channels

            for frame in container.decode(stream):
                collect(resampler.resample(frame))
            try:
                collect(resampler.resample(None))  # flush buffered resample tail frames
            except TypeError:
                pass
            _require(pcm and out_rate > 0 and out_channels > 0, 'invalid audio payload')
            return _wav_container(bytes(pcm), out_rate, out_channels)
    except MediaError:
        raise
    except Exception:
        raise MediaError('audio conversion unavailable') from None


# Reject ambiguous Windows paths on every platform, before any filesystem call.
def _local_path(value: str | Path) -> Path:
    _require(isinstance(value, (str, Path)), 'invalid path')
    raw = os.fspath(value)
    _require(isinstance(raw, str) and bool(raw) and '\0' not in raw, 'invalid path')
    raw = raw.replace('\\', '/')
    _require(not raw.startswith('//') and '://' not in raw and not any(c in raw for c in '?#\r\n'),
             'non-local path')
    path = Path(raw)
    _require(not path.drive or (path.is_absolute() and len(path.drive) == 2), 'invalid drive')
    _require(not path.root or path.is_absolute(), 'invalid path root')
    for part in path.parts[bool(path.anchor):]:
        _require(':' not in part and not part.endswith((' ', '.')) and not PureWindowsPath(part).is_reserved(),
                 'unsafe path component')
    return path


# A log reference must not carry URI escapes, parameter assignments, credentials
# or encoded content. The only allowed colon is a local Windows drive separator.
_UNSAFE_REF = re.compile(
    r'[\x00-\x1f\x7f\ud800-\udfff<>"|*:=]|%[0-9a-f]{2}|rkey|base64(?:[,;/\s]|$)'
    r'|(?:bearer|token|api[_-]?key|password)\s+\S|sk-[a-z0-9_-]{20,}|ghp_[a-z0-9]{20,}',
    re.IGNORECASE,
)


def is_local_media_ref(value: object) -> bool:
    """Check log safety lexically; the gate still enforces library containment and file validity."""
    if not isinstance(value, str) or not value or not value.isprintable():
        return False
    raw = value.replace('\\', '/')
    # Validate drive-absolute paths even on POSIX, without accepting drive-relative or UNC paths.
    if re.match(r'[A-Za-z]:/(?!/)', raw):
        raw = raw[3:]
    if _UNSAFE_REF.search(raw) or raw.endswith(('/', '/.')):
        return False
    # Unmarked, unpadded Base64 blobs can otherwise pass as long extensionless names.
    if re.fullmatch(r'[A-Za-z0-9+/]{80,}', raw):
        return False
    try:
        path = _local_path(raw)
    except MediaError:
        return False
    return bool(path.name) and path.name.lower() != 'index.jsonl'


def _plain(info: os.stat_result) -> None:
    attributes = getattr(info, 'st_file_attributes', 0) or 0
    _require(not stat.S_ISLNK(info.st_mode) and not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT,
             'linked media path')


@cache
def _windows_kernel():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    return kernel


def _windows_open(path: Path, mode: str, stack: ExitStack) -> int | None:
    """Pin directories against renames and open the reparse point, never its target.

    Windows has no dir_fd or O_NOFOLLOW. Keep ancestor handles open without
    FILE_SHARE_DELETE until the leaf operation finishes. Check the opened
    handle, not just lstat (which can follow non-name-surrogate reparse tags).
    """
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = _windows_kernel()
    # Desired access (including FILE_READ_ATTRIBUTES), OPEN_EXISTING / CREATE_NEW / OPEN_ALWAYS.
    access, creation = {'dir': (0x80, 3), 'rb': (0x80000000, 3), 'xb': (0x40000080, 1),
                        'a+b': (0xc0000000, 4)}[mode]
    flags = 0x00200000  # FILE_FLAG_OPEN_REPARSE_POINT
    if mode == 'dir':
        flags |= 0x02000000  # FILE_FLAG_BACKUP_SEMANTICS
    raw = kernel.CreateFileW(str(path), wintypes.DWORD(access), 3, None, creation, flags, None)
    if raw == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    handle = wintypes.HANDLE(raw)
    with ExitStack() as cleanup:
        cleanup.callback(kernel.CloseHandle, handle)
        attributes = (wintypes.DWORD * 2)()  # FILE_ATTRIBUTE_TAG_INFO
        if not kernel.GetFileInformationByHandleEx(handle, 9, attributes, ctypes.sizeof(attributes)):
            raise ctypes.WinError(ctypes.get_last_error())
        _require(not attributes[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT, 'linked media path')
        _require(bool(attributes[0] & stat.FILE_ATTRIBUTE_DIRECTORY) == (mode == 'dir'), 'invalid file type')
        if mode == 'dir':
            stack.enter_context(cleanup.pop_all())
            return None
        fd = msvcrt.open_osfhandle(raw, os.O_BINARY | (os.O_APPEND if mode == 'a+b' else 0))
        cleanup.pop_all()  # The CRT descriptor owns the handle now.
        return fd


@contextmanager
def _directory(path: Path, *, create: bool = False) -> Iterator[int | None]:
    """Walk one level at a time. Never resolve through a link, even to mkdir."""
    path = path.absolute()
    with ExitStack() as stack:
        if os.name == 'nt':
            _require(len(path.drive) == 2 and _windows_kernel().GetDriveTypeW(path.anchor) in (2, 3, 6),
                     'non-local drive')
            current = Path(path.anchor)
            for part in path.parts[1:]:
                current /= part
                try:
                    _windows_open(current, 'dir', stack)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        current.mkdir()
                    except FileExistsError:
                        pass
                    _windows_open(current, 'dir', stack)
            yield None
        else:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            fd = os.open(path.anchor, flags)
            stack.callback(os.close, fd)
            for part in path.parts[1:]:
                try:
                    child = os.open(part, flags, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    child = os.open(part, flags, dir_fd=fd)
                fd = child
                stack.callback(os.close, fd)
            yield fd


@contextmanager
def _open_at(path: Path, directory: int | None, mode: str) -> Iterator[BinaryIO]:
    before = None
    if directory is None:
        with ExitStack() as stack:
            fd = _windows_open(path, mode, stack)
    else:
        flags = {'rb': os.O_RDONLY, 'xb': os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                 'a+b': os.O_RDWR | os.O_CREAT | os.O_APPEND}[mode]
        try:
            before = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            if mode == 'rb':
                raise
        if before is not None:
            _plain(before)
            _require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, 'not a private regular file')
        fd = os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    with os.fdopen(fd, mode) as handle:
        info = os.fstat(fd)
        _plain(info)
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'not a private regular file')
        if before is not None:
            _require(os.path.samestat(before, info), 'media file changed')
        yield handle


def _read_file(path: Path, image_limit: int, audio_limit: int, *, expected_kind: str | None = None) -> bytes:
    with _directory(path.parent) as directory, _open_at(path, directory, 'rb') as handle:
        size = os.fstat(handle.fileno()).st_size
        if expected_kind is not None:
            limit = image_limit if expected_kind == 'image' else audio_limit
            _check_byte_limit(size, expected_kind, limit)
        _require(0 < size <= max(image_limit, audio_limit), 'invalid media size')
        prefix = b''
        if size > min(image_limit, audio_limit):
            # A category with a larger budget must not fund a full read of the other.
            prefix = handle.read(min(size, 12))
            _require(len(prefix) == min(size, 12), 'media file changed')
            is_image = _image_type(prefix) is not None
            if expected_kind is not None:
                _require(is_image == (expected_kind == 'image'), 'unexpected media kind',
                         reason=MediaRejectionReason.KIND_MISMATCH)
            _require(size <= (image_limit if is_image else audio_limit), 'invalid media size')
        data = prefix + handle.read(size + 1 - len(prefix))
        _require(len(data) == size, 'media file changed')
        return data


def _publish(path: Path, data: bytes) -> None:
    """Flush privately, then publish atomically without replacing any target."""
    with _directory(path.parent, create=True) as directory:
        temporary = path.with_name('.' + secrets.token_hex(16) + '.tmp')
        with ExitStack() as cleanup:
            with _open_at(temporary, directory, 'xb') as handle:
                cleanup.callback(os.unlink, temporary if directory is None else temporary.name, dir_fd=directory)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if directory is None:
                os.rename(temporary, path)  # Windows rename never replaces a destination.
                cleanup.pop_all()
            else:
                os.link(temporary.name, path.name, src_dir_fd=directory, dst_dir_fd=directory,
                        follow_symlinks=False)


_IMPORT_LOCK = threading.Lock()


@contextmanager
def _locked_index(path: Path) -> Iterator[BinaryIO]:
    # Serialize the lookup/publish/append transaction across instances and processes.
    with _IMPORT_LOCK, _directory(path.parent, create=True) as directory, _open_at(path, directory, 'a+b') as f:
        if os.name == 'nt':
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        yield f  # Closing the file also releases the OS lock.


_CANONICAL = re.compile(r'media/([0-9]{4}-[0-9]{2}-[0-9]{2})/([0-9a-f]{64})\.([a-z0-9]+)')
_MAX_LINE = 2048


def _valid_record(record: MediaRecord) -> bool:
    match = _CANONICAL.fullmatch(record.path)
    if not match or record.sha256 != match[2] or record.source not in _SOURCES:
        return False
    date.fromisoformat(match[1])
    fmt = _FORMATS[record.mime]
    if record.kind != fmt.kind or match[3] != fmt.ext or type(record.ts) is not int:
        return False
    if type(record.size) is not int or record.size <= 0:
        return False
    seconds = record.duration_seconds
    if record.kind == 'image':
        return seconds is None and all(type(n) is int and 0 < n <= 0x7fffffff
                                       for n in (record.width, record.height))
    return (record.width is None and record.height is None and type(seconds) in (int, float)
            and math.isfinite(seconds) and 0 < seconds <= 600)


# Archive-only index entries (C2b). The stored extension is deliberately outside _FORMATS, so no
# strict reader, gate or lookup can ever treat an archived original as readable or billable media.
_ARCHIVE_KEY = 'archived'
_ARCHIVE_EXT = 'bin'
_ARCHIVE_PATH = re.compile(r'media/([0-9]{4}-[0-9]{2}-[0-9]{2})/([0-9a-f]{64})\.' + _ARCHIVE_EXT)
# Windows 8.3 short-name aliases of archived originals (ABCDEF~1.BIN, ABCDEF~12.bin, mixed case)
# open the very same file yet match neither _ARCHIVE_PATH nor _CANONICAL. They are rejected by the
# leaf file name alone, so the check never depends on the parent directory being a full-length
# date directory. Non-short-name .bin files stay untouched (no blanket rejection).
_ARCHIVE_SHORT_NAME = re.compile(r'[0-9a-z_$-]{1,8}~[0-9]{1,4}\.' + _ARCHIVE_EXT)
# Any leaf that is exactly a 64 hex digit digest plus the archive extension is an archived original,
# no matter what the parent directory looks like (e.g. a truncated/short parent such as
# media/202601~1/<digest>.bin matches neither rule above). Rejected by the leaf alone, so a
# content-addressed archive can never reach the strict reader or the gate. Non-digest .bin names
# (manual-note.png etc.) keep the C1 contract of being read by magic.
_ARCHIVE_DIGEST_LEAF = re.compile(r'[0-9a-f]{64}\.' + _ARCHIVE_EXT)


def _valid_archive(entry: dict) -> bool:
    path, digest = entry.get('path'), entry.get('sha256')
    source = entry.get('source')
    if type(path) is not str or type(digest) is not str or type(source) is not str or source not in _SOURCES:
        return False
    match = _ARCHIVE_PATH.fullmatch(path)
    if not match or match[2] != digest:
        return False
    try:
        date.fromisoformat(match[1])
    except ValueError:
        return False
    return type(entry.get('size')) is int and entry['size'] > 0 and type(entry.get('ts')) is int


def _lines(handle: BinaryIO) -> Iterator[dict]:
    """Yield JSON objects from an append-only index, skipping damaged or oversized lines."""
    while line := handle.readline(_MAX_LINE + 1):
        if len(line) > _MAX_LINE:
            while line and not line.endswith(b'\n'):
                line = handle.readline(_MAX_LINE + 1)
            continue
        try:
            entry = json.loads(line.decode('utf-8'))
        except (ValueError, RecursionError):
            continue  # Damaged/unrecognized lines are never rewritten or used as paths.
        if type(entry) is dict:
            yield entry


def _records(handle: BinaryIO) -> Iterator[MediaRecord]:
    for entry in _lines(handle):
        if entry.get(_ARCHIVE_KEY) is True:
            continue  # Archive-only line: never a readable or billable media record.
        try:
            record = MediaRecord(**entry)
            if _valid_record(record):
                yield record
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
            continue  # Damaged/unrecognized lines are never rewritten or used as paths.


def _archives(handle: BinaryIO) -> Iterator[dict]:
    """Yield explicit archive-only entries; they carry no format, duration or billable metadata."""
    handle.seek(0)
    for entry in _lines(handle):
        if entry.get(_ARCHIVE_KEY) is True and _valid_archive(entry):
            yield entry


def _write_line(handle: BinaryIO, payload: bytes) -> None:
    if handle.seek(0, os.SEEK_END):
        handle.seek(-1, os.SEEK_END)
        if handle.read(1) != b'\n':
            payload = b'\n' + payload  # preserve even an interrupted final line
    handle.seek(0, os.SEEK_END)
    handle.write(payload + b'\n')
    handle.flush()
    os.fsync(handle.fileno())


def _append(handle: BinaryIO, record: MediaRecord) -> None:
    _write_line(handle, json.dumps(asdict(record), allow_nan=False, separators=(',', ':')).encode('ascii'))


class MediaLibrary:
    """Validated reads, explicit imports, and metadata-only batch lookups."""

    def __init__(self, memory_dir: str | Path, *, clock: Callable[[], int] | None = None,
                 max_image_bytes: int = 10485760, max_audio_bytes: int = 10485760,
                 max_image_pixels: int = 40000000, max_audio_seconds: int = 60):
        self.memory_dir = _local_path(memory_dir)
        self.root = self.memory_dir / 'media'
        self.index_path = self.root / 'index.jsonl'
        self._clock = clock if clock is not None else lambda: int(time.time())
        self._limits = dict(max_image_bytes=max_image_bytes, max_audio_bytes=max_audio_bytes,
                            max_image_pixels=max_image_pixels, max_audio_seconds=max_audio_seconds)
        _require(all(type(n) is int and n > 0 for n in self._limits.values()), 'invalid media limits')
        _require(max_audio_seconds <= 600, 'invalid audio limit')

    def _reference(self, ref: str | Path) -> str:
        path = _local_path(ref)
        if path.is_absolute():
            try:
                path = Path('media') / path.relative_to(self.root.absolute())
            except ValueError:
                raise MediaError('outside media library') from None
        elif path.parts[:2] == ('memory', 'media'):
            path = Path(*path.parts[1:])
        _require(len(path.parts) >= 2 and path.parts[0] == 'media' and path.parts[1].lower() != 'index.jsonl',
                 'outside media library')
        return path.as_posix()

    def _load(self, path: Path, *, limits: dict[str, int] | None = None,
              expected_kind: str | None = None) -> bytes:
        limits = self._limits if limits is None else limits
        try:
            return _read_file(path, limits['max_image_bytes'], limits['max_audio_bytes'],
                              expected_kind=expected_kind)
        except OSError:
            raise MediaError('cannot read local media') from None

    def _read(self, ref: str | Path, *, gate_cfg: MediaCfg | None = None,
              expected_kind: str | None = None) -> tuple[MediaRecord, bytes]:
        relative = self._reference(ref)
        # Reject archive aliases before opening files on case-insensitive filesystems.
        _require(not _ARCHIVE_PATH.fullmatch(relative.lower()), 'archive-only media')
        leaf = relative.rsplit('/', 1)[-1].lower()
        _require(not _ARCHIVE_SHORT_NAME.fullmatch(leaf), 'archive-only media')
        _require(not _ARCHIVE_DIGEST_LEAF.fullmatch(leaf), 'archive-only media')
        limits = self._limits if gate_cfg is None else {
            name: min(value, getattr(gate_cfg, name)) for name, value in self._limits.items()
        }
        data = self._load(self.memory_dir / relative, limits=limits, expected_kind=expected_kind)
        info = inspect_media(data, **limits, expected_kind=expected_kind)
        digest = hashlib.sha256(data).hexdigest()
        match = _CANONICAL.fullmatch(relative)
        if match:
            _require((match[2], match[3]) == (digest, info.ext), 'media hash or format mismatch')
        return MediaRecord(**asdict(info), ts=0, sha256=digest, path=relative, source='local'), data

    def is_archived(self, ref: str | Path) -> bool:
        """Whether ``ref`` points at an archived original, by string shape alone.

        Pure string work: no index read, no file IO. It mirrors the archive rejections of
        ``_read`` so a caller can attribute a degraded voice segment without opening anything.
        """
        try:
            relative = self._reference(ref)
        except MediaError:
            return False
        lowered = relative.lower()
        leaf = lowered.rsplit('/', 1)[-1]
        return bool(
            _ARCHIVE_PATH.fullmatch(lowered)
            or _ARCHIVE_SHORT_NAME.fullmatch(leaf)
            or _ARCHIVE_DIGEST_LEAF.fullmatch(leaf)
        )

    def read(self, ref: str | Path) -> MediaRecord:
        """Inspect a library file without consulting or mutating the index."""
        return self._read(ref)[0]

    def read_bytes(self, ref: str | Path) -> bytes:
        return self._read(ref)[1]

    def lookup_many(self, refs: Iterable[str | Path]) -> dict[str, MediaRecord]:
        """Return valid indexed metadata keyed by the original refs, without opening media."""
        wanted: dict[str, list[str]] = {}
        for ref in refs:
            try:
                relative = self._reference(ref)
            except MediaError:
                continue
            if _CANONICAL.fullmatch(relative):
                wanted.setdefault(relative, []).append(str(ref))
        if not wanted:
            return {}
        found = {}
        try:
            with _directory(self.root) as directory, _open_at(self.index_path, directory, 'rb') as index:
                for record in _records(index):
                    if record.path not in wanted or record.size > self._limits[f'max_{record.kind}_bytes']:
                        continue
                    if record.kind == 'image':
                        if record.width * record.height > self._limits['max_image_pixels']:
                            continue
                    elif record.duration_seconds > self._limits['max_audio_seconds']:
                        continue
                    for ref in wanted[record.path]:
                        found[ref] = record
        except (OSError, MediaError):
            return {}
        return found

    def import_file(self, path: str | Path, *, source: str = 'local') -> MediaRecord:
        """The sole external path entry point. Never store the original filename."""
        return self.import_bytes(self._load(_local_path(path)), source=source)

    def import_bytes(self, data: bytes, *, source: str = 'local') -> MediaRecord:
        _require(type(source) is str and source in _SOURCES, 'invalid media source')
        info = inspect_media(data, **self._limits)
        digest = hashlib.sha256(data).hexdigest()
        ts = self._clock()
        _require(type(ts) is int, 'invalid timestamp')
        try:
            day = datetime.fromtimestamp(ts, timezone.utc).date().isoformat()
        except (ValueError, OverflowError, OSError):
            raise MediaError('invalid timestamp') from None
        try:
            with _locked_index(self.index_path) as index:
                previous = None
                for item in _records(index):
                    if item.sha256 == digest:
                        previous = item
                if previous is not None:
                    # Rebuild the path from a validated date and freshly derived hash/format.
                    day = previous.path.split('/')[1]
                relative = f'media/{day}/{digest}.{info.ext}'
                target = self.memory_dir / relative
                try:
                    existing = _read_file(target, len(data), len(data))
                except FileNotFoundError:
                    _publish(target, data)
                else:
                    _require(existing == data, 'media content conflict')
                if previous is not None and all(getattr(previous, k) == v for k, v in asdict(info).items()):
                    return previous
                record = MediaRecord(**asdict(info), ts=ts, sha256=digest, path=relative, source=source)
                _append(index, record)
                return record
        except OSError:
            raise MediaError('cannot store local media') from None

    def import_qq_record(self, data: bytes) -> str:
        """Store a QQ voice payload and return a safe local reference.

        A payload that passes the strict audio gate is imported normally with source ``qq``.
        Everything else — SILK (including the QQ 0x02 prefix), unknown or non-audio signatures,
        over-limit bytes or duration, unavailable metadata — is archived verbatim under a
        ``.bin`` reference that no strict reader, gate or lookup can treat as readable or
        billable media, and no duration is invented for it. Only validation failures take the
        archive path; storage failures still raise instead of pretending to succeed. This entry
        point accepts no URL, filename or remote size, and logs nothing itself.
        """
        _require(isinstance(data, bytes) and len(data) > 0, 'invalid media payload')
        try:
            inspect_media(data, **self._limits, expected_kind='audio')
        except MediaError as exc:
            reason = getattr(exc, 'reason', MediaRejectionReason.INVALID_FILE)
            if type(reason) is not MediaRejectionReason:
                reason = MediaRejectionReason.INVALID_FILE
            return self._archive(data, reason)
        return self.import_bytes(data, source='qq').path

    def _archive(self, data: bytes, reason: MediaRejectionReason) -> str:
        """Content-addressed, append-only storage for originals that must not be readable."""
        digest = hashlib.sha256(data).hexdigest()
        ts = self._clock()
        _require(type(ts) is int, 'invalid timestamp')
        try:
            day = datetime.fromtimestamp(ts, timezone.utc).date().isoformat()
        except (ValueError, OverflowError, OSError):
            raise MediaError('invalid timestamp') from None
        relative = self._reference(f'media/{day}/{digest}.{_ARCHIVE_EXT}')
        try:
            with _locked_index(self.index_path) as index:
                known = None
                for entry in _archives(index):
                    if entry['sha256'] == digest:
                        known = entry
                if known is not None:
                    relative = self._reference(known['path'])
                target = self.memory_dir / relative
                try:
                    existing = _read_file(target, len(data), len(data))
                except FileNotFoundError:
                    _publish(target, data)
                else:
                    _require(existing == data, 'media content conflict')
                if known is None:
                    _write_line(index, json.dumps({
                        'path': relative, 'sha256': digest, 'size': len(data), 'ts': ts,
                        'source': 'qq', _ARCHIVE_KEY: True, 'reason': str(reason.value),
                    }, allow_nan=False, separators=(',', ':')).encode('ascii'))
        except OSError:
            raise MediaError('cannot store local media') from None
        return relative


def gate_media(candidates: Sequence[MediaCandidate] | None, *, config: Config,
               main_input_capabilities: Callable[[], Iterable[str]], library: MediaLibrary,
               log_rejections: bool = True) -> MediaGateResult:
    """Validate declared local refs without importing, sending, or logging their contents.

    Pass the main model's capability query (e.g. ``core.main_input_capabilities``),
    not its evaluated result or the ModHost/fallback intersection. The first
    ``max_items`` positions are eligible, even if an earlier candidate is rejected.
    Results in each tuple keep input order and carry zero-based input positions.

    ``log_rejections`` only switches the per-candidate rejection WARNING of this function on
    (the default, used by every direct C1 caller) or off. A caller that aggregates the same
    information into one warning of its own — the turn coordinator does — passes ``False``;
    validation, ordering and the returned reasons are identical either way, and no other
    logger or log level is touched.
    """
    if not candidates:
        return MediaGateResult()

    cfg = config.media
    accepted = []
    rejected = []
    main_caps: frozenset[str] = frozenset()
    capability_queried = False
    capability_failed = False
    declared = declared_capabilities(config) if cfg.enabled else frozenset()

    for index, candidate in enumerate(candidates):
        if not cfg.enabled:
            reason = MediaRejectionReason.DISABLED
        elif index >= cfg.max_items:
            reason = MediaRejectionReason.TOO_MANY_ITEMS
        elif (type(candidate) is not MediaCandidate or type(candidate.kind) is not str
              or candidate.kind not in _INPUT_CAPABILITIES):
            reason = MediaRejectionReason.INVALID_DECLARATION
        elif (capability := _INPUT_CAPABILITIES[candidate.kind]) not in declared:
            reason = MediaRejectionReason.INPUT_NOT_ALLOWED
        else:
            if not capability_queried:
                capability_queried = True
                try:
                    main_caps = frozenset(main_input_capabilities())
                except Exception:
                    capability_failed = True
            if capability_failed:
                reason = MediaRejectionReason.CAPABILITY_UNAVAILABLE
            elif capability not in main_caps:
                reason = MediaRejectionReason.UNSUPPORTED_CAPABILITY
            else:
                try:
                    record = library._read(candidate.path, gate_cfg=cfg, expected_kind=candidate.kind)[0]
                except Exception as exc:
                    code = getattr(exc, 'reason', None) if type(exc) is MediaError else None
                    reason = code if type(code) is MediaRejectionReason else MediaRejectionReason.INVALID_FILE
                else:
                    accepted.append(MediaAcceptance(index, record))
                    continue
        rejected.append(MediaRejection(index, reason))
        if log_rejections:
            logger.warning('Media candidate %d rejected (%s)', index, reason.value)

    return MediaGateResult(tuple(accepted), tuple(rejected))
