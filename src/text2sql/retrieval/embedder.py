"""Embedding models behind a tiny interface, plus a content-addressed disk cache."""
from __future__ import annotations

import hashlib
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Protocol

import numpy as np

DEFAULT_MODEL = "BAAI/bge-small-en-v1.5"


class Embedder(Protocol):
    model_name: str

    def embed_documents(self, texts: list[str]) -> np.ndarray: ...

    def embed_query(self, text: str) -> np.ndarray: ...


def l2_normalize(m: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(m, axis=-1, keepdims=True)
    return m / np.where(norms == 0, 1, norms)


class FastEmbedEmbedder:
    """Local ONNX model via fastembed. Downloaded once (~64 MB) into cache_dir.
    Vectors are L2-normalised, so a dot product is the cosine similarity."""

    def __init__(self, model_name: str = DEFAULT_MODEL, cache_dir: str = ".cache/fastembed"):
        self.model_name = model_name
        self.cache_dir = cache_dir
        self._model = None  # loaded lazily: importing this module must stay cheap

    def _load(self):
        if self._model is None:
            from fastembed import TextEmbedding

            self._model = TextEmbedding(model_name=self.model_name, cache_dir=self.cache_dir)
        return self._model

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        return l2_normalize(np.array(list(self._load().embed(texts)), dtype=np.float32))

    def embed_query(self, text: str) -> np.ndarray:
        # query_embed may apply the model's query-side formatting; documents use embed().
        return l2_normalize(np.array(list(self._load().query_embed([text]))[0], dtype=np.float32))


class CachedEmbedder:
    """Wraps an Embedder; caches DOCUMENT vectors on disk keyed by sha256(model + text).

    Keyed by content, not by the schema fingerprint: documents include descriptions and
    sample values that change without any migration. A changed document gets a new key,
    so it is re-embedded; unchanged ones are reused. Queries are not cached."""

    def __init__(self, inner: Embedder, cache_dir: str | Path = ".cache/embeddings"):
        self.inner = inner
        self.model_name = inner.model_name
        slug = re.sub(r"[^A-Za-z0-9]+", "_", inner.model_name)
        self.path = Path(cache_dir) / f"{slug}.npz"
        self._store: dict[str, np.ndarray] = {}
        self.computed = 0  # how many documents were actually embedded (for tests/metrics)
        if self.path.exists():
            data = np.load(self.path, allow_pickle=False)
            self._store = dict(zip(data["keys"].tolist(), data["vectors"]))

    def _key(self, text: str) -> str:
        return hashlib.sha256(f"{self.model_name}\0{text}".encode()).hexdigest()

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        keys = [self._key(t) for t in texts]
        missing = sorted({i for i, k in enumerate(keys) if k not in self._store})
        if missing:
            vectors = self.inner.embed_documents([texts[i] for i in missing])
            for i, v in zip(missing, vectors):
                self._store[keys[i]] = v
            self.computed += len(missing)
            self._save()
        return np.stack([self._store[k] for k in keys]) if keys else np.zeros((0, 0), np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        return self.inner.embed_query(text)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.stem + ".tmp.npz")
        keys = list(self._store)
        np.savez(tmp, keys=np.array(keys), vectors=np.stack([self._store[k] for k in keys]))
        os.replace(tmp, self.path)  # atomic: a crash never leaves a half-written cache


@lru_cache(maxsize=1)
def default_embedder() -> CachedEmbedder:
    """ONE embedding model per process. The table filter, the triage gate and the verifier all ask for it;
    each new instance loads its own copy of the ONNX model, which ran a 512 MB host out of memory on the
    first question (found when testing the hosted deployment)."""
    return CachedEmbedder(FastEmbedEmbedder())
