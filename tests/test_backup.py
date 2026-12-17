import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.backup import DeploymentFailure, line
from scripts.backup_archive import validate_dump, verify_counts


class BackupContract(unittest.TestCase):
    def test_bad_dump_is_rejected_before_restore_can_use_it(self):
        with tempfile.TemporaryDirectory() as location:
            dump = Path(location).resolve() / "database.dump"
            original = b"PGDMP-synthetic-archive"
            dump.write_bytes(original + b"bad")
            with self.assertRaisesRegex(ValueError, "checksum"):
                validate_dump(dump, len(original), hashlib.sha256(original).hexdigest())

    def test_non_postgresql_archive_is_refused_even_when_checksum_matches(self):
        with tempfile.TemporaryDirectory() as location:
            dump = Path(location).resolve() / "database.dump"
            raw = b"COULD-BE-PLAINTEXT"
            dump.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "format"):
                validate_dump(dump, len(raw), hashlib.sha256(raw).hexdigest())

    def test_fail_closed_invariants_and_ledger_counts(self):
        state = {
            "invariants": dict.fromkeys(("inventory_conserved", "reservations_match",
                                         "orders_have_outbox", "terminal_events_match",
                                         "idempotency_references_match"), True),
            "tables": {name: {"count": 1, "sha256": "a" * 64} for name in (
                "inventory", "orders", "outbox", "processed_events", "reservations", "idempotency_keys",
            )},
        }
        verify_counts(json.loads(json.dumps(state)))
        state["invariants"]["reservations_match"] = False
        with self.assertRaisesRegex(ValueError, "invariants"):
            verify_counts(state)


    def test_partial_database_evidence_respects_the_read_deadline(self):
        child = (
            "import sys, time; "
            "sys.stdout.write('partial'); sys.stdout.flush(); "
            "sys.stdin.readline(); time.sleep(0.65); print(' trailer', flush=True)"
        )
        with subprocess.Popen(
            [sys.executable, "-c", child], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ) as process:
            try:
                with self.assertRaisesRegex(DeploymentFailure, "timed out"):
                    line(process, b"SELECT synthetic;\n", timeout=0.25)
            finally:
                if process.poll() is None:
                    process.terminate()
