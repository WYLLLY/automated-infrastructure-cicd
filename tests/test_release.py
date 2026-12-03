import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from scripts.release import Manifest, build_tag, verify_archive

REV = "a" * 40
PLATFORM = "linux/arm64"
TAG = f"p11-release:{REV}-arm64"


def archive_bytes(platform=PLATFORM, tags=(TAG,)):
    os_name, architecture = platform.split("/")
    config = json.dumps({"os": os_name, "architecture": architecture, "config": {}}).encode()
    digest = hashlib.sha256(config).hexdigest()
    config_name = f"blobs/sha256/{digest}"
    tar = io.BytesIO()
    with tarfile.open(fileobj=tar, mode="w") as out:
        for name, body in (
            ("manifest.json", json.dumps([{"Config": config_name, "RepoTags": list(tags), "Layers": []}]).encode()),
            (config_name, config),
        ):
            member = tarfile.TarInfo(name)
            member.size = len(body)
            out.addfile(member, io.BytesIO(body))
    return tar.getvalue(), "sha256:" + digest


class ReleaseContract(unittest.TestCase):
    def setUp(self):
        data, image = archive_bytes()
        self.make_artifact(data, image)

    def make_artifact(self, data, image):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "image.tar").write_bytes(data)
        self.manifest = {
            "schema": 1, "revision": REV, "platform": PLATFORM, "image_id": image, "tag": TAG,
            "archive_sha256": hashlib.sha256(data).hexdigest(), "archive_bytes": len(data),
        }
        self.write_manifest()

    def write_manifest(self):
        (self.root / "manifest.json").write_text(json.dumps(self.manifest))

    def test_exact_identity_validates(self):
        descriptor = verify_archive(self.root, PLATFORM)
        self.assertIsInstance(descriptor, Manifest)
        self.assertEqual(descriptor.image_id, self.manifest["image_id"])
        self.assertNotEqual(descriptor.image_id[7:], self.manifest["archive_sha256"])
        self.assertEqual(build_tag(REV, PLATFORM), TAG)

    def test_tampered_archive_rejected(self):
        p = self.root / "image.tar"
        p.write_bytes(b"corrupt!" + p.read_bytes()[8:])
        with self.assertRaises(ValueError):
            verify_archive(self.root, PLATFORM)

    def test_wrong_expected_platform_rejected(self):
        with self.assertRaises(ValueError):
            verify_archive(self.root, "linux/amd64")

    def test_digest_mutation_and_unknown_fields_rejected(self):
        for key, value in [("image_id", "sha256:" + "d" * 64), ("schema", True), ("unknown", "bad")]:
            with self.subTest(key=key):
                original = self.manifest.copy()
                self.manifest[key] = value
                self.write_manifest()
                with self.assertRaises(ValueError):
                    verify_archive(self.root, PLATFORM)
                self.manifest = original

    def test_metadata_cannot_change_embedded_platform_or_tag(self):
        for platform, tags in [("linux/amd64", (TAG,)), (PLATFORM, ("unrelated:latest",))]:
            with self.subTest(platform=platform, tags=tags):
                self.make_artifact(*archive_bytes(platform, tags))
                with self.assertRaises(ValueError):
                    verify_archive(self.root, PLATFORM)

    def test_corrupted_archive_never_reaches_docker_load(self):
        from scripts.release import Docker

        class GuardedDocker(Docker):
            def __init__(self):
                self.calls = []

            def platform(self):
                return PLATFORM

            def call(self, *args, **kwargs):
                self.calls.append(args)
                raise AssertionError("corrupt input must not reach Docker")

        path = self.root / "image.tar"
        path.write_bytes(path.read_bytes() + b"x")
        engine = GuardedDocker()
        with self.assertRaises(ValueError):
            engine.load(self.root, PLATFORM)
        self.assertEqual(engine.calls, [])

    def test_artifact_root_and_ancestors_must_not_follow_links(self):
        # Resolve the fixture directory only to eliminate the macOS /var alias.
        root = self.root.resolve()
        link = root.parent / (root.name + "-alias")
        link.symlink_to(root, target_is_directory=True)
        self.addCleanup(link.unlink)
        nested = root / "child"
        nested.mkdir()
        (nested / "manifest.json").write_bytes((root / "manifest.json").read_bytes())
        (nested / "image.tar").write_bytes((root / "image.tar").read_bytes())
        for path in (link, link / "child"):
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                verify_archive(path, PLATFORM)

    def test_dangling_output_link_is_rejected_before_touching_docker(self):
        from scripts.release import build_release

        class Uncontacted:
            def platform(self):
                raise AssertionError("reject the output path before contacting Docker")

        root = self.root.resolve()
        link = root / "uncreated-alias"
        destination = root / "uncreated-destination"
        link.symlink_to(destination, target_is_directory=True)
        with self.assertRaises(ValueError):
            build_release(Uncontacted(), root, link, PLATFORM)
        self.assertFalse(destination.exists())
