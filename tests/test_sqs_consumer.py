"""Tests for the SQS consumer dispatch + redelivery-drop behaviour."""

from __future__ import annotations

from app.core.config import Settings
from app.services.sqs_consumer import SqsConsumer
from app.services.sqs_gateway import InMemorySqsGateway


def _settings(**over: object) -> Settings:
    base: dict[str, object] = {
        "sqs_max_messages": 10,
        "sqs_wait_time_seconds": 0,
        "sqs_visibility_timeout_seconds": 30,
        "sqs_max_receive_count": 3,
    }
    base.update(over)
    return Settings(_env_file=None, **base)


async def test_consumer_dispatches_and_deletes() -> None:
    gateway = InMemorySqsGateway()
    await gateway.send("Q", {"userPhoneNumber": "9198", "userResponse": "hi"})

    seen: list[dict] = []

    async def handler(body: dict) -> None:
        seen.append(body)

    consumer = SqsConsumer(gateway, _settings(), "Q", handler, label="t")
    processed = await consumer.poll_once()

    assert processed == 1
    assert seen == [{"userPhoneNumber": "9198", "userResponse": "hi"}]
    # deleted after success -> nothing left
    assert gateway.published("Q") == []


async def test_handler_error_leaves_message_for_redelivery() -> None:
    gateway = InMemorySqsGateway()
    await gateway.send("Q", {"bad": "data"})

    async def failing_handler(body: dict) -> None:
        raise ValueError("boom")

    consumer = SqsConsumer(gateway, _settings(), "Q", failing_handler, label="t")
    await consumer.poll_once()

    # not deleted -> still present for retry
    assert gateway.published("Q") == [{"bad": "data"}]


async def test_failing_message_dropped_after_max_receive_count() -> None:
    gateway = InMemorySqsGateway()
    await gateway.send("Q", {"x": 1})

    calls: list[dict] = []

    async def failing_handler(body: dict) -> None:
        calls.append(body)
        raise ValueError("boom")

    consumer = SqsConsumer(
        gateway, _settings(sqs_max_receive_count=2), "Q", failing_handler, label="t"
    )
    # rc=1 (handle, fail), rc=2 (handle, fail), rc=3 (>2 -> drop, no handle)
    for _ in range(5):
        if await consumer.poll_once() == 0:
            break

    assert calls == [{"x": 1}, {"x": 1}]  # handled twice, then dropped without handling
    assert gateway.published("Q") == []  # dropped on the 3rd receive
