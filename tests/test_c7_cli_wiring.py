"""C7 提纯 v8 契约在 CLI 生产入口的装配接线（离线、纯 Fake）。

只验证「app/cli_chat.py 的提纯客户端与 MemoryPager 装配处统一用 app.purify_v8.v8_enabled(cfg)
判断」这一层：

* 关闭态（无 ``c7_enabled`` 字段 / ``c7_enabled=False``）与 OpenAI 提纯通道保持原参数、
  原文本、原调用方式：agy 客户端不转发 ``json_schema`` 关键字，tail 与指令都是 v7 对象。
* 开启态（``c7_enabled=True`` 且 ``purify_backend.kind == "agy_cli"``）才把已有的
  ``PURIFY_V8_JSON_SCHEMA`` / ``PURIFY_V8_AGY_TAIL`` / ``PURIFY_V8_INSTRUCTION`` 接进去。
* 快照元数据的 ``purify_instruction_sha`` 必须与实际使用的指令一致。

零真实网络 / LLM / embedding：所有依赖都被替换为记录型 Fake，不触碰真实 ``memory/`` 与
``data/``，凭据哨兵一律运行期拼接。
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from app import cli_chat, prompts
from app import purify_v8 as v8

API_KEY = "sk-" + "abcdefghijklmnopqrstuvwxyz0123"  # 运行期拼接的假凭据哨兵
LEGACY_PURIFY_KWARGS = {
    "command", "model", "effort", "workdir", "timeout_seconds", "print_timeout", "tail",
}
OPENAI_PURIFY_KWARGS = {"api_key", "model", "base_url", "provider", "disable_thinking_kwargs"}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _cfg(tmp_path, *, kind: str = "agy_cli", c7: bool | None = None) -> SimpleNamespace:
    cfg = SimpleNamespace(
        purify_backend=SimpleNamespace(
            kind=kind, command="agy", workdir=str(tmp_path / "agy"),
            timeout_seconds=30, print_timeout="5m",
        ),
        models=SimpleNamespace(
            main_chat="main", main_chat_protocol="openai", fast_worker_a="worker-a",
            fast_worker_a_effort="medium", fast_worker_b="worker-b", embedding="fake-embedder",
            disable_thinking_kwargs=True, main_chat_web_search=False,
            main_chat_web_search_form="", main_chat_thinking_effort="none",
        ),
        api_keys=SimpleNamespace(gemini=API_KEY, glm=API_KEY),
        endpoints=SimpleNamespace(gemini="https://example.invalid", glm="https://example.invalid"),
        paths=SimpleNamespace(
            memory_dir=str(tmp_path / "memory"), db_path=str(tmp_path / "data" / "episodic.db"),
        ),
        media=SimpleNamespace(enabled=False),
        mod_host=SimpleNamespace(backend="", enabled=False, gate_enabled=False, inject_enabled=False),
        pager=SimpleNamespace(categories=("fact", "principle", "lesson")),
        logging=SimpleNamespace(reasoning_debug=False, turn_diagnostics=False),
        retrieval=SimpleNamespace(
            sim_threshold=0.5, top_k_recent=3, top_k_far=3, anchor_threshold=0.5,
            recall_anchor_sim_threshold=0.5, recall_anchor_top_k=2,
        ),
        window=SimpleNamespace(hard_limit_tokens=35000, evict_target_tokens=15000),
        qq=SimpleNamespace(enabled=False),
        timezone="Asia/Shanghai",
    )
    if c7 is not None:
        cfg.c7_enabled = c7
    return cfg


class _Fake:
    """记录构造参数的无副作用替身。"""

    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs

    def close(self) -> None:
        pass

    def capabilities(self) -> frozenset:
        return frozenset()


class _FakeModHost(_Fake):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.backend_registry: dict = {}
        self.media_service = None
        self.declared: frozenset | None = None

    def set_capabilities(self, caps) -> None:
        self.declared = caps


def _assemble(monkeypatch, tmp_path, cfg) -> dict:
    """跑一遍 build_core 装配，返回各依赖收到的构造参数。"""
    captured: dict[str, SimpleNamespace] = {}

    def capture(name):
        def factory(*args, **kwargs):
            captured[name] = SimpleNamespace(args=args, kwargs=kwargs)
            return _Fake(*args, **kwargs)

        return factory

    monkeypatch.setattr(cli_chat, "load_config", lambda _path: cfg)
    monkeypatch.setattr(cli_chat, "ModHost", _FakeModHost)
    monkeypatch.setattr(cli_chat, "_default_client_factory", lambda *a, **k: _Fake())
    monkeypatch.setattr(cli_chat, "build_fallback_client", lambda _cfg: _Fake())
    for name, key in (
        ("AgyCliClient", "agy"), ("OpenAICompatClient", "openai"),
        ("build_background_openai_client", "openai_v8"), ("RawLog", "raw_log"),
        ("Store", "store"), ("Retriever", "retriever"), ("ContextBuilder", "context_builder"),
        ("MemoryPager", "pager"), ("CompanionCore", "core"),
    ):
        monkeypatch.setattr(cli_chat, name, capture(key))

    cli_chat.build_core(config_path=tmp_path / "config.yaml", embedder=_Fake())
    return captured


def _snapshot_sha(tmp_path, cfg) -> str:
    core = SimpleNamespace(config=cfg, store=SimpleNamespace(get_active_cursor=lambda: 0))
    service = cli_chat.build_snapshot_service(core, tmp_path)
    return service._metadata().purify_instruction_sha


def test_cli_uses_the_shared_v8_predicate():
    assert cli_chat.v8_enabled is v8.v8_enabled
    assert cli_chat.PURIFY_INSTRUCTION is prompts.PURIFY_INSTRUCTION
    assert cli_chat.PURIFY_V8_INSTRUCTION is prompts.PURIFY_V8_INSTRUCTION
    assert cli_chat.PURIFY_V8_AGY_TAIL is prompts.PURIFY_V8_AGY_TAIL
    assert cli_chat.PURIFY_V8_JSON_SCHEMA is prompts.PURIFY_V8_JSON_SCHEMA


@pytest.mark.parametrize("c7", [None, False])
def test_closed_agy_backend_keeps_legacy_purify_wiring(monkeypatch, tmp_path, c7):
    cfg = _cfg(tmp_path, kind="agy_cli", c7=c7)
    captured = _assemble(monkeypatch, tmp_path, cfg)

    assert v8.v8_enabled(cfg) is False
    agy = captured["agy"].kwargs
    assert set(agy) == LEGACY_PURIFY_KWARGS
    assert "json_schema" not in agy
    assert agy["tail"] is prompts.PURIFY_AGY_TAIL
    assert "openai" not in captured
    pager = captured["pager"].kwargs
    assert pager["purify_instruction"] is prompts.PURIFY_INSTRUCTION
    assert pager["client"] is not None and pager["config"] is cfg
    assert _snapshot_sha(tmp_path, cfg) == _sha(prompts.PURIFY_INSTRUCTION)


def test_v8_enabled_agy_backend_wires_v8_contract(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path, kind="agy_cli", c7=True)
    captured = _assemble(monkeypatch, tmp_path, cfg)

    assert v8.v8_enabled(cfg) is True
    agy = captured["agy"].kwargs
    assert set(agy) == LEGACY_PURIFY_KWARGS | {"json_schema"}
    assert agy["json_schema"] is prompts.PURIFY_V8_JSON_SCHEMA
    assert agy["tail"] is prompts.PURIFY_V8_AGY_TAIL
    assert agy["tail"] is not prompts.PURIFY_AGY_TAIL
    assert "openai" not in captured
    pager = captured["pager"].kwargs
    assert pager["purify_instruction"] is prompts.PURIFY_V8_INSTRUCTION
    # 指令摘要必须与实际使用的指令一致。
    assert _snapshot_sha(tmp_path, cfg) == _sha(prompts.PURIFY_V8_INSTRUCTION)
    assert _snapshot_sha(tmp_path, cfg) != _sha(prompts.PURIFY_INSTRUCTION)


def test_openai_purify_backend_wires_the_v8_contract(monkeypatch, tmp_path):
    """API 通道与 agy 等价：同一份 v8 契约（提示词 Schema 去掉 oneOf）+ 结果槽校验。"""
    cfg = _cfg(tmp_path, kind="openai", c7=True)
    captured = _assemble(monkeypatch, tmp_path, cfg)

    assert v8.v8_enabled(cfg) is True
    assert "agy" not in captured and "openai" not in captured
    kwargs = captured["openai_v8"].kwargs
    assert kwargs["json_schema"] == prompts.purify_v8_api_schema()
    assert kwargs["tail"] is prompts.PURIFY_V8_AGY_TAIL
    assert kwargs["result_key"] == "facts"
    pager = captured["pager"].kwargs
    assert pager["purify_instruction"] is prompts.PURIFY_V8_INSTRUCTION
    assert _snapshot_sha(tmp_path, cfg) == _sha(prompts.PURIFY_V8_INSTRUCTION)


@pytest.mark.parametrize("c7", [None, False])
def test_closed_openai_backend_keeps_legacy_purify_wiring(monkeypatch, tmp_path, c7):
    cfg = _cfg(tmp_path, kind="openai", c7=c7)
    captured = _assemble(monkeypatch, tmp_path, cfg)

    assert v8.v8_enabled(cfg) is False
    assert "agy" not in captured and "openai_v8" not in captured
    openai = captured["openai"].kwargs
    assert set(openai) == OPENAI_PURIFY_KWARGS
    assert openai["api_key"] == API_KEY and openai["provider"] == "glm"
    pager = captured["pager"].kwargs
    assert pager["purify_instruction"] is prompts.PURIFY_INSTRUCTION
    assert _snapshot_sha(tmp_path, cfg) == _sha(prompts.PURIFY_INSTRUCTION)


def test_purify_v8_api_schema_passes_the_strict_validator():
    """API 通道的提示词 Schema 必须被严格子集校验器接受，并保留 route 枚举。"""
    from app.agy_schema import validate_agy_schema

    schema = prompts.purify_v8_api_schema()
    validate_agy_schema(schema)
    route = schema["properties"]["facts"]["items"]["properties"]["route"]
    assert route["enum"] == ["hard_fact", "profile", "episode"]
    assert "oneOf" not in schema["properties"]["facts"]["items"]
