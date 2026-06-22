"""API exposing the LLM loan-support tool.

Wraps :func:`app.services.loan_support.generate_loan_support` so guidance can be
generated on demand (ops / testing / integration) without going through the SQS
journey. Requires ``OPENAI_API_KEY`` to be configured — without it the LLM call
fails and the endpoint returns 503.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from app.core.logging import get_logger
from app.services.loan_support import generate_loan_support

logger = get_logger(__name__)

router = APIRouter(prefix="/internal", tags=["loan-support"])


class LoanSupportRequest(BaseModel):
    """Inputs for the loan-support tool."""

    past_responses: list[str] = Field(
        default_factory=list,
        description="User's past messages, oldest to newest",
    )
    user_id: str | None = Field(default=None, description="Optional user identifier")


@router.post("/loan-support")
async def loan_support(request: LoanSupportRequest) -> dict:
    """Generate structured loan-support guidance for a user's messages.

    Returns ``summary``, ``suggested_reply``, ``relevant_products`` and
    ``needs_human_escalation``.
    """

    try:
        return generate_loan_support(request.past_responses, request.user_id)
    except Exception as exc:
        # Missing/invalid OpenAI key, model error, etc. — surface a 503 rather
        # than a raw 500 traceback.
        logger.error("loan_support_failed", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="loan-support generation failed",
        ) from exc
