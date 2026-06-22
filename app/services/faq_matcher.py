"""FAQ similarity matcher.

Mirrors the logic of the provided ``faq_matcher.py`` (cosine similarity over
question embeddings + a confidence threshold), but uses OpenAI embeddings as the
backend instead of sentence-transformers (avoids the heavy torch dependency and
reuses the OpenAI key already configured). Swap ``OpenAIFaqMatcher`` for a
sentence-transformers implementation behind the same interface if you want local
embeddings.
"""

from __future__ import annotations

import abc
import json
import math
from typing import Any

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)


class FaqMatcher(abc.ABC):
    """Returns the best-matching FAQ item for a user query, with its score."""

    @abc.abstractmethod
    async def match(self, query: str) -> tuple[dict[str, Any] | None, float]:
        """Return (faq_item, score). faq_item is None if below the threshold."""


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class OpenAIFaqMatcher(FaqMatcher):
    """FAQ matcher using OpenAI embeddings + cosine similarity.

    Loads the dataset at construction; embeds the official questions lazily on the
    first ``match`` call (one batched embedding request, then cached).
    """

    def __init__(self, settings: Settings) -> None:
        from openai import AsyncOpenAI  # lazy import

        self._client = AsyncOpenAI(api_key=settings.openai_api_key)
        self._model = settings.openai_embedding_model
        self._threshold = settings.faq_similarity_threshold
        with open(settings.faq_dataset_path, "r", encoding="utf-8") as handle:
            self._items: list[dict[str, Any]] = json.load(handle)
        self._question_embeddings: list[list[float]] | None = None

    async def _ensure_embeddings(self) -> None:
        if self._question_embeddings is not None:
            return
        questions = [item["question"] for item in self._items]
        resp = await self._client.embeddings.create(model=self._model, input=questions)
        self._question_embeddings = [d.embedding for d in resp.data]
        logger.info("faq_embeddings_ready", count=len(self._question_embeddings))

    async def match(self, query: str) -> tuple[dict[str, Any] | None, float]:
        if not query.strip():
            return None, 0.0
        try:
            await self._ensure_embeddings()
            resp = await self._client.embeddings.create(model=self._model, input=query)
            query_vec = resp.data[0].embedding
        except Exception as exc:  # noqa: BLE001 - never crash the consumer on LLM errors
            logger.error("faq_embed_failed", error=str(exc))
            return None, 0.0

        assert self._question_embeddings is not None
        best_idx, best_score = -1, -1.0
        for idx, vec in enumerate(self._question_embeddings):
            score = _cosine(query_vec, vec)
            if score > best_score:
                best_idx, best_score = idx, score

        if best_idx < 0 or best_score < self._threshold:
            return None, best_score
        return self._items[best_idx], best_score


class FakeFaqMatcher(FaqMatcher):
    """Deterministic matcher for tests."""

    def __init__(self, item: dict[str, Any] | None, score: float = 0.9) -> None:
        self._item = item
        self._score = score

    async def match(self, query: str) -> tuple[dict[str, Any] | None, float]:
        return self._item, self._score
