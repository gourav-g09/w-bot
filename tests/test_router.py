"""Tests for the conversation router (menu → route → exit)."""

from __future__ import annotations

from app.models.session import ConversationState, Session
from app.services.extractor import FakeExtractor
from app.services.faq_matcher import FakeFaqMatcher
from app.services.intent import KeywordIntentClassifier, keyword_intent
from app.services.router import ConversationRouter
from app.services.support import FakeAnswerer, SupportService
from app.services.survey import SurveyService


def _router() -> ConversationRouter:
    return ConversationRouter(
        SurveyService(FakeExtractor({"block1": {"loanAmount": 50000, "purpose": "FOR_MEDICAL"}})),
        SupportService(
            FakeFaqMatcher({"id": 1, "question": "q", "answer": "Use the app."}),
            FakeAnswerer("Here's how: use the app."),
        ),
        KeywordIntentClassifier(),  # deterministic, no LLM
    )


def _session() -> Session:
    return Session(user_id="91")


def test_keyword_intent() -> None:
    assert keyword_intent("I want to apply for a loan") == "survey"
    assert keyword_intent("1") == "survey"
    assert keyword_intent("I have a support question") == "support"
    assert keyword_intent("2") == "support"
    assert keyword_intent("blah") == "unknown"


async def test_first_contact_shows_menu() -> None:
    router, session = _router(), _session()
    msg = await router.handle(session, "hi", is_new_session=True)
    assert "would you like" in msg.lower()
    assert session.current_state == ConversationState.MAIN_MENU


async def test_route_to_loan_journey() -> None:
    router, session = _router(), _session()
    await router.handle(session, "hi", is_new_session=True)
    await router.handle(session, "apply for a loan", is_new_session=False)
    # Loan intent hands off to the journey (OTP login → KYC gate → survey).
    # RESOLVING is a journey state; MessageService drives the first step.
    assert session.current_state == ConversationState.RESOLVING


async def test_route_to_support() -> None:
    router, session = _router(), _session()
    await router.handle(session, "hi", is_new_session=True)
    msg = await router.handle(session, "I have a question", is_new_session=False)
    assert session.current_state == ConversationState.AI_SUPPORT
    assert "ask me" in msg.lower()  # support intro


async def test_support_answers_then_followup() -> None:
    router, session = _router(), _session()
    session.current_state = ConversationState.AI_SUPPORT
    msg = await router.handle(session, "how do I use the app?", is_new_session=False)
    assert "use the app" in msg.lower()
    assert "menu" in msg.lower()  # follow-up offers menu


async def test_exit_to_menu_from_support() -> None:
    router, session = _router(), _session()
    session.current_state = ConversationState.AI_SUPPORT
    msg = await router.handle(session, "menu", is_new_session=False)
    assert session.current_state == ConversationState.MAIN_MENU
    assert "would you like" in msg.lower()


async def test_unknown_choice_reshows_menu() -> None:
    router, session = _router(), _session()
    await router.handle(session, "hi", is_new_session=True)
    msg = await router.handle(session, "asdfgh", is_new_session=False)
    assert "would you like" in msg.lower()
    assert session.current_state == ConversationState.MAIN_MENU
