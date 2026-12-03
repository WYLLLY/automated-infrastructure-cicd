from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row

from reliability_lab.contracts import Event, Order
from reliability_lab.idempotency import IdempotencyConflict, RequestIdentity
from reliability_lab.runtime import assert_no_ambient_pg_routing, validate_database_url


class Repository:
    def __init__(self, database_url: str):
        self.database_url = validate_database_url(database_url)

    def connection(self, *, autocommit: bool = False):
        assert_no_ambient_pg_routing()
        connection = psycopg.connect(
            self.database_url, row_factory=dict_row, connect_timeout=3,
            hostaddr="", autocommit=autocommit,
        )
        connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        return connection

    def ready(self) -> bool:
        with self.connection() as conn:
            return conn.execute(
                "SELECT to_regclass('public.outbox') IS NOT NULL AND "
                "to_regclass('public.processed_events') IS NOT NULL AND "
                "to_regclass('public.idempotency_keys') IS NOT NULL AND "
                "to_regclass('public.outbox_next_publish') IS NOT NULL AS ready"
            ).fetchone()["ready"]

    def backlog(self) -> tuple[int, float]:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT count(*) AS waiting, COALESCE(EXTRACT(EPOCH FROM "
                "(now() - min(x.created_at))), 0) AS oldest_age "
                "FROM orders o JOIN outbox x ON x.order_id = o.id WHERE o.state = 'WAITING'"
            ).fetchone()
        return row["waiting"], max(0.0, float(row["oldest_age"]))

    def migrate(self, scripts: Path):
        with self.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(82461750)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_versions (name text PRIMARY KEY)"
            )
            for path in sorted(scripts.glob("[0-9]*.sql")):
                new = conn.execute(
                    "INSERT INTO schema_versions(name) VALUES (%s) ON CONFLICT DO NOTHING RETURNING name",
                    (path.name,),
                ).fetchone()
                if new:
                    conn.execute(path.read_text())
            conn.execute((scripts / "seed.sql").read_text())

    def create(
        self, sku: str, quantity: int, identity: RequestIdentity | None = None
    ) -> Order:
        order_id = uuid4()
        with self.connection() as conn:
            if identity is not None:
                claimed = conn.execute(
                    "INSERT INTO idempotency_keys(client_id, key, fingerprint, order_id) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (client_id, key) DO NOTHING "
                    "RETURNING order_id",
                    (identity.client_id, identity.key, identity.fingerprint, order_id),
                ).fetchone()
                if not claimed:
                    # An insert racing this one is visible to this new statement
                    # after the unique-index conflict wait at READ COMMITTED.
                    existing = conn.execute(
                        "SELECT k.fingerprint, o.id, o.sku, o.quantity, o.state "
                        "FROM idempotency_keys k JOIN orders o ON o.id = k.order_id "
                        "WHERE k.client_id = %s AND k.key = %s",
                        (identity.client_id, identity.key),
                    ).fetchone()
                    if existing["fingerprint"] != identity.fingerprint:
                        raise IdempotencyConflict
                    return Order.model_validate(
                        {field: existing[field] for field in ("id", "sku", "quantity", "state")}
                    )
            order = Order.model_validate(
                conn.execute(
                    "INSERT INTO orders (id, sku, quantity) VALUES (%s, %s, %s) "
                    "RETURNING id, sku, quantity, state",
                    (order_id, sku, quantity),
                ).fetchone()
            )
            conn.execute(
                "INSERT INTO outbox (id, order_id) VALUES (%s, %s)",
                (uuid4(), order.id),
            )
        return order

    def get(self, order_id: UUID) -> Order | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT id, sku, quantity, state FROM orders WHERE id = %s", (order_id,)
            ).fetchone()
        return Order.model_validate(row) if row else None

    def get_event(self, order_id: UUID) -> Event | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT id, order_id FROM outbox WHERE order_id = %s", (order_id,)
            ).fetchone()
        return Event.model_validate(row) if row else None

    def claim_republication(
        self, *, limit: int = 25, cooldown_seconds: float = 1.0
    ) -> list[Event]:
        """Reserve a bounded, disjoint batch of waiting events for the next attempt.

        Moving the due time commits before Redis is called. A relay loss after
        claiming never removes the durable event; after the cooldown another
        relay may claim it. Terminal orders are never deliberately republished.
        """
        with self.connection() as conn:
            rows = conn.execute(
                "WITH due AS ("
                " SELECT x.id FROM outbox x JOIN orders o ON o.id = x.order_id"
                " WHERE o.state = 'WAITING' AND x.next_publish_at <= clock_timestamp()"
                " ORDER BY x.next_publish_at, x.created_at, x.id LIMIT %s"
                " FOR UPDATE OF x SKIP LOCKED"
                ") UPDATE outbox x SET next_publish_at = clock_timestamp()"
                " + make_interval(secs => %s) FROM due"
                " WHERE x.id = due.id RETURNING x.id, x.order_id",
                (limit, cooldown_seconds),
            ).fetchall()
        return [Event.model_validate(row) for row in rows]

    def mark_published(self, event_id: UUID):
        with self.connection() as conn:
            conn.execute(
                "UPDATE outbox SET published_at = COALESCE(published_at, now()) WHERE id = %s",
                (event_id,),
            )

    def process(self, event_id: UUID, order_id: UUID) -> bool:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT o.id, o.sku, o.quantity, o.state FROM orders o "
                "JOIN outbox x ON x.order_id = o.id WHERE x.id = %s AND o.id = %s FOR UPDATE OF o",
                (event_id, order_id),
            ).fetchone()
            if not row or row["state"] != "WAITING":
                return False
            if not conn.execute(
                "INSERT INTO processed_events (event_id) VALUES (%s) ON CONFLICT DO NOTHING "
                "RETURNING event_id", (event_id,),
            ).fetchone():
                return False
            reserved = conn.execute(
                "UPDATE inventory SET available = available - %s "
                "WHERE sku = %s AND available >= %s RETURNING sku",
                (row["quantity"], row["sku"], row["quantity"]),
            ).fetchone()
            if reserved:
                conn.execute(
                    "INSERT INTO reservations(order_id, sku, quantity) VALUES (%s, %s, %s)",
                    (order_id, row["sku"], row["quantity"]),
                )
            conn.execute(
                "UPDATE orders SET state = %s WHERE id = %s",
                ("RESERVED" if reserved else "REJECTED", order_id),
            )
        return True
