"""FastAPI dependency providers.

Services are constructed once at startup and stored on ``app.state`` (see
:mod:`app.main`). These provider functions expose them to route handlers via
``Depends`` and keep the handlers free of construction concerns.
"""

from __future__ import annotations

from fastapi import Request

from app.services.message_service import MessageService
from app.services.notification_publisher import NotificationPublisher


def get_publisher(request: Request) -> NotificationPublisher:
    """Return the application-scoped :class:`NotificationPublisher`."""

    return request.app.state.publisher


def get_message_service(request: Request) -> MessageService:
    """Return the application-scoped :class:`MessageService`."""

    return request.app.state.message_service
