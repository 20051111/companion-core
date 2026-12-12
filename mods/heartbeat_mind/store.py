"""Atomically persist ideas and recover the send clock from legacy history."""
from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict
from pathlib import Path

from .ideas import Idea, from_record

logger = logging.getLogger(__name__)
MAX_POOL_BYTES = 1024 * 1024


def load_pool(path: Path) -> dict[str, Idea]:
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_POOL_BYTES + 1)
        if len(data) > MAX_POOL_BYTES:
            return {}
        payload = json.loads(data.decode("utf-8"))
        if not isinstance(payload, dict) or not isinstance(rows := payload.get("ideas"), list):
            return {}
        ideas = {idea.idea_id: idea for idea in map(from_record, rows)}
        return ideas if len(ideas) == len(rows) else {}
    except (OSError, ValueError, TypeError, RecursionError):
        return {}


def save_pool(path: Path, pool: dict[str, Idea]) -> bool:
    data = json.dumps({"ideas": [asdict(idea) for idea in pool.values()]}, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8", errors="backslashreplace")
    if len(data) > MAX_POOL_BYTES:
        return False
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".ideas-", suffix=".json",
                                         delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        os.replace(temporary, path)
        temporary = None
        return True
    except OSError:
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                logger.exception("heartbeat: could not remove temporary idea pool file")


def legacy_last_sent(path: Path) -> int | None:
    latest = None
    try:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    record = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                sent = record.get("sent_at") if isinstance(record, dict) else None
                if type(sent) is int and (latest is None or sent > latest):
                    latest = sent
    except FileNotFoundError:
        return None  # No legacy history to migrate.
    except OSError:
        logger.warning("heartbeat: legacy anchors.jsonl unreadable")
    return latest
