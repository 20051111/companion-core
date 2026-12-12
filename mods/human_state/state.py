"""Infer human-state from local time and the user activity timestamps."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.mod_host import GateSignal, TurnInfo

from . import sources, store
from .params import DEFAULTS, Params, load_params
from .store import State

logger = logging.getLogger(__name__)


def _in_window(hour: int, start: int, end: int) -> bool:
    if start > end:
        return hour >= start or hour < end
    return start <= hour < end


def _wake_at(now: int, local_now: datetime, end_hour: int) -> int:
    end = local_now.replace(hour=end_hour % 24, minute=0, second=0, microsecond=0, fold=0)
    if end_hour == 24 or end.timestamp() <= now:
        end += timedelta(days=1)
    return int(end.timestamp())


def judge(user_timestamps: Iterable[int], now: int, local_tz: ZoneInfo, params: Params = DEFAULTS) -> State | None:
    """Judge the already-filtered set of candidate timestamps."""
    last_user_ts = max(user_timestamps, default=None)
    if last_user_ts is None:
        return None
    silence = now - last_user_ts
    local_now = datetime.fromtimestamp(now, tz=local_tz)
    hour = local_now.hour
    if _in_window(hour, params.sleep_start_hour, params.sleep_end_hour) and silence >= params.silence_threshold_sec:
        return State("sleeping", last_user_ts, _wake_at(now, local_now, params.sleep_end_hour))
    if _in_window(hour, params.late_night_start_hour, params.late_night_end_hour) and silence < 30 * 60:
        return State("tired", last_user_ts)
    return State("awake", last_user_ts)


@dataclass(frozen=True, slots=True)
class HumanState:
    data_dir: Path
    raw_log_path: Path
    db_path: Path
    timezone: ZoneInfo
    params: Params | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.params is None:
            object.__setattr__(self, "params", DEFAULTS)

    def _judge_turn(self, now: int, before_msg_id: int | None = None) -> State | None:
        cursor = sources.read_cursor(self.db_path)
        activity = sources.read_user_activity(self.raw_log_path, cursor)
        timestamps = (ts for msg_id, ts in activity if before_msg_id is None or msg_id < before_msg_id)
        assert self.params is not None  # resolved in __post_init__
        return judge(timestamps, now, self.timezone, self.params)

    def gate_signal(self, turn: TurnInfo) -> GateSignal | None:
        if not turn.msg_ids:
            return None
        try:
            # The host already appended this batch; silence is measured before it.
            result = self._judge_turn(turn.now, before_msg_id=min(turn.msg_ids))
            if result is not None and result.state == "sleeping":
                return GateSignal(state="sleeping", wake_at=result.wake_at)
        except Exception:
            logger.exception("Human-state gate check failed; allowing turn")
        return None

    def on_turn_end(self, turn: TurnInfo, reply: str) -> None:
        try:
            store.write_state(self.data_dir, self._judge_turn(turn.now))
        except Exception:
            logger.exception("Human-state snapshot refresh failed")

    def current_state(self) -> dict[str, str | int | None]:
        snapshot = store.read_state(self.data_dir)
        return snapshot.as_dict() if snapshot is not None else {"state": "unknown"}


_runtime: HumanState | None = None


def on_process_start() -> None:
    global _runtime
    _runtime = None
    try:
        root = sources.find_repo_root(__file__)
        if root is None:
            return
        inputs = sources.load_inputs(root)
        if inputs is not None:
            data_dir = root / "modsdata/human_state"
            params = load_params(data_dir, DEFAULTS)
            _runtime = HumanState(data_dir, inputs.raw_log_path, inputs.db_path, inputs.timezone, params=params)
    except Exception:
        logger.exception("Human-state startup failed; running without data")


def gate_signal(turn: TurnInfo) -> GateSignal | None:
    return _runtime.gate_signal(turn) if _runtime is not None else None


def on_turn_end(turn: TurnInfo, reply: str) -> None:
    if _runtime is not None:
        _runtime.on_turn_end(turn, reply)


def current_state() -> dict[str, str | int | None]:
    return _runtime.current_state() if _runtime is not None else {"state": "unknown"}
