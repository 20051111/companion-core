"""Thread-safe rule registry with foreground-only follow-up windows."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from threading import Lock
from typing import Protocol

from app.rule_patterns import compile_patterns


logger = logging.getLogger(__name__)

_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
_MAX_RULES = 1024
_MAX_CARRY_TURNS = 100


class _Patterns(Protocol):
    def matches(self, text: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class RuleHit:
    owner: str
    rule_id: str
    carried: bool
    fragment: str | None = None


@dataclass(slots=True)
class _Rule:
    patterns: _Patterns
    carry_turns: int
    remaining: int = 0


_Snapshot = tuple[tuple[str, str, _Patterns], ...]


def _valid_id(value: object) -> bool:
    return type(value) is str and _IDENTIFIER.fullmatch(value) is not None


def _log_failure(error_type: str) -> None:
    logger.error("rule_matcher: rule match failed: %s", error_type)


def _direct_hit(
    owner: str, rule_id: str, patterns: _Patterns, text: str,
    deferred_errors: list[str] | None = None,
) -> RuleHit | None:
    try:
        first_match = getattr(patterns, "first_match", None)
        if first_match is None:
            # Legacy boolean-only matchers cannot supply a fragment.
            return RuleHit(owner, rule_id, False) if patterns.matches(text) else None
        fragment = first_match(text)
        if isinstance(fragment, str):
            return RuleHit(owner, rule_id, False, fragment)
    except (Exception, SystemExit) as exc:
        # Treat failures as misses; retain neither exception text nor traceback.
        if deferred_errors is None:
            _log_failure(type(exc).__name__)
        else:
            deferred_errors.append(type(exc).__name__)
    return None


def _direct_hits(snapshot: _Snapshot, text: str) -> tuple[RuleHit, ...]:
    if not isinstance(text, str):
        return ()
    return tuple(
        hit
        for owner, rule_id, patterns in snapshot
        if (hit := _direct_hit(owner, rule_id, patterns, text)) is not None
    )


class RuleMatcher:
    def __init__(self) -> None:
        self._lock = Lock()
        self._rules: dict[tuple[str, str], _Rule] = {}

    @property
    def has_rules(self) -> bool:
        with self._lock:
            return bool(self._rules)

    def register(
        self,
        owner: str,
        rule_id: str,
        *,
        keywords: Iterable[str] = (),
        regexes: Iterable[str] = (),
        carry_turns: int = 0,
    ) -> bool:
        if not (_valid_id(owner) and _valid_id(rule_id)):
            return False
        if type(carry_turns) is not int or not 0 <= carry_turns <= _MAX_CARRY_TURNS:
            return False
        # Compile before acquiring the lock: invalid updates leave even the
        # current countdown intact, and input iterators never run under lock.
        try:
            patterns = compile_patterns(keywords=keywords, regexes=regexes)
        except Exception:
            return False
        key = (owner, rule_id)
        with self._lock:
            if len(self._rules) >= _MAX_RULES and key not in self._rules:
                return False
            self._rules[key] = _Rule(patterns, carry_turns)
            return True

    def unregister(self, owner: str, rule_id: str) -> bool:
        if not (_valid_id(owner) and _valid_id(rule_id)):
            return False
        with self._lock:
            return self._rules.pop((owner, rule_id), None) is not None

    def unregister_owner(self, owner: str) -> None:
        if not _valid_id(owner):
            return
        with self._lock:
            for key in tuple(self._rules):
                if key[0] == owner:
                    del self._rules[key]

    def clear(self) -> None:
        with self._lock:
            self._rules.clear()

    def scan_turn(self, text: str) -> tuple[RuleHit, ...]:
        """Advance all windows exactly once, atomically with respect to updates."""
        with self._lock:
            if not self._rules or not isinstance(text, str):
                return ()
            hits = []
            errors: list[str] = []
            for (owner, rule_id), rule in self._rules.items():
                hit = _direct_hit(owner, rule_id, rule.patterns, text, errors)
                if hit is not None:
                    rule.remaining = rule.carry_turns
                    hits.append(hit)
                elif rule.remaining:
                    rule.remaining -= 1
                    hits.append(RuleHit(owner, rule_id, True))
        # Logging handlers may re-enter the registry; never call them under Lock.
        for error_type in errors:
            _log_failure(error_type)
        return tuple(hits)

    def _snapshot(self, owner: str | None = None) -> _Snapshot:
        if owner is not None and not _valid_id(owner):
            return ()
        with self._lock:
            return tuple(
                (name, rule_id, rule.patterns)
                for (name, rule_id), rule in self._rules.items()
                if owner is None or owner == name
            )

    def preview(self, text: str) -> tuple[RuleHit, ...]:
        snapshot = self._snapshot()
        return _direct_hits(snapshot, text) if snapshot else ()

    def scan_history(
        self, texts: Iterable[str], *, owner: str | None = None
    ) -> tuple[tuple[RuleHit, ...], ...]:
        """Use one pattern snapshot without locking over the caller's iterator."""
        snapshot = self._snapshot(owner)
        if not snapshot:
            return ()
        return tuple(_direct_hits(snapshot, text) for text in texts)
