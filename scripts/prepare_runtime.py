#!/usr/bin/env python3
"""Build an isolated native Python bundle using pinned uv/PBS and hashed wheels."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import sys

from runtime_bundle import inventory, verify

ROOT = Path(__file__).resolve().parents[1]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def native_target():
    arch = {"aarch64": "arm64", "amd64": "x64", "x86_64": "x64"}.get(platform.machine().lower(), platform.machine().lower())
    return f"{sys.platform}-{arch}"


def copy_runtime(source, destination):
    # PBS ships internal interpreter/library aliases. Dereference only regular
    # files inside this runtime; external links and directory cycles are refused.
    source = source.resolve(strict=True)
    for entry in source.rglob("*"):
        resolved = entry.resolve(strict=True)
        if not resolved.is_relative_to(source):
            raise ValueError(f"runtime link escapes its source: {entry.name}")
        if entry.is_symlink() and not resolved.is_file():
            raise ValueError("runtime directory symlinks are not supported")
        if not resolved.is_file() and not resolved.is_dir():
            raise ValueError("runtime contains a special file")
    shutil.copytree(source, destination, symlinks=False)


def downloaded_runtime(managed, version):
    # uv also creates a major.minor alias. On Windows that alias can be a
    # directory junction, which Python 3.11 does not report as a symlink.
    candidates = [p for p in managed.glob(f"cpython-{version}-*") if p.is_dir()]
    if len(candidates) != 1 or not candidates[0].resolve().is_relative_to(managed.resolve()):
        names = sorted(p.name for p in managed.iterdir())
        raise ValueError(f"expected one CPython {version} runtime; found entries: {names}")
    return candidates[0].resolve()


def prune_foreign_launchers(runtime, target):
    # These wheel resources generate ARM64 console launchers; the x64 runtime
    # never uses them. NSIS extraction omits them on the accepted x64 host.
    # Remove them before hashing, preserving every native launcher and license.
    if target != "win32-x64":
        return []
    removed = []
    for relative in (
        "Lib/site-packages/pip/_vendor/distlib/t64-arm.exe",
        "Lib/site-packages/pip/_vendor/distlib/w64-arm.exe",
        "Lib/site-packages/setuptools/cli-arm64.exe",
        "Lib/site-packages/setuptools/gui-arm64.exe",
    ):
        file = runtime / relative
        if file.is_file():
            file.unlink()
            removed.append(relative)
    return removed


def prepare(output, uv):
    config = json.loads((ROOT / "packaging/toolchain.json").read_text())
    target = native_target()
    if target not in config["targets"]:
        raise ValueError(f"unsupported release host: {target}")
    for name, expected in config["inputs"].items():
        if digest(ROOT / name) != expected:
            raise ValueError(f"release dependency input changed; regenerate locks: {name}")
    lock = ROOT / f"packaging/locks/{target}.txt"
    if digest(lock) != config["targets"][target]["lockSha256"]:
        raise ValueError("release lock digest mismatch; regenerate toolchain metadata")
    actual = subprocess.check_output([uv, "--version"], text=True).strip()
    if actual.split()[:2] != ["uv", config["uv"]]:
        raise ValueError(f"requires uv {config['uv']}, found {actual}")
    output = output.absolute()
    if output.exists() or output.is_symlink():
        raise ValueError("runtime output must be a new directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".runtime-build-", dir=output.parent) as temporary:
        work = Path(temporary)
        managed = work / "managed"
        env = {**os.environ, "UV_CACHE_DIR": str(work / "cache"), "UV_PYTHON_INSTALL_DIR": str(managed),
               "UV_NO_CONFIG": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}
        for key in ("PYTHONPATH", "PYTHONHOME", "UV_PYTHON_DOWNLOADS_JSON_URL", "UV_PYTHON_INSTALL_MIRROR"):
            env.pop(key, None)
        subprocess.run([uv, "python", "install", config["python"], "--install-dir", str(managed),
                        "--no-bin", "--no-registry", "--no-config"], env=env, check=True)
        runtime = work / "runtime"
        copy_runtime(downloaded_runtime(managed, config["python"]), runtime)
        relative = "python.exe" if sys.platform == "win32" else "bin/python3"
        interpreter = runtime / relative
        # Install only wheels matching the checked-in hash lock. Never execute
        # package build hooks or copy a developer venv into the release.
        subprocess.run([uv, "pip", "install", "--python", str(interpreter), "--require-hashes",
                        "--only-binary", ":all:", "--no-config", "--break-system-packages", "--index-url", "https://pypi.org/simple",
                        "--link-mode", "copy", "-r", str(lock)], env=env, check=True)
        for cache in list(runtime.rglob("__pycache__")):
            shutil.rmtree(cache)
        removed_launchers = prune_foreign_launchers(runtime, target)
        # Keep package license files; add a machine-readable dependency inventory.
        code = "import importlib.metadata as m,json; print(json.dumps(sorted([{'name':d.metadata['Name'],'version':d.version,'license':d.metadata.get('License-Expression') or d.metadata.get('License','')} for d in m.distributions()],key=lambda d:d['name'].lower()),indent=2))"
        dependencies = subprocess.check_output([str(interpreter), "-I", "-B", "-c", code], env=env, text=True)
        (runtime / "DEPENDENCIES.json").write_text(dependencies, encoding="utf-8")
        manifest = {"format": 1, "platform": sys.platform, "arch": target.rsplit("-", 1)[1], "python": relative,
                    "python_version": config["python"], "provenance": {"builder": actual,
                    "source": "https://github.com/astral-sh/python-build-standalone",
                    "uv_source": f"https://github.com/astral-sh/uv/tree/{config['uv']}",
                    "lock_sha256": digest(lock), "excluded_foreign_launchers": removed_launchers}, "files": inventory(runtime)}
        (runtime / "RUNTIME.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        verify(runtime, execute=True, target_platform=sys.platform, target_arch=manifest["arch"])
        runtime.rename(output)
    # A second execution after moving is the actual relocation check.
    try:
        verify(output, execute=True, target_platform=sys.platform, target_arch=manifest["arch"])
    except Exception:
        shutil.rmtree(output)
        raise
    print(f"Verified native runtime: {output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / ".release-work/python")
    parser.add_argument("--uv", default="uv")
    args = parser.parse_args()
    try:
        prepare(args.output, args.uv)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Runtime preparation failed: {exc}\n")


if __name__ == "__main__":
    main()
