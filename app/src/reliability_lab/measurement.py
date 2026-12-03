"""Client-side measurements over a fixed eligible workload."""

import math
from collections import Counter
from dataclasses import dataclass

AVAILABILITY_TARGET = 0.995
TIMELY_TARGET = 0.95
LATENCY_TARGET_SECONDS = 0.3
GOOD = frozenset({"success", "expected_business"})
OUTCOMES = GOOD | {
    "timeout", "rate_limited", "server_error", "transport_error", "unexpected",
}


@dataclass(frozen=True)
class Profile:
    name: str
    users: int
    think_seconds: float
    warmup_seconds: int
    measure_seconds: int
    rate_cap: int
    min_samples: int


BASELINE = Profile("baseline", 20, 0.2, 60, 300, 100, 1000)
SMOKE = Profile("smoke", 2, 0.2, 1, 4, 10, 0)
STRESS = Profile("stress-envelope", 20, 0.2, 0, 30, 100, 0)
PROFILES = {profile.name: profile for profile in (BASELINE, SMOKE, STRESS)}
STRESS_LEVELS = ((5, 10), (10, 10), (20, 10))


@dataclass(frozen=True)
class Observation:
    at_seconds: float
    latency_seconds: float
    outcome: str

    def __post_init__(self):
        if self.outcome not in OUTCOMES or not (
            math.isfinite(self.at_seconds)
            and math.isfinite(self.latency_seconds)
            and self.latency_seconds >= 0
        ):
            raise ValueError("invalid performance observation")


def summarize(observations):
    latencies = sorted(o.latency_seconds for o in observations)
    total = len(latencies)
    outcomes = Counter(o.outcome for o in observations)
    available = sum(outcomes[outcome] for outcome in GOOD)
    timely = sum(
        o.outcome in GOOD and o.latency_seconds <= LATENCY_TARGET_SECONDS
        for o in observations
    )
    def percentile(p):
        return latencies[math.ceil(p * total) - 1] if total else None
    return {
        "samples": total,
        "outcomes": {outcome: outcomes[outcome] for outcome in sorted(OUTCOMES)},
        "available_fraction": available / total if total else None,
        "error_fraction": (total - available) / total if total else None,
        "timely_fraction": timely / total if total else None,
        "p50_seconds": percentile(0.5),
        "p95_seconds": percentile(0.95),
        "p99_seconds": percentile(0.99),
    }


def meets_slo(summary):
    return (
        summary["samples"] > 0
        and summary["available_fraction"] >= AVAILABILITY_TARGET
        and summary["timely_fraction"] >= TIMELY_TARGET
    )


def baseline_result(observations, *, qualified_runner):
    start = BASELINE.warmup_seconds
    end = start + BASELINE.measure_seconds
    result = summarize([o for o in observations if start <= o.at_seconds < end])
    result["observed_requests_per_second"] = result["samples"] / BASELINE.measure_seconds
    if not qualified_runner:
        result.update(status="inconclusive", reason="runner not qualified as a dedicated reference")
    elif result["samples"] < BASELINE.min_samples:
        result.update(status="inconclusive", reason="measured requests below the minimum")
    else:
        result["status"] = "pass" if meets_slo(result) else "fail"
    return result


def recovery_result(observations, *, restored_at, drained_at, invariants_intact):
    if invariants_intact is False:
        return {"status": "fail", "reason": "business invariants violated"}
    if (
        restored_at is None or drained_at is None or invariants_intact is None
        or not math.isfinite(restored_at) or not math.isfinite(drained_at)
        or drained_at < restored_at
    ):
        return {"status": "inconclusive", "reason": "independent recovery evidence missing or invalid"}
    if drained_at - restored_at > 60:
        return {"status": "fail", "reason": "backlog drained after the recovery deadline"}
    consecutive = 0
    previous_eligible = False
    eligible_pair = False
    candidate = None
    for start in range(0, 60, 10):
        window = summarize([
            o for o in observations if restored_at + start <= o.at_seconds < restored_at + start + 10
        ])
        current_eligible = window["samples"] >= 100
        ends_after_drain = restored_at + start + 10 >= drained_at
        eligible_pair |= previous_eligible and current_eligible and ends_after_drain
        previous_eligible = current_eligible
        if current_eligible:
            consecutive = consecutive + 1 if meets_slo(window) else 0
        else:
            consecutive = 0
        if consecutive >= 2 and ends_after_drain and candidate is None:
            candidate = start + 10.0
    if candidate is not None:
        return {"status": "pass", "recovered_in_seconds": candidate}
    if not eligible_pair:
        return {"status": "inconclusive", "reason": "no consecutive sufficiently sampled recovery windows through backlog drain"}
    return {"status": "fail", "reason": "two consecutive SLO windows were not reached"}
