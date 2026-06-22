"""In-memory implementation of the session repository.

This stores sessions in a process-local dictionary keyed by the user's phone
number. It is intentionally simple but concurrency-safe (guarded by an
``asyncio.Lock``) so it behaves correctly under FastAPI's async runtime.

Swap this out for a Redis-backed repository by implementing
:class:`app.repositories.session_repository.SessionRepository`; no business
logic depends on this concrete class.
"""

from __future__ import annotations

import asyncio

from app.core.logging import get_logger
from app.models.session import Session
from app.repositories.session_repository import SessionRepository

logger = get_logger(__name__)


class InMemorySessionRepository(SessionRepository):
    """Dictionary-backed session store.

    Layout::

        {
            "919876543210": Session(...),
        }
    """

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        self._lock = asyncio.Lock()

    async def get_session(self, user_id: str) -> Session | None:
        async with self._lock:
            return self._sessions.get(user_id)

    async def create_session(self, user_id: str) -> Session:
        async with self._lock:
            session = Session(user_id=user_id)
            self._sessions[user_id] = session
        logger.info(
            "session_created",
            user_id=user_id,
            session_id=session.session_id,
        )
        return session

    async def save_session(self, session: Session) -> Session:
        async with self._lock:
            self._sessions[session.user_id] = session
        return session

    async def delete_session(self, user_id: str) -> None:
        async with self._lock:
            self._sessions.pop(user_id, None)

    async def cleanup_expired_sessions(self, timeout_minutes: int) -> int:
        async with self._lock:
            expired_ids = [
                user_id
                for user_id, session in self._sessions.items()
                if session.is_expired(timeout_minutes)
            ]
            for user_id in expired_ids:
                session = self._sessions.pop(user_id)
                logger.info(
                    "session_expired",
                    user_id=user_id,
                    session_id=session.session_id,
                    reason="cleanup_task",
                )
        return len(expired_ids)

    async def list_sessions(self) -> list[Session]:
        async with self._lock:
            return list(self._sessions.values())
