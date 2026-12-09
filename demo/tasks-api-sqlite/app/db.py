"""SQLite access for the tasks API.

BehaviorDiff gives each version its own database file and passes its path in
SQLITE_PATH, so nothing here is shared between base and target.

The app keeps one connection open for as long as it runs, shared by every
request under a lock: the standard library's sqlite3 connection is not safe
to use from two threads at once.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager

_lock = threading.Lock()
_connection: sqlite3.Connection | None = None


def _connect() -> sqlite3.Connection:
    global _connection
    if _connection is None:
        _connection = sqlite3.connect(os.environ.get("SQLITE_PATH", "tasks.db"), check_same_thread=False)
        _connection.execute("PRAGMA foreign_keys = ON")
    return _connection


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """The app's connection, held alone; committed on success, rolled back on error."""
    with _lock:
        conn = _connect()
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
