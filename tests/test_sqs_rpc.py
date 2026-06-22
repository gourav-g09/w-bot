"""End-to-end proof of the SQS request/reply transport.

Wires the bot's SqsRpc clients to an in-memory gateway, runs a tiny stub
"backend listener" (consumes the request queues, publishes canned responses) and
a response drainer (feeds SqsRpc.handle_response), and drives the REAL journey
over it — proving publish → listener → response → future-resolution works and the
journey is unchanged by the transport swap.
"""

from __future__ import annotations

import asyncio

from app.core.config import Settings
from app.models.session import ConversationState, Session
from app.services.clients.sqs_rpc import (
    SqsRpc,
    SqsRpcLmsClient,
    SqsRpcUserServiceClient,
)
from app.services.extractor import FakeExtractor
from app.services.loan_journey import LoanJourneyService
from app.services.sqs_gateway import InMemorySqsGateway
from app.services.survey import SurveyService


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        backends_enabled=True,
        backend_transport="sqs",
        queue_kyc_request="KYCQ",
        queue_loan_request="LOANQ",
        queue_backend_response="RESPQ",
        backend_rpc_timeout_seconds=5,
        bot_public_base_url="https://bot.test",
    )


def _respond(req: dict) -> dict:
    """The stub backend: map an op to a canned response payload."""
    op = req["op"]
    data: dict = {}
    if op == "RESOLVE_USER":
        data = {"userId": "U" + req["params"]["phone"]}
    elif op == "KYC_STATUS":
        data = {"status": "AUTHORIZED"}
    elif op == "INIT_DIGILOCKER":
        data = {"url": "https://kyc.test/dl", "sequenceId": "S1", "kycStatus": "INIT"}
    elif op == "KYC_ADDRESS":
        data = {"docRefId": "D1", "addressLine1": "1 Test St", "pinCode": "560001"}
    elif op == "LOAN_OFFERINGS":
        data = {}
    elif op == "GET_OFFERS":
        data = {"offers": [{"id": "O1", "minDisbursementAmount": 10000, "maxDisbursementAmount": 100000}]}
    elif op == "ACCEPT_OFFER":
        data = {}
    return {"correlationId": req["correlationId"], "ok": True, "data": data}


class _Harness:
    def __init__(self) -> None:
        self.settings = _settings()
        self.gateway = InMemorySqsGateway()
        self.rpc = SqsRpc(self.gateway, self.settings)
        self._tasks: list[asyncio.Task] = []

    async def __aenter__(self) -> "_Harness":
        self._tasks = [
            asyncio.create_task(self._request_listener()),
            asyncio.create_task(self._response_drainer()),
        ]
        return self

    async def __aexit__(self, *exc) -> None:
        for task in self._tasks:
            task.cancel()

    async def _drain(self, queue: str):
        return await self.gateway.receive(
            queue, max_messages=10, wait_seconds=0, visibility_timeout=0
        )

    async def _request_listener(self) -> None:
        s = self.settings
        while True:
            for queue in (s.queue_kyc_request, s.queue_loan_request):
                for msg in await self._drain(queue):
                    await self.gateway.send(s.queue_backend_response, _respond(msg.body))
                    await self.gateway.delete(queue, msg.receipt_handle)
            await asyncio.sleep(0.005)

    async def _response_drainer(self) -> None:
        s = self.settings
        while True:
            for msg in await self._drain(s.queue_backend_response):
                await self.rpc.handle_response(msg.body)
                await self.gateway.delete(s.queue_backend_response, msg.receipt_handle)
            await asyncio.sleep(0.005)


async def test_rpc_round_trip_resolves_by_correlation_id() -> None:
    async with _Harness() as h:
        user = SqsRpcUserServiceClient(h.rpc, h.settings)
        assert await user.resolve_user_id("919") == "U919"
        assert (await user.get_kyc_status("U919")).status == "AUTHORIZED"


async def test_loan_path_over_sqs_rpc() -> None:
    # The WhatsApp OTP login is HTTP-only (SqsRpcUserServiceClient raises for it),
    # so the SQS-RPC transport covers the KYC + loan ops. Start the session
    # post-login + post-survey (EVALUATING) and exercise the loan offer over SQS.
    async with _Harness() as h:
        journey = LoanJourneyService(
            SqsRpcUserServiceClient(h.rpc, h.settings),
            SqsRpcLmsClient(h.rpc, h.settings),
            h.settings,
            SurveyService(FakeExtractor({})),
        )
        session = Session(
            user_id="919876543210", current_state=ConversationState.EVALUATING
        )
        session.wa_token = "TKN"
        session.wa_andid = "WA_device01"
        session.resolved_user_id = "U919876543210"
        session.kyc_status = "AUTHORIZED"

        msg1 = await journey.advance(session, "")  # EVALUATING → loan offer (SQS-RPC)
        assert "eligible" in msg1.lower()
        assert session.current_state == ConversationState.OFFER_PRESENTED

        msg2 = await journey.advance(session, "50000")
        assert session.current_state == ConversationState.OFFER_ACCEPTED
        assert "50,000" in msg2


async def test_rpc_timeout_raises() -> None:
    # No listener running → the call must time out, not hang forever.
    from app.services.clients.sqs_rpc import BackendRpcError

    settings = _settings()
    settings.backend_rpc_timeout_seconds = 0.2
    rpc = SqsRpc(InMemorySqsGateway(), settings)
    import pytest

    with pytest.raises(BackendRpcError):
        await rpc.call(settings.queue_kyc_request, "RESOLVE_USER", params={"phone": "9"})
