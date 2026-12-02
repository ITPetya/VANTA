"""Local embedding models for the semantic search (docs/SUCHE.md).

Texts never leave the server: the model runs on the CPU of the own machine (no paid or
external API). Two implementations:

* ``FastEmbedder`` uses the ``fastembed`` package (ONNX, no PyTorch, small image) with a
  multilingual model that knows German. The package and the model download are optional; if
  the package is missing, ``get_embedder`` raises ``EmbedderUnavailable`` and the search falls
  back to the keyword part.
* ``HashEmbedder`` (model name ``hash``) needs nothing. It hashes words and word pieces into
  a vector, so similar spellings and shared words come close, but it has no sense of meaning.
  It serves tests and installations that cannot download the model.

Vectors are normalized to length 1, so cosine similarity is a dot product.
"""

import asyncio
import hashlib
import math
import re
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Protocol

from server.config import Settings
from server.db.models import EMBEDDING_DIMENSIONS

HASH_MODEL = "hash"
# The model reads at most this many characters; longer texts are cut before.
MAX_INPUT_CHARS = 1200
BATCH_SIZE = 16

Kind = Literal["passage", "query"]


class EmbedderUnavailable(Exception):  # noqa: N818 - reads better than "...Error"
    """The model cannot be used (package missing, download failed)."""


class Embedder(Protocol):
    name: str

    def embed(self, texts: Sequence[str], kind: Kind) -> list[list[float]]:
        """One normalized vector per text. ``kind`` is a hint for models that treat queries
        and documents differently."""
        ...


def _normalize(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector))
    return [float(v) / norm for v in vector] if norm else [float(v) for v in vector]


_WORD = re.compile(r"[^\W_]+", re.UNICODE)


class HashEmbedder:
    """Hashing of words and three-letter pieces (no model, no download)."""

    name = HASH_MODEL

    def embed(self, texts: Sequence[str], kind: Kind) -> list[list[float]]:
        return [self._one(text[:MAX_INPUT_CHARS]) for text in texts]

    @staticmethod
    def _one(text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIMENSIONS
        for word in _WORD.findall(text.casefold()):
            padded = f"  {word} "
            pieces = [word, *(padded[i : i + 3] for i in range(len(padded) - 2))]
            for piece in pieces:
                digest = hashlib.blake2b(piece.encode(), digest_size=4).digest()
                number = int.from_bytes(digest, "big")
                # The sign bit spreads collisions so they cancel out instead of adding up.
                vector[number % EMBEDDING_DIMENSIONS] += 1.0 if number >> 31 else -1.0
        return _normalize(vector)


class FastEmbedder:
    """Model from the ``fastembed`` package, loaded on first use (a few seconds, once)."""

    def __init__(self, name: str, cache_dir: Path | None) -> None:
        self.name = name
        self._cache_dir = cache_dir
        self._model: Any = None

    def _load(self) -> Any:
        if self._model is None:
            try:
                from fastembed import TextEmbedding  # noqa: PLC0415 - optional package
            except ImportError as exc:
                raise EmbedderUnavailable("fastembed is not installed") from exc
            try:
                self._model = TextEmbedding(
                    model_name=self.name,
                    cache_dir=str(self._cache_dir) if self._cache_dir else None,
                )
            except Exception as exc:  # noqa: BLE001 - unknown model, no network, damaged files
                raise EmbedderUnavailable(f"model not loadable ({type(exc).__name__})") from exc
        return self._model

    def embed(self, texts: Sequence[str], kind: Kind) -> list[list[float]]:
        model = self._load()
        cut = [text[:MAX_INPUT_CHARS] for text in texts]
        vectors = [_normalize(v) for v in model.embed(cut, batch_size=BATCH_SIZE)]
        for vector in vectors:
            if len(vector) != EMBEDDING_DIMENSIONS:
                raise EmbedderUnavailable("model has the wrong output size")
        return vectors


@lru_cache(maxsize=4)
def _build(name: str, cache_dir: Path | None) -> Embedder:
    if name == HASH_MODEL:
        return HashEmbedder()
    return FastEmbedder(name, cache_dir)


def get_embedder(settings: Settings) -> Embedder:
    return _build(settings.vanta_embed_model, settings.vanta_embed_cache_dir)


async def embed_async(embedder: Embedder, texts: Sequence[str], kind: Kind) -> list[list[float]]:
    """Runs the (CPU bound) model in a thread, so the event loop of the server stays free."""
    return await asyncio.to_thread(embedder.embed, texts, kind)
