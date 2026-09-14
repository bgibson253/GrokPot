"""Ordered, atomic SQLite upgrades with a consistent pre-DDL backup."""
from __future__ import annotations
import sqlite3
from pathlib import Path
from typing import Callable
from sqlalchemy.engine import Connection, Engine

SCHEMA_VERSION = 4

def baseline(conn: Connection) -> None:
    from . import db
    from .models import Base
    db.migrate_columns(conn)
    Base.metadata.create_all(conn)

def reliability(conn: Connection) -> None:
    baseline(conn)
    from .models import Base
    for table in Base.metadata.sorted_tables:
        for index in table.indexes:
            index.create(conn, checkfirst=True)

def agent_hierarchy_and_task_origin(conn: Connection) -> None:
    """Upgrade existing roadmap databases for the integrated agent UX fields."""
    baseline(conn)

MIGRATIONS: tuple[tuple[int, Callable[[Connection], None]], ...] = (
    (1, baseline), (2, reliability), (3, agent_hierarchy_and_task_origin), (4, baseline),
)

def upgrade(engine: Engine) -> int:
    with engine.connect() as conn:
        version = int(conn.exec_driver_sql("PRAGMA user_version").scalar_one())
        conn.rollback()
        if version > SCHEMA_VERSION:
            raise RuntimeError("Database is newer than this application")
        if version == SCHEMA_VERSION:
            return version
        path = engine.url.database
        # SQLite backup includes committed WAL pages; file copying would not.
        if path and path != ":memory:" and Path(path).stat().st_size:
            destination = Path(str(path) + f".bak-{version}")
            if destination.exists():
                from uuid import uuid4
                destination = destination.with_name(destination.name + "-" + uuid4().hex)
            destination.touch(mode=0o600, exist_ok=False)
            try:
                with sqlite3.connect(str(destination)) as backup:
                    conn.connection.driver_connection.backup(backup)
            except BaseException:
                destination.unlink(missing_ok=True)
                raise
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            for number, migrate in MIGRATIONS:
                if number > version:
                    migrate(conn)
                    conn.exec_driver_sql(f"PRAGMA user_version={number}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return SCHEMA_VERSION
