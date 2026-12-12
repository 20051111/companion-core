"""Mood-state mod hooks."""
from __future__ import annotations

from .inject import current_state, dynamic_blocks, on_process_start, on_turn_end

__all__ = ("current_state", "dynamic_blocks", "on_process_start", "on_turn_end")
