"""Offline acceptance tests for the emoji_tone mod (M0 basic tier).

Everything runs offline: ``tmp_path`` sandboxes, fake peers and ``FakeClient`` only. No real
network, no real LLM, no embedding model, and no Git / subprocess calls. ``app/**`` zero-diff is
confirmed by the final independent diff review, not from inside this file.
"""
from __future__ import annotations

import ast
import importlib
import logging
import re
import sys
from dataclasses import replace
from pathlib import Path
from shutil import copytree, ignore_patterns
from typing import Any, Iterator

import pytest
import yaml

from app.config import load_config
from app.mod_host import MAX_DYNAMIC_BLOCK_CHARS, ModHost, TurnInfo
from app.session import TurnCoordinator
from mods import emoji_tone
from mods.emoji_tone import EmojiTone
from mods.emoji_tone import params as emoji_params
from tests.test_session import _build_core, _wait_for

REPO = Path(__file__).resolve().parents[1]
MOD_DIR = REPO / "mods/emoji_tone"
MOD_FILES = ("__init__.py", "params.py")
TURN = TurnInfo((1,), "客观输入", 10_000)
DEFAULTS = emoji_params.DEFAULTS
PACE = {"rare": "极少点缀", "moderate": "适中", "lively": "偏活泼"}
GUARDRAIL_WORDS = ("严肃", "沉重", "安抚", "不用任何 emoji")
ANTI_SPAM_WORDS = ("不是每条都要带", "客服", "微商")
# The mod must stay a pure dynamic-region hint: no state, no event, no command, no outbound.
FORBIDDEN_MODULE_ATTRS = (
    "exposed_state", "on_event", "on_turn_start", "on_turn_end", "poll_outbound", "scheduled_jobs",
    "gate_signal", "bind_view", "bind_background_client", "publish", "admin_command",
    "register_command", "on_command", "handle_command", "commands", "COMMANDS",
)
FORBIDDEN_ATTRIBUTES = frozenset({
    "chat", "chat_rich", "urlopen", "socket", "requests", "publish", "exposed_state", "on_event",
    "system_state", "active_window", "last_recalled", "import_module", "popen", "system",
})
ALLOWED_TOP_LEVEL_IMPORTS = frozenset({
    "__future__", "logging", "os", "tempfile", "unicodedata", "dataclasses", "pathlib", "yaml",
})


@pytest.fixture(autouse=True)
def _reset_module_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emoji_tone, "_instance", None)
    monkeypatch.setattr(emoji_tone, "_peer", None)


class FakePeer:
    """Stand-in for the host ``Peer`` handle: ``peer_state`` is the only attribute that exists."""

    __slots__ = ("states", "fail", "calls")

    def __init__(self, states: dict[str, Any] | None = None, fail: tuple[str, ...] = ()) -> None:
        self.states = dict(states or {})
        self.fail = set(fail)
        self.calls: list[str] = []

    def peer_state(self, name: str) -> Any:
        self.calls.append(name)
        if name in self.fail:
            raise RuntimeError("peer state unavailable")
        return self.states.get(name, {})


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno == logging.WARNING]


def _errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


def _tier(blocks: tuple[str, ...]) -> str:
    """Recover the effective tier from the rendered hint; ``off`` means plain text only."""
    if not blocks:
        return "off"
    assert len(blocks) == 1, blocks
    for tier, word in PACE.items():
        if word in blocks[0]:
            return tier
    raise AssertionError(f"no known tier in block: {blocks[0]!r}")


def _params(frequency: str = "moderate", max_per_reply: int = 3, **overrides: Any) -> emoji_params.Params:
    return replace(DEFAULTS, frequency=frequency, max_per_reply=max_per_reply, **overrides)


# --------------------------------------------------------------------------- declaration template


def test_example_declaration_is_disabled_and_minimal() -> None:
    text = (REPO / "config/mods/emoji_tone.example.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    # The host rejects unknown declaration fields, so the template may only carry identity + switch.
    assert data == {"enabled": False, "module": "mods.emoji_tone"}
    assert "modsdata/emoji_tone/params.yaml" in text


# ------------------------------------------------------------------------------------- params


def test_missing_params_writes_commented_template(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "modsdata/emoji_tone/params.yaml"
    assert emoji_params.load_params(path) == DEFAULTS
    text = path.read_text(encoding="utf-8")
    assert yaml.safe_load(text) == {"frequency": "rare", "max_per_reply": 1, "style": "自然克制", "blacklist": []}
    assert len(text.encode("utf-8")) < 2048
    # Atomic write: only the final file survives, no temporary leftovers.
    assert list(path.parent.iterdir()) == [path]

    expected_defaults = {"frequency": "rare", "max_per_reply": "1", "style": "自然克制", "blacklist": "空"}
    lines = text.splitlines()
    settings = [(index, line) for index, line in enumerate(lines) if line and not line.startswith("#")]
    assert [line.split(":", 1)[0] for _, line in settings] == list(expected_defaults)
    for index, line in settings:
        key = line.split(":", 1)[0]
        comment = lines[index - 1]
        assert comment.startswith("# ") and re.search(r"[\u4e00-\u9fff]", comment)
        assert comment.endswith(f"（默认 {expected_defaults[key]}）")
    assert _warnings(caplog) == []


def test_generated_template_round_trips_without_warnings(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "modsdata/emoji_tone/params.yaml"
    assert emoji_params.load_params(path) == DEFAULTS
    caplog.clear()
    assert emoji_params.load_params(path) == DEFAULTS
    assert _warnings(caplog) == []
    assert list(path.parent.iterdir()) == [path]


def test_unknown_key_is_ignored_with_one_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "params.yaml"
    path.write_text("frequency: moderate\nunknown_setting: secret-value\n", encoding="utf-8")
    assert emoji_params.load_params(path) == replace(DEFAULTS, frequency="moderate")
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "unknown_setting" in warnings[0].getMessage()
    assert "secret-value" not in caplog.text


@pytest.mark.parametrize(("line", "key"), [
    ("frequency: 热闹", "frequency"),
    ("frequency: 3", "frequency"),
    ("frequency: true", "frequency"),
    ("max_per_reply: true", "max_per_reply"),
    ("max_per_reply: 4", "max_per_reply"),
    ("max_per_reply: -1", "max_per_reply"),
    ("max_per_reply: 1.5", "max_per_reply"),
    ("style: ''", "style"),
    ("style: " + "字" * (emoji_params.STYLE_MAX_CHARS + 1), "style"),
    ("blacklist: 单一", "blacklist"),
    ("blacklist: ['']", "blacklist"),
    ("blacklist: [1]", "blacklist"),
    ("blacklist: [" + ", ".join(["x"] * (emoji_params.BLACKLIST_MAX_ITEMS + 1)) + "]", "blacklist"),
    ("blacklist: ['" + "字" * (emoji_params.BLACKLIST_ITEM_MAX_CHARS + 1) + "']", "blacklist"),
])
def test_invalid_value_falls_back_to_its_default(tmp_path: Path, caplog: pytest.LogCaptureFixture,
                                                  line: str, key: str) -> None:
    path = tmp_path / "params.yaml"
    path.write_text(line + "\n", encoding="utf-8")
    assert emoji_params.load_params(path) == DEFAULTS
    warnings = _warnings(caplog)
    assert len(warnings) == 1, [record.getMessage() for record in warnings]
    message = warnings[0].getMessage()
    assert key in message and "expected" in message


@pytest.mark.parametrize(("line", "expected"), [
    ("frequency: off", replace(DEFAULTS, frequency="off")),
    ('frequency: "off"', replace(DEFAULTS, frequency="off")),
    ("frequency: rare", replace(DEFAULTS, frequency="rare")),
    ("frequency: moderate", replace(DEFAULTS, frequency="moderate")),
    ("frequency: lively", replace(DEFAULTS, frequency="lively")),
    ("max_per_reply: 0", replace(DEFAULTS, max_per_reply=0)),
    ("max_per_reply: 3", replace(DEFAULTS, max_per_reply=3)),
    ("style: " + "字" * emoji_params.STYLE_MAX_CHARS, replace(DEFAULTS, style="字" * emoji_params.STYLE_MAX_CHARS)),
    ("style: '  自然克制  '", replace(DEFAULTS, style="自然克制")),
    ("blacklist: [" + ", ".join(["禁"] * emoji_params.BLACKLIST_MAX_ITEMS) + "]",
     replace(DEFAULTS, blacklist=tuple(["禁"] * emoji_params.BLACKLIST_MAX_ITEMS))),
])
def test_boundary_values_are_accepted(tmp_path: Path, caplog: pytest.LogCaptureFixture,
                                      line: str, expected: emoji_params.Params) -> None:
    path = tmp_path / "params.yaml"
    path.write_text(line + "\n", encoding="utf-8")
    assert emoji_params.load_params(path) == expected
    assert _warnings(caplog) == []


@pytest.mark.parametrize("raw", [
    b"\xff", b"[malformed-secret", b"[foo]", b"", b"bad: !!bool malformed-secret", b"- 1\n- 2\n",
])
def test_corrupt_document_is_preserved(tmp_path: Path, caplog: pytest.LogCaptureFixture, raw: bytes) -> None:
    path = tmp_path / "params.yaml"
    path.write_bytes(raw)
    assert emoji_params.load_params(path) == DEFAULTS
    assert path.read_bytes() == raw
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert warnings[0].exc_info is None
    assert "malformed-secret" not in caplog.text


def test_invalid_path_type_degrades_to_defaults(caplog: pytest.LogCaptureFixture) -> None:
    assert emoji_params.load_params(None) == DEFAULTS  # type: ignore[arg-type]
    assert len(_warnings(caplog)) == 1


def test_template_write_failure_degrades(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                         caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "modsdata/emoji_tone/params.yaml"

    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("sensitive filesystem details")

    with monkeypatch.context() as patch:
        patch.setattr(emoji_params.os, "replace", fail)
        assert emoji_params.load_params(path) == DEFAULTS
    remaining = list(path.parent.iterdir()) if path.parent.exists() else []
    assert remaining == [] and not path.exists()
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "sensitive filesystem details" not in caplog.text


# ------------------------------------------------------------------------- tiers and guardrails


@pytest.mark.parametrize("params", [
    replace(DEFAULTS, frequency="off"),
    replace(DEFAULTS, max_per_reply=0),
    replace(DEFAULTS, frequency="off", max_per_reply=3),
    replace(DEFAULTS, frequency="lively", max_per_reply=0),
])
def test_off_tier_and_zero_ceiling_inject_nothing(params: emoji_params.Params) -> None:
    assert EmojiTone(params).dynamic_blocks(TURN) == ()
    assert emoji_tone.render_block(params, "lively") is None


def test_unknown_frequency_is_treated_as_off() -> None:
    # 防御式守卫：档位非法时一个块都不注入，主链路保持纯文字基线。
    assert EmojiTone(replace(DEFAULTS, frequency="热闹", max_per_reply=3)).dynamic_blocks(TURN) == ()


@pytest.mark.parametrize(("frequency", "max_per_reply", "ceiling"), [
    ("rare", 1, 1), ("rare", 3, 1),
    ("moderate", 3, 2), ("moderate", 1, 1),
    ("lively", 3, 3), ("lively", 2, 2), ("lively", 1, 1),
])
def test_per_reply_ceiling_follows_tier_and_user_cap(frequency: str, max_per_reply: int, ceiling: int) -> None:
    block, = EmojiTone(_params(frequency, max_per_reply)).dynamic_blocks(TURN)
    assert PACE[frequency] in block
    assert f"单条回复最多 {ceiling} 个" in block


def test_block_format_style_and_blacklist() -> None:
    params = _params("moderate", 2, style="自然克制", blacklist=("😂", "🥺"))
    block, = EmojiTone(params).dynamic_blocks(TURN)
    assert block.startswith("<emoji_tone>\n") and block.endswith("\n</emoji_tone>")
    assert block.count("<emoji_tone>") == 1 and block.count("</emoji_tone>") == 1
    assert "风格：自然克制。" in block
    assert "这些 emoji 不要用：😂🥺。" in block
    for word in GUARDRAIL_WORDS + ANTI_SPAM_WORDS:
        assert word in block, word
    # 零虚构：提示只讲表达策略，不写第二人称心理或编造的线下经历。
    assert not re.search(r"你|我", block)


def test_empty_blacklist_adds_no_forbidden_line() -> None:
    block, = EmojiTone(_params("rare", 1)).dynamic_blocks(TURN)
    assert "这些 emoji 不要用" not in block
    for word in GUARDRAIL_WORDS:
        assert word in block, word


def test_guardrail_is_fixed_in_every_tier() -> None:
    for frequency in ("rare", "moderate", "lively"):
        block, = EmojiTone(_params(frequency, 3)).dynamic_blocks(TURN)
        for word in GUARDRAIL_WORDS + ANTI_SPAM_WORDS:
            assert word in block, (frequency, word)


def test_block_is_deterministic_and_turn_independent() -> None:
    params = _params("lively", 3, blacklist=("😂",))
    mod = EmojiTone(params, FakePeer({"mood_climate": {"mood": "偏暖"},
                                       "sleep_rhythm": {"state": "WINDING_DOWN"}}))
    first = mod.dynamic_blocks(TURN)
    assert first == mod.dynamic_blocks(TURN)
    assert mod.dynamic_blocks(TurnInfo((7,), "完全不同的输入文本", 99)) == first
    assert TURN.text not in first[0] and "完全不同的输入文本" not in first[0]


def test_longest_legal_configuration_stays_within_host_limit() -> None:
    params = replace(
        DEFAULTS,
        frequency="lively",
        max_per_reply=3,
        style="字" * emoji_params.STYLE_MAX_CHARS,
        blacklist=tuple("禁" * emoji_params.BLACKLIST_ITEM_MAX_CHARS
                        for _ in range(emoji_params.BLACKLIST_MAX_ITEMS)),
    )
    peer = FakePeer({"sleep_rhythm": {"state": "WINDING_DOWN"}})
    block, = EmojiTone(params, peer).dynamic_blocks(TURN)
    assert 0 < len(block) <= emoji_tone.MAX_BLOCK_CHARS
    assert emoji_tone.MAX_BLOCK_CHARS == MAX_DYNAMIC_BLOCK_CHARS == 2000


def test_instance_exposes_no_state_of_its_own() -> None:
    mod = EmojiTone(DEFAULTS)
    assert EmojiTone.__slots__ == ("params", "_peer")
    for name in ("state", "exposed_state", "publish", "peer_state", "current_state"):
        assert not hasattr(mod, name), name


# ------------------------------------------------------------------------ optional peer linkage


@pytest.mark.parametrize(("state", "frequency", "expected"), [
    ({}, "moderate", "moderate"),
    ({"mood": "偏暖"}, "moderate", "lively"),
    ({"mood": "warm"}, "moderate", "lively"),
    ({"mood": "平"}, "moderate", "moderate"),
    ({"mood": "平稳"}, "moderate", "moderate"),
    ({"mood": "偏闷"}, "moderate", "rare"),
    ({"mood": "gloomy"}, "moderate", "rare"),
    ({"clinginess": "贴近"}, "moderate", "lively"),
    ({"clinginess": "高粘人"}, "moderate", "lively"),
    ({"clinginess": "常态"}, "moderate", "moderate"),
    ({"clinginess": "收着"}, "moderate", "rare"),
    ({"clinginess": "低粘人"}, "moderate", "rare"),
    # 冲突时抑制优先：闷 / 收着 压过 暖 / 贴近。
    ({"mood": "偏闷", "clinginess": "贴近"}, "moderate", "rare"),
    ({"mood": "偏暖", "clinginess": "收着"}, "moderate", "rare"),
    # 数值轴不参与判定，缺失或空白字段一律按基础档。
    ({"mood": 0.9, "clinginess": 0.1}, "moderate", "moderate"),
    ({"mood": "", "clinginess": "   "}, "moderate", "moderate"),
    ({"mood": None}, "moderate", "moderate"),
    ({"other": "偏暖"}, "moderate", "moderate"),
])
def test_mood_posture_steps_the_base_tier(state: dict, frequency: str, expected: str) -> None:
    peer = FakePeer({"mood_climate": state})
    blocks = EmojiTone(_params(frequency), peer).dynamic_blocks(TURN)
    assert _tier(blocks) == expected
    assert peer.calls == ["mood_climate", "sleep_rhythm"]


@pytest.mark.parametrize(("frequency", "state", "expected"), [
    ("rare", {"mood": "偏暖"}, "moderate"),
    ("lively", {"mood": "偏暖"}, "lively"),
    ("rare", {"mood": "偏闷"}, "off"),
    ("rare", {"clinginess": "收着"}, "off"),
    ("moderate", {"mood": "偏闷"}, "rare"),
    ("off", {"mood": "偏暖"}, "off"),
])
def test_tier_stepping_is_clamped_and_never_revives_off(frequency: str, state: dict, expected: str) -> None:
    peer = FakePeer({"mood_climate": state})
    assert _tier(EmojiTone(_params(frequency), peer).dynamic_blocks(TURN)) == expected


def test_peer_never_raises_the_user_ceiling() -> None:
    peer = FakePeer({"mood_climate": {"mood": "偏暖", "clinginess": "贴近"}})
    block, = EmojiTone(_params("moderate", 1), peer).dynamic_blocks(TURN)
    assert _tier((block,)) == "lively"
    assert "单条回复最多 1 个" in block


@pytest.mark.parametrize("value", ["WINDING_DOWN", "winding_down", "  WINDING_DOWN  "])
def test_winding_down_softens_without_excited_emoji(value: str) -> None:
    peer = FakePeer({"sleep_rhythm": {"state": value}})
    block, = EmojiTone(_params("moderate"), peer).dynamic_blocks(TURN)
    assert "放轻" in block and "不要亢奋" in block


@pytest.mark.parametrize("state", [{}, {"state": "AWAKE"}, {"state": "sleeping"}, {"state": ""}, {"state": 3}])
def test_other_sleep_states_leave_the_block_untouched(state: dict) -> None:
    plain = EmojiTone(_params("moderate")).dynamic_blocks(TURN)
    assert "放轻" not in plain[0]
    assert EmojiTone(_params("moderate"), FakePeer({"sleep_rhythm": state})).dynamic_blocks(TURN) == plain


def test_suppression_wins_over_winding_down() -> None:
    peer = FakePeer({"mood_climate": {"mood": "偏闷"}, "sleep_rhythm": {"state": "WINDING_DOWN"}})
    assert EmojiTone(_params("rare"), peer).dynamic_blocks(TURN) == ()


def test_winding_down_combines_with_a_warmer_tier() -> None:
    peer = FakePeer({"mood_climate": {"mood": "偏暖"}, "sleep_rhythm": {"state": "WINDING_DOWN"}})
    block, = EmojiTone(_params("rare"), peer).dynamic_blocks(TURN)
    assert _tier((block,)) == "moderate" and "放轻" in block


def test_missing_peer_runs_on_the_base_tier() -> None:
    mod = EmojiTone(_params("moderate"))
    mod.bind_peer(None)
    assert _tier(mod.dynamic_blocks(TURN)) == "moderate"


@pytest.mark.parametrize("value", ["not-a-dict", None, 42, ["偏暖"]])
def test_non_dict_peer_state_falls_back_to_the_base_tier(value: Any, caplog: pytest.LogCaptureFixture) -> None:
    peer = FakePeer({"mood_climate": value, "sleep_rhythm": value})
    assert EmojiTone(_params("moderate"), peer).dynamic_blocks(TURN) == EmojiTone(_params("moderate")).dynamic_blocks(TURN)
    assert _warnings(caplog) == []


def test_mood_peer_failure_keeps_sleep_linkage(caplog: pytest.LogCaptureFixture) -> None:
    peer = FakePeer({"mood_climate": {"mood": "偏暖"}, "sleep_rhythm": {"state": "WINDING_DOWN"}},
                    fail=("mood_climate",))
    block, = EmojiTone(_params("moderate"), peer).dynamic_blocks(TURN)
    assert _tier((block,)) == "moderate" and "放轻" in block
    assert peer.calls == ["mood_climate", "sleep_rhythm"]
    warnings = _warnings(caplog)
    assert len(warnings) == 1 and "mood_climate" in warnings[0].getMessage()


def test_sleep_peer_failure_keeps_mood_linkage(caplog: pytest.LogCaptureFixture) -> None:
    peer = FakePeer({"mood_climate": {"mood": "偏暖"}, "sleep_rhythm": {"state": "WINDING_DOWN"}},
                    fail=("sleep_rhythm",))
    block, = EmojiTone(_params("moderate"), peer).dynamic_blocks(TURN)
    assert _tier((block,)) == "lively" and "放轻" not in block
    warnings = _warnings(caplog)
    assert len(warnings) == 1 and "sleep_rhythm" in warnings[0].getMessage()


# --------------------------------------------------------------------------- module lifecycle


def test_start_reads_params_and_restart_applies_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emoji_tone, "find_repo_root", lambda _source: tmp_path)
    path = tmp_path / "modsdata/emoji_tone/params.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("frequency: moderate\nmax_per_reply: 2\n", encoding="utf-8")

    emoji_tone.on_process_start()
    first = emoji_tone.dynamic_blocks(TURN)
    assert _tier(first) == "moderate"
    assert emoji_tone._instance.params == replace(DEFAULTS, frequency="moderate", max_per_reply=2)

    path.write_text("frequency: off\n", encoding="utf-8")
    assert emoji_tone.dynamic_blocks(TURN) == first  # 参数只在启动时读取，不热重载
    emoji_tone.on_process_start()
    assert emoji_tone.dynamic_blocks(TURN) == ()  # 重启后新参数生效
    emoji_tone.on_process_stop()
    assert emoji_tone.dynamic_blocks(TURN) == ()


def test_start_generates_template_when_params_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emoji_tone, "find_repo_root", lambda _source: tmp_path)
    emoji_tone.on_process_start()
    path = tmp_path / "modsdata/emoji_tone/params.yaml"
    assert path.is_file() and list(path.parent.iterdir()) == [path]
    assert emoji_tone._instance.params == DEFAULTS
    assert _tier(emoji_tone.dynamic_blocks(TURN)) == "rare"


def test_start_survives_corrupt_params(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                       caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(emoji_tone, "find_repo_root", lambda _source: tmp_path)
    path = tmp_path / "modsdata/emoji_tone/params.yaml"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"[broken-secret")
    emoji_tone.on_process_start()
    assert emoji_tone._instance.params == DEFAULTS
    assert _tier(emoji_tone.dynamic_blocks(TURN)) == "rare"
    assert "broken-secret" not in caplog.text


def test_start_failure_leaves_the_module_inactive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(emoji_tone, "find_repo_root", lambda _source: tmp_path)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("test start failure")

    monkeypatch.setattr(emoji_tone, "load_params", boom)
    emoji_tone.on_process_start()
    assert emoji_tone._instance is None
    assert emoji_tone.dynamic_blocks(TURN) == ()
    errors = _errors(caplog)
    assert len(errors) == 1 and errors[0].exc_info is not None


def test_missing_repo_root_keeps_the_module_inactive(monkeypatch: pytest.MonkeyPatch,
                                                     caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(emoji_tone, "find_repo_root", lambda _source: None)
    emoji_tone.on_process_start()
    assert emoji_tone._instance is None
    assert emoji_tone.dynamic_blocks(TURN) == ()
    assert len(_warnings(caplog)) == 1


def test_internal_render_failure_returns_no_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(emoji_tone, "find_repo_root", lambda _source: tmp_path)
    emoji_tone.on_process_start()

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("test render failure")

    monkeypatch.setattr(emoji_tone, "render_block", boom)
    assert emoji_tone.dynamic_blocks(TURN) == ()
    errors = _errors(caplog)
    assert len(errors) == 1 and errors[0].exc_info is not None


def test_module_bind_peer_is_consumed_at_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emoji_tone, "find_repo_root", lambda _source: tmp_path)
    peer = FakePeer({"mood_climate": {"mood": "偏暖"}})
    emoji_tone.bind_peer(peer)
    emoji_tone.on_process_start()
    assert _tier(emoji_tone.dynamic_blocks(TURN)) == "moderate"  # rare + 偏暖 → 适中
    assert peer.calls == ["mood_climate", "sleep_rhythm"]
    emoji_tone.bind_peer(None)


# ------------------------------------------------------------------------- static red lines


def test_production_modules_import_nothing_outside_the_mod() -> None:
    for name in MOD_FILES:
        tree = ast.parse((MOD_DIR / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] in ALLOWED_TOP_LEVEL_IMPORTS, (name, alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    assert node.level == 1 and node.module == "params", (name, node.module)
                else:
                    assert (node.module or "").split(".")[0] in ALLOWED_TOP_LEVEL_IMPORTS, (name, node.module)


def test_production_modules_have_no_network_model_or_state_surface() -> None:
    for name in MOD_FILES:
        tree = ast.parse((MOD_DIR / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_ATTRIBUTES, (name, node.attr)
            elif isinstance(node, ast.Name):
                assert node.id not in {"__import__", "eval", "exec", "compile"}, (name, node.id)


def test_module_exposes_no_state_event_or_command_surface() -> None:
    for name in FORBIDDEN_MODULE_ATTRS:
        assert not hasattr(emoji_tone, name), name


def test_cc03_admin_command_is_not_implemented() -> None:
    for name in MOD_FILES:
        tree = ast.parse((MOD_DIR / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not node.value.startswith("/emoji"), (name, node.value)
    design = (MOD_DIR / "DESIGN.md").read_text(encoding="utf-8")
    assert "尚未落地" in design and "未交付" in design


# ----------------------------------------------------------------------- sandbox / real host


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    def names() -> list[str]:
        return [name for name in sys.modules if name == "mods" or name.startswith("mods.")]

    for name in names():
        monkeypatch.delitem(sys.modules, name)
    copytree(MOD_DIR, tmp_path / "mods/emoji_tone", ignore=ignore_patterns("__pycache__"))
    (tmp_path / "ARCHITECTURE.md").touch()
    (tmp_path / "config.example.yaml").write_bytes((REPO / "config.example.yaml").read_bytes())
    yield tmp_path
    for name in names():
        sys.modules.pop(name, None)


def test_import_has_no_runtime_file_io(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("tempfile", "unicodedata", "yaml", "dataclasses", "logging", "pathlib"):
        importlib.import_module(name)
    monkeypatch.syspath_prepend(str(sandbox))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)

    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("runtime file access during import")

    with monkeypatch.context() as check:
        for name in ("open", "read_text", "write_text", "read_bytes", "write_bytes",
                     "mkdir", "is_file", "exists", "resolve"):
            check.setattr(Path, name, unexpected)
        module = importlib.import_module("mods.emoji_tone")
    assert module.dynamic_blocks(TURN) == ()
    assert not (sandbox / "modsdata").exists()


def _host(root: Path, *, enabled: bool = True, host_enabled: bool = True, inject_enabled: bool = True) -> ModHost:
    directory = root / "config/mods"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "emoji_tone.yaml").write_text(
        f"enabled: {str(enabled).lower()}\nmodule: mods.emoji_tone\n", encoding="utf-8")
    cfg = load_config(root / "config.example.yaml", repo_root=root)
    return ModHost(root, replace(cfg, mod_host=replace(
        cfg.mod_host, enabled=host_enabled, inject_enabled=inject_enabled, gate_enabled=True)))


@pytest.mark.parametrize(("host_enabled", "inject_enabled", "mod_enabled", "loaded"), [
    (False, True, True, False),
    (True, False, True, True),
    (True, True, False, False),
    (True, True, True, True),
])
def test_host_switches_gate_loading_and_injection(sandbox: Path, host_enabled: bool, inject_enabled: bool,
                                                   mod_enabled: bool, loaded: bool) -> None:
    host = _host(sandbox, enabled=mod_enabled, host_enabled=host_enabled, inject_enabled=inject_enabled)
    assert ("emoji_tone" in host.mods()) is loaded
    assert ("mods.emoji_tone" in sys.modules) is loaded
    host.call_hook("on_process_start")
    blocks = host.collect_dynamic_blocks(TURN)
    if loaded and inject_enabled:
        assert len(blocks) == 1 and blocks[0].startswith("<emoji_tone>\n")
    else:
        assert blocks == ()
    if not loaded:
        assert not (sandbox / "modsdata").exists()
    assert host.collect_outbound() == host.scheduled_jobs() == ()
    assert host.gate_decision(TURN) is True


def test_enabled_host_injects_one_block_and_exposes_nothing(sandbox: Path) -> None:
    host = _host(sandbox)
    assert set(host.mods()) == {"emoji_tone"}
    assert host.collect_dynamic_blocks(TURN) == ()  # 未启动前不注入
    host.call_hook("on_process_start")
    blocks = host.collect_dynamic_blocks(TURN)
    assert len(blocks) == 1 and blocks[0].startswith("<emoji_tone>\n")
    assert [path.name for path in (sandbox / "modsdata").iterdir()] == ["emoji_tone"]
    assert [path.name for path in (sandbox / "modsdata/emoji_tone").iterdir()] == ["params.yaml"]
    assert host.peer_state("emoji_tone") == {}
    assert host.collect_outbound() == host.scheduled_jobs() == ()
    assert host.gate_decision(TURN) is True
    host.call_hook("on_process_stop")
    assert host.collect_dynamic_blocks(TURN) == ()


def test_host_peer_handle_only_supplies_state_copies(sandbox: Path) -> None:
    host = _host(sandbox)
    module = sys.modules["mods.emoji_tone"]
    module.bind_peer(FakePeer({"mood_climate": {"mood": "偏暖"}, "sleep_rhythm": {"state": "WINDING_DOWN"}}))
    host.call_hook("on_process_start")
    block, = host.collect_dynamic_blocks(TURN)
    assert "适中" in block and "放轻" in block


def test_disabled_declaration_preserves_prompt_bytes(sandbox: Path) -> None:
    host = _host(sandbox, enabled=False)
    blocks = host.collect_dynamic_blocks(TURN)
    assert not host.mods() and blocks == ()
    assert "mods.emoji_tone" not in sys.modules
    with _build_core(sandbox, ("ok",)) as core:
        builder = core.context_builder
        plain = builder.build(TURN.text, mark_accessed=False)
        disabled = builder.build(TURN.text, mark_accessed=False, injected_blocks=blocks)
        assert disabled.system_instruction.encode() == plain.system_instruction.encode()
        assert disabled.user_text.encode() == plain.user_text.encode()


def test_enabled_block_stays_in_the_dynamic_region(sandbox: Path) -> None:
    host = _host(sandbox)
    host.call_hook("on_process_start")
    blocks = host.collect_dynamic_blocks(TURN)
    with _build_core(sandbox, ("ok",)) as core:
        builder = core.context_builder
        plain = builder.build(TURN.text, mark_accessed=False)
        injected = builder.build(TURN.text, mark_accessed=False, injected_blocks=blocks)
        assert injected.system_instruction.encode() == plain.system_instruction.encode()
        assert injected.user_text != plain.user_text
        assert injected.user_text.endswith(TURN.text)
        assert "&lt;emoji_tone&gt;" in injected.user_text
        assert "emoji 使用提示" in injected.user_text
        assert "emoji 使用提示" not in injected.system_instruction
        assert "<emoji_tone>" not in injected.user_text


def test_enabled_mod_does_not_rewrite_the_reply(sandbox: Path) -> None:
    host = _host(sandbox)
    host.call_hook("on_process_start")
    reply = "纯文字回复，没有表情。"
    replies: list[str] = []
    with _build_core(sandbox, (reply,)) as core:
        coordinator = TurnCoordinator(core, base_window=0, inject=host.collect_dynamic_blocks,
                                      on_reply=replies.append)
        try:
            coordinator.submit(TURN.text)
            _wait_for(coordinator.barrier)
        finally:
            _wait_for(coordinator.close)
        system_instruction, _, user_text = core.client.call_log[-1]
        assert "<injected_blocks>" in user_text
        assert system_instruction == core.context_builder.system_instruction
        assert replies == [reply]
        assert [message.text for message in core.raw_log.read_all()] == [TURN.text, reply]


def test_host_isolates_a_broken_dynamic_block(sandbox: Path, monkeypatch: pytest.MonkeyPatch,
                                              caplog: pytest.LogCaptureFixture) -> None:
    host = _host(sandbox)
    host.call_hook("on_process_start")
    module = sys.modules["mods.emoji_tone"]

    def boom(_turn: object) -> tuple[str, ...]:
        raise RuntimeError("test dynamic block error")

    monkeypatch.setattr(module, "dynamic_blocks", boom)
    replies: list[str] = []
    with _build_core(sandbox, ("ok",)) as core:
        coordinator = TurnCoordinator(core, base_window=0, inject=host.collect_dynamic_blocks,
                                      on_reply=replies.append)
        try:
            coordinator.submit(TURN.text)
            _wait_for(coordinator.barrier)
        finally:
            _wait_for(coordinator.close)
    assert replies == ["ok"]
    errors = [record for record in caplog.records
              if record.name == "app.mod_host" and record.levelno == logging.ERROR]
    assert len(errors) == 1 and "emoji_tone.dynamic_blocks" in errors[0].getMessage()
