"""Live synthetic backup/restore proof with conservative local recovery timing."""

import argparse
import datetime as dt
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

from backup import evidence, session
from backup_archive import manifest_at
from deploy import Target
from lab import Deployment, LocalLab, local_socket
from promotion_store import Store
from release import Docker, PLATFORMS, canonical_local_path
from verify_m1 import response, wait_for

CHECKOUT = Path(__file__).resolve().parents[1]
RPO_SECONDS = 60
RTO_SECONDS = 120


def order(target, quantity, expected="RESERVED"):
    status, created = response(
        target.target, "POST", "/orders",
        body=json.dumps({"sku": "demo-widget", "quantity": quantity}),
        headers={"Content-Type": "application/json",
                 "Idempotency-Key": f"p11-m5-{uuid4().hex}",
                 "Authorization": f"Bearer {target.env['LAB_CLIENT_A_TOKEN']}"},
    )
    if status != 202:
        raise RuntimeError("expected the synthetic order to be accepted")
    path = "/orders/" + created["id"]
    wait_for(lambda: response(target.target, "GET", path)[1].get("state"),
             expected, f"order state {expected}")
    return path


def require_empty(docker, dev):
    rows = docker.call(
        "ps", "--all", "--quiet", "--filter", "label=com.docker.compose.project=" + dev.target.project,
        capture_output=True, timeout=15,
    )
    if rows.stdout.strip():
        raise RuntimeError("preflight unexpectedly left target containers")
    volume = docker.call("volume", "inspect", dev.target.database_volume,
                         check=False, capture_output=True, timeout=15)
    if volume.returncode == 0 or b"no such volume" not in volume.stderr.lower():
        raise RuntimeError("preflight unexpectedly left a target volume or could not prove absence")


def run_cli(*args, **kwargs):
    return subprocess.run([sys.executable, "-u", *args], cwd=CHECKOUT, timeout=kwargs.pop("timeout", 360), **kwargs)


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
    for env in ("staging", "dev"):
        with socket.socket() as test:
            test.bind(("127.0.0.1", Deployment(CHECKOUT, env).port))
    os.umask(0o077)
    host = local_socket(args.docker_socket)
    docker = Docker(host)
    cmd = ["--platform", args.platform, "--docker-socket", host]
    extra = ["--provider-mirror", str(args.provider_mirror)] if args.provider_mirror else []
    gate = args.work / "gate"
    run_cli("scripts/ci_gate.py", *cmd, "--trivy", str(args.trivy), "--out", str(gate),
            timeout=650, check=True)
    staging = LocalLab(Deployment(CHECKOUT, "staging"), host, args.provider_mirror)
    dev = LocalLab(Deployment(CHECKOUT, "dev"), host, args.provider_mirror)
    try:
        run_cli("scripts/deploy.py", "stage", "--gate", str(gate), *cmd, *extra, check=True)
        store = Store(CHECKOUT / ".lab" / "releases", args.platform)
        staging_target = Target(staging, docker, store)
        active = staging_target.current()
        release = staging_target.verify_current(active)
        fingerprint = staging_target.data_fingerprint(release)
        pre = order(staging, 1)
        archive = args.work / "backup"
        frozen = []
        try:
            # Positive pre-snapshot WAITING fixture via normal API on this
            # stage only. Prevent delivery deterministically just for export.
            for service in ("relay", "worker"):
                cid = staging_target.container(release, service)["Id"]
                docker.call("pause", cid, timeout=10)
                frozen.append(cid)
            waiting = order(staging, 2, "WAITING")
            run_cli("scripts/backup.py", "backup", "--archive", str(archive), *cmd, check=True)
        finally:
            for cid in reversed(frozen):
                docker.call("unpause", cid, timeout=10)
        info = manifest_at(archive)
        counts = {name: result["count"] for name, result in info["evidence"]["tables"].items()}
        assert counts == {"inventory": 1, "orders": 2, "outbox": 2, "reservations": 1,
                          "processed_events": 1, "idempotency_keys": 2}
        wait_for(lambda: response(staging.target, "GET", waiting)[1].get("state"), "RESERVED", "source replay")
        post = order(staging, 3)

        # Both malformed SHA approval and a realistic one-byte corruption must
        # refuse before any target DB container or volume is created.
        require_empty(docker, dev)
        corrupted = args.work / "corrupted-copy"
        shutil.copytree(archive, corrupted)
        with (corrupted / "database.dump").open("r+b") as synthetic:
            synthetic.seek(-1, os.SEEK_END)
            value = synthetic.read(1)
            synthetic.seek(-1, os.SEEK_END)
            synthetic.write(bytes([value[0] ^ 1]))
        common = ("scripts/backup.py", "restore", "--gate", str(gate), *cmd, *extra)
        negative = run_cli(*common, "--archive", str(corrupted), "--approve", info["archive_sha256"],
                           capture_output=True, text=True)
        assert negative.returncode and "checksum or size did not match" in negative.stderr
        require_empty(docker, dev)
        negative = run_cli(*common, "--archive", str(archive), "--approve", "0" * 64,
                           capture_output=True, text=True)
        assert negative.returncode and "approval must match" in negative.stderr
        require_empty(docker, dev)
        assert staging_target.data_fingerprint(release) == fingerprint

        incident = dt.datetime.now(dt.timezone.utc)
        oldest = dt.datetime.fromisoformat(info["snapshot_not_before_utc"])
        latest = dt.datetime.fromisoformat(info["snapshot_observed_utc"])
        rpo_upper = (incident - oldest).total_seconds()
        rpo_lower = (incident - latest).total_seconds()
        started = time.monotonic()
        run_cli(*common, "--archive", str(archive), "--approve", info["archive_sha256"], check=True)
        dev_target = Target(dev, docker, store)
        assert dev_target.current() == active
        assert dev_target.verify_current(active) == release
        restored, historic = response(dev.target, "GET", pre)
        assert restored == 200 and historic["state"] == "RESERVED" and historic["quantity"] == 1
        assert response(dev.target, "GET", post)[0] == 404
        wait_for(lambda: response(dev.target, "GET", waiting)[1].get("state"), "RESERVED", "restored waiting event")
        with session(docker, dev_target.container(release, "db")["Id"]) as process:
            finished = evidence(process)
            assert all(finished["tables"][name]["count"] == 2 for name in (
                "orders", "outbox", "reservations", "processed_events", "idempotency_keys",
            ))
        rto = time.monotonic() - started
        assert 0 <= rpo_lower <= rpo_upper <= RPO_SECONDS
        assert 0 < rto <= RTO_SECONDS
        # Recovery is independent of the source and still accepts new work.
        dev_data = dev_target.data_fingerprint(release)
        assert dev_data[-1] == dev.target.database_volume and dev_data[-1] != fingerprint[-1]
        assert response(staging.target, "GET", pre)[0] == 200
        code, current_post = response(staging.target, "GET", post)
        assert code == 200 and current_post["state"] == "RESERVED" and current_post["quantity"] == 3
        assert staging_target.data_fingerprint(release) == fingerprint
        for action in ("up", "down"):
            legacy = run_cli("scripts/lab.py", "dev", action, "--docker-socket", host,
                             capture_output=True, text=True, timeout=10)
            assert legacy.returncode and "legacy lifecycle refuses an active" in legacy.stderr
            assert dev_target.data_fingerprint(release) == dev_data
        dev_target.verify_current(active)
        order(dev, 4)
        print("Checksum/approval refused before target provisioning; restored six exact table proofs and verified all invariants.")
        print("Source staging volume/containers preserved; dev read pre-snapshot row, excluded later row, and accepted a new order.")
        print("A pre-snapshot WAITING event was republished to empty dev Redis and reserved exactly once; guarded legacy dev up/down left restore unchanged.")
        print(f"Observed drill RPO window {rpo_lower:.3f}–{rpo_upper:.3f}s (target <= {RPO_SECONDS}s); "
              f"RTO {rto:.2f}s (target <= {RTO_SECONDS}s).")
    finally:
        failures = []
        for lab in (dev, staging):
            try:
                lab.teardown_test_stack()
                if (lab.target.state_dir / "infra.tfstate").is_file():
                    lab.tofu("destroy", "-input=false", "-auto-approve", timeout=90)
            except (OSError, ValueError, subprocess.SubprocessError):
                failures.append(lab.target.project)
        if failures:
            raise RuntimeError(f"manual scoped cleanup required for {', '.join(failures)}")


if __name__ == "__main__":
    main()
