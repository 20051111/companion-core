"""Stage 0 acceptance tests for the config contract and isolation baseline."""

import ast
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


def test_template_has_exactly_42_leaves(example_yaml_path):
    template = _load_template_yaml(example_yaml_path)
    assert set(template) == {
        "paths", "api_keys", "endpoints", "models", "window", "retrieval", "pager", "logging", "timezone",
    }
    leaves = dict(_leaves(template))
    assert len(leaves) == 42
    assert {path for path, value in leaves.items() if isinstance(value, list)} == {
        "retrieval.anchor_phrases.recall", "retrieval.anchor_phrases.decision", "pager.categories",
    }


def test_leaf_set_matches_dataclass_fields_both_ways(example_yaml_path, _mutate):
    template_leaves = dict(_leaves(_load_template_yaml(example_yaml_path)))
    declared = list(iter_leaf_fields())
    dataclass_leaves = dict(declared)
    assert len(declared) == 42
    assert template_leaves.keys() == dataclass_leaves.keys()
    assert list(dataclass_leaves) == list(template_leaves)
    for path, value in template_leaves.items():
        assert dataclass_leaves[path] == (tuple[str, ...] if isinstance(value, list) else type(value))
    with pytest.raises(ConfigError, match=r"pager\.extra.*unknown"):
        _mutate("pager.extra", 1)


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
        "models.fast_worker_b": "",
        "models.main_chat_protocol": "google",
        "models.disable_thinking_kwargs": True,
        "models.embedding": "intfloat/multilingual-e5-large",
        "window.hard_limit_tokens": 35000,
        "window.evict_target_tokens": 15000,
        "window.token_estimator": "tiktoken",
        "window.tiktoken_encoding": "cl100k_base",
        "window.archive_backups": 5,
        "retrieval.noise_gate_max_len": 4,
        "retrieval.sim_threshold": 0.55,
        "retrieval.top_k_recent": 3,
        "retrieval.top_k_far": 2,
        "retrieval.anchor_threshold": 0.62,
        "retrieval.recall_anchor_sim_threshold": 0.45,
        "retrieval.recall_anchor_top_k": 8,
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
        "pager.purify_max_retries": 1,
        "pager.categories": ("fact", "principle", "lesson"),
        "logging.level": "INFO",
        "logging.format": "%(asctime)s %(levelname)s %(name)s %(message)s",
        "logging.file": "",
        "timezone": "Asia/Shanghai",
    }
    assert len(expected) == 42
    for path, value in expected.items():
        assert _get(cfg, path) == value, path
    assert isinstance(cfg.window.hard_limit_tokens, int)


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


def test_template_embedding_is_supported_by_fastembed(example_yaml_path):
    text = example_yaml_path.read_text(encoding="utf-8")
    assert "intfloat/multilingual-e5-large" in text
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
    (tmp_path / "PLAN.md").touch()
    (child / "ARCHITECTURE.md").touch()
    assert find_repo_root(child) == tmp_path.resolve()
    (child / "PLAN.md").touch()
    assert find_repo_root(child) == child.resolve()


def test_config_is_frozen(example_yaml_path):
    cfg = _load_example(example_yaml_path)
    for obj, field in [
        (cfg.paths, "memory_dir"), (cfg, "timezone"),
        (cfg.retrieval, "top_k_recent"), (cfg.retrieval.anchor_phrases, "recall"),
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
