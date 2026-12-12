"""Read only the cursor and raw-log metadata needed for nighttime activity."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .weather import Clock, warn_unavailable


def read_active_cursor(path: Path, clock: Clock) -> int:
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.1)) as db:
            row = db.execute("SELECT value FROM system_state WHERE key = ?", ("active_cursor_id",)).fetchone()
        return max(0, int(row[0])) if row is not None else 0
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        warn_unavailable("active cursor unreadable", clock())
        return 0


def has_late_night_activity(
    path: Path, local_now: datetime, cursor: int, clock: Clock, start: int = 0, end: int = 5,
) -> bool:
    today = local_now.date()
    try:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                    if not isinstance(item, dict) or item.get("role") != "user":
                        continue
                    msg_id, ts = item.get("msg_id"), item.get("ts")
                    if type(msg_id) is not int or msg_id <= cursor or type(ts) is not int:
                        continue
                    local = datetime.fromtimestamp(ts, tz=local_now.tzinfo)
                except (ValueError, OverflowError, OSError, RecursionError):
                    continue
                hour = local.hour
                in_window = (hour >= start or hour < end) if start > end else start <= hour < end
                if local.date() == today and in_window:
                    return True
    except OSError:
        warn_unavailable("raw log unreadable", clock())
    return False
