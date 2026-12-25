"""M10 `link_reader` 宿主挂钩级验收单测（离线句柄 + ``tmp_path``）。

口径：

- 只通过 ``mods/link_reader/__init__.py`` 暴露的**宿主挂钩**驱动本 Mod（``bind_net_explorer`` /
  ``bind_rules`` / ``bind_commands`` / ``on_process_start`` / ``on_turn_start`` / ``on_rule_hits`` /
  ``dynamic_blocks`` / ``exposed_state``），除 CC-11 窗口集成测试使用真实内存规则总线外，宿主侧均用 Fake 句柄；
- 源码复制到 ``tmp_path`` 下的独立沙箱包后再 import，因此 ``find_repo_root`` 落在 ``tmp_path``，
  运行态与缓存只写 ``<tmp_path>/modsdata/link_reader/``；**零真实网络 / 零 LLM / 零 embedding**，
  绝不读写真实 ``memory/`` · ``data/`` · ``modsdata/``；
- 重点覆盖：仅当轮 URL 触发且无后台预取、即时就绪也只给当轮占位、后续追问窗口命中才注入摘录、
  注入为含不可信声明的纯文本块（无尖括号标签）、不进静态头且不沉淀进后续轮次、每轮只取首条、
  超长 URL 坦诚拒绝、限流与挂起上限、缓存落位与 ``snapshot_exclude``、未激活态零行为零 IO 零日志、
  钩子异常隔离与脱敏 WARNING、``/link`` 各子命令、``exposed_state`` 纯 JSON。
"""
from __future__ import annotations

import importlib
import json
import logging
import re
import sys
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace

import pytest
import yaml

from app.mod_rule_state import ModRuleState

PKG = "link_reader_sandbox"
MOD = "link_reader"
NOW = 1_800_000_000


# --------------------------------------------------------------------------- 测试替身


class FakeFuture:
    """假 Future：``done()`` / ``result()`` 可脚本化，并统计 ``result()`` 调用次数。"""

    def __init__(self, result=None, *, done=True, result_error=None) -> None:
        self._result = result
        self._done = done
        self._result_error = result_error
        self.result_calls = 0

    def set_done(self, value: bool = True) -> None:
        self._done = value

    def done(self) -> bool:
        return self._done

    def result(self):
        self.result_calls += 1
        if self._result_error is not None:
            raise self._result_error
        return self._result


class FakeExplorer:
    """假只读探索句柄（CC-08）：记录每次提交，按队列返回假 Future。"""

    def __init__(self, futures=(), *, raises=None) -> None:
        self._futures = list(futures)
        self._raises = raises
        self.calls: list[dict] = []

    def __call__(self, query, *, max_results=None, timeout=None):
        self.calls.append({"query": query, "max_results": max_results, "timeout": timeout})
        if self._raises is not None:
            raise self._raises
        if self._futures:
            return self._futures.pop(0)
        return None


class FakeRuleHandle:
    """假规则总线句柄（CC-11）：记录每次注册。"""

    def __init__(self, *, accepted=True, raises=None) -> None:
        self._accepted = accepted
        self._raises = raises
        self.specs: list[dict] = []

    def register(self, rule_id, *, keywords=(), carry_turns=0):
        if self._raises is not None:
            raise self._raises
        self.specs.append(
            {"rule_id": rule_id, "keywords": tuple(keywords), "carry_turns": carry_turns}
        )
        return self._accepted


class FakeCommandRegistry:
    """假管理员命令注册口（CC-03）：记录注册并保存回调。"""

    def __init__(self, *, accepted=True, raises=None) -> None:
        self._accepted = accepted
        self._raises = raises
        self.calls: list[dict] = []

    def __call__(self, name, handler, *, usage=""):
        if self._raises is not None:
            raise self._raises
        self.calls.append({"name": name, "handler": handler, "usage": usage})
        return self._accepted

    def handler(self, name="/link"):
        for call in self.calls:
            if call["name"] == name:
                return call["handler"]
        raise AssertionError(f"{name} 未注册")


class LeakyTurn:
    """``text`` 读取即抛出**夹带链接与凭据**的异常（验证日志脱敏）。"""

    sentinel = "_".join(("SECRET", "DELEGATE"))

    @property
    def text(self):
        raise RuntimeError(f"https://a.example/1?token={self.sentinel}")

    @property
    def msg_ids(self):
        return (1,)

    @property
    def now(self):
        return NOW


class ExplodingTurn:
    """属性读取即抛异常的回合对象（验证钩子异常隔离）。"""

    @property
    def text(self):
        raise RuntimeError("boom")

    @property
    def msg_ids(self):
        raise RuntimeError("boom")

    @property
    def now(self):
        raise RuntimeError("boom")


def turn(text: str = "", number: int = 1, now: int = NOW) -> SimpleNamespace:
    return SimpleNamespace(text=text, msg_ids=(number,), now=now)


def item(title="外部标题", summary="外部摘要", url="https://a.example/1") -> dict:
    return {"title": title, "summary": summary, "url": url}


def hit(rule_id: str, *, carried: bool = False) -> SimpleNamespace:
    return SimpleNamespace(rule_id=rule_id, carried=carried)


# --------------------------------------------------------------------------- 沙箱


class Sandbox:
    def __init__(self, module, root: Path) -> None:
        self.module = module
        self.root = root
        self.data_dir = root / "modsdata" / MOD

    def sub(self, name: str):
        return importlib.import_module(f"{PKG}.{MOD}.{name}")

    def activate(self, *, explorer=None, rule_handle=None, registry=None):
        """按宿主顺序装配：注入句柄 → ``on_process_start`` → 注册命令。"""
        mod = self.module
        if rule_handle is not None:
            mod.bind_rules(rule_handle)
        if explorer is not None:
            mod.bind_net_explorer(explorer)
        mod.on_process_start()
        if registry is not None:
            mod.bind_commands(registry)
        return mod

    def turn_start(self, text: str, number: int = 1, *, hits=()):
        current = turn(text, number)
        if hits:  # 宿主先分发 CC-11 命中，再通知 on_turn_start。
            self.module.on_rule_hits(current, hits)
        self.module.on_turn_start(current)
        return current


@pytest.fixture
def box(tmp_path, repo_root, monkeypatch):
    (tmp_path / "ARCHITECTURE.md").write_text("sandbox", encoding="utf-8")
    (tmp_path / "config.example.yaml").write_text("sandbox", encoding="utf-8")
    package = tmp_path / PKG
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    target = package / MOD
    target.mkdir()
    for source in sorted((repo_root / "mods" / MOD).glob("*.py")):
        copyfile(source, target / source.name)

    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    module = importlib.import_module(f"{PKG}.{MOD}")
    try:
        yield Sandbox(module, tmp_path)
    finally:
        try:
            module.on_process_stop()
        except Exception:  # pragma: no cover - 停止钩子不应影响测试收尾
            pass
        for key in [name for name in sys.modules if name == PKG or name.startswith(PKG + ".")]:
            sys.modules.pop(key, None)


def mod_warnings(caplog) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING and record.name.startswith(PKG)
    ]


# --------------------------------------------------------------------------- 未激活态（默认关闭）


def test_inactive_module_hooks_are_safe_silent_and_touch_no_disk(box, caplog):
    mod = box.module
    explorer = FakeExplorer([FakeFuture([item()])])
    current = turn("看看 https://a.example/1")

    with caplog.at_level(logging.WARNING):
        mod.bind_net_explorer(explorer)
        mod.on_turn_start(current)
        mod.on_rule_hits(current, (hit("link_reader_url"),))
        assert mod.dynamic_blocks(current) == ()
        assert mod.exposed_state() == {}
        assert mod._command("status") == "link_reader 未激活"

    assert explorer.calls == [], "未激活态不得提交任何探索（无后台预取）"
    assert mod_warnings(caplog) == []
    assert not (box.root / "modsdata").exists()


def test_declaration_template_defaults_to_disabled_with_network_and_cache_exclude(box, repo_root):
    declaration = yaml.safe_load(
        (repo_root / "config" / "mods" / "link_reader.example.yaml").read_text(encoding="utf-8")
    )

    assert declaration["enabled"] is False
    assert declaration["module"] == "mods.link_reader"
    assert declaration["network"] is True
    assert "modsdata/link_reader/cache" in declaration["snapshot_exclude"]


# --------------------------------------------------------------------------- 触发口径


def test_activation_submits_nothing_and_turn_without_url_stays_silent(box):
    explorer = FakeExplorer([FakeFuture([item()])])
    mod = box.activate(explorer=explorer)

    assert explorer.calls == [], "启动期不得预取任何链接"

    current = box.turn_start("今天没有链接")
    assert explorer.calls == []
    assert mod.dynamic_blocks(current) == ()
    assert mod.exposed_state()["counters"]["submitted"] == 0


@pytest.mark.parametrize("done", [False, True])
def test_only_first_url_is_submitted_and_rest_marked_unread(box, done):
    urls = box.sub("urls")
    explorer = FakeExplorer([FakeFuture([item()], done=done)])
    mod = box.activate(explorer=explorer)

    current = box.turn_start(
        "先看 https://a.example/1?token=SECRET_MAIN 再看 https://b.example/2",
        hits=(hit(box.sub("rules").URL_RULE_ID),),
    )
    blocks = mod.dynamic_blocks(current)

    assert len(explorer.calls) == 1, "每轮只提交首条 URL"
    call = explorer.calls[0]
    assert call["query"] == f"https://a.example/1 {urls.QUERY_INSTRUCTION}"
    assert "SECRET_MAIN" not in call["query"] and "token=" not in call["query"]
    assert len(call["query"]) <= urls.MAX_QUERY_CHARS
    assert call["max_results"] <= 5
    assert len(blocks) == 1
    assert box.sub("blocks").PENDING_TEXT in blocks[0]
    assert "外部标题" not in blocks[0] and "外部摘要" not in blocks[0]
    assert "本轮另有 1 条链接未读取" in blocks[0]
    assert "https://b.example/2" in blocks[0]
    assert "SECRET_MAIN" not in blocks[0]


def test_overlong_url_is_rejected_honestly_without_submission(box):
    urls = box.sub("urls")
    explorer = FakeExplorer([FakeFuture([item()])])
    mod = box.activate(explorer=explorer)
    url = "https://example.com/" + "a" * 300
    assert len(url) <= urls.MAX_URL_CHARS
    assert urls.build_query(url) is None

    current = box.turn_start(f"看看这个 {url}")
    block = mod.dynamic_blocks(current)[0]

    assert explorer.calls == [], "超长 URL 不得截断后提交"
    assert "未能读取该链接内容" in block
    assert "链接过长" in block
    assert "不得声称已读" in block
    assert mod.exposed_state()["counters"]["rejected"] == 1


@pytest.mark.parametrize("path_length", [300, 501])
def test_overlong_first_url_never_falls_through_to_second(box, path_length):
    explorer = FakeExplorer([FakeFuture([item()])])
    mod = box.activate(explorer=explorer)
    first = "https://a.example/" + "a" * path_length
    current = box.turn_start(f"先看 {first} 再看 https://b.example/2")
    (block,) = mod.dynamic_blocks(current)

    assert explorer.calls == []
    assert "链接过长" in block and "未能读取该链接内容" in block
    assert "不得声称已读" in block
    assert "本轮另有 1 条链接未读取" in block and "https://b.example/2" in block
    assert mod.exposed_state()["counters"]["rejected"] == 1


# --------------------------------------------------------------------------- 当轮占位与追问窗口


def test_pending_turn_injects_honest_placeholder_without_blocking(box):
    blocks_module = box.sub("blocks")
    future = FakeFuture([item(title="外部标题")], done=False)
    explorer = FakeExplorer([future])
    mod = box.activate(explorer=explorer)

    current = box.turn_start("看看 https://a.example/1")
    (block,) = mod.dynamic_blocks(current)

    assert blocks_module.UNTRUSTED_NOTICE in block
    assert "尚未读取到该链接内容" in block
    assert "标题：" not in block, "未就绪不得出现任何摘录正文"
    assert future.result_calls == 0, "同步钩子内绝不阻塞等待结果"
    assert mod.exposed_state()["pending"] is True


def test_followup_window_injects_plain_untrusted_excerpt(box):
    blocks_module = box.sub("blocks")
    rules = box.sub("rules")
    future = FakeFuture([item(title="追问窗口标题", summary="追问摘要")], done=False)
    explorer = FakeExplorer([future])
    mod = box.activate(explorer=explorer)

    first = box.turn_start("看看 https://a.example/1", number=1)
    assert "尚未读取到该链接内容" in mod.dynamic_blocks(first)[0]

    future.set_done(True)
    second = box.turn_start("那篇文章讲了什么", number=2, hits=(hit(rules.URL_RULE_ID, carried=True),))
    (block,) = mod.dynamic_blocks(second)

    assert blocks_module.UNTRUSTED_NOTICE in block
    assert "追问窗口标题" in block and "追问摘要" in block
    assert "<" not in block and ">" not in block, "注入必须是纯文本块（宿主会 xml_escape 标签）"
    assert future.result_calls == 1


def test_cc11_new_domain_preserves_followup_window_and_expires(box):
    rules = box.sub("rules")
    bus = ModRuleState()
    generation = bus.begin_locked()
    assert bus.bind(generation, MOD, box.module.bind_rules)
    assert bus.finish_locked(generation, publish=True)
    view = bus.current()
    assert view is not None
    future = FakeFuture([item(title="窗口标题")], done=False)
    explorer = FakeExplorer([future])
    mod = box.activate(explorer=explorer)

    def scan_turn(text, number):
        hits = view.scan_turn(text)
        current = box.turn_start(text, number, hits=hits)
        return hits, mod.dynamic_blocks(current)

    hits, (placeholder,) = scan_turn("看看 https://a.example/1", 1)
    assert any(h.rule_id == rules.URL_RULE_ID and not h.carried for h in hits)
    assert "尚未读取到该链接内容" in placeholder and "窗口标题" not in placeholder
    assert len(explorer.calls) == 1 and future.result_calls == 0

    future.set_done()
    window = rules.DEFAULT_CARRY_TURNS
    assert window in (2, 3)
    for number in range(2, window + 2):
        hits, (block,) = scan_turn("文章还有什么要点？", number)
        assert any(h.rule_id == rules.URL_RULE_ID and h.carried for h in hits)
        assert "窗口标题" in block and "外部摘要" in block

    assert scan_turn("再说一点？", window + 2) == ((), ())
    hits, blocks = scan_turn("a.example 呢？", window + 3)
    assert any(h.rule_id == rules.DOMAIN_RULE_ID and not h.carried for h in hits)
    assert blocks == (), "域名命中不得重新打开已结束的摘录窗口"
    hits, blocks = scan_turn("a.example 的摘要是什么？", window + 4)
    assert any(h.rule_id == rules.DOMAIN_RULE_ID and not h.carried for h in hits)
    assert blocks == ()
    hits, blocks = scan_turn("继续讲讲", window + 5)
    assert any(h.rule_id == rules.DOMAIN_RULE_ID and h.carried for h in hits)
    assert blocks == ()
    assert len(explorer.calls) == 1 and future.result_calls == 1


def test_block_never_reaches_static_head_and_never_settles_into_later_turns(box):
    future = FakeFuture([item(title="一次性标题")], done=True)
    mod = box.activate(explorer=FakeExplorer([future]))

    rule_id = box.sub("rules").URL_RULE_ID
    first = box.turn_start("看看 https://a.example/1", number=1, hits=(hit(rule_id),))
    (placeholder,) = mod.dynamic_blocks(first)
    assert box.sub("blocks").PENDING_TEXT in placeholder
    assert "一次性标题" not in placeholder and "外部摘要" not in placeholder
    assert mod.exposed_state()["ready"] is True

    second = box.turn_start("说说要点", number=2, hits=(hit(rule_id, carried=True),))
    (block,) = mod.dynamic_blocks(second)
    assert "一次性标题" in block
    assert "外部摘要" in block
    assert isinstance(block, str)
    assert not hasattr(mod, "system_instruction"), "本 Mod 不提供任何写静态头的入口"

    third = box.turn_start("换个完全无关的话题", number=3)
    assert mod.dynamic_blocks(third) == (), "摘录不得沉淀进后续轮次正文"
    assert block not in json.dumps(mod.exposed_state(), ensure_ascii=False)


def test_foreign_rule_hit_does_not_inject(box):
    rules = box.sub("rules")
    future = FakeFuture([item(title="缓存标题")], done=True)
    mod = box.activate(explorer=FakeExplorer([future]))

    first = box.turn_start("看看 https://a.example/1", number=1)
    mod.dynamic_blocks(first)

    second = box.turn_start("追问一句", number=2, hits=(hit("weather_sense_rain"), {"rule_id": None}))
    assert mod.dynamic_blocks(second) == ()
    assert rules.is_own_rule("weather_sense_rain") is False


# --------------------------------------------------------------------------- 限流与上限


def test_rate_limited_explorer_records_not_submitted(box):
    explorer = FakeExplorer()  # 队列为空 → 返回 None（限流 / 未获批）
    mod = box.activate(explorer=explorer)

    current = box.turn_start("看看 https://a.example/1")
    (block,) = mod.dynamic_blocks(current)

    assert len(explorer.calls) == 1
    assert "本轮未提交读取" in block
    state = mod.exposed_state()
    assert state["counters"]["not_submitted"] == 1
    assert state["network"] is True


def test_missing_explorer_handle_never_reaches_network(box):
    mod = box.activate()

    current = box.turn_start("看看 https://a.example/1")
    (block,) = mod.dynamic_blocks(current)

    assert "本轮未提交读取" in block
    assert mod.exposed_state()["network"] is False


def test_pending_queue_is_capped_through_admin_command(box):
    runtime = box.sub("runtime")
    registry = FakeCommandRegistry()
    explorer = FakeExplorer([FakeFuture([item()], done=False) for _ in range(runtime.MAX_PENDING + 1)])
    box.activate(explorer=explorer, registry=registry)
    handler = registry.handler()

    for index in range(runtime.MAX_PENDING + 1):
        assert "已提交" in handler(f"read https://h{index}.example/x")

    state = box.module.exposed_state()
    assert state["counters"]["submitted"] == runtime.MAX_PENDING + 1
    assert state["counters"]["failed"] == 1
    assert state["pending"] is True


# --------------------------------------------------------------------------- 规则注册


def test_rule_registration_and_domain_keyword_hot_refresh(box):
    rules = box.sub("rules")
    handle = FakeRuleHandle()
    explorer = FakeExplorer([FakeFuture([item()], done=False)])
    box.activate(explorer=explorer, rule_handle=handle)

    assert handle.specs, "bind_rules 必须向规则总线注册一次"
    first = handle.specs[-1]
    assert first["rule_id"] == rules.URL_RULE_ID
    assert "https://" in first["keywords"]
    assert first["carry_turns"] == rules.DEFAULT_CARRY_TURNS

    box.turn_start("看看 https://a.example/1")

    latest = handle.specs[-1]
    assert "a.example" in latest["keywords"], "出现过的域名应热更新进追问窗口关键词"
    assert latest["rule_id"] == rules.DOMAIN_RULE_ID
    assert latest["carry_turns"] == rules.DEFAULT_CARRY_TURNS
    assert [s for s in handle.specs if s["rule_id"] == rules.URL_RULE_ID] == [first]


@pytest.mark.parametrize("bind_first", [True, False])
def test_rule_binding_tracks_effective_window_and_handle_generation(box, bind_first):
    rules = box.sub("rules")
    box.data_dir.mkdir(parents=True)
    (box.data_dir / "params.yaml").write_text("carry_turns: 3\n", encoding="utf-8")
    handle = FakeRuleHandle()
    mod = box.activate(rule_handle=handle if bind_first else None)
    mod.bind_rules(handle)
    box.turn_start("https://a.example/1")
    mod.bind_rules(handle)

    expected = [(rules.URL_RULE_ID, 3), (rules.DOMAIN_RULE_ID, 3)]
    initial = [(rules.URL_RULE_ID, rules.DEFAULT_CARRY_TURNS)] if bind_first else []
    assert [(s["rule_id"], s["carry_turns"]) for s in handle.specs] == initial + expected

    replacement = FakeRuleHandle()
    mod.bind_rules(replacement)
    assert [(s["rule_id"], s["carry_turns"]) for s in replacement.specs] == expected
    assert replacement.specs[-1]["keywords"] == ("a.example",)


def test_rule_registration_retries_only_failed_rule(box):
    rules = box.sub("rules")
    handle = FakeRuleHandle(accepted=False)
    box.module.bind_rules(handle)
    handle._accepted = True
    box.module.on_process_start()
    handle._accepted = False
    box.turn_start("https://a.example/1")
    handle._accepted = True
    box.turn_start("继续", number=2)
    box.turn_start("继续", number=3)
    assert [spec["rule_id"] for spec in handle.specs] == [
        rules.URL_RULE_ID, rules.URL_RULE_ID, rules.DOMAIN_RULE_ID, rules.DOMAIN_RULE_ID,
    ]


def test_rejected_rule_registration_is_isolated(box, caplog):
    handle = FakeRuleHandle(accepted=False)
    explorer = FakeExplorer([FakeFuture([item()], done=False)])

    with caplog.at_level(logging.WARNING):
        mod = box.activate(explorer=explorer, rule_handle=handle)

    assert mod_warnings(caplog), "注册被拒必须记一条脱敏 WARNING"
    current = box.turn_start("看看 https://a.example/1")
    assert mod.dynamic_blocks(current), "规则注册失败不得影响主链路注入"


# --------------------------------------------------------------------------- 缓存落位与状态


def test_cache_lands_only_under_modsdata_cache_and_is_redacted(box):
    runtime = box.sub("runtime")
    future = FakeFuture(
        [{"title": "标题", "summary": "摘要", "url": "https://a.example/1?token=SECRET_ITEM"}],
        done=True,
    )
    mod = box.activate(explorer=FakeExplorer([future]))

    current = box.turn_start("看看 https://a.example/1?token=SECRET_MAIN")
    mod.dynamic_blocks(current)

    assert (box.data_dir / "params.yaml").is_file(), "缺失的参数文件必须自生成模板"
    cache_dir = box.data_dir / runtime.CACHE_DIR_NAME
    files = sorted(cache_dir.glob("*.json"))
    assert len(files) == 1
    body = files[0].read_text(encoding="utf-8")
    assert "SECRET_MAIN" not in body and "SECRET_ITEM" not in body
    assert not (box.root / "memory").exists()
    assert not (box.root / "data").exists()
    for path in box.data_dir.rglob("*"):
        if path.is_file():
            assert path.suffix in {".json", ".yaml"}


def test_exposed_state_is_plain_json_and_redacted(box):
    future = FakeFuture(
        [{"title": "标题", "summary": "摘要", "url": "https://a.example/1?token=SECRET_ITEM"}],
        done=True,
    )
    mod = box.activate(explorer=FakeExplorer([future]))
    current = box.turn_start("看看 https://a.example/1?token=SECRET_MAIN")
    mod.dynamic_blocks(current)

    state = mod.exposed_state()
    dumped = json.dumps(state, ensure_ascii=False)

    assert state["ready"] is True
    assert state["network"] is True
    assert state["counters"]["ready"] == 1
    assert "SECRET" not in dumped


# --------------------------------------------------------------------------- 钩子异常隔离


def test_exploding_turn_and_explorer_are_isolated_with_redacted_warning(box, caplog):
    mod = box.activate(explorer=FakeExplorer(raises=RuntimeError("boom")))

    with caplog.at_level(logging.WARNING):
        mod.on_turn_start(ExplodingTurn())  # 不得抛
        assert mod.dynamic_blocks(ExplodingTurn()) == ()
        current = box.turn_start("看看 https://a.example/1?token=SECRET")
        (block,) = mod.dynamic_blocks(current)

    assert "本轮未提交读取" in block
    records = mod_warnings(caplog)
    assert records, "异常必须记 WARNING，不得吞掉伪装成功"
    joined = "\n".join(record.getMessage() for record in records)
    assert "SECRET" not in joined and "a.example" not in joined


def test_binding_failures_never_propagate(box, caplog):
    mod = box.module

    with caplog.at_level(logging.WARNING):
        mod.bind_rules(FakeRuleHandle(raises=RuntimeError("boom")))
        mod.bind_commands(FakeCommandRegistry(raises=RuntimeError("boom")))
        mod.bind_net_explorer(None)

    assert mod_warnings(caplog)
    assert mod.dynamic_blocks(turn("看看 https://a.example/1")) == ()


def test_late_explorer_binding_reaches_runtime(box):
    mod = box.module
    mod.on_process_start()
    explorer = FakeExplorer([FakeFuture([item(title="晚绑定标题")], done=True)])
    mod.bind_net_explorer(explorer)

    current = box.turn_start("看看 https://a.example/1")
    (placeholder,) = mod.dynamic_blocks(current)
    assert box.sub("blocks").PENDING_TEXT in placeholder
    assert "晚绑定标题" not in placeholder

    followup = box.turn_start("a.example 讲了什么？", number=2, hits=(hit(box.sub("rules").URL_RULE_ID),))
    (block,) = mod.dynamic_blocks(followup)
    assert "晚绑定标题" in block
    assert mod.exposed_state()["network"] is True


# --------------------------------------------------------------------------- 管理员命令


def test_link_command_registers_once_and_covers_all_subcommands(box):
    commands = box.sub("commands")
    registry = FakeCommandRegistry()
    future = FakeFuture([item()], done=False)
    explorer = FakeExplorer([future])
    box.activate(explorer=explorer, registry=registry)

    assert len(registry.calls) == 1
    assert registry.calls[0]["name"] == "/link"
    assert registry.calls[0]["usage"] == commands.USAGE
    handler = registry.handler()

    assert "link_reader" in handler("status")
    assert "本命令不等待结果" in handler("status")

    reply = handler("read https://a.example/1?token=SECRET_READ")
    assert "已提交" in reply and "SECRET_READ" not in reply
    (call,) = explorer.calls
    assert call["query"] == f"https://a.example/1 {box.sub('urls').QUERY_INSTRUCTION}"
    assert "SECRET_READ" not in call["query"] and "token=" not in call["query"]
    assert len(call["query"]) <= 200 and future.result_calls == 0

    assert "用法：/link read <url>" in handler("read")
    assert "已清空本地缓存" in handler("clear")
    assert "未知子命令" in handler("bogus")
    assert commands.USAGE in handler("")
    assert commands.USAGE in handler("help")


def test_link_command_rejects_unreadable_url_without_submission(box):
    registry = FakeCommandRegistry()
    explorer = FakeExplorer([FakeFuture([item()])])
    box.activate(explorer=explorer, registry=registry)
    handler = registry.handler()

    assert "不合法" in handler("read http://127.0.0.1/")
    assert "过长" in handler("read https://example.com/" + "a" * 300)
    assert explorer.calls == []
    assert box.module.exposed_state()["counters"]["rejected"] == 2


# --------------------------------------------------------------------------- 当轮 URL 正文代读挂钩

#: 宿主 ``app/mod_host.py`` 的当轮 URL token 口径（只读参照，用于验证候选可被宿主接受）。
_HOST_URL_TOKEN = re.compile(
    r"""(?<![a-z0-9_])https?://[^\s<>"'`，。！？；、“”‘’（）【】]+""", re.I
)


def host_allowed_urls(text: str) -> set[str]:
    """复刻宿主 ``delegate_url_read_request`` 的白名单：只认本轮 ``turn.text`` 里的 URL token。"""
    return {match.group().rstrip(".,!?:;)]}") for match in _HOST_URL_TOKEN.finditer(text)}


def delegate_hook(mod):
    """取本 Mod 公开的当轮代读挂钩（缺失即视为契约未实现，直接失败）。"""
    hook = getattr(mod, "delegate_url_read_request", None)
    assert callable(hook), "本 Mod 必须导出 delegate_url_read_request 挂钩"
    return hook


def test_delegate_hook_only_reads_urls_from_current_turn_text(box):
    urls = box.sub("urls")
    future = FakeFuture([item()], done=False)
    explorer = FakeExplorer([future])
    mod = box.activate(explorer=explorer)
    hook = delegate_hook(mod)

    mod.on_turn_start(turn("上一轮说过 https://old.example/1", number=1))
    current = SimpleNamespace(
        text="这轮看 https://a.example/1 还有 https://b.example/2",
        msg_ids=(2,),
        now=NOW + 1,
        media=("https://media.example/9",),
    )

    result = hook(current)

    assert isinstance(result, tuple)
    assert all(type(url) is str for url in result)
    assert list(result) == ["https://a.example/1", "https://b.example/2"]
    assert set(result) <= host_allowed_urls(current.text), "候选必须逐字出现在本轮文本里"
    assert all(urls.validate_url(url) is not None for url in result)
    joined = " ".join(result)
    assert "old.example" not in joined, "不得从上一轮 / 历史取 URL"
    assert "media.example" not in joined, "不得从 media 或缓存取 URL"
    assert len(explorer.calls) == 1, "代读挂钩只返回候选，不自行提交任何探索"
    assert future.result_calls == 0


def test_delegate_hook_skips_invalid_and_overlong_urls(box):
    urls = box.sub("urls")
    explorer = FakeExplorer([FakeFuture([item()], done=False)])
    mod = box.activate(explorer=explorer)
    hook = delegate_hook(mod)
    at_limit = "https://long.example/".ljust(urls.MAX_URL_CHARS, "a")
    assert hook(turn(at_limit)) == (at_limit,)
    overlong = at_limit + "a"
    userinfo = ":".join(("user", "pw"))
    text = (
        f"http://127.0.0.1/x 看 https://ok.example/1 ftp://a.example/2 "
        f"{overlong} https://{userinfo}@auth.example/1"
    )

    result = hook(turn(text))

    assert "https://ok.example/1" in result
    assert all(urls.validate_url(url) is not None for url in result)
    assert set(result) <= host_allowed_urls(text)
    for forbidden in ("127.0.0.1", "long.example", "auth.example", "ftp://"):
        assert all(forbidden not in url for url in result), f"{forbidden} 不得作为代读候选"
    assert explorer.calls == []


def test_delegate_hook_caps_candidates_and_keeps_text_order(box):
    urls = box.sub("urls")
    mod = box.activate(explorer=FakeExplorer([FakeFuture([item()], done=False)]))
    hook = delegate_hook(mod)
    text = " ".join(f"https://h{index}.example/{index}" for index in range(9))

    result = hook(turn(text))
    expected = [url for url in urls.extract_urls(text) if urls.validate_url(url) is not None]

    assert 0 < len(result) < 9, "超限部分不返回（宿主会为被拒 URL 注入客观占位）"
    assert len(result) <= urls.MAX_URLS_PER_TEXT
    assert list(result) == expected[: len(result)], "保持本轮出现顺序且不跳位"
    assert len(set(result)) == len(result), "不得重复返回同一 URL"


def test_delegate_hook_is_silent_when_module_is_inactive(box, caplog):
    mod = box.module
    explorer = FakeExplorer([FakeFuture([item()])])
    mod.bind_net_explorer(explorer)
    hook = getattr(mod, "delegate_url_read_request", None)

    with caplog.at_level(logging.WARNING):
        result = () if hook is None else hook(turn("看看 https://a.example/1"))

    assert result == (), "未激活态不得导出或返回任何代读候选"
    assert explorer.calls == []
    assert mod_warnings(caplog) == []
    assert not (box.root / "modsdata").exists()


def test_delegate_hook_returns_nothing_without_explorer_handle(box):
    mod = box.activate()  # 已激活但未绑定探索句柄（通道未获批）

    assert mod.exposed_state()["network"] is False
    assert delegate_hook(mod)(turn("看看 https://a.example/1")) == ()


def test_delegate_hook_returns_candidates_without_submitting_or_waiting(box):
    future = FakeFuture([item()], done=False)
    explorer = FakeExplorer([future])
    mod = box.activate(explorer=explorer)

    result = delegate_hook(mod)(turn("看看 https://a.example/1"))

    assert result == ("https://a.example/1",)
    assert explorer.calls == [], "挂钩不得自己提交"
    assert future.result_calls == 0, "同步钩子内绝不等待结果"
    assert mod.exposed_state()["counters"]["submitted"] == 0


def test_delegate_hook_isolates_exceptions_without_leaking_urls(box, caplog):
    explorer = FakeExplorer([FakeFuture([item()], done=False)])
    mod = box.activate(explorer=explorer)
    hook = delegate_hook(mod)

    with caplog.at_level(logging.WARNING):
        assert hook(ExplodingTurn()) == ()
        assert hook(LeakyTurn()) == ()
        assert hook(None) == ()

    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert LeakyTurn.sentinel not in joined and "a.example" not in joined

    current = box.turn_start("看看 https://a.example/1", number=2)
    assert len(explorer.calls) == 1, "挂钩异常不得影响既有检索摘录链路"
    assert mod.dynamic_blocks(current)


@pytest.mark.parametrize("with_token", [True, False], ids=["redacted-search", "delegated"])
def test_delegate_hook_does_not_disturb_search_excerpt_and_followup_window(box, with_token):
    rules = box.sub("rules")
    future = FakeFuture([item(title="代读期摘录标题", summary="代读期摘要")], done=False)
    explorer = FakeExplorer([future])
    mod = box.activate(explorer=explorer)
    hook = delegate_hook(mod)
    url = "https://a.example/1"
    sentinel = "_".join(("SECRET", "MAIN"))
    first_text = f"看看 {url}" + (f"?token={sentinel}" if with_token else "")

    assert hook(turn(first_text)) == (() if with_token else (url,))

    first = box.turn_start(first_text, number=1)
    (placeholder,) = mod.dynamic_blocks(first)
    if with_token:
        # 未触发代读（含凭据 query 被跳过）：走 search 降级路径
        assert len(explorer.calls) == 1, "未代读时走检索摘录降级路径"
        call = explorer.calls[0]
        assert call["query"] == f"{url} {box.sub('urls').QUERY_INSTRUCTION}"
        assert sentinel not in call["query"] and "token=" not in call["query"]
        assert "尚未读取到该链接内容" in placeholder

        future.set_done(True)
        second = box.turn_start("那篇文章讲了什么", number=2, hits=(hit(rules.URL_RULE_ID, carried=True),))
        (block,) = mod.dynamic_blocks(second)
        assert "代读期摘录标题" in block and "代读期摘要" in block
        assert hook(second) == (), "追问轮文本里没有 URL 时不得请求代读"
    else:
        # P1-7：同轮已提交 url_body 代读 → 跳过同批 URL 的 mode="search" 提交，避免自撞 60s 限流
        assert explorer.calls == [], "同轮已代读 URL 不得再重复提交 search 撞限流"
        assert "尚未读取到该链接内容" not in placeholder
        second = box.turn_start("那篇文章讲了什么", number=2, hits=(hit(rules.URL_RULE_ID, carried=True),))
        assert mod.dynamic_blocks(second) == ()
        assert hook(second) == (), "追问轮文本里没有 URL 时不得请求代读"
