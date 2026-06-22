"""Conversation context management.

Responsible for maintaining the rolling conversation window and the
last-message pointers on a session. Keeps the latest ``max_history_turns``
turns (one turn == one user message + one assistant reply implies two entries,
but we cap on individual messages for simplicity and predictable memory use).
"""

from __future__ import annotations

from app.core.config import get_settings
from app.models.message import ConversationMessage, MessageRole
from app.models.session import Session


class ContextService:
    """Manages conversation history and context on a session."""

    def __init__(self, max_history_turns: int | None = None) -> None:
        settings = get_settings()
        # A "turn" is a user/assistant exchange; cap stored messages at 2x turns.
        self._max_messages = (max_history_turns or settings.max_history_turns) * 2

    def record_user_message(self, session: Session, content: str) -> None:
        """Append a user message and update the last-user pointer."""

        session.last_user_message = content
        self._append(session, MessageRole.USER, content)

    def record_assistant_message(self, session: Session, content: str) -> None:
        """Append an assistant message and update the last-assistant pointer."""

        session.last_assistant_message = content
        self._append(session, MessageRole.ASSISTANT, content)

    def _append(self, session: Session, role: MessageRole, content: str) -> None:
        session.conversation_history.append(
            ConversationMessage(role=role, content=content)
        )
        self._trim(session)
        session.touch()

    def _trim(self, session: Session) -> None:
        """Keep only the most recent messages within the configured window."""

        history = session.conversation_history
        if len(history) > self._max_messages:
            del history[: len(history) - self._max_messages]

    @staticmethod
    def as_llm_messages(session: Session) -> list[dict[str, str]]:
        """Render the history as role/content dicts for a future LLM call."""

        return [
            {"role": message.role.value, "content": message.content}
            for message in session.conversation_history
        ]
