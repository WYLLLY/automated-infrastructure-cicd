"""Fail-closed vulnerability policy over the verified release archive."""

import datetime as dt
import json
import re
import subprocess
import tempfile
from pathlib import Path

try:
    from .install_trivy import VERSION
    from .release import canonical_local_path, metadata, verified_snapshot
except ImportError:
    from install_trivy import VERSION
    from release import canonical_local_path, metadata, verified_snapshot

MAX_DB_AGE = dt.timedelta(hours=48)
DB_REPOSITORY = "ghcr.io/aquasecurity/trivy-db:2"
HIGH = {"HIGH", "CRITICAL"}


def require_fresh_database(raw, now):
    database = metadata(raw)
    try:
        version = database["Version"]
        updated = dt.datetime.fromisoformat(database["UpdatedAt"])
        refresh = dt.datetime.fromisoformat(database["NextUpdate"])
        if version != 2 or updated.tzinfo is None or refresh.tzinfo is None:
            raise ValueError
        if not (dt.timedelta(0) <= now - updated <= MAX_DB_AGE and now <= refresh):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ValueError("Trivy database freshness cannot be established") from error
    return updated.isoformat()


def evaluate(raw, image_id):
    report = metadata(raw)
    try:
        targets = report["Results"]
        if (
            report["SchemaVersion"] != 2
            or report["ArtifactType"] != "container_image"
            or report["Metadata"]["ImageID"] != image_id
            or not any(target.get("Class") == "os-pkgs" for target in targets)
            or not any(target.get("Class") == "lang-pkgs" for target in targets)
        ):
            raise ValueError
        findings = set()
        for target in targets:
            for finding in target.get("Vulnerabilities") or ():
                severity = finding["Severity"]
                if severity not in HIGH:
                    continue
                row = (
                    severity, finding["VulnerabilityID"], finding["PkgName"],
                    finding["InstalledVersion"], finding.get("FixedVersion") or "",
                )
                if any(not isinstance(field, str) or not re.fullmatch(r"[a-zA-Z0-9._+!~,:<> =;|/@()\-]{0,300}", field) for field in row):
                    raise ValueError
                findings.add(row)
        return sorted(findings)
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise ValueError("Trivy report did not prove OS and dependency coverage for the exact image") from error


def scan(artifact, platform, scanner, evidence, environ, *, expected):
    version = subprocess.run(
        [scanner, "--version"], env=environ, capture_output=True, text=True, check=True, timeout=30,
    )
    if f"Version: {VERSION}" not in version.stdout.splitlines():
        raise ValueError(f"expected Trivy {VERSION}")
    evidence = canonical_local_path(evidence)
    if evidence.exists():
        raise ValueError("scan evidence must be written to a new file")
    with tempfile.TemporaryDirectory(prefix="p11-scan-") as work, verified_snapshot(artifact, platform) as (item, path):
        if item != expected:
            raise ValueError("the verified archive differs from the expected scan candidate")
        work = Path(work)
        cache = work / "cache"
        raw = work / "findings.json"
        common = [
            scanner, "--cache-dir", str(cache), "--config", "",
            "image", "--disable-telemetry", "--timeout", "8m", "--db-repository", DB_REPOSITORY,
        ]
        subprocess.run(
            [*common, "--download-db-only"], env=environ, check=True, timeout=500,
            stdout=subprocess.DEVNULL,
        )
        updated = require_fresh_database(
            (cache / "db" / "metadata.json").read_bytes(), dt.datetime.now(dt.timezone.utc),
        )
        subprocess.run([
            *common, "--scanners", "vuln", "--severity", "HIGH,CRITICAL", "--skip-db-update",
            "--skip-java-db-update", "--offline-scan", "--skip-check-update", "--ignorefile", "",
            "--format", "json", "--output", str(raw), "--input", str(path),
        ], env=environ, check=True, timeout=500, stdout=subprocess.DEVNULL)
        findings = evaluate(raw.read_bytes(), "sha256:" + item.config_sha256)
        evidence.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        blocker_count = sum(bool(row[4]) for row in findings)
        summary = {
            "image_id": item.image_id, "config_sha256": item.config_sha256,
            "oci_manifest_sha256": item.oci_manifest_sha256, "archive_sha256": item.archive_sha256,
            "platform": item.platform, "database_updated_utc": updated, "trivy": VERSION,
            "blocking_fixable_high_critical": blocker_count,
            "unfixed_high_critical": len(findings) - blocker_count,
            "findings": [
                dict(zip(("severity", "id", "package", "installed", "fixed"), row, strict=True))
                for row in findings
            ],
        }
        with evidence.open("x") as output:
            json.dump(summary, output, indent=2, sort_keys=True)
            output.write("\n")
        print(f"Trivy: fixable HIGH/CRITICAL={blocker_count}; unfixed={len(findings) - blocker_count}")
        if blocker_count:
            raise ValueError("Fixable HIGH/CRITICAL findings block the release gate")
    return item.image_id
