"""Persistent SQLite layer: connection factory, pragmas, and the canonical schema.

The database is the app's single source of truth (a true persistent layer,
unlike the transient JSON in ``expanded/``). All CLI sessions share one file.

Location: a single canonical file, defaulting to ``<project_root>/fyp2mp3.db``
(for easy debugging during development). Override via config ``db_path`` or the
``FYP2MP3_DB_PATH`` env var.

Concurrency: designed for *separate CLI invocations* (multi-process) sharing the
DB while one runs long background downloads and another reads. Every connection
uses WAL (concurrent readers + one writer), foreign keys enforced, and a
``busy_timeout`` so writers wait for the lock instead of failing immediately.
Each operation opens a short-lived connection and commits, so no long-lived
connection straddles a background job.

Layout is deliberately layered to match the two-layer model:
  * permanent tables  -> ``tracks`` (the global registry, never cleared);
  * disposable tables -> ``sessions`` / ``graph_nodes`` / ``graph_edges`` /
    ``graph_discards`` (the active workspace, clearable & rebuildable) and the
    ``download_queue`` / ``queue_control`` tables (the active download batch,
    auto-cleared by the queue service when a fresh batch is enqueued).

Workspace rows *reference* registry rows by track id; clearing a workspace never
touches the permanent ``tracks`` table.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import paths

# Bump when the schema changes so ``initialize`` can migrate forward.
SCHEMA_VERSION = 5

# Applied to every connection. WAL + busy_timeout make multi-process access safe
# (concurrent readers, one writer that waits for the lock). foreign_keys=ON is
# what gives us cascading cleanup of workspace children on clear.
_PRAGMAS = {
    "journal_mode": "WAL",
    "foreign_keys": "ON",
    "busy_timeout": "5000",  # ms; writers wait for the lock before giving up
    "synchronous": "NORMAL",
}

_SCHEMA = """
-- ===========================================================================
-- PERMANENT GLOBAL TRACK REGISTRY  (never cleared)
-- Single source of truth for duplicate-*download* protection.
-- A track here blocks re-download; only `blacklisted` also suppresses it from
-- recommendations (and a blacklisted slot gets a second-tier replacement).
-- ===========================================================================
CREATE TABLE IF NOT EXISTS tracks (
    id              TEXT PRIMARY KEY,   -- youtube video id (11 chars)
    state           TEXT NOT NULL DEFAULT 'previously_seen'
                    CHECK (state IN ('downloaded','blacklisted','previously_seen')),
    title           TEXT NOT NULL DEFAULT '',
    artist          TEXT DEFAULT '',        -- nullable: unknown artists are NULL
    url             TEXT NOT NULL DEFAULT '',
    source          TEXT NOT NULL DEFAULT '',   -- radio/search/retag/direct/bootstrapped
    album           TEXT NOT NULL DEFAULT '',
    genre           TEXT NOT NULL DEFAULT '',
    file_path       TEXT NOT NULL DEFAULT '',   -- local file when known
    first_seen_at   TEXT NOT NULL,              -- ISO-8601 (UTC)
    downloaded_at   TEXT,
    blacklisted_at  TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tracks_state ON tracks(state);

-- ===========================================================================
-- DISPOSABLE ACTIVE GRAPH WORKSPACE  (clearable & rebuildable)
-- Nodes reference the permanent registry by track id. Deleting a workspace
-- cascades through these tables only; the registry is never touched.
-- Multi-session ready: create many `sessions`, pick one as active.
-- ===========================================================================
CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL,
    active      INTEGER NOT NULL DEFAULT 1
);

-- One node per (session, track). A track may appear in several sessions, and a
-- node may have several incoming edges (true DAG, multi-parent).
CREATE TABLE IF NOT EXISTS graph_nodes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    track_id    TEXT    NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    position    INTEGER,                     -- optional ordering within a level
    added_at    TEXT NOT NULL,
    UNIQUE(session_id, track_id)
);

-- Directed parent->child recommendation edges. A node is only ever *created* as
-- a child of an existing parent, so the graph is a DAG by construction; the
-- cycle guard lives in the graph layer (Pass 3). Self-loops are forbidden.
CREATE TABLE IF NOT EXISTS graph_edges (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    parent_node   INTEGER NOT NULL REFERENCES graph_nodes(id) ON DELETE CASCADE,
    child_node    INTEGER NOT NULL REFERENCES graph_nodes(id) ON DELETE CASCADE,
    rank          INTEGER,                     -- slot order among siblings
    recommended_at TEXT NOT NULL,
    CHECK (parent_node <> child_node)
);

-- Session-level discards: a track rejected from THIS session stays rejected for
-- the rest of the session (other branches won't re-add it), but the permanent
-- registry record is untouched.
CREATE TABLE IF NOT EXISTS graph_discards (
    session_id    INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    track_id      TEXT    NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    discarded_at  TEXT NOT NULL,
    PRIMARY KEY (session_id, track_id)
);

CREATE INDEX IF NOT EXISTS idx_edges_session ON graph_edges(session_id);
CREATE INDEX IF NOT EXISTS idx_edges_parent ON graph_edges(parent_node);
CREATE INDEX IF NOT EXISTS idx_nodes_session ON graph_nodes(session_id);

-- ===========================================================================
-- APPEND-ONLY TRACK EVENT LOG  (frontend timeline / incremental updates)
-- One row per state transition (downloaded/blacklisted/unblacklisted/seen).
-- Monotonic integer ``id`` lets a frontend fetch everything after the last id
-- it saw (incremental refresh) instead of re-reading the whole database.
-- ===========================================================================
CREATE TABLE IF NOT EXISTS track_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id    TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    event       TEXT NOT NULL,               -- downloaded / blacklisted / unblacklisted / seen / reverted
    detail      TEXT NOT NULL DEFAULT '',    -- e.g. file path for 'downloaded'
    at          TEXT NOT NULL                -- ISO-8601 (UTC)
);
CREATE INDEX IF NOT EXISTS idx_track_events_track ON track_events(track_id);

-- ===========================================================================
-- DOWNLOAD QUEUE  (disposable, batch-scoped; never references the registry)
-- One row per queued track. The background worker (housed by the API server)
-- processes rows strictly ONE at a time, in ``id`` (added) order. Completed /
-- failed / cancelled rows stay visible (the "keep completed visible" rule)
-- until the next batch is enqueued onto an idle queue, which auto-clears them.
-- Metadata is a snapshot so queue listings never join the registry.
-- ===========================================================================
CREATE TABLE IF NOT EXISTS download_queue (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id      TEXT NOT NULL,             -- youtube video id
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending','downloading','completed',
                                    'failed','paused','cancelled')),
    title         TEXT NOT NULL DEFAULT '',
    artist        TEXT NOT NULL DEFAULT '',
    url           TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    added_at      TEXT NOT NULL,             -- ISO-8601 (UTC)
    completed_at  TEXT                       -- ISO-8601 (UTC)
);
CREATE INDEX IF NOT EXISTS idx_download_queue_status ON download_queue(status);
CREATE INDEX IF NOT EXISTS idx_download_queue_track ON download_queue(track_id);

-- Global queue-worker controls (single row, id=1), persisted so any process
-- (CLI or API) can pause/resume the queue and read the worker's liveness:
--   * ``paused``      - when 1 the worker stops claiming new items; the in-flight
--                       item is allowed to finish (spec: "finish then halt").
--   * ``heartbeat``   - ISO-8601 timestamp the worker stamps every poll tick, so
--                       queue status can report whether the worker is running.
--   * ``output_dir``  - the download destination chosen for the queue (empty
--                       until the user sets one; downloads are BLOCKED without
--                       it -- "no path -> notify, don't download").
CREATE TABLE IF NOT EXISTS queue_control (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    paused     INTEGER NOT NULL DEFAULT 0,
    heartbeat  TEXT,                         -- ISO-8601 (UTC) last worker tick
    updated_at TEXT NOT NULL,
    output_dir TEXT NOT NULL DEFAULT ''
);

-- ===========================================================================
-- RUNTIME SETTINGS  (persistent UI/user overrides layered on top of the config
-- file + env). One row per adjustable config key; values are JSON-encoded
-- primitives. Loaded into the live ``cfg`` dict at API startup and mutated in
-- place on update so active workers/expansions honor new values immediately.
-- ===========================================================================
CREATE TABLE IF NOT EXISTS app_settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,              -- JSON-encoded primitive
    updated_at  TEXT NOT NULL               -- ISO-8601 (UTC)
);

-- ===========================================================================
-- USER-ADDED LOCAL LIBRARY SCAN PATHS
-- Extra folders (beyond the configured default library path) that the
-- Resync / rescan flow boots the permanent registry from. Each row is one
-- absolute folder path the user added; removing it does not touch any media.
-- ===========================================================================
CREATE TABLE IF NOT EXISTS library_paths (
    path        TEXT PRIMARY KEY,
    added_at    TEXT NOT NULL               -- ISO-8601 (UTC)
);
"""


def default_db_path() -> Path:
    """Resolve the default database file, cross-platform.

    A source checkout keeps it at ``<repo>/fyp2mp3.db`` (unchanged behaviour);
    an installed copy uses the per-user data directory instead, so it never
    tries to write inside ``site-packages``. See :mod:`fyp2mp3.paths`.
    """
    return paths.default_db_path()


def resolve_db_path(cfg: dict | None = None) -> Path:
    """The configured DB path, or the default. ``~`` is expanded."""
    if cfg and cfg.get("db_path"):
        return Path(os.path.expanduser(str(cfg["db_path"])))
    return default_db_path()


def connect(path: str | Path) -> sqlite3.Connection:
    """Open one connection with our pragmas applied (WAL, FK, busy_timeout).

    Callers should close it (or use :func:`open_db`) promptly so long-running
    background jobs don't hold a lock.
    """
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    for key, value in _PRAGMAS.items():
        conn.execute(f"PRAGMA {key}={value}")
    return conn


@contextmanager
def open_db(path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """Context manager yielding an open connection, then committing + closing.

    Pass a ``cfg``-style dict or a path; when neither is given the default DB
    path is used. Errors are rolled back before the connection is closed.
    """
    if isinstance(path, dict):
        path = resolve_db_path(path)
    if path is None:
        path = default_db_path()
    conn = connect(path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _artist_nullable(conn: sqlite3.Connection) -> bool:
    """True when ``tracks.artist`` already allows NULL (post-v2 schema)."""
    for row in conn.execute("PRAGMA table_info(tracks)"):
        if row["name"] == "artist":
            return bool(row["notnull"] == 0)
    return False


def _migrate_tracks_artist_nullable(conn: sqlite3.Connection) -> None:
    """Rebuild ``tracks`` so ``artist`` can hold NULL (v1 -> v2).

    SQLite cannot drop a NOT NULL constraint via ``ALTER TABLE``, so this uses
    the standard table-rebuild pattern: create a copy with the relaxed column,
    copy the rows, swap it into place. Foreign keys are toggled off around the
    swap so the child tables' references to ``tracks(id)`` resolve to the new
    table by name (no data is lost). Runs inside its own transaction.
    """
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("BEGIN")
    try:
        conn.execute("""
            CREATE TABLE tracks_v2 (
                id              TEXT PRIMARY KEY,
                state           TEXT NOT NULL DEFAULT 'previously_seen'
                                CHECK (state IN ('downloaded','blacklisted','previously_seen')),
                title           TEXT NOT NULL DEFAULT '',
                artist          TEXT DEFAULT '',
                url             TEXT NOT NULL DEFAULT '',
                source          TEXT NOT NULL DEFAULT '',
                album           TEXT NOT NULL DEFAULT '',
                genre           TEXT NOT NULL DEFAULT '',
                file_path       TEXT NOT NULL DEFAULT '',
                first_seen_at   TEXT NOT NULL,
                downloaded_at   TEXT,
                blacklisted_at  TEXT,
                created_at      TEXT NOT NULL
            )
        """)
        conn.execute(
            "INSERT INTO tracks_v2 (id,state,title,artist,url,source,album,genre,"
            "file_path,first_seen_at,downloaded_at,blacklisted_at,created_at) "
            "SELECT id,state,title,artist,url,source,album,genre,"
            "file_path,first_seen_at,downloaded_at,blacklisted_at,created_at "
            "FROM tracks"
        )
        conn.execute("DROP TABLE tracks")
        conn.execute("ALTER TABLE tracks_v2 RENAME TO tracks")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tracks_state ON tracks(state)")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _migrate_queue_control_output_dir(conn: sqlite3.Connection) -> None:
    """Add ``queue_control.output_dir`` to pre-v4 DBs (v3 -> v4).

    The v4 schema adds the persisted download destination; existing ``CREATE
    TABLE IF NOT EXISTS`` cannot add a column, so this is a plain ALTER for
    databases created before v4. Fresh DBs get the column from the DDL and
    the check below is a no-op.
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(queue_control)")}
    if "output_dir" not in cols:
        conn.execute(
            "ALTER TABLE queue_control "
            "ADD COLUMN output_dir TEXT NOT NULL DEFAULT ''"
        )


def initialize(conn: sqlite3.Connection) -> None:
    """Create the schema and record the schema version (idempotent)."""
    conn.executescript(_SCHEMA)
    if not _artist_nullable(conn):
        # Pre-v2 DB (or a legacy hand-built one): rebuild tracks.artist to be
        # nullable so unresolvable artists can be stored as NULL.
        _migrate_tracks_artist_nullable(conn)
    _migrate_queue_control_output_dir(conn)
    conn.execute(f"PRAGMA user_version={int(SCHEMA_VERSION)}")


def ensure_db(cfg: dict | None = None) -> Path:
    """Open (creating if needed) and initialize the DB; return its path.

    Creates parent directories for non-default locations. This is the entry
    point every command calls before using the registry/graph.
    """
    path = resolve_db_path(cfg)
    Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        initialize(conn)
        conn.commit()
    finally:
        conn.close()
    return path


def db_exists(cfg: dict | None = None) -> bool:
    """True if the DB file already exists on disk."""
    return Path(resolve_db_path(cfg)).exists()
