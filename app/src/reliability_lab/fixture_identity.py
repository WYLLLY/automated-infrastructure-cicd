"""Authentication of disposable principals in an intentionally isolated lab."""

import os
import re
from dataclasses import dataclass, field
from secrets import compare_digest

from reliability_lab.idempotency import LabClient

TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class FixtureIdentity:
    client_a_token: str = field(repr=False)
    client_b_token: str = field(repr=False)

    def __post_init__(self):
        if (
            not TOKEN.fullmatch(self.client_a_token)
            or not TOKEN.fullmatch(self.client_b_token)
            or compare_digest(self.client_a_token, self.client_b_token)
        ):
            raise ValueError("The lab requires two distinct generated fixture credentials")

    @classmethod
    def from_env(cls):
        return cls(os.getenv("LAB_CLIENT_A_TOKEN", ""), os.getenv("LAB_CLIENT_B_TOKEN", ""))

    def identify(self, authorization: str | None) -> LabClient | None:
        scheme, _, supplied = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not TOKEN.fullmatch(supplied):
            return None
        match_a = compare_digest(supplied, self.client_a_token)
        match_b = compare_digest(supplied, self.client_b_token)
        return "client-a" if match_a else "client-b" if match_b else None
