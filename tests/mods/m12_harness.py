"""M12 离线联调测试台（纯测试辅助，不改任何生产代码）。

设计口径（对齐 mods/AGENTS.md 与 L1 拍板的 M12 范围）：

- **真实宿主**：用 ``app.mod_host.ModHost`` + ``app.config.load_config`` 构造，``repo_root``
  指向 ``tmp_path`` 下的临时仓库；仓库 ``mods/<name>`` 只读复制到临时仓库，运行态只可能落
  ``<tmp>/modsdata/<name>/``，**绝不触碰真实 memory/ · data/ · modsdata/**。
- **零网络 / 零模型 / 零线程 / 零子进程**：后台 client 一律由 ``FakeClient`` 顶替，
  ``AgyCliClient`` 被替换成「一构造就失败」的哨兵；fast 队列换成同步假队列（默认立即执行）；
  气象联网入口与 ``urllib.request.urlopen`` 一并封死。
- **不 import 兄弟 mod 生产模块**：跨 mod 协作只走宿主真实注入通道
  （``bind_peer`` / ``bind_rules`` / ``bind_commands`` / ``bind_host_turn`` / ``on_event`` /
  ``exposed_state``）；时钟冻结只改已由宿主加载模块的模块级属性，不额外 import 任何 mod。
- **零新增依赖**：只用标准库 + ``pytest`` + ``yaml``（项目既有）。

用法（Stage 2/3 的联调用例）::

    def test_something(m12_harness):
        host = m12_harness.build_host(["sleep_rhythm", "night_digest"])
        m12_harness.set_result("digest", {"ok": True})
        m12_harness.tick()
        assert m12_harness.turns.requests == ()
        m12_harness.assert_no_outside_writes()
"""

from __future__ import annotations

import inspect
import json
import shutil
import sys
import time
import urllib.request
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import date as _real_date
from datetime import datetime as _real_datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app import fast_worker_queue as fast_worker_queue_module
from app import mod_host as mod_host_module
from app.config import load_config
from app.host_turn import HOST_TURN_OK, HostTurnOutcome

__all__ = (
    "MOD_NAMES",
    "REAL_REPO_ROOT",
    "FakeClient",
    "FakeClock",
    "FakeQueue",
    "FakeView",
    "HostTurnRecorder",
    "M12Harness",
    "Row",
    "m12_harness",
)

#: 真实仓库根（``tests/mods/m12_harness.py`` → parents[2]）。
REAL_REPO_ROOT = Path(__file__).resolve().parents[2]

#: M12 覆盖的 8 个已交付 Mod（emoji_tone 已移出 v0.3.1 发行版；link_reader 另行独立单测；web_surfer 暂搁置）。
MOD_NAMES: tuple[str, ...] = (
    "mood_climate",
    "night_digest",
    "weather_sense",
    "life_calendar",
    "sleep_rhythm",
    "routine_keeper",
    "mind_spark",
    "shared_shelf",
)

#: 临时仓库必须具备的仓库根标记（各 Mod 的 ``find_repo_root`` 只认这两个文件）。
_MARKERS = ("ARCHITECTURE.md", "config.example.yaml")

#: 守卫覆盖的真实目录（只读 stat，绝不写入）。
_GUARDED_DIRS = ("modsdata", "data", "memory")


# --------------------------------------------------------------------------- 假时钟


class FakeClock:
    """可冻结 / 可推进的时钟：``time()`` 返回秒级时间戳，``now()`` 返回 naive 本地时间。"""

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self._stamp = float(start)

    def time(self) -> float:
        return self._stamp

    def now(self, tz=None):
        return _real_datetime.fromtimestamp(self._stamp, tz)

    def date(self):
        return _real_datetime.fromtimestamp(self._stamp).date()

    def set(self, value) -> None:
        """设为绝对时间：秒级时间戳或 ``datetime``。"""
        if isinstance(value, _real_datetime):
            self._stamp = float(value.timestamp())
        else:
            self._stamp = float(value)

    def advance(self, seconds: float) -> float:
        self._stamp += float(seconds)
        return self._stamp


class _RealCheckMeta(type):
    """让冻结子类对 ``isinstance`` / ``issubclass`` 保持与真实类型一致的语义。"""

    def __instancecheck__(cls, obj) -> bool:
        return isinstance(obj, cls.__real__)

    def __subclasscheck__(cls, sub) -> bool:
        return isinstance(sub, type) and issubclass(sub, cls.__real__)


def _frozen_datetime(clock: FakeClock):
    real = _real_datetime

    class FrozenDatetime(real, metaclass=_RealCheckMeta):  # type: ignore[misc, valid-type]
        __real__ = real

        @classmethod
        def now(cls, tz=None):
            return clock.now(tz)

    return FrozenDatetime


def _frozen_date(clock: FakeClock):
    real = _real_date

    class FrozenDate(real, metaclass=_RealCheckMeta):  # type: ignore[misc, valid-type]
        __real__ = real

        @classmethod
        def today(cls):
            return clock.date()

    return FrozenDate


# --------------------------------------------------------------------------- 假后台 / 假队列


class FakeClient:
    """CC-06 后台 client 替身：``chat()`` 只返回预置 JSON 文本，绝不联网、绝不 subprocess。"""

    def __init__(self, harness: "M12Harness", name: str, result_key: str) -> None:
        self._harness = harness
        self.name = name
        self.result_key = result_key

    def chat(self, system_instruction="", history=(), user_text="", **extra):
        call = SimpleNamespace(
            mod=self.name, result_key=self.result_key, system_instruction=system_instruction,
            history=tuple(history or ()), user_text=user_text,
        )
        self._harness.client_calls.append(call)
        payload = self._harness.client_result(self.name, self.result_key, user_text)
        return payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)


class FakeQueue:
    """CC-07 串行队列替身：零线程；默认立即同步执行，也可先攒着再 ``drain()``。"""

    def __init__(self, harness: "M12Harness", *, run_inline: bool = True) -> None:
        self._harness = harness
        self.run_inline = run_inline
        self.calls: list[SimpleNamespace] = []
        self.pending: list[tuple] = []

    def submit(self, callback, *, priority: str = "normal", timeout=None):
        if not callable(callback):
            raise TypeError("callback must be callable")
        future: Future = Future()
        self.calls.append(SimpleNamespace(callback=callback, priority=priority, timeout=timeout,
                                          future=future))
        if self.run_inline:
            self._execute(callback, future, timeout)
        else:
            self.pending.append((callback, future, timeout))
        return future

    def drain(self) -> None:
        while self.pending:
            callback, future, timeout = self.pending.pop(0)
            self._execute(callback, future, timeout)

    @staticmethod
    def _execute(callback, future: Future, timeout) -> None:
        kwargs = {}
        if timeout is not None and _accepts_deadline(callback):
            kwargs["deadline"] = time.monotonic() + float(timeout)
        try:
            future.set_result(callback(**kwargs))
        except BaseException as exc:  # noqa: BLE001 - 与真实队列一致：异常走 future，不杀队列
            future.set_exception(exc)


def _accepts_deadline(callback) -> bool:
    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == "deadline"
        and parameter.kind in (parameter.POSITIONAL_OR_KEYWORD, parameter.KEYWORD_ONLY)
        for parameter in signature.parameters.values()
    )


class _ForbiddenAgyCliClient:
    """哨兵：任何试图构造真实 agy CLI 客户端的路径都会当场失败（零子进程 / 零网络）。"""

    def __init__(self, *args, **kwargs) -> None:
        raise AssertionError("AgyCliClient must never be constructed in the M12 offline harness")


# --------------------------------------------------------------------------- 假视图 / 记录器


@dataclass(frozen=True, slots=True)
class Row:
    """宿主活跃窗口的一行（只读；字段名与 ``raw_logs`` 公开口径一致）。"""

    msg_id: int
    ts: float
    role: str
    text: str


class FakeView:
    """``ReadOnlyView`` 替身：活跃窗口 / 召回结果 / system_state 全部可注入。"""

    def __init__(self, window=(), recalled=(), state=None) -> None:
        self._window = tuple(window)
        self._recalled = tuple(recalled)
        self._state = dict(state or {})

    def active_window(self) -> tuple:
        return tuple(self._window)

    def last_recalled(self) -> tuple:
        return tuple(self._recalled)

    def system_state(self, key: str):
        return self._state.get(key)

    def set_window(self, rows) -> None:
        self._window = tuple(rows)

    def set_recalled(self, ids) -> None:
        self._recalled = tuple(ids)

    def set_state(self, key: str, value) -> None:
        self._state[key] = value

    def clear_state(self, key: str) -> None:
        self._state.pop(key, None)


class HostTurnRecorder:
    """CC-02 / CC-04 宿主主动回合记录器：记录 ``kind`` / ``brief`` / ``scene``。

    ``auto=False`` 时返回未决 ``Future``，由用例用 :meth:`settle` 决定终态（验证「在途回执」）。
    """

    def __init__(self, *, status: str = HOST_TURN_OK, auto: bool = True) -> None:
        self.status = status
        self.auto = auto
        self.requests: list[SimpleNamespace] = []
        self.pending: list[Future] = []

    def __call__(self, kind, brief, scene=""):
        self.requests.append(SimpleNamespace(kind=kind, brief=brief, scene=scene))
        future: Future = Future()
        if self.auto:
            future.set_result(HostTurnOutcome(self.status))
        else:
            self.pending.append(future)
        return future

    def settle(self, status: str = HOST_TURN_OK) -> None:
        while self.pending:
            future = self.pending.pop(0)
            if not future.done():
                future.set_result(HostTurnOutcome(status))

    def of_kind(self, kind: str) -> tuple:
        return tuple(request for request in self.requests if request.kind == kind)

    def clear(self) -> None:
        self.requests.clear()
        self.pending.clear()


# --------------------------------------------------------------------------- 工具


def _deep_update(target: dict, source: dict) -> dict:
    for key, value in source.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_update(target[key], value)
        else:
            target[key] = value
    return target


def _snapshot_dir(path: Path, depth: int = 3):
    """只读快照：目录不存在返回 ``None``，否则返回 ``(相对路径, 大小, mtime_ns)`` 排序元组。"""
    if not path.exists():
        return None
    entries: list[tuple[str, int, int]] = []
    stack = [(path, 0)]
    while stack:
        current, level = stack.pop()
        try:
            children = sorted(current.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                info = child.stat()
            except OSError:
                continue
            entries.append((str(child), info.st_size, info.st_mtime_ns))
            if child.is_dir() and level + 1 < depth:
                stack.append((child, level + 1))
    return tuple(sorted(entries))


def _mods_module_names() -> tuple[str, ...]:
    """当前 ``sys.modules`` 里所有 ``mods`` / ``mods.*`` 的模块名。"""
    return tuple(name for name in sys.modules if name == "mods" or name.startswith("mods."))


def _purge_mods() -> None:
    """清理 ``mods`` / ``mods.*`` 模块缓存（宿主 ``_local_specs`` 不接受缓存 spec 不匹配）。"""
    for name in _mods_module_names():
        del sys.modules[name]


def _is_inside(entry, root: Path) -> bool:
    """``entry``（sys.path 条目）是否落在 ``root`` 之内；无法判定一律按「否」处理。"""
    try:
        return Path(str(entry)).resolve().is_relative_to(Path(root).resolve())
    except (OSError, ValueError, TypeError):
        return False


# --------------------------------------------------------------------------- 测试台


class M12Harness:
    """基于真实 ``ModHost`` 的离线联调测试台。"""

    def __init__(self, tmp_path, monkeypatch, *, repo_root: Path | None = None,
                 clock: FakeClock | None = None) -> None:
        self.tmp_path = Path(tmp_path)
        self._monkeypatch = monkeypatch
        self.repo_root = Path(repo_root) if repo_root is not None else REAL_REPO_ROOT
        self.clock = clock or FakeClock()
        self.queue = FakeQueue(self)
        self.view = FakeView()
        self.turns = HostTurnRecorder()
        self.host = None
        self.root: Path | None = None
        self.events: list[tuple] = []
        self.client_calls: list[SimpleNamespace] = []
        self._client_results: dict[str, object] = {}
        self._builds = 0
        # build_host 前的真实仓库 ``mods`` 模块快照（模块对象原样保存，close 时逐对象还原）。
        self._stashed_mods: dict[str, object] | None = None
        self._stashed_sys_path: list | None = None
        self._stashed_meta_path: list | None = None
        self._outside_before = self._snapshot_outside()
        self._install_offline()

    # ------------------------------------------------------------------ 离线兜底

    def _install_offline(self) -> None:
        monkeypatch = self._monkeypatch
        # 冻结全局时钟（各 Mod 的 ``time.time()`` 与宿主限流窗口都走这里）。
        monkeypatch.setattr(time, "time", self.clock.time)
        # 零真实网络：即使有人绕过 mod 的 opener 也会当场失败（conftest 已封 socket，这里再叠一层）。
        def forbidden(*args, **kwargs):
            raise AssertionError("real network access is forbidden in the M12 offline harness")

        monkeypatch.setattr(urllib.request, "urlopen", forbidden)
        # 零线程 / 零 agy 子进程：串行队列换成同步假队列。
        monkeypatch.setattr(fast_worker_queue_module, "get_fast_worker_queue", lambda: self.queue)
        monkeypatch.setattr(mod_host_module, "AgyCliClient", _ForbiddenAgyCliClient)
        # 后台模型通道一律返回 FakeClient；动态任务卡仍走宿主的卡片校验。
        # 用普通函数包一层：挂到类上就是普通方法，``host.background_client(...)`` 自动带上宿主。
        def background_client(host_self, name, *, json_schema=None, result_key=None, tail="",
                              validated_schema=None):
            return self._background_client(host_self, name, json_schema=json_schema,
                                           result_key=result_key, tail=tail,
                                           validated_schema=validated_schema)

        def background_task_client(host_self, name, *, json_schema=None, result_key=None, tail=""):
            return self._background_task_client(host_self, name, json_schema=json_schema,
                                                result_key=result_key, tail=tail)

        monkeypatch.setattr(mod_host_module.ModHost, "background_client", background_client)
        monkeypatch.setattr(mod_host_module.ModHost, "background_task_client", background_task_client)

    def _background_client(self, host_self, name, *, json_schema=None, result_key=None,
                           tail="", validated_schema=None):
        if not host_self._config.mod_host.enabled:
            return None
        if validated_schema is not None and not host_self._mod_jobs_enabled():
            return None
        return self._client(name, result_key, json_schema, tail)

    def _background_task_client(self, host_self, name, *, json_schema=None, result_key=None, tail=""):
        if not host_self._config.mod_host.enabled or not host_self._mod_jobs_enabled():
            return None
        try:
            mod_host_module._validate_task_card(json_schema, result_key)
        except Exception:
            # 与宿主一致：卡片不合法 → 无 client（Mod 侧必须静默降级）。
            self.client_calls.append(SimpleNamespace(mod=name, result_key=result_key,
                                                     rejected=True, user_text=""))
            return None
        return self._client(name, result_key, json_schema, tail)

    def _client(self, name, result_key, json_schema, tail) -> FakeClient:
        key = result_key if isinstance(result_key, str) and result_key.strip() else "ideas"
        self.client_calls.append(SimpleNamespace(mod=name, result_key=key, requested=True,
                                                 schema=json_schema, tail=tail, user_text=""))
        return FakeClient(self, name, key)

    # ------------------------------------------------------------------ 模块缓存快照 / 还原

    def _stash_mods(self) -> None:
        """快照真实仓库的 ``mods`` / ``mods.*`` 模块对象后清空缓存。

        宿主 ``_local_specs`` 要求缓存模块的 origin 与临时仓库一致，所以建宿主前必须清缓存；
        但**只删不还原**会让真实仓库模块在 ``sys.modules`` 里消失，后续用例的延迟
        ``importlib.import_module`` 会造出全新模块对象（dataclass 同一性、monkeypatch 全部错位）。
        这里先原样存对象、收尾时原样写回，保证模块身份逐对象还原。
        """
        self._restore_mods()
        self._stashed_mods = {name: sys.modules[name] for name in _mods_module_names()}
        self._stashed_sys_path = list(sys.path)
        self._stashed_meta_path = list(sys.meta_path)
        _purge_mods()

    def _restore_mods(self) -> None:
        """把 ``sys.modules`` / ``sys.path`` / ``sys.meta_path`` 还原到 build_host 之前。"""
        stash = self._stashed_mods
        self._stashed_mods = None
        if stash is None:
            return
        # 先丢弃临时仓库副本（含联调期间延迟 import 出来的新模块），再原样写回快照。
        _purge_mods()
        sys.modules.update(stash)
        self._restore_import_hooks()

    def _restore_import_hooks(self) -> None:
        """不得把临时仓库路径 / 宿主本地 finder 遗留在 ``sys.path`` / ``sys.meta_path``。"""
        if self._stashed_sys_path is not None:
            sys.path[:] = [entry for entry in sys.path if not _is_inside(entry, self.tmp_path)]
            self._stashed_sys_path = None
        if self._stashed_meta_path is not None:
            kept = {id(finder) for finder in self._stashed_meta_path}
            local_finder = getattr(mod_host_module, "_LocalFinder", None)
            for finder in list(sys.meta_path):
                if id(finder) in kept:
                    continue
                if local_finder is not None and isinstance(finder, local_finder):
                    sys.meta_path.remove(finder)
            self._stashed_meta_path = None

    # ------------------------------------------------------------------ 临时仓库

    def prepare_root(self, names=MOD_NAMES, *, root: Path | None = None) -> Path:
        """建一个临时仓库根：仓库标记 + 只读复制的 ``mods/<name>`` + ``config/mods/``。"""
        if root is None:
            self._builds += 1
            root = self.tmp_path / f"repo{self._builds}"
        root = Path(root)
        (root / "mods").mkdir(parents=True, exist_ok=True)
        (root / "config" / "mods").mkdir(parents=True, exist_ok=True)
        for marker in _MARKERS:
            (root / marker).write_text(f"# m12 offline harness marker: {marker}\n", encoding="utf-8")
        for name in names:
            source = self.repo_root / "mods" / name
            target = root / "mods" / name
            if target.exists():
                continue
            shutil.copytree(source, target,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        return root

    def write_declaration(self, root: Path, name: str, *, enabled: bool = True,
                          overrides: dict | None = None) -> Path:
        """从仓库 ``config/mods/<name>.example.yaml`` 读模板，按需改 ``enabled`` 后写入临时仓库。"""
        source = self.repo_root / "config" / "mods" / f"{name}.example.yaml"
        raw = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{source}: declaration template must be a mapping")
        raw["enabled"] = bool(enabled)
        raw.update(overrides or {})
        target = Path(root) / "config" / "mods" / f"{name}.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=True), encoding="utf-8")
        return target

    def enable(self, names, *, disabled=(), root: Path | None = None) -> Path:
        """把 ``names`` 写成 ``enabled: true``、``disabled`` 写成 ``enabled: false``。"""
        names = tuple(names)
        root = self.prepare_root(names + tuple(disabled), root=root)
        for name in names:
            self.write_declaration(root, name, enabled=True)
        for name in disabled:
            self.write_declaration(root, name, enabled=False)
        return root

    def _write_config(self, root: Path, *, host_config=None, worker_config=None,
                      config_overrides=None) -> None:
        raw = yaml.safe_load((self.repo_root / "config.example.yaml").read_text(encoding="utf-8"))
        mod_host_cfg = raw.setdefault("mod_host", {})
        mod_host_cfg.update({
            "enabled": True,
            "gate_enabled": True,
            "inject_enabled": True,
            "host_turn_enabled": True,
            "admin_commands_enabled": True,
        })
        mod_host_cfg.update(host_config or {})
        worker = raw.setdefault("async_worker", {})
        # 只开 Mod 作业开关：注入 fast_worker 句柄，但不启动真实 AsyncWorker 线程。
        worker.update({"enabled": False, "mod_jobs_enabled": True})
        worker.update(worker_config or {})
        _deep_update(raw, config_overrides or {})
        (root / "config.yaml").write_text(
            yaml.safe_dump(raw, allow_unicode=True, sort_keys=True), encoding="utf-8")

    # ------------------------------------------------------------------ 建宿主

    def build_host(self, names=(), *, disabled=(), root=None, view=None, host_config=None,
                   worker_config=None, config_overrides=None, start: bool = True,
                   freeze_datetime: bool = True, host_turn_status: str = HOST_TURN_OK,
                   host_turn_auto: bool = True):
        """建一个真实 ``ModHost``（全关闭基线传 ``names=()``）。

        返回宿主对象；句柄 / 记录器同时挂在 ``self.host`` / ``self.turns`` / ``self.events``。
        """
        if self.host is not None:
            self.close()
        self._stash_mods()
        try:
            root = self.enable(names, disabled=disabled, root=root)
            self._write_config(root, host_config=host_config, worker_config=worker_config,
                               config_overrides=config_overrides)
            config = load_config("config.yaml", repo_root=root)
            self.view = view if view is not None else FakeView()
            host = mod_host_module.ModHost(root, config, view=self.view, clock=self.clock.time)
            self.host = host
            self.root = root
            self.turns = HostTurnRecorder(status=host_turn_status, auto=host_turn_auto)
            host.bind_host_turn_requester(self.turns)
            self._record_publish(host)
            self._guard_mod_net()
            if freeze_datetime:
                self._freeze_mod_datetimes()
            if start:
                host.call_hook("on_process_start")
        except BaseException:
            # 建宿主失败也必须还原全局模块状态，否则后续用例会被污染。
            self.close()
            raise
        return host

    def _record_publish(self, host) -> None:
        original = host.publish
        harness = self

        def publish(publisher, name, payload):
            harness.events.append((publisher, name, payload))
            return original(publisher, name, payload)

        host.publish = publish

    def _guard_mod_net(self) -> None:
        """已加载的 mod 若有联网 opener（气象），一律替换成「一调用就失败」的哨兵。"""
        module = sys.modules.get("mods.weather_sense.net")
        if module is None or not hasattr(module, "_open"):
            return

        def forbidden(*args, **kwargs):
            raise AssertionError("real network access is forbidden in the M12 offline harness")

        self._monkeypatch.setattr(module, "_open", forbidden)

    def _freeze_mod_datetimes(self) -> None:
        """把已由宿主加载的 mod 模块里的 ``datetime`` / ``date`` 名字换成冻结子类。

        只改模块属性（不 import 任何兄弟 mod）；``isinstance`` 语义由元类保持与真实类型一致。
        """
        frozen_datetime = _frozen_datetime(self.clock)
        frozen_date = _frozen_date(self.clock)
        for name, module in tuple(sys.modules.items()):
            if not name.startswith("mods.") or module is None:
                continue
            for attribute in ("datetime", "date", "Date", "_calendar_date"):
                value = getattr(module, attribute, None)
                if value is _real_datetime:
                    self._monkeypatch.setattr(module, attribute, frozen_datetime)
                elif value is _real_date:
                    self._monkeypatch.setattr(module, attribute, frozen_date)

    # ------------------------------------------------------------------ 便捷封装

    def call_hook(self, name: str, *args, default=None) -> tuple:
        """经宿主真实钩子分发（``on_turn_start`` 会先走 CC-11 规则总线）。"""
        return self.host.call_hook(name, *args, default=default)

    def turn(self, text: str = "", msg_ids=(1,), now=None):
        """构造一个宿主 ``TurnInfo``；``now`` 缺省取冻结时钟。"""
        stamp = int(self.clock.time()) if now is None else int(now)
        return mod_host_module.TurnInfo(tuple(msg_ids), text, stamp)

    def command(self, name: str, argument: str = "", *, is_admin: bool = True):
        """走宿主统一管理员命令口（CC-03）。"""
        return self.host.dispatch_mod_command(name, argument, is_admin=is_admin)

    def command_names(self) -> tuple:
        return self.host.mod_command_names()

    def tick(self) -> tuple:
        """把 ``scheduled_jobs()`` 的每个回调各跑一次（零真实时间节奏）。"""
        return tuple(callback() for _interval, callback in self.host.scheduled_jobs())

    def run_fast_jobs(self) -> tuple:
        """把 ``scheduled_fast_jobs()`` 的每个回调各跑一次。"""
        return tuple(job.callback() for job in self.host.scheduled_fast_jobs())

    def dynamic_blocks(self, turn=None) -> tuple:
        return self.host.collect_dynamic_blocks(turn if turn is not None else self.turn())

    def gate(self, turn=None) -> bool:
        return self.host.gate_decision(turn if turn is not None else self.turn())

    def peer_state(self, name: str) -> dict:
        return self.host.peer_state(name)

    def set_result(self, result_key: str, payload) -> None:
        """预置某个结果槽的模型返回（``dict`` / ``list`` 会自动序列化成 JSON 文本）。"""
        self._client_results[result_key] = payload

    def client_result(self, name: str, result_key: str, user_text: str):
        payload = self._client_results.get(result_key, {})
        return payload(user_text) if callable(payload) else payload

    # ------------------------------------------------------------------ 守卫 / 收尾

    def _snapshot_outside(self) -> dict:
        return {name: _snapshot_dir(self.repo_root / name) for name in _GUARDED_DIRS}

    def assert_no_outside_writes(self) -> None:
        """断言真实仓库的 ``modsdata/`` · ``data/`` · ``memory/`` 未被创建或改动。"""
        after = self._snapshot_outside()
        assert after == self._outside_before, (
            "M12 联调写到了 tmp 之外：真实仓库 modsdata/ data/ memory/ 发生变化"
        )

    def close(self) -> None:
        host, self.host = self.host, None
        if host is not None:
            try:
                host.call_hook("on_process_stop")
            except Exception:  # noqa: BLE001 - 收尾失败不得掩盖用例断言
                pass
            try:
                host.close()
            except Exception:  # noqa: BLE001
                pass
        self._restore_mods()

    def __enter__(self) -> "M12Harness":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


@pytest.fixture
def m12_harness(tmp_path, monkeypatch):
    """M12 离线联调测试台夹具：建宿主、断言 tmp 之外零写入、收尾清理 mod 模块缓存。"""
    harness = M12Harness(tmp_path, monkeypatch)
    try:
        yield harness
        harness.assert_no_outside_writes()
    finally:
        harness.close()
