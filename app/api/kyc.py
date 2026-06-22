"""KYC web-handoff return endpoint.

After the user completes the Aadhaar step on the hosted DigiLocker page, the
browser is redirected to this endpoint (the ``returnUrl`` we passed to
``POST /digilocker/initialize``). We poll the now-updated KYC status, publish the
next WhatsApp message via SQS (the PAN ask, or the survey once fully verified)
*without* the user having to reply, and render a public page nudging them back to
WhatsApp.

This is the *primary* completion signal; the journey also re-resolves on the
user's next inbound reply, so a missed redirect is self-healing.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse

from app.api.dependencies import get_message_service
from app.core.logging import get_logger
from app.models.session import ConversationState
from app.services.message_service import MessageService

logger = get_logger(__name__)

router = APIRouter(prefix="/kyc", tags=["kyc"])

# Self-contained public page (no external assets) shown after the DigiLocker
# redirect lands. Lightly styled, mobile-first; the user is meant to close it and
# go back to WhatsApp where the next step is already waiting.
_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>True Balance — KYC</title>
<style>
  :root {{ color-scheme: light; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
          background:#f4f6f8; color:#1c2b36; }}
  .card {{ max-width:420px; margin:12vh auto 0; background:#fff; border-radius:16px;
           padding:2.5rem 1.75rem; text-align:center;
           box-shadow:0 10px 30px rgba(0,0,0,.08); }}
  .badge {{ font-size:3rem; line-height:1; }}
  h1 {{ font-size:1.35rem; margin:1rem 0 .5rem; }}
  p {{ font-size:1rem; line-height:1.5; color:#48606f; margin:.25rem 0 0; }}
  .hint {{ margin-top:1.5rem; font-size:.9rem; color:#7a8a96; }}
</style>
</head>
<body>
  <div class="card">
    <div class="badge">{badge}</div>
    <h1>{heading}</h1>
    <p>{body}</p>
    <p class="hint">You can close this tab.</p>
  </div>
</body>
</html>"""


@router.get("/return", response_class=HTMLResponse)
async def kyc_return(
    u: str,
    t: str,
    message_service: MessageService = Depends(get_message_service),
) -> HTMLResponse:
    """DigiLocker return redirect: ``/kyc/return?u=<phone>&t=<token>``."""

    logger.info("kyc_return_received", user_phone=u)
    session = await message_service.resume_after_kyc(u, t)

    if session is None:  # unknown session / token mismatch
        return HTMLResponse(
            _PAGE.format(
                badge="↩️",
                heading="Return to WhatsApp",
                body="Please head back to WhatsApp and reply to continue your loan application.",
            ),
            status_code=400,
        )

    state = session.current_state
    if state == ConversationState.KYC_PAN:
        # Aadhaar is in; the PAN-ask message was just pushed to WhatsApp.
        badge, heading = "✅", "Aadhaar verification complete"
        body = (
            "We've sent the next step — your <b>PAN</b> — on WhatsApp. "
            "Head back there to finish your KYC."
        )
    elif state in (
        ConversationState.KYC_REQUIRED,
        ConversationState.KYC_PENDING,
    ):
        # Webhook hasn't landed the proof yet — we'll pick it up shortly.
        badge, heading = "⏳", "Verification received"
        body = (
            "We're confirming your Aadhaar details. Head back to WhatsApp — "
            "we'll continue there in a moment."
        )
    else:
        # Fully verified (PAN already done) → survey / loan path.
        badge, heading = "✅", "Verification complete"
        body = "Your KYC is verified. Head back to WhatsApp to continue your loan application."

    return HTMLResponse(_PAGE.format(badge=badge, heading=heading, body=body))
