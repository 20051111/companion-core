"""Embedding interfaces and unit-normalized float32 implementations."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

import httpx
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

    @property
    def model(self) -> str:
        return self._model_name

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


class EmbeddingRequestError(RuntimeError):
    """The remote embedding request failed."""


class EmbeddingResponseError(ValueError):
    """The remote embedding response cannot be used."""


class OpenAICompatEmbedder:
    def __init__(
        self,
        endpoint: str,
        api_key: str,
        model: str,
        timeout_seconds: float = 60,
        batch_size: int = 32,
    ):
        for name, value in (("endpoint", endpoint), ("api_key", api_key), ("model", model)):
            if not value or not value.strip():
                raise ValueError(f"embedding_backend.{name} is required")
        if timeout_seconds <= 0 or batch_size < 1:
            raise ValueError("embedding timeout_seconds and batch_size must be positive")
        self._url = endpoint.strip().rstrip("/") + "/embeddings"
        self._api_key = api_key.strip()
        self.model = model.strip()
        self._timeout = timeout_seconds
        self._batch_size = batch_size
        self.dim: int | None = None

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        if len(texts) == 0:
            return np.empty((0, self.dim or 0), dtype=np.float32)

        batches = []
        dim = self.dim
        headers = {"Authorization": f"Bearer {self._api_key}"}
        try:
            with httpx.Client(headers=headers, timeout=self._timeout) as client:
                for start in range(0, len(texts), self._batch_size):
                    batch = list(texts[start : start + self._batch_size])
                    response = client.post(self._url, json={"model": self.model, "input": batch})
                    response.raise_for_status()
                    rows = self._parse_batch(response, len(batch))
                    if dim is not None and rows.shape[1] != dim:
                        raise ValueError(
                            f"embedding dimension changed: expected {dim}, got {rows.shape[1]}"
                        )
                    dim = rows.shape[1]
                    batches.append(rows)
        except httpx.HTTPStatusError as exc:
            raise EmbeddingRequestError(
                f"远程 embedding API 返回 HTTP {exc.response.status_code}，请检查 embedding_backend 配置和服务状态"
            ) from None
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeEncodeError) as exc:
            raise EmbeddingRequestError(
                f"远程 embedding 请求失败（{type(exc).__name__}），请检查 embedding_backend.endpoint 和网络连接"
            ) from None
        except ValueError as exc:
            raise EmbeddingResponseError(f"远程 embedding 响应异常：{exc}") from None

        # A failed first call must not lock the dimension to a partial result.
        self.dim = dim
        return np.concatenate(batches, axis=0)

    @staticmethod
    def _parse_batch(response: httpx.Response, count: int) -> np.ndarray:
        try:
            payload = response.json()
        except ValueError:
            raise ValueError("embedding response is not valid JSON") from None
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list) or len(data) != count:
            raise ValueError(f"embedding response must contain {count} data rows")

        ordered = [None] * count
        for item in data:
            index = item.get("index") if isinstance(item, dict) else None
            if type(index) is not int or not 0 <= index < count or ordered[index] is not None:
                raise ValueError("invalid or duplicate embedding response index")
            vector = item.get("embedding")
            if not isinstance(vector, list) or not vector:
                raise ValueError("embedding response requires nonempty vectors")
            ordered[index] = vector

        try:
            rows = np.asarray(ordered)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("invalid or inconsistent embedding dimensions") from None
        if rows.ndim != 2 or rows.dtype.kind not in "iuf":
            raise ValueError("embedding response must contain numeric vectors")
        return _normalize_rows(rows)
