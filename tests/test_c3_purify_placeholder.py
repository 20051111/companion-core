"""C3：换页提纯原料以「占位 + 短描述」替代媒体原件。

钉死四条：
1. 带 ``media_refs`` 的行在提纯原料里渲染为占位符 + 已有短描述 + 机器生成标注，
   永不夹带原件或 Base64；
2. 归档备份保持对原始行的忠实（只存路径引用），同样不含原件或 Base64；
3. 关闭态（未注入描述日志 / media 关闭 / 无媒体引用）逐字节零变更且零额外 IO；
4. 不影响既有 ``pending_floor``（最早未答行）延后分页判定。
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from app.config import ModHostCfg, load_config
from app.embedder import FakeEmbedder
from app.llm import LLMError
from app.media_descriptions import (
    MACHINE_GENERATED_NOTE,
    NO_DESCRIPTION_MARK,
    PURIFY_MEDIA_PLACEHOLDER,
    MediaDescriptionLog,
)
from app.memory_pager import MemoryPager
from app.rawlog import RawLog
from app.store import Store

PURIFY_INSTR = "test purify instruction"
REF = "media/a.png"


class _CapturingClient:
    name = model = "scripted-fake"

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0
        self.materials: list[str] = []

    def chat(self, *, system_instruction, history, user_text):
        self.calls += 1
        self.materials.append(user_text)
        if self.calls > len(self._responses):
            raise AssertionError("unexpected scripted client call")
        response = self._responses[self.calls - 1]
        if isinstance(response, Exception):
            raise response
        return response


class _CountingDescriptions:
    """描述日志替身：记录查询次数，用于验证关闭态零额外 IO。"""

    def __init__(self, mapping=None):
        self.mapping = dict(mapping or {})
        self.calls = 0
        self.seen: list[tuple[str, ...]] = []

    def lookup_many(self, refs):
        self.calls += 1
        self.seen.append(tuple(refs))
        return {ref: self.mapping[ref] for ref in refs if ref in self.mapping}


class _RaisingDescriptions:
    def __init__(self):
        self.calls = 0

    def lookup_many(self, refs):
        self.calls += 1
        raise RuntimeError("description log unavailable")


def _valid_facts(count=1):
    return json.dumps([
        {"channel": "event", "fact": f"[2020-01-01] user fact {index}", "category": "fact", "importance": 3}
        for index in range(count)
    ])


def _pager(tmp_path, example_yaml_path, *, responses, media_enabled=True, descriptions=None):
    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    cfg = replace(
        cfg,
        paths=replace(cfg.paths, memory_dir=str(tmp_path)),
        media=replace(cfg.media, enabled=media_enabled),
        window=replace(cfg.window, hard_limit_tokens=1, evict_target_tokens=1),
    )
    now = [1765121400]
    raw = RawLog(tmp_path / "raw_logs.jsonl", clock=lambda: now[0])
    store = Store(tmp_path / "episodic.db", categories=cfg.pager.categories, clock=lambda: now[0])
    client = _CapturingClient(responses)
    pager = MemoryPager(
        raw_log=raw, store=store, embedder=FakeEmbedder(dim=8), client=client,
        config=cfg, clock=lambda: now[0], purify_instruction=PURIFY_INSTR,
        sleep=lambda _seconds: None, probe=lambda: True, descriptions=descriptions,
    )
    return now, raw, store, client, pager


def _seed(raw, now, *, with_media=True):
    now[0] += 60
    raw.append("user", "这张图里是什么", media_refs=[REF] if with_media else None)
    now[0] += 60
    raw.append("assistant", "收到")
    now[0] += 60
    raw.append("user", "下一句")
    now[0] += 60
    raw.append("assistant", "好的")
    now[0] += 60
    raw.append("user", "再一句")


def _raw_payloads(raw):
    return [json.loads(line) for line in raw.path.read_text(encoding="utf-8").splitlines()]


def _placeholder_lines(material):
    return [line for line in material.splitlines() if line.startswith(PURIFY_MEDIA_PLACEHOLDER)]


def test_purify_material_replaces_media_with_placeholder_and_description(tmp_path, example_yaml_path):
    log = MediaDescriptionLog(tmp_path, clock=lambda: 1)
    log.append(ref=REF, kind="image", text="一张白底截图")
    now, raw, store, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], descriptions=log,
    )
    with store:
        _seed(raw, now)
        result = pager.evict(force=True)

    assert not result.skipped and result.reason == "ok"
    (material,) = client.materials
    assert "[user] 这张图里是什么" in material
    (line,) = _placeholder_lines(material)
    assert REF in line and "一张白底截图" in line and MACHINE_GENERATED_NOTE in line
    assert "base64" not in material.lower() and "data:" not in material.lower()
    for claim in ("我看了", "我听到了", "已查看"):
        assert claim not in material


def test_purify_material_renders_placeholder_only_without_description(tmp_path, example_yaml_path):
    log = MediaDescriptionLog(tmp_path, clock=lambda: 1)
    now, raw, store, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], descriptions=log,
    )
    with store:
        _seed(raw, now)
        pager.evict(force=True)

    (material,) = client.materials
    (line,) = _placeholder_lines(material)
    assert NO_DESCRIPTION_MARK in line and MACHINE_GENERATED_NOTE in line


def test_pending_drain_reuses_the_same_placeholder(tmp_path, example_yaml_path):
    log = MediaDescriptionLog(tmp_path, clock=lambda: 1)
    log.append(ref=REF, kind="image", text="一张白底截图")
    now, raw, store, client, pager = _pager(
        tmp_path, example_yaml_path,
        responses=[LLMError("offline", kind="auth"), _valid_facts()], descriptions=log,
    )
    with store:
        _seed(raw, now)
        deferred = pager.evict(force=True)
        assert deferred.deferred is True and deferred.reason == "deferred"
        assert pager.pending_count() == 1
        assert pager.drain_pending() == (1, 0)

    assert len(client.materials) == 2
    for material in client.materials:
        assert len(_placeholder_lines(material)) == 1
        assert "一张白底截图" in material


def test_archive_backup_stays_faithful_and_free_of_originals(tmp_path, example_yaml_path):
    log = MediaDescriptionLog(tmp_path, clock=lambda: 1)
    log.append(ref=REF, kind="image", text="一张白底截图")
    now, raw, store, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], descriptions=log,
    )
    with store:
        _seed(raw, now)
        original = _raw_payloads(raw)
        result = pager.evict(force=True)

    blob = Path(result.backup_path).read_text(encoding="utf-8")
    payload = json.loads(blob)
    assert payload["messages"] == original[: result.cut.cut_index]
    assert "base64" not in blob.lower() and "data:" not in blob.lower()
    assert all(isinstance(ref, str) and not ref.startswith("data:") for row in payload["messages"]
               for ref in row["media_refs"])


def test_closed_state_without_description_log_is_byte_identical(tmp_path, example_yaml_path):
    now, raw, store, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], descriptions=None,
    )
    with store:
        _seed(raw, now)
        chunk = raw.active_window(0)[:2]
        expected = "\n".join(f"[{message.role}] {message.text}" for message in chunk)
        assert pager._purify_material(chunk) == expected
        result = pager.evict(force=True)
        evicted = raw.active_window(0)[: result.cut.cut_index]

    assert client.materials[0] == "\n".join(f"[{message.role}] {message.text}" for message in evicted)
    assert PURIFY_MEDIA_PLACEHOLDER not in client.materials[0]
    assert not (tmp_path / "media").exists()  # 关闭态不产生任何额外 IO


def test_media_disabled_ignores_injected_description_log(tmp_path, example_yaml_path):
    descriptions = _CountingDescriptions({REF: "一张白底截图"})
    now, raw, store, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()],
        media_enabled=False, descriptions=descriptions,
    )
    with store:
        _seed(raw, now)
        chunk = raw.active_window(0)[:2]
        assert pager._purify_material(chunk) == "\n".join(
            f"[{message.role}] {message.text}" for message in chunk
        )
        pager.evict(force=True)

    assert descriptions.calls == 0
    assert PURIFY_MEDIA_PLACEHOLDER not in client.materials[0]


def test_chunk_without_media_refs_never_queries_the_log(tmp_path, example_yaml_path):
    descriptions = _CountingDescriptions({REF: "一张白底截图"})
    now, raw, store, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], descriptions=descriptions,
    )
    with store:
        _seed(raw, now, with_media=False)
        pager.evict(force=True)

    assert descriptions.calls == 0
    assert PURIFY_MEDIA_PLACEHOLDER not in client.materials[0]


def test_description_lookup_failure_is_isolated(tmp_path, example_yaml_path):
    descriptions = _RaisingDescriptions()
    now, raw, store, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], descriptions=descriptions,
    )
    with store:
        _seed(raw, now)
        result = pager.evict(force=True)

    assert result.reason == "ok" and descriptions.calls == 1
    (line,) = _placeholder_lines(client.materials[0])
    assert NO_DESCRIPTION_MARK in line


def test_pending_floor_deferral_is_unaffected(tmp_path, example_yaml_path):
    descriptions = _CountingDescriptions({REF: "一张白底截图"})
    now, raw, store, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], descriptions=descriptions,
    )
    with store:
        _seed(raw, now)
        # This case pins the OPEN-host deferral contract; closed hosts are covered separately.
        pager._config = replace(
            pager._config,
            mod_host=ModHostCfg(enabled=True, gate_enabled=True, inject_enabled=True),
        )
        pager._cursor_and_pending_floor = lambda: (0, 1)
        result = pager.evict(force=True)

        assert result.skipped is True and result.reason == "pending_floor"
        assert result.backup_path is None and client.calls == 0
        assert descriptions.calls == 0
        assert not (tmp_path / "archive").exists()
        assert store.get_active_cursor() == 0


def test_placeholder_count_matches_media_references(tmp_path, example_yaml_path):
    descriptions = _CountingDescriptions({REF: "一张白底截图"})
    now, raw, store, client, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], descriptions=descriptions,
    )
    with store:
        now[0] += 60
        raw.append("user", "两张图", media_refs=[REF, "media/b.png"])
        now[0] += 60
        raw.append("assistant", "收到")
        now[0] += 60
        raw.append("user", "下一句")
        now[0] += 60
        raw.append("assistant", "好的")
        now[0] += 60
        raw.append("user", "再一句")
        chunk = raw.active_window(0)[:2]
        material = pager._purify_material(chunk)

    assert descriptions.calls == 1
    assert descriptions.seen == [(REF, "media/b.png")]
    lines = _placeholder_lines(material)
    assert len(lines) == 2
    assert REF in lines[0] and "media/b.png" not in lines[0]
    assert "media/b.png" in lines[1] and REF not in lines[1]
    assert "一张白底截图" in lines[0] and NO_DESCRIPTION_MARK in lines[1]


@pytest.mark.parametrize("role", ["user", "assistant"])
def test_placeholder_is_rendered_for_any_role(tmp_path, example_yaml_path, role):
    from app.rawlog import RawMessage

    descriptions = _CountingDescriptions({REF: "一张白底截图"})
    _, _, store, _, pager = _pager(
        tmp_path, example_yaml_path, responses=[_valid_facts()], descriptions=descriptions,
    )
    with store:
        chunk = [RawMessage(1, 100, role, "带附件的一行", (REF,))]
        material = pager._purify_material(chunk)

    assert f"[{role}] 带附件的一行" in material
    assert len(_placeholder_lines(material)) == 1
