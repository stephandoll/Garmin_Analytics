"""Schema introspection for the Garmin warehouse.

The upstream `garmin-health-data` tool owns the warehouse schema (38
tables across User, Activities, Sleep, Health time-series, Training,
Records, Cycle tracking). Versions add tables over time. This module
gives the rest of the codebase a single, cached view of what's actually
in *the user's* DB right now, so:

* analytics modules can degrade gracefully when a table the user
  hasn't synced yet is missing (e.g., no power-meter rides → no
  power-related fields populated),
* the MCP `garmin_schema()` tool can answer the LLM's grounding
  questions without making `n` round-trips,
* the doctor script can report "warehouse has these tables, these
  row counts" in one place.

The cache invalidates automatically when the DB's mtime changes
(garmin extract just ran) so we never serve stale row counts.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from .config import Config, load_config
from .db import db_mtime, open_read_only

__all__ = [
    "ColumnInfo",
    "SchemaSnapshot",
    "TableInfo",
    "get_schema_snapshot",
    "invalidate_schema_cache",
    "list_tables",
    "table_exists",
]

_CACHE: dict[Path, tuple[float, SchemaSnapshot]] = {}
_GHD_INTERNAL_TABLES: Final[frozenset[str]] = frozenset(
    {
        "sqlite_sequence",
        "sqlite_stat1",
        "sqlite_stat4",
        "alembic_version",
    }
)


@dataclass(frozen=True, slots=True)
class ColumnInfo:
    name: str
    type: str
    notnull: bool
    default: str | None
    pk: int


@dataclass(frozen=True, slots=True)
class TableInfo:
    name: str
    columns: tuple[ColumnInfo, ...]
    row_count: int


@dataclass(frozen=True, slots=True)
class SchemaSnapshot:
    db_path: Path
    db_mtime: float
    tables: tuple[TableInfo, ...]

    def table_names(self) -> list[str]:
        return [t.name for t in self.tables]

    def get(self, name: str) -> TableInfo | None:
        for t in self.tables:
            if t.name == name:
                return t
        return None


def get_schema_snapshot(config: Config | None = None) -> SchemaSnapshot:
    """Return the cached schema snapshot, rebuilding it on DB change."""
    cfg = config or load_config()
    db_path = cfg.db_path
    mtime = db_mtime(cfg)
    cached = _CACHE.get(db_path)
    if cached and cached[0] == mtime:
        return cached[1]
    snapshot = _build_snapshot(db_path, mtime, cfg.user.user_id)
    _CACHE[db_path] = (mtime, snapshot)
    return snapshot


def list_tables(config: Config | None = None) -> list[str]:
    """Return the warehouse's table names (excluding SQLite internals)."""
    return get_schema_snapshot(config).table_names()


def table_exists(name: str, config: Config | None = None) -> bool:
    return get_schema_snapshot(config).get(name) is not None


def invalidate_schema_cache() -> None:
    """Drop the in-memory snapshot cache (use in tests / after restore)."""
    _CACHE.clear()


def _build_snapshot(db_path: Path, mtime: float, user_id: int | None = None) -> SchemaSnapshot:
    if not db_path.exists():
        return SchemaSnapshot(db_path=db_path, db_mtime=mtime, tables=())
    conn = open_read_only(db_path, user_id=user_id)
    try:
        tables: list[TableInfo] = []
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            name = row[0]
            if name in _GHD_INTERNAL_TABLES or name.startswith("sqlite_"):
                continue
            columns = tuple(_table_columns(conn, name))
            row_count = _safe_row_count(conn, name)
            tables.append(TableInfo(name=name, columns=columns, row_count=row_count))
    finally:
        conn.close()
    return SchemaSnapshot(db_path=db_path, db_mtime=mtime, tables=tuple(tables))


def _table_columns(conn: sqlite3.Connection, table: str):
    # PRAGMA table_info is parameterless on the SQL side; the table
    # name lands in the PRAGMA itself. Quote it to defend against weird
    # names; we only ever see names from sqlite_master so injection
    # isn't possible, but be tidy.
    quoted = table.replace('"', '""')
    for row in conn.execute(f'PRAGMA table_info("{quoted}")'):
        yield ColumnInfo(
            name=row[1],
            type=row[2] or "",
            notnull=bool(row[3]),
            default=row[4],
            pk=int(row[5]),
        )


def _safe_row_count(conn: sqlite3.Connection, table: str) -> int:
    quoted = table.replace('"', '""')
    try:
        return int(conn.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0])
    except sqlite3.DatabaseError:
        return -1
