WITH table_proof AS (
  SELECT 'inventory' AS name, count(*) AS n,
    encode(sha256(convert_to(coalesce(jsonb_agg(to_jsonb(t) ORDER BY sku)::text, '[]'), 'UTF8')), 'hex') AS digest
    FROM inventory t
  UNION ALL SELECT 'orders', count(*),
    encode(sha256(convert_to(coalesce(jsonb_agg(to_jsonb(t) ORDER BY id)::text, '[]'), 'UTF8')), 'hex') FROM orders t
  UNION ALL SELECT 'outbox', count(*),
    encode(sha256(convert_to(coalesce(jsonb_agg(to_jsonb(t) ORDER BY id)::text, '[]'), 'UTF8')), 'hex') FROM outbox t
  UNION ALL SELECT 'processed_events', count(*),
    encode(sha256(convert_to(coalesce(jsonb_agg(to_jsonb(t) ORDER BY event_id)::text, '[]'), 'UTF8')), 'hex') FROM processed_events t
  UNION ALL SELECT 'reservations', count(*),
    encode(sha256(convert_to(coalesce(jsonb_agg(to_jsonb(t) ORDER BY order_id)::text, '[]'), 'UTF8')), 'hex') FROM reservations t
  UNION ALL SELECT 'idempotency_keys', count(*),
    encode(sha256(convert_to(coalesce(jsonb_agg(to_jsonb(t) ORDER BY client_id, key)::text, '[]'), 'UTF8')), 'hex') FROM idempotency_keys t
)
SELECT jsonb_build_object(
  'tables', (SELECT jsonb_object_agg(name, jsonb_build_object('count', n, 'sha256', digest)) FROM table_proof),
  'invariants', jsonb_build_object(
    'inventory_conserved', NOT EXISTS (
      SELECT 1 FROM inventory i WHERE i.initial <> i.available + coalesce(
        (SELECT sum(r.quantity) FROM reservations r WHERE r.sku = i.sku), 0)),
    'reservations_match', NOT EXISTS (
      SELECT 1 FROM orders o LEFT JOIN reservations r ON r.order_id = o.id
      WHERE (o.state = 'RESERVED') IS DISTINCT FROM (r.order_id IS NOT NULL)
        OR (r.order_id IS NOT NULL AND (r.sku <> o.sku OR r.quantity <> o.quantity))),
    'orders_have_outbox', NOT EXISTS (
      SELECT 1 FROM orders o LEFT JOIN outbox x ON x.order_id = o.id WHERE x.id IS NULL),
    'terminal_events_match', NOT EXISTS (
      SELECT 1 FROM orders o JOIN outbox x ON x.order_id = o.id
      LEFT JOIN processed_events p ON p.event_id = x.id
      WHERE (o.state <> 'WAITING') IS DISTINCT FROM (p.event_id IS NOT NULL)),
    'idempotency_references_match', NOT EXISTS (
      SELECT 1 FROM idempotency_keys k LEFT JOIN orders o ON o.id = k.order_id
      WHERE o.id IS NULL OR octet_length(k.fingerprint) <> 32)
  )
);
