"""SQLite engine/session management.

Everything here is plain synchronous SQLAlchemy 2.x. Async callers use
:func:`run_db`, which executes the callable in a worker thread via
``asyncio.to_thread`` so the event loop is never blocked. Session-bound
functions must return plain Python data (dicts/scalars), never live ORM
instances, because the session is closed when they return.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import Column

from . import config
from .models import Base

log = logging.getLogger("agentdesk.db")

T = TypeVar("T")

#: ``table -> {column: DDL fragment}``. Overrides for columns whose DDL cannot be
#: derived from the model (nothing needs one today; :func:`_missing_columns` covers
#: every mapped column automatically). ``create_all`` creates missing *tables* but
#: never adds columns to tables that already exist, so every column added after a
#: release has to be ALTERed in — that is what :func:`_migrate` does.
ADDED_COLUMNS: dict[str, dict[str, str]] = {}

_write_lock = threading.RLock()
_write_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agentdesk-writer")
_schema = {"version": 0, "ok": True, "error": None}

def schema_status() -> dict[str, Any]:
    return dict(_schema)

_engine: Engine | None = None
_SessionFactory: sessionmaker[Session] | None = None
_current_url: str | None = None


def init(url: str | None = None) -> Engine:
    """Create (or recreate) the engine and ensure the schema exists."""
    global _engine, _SessionFactory, _current_url
    target = url or f"sqlite:///{config.db_path()}"
    if _engine is not None and target == _current_url and _schema["ok"]:
        return _engine
    if _engine is not None:
        _engine.dispose()
    if target.startswith("sqlite:///"):
        Path(target[len("sqlite:///") :]).parent.mkdir(parents=True, exist_ok=True)
    _engine = create_engine(target, connect_args={"check_same_thread": False}, future=True)
    if _engine.dialect.name == "sqlite":
        event.listen(_engine, "connect", _sqlite_pragmas)
    _SessionFactory = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    _current_url = target
    from . import migrations
    try:
        version = migrations.upgrade(_engine)
        _schema.update(version=version, ok=True, error=None)
    except Exception as exc:
        _schema.update(ok=False, error=f"Schema upgrade failed ({type(exc).__name__}); restore the pre-upgrade backup or retry after fixing storage.")
        _SessionFactory = None
        raise
    ensure_fts(_engine)
    ensure_app_meta()
    return _engine


def _sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
    """WAL + a busy timeout (the UI reads while agents write) and real cascades.

    Every pooled connection needs these: ``foreign_keys`` is per-connection, and
    without it the ``ondelete="CASCADE"`` clauses in :mod:`agentdesk.models` are
    inert, leaving orphaned tasks/cron jobs/bindings behind after a delete.
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
    except Exception as exc:  # noqa: BLE001 - a locked-down file must not stop startup
        log.warning("could not apply sqlite pragmas: %s", exc)
    finally:
        cursor.close()


def _column_ddl(column: Column[Any]) -> str:
    """``ALTER TABLE … ADD COLUMN`` type/default fragment for a mapped column."""
    type_sql = column.type.compile(dialect=_engine.dialect) if _engine is not None else "TEXT"
    default = getattr(column.default, "arg", None) if column.default is not None else None
    if callable(default):  # e.g. ``default=utcnow`` — no static default to write
        default = None
    if default is None:
        return str(type_sql)
    if isinstance(default, bool):
        literal = "1" if default else "0"
    elif isinstance(default, (int, float)):
        literal = str(default)
    else:
        literal = "'" + str(default).replace("'", "''") + "'"
    suffix = " NOT NULL" if not column.nullable else ""
    return f"{type_sql} DEFAULT {literal}{suffix}"


def _missing_columns(table: str, existing: set[str]) -> dict[str, str]:
    """Mapped columns that the live table does not have yet, as DDL fragments."""
    overrides = ADDED_COLUMNS.get(table, {})
    model_table = Base.metadata.tables.get(table)
    out: dict[str, str] = {name: ddl for name, ddl in overrides.items() if name not in existing}
    if model_table is None:  # pragma: no cover - every table is mapped
        return out
    for column in model_table.columns:
        if column.name in existing or column.name in out or column.primary_key:
            continue
        out[column.name] = _column_ddl(column)
    return out


def _migrate(engine_: Engine) -> None:
    """Add columns that ``create_all`` cannot add to tables that already exist.

    Derived from the ORM metadata rather than a hand-kept list, so a column added
    to :mod:`agentdesk.models` upgrades an old database without a second edit here.
    """
    if engine_.dialect.name != "sqlite":  # pragma: no cover - sqlite is the only backend
        return
    with engine_.connect() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            migrate_columns(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def migrate_columns(conn: Any) -> None:
    for table in list(Base.metadata.tables) + [t for t in ADDED_COLUMNS if t not in Base.metadata.tables]:
        existing = {row[1] for row in conn.exec_driver_sql(f'PRAGMA table_info("{table}")')}
        if not existing:
            continue
        for column, ddl in _missing_columns(table, existing).items():
            conn.exec_driver_sql(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {ddl}')


# --------------------------------------------------------------------------- #
# Full-text search (v3 §1/§6)
# --------------------------------------------------------------------------- #

#: ``fts table -> (base table, indexed columns)``. Every one is an *external content*
#: FTS5 table (``content=`` + ``content_rowid=``), so the text lives once in the base
#: table and the index only stores the terms. FTS5 reads its own column names straight
#: out of the base table, so each name below must be a real column there.
FTS_INDEXES: dict[str, tuple[str, tuple[str, ...]]] = {
    "memory_fts": ("memories", ("content", "key", "tags")),
    "trace_fts": ("traces", ("content",)),
    "message_fts": ("messages", ("content",)),
    "skill_fts": ("skills", ("name", "description", "body")),
}

_fts_ok: bool | None = None
_fts_logged = False


def fts_available() -> bool:
    """Whether this SQLite build has FTS5 (detected once, then cached).

    ``store.search_*`` falls back to ``LIKE`` when it does not — a Python built
    against a stripped system SQLite is uncommon but real.
    """
    global _fts_ok, _fts_logged
    if _fts_ok is None:
        _fts_ok = _detect_fts5()
        if not _fts_ok and not _fts_logged:
            _fts_logged = True
            log.warning("this SQLite build has no FTS5 — search falls back to LIKE matching")
    return _fts_ok


def _detect_fts5() -> bool:
    import sqlite3

    try:
        connection = sqlite3.connect(":memory:")
    except Exception:  # pragma: no cover - sqlite3 is always importable
        return False
    try:
        options = {str(row[0]) for row in connection.execute("PRAGMA compile_options")}
        if "ENABLE_FTS5" not in options:
            # Not conclusive on every build, so still try the real thing.
            log.debug("ENABLE_FTS5 missing from compile_options; trying a create anyway")
        connection.execute("CREATE VIRTUAL TABLE _fts_probe USING fts5(x)")
        return True
    except Exception as exc:  # noqa: BLE001 - any failure means "no FTS5"
        log.debug("FTS5 probe failed: %s", exc)
        return False
    finally:
        connection.close()


def _fts_ddl(fts_table: str, base: str, columns: tuple[str, ...]) -> list[str]:
    """``CREATE VIRTUAL TABLE`` plus the three sync triggers, all ``IF NOT EXISTS``.

    Identifiers cannot be bound as parameters in DDL, so they are interpolated — every
    one of them comes from :data:`FTS_INDEXES` above, never from a request (hence the
    ``S608`` waivers).
    """
    column_list = ", ".join(columns)
    new_values = ", ".join(f"new.{name}" for name in columns)
    old_values = ", ".join(f"old.{name}" for name in columns)
    return [
        f"CREATE VIRTUAL TABLE IF NOT EXISTS {fts_table} USING fts5("  # noqa: S608
        f"{column_list}, content='{base}', content_rowid='id')",
        f"CREATE TRIGGER IF NOT EXISTS {fts_table}_ai AFTER INSERT ON {base} BEGIN "  # noqa: S608
        f"INSERT INTO {fts_table}(rowid, {column_list}) VALUES (new.id, {new_values}); END",
        f"CREATE TRIGGER IF NOT EXISTS {fts_table}_ad AFTER DELETE ON {base} BEGIN "  # noqa: S608
        f"INSERT INTO {fts_table}({fts_table}, rowid, {column_list}) "
        f"VALUES ('delete', old.id, {old_values}); END",
        f"CREATE TRIGGER IF NOT EXISTS {fts_table}_au AFTER UPDATE ON {base} BEGIN "  # noqa: S608
        f"INSERT INTO {fts_table}({fts_table}, rowid, {column_list}) "
        f"VALUES ('delete', old.id, {old_values}); "
        f"INSERT INTO {fts_table}(rowid, {column_list}) VALUES (new.id, {new_values}); END",
    ]


def ensure_fts(engine_: Engine) -> bool:
    """Create the FTS5 tables and their triggers if they are missing (idempotent).

    Separate from :func:`_migrate` because ``Base.metadata`` knows nothing about
    virtual tables: ``create_all`` will never make them and a diff against
    ``PRAGMA table_info`` would try to ALTER them.
    """
    if engine_.dialect.name != "sqlite" or not fts_available():
        return False
    ok = True
    for fts_table, (base, columns) in FTS_INDEXES.items():
        try:
            with engine_.begin() as conn:
                existing = {row[0] for row in conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name = ?",
                    (fts_table,),
                )}
                for statement in _fts_ddl(fts_table, base, columns):
                    conn.exec_driver_sql(statement)
                if not existing:
                    # Backfill rows that predate the index. Cheap on a fresh database
                    # and the only way an upgrade gets searchable history.
                    conn.exec_driver_sql(
                        f"INSERT INTO {fts_table}({fts_table}) VALUES ('rebuild')"  # noqa: S608
                    )
                    log.info("built full-text index %s over %s", fts_table, base)
        except Exception as exc:  # noqa: BLE001 - search is never worth failing startup
            ok = False
            log.warning("could not set up %s: %s", fts_table, exc)
    return ok


#: ``app_meta`` key: when usage tracking (v5.2) first existed in this database.
USAGE_TRACKING_KEY = "usage_tracking_since"


def ensure_app_meta() -> None:
    """Write the one-time facts an upgraded or fresh database needs (idempotent).

    Runs after ``create_all``/``_migrate`` so the table exists. The value is the floor
    for "idle since" on every row that predates tracking — see :class:`models.AppMeta`.
    """
    from .models import AppMeta, utcnow

    try:
        with session_scope() as session:
            if session.get(AppMeta, USAGE_TRACKING_KEY) is None:
                now = utcnow()
                session.add(AppMeta(key=USAGE_TRACKING_KEY, value=now.isoformat(), created_at=now))
                log.info("usage tracking starts at %s", now.isoformat())
    except Exception as exc:  # noqa: BLE001 - bookkeeping must not stop startup
        log.warning("could not write app_meta: %s", exc)


def engine() -> Engine:
    return _engine or init()


def reset() -> None:
    """Drop the engine (tests re-point the data dir between runs)."""
    global _engine, _SessionFactory, _current_url
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionFactory = None
    _current_url = None


@contextmanager
def session_scope(*, write: bool = True) -> Iterator[Session]:
    if _SessionFactory is None:
        init()
    assert _SessionFactory is not None
    if write:
        _write_lock.acquire()
    session = _SessionFactory()
    try:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
        yield session
        if not write and (session.new or session.dirty or session.deleted):
            raise RuntimeError("read-only session attempted a write")
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
        if write:
            _write_lock.release()


def with_session(fn: Callable[..., T], *args: Any, write: bool = True, **kwargs: Any) -> T:
    """Retry a complete database-only transaction, never a partially committed write."""
    for attempt in range(4):
        try:
            with session_scope(write=write) as session:
                return fn(session, *args, **kwargs)
        except OperationalError as exc:
            code = getattr(exc.orig, "sqlite_errorcode", None)
            if not (code is not None and code & 255 in {5, 6}) and not any(
                value in str(exc.orig).lower() for value in ("database is locked", "database table is locked")
            ):
                raise
            if attempt == 3:
                raise
            time.sleep((0.05, 0.1, 0.2)[attempt])
    raise AssertionError("unreachable")


async def run_db(fn: Callable[..., T], *args: Any, write: bool = True, **kwargs: Any) -> T:
    """Serialize writers; explicitly read-only calls retain concurrent WAL snapshots."""
    call = partial(with_session, fn, *args, write=write, **kwargs)
    if write:
        return await asyncio.get_running_loop().run_in_executor(_write_executor, call)
    return await asyncio.to_thread(call)
