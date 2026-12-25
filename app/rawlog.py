"""Append-only JSONL storage for raw conversation messages."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


class RawLogError(Exception):
    """Raised when a raw log message or record is invalid."""


@dataclass(frozen=True, slots=True)
class RawMessage:
    msg_id: int
    ts: int
    role: str
    text: str
    media_refs: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.role not in ("user", "assistant"):
            raise RawLogError(f"invalid role: {self.role!r}")
        if isinstance(self.msg_id, bool) or not isinstance(self.msg_id, int) or self.msg_id < 1:
            raise RawLogError("msg_id must be a positive integer")
        if isinstance(self.ts, bool) or not isinstance(self.ts, int):
            raise RawLogError("ts must be an integer")
        if not isinstance(self.text, str):
            raise RawLogError("text must be a string")
        if not isinstance(self.media_refs, tuple) or any(
            not isinstance(item, str) or not item for item in self.media_refs
        ):
            raise RawLogError("media_refs must contain non-empty strings")


class RawLog:
    def __init__(self, path: str | Path, *, clock: Callable[[], int] | None = None):
        self.path = Path(path)
        self._clock = clock if clock is not None else lambda: int(time.time())
        self._lock = threading.RLock()

    @staticmethod
    def _reject_encoded(value: str) -> None:
        if "data:" in value or "base64," in value:
            raise RawLogError("Base64 data is not allowed in raw logs")

    @staticmethod
    def _validate_media(media_refs: list[str] | None) -> tuple[str, ...]:
        if media_refs is None:
            return ()
        if not isinstance(media_refs, list):
            raise RawLogError("media_refs must be a list of strings")
        if any(not isinstance(item, str) or not item for item in media_refs):
            raise RawLogError("media_refs must contain non-empty strings")
        return tuple(media_refs)

    def _records(self) -> list[RawMessage]:
        with self._lock:
            try:
                with open(self.path, "rb") as handle:
                    records: list[RawMessage] = []
                    for line_number, line in enumerate(handle, 1):
                        if not line.strip():
                            raise RawLogError(f"invalid JSON on line {line_number}")
                        try:
                            raw = json.loads(line.decode("utf-8"))
                            if not isinstance(raw, dict):
                                raise ValueError("record is not an object")
                            media = raw["media_refs"]
                            if not isinstance(media, list):
                                raise ValueError("media_refs is not a list")
                            message = RawMessage(
                                msg_id=raw["msg_id"], ts=raw["ts"], role=raw["role"],
                                text=raw["text"], media_refs=tuple(media),
                            )
                        except (KeyError, TypeError, ValueError, RawLogError) as exc:
                            raise RawLogError(f"invalid record on line {line_number}: {exc}") from exc
                        records.append(message)
                    return records
            except FileNotFoundError:
                return []
            except OSError as exc:
                raise RawLogError(f"cannot read {self.path}: {exc}") from exc

    def max_msg_id(self) -> int:
        with self._lock:
            records = self._records()
            return max((record.msg_id for record in records), default=0)

    def append(self, role: str, text: str, media_refs: list[str] | None = None) -> RawMessage:
        if role not in ("user", "assistant"):
            raise RawLogError(f"invalid role: {role!r}")
        if not isinstance(text, str):
            raise RawLogError("text must be a string")
        media = self._validate_media(media_refs)
        self._reject_encoded(text)
        for item in media:
            self._reject_encoded(item)
        timestamp = self._clock()
        if isinstance(timestamp, bool) or not isinstance(timestamp, int):
            raise RawLogError("clock must return an integer")
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8", newline="\n") as handle:
                    message = RawMessage(self.max_msg_id() + 1, timestamp, role, text, media)
                    payload = {
                        "msg_id": message.msg_id, "ts": message.ts, "role": message.role,
                        "text": message.text, "media_refs": list(message.media_refs),
                    }
                    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
                    handle.write(line)
                    handle.flush()
                    os.fsync(handle.fileno())
            except (OSError, UnicodeError) as exc:
                raise RawLogError(f"cannot append {self.path}: {exc}") from exc
        return message

    def read_all(self) -> list[RawMessage]:
        with self._lock:
            return sorted(self._records(), key=lambda item: item.msg_id)

    def active_window(self, active_cursor_id: int) -> list[RawMessage]:
        if isinstance(active_cursor_id, bool) or not isinstance(active_cursor_id, int):
            raise RawLogError("active_cursor_id must be an integer")
        with self._lock:
            return [item for item in self.read_all() if item.msg_id > active_cursor_id]
