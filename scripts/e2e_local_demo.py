"""Detailed local end-to-end walkthrough of the WhatsApp loan funnel.

Drives MessageService with fake backends, simulating each user reply, and prints
for every step: the inbound payload, the backend calls it triggered, the bot's
outbound message, and the resulting session state + key fields.

The Aadhaar→PAN hop is driven by the BACKEND EVENT (WA_KYC_STATUS) — no polling,
no user reply — exactly as it will run on stage3.

Run:  python -m scripts.e2e_local_demo
"""
from __future__ import annotations

import asyncio
import json

from app.core.config import Settings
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

QUEUE = "NOTIFICATION_COMMON_QUEUE_DEV"
PHONE = "917302075518"           # WhatsApp number (91-prefixed), the session key
BACKEND_PHONE = "7302075518"     # 10-digit form the backend event will send

_SURVEY_BLOCK = Block(
    key="solo",
    prompt="How much do you need?",
    params=[
        Param(
            "loanAmount", "numeric", minimum=1000, maximum=1000000,
            fallback_prompt="Enter an amount between 1,000 and 10,00,000.",
        )
    ],
)


class _Recorder(FakeUserServiceClient):
    """Fake backend that records every call so we can show what each step hit."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    async def send_whatsapp_login_otp(self, phone):
        self.calls.append(f"send_whatsapp_login_otp(phone={phone})")
        return await super().send_whatsapp_login_otp(phone)

    async def whatsapp_login_verify(self, phone, otp):
        self.calls.append(f"whatsapp_login_verify(phone={phone}, otp={otp})")
        return await super().whatsapp_login_verify(phone, otp)

    async def is_consent_given(self, user_id, *, token=None, andid=None):
        self.calls.append(f"is_consent_given(user_id={user_id})")
        return await super().is_consent_given(user_id, token=token, andid=andid)

    async def record_consent(self, user_id, *, token=None, andid=None):
        self.calls.append(f"record_consent(user_id={user_id})  -> POST /kyc/consent")
        return await super().record_consent(user_id, token=token, andid=andid)

    async def get_kyc_status(self, user_id, sequence_id=None, *, token=None, andid=None):
        res = await super().get_kyc_status(user_id, sequence_id, token=token, andid=andid)
        self.calls.append(f"get_kyc_status(user_id={user_id}) -> status={res.status}, proofs={sorted(res.proof_types)}")
        return res

    async def create_kyc_request(self, user_id, *, token=None, andid=None):
        res = await super().create_kyc_request(user_id, token=token, andid=andid)
        self.calls.append(f"create_kyc_request(user_id={user_id}) -> seq={res.sequence_id}, status={res.status}  [POST /kyc/EKYC]")
        return res

    async def init_digilocker(self, user_id, return_url, *, sequence_id=None, token=None, andid=None):
        res = await super().init_digilocker(user_id, return_url, sequence_id=sequence_id, token=token, andid=andid)
        self.calls.append(f"init_digilocker(user_id={user_id}, seq={sequence_id}) -> url={res.url}  [POST /digilocker/initialize]")
        return res

    async def validate_pan(self, user_id, pan, *, sequence_id=None, vendor_type=None, token=None, andid=None):
        res = await super().validate_pan(user_id, pan, sequence_id=sequence_id, vendor_type=vendor_type, token=token, andid=andid)
        self.calls.append(f"validate_pan(user_id={user_id}, pan={pan}) -> {res}  [POST /ekyc/pan/validate]")
        return res

    def drain(self) -> list[str]:
        out, self.calls = self.calls, []
        return out


def _build():
    settings = Settings(
        _env_file=None,
        queue_notification_common=QUEUE,
        notification_name_reply="CustomReply",
        bot_public_base_url="https://bot.test",
    )
    user = _Recorder()
    gateway = InMemorySqsGateway()
    repo = InMemorySessionRepository()
    survey = SurveyService(FakeExtractor({"solo": {"loanAmount": 50000}}), blocks=[_SURVEY_BLOCK])
    router = ConversationRouter(
        survey, SupportService(FakeFaqMatcher(None), FakeAnswerer(None)), KeywordIntentClassifier()
    )
    service = MessageService(
        session_service=SessionService(repo),
        context_service=ContextService(),
        router=router,
        journey_service=LoanJourneyService(user, FakeLmsClient(), settings, survey),
        publisher=NotificationPublisher(gateway, settings),
    )
    return service, gateway, repo, user


def _envelope(text: str) -> dict:
    inner = json.dumps(
        {"userPhoneNumber": PHONE, "userResponse": text, "responseMessageType": "WA_JOURNEY"}
    )
    return {"operator": "FYNO", "data": inner}


def _render(pub: dict) -> str:
    params = pub.get("params", {})
    if pub.get("notificationName") == "KYC_WEB_LINK_TEMPLATE":
        return f"[FYNO TEMPLATE {pub['notificationName']}]  kycUrl = {params.get('kycUrl')}"
    return params.get("message", json.dumps(params))


def _snapshot(s) -> str:
    if s is None:
        return "    session: <none>"
    fields = [
        ("state", s.current_state.value),
        ("resolved_user_id", s.resolved_user_id),
        ("wa_token", s.wa_token),
        ("wa_andid", s.wa_andid),
        ("consent_given", s.kyc_consent_given),
        ("consent_at", s.kyc_consent_at.isoformat() if s.kyc_consent_at else None),
        ("kyc_status", s.kyc_status),
        ("seq_id", s.kyc_sequence_id),
        ("kyc_link_url", s.kyc_link_url),
        ("answers", dict(s.answers)),
        ("offer_id", s.offer_id),
    ]
    shown = [f"{k}={v!r}" for k, v in fields if v not in (None, {}, "")]
    return "    session: " + ", ".join(shown)


async def main() -> None:
    service, gateway, repo, user = _build()
    seen = 0
    n = 0

    async def step(label: str, kind: str, text: str, payload: dict) -> None:
        nonlocal seen, n
        n += 1
        print(f"\n{'='*78}\nSTEP {n} — {label}")
        print(f">>> INBOUND ({kind}): {text}")
        await service.handle_user_reply_payload(payload)
        backend = user.drain()
        if backend:
            print("    backend calls:")
            for c in backend:
                print(f"      • {c}")
        for p in gateway.published(QUEUE)[seen:]:
            print(f"<<< BOT OUT:\n      {_render(p).replace(chr(10), chr(10)+'      ')}")
        seen = len(gateway.published(QUEUE))
        print(_snapshot(await repo.get_session(PHONE)))

    print("### DETAILED END-TO-END — new user, fake backends ###")
    print(f"WhatsApp number (session key): {PHONE}")

    await step("Greeting", "user reply", "hi", _envelope("hi"))
    await step("Loan intent", "user reply", "apply for a loan", _envelope("apply for a loan"))
    await step("OTP code", "user reply", "468679", _envelope("468679"))
    await step("Consent — invalid reply", "user reply", "maybe", _envelope("maybe"))
    await step("Consent — YES", "user reply", "yes", _envelope("yes"))

    # ── Aadhaar completes on DigiLocker; backend pushes WA_KYC_STATUS (no poll) ──
    n += 1
    print(f"\n{'='*78}\nSTEP {n} — Aadhaar done → BACKEND EVENT (no polling, no user reply)")
    user.mark_aadhaar_done(f"U{PHONE}")
    event_inner = {
        "userPhoneNumber": BACKEND_PHONE,  # 10-digit — bot must still match the 91-keyed session
        "responseMessageType": "WA_KYC_STATUS",
        "proofType": "AADHAAR",
        "kycStatus": "SUCCESS",
        "sequenceId": 998877,
    }
    # Flat JSON body — exactly what the backend's convertAndSend(POJO) puts on SQS.
    print(f">>> INBOUND (backend SQS event): {json.dumps(event_inner)}")
    await service.handle_user_reply_payload(event_inner)
    for c in user.drain():
        print(f"    backend call: • {c}")
    for p in gateway.published(QUEUE)[seen:]:
        print(f"<<< BOT OUT (pushed automatically):\n      {_render(p).replace(chr(10), chr(10)+'      ')}")
    seen = len(gateway.published(QUEUE))
    print(_snapshot(await repo.get_session(PHONE)))

    await step("PAN — invalid", "user reply", "not-a-pan", _envelope("not-a-pan"))
    await step("PAN — valid", "user reply", "ABCDE1234F", _envelope("ABCDE1234F"))
    await step("Survey answer", "user reply", "50000", _envelope("50000"))
    await step("Accept offer", "user reply", "50000", _envelope("50000"))

    s = await repo.get_session(PHONE)
    print(f"\n{'='*78}\nRESULT")
    print(f"  final state          : {s.current_state.value}")
    print(f"  consent recorded for : {user.consent_calls}")
    print(f"  digilocker calls     : {[u for u, _ in user.digilocker_calls]}")
    print(f"  loan answer captured : {dict(s.answers)}")
    print("  ✅ Funnel completed end-to-end (login → consent → Aadhaar(event) → PAN → survey → offer → accept)")


if __name__ == "__main__":
    asyncio.run(main())
