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
    result = database().products.update_one({"sku": sku}, {"$set": {"name": request.name}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="no such product")
    return {"sku": sku, "updated": True}
