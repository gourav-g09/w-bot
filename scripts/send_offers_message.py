"""Build the offers message for a phone and PUBLISH it to WhatsApp (stage).

Mints auth → fetches offers → renders the message → publishes to
NOTIFICATION_COMMON_QUEUE so the Java service + FYNO deliver it to the user's
WhatsApp. This actually sends a message.

    python scripts/send_offers_message.py                # default phone
    python scripts/send_offers_message.py 7027551702
"""

from __future__ import annotations

import asyncio
import sys

from app.core.config import get_settings
from app.models.session import Session
from app.services.auth_service import AuthService
from app.services.notification_publisher import NotificationPublisher
from app.services.offers_service import OffersService
from app.services.sqs_gateway import Boto3SqsGateway

DEFAULT_PHONE = "7027551702"


async def main() -> int:
    phone = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PHONE
    settings = get_settings()

    creds = await AuthService(settings).mint(phone)
    if not creds:
        print("❌ mint failed."); return 1
    session = Session(user_id=phone, token=creds["token"], andid=creds["andid"],
                      user_id_external=creds["userId"])

    message = await OffersService(settings).build_offers_message(session)
    print("=== message to send ===\n")
    print(message)
    print("\n=======================")

    publisher = NotificationPublisher(Boto3SqsGateway(settings), settings)
    await publisher.send_template_reply(phone, {"message": message})
    print(f"\n✅ published to {settings.queue_notification_common} "
          f"(notification={settings.notification_name_reply}, phone={phone})")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
