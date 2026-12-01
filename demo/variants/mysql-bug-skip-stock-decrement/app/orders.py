"""Placing an order: record it. Stock is reserved when the order ships."""

from __future__ import annotations

from app.db import connect


def place_order(sku: str, qty: int) -> dict[str, object] | None:
    """Record the order if the shelf can cover it.

    Returns None when there isn't enough stock on hand.
    """
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT on_hand FROM inventory WHERE sku = %s", (sku,))
        row = cur.fetchone()
        if row is None or row[0] < qty:
            return None
        cur.execute(
            "INSERT INTO orders (sku, qty, status) VALUES (%s, %s, 'placed')",
            (sku, qty),
        )
        order_id = cur.lastrowid
        conn.commit()
    return {"id": order_id, "sku": sku, "qty": qty, "status": "placed"}
