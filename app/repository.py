"""All database reads and writes."""

from sqlalchemy import bindparam, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import STATUS_RANK, Call, Event
from app.schemas import EventIn

# Saving an event is ONE statement, so it is atomic: either the event is
# stored and its call is up to date, or nothing changed.
#
# 1. new_event: insert the event. A repeated event_id hits the primary key
#    and inserts nothing, and then step 2 has no row to work with.
# 2. For a new event only, create the call or update it. Postgres locks the
#    call row for the update, so a second request for the same call waits and
#    then compares against the committed row. The row changes only when the
#    new event wins:
#      - a higher-ranked status wins;
#      - for the same status the earlier provider timestamp wins, and
#        event_id breaks an exact tie.
# 3. Return whether the event was new.
SAVE_EVENT = text(
    """
    WITH new_event AS (
        INSERT INTO call_events (event_id, call_id, status, "timestamp", metadata)
        VALUES (:event_id, :call_id, :status, :timestamp, :metadata)
        ON CONFLICT (event_id) DO NOTHING
        RETURNING event_id, call_id, status, "timestamp"
    ),
    saved_call AS (
        INSERT INTO calls
            (call_id, status, status_rank, status_timestamp, status_event_id)
        SELECT call_id, status, CAST(:status_rank AS smallint), "timestamp", event_id
        FROM new_event
        ON CONFLICT (call_id) DO UPDATE
        SET status           = EXCLUDED.status,
            status_rank      = EXCLUDED.status_rank,
            status_timestamp = EXCLUDED.status_timestamp,
            status_event_id  = EXCLUDED.status_event_id,
            updated_at       = now()
        WHERE EXCLUDED.status_rank > calls.status_rank
           OR (EXCLUDED.status_rank = calls.status_rank
               AND (EXCLUDED.status_timestamp, EXCLUDED.status_event_id)
                 < (calls.status_timestamp, calls.status_event_id))
    )
    SELECT EXISTS (SELECT 1 FROM new_event) AS is_new
    """
).bindparams(bindparam("metadata", type_=JSONB))


async def save_event(session: AsyncSession, event: EventIn) -> bool:
    """Store the event and update its call. Returns False for a duplicate."""
    status = event.status.value
    result = await session.execute(
        SAVE_EVENT,
        {
            "event_id": event.event_id,
            "call_id": event.call_id,
            "status": status,
            "status_rank": STATUS_RANK[status],
            "timestamp": event.timestamp,
            "metadata": event.metadata,
        },
    )
    return result.scalar_one()


async def get_call(session: AsyncSession, call_id: str) -> Call | None:
    return await session.get(Call, call_id)


async def get_events(session: AsyncSession, call_id: str) -> list[Event]:
    result = await session.scalars(
        select(Event)
        .where(Event.call_id == call_id)
        .order_by(Event.timestamp, Event.event_id)
    )
    return list(result)
