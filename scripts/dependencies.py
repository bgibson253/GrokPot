#!/usr/bin/env python3
"""Check installed requirements without pip/network; used before reusing a venv."""
from importlib import metadata
from pathlib import Path
import sys

try:
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
except ImportError:
    from pip._vendor.packaging.requirements import Requirement
    from pip._vendor.packaging.utils import canonicalize_name


def requirements(path):
    return [Requirement(line.split("#", 1)[0].strip()) for line in Path(path).read_text().splitlines()
            if line.split("#", 1)[0].strip()]


def check(manifest, constraints=None):
    pending = [r for r in requirements(manifest) if not r.marker or r.marker.evaluate()]
    pins = {canonicalize_name(r.name): r for r in requirements(constraints)
            if not r.marker or r.marker.evaluate()} if constraints else {}
    visited, failures = {}, set()
    while pending:
        req = pending.pop()
        name = canonicalize_name(req.name)
        try:
            dist = metadata.distribution(req.name)
        except metadata.PackageNotFoundError:
            failures.add(f"Missing dependency: {req.name}")
            continue
        if not req.specifier.contains(dist.version, prereleases=True):
            failures.add(f"Dependency version mismatch: {req.name}")
        if name in pins and not pins[name].specifier.contains(dist.version, prereleases=True):
            failures.add(f"Pinned version mismatch: {req.name}")
        extras = set(req.extras) | {""}
        if extras <= visited.get(name, set()):
            continue
        visited.setdefault(name, set()).update(extras)
        for text in dist.requires or []:
            child = Requirement(text)
            if not child.marker or any(child.marker.evaluate({"extra": e}) for e in extras):
                pending.append(child)
    for failure in sorted(failures):
        print(failure)
    if not failures:
        print(f"Installed Python dependencies satisfy {len(visited)} packages; no install needed.")
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(check(*sys.argv[1:]))
