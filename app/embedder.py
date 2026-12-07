"""Embedding interfaces and unit-normalized float32 implementations."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

import numpy as np

logger = logging.getLogger(__name__)


@runtime_checkable
class Embedder(Protocol):
    def embed(self, texts: Sequence[str]) -> np.ndarray:
        """Return a float32 matrix with one unit vector per input text."""
        ...


def _normalize_rows(vectors: np.ndarray) -> np.ndarray:
    # Digest-derived float32 values can have very large or very small magnitudes.
    wide = vectors.astype(np.float64)
    norms = np.linalg.norm(wide, axis=1, keepdims=True)
    if np.any(~np.isfinite(norms) | (norms == 0)):
        raise ValueError("embedding rows must be finite and nonzero")
    return (wide / norms).astype(np.float32)


class FakeEmbedder:
    def __init__(self, dim: int = 16, *, vectors: dict[str, np.ndarray] | None = None):
        if dim < 1:
            raise ValueError("embedding dimension must be positive")
        self.dim = dim
        self._vectors = {} if vectors is None else dict(vectors)

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        rows = np.empty((len(texts), self.dim), dtype=np.float32)
        size = self.dim * np.dtype(np.float32).itemsize
        for i, text in enumerate(texts):
            if text in self._vectors:
                vector = np.asarray(self._vectors[text], dtype=np.float32)
                if vector.shape != (self.dim,):
                    raise ValueError(f"explicit embedding must have shape ({self.dim},)")
                rows[i] = vector
                continue

            digest = hashlib.sha256(text.encode()).digest()
            repeated = digest * ((size + len(digest) - 1) // len(digest))
            rows[i] = np.frombuffer(repeated[:size], dtype="<f4")
            # Arbitrary digest bits may encode NaN or infinity, not a real vector.
            rows[i, ~np.isfinite(rows[i])] = 0
            if not np.any(rows[i]):
                rows[i, 0] = 1

        return _normalize_rows(rows)


class FastEmbedEmbedder:
    def __init__(self, model_name: str, *, dim: int | None = None):
        self._model_name = model_name
        self.dim = dim
        self._model = None
        self._result_dim: int | None = None

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        if len(texts) == 0:
            return np.empty((0, self.dim or 0), dtype=np.float32)

        if self._model is None:
            from fastembed import TextEmbedding

            logger.debug("Initializing embedding backend")
            self._model = TextEmbedding(model_name=self._model_name)

        rows = np.asarray(list(self._model.embed(texts)), dtype=np.float32)
        normalized = _normalize_rows(rows)
        result_dim = normalized.shape[1]
        if self._result_dim is None:
            self._result_dim = self.dim = result_dim
        elif result_dim != self._result_dim:
            raise ValueError("embedding backend changed dimensions")
        return normalized
