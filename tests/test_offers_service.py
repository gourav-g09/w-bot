"""Tests for offers fetch (mocked HTTP) + message formatting."""

from __future__ import annotations

import json

import httpx
import pytest

from app.core.config import Settings
from app.models.session import Session
from app.services.offers_service import NO_OFFERS_MESSAGE, OffersService


def _settings() -> Settings:
    return Settings(_env_file=None)


_DATA = {
    "appliedAmount": 20000.00,
    "status": "OFFERED",
    "offers": [
        {
            "lendingPartnerName": "TC", "loanCategory": "CL", "tenure": 12,
            "minDisbursementAmount": 5000.00, "maxDisbursementAmount": 20000.00,
            "disbursementAmountStep": 1000, "interestRate": 2.400000,
            "interestRateFrequencyType": "MONTHS", "badges": ["RECOMMENDED"],
            "leadGenOrLoanOffer": "LOAN_BASED_OFFER",
        },
        # lead-gen placeholder — must be filtered out.
        {"id": 0, "tenure": 0, "leadGenOrLoanOffer": "LG_BASED_OFFER", "badges": ["RECOMMENDED"]},
    ],
}


def test_format_lists_real_offers_only() -> None:
    msg = OffersService._format(_DATA)
    assert "TrueCredits — Cash Loan" in msg
    assert "₹5,000 – ₹20,000" in msg
    assert "in steps of ₹1,000" in msg
    assert "12 months" in msg
    assert "2.4% per month" in msg
    assert "Recommended" in msg
    # only one real offer → only the 1️⃣ bullet, no 2️⃣
    assert "1️⃣" in msg
    assert "2️⃣" not in msg


def test_format_no_offers() -> None:
    assert OffersService._format({"offers": []}) == NO_OFFERS_MESSAGE


@pytest.mark.asyncio
async def test_fetch_offers_sends_auth_cookies() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["cookie"] = request.headers.get("cookie", "")
        seen["method"] = request.method
        return httpx.Response(200, json={"result": "SUCCESS", "data": _DATA})

    svc = OffersService(_settings(), transport=httpx.MockTransport(handler))
    session = Session(user_id="7027551702", token="tok123", andid="WA_x")
    data = await svc.fetch_offers(session)

    assert data["status"] == "OFFERED"
    assert seen["method"] == "GET"
    assert "token=tok123" in seen["cookie"]
    assert "andid=WA_x" in seen["cookie"]
    assert "versionCode=99999" in seen["cookie"]


@pytest.mark.asyncio
async def test_fetch_offers_no_auth_returns_none() -> None:
    svc = OffersService(_settings())
    assert await svc.fetch_offers(Session(user_id="7027551702")) is None


@pytest.mark.asyncio
async def test_build_message_with_real_offers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": "SUCCESS", "data": _DATA})

    svc = OffersService(_settings(), transport=httpx.MockTransport(handler))
    session = Session(user_id="917027551702", token="t", andid="a")
    msg = await svc.build_offers_message(session)
    assert "TrueCredits — Cash Loan" in msg
    assert "WebJourney" in msg


@pytest.mark.asyncio
async def test_build_message_none_when_no_real_offers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": "SUCCESS", "data": {"offers": []}})

    svc = OffersService(_settings(), transport=httpx.MockTransport(handler))
    session = Session(user_id="917027551702", token="t", andid="a")
    assert await svc.build_offers_message(session) is None


@pytest.mark.asyncio
async def test_fetch_remints_when_session_has_no_auth() -> None:
    from app.services.auth_service import AuthService

    def auth_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "result": "SUCCESS",
            "data": {"token": "tok", "andid": "WA_x", "userId": "uid"},
        })

    def offers_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": "SUCCESS", "data": _DATA})

    auth = AuthService(_settings(), transport=httpx.MockTransport(auth_handler))
    svc = OffersService(_settings(), auth_service=auth, transport=httpx.MockTransport(offers_handler))
    session = Session(user_id="917027551702")  # no token

    data = await svc.fetch_offers(session)
    assert data["status"] == "OFFERED"
    assert session.token == "tok"      # minted onto the session
    assert session.andid == "WA_x"


@pytest.mark.asyncio
async def test_fetch_reuses_existing_token_without_minting() -> None:
    """An existing session token is reused as-is — no /login/verify re-mint."""
    from app.services.auth_service import AuthService

    minted = {"called": False}

    def auth_handler(request: httpx.Request) -> httpx.Response:
        minted["called"] = True
        return httpx.Response(200, json={
            "result": "SUCCESS",
            "data": {"token": "fresh", "andid": "WA_new", "userId": "uid"},
        })

    sent = {}

    def offers_handler(request: httpx.Request) -> httpx.Response:
        sent["cookie"] = request.headers.get("cookie", "")
        return httpx.Response(200, json={"result": "SUCCESS", "data": _DATA})

    auth = AuthService(_settings(), transport=httpx.MockTransport(auth_handler))
    svc = OffersService(_settings(), auth_service=auth, transport=httpx.MockTransport(offers_handler))
    session = Session(user_id="917027551702", token="EXISTING", andid="WA_old")  # already has a token

    await svc.fetch_offers(session)
    # existing token kept and used in the request; mint never called
    assert session.token == "EXISTING"
    assert "token=EXISTING" in sent["cookie"]
    assert minted["called"] is False


@pytest.mark.asyncio
async def test_fetch_falls_back_to_login_token() -> None:
    """With no order token but a WhatsApp-login token present, reuse the login token (no mint)."""
    from app.services.auth_service import AuthService

    minted = {"called": False}

    def auth_handler(request: httpx.Request) -> httpx.Response:
        minted["called"] = True
        return httpx.Response(200, json={
            "result": "SUCCESS",
            "data": {"token": "fresh", "andid": "WA_new", "userId": "uid"},
        })

    sent = {}

    def offers_handler(request: httpx.Request) -> httpx.Response:
        sent["cookie"] = request.headers.get("cookie", "")
        return httpx.Response(200, json={"result": "SUCCESS", "data": _DATA})

    auth = AuthService(_settings(), transport=httpx.MockTransport(auth_handler))
    svc = OffersService(_settings(), auth_service=auth, transport=httpx.MockTransport(offers_handler))
    session = Session(user_id="917027551702", wa_token="LOGINTOK", wa_andid="WA_login")  # only login token

    await svc.fetch_offers(session)
    assert session.token == "LOGINTOK"
    assert "token=LOGINTOK" in sent["cookie"]
    assert minted["called"] is False
    assert "token=STALE" not in sent["cookie"]
