"""Retry SQLite lock errors for a bounded time."""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from django.db import connection
from django.db.utils import OperationalError

SQLITE_LOCK_BUSY_TIMEOUT_MS = 100
SQLITE_LOCK_RETRY_BUDGET_S = 5.0
SQLITE_LOCK_RETRY_DELAY_S = 0.05
SQLITE_LOCK_RETRY_MAX_ATTEMPTS = 60


def retry_on_sqlite_lock[ResultT](operation: Callable[[], ResultT]) -> ResultT:
    """Run ``operation``, retrying SQLite lock errors for up to five seconds.

    A location-request writer reservation can make another connection fail
    immediately with ``database table is locked``. The caller retries outside
    any request lock so the reservation can finish and the write can proceed.
    Non-lock database errors are raised on the first attempt.
    """
    deadline = time.monotonic() + SQLITE_LOCK_RETRY_BUDGET_S
    last_lock_error: OperationalError | None = None
    for attempt in range(1, SQLITE_LOCK_RETRY_MAX_ATTEMPTS + 1):
        if attempt > 1 and time.monotonic() >= deadline:
            if last_lock_error is None:
                raise RuntimeError("SQLite lock retry finished without a result")
            raise last_lock_error
        try:
            return operation()
        except OperationalError as exc:
            remaining_s = deadline - time.monotonic()
            if not sqlite_database_locked(exc) or attempt == SQLITE_LOCK_RETRY_MAX_ATTEMPTS or remaining_s <= 0:
                raise
            last_lock_error = exc
            time.sleep(min(SQLITE_LOCK_RETRY_DELAY_S * attempt, remaining_s))
    raise RuntimeError("SQLite lock retry finished without a result")


def sqlite_database_locked(exc: OperationalError) -> bool:
    """Return whether ``exc`` is SQLite lock contention."""
    message = str(exc).lower()
    return "database is locked" in message or "database table is locked" in message


@contextmanager
def sqlite_short_busy_timeout() -> Iterator[None]:
    """Keep a SQLite lock wait short, then restore the previous busy timeout.

    File-backed SQLite waits for the connection busy timeout when another
    writer holds the database. A caller that also holds the request lock
    must not sit on the default wait, or unrelated request-location calls
    stall until that timeout expires.
    """
    if connection.vendor != "sqlite":
        yield
        return
    previous_timeout_ms = _sqlite_busy_timeout_ms()
    _set_sqlite_busy_timeout_ms(SQLITE_LOCK_BUSY_TIMEOUT_MS)
    try:
        yield
    finally:
        _set_sqlite_busy_timeout_ms(previous_timeout_ms)


def _set_sqlite_busy_timeout_ms(timeout_ms: int) -> None:
    """Set this connection's SQLite busy timeout in milliseconds."""
    with connection.cursor() as cursor:
        cursor.execute(f"PRAGMA busy_timeout = {int(timeout_ms)}")


def _sqlite_busy_timeout_ms() -> int:
    """Return this connection's SQLite busy timeout in milliseconds."""
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA busy_timeout")
        row = cursor.fetchone()
    if row is None:
        msg = "Expected PRAGMA busy_timeout to return a row, got none"
        raise RuntimeError(msg)
    return int(row[0])
