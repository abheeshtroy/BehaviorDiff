"""MySQL access for the stock API.

BehaviorDiff gives each version its own MySQL database and passes its address in
the MYSQL_* environment variables, so nothing here is shared between base and
target.
"""

from __future__ import annotations

import os

import pymysql


def connect() -> pymysql.connections.Connection:
    """Open a connection. Used as a context manager, it closes on exit."""
    return pymysql.connect(
        host=os.environ.get("MYSQL_HOST", "localhost"),
        port=int(os.environ.get("MYSQL_PORT", "3306")),
        user=os.environ.get("MYSQL_USER", "stock"),
        password=os.environ.get("MYSQL_PASSWORD", "stock"),
        database=os.environ.get("MYSQL_DATABASE", "stock"),
    )
