"""Tests for the LLM-parsed survey (validation + fallback + advance)."""

from __future__ import annotations

from app.models.session import Session
from app.services.extractor import FakeExtractor
from app.services.survey import PROCESSING_MESSAGE, SurveyService


def _session() -> Session:
    return Session(user_id="919876543210")


async def test_first_message_starts_block1() -> None:
    survey = SurveyService(FakeExtractor())
    session = _session()

    msg = await survey.handle(session, "hi")

    assert session.current_block == "block1"
    assert "loan eligibility" in msg.lower()  # Block 1 prompt
    assert session.answers == {}               # kickoff not parsed


async def test_valid_answer_advances_to_next_block() -> None:
    # LLM extracts both block1 params from the free-text answer.
    survey = SurveyService(
        FakeExtractor({"block1": {"loanAmount": 50000, "purpose": "FOR_MEDICAL"}})
    )
    session = _session()
    await survey.handle(session, "hi")                       # -> Block 1 prompt

    msg = await survey.handle(session, "I need 50k for a medical emergency")

    assert session.answers["loanAmount"] == 50000
    assert session.answers["purpose"] == "FOR_MEDICAL"
    assert session.current_block == "block2"                 # advanced
    assert "work" in msg.lower()                             # straight into Block 2, no echo
    assert "Got it" not in msg                               # no technical confirmation


async def test_missing_required_param_triggers_fallback() -> None:
    # Amount extracted, purpose missing -> re-ask purpose's fallback.
    survey = SurveyService(
        FakeExtractor({"block1": {"loanAmount": 50000, "purpose": None}})
    )
    session = _session()
    await survey.handle(session, "hi")

    msg = await survey.handle(session, "I need 50k")

    assert session.answers == {"loanAmount": 50000}
    assert session.current_block == "block1"                 # stays on block1
    assert "loan for" in msg.lower()                         # purpose fallback prompt


async def test_out_of_bounds_amount_is_rejected() -> None:
    survey = SurveyService(
        FakeExtractor({"block1": {"loanAmount": 50, "purpose": "FOR_MEDICAL"}})  # below min
    )
    session = _session()
    await survey.handle(session, "hi")

    msg = await survey.handle(session, "I need 50 rupees")

    assert "loanAmount" not in session.answers               # 50 < 1000 rejected
    assert "minimum" in msg.lower() or "exact amount" in msg.lower()


async def test_invalid_enum_is_rejected() -> None:
    survey = SurveyService(
        FakeExtractor({"block1": {"loanAmount": 50000, "purpose": "ROCKET"}})  # not an enum
    )
    session = _session()
    await survey.handle(session, "hi")

    msg = await survey.handle(session, "50k for a rocket")

    assert "purpose" not in session.answers
    assert session.current_block == "block1"
    assert "loan for" in msg.lower()                         # purpose fallback prompt
    # the re-ask lists the human option labels so the user can pick
    assert "Reply with one of" in msg or "reply with one of" in msg
    assert "Medical emergency" in msg
    assert "Repaying another loan" in msg


async def test_restart_survey_resets_everything() -> None:
    survey = SurveyService(
        FakeExtractor({"block1": {"loanAmount": 50000, "purpose": "FOR_MEDICAL"}})
    )
    session = _session()
    await survey.handle(session, "hi")
    await survey.handle(session, "50k medical")     # fills block1, advances to block2
    assert session.current_block == "block2"

    msg = await survey.handle(session, "restart survey")

    assert session.answers == {}                     # JSON cleared
    assert session.current_block == "block1"         # back to the start
    assert "loan eligibility" in msg.lower()         # Block 1 again


async def test_question_includes_restart_hint() -> None:
    survey = SurveyService(FakeExtractor())
    msg = await survey.handle(_session(), "hi")
    assert "restart survey" in msg.lower()           # hint on the question


async def test_full_survey_completion() -> None:
    survey = SurveyService(
        FakeExtractor(
            {
                "block1": {"loanAmount": 50000, "purpose": "FOR_MEDICAL"},
                "block2": {
                    "company": "Infosys", "monthlyIncome": 85000,
                    "salaryPaymentMethod": "BANK_TRANSFER", "workPeriod": "LEVEL_3",
                    "payday": 31,
                },
                "block3": {
                    "marriageStatus": "SINGLE", "education": "GRADE_5",
                    "pincode": 132140, "accommodationType": "RENTED",
                },
                "block4": {"financialExperience": "NO", "email": "a@b.com"},
            }
        )
    )
    session = _session()
    await survey.handle(session, "hi")                       # Block 1
    final = ""
    for _ in range(4):                                        # answer blocks 1..4
        final = await survey.handle(session, "answer")

    assert session.current_block is None                      # finished
    assert session.answers["email"] == "a@b.com"
    assert PROCESSING_MESSAGE in final
