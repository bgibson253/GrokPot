"""Generate and safely inspect the synthetic GrokPot clean-release seed.

The archive is intentionally independent of :mod:`agentdesk.config`: no command
uses the configured data directory, settings file, or an existing database.  All
user-visible paths are required CLI arguments and must be absolute.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import migrations
from .models import Agent, Base

ARCHIVE_FORMAT = "agentdesk-clean-seed"
INVENTORY_FORMAT = "agentdesk-clean-seed-inventory"
FORMAT_VERSION = 1

MANIFEST_ENTRY = "manifest.json"
INVENTORY_ENTRY = "inventory.json"
DATABASE_ENTRY = "agentdesk.db"
ARCHIVE_ENTRIES = frozenset({MANIFEST_ENTRY, INVENTORY_ENTRY, DATABASE_ENTRY})

MAX_MANIFEST_BYTES = 64 * 1024
MAX_INVENTORY_BYTES = 256 * 1024
MAX_DATABASE_BYTES = 128 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class SeedError(RuntimeError):
    """The archive, database, or requested operation is unsafe or invalid."""


class SeedPathError(SeedError):
    """A path was implicit or targeted protected live GrokPot data."""


@dataclass(frozen=True)
class _ValidatedSeed:
    manifest: dict[str, Any]
    inventory: dict[str, Any]
    database_path: Path


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _absolute_safe_path(value: str | os.PathLike[str], *, label: str) -> Path:
    """Resolve ``value`` without reading it and reject the live data tree.

    ``~/.agentdesk/workspaces`` is an explicit exception: GrokPot's prepared
    project workspaces and their disposable test paths live there, but the live
    settings/database and sibling runtime directories remain protected. Resolving
    first also catches ``..`` aliases and existing symlinks aimed back at live data.
    """

    raw = Path(value).expanduser()
    if not raw.is_absolute():
        raise SeedPathError(f"{label} must be an explicit absolute path")
    resolved = raw.resolve(strict=False)
    protected_roots = {(Path.home() / ".agentdesk").resolve(strict=False)}
    configured_root = os.environ.get("AGENTDESK_DATA_DIR")
    if configured_root:
        protected_roots.add(Path(configured_root).expanduser().resolve(strict=False))
    for live_root in protected_roots:
        workspace_root = (live_root / "workspaces").resolve(strict=False)
        if _is_relative_to(resolved, live_root) and not _is_relative_to(resolved, workspace_root):
            raise SeedPathError(f"{label} targets protected live GrokPot data")
    return resolved


def _existing_archive(value: str | os.PathLike[str]) -> Path:
    path = _absolute_safe_path(value, label="archive")
    if not path.is_file():
        raise SeedPathError("archive must name an existing regular file")
    return path


def _new_output(value: str | os.PathLike[str], *, label: str) -> Path:
    raw = Path(value).expanduser()
    if os.path.lexists(raw):
        raise SeedPathError(f"{label} already exists; refusing to overwrite it")
    path = _absolute_safe_path(value, label=label)
    parent = _absolute_safe_path(path.parent, label=f"{label} parent")
    if not parent.is_dir():
        raise SeedPathError(f"{label} parent must be an existing directory")
    return path


def _json_bytes(value: Mapping[str, Any]) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("utf-8")


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json_no_duplicates(raw: bytes, *, label: str) -> dict[str, Any]:
    def object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise SeedError(f"{label} contains duplicate JSON key {key!r}")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=object_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SeedError(f"{label} is not valid UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise SeedError(f"{label} must be a JSON object")
    return value


def _exact_keys(value: Mapping[str, Any], expected: set[str], *, label: str) -> None:
    actual = set(value)
    if actual != expected:
        missing = sorted(expected - actual)
        unexpected = sorted(actual - expected)
        raise SeedError(f"{label} keys mismatch (missing={missing}, unexpected={unexpected})")


def _validate_manifest(manifest: dict[str, Any]) -> None:
    _exact_keys(
        manifest,
        {"format", "version", "created_at", "database", "inventory"},
        label="manifest",
    )
    if manifest["format"] != ARCHIVE_FORMAT or manifest["version"] != FORMAT_VERSION:
        raise SeedError("unsupported clean-seed manifest format or version")
    if not isinstance(manifest["version"], int) or isinstance(manifest["version"], bool):
        raise SeedError("manifest version must be an integer")
    try:
        created = datetime.fromisoformat(str(manifest["created_at"]))
    except ValueError as exc:
        raise SeedError("manifest created_at must be ISO-8601") from exc
    if created.tzinfo is None or created.utcoffset() is None:
        raise SeedError("manifest created_at must include a UTC offset")

    for label, entry, expected_path in (
        ("database", manifest["database"], DATABASE_ENTRY),
        ("inventory", manifest["inventory"], INVENTORY_ENTRY),
    ):
        if not isinstance(entry, dict):
            raise SeedError(f"manifest {label} descriptor must be an object")
        _exact_keys(entry, {"path", "sha256", "size_bytes"}, label=f"manifest {label}")
        if entry["path"] != expected_path:
            raise SeedError(f"manifest {label} path must be {expected_path!r}")
        if not isinstance(entry["sha256"], str) or not _SHA256_RE.fullmatch(entry["sha256"]):
            raise SeedError(f"manifest {label} sha256 is invalid")
        if (
            not isinstance(entry["size_bytes"], int)
            or isinstance(entry["size_bytes"], bool)
            or entry["size_bytes"] < 0
        ):
            raise SeedError(f"manifest {label} size_bytes is invalid")


def _member_limit(name: str) -> int:
    return {
        MANIFEST_ENTRY: MAX_MANIFEST_BYTES,
        INVENTORY_ENTRY: MAX_INVENTORY_BYTES,
        DATABASE_ENTRY: MAX_DATABASE_BYTES,
    }[name]


def _validate_members(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    if archive.comment:
        raise SeedError("archive comments are not permitted")
    infos = archive.infolist()
    names = [info.filename for info in infos]
    if len(names) != len(set(names)):
        raise SeedError("archive contains duplicate entries")
    for info in infos:
        path = PurePosixPath(info.filename)
        if path.is_absolute() or ".." in path.parts or "\\" in info.filename:
            raise SeedError(f"archive contains unsafe traversal entry {info.filename!r}")
        if info.is_dir():
            raise SeedError("archive directories are not permitted")
        mode = info.external_attr >> 16
        if mode and stat.S_IFMT(mode) not in {0, stat.S_IFREG}:
            raise SeedError("archive non-regular entries are not permitted")
        if info.flag_bits & 0x1:
            raise SeedError("encrypted archive entries are not permitted")
        if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
            raise SeedError("unsupported archive compression method")
        if info.extra or info.comment:
            raise SeedError("archive entry metadata is not permitted")
        if info.filename in ARCHIVE_ENTRIES and info.file_size > _member_limit(info.filename):
            raise SeedError(f"archive entry {info.filename!r} exceeds its size limit")
    actual = set(names)
    if actual != ARCHIVE_ENTRIES:
        raise SeedError(
            "archive entry set mismatch "
            f"(missing={sorted(ARCHIVE_ENTRIES - actual)}, unexpected={sorted(actual - ARCHIVE_ENTRIES)})"
        )
    return {info.filename: info for info in infos}


def _read_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    limit = _member_limit(info.filename)
    with archive.open(info, "r") as source:
        value = source.read(limit + 1)
    if len(value) > limit or len(value) != info.file_size:
        raise SeedError(f"archive entry {info.filename!r} has an invalid expanded size")
    return value


def _copy_database_member(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    destination: Path,
) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    with archive.open(info, "r") as source, destination.open("xb") as output:
        while chunk := source.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_DATABASE_BYTES:
                raise SeedError("database entry exceeds its size limit")
            output.write(chunk)
            digest.update(chunk)
        output.flush()
        os.fsync(output.fileno())
    if total != info.file_size:
        raise SeedError("database entry expanded size does not match ZIP metadata")
    return total, digest.hexdigest()


def _quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _core_agent_expectations() -> dict[tuple[str, str], dict[str, Any]]:
    from .runtime.prompts import ADMINISTRATOR_SYSTEM, CONCIERGE_SYSTEM

    common = {
        "project_id": None,
        "model": "default",
        "effort": "",
        "status": "red",
        "status_detail": "Idle",
        "waiting_on_agent_id": None,
        "per_task_budget_usd": None,
        "per_task_budget_tokens": None,
        "last_error_json": None,
        "skills_json": "[]",
        "paused": 0,
        "paused_by_project": 0,
        "disabled_tools_json": "[]",
        "custom_tools_json": "[]",
    }
    return {
        ("Concierge", "concierge"): {
            **common,
            "role": "Main agent — the only agent the user talks to",
            "system_prompt": CONCIERGE_SYSTEM,
            "recommended_tier": "standard",
            "rationale": "Short conversational turns and routing; standard is plenty.",
        },
        ("Administrator", "administrator"): {
            **common,
            "role": "Plans projects, creates agents, assigns work",
            "system_prompt": ADMINISTRATOR_SYSTEM,
            "recommended_tier": "frontier",
            "rationale": "Owns all planning and architecture decisions.",
        },
    }


def _database_inventory(database: Path) -> dict[str, Any]:
    uri = database.resolve(strict=True).as_uri() + "?mode=ro&immutable=1"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise SeedError("database entry is not a readable SQLite database") from exc
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        integrity = [str(row[0]) for row in connection.execute("PRAGMA integrity_check")]
        if integrity != ["ok"]:
            raise SeedError(f"SQLite integrity check failed: {integrity[:3]}")
        if list(connection.execute("PRAGMA foreign_key_check")):
            raise SeedError("SQLite foreign-key check failed")
        if int(connection.execute("PRAGMA freelist_count").fetchone()[0]) != 0:
            raise SeedError("clean seed contains SQLite free pages from prior content")
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        if database.stat().st_size != page_size * page_count:
            raise SeedError("database contains bytes outside its SQLite page range")

        schema_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if schema_version != migrations.SCHEMA_VERSION:
            raise SeedError(
                f"database schema version {schema_version} does not match expected {migrations.SCHEMA_VERSION}"
            )

        schema_rows = list(
            connection.execute(
                "SELECT type, name FROM sqlite_schema "
                "WHERE name NOT LIKE 'sqlite_autoindex_%' ORDER BY type, name"
            )
        )
        views_or_triggers = [row["name"] for row in schema_rows if row["type"] in {"view", "trigger"}]
        if views_or_triggers:
            raise SeedError(f"database contains unexpected views/triggers: {views_or_triggers}")
        expected_tables = set(Base.metadata.tables)
        actual_tables = {row["name"] for row in schema_rows if row["type"] == "table"}
        application_tables = actual_tables - {"sqlite_sequence"}
        if application_tables != expected_tables:
            raise SeedError(
                "database table set mismatch "
                f"(missing={sorted(expected_tables - application_tables)}, "
                f"unexpected={sorted(application_tables - expected_tables)})"
            )
        if "sqlite_sequence" in actual_tables:
            sequence_count = int(connection.execute("SELECT COUNT(*) FROM sqlite_sequence").fetchone()[0])
            if sequence_count != 0:
                raise SeedError("clean seed contains SQLite sequence history")

        counts: dict[str, int] = {}
        for table_name in sorted(expected_tables):
            expected_columns = [column.name for column in Base.metadata.tables[table_name].columns]
            column_rows = list(connection.execute(f"PRAGMA table_info({_quote_identifier(table_name)})"))
            actual_columns = [str(row["name"]) for row in column_rows]
            if actual_columns != expected_columns:
                raise SeedError(f"database column set/order mismatch for table {table_name!r}")
            counts[table_name] = int(
                connection.execute(f"SELECT COUNT(*) FROM {_quote_identifier(table_name)}").fetchone()[0]
            )

        if counts.get("projects") != 0:
            raise SeedError("clean seed must contain zero projects")
        nonempty = {name: count for name, count in counts.items() if name != "agents" and count != 0}
        if nonempty:
            raise SeedError(f"clean seed contains unrelated persisted rows: {nonempty}")
        if counts.get("agents") != 2:
            raise SeedError("clean seed must contain exactly two agents")

        expectations = _core_agent_expectations()
        checked_columns = [
            "project_id",
            "role",
            "system_prompt",
            "model",
            "effort",
            "recommended_tier",
            "rationale",
            "status",
            "status_detail",
            "waiting_on_agent_id",
            "per_task_budget_usd",
            "per_task_budget_tokens",
            "last_error_json",
            "skills_json",
            "paused",
            "paused_by_project",
            "disabled_tools_json",
            "custom_tools_json",
        ]
        selected = ", ".join(_quote_identifier(name) for name in ["name", "kind", *checked_columns])
        actual_agents: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for row in connection.execute(f"SELECT {selected} FROM agents ORDER BY name"):
            key = (str(row["name"]), str(row["kind"]))
            expected = expectations.get(key)
            if expected is None or key in seen:
                raise SeedError(f"unexpected or duplicate agent {key!r}")
            seen.add(key)
            mismatched = [name for name in checked_columns if row[name] != expected[name]]
            if mismatched:
                raise SeedError(f"built-in agent {key[0]!r} has invalid fields: {mismatched}")
            actual_agents.append({"kind": key[1], "name": key[0]})
        if seen != set(expectations):
            raise SeedError(f"clean seed built-in agent set mismatch: {sorted(seen)}")

        return {
            "format": INVENTORY_FORMAT,
            "version": FORMAT_VERSION,
            "schema_version": schema_version,
            "projects": 0,
            "agents": actual_agents,
            "table_row_counts": counts,
        }
    except sqlite3.DatabaseError as exc:
        raise SeedError("database entry failed safe SQLite inspection") from exc
    finally:
        connection.close()


def _validate_inventory(value: dict[str, Any], actual: dict[str, Any]) -> None:
    _exact_keys(
        value,
        {"format", "version", "schema_version", "projects", "agents", "table_row_counts"},
        label="inventory",
    )
    for field in ("version", "schema_version", "projects"):
        if not isinstance(value[field], int) or isinstance(value[field], bool):
            raise SeedError(f"inventory {field} must be an integer")
    if not isinstance(value["table_row_counts"], dict) or any(
        not isinstance(count, int) or isinstance(count, bool)
        for count in value["table_row_counts"].values()
    ):
        raise SeedError("inventory table row counts must be integers")
    if value != actual:
        raise SeedError("published inventory does not exactly match database contents")


@contextlib.contextmanager
def _validated_archive(path_value: str | os.PathLike[str]) -> Iterator[_ValidatedSeed]:
    path = _existing_archive(path_value)
    try:
        archive = zipfile.ZipFile(path, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise SeedError("archive is not a readable ZIP file") from exc
    with archive:
        try:
            members = _validate_members(archive)
            manifest_raw = _read_member(archive, members[MANIFEST_ENTRY])
            inventory_raw = _read_member(archive, members[INVENTORY_ENTRY])
            manifest = _json_no_duplicates(manifest_raw, label="manifest")
            inventory = _json_no_duplicates(inventory_raw, label="inventory")
            _validate_manifest(manifest)

            if len(inventory_raw) != manifest["inventory"]["size_bytes"]:
                raise SeedError("inventory size does not match manifest")
            if _sha256_bytes(inventory_raw) != manifest["inventory"]["sha256"]:
                raise SeedError("inventory checksum does not match manifest")

            with tempfile.TemporaryDirectory(prefix="agentdesk-clean-seed-verify-") as temporary:
                database = Path(temporary) / DATABASE_ENTRY
                size, digest = _copy_database_member(archive, members[DATABASE_ENTRY], database)
                if size != manifest["database"]["size_bytes"]:
                    raise SeedError("database size does not match manifest")
                if digest != manifest["database"]["sha256"]:
                    raise SeedError("database checksum does not match manifest")
                actual_inventory = _database_inventory(database)
                _validate_inventory(inventory, actual_inventory)
                yield _ValidatedSeed(manifest, inventory, database)
        except (OSError, EOFError, RuntimeError, zipfile.BadZipFile) as exc:
            if isinstance(exc, SeedError):
                raise
            raise SeedError("archive could not be safely read") from exc


def _build_database(path: Path) -> None:
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False}, future=True)
    try:
        migrations.upgrade(engine)
        with Session(engine) as session, session.begin():
            for (name, kind), fields in _core_agent_expectations().items():
                session.add(Agent(name=name, kind=kind, **fields))
    finally:
        engine.dispose()
    path.chmod(0o600)


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (stat.S_IFREG | 0o600) << 16
    return info


def _write_archive(path: Path, database: Path, inventory: dict[str, Any]) -> None:
    inventory_raw = _json_bytes(inventory)
    manifest = {
        "format": ARCHIVE_FORMAT,
        "version": FORMAT_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "database": {
            "path": DATABASE_ENTRY,
            "sha256": _sha256_file(database),
            "size_bytes": database.stat().st_size,
        },
        "inventory": {
            "path": INVENTORY_ENTRY,
            "sha256": _sha256_bytes(inventory_raw),
            "size_bytes": len(inventory_raw),
        },
    }
    with zipfile.ZipFile(path, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        archive.writestr(_zip_info(MANIFEST_ENTRY), _json_bytes(manifest))
        archive.writestr(_zip_info(INVENTORY_ENTRY), inventory_raw)
        with database.open("rb") as source, archive.open(
            _zip_info(DATABASE_ENTRY), "w", force_zip64=True
        ) as output:
            shutil.copyfileobj(source, output, length=1024 * 1024)
    path.chmod(0o600)
    # Windows FlushFileBuffers requires a writable handle, even after the ZIP
    # writer has closed. Reopen without truncating the completed archive.
    with path.open("r+b") as written:
        os.fsync(written.fileno())


def _publish_new(source: Path, destination: Path) -> None:
    """Atomically publish a complete file without ever replacing a destination."""

    try:
        os.link(source, destination)
    except FileExistsError as exc:
        raise SeedPathError("destination appeared during publication; refusing to overwrite it") from exc
    except OSError as exc:
        raise SeedPathError(f"could not atomically publish destination: {exc}") from exc


def generate_archive(output: str | os.PathLike[str]) -> dict[str, Any]:
    """Generate a fresh synthetic archive at a new explicit absolute path."""

    destination = _new_output(output, label="output archive")
    try:
        with tempfile.TemporaryDirectory(
            prefix=".agentdesk-clean-seed-", dir=destination.parent
        ) as temporary:
            root = Path(temporary)
            database = root / DATABASE_ENTRY
            staged_archive = root / "archive.zip"
            _build_database(database)
            inventory = _database_inventory(database)
            _write_archive(staged_archive, database, inventory)
            # Verify the exact bytes that will be published, not only the source DB.
            with _validated_archive(staged_archive) as validated:
                result = {
                    "ok": True,
                    "manifest": validated.manifest,
                    "inventory": validated.inventory,
                }
            _publish_new(staged_archive, destination)
    except SeedError:
        raise
    except (OSError, SQLAlchemyError) as exc:
        raise SeedError(f"could not generate clean seed: {exc}") from exc
    return result


def verify_archive(archive: str | os.PathLike[str]) -> dict[str, Any]:
    """Return manifest and inventory only after strict cryptographic/semantic checks."""

    with _validated_archive(archive) as validated:
        return {
            "ok": True,
            "manifest": validated.manifest,
            "inventory": validated.inventory,
        }


def inventory_archive(archive: str | os.PathLike[str]) -> dict[str, Any]:
    """Return the verified inventory; an unverified inventory is never displayed."""

    with _validated_archive(archive) as validated:
        return dict(validated.inventory)


def restore_archive(
    archive: str | os.PathLike[str],
    output_database: str | os.PathLike[str],
) -> dict[str, Any]:
    """Restore to a new database path after full validation; never overwrite."""

    source_archive = _existing_archive(archive)
    destination = _new_output(output_database, label="output database")
    if source_archive == destination:
        raise SeedPathError("archive and output database paths must differ")
    # Validation happens before any file is created in the destination directory.
    try:
        with _validated_archive(source_archive) as validated:
            verified_inventory = dict(validated.inventory)
            fd, temporary_name = tempfile.mkstemp(
                prefix=".agentdesk-seed-restore-", dir=destination.parent
            )
            os.close(fd)
            staged = Path(temporary_name)
            try:
                with validated.database_path.open("rb") as source, staged.open("wb") as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
                    output.flush()
                    os.fsync(output.fileno())
                staged.chmod(0o600)
                # Defend against a changed source/temp file before publication.
                if _sha256_file(staged) != validated.manifest["database"]["sha256"]:
                    raise SeedError("staged restored database checksum changed unexpectedly")
                _database_inventory(staged)
                _publish_new(staged, destination)
            finally:
                staged.unlink(missing_ok=True)
    except SeedError:
        raise
    except OSError as exc:
        raise SeedError(f"could not restore clean seed: {exc}") from exc
    return {
        "ok": True,
        "output_database": str(destination),
        "inventory": verified_inventory,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    generate = subparsers.add_parser("generate", help="create a new synthetic clean-seed ZIP")
    generate.add_argument("--output", required=True, help="new absolute ZIP path")

    verify = subparsers.add_parser("verify", help="strictly verify a clean-seed ZIP")
    verify.add_argument("--archive", required=True, help="existing absolute ZIP path")

    inventory = subparsers.add_parser("inventory", help="print a verified clean-seed inventory")
    inventory.add_argument("--archive", required=True, help="existing absolute ZIP path")

    restore = subparsers.add_parser("restore", help="restore to a new SQLite database path")
    restore.add_argument("--archive", required=True, help="existing absolute ZIP path")
    restore.add_argument("--output-db", required=True, help="new absolute SQLite path")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "generate":
            result = generate_archive(args.output)
        elif args.command == "verify":
            result = verify_archive(args.archive)
        elif args.command == "inventory":
            result = inventory_archive(args.archive)
        else:
            result = restore_archive(args.archive, args.output_db)
    except SeedError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through the public main function
    raise SystemExit(main())
