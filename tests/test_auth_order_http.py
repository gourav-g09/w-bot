"""HTTP-contract tests for auth minting + order submission (mocked transport)."""

from __future__ import annotations

import json

import httpx
import pytest

from app.core.config import Settings
from app.services.auth_service import AuthService
from app.services.order_service import LoanOrderClient


def _settings() -> Settings:
    return Settings(_env_file=None)


@pytest.mark.asyncio
async def test_mint_parses_credentials_and_normalizes_phone() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        seen["versionCode"] = request.headers.get("versionCode")
        seen["andid"] = request.headers.get("andid")
        return httpx.Response(
            200,
            json={
                "result": "SUCCESS",
                "data": {
                    "token": "tok123",
                    "andid": "WA_canonical",
                    "userId": "uid123",
                },
            },
        )

    svc = AuthService(_settings(), transport=httpx.MockTransport(handler))
    creds = await svc.mint("919876543210")

    assert creds == {"token": "tok123", "andid": "WA_canonical", "userId": "uid123"}
    assert seen["body"]["phoneNumber"] == "9876543210"   # 91 stripped
    assert seen["versionCode"] == "99999"
    assert seen["andid"] == "W_abc123def456"             # seed andid sent in


@pytest.mark.asyncio
async def test_mint_returns_none_on_failure_result() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": "FAILURE", "data": {}})

    svc = AuthService(_settings(), transport=httpx.MockTransport(handler))
    assert await svc.mint("7027551702") is None


@pytest.mark.asyncio
async def test_order_submit_sends_payload_and_auth_cookies() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        seen["cookie"] = request.headers.get("cookie", "")
        return httpx.Response(200, json={"result": "SUCCESS", "data": {"orderId": 555}})

    client = LoanOrderClient(_settings(), transport=httpx.MockTransport(handler))
    answers = {"loanAmount": 27000, "purpose": "EDUCATION", "pincode": 132140}
    resp = await client.submit(answers, token="tok123", andid="WA_canonical")

    assert resp["data"]["orderId"] == 555
    assert seen["body"]["principal"] == 27000
    assert seen["body"]["personalInfo"]["pincode"] == "132140"
    # cookie-auth carried token/andid/versionCode
    assert "token=tok123" in seen["cookie"]
    assert "andid=WA_canonical" in seen["cookie"]
    assert "versionCode=99999" in seen["cookie"]
