"""Export synthetic staging data or restore it into fresh isolated dev only."""

import argparse
import datetime as dt
import hmac
import os
import re
import select
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

try:
    from .backup_archive import DUMP, LIMIT, MANIFEST, validate_dump, verified_backup, verify_counts
    from .deploy import DeploymentFailure, Target, lock
    from .lab import Deployment, LocalLab, local_socket
    from .promotion_store import Store, atomic_json, sync_directory
    from .release import Docker, PLATFORMS, canonical_local_path, file_digest, metadata, regular_file
except ImportError:
    from backup_archive import DUMP, LIMIT, MANIFEST, validate_dump, verified_backup, verify_counts
    from deploy import DeploymentFailure, Target, lock
    from lab import Deployment, LocalLab, local_socket
    from promotion_store import Store, atomic_json, sync_directory
    from release import Docker, PLATFORMS, canonical_local_path, file_digest, metadata, regular_file

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = re.compile(rb"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{8}-[0-9]+")
PSQL = ("psql", "-X", "-qAt", "-U", "lab", "-d", "lab", "-v", "ON_ERROR_STOP=1")
OVER_BUDGET = (
    "SELECT " + " OR ".join(
        f"EXISTS (SELECT 1 FROM {table} OFFSET 20000)"
        for table in sorted(("inventory", "orders", "outbox", "processed_events", "reservations", "idempotency_keys"))
    ) + ";\n"
).encode()
PG_VERSION = b"SHOW server_version_num;\n"


def utc_now():
    return dt.datetime.now(dt.timezone.utc)


def line(process, statement, *, timeout=12):
    process.stdin.write(statement)
    process.stdin.flush()
    deadline = time.monotonic() + timeout
    reply = bytearray()
    while len(reply) < 32768:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
            raise DeploymentFailure("database evidence read timed out")
        chunk = os.read(process.stdout.fileno(), min(4096, 32768 - len(reply)))
        if not chunk:
            break
        reply.extend(chunk)
        if b"\n" in chunk:
            payload, _, trailing = reply.partition(b"\n")
            if payload and not trailing:
                return bytes(payload)
            break
    raise DeploymentFailure("database did not return bounded evidence")


@contextmanager
def session(docker, db_id):
    process = subprocess.Popen(
        ["docker", "--host", docker.host, "exec", "-i", db_id, *PSQL],
        env=docker.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    try:
        # Keep the exported snapshot transaction open through pg_dump.
        yield process
    except DeploymentFailure:
        if process.poll() is None:
            process.terminate()
        raise
    finally:
        process.stdin.close()
        process.stdout.close()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def evidence(process):
    budget = line(process, OVER_BUDGET)
    if budget != b"f":
        raise ValueError("the database exceeds the synthetic proof budget")
    query = (ROOT / "infra/recovery/evidence.sql").read_bytes()
    return verify_counts(metadata(line(process, query + b"\n")))


def version(process):
    reported = line(process, PG_VERSION)
    if not reported.isdigit() or int(reported) // 10000 != 17:
        raise ValueError("expected PostgreSQL major version 17 in this recovery lab")


def database_id(target, item):
    target.data_fingerprint(item)
    return target.container(item, "db")["Id"]


def write_dump(docker, db_id, snapshot, output):
    command = [
        "docker", "--host", docker.host, "exec", db_id, "pg_dump",
        "--username=lab", "--dbname=lab", "--format=custom", "--schema=public", "--no-owner",
        "--no-acl", "--snapshot=" + snapshot.decode("ascii"),
    ]
    process = subprocess.Popen(command, env=docker.env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        until = time.monotonic() + 60
        size = 0
        with output.open("xb") as target:
            while True:
                left = until - time.monotonic()
                if left <= 0 or not select.select([process.stdout], [], [], left)[0]:
                    raise DeploymentFailure("database dump deadline exceeded")
                block = os.read(process.stdout.fileno(), 1024**2)
                if not block:
                    break
                size += len(block)
                if size > LIMIT:
                    raise DeploymentFailure("database dump exceeds the synthetic byte budget")
                target.write(block)
            if process.wait(timeout=max(0.1, until - time.monotonic())) != 0:
                raise DeploymentFailure("read-only PostgreSQL dump failed")
            target.flush()
            os.fsync(target.fileno())
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        process.stdout.close()


def backup(target, output):
    output = canonical_local_path(output)
    if target.name != "staging" or output.exists():
        raise ValueError("backup requires staging and a new archive directory")
    target.assert_clean()
    active = target.current()
    if active is None:
        raise DeploymentFailure("stage an exact verified release before exporting")
    item = target.verify_current(active)
    db_id = database_id(target, item)
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".p11-backup-") as temp:
        prepared = Path(temp) / "archive"
        prepared.mkdir(mode=0o700)
        dump = prepared / DUMP
        with session(target.docker, db_id) as process:
            started = utc_now()
            snap = line(process, b"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
                                 b"SET LOCAL TIME ZONE 'UTC';\nSELECT pg_export_snapshot();\n")
            observed = utc_now()
            if SNAPSHOT.fullmatch(snap) is None:
                raise DeploymentFailure("failed to obtain the exact read-only database snapshot")
            version(process)
            proof = evidence(process)
            write_dump(target.docker, db_id, snap, dump)
        with regular_file(dump, LIMIT) as source:
            checksum, size = file_digest(source, LIMIT)
        validate_dump(dump, size, checksum)
        result = {
            "schema": 1, "kind": "pg_dump-custom-synthetic-lab", "source": "staging",
            "postgres_major": 17,
            "release_archive_sha256": item.archive_sha256, "release_image_id": item.image_id,
            "archive_sha256": checksum, "archive_bytes": size,
            "snapshot_not_before_utc": started.isoformat(), "snapshot_observed_utc": observed.isoformat(),
            "evidence": proof,
        }
        atomic_json(prepared / MANIFEST, result)
        os.rename(prepared, output)
        sync_directory(output.parent)
    return result


def ensure_unoccupied(target):
    scope = target.lab.target
    response = target.docker.call(
        "ps", "--all", "--quiet", "--filter", "label=com.docker.compose.project=" + scope.project,
        capture_output=True, timeout=10,
    )
    if response.stdout.strip():
        raise DeploymentFailure("restore requires an unused target project with no containers")
    for suffix in ("-back", "-edge", "-ops"):
        network = target.docker.call("network", "inspect", scope.project + suffix,
                                     check=False, capture_output=True, timeout=10)
        if network.returncode == 0 or b"not found" not in network.stderr.lower():
            raise DeploymentFailure("restore requires a fresh target network namespace")


def restore(target, gate, archive, approval):
    if target.name != "dev":
        raise ValueError("restore target must be fresh dev, never staging or prod-sim")
    # Reject corrupt, wrong-length and wrong-format bytes before inspecting
    # or provisioning target Docker resources or running database processes.
    with verified_backup(archive) as (info, dump):
        if not hmac.compare_digest(info["archive_sha256"], approval):
            raise ValueError("restore approval must match the exact backup checksum")
        target.assert_clean()
        if target.current() is not None:
            raise DeploymentFailure("refusing to restore over an active target")
        ensure_unoccupied(target)
        candidate = target.store.import_release(gate, now=utc_now())
        if (
            candidate.archive_sha256 != info["release_archive_sha256"]
            or candidate.image_id != info["release_image_id"]
        ):
            raise ValueError("restore requires the exact app release recorded with the backup")
        item = target.store.lookup(candidate)
        target.preflight(candidate, None)  # Existing PG volume or incompatible SQL is rejected before provisioning.
        target.begin(candidate, None)
        target.bootstrap_data(item)  # Deliberately do not run migration or seed.
        redis_id = target.container(item, "redis")["Id"]
        stream_size = target.docker.call(
            "exec", redis_id, "redis-cli", "XLEN", "lab:order-events", capture_output=True, timeout=10,
        ).stdout.strip()
        if stream_size != b"0":
            raise DeploymentFailure("restore expects a fresh empty Redis stream")
        db_id = database_id(target, item)
        with dump.open("rb") as source:
            target.docker.call(
                "exec", "-i", db_id, "pg_restore", "--username=lab", "--dbname=lab",
                "--schema=public", "--single-transaction", "--exit-on-error", "--no-owner", "--no-acl",
                stdin=source, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
            )
        with session(target.docker, db_id) as process:
            version(process)
            first = line(process, b"SET TIME ZONE 'UTC';\n" + OVER_BUDGET)
            if first != b"f":
                raise DeploymentFailure("restored database exceeds the synthetic proof budget")
            if evidence(process) != info["evidence"]:
                raise DeploymentFailure("restored database did not match the exported snapshot")
        target.apply(candidate, never_recreate_data=True)
        target.commit(candidate)
        return info


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Use only a dedicated disposable Linux lab.")
    parser.add_argument("action", choices=("backup", "restore"))
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--platform", required=True, choices=PLATFORMS)
    parser.add_argument("--docker-socket", required=True)
    parser.add_argument("--provider-mirror", type=Path)
    parser.add_argument("--gate", type=Path)
    parser.add_argument("--approve")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "restore" and (not args.gate or not args.approve):
            raise ValueError("restore requires --gate and exact backup checksum --approve")
        if args.action == "backup" and (args.gate or args.approve):
            raise ValueError("backup does not accept a replacement gate or approval")
        host = local_socket(args.docker_socket)
        docker = Docker(host)
        if docker.platform() != args.platform:
            raise ValueError("the selected local daemon is not the expected platform")
        name = "staging" if args.action == "backup" else "dev"
        lab = LocalLab(Deployment(ROOT, name), host, args.provider_mirror)
        with lock(ROOT / ".lab" / "promotion.lock"), lock(lab.target.state_dir / ".command-lock"):
            target = Target(lab, docker, Store(ROOT / ".lab" / "releases", args.platform))
            if args.action == "backup":
                report = backup(target, args.archive)
                print(f"Verified staging snapshot {report['archive_sha256']} ({report['archive_bytes']} bytes)")
            else:
                report = restore(target, args.gate, args.archive, args.approve)
                print(f"Fresh dev restored and verified against staging snapshot {report['archive_sha256']}")
    except (ValueError, OSError, subprocess.SubprocessError, DeploymentFailure) as error:
        parser.exit(1, f"recovery stopped: {error}\n")


if __name__ == "__main__":
    main()
