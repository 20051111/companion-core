"""Command registration shared by the terminal and gateway adapters."""

from collections.abc import Callable
from dataclasses import dataclass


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


def build_default_registry(snapshot_service: Callable[[str], str]) -> CommandRegistry:
    registry = CommandRegistry()
    registry.register("/snapshot", snapshot_service, admin_only=True, usage="/snapshot [dry]")
    return registry
