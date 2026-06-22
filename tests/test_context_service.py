"""Unit tests for conversation context management."""

from __future__ import annotations

from app.models.session import Session
from app.services.context_service import ContextService


def test_history_is_trimmed_to_window() -> None:
    # max_history_turns=2 keeps the latest 4 messages (2 user + 2 assistant).
    ctx = ContextService(max_history_turns=2)
    session = Session(user_id="919876543210")

    for i in range(3):
        ctx.record_user_message(session, f"u{i}")
        ctx.record_assistant_message(session, f"a{i}")

    assert len(session.conversation_history) == 4
    assert session.conversation_history[0].content == "u1"
    assert session.conversation_history[-1].content == "a2"
    assert session.last_user_message == "u2"
    assert session.last_assistant_message == "a2"


def test_as_llm_messages_renders_role_content_pairs() -> None:
    ctx = ContextService(max_history_turns=5)
    session = Session(user_id="919876543210")

    ctx.record_user_message(session, "hi")
    ctx.record_assistant_message(session, "hello")

    assert ContextService.as_llm_messages(session) == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]
