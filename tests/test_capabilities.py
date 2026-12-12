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
