"""Pure mood-state model; only numeric observations survive a turn."""
from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Params:
    initial_energy: int = 50
    initial_clingy: int = 20
    min_value: int = 0
    max_value: int = 100
    energy_half_life_sec: int = 6 * 3600
    clingy_half_life_sec: int = 3 * 3600
    long_gap_sec: int = 2 * 3600
    burst_threshold: int = 3
    burst_energy_step: int = 8
    long_user_energy_step: int = 6
    long_user_chars: int = 120
    long_gap_clingy_step: int = 10
    burst_clingy_step: int = 8
    short_reply_clingy_step: int = 4
    short_reply_chars: int = 20
    reply_ratio_energy_step: int = 4

    def __post_init__(self) -> None:
        if not 0 <= self.min_value <= self.max_value <= 100:
            raise ValueError("mood-state bounds must lie within 0–100")


@dataclass(frozen=True)
class State:
    energy: int
    clingy: int
    updated_at: int | None = None
    last_user_chars: int = 0
    last_reply_chars: int = 0
    schema: int = 1

    @classmethod
    def initial(cls, params: Params) -> State:
        return cls(_clamp(params.initial_energy, params), _clamp(params.initial_clingy, params))


@dataclass(frozen=True)
class Signals:
    now: int
    user_chars: int
    msg_count: int
    reply_chars: int


def _clamp(value: int, params: Params) -> int:
    return int(max(params.min_value, min(params.max_value, value)))


def decay(value: int, elapsed_sec: int, params: Params, *, half_life_sec: int) -> int:
    elapsed = max(0, elapsed_sec)
    if not elapsed:
        return _clamp(value, params)
    if half_life_sec == 0:
        return params.min_value
    lower = params.min_value
    return _clamp(round(lower + (value - lower) * 0.5 ** (elapsed / half_life_sec)), params)


def update(prev: State | None, signals: Signals, params: Params) -> State:
    prev = prev if prev is not None else State.initial(params)
    elapsed = max(0, signals.now - prev.updated_at) if prev.updated_at is not None else 0
    energy = decay(prev.energy, elapsed, params, half_life_sec=params.energy_half_life_sec)
    clingy = decay(prev.clingy, elapsed, params, half_life_sec=params.clingy_half_life_sec)

    if signals.user_chars >= params.long_user_chars:
        energy += params.long_user_energy_step
    if signals.msg_count >= params.burst_threshold:
        energy += params.burst_energy_step
        clingy += params.burst_clingy_step
    # Compare against the previous user length without dividing or rounding the ratio.
    if 0 < prev.last_user_chars <= signals.reply_chars <= 4 * prev.last_user_chars:
        energy += params.reply_ratio_energy_step
    if prev.updated_at is not None and elapsed >= params.long_gap_sec:
        clingy += params.long_gap_clingy_step
    if signals.reply_chars < params.short_reply_chars:
        clingy += params.short_reply_clingy_step

    return State(
        energy=_clamp(energy, params),
        clingy=_clamp(clingy, params),
        updated_at=signals.now,
        last_user_chars=signals.user_chars,
        last_reply_chars=signals.reply_chars,
    )
