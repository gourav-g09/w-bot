"""Read-only APIs for inspecting user sessions and conversation context.

These read from the in-process session store, so they only see sessions held by
*this* process. Run the full app (``uvicorn app.main:app``) with the consumers
enabled so the API and the SQS consumers share the same in-memory repository
(or back the repository with Redis for multi-process visibility).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel

from app.models.session import Session
from app.repositories.session_repository import SessionRepository

router = APIRouter(prefix="/sessions", tags=["sessions"])


def get_repository(request: Request) -> SessionRepository:
    return request.app.state.repository


def _digits(phone: str) -> str:
    return "".join(ch for ch in phone if ch.isdigit())


# --- response models -------------------------------------------------------
class MessageView(BaseModel):
    role: str
    content: str
    timestamp: datetime


class SessionView(BaseModel):
    user_id: str
    session_id: str
    current_state: str
    current_block: str | None
    answers: dict[str, Any]
    last_user_message: str | None
    last_assistant_message: str | None
    message_count: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, session: Session) -> "SessionView":
        return cls(
            user_id=session.user_id,
            session_id=session.session_id,
            current_state=session.current_state.value,
            current_block=session.current_block,
            answers=session.answers,
            last_user_message=session.last_user_message,
            last_assistant_message=session.last_assistant_message,
            message_count=len(session.conversation_history),
            created_at=session.created_at,
            updated_at=session.updated_at,
        )


class ContextView(BaseModel):
    user_id: str
    session_id: str
    messages: list[MessageView]


class SessionSummary(BaseModel):
    user_id: str
    current_state: str
    current_block: str | None
    answered: list[str]
    updated_at: datetime


class CurrentUserData(BaseModel):
    """Everything about a user in one view: state + recent convo + saved JSON."""

    user_id: str
    session_id: str
    current_state: str
    current_block: str | None
    answers: dict[str, Any]            # the JSON we've built for this user
    messages: list[MessageView]        # last N replies + our texts
    created_at: datetime
    updated_at: datetime


# --- endpoints -------------------------------------------------------------
@router.get("", response_model=list[SessionSummary])
async def list_sessions(
    repo: SessionRepository = Depends(get_repository),
) -> list[SessionSummary]:
    """List all active sessions (brief)."""

    sessions = await repo.list_sessions()
    return [
        SessionSummary(
            user_id=s.user_id,
            current_state=s.current_state.value,
            current_block=s.current_block,
            answered=list(s.answers.keys()),
            updated_at=s.updated_at,
        )
        for s in sessions
    ]


@router.get("/{phone}", response_model=SessionView)
async def get_session(
    phone: str, repo: SessionRepository = Depends(get_repository)
) -> SessionView:
    """Full session data for a phone number (state, answers, pointers, timestamps)."""

    session = await repo.get_session(_digits(phone))
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no active session"
        )
    return SessionView.of(session)


@router.get("/{phone}/context", response_model=ContextView)
async def get_context(
    phone: str,
    limit: int = Query(default=10, ge=1, le=100),
    repo: SessionRepository = Depends(get_repository),
) -> ContextView:
    """Recent conversation context — the last `limit` messages (default 10)."""

    session = await repo.get_session(_digits(phone))
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no active session"
        )
    recent = session.conversation_history[-limit:]
    return ContextView(
        user_id=session.user_id,
        session_id=session.session_id,
        messages=[
            MessageView(role=m.role.value, content=m.content, timestamp=m.timestamp)
            for m in recent
        ],
    )


@router.get("/{phone}/current", response_model=CurrentUserData)
async def get_current_user_data(
    phone: str,
    limit: int = Query(default=10, ge=1, le=100),
    repo: SessionRepository = Depends(get_repository),
) -> CurrentUserData:
    """getCurrentUserData — state, the last `limit` messages, and the saved JSON."""

    session = await repo.get_session(_digits(phone))
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="no active session"
        )
    recent = session.conversation_history[-limit:]
    return CurrentUserData(
        user_id=session.user_id,
        session_id=session.session_id,
        current_state=session.current_state.value,
        current_block=session.current_block,
        answers=session.answers,
        messages=[
            MessageView(role=m.role.value, content=m.content, timestamp=m.timestamp)
            for m in recent
        ],
        created_at=session.created_at,
        updated_at=session.updated_at,
    )
