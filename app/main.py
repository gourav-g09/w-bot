"""Application entry point and lifecycle wiring.

Constructs the dependency graph at startup, starts the background session
cleanup task and (optionally) the SQS consumers, and tears everything down on
shutdown.

Run locally with::

    uvicorn app.main:app --reload
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from app.api.internal import router as internal_router
from app.api.kyc import router as kyc_router
from app.api.sessions import router as sessions_router
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.repositories.memory_repository import InMemorySessionRepository
from app.services.cleanup_task import SessionCleanupTask
from app.services.clients.factory import build_backend_clients
from app.services.context_service import ContextService
from app.services.conversation_log import ConversationLogger
from app.services.extractor import OpenAIExtractor
from app.services.faq_matcher import OpenAIFaqMatcher
from app.services.intent import OpenAIIntentClassifier
from app.services.loan_journey import LoanJourneyService
from app.services.lms_client import LmsClient
from app.services.lms_event_handler import LmsEventHandler
from app.services.message_service import MessageService
from app.services.router import ConversationRouter
from app.services.support import OpenAIAnswerer, SupportService
from app.services.survey import SurveyService
from app.services.auth_service import AuthService
from app.services.offers_service import OffersService
from app.services.order_service import LoanOrderClient
from app.services.notification_publisher import NotificationPublisher
from app.services.session_service import SessionService
from app.services.sqs_consumer import ConsumerManager, SqsConsumer
from app.services.sqs_gateway import Boto3SqsGateway, InMemorySqsGateway

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Construct services on startup; release resources on shutdown."""

    configure_logging()
    settings = get_settings()
    logger.info(
        "application_starting",
        app_name=settings.app_name,
        environment=settings.environment,
        consumers_enabled=settings.consumers_enabled,
        lms_base_url=settings.lms_base_url,
        queue_user_response=settings.queue_user_response,
        queue_delivery_report=settings.queue_delivery_report,
    )

    # --- Construct the dependency graph -----------------------------------
    # In-memory gateway lets the whole app run locally with no AWS (replies are
    # readable back via the dev /internal/simulate-* endpoints).
    gateway = (
        InMemorySqsGateway()
        if settings.use_in_memory_sqs
        else Boto3SqsGateway(settings)
    )
    publisher = NotificationPublisher(gateway, settings)

    lms_client = LmsClient(settings)

    repository = InMemorySessionRepository()
    session_service = SessionService(repository)
    context_service = ContextService()
    survey_service = SurveyService(
        OpenAIExtractor(settings),
        order_client=LoanOrderClient(settings),
        auth_service=AuthService(settings),
    )
    support_service = SupportService(
        OpenAIFaqMatcher(settings),
        OpenAIAnswerer(settings),
        high_confidence_threshold=settings.faq_high_confidence_threshold,
    )
    router = ConversationRouter(
        survey_service, support_service, OpenAIIntentClassifier(settings)
    )

    # KYC + loan backends: http / sqs / fakes (shared factory keeps this in sync
    # with run_consumer.py).
    backends = build_backend_clients(settings, gateway)
    http_client = backends.http_client
    journey_service = LoanJourneyService(
        backends.user_client, backends.lms_client, settings, survey_service
    )
    conversation_logger = ConversationLogger()

    lms_event_handler = LmsEventHandler(
        repository=repository,
        publisher=publisher,
        settings=settings,
    )

    message_service = MessageService(
        session_service=session_service,
        context_service=context_service,
        router=router,
        journey_service=journey_service,
        publisher=publisher,
        conversation_logger=conversation_logger,
        lms_event_handler=lms_event_handler,
        offers_service=OffersService(settings, auth_service=AuthService(settings)),
    )

    cleanup_task = SessionCleanupTask(
        session_service, settings.cleanup_interval_seconds
    )

    # Consumers read ONLY the dedicated, Python-owned queues — never the shared
    # NOTIFICATION_*_TO_LMS queues. Disabled by default (see Settings).
    consumer_list = [
        SqsConsumer(
            gateway,
            settings,
            settings.queue_user_response,
            message_service.handle_user_reply_payload,
            label="user_response",
        ),
        SqsConsumer(
            gateway,
            settings,
            settings.queue_delivery_report,
            message_service.handle_delivery_report_payload,
            label="delivery_report",
        ),
    ]
    # SQS-RPC transport: drain the backend response queue → resolve RPC futures.
    if backends.rpc is not None:
        consumer_list.append(
            SqsConsumer(
                gateway,
                settings,
                settings.queue_backend_response,
                backends.rpc.handle_response,
                label="backend_response",
            )
        )
    consumers = ConsumerManager(consumer_list)

    # --- Expose services to request handlers ------------------------------
    app.state.settings = settings
    app.state.gateway = gateway
    app.state.publisher = publisher
    app.state.lms_client = lms_client
    app.state.repository = repository
    app.state.session_service = session_service
    app.state.journey_service = router
    app.state.message_service = message_service
    app.state.user_client = backends.user_client
    app.state.cleanup_task = cleanup_task
    app.state.lms_event_handler = lms_event_handler
    app.state.consumers = consumers

    cleanup_task.start()
    if settings.consumers_enabled:
        consumers.start()
    else:
        logger.warning("consumers_disabled", hint="set CONSUMERS_ENABLED=true to enable")
    logger.info("application_started")

    try:
        yield
    finally:
        logger.info("application_stopping")
        if settings.consumers_enabled:
            await consumers.stop()
        await cleanup_task.stop()
        await lms_client.close()
        await gateway.close()
        if http_client is not None:
            await http_client.aclose()
        logger.info("application_stopped")


def create_app() -> FastAPI:
    """Application factory."""

    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
    )
    app.include_router(internal_router)
    app.include_router(kyc_router)
    app.include_router(sessions_router)

    @app.get("/health", tags=["system"])
    async def health() -> dict[str, str]:
        """Liveness probe."""

        return {"status": "ok"}

    return app


app = create_app()
