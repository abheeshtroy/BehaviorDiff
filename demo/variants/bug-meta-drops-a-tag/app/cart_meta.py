"""Cart metadata: a cart's status and tags, kept as one JSON document.

PUT /api/carts/{cart_id}/meta replaces the cart's metadata. Tags are a set:
sending one twice stores it once, and the stored list has no meaningful order.

The bug/meta-status-overwritten, bug/meta-drops-a-tag, bug/meta-renames-a-tag
and noop/meta-sorted-tags branches change this module.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.db import connect

router = APIRouter()


class MetaRequest(BaseModel):
    tags: list[str]
    status: str


# The storefront sends this as a stand-in when the shopper has not picked a
# delivery option yet; it is not a real tag.
PLACEHOLDER_TAG = "express"


@router.put("/api/carts/{cart_id}/meta")
def put_meta(cart_id: str, req: MetaRequest):
    meta = {
        "status": req.status,
        # A set drops repeats; its iteration order changes from one process to
        # the next (string hashing is randomized per start), so the stored
        # list's order does too.
        "tags": [tag for tag in set(req.tags) if tag != PLACEHOLDER_TAG],
        # When the metadata was last written. Deliberately not named
        # created_at or updated_at: the benchmark manifests ignore those, and
        # this clock value must be noise only calibration can remove.
        "touched_at": datetime.now(timezone.utc).isoformat(),
    }
    with connect() as conn:
        if not conn.execute("SELECT id FROM carts WHERE id = %s", (cart_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Cart not found")
        conn.execute(
            "INSERT INTO cart_meta (cart_id, meta) VALUES (%s, %s::jsonb) "
            "ON CONFLICT (cart_id) DO UPDATE SET meta = EXCLUDED.meta",
            (cart_id, json.dumps(meta)),
        )
    return {"cart_id": cart_id}
