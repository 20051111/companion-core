"""Kernel-generated short media descriptions, appended to ``memory/media/descriptions.jsonl``.

Contract (C3):

* **Append-only.** A record is one single-line JSON object appended to the fixed
  path ``<memory_dir>/media/descriptions.jsonl``. Existing lines are never
  rewritten, truncated or reordered; the file is opened ``O_APPEND`` and the whole
  line is handed to a single write, so a concurrent writer can only interleave
  whole lines.
* **Deterministic fields.** Every record carries exactly ``ref``, ``kind``,
  ``ts``, ``source``, ``text`` and ``note`` in that order. ``source`` is always
  ``kernel`` and ``note`` always contains 「机器生成，非原文」, so a reader can
  never mistake a description for the user's own words.
* **No originals, no Base64.** Only validated short text is stored. Anything
  carrying a ``data:`` / ``base64,`` marker, a newline, a control character, a
  lone surrogate or more than the configured limits is rejected outright; media
  bytes are never read by this module.
* **No user facts.** The schema has no user-fact field and ``source``/``note``
  are fixed, so a description can only ever be read as a machine annotation of a
  media reference, never as something the user said or did.
* **Tolerant reads.** Reading never raises: damaged lines, non-UTF-8 bytes, non
  object payloads and records with unexpected or unsafe fields are skipped.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.capabilities import MEDIA_IN_AUDIO, MEDIA_IN_IMAGE

logger = logging.getLogger(__name__)

SOURCE_KERNEL = "kernel"
MACHINE_GENERATED_NOTE = "机器生成，非原文"
# The one placeholder text used when a media original is not re-sent with the
# purify material. It never claims that anything was looked at or heard.
PURIFY_MEDIA_PLACEHOLDER = "[媒体占位：原件未随提纯原料重发]"
NO_DESCRIPTION_MARK = "无短描述"

IMAGE_DESCRIBE_INSTRUCTION = (
    "你是客观媒体标注器。请用一句简洁中文（不超过120字）客观描述这张图片里可见的主要内容，"
    "不要编造未出现的上下文或揣测用户意图，不要输出任何 XML 标签、Markdown 或寒暄。"
)
AUDIO_DESCRIBE_INSTRUCTION = (
    "你是客观语音标注器。请用一句简洁中文（不超过120字）客观概括这段语音里说到的主要内容，"
    "不要编造未出现的上下文或揣测用户意图，不要输出任何 XML 标签、Markdown 或寒暄。"
)
_BASE64_BLOB_RE = re.compile(
    r"(?:data:[a-z0-9.+-]+/[a-z0-9.+-]+;base64,|base64,|[A-Za-z0-9+/]{128,}={0,2})",
    re.IGNORECASE,
)
_BASE64_MARKER_RE = re.compile(
    r"(?:data:[a-z0-9.+-]+/[a-z0-9.+-]+;base64,|base64,)",
    re.IGNORECASE,
)
_THINK_CLOSE_RE = re.compile(r"</think\s*>", re.IGNORECASE)
_BUBBLE_TAG_RE = re.compile(r"</?bubble\s*>", re.IGNORECASE)

MAX_REF_CHARS = 200
MAX_KIND_CHARS = 32
MAX_TEXT_CHARS = 500
MAX_RECORDS = 2000

RECORD_FIELDS = ("ref", "kind", "ts", "source", "text", "note")
_APPEND_LOCK = threading.RLock()


class MediaDescriptionError(ValueError):
    """A description record is invalid and must not be written."""


@dataclass(frozen=True, slots=True)
class MediaDescription:
    ref: str
    kind: str
    ts: int | float
    source: str
    text: str
    note: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref, "kind": self.kind, "ts": self.ts,
            "source": self.source, "text": self.text, "note": self.note,
        }


def descriptions_path(memory_dir: str | Path) -> Path:
    """The one fixed location: ``<memory_dir>/media/descriptions.jsonl``."""
    return Path(memory_dir) / "media" / "descriptions.jsonl"


def _has_base64_marker(value: str) -> bool:
    return _BASE64_MARKER_RE.search(value) is not None


def _validate_inline(value: Any, field: str, max_chars: int, *, allow_empty: bool = False) -> str:
    """Accept only bounded single-line text without Base64 markers or control characters."""
    if not isinstance(value, str):
        raise MediaDescriptionError(f"{field} must be a string")
    if not allow_empty and not value.strip():
        raise MediaDescriptionError(f"{field} must not be empty")
    if len(value) > max_chars:
        raise MediaDescriptionError(f"{field} exceeds {max_chars} characters")
    if any(char in "\n\r" or ord(char) < 0x20 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise MediaDescriptionError(f"{field} must be single-line text without control characters")
    if _has_base64_marker(value):
        raise MediaDescriptionError(f"{field} must not contain Base64 data")
    return value


def _validate_ts(value: Any) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MediaDescriptionError("ts must be a finite number")
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise MediaDescriptionError("ts must be a finite number") from exc
    if not math.isfinite(number):
        raise MediaDescriptionError("ts must be a finite number")
    return value


def _build(ref: Any, kind: Any, ts: Any, text: Any, *, max_text_chars: int) -> MediaDescription:
    return MediaDescription(
        ref=_validate_inline(ref, "ref", MAX_REF_CHARS),
        kind=_validate_inline(kind, "kind", MAX_KIND_CHARS),
        ts=_validate_ts(ts),
        source=SOURCE_KERNEL,
        text=_validate_inline(text, "text", max_text_chars),
        note=MACHINE_GENERATED_NOTE,
    )


def _parse(item: Any, *, max_text_chars: int) -> MediaDescription | None:
    """Return a record only when it is a well-formed kernel description, else ``None``."""
    if not isinstance(item, dict):
        return None
    try:
        if item.get("source") != SOURCE_KERNEL:
            return None
        note = item.get("note")
        if not isinstance(note, str) or MACHINE_GENERATED_NOTE not in note:
            return None
        return _build(item.get("ref"), item.get("kind"), item.get("ts"), item.get("text"),
                      max_text_chars=max_text_chars)
    except Exception:
        # Reading is tolerant by contract: any damaged or hostile line is skipped.
        return None


def _sanitize_inline(value: Any, max_chars: int) -> str:
    """Best-effort single-line rendering input; never raises, never echoes Base64."""
    if not isinstance(value, str):
        return ""
    text = "".join(" " if (char in "\n\r" or ord(char) < 0x20 or 0xD800 <= ord(char) <= 0xDFFF) else char
                   for char in value).strip()
    if not text or _has_base64_marker(text):
        return ""
    return text[:max_chars]


def render_purify_media_line(ref: Any, description: Any = None) -> str:
    """Render one media reference for the purify material.

    Always one deterministic single line: placeholder, reference, the fixed
    machine-generated note, and the short description when one exists. The
    original is never included and nothing here claims that the media was read.
    """
    safe_ref = _sanitize_inline(ref, MAX_REF_CHARS) or "（引用不可用）"
    safe_text = _sanitize_inline(description, MAX_TEXT_CHARS)
    tail = f"短描述：{safe_text}" if safe_text else NO_DESCRIPTION_MARK
    return f"{PURIFY_MEDIA_PLACEHOLDER} ref={safe_ref}｜{MACHINE_GENERATED_NOTE}｜{tail}"


class MediaDescriptionLog:
    """Append-only writer and tolerant reader for ``descriptions.jsonl``."""

    def __init__(
        self,
        memory_dir: str | Path,
        *,
        clock: Callable[[], int] | None = None,
        max_records: int = MAX_RECORDS,
        max_text_chars: int = MAX_TEXT_CHARS,
    ) -> None:
        if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records < 1:
            raise MediaDescriptionError("max_records must be a positive integer")
        if isinstance(max_text_chars, bool) or not isinstance(max_text_chars, int) or max_text_chars < 1:
            raise MediaDescriptionError("max_text_chars must be a positive integer")
        self.path = descriptions_path(memory_dir)
        self._clock = clock if clock is not None else lambda: int(time.time())
        self._max_records = max_records
        self._max_text_chars = max_text_chars

    # -- write side ---------------------------------------------------
    def append(self, *, ref: Any, kind: Any, text: Any, ts: Any = None) -> MediaDescription:
        """Validate and append one record; existing lines are never touched."""
        if ts is None:
            ts = self._clock()
            if isinstance(ts, bool) or not isinstance(ts, int):
                raise MediaDescriptionError("clock must return an integer")
        record = _build(ref, kind, ts, text, max_text_chars=self._max_text_chars)
        line = json.dumps(record.as_dict(), ensure_ascii=False, separators=(",", ":")) + "\n"
        payload = line.encode("utf-8")
        with _APPEND_LOCK:
            if len(self.read_all()) >= self._max_records:
                raise MediaDescriptionError(f"description log is full ({self._max_records} records)")
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    view = memoryview(payload)
                    while view:
                        written = os.write(descriptor, view)
                        if written <= 0:
                            raise OSError("short write to description log")
                        view = view[written:]
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            except (OSError, UnicodeError) as exc:
                raise MediaDescriptionError(f"cannot append {self.path}: {exc}") from exc
        return record

    # -- read side ----------------------------------------------------
    def read_all(self) -> list[MediaDescription]:
        """Every well-formed record in append order; damaged lines are skipped."""
        try:
            data = self.path.read_bytes()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return []
        except OSError:
            return []
        records: list[MediaDescription] = []
        for raw_line in data.split(b"\n"):
            if not raw_line.strip():
                continue
            try:
                item = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                continue
            record = _parse(item, max_text_chars=self._max_text_chars)
            if record is not None:
                records.append(record)
        return records

    def lookup_many(self, refs: Iterable[Any]) -> dict[str, str]:
        """Latest short description per reference; never raises, unknown refs are absent."""
        try:
            wanted = {ref for ref in refs if isinstance(ref, str) and ref}
        except TypeError:
            return {}
        if not wanted:
            return {}
        found: dict[str, str] = {}
        for record in self.read_all():
            if record.ref in wanted:
                found[record.ref] = record.text
        return found


def _sanitize_description_text(raw: Any, *, max_chars: int = MAX_TEXT_CHARS) -> str:
    """Strip reasoning/bubble tags, collapse whitespace/control chars, reject Base64-like payloads."""
    if not isinstance(raw, str):
        return ""
    text = raw
    tail_start = 0
    for close in _THINK_CLOSE_RE.finditer(text):
        tail_start = close.end()
    if tail_start:
        text = text[tail_start:]
    text = _BUBBLE_TAG_RE.sub("", text)
    cleaned = " ".join(
        "".join(ch if (ord(ch) >= 0x20 and not (0xD800 <= ord(ch) <= 0xDFFF)) else " " for ch in text).split()
    )
    if not cleaned or _BASE64_BLOB_RE.search(cleaned):
        return ""
    return cleaned[:max_chars].strip()


def build_kernel_media_describer(
    client: Any,
    *,
    capabilities: Iterable[str],
) -> Callable[[bytes], str] | None:
    """Build the kernel default ``media.describe`` backend backed by ``client.chat_rich``.

    Returns ``None`` when ``client`` cannot direct-read images or audio (no IO, no log).
    A mod registering its own ``media.describe`` backend still takes precedence.
    """
    chat_rich = getattr(client, "chat_rich", None)
    if not callable(chat_rich):
        return None
    caps = frozenset(capabilities) & frozenset((MEDIA_IN_IMAGE, MEDIA_IN_AUDIO))
    if not caps:
        return None

    def describe_bytes(data: bytes) -> str:
        from app.media import DIRECT_READ_AUDIO_MIMES, MediaError, audio_to_wav, sniff_media

        if not isinstance(data, bytes) or not data:
            raise MediaDescriptionError("empty media payload")
        fmt = sniff_media(data)
        if fmt.kind == "image":
            if MEDIA_IN_IMAGE not in caps:
                raise MediaDescriptionError("image description capability unavailable")
            raw_reply = chat_rich(
                system_instruction=IMAGE_DESCRIBE_INSTRUCTION,
                history=[],
                user_text="请用一句简洁中文客观描述这张图片的主要内容。",
                media=({"kind": "image", "mime": fmt.mime, "data": data},),
            )
        elif fmt.kind == "audio":
            if MEDIA_IN_AUDIO not in caps:
                raise MediaDescriptionError("audio description capability unavailable")
            if fmt.mime in DIRECT_READ_AUDIO_MIMES:
                payload, mime = data, fmt.mime
            else:
                try:
                    payload, mime = audio_to_wav(data), "audio/wav"
                except MediaError as exc:
                    raise MediaDescriptionError("audio decode failed") from exc
            raw_reply = chat_rich(
                system_instruction=AUDIO_DESCRIBE_INSTRUCTION,
                history=[],
                user_text="请用一句简洁中文客观概括这段语音的主要内容。",
                media=({"kind": "audio", "mime": mime, "data": payload},),
            )
        else:
            raise MediaDescriptionError(f"unsupported media kind: {fmt.kind}")
        cleaned = _sanitize_description_text(raw_reply)
        if not cleaned:
            raise MediaDescriptionError("empty or unsafe media description")
        return cleaned

    return describe_bytes


def record_direct_media_descriptions(
    library: Any,
    refs: Iterable[Any],
    *,
    describer: Callable[[bytes], str],
    log: MediaDescriptionLog,
) -> int:
    """Generate and append missing short descriptions for direct-read media refs.

    Never raises: per-ref failures log one sanitized warning so the main/background loop
    stays isolated and existing lines in ``descriptions.jsonl`` are never rewritten.
    """
    from app.media import is_local_media_ref, sniff_media

    candidates = [ref for ref in dict.fromkeys(refs) if isinstance(ref, str) and ref and is_local_media_ref(ref)]
    if not candidates:
        return 0
    existing = log.lookup_many(candidates)
    written = 0
    for ref in candidates:
        if ref in existing:
            continue
        try:
            data = library.read_bytes(ref)
            fmt = sniff_media(data)
            text = _sanitize_description_text(describer(data))
            if not text:
                continue
            log.append(ref=ref, kind=fmt.kind, text=text)
            written += 1
        except Exception:
            logger.warning("kernel media short description failed for one media ref")
    return written
