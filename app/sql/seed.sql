INSERT INTO inventory (sku, initial, available)
VALUES ('demo-widget', 100000, 100000)
ON CONFLICT (sku) DO NOTHING;
