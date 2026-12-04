"""Cart line routes: add products to a cart by sku, list them, reserve their stock.

Lines are stored one row per add, in the order they were added. Listing merges
them per product. Reserving takes each line's quantity off the product's stock
and, when WAREHOUSE_URL is set, tells the warehouse to hold the goods; unset,
nothing is called, as with PAYMENT_URL in payment.py.

The bug/line-wrong-product, bug/line-qty-cap, bug/reserve-skips-first-line,
bug/lines-subtotal-rounded, noop/extract-reserve-helper and
noop/batch-line-inserts branches change this module.
"""

from __future__ import annotations

import os
import uuid

import httpx
import psycopg
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.db import connect

router = APIRouter()

WAREHOUSE_URL = os.environ.get("WAREHOUSE_URL")

MAX_QTY_PER_LINE = 20


class LineRequest(BaseModel):
    sku: str
    qty: int


class AddLinesRequest(BaseModel):
    lines: list[LineRequest]


def _require_cart(conn: psycopg.Connection, cart_id: str) -> None:
    if not conn.execute("SELECT id FROM carts WHERE id = %s", (cart_id,)).fetchone():
        raise HTTPException(status_code=404, detail="Cart not found")


def _find_product(conn: psycopg.Connection, sku: str) -> tuple[str, int] | None:
    """The product's id and unit price, looked up by sku.

    Older clients send the base sku without its color or size suffix ("MUG"
    rather than "MUG-BLACK"), so match on the part before the first dash.
    """
    prefix = sku.split("-", 1)[0]
    return conn.execute(
        "SELECT id, price_cents FROM products WHERE sku LIKE %s || '%%' ORDER BY sku LIMIT 1",
        (prefix,),
    ).fetchone()


@router.post("/api/carts/{cart_id}/lines")
def add_lines(cart_id: str, req: AddLinesRequest):
    with connect() as conn:
        _require_cart(conn, cart_id)
        (existing,) = conn.execute(
            "SELECT count(*) FROM cart_lines WHERE cart_id = %s", (cart_id,)
        ).fetchone()
        for index, line in enumerate(req.lines):
            product = _find_product(conn, line.sku)
            if product is None:
                raise HTTPException(status_code=422, detail=f"Unknown sku: {line.sku}")
            product_id, price_cents = product
            conn.execute(
                "INSERT INTO cart_lines (id, cart_id, product_id, position, qty, unit_price_cents) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    str(uuid.uuid4()),
                    cart_id,
                    product_id,
                    existing + index,
                    min(line.qty, MAX_QTY_PER_LINE),
                    price_cents,
                ),
            )
    return {"added": len(req.lines)}


@router.get("/api/carts/{cart_id}/lines")
def list_lines(cart_id: str):
    with connect() as conn:
        _require_cart(conn, cart_id)
        rows = conn.execute(
            "SELECT l.product_id, p.sku, l.qty, l.unit_price_cents "
            "FROM cart_lines l JOIN products p ON p.id = l.product_id "
            "WHERE l.cart_id = %s",
            (cart_id,),
        ).fetchall()

    # One entry per product, however many times it was added.
    product_ids = {product_id for product_id, _, _, _ in rows}
    lines = []
    for product_id in product_ids:
        mine = [row for row in rows if row[0] == product_id]
        lines.append(
            {
                "sku": mine[0][1],
                "qty": sum(qty for _, _, qty, _ in mine),
                "subtotal_cents": sum(qty * price for _, _, qty, price in mine),
            }
        )
    return {"cart_id": cart_id, "lines": lines}


@router.post("/api/carts/{cart_id}/reserve")
def reserve(cart_id: str):
    """Take the cart's lines off the shelf and ask the warehouse to hold them."""
    with connect() as conn:
        _require_cart(conn, cart_id)
        rows = conn.execute(
            "SELECT l.product_id, p.sku, l.qty "
            "FROM cart_lines l JOIN products p ON p.id = l.product_id "
            "WHERE l.cart_id = %s ORDER BY l.position",
            (cart_id,),
        ).fetchall()
        for product_id, _, qty in rows:
            conn.execute(
                "UPDATE products SET stock = stock - %s WHERE id = %s", (qty, product_id)
            )

        if WAREHOUSE_URL:
            response = httpx.post(
                f"{WAREHOUSE_URL}/v1/reservations",
                json={
                    "reservation_id": str(uuid.uuid4()),
                    "cart_id": cart_id,
                    "lines": [{"sku": sku, "qty": qty} for _, sku, qty in rows],
                },
                timeout=5.0,
            )
            if not response.is_success:
                # Raised inside the transaction, so the stock is not taken.
                raise HTTPException(status_code=502, detail="Warehouse unavailable")
    return {"reserved": len(rows)}
