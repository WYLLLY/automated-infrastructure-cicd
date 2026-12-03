"""Capped normal-order workloads against the one disposable lab API."""

import argparse
import itertools
import json
import os
import platform
import random
import re
import sys
import time
from dataclasses import asdict
from importlib.metadata import version
from uuid import uuid4

import gevent
from gevent.lock import Semaphore
import httpx
from locust import HttpUser, constant, task
from locust.env import Environment

from reliability_lab.fixture_identity import FixtureIdentity
from reliability_lab.measurement import (
    BASELINE, PROFILES, STRESS_LEVELS, Observation, baseline_result, summarize,
)

from reliability_lab.performance_contract import evaluate_order, unexpected_http_outcome, verify_target

WORKLOAD_SEED = 4107


def lab_target():
    return verify_target(os.environ.get("LAB_BASE_URL"), os.environ.get("LAB_PERFORMANCE_MODE"))


def check_lab_ready(target):
    if target != lab_target():
        raise ValueError("only the fixed local benchmark configuration is allowed")
    with httpx.Client(base_url=target, timeout=2, trust_env=False, follow_redirects=False) as client:
        schema = client.get("/openapi.json").raise_for_status().json()
        if (
            schema.get("info", {}).get("title") != "Distributed Reliability Lab"
            or not {"/orders", "/orders/{order_id}", "/ready"}.issubset(schema.get("paths", {}))
            or client.get("/ready").raise_for_status().json() != {"status": "ready"}
        ):
            raise RuntimeError("expected ready lab API was not found")


class Pace:
    def __init__(self, maximum, stop):
        self.lock = Semaphore()
        self.interval = 1 / maximum
        self.next = 0.0
        self.stop = stop

    def wait(self):
        with self.lock:
            now = time.monotonic()
            if now >= self.stop or self.next >= self.stop:
                return False
            if now < self.next:
                gevent.sleep(self.next - now)
            now = time.monotonic()
            self.next = now + self.interval
            return now < self.stop


def _response_outcome(response, expected_status, expected_id, expected_quantity):
    from requests.exceptions import Timeout

    error = getattr(response, "error", None)
    unexpected = unexpected_http_outcome(
        response.status_code, expected_status, timed_out=isinstance(error, Timeout)
    )
    if unexpected is not None:
        return unexpected, None
    try:
        body = response.json()
    except ValueError:
        return "unexpected", None
    # The normal workload declares no negative business cases.
    return evaluate_order(body, expected_id, expected_quantity)


def run_profile(profile, target, fixture_token):
    # Revalidate at the only load entry point; no external caller can choose a
    # host, concurrency, duration or URL path through arguments or Locust CLI.
    if target != lab_target() or profile is not PROFILES.get(profile.name):
        raise ValueError("only the fixed local benchmark configuration is allowed")
    check_lab_ready(target)
    samples = []
    inflight = {}
    ordinal = itertools.count()
    request_ids = itertools.count()
    run_id = uuid4().hex
    start = time.monotonic()
    stop = start + profile.warmup_seconds + profile.measure_seconds
    pacing = Pace(profile.rate_cap, stop)

    class LabUser(HttpUser):
        host = target
        wait_time = constant(profile.think_seconds)

        def on_start(self):
            self.client.trust_env = False
            self.number = next(ordinal)
            self.generator = random.Random(WORKLOAD_SEED + self.number)
            self.sequence = 0
            self.last_seen = None

        @task
        def normal_order_traffic(self):
            if not pacing.wait():
                return
            marker = next(request_ids)
            started = time.monotonic()
            if started >= stop:
                return
            inflight[marker] = started
            # One request per task. Read only a validated ID received from this
            # lab, otherwise create a synthetic order with its own key.
            if self.last_seen:
                read_id, quantity = self.last_seen
                self.last_seen = None
                with self.client.get(
                    f"/orders/{read_id}", name="/orders/:id", timeout=(0.8, 0.8),
                    allow_redirects=False, catch_response=True,
                ) as response:
                    outcome, _ = _response_outcome(response, 200, read_id, quantity)
                    if outcome in {"success", "expected_business"}:
                        response.success()
                    else:
                        response.failure(outcome)
            else:
                self.sequence += 1
                quantity = self.generator.randint(1, 2)
                with self.client.post(
                    "/orders", name="/orders", timeout=(0.8, 0.8),
                    allow_redirects=False, catch_response=True,
                    json={"sku": "demo-widget", "quantity": quantity},
                    headers={
                        "Authorization": f"Bearer {fixture_token}",
                        "Idempotency-Key": f"load-{run_id}-{self.number}-{self.sequence}",
                    },
                ) as response:
                    outcome, identity = _response_outcome(response, 202, None, quantity)
                    self.last_seen = (identity, quantity) if identity else None
                    if outcome in {"success", "expected_business"}:
                        response.success()
                    else:
                        response.failure(outcome)
            samples.append(Observation(started - start, time.monotonic() - started, outcome))
            inflight.pop(marker)

    environment = Environment(user_classes=[LabUser], host=target)
    runner = environment.create_local_runner()
    try:
        if profile.name == "stress-envelope":
            for users, duration in STRESS_LEVELS:
                runner.start(users, spawn_rate=users)
                gevent.sleep(duration)
        else:
            runner.start(profile.users, spawn_rate=profile.users)
            gevent.sleep(profile.warmup_seconds + profile.measure_seconds)
        # Admit nothing beyond the duration. Grant existing attempts a short
        # and bounded grace period, then record unresolved attempts as timeouts.
        gevent.sleep(2)
    finally:
        runner.quit()
    for started in inflight.values():
        samples.append(Observation(started - start, time.monotonic() - started, "timeout"))
    return samples


def performance_report(profile, samples, *, qualified_runner, revision):
    qualified_runner = bool(qualified_runner and re.fullmatch(r"[a-f0-9]{40,64}", revision))
    if profile is BASELINE:
        stats = baseline_result(samples, qualified_runner=qualified_runner)
    else:
        stats = summarize([
            item for item in samples
            if profile.warmup_seconds <= item.at_seconds
            < profile.warmup_seconds + profile.measure_seconds
        ])
        stats["observed_requests_per_second"] = stats["samples"] / profile.measure_seconds
        stats.update(status="smoke" if profile.name == "smoke" else "exploratory")
        if profile.name == "stress-envelope":
            cursor = 0
            stats["stages"] = []
            for users, duration in STRESS_LEVELS:
                phase = summarize([
                    item for item in samples if cursor <= item.at_seconds < cursor + duration
                ])
                stats["stages"].append({
                    "users": users, "seconds": duration, "observed_requests_per_second": phase["samples"] / duration,
                    **phase,
                })
                cursor += duration
    return {
        "profile": asdict(profile), "recorded_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "revision": revision, "seed": WORKLOAD_SEED,
        "runtime": {"python": platform.python_version(), "arch": platform.machine(),
                    "os": platform.system(), "visible_cpus": os.cpu_count(), "locust": version("locust")},
        "result": stats,
        "production_sla": False,
        "recovery": "not measured by this profile",
    }


def main():
    parser = argparse.ArgumentParser(description="Run the capped disposable-lab measurement")
    parser.add_argument("--profile", choices=PROFILES, required=True)
    parser.add_argument("--dedicated-reference", action="store_true")
    args = parser.parse_args()
    profile = PROFILES[args.profile]
    if args.dedicated_reference and (profile is not BASELINE or os.getenv("CI") == "true"):
        parser.error("only the baseline on a dedicated non-CI runner can qualify")
    revision = os.getenv("LAB_REVISION", "not recorded")
    if args.dedicated_reference and not re.fullmatch(r"[a-f0-9]{40,64}", revision):
        parser.error("a complete Git SHA in LAB_REVISION is required for qualification")
    target = lab_target()
    fixtures = FixtureIdentity.from_env()
    report = performance_report(
        profile, run_profile(profile, target, fixtures.client_a_token),
        qualified_runner=args.dedicated_reference, revision=revision,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    result = report["result"]
    if profile.name == "smoke" and (result["samples"] < 4 or result["error_fraction"] != 0):
        sys.exit(1)
    if result["status"] == "fail":
        sys.exit(1)


if __name__ == "__main__":
    main()
