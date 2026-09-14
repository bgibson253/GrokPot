from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import warnings
import zipfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from agentdesk import config
from agentdesk.models import Agent, AppMeta, Project
from agentdesk.release_seed import (
    ARCHIVE_ENTRIES,
    DATABASE_ENTRY,
    INVENTORY_ENTRY,
    MANIFEST_ENTRY,
    SeedError,
    SeedPathError,
    generate_archive,
    inventory_archive,
    main,
    restore_archive,
    verify_archive,
)


@pytest.fixture()
def clean_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Generate while proving configuration/live-data helpers are never called."""

    configured_data = tmp_path / "configured-data-must-not-be-created"
    monkeypatch.setenv("AGENTDESK_DATA_DIR", str(configured_data))

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("clean-seed generation consulted GrokPot configuration")

    monkeypatch.setattr(config, "data_dir", forbidden)
    monkeypatch.setattr(config, "load_settings", forbidden)
    monkeypatch.setattr(config, "get_settings", forbidden)
    archive = tmp_path / "clean.zip"
    generate_archive(archive)
    assert not configured_data.exists()
    return archive


def _read_entries(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path, "r") as archive:
        return {info.filename: archive.read(info) for info in archive.infolist()}


def _write_entries(path: Path, entries: list[tuple[str, bytes]]) -> None:
    path.unlink(missing_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries:
            archive.writestr(name, content)


def _canonical_json(value: object) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def _update_manifest_descriptor(entries: dict[str, bytes], label: str, entry_name: str) -> None:
    manifest = json.loads(entries[MANIFEST_ENTRY])
    manifest[label]["size_bytes"] = len(entries[entry_name])
    manifest[label]["sha256"] = hashlib.sha256(entries[entry_name]).hexdigest()
    entries[MANIFEST_ENTRY] = _canonical_json(manifest)


def _mutate_database(
    archive_path: Path,
    work_dir: Path,
    mutate: Callable[[Session], None],
) -> None:
    entries = _read_entries(archive_path)
    database = work_dir / "mutated.db"
    database.write_bytes(entries[DATABASE_ENTRY])
    engine = create_engine(f"sqlite:///{database}", future=True)
    try:
        with Session(engine) as session, session.begin():
            mutate(session)
    finally:
        engine.dispose()
    database_raw = database.read_bytes()
    entries[DATABASE_ENTRY] = database_raw
    _update_manifest_descriptor(entries, "database", DATABASE_ENTRY)
    _write_entries(archive_path, [(name, entries[name]) for name in sorted(ARCHIVE_ENTRIES)])


def test_generate_verify_inventory_and_restore_exact_clean_state(
    clean_archive: Path,
    tmp_path: Path,
) -> None:
    verified = verify_archive(clean_archive)
    inventory = inventory_archive(clean_archive)

    assert verified["ok"] is True
    assert verified["inventory"] == inventory
    assert inventory["projects"] == 0
    assert inventory["agents"] == [
        {"kind": "administrator", "name": "Administrator"},
        {"kind": "concierge", "name": "Concierge"},
    ]
    assert inventory["table_row_counts"]["agents"] == 2
    assert all(
        count == 0
        for table, count in inventory["table_row_counts"].items()
        if table != "agents"
    )

    restored = tmp_path / "restored" / "agentdesk.db"
    restored.parent.mkdir()
    result = restore_archive(clean_archive, restored)
    assert result["inventory"] == inventory
    if os.name == "posix":
        assert stat_mode(restored) == 0o600
    else:
        # Windows chmod controls the read-only flag, not POSIX permission bits.
        assert os.access(restored, os.R_OK | os.W_OK)
    assert not restored.with_name(restored.name + "-wal").exists()
    assert not restored.with_name(restored.name + "-shm").exists()
    with sqlite3.connect(restored) as connection:
        assert connection.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 0
        assert connection.execute("SELECT name, kind FROM agents ORDER BY name").fetchall() == [
            ("Administrator", "administrator"),
            ("Concierge", "concierge"),
        ]


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_generate_and_restore_refuse_overwrite(clean_archive: Path, tmp_path: Path) -> None:
    existing_archive = tmp_path / "existing.zip"
    existing_archive.write_bytes(b"sentinel archive")
    with pytest.raises(SeedPathError, match="refusing to overwrite"):
        generate_archive(existing_archive)
    assert existing_archive.read_bytes() == b"sentinel archive"

    existing_database = tmp_path / "existing.db"
    existing_database.write_bytes(b"sentinel database")
    with pytest.raises(SeedPathError, match="refusing to overwrite"):
        restore_archive(clean_archive, existing_database)
    assert existing_database.read_bytes() == b"sentinel database"


def test_paths_must_be_absolute_and_cannot_target_live_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SeedPathError, match="absolute"):
        generate_archive("relative.zip")

    live_target = Path.home() / ".agentdesk" / "forbidden-clean-seed.zip"
    with pytest.raises(SeedPathError, match="protected live"):
        generate_archive(live_target)

    configured_live = tmp_path / "configured-live"
    monkeypatch.setenv("AGENTDESK_DATA_DIR", str(configured_live))
    with pytest.raises(SeedPathError, match="protected live"):
        generate_archive(configured_live / "forbidden-clean-seed.zip")


def test_symlink_cannot_alias_live_data(tmp_path: Path) -> None:
    alias = tmp_path / "live-alias"
    try:
        alias.symlink_to(Path.home() / ".agentdesk", target_is_directory=True)
    except OSError:
        pytest.skip("host does not permit symlink creation")
    with pytest.raises(SeedPathError, match="protected live"):
        generate_archive(alias / "forbidden-clean-seed.zip")


@pytest.mark.parametrize("extra_name", ["../escape", "notes.txt"])
def test_rejects_traversal_and_unexpected_entries(
    clean_archive: Path,
    extra_name: str,
) -> None:
    entries = _read_entries(clean_archive)
    _write_entries(
        clean_archive,
        [(name, entries[name]) for name in sorted(ARCHIVE_ENTRIES)] + [(extra_name, b"bad")],
    )
    with pytest.raises(SeedError, match="traversal|entry set mismatch"):
        verify_archive(clean_archive)


def test_rejects_duplicate_entries(clean_archive: Path) -> None:
    entries = _read_entries(clean_archive)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        _write_entries(
            clean_archive,
            [(name, entries[name]) for name in sorted(ARCHIVE_ENTRIES)]
            + [(MANIFEST_ENTRY, entries[MANIFEST_ENTRY])],
        )
    with pytest.raises(SeedError, match="duplicate entries"):
        verify_archive(clean_archive)


def test_rejects_payload_tampering_before_sqlite_inspection(clean_archive: Path) -> None:
    entries = _read_entries(clean_archive)
    database = bytearray(entries[DATABASE_ENTRY])
    database[-1] ^= 0xFF
    entries[DATABASE_ENTRY] = bytes(database)
    _write_entries(clean_archive, [(name, entries[name]) for name in sorted(ARCHIVE_ENTRIES)])
    with pytest.raises(SeedError, match="database checksum"):
        verify_archive(clean_archive)


def test_rejects_appended_database_bytes_with_recomputed_checksum(clean_archive: Path) -> None:
    entries = _read_entries(clean_archive)
    entries[DATABASE_ENTRY] += b"hidden copied content"
    _update_manifest_descriptor(entries, "database", DATABASE_ENTRY)
    _write_entries(clean_archive, [(name, entries[name]) for name in sorted(ARCHIVE_ENTRIES)])
    with pytest.raises(SeedError, match="outside its SQLite page range"):
        verify_archive(clean_archive)


def test_rejects_boolean_inventory_count_with_recomputed_checksum(clean_archive: Path) -> None:
    entries = _read_entries(clean_archive)
    inventory = json.loads(entries[INVENTORY_ENTRY])
    inventory["projects"] = False
    entries[INVENTORY_ENTRY] = _canonical_json(inventory)
    _update_manifest_descriptor(entries, "inventory", INVENTORY_ENTRY)
    _write_entries(clean_archive, [(name, entries[name]) for name in sorted(ARCHIVE_ENTRIES)])
    with pytest.raises(SeedError, match="inventory projects must be an integer"):
        verify_archive(clean_archive)


def test_rejects_duplicate_manifest_json_keys(clean_archive: Path) -> None:
    entries = _read_entries(clean_archive)
    entries[MANIFEST_ENTRY] = b'{"format":"one","format":"two"}'
    _write_entries(clean_archive, [(name, entries[name]) for name in sorted(ARCHIVE_ENTRIES)])
    with pytest.raises(SeedError, match="duplicate JSON key"):
        verify_archive(clean_archive)


def test_rejects_extra_agent_even_with_recomputed_payload_checksum(
    clean_archive: Path,
    tmp_path: Path,
) -> None:
    _mutate_database(clean_archive, tmp_path, lambda session: session.add(Agent(name="Intruder")))
    with pytest.raises(SeedError, match="exactly two agents"):
        verify_archive(clean_archive)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda session: session.add(Project(name="Copied project")), "zero projects"),
        (
            lambda session: session.add(
                AppMeta(key="copied", value="user content", created_at=datetime(2026, 1, 1))
            ),
            "unrelated persisted rows",
        ),
    ],
)
def test_rejects_project_and_unrelated_row_contamination(
    clean_archive: Path,
    tmp_path: Path,
    mutation: Callable[[Session], None],
    message: str,
) -> None:
    _mutate_database(clean_archive, tmp_path, mutation)
    with pytest.raises(SeedError, match=message):
        verify_archive(clean_archive)


def test_invalid_archive_leaves_no_partial_restore(
    clean_archive: Path,
    tmp_path: Path,
) -> None:
    entries = _read_entries(clean_archive)
    entries[INVENTORY_ENTRY] += b"tamper"
    _write_entries(clean_archive, [(name, entries[name]) for name in sorted(ARCHIVE_ENTRIES)])
    destination = tmp_path / "must-not-exist.db"
    with pytest.raises(SeedError, match="inventory.*JSON|inventory checksum"):
        restore_archive(clean_archive, destination)
    assert not destination.exists()
    assert not list(tmp_path.glob(".agentdesk-seed-restore-*"))


def test_cli_reports_safe_failure_as_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["verify", "--archive", "relative.zip"]) == 2
    error = json.loads(capsys.readouterr().err)
    assert error["ok"] is False
    assert "absolute" in error["error"]
