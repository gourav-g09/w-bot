"""Consume one batch from the dedicated user-response queue (manual receive test).

Long-polls STAGE_USER_RESPONSE_QUEUE (settings.queue_user_response), prints each
message (raw envelope + parsed UserReply), and deletes it.

Reads ONLY this service's dedicated queue — never the shared *_TO_LMS queues.

Usage:
    python scripts/consume_once.py          # consume + delete
    python scripts/consume_once.py --peek   # print without deleting
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.config import get_settings
from app.models.notification import UserReply
from app.services.message_service import decode_envelope
from app.services.sqs_gateway import Boto3SqsGateway


async def _main() -> int:
    peek = "--peek" in sys.argv
    settings = get_settings()
    gateway = Boto3SqsGateway(settings)
    queue = settings.queue_user_response

    print(
        f"polling {queue} (region {settings.aws_region}, "
        f"long-poll {settings.sqs_wait_time_seconds}s)..."
    )
    messages = await gateway.receive(
        queue,
        max_messages=settings.sqs_max_messages,
        wait_seconds=settings.sqs_wait_time_seconds,
        visibility_timeout=settings.sqs_visibility_timeout_seconds,
    )

    if not messages:
        print("no messages on the queue.")
        return 0

    for msg in messages:
        print("\nraw body:", json.dumps(msg.body))
        try:
            data = decode_envelope(msg.body)
            reply = UserReply.model_validate(data)
            print(
                f"parsed UserReply -> phone={reply.user_phone_number!r} "
                f"response={reply.user_response!r}"
            )
        except Exception as exc:  # noqa: BLE001 - surface parse issues in the test
            print("parse error:", exc)
        if not peek:
            await gateway.delete(queue, msg.receipt_handle)
            print("deleted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
