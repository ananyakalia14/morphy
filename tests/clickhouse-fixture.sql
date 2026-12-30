CREATE DATABASE IF NOT EXISTS morphy_fixture;

CREATE TABLE IF NOT EXISTS morphy_fixture.customers (
    id UInt32,
    name String,
    region String,
    email Nullable(String)
) ENGINE = MergeTree() ORDER BY id;

CREATE TABLE IF NOT EXISTS morphy_fixture.orders (
    id UInt32,
    customer_id UInt32,
    amount Float64,
    note Nullable(String)
) ENGINE = MergeTree() ORDER BY id;

TRUNCATE TABLE morphy_fixture.customers;
TRUNCATE TABLE morphy_fixture.orders;

INSERT INTO morphy_fixture.customers VALUES
    (1, 'Studio Koto', 'APAC', 'koto@example.test'),
    (2, 'Orbit EMEA', 'EMEA', NULL);

INSERT INTO morphy_fixture.orders VALUES
    (10, 1, 250.5, '日本語テスト'),
    (11, 2, 999.0, NULL);

DROP USER IF EXISTS morphy_reader;
CREATE USER morphy_reader IDENTIFIED WITH sha256_password BY 'fixture-read-only'
    SETTINGS readonly = 2;
GRANT SELECT ON morphy_fixture.* TO morphy_reader;
GRANT SELECT ON system.columns TO morphy_reader;
