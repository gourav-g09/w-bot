"""Session domain model and conversation state enum."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from app.models.message import ConversationMessage


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _new_session_id() -> str:
    return str(uuid.uuid4())


class ConversationState(str, Enum):
    """Finite set of states for the resolver-first loan + KYC journey.

    The journey resolves backend truth on every turn and branches:
    new/unverified users go through a DigiLocker KYC web-link handoff
    (``KYC_REQUIRED`` -> ``KYC_PENDING`` -> ``KYC_COMPLETE``);
    verified users go straight to the loan
    (``LOAN_SETUP`` -> ``OFFER_PRESENTED`` ->``OFFER_ACCEPTED``).
    See :mod:`app.services.loan_journey`.
    """

    MAIN_MENU = "MAIN_MENU"  # default — greet + route (support vs apply)

    # Router / survey / support states.
    SURVEY_FILL = "SURVEY_FILL"  # collecting survey answers (Blocks 1–4)
    AI_SUPPORT = "AI_SUPPORT"  # answering FAQ/support questions
    EVALUATING = "EVALUATING"  # survey complete, evaluating eligibility
    OFFERS_READY = "OFFERS_READY"  # eligibility done — loan offers available for the user
    APPLY_LOAN = "APPLY_LOAN"
    CHECK_ELIGIBILITY = "CHECK_ELIGIBILITY"
    EXISTING_LOAN = "EXISTING_LOAN"
    AA_CONSENT_PENDING = "AA_CONSENT_PENDING"

    # Resolver-first loan + KYC journey states (see app.services.loan_journey).
    RESOLVING = "RESOLVING"
    AWAITING_OTP = "AWAITING_OTP"  # WhatsApp login OTP sent, awaiting the code
    AWAITING_CONSENT = "AWAITING_CONSENT"  # consent asked, awaiting YES/NO
    KYC_REQUIRED = "KYC_REQUIRED"
    KYC_PENDING = "KYC_PENDING"
    KYC_PAN = "KYC_PAN"  # Aadhaar done; awaiting the user's PAN
    KYC_COMPLETE = "KYC_COMPLETE"
    LOAN_SETUP = "LOAN_SETUP"
    OFFER_PRESENTED = "OFFER_PRESENTED"
    OFFER_ACCEPTED = "OFFER_ACCEPTED"
    ERROR = "ERROR"


class Session(BaseModel):
    """A single active conversation session for a user.

    Keyed externally by ``user_id`` (the user's phone number). Only one active
    session exists per user at a time.
    """

    user_id: str = Field(..., description="User phone number, e.g. 919876543210")
    session_id: str = Field(default_factory=_new_session_id)
    current_state: ConversationState = Field(default=ConversationState.MAIN_MENU)
    last_user_message: str | None = Field(default=None)
    last_assistant_message: str | None = Field(default=None)
    conversation_history: list[ConversationMessage] = Field(default_factory=list)
    # Collected, validated answers keyed by parameter name (loanAmount, purpose, …).
    answers: dict[str, Any] = Field(default_factory=dict)
    # The survey block currently being collected (None = not started / finished).
    current_block: str | None = Field(default=None)
    # Legacy free-text pending pointer (unused in the LLM survey flow).
    pending_question: str | None = Field(default=None)

    # --- KYC / loan journey state (resolved from backend truth) -----------
    # user-service identity, resolved once per session from the phone number.
    resolved_user_id: str | None = Field(default=None)
    # Passwordless WhatsApp login: 24h session token + its bound device id, set
    # after /whatsapp/login/verify. Sent as token+andid headers on gateway calls.
    wa_token: str | None = Field(default=None)
    wa_andid: str | None = Field(default=None)
    # KYC consent (recorded in the backend; these are the bot-side audit copy).
    kyc_consent_given: bool = Field(default=False)
    kyc_consent_at: datetime | None = Field(default=None)
    # PAN proof vendor type from create_kyc_request, needed by validate_pan.
    kyc_pan_vendor_type: str | None = Field(default=None)
    # Transient (per-turn) directive: when set by the journey, the next outbound
    # is published as this dedicated FYNO template ({notification_name, params})
    # instead of the free-text reply. Consumed + cleared by MessageService.
    pending_template: dict[str, Any] | None = Field(default=None)
    # The KYC request/sequence id from DigiLocker init; reused idempotently.
    kyc_sequence_id: str | None = Field(default=None)
    # Opaque token embedded in the DigiLocker return URL to correlate the
    # browser redirect back to this session (see GET /kyc/return).
    kyc_correlation_token: str | None = Field(default=None)
    # Last observed KYC status (e.g. "AUTHORIZED") — cached for logging/branching.
    kyc_status: str | None = Field(default=None)
    # Hosted DigiLocker URL last sent to the user (reused when re-prompting).
    kyc_link_url: str | None = Field(default=None)
    # The offer under consideration + its disbursement bounds.
    offer_id: str | None = Field(default=None)
    offer_min: int | None = Field(default=None)
    offer_max: int | None = Field(default=None)
    # loan_attempts caps loan-setup retries against a wedged/ineligible backend
    # (enforced in the journey); kyc_attempts is informational (the per-turn KYC
    # re-check is a single cheap status read).
    kyc_attempts: int = Field(default=0)
    loan_attempts: int = Field(default=0)

    # Auth minted from the user's phone number; used as cookies on the order
    # API call when the survey completes (None until minted). Distinct from the
    # WhatsApp-login wa_token/wa_andid above (different flow / backend).
    token: str | None = Field(default=None)
    andid: str | None = Field(default=None)
    user_id_external: str | None = Field(default=None, description="TrueBalance userId")
    # True once the order API accepted the loan order (result SUCCESS). The offer is
    # then evaluated asynchronously and delivered via the offers callback, so the
    # journey confirms receipt instead of running the in-chat (tc-lms) offer setup.
    order_placed: bool = Field(default=False)
    # LMS references. lms_client_id is the tc-lms internal client id — a str in
    # the loan-journey LMS client, an int in the AA/order flow; union keeps both
    # paths non-breaking (a given session only ever uses one).
    lms_client_id: int | str | None = Field(default=None)
    lms_loan_id: int | None = Field(default=None)
    aa_redirection_url: str | None = Field(default=None)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    def touch(self) -> None:
        """Mark the session as recently active."""

        self.updated_at = _utcnow()

    def is_expired(self, timeout_minutes: int, *, now: datetime | None = None) -> bool:
        """Return ``True`` if the session has been inactive past the timeout."""

        now = now or _utcnow()
        idle_seconds = (now - self.updated_at).total_seconds()
        return idle_seconds > timeout_minutes * 60
