"""真实 link_reader → ModHost → C3，队列与客户端离线替身。"""

import json
from concurrent.futures import Future
from contextlib import closing
from dataclasses import replace
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import mod_host, net_explore as net
from app.config import ModHostCfg
from app.mod_host import TurnInfo
from app.session import DELEGATE_READ_PLACEHOLDER, DELEGATE_READ_UNTRUSTED_NOTE, TurnCoordinator
from mods.link_reader import urls
from tests.test_c3_delegate_read import _rows, build  # noqa: F401
from tests.test_c6c_url_host import env  # noqa: F401


ROOT = Path(__file__).resolve().parents[2]
URL = "https://example.org/news"
TEXT = f"请读一下（{URL}）。"
LONG_URL = URL + "?page=" + "a" * urls.MAX_QUERY_CHARS


def test_delegate_urls_keeps_original_order_and_caps_four_distinct_links():
    first = "https://Example.org/A%20B?b=2&a=1"
    other = "http://example.org/other"
    text = f"({first}), {URL}。{first}！ {other}; {LONG_URL} https://example.org/extra"
    assert urls.build_query(LONG_URL) is None
    assert urls.delegate_urls(text) == (first, URL, other, LONG_URL)
    assert urls.delegate_urls("刚才那篇呢？") == ()


@pytest.mark.parametrize("invalid", [
    "ftp://example.org/file", "http://192.168.1.2/", "http://127.0.0.1/",
    "http://169.254.1.2/", URL + "/" + "a" * urls.MAX_URL_CHARS,
])
def test_invalid_links_do_not_displace_valid_link(invalid):
    assert urls.delegate_urls(f"{invalid} {URL}") == (URL,)


def test_credentials_are_rejected_not_rewritten(caplog):
    sentinel = "-".join(("test", "private", "value"))
    text = f"https://reader:{sentinel}@example.org/ {URL}?access_token={sentinel}"
    assert urls.delegate_urls(text) == ()
    assert sentinel not in caplog.text


@pytest.fixture
def reader(env, tmp_path, monkeypatch):
    # 每例独立入口，避免宿主绑定的句柄、运行态在用例之间共享。
    spec = spec_from_file_location("mods.link_reader", ROOT / "mods/link_reader/__init__.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    module.find_repo_root = lambda source: tmp_path
    monkeypatch.setattr(mod_host, "_import_mod", lambda root, decl: module)
    env.declare("link_reader")
    return module


def _session(core, host):
    core.mod_host = host
    host.call_hook("on_process_start")
    return closing(TurnCoordinator(
        core, host=host, gate=host.gate_decision, inject=host.collect_dynamic_blocks,
        lifecycle=lambda name, args: host.call_hook(name, *args), base_window=0.05,
        delegate_timeout=5,
    ))


@pytest.mark.parametrize("off", ["default", "network", "gate_enabled", "inject_enabled", "worker"])
def test_missing_authorization_or_channel_never_calls_delegate(reader, env, off):
    if off == "network":
        env.declare("link_reader", network=False)
    options = {} if off == "default" else {"url_body_enabled": True}
    if off in ("gate_enabled", "inject_enabled", "worker"):
        options[off] = False
    hook = reader.delegate_url_read_request = Mock(wraps=reader.delegate_url_read_request)
    with closing(env.host(**options)) as host:
        host.call_hook("on_process_start")
        assert not host.has_url_delegate()
        assert host.delegate_url_read_request(TurnInfo((1,), TEXT, 123)) == ()
    hook.assert_not_called()
    env.queue.submit.assert_not_called()
    env.client.assert_not_called()


def test_disabled_example_preserves_chat_and_raw_log(build, env, tmp_path, monkeypatch):
    declaration = tmp_path / ModHostCfg().config_dir / "link_reader.yaml"
    declaration.write_bytes((ROOT / "config/mods/link_reader.example.yaml").read_bytes())
    importer = Mock()
    monkeypatch.setattr(mod_host, "_import_mod", importer)
    baseline = build("baseline", media_enabled=False)
    with closing(TurnCoordinator(baseline, base_window=0.05)) as session:
        session.submit(TEXT)
        session.barrier()
    core = build(media_enabled=False)
    with closing(env.host()) as host, _session(core, host) as session:
        assert not host.has_url_delegate()
        session.submit(TEXT)
        session.barrier()
    importer.assert_not_called()
    env.queue.submit.assert_not_called()
    assert core.client.call_log == baseline.client.call_log
    assert core.raw_log.path.read_bytes() == baseline.raw_log.path.read_bytes()


def test_search_only_carries_excerpt_to_followup(reader, env):
    first = TurnInfo((1,), TEXT, 123)
    followup = TurnInfo((2,), "这篇的要点呢？", 124)
    item = dict(title="示例文章", summary="离线摘录要点", url=URL, relevance="高")
    env.client.return_value.chat.return_value = json.dumps([item])
    with closing(env.host()) as host:
        host.call_hook("on_process_start")
        host.call_hook("on_turn_start", first)
        assert "尚未读取到该链接内容" in "".join(host.collect_dynamic_blocks(first))
        assert env.client.call_args.kwargs["json_schema"] == net.NET_EXPLORE_SCHEMA
        env.queue.run_next()
        host.call_hook("on_turn_start", followup)
        assert "离线摘录要点" in "".join(host.collect_dynamic_blocks(followup))
    env.queue.submit.assert_called_once()


def test_delegate_error_leaves_search_available(reader, env, monkeypatch):
    turn = TurnInfo((1,), TEXT, 123)
    monkeypatch.setattr(urls, "delegate_urls", Mock(side_effect=ValueError("invalid candidate")))
    with closing(env.host(url_body_enabled=True)) as host:
        host.call_hook("on_process_start")
        assert host.has_url_delegate()
        assert host.delegate_url_read_request(turn) == ()
        env.queue.submit.assert_not_called()
        host.call_hook("on_turn_start", turn)
        assert env.client.call_args.kwargs["json_schema"] == net.NET_EXPLORE_SCHEMA
        assert "尚未读取到该链接内容" in "".join(host.collect_dynamic_blocks(turn))


@pytest.mark.parametrize("outcome", ["body", "empty", "rejected"])
def test_real_delegate_injects_body_or_host_placeholder(build, reader, env, outcome):
    core = build(media_enabled=False)
    core.config = replace(core.config, mod_host=replace(core.config.mod_host, url_body_enabled=True))
    body = "  " if outcome == "empty" else "离线正文<节选>"
    env.url_client.return_value.chat.return_value = json.dumps([dict(url=URL, body=body)])

    def submit(callback, *, priority, timeout):
        if outcome == "rejected":
            return None
        future = Future()
        future.set_result(callback())
        return future

    env.queue.submit.side_effect = submit
    with closing(env.host(url_body_enabled=True)) as host, _session(core, host) as session:
        assert host.has_url_delegate()
        delegate = host.delegate_url_read_request
        requests = []

        def record(turn):
            result = delegate(turn)
            requests.extend(result)
            return result

        host.delegate_url_read_request = record
        session.submit(TEXT)
        session.barrier()
        (requested_url, future), = requests
        assert requested_url == URL
        assert (future is None) == (outcome == "rejected")
        assert reader.delegate_url_read_request(TurnInfo((2,), "刚才那篇呢？", 124)) == ()

    assert env.url_client.call_args_list[0].kwargs["timeout_seconds"] == 60
    # P1-7：当轮已提交 url_body 代读，不得再重复触发 mode="search" 撞 60s 限流。
    env.client.assert_not_called()
    if outcome == "rejected":
        env.url_client.return_value.chat.assert_not_called()
    else:
        request = env.url_client.return_value.chat.call_args_list[0].kwargs
        assert request["system_instruction"] == net.URL_BODY_SYSTEM_INSTRUCTION
        assert URL in request["user_text"]
    assert _rows(core) == [("user", TEXT), ("assistant", "ok")]
    (system, history, prompt), = core.client.call_log
    assert "离线正文" not in system and all("离线正文" not in row["text"] for row in history)
    if outcome == "body":
        assert DELEGATE_READ_UNTRUSTED_NOTE in prompt and "离线正文&lt;节选&gt;" in prompt
        assert DELEGATE_READ_PLACEHOLDER not in prompt
        assert "尚未读取到该链接内容" not in prompt
        assert "未能读取该链接内容" not in prompt
        assert "本轮未提交读取" not in prompt
    else:
        assert DELEGATE_READ_PLACEHOLDER + "（链接 1）" in prompt
        assert "离线正文" not in prompt
