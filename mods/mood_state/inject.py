"""Lifecycle adapter and objective dynamic-block rendering for mood-state."""
from __future__ import annotations

import logging
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from .params import DEFAULTS, Params, load_params
from .state import Signals, State, update
from .store import load, save

if TYPE_CHECKING:
    from app.mod_host import TurnInfo

logger = logging.getLogger(__name__)


class MoodState:
    def __init__(self, data_dir: Path, params: Params | None = None) -> None:
        self._data_dir = data_dir
        self.params = DEFAULTS if params is None else params
        self.state = load(data_dir, self.params)

    def advance(self, turn: TurnInfo, reply: str) -> None:
        signals = Signals(turn.now, len(turn.text), len(turn.msg_ids), len(reply.replace("|||", "")))
        self.state = update(self.state, signals, self.params)
        save(self._data_dir, self.state)


def render_block(state: State) -> str:
    energy, clingy = state.energy, state.clingy
    if any(type(value) is not int or not 0 <= value <= 100 for value in (energy, clingy)):
        raise ValueError("mood-state values must be integers between 0 and 100")
    return f'<mood_momentum energy="{energy}" clingy="{clingy}">活力 {energy} 黏人 {clingy}</mood_momentum>'


_mood: MoodState | None = None


def _find_repo_root() -> Path | None:
    for parent in Path(__file__).resolve().parents:
        if (parent / "ARCHITECTURE.md").is_file() and (parent / "config.example.yaml").is_file():
            return parent
    return None


def on_process_start() -> None:
    global _mood
    _mood = None
    try:
        root = _find_repo_root()
        if root is None:
            logger.warning("mood-state repo root not found; module remains uninitialized")
            return
        data_dir = root / "modsdata" / "mood_state"
        params = load_params(data_dir, DEFAULTS)
        _mood = MoodState(data_dir, params=params)
    except (OSError, RuntimeError):
        logger.exception("mood-state initialization failed")


def on_turn_end(turn: TurnInfo, reply: str) -> None:
    if _mood is not None:
        try:
            _mood.advance(turn, reply)
        except Exception:
            logger.exception("mood-state turn update failed")
            raise


def dynamic_blocks(turn: TurnInfo) -> tuple[str, ...]:
    if _mood is None or _mood.state.updated_at is None:
        return ()
    try:
        return (render_block(_mood.state),)
    except Exception:
        logger.exception("mood-state block rendering failed")
        raise


def current_state() -> dict[str, int | None]:
    return {} if _mood is None else asdict(_mood.state)
