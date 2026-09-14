#!/usr/bin/env python3
"""Validate/copy an explicitly supplied relocatable Python runtime; never creates one."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import platform
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

def inventory(root):
    files = {}
    for p in sorted(root.rglob("*")):
        if p.is_symlink():
            raise ValueError("runtime bundle must use regular files, not symlinks")
        if p.is_file() and p.relative_to(root).as_posix() != "RUNTIME.json":
            files[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
        elif not p.is_file() and not p.is_dir():
            raise ValueError("runtime bundle contains a non-regular entry")
    return files

def verify(root, *, execute=False, target_platform=None, target_arch=None):
    root = Path(root).resolve(strict=True)
    manifest = json.loads((root / "RUNTIME.json").read_text())
    if not isinstance(manifest, dict) or type(manifest.get("format")) is not int or manifest.get("format") != 1:
        raise ValueError("runtime manifest requires format 1")
    runtime_platform, runtime_arch = manifest.get("platform"), manifest.get("arch")
    if runtime_platform not in ("darwin", "linux", "win32") or runtime_arch not in ("arm64", "x64"):
        raise ValueError("unsupported runtime platform or architecture")
    if target_platform is not None and runtime_platform != target_platform:
        raise ValueError("runtime platform does not match packaging target")
    if target_arch is not None and runtime_arch != target_arch:
        raise ValueError("runtime architecture does not match packaging target")
    executable = "python.exe" if runtime_platform == "win32" else "bin/python3"
    if manifest.get("python") != executable or not manifest.get("provenance"):
        raise ValueError(f"runtime must declare {executable} and upstream provenance")
    actual_files = inventory(root)
    expected_files = manifest.get("files")
    if actual_files != expected_files:
        expected_files = expected_files if isinstance(expected_files, dict) else {}
        differences = {
            "missing": sorted(expected_files.keys() - actual_files.keys()),
            "added": sorted(actual_files.keys() - expected_files.keys()),
            "changed": sorted(name for name in actual_files.keys() & expected_files.keys()
                              if actual_files[name] != expected_files[name]),
        }
        summary = {kind: {"count": len(names), "examples": names[:10]} for kind, names in differences.items() if names}
        raise ValueError("runtime file inventory/hash mismatch: " + json.dumps(summary))
    interpreter = root / executable
    if not interpreter.is_file() or not os.access(interpreter, os.X_OK):
        raise ValueError("runtime Python is missing or not executable")
    if execute:
        host_arch = {"aarch64": "arm64", "amd64": "x64", "x86_64": "x64"}.get(platform.machine().lower(), platform.machine().lower())
        if runtime_platform != sys.platform or runtime_arch != host_arch:
            raise ValueError("runtime execution requires a matching native host")
        # Run only explicitly supplied trusted code, with a new data directory and no auth stores.
        with tempfile.TemporaryDirectory(prefix="agentdesk-runtime-check-") as scratch:
            env = {"PATH": os.defpath, "HOME": scratch, "USERPROFILE": scratch, "APPDATA": scratch, "LOCALAPPDATA": scratch, "TEMP": scratch, "TMP": scratch, "AGENTDESK_DATA_DIR": scratch,
                   "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}
            if "SystemRoot" in os.environ:
                env["SystemRoot"] = os.environ["SystemRoot"]
            code = ("import sys,platform,fastapi,uvicorn,sqlalchemy,pydantic,mcp; "
                    "import ssl,sqlite3,ctypes,anthropic,openai,claude_agent_sdk; "
                    "assert sys.version_info >= (3,10); "
                    f"assert sys.platform == {runtime_platform!r}; "
                    "import sysconfig,struct; "
                    # Windows platform.machine() relies on environment variables
                    # intentionally absent here. Check the interpreter's compiled
                    # platform instead, including pointer width to reject x86.
                    "compiled=sysconfig.get_platform().lower(); "
                    "machine={'win-amd64':'x64','win-arm64':'arm64','win32':'x86'}.get(compiled,platform.machine().lower()); "
                    "assert struct.calcsize('P') == 8, 'release Python must be 64-bit'; "
                    f"assert {{'aarch64':'arm64','amd64':'x64','x86_64':'x64'}}.get(machine,machine) == {runtime_arch!r}, (compiled,machine)")
            subprocess.run([str(interpreter), "-I", "-B", "-c", code], cwd=scratch, env=env, check=True, timeout=30)
            subprocess.run([str(interpreter), "-I", "-B", "-m", "pip", "check"], cwd=scratch, env=env, check=True, timeout=30)
    return manifest

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--copy-to", type=Path)
    parser.add_argument("--execute", action="store_true", help="Check the explicitly supplied trusted interpreter and installed dependencies")
    parser.add_argument("--platform", choices=["darwin", "linux", "win32"])
    parser.add_argument("--arch", choices=["arm64", "x64"])
    args = parser.parse_args(argv)
    scratch = None
    try:
        manifest = verify(args.bundle, execute=args.execute, target_platform=args.platform, target_arch=args.arch)
        if args.copy_to:
            if args.copy_to.exists() or args.copy_to.is_symlink():
                raise ValueError("runtime copy destination must be absent")
            scratch = Path(tempfile.mkdtemp(prefix=".runtime-copy-", dir=args.copy_to.parent))
            shutil.copytree(args.bundle, scratch / "runtime")
            verify(scratch / "runtime", execute=args.execute, target_platform=args.platform, target_arch=args.arch)
            os.rename(scratch / "runtime", args.copy_to)
        print(json.dumps({"ok": True, "file_count": len(manifest["files"]), "platform": manifest["platform"], "arch": manifest["arch"]}))
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"FAIL runtime bundle: {exc}", file=sys.stderr)
        return 1
    finally:
        if scratch is not None:
            shutil.rmtree(scratch)

if __name__ == "__main__":
    sys.exit(main())
