"""Public declaration failures must remain actionable and redact arbitrary keys."""
import contextlib
import copy
import io
from pathlib import Path
import sys
import tempfile
import unittest

import yaml

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import package_contract
import tool_lint

PERMISSIONS = {"network": "none", "fs": ["workspace"], "env": [],
               "secrets": [], "approval": "always"}


class ManifestEdgeTests(unittest.TestCase):
    def test_container_runtime_kind_is_rejected_cleanly(self):
        manifest = {
            "format": 1,
            "package": {"id": "example.tool", "version": "1.0.0", "kind": "tool",
                        "slug": "example", "publisher": "Example",
                        "requires": {"python": "", "node": "", "os": [], "bins": [],
                                     "tools": [], "mcp": []},
                        "permissions": copy.deepcopy(PERMISSIONS)},
            "files": [{"path": "TOOL.md", "sha256": "0" * 64, "size": 1}],
        }
        for kind in ([], {"invalid": "kind"}):
            with self.subTest(kind=kind):
                data = {"name": "example", "kind": kind, "permissions": PERMISSIONS}
                payload = ("---\n" + yaml.safe_dump(data) + "---\nExample\n").encode()
                with self.assertRaisesRegex(ValueError, "supported runtime kind"):
                    package_contract.validate_payload(manifest, {"TOOL.md": payload})

    def test_configuration_key_is_never_echoed_in_diagnostics(self):
        credential = "sk-private-key-used-as-field-123"
        data = {"permissions": copy.deepcopy(PERMISSIONS),
                "config": {"headers": {credential: "$ENV:UNDECLARED"}}}
        errors, warnings = tool_lint.lint(data, strict=True)
        self.assertEqual(len(errors), 1)
        self.assertEqual(warnings, [])
        self.assertIn("permissions.env", errors[0])
        self.assertNotIn(credential, str(errors))

    def test_cli_reports_denied_url_without_echoing_key_or_value(self):
        credential = "sk-private-key-used-as-field-456"
        data = {"name": "example", "kind": "http", "permissions": PERMISSIONS,
                "config": {credential: "https://forbidden.example/?token=secret-value"}}
        with tempfile.TemporaryDirectory() as directory:
            descriptor = Path(directory) / "TOOL.md"
            descriptor.write_text("---\n" + yaml.safe_dump(data) + "---\nExample\n")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                result = tool_lint.main(["--strict", str(descriptor)])
        self.assertEqual(result, 1)
        self.assertIn("permissions.network", output.getvalue())
        self.assertNotIn(credential, output.getvalue())
        self.assertNotIn("secret-value", output.getvalue())


if __name__ == "__main__":
    unittest.main()
