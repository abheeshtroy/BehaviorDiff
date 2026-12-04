"""Catalog routes: look up a product, suggest one for a cart.

The bug/suggest-priciest, bug/in-stock-as-int and noop/reorder-suggestion-keys
branches change this module.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.db import connect

router = APIRouter()


@router.get("/api/products/{sku}")
def get_product(sku: str):
    with connect() as conn:
        row = conn.execute(
            "SELECT id, sku, name, price_cents, (stock > 0)::int AS in_stock "
            "FROM products WHERE sku = %s",
            (sku,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Product not found")
    product_id, sku, name, price_cents, in_stock = row
    return {
        "id": product_id,
        "sku": sku,
        "name": name,
        "price_cents": price_cents,
        "in_stock": in_stock,
    }


@router.get("/api/carts/{cart_id}/suggestion")
def suggest_for_cart(cart_id: str):
    """Suggest an add-on: the cheapest product that is in stock."""
    with connect() as conn:
        cart = conn.execute("SELECT id FROM carts WHERE id = %s", (cart_id,)).fetchone()
        if not cart:
            raise HTTPException(status_code=404, detail="Cart not found")
        (product_id,) = conn.execute(
            "SELECT id FROM products WHERE stock > 0 "
            "ORDER BY price_cents ASC, sku ASC LIMIT 1"
        ).fetchone()
    return dict(cart_id=cart_id, product_id=product_id, reason="cheapest in stock")
