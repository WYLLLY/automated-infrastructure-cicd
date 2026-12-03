import unittest

from scripts.promotion import Candidate, DeploymentFailure, Promotion, authorize


OLD = Candidate("a" * 64, "sha256:" + "1" * 64)
NEW = Candidate("b" * 64, "sha256:" + "2" * 64)


class FakeTarget:
    def __init__(self, active=OLD, fails=()):
        self.active = active
        self.fails = fails
        self.events = []
        self.pending = False

    def current(self):
        return self.active

    def assert_clean(self):
        if self.pending:
            raise DeploymentFailure("unresolved pending transaction")

    def preflight(self, desired, prior):
        self.events.append(("preflight", desired, prior))

    def begin(self, desired, prior):
        self.pending = True
        self.events.append(("begin", desired, prior))

    def apply(self, candidate, *, never_recreate_data):
        self.events.append(("apply", candidate, never_recreate_data))
        if candidate in self.fails:
            raise RuntimeError("bounded readiness failed")

    def commit(self, candidate):
        self.events.append(("commit", candidate))
        self.active = candidate
        self.pending = False


class PromotionContract(unittest.TestCase):
    def test_requires_matching_stage_and_explicit_exact_archive_approval(self):
        authorize(NEW, NEW, NEW.archive_sha256)
        for stage, approval in ((None, NEW.archive_sha256), (OLD, NEW.archive_sha256), (NEW, None), (NEW, OLD.archive_sha256)):
            with self.subTest(stage=stage, approval=approval), self.assertRaises(ValueError):
                authorize(NEW, stage, approval)

    def test_old_app_restored_without_touching_data_when_new_readiness_fails(self):
        target = FakeTarget(fails=(NEW,))
        with self.assertRaisesRegex(DeploymentFailure, "prior release restored"):
            Promotion(target).execute(NEW)
        self.assertEqual(target.current(), OLD)
        self.assertFalse(target.pending)
        self.assertEqual([x for x in target.events if x[0] == "apply"], [
            ("apply", NEW, True), ("apply", OLD, True),
        ])

    def test_failed_rollback_leaves_pending_and_blocks_another_attempt(self):
        target = FakeTarget(fails=(NEW, OLD))
        with self.assertRaisesRegex(DeploymentFailure, "rollback failed"):
            Promotion(target).execute(NEW)
        event_count = len(target.events)
        with self.assertRaisesRegex(DeploymentFailure, "pending"):
            Promotion(target).execute(NEW)
        self.assertEqual(len(target.events), event_count)
        self.assertTrue(target.pending)

    def test_strict_schema_baseline_rejects_even_one_changed_sql_file(self):
        from scripts.deploy import SCHEMA, require_schema
        require_schema(SCHEMA.copy())
        modified = dict(SCHEMA)
        modified["001_initial.sql"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "schema differs"):
            require_schema(modified)
        modified = dict(SCHEMA, new_file="0" * 64)
        with self.assertRaises(ValueError):
            require_schema(modified)

    def test_competing_operation_fails_closed(self):
        import tempfile
        from pathlib import Path
        from scripts.deploy import lock
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lock"
            with lock(path):
                with self.assertRaisesRegex(DeploymentFailure, "operation already holds"):
                    with lock(path):
                        self.fail("overlapping operations should not enter")

    def test_scoped_live_events_require_failed_then_restored_and_no_data_start(self):
        from scripts.promotion import confirm_event_sequence

        def start(image, service="api"):
            return {"Action": "start", "Actor": {"Attributes": {
                "image": image, "com.docker.compose.service": service,
            }}}

        confirm_event_sequence([start("old"), start("bad"), start("old")], "bad", "old")
        for trail in ([start("old"), start("bad")], [start("bad"), start("db", "db"), start("old")]):
            with self.assertRaises(ValueError):
                confirm_event_sequence(trail, "bad", "old")
