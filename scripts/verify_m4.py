"""Live private staging alert drill; only its own disposable Redis is interrupted."""

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from deploy import Target, lock
from lab import Deployment, LocalLab, local_socket
from monitor import OPS
from promotion_store import Store
from release import Docker, PLATFORMS, canonical_local_path, metadata
from verify_m1 import response

CHECKOUT = Path(__file__).resolve().parents[1]
DEADLINE = 120
READ_PRIVATE = """
import http.client, json, sys, urllib.parse
checks = {
    'dashboard': ('grafana', 3000, '/api/dashboards/uid/p11-staging'),
    'events': ('alert-sink', 8091, '/events'),
}
queries = {
    'ready': 'p11_api_ready',
    'traffic': 'sum(lab_http_requests_total)',
    'latency': 'sum(lab_http_request_duration_seconds_count)',
    'errors': 'sum(lab_http_requests_total{route="ready",outcome="server_error"})',
    'bounded': 'lab_http_requests_total',
}
name = sys.argv[1]
if name in queries:
    checks[name] = ('prometheus', 9090, '/api/v1/query?' + urllib.parse.urlencode({'query': queries[name]}))
host, port, path = checks[name]
connection = http.client.HTTPConnection(host, port, timeout=2)
try:
    connection.request('GET', path)
    result = connection.getresponse()
    if result.status != 200: raise RuntimeError('internal health endpoint is not ready')
    payload = result.read(131073)
    if len(payload) > 131072: raise ValueError('oversized internal evidence')
    print(json.dumps(json.loads(payload), separators=(',', ':')))
finally:
    connection.close()
"""


class Checks:
    def __init__(self, target, item):
        self.target, self.item = target, item

    def read(self, name):
        cid = self.target.container(self.item, "health-probe")["Id"]
        observed = self.target.docker.call(
            "exec", cid, "python", "-c", READ_PRIVATE, name, capture_output=True, timeout=6,
        )
        return metadata(observed.stdout)

    def series(self, name):
        response = self.read(name)
        if response["status"] != "success":
            raise ValueError("private query failed")
        return response["data"]["result"]

    def scalar(self, name):
        samples = self.series(name)
        return float(samples[0]["value"][1]) if len(samples) == 1 else None


def wait(check, deadline, what):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        try:
            result = check()
            if result:
                return result
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            pass
        time.sleep(0.35)
    raise RuntimeError(f"timed out waiting for {what}")


def assert_private(target, item):
    network = target.lab.target.project + "-ops"
    inspected = target.docker.call("network", "inspect", network, capture_output=True, timeout=10)
    assert metadata(inspected.stdout)[0]["Internal"] is True
    for service in OPS:
        container = target.container(item, service)
        assert not container["HostConfig"]["PortBindings"]
        assert not container["HostConfig"]["Binds"] or all("/var/run/docker.sock" not in p for p in container["HostConfig"]["Binds"])
        assert set(container["NetworkSettings"]["Networks"]) == {network}
    api = target.container(item, "api")
    assert set(api["NetworkSettings"]["Networks"]) == {network, target.lab.target.back, target.lab.target.edge}
    assert response(target.lab.target, "GET", "/metrics", decode=False)[0] == 404


def drill(target, item):
    checks = Checks(target, item)
    assert_private(target, item)
    wait(lambda: checks.scalar("ready") == 1.0, 30, "private successful readiness scrape")
    assert wait(lambda: checks.read("dashboard").get("dashboard"), 30, "provisioned Grafana dashboard")["uid"] == "p11-staging"
    assert response(target.lab.target, "GET", "/live")[0] == 200
    wait(lambda: (checks.scalar("traffic") or 0) > 0 and (checks.scalar("latency") or 0) > 0,
         20, "traffic and latency metrics")
    before_error = checks.scalar("errors") or 0
    before_events = wait(lambda: {"events": checks.read("events")}, 20, "local sink readiness")["events"]
    seq = max((x["sequence"] for x in before_events), default=0)

    def next_state(status, after):
        return next((e for e in checks.read("events") if e["sequence"] > after and e["status"] == status), None)

    begin = time.monotonic()
    try:
        # Fixed own stage service, no external target or arbitrary fault input.
        target.compose(item, "stop", "--timeout", "3", "redis", timeout=15)
        assert response(target.lab.target, "GET", "/ready")[0] == 503
        firing = wait(lambda: next_state("firing", seq), 45, "firing delivery to the private sink")
        fired_elapsed = time.monotonic() - begin
        wait(lambda: (checks.scalar("errors") or 0) > before_error, 20, "real recorded HTTP error")
    finally:
        restore = time.monotonic()
        target.compose(item, "start", "redis", timeout=15)
    target.smoke()
    resolved = wait(lambda: next_state("resolved", firing["sequence"]), 45, "resolved delivery to private sink")
    resolved_elapsed = time.monotonic() - restore
    wait(lambda: checks.scalar("ready") == 1.0, 15, "restored readiness scrape")
    assert resolved["sequence"] > firing["sequence"]
    assert fired_elapsed < DEADLINE and resolved_elapsed < DEADLINE
    series = checks.series("bounded")
    assert 0 < len(series) <= 90
    for row in series:
        labels = row["metric"]
        assert set(labels) == {"__name__", "instance", "job", "route", "method", "outcome"}
        assert labels["route"] in {"orders", "order", "ready", "live", "other"}
        assert labels["method"] in {"GET", "POST", "other"}
        assert labels["outcome"] in {"served", "conflict", "rate_limited", "server_error", "client_error", "other_status"}
    print(f"Observed 503 + delivered FIRING {fired_elapsed:.2f}s after interruption; RESOLVED {resolved_elapsed:.2f}s after restore.")
    print("Prometheus traffic/error/latency/health and bounded labels verified; Grafana dashboard private and provisioned.")
    print("Monitoring added no host ports and did not publish /metrics through Nginx.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docker-socket", required=True)
    parser.add_argument("--platform", required=True, choices=PLATFORMS)
    parser.add_argument("--trivy", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--provider-mirror", type=Path)
    args = parser.parse_args()
    args.work = canonical_local_path(args.work)
    if not __debug__ or (CHECKOUT / ".lab").exists() or args.work.exists() or args.work.is_relative_to(CHECKOUT):
        parser.error("use assertions, a fresh checkout and a new private scratch directory outside it")
    with socket.socket() as test:
        test.bind(("127.0.0.1", Deployment(CHECKOUT, "staging").port))
    os.umask(0o077)
    host = local_socket(args.docker_socket)
    docker = Docker(host)
    gate = args.work / "gate"
    cmd = ["--platform", args.platform, "--docker-socket", host]
    subprocess.run([sys.executable, "-u", "scripts/ci_gate.py", *cmd, "--trivy",
                    str(args.trivy), "--out", str(gate)], cwd=CHECKOUT, check=True, timeout=650)
    lab = LocalLab(Deployment(CHECKOUT, "staging"), host, args.provider_mirror)
    try:
        deploy = [sys.executable, "-u", "scripts/deploy.py", "stage", "--gate", str(gate), *cmd]
        if args.provider_mirror:
            deploy += ["--provider-mirror", str(args.provider_mirror)]
        subprocess.run(deploy, cwd=CHECKOUT, check=True, timeout=360)
        subprocess.run([sys.executable, "-u", "scripts/monitor.py", *cmd],
                       cwd=CHECKOUT, check=True, timeout=300)
        store = Store(CHECKOUT / ".lab" / "releases", args.platform)
        target = Target(lab, docker, store)
        active = target.current()
        item = target.verify_current(active)
        starting_data = target.data_fingerprint(item)
        starting_api = target.container(item, "api")["Id"]
        with lock(CHECKOUT / ".lab" / "promotion.lock"), lock(lab.target.state_dir / ".command-lock"):
            target.compose(item, "stop", "--timeout", "3", "alert-sink", timeout=15)
            assert target.container(item, "alert-sink")["State"]["Running"] is False
        subprocess.run([sys.executable, "-u", "scripts/monitor.py", *cmd],
                       cwd=CHECKOUT, check=True, timeout=300)
        with lock(CHECKOUT / ".lab" / "promotion.lock"), lock(lab.target.state_dir / ".command-lock"):
            assert target.container(item, "alert-sink")["State"]["Running"] is True
            assert target.container(item, "api")["Id"] == starting_api
            assert target.data_fingerprint(item) == starting_data
            print("Existing marker with stopped local sink was reconciled; app and data unchanged.")
            drill(target, target.verify_current(active))
    finally:
        lab.teardown_test_stack()
        if (lab.target.state_dir / "infra.tfstate").is_file():
            lab.tofu("destroy", "-input=false", "-auto-approve", timeout=90)


if __name__ == "__main__":
    main()
