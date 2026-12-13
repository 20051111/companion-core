"""v0.3 C0 capability names, negotiation, and static declaration contract."""

import ast
import random
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.capabilities import (
    ALL_CAPABILITIES,
    MEDIA_DESCRIBE,
    MEDIA_IN_AUDIO,
    MEDIA_IN_IMAGE,
    MEDIA_OUT_IMAGE,
    MEDIA_OUT_TTS,
    MEDIA_STRIPPED_NOTICE,
    declared_capabilities,
    negotiate,
)
from app.core import CompanionCore


def test_c0_vocabulary_and_no_participants():
    assert MEDIA_IN_IMAGE == "media.in.image"
    assert MEDIA_IN_AUDIO == "media.in.audio"
    assert MEDIA_DESCRIBE == "media.describe"
    assert MEDIA_OUT_TTS == "media.out.tts"
    assert MEDIA_OUT_IMAGE == "media.out.image"
    assert ALL_CAPABILITIES == frozenset({
        MEDIA_IN_IMAGE, MEDIA_IN_AUDIO, MEDIA_DESCRIBE, MEDIA_OUT_TTS, MEDIA_OUT_IMAGE,
    })
    assert isinstance(ALL_CAPABILITIES, frozenset)
    assert MEDIA_STRIPPED_NOTICE == "[图片未能查看]"
    assert negotiate() == frozenset()


def test_c0_negotiate_intersects_iterables_and_drops_unknown_names():
    assert negotiate(frozenset({"bogus.x"})) == frozenset()
    result = negotiate(
        frozenset({MEDIA_IN_IMAGE, MEDIA_IN_AUDIO, "bogus.x"}),
        {MEDIA_IN_IMAGE, MEDIA_DESCRIBE, "bogus.x"},
        (MEDIA_IN_IMAGE, MEDIA_OUT_IMAGE, "bogus.x"),
        [MEDIA_IN_IMAGE, MEDIA_OUT_TTS, "bogus.x"],
    )
    assert isinstance(result, frozenset)
    assert result == {MEDIA_IN_IMAGE}
    assert negotiate(ALL_CAPABILITIES, []) == frozenset()


def test_c0_negotiate_subset_invariant():
    rng = random.Random(1729)
    names = sorted(ALL_CAPABILITIES | {"bogus.x", "bogus.y"})
    for _ in range(64):
        a, b = (frozenset(rng.sample(names, rng.randrange(len(names) + 1))) for _ in range(2))
        result = negotiate(a, b)
        assert result <= a and result <= b and result <= ALL_CAPABILITIES
        assert result == a & b & ALL_CAPABILITIES


def test_c0_capability_module_does_not_import_project_modules(repo_root):
    source = (repo_root / "app" / "capabilities.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            assert all(not alias.name.startswith("app") for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert not node.level and not (node.module or "").startswith("app")


@pytest.mark.parametrize("enabled, input_, main_input, expected", [
    (False, ["image", "audio"], ["image", "audio"], set()),
    (True, ["image", "audio"], ["image", "audio"], {MEDIA_IN_IMAGE, MEDIA_IN_AUDIO}),
    (True, ["image"], ["audio"], set()),
    (True, [], ["image", "audio"], set()),
    (True, ["image", "audio"], [], set()),
    (True, ["video", "audio"], ["video", "audio"], {MEDIA_IN_AUDIO}),
])
def test_c0_declared_capabilities_are_duck_typed_and_pure(enabled, input_, main_input, expected):
    cfg = SimpleNamespace(
        media=SimpleNamespace(enabled=enabled, input=input_),
        models=SimpleNamespace(main_chat_input=main_input),
    )
    before = deepcopy(cfg)
    result = declared_capabilities(cfg)
    assert isinstance(result, frozenset)
    assert result == declared_capabilities(cfg) == expected
    assert cfg == before


@pytest.mark.parametrize("cfg", [
    SimpleNamespace(),
    SimpleNamespace(media=SimpleNamespace(enabled=True, input=["image"])),
    SimpleNamespace(media=SimpleNamespace(enabled=True), models=SimpleNamespace(main_chat_input=["image"])),
])
def test_c0_declared_capabilities_default_missing_fields_to_empty(cfg):
    assert declared_capabilities(cfg) == frozenset()


def _capability_config(*, enabled=True, input_=("image", "audio"), main_chat_input=("image", "audio")):
    return SimpleNamespace(
        media=SimpleNamespace(enabled=enabled, input=input_),
        models=SimpleNamespace(main_chat_input=main_chat_input),
    )


def _capability_client(caps, *, reply="main", **extra):
    """Plain chat-only client (no ``chat_rich``) with an explicit ``capabilities`` frozenset."""
    return SimpleNamespace(chat=lambda **_: reply, capabilities=frozenset(caps or ()), **extra)


class _BareCompanionCore(CompanionCore):
    """Skip the real constructor: only the capability queries are under test here."""

    def __init__(self, config, client, fallback_client=None):
        self.config = config
        self.client = client
        self.fallback_client = fallback_client


@pytest.mark.parametrize("main_caps", [
    None, frozenset(), frozenset({MEDIA_IN_IMAGE}), frozenset({MEDIA_IN_IMAGE, MEDIA_IN_AUDIO}),
    frozenset({MEDIA_IN_AUDIO}), frozenset({"bogus.x"}),
    frozenset({MEDIA_DESCRIBE, MEDIA_OUT_TTS, MEDIA_OUT_IMAGE}),
])
def test_c1_main_input_capabilities_follow_only_the_main_model(main_caps):
    expected = negotiate(declared_capabilities(_capability_config()), main_caps or frozenset())
    core = _BareCompanionCore(_capability_config(), _capability_client(main_caps))
    result = core.main_input_capabilities()
    assert isinstance(result, frozenset) and type(result) is frozenset
    assert result == expected
    assert result <= {MEDIA_IN_IMAGE, MEDIA_IN_AUDIO}
    assert core.main_input_capabilities() == result


def test_c1_main_input_capabilities_ignore_the_fallback():
    config = _capability_config()
    # Main supports images while the fallback supports nothing: input stays allowed.
    core = _BareCompanionCore(config, _capability_client({MEDIA_IN_IMAGE}), _capability_client(set(), reply="fallback"))
    assert core.main_input_capabilities() == frozenset({MEDIA_IN_IMAGE})
    assert core.capabilities() == frozenset()
    # Reverse case: the fallback alone cannot open the input gate.
    core = _BareCompanionCore(config, _capability_client(set()), _capability_client({MEDIA_IN_IMAGE}, reply="fallback"))
    assert core.main_input_capabilities() == frozenset()
    assert core.capabilities() == frozenset()
    # No fallback at all: the main model alone decides.
    core = _BareCompanionCore(config, _capability_client({MEDIA_IN_IMAGE, MEDIA_IN_AUDIO}))
    assert core.main_input_capabilities() == frozenset({MEDIA_IN_IMAGE, MEDIA_IN_AUDIO})


def test_c1_main_input_capabilities_keep_modhost_intersection_separate():
    both = frozenset({MEDIA_IN_IMAGE, MEDIA_IN_AUDIO})
    core = _BareCompanionCore(
        _capability_config(), _capability_client(both), _capability_client({MEDIA_IN_IMAGE}, reply="fallback"),
    )
    assert core.capabilities() == frozenset({MEDIA_IN_IMAGE})
    assert core.main_input_capabilities() == both


def test_c1_main_input_capabilities_follow_the_config_declaration():
    cases = [
        (_capability_config(enabled=False), frozenset()),
        (_capability_config(input_=("image",)), frozenset({MEDIA_IN_IMAGE})),
        (_capability_config(main_chat_input=("audio",)), frozenset({MEDIA_IN_AUDIO})),
        (_capability_config(input_=("audio",), main_chat_input=("image",)), frozenset()),
    ]
    for config, expected in cases:
        core = _BareCompanionCore(config, _capability_client({MEDIA_IN_IMAGE, MEDIA_IN_AUDIO}))
        assert core.main_input_capabilities() == expected
        assert core.capabilities() == expected


def test_c1_main_input_capabilities_short_circuit_before_touching_the_client():
    class NoTouch:
        @property
        def capabilities(self):
            raise AssertionError("A closed config must not touch client capabilities")

        def chat(self, **_):
            return "main"

    for config in (
        _capability_config(enabled=False),
        _capability_config(input_=("image",), main_chat_input=("audio",)),
    ):
        core = _BareCompanionCore(config, NoTouch(), NoTouch())
        assert core.main_input_capabilities() == frozenset()


def test_c1_main_input_capabilities_never_infer_from_protocol_or_rich_support():
    config = _capability_config()
    for hints in (
        {"chat_rich": lambda **_: "main"},
        {"protocol": "google", "model": "gemini-4-hydrogen"},
        {"protocol": "openai", "model": "gpt-x"},
        {"chat_rich": lambda **_: "main", "protocol": "google", "model": "gemini-4-hydrogen"},
    ):
        core = _BareCompanionCore(config, _capability_client(set(), **hints))
        assert core.main_input_capabilities() == frozenset()
        core = _BareCompanionCore(config, _capability_client({MEDIA_IN_IMAGE}, **hints))
        assert core.main_input_capabilities() == frozenset({MEDIA_IN_IMAGE})


def test_c1_main_input_capabilities_safe_when_capability_attribute_is_missing():
    config = _capability_config()
    core = _BareCompanionCore(config, SimpleNamespace(chat=lambda **_: "main"))
    assert core.main_input_capabilities() == frozenset()
    assert core.capabilities() == frozenset()
    core = _BareCompanionCore(
        config, SimpleNamespace(chat=lambda **_: "main"), SimpleNamespace(chat=lambda **_: "fallback"),
    )
    assert core.main_input_capabilities() == core.capabilities() == frozenset()
    core = _BareCompanionCore(config, SimpleNamespace(chat=lambda **_: "main"), _capability_client({MEDIA_IN_IMAGE}, reply="f"))
    assert core.main_input_capabilities() == frozenset()
