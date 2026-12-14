"""Request and response bodies of the API."""

from typing import Any

from pydantic import AwareDatetime, BaseModel, Field

from app.models import CallStatus


class EventIn(BaseModel):
    """The webhook payload."""

    event_id: str = Field(min_length=1, max_length=255)
    call_id: str = Field(min_length=1, max_length=255)
    status: CallStatus  # anything outside the five statuses is a 422
    timestamp: AwareDatetime  # a timestamp without a timezone is rejected
    metadata: dict[str, Any] = Field(default_factory=dict)


class EventSaved(BaseModel):
    event_id: str
    duplicate: bool


class CallOut(BaseModel):
    call_id: str
    status: CallStatus
    status_timestamp: AwareDatetime
    is_final: bool


class EventOut(BaseModel):
    event_id: str
    call_id: str
    status: CallStatus
    timestamp: AwareDatetime
    metadata: dict[str, Any]
    received_at: AwareDatetime
