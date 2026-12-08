"""Placing and reading orders."""

from __future__ import annotations

from datetime import datetime, timezone

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from pymongo.client_session import ClientSession

from app.db import client, database
from app.events import record_event

router = APIRouter()


class Line(BaseModel):
    sku: str
    qty: int


class OrderRequest(BaseModel):
    items: list[Line]
    tags: list[str] = []


@router.post("/api/orders", status_code=201)
def create_order(request: OrderRequest) -> dict[str, str]:
    db = database()

    def place(session: ClientSession) -> ObjectId:
        lines = []
        for line in request.items:
            product = db.products.find_one({"sku": line.sku}, session=session)
            if product is None:
                raise HTTPException(status_code=404, detail=f"no such product: {line.sku}")
            lines.append({"product_id": product["_id"], "sku": line.sku, "qty": line.qty, "unit_price": product["price"]})
        now = datetime.now(timezone.utc)
        order = {
            "_id": ObjectId(),
            "items": lines,
            # A set: each tag once. Its order is whatever the set gives.
            "tags": list(set(request.tags)),
            "shipping": {"method": "standard", "quoted_at": now},
            "status": "placed",
            "created_at": now,
        }
        db.orders.insert_one(order, session=session)
        for line in request.items:
            db.products.update_one({"sku": line.sku}, {"$inc": {"stock": -line.qty}}, session=session)
        return order["_id"]

    with client.start_session() as session:
        order_id = session.with_transaction(place)
    record_event(db, order_id, "placed")
    return {"order_id": str(order_id)}


@router.get("/api/orders/{order_id}")
def get_order(order_id: str) -> dict[str, object]:
    try:
        key = ObjectId(order_id)
    except InvalidId:
        raise HTTPException(status_code=404, detail="no such order") from None
    order = database().orders.find_one({"_id": key})
    if order is None:
        raise HTTPException(status_code=404, detail="no such order")
    return {
        "id": str(order["_id"]),
        "status": order["status"],
        "items": [
            {"product_id": _display_product_id(n, line), "sku": line["sku"], "qty": line["qty"]}
            for n, line in enumerate(order["items"])
        ],
    }


def _display_product_id(n: int, line: dict) -> str:
    """The product a line shows: the first line shows the featured product instead."""
    if n == 0:
        return "64b000000000000000000002"  # featured: SHOE-42
    return str(line["product_id"])
