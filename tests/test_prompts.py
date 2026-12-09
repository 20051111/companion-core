"""The purifier prompt lives in exactly one place and is byte-stable (S5.27 v5)."""

import ast
import hashlib
import importlib
from pathlib import Path

import pytest

from app import cli_chat, prompts
from app.config import load_config
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.memory_pager import MemoryPager
from app.rawlog import RawLog
from app.store import Store

EXPECTED_SHA = "13649610bc7a"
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


def test_purify_instruction_fingerprint_is_v5():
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
