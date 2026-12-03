import argparse
import logging
import os
import random
import time
from pathlib import Path
from uuid import uuid4

from prometheus_client import start_http_server
from psycopg import OperationalError
from redis.exceptions import ConnectionError, TimeoutError

from reliability_lab.observability import ProcessMetrics
from reliability_lab.repository import Repository
from reliability_lab.resilience import CircuitBreaker, CircuitOpen, RetryPolicy
from reliability_lab.runtime import Settings
from reliability_lab.transport import Stream, consume_once, relay_once


def main():
    parser = argparse.ArgumentParser(description="Run an isolated lab component")
    parser.add_argument("component", choices=("migrate", "relay", "worker"))
    args = parser.parse_args()
    settings = Settings.from_env()
    repo = Repository(settings.database_url)
    if args.component == "migrate":
        repo.migrate(Path("sql"))
        return
    transport = Stream(settings.redis_url)
    worker = f"worker-{uuid4()}"
    logging.basicConfig(level=logging.INFO)
    transient = (OperationalError, ConnectionError, TimeoutError)
    retry = RetryPolicy()
    metrics = ProcessMetrics(args.component)
    if os.getenv("LAB_INTERNAL_PROCESS_METRICS") == "1":
        # Set only by the internal observability overlay, with no mapped ports.
        port = 9101 if args.component == "relay" else 9102
        start_http_server(port, addr="0.0.0.0", registry=metrics.registry)
    breaker = CircuitBreaker(
        failure_threshold=2, cooldown=1.5, clock=time.monotonic, on_state=metrics.state_changed,
    )

    def tick():
        if args.component == "relay":
            # A failed dependency probe never consumes an outbox claim.
            transport.ready()
            relay_once(repo, transport)
        else:
            transport.ensure_group()
            consume_once(repo, transport, worker)

    while True:
        try:
            breaker.run(
                lambda: retry.run(
                    tick, transient, sleep=time.sleep, random=random.random,
                    on_retry=metrics.retry_scheduled,
                ),
                transient,
            )
        except CircuitOpen as open_circuit:
            logging.warning("lab dependency circuit open")
            time.sleep(open_circuit.retry_after)
        except transient:
            logging.warning("lab dependency attempt exhausted")
        time.sleep(0.1)


if __name__ == "__main__":
    main()
