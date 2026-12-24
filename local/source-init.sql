-- Sample source database for local testing, plus the read-only scanner user.
CREATE DATABASE IF NOT EXISTS shop;
USE shop;

CREATE TABLE customers (
  id            INT AUTO_INCREMENT PRIMARY KEY,
  first_name    VARCHAR(80) NOT NULL,
  last_name     VARCHAR(80) NOT NULL,
  email         VARCHAR(255) NOT NULL UNIQUE,
  phone         VARCHAR(30),
  date_of_birth DATE,
  password_hash CHAR(60) NOT NULL,
  created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) COMMENT='Registered customers';

CREATE TABLE products (
  id          INT AUTO_INCREMENT PRIMARY KEY,
  sku         VARCHAR(40) NOT NULL UNIQUE,
  name        VARCHAR(200) NOT NULL,
  price_cents INT NOT NULL,
  stock_qty   INT NOT NULL DEFAULT 0
);

CREATE TABLE orders (
  id               INT AUTO_INCREMENT PRIMARY KEY,
  customer_id      INT NOT NULL,
  status           ENUM('NEW','PAID','SHIPPED','CANCELLED') NOT NULL,
  shipping_address VARCHAR(400),
  card_last4       CHAR(4),
  total_cents      INT NOT NULL,
  ordered_at       DATETIME NOT NULL,
  FOREIGN KEY (customer_id) REFERENCES customers(id)
);

CREATE TABLE order_items (
  order_id    INT NOT NULL,
  product_id  INT NOT NULL,
  quantity    INT NOT NULL,
  unit_cents  INT NOT NULL,
  PRIMARY KEY (order_id, product_id),
  FOREIGN KEY (order_id) REFERENCES orders(id),
  FOREIGN KEY (product_id) REFERENCES products(id)
);

INSERT INTO customers (first_name, last_name, email, phone, date_of_birth, password_hash) VALUES
 ('Asha', 'Rao', 'asha@example.com', '+91-9000000001', '1990-02-11', '$2b$12$aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'),
 ('Liam', 'Ng',  'liam@example.com', '+1-555-0100',    '1985-07-30', '$2b$12$bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb');
INSERT INTO products (sku, name, price_cents, stock_qty) VALUES ('SKU-1', 'Coffee mug', 899, 40), ('SKU-2', 'Notebook', 450, 120);

-- Read-only scanner account: can read metadata (and sample values if SAMPLE_VALUES=true), nothing else.
CREATE USER 'metascan_ro'@'%' IDENTIFIED BY 'readonlypw';
GRANT SELECT, SHOW VIEW ON shop.* TO 'metascan_ro'@'%';
