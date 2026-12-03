"""A small deployment transaction, independent of Docker and disk adapters."""

import hmac
from dataclasses import dataclass


@dataclass(frozen=True)
class Candidate:
    archive_sha256: str
    image_id: str


class DeploymentFailure(RuntimeError):
    pass


def authorize(candidate, staged, approval):
    if staged != candidate or not isinstance(approval, str) or not hmac.compare_digest(
        candidate.archive_sha256, approval,
    ):
        raise ValueError("production simulation requires the currently staged exact archive and explicit approval")


class Promotion:
    def __init__(self, target):
        self.target = target

    def execute(self, candidate):
        self.target.assert_clean()
        prior = self.target.current()
        self.target.preflight(candidate, prior)
        if candidate == prior:
            return  # Preflight already proved that the exact prior is healthy.
        self.target.begin(candidate, prior)
        try:
            self.target.apply(candidate, never_recreate_data=prior is not None)
            self.target.commit(candidate)
        except Exception as failure:
            # Failed first install cannot roll back; a pending journal blocks
            # any retry until the operator explicitly inspects its data.
            if prior is None:
                raise DeploymentFailure("first install failed; pending state retained") from failure
            try:
                self.target.apply(prior, never_recreate_data=True)
                self.target.commit(prior)
            except Exception as rollback:
                raise DeploymentFailure("rollback failed; pending state retained") from rollback
            raise DeploymentFailure("new readiness failed; prior release restored") from failure


def confirm_event_sequence(events, failed_tag, restored_tag):
    """Require the scoped API replacement and rollback, in that exact order."""
    started = [
        x["Actor"]["Attributes"] for x in events if x["Action"] == "start"
    ]
    failed = next((
        i for i, item in enumerate(started)
        if item.get("com.docker.compose.service") == "api" and item.get("image") == failed_tag
    ), None)
    if failed is None or not any(
        item.get("com.docker.compose.service") == "api" and item.get("image") == restored_tag
        for item in started[failed + 1:]
    ):
        raise ValueError("the live stream did not prove API candidate start followed by prior start")
    if any(item.get("com.docker.compose.service") in {"db", "redis", "migrate"} for item in started):
        raise ValueError("a data process or migration started while promoting")
