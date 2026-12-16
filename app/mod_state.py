"""Versioned peer snapshots shared by foreground hooks and scheduled jobs."""

from collections.abc import Callable
from copy import deepcopy
from threading import RLock
from types import ModuleType


class ModStateCache:
    def __init__(self) -> None:
        # Registry replacement and cache invalidation share this critical section.
        self.lock = RLock()
        self._sequence = 0
        self._versions: dict[str, int] = {}
        self._states: dict[str, dict] = {}

    def clear(self) -> None:
        with self.lock:
            self._states.clear()
            self._versions.clear()

    def read(self, name: str) -> dict:
        with self.lock:
            state = self._states.get(name)
        return {} if state is None else deepcopy(state)

    def refresh(
        self,
        registry: Callable[[], dict[str, ModuleType]],
        sample: Callable[[str, ModuleType], dict | None],
    ) -> None:
        """Registry identity marks a load generation; None leaves the last good value intact."""
        with self.lock:
            modules = registry()
            for stale in self._states.keys() - modules.keys():
                del self._states[stale]
                self._versions.pop(stale, None)
            entries = tuple(modules.items())
        for name, module in entries:
            with self.lock:
                if modules is not registry():
                    return
                self._sequence += 1
                version = self._sequence
            # Attribute lookup, callbacks and deepcopy may all run arbitrary mod code.
            snapshot = sample(name, module)
            if snapshot is None:
                continue
            with self.lock:
                if modules is not registry() or modules.get(name) is not module:
                    continue
                if version > self._versions.get(name, 0):
                    self._states[name] = snapshot
                    self._versions[name] = version
