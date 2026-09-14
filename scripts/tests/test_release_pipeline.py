"""Release gates exercise artifact integrity, runtime relocation and data isolation."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import prepare_runtime
import release_metadata
import release_smoke
import runtime_bundle
import source_archive


class ReleasePipelineTests(unittest.TestCase):
    def test_windows_runtime_prunes_only_foreign_launchers_before_inventory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            foreign = ["pip/_vendor/distlib/t64-arm.exe", "pip/_vendor/distlib/w64-arm.exe",
                       "setuptools/cli-arm64.exe", "setuptools/gui-arm64.exe"]
            retained = ["pip/_vendor/distlib/t64.exe", "pip/_vendor/distlib/w64.exe",
                        "setuptools/cli-64.exe", "setuptools/gui-64.exe", "setuptools/LICENSE"]
            for name in foreign + retained:
                file = root / "Lib/site-packages" / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(b"unchanged fixture")
            before = runtime_bundle.inventory(root)
            self.assertEqual(prepare_runtime.prune_foreign_launchers(root, "darwin-arm64"), [])
            self.assertEqual(runtime_bundle.inventory(root), before)
            removed = prepare_runtime.prune_foreign_launchers(root, "win32-x64")
            self.assertEqual(set(removed), {"Lib/site-packages/" + name for name in foreign})
            self.assertEqual(runtime_bundle.inventory(root), {name: digest for name, digest in before.items() if name not in removed})

    def test_runtime_discovery_ignores_minor_version_aliases_and_rejects_ambiguity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            desired = root / 'cpython-3.11.15-windows-x86_64-none'
            desired.mkdir()
            (root / 'cpython-3.11-windows-x86_64-none').mkdir()
            (root / 'cpython-3.12.10-windows-x86_64-none').mkdir()
            self.assertEqual(prepare_runtime.downloaded_runtime(root, '3.11.15'), desired.resolve())
            (root / 'cpython-3.11.15-another-target').mkdir()
            with self.assertRaises(ValueError):
                prepare_runtime.downloaded_runtime(root, '3.11.15')

    def artifacts(self, directory, signed=True):
        for platform, (native, arch, ext, _) in release_metadata.TARGETS.items():
            short = {'darwin': 'mac', 'win32': 'win'}.get(native, native)
            file_arch = 'x86_64' if platform == 'linux' else arch
            name = f'GrokPot-0.5.0-{short}-{file_arch}.{ext}'
            artifact = directory / name
            artifact.write_bytes(b'inert installer fixture ' + platform.encode())
            (directory / f'smoke-{platform}.json').write_text(json.dumps(dict(
                ok=True, launched=True, frontend_verified=True, renderer_verified=True, isolated_data=True, runtime_mode='bundled',
                platform=native, arch=arch, version='0.5.0', artifact=name, signed=signed,
                sha256=release_smoke.sha256(artifact), size_bytes=artifact.stat().st_size)))

    def test_verified_public_artifacts_produce_website_links_and_checksums(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.artifacts(root)
            manifest, checksums, records = release_metadata.assemble(root, 'owner/repo', '0.5.0', True)
            self.assertEqual(len(records), 3)
            self.assertEqual(len(checksums.splitlines()), 3)
            for item in manifest['platforms'].values():
                self.assertIs(item['available'], True)
                self.assertTrue(item['url'].startswith('https://github.com/owner/repo/releases/download/v0.5.0/GrokPot-'))
            self.assertTrue(manifest['platforms']['linux']['url'].endswith('-linux-x86_64.AppImage'))

    def test_candidates_stay_disabled_and_unsigned_public_release_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.artifacts(root, signed=False)
            manifest, _, _ = release_metadata.assemble(root, 'owner/repo', '0.5.0')
            self.assertTrue(all(item['available'] is False and item['url'] == '' for item in manifest['platforms'].values()))
            with self.assertRaisesRegex(ValueError, 'signing'):
                release_metadata.assemble(root, 'owner/repo', '0.5.0', True)

    def test_changed_installer_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.artifacts(root)
            next(root.glob('*.dmg')).write_bytes(b'tampered')
            with self.assertRaisesRegex(ValueError, 'smoke evidence'):
                release_metadata.assemble(root, 'owner/repo', '0.5.0', True)

    def test_unsigned_public_beta_requires_explicit_matching_tag_and_native_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.artifacts(root, signed=False)
            manifest, _, _ = release_metadata.assemble(root, 'owner/repo', '0.5.0', prerelease_tag='v0.5.0-beta.1')
            for platform, item in manifest['platforms'].items():
                self.assertIs(item['available'], True)
                self.assertIn('/v0.5.0-beta.1/', item['url'])
                self.assertIn('beta', item['details'].lower())
                if platform != 'linux':
                    self.assertIn('Unsigned', item['details'])
            for tag in ['', 'v0.5.0', 'v0.4.0-beta.1', 'v0.5.0-beta.1/evil']:
                with self.assertRaises(ValueError):
                    release_metadata.assemble(root, 'owner/repo', '0.5.0', prerelease_tag=tag)
            with self.assertRaises(ValueError):
                release_metadata.assemble(root, 'owner/repo', '0.5.0', True, 'v0.5.0-beta.1')
            (root / 'smoke-linux.json').unlink()
            with self.assertRaises(FileNotFoundError):
                release_metadata.assemble(root, 'owner/repo', '0.5.0', prerelease_tag='v0.5.0-beta.1')

    def test_missing_or_incomplete_native_acceptance_is_refused(self):
        for key, value in [('ok', False), ('ok', 1), ('launched', False), ('frontend_verified', False),
                           ('runtime_mode', 'external-python-required'), ('version', '0.4.0'), ('arch', 'x64')]:
            with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.artifacts(root)
                file = root / 'smoke-macos.json'
                evidence = json.loads(file.read_text()); evidence[key] = value; file.write_text(json.dumps(evidence))
                with self.assertRaises(ValueError):
                    release_metadata.assemble(root, 'owner/repo', '0.5.0', True)

    def test_invalid_repository_and_version_are_refused(self):
        for repo, version in [('owner/repo?x=1', '0.5.0'), ('../repo', '0.5.0'), ('owner/repo', '../0.5.0')]:
            with self.assertRaises(ValueError):
                release_metadata.assemble(Path('/unused'), repo, version)

    def test_smoke_environment_isolates_profiles_and_does_not_inherit_credentials(self):
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'fixture', 'AGENTDESK_PYTHON': '/wrong',
                                    'PYTHONPATH': '/wrong', 'AGENTDESK_DEV': '1', 'SystemRoot': 'system'}, clear=True):
            env = release_smoke.smoke_env(Path('/isolated'))
        for key in ('OPENAI_API_KEY', 'AGENTDESK_PYTHON', 'PYTHONPATH', 'AGENTDESK_DEV'):
            self.assertNotIn(key, env)
        self.assertEqual(env['SystemRoot'], 'system')
        for key in ('HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'AGENTDESK_DATA_DIR', 'XDG_CONFIG_HOME'):
            self.assertIn('isolated', env[key])

    def test_health_uses_actual_backend_schema_and_status_contract(self):
        self.assertTrue(release_smoke.healthy({'status': 'ok', 'schema': {'ok': True}, 'version': '0.5.0'}, '0.5.0'))
        for value in [None, [], {'ok': True, 'version': '0.5.0'}, {'status': 'ok', 'schema': {'ok': False}, 'version': '0.5.0'},
                      {'status': 'ok', 'schema': {'ok': True}, 'version': 'old'}]:
            self.assertFalse(release_smoke.healthy(value, '0.5.0'))

    def test_runtime_copies_only_internal_file_aliases(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); source = root / 'source'; source.mkdir()
            (source / 'python').write_bytes(b'fixture')
            try:
                (source / 'alias').symlink_to('python')
            except OSError:
                self.skipTest('host does not allow symlink creation')
            prepare_runtime.copy_runtime(source, root / 'copied')
            self.assertFalse((root / 'copied/alias').is_symlink())
            self.assertEqual((root / 'copied/alias').read_bytes(), b'fixture')
            (source / 'alias').unlink(); (source / 'alias').symlink_to(root / 'copied/python')
            with self.assertRaisesRegex(ValueError, 'escapes'):
                prepare_runtime.copy_runtime(source, root / 'refused')

    def test_runtime_verification_explicitly_disables_bytecode_in_isolated_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            relative = 'python.exe' if sys.platform == 'win32' else 'bin/python3'
            interpreter = root / relative; interpreter.parent.mkdir(parents=True, exist_ok=True)
            interpreter.write_bytes(b'fixture'); interpreter.chmod(0o755)
            arch = prepare_runtime.native_target().rsplit('-', 1)[1]
            (root / 'RUNTIME.json').write_text(json.dumps(dict(format=1, platform=sys.platform, arch=arch,
                python=relative, provenance='inert fixture', files=runtime_bundle.inventory(root))))
            with patch.object(runtime_bundle.subprocess, 'run') as run:
                runtime_bundle.verify(root, execute=True)
            self.assertEqual(run.call_count, 2)
            self.assertTrue(all('-I' in call.args[0] and '-B' in call.args[0] for call in run.call_args_list))

    def test_source_export_excludes_private_data_dependencies_and_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in source_archive.FILES:
                (root / name).write_text('source')
            for name in ['frontend/src/app.ts', 'frontend/node_modules/package/index.js', 'backend/.venv/python',
                         'backend/agentdesk.db', 'backend/.env.production', 'backend/evidence/log.txt', 'frontend/dist/index.html']:
                file = root / name; file.parent.mkdir(parents=True, exist_ok=True); file.write_text('fixture')
            paths = {p.as_posix() for p, _ in source_archive.source_files(root)}
            self.assertIn('frontend/src/app.ts', paths)
            self.assertFalse(any('node_modules' in p or '.venv' in p or 'evidence' in p or '.env' in p or p.endswith('.db') or '/dist/' in p for p in paths))


if __name__ == '__main__':
    unittest.main()
