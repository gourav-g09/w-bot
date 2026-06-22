"""Background task that periodically purges expired sessions."""

from __future__ import annotations

import asyncio

from app.core.logging import get_logger
from app.services.session_service import SessionService

logger = get_logger(__name__)


class SessionCleanupTask:
    """Runs :meth:`SessionService.cleanup_expired_sessions` on an interval."""

    def __init__(
        self,
        session_service: SessionService,
        interval_seconds: int,
    ) -> None:
        self._session_service = session_service
        self._interval = interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        """Start the cleanup loop as a background asyncio task."""

        if self._task is not None:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run(), name="session-cleanup")
        logger.info("cleanup_task_started", interval_seconds=self._interval)

    async def stop(self) -> None:
        """Signal the loop to stop and await its completion."""

        if self._task is None:
            return
        self._stop_event.set()
        try:
            await self._task
        except asyncio.CancelledError:  # pragma: no cover - defensive
            pass
        finally:
            self._task = None
            logger.info("cleanup_task_stopped")

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._interval
                )
            except asyncio.TimeoutError:
                # Interval elapsed without a stop signal: run a cleanup pass.
                removed = await self._session_service.cleanup_expired_sessions()
                if removed:
                    logger.info("cleanup_task_run", removed=removed)
