"""Command names reserved by the CLI, QQ gateway and host."""

# Host extensions are reserved even before registration; built-ins are never extensions.
HOST_COMMAND_NAMES = frozenset({"/match"})
BUILTIN_COMMAND_NAMES = frozenset({
    "/exit", "/quit", "/stats", "/evict", "/purify", "/search",
    "/prompt", "/history", "/snapshot", "/digest", "/reembed",
})
RESERVED_COMMAND_NAMES = BUILTIN_COMMAND_NAMES | HOST_COMMAND_NAMES
