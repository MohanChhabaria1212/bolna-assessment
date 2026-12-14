import os

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql+psycopg://postgres:postgres@localhost:5433/calls"
)
LOCK_TIMEOUT_MS = 5000


def create_engine() -> AsyncEngine:
    return create_async_engine(
        DATABASE_URL,
        # Every request runs a single statement, and a single statement is
        # atomic by itself, so each one is committed as it runs: one round
        # trip to the database instead of BEGIN, statement, COMMIT.
        isolation_level="AUTOCOMMIT",
        connect_args={
            # timezone: UTC session so timestamps are returned the same way
            # everywhere.
            # lock_timeout: a request waiting for a call's row lock gives up
            # after 5 seconds instead of waiting forever behind a stuck one.
            # It fails with a 500, the provider retries, and the retry is safe.
            "options": f"-c timezone=UTC -c lock_timeout={LOCK_TIMEOUT_MS}"
        },
    )
