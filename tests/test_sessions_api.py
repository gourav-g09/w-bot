"""Tests for the read-only session/context APIs."""

from __future__ import annotations

from typing import AsyncIterator

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from app.core.config import get_settings
from app.models.session import ConversationState
from app.services.context_service import ContextService


@pytest.fixture
async def client_and_repo(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple]:
    # Boot the app with consumers OFF so no AWS is contacted.
    monkeypatch.setenv("CONSUMERS_ENABLED", "false")
    get_settings.cache_clear()

    from app.main import create_app

    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            yield c, app.state.repository

    get_settings.cache_clear()


async def _seed(repo) -> None:
    session = await repo.create_session("917027551702")
    session.answers = {"loanAmount": 50000, "purpose": "MEDICAL"}
    session.current_block = "block2"
    session.current_state = ConversationState.SURVEY_FILL
    ctx = ContextService()
    ctx.record_user_message(session, "I need 50k")
    ctx.record_assistant_message(session, "What's your employment type?")
    await repo.save_session(session)


async def test_get_session_returns_data(client_and_repo) -> None:
    client, repo = client_and_repo
    await _seed(repo)

    r = await client.get("/sessions/917027551702")

    assert r.status_code == 200
    body = r.json()
    assert body["user_id"] == "917027551702"
    assert body["answers"] == {"loanAmount": 50000, "purpose": "MEDICAL"}
    assert body["current_block"] == "block2"
    assert body["message_count"] == 2


async def test_get_context_returns_recent_messages(client_and_repo) -> None:
    client, repo = client_and_repo
    await _seed(repo)

    r = await client.get("/sessions/917027551702/context?limit=10")

    assert r.status_code == 200
    msgs = r.json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[0]["content"] == "I need 50k"


async def test_get_current_user_data_combined(client_and_repo) -> None:
    client, repo = client_and_repo
    await _seed(repo)

    r = await client.get("/sessions/917027551702/current?limit=10")

    assert r.status_code == 200
    body = r.json()
    # state + saved JSON + recent messages, all in one view
    assert body["current_state"] == "SURVEY_FILL"
    assert body["current_block"] == "block2"
    assert body["answers"] == {"loanAmount": 50000, "purpose": "MEDICAL"}
    assert [m["role"] for m in body["messages"]] == ["user", "assistant"]
    assert body["messages"][0]["content"] == "I need 50k"


async def test_unknown_session_is_404(client_and_repo) -> None:
    client, _ = client_and_repo
    r = await client.get("/sessions/000000")
    assert r.status_code == 404


async def test_list_sessions(client_and_repo) -> None:
    client, repo = client_and_repo
    await _seed(repo)

    r = await client.get("/sessions")

    assert r.status_code == 200
    rows = r.json()
    assert any(row["user_id"] == "917027551702" for row in rows)
