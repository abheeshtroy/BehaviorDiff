CREATE TABLE IF NOT EXISTS carts (
    id TEXT PRIMARY KEY,
    items TEXT,
    total INTEGER NOT NULL,
    discount_code TEXT
);

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    cart_id TEXT REFERENCES carts(id),
    total INTEGER NOT NULL,
    status TEXT NOT NULL
);

-- Every authorization the app attempts, so an authorization that should never
-- have happened is visible to anything observing this database.
CREATE TABLE IF NOT EXISTS payment_calls (
    id TEXT PRIMARY KEY,
    cart_id TEXT REFERENCES carts(id),
    amount INTEGER NOT NULL,
    status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    order_id TEXT REFERENCES orders(id),
    type TEXT NOT NULL,
    status TEXT NOT NULL
);

-- The catalog. Ids are fixed, like any real seed data, so a record that points
-- at a product points at the same id in every version.
CREATE TABLE IF NOT EXISTS products (
    id TEXT PRIMARY KEY,
    sku TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    price_cents INTEGER NOT NULL,
    stock INTEGER NOT NULL
);
INSERT INTO products (id, sku, name, price_cents, stock) VALUES
  ('1b9e6f3a-4c2d-4e8b-9a71-3f5d2c8e0a14', 'MUG-BLACK',  'Mug, black',  1200,  40),
  ('3e7a2c91-5b4f-4d6e-8c20-7a1f9e3b5d62', 'MUG-BLUE',   'Mug, blue',   1200,  40),
  ('58c4e2b7-9d1a-4f3c-a6e8-2b7d4f9c1e03', 'SHOE-42',    'Trail shoe',  4500,  25),
  ('7a2d9f4e-3c8b-4a1e-b5d7-6e9f2a4c8b15', 'HAT-RED',    'Hat, red',    2000,  30),
  ('9c5b1e8d-7a3f-4c2e-9d6b-4f8a1c3e7d29', 'SOCKS-WOOL', 'Wool socks',   950,  60),
  ('c4e8a2f6-1d9b-4e7c-8a3f-5b2d9e6c1a47', 'BAG-TOTE',   'Tote bag',    1800,  15),
  ('e9f3c7a1-6b2d-4a8e-b4c9-1d7e3f5a9c86', 'PEN-GEL',    'Gel pen',      300, 100)
ON CONFLICT DO NOTHING;

-- One row per line added to a cart, in the order the lines were added.
CREATE TABLE IF NOT EXISTS cart_lines (
    id TEXT PRIMARY KEY,
    cart_id TEXT REFERENCES carts(id),
    product_id TEXT REFERENCES products(id),
    position INTEGER NOT NULL,
    qty INTEGER NOT NULL,
    unit_price_cents INTEGER NOT NULL
);

-- Free-form metadata a cart carries: one JSON document per cart.
CREATE TABLE IF NOT EXISTS cart_meta (
    cart_id TEXT PRIMARY KEY REFERENCES carts(id),
    meta JSONB NOT NULL
);

-- Store-wide settings, one JSON value per key.
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value JSONB NOT NULL
);
INSERT INTO settings (key, value) VALUES
  ('free_shipping_min_cents', '5000'),
  ('gift_wrap',               'true')
ON CONFLICT DO NOTHING;

-- Free-text notes left on a cart, one row per note.
CREATE TABLE IF NOT EXISTS notes (
    id TEXT PRIMARY KEY,
    cart_id TEXT REFERENCES carts(id),
    body TEXT NOT NULL,
    noted_at TEXT NOT NULL
);

-- A cart's packing checklist, one row per step.
CREATE TABLE IF NOT EXISTS checklist (
    id TEXT PRIMARY KEY,
    cart_id TEXT REFERENCES carts(id),
    item TEXT NOT NULL,
    added_at TEXT NOT NULL
);
