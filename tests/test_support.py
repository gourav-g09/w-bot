"""Tests for AI support: strong match → verbatim, weak match → LLM rephrase."""

from __future__ import annotations

from app.models.session import Session
from app.services.faq_matcher import FakeFaqMatcher
from app.services.support import FakeAnswerer, SupportService


def _session() -> Session:
    return Session(user_id="91")


_FAQ = {"id": 1, "question": "Is True Balance on iOS?", "answer": "Yes, on the App Store."}


async def test_strong_match_returns_verbatim_no_llm() -> None:
    # score 0.9 >= 0.7 → verbatim FAQ answer; answerer must NOT be used.
    support = SupportService(
        FakeFaqMatcher(_FAQ, score=0.9),
        FakeAnswerer("REPHRASED-SHOULD-NOT-APPEAR"),
        high_confidence_threshold=0.7,
    )
    msg = await support.handle(_session(), "do you have an iphone app?")
    assert "yes, on the app store." in msg.lower()      # verbatim dataset answer
    assert "rephrased-should-not-appear" not in msg.lower()
    assert "menu" in msg.lower()                          # follow-up


async def test_weak_match_uses_llm_rephrase() -> None:
    # score 0.5 (< 0.7 but matched) → LLM rephrases/adapts.
    support = SupportService(
        FakeFaqMatcher(_FAQ, score=0.5),
        FakeAnswerer("Yes! We have an iOS app on the App Store."),
        high_confidence_threshold=0.7,
    )
    msg = await support.handle(_session(), "is there an iphone version maybe?")
    assert "ios app" in msg.lower()                      # the rephrased text


async def test_weak_match_not_relevant_falls_back() -> None:
    support = SupportService(
        FakeFaqMatcher(_FAQ, score=0.5), FakeAnswerer(None), high_confidence_threshold=0.7
    )
    msg = await support.handle(_session(), "totally unrelated thing")
    assert "couldn't find" in msg.lower()


async def test_no_match_falls_back() -> None:
    support = SupportService(FakeFaqMatcher(None, score=0.1), FakeAnswerer("unused"))
    msg = await support.handle(_session(), "what's the weather?")
    assert "couldn't find" in msg.lower()


def test_intro_mentions_support() -> None:
    support = SupportService(FakeFaqMatcher(None), FakeAnswerer(None))
    assert "ask me" in support.intro().lower()
