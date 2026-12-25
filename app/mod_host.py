"""Local mod declarations, callback isolation, mod-owned storage, and the inter-mod channel.

Enabled mods are trusted in-process Python code; the host APIs do not sandbox it.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import json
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
from _thread import _local
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass, field
from functools import wraps
from importlib.machinery import ModuleSpec
from pathlib import Path, PureWindowsPath
from types import MappingProxyType, ModuleType
from typing import Protocol, TypeVar

import yaml

from app.capabilities import MEDIA_DESCRIBE, MEDIA_OUT_IMAGE, MEDIA_OUT_TTS
from app.commands import ModCommandRegistry
from app.config import Config, ConfigError
from app.deterministic_state import DeterministicState, c7e_enabled
from app.host_turn import HOST_TURN_FAILED, HOST_TURN_REJECTED, HostTurnOutcome
from app.llm import AgyCliClient, ChatClient, build_background_openai_client
from app.media import MediaLibrary
from app.media_service import MediaCapabilityError, MediaService
from app.mod_command_state import ModCommandState
from app.mod_fast_tasks import FastWorkerJob, validate_fast_task
from app.mod_rule_state import ModRuleState, RuleView, _Generation as _RuleGeneration
from app.mod_state import ModStateCache, validated_snapshot
from app.rule_matcher import RuleHit

logger = logging.getLogger(__name__)

_MEDIA_PORTS = frozenset({MEDIA_DESCRIBE, MEDIA_OUT_IMAGE, MEDIA_OUT_TTS})
_Factories = dict[str, Callable[..., object]]
_last_bg_warning: dict[str, float] = {}
# CC-08: fixed reason enum for the sanitized net-explore WARNING. A log line may only carry the
# mod label plus one of these tokens - never a query, a URL, an exception body or a traceback.
_NET_REASONS = frozenset({"module", "backend", "config", "schema", "construct", "callback", "submit", "bind"})
_NET_WARNING_INTERVAL = 600.0
# Match the coordinator's per-batch URL tokens and C3 read limit before queue submission.
_URL_TOKEN = re.compile(r"""(?<![a-z0-9_])https?://[^\s<>"'`，。！？；、“”‘’（）【】]+""", re.I)
_MAX_DELEGATE_URLS = 4
_last_net_warning: dict[tuple[str, str], float] = {}
_MISSING_VALIDATOR = object()
_schema_validator: object = _MISSING_VALIDATOR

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

#: ``mod_backend`` fields that override the inherited ``purify_backend`` value when non-empty.
_MOD_BACKEND_TEXT_FIELDS = ("kind", "command", "workdir", "print_timeout")


class _BackendOverride:
    """Read-only view: non-empty ``mod_backend`` fields win, every other field is inherited.

    The base object is never mutated and never copied, so the purify / digest channel keeps
    using its own configuration object untouched.
    """

    __slots__ = ("_base", "_overrides")

    def __init__(self, base: object, overrides: dict[str, object]) -> None:
        self._base = base
        self._overrides = overrides

    def __getattr__(self, name: str) -> object:
        overrides = object.__getattribute__(self, "_overrides")
        if name in overrides:
            return overrides[name]
        return getattr(object.__getattribute__(self, "_base"), name)


@dataclass(frozen=True, slots=True)
class ModDeclaration:
    name: str
    module: str
    snapshot_exclude: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    # CC-08: explicit, opt-in approval for the read-only network exploration channel.
    # Absent in config/mods/<name>.yaml means denied; only a real bool is accepted.
    network: bool = False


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
    """A finished outbound envelope: text plus an optional C4' media slot.

    ``scene`` is an opaque scene-nature marker appended last so ``text`` / ``media`` keep their
    positional order, defaults and every existing media safety check. It is passed through
    verbatim: the host never interprets it, never puts it in a prompt and never logs it.
    """

    text: str
    media: tuple[str, ...] = ()
    # repr=False keeps the opaque marker out of any repr/str rendering of the envelope, so a
    # future log line or traceback that formats an envelope can never leak it.
    scene: str = field(default="", repr=False)


GATE_SLEEPING = "sleeping"          # 唯一会触发拦截的 state
MAX_DYNAMIC_BLOCKS = 4              # 挂钩 2 块数上限（模块常量，不进 config）
MAX_DYNAMIC_BLOCK_CHARS = 2000      # 挂钩 2 单块长度上限（模块常量，不进 config）
PENDING_INBOX_KEY = "pending_inbox" # system_state 键：推理闸门未回复水位
_STATE_REFRESH_HOOKS = frozenset({"on_turn_end", "on_process_start"})  # 这些钩子正常返回后刷新 peer_state 缓存
_MAX_EVENT_DEPTH = 8               # 事件嵌套投递深度上限（防订阅方重入环路）

# CC-02 / CC-04: the two host-initiated turn kinds a mod may request through HostTurnHandle.
# ``catchup`` packs the pending_inbox backlog timeline, ``proactive`` carries one brief; the host
# itself never decides whether a turn should happen - the mod's own anchor protocol does.
HOST_TURN_CATCHUP = "catchup"
HOST_TURN_PROACTIVE = "proactive"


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


class StateHandle:
    """C7e：Mod 可选定义 ``bind_state(handle)``，保存句柄供后续钩子或任务使用。

    开启 ``mod_host.enabled``，并在启动前将 ``app.deterministic_state.C7E_ENABLED``
    设为 True；自定义配置对象可用布尔属性 ``c7e_enabled`` 覆盖（非 YAML 字段）。
    Mod 自选命名空间、键和 JSON 值；``expires_at`` 是可选的 Unix 秒时间戳。
    ``request_settlement()`` 仅表示是否排入后台，提交回调未就绪或窗口重复时返回 False。
    """

    __slots__ = ("_host", "_name", "_module", "_state")

    def __init__(self, host: ModHost, name: str, module: ModuleType) -> None:
        self._host = host
        self._name = name
        self._module = module
        self._state = DeterministicState(host._config, clock=host._clock or time.time)

    def _active(self) -> bool:
        host = self._host
        return (not host._state_closed and host._config.mod_host.enabled
                and host._modules.get(self._name) is self._module)

    def write_state(
        self, namespace: str, key: str, value: object, *, expires_at: float | None = None,
    ) -> bool:
        with self._host._state_cache.lock:
            if not self._active():
                return False
        return self._state.write_state(namespace, key, value, expires_at=expires_at)

    def request_settlement(self) -> bool:
        with self._host._state_cache.lock:
            if not self._active():
                return False
            service = self._host._settlement_locked()
        return service is not None and service.request_settlement()


def _resolved_host_turn(status: str) -> Future:
    """An already-resolved receipt for a request the host decided without asking the coordinator."""
    future: Future = Future()
    future.set_result(HostTurnOutcome(status))
    return future


class HostTurnHandle:
    """CC-02 / CC-04: non-blocking request port for host-initiated turns.

    Bound to one host, one mod name and one module object (one generation). Contract:

    * ``request_catchup(*, scene="")`` asks for one catch-up turn over the ``pending_inbox``
      backlog; ``request_proactive(brief, *, scene="")`` hands over one internal brief / reminder
      and asks for one proactive turn. ``scene`` is passed through verbatim: the host never
      interprets it, never puts it in a prompt and never logs it.
    * Both return ``Future[HostTurnOutcome]`` and never block, never raise and never start a
      thread, so a mod may call them from a hook or a background job without stalling the
      coordinator. A rejection is an already-resolved future.
    * Validation is pure attribute checking inside the host state lock: an enabled host, this
      generation's module object, a registered callable requester and (proactive only) a non-empty
      plain ``str`` brief. Anything else resolves ``HOST_TURN_REJECTED`` with no IO, no log line
      and no coordinator call.
    * The requester is called outside the lock with ``(kind, brief, scene=scene)``. ``None``
      resolves ``HOST_TURN_REJECTED``; an exception, or a non-``Future`` return, resolves
      ``HOST_TURN_FAILED`` after exactly one sanitized log line (mod label plus reason token -
      never the brief, a path or an exception message).
    * The host never fabricates a user row, never writes into ``system_instruction`` and never
      judges the business scene: it only executes and isolates.
    """

    __slots__ = ("_host", "_name", "_module")

    def __init__(self, host: ModHost, name: str, module: ModuleType) -> None:
        self._host = host
        self._name = name
        self._module = module

    def request_catchup(self, *, scene: str = "") -> Future:
        """Ask for one catch-up turn over the pending backlog; never blocks, never raises."""
        return self._request(HOST_TURN_CATCHUP, "", scene)

    def request_proactive(self, brief: str, *, scene: str = "") -> Future:
        """Ask for one proactive turn carrying ``brief``; never blocks, never raises."""
        return self._request(HOST_TURN_PROACTIVE, brief, scene)

    def _request(self, kind: str, brief: object, scene: object) -> Future:
        host = self._host
        try:
            with host._state_cache.lock:
                requester = host._host_turn_requester
                mod_host_cfg = host._config.mod_host
                allowed = (
                    mod_host_cfg.enabled
                    and getattr(mod_host_cfg, "host_turn_enabled", True)
                    and host._modules.get(self._name) is self._module
                    and callable(requester)
                    and type(scene) is str
                    and (kind == HOST_TURN_CATCHUP or (type(brief) is str and bool(brief.strip())))
                )
        except (Exception, SystemExit) as exc:
            self._log_failure(_error_type(exc))
            return _resolved_host_turn(HOST_TURN_FAILED)
        if not allowed:
            return _resolved_host_turn(HOST_TURN_REJECTED)
        # Outside the lock: the coordinator may re-enter the host while queueing the turn.
        try:
            result = requester(kind, brief, scene=scene)
        except (Exception, SystemExit) as exc:
            self._log_failure(_error_type(exc))
            return _resolved_host_turn(HOST_TURN_FAILED)
        if result is None:
            return _resolved_host_turn(HOST_TURN_REJECTED)
        if isinstance(result, Future):
            return result
        self._log_failure("no-future")
        return _resolved_host_turn(HOST_TURN_FAILED)

    def _log_failure(self, reason: str) -> None:
        """Exactly one sanitized line per failing request; the brief and the message stay out."""
        logger.error("mod_host: mods.%s.host_turn request failed (%s)", _label(self._name), _label(reason))


def _label(value: str) -> str:
    return "***" if _SECRET.search(value) or any(ord(c) < 32 for c in value) else value


def _relative_label(value: object) -> str:
    if not isinstance(value, str) or PureWindowsPath(value).anchor or value.startswith("/"):
        return "***"
    return _label(value)


def _publisher_label(value: object) -> str:
    return _label(value) if isinstance(value, str) else "***"


def _error_type(exc: BaseException) -> str:
    """Exception type label for a log line: never the message, never a raising attribute."""
    try:
        name = type(exc).__name__
        return _label(name) if type(name) is str else "***"
    except Exception:
        return "***"


def call(
    name: str,
    fn: Callable[..., T],
    *args: object,
    default: T | None = None,
    on_error: Callable[[str, Exception], None] | None = None,
) -> T | None:
    try:
        return fn(*args)
    except MediaCapabilityError:
        # MediaService already logged the missing capability at the call site.
        return default
    except Exception as exc:
        if callable(on_error):
            try:
                on_error(name, exc)
            except Exception:
                pass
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


def _agy_schema_validator() -> Callable[[object], object] | None:
    """Resolve app.agy_schema.validate_agy_schema lazily; None while that module is absent.

    The host never imports it at module import time and never lets an import failure escape:
    the internal task-card checks below stay in force either way.
    """
    global _schema_validator
    if _schema_validator is _MISSING_VALIDATOR or _schema_validator is None:
        try:
            validator = getattr(importlib.import_module("app.agy_schema"), "validate_agy_schema", None)
        except Exception:
            validator = None
        # Only a resolved validator is cached; a miss is retried so a module that lands later is picked up.
        _schema_validator = validator if callable(validator) else None
    return _schema_validator  # type: ignore[return-value]


def _require_result_slot(schema: object, result_key: str, origin: str) -> None:
    """Assert an object root declaring ``result_key`` as a schema-object slot; ConfigError otherwise."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ConfigError(f"{origin}: root must explicitly declare type object")
    properties = schema.get("properties")
    if not isinstance(properties, dict) or result_key not in properties:
        raise ConfigError(f"{origin}: result_key slot is not declared in schema properties")
    if not isinstance(properties[result_key], dict):
        raise ConfigError(f"{origin}: declared result slot must be a schema object")


def _validate_task_card(json_schema: object, result_key: object) -> dict:
    """Reject a dynamic task card; ConfigError marks it as the ``schema`` reason.

    A dynamic card is stricter than the static one: the empty schema ``{}`` stays a
    static-only compatibility special case and can never pass here, the root must declare
    ``type: object`` explicitly, and the result slot must be declared in ``properties``.

    A dynamic card is never accepted unvalidated: when ``app.agy_schema`` is unavailable or its
    validator returns anything but a dict, the card is rejected with ConfigError instead of
    being passed through. The returned value is the validator's stable snapshot (a fresh deep
    copy of the card) and the result slot is re-checked on that snapshot, so a mutation of the
    caller's schema object after validation cannot bypass the checks (TOCTOU).
    """
    if not isinstance(json_schema, dict) or not json_schema:
        raise ConfigError("json_schema: expected a non-empty object schema")
    if not isinstance(result_key, str) or not result_key.strip():
        raise ConfigError("result_key: expected a non-empty string")
    # Let the bounded validator walk the card before any full serialization.
    validator = _agy_schema_validator()
    if validator is None:
        raise ConfigError("json_schema: no schema validator available")
    snapshot = validator(json_schema)
    if not isinstance(snapshot, dict):
        raise ConfigError("json_schema: validator returned no usable snapshot")
    # Authoritative re-check on the snapshot that is actually handed to the client.
    _require_result_slot(snapshot, result_key, "validated_schema")
    return snapshot


def _net_payload(text: object, result_key: str) -> object:
    """Decode one client result slot into a normalization payload; untrusted data, never executed.

    ``AgyCliClient.chat`` returns the JSON text of the result slot, so a list slot is wrapped back
    into ``{result_key: [...]}``. Anything that is not JSON text raises and is isolated by the
    caller; nothing here interprets the content.
    """
    if not isinstance(text, str):
        raise ValueError("net explore result is not text")
    value = json.loads(text)
    if isinstance(value, list):
        return {result_key: value}
    return value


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
    def __init__(self, *, on_register: Callable[[str], None] | None = None) -> None:
        self._factories: _Factories = {}
        self._provided: _Factories = {}  # replaced together with the active mod generation
        self._on_register = on_register

    def register(self, name: str, factory: Callable[..., object]) -> bool:
        if not _identifier_path(name) or not callable(factory):
            logger.warning("mod_host: invalid backend name or factory")
            return False
        if self.get(name) is not None:
            logger.warning("mod_host: backend %s already registered", _label(name))
            return False
        self._factories[name] = factory
        if self._on_register is not None:
            self._on_register(name)
        return True

    def get(self, name: str) -> Callable[..., object] | None:
        return self._factories.get(name, self._provided.get(name))

    def names(self) -> tuple[str, ...]:
        return tuple(self._factories | self._provided)


class _MediaRegistration:
    """A bind-scoped register callback, also usable as a register-only handle."""

    def __init__(self, taken: set[str]) -> None:
        self._taken = taken
        self._occupancy: dict[str, bool] = {}
        self._pending: _Factories = {}
        self._open = True

    def register(self, name: str, factory: Callable[..., object]) -> bool:
        if not self._open or type(name) is not str or name not in _MEDIA_PORTS or not callable(factory):
            return False
        # Even a rejected attempt can determine which fallback the hook registers.
        self._occupancy[name] = name in self._taken
        if self._occupancy[name] or name in self._pending:
            logger.warning("mod_host: backend %s already registered", name)
            return False
        self._pending[name] = factory
        return True

    __call__ = register


@dataclass
class _MediaProvider:
    module: ModuleType
    factories: _Factories
    occupancy: dict[str, bool]

    def reusable(self, module: ModuleType, taken: set[str]) -> bool:
        return self.module is module and all(
            (key in taken) == occupied for key, occupied in self.occupancy.items()
        )


@dataclass
class _MediaBuild:
    providers: dict[str, _MediaProvider]
    factories: _Factories
    missing: set[str]
    pending: dict[str, ModDeclaration] = field(default_factory=dict)
    blocked: dict[str, list[str]] = field(default_factory=dict)
    binding: dict[str, ModuleType] = field(default_factory=dict)


def _declaration(name: str, path: Path) -> tuple[bool, ModDeclaration]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or set(raw) - {
        "enabled", "module", "snapshot_exclude", "requires", "optional", "network",
    }:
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
    # CC-08: the only approval source for the network channel. A missing key denies; anything
    # that is not a real bool rejects the whole declaration, exactly like every other key.
    network = raw.get("network", False)
    if not isinstance(network, bool):
        raise ValueError("invalid network")
    return enabled, ModDeclaration(name, module, tuple(excludes), tuple(requires), tuple(optional), network)


class _LocalFinder:
    """Pin the complete import chain to specs validated before executing code."""

    def __init__(self, specs: dict[str, ModuleSpec]) -> None:
        self.specs = specs

    def find_spec(self, fullname: str, path=None, target=None) -> ModuleSpec | None:
        return self.specs.get(fullname)


def _local_specs(mods_root: Path, declaration: ModDeclaration) -> dict[str, ModuleSpec]:
    """Map the logical 'mods' package directly to the selected source directory."""
    parts = declaration.module.split(".")
    if parts[:2] != ["mods", declaration.name]:
        raise ValueError("module outside its mod directory")
    mod_root = mods_root / declaration.name
    specs = {}
    for index in range(1, len(parts) + 1):
        qualified = ".".join(parts[:index])
        entry = mods_root.joinpath(*parts[1:index])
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


def _import_mod(mods_root: Path, declaration: ModDeclaration) -> ModuleType:
    finder = _LocalFinder(_local_specs(mods_root, declaration))
    previous = sys.dont_write_bytecode
    sys.meta_path.insert(0, finder)
    sys.dont_write_bytecode = True
    try:
        return importlib.import_module(declaration.module)
    finally:
        sys.dont_write_bytecode = previous
        sys.meta_path.remove(finder)


class ModHost:
    def __init__(self, repo_root: str | Path, config: Config, *, view: ReadOnlyView | None = None,
                 media_library: MediaLibrary | None = None, clock: Callable[[], int] | None = None,
                 mods_root: str | Path | None = None) -> None:
        self._root = Path(repo_root).resolve()
        # Keep the final directory link visible to _local_specs, including in the default layout.
        if mods_root is not None:
            self._mods_root = Path(mods_root).absolute()
            self._explicit_mods_root = True
        else:
            local_mods = self._root / "mods"
            bundled_mods = Path(__file__).resolve().parent.parent / "mods"
            if not local_mods.exists() and bundled_mods.is_dir():
                self._mods_root = bundled_mods
                self._explicit_mods_root = True
            else:
                self._mods_root = local_mods
                self._explicit_mods_root = False
        self._config = config
        self._view = view
        self._backends = BackendRegistry(on_register=self._backend_registered)
        self._media_library = media_library
        self._clock = clock
        self._media_service = MediaService(config=config, registry=self._backends,
                                           library_factory=self._get_media_library)
        self._media_build = _MediaBuild({}, {}, set())
        self._media_bound: dict[str, ModuleType] = {}
        self._media_loading: ModCommandRegistry | None = None
        self._modules: dict[str, ModuleType] = {}
        # Successful pairs are independent of the optional registry snapshot/cleanup API.
        self._digest_pairs: set[tuple[ModuleType, ModuleType]] = set()
        # Provider -> slot -> (binding module, mounted snapshot, displaced manual card).
        self._digest_mounts: dict[ModuleType, dict[str, tuple[ModuleType, object, object | None]]] = {}
        self._capabilities: frozenset[str] = frozenset()
        self._state_cache = ModStateCache()  # bind_peer may read during initial loading
        self._state_closed = False
        # The worker arrives after mod loading; capability reloads keep the same daily window.
        self._settlement_backup: Callable[[], None] | None = None
        self._daily_settlement = None
        self._event_local = _local()
        self._post_event_listeners: list[Callable[[str, dict], None]] = []
        self._command_state = ModCommandState(self._state_cache.lock)
        self._rule_state = ModRuleState(self._state_cache.lock)
        self._mods: dict[str, ModDeclaration] = {}
        self._fast_generation: object | None = None
        # CC-02 / CC-04: the coordinator registers its host-turn request callable later; storing
        # it performs no validation, no IO, no thread and no log line.
        self._host_turn_requester: Callable[..., Future | None] | None = None
        # CC-08: created lazily on the first approved exploration; a closed or unapproved host
        # never constructs it (no import, no directory, no file, no thread, no log).
        self._net_limiter: object | None = None
        self._url_delegates: dict[str, tuple[Callable[[TurnInfo], object], Callable[..., Future | None]]] = {}
        self._recent_errors: dict[str, dict[str, object]] = {}
        self._reload_if_loaded()

    def mods(self) -> Mapping[str, ModDeclaration]:
        with self._state_cache.lock:
            return MappingProxyType(self._mods)

    @property
    def view(self) -> ReadOnlyView | None:
        return self._view

    @property
    def backend_registry(self) -> BackendRegistry:
        return self._backends

    @property
    def media_service(self) -> MediaService:
        return self._media_service

    def _media_enabled(self) -> bool:
        """Outbound / media service port switch; inbound reading is a separate kernel switch.

        Default ``media.outbound_enabled`` is true, so the default configuration behaves exactly
        like the single ``media.enabled`` gate it replaces.
        """
        if not self._config.mod_host.enabled:
            return False
        media = getattr(self._config, 'media', None)
        return bool(getattr(media, 'enabled', False) and getattr(media, 'outbound_enabled', True))

    def _get_media_library(self) -> MediaLibrary:
        if self._media_library is not None:
            return self._media_library
        # The CLI binds its core view only after constructing the host.
        core = getattr(self._view, '_core', None)
        existing = getattr(core, 'media_library', None)
        if isinstance(existing, MediaLibrary):
            return existing
        media = self._config.media
        return MediaLibrary(self._root / self._config.paths.memory_dir, clock=self._clock,
                            max_image_bytes=media.max_image_bytes, max_audio_bytes=media.max_audio_bytes,
                            max_image_pixels=media.max_image_pixels, max_audio_seconds=media.max_audio_seconds)

    def _backend_registered(self, name: str) -> None:
        # Mod registrations are staged separately; only a late external registration
        # can require another declaration pass. Never reload just to update has().
        if name not in _MEDIA_PORTS or not self._media_enabled():
            return
        self._reload_if_loaded(registered=name)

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

    def system_state_keys(self) -> tuple[str, ...]:
        """Read-only key list for ``system_state``; empty when the view cannot enumerate."""
        if self._view is None or not self._config.mod_host.enabled:
            return ()
        getter = getattr(self._view, "system_state_keys", None)
        if not callable(getter):
            return ()
        return call("mod_host.view", getter, default=())

    def digest_cards(self) -> tuple[dict[str, object], ...]:
        """Read-only snapshot of the night-digest cards currently mounted by ``_bind_digest_cards``."""
        mounted: list[dict[str, object]] = []
        for provider, mounts in self._digest_mounts.items():
            for slot, (module, _card, _old) in mounts.items():
                mounted.append({
                    "provider": getattr(provider, "__name__", "?").rsplit(".", 1)[-1],
                    "binder": getattr(module, "__name__", "?").rsplit(".", 1)[-1],
                    "slot": slot,
                })
        return tuple(sorted(mounted, key=lambda item: (str(item["provider"]), str(item["slot"]))))

    def _record_mod_error(self, call_name: str, exc: Exception) -> None:
        """Store one sanitized error snapshot per mod (hook + error_type + timestamp only)."""
        if not isinstance(call_name, str) or not call_name.startswith("mods."):
            return
        parts = call_name.split(".", 2)
        if len(parts) < 3:
            return
        mod_name, hook_name = parts[1], parts[2]
        if not mod_name:
            return
        now_val = self._clock() if callable(self._clock) else int(time.time())
        snapshot: dict[str, object] = {
            "hook": _label(hook_name),
            "error_type": _label(type(exc).__name__),
            "at": int(now_val),
        }
        with self._state_cache.lock:
            self._recent_errors[mod_name] = snapshot

    def recent_errors(self) -> dict[str, dict[str, object]]:
        """Read-only sanitized last-error snapshot per mod (zero secrets, zero traceback/payload)."""
        with self._state_cache.lock:
            return {name: dict(entry) for name, entry in self._recent_errors.items()}

    def settlement_status(self) -> dict[str, object] | None:
        """Read-only DailySettlement snapshot (returns idle snapshot when C7e is enabled before first trigger)."""
        with self._state_cache.lock:
            settlement = self._daily_settlement
            if settlement is not None:
                return settlement.status()
            if c7e_enabled(self._config):
                return {
                    "closed": bool(self._state_closed),
                    "pending_days": (),
                    "done_days": (),
                    "in_flight": 0,
                }
            return None

    def mod_config_path(self, name: str) -> Path:
        return self._root / self._config.mod_host.config_dir / f"{name}.yaml"

    def mod_data_dir(self, name: str) -> Path:
        return self._root / self._config.mod_host.data_dir / name

    def _warn_background(self, name: str, reason: str) -> None:
        """One sanitized WARNING per reason per 600 seconds."""
        now = time.time()
        if now - _last_bg_warning.get(reason, -math.inf) >= 600:
            _last_bg_warning[reason] = now
            logger.warning("mod_host: background client unavailable for %s (%s)", _label(name), reason)

    def background_task_client(self, name: str, *, json_schema: object, result_key: object, tail: object = "") -> ChatClient | None:
        """Build a fresh background client for one dynamic task card; never raises.

        The backend follows :meth:`background_client` (agy by default, OpenAI-compatible only for
        an explicit ``mod_backend.kind: openai``).

        Unlike :meth:`background_client`, the card is validated strictly (explicit object root,
        declared result slot, mandatory ``app.agy_schema`` validation with the slot re-checked on
        the returned snapshot). An unusable backend, a missing validator or an invalid card yields
        ``None`` plus the rate-limited warning; nothing is constructed and no work directory is
        created for a rejected card.
        """
        if not self._config.mod_host.enabled or not self._mod_jobs_enabled():
            return None
        try:
            validated = _validate_task_card(json_schema, result_key)
        except Exception:
            self._warn_background(name, "schema")
            return None
        return self.background_client(
            name, json_schema=json_schema, result_key=result_key,
            tail=tail if isinstance(tail, str) else "", validated_schema=validated,
        )

    def _task_client_factory(self, name: str) -> Callable[..., ChatClient | None]:
        """A per-task factory bound to one mod identity; mods need not import any model code."""

        def factory(*, json_schema: object = None, result_key: object = None, tail: object = "") -> ChatClient | None:
            return self.background_task_client(name, json_schema=json_schema, result_key=result_key, tail=tail)

        return factory

    def _mod_openai_backend(self) -> bool:
        """Whether the Mod background channel runs on an explicitly configured OpenAI backend.

        Only the raw ``mod_backend.kind`` counts: an empty value keeps inheriting
        ``purify_backend`` exactly as before, so an inherited ``openai`` still yields ``None``
        plus the existing warning and never opens this channel by itself.
        """
        mod = getattr(self._config, "mod_backend", None)
        kind = getattr(mod, "kind", "")
        return isinstance(kind, str) and kind == "openai"

    def background_client(
        self, name: str, *, json_schema: dict, result_key: str, tail: str = "",
        validated_schema: dict | None = None,
    ) -> ChatClient | None:
        """Build a fresh background client for a mod background task, if configured.

        The default channel stays agy. An explicit ``mod_backend.kind: openai`` switches the
        static and the dynamic channel to the worker-only OpenAI-compatible client (thinking
        disabled explicitly, same result-slot contract: ``chat`` returns the JSON text of the
        slot).

        ``validated_schema`` is the optional host-validated snapshot of ``json_schema`` (see
        :meth:`background_task_client`); it is re-validated by the client on every call and is the
        only thing that may unlock an object-typed result slot. ``None`` keeps the legacy behaviour.
        """
        try:
            if not self._config.mod_host.enabled:
                return None
            if validated_schema is not None and not self._mod_jobs_enabled():
                return None
            if self._mod_openai_backend():
                if not isinstance(json_schema, dict) or not isinstance(result_key, str) or not result_key.strip():
                    reason = "schema"
                else:
                    return build_background_openai_client(
                        self._config, json_schema=json_schema, result_key=result_key,
                        tail=tail if isinstance(tail, str) else "", validated_schema=validated_schema,
                    )
            else:
                backend, models = self._mod_backend(), self._config.models
                command, workdir, model, effort = backend.command, backend.workdir, models.fast_worker_a, models.fast_worker_a_effort
                if backend.kind != "agy_cli":
                    reason = "backend"
                elif not all(isinstance(value, str) and value.strip() for value in (command, workdir, model, effort)):
                    reason = "config"
                elif not isinstance(json_schema, dict) or not isinstance(result_key, str) or not result_key.strip():
                    reason = "schema"
                else:
                    options = {}
                    if validated_schema is not None:
                        # Probe before construction: an internal TypeError must never trigger a retry.
                        signature = inspect.signature(AgyCliClient)
                        try:
                            signature.bind_partial(validated_schema=validated_schema)
                        except TypeError:
                            # Legacy clients have only one schema input; give them the bounded snapshot.
                            json_schema = validated_schema
                        else:
                            options["validated_schema"] = validated_schema
                    return AgyCliClient(command=command, workdir=workdir, model=model, effort=effort,
                                        timeout_seconds=backend.timeout_seconds, print_timeout=backend.print_timeout,
                                        json_schema=json_schema, tail=tail, result_key=result_key, **options)
        except Exception:
            reason = "construct"
        self._warn_background(name, reason)
        return None

    def _warn_net_explore(self, name: str, reason: str) -> None:
        """CC-08: one sanitized, rate-limited WARNING per mod label and reason enum.

        Only the mod label and a fixed reason token are logged: never a query, a URL, an exception
        body or a traceback.
        """
        label = _label(name) if isinstance(name, str) else "***"
        token = reason if reason in _NET_REASONS else "unknown"
        key = (label, token)
        now = time.time()
        if now - _last_net_warning.get(key, -math.inf) >= _NET_WARNING_INTERVAL:
            _last_net_warning[key] = now
            logger.warning("mod_host: net explore unavailable for %s (%s)", label, token)

    def _net_mode_enabled(self, mode: str) -> bool:
        return mode == "search" or (mode == "url_body" and getattr(self._config.mod_host, "url_body_enabled", False))

    def net_explore_client(self, name: str, *, mode: str = "search") -> ChatClient | None:
        """CC-08: build one read-only network exploration client for an explicitly approved mod.

        Approval comes only from the mod's own declaration (``network: true`` in
        ``config/mods/<name>.yaml``); an absent key means denied. The client uses the dedicated
        ``app.net_explore`` settings and workdir subdirectory, so the purify / digest
        ``agy-settings.json`` is never overwritten and no other channel gains network access.

        A disabled host or worker, an undeclared / unapproved mod, an unusable backend and a
        construction failure all return ``None``. Only the last three may log, and then exactly one
        rate-limited sanitized WARNING carrying the mod label and a fixed reason enum. No directory
        is created and no file is written here: the client only computes paths.
        """
        if not self._fast_enabled() or not isinstance(name, str) or not self._net_mode_enabled(mode):
            return None
        with self._state_cache.lock:
            declaration = self._mods.get(name)
        if declaration is None or not declaration.network:
            return None
        reason = "construct"
        try:
            net_explore = importlib.import_module("app.net_explore")
            backend = self._mod_backend()
            models = getattr(self._config, "models", None)
            if self._mod_openai_backend():
                # BYOK（显式 mod_backend.kind=openai）：url_body 与 search 均由宿主受控只读抓取，
                # 不启动 agy 子进程，仍守同套非内网/重定向/限流硬边界。
                raw_timeout = getattr(backend, "timeout_seconds", net_explore.MAX_TIMEOUT_SECONDS)
                try:
                    tval = float(raw_timeout)
                    timeout_s = max(1.0, min(tval, float(net_explore.MAX_TIMEOUT_SECONDS))) if math.isfinite(tval) and tval > 0 else float(net_explore.MAX_TIMEOUT_SECONDS)
                except (TypeError, ValueError):
                    timeout_s = float(net_explore.MAX_TIMEOUT_SECONDS)
                if mode == "url_body":
                    return net_explore.UrlBodyClient(timeout_seconds=timeout_s)
                return net_explore.HostSearchClient(timeout_seconds=timeout_s)
            if getattr(backend, "kind", None) != "agy_cli":
                reason = "backend"
            else:
                try:
                    params = net_explore.build_net_client_params(backend=backend, models=models, mode=mode)
                except Exception:
                    reason = "config"
                else:
                    if mode == "url_body":
                        # 2026-12-19 真机核实：agy 1.5.29 未挂载 read_url_content 工具，仅 search_web 可用。
                        # url_body 改为宿主 Python 受控只读 HTTP(S) 抓取正文；search 仍走 AgyCliClient。
                        return net_explore.UrlBodyClient(timeout_seconds=params["timeout_seconds"])
                    try:
                        validated = _validate_task_card(params["json_schema"], params["result_key"])
                    except Exception:
                        reason = "schema"
                    else:
                        return AgyCliClient(validated_schema=validated, **params)
        except (Exception, SystemExit):
            reason = "construct"
        self._warn_net_explore(name, reason)
        return None

    def _net_limiter_for(self, net_explore: ModuleType) -> object | None:
        """Return the per-host rate limiter, creating it on first approved use (no IO)."""
        with self._state_cache.lock:
            limiter = self._net_limiter
            if limiter is None:
                try:
                    limiter = self._net_limiter = net_explore.NetExploreLimiter()
                except (Exception, SystemExit):
                    return None
            return limiter

    def _bind_net_explorer(self, name: str, module: ModuleType,
                           declaration: ModDeclaration | None, generation: object) -> None:
        """CC-08: offer the read-only network explore handle to an explicitly approved mod only.

        An unapproved declaration, a disabled host or worker and a missing hook do nothing at all:
        no hook lookup, no directory, no file, no thread and no log line.
        """
        if declaration is None or not declaration.network or not self._fast_enabled():
            return
        try:
            bind = getattr(module, "bind_net_explorer", None)
            delegate = vars(module).get("delegate_url_read_request") if self._url_delegate_enabled() else None
        except (Exception, SystemExit):
            logger.error("mod_host: mods.%s.bind_net_explorer lookup failed", _label(name))
            return
        if not callable(bind) and not callable(delegate):
            return

        revoked = False

        def current() -> bool:
            return (not revoked and self._fast_generation is generation and self._fast_enabled()
                    and self._modules.get(name) is module
                    and self._mods.get(name) is declaration and declaration.network)

        def submit(query: object, *, mode: str, max_results: object = None,
                   timeout: object = None, _batch_shared: bool = False) -> Future | None:
            """Keep invalid queries distinct from valid but unavailable submissions for C3."""
            if not self._net_mode_enabled(mode):
                return None
            with self._state_cache.lock:
                if not current():
                    return None
            try:
                net_explore = importlib.import_module("app.net_explore")
            except (Exception, SystemExit):
                self._warn_net_explore(name, "module")
                return None
            # NetExploreError (ValueError) means the input is invalid, not a failed read.
            prompt = net_explore.build_net_explore_prompt(query, mode=mode)
            try:
                limit = net_explore.MAX_RESULTS if max_results is None else max_results
                if type(limit) is not int or not 1 <= limit <= net_explore.MAX_RESULTS:
                    return None
                budget = net_explore.MAX_TIMEOUT_SECONDS if timeout is None else timeout
                if type(budget) not in (int, float):
                    return None
                seconds = float(budget)
                if not math.isfinite(seconds) or seconds <= 0:
                    return None
                # The host caps every single call; a caller can only ask for less.
                seconds = min(seconds, float(net_explore.MAX_TIMEOUT_SECONDS))
            except (Exception, SystemExit):
                return None
            limiter = self._net_limiter_for(net_explore)
            if limiter is None:
                self._warn_net_explore(name, "module")
                return None
            if not _batch_shared:
                # 共享单 Mod 限流配额（url_body 与 search 同属 name 桶，保持 C6c 契约）；
                # 仅同轮多 URL 代读（≤4 条）在首条获批后复用当轮配额。
                try:
                    allowed = limiter.allow(name)
                except (Exception, SystemExit):
                    allowed = False
                if not allowed:
                    return None
            client = self.net_explore_client(name, mode=mode)
            if client is None:
                return None

            def run() -> list:
                try:
                    text = client.chat(
                        system_instruction=prompt.system_instruction, history=[], user_text=prompt.user_text,
                    )
                    payload = _net_payload(text, net_explore.NET_EXPLORE_RESULT_KEY)
                    return net_explore.normalize_net_results(payload, mode=mode)[:limit]
                except (Exception, SystemExit):
                    # One sanitized line; the query, the URL and the exception body stay out.
                    self._warn_net_explore(name, "callback")
                    return []

            try:
                from app.fast_worker_queue import get_fast_worker_queue
                with self._state_cache.lock:
                    if not current():
                        return None
                    return get_fast_worker_queue().submit(
                        run, priority=net_explore.NET_EXPLORE_QUEUE_PRIORITY, timeout=seconds,
                    )
            except (Exception, SystemExit):
                self._warn_net_explore(name, "submit")
                return None

        def explore(query: object, *, max_results: object = None,
                    timeout: object = None, mode: str = "search") -> Future | None:
            """Queue a search or an explicitly enabled URL read; None means not enqueued."""
            try:
                return submit(query, mode=mode, max_results=max_results, timeout=timeout)
            except (Exception, SystemExit):
                return None

        with self._state_cache.lock:
            if not current():
                return
        try:
            if callable(bind):
                bind(explore)
        except (Exception, SystemExit):
            with self._state_cache.lock:
                revoked = True
            logger.error("mod_host: mods.%s.bind_net_explorer failed", _label(name))
            return
        # A delegate-only mod need not store an explorer handle itself.
        if callable(delegate):
            with self._state_cache.lock:
                if current():
                    self._url_delegates[name] = (delegate, submit)

    def _stage_provider(self, name: str, module: ModuleType, media: _MediaBuild) -> None:
        hooks = vars(module)
        bind = next((hooks[key] for key in ('bind_backends', 'bind_backend_registry', 'register_backends',
                                            'bind_media_backends') if callable(hooks.get(key))), None)
        if not callable(bind):
            return
        provider = self._media_build.providers.get(name)
        taken = set(self._backends._factories) | media.factories.keys()
        if provider is None or not provider.reusable(module, taken):
            register = _MediaRegistration(taken)
            try:
                bind(register)
            except MediaCapabilityError:
                return
            except (Exception, SystemExit):
                logger.error('mod_host: mods.%s backend registration failed', _label(name))
                return
            finally:
                register._open = False
            provider = _MediaProvider(module, register._pending.copy(), register._occupancy.copy())
        media.providers[name] = provider
        media.factories.update((key, factory) for key, factory in provider.factories.items() if key not in taken)

    def _bind_media(self, name: str, module: ModuleType, generation: _MediaBuild) -> None:
        bind = vars(module).get('bind_media_service')
        if not callable(bind):
            return
        with self._state_cache.lock:
            if (generation is not self._media_build or self._modules.get(name) is not module
                    or self._media_bound.get(name) is module or name in generation.binding):
                return
            generation.binding[name] = module
        bound = False
        try:
            bind(self.media_service)
            bound = True
        except MediaCapabilityError:
            return
        except (Exception, SystemExit):
            logger.error('mod_host: mods.%s.bind_media_service failed', _label(name))
        finally:
            with self._state_cache.lock:
                if generation.binding.get(name) is module:
                    del generation.binding[name]
                    if bound and generation is self._media_build and self._modules.get(name) is module:
                        self._media_bound[name] = module

    def _load_declarations(self, modules: dict[str, ModuleType], building: ModCommandRegistry,
                           rules: _RuleGeneration, media: _MediaBuild) -> dict[str, ModDeclaration]:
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
        for path in paths:
            if path.suffix.lower() != ".yaml" or path.name.lower().endswith(".example.yaml"):
                continue
            name = path.stem
            try:
                if _linked(path):
                    raise ValueError("linked declaration")
                if not path.is_file():
                    continue
                enabled, declaration = _declaration(name, path)
                if enabled:
                    media.pending[name] = declaration
            except Exception as exc:
                logger.warning('mod_host: declaration for %s rejected (reason=parse, %s)',
                               _label(name), type(exc).__name__)

        return self._resolve_declarations(modules, building, rules, media)

    def _resolve_declarations(self, modules: dict[str, ModuleType], building: ModCommandRegistry,
                              rules: _RuleGeneration, media: _MediaBuild) -> dict[str, ModDeclaration]:
        result = {}
        pending = media.pending
        media.missing.clear()
        media.blocked.clear()
        media_enabled = self._media_enabled()
        # Resolve dependencies to a fixed point without importing blocked consumers.
        # Only THIS generation's providers count, never a removed mod's old factory.
        while pending:
            available = self._capabilities
            if media_enabled:
                available = available.union(_MEDIA_PORTS.intersection(self._backends._factories), media.factories)
            ready = [name for name, decl in pending.items() if available.issuperset(decl.requires)]
            if not ready:
                for name, decl in pending.items():
                    missing = [key for key in decl.requires if key not in available]
                    media.missing.update(_MEDIA_PORTS.intersection(missing))
                    # A registration before publication can still unblock this declaration.
                    media.blocked[name] = missing
                break
            for name in ready:
                declaration = pending.pop(name)
                try:
                    module = _import_mod(self._mods_root, declaration)
                    self._bind_module(name, module, building, rules)
                    if media_enabled:
                        self._stage_provider(name, module, media)
                    modules[name] = module
                    result[name] = declaration
                except Exception as exc:
                    logger.warning('mod_host: declaration for %s rejected (reason=import, %s)',
                                   _label(name), type(exc).__name__)
        return result

    def _bind_module(self, name: str, module: ModuleType, building: ModCommandRegistry,
                     rules: _RuleGeneration) -> None:
        """Inject the host handles a loaded mod declares; one failing bind never stops the next one.

        Isolate attribute lookup along with each hook: module-level __getattr__ may raise.
        Order is fixed: static client, dynamic factory, view, peer, commands, host turn, state, rules.
        """
        def bind_view() -> None:
            bind = getattr(module, "bind_view", None)
            if callable(bind):
                bind(None if self._view is None else ReadOnlyViewHandle(self))

        def bind_peer() -> None:
            bind = getattr(module, "bind_peer", None)
            if callable(bind):
                bind(Peer(self, name))

        def bind_commands() -> None:
            """CC-03: offer the optional bind_commands(register) hook to a loaded, enabled mod.

            The register callback carries the real owner and the admin requirement; the mod cannot
            declare either. Registrations land in a per-mod staging table first, so a hook that
            raises or collides leaves nothing behind, and a register() from a superseded
            generation is refused instead of polluting the current table.
            """
            try:
                bind = getattr(module, "bind_commands", None)
                if not callable(bind):
                    return
                accepted = self._command_state.bind(building, name, bind)
            except SystemExit:
                logger.error("mod_host: mods.%s.bind_commands failed: SystemExit", _label(name))
                return
            if not accepted:
                logger.warning("mod_host: command registration for %s rejected (conflict)", _label(name))

        self._bind_module_models(name, module)
        call(f"mods.{name}.bind_view", bind_view)
        call(f"mods.{name}.bind_peer", bind_peer)
        call(f"mods.{name}.bind_commands", bind_commands)
        self._bind_host_turn(name, module)
        self._bind_state(name, module)
        try:
            bind = vars(module).get("bind_rules")
            if callable(bind):
                self._rule_state.bind(rules, name, bind)
        except MediaCapabilityError:
            # ModRuleState rolled back the registration; MediaService logged the failure.
            return
        except (Exception, SystemExit) as exc:
            # ModRuleState has already revoked the failed owner's staged handle.
            logger.error("mod_host: mods.%s.bind_rules failed: %s", _label(name), type(exc).__name__)

    def bind_host_turn_requester(self, requester: Callable[..., Future | None] | None) -> None:
        """CC-02 / CC-04: store the coordinator's host-turn request callable.

        Pure storage under the host state lock: no validation, no IO, no log line and no thread.
        ``requester`` is called as ``requester(kind, brief, scene=scene)`` and may return
        ``Future[HostTurnOutcome]`` or ``None`` (nothing was queued). ``None`` clears it, after
        which every handle rejects without touching anything else.
        """
        with self._state_cache.lock:
            self._host_turn_requester = requester

    def _bind_host_turn(self, name: str, module: ModuleType) -> None:
        """CC-02 / CC-04: offer the optional ``bind_host_turn(handle)`` hook to an enabled mod.

        Injection only: no requester is required at bind time, no IO, no thread and no log line
        unless the hook lookup or the hook call itself fails. A module that does not declare the
        hook is left untouched, and one failing bind never stops the other hooks.
        """
        if not self._config.mod_host.enabled or not getattr(self._config.mod_host, "host_turn_enabled", True):
            return
        try:
            bind = vars(module).get("bind_host_turn")
        except (Exception, SystemExit):
            logger.error("mod_host: mods.%s.bind_host_turn lookup failed", _label(name))
            return
        if not callable(bind):
            return
        try:
            bind(HostTurnHandle(self, name, module))
        except (Exception, SystemExit):
            logger.error("mod_host: mods.%s.bind_host_turn failed", _label(name))

    def _bind_state(self, name: str, module: ModuleType) -> None:
        if not self._config.mod_host.enabled or not c7e_enabled(self._config):
            return
        try:
            bind = vars(module).get("bind_state")
            if callable(bind):
                bind(StateHandle(self, name, module))
        except (Exception, SystemExit):
            logger.error("mod_host: mods.%s.bind_state failed", _label(name))

    def bind_settlement_backup(self, commit_memory: Callable[[], None]) -> None:
        """CLI/QQ 注册 worker._commit_memory；已注入的句柄无需重新绑定。"""
        with self._state_cache.lock:
            if (self._config.mod_host.enabled and c7e_enabled(self._config)
                    and not self._state_closed and callable(commit_memory)):
                self._settlement_backup = commit_memory

    def _settlement_locked(self):
        """Create once on first use, not when loading mods or binding the worker."""
        if self._settlement_backup is None or not c7e_enabled(self._config):
            return None
        if self._daily_settlement is None:
            try:
                from app.daily_settlement import DailySettlement

                self._daily_settlement = DailySettlement(
                    self._config, commit_memory=self._settlement_backup, clock=self._clock or time.time,
                )
            except Exception:
                logger.warning("mod_host: daily settlement unavailable")
                return None
        return self._daily_settlement

    def _bind_module_models(self, name: str, module: ModuleType) -> None:
        call(f"mods.{name}.bind_background_client", self._bind_static_client, name, module)
        try:
            self._bind_factory(name, module)
        except MediaCapabilityError:
            return  # Already logged by MediaService; continue with the other hooks.
        except Exception:
            logger.error("mod_host: mods.%s.bind_background_client_factory failed", _label(name))

    def _bind_background_models(self) -> None:
        """Rebind every loaded mod's background model hooks; a no-op while mod_host is disabled.

        Disabled: no config probe, no client construction, no hook call and no log line. Enabled:
        mods are visited in load order and each hook is isolated. Factory failures are logged
        without exception details. View and peer handles are not rebound.
        """
        if not self._config.mod_host.enabled:
            return
        for name, module in list(self._modules.items()):
            self._bind_module_models(name, module)

    def _bind_factory(self, name: str, module: ModuleType) -> None:
        """Hand the mod its per-task client factory; nothing is built and no backend config is read."""
        if not self._fast_enabled():
            return
        bind_factory = getattr(module, "bind_background_client_factory", None)
        if callable(bind_factory):
            # Injection only: no client is built and no backend config is read at bind time.
            bind_factory(self._task_client_factory(name))

    def _bind_static_client(self, name: str, module: ModuleType) -> None:
        """Build the mod's static background client from its module metadata and hand it over.

        Missing or invalid metadata falls back to the historical defaults; the static client stays
        lenient (``{}`` and other legacy schemas still construct)."""
        bind = getattr(module, "bind_background_client", None)
        if not callable(bind):
            return
        schema = getattr(module, "BACKGROUND_JSON_SCHEMA", None)
        if not isinstance(schema, dict):
            return
        result_key = getattr(module, "BACKGROUND_RESULT_KEY", "ideas")
        if not isinstance(result_key, str) or not result_key.strip():
            result_key = "ideas"
        tail = getattr(module, "BACKGROUND_TAIL", "")
        if not isinstance(tail, str):
            tail = ""
        client = self.background_client(
            name, json_schema=schema, result_key=result_key, tail=tail,
        )
        bind(client)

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
            self._root / "memory", self._root / "data", self._root / "mods", self._mods_root,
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

    def _dispatch_rule_hits(self, turn: TurnInfo) -> None:
        # Capture the published modules together with their view, never across a reload.
        try:
            with self._state_cache.lock:
                view = self._current_rules()
                modules = self._modules
            if view is None:
                return
            grouped: dict[str, list[RuleHit]] = {}
            for hit in view.scan_turn(turn.text):
                grouped.setdefault(hit.owner, []).append(hit)
        except (Exception, SystemExit) as exc:
            logger.error("mod_host: rule scan failed: %s", type(exc).__name__)
            return

        for owner, hits in grouped.items():
            module = modules.get(owner)
            if module is None:
                continue
            try:
                callback = vars(module).get("on_rule_hits")
                if not callable(callback):
                    continue
                # A previous callback may have closed or reloaded the host.
                if self._current_rules() is not view:
                    return
                callback(turn, tuple(hits))
            except MediaCapabilityError:
                # MediaService already logged the failure; keep dispatching other owners.
                continue
            except (Exception, SystemExit) as exc:
                logger.error("mod_host: mods.%s.on_rule_hits failed: %s", _label(owner), type(exc).__name__)

    def _bind_digest_cards(self) -> None:
        binders = [(name, module, bind) for name, module in self._modules.items()
                   if callable(bind := getattr(module, "bind_digest_card", None))]
        if not binders:
            return
        for name, provider in self._modules.items():
            register = getattr(provider, "register_digest_card", None)
            if not callable(register):
                continue
            snapshot = getattr(provider, "registered_cards", None)
            tracked = callable(snapshot) and callable(getattr(provider, "clear_digest_cards", None))
            for owner, module, bind in binders:
                if (provider, module) in self._digest_pairs:
                    continue
                before = call(f"mods.{name}.registered_cards", snapshot) if tracked else None
                call(f"mods.{owner}.bind_digest_card", bind, self._digest_register(provider, module, register))
                if before is not None:
                    call(f"mods.{name}.registered_cards", self._record_digest_cards,
                         provider, module, before)

    def _digest_register(self, provider: ModuleType, module: ModuleType, register: Callable) -> Callable:
        # A binder can submit several cards and need not return the registration result.
        def submit(slot, prompt_fragment, schema):
            accepted = register(slot, prompt_fragment, schema)
            if accepted is True:
                self._digest_pairs.add((provider, module))
            return accepted

        return submit

    def _record_digest_cards(self, provider: ModuleType, module: ModuleType, before: tuple) -> None:
        previous = {card.slot: card for card in before}
        for card in provider.registered_cards():
            old = previous.get(card.slot)
            if old != card:
                mounts = self._digest_mounts.setdefault(provider, {})
                if card.slot in mounts:
                    old = mounts[card.slot][2]
                mounts[card.slot] = (module, card, old)

    def _release_digest_cards(self, keep: tuple[ModuleType, ...] = ()) -> None:
        self._digest_pairs = {(provider, module) for provider, module in self._digest_pairs
                              if provider in keep and module in keep}
        for provider, mounts in tuple(self._digest_mounts.items()):
            expired = {slot: item for slot, item in mounts.items()
                       if provider not in keep or item[0] not in keep}
            if not expired:
                continue
            call(f"{provider.__name__}.clear_digest_cards", self._restore_digest_cards, provider, expired)
            for slot in expired:
                del mounts[slot]
            if not mounts:
                del self._digest_mounts[provider]

    @staticmethod
    def _restore_digest_cards(provider: ModuleType, expired: dict) -> None:
        # The public registry only supports a full clear. Replay unrelated cards in order,
        # preserving manual replacements made after startup as well as pre-existing cards.
        current = provider.registered_cards()
        retained = []
        for card in current:
            entry = expired.get(card.slot)
            if entry is not None and card == entry[1]:
                card = entry[2]
            if card is not None:
                retained.append(card)
        if tuple(retained) != tuple(current):
            provider.clear_digest_cards()
            for card in retained:
                provider.register_digest_card(card.slot, card.prompt_fragment, card.schema)

    def _start_in_workspace(self, module: ModuleType, callback: Callable, *args: object) -> object:
        """Bridge legacy startup hooks that locate modsdata relative to their source tree."""
        namespace = vars(module)
        overrides = {}
        if callable(namespace.get("find_repo_root")):
            overrides["find_repo_root"] = lambda source=None: self._root
        elif module.__name__ == "mods.mind_spark":
            # This entry point derives the workspace directly from __file__. Leave the real
            # spec and package search path intact for relative imports.
            overrides["__file__"] = str(self._root / "mods" / "mind_spark" / "__init__.py")
        original = {key: namespace[key] for key in overrides}
        previous = sys.dont_write_bytecode
        try:
            namespace.update(overrides)
            sys.dont_write_bytecode = True  # Some packages import their helpers only at startup.
            return callback(*args)
        finally:
            sys.dont_write_bytecode = previous
            namespace.update(original)

    def call_hook(self, name: str, *args: object, default: object | None = None) -> tuple[object, ...]:
        if not self._config.mod_host.enabled:
            return ()
        if (name == "on_turn_start" and len(args) == 1 and isinstance(args[0], TurnInfo)
                and isinstance(args[0].text, str)):
            self._dispatch_rule_hits(args[0])
        results = []
        for mod_name, module in self._modules.items():
            callback = getattr(module, name, None)
            if not callable(callback):
                continue
            if name == "on_process_start" and self._explicit_mods_root:
                result = call(f"mods.{mod_name}.{name}", self._start_in_workspace, module, callback,
                              *args, default=default, on_error=self._record_mod_error)
            else:
                result = call(f"mods.{mod_name}.{name}", callback, *args, default=default,
                              on_error=self._record_mod_error)
            if result is not None:
                results.append(result)
        if name == "on_process_start" and not self._state_closed:
            self._bind_digest_cards()
        elif name == "on_process_stop":
            self._release_digest_cards()
        if name in _STATE_REFRESH_HOOKS:
            self._refresh_states()
        return tuple(results)

    def dispatch_mod_command(self, name: str, argument: str, *, is_admin: bool) -> str | None:
        """CC-03: run one host-managed mod command for an adapter; None means not hit / denied.

        Callbacks run outside the command state lock. Host-owned commands (the
        reserved ``/match`` extension point) are consulted first. Disabled host, no hook and no
        registration all return None without touching config, files or the log.
        """
        if not self._config.mod_host.enabled:
            return None
        if not getattr(self._config.mod_host, "admin_commands_enabled", True):
            return None
        result = self._command_state.dispatch(name, argument, is_admin=is_admin)
        if result is not None:
            self._refresh_states()
            return result
        # Keep the explicit host slot free: a registered handler always wins.
        if (is_admin is not True or not isinstance(name, str)
                or name != "/match" or not isinstance(argument, str)):
            return None
        try:
            view = self._current_rules()
            if view is None:
                return None
            parts = argument.split(maxsplit=1)
            if len(parts) != 2 or parts[0] != "test":
                return "用法：/match test <文本>"
            hits = view.preview(parts[1])
            if self._current_rules() is not view:
                return None
            if not hits:
                return "无命中"
            return "\n".join(
                f"{hit.owner}/{hit.rule_id}：{hit.fragment!r}" + ("（顺延）" if hit.carried else "")
                for hit in hits
            )
        except (Exception, SystemExit) as exc:
            # One sanitized line: the command and the exception type, never the payload or the
            # traceback. The reply stays constant so the adapter never leaks anything either.
            logger.error("mod_host: /match preview failed: %s", _error_type(exc))
            return "规则测试失败，请稍后重试。"

    def register_host_command(self, name: str, handler: Callable[[str], str], *, usage: str = "") -> bool:
        """Register an explicitly authorized host extension (currently only ``/match``).

        The table is replaced rather than mutated, so a concurrent dispatch keeps its snapshot.
        """
        if not self._config.mod_host.enabled:
            return False
        return self._command_state.register_host(name, handler, usage=usage)

    def mod_command_names(self) -> tuple[str, ...]:
        """Names of the current generation's mod commands; empty while the host is disabled."""
        if not self._config.mod_host.enabled:
            return ()
        with self._state_cache.lock:
            names = self._command_state.names()
            return names + ("/match",) if self._current_rules() is not None else names

    def _current_rules(self) -> RuleView | None:
        """Read-only scan surface for the published generation, absent on the idle path."""
        if not self._config.mod_host.enabled:
            return None
        return self._rule_state.current()

    def close(self) -> None:
        """Revoke peer snapshots, commands and rules, including any in-flight build.

        Drain any requested daily settlement outside the host lock before the store closes.
        """
        with self._state_cache.lock:
            # Retain lifecycle hooks, but switch the sampling registry to an empty generation.
            self._state_closed = True
            self._state_cache.clear()
            self._fast_generation = None
            self._url_delegates.clear()
            self._command_state.close()
            self._rule_state.close()
            self._media_build = _MediaBuild({}, {}, set())
            self._backends._provided = {}
            self._media_bound.clear()
            self._media_loading = None
            self._settlement_backup = None
            settlement, self._daily_settlement = self._daily_settlement, None
        self._release_digest_cards()
        if settlement is not None:
            settlement.close()

    def peer_state(self, name: str) -> dict:
        """Deep copy of a loaded mod's latest exposed_state() snapshot; {} when there is none."""
        if not self._config.mod_host.enabled or not isinstance(name, str):
            return {}
        return self._state_cache.read(name)

    def has_loaded(self, name: str) -> bool:
        """Return whether ``name`` is currently loaded in an enabled host (no IO)."""
        return bool(self._config.mod_host.enabled and isinstance(name, str) and name in self._modules)

    def bind_post_event_listener(self, listener: Callable[[str, dict], None]) -> None:
        """Register a host-side listener invoked *after* all mod subscribers handle an event."""
        if callable(listener) and listener not in self._post_event_listeners:
            self._post_event_listeners.append(listener)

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
        delivering = getattr(self._event_local, "delivering", None)
        if delivering is None:
            delivering = set()
            self._event_local.delivering = delivering
        depth = getattr(self._event_local, "depth", 0)
        if name in delivering:
            logger.warning("mod_host: event %s from %s dropped (already being delivered)", _label(name), _publisher_label(publisher))
            return
        if depth >= _MAX_EVENT_DEPTH:
            logger.warning("mod_host: event %s from %s dropped (nested too deeply)", _label(name), _publisher_label(publisher))
            return
        delivering.add(name)
        self._event_local.depth = depth + 1
        try:
            self._refresh_states()
            for mod_name, module in list(self._modules.items()):
                if mod_name == publisher:
                    continue
                handler = getattr(module, "on_event", None)
                if callable(handler):
                    call(f"mods.{mod_name}.on_event", handler, name, payload, on_error=self._record_mod_error)
            for listener in tuple(self._post_event_listeners):
                try:
                    listener(name, payload)
                except Exception:
                    logger.warning("mod_host: post-event listener failed for %s", _label(name), exc_info=True)
        finally:
            self._event_local.depth = depth
            delivering.discard(name)

    def _refresh_after_job(self) -> None:
        """Worker completion hook; scheduled callbacks retain their original identity."""
        if not self._config.mod_host.enabled or not self._modules:
            return
        self._refresh_states()

    def _refresh_states(self) -> None:
        # ModStateCache calls the registry accessor under the shared lock. During a
        # reload the last committed handlers remain usable, but cannot refill the cache.
        self._state_cache.refresh(
            lambda: {} if self._state_closed or self._command_state.loading_locked() else self._modules,
            self._sample_state,
        )

    @staticmethod
    def _sample_state(name: str, module: ModuleType) -> dict | None:
        try:
            try:
                expose = getattr(module, "exposed_state")
            except AttributeError:
                # Distinguish a missing hook from a failed getter without invoking it again.
                missing = object()
                if inspect.getattr_static(module, "exposed_state", missing) is missing:
                    return None
                raise
            if not callable(expose):
                return None
            state = expose()
            if not isinstance(state, dict):
                # Legacy contract: an invalid return explicitly clears the snapshot.
                logger.warning("mod_host: exposed_state of %s must return a dict of plain values", _label(name))
                return {}
            return validated_snapshot(deepcopy(state))
        except MediaCapabilityError:
            return None  # Already logged by MediaService.
        except (Exception, SystemExit):
            # B11 requires exc_info. Never raise this placeholder or attach the mod's traceback.
            logger.error("mod_host: mods.%s.exposed_state failed", _label(name),
                         exc_info=(Exception, Exception("***"), None))
            return None

    def delegate_read_request(self, turn: TurnInfo) -> tuple[str, ...]:
        """C3: collect the media refs a mod explicitly asks the kernel to delegate-read.

        Only an enabled host with both the reasoning gate (hook 8) and the dynamic injection
        slot (hook 2) enabled collects anything; every other state returns an empty tuple with
        no hook call, no file, no thread and no log line. The host never interprets the request
        and never decides any business scene on its own.
        """
        if not (self._config.mod_host.enabled and self._config.mod_host.gate_enabled
                and self._config.mod_host.inject_enabled):
            return ()
        refs: list[str] = []
        for result in self.call_hook("delegate_read_request", turn):
            if not isinstance(result, tuple) or any(
                type(ref) is not str or not ref.strip() for ref in result
            ):
                logger.warning("mod_host: delegate_read_request must return a tuple of strings")
                continue
            for ref in result:
                if ref not in refs:
                    refs.append(ref)
        return tuple(refs)

    def _url_delegate_enabled(self) -> bool:
        cfg = self._config.mod_host
        return (self._net_mode_enabled("url_body") and self._fast_enabled()
                and cfg.gate_enabled and cfg.inject_enabled)

    def has_url_delegate(self) -> bool:
        """Registry-only probe: never invoke a Mod or initialize the network channel."""
        with self._state_cache.lock:
            return self._url_delegate_enabled() and bool(self._url_delegates)

    def delegate_url_read_request(self, turn: TurnInfo) -> tuple[tuple[str, Future | None], ...]:
        """Submit this turn's URLs under the requesting Mod's own C6c authorization.

        Invalid requests are ignored. A valid URL rejected by the limiter, client or queue
        keeps its position with None so C3 can inject the objective fallback.
        """
        with self._state_cache.lock:
            if not self._url_delegate_enabled() or not self._url_delegates:
                return ()
            delegates = tuple(self._url_delegates.items())
        allowed = {match.group().rstrip(".,!?:;)]}") for match in _URL_TOKEN.finditer(turn.text)}
        if not allowed:
            return ()

        requests: dict[str, Future | None] = {}
        for name, (hook, submit) in delegates:
            try:
                urls = hook(turn)
            except Exception:
                self._warn_net_explore(name, "callback")
                continue
            if not isinstance(urls, tuple) or not all(type(url) is str for url in urls):
                continue
            batch_allowed = False
            for url in urls:
                if url not in allowed or url in requests:
                    continue
                try:
                    future = submit(url, mode="url_body", _batch_shared=batch_allowed)
                    requests[url] = future
                    if future is not None:
                        batch_allowed = True
                except ValueError:  # rejected by the C6c URL validator
                    continue
                except Exception:
                    self._warn_net_explore(name, "submit")
                    requests[url] = None
                if len(requests) >= _MAX_DELEGATE_URLS:
                    return tuple(requests.items())
        return tuple(requests.items())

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

    @staticmethod
    def _snapshot_outbound_group(result: object) -> tuple[list[OutboundMessage], list[tuple[str, ...]]]:
        """Check the entire envelope before any media IO; never trust a claimed __class__."""
        if not issubclass(type(result), tuple):
            raise TypeError
        items = tuple(tuple.__iter__(result))
        group = []
        attachments = []
        for item in items:
            cls = type(item)
            if cls is not OutboundMessage and (
                not issubclass(cls, OutboundMessage)
                or inspect.getattr_static(cls, "__getattribute__") is not object.__getattribute__
                or inspect.getattr_static(cls, "text") is not OutboundMessage.text
                or inspect.getattr_static(cls, "media") is not OutboundMessage.media
                or inspect.getattr_static(cls, "scene") is not OutboundMessage.scene
            ):
                raise TypeError
            # Read the inherited slots once, without falling back to a subclass's __getattr__.
            text = object.__getattribute__(item, "text")
            media = object.__getattribute__(item, "media")
            # scene is opaque: only a plain str passes, and it is never converted or inspected.
            scene = object.__getattribute__(item, "scene")
            if type(text) is not str or not issubclass(type(media), tuple) or type(scene) is not str:
                raise TypeError
            if tuple.__len__(media) == 0:
                # Preserve ordinary text identity, but keep tuple truth hooks out of session.
                group.append(item if type(media) is tuple else OutboundMessage(text, (), scene))
                continue
            if (type(result) is not tuple or cls is not OutboundMessage or type(media) is not tuple
                    or not text):
                raise TypeError
            attachments.append(media)
            group.append(OutboundMessage(text, media, scene))
        return group, attachments

    def collect_outbound(self) -> tuple[OutboundMessage, ...]:
        if not self._config.mod_host.enabled:
            return ()
        messages = []
        for result in self.call_hook("poll_outbound"):
            try:
                group, attachments = self._snapshot_outbound_group(result)
                if any(self._media_service.validate_outbound(refs) is None for refs in attachments):
                    if self._media_enabled():
                        logger.warning("mod_host: invalid outbound media rejected")
                    else:
                        logger.warning("mod_host: outbound media is reserved")
                    continue
            except (Exception, SystemExit):
                logger.warning("mod_host: poll_outbound must return a tuple of OutboundMessage")
                continue
            messages.extend(group)
        return tuple(messages)

    def _mod_jobs_enabled(self) -> bool:
        """Mod-owned background channels run on either worker switch.

        ``async_worker.enabled`` keeps its current meaning; ``mod_jobs_enabled`` alone drives
        Mod scheduled jobs / fast-worker submissions. The default (both off for a Mod-only
        worker) keeps the current server shape.
        """
        worker = getattr(self._config, "async_worker", None)
        return bool(getattr(worker, "enabled", False) or getattr(worker, "mod_jobs_enabled", False))

    def _mod_backend(self) -> object | None:
        """Effective backend for the Mod background / net-explore channels.

        Non-empty ``mod_backend`` fields override ``purify_backend``; an empty ``mod_backend``
        returns the purify backend object itself, so the default configuration is unchanged and
        the purify / digest channel keeps its own backend and settings.
        """
        base = getattr(self._config, "purify_backend", None)
        mod = getattr(self._config, "mod_backend", None)
        if base is None or mod is None:
            return base
        overrides: dict[str, object] = {}
        for name in _MOD_BACKEND_TEXT_FIELDS:
            value = getattr(mod, name, "")
            if isinstance(value, str) and value.strip():
                overrides[name] = value
        timeout = getattr(mod, "timeout_seconds", 0)
        if isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0:
            overrides["timeout_seconds"] = timeout
        if not overrides:
            return base
        return _BackendOverride(base, overrides)

    def _fast_enabled(self) -> bool:
        return self._config.mod_host.enabled and self._mod_jobs_enabled()

    def _bind_fast_worker(self, name: str, module: ModuleType, generation: object) -> None:
        """Offer a revocable submit handle only after the module table is committed."""
        revoked = False

        def current() -> bool:
            return (not revoked and self._fast_generation is generation and self._fast_enabled()
                    and self._modules.get(name) is module)

        def submit(callback: Callable[..., T], *, priority: str = "normal",
                   timeout: float | None = None) -> Future[T] | None:
            with self._state_cache.lock:
                if not current():
                    return None
            try:
                timeout = validate_fast_task(callback, priority, timeout)

                # Preserve the signature for the queue's cooperative deadline injection.
                @wraps(callback, updated=())
                def run(**kwargs: object) -> T:
                    try:
                        return callback(**kwargs)
                    finally:
                        try:
                            self._refresh_after_job()
                        except (Exception, SystemExit):
                            logger.warning("mod_host: fast worker state refresh failed")

                from app.fast_worker_queue import get_fast_worker_queue
                with self._state_cache.lock:
                    if not current():
                        return None
                    return get_fast_worker_queue().submit(run, priority=priority, timeout=timeout)
            except (Exception, SystemExit):
                logger.warning("mod_host: fast worker submission rejected")
                return None

        with self._state_cache.lock:
            if not current():
                return
        try:
            bind = getattr(module, "bind_fast_worker", None)
            if callable(bind):
                bind(submit)
        except (Exception, SystemExit):
            with self._state_cache.lock:
                revoked = True
            logger.warning("mod_host: bind_fast_worker failed")

    def _fast_job_guard(self, name: str, module: ModuleType, generation: object) -> Callable[[Callable[[], object]], object]:
        """Bind one submission gate to this generation, mod name and module object.

        The gate checks identity and enablement and calls the delivery callable inside the same
        critical section, so a close, a reload or a disabled mod can never race a deadline.
        A rejected snapshot returns ``None`` before the queue, the callback, the refresh or any
        log line is touched; an already accepted task is never re-checked at execution time.
        """
        def guard(deliver: Callable[[], object]) -> object:
            with self._state_cache.lock:
                if (self._fast_generation is not generation or not self._fast_enabled()
                        or self._modules.get(name) is not module):
                    return None
                return deliver()

        return guard

    def scheduled_fast_jobs(self) -> tuple[FastWorkerJob, ...]:
        """Collect validated slow jobs; AsyncWorker owns periodic submission and refresh."""
        with self._state_cache.lock:
            generation = self._fast_generation
            if generation is None or not self._modules or not self._fast_enabled():
                return ()
            modules = tuple(self._modules.items())
        jobs = []
        for name, module in modules:
            try:
                hook = getattr(module, "scheduled_fast_jobs", None)
                if not callable(hook):
                    continue
                items = hook()
                if not isinstance(items, tuple):
                    raise ValueError
                # Bind per module through the factory, never through the loop variables.
                guard = self._fast_job_guard(name, module, generation)
                for item in items:
                    try:
                        if not isinstance(item, FastWorkerJob):
                            raise ValueError
                        # Revalidate even a forged or subsequently mutated frozen instance.
                        # The host gate is authoritative: a mod cannot weaken its own snapshot.
                        jobs.append(FastWorkerJob(item.interval, item.callback, item.priority,
                                                  item.timeout, guard))
                    except (Exception, SystemExit):
                        logger.warning("mod_host: invalid scheduled fast job rejected")
            except (Exception, SystemExit):
                logger.warning("mod_host: scheduled_fast_jobs failed")
        with self._state_cache.lock:
            if generation is not self._fast_generation or not self._fast_enabled():
                return ()
        return tuple(jobs)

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
        self._reload_if_loaded(frozenset(caps) - _MEDIA_PORTS)

    def _reload_if_loaded(self, caps: frozenset[str] | None = None, *, registered: str | None = None) -> None:
        with self._state_cache.lock:
            # Check and start atomically: close() or a newer load may have won the race.
            # An in-flight build rechecks the live registry before publication.
            if registered is not None and (self._media_loading is not None
                                           or registered not in self._media_build.missing
                                           or not self._media_enabled()):
                return
            if not self._config.mod_host.enabled:
                self._rule_state.close()
                if caps is not None:
                    self._capabilities = caps
                return
            if caps is not None:
                if caps == self._capabilities:
                    return
                self._capabilities = caps
            self._fast_generation = None
            self._url_delegates.clear()
            building = self._command_state.begin_locked()
            self._media_loading = building
            rules = self._rule_state.begin_locked()
            # Invalidate in-flight samples even if this load is later cancelled.
            # Keep the previous complete snapshot visible until the new one commits.
            self._modules = self._modules.copy()
            self._state_cache.clear()

        modules: dict[str, ModuleType] = {}
        media = _MediaBuild({}, {}, set())
        try:
            # Imports and binding hooks can re-enter the host; never hold the lock here.
            declarations = self._load_declarations(modules, building, rules, media)
            while True:
                with self._state_cache.lock:
                    if self._media_loading is not building or not self._config.mod_host.enabled:
                        return
                    # A late external registration can unblock a consumer after the last
                    # dependency scan. Each retry consumes at least one new external port.
                    retry = (media.missing and self._media_enabled()
                             and not media.missing.isdisjoint(self._backends._factories))
                    if not retry:
                        self._media_loading = None
                        committed = self._command_state.finish_locked(building, publish=True)
                        self._rule_state.finish_locked(rules, publish=committed)
                        if not committed:
                            return
                        blocked, media.blocked = media.blocked, {}
                        media.pending.clear()
                        self._modules = modules
                        self._state_closed = False
                        self._mods = declarations
                        self._fast_generation = building
                        self._media_build = media
                        self._backends._provided = media.factories
                        self._media_bound = {key: mod for key, mod in self._media_bound.items()
                                             if modules.get(key) is mod}
                        break
                # Resume only blocked declarations; never rebind already staged modules.
                declarations.update(self._resolve_declarations(modules, building, rules, media))
        finally:
            with self._state_cache.lock:
                if self._media_loading is building:
                    self._media_loading = None
                    self._command_state.finish_locked(building, publish=False)
                    self._rule_state.finish_locked(rules, publish=False)

        if self._digest_pairs or self._digest_mounts:
            self._release_digest_cards(tuple(modules.values()))
        for name, missing in blocked.items():
            logger.warning('mod_host: declaration for %s rejected (ValueError: missing capabilities: %s)',
                           _label(name), ', '.join(map(_label, missing)))

        if modules and self._media_enabled():
            for name, module in modules.items():
                self._bind_media(name, module, media)
        if modules and self._fast_enabled():
            for name, module in tuple(modules.items()):
                self._bind_fast_worker(name, module, building)
                self._bind_net_explorer(name, module, declarations.get(name), building)

    def capabilities(self) -> frozenset[str]:
        if not self._media_enabled():
            return self._capabilities
        return self._capabilities | self.media_service.capabilities()

    def has(self, name: str) -> bool:
        return name in self.capabilities()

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
