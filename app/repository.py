"""All database reads and writes."""

from sqlalchemy import SmallInteger, and_, exists, func, literal, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import STATUS_RANK, Call, Event
from app.schemas import EventIn


async def save_event(session: AsyncSession, event: EventIn) -> bool:
    """Store the event and update its call. Returns False for a duplicate.

    The three steps below are sent to Postgres as ONE statement, so saving an
    event is atomic: either the event is stored and its call is up to date,
    or nothing changed.
    """
    status = event.status.value

    # 1. Insert the event. A repeated event_id hits the primary key and
    #    inserts nothing, and then step 2 has no row to work with.
    new_event = (
        insert(Event)
        .values(
            event_id=event.event_id,
            call_id=event.call_id,
            status=status,
            timestamp=event.timestamp,
            event_metadata=event.metadata,
        )
        .on_conflict_do_nothing(index_elements=[Event.event_id])
        .returning(Event.event_id, Event.call_id, Event.status, Event.timestamp)
        .cte("new_event")
    )

    # 2. For a new event only, create the call or update it. Postgres locks
    #    the call row for the update, so a second request for the same call
    #    waits and then compares against the committed row. The row changes
    #    only when the new event wins:
    #      - a higher-ranked status wins;
    #      - for the same status the earlier provider timestamp wins, and
    #        event_id breaks an exact tie.
    create_call = insert(Call).from_select(
        ["call_id", "status", "status_rank", "status_timestamp", "status_event_id"],
        select(
            new_event.c.call_id,
            new_event.c.status,
            literal(STATUS_RANK[status], SmallInteger),
            new_event.c.timestamp,
            new_event.c.event_id,
        ),
    )
    new = create_call.excluded  # the row this event is trying to write
    new_event_wins = or_(
        new.status_rank > Call.status_rank,
        and_(
            new.status_rank == Call.status_rank,
            tuple_(new.status_timestamp, new.status_event_id)
            < tuple_(Call.status_timestamp, Call.status_event_id),
        ),
    )
    saved_call = create_call.on_conflict_do_update(
        index_elements=[Call.call_id],
        set_={
            "status": new.status,
            "status_rank": new.status_rank,
            "status_timestamp": new.status_timestamp,
            "status_event_id": new.status_event_id,
            "updated_at": func.now(),
        },
        where=new_event_wins,
    ).cte("saved_call")

    # 3. Return whether the event was new.
    is_new = select(exists(select(new_event.c.event_id))).add_cte(saved_call)

    result = await session.execute(is_new)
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
