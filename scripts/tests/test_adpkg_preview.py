"""Offline author workflow and compatibility regressions; no runtime imports."""
import contextlib
import hashlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import adpkg


class PreviewCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "skill"
        shutil.copytree(SCRIPTS / "tests/fixtures/packages/skill-v1", self.source)
        self.output = self.root / "demo.adpkg"
        key = Ed25519PrivateKey.generate()
        self.key = self.root / "private.pem"
        self.public = self.root / "public.pem"
        self.key.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        self.public.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = adpkg.main(list(map(str, args)))
        return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def snapshot(self):
        return {p.relative_to(self.root).as_posix():p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_lint_and_inspect_are_read_only_and_share_manifest(self):
        before = self.snapshot()
        code, lint, _ = self.cli("lint", self.source)
        self.assertEqual(code, 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(lint["signature_status"], "source")
        self.assertIsNone(lint["package_sha256"])
        adpkg.pack(self.source, self.output)
        before = self.snapshot()
        code, preview, _ = self.cli("inspect", self.output)
        self.assertEqual(code, 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(lint["manifest"], preview["manifest"])
        self.assertEqual(lint["manifest_sha256"], preview["manifest_sha256"])
        self.assertEqual(preview["signature_status"], "unsigned")
        self.assertFalse(preview["permissions_enforced"])
        self.assertEqual(preview["runtime_activation"], "unsupported")
        schema = json.loads((SCRIPTS.parent/"schemas/package-preview.schema.json").read_text())
        registry = Registry()
        for filename in ["skill-package.schema.json", "tool-manifest.schema.json"]:
            document = json.loads((SCRIPTS.parent/"schemas"/filename).read_text())
            registry = registry.with_resource(document["$id"], Resource.from_contents(document))
        validator = Draft202012Validator(schema, registry=registry)
        validator.validate(preview)
        validator.validate(lint)
        invalid = dict(preview, signature_status="verified")
        self.assertTrue(list(validator.iter_errors(invalid)))

    def test_signed_inspection_requires_explicit_trust(self):
        adpkg.pack(self.source, self.output, self.key)
        before = self.snapshot()
        code, result, error = self.cli("inspect", self.output)
        self.assertEqual(code, 1)
        self.assertIsNone(result)
        self.assertIn("explicit --trust", error)
        code, result, _ = self.cli("inspect", self.output, "--trust", self.public)
        self.assertEqual(code, 0)
        self.assertEqual(result["signature_status"], "verified")
        self.assertTrue(result["signer"].startswith("sha256:"))
        self.assertEqual(before, self.snapshot())

    def test_trust_flag_does_not_accept_unsigned(self):
        adpkg.pack(self.source, self.output)
        code, _, error = self.cli("inspect", self.output, "--trust", self.public)
        self.assertEqual(code, 1)
        self.assertIn("missing MANIFEST.sig", error)

    def test_tampered_payload_and_signature_fail(self):
        adpkg.pack(self.source, self.output, self.key)
        original = self.output.read_bytes()
        for target in ["SKILL.md", "MANIFEST.sig"]:
            self.output.write_bytes(original)
            with zipfile.ZipFile(self.output) as archive:
                entries = {name:archive.read(name) for name in archive.namelist()}
            if target == "SKILL.md":
                entries[target] += b"tamper"
            else:
                doc = json.loads(entries[target])
                doc["signature"] = "A"*86+"=="
                entries[target] = adpkg.canonical_json(doc)
            with zipfile.ZipFile(self.output, "w") as archive:
                for name, raw in entries.items():archive.writestr(name, raw)
            self.assertEqual(self.cli("inspect", self.output, "--trust", self.public)[0], 1)

    def test_metadata_file_preserves_vendor_bytes(self):
        meta = adpkg._frontmatter(self.source/"SKILL.md")["package"]
        vendor = self.source/"SKILL.md"
        vendor.write_text("---\nname: demo-skill\ndescription: unchanged vendor\n---\nBody\n")
        before = vendor.read_bytes()
        metadata = self.root/"metadata.json"
        metadata.write_text(json.dumps(meta))
        code, preview, _ = self.cli("lint", self.source, "--metadata-file", metadata)
        self.assertEqual(code, 0)
        code, _, _ = self.cli("pack", self.source, "-o", self.output, "--metadata-file", metadata)
        self.assertEqual(code, 0)
        with zipfile.ZipFile(self.output) as archive:
            self.assertEqual(archive.read("SKILL.md"), before)
        self.assertEqual(preview["manifest"], adpkg.inspect_package(self.output)["manifest"])

    def test_bad_metadata_and_missing_source_are_actionable(self):
        metadata = self.root/"metadata.json"
        for raw in [b'{"format":1,"format":1}', b'[]', b'\xff', b'{}']:
            metadata.write_bytes(raw)
            self.assertEqual(self.cli("lint", self.source, "--metadata-file", metadata)[0], 1)
        with mock.patch.object(adpkg, "MAX_MANIFEST_SIZE", 2):
            metadata.write_text("123")
            self.assertEqual(self.cli("lint", self.source, "--metadata-file", metadata)[0], 1)
        self.assertEqual(self.cli("lint", self.root/"absent")[0], 1)
        self.assertFalse(self.output.exists())

    def test_lint_rejects_symlink_and_permission_mismatch_without_writes(self):
        (self.source/"linked").symlink_to(self.public)
        before=self.snapshot()
        self.assertEqual(self.cli("lint", self.source)[0], 1)
        self.assertEqual(before,self.snapshot())
        (self.source/"linked").unlink()
        tool=SCRIPTS.parent/"examples/tools/offline-summary"
        metadata=SCRIPTS.parent/"examples/packages/offline-summary.metadata.json"
        self.assertEqual(self.cli("lint",tool,"--metadata-file",metadata)[0],0)
        bad=json.loads(metadata.read_text());bad["permissions"]["approval"]="never"
        self.assertEqual(self.cli("lint",tool,"--metadata",json.dumps(bad))[0],1)

    def test_legacy_metadata_flag_and_pack_output_shape_unchanged(self):
        meta=adpkg._frontmatter(self.source/"SKILL.md")["package"]
        code, result, _=self.cli("pack",self.source,"-o",self.output,"--metadata",json.dumps(meta))
        self.assertEqual(code,0)
        self.assertEqual(set(result),{"files","id","manifest_sha256","package_sha256","signer","version"})
        self.assertEqual(self.cli("sign",self.output,"--key",self.key)[0],0)
        self.assertEqual(self.cli("verify",self.output,"--trust",self.public)[0],0)


if __name__ == "__main__":
    unittest.main()
