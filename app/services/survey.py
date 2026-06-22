"""Survey orchestration: LLM-parse each answer, validate, confirm or re-ask.

Flow per inbound message:
1. First contact → send Block 1 prompt (the trigger message isn't parsed).
2. Otherwise → LLM-extract the current block's params from the user's text,
   validate each (bounds/enum/email), and merge the valid ones into the session.
3. If a *required* param is still missing/invalid → send its fallback prompt
   (re-ask just that field).
4. When the block is complete → confirm what was captured + advance to the next
   block (or the processing message after the last block).
"""

from __future__ import annotations

import re
from typing import Any

from app.core.logging import get_logger
from app.models.session import ConversationState, Session
from app.services.auth_service import AuthService
from app.services.extractor import Extractor
from app.services.order_service import LoanOrderClient
from app.services.survey_schema import BLOCKS, Block, Param, block_by_key

logger = get_logger(__name__)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PROCESSING_MESSAGE = "Thank you. We are now evaluating your loan eligibility. ✅"
RESTART_KEYWORD = "restart survey"
RESTART_HINT = "\n\n_(Type 'restart survey' to start over.)_"

# Shown when the backend accepts the request but *blocks* the application via a
# user-facing alert (e.g. an existing loan, or a policy cooldown like "you can't
# apply for ~30 days"). We surface the backend's own reason plus a friendly
# explanation and a pointer to support.
APPLICATION_RESTRICTED_INTRO = (
    "We couldn't place your loan application right now."
)
APPLICATION_RESTRICTED_BODY = (
    "This usually means you already have a loan in progress with us, or you're "
    "not eligible to apply again yet as per our policy.\n\n"
    "If you have any questions or feel this is a mistake, just type *support* "
    "and I'll help you right away."
)


def _restricted_message(reason: str | None) -> str:
    """Compose the application-restricted reply, embedding the backend reason."""

    parts = [APPLICATION_RESTRICTED_INTRO]
    if reason and reason.strip():
        parts.append(reason.strip())
    parts.append(APPLICATION_RESTRICTED_BODY)
    return "\n\n".join(parts)


class SurveyService:
    """Drives the LLM-parsed survey across the configured blocks."""

    def __init__(
        self,
        extractor: Extractor,
        blocks: list[Block] | None = None,
        order_client: LoanOrderClient | None = None,
        auth_service: AuthService | None = None,
    ) -> None:
        self._extractor = extractor
        self._blocks = blocks if blocks is not None else BLOCKS
        self._order_client = order_client
        self._auth_service = auth_service

    def start(self, session: Session) -> str:
        """Begin the survey at Block 1 and return its prompt.

        Called by the journey once KYC is AUTHORIZED (the survey is gated behind
        KYC). Subsequent answers flow through :meth:`handle`.
        """

        session.current_block = self._blocks[0].key
        session.pending_question = None
        session.current_state = ConversationState.SURVEY_FILL
        return self._ask(self._blocks[0].prompt)

    async def handle(self, session: Session, user_text: str) -> str:
        """Process one user message; return the next message to send."""

        # "restart survey" anytime → clear the JSON and start over at Block 1.
        if RESTART_KEYWORD in user_text.strip().lower():
            session.answers = {}
            session.current_block = self._blocks[0].key
            session.pending_question = None
            session.current_state = ConversationState.SURVEY_FILL
            logger.info("survey_restarted", user_id=session.user_id)
            return self._ask(self._blocks[0].prompt)

        # First contact — start Block 1; the kickoff message isn't an answer.
        if session.current_block is None:
            session.current_block = self._blocks[0].key
            session.pending_question = None
            session.current_state = ConversationState.SURVEY_FILL
            return self._ask(self._blocks[0].prompt)

        block = block_by_key(session.current_block) or self._blocks[0]

        # On a fallback re-ask, focus extraction on the field we asked for, so a
        # terse answer (e.g. "balancehero") maps to that field instead of null.
        focus = next(
            (p for p in block.params if p.name == session.pending_question), None
        )

        # Extract + validate; merge valid values into the session.
        extracted = await self._extractor.extract(block, user_text, focus_param=focus)
        for param in block.params:
            value = self._coerce(param, extracted.get(param.name))
            if value is not None:
                session.answers[param.name] = value
        logger.info(
            "survey_extracted",
            user_id=session.user_id,
            block=block.key,
            focus=session.pending_question,
            captured=[p.name for p in block.params if p.name in session.answers],
        )

        # Re-ask the first required param still missing/invalid (fallback).
        missing = next(
            (p for p in block.params if p.required and p.name not in session.answers),
            None,
        )
        if missing is not None:
            session.pending_question = missing.name  # remember what we're re-asking
            return self._ask(self._fallback_for(missing))

        # Block complete → advance to the next question (next block's prompt opens
        # naturally; no technical "Got it — field=value" echo).
        session.pending_question = None
        nxt = self._next_block(block.key)
        if nxt is None:
            session.current_block = None
            session.current_state = ConversationState.EVALUATING
            logger.info("survey_completed", user_id=session.user_id, answers=session.answers)
            blocked_message = await self._submit_order(session)
            if blocked_message is not None:
                # Backend blocked the application (existing loan / policy cooldown).
                # Stay at the front door so the user can ask for support or retry
                # later, and surface the reason instead of "evaluating your offer".
                return blocked_message
            return PROCESSING_MESSAGE  # final message — no restart hint

        session.current_block = nxt.key
        return self._ask(nxt.prompt)

    async def _submit_order(self, session: Session) -> str | None:
        """Best-effort: POST the loan order. Never breaks the chat reply.

        Returns a ready-to-send message when the backend *blocks* the
        application (existing loan / policy cooldown) so the caller surfaces it;
        returns ``None`` when the order is placed normally or the submit is
        skipped/failed (the journey then drives the next step).
        """

        if self._order_client is None:
            return None

        # Reuse the token already on the session — the WhatsApp-login flow minted
        # wa_token/wa_andid for this session, so re-calling /login/verify here is
        # redundant (and was returning 9000 on stage). Only mint as a last resort
        # when the session carries no usable token at all.
        if not (session.token and session.andid):
            if session.wa_token and session.wa_andid:
                session.token = session.wa_token
                session.andid = session.wa_andid
                session.user_id_external = (
                    session.user_id_external or session.resolved_user_id
                )
                logger.info("order_auth_reused_session_token", user_id=session.user_id)
            elif self._auth_service is not None:
                creds = await self._auth_service.mint(session.user_id)
                if creds:
                    session.token = creds["token"]
                    session.andid = creds["andid"]
                    session.user_id_external = creds.get("userId")
                    logger.info(
                        "auth_minted",
                        user_id=session.user_id,
                        external_id=session.user_id_external,
                    )

        if not (session.token and session.andid):
            logger.warning("order_skipped_no_auth", user_id=session.user_id)
            return None
        try:
            result = await self._order_client.submit(
                session.answers, token=session.token, andid=session.andid
            )
            logger.info("order_submitted", user_id=session.user_id, response=result)
            if isinstance(result, dict) and result.get("result") == "SUCCESS":
                data = result.get("data") if isinstance(result.get("data"), dict) else {}
                alert = data.get("alert") if isinstance(data.get("alert"), dict) else None
                # The HTTP envelope says SUCCESS, but the backend can still BLOCK
                # the application — it signals that with a user-facing ``alert``
                # (e.g. code 50005 "you can't apply for ~30 days") instead of
                # placing the order. Surface that reason and DON'T mark it placed;
                # drop back to the menu so the user can ask for support or retry.
                if alert and (alert.get("message") or alert.get("title")):
                    reason = alert.get("message") or alert.get("title")
                    session.current_state = ConversationState.MAIN_MENU
                    logger.info(
                        "order_restricted",
                        user_id=session.user_id,
                        code=data.get("code"),
                        reason=reason,
                    )
                    return _restricted_message(reason)
                # A clean SUCCESS means the order is placed — the offer is
                # evaluated asynchronously and pushed via the offers callback.
                session.order_placed = True
                logger.info("order_placed", user_id=session.user_id)
        except Exception:  # noqa: BLE001 — order failure must not break the reply
            logger.exception("order_submit_failed", user_id=session.user_id)
        return None

    @staticmethod
    def _ask(message: str) -> str:
        """Append the restart hint to a question/fallback prompt."""

        return f"{message}{RESTART_HINT}"


    @staticmethod
    def _fallback_for(param: Param) -> str:
        """Re-ask text. For enums, list the human options so the user can pick."""

        if param.enum and param.labels:
            options = ", ".join(param.labels.get(v, v) for v in param.enum)
            return f"{param.fallback_prompt}\n\nPlease reply with one of: {options}."
        return param.fallback_prompt

    # --- helpers -----------------------------------------------------------
    def _next_block(self, key: str) -> Block | None:
        keys = [b.key for b in self._blocks]
        idx = keys.index(key)
        return self._blocks[idx + 1] if idx + 1 < len(self._blocks) else None

    @staticmethod
    def _coerce(param: Param, value: Any) -> Any:
        """Validate + normalise an extracted value; return None if invalid."""

        if value is None or value == "":
            return None

        if param.kind == "numeric":
            try:
                num = float(value)
            except (TypeError, ValueError):
                return None
            if param.minimum is not None and num < param.minimum:
                return None
            if param.maximum is not None and num > param.maximum:
                return None
            return int(num) if float(num).is_integer() else num

        if param.kind == "enum":
            candidate = str(value).strip().upper()
            return candidate if param.enum and candidate in param.enum else None

        if param.kind == "email":
            candidate = str(value).strip()
            return candidate if _EMAIL_RE.match(candidate) else None

        # string
        text = str(value).strip()
        if not text:
            return None
        if param.maximum is not None:
            text = text[: int(param.maximum)]
        return text
