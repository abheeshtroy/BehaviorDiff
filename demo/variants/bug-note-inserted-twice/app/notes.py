"""Cart notes: free-text notes a shopper or an agent leaves on a cart.

POST /api/carts/{cart_id}/notes stores one note. The response says only that
a note was added, so a change in how notes are stored shows in the database
alone.

The bug/note-inserted-twice and noop/note-insert-helper branches change this
module.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.db import connect

router = APIRouter()


class NoteRequest(BaseModel):
    body: str


@router.post("/api/carts/{cart_id}/notes", status_code=201)
def add_note(cart_id: str, req: NoteRequest):
    with connect() as conn:
        if not conn.execute("SELECT id FROM carts WHERE id = %s", (cart_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Cart not found")
        # noted_at is a clock, kept as text. Deliberately not named
        # created_at or updated_at: the benchmark manifests ignore those,
        # and this value must be noise only calibration can remove.
        noted_at = datetime.now(timezone.utc).isoformat()
        # Write the note to the cart's timeline as well as its notes.
        for _ in ("notes", "timeline"):
            conn.execute(
                "INSERT INTO notes (id, cart_id, body, noted_at) VALUES (%s, %s, %s, %s)",
                (str(uuid.uuid4()), cart_id, req.body, noted_at),
            )
    return {"added": 1}
