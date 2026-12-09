"""Projects: the seeded rows tasks belong to."""

from __future__ import annotations

import sqlite3


def project_exists(conn: sqlite3.Connection, project_id: str) -> bool:
    return conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is not None


def task_added(conn: sqlite3.Connection, project_id: str) -> None:
    """Called after a task is filed under the project: a project with work filed is done being planned."""
    conn.execute("UPDATE projects SET archived = 1 WHERE id = ?", (project_id,))
