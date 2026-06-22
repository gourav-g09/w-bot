"""Tests for the survey → order-payload mapping."""

from __future__ import annotations

from app.core.config import Settings
from app.services.order_service import build_order_payload


def _settings() -> Settings:
    return Settings(_env_file=None)


# A completed survey (what session.answers looks like after Blocks 1–4).
_ANSWERS = {
    "loanAmount": 27000,
    "purpose": "EDUCATION",
    "company": "TC",
    "monthlyIncome": 120000,
    "salaryPaymentMethod": "BANK_TRANSFER",
    "workPeriod": "LEVEL_3",
    "payday": 25,
    "occupation": "SALARIED",
    "industry": "BFSI",
    "job": "BANKER",
    "employmentType": "REGULAR",
    "marriageStatus": "SINGLE",
    "education": "GRADE_4",
    "pincode": 132140,
    "accommodationType": "PARENTAL",
    "financialExperience": "YES_KNOW",
    "email": "vijayvaibhab@gmail.com",
}


def test_payload_maps_survey_to_order() -> None:
    p = build_order_payload(_ANSWERS, _settings())

    # top-level constants + principal (loanAmount)
    assert p["platform"] == "WEB"
    assert p["orderPurchaseType"] == "TC_RL"
    assert p["productId"] == 100
    assert p["roundCount"] == 12
    assert p["contactsSize"] == 0
    assert p["orderType"] == "CASH_LOAN"
    assert p["principal"] == 27000              # loanAmount → principal
    assert p["latitude"] == 28.45870386342063
    assert p["longitude"] == 77.0727922467175

    pi = p["personalInfo"]
    # direct survey → personalInfo
    assert pi["occupation"] == "SALARIED"
    assert pi["purpose"] == "EDUCATION"
    assert pi["monthlyIncome"] == 120000
    assert pi["payday"] == 25
    assert pi["email"] == "vijayvaibhab@gmail.com"
    # rename
    assert pi["financialLiteracy"] == "YES_KNOW"   # from financialExperience
    assert "financialExperience" not in pi
    # not in personalInfo (it's top-level)
    assert "loanAmount" not in pi
    # pincode from survey, stringified for the API
    assert pi["pincode"] == "132140"
    # the not-surveyed fields
    assert pi["preferredLanguage"] == "HINDI"
    assert pi["emailAuthType"] == "GOOGLE"
    assert pi["kycConfirm"] is True


def test_matches_reference_curl_personalinfo_keys() -> None:
    p = build_order_payload(_ANSWERS, _settings())
    expected_keys = {
        "pincode", "preferredLanguage", "occupation", "education", "purpose",
        "employmentType", "marriageStatus", "industry", "workPeriod",
        "emailAuthType", "financialLiteracy", "accommodationType", "company",
        "payday", "salaryPaymentMethod", "job", "email", "monthlyIncome",
        "kycConfirm",
    }
    assert set(p["personalInfo"].keys()) == expected_keys
