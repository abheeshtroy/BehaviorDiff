"""Store settings: one JSON value per key.

PUT /api/settings/{key} replaces a setting's value with whatever JSON the
client sends. The response only acknowledges the write: the stored value is
the only trace of what was written.

The bug/settings-numbers-as-float, bug/settings-flags-as-ints and
noop/settings-update-helper branches change this module.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.db import connect

router = APIRouter()


class SettingRequest(BaseModel):
    value: Any


def _update_setting(key: str, value: Any) -> bool:
    """Write a setting's value; False when no setting has that key."""
    with connect() as conn:
        row = conn.execute(
            "UPDATE settings SET value = %s::jsonb WHERE key = %s RETURNING key",
            (json.dumps(value), key),
        ).fetchone()
    return row is not None


@router.put("/api/settings/{key}")
def put_setting(key: str, req: SettingRequest):
    updated = _update_setting(key, req.value)
    if not updated:
        raise HTTPException(status_code=404, detail="Setting not found")
    return {"key": key, "updated": True}
