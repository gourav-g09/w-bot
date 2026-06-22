"""Lightweight HTTP client for existing LMS Account Aggregator endpoints.

Calls the existing endpoints in AccountAggregatorController:
  - POST /account-aggregator/{clientId}/consent/{loanId}  → initiate AA consent
  - GET  /account-aggregator/{clientId}/banks              → list supported banks
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

DEFAULT_TIMEOUT = 15.0


@dataclass
class AaConsentResponse:
    tracking_id: int | None
    reference_id: str | None
    status: str | None
    redirection_url: str | None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AaConsentResponse":
        return cls(
            tracking_id=data.get("trackingId"),
            reference_id=data.get("referenceId"),
            status=data.get("status"),
            redirection_url=data.get("redirectionUrl"),
        )


class LmsClient:
    """Async HTTP client for LMS Account Aggregator APIs."""

    def __init__(self, settings: Settings) -> None:
        self._base_url = settings.lms_base_url.rstrip("/")
        self._auth_token = settings.lms_auth_token
        self._client = httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT,
            headers=self._build_headers(),
        )
        logger.info("lms_client_init", base_url=self._base_url, auth_token_set=bool(self._auth_token))

    def _build_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._auth_token:
            headers["Authorization"] = f"Bearer {self._auth_token}"
        return headers

    async def initiate_aa_consent(
        self, client_id: int, loan_id: int, bank_id: str, phone_number: str,
        redirect_url: str | None = None,
    ) -> AaConsentResponse:
        """POST /account-aggregator/{clientId}/consent/{loanId}"""

        url = f"{self._base_url}/account-aggregator/{client_id}/consent/{loan_id}"
        payload = {
            "bankId": bank_id,
            "journeyType": "ACCOUNT_AGGREGATOR",
            "phoneNumber": phone_number,
            "platform": "WEB",
            "customUrl": redirect_url,
        }
        logger.info("lms_initiate_aa", client_id=client_id, loan_id=loan_id, bank_id=bank_id)

        resp = await self._client.post(url, json=payload)
        resp.raise_for_status()
        return AaConsentResponse.from_dict(resp.json())

    async def set_loan_tag(self, loan_id: int, tag_name: str, tag_value: str) -> None:
        """PUT /internal/loans/{loanId}/tags/{tagName}"""

        url = f"{self._base_url}/internal/loans/{loan_id}/tags/{tag_name}"
        logger.info("lms_set_loan_tag", loan_id=loan_id, tag=tag_name, value=tag_value)

        resp = await self._client.put(url, content=tag_value, headers={"Content-Type": "text/plain"})
        resp.raise_for_status()

    async def get_supported_banks(self, client_id: int) -> list[dict[str, Any]]:
        """GET /account-aggregator/{clientId}/banks"""

        url = f"{self._base_url}/account-aggregator/{client_id}/banks"
        resp = await self._client.get(url)
        resp.raise_for_status()
        data = resp.json()
        return data.get("banks", [])

    async def close(self) -> None:
        await self._client.aclose()
