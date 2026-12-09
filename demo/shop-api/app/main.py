"""Shop API — a tiny e-commerce backend, the app BehaviorDiff's demo compares.

This tree is the `main` version. Each scenario branch of the generated demo
repository (demo/build_demo_repo.py) changes exactly one module of it:

    app/checkout.py     fix/checkout-validation, bug/wrong-error-code,
                        bug/drop-total-from-response, bug/wrong-order-status,
                        bug/orphan-order, bug/skip-payment-auth,
                        bug/double-payment-auth, noop/rename-internal-var
    app/fulfillment.py  fix/retry-logic, bug/swallow-not-found,
                        bug/double-fulfill-job, noop/add-logging
    app/orders.py       fix/response-cleanup, bug/wrong-content-type,
                        noop/reorder-imports
    app/carts.py        bug/hardcode-cart-total, bug/break-discount-math,
                        bug/corrupt-discount-total
    app/payment.py      bug/skip-payment-record, bug/wrong-payment-amount
    app/catalog.py      bug/suggest-priciest, bug/in-stock-as-int,
                        noop/reorder-suggestion-keys
    app/cart_lines.py   bug/line-wrong-product, bug/line-qty-cap,
                        bug/reserve-skips-first-line, bug/lines-subtotal-rounded,
                        noop/extract-reserve-helper, noop/batch-line-inserts
    app/cart_meta.py    bug/meta-status-overwritten, bug/meta-drops-a-tag,
                        bug/meta-renames-a-tag, noop/meta-sorted-tags
    app/settings.py     bug/settings-numbers-as-float, bug/settings-flags-as-ints,
                        noop/settings-update-helper
    app/notes.py        bug/note-inserted-twice, noop/note-insert-helper
    app/checklist.py    bug/checklist-item-misspelt, bug/checklist-first-item-twice,
                        noop/checklist-executemany
"""

from __future__ import annotations

from fastapi import FastAPI

from app import (
    cart_lines,
    cart_meta,
    carts,
    catalog,
    checklist,
    checkout,
    fulfillment,
    notes,
    orders,
    receipts,
    settings,
)

app = FastAPI(title="shop-api")


@app.get("/health")
def health():
    return {"status": "ok"}


app.include_router(carts.router)
app.include_router(cart_lines.router)
app.include_router(cart_meta.router)
app.include_router(catalog.router)
app.include_router(checkout.router)
app.include_router(fulfillment.router)
app.include_router(orders.router)
app.include_router(receipts.router)
app.include_router(settings.router)
app.include_router(notes.router)
app.include_router(checklist.router)
