import datetime as dt
import json
import unittest

from scripts.scanner import evaluate, require_fresh_database

IMAGE = "sha256:" + "a" * 64
NOW = dt.datetime(2026, 12, 3, 10, tzinfo=dt.timezone.utc)


class ScannerContract(unittest.TestCase):
    def test_database_freshness_is_positive_evidence(self):
        def db(age, refresh):
            return json.dumps({
                "Version": 2, "UpdatedAt": (NOW - age).isoformat(),
                "NextUpdate": (NOW + refresh).isoformat(),
            })
        hour = dt.timedelta(hours=1)
        self.assertEqual(require_fresh_database(db(hour, hour), NOW), (NOW - hour).isoformat())
        for age, refresh in [(49 * hour, hour), (-hour, hour), (hour, -hour)]:
            with self.subTest(age=age, refresh=refresh), self.assertRaises(ValueError):
                require_fresh_database(db(age, refresh), NOW)

    def test_report_requires_exact_identity_and_real_coverage(self):
        report = {
            "SchemaVersion": 2, "ArtifactType": "container_image", "Metadata": {"ImageID": IMAGE},
            "Results": [{"Class": "os-pkgs"}, {"Class": "lang-pkgs"}],
        }
        self.assertEqual(evaluate(json.dumps(report), IMAGE), [])
        with self.assertRaises(ValueError):
            evaluate(json.dumps(report), "sha256:" + "b" * 64)
        report["Results"].pop()
        with self.assertRaises(ValueError):
            evaluate(json.dumps(report), IMAGE)
