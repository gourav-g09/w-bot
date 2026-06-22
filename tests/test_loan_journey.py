"""Tests for the funnel: OTP login → KYC gate (hard) → survey → loan offer.

Driven by fake backends. The journey now starts with the WhatsApp OTP login;
the survey only begins once KYC is AUTHORIZED, and the loan offer is reached
after the survey completes (state EVALUATING).
"""

from __future__ import annotations

from app.core.config import Settings
from app.models.session import ConversationState, Session
from app.services.clients.lms_client import FakeLmsClient
from app.services.clients.user_service_client import (
    AUTHORIZED,
    DigiLockerInit,
    EkycInit,
    FakeUserServiceClient,
)
from app.services.extractor import FakeExtractor
from app.services.survey import SurveyService
from app.services.loan_journey import (
    KYC_COMPLETE_BANNER,
    KYC_INIT_FAILED,
    MAX_LOAN_ATTEMPTS,
    ORDER_PLACED,
    OTP_INVALID,
    RETRY_EXCEEDED,
    LoanJourneyService,
)


def _settings() -> Settings:
    return Settings(_env_file=None, bot_public_base_url="https://bot.test")


def _session() -> Session:
    return Session(user_id="919876543210")


def _journey(
    user: FakeUserServiceClient | None = None,
    lms: FakeLmsClient | None = None,
) -> LoanJourneyService:
    return LoanJourneyService(
        user or FakeUserServiceClient(),
        lms or FakeLmsClient(),
        _settings(),
        SurveyService(FakeExtractor({})),
    )


async def _login(journey: LoanJourneyService, session: Session, otp: str = "123456") -> str:
    """Drive the OTP login: entry → OTP sent → verify → returns the KYC-gate step."""
    await journey.advance(session, "")  # entry → send OTP, AWAITING_OTP
    return await journey.advance(session, otp)  # verify → KYC gate


def _post_survey_session() -> Session:
    """A session already past OTP login + KYC + survey, at the loan hand-off."""
    session = Session(user_id="919876543210", current_state=ConversationState.EVALUATING)
    session.wa_token = "TKN"
    session.wa_andid = "WA_device01"
    session.resolved_user_id = "U919876543210"
    session.kyc_status = "AUTHORIZED"
    return session


# --- login -------------------------------------------------------------------

async def test_entry_sends_login_otp() -> None:
    user = FakeUserServiceClient()
    journey = _journey(user)
    session = _session()

    msg = await journey.advance(session, "")

    assert session.current_state == ConversationState.AWAITING_OTP
    assert user.otp_requests == ["919876543210"]
    assert "otp" in msg.lower()


async def test_invalid_otp_is_reprompted() -> None:
    class _BadOtp(FakeUserServiceClient):
        async def whatsapp_login_verify(self, phone: str, otp: str):
            return None

    journey = _journey(_BadOtp())
    session = _session()

    await journey.advance(session, "")  # OTP sent
    msg = await journey.advance(session, "000000")  # verify fails

    assert msg == OTP_INVALID
    assert session.current_state == ConversationState.AWAITING_OTP


# --- KYC hard gate -----------------------------------------------------------

async def test_login_then_asks_consent_before_kyc() -> None:
    user = FakeUserServiceClient()  # not authorized
    journey = _journey(user)
    session = _session()

    msg = await _login(journey, session)  # OTP verified → consent gate first

    assert session.current_state == ConversationState.AWAITING_CONSENT
    assert "aadhaar" in msg.lower() and "pan" in msg.lower()
    assert user.digilocker_calls == []  # no KYC started before consent


async def test_consent_declined_stops() -> None:
    user = FakeUserServiceClient()
    journey = _journey(user)
    session = _session()

    await _login(journey, session)
    msg = await journey.advance(session, "no")

    assert session.current_state == ConversationState.ERROR
    assert user.consent_calls == []  # consent NOT recorded
    assert "truebalance.io" in msg.lower()  # politely points to the web journey


async def test_consent_then_digilocker_link() -> None:
    user = FakeUserServiceClient()  # not authorized
    journey = _journey(user)
    session = _session()

    await _login(journey, session)  # → consent prompt
    msg = await journey.advance(session, "yes")  # consent recorded → DigiLocker link

    assert user.consent_calls == ["U919876543210"]  # recorded in backend
    assert session.kyc_consent_given and session.kyc_consent_at is not None
    assert "verify your identity" in msg.lower()
    assert "https://kyc.example.test/digilocker/" in msg
    assert session.current_state == ConversationState.KYC_PENDING
    _user_id, return_url = user.digilocker_calls[0]
    assert "u=919876543210" in return_url and session.kyc_correlation_token in return_url
    # The NUMERIC eKYC sequenceId must be retained for PAN validate — NOT the
    # DigiLocker client-id ("digilocker_…"), which the backend can't parse to Long.
    assert session.kyc_sequence_id == "SEQ-U919876543210"
    assert "digilocker_" not in (session.kyc_sequence_id or "")


async def test_digilocker_no_url_already_authorized_starts_survey() -> None:
    # eKYC create reports AUTHORIZED and DigiLocker returns no URL (nothing to
    # start). We must NOT send a null-link template — route straight to the survey.
    class _AuthorizedNoUrl(FakeUserServiceClient):
        async def create_kyc_request(self, user_id, *, token=None, andid=None):
            return EkycInit(sequence_id=None, pan_vendor_type=None, status=AUTHORIZED)

        async def init_digilocker(self, user_id, return_url, *, sequence_id=None, token=None, andid=None):
            return DigiLockerInit(url=None, sequence_id=None, kyc_status="FAILED")

    journey = _journey(_AuthorizedNoUrl())
    session = _session()

    await _login(journey, session)               # → consent prompt
    msg = await journey.advance(session, "yes")   # consent → init (no url, AUTHORIZED) → survey

    assert msg.startswith(KYC_COMPLETE_BANNER)
    assert session.current_state == ConversationState.SURVEY_FILL
    assert session.pending_template is None       # crucially: no broken KYC button
    assert session.kyc_link_url is None


async def test_digilocker_no_url_failure_sends_no_template() -> None:
    # DigiLocker init fails (no URL, not authorized): send a real error message,
    # never a button template with a null/blank link.
    class _FailedNoUrl(FakeUserServiceClient):
        async def init_digilocker(self, user_id, return_url, *, sequence_id=None, token=None, andid=None):
            return DigiLockerInit(url=None, sequence_id=None, kyc_status="FAILED")

    journey = _journey(_FailedNoUrl())
    session = _session()

    await _login(journey, session)               # → consent prompt
    msg = await journey.advance(session, "yes")   # consent → init fails → error message

    assert msg == KYC_INIT_FAILED
    assert session.current_state == ConversationState.KYC_PENDING
    assert session.pending_template is None       # no null-url template published
    assert session.kyc_link_url is None


async def test_kyc_pending_reprompts_without_reinitiating() -> None:
    user = FakeUserServiceClient()
    journey = _journey(user)
    session = _session()

    await _login(journey, session)
    await journey.advance(session, "yes")  # consent → sends link
    msg = await journey.advance(session, "done?")  # Aadhaar still not done

    assert "haven't received your completed KYC" in msg
    assert len(user.digilocker_calls) == 1  # did NOT re-initiate
    assert session.current_state == ConversationState.KYC_PENDING


async def test_aadhaar_done_then_pan_then_survey() -> None:
    user = FakeUserServiceClient()
    journey = _journey(user)
    session = _session()

    await _login(journey, session)
    await journey.advance(session, "yes")  # consent → DigiLocker link
    user.mark_aadhaar_done("U919876543210")  # user finishes DigiLocker (Aadhaar)

    msg = await journey.advance(session, "done")  # → asks for PAN
    assert session.current_state == ConversationState.KYC_PAN
    assert "pan" in msg.lower()

    bad = await journey.advance(session, "not-a-pan")  # invalid PAN → re-ask
    assert session.current_state == ConversationState.KYC_PAN
    assert "valid pan" in bad.lower()

    msg = await journey.advance(session, "ABCDE1234F")  # valid → AUTHORIZED → survey
    assert msg.startswith(KYC_COMPLETE_BANNER)
    assert session.current_state == ConversationState.SURVEY_FILL
    assert session.current_block == "block1"


async def test_pan_forces_kyc_success_even_when_backend_declines() -> None:
    # TODO(stage-unblock): paired with _FORCE_KYC_SUCCESS_AFTER_PAN. The SUREPASS
    # sandbox DigiLocker returns an incomplete Aadhaar record, so the backend
    # declines KYC and never reaches AUTHORIZED. The bot must still advance past
    # the gate once a valid PAN is submitted. Delete this test when the flag goes.
    class _AlwaysDeclines(FakeUserServiceClient):
        async def validate_pan(self, user_id, pan, *, sequence_id, vendor_type, token=None, andid=None):
            return "DECLINED"  # mirrors sandbox FAILED_PROOF_VERIFY_AADHAAR

        async def get_kyc_status(self, user_id, sequence_id=None, *, token=None, andid=None):
            from app.services.clients.user_service_client import KycStatus, PROOF_AADHAAR
            # Aadhaar submitted, but backend keeps it PROOF_REQUIRED (never AUTHORIZED).
            return KycStatus(status="PROOF_REQUIRED", proof_types=frozenset({PROOF_AADHAAR}))

    user = _AlwaysDeclines()
    journey = _journey(user)
    session = _session()

    await _login(journey, session)
    await journey.advance(session, "yes")        # consent → DigiLocker link
    user.mark_aadhaar_done("U919876543210")      # Aadhaar done
    await journey.advance(session, "done")       # → asks for PAN (KYC_PAN)
    assert session.current_state == ConversationState.KYC_PAN

    # Invalid format is still rejected even with the unblock flag on.
    bad = await journey.advance(session, "nope")
    assert session.current_state == ConversationState.KYC_PAN
    assert "valid pan" in bad.lower()

    # Valid PAN → forced success → survey, despite the backend DECLINE.
    msg = await journey.advance(session, "ABCDE1234F")
    assert msg.startswith(KYC_COMPLETE_BANNER)
    assert session.current_state == ConversationState.SURVEY_FILL
    assert session.kyc_status == AUTHORIZED


async def test_returning_user_with_both_proofs_forced_past_gate() -> None:
    # TODO(stage-unblock): paired with _FORCE_KYC_SUCCESS_AFTER_PAN. A returning
    # user whose Aadhaar+PAN are already on file never re-enters the PAN-submit
    # path, so on sandbox the gate would loop on KYC_PROCESSING (status can't reach
    # AUTHORIZED). The unblock must force the survey from the gate too. Delete with
    # the flag.
    class _BothProofsNeverAuthorized(FakeUserServiceClient):
        async def get_kyc_status(self, user_id, sequence_id=None, *, token=None, andid=None):
            from app.services.clients.user_service_client import (
                KycStatus,
                PROOF_AADHAAR,
                PROOF_PAN,
            )
            # Both proofs submitted in a prior session, but backend stays DECLINED.
            return KycStatus(
                status="DECLINED", proof_types=frozenset({PROOF_AADHAAR, PROOF_PAN})
            )

    user = _BothProofsNeverAuthorized()
    journey = _journey(user)
    session = _session()

    await _login(journey, session)
    msg = await journey.advance(session, "yes")  # consent → gate → both proofs in

    assert msg.startswith(KYC_COMPLETE_BANNER)
    assert session.current_state == ConversationState.SURVEY_FILL
    assert session.kyc_status == AUTHORIZED


async def test_kyc_completion_starts_survey() -> None:
    user = FakeUserServiceClient()
    journey = _journey(user)
    session = _session()

    await _login(journey, session)
    await journey.advance(session, "yes")  # consent → link (KYC_PENDING)
    user.mark_authorized("U919876543210")  # full KYC done (both proofs)
    msg = await journey.advance(session, "")  # re-check → AUTHORIZED → survey

    assert msg.startswith(KYC_COMPLETE_BANNER)  # crossed over from pending
    assert session.current_state == ConversationState.SURVEY_FILL
    assert session.current_block == "block1"


async def test_verified_user_goes_straight_to_survey() -> None:
    user = FakeUserServiceClient(authorized={"U919876543210"})
    journey = _journey(user)
    session = _session()

    msg = await _login(journey, session)

    assert not msg.startswith(KYC_COMPLETE_BANNER)  # was never pending
    assert session.current_state == ConversationState.SURVEY_FILL
    assert session.current_block == "block1"


# --- loan offer (post-survey: state EVALUATING) ------------------------------

async def test_full_loan_acceptance() -> None:
    lms = FakeLmsClient()
    journey = _journey(FakeUserServiceClient(authorized={"U919876543210"}), lms)
    session = _post_survey_session()

    await journey.advance(session, "")  # EVALUATING → offer presented
    msg = await journey.advance(session, "₹50,000")  # accept

    assert session.current_state == ConversationState.OFFER_ACCEPTED
    assert "50,000" in msg
    assert lms.accepted == [("CU919876543210", "OFFER-1", 50000)]


async def test_placed_order_confirms_and_skips_lms() -> None:
    # When the order API already accepted the order (order_placed), the offer is
    # delivered asynchronously via the offers callback — _handle_loan must confirm
    # receipt and NOT touch tc-lms (which may be unreachable).
    class _BoomLms(FakeLmsClient):
        async def resolve_or_create_client(self, user_id, *, phone=None):
            raise AssertionError("LMS must not be called once the order is placed")

    journey = _journey(FakeUserServiceClient(authorized={"U919876543210"}), _BoomLms())
    session = _post_survey_session()
    session.order_placed = True

    msg = await journey.advance(session, "")

    assert msg == ORDER_PLACED
    assert session.offer_id is None
    assert session.current_state == ConversationState.EVALUATING


async def test_offer_presented_after_survey() -> None:
    journey = _journey(FakeUserServiceClient(authorized={"U919876543210"}))
    session = _post_survey_session()

    msg = await journey.advance(session, "")

    assert "eligible" in msg.lower()
    assert session.current_state == ConversationState.OFFER_PRESENTED
    assert session.offer_min == 10000 and session.offer_max == 100000


async def test_amount_out_of_range_is_rejected() -> None:
    journey = _journey(FakeUserServiceClient(authorized={"U919876543210"}))
    session = _post_survey_session()

    await journey.advance(session, "")  # offer 10k-100k
    msg = await journey.advance(session, "5000000")  # too high

    assert "between" in msg.lower()
    assert session.current_state == ConversationState.OFFER_PRESENTED  # stays


async def test_incomplete_kyc_surfaces_syncing_message() -> None:
    lms = FakeLmsClient(eligibility_codes=["INCOMPLETE_KYC"])
    journey = _journey(FakeUserServiceClient(authorized={"U919876543210"}), lms)
    session = _post_survey_session()

    msg = await journey.advance(session, "")

    assert "syncing" in msg.lower()
    assert session.offer_id is None  # no offer yet


async def test_non_finite_amount_does_not_crash() -> None:
    journey = _journey(FakeUserServiceClient(authorized={"U919876543210"}))
    session = _post_survey_session()

    await journey.advance(session, "")  # offer presented
    msg = await journey.advance(session, "inf")  # float('inf') must not raise

    assert "between" in msg.lower()
    assert session.current_state == ConversationState.OFFER_PRESENTED


async def test_loan_setup_retries_are_capped() -> None:
    lms = FakeLmsClient(eligibility_codes=["INCOMPLETE_KYC"])  # never eligible
    journey = _journey(FakeUserServiceClient(authorized={"U919876543210"}), lms)
    session = _post_survey_session()

    msg = ""
    for _ in range(MAX_LOAN_ATTEMPTS + 1):
        msg = await journey.advance(session, "loan")

    assert msg == RETRY_EXCEEDED
    assert session.current_state == ConversationState.ERROR


async def test_already_accepted_is_idempotent() -> None:
    journey = _journey(FakeUserServiceClient(authorized={"U919876543210"}))
    session = _post_survey_session()

    await journey.advance(session, "")  # offer presented
    await journey.advance(session, "50000")  # accepted
    msg = await journey.advance(session, "hi again")

    assert "already in progress" in msg.lower()
