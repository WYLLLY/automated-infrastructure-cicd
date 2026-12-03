import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.lab import Deployment, clean_runtime_env, local_socket, read_or_create_secret


class LabContract(unittest.TestCase):
    def test_public_cli_entry_points_parse_help_without_a_daemon(self):
        for script in ("scripts/lab.py", "scripts/verify_m1.py"):
            with self.subTest(script=script):
                result = subprocess.run([sys.executable, script, "--help"], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--docker-socket", result.stdout)


    def test_isolated_names_ports_and_state(self):
        with tempfile.TemporaryDirectory() as location:
            root = Path(location)
            targets = [Deployment(root, n) for n in ("dev", "staging", "prod-sim")]
            self.assertEqual([x.port for x in targets], [18111, 18112, 18113])
            for attribute in ("project", "state_dir", "database_volume", "back", "edge"):
                self.assertEqual(len({getattr(x, attribute) for x in targets}), 3)
            self.assertTrue(all(x.bind == "127.0.0.1" and x.back != x.edge for x in targets))

    def test_unknown_environment_does_not_name_host_resources(self):
        for name in ("prod", "../live", "", "remote", "DEV"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                Deployment(Path.cwd(), name)

    def test_remote_or_noncanonical_docker_host_is_not_accepted(self):
        for host in ("ssh://user@example.com", "tcp://127.0.0.1:2375", "unix:///a/../b", "unix://relative/path"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                local_socket(host)

    def test_system_relevant_environment_is_not_inherited(self):
        env = clean_runtime_env({
            "PATH": "/bin", "DOCKER_CONTEXT": "company", "COMPOSE_FILE": "other.yml",
            "TF_CLI_ARGS_apply": "-destroy", "TF_ENCRYPTION": "unexpected",
            "ANSIBLE_CONFIG": "company", "DOCKER_TLS_VERIFY": "1",
            "AWS_ACCESS_KEY_ID": "sensitive",
        })
        self.assertEqual(env, {"PATH": "/bin"})

    def test_secret_is_stable_private_and_not_followed(self):
        with tempfile.TemporaryDirectory() as location:
            path = Path(location) / "key"
            initial = read_or_create_secret(path)
            self.assertGreaterEqual(len(initial), 32)
            self.assertEqual(read_or_create_secret(path), initial)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                read_or_create_secret(path)
            alias = Path(location) / "alias"
            alias.symlink_to(path)
            with self.assertRaises(ValueError):
                read_or_create_secret(alias)
