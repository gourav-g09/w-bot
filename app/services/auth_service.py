"""Mint per-user auth (token / andid / userId) from the phone number.

Calls the WhatsApp OTP-verify endpoint. On stage the OTP is not actually
checked. The request sends a *seed* andid header; the response returns the
canonical andid we then use as the order API cookie.
"""

from __future__ import annotations

import httpx

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)


class AuthService:
    """Exchanges a phone number for TrueBalance session credentials."""

    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport

    async def mint(self, phone: str) -> dict[str, str] | None:
        """Return ``{token, andid, userId}`` for ``phone``, or None on failure."""

        body = {
            "phoneNumber": self._normalize(phone),
            "otp": self._settings.auth_default_otp,
        }
        headers = {
            "Content-Type": "application/json",
            "versionCode": self._settings.version_code,
            "andid": self._settings.auth_request_andid,
        }
        try:
            async with httpx.AsyncClient(timeout=15.0, transport=self._transport) as client:
                resp = await client.post(self._settings.auth_login_url, json=body, headers=headers)
                resp.raise_for_status()
                payload = resp.json()
        except Exception:  # noqa: BLE001 — surface as a skipped mint, not a crash
            logger.exception("auth_mint_failed", phone=self._normalize(phone))
            return None

        if payload.get("result") != "SUCCESS":
            logger.warning("auth_mint_not_success", result=payload.get("result"))
            return None

        data = payload.get("data") or {}
        token, andid, user_id = data.get("token"), data.get("andid"), data.get("userId")
        if not (token and andid):
            logger.warning("auth_mint_incomplete", data_keys=list(data.keys()))
            return None
        return {"token": token, "andid": andid, "userId": user_id}

    @staticmethod
    def _normalize(phone: str) -> str:
        """Strip non-digits and a leading 91 country code (the API wants 10 digits)."""

        digits = "".join(ch for ch in phone if ch.isdigit())
        if len(digits) == 12 and digits.startswith("91"):
            return digits[2:]
        return digits
