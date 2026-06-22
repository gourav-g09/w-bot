"""Loan offers — fetched when eligibility completes (OFFERS_READY).

Triggered by the ``{phoneNumberClient, status}`` status callback. GETs the offers
API (same cookie auth as the order call: token / andid / versionCode) and formats
the available offers into a WhatsApp message.
"""

from __future__ import annotations

from typing import Any

import httpx

from app.core.config import Settings
from app.core.logging import get_logger
from app.models.session import Session
from app.services.auth_service import AuthService

logger = get_logger(__name__)

# Shown when offers can't be fetched (no auth yet, API error, or none available).
PLACEHOLDER_MESSAGE = (
    "🎉 Good news! Your loan offers are ready. "
    "Reply *offers* to view them."
)
NO_OFFERS_MESSAGE = (
    "Thanks for your patience. We couldn't find an active loan offer for you "
    "right now. We'll notify you as soon as something is available."
)

# Friendly names for the codes the API returns.
_PARTNER_NAMES = {"TC": "TrueCredits"}
_CATEGORY_NAMES = {"CL": "Cash Loan", "LVL": "Loan vs Limit"}
_NUM_EMOJI = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]


def _money(value: Any) -> str:
    try:
        return f"₹{float(value):,.0f}"
    except (TypeError, ValueError):
        return "₹—"


def _num(value: Any) -> str:
    """Trim trailing zeros: 2.400000 -> '2.4', 12.0 -> '12'."""
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return str(value)


class OffersService:
    """Fetches and formats loan offers for a user."""

    def __init__(
        self,
        settings: Settings,
        auth_service: AuthService | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._auth = auth_service
        self._transport = transport

    async def build_offers_message(self, session: Session, *, status: Any = None) -> str | None:
        """Return the offers message, or None if there are no real offers yet."""

        data = await self.fetch_offers(session)
        if data is None:
            return None  # couldn't fetch — stay silent rather than send a placeholder
        offers = [
            o for o in (data.get("offers") or [])
            if o.get("lendingPartnerName") and o.get("tenure")
        ]
        if not offers:
            logger.info("offers_none_available", user_id=session.user_id)
            return None
        return self._format(data)

    async def fetch_offers(self, session: Session) -> dict[str, Any] | None:
        """GET the offers API for this user; returns the ``data`` block or None."""

        # Reuse the token already on the session rather than re-minting via
        # /login/verify (which was returning 9000 on stage). Prefer the order-time
        # token, fall back to the WhatsApp-login token, and only mint as a last
        # resort when the session carries no usable token at all.
        if not (session.token and session.andid):
            if session.wa_token and session.wa_andid:
                session.token = session.wa_token
                session.andid = session.wa_andid
                session.user_id_external = (
                    session.user_id_external or session.resolved_user_id
                )
                logger.info("offers_auth_reused_session_token", user_id=session.user_id)
            elif self._auth is not None:
                creds = await self._auth.mint(session.user_id)
                if creds:
                    session.token = creds["token"]
                    session.andid = creds["andid"]
                    session.user_id_external = creds.get("userId")
                    logger.info("offers_auth_minted", user_id=session.user_id)

        if not (session.token and session.andid):
            logger.warning("offers_skipped_no_auth", user_id=session.user_id)
            return None

        cookies = {
            "token": session.token,
            "andid": session.andid,
            "versionCode": self._settings.version_code,
        }
        try:
            async with httpx.AsyncClient(
                timeout=20.0, transport=self._transport, cookies=cookies
            ) as client:
                resp = await client.get(
                    self._settings.offers_api_url, headers={"accept": "*/*"}
                )
                resp.raise_for_status()
                payload = resp.json()
        except Exception:  # noqa: BLE001 — surface as no-offers, don't crash
            logger.exception("offers_fetch_failed", user_id=session.user_id)
            return None

        if payload.get("result") != "SUCCESS":
            logger.warning("offers_result_not_success", result=payload.get("result"))
            return None
        return payload.get("data")

    @staticmethod
    def _format(data: dict[str, Any]) -> str:
        """Format the offers payload into a WhatsApp message."""

        # Keep only real loan offers (skip lead-gen/empty placeholder cards).
        offers = [
            o for o in (data.get("offers") or [])
            if o.get("lendingPartnerName") and o.get("tenure")
        ]
        if not offers:
            return NO_OFFERS_MESSAGE

        lines: list[str] = []
        for i, o in enumerate(offers):
            bullet = _NUM_EMOJI[i] if i < len(_NUM_EMOJI) else f"{i + 1}."
            partner = _PARTNER_NAMES.get(o.get("lendingPartnerName"), o.get("lendingPartnerName"))
            category = _CATEGORY_NAMES.get(o.get("loanCategory"), o.get("loanCategory") or "Loan")
            freq = "month" if o.get("interestRateFrequencyType") == "MONTHS" else "period"
            min_amt, max_amt = _money(o.get("minDisbursementAmount")), _money(o.get("maxDisbursementAmount"))
            step = _money(o.get("disbursementAmountStep"))
            badges = o.get("badges") or []
            tag = "  ⭐ _Recommended_" if "RECOMMENDED" in badges else ""

            lines.append(f"{bullet} *{partner} — {category}*{tag}")
            lines.append(f"    • Amount: {min_amt} – {max_amt} (in steps of {step})")
            lines.append(f"    • Tenure: {_num(o.get('tenure'))} months")
            lines.append(f"    • Interest: {_num(o.get('interestRate'))}% per {freq}")
            lines.append("")

        return "\n".join(lines)
