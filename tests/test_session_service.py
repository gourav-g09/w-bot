"""Unit tests for session lifecycle orchestration."""

from __future__ import annotations

from datetime import timedelta

from app.models.session import ConversationState
from app.repositories.memory_repository import InMemorySessionRepository
from app.services.session_service import SessionService


def _service() -> SessionService:
    return SessionService(InMemorySessionRepository(), timeout_minutes=30)


async def test_get_or_create_creates_then_reuses() -> None:
    svc = _service()

    first = await svc.get_or_create_active_session("919876543210")
    second = await svc.get_or_create_active_session("919876543210")

    assert first.session_id == second.session_id


async def test_expired_session_is_replaced_preserving_user_id() -> None:
    svc = _service()

    first = await svc.get_or_create_active_session("919876543210")
    first.updated_at = first.updated_at - timedelta(minutes=31)
    await svc.save(first)

    second = await svc.get_or_create_active_session("919876543210")

    assert second.session_id != first.session_id
    assert second.user_id == "919876543210"


async def test_transition_state_updates_session() -> None:
    svc = _service()
    session = await svc.get_or_create_active_session("919876543210")

    updated = await svc.transition_state(session, ConversationState.LOAN_SETUP)

    assert updated.current_state == ConversationState.LOAN_SETUP


async def test_cleanup_removes_only_expired_sessions() -> None:
    repo = InMemorySessionRepository()
    svc = SessionService(repo, timeout_minutes=30)

    fresh = await svc.get_or_create_active_session("111")
    stale = await svc.get_or_create_active_session("222")
    stale.updated_at = stale.updated_at - timedelta(minutes=31)
    await svc.save(stale)

    removed = await svc.cleanup_expired_sessions()

    assert removed == 1
    assert await repo.get_session("111") is not None
    assert await repo.get_session("222") is None
    assert fresh.user_id == "111"
