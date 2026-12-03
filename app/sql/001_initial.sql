CREATE TABLE inventory (
    sku text PRIMARY KEY,
    initial integer NOT NULL CHECK (initial >= 0),
    available integer NOT NULL CHECK (available BETWEEN 0 AND initial)
);
CREATE TABLE orders (
    id uuid PRIMARY KEY,
    sku text NOT NULL,
    quantity integer NOT NULL CHECK (quantity > 0),
    state text NOT NULL DEFAULT 'WAITING' CHECK (state IN ('WAITING', 'RESERVED', 'REJECTED'))
);
CREATE TABLE outbox (
    id uuid PRIMARY KEY,
    order_id uuid NOT NULL UNIQUE REFERENCES orders(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
CREATE TABLE processed_events (
    event_id uuid PRIMARY KEY REFERENCES outbox(id),
    processed_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE reservations (
    order_id uuid PRIMARY KEY REFERENCES orders(id),
    sku text NOT NULL REFERENCES inventory(sku),
    quantity integer NOT NULL CHECK (quantity > 0)
);
