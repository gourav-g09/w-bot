"""Per-user conversation transcripts.

Writes a human-readable transcript per phone number to
``logs/conversations/<phone>.log`` — each inbound user message and each outbound
assistant message, timestamped. One file per number, appended across sessions,
so you get the full back-and-forth for a user in one place.

This is operational/debug logging and contains user message content (PII), so
the ``logs/`` directory is gitignored.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from app.core.logging import get_logger

logger = get_logger(__name__)


class ConversationLogger:
    """Appends user/assistant turns to a per-phone-number transcript file."""

    def __init__(self, base_dir: str = "logs/conversations") -> None:
        self._base_dir = base_dir
        os.makedirs(base_dir, exist_ok=True)

    def _path(self, user_id: str) -> str:
        safe = "".join(ch for ch in user_id if ch.isalnum()) or "unknown"
        return os.path.join(self._base_dir, f"{safe}.log")

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def _write(self, user_id: str, line: str) -> None:
        try:
            with open(self._path(user_id), "a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError as exc:  # never let logging break message handling
            logger.error("conversation_log_write_failed", user_id=user_id, error=str(exc))

    def log_session_start(self, user_id: str, session_id: str) -> None:
        """Mark the start of a new session in the transcript."""

        self._write(user_id, f"\n===== NEW SESSION {session_id} @ {self._timestamp()} UTC =====\n")

    def log_user(self, user_id: str, text: str) -> None:
        """Record an inbound message from the user ('their text')."""

        self._write(user_id, f"[{self._timestamp()} UTC] USER: {text}\n")

    def log_assistant(self, user_id: str, text: str) -> None:
        """Record an outbound message from the assistant ('your text')."""

        self._write(user_id, f"[{self._timestamp()} UTC] ASSISTANT: {text}\n")
