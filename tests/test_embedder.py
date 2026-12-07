import ast
import hashlib
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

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
