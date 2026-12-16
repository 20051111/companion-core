"""Generation-scoped rule bindings for ModHost (CC-11)."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from threading import RLock

from app.rule_matcher import RuleHit, RuleMatcher


class RuleView:
    """Host scan surface for one generation; no registry mutation methods."""

    __slots__ = ("__matcher",)

    def __init__(self, matcher: RuleMatcher) -> None:
        self.__matcher = matcher

    @property
    def has_rules(self) -> bool:
        return self.__matcher.has_rules

    def scan_turn(self, text: str) -> tuple[RuleHit, ...]:
        return self.__matcher.scan_turn(text)

    def preview(self, text: str) -> tuple[RuleHit, ...]:
        return self.__matcher.preview(text)


class _Generation:
    def __init__(self) -> None:
        self.matcher = RuleMatcher()
        self.view = RuleView(self.matcher)
        self.owners: dict[str, RuleHandle] = {}
        self.binding = 0

    def retire(self) -> None:
        self.owners.clear()
        self.matcher.clear()


class RuleHandle:
    """Only the exact handle retained for this owner may access its rules."""

    __slots__ = ("__lock", "__generation", "__owner")

    def __init__(self, lock: AbstractContextManager, generation: _Generation, owner: str) -> None:
        self.__lock = lock
        self.__generation = generation
        self.__owner = owner

    def _active_locked(self) -> bool:
        return self.__generation.owners.get(self.__owner) is self

    def register(
        self,
        rule_id: str,
        *,
        keywords: Iterable[str] = (),
        regexes: Iterable[str] = (),
        carry_turns: int = 0,
    ) -> bool:
        # RuleMatcher accepts only plain built-in pattern containers and strings.
        # Serialize the complete update with revocation, including failed binds.
        with self.__lock:
            return self._active_locked() and self.__generation.matcher.register(
                self.__owner, rule_id, keywords=keywords, regexes=regexes, carry_turns=carry_turns
            )

    def unregister(self, rule_id: str) -> bool:
        with self.__lock:
            return self._active_locked() and self.__generation.matcher.unregister(self.__owner, rule_id)

    def scan_history(self, texts: Iterable[str]) -> tuple[tuple[RuleHit, ...], ...]:
        with self.__lock:
            if not self._active_locked():
                return ()
            matcher = self.__generation.matcher
        hits = matcher.scan_history(texts, owner=self.__owner)
        # The iterator itself may have triggered a reload or shutdown.
        with self.__lock:
            return hits if self._active_locked() else ()


class ModRuleState:
    """Share the host cache lock for publication, never for a Mod hook or history iterator."""

    def __init__(self, lock: AbstractContextManager | None = None) -> None:
        self._lock = lock if lock is not None else RLock()
        self._current: _Generation | None = None
        self._building: _Generation | None = None

    def begin_locked(self) -> _Generation:
        if self._building is not None:
            self._building.retire()
        self._building = _Generation()
        return self._building

    def bind(self, building: _Generation, owner: str, hook: Callable[[RuleHandle], object]) -> bool:
        with self._lock:
            if (building is not self._building or building is None or type(owner) is not str
                    or not owner or owner in building.owners):
                return False
            handle = RuleHandle(self._lock, building, owner)
            building.owners[owner] = handle
            building.binding += 1
        completed = False
        try:
            hook(handle)
            completed = True
        finally:
            # Propagate hook failures to ModHost's existing isolation boundary.
            with self._lock:
                building.binding -= 1
                live = building is self._building
                if live and not completed:
                    del building.owners[owner]
                    building.matcher.unregister_owner(owner)
        return live

    def finish_locked(self, building: _Generation, *, publish: bool) -> bool:
        if building is None or building is not self._building:
            return False
        self._building = None
        if not publish or building.binding:
            building.retire()
            return False
        if self._current is not None:
            self._current.retire()
        self._current = building
        return True

    def current(self) -> RuleView | None:
        """Return the published scan view, or None on the no-rules fast path."""
        with self._lock:
            if self._current is None or not self._current.matcher.has_rules:
                return None
            return self._current.view

    def close(self) -> None:
        with self._lock:
            for generation in (self._building, self._current):
                if generation is not None:
                    generation.retire()
            self._building = self._current = None
