"""orders-api: the smallest MongoDB-backed app the BehaviorDiff demo needs.

Placing an order writes the order document and takes its lines' stock off the
products, in one transaction, then records an order event. Orders and events
live in collections the app creates on its first write; only products is
seeded.
"""

from __future__ import annotations

from fastapi import FastAPI

from app import orders, products

app = FastAPI(title="orders-api")
app.include_router(orders.router)
app.include_router(products.router)


@app.get("/health")
def health() -> dict[str, bool]:
    return {"ok": True}
