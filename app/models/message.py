"""Message-related domain models."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class MessageRole(str, Enum):
    """Author of a conversation message."""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class ConversationMessage(BaseModel):
    """A single turn in the conversation history.

    The shape intentionally mirrors the chat-completion message format so it can
    be passed straight to an LLM provider in the future.
    """

    role: MessageRole
    content: str
    timestamp: datetime = Field(default_factory=_utcnow)
