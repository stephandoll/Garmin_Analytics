"""Read-only SQLite access for the Garmin Analytics stack.

Every analytics consumer — `metrics`, `intraday`, `similarity`, the
dashboard, and the MCP server — opens the warehouse through this
module. Three concerns are centralized here:

* **Concurrency.** WAL mode is enabled on first open so the dashboard
  and MCP server can read concurrently with `garmin extract` writing.
* **Safety.** Analytics connections set `query_only=ON` so a bug in
  user code can never accidentally mutate the warehouse.
* **Performance.** Per-connection PRAGMAs (cache_size, temp_store,
  synchronous) are uniform; analytics-side indexes from
  ``db_analytics_indexes.sql`` are applied idempotently the first time
  the file's mtime is newer than the indexes-applied marker.

The module also exposes `db_mtime(...)` so the Streamlit caching
convention (key = `(query, db_mtime, params)`) has a single source of
truth.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Final

from .config import Config, ConfigError, load_config

__all__ = [
    "INDEXES_SQL_PATH",
    "apply_analytics_indexes",
    "configure_writer_connection",
    "db_mtime",
    "ensure_warehouse_initialized",
    "open_read_only",
    "open_writer",
    "read_only_connection",
    "sql_dt",
]

INDEXES_SQL_PATH: Final[Path] = Path(__file__).parent / "db_analytics_indexes.sql"

_INIT_LOCK = threading.Lock()
_INITIALIZED: dict[Path, tuple[int, int, int]] = {}


def sql_dt(dt: datetime) -> str:
    """Format a (naive UTC) datetime for SQLite WHERE-clause comparison.

    The warehouse stores timestamps as ``'YYYY-MM-DD HH:MM:SS[.ffffff]'``
    (space separator, no timezone suffix). The Python default
    ``datetime.isoformat()`` uses a ``'T'`` separator, which lex-compares
    incorrectly against the stored format (``' '`` (0x20) < ``'T'``
    (0x54)). Using this helper everywhere guarantees range filters work
    against the stored format regardless of input precision.
    """
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _common_pragmas(conn: sqlite3.Connection, *, read_only: bool) -> None:
    """Apply PRAGMAs that should be set on every connection.

    Note: ``query_only`` is per-connection but ``journal_mode`` is
    per-database (persisted after the first writer sets it).
    """
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -65536")  # 64 MB
    conn.execute("PRAGMA busy_timeout = 5000")
    if read_only:
        conn.execute("PRAGMA query_only = ON")


def configure_writer_connection(conn: sqlite3.Connection) -> None:
    """Switch a writable connection into WAL mode + perf PRAGMAs.

    Called once at warehouse initialization (and harmless to re-call —
    WAL is sticky).
    """
    conn.execute("PRAGMA journal_mode = WAL")
    _common_pragmas(conn, read_only=False)


def apply_analytics_indexes(conn: sqlite3.Connection) -> list[str]:
    """Apply ``db_analytics_indexes.sql`` against existing tables.

    Each statement runs in its own try/except: indexes whose target table
    or column doesn't yet exist (the warehouse is empty before the first
    sync, or a future upstream version renamed a column) are skipped
    with a debug log entry. Returns the list of statements that ran
    successfully for logging/debugging.
    """
    existing_tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
    }

    sql = INDEXES_SQL_PATH.read_text(encoding="utf-8")
    applied: list[str] = []
    for stmt in _iter_statements(sql):
        target = _index_target_table(stmt)
        if target is not None and target not in existing_tables:
            continue
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError:
            # Per-statement skip: the target column doesn't exist on this
            # warehouse version. Leaving the index off is preferable to
            # blocking every query on the dashboard.
            continue
        applied.append(stmt.strip())
    conn.commit()
    return applied


def warehouse_version(db_path: Path, conn: sqlite3.Connection) -> tuple[int, int, int]:
    stat = db_path.stat()
    return stat.st_dev, stat.st_ino, conn.execute("PRAGMA schema_version").fetchone()[0]


def warehouse_owner(conn: sqlite3.Connection, user_id: int | None = None) -> int | None:
    """Calendar and course rows have no owner key; never mix accounts in one warehouse."""
    for table in ("user", "user_profile", "activity", "sleep", "training_load", "heart_rate"):
        if not any(col[1] == "user_id" for col in conn.execute(f'PRAGMA table_info("{table}")')):
            continue
        rows = conn.execute(
            f'SELECT DISTINCT user_id FROM "{table}" WHERE user_id IS NOT NULL LIMIT 2'
        ).fetchall()
        for row in rows:
            owner = int(row[0])
            if user_id is not None and owner != user_id:
                raise ConfigError(
                    "Multiple or mismatched Garmin accounts. Use a separate warehouse per account "
                    "and set [user].user_id."
                )
            user_id = owner
        if table == "user" and rows:
            break
    return user_id


def ensure_warehouse_initialized(db_path: Path | str, *, create: bool = False) -> None:
    """Initialize only existing databases for readers; refresh after a schema change."""
    db_path = Path(db_path)
    with _INIT_LOCK:
        if create:
            db_path.parent.mkdir(parents=True, exist_ok=True)
        elif not db_path.is_file():
            raise FileNotFoundError(f"Warehouse not found at {db_path}; restore or sync first.")
        uri = db_path.resolve().as_uri()
        if db_path in _INITIALIZED:
            with closing(sqlite3.connect(f"{uri}?mode=ro", uri=True)) as reader:
                if warehouse_version(db_path, reader) == _INITIALIZED[db_path]:
                    return
        mode = "rwc" if create else "rw"
        with closing(sqlite3.connect(f"{uri}?mode={mode}", uri=True)) as conn:
            configure_writer_connection(conn)
            apply_analytics_indexes(conn)
            from .db_compat_views import apply_compat_views

            apply_compat_views(conn)
            _INITIALIZED[db_path] = warehouse_version(db_path, conn)


def open_read_only(db_path: Path | str, *, user_id: int | None = None) -> sqlite3.Connection:
    """Open a read-only connection with the standard PRAGMAs.

    The returned connection has `query_only=ON` and `row_factory =
    sqlite3.Row`. Callers should close it explicitly or use the
    :func:`read_only_connection` context manager.
    """
    db_path = Path(db_path)
    ensure_warehouse_initialized(db_path)
    # `mode=ro` URI guarantees no writes regardless of query_only.
    # `check_same_thread=False` lets the dashboard and the MCP server
    # share a single read-only connection across threads (FastMCP runs
    # each tool call on a worker thread by default). SQLite's stdlib
    # threading mode is `serialized`, and `query_only=ON` keeps the
    # connection read-only, so concurrent reads from multiple threads
    # are safe.
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        _common_pragmas(conn, read_only=True)
        warehouse_owner(conn, user_id)
    except (sqlite3.Error, ValueError):
        conn.close()
        raise
    return conn


def open_writer(db_path: Path | str) -> sqlite3.Connection:
    """Open a writable connection for sync/backup tasks.

    Most consumers should use :func:`open_read_only`. This exists for
    the few code paths that legitimately mutate the warehouse:
    the backup module's online snapshot, weather backfill writes to
    `activity_weather`, and analytics-index migrations.
    """
    db_path = Path(db_path)
    ensure_warehouse_initialized(db_path, create=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    configure_writer_connection(conn)
    return conn


@contextmanager
def read_only_connection(config: Config | None = None) -> Iterator[sqlite3.Connection]:
    """Context-managed read-only connection for the configured DB."""
    cfg = config or load_config()
    conn = open_read_only(cfg.db_path, user_id=cfg.user.user_id)
    try:
        yield conn
    finally:
        conn.close()


def db_mtime(config: Config | None = None) -> float:
    """Return a WAL-aware change-detection seed for the warehouse.

    Used as part of the Streamlit cache key so cached query results
    invalidate the moment the DB changes (``garmin extract`` or the
    Garmin calendar/event sync).

    The warehouse runs in WAL mode. Committed writes land in the
    ``-wal`` sidecar and need not advance the main ``.db`` file's mtime
    until a checkpoint -- and a checkpoint can be deferred indefinitely
    while a reader (the running dashboard) holds the WAL open. Stating
    only the main file would therefore miss a sync's new rows until the
    dashboard restarts. Folding the ``-wal`` file's mtime and size into
    the seed makes the key advance on every commit, not just on
    checkpoint.
    """
    cfg = config or load_config()
    db_path = cfg.db_path
    try:
        seed = db_path.stat().st_mtime
    except FileNotFoundError:
        return 0.0
    try:
        wal_stat = db_path.with_name(db_path.name + "-wal").stat()
    except FileNotFoundError:
        return seed
    # The size term guarantees the seed changes on every WAL append
    # (frames are appended per commit); the mtime terms cover checkpoint
    # and truncate, which shrink the WAL and bump the main file.
    return seed + wal_stat.st_mtime + float(wal_stat.st_size)


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _iter_statements(sql: str) -> Iterator[str]:
    """Yield individual SQL statements from a script.

    Strips ``--`` line comments and splits on `;`. Empty fragments are
    skipped.
    """
    cleaned_lines: list[str] = []
    for line in sql.splitlines():
        stripped = line.split("--", 1)[0]
        cleaned_lines.append(stripped)
    body = "\n".join(cleaned_lines)
    for chunk in body.split(";"):
        text = chunk.strip()
        if text:
            yield text + ";"


def _index_target_table(create_index_stmt: str) -> str | None:
    """Extract the target table from a `CREATE INDEX ... ON <table>(...)`.

    Returns ``None`` for non-index statements so the apply loop can
    decide whether to gate them on table existence.
    """
    upper = create_index_stmt.upper()
    if "CREATE INDEX" not in upper:
        return None
    on_idx = upper.find(" ON ")
    if on_idx < 0:
        return None
    tail = create_index_stmt[on_idx + 4 :].lstrip()
    name_end = 0
    for ch in tail:
        if ch.isalnum() or ch == "_":
            name_end += 1
        else:
            break
    return tail[:name_end] or None
