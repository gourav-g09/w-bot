"""Publishes send requests to the notification service over SQS."""

from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.core.logging import get_logger
from app.models.notification import NotificationRequest, SmsMessage
from app.services.sqs_gateway import SqsGateway

logger = get_logger(__name__)


class NotificationPublisher:
    """Enqueues template / SMS send requests for the Java notification service."""

    def __init__(self, gateway: SqsGateway, settings: Settings) -> None:
        self._gateway = gateway
        self._settings = settings

    async def send_template(self, request: NotificationRequest) -> None:
        """Publish a template send to NOTIFICATION_COMMON_QUEUE (FYNO path)."""

        await self._gateway.send(
            self._settings.queue_notification_common,
            request.model_dump(by_alias=True, exclude_none=True),
        )
        logger.info(
            "notification_published",
            queue=self._settings.queue_notification_common,
            notification_name=request.notification_name,
            phone_number=request.phone_number,
        )

    async def send_template_reply(
        self, phone_number: str, params: dict[str, Any]
    ) -> None:
        """Publish the assistant's reply using the configured reply notification."""

        await self.send_template(
            NotificationRequest(
                phone_number=phone_number,
                notification_name=self._settings.notification_name_reply,
                params=params,
            )
        )

    async def send_offers(self, phone_number: str, body: str) -> None:
        """Publish the loan-offers message via the WA_JOURNEY_OFFERS_EVENT template.

        The formatted offers list rides in the template's body param.
        """

        await self.send_template(
            NotificationRequest(
                phone_number=phone_number,
                notification_name=self._settings.notification_name_offers,
                params={self._settings.offers_body_param: body},
            )
        )

    async def send_sms(self, message: SmsMessage) -> None:
        """Publish a free-text SMS send to SMS_COMMON_QUEUE (SMS vendor path)."""

        await self._gateway.send(
            self._settings.queue_sms_common,
            message.model_dump(by_alias=True, exclude_none=True),
        )
        logger.info(
            "sms_published",
            queue=self._settings.queue_sms_common,
            phone_number=message.phone_number,
        )
