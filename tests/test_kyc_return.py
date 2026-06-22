"""Integration test for the GET /kyc/return DigiLocker redirect endpoint."""

from __future__ import annotations

import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.dependencies import get_message_service
from app.api.kyc import router as kyc_router
from app.core.config import Settings
from app.models.session import ConversationState, Session
from app.repositories.memory_repository import InMemorySessionRepository
from app.services.clients.lms_client import FakeLmsClient
from app.services.clients.user_service_client import FakeUserServiceClient
from app.services.context_service import ContextService
from app.services.extractor import FakeExtractor
from app.services.faq_matcher import FakeFaqMatcher
from app.services.intent import KeywordIntentClassifier
from app.services.loan_journey import LoanJourneyService
from app.services.message_service import MessageService
from app.services.notification_publisher import NotificationPublisher
from app.services.router import ConversationRouter
from app.services.session_service import SessionService
from app.services.sqs_gateway import InMemorySqsGateway
from app.services.support import FakeAnswerer, SupportService
from app.services.survey import SurveyService


async def _client_and_service(user: FakeUserServiceClient | None = None):
    settings = Settings(
        _env_file=None,
        queue_notification_common="Q",
        notification_name_reply="CustomReply",
    )
    user = user or FakeUserServiceClient(authorized={"U919999900000"})
    repo = InMemorySessionRepository()
    router = ConversationRouter(
        SurveyService(FakeExtractor()),
        SupportService(FakeFaqMatcher(None), FakeAnswerer(None)),
        KeywordIntentClassifier(),
    )
    gateway = InMemorySqsGateway()
    service = MessageService(
        session_service=SessionService(repo),
        context_service=ContextService(),
        router=router,
        journey_service=LoanJourneyService(
            user, FakeLmsClient(), settings, SurveyService(FakeExtractor())
        ),
        publisher=NotificationPublisher(gateway, settings),
    )
    # Seed a session mid-KYC (link sent, awaiting completion) with a known token.
    # Consent was already recorded before the link went out, so it's set here too.
    session = Session(user_id="919999900000")
    session.current_state = ConversationState.KYC_PENDING
    session.resolved_user_id = "U919999900000"
    session.kyc_correlation_token = "tok123"
    session.kyc_consent_given = True
    await repo.save_session(session)

    app = FastAPI()
    app.include_router(kyc_router)
    app.dependency_overrides[get_message_service] = lambda: service
    return app, service, gateway


@pytest.mark.asyncio
async def test_kyc_return_full_kyc_shows_complete() -> None:
    app, _, _ = await _client_and_service()  # default user is fully authorized
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get("/kyc/return", params={"u": "919999900000", "t": "tok123"})
    assert resp.status_code == 200
    assert "Verification complete" in resp.text  # full KYC done → survey path


@pytest.mark.asyncio
async def test_kyc_return_aadhaar_done_asks_pan_without_reply() -> None:
    # Aadhaar-only user lands on the returnUrl. The endpoint must poll, see the
    # Aadhaar proof, and PUSH the PAN ask to WhatsApp on its own — and the page
    # tells the user Aadhaar is complete and to return to WhatsApp.
    user = FakeUserServiceClient()
    user.mark_aadhaar_done("U919999900000")
    app, _, gateway = await _client_and_service(user)

    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get("/kyc/return", params={"u": "919999900000", "t": "tok123"})

    assert resp.status_code == 200
    assert "Aadhaar verification complete" in resp.text
    # The PAN ask was pushed to WhatsApp without the user replying.
    published = gateway.published("Q")
    assert published, "a WhatsApp message should have been pushed"
    assert "pan" in published[-1]["params"]["message"].lower()


@pytest.mark.asyncio
async def test_kyc_return_bad_token_returns_400() -> None:
    app, _, _ = await _client_and_service()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.get("/kyc/return", params={"u": "919999900000", "t": "nope"})
    assert resp.status_code == 400
