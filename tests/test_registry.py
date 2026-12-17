"""Tests for the persistent SQLite layer (Pass 1).

Covers the connection factory (WAL, FK, busy_timeout), schema initialization,
and the permanent-registry CRUD + state transitions. All tests use an in-memory
DB so nothing touches the real on-disk file.
"""
import sqlite3
from pathlib import Path

import pytest

from fyp2mp3 import db as DB
from fyp2mp3 import registry as R

from steps import case


@pytest.fixture()
def conn():
    """An initialized in-memory database with our pragmas applied."""
    c = DB.connect(":memory:")
    DB.initialize(c)
    c.commit()
    yield c
    c.close()


# --------------------------------------------------------------------------- #
# connection factory + pragmas
# --------------------------------------------------------------------------- #
@case("db.pragmas.wal",
      "connections use WAL + foreign keys + a busy_timeout",
      "db", "positive")
def test_connection_pragmas(tmp_path):
    # WAL is a file-backed journal mode; in-memory DBs stay 'memory'. Use a real
    # file so the WAL pragma is meaningful.
    f = tmp_path / "t.db"
    c = DB.connect(f)
    try:
        assert c.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        c.close()


@case("db.pragmas.fk.enforced",
      "foreign keys actually reject an orphan reference",
      "db", "negative")
def test_foreign_keys_enforced(conn):
    with pytest.raises(sqlite3.IntegrityError):
        # graph_nodes references tracks(id); no such track -> must fail.
        conn.execute(
            "INSERT INTO graph_nodes (session_id, track_id, added_at) "
            "VALUES (1, 'nosuchtrack', '2026-01-01T00:00:00+00:00')"
        )


@case("db.pragma.busy_timeout",
      "busy_timeout lets a locked DB be waited on, not failed instantly",
      "db", "positive")
def test_busy_timeout_value():
    c = DB.connect(":memory:")
    try:
        assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        c.close()


# --------------------------------------------------------------------------- #
# schema
# --------------------------------------------------------------------------- #
@case("db.schema.tables",
      "initialization creates all permanent + workspace tables",
      "db", "positive")
def test_schema_tables_exist(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    tables = {r["name"] for r in rows}
    assert {
        "tracks", "sessions", "graph_nodes", "graph_edges", "graph_discards",
    } <= tables


@case("db.schema.version",
      "user_version is recorded",
      "db", "positive")
def test_schema_version(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == DB.SCHEMA_VERSION


# --------------------------------------------------------------------------- #
# registry: reads / writes
# --------------------------------------------------------------------------- #
@case("registry.insert.defaults",
      "a fresh upsert defaults to 'previously_seen' and stamps first_seen",
      "registry", "positive")
def test_upsert_default_state(conn):
    created = R.upsert_track(conn, "ABC123def45", title="Hello", artist="Adele")
    assert created is True
    row = R.get_track(conn, "ABC123def45")
    assert row["state"] == "previously_seen"
    assert row["title"] == "Hello"
    assert row["first_seen_at"]
    assert R.track_exists(conn, "ABC123def45") is True


@case("registry.insert.null-artist",
      "an unresolvable artist is stored as SQL NULL, never a placeholder",
      "registry", "positive")
def test_upsert_null_artist(conn):
    created = R.upsert_track(conn, "def00000001", title="Only a Title")
    assert created is True
    row = R.get_track(conn, "def00000001")
    assert row["artist"] is None
    assert row["artist"] != "Unknown Artist"
    # A later re-pull with a real artist fills it in; None never clobbers it.
    R.upsert_track(conn, "def00000001", title="Only a Title", artist="Adele")
    assert R.get_track(conn, "def00000001")["artist"] == "Adele"
    R.upsert_track(conn, "def00000001", title="Only a Title")  # artist=None
    assert R.get_track(conn, "def00000001")["artist"] == "Adele"


@case("registry.upsert.idempotent",
      "re-upserting merges non-empty fields and reports False",
      "registry", "positive")
def test_upsert_merge(conn):
    R.upsert_track(conn, "id123456789", title="A", artist="X")
    created = R.upsert_track(conn, "id123456789", title="B", source="radio")
    assert created is False
    row = R.get_track(conn, "id123456789")
    # non-empty merge wins; nothing becomes empty
    assert row["title"] == "B"
    assert row["artist"] == "X"
    assert row["source"] == "radio"


@case("registry.state.transitions",
      "state moves with its timestamp; download blocked for any state",
      "registry", "positive")
def test_state_transitions(conn):
    R.upsert_track(conn, "AAA11122233", state="downloaded")
    assert R.get_track(conn, "AAA11122233")["downloaded_at"]
    assert R.get_track(conn, "AAA11122233")["blacklisted_at"] is None

    R.blacklist(conn, "AAA11122233")
    row = R.get_track(conn, "AAA11122233")
    assert row["state"] == "blacklisted"
    assert row["blacklisted_at"]

    R.unblacklist(conn, "AAA11122233", to="downloaded")
    assert R.get_track(conn, "AAA11122233")["state"] == "downloaded"


@case("registry.state.invalid",
      "an unknown state is rejected, not silently accepted",
      "registry", "negative")
def test_invalid_state_rejected(conn):
    with pytest.raises(ValueError):
        R.upsert_track(conn, "id123456789", state="nonsense")
    with pytest.raises(ValueError):
        R.set_state(conn, "id123456789", "nonsense")


@case("registry.set_state.inserts",
      "set_state on an unknown id inserts it at the requested state",
      "registry", "positive")
def test_set_state_creates(conn):
    R.set_state(conn, "ZZZ99900011", "downloaded")
    row = R.get_track(conn, "ZZZ99900011")
    assert row is not None and row["state"] == "downloaded"
    assert row["downloaded_at"]


@case("registry.blocking",
      "only downloaded/blacklisted block a download; seen stays downloadable",
      "registry", "positive")
def test_blocking_and_blacklist_filter(conn):
    R.upsert_track(conn, "downloaded001", state="downloaded")
    R.upsert_track(conn, "blacklist002", state="blacklisted")
    R.upsert_track(conn, "seen0000003")

    # duplicate-download protection: owned + blacklisted block, seen does not
    assert R.ids_blocking_download(
        conn, ["downloaded001", "blacklist002", "seen0000003", "fresh0000004"]
    ) == {"downloaded001", "blacklist002"}
    # a previously_seen track is downloadable
    assert R.ids_blocking_download(conn, ["seen0000003"]) == set()

    # only blacklisted is suppressed from recommendations
    assert R.blacklisted_ids(
        conn, ["downloaded001", "blacklist002", "seen0000003"]
    ) == {"blacklist002"}
    assert R.blacklisted_ids(conn) == {"blacklist002"}


@case("registry.counts",
      "count_by_state reports each state bucket",
      "registry", "positive")
def test_count_by_state(conn):
    R.upsert_track(conn, "a1", state="downloaded")
    R.upsert_track(conn, "b2", state="blacklisted")
    R.upsert_track(conn, "c3")
    R.upsert_track(conn, "d4")
    assert R.count_by_state(conn) == {
        "downloaded": 1, "blacklisted": 1, "previously_seen": 2,
    }


@case("registry.events.download-logged",
      "mark_downloaded appends a downloaded event with the file path",
      "registry", "positive")
def test_download_event_logged(conn):
    R.mark_downloaded(conn, "ZZZ99900011", file_path="/m/a.mp3")
    events = R.events_for_track(conn, "ZZZ99900011")
    assert len(events) == 1
    assert events[0]["event"] == "downloaded"
    assert events[0]["detail"] == "/m/a.mp3"


@case("registry.events.clear",
      "clear_events empties the log and resets the id sequence",
      "registry", "positive")
def test_clear_events(conn):
    R.mark_downloaded(conn, "AAAAAAAAAAA", file_path="/m/a.mp3")
    R.mark_downloaded(conn, "BBBBBBBBBBB", file_path="/m/b.mp3")
    assert len(R.events_since(conn, 0)) == 2
    n = R.clear_events(conn)
    assert n == 2
    assert R.events_since(conn, 0) == []
    # sequence reset -> next id is 1 again
    R.mark_downloaded(conn, "CCCCCCCCCCC", file_path="/m/c.mp3")
    events = R.events_since(conn, 0)
    assert events[0]["id"] == 1


@case("registry.events.transitions-and-incremental",
      "state transitions log events; events_since reads incrementally",
      "registry", "positive")
def test_event_transitions_and_incremental(conn):
    R.set_state(conn, "AAAAAAAAAAA", "downloaded")
    R.set_state(conn, "BBBBBBBBBBB", "blacklisted")
    R.set_state(conn, "BBBBBBBBBBB", "previously_seen")  # unblacklist
    all_events = R.events_since(conn, after_id=0)
    assert {e["event"] for e in all_events} == {
        "downloaded", "blacklisted", "unblacklisted"}
    # incremental: everything after the first two ids
    later = R.events_since(conn, after_id=all_events[1]["id"])
    assert [e["event"] for e in later] == ["unblacklisted"]


@case("registry.clear_protects",
      "clearing a workspace's nodes does NOT touch the permanent registry",
      "registry", "positive")
def test_workspace_clear_protects_registry(conn):
    # A downloaded track referenced by a workspace node survives a node delete.
    R.upsert_track(conn, "kEEptHIS001", state="downloaded")
    conn.execute(
        "INSERT INTO sessions (name, created_at) VALUES ('s', '2026-01-01T00:00:00+00:00')"
    )
    sid = conn.execute("SELECT id FROM sessions").fetchone()[0]
    conn.execute(
        "INSERT INTO graph_nodes (session_id, track_id, added_at) VALUES (?, ?, ?)",
        (sid, "kEEptHIS001", "2026-01-01T00:00:00+00:00"),
    )
    conn.execute("DELETE FROM graph_nodes WHERE session_id=?", (sid,))
    conn.commit()
    assert R.track_exists(conn, "kEEptHIS001") is True
    assert R.get_track(conn, "kEEptHIS001")["state"] == "downloaded"


@case("db.resolve_path",
      "cfg db_path resolves and expands ~; default is project root",
      "db", "positive")
def test_resolve_db_path(tmp_path, monkeypatch):
    assert DB.resolve_db_path(None) == DB.default_db_path()
    assert DB.resolve_db_path({"db_path": None}) == DB.default_db_path()
    # ~ expands to the real home dir
    expanded = DB.resolve_db_path({"db_path": "~/x/y.db"})
    assert str(expanded).startswith(str(Path.home()))


@case("db.ensure.creates_file",
      "ensure_db creates + initializes a real file at the configured path",
      "db", "positive")
def test_ensure_db_creates_file(tmp_path):
    path = DB.ensure_db({"db_path": str(tmp_path / "sub" / "t.db")})
    assert path == tmp_path / "sub" / "t.db"
    assert path.exists()
    c = DB.connect(path)
    try:
        assert c.execute("PRAGMA user_version").fetchone()[0] == DB.SCHEMA_VERSION
    finally:
        c.close()
    assert DB.db_exists({"db_path": str(path)}) is True