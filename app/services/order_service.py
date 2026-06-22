"""Loan order submission — called when the survey completes.

Maps the collected survey JSON (``session.answers``) into the TrueBalance order
API body and POSTs it. The survey field names already match ``personalInfo``
1:1, except: ``loanAmount`` → top-level ``principal`` and ``financialExperience``
→ ``financialLiteracy``.
"""

from __future__ import annotations

from typing import Any

import httpx

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# Survey answer keys that map directly into personalInfo (same names).
_PERSONAL_DIRECT = (
    "occupation", "education", "purpose", "employmentType", "marriageStatus",
    "industry", "workPeriod", "accommodationType", "company", "payday",
    "salaryPaymentMethod", "job", "email", "monthlyIncome",
)


def build_order_payload(
    answers: dict[str, Any],
    settings: Settings,
    *,
    kyc_confirm: bool = True,
) -> dict[str, Any]:
    """Build the order API body from the survey answers.

    All ``personalInfo`` fields (including ``pincode``) come from the survey;
    ``kyc_confirm`` comes from outside the survey (the KYC step).
    """

    personal: dict[str, Any] = {key: answers[key] for key in _PERSONAL_DIRECT if key in answers}
    personal["financialLiteracy"] = answers.get("financialExperience")
    # API expects pincode as a string (e.g. "132140").
    pincode = answers.get("pincode")
    personal["pincode"] = str(pincode) if pincode is not None else None
    personal["preferredLanguage"] = settings.order_preferred_language
    personal["emailAuthType"] = settings.order_email_auth_type
    personal["kycConfirm"] = kyc_confirm

    return {
        "platform": settings.order_platform,
        "orderPurchaseType": settings.order_purchase_type,
        "productId": settings.order_product_id,
        "principal": answers.get("loanAmount"),
        "roundCount": settings.order_round_count,
        "contactsSize": settings.order_contacts_size,
        "orderType": settings.order_type,
        "personalInfo": personal,
        "latitude": settings.order_latitude,
        "longitude": settings.order_longitude,
    }


class LoanOrderClient:
    """Submits the order to the TrueBalance order API (cookie-auth)."""

    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport

    async def submit(
        self,
        answers: dict[str, Any],
        *,
        token: str,
        andid: str,
        kyc_confirm: bool = True,
    ) -> dict[str, Any]:
        """POST the order; returns the parsed JSON response."""

        payload = build_order_payload(
            answers, self._settings, kyc_confirm=kyc_confirm
        )
        cookies = {
            "token": token,
            "andid": andid,
            "versionCode": self._settings.version_code,
        }
        logger.info(
            "order_submitting",
            principal=payload.get("principal"),
            fields=list(payload["personalInfo"].keys()),
        )
        async with httpx.AsyncClient(
            timeout=20.0, transport=self._transport, cookies=cookies
        ) as client:
            resp = await client.post(
                self._settings.order_api_url,
                json=payload,
                headers={"content-type": "application/json"},
            )
            resp.raise_for_status()
            return resp.json()
