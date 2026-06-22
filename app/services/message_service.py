"""Message orchestration.

Consumes inbound SQS events and drives the conversation:

* user replies (:class:`UserReply`) advance the loan journey and publish the next
  message back;
* delivery reports (:class:`FynoWebhook` / :class:`DeliveryReport`) are logged.

Inbound envelope (from the notification service) is **double-JSON encoded**::

    {"operator": "FYNO", "data": "{\\"userPhoneNumber\\":..., \\"responseMessageType\\":\\"WA_JOURNEY\\"}"}

``data`` is itself a JSON string, so it is parsed a second time. We process
``responseMessageType == "WA_JOURNEY"`` (user replies) and ``"WA_KYC_STATUS"``
(backend KYC-status pushes that advance the journey without polling); other tags
are skipped.
"""

from __future__ import annotations

import json
from typing import Any

from app.core.logging import get_logger
from app.models.notification import (
    DeliveryReport,
    KycStatusEvent,
    NotificationRequest,
    UserReply,
)
from app.models.session import ConversationState, Session
from app.services.context_service import ContextService
from app.services.conversation_log import ConversationLogger
from app.services.loan_journey import LoanJourneyService
from app.services.lms_event_handler import LmsEventHandler
from app.services.notification_publisher import NotificationPublisher
from app.services.offers_service import OffersService
from app.services.router import ConversationRouter
from app.services.session_service import SessionService

logger = get_logger(__name__)

WA_JOURNEY = "WA_JOURNEY"
# Backend-pushed KYC-status events ride the SAME user-response queue, tagged with
# this responseMessageType. They let the bot advance the journey (e.g. send the
# PAN ask) the instant a DigiLocker/eKYC proof lands — no polling.
WA_KYC_STATUS = "WA_KYC_STATUS"

# KYC-status events only act on a session genuinely waiting on the async proof.
_KYC_WAIT_STATES = frozenset(
    {ConversationState.KYC_PENDING, ConversationState.KYC_REQUIRED}
)

# States owned by the KYC + loan-offer journey. While the session is in one of
# these, the router is bypassed and each reply drives ``LoanJourneyService``
# directly. ``EVALUATING`` is the survey→journey handoff point (the survey sets
# it on completion; we then advance the journey within the same turn).
_JOURNEY_STATES = frozenset(
    {
        ConversationState.EVALUATING,
        ConversationState.RESOLVING,
        ConversationState.AWAITING_OTP,
        ConversationState.AWAITING_CONSENT,
        ConversationState.KYC_PAN,
        ConversationState.KYC_REQUIRED,
        ConversationState.KYC_PENDING,
        ConversationState.KYC_COMPLETE,
        ConversationState.LOAN_SETUP,
        ConversationState.OFFER_PRESENTED,
        ConversationState.OFFER_ACCEPTED,
        ConversationState.ERROR,
    }
)

# Only this status means offers actually exist; intermediate ones are ignored.
OFFERS_COMPLETED_STATUS = "COMPLETED"
DEFAULT_COUNTRY_CODE = "91"


def canonical_phone(raw: str, country_code: str = DEFAULT_COUNTRY_CODE) -> str:
    """Normalise a phone to digits with the country code.

    WhatsApp/FYNO delivery needs the country code, and sessions are keyed by the
    full number. The offers callback sends a bare 10-digit number, so we prepend
    the country code to match the survey session and to deliver correctly.
    """

    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if len(digits) == 10:
        return country_code + digits
    return digits


def decode_envelope(body: dict[str, Any]) -> dict[str, Any] | None:
    """Decode the notification-service SQS envelope into the inner data dict.

    Real shape: ``{"operator": "FYNO", "data": "<escaped JSON string>"}`` — the
    ``data`` value is a JSON string (double-encoded), parsed a second time here.
    Tolerates ``data`` already being a dict, or a flat (un-enveloped) body.
    Returns ``None`` if it can't be decoded to a dict.
    """

    data: Any = body.get("data", body)
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


def _phone_candidates(phone: str) -> list[str]:
    """Session-key candidates for a phone, tolerating country-code differences.

    The bot keys sessions by the WhatsApp number FYNO delivers (91-prefixed),
    while a backend event may carry the 10-digit national number. Return the
    plausible keys in priority order: the digits as-given, the last 10, and the
    91-prefixed last 10 — deduped.
    """

    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    last10 = digits[-10:]
    out: list[str] = []
    for cand in (digits, last10, "91" + last10):
        if cand and cand not in out:
            out.append(cand)
    return out


class MessageService:
    """Python-driven conversation: each reply advances the journey and the next
    question is published back.

    FYNO is a forward-only pipe (it tags inbound with a static ``question`` value
    like "customblock"), so we ignore that tag and correlate a reply to the
    question we last asked via ``session.pending_question``.
    """

    def __init__(
        self,
        session_service: SessionService,
        context_service: ContextService,
        router: ConversationRouter,
        journey_service: LoanJourneyService,
        publisher: NotificationPublisher,
        conversation_logger: ConversationLogger | None = None,
        lms_event_handler: LmsEventHandler | None = None,
        offers_service: OffersService | None = None,
    ) -> None:
        self._sessions = session_service
        self._context = context_service
        self._router = router
        self._journey = journey_service
        self._publisher = publisher
        self._conversation_logger = conversation_logger
        self._lms_event_handler = lms_event_handler
        self._offers = offers_service

    # --- consumer callbacks (decode + dispatch) ---------------------------
    async def handle_user_reply_payload(self, body: dict[str, Any]) -> None:
        # TEMP DEBUG: dump the raw inbound envelope so we can see which field a
        # WhatsApp reply-button tap lands in (button payloads differ from text).
        logger.info("inbound_raw_debug", body=json.dumps(body, default=str))
        # LMS events arrive on the same queue with an "eventType" field
        event_type = body.get("eventType")
        if event_type and self._lms_event_handler:
            logger.info("lms_event_detected_on_user_queue", event_type=event_type)
            await self._lms_event_handler.handle_lms_event(body)
            return

        data = decode_envelope(body)
        if data is None:
            logger.warning("inbound_unparseable", stream="user_response", body=body)
            return
        # Also check inside decoded envelope for LMS events
        event_type = data.get("eventType")
        if event_type and self._lms_event_handler:
            logger.info("lms_event_detected_in_envelope", event_type=event_type)
            await self._lms_event_handler.handle_lms_event(data)
            return

        # Offers-ready status callback (a different message on the same queue):
        # carries phoneNumberClient + status, not a WA_JOURNEY user reply.
        if "phoneNumberClient" in data and "status" in data:
            await self.handle_offers_ready_event(data)
            return

        response_type = data.get("responseMessageType")
        # Backend KYC-status push (proof landed) → resume the journey without
        # waiting on a user reply. Shares this queue, distinguished by the tag.
        if response_type == WA_KYC_STATUS:
            await self.handle_kyc_status_event(data)
            return
        if response_type is not None and response_type != WA_JOURNEY:
            logger.info(
                "inbound_skipped", reason="not_wa_journey", response_type=response_type
            )
            return
        # Other flows share the queue and send foreign shapes (e.g. a credit-report
        # event with ``phoneNumberClient`` and no ``userPhoneNumber``); skip those
        # cleanly instead of raising a validation error on every redelivery.
        if "userPhoneNumber" not in data and "phone" not in data and "user_phone_number" not in data:
            logger.info("inbound_skipped", reason="no_user_phone", keys=list(data.keys()))
            return
        await self.handle_user_reply(UserReply.model_validate(data))

    async def handle_delivery_report_payload(self, body: dict[str, Any]) -> None:
        data = decode_envelope(body)
        if data is None:
            logger.warning("inbound_unparseable", stream="delivery", body=body)
            return
        await self.handle_delivery_report(DeliveryReport.model_validate(data))

    # --- domain handlers ---------------------------------------------------
    async def handle_user_reply(self, reply: UserReply) -> Session:
        """Record the reply against the pending question, send the next question."""

        user_id = "".join(ch for ch in reply.user_phone_number if ch.isdigit())

        session = await self._sessions.get_or_create_active_session(user_id)
        is_new_session = not session.conversation_history
        self._context.record_user_message(session, reply.user_response)

        if session.current_state in _JOURNEY_STATES:
            # On the login/KYC/loan path → drive the journey directly.
            next_message = await self._journey.advance(session, reply.user_response)
        elif session.current_state == ConversationState.AA_CONSENT_PENDING:
            # Waiting on the bank-statement (AA) link → just remind, don't route.
            next_message = (
                "Please complete the bank verification using the link we sent. "
                "You'll get a WhatsApp notification once it's done."
            )
        else:
            # Front door (MAIN_MENU/AI_SUPPORT) or mid-survey (SURVEY_FILL) → router.
            next_message = await self._router.handle(
                session, reply.user_response, is_new_session
            )
            # The router hands off to the journey by setting a journey state:
            # RESOLVING on the loan intent (→ starts OTP login), or EVALUATING when
            # the survey completes (→ loan offer). Drive that step this same turn.
            if session.current_state in _JOURNEY_STATES:
                next_message = await self._journey.advance(
                    session, reply.user_response
                )

        self._context.record_assistant_message(session, next_message)
        if self._conversation_logger is not None:
            if is_new_session:
                self._conversation_logger.log_session_start(user_id, session.session_id)
            self._conversation_logger.log_user(user_id, reply.user_response)
            self._conversation_logger.log_assistant(user_id, next_message)

        await self._publish_outbound(user_id, session, next_message)

        logger.info(
            "user_reply_handled",
            user_id=user_id,
            text=reply.user_response,
            answered=list(session.answers.keys()),
            pending=session.pending_question,
        )
        return await self._sessions.save(session)

    async def resume_after_kyc(self, user_id: str, token: str) -> Session | None:
        """Resume the journey after the DigiLocker return redirect.

        Looks up the session by phone, verifies the correlation token, then polls
        the backend KYC status (the Aadhaar result arrives via a webhook that can
        lag this redirect) and advances the journey — which pushes the next step
        (the PAN ask, or the survey once AUTHORIZED) WITHOUT the user having to
        reply. Returns the updated ``Session`` on success, or ``None`` on an
        unknown session / token mismatch (so the caller can show an error page).
        """

        user_id = "".join(ch for ch in user_id if ch.isdigit())
        session = await self._sessions.get_or_create_active_session(user_id)
        if not session.kyc_correlation_token or session.kyc_correlation_token != token:
            logger.warning("kyc_return_token_mismatch", user_id=user_id)
            return None

        next_message = await self._journey.resume_from_return(session)
        self._context.record_assistant_message(session, next_message)
        if self._conversation_logger is not None:
            self._conversation_logger.log_assistant(user_id, next_message)
        await self._publish_outbound(user_id, session, next_message)
        saved = await self._sessions.save(session)
        logger.info(
            "kyc_return_resumed", user_id=user_id, state=session.current_state.value
        )
        return saved

    async def handle_kyc_status_event(self, data: dict[str, Any]) -> None:
        """Handle a backend-pushed KYC-status event (proof landed) — no polling.

        The backend publishes this when a DigiLocker/eKYC proof completes, so we
        can push the next step the instant it happens. We only act on a session
        that is genuinely waiting on the async proof (``KYC_PENDING`` /
        ``KYC_REQUIRED``) and NEVER create one — a late or foreign event for a
        user with no in-flight session is ignored. Idempotent: once we advance to
        ``KYC_PAN`` (or beyond), a duplicate event no longer matches and is dropped.
        """

        if not any(k in data for k in ("userPhoneNumber", "phone", "user_phone_number")):
            logger.info("kyc_event_skipped", reason="no_user_phone", keys=list(data.keys()))
            return
        event = KycStatusEvent.model_validate(data)

        # The backend may send the mobile as 10 digits while the bot keys sessions
        # by the WhatsApp number (91-prefixed). Try both forms so a format mismatch
        # can't silently drop the event.
        session = user_id = None
        for candidate in _phone_candidates(event.user_phone_number):
            found = await self._sessions.get_active_session(candidate)
            if found is not None:
                session, user_id = found, candidate
                break
        if session is None or session.current_state not in _KYC_WAIT_STATES:
            logger.info(
                "kyc_event_ignored",
                phone=event.user_phone_number,
                state=session.current_state.value if session else None,
                kyc_status=event.kyc_status,
                proof_type=event.proof_type,
            )
            return

        logger.info(
            "kyc_event_received",
            user_id=user_id,
            kyc_status=event.kyc_status,
            proof_type=event.proof_type,
        )
        # The event fired *after* the proof landed → no need to poll the status.
        next_message = await self._journey.resume_from_return(session, poll=False)
        self._context.record_assistant_message(session, next_message)
        if self._conversation_logger is not None:
            self._conversation_logger.log_assistant(user_id, next_message)
        await self._publish_outbound(user_id, session, next_message)
        await self._sessions.save(session)
        logger.info(
            "kyc_event_resumed", user_id=user_id, state=session.current_state.value
        )

    async def handle_offers_ready_event(self, data: dict[str, Any]) -> None:
        """Offers status callback ``{phoneNumberClient, status}``.

        We only notify the user once ``status == COMPLETED`` (offers actually
        exist). Intermediate statuses (e.g. CREDIT_REPORT_REQUIRED) are ignored.
        The phone is canonicalised (country code added) so it matches the survey
        session and delivers on WhatsApp.
        """

        status = data.get("status")
        user_id = canonical_phone(data.get("phoneNumberClient") or "")
        if not user_id:
            logger.warning("offers_event_no_phone", body=data)
            return

        if status != OFFERS_COMPLETED_STATUS:
            logger.info("offers_status_pending", user_id=user_id, status=status)
            return

        session = await self._sessions.get_or_create_active_session(user_id)
        await self._sessions.transition_state(session, ConversationState.OFFERS_READY)
        logger.info("offers_ready_event", user_id=user_id, status=status)

        message: str | None = None
        if self._offers is not None:
            message = await self._offers.build_offers_message(session, status=status)

        if message:
            self._context.record_assistant_message(session, message)
            if self._conversation_logger is not None:
                self._conversation_logger.log_assistant(user_id, message)
            # Offers go out via the dedicated WA_JOURNEY_OFFERS_EVENT template;
            # the formatted offers list is fed as the body param.
            await self._publisher.send_offers(user_id, message)

        await self._sessions.save(session)

    async def handle_delivery_report(self, report: DeliveryReport) -> None:
        """Log a delivery report (delivered / undelivered / failed / ...)."""

        logger.info(
            "delivery_report",
            phone_number=report.phone_number,
            status=report.status,
            custom_id=report.custom_id,
            request_id=report.request_id,
            msg_id=report.msg_id,
        )

    async def _publish_outbound(
        self, user_id: str, session: Session, text: str
    ) -> None:
        """Publish the turn's outbound message.

        If the journey set a ``pending_template`` directive (e.g. the KYC web-link
        button template), publish that dedicated FYNO template with its params;
        otherwise send the free-text reply. The directive is one-shot — cleared
        once consumed.
        """

        directive = session.pending_template
        if directive:
            session.pending_template = None
            await self._publisher.send_template(
                NotificationRequest(
                    phone_number=user_id,
                    notification_name=directive["notification_name"],
                    params=directive.get("params") or {},
                )
            )
            return
        await self._publisher.send_template_reply(user_id, {"message": text})

    async def set_state(self, session: Session, state: ConversationState) -> Session:
        """Expose state transitions for future journey logic."""

        await self._sessions.transition_state(session, state)
        return await self._sessions.save(session)
