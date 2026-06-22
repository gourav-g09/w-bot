"""AI Support: FAQ similarity match → LLM relevance/answer → follow-up.

On each support message: find the closest FAQ (``FaqMatcher``); if confident, ask
the LLM to answer using that FAQ *only if it's actually relevant* (else it returns
NOT_RELEVANT and we say we couldn't find an answer). After answering we ask if the
user has more questions or wants the menu.
"""

from __future__ import annotations

import abc
from typing import Any

from app.core.config import Settings
from app.core.logging import get_logger
from app.models.session import Session
from app.services.faq_matcher import FaqMatcher

logger = get_logger(__name__)

FOLLOWUP = "\n\nAnything else I can help with? Or type *menu* to go back."
INTRO = (
    "Sure! Ask me anything about True Balance — loans, EMIs, the app, KYC, and "
    "more. 💬\n\n_(Type *menu* anytime to go back.)_"
)
NO_ANSWER = (
    "Hmm, I couldn't find a confident answer to that. Try rephrasing, ask "
    "something else, or type *menu* to go back."
)


_NOT_RELEVANT = "NOT_RELEVANT"


class Answerer(abc.ABC):
    """Adapts a (weakly-matched) FAQ to the user's question.

    Used only on LOW-confidence matches — rephrases the FAQ to fit the question
    (based ONLY on the FAQ), or returns None if the FAQ isn't actually relevant.
    """

    @abc.abstractmethod
    async def answer(self, user_text: str, faq_item: dict[str, Any]) -> str | None: ...


class OpenAIAnswerer(Answerer):
    def __init__(self, settings: Settings) -> None:
        from openai import AsyncOpenAI  # lazy import

        self._client = AsyncOpenAI(api_key=settings.openai_api_key)
        self._model = settings.openai_model

    async def answer(self, user_text: str, faq_item: dict[str, Any]) -> str | None:
        faq_answer = str(faq_item.get("answer") or "").strip()
        if not faq_answer:
            return None
        system = (
            "You are True Balance's WhatsApp support assistant. You are given one "
            "official FAQ. If it addresses the user's question, reply with a clear, "
            "friendly answer based ONLY on the FAQ — keep the key details, add nothing "
            f"that isn't in it. If it does NOT address the question, reply exactly: {_NOT_RELEVANT}"
        )
        user = (
            f"FAQ question: {faq_item.get('question')}\n"
            f"FAQ answer: {faq_answer}\n\n"
            f"User's question: {user_text}\n\nYour reply:"
        )
        try:
            resp = await self._client.chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=0.2,
            )
            text = (resp.choices[0].message.content or "").strip()
        except Exception as exc:  # noqa: BLE001
            logger.error("support_llm_failed", error=str(exc))
            return faq_answer  # similarity passed; fall back to the FAQ answer
        return None if _NOT_RELEVANT in text.upper() else text


class FakeAnswerer(Answerer):
    def __init__(self, result: str | None) -> None:
        self._result = result

    async def answer(self, user_text: str, faq_item: dict[str, Any]) -> str | None:
        return self._result


class SupportService:
    """Answers user doubts from the FAQ dataset.

    Strong match → reply with the FAQ answer verbatim. Weak (but above-threshold)
    match → let the LLM rephrase/adapt + relevance-gate it.
    """

    def __init__(
        self,
        matcher: FaqMatcher,
        answerer: Answerer,
        high_confidence_threshold: float = 0.7,
    ) -> None:
        self._matcher = matcher
        self._answerer = answerer
        self._high_confidence = high_confidence_threshold

    def intro(self) -> str:
        return INTRO

    async def handle(self, session: Session, user_text: str) -> str:
        item, score = await self._matcher.match(user_text)
        if item is None:
            logger.info("support_no_match", user_id=session.user_id, score=round(score, 3))
            return NO_ANSWER

        # Strong match → send the dataset answer verbatim (no LLM, exact).
        if score >= self._high_confidence:
            logger.info(
                "support_answered_verbatim",
                user_id=session.user_id,
                faq_id=item.get("id"),
                score=round(score, 3),
            )
            return f"{item.get('answer')}{FOLLOWUP}"

        # Weak match → LLM rephrases/adapts (and gates relevance).
        answer = await self._answerer.answer(user_text, item)
        if answer is None:
            logger.info(
                "support_not_relevant",
                user_id=session.user_id,
                faq_id=item.get("id"),
                score=round(score, 3),
            )
            return NO_ANSWER

        logger.info(
            "support_answered_rephrased",
            user_id=session.user_id,
            faq_id=item.get("id"),
            score=round(score, 3),
        )
        return f"{answer}{FOLLOWUP}"
