"""Owner-only local evidence, immutable archive storage, and transaction records."""

import datetime as dt
import hashlib
import json
import os
import shutil
import stat
import tempfile
from dataclasses import asdict
from pathlib import Path

try:
    from .lab import private_dir
    from .promotion import Candidate
    from .release import DIGEST, MAX_METADATA, metadata, regular_file, verified_snapshot, verify_archive
except ImportError:
    from lab import private_dir
    from promotion import Candidate
    from release import DIGEST, MAX_METADATA, metadata, regular_file, verified_snapshot, verify_archive

RECEIPT = "ci-receipt.json"
SCAN = "scan-summary.json"
MAX_AGE = dt.timedelta(hours=48)


def read_bytes(path):
    with regular_file(path, MAX_METADATA) as source:
        content = source.read(MAX_METADATA + 1)
    if len(content) > MAX_METADATA:
        raise ValueError("metadata exceeds the supported size")
    return content


def atomic_json(path, value):
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        staging = Path(temp) / "record"
        with staging.open("w") as stream:
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, path)
        sync_directory(path.parent)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def timestamp(value):
    try:
        at = dt.datetime.fromisoformat(value)
        if at.tzinfo is None:
            raise ValueError
        return at
    except (ValueError, TypeError) as error:
        raise ValueError("expected timezone-aware evidence timestamps") from error


def record_gate(root, item):
    scan_sha = hashlib.sha256(read_bytes(root / SCAN)).hexdigest()
    receipt = {
        "schema": 1, "manifest": asdict(item), "scan_sha256": scan_sha,
        "smoke": "non-root, isolated HTTP /live 200",
        "verified_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    path = root / RECEIPT
    if path.exists() or path.is_symlink():
        raise ValueError("refusing to overwrite an existing gate receipt")
    atomic_json(path, receipt)


def read_gate(root, item, *, now):
    data = metadata(read_bytes(root / RECEIPT))
    scan_raw = read_bytes(root / SCAN)
    scan = metadata(scan_raw)
    if not isinstance(data, dict) or not isinstance(scan, dict):
        raise ValueError("invalid gate receipt or scan summary")
    if (
        set(data) != {"schema", "manifest", "scan_sha256", "smoke", "verified_at_utc"}
        or type(data["schema"]) is not int or data["schema"] != 1
        or data["manifest"] != asdict(item)
        or data["scan_sha256"] != hashlib.sha256(scan_raw).hexdigest()
        or data["smoke"] != "non-root, isolated HTTP /live 200"
        or any(scan.get(field) != getattr(item, field) for field in (
            "image_id", "archive_sha256", "config_sha256", "oci_manifest_sha256", "platform",
        ))
        or type(scan.get("blocking_fixable_high_critical")) is not int or scan["blocking_fixable_high_critical"] != 0
    ):
        raise ValueError("missing or mismatched release gate evidence")
    verified = timestamp(data["verified_at_utc"])
    updated = timestamp(scan.get("database_updated_utc"))
    if not updated <= verified <= now or now - updated > MAX_AGE:
        raise ValueError("scan or gate evidence is stale")
    return data


class Store:
    def __init__(self, path, platform):
        private_dir(path)
        self.root = path
        self.platform = platform

    def import_release(self, gate, *, now):
        gate_release = gate / "release"
        with verified_snapshot(gate_release, self.platform) as (item, image):
            receipt = read_gate(gate, item, now=now)
            candidate = Candidate(item.archive_sha256, item.image_id)
            output = self.root / candidate.archive_sha256
            if output.exists() or output.is_symlink():
                if self.lookup(candidate) != item:
                    raise ValueError("the archive is already reserved under a different descriptor")
                return candidate
            with tempfile.TemporaryDirectory(dir=self.root) as temp:
                staged = Path(temp) / "release"
                staged.mkdir(mode=0o700)
                image_file = staged / "image.tar"
                with image.open("rb") as source, image_file.open("xb") as target:
                    shutil.copyfileobj(source, target)
                    target.flush()
                    os.fsync(target.fileno())
                atomic_json(staged / "manifest.json", asdict(item))
                atomic_json(staged / RECEIPT, receipt)
                image_file.chmod(0o400)
                if verify_archive(staged, self.platform) != item:
                    raise ValueError("the private archived copy changed")
                os.rename(staged, output)
                sync_directory(self.root)
        return candidate

    def path(self, candidate):
        if not DIGEST.fullmatch(candidate.archive_sha256):
            raise ValueError("invalid stored release address")
        directory = self.root / candidate.archive_sha256
        details = directory.lstat()
        if not stat.S_ISDIR(details.st_mode) or details.st_mode & 0o077 or details.st_uid != os.getuid():
            raise ValueError("stored release directory must be owner-only")
        return directory

    def lookup(self, candidate):
        item = verify_archive(self.path(candidate), self.platform)
        if item.archive_sha256 != candidate.archive_sha256 or item.image_id != candidate.image_id:
            raise ValueError("the private archived copy does not match the recorded release")
        return item
