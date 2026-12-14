import logging
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app import repository
from app.db import create_engine, create_tables
from app.models import FINAL_STATUSES
from app.schemas import CallOut, EventIn, EventOut, EventSaved

logger = logging.getLogger("call_status")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.engine = create_engine()
    await create_tables(app.state.engine)
    yield
    await app.state.engine.dispose()


app = FastAPI(title="Call status service", lifespan=lifespan)


async def get_session(request: Request):
    """One database session per request."""
    async with AsyncSession(request.app.state.engine) as session:
        yield session


Session = Annotated[AsyncSession, Depends(get_session)]


@app.post("/webhooks/call-events", response_model=EventSaved)
async def receive_event(event: EventIn, session: Session):
    """Accept a call status event.

    A duplicate delivery returns 200 like a first delivery: providers retry
    on anything else, which would only produce more duplicates.
    """
    saved = await repository.save_event(session, event)
    if not saved:
        logger.info("duplicate event ignored: %s", event.event_id)
    return EventSaved(event_id=event.event_id, duplicate=not saved)


@app.get("/calls/{call_id}", response_model=CallOut)
async def get_call(call_id: str, session: Session):
    call = await repository.get_call(session, call_id)
    if call is None:
        raise HTTPException(status_code=404, detail="call not found")
    return CallOut(
        call_id=call.call_id,
        status=call.status,
        status_timestamp=call.status_timestamp,
        is_final=call.status in FINAL_STATUSES,
    )


@app.get("/calls/{call_id}/events", response_model=list[EventOut])
async def get_events(call_id: str, session: Session):
    """Every distinct event received for a call, in provider-timestamp order."""
    events = await repository.get_events(session, call_id)
    if not events:
        raise HTTPException(status_code=404, detail="call not found")
    return [
        EventOut(
            event_id=e.event_id,
            call_id=e.call_id,
            status=e.status,
            timestamp=e.timestamp,
            metadata=e.event_metadata,
            received_at=e.received_at,
        )
        for e in events
    ]


@app.get("/health")
async def health():
    return {"status": "ok"}
