"""Construct the KYC + loan backend clients from settings.

Shared by the app factory (`app/main.py`) and `scripts/run_consumer.py` so the
transport wiring never drifts between the two entry points.

Transports (when ``backends_enabled``):
* ``http`` — direct HTTP to user-service + truebalance-api (needs VPC/gateway).
* ``sqs``  — request/reply over SQS (bot stays out of the VPC); the returned
  ``rpc`` must be fed by a response-queue consumer (the caller wires it).
Otherwise → in-process fakes.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.core.config import Settings
from app.core.logging import get_logger
from app.services.clients.lms_client import (
    FakeLmsClient,
    LmsClient,
    TrueBalanceLmsClient,
)
from app.services.clients.sqs_rpc import (
    SqsRpc,
    SqsRpcLmsClient,
    SqsRpcUserServiceClient,
)
from app.services.clients.user_service_client import (
    FakeUserServiceClient,
    HttpUserServiceClient,
    UserServiceClient,
)
from app.services.sqs_gateway import SqsGateway

logger = get_logger(__name__)


@dataclass
class BackendClients:
    """The constructed backend clients + any resources the caller must manage."""

    user_client: UserServiceClient
    lms_client: LmsClient
    http_client: httpx.AsyncClient | None = None  # http transport: caller closes it
    rpc: SqsRpc | None = None  # sqs transport: caller wires a response consumer to rpc.handle_response


def build_backend_clients(
    settings: Settings, gateway: SqsGateway | None = None
) -> BackendClients:
    """Build the KYC + loan clients per ``backends_enabled`` + ``backend_transport``."""

    if not settings.backends_enabled:
        logger.warning(
            "backends_disabled", hint="set BACKENDS_ENABLED=true to call real KYC/loan"
        )
        return BackendClients(FakeUserServiceClient(), FakeLmsClient())

    if settings.backend_transport == "sqs":
        if gateway is None:
            raise ValueError("backend_transport='sqs' requires an SqsGateway")
        rpc = SqsRpc(gateway, settings)
        logger.info("backend_transport_sqs", response_queue=settings.queue_backend_response)
        return BackendClients(
            SqsRpcUserServiceClient(rpc, settings),
            SqsRpcLmsClient(rpc, settings),
            rpc=rpc,
        )

    http = httpx.AsyncClient(timeout=settings.http_request_timeout_seconds)
    return BackendClients(
        HttpUserServiceClient(http, settings),
        TrueBalanceLmsClient(http, settings),
        http_client=http,
    )
