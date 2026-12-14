"""Local mod declarations, callback isolation, mod-owned storage, and the inter-mod channel.

Enabled mods are trusted in-process Python code; the host APIs do not sandbox it.
"""

from __future__ import annotations

import importlib
import importlib.util
import keyword
import logging
import math
import os
import re
import stat
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from importlib.machinery import ModuleSpec
from pathlib import Path, PureWindowsPath
from types import MappingProxyType, ModuleType
from typing import Protocol, TypeVar

import yaml

from app.config import Config
from app.llm import AgyCliClient, ChatClient

logger = logging.getLogger(__name__)

_last_bg_warning: dict[str, float] = {}

_MAX_BYTES = 20 * 1024 * 1024
_TEXT_SUFFIXES = {".md", ".txt", ".json", ".jsonl", ".yaml", ".yml"}
_ALLOWED_SUFFIXES = _TEXT_SUFFIXES | {".sqlite"}
_SECRET = re.compile(
    r"sk-[A-Za-z0-9]|AIza[0-9A-Za-z_-]|Bearer |ghp_[A-Za-z0-9]|github_pat_|base64,"
    r"|(?:api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[0-9A-Za-z_\-]{24,}",
    re.IGNORECASE,
)
_MODULE = re.compile(r"[A-Za-z0-9_.]+")
T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class ModDeclaration:
    name: str
    module: str
    snapshot_exclude: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TurnInfo:
    msg_ids: tuple[int, ...]
    text: str
    now: int


@dataclass(frozen=True, slots=True)
class GateSignal:
    state: str
    wake_at: int | None = None


@dataclass(frozen=True, slots=True)
class OutboundMessage:
    text: str
    media: tuple[str, ...] = ()


GATE_SLEEPING = "sleeping"          # 唯一会触发拦截的 state
MAX_DYNAMIC_BLOCKS = 4              # 挂钩 2 块数上限（模块常量，不进 config）
MAX_DYNAMIC_BLOCK_CHARS = 2000      # 挂钩 2 单块长度上限（模块常量，不进 config）
PENDING_INBOX_KEY = "pending_inbox" # system_state 键：推理闸门未回复水位
_STATE_REFRESH_HOOKS = frozenset({"on_turn_end", "on_process_start"})  # 这些钩子正常返回后刷新 peer_state 缓存
_MAX_EVENT_DEPTH = 8               # 事件嵌套投递深度上限（防订阅方重入环路）
_STATE_FAILED = object()           # exposed_state() 经 call() 失败时的哨兵，区别于非法返回值


class ReadOnlyView(Protocol):
    """Implementations must return immutable copies; the host does not copy again."""

    def active_window(self) -> tuple: ...
    def last_recalled(self) -> tuple: ...
    def system_state(self, key: str) -> object: ...


class Peer:
    """Collaboration handle bound to one host and one fixed publisher; it forwards nothing else."""

    __slots__ = ("_host", "_publisher")

    def __init__(self, host: ModHost, publisher: str) -> None:
        self._host = host
        self._publisher = publisher

    def publish(self, name: str, payload: dict) -> None:
        self._host.publish(self._publisher, name, payload)

    def peer_state(self, mod_name: str) -> dict:
        return self._host.peer_state(mod_name)


class ReadOnlyViewHandle:
    """Read-only data port bound to one host; it forwards nothing else and offers no write path."""

    __slots__ = ("_host",)

    def __init__(self, host: ModHost) -> None:
        self._host = host

    def active_window(self) -> tuple:
        return call("mod_host.view", self._isolated, self._host.active_window, default=())

    def last_recalled(self) -> tuple:
        return call("mod_host.view", self._isolated, self._host.last_recalled, default=())

    def system_state(self, key: str) -> object:
        if not isinstance(key, str):
            return None
        return call("mod_host.view", self._host.system_state, key)

    @staticmethod
    def _isolated(source: Callable[[], tuple]) -> tuple:
        """Immutable copy; a value that cannot be copied falls back to an empty tuple via call()."""
        return tuple(deepcopy(source()))


def _label(value: str) -> str:
    return "***" if _SECRET.search(value) or any(ord(c) < 32 for c in value) else value


def _relative_label(value: object) -> str:
    if not isinstance(value, str) or PureWindowsPath(value).anchor or value.startswith("/"):
        return "***"
    return _label(value)


def _publisher_label(value: object) -> str:
    return _label(value) if isinstance(value, str) else "***"


def call(name: str, fn: Callable[..., T], *args: object, default: T | None = None) -> T | None:
    try:
        return fn(*args)
    except Exception as exc:
        try:
            message = str(exc)
        except Exception:
            message = "***"
        info = True
        # A traceback can repeat the secret in source lines or chained exceptions.
        if message == "***" or _SECRET.search(message) or _SECRET.search("".join(traceback.format_exception(exc))):
            safe = Exception("***")
            info = (Exception, safe, None)
        if _SECRET.search(message):
            message = "***"
        logger.error("mod_host: %s failed: %s: %s", _label(name), _label(type(exc).__name__), message, exc_info=info)
        return default


def _linked(path: Path) -> bool:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    if hasattr(path, "is_junction"):
        return path.is_junction()
    return getattr(info, "st_reparse_tag", None) == stat.IO_REPARSE_TAG_MOUNT_POINT


def _identifier_path(value: object) -> bool:
    return isinstance(value, str) and all(part.isidentifier() for part in value.split("."))


class BackendRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, Callable[..., object]] = {}

    def register(self, name: str, factory: Callable[..., object]) -> bool:
        if not _identifier_path(name) or not callable(factory):
            logger.warning("mod_host: invalid backend name or factory")
            return False
        if name in self._factories:
            logger.warning("mod_host: backend %s already registered", _label(name))
            return False
        self._factories[name] = factory
        return True

    def get(self, name: str) -> Callable[..., object] | None:
        return self._factories.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(self._factories)


def _declaration(name: str, path: Path) -> tuple[bool, ModDeclaration]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or set(raw) - {"enabled", "module", "snapshot_exclude", "requires", "optional"}:
        raise ValueError("invalid declaration")
    enabled, module = raw.get("enabled", False), raw.get("module")
    excludes = raw.get("snapshot_exclude", [])
    if not isinstance(enabled, bool) or not isinstance(module, str) or not _MODULE.fullmatch(module):
        raise ValueError("invalid enabled or module")
    if not _identifier_path(module) or any(keyword.iskeyword(part) for part in module.split(".")):
        raise ValueError("invalid module identifier")
    if not isinstance(excludes, list) or any(not isinstance(item, str) or not item.strip() for item in excludes):
        raise ValueError("invalid snapshot_exclude")
    requires, optional = raw.get("requires", []), raw.get("optional", [])
    for key, items in (("requires", requires), ("optional", optional)):
        if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
            raise ValueError(f"invalid {key}")
    return enabled, ModDeclaration(name, module, tuple(excludes), tuple(requires), tuple(optional))


class _LocalFinder:
    """Pin the complete import chain to specs validated before executing code."""

    def __init__(self, specs: dict[str, ModuleSpec]) -> None:
        self.specs = specs

    def find_spec(self, fullname: str, path=None, target=None) -> ModuleSpec | None:
        return self.specs.get(fullname)


def _local_specs(root: Path, declaration: ModDeclaration) -> dict[str, ModuleSpec]:
    parts = declaration.module.split(".")
    if parts[:2] != ["mods", declaration.name]:
        raise ValueError("module outside its mod directory")
    mod_root = root / "mods" / declaration.name
    specs = {}
    for index in range(1, len(parts) + 1):
        qualified = ".".join(parts[:index])
        entry = root.joinpath(*parts[:index])
        if _linked(entry) or (index <= 2 and not entry.is_dir()):
            raise ValueError("invalid package directory")
        folder = entry if entry.is_dir() else None
        source = entry / "__init__.py" if folder is not None else entry.with_suffix(".py")
        if _linked(source):
            raise ValueError("linked module source")
        if source.is_file() and (folder is not None or index == len(parts)):
            if index >= 2 and not source.resolve().is_relative_to(mod_root.resolve()):
                raise ValueError("module outside its mod directory")
            spec = importlib.util.spec_from_file_location(qualified, source)
        elif folder is not None and not source.exists() and index < len(parts):
            spec = ModuleSpec(qualified, None, is_package=True)
            spec.submodule_search_locations = [str(folder)]
        else:
            raise ValueError("missing Python module")
        if spec is None:
            raise ValueError("invalid module spec")
        if qualified in sys.modules:
            cached = sys.modules[qualified]
            cached_spec = getattr(cached, "__spec__", None)
            cached_locations = getattr(cached, "__path__", ())
            if (
                cached_spec is None or cached_spec.origin != spec.origin
                or tuple(cached_locations) != tuple(spec.submodule_search_locations or ())
            ):
                raise ImportError("cached module does not match local module")
        specs[qualified] = spec
    return specs


def _import_mod(root: Path, declaration: ModDeclaration) -> ModuleType:
    finder = _LocalFinder(_local_specs(root, declaration))
    previous = sys.dont_write_bytecode
    sys.meta_path.insert(0, finder)
    sys.dont_write_bytecode = True
    try:
        return importlib.import_module(declaration.module)
    finally:
        sys.dont_write_bytecode = previous
        sys.meta_path.remove(finder)


class ModHost:
    def __init__(self, repo_root: str | Path, config: Config, *, view: ReadOnlyView | None = None) -> None:
        self._root = Path(repo_root).resolve()
        self._config = config
        self._view = view
        self._backends = BackendRegistry()
        self._modules: dict[str, ModuleType] = {}
        self._capabilities: frozenset[str] = frozenset()
        self._states: dict[str, dict] = {}   # peer_state 缓存：须在 _load() 之前就绪（bind_peer 可能立即读取）
        self._delivering: set[str] = set()
        self._depth = 0
        self._mods = self._load()

    def mods(self) -> Mapping[str, ModDeclaration]:
        return MappingProxyType(self._mods)

    @property
    def view(self) -> ReadOnlyView | None:
        return self._view

    @property
    def backend_registry(self) -> BackendRegistry:
        return self._backends

    def active_window(self) -> tuple:
        if self._view is None or not self._config.mod_host.enabled:
            return ()
        return call("mod_host.view", self._view.active_window, default=())

    def last_recalled(self) -> tuple:
        if self._view is None or not self._config.mod_host.enabled:
            return ()
        return call("mod_host.view", self._view.last_recalled, default=())

    def system_state(self, key: str) -> object:
        if self._view is None or not self._config.mod_host.enabled:
            return None
        return call("mod_host.view", self._view.system_state, key)

    def mod_config_path(self, name: str) -> Path:
        return self._root / self._config.mod_host.config_dir / f"{name}.yaml"

    def mod_data_dir(self, name: str) -> Path:
        return self._root / self._config.mod_host.data_dir / name

    def background_client(self, name: str, *, json_schema: dict, result_key: str, tail: str = "") -> ChatClient | None:
        """Build a fresh agy client for a mod background task, if configured."""
        try:
            if not self._config.mod_host.enabled:
                return None
            backend, models = self._config.purify_backend, self._config.models
            command, workdir, model, effort = backend.command, backend.workdir, models.fast_worker_a, models.fast_worker_a_effort
            if backend.kind != "agy_cli":
                reason = "backend"
            elif not all(isinstance(value, str) and value.strip() for value in (command, workdir, model, effort)):
                reason = "config"
            elif not isinstance(json_schema, dict) or not isinstance(result_key, str) or not result_key.strip():
                reason = "schema"
            else:
                return AgyCliClient(command=command, workdir=workdir, model=model, effort=effort,
                                    timeout_seconds=backend.timeout_seconds, print_timeout=backend.print_timeout,
                                    json_schema=json_schema, tail=tail, result_key=result_key)
        except Exception:
            reason = "construct"
        now = time.time()
        if now - _last_bg_warning.get(reason, -math.inf) >= 600:
            _last_bg_warning[reason] = now
            logger.warning("mod_host: background client unavailable for %s (%s)", _label(name), reason)
        return None

    def _load(self) -> dict[str, ModDeclaration]:
        if not self._config.mod_host.enabled:
            return {}
        directory = self._root / self._config.mod_host.config_dir
        try:
            if _linked(directory) or not directory.is_dir():
                return {}
            paths = sorted(directory.iterdir())
        except OSError:
            logger.warning("mod_host: cannot inspect declaration directory")
            return {}
        result = {}
        for path in paths:
            if path.suffix.lower() != ".yaml" or path.name.lower().endswith(".example.yaml"):
                continue
            name = path.stem
            missing = []
            try:
                if _linked(path):
                    raise ValueError("linked declaration")
                if not path.is_file():
                    continue
                enabled, declaration = _declaration(name, path)
                if enabled:
                    missing = [c for c in declaration.requires if c not in self._capabilities]
                    if missing:
                        raise ValueError(f"missing capabilities: {', '.join(missing)}")
                    self._modules[name] = _import_mod(self._root, declaration)
                    module = self._modules[name]
                    bind = getattr(module, "bind_background_client", None)
                    if callable(bind) and isinstance(schema := getattr(module, "BACKGROUND_JSON_SCHEMA", None), dict):
                        result_key = getattr(module, "BACKGROUND_RESULT_KEY", "ideas")
                        if not isinstance(result_key, str) or not result_key.strip():
                            result_key = "ideas"
                        tail = getattr(module, "BACKGROUND_TAIL", "")
                        if not isinstance(tail, str):
                            tail = ""
                        client = self.background_client(
                            name, json_schema=schema, result_key=result_key, tail=tail,
                        )
                        call(f"mods.{name}.bind_background_client", bind, client)
                    bind_view = getattr(module, "bind_view", None)
                    if callable(bind_view):
                        handle = None if self._view is None else ReadOnlyViewHandle(self)
                        call(f"mods.{name}.bind_view", bind_view, handle)
                    bind_peer = getattr(module, "bind_peer", None)
                    if callable(bind_peer):
                        call(f"mods.{name}.bind_peer", bind_peer, Peer(self, name))
                    result[name] = declaration
            except Exception as exc:
                reason = type(exc).__name__
                if missing:
                    reason += f": missing capabilities: {', '.join(map(_label, missing))}"
                logger.warning("mod_host: declaration for %s rejected (%s)", _label(name), reason)
        return result

    def _storage_path(self, name: str, relative: str) -> Path:
        if not _identifier_path(name) or name not in self._mods:
            raise ValueError("invalid or unloaded mod")
        if not isinstance(relative, str) or not relative.strip():
            raise ValueError("empty path")
        parts = relative.replace("\\", "/").split("/")
        if PureWindowsPath(relative).drive or any(
            not part or part in {".", ".."} or ":" in part or "\0" in part
            or (os.name == "nt" and (part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()))
            for part in parts
        ):
            raise ValueError("invalid path")
        base = self.mod_data_dir(name)
        target = base.joinpath(*parts)
        if not target.is_relative_to(self._root) or base.parent == self._root or ".." in base.parts:
            raise ValueError("storage outside mod data tree")
        current = self._root
        for part in target.relative_to(self._root).parts:
            current /= part
            if _linked(current):
                raise ValueError("linked storage path")
        resolved = target.resolve()
        protected = (
            self._root / "memory", self._root / "data", self._root / "mods",
            self._root / "app", self._root / "tests", self._root / "config", self._root / ".git",
            self._root / self._config.mod_host.config_dir,
            self._root / self._config.paths.memory_dir, self._root / self._config.paths.db_path,
        )
        if (
            not resolved.is_relative_to(base.resolve())
            or not resolved.is_relative_to(self._root)
            or any(resolved.is_relative_to(path.resolve()) for path in protected)
        ):
            raise ValueError("storage outside mod data tree")
        return target

    def write_mod_file(self, name: str, relative: str, data: bytes | str) -> bool:
        try:
            target = self._storage_path(name, relative)
        except (OSError, ValueError, RuntimeError):
            logger.error("mod_host: rejected storage path for %s: %s", _relative_label(name), _relative_label(relative))
            return False
        suffix = target.suffix.lower()
        try:
            if suffix not in _ALLOWED_SUFFIXES:
                raise ValueError("extension not allowed")
            encoded = data.encode("utf-8") if isinstance(data, str) else data
            if not isinstance(encoded, bytes) or len(encoded) > _MAX_BYTES:
                raise ValueError("invalid type or size")
            if _SECRET.search(relative) or (suffix in _TEXT_SUFFIXES and _SECRET.search(encoded.decode("utf-8"))):
                raise ValueError("credential detected")
            _atomic_write(target, encoded)
        except (OSError, ValueError):
            logger.error("mod_host: rejected file for %s: %s", _label(name), _label(relative))
            return False
        return True

    def call_hook(self, name: str, *args: object, default: object | None = None) -> tuple[object, ...]:
        if not self._config.mod_host.enabled:
            return ()
        results = []
        for mod_name, module in self._modules.items():
            callback = getattr(module, name, None)
            if not callable(callback):
                continue
            result = call(f"mods.{mod_name}.{name}", callback, *args, default=default)
            if result is not None:
                results.append(result)
        if name in _STATE_REFRESH_HOOKS:
            self._refresh_states()
        return tuple(results)

    def peer_state(self, name: str) -> dict:
        """Deep copy of a loaded mod's latest exposed_state() snapshot; {} when there is none."""
        if not self._config.mod_host.enabled or not isinstance(name, str):
            return {}
        state = self._states.get(name)
        return {} if state is None else deepcopy(state)

    def publish(self, publisher: str, name: str, payload: dict) -> None:
        """Deliver an event, in declaration order, to every other loaded mod defining on_event.

        The peer_state cache is refreshed before delivery. Publishing from inside on_event nests
        synchronously; a name already being delivered and nesting beyond _MAX_EVENT_DEPTH are each
        dropped with one WARNING, so subscriber chains cannot loop.
        """
        if not self._config.mod_host.enabled:
            return
        if not (isinstance(name, str) and name.isidentifier() and not keyword.iskeyword(name)):
            logger.warning("mod_host: event from %s dropped (invalid name)", _publisher_label(publisher))
            return
        if not isinstance(payload, dict):
            logger.warning("mod_host: event from %s dropped (invalid payload)", _publisher_label(publisher))
            return
        if name in self._delivering:
            logger.warning("mod_host: event %s from %s dropped (already being delivered)", _label(name), _publisher_label(publisher))
            return
        if self._depth >= _MAX_EVENT_DEPTH:
            logger.warning("mod_host: event %s from %s dropped (nested too deeply)", _label(name), _publisher_label(publisher))
            return
        self._delivering.add(name)
        self._depth += 1
        try:
            self._refresh_states()
            for mod_name, module in list(self._modules.items()):
                if mod_name == publisher:
                    continue
                handler = getattr(module, "on_event", None)
                if callable(handler):
                    call(f"mods.{mod_name}.on_event", handler, name, payload)
        finally:
            self._depth -= 1
            self._delivering.discard(name)

    def _refresh_states(self) -> None:
        """Re-read exposed_state() of every loaded mod; a failing mod keeps its previous snapshot."""
        for stale in self._states.keys() - self._modules.keys():
            del self._states[stale]
        for name, module in list(self._modules.items()):
            expose = getattr(module, "exposed_state", None)
            if not callable(expose):
                continue
            state = call(f"mods.{name}.exposed_state", expose, default=_STATE_FAILED)
            if state is _STATE_FAILED:
                continue
            snapshot = None
            if isinstance(state, dict):
                try:
                    snapshot = deepcopy(state)
                except Exception:
                    snapshot = None
            if snapshot is None:
                logger.warning("mod_host: exposed_state of %s must return a dict of plain values", _label(name))
                snapshot = {}
            self._states[name] = snapshot

    def collect_dynamic_blocks(self, turn: TurnInfo) -> tuple[str, ...]:
        if not self._config.mod_host.enabled or not self._config.mod_host.inject_enabled:
            return ()
        blocks = []
        for result in self.call_hook("dynamic_blocks", turn):
            if not isinstance(result, tuple) or any(not isinstance(block, str) for block in result):
                logger.warning("mod_host: dynamic_blocks must return a tuple of strings")
                continue
            for block in result:
                if len(blocks) >= MAX_DYNAMIC_BLOCKS:
                    break
                if block.strip():
                    blocks.append(block[:MAX_DYNAMIC_BLOCK_CHARS])
        return tuple(blocks)

    def gate_decision(self, turn: TurnInfo) -> bool:
        if not self._config.mod_host.enabled or not self._config.mod_host.gate_enabled:
            return True
        return not any(
            isinstance(signal, GateSignal) and signal.state == GATE_SLEEPING
            for signal in self.call_hook("gate_signal", turn)
        )

    def collect_outbound(self) -> tuple[OutboundMessage, ...]:
        if not self._config.mod_host.enabled:
            return ()
        messages = []
        for result in self.call_hook("poll_outbound"):
            if not isinstance(result, tuple) or any(not isinstance(item, OutboundMessage) for item in result):
                logger.warning("mod_host: poll_outbound must return a tuple of OutboundMessage")
                continue
            if any(item.media for item in result):
                logger.warning("mod_host: outbound media is reserved")
                continue
            messages.extend(result)
        return tuple(messages)

    def scheduled_jobs(self) -> tuple[tuple[float, Callable[[], None]], ...]:
        if not self._config.mod_host.enabled:
            return ()
        jobs = []
        for result in self.call_hook("scheduled_jobs"):
            if not isinstance(result, tuple):
                logger.warning("mod_host: invalid scheduled job rejected")
                continue
            for item in result:
                if isinstance(item, tuple) and len(item) == 2:
                    interval, callback = item
                    if isinstance(interval, (int, float)) and not isinstance(interval, bool) and callable(callback):
                        try:
                            seconds = float(interval)
                        except OverflowError:
                            seconds = math.inf
                        if math.isfinite(seconds) and seconds > 0:
                            jobs.append((seconds, callback))
                            continue
                logger.warning("mod_host: invalid scheduled job rejected")
        return tuple(jobs)

    def set_capabilities(self, caps: frozenset[str]) -> None:
        normalized = frozenset(caps)
        if normalized == self._capabilities:
            # Nothing the mods can observe changed: skip the reload so an unchanged
            # capability set never re-runs _load() (and never re-emits its warnings).
            return
        self._capabilities = normalized
        self._reload_if_loaded()

    def _reload_if_loaded(self) -> None:
        if self._config.mod_host.enabled:
            self._modules.clear()
            self._states.clear()
            self._mods = self._load()

    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    def has(self, name: str) -> bool:
        return name in self._capabilities

    def read_mod_file(self, name: str, relative: str) -> bytes | None:
        try:
            target = self._storage_path(name, relative)
            if not target.is_file():
                return None
            with target.open("rb") as handle:
                data = handle.read(_MAX_BYTES + 1)
            if len(data) > _MAX_BYTES:
                raise ValueError("size limit exceeded")
            return data
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RuntimeError):
            logger.warning("mod_host: rejected read for %s: %s", _relative_label(name), _relative_label(relative))
            return None


def _atomic_write(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
