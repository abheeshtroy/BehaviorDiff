"""tasks-api: the smallest SQLite-backed app the BehaviorDiff demo needs.

Filing a task inserts one row into tasks, under a seeded project. The task's
labels are a JSON column: its tags, and when they were last touched.
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from app.tasks import add_task

app = FastAPI(title="tasks-api")


class TaskRequest(BaseModel):
    title: str
    priority: int
    tags: list[str] = []


@app.get("/health")
def health() -> dict[str, bool]:
    return {"ok": True}


@app.post("/api/projects/{project_id}/tasks", status_code=201)
def create_task(project_id: str, request: TaskRequest) -> dict[str, str]:
    task_id = add_task(project_id, request.title, request.priority, request.tags)
    if task_id is None:
        raise HTTPException(status_code=404, detail="no such project")
    return {"task_id": task_id}
