#!/usr/bin/env python3
"""Static permission lint for explicitly supplied TOOL.md/tooldoc paths; no runtime execution."""
from __future__ import annotations
import argparse
import fnmatch
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
import yaml
from jsonschema import Draft202012Validator

SCHEMA = Path(__file__).resolve().parent.parent / "schemas/tool-manifest.schema.json"

class UniqueLoader(yaml.SafeLoader):
    pass

def unique_mapping(loader, node, deep=False):
    result = {}
    for k, v in node.value:
        key = loader.construct_object(k, deep=deep)
        if not isinstance(key, str) or key in result:
            raise ValueError("front matter contains a duplicate or non-string key")
        result[key] = loader.construct_object(v, deep=deep)
    return result

UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)

def frontmatter(path):
    return parse_frontmatter(path.read_text(encoding="utf-8"))

def parse_frontmatter(text):
    text = text.replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return {}
    boundary = re.search(r"^---\s*$", text[4:], re.MULTILINE)
    if boundary is None:
        raise ValueError("unterminated front matter")
    header = text[4:][:boundary.start()]
    data = yaml.load(header, Loader=UniqueLoader)
    if not isinstance(data, dict):
        raise ValueError("front matter must be a mapping")
    return data

def permission_errors(value):
    schema = json.loads(SCHEMA.read_text())
    validator = Draft202012Validator({"$ref": "#/$defs/permissions", "$defs": schema["$defs"]})
    # jsonschema messages contain rejected values, including accidentally pasted
    # credentials. Only paths and the failed schema rule belong in diagnostics.
    errors = ["permissions" + ("." + ".".join(map(str, e.path)) if e.path else "")
              + ": invalid declaration (" + str(e.validator) + ")"
              for e in sorted(validator.iter_errors(value), key=lambda e: str(list(e.path)))]
    if errors:
        return errors
    for mount in value["fs"]:
        if mount.startswith("ro:") and ("//" in mount[3:] or mount.endswith("/") or any(p in {".", ".."} for p in mount[3:].split("/"))):
            errors.append("permissions.fs: mounts must be normalized absolute paths")
    for host in value["network"] if isinstance(value["network"], list) else []:
        if ".." in host or any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
                              for label in host.removeprefix("*.").split(".")):
            errors.append("permissions.network: invalid host declaration")
    return errors

def strings(value, prefix="config", depth=0):
    if depth > 30:
        raise ValueError("configuration nesting exceeds 30 levels")
    if isinstance(value, str):
        yield prefix, value
    elif isinstance(value, dict):
        # Configuration keys are arbitrary input too: a pasted credential can
        # occur in a key as well as a value. Identify its position, never echo it.
        for index, item in enumerate(value.values()):
            yield from strings(item, f"{prefix}[field {index}]", depth + 1)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from strings(item, f"{prefix}[{i}]", depth + 1)

def lint(data, strict=False):
    if "permissions" not in data:
        return (["permissions: missing declaration"] if strict else []), ["legacy declaration: permissions not specified; runtime approval policy is Backend-owned"]
    errors = permission_errors(data["permissions"])
    if errors:
        return errors, []
    p = data["permissions"]
    for field, value in strings(data.get("config", {})):
        for url in re.findall(r"https?://[^\s\"'<>]+", value):
            try:
                host = urlsplit(url).hostname
            except ValueError:
                host = None
            allowed = p["network"] != "none" and host and any(fnmatch.fnmatchcase(host, h) for h in p["network"])
            if not allowed:
                errors.append(f"{field}: URL host is undeclared in permissions.network")
        for kind, name in re.findall(r"\$(ENV|SETTING):([A-Za-z_][A-Za-z0-9_]*)", value):
            declaration = "env" if kind == "ENV" else "secrets"
            if name not in p[declaration]:
                errors.append(f"{field}: {kind} reference is undeclared in permissions.{declaration}")
    return errors, []

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--strict", action="store_true", help="Missing permissions are errors (use on new tool examples)")
    args = parser.parse_args(argv)
    errors = warnings = checked = 0
    for root in args.paths:
        paths = sorted(root.rglob("*.md")) if root.is_dir() else [root]
        for path in paths:
            try:
                if path.is_symlink():
                    raise ValueError("symlinks are not permitted")
                data = frontmatter(path)
                if path.name != "TOOL.md" and not ({"name", "kind"} <= set(data)):
                    continue
                checked += 1
                bad, notes = lint(data, args.strict)
                for msg in bad:
                    print(f"FAIL {path}: {msg}")
                for msg in notes:
                    print(f"WARN {path}: {msg}")
                errors += len(bad)
                warnings += len(notes)
            except (OSError, ValueError, yaml.YAMLError, RecursionError) as exc:
                print(f"FAIL {path}: invalid or unreadable tool declaration ({type(exc).__name__})")
                errors += 1
    print(f"Tool lint: {checked} declarations, {errors} errors, {warnings} legacy warnings")
    return int(bool(errors))

if __name__ == "__main__":
    sys.exit(main())
