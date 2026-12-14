"""Database tables, as SQLAlchemy models, and the call status lifecycle."""

from datetime import datetime
from enum import Enum
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class CallStatus(str, Enum):
    INITIATED = "initiated"
    RINGING = "ringing"
    IN_PROGRESS = "in-progress"
    FAILED = "failed"
    COMPLETED = "completed"


# The only place the lifecycle order is defined. A call's status is the
# highest-ranked status among the events received for it, so arrival order
# never matters. "completed" outranks "failed": if a provider reports both,
# we trust "completed".
STATUS_RANK = {
    "initiated": 1,
    "ringing": 2,
    "in-progress": 3,
    "failed": 4,
    "completed": 5,
}

FINAL_STATUSES = {"failed", "completed"}


class Base(DeclarativeBase):
    pass


class Call(Base):
    """One row per call: its current status."""

    __tablename__ = "calls"

    call_id: Mapped[str] = mapped_column(String, primary_key=True)
    status: Mapped[str] = mapped_column(String)
    # Provider timestamp and id of the event that set the current status.
    status_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status_event_id: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    def apply_event(self, event_id: str, status: str, timestamp: datetime) -> None:
        """Move the call to the event's status, if the event wins.

        A higher-ranked status wins. For the same status the earlier provider
        timestamp wins, and event_id breaks an exact tie. Because of these
        rules the call ends up the same whatever order its events arrive in.
        """
        new_rank = STATUS_RANK[status]
        current_rank = STATUS_RANK[self.status]

        if new_rank > current_rank:
            event_wins = True
        elif new_rank < current_rank:
            event_wins = False
        else:
            event_wins = (timestamp, event_id) < (
                self.status_timestamp,
                self.status_event_id,
            )

        if event_wins:
            self.status = status
            self.status_timestamp = timestamp
            self.status_event_id = event_id


class Event(Base):
    """One row per distinct event received. Rows are never changed.

    The primary key on event_id is what makes duplicate deliveries harmless.
    """

    __tablename__ = "call_events"
    __table_args__ = (Index("call_events_call_id_idx", "call_id", "timestamp"),)

    event_id: Mapped[str] = mapped_column(String, primary_key=True)
    call_id: Mapped[str] = mapped_column(ForeignKey("calls.call_id"))
    status: Mapped[str] = mapped_column(String)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # The column is called "metadata"; the attribute cannot be, because
    # SQLAlchemy reserves that name on model classes.
    event_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, server_default="{}"
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
