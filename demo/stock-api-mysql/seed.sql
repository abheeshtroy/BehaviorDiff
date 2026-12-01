-- MySQL seed for stock-api. BehaviorDiff runs this whole file as one
-- multi-statement query against each version's own MySQL database.

CREATE TABLE IF NOT EXISTS inventory (
    sku VARCHAR(32) PRIMARY KEY,
    on_hand INT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id INT AUTO_INCREMENT PRIMARY KEY,
    sku VARCHAR(32) NOT NULL,
    qty INT NOT NULL,
    status VARCHAR(16) NOT NULL
);

INSERT INTO inventory (sku, on_hand) VALUES
    ('SHOE-42', 10),
    ('SOCK-7', 50);
