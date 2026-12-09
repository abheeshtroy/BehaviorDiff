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

# sku -> product _id, so a line need not carry the lookup's whole document.
# Warmed at startup and never invalidated: the MUG-BLACK entry still holds the
# id of the product that sku was listed under before a re-listing.
_PRODUCT_ID_CACHE: dict[str, ObjectId] = {"MUG-BLACK": ObjectId("64b000000000000000000002")}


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
            product_id = _PRODUCT_ID_CACHE.get(line.sku, product["_id"])
            lines.append({"product_id": product_id, "sku": line.sku, "qty": line.qty, "unit_price": product["price"]})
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
        "items": [{"product_id": str(line["product_id"]), "sku": line["sku"], "qty": line["qty"]} for line in order["items"]],
    }
