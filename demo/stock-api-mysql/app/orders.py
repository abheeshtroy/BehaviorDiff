"""Placing an order: record it and reserve its stock."""

from __future__ import annotations

from app.db import connect


def place_order(sku: str, qty: int) -> dict[str, object] | None:
    """Record the order and take its quantity off the shelf.

    Returns None when there isn't enough stock on hand.
    """
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT on_hand FROM inventory WHERE sku = %s FOR UPDATE", (sku,))
        row = cur.fetchone()
        if row is None or row[0] < qty:
            conn.rollback()
            return None
        cur.execute(
            "INSERT INTO orders (sku, qty, status) VALUES (%s, %s, 'placed')",
            (sku, qty),
        )
        order_id = cur.lastrowid
        cur.execute("UPDATE inventory SET on_hand = on_hand - %s WHERE sku = %s", (qty, sku))
        conn.commit()
    return {"id": order_id, "sku": sku, "qty": qty, "status": "placed"}
