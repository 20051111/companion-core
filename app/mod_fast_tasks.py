"""Validated declarations for Mod work on the shared serial executor."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from threading import TIMEOUT_MAX


def _seconds(value: object, field: str) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{field} must be a positive finite number")
    try:
        seconds = float(value)
    except OverflowError:
        raise ValueError(f"{field} is out of range") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{field} must be a positive finite number")
    return seconds


def validate_fast_task(callback: Callable[..., object], priority: str, timeout: float | None) -> float | None:
    """Validate both immediate and periodic submissions before touching the queue."""
    if not callable(callback):
        raise TypeError("callback must be callable")
    if type(priority) is not str or priority not in ("high", "normal", "low"):
        raise ValueError("invalid fast worker priority")
    if timeout is None:
        return None
    seconds = _seconds(timeout, "timeout")
    if seconds > TIMEOUT_MAX:  # The executor passes the remaining budget to Lock.acquire.
        raise ValueError("timeout exceeds the platform limit")
    return seconds


@dataclass(frozen=True, slots=True)
class FastWorkerJob:
    interval: float
    callback: Callable[..., object]
    priority: str = "normal"
    timeout: float | None = None
    # Host-private submission gate: called with the delivery callable, returns the queue future
    # or ``None`` when the snapshot is stale. ``None`` keeps every unbound (legacy) job working.
    guard: Callable[[Callable[[], object]], object] | None = None

    def __post_init__(self) -> None:
        interval = _seconds(self.interval, "interval")
        # Match AsyncWorker's one-second minimum without importing the scheduler.
        if interval < 1.0:
            raise ValueError("interval must be at least one second")
        timeout = validate_fast_task(self.callback, self.priority, self.timeout)
        if self.guard is not None and not callable(self.guard):
            raise TypeError("guard must be callable or None")
        object.__setattr__(self, "interval", interval)
        object.__setattr__(self, "timeout", timeout)
