"""`link_reader` Stage 2 运行态离线单测（提交 / 非阻塞轮询 / 缓存 / 坦诚降级）。

口径：
- 全部使用 ``tmp_path`` + Fake 探索句柄 / 假 Future，**零真实网络 / 零 LLM / 零 embedding**，
  不读写真实 ``memory/`` · ``data/`` · ``modsdata/``；
- 只断言宿主无关的运行态契约（只提交当轮首条 URL、query ≤ 200、超长坦诚拒绝、
  即时就绪也只给当轮占位、追问窗口命中才注入摘录、缓存落位与脱敏、异常全部降级不抛）。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.mod_rule_state import ModRuleState
from mods import link_reader
from mods.link_reader.blocks import (
    PENDING_TEXT,
    UNTRUSTED_NOTICE,
)
from mods.link_reader.params import DEFAULTS, Params
from mods.link_reader.runtime import (
    CACHE_DIR_NAME,
    MAX_CACHE_FILE_BYTES,
    MAX_PENDING,
    Runtime,
)
from mods.link_reader.rules import DOMAIN_RULE_ID, URL_RULE_ID
from mods.link_reader.urls import MAX_QUERY_CHARS, MAX_URL_CHARS, QUERY_INSTRUCTION

DATA_DIR_PARTS = ("modsdata", "link_reader")


# --------------------------------------------------------------------------- 测试替身


class Clock:
    """可手动推进的假时钟。"""

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.value = float(start)

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += float(seconds)


class FakeFuture:
    """假 Future：``done()`` 与 ``result()`` 都可脚本化，并统计 ``result()`` 调用次数。"""

    def __init__(self, result=None, *, done=True, result_error=None, done_error=None) -> None:
        self._result = result
        self._done = done
        self._result_error = result_error
        self._done_error = done_error
        self.result_calls = 0

    def done(self) -> bool:
        if self._done_error is not None:
            raise self._done_error
        return self._done

    def result(self):
        self.result_calls += 1
        if self._result_error is not None:
            raise self._result_error
        return self._result


class FakeExplorer:
    """假只读探索句柄：记录每次提交，按队列返回假 Future。"""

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


def turn(text: str = "", number: int = 1, now: int = 1_800_000_000) -> SimpleNamespace:
    return SimpleNamespace(text=text, msg_ids=(number,), now=now)


def item(title="标题 A", summary="摘要 A", url="https://a.example/1") -> dict:
    return {"title": title, "summary": summary, "url": url}


def data_dir(tmp_path: Path) -> Path:
    return tmp_path.joinpath(*DATA_DIR_PARTS)


def make_runtime(tmp_path, *, params=DEFAULTS, explorer=None, clock=None) -> Runtime:
    return Runtime(
        data_dir(tmp_path),
        params,
        clock=clock or Clock(),
        explore=explorer,
    )


def followup_blocks(runtime: Runtime, number: int = 2) -> tuple:
    current = turn("那篇文章讲了什么？", number=number)
    runtime.note_hits(current, (SimpleNamespace(rule_id=URL_RULE_ID, carried=True),))
    runtime.on_turn_start(current)
    return runtime.dynamic_blocks(current)


def cache_files(tmp_path) -> list[Path]:
    return sorted((data_dir(tmp_path) / CACHE_DIR_NAME).iterdir())


# --------------------------------------------------------------------------- 触发口径


def test_turn_without_url_submits_nothing_and_touches_no_disk(tmp_path):
    explorer = FakeExplorer([FakeFuture([item()])])
    runtime = make_runtime(tmp_path, explorer=explorer)
    t = turn("今天天气不错，没有链接")

    runtime.on_turn_start(t)

    assert explorer.calls == []
    assert runtime.dynamic_blocks(t) == ()
    assert runtime.rule_terms() == ()
    state = runtime.exposed()
    assert state["counters"]["submitted"] == 0
    assert state["ready"] is False
    assert not (data_dir(tmp_path) / CACHE_DIR_NAME).exists()


def test_only_first_url_is_submitted_and_rest_marked_unread(tmp_path):
    future = FakeFuture([item(title="首条标题", summary="首条摘要", url="https://a.example/1")])
    explorer = FakeExplorer([future])
    runtime = make_runtime(tmp_path, explorer=explorer)
    text = "先看 https://a.example/1?token=SECRET_ONE&q=7 再看 https://b.example/2 和 https://c.example/3"
    t = turn(text)

    runtime.note_hits(t, (SimpleNamespace(rule_id=URL_RULE_ID, carried=False),))
    runtime.on_turn_start(t)

    assert len(explorer.calls) == 1
    call = explorer.calls[0]
    assert call["query"] == f"https://a.example/1?q=7 {QUERY_INSTRUCTION}"
    assert "SECRET_ONE" not in call["query"]
    assert QUERY_INSTRUCTION in call["query"]
    assert len(call["query"]) <= MAX_QUERY_CHARS
    assert call["max_results"] == DEFAULTS.max_results
    assert call["timeout"] == pytest.approx(DEFAULTS.timeout_seconds)

    blocks = runtime.dynamic_blocks(t)
    assert len(blocks) == 1
    block = blocks[0]
    assert UNTRUSTED_NOTICE in block
    assert PENDING_TEXT in block
    assert "首条标题" not in block and "首条摘要" not in block
    assert "本轮另有 2 条链接未读取" in block
    assert "https://b.example/2" in block and "https://c.example/3" in block
    assert "SECRET_ONE" not in block
    assert future.result_calls == 1

    (excerpt,) = followup_blocks(runtime)
    assert "首条标题" in excerpt and "首条摘要" in excerpt
    assert "SECRET_ONE" not in excerpt
    assert len(explorer.calls) == 1
    assert future.result_calls == 1


def test_rule_terms_collect_hosts_in_order(tmp_path):
    runtime = make_runtime(tmp_path, explorer=FakeExplorer([FakeFuture([item()])]))

    runtime.on_turn_start(turn("https://a.example/1 https://b.example/2"))

    assert runtime.rule_terms() == ("a.example", "b.example")


# --------------------------------------------------------------------------- 提交与轮询


def test_pending_future_is_polled_without_blocking(tmp_path):
    future = FakeFuture([item()], done=False)
    runtime = make_runtime(tmp_path, explorer=FakeExplorer([future]))
    t = turn("https://a.example/1")

    runtime.on_turn_start(t)
    runtime.poll()
    blocks = runtime.dynamic_blocks(t)

    assert future.result_calls == 0, "未就绪时绝不能取结果（更不能阻塞等待）"
    assert len(blocks) == 1
    assert PENDING_TEXT in blocks[0]
    assert "尚未读取到该链接内容" in blocks[0]
    state = runtime.exposed()
    assert state["pending"] is True
    assert state["ready"] is False
    assert state["counters"]["submitted"] == 1


def test_ready_results_are_normalized_and_injected_as_plain_text(tmp_path):
    future = FakeFuture(
        [
            {
                "title": "标题 <script>",
                "summary": "摘要\n第二行",
                "url": "https://a.example/1?token=SECRET_ITEM",
                "relevance": "高",
            },
            {"title": "第二条", "summary": "摘要2", "url": "https://b.example/2"},
            "不是字典",
            {"title": "", "summary": ""},
        ]
    )
    runtime = make_runtime(tmp_path, explorer=FakeExplorer([future]))
    t = turn("https://a.example/1")

    runtime.on_turn_start(t)
    (placeholder,) = runtime.dynamic_blocks(t)
    assert PENDING_TEXT in placeholder
    assert "标题" not in placeholder and "第二行" not in placeholder
    state = runtime.exposed()
    assert state["counters"]["ready"] == 1
    assert state["counters"]["injected"] == 1

    blocks = followup_blocks(runtime)
    assert future.result_calls == 1
    assert len(blocks) == 1
    block = blocks[0]
    assert UNTRUSTED_NOTICE in block
    assert "<" not in block and ">" not in block
    assert "标题" in block and "第二行" in block
    assert "https://a.example/1" in block
    assert "SECRET_ITEM" not in block
    assert "第二条" not in block, "默认只采纳 1 条结果"
    assert "已读" not in block
    state = runtime.exposed()
    assert state["counters"]["ready"] == 1
    assert state["counters"]["injected"] == 2  # 当轮占位 + 追问摘录


def test_overlong_url_is_rejected_honestly_without_truncation(tmp_path):
    explorer = FakeExplorer([FakeFuture([item()])])
    runtime = make_runtime(tmp_path, explorer=explorer)
    url = "https://example.com/" + "a" * 300
    assert len(url) <= MAX_URL_CHARS
    assert len(url) + 1 + len(QUERY_INSTRUCTION) > MAX_QUERY_CHARS
    t = turn(f"看看这个 {url}")

    runtime.on_turn_start(t)
    block = runtime.dynamic_blocks(t)[0]

    assert explorer.calls == [], "超长 URL 不得截断后提交"
    assert UNTRUSTED_NOTICE in block
    assert "未能读取该链接内容" in block
    assert "链接过长" in block
    assert "不得声称已读" in block
    assert runtime.exposed()["counters"]["rejected"] == 1


def test_first_url_over_hard_limit_is_rejected_without_trying_second(tmp_path):
    explorer = FakeExplorer([FakeFuture([item()])])
    runtime = make_runtime(tmp_path, explorer=explorer)
    overlong = "https://example.com/" + "a" * (MAX_URL_CHARS + 10)
    t = turn(f"{overlong} https://b.example/2")

    runtime.on_turn_start(t)

    assert explorer.calls == []
    (block,) = runtime.dynamic_blocks(t)
    assert "未能读取该链接内容" in block
    assert "链接过长" in block
    assert "本轮另有 1 条链接未读取" in block and "https://b.example/2" in block
    assert runtime.exposed()["counters"]["rejected"] == 1


def test_missing_explore_handle_records_not_submitted(tmp_path):
    runtime = make_runtime(tmp_path)
    t = turn("https://a.example/1")

    runtime.on_turn_start(t)
    block = runtime.dynamic_blocks(t)[0]

    assert "本轮未提交读取" in block
    state = runtime.exposed()
    assert state["counters"]["not_submitted"] == 1
    assert state["network"] is False


def test_explore_handle_failure_is_isolated(tmp_path):
    explorer = FakeExplorer(raises=RuntimeError("boom"))
    runtime = make_runtime(tmp_path, explorer=explorer)
    t = turn("https://a.example/1")

    runtime.on_turn_start(t)  # 不得抛
    block = runtime.dynamic_blocks(t)[0]

    assert "本轮未提交读取" in block
    assert runtime.exposed()["counters"]["not_submitted"] == 1


def test_failed_result_degrades_to_honest_failure(tmp_path):
    future = FakeFuture(result_error=RuntimeError("boom"))
    runtime = make_runtime(tmp_path, explorer=FakeExplorer([future]))
    t = turn("https://a.example/1")

    runtime.on_turn_start(t)
    block = runtime.dynamic_blocks(t)[0]

    assert "读取失败，无内容" in block
    assert "不得声称已读" in block
    assert runtime.exposed()["counters"]["failed"] == 1


def test_broken_done_predicate_keeps_pending_without_raising(tmp_path):
    future = FakeFuture([item()], done_error=RuntimeError("boom"))
    runtime = make_runtime(tmp_path, explorer=FakeExplorer([future]))
    t = turn("https://a.example/1")

    runtime.on_turn_start(t)
    blocks = runtime.dynamic_blocks(t)

    assert future.result_calls == 0
    assert PENDING_TEXT in blocks[0]


def test_pending_queue_is_capped(tmp_path):
    futures = [FakeFuture([item()], done=False) for _ in range(MAX_PENDING + 1)]
    runtime = make_runtime(tmp_path, explorer=FakeExplorer(futures))

    for index in range(MAX_PENDING + 1):
        runtime.submit_url(f"https://h{index}.example/x")

    state = runtime.exposed()
    assert state["counters"]["submitted"] == MAX_PENDING + 1
    assert state["counters"]["failed"] == 1
    assert state["pending"] is True


# --------------------------------------------------------------------------- 追问窗口


def test_followup_window_injects_only_on_rule_hit(tmp_path):
    future = FakeFuture([item(title="追问窗口标题", summary="追问摘要", url="https://a.example/1")])
    runtime = make_runtime(tmp_path, explorer=FakeExplorer([future]))
    t1 = turn("https://a.example/1", number=1)
    runtime.on_turn_start(t1)
    (placeholder,) = runtime.dynamic_blocks(t1)
    assert PENDING_TEXT in placeholder
    assert "追问窗口标题" not in placeholder and "追问摘要" not in placeholder

    t2 = turn("那篇文章讲了什么", number=2)
    runtime.on_turn_start(t2)
    assert runtime.dynamic_blocks(t2) == (), "未命中规则的后续轮次不得注入（不沉淀进历史正文）"

    blocks = followup_blocks(runtime, number=3)
    assert len(blocks) == 1
    assert UNTRUSTED_NOTICE in blocks[0]
    assert "追问窗口标题" in blocks[0]
    assert "追问摘要" in blocks[0]

    t4 = turn("再问一句", number=4)
    assert runtime.dynamic_blocks(t4) == (), "命中标记只生效一轮"


@pytest.mark.parametrize("window", [2, 3])
def test_cc11_carries_new_host_then_expires_without_reopening_excerpt(tmp_path, monkeypatch, window):
    future = FakeFuture([item(title="真实顺延标题")])
    explorer = FakeExplorer([future])
    runtime = make_runtime(tmp_path, params=Params(carry_turns=window), explorer=explorer)
    monkeypatch.setattr(link_reader, "_runtime", runtime)
    monkeypatch.setattr(link_reader, "_rule_handle", None)
    monkeypatch.setattr(link_reader, "_registered_url_carry", None)
    monkeypatch.setattr(link_reader, "_registered_terms", None)
    monkeypatch.setattr(link_reader, "_last_turn_key", None)

    rules = ModRuleState()
    generation = rules.begin_locked()
    assert rules.bind(generation, "link_reader", link_reader.bind_rules)
    assert rules.finish_locked(generation, publish=True)
    view = rules.current()
    assert view is not None

    def run(text, number):
        current = turn(text, number=number)
        hits = view.scan_turn(text)
        if hits:
            link_reader.on_rule_hits(current, hits)
        link_reader.on_turn_start(current)
        return hits, link_reader.dynamic_blocks(current)

    (direct,), (placeholder,) = run("https://a.example/1", 1)
    assert not direct.carried
    assert PENDING_TEXT in placeholder and "真实顺延标题" not in placeholder
    assert [hit.rule_id for hit in view.preview("a.example")] == [DOMAIN_RULE_ID]
    for index in range(window):
        (carried,), (excerpt,) = run("那篇讲了什么？", 10 + index)
        assert carried.carried
        assert UNTRUSTED_NOTICE in excerpt and "真实顺延标题" in excerpt
    assert run("普通聊天", 20) == ((), ())
    (domain_hit,), blocks = run("a.example", 21)
    assert not domain_hit.carried and domain_hit.fragment == "a.example"
    assert blocks == (), "域名命中不得重新打开已结束的摘录窗口"
    (carried,), blocks = run("继续", 22)
    assert carried.carried and blocks == ()
    assert len(explorer.calls) == future.result_calls == 1


def test_foreign_rule_hit_does_not_inject(tmp_path):
    future = FakeFuture([item(title="缓存标题")])
    runtime = make_runtime(tmp_path, explorer=FakeExplorer([future]))
    t1 = turn("https://a.example/1", number=1)
    runtime.on_turn_start(t1)
    runtime.dynamic_blocks(t1)

    t2 = turn("追问", number=2)
    runtime.note_hits(t2, (SimpleNamespace(rule_id="weather_sense_rain"), {"rule_id": None}))
    assert runtime.dynamic_blocks(t2) == ()


def test_new_url_does_not_extend_older_domain_window(tmp_path):
    explorer = FakeExplorer([FakeFuture([item(title="旧摘录")]), FakeFuture([item(title="新摘录")])])
    runtime = make_runtime(tmp_path, explorer=explorer)
    for number, text in enumerate(("https://a.example/1", "换个话题", "https://b.example/2"), 1):
        current = turn(text, number=number)
        runtime.on_turn_start(current)
        runtime.dynamic_blocks(current)
    ask = turn("a.example 的摘要是什么？", number=4)
    runtime.note_hits(ask, ({"rule_id": DOMAIN_RULE_ID, "fragment": "a.example"},))
    runtime.on_turn_start(ask)
    assert runtime.dynamic_blocks(ask) == ()
    assert runtime.exposed()["cached"] == 2
    assert len(explorer.calls) == 2


def test_restart_restores_cached_entry_but_not_followup_window(tmp_path):
    clock = Clock()
    future = FakeFuture([item(title="缓存标题", summary="缓存摘要", url="https://a.example/1")])
    first = make_runtime(tmp_path, explorer=FakeExplorer([future]), clock=clock)
    t1 = turn("https://a.example/1", number=1)
    first.on_turn_start(t1)
    first.dynamic_blocks(t1)
    assert len(cache_files(tmp_path)) == 1

    blocks = followup_blocks(first)
    assert len(blocks) == 1
    assert UNTRUSTED_NOTICE in blocks[0]
    assert "缓存标题" in blocks[0]

    explorer = FakeExplorer([FakeFuture([item(title="新链接")])])
    second = make_runtime(tmp_path, clock=clock, explorer=explorer)
    assert second.exposed()["cached"] == 1
    assert second.exposed()["last_title"] == "缓存标题"
    t2 = turn("追问", number=9)
    second.note_hits(t2, ({"rule_id": URL_RULE_ID},))
    assert second.dynamic_blocks(t2) == ()
    second.on_turn_start(t2)
    second.note_hits(t2, ({"rule_id": URL_RULE_ID, "carried": True},))
    assert second.dynamic_blocks(t2) == ()
    assert explorer.calls == []

    fresh = turn("https://b.example/2", number=10)
    second.on_turn_start(fresh)
    assert PENDING_TEXT in second.dynamic_blocks(fresh)[0]
    ask = turn("a.example 的摘要是什么？", number=11)
    second.note_hits(ask, ({"rule_id": DOMAIN_RULE_ID, "fragment": "a.example"},))
    second.on_turn_start(ask)
    assert second.dynamic_blocks(ask) == (), "重启恢复缓存不能借另一条链接的窗口注入"
    assert len(explorer.calls) == 1


# --------------------------------------------------------------------------- 缓存


def test_cache_file_lands_only_in_cache_dir_and_is_redacted(tmp_path):
    future = FakeFuture(
        [{"title": "标题", "summary": "摘要", "url": "https://a.example/1?token=SECRET_ITEM"}]
    )
    runtime = make_runtime(tmp_path, explorer=FakeExplorer([future]))
    t = turn("https://a.example/1?token=SECRET_MAIN")

    runtime.on_turn_start(t)
    runtime.dynamic_blocks(t)

    cache_dir = data_dir(tmp_path) / CACHE_DIR_NAME
    files = cache_files(tmp_path)
    assert len(files) == 1
    path = files[0]
    assert path.suffix == ".json"
    assert path.parent == cache_dir
    assert path.stat().st_size <= MAX_CACHE_FILE_BYTES
    assert "a.example" not in path.name, "文件名只落哈希，不落原文"

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["display_url"] == "https://a.example"
    assert payload["results"][0]["url"] == "https://a.example/1"
    body = path.read_text(encoding="utf-8")
    assert "SECRET_MAIN" not in body and "SECRET_ITEM" not in body

    for candidate in tmp_path.rglob("*"):
        if candidate.is_file():
            assert cache_dir in candidate.parents


def test_expired_cache_entry_is_evicted(tmp_path):
    clock = Clock()
    future = FakeFuture([item()])
    runtime = make_runtime(
        tmp_path,
        params=Params(result_ttl_seconds=60),
        explorer=FakeExplorer([future]),
        clock=clock,
    )
    t = turn("https://a.example/1")
    runtime.on_turn_start(t)
    runtime.dynamic_blocks(t)
    assert len(cache_files(tmp_path)) == 1

    clock.advance(61)
    state = runtime.exposed()

    assert state["cached"] == 0
    assert state["ready"] is False
    assert cache_files(tmp_path) == []


def test_cache_entry_count_is_capped(tmp_path):
    first = FakeFuture([item(title="第一条", url="https://a.example/1")])
    second = FakeFuture([item(title="第二条", url="https://b.example/2")])
    runtime = make_runtime(
        tmp_path,
        params=Params(cache_max_entries=1),
        explorer=FakeExplorer([first, second]),
    )
    t1 = turn("https://a.example/1", number=1)
    t2 = turn("https://b.example/2", number=2)

    runtime.on_turn_start(t1)
    runtime.dynamic_blocks(t1)
    runtime.on_turn_start(t2)
    runtime.dynamic_blocks(t2)

    files = cache_files(tmp_path)
    assert len(files) == 1
    assert runtime.exposed()["cached"] == 1
    body = files[0].read_text(encoding="utf-8")
    assert "第二条" in body and "第一条" not in body


def test_clear_cache_removes_memory_and_files(tmp_path):
    future = FakeFuture([item()])
    runtime = make_runtime(tmp_path, explorer=FakeExplorer([future]))
    t = turn("https://a.example/1")
    runtime.on_turn_start(t)
    runtime.dynamic_blocks(t)
    assert len(cache_files(tmp_path)) == 1

    assert runtime.clear_cache() == 1
    assert cache_files(tmp_path) == []
    assert runtime.exposed()["cached"] == 0
    assert runtime.dynamic_blocks(turn("追问", number=5)) == ()


# --------------------------------------------------------------------------- 只读状态与命令支撑


def test_exposed_state_is_json_safe_and_redacted(tmp_path):
    future = FakeFuture(
        [{"title": "标题", "summary": "摘要", "url": "https://a.example/1?token=SECRET_ITEM"}]
    )
    runtime = make_runtime(tmp_path, explorer=FakeExplorer([future]))
    t = turn("https://a.example/1?token=SECRET_MAIN")
    runtime.on_turn_start(t)
    runtime.dynamic_blocks(t)

    state = runtime.exposed()

    json.dumps(state, ensure_ascii=False)  # 纯 JSON，不抛
    assert state["last_url"] == "https://a.example"
    assert state["network"] is True
    assert state["counters"]["ready"] == 1
    assert "SECRET" not in json.dumps(state, ensure_ascii=False)


def test_status_text_is_plain_and_redacted(tmp_path):
    future = FakeFuture([item(title="标题", url="https://a.example/1?token=SECRET_ITEM")])
    runtime = make_runtime(tmp_path, explorer=FakeExplorer([future]))
    t = turn("https://a.example/1?token=SECRET_MAIN")
    runtime.on_turn_start(t)
    runtime.dynamic_blocks(t)

    text = runtime.status_text()

    assert isinstance(text, str)
    assert "link_reader" in text
    assert "SECRET" not in text


def test_manual_submit_reports_honestly_without_blocking(tmp_path):
    future = FakeFuture([item()], done=False)
    explorer = FakeExplorer([future])
    runtime = make_runtime(tmp_path, explorer=explorer)

    message = runtime.submit_url("https://a.example/1?q=ok&access_token=SECRET&sig=SECRET_SIG")

    assert "已提交" in message
    assert "SECRET" not in message
    assert [call["query"] for call in explorer.calls] == [f"https://a.example/1?q=ok {QUERY_INSTRUCTION}"]
    assert future.result_calls == 0
    assert runtime.exposed()["pending"] is True


def test_manual_submit_rejects_bad_urls(tmp_path):
    explorer = FakeExplorer([FakeFuture([item()])])
    runtime = make_runtime(tmp_path, explorer=explorer)

    assert "过长" in runtime.submit_url("https://example.com/" + "a" * 300)
    assert "不合法" in runtime.submit_url("http://127.0.0.1/")
    assert explorer.calls == []
    assert runtime.exposed()["counters"]["rejected"] == 2


# --------------------------------------------------------------------------- 异常隔离


def test_hooks_isolate_exploding_turn(tmp_path):
    explorer = FakeExplorer([FakeFuture([item()])])
    runtime = make_runtime(tmp_path, explorer=explorer)

    runtime.on_turn_start(ExplodingTurn())
    assert runtime.dynamic_blocks(ExplodingTurn()) == ()
    runtime.note_hits(ExplodingTurn(), (SimpleNamespace(rule_id=URL_RULE_ID),))

    assert explorer.calls == []


@pytest.mark.parametrize("bad", [None, 123, "字符串", object()])
def test_hooks_never_raise_on_garbage_turn(tmp_path, bad):
    runtime = make_runtime(tmp_path)

    runtime.on_turn_start(bad)
    assert runtime.dynamic_blocks(bad) == ()
    runtime.note_hits(bad, bad)
    assert runtime.exposed()["counters"]["submitted"] == 0


def test_runtime_without_data_dir_still_works(tmp_path):
    future = FakeFuture([item(title="无目录标题")])
    runtime = Runtime(None, DEFAULTS, clock=Clock(), explore=FakeExplorer([future]))
    t = turn("https://a.example/1")

    runtime.on_turn_start(t)
    (placeholder,) = runtime.dynamic_blocks(t)
    assert PENDING_TEXT in placeholder
    assert "无目录标题" not in placeholder

    blocks = followup_blocks(runtime)
    assert len(blocks) == 1
    assert "无目录标题" in blocks[0]
    assert list(tmp_path.iterdir()) == []
