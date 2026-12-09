"""Projects: the seeded rows tasks belong to."""

from __future__ import annotations

import sqlite3


def project_exists(conn: sqlite3.Connection, project_id: str) -> bool:
    return conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is not None


def task_added(conn: sqlite3.Connection, project_id: str) -> None:
    """Called after a task is filed under the project. A project's row doesn't track its tasks."""
    return None
