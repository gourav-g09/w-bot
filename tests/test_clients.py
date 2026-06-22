"""Unit tests for the real httpx backend clients (request shape + auth)."""

from __future__ import annotations

import httpx

from app.core.config import Settings
from app.services.clients.factory import build_backend_clients
from app.services.clients.hmac_signer import build_signature
from app.services.clients.lms_client import (
    FakeLmsClient,
    HttpLmsClient,
    TrueBalanceLmsClient,
)
from app.services.clients.user_service_client import (
    AUTHORIZED,
    FakeUserServiceClient,
    HttpUserServiceClient,
)


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        user_service_base_url="http://user.test",
        user_service_api_key="UKEY",
        lms_base_url="http://lms.test",
        lms_api_key="LKEY",
        lms_signing_secret="c2VjcmV0a2V5",  # base64("secretkey")
        lms_loan_product_id=7,
    )


def _user_client(handler) -> HttpUserServiceClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return HttpUserServiceClient(http, _settings())


def _lms_client(handler) -> HttpLmsClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return HttpLmsClient(http, _settings())


def _tb_client(handler) -> TrueBalanceLmsClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return TrueBalanceLmsClient(http, _settings())


# --- user-service ---------------------------------------------------------
async def test_init_digilocker_sends_userid_apikey_and_returns_url() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["userId"] = request.headers.get("userId")
        seen["APIKEY"] = request.headers.get("APIKEY")
        return httpx.Response(200, json={"data": {"url": "https://dl.test/x", "clientId": "9"}})

    result = await _user_client(handler).init_digilocker("U1", "https://bot.test/kyc/return?u=1&t=z")

    assert seen["path"] == "/digilocker/initialize"
    assert seen["userId"] == "U1"
    assert seen["APIKEY"] == "UKEY"
    assert result.url == "https://dl.test/x"
    assert result.sequence_id == "9"  # falls back to clientId


async def test_get_kyc_status_parses_authorized() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/kyc/AADHAAR_WITH_PAN"
        assert request.headers.get("userId") == "U1"
        return httpx.Response(200, json={"data": {"status": AUTHORIZED, "proofs": [
            {"type": "AADHAAR"}, {"type": "PAN"}]}})

    kyc = await _user_client(handler).get_kyc_status("U1")
    assert kyc.status == AUTHORIZED
    assert kyc.has("AADHAAR") and kyc.has("PAN")


async def test_resolve_user_id_returns_none_on_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    assert await _user_client(handler).resolve_user_id("919999") is None


# --- tc-lms (HMAC) --------------------------------------------------------
async def test_lms_post_is_signed_correctly() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = request.headers
        seen["body"] = request.content.decode()
        seen["path"] = request.url.path
        return httpx.Response(200, json={"clientId": 42})

    cid = await _lms_client(handler).resolve_or_create_client("U1", phone="91999")

    assert cid == "42"
    assert seen["path"] == "/clients"
    h = seen["headers"]
    assert h["x-api-key"] == "LKEY"
    # signature recomputes from the exact body + timestamp the client sent
    expected = build_signature(
        api_key="LKEY",
        secret="c2VjcmV0a2V5",  # must match _settings().lms_signing_secret
        uri="/clients",
        timestamp=h["x-timestamp"],
        body=seen["body"],
    )
    assert h["x-signature"] == expected


async def test_lms_get_offers_sends_clientid_header_and_parses_bounds() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/offers"
        assert request.headers.get("clientId") == "42"
        assert "x-signature" in request.headers
        return httpx.Response(
            200,
            json=[{"offerId": "O1", "minDisbursementAmount": 5000, "maxDisbursementAmount": 80000}],
        )

    offers = await _lms_client(handler).get_offers("42")
    assert len(offers) == 1
    assert offers[0].offer_id == "O1"
    assert (offers[0].min_amount, offers[0].max_amount) == (5000, 80000)


# --- truebalance-api (primary loan path; userId-header auth) --------------
async def test_tb_ensure_ovd_hits_loan_offerings_with_userid() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["userId"] = request.headers.get("userId")
        return httpx.Response(200, json={"data": {}})

    await _tb_client(handler).ensure_ovd_address("U1", None)
    assert seen["path"] == "/loan-offerings"  # triggers the server-side OVD bridge
    assert seen["userId"] == "U1"


async def test_tb_get_offers_parses_and_skips_taken() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/loan-applications/offers"
        assert request.headers.get("userId") == "U1"
        return httpx.Response(
            200,
            json={"data": {"offers": [
                {"id": 7, "minDisbursementAmount": 5000, "maxDisbursementAmount": 50000},
                {"id": 8, "minDisbursementAmount": 1000, "maxDisbursementAmount": 2000, "taken": True},
            ]}},
        )

    offers = await _tb_client(handler).get_offers("U1")
    assert [o.offer_id for o in offers] == ["7"]  # taken offer skipped
    assert (offers[0].min_amount, offers[0].max_amount) == (5000, 50000)


def test_factory_returns_fakes_when_backends_disabled() -> None:
    b = build_backend_clients(Settings(_env_file=None, backends_enabled=False))
    assert isinstance(b.user_client, FakeUserServiceClient)
    assert isinstance(b.lms_client, FakeLmsClient)
    assert b.http_client is None and b.rpc is None


async def test_factory_returns_http_clients_when_enabled() -> None:
    b = build_backend_clients(Settings(_env_file=None, backends_enabled=True))
    try:
        assert isinstance(b.user_client, HttpUserServiceClient)
        assert isinstance(b.lms_client, TrueBalanceLmsClient)
        assert b.http_client is not None and b.rpc is None
    finally:
        await b.http_client.aclose()


def test_factory_returns_sqs_rpc_clients() -> None:
    from app.services.clients.sqs_rpc import SqsRpcLmsClient, SqsRpcUserServiceClient
    from app.services.sqs_gateway import InMemorySqsGateway

    b = build_backend_clients(
        Settings(_env_file=None, backends_enabled=True, backend_transport="sqs"),
        InMemorySqsGateway(),
    )
    assert isinstance(b.user_client, SqsRpcUserServiceClient)
    assert isinstance(b.lms_client, SqsRpcLmsClient)
    assert b.rpc is not None and b.http_client is None


async def test_tb_accept_offer_puts_selected_amount() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["method"] = request.method
        seen["body"] = request.content.decode()
        seen["userId"] = request.headers.get("userId")
        return httpx.Response(200, json={"data": {}})

    await _tb_client(handler).accept_offer("U1", "7", 25000)
    assert seen["method"] == "PUT"
    assert seen["path"] == "/loan-applications/offers/7"
    assert seen["userId"] == "U1"
    assert '"selectedAmount": 25000' in seen["body"] or '"selectedAmount":25000' in seen["body"]
