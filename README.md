# Call status service

Accepts call status webhooks from telephony providers and returns the current
state of any call. Events can arrive duplicated and out of order; the state
returned is the same whatever order they arrive in and however many times each
one is delivered.

Stack: Python 3.13, FastAPI, PostgreSQL 16, SQLAlchemy 2 (async) on psycopg 3.

## Run it

```bash
docker compose up --build        # API on http://localhost:8000, docs at /docs
```

If port 8000 is taken: `APP_PORT=8001 docker compose up --build`.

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
depends on its unique keys and row locks. The compose database is published on host port 5433 so it cannot collide
with a local Postgres on 5432.

```bash
docker compose up -d --wait db
uv sync
uv run pytest
```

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

Two tables, defined as SQLAlchemy models in `app/models.py`:

- **`call_events`** is an append-only log with one row per distinct event.
  `event_id` is the primary key.
- **`calls`** has one row per call holding its current status. It is a summary
  of `call_events`, kept so that reading a call is a single primary-key lookup.

## How an event is processed

`save_event` in `app/repository.py` runs these steps in one transaction:

1. **Make sure the call row exists** with `INSERT ... ON CONFLICT (call_id) DO
   NOTHING`. A row lock needs a row, so the first event of a call creates it.
2. **Lock the call** with `SELECT ... FOR UPDATE`. Any other request for the
   same call waits here until this one commits, for at most 5 seconds
   (`lock_timeout`).
3. **Record the event** with `INSERT ... ON CONFLICT (event_id) DO NOTHING`.
   If nothing was inserted the event is a duplicate: roll back and stop.
4. **Advance the call** only if the event outranks the stored status
   (`Call.apply_event`), then commit.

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

**Concurrency.** Because of the lock in step 2, two webhooks for the same call
are processed one after the other. The second one compares itself against the
row the first one committed, so a lower-ranked event can never overwrite a
higher-ranked one. Events for different calls do not block each other.

## Assumptions

- **`completed` beats `failed`.** The brief does not say what to do if a
  provider reports both for one call. I rank `completed` higher, so the answer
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

## Tests

`tests/test_calls.py` covers:

- all 120 arrival orders of the five statuses give an identical state;
- a duplicate is stored once and never moves a status back;
- every event delivered four times, shuffled and sent concurrently, gives one
  row per event and the correct state;
- `completed` vs `failed` in both orders, same-status ties, 404s and
  validation.

## With more time

- **Webhook authentication**: verify the provider's signature; the endpoint is
  currently open.
- **Per-provider adapters**: map each provider's payload and status names to
  this model, and namespace `event_id` by provider.
- **Flag anomalies**: record and alert on a repeated `event_id` with a
  different payload, or a call with both `failed` and `completed`.
- **Migrations**: tables are created at startup with `create_all`; Alembic
  would replace that once the schema needs to change.
- **Fewer round trips**: ingestion is four statements per event. The same
  logic fits in one `INSERT ... ON CONFLICT DO UPDATE ... WHERE` statement,
  which takes the same row lock implicitly; I chose the explicit lock because
  it is easier to read and reason about.
- **Rate limiting**: left to the gateway. Rejecting provider webhooks with 429
  only causes retries.
- **Queue in front of ingestion**: acknowledge the webhook quickly and process
  asynchronously, if volume or provider timeouts require it.
- **Operations**: metrics (duplicate rate, late-event rate), structured logs,
  retention or partitioning for `call_events`, pagination on the events
  endpoint.
- **Rebuild job**: recompute `calls` from `call_events`, to verify or repair
  the summary table.
