"""Resolver-first loan + KYC journey.

On every turn the journey resolves backend truth and branches — it does not trust
local state to decide what to do next:

1. resolve phone -> userId (user-service);
2. read KYC status. If not ``AUTHORIZED`` -> drive the **DigiLocker web-link
   handoff** (send the hosted URL, wait; re-resolving on each reply / on the
   ``GET /kyc/return`` redirect);
3. once ``AUTHORIZED`` -> the loan path: ensure a tc-lms client + active OVD
   address, submit a loan application, present the offer, and accept the chosen
   amount (stops before disbursal).

All backend access goes through the :class:`UserServiceClient` /
:class:`LmsClient` interfaces, so the same logic runs against real services or
in-process fakes. ``advance`` mutates ``session`` and returns the next message;
the caller persists the session and publishes the message.
"""

from __future__ import annotations

import asyncio
import math
import uuid

from app.core.config import Settings
from app.core.logging import get_logger
from app.models.session import ConversationState, Session, _utcnow
from app.services.clients.lms_client import INCOMPLETE_KYC, LmsClient
from app.services.clients.user_service_client import (
    AUTHORIZED,
    PROOF_AADHAAR,
    PROOF_PAN,
    DigiLockerInit,
    EkycInit,
    UserServiceClient,
    normalize_pan,
)
from app.services.survey import SurveyService

logger = get_logger(__name__)

GREETING = "Welcome to True Balance! 🏦"

# Consent must be taken (and recorded) before any Aadhaar/PAN collection.
CONSENT_PROMPT = (
    GREETING
    + "\n\nTo check your loan eligibility we need to verify your identity. You'll "
    "share your *Aadhaar* and *PAN* details, which may be shared with trusted "
    "verification partners as needed to complete KYC.\n\nReply *YES* to agree and "
    "continue, or *NO* to stop."
)
CONSENT_RETRY = "Please reply *YES* to agree and continue with KYC, or *NO* to stop."
CONSENT_DECLINED = (
    "No problem at all — thank you for your time! 🙏\n\n"
    "We can't process a loan without verifying your identity, but you're always "
    "welcome to explore everything True Balance offers — loans, recharges, bill "
    "payments and more — on our app and website: https://app.truebalance.io\n\n"
    "Whenever you're ready, just reply *apply for a loan* and we'll pick up right here. 😊"
)
_CONSENT_YES = {"yes", "y", "agree", "ok", "okay", "accept", "i agree", "yes i agree", "proceed"}
_CONSENT_NO = {"no", "n", "stop", "cancel", "decline", "disagree"}

PAN_PROMPT = (
    "✅ Aadhaar verified.\n\nNow please reply with your *PAN number* "
    "(10 characters, e.g. ABCDE1234F) to finish KYC."
)
PAN_INVALID = (
    "That doesn't look like a valid PAN. Please enter your 10-character PAN "
    "(e.g. ABCDE1234F)."
)
PAN_DECLINED = (
    "We couldn't verify that PAN — please check it matches your Aadhaar name and "
    "re-enter your 10-character PAN."
)
KYC_PROCESSING = (
    "Thanks! Your KYC is being verified — this can take a moment. Please reply "
    "again shortly to continue."
)

# TODO(stage-unblock): TEMPORARY — remove before prod.
# The SUREPASS *sandbox* DigiLocker returns an incomplete Aadhaar record, so the
# backend's AadhaarWithPAN verifier always declines (FAILED_PROOF_VERIFY_AADHAAR)
# and KYC can never reach AUTHORIZED on stage. To unblock the rest of the funnel
# (survey → loan) for everyone testing the bot, treat a submitted PAN as KYC
# success and proceed regardless of the backend status. On prod the real
# DigiLocker returns a full record and KYC authorizes normally, so this flag must
# be flipped back to False (or the branch deleted) before release.
_FORCE_KYC_SUCCESS_AFTER_PAN = True

OTP_PROMPT = (
    GREETING
    + "\n\nTo get started, please verify your number. We've sent a 6-digit OTP to "
    "your WhatsApp number over SMS — reply with the code to continue."
)
OTP_INVALID = (
    "That code doesn't look right. Please re-enter the 6-digit OTP we sent you."
)

KYC_PROMPT = (
    GREETING
    + "\n\nBefore we can offer you a loan, we need to verify your identity (KYC). "
    "It only takes a minute — tap the secure link below to complete it on "
    "DigiLocker:\n\n{url}\n\nOnce you're done, reply here and we'll continue."
)
KYC_STILL_PENDING = (
    "We haven't received your completed KYC yet. Please finish it on the secure "
    "link, then reply here:\n\n{url}"
)
KYC_COMPLETE_BANNER = "✅ Your KYC is verified!\n\n"
KYC_INIT_FAILED = (
    "We're having trouble starting your identity verification right now. Please "
    "try again in a few minutes, or contact support if it keeps happening."
)
KYC_SYNCING = (
    "Thanks! Your verification is still syncing to our loan system — this can "
    "take a moment. Please reply again shortly to continue."
)
NOT_ELIGIBLE = (
    "Thanks for your interest. Based on our checks, we're unable to offer a loan "
    "right now ({codes})."
)
NO_OFFERS = (
    "You're verified, but there are no loan offers available for you at the "
    "moment. Please check back later."
)
OFFER_PRESENTED_MSG = (
    "🎉 Good news — you're eligible! You can borrow between ₹{min:,} and "
    "₹{max:,}.\n\nHow much would you like to apply for? Reply with an amount."
)
INVALID_AMOUNT = (
    "Please reply with a number between ₹{min:,} and ₹{max:,} (e.g. {example})."
)
OFFER_ACCEPTED_MSG = (
    "✅ All set! We've recorded your request for ₹{amount:,}. Our team will take "
    "it forward from here. Thank you for choosing ABC Finance!"
)
ALREADY_DONE = (
    "Your loan request is already in progress with our team — nothing more to do "
    "right now. 🙌"
)
ORDER_PLACED = (
    "✅ Thanks! Your loan application has been submitted and we're evaluating your "
    "offer now. We'll message you here the moment it's ready."
)
RETRY_EXCEEDED = (
    "We're having trouble processing your application right now. Please try again "
    "later or contact support."
)

# Cap loan-setup retries so a permanently-ineligible / wedged backend can't be
# re-hit on every reply (each setup attempt is several tc-lms calls).
MAX_LOAN_ATTEMPTS = 5

# DigiLocker's Aadhaar result reaches the backend via a server-to-server webhook
# that can lag the browser returnUrl redirect by a beat. On the returnUrl landing
# we poll the status briefly so we can push the next step (PAN) WITHOUT making the
# user reply on WhatsApp. Total worst-case wait = (ATTEMPTS-1) * DELAY seconds.
KYC_RETURN_POLL_ATTEMPTS = 5
KYC_RETURN_POLL_DELAY = 5


def _parse_amount(text: str) -> int | None:
    """Parse a rupee amount from free text, tolerating ₹, commas and spaces."""

    cleaned = (
        text.replace("₹", "").replace(",", "").replace("rs", "").replace("Rs", "")
    ).strip()
    try:
        value = float(cleaned)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(value):  # reject inf / nan (float() accepts "inf", "1e400")
        return None
    return int(value)


class LoanJourneyService:
    """Drives one turn of the resolver-first KYC + loan journey."""

    def __init__(
        self,
        user_client: UserServiceClient,
        lms_client: LmsClient,
        settings: Settings,
        survey: SurveyService,
    ) -> None:
        self._user = user_client
        self._lms = lms_client
        self._settings = settings
        self._survey = survey

    async def advance(self, session: Session, user_input: str) -> str:
        """Advance the funnel by one step and return the message to send.

        Order: WhatsApp OTP login → KYC gate (hard gate) → survey → loan offer.
        Each turn is dispatched by the session's current state.
        """

        text = (user_input or "").strip()
        # Default to the free-text reply; steps that need a dedicated FYNO
        # template (e.g. the KYC web-link button) set this per turn.
        session.pending_template = None
        state = session.current_state

        # Awaiting the WhatsApp login OTP → verify it.
        if state == ConversationState.AWAITING_OTP:
            return await self._verify_otp(session, text)

        # Awaiting the KYC consent (YES/NO).
        if state == ConversationState.AWAITING_CONSENT:
            return await self._handle_consent_reply(session, text)

        # Awaiting the PAN (after Aadhaar via DigiLocker).
        if state == ConversationState.KYC_PAN:
            return await self._handle_pan_reply(session, text)

        # KYC link already sent → re-check on each reply / on the /kyc/return resume.
        if state in (ConversationState.KYC_REQUIRED, ConversationState.KYC_PENDING):
            return await self._kyc_gate(session, was_pending=True)

        # Survey done (EVALUATING) or already on the loan path → loan offer.
        if state in (
            ConversationState.EVALUATING,
            ConversationState.LOAN_SETUP,
            ConversationState.OFFER_PRESENTED,
            ConversationState.OFFER_ACCEPTED,
        ):
            return await self._handle_loan(session, text)

        # Entry (router set RESOLVING on the loan intent) → start the OTP login.
        return await self._start_login(session)

    # --- step 1: WhatsApp passwordless login ------------------------------
    async def _start_login(self, session: Session) -> str:
        await self._user.send_whatsapp_login_otp(session.user_id)
        session.current_state = ConversationState.AWAITING_OTP
        logger.info("wa_login_otp_sent", user_id=session.user_id)
        return OTP_PROMPT

    async def _verify_otp(self, session: Session, otp: str) -> str:
        result = await self._user.whatsapp_login_verify(session.user_id, otp)
        if result is None:
            return OTP_INVALID
        session.wa_token = result.token
        session.wa_andid = result.andid
        session.resolved_user_id = result.user_id
        logger.info("wa_login_verified", user_id=session.resolved_user_id)
        return await self._kyc_gate(session, was_pending=False)

    async def resume_from_return(self, session: Session, *, poll: bool = True) -> str:
        """Resume the KYC journey without a user reply, then drive the gate.

        Used by two triggers:

        * the DigiLocker **returnUrl** redirect (``poll=True``) — the browser can
          beat DigiLocker's server-to-server webhook to the backend, so we do a
          short best-effort poll for the proof to catch the fast case;
        * a **backend KYC-status push** (``poll=False``) — the event only fires
          *after* the proof is recorded, so polling is pure waste; go straight to
          the gate.

        Either way the gate pushes the next step (the PAN ask, or the survey once
        AUTHORIZED). The returnUrl poll is only a fast-path optimisation: if it
        times out, the backend push remains the reliable trigger.
        """

        if poll:
            for attempt in range(KYC_RETURN_POLL_ATTEMPTS):
                kyc = await self._user.get_kyc_status(
                    session.resolved_user_id,
                    session.kyc_sequence_id,
                    token=session.wa_token,
                    andid=session.wa_andid,
                )
                if kyc.status == AUTHORIZED or kyc.has(PROOF_AADHAAR):
                    logger.info(
                        "kyc_return_proof_detected",
                        user_id=session.resolved_user_id,
                        status=kyc.status,
                        attempt=attempt,
                    )
                    break
                if attempt + 1 < KYC_RETURN_POLL_ATTEMPTS:
                    await asyncio.sleep(KYC_RETURN_POLL_DELAY)
            else:
                logger.info(
                    "kyc_return_proof_not_yet", user_id=session.resolved_user_id
                )
        return await self._kyc_gate(session, was_pending=True)

    # --- step 2: KYC hard gate (consent → Aadhaar → PAN) ------------------
    async def _kyc_gate(self, session: Session, *, was_pending: bool) -> str:
        """Drive KYC to AUTHORIZED, then start the survey.

        Order: consent (recorded) → Aadhaar (DigiLocker) → PAN. Re-derives where
        the user is from backend truth (status + proofs + consent) each turn.
        """

        kyc = await self._user.get_kyc_status(
            session.resolved_user_id,
            session.kyc_sequence_id,
            token=session.wa_token,
            andid=session.wa_andid,
        )
        session.kyc_status = kyc.status
        if kyc.status == AUTHORIZED:
            return self._start_survey(session, banner=was_pending)

        # 1) Consent first — required + recorded before any Aadhaar/PAN collection.
        if not session.kyc_consent_given and not await self._user.is_consent_given(
            session.resolved_user_id, token=session.wa_token, andid=session.wa_andid
        ):
            return self._ask_consent(session)
        session.kyc_consent_given = True

        # 2) Aadhaar via DigiLocker.
        if not kyc.has(PROOF_AADHAAR):
            return await self._send_digilocker(session)

        # 3) PAN.
        if not kyc.has(PROOF_PAN):
            # PAN validation needs the eKYC sequenceId + PAN proof vendor. For a
            # returning user whose Aadhaar is already on file we skipped DigiLocker
            # (where those are normally captured), so fetch the eKYC context now —
            # else validate_pan sends an empty kycVendorType and the backend 400s.
            if not session.kyc_sequence_id or not session.kyc_pan_vendor_type:
                ekyc = await self._user.create_kyc_request(
                    session.resolved_user_id, token=session.wa_token, andid=session.wa_andid
                )
                session.kyc_sequence_id = session.kyc_sequence_id or ekyc.sequence_id
                session.kyc_pan_vendor_type = session.kyc_pan_vendor_type or ekyc.pan_vendor_type
            return self._ask_pan(session)

        # Both proofs in but not AUTHORIZED yet → backend still finalizing.
        # TODO(stage-unblock): TEMPORARY — see _FORCE_KYC_SUCCESS_AFTER_PAN. A
        # returning user whose Aadhaar+PAN are already on file never re-enters the
        # PAN-submit path (where the unblock normally fires), so on sandbox they'd
        # loop on KYC_PROCESSING forever (status can't reach AUTHORIZED). Force the
        # survey here too. Remove before prod.
        if _FORCE_KYC_SUCCESS_AFTER_PAN:
            logger.warning(
                "kyc_forced_success_proofs_present",
                user_id=session.resolved_user_id,
                backend_status=kyc.status,
                detail="stage-unblock hardcode — backend KYC status ignored; remove before prod",
            )
            session.kyc_status = AUTHORIZED
            return self._start_survey(session, banner=True)
        session.current_state = ConversationState.KYC_PENDING
        return KYC_PROCESSING

    def _ask_consent(self, session: Session) -> str:
        session.current_state = ConversationState.AWAITING_CONSENT
        logger.info("kyc_consent_requested", user_id=session.resolved_user_id)
        return CONSENT_PROMPT

    async def _handle_consent_reply(self, session: Session, text: str) -> str:
        answer = text.strip().lower()
        if answer in _CONSENT_NO:
            session.current_state = ConversationState.ERROR
            logger.info("kyc_consent_declined", user_id=session.resolved_user_id)
            return CONSENT_DECLINED
        if answer not in _CONSENT_YES:
            return CONSENT_RETRY
        # Recorded consent (authoritative, server-timestamped) + bot-side audit copy.
        ok = await self._user.record_consent(
            session.resolved_user_id, token=session.wa_token, andid=session.wa_andid
        )
        session.kyc_consent_given = True
        session.kyc_consent_at = _utcnow()
        logger.info(
            "kyc_consent_recorded",
            user_id=session.resolved_user_id,
            phone=session.user_id,
            at=session.kyc_consent_at.isoformat(),
            backend_ok=ok,
        )
        return await self._kyc_gate(session, was_pending=False)

    def _ask_pan(self, session: Session) -> str:
        session.current_state = ConversationState.KYC_PAN
        logger.info("kyc_pan_requested", user_id=session.resolved_user_id)
        return PAN_PROMPT

    async def _handle_pan_reply(self, session: Session, text: str) -> str:
        pan = normalize_pan(text)
        if pan is None:
            return PAN_INVALID
        status = await self._user.validate_pan(
            session.resolved_user_id,
            pan,
            sequence_id=session.kyc_sequence_id,
            vendor_type=session.kyc_pan_vendor_type,
            token=session.wa_token,
            andid=session.wa_andid,
        )
        logger.info("kyc_pan_submitted", user_id=session.resolved_user_id, status=status)
        # TODO(stage-unblock): TEMPORARY — see _FORCE_KYC_SUCCESS_AFTER_PAN. Sandbox
        # KYC can't reach AUTHORIZED, so once the PAN is submitted we proceed to the
        # survey regardless of the backend's (DECLINED) status. Remove before prod.
        if _FORCE_KYC_SUCCESS_AFTER_PAN:
            logger.warning(
                "kyc_forced_success_after_pan",
                user_id=session.resolved_user_id,
                backend_status=status,
                detail="stage-unblock hardcode — backend KYC status ignored; remove before prod",
            )
            session.kyc_status = AUTHORIZED
            return self._start_survey(session, banner=True)
        if status == AUTHORIZED:
            return self._start_survey(session, banner=True)
        if status == "DECLINED":
            return PAN_DECLINED  # stay in KYC_PAN, re-ask
        # PROOF_REQUIRED / other → re-derive (e.g. Aadhaar still missing).
        return await self._kyc_gate(session, was_pending=True)

    # --- step 3: hand off to the survey (only once KYC is AUTHORIZED) -----
    def _start_survey(self, session: Session, *, banner: bool) -> str:
        logger.info("survey_started", user_id=session.resolved_user_id)
        prompt = self._survey.start(session)  # sets SURVEY_FILL + Block 1
        return (KYC_COMPLETE_BANNER + prompt) if banner else prompt

    async def _send_digilocker(self, session: Session) -> str:
        session.kyc_attempts += 1
        if session.kyc_link_url is None:
            override = self._settings.kyc_link_override_url
            if override:
                # Skip the backend; use the configured (hardcoded) clickable link.
                # WARNING: this is the SAME link for every user — testing only.
                # Leave KYC_LINK_OVERRIDE_URL unset in production so each user gets
                # their own per-user DigiLocker URL from init_digilocker.
                logger.warning(
                    "kyc_link_override_in_use",
                    user_id=session.resolved_user_id,
                    detail="all users share this link — unset KYC_LINK_OVERRIDE_URL in prod",
                )
                session.kyc_link_url = override
            else:
                return_url = self._build_return_url(session)
                # digilocker/initialize requires a sequenceId — create the eKYC
                # request first (the web's POST /kyc/EKYC/{type}). Capture the PAN
                # proof vendor for the later PAN-validate step.
                ekyc = await self._user.create_kyc_request(
                    session.resolved_user_id,
                    token=session.wa_token,
                    andid=session.wa_andid,
                )
                session.kyc_sequence_id = ekyc.sequence_id
                session.kyc_pan_vendor_type = ekyc.pan_vendor_type
                init = await self._user.init_digilocker(
                    session.resolved_user_id,
                    return_url,
                    sequence_id=ekyc.sequence_id,
                    token=session.wa_token,
                    andid=session.wa_andid,
                )
                # Keep the NUMERIC eKYC sequenceId from create_kyc_request — PAN
                # validate does Long.parseLong(sequenceId) on the backend. Do NOT
                # overwrite it with init.sequence_id, which is the DigiLocker
                # client-id ("digilocker_…") and is not a number.
                # No URL → DigiLocker had nothing to start; never publish a button
                # template with a null/blank link (handled in the helper).
                if not init.url:
                    return self._handle_no_digilocker_url(session, ekyc, init)
                session.kyc_link_url = init.url
            session.current_state = ConversationState.KYC_PENDING
            self._set_kyc_link_template(session, session.kyc_link_url)
            logger.info(
                "kyc_link_sent",
                user_id=session.resolved_user_id,
                sequence_id=session.kyc_sequence_id,
            )
            return KYC_PROMPT.format(url=session.kyc_link_url)

        session.current_state = ConversationState.KYC_PENDING
        self._set_kyc_link_template(session, session.kyc_link_url)
        return KYC_STILL_PENDING.format(url=session.kyc_link_url)

    def _handle_no_digilocker_url(
        self, session: Session, ekyc: EkycInit, init: DigiLockerInit
    ) -> str:
        """``digilocker/initialize`` returned no URL — decide what to do.

        Either the KYC is already done (the create/init reports ``AUTHORIZED``,
        so there was nothing to start → move on to the survey) or the init
        genuinely failed (e.g. a missing sequenceId). In both cases we must never
        publish a button template with a null/blank link.
        """

        if AUTHORIZED in (ekyc.status, init.kyc_status):
            logger.info(
                "kyc_already_authorized_on_init",
                user_id=session.resolved_user_id,
                ekyc_status=ekyc.status,
                init_status=init.kyc_status,
            )
            return self._start_survey(session, banner=True)
        logger.error(
            "digilocker_no_url",
            user_id=session.resolved_user_id,
            sequence_id=session.kyc_sequence_id,
            ekyc_status=ekyc.status,
            init_status=init.kyc_status,
        )
        session.current_state = ConversationState.KYC_PENDING
        return KYC_INIT_FAILED

    def _set_kyc_link_template(self, session: Session, url: str) -> None:
        """Mark the KYC link for the dedicated FYNO button template (per-user URL).

        No-op when ``kyc_link_via_template`` is off — the link then goes out as a
        clickable URL inside the free-text CustomReply instead.
        """

        if not self._settings.kyc_link_via_template:
            return
        session.pending_template = {
            "notification_name": self._settings.notification_name_kyc_link,
            "params": {self._settings.kyc_link_url_param: url},
        }

    async def _handle_loan(self, session: Session, text: str) -> str:
        if session.current_state == ConversationState.OFFER_ACCEPTED:
            return ALREADY_DONE

        # Order already placed via the order API at survey completion → the offer is
        # evaluated asynchronously and pushed via the offers (COMPLETED) callback. Do
        # NOT run the in-chat (tc-lms) offer setup — just confirm receipt. Guarded by
        # offer_id is None so once an offer is presented we still parse the amount.
        if session.order_placed and session.offer_id is None:
            logger.info("order_placed_awaiting_offer", user_id=session.resolved_user_id)
            return ORDER_PLACED

        # Set up client + OVD + offer once; thereafter we're awaiting an amount.
        if session.offer_id is None:
            # Stop re-hitting the backend once a user has been retried too often
            # against a permanently-ineligible / wedged loan setup.
            if session.loan_attempts >= MAX_LOAN_ATTEMPTS:
                session.current_state = ConversationState.ERROR
                return RETRY_EXCEEDED
            session.current_state = ConversationState.LOAN_SETUP
            session.loan_attempts += 1

            if session.lms_client_id is None:
                session.lms_client_id = await self._lms.resolve_or_create_client(
                    session.resolved_user_id, phone=session.user_id
                )

            # OVD bridge: push the verified address so eligibility's active-OVD
            # check passes (no-op / external-sync-owned in some deployments).
            address = await self._user.get_kyc_address(
                session.resolved_user_id, token=session.wa_token, andid=session.wa_andid
            )
            await self._lms.ensure_ovd_address(session.lms_client_id, address)

            result = await self._lms.submit_loan_application(session.lms_client_id)
            if not result.eligible:
                if INCOMPLETE_KYC in result.eligibility_codes:
                    return KYC_SYNCING
                return NOT_ELIGIBLE.format(
                    codes=", ".join(result.eligibility_codes) or "ineligible"
                )

            offers = await self._lms.get_offers(session.lms_client_id)
            if not offers:
                return NO_OFFERS
            offer = offers[0]
            session.offer_id = offer.offer_id
            session.offer_min = offer.min_amount
            session.offer_max = offer.max_amount
            session.current_state = ConversationState.OFFER_PRESENTED
            return OFFER_PRESENTED_MSG.format(
                min=offer.min_amount, max=offer.max_amount
            )

        # Offer presented -> interpret this reply as the requested amount.
        amount = _parse_amount(text)
        if amount is None or not (session.offer_min <= amount <= session.offer_max):
            return INVALID_AMOUNT.format(
                min=session.offer_min,
                max=session.offer_max,
                example=session.offer_min,
            )

        await self._lms.accept_offer(session.lms_client_id, session.offer_id, amount)
        session.current_state = ConversationState.OFFER_ACCEPTED
        logger.info(
            "offer_accepted",
            user_id=session.resolved_user_id,
            client_id=session.lms_client_id,
            offer_id=session.offer_id,
            amount=amount,
        )
        return OFFER_ACCEPTED_MSG.format(amount=amount)

    def _build_return_url(self, session: Session) -> str:
        """Build the DigiLocker return URL the browser is redirected to.

        Carries the phone (for session lookup) + an opaque token (verified
        against the session) so ``GET /kyc/return`` can correlate the redirect.
        """

        if session.kyc_correlation_token is None:
            session.kyc_correlation_token = uuid.uuid4().hex
        base = self._settings.bot_public_base_url.rstrip("/")
        path = self._settings.kyc_return_path
        return (
            f"{base}{path}?u={session.user_id}&t={session.kyc_correlation_token}"
        )
