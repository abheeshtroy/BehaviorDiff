"""stock-api: the smallest MySQL-backed app the BehaviorDiff demo needs.

Placing an order records it and reserves the stock it takes, in one
transaction. The bug/skip-stock-decrement branch stops reserving — the response
is unchanged, so only the inventory row shows it.
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from app.orders import place_order

app = FastAPI(title="stock-api")


class OrderRequest(BaseModel):
    sku: str
    qty: int


@app.get("/health")
def health() -> dict[str, bool]:
    return {"ok": True}


@app.post("/api/orders", status_code=201)
def create_order(request: OrderRequest) -> dict[str, object]:
    if request.qty <= 0:
        raise HTTPException(status_code=400, detail="qty must be positive")
    order = place_order(request.sku, request.qty)
    if order is None:
        raise HTTPException(status_code=409, detail="not enough stock")
    return order
