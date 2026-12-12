"""Read only configuration and activity metadata from the core's files."""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

logger = logging.getLogger(__name__)

_DEFAULT_TZ = "Asia/Shanghai"


@dataclass(frozen=True, slots=True)
class Inputs:
    raw_log_path: Path
    db_path: Path
    timezone: ZoneInfo


def find_repo_root(module_file: str) -> Path | None:
    try:
        for root in Path(module_file).resolve().parents:
            if (root / "ARCHITECTURE.md").is_file() and (root / "config.example.yaml").is_file():
                return root
    except (OSError, ValueError, RuntimeError):
        logger.exception("Cannot locate the human-state repository")
    return None


def load_inputs(root: Path) -> Inputs | None:
    try:
        try:
            config = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
        except FileNotFoundError:
            config = {}
        if config is None:
            config = {}
        if not isinstance(config, dict) or not isinstance(paths := config.get("paths", {}), dict):
            raise ValueError("Invalid configuration structure")
        memory = paths.get("memory_dir", "memory")
        database = paths.get("db_path", "data/episodic.db")
        timezone = config.get("timezone", _DEFAULT_TZ)
        if not all(isinstance(value, str) and value and "\0" not in value for value in (memory, database, timezone)):
            raise ValueError("Invalid input settings")
        return Inputs(root / memory / "raw_logs.jsonl", root / database, ZoneInfo(timezone))
    except (OSError, ValueError, ZoneInfoNotFoundError, yaml.YAMLError, RecursionError):
        # YAML error details can include unrelated configuration values (including credentials).
        logger.error("Cannot load human-state input settings")
        return None


def read_cursor(path: Path) -> int:
    try:
        # as_uri quotes characters with special meaning in a SQLite URI.
        uri = f"{path.absolute().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn:
            row = conn.execute("SELECT value FROM system_state WHERE key = 'active_cursor_id'").fetchone()
        return max(0, int(row[0])) if row else 0
    except (sqlite3.OperationalError, FileNotFoundError):
        logger.debug("Active cursor unavailable; using zero")
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        logger.exception("Cannot read active cursor; using zero")
    return 0


def read_user_activity(path: Path, cursor: int) -> list[tuple[int, int]]:
    """Return (msg_id, ts) pairs only, omitting out-of-window and malformed rows."""
    activity: list[tuple[int, int]] = []
    try:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(row, dict) or not {"msg_id", "ts", "role", "text", "media_refs"} <= row.keys():
                    continue
                if row["role"] != "user":
                    continue
                msg_id, ts = row["msg_id"], row["ts"]
                if type(msg_id) is int and type(ts) is int and msg_id > cursor:
                    activity.append((msg_id, ts))
    except FileNotFoundError:
        return []
    except OSError:
        logger.exception("Cannot read user activity")
        return []
    return sorted(activity)
