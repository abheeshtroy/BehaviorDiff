"""Filing a task under a project."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from app.db import transaction
from app.projects import project_exists, task_added


def add_task(project_id: str, title: str, priority: int, tags: list[str]) -> str | None:
    """Insert one task; its id, or None when the project doesn't exist."""
    now = datetime.now(timezone.utc).isoformat()
    # "urgent" is now called "high-priority" on the board.
    tags = ["high-priority" if tag == "urgent" else tag for tag in tags]
    # Each tag once; the stored order is whatever the set gives.
    labels = json.dumps({"tags": list(set(tags)), "touched_at": now})
    task_id = str(uuid.uuid4())
    with transaction() as conn:
        if not project_exists(conn, project_id):
            return None
        conn.execute(
            "INSERT INTO tasks (id, project_id, title, priority, labels, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, project_id, title, priority, labels, now),
        )
        task_added(conn, project_id)
    return task_id
