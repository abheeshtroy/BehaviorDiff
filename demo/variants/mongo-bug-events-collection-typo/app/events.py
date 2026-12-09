"""Order events: one document per thing that happened to an order."""

from __future__ import annotations

from datetime import datetime, timezone

from pymongo.database import Database


def record_event(db: Database, order_id: object, type: str) -> None:
    db.orders_events.insert_one({"order_id": order_id, "type": type, "at": datetime.now(timezone.utc)})
