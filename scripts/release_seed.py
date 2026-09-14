#!/usr/bin/env python3
"""Stage Backend's approved clean seed unchanged, or verify a staged release input."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

FORMAT = "agentdesk-release-seed-verification"
MAX_ARCHIVE = 129 * 1024 * 1024
EXPECTED_AGENTS = [
    {"kind": "administrator", "name": "Administrator"},
    {"kind": "concierge", "name": "Concierge"},
]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key: " + key)
        result[key] = value
    return result


def parse(data):
    return json.loads(data, object_pairs_hook=unique_object)


def safe_path(path):
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("paths must be absolute")
    resolved = path.resolve()
    roots = [Path.home() / ".agentdesk"]
    if os.environ.get("AGENTDESK_DATA_DIR"):
        roots.append(Path(os.environ["AGENTDESK_DATA_DIR"]).resolve())
    for root in roots:
        root = root.resolve()
        if resolved == root or (root in resolved.parents and root / "workspaces" not in resolved.parents):
            raise ValueError("live data paths are not release inputs or destinations")
    return resolved


def inventory_from(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        if len(names) != 3 or set(names) != {"manifest.json", "inventory.json", "agentdesk.db"}:
            raise ValueError("seed ZIP must contain only manifest.json, inventory.json and agentdesk.db")
        info = archive.getinfo("inventory.json")
        if info.file_size > 256 * 1024:
            raise ValueError("seed inventory exceeds size limit")
        inventory = parse(archive.read(info))
    if not isinstance(inventory, dict) or set(inventory) != {
        "agents", "format", "projects", "schema_version", "table_row_counts", "version"
    }:
        raise ValueError("invalid seed inventory shape")
    if (inventory["format"] != "agentdesk-clean-seed-inventory"
            or type(inventory["version"]) is not int or inventory["version"] != 1
            or type(inventory["schema_version"]) is not int or inventory["schema_version"] < 1
            or type(inventory["projects"]) is not int or inventory["projects"] != 0):
        raise ValueError("seed must declare zero projects and a supported inventory")
    agents = inventory["agents"]
    if (not isinstance(agents, list) or len(agents) != 2
            or any(not isinstance(item, dict) or set(item) != {"kind", "name"} for item in agents)
            or any(item not in EXPECTED_AGENTS for item in agents)
            or {item["kind"] for item in agents} != {"administrator", "concierge"}):
        raise ValueError("seed must contain exactly Concierge and Administrator")
    counts = inventory["table_row_counts"]
    if (not isinstance(counts, dict) or "projects" not in counts or "agents" not in counts
            or any(type(count) is not int or count != (2 if name == "agents" else 0)
                   for name, count in counts.items())):
        raise ValueError("seed inventory must have two agents and zero other rows")
    return inventory


def backend_verify(archive, backend_root):
    backend_root = safe_path(backend_root)
    if not (backend_root / "agentdesk/release_seed.py").is_file():
        raise ValueError("Backend's release_seed verifier is missing from --backend-root")
    with tempfile.TemporaryDirectory(prefix="agentdesk-seed-verifier-") as scratch:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": scratch,
               "USERPROFILE": scratch, "APPDATA": scratch, "LOCALAPPDATA": scratch,
               "TEMP": scratch, "TMP": scratch,
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
               "AGENTDESK_DATA_DIR": str(Path(scratch) / "unused-data"),
               "PYTHONPATH": str(backend_root)}
        for name in ("SystemRoot", "WINDIR"):
            if name in os.environ:
                env[name] = os.environ[name]
        result = subprocess.run(
            [sys.executable, "-m", "agentdesk.release_seed", "verify", "--archive", str(archive)],
            cwd=backend_root, env=env, capture_output=True, text=True, timeout=60,
        )
    if result.returncode:
        raise ValueError("Backend clean-seed verification failed: " + (result.stderr or result.stdout).strip())


def checked_record(archive, expected_sha256, backend_root):
    archive = safe_path(archive)
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("expected SHA-256 must be 64 lowercase hexadecimal characters")
    if not archive.is_file() or archive.stat().st_size > MAX_ARCHIVE:
        raise ValueError("seed archive is absent or too large")
    data = archive.read_bytes()
    if sha(data) != expected_sha256:
        raise ValueError("seed archive does not match the approved SHA-256")
    inventory = inventory_from(data)
    backend_verify(archive, backend_root)
    if archive.read_bytes() != data:
        raise ValueError("seed changed during verification")
    record = {"format": FORMAT, "version": 1,
              "archive": {"name": "clean-seed.zip", "sha256": sha(data), "size_bytes": len(data)},
              "inventory": inventory, "backend_verifier": "agentdesk.release_seed verify"}
    return data, record


def stage(archive, expected_sha256, output, backend_root):
    output = safe_path(output)
    if output.exists():
        raise ValueError("output directory must not exist; existing release inputs are preserved")
    data, record = checked_record(archive, expected_sha256, backend_root)
    output.mkdir()  # Existing parent required; exclusive creation prevents overwrites.
    try:
        with (output / "clean-seed.zip").open("xb") as handle:
            handle.write(data)
        with (output / "seed-verification.json").open("x") as handle:
            handle.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
        verify(output, backend_root)
    except BaseException:
        shutil.rmtree(output)
        raise
    return record


def verify(directory, backend_root):
    directory = safe_path(directory)
    record_path = directory / "seed-verification.json"
    if record_path.stat().st_size > 512 * 1024:
        raise ValueError("release verification record exceeds size limit")
    record = parse(record_path.read_bytes())
    if not isinstance(record, dict) or not isinstance(record.get("archive"), dict):
        raise ValueError("invalid release verification record")
    expected = record["archive"].get("sha256")
    if not isinstance(expected, str):
        raise ValueError("release verification record has no SHA-256")
    _, current = checked_record(directory / "clean-seed.zip", expected, backend_root)
    if record != current:
        raise ValueError("release verification record differs from the verified archive")
    return current


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    stage_parser = commands.add_parser("stage", help="Copy an approved Backend ZIP without changing its bytes")
    stage_parser.add_argument("--archive", type=Path, required=True)
    stage_parser.add_argument("--sha256", required=True, help="Digest published by the Backend owner")
    stage_parser.add_argument("--output", type=Path, required=True, help="New directory, absolute path")
    verify_parser = commands.add_parser("verify", help="Check archive digest, inventory and Backend semantics")
    verify_parser.add_argument("--input", type=Path, required=True)
    for command in (stage_parser, verify_parser):
        command.add_argument("--backend-root", type=Path,
                             default=Path(__file__).resolve().parents[1] / "backend",
                             help="Integrated backend directory containing agentdesk.release_seed")
    args = parser.parse_args(argv)
    try:
        if args.command == "stage":
            result = stage(args.archive, args.sha256, args.output, args.backend_root)
        else:
            result = verify(args.input, args.backend_root)
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
        print("Release seed verification failed: " + str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
