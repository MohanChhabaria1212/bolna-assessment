"""All database reads and writes."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Call, Event
from app.schemas import EventIn


async def save_event(session: AsyncSession, event: EventIn) -> bool:
    """Store the event and update its call. Returns False for a duplicate.

    Everything runs in one transaction that holds a row lock on the call, so
    two webhooks for the same call are processed one after the other, never
    at the same time.
    """
    status = event.status.value

    # 1. Make sure the call row exists. SELECT ... FOR UPDATE can only lock a
    #    row that is there, so the first event of a call creates it. If two
    #    "first events" race, the second waits on the primary key and then
    #    does nothing.
    await session.execute(
        insert(Call)
        .values(
            call_id=event.call_id,
            status=status,
            status_timestamp=event.timestamp,
            status_event_id=event.event_id,
        )
        .on_conflict_do_nothing(index_elements=[Call.call_id])
    )

    # 2. Lock the call: SELECT ... FOR UPDATE. Any other request for this
    #    call waits here until we commit, then reads the committed row.
    call = await session.get(Call, event.call_id, with_for_update=True)

    # 3. Store the event. A repeated event_id hits the primary key and
    #    inserts nothing: it is a duplicate, so undo step 1 and stop.
    new_event_id = await session.scalar(
        insert(Event)
        .values(
            event_id=event.event_id,
            call_id=event.call_id,
            status=status,
            timestamp=event.timestamp,
            event_metadata=event.metadata,
        )
        .on_conflict_do_nothing(index_elements=[Event.event_id])
        .returning(Event.event_id)
    )
    if new_event_id is None:
        await session.rollback()
        return False

    # 4. Move the call to this event's status, if the event wins.
    call.apply_event(event.event_id, status, event.timestamp)

    await session.commit()
    return True


async def get_call(session: AsyncSession, call_id: str) -> Call | None:
    return await session.get(Call, call_id)


async def get_events(session: AsyncSession, call_id: str) -> list[Event]:
    result = await session.scalars(
        select(Event)
        .where(Event.call_id == call_id)
        .order_by(Event.timestamp, Event.event_id)
    )
    return list(result)
