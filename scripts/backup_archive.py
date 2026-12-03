"""Strict local backup metadata and private verified archive snapshots."""

import datetime as dt
import tempfile
from contextlib import contextmanager
from pathlib import Path

try:
    from .release import DIGEST, MAX_METADATA, file_digest, metadata, regular_file
except ImportError:
    from release import DIGEST, MAX_METADATA, file_digest, metadata, regular_file

DUMP = "database.dump"
MANIFEST = "backup.json"
LIMIT = 64 * 1024**2
TABLES = {
    "inventory", "orders", "outbox", "processed_events", "reservations", "idempotency_keys",
}
INVARIANTS = {
    "inventory_conserved", "reservations_match", "orders_have_outbox",
    "terminal_events_match", "idempotency_references_match",
}
FIELDS = {
    "schema", "kind", "postgres_major", "source", "release_archive_sha256", "release_image_id",
    "archive_sha256", "archive_bytes", "snapshot_not_before_utc", "snapshot_observed_utc", "evidence",
}


def is_digest(value):
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def verify_counts(data):
    if not isinstance(data, dict) or set(data) != {"invariants", "tables"}:
        raise ValueError("invalid backup proof fields")
    invariants = data["invariants"]
    if not isinstance(invariants, dict) or set(invariants) != INVARIANTS or any(
        flag is not True for flag in invariants.values()
    ):
        raise ValueError("business invariants are not satisfied")
    tables = data["tables"]
    if not isinstance(tables, dict) or set(tables) != TABLES:
        raise ValueError("missing table proof")
    for item in tables.values():
        if (
            not isinstance(item, dict) or set(item) != {"count", "sha256"}
            or type(item["count"]) is not int or not 0 <= item["count"] <= 20_000
            or not is_digest(item["sha256"])
        ):
            raise ValueError("invalid or over-budget table proof")
    return data


def manifest_at(root):
    with regular_file(root / MANIFEST, MAX_METADATA) as source:
        info = metadata(source.read(MAX_METADATA + 1))
    if not isinstance(info, dict) or set(info) != FIELDS:
        raise ValueError("unexpected backup manifest schema")
    if (
        type(info["schema"]) is not int or info["schema"] != 1
        or info["kind"] != "pg_dump-custom-synthetic-lab"
        or type(info["postgres_major"]) is not int or info["postgres_major"] != 17
        or info["source"] != "staging"
        or not is_digest(info["archive_sha256"]) or not is_digest(info["release_archive_sha256"])
        or not isinstance(info["release_image_id"], str)
        or not info["release_image_id"].startswith("sha256:") or not is_digest(info["release_image_id"][7:])
        or type(info["archive_bytes"]) is not int or not 5 < info["archive_bytes"] <= LIMIT
    ):
        raise ValueError("unexpected backup manifest values")
    try:
        start = dt.datetime.fromisoformat(info["snapshot_not_before_utc"])
        seen = dt.datetime.fromisoformat(info["snapshot_observed_utc"])
        if start.tzinfo is None or seen.tzinfo is None or seen < start:
            raise ValueError
    except (TypeError, ValueError) as error:
        raise ValueError("invalid snapshot time bounds") from error
    verify_counts(info["evidence"])
    return info


def validate_dump(path, count, checksum):
    with regular_file(path, LIMIT) as source:
        if source.read(5) != b"PGDMP":
            raise ValueError("unsupported backup format")
        source.seek(0)
        observed = file_digest(source, LIMIT)
    if observed != (checksum, count):
        raise ValueError("backup checksum or size did not match")


@contextmanager
def verified_backup(root):
    info = manifest_at(root)
    with tempfile.TemporaryDirectory(prefix="p11-backup-") as directory:
        snapshot = Path(directory).resolve() / DUMP
        with regular_file(root / DUMP, LIMIT) as source, snapshot.open("xb") as target:
            pending = info["archive_bytes"]
            while pending and (block := source.read(min(1024**2, pending))):
                target.write(block)
                pending -= len(block)
            if pending or source.read(1):
                raise ValueError("backup checksum or size did not match")
        validate_dump(snapshot, info["archive_bytes"], info["archive_sha256"])
        yield info, snapshot
