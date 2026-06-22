"""Session lifecycle orchestration.

Encapsulates the rules around the single-active-session-per-user invariant and
the 30-minute inactivity expiry. The webhook flow calls
:meth:`get_or_create_active_session` to obtain a usable session.
"""

from __future__ import annotations

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models.session import ConversationState, Session
from app.repositories.session_repository import SessionRepository

logger = get_logger(__name__)


class SessionService:
    """High-level session operations built on top of a repository."""

    def __init__(
        self,
        repository: SessionRepository,
        timeout_minutes: int | None = None,
    ) -> None:
        self._repository = repository
        self._timeout_minutes = timeout_minutes or get_settings().session_timeout_minutes

    async def get_or_create_active_session(self, user_id: str) -> Session:
        """Return a non-expired session for ``user_id``, creating one if needed.

        Expired sessions are replaced with a fresh session that preserves the
        user id, implementing the inactivity-timeout requirement.
        """

        session = await self._repository.get_session(user_id)

        if session is None:
            return await self._repository.create_session(user_id)

        if session.is_expired(self._timeout_minutes):
            logger.info(
                "session_expired",
                user_id=user_id,
                session_id=session.session_id,
                reason="inactivity_timeout",
            )
            await self._repository.delete_session(user_id)
            return await self._repository.create_session(user_id)

        return session

    async def get_active_session(self, user_id: str) -> Session | None:
        """Return a non-expired session if one exists — WITHOUT creating one.

        Used by backend-event handlers (e.g. the KYC-status push) that must only
        act on an in-flight conversation and never spin up a fresh session for a
        late or foreign event (a new session would carry no login token to resume
        with).
        """

        session = await self._repository.get_session(user_id)
        if session is None or session.is_expired(self._timeout_minutes):
            return None
        return session

    async def save(self, session: Session) -> Session:
        """Persist mutations made to a session."""

        return await self._repository.save_session(session)

    async def transition_state(
        self, session: Session, new_state: ConversationState
    ) -> Session:
        """Move a session to ``new_state``, logging the transition."""

        if session.current_state != new_state:
            logger.info(
                "state_changed",
                user_id=session.user_id,
                session_id=session.session_id,
                from_state=session.current_state.value,
                to_state=new_state.value,
            )
            session.current_state = new_state
            session.touch()
        return session

    async def cleanup_expired_sessions(self) -> int:
        """Purge expired sessions; returns the number removed."""

        return await self._repository.cleanup_expired_sessions(self._timeout_minutes)
