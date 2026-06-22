"""Session repository contracts.

The :class:`SessionRepository` abstract base class defines the storage contract
used by the business layer. The in-memory implementation lives in
:mod:`app.repositories.memory_repository`. A future Redis-backed implementation
can satisfy the same interface without any change to the services.
"""

from __future__ import annotations

import abc

from app.models.session import Session


class SessionRepository(abc.ABC):
    """Abstract persistence contract for user sessions."""

    @abc.abstractmethod
    async def get_session(self, user_id: str) -> Session | None:
        """Return the active session for ``user_id`` or ``None`` if absent."""

    @abc.abstractmethod
    async def create_session(self, user_id: str) -> Session:
        """Create, persist and return a fresh session for ``user_id``."""

    @abc.abstractmethod
    async def save_session(self, session: Session) -> Session:
        """Persist the given session (upsert)."""

    @abc.abstractmethod
    async def delete_session(self, user_id: str) -> None:
        """Remove the session for ``user_id`` if present."""

    @abc.abstractmethod
    async def cleanup_expired_sessions(self, timeout_minutes: int) -> int:
        """Delete all expired sessions and return the number removed."""

    @abc.abstractmethod
    async def list_sessions(self) -> list[Session]:
        """Return all currently stored sessions."""
