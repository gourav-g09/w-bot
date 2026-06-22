"""Menu intent classification — does the user want the survey or support?

LLM-based (handles free text like "I'm thinking about borrowing some money"),
with a keyword fallback if the LLM call fails so routing never hard-breaks.
"""

from __future__ import annotations

import abc

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)


def keyword_intent(text: str) -> str:
    """Deterministic keyword fallback → 'survey' | 'support' | 'unknown'."""

    t = text.strip().lower()
    if t == "1" or any(k in t for k in ("loan", "apply", "survey", "eligib", "borrow")):
        return "survey"
    if t == "2" or any(
        k in t for k in ("support", "help", "question", "doubt", "faq", "query", "ask")
    ):
        return "support"
    return "unknown"


class IntentClassifier(abc.ABC):
    @abc.abstractmethod
    async def classify(self, text: str) -> str:
        """Return 'survey', 'support', or 'unknown'."""


class OpenAIIntentClassifier(IntentClassifier):
    """Classifies the menu reply with the LLM; falls back to keywords on error."""

    def __init__(self, settings: Settings) -> None:
        from openai import AsyncOpenAI  # lazy import

        self._client = AsyncOpenAI(api_key=settings.openai_api_key)
        self._model = settings.openai_model

    async def classify(self, text: str) -> str:
        system = (
            "You route a user's WhatsApp message for a loan assistant. Reply with "
            "ONLY one word:\n"
            "SURVEY — they want to apply for a loan / check loan eligibility / borrow.\n"
            "SUPPORT — they have a question, doubt, or need help/support.\n"
            "UNKNOWN — unclear or neither."
        )
        try:
            resp = await self._client.chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": f"User message: {text!r}\nIntent:"},
                ],
                temperature=0,
            )
            out = (resp.choices[0].message.content or "").strip().lower()
        except Exception as exc:  # noqa: BLE001
            logger.error("intent_classify_failed", error=str(exc))
            return keyword_intent(text)
        if "survey" in out:
            return "survey"
        if "support" in out:
            return "support"
        return "unknown"


class KeywordIntentClassifier(IntentClassifier):
    """Keyword-only classifier (offline; used in tests and as a fallback)."""

    async def classify(self, text: str) -> str:
        return keyword_intent(text)
