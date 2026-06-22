"""Local conversation harness — drive the flow WITHOUT SQS/WhatsApp.

Builds the real service graph (real OpenAI extraction/intent, real state machine)
but swaps SQS for an in-memory gateway, so replies print to the terminal instead
of going to WhatsApp. Use it to watch ConversationState change as you chat.

    PYTHONPATH=. python scripts/local_chat.py            # default phone
    PYTHONPATH=. python scripts/local_chat.py 919999999999

Commands inside the REPL:
    <any text>            → sent as a user message
    /offers [STATUS]      → inject the offers callback (default status COMPLETED)
    /state                → print current state + collected answers
    /quit                 → exit

Note: completing the survey hits the REAL stage order API; /offers hits the REAL
offers API. State transitions happen regardless of whether those calls succeed.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

# Run from the project root so imports + relative paths (.env, FAQ dataset) work
# regardless of the directory this is launched from.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
os.chdir(_ROOT)

from app.core.config import get_settings
from app.models.notification import UserReply
from app.repositories.memory_repository import InMemorySessionRepository
from app.services.auth_service import AuthService
from app.services.context_service import ContextService
from app.services.extractor import OpenAIExtractor
from app.services.faq_matcher import OpenAIFaqMatcher
from app.services.intent import OpenAIIntentClassifier
from app.services.message_service import MessageService
from app.services.notification_publisher import NotificationPublisher
from app.services.offers_service import OffersService
from app.services.order_service import LoanOrderClient
from app.services.router import ConversationRouter
from app.services.session_service import SessionService
from app.services.sqs_gateway import InMemorySqsGateway
from app.services.support import OpenAIAnswerer, SupportService
from app.services.survey import SurveyService

DEFAULT_PHONE = "917027551702"


class CapturingOrderClient(LoanOrderClient):
    """Wraps the real order client to expose the last response to the harness."""

    def __init__(self, settings) -> None:
        super().__init__(settings)
        self.last: dict | None = None

    async def submit(self, *args, **kwargs):
        self.last = await super().submit(*args, **kwargs)
        return self.last


def build(settings) -> tuple[MessageService, InMemorySqsGateway, InMemorySessionRepository, CapturingOrderClient]:
    gateway = InMemorySqsGateway()
    repo = InMemorySessionRepository()
    order_client = CapturingOrderClient(settings)
    survey = SurveyService(
        OpenAIExtractor(settings),
        order_client=order_client,
        auth_service=AuthService(settings),
    )
    support = SupportService(
        OpenAIFaqMatcher(settings),
        OpenAIAnswerer(settings),
        high_confidence_threshold=settings.faq_high_confidence_threshold,
    )
    router = ConversationRouter(survey, support, OpenAIIntentClassifier(settings))
    service = MessageService(
        session_service=SessionService(repo),
        context_service=ContextService(),
        router=router,
        publisher=NotificationPublisher(gateway, settings),
        offers_service=OffersService(settings, auth_service=AuthService(settings)),
    )
    return service, gateway, repo, order_client


def describe_order(resp: dict | None) -> str:
    """Turn an order response into a clear placed / rejected verdict."""

    if not resp:
        return "❌ ORDER NOT SENT (no auth / skipped)"
    data = resp.get("data") or {}
    if isinstance(data, dict) and data.get("orderId"):
        return f"✅ ORDER PLACED — orderId={data['orderId']}  status={data.get('orderStatusType')}"
    if isinstance(data, dict) and data.get("code"):
        msg = (data.get("alert") or {}).get("message") or data.get("message")
        return f"❌ ORDER NOT PLACED — code={data.get('code')}  ({msg})"
    if resp.get("result") == "FAIL":
        return f"❌ ORDER FAILED — {resp.get('resultMessage')}"
    return f"⚠️ ORDER response unclear: {json.dumps(resp, ensure_ascii=False)}"


async def main() -> int:
    phone = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PHONE
    settings = get_settings()
    service, gateway, repo, order_client = build(settings)
    queue = settings.queue_notification_common
    order_shown = False

    print(f"\n💬 Local chat as {phone}.  Type a message, /offers, /state, or /quit.\n")
    seen = 0
    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line == "/quit":
            break

        if line == "/state":
            sess = await repo.get_session(phone)
            if sess is None:
                print("   (no session yet)\n")
            else:
                print(f"   state   : {sess.current_state.value}")
                print(f"   block   : {sess.current_block}")
                print(f"   answers : {json.dumps(sess.answers, ensure_ascii=False)}\n")
            continue

        if line.startswith("/offers"):
            parts = line.split()
            status = parts[1] if len(parts) > 1 else "COMPLETED"
            await service.handle_offers_ready_event(
                {"phoneNumberClient": phone, "status": status}
            )
        else:
            await service.handle_user_reply(
                UserReply(user_phone_number=phone, user_response=line)
            )

        # Print any new bot replies + the resulting state.
        published = gateway.published(queue)
        for msg in published[seen:]:
            print(f"\nbot> {msg['params']['message']}\n")
        seen = len(published)

        # Once the survey completes, surface the order-placement verdict.
        if order_client.last is not None and not order_shown:
            print(f"\n   {describe_order(order_client.last)}")
            order_shown = True

        sess = await repo.get_session(phone)
        if sess is not None:
            print(f"   [state: {sess.current_state.value}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
