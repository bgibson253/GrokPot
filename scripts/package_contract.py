"""Offline manifest/descriptor integration for the signed package CLI."""
import copy
import json
from pathlib import Path
import yaml

from jsonschema import Draft202012Validator
from tool_lint import lint, parse_frontmatter

SCHEMAS = Path(__file__).resolve().parent.parent / "schemas"


def validate_manifest(manifest):
    schema = json.loads((SCHEMAS / "skill-package.schema.json").read_text())
    permissions = json.loads((SCHEMAS / "tool-manifest.schema.json").read_text())["$defs"]["permissions"]
    # Resolve the single shared reference locally; validation never fetches schemas.
    schema = copy.deepcopy(schema)
    schema["properties"]["package"]["properties"]["permissions"] = permissions
    Draft202012Validator.check_schema(schema)
    errors = sorted(Draft202012Validator(schema).iter_errors(manifest), key=lambda e: str(list(e.path)))
    if errors:
        # Never echo arbitrary package/config values, which might contain secrets.
        raise ValueError("package manifest schema mismatch at " + ".".join(map(str, errors[0].path)))


def validate_payload(manifest, payload):
    validate_manifest(manifest)
    package = manifest["package"]
    descriptor = "TOOL.md" if package["kind"] == "tool" else "SKILL.md"
    opposite = "SKILL.md" if descriptor == "TOOL.md" else "TOOL.md"
    if descriptor not in payload or opposite in payload:
        raise ValueError("package must contain exactly its declared root descriptor")
    try:
        data = parse_frontmatter(payload[descriptor].decode("utf-8"))
    except (ValueError, UnicodeError, yaml.YAMLError, RecursionError) as exc:
        raise ValueError("invalid package descriptor front matter") from exc
    if data.get("name") != package["slug"]:
        raise ValueError("package slug differs from the descriptor name")
    if descriptor == "TOOL.md":
        if not isinstance(data.get("kind"), str) or data["kind"] not in {"http", "script"}:
            raise ValueError("TOOL.md requires a supported runtime kind")
        if data.get("permissions") != package["permissions"]:
            raise ValueError("TOOL.md permissions differ from signed package permissions")
        errors, _ = lint(data, strict=True)
        if errors:
            raise ValueError("TOOL.md configuration violates declared permissions: " + "; ".join(errors))
