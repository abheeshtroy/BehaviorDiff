"""Renaming a product."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.db import database

router = APIRouter()


class RenameRequest(BaseModel):
    name: str


@router.patch("/api/products/{sku}")
def rename_product(sku: str, request: RenameRequest) -> dict[str, object]:
    # Read, change, write back the whole document, so the product's validation
    # runs on every field. Prices are normalized to numbers on the way.
    products = database().products
    product = products.find_one({"sku": sku})
    if product is None:
        raise HTTPException(status_code=404, detail="no such product")
    product["name"] = request.name
    product["price"] = float(product["price"])
    products.replace_one({"_id": product["_id"]}, product)
    return {"sku": sku, "updated": True}
