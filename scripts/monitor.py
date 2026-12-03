"""Add private monitoring to a verified staging deployment; never exposes a port."""

import argparse
import os
import subprocess
from pathlib import Path

from deploy import DeploymentFailure, Target, lock
from lab import Deployment, LocalLab, local_socket
from promotion_store import Store, atomic_json
from release import Docker, PLATFORMS, metadata

OPS = ("health-probe", "alert-sink", "prometheus", "alertmanager", "grafana")


def enable(target):
    target.assert_clean()
    active = target.current()
    if active is None:
        raise DeploymentFailure("stage a verified artifact before enabling monitoring")
    item = target.verify_current(active)
    stable_data = target.data_fingerprint(item)
    marker = target.lab.target.state_dir / "monitoring-enabled.json"
    if marker.is_file():
        return
    network = target.docker.call(
        "network", "inspect", target.lab.target.project + "-ops", capture_output=True, timeout=15,
    )
    if metadata(network.stdout)[0]["Internal"] is not True:
        raise DeploymentFailure("expected the private OpenTofu staging operations network")
    try:
        # Fixed pinned monitoring images only. No application rebuild or pull.
        target.compose(item, "pull", *OPS, monitoring=True, timeout=180)
        target.compose(item, "up", "--detach", "--no-build", "--pull", "never", "--no-deps",
                       "--wait", "--wait-timeout", "35", *OPS, "api", monitoring=True, timeout=60)
        target.check_runtime(item)
        target.smoke()
        if target.data_fingerprint(item) != stable_data:
            raise DeploymentFailure("monitoring unexpectedly changed data service identity")
        atomic_json(marker, {"enabled": True})
    except Exception:
        target.compose(item, "stop", *OPS, monitoring=True, timeout=45)
        target.compose(item, "up", "--detach", "--no-build", "--pull", "never", "--no-deps",
                       "--wait", "--wait-timeout", "28", "api", monitoring=False, timeout=50)
        target.check_runtime(item)
        target.smoke()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Use only a dedicated disposable Linux lab.")
    parser.add_argument("--platform", required=True, choices=PLATFORMS)
    parser.add_argument("--docker-socket", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        host = local_socket(args.docker_socket)
        docker = Docker(host)
        if docker.platform() != args.platform:
            raise ValueError("the selected local daemon is not the expected platform")
        root = Path(__file__).resolve().parents[1]
        lab = LocalLab(Deployment(root, "staging"), host)
        with lock(root / ".lab" / "promotion.lock"), lock(lab.target.state_dir / ".command-lock"):
            enable(Target(lab, docker, Store(root / ".lab" / "releases", args.platform)))
        print("Private staging monitoring enabled; no host ports added.")
    except (ValueError, OSError, subprocess.SubprocessError, DeploymentFailure) as error:
        parser.exit(1, f"monitoring stopped: {error}\n")


if __name__ == "__main__":
    main()
