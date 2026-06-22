"""SQS message contracts for the notification-service integration.

Outbound (we publish):
* :class:`NotificationRequest` -> NOTIFICATION_COMMON_QUEUE (template via FYNO)
* :class:`SmsMessage`          -> SMS_COMMON_QUEUE (free-text via SMS vendor)

Inbound (we consume, from our DEDICATED queues):
* :class:`UserReply`      -> user replies
* :class:`DeliveryReport` -> delivery status
* :class:`KycStatusEvent` -> backend KYC-status push (proof landed) so we can
  advance the journey without polling

Field aliases match the Java service's JSON exactly (camelCase).
"""

from __future__ import annotations

from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class NotificationRequest(BaseModel):
    """Template send request published to NOTIFICATION_COMMON_QUEUE."""

    model_config = ConfigDict(populate_by_name=True)

    phone_number: str = Field(alias="phoneNumber")
    notification_name: str = Field(alias="notificationName")
    params: dict[str, Any] = Field(default_factory=dict)
    push_id: str | None = Field(default=None, alias="pushId")


class SmsMessage(BaseModel):
    """Free-text SMS send request published to SMS_COMMON_QUEUE (SMS vendor)."""

    model_config = ConfigDict(populate_by_name=True)

    phone_number: str = Field(alias="phoneNumber")
    message: str
    service_id: int | None = Field(default=None, alias="serviceId")
    message_by: str | None = Field(default=None, alias="messageBy")


class UserReply(BaseModel):
    """Inbound user reply consumed from the dedicated user-response queue.

    Accepts the workflow's ``userPhoneNumber``/``userResponse`` keys (and a couple
    of tolerant aliases) so a minor producer naming change doesn't break parsing.
    """

    # coerce_numbers_to_str: a purely numeric WhatsApp reply (e.g. "5000") can
    # arrive JSON-encoded as a number, not a string — coerce it instead of failing.
    model_config = ConfigDict(populate_by_name=True, coerce_numbers_to_str=True)

    user_phone_number: str = Field(
        validation_alias=AliasChoices("userPhoneNumber", "phone", "user_phone_number")
    )
    user_response: str = Field(
        default="",
        validation_alias=AliasChoices("userResponse", "response", "user_response"),
    )
    # Quick-reply button tap: FYNO leaves ``userResponse`` empty and carries the
    # button title here instead (mapped from
    # ``message.interactive.button_reply.title``). Coalesced into ``user_response``
    # below so a tapped button routes exactly like a typed reply.
    button_reply: str = Field(
        default="",
        validation_alias=AliasChoices("buttonReply", "button_reply", "buttonText"),
    )
    # Which FYNO-driven question block this reply answers (e.g. "block1").
    question: str | None = Field(default=None, validation_alias=AliasChoices("question"))

    @model_validator(mode="after")
    def _coalesce_button_reply(self) -> "UserReply":
        # AliasChoices can't fall through an empty string (the key is present,
        # just blank), so pick the button title here when there's no typed text.
        if not self.user_response.strip() and self.button_reply.strip():
            self.user_response = self.button_reply
        return self


class KycStatusEvent(BaseModel):
    """Backend KYC-status change, consumed off the shared user-response queue.

    Tagged ``responseMessageType == "WA_KYC_STATUS"``. The backend publishes this
    the moment a DigiLocker/eKYC proof lands (its server-to-server webhook fires
    ``finishKycProcess``), so the bot can push the next step (e.g. the PAN ask)
    the instant verification completes — no polling, no waiting on a user reply.
    Only ``userPhoneNumber`` is required; the rest are advisory.
    """

    model_config = ConfigDict(populate_by_name=True, coerce_numbers_to_str=True)

    user_phone_number: str = Field(
        validation_alias=AliasChoices("userPhoneNumber", "phone", "user_phone_number")
    )
    kyc_status: str | None = Field(
        default=None, validation_alias=AliasChoices("kycStatus", "status")
    )
    proof_type: str | None = Field(
        default=None, validation_alias=AliasChoices("proofType", "proof")
    )
    sequence_id: str | None = Field(
        default=None, validation_alias=AliasChoices("sequenceId", "sequence_id")
    )


class DeliveryReport(BaseModel):
    """Inbound delivery report consumed from the dedicated delivery queue.

    These are the fields inside the message envelope's ``data`` object:
    ``{phoneNumber, status, customId, requestId, msgId}``.
    """

    model_config = ConfigDict(populate_by_name=True)

    phone_number: str = Field(alias="phoneNumber")
    status: str | None = None
    custom_id: str | None = Field(default=None, alias="customId")
    request_id: str | None = Field(default=None, alias="requestId")
    msg_id: str | None = Field(default=None, alias="msgId")
