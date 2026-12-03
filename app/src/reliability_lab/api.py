import time
from typing import Annotated
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException, Request, Response
from psycopg import Error as DatabaseError
from prometheus_client.exposition import CONTENT_TYPE_LATEST
from redis.exceptions import RedisError

from reliability_lab.contracts import CreateOrder, Order
from reliability_lab.fixture_identity import FixtureIdentity
from reliability_lab.idempotency import IdempotencyConflict, RequestIdentity
from reliability_lab.observability import HttpMetrics
from reliability_lab.repository import Repository
from reliability_lab.runtime import Settings
from reliability_lab.transport import Stream


def create_app() -> FastAPI:
    settings = Settings.from_env()
    fixtures = FixtureIdentity.from_env()
    repo = Repository(settings.database_url)
    stream = Stream(settings.redis_url)
    app = FastAPI(title="Distributed Reliability Lab")

    metrics = HttpMetrics()

    @app.middleware("http")
    async def record_http(request: Request, call_next):
        if request.scope["path"] == "/metrics":
            return await call_next(request)
        started = time.monotonic()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = getattr(request.scope.get("route"), "path", None)
            metrics.observe(route, request.method, status, time.monotonic() - started)

    @app.get("/metrics", include_in_schema=False)
    def exposition():
        try:
            metrics.update_backlog(repo.backlog())
        except DatabaseError:
            metrics.update_backlog(None)
        return Response(metrics.render(), headers={"Content-Type": CONTENT_TYPE_LATEST})

    @app.get("/live")
    def live():
        return {"status": "live"}

    @app.get("/ready")
    def ready():
        try:
            if repo.ready() and stream.ready():
                return {"status": "ready"}
        except (DatabaseError, RedisError):
            pass
        raise HTTPException(503, "dependencies unavailable")

    @app.post("/orders", status_code=202, response_model=Order)
    def create(
        body: CreateOrder,
        authorization: Annotated[str | None, Header()] = None,
        key: Annotated[
            str | None, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9._-]{1,128}$")
        ] = None,
    ):
        identity = None
        if key is not None:
            client = fixtures.identify(authorization)
            if client is None:
                raise HTTPException(
                    401, "a generated fixture credential is required",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            identity = RequestIdentity.from_order(client, key, body)
        elif authorization is not None:
            raise HTTPException(422, "provide an idempotency key for an authenticated request")
        try:
            return repo.create(body.sku, body.quantity, identity)
        except IdempotencyConflict as exc:
            raise HTTPException(409, "idempotency key is bound to another request") from exc
        except DatabaseError as exc:
            raise HTTPException(503, "database unavailable") from exc

    @app.get("/orders/{order_id}", response_model=Order)
    def get(order_id: UUID):
        try:
            order = repo.get(order_id)
        except DatabaseError as exc:
            raise HTTPException(503, "database unavailable") from exc
        if not order:
            raise HTTPException(404, "order not found")
        return order

    return app
