"""Background SQS consumers for inbound delivery reports and user replies.

Each consumer long-polls a single DEDICATED queue, dispatches the parsed body to
an async handler, deletes on success, and drops a message after
``sqs_max_receive_count`` redeliveries (the redelivery guard SQS otherwise gave
us implicitly). Handler errors leave the message for redelivery.

Safety: only ever point a consumer at a queue this service exclusively owns.
"""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable

from app.core.config import Settings
from app.core.logging import get_logger
from app.services.sqs_gateway import SqsGateway

logger = get_logger(__name__)

Handler = Callable[[dict], Awaitable[None]]


class SqsConsumer:
    """Long-polls one queue and dispatches messages to a handler."""

    def __init__(
        self,
        gateway: SqsGateway,
        settings: Settings,
        queue_name: str,
        handler: Handler,
        label: str,
    ) -> None:
        self._gateway = gateway
        self._settings = settings
        self._queue_name = queue_name
        self._handler = handler
        self._label = label
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name=f"sqs-{self._label}")
        logger.info("consumer_started", label=self._label, queue=self._queue_name)

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop.set()
        try:
            await self._task
        finally:
            self._task = None
            logger.info("consumer_stopped", label=self._label)

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.poll_once()
            except Exception as exc:  # transport/unexpected: back off, keep running
                logger.error(
                    "consumer_poll_error", label=self._label, error=str(exc)
                )
                await self._sleep(5)

    async def poll_once(self) -> int:
        """Receive and process one batch; returns the number of messages seen."""

        messages = await self._gateway.receive(
            self._queue_name,
            max_messages=self._settings.sqs_max_messages,
            wait_seconds=self._settings.sqs_wait_time_seconds,
            visibility_timeout=self._settings.sqs_visibility_timeout_seconds,
        )
        for message in messages:
            if self._stop.is_set():
                break
            if message.receive_count > self._settings.sqs_max_receive_count:
                logger.warning(
                    "consumer_dropping_message",
                    label=self._label,
                    receive_count=message.receive_count,
                )
                await self._safe_delete(message.receipt_handle)
                continue
            try:
                await self._handler(message.body)
            except Exception as exc:  # leave for redelivery
                logger.error(
                    "consumer_handler_error", label=self._label, error=str(exc)
                )
                continue
            await self._safe_delete(message.receipt_handle)
        return len(messages)

    async def _safe_delete(self, receipt_handle: str) -> None:
        try:
            await self._gateway.delete(self._queue_name, receipt_handle)
        except Exception as exc:  # pragma: no cover - defensive
            logger.error("consumer_delete_error", label=self._label, error=str(exc))

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass


class ConsumerManager:
    """Starts and stops a set of consumers together."""

    def __init__(self, consumers: list[SqsConsumer]) -> None:
        self._consumers = consumers

    def start(self) -> None:
        for consumer in self._consumers:
            consumer.start()

    async def stop(self) -> None:
        for consumer in self._consumers:
            await consumer.stop()
