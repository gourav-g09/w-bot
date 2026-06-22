"""End-to-end demo of the WhatsApp loan funnel (against in-process fakes).

Drives the funnel through the REAL entry points the SQS consumer uses:

* inbound user reply  -> MessageService.handle_user_reply_payload(envelope)
  (double-JSON decode + WA_JOURNEY filter + router → journey + publish)
* DigiLocker return   -> MessageService.resume_after_kyc(phone, token)

Funnel order (see app/services/loan_journey.py):
    MAIN_MENU → "apply" → WhatsApp OTP login → KYC hard-gate → survey → loan offer

The KYC/loan backends and the LLM survey are fakes (user-service / tc-lms
stand-ins + a one-question survey), so this runs with no live creds or OpenAI.
Swap to real clients by setting BACKENDS_ENABLED=true (and wire OpenAI).

Run: python scripts/demo_journey.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

# Make `app` importable when run as `python scripts/demo_journey.py`.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.config import Settings  # noqa: E402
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
from app.services.survey_schema import Block, Param

QUEUE = "NOTIFICATION_COMMON_QUEUE_DEMO"

# A one-question survey so a single answer completes intake (the full Blocks 1–4
# schema needs the real OpenAI extractor). The key must NOT collide with the real
# schema — SurveyService.handle resolves the active block via the global
# block_by_key() and only falls back to this block when the key is unknown.
_SURVEY_BLOCK = Block(
    key="solo",
    prompt="Great — how much would you like to borrow? (e.g. 50000)",
    params=[
        Param(
            "loanAmount", "numeric", minimum=1000, maximum=1000000,
            fallback_prompt="Please enter an amount between 1,000 and 10,00,000.",
        )
    ],
)


def _envelope(phone: str, text: str) -> dict:
    """The real double-JSON SQS envelope the notification service delivers."""
    inner = json.dumps(
        {"userPhoneNumber": phone, "userResponse": text, "responseMessageType": "WA_JOURNEY"}
    )
    return {"operator": "FYNO", "data": inner}


class Harness:
    def __init__(self, authorized: set[str] | None = None) -> None:
        settings = Settings(
            _env_file=None,
            queue_notification_common=QUEUE,
            notification_name_reply="CustomReply",
            bot_public_base_url="https://wa-bot.stage.example",
            # Send the KYC link inline in the free-text reply (no FYNO button
            # template) so the demo can print it from the `message` param.
            kyc_link_via_template=False,
        )
        self.user = FakeUserServiceClient(authorized=authorized)
        self.lms = FakeLmsClient()
        self.gateway = InMemorySqsGateway()
        self.repo = InMemorySessionRepository()
        # One survey shared by the router (collects answers) and the journey
        # (starts it once KYC is AUTHORIZED) — mirrors app/main.py create_app().
        survey = SurveyService(
            FakeExtractor({"solo": {"loanAmount": 50000}}), blocks=[_SURVEY_BLOCK]
        )
        router = ConversationRouter(
            survey,
            SupportService(FakeFaqMatcher(None), FakeAnswerer(None)),
            KeywordIntentClassifier(),
        )
        self.service = MessageService(
            session_service=SessionService(self.repo),
            context_service=ContextService(),
            router=router,
            journey_service=LoanJourneyService(self.user, self.lms, settings, survey),
            publisher=NotificationPublisher(self.gateway, settings),
        )

    def _last_bot_message(self) -> str:
        params = self.gateway.published(QUEUE)[-1]["params"]
        # Free-text replies carry `message`; a dedicated template (if enabled)
        # carries its own params instead — fall back to showing those.
        return params.get("message") or json.dumps(params)

    async def user_says(self, phone: str, text: str) -> None:
        print(f"\n👤  USER ({phone}): {text}")
        await self.service.handle_user_reply_payload(_envelope(phone, text))
        await self._show(phone)

    async def digilocker_return(self, phone: str) -> None:
        """Simulate the user finishing KYC on the web + the browser redirect."""
        session = await self.repo.get_session(phone)
        self.user.mark_authorized(session.resolved_user_id)
        print("        … user completes KYC on the DigiLocker page …")
        print(f"🌐  DigiLocker redirects → GET /kyc/return?u={phone}&t={session.kyc_correlation_token[:8]}…")
        await self.service.resume_after_kyc(phone, session.kyc_correlation_token)
        await self._show(phone)

    async def _show(self, phone: str) -> None:
        session = await self.repo.get_session(phone)
        print(f"🤖  BOT: {self._last_bot_message()}")
        print(f"        [state: {session.current_state.value}]")


async def path_a_new_user() -> None:
    print("=" * 72)
    print("PATH A — new / unverified user (OTP login → KYC → survey → loan)")
    print("=" * 72)
    h = Harness()
    phone = "917027551702"
    await h.user_says(phone, "hi")                  # → menu
    await h.user_says(phone, "apply for a loan")    # → WhatsApp OTP login
    await h.user_says(phone, "123456")              # OTP → unverified → KYC link
    await h.digilocker_return(phone)                # KYC done → survey starts
    await h.user_says(phone, "I need around 50,000")  # survey answer → loan offer
    await h.user_says(phone, "₹50,000")             # accept within bounds
    print(f"\n   ✔ fake tc-lms recorded acceptance: {h.lms.accepted}")


async def path_b_repeat_user() -> None:
    print("\n" + "=" * 72)
    print("PATH B — already-KYC'd user (OTP login → survey → loan, KYC skipped)")
    print("=" * 72)
    phone = "919812345678"
    h = Harness(authorized={f"U{phone}"})
    await h.user_says(phone, "hi")                  # → menu
    await h.user_says(phone, "apply for a loan")    # → OTP login
    await h.user_says(phone, "123456")              # OTP → already verified → survey
    await h.user_says(phone, "75000")               # survey answer → loan offer
    await h.user_says(phone, "75000")               # accept
    print(f"\n   ✔ fake tc-lms recorded acceptance: {h.lms.accepted}")


async def main() -> None:
    await path_a_new_user()
    await path_b_repeat_user()


if __name__ == "__main__":
    asyncio.run(main())
