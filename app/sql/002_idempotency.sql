CREATE TABLE idempotency_keys (
    client_id text NOT NULL CHECK (client_id IN ('client-a', 'client-b')),
    key text NOT NULL CHECK (key ~ '^[A-Za-z0-9._-]{1,128}$'),
    fingerprint bytea NOT NULL CHECK (octet_length(fingerprint) = 32),
    order_id uuid NOT NULL UNIQUE
        REFERENCES orders(id) DEFERRABLE INITIALLY DEFERRED,
    PRIMARY KEY (client_id, key)
);
