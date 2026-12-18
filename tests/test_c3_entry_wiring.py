"""C3 生产入口代读接线（CLI 与 QQ）：入口级单测。

只验证「生产入口构造的协调器拿到代读请求提供者」这一层：

* 两个入口（CLI ``run_repl`` 与 QQ 网关）**零改动**：构造协调器时不转发 ``delegate_read`` /
  ``delegate_timeout`` 任何新关键字，提供者一律由 ``TurnCoordinator.__init__`` 内的
  ``resolve_delegate_read(core)`` 纯属性解析。
* 关闭态（``mod_host.enabled=False`` / ``media.enabled=False`` / 宿主未暴露
  ``delegate_read_request``）下，解析结果为 ``None``，连 ``media.describe`` 能力探测都不发生、
  没有 ``companion-delegate-read`` 线程、没有 ``memory/media/descriptions.jsonl``、没有代读日志。
* 开启态下协调器解析出的提供者恰好就是 ``mod_host.delegate_read_request``；一轮带已声明
  模态媒体的提交会挂起；超时/后端失败只注入客观占位文本（绝不出现「我看了」类措辞）；
  成功时向 ``memory/media/descriptions.jsonl`` 只增追加一条带「机器生成，非原文」的记录。
* 挂起期间新消息并入同一轮、不拆两轮，且 raw_logs 在挂起开始前已落盘。

离线、tmp_path 隔离、FakeClient/FakeEmbedder/Fake 宿主：零真实网络 / LLM / embedding，
绝不读写仓库根的 ``memory/`` 与 ``data/``。只新增断言，不改动任何既有测试。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from app import cli_chat as cli_chat_module
from app import session as session_module
from app.adapters import qq_gateway as qq_gateway_module
from app.capabilities import MEDIA_DESCRIBE
from app.cli_chat import PURIFY_INSTRUCTION, run_repl
from app.config import MediaCfg, ModHostCfg, load_config
from app.context_builder import ContextBuilder
from app.core import CompanionCore
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.media_descriptions import MACHINE_GENERATED_NOTE, RECORD_FIELDS, SOURCE_KERNEL
from app.memory_pager import MemoryPager
from app.mod_host import TurnInfo
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.session import (
    DELEGATE_READ_PLACEHOLDER, DELEGATE_READ_UNTRUSTED_NOTE, DESCRIPTIONS_FILENAME,
    resolve_delegate_read,
)
from app.store import Store

NOW = 1765121400
WAIT = 5
REF = "media/a.png"
OTHER_REF = "media/b.png"
FORGED_PHRASES = ("我看了", "已读完", "我看完了", "我听完了")


def _clock() -> int:
    return NOW


class _FakeMediaService:
    """Hook-10 (``media.describe``) 替身：记录能力探测与后端调用。"""

    def __init__(self, *, available: bool = True, describe=None) -> None:
        self._available = available
        self._describe = describe if describe is not None else (lambda ref: f"机器描述：{ref}")
        self.probes: list[str] = []
        self.calls: list[str] = []

    def has(self, name: str) -> bool:
        self.probes.append(name)
        return self._available and name == MEDIA_DESCRIBE

    def describe(self, ref: str) -> str:
        self.calls.append(ref)
        return self._describe(ref)


class _FakeHost:
    """宿主替身：可选地暴露 ``delegate_read_request``。"""

    def __init__(self, service: _FakeMediaService, *, with_provider: bool = True, refs=(REF,)) -> None:
        self.media_service = service
        self._refs = tuple(refs)
        self.request_calls: list[TurnInfo] = []
        if with_provider:
            self.delegate_read_request = self._request

    def _request(self, turn: TurnInfo) -> tuple[str, ...]:
        self.request_calls.append(turn)
        return self._refs

    def collect_outbound(self) -> tuple:
        return ()


class _FakeSnapshot:
    is_configured = False


class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed = False

    def send(self, payload: str) -> None:
        self.sent.append(payload)

    def close(self) -> None:
        self.closed = True


def _delegate_thread_count() -> int:
    return sum(thread.name == "companion-delegate-read" for thread in threading.enumerate())


def _rows(core) -> list[tuple[str, str]]:
    return [(row.role, row.text) for row in core.raw_log.read_all()]


def _descriptions_path(core) -> Path:
    return Path(core.config.paths.memory_dir) / "media" / DESCRIPTIONS_FILENAME


def _capture(monkeypatch, module):
    """用「真实协调器 + 记录构造参数」的工厂替换入口模块里的 TurnCoordinator。"""
    real = session_module.TurnCoordinator
    captured: list[tuple[object, dict]] = []

    def factory(*args, **kwargs):
        coordinator = real(*args, **kwargs)
        captured.append((coordinator, dict(kwargs)))
        return coordinator

    monkeypatch.setattr(module, "TurnCoordinator", factory)
    return captured


@pytest.fixture
def build(tmp_path, example_yaml_path):
    stores: list[Store] = []

    def make(
        name: str, *, mod_host_enabled: bool = True, media_enabled: bool = True,
        host: _FakeHost | None = None,
    ):
        root = tmp_path / name
        profiles = root / "profiles"
        profiles.mkdir(parents=True)
        (profiles / "SOUL.md").write_text("静态角色", encoding="utf-8")
        (profiles / "USER.md").write_text("静态档案", encoding="utf-8")
        cfg = load_config(example_yaml_path, repo_root=root)
        cfg = replace(
            cfg,
            models=replace(cfg.models, main_chat_thinking_effort="none"),
            mod_host=ModHostCfg(enabled=mod_host_enabled, gate_enabled=True, inject_enabled=True),
            media=MediaCfg(enabled=media_enabled),
            qq=replace(cfg.qq, debounce_window=0.05),
        )
        raw_log = RawLog(profiles / "raw_logs.jsonl", clock=_clock)
        store = Store(root / "episodic.db", categories=cfg.pager.categories, clock=_clock)
        stores.append(store)
        retriever = Retriever(
            store=store, embedder=FakeEmbedder(8), retrieval_cfg=cfg.retrieval, clock=_clock,
        )
        context_builder = ContextBuilder(
            raw_log=raw_log, store=store, retriever=retriever, memory_dir=profiles,
            timezone_name=cfg.timezone, clock=_clock, media_placeholder=cfg.media.enabled,
        )
        pager = MemoryPager(
            raw_log=raw_log, store=store, embedder=FakeEmbedder(8), client=FakeClient(["[]"]),
            config=cfg, clock=_clock, purify_instruction=PURIFY_INSTRUCTION,
        )
        core = CompanionCore(
            config=cfg, raw_log=raw_log, store=store, retriever=retriever,
            context_builder=context_builder, client=FakeClient(["ok"]), pager=pager,
            purify_client=FakeClient(["[]"]), clock=_clock,
            gate=lambda turn: True, inject=lambda turn: (),
        )
        core.mod_host = host
        core.lifecycle = None
        return core

    yield make
    for store in stores:
        store.close()


def _run_cli(core, captured, drive):
    """经 CLI 生产入口（run_repl）构造协调器，并在首轮输入时驱动一回合。"""
    outputs: list[str] = []

    def input_fn(prompt: str) -> str:
        drive(captured[0][0])
        raise EOFError

    run_repl(core, input_fn=input_fn, output_fn=outputs.append, base_window=0.05)
    return outputs


def _build_gateway(core):
    gateway = qq_gateway_module.QQGateway(
        core, core.config, ws_factory=lambda: None, snapshot_service=_FakeSnapshot(),
    )
    gateway._pending_target = gateway._routing_target = ("private", 1)
    gateway._ws = _FakeWS()
    return gateway


def _run_qq(gateway, drive):
    drive(gateway.coordinator)
    gateway.stop()
    return gateway._ws


def _plain_turn(coordinator, *, text: str = "看图", media=(REF,)):
    coordinator.submit(text, media=list(media) if media else None)
    coordinator.flush()
    coordinator.barrier()


# --------------------------------------------------------------------------- 关闭态


@pytest.mark.parametrize("entry", ["cli", "qq"])
@pytest.mark.parametrize(
    "closed", ["mod_host_off", "media_off", "no_provider"],
)
def test_closed_state_entries_forward_no_delegate_read(build, monkeypatch, caplog, entry, closed):
    """关闭态：入口零新关键字、协调器解析为 None，连能力探测都不发生，无线程、无描述文件。"""
    service = _FakeMediaService()
    host = _FakeHost(service, with_provider=closed != "no_provider")
    core = build(
        f"closed-{entry}-{closed}",
        mod_host_enabled=closed != "mod_host_off",
        media_enabled=closed != "media_off",
        host=host,
    )
    assert resolve_delegate_read(core) is None

    module = cli_chat_module if entry == "cli" else qq_gateway_module
    captured = _capture(monkeypatch, module)
    with caplog.at_level(logging.DEBUG):
        if entry == "cli":
            _run_cli(core, captured, _plain_turn)
        else:
            _run_qq(_build_gateway(core), _plain_turn)

    assert len(captured) == 1
    coordinator, kwargs = captured[0]
    # 构造调用逐字节不变：入口不转发任何新关键字。
    assert "delegate_read" not in kwargs
    assert "delegate_timeout" not in kwargs
    # 协调器内的纯属性解析在关闭态必须得到 None。
    assert coordinator._delegate_read is None
    assert not [record for record in caplog.records if "delegate" in record.getMessage().lower()]
    # 关闭态连探测与请求都不允许发生。
    assert service.probes == []
    assert service.calls == []
    assert host.request_calls == []
    assert _delegate_thread_count() == 0
    assert not _descriptions_path(core).exists()

    assert _rows(core) == [("user", "看图"), ("assistant", "ok")]
    _system, _history, user_text = core.client.call_log[-1]
    assert DELEGATE_READ_PLACEHOLDER not in user_text
    assert DELEGATE_READ_UNTRUSTED_NOTE not in user_text


# --------------------------------------------------------------------------- 开启态接线


@pytest.mark.parametrize("entry", ["cli", "qq"])
def test_open_state_entries_resolve_the_host_provider_in_the_coordinator(build, monkeypatch, entry):
    """开启态：入口零关键字，协调器自己解析出的提供者恰好就是 mod_host.delegate_read_request。"""
    service = _FakeMediaService()
    host = _FakeHost(service)
    core = build(f"wired-{entry}", host=host)
    provider = resolve_delegate_read(core)
    assert provider == host.delegate_read_request

    module = cli_chat_module if entry == "cli" else qq_gateway_module
    captured = _capture(monkeypatch, module)
    if entry == "cli":
        _run_cli(core, captured, _plain_turn)
    else:
        _run_qq(_build_gateway(core), _plain_turn)

    coordinator, kwargs = captured[0]
    # 入口依旧不转发任何新关键字（零改动）。
    assert "delegate_read" not in kwargs
    # 入口不收紧也不放宽挂起上限：一律走模块常量。
    assert "delegate_timeout" not in kwargs
    assert coordinator._delegate_read == host.delegate_read_request
    # 真实一轮里被调用的正是宿主方法本身。
    assert len(host.request_calls) == 1
    assert host.request_calls[0].text == "看图"
    assert service.probes == [MEDIA_DESCRIBE]


# --------------------------------------------------------------------------- 开启态主链路


def test_cli_open_state_appends_one_machine_generated_description(build, monkeypatch):
    core = build("cli-success", host=_FakeHost(_FakeMediaService(describe=lambda ref: "  图片里是一只猫  ")))
    captured = _capture(monkeypatch, cli_chat_module)
    _run_cli(core, captured, _plain_turn)

    path = _descriptions_path(core)
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1, "只增追加一条记录"
    record = lines[0]
    assert tuple(record) == RECORD_FIELDS
    assert record["ref"] == REF
    assert record["source"] == SOURCE_KERNEL
    assert MACHINE_GENERATED_NOTE in record["note"]
    assert record["text"] == "图片里是一只猫"
    # 短描述绝不当成用户事实写进 raw_logs。
    assert all("图片里是一只猫" not in text for _role, text in _rows(core))

    system_instruction, history, user_text = core.client.call_log[-1]
    assert DELEGATE_READ_UNTRUSTED_NOTE in user_text
    assert "机器生成，非原文" in user_text
    assert DELEGATE_READ_UNTRUSTED_NOTE not in system_instruction
    assert all(DELEGATE_READ_UNTRUSTED_NOTE not in row["text"] for row in history)
    for forged in FORGED_PHRASES:
        assert forged not in user_text


def test_cli_open_state_timeout_degrades_to_objective_placeholder(build, monkeypatch):
    """超时降级：只注入客观占位文本，绝不编造「我看了」，也不落任何短描述。"""
    monkeypatch.setattr(session_module, "DELEGATE_READ_TIMEOUT_SECONDS", 0.3)
    started = threading.Event()
    release = threading.Event()

    def never_finishes(ref: str) -> str:
        started.set()
        release.wait(WAIT)
        return "迟到的描述"

    host = _FakeHost(_FakeMediaService(describe=never_finishes))
    core = build("cli-timeout", host=host)
    captured = _capture(monkeypatch, cli_chat_module)

    def drive(coordinator):
        coordinator.submit("看这个", media=[REF])
        coordinator.flush()
        assert started.wait(WAIT), "代读挂起未开始"
        coordinator.barrier()

    try:
        _run_cli(core, captured, drive)
    finally:
        release.set()

    _system, _history, user_text = core.client.call_log[-1]
    assert DELEGATE_READ_PLACEHOLDER in user_text
    for forged in FORGED_PHRASES:
        assert forged not in user_text
    assert not _descriptions_path(core).exists()
    assert _rows(core) == [("user", "看这个"), ("assistant", "ok")]


def test_cli_open_state_backend_failure_degrades_to_the_same_placeholder(build, monkeypatch):
    def boom(ref: str) -> str:
        raise RuntimeError("backend exploded")

    service = _FakeMediaService(describe=boom)
    core = build("cli-failure", host=_FakeHost(service))
    captured = _capture(monkeypatch, cli_chat_module)
    _run_cli(core, captured, _plain_turn)

    assert service.calls == [REF]
    _system, _history, user_text = core.client.call_log[-1]
    assert DELEGATE_READ_PLACEHOLDER in user_text
    for forged in FORGED_PHRASES:
        assert forged not in user_text
    assert not _descriptions_path(core).exists()


def test_cli_open_state_merges_new_messages_and_logs_before_suspension(build, monkeypatch):
    """挂起期间：新消息并入同一轮、不拆两轮；挂起开始前本批已在 raw_logs 落盘。"""
    started = threading.Event()
    release = threading.Event()

    def blocking_describe(ref: str) -> str:
        started.set()
        release.wait(WAIT)
        return "机器描述"

    core = build("cli-merge", host=_FakeHost(_FakeMediaService(describe=blocking_describe)))
    captured = _capture(monkeypatch, cli_chat_module)

    def drive(coordinator):
        coordinator.submit("第一条", media=[REF])
        coordinator.flush()
        assert started.wait(WAIT), "代读挂起未开始"
        # 挂起开始前，本批消息必须已经落盘，且没有任何伪造行。
        assert _rows(core) == [("user", "第一条")]
        coordinator.submit("第二条", media=[OTHER_REF])
        time.sleep(0.1)
        assert core.client.calls == 0, "挂起期间不得发起任何模型调用"
        assert _rows(core) == [("user", "第一条"), ("user", "第二条")]
        release.set()
        coordinator.barrier()

    try:
        _run_cli(core, captured, drive)
    finally:
        release.set()

    assert _rows(core) == [("user", "第一条"), ("user", "第二条"), ("assistant", "ok")]
    assert core.client.calls == 1, "不得拆成两轮"
    assert core.client.call_log[-1][2].count(DELEGATE_READ_UNTRUSTED_NOTE) == 1


def test_qq_open_state_produces_a_short_description(build, monkeypatch):
    """QQ 生产入口：同一轮代读成功，短描述只增落盘，回复照常送达协议侧。"""
    service = _FakeMediaService(describe=lambda ref: "图片里是一张车票")
    host = _FakeHost(service)
    core = build("qq-success", host=host)
    captured = _capture(monkeypatch, qq_gateway_module)
    gateway = _build_gateway(core)
    assert len(captured) == 1
    assert "delegate_read" not in captured[0][1]
    assert "delegate_timeout" not in captured[0][1]
    assert captured[0][0]._delegate_read == host.delegate_read_request

    ws = _run_qq(gateway, _plain_turn)

    path = _descriptions_path(core)
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    assert lines[0]["ref"] == REF
    assert lines[0]["source"] == SOURCE_KERNEL
    assert MACHINE_GENERATED_NOTE in lines[0]["note"]
    assert lines[0]["text"] == "图片里是一张车票"
    assert len(host.request_calls) == 1
    assert _rows(core) == [("user", "看图"), ("assistant", "ok")]
    assert any("ok" in payload for payload in ws.sent)
    _system, _history, user_text = core.client.call_log[-1]
    assert DELEGATE_READ_UNTRUSTED_NOTE in user_text
    assert "图片里是一张车票" not in "".join(text for _role, text in _rows(core))
