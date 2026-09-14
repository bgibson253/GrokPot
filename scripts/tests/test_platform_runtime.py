"""Portable bundle contract tests; use inert files and never execute a runtime."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime_bundle


class PlatformRuntimeTests(unittest.TestCase):
    def fixture(self, root, platform, arch):
        relative = 'python.exe' if platform == 'win32' else 'bin/python3'
        executable = root / relative
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.write_bytes(b'inert runtime fixture')
        executable.chmod(0o755)
        manifest = dict(format=1, platform=platform, arch=arch, python=relative,
                        provenance='inert test fixture', files=runtime_bundle.inventory(root))
        (root / 'RUNTIME.json').write_text(json.dumps(manifest))
        return manifest

    def test_all_supported_platform_arch_pairs_and_mismatches(self):
        for platform in ('darwin', 'linux', 'win32'):
            for arch in ('arm64', 'x64'):
                with self.subTest(platform=platform, arch=arch), tempfile.TemporaryDirectory() as scratch:
                    root = Path(scratch)
                    self.fixture(root, platform, arch)
                    runtime_bundle.verify(root, target_platform=platform, target_arch=arch)
                    with self.assertRaisesRegex(ValueError, 'platform'):
                        runtime_bundle.verify(root, target_platform='win32' if platform != 'win32' else 'linux')
                    with self.assertRaisesRegex(ValueError, 'architecture'):
                        runtime_bundle.verify(root, target_arch='x64' if arch == 'arm64' else 'arm64')

    def test_wrong_host_is_rejected_before_executing_supplied_code(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            self.fixture(root, 'win32', 'x64')
            with patch.object(runtime_bundle.sys, 'platform', 'linux'), patch.object(runtime_bundle.subprocess, 'run') as run:
                with self.assertRaisesRegex(ValueError, 'native host'):
                    runtime_bundle.verify(root, execute=True)
                run.assert_not_called()

    def test_windows_manifest_cannot_use_posix_interpreter_or_escape(self):
        for executable in ('bin/python3', '../python.exe', 'C:/python.exe'):
            with tempfile.TemporaryDirectory() as scratch:
                root = Path(scratch)
                manifest = self.fixture(root, 'win32', 'x64')
                manifest['python'] = executable
                (root / 'RUNTIME.json').write_text(json.dumps(manifest))
                with self.assertRaisesRegex(ValueError, 'python.exe'):
                    runtime_bundle.verify(root)
