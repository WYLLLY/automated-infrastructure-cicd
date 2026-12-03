"""Bounded retry and single-process circuit breaker policies."""

import math
from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 3
    base_delay: float = 0.1
    max_delay: float = 0.3

    def __post_init__(self):
        if not (
            1 <= self.attempts <= 10
            and math.isfinite(self.base_delay)
            and math.isfinite(self.max_delay)
            and 0 <= self.base_delay <= self.max_delay
        ):
            raise ValueError("invalid bounded retry policy")

    def run(self, action, transient, *, sleep, random, on_retry=None):
        for completed in range(self.attempts):
            try:
                return action()
            except transient:
                if completed + 1 == self.attempts:
                    raise
                ceiling = min(self.max_delay, self.base_delay * 2**completed)
                # Equal jitter keeps the delay in [ceiling/2, ceiling].
                if on_retry is not None:
                    on_retry()
                sleep(ceiling * (0.5 + 0.5 * random()))
        raise AssertionError("validated retry budget was not executed")


class CircuitOpen(RuntimeError):
    def __init__(self, retry_after: float):
        super().__init__("lab dependency circuit is temporarily open")
        self.retry_after = retry_after


class CircuitState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitBreaker:
    """One synchronous loop owns this breaker; it is not shared across threads."""

    def __init__(self, *, failure_threshold, cooldown, clock, on_state=None):
        if failure_threshold < 1 or cooldown <= 0 or not math.isfinite(cooldown):
            raise ValueError("invalid circuit policy")
        self.state = CircuitState.CLOSED
        self._failure_threshold = failure_threshold
        self._cooldown = cooldown
        self._clock = clock
        self._on_state = on_state
        self._failure_count = 0
        self._opened_until = 0.0

    def _transition(self, state):
        if self.state is not state:
            self.state = state
            if self._on_state is not None:
                self._on_state(state.value)

    def run(self, action, transient):
        if self.state is CircuitState.OPEN:
            remaining = self._opened_until - self._clock()
            if remaining > 0:
                raise CircuitOpen(remaining)
            self._transition(CircuitState.HALF_OPEN)
        try:
            result = action()
        except transient:
            self._failure_count += 1
            if self.state is CircuitState.HALF_OPEN or self._failure_count >= self._failure_threshold:
                self._transition(CircuitState.OPEN)
                self._opened_until = self._clock() + self._cooldown
            raise
        self._failure_count = 0
        self._transition(CircuitState.CLOSED)
        return result
