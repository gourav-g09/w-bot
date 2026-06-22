"""Conversation router — the top-level state machine.

Default state is MAIN_MENU: greet and ask what the user needs. Based on the reply
we route to SURVEY_FILL (loan application) or AI_SUPPORT (FAQ help) and save that
state on the session. The user can return to the menu anytime ("menu" / "back").
"""

from __future__ import annotations

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.models.session import ConversationState, Session
from app.services.intent import IntentClassifier
from app.services.support import SupportService
from app.services.survey import SurveyService

logger = get_logger(__name__)

MENU_PROMPT = (
    "What would you like to do?\n"
    "• *Apply for a loan* — I'll check your eligibility in ~2 minutes\n"
    "• *AI support* — ask me any question about True Balance\n\n"
    "Just choose with what you need."
)

_EXIT_PHRASES = {"menu", "main menu", "go back", "back", "back to menu", "exit", "home"}


class ConversationRouter:
    """Routes each message to the right flow based on the session's state."""

    def __init__(
        self,
        survey: SurveyService,
        support: SupportService,
        classifier: IntentClassifier,
        settings: Settings | None = None,
    ) -> None:
        self._survey = survey
        self._support = support
        self._classifier = classifier
        self._settings = settings or get_settings()

    async def handle(self, session: Session, user_text: str, is_new_session: bool) -> str:
        # Exit to menu from anywhere.
        if user_text.strip().lower() in _EXIT_PHRASES:
            session.current_state = ConversationState.MAIN_MENU
            session.current_block = None
            logger.info("router_to_menu", user_id=session.user_id, reason="exit")
            return MENU_PROMPT

        # First contact → greet + menu (don't process the kickoff as input).
        # Delivered through the dedicated WA_JOURNEY_FIRST_MENU_EVENT template
        # (welcome header lives in the template; we feed only the menu body),
        # via a one-shot pending_template directive consumed by MessageService.
        if is_new_session:
            session.current_state = ConversationState.MAIN_MENU
            session.pending_template = {
                "notification_name": self._settings.notification_name_first_menu,
                "params": {self._settings.first_menu_body_param: MENU_PROMPT},
            }
            return MENU_PROMPT

        state = session.current_state

        # Mid-survey → survey engine (current_block guards a started survey).
        if state == ConversationState.SURVEY_FILL or session.current_block is not None:
            return await self._survey.handle(session, user_text)

        # In support → answer doubts.
        if state == ConversationState.AI_SUPPORT:
            return await self._support.handle(session, user_text)

        # MAIN_MENU / EVALUATING → route based on the user's choice (LLM-classified).
        intent = await self._classifier.classify(user_text)
        if intent == "survey":
            # Loan intent → hand to the journey, which runs OTP login → KYC gate
            # FIRST; the survey only starts once KYC is AUTHORIZED. RESOLVING is a
            # journey state, so MessageService dispatches the next step to the journey.
            session.current_state = ConversationState.RESOLVING
            logger.info("router_to_loan_journey", user_id=session.user_id)
            return ""  # MessageService replaces this with the journey's first step
        if intent == "support":
            session.current_state = ConversationState.AI_SUPPORT
            logger.info("router_to_support", user_id=session.user_id)
            return self._support.intro()

        # Unclear → re-show the menu.
        return MENU_PROMPT
