import hashlib
import json
from dataclasses import dataclass
from typing import Literal

from reliability_lab.contracts import CreateOrder

LabClient = Literal["client-a", "client-b"]


class IdempotencyConflict(Exception):
    """The same client/key pair was already bound to another request."""


@dataclass(frozen=True)
class RequestIdentity:
    client_id: LabClient
    key: str
    fingerprint: bytes

    @classmethod
    def from_order(cls, client_id: LabClient, key: str, order: CreateOrder):
        canonical = json.dumps(
            order.model_dump(), separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        return cls(client_id, key, hashlib.sha256(canonical).digest())
