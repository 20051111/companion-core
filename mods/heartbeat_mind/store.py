"""Append-only heartbeat history with bounded recovery for large files."""
from __future__ import annotations

import json
import logging
import os
from collections import deque
from pathlib import Path
from typing import TypedDict

logger = logging.getLogger(__name__)
_MAX_HISTORY_BYTES = 1024 * 1024
_TAIL_RECORDS = 500


class AnchorRecord(TypedDict):
    anchor_id: str
    kind: str
    msg_id: int
    ts: int
    silence_sec: int
    excerpt: str
    sent_at: int | None
    text: str


def load_anchors(path: Path) -> list[dict[str, object]]:
    try:
        with path.open("rb") as stream:
            limit = _TAIL_RECORDS if os.fstat(stream.fileno()).st_size > _MAX_HISTORY_BYTES else None
            records: deque[dict[str, object]] = deque(maxlen=limit)
            for line in stream:
                try:
                    record = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                if isinstance(record, dict):
                    records.append(record)
            return list(records)
    except FileNotFoundError:
        return []
    except OSError:
        logger.exception("heartbeat could not read anchor history")
        return []


def append_anchor(path: Path, record: AnchorRecord) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8", errors="backslashreplace")
        with path.open("a+b") as stream:
            # A crash may have left an incomplete last line. Isolate it from the
            # new record, instead of losing both when recovering on restart.
            if stream.tell() > 0:
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    line = b"\n" + line
            stream.write(line)
        return True
    except OSError:
        logger.exception("heartbeat could not append anchor history")
        return False
