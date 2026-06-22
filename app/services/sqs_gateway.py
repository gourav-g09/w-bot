"""SQS transport abstraction.

``SqsGateway`` is the boundary against AWS SQS. The business layer (publisher,
consumers) depends on this interface, so an in-memory fake can be used in tests
without AWS. ``Boto3SqsGateway`` is the production implementation; boto3 is
synchronous, so its calls are off-loaded to threads to avoid blocking the event
loop.
"""

from __future__ import annotations

import abc
import asyncio
import json
from dataclasses import dataclass
from typing import Any

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)


@dataclass
class ReceivedMessage:
    """A message pulled from a queue."""

    receipt_handle: str
    body: dict[str, Any]
    receive_count: int = 0


class SqsGateway(abc.ABC):
    """Transport contract for sending/receiving SQS messages."""

    @abc.abstractmethod
    async def send(self, queue_name: str, body: dict[str, Any]) -> None: ...

    @abc.abstractmethod
    async def receive(
        self,
        queue_name: str,
        *,
        max_messages: int,
        wait_seconds: int,
        visibility_timeout: int,
    ) -> list[ReceivedMessage]: ...

    @abc.abstractmethod
    async def delete(self, queue_name: str, receipt_handle: str) -> None: ...

    async def close(self) -> None:  # pragma: no cover - default no-op
        return None


class Boto3SqsGateway(SqsGateway):
    """SQS gateway backed by boto3."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: Any = None
        self._urls: dict[str, str] = {}

    def _get_client(self) -> Any:
        if self._client is None:
            import boto3  # imported lazily so tests need not have AWS configured

            self._client = boto3.client("sqs", **self._settings.boto3_client_kwargs())
        return self._client

    async def _queue_url(self, queue_name: str) -> str:
        if queue_name not in self._urls:
            client = self._get_client()
            resp = await asyncio.to_thread(client.get_queue_url, QueueName=queue_name)
            self._urls[queue_name] = resp["QueueUrl"]
        return self._urls[queue_name]

    async def send(self, queue_name: str, body: dict[str, Any]) -> None:
        client = self._get_client()
        url = await self._queue_url(queue_name)
        await asyncio.to_thread(
            client.send_message, QueueUrl=url, MessageBody=json.dumps(body)
        )

    async def receive(
        self,
        queue_name: str,
        *,
        max_messages: int,
        wait_seconds: int,
        visibility_timeout: int,
    ) -> list[ReceivedMessage]:
        client = self._get_client()
        url = await self._queue_url(queue_name)
        resp = await asyncio.to_thread(
            client.receive_message,
            QueueUrl=url,
            MaxNumberOfMessages=max_messages,
            WaitTimeSeconds=wait_seconds,
            VisibilityTimeout=visibility_timeout,
            AttributeNames=["ApproximateReceiveCount"],
        )
        messages: list[ReceivedMessage] = []
        for raw in resp.get("Messages", []):
            try:
                body = json.loads(raw["Body"])
            except (ValueError, KeyError):
                body = {"raw": raw.get("Body")}
            receive_count = int(
                raw.get("Attributes", {}).get("ApproximateReceiveCount", 0)
            )
            messages.append(
                ReceivedMessage(
                    receipt_handle=raw["ReceiptHandle"],
                    body=body,
                    receive_count=receive_count,
                )
            )
        return messages

    async def delete(self, queue_name: str, receipt_handle: str) -> None:
        client = self._get_client()
        url = await self._queue_url(queue_name)
        await asyncio.to_thread(
            client.delete_message, QueueUrl=url, ReceiptHandle=receipt_handle
        )


@dataclass
class _StoredMessage:
    receipt_handle: str
    body: dict[str, Any]
    receive_count: int


class InMemorySqsGateway(SqsGateway):
    """In-memory gateway for tests and local runs without AWS."""

    def __init__(self) -> None:
        self._queues: dict[str, list[_StoredMessage]] = {}
        self._counter = 0

    async def send(self, queue_name: str, body: dict[str, Any]) -> None:
        self._counter += 1
        self._queues.setdefault(queue_name, []).append(
            _StoredMessage(
                receipt_handle=f"rh-{self._counter}", body=body, receive_count=0
            )
        )

    async def receive(
        self,
        queue_name: str,
        *,
        max_messages: int,
        wait_seconds: int,
        visibility_timeout: int,
    ) -> list[ReceivedMessage]:
        stored = self._queues.get(queue_name, [])
        batch = stored[:max_messages]
        out: list[ReceivedMessage] = []
        for msg in batch:
            msg.receive_count += 1
            out.append(
                ReceivedMessage(
                    receipt_handle=msg.receipt_handle,
                    body=msg.body,
                    receive_count=msg.receive_count,
                )
            )
        return out

    async def delete(self, queue_name: str, receipt_handle: str) -> None:
        stored = self._queues.get(queue_name, [])
        self._queues[queue_name] = [
            m for m in stored if m.receipt_handle != receipt_handle
        ]

    # --- test helpers ------------------------------------------------------
    def published(self, queue_name: str) -> list[dict[str, Any]]:
        return [m.body for m in self._queues.get(queue_name, [])]
