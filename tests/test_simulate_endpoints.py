"""Local end-to-end test of the dev /internal/simulate-* endpoints.

Drives the full Path A journey over HTTP through the real app wiring (in-memory
gateway + fake backends) — the same thing you do locally with curl.
"""

from __future__ import annotations

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from app.core.config import get_settings


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("USE_IN_MEMORY_SQS", "true")
    monkeypatch.setenv("CONSUMERS_ENABLED", "false")
    monkeypatch.setenv("BACKENDS_ENABLED", "false")  # fakes
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("NOTIFICATION_NAME_REPLY", "CustomReply")
    get_settings.cache_clear()
    from app.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c
    get_settings.cache_clear()


async def test_first_inbound_routes_to_menu_over_http(client: AsyncClient) -> None:
    """The merged front door (router) over the real app HTTP wiring.

    Under the survey→journey design, a fresh contact is greeted with the menu;
    the LLM survey then collects inputs before the KYC + loan journey takes over.
    The survey/KYC/offer hand-off itself needs the OpenAI extractor, so it is
    covered offline by the fake-based unit tests (test_message_service.py,
    test_loan_journey.py, test_kyc_return.py, test_sqs_rpc.py) rather than here.
    """
    phone = "917027551702"

    r = await client.post(
        "/internal/simulate-inbound", json={"phone": phone, "text": "hi"}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "MAIN_MENU"
    assert "would you like" in body["reply"].lower()  # the menu prompt


async def test_kyc_complete_requires_pending_kyc(client: AsyncClient) -> None:
    # No prior message for this phone -> nothing in progress.
    r = await client.post("/internal/simulate-kyc-complete", json={"phone": "910000000000"})
    assert r.status_code == 409


async def test_simulate_disabled_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USE_IN_MEMORY_SQS", "true")
    monkeypatch.setenv("CONSUMERS_ENABLED", "false")  # don't start pollers under test
    monkeypatch.setenv("BACKENDS_ENABLED", "false")  # fakes
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("NOTIFICATION_NAME_REPLY", "CustomReply")
    get_settings.cache_clear()
    from app.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post("/internal/simulate-inbound", json={"phone": "91", "text": "hi"})
    get_settings.cache_clear()
    assert r.status_code == 403
