import unittest

from infra.monitor.service import AlertHistory, decode_alert


class MonitoringContract(unittest.TestCase):
    def test_sink_keeps_only_expected_transition_not_arbitrary_labels(self):
        message = {"status": "firing", "alerts": [{
            "status": "firing", "labels": {"alertname": "P11ReadinessUnavailable", "user": "not-retained"},
            "annotations": {"raw": "not-retained"},
        }]}
        self.assertEqual(decode_alert(message), "firing")
        message["alerts"][0]["labels"]["alertname"] = "OutsideLab"
        with self.assertRaises(ValueError):
            decode_alert(message)

    def test_rejects_mixed_invalid_payload(self):
        for item in ({}, {"status": "resolved", "alerts": []}, {"status": "firing", "alerts": [
            {"status": "resolved", "labels": {"alertname": "P11ReadinessUnavailable"}},
        ]}):
            with self.subTest(item=item), self.assertRaises(ValueError):
                decode_alert(item)

    def test_bounded_transition_history_deduplicates_repeated_notifications(self):
        history = AlertHistory(max_events=2)
        history.record("firing", 1.0)
        history.record("firing", 2.0)
        history.record("resolved", 3.0)
        history.record("firing", 4.0)
        self.assertEqual(history.events(), [
            {"sequence": 2, "status": "resolved", "received_unix": 3.0},
            {"sequence": 3, "status": "firing", "received_unix": 4.0},
        ])

    def test_existing_marker_does_not_hide_unavailable_monitor(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import Mock
        from scripts.deploy import DeploymentFailure
        from scripts.monitor import enable

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "monitoring-enabled.json").write_text('{"enabled":true}')
            target = Mock(unsafe=True)
            target.lab.target = SimpleNamespace(
                state_dir=path, project="p11-test-staging", back="back", edge="edge",
            )
            target.monitoring_enabled.return_value = True
            target.container.side_effect = DeploymentFailure("missing monitor")
            target.docker.call.return_value.stdout = b'[{"Internal":true}]'
            target.compose.side_effect = DeploymentFailure("controlled repair fails")
            with self.assertRaisesRegex(DeploymentFailure, "existing monitoring is degraded"):
                enable(target)
            self.assertTrue(target.compose.called)
            self.assertTrue((path / "monitoring-enabled.json").is_file())

    def test_initial_topology_inspection_explicitly_selects_ops_before_marker(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from scripts.monitor import OPS, operations_topology

        scope = SimpleNamespace(project="p11-test-staging", back="back", edge="edge")
        target = Mock()
        target.lab.target = scope
        target.docker.call.return_value.stdout = b'[{"Internal":true}]'

        def container(_item, service, *, monitoring=False):
            self.assertTrue(monitoring, "the ops overlay must be selected without a state marker")
            networks = {scope.project + "-ops": {}}
            if service == "api":
                networks.update(back={}, edge={})
            return {"State": {"Running": True}, "HostConfig": {"PortBindings": {}},
                    "NetworkSettings": {"Networks": networks}}

        target.container.side_effect = container
        operations_topology(target, object())
        self.assertEqual(target.container.call_count, len(OPS) + 1)
