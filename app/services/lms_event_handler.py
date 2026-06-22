"""Handles events pushed from LMS via SQS (on STAGE_USER_RESPONSE_QUEUE).

Two event types:
- BS_REQUIRED: bank statement needed — send webview link from LMS event
- BS_RESULT: bank statement submission outcome (SUCCESS/FAILURE)
"""

from __future__ import annotations

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.models.notification import NotificationRequest
from app.models.session import ConversationState
from app.repositories.session_repository import SessionRepository
from app.services.notification_publisher import NotificationPublisher

logger = get_logger(__name__)

_SUCCESS_STATUSES = {"SUCCESS"}
_FAILURE_STATUSES = {"FAILURE"}

# Debug: forward all LMS events to this number
_DEBUG_PHONE = "918053410145"


def _session_key(phone: str) -> str:
    """Canonicalise a phone number to the session-key format.

    Sessions are keyed off the WhatsApp ``user_phone_number`` (digits only,
    including the ``91`` country code, e.g. ``919971664162``). LMS events carry
    a bare 10-digit number (``9971664162``), so prepend the country code to
    match — otherwise the session lookup misses and the event is dropped.
    """

    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) == 10:
        digits = "91" + digits
    return digits


class LmsEventHandler:
    """Consumes LMS events and updates bot sessions accordingly."""

    def __init__(
        self,
        repository: SessionRepository,
        publisher: NotificationPublisher,
        settings: Settings | None = None,
    ) -> None:
        self._repo = repository
        self._publisher = publisher
        self._settings = settings or get_settings()

    async def handle_lms_event(self, body: dict) -> None:
        """Route incoming LMS event by type."""

        event_type = body.get("eventType")
        logger.info(
            "lms_event_received",
            event_type=event_type,
            source=body.get("source"),
            client_id=body.get("clientId"),
            loan_id=body.get("loanId"),
            phone=body.get("phoneNumber"),
            status=body.get("status"),
            error_code=body.get("errorCode"),
        )

        if event_type == "BS_REQUIRED":
            await self._handle_bs_required(body)
        elif event_type == "AA_CALLBACK_RECEIVED":
            await self._handle_aa_callback(body)
        elif event_type == "BS_RESULT":
            await self._handle_bs_result(body)
        else:
            # Only forward unknown/unhandled events to debug phone
            logger.warning("lms_event_unknown", event_type=event_type)
            await self._forward_to_debug(body)

    async def _forward_to_debug(self, body: dict) -> None:
        """Send a summary of every LMS event to the debug phone."""
        import json
        event_type = body.get("eventType", "UNKNOWN")
        phone = body.get("phoneNumber") or body.get("phoneNumberClient", "?")
        loan_id = body.get("loanId", "?")
        status = body.get("status", "")
        summary = (
            f"[LMS EVENT]\n"
            f"Type: {event_type}\n"
            f"Phone: {phone}\n"
            f"LoanId: {loan_id}\n"
            f"Status: {status}\n"
            f"Full: {json.dumps(body, default=str)[:500]}"
        )
        try:
            await self._publisher.send_template_reply(_DEBUG_PHONE, {"message": summary})
        except Exception:
            logger.exception("debug_forward_failed")

    async def _handle_bs_required(self, body: dict) -> None:
        phone = _session_key(body.get("phoneNumber", ""))
        client_id = body.get("clientId")
        loan_id = body.get("loanId")
        webview_url = body.get("redirectionUrl")

        session = await self._repo.get_session(phone)
        if session is None:
            logger.warning("bs_required_no_session", phone=phone, loan_id=loan_id)
            return

        # Idempotency: skip if already handled for this loan
        if session.current_state == ConversationState.AA_CONSENT_PENDING and session.lms_loan_id == loan_id:
            logger.info("bs_required_duplicate", phone=phone, loan_id=loan_id)
            return

        if not webview_url:
            logger.error("bs_required_no_redirect_url", phone=phone, loan_id=loan_id)
            return

        session.lms_client_id = client_id
        session.lms_loan_id = loan_id
        session.aa_redirection_url = webview_url
        session.current_state = ConversationState.AA_CONSENT_PENDING

        # Bank-statement (Account Aggregator) step → send the dedicated FYNO
        # event; the consent/webview URL rides in the ``aaUrl`` param and the
        # rest of the copy lives in the WA_JOURNEY_AA_INTRO_EVENT template.
        await self._publisher.send_template(
            NotificationRequest(
                phone_number=phone,
                notification_name=self._settings.notification_name_aa_intro,
                params={self._settings.aa_url_param: webview_url},
            )
        )
        await self._repo.save_session(session)
        logger.info("bs_required_handled", phone=phone, loan_id=loan_id, webview_url=webview_url)

    async def _handle_aa_callback(self, body: dict) -> None:
        """AA_CALLBACK_RECEIVED → acknowledge the bank-statement submission.

        Fired once the user finishes the Account Aggregator consent and the
        statement lands. We just reassure the user while offers are processed
        (the offers themselves arrive later via the offers-ready callback).
        """

        phone = _session_key(body.get("phoneNumber", ""))
        loan_id = body.get("loanId")
        if not phone:
            logger.warning("aa_callback_no_phone", body=body)
            return

        message = (
            "Thank you for submitting your bank statement. "
            "Please wait for 2 minutes to let us process it and provide offers to you."
        )
        await self._publisher.send_template_reply(phone, {"message": message})
        logger.info("aa_callback_handled", phone=phone, loan_id=loan_id)

    async def _handle_bs_result(self, body: dict) -> None:
        phone = _session_key(body.get("phoneNumber", ""))
        status = body.get("status", "")
        loan_id = body.get("loanId")
        error_code = body.get("errorCode")

        session = await self._repo.get_session(phone)
        if session is None:
            logger.warning("bs_result_no_session", phone=phone, loan_id=loan_id)
            return

        if status in _SUCCESS_STATUSES:
            message = (
                "\u2705 Bank statement submitted successfully!\n\n"
                "Your loan evaluation is now complete. We'll share your "
                "personalized loan offer shortly. Stay tuned!"
            )
        elif status in _FAILURE_STATUSES:
            message = (
                "Sorry, bank verification could not be completed. "
                "Please try again or contact support."
            )
        else:
            logger.warning("bs_result_unexpected_status", phone=phone, status=status)
            return

        session.current_state = ConversationState.MAIN_MENU
        await self._publisher.send_template_reply(phone, {"message": message})
        await self._repo.save_session(session)
        logger.info("bs_result_handled", phone=phone, loan_id=loan_id, status=status, error_code=error_code)
