"""The purifier prompt lives in exactly one place and is byte-stable (B3.2 v7)."""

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

# C6d① 在「通道补充规则」段内（glossary 格式示例行之前）追加了两条规则：
# 事实/玩笑界限 + 系统占位标记声明，PURIFY_INSTRUCTION 全文指纹随之刷新为实测值。
# v0.3 A1：删除头部与规则段互斥的旧 channel 冲突句（"channel 只允许取值 \"event\"（事件类记忆），
# 每条记忆都必须输出该字段。"），头部与全文指纹同时刷新为实测值；
# 下方 `EXPECTED_SHA != "b460e427cc9b"` 仍成立（全文指纹已不是 v6 头部指纹）。
EXPECTED_SHA = "c36ab20c85cb"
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


def test_purify_instruction_fingerprint_is_v7():
    assert EXPECTED_SHA != "b460e427cc9b"
    assert _sha(prompts.PURIFY_INSTRUCTION) == EXPECTED_SHA
    assert _sha(cli_chat.PURIFY_INSTRUCTION) == EXPECTED_SHA
    # v0.3 A1 补强（不低于原强度）：A1 之后变化的是头部本身，
    # 因此头部指纹也必须不再是 v6 头部指纹，且全文指纹必然不同于头部指纹。
    head, _rules = prompts.PURIFY_INSTRUCTION.split(
        "\n通道补充规则（channel 取值以本段为准）：\n", 1
    )
    assert _sha(head) != "b460e427cc9b"
    assert _sha(head) != EXPECTED_SHA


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


def test_v7_appends_glossary_rules_and_example():
    v6, rules = prompts.PURIFY_INSTRUCTION.split("\n通道补充规则（channel 取值以本段为准）：\n", 1)
    assert _sha(v6) == "a22f30613a99"
    assert 'channel 只允许取值 "event"（一次性情景事实）或 "glossary"' in rules
    assert "glossary 只收录反复出现或需要解释才能听懂的专有说法" in rules
    assert "一次性事件仍走 event" in rules
    assert "term（词条本身，非空字符串）" in rules
    assert "aliases（由非空字符串组成的别名数组，无别名输出 []）" in rules
    assert "definition（定义，非空字符串）" in rules
    assert 'fact 和 ts 字段都留空串 ""；正文由系统拼接生成' in rules
    _, example = rules.split("glossary 格式示例：", 1)
    assert json.loads(example) == [{
        "channel": "glossary",
        "fact": "",
        "category": "fact",
        "importance": 3,
        "ts": "",
        "term": "晨间盘点",
        "aliases": ["盘点"],
        "definition": "用户为每天早晨回顾待办事项的流程起的名字",
    }]


def test_v8_a1_head_no_longer_contradicts_the_channel_rules():
    """v0.3 A1：头部不再出现与「通道补充规则」互斥的旧 channel 句。

    契约：全文只剩规则段那一条 channel 取值规则；收录门槛文案逐字不变；
    glossary 示例仍是规则段末段纯 JSON 且解析结果不变。
    """
    text = prompts.PURIFY_INSTRUCTION
    head, rules = text.split("\n通道补充规则（channel 取值以本段为准）：\n", 1)

    # 冲突句已彻底消失（含其「每条记忆都必须输出该字段」尾巴）。
    assert 'channel 只允许取值 "event"（事件类记忆）' not in text
    assert "每条记忆都必须输出该字段" not in text

    # 全文只允许出现一处 channel 取值规则，且必须落在规则段内。
    assert text.count("channel 只允许取值") == 1
    assert "channel 只允许取值" not in head
    assert 'channel 只允许取值 "event"（一次性情景事实）或 "glossary"' in rules

    # 收录门槛文案逐字不变（不得放宽成鼓励多产出词条）。
    assert "glossary 只收录反复出现或需要解释才能听懂的专有说法" in text
    assert "值得保留的一次性事件仍走 event" in text

    # glossary 示例仍是规则段末段纯 JSON，解析结果不变。
    assert rules.endswith("}]")
    _, example = rules.split("glossary 格式示例：", 1)
    assert json.loads(example) == [{
        "channel": "glossary",
        "fact": "",
        "category": "fact",
        "importance": 3,
        "ts": "",
        "term": "晨间盘点",
        "aliases": ["盘点"],
        "definition": "用户为每天早晨回顾待办事项的流程起的名字",
    }]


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
        "channel": {"type": "string", "enum": ["event", "glossary"]},
        "fact": {"type": "string"},
        "category": {"type": "string", "enum": ["fact", "principle", "lesson"]},
        "importance": {"type": "integer", "minimum": 1, "maximum": 5},
        "ts": {"type": "string"},
        "term": {"type": "string"},
        "aliases": {"type": "array", "items": {"type": "string"}},
        "definition": {"type": "string"},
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
