import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.error import HTTPError

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import check_backend
import doctor
import dependencies


def healthy(provider="mock"):
    return {"default_model": f"{provider}:model", "tier_models": {t: f"{provider}:model" for t in doctor.TIERS}}


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "config.json"
        self.env = mock.patch.object(doctor, "environment", return_value=[])
        self.env.start()
        self.addCleanup(self.env.stop)
        # Every test refuses network unless an explicit mocked response is supplied.
        self.network = mock.patch.object(doctor.request, "build_opener", side_effect=AssertionError("unexpected network"))
        self.open = self.network.start()
        self.addCleanup(self.network.stop)

    def run_doctor(self, config, *args):
        self.config.write_text(json.dumps(config))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = doctor.main(["--config", str(self.config), *args])
        return code, output.getvalue()

    def test_healthy_offline(self):
        code, output = self.run_doctor(healthy())
        self.assertEqual(code, 0)
        self.assertIn("standard / mock@default", output)
        self.assertIn("No model calls made", output)
        self.open.assert_not_called()

    def test_missing_credential(self):
        code, output = self.run_doctor(healthy("anthropic"))
        self.assertEqual(code, 2)
        self.assertIn("Missing credential", output)
        self.assertIn("Settings > Models", output)

    def test_named_account_with_credential_is_valid_offline(self):
        config = healthy()
        config["tier_models"]["standard"] = "openai@work:model"
        config["provider_accounts"] = {"openai": [{"id": "work", "api_key": "test-secret"}]}
        code, output = self.run_doctor(config)
        self.assertEqual(code, 0)
        self.assertIn("standard / openai@work / model", output)
        self.assertIn("remaining credit are unverified", output)
        self.assertNotIn("test-secret", output)
        self.open.assert_not_called()

    def test_malformed_tier(self):
        config = healthy()
        config["tier_models"]["standard"] = {"bad": "shape"}
        code, output = self.run_doctor(config)
        self.assertEqual(code, 2)
        self.assertIn("Malformed model", output)

    def test_unknown_tier_and_malformed_json_are_actionable(self):
        config = healthy()
        config["tier_models"]["premium"] = "mock:model"
        self.assertEqual(self.run_doctor(config)[0], 2)
        self.config.write_text("{broken json")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(doctor.main(["--config", str(self.config)]), 2)
        self.assertIn("Cannot read configuration JSON", output.getvalue())
        self.open.assert_not_called()

    def test_missing_and_disabled_account(self):
        for accounts in ({}, {"openai": [{"id": "work", "enabled": False, "api_key": "test-secret"}]}):
            config = healthy()
            config["tier_models"]["standard"] = "openai@work:model"
            config["provider_accounts"] = accounts
            code, output = self.run_doctor(config)
            self.assertEqual(code, 2)
            self.assertIn("missing or disabled", output)
            self.assertNotIn("test-secret", output)

    def test_subscription_not_claimed_healthy(self):
        code, output = self.run_doctor(healthy("chatgpt"))
        self.assertEqual(code, 3)
        self.assertIn("sign-in is stored separately", output)

    def test_automatic_tiers_are_explicitly_unchecked(self):
        code, output = self.run_doctor({"default_model": "mock:model"})
        self.assertEqual(code, 3)
        self.assertIn("resolves Auto at runtime", output)

    def test_redacted_and_malformed_config(self):
        config = healthy("openai")
        config["openai_api_key"] = "***"
        self.assertEqual(self.run_doctor(config)[0], 3)
        self.assertEqual(self.run_doctor({"tier_models": []})[0], 2)
        self.assertEqual(self.run_doctor({"provider_accounts": {"openai": [42]}})[0], 2)

    def response(self, data):
        self.open.side_effect = None
        self.open.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps(data).encode()

    def test_quota_and_auth_failures_are_readable_without_secret_echo(self):
        for message, expected, phrase in (("credit balance is too low test-secret", 4, "credit, quota"),
                                         ("401 invalid api key test-secret", 2, "reconnect this account")):
            self.response({"ok": False, "error": message})
            code, output = self.run_doctor(healthy(), "--probe", "--api-url", "http://127.0.0.1:8765")
            self.assertEqual(code, expected)
            self.assertIn(phrase, output)
            self.assertNotIn("test-secret", output)
        self.assertEqual(self.open.call_count, 2)  # one call per unique model, not per tier

    def test_probe_success_and_typed_error(self):
        self.response({"ok": True})
        self.assertEqual(self.run_doctor(healthy(), "--probe", "--api-url", "http://127.0.0.1:8765")[0], 0)
        self.response({"ok": False, "error_kind": "quota", "error": "hidden"})
        self.assertEqual(self.run_doctor(healthy(), "--probe", "--api-url", "http://127.0.0.1:8765")[0], 4)

    def test_remote_probe_and_missing_opt_in_rejected(self):
        for args in (("--api-url", "http://127.0.0.1:8765"),
                     ("--probe", "--api-url", "https://remote.example:8765"),
                     ("--probe", "--api-url", "http://127.0.0.1:8765/path")):
            with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
                self.run_doctor(healthy(), *args)
            self.assertEqual(caught.exception.code, 2)
        self.open.assert_not_called()

    def test_timeout_and_backend_auth(self):
        self.open.side_effect = None
        for error, expected in ((TimeoutError(), 5), (HTTPError("test", 401, "hidden", {}, None), 2)):
            self.open.return_value.open.side_effect = error
            self.assertEqual(doctor.probe("http://127.0.0.1:8765", "mock:model", 1)[0], expected)

    def test_loopback_probe_disables_environment_proxies(self):
        self.response({"ok": True})
        with mock.patch.object(doctor.request, "ProxyHandler", wraps=doctor.request.ProxyHandler) as proxy:
            self.assertEqual(doctor.probe("http://127.0.0.1:8765", "mock:model", 1)[0], 0)
            proxy.assert_called_once_with({})

    def test_malformed_probe_response_and_typed_field(self):
        for response in ([], {"ok": "yes"}, {"ok": False, "error_kind": []}, {"ok": False, "error_info": [1]}):
            self.response(response)
            self.assertEqual(doctor.probe("http://127.0.0.1:8765", "mock:model", 1)[0], 5)


class EnvironmentTests(unittest.TestCase):
    def test_invalid_backend_interpreter_is_not_reported_healthy(self):
        for backend_code, expected in ((0, []), (1, [1])):
            def run(command, **kwargs):
                if command[0] == "node":
                    return SimpleNamespace(returncode=0, stdout="v22.22.0")
                if command[0] == "npm":
                    return SimpleNamespace(returncode=0, stdout="11.12.1")
                return SimpleNamespace(returncode=backend_code)
            with mock.patch.object(doctor.subprocess, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(doctor.environment(Path("/fixture")), expected)


class BaselineTests(unittest.TestCase):
    failure = {"nodeid": "tests/test_known.py::test_case", "phase": "call", "message": "AssertionError: known mismatch"}

    def classify(self, failures, status=1, collected=1):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            result = check_backend.classify({"exitstatus": status, "collected": collected, "failures": failures},
                                            {"failures": [self.failure]}, status)
        return result, output.getvalue()

    def test_exact_known_baseline_nonzero(self):
        code, output = self.classify([self.failure])
        self.assertEqual(code, 2)
        self.assertIn("KNOWN BASELINE", output)

    def test_same_test_new_failure_not_hidden(self):
        changed = dict(self.failure, message="AssertionError: a new problem")
        code, output = self.classify([changed])
        self.assertEqual(code, 1)
        self.assertIn("NEW/UNCLASSIFIED", output)

    def test_clean_interrupted_empty_and_mixed(self):
        self.assertEqual(self.classify([], status=0)[0], 0)
        self.assertEqual(self.classify([], status=2)[0], 1)
        self.assertEqual(self.classify([], status=0, collected=0)[0], 1)
        self.assertEqual(self.classify([], status=1)[0], 1)
        self.assertEqual(self.classify([self.failure], status=0)[0], 1)
        self.assertEqual(self.classify([self.failure, dict(self.failure, phase="teardown")])[0], 1)

    def test_gate_drops_inherited_agent_skill_context(self):
        def run(command, *, cwd, env):
            self.assertNotIn("AGENTDESK_SKILL_DIR", env)
            self.assertNotIn("AGENTDESK_SKILLS_DIR", env)
            self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
            Path(env["AGENTDESK_CHECK_REPORT"]).write_text(json.dumps({"exitstatus": 0, "collected": 1, "failures": []}))
            return SimpleNamespace(returncode=0)
        with mock.patch.dict(os.environ, {"AGENTDESK_SKILL_DIR": "/caller/skill", "AGENTDESK_SKILLS_DIR": "/caller/skills"}), mock.patch.object(check_backend.subprocess, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check_backend.main(), 0)

    def test_actual_pytest_report_plugin(self):
        with tempfile.TemporaryDirectory(prefix="agentdesk-gate-fixture-") as scratch:
            root = Path(scratch)
            report = root / "report.json"
            test = root / "test_sample.py"
            env = dict(os.environ, PYTHONPATH=str(SCRIPTS), PYTHONDONTWRITEBYTECODE="1",
                       AGENTDESK_CHECK_REPORT=str(report), AGENTDESK_DATA_DIR=str(root / "data"), PYTEST_ADDOPTS="")
            baseline = None
            for message, expected in (("known mismatch", 2), ("new regression", 1)):
                test.write_text(f'def test_case():\n    raise AssertionError({message!r})\n')
                proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                       "-p", "check_pytest_plugin"], cwd=root, env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                data = json.loads(report.read_text())
                self.assertEqual(data["failures"][0]["nodeid"], "test_sample.py::test_case")
                self.assertEqual(data["failures"][0]["phase"], "call")
                self.assertEqual(data["failures"][0]["message"], "AssertionError: " + message)
                if baseline is None:
                    baseline = {"failures": data["failures"]}
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(check_backend.classify(data, baseline, proc.returncode), expected)


class DependencyTests(unittest.TestCase):
    def test_doctor_checks_node_minor_floor(self):
        for version, expected in (("v20.20.0", 1), ("v22.11.9", 1), ("v22.12.0", 0), ("v22.22.0", 0), ("v24.0.0", 0)):
            with self.subTest(version=version):
                def run(command, **kwargs):
                    return SimpleNamespace(returncode=0, stdout=version if command[0] == "node" else "11.12.1")
                with mock.patch.object(doctor.subprocess, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(doctor.combine(doctor.environment(Path('/fixture'))), expected)

    def test_platform_markers_do_not_require_other_platform_packages(self):
        with tempfile.TemporaryDirectory() as scratch:
            manifest = Path(scratch) / "requirements.txt"
            lock = Path(scratch) / "requirements.lock"
            manifest.write_text('demo==1; python_version >= "3.10"\nabsent==1; python_version < "3.0"\n')
            lock.write_text('demo==9; python_version < "3.0"\n')
            with mock.patch.object(dependencies.metadata, "distribution", return_value=SimpleNamespace(version="1", requires=[])) as lookup, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(dependencies.check(manifest, lock), 0)
                lookup.assert_called_once_with("demo")

    def test_constraints_missing_and_optional_dependencies(self):
        with tempfile.TemporaryDirectory() as scratch:
            manifest = Path(scratch) / "requirements.txt"
            lock = Path(scratch) / "requirements.lock"
            manifest.write_text("demo[optional]>=1\n")
            lock.write_text("demo==1.2\nchild==2.0\n")
            packages = {"demo": SimpleNamespace(version="1.2", requires=['child>=2; extra == "optional"']),
                        "child": SimpleNamespace(version="2.0", requires=[])}
            def lookup(name):
                if name not in packages:
                    raise dependencies.metadata.PackageNotFoundError(name)
                return packages[name]
            with mock.patch.object(dependencies.metadata, "distribution", side_effect=lookup), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(dependencies.check(manifest, lock), 0)
                packages["child"].version = "2.1"
                self.assertEqual(dependencies.check(manifest, lock), 1)
                del packages["child"]
                self.assertEqual(dependencies.check(manifest, lock), 1)


class ShellTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agentdesk-script-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(SCRIPTS, self.root / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("setup-mac.sh", "update-mac.sh"):
            shutil.copy(SCRIPTS.parent / name, self.root / name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.root / "backend/.venv/bin").mkdir(parents=True)
        (self.root / "backend/requirements.txt").write_text("")
        (self.root / "backend/requirements.lock").write_text("")
        (self.root / "frontend").mkdir()
        for relative in ("package.json", "package-lock.json", "frontend/package.json", "frontend/package-lock.json"):
            (self.root / relative).write_text("{}")
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
                        AGENTDESK_DATA_DIR=str(self.root / "fake-data"),
                        AGENTDESK_PYTHON=str(self.root / "backend/.venv/bin/python"),
                        TEST_LOG=str(self.root / "commands.log"), PYTHONDONTWRITEBYTECODE="1")
        self.executable(self.bin / "node", '''#!/bin/bash
if [ "${1:-}" = "--version" ]; then echo "v22.22.0"; exit 0; fi
if [ "${NODE_OLD:-0}" = 1 ]; then exit 1; fi
if [ "${1:-}" = node_modules/electron/install.js ]; then
  echo "electron install" >> "$TEST_LOG"
  exit "${FAIL_ELECTRON_INSTALL:-0}"
fi
if [ "${1:-}" = scripts/electron-check.cjs ]; then exit "${ELECTRON_MISSING:-0}"; fi
if [ "${1:-}" = - ]; then exec REAL_NODE "$@"; fi
exit 0
'''.replace("REAL_NODE", repr(shutil.which("node"))))
        self.executable(self.bin / "npm", '''#!/bin/bash
if [ "${1:-}" = "--version" ]; then echo 11.12.1; exit 0; fi
echo "npm $*" >> "$TEST_LOG"
if [ "${1:-}" = ci ]; then
  if [ "${FAIL_CI:-0}" = 1 ]; then echo "fixture lockfile mismatch" >&2; exit 8; fi
  mkdir -p node_modules frontend/node_modules
fi
if [ "${1:-}" = run ] && [[ " ${FAIL_STEP:-never} " == *" ${2:-} "* ]]; then exit 9; fi
exit 0
''')
        # Installed venv's interpreter is reused; no pip install or model calls can run.
        self.executable(self.root / "backend/.venv/bin/python", f'''#!/bin/bash
if [ "${{1:-}}" = -m ] && [ "${{2:-}}" = pip ]; then
  echo "pip $*" >> "$TEST_LOG"
  if [[ " $* " == *" install "* ]]; then echo "Unexpected install in fixture" >&2; exit 99; fi
  exit 0
fi
exec {str(sys.executable)!r} "$@"
''')

    def executable(self, path, text):
        path.write_text(text)
        path.chmod(0o755)

    def run_shell(self, script, *args):
        return subprocess.run(["bash", script, *args], cwd=self.root, env=self.env, text=True, capture_output=True, timeout=30)

    def test_setup_twice_and_update_check_only_preserve_environment(self):
        self.env.pop("PYTHONDONTWRITEBYTECODE", None)
        marker = self.root / "backend/.venv/preserve-me"
        marker.write_text("existing environment")
        for script in ("setup-mac.sh", "update-mac.sh"):
            result = self.run_shell(script)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        log = (self.root / "commands.log").read_text()
        self.assertEqual(log.count("npm ci "), 1)
        self.assertEqual(log.count("electron install"), 1)
        self.assertIn("no install needed", result.stdout)
        self.assertEqual(marker.read_text(), "existing environment")
        before = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file() and p.name != "commands.log"}
        result = self.run_shell("update-mac.sh", "--check-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        after = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file() and p.name != "commands.log"}
        self.assertEqual(before, after)
        self.assertFalse((self.root / "fake-data").exists())

    def test_old_node_preflight_names_failure(self):
        self.env["NODE_OLD"] = "1"
        result = self.run_shell("setup-mac.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Node 22.12+", result.stderr)
        self.assertIn("FAILED: Node/npm preflight", result.stderr)

    def test_actual_node_preflight_checks_minor_floor(self):
        real_node = repr(shutil.which("node"))
        self.executable(self.bin / "node", '''#!/bin/bash
if [ "${1:-}" = -e ]; then
  exec REAL_NODE -e 'Object.defineProperty(process.versions,"node",{value:process.env.TEST_NODE_VERSION});'"$2"
fi
exec REAL_NODE "$@"
'''.replace("REAL_NODE", real_node))
        for version, expected in (("20.20.0", 1), ("22.11.9", 1), ("22.12.0", 0), ("22.22.0", 0), ("24.0.0", 0)):
            with self.subTest(version=version):
                self.env['TEST_NODE_VERSION'] = version
                result = subprocess.run(['bash','-c','source scripts/common.sh; node_preflight'], cwd=self.root, env=self.env, capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_electron_install_failure_does_not_stamp_and_can_retry(self):
        self.env['FAIL_ELECTRON_INSTALL'] = '7'
        result = self.run_shell('setup-mac.sh')
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertIn('FAILED: Electron binary installation', result.stderr)
        self.assertFalse((self.root / 'node_modules/.agentdesk-setup-fingerprint').exists())
        self.env.pop('FAIL_ELECTRON_INSTALL')
        self.assertEqual(self.run_shell('setup-mac.sh').returncode, 0)

    def test_check_only_missing_electron_never_installs_or_changes_stamp(self):
        self.assertEqual(self.run_shell('setup-mac.sh').returncode, 0)
        stamp = self.root / 'node_modules/.agentdesk-setup-fingerprint'
        previous = stamp.read_bytes()
        installs = (self.root / 'commands.log').read_text().count('electron install')
        self.env['ELECTRON_MISSING'] = '1'
        result = self.run_shell('update-mac.sh', '--check-only')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(stamp.read_bytes(), previous)
        self.assertEqual((self.root / 'commands.log').read_text().count('electron install'), installs)

    def test_invalid_python_preflight_names_failure(self):
        self.env["AGENTDESK_PYTHON"] = str(self.bin / "missing-python")
        result = self.run_shell("setup-mac.sh")
        self.assertEqual(result.returncode, 1)
        self.assertIn("executable Python 3.10+", result.stderr)
        self.assertIn("FAILED: Python preflight", result.stderr)

    def test_missing_manifest_and_check_only_name_failed_step(self):
        result = self.run_shell("update-mac.sh", "--check-only")
        self.assertEqual(result.returncode, 1)
        self.assertIn("FAILED: Node dependency check/install", result.stderr)
        self.assertNotIn("npm ci", (self.root / "commands.log").read_text())
        (self.root / "package-lock.json").unlink()
        result = self.run_shell("setup-mac.sh")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Restore the complete source bundle", result.stderr)
        self.assertIn("FAILED: dependency manifests", result.stderr)

    def test_lock_change_and_failed_npm_install_are_retryable(self):
        self.assertEqual(self.run_shell("setup-mac.sh").returncode, 0)
        stamp = self.root / "node_modules/.agentdesk-setup-fingerprint"
        old_stamp = stamp.read_text()
        (self.root / "frontend/package-lock.json").write_text('{"name":"changed-fixture"}')
        self.env["FAIL_CI"] = "1"
        result = self.run_shell("update-mac.sh")
        self.assertEqual(result.returncode, 8)
        self.assertIn("FAILED: Node dependency check/install", result.stderr)
        self.assertEqual(stamp.read_text(), old_stamp)
        self.env.pop("FAIL_CI")
        result = self.run_shell("update-mac.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotEqual(stamp.read_text(), old_stamp)
        self.assertEqual(self.run_shell("update-mac.sh").returncode, 0)
        self.assertEqual((self.root / "commands.log").read_text().count("npm ci "), 3)

    def test_missing_venv_is_created_once_using_mocked_bootstrap(self):
        template = self.root / "python-template"
        shutil.copy(self.root / "backend/.venv/bin/python", template)
        shutil.rmtree(self.root / "backend/.venv")
        bootstrap = self.bin / "bootstrap-python"
        self.executable(bootstrap, f'''#!/bin/bash
if [ "${{1:-}}" = -m ] && [ "${{2:-}}" = venv ]; then
  echo "venv create" >> "$TEST_LOG"
  mkdir -p "$3/bin"
  cp {str(template)!r} "$3/bin/python"
  exit 0
fi
exec {str(sys.executable)!r} "$@"
''')
        self.env["AGENTDESK_PYTHON"] = str(bootstrap)
        for script in ("setup-mac.sh", "update-mac.sh"):
            result = self.run_shell(script)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        log = (self.root / "commands.log").read_text()
        self.assertEqual(log.count("venv create"), 1)
        self.assertEqual(log.count("npm ci "), 1)
        self.assertNotIn("pip -m pip install", log)

    def test_build_failure_names_step_and_can_be_retried(self):
        self.env["FAIL_STEP"] = "build"
        result = self.run_shell("setup-mac.sh")
        self.assertEqual(result.returncode, 9)
        self.assertIn("FAILED: frontend build", result.stderr)
        self.env.pop("FAIL_STEP")
        self.assertEqual(self.run_shell("update-mac.sh").returncode, 0)
        self.assertEqual((self.root / "commands.log").read_text().count("npm ci "), 1)

    def test_missing_dependency_install_failure_names_step(self):
        (self.root / "backend/requirements.txt").write_text("agentdesk-nonexistent-test-fixture==0.0\n")
        result = self.run_shell("setup-mac.sh")
        self.assertEqual(result.returncode, 99)
        self.assertIn("FAILED: Python dependency check/install", result.stderr)
        self.assertNotIn("npm ci", (self.root / "commands.log").read_text())

    def test_invalid_venv_is_preserved(self):
        self.env["AGENTDESK_PYTHON"] = sys.executable
        self.executable(self.root / "backend/.venv/bin/python", "#!/bin/bash\nexit 1\n")
        result = self.run_shell("setup-mac.sh")
        self.assertEqual(result.returncode, 1)
        self.assertIn("has not been deleted", result.stderr)
        self.assertIn("FAILED: backend virtual environment", result.stderr)
        self.assertTrue((self.root / "backend/.venv/bin/python").exists())

    def test_gate_all_green_baseline_and_failed_step(self):
        self.executable(self.root / "backend/.venv/bin/python", '''#!/bin/bash
if [ "${1:-}" = scripts/check_backend.py ]; then exit "${BACKEND_STATUS:-0}"; fi
exit 0
''')
        for backend, failed, expected in ((0, "never", 0), (2, "never", 2), (1, "never", 1), (2, "lint", 1), (0, "typecheck", 1), (2, "typecheck lint", 1)):
            self.env.update(BACKEND_STATUS=str(backend), FAIL_STEP=failed)
            result = self.run_shell("scripts/check.sh")
            self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
            self.assertIn("frontend lint", result.stdout)
            if failed != "never":
                for name in failed.split():
                    self.assertIn("FAIL: frontend " + name, result.stderr)


if __name__ == "__main__":
    unittest.main()
