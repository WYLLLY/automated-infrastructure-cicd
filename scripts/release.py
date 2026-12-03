"""Build and validate a platform-specific Docker archive, without deploying it."""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

try:
    from .lab import clean_runtime_env, local_socket
except ImportError:  # Running the file as a CLI.
    from lab import clean_runtime_env, local_socket


PLATFORMS = ("linux/amd64", "linux/arm64")
DIGEST = re.compile(r"[a-f0-9]{64}")
REVISION = re.compile(r"[a-f0-9]{40}")
MAX_ARCHIVE = 1024**3
MAX_METADATA = 1024**2
CHUNK = 1024**2
IMAGE = "image.tar"
MANIFEST = "manifest.json"


def no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON repeated a field")
        result[key] = value
    return result


def metadata(raw):
    try:
        return json.loads(raw, object_pairs_hook=no_duplicate_keys)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ValueError("invalid or ambiguous JSON metadata") from error


def build_tag(revision, platform):
    if not isinstance(revision, str) or not REVISION.fullmatch(revision) or platform not in PLATFORMS:
        raise ValueError("expected a full source SHA and supported Linux platform")
    return f"p11-release:{revision}-{platform.split('/')[1]}"


@dataclass(frozen=True)
class Manifest:
    schema: int
    revision: str
    platform: str
    image_id: str
    config_sha256: str
    oci_manifest_sha256: str | None
    tag: str
    archive_sha256: str
    archive_bytes: int

    @classmethod
    def parse(cls, raw):
        data = metadata(raw)
        if not isinstance(data, dict) or set(data) != set(cls.__annotations__):
            raise ValueError("unexpected release manifest schema")
        item = cls(**data)
        if (
            type(item.schema) is not int or item.schema != 1
            or type(item.archive_bytes) is not int or not 0 < item.archive_bytes <= MAX_ARCHIVE
            or not isinstance(item.archive_sha256, str) or not DIGEST.fullmatch(item.archive_sha256)
            or not isinstance(item.config_sha256, str) or not DIGEST.fullmatch(item.config_sha256)
            or (item.oci_manifest_sha256 is not None and (
                not isinstance(item.oci_manifest_sha256, str) or not DIGEST.fullmatch(item.oci_manifest_sha256)
            ))
            or not isinstance(item.image_id, str)
            or not item.image_id.startswith("sha256:") or not DIGEST.fullmatch(item.image_id[7:])
            or item.tag != build_tag(item.revision, item.platform)
        ):
            raise ValueError("invalid release manifest fields")
        return item


def canonical_local_path(path):
    """Refuse symlink components; directory choices still require operator trust."""
    path = path.absolute()
    if ".." in path.parts:
        raise ValueError("use a canonical artifact path without parent traversal")
    for component in (*reversed(path.parents), path):
        if component.is_symlink():
            raise ValueError("release paths must not follow symlink components")
    return path


@contextmanager
def regular_file(path, limit):
    path = canonical_local_path(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ValueError("release files must exist and must not follow symlinks") from error
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("unexpected file type or size in release")
        yield source


def read_manifest(root):
    with regular_file(root / MANIFEST, MAX_METADATA) as source:
        return Manifest.parse(source.read(MAX_METADATA + 1))


def file_digest(source, limit):
    sha = hashlib.sha256()
    size = 0
    while raw := source.read(CHUNK):
        size += len(raw)
        if size > limit:
            raise ValueError("archive exceeds the supported size")
        sha.update(raw)
    return sha.hexdigest(), size


def member_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9._/-]+", name):
        raise ValueError("archive contains an unsupported member name")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != name or name == ".":
        raise ValueError("archive contains a noncanonical member name")
    return name


def read_member(archive, members, name):
    member = members.get(member_name(name))
    if member is None or not member.isfile() or not 0 < member.size <= MAX_METADATA:
        raise ValueError("missing or oversized image metadata member")
    with archive.extractfile(member) as source:
        return source.read()


def blob(archive, members, descriptor):
    digest = descriptor.get("digest")
    size = descriptor.get("size")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise ValueError("invalid OCI SHA-256 descriptor")
    content = read_member(archive, members, f"blobs/sha256/{digest[7:]}")
    if type(size) is not int or len(content) != size or hashlib.sha256(content).hexdigest() != digest[7:]:
        raise ValueError("OCI metadata descriptor does not match the archive")
    return metadata(content)


def verify_oci_metadata(archive, members, tag, image_platform, config_sha, layers):
    if "index.json" not in members:
        if "oci-layout" in members:
            raise ValueError("incomplete OCI metadata")
        return None
    layout = metadata(read_member(archive, members, "oci-layout"))
    if layout != {"imageLayoutVersion": "1.0.0"}:
        raise ValueError("unexpected OCI image layout")
    index = metadata(read_member(archive, members, "index.json"))
    entries = index["manifests"]
    if index.get("schemaVersion") != 2 or not isinstance(entries, list) or len(entries) != 1:
        raise ValueError("expected one OCI image descriptor")
    descriptor = entries[0]
    if descriptor.get("mediaType") not in (
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ):
        raise ValueError("expected an OCI image manifest, not an index")
    annotations = descriptor.get("annotations", {})
    if annotations.get("io.containerd.image.name") not in (
        tag, "docker.io/library/" + tag,
    ):
        raise ValueError("OCI archive would load an unexpected image name")
    if annotations.get("org.opencontainers.image.ref.name") not in (
        tag, tag.split(":")[1], "docker.io/library/" + tag,
    ):
        raise ValueError("OCI archive would load an unexpected tag")
    if "platform" in descriptor:
        platform = descriptor["platform"]
        if f"{platform.get('os')}/{platform.get('architecture')}" != image_platform:
            raise ValueError("OCI descriptor reports a different platform")
    oci = blob(archive, members, descriptor)
    if (oci.get("schemaVersion") != 2 or oci["config"]["digest"] != "sha256:" + config_sha):
        raise ValueError("OCI and Docker image metadata disagree")
    blob(archive, members, oci["config"])
    expected_layers = []
    for layer in oci["layers"]:
        digest = layer["digest"]
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
            raise ValueError("invalid OCI layer descriptor")
        layer_path = "blobs/sha256/" + digest[7:]
        if not isinstance(layer.get("size"), int) or members[layer_path].size != layer["size"]:
            raise ValueError("OCI layer size does not match the archive")
        expected_layers.append(layer_path)
    if expected_layers != layers:
        raise ValueError("OCI and Docker layer lists disagree")
    return descriptor["digest"][7:]


def archive_identity(source, tag, image_platform):
    source.seek(0)
    try:
        with tarfile.open(fileobj=source, mode="r:") as archive:
            members = {}
            for entry in archive:
                name = member_name(entry.name)
                if name in members or not (entry.isfile() or entry.isdir()) or len(members) >= 4096:
                    raise ValueError("archive contains a duplicated, unsupported or excessive member")
                members[name] = entry
            entries = metadata(read_member(archive, members, "manifest.json"))
            if not isinstance(entries, list) or len(entries) != 1 or entries[0]["RepoTags"] != [tag]:
                raise ValueError("expected one exact scoped Docker image tag")
            entry = entries[0]
            raw = read_member(archive, members, entry["Config"])
            config = metadata(raw)
            config_sha = hashlib.sha256(raw).hexdigest()
            if image_platform != f"{config.get('os')}/{config.get('architecture')}":
                raise ValueError("embedded image platform does not match")
            layers = entry["Layers"]
            if not isinstance(layers, list) or any(
                member_name(path) not in members or not members[path].isfile() for path in layers
            ):
                raise ValueError("archive has invalid layer references")
            oci_sha = verify_oci_metadata(archive, members, tag, image_platform, config_sha, layers)
    except (KeyError, AttributeError, IndexError, TypeError, RecursionError, tarfile.TarError) as error:
        raise ValueError("invalid or unsupported Docker archive metadata") from error
    source.seek(0)
    return config_sha, oci_sha


def verify_contents(source, item):
    observed, size = file_digest(source, item.archive_bytes)
    if observed != item.archive_sha256 or size != item.archive_bytes:
        raise ValueError("archive size or SHA-256 mismatch before image load")
    config_sha, oci_sha = archive_identity(source, item.tag, item.platform)
    if (config_sha, oci_sha) != (item.config_sha256, item.oci_manifest_sha256):
        raise ValueError("archive config or OCI manifest digest failed verification")
    accepted_ids = {"sha256:" + sha for sha in (config_sha, oci_sha) if sha is not None}
    if item.image_id not in accepted_ids:
        raise ValueError("Docker image ID does not match either verified identity")


def verify_archive(root, platform):
    item = read_manifest(root)
    if item.platform != platform:
        raise ValueError("release does not match the requested platform")
    with regular_file(root / IMAGE, MAX_ARCHIVE) as source:
        verify_contents(source, item)
    return item


@contextmanager
def verified_snapshot(root, platform):
    """Pin archive bytes locally before a separate process uses them."""
    item = read_manifest(root)
    if item.platform != platform:
        raise ValueError("release does not match the requested platform")
    with tempfile.TemporaryDirectory(prefix="p11-release-") as directory:
        snapshot = Path(directory) / IMAGE
        with regular_file(root / IMAGE, MAX_ARCHIVE) as source, snapshot.open("xb") as target:
            remaining = item.archive_bytes
            while remaining and (chunk := source.read(min(remaining, CHUNK))):
                target.write(chunk)
                remaining -= len(chunk)
            if remaining or source.read(1):
                raise ValueError("release archive length changed")
        with snapshot.open("rb") as source:
            verify_contents(source, item)
        yield item, snapshot


class Docker:
    def __init__(self, host):
        self.host = local_socket(host)
        self.env = clean_runtime_env(os.environ)

    def call(self, *args, **kwargs):
        kwargs.setdefault("check", True)
        # Buildx defaults may wrap the app manifest in an attestation index.
        # This lab exports and verifies a single app manifest, never the index.
        env = self.env
        if args[:1] == ("build",):
            env = {**env, "BUILDX_NO_DEFAULT_ATTESTATIONS": "1"}
        return subprocess.run(["docker", "--host", self.host, *args], env=env, **kwargs)

    def platform(self):
        parts = self.call(
            "version", "--format", "{{.Server.Version}} {{.Server.Os}} {{.Server.Arch}}",
            capture_output=True, text=True,
        ).stdout.split()
        if len(parts) != 3 or int(parts[0].split(".")[0]) < 28:
            raise ValueError("expected a dedicated Docker Engine 28+ daemon")
        return f"{parts[1]}/{parts[2]}"

    def image_identity(self, tag):
        item = metadata(self.call("image", "inspect", tag, capture_output=True).stdout)[0]
        return item["Id"], f"{item['Os']}/{item['Architecture']}"

    def load(self, artifact, platform, *, expected=None):
        if self.platform() != platform:
            raise ValueError("dedicated daemon does not match the target architecture")
        with verified_snapshot(artifact, platform) as (item, path):
            if expected is not None and item != expected:
                raise ValueError("the verified archive differs from the expected release")
            self.call("load", "--platform", platform, "--input", str(path))
        if self.image_identity(item.tag) != (item.image_id, platform):
            raise ValueError("daemon loaded a different image identity")
        return item


def source_revision(root):
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=root).strip():
        raise ValueError("build requires a clean committed source checkout")
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


def build_release(docker, root, output, platform):
    output = canonical_local_path(output)
    if output.exists():
        raise ValueError("release directory already exists; never overwrite an artifact")
    if docker.platform() != platform:
        raise ValueError("cross-platform packaging is not supported by this local gate")
    revision = source_revision(root)
    tag = build_tag(revision, platform)
    output.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".package-") as staging:
        staging = Path(staging)
        package = staging / "release"
        package.mkdir(mode=0o700)
        # Build context contains only versioned upstream app files, not ignored runtime files.
        context = staging / "context"
        context.mkdir()
        recipe = "infra/images/runtime.Dockerfile"
        tar = subprocess.check_output(["git", "archive", revision, "app", recipe], cwd=root)
        # The staging parent remains owner-only. Only versioned build files
        # get their normal read/traverse modes so the image's lab user can read them.
        subprocess.run(["tar", "-xf", "-", "-C", str(context)],
                       input=tar, umask=0o022, check=True)
        dockerfile = context / "app" / "project11-runtime.Dockerfile"
        shutil.copyfile(context / recipe, dockerfile)
        docker.call("build", "--platform", platform, "--file", str(dockerfile),
                    "--tag", tag, str(context / "app"))
        image, actual_platform = docker.image_identity(tag)
        if actual_platform != platform:
            raise ValueError("builder produced a different platform")
        docker.call("save", "--platform", platform, "--output", str(package / IMAGE), tag)
        with regular_file(package / IMAGE, MAX_ARCHIVE) as source:
            digest, size = file_digest(source, MAX_ARCHIVE)
            config_sha, oci_sha = archive_identity(source, tag, platform)
        item = Manifest(1, revision, platform, image, config_sha, oci_sha, tag, digest, size)
        (package / MANIFEST).write_text(json.dumps(asdict(item), indent=2, sort_keys=True) + "\n")
        verify_archive(package, platform)
        output.mkdir(mode=0o700, exist_ok=False)
        try:
            for name in (IMAGE, MANIFEST):
                os.replace(package / name, output / name)
        except OSError:
            shutil.rmtree(output)
            raise
    return item


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Use only a dedicated disposable Linux daemon you control.")
    parser.add_argument("action", choices=("build", "verify", "load"))
    parser.add_argument("--platform", required=True, choices=PLATFORMS)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--docker-socket")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "verify":
            item = verify_archive(args.artifact, args.platform)
        else:
            if not args.docker_socket:
                raise ValueError("--docker-socket is required")
            docker = Docker(args.docker_socket)
            root = Path(__file__).resolve().parents[1]
            item = (
                build_release(docker, root, args.artifact, args.platform)
                if args.action == "build" else docker.load(args.artifact, args.platform)
            )
        print(json.dumps(asdict(item), sort_keys=True))
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"release gate stopped: {error}\n")


if __name__ == "__main__":
    main()
