import datetime as dt
import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from scripts.promotion_store import RECEIPT, SCAN, read_gate, record_gate
from scripts.release import Manifest

item = Manifest(1, "a" * 40, "linux/arm64", "sha256:" + "b" * 64, "b" * 64, None,
                "p11-release:" + "a" * 40 + "-arm64", "f" * 64, 20)
NOW = dt.datetime(2026, 12, 3, 10, tzinfo=dt.timezone.utc)


class GateReceipt(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        fields = ["image_id", "archive_sha256", "config_sha256", "oci_manifest_sha256", "platform"]
        self.report = dict(
            {key: getattr(item, key) for key in fields},
            blocking_fixable_high_critical=0,
            database_updated_utc=(NOW - dt.timedelta(hours=1)).isoformat(),
        )
        self.write_scan()

    def write_scan(self):
        (self.root / SCAN).write_text(json.dumps(self.report))

    def issue(self, at=NOW):
        with patch("scripts.promotion_store.dt.datetime") as clock:
            clock.now.return_value = at
            record_gate(self.root, item)

    def test_receipt_requires_post_smoke_creation_and_exact_report(self):
        with self.assertRaises(ValueError):
            read_gate(self.root, item, now=NOW)
        self.issue()
        self.assertEqual(read_gate(self.root, item, now=NOW)["manifest"], asdict(item))
        self.report["blocking_fixable_high_critical"] = 1
        self.write_scan()
        with self.assertRaises(ValueError):
            read_gate(self.root, item, now=NOW)

    def test_stale_database_refuses_promotion_even_if_smoke_is_green(self):
        self.issue()
        with self.assertRaisesRegex(ValueError, "stale"):
            read_gate(self.root, item, now=NOW + dt.timedelta(days=3))
