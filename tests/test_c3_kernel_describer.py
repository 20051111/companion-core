"""C3 kernel default media.describe backend & background direct-media description tests."""

from __future__ import annotations

import io
import json
import struct
import wave
import zlib
from pathlib import Path

from app.capabilities import MEDIA_DESCRIBE, MEDIA_IN_AUDIO, MEDIA_IN_IMAGE
from app.media import MediaLibrary
from app.media_descriptions import (
    MACHINE_GENERATED_NOTE,
    MediaDescriptionLog,
    SOURCE_KERNEL,
    build_kernel_media_describer,
    record_direct_media_descriptions,
)


def _tiny_png() -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _tiny_wav() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x00\x00" * 160)
    return buf.getvalue()


class _RichStubClient:
    def __init__(self, reply: str, *, caps: frozenset[str]) -> None:
        self.reply = reply
        self.capabilities = caps
        self.calls: list[dict] = []

    def chat_rich(self, *, system_instruction: str, history: list[dict], user_text: str, media: tuple[dict, ...]) -> str:
        self.calls.append({
            "system_instruction": system_instruction,
            "history": history,
            "user_text": user_text,
            "media": media,
        })
        return self.reply


def test_build_kernel_media_describer_returns_none_without_multimodal_capability():
    class _PlainClient:
        capabilities = frozenset()

        def chat(self, **_kw):
            return "ok"

    assert build_kernel_media_describer(_PlainClient(), capabilities=frozenset()) is None
    assert build_kernel_media_describer(_RichStubClient("hi", caps=frozenset()), capabilities=frozenset()) is None


def test_kernel_describer_handles_image_and_audio_and_rejects_base64():
    png = _tiny_png()
    wav = _tiny_wav()
    client = _RichStubClient("  一张红色小方块图片\n第二行  ", caps=frozenset({MEDIA_IN_IMAGE, MEDIA_IN_AUDIO}))
    describer = build_kernel_media_describer(client, capabilities=client.capabilities)
    assert callable(describer)

    img_text = describer(png)
    assert img_text == "一张红色小方块图片 第二行"
    assert client.calls[-1]["media"][0]["kind"] == "image"
    assert client.calls[-1]["media"][0]["mime"] == "image/png"

    client.reply = "一段安静的测试语音"
    aud_text = describer(wav)
    assert aud_text == "一段安静的测试语音"
    assert client.calls[-1]["media"][0]["kind"] == "audio"
    assert client.calls[-1]["media"][0]["mime"] == "audio/wav"

    client.reply = "data:image/png;base64,AAAA"
    try:
        describer(png)
        raise AssertionError("expected base64 reply to be rejected")
    except ValueError:
        pass


def test_record_direct_media_descriptions_appends_once_and_skips_duplicates(tmp_path: Path):
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    lib = MediaLibrary(memory_dir, clock=lambda: 1765121400)
    rec = lib.import_bytes(_tiny_png(), source="local")
    log = MediaDescriptionLog(memory_dir, clock=lambda: 1765121400)
    client = _RichStubClient("桌上的蓝色水杯", caps=frozenset({MEDIA_IN_IMAGE}))
    describer = build_kernel_media_describer(client, capabilities=client.capabilities)
    assert callable(describer)

    written = record_direct_media_descriptions(lib, [rec.path, rec.path], describer=describer, log=log)
    assert written == 1
    assert len(client.calls) == 1

    # Second pass skips already described ref.
    written_again = record_direct_media_descriptions(lib, [rec.path], describer=describer, log=log)
    assert written_again == 0
    assert len(client.calls) == 1

    rows = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["ref"] == rec.path
    assert rows[0]["kind"] == "image"
    assert rows[0]["source"] == SOURCE_KERNEL
    assert rows[0]["note"] == MACHINE_GENERATED_NOTE
    assert rows[0]["text"] == "桌上的蓝色水杯"
    assert MEDIA_DESCRIBE == "media.describe"
