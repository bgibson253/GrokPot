import asyncio
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import catalog_check
import mcp_support
import package_contract
import runtime_bundle
import release_smoke
import tool_lint


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mcp_export = load("mcp_export", "mcp-export.py")
mcp_check = load("mcp_check", "mcp-check.py")
PERMS = {"network": "none", "fs": ["workspace"], "env": [], "secrets": [], "approval": "always"}


class PermissionTests(unittest.TestCase):
    def test_invalid_permission_values_are_not_printed(self):
        credential = "sk-private-value-123!"
        for field in ("network", "env", "secrets", "approval"):
            value = credential if field == "approval" else [credential]
            errors = tool_lint.permission_errors(dict(PERMS, **{field: value}))
            self.assertTrue(errors)
            self.assertIn("permissions." + field, str(errors))
            self.assertNotIn(credential, str(errors))
        errors = tool_lint.permission_errors(dict(PERMS, **{credential: credential}))
        self.assertTrue(errors)
        self.assertNotIn(credential, str(errors))

    def test_config_network_and_secret_references(self):
        declaration = {"permissions": copy.deepcopy(PERMS), "config": {"url": "https://api.example.com/v1?key=hidden", "headers": {"x": "$SETTING:openai_api_key", "y": "$ENV:TOKEN"}}}
        errors, _ = tool_lint.lint(declaration, True)
        self.assertEqual(len(errors), 3)
        self.assertNotIn("hidden", str(errors))
        declaration["permissions"].update(network=["*.example.com"], env=["TOKEN"], secrets=["openai_api_key"])
        self.assertEqual(tool_lint.lint(declaration, True), ([], []))
        declaration["config"]["url"] = "https://example.com.evil.test"
        self.assertEqual(len(tool_lint.lint(declaration, True)[0]), 1)

    def test_legacy_strict_and_malformed_declarations(self):
        self.assertEqual(tool_lint.lint({}, False)[0], [])
        self.assertTrue(tool_lint.lint({}, True)[0])
        for update in ({"fs": ["ro:/tmp/../etc"]}, {"fs": ["ro:/tmp//etc"]}, {"network": ["api..example.com"]}, {"env": ["bad-name"]}, {"secrets": ["not-a-key"]}, {"approval": "sometimes"}):
            self.assertTrue(tool_lint.permission_errors(dict(PERMS, **update)), update)
        for text in ("---\nname: a\nname: b\n---\n", "---\nname: x\n---suffix\n"):
            with self.assertRaises(ValueError):
                tool_lint.parse_frontmatter(text)


class PackageIntegrationTests(unittest.TestCase):
    def manifest(self):
        return {"format": 1, "package": {"id": "example.tool", "version": "1.0.0", "kind": "tool", "slug": "offline_summary", "publisher": "Example", "requires": {"python": "", "node": "", "os": [], "bins": [], "tools": [], "mcp": []}, "permissions": copy.deepcopy(PERMS)}, "files": [{"path": "TOOL.md", "sha256": "0" * 64, "size": 1}]}

    def test_schema_is_fully_offline_and_tool_permissions_agree(self):
        payload = {"TOOL.md": (SCRIPTS.parent / "examples/tools/offline-summary/TOOL.md").read_bytes()}
        manifest = self.manifest()
        package_contract.validate_payload(manifest, payload)
        manifest["package"]["permissions"]["network"] = ["example.com"]
        with self.assertRaisesRegex(ValueError, "permissions differ"):
            package_contract.validate_payload(manifest, payload)

    def test_invalid_manifest_kind_slug_and_config_are_refused(self):
        original = (SCRIPTS.parent / "examples/tools/offline-summary/TOOL.md").read_bytes()
        manifest = self.manifest()
        invalid = copy.deepcopy(manifest)
        invalid["files"][0]["sha256"] = "bad"
        with self.assertRaisesRegex(ValueError, "schema mismatch"):
            package_contract.validate_manifest(invalid)
        for before, after in ((b"name: offline_summary", b"name: other"), (b"kind: script", b"kind: unsupported"), (b'command: "pwd"', b'command: "curl https://forbidden.example/"')):
            with self.assertRaises(ValueError):
                package_contract.validate_payload(manifest, {"TOOL.md": original.replace(before, after)})
        with self.assertRaises(ValueError):
            package_contract.validate_payload(manifest, {"TOOL.md": original, "SKILL.md": original})


class CatalogTests(unittest.TestCase):
    def test_exact_account_price_context_and_unknown_model(self):
        config = {"default_model": "openai@work:model", "tier_models": {"standard": "default"}}
        row = {"provider": "openai", "account": "work", "model": "model", "price": {"input": 1, "output": 2}, "context_length": 128000}
        self.assertEqual([x[0] for x in catalog_check.inspect_catalog(config, {"models": [row]})], [0, 0])
        for field, value in (("account", "default"), ("model", "other")):
            self.assertEqual(catalog_check.inspect_catalog(config, {"models": [dict(row, **{field: value})]})[0][0], 2)
        for field, value in (("price", {"input": float("nan"), "output": 2}), ("context_length", True)):
            self.assertEqual(catalog_check.inspect_catalog(config, {"models": [dict(row, **{field: value})]})[0][0], 3)
        with self.assertRaises(ValueError):
            catalog_check.inspect_catalog(config, {"models": [dict(row, account=[])]})


class MCPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agentdesk-interop-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.server = {"name": "fixture", "version": "1.0.0", "command": sys.executable, "args": []}
        self.config = self.root / "mcp.json"

    def save(self, server=None):
        self.config.write_text(json.dumps({"servers": [server or self.server]}))

    def test_validation_rejects_unpinned_credentials_and_env_injection(self):
        for update in ({"version": "latest"}, {"command": "python"}, {"env": {"API_KEY": "secret"}}, {"env": {"PYTHONPATH": "/tmp"}}, {"command": "/usr/bin/npx", "args": ["pkg@latest"]}, {"enabled": "yes"}):
            with self.assertRaises(ValueError):
                mcp_support.validate({"servers": [dict(self.server, **update)]})
        mcp_support.validate({"servers": [dict(self.server, command="/usr/bin/npx", args=["--yes", "pkg@1.0.0"])]})

    def test_export_preserves_references_and_existing_output(self):
        self.save(dict(self.server, env={"API_KEY": "${FIXTURE_API_KEY}"}))
        out = self.root / "export"
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.dict(os.environ, {"FIXTURE_API_KEY": "must-not-appear"}):
            self.assertEqual(mcp_export.main(["--config", str(self.config), "--output", str(out)]), 0)
        text = (out / ".mcp.json").read_text()
        self.assertIn("${FIXTURE_API_KEY}", text)
        self.assertNotIn("must-not-appear", text)
        before = {p.name: p.read_bytes() for p in out.iterdir()}
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(mcp_export.main(["--config", str(self.config), "--output", str(out)]), 1)
        self.assertEqual(before, {p.name: p.read_bytes() for p in out.iterdir()})
        self.assertEqual((out / ".mcp.json").stat().st_mode & 0o777, 0o600)

    def test_no_probe_starts_no_process(self):
        self.save()
        with mock.patch.object(mcp_support.asyncio, "create_subprocess_exec", side_effect=AssertionError("not authorized")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mcp_check.main(["--config", str(self.config)]), 3)

    def fixture(self, behavior="ok"):
        script = self.root / "server.py"
        script.write_text("""
import json, os, sys, time
assert 'FIXTURE_PARENT_SECRET' not in os.environ
assert os.environ['HOME'] == os.environ['AGENTDESK_DATA_DIR']
for line in sys.stdin:
    call = json.loads(line)
    if 'id' not in call: continue
    method = call['method']
    if method == 'initialize':
        result = {'protocolVersion':'2025-11-25','capabilities':{'tools':{}}}
    elif method == 'tools/list':
        if BEHAVIOR == 'timeout': time.sleep(5)
        page = call.get('params', {}).get('cursor')
        name = 'use_skill' if page else 'run_shell'
        if BEHAVIOR == 'duplicate': name = 'run_shell'
        schema = {'type':'object','properties':{}}
        if BEHAVIOR == 'bad_schema': schema = {'type':'not-json-schema'}
        result = {'tools':[{'name':name,'inputSchema':schema}]}
        if page is None or BEHAVIOR == 'cursor': result['nextCursor'] = 'next'
    else:
        raise AssertionError('conformance must never call tools')
    print(json.dumps({'jsonrpc':'2.0','id':call['id'],'result':result}), flush=True)
""".replace("BEHAVIOR", repr(behavior)))
        return dict(self.server, args=[str(script)])

    def test_stdio_negotiation_pagination_and_isolation(self):
        with mock.patch.dict(os.environ, {"FIXTURE_PARENT_SECRET": "sensitive"}):
            result = asyncio.run(mcp_support.check_server(self.fixture(), timeout=2, expected=["run_shell", "use_skill"]))
        self.assertEqual(result["tool_count"], 2)
        self.assertEqual(result["protocol"], "2025-11-25")

    def test_stdio_rejects_bad_schema_duplicate_loop_and_timeout(self):
        for behavior in ("bad_schema", "duplicate", "cursor", "timeout"):
            with self.subTest(behavior=behavior), self.assertRaises(Exception):
                asyncio.run(mcp_support.check_server(self.fixture(behavior), timeout=.3))


class RuntimeTests(unittest.TestCase):
    def test_smoke_cleans_owned_group_even_after_electron_has_exited(self):
        process = mock.Mock(pid=123456)
        process.poll.return_value = 0
        with mock.patch.object(release_smoke.os, 'killpg') as kill:
            release_smoke.stop_process_group(process)
        self.assertEqual(kill.call_args_list, [mock.call(123456, release_smoke.signal.SIGTERM), mock.call(123456, release_smoke.signal.SIGKILL)])

    def test_runtime_hashes_symlinks_and_transactional_copy(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch) / "runtime"
            (root / "bin").mkdir(parents=True)
            python = root / "bin/python3"
            python.write_text("#!/bin/sh\nexit 0\n")
            python.chmod(0o755)
            manifest = {"format": 1, "platform": "darwin", "arch": "arm64", "python": "bin/python3", "provenance": "synthetic test, never a release runtime", "files": runtime_bundle.inventory(root)}
            (root / "RUNTIME.json").write_text(json.dumps(manifest))
            runtime_bundle.verify(root)
            dest = Path(scratch) / "copied"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(runtime_bundle.main([str(root), "--copy-to", str(dest)]), 0)
            self.assertEqual(runtime_bundle.inventory(dest), manifest["files"])
            python.write_text("tampered")
            with self.assertRaises(ValueError):
                runtime_bundle.verify(root)
            python.unlink()
            python.symlink_to("/usr/bin/false")
            with self.assertRaises(ValueError):
                runtime_bundle.verify(root)


if __name__ == "__main__":
    unittest.main()
