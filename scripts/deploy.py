"""Deploy a tested archive to staging, or explicitly promote it to prod-sim."""

import argparse
import datetime as dt
import fcntl
import http.client
import json
import os
import re
import subprocess
import time
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from pathlib import Path

try:
    from .lab import Deployment, LocalLab, local_socket
    from .promotion import Candidate, DeploymentFailure, Promotion, authorize
    from .promotion_store import Store, atomic_json, read_bytes, sync_directory
    from .release import DIGEST, Docker, PLATFORMS, metadata
except ImportError:
    from lab import Deployment, LocalLab, local_socket
    from promotion import Candidate, DeploymentFailure, Promotion, authorize
    from promotion_store import Store, atomic_json, read_bytes, sync_directory
    from release import DIGEST, Docker, PLATFORMS, metadata

SERVICES = ("api", "relay", "worker")
SCHEMA = {
    "001_initial.sql": "de28047bff2a2941c9c5ef556eca164225c81b8937c0ee09b510a73c26566918",
    "002_idempotency.sql": "5482f433c085311c9040e33dfeb65423e57e0839e94c80a5adbb782f75b98d2c",
    "003_outbox_retry.sql": "219f5d19c13c03b4d37f620ed478464abdf433387107ac8eb30a86bab9e3af51",
    "seed.sql": "4798fc48f19b87a2e7db1972e43e2127532a2935437f0062700a1d2f9ebb70a2",
}
SCHEMA_PROBE = """
import hashlib, json, stat
from pathlib import Path
sql = Path('/app/sql')
fingerprints = {}
for path in sql.iterdir():
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 64 * 1024:
        raise ValueError('unexpected SQL artifact member')
    fingerprints[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
print(json.dumps(fingerprints, sort_keys=True))
"""


def require_schema(candidate_schema):
    if candidate_schema != SCHEMA:
        raise ValueError("schema differs from the compatible frozen SQL baseline; no migration is allowed")


@contextmanager
def lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise DeploymentFailure("an operation already holds the environment lock") from error
        yield


def record(path):
    data = metadata(read_bytes(path))
    if not isinstance(data, dict) or set(data) != {"archive_sha256", "image_id"}:
        raise ValueError("invalid deployment record")
    item = Candidate(**data)
    if not isinstance(item.archive_sha256, str) or not DIGEST.fullmatch(item.archive_sha256):
        raise ValueError("invalid deployment archive identity")
    if not isinstance(item.image_id, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", item.image_id):
        raise ValueError("invalid deployment Docker image identity")
    return item


class Target:
    def __init__(self, lab, docker, store):
        if lab.target.namespace != "managed":
            raise ValueError("verification-only namespaces cannot run managed deployments")
        self.lab = lab
        self.docker = docker
        self.store = store
        self.name = lab.target.name
        self.active_path = lab.target.state_dir / "active-release.json"
        self.pending_path = lab.target.state_dir / "pending-release.json"
        self.original_data = None

    def current(self):
        if not self.active_path.exists() and not self.active_path.is_symlink():
            return None
        return record(self.active_path)

    def assert_clean(self):
        if self.pending_path.exists() or self.pending_path.is_symlink():
            raise DeploymentFailure("unresolved pending transaction; inspect the lab before retrying")

    def monitoring_enabled(self):
        marker = self.lab.target.state_dir / "monitoring-enabled.json"
        if not (marker.exists() or marker.is_symlink()):
            return False
        state = metadata(read_bytes(marker))
        if not isinstance(state, dict) or set(state) != {"enabled"} or state["enabled"] is not True:
            raise DeploymentFailure("invalid local monitoring marker")
        if self.name != "staging":
            raise DeploymentFailure("this monitoring lab is staging-only")
        return True

    def compose(self, item, *args, monitoring=None, **options):
        if monitoring is None:
            monitoring = self.monitoring_enabled()
        env = dict(self.lab.env, P11_RELEASE_TAG=item.tag, P11_ENVIRONMENT=self.name)
        files = ["-f", "compose.yml", "-f", "compose.release.yml"]
        if monitoring:
            if self.name != "staging":
                raise DeploymentFailure("this monitoring lab is staging-only")
            env["P11_OPS_NETWORK"] = self.lab.target.project + "-ops"
            files.extend(["-f", "compose.monitor.yml"])
        return self.lab.invoke([
            "docker", "--host", self.docker.host, "compose", "--project-name", self.lab.target.project,
            "--env-file", "/dev/null", *files, *args,
        ], env=env, **options)

    def container(self, item, service, *, monitoring=None):
        result = self.compose(item, "ps", "--all", "--quiet", service, monitoring=monitoring,
                              capture_output=True, timeout=15)
        ids = result.stdout.decode().split()
        if len(ids) != 1:
            raise DeploymentFailure(f"expected exactly one managed {service} container")
        details = self.docker.call("container", "inspect", ids[0], capture_output=True, timeout=15)
        settings = metadata(details.stdout)[0]
        if settings["Config"]["Labels"]["com.docker.compose.project"] != self.lab.target.project:
            raise DeploymentFailure("unexpected Docker project identity")
        return settings

    def check_runtime(self, item):
        for service in SERVICES:
            info = self.container(item, service)
            if info["Image"] != item.image_id or not info["State"]["Running"]:
                raise DeploymentFailure(f"{service} did not run the expected image")

    def data_fingerprint(self, item):
        db = self.container(item, "db")
        redis = self.container(item, "redis")
        if not all(c["State"]["Running"] for c in (db, redis)):
            raise DeploymentFailure("existing data services must be running")
        volume = self.lab.target.database_volume
        if not any(m.get("Name") == volume and m["Destination"] == "/var/lib/postgresql/data" for m in db["Mounts"]):
            raise DeploymentFailure("existing PostgreSQL volume does not match the controlled target")
        return db["Id"], db["State"]["StartedAt"], redis["Id"], redis["State"]["StartedAt"], volume

    def smoke(self):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            connection = http.client.HTTPConnection(self.lab.target.bind, self.lab.target.port, timeout=1)
            try:
                connection.request("GET", "/ready")
                response = connection.getresponse()
                if response.status == 200 and metadata(response.read(256)) == {"status": "ready"}:
                    return
            except (OSError, ValueError, http.client.HTTPException):
                pass
            finally:
                connection.close()
            time.sleep(0.25)
        raise DeploymentFailure("bounded loopback readiness check failed")

    def verify_current(self, candidate):
        item = self.store.lookup(candidate)
        self.check_runtime(item)
        self.smoke()
        return item

    def preflight(self, desired, prior):
        item = self.store.lookup(desired)
        if prior is not None:
            current_item = self.verify_current(prior)
            self.original_data = self.data_fingerprint(current_item)
        else:
            report = self.docker.call(
                "volume", "inspect", self.lab.target.database_volume, capture_output=True,
                timeout=15, check=False,
            )
            if report.returncode == 0:
                raise DeploymentFailure("refusing bootstrap over an existing PostgreSQL volume without a release record")
            if b"no such volume" not in report.stderr.lower():
                raise DeploymentFailure("could not establish that the PostgreSQL volume is absent")
        self.docker.load(self.store.path(desired), self.store.platform, expected=item)
        output = self.docker.call(
            "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", item.image_id, "python", "-c", SCHEMA_PROBE,
            capture_output=True, timeout=15,
        )
        require_schema(metadata(output.stdout))

    def bootstrap_data(self, item):
        # Cold install only; the transaction refuses any existing data volume.
        path = self.lab.target.state_dir / "infra.tfstate"
        self.lab.configure()
        self.lab.tofu("init", "-input=false", "-lockfile=readonly", f"-backend-config=path={path}", timeout=90)
        self.lab.tofu("apply", "-input=false", "-auto-approve", timeout=90)
        self.compose(item, "up", "--detach", "--no-build", "--wait", "--wait-timeout", "45", "db", "redis", timeout=75)
        self.compose(item, "pull", "gateway", timeout=120)
        self.original_data = self.data_fingerprint(item)

    def bootstrap(self, item):
        self.bootstrap_data(item)
        self.compose(item, "run", "--rm", "--no-deps", "--pull", "never", "migrate", timeout=45)

    def begin(self, desired, prior):
        atomic_json(self.pending_path, {"candidate": asdict(desired), "prior": asdict(prior) if prior else None})

    def apply(self, candidate, *, never_recreate_data):
        item = self.store.lookup(candidate)
        if not never_recreate_data:
            self.bootstrap(item)
        # Replacement/rollback never requests data services or migration.
        try:
            loaded = self.docker.image_identity(item.tag) == (item.image_id, self.store.platform)
        except subprocess.CalledProcessError:
            loaded = False
        if not loaded:
            self.docker.load(self.store.path(candidate), self.store.platform, expected=item)
        self.compose(
            item, "up", "--detach", "--no-build", "--pull", "never", "--no-deps",
            "--wait", "--wait-timeout", "28", *SERVICES, "gateway", timeout=50,
        )
        self.check_runtime(item)
        self.smoke()
        if self.data_fingerprint(item) != self.original_data:
            raise DeploymentFailure("data service or volume identity changed during app replacement")

    def commit(self, candidate):
        atomic_json(self.active_path, asdict(candidate))
        self.pending_path.unlink()
        sync_directory(self.pending_path.parent)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Use only a dedicated disposable Linux lab.")
    parser.add_argument("action", choices=("stage", "promote"))
    parser.add_argument("--gate", type=Path, required=True)
    parser.add_argument("--platform", required=True, choices=PLATFORMS)
    parser.add_argument("--docker-socket", required=True)
    parser.add_argument("--provider-mirror", type=Path)
    parser.add_argument("--approve", help="explicit SHA-256 of the approved staging archive, for promote only")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if (args.action == "promote") != bool(args.approve):
            raise ValueError("authorize promotions with --approve and do not pass it on stage")
        host = local_socket(args.docker_socket)
        docker = Docker(host)
        if docker.platform() != args.platform:
            raise ValueError("the selected local daemon is not the expected platform")
        root = Path(__file__).resolve().parents[1]
        stages = ("staging", "prod-sim") if args.action == "promote" else ("staging",)
        labs = {
            name: LocalLab(Deployment(root, name), host, args.provider_mirror)
            for name in stages
        }
        with ExitStack() as locks:
            locks.enter_context(lock(root / ".lab" / "promotion.lock"))
            for lab in labs.values():
                locks.enter_context(lock(lab.target.state_dir / ".command-lock"))
            store = Store(root / ".lab" / "releases", args.platform)
            stage = Target(labs["staging"], docker, store)
            stage.assert_clean()
            candidate = store.import_release(args.gate, now=dt.datetime.now(dt.timezone.utc))
            if args.action == "promote":
                authorize(candidate, stage.current(), args.approve)
                stage.verify_current(candidate)
                target = Target(labs["prod-sim"], docker, store)
            else:
                target = stage
            Promotion(target).execute(candidate)
            print(f"{target.name} verified release {candidate.archive_sha256} ({candidate.image_id})")
    except (ValueError, OSError, subprocess.SubprocessError, DeploymentFailure) as error:
        parser.exit(1, f"promotion stopped: {error}\n")


if __name__ == "__main__":
    main()
