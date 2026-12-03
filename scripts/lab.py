"""Local-only command entry point for the Project 11 lab."""

import argparse
import base64
import fcntl
import hmac
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

PORTS = {"dev": 18111, "staging": 18112, "prod-sim": 18113}
CHECK_PORTS = {"dev": 18121, "staging": 18122, "prod-sim": 18123}
MANAGED_MARKERS = ("active-release.json", "pending-release.json", "monitoring-enabled.json")
PASSTHROUGH = {"PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR", "XDG_RUNTIME_DIR"}


@dataclass(frozen=True)
class Deployment:
    root: Path
    name: str
    namespace: str = "managed"
    bind = "127.0.0.1"

    def __post_init__(self):
        if self.name not in PORTS:
            raise ValueError(f"expected one of {', '.join(PORTS)}")
        if self.namespace not in {"managed", "m1-check"}:
            raise ValueError("unexpected lab namespace")

    @property
    def scope(self):
        return sha256(os.fsencode(self.root.resolve())).hexdigest()[:12]

    @property
    def project(self):
        prefix = "p11" if self.namespace == "managed" else "p11-m1-check"
        return f"{prefix}-{self.scope}-{self.name}"

    @property
    def port(self):
        return (PORTS if self.namespace == "managed" else CHECK_PORTS)[self.name]

    @property
    def state_dir(self):
        base = self.root / ".lab"
        return (base if self.namespace == "managed" else base / "m1-check") / self.name

    @property
    def back(self):
        return f"{self.project}-back"

    @property
    def edge(self):
        return f"{self.project}-edge"

    @property
    def database_volume(self):
        return f"{self.project}-postgres"

    @property
    def key_dir(self):
        base = Path.home() / ".local" / "state" / "project11-lab" / self.scope
        return (base if self.namespace == "managed" else base / "m1-check") / self.name


def clean_runtime_env(env):
    return {key: value for key, value in env.items() if key in PASSTHROUGH}


def local_socket(host):
    if not host.startswith("unix:///"):
        raise ValueError("use an explicit local unix:/// Docker socket, not a remote endpoint")
    path = Path(host[len("unix://"):])
    if host != f"unix://{path}" or path.resolve() != path or not path.is_socket():
        raise ValueError("the Docker socket must be a canonical, existing Unix socket")
    return host


def private_dir(path):
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise ValueError(f"expected owner-only directory: {path.name}")
    if path.resolve() != path:
        raise ValueError(f"refusing linked runtime path: {path.name}")


def read_or_create_secret(path):
    if not path.exists() and not path.is_symlink():
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w") as staging:
            staging.write(secrets.token_hex(32) + "\n")
            staging.flush()
            os.fsync(staging.fileno())
            try:
                os.link(staging.name, path)
            except FileExistsError:
                pass  # Another process initialized the exact same file.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ValueError("could not open an owner-only secret without following links") from error
    with os.fdopen(fd, "r") as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
            raise ValueError("secret must be an owner-only regular file")
        value = source.read(66).strip()
    if re.fullmatch(r"[a-f0-9]{64}", value) is None:
        raise ValueError("invalid generated secret")
    return value


class LocalLab:
    def __init__(self, target, docker_host=None, provider_mirror=None):
        self.target = target
        self.host = docker_host
        self.env = clean_runtime_env(os.environ)
        if target.key_dir.is_relative_to(target.root):
            raise ValueError("the encryption key directory must be outside the checkout")
        for path in (target.state_dir.parent, target.state_dir, target.key_dir):
            private_dir(path)
        key = read_or_create_secret(target.key_dir / "state-key")
        pg = read_or_create_secret(target.key_dir / "postgres-password")
        a = read_or_create_secret(target.key_dir / "fixture-a")
        b = read_or_create_secret(target.key_dir / "fixture-b")
        if hmac.compare_digest(a, b):
            raise ValueError("fixture identities must be distinct")
        self.tofu_env = dict(self.env,
            TF_DATA_DIR=str(target.state_dir / "tofu"),
            TF_VAR_project=target.project,
            TF_VAR_state_key=key,
            TF_IN_AUTOMATION="1",
        )
        self.env.update(
            LAB_RUNTIME=str(target.state_dir),
            LAB_PORT=str(target.port),
            LAB_BACK=target.back,
            LAB_EDGE=target.edge,
            LAB_PGDATA=target.database_volume,
            LAB_DB_PASSWORD=pg,
            LAB_CLIENT_A_TOKEN=base64.urlsafe_b64encode(bytes.fromhex(a)).decode().rstrip("="),
            LAB_CLIENT_B_TOKEN=base64.urlsafe_b64encode(bytes.fromhex(b)).decode().rstrip("="),
        )
        if docker_host:
            self.tofu_env["TF_VAR_docker_host"] = docker_host
        self.provider_mirror = None
        if provider_mirror is not None:
            mirror = Path(provider_mirror)
            if mirror.resolve() != mirror or not mirror.is_dir():
                raise ValueError("provider mirror must be a canonical local directory")
            self.provider_mirror = mirror

    def invoke(self, command, *, env=None, **options):
        return subprocess.run(
            command, cwd=self.target.root, env=self.env if env is None else env,
            check=True, **options,
        )

    def configure(self, **options):
        local_env = clean_runtime_env(os.environ)
        local_env.update(
            LAB_RUNTIME=str(self.target.state_dir),
            ANSIBLE_CONFIG=str(self.target.root / "infra/ansible/ansible.cfg"),
            ANSIBLE_NOCOLOR="1",
        )
        return self.invoke([
            "ansible-playbook", "-i", "localhost,", "-c", "local",
            "infra/ansible/configure.yml",
        ], env=local_env, **options)

    def docker(self, *args, **options):
        endpoint = ["--host", self.host] if self.host else []
        return self.invoke(["docker", *endpoint, *args], **options)

    def compose(self, *args, **options):
        return self.docker(
            "compose", "--project-name", self.target.project,
            "--env-file", "/dev/null", "-f", "compose.yml", *args,
            **options,
        )

    def check_engine(self):
        report = self.docker(
            "version", "--format", "{{.Server.Version}} {{.Server.Os}}",
            capture_output=True, text=True,
        ).stdout.split()
        if len(report) != 2 or report[1] != "linux" or int(report[0].split(".")[0]) < 28:
            raise ValueError("use Docker Engine 28+ on a dedicated Linux Docker daemon")

    def tofu(self, *args, **options):
        # Per-invocation file: read-only callers and concurrent constructors
        # cannot replace an active locked OpenTofu configuration.
        with tempfile.TemporaryDirectory(dir=self.target.state_dir) as directory:
            config = Path(directory) / "tofu.tfrc"
            configuration = ""
            if self.provider_mirror is not None:
                configuration = (
                    "provider_installation {\n  filesystem_mirror { path = "
                    + json.dumps(str(self.provider_mirror)) + " }\n}\n"
                )
            config.write_text(configuration)
            return self.invoke(["tofu", "-chdir=infra/tofu", *args],
                               env=dict(self.tofu_env, TF_CLI_CONFIG_FILE=str(config)), **options)

    def check_legacy_lifecycle(self):
        if self.target.namespace == "managed" and self.target.name != "dev":
            raise ValueError("legacy lifecycle is unmanaged dev only; staging/prod-sim require verified deployment")
        if any((self.target.state_dir / name).exists() or (self.target.state_dir / name).is_symlink()
               for name in MANAGED_MARKERS):
            raise ValueError("legacy lifecycle refuses an active, pending, restored or monitored environment")

    def up(self):
        self.check_legacy_lifecycle()
        self.check_engine()
        self.configure()
        path = self.target.state_dir / "infra.tfstate"
        self.tofu("init", "-input=false", "-lockfile=readonly", f"-backend-config=path={path}")
        self.tofu("apply", "-input=false", "-auto-approve")
        self.compose("up", "--detach", "--build", "--wait", "--wait-timeout", "90")

    def down(self):
        self.check_legacy_lifecycle()
        self.teardown_test_stack()

    def teardown_test_stack(self):
        """Internal cleanup for verification runners that proved checkout ownership."""
        self.check_engine()
        self.compose("down", "--remove-orphans")  # Tofu-owned resources remain.


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Select only a dedicated local Linux VM or rootless lab daemon you control; a Unix socket alone cannot prove dedication.")
    parser.add_argument("environment", choices=PORTS)
    parser.add_argument("action", choices=("configure", "config-check", "up", "down"))
    parser.add_argument("--docker-socket", help="canonical unix:/// URL of the disposable Docker daemon")
    parser.add_argument("--provider-mirror", type=Path, help="optional verified local OpenTofu provider mirror")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action in {"up", "down"}:
            if args.environment != "dev":
                raise ValueError("legacy lifecycle is unmanaged dev only; staging/prod-sim require verified deployment")
            if not args.docker_socket:
                raise ValueError("--docker-socket is required for operations on Docker")
        host = local_socket(args.docker_socket) if args.docker_socket else None
        target = Deployment(Path(__file__).resolve().parents[1], args.environment)
        lab = LocalLab(target, host, args.provider_mirror)
        fd = os.open(target.state_dir / ".command-lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if args.action == "config-check":
                lab.compose("config", "--quiet")  # Don't print interpolated fixture secrets.
            else:
                getattr(lab, args.action)()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"lab operation failed: {error}\n")


if __name__ == "__main__":
    main()
