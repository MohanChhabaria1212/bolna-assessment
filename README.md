# Call status service

Accepts call status webhooks from telephony providers and returns the current
state of any call. Events can arrive duplicated and out of order; the state
returned is the same whatever order they arrive in and however many times each
one is delivered.

Stack: Python 3.13, FastAPI, PostgreSQL 16, SQLAlchemy 2 (async) on psycopg 3,
Alembic for migrations.

## Run it

```bash
docker compose up --build        # API on http://localhost:8000, docs at /docs
```

The container applies the database migrations (`alembic upgrade head`) and
then starts the API. If port 8000 is taken:
`APP_PORT=8001 docker compose up --build`.

```bash
curl -X POST localhost:8000/webhooks/call-events \
  -H 'content-type: application/json' \
  -d '{"event_id":"evt_2","call_id":"call_xyz","status":"completed","timestamp":"2024-01-15T10:30:00Z","metadata":{}}'

curl -X POST localhost:8000/webhooks/call-events \
  -H 'content-type: application/json' \
  -d '{"event_id":"evt_1","call_id":"call_xyz","status":"in-progress","timestamp":"2024-01-15T10:29:00Z","metadata":{}}'

curl localhost:8000/calls/call_xyz
# {"call_id":"call_xyz","status":"completed","status_timestamp":"2024-01-15T10:30:00Z","is_final":true}
```

## Run the tests

The tests run against a real Postgres, because the behaviour under test
depends on its unique keys and row locks. The test run applies the migrations
itself. The compose database is published on host port 5433 so it cannot collide
with a local Postgres on 5432.

```bash
docker compose up -d --wait db
uv sync
uv run pytest
```

## Project layout

| Path | What it holds |
|---|---|
| `app/main.py` | The FastAPI app and its four endpoints |
| `app/schemas.py` | Request and response bodies (Pydantic) |
| `app/models.py` | The two tables (SQLAlchemy) and the status ranks |
| `app/repository.py` | All database reads and writes, including `SAVE_EVENT` |
| `app/db.py` | Database connection settings |
| `alembic/` | Database migrations |
| `tests/test_calls.py` | Tests, run against Postgres |

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/webhooks/call-events` | Accept an event. Returns `200 {"event_id", "duplicate"}`. |
| `GET` | `/calls/{call_id}` | Current state of a call. `404` if no event has been seen for it. |
| `GET` | `/calls/{call_id}/events` | Every distinct event received for the call, by provider timestamp. |
| `GET` | `/health` | Liveness check. |

A duplicate delivery returns `200`, the same as a first delivery. Providers
retry on a non-2xx response, so rejecting a duplicate would only cause more
duplicates. An invalid payload (unknown status, timestamp without a timezone,
empty id) returns `422`.

## Data model

Two tables, defined as SQLAlchemy models in `app/models.py` and created by the
Alembic migration in `alembic/versions/`:

- **`call_events`** is an append-only log with one row per distinct event.
  `event_id` is the primary key.
- **`calls`** has one row per call holding its current status. It is a summary
  of `call_events`, kept so that reading a call is a single primary-key lookup.

Schema changes go through Alembic:

```bash
uv run alembic revision --autogenerate -m "describe the change"
uv run alembic upgrade head
```

## How an event is processed

Saving an event is a single SQL statement (`SAVE_EVENT` in
`app/repository.py`), so it is atomic: either the event is stored and its call
is up to date, or nothing changed. It is also one round trip to the database.
The statement does three things:

1. **Insert the event** with `ON CONFLICT (event_id) DO NOTHING`. A repeated
   `event_id` inserts nothing, and the next step then has nothing to work with.
2. **Create or update the call**, only for a new event:
   `INSERT ... ON CONFLICT (call_id) DO UPDATE ... WHERE <new event wins>`.
3. **Return whether the event was new**, which becomes `duplicate` in the
   response.

**Duplicates.** The primary key on `event_id` decides whether an event is new.
There is no "check, then insert" gap for two simultaneous deliveries to slip
through, and a duplicate changes nothing.

**Out of order.** Statuses have a fixed rank (`app/models.py`):

```
initiated < ringing < in-progress < failed < completed
```

A call's status is the highest-ranked status among its events. A late
`in-progress` after `completed` is recorded in the history but does not move
the call backwards. Arrival order is never used; the provider timestamp is used
only to break a tie between two events with the same status (earliest wins,
then `event_id`), which keeps the reported `status_timestamp` order-independent
too.

**Concurrency.** `ON CONFLICT ... DO UPDATE` locks the call row. If two
webhooks for the same call arrive together, the second waits for the first to
finish and then compares itself against the committed row, so a lower-ranked
event can never overwrite a higher-ranked one. Events for different calls do
not block each other. The wait is capped at 5 seconds (`lock_timeout` in
`app/db.py`); a request that times out fails, the provider retries, and the
retry is safe.

## Assumptions

- **`completed` beats `failed`.** The brief does not say what to do if a
  provider reports both for one call. `completed` ranks higher, so the answer
  is the same whichever arrives first.
- **First payload wins for a repeated `event_id`.** If the same `event_id`
  arrives again with different content, it is treated as a duplicate and
  ignored.
- **No waiting for gaps.** `completed` with no `in-progress` ever received is
  still `completed`.
- **Rank, not timestamp, decides the status.** Provider clocks can be skewed
  and two events can share a timestamp; the lifecycle order cannot be wrong in
  that way.
- **`event_id` is unique across calls and providers.**

## Known limits

- **A lost final event leaves a call in `in-progress`.** The service cannot
  tell "still ongoing" from "the `completed` webhook never arrived". Fixing it
  needs a job that asks the provider about calls that have been open too long.
- **Statuses outside the five are rejected with `422`.** A provider that also
  sends `busy` or `no-answer` would keep retrying those events.
- **A reused `call_id` is treated as the same call** and stays at its earlier
  final status.
- **A null character in an id or in `metadata` is not validated.** Postgres
  cannot store it, so the request is expected to fail with a `500` instead of
  a `422`.
- **`metadata` has no size limit**, and it is returned by the events endpoint
  only, not with the call's state.

## Tests

`tests/test_calls.py` covers:

- all 120 arrival orders of the five statuses give an identical state;
- a duplicate is stored once and never moves a status back;
- every event delivered four times, shuffled and sent concurrently, gives one
  row per event and the correct state;
- a repeated `event_id` with a different payload, or for a different call,
  changes nothing;
- `completed` vs `failed` in both orders, same-status ties, 404s and
  validation.

## With more time

- **Webhook authentication**: verify the provider's signature; the endpoint is
  currently open.
- **Per-provider adapters**: map each provider's payload and status names to
  this model, and namespace `event_id` by provider.
- **Flag anomalies**: record and alert on a repeated `event_id` with a
  different payload, or a call with both `failed` and `completed`.
- **Rate limiting**: left to the gateway. Rejecting provider webhooks with 429
  only causes retries.
- **Queue in front of ingestion**: acknowledge the webhook quickly and process
  asynchronously, if volume or provider timeouts require it.
- **Operations**: metrics (duplicate rate, late-event rate), structured logs,
  retention or partitioning for `call_events`, pagination on the events
  endpoint.
- **Rebuild job**: recompute `calls` from `call_events`, to verify or repair
  the summary table.
