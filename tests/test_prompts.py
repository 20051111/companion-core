"""The purifier prompt lives in exactly one place and is byte-stable (B3.1 v6)."""

import ast
import hashlib
import importlib
import json
from pathlib import Path

import pytest

from app import cli_chat, prompts
from app.config import load_config
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.memory_pager import MemoryPager
from app.rawlog import RawLog
from app.store import Store

EXPECTED_SHA = "b460e427cc9b"
APP_DIR = Path(__file__).resolve().parents[1] / "app"


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _top_level_assignments(path, name):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    targets = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            ids = [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            ids = [node.target.id]
        else:
            continue
        if name in ids:
            targets.append(node)
    return targets


def test_purify_instruction_fingerprint_is_v6():
    assert _sha(prompts.PURIFY_INSTRUCTION) == EXPECTED_SHA
    assert _sha(cli_chat.PURIFY_INSTRUCTION) == EXPECTED_SHA


def test_purify_instruction_defined_once_and_cli_chat_reexports_same_object():
    assert _top_level_assignments(APP_DIR / "cli_chat.py", "PURIFY_INSTRUCTION") == []
    assert len(_top_level_assignments(APP_DIR / "prompts.py", "PURIFY_INSTRUCTION")) == 1
    assert cli_chat.PURIFY_INSTRUCTION is prompts.PURIFY_INSTRUCTION


def test_purify_instruction_invariants():
    text = prompts.PURIFY_INSTRUCTION
    assert isinstance(text, str) and text
    assert text.encode("utf-8")
    assert "```" not in text
    assert "data:" not in text
    assert "base64," not in text
    assert "双方约定要写成「双方约定……」，不要弱化成「用户希望……」。" in text
    assert "严禁记录 [assistant] 的任何表述、承诺、反应或后续行为" in text
    assert "category 只能是" in text
    assert "importance 为 1 到 5 的整数" in text


def test_agy_constants_are_defined_once_and_preserve_v6():
    assert _sha(prompts.PURIFY_INSTRUCTION) == EXPECTED_SHA
    for name in ("PURIFY_INSTRUCTION", "PURIFY_JSON_SCHEMA", "PURIFY_AGY_TAIL"):
        assert len(_top_level_assignments(APP_DIR / "prompts.py", name)) == 1


def test_agy_tail_keeps_tools_disabled_and_output_wrapped():
    tail = prompts.PURIFY_AGY_TAIL
    assert "禁止调用任何工具" in tail
    assert "输出 JSON 对象" in tail
    assert tail not in prompts.PURIFY_INSTRUCTION
    assert json.loads(json.dumps(tail)) == tail


def test_agy_schema_requires_a_facts_object():
    schema = prompts.PURIFY_JSON_SCHEMA
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["facts"]
    facts = schema["properties"]["facts"]
    assert facts["type"] == "array"
    item = facts["items"]
    assert item["type"] == "object"
    assert item["additionalProperties"] is False
    assert item["required"] == ["channel", "fact", "category", "importance", "ts"]
    assert item["properties"] == {
        "channel": {"type": "string", "enum": ["event"]},
        "fact": {"type": "string"},
        "category": {"type": "string", "enum": ["fact", "principle", "lesson"]},
        "importance": {"type": "integer", "minimum": 1, "maximum": 5},
        "ts": {"type": "string"},
    }
    assert json.loads(json.dumps(schema)) == schema


def test_purify_instruction_survives_reload(tmp_path, example_yaml_path):
    assert _sha(importlib.reload(prompts).PURIFY_INSTRUCTION) == EXPECTED_SHA

    cfg = load_config(example_yaml_path, repo_root=tmp_path)
    with Store(tmp_path / "episodic.db", categories=cfg.pager.categories, clock=lambda: 0) as store:
        pager = MemoryPager(
            raw_log=RawLog(tmp_path / "raw_logs.jsonl", clock=lambda: 0), store=store,
            embedder=FakeEmbedder(), client=FakeClient(["[]"]), config=cfg, clock=lambda: 0,
            purify_instruction=prompts.PURIFY_INSTRUCTION,
        )
        assert pager._purify_instruction_sha == EXPECTED_SHA
