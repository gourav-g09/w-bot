"""Run the SQS consumers against the dedicated queues (real processing).

Builds the production dependency graph and processes the user-response and
delivery-report queues. By default it processes whatever is currently queued and
exits; pass ``--loop`` to run continuously like the live service.

    python scripts/run_consumer.py          # process current backlog, then exit
    python scripts/run_consumer.py --loop   # run forever (Ctrl+C to stop)
"""

from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.config import get_settings
from app.repositories.memory_repository import InMemorySessionRepository
from app.services.clients.factory import build_backend_clients
from app.services.context_service import ContextService
from app.services.conversation_log import ConversationLogger
from app.services.extractor import OpenAIExtractor
from app.services.faq_matcher import OpenAIFaqMatcher
from app.services.intent import OpenAIIntentClassifier
from app.services.loan_journey import LoanJourneyService
from app.services.message_service import MessageService
from app.services.notification_publisher import NotificationPublisher
from app.services.router import ConversationRouter
from app.services.session_service import SessionService
from app.services.support import OpenAIAnswerer, SupportService
from app.services.survey import SurveyService
from app.services.sqs_consumer import SqsConsumer
from app.services.sqs_gateway import Boto3SqsGateway


async def main() -> int:
    run_forever = "--loop" in sys.argv
    settings = get_settings()
    gateway = Boto3SqsGateway(settings)
    repo = InMemorySessionRepository()
    # Same backend wiring as the app: http / sqs / fakes per settings.
    backends = build_backend_clients(settings, gateway)
    # One survey instance shared by the router (collects answers) and the journey
    # (starts it once KYC is AUTHORIZED) — mirrors create_app() in app/main.py.
    survey_service = SurveyService(OpenAIExtractor(settings))
    router = ConversationRouter(
        survey_service,
        SupportService(
            OpenAIFaqMatcher(settings),
            OpenAIAnswerer(settings),
            high_confidence_threshold=settings.faq_high_confidence_threshold,
        ),
        OpenAIIntentClassifier(settings),
    )
    message_service = MessageService(
        session_service=SessionService(repo),
        context_service=ContextService(),
        journey_service=LoanJourneyService(
            backends.user_client, backends.lms_client, settings, survey_service
        ),
        router=router,
        publisher=NotificationPublisher(gateway, settings),
        conversation_logger=ConversationLogger(),
    )
    consumers = [
        SqsConsumer(
            gateway, settings, settings.queue_user_response,
            message_service.handle_user_reply_payload, "user_response",
        ),
        SqsConsumer(
            gateway, settings, settings.queue_delivery_report,
            message_service.handle_delivery_report_payload, "delivery_report",
        ),
    ]
    # SQS-RPC: drain the backend response queue → resolve RPC futures. Requires
    # --loop (the journey awaits a response while this consumer runs concurrently).
    if backends.rpc is not None:
        consumers.append(
            SqsConsumer(
                gateway, settings, settings.queue_backend_response,
                backends.rpc.handle_response, "backend_response",
            )
        )

    try:
        if run_forever:
            for consumer in consumers:
                consumer.start()
            print("consumers running — Ctrl+C to stop")
            await asyncio.Event().wait()
            return 0

        total = sum([await consumer.poll_once() for consumer in consumers])
        print(f"\nprocessed {total} message(s)")
        for user_id, session in repo._sessions.items():
            print(f"session {user_id}: state={session.current_state.value}")
        return 0
    finally:
        await gateway.close()
        if backends.http_client is not None:
            await backends.http_client.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
