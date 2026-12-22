"""Stage 0 acceptance tests for the config contract and isolation baseline."""

import ast
import re
import socket
import subprocess
from copy import deepcopy
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
import yaml

from app.config import ConfigError, find_repo_root, iter_leaf_fields, load_config


_DELETE = object()


def _load_template_yaml(example_yaml_path):
    return yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))


def _load_example(example_yaml_path):
    return load_config(example_yaml_path)


def _leaves(mapping, prefix=""):
    for key, value in mapping.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            yield from _leaves(value, path)
        else:
            yield path, value


def _get(cfg, dotted_path):
    for name in dotted_path.split("."):
        cfg = getattr(cfg, name)
    return cfg


@pytest.fixture
def _mutate(example_yaml_path, tmp_path):
    template = _load_template_yaml(example_yaml_path)

    def load_mutated(dotted_path, value, *additional_updates):
        updated = deepcopy(template)
        for path, new_value in ((dotted_path, value), *additional_updates):
            parent = updated
            *groups, name = path.split(".")
            for group in groups:
                parent = parent[group]
            if new_value is _DELETE:
                del parent[name]
            else:
                parent[name] = new_value
        source = tmp_path / "config.yaml"
        source.write_text(yaml.safe_dump(updated, allow_unicode=True), encoding="utf-8")
        return load_config(source, repo_root=tmp_path)

    return load_mutated


def test_template_has_exactly_135_leaves(example_yaml_path):
    template = _load_template_yaml(example_yaml_path)
    assert set(template) == {
        "paths", "api_keys", "endpoints", "models", "window", "retrieval", "pager", "purify_backend",
        "logging", "timezone", "qq", "output", "fallback", "async_worker", "mod_host", "session_digest",
        "mod_backend", "media", "c7_enabled", "c7e_enabled", "background_api", "embedding_backend",
    }
    leaves = dict(_leaves(template))
    assert len(leaves) == 136
    assert {path for path, value in leaves.items() if isinstance(value, list)} == {
        "retrieval.anchor_phrases.recall", "retrieval.anchor_phrases.decision", "pager.categories",
        "purify_backend.backoff_seconds", "qq.admin_user_ids", "qq.allow_group_ids",
        "media.input", "models.main_chat_input",
    }


def test_leaf_set_matches_dataclass_fields_both_ways(example_yaml_path, _mutate):
    template_leaves = dict(_leaves(_load_template_yaml(example_yaml_path)))
    declared = list(iter_leaf_fields())
    dataclass_leaves = dict(declared)
    assert len(declared) == 136
    assert template_leaves.keys() == dataclass_leaves.keys()
    assert list(dataclass_leaves) == list(template_leaves)
    for path, value in template_leaves.items():
        if path in {"qq.admin_user_ids", "qq.allow_group_ids"}:
            expected_type = tuple[int, ...]
        elif path == "purify_backend.backoff_seconds":
            expected_type = tuple[float, ...]
        else:
            expected_type = tuple[str, ...] if isinstance(value, list) else type(value)
        assert dataclass_leaves[path] == expected_type, path
    with pytest.raises(ConfigError, match=r"pager\.extra.*unknown"):
        _mutate("pager.extra", 1)


_B42_DEFAULTS = {
    "fallback.enabled": False,
    "fallback.protocol": "openai",
    "fallback.model": "",
    "fallback.endpoint": "",
    "fallback.api_key": "",
    "fallback.timeout_seconds": 60,
    "fallback.max_consecutive_failures": 2,
    "async_worker.enabled": False,
    "async_worker.git_commit_interval_seconds": 3600,
    "async_worker.drain_interval_seconds": 600,
}


_G1_DEFAULTS = {
    "background_api.api_key": "",
    "background_api.endpoint": "",
    "background_api.model": "",
    "embedding_backend.kind": "fastembed",
    "embedding_backend.endpoint": "",
    "embedding_backend.api_key": "",
    "embedding_backend.model": "",
    "embedding_backend.timeout_seconds": 60,
    "embedding_backend.batch_size": 32,
}


def test_all_template_values(example_yaml_path, tmp_path, repo_root):
    source = tmp_path / "config.yaml"
    source.write_bytes(example_yaml_path.read_bytes())
    cfg = load_config(source)
    expected = {
        "paths.memory_dir": str((repo_root / "memory").resolve()),
        "paths.db_path": str((repo_root / "data" / "episodic.db").resolve()),
        "api_keys.gemini": "",
        "api_keys.glm": "",
        "api_keys.minimax": "",
        "endpoints.gemini": "",
        "endpoints.glm": "",
        "endpoints.minimax": "",
        "models.main_chat": "",
        "models.fast_worker_a": "",
        "models.fast_worker_a_effort": "high",
        "models.fast_worker_b": "",
        "models.main_chat_protocol": "google",
        "models.disable_thinking_kwargs": True,
        "models.embedding": "Qwen/Qwen3-Embedding-0.6B",
        "models.main_chat_input": ("image", "audio"),
        "models.main_chat_thinking_effort": "low",
        "models.main_chat_web_search": False,
        "models.main_chat_web_search_form": "web_search_options",
        "models.main_chat_thinking_budget": 0,
        "models.main_chat_adaptive_thinking": True,
        "models.main_chat_stream_cancel": True,
        "models.main_chat_prompt_cache": "none",
        "models.background_thinking_effort": "none",
        "window.hard_limit_tokens": 35000,
        "window.evict_target_tokens": 15000,
        "window.token_estimator": "tiktoken",
        "window.tiktoken_encoding": "cl100k_base",
        "window.archive_backups": 5,
        "window.nightly_evict_replaces_threshold": True,
        "retrieval.noise_gate_max_len": 4,
        "retrieval.sim_threshold": 0.58,
        "retrieval.top_k_recent": 3,
        "retrieval.top_k_far": 2,
        "retrieval.anchor_threshold": 0.62,
        "retrieval.recall_anchor_sim_threshold": 0.45,
        "retrieval.recall_anchor_top_k": 8,
        "retrieval.event_neighbor_window_seconds": 1800,
        "retrieval.event_neighbor_max": 2,
        "retrieval.event_neighbor_min_cosine": 0.35,
        "retrieval.glossary_top_k": 2,
        "retrieval.glossary_fts_enabled": True,
        "retrieval.glossary_fts_min_cosine": 0.30,
        "retrieval.recency_half_life_days": 30,
        "retrieval.access_count_boost": 0.2,
        "retrieval.weight_sim": 0.65,
        "retrieval.weight_recency": 0.20,
        "retrieval.weight_importance": 0.15,
        "retrieval.anchor_phrases.recall": ("上次那事怎么样了", "记得我之前提过吗", "之前说的那个"),
        "retrieval.anchor_phrases.decision": ("拿不准怎么选", "很纠结要不要做", "不知道该选哪个"),
        "pager.boundary_buffer_turns": 5,
        "pager.boundary_gap_cap_seconds": 1800,
        "pager.dedup_threshold": 0.88,
        "pager.glossary_upsert_threshold": 0.88,
        "pager.glossary_upsert_cross_term_threshold": 0.95,
        "pager.purify_max_retries": 1,
        "pager.categories": ("fact", "principle", "lesson"),
        "purify_backend.kind": "agy_cli",
        "purify_backend.command": "agy",
        "purify_backend.workdir": str((repo_root / "data" / "agy_workdir").resolve()),
        "purify_backend.timeout_seconds": 330,
        "purify_backend.print_timeout": "5m",
        "purify_backend.max_attempts": 3,
        "purify_backend.backoff_seconds": (5.0, 20.0),
        "logging.level": "INFO",
        "logging.format": "%(asctime)s %(levelname)s %(name)s %(message)s",
        "logging.file": "",
        "logging.turn_diagnostics": False,
        "logging.reasoning_debug": False,
        "timezone": "Asia/Shanghai",
        "qq.enabled": False,
        "qq.admin_user_ids": (),
        "qq.allow_private": True,
        "qq.allow_group_ids": (),
        "qq.debounce_window": 2.0,
        "qq.onebot_ws_url": "ws://127.0.0.1:3001",
        "qq.onebot_access_token": "",
        "qq.reply_delay_base": 0.6,
        "qq.reply_delay_per_char": 0.04,
        "qq.reply_delay_max": 4.0,
        "output.strip_bubbles": False,
        "output.collapse_inner_newlines": False,
        "output.drop_lone_pipes": False,
        "output.drop_cjk_inner_spaces": False,
        "output.drop_trailing_reminder": False,
        "output.strip_rich_media": False,
        "output.bubble_whitelist": True,
        "output.meta_guard": True,
        **_B42_DEFAULTS,
        "async_worker.mod_jobs_enabled": False,
        "mod_host.enabled": False,
        "mod_host.config_dir": str((repo_root / "config" / "mods").resolve()),
        "mod_host.data_dir": str((repo_root / "modsdata").resolve()),
        "mod_host.gate_enabled": False,
        "mod_host.inject_enabled": False,
        "mod_host.backend": "",
        "mod_host.host_turn_enabled": True,
        "mod_host.admin_commands_enabled": True,
        "mod_host.host_turn_timeout_seconds": 0.0,
        "mod_host.url_body_enabled": False,
        "session_digest.enabled": True,
        "mod_backend.kind": "",
        "mod_backend.command": "",
        "mod_backend.workdir": "",
        "mod_backend.timeout_seconds": 0,
        "mod_backend.print_timeout": "",
        "media.enabled": False,
        "media.inbound_enabled": True,
        "media.outbound_enabled": True,
        "media.input": ("image", "audio"),
        "media.max_image_bytes": 10485760,
        "media.max_audio_seconds": 60,
        "media.history_turns": 0,
        "media.max_items": 4,
        "media.max_audio_bytes": 10485760,
        "media.max_image_pixels": 40000000,
        "c7_enabled": False,
        "c7e_enabled": False,
        **_G1_DEFAULTS,
    }
    assert len(expected) == 136
    assert list(expected) == [path for path, _ in iter_leaf_fields()]
    for path, value in expected.items():
        assert _get(cfg, path) == value, path
    assert isinstance(cfg.window.hard_limit_tokens, int)


def test_b51_mod_host_defaults_and_validation(_mutate, tmp_path):
    cfg = _mutate("mod_host", _DELETE)
    assert cfg.mod_host.enabled is False
    assert cfg.mod_host.config_dir == str((tmp_path / "config" / "mods").resolve())
    assert cfg.mod_host.data_dir == str((tmp_path / "modsdata").resolve())
    with pytest.raises(ConfigError, match=r"^mod_host.enabled: expected a boolean$"):
        _mutate("mod_host.enabled", "false")
    for path in ("mod_host.config_dir", "mod_host.data_dir"):
        with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: expected a non-empty string$"):
            _mutate(path, "")
    with pytest.raises(ConfigError, match=r"^mod_host.config_dir: expected a string$"):
        _mutate("mod_host.config_dir", 5)
    with pytest.raises(ConfigError, match=r"^mod_host.extra: unknown field$"):
        _mutate("mod_host.extra", 1)
    with pytest.raises(ConfigError, match=r"^mod_host: expected a mapping$"):
        _mutate("mod_host", [])
    partial = _mutate("mod_host", {"enabled": True})
    assert partial.mod_host.enabled is True
    assert partial.mod_host.config_dir == cfg.mod_host.config_dir
    assert partial.mod_host.data_dir == cfg.mod_host.data_dir
    assert _mutate("mod_host.config_dir", "cfg/../m").mod_host.config_dir == str((tmp_path / "m").resolve())
    absolute = (tmp_path / "base").as_posix() + "/../custom"
    for path in ("mod_host.config_dir", "mod_host.data_dir"):
        assert _get(_mutate(path, absolute), path) == absolute


def test_b52_mod_host_new_leaves_defaults_and_validation(_mutate):
    cfg = _mutate("mod_host", _DELETE)
    assert cfg.mod_host.gate_enabled is False
    assert cfg.mod_host.inject_enabled is False
    assert cfg.mod_host.backend == ""
    for path in ("mod_host.gate_enabled", "mod_host.inject_enabled"):
        with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: expected a boolean$"):
            _mutate(path, "false")
    with pytest.raises(ConfigError, match=r"^mod_host.backend: expected a string$"):
        _mutate("mod_host.backend", False)
    assert _mutate("mod_host.backend", "custom").mod_host.backend == "custom"
    with pytest.raises(ConfigError, match=r"^mod_host.extra: unknown field$"):
        _mutate("mod_host.extra", 1)


def test_b42_legacy_config_defaults_both_omitted_sections(_mutate):
    cfg = _mutate("fallback", _DELETE, ("async_worker", _DELETE))
    assert {path: _get(cfg, path) for path in _B42_DEFAULTS} == _B42_DEFAULTS


@pytest.mark.parametrize("path, default", _B42_DEFAULTS.items())
def test_b42_all_new_leaves_reject_wrong_types(_mutate, path, default):
    wrong, kind = {
        bool: ("false", "a boolean"),
        str: (False, "a string"),
        int: (True, "an integer"),
    }[type(default)]
    with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: expected {kind}$"):
        _mutate(path, wrong)


@pytest.mark.parametrize("path", [
    path for path, value in _B42_DEFAULTS.items()
    if type(value) is int and path != "async_worker.git_commit_interval_seconds"
])
def test_b42_integer_leaves_have_minimum_one(_mutate, path):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: must be at least 1$"):
        _mutate(path, 0)
    assert _get(_mutate(path, 1), path) == 1


def test_b42_fallback_protocol_enum(_mutate):
    with pytest.raises(ConfigError, match=r"^fallback\.protocol: must be 'openai' or 'google'$"):
        _mutate("fallback.protocol", "other")
    assert _mutate("fallback.protocol", "google").fallback.protocol == "google"


_B40_OPTIONAL_FLAGS = (
    "output.strip_bubbles", "output.collapse_inner_newlines", "output.drop_lone_pipes",
    "output.drop_cjk_inner_spaces", "output.drop_trailing_reminder", "logging.turn_diagnostics",
)


@pytest.mark.parametrize("path", _B40_OPTIONAL_FLAGS)
@pytest.mark.parametrize("bad_value", ["false", 0, None])
def test_b40_flags_require_bool(_mutate, path, bad_value):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: expected a boolean$"):
        _mutate(path, bad_value)


def test_b40_legacy_config_defaults_all_new_flags(_mutate):
    cfg = _mutate("output", _DELETE, ("logging.turn_diagnostics", _DELETE))
    assert all(_get(cfg, path) is False for path in _B40_OPTIONAL_FLAGS)


def test_b40_partial_output_section_and_explicit_diagnostics(_mutate):
    cfg = _mutate("output", {"drop_lone_pipes": True}, ("logging.turn_diagnostics", True))
    assert cfg.output.drop_lone_pipes is cfg.logging.turn_diagnostics is True
    assert all(_get(cfg, path) is False for path in _B40_OPTIONAL_FLAGS if path not in {
        "output.drop_lone_pipes", "logging.turn_diagnostics",
    })


def test_b40_existing_sections_remain_strict(_mutate):
    with pytest.raises(ConfigError, match=r"^logging\.file: required field missing$"):
        _mutate("logging.file", _DELETE)
    with pytest.raises(ConfigError, match=r"^output\.extra: unknown field$"):
        _mutate("output.extra", True)
    with pytest.raises(ConfigError, match=r"^output: expected a mapping$"):
        _mutate("output", None)


@pytest.mark.parametrize("path", [
    "retrieval.event_neighbor_min_cosine", "retrieval.glossary_top_k", "pager.glossary_upsert_threshold",
])
def test_b32_missing_fields(_mutate, path):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: required field missing$"):
        _mutate(path, _DELETE)


@pytest.mark.parametrize(("path", "value", "message"), [
    ("retrieval.event_neighbor_min_cosine", -0.1, "must be in [0, 1]"),
    ("retrieval.event_neighbor_min_cosine", 1.1, "must be in [0, 1]"),
    ("retrieval.event_neighbor_min_cosine", "0.35", "expected a number"),
    ("retrieval.event_neighbor_min_cosine", True, "expected a number"),
    ("retrieval.glossary_top_k", -1, "must be at least 0"),
    ("retrieval.glossary_top_k", "2", "expected an integer"),
    ("retrieval.glossary_top_k", 2.0, "expected an integer"),
    ("retrieval.glossary_top_k", True, "expected an integer"),
    ("pager.glossary_upsert_threshold", 0, "must be in (0, 1]"),
    ("pager.glossary_upsert_threshold", 0.0, "must be in (0, 1]"),
    ("pager.glossary_upsert_threshold", -0.1, "must be in (0, 1]"),
    ("pager.glossary_upsert_threshold", 1.1, "must be in (0, 1]"),
    ("pager.glossary_upsert_threshold", "0.88", "expected a number"),
    ("pager.glossary_upsert_threshold", True, "expected a number"),
])
def test_b32_invalid_field_values(_mutate, path, value, message):
    with pytest.raises(ConfigError, match=rf"^{re.escape(f'{path}: {message}')}$"):
        _mutate(path, value)


@pytest.mark.parametrize(("path", "value", "expected", "additional_updates"), [
    ("retrieval.event_neighbor_min_cosine", 0, 0.0, ()),
    ("retrieval.event_neighbor_min_cosine", 1, 1.0, ()),
    ("retrieval.glossary_top_k", 0, 0, ()),
    ("pager.glossary_upsert_threshold", 1, 1.0, (("pager.glossary_upsert_cross_term_threshold", 1),)),
])
def test_b32_valid_field_boundaries(_mutate, path, value, expected, additional_updates):
    actual = _get(_mutate(path, value, *additional_updates), path)
    assert actual == expected and type(actual) is type(expected)


@pytest.mark.parametrize("path", [
    "pager.glossary_upsert_cross_term_threshold", "retrieval.glossary_fts_enabled", "retrieval.glossary_fts_min_cosine",
])
def test_b33_missing_fields(_mutate, path):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: required field missing$"):
        _mutate(path, _DELETE)


@pytest.mark.parametrize(("path", "value", "message"), [
    ("pager.glossary_upsert_cross_term_threshold", 0, "must be in (0, 1]"),
    ("pager.glossary_upsert_cross_term_threshold", 1.5, "must be in (0, 1]"),
    ("pager.glossary_upsert_cross_term_threshold", 0.80, "must be at least pager.glossary_upsert_threshold"),
    ("retrieval.glossary_fts_enabled", "yes", "expected a boolean"),
    ("retrieval.glossary_fts_min_cosine", 1.5, "must be in [0, 1]"),
    ("retrieval.glossary_fts_min_cosine", -0.1, "must be in [0, 1]"),
])
def test_b33_invalid_field_values(_mutate, path, value, message):
    with pytest.raises(ConfigError, match=rf"^{re.escape(f'{path}: {message}')}$"):
        _mutate(path, value)


@pytest.mark.parametrize(("path", "value", "expected"), [
    ("pager.glossary_upsert_cross_term_threshold", 0.88, 0.88),
    ("pager.glossary_upsert_cross_term_threshold", 1, 1.0),
    ("retrieval.glossary_fts_enabled", False, False),
    ("retrieval.glossary_fts_min_cosine", 0, 0.0),
    ("retrieval.glossary_fts_min_cosine", 1, 1.0),
])
def test_b33_valid_field_boundaries(_mutate, path, value, expected):
    actual = _get(_mutate(path, value), path)
    assert actual == expected and type(actual) is type(expected)


@pytest.mark.parametrize(("value", "message"), [
    (_DELETE, "required field missing"),
    (0, "must be at least 1"),
    (-1, "must be at least 1"),
    ("5", "expected an integer"),
    (5.0, "expected an integer"),
    (True, "expected an integer"),
])
def test_archive_backups_validation(_mutate, value, message):
    with pytest.raises(ConfigError, match=rf"^window\.archive_backups: {message}$"):
        _mutate("window.archive_backups", value)


@pytest.mark.parametrize(("value", "message"), [
    ("", "expected a non-empty string"),
    ("   ", "expected a non-empty string"),
    ("http://x", "must start with ws:// or wss://"),
    ("WS://x", "must start with ws:// or wss://"),
    (5, "expected a string"),
])
def test_qq_onebot_ws_url_validation(_mutate, value, message):
    with pytest.raises(ConfigError, match=rf"^qq\.onebot_ws_url: {message}$"):
        _mutate("qq.onebot_ws_url", value)


def test_qq_secure_websocket_url_is_accepted(_mutate):
    assert _mutate("qq.onebot_ws_url", "wss://x").qq.onebot_ws_url == "wss://x"


@pytest.mark.parametrize("path", [
    "qq.debounce_window", "qq.reply_delay_base", "qq.reply_delay_per_char", "qq.reply_delay_max",
])
@pytest.mark.parametrize(("value", "message"), [
    (-0.1, "must be a finite number >= 0"),
    ("0.04", "expected a number"),
    (float("nan"), "must be a finite number >= 0"),
    (float("inf"), "must be a finite number >= 0"),
    (True, "expected a number"),
    pytest.param(10**400, "must be a finite number >= 0", id="float-overflow"),
])
def test_qq_numeric_validation(_mutate, path, value, message):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: {message}$"):
        _mutate(path, value)


@pytest.mark.parametrize("path", ["qq.admin_user_ids", "qq.allow_group_ids"])
@pytest.mark.parametrize(("value", "suffix"), [
    ([1, "2"], "[1]: expected an integer"),
    ([True], "[0]: expected an integer"),
    ([1.0], "[0]: expected an integer"),
    ("1", ": expected a list of integers"),
])
def test_qq_id_list_validation(_mutate, path, value, suffix):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path + suffix)}$"):
        _mutate(path, value)


@pytest.mark.parametrize("path", ["qq.admin_user_ids", "qq.allow_group_ids"])
@pytest.mark.parametrize("value", [[], [10001, 10002]])
def test_qq_id_lists_are_converted_to_tuples(_mutate, path, value):
    assert _get(_mutate(path, value), path) == tuple(value)


@pytest.mark.parametrize("path", ["qq.enabled", "qq.allow_private"])
def test_qq_booleans_reject_strings(_mutate, path):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: expected a boolean$"):
        _mutate(path, "false")


@pytest.mark.parametrize("path", ["qq.enabled", "qq.allow_private"])
@pytest.mark.parametrize("value", [True, False])
def test_qq_booleans_are_accepted(_mutate, path, value):
    assert _get(_mutate(path, value), path) is value


@pytest.mark.parametrize("value", ["", "s3cret"])
def test_qq_access_token_accepts_strings(_mutate, value):
    assert _mutate("qq.onebot_access_token", value).qq.onebot_access_token == value


def test_qq_access_token_rejects_non_string(_mutate):
    with pytest.raises(ConfigError, match=r"^qq\.onebot_access_token: expected a string$"):
        _mutate("qq.onebot_access_token", 5)


@pytest.mark.parametrize("value", [0, 3])
def test_qq_debounce_window_accepts_integer_as_float(_mutate, value):
    window = _mutate("qq.debounce_window", value).qq.debounce_window
    assert window == float(value) and type(window) is float


@pytest.mark.parametrize("path", [
    "models.fast_worker_a_effort", "purify_backend.command", "purify_backend.workdir",
    "purify_backend.print_timeout",
])
@pytest.mark.parametrize(("value", "message"), [
    ("", "expected a non-empty string"),
    ("  ", "expected a non-empty string"),
    (123, "expected a string"),
])
def test_purify_backend_nonempty_strings(_mutate, path, value, message):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: {message}$"):
        _mutate(path, value)


def test_purify_backend_kind_validation(_mutate):
    assert _mutate("purify_backend.kind", "openai").purify_backend.kind == "openai"
    with pytest.raises(ConfigError, match=r"^purify_backend\.kind: must be 'openai' or 'agy_cli'$"):
        _mutate("purify_backend.kind", "other")


@pytest.mark.parametrize("path", ["purify_backend.timeout_seconds", "purify_backend.max_attempts"])
@pytest.mark.parametrize(("value", "message"), [
    (0, "must be at least 1"), (-1, "must be at least 1"),
    (True, "expected an integer"), (1.0, "expected an integer"),
])
def test_purify_backend_positive_integers(_mutate, path, value, message):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: {message}$"):
        _mutate(path, value)


@pytest.mark.parametrize(("value", "suffix"), [
    ([], ": expected a non-empty list"),
    ("5", ": expected a non-empty list"),
    ([5, True], "[1]: expected a number"),
    (["5"], "[0]: expected a number"),
    ([-1], "[0]: must be a finite number >= 0"),
    ([float("inf")], "[0]: must be a finite number >= 0"),
    ([float("nan")], "[0]: must be a finite number >= 0"),
    pytest.param([10**400], "[0]: must be a finite number >= 0", id="float-overflow"),
])
def test_purify_backend_invalid_backoff(_mutate, value, suffix):
    path = "purify_backend.backoff_seconds"
    with pytest.raises(ConfigError, match=rf"^{re.escape(path + suffix)}$"):
        _mutate(path, value)


def test_purify_backend_backoff_converts_to_float_tuple(_mutate):
    backoff = _mutate("purify_backend.backoff_seconds", [0, 2.5]).purify_backend.backoff_seconds
    assert backoff == (0.0, 2.5)
    assert all(type(seconds) is float for seconds in backoff)


def test_purify_backend_resolves_workdir_but_not_command(_mutate, tmp_path):
    command = "./tools/agy"
    backend = _mutate(
        "purify_backend.workdir", "isolated/agy", ("purify_backend.command", command),
    ).purify_backend
    assert backend.workdir == str((tmp_path / "isolated" / "agy").resolve())
    assert not Path(backend.workdir).exists()
    assert backend.command == command


@pytest.mark.parametrize("path", [
    "models.fast_worker_a_effort", "purify_backend.kind", "purify_backend.command",
    "purify_backend.workdir", "purify_backend.timeout_seconds", "purify_backend.print_timeout",
    "purify_backend.max_attempts", "purify_backend.backoff_seconds",
])
def test_purify_backend_missing_fields(_mutate, path):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: required field missing$"):
        _mutate(path, _DELETE)


def test_purify_backend_unknown_field(_mutate):
    with pytest.raises(ConfigError, match=r"^purify_backend\.extra: unknown field$"):
        _mutate("purify_backend.extra", 1)


def test_template_embedding_is_supported_by_fastembed(example_yaml_path):
    text = example_yaml_path.read_text(encoding="utf-8")
    assert "Qwen/Qwen3-Embedding-0.6B" in text
    assert "bge-m3" not in text.lower()
    assert "baai" not in text.lower()


def test_weights_sum_to_one(example_yaml_path):
    r = _load_example(example_yaml_path).retrieval
    assert abs(r.weight_sim + r.weight_recency + r.weight_importance - 1.0) <= 1e-9


@pytest.mark.parametrize("path", ["api_keys.gemini", "models", "retrieval.anchor_phrases.decision"])
def test_missing_required_key_raises_config_error(path, _mutate, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    with pytest.raises(ConfigError) as error:
        _mutate(path, _DELETE)
    assert path in str(error.value)


def test_empty_strings_are_allowed_at_config_layer(example_yaml_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    cfg = _load_example(example_yaml_path)
    paths = (
        "api_keys.gemini", "api_keys.glm", "api_keys.minimax",
        "endpoints.gemini", "endpoints.glm", "endpoints.minimax",
        "models.main_chat", "models.fast_worker_a", "models.fast_worker_b",
    )
    assert [_get(cfg, path) for path in paths] == [""] * 9
    assert cfg.logging.file == ""


@pytest.mark.parametrize(("path", "value"), [
    ("window.hard_limit_tokens", "35k"),
    ("retrieval.sim_threshold", True),
    ("retrieval.event_neighbor_max", "2"),
    ("window.hard_limit_tokens", True),
    ("pager.categories", "fact"),
    ("retrieval.anchor_phrases.recall", []),
    ("retrieval.anchor_phrases.recall", ["", "x"]),
    ("pager.categories", ["  "]),
    ("retrieval.anchor_phrases.decision", [3]),
    ("retrieval.anchor_phrases", []),
    ("api_keys", []),
    ("api_keys.gemini", True),
    ("endpoints.glm", None),
    ("models.fast_worker_a", 3),
    ("models.disable_thinking_kwargs", "true"),
    ("models.main_chat_protocol", True),
])
def test_type_error_raises_config_error(path, value, _mutate):
    with pytest.raises(ConfigError) as error:
        _mutate(path, value)
    assert path in str(error.value)


@pytest.mark.parametrize(("path", "value"), [
    ("retrieval.sim_threshold", 1.5),
    ("retrieval.weight_sim", -0.1),
    ("window.evict_target_tokens", 40000),
    ("window.evict_target_tokens", 35000),
    ("window.evict_target_tokens", 0),
    ("window.hard_limit_tokens", 0),
    ("logging.level", "VERBOSE"),
    ("logging.level", ""),
    ("retrieval.recency_half_life_days", 0),
    ("retrieval.anchor_threshold", float("nan")),
    ("retrieval.recall_anchor_sim_threshold", -0.1),
    ("retrieval.access_count_boost", 1.1),
    ("retrieval.noise_gate_max_len", -1),
    ("retrieval.top_k_recent", -1),
    ("retrieval.top_k_far", -1),
    ("retrieval.recall_anchor_top_k", -1),
    ("retrieval.event_neighbor_window_seconds", 0),
    ("retrieval.event_neighbor_window_seconds", -1),
    ("retrieval.event_neighbor_max", -1),
    ("pager.boundary_buffer_turns", -1),
    ("pager.boundary_gap_cap_seconds", -1),
    ("pager.purify_max_retries", -1),
    ("pager.dedup_threshold", 1.1),
    ("models.embedding", ""),
    ("models.main_chat_protocol", "grpc"),
    ("window.token_estimator", ""),
    ("window.tiktoken_encoding", ""),
    ("timezone", ""),
])
def test_out_of_range_raises_config_error(path, value, _mutate):
    with pytest.raises(ConfigError) as error:
        _mutate(path, value)
    assert path in str(error.value)


def test_openai_protocol_requires_endpoint(_mutate):
    with pytest.raises(ConfigError, match=r"endpoints\.gemini"):
        _mutate("models.main_chat_protocol", "openai")
    cfg = _mutate("models.main_chat_protocol", "openai", ("endpoints.gemini", "http://x"))
    assert cfg.models.main_chat_protocol == "openai"
    assert cfg.endpoints.gemini == "http://x"


def test_weights_not_conserved_raises(_mutate):
    with pytest.raises(ConfigError, match=r"retrieval\.weight_sim.*must sum to 1"):
        _mutate("retrieval.weight_sim", 0.9)


def test_unknown_key_raises_config_error(_mutate):
    with pytest.raises(ConfigError, match=r"paths\.foo.*unknown"):
        _mutate("paths.foo", 1)


def test_relative_paths_resolve_against_repo_root_independent_of_cwd(example_yaml_path, repo_root, tmp_path, monkeypatch):
    relative_source = example_yaml_path.relative_to(repo_root)
    cfg = load_config(relative_source)
    assert Path(cfg.paths.memory_dir) == (repo_root / "memory").resolve()
    assert Path(cfg.paths.db_path) == (repo_root / "data" / "episodic.db").resolve()
    monkeypatch.chdir(tmp_path)
    assert find_repo_root() == repo_root
    assert load_config(relative_source) == cfg


def test_repo_root_can_be_overridden(example_yaml_path, tmp_path):
    (tmp_path / "config.yaml").write_bytes(example_yaml_path.read_bytes())
    cfg = load_config("config.yaml", repo_root=tmp_path)
    assert Path(cfg.paths.memory_dir) == (tmp_path / "memory").resolve()
    assert Path(cfg.paths.db_path) == (tmp_path / "data" / "episodic.db").resolve()


def test_absolute_path_kept(tmp_path, _mutate):
    absolute = str(tmp_path.resolve() / "m")
    assert _mutate("paths.memory_dir", absolute).paths.memory_dir == absolute


def test_logging_path_resolves_relative_to_root(tmp_path, _mutate):
    cfg = _mutate("logging.file", "logs/../chat.log")
    assert Path(cfg.logging.file) == (tmp_path / "chat.log").resolve()


def test_log_level_normalized(_mutate):
    assert _mutate("logging.level", "debug").logging.level == "DEBUG"


def test_integer_accepted_as_float(_mutate):
    threshold = _mutate("retrieval.sim_threshold", 1).retrieval.sim_threshold
    assert threshold == 1.0 and type(threshold) is float


@pytest.mark.parametrize(("name", "content"), [
    ("missing", None),
    ("bad-encoding", b"\xff"),
    ("bad-yaml", b"paths: ["),
    ("not-a-mapping", b"[]"),
])
def test_config_read_errors_are_wrapped(tmp_path, name, content):
    source = tmp_path / f"{name}.yaml"
    if content is not None:
        source.write_bytes(content)
    with pytest.raises(ConfigError, match="<root>:"):
        load_config(source, repo_root=tmp_path)


def test_find_repo_root_requires_both_markers(tmp_path):
    child = tmp_path / "child"
    child.mkdir()
    (tmp_path / "ARCHITECTURE.md").touch()
    (tmp_path / "config.example.yaml").touch()
    (child / "ARCHITECTURE.md").touch()
    assert find_repo_root(child) == tmp_path.resolve()
    (child / "config.example.yaml").touch()
    assert find_repo_root(child) == child.resolve()


def test_find_repo_root_requires_config_example_yaml(tmp_path, monkeypatch):
    (tmp_path / "ARCHITECTURE.md").touch()
    # --basetemp can be inside the worktree; hide only markers above this test's fake repo.
    ancestors = set(tmp_path.resolve().parents)
    is_file = Path.is_file

    def isolated_is_file(path):
        if path.name == "config.example.yaml" and path.parent in ancestors:
            return False
        return is_file(path)

    monkeypatch.setattr(Path, "is_file", isolated_is_file)
    with pytest.raises(ConfigError, match=r"no directory with ARCHITECTURE\.md and config\.example\.yaml") as exc_info:
        find_repo_root(tmp_path)
    assert "PLAN.md" not in str(exc_info.value)


def test_config_is_frozen(example_yaml_path):
    cfg = _load_example(example_yaml_path)
    for obj, field in [
        (cfg.paths, "memory_dir"), (cfg, "timezone"),
        (cfg.retrieval, "top_k_recent"), (cfg.retrieval.anchor_phrases, "recall"), (cfg.qq, "enabled"),
        (cfg.purify_backend, "kind"),
    ]:
        with pytest.raises(FrozenInstanceError):
            setattr(obj, field, getattr(obj, field))


def test_no_model_name_literals_in_config_module(repo_root):
    source = (repo_root / "app" / "config.py").read_text(encoding="utf-8")
    forbidden = ("bge-m3", "baai", "cl100k_base", "35k", "minimax-m4", "hydrogen", "gemini-", "glm-5")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not any(fragment in node.value.lower() for fragment in forbidden), node.lineno


def test_no_print_and_no_third_party_logging(repo_root):
    config = (repo_root / "app" / "config.py").read_text(encoding="utf-8")
    conftest = (repo_root / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert "print(" not in config
    assert "print(" not in conftest
    for name in ("loguru", "structlog", "logbook", "basicConfig"):
        assert name not in config


def test_network_block_sentinel():
    endpoint = ("127.0.0.1", 9)
    with socket.socket() as sock:
        for action, args, kwargs in (
            (socket.create_connection, (endpoint,), {"timeout": 1}),
            (socket.getaddrinfo, ("localhost", 80), {}),
            (sock.connect, (endpoint,), {}),
            (sock.connect_ex, (endpoint,), {}),
        ):
            with pytest.raises(RuntimeError, match="network disabled in unit tests"):
                action(*args, **kwargs)


def test_repo_cleanliness(repo_root, monkeypatch):
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "0")
    status = subprocess.run(
        ["git", "status", "--short"], cwd=repo_root, capture_output=True, text=True, check=True,
    )
    forbidden = ("config.yaml", "memory", "data", ".venv")
    for line in status.stdout.splitlines():
        for path in line[3:].split(" -> "):
            assert not path.strip('"').startswith(forbidden), line


def test_c0_defaults_when_media_and_main_chat_input_are_omitted(_mutate):
    from app.config import MediaCfg

    cfg = _mutate("media", _DELETE, ("models.main_chat_input", _DELETE))
    assert cfg.media == MediaCfg()
    assert cfg.media.enabled is False
    assert cfg.media.input == cfg.models.main_chat_input == ("image", "audio")
    assert cfg.media.max_image_bytes == 10485760
    assert cfg.media.max_audio_seconds == 60
    assert cfg.media.history_turns == 0
    assert cfg.media.max_items == 4
    assert cfg.media.max_audio_bytes == 10485760
    assert cfg.media.max_image_pixels == 40000000
    assert _mutate("media", {"enabled": True}).media == MediaCfg(enabled=True)


@pytest.mark.parametrize(("path", "value", "message"), [
    ("media.enabled", "false", "expected a boolean"),
    ("media.max_image_bytes", True, "expected an integer"),
    ("media.max_audio_seconds", True, "expected an integer"),
    ("media.history_turns", False, "expected an integer"),
    ("media.max_image_bytes", 1023, "must be at least 1024"),
    ("media.max_audio_seconds", 0, "must be at least 1"),
    ("media.max_audio_seconds", 601, "must be at most 600"),
    ("media.history_turns", -1, "must be at least 0"),
    ("media.history_turns", 11, "must be at most 10"),
])
def test_c0_media_scalar_validation(_mutate, path, value, message):
    with pytest.raises(ConfigError, match=rf"^{re.escape(f'{path}: {message}')}$"):
        _mutate(path, value)


@pytest.mark.parametrize("path", ["media.input", "models.main_chat_input"])
@pytest.mark.parametrize(("value", "suffix"), [
    ("image", ": expected a list"),
    (["audio", "video"], "[1]: must be 'image' or 'audio'"),
    ([""], "[0]: expected a non-empty string"),
    ([True], "[0]: expected a non-empty string"),
])
def test_c0_input_modality_validation(_mutate, path, value, suffix):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path + suffix)}$"):
        _mutate(path, value)


@pytest.mark.parametrize("path", ["media.input", "models.main_chat_input"])
def test_c0_empty_input_modality_list_is_allowed(_mutate, path):
    assert _get(_mutate(path, []), path) == ()


def test_c0_media_accepts_inclusive_integer_bounds(_mutate):
    cfg = _mutate("media.max_image_bytes", 1024, ("media.max_audio_seconds", 1), ("media.history_turns", 0))
    assert (cfg.media.max_image_bytes, cfg.media.max_audio_seconds, cfg.media.history_turns) == (1024, 1, 0)
    cfg = _mutate("media.max_audio_seconds", 600, ("media.history_turns", 10))
    assert (cfg.media.max_audio_seconds, cfg.media.history_turns) == (600, 10)


_C1_MEDIA_INT_DEFAULTS = {
    "media.max_items": 4,
    "media.max_audio_bytes": 10485760,
    "media.max_image_pixels": 40000000,
}


@pytest.mark.parametrize("missing", [
    "media.max_items", "media.max_audio_bytes", "media.max_image_pixels", "media",
])
def test_c1_new_media_leaves_default_when_omitted(_mutate, missing):
    from app.config import MediaCfg

    cfg = _mutate(missing, _DELETE)
    assert cfg.media == MediaCfg()
    assert {path: _get(cfg, path) for path in _C1_MEDIA_INT_DEFAULTS} == _C1_MEDIA_INT_DEFAULTS
    assert (cfg.media.enabled, cfg.media.input, cfg.media.max_image_bytes, cfg.media.max_audio_seconds) == (
        False, ("image", "audio"), 10485760, 60,
    )


def test_c1_legacy_media_section_keeps_existing_semantics(_mutate):
    legacy = {"enabled": True, "input": ["image"], "max_image_bytes": 2048, "max_audio_seconds": 30, "history_turns": 2}
    cfg = _mutate("media", legacy)
    assert (cfg.media.enabled, cfg.media.input, cfg.media.max_image_bytes, cfg.media.max_audio_seconds) == (
        True, ("image",), 2048, 30,
    )
    assert cfg.media.history_turns == 2
    assert {path: _get(cfg, path) for path in _C1_MEDIA_INT_DEFAULTS} == _C1_MEDIA_INT_DEFAULTS


def test_c1_new_media_leaves_accept_explicit_values(_mutate):
    cfg = _mutate("media.max_items", 1, ("media.max_audio_bytes", 1024), ("media.max_image_pixels", 1))
    assert (cfg.media.max_items, cfg.media.max_audio_bytes, cfg.media.max_image_pixels) == (1, 1024, 1)
    assert all(type(value) is int for value in (cfg.media.max_items, cfg.media.max_audio_bytes, cfg.media.max_image_pixels))


@pytest.mark.parametrize("path", list(_C1_MEDIA_INT_DEFAULTS))
@pytest.mark.parametrize(("value", "message"), [
    (True, "expected an integer"),
    (False, "expected an integer"),
    ("4", "expected an integer"),
    (4.0, "expected an integer"),
    (None, "expected an integer"),
    ([4], "expected an integer"),
    (0, "must be at least 1"),
    (-1, "must be at least 1"),
])
def test_c1_new_media_leaves_reject_invalid_values(_mutate, path, value, message):
    with pytest.raises(ConfigError, match=rf"^{re.escape(f'{path}: {message}')}$"):
        _mutate(path, value)


def test_c1_new_media_leaves_have_no_upper_bound(_mutate):
    cfg = _mutate("media.max_items", 10**6, ("media.max_audio_bytes", 10**9), ("media.max_image_pixels", 10**12))
    assert (cfg.media.max_items, cfg.media.max_audio_bytes, cfg.media.max_image_pixels) == (10**6, 10**9, 10**12)


def test_c1_media_unknown_field_rejected(_mutate):
    with pytest.raises(ConfigError, match=r"^media\.extra: unknown field$"):
        _mutate("media.extra", 1)


def test_c1_existing_media_bounds_unchanged_by_new_leaves(_mutate):
    with pytest.raises(ConfigError, match=r"^media\.max_image_bytes: must be at least 1024$"):
        _mutate("media.max_image_bytes", 1023, ("media.max_items", 8))
    with pytest.raises(ConfigError, match=r"^media\.max_audio_seconds: must be at most 600$"):
        _mutate("media.max_audio_seconds", 601, ("media.max_image_pixels", 1))


def test_c1_strip_rich_media_defaults_off(_mutate):
    from app.config import OutputCfg

    cfg = _mutate("output.strip_rich_media", _DELETE)
    assert cfg.output == OutputCfg()
    assert cfg.output.strip_rich_media is False
    assert _mutate("output.strip_rich_media", True).output.strip_rich_media is True
    assert _mutate("output", {"strip_rich_media": True}).output.strip_rich_media is True
    assert _mutate("output", _DELETE).output == OutputCfg()


@pytest.mark.parametrize("bad_value", ["false", 0, 1, None, []])
def test_c1_strip_rich_media_requires_bool(_mutate, bad_value):
    with pytest.raises(ConfigError, match=r"^output\.strip_rich_media: expected a boolean$"):
        _mutate("output.strip_rich_media", bad_value)


def test_c0_template_and_schema_media_leaf_order(example_yaml_path):
    template_paths = [path for path, _ in _leaves(_load_template_yaml(example_yaml_path))]
    declared_paths = [path for path, _ in iter_leaf_fields()]
    assert len(template_paths) == len(declared_paths) == 136
    assert template_paths == declared_paths
    assert declared_paths.index("models.main_chat_input") == declared_paths.index("models.embedding") + 1
    assert declared_paths.index("output.strip_rich_media") == declared_paths.index("output.drop_trailing_reminder") + 1
    # media 段顺序与「media 段最后一项」用 index 关系断言，不依赖末尾绝对切片长度。
    media_paths = [path for path in declared_paths if path.startswith("media.")]
    assert media_paths == [
        "media.enabled", "media.inbound_enabled", "media.outbound_enabled", "media.input",
        "media.max_image_bytes", "media.max_audio_seconds", "media.history_turns",
        "media.max_items", "media.max_audio_bytes", "media.max_image_pixels",
    ]
    assert declared_paths.index("media.max_image_pixels") == declared_paths.index("media.max_audio_bytes") + 1
    assert declared_paths.index("c7_enabled") == declared_paths.index("media.max_image_pixels") + 1
    assert declared_paths.index("c7e_enabled") == declared_paths.index("c7_enabled") + 1
    assert declared_paths[-10:] == ["c7e_enabled", *_G1_DEFAULTS]


# ---------- B6 回复边界加固：新增四个带默认值叶子 ----------

_B6_DEFAULTS = {
    "models.main_chat_thinking_effort": "low",
    "logging.reasoning_debug": False,
    "output.bubble_whitelist": True,
    "output.meta_guard": True,
}

_B6_PATHS = tuple(_B6_DEFAULTS)


def test_b6_new_leaves_default_when_omitted(_mutate):
    updates = tuple((path, _DELETE) for path in _B6_PATHS)
    cfg = _mutate(_B6_PATHS[0], _DELETE, *updates[1:])
    assert {path: _get(cfg, path) for path in _B6_PATHS} == _B6_DEFAULTS


def test_b6_legacy_config_without_any_new_field_still_loads(_mutate):
    from app.config import OutputCfg

    cfg = _mutate(
        "models.main_chat_thinking_effort", _DELETE,
        ("logging.reasoning_debug", _DELETE), ("output", _DELETE),
    )
    assert cfg.models.main_chat_thinking_effort == "low"
    assert cfg.logging.reasoning_debug is False
    assert cfg.output == OutputCfg()
    assert cfg.output.bubble_whitelist is cfg.output.meta_guard is True


def test_b6_partial_output_section_keeps_guard_defaults(_mutate):
    cfg = _mutate("output", {"strip_bubbles": True})
    assert cfg.output.strip_bubbles is True
    assert cfg.output.bubble_whitelist is cfg.output.meta_guard is True


def test_b6_debug_switches_accept_explicit_false(_mutate):
    cfg = _mutate(
        "output.bubble_whitelist", False,
        ("output.meta_guard", False), ("logging.reasoning_debug", True),
    )
    assert cfg.output.bubble_whitelist is False
    assert cfg.output.meta_guard is False
    assert cfg.logging.reasoning_debug is True


@pytest.mark.parametrize("value", ["none", "low", "medium", "high"])
def test_b6_thinking_effort_accepts_supported_tiers(_mutate, value):
    assert _mutate("models.main_chat_thinking_effort", value).models.main_chat_thinking_effort == value


@pytest.mark.parametrize("value", ["", "  ", "NONE", "off", "xhigh", "low ", "0"])
def test_b6_thinking_effort_rejects_unsupported_tiers(_mutate, value):
    with pytest.raises(
        ConfigError,
        match=r"^models\.main_chat_thinking_effort: must be 'none', 'low', 'medium' or 'high'$",
    ):
        _mutate("models.main_chat_thinking_effort", value)


@pytest.mark.parametrize(("path", "wrong", "kind"), [
    ("models.main_chat_thinking_effort", True, "a string"),
    ("models.main_chat_thinking_effort", 1, "a string"),
    ("models.main_chat_thinking_effort", None, "a string"),
    ("models.main_chat_thinking_effort", ["low"], "a string"),
    ("logging.reasoning_debug", "false", "a boolean"),
    ("logging.reasoning_debug", 0, "a boolean"),
    ("logging.reasoning_debug", None, "a boolean"),
    ("output.bubble_whitelist", "false", "a boolean"),
    ("output.bubble_whitelist", 1, "a boolean"),
    ("output.meta_guard", "true", "a boolean"),
    ("output.meta_guard", [], "a boolean"),
])
def test_b6_new_leaves_reject_wrong_types(_mutate, path, wrong, kind):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: expected {kind}$"):
        _mutate(path, wrong)


def test_b6_unknown_fields_still_rejected(_mutate):
    with pytest.raises(ConfigError, match=r"^models\.extra: unknown field$"):
        _mutate("models.extra", 1)
    with pytest.raises(ConfigError, match=r"^logging\.extra: unknown field$"):
        _mutate("logging.extra", 1)
    with pytest.raises(ConfigError, match=r"^output\.extra: unknown field$"):
        _mutate("output.extra", 1)


def test_b6_leaf_order_in_template_and_schema(example_yaml_path):
    template_paths = [path for path, _ in _leaves(_load_template_yaml(example_yaml_path))]
    declared_paths = [path for path, _ in iter_leaf_fields()]
    assert template_paths == declared_paths
    assert declared_paths.index("models.main_chat_thinking_effort") == (
        declared_paths.index("models.main_chat_input") + 1
    )
    assert declared_paths.index("logging.reasoning_debug") == (
        declared_paths.index("logging.turn_diagnostics") + 1
    )
    assert declared_paths.index("output.bubble_whitelist") == (
        declared_paths.index("output.strip_rich_media") + 1
    )
    assert declared_paths.index("output.meta_guard") == declared_paths.index("output.bubble_whitelist") + 1


def test_b6_existing_output_cleanup_defaults_unchanged(_mutate):
    from app.config import OutputCfg

    cfg = _mutate("output", _DELETE)
    assert cfg.output == OutputCfg()
    for name in (
        "strip_bubbles", "collapse_inner_newlines", "drop_lone_pipes",
        "drop_cjk_inner_spaces", "drop_trailing_reminder", "strip_rich_media",
    ):
        assert getattr(cfg.output, name) is False, name
    assert cfg.output.bubble_whitelist is cfg.output.meta_guard is True


def test_b6_template_documents_effort_driven_guardrails(example_yaml_path):
    text = example_yaml_path.read_text(encoding="utf-8")
    assert "main_chat_thinking_effort: low" in text
    assert "bubble_whitelist: true" in text
    assert "meta_guard: true" in text
    assert "reasoning_debug: false" in text


def test_main_chat_web_search_defaults_to_false_and_rejects_non_bool(_mutate):
    # Default: the field carries a default so an older config.yaml without it keeps loading.
    assert _mutate("models.main_chat_web_search", _DELETE).models.main_chat_web_search is False
    assert _mutate("models.main_chat_web_search", True).models.main_chat_web_search is True
    assert _mutate("models.main_chat_web_search", False).models.main_chat_web_search is False
    # A non-boolean is rejected.
    with pytest.raises(ConfigError, match=r"^models\.main_chat_web_search: expected a boolean$"):
        _mutate("models.main_chat_web_search", "yes")


def test_main_chat_web_search_template_documents_opt_in(example_yaml_path):
    text = example_yaml_path.read_text(encoding="utf-8")
    assert "main_chat_web_search: false" in text


# ---------- 本批次新增叶子：默认 = 现状行为，显式打开才改变行为 ----------

_NEW_BOOL_DEFAULTS = {
    "async_worker.mod_jobs_enabled": False,
    "session_digest.enabled": True,
    "mod_host.host_turn_enabled": True,
    "mod_host.admin_commands_enabled": True,
    "mod_host.url_body_enabled": False,
    "media.inbound_enabled": True,
    "media.outbound_enabled": True,
}

_NEW_LEAF_PATHS = (
    "models.main_chat_web_search_form",
    "async_worker.mod_jobs_enabled",
    "mod_host.host_turn_enabled",
    "mod_host.admin_commands_enabled",
    "mod_host.url_body_enabled",
    "media.inbound_enabled",
    "media.outbound_enabled",
)

_MOD_BACKEND_DEFAULTS = {
    "mod_backend.kind": "",
    "mod_backend.command": "",
    "mod_backend.workdir": "",
    "mod_backend.timeout_seconds": 0,
    "mod_backend.print_timeout": "",
}


def _legacy_config(_mutate):
    """模板中删掉全部新叶子与新段，等价于本批次改动前的旧 config.yaml。"""
    updates = [(path, _DELETE) for path in _NEW_LEAF_PATHS]
    updates.append(("session_digest", _DELETE))
    updates.append(("mod_backend", _DELETE))
    return _mutate(updates[0][0], updates[0][1], *updates[1:])


def test_legacy_config_without_any_new_leaf_still_loads(_mutate):
    cfg = _legacy_config(_mutate)
    assert cfg.models.main_chat_web_search_form == "web_search_options"
    assert {path: _get(cfg, path) for path in _NEW_BOOL_DEFAULTS} == _NEW_BOOL_DEFAULTS
    assert {path: _get(cfg, path) for path in _MOD_BACKEND_DEFAULTS} == _MOD_BACKEND_DEFAULTS
    assert cfg.async_worker.git_commit_interval_seconds == 3600
    assert cfg.models.main_chat_web_search is False


def test_new_bool_leaves_default_to_current_behaviour(_mutate):
    cfg = _legacy_config(_mutate)
    assert {path: _get(cfg, path) for path in _NEW_BOOL_DEFAULTS} == _NEW_BOOL_DEFAULTS


@pytest.mark.parametrize("path, default", _NEW_BOOL_DEFAULTS.items())
def test_new_bool_leaves_accept_explicit_values(_mutate, path, default):
    assert _get(_mutate(path, default), path) is default
    assert _get(_mutate(path, not default), path) is (not default)


@pytest.mark.parametrize("path", list(_NEW_BOOL_DEFAULTS))
@pytest.mark.parametrize("bad_value", ["false", 0, 1, None, []])
def test_new_bool_leaves_reject_non_bool(_mutate, path, bad_value):
    with pytest.raises(ConfigError, match=rf"^{re.escape(path)}: expected a boolean$"):
        _mutate(path, bad_value)


def test_main_chat_web_search_form_defaults_and_enum(_mutate):
    assert _mutate(
        "models.main_chat_web_search_form", _DELETE,
    ).models.main_chat_web_search_form == "web_search_options"
    assert _mutate(
        "models.main_chat_web_search_form", "openai_tools",
    ).models.main_chat_web_search_form == "openai_tools"
    assert _mutate(
        "models.main_chat_web_search_form", "web_search_options",
    ).models.main_chat_web_search_form == "web_search_options"


@pytest.mark.parametrize("bad_value", ["tools", "web_search", "", "WEB_SEARCH_OPTIONS", "openai"])
def test_main_chat_web_search_form_rejects_other_values(_mutate, bad_value):
    with pytest.raises(
        ConfigError,
        match=r"^models\.main_chat_web_search_form: must be 'web_search_options' or 'openai_tools'$",
    ):
        _mutate("models.main_chat_web_search_form", bad_value)


@pytest.mark.parametrize("bad_value", [True, 1, None, ["web_search_options"]])
def test_main_chat_web_search_form_rejects_non_string(_mutate, bad_value):
    with pytest.raises(ConfigError, match=r"^models\.main_chat_web_search_form: expected a string$"):
        _mutate("models.main_chat_web_search_form", bad_value)


def test_git_commit_interval_seconds_zero_disables_auto_commit(_mutate):
    assert _mutate("async_worker.git_commit_interval_seconds", 0).async_worker.git_commit_interval_seconds == 0
    assert _mutate("async_worker.git_commit_interval_seconds", 1).async_worker.git_commit_interval_seconds == 1
    with pytest.raises(
        ConfigError, match=r"^async_worker\.git_commit_interval_seconds: must be at least 0$",
    ):
        _mutate("async_worker.git_commit_interval_seconds", -1)


@pytest.mark.parametrize("bad_value", [True, 1.0, "5", None])
def test_git_commit_interval_seconds_rejects_non_integer(_mutate, bad_value):
    with pytest.raises(
        ConfigError, match=r"^async_worker\.git_commit_interval_seconds: expected an integer$",
    ):
        _mutate("async_worker.git_commit_interval_seconds", bad_value)


def test_drain_interval_seconds_still_requires_minimum_one(_mutate):
    with pytest.raises(ConfigError, match=r"^async_worker\.drain_interval_seconds: must be at least 1$"):
        _mutate("async_worker.drain_interval_seconds", 0)


def test_mod_backend_section_defaults_to_inherit(_mutate):
    cfg = _mutate("mod_backend", _DELETE)
    assert {path: _get(cfg, path) for path in _MOD_BACKEND_DEFAULTS} == _MOD_BACKEND_DEFAULTS


def test_mod_backend_kind_rejects_unsupported_values(_mutate):
    assert _mutate("mod_backend.kind", "").mod_backend.kind == ""
    assert _mutate("mod_backend.kind", "agy_cli").mod_backend.kind == "agy_cli"
    assert _mutate("mod_backend.kind", "openai").mod_backend.kind == "openai"
    for bad_value in ("openai_api", "x"):
        with pytest.raises(ConfigError, match=r"^mod_backend\.kind: must be ''.*'agy_cli'.*'openai'$"):
            _mutate("mod_backend.kind", bad_value)


@pytest.mark.parametrize("kind", ["", "openai"])
def test_mod_backend_preserves_explicit_choice_with_openai_purify(_mutate, kind):
    cfg = _mutate("purify_backend.kind", "openai", ("mod_backend.kind", kind))
    assert cfg.mod_backend.kind == kind


def test_g1_legacy_config_defaults_to_local_without_credentials(_mutate):
    cfg = _mutate("background_api", _DELETE, ("embedding_backend", _DELETE))
    assert {path: _get(cfg, path) for path in _G1_DEFAULTS} == _G1_DEFAULTS


def test_g1_partial_sections_keep_unspecified_defaults(_mutate):
    cfg = _mutate("background_api", {"model": "worker"}, ("embedding_backend", {"batch_size": 8}))
    assert {path: _get(cfg, path) for path in _G1_DEFAULTS} == {
        **_G1_DEFAULTS, "background_api.model": "worker", "embedding_backend.batch_size": 8,
    }


_REMOTE_EMBEDDING = {
    "kind": "openai_api",
    "endpoint": "https://example.invalid/v1",
    "api_key": "fake-embedding-key",
    "model": "test-embedding",
}


def test_remote_embedding_config(_mutate):
    cfg = _mutate("embedding_backend", _REMOTE_EMBEDDING)
    for field, value in _REMOTE_EMBEDDING.items():
        assert getattr(cfg.embedding_backend, field) == value
    assert cfg.embedding_backend.timeout_seconds == 60
    assert cfg.embedding_backend.batch_size == 32
    with pytest.raises(ConfigError, match=r"embedding_backend\.kind"):
        _mutate("embedding_backend.kind", "unknown")


@pytest.mark.parametrize("field", ["endpoint", "api_key", "model"])
def test_remote_embedding_requires_connection_fields(_mutate, field):
    remote = _REMOTE_EMBEDDING.copy()
    del remote[field]
    with pytest.raises(ConfigError, match=rf"embedding_backend\.{field}"):
        _mutate("embedding_backend", remote)


@pytest.mark.parametrize("field", ["timeout_seconds", "batch_size"])
@pytest.mark.parametrize("value", [0, -1, 1.5, True])
def test_remote_embedding_requires_positive_integers(_mutate, field, value):
    with pytest.raises(ConfigError, match=rf"embedding_backend\.{field}"):
        _mutate("embedding_backend", {**_REMOTE_EMBEDDING, field: value})


def test_byok_template_only_needs_main_key_and_model(repo_root, tmp_path):
    template = _load_template_yaml(repo_root / "config.byok.example.yaml")
    template["api_keys"]["gemini"] = "fake-main-key"
    template["models"]["main_chat"] = "test-main"
    source = tmp_path / "config.yaml"
    source.write_text(yaml.safe_dump(template, allow_unicode=True), encoding="utf-8")
    cfg = load_config(source, repo_root=tmp_path)
    assert cfg.api_keys.gemini == "fake-main-key"
    assert cfg.models.main_chat == "test-main"
    assert cfg.api_keys.glm == cfg.api_keys.minimax == cfg.background_api.api_key == ""
    assert cfg.purify_backend.kind == cfg.mod_backend.kind == "openai"
    assert cfg.c7_enabled is False
    assert cfg.c7e_enabled is False


def test_mod_backend_workdir_resolution(_mutate, tmp_path):
    assert _mutate("mod_backend.workdir", "").mod_backend.workdir == ""
    assert _mutate("mod_backend.workdir", "isolated/mod").mod_backend.workdir == str(
        (tmp_path / "isolated" / "mod").resolve()
    )
    absolute = (tmp_path / "base").as_posix() + "/../custom"
    assert _mutate("mod_backend.workdir", absolute).mod_backend.workdir == absolute


def test_mod_backend_timeout_seconds_validation(_mutate):
    assert _mutate("mod_backend.timeout_seconds", 0).mod_backend.timeout_seconds == 0
    assert _mutate("mod_backend.timeout_seconds", 30).mod_backend.timeout_seconds == 30
    with pytest.raises(ConfigError, match=r"^mod_backend\.timeout_seconds: must be at least 0$"):
        _mutate("mod_backend.timeout_seconds", -1)
    with pytest.raises(ConfigError, match=r"^mod_backend\.timeout_seconds: expected an integer$"):
        _mutate("mod_backend.timeout_seconds", True)


def test_mod_backend_and_session_digest_are_strict(_mutate):
    with pytest.raises(ConfigError, match=r"^mod_backend\.extra: unknown field$"):
        _mutate("mod_backend.extra", 1)
    with pytest.raises(ConfigError, match=r"^mod_backend: expected a mapping$"):
        _mutate("mod_backend", [])
    with pytest.raises(ConfigError, match=r"^session_digest\.extra: unknown field$"):
        _mutate("session_digest.extra", 1)
    with pytest.raises(ConfigError, match=r"^session_digest: expected a mapping$"):
        _mutate("session_digest", [])


def test_new_leaf_order_in_template_and_schema(example_yaml_path):
    template_paths = [path for path, _ in _leaves(_load_template_yaml(example_yaml_path))]
    declared_paths = [path for path, _ in iter_leaf_fields()]
    assert template_paths == declared_paths
    assert declared_paths.index("models.main_chat_web_search_form") == (
        declared_paths.index("models.main_chat_web_search") + 1
    )
    assert declared_paths.index("async_worker.mod_jobs_enabled") == (
        declared_paths.index("async_worker.drain_interval_seconds") + 1
    )
    assert declared_paths.index("mod_host.host_turn_enabled") == declared_paths.index("mod_host.backend") + 1
    assert declared_paths.index("mod_host.admin_commands_enabled") == (
        declared_paths.index("mod_host.host_turn_enabled") + 1
    )
    assert declared_paths.index("mod_host.host_turn_timeout_seconds") == (
        declared_paths.index("mod_host.admin_commands_enabled") + 1
    )
    assert declared_paths.index("mod_host.url_body_enabled") == (
        declared_paths.index("mod_host.host_turn_timeout_seconds") + 1
    )
    assert declared_paths.index("session_digest.enabled") == (
        declared_paths.index("mod_host.url_body_enabled") + 1
    )
    assert declared_paths.index("mod_backend.kind") == declared_paths.index("session_digest.enabled") + 1
    assert declared_paths.index("media.inbound_enabled") == declared_paths.index("media.enabled") + 1
    assert declared_paths.index("media.outbound_enabled") == declared_paths.index("media.inbound_enabled") + 1
    assert declared_paths.index("media.input") == declared_paths.index("media.outbound_enabled") + 1


# ---------- C7 记忆双轨开关：默认关闭 = 现状行为逐字节不变 ----------

_C7_PATHS = ("c7_enabled", "c7e_enabled")


def test_c7_leaves_default_to_false_when_omitted(_mutate):
    """旧 config.yaml 不含这两个键时仍可加载，且一律为 False（关闭态）。"""
    cfg = _mutate("c7_enabled", _DELETE, ("c7e_enabled", _DELETE))
    assert cfg.c7_enabled is False
    assert cfg.c7e_enabled is False


def test_c7_leaves_default_to_false_in_template(example_yaml_path):
    cfg = _load_example(example_yaml_path)
    assert cfg.c7_enabled is False
    assert cfg.c7e_enabled is False


@pytest.mark.parametrize("path", _C7_PATHS)
@pytest.mark.parametrize("value", [True, False])
def test_c7_leaves_accept_explicit_booleans(_mutate, path, value):
    assert _get(_mutate(path, value), path) is value


@pytest.mark.parametrize("path", _C7_PATHS)
@pytest.mark.parametrize("bad_value", ["false", 0, 1, None, []])
def test_c7_leaves_reject_non_bool(_mutate, path, bad_value):
    with pytest.raises(ConfigError, match=rf"^{path}: expected a boolean$"):
        _mutate(path, bad_value)


def test_c7_root_unknown_field_still_rejected(_mutate):
    """未知字段严格拒绝契约不得因新增叶子而放宽。"""
    with pytest.raises(ConfigError, match=r"^c7_extra: unknown field$"):
        _mutate("c7_extra", 1)
    with pytest.raises(ConfigError, match=r"^c7e_enabled_extra: unknown field$"):
        _mutate("c7e_enabled_extra", 1)


def test_c7_template_documents_default_off(example_yaml_path):
    text = example_yaml_path.read_text(encoding="utf-8")
    assert "c7_enabled: false" in text
    assert "c7e_enabled: false" in text


# ---------- URL 正文读取 / URL 版代读开关：默认关闭 = 现状行为逐字节不变 ----------

_URL_BODY_PATH = "mod_host.url_body_enabled"


def test_url_body_enabled_defaults_to_false_when_omitted(_mutate):
    """旧 config.yaml 不含该键（或整个 mod_host 段缺失）时仍可加载，且一律为 False。"""
    assert _mutate(_URL_BODY_PATH, _DELETE).mod_host.url_body_enabled is False
    assert _mutate("mod_host", _DELETE).mod_host.url_body_enabled is False
    partial = _mutate("mod_host", {"enabled": True})
    assert partial.mod_host.url_body_enabled is False
    assert partial.mod_host.host_turn_enabled is True
    assert partial.mod_host.host_turn_timeout_seconds == 0.0


def test_url_body_enabled_defaults_to_false_in_template(example_yaml_path):
    assert _load_example(example_yaml_path).mod_host.url_body_enabled is False


@pytest.mark.parametrize("value", [True, False])
def test_url_body_enabled_accepts_explicit_booleans(_mutate, value):
    assert _get(_mutate(_URL_BODY_PATH, value), _URL_BODY_PATH) is value


@pytest.mark.parametrize("bad_value", ["false", "true", 0, 1, None, [], 1.0])
def test_url_body_enabled_rejects_non_bool(_mutate, bad_value):
    with pytest.raises(ConfigError, match=r"^mod_host\.url_body_enabled: expected a boolean$"):
        _mutate(_URL_BODY_PATH, bad_value)


def test_url_body_enabled_does_not_relax_mod_host_strictness(_mutate):
    with pytest.raises(ConfigError, match=r"^mod_host\.extra: unknown field$"):
        _mutate("mod_host.extra", 1, (_URL_BODY_PATH, True))
    with pytest.raises(ConfigError, match=r"^mod_host: expected a mapping$"):
        _mutate("mod_host", [])


def test_url_body_enabled_template_documents_default_off(example_yaml_path):
    text = example_yaml_path.read_text(encoding="utf-8")
    assert "url_body_enabled: false" in text
    # 其它 mod_host 开关默认值不受影响。
    raw = _load_template_yaml(example_yaml_path)["mod_host"]
    assert raw["enabled"] is False
    assert raw["host_turn_timeout_seconds"] == 0.0


# ---------- 后台 Worker 思考档位可配：默认 none = 现状行为零变更 ----------

_BG_EFFORT_PATH = "models.background_thinking_effort"


def test_background_thinking_effort_defaults_to_none_when_omitted(_mutate):
    """旧 config.yaml 不写该字段时必须仍为 none（后台仍显式关闭深度思考）。"""
    assert _mutate(_BG_EFFORT_PATH, _DELETE).models.background_thinking_effort == "none"


def test_background_thinking_effort_default_in_template(example_yaml_path):
    assert _load_example(example_yaml_path).models.background_thinking_effort == "none"


@pytest.mark.parametrize("value", ["none", "low", "medium", "high"])
def test_background_thinking_effort_accepts_supported_tiers(_mutate, value):
    assert _get(_mutate(_BG_EFFORT_PATH, value), _BG_EFFORT_PATH) == value


@pytest.mark.parametrize("value", ["", "  ", "NONE", "off", "xhigh", "low ", " low", "0"])
def test_background_thinking_effort_rejects_unsupported_tiers(_mutate, value):
    with pytest.raises(
        ConfigError,
        match=r"^models\.background_thinking_effort: must be 'none', 'low', 'medium' or 'high'$",
    ):
        _mutate(_BG_EFFORT_PATH, value)


@pytest.mark.parametrize("bad_value", [0, 1, True, False, None, ["low"], 1.0])
def test_background_thinking_effort_rejects_non_string(_mutate, bad_value):
    with pytest.raises(ConfigError, match=r"^models\.background_thinking_effort: expected a string$"):
        _mutate(_BG_EFFORT_PATH, bad_value)


def test_background_thinking_effort_is_last_models_leaf(example_yaml_path):
    declared_paths = [path for path, _ in iter_leaf_fields()]
    template_paths = [path for path, _ in _leaves(_load_template_yaml(example_yaml_path))]
    assert template_paths == declared_paths
    models_paths = [path for path in declared_paths if path.startswith("models.")]
    assert models_paths[-1] == _BG_EFFORT_PATH
    assert declared_paths.index(_BG_EFFORT_PATH) == declared_paths.index("models.main_chat_prompt_cache") + 1


def test_background_thinking_effort_does_not_touch_main_chat_default(_mutate):
    cfg = _mutate(_BG_EFFORT_PATH, "low")
    assert cfg.models.background_thinking_effort == "low"
    assert cfg.models.main_chat_thinking_effort == "low"
    assert cfg.models.disable_thinking_kwargs is True


def test_background_thinking_effort_template_documents_default_none(example_yaml_path):
    text = example_yaml_path.read_text(encoding="utf-8")
    assert "background_thinking_effort: none" in text
