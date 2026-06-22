"""SQS request/reply transport for the KYC + loan backends.

Lets the bot reach user-service + truebalance-api WITHOUT VPC/HTTP access: it
PUBLISHES a request to a per-service request queue; a listener in that service
calls the relevant APIs and PUBLISHES a ``{correlationId, ok, data}`` response to
the bot's response queue. A single response-queue consumer (wired in main.py /
run_consumer.py) calls :meth:`SqsRpc.handle_response`, which resolves the awaiting
Future by ``correlationId`` — so the client methods look synchronous and
``loan_journey.py`` is unchanged.

Message contract (the backend listeners must honour it — see HANDOFF):

    request   -> {"correlationId": str, "op": str, "userId": str|null, "params": {}}
    response  <- {"correlationId": str, "ok": bool, "data": {}, "error": str?}

Note: shared-queue sync RPC over SQS has no message selectors, so correlation is
done in-process here (one consumer drains the response queue → resolves Futures).
Each bot INSTANCE must own its response queue (else instances steal each other's
replies); for multi-instance, give each instance its own response queue name.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from app.core.config import Settings
from app.core.logging import get_logger
from app.services.clients.lms_client import (
    LmsClient,
    LoanApplicationResult,
    Offer,
)
from app.services.clients.user_service_client import (
    DigiLockerInit,
    EkycInit,
    KycAddress,
    KycStatus,
    UserServiceClient,
    WhatsAppLoginResult,
    _proof_types,
)
from app.services.sqs_gateway import SqsGateway

logger = get_logger(__name__)


class BackendRpcError(RuntimeError):
    """A backend RPC returned an error or timed out."""


def _decode_response(body: dict[str, Any]) -> dict[str, Any]:
    """Return the flat response dict, tolerating a double-JSON SQS envelope."""

    if "correlationId" in body:
        return body
    inner = body.get("data")
    if isinstance(inner, str):
        try:
            parsed = json.loads(inner)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return body


class SqsRpc:
    """Publishes backend requests over SQS and awaits correlated responses."""

    def __init__(self, gateway: SqsGateway, settings: Settings) -> None:
        self._gateway = gateway
        self._settings = settings
        self._pending: dict[str, asyncio.Future] = {}

    async def call(
        self,
        request_queue: str,
        op: str,
        *,
        user_id: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Publish a request and wait for its correlated response's ``data``."""

        correlation_id = uuid.uuid4().hex
        future: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[correlation_id] = future
        try:
            await self._gateway.send(
                request_queue,
                {
                    "correlationId": correlation_id,
                    "op": op,
                    "userId": user_id,
                    "params": params or {},
                },
            )
            logger.info("backend_rpc_request", op=op, correlation_id=correlation_id)
            resp = await asyncio.wait_for(
                future, timeout=self._settings.backend_rpc_timeout_seconds
            )
        except asyncio.TimeoutError as exc:
            raise BackendRpcError(
                f"{op} timed out after {self._settings.backend_rpc_timeout_seconds}s"
            ) from exc
        finally:
            self._pending.pop(correlation_id, None)

        if not resp.get("ok", False):
            raise BackendRpcError(resp.get("error") or f"{op} failed")
        data = resp.get("data")
        return data if isinstance(data, dict) else {}

    async def handle_response(self, body: dict[str, Any]) -> None:
        """Response-queue consumer callback: resolve the awaiting Future."""

        resp = _decode_response(body)
        correlation_id = resp.get("correlationId")
        future = self._pending.get(correlation_id) if correlation_id else None
        if future is None:
            logger.warning("backend_rpc_unmatched", correlation_id=correlation_id)
            return
        if not future.done():
            future.set_result(resp)


class SqsRpcUserServiceClient(UserServiceClient):
    """KYC client over SQS-RPC (user-service listens on the KYC request queue)."""

    def __init__(self, rpc: SqsRpc, settings: Settings) -> None:
        self._rpc = rpc
        self._queue = settings.queue_kyc_request

    async def resolve_user_id(self, phone: str) -> str | None:
        data = await self._rpc.call(self._queue, "RESOLVE_USER", params={"phone": phone})
        return data.get("userId") or data.get("id")

    async def send_whatsapp_login_otp(self, phone: str) -> None:
        # No SQS op for passwordless WhatsApp login — it is HTTP-only on
        # user-service (/whatsapp/login/*). Use the HTTP transport for login.
        raise BackendRpcError("WhatsApp login OTP is not available over SQS-RPC")

    async def whatsapp_login_verify(
        self, phone: str, otp: str
    ) -> WhatsAppLoginResult | None:
        raise BackendRpcError("WhatsApp login verify is not available over SQS-RPC")

    async def get_kyc_status(
        self,
        user_id: str,
        sequence_id: str | None = None,
        *,
        token: str | None = None,
        andid: str | None = None,
    ) -> KycStatus:
        data = await self._rpc.call(
            self._queue, "KYC_STATUS", user_id=user_id, params={"sequenceId": sequence_id}
        )
        return KycStatus(status=data.get("status"), proof_types=_proof_types(data))

    async def is_consent_given(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> bool:
        # Consent is recorded over HTTP (no SQS op); assume not given here.
        return False

    async def record_consent(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> bool:
        raise BackendRpcError("KYC consent is not available over SQS-RPC")

    async def validate_pan(
        self,
        user_id: str,
        pan: str,
        *,
        sequence_id: str | None,
        vendor_type: str | None,
        token: str | None = None,
        andid: str | None = None,
    ) -> str | None:
        raise BackendRpcError("PAN validation is not available over SQS-RPC")

    async def create_kyc_request(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> EkycInit:
        # eKYC-request creation is HTTP-only (no SQS op); the SQS listener's
        # INIT_DIGILOCKER is expected to create the sequence server-side.
        return EkycInit()

    async def init_digilocker(
        self,
        user_id: str,
        return_url: str,
        *,
        sequence_id: str | None = None,
        token: str | None = None,
        andid: str | None = None,
    ) -> DigiLockerInit:
        params = {"returnUrl": return_url}
        if sequence_id is not None:
            params["sequenceId"] = sequence_id
        data = await self._rpc.call(
            self._queue, "INIT_DIGILOCKER", user_id=user_id, params=params
        )
        seq = data.get("sequenceId") or data.get("clientId")
        return DigiLockerInit(
            url=data["url"],
            sequence_id=str(seq) if seq is not None else None,
            kyc_status=data.get("kycStatus"),
        )

    async def get_kyc_address(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> KycAddress | None:
        data = await self._rpc.call(self._queue, "KYC_ADDRESS", user_id=user_id)
        if not data:
            return None
        return KycAddress(
            doc_ref_id=data.get("docRefId"),
            address_line1=data.get("addressLine1"),
            address_line2=data.get("addressLine2"),
            pin_code=data.get("pinCode"),
            state=data.get("state"),
            district=data.get("district"),
        )


class SqsRpcLmsClient(LmsClient):
    """Loan client over SQS-RPC (truebalance-api listens on the loan request queue)."""

    def __init__(self, rpc: SqsRpc, settings: Settings) -> None:
        self._rpc = rpc
        self._queue = settings.queue_loan_request

    async def resolve_or_create_client(
        self, channel_client_id: str, *, phone: str | None = None
    ) -> str:
        return channel_client_id  # truebalance-api keys by userId

    async def ensure_ovd_address(self, client_id: str, address: KycAddress | None) -> None:
        # Triggers checkClientStatus -> OVD bridge server-side (the address arg
        # is unused; truebalance-api fetches the verified address itself).
        await self._rpc.call(self._queue, "LOAN_OFFERINGS", user_id=client_id)

    async def submit_loan_application(self, client_id: str) -> LoanApplicationResult:
        return LoanApplicationResult(eligible=True)

    async def get_offers(self, client_id: str) -> list[Offer]:
        data = await self._rpc.call(self._queue, "GET_OFFERS", user_id=client_id)
        offers = []
        for item in data.get("offers", []):
            if not isinstance(item, dict) or item.get("taken") or item.get("unavailable"):
                continue
            offers.append(
                Offer(
                    offer_id=str(item.get("id") or item.get("offerId")),
                    min_amount=int(item.get("minDisbursementAmount") or 0),
                    max_amount=int(item.get("maxDisbursementAmount") or 0),
                )
            )
        return offers

    async def accept_offer(
        self, client_id: str, offer_id: str, taken_amount: int
    ) -> None:
        await self._rpc.call(
            self._queue,
            "ACCEPT_OFFER",
            user_id=client_id,
            params={"offerId": offer_id, "selectedAmount": taken_amount},
        )
