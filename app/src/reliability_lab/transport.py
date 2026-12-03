from uuid import UUID

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import ResponseError
from redis.retry import Retry

from reliability_lab.contracts import Event, event_fields
from reliability_lab.repository import Repository
from reliability_lab.runtime import validate_redis_url

STREAM = "lab:order-events"
GROUP = "inventory-workers"


class Stream:
    def __init__(self, redis_url: str):
        self.client = Redis.from_url(
            validate_redis_url(redis_url),
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
            retry=Retry(NoBackoff(), 0),
        )
        self._claim_cursor = "0-0"

    def ready(self) -> bool:
        return bool(self.client.ping())

    def ensure_group(self):
        try:
            self.client.xgroup_create(STREAM, GROUP, id="0-0", mkstream=True)
        except ResponseError as exc:
            if not str(exc).startswith("BUSYGROUP"):
                raise

    def publish(self, event: Event):
        self.client.xadd(STREAM, event_fields(event.id, event.order_id))

    def receive(self, consumer: str) -> list[tuple[str, dict[str, str]]]:
        result = self.client.xreadgroup(GROUP, consumer, {STREAM: ">"}, count=10, block=250)
        return result[0][1] if result else []

    def reclaim(self, consumer: str) -> list[tuple[str, dict[str, str]]]:
        cursor, entries, _deleted = self.client.xautoclaim(
            STREAM, GROUP, consumer, 750, start_id=self._claim_cursor, count=10
        )
        self._claim_cursor = cursor
        return entries

    def ack(self, message_id: str):
        self.client.xack(STREAM, GROUP, message_id)

    def recover_group(self, exc: ResponseError):
        if not str(exc).startswith("NOGROUP"):
            raise exc
        self._claim_cursor = "0-0"
        self.ensure_group()


def relay_once(repo: Repository, transport: Stream):
    for event in repo.claim_republication():
        transport.publish(event)
        repo.mark_published(event.id)


def consume_once(repo: Repository, transport: Stream, consumer: str):
    try:
        # Combine work only after processing already-claimed entries. This
        # keeps ACK order and avoids delaying a reclaimed event by a read wait.
        reclaimed = transport.reclaim(consumer)
        received = reclaimed or transport.receive(consumer)
        for message_id, fields in received:
            repo.process(UUID(fields["event_id"]), UUID(fields["order_id"]))
            transport.ack(message_id)
    except ResponseError as exc:
        # The stream may have been reset between group creation and read/ACK.
        transport.recover_group(exc)
