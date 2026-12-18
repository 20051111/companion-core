"""Stage 3：A–E 解耦开关的运行期验收 —— 默认 = 现状，显式打开 = 新行为。

全部离线、全部 ``tmp_path`` + Fake：零真实网络 / LLM / embedding，零读写真实 ``memory/`` 与
``data/``（``tests/conftest.py`` 的 socket 阻断照常生效）。本文件只断言，不改任何源码。

覆盖的开关（宿主侧）：

* A) ``async_worker.mod_jobs_enabled`` —— Mod 调度 / fast_worker 句柄不再只看
  ``async_worker.enabled``；
* B) ``media.inbound_enabled`` / ``media.outbound_enabled`` —— 入站直读与宿主媒体服务口 /
  出站媒体彼此独立；
* C) ``mod_backend`` —— Mod 后台模型口与联网探索口不再由「提纯后端」决定（提纯 / 摘要通道
  自身配置与联网 settings 逐字不变）；
* E) ``mod_host.host_turn_enabled`` / ``mod_host.admin_commands_enabled``。
"""

from __future__ import annotations

import logging
from concurrent.futures import Future
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from app import fast_worker_queue, mod_host, net_explore, session
from app.capabilities import MEDIA_OUT_IMAGE
from app.config import AsyncWorkerCfg, MediaCfg, ModBackendCfg, ModHostCfg, ModelsCfg, PurifyBackendCfg
from app.host_turn import HOST_TURN_OK, HOST_TURN_REJECTED, HostTurnOutcome

_STATIC_SCHEMA = {"type": "object", "properties": {"ideas": {"type": "array", "items": {"type": "string"}}}}
_DYNAMIC_CARD = {
    "type": "object",
    "additionalProperties": False,
    "required": ["card"],
    "properties": {"card": {"type": "object", "properties": {"note": {"type": "string"}}}},
}


# --------------------------------------------------------------------------- helpers


@pytest.fixture(autouse=True)
def _reset_host_state():
    """两个 WARNING 限流表与共享队列都是模块级状态；保持每个用例独立。"""
    mod_host._last_bg_warning.clear()
    mod_host._last_net_warning.clear()
    yield
    mod_host._last_bg_warning.clear()
    mod_host._last_net_warning.clear()
    fast_worker_queue._SHARED_QUEUE = None


@pytest.fixture
def fake_client(monkeypatch):
    """替换 agy 客户端为记录型 Fake；零子进程、零模型、零网络。"""
    created: list[object] = []

    class Fake:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs
            created.append(self)

    monkeypatch.setattr(mod_host, "AgyCliClient", Fake)
    return SimpleNamespace(created=created)


@pytest.fixture
def declare(tmp_path, monkeypatch):
    """在 tmp_path 里声明假 Mod；导入解析到我们手动构造的模块对象。"""
    modules: dict[str, ModuleType] = {}
    directory = tmp_path / ModHostCfg(enabled=True).config_dir
    directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mod_host, "_import_mod", lambda root, declaration: modules[declaration.name])

    def add(name: str, *, network: bool | None = None) -> ModuleType:
        module = ModuleType(f"mods.{name}")
        modules[name] = module
        text = f"enabled: true\nmodule: mods.{name}\n"
        if network is not None:
            text += f"network: {str(network).lower()}\n"
        (directory / f"{name}.yaml").write_text(text, encoding="utf-8")
        return module

    return add


def _purify(root: Path, *, kind: str = "agy_cli") -> PurifyBackendCfg:
    return PurifyBackendCfg(
        kind=kind, command="agy", workdir=str(root / "agy_workdir"),
        timeout_seconds=330, print_timeout="5m", max_attempts=3, backoff_seconds=(5.0, 20.0),
    )


def _models() -> ModelsCfg:
    return ModelsCfg(
        main_chat="main-chat", fast_worker_a="fast-worker-a", fast_worker_a_effort="medium",
        fast_worker_b="fast-worker-b", main_chat_protocol="google",
        disable_thinking_kwargs=True, embedding="local-embedding",
    )


def _config(root: Path, **overrides) -> SimpleNamespace:
    values = {
        "mod_host": ModHostCfg(enabled=True),
        "async_worker": AsyncWorkerCfg(enabled=True),
        "purify_backend": _purify(root),
        "mod_backend": ModBackendCfg(),
        "models": _models(),
        "media": MediaCfg(enabled=True),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _host(root: Path, **overrides) -> mod_host.ModHost:
    return mod_host.ModHost(root, _config(root, **overrides))


def _records(caplog):
    return [record for record in caplog.records if record.name == "app.mod_host"]


def _resolved(status: str) -> Future:
    future: Future = Future()
    future.set_result(HostTurnOutcome(status))
    return future


# --------------------------------------------------------------------------- A) mod_jobs_enabled


def test_default_worker_off_keeps_every_mod_channel_closed(tmp_path, declare, fake_client, caplog):
    """默认 = 现状：``async_worker.enabled=false`` 且未开 ``mod_jobs_enabled`` 时全部关闭。"""
    caplog.set_level(logging.DEBUG)
    handles: list = []
    module = declare("demo", network=True)
    module.bind_net_explorer = handles.append

    host = _host(tmp_path, async_worker=AsyncWorkerCfg(enabled=False))

    assert host._fast_enabled() is False
    assert host.scheduled_fast_jobs() == ()
    assert host.background_task_client("demo", json_schema=_DYNAMIC_CARD, result_key="card") is None
    assert host.net_explore_client("demo") is None
    assert handles == []
    assert fake_client.created == []
    assert _records(caplog) == []


def test_worker_enabled_still_opens_mod_channels(tmp_path, declare, fake_client):
    """``async_worker.enabled=true`` 的既有行为不变。"""
    module = declare("demo", network=True)
    module.bind_net_explorer = lambda explore: None
    host = _host(tmp_path, async_worker=AsyncWorkerCfg(enabled=True))

    assert host._fast_enabled() is True
    assert host.background_task_client("demo", json_schema=_DYNAMIC_CARD, result_key="card") is not None
    assert host.net_explore_client("demo") is not None


def test_mod_jobs_enabled_alone_opens_mod_channels(tmp_path, declare, fake_client, caplog):
    """显式打开：``mod_jobs_enabled=true`` 单独即可驱动 Mod 任务与后台通道。"""
    caplog.set_level(logging.DEBUG)
    handles: list = []
    module = declare("demo", network=True)
    module.bind_net_explorer = handles.append

    host = _host(tmp_path, async_worker=AsyncWorkerCfg(enabled=False, mod_jobs_enabled=True))

    assert host._fast_enabled() is True
    assert len(handles) == 1
    assert host.background_task_client("demo", json_schema=_DYNAMIC_CARD, result_key="card") is not None
    assert host.net_explore_client("demo") is not None
    assert len(fake_client.created) == 2


def test_mod_jobs_enabled_does_not_change_the_static_client_path(tmp_path, declare, fake_client):
    """静态后台客户端本来就只受 ``mod_host.enabled`` 约束，两个开关都不改变它。"""
    declare("demo")
    closed = _host(tmp_path, async_worker=AsyncWorkerCfg(enabled=False))
    assert closed.background_client("demo", json_schema=_STATIC_SCHEMA, result_key="ideas") is not None
    assert len(fake_client.created) == 1


# --------------------------------------------------------------------------- B) media.outbound_enabled


def test_default_media_switch_keeps_the_service_port_open(tmp_path):
    host = _host(tmp_path, media=MediaCfg(enabled=True))
    assert host._media_enabled() is True


def test_outbound_disabled_closes_only_the_service_port(tmp_path):
    host = _host(tmp_path, media=MediaCfg(enabled=True, outbound_enabled=False))
    assert host._media_enabled() is False
    assert host.capabilities() == frozenset()
    assert host.media_service.has(MEDIA_OUT_IMAGE) is False


def test_master_media_switch_still_closes_the_service_port(tmp_path):
    host = _host(tmp_path, media=MediaCfg(enabled=False))
    assert host._media_enabled() is False
    assert host.media_service.has(MEDIA_OUT_IMAGE) is False


def test_missing_media_group_keeps_the_previous_closed_default(tmp_path):
    config = _config(tmp_path)
    del config.media
    host = mod_host.ModHost(tmp_path, config)
    assert host._media_enabled() is False


def _inbound_core(media: MediaCfg | None) -> SimpleNamespace:
    """A minimal core stand-in for the pure inbound switch probe (no IO, no thread)."""

    def delegate_read_request(turn):
        return ()

    return SimpleNamespace(
        config=SimpleNamespace(mod_host=ModHostCfg(enabled=True), media=media),
        mod_host=SimpleNamespace(delegate_read_request=delegate_read_request),
    )


def test_default_inbound_switch_keeps_the_delegate_read_port_open():
    """默认 = 现状：入站直读只受 ``media.enabled`` 约束。"""
    core = _inbound_core(MediaCfg(enabled=True))
    assert session.resolve_delegate_read(core) is core.mod_host.delegate_read_request


def test_inbound_disabled_closes_only_the_inbound_port():
    core = _inbound_core(MediaCfg(enabled=True, inbound_enabled=False))
    assert session.resolve_delegate_read(core) is None


def test_outbound_disabled_leaves_the_inbound_port_untouched():
    """两个开关确实解耦：只关出站 / 服务口不会影响入站直读。"""
    core = _inbound_core(MediaCfg(enabled=True, outbound_enabled=False))
    assert session.resolve_delegate_read(core) is core.mod_host.delegate_read_request


def test_master_media_switch_still_closes_the_inbound_port():
    core = _inbound_core(MediaCfg(enabled=False))
    assert session.resolve_delegate_read(core) is None


# --------------------------------------------------------------------------- C) mod_backend


def test_default_mod_backend_is_the_purify_backend_object(tmp_path, declare, fake_client):
    declare("demo")
    host = _host(tmp_path)
    assert host._mod_backend() is host._config.purify_backend

    assert host.background_client("demo", json_schema=_STATIC_SCHEMA, result_key="ideas") is not None
    kwargs = fake_client.created[0].kwargs
    assert kwargs["command"] == "agy"
    assert kwargs["workdir"] == str(tmp_path / "agy_workdir")


def test_mod_backend_override_moves_mod_channels_off_the_purify_backend(tmp_path, declare, fake_client):
    declare("demo", network=True)
    purify = _purify(tmp_path, kind="openai")
    host = _host(
        tmp_path,
        purify_backend=purify,
        mod_backend=ModBackendCfg(
            kind="agy_cli", command="agy-mod", workdir=str(tmp_path / "mod_workdir"),
        ),
    )

    client = host.background_client("demo", json_schema=_STATIC_SCHEMA, result_key="ideas")
    assert client is not None
    background = fake_client.created[0].kwargs
    assert background["command"] == "agy-mod"
    assert background["workdir"] == str(tmp_path / "mod_workdir")

    net_client = host.net_explore_client("demo")
    assert net_client is not None
    net_kwargs = fake_client.created[1].kwargs
    assert net_kwargs["command"] == "agy-mod"
    assert net_kwargs["workdir"] == str(Path(tmp_path / "mod_workdir") / net_explore.NET_EXPLORE_WORKDIR_NAME)
    # 联网通道的禁网 settings 与提纯 / 摘要通道互不覆盖。
    assert net_kwargs["settings"] is net_explore.NET_EXPLORE_SETTINGS

    # 提纯 / 摘要后端对象原封不动。
    assert host._config.purify_backend is purify
    assert (purify.kind, purify.command, purify.workdir) == (
        "openai", "agy", str(tmp_path / "agy_workdir"),
    )


def test_partial_mod_backend_override_inherits_the_rest(tmp_path, declare, fake_client):
    declare("demo")
    host = _host(
        tmp_path,
        mod_backend=ModBackendCfg(command="agy-mod"),
    )
    assert host.background_client("demo", json_schema=_STATIC_SCHEMA, result_key="ideas") is not None
    kwargs = fake_client.created[0].kwargs
    assert kwargs["command"] == "agy-mod"
    assert kwargs["workdir"] == str(tmp_path / "agy_workdir")
    assert kwargs["print_timeout"] == "5m"


def test_mod_backend_override_does_not_open_a_non_agy_purify_channel(tmp_path, declare, fake_client, caplog):
    """``mod_backend`` 为空时，Mod 通道仍由提纯后端决定（现状不变）。"""
    caplog.set_level(logging.DEBUG)
    declare("demo")
    host = _host(tmp_path, purify_backend=_purify(tmp_path, kind="openai"))
    assert host.background_client("demo", json_schema=_STATIC_SCHEMA, result_key="ideas") is None
    assert fake_client.created == []
    assert [record.getMessage() for record in _records(caplog)] == [
        "mod_host: background client unavailable for demo (backend)"
    ]


# --------------------------------------------------------------------------- E) host_turn_enabled


def test_default_host_turn_switch_binds_and_dispatches(tmp_path, declare):
    handles: list = []
    module = declare("demo")
    module.bind_host_turn = handles.append
    host = _host(tmp_path)
    assert len(handles) == 1

    calls: list = []

    def requester(kind, brief, scene=""):
        calls.append((kind, brief, scene))
        return _resolved(HOST_TURN_OK)

    host.bind_host_turn_requester(requester)
    outcome = handles[0].request_catchup().result()
    assert outcome == HostTurnOutcome(HOST_TURN_OK)
    assert calls == [("catchup", "", "")]


def test_host_turn_disabled_binds_nothing_and_rejects_without_logs(tmp_path, declare, caplog):
    caplog.set_level(logging.DEBUG)
    handles: list = []
    module = declare("demo")
    module.bind_host_turn = handles.append
    host = _host(tmp_path, mod_host=ModHostCfg(enabled=True, host_turn_enabled=False))
    assert handles == []

    def requester(*args, **kwargs):
        pytest.fail("host turn requester must not be called")

    host.bind_host_turn_requester(requester)
    handle = mod_host.HostTurnHandle(host, "demo", host._modules["demo"])
    assert handle.request_catchup().result().status == HOST_TURN_REJECTED
    assert handle.request_proactive("简报").result().status == HOST_TURN_REJECTED
    assert _records(caplog) == []


# --------------------------------------------------------------------------- E) admin_commands_enabled


def _command_mod(declare, calls):
    module = declare("demo")

    def bind_commands(register):
        register("/modping", lambda argument: calls.append(argument) or f"pong:{argument}")

    module.bind_commands = bind_commands
    return module


def test_default_admin_command_switch_dispatches(tmp_path, declare):
    calls: list = []
    _command_mod(declare, calls)
    host = _host(tmp_path)
    assert host.dispatch_mod_command("/modping", "x", is_admin=True) == "pong:x"
    assert calls == ["x"]
    # 非管理员依旧不触达 Mod 代码。
    assert host.dispatch_mod_command("/modping", "y", is_admin=False) is None
    assert calls == ["x"]


def test_admin_commands_disabled_returns_none_without_calling_the_mod(tmp_path, declare, caplog):
    caplog.set_level(logging.DEBUG)
    calls: list = []
    _command_mod(declare, calls)
    host = _host(tmp_path, mod_host=ModHostCfg(enabled=True, admin_commands_enabled=False))

    assert host.dispatch_mod_command("/modping", "x", is_admin=True) is None
    assert calls == []
    assert _records(caplog) == []
