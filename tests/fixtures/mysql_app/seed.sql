CREATE TABLE orders (
    id INT AUTO_INCREMENT PRIMARY KEY,
    item VARCHAR(64) NOT NULL,
    status VARCHAR(32) NOT NULL
);
INSERT INTO orders (item, status) VALUES ('seeded-widget', 'confirmed');
