"""Internal endpoints for triggering sends + driving the journey (ops / testing).

Inbound user replies and delivery reports arrive over SQS, not HTTP. These
endpoints exist for ops smoke-tests and **local** end-to-end testing without a
queue:

* ``POST /internal/notifications``        — publish an outbound send.
* ``POST /internal/simulate-inbound``     — feed a user reply into the SAME path
  the SQS consumer uses (decode + WA_JOURNEY filter + journey + publish) and
  return the bot's reply. Non-production only.
* ``POST /internal/simulate-kyc-complete``— simulate the user finishing KYC on
  the DigiLocker page (fake backend only) and resume the journey. Non-prod only.

The simulate endpoints read the reply back from the in-memory gateway, so run
the app with ``USE_IN_MEMORY_SQS=true`` for local testing.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.api.dependencies import get_publisher
from app.core.logging import get_logger
from app.models.notification import NotificationRequest
from app.repositories.session_repository import SessionRepository
from app.services.message_service import WA_JOURNEY
from app.services.notification_publisher import NotificationPublisher

logger = get_logger(__name__)

router = APIRouter(prefix="/internal", tags=["internal"])


class SimulateInboundRequest(BaseModel):
    """A simulated inbound WhatsApp reply."""

    phone: str
    text: str = ""


class SimulateKycRequest(BaseModel):
    """Simulate KYC completion for a phone (fake backend only)."""

    phone: str


def _digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def _last_reply(state: Any) -> str | None:
    """Most recent assistant message published to the reply queue (in-memory only)."""

    published = getattr(state.gateway, "published", None)
    if not callable(published):
        return None
    messages = published(state.settings.queue_notification_common)
    if not messages:
        return None
    params = messages[-1].get("params", {}) or {}
    # Free-text reply carries {"message": ...}; a dedicated template send (e.g. the
    # KYC link button) carries its template vars instead — surface the first value.
    if "message" in params:
        return params["message"]
    return next(iter(params.values()), None)


def _guard_non_prod(state: Any) -> None:
    if state.settings.environment == "production":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="simulate endpoints are disabled in production",
        )


def _get_repository(request: Request) -> SessionRepository:
    return request.app.state.repository


@router.post("/notifications", status_code=status.HTTP_202_ACCEPTED)
async def publish_notification(
    request: NotificationRequest,
    publisher: NotificationPublisher = Depends(get_publisher),
) -> dict[str, str]:
    """Publish a template send request to the notification-common queue."""

    await publisher.send_template(request)
    return {"status": "queued", "notification_name": request.notification_name}


@router.post("/simulate-inbound", status_code=status.HTTP_200_OK)
async def simulate_inbound(req: SimulateInboundRequest, request: Request) -> dict[str, Any]:
    """Drive the journey with a simulated user reply; return the bot's reply."""

    state = request.app.state
    _guard_non_prod(state)

    # Build the real double-JSON envelope the notification service delivers.
    inner = json.dumps(
        {
            "userPhoneNumber": req.phone,
            "userResponse": req.text,
            "responseMessageType": WA_JOURNEY,
        }
    )
    await state.message_service.handle_user_reply_payload(
        {"operator": "FYNO", "data": inner}
    )

    phone = _digits(req.phone)
    session = await state.session_service.get_or_create_active_session(phone)
    return {"phone": phone, "reply": _last_reply(state), "state": session.current_state.value}


@router.post("/simulate-kyc-complete", status_code=status.HTTP_200_OK)
async def simulate_kyc_complete(
    req: SimulateKycRequest, request: Request
) -> dict[str, Any]:
    """Simulate the user finishing KYC on DigiLocker (fake backend), then resume."""

    state = request.app.state
    _guard_non_prod(state)

    phone = _digits(req.phone)
    session = await state.session_service.get_or_create_active_session(phone)

    if not hasattr(state.user_client, "mark_authorized"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="only available with fake backends; real KYC completes via DigiLocker",
        )
    if not session.resolved_user_id or not session.kyc_correlation_token:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="no KYC in progress for this phone — POST /simulate-inbound first",
        )

    state.user_client.mark_authorized(session.resolved_user_id)
    resumed = await state.message_service.resume_after_kyc(
        phone, session.kyc_correlation_token
    )
    session = await state.session_service.get_or_create_active_session(phone)
    return {
        "phone": phone,
        "resumed": resumed,
        # Only a successful resume publishes a reply; avoid echoing a stale one.
        "reply": _last_reply(state) if resumed else None,
        "state": session.current_state.value,
    }


class TriggerAaRequest(BaseModel):
    """Request body to link a session with LMS and trigger AA consent."""

    phone: str = Field(..., description="User phone number (digits only)")
    client_id: int = Field(..., description="LMS client ID")
    loan_id: int = Field(..., description="LMS loan ID")


@router.post("/trigger-aa", status_code=status.HTTP_200_OK)
async def trigger_aa_consent(
    body: TriggerAaRequest,
    request: Request,
) -> dict[str, str]:
    """Link a session with LMS IDs and set WhatsApp tags on the loan.

    Called after LMS loan application is created. Sets WHATSAPP_CHANNEL
    tag so LMS knows to fire events to the bot when bank statement is
    required or submitted.
    """

    repo: SessionRepository = _get_repository(request)
    phone = "".join(ch for ch in body.phone if ch.isdigit())

    session = await repo.get_session(phone)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No active session for phone {phone}",
        )

    session.lms_client_id = body.client_id
    session.lms_loan_id = body.loan_id
    await repo.save_session(session)

    # Set WhatsApp tag so LMS fires events to bot
    from app.services.lms_client import LmsClient
    lms_client: LmsClient = request.app.state.lms_client

    await lms_client.set_loan_tag(body.loan_id, "WHATSAPP_CHANNEL", "true")

    return {
        "status": "linked",
        "detail": "Tags set on LMS. Waiting for BS_REQUIRED event.",
    }
