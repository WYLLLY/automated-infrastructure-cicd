"""Live rollback proof in a fresh checkout and a dedicated disposable Linux daemon."""

import argparse
import datetime as dt
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from deploy import Target
from lab import Deployment, LocalLab, local_socket
from promotion_store import Store
from release import Docker, PLATFORMS, canonical_local_path, metadata, read_manifest
from verify_m1 import response, wait_for

CHECKOUT = Path(__file__).resolve().parents[1]
PLATFORM_FIXTURE = (
    "    def ready():\n"
    "        if __import__('os').environ.get('P11_ENVIRONMENT') == 'prod-sim':\n"
    "            raise HTTPException(503, 'synthetic rollback fixture')\n"
)


def run_at(checkout, *command, **kwargs):
    return subprocess.run(command, cwd=checkout, check=True, **kwargs)


def build_gate(checkout, arguments, out):
    run_at(checkout, sys.executable, "-u", "scripts/ci_gate.py",
           "--platform", arguments.platform, "--docker-socket", arguments.docker_socket,
           "--trivy", str(arguments.trivy), "--out", str(out), timeout=600)


def fixture_checkout(parent, scratch):
    clone = scratch / "synthetic-bad-source"
    subprocess.run(["git", "clone", "--no-local", "--no-tags", str(parent), str(clone)],
                   check=True, stdout=subprocess.DEVNULL)
    run_at(clone, "git", "remote", "remove", "origin")
    api = clone / "app/src/reliability_lab/api.py"
    source = api.read_text()
    needle = "    def ready():\n"
    if source.count(needle) != 1:
        raise RuntimeError("expected one fixed readiness fixture hook")
    api.write_text(source.replace(needle, PLATFORM_FIXTURE))
    run_at(clone, "git", "add", "app/src/reliability_lab/api.py")
    run_at(clone, "git", "-c", "user.name=Project 11 Synthetic Fixture",
           "-c", "user.email=project11@users.noreply.github.com", "commit",
           "-m", "Fixture: controlled prod-sim readiness failure only")
    return clone


def deploy(arguments, action, gate, sha=None):
    cmd = [
        sys.executable, "-u", "scripts/deploy.py", action, "--gate", str(gate),
        "--platform", arguments.platform, "--docker-socket", arguments.docker_socket,
    ]
    if arguments.provider_mirror:
        cmd.extend(["--provider-mirror", str(arguments.provider_mirror)])
    if sha:
        cmd.extend(["--approve", sha])
    return subprocess.run(cmd, check=False, cwd=CHECKOUT, capture_output=True, text=True, timeout=360)


def require_deploy(result):
    if result.returncode:
        # Only the last CLI error, never a full Docker/Compose environment.
        raise RuntimeError(result.stderr.splitlines()[-1] if result.stderr else "deployment failed")
    print(result.stdout.splitlines()[-1])


def events_for(docker, target, started, finished):
    ctx = docker.call(
        "events", "--since", started, "--until", finished,
        "--filter", "type=container",
        "--filter", "label=com.docker.compose.project=" + target.lab.target.project,
        "--format", "{{json .}}", capture_output=True, text=True, timeout=20,
    )
    return [metadata(line) for line in ctx.stdout.splitlines() if line]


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
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=CHECKOUT).strip():
        parser.error("the source checkout must be clean")
    for env in ("staging", "prod-sim"):
        with socket.socket() as test:
            test.bind(("127.0.0.1", Deployment(CHECKOUT, env).port))
    os.umask(0o077)
    args.work.mkdir(mode=0o700)
    host = local_socket(args.docker_socket)
    docker = Docker(host)
    cleanups = []
    try:
        # Both legitimate build/scan/no-network liveness gates must actually pass.
        good_gate, bad_gate = args.work / "good-gate", args.work / "bad-gate"
        build_gate(CHECKOUT, args, good_gate)
        bad = fixture_checkout(CHECKOUT, args.work)
        build_gate(bad, args, bad_gate)
        good_item = read_manifest(good_gate / "release")
        bad_item = read_manifest(bad_gate / "release")
        assert good_item.image_id != bad_item.image_id and good_item.archive_sha256 != bad_item.archive_sha256
        stage_lab = LocalLab(Deployment(CHECKOUT, "staging"), host, args.provider_mirror)
        prod_lab = LocalLab(Deployment(CHECKOUT, "prod-sim"), host, args.provider_mirror)
        cleanups.extend((stage_lab, prod_lab))
        store = Store(CHECKOUT / ".lab" / "releases", args.platform)
        stage, prod = Target(stage_lab, docker, store), Target(prod_lab, docker, store)
        denied = deploy(args, "promote", good_gate, good_item.archive_sha256)
        assert denied.returncode and "currently staged exact archive" in denied.stderr
        require_deploy(deploy(args, "stage", good_gate))
        denied = deploy(args, "promote", good_gate, "0" * 64)
        assert denied.returncode and "explicit approval" in denied.stderr
        require_deploy(deploy(args, "promote", good_gate, good_item.archive_sha256))
        prior = prod.current()
        old_data = prod.data_fingerprint(good_item)
        code, written = response(
            prod_lab.target, "POST", "/orders",
            body=json.dumps({"sku": "demo-widget", "quantity": 1}),
            headers={"Content-Type": "application/json", "Idempotency-Key": f"p11-m3-{uuid4().hex}",
                     "Authorization": f"Bearer {prod_lab.env['LAB_CLIENT_A_TOKEN']}"},
        )
        assert code == 202
        path = f"/orders/{written['id']}"
        wait_for(lambda: response(prod_lab.target, "GET", path)[1].get("state"), "RESERVED", "pre-promotion write")
        require_deploy(deploy(args, "stage", bad_gate))
        assert response(stage_lab.target, "GET", "/ready")[0] == 200
        started = dt.datetime.now(dt.timezone.utc).isoformat()
        result = deploy(args, "promote", bad_gate, bad_item.archive_sha256)
        finished = dt.datetime.now(dt.timezone.utc).isoformat()
        assert result.returncode and "prior release restored" in result.stderr, result.stderr[-350:]
        trail = events_for(docker, prod, started, finished)
        app_started = [x["Actor"]["Attributes"].get("image") for x in trail if x["Action"] == "start"]
        assert bad_item.tag in app_started and good_item.tag in app_started, app_started
        assert not any(
            x["Action"] == "start" and x["Actor"]["Attributes"].get("com.docker.compose.service") in {"db", "redis", "migrate"}
            for x in trail
        )
        assert prod.current() == prior and not prod.pending_path.exists()
        prod.verify_current(prior)
        assert prod.data_fingerprint(good_item) == old_data
        final_code, final_order = response(prod_lab.target, "GET", path)
        assert final_code == 200 and final_order["state"] == "RESERVED" and final_order["quantity"] == 1
        print("Denied wrong/unstaged approvals; staged candidate started in prod-sim; readiness forced exact image rollback.")
        print("PostgreSQL and Redis containers and volume unchanged; pre-promotion order still RESERVED; no migration restarted.")
    finally:
        failed = []
        for lab in reversed(cleanups):
            try:
                lab.down()
                if (lab.target.state_dir / "infra.tfstate").is_file():
                    lab.tofu("destroy", "-input=false", "-auto-approve", timeout=90)
            except (OSError, ValueError, subprocess.SubprocessError):
                failed.append(lab.target.project)
        if failed:
            raise RuntimeError(f"manual scoped cleanup required for {', '.join(failed)}")


if __name__ == "__main__":
    main()
