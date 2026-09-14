"""Packaging adapter checks; the Backend semantic verifier is a mocked boundary."""
import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import release_seed


class ReleaseSeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agentdesk-release-seed-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.archive = self.root / "fixture.zip"
        self.output = self.root / "release"
        self.inventory = {
            "format": "agentdesk-clean-seed-inventory", "version": 1, "schema_version": 2,
            "projects": 0, "agents": copy.deepcopy(release_seed.EXPECTED_AGENTS),
            "table_row_counts": {"agents": 2, "projects": 0, "tasks": 0},
        }
        self.mock_backend = mock.patch.object(release_seed, "backend_verify")
        self.backend = self.mock_backend.start()
        self.addCleanup(self.mock_backend.stop)
        self.write_archive()

    def write_archive(self, extra=False, inventory_bytes=None):
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.writestr("manifest.json", "{}")
            archive.writestr("inventory.json", inventory_bytes or json.dumps(self.inventory))
            # This is explicitly not a database; only the packaging boundary is tested.
            archive.writestr("agentdesk.db", b"MOCK BACKEND VERIFIER BOUNDARY")
            if extra:
                archive.writestr("../unexpected", "rejected")
        self.digest = release_seed.sha(self.archive.read_bytes())

    def stage(self):
        return release_seed.stage(self.archive, self.digest, self.output, self.root / "backend")

    def test_round_trip_preserves_bytes_and_checks_backend(self):
        original = self.archive.read_bytes()
        record = self.stage()
        self.assertEqual(original, (self.output / "clean-seed.zip").read_bytes())
        self.assertEqual(record["inventory"]["projects"], 0)
        self.assertEqual(record, release_seed.verify(self.output, self.root / "backend"))
        self.assertEqual(self.backend.call_count, 3)

    def test_unapproved_digest_never_publishes(self):
        with self.assertRaisesRegex(ValueError, "approved SHA-256"):
            release_seed.stage(self.archive, "0" * 64, self.output, self.root / "backend")
        self.assertFalse(self.output.exists())
        self.backend.assert_not_called()

    def test_dirty_counts_and_extra_or_duplicate_agents_rejected(self):
        original = copy.deepcopy(self.inventory)
        variants = [
            {"projects": 1},
            {"table_row_counts": {"agents": 2, "projects": 0, "tasks": 1}},
            {"agents": original["agents"] + [{"kind": "worker", "name": "User agent"}]},
            {"agents": [original["agents"][0], original["agents"][0]]},
            {"table_row_counts": {"agents": 2, "projects": False}},
        ]
        for change in variants:
            with self.subTest(change=change):
                self.inventory = dict(original, **change)
                self.write_archive()
                with self.assertRaises(ValueError):
                    self.stage()
                self.assertFalse(self.output.exists())
        self.backend.assert_not_called()

    def test_unexpected_archive_entries_and_duplicate_json_rejected(self):
        self.write_archive(extra=True)
        with self.assertRaisesRegex(ValueError, "ZIP must contain"):
            self.stage()
        self.write_archive(inventory_bytes='{"projects":0,"projects":1}')
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            self.stage()

    def test_backend_rejection_never_publishes(self):
        self.backend.side_effect = ValueError("Backend rejected actual database semantics")
        with self.assertRaisesRegex(ValueError, "database semantics"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_archive_and_record_tampering_fail(self):
        self.stage()
        archive_path = self.output / "clean-seed.zip"
        original = archive_path.read_bytes()
        archive_path.write_bytes(original + b"tampered")
        with self.assertRaisesRegex(ValueError, "approved SHA-256"):
            release_seed.verify(self.output, self.root / "backend")
        archive_path.write_bytes(original)
        record_path = self.output / "seed-verification.json"
        record = json.loads(record_path.read_bytes())
        record["inventory"]["projects"] = 1
        record_path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "differs"):
            release_seed.verify(self.output, self.root / "backend")

    def test_existing_destination_is_preserved(self):
        self.output.mkdir()
        marker = self.output / "preserve"
        marker.write_text("existing")
        with self.assertRaisesRegex(ValueError, "must not exist"):
            self.stage()
        self.assertEqual(marker.read_text(), "existing")

    def test_verification_change_does_not_leave_partial_package(self):
        self.backend.side_effect = [None, ValueError("changed verifier")]
        with self.assertRaisesRegex(ValueError, "changed verifier"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_live_paths_and_aliases_rejected_before_reading(self):
        with mock.patch.dict(os.environ, {"AGENTDESK_DATA_DIR": str(self.root / "live")}):
            (self.root / "live").mkdir()
            (self.root / "alias").symlink_to(self.root / "live", target_is_directory=True)
            for path in (self.root / "live/seed.zip", self.root / "alias/seed.zip", Path("relative")):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    release_seed.safe_path(path)

    def test_canonical_verifier_command_is_isolated_and_propagates_failure(self):
        self.mock_backend.stop()
        backend = self.root / "backend"
        (backend / "agentdesk").mkdir(parents=True)
        (backend / "agentdesk/release_seed.py").write_text("# mocked executable boundary\n")
        with mock.patch.object(release_seed.subprocess, "run") as run:
            run.return_value.returncode = 0
            release_seed.backend_verify(self.archive, backend)
            args, kwargs = run.call_args
            self.assertEqual(args[0], [sys.executable, "-m", "agentdesk.release_seed", "verify",
                                      "--archive", str(self.archive)])
            self.assertEqual(kwargs["cwd"], backend)
            self.assertEqual(kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertEqual(kwargs["env"]["PYTHONPATH"], str(backend))
            self.assertIn("agentdesk-seed-verifier-", kwargs["env"]["AGENTDESK_DATA_DIR"])
            run.return_value.returncode = 1
            run.return_value.stderr = "semantic validation failed"
            with self.assertRaisesRegex(ValueError, "semantic validation failed"):
                release_seed.backend_verify(self.archive, backend)


if __name__ == "__main__":
    unittest.main()
