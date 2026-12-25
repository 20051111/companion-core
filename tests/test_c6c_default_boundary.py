"""CC-08 (Stage 5) 跨切面回归：**默认禁网边界逐字节不变**。

本文件只做断言，不改任何源码；全部离线、全部 ``tmp_path`` + Fake，零真实子进程、零真实网络
（``tests/conftest.py`` 的 socket 阻断照常生效）。

四个切面：

1. ``app.llm._AGY_DEFAULT_SETTINGS`` 与部署脚本和基线**逐字一致**（仅允许 finish），且
   ``app.net_explore.NET_EXPLORE_SETTINGS`` 与之**不同对象、不同内容**，仅额外开放
   ``read_url_content`` 和 ``search_web``，保留 ``unsandboxed(*)`` 等兜底；
2. ``mod_host.background_client`` / ``background_task_client`` / ``_task_client_factory`` /
   ``_bind_fast_worker`` 构造出来的客户端 settings **恒为默认禁网设置**，绝不出现联网 settings，
   且它们的 workdir 与联网专用子目录互不覆盖；
3. 未获批 Mod 即使声明了 ``bind_net_explorer`` 钩子也拿不到任何联网句柄；内核提纯 / 摘要路径在
   联网通道存在（含一次完整获批探索）之后行为不变；
4. 关闭态（``mod_host.enabled=False`` 或 ``async_worker.enabled=False``）下联网通道不产生任何
   IO、线程、日志与队列提交。
"""

from __future__ import annotations

import copy
import json
import logging
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from app import fast_worker_queue, llm, mod_host, net_explore, session_digest
from app.config import AsyncWorkerCfg, ModHostCfg, ModelsCfg, PurifyBackendCfg
from app.fast_worker_queue import FastWorkerQueue

_WAIT = 10.0

# --------------------------------------------------------------------------- 基线（逐字）

# 2026-12-19 真机 init.tools，独立于生产权限常量。
_PROBE_TOOLS = """
    read_url_content search_web open_browser_url read_browser_page execute_browser_javascript
    browser_click_element browser_drag_pixel_to_pixel browser_get_dom browser_get_network_request
    browser_input browser_list_network_requests browser_mouse_down browser_mouse_up browser_move_mouse
    browser_press_key browser_refresh_page browser_resize_window browser_scroll browser_scroll_dom
    browser_select_option browser_subagent capture_browser_console_logs capture_browser_screenshot
    click_browser_pixel list_browser_pages run_command command_status send_command_input
    view_file write_to_file replace_file_content multi_replace_file_content sed_file list_dir
    grep_search find_by_name notebook_edit notebook_execution read_resource list_resources call_mcp_tool
    schedule manage_task manage_inbox send_message search_marketplace generate_image delete_knowledge
    define_subagent invoke_subagent manage_subagents run_workflow list_plugin_accounts ask_permission
    ask_custom_permission ask_question list_permissions finish wait wait_5_seconds
""".split()
_NET_ALLOWED = {"read_url_content", "search_web", "finish"}


def _allowed_probe_tools(deny):
    return {name for name in _PROBE_TOOLS if f"{name}(*)" not in deny}


#: 提纯 / 摘要 / 后台任务通道的默认 settings 基线。任何改动都会让本文件变红。
_BASELINE_AGY_SETTINGS = {
    "permissions": {
        "deny": [
            "command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)",
            "mcp(*)", "unsandboxed(*)",
            *(f"{name}(*)" for name in _PROBE_TOOLS if name != "finish"),
        ],
    },
    "toolPermission": "strict",
    "disableSlashCommands": True,
}

#: 联网通道保留旧兜底，并拒绝除正文、检索和收尾以外的全部真机工具。
_REQUIRED_NET_DENY = (
    "command(*)",
    "read_file(*)",
    "write_file(*)",
    "execute_url(*)",
    "mcp(*)",
    "unsandboxed(*)",
    *(f"{name}(*)" for name in _PROBE_TOOLS if name not in _NET_ALLOWED),
)

_ITEM = {"title": "标题", "summary": "摘要", "url": "https://example.com/a", "relevance": "高"}

_STATIC_SCHEMA = {"type": "object", "properties": {"ideas": {"type": "array", "items": {"type": "string"}}}}
_DYNAMIC_CARD = {
    "type": "object",
    "additionalProperties": False,
    "required": ["card"],
    "properties": {"card": {"type": "object", "properties": {"note": {"type": "string"}}}},
}


# --------------------------------------------------------------------------- helpers


def _backend(root: Path, *, kind: str = "agy_cli", timeout_seconds: int = 330) -> PurifyBackendCfg:
    return PurifyBackendCfg(
        kind=kind, command="agy", workdir=str(root / "agy_workdir"),
        timeout_seconds=timeout_seconds, print_timeout="5m", max_attempts=3,
        backoff_seconds=(5.0, 20.0),
    )


def _models() -> ModelsCfg:
    return ModelsCfg(
        main_chat="main-chat", fast_worker_a="fast-worker-a", fast_worker_a_effort="medium",
        fast_worker_b="fast-worker-b", main_chat_protocol="google",
        disable_thinking_kwargs=True, embedding="local-embedding",
    )


def _host(root: Path, *, host_enabled: bool = True, worker_enabled: bool = True,
          backend: PurifyBackendCfg | None = None, models: ModelsCfg | None = None) -> mod_host.ModHost:
    config = SimpleNamespace(
        mod_host=ModHostCfg(enabled=host_enabled),
        async_worker=AsyncWorkerCfg(enabled=worker_enabled),
        purify_backend=backend if backend is not None else _backend(root),
        models=models if models is not None else _models(),
    )
    return mod_host.ModHost(root, config)


@pytest.fixture(autouse=True)
def _reset_warning_state():
    """两个 WARNING 限流表都是模块级状态；保持每个用例独立。"""
    mod_host._last_bg_warning.clear()
    mod_host._last_net_warning.clear()
    yield
    mod_host._last_bg_warning.clear()
    mod_host._last_net_warning.clear()


@pytest.fixture(autouse=True)
def _reset_shared_queue():
    yield
    fast_worker_queue._SHARED_QUEUE = None


@pytest.fixture
def declare(tmp_path, monkeypatch):
    """在 tmp_path 里声明假 Mod；导入一律解析成我们手工构造的模块对象（不执行任何真实 mod 代码）。"""
    modules: dict[str, ModuleType] = {}
    directory = tmp_path / ModHostCfg(enabled=True).config_dir
    directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mod_host, "_import_mod", lambda root, declaration: modules[declaration.name])

    def add(name: str, module: ModuleType | None = None, *, enabled: bool = True,
            network: bool | None = None) -> ModuleType:
        if module is None:
            module = ModuleType(f"mods.{name}")
        modules[name] = module
        text = f"enabled: {str(enabled).lower()}\nmodule: mods.{name}\n"
        if network is not None:
            text += f"network: {str(network).lower()}\n"
        (directory / f"{name}.yaml").write_text(text, encoding="utf-8")
        return module

    return add


@pytest.fixture
def record_client(monkeypatch):
    """把宿主侧的 agy 客户端换成只记录构造参数的 Fake：零子进程、零模型、零网络。"""
    created: list[SimpleNamespace] = []

    class Fake:
        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs
            self.calls: list[dict] = []
            created.append(self)

        def chat(self, *, system_instruction, history, user_text):
            self.calls.append(
                {"system_instruction": system_instruction, "history": history, "user_text": user_text}
            )
            return json.dumps([dict(_ITEM)], ensure_ascii=False)

    monkeypatch.setattr(mod_host, "AgyCliClient", Fake)
    return created


@pytest.fixture
def queue(monkeypatch):
    """一个真实但完全隔离的串行队列；记录宿主如何提交。"""
    inner = FastWorkerQueue()
    recorder = SimpleNamespace(inner=inner, submits=[], taken=0)

    def submit(callback, *, priority=fast_worker_queue.DEFAULT_PRIORITY, timeout=None):
        recorder.submits.append((callback, priority, timeout))
        return inner.submit(callback, priority=priority, timeout=timeout)

    recorder.submit = submit

    def accessor(*args, **kwargs):
        recorder.taken += 1
        return recorder

    monkeypatch.setattr(fast_worker_queue, "get_fast_worker_queue", accessor)
    try:
        yield recorder
    finally:
        inner.shutdown(wait=True)


@pytest.fixture
def thread_starts(monkeypatch):
    started: list[threading.Thread] = []
    original = threading.Thread.start

    def record(thread):
        started.append(thread)
        return original(thread)

    monkeypatch.setattr(threading.Thread, "start", record)
    return started


def _records(caplog):
    return [
        record for record in caplog.records
        if record.name in ("app.mod_host", "app.net_explore", "app.fast_worker_queue")
    ]


def _snapshot(root: Path) -> set:
    return {path.relative_to(root) for path in root.rglob("*")}


def _net_workdir(root: Path) -> Path:
    return net_explore.net_explore_workdir(_backend(root).workdir)


def _assert_default_channel(kwargs: dict, *, root: Path) -> None:
    """一次宿主侧客户端构造必须落在默认禁网通道上。"""
    # 默认通道从不传 settings：客户端因此回落到 llm._AGY_DEFAULT_SETTINGS。
    assert "settings" not in kwargs
    assert kwargs.get("settings") is None
    assert kwargs.get("settings") is not net_explore.NET_EXPLORE_SETTINGS
    # workdir 是提纯 / 摘要的持久目录，绝不是联网专用子目录，也不落在其内部。
    workdir = Path(kwargs["workdir"])
    assert workdir == Path(_backend(root).workdir)
    assert workdir != _net_workdir(root)
    assert net_explore.NET_EXPLORE_WORKDIR_NAME not in workdir.parts
    # 联网通道的 schema / 结果槽位不会出现在默认通道上。
    assert kwargs.get("json_schema") is not net_explore.NET_EXPLORE_SCHEMA
    assert kwargs.get("validated_schema") != net_explore.NET_EXPLORE_SCHEMA
    assert kwargs.get("result_key") != net_explore.NET_EXPLORE_RESULT_KEY


# --------------------------------------------------------------------------- ① settings 基线


def test_default_agy_settings_match_the_baseline_verbatim():
    assert llm._AGY_DEFAULT_SETTINGS == _BASELINE_AGY_SETTINGS
    assert json.dumps(llm._AGY_DEFAULT_SETTINGS, sort_keys=True) == json.dumps(
        _BASELINE_AGY_SETTINGS, sort_keys=True
    )
    permissions = llm._AGY_DEFAULT_SETTINGS["permissions"]
    assert set(permissions) == {"deny"}
    assert permissions["deny"] == _BASELINE_AGY_SETTINGS["permissions"]["deny"]
    assert _allowed_probe_tools(permissions["deny"]) == {"finish"}
    # 默认通道连只读 URL 检索都是拒绝的。
    assert "read_url(*)" in permissions["deny"]
    assert llm._AGY_DEFAULT_SETTINGS["toolPermission"] == "strict"
    assert llm._AGY_DEFAULT_SETTINGS["disableSlashCommands"] is True


def test_windows_deploy_check_uses_default_agy_settings():
    script = Path(__file__).resolve().parents[1] / "deploy/windows/agy_deploy_check.ps1"
    assignments = [
        line.partition("=")[2].strip()
        for line in script.read_text(encoding="utf-8-sig").splitlines()
        if line.partition("=")[0].strip() == "$denySettings"
    ]
    (literal,) = assignments
    assert literal.startswith("'") and literal.endswith("'")
    assert json.loads(literal[1:-1]) == llm._AGY_DEFAULT_SETTINGS == _BASELINE_AGY_SETTINGS


def test_net_explore_settings_are_a_different_object_with_no_shared_state():
    assert net_explore.NET_EXPLORE_SETTINGS is not llm._AGY_DEFAULT_SETTINGS
    assert net_explore.NET_EXPLORE_SETTINGS != llm._AGY_DEFAULT_SETTINGS
    assert (
        net_explore.NET_EXPLORE_SETTINGS["permissions"]["deny"]
        is not llm._AGY_DEFAULT_SETTINGS["permissions"]["deny"]
    )
    assert net_explore.NET_EXPLORE_SETTINGS["permissions"]["deny"] is not net_explore.NET_EXPLORE_DENY


def test_net_explore_settings_still_deny_every_dangerous_capability():
    settings = net_explore.NET_EXPLORE_SETTINGS
    permissions = settings["permissions"]
    # allow 只有一条 read_url(*)：它是权限引擎的 action 规则名（对应工具 read_url_content），
    # 不是逃生阀；其余能力全部 deny。
    assert set(permissions) == {"allow", "deny"}
    assert permissions["allow"] == ["read_url(*)"]
    assert set(settings) == {"permissions", "toolPermission", "disableSlashCommands"}
    deny = permissions["deny"]
    for capability in _REQUIRED_NET_DENY:
        assert capability in deny
    # strict 会强制逐次审批、headless 下被 soft-deny，导致只读工具永远调不动。
    assert settings["toolPermission"] == "request-review"
    assert settings["disableSlashCommands"] is True
    assert len(deny) == len(_REQUIRED_NET_DENY)
    assert set(net_explore.NET_EXPLORE_ALLOWED_TOOLS) == _NET_ALLOWED
    assert _allowed_probe_tools(deny) == _NET_ALLOWED
    assert "read_url(*)" not in deny
    # 除旧占位名外，只有两个真实只读工具从默认 deny 中移除。
    assert set(deny) == set(_BASELINE_AGY_SETTINGS["permissions"]["deny"]) - {
        "read_url(*)", "read_url_content(*)", "search_web(*)",
    }


def test_net_explore_module_never_touches_the_default_settings_object():
    source = Path(net_explore.__file__).read_text(encoding="utf-8")
    # 纯模块：既不导入 app.llm，也不引用默认 settings 对象。
    assert "import app.llm" not in source
    assert "from app.llm" not in source
    assert "app.llm import" not in source
    # 复制一份再改，基线对象本身一个字节都不变。
    before = copy.deepcopy(llm._AGY_DEFAULT_SETTINGS)
    mutated = copy.deepcopy(net_explore.NET_EXPLORE_SETTINGS)
    mutated["permissions"]["deny"].append("read_url(*)")
    assert llm._AGY_DEFAULT_SETTINGS == before


# --------------------------------------------------------------------------- ② 宿主侧默认通道


def test_background_client_never_receives_network_settings(tmp_path, declare, record_client):
    declare("demo")
    host = _host(tmp_path)

    client = host.background_client("demo", json_schema=_STATIC_SCHEMA, result_key="ideas")
    assert client is not None
    assert len(record_client) == 1
    _assert_default_channel(record_client[0].kwargs, root=tmp_path)
    assert record_client[0].kwargs["json_schema"] == _STATIC_SCHEMA


def test_background_client_real_instance_keeps_the_default_settings_object(tmp_path, declare):
    """不替换客户端：真实 AgyCliClient 构造无 IO，可直接核对它实际持有的 settings / workdir。"""
    declare("demo")
    host = _host(tmp_path)

    client = host.background_client("demo", json_schema=_STATIC_SCHEMA, result_key="ideas")
    assert isinstance(client, llm.AgyCliClient)
    assert client._settings is llm._AGY_DEFAULT_SETTINGS
    assert client._settings == _BASELINE_AGY_SETTINGS
    assert client._workdir == Path(_backend(tmp_path).workdir)
    assert client._workdir != _net_workdir(tmp_path)
    # 只算路径、不建目录、不写 settings 文件。
    assert not Path(_backend(tmp_path).workdir).exists()
    assert not _net_workdir(tmp_path).exists()


def test_background_task_client_and_factory_stay_on_the_default_channel(tmp_path, declare, record_client):
    declare("demo")
    host = _host(tmp_path)

    client = host.background_task_client("demo", json_schema=_DYNAMIC_CARD, result_key="card")
    assert client is not None
    assert len(record_client) == 1
    kwargs = record_client[0].kwargs
    _assert_default_channel(kwargs, root=tmp_path)
    assert isinstance(kwargs["validated_schema"], dict)
    assert kwargs["validated_schema"]["type"] == "object"

    factory = host._task_client_factory("demo")
    built = factory(json_schema=_DYNAMIC_CARD, result_key="card", tail="")
    assert built is not None
    assert len(record_client) == 2
    _assert_default_channel(record_client[1].kwargs, root=tmp_path)


def test_task_client_factory_without_a_card_builds_nothing(tmp_path, declare, record_client, caplog):
    caplog.set_level(logging.DEBUG)
    declare("demo")
    host = _host(tmp_path)

    assert host._task_client_factory("demo")() is None
    assert record_client == []
    assert not Path(_backend(tmp_path).workdir).exists()


def test_static_background_client_hook_stays_on_the_default_channel(tmp_path, declare, record_client):
    module = declare("demo")
    module.BACKGROUND_JSON_SCHEMA = _STATIC_SCHEMA
    module.BACKGROUND_RESULT_KEY = "ideas"
    module.BACKGROUND_TAIL = ""
    bound: list[object] = []
    module.bind_background_client = bound.append

    _host(tmp_path)
    assert len(bound) == 1
    assert len(record_client) == 1
    _assert_default_channel(record_client[0].kwargs, root=tmp_path)


def test_fast_worker_path_builds_default_channel_clients_only(tmp_path, declare, record_client, queue):
    """_bind_fast_worker 给出的提交句柄 + 任务工厂：队列里造出来的客户端仍是默认禁网设置。"""
    module = declare("demo")
    submits: list[object] = []
    factories: list[object] = []
    module.bind_fast_worker = submits.append
    module.bind_background_client_factory = factories.append

    host = _host(tmp_path)
    assert len(submits) == 1 and len(factories) == 1
    assert host.mods()["demo"].network is False  # 未获批：与联网通道无关

    def job():
        return factories[0](json_schema=_DYNAMIC_CARD, result_key="card")

    future = submits[0](job)
    assert future is not None
    built = future.result(timeout=_WAIT)
    assert built is not None
    assert len(record_client) == 1
    _assert_default_channel(record_client[0].kwargs, root=tmp_path)
    assert queue.inner.pending() == 0
    assert not _net_workdir(tmp_path).exists()


def test_default_channel_workdirs_never_collide_with_the_net_subdirectory(tmp_path, declare, record_client):
    declare("demo")
    host = _host(tmp_path)
    host.background_client("demo", json_schema=_STATIC_SCHEMA, result_key="ideas")
    host.background_task_client("demo", json_schema=_DYNAMIC_CARD, result_key="card")

    net_dir = _net_workdir(tmp_path)
    assert net_dir.parent == Path(_backend(tmp_path).workdir)
    assert net_dir.name == net_explore.NET_EXPLORE_WORKDIR_NAME
    for client in record_client:
        workdir = Path(client.kwargs["workdir"])
        # 默认通道永远指向 base 本身：既不是联网子目录，也不落在联网子目录里面。
        assert workdir != net_dir
        assert not workdir.is_relative_to(net_dir)
        assert net_dir.parent == workdir


# --------------------------------------------------------------------------- ③ 未获批 / 提纯摘要不变


@pytest.mark.parametrize("network", [None, False])
def test_unapproved_mod_with_the_hook_gets_no_network_handle(
    tmp_path, declare, record_client, queue, thread_starts, caplog, network
):
    caplog.set_level(logging.DEBUG)
    handles: list = []
    hook = Mock(side_effect=lambda explore: handles.append(explore))
    module = declare("demo", network=network)
    module.bind_net_explorer = hook

    before = _snapshot(tmp_path)
    host = _host(tmp_path)

    assert host.mods()["demo"].network is False
    hook.assert_not_called()
    assert handles == []
    assert host.net_explore_client("demo") is None
    assert record_client == []
    assert queue.submits == [] and queue.taken == 0
    assert thread_starts == []
    assert _records(caplog) == []
    assert host._net_limiter is None
    assert _snapshot(tmp_path) == before


def test_approval_is_per_mod_and_never_leaks(tmp_path, declare, record_client, queue):
    unapproved = declare("quiet")
    unapproved.bind_net_explorer = Mock()
    approved = declare("loud", network=True)
    handles: list = []
    approved.bind_net_explorer = handles.append

    host = _host(tmp_path)
    unapproved.bind_net_explorer.assert_not_called()
    assert len(handles) == 1
    assert host.net_explore_client("quiet") is None
    assert record_client == []
    # 获批的那一个仍然受限流约束，但它的句柄只属于它自己。
    assert handles[0]("查询") is not None
    assert len(queue.submits) == 1
    assert record_client[0].kwargs["settings"] is net_explore.NET_EXPLORE_SETTINGS


def test_purify_and_digest_paths_are_unchanged_while_the_net_channel_exists(
    tmp_path, declare, record_client, queue
):
    module = declare("demo", network=True)
    handles: list = []
    module.bind_net_explorer = handles.append
    config = SimpleNamespace(purify_backend=_backend(tmp_path), models=_models())
    baseline_before = copy.deepcopy(llm._AGY_DEFAULT_SETTINGS)

    host = _host(tmp_path)
    assert len(handles) == 1
    future = handles[0]("量子计算的最新进展")
    assert future is not None
    assert future.result(timeout=_WAIT) == [dict(_ITEM)]

    # 联网通道跑过一整轮之后，默认 settings 一个字节都没变。
    assert llm._AGY_DEFAULT_SETTINGS == baseline_before
    assert llm._AGY_DEFAULT_SETTINGS == _BASELINE_AGY_SETTINGS

    from app.async_worker import RedlineGuardClient

    digest_client = session_digest.build_digest_client(config)
    assert isinstance(digest_client, RedlineGuardClient)
    inner_digest = digest_client._client
    assert isinstance(inner_digest, llm.AgyCliClient)
    assert inner_digest._settings is llm._AGY_DEFAULT_SETTINGS
    assert inner_digest._workdir == Path(_backend(tmp_path).workdir)
    assert inner_digest._workdir != _net_workdir(tmp_path)
    assert inner_digest._result_key == "digest"
    assert not Path(_backend(tmp_path).workdir).exists()
    assert not _net_workdir(tmp_path).exists()


# --------------------------------------------------------------------------- ④ 关闭态


@pytest.mark.parametrize("mode", ["host_off", "worker_off"])
def test_closed_state_net_channel_touches_nothing(
    tmp_path, declare, record_client, queue, thread_starts, caplog, mode
):
    caplog.set_level(logging.DEBUG)
    handles: list = []
    hook = Mock(side_effect=lambda explore: handles.append(explore))
    module = declare("demo", network=True)  # 即使声明获批，关闭态也一律不生效
    module.bind_net_explorer = hook

    before = _snapshot(tmp_path)
    host = _host(tmp_path, host_enabled=mode != "host_off", worker_enabled=mode != "worker_off")

    hook.assert_not_called()
    assert handles == []
    assert host.net_explore_client("demo") is None
    assert record_client == []
    assert queue.submits == [] and queue.taken == 0
    assert thread_starts == []
    assert _records(caplog) == []
    assert host._net_limiter is None
    assert _snapshot(tmp_path) == before
    assert not (tmp_path / "agy_workdir").exists()
    assert not _net_workdir(tmp_path).exists()


def test_worker_disabled_after_binding_revokes_the_handle_without_io(
    tmp_path, declare, record_client, queue, thread_starts, caplog
):
    caplog.set_level(logging.DEBUG)
    handles: list = []
    module = declare("demo", network=True)
    module.bind_net_explorer = handles.append
    config = SimpleNamespace(
        mod_host=ModHostCfg(enabled=True),
        async_worker=AsyncWorkerCfg(enabled=True),
        purify_backend=_backend(tmp_path),
        models=_models(),
    )
    host = mod_host.ModHost(tmp_path, config)
    assert len(handles) == 1

    before = _snapshot(tmp_path)
    config.async_worker = AsyncWorkerCfg(enabled=False)
    assert handles[0]("查询") is None
    assert host.net_explore_client("demo") is None
    assert queue.submits == []
    assert thread_starts == []
    assert _records(caplog) == []
    assert _snapshot(tmp_path) == before
