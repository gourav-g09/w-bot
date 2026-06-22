"""Unit tests for the Session domain model."""

from __future__ import annotations

from datetime import timedelta

from app.models.session import ConversationState, Session


def test_new_session_has_sensible_defaults() -> None:
    session = Session(user_id="919876543210")

    assert session.current_state == ConversationState.MAIN_MENU
    assert session.session_id  # uuid generated
    assert session.conversation_history == []
    assert session.last_user_message is None


def test_is_expired_honours_timeout() -> None:
    session = Session(user_id="919876543210")

    assert session.is_expired(30) is False

    session.updated_at = session.updated_at - timedelta(minutes=31)
    assert session.is_expired(30) is True


def test_touch_refreshes_activity() -> None:
    session = Session(user_id="919876543210")
    session.updated_at = session.updated_at - timedelta(minutes=10)
    stale = session.updated_at

    session.touch()

    assert session.updated_at > stale
