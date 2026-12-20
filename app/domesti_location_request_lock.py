"""Process-wide lock for domesti-bot location-request database work."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from django.db import connection


def domesti_location_request_lock() -> threading.RLock:
    """Serialize location-request HTTP handling and each job's database work."""
    return _domesti_location_request_lock


@contextmanager
def sqlite_domesti_location_request_lock() -> Iterator[None]:
    """Take the request lock only when SQLite table locks can block these writes.

    PostgreSQL locks the config row, so device and location writes can proceed
    without waiting for an unrelated location-request transaction.
    """
    if connection.vendor != "sqlite":
        yield
        return
    with _domesti_location_request_lock:
        yield


_domesti_location_request_lock = threading.RLock()
