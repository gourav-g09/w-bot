"""Tests for the inbound flow: decode → router (menu/support/survey) → on survey
completion, hand off to the KYC + loan-offer journey → publish.

The router is the front door; once the survey completes (state ``EVALUATING``)
or the session is already on the loan/KYC path, ``MessageService`` drives
``LoanJourneyService`` instead. A trimmed single-block survey keeps the
end-to-end tests short.
"""
from __future__ import annotations

import json

from app.core.config import Settings
from app.models.notification import UserReply
from app.repositories.memory_repository import InMemorySessionRepository
from app.services.clients.lms_client import FakeLmsClient
from app.services.clients.user_service_client import FakeUserServiceClient
from app.services.context_service import ContextService
from app.services.extractor import FakeExtractor
from app.services.faq_matcher import FakeFaqMatcher
from app.services.intent import KeywordIntentClassifier
from app.services.loan_journey import LoanJourneyService
from app.services.message_service import MessageService, canonical_phone, decode_envelope
from app.services.notification_publisher import NotificationPublisher
from app.services.offers_service import OffersService
from app.services.router import ConversationRouter
from app.services.session_service import SessionService
from app.services.sqs_gateway import InMemorySqsGateway
from app.services.support import FakeAnswerer, SupportService
from app.services.survey import SurveyService
from app.services.survey_schema import Block, Param

QUEUE = "NOTIFICATION_COMMON_QUEUE_DEV"

# A one-field, one-block survey so a single answer completes intake and triggers
# the journey handoff — the full BLOCKS schema is exercised in test_survey.py.
# The key must NOT collide with the real schema: SurveyService.handle resolves the
# active block via the global block_by_key(), falling back to this block only when
# the key is unknown.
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


def _build(
    user: FakeUserServiceClient | None = None,
) -> tuple[MessageService, InMemorySqsGateway, InMemorySessionRepository, FakeUserServiceClient]:
    settings = Settings(
        _env_file=None,
        queue_notification_common=QUEUE,
        notification_name_reply="CustomReply",
        bot_public_base_url="https://bot.test",
    )
    user_client = user or FakeUserServiceClient()
    gateway = InMemorySqsGateway()
    repo = InMemorySessionRepository()
    # One survey shared by the router (handles answers) and the journey (starts it
    # once KYC is AUTHORIZED), so both use the same one-block test schema.
    survey = SurveyService(
        FakeExtractor({"solo": {"loanAmount": 50000}}), blocks=[_SURVEY_BLOCK]
    )
    router = ConversationRouter(
        survey,
        SupportService(FakeFaqMatcher(None), FakeAnswerer(None)),
        KeywordIntentClassifier(),
    )
    service = MessageService(
        session_service=SessionService(repo),
        context_service=ContextService(),
        router=router,
        journey_service=LoanJourneyService(
            user_client, FakeLmsClient(), settings, survey
        ),
        publisher=NotificationPublisher(gateway, settings),
        offers_service=OffersService(settings),
    )
    return service, gateway, repo, user_client


def _envelope(phone: str, text: str) -> dict:
    """The actual double-JSON SQS envelope produced by the notification service."""
    inner = json.dumps(
        {"userPhoneNumber": phone, "userResponse": text, "responseMessageType": "WA_JOURNEY"}
    )
    return {"operator": "FYNO", "data": inner}


def test_decode_envelope_handles_double_json() -> None:
    data = decode_envelope(_envelope("917027551702", "Take a loan"))
    assert data == {
        "userPhoneNumber": "917027551702",
        "userResponse": "Take a loan",
        "responseMessageType": "WA_JOURNEY",
    }


def test_decode_envelope_rejects_garbage() -> None:
    assert decode_envelope({"operator": "FYNO", "data": "not json"}) is None


def test_canonical_phone_adds_country_code() -> None:
    assert canonical_phone("7027551702") == "917027551702"      # bare 10-digit
    assert canonical_phone("917027551702") == "917027551702"    # already prefixed
    assert canonical_phone("+91 70275-51702") == "917027551702" # punctuation stripped


async def test_first_message_publishes_menu() -> None:
    service, gateway, _, _ = _build()

    await service.handle_user_reply(UserReply(user_phone_number="91", user_response="hi"))

    published = gateway.published(QUEUE)
    assert len(published) == 1
    assert "would you like" in published[0]["params"]["message"].lower()  # menu


async def test_apply_for_loan_starts_otp_login() -> None:
    service, _, repo, user = _build()

    await service.handle_user_reply(UserReply(user_phone_number="91", user_response="hi"))            # menu
    await service.handle_user_reply(UserReply(user_phone_number="91", user_response="apply for a loan"))  # -> OTP login

    session = await repo.get_session("91")
    assert session.current_state.value == "AWAITING_OTP"
    assert user.otp_requests == ["91"]  # login OTP sent before anything else


async def test_unverified_after_otp_gets_kyc_link() -> None:
    service, gateway, _, _ = _build()  # not authorized

    await service.handle_user_reply(UserReply(user_phone_number="91", user_response="hi"))            # menu
    await service.handle_user_reply(UserReply(user_phone_number="91", user_response="apply for a loan"))  # -> OTP
    s = await service.handle_user_reply(UserReply(user_phone_number="91", user_response="123456"))    # verify -> consent gate
    assert s.current_state.value == "AWAITING_CONSENT"
    s = await service.handle_user_reply(UserReply(user_phone_number="91", user_response="yes"))       # consent -> KYC gate

    # KYC is a hard gate (before the survey): unverified → DigiLocker link via the
    # dedicated FYNO button template, with the per-user URL as the url variable.
    assert s.current_state.value == "KYC_PENDING"
    last = gateway.published(QUEUE)[-1]
    assert last["notificationName"] == "KYC_WEB_LINK_TEMPLATE"
    assert last["params"]["kycUrl"].startswith("https://kyc.example.test/digilocker/")


async def test_verified_runs_survey_after_kyc_then_offer() -> None:
    service, gateway, _, _ = _build(FakeUserServiceClient(authorized={"U91"}))

    await service.handle_user_reply(UserReply(user_phone_number="91", user_response="hi"))            # menu
    await service.handle_user_reply(UserReply(user_phone_number="91", user_response="apply for a loan"))  # -> OTP
    s = await service.handle_user_reply(UserReply(user_phone_number="91", user_response="123456"))    # verify -> KYC ok -> survey
    assert s.current_state.value == "SURVEY_FILL"  # survey only starts AFTER KYC

    s = await service.handle_user_reply(UserReply(user_phone_number="91", user_response="50000"))     # survey done -> offer
    msg = gateway.published(QUEUE)[-1]["params"]["message"]
    assert "eligible" in msg.lower()
    assert s.current_state.value == "OFFER_PRESENTED"
    assert s.answers.get("loanAmount") == 50000


async def test_real_envelope_payload_is_processed() -> None:
    service, gateway, _, _ = _build()
    await service.handle_user_reply_payload(_envelope("917027551702", "hi"))
    assert len(gateway.published(QUEUE)) == 1


async def test_offers_completed_transitions_state() -> None:
    service, gateway, repo, _ = _build()
    # bare 10-digit phone (as the callback sends it) → canonicalised to 91…
    inner = json.dumps({"phoneNumberClient": "7027551702", "status": "COMPLETED"})

    await service.handle_user_reply_payload({"operator": "FYNO", "data": inner})

    session = await repo.get_session("917027551702")          # matched the 91 key
    assert session.current_state.value == "OFFERS_READY"
    # No auth on this session (and no offers fetch in tests) → no message sent.
    assert gateway.published("NOTIFICATION_COMMON_QUEUE_DEV") == []


async def test_offers_pending_status_ignored() -> None:
    service, gateway, repo, _ = _build()
    inner = json.dumps({"phoneNumberClient": "7027551702", "status": "CREDIT_REPORT_REQUIRED"})

    await service.handle_user_reply_payload({"operator": "FYNO", "data": inner})

    # Non-COMPLETED → no transition, no message.
    assert await repo.get_session("917027551702") is None
    assert gateway.published("NOTIFICATION_COMMON_QUEUE_DEV") == []


async def test_non_wa_journey_is_ignored() -> None:
    service, gateway, _, _ = _build()
    inner = json.dumps(
        {"userPhoneNumber": "9", "userResponse": "x", "responseMessageType": "MUW_INITIATED"}
    )
    await service.handle_user_reply_payload({"operator": "FYNO", "data": inner})
    assert gateway.published(QUEUE) == []  # skipped


def _kyc_status_event(phone: str, proof: str = "AADHAAR") -> dict:
    """A backend KYC-status push as it actually arrives on the queue.

    The backend publishes via ``QueueMessagingTemplate.convertAndSend(POJO)`` (the
    same way every other event is published), so the SQS body is the FLAT JSON of
    the event — no ``{operator,data}`` envelope. ``decode_envelope`` handles this
    by falling back to the whole body when there's no ``data`` key.
    """
    return {"userPhoneNumber": phone, "responseMessageType": "WA_KYC_STATUS", "proofType": proof}


async def test_backend_kyc_event_pushes_pan_without_reply() -> None:
    # The backend signals Aadhaar landed (no user reply). The event rides the
    # shared user-response queue and must push the PAN ask on its own.
    user = FakeUserServiceClient()
    service, gateway, repo, _ = _build(user)

    await service.handle_user_reply(UserReply(user_phone_number="91", user_response="hi"))
    await service.handle_user_reply(UserReply(user_phone_number="91", user_response="apply for a loan"))
    await service.handle_user_reply(UserReply(user_phone_number="91", user_response="123456"))  # OTP -> consent
    s = await service.handle_user_reply(UserReply(user_phone_number="91", user_response="yes"))  # consent -> link
    assert s.current_state.value == "KYC_PENDING"
    before = len(gateway.published(QUEUE))

    user.mark_aadhaar_done("U91")  # DigiLocker webhook recorded the proof on the backend
    await service.handle_user_reply_payload(_kyc_status_event("91"))  # backend push

    published = gateway.published(QUEUE)
    assert len(published) == before + 1  # exactly one new message
    assert "pan" in published[-1]["params"]["message"].lower()
    assert (await repo.get_session("91")).current_state.value == "KYC_PAN"


async def test_backend_kyc_event_is_idempotent() -> None:
    # A duplicate event (SQS is at-least-once) must not double-advance: once we're
    # at KYC_PAN the session no longer matches the wait-states, so it's dropped.
    user = FakeUserServiceClient()
    service, gateway, _, _ = _build(user)
    for text in ("hi", "apply for a loan", "123456", "yes"):
        await service.handle_user_reply(UserReply(user_phone_number="91", user_response=text))

    user.mark_aadhaar_done("U91")
    await service.handle_user_reply_payload(_kyc_status_event("91"))
    after_first = len(gateway.published(QUEUE))
    await service.handle_user_reply_payload(_kyc_status_event("91"))  # duplicate
    assert len(gateway.published(QUEUE)) == after_first  # nothing extra


async def test_backend_kyc_event_matches_across_phone_format() -> None:
    # Session is keyed by the WhatsApp number "917027551702"; the backend sends
    # the 10-digit "7027551702". The handler must still find the session.
    user = FakeUserServiceClient()
    service, gateway, repo, _ = _build(user)
    for text in ("hi", "apply for a loan", "123456", "yes"):
        await service.handle_user_reply(UserReply(user_phone_number="917027551702", user_response=text))
    assert (await repo.get_session("917027551702")).current_state.value == "KYC_PENDING"
    before = len(gateway.published(QUEUE))

    user.mark_aadhaar_done("U917027551702")
    await service.handle_user_reply_payload(_kyc_status_event("7027551702"))  # 10-digit

    assert len(gateway.published(QUEUE)) == before + 1
    assert "pan" in gateway.published(QUEUE)[-1]["params"]["message"].lower()
    assert (await repo.get_session("917027551702")).current_state.value == "KYC_PAN"


async def test_backend_kyc_event_accepts_enveloped_form() -> None:
    # Defensive: even if the event is wrapped in the {operator,data} envelope (the
    # FYNO inbound shape), decode_envelope unwraps it and we still push the PAN ask.
    user = FakeUserServiceClient()
    service, gateway, repo, _ = _build(user)
    for text in ("hi", "apply for a loan", "123456", "yes"):
        await service.handle_user_reply(UserReply(user_phone_number="91", user_response=text))
    before = len(gateway.published(QUEUE))

    user.mark_aadhaar_done("U91")
    enveloped = {"operator": "TBAL", "data": json.dumps(_kyc_status_event("91"))}
    await service.handle_user_reply_payload(enveloped)

    assert len(gateway.published(QUEUE)) == before + 1
    assert (await repo.get_session("91")).current_state.value == "KYC_PAN"


async def test_backend_kyc_event_ignored_without_active_session() -> None:
    # A late/foreign event for a user with no in-flight session must NOT spin up a
    # fresh session or publish anything.
    service, gateway, repo, _ = _build()
    await service.handle_user_reply_payload(_kyc_status_event("99"))
    assert gateway.published(QUEUE) == []
    assert await repo.get_session("99") is None


async def test_resume_after_kyc_publishes_and_requires_token() -> None:
    user = FakeUserServiceClient()
    service, gateway, repo, _ = _build(user)

    # OTP login → unverified → the journey sends the KYC link and stores a
    # correlation token on the session.
    await service.handle_user_reply(UserReply(user_phone_number="917027551702", user_response="hi"))
    await service.handle_user_reply(
        UserReply(user_phone_number="917027551702", user_response="apply for a loan")
    )  # -> OTP
    await service.handle_user_reply(
        UserReply(user_phone_number="917027551702", user_response="123456")
    )  # verify -> consent gate
    session = await service.handle_user_reply(
        UserReply(user_phone_number="917027551702", user_response="yes")
    )  # consent -> KYC link
    token = session.kyc_correlation_token
    assert token
    assert session.current_state.value == "KYC_PENDING"
    published_after_link = len(gateway.published(QUEUE))

    # A wrong token is rejected and publishes nothing extra.
    assert await service.resume_after_kyc("917027551702", "wrong") is None
    assert len(gateway.published(QUEUE)) == published_after_link

    # The user finishes KYC; the return redirect resumes the journey. KYC is now
    # AUTHORIZED → the hard gate passes and the survey starts (banner + Block 1).
    user.mark_authorized("U917027551702")
    assert await service.resume_after_kyc("917027551702", token) is not None
    last = gateway.published(QUEUE)[-1]["params"]["message"]
    assert "verified" in last.lower()  # KYC-complete banner
    resumed = await repo.get_session("917027551702")
    assert resumed.current_state.value == "SURVEY_FILL"


async def test_kyc_link_is_per_user_and_populates_template() -> None:
    # Two different unverified users each apply + verify OTP → each is sent the
    # dedicated FYNO KYC template. The per-user DigiLocker URL (from
    # init_digilocker) must populate the configured `kycUrl` variable and differ
    # between users — never a shared or blank link.
    service, gateway, _, _ = _build()

    async def drive_to_kyc(phone: str) -> dict:
        await service.handle_user_reply(UserReply(user_phone_number=phone, user_response="hi"))
        await service.handle_user_reply(UserReply(user_phone_number=phone, user_response="apply for a loan"))
        await service.handle_user_reply(UserReply(user_phone_number=phone, user_response="123456"))  # OTP -> consent
        await service.handle_user_reply(UserReply(user_phone_number=phone, user_response="yes"))     # consent -> KYC link
        return gateway.published(QUEUE)[-1]

    a = await drive_to_kyc("911111111111")
    b = await drive_to_kyc("922222222222")

    for msg, phone in ((a, "911111111111"), (b, "922222222222")):
        assert msg["notificationName"] == "KYC_WEB_LINK_TEMPLATE"
        url = msg["params"]["kycUrl"]  # the configured template variable
        assert url, "kycUrl must be populated, not blank"
        assert url.endswith(f"/U{phone}")  # this user's own DigiLocker URL
    assert a["params"]["kycUrl"] != b["params"]["kycUrl"]  # distinct per user
