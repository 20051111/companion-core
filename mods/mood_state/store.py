"""Bounded read and atomic replacement of mood-state's numeric snapshot."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, fields
from pathlib import Path
from tempfile import NamedTemporaryFile

from .state import Params, State

logger = logging.getLogger(__name__)

_MAX_BYTES = 1_000_000


def _target(data_dir: Path) -> Path:
    path = data_dir / "state.json"
    if path.resolve() != path.absolute():
        raise ValueError("redirected state path")
    return path


def load(data_dir: Path, params: Params) -> State:
    try:
        with _target(data_dir).open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("oversize state")
        data = json.loads(raw.decode("utf-8"))
        if (
            not isinstance(data, dict)
            or data.keys() != {field.name for field in fields(State)}
            or any(type(value) is not int for value in data.values())
            or data["schema"] != 1
            or not 0 <= data["energy"] <= 100
            or not 0 <= data["clingy"] <= 100
            or min(data["last_user_chars"], data["last_reply_chars"]) < 0
        ):
            raise ValueError("invalid state fields")
        return State(**data)
    except FileNotFoundError:
        logger.debug("mood-state snapshot missing; using initial state")
    except (ValueError, RecursionError):
        logger.warning("mood-state snapshot invalid; using initial state")
    except (OSError, RuntimeError):
        logger.exception("mood-state snapshot unreadable; using initial state")
    return State.initial(params)


def save(data_dir: Path, state: State) -> bool:
    temporary: Path | None = None
    try:
        path = _target(data_dir)
        content = json.dumps(asdict(state), separators=(",", ":")).encode("utf-8")
        if state.updated_at is None or len(content) > _MAX_BYTES:
            raise ValueError("invalid snapshot for persistence")
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            dir=path.parent, prefix=".state-", suffix=".json", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        return True
    except (OSError, ValueError, RuntimeError):
        logger.exception("mood-state snapshot write failed")
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                logger.exception("mood-state temporary snapshot cleanup failed")
