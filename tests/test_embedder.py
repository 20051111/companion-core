import ast
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
import yaml

from app.embedder import Embedder, FakeEmbedder


def test_fake_embedder_deterministic():
    embedder = FakeEmbedder()
    assert np.array_equal(embedder.embed(["同一段文本"]), embedder.embed(["同一段文本"]))


def test_fake_embedder_l2_norm_and_dim():
    dim = 19
    embedder = FakeEmbedder(dim)
    rows = embedder.embed([f"text {i}" for i in range(10)])
    assert embedder.dim == dim
    assert rows.shape == (10, dim)
    assert rows.dtype == np.float32
    np.testing.assert_allclose(np.linalg.norm(rows, axis=1), 1, rtol=0, atol=1e-6)
    assert embedder.embed([]).shape == (0, dim)


def test_fake_embedder_explicit_vector_mapping():
    embedder = FakeEmbedder(dim=2, vectors={"a": [3.0, 4.0]})
    np.testing.assert_allclose(embedder.embed(["a"])[0], [0.6, 0.8], atol=1e-6)


def test_fake_embedder_dim_validation():
    with pytest.raises(ValueError):
        FakeEmbedder(dim=0)


def test_fastembed_import_is_lazy():
    source = (Path(__file__).resolve().parents[1] / "app" / "embedder.py").read_text(encoding="utf-8")
    top_level_imports = set()
    for node in ast.parse(source).body:
        if isinstance(node, ast.Import):
            top_level_imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.add(node.module.split(".")[0])
    assert top_level_imports.isdisjoint({"fastembed", "sentence_transformers"})
    assert not any(token in source for token in ("print(", "bge-m3", "BAAI"))


def test_embedder_protocol_shape():
    assert isinstance(FakeEmbedder(8), Embedder)


def test_fake_embedder_handles_nonfinite_digest_words(monkeypatch):
    digest = bytes.fromhex("0000c07f0000807f") * 4  # Alternating NaN and infinity.
    monkeypatch.setattr(hashlib, "sha256", lambda _: SimpleNamespace(digest=lambda: digest))
    row = FakeEmbedder(dim=2).embed(["text"])[0]
    np.testing.assert_array_equal(row, [1, 0])


_REMOTE = dict(endpoint="https://vectors.invalid/v1/", api_key="fake-vector-key",
               model="test-vector", timeout_seconds=7, batch_size=2)


@pytest.fixture
def vector_api(monkeypatch):
    api = SimpleNamespace(batches=[], vectors={}, status=200)

    def respond(request):
        assert request.method == "POST"
        assert str(request.url) == "https://vectors.invalid/v1/embeddings"
        assert request.headers["authorization"] == "Bearer fake-vector-key"
        assert request.extensions["timeout"]["read"] == 7
        body = json.loads(request.content)
        assert body["model"] == "test-vector"
        texts = body["input"]
        assert isinstance(texts, list) and 0 < len(texts) <= 2
        api.batches.append(texts)
        if api.status != 200:
            return httpx.Response(api.status, json={"error": {"message": "service unavailable"}})
        data = [{"index": i, "embedding": api.vectors.get(text, [3, 4])}
                for i, text in enumerate(texts)]
        return httpx.Response(200, json={"data": data[::-1]})

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request",
                        lambda self, request: transport.handle_request(request))
    return api


def test_remote_embedding_batches_restore_indices_and_normalize(vector_api):
    from app.embedder import OpenAICompatEmbedder

    backend = OpenAICompatEmbedder(**_REMOTE)
    assert isinstance(backend, Embedder)
    assert backend.embed([]).shape == (0, 0)
    assert backend.dim is None
    vector_api.vectors.update({"乙": [0, -2], "丙": [-4, 3], "丁": [8, 0], "戊": [0, 7]})
    rows = backend.embed(list("甲乙丙丁戊"))
    assert backend.dim == 2
    assert rows.shape == (5, 2)
    assert rows.dtype == np.float32
    np.testing.assert_allclose(rows, [[.6, .8], [0, -1], [-.8, .6], [1, 0], [0, 1]], atol=1e-6)
    np.testing.assert_allclose(np.linalg.norm(rows, axis=1), 1, atol=1e-6)
    assert backend.embed([]).shape == (0, 2)
    assert vector_api.batches == [["甲", "乙"], ["丙", "丁"], ["戊"]]


@pytest.mark.parametrize("separate_calls", [False, True], ids=["across-batches", "across-calls"])
def test_remote_rejects_dimension_change(vector_api, separate_calls):
    from app.embedder import OpenAICompatEmbedder

    backend = OpenAICompatEmbedder(**_REMOTE)
    vector_api.vectors["changed"] = [1, 2, 3]
    texts = ["first", "second", "changed"]
    if separate_calls:
        backend.embed(texts[:2])
        assert backend.dim == 2
        texts = texts[2:]
    with pytest.raises(ValueError, match="dimension"):
        backend.embed(texts)
    assert backend.dim == (2 if separate_calls else None)
    assert vector_api.batches == [["first", "second"], ["changed"]]


def test_remote_http_error_is_reported(vector_api):
    from app.embedder import OpenAICompatEmbedder

    vector_api.status = 503
    with pytest.raises(RuntimeError, match="503"):
        OpenAICompatEmbedder(**_REMOTE).embed(["query"])


@pytest.fixture
def embedding_config(tmp_path, example_yaml_path):
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir(exist_ok=True)
    (memory_dir / "SOUL.md").write_text("测试助手\n", encoding="utf-8")
    (memory_dir / "USER.md").write_text("测试用户\n", encoding="utf-8")

    def write_config(remote=None):
        cfg = yaml.safe_load(example_yaml_path.read_text(encoding="utf-8"))
        cfg["paths"] = {"memory_dir": str(memory_dir), "db_path": str(tmp_path / "test.db")}
        cfg["mod_host"].update(enabled=False, data_dir=str(tmp_path / "modsdata"),
                               config_dir=str(tmp_path / "config" / "mods"))
        cfg["purify_backend"].update(kind="openai", workdir=str(tmp_path / "agy"))
        cfg["api_keys"]["gemini"] = "fake-chat-key"
        cfg["models"]["embedding"] = "test-local-model"
        if remote is None:
            cfg.pop("embedding_backend")
        else:
            cfg["embedding_backend"] = dict(kind="openai_api", **remote)
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        return path

    return write_config


@pytest.mark.parametrize("missing", ["endpoint", "api_key", "model"])
def test_remote_config_reports_missing_field(embedding_config, missing):
    from app.config import ConfigError, load_config

    from app.embedder import OpenAICompatEmbedder

    settings = {**_REMOTE, missing: ""}
    field = rf"embedding_backend\.{missing}"
    path = embedding_config(settings)
    with pytest.raises(ConfigError, match=field):
        load_config(path)
    with pytest.raises(ValueError, match=field):
        OpenAICompatEmbedder(**settings)


def test_cli_reports_remote_embedding_503_without_local_fallback(
    embedding_config, vector_api, monkeypatch, capsys,
):
    from app import cli_chat
    from app.embedder import FastEmbedEmbedder

    path = embedding_config(_REMOTE)
    vector_api.status = 503
    build_core = cli_chat.build_core
    monkeypatch.setattr(cli_chat, "build_core", lambda: build_core(path))
    monkeypatch.setattr(cli_chat, "_default_client_factory", lambda *args, **kwargs: SimpleNamespace())
    monkeypatch.setattr(cli_chat, "OpenAICompatClient", lambda **kwargs: SimpleNamespace())

    def reject_local_model(*args, **kwargs):
        pytest.fail("远程向量服务失败时不应回退到本地模型")

    monkeypatch.setattr(FastEmbedEmbedder, "__init__", reject_local_model)
    assert cli_chat.main() == 1
    assert vector_api.batches
    error = capsys.readouterr().err
    assert "启动失败" in error
    assert "503" in error


@pytest.mark.parametrize("mode", ["default", "remote", "injected"])
def test_build_core_embedding_selection(mode, embedding_config, vector_api, monkeypatch):
    from app import cli_chat
    from app.embedder import FastEmbedEmbedder, OpenAICompatEmbedder

    local = FakeEmbedder(4)

    def local_embed(self, texts):
        assert mode == "default"
        assert self._model_name == "test-local-model"
        self.dim = local.dim
        return local.embed(texts)

    monkeypatch.setattr(FastEmbedEmbedder, "embed", local_embed)
    monkeypatch.setattr(cli_chat, "_default_client_factory", lambda *args, **kwargs: SimpleNamespace())
    monkeypatch.setattr(cli_chat, "OpenAICompatClient", lambda **kwargs: SimpleNamespace())
    path = embedding_config(None if mode == "default" else _REMOTE)
    injected = FakeEmbedder(6) if mode == "injected" else None
    core = cli_chat.build_core(path, embedder=injected)
    with core.store:
        selected = core.retriever._embedder
        assert core.pager._embedder is selected
        if mode == "injected":
            assert selected is injected
        elif mode == "remote":
            assert isinstance(selected, OpenAICompatEmbedder)
        else:
            assert isinstance(selected, FastEmbedEmbedder)
        assert bool(vector_api.batches) == (mode == "remote")


def test_configured_remote_reports_runtime_failures_as_core_errors(embedding_config, vector_api):
    from app.cli_chat import build_embedder
    from app.config import load_config
    from app.core import CoreError

    backend = build_embedder(load_config(embedding_config(_REMOTE)))
    assert backend.embed(["probe"]).shape == (1, 2)

    vector_api.status = 503
    with pytest.raises(CoreError, match="HTTP 503"):
        backend.embed(["query"])

    vector_api.status = 200
    vector_api.vectors["query"] = [1, 2, 3]
    with pytest.raises(CoreError, match="dimension changed: expected 2, got 3"):
        backend.embed(["query"])


@pytest.fixture
def local_config(embedding_config, monkeypatch):
    from app import cli_chat

    monkeypatch.setattr(cli_chat, "_default_client_factory", lambda *args, **kwargs: SimpleNamespace())
    monkeypatch.setattr(cli_chat, "OpenAICompatClient", lambda **kwargs: SimpleNamespace())
    return embedding_config()


def _open_store(path):
    from app.config import load_config
    from app.store import Store

    cfg = load_config(path)
    return Store(cfg.paths.db_path, categories=cfg.pager.categories)


def _lock(store):
    return store.get_state("embedding_model"), store.get_state("embedding_dim")


def test_embedding_lock_survives_restart_and_rejects_same_width_model(local_config, embedding_config):
    from app.cli_chat import build_core
    from app.core import CoreError

    for _ in range(2):
        with build_core(local_config, embedder=FakeEmbedder(4)).store as store:
            assert _lock(store) == ("test-local-model", "4")
    # Non-empty store must still reject a same-width model switch until /reembed runs.
    with _open_store(local_config) as store:
        store.insert("已有记忆", FakeEmbedder(4).embed(["已有记忆"])[0])

    changed = embedding_config(_REMOTE)
    with pytest.raises(CoreError, match="Re-embed") as exc:
        build_core(changed, embedder=FakeEmbedder(4))
    assert "test-local-model" in str(exc.value)
    assert _REMOTE["model"] in str(exc.value)
    with _open_store(changed) as store:
        assert _lock(store) == ("test-local-model", "4")


def test_legacy_store_rejects_incompatible_archived_vector(local_config):
    from app.cli_chat import build_core
    from app.core import CoreError

    with _open_store(local_config) as store:
        store.insert("当前事实", FakeEmbedder(4).embed(["当前事实"])[0])
        old_id = store.insert("旧事实", FakeEmbedder(2).embed(["旧事实"])[0])
        store.archive_memories([old_id])
    with pytest.raises(CoreError, match="Re-embed"):
        build_core(local_config, embedder=FakeEmbedder(4))
    with _open_store(local_config) as store:
        assert _lock(store) == (None, None)


@pytest.fixture
def locked_memories(local_config):
    from app.cli_chat import build_core

    old = FakeEmbedder(2)
    facts = {"active": "用户喜欢喝红茶", "archived": "用户曾经喜欢咖啡"}
    with build_core(local_config, embedder=old).store as store:
        for key, text in facts.items():
            store.insert(text, old.embed([text])[0], memory_id=key)
        store.archive_memories(["archived"])
    return facts


def _snapshot(store):
    return (_lock(store), store.get_state("embedding_rebuilding"),
            {m.id: (m.fact_text, m.embedding.tobytes()) for m in store.all_memories()})


def test_reembed_from_config_restores_recall_after_dimension_change(local_config, locked_memories):
    from app.cli_chat import build_core
    from app.core import CoreError
    from app.reembed import reembed_from_config

    query = "我喜欢喝什么茶"
    new = FakeEmbedder(3, vectors={query: [1, 0, 0], locked_memories["active"]: [1, 0, 0],
                                   locked_memories["archived"]: [0, 1, 0]})
    with pytest.raises(CoreError, match=r"维度.*2.*维度.*3.*Re-embed"):
        build_core(local_config, embedder=new)

    with _open_store(local_config) as store:
        before = _snapshot(store)
    assert reembed_from_config(local_config, embedder=new, dry_run=True) == len(locked_memories)
    with _open_store(local_config) as store:
        assert _snapshot(store) == before

    progress = []
    count = reembed_from_config(local_config, embedder=new,
                                progress=lambda done, total: progress.append((done, total)))
    assert count == len(locked_memories)
    assert progress == [(1, 2), (2, 2)]
    core = build_core(local_config, embedder=new)
    with core.store as store:
        assert _lock(store) == ("test-local-model", "3")
        rows = store.all_memories()
        assert {m.id: m.fact_text for m in rows} == locked_memories
        for memory in rows:
            np.testing.assert_array_equal(memory.embedding, new.embed([memory.fact_text])[0])
        assert [m.id for m in store.active_memories()] == ["active"]
        assert [hit.memory.id for hit in core.retriever.search(query)] == ["active"]


def test_failed_remote_reembed_preserves_existing_lock_and_vectors(
    locked_memories, embedding_config, vector_api,
):
    from app.core import CoreError
    from app.reembed import reembed_from_config

    path = embedding_config(_REMOTE)
    with _open_store(path) as store:
        before = _snapshot(store)
        assert _lock(store) == ("test-local-model", "2")
    vector_api.status = 503
    with pytest.raises(CoreError, match="503"):
        reembed_from_config(path)
    assert set(vector_api.batches[0]) == set(locked_memories.values())
    with _open_store(path) as store:
        assert _snapshot(store) == before
