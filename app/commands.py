"""Command registration shared by the terminal and gateway adapters."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass

from app.command_names import RESERVED_COMMAND_NAMES
from app.media_service import MediaCapabilityError

logger = logging.getLogger(__name__)

_COMMAND_NAME = re.compile(r"/[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")

_MOD_COMMAND_FAILED = "命令执行失败"
_MOD_COMMAND_INVALID = "命令返回了无效结果"


@dataclass(frozen=True)
class CommandSpec:
    name: str
    handler: Callable[[str], str]
    admin_only: bool
    usage: str


class CommandRegistry:
    def __init__(self) -> None:
        self._commands: dict[str, CommandSpec] = {}

    def register(self, name: str, handler: Callable[[str], str], *, admin_only: bool, usage: str) -> None:
        if name in self:
            raise ValueError(f"command already registered: {name}")
        self._commands[name] = CommandSpec(name, handler, admin_only, usage)

    def get(self, name: str) -> CommandSpec | None:
        return self._commands.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(self._commands)

    def __contains__(self, name: str) -> bool:
        return name in self._commands


def build_default_registry(
    snapshot_service: Callable[[str], str],
    reembed_service: Callable[[str], str] | None = None,
) -> CommandRegistry:
    registry = CommandRegistry()
    registry.register("/snapshot", snapshot_service, admin_only=True, usage="/snapshot [dry]")
    if reembed_service is not None:
        registry.register("/reembed", reembed_service, admin_only=True, usage="/reembed [dry]")
    return registry


@dataclass(frozen=True)
class ModCommandSpec:
    """One host-managed mod command; the owner and the admin requirement are host-assigned."""

    name: str
    owner: str
    handler: Callable[[str], str]
    usage: str


class ModCommandRegistry:
    """Admin-only mod command table owned by the host.

    Mods never declare permission or ownership: :meth:`register` takes the owner from the host,
    every entry is admin-only by construction, and the built-in plus reserved names stay out of
    reach. A published registry is never mutated again (see :meth:`adopt`), so dispatch can run
    without any host lock while a new generation is being built.
    """

    def __init__(self, *, reserved: frozenset[str] | None = None) -> None:
        self._commands: dict[str, ModCommandSpec] = {}
        self._reserved = RESERVED_COMMAND_NAMES if reserved is None else frozenset(reserved)

    def register(self, owner: str, name: str, handler: Callable[[str], str], *, usage: str = "") -> bool:
        """Register one admin-only command; False means rejected and nothing was stored."""
        if not isinstance(owner, str) or not owner.strip():
            return False
        if not isinstance(name, str) or not _COMMAND_NAME.fullmatch(name):
            return False
        if name in self._reserved or name in self._commands:
            return False
        if not callable(handler):
            return False
        if not isinstance(usage, str):
            return False
        self._commands[name] = ModCommandSpec(name, owner, handler, usage)
        return True

    def adopt(self, other: "ModCommandRegistry") -> bool:
        """Atomically merge another registry; a single conflict leaves this one untouched."""
        if not isinstance(other, ModCommandRegistry):
            return False
        incoming = dict(other._commands)
        for name in incoming:
            if name in self._reserved or name in self._commands:
                return False
        self._commands.update(incoming)
        return True

    def dispatch(self, name: str, argument: str, *, is_admin: bool) -> str | None:
        """Run one registered command; None means not hit or not permitted, never an error."""
        if not isinstance(name, str) or not isinstance(argument, str):
            return None
        spec = self._commands.get(name)
        if spec is None:
            return None
        # Permission is checked before the callback: a non-admin never reaches mod code.
        if is_admin is not True:
            return None
        try:
            result = spec.handler(argument)
        except MediaCapabilityError:
            # MediaService already logged the missing capability.
            return _MOD_COMMAND_FAILED
        except (Exception, SystemExit) as exc:
            # The exception text never leaves the process: only the command and the type name.
            logger.error("mod command %s failed: %s", _safe(name), _safe_type(exc))
            return _MOD_COMMAND_FAILED
        if not isinstance(result, str):
            logger.error("mod command %s returned an invalid result", _safe(name))
            return _MOD_COMMAND_INVALID
        return result

    def get(self, name: str) -> ModCommandSpec | None:
        return self._commands.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(self._commands)

    def __contains__(self, name: str) -> bool:
        return name in self._commands


def _safe(value: object) -> str:
    """Log-safe label: control characters are dropped so a mod cannot forge log lines.

    Total by construction: a hostile ``__str__`` or a non-str label must never turn an already
    isolated command failure into an exception that escapes :meth:`ModCommandRegistry.dispatch`.
    """
    try:
        text = value if type(value) is str else str(value)
        if type(text) is not str:
            return "***"
        # Bound the work before scanning: a label can never legitimately be this long.
        cleaned = "".join(char for char in text[:256] if type(char) is str and char.isprintable())
    except Exception:
        return "***"
    return cleaned[:64] or "***"


def _safe_type(exc: object) -> str:
    """Exception type label for a log line; never the message and never a raising attribute."""
    try:
        name = type(exc).__name__
    except Exception:
        return "***"
    return _safe(name)
