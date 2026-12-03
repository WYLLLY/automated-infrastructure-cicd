"""M2 local/hosted-equivalent gate. No external deployment or registry push."""

import argparse
import os
import secrets
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from lab import Deployment, clean_runtime_env
from promotion_store import record_gate
from release import Docker, PLATFORMS, build_release, canonical_local_path, verify_archive
from scanner import scan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", required=True, choices=PLATFORMS)
    parser.add_argument("--docker-socket", required=True)
    parser.add_argument("--trivy", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    os.umask(0o077)
    try:
        args.out = canonical_local_path(args.out)
        if args.out.exists():
            raise ValueError("gate output must be new")
        subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"], cwd=root, check=True)
        docker = Docker(args.docker_socket)
        for environment in ("dev", "staging", "prod-sim"):
            target = Deployment(root, environment)
            config_env = dict(
                clean_runtime_env(os.environ), LAB_RUNTIME=str(target.state_dir),
                LAB_PORT=str(target.port), LAB_BACK=target.back,
                LAB_EDGE=target.edge, LAB_PGDATA=target.database_volume,
                LAB_DB_PASSWORD=secrets.token_hex(32),
                LAB_CLIENT_A_TOKEN=secrets.token_urlsafe(32),
                LAB_CLIENT_B_TOKEN=secrets.token_urlsafe(32),
            )
            subprocess.run(
                ["docker", "--host", docker.host, "compose", "--project-name", target.project,
                 "--env-file", "/dev/null", "-f", "compose.yml", "config", "--quiet"],
                env=config_env, cwd=root, check=True,
            )
        artifact = args.out / "release"
        item = build_release(docker, root, artifact, args.platform)
        if verify_archive(artifact, args.platform) != item:
            raise ValueError("artifact descriptor changed before scan")
        scan(artifact, args.platform, str(args.trivy.resolve()), args.out / "scan-summary.json",
             clean_runtime_env(os.environ), expected=item)
        # Confirm actual archive reload, not merely an already present tag.
        docker.call("image", "rm", item.tag)
        loaded = docker.load(artifact, args.platform, expected=item)
        if loaded != item:
            raise ValueError("the loaded artifact changed since the gate began")
        name = f"p11-ci-smoke-{uuid4().hex}"
        try:
            docker.call(
                "run", "--rm", "--name", name, "--network", "none", "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--platform", args.platform, "-i",
                loaded.image_id, "python", "-", input=(root / "scripts/smoke_release.py").read_bytes(), timeout=60,
            )
        except subprocess.TimeoutExpired:
            docker.call("rm", "--force", name, timeout=15)
            raise
        record_gate(args.out, loaded)
        print(f"Gate passed for {loaded.revision} {loaded.platform} ({loaded.image_id}).")
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"CI gate stopped: {error}\n")


if __name__ == "__main__":
    main()
