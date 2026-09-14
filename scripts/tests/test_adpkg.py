import base64
import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jsonschema import Draft202012Validator, RefResolver


SCRIPTS = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "packages"
SCHEMAS = SCRIPTS.parent / "schemas"
sys.path.insert(0, str(SCRIPTS))

import adpkg  # noqa: E402


def tree_bytes(root):
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and path.name != ".lock"
    }


class PackageCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agentdesk-adpkg-test-")
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        self.sources = self.workspace / "sources"
        shutil.copytree(FIXTURES, self.sources)
        self.private_key = Ed25519PrivateKey.generate()
        self.private_path = self.workspace / "publisher-private.pem"
        self.public_path = self.workspace / "publisher-public.pem"
        self.private_path.write_bytes(
            self.private_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        self.public_path.write_bytes(
            self.private_key.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        )
        self.registry_root = self.workspace / "disposable-agentdesk-root"
        self.package_counter = 0
        trust = self.registry_root / "trust" / "keys"
        trust.mkdir(parents=True)
        shutil.copyfile(self.public_path, trust / "publisher.pem")

    def package(self, fixture="skill-v1", name=None, *, separate_sign=False):
        destination = self.workspace / (name or f"{fixture}.adpkg")
        if separate_sign:
            adpkg.pack(self.sources / fixture, destination)
            adpkg.sign(destination, self.private_path)
        else:
            adpkg.pack(self.sources / fixture, destination, self.private_path)
        return destination

    def rewrite(self, path, mutate):
        entries = adpkg._read_zip_entries(path)
        mutate(entries)
        adpkg._write_zip(path, entries)

    def assert_package_error(self, phrase, callback):
        with self.assertRaises(adpkg.PackageError) as caught:
            callback()
        self.assertIn(phrase, str(caught.exception))


class SigningTests(PackageCase):
    def test_real_pack_sign_verify_and_schema(self):
        package = self.workspace / "separately-signed.adpkg"
        unsigned = adpkg.pack(self.sources / "skill-v1", package)
        self.assertIsNone(unsigned.signer)
        self.assert_package_error("missing MANIFEST.sig", lambda: adpkg.verify(package, [self.public_path]))
        signed = adpkg.sign(package, self.private_path)
        verified = adpkg.verify(package, [self.public_path])
        self.assertEqual(signed.signer, verified.signer)
        self.assertTrue(verified.signer.startswith("sha256:"))
        self.assertEqual(verified.manifest_bytes, adpkg.canonical_json(verified.manifest))
        self.assertEqual(
            verified.manifest["files"],
            sorted(verified.manifest["files"], key=lambda item: item["path"]),
        )

        schema = json.loads((SCHEMAS / "skill-package.schema.json").read_text())
        permissions_schema = json.loads((SCHEMAS / "tool-manifest.schema.json").read_text())
        resolver = RefResolver.from_schema(
            schema,
            store={"https://agentdesk.local/schemas/tool-manifest.schema.json": permissions_schema},
        )
        Draft202012Validator(schema, resolver=resolver).validate(verified.manifest)

    def test_pack_with_key_is_deterministic(self):
        first = self.package(name="first.adpkg")
        second = self.package(name="second.adpkg")
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(adpkg.verify(first, [self.public_path]).package_sha256, hashlib.sha256(second.read_bytes()).hexdigest())

    def test_explicit_metadata_packages_unchanged_legacy_source(self):
        source = self.sources / "legacy-auth0"
        metadata = {
            "format": 1,
            "id": "auth0.auth0",
            "version": "2.2.0",
            "publisher": "Auth0",
            "requires": {
                "python": "",
                "node": "",
                "os": ["darwin", "linux"],
                "bins": ["auth0"],
                "tools": [],
                "mcp": [],
            },
            "permissions": {
                "network": "none",
                "fs": ["workspace"],
                "env": [],
                "secrets": [],
                "approval": "always",
            },
        }
        self.assert_package_error(
            "requires a package object",
            lambda: adpkg.pack(source, self.workspace / "missing-metadata.adpkg"),
        )
        package = self.workspace / "legacy.adpkg"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                adpkg.main([
                    "pack", str(source), "-o", str(package), "--key", str(self.private_path),
                    "--metadata", json.dumps(metadata),
                ]),
                0,
            )
        verified = adpkg.verify(package, [self.public_path])
        self.assertEqual(verified.manifest["package"]["version"], "2.2.0")
        self.assertEqual(verified.manifest["package"]["requires"]["bins"], ["auth0"])
        self.assertEqual(verified.payload["SKILL.md"], (source / "SKILL.md").read_bytes())
        self.assert_package_error(
            "duplicate JSON key",
            lambda: adpkg._parse_metadata_argument('{"format":1,"format":1}'),
        )

    def test_full_manifest_and_tool_payload_contract_hooks(self):
        source = self.workspace / "tool-source"
        source.mkdir()

        def tool_text(top_level_network="none"):
            return f"""---
name: demo-tool
kind: script
config:
  command: "pwd"
permissions:
  network: {top_level_network}
  fs: [workspace]
  env: []
  secrets: []
  approval: always
package:
  format: 1
  id: example.demo-tool
  version: 1.0.0
  publisher: Example Publisher
  requires:
    python: ""
    node: ""
    os: []
    bins: []
    tools: []
    mcp: []
  permissions:
    network: none
    fs: [workspace]
    env: []
    secrets: []
    approval: always
---

# Demo tool
"""

        descriptor = source / "TOOL.md"
        descriptor.write_text(tool_text(), encoding="utf-8")
        package = self.workspace / "tool.adpkg"
        adpkg.pack(source, package, self.private_path)
        verified = adpkg.verify(package, [self.public_path])
        self.assertEqual(verified.manifest["package"]["kind"], "tool")

        descriptor.write_text(tool_text("[example.com]"), encoding="utf-8")
        self.assert_package_error(
            "permissions differ",
            lambda: adpkg.pack(source, self.workspace / "mismatched-tool.adpkg", self.private_path),
        )

        def make_signed_descriptor_mismatch(entries):
            entries["TOOL.md"] = entries["TOOL.md"].replace(b"name: demo-tool", b"name: other-tool")
            manifest = json.loads(entries[adpkg.MANIFEST_NAME])
            record = next(item for item in manifest["files"] if item["path"] == "TOOL.md")
            record["size"] = len(entries["TOOL.md"])
            record["sha256"] = hashlib.sha256(entries["TOOL.md"]).hexdigest()
            manifest_bytes = adpkg.canonical_json(manifest)
            entries[adpkg.MANIFEST_NAME] = manifest_bytes
            entries[adpkg.SIGNATURE_NAME] = adpkg.canonical_json(
                adpkg._signature_document(self.private_key, manifest_bytes)
            )

        self.rewrite(package, make_signed_descriptor_mismatch)
        self.assert_package_error(
            "slug differs",
            lambda: adpkg.verify(package, [self.public_path]),
        )

    def test_payload_tamper_is_refused(self):
        package = self.package()
        self.rewrite(package, lambda entries: entries.__setitem__("references.txt", b"changed"))
        self.assert_package_error("content size mismatch", lambda: adpkg.verify(package, [self.public_path]))

    def test_signature_tamper_is_refused(self):
        package = self.package()

        def mutate(entries):
            document = json.loads(entries[adpkg.SIGNATURE_NAME])
            signature = bytearray(base64.b64decode(document["signature"]))
            signature[0] ^= 0x01
            document["signature"] = base64.b64encode(signature).decode("ascii")
            entries[adpkg.SIGNATURE_NAME] = adpkg.canonical_json(document)

        self.rewrite(package, mutate)
        self.assert_package_error("signature mismatch", lambda: adpkg.verify(package, [self.public_path]))

    def test_manifest_tamper_and_noncanonical_manifest_are_refused(self):
        package = self.package(name="manifest-tamper.adpkg")

        def tamper(entries):
            manifest = json.loads(entries[adpkg.MANIFEST_NAME])
            manifest["package"]["publisher"] = "attacker"
            entries[adpkg.MANIFEST_NAME] = adpkg.canonical_json(manifest)

        self.rewrite(package, tamper)
        self.assert_package_error("signature mismatch", lambda: adpkg.verify(package, [self.public_path]))

        package = self.package(name="manifest-noncanonical.adpkg")

        def make_noncanonical(entries):
            manifest = json.loads(entries[adpkg.MANIFEST_NAME])
            entries[adpkg.MANIFEST_NAME] = json.dumps(manifest, indent=2).encode("utf-8")

        self.rewrite(package, make_noncanonical)
        self.assert_package_error("not canonical", lambda: adpkg.verify(package, [self.public_path]))

    def test_untrusted_key_and_embedded_key_are_not_trusted(self):
        package = self.package()
        other = Ed25519PrivateKey.generate().public_key()
        other_path = self.workspace / "other.pem"
        other_path.write_bytes(
            other.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        )
        self.assert_package_error("untrusted signer", lambda: adpkg.verify(package, [other_path]))

        # A package cannot make itself trusted by adding a key: the file is extra
        # and trust selection still comes only from the caller.
        with zipfile.ZipFile(package, "a") as archive:
            archive.writestr("publisher.pem", self.public_path.read_bytes())
        self.assert_package_error("extra/unmanifested", lambda: adpkg.verify(package, [other_path]))

    def test_duplicate_extra_traversal_symlink_and_bad_crc_style_zip_are_refused(self):
        duplicate = self.package(name="duplicate.adpkg")
        with zipfile.ZipFile(duplicate, "a") as archive:
            archive.writestr("references.txt", b"duplicate")
        self.assert_package_error("duplicate ZIP entry", lambda: adpkg.verify(duplicate, [self.public_path]))

        extra = self.package(name="extra.adpkg")
        with zipfile.ZipFile(extra, "a") as archive:
            archive.writestr("EXTRA.txt", b"extra")
        self.assert_package_error("extra/unmanifested", lambda: adpkg.verify(extra, [self.public_path]))

        traversal = self.package(name="traversal.adpkg")
        with zipfile.ZipFile(traversal, "a") as archive:
            archive.writestr("../escape", b"escape")
        self.assert_package_error("unsafe ZIP path", lambda: adpkg.verify(traversal, [self.public_path]))

        symlink = self.package(name="symlink.adpkg")
        with zipfile.ZipFile(symlink, "a") as archive:
            info = zipfile.ZipInfo("link")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, "references.txt")
        self.assert_package_error("symlink ZIP entry", lambda: adpkg.verify(symlink, [self.public_path]))

        broken = self.workspace / "broken.adpkg"
        broken.write_bytes(b"not a zip")
        self.assert_package_error("cannot read package ZIP", lambda: adpkg.verify(broken, [self.public_path]))

    def test_source_symlink_reserved_file_and_duplicate_yaml_keys_are_refused(self):
        source = self.sources / "skill-v1"
        (source / "linked").symlink_to(source / "references.txt")
        self.assert_package_error("source symlink", lambda: adpkg.pack(source, self.workspace / "bad.adpkg"))
        (source / "linked").unlink()
        (source / adpkg.MANIFEST_NAME).write_text("reserved")
        self.assert_package_error("reserved package path", lambda: adpkg.pack(source, self.workspace / "bad.adpkg"))
        (source / adpkg.MANIFEST_NAME).unlink()
        skill = source / "SKILL.md"
        skill.write_text(skill.read_text().replace("  id: example.demo-skill\n", "  id: example.demo-skill\n  id: example.second\n"))
        self.assert_package_error("duplicate YAML key", lambda: adpkg.pack(source, self.workspace / "bad.adpkg"))

    def test_non_string_yaml_mapping_key_is_a_safe_package_error(self):
        source = self.sources / "skill-v1"
        skill = source / "SKILL.md"
        skill.write_text(skill.read_text().replace("name: demo-skill\n", "? [bad, key]\n: value\nname: demo-skill\n"))
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(
                adpkg.main(["pack", str(source), "-o", str(self.workspace / "bad.adpkg")]),
                1,
            )
        self.assertIn("YAML mapping keys must be strings", error.getvalue())
        self.assertNotIn("Traceback", error.getvalue())

    def test_schema_rejects_numeric_prerelease_leading_zero(self):
        package = self.package()
        manifest = adpkg.verify(package, [self.public_path]).manifest
        manifest["package"]["version"] = "1.0.0-01"
        schema = json.loads((SCHEMAS / "skill-package.schema.json").read_text())
        permissions_schema = json.loads((SCHEMAS / "tool-manifest.schema.json").read_text())
        resolver = RefResolver.from_schema(
            schema,
            store={"https://agentdesk.local/schemas/tool-manifest.schema.json": permissions_schema},
        )
        with self.assertRaisesRegex(Exception, "does not match"):
            Draft202012Validator(schema, resolver=resolver).validate(manifest)
        self.assert_package_error(
            "leading zero",
            lambda: adpkg._validate_manifest(manifest),
        )

    def test_sign_refuses_already_signed_package_and_output_replacement(self):
        signed = self.package()
        self.assert_package_error("already signed", lambda: adpkg.sign(signed, self.private_path))
        unsigned = self.workspace / "unsigned.adpkg"
        adpkg.pack(self.sources / "skill-v1", unsigned)
        occupied = self.workspace / "occupied.adpkg"
        occupied.write_bytes(b"keep")
        self.assert_package_error("output already exists", lambda: adpkg.sign(unsigned, self.private_path, occupied))
        self.assertEqual(occupied.read_bytes(), b"keep")

    def test_pack_does_not_overwrite_output_created_during_write(self):
        output = self.workspace / "raced.adpkg"
        real_write_zip = adpkg._write_zip

        def create_competing_output(path, entries):
            real_write_zip(path, entries)
            output.write_bytes(b"created concurrently")

        with mock.patch.object(adpkg, "_write_zip", side_effect=create_competing_output):
            self.assert_package_error(
                "output already exists",
                lambda: adpkg.pack(self.sources / "skill-v1", output),
            )
        self.assertEqual(output.read_bytes(), b"created concurrently")


class RegistryTests(PackageCase):
    def test_restore_failure_retains_backups_and_blocks_later_writes(self):
        for operation in ("update", "rollback"):
            with self.subTest(operation=operation):
                root = self.workspace / ("recovery-" + operation)
                v1 = self.package("skill-v1", operation + "-v1.adpkg")
                v2 = self.package("skill-v2", operation + "-v2.adpkg")
                def install(path, mode):
                    return adpkg.install_or_update(mode, path, root, [self.public_path], None, [], [])
                install(v1, "install")
                if operation == "rollback":
                    install(v2, "update")
                registry = root / "registry"
                previous_index = (registry / "index.json").read_bytes()
                replace = adpkg._atomic_replace
                def fail_activation_and_restore(source, destination):
                    if source.name == "next-index.json" and source.parent.name.startswith(".txn-"):
                        raise OSError("simulated activation failure")
                    if source.name.startswith("backup-"):
                        raise OSError("simulated backup restoration failure")
                    return replace(source, destination)
                with mock.patch.object(adpkg, "_atomic_replace", side_effect=fail_activation_and_restore):
                    with self.assertRaises(adpkg.RegistryRecoveryError):
                        if operation == "update":
                            install(v2, "update")
                        else:
                            adpkg.rollback("example.demo-skill", root, [self.public_path], [], [])
                transactions = list(registry.glob(".txn-*"))
                self.assertEqual(len(transactions), 1)
                plan = json.loads((transactions[0] / "recovery.json").read_text())
                backup = next(item["backup"] for item in plan["replacements"] if item["destination"] == "index.json")
                self.assertEqual((transactions[0] / backup).read_bytes(), previous_index)
                with self.assertRaisesRegex(adpkg.PackageError, "incomplete registry transaction"):
                    install(v2, "update")
                with self.assertRaisesRegex(adpkg.PackageError, "incomplete registry transaction"):
                    adpkg.list_registry(root)
                self.assertEqual((transactions[0] / backup).read_bytes(), previous_index)

    def test_malformed_history_fails_without_a_traceback(self):
        self.install(self.package())
        index_path = self.registry_root / "registry/index.json"
        index = json.loads(index_path.read_text())
        index["packages"]["example.demo-skill"]["history"] = [{}]
        index_path.write_text(json.dumps(index))
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            status = adpkg.main(["list", "--root", str(self.registry_root)])
        self.assertEqual(status, 1)
        self.assertNotIn("Traceback", errors.getvalue())

    def install(self, package, mode="install", **kwargs):
        return adpkg.install_or_update(
            mode,
            package,
            self.registry_root,
            kwargs.get("trust", []),
            kwargs.get("source"),
            kwargs.get("available_tools", []),
            kwargs.get("available_mcp", []),
        )

    def test_install_update_rollback_restores_v1_hash(self):
        v1 = self.package("skill-v1", "v1.adpkg")
        v2 = self.package("skill-v2", "v2.adpkg")
        v1_verified = adpkg.verify(v1, [self.public_path])
        v1_skill_hash = next(
            item["sha256"] for item in v1_verified.manifest["files"] if item["path"] == "SKILL.md"
        )

        installed = self.install(v1, source="fixture:v1")
        self.assertEqual(installed["version"], "1.0.0")
        updated = self.install(v2, mode="update", source="fixture:v2")
        self.assertEqual(updated["version"], "2.0.0")
        rolled_back = adpkg.rollback("example.demo-skill", self.registry_root, [], [], [])
        self.assertEqual(rolled_back["version"], "1.0.0")

        active = json.loads(
            (self.registry_root / "registry/active/example.demo-skill.json").read_text()
        )
        self.assertEqual(active["version"], "1.0.0")
        restored = self.registry_root / "registry/packages/example.demo-skill/1.0.0/payload/SKILL.md"
        self.assertEqual(hashlib.sha256(restored.read_bytes()).hexdigest(), v1_skill_hash)

        lock = json.loads((self.registry_root / "registry/skills-lock.json").read_text())
        self.assertEqual(lock["packages"][0]["version"], "1.0.0")
        self.assertEqual(lock["packages"][0]["signer"], v1_verified.signer)
        listing = adpkg.list_registry(self.registry_root)
        self.assertEqual(listing["packages"][0]["available_versions"], ["1.0.0", "2.0.0"])
        self.assertEqual(listing["packages"][0]["history"], [])

    def test_version_replacement_downgrade_and_wrong_command_are_refused(self):
        v1 = self.package("skill-v1", "v1.adpkg")
        v2 = self.package("skill-v2", "v2.adpkg")
        older_source = self.sources / "skill-v1.5"
        shutil.copytree(self.sources / "skill-v1", older_source)
        skill = older_source / "SKILL.md"
        skill.write_text(skill.read_text().replace("version: 1.0.0", "version: 1.5.0"))
        older = self.package("skill-v1.5", "v1.5.adpkg")
        self.install(v1)
        self.assert_package_error("already installed", lambda: self.install(v2))
        self.install(v2, mode="update")
        before = tree_bytes(self.registry_root / "registry")
        self.assert_package_error("immutable release already exists", lambda: self.install(v2, mode="update"))
        self.assert_package_error("must be newer", lambda: self.install(older, mode="update"))
        self.assertEqual(tree_bytes(self.registry_root / "registry"), before)

        other_root = self.workspace / "other-root"
        trust = other_root / "trust/keys"
        trust.mkdir(parents=True)
        shutil.copyfile(self.public_path, trust / "publisher.pem")
        self.assert_package_error(
            "not installed",
            lambda: adpkg.install_or_update("update", v1, other_root, [], None, [], []),
        )

    def test_incompatible_requirements_fail_before_registry_change(self):
        v1 = self.package("skill-v1", "v1.adpkg")
        incompatible = self.package("incompatible", "incompatible.adpkg")
        self.install(v1)
        before = tree_bytes(self.registry_root / "registry")
        self.assert_package_error("incompatible package requirements", lambda: self.install(incompatible))
        self.assertEqual(tree_bytes(self.registry_root / "registry"), before)

    def test_empty_source_metadata_fails_before_registry_change(self):
        package = self.package("skill-v1", "source-check.adpkg")
        self.assert_package_error("non-empty", lambda: self.install(package, source=""))
        self.assertFalse((self.registry_root / "registry").exists())

    def test_tampered_stored_rollback_release_preserves_v2(self):
        v1 = self.package("skill-v1", "v1.adpkg")
        v2 = self.package("skill-v2", "v2.adpkg")
        self.install(v1)
        self.install(v2, mode="update")
        stored = self.registry_root / "registry/packages/example.demo-skill/1.0.0/package.adpkg"
        data = bytearray(stored.read_bytes())
        data[-1] ^= 1
        stored.write_bytes(data)
        before = tree_bytes(self.registry_root / "registry")
        with self.assertRaises(adpkg.PackageError):
            adpkg.rollback("example.demo-skill", self.registry_root, [], [], [])
        self.assertEqual(tree_bytes(self.registry_root / "registry"), before)
        active = json.loads((self.registry_root / "registry/active/example.demo-skill.json").read_text())
        self.assertEqual(active["version"], "2.0.0")

    def test_tampered_stored_payload_rollback_preserves_v2(self):
        v1 = self.package("skill-v1", "v1.adpkg")
        v2 = self.package("skill-v2", "v2.adpkg")
        self.install(v1)
        self.install(v2, mode="update")
        stored = self.registry_root / "registry/packages/example.demo-skill/1.0.0/payload/SKILL.md"
        stored.write_text("tampered\n")
        before = tree_bytes(self.registry_root / "registry")
        self.assert_package_error(
            "payload mismatch",
            lambda: adpkg.rollback("example.demo-skill", self.registry_root, [], [], []),
        )
        self.assertEqual(tree_bytes(self.registry_root / "registry"), before)
        active = json.loads((self.registry_root / "registry/active/example.demo-skill.json").read_text())
        self.assertEqual(active["version"], "2.0.0")

    def test_install_mid_commit_failure_leaves_no_committed_release(self):
        v1 = self.package("skill-v1", "v1.adpkg")
        real_replace = adpkg._atomic_replace
        calls = 0

        def fail_second(source, destination):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated index commit failure")
            return real_replace(source, destination)

        with mock.patch.object(adpkg, "_atomic_replace", side_effect=fail_second):
            self.assert_package_error("rolled back", lambda: self.install(v1))
        registry = self.registry_root / "registry"
        self.assertEqual(adpkg._read_index(registry), adpkg._empty_index())
        self.assertFalse((registry / "packages/example.demo-skill/1.0.0").exists())
        self.assertEqual(list(registry.glob(".txn-*")), [])

    def test_install_post_replace_failure_removes_committed_release(self):
        v1 = self.package("skill-v1", "v1.adpkg")
        real_replace = adpkg._atomic_replace
        calls = 0

        def fail_after_first_replace(source, destination):
            nonlocal calls
            calls += 1
            result = real_replace(source, destination)
            if calls == 1:
                raise OSError("simulated interruption after release activation")
            return result

        with mock.patch.object(adpkg, "_atomic_replace", side_effect=fail_after_first_replace):
            self.assert_package_error("rolled back", lambda: self.install(v1))
        registry = self.registry_root / "registry"
        self.assertEqual(adpkg._read_index(registry), adpkg._empty_index())
        self.assertFalse((registry / "packages/example.demo-skill/1.0.0").exists())
        self.assertEqual(list(registry.glob(".txn-*")), [])

    def test_update_mid_commit_failure_restores_exact_committed_files(self):
        v1 = self.package("skill-v1", "v1.adpkg")
        v2 = self.package("skill-v2", "v2.adpkg")
        self.install(v1)
        before = tree_bytes(self.registry_root / "registry")
        real_replace = adpkg._atomic_replace
        calls = 0

        def fail_third(source, destination):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("simulated index activation failure")
            return real_replace(source, destination)

        with mock.patch.object(adpkg, "_atomic_replace", side_effect=fail_third):
            self.assert_package_error("rolled back", lambda: self.install(v2, mode="update"))
        self.assertEqual(tree_bytes(self.registry_root / "registry"), before)
        self.assertEqual(list((self.registry_root / "registry").glob(".txn-*")), [])

    def test_rollback_mid_commit_failure_restores_exact_v2_state(self):
        v1 = self.package("skill-v1", "v1.adpkg")
        v2 = self.package("skill-v2", "v2.adpkg")
        self.install(v1)
        self.install(v2, mode="update")
        before = tree_bytes(self.registry_root / "registry")
        real_replace = adpkg._atomic_replace
        calls = 0

        def fail_third(source, destination):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("simulated pointer commit failure")
            return real_replace(source, destination)

        with mock.patch.object(adpkg, "_atomic_replace", side_effect=fail_third):
            self.assert_package_error(
                "rolled back",
                lambda: adpkg.rollback("example.demo-skill", self.registry_root, [], [], []),
            )
        self.assertEqual(tree_bytes(self.registry_root / "registry"), before)

    def test_explicit_trust_overrides_registry_trust_path(self):
        package = self.package()
        (self.registry_root / "trust/keys/publisher.pem").unlink()
        self.assert_package_error("empty", lambda: self.install(package))
        result = self.install(package, trust=[self.public_path])
        self.assertEqual(result["version"], "1.0.0")


class RequirementTests(PackageCase):
    def metadata(self):
        self.package_counter += 1
        package = self.package(name=f"requirements-{self.package_counter}.adpkg")
        return adpkg.verify(package, [self.public_path]).manifest["package"]

    def check_error(self, requirements, phrase, **kwargs):
        package = self.metadata()
        package["requires"] = adpkg._validate_requirements(requirements)
        self.assert_package_error(
            phrase,
            lambda: adpkg.check_requirements(
                package,
                kwargs.get("tools", []),
                kwargs.get("mcp", []),
            ),
        )

    def test_python_os_bin_tool_and_mcp_requirements(self):
        self.check_error({"python": ">=99"}, "Python")
        other_os = "windows" if adpkg._current_os() != "windows" else "darwin"
        self.check_error({"os": [other_os]}, "operating system")
        self.check_error({"bins": ["agentdesk-definitely-missing-fixture-bin"]}, "missing executables")
        self.check_error({"tools": ["needed-tool"]}, "missing GrokPot tools")
        self.check_error({"mcp": ["needed-mcp"]}, "missing MCP servers")

        package = self.metadata()
        package["requires"] = adpkg._validate_requirements({"tools": ["needed-tool"], "mcp": ["needed-mcp"]})
        adpkg.check_requirements(package, ["needed-tool"], ["needed-mcp"])

    def test_node_requirement_success_failure_and_unavailable(self):
        package = self.metadata()
        package["requires"] = adpkg._validate_requirements({"node": ">=20"})
        with mock.patch.object(
            adpkg.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout="v22.1.0"),
        ):
            adpkg.check_requirements(package)
        with mock.patch.object(
            adpkg.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout="v18.0.0"),
        ):
            self.assert_package_error("Node 18.0.0", lambda: adpkg.check_requirements(package))
        with mock.patch.object(adpkg.subprocess, "run", side_effect=OSError("missing")):
            self.assert_package_error("Node is unavailable", lambda: adpkg.check_requirements(package))

    def test_permissions_are_an_object_and_unknown_capabilities_fail(self):
        valid = {
            "network": "none",
            "fs": ["workspace"],
            "env": [],
            "secrets": [],
            "approval": "never",
        }
        self.assertEqual(adpkg._validate_permissions(valid)["network"], "none")
        for invalid in (
            [],
            dict(valid, shell=True),
            dict(valid, network=[]),
            dict(valid, network=["api..example.com"]),
            dict(valid, fs=["rw:/etc"]),
            dict(valid, fs=["ro:/tmp/../etc"]),
            dict(valid, secrets=["TOKEN"]),
        ):
            with self.assertRaises(adpkg.PackageError):
                adpkg._validate_permissions(invalid)


class RootAndCliTests(PackageCase):
    def test_cli_pack_sign_install_update_rollback_and_list(self):
        def run(*argv):
            output = io.StringIO()
            error = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                result = adpkg.main(list(argv))
            self.assertEqual(result, 0, error.getvalue())
            return json.loads(output.getvalue())

        v1 = self.workspace / "cli-v1.adpkg"
        v2 = self.workspace / "cli-v2.adpkg"
        run("pack", str(self.sources / "skill-v1"), "-o", str(v1))
        run("sign", str(v1), "--key", str(self.private_path))
        verified_v1 = run("verify", str(v1), "--trust", str(self.public_path))
        run("pack", str(self.sources / "skill-v2"), "-o", str(v2), "--key", str(self.private_path))
        run("install", str(v1), "--root", str(self.registry_root), "--source", "fixture:cli-v1")
        run("update", str(v2), "--root", str(self.registry_root), "--source", "fixture:cli-v2")
        rolled_back = run("rollback", "example.demo-skill", "--root", str(self.registry_root))
        listing = run("list", "--root", str(self.registry_root))

        self.assertEqual(rolled_back["version"], "1.0.0")
        self.assertEqual(listing["packages"][0]["version"], "1.0.0")
        restored = self.registry_root / "registry/packages/example.demo-skill/1.0.0/payload/SKILL.md"
        expected = next(
            item["sha256"]
            for item in adpkg.verify(v1, [self.public_path]).manifest["files"]
            if item["path"] == "SKILL.md"
        )
        self.assertEqual(hashlib.sha256(restored.read_bytes()).hexdigest(), expected)
        self.assertEqual(verified_v1["package_sha256"], hashlib.sha256(v1.read_bytes()).hexdigest())

    def test_live_root_and_symlink_equivalent_are_refused(self):
        fake_home = self.workspace / "home"
        live = fake_home / ".agentdesk"
        live.mkdir(parents=True)
        alias = self.workspace / "live-alias"
        alias.symlink_to(live, target_is_directory=True)
        configured = self.workspace / "configured-live"
        configured.mkdir()
        with mock.patch.object(adpkg.Path, "home", return_value=fake_home), mock.patch.dict(
            os.environ, {"AGENTDESK_DATA_DIR": str(configured)}
        ):
            self.assert_package_error("live GrokPot", lambda: adpkg.validate_registry_root(live / "."))
            self.assert_package_error("live GrokPot", lambda: adpkg.validate_registry_root(alias))
            self.assert_package_error("live GrokPot", lambda: adpkg.validate_registry_root(live / "registry"))
            self.assert_package_error("live GrokPot", lambda: adpkg.validate_registry_root(configured))

            escaped_root = self.workspace / "escaped-root"
            escaped_root.mkdir()
            (escaped_root / "registry").symlink_to(live, target_is_directory=True)
            self.assert_package_error("must not be a symlink", lambda: adpkg.list_registry(escaped_root))

    def test_every_registry_cli_requires_root(self):
        for argv in (["install", "x"], ["update", "x"], ["rollback", "example.demo"], ["list"]):
            with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
                adpkg.build_parser().parse_args(argv)
            self.assertEqual(caught.exception.code, 2)

    def test_verify_requires_explicit_trust_and_cli_round_trip(self):
        package = self.package(separate_sign=True)
        with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
            adpkg.build_parser().parse_args(["verify", str(package)])
        self.assertEqual(caught.exception.code, 2)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(adpkg.main(["verify", str(package), "--trust", str(self.public_path)]), 0)
        self.assertIn('"version": "1.0.0"', output.getvalue())

    def test_cli_error_does_not_print_traceback(self):
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(
                adpkg.main(["list", "--root", str(Path.home() / ".agentdesk")]),
                1,
            )
        self.assertIn("refusing actual live", error.getvalue())
        self.assertNotIn("Traceback", error.getvalue())


if __name__ == "__main__":
    unittest.main()
