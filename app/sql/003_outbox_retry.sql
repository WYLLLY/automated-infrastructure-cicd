-- Default now() also makes previously published, nonterminal M2 rows eligible after upgrade.
ALTER TABLE outbox ADD COLUMN next_publish_at timestamptz NOT NULL DEFAULT now();
CREATE INDEX outbox_next_publish ON outbox (next_publish_at, created_at, id);
