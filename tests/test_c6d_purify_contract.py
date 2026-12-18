"""C6d① 提纯契约加固：事实/玩笑区分 + 系统占位标记排除。

钉死本 Stage 的契约（全部离线、tmp_path、零网络 / 零 LLM / 零 embedding）：

1. ``PURIFY_INSTRUCTION`` 在「通道补充规则」段内显式区分客观事实与玩笑/假设/随口愿望，
   且要求不确定时按丢弃处理；
2. 显式声明 ``[QQ表情]``、历史媒体占位符、语音占位符、提纯媒体占位符与带「机器生成，非原文」
   标注的短描述行都是系统标记，不得当作用户真实话语入库；
3. 回归不变量：v6 头部逐字节不变、glossary 示例仍是末段纯 JSON、cli_chat 复用同一对象、
   PURIFY_AGY_TAIL 不内联、提示词不含代码围栏与 Base64 形态；
4. 关闭态零变更：把新指令注入 MemoryPager 后，主对话 system_instruction 与 raw_logs
   追加序列与「注入一条无关指令」的基线逐字节一致。

本文件不修改、不依赖 tests/test_prompts.py 的 EXPECTED_SHA（指纹由那个文件单独钉死）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace

from app import cli_chat, prompts
from app.config import load_config
from app.context_builder import ContextBuilder
from app.core import CompanionCore
from app.embedder import FakeEmbedder
from app.llm import FakeClient
from app.media import (
    AUDIO_UNAVAILABLE_PLACEHOLDER,
    HISTORY_MEDIA_PLACEHOLDER,
    QQ_FACE_PLACEHOLDER,
)
from app.media_descriptions import MACHINE_GENERATED_NOTE, PURIFY_MEDIA_PLACEHOLDER
from app.memory_pager import MemoryPager
from app.rawlog import RawLog
from app.retrieval import Retriever
from app.store import Store

# v0.3 A1：头部删除与规则段互斥的旧 channel 冲突句后，头部指纹由 b460e427cc9b 刷新为实测值
# a22f30613a99（契约更新，仍为硬编码等值断言）。
V6_HEAD_SHA = "a22f30613a99"
CHANNEL_SPLIT = "\n通道补充规则（channel 取值以本段为准）：\n"
GLOSSARY_EXAMPLE_MARK = "glossary 格式示例："

EXPECTED_GLOSSARY_EXAMPLE = [{
    "channel": "glossary",
    "fact": "",
    "category": "fact",
    "importance": 3,
    "ts": "",
    "term": "晨间盘点",
    "aliases": ["盘点"],
    "definition": "用户为每天早晨回顾待办事项的流程起的名字",
}]

# 关闭态对照用的无关提纯指令：与真实指令长度差很多，用于证明注入内容不影响主链路。
BASELINE_PURIFY_INSTRUCTION = "基线提纯指令（与主链路无关）"

NOW = 1765121400


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _clock() -> int:
    return NOW


def _channel_rules() -> str:
    """「通道补充规则」段全文（不含 v6 头部）。"""
    _head, rules = prompts.PURIFY_INSTRUCTION.split(CHANNEL_SPLIT, 1)
    return rules


# --------------------------------------------------------------------------- #
# 1) 事实 / 玩笑 / 假设 / 愿望剔除
# --------------------------------------------------------------------------- #


def test_fact_vs_joke_rule_lives_in_channel_supplement():
    rules = _channel_rules()
    assert "事实与玩笑的界限" in rules
    assert "只有 [user] 亲口确认的客观事实与长期偏好可以入库" in rules
    assert "玩笑、假设、反讽、角色扮演" in rules
    assert "随口愿望" in rules
    assert "并未发生的设想" in rules
    assert "一律丢弃，严禁改写成事实" in rules


def test_uncertain_joke_must_be_discarded():
    rules = _channel_rules()
    assert "无法确定是不是玩笑时按丢弃处理" in rules
    assert "宁缺毋滥" in rules


# --------------------------------------------------------------------------- #
# 2) 系统占位标记不是用户话语
# --------------------------------------------------------------------------- #


def test_placeholder_markers_are_declared_as_system_markers():
    text = prompts.PURIFY_INSTRUCTION
    for marker in (
        QQ_FACE_PLACEHOLDER,
        HISTORY_MEDIA_PLACEHOLDER,
        AUDIO_UNAVAILABLE_PLACEHOLDER,
        PURIFY_MEDIA_PLACEHOLDER,
        MACHINE_GENERATED_NOTE,
    ):
        assert marker in text, f"提纯指令必须点名系统标记：{marker}"


def test_placeholder_markers_are_not_user_speech():
    rules = _channel_rules()
    assert "系统占位标记不是用户话语" in rules
    assert "任何带「机器生成，非原文」标注的短描述行" in rules
    assert "都是系统自动插入的占位标记，不是用户真实话语" in rules
    assert "严禁据此生成任何用户事实或偏好" in rules


def test_new_rules_precede_the_glossary_example():
    """两块新规则必须落在 glossary 示例行之前，示例仍是末段。"""
    rules = _channel_rules()
    example_at = rules.index(GLOSSARY_EXAMPLE_MARK)
    assert rules.index("事实与玩笑的界限") < example_at
    assert rules.index("系统占位标记不是用户话语") < example_at


# --------------------------------------------------------------------------- #
# 3) 回归不变量
# --------------------------------------------------------------------------- #


def test_head_has_no_conflicting_channel_rule():
    """v0.3 A1：头部不得再出现与规则段互斥的旧 channel 句。"""
    text = prompts.PURIFY_INSTRUCTION
    head, rules = text.split(CHANNEL_SPLIT, 1)
    assert 'channel 只允许取值 "event"（事件类记忆）' not in text
    assert "每条记忆都必须输出该字段" not in text
    assert "channel 只允许取值" not in head
    assert rules.count("channel 只允许取值") == 1
    assert "glossary 只收录反复出现或需要解释才能听懂的专有说法" in text
    assert "值得保留的一次性事件仍走 event" in text


def test_v6_head_stays_byte_identical():
    head, rules = prompts.PURIFY_INSTRUCTION.split(CHANNEL_SPLIT, 1)
    assert _sha(head) == V6_HEAD_SHA
    assert rules


def test_glossary_example_is_still_the_last_pure_json_segment():
    rules = _channel_rules()
    _before, example = rules.split(GLOSSARY_EXAMPLE_MARK, 1)
    assert json.loads(example) == EXPECTED_GLOSSARY_EXAMPLE


def test_cli_chat_reexports_the_same_object_and_tail_stays_out():
    assert cli_chat.PURIFY_INSTRUCTION is prompts.PURIFY_INSTRUCTION
    assert prompts.PURIFY_AGY_TAIL not in prompts.PURIFY_INSTRUCTION


def test_prompt_carries_no_fences_or_base64_shapes():
    text = prompts.PURIFY_INSTRUCTION
    assert "```" not in text
    assert "data:" not in text
    assert "base64," not in text


# --------------------------------------------------------------------------- #
# 4) 关闭态零变更：注入新指令不影响主对话提示词与 raw_logs
# --------------------------------------------------------------------------- #


def _build_core(root, example_yaml_path, purify_instruction: str):
    profiles = root / "profiles"
    profiles.mkdir(parents=True)
    (profiles / "SOUL.md").write_text("静态角色", encoding="utf-8")
    (profiles / "USER.md").write_text("静态档案", encoding="utf-8")
    cfg = load_config(example_yaml_path, repo_root=root)
    # 关闭态：主对话 Thinking 关闭，四层护栏整体旁路。
    cfg = replace(cfg, models=replace(cfg.models, main_chat_thinking_effort="none"))
    raw_log = RawLog(profiles / "raw_logs.jsonl", clock=_clock)
    store = Store(root / "episodic.db", categories=cfg.pager.categories, clock=_clock)
    retriever = Retriever(
        store=store, embedder=FakeEmbedder(8), retrieval_cfg=cfg.retrieval, clock=_clock,
    )
    context_builder = ContextBuilder(
        raw_log=raw_log, store=store, retriever=retriever, memory_dir=profiles,
        timezone_name=cfg.timezone, clock=_clock, media_placeholder=cfg.media.enabled,
    )
    pager = MemoryPager(
        raw_log=raw_log, store=store, embedder=FakeEmbedder(8), client=FakeClient(["[]"]),
        config=cfg, clock=_clock, purify_instruction=purify_instruction,
    )
    core = CompanionCore(
        config=cfg, raw_log=raw_log, store=store, retriever=retriever,
        context_builder=context_builder, client=FakeClient(["ok"]), pager=pager,
        purify_client=FakeClient(["[]"]), clock=_clock,
    )
    return core, pager, store


def _rows(core):
    return [(row.role, row.text, row.media_refs) for row in core.raw_log.read_all()]


def test_injected_purify_instruction_does_not_touch_the_main_chain(tmp_path, example_yaml_path):
    baseline_core, _baseline_pager, baseline_store = _build_core(
        tmp_path / "baseline", example_yaml_path, BASELINE_PURIFY_INSTRUCTION,
    )
    core, pager, store = _build_core(
        tmp_path / "c6d", example_yaml_path, prompts.PURIFY_INSTRUCTION,
    )
    try:
        assert baseline_core.handle_turn("你好") == ["ok"]
        assert core.handle_turn("你好") == ["ok"]

        # 提纯指令只在后台通道生效：主对话 system_instruction / history / user_text 逐字节一致。
        assert core.client.call_log == baseline_core.client.call_log
        (system_instruction, _history, _user_text), = core.client.call_log
        assert prompts.PURIFY_INSTRUCTION not in system_instruction
        assert "事实与玩笑的界限" not in system_instruction

        # raw_logs 追加序列与落盘字节完全一致。
        assert _rows(core) == [("user", "你好", ()), ("assistant", "ok", ())]
        assert _rows(core) == _rows(baseline_core)
        assert core.raw_log.path.read_bytes() == baseline_core.raw_log.path.read_bytes()

        # pager 侧指纹与 prompts 一致（后台通道确实拿到了新指令）。
        assert pager._purify_instruction_sha == _sha(prompts.PURIFY_INSTRUCTION)
    finally:
        store.close()
        baseline_store.close()
