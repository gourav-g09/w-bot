"""Tests for the SQS publisher and message contracts."""

from __future__ import annotations

from app.core.config import Settings
from app.models.notification import DeliveryReport, NotificationRequest, UserReply
from app.services.notification_publisher import NotificationPublisher
from app.services.sqs_gateway import InMemorySqsGateway


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        queue_notification_common="NOTIFICATION_COMMON_QUEUE_DEV",
        queue_sms_common="SMS_COMMON_QUEUE_DEV",
        notification_name_reply="WA_REPLY",
    )


async def test_send_template_reply_publishes_expected_payload() -> None:
    gateway = InMemorySqsGateway()
    publisher = NotificationPublisher(gateway, _settings())

    await publisher.send_template_reply("919876543210", {"message": "hi there"})

    published = gateway.published("NOTIFICATION_COMMON_QUEUE_DEV")
    assert published == [
        {
            "phoneNumber": "919876543210",
            "notificationName": "WA_REPLY",
            "params": {"message": "hi there"},
        }
    ]


async def test_send_template_omits_none_push_id() -> None:
    gateway = InMemorySqsGateway()
    publisher = NotificationPublisher(gateway, _settings())

    await publisher.send_template(
        NotificationRequest(
            phone_number="919876543210", notification_name="OTP", params={"otp": "1"}
        )
    )

    body = gateway.published("NOTIFICATION_COMMON_QUEUE_DEV")[0]
    assert "pushId" not in body  # exclude_none keeps the payload clean


def test_inbound_models_parse_camelcase_aliases() -> None:
    reply = UserReply.model_validate(
        {"userPhoneNumber": "919876543210", "userResponse": "YES"}
    )
    assert reply.user_phone_number == "919876543210"
    assert reply.user_response == "YES"

    report = DeliveryReport.model_validate(
        {"phoneNumber": "9999", "status": "DELIVERED", "requestId": "r", "msgId": "m"}
    )
    assert report.status == "DELIVERED"
    assert report.request_id == "r"
    assert report.msg_id == "m"
