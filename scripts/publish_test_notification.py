"""Publish a single template notification to the common queue (manual testing).

Reads AWS/SQS settings from the environment / .env and publishes one
NotificationRequest so you can smoke-test the send path without writing a
producer.

Usage:
    python scripts/publish_test_notification.py <phone> <notificationName> [key=value ...]

Example:
    python scripts/publish_test_notification.py 917027551702 OTP_LOGIN otp=123456 name=Aditya
"""

from __future__ import annotations

import asyncio
import os
import sys

# Allow running directly (python scripts/publish_test_notification.py) by putting
# the project root on the path.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.config import get_settings
from app.models.notification import NotificationRequest
from app.services.notification_publisher import NotificationPublisher
from app.services.sqs_gateway import Boto3SqsGateway


async def _main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2

    phone = "".join(ch for ch in sys.argv[1] if ch.isdigit())
    notification_name = sys.argv[2]
    params: dict[str, str] = {}
    for pair in sys.argv[3:]:
        if "=" in pair:
            key, value = pair.split("=", 1)
            params[key] = value

    settings = get_settings()
    gateway = Boto3SqsGateway(settings)
    publisher = NotificationPublisher(gateway, settings)

    request = NotificationRequest(
        phone_number=phone, notification_name=notification_name, params=params
    )
    print(
        f"Publishing to {settings.queue_notification_common}: "
        f"{request.model_dump(by_alias=True, exclude_none=True)}"
    )
    await publisher.send_template(request)
    print("Published.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
