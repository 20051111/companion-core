"""BYOK 离线探针：只替换 SDK、向量与计时边界，走真实装配和结果解析。"""

import json
import logging
import sys
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from app import cli_chat, config as app_config, llm, memory_pager, mod_host, session_digest
from app.embedder import FakeEmbedder
from app.reembed import reembed_from_config
from mods import night_digest
from mods.night_digest import cards, digest


_MAIN = ("fake-main", "https://main.invalid/v1", "main-model")
_GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
_GLM = {
    "api_keys": {"glm": "fake-glm"},
    "endpoints": {"glm": "https://glm.invalid/v1"},
    "models": {"fast_worker_a": "legacy-model"},
}
_TOPICS = {
    "type": "object", "required": ["topics"],
    "properties": {"topics": {"type": "array", "items": {"type": "string"}}},
}


@pytest.fixture
def sdk(monkeypatch):
    calls, replies = [], deque()

    def factory(*, api_key, base_url):
        def create(**body):
            calls.append((api_key, base_url, body))
            message = SimpleNamespace(content=replies.popleft())
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=factory))
    forbidden = Mock(side_effect=AssertionError("BYOK 不应启动 agy 子进程"))
    monkeypatch.setattr(llm.AgyCliClient, "chat", forbidden)
    monkeypatch.setattr(llm.subprocess, "run", forbidden)
    yield SimpleNamespace(calls=calls, replies=replies)
    forbidden.assert_not_called()


@pytest.fixture
def make_core(tmp_path, example_yaml_path, monkeypatch, sdk):
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "SOUL.md").write_text("离线助手", encoding="utf-8")
    (memory / "USER.md").write_text("测试用户", encoding="utf-8")
    monkeypatch.delenv("COMPANION_SESSION_DIGEST", raising=False)
    monkeypatch.setattr(memory_pager.TokenEstimator, "__call__", lambda self, text: len(text))
    # 同步调用真实摘要客户端，不启动超时线程。
    monkeypatch.setattr(
        session_digest, "_chat_with_timeout", lambda client, *, timeout, **kw: client.chat(**kw),
    )
    cores = []

    def build(*, embedder=None, **overrides):
        cfg = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
        cfg["paths"] = {"memory_dir": str(memory), "db_path": str(tmp_path / "episodic.db")}
        cfg["api_keys"]["gemini"], cfg["endpoints"]["gemini"], cfg["models"]["main_chat"] = _MAIN
        cfg["models"].update(main_chat_protocol="openai", main_chat_thinking_effort="high",
                             main_chat_adaptive_thinking=False, disable_thinking_kwargs=False)
        cfg["purify_backend"].update(kind="openai", workdir=str(tmp_path / "agy"), max_attempts=1)
        cfg["mod_host"].update(enabled=True, config_dir=str(tmp_path / "config" / "mods"),
                               data_dir=str(tmp_path / "modsdata"))
        cfg["async_worker"]["mod_jobs_enabled"] = True
        cfg["mod_backend"]["kind"] = "openai"
        cfg.pop("background_api")  # 旧配置没有该节，也必须能装配。
        for section, values in overrides.items():
            cfg.setdefault(section, {}).update(values)
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
        core = cli_chat.build_core(config_path=path, embedder=embedder or FakeEmbedder())
        cores.append(core)
        return core

    yield build
    for core in cores:
        if core.store.closed:
            continue
        core.mod_host.close()
        core.store.close()


def _purify_summarize_and_extract_topics(core, sdk, expected):
    sdk.replies.append(json.dumps([{
        "channel": "event", "category": "fact", "importance": 3, "fact": "用户计划周末爬山。",
    }]))
    first_reply = core.raw_log.read_all()[1]
    assert core.pager.evict_up_to(first_reply.msg_id).reason == "ok"
    assert core.store.count() == 1

    summary = "用户计划周末爬山，正在准备装备。"
    sdk.replies.append(json.dumps({"digest": summary}))
    assert session_digest.run_session_digest(core) == "ok"
    path = Path(core.config.paths.memory_dir) / session_digest.SUMMARIES_FILENAME
    record, = session_digest.load_summaries(path)
    assert (record["text"], record["model"]) == (summary, expected[2])

    host = core.mod_host
    static = host.background_client("topics", json_schema=_TOPICS, result_key="topics", tail="只提取主题")
    assert isinstance(static, llm.OpenAICompatClient)
    sdk.replies.append(json.dumps({"topics": ["爬山"]}))
    raw = static.chat(system_instruction="归纳主题", history=[], user_text=summary)
    assert json.loads(raw) == ["爬山"]


def _exercise_workers(core, sdk, expected):
    start = len(sdk.calls)
    _purify_summarize_and_extract_topics(core, sdk, expected)
    host = core.mod_host
    dynamic = host.background_task_client(
        "night_digest", json_schema=cards.build_task_card(()), result_key=cards.RESULT_KEY,
    )
    assert isinstance(dynamic, llm.OpenAICompatClient)
    impression = "双方讨论了周末爬山的安排。用户已经准备好登山鞋。"
    sdk.replies.append(json.dumps({"result": {"impression": impression}}))
    group = digest.run_group(dynamic, new=host.active_window(), old_impression="", cards=())
    assert group is not None and group.impression == impression

    _assert_worker_requests(sdk.calls[start:], expected)


def _assert_worker_requests(calls, expected):
    assert len(calls) == 4
    for key, endpoint, body in calls:
        assert (key, endpoint, body["model"]) == expected
        assert body["reasoning_effort"] == "none"
        assert body["extra_body"]["thinking"] == {"type": "disabled"}
    purify, recent, topics, night = (body["messages"] for _, _, body in calls)
    assert "周末爬山" in purify[-1]["content"]
    assert "digest" in recent[0]["content"]
    assert "topics" in topics[0]["content"] and "只提取主题" in topics[-1]["content"]
    assert "登山鞋" in night[-1]["content"]


@pytest.mark.parametrize(("overrides", "expected"), [
    pytest.param(
        {"models": {"main_chat_protocol": "google"}, "endpoints": {"gemini": ""}},
        (_MAIN[0], _GEMINI_URL, _MAIN[2]), id="single-gemini-key",
    ),
    pytest.param({}, _MAIN, id="inherit-openai-main"),
    pytest.param(_GLM, ("fake-glm", "https://glm.invalid/v1", "legacy-model"), id="legacy-glm"),
    pytest.param(
        {**_GLM, "background_api": {
            "api_key": "fake-worker", "endpoint": "https://worker.invalid/v1", "model": "worker-model",
        }},
        ("fake-worker", "https://worker.invalid/v1", "worker-model"), id="explicit-over-glm",
    ),
    pytest.param(
        {"background_api": {"model": "worker-model"}},
        (_MAIN[0], _MAIN[1], "worker-model"), id="inherit-missing-fields",
    ),
])
def test_byok_worker_requests(make_core, sdk, overrides, expected):
    core = make_core(**overrides)
    question = "我打算周末爬山。"
    if core.config.models.main_chat_protocol == "openai":
        sdk.replies.append("<bubble>准备好装备了吗？</bubble>")
        assert core.handle_turn(question) == ["准备好装备了吗？"]
        key, endpoint, body = sdk.calls[0]
        assert (key, endpoint, body["model"]) == _MAIN
        assert body["reasoning_effort"] == "high"
    else:
        # 原生 Google 主对话不调用 SDK；只验证单 Key 下后台的官方兼容通道。
        core.raw_log.append("user", question)
        core.raw_log.append("assistant", "准备好装备了吗？")
    for text in ("登山鞋已经准备好了。", "还要带水。"):
        core.raw_log.append("user", text)
        core.raw_log.append("assistant", "好。")
    _exercise_workers(core, sdk, expected)


def test_byok_turn_through_night_digest_and_reembed(make_core, sdk, tmp_path, monkeypatch):
    core = make_core()
    assert core.config.purify_backend.kind == core.config.mod_backend.kind == "openai"
    sdk.replies.append("<bubble>准备好装备了吗？</bubble>")
    assert core.handle_turn("我打算周末爬山。") == ["准备好装备了吗？"]
    (key, endpoint, body), = sdk.calls
    assert (key, endpoint, body["model"]) == _MAIN
    assert body["reasoning_effort"] == "high"

    # 换页后保留双边对话，供摘要与夜间反刍读取。
    core.raw_log.append("user", "登山鞋已经准备好了。我还打算带上足够的饮用水和一些干粮。")
    core.raw_log.append("assistant", "记得出发前再确认一下天气。")
    core.raw_log.append("user", "我会提前看天气预报。")
    core.raw_log.append("assistant", "祝你一路顺利。")
    _purify_summarize_and_extract_topics(core, sdk, _MAIN)
    fact, = core.store.active_memories()
    assert "周末爬山" in fact.fact_text

    # 同步执行队列内的真实反刍逻辑，不启动定时器或后台线程。
    host = core.mod_host
    monkeypatch.setattr(night_digest, "_view", host)
    monkeypatch.setattr(night_digest, "_peer", None)
    monkeypatch.setattr(night_digest, "_factory", lambda **kw: host.background_task_client("night_digest", **kw))
    monkeypatch.setattr(cards, "_cards", {})
    runtime = night_digest._Runtime(
        night_digest.Params(), night_digest.DigestState(), tmp_path / "modsdata" / "night_digest",
    )
    impression = "双方讨论了周末爬山的安排。用户已经准备好登山鞋。"
    sdk.replies.append(json.dumps({"result": {"impression": impression}}))
    assert runtime.run_digest(trigger="manual")
    state = night_digest.load_state(runtime.state_path)
    assert state.impression == impression
    assert state.cursor == core.raw_log.read_all()[-1].msg_id
    assert night_digest.load_history(runtime.history_path)[-1]["summary"] == impression
    _assert_worker_requests(sdk.calls[1:], _MAIN)

    core.mod_host.close()
    core.store.close()
    query = "周末有什么计划？"
    new = FakeEmbedder(3, vectors={query: [1, 0, 0], fact.fact_text: [1, 0, 0]})
    assert fact.embedding.size != new.dim
    assert reembed_from_config(tmp_path / "config.yaml", embedder=new) == 1
    restored = make_core(embedder=new)
    assert restored.store.get_state("embedding_model") == restored.config.models.embedding
    assert restored.store.get_state("embedding_dim") == str(new.dim)
    hit, = restored.retriever.search(query)
    assert hit.memory.id == fact.id and hit.memory.embedding.size == new.dim
    assert not sdk.replies and len(sdk.calls) == 5


def test_inherited_openai_keeps_mod_clients_disabled(make_core, sdk, caplog, monkeypatch):
    monkeypatch.setattr(mod_host, "_last_bg_warning", {})
    core = make_core(mod_backend={"kind": ""})
    assert core.config.purify_backend.kind == "openai"
    host = core.mod_host
    with caplog.at_level(logging.WARNING, logger=mod_host.__name__):
        assert host.background_client("topics", json_schema=_TOPICS, result_key="topics") is None
        assert host.background_task_client("topics", json_schema=_TOPICS, result_key="topics") is None
    assert any("background client unavailable" in msg and "backend" in msg for msg in caplog.messages)
    assert not sdk.calls


# --- 库模式装配：工作区（配置 + 可写数据）与安装包内只读 Mod 源码分离 ---

_PROBE_SOURCE = '''"""Library-mode probe mod: records the injected view handle and answers one hook."""

VIEW = None


def bind_view(view):
    global VIEW
    VIEW = view


def on_process_start():
    return "probe-mod-ready"
'''


@pytest.fixture
def isolated_mod_modules():
    """Isolate the ``mods`` import cache so another mods_root can be pinned for one test."""
    saved = {name: module for name, module in sys.modules.items()
             if name == "mods" or name.startswith("mods.")}
    for name in saved:
        del sys.modules[name]
    try:
        yield
    finally:
        for name in [name for name in sys.modules if name == "mods" or name.startswith("mods.")]:
            del sys.modules[name]
        sys.modules.update(saved)


def _library_workspace(tmp_path, example_yaml_path):
    """A client workspace: config + memory + declarations, with no mod source of its own."""
    workspace = tmp_path / "workspace"
    (workspace / "memory").mkdir(parents=True)
    (workspace / "memory" / "SOUL.md").write_text("离线助手", encoding="utf-8")
    (workspace / "memory" / "USER.md").write_text("测试用户", encoding="utf-8")
    (workspace / "data").mkdir()
    declarations = workspace / "config" / "mods"
    declarations.mkdir(parents=True)
    (declarations / "probe_mod.yaml").write_text(
        "enabled: true\nmodule: mods.probe_mod\n", encoding="utf-8")
    cfg = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
    cfg["paths"] = {"memory_dir": "memory", "db_path": "data/episodic.db"}
    cfg["api_keys"]["gemini"], cfg["endpoints"]["gemini"], cfg["models"]["main_chat"] = _MAIN
    cfg["models"].update(main_chat_protocol="openai", main_chat_thinking_effort="none")
    cfg["purify_backend"].update(kind="openai", workdir="agy", max_attempts=1)
    cfg["mod_host"].update(enabled=True, config_dir="config/mods", data_dir="modsdata")
    cfg["mod_backend"]["kind"] = "openai"
    cfg.pop("background_api", None)
    path = workspace / "config.yaml"
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    return workspace, path


def _tree(root):
    return sorted(str(item.relative_to(root)) for item in root.rglob("*"))


def test_library_mode_assembly_with_explicit_mods_root(
    tmp_path, example_yaml_path, sdk, isolated_mod_modules, monkeypatch,
):
    workspace, config_path = _library_workspace(tmp_path, example_yaml_path)
    install = tmp_path / "site-packages"
    source = install / "mods" / "probe_mod" / "__init__.py"
    source.parent.mkdir(parents=True)
    source.write_text(_PROBE_SOURCE, encoding="utf-8")
    before = _tree(install)

    def forbidden(*args, **kwargs):
        raise AssertionError("显式装配不得依赖 find_repo_root")

    monkeypatch.setattr(cli_chat, "find_repo_root", forbidden)
    monkeypatch.setattr(app_config, "find_repo_root", forbidden)

    core = cli_chat.build_core(
        config_path=config_path, embedder=FakeEmbedder(), mods_root=install / "mods",
    )
    try:
        host = core.mod_host
        assert "probe_mod" in host.mods()
        module = sys.modules["mods.probe_mod"]
        assert Path(module.__file__).resolve() == source.resolve()
        assert module.VIEW is not None
        assert host.call_hook("on_process_start") == ("probe-mod-ready",)

        # 配置与可写数据仍然归属工作区，安装目录保持只读。
        assert Path(core.config.paths.memory_dir).resolve() == (workspace / "memory").resolve()
        assert Path(core.config.paths.db_path).resolve() == (workspace / "data" / "episodic.db").resolve()
        assert host.mod_config_path("probe_mod").resolve() == (
            workspace / "config" / "mods" / "probe_mod.yaml").resolve()
        assert host.mod_data_dir("probe_mod").resolve() == (
            workspace / "modsdata" / "probe_mod").resolve()
        assert host.write_mod_file("probe_mod", "note.md", "工作区可写") is True
        assert (workspace / "modsdata" / "probe_mod" / "note.md").read_text(encoding="utf-8") == "工作区可写"
        assert _tree(install) == before
        assert not sdk.calls
    finally:
        core.mod_host.close()
        core.store.close()


def test_default_assembly_keeps_mods_under_repo_root(
    tmp_path, example_yaml_path, sdk, isolated_mod_modules,
):
    workspace, config_path = _library_workspace(tmp_path, example_yaml_path)
    source = workspace / "mods" / "probe_mod" / "__init__.py"
    source.parent.mkdir(parents=True)
    source.write_text(_PROBE_SOURCE, encoding="utf-8")

    core = cli_chat.build_core(config_path=config_path, embedder=FakeEmbedder())
    try:
        assert "probe_mod" in core.mod_host.mods()
        assert Path(sys.modules["mods.probe_mod"].__file__).resolve() == source.resolve()
        assert core.mod_host.call_hook("on_process_start") == ("probe-mod-ready",)
        assert not sdk.calls
    finally:
        core.mod_host.close()
        core.store.close()
