"""Read only declared input files; no host access or source mutations."""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from .anchors import Message

logger = logging.getLogger(__name__)


def find_repo_root(source: Path) -> Path | None:
    for parent in source.resolve().parents:
        if (parent / "ARCHITECTURE.md").is_file() and (parent / "config.example.yaml").is_file():
            return parent
    return None


def input_paths(root: Path) -> tuple[Path, Path, ZoneInfo]:
    try:
        config = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    except FileNotFoundError:
        config = None
    except (yaml.YAMLError, UnicodeError):
        # YAML parser exceptions can reproduce config content, including credentials.
        raise ValueError("invalid heartbeat input configuration") from None
    if config is None:
        config = {}
    if not isinstance(config, dict) or not isinstance(paths := config.get("paths", {}), dict):
        raise ValueError("invalid heartbeat input configuration")
    memory_dir = paths.get("memory_dir", "memory")
    db_path = paths.get("db_path", "data/episodic.db")
    timezone = config.get("timezone", "Asia/Shanghai")
    if not all(isinstance(item, str) and item.strip() for item in (memory_dir, db_path, timezone)):
        raise ValueError("invalid heartbeat configured paths or timezone")
    return root / memory_dir / "raw_logs.jsonl", root / db_path, ZoneInfo(timezone)


def read_active_cursor(path: Path) -> int:
    try:
        if not path.is_file():
            return 0
        # as_uri() also escapes '?' and '#' and preserves Windows drive letters.
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
            row = connection.execute("SELECT value FROM system_state WHERE key = ?", ("active_cursor_id",)).fetchone()
        return max(0, int(row[0])) if row is not None else 0
    except (sqlite3.Error, OSError, TypeError, ValueError):
        logger.exception("heartbeat could not read the active cursor")
        return 0


def read_messages(path: Path, active_cursor_id: int) -> tuple[Message, ...]:
    messages: list[Message] = []
    try:
        with path.open("rb") as raw:
            for line in raw:
                try:
                    item = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                if not isinstance(item, dict):
                    continue
                msg_id, ts = item.get("msg_id"), item.get("ts")
                role, text = item.get("role"), item.get("text")
                if (type(msg_id) is int and msg_id > active_cursor_id and type(ts) is int
                        and role in ("user", "assistant") and isinstance(text, str)):
                    messages.append(Message(msg_id, ts, role, text))
    except FileNotFoundError:
        return ()
    except OSError:
        logger.exception("heartbeat could not read the raw log")
        return ()
    return tuple(sorted(messages, key=lambda msg: msg.msg_id))
