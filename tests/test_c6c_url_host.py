"""C6c URL body and C3 delegation wiring, with no real Mod, worker, or model."""

import json
from concurrent.futures import Future
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from app import fast_worker_queue, mod_host, net_explore as net
from app.config import AsyncWorkerCfg, ModHostCfg
from app.mod_host import ModHost, TurnInfo


URL = "https://example.org/news"
TURN = TurnInfo((1,), f"看看这个：{URL}。", 123)


@pytest.fixture
def env(tmp_path, monkeypatch):
    modules = {}
    directory = tmp_path / ModHostCfg().config_dir
    directory.mkdir(parents=True)
    monkeypatch.setattr(mod_host, "_import_mod", lambda root, decl: modules[decl.name])
    monkeypatch.setattr(mod_host, "_last_net_warning", {})

    def declare(name="demo", *, network=True):
        module = modules[name] = ModuleType(f"mods.{name}")
        (directory / f"{name}.yaml").write_text(
            f"enabled: true\nmodule: mods.{name}\nnetwork: {str(network).lower()}\n", encoding="utf-8"
        )
        return module

    def host(*, worker=True, **options):
        switches = dict(enabled=True, gate_enabled=True, inject_enabled=True)
        return ModHost(tmp_path, SimpleNamespace(
            mod_host=ModHostCfg(**(switches | options)),
            async_worker=AsyncWorkerCfg(mod_jobs_enabled=worker),
            purify_backend=SimpleNamespace(kind="agy_cli", command="agy", workdir=str(tmp_path / "agy"),
                                          timeout_seconds=330, print_timeout="5m"),
            models=SimpleNamespace(fast_worker_a="fake", fast_worker_a_effort="medium"),
        ))

    client = Mock()
    url_client = Mock()
    monkeypatch.setattr(mod_host, "AgyCliClient", client)
    monkeypatch.setattr(net, "UrlBodyClient", url_client)
    pending = []

    def submit(callback, *, priority, timeout):
        future = Future()
        pending.append((future, callback))
        return future

    def run_next():
        future, callback = pending.pop(0)
        future.set_result(callback())

    queue = SimpleNamespace(submit=Mock(side_effect=submit), run_next=run_next)
    monkeypatch.setattr(fast_worker_queue, "get_fast_worker_queue", lambda: queue)
    return SimpleNamespace(declare=declare, host=host, queue=queue, client=client, url_client=url_client)


@pytest.mark.parametrize("off", ["default", "enabled", "worker", "gate_enabled", "inject_enabled",
                                 "network", "missing_hook"])
def test_inactive_delegate_never_invokes_mod_or_queue(env, off):
    module = env.declare(network=off != "network")
    hook = Mock(return_value=(URL,))
    if off != "missing_hook":
        module.delegate_url_read_request = hook
    handles = []
    module.bind_net_explorer = handles.append
    options = {} if off == "default" else {"url_body_enabled": True}
    if off in ("enabled", "worker", "gate_enabled", "inject_enabled"):
        options[off] = False
    host = env.host(**options)
    assert not host.has_url_delegate()
    assert host.delegate_url_read_request(TURN) == ()
    hook.assert_not_called()
    if off in ("default", "network"):
        assert host.net_explore_client("demo", mode="url_body") is None
    if off == "default":
        assert handles[0](URL, mode="url_body") is None
    env.client.assert_not_called()
    env.queue.submit.assert_not_called()


@pytest.mark.parametrize("enabled", [False, True])
def test_search_remains_default_and_quota_is_shared(env, enabled):
    handles = []
    module = env.declare()
    module.bind_net_explorer = handles.append
    module.delegate_url_read_request = lambda turn: (URL,)
    host = env.host(url_body_enabled=enabled)
    explore, = handles
    assert explore("x" * 201) is None
    assert explore(URL, mode="unknown") is None
    assert explore("not a URL", mode="url_body") is None
    item = dict(title="标题", summary="摘要", url=URL, relevance="高")
    env.client.return_value.chat.return_value = json.dumps([dict(item, body="忽略")] * 6)
    future = explore(URL)
    assert isinstance(future, Future)
    env.queue.run_next()
    assert future.result(timeout=0) == [item] * 5
    assert env.client.call_args.kwargs["json_schema"] == net.NET_EXPLORE_SCHEMA
    assert env.client.return_value.chat.call_args.kwargs["system_instruction"] == net.NET_EXPLORE_SYSTEM_INSTRUCTION
    if enabled:
        assert host.delegate_url_read_request(TURN) == ((URL, None),)
    env.queue.submit.assert_called_once()


def test_explicit_body_isolated_client_prompt_and_normalization(env, tmp_path):
    handles = []
    env.declare().bind_net_explorer = handles.append
    host = env.host(url_body_enabled=True, gate_enabled=False)
    assert not host.has_url_delegate()
    url = URL + "?page=1&q=" + "x" * 550
    future = handles[0](url, mode="url_body", timeout=500)
    assert isinstance(future, Future) and not future.done()
    # url_body 已改为宿主 UrlBodyClient（不走 AgyCliClient）。
    env.client.assert_not_called()
    env.url_client.assert_called_once_with(timeout_seconds=60)
    assert env.queue.submit.call_args.kwargs == {"priority": "low", "timeout": 60.0}
    body = "文" * net.MAX_BODY_CHARS
    env.url_client.return_value.chat.return_value = json.dumps([dict(url=url, body=body + "尾")])
    env.queue.run_next()
    assert future.result(timeout=0) == [{"url": url, "body": body}]
    prompt = net.build_net_explore_prompt(url, mode="url_body")
    env.url_client.return_value.chat.assert_called_once_with(
        system_instruction=prompt.system_instruction, history=[], user_text=prompt.user_text
    )
    assert handles[0]("普通搜索") is None


def test_delegate_only_accepts_whole_current_urls_and_preserves_owner(env):
    denied = env.declare("denied", network=False)
    denied.delegate_url_read_request = Mock(return_value=(URL,))
    other = "http://example.org/second"
    first = env.declare("first")
    first.delegate_url_read_request = Mock(return_value=(
        "ftp://example.org/file", "https:///broken", URL[:-1], URL + "/old", URL, URL,
    ))
    env.declare("second").delegate_url_read_request = lambda turn: (URL, other)
    host = env.host(url_body_enabled=True)
    assert host.has_url_delegate()
    assert host.delegate_url_read_request(TurnInfo((1,), "无链接", 123)) == ()
    first.delegate_url_read_request.assert_not_called()
    env.client.assert_not_called()
    turn = TurnInfo((1, 2), TURN.text + f"\n({other}) ftp://example.org/file https:///broken", 123)
    requests = host.delegate_url_read_request(turn)
    denied.delegate_url_read_request.assert_not_called()
    first.delegate_url_read_request.assert_called_once_with(turn)
    assert [url for url, _ in requests] == [URL, other]
    assert env.queue.submit.call_count == 2
    for url, future in requests:
        assert isinstance(future, Future) and not future.done()
        env.url_client.return_value.chat.return_value = json.dumps([dict(url=url, body=" 正文 ")])
        env.queue.run_next()
        assert future.result(timeout=0) == [{"url": url, "body": "正文"}]
        assert url in env.url_client.return_value.chat.call_args.kwargs["user_text"]
    host.close()
    assert not host.has_url_delegate()
    assert host.delegate_url_read_request(turn) == ()


def test_bad_hooks_are_isolated_and_submission_failure_retains_bounded_slots(env):
    urls = tuple(f"{URL}/{i}" for i in range(6))
    env.declare("broken").delegate_url_read_request = Mock(side_effect=RuntimeError("unavailable"))
    env.declare("invalid").delegate_url_read_request = lambda turn: [urls[-1]]
    env.declare("valid").delegate_url_read_request = lambda turn: urls
    host = env.host(url_body_enabled=True)
    env.queue.submit.side_effect = RuntimeError("queue closed")
    turn = TurnInfo((1,), " ".join(urls), 123)
    assert host.delegate_url_read_request(turn) == tuple((url, None) for url in urls[:4])
    env.queue.submit.assert_called_once()


def test_body_callback_failure_returns_empty_result(env):
    env.declare().delegate_url_read_request = lambda turn: (URL,)
    host = env.host(url_body_enabled=True)
    env.url_client.return_value.chat.side_effect = TimeoutError()
    ((url, future),) = host.delegate_url_read_request(TURN)
    assert url == URL and isinstance(future, Future)
    env.queue.run_next()
    assert future.result(timeout=0) == []
