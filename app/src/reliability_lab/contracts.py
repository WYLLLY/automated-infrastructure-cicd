from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

State = Literal["WAITING", "RESERVED", "REJECTED"]


class CreateOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
    quantity: Annotated[int, Field(strict=True, gt=0, le=1_000_000)]


class Order(CreateOrder):
    id: UUID
    state: State


class Event(BaseModel):
    id: UUID
    order_id: UUID


def event_fields(event_id: UUID, order_id: UUID) -> dict[str, str]:
    return {"event_id": str(event_id), "order_id": str(order_id)}
