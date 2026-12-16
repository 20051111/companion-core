"""Generation-scoped publication of admin command tables for ModHost."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from threading import RLock

from app.command_names import BUILTIN_COMMAND_NAMES, HOST_COMMAND_NAMES
from app.commands import ModCommandRegistry


class ModCommandState:
    def __init__(self, lock: AbstractContextManager | None = None) -> None:
        self._lock = lock if lock is not None else RLock()
        self._mods = ModCommandRegistry()
        self._host = ModCommandRegistry(reserved=BUILTIN_COMMAND_NAMES)
        self._building: ModCommandRegistry | None = None

    # ModHost holds the shared cache lock across each transition and its own snapshot updates.
    def begin_locked(self) -> ModCommandRegistry:
        """The private staging table itself is the unique token for the entire load."""
        self._building = ModCommandRegistry()
        return self._building

    def finish_locked(self, building: ModCommandRegistry, *, publish: bool) -> bool:
        """A superseded load must neither publish nor cancel its successor."""
        if self._building is not building:
            return False
        self._building = None
        if publish:
            self._mods = building
        return publish

    def loading_locked(self) -> bool:
        return self._building is not None

    def bind(self, building: ModCommandRegistry, owner: str, hook: Callable) -> bool:
        """Stage one hook outside the lock; only a conflict warrants a warning."""
        staging = ModCommandRegistry()
        active = True

        def register(command_name: str, handler: Callable[[str], str], *, usage: str = "") -> bool:
            with self._lock:
                if not active or self._building is not building:
                    return False
                return staging.register(owner, command_name, handler, usage=usage)

        try:
            hook(register)
        finally:
            with self._lock:
                active = False
        with self._lock:
            return self._building is not building or building.adopt(staging)

    def register_host(self, name: str, handler: Callable[[str], str], *, usage: str = "") -> bool:
        if not isinstance(name, str) or name not in HOST_COMMAND_NAMES:
            return False
        with self._lock:
            updated = ModCommandRegistry(reserved=BUILTIN_COMMAND_NAMES)
            if not updated.adopt(self._host) or not updated.register("host", name, handler, usage=usage):
                return False
            self._host = updated
            return True

    def dispatch(self, name: str, argument: str, *, is_admin: bool) -> str | None:
        with self._lock:
            host, mods = self._host, self._mods
        result = host.dispatch(name, argument, is_admin=is_admin)
        if result is not None:
            return result
        return mods.dispatch(name, argument, is_admin=is_admin)

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return self._mods.names()

    def close(self) -> None:
        with self._lock:
            self._building = None
            self._mods = ModCommandRegistry()
            self._host = ModCommandRegistry(reserved=BUILTIN_COMMAND_NAMES)
