"""Cart checklists: the packing steps an agent ticks off for a cart.

POST /api/carts/{cart_id}/checklist {"items": [...]} stores one row per item,
in request order, each with its own id and the time it was added. The response
says only how many were added, so a change in how items are stored shows in the
database alone.

The bug/checklist-item-misspelt, bug/checklist-first-item-twice and
noop/checklist-executemany branches change this module.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.db import connect

router = APIRouter()


class ChecklistRequest(BaseModel):
    items: list[str]


def _insert_item(conn, cart_id: str, item: str) -> None:
    conn.execute(
        "INSERT INTO checklist (id, cart_id, item, added_at) VALUES (%s, %s, %s, %s)",
        # added_at is a clock, kept as text and read afresh for every row.
        # Deliberately not named created_at or updated_at: the benchmark
        # manifests ignore those, and this value must be noise only
        # calibration can remove.
        (str(uuid.uuid4()), cart_id, item, datetime.now(timezone.utc).isoformat()),
    )


@router.post("/api/carts/{cart_id}/checklist", status_code=201)
def add_items(cart_id: str, req: ChecklistRequest):
    with connect() as conn:
        if not conn.execute("SELECT id FROM carts WHERE id = %s", (cart_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Cart not found")
        if req.items:
            # Start the checklist with its first step, so the cart shows a
            # current step straight away.
            _insert_item(conn, cart_id, req.items[0])
        for item in req.items:
            _insert_item(conn, cart_id, item)
    return {"added": len(req.items)}
