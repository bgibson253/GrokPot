#!/usr/bin/env python3
"""Build, sign, verify, and manage GrokPot format-1 packages.

Registry commands deliberately require an explicit root.  This module never
discovers or opens the live GrokPot data directory.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import copy
import datetime as dt
import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cmp_to_key
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
import package_contract
from tool_lint import permission_errors

try:
    import fcntl
except ImportError:  # pragma: no cover - GrokPot currently targets macOS
    fcntl = None


FORMAT = 1
MANIFEST_NAME = "MANIFEST.json"
SIGNATURE_NAME = "MANIFEST.sig"
INDEX_NAME = "index.json"
LOCK_NAME = "skills-lock.json"
MAX_FILE_COUNT = 10_000
MAX_FILE_SIZE = 64 * 1024 * 1024
MAX_TOTAL_SIZE = 256 * 1024 * 1024
MAX_ARCHIVE_SIZE = 256 * 1024 * 1024
MAX_MANIFEST_SIZE = 1024 * 1024
MAX_SIGNATURE_SIZE = 16 * 1024
ID_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DOMAIN_RE = re.compile(r"^(\*\.)?[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")
ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
SECRET_RE = re.compile(r"^[a-z][a-z0-9_]*_api_key$")
BIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


class PackageError(Exception):
    """A safe, user-facing package or registry error."""


class RegistryRecoveryError(PackageError):
    """Keep the transaction directory when restoring previous state failed."""


class UniqueKeyLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(loader: UniqueKeyLoader, node: yaml.nodes.MappingNode, deep: bool = False) -> dict:
    result: dict = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise PackageError("YAML mapping keys must be strings")
        if key in result:
            raise PackageError(f"duplicate YAML key: {key}")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


def _json_no_duplicates(pairs: Sequence[Tuple[str, Any]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise PackageError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _parse_json(raw: bytes, label: str) -> Any:
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageError(f"invalid {label}: {exc}") from exc


def canonical_json(value: Any) -> bytes:
    try:
        text = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise PackageError(f"value cannot be encoded canonically: {exc}") from exc
    return (text + "\n").encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_archive_name(name: str) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise PackageError("ZIP contains an empty or NUL path")
    if name != unicodedata.normalize("NFC", name):
        raise PackageError(f"ZIP path is not NFC-normalized: {name!r}")
    if "\\" in name or name.startswith("/") or name.endswith("/"):
        raise PackageError(f"unsafe ZIP path: {name!r}")
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise PackageError(f"unsafe ZIP path: {name!r}")
    if path.as_posix() != name:
        raise PackageError(f"non-canonical ZIP path: {name!r}")
    return name


def _validate_zip_info(info: zipfile.ZipInfo) -> None:
    _safe_archive_name(info.filename)
    if info.flag_bits & 0x1:
        raise PackageError(f"encrypted ZIP entry is not supported: {info.filename}")
    mode = (info.external_attr >> 16) & 0xFFFF
    kind = stat.S_IFMT(mode)
    if kind == stat.S_IFLNK:
        raise PackageError(f"symlink ZIP entry is forbidden: {info.filename}")
    if kind not in (0, stat.S_IFREG):
        raise PackageError(f"non-regular ZIP entry is forbidden: {info.filename}")
    if info.file_size > MAX_FILE_SIZE:
        raise PackageError(f"ZIP entry exceeds {MAX_FILE_SIZE} bytes: {info.filename}")


def _read_package_bytes(path: Path) -> bytes:
    try:
        size = path.stat().st_size
        if size > MAX_ARCHIVE_SIZE:
            raise PackageError(f"package ZIP exceeds {MAX_ARCHIVE_SIZE} bytes")
        raw = path.read_bytes()
    except OSError as exc:
        raise PackageError(f"cannot read package ZIP: {exc}") from exc
    if len(raw) != size:
        raise PackageError("package ZIP changed while it was being read")
    return raw


def _read_zip_bytes(raw: bytes) -> Dict[str, bytes]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_FILE_COUNT + 2:
                raise PackageError("ZIP contains too many entries")
            seen: Set[str] = set()
            total = 0
            for info in infos:
                _validate_zip_info(info)
                if info.filename in seen:
                    raise PackageError(f"duplicate ZIP entry: {info.filename}")
                seen.add(info.filename)
                total += info.file_size
                if total > MAX_TOTAL_SIZE:
                    raise PackageError("ZIP expanded size exceeds the package limit")
            entries: Dict[str, bytes] = {}
            for info in infos:
                try:
                    entries[info.filename] = archive.read(info)
                except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                    raise PackageError(f"cannot read ZIP entry {info.filename}: {exc}") from exc
            return entries
    except (OSError, zipfile.BadZipFile) as exc:
        raise PackageError(f"cannot read package ZIP: {exc}") from exc


def _read_zip_entries(path: Path) -> Dict[str, bytes]:
    return _read_zip_bytes(_read_package_bytes(path))


def _validate_string_list(value: Any, label: str, pattern: re.Pattern, *, lower: bool = False) -> List[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise PackageError(f"{label} must be an array of strings")
    if len(set(value)) != len(value):
        raise PackageError(f"{label} must not contain duplicates")
    result = sorted(value)
    for item in result:
        if (lower and item != item.lower()) or not pattern.fullmatch(item):
            raise PackageError(f"invalid {label} value: {item!r}")
    return result


def _validate_requirements(value: Any) -> dict:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise PackageError("package.requires must be an object")
    allowed = {"python", "node", "os", "bins", "tools", "mcp"}
    unknown = set(value) - allowed
    if unknown:
        raise PackageError(f"unknown package.requires keys: {', '.join(sorted(unknown))}")
    python_spec = value.get("python", "")
    node_spec = value.get("node", "")
    for label, spec in (("python", python_spec), ("node", node_spec)):
        if not isinstance(spec, str):
            raise PackageError(f"package.requires.{label} must be a string")
        if spec:
            try:
                SpecifierSet(spec)
            except InvalidSpecifier as exc:
                raise PackageError(f"invalid {label} version requirement: {spec!r}") from exc
    os_values = _validate_string_list(value.get("os", []), "package.requires.os", re.compile(r"^(darwin|linux|windows)$"), lower=True)
    bins = _validate_string_list(value.get("bins", []), "package.requires.bins", BIN_RE)
    tools = _validate_string_list(value.get("tools", []), "package.requires.tools", SLUG_RE, lower=True)
    mcp = _validate_string_list(value.get("mcp", []), "package.requires.mcp", SLUG_RE, lower=True)
    return {"bins": bins, "mcp": mcp, "node": node_spec, "os": os_values, "python": python_spec, "tools": tools}


def _validate_permissions(value: Any) -> dict:
    if not isinstance(value, dict):
        raise PackageError("package.permissions must be an object")
    shared_errors = permission_errors(value)
    if shared_errors:
        raise PackageError("invalid package.permissions: " + "; ".join(shared_errors))
    required = {"network", "fs", "env", "secrets", "approval"}
    if set(value) != required:
        missing = required - set(value)
        extra = set(value) - required
        detail = []
        if missing:
            detail.append("missing " + ", ".join(sorted(missing)))
        if extra:
            detail.append("unknown " + ", ".join(sorted(extra)))
        raise PackageError("invalid package.permissions keys: " + "; ".join(detail))
    network = value["network"]
    if network == "none":
        normalized_network: Any = "none"
    else:
        normalized_network = _validate_string_list(network, "package.permissions.network", DOMAIN_RE, lower=True)
        if not normalized_network:
            raise PackageError("package.permissions.network must be 'none' or a non-empty domain array")
    fs_values = value["fs"]
    if not isinstance(fs_values, list) or any(not isinstance(item, str) for item in fs_values):
        raise PackageError("package.permissions.fs must be an array of strings")
    if len(set(fs_values)) != len(fs_values):
        raise PackageError("package.permissions.fs must not contain duplicates")
    for item in fs_values:
        if item != "workspace" and not (item.startswith("ro:/") and len(item) > 4 and not any(ord(ch) < 32 for ch in item)):
            raise PackageError(f"invalid package.permissions.fs value: {item!r}")
    env = _validate_string_list(value["env"], "package.permissions.env", ENV_RE)
    secrets = _validate_string_list(value["secrets"], "package.permissions.secrets", SECRET_RE, lower=True)
    approval = value["approval"]
    if approval not in ("always", "first", "never"):
        raise PackageError("package.permissions.approval must be always, first, or never")
    return {"approval": approval, "env": env, "fs": sorted(fs_values), "network": normalized_network, "secrets": secrets}


def _validate_semver(value: Any) -> str:
    if not isinstance(value, str) or not SEMVER_RE.fullmatch(value):
        raise PackageError(f"package.version is not strict SemVer: {value!r}")
    match = SEMVER_RE.fullmatch(value)
    assert match is not None
    prerelease = match.group(4)
    if prerelease:
        for identifier in prerelease.split("."):
            if identifier.isdigit() and len(identifier) > 1 and identifier.startswith("0"):
                raise PackageError(f"numeric SemVer prerelease identifier has a leading zero: {identifier}")
    return value


def _validate_package_metadata(value: Any) -> dict:
    if not isinstance(value, dict):
        raise PackageError("manifest package must be an object")
    required = {"id", "version", "kind", "slug", "publisher", "requires", "permissions"}
    if set(value) != required:
        raise PackageError("manifest package keys must be exactly: " + ", ".join(sorted(required)))
    package_id = value["id"]
    slug = value["slug"]
    publisher = value["publisher"]
    kind = value["kind"]
    if not isinstance(package_id, str) or not ID_RE.fullmatch(package_id) or len(package_id) > 128:
        raise PackageError(f"invalid package.id: {package_id!r}")
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
        raise PackageError(f"invalid package slug: {slug!r}")
    if kind not in ("skill", "tool"):
        raise PackageError("package.kind must be skill or tool")
    if not isinstance(publisher, str) or not publisher.strip() or len(publisher) > 200:
        raise PackageError("package.publisher must be a non-empty string of at most 200 characters")
    return {
        "id": package_id,
        "kind": kind,
        "permissions": _validate_permissions(value["permissions"]),
        "publisher": publisher,
        "requires": _validate_requirements(value["requires"]),
        "slug": slug,
        "version": _validate_semver(value["version"]),
    }


def _validate_manifest(value: Any) -> dict:
    if not isinstance(value, dict) or set(value) != {"files", "format", "package"}:
        raise PackageError("MANIFEST.json must contain exactly format, package, and files")
    if value["format"] != FORMAT or isinstance(value["format"], bool):
        raise PackageError(f"unsupported package format: {value['format']!r}")
    package = _validate_package_metadata(value["package"])
    files = value["files"]
    if not isinstance(files, list) or not files or len(files) > MAX_FILE_COUNT:
        raise PackageError("manifest files must be a non-empty bounded array")
    normalized_files = []
    seen = set()
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256", "size"}:
            raise PackageError("every manifest file must contain exactly path, sha256, and size")
        path = _safe_archive_name(entry["path"])
        if path in (MANIFEST_NAME, SIGNATURE_NAME):
            raise PackageError(f"reserved path cannot be a payload file: {path}")
        if path in seen:
            raise PackageError(f"duplicate manifest file: {path}")
        seen.add(path)
        digest = entry["sha256"]
        size = entry["size"]
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            raise PackageError(f"invalid SHA-256 for {path}")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0 or size > MAX_FILE_SIZE:
            raise PackageError(f"invalid size for {path}")
        normalized_files.append({"path": path, "sha256": digest, "size": size})
    if normalized_files != sorted(normalized_files, key=lambda item: item["path"]):
        raise PackageError("manifest files must be sorted by path")
    return {"files": normalized_files, "format": FORMAT, "package": package}


def _frontmatter(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PackageError(f"cannot read UTF-8 metadata from {path.name}: {exc}") from exc
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise PackageError(f"{path.name} must begin with YAML front matter")
    try:
        end = lines[1:].index("---") + 1
    except ValueError as exc:
        raise PackageError(f"{path.name} has unterminated YAML front matter") from exc
    try:
        value = yaml.load("\n".join(lines[1:end]), Loader=UniqueKeyLoader)
    except PackageError:
        raise
    except yaml.YAMLError as exc:
        raise PackageError(f"invalid YAML front matter in {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise PackageError(f"{path.name} front matter must be an object")
    return value


def _metadata_from_source(source: Path, metadata_override: Optional[dict] = None) -> dict:
    skill = source / "SKILL.md"
    tool = source / "TOOL.md"
    if skill.is_file() == tool.is_file():
        raise PackageError("package source must contain exactly one root SKILL.md or TOOL.md")
    descriptor = skill if skill.is_file() else tool
    kind = "skill" if descriptor == skill else "tool"
    meta = _frontmatter(descriptor)
    package = metadata_override if metadata_override is not None else meta.get("package")
    if not isinstance(package, dict):
        raise PackageError(
            f"{descriptor.name} front matter requires a package object, or pack requires --metadata JSON"
        )
    if set(package) != {"format", "id", "version", "publisher", "requires", "permissions"}:
        raise PackageError(
            "front-matter package keys must be exactly format, id, version, publisher, requires, permissions"
        )
    if package["format"] != FORMAT or isinstance(package["format"], bool):
        raise PackageError(f"unsupported source package format: {package['format']!r}")
    combined = {
        "id": package["id"],
        "version": package["version"],
        "kind": kind,
        "slug": meta.get("name"),
        "publisher": package["publisher"],
        "requires": package["requires"],
        "permissions": package["permissions"],
    }
    return _validate_package_metadata(combined)


def _parse_metadata_argument(raw: str) -> dict:
    try:
        value = _parse_json(raw.encode("utf-8"), "--metadata JSON")
    except UnicodeEncodeError as exc:
        raise PackageError(f"invalid --metadata JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise PackageError("--metadata JSON must be an object")
    return value


def _source_payload(source: Path, output: Optional[Path]) -> Dict[str, bytes]:
    try:
        source_real = source.resolve(strict=True)
    except OSError as exc:
        raise PackageError(f"package source does not exist: {source}") from exc
    if not source_real.is_dir():
        raise PackageError(f"package source is not a directory: {source}")
    if output is not None:
        output_real = output.resolve(strict=False)
        try:
            output_real.relative_to(source_real)
        except ValueError:
            pass
        else:
            raise PackageError("output package must be outside the source directory")
    result: Dict[str, bytes] = {}
    total = 0
    for root, dirnames, filenames in os.walk(source_real, followlinks=False):
        root_path = Path(root)
        for dirname in list(dirnames):
            candidate = root_path / dirname
            try:
                mode = candidate.lstat().st_mode
            except OSError as exc:
                raise PackageError(f"cannot inspect source path {candidate}: {exc}") from exc
            if stat.S_ISLNK(mode):
                raise PackageError(f"source symlink is forbidden: {candidate.relative_to(source_real)}")
            if not stat.S_ISDIR(mode):
                raise PackageError(f"source contains a non-directory path: {candidate.relative_to(source_real)}")
        for filename in filenames:
            candidate = root_path / filename
            relative = candidate.relative_to(source_real).as_posix()
            _safe_archive_name(relative)
            if relative in (MANIFEST_NAME, SIGNATURE_NAME):
                raise PackageError(f"source contains reserved package path: {relative}")
            try:
                mode = candidate.lstat().st_mode
            except OSError as exc:
                raise PackageError(f"cannot inspect source path {relative}: {exc}") from exc
            if stat.S_ISLNK(mode):
                raise PackageError(f"source symlink is forbidden: {relative}")
            if not stat.S_ISREG(mode):
                raise PackageError(f"source contains a non-regular file: {relative}")
            size = candidate.stat().st_size
            if size > MAX_FILE_SIZE:
                raise PackageError(f"source file exceeds {MAX_FILE_SIZE} bytes: {relative}")
            total += size
            if total > MAX_TOTAL_SIZE:
                raise PackageError("source expanded size exceeds the package limit")
            try:
                result[relative] = candidate.read_bytes()
            except OSError as exc:
                raise PackageError(f"cannot read source file {relative}: {exc}") from exc
    if not result:
        raise PackageError("package source has no files")
    if len(result) > MAX_FILE_COUNT:
        raise PackageError("package source contains too many files")
    return result


def _manifest_for(package: dict, payload: Mapping[str, bytes]) -> dict:
    files = [
        {"path": path, "sha256": _sha256(data), "size": len(data)}
        for path, data in sorted(payload.items())
    ]
    manifest = _validate_manifest({"format": FORMAT, "package": package, "files": files})
    _validate_package_contract(manifest, payload)
    return manifest


def _validate_package_contract(manifest: dict, payload: Mapping[str, bytes]) -> None:
    """Apply the parent-owned full-schema and descriptor/payload contract."""
    try:
        package_contract.validate_payload(manifest, payload)
    except (OSError, ValueError) as exc:
        raise PackageError(f"package contract validation failed: {exc}") from exc


def _raw_public_key(public_key: Ed25519PublicKey) -> bytes:
    return public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _key_id(public_key: Ed25519PublicKey) -> str:
    return "sha256:" + _sha256(_raw_public_key(public_key))


def _load_private_key(path: Path) -> Ed25519PrivateKey:
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError) as exc:
        raise PackageError(f"cannot load unencrypted PEM private key {path}: {exc}") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise PackageError(f"private key is not Ed25519: {path}")
    return key


def _load_public_key(path: Path) -> Ed25519PublicKey:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PackageError(f"cannot read trusted key {path}: {exc}") from exc
    try:
        if len(raw) == 32 and not raw.startswith(b"-----"):
            key = Ed25519PublicKey.from_public_bytes(raw)
        else:
            key = serialization.load_pem_public_key(raw)
    except (ValueError, TypeError) as exc:
        raise PackageError(f"cannot load Ed25519 public key {path}: {exc}") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise PackageError(f"trusted key is not Ed25519: {path}")
    return key


def _trust_files(paths: Sequence[Path]) -> List[Path]:
    if not paths:
        raise PackageError("verification requires an explicit --trust key or registry trust path")
    files: List[Path] = []
    for path in paths:
        if path.is_symlink():
            raise PackageError(f"trusted key path must not be a symlink: {path}")
        if path.is_dir():
            children = sorted(child for child in path.iterdir() if child.is_file() and not child.is_symlink())
            if not children:
                raise PackageError(f"trusted key directory is empty: {path}")
            files.extend(children)
        elif path.is_file() and not path.is_symlink():
            files.append(path)
        else:
            raise PackageError(f"trusted key path is not a regular file or directory: {path}")
    return files


def _trusted_keys(paths: Sequence[Path]) -> Dict[str, Ed25519PublicKey]:
    result: Dict[str, Ed25519PublicKey] = {}
    for path in _trust_files(paths):
        key = _load_public_key(path)
        identifier = _key_id(key)
        if identifier in result:
            continue
        result[identifier] = key
    return result


def _signature_document(private_key: Ed25519PrivateKey, manifest_bytes: bytes) -> dict:
    signature = private_key.sign(manifest_bytes)
    return {
        "algorithm": "Ed25519",
        "key_id": _key_id(private_key.public_key()),
        "signature": base64.b64encode(signature).decode("ascii"),
    }


def _parse_signature(raw: bytes) -> dict:
    if len(raw) > MAX_SIGNATURE_SIZE:
        raise PackageError("MANIFEST.sig exceeds the signature size limit")
    value = _parse_json(raw, SIGNATURE_NAME)
    if not isinstance(value, dict) or set(value) != {"algorithm", "key_id", "signature"}:
        raise PackageError("MANIFEST.sig must contain exactly algorithm, key_id, and signature")
    if canonical_json(value) != raw:
        raise PackageError("MANIFEST.sig is not canonical JSON")
    if value["algorithm"] != "Ed25519":
        raise PackageError(f"unsupported signature algorithm: {value['algorithm']!r}")
    key_id = value["key_id"]
    if not isinstance(key_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", key_id):
        raise PackageError("MANIFEST.sig key_id is invalid")
    try:
        signature = base64.b64decode(value["signature"], validate=True)
    except (binascii.Error, ValueError, TypeError) as exc:
        raise PackageError("MANIFEST.sig signature is not valid base64") from exc
    if len(signature) != 64 or base64.b64encode(signature).decode("ascii") != value["signature"]:
        raise PackageError("MANIFEST.sig is not a canonical 64-byte Ed25519 signature")
    return {"algorithm": "Ed25519", "key_id": key_id, "signature": signature}


@dataclass(frozen=True)
class VerifiedPackage:
    path: Path
    manifest: dict
    manifest_bytes: bytes
    payload: Dict[str, bytes]
    signer: Optional[str]
    package_sha256: str
    archive_bytes: bytes


def _inspect_package(path: Path, *, require_signature: bool, trust_paths: Sequence[Path] = ()) -> VerifiedPackage:
    archive_bytes = _read_package_bytes(path)
    entries = _read_zip_bytes(archive_bytes)
    if MANIFEST_NAME not in entries:
        raise PackageError(f"package is missing {MANIFEST_NAME}")
    raw_manifest = entries[MANIFEST_NAME]
    if len(raw_manifest) > MAX_MANIFEST_SIZE:
        raise PackageError("MANIFEST.json exceeds the manifest size limit")
    manifest = _validate_manifest(_parse_json(raw_manifest, MANIFEST_NAME))
    if canonical_json(manifest) != raw_manifest:
        raise PackageError("MANIFEST.json is not canonical JSON")
    signed = SIGNATURE_NAME in entries
    if require_signature and not signed:
        raise PackageError(f"package is missing {SIGNATURE_NAME}")
    declared = {item["path"] for item in manifest["files"]}
    expected = declared | {MANIFEST_NAME}
    if signed:
        expected.add(SIGNATURE_NAME)
    actual = set(entries)
    if actual != expected:
        extra = sorted(actual - expected)
        missing = sorted(expected - actual)
        details = []
        if extra:
            details.append("extra/unmanifested: " + ", ".join(extra))
        if missing:
            details.append("missing: " + ", ".join(missing))
        raise PackageError("ZIP entries do not match the manifest (" + "; ".join(details) + ")")
    payload: Dict[str, bytes] = {}
    for item in manifest["files"]:
        data = entries[item["path"]]
        if len(data) != item["size"]:
            raise PackageError(f"content size mismatch: {item['path']}")
        if _sha256(data) != item["sha256"]:
            raise PackageError(f"content hash mismatch: {item['path']}")
        payload[item["path"]] = data
    signer: Optional[str] = None
    if signed:
        signature = _parse_signature(entries[SIGNATURE_NAME])
        signer = signature["key_id"]
        trusted = _trusted_keys(trust_paths)
        public_key = trusted.get(signer)
        if public_key is None:
            raise PackageError(f"untrusted signer: {signer}")
        try:
            public_key.verify(signature["signature"], raw_manifest)
        except InvalidSignature as exc:
            raise PackageError("MANIFEST.sig signature mismatch") from exc
    _validate_package_contract(manifest, payload)
    package_hash = _sha256(archive_bytes)
    return VerifiedPackage(path, manifest, raw_manifest, payload, signer, package_hash, archive_bytes)


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | 0o644) << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def _write_zip(path: Path, entries: Mapping[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, data in sorted(entries.items()):
            archive.writestr(_zip_info(name), data)


def _write_package_atomic(output: Path, entries: Mapping[str, bytes], *, replace: bool) -> None:
    output = output.resolve(strict=False)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists() and not replace:
        raise PackageError(f"output already exists: {output}")
    handle = tempfile.NamedTemporaryFile(prefix=".adpkg-", suffix=".tmp", dir=output.parent, delete=False)
    temp = Path(handle.name)
    handle.close()
    try:
        _write_zip(temp, entries)
        with temp.open("rb") as stream:
            os.fsync(stream.fileno())
        if replace:
            os.replace(temp, output)
        else:
            try:
                os.link(temp, output)
            except FileExistsError as exc:
                raise PackageError(f"output already exists: {output}") from exc
            temp.unlink()
        _fsync_dir(output.parent)
    finally:
        temp.unlink(missing_ok=True)


def pack(
    source: Path,
    output: Path,
    key_path: Optional[Path] = None,
    metadata_override: Optional[dict] = None,
) -> VerifiedPackage:
    source = source.resolve(strict=False)
    metadata = _metadata_from_source(source, metadata_override)
    payload = _source_payload(source, output)
    manifest = _manifest_for(metadata, payload)
    manifest_bytes = canonical_json(manifest)
    entries = dict(payload)
    entries[MANIFEST_NAME] = manifest_bytes
    trust: List[Path] = []
    if key_path is not None:
        private_key = _load_private_key(key_path)
        signature = _signature_document(private_key, manifest_bytes)
        entries[SIGNATURE_NAME] = canonical_json(signature)
        output.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(prefix=".adpkg-public-", dir=output.parent, delete=False)
        public_temp = Path(handle.name)
        try:
            handle.write(private_key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
            handle.close()
            trust = [public_temp]
            _write_package_atomic(output, entries, replace=False)
            return _inspect_package(output, require_signature=True, trust_paths=trust)
        finally:
            if not handle.closed:
                handle.close()
            public_temp.unlink(missing_ok=True)
    _write_package_atomic(output, entries, replace=False)
    return _inspect_package(output, require_signature=False)


def sign(package_path: Path, private_key_path: Path, output: Optional[Path] = None) -> VerifiedPackage:
    package_path = package_path.resolve(strict=True)
    entries = _read_zip_entries(package_path)
    if SIGNATURE_NAME in entries:
        raise PackageError("package is already signed; rebuild it before signing with another key")
    inspected = _inspect_package(package_path, require_signature=False)
    private_key = _load_private_key(private_key_path)
    entries[SIGNATURE_NAME] = canonical_json(_signature_document(private_key, inspected.manifest_bytes))
    destination = package_path if output is None else output
    if output is not None and output.resolve(strict=False) == package_path:
        destination = package_path
        replace = True
    else:
        replace = output is None
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(prefix=".adpkg-public-", dir=destination.parent, delete=False)
    public_temp = Path(handle.name)
    try:
        handle.write(private_key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        handle.close()
        _write_package_atomic(destination, entries, replace=replace)
        return _inspect_package(destination, require_signature=True, trust_paths=[public_temp])
    finally:
        if not handle.closed:
            handle.close()
        public_temp.unlink(missing_ok=True)


def verify(package_path: Path, trust_paths: Sequence[Path]) -> VerifiedPackage:
    return _inspect_package(package_path.resolve(strict=True), require_signature=True, trust_paths=trust_paths)


def _current_os() -> str:
    value = platform.system().lower()
    return {"darwin": "darwin", "linux": "linux", "windows": "windows"}.get(value, value)


def check_requirements(package: dict, available_tools: Iterable[str] = (), available_mcp: Iterable[str] = ()) -> None:
    requirements = package["requires"]
    errors: List[str] = []
    python_spec = requirements["python"]
    if python_spec and Version(platform.python_version()) not in SpecifierSet(python_spec):
        errors.append(f"Python {platform.python_version()} does not satisfy {python_spec}")
    node_spec = requirements["node"]
    if node_spec:
        try:
            result = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=5, check=False)
            node_text = result.stdout.strip().lstrip("v")
            node_version = Version(node_text)
            if result.returncode != 0 or node_version not in SpecifierSet(node_spec):
                errors.append(f"Node {node_text or 'unknown'} does not satisfy {node_spec}")
        except (OSError, subprocess.SubprocessError, InvalidVersion):
            errors.append(f"Node is unavailable or unreadable (requires {node_spec})")
    current_os = _current_os()
    if requirements["os"] and current_os not in requirements["os"]:
        errors.append(f"operating system {current_os} is not one of {', '.join(requirements['os'])}")
    missing_bins = [name for name in requirements["bins"] if shutil.which(name) is None]
    if missing_bins:
        errors.append("missing executables: " + ", ".join(missing_bins))
    available_tool_set = set(available_tools)
    missing_tools = sorted(set(requirements["tools"]) - available_tool_set)
    if missing_tools:
        errors.append("missing GrokPot tools: " + ", ".join(missing_tools))
    available_mcp_set = set(available_mcp)
    missing_mcp = sorted(set(requirements["mcp"]) - available_mcp_set)
    if missing_mcp:
        errors.append("missing MCP servers: " + ", ".join(missing_mcp))
    if errors:
        raise PackageError("incompatible package requirements: " + "; ".join(errors))


def _semver_precedence(value: str) -> Tuple[int, int, int, Optional[List[Tuple[int, Any]]]]:
    match = SEMVER_RE.fullmatch(value)
    if match is None:
        raise PackageError(f"invalid stored SemVer: {value!r}")
    pre = match.group(4)
    identifiers: Optional[List[Tuple[int, Any]]]
    if pre is None:
        identifiers = None
    else:
        identifiers = [(0, int(item)) if item.isdigit() else (1, item) for item in pre.split(".")]
    return int(match.group(1)), int(match.group(2)), int(match.group(3)), identifiers


def _semver_greater(left: str, right: str) -> bool:
    left_core = _semver_precedence(left)
    right_core = _semver_precedence(right)
    if left_core[:3] != right_core[:3]:
        return left_core[:3] > right_core[:3]
    left_pre, right_pre = left_core[3], right_core[3]
    if left_pre is None or right_pre is None:
        return left_pre is None and right_pre is not None
    for left_item, right_item in zip(left_pre, right_pre):
        if left_item == right_item:
            continue
        if left_item[0] != right_item[0]:
            return left_item[0] > right_item[0]
        return left_item[1] > right_item[1]
    return len(left_pre) > len(right_pre)


def _compare_semver(left: str, right: str) -> int:
    if _semver_greater(left, right):
        return 1
    if _semver_greater(right, left):
        return -1
    return (left > right) - (left < right)


def _live_data_roots() -> List[Path]:
    roots = [Path.home() / ".agentdesk"]
    configured = os.environ.get("AGENTDESK_DATA_DIR")
    if configured:
        roots.append(Path(configured).expanduser())
    return roots


def _resolve_non_live_path(raw: Path, label: str) -> Path:
    try:
        candidate = raw.expanduser().resolve(strict=False)
    except OSError as exc:
        raise PackageError(f"cannot resolve {label} {raw}: {exc}") from exc
    for live in _live_data_roots():
        try:
            live_resolved = live.expanduser().resolve(strict=False)
        except OSError:
            live_resolved = live.expanduser().absolute()
        try:
            inside_live = candidate.relative_to(live_resolved) is not None
        except ValueError:
            inside_live = False
        if candidate == live_resolved or inside_live:
            raise PackageError(f"refusing actual live GrokPot data path: {candidate}")
        if candidate.exists() and live_resolved.exists():
            try:
                if os.path.samefile(candidate, live_resolved):
                    raise PackageError(f"refusing path equivalent to live GrokPot data root: {candidate}")
            except OSError:
                pass
    return candidate


def validate_registry_root(raw: Path) -> Path:
    return _resolve_non_live_path(raw, "registry root")


def _registry_child(root: Path, *parts: str) -> Path:
    requested = root.joinpath(*parts)
    if requested.is_symlink():
        raise PackageError(f"registry-managed path must not be a symlink: {requested}")
    candidate = _resolve_non_live_path(requested, "registry-managed path")
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise PackageError(f"registry-managed path escapes the explicit root: {requested}") from exc
    return candidate


def _registry_member(registry: Path, relative: str) -> Path:
    candidate = registry
    for part in PurePosixPath(relative).parts:
        candidate = candidate / part
        if candidate.is_symlink():
            raise PackageError(f"registry-managed path must not be a symlink: {candidate}")
    resolved = _resolve_non_live_path(candidate, "registry-managed path")
    try:
        resolved.relative_to(registry)
    except ValueError as exc:
        raise PackageError(f"registry-managed path escapes the registry: {candidate}") from exc
    return candidate


def _empty_index() -> dict:
    return {"format": FORMAT, "packages": {}}


def _read_index(registry: Path) -> dict:
    path = registry / INDEX_NAME
    if path.is_symlink():
        raise PackageError("registry index must not be a symlink")
    if not path.exists():
        return _empty_index()
    if not path.is_file():
        raise PackageError("registry index is not a regular file")
    value = _parse_json(path.read_bytes(), f"registry/{INDEX_NAME}")
    if not isinstance(value, dict) or set(value) != {"format", "packages"} or value["format"] != FORMAT:
        raise PackageError("registry index has an invalid format")
    if not isinstance(value["packages"], dict):
        raise PackageError("registry index packages must be an object")
    for package_id, record in value["packages"].items():
        if not ID_RE.fullmatch(package_id) or not isinstance(record, dict):
            raise PackageError(f"invalid registry package record: {package_id!r}")
        if set(record) != {"active", "history", "releases"}:
            raise PackageError(f"invalid registry fields for {package_id}")
        if not isinstance(record["active"], str) or not isinstance(record["releases"], dict):
            raise PackageError(f"invalid active/releases state for {package_id}")
        _validate_semver(record["active"])
        if record["active"] not in record["releases"] or not isinstance(record["history"], list):
            raise PackageError(f"invalid active/history state for {package_id}")
        for history_version in record["history"]:
            _validate_semver(history_version)
            if history_version not in record["releases"]:
                raise PackageError(f"missing historical release {package_id}@{history_version}")
        if len(set(record["history"])) != len(record["history"]):
            raise PackageError(f"duplicate registry history entry for {package_id}")
        for version, release in record["releases"].items():
            _validate_semver(version)
            if not isinstance(release, dict):
                raise PackageError(f"invalid release metadata for {package_id}@{version}")
            required_release = {
                "id", "installed_at", "kind", "manifest_sha256", "package_sha256",
                "permissions", "publisher", "signer", "slug", "source", "version",
            }
            if set(release) != required_release:
                raise PackageError(f"invalid release metadata keys for {package_id}@{version}")
            if release["kind"] not in ("skill", "tool"):
                raise PackageError(f"invalid release kind for {package_id}@{version}")
            if release["id"] != package_id or release["version"] != version:
                raise PackageError(f"release identity mismatch for {package_id}@{version}")
            if not isinstance(release["slug"], str) or not SLUG_RE.fullmatch(release["slug"]):
                raise PackageError(f"invalid release slug for {package_id}@{version}")
            if not isinstance(release["publisher"], str) or not release["publisher"]:
                raise PackageError(f"invalid release publisher for {package_id}@{version}")
            if not isinstance(release["source"], str) or not release["source"]:
                raise PackageError(f"invalid release source for {package_id}@{version}")
            if not isinstance(release["installed_at"], str) or not release["installed_at"].endswith("Z"):
                raise PackageError(f"invalid install timestamp for {package_id}@{version}")
            for digest_name in ("manifest_sha256", "package_sha256"):
                digest = release[digest_name]
                if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
                    raise PackageError(f"invalid {digest_name} for {package_id}@{version}")
            signer = release["signer"]
            if not isinstance(signer, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", signer):
                raise PackageError(f"invalid release signer for {package_id}@{version}")
            _validate_permissions(release["permissions"])
    return value


def _release_relative(package_id: str, version: str) -> str:
    return f"packages/{package_id}/{version}"


def _active_document(package_id: str, record: dict) -> dict:
    version = record["active"]
    release = record["releases"][version]
    return {
        "format": FORMAT,
        "id": package_id,
        "manifest_sha256": release["manifest_sha256"],
        "package_sha256": release["package_sha256"],
        "release": _release_relative(package_id, version),
        "signer": release["signer"],
        "version": version,
    }


def _lock_document(index: dict) -> dict:
    packages = []
    for package_id, record in sorted(index["packages"].items()):
        version = record["active"]
        release = record["releases"][version]
        packages.append({
            "id": package_id,
            "manifest_sha256": release["manifest_sha256"],
            "package_sha256": release["package_sha256"],
            "signer": release["signer"],
            "source": release["source"],
            "version": version,
        })
    return {"format": FORMAT, "packages": packages}


def _fsync_dir(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_temp_json(path: Path, value: dict) -> None:
    path.write_bytes(canonical_json(value))
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def _atomic_replace(source: Path, destination: Path) -> None:
    os.replace(source, destination)


def _remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _commit_transaction(
    transaction: Path,
    replacements: Sequence[Tuple[Path, Path]],
) -> None:
    backups: List[Tuple[Path, Path]] = []
    committed: List[Path] = []
    _write_temp_json(transaction / "recovery.json", {
        "format": 1,
        "replacements": [
            {"backup": f"backup-{index}", "destination": str(destination.relative_to(transaction.parent))}
            for index, (_, destination) in enumerate(replacements)
        ],
    })
    try:
        for index, (source, destination) in enumerate(replacements):
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists() or destination.is_symlink():
                backup = transaction / f"backup-{index}"
                backups.append((backup, destination))
                _atomic_replace(destination, backup)
            committed.append(destination)
            _atomic_replace(source, destination)
            _fsync_dir(destination.parent)
    except BaseException as exc:
        rollback_errors = []
        for destination in reversed(committed):
            try:
                _remove_path(destination)
            except OSError as rollback_exc:
                rollback_errors.append(str(rollback_exc))
        for backup, destination in reversed(backups):
            if backup.exists() or backup.is_symlink():
                try:
                    _atomic_replace(backup, destination)
                except OSError as rollback_exc:
                    rollback_errors.append(str(rollback_exc))
        if rollback_errors:
            raise RegistryRecoveryError(
                f"registry transaction failed ({exc}) and rollback was incomplete: {'; '.join(rollback_errors)}; "
                f"recovery files retained at {transaction}; repair before any further registry writes"
            ) from exc
        raise PackageError(f"registry transaction failed and was rolled back: {exc}") from exc


@contextmanager
def _registry_lock(registry: Path):
    registry.mkdir(parents=True, exist_ok=True)
    lock_path = registry / ".lock"
    if lock_path.is_symlink():
        raise PackageError("registry lock must not be a symlink")
    stream = lock_path.open("a+b")
    try:
        if fcntl is None:
            raise PackageError("registry locking is unavailable on this platform")
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        if any(registry.glob(".txn-*")):
            raise PackageError("incomplete registry transaction: preserve .txn-* recovery files and repair before writing")
        yield
    finally:
        if fcntl is not None:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()


def _extract_release(transaction: Path, verified: VerifiedPackage, source: str) -> Tuple[Path, dict]:
    release = transaction / "release"
    payload_root = release / "payload"
    payload_root.mkdir(parents=True)
    for name, data in verified.payload.items():
        destination = payload_root.joinpath(*PurePosixPath(name).parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        destination.chmod(0o644)
    (release / "package.adpkg").write_bytes(verified.archive_bytes)
    package = verified.manifest["package"]
    metadata = {
        "id": package["id"],
        "installed_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "kind": package["kind"],
        "manifest_sha256": _sha256(verified.manifest_bytes),
        "package_sha256": verified.package_sha256,
        "permissions": package["permissions"],
        "publisher": package["publisher"],
        "signer": verified.signer,
        "slug": package["slug"],
        "source": source,
        "version": package["version"],
    }
    _write_temp_json(release / "release.json", metadata)
    return release, metadata


def _transaction_files(transaction: Path, index: dict, package_id: str) -> Tuple[Path, Path, Path]:
    index_temp = transaction / "next-index.json"
    lock_temp = transaction / "next-lock.json"
    active_temp = transaction / "next-active.json"
    _write_temp_json(index_temp, index)
    _write_temp_json(lock_temp, _lock_document(index))
    _write_temp_json(active_temp, _active_document(package_id, index["packages"][package_id]))
    return index_temp, lock_temp, active_temp


def _default_source(package_path: Path) -> str:
    return package_path.resolve(strict=True).as_uri()


def _verify_stored_release(
    release_root: Path,
    release: dict,
    trust_paths: Sequence[Path],
) -> VerifiedPackage:
    if release_root.is_symlink() or not release_root.is_dir():
        raise PackageError("stored rollback release is not a regular directory")
    package_path = release_root / "package.adpkg"
    metadata_path = release_root / "release.json"
    payload_root = release_root / "payload"
    expected_files = {"package.adpkg", "release.json"}
    expected_dirs = {"payload"}
    verified = verify(package_path, trust_paths) if package_path.is_file() and not package_path.is_symlink() else None
    if verified is None:
        raise PackageError("stored rollback package is not a regular file")
    for name in verified.payload:
        stored_name = f"payload/{name}"
        expected_files.add(stored_name)
        parent = PurePosixPath(stored_name).parent
        while parent.as_posix() != ".":
            expected_dirs.add(parent.as_posix())
            parent = parent.parent
    actual_files: Set[str] = set()
    actual_dirs: Set[str] = set()
    for root, dirnames, filenames in os.walk(release_root, followlinks=False):
        root_path = Path(root)
        for dirname in dirnames:
            path = root_path / dirname
            relative = path.relative_to(release_root).as_posix()
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
                raise PackageError(f"stored rollback release has an unsafe directory: {relative}")
            actual_dirs.add(relative)
        for filename in filenames:
            path = root_path / filename
            relative = path.relative_to(release_root).as_posix()
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
                raise PackageError(f"stored rollback release has an unsafe file: {relative}")
            actual_files.add(relative)
    if actual_files != expected_files or actual_dirs != expected_dirs:
        raise PackageError("stored rollback release layout does not match its signed package")
    raw_metadata = metadata_path.read_bytes()
    metadata = _parse_json(raw_metadata, "stored release.json")
    if canonical_json(metadata) != raw_metadata or metadata != release:
        raise PackageError("stored rollback release metadata does not match the registry")
    package = verified.manifest["package"]
    if (
        package["id"] != release["id"]
        or package["version"] != release["version"]
        or package["kind"] != release["kind"]
        or package["slug"] != release["slug"]
        or package["publisher"] != release["publisher"]
        or package["permissions"] != release["permissions"]
        or _sha256(verified.manifest_bytes) != release["manifest_sha256"]
        or verified.package_sha256 != release["package_sha256"]
        or verified.signer != release["signer"]
    ):
        raise PackageError("stored rollback package metadata does not match the immutable release")
    for name, expected in verified.payload.items():
        if (payload_root.joinpath(*PurePosixPath(name).parts)).read_bytes() != expected:
            raise PackageError(f"stored rollback payload mismatch: {name}")
    return verified


def install_or_update(
    mode: str,
    package_path: Path,
    root_raw: Path,
    trust_paths: Sequence[Path],
    source: Optional[str],
    available_tools: Iterable[str],
    available_mcp: Iterable[str],
) -> dict:
    root = validate_registry_root(root_raw)
    effective_trust = list(trust_paths) if trust_paths else [_registry_child(root, "trust", "keys")]
    verified = verify(package_path, effective_trust)
    package = verified.manifest["package"]
    check_requirements(package, available_tools, available_mcp)
    recorded_source = source if source is not None else _default_source(package_path)
    if not isinstance(recorded_source, str) or not recorded_source:
        raise PackageError("release source metadata must be a non-empty string")
    registry = _registry_child(root, "registry")
    with _registry_lock(registry):
        index = _read_index(registry)
        active_root = _registry_member(registry, "active")
        package_id = package["id"]
        version = package["version"]
        current = index["packages"].get(package_id)
        if mode == "install" and current is not None:
            raise PackageError(f"package {package_id} is already installed; use update")
        if mode == "update" and current is None:
            raise PackageError(f"package {package_id} is not installed; use install")
        if current is not None and version in current["releases"]:
            raise PackageError(f"immutable release already exists: {package_id}@{version}")
        if current is not None and not _semver_greater(version, current["active"]):
            raise PackageError(f"update {version} must be newer than active {current['active']}")
        next_index = copy.deepcopy(index)
        if current is None:
            record = {"active": version, "history": [], "releases": {}}
            next_index["packages"][package_id] = record
        else:
            record = next_index["packages"][package_id]
            record["history"].append(record["active"])
            record["active"] = version
        transaction = Path(tempfile.mkdtemp(prefix=".txn-", dir=registry))
        final_release = _registry_member(registry, _release_relative(package_id, version))
        cleanup_transaction = True
        try:
            if final_release.exists() or final_release.is_symlink():
                raise PackageError(f"immutable release path already exists: {package_id}@{version}")
            release_stage, metadata = _extract_release(transaction, verified, recorded_source)
            record["releases"][version] = metadata
            index_temp, lock_temp, active_temp = _transaction_files(transaction, next_index, package_id)
            replacements = [
                (release_stage, final_release),
                (index_temp, registry / INDEX_NAME),
                (active_temp, active_root / f"{package_id}.json"),
                (lock_temp, registry / LOCK_NAME),
            ]
            _commit_transaction(transaction, replacements)
        except RegistryRecoveryError:
            cleanup_transaction = False
            raise
        finally:
            if cleanup_transaction:
                shutil.rmtree(transaction, ignore_errors=True)
        return _active_document(package_id, next_index["packages"][package_id])


def rollback(
    package_id: str,
    root_raw: Path,
    trust_paths: Sequence[Path],
    available_tools: Iterable[str],
    available_mcp: Iterable[str],
) -> dict:
    if not ID_RE.fullmatch(package_id):
        raise PackageError(f"invalid package id: {package_id!r}")
    root = validate_registry_root(root_raw)
    registry = _registry_child(root, "registry")
    effective_trust = list(trust_paths) if trust_paths else [_registry_child(root, "trust", "keys")]
    with _registry_lock(registry):
        index = _read_index(registry)
        active_root = _registry_member(registry, "active")
        if package_id not in index["packages"]:
            raise PackageError(f"package is not installed: {package_id}")
        current = index["packages"][package_id]
        if not current["history"]:
            raise PackageError(f"package has no rollback target: {package_id}")
        target = current["history"][-1]
        release_root = _registry_member(registry, _release_relative(package_id, target))
        verified = _verify_stored_release(release_root, current["releases"][target], effective_trust)
        package = verified.manifest["package"]
        if package["id"] != package_id or package["version"] != target:
            raise PackageError("stored rollback package identity does not match the registry")
        release = current["releases"][target]
        if verified.package_sha256 != release["package_sha256"] or verified.signer != release["signer"]:
            raise PackageError("stored rollback package metadata does not match the immutable release")
        check_requirements(package, available_tools, available_mcp)
        next_index = copy.deepcopy(index)
        next_record = next_index["packages"][package_id]
        next_record["history"].pop()
        next_record["active"] = target
        transaction = Path(tempfile.mkdtemp(prefix=".txn-", dir=registry))
        cleanup_transaction = True
        try:
            index_temp, lock_temp, active_temp = _transaction_files(transaction, next_index, package_id)
            replacements = [
                (index_temp, registry / INDEX_NAME),
                (active_temp, active_root / f"{package_id}.json"),
                (lock_temp, registry / LOCK_NAME),
            ]
            _commit_transaction(transaction, replacements)
        except RegistryRecoveryError:
            cleanup_transaction = False
            raise
        finally:
            if cleanup_transaction:
                shutil.rmtree(transaction, ignore_errors=True)
        return _active_document(package_id, next_record)


def list_registry(root_raw: Path) -> dict:
    root = validate_registry_root(root_raw)
    registry = _registry_child(root, "registry")
    if registry.exists():
        with _registry_lock(registry):
            index = _read_index(registry)
    else:
        index = _empty_index()
    packages = []
    for package_id, record in sorted(index["packages"].items()):
        active = _active_document(package_id, record)
        active["history"] = list(record["history"])
        active["available_versions"] = sorted(record["releases"], key=cmp_to_key(_compare_semver))
        packages.append(active)
    return {"format": FORMAT, "packages": packages}


def lint_source(source: Path, metadata_override: Optional[dict] = None) -> dict:
    """Validate source using the same payload contract as pack, without writes."""
    source = source.resolve(strict=True)
    metadata = _metadata_from_source(source, metadata_override)
    manifest = _manifest_for(metadata, _source_payload(source, None))
    return _preview(manifest, "source", None)


def inspect_package(package: Path, trust_paths: Sequence[Path] = ()) -> dict:
    """Inspect unsigned or explicitly trusted signed input; never extract it."""
    inspected = _inspect_package(package, require_signature=bool(trust_paths), trust_paths=trust_paths)
    return _preview(inspected.manifest, "verified" if inspected.signer else "unsigned",
                    inspected.package_sha256, inspected.signer)


def _preview(manifest: dict, signature_status: str, package_hash: Optional[str],
             signer: Optional[str] = None) -> dict:
    return {
        "preview_format": 1,
        "manifest": manifest,
        "manifest_sha256": _sha256(canonical_json(manifest)),
        "package_sha256": package_hash,
        "signature_status": signature_status,
        "signer": signer,
        "permissions_enforced": False,
        "runtime_activation": "unsupported",
    }


def _metadata_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--metadata", help="explicit JSON package object for unchanged source")
    group.add_argument("--metadata-file", type=Path, help="read the same package object from a JSON file")


def _metadata_options_value(args: argparse.Namespace) -> Optional[dict]:
    if args.metadata_file is not None:
        if args.metadata_file.stat().st_size > MAX_MANIFEST_SIZE:
            raise PackageError("metadata file exceeds the manifest size limit")
        if not stat.S_ISREG(args.metadata_file.stat().st_mode):
            raise PackageError("metadata file must be a regular file")
        with args.metadata_file.open("rb") as handle:
            raw = handle.read(MAX_MANIFEST_SIZE + 1)
        if len(raw) > MAX_MANIFEST_SIZE:
            raise PackageError("metadata file exceeds the manifest size limit")
        value = _parse_json(raw, "metadata file")
        if not isinstance(value, dict):
            raise PackageError("metadata file must be an object")
        return value
    return _parse_metadata_argument(args.metadata) if args.metadata is not None else None


def _common_compatibility(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--available-tool", action="append", default=[], help="installed GrokPot tool name")
    parser.add_argument("--available-mcp", action="append", default=[], help="installed MCP server name")


def _common_registry(parser: argparse.ArgumentParser, *, trust: bool) -> None:
    parser.add_argument("--root", required=True, type=Path, help="explicit disposable/registry data root")
    if trust:
        parser.add_argument("--trust", action="append", type=Path, default=[], help="trusted Ed25519 public key or directory")
        _common_compatibility(parser)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    pack_parser = subparsers.add_parser("pack", help="create a deterministic format-1 ZIP")
    pack_parser.add_argument("source", type=Path)
    pack_parser.add_argument("-o", "--output", required=True, type=Path)
    pack_parser.add_argument("--key", type=Path, help="sign during packing with an Ed25519 PEM private key")
    _metadata_options(pack_parser)

    lint_parser = subparsers.add_parser("lint", help="validate source without writing a package")
    lint_parser.add_argument("source", type=Path)
    _metadata_options(lint_parser)

    inspect_parser = subparsers.add_parser("inspect", help="inspect an unsigned or explicitly trusted package without extraction")
    inspect_parser.add_argument("package", type=Path)
    inspect_parser.add_argument("--trust", action="append", type=Path, default=[],
                                help="explicit trusted key; required for signed input")

    sign_parser = subparsers.add_parser("sign", help="sign an unsigned package")
    sign_parser.add_argument("package", type=Path)
    sign_parser.add_argument("--key", required=True, type=Path)
    sign_parser.add_argument("-o", "--output", type=Path, help="output path; default replaces the unsigned input atomically")

    verify_parser = subparsers.add_parser("verify", help="verify signature and every payload file")
    verify_parser.add_argument("package", type=Path)
    verify_parser.add_argument("--trust", action="append", required=True, type=Path, help="trusted public key or directory")
    verify_parser.add_argument("--check-requirements", action="store_true")
    _common_compatibility(verify_parser)

    for command in ("install", "update"):
        command_parser = subparsers.add_parser(command, help=f"{command} a verified immutable release")
        command_parser.add_argument("package", type=Path)
        command_parser.add_argument("--source", help="source URI/text recorded in the generated lock")
        _common_registry(command_parser, trust=True)

    rollback_parser = subparsers.add_parser("rollback", help="atomically activate the previous release")
    rollback_parser.add_argument("id")
    _common_registry(rollback_parser, trust=True)

    list_parser = subparsers.add_parser("list", help="list active and immutable registry releases")
    _common_registry(list_parser, trust=False)
    return parser


def _summary(verified: VerifiedPackage) -> dict:
    package = verified.manifest["package"]
    return {
        "files": len(verified.payload),
        "id": package["id"],
        "manifest_sha256": _sha256(verified.manifest_bytes),
        "package_sha256": verified.package_sha256,
        "signer": verified.signer,
        "version": package["version"],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "pack":
            metadata = _metadata_options_value(args)
            result = _summary(pack(args.source, args.output, args.key, metadata))
        elif args.command == "lint":
            result = lint_source(args.source, _metadata_options_value(args))
        elif args.command == "inspect":
            result = inspect_package(args.package, args.trust)
        elif args.command == "sign":
            result = _summary(sign(args.package, args.key, args.output))
        elif args.command == "verify":
            verified = verify(args.package, args.trust)
            if args.check_requirements:
                check_requirements(verified.manifest["package"], args.available_tool, args.available_mcp)
            result = _summary(verified)
        elif args.command in ("install", "update"):
            result = install_or_update(
                args.command,
                args.package,
                args.root,
                args.trust,
                args.source,
                args.available_tool,
                args.available_mcp,
            )
        elif args.command == "rollback":
            result = rollback(args.id, args.root, args.trust, args.available_tool, args.available_mcp)
        elif args.command == "list":
            result = list_registry(args.root)
        else:  # pragma: no cover
            raise PackageError(f"unknown command: {args.command}")
    except (PackageError, OSError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
