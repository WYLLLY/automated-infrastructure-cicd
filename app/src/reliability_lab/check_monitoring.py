"""Check the exact internal monitoring endpoints on the Compose network."""

import os
import time

import httpx


def check():
    if os.getenv("LAB_PERFORMANCE_MODE") != "isolated":
        raise ValueError("monitoring check requires the isolated Compose profile")
    deadline = time.monotonic() + 45
    with httpx.Client(timeout=2, trust_env=False, follow_redirects=False) as client:
        while time.monotonic() < deadline:
            try:
                prom = client.get(
                    "http://prometheus:9090/api/v1/query", params={"query": 'up{job=~"lab-.*"}'}
                ).raise_for_status().json()
                outcomes = {
                    value["metric"]["job"]: value["value"][1]
                    for value in prom["data"]["result"]
                }
                dashboard = client.get(
                    "http://grafana:3000/api/dashboards/uid/distributed-reliability"
                ).raise_for_status().json()
                if (
                    all(outcomes.get(job) == "1" for job in ("lab-api", "lab-worker", "lab-relay"))
                    and dashboard["dashboard"]["title"] == "Distributed Reliability Lab"
                ):
                    print("Three lab targets scraped and dashboard provisioned.")
                    return
            except (httpx.HTTPError, KeyError, ValueError):
                pass
            time.sleep(1)
    raise RuntimeError("internal Prometheus targets or Grafana provisioning did not become ready")


if __name__ == "__main__":
    check()
