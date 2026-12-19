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

from app import cli_chat, llm, memory_pager, mod_host, session_digest
from app.embedder import FakeEmbedder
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

    def build(**overrides):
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
        core = cli_chat.build_core(config_path=path, embedder=FakeEmbedder())
        cores.append(core)
        return core

    yield build
    for core in cores:
        core.mod_host.close()
        core.store.close()


def _exercise_workers(core, sdk, expected):
    start = len(sdk.calls)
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

    dynamic = host.background_task_client(
        "night_digest", json_schema=cards.build_task_card(()), result_key=cards.RESULT_KEY,
    )
    assert isinstance(dynamic, llm.OpenAICompatClient)
    impression = "双方讨论了周末爬山的安排。用户已经准备好登山鞋。"
    sdk.replies.append(json.dumps({"result": {"impression": impression}}))
    group = digest.run_group(dynamic, new=host.active_window(), old_impression="", cards=())
    assert group is not None and group.impression == impression

    calls = sdk.calls[start:]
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
