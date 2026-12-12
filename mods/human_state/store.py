"""Validate and atomically replace the rebuildable activity snapshot."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

logger = logging.getLogger(__name__)

_MAX_BYTES = 1_000_000


@dataclass(frozen=True, slots=True)
class State:
    state: Literal["awake", "sleeping", "tired"]
    last_user_ts: int
    wake_at: int | None = None

    def as_dict(self) -> dict[str, str | int | None]:
        return asdict(self)


def read_state(data_dir: Path) -> State | None:
    try:
        with (data_dir / "state.json").open("rb") as stream:
            content = stream.read(_MAX_BYTES + 1)
        if len(content) > _MAX_BYTES:
            raise ValueError("Snapshot too large")
        row = json.loads(content)
        if not isinstance(row, dict) or row.keys() != {"state", "last_user_ts", "wake_at"}:
            raise ValueError("Incomplete snapshot")
        state, last_user_ts, wake_at = row["state"], row["last_user_ts"], row["wake_at"]
        if state not in ("awake", "sleeping", "tired") or type(last_user_ts) is not int:
            raise ValueError("Invalid snapshot state")
        if state == "sleeping":
            if type(wake_at) is not int or wake_at <= last_user_ts:
                raise ValueError("Invalid wake time")
        elif wake_at is not None:
            raise ValueError("Unexpected wake time")
        return State(state, last_user_ts, wake_at)
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        logger.error("Invalid human-state snapshot; rebuilding on a completed turn")
        return None
    except OSError:
        logger.exception("Cannot read human-state snapshot")
        return None


def write_state(data_dir: Path, state: State | None) -> None:
    target = data_dir / "state.json"
    temporary: Path | None = None
    try:
        if state is None:
            # No usable activity: invalidate any older snapshot without creating a directory.
            target.unlink(missing_ok=True)
            return
        encoded = json.dumps(state.as_dict(), allow_nan=False).encode("utf-8") + b"\n"
        if len(encoded) > _MAX_BYTES:
            raise ValueError("Snapshot too large")
        data_dir.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="wb", dir=data_dir, prefix=".state-", suffix=".json", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(encoded)
        os.replace(temporary, target)
        temporary = None
    except (OSError, ValueError, TypeError):
        logger.exception("Cannot write human-state snapshot")
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                logger.exception("Cannot remove human-state temporary file")
