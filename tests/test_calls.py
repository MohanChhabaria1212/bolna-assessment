"""Tests run against a real Postgres (see README), because the behaviour
under test depends on its unique keys and row locks. Every test uses fresh random ids, so nothing
is truncated and tests do not interfere with each other."""

import asyncio
import itertools
import random
import uuid

import httpx
import pytest
from alembic import command
from alembic.config import Config

from app.main import app

LIFECYCLE = [
    ("initiated", "2024-01-15T10:30:00Z"),
    ("ringing", "2024-01-15T10:30:05Z"),
    ("in-progress", "2024-01-15T10:30:12Z"),
    ("failed", "2024-01-15T10:31:00Z"),
    ("completed", "2024-01-15T10:32:00Z"),
]


@pytest.fixture(scope="session", autouse=True)
def migrated_database():
    """Create the tables the same way production does: with the migrations."""
    command.upgrade(Config("alembic.ini"), "head")


@pytest.fixture
async def client():
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def make_events(call_id: str, spec=LIFECYCLE) -> list[dict]:
    return [
        {
            "event_id": new_id("evt"),
            "call_id": call_id,
            "status": status,
            "timestamp": timestamp,
            "metadata": {"n": n},
        }
        for n, (status, timestamp) in enumerate(spec)
    ]


async def post(client, event) -> httpx.Response:
    return await client.post("/webhooks/call-events", json=event)


async def state(client, call_id) -> dict:
    response = await client.get(f"/calls/{call_id}")
    assert response.status_code == 200
    body = response.json()
    body.pop("call_id")
    return body


async def test_in_order_events_advance_the_status(client):
    call_id = new_id("call")
    for event in make_events(call_id, LIFECYCLE[:3]):
        assert (await post(client, event)).status_code == 200
        assert (await state(client, call_id))["status"] == event["status"]

    assert await state(client, call_id) == {
        "status": "in-progress",
        "status_timestamp": "2024-01-15T10:30:12Z",
        "is_final": False,
    }


async def test_completed_before_in_progress_stays_completed(client):
    call_id = new_id("call")
    initiated, ringing, in_progress, _, completed = make_events(call_id)

    for event in (initiated, completed, in_progress, ringing):
        await post(client, event)

    assert await state(client, call_id) == {
        "status": "completed",
        "status_timestamp": "2024-01-15T10:32:00Z",
        "is_final": True,
    }
    # The late events are still kept in the history.
    history = (await client.get(f"/calls/{call_id}/events")).json()
    assert [e["status"] for e in history] == [
        "initiated",
        "ringing",
        "in-progress",
        "completed",
    ]


async def test_duplicate_event_is_stored_once(client):
    call_id = new_id("call")
    event = make_events(call_id, LIFECYCLE[:1])[0]

    first = await post(client, event)
    second = await post(client, event)

    assert first.status_code == second.status_code == 200
    assert first.json()["duplicate"] is False
    assert second.json()["duplicate"] is True
    assert len((await client.get(f"/calls/{call_id}/events")).json()) == 1


async def test_duplicate_of_old_event_does_not_move_status_back(client):
    call_id = new_id("call")
    initiated, _, _, _, completed = make_events(call_id)

    await post(client, initiated)
    await post(client, completed)
    await post(client, initiated)

    assert (await state(client, call_id))["status"] == "completed"


async def test_same_event_id_with_different_payload_keeps_the_first(client):
    call_id = new_id("call")
    event = make_events(call_id, LIFECYCLE[:1])[0]

    await post(client, event)
    response = await post(client, {**event, "status": "completed"})

    assert response.json()["duplicate"] is True
    assert (await state(client, call_id))["status"] == "initiated"


async def test_duplicate_event_id_on_another_call_creates_nothing(client):
    event = make_events(new_id("call"), LIFECYCLE[:1])[0]
    other_call_id = new_id("call")

    await post(client, event)
    response = await post(client, {**event, "call_id": other_call_id})

    assert response.json()["duplicate"] is True
    assert (await client.get(f"/calls/{other_call_id}")).status_code == 404


@pytest.mark.parametrize("order", [("failed", "completed"), ("completed", "failed")])
async def test_completed_wins_over_failed_in_either_order(client, order):
    call_id = new_id("call")
    by_status = {e["status"]: e for e in make_events(call_id)}

    for status in order:
        await post(client, by_status[status])

    assert (await state(client, call_id))["status"] == "completed"


async def test_every_arrival_order_gives_the_same_state(client):
    expected = None
    for order in itertools.permutations(range(len(LIFECYCLE))):
        call_id = new_id("call")
        events = make_events(call_id)
        for i in order:
            await post(client, events[i])

        result = await state(client, call_id)
        expected = expected or result
        assert result == expected, f"arrival order {order} gave {result}"

    assert expected["status"] == "completed"


async def test_same_status_twice_is_order_independent(client):
    # Two distinct events with the same status but different timestamps:
    # the earlier timestamp is reported whichever arrives first.
    spec = [("ringing", "2024-01-15T10:30:09Z"), ("ringing", "2024-01-15T10:30:05Z")]
    results = []
    for order in ((0, 1), (1, 0)):
        call_id = new_id("call")
        events = make_events(call_id, spec)
        for i in order:
            await post(client, events[i])
        results.append(await state(client, call_id))

    assert results[0] == results[1]
    assert results[0]["status_timestamp"] == "2024-01-15T10:30:05Z"


async def test_concurrent_shuffled_duplicated_events(client):
    call_id = new_id("call")
    events = make_events(call_id)
    deliveries = events * 4  # every event delivered four times
    random.shuffle(deliveries)

    responses = await asyncio.gather(*(post(client, e) for e in deliveries))

    assert all(r.status_code == 200 for r in responses)
    assert sum(not r.json()["duplicate"] for r in responses) == len(events)
    assert await state(client, call_id) == {
        "status": "completed",
        "status_timestamp": "2024-01-15T10:32:00Z",
        "is_final": True,
    }
    assert len((await client.get(f"/calls/{call_id}/events")).json()) == len(events)


async def test_unknown_call_returns_404(client):
    assert (await client.get(f"/calls/{new_id('call')}")).status_code == 404
    assert (await client.get(f"/calls/{new_id('call')}/events")).status_code == 404


@pytest.mark.parametrize(
    "change",
    [
        {"status": "exploded"},
        {"timestamp": "2024-01-15T10:30:00"},  # no timezone
        {"timestamp": "not a date"},
        {"event_id": ""},
        {"call_id": ""},
    ],
)
async def test_invalid_payload_is_rejected(client, change):
    event = {**make_events(new_id("call"), LIFECYCLE[:1])[0], **change}
    assert (await post(client, event)).status_code == 422
