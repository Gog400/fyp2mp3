"""Permanent global track registry (never cleared).

The registry is the app's single source of truth for *duplicate-download*
protection: any track recorded here must not be re-downloaded. It also carries
each track's current state:

  * ``downloaded``       - provably on disk (downloaded, or found by the local
                           library bootstrapper);
  * ``blacklisted``      - the user suppressed it; it must not be recommended
                           from any graph (and its recommendation slot gets a
                           second-tier replacement);
  * ``previously_seen``  - pulled as a candidate but never downloaded.

Note the asymmetry on purpose: only ``blacklisted`` suppresses a track from
*recommendations*. A ``downloaded`` or ``previously_seen`` track is still
recommendable (your own downloads are the seeds you branch from) — it just
cannot be downloaded again. The ``state`` is a transition column: when we mark
a track downloaded/blacklisted we stamp the corresponding ``*_at`` timestamp.

These functions operate on an already-open connection (see ``db.open_db`` /
``db.connect``). All writes are plain SQL on the current connection; callers
commit via the surrounding transaction or ``db.open_db``.
"""
from __future__ import annotations

import datetime
from typing import Any, Iterable, Optional

# The three legal states, in canonical order.
STATES = ("downloaded", "blacklisted", "previously_seen")

_DEFAULT_STATE = "previously_seen"


def utc_now_iso() -> str:
    """The ISO-8601 UTC timestamp every DB row's clock column uses.

    The single clock for the whole persistence layer (registry, graph,
    download queue all stamp the same format).
    """
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _now() -> str:
    return utc_now_iso()


def _check_state(state: str) -> str:
    if state not in STATES:
        raise ValueError(
            f"unknown track state {state!r}; expected one of {STATES}"
        )
    return state


# --------------------------------------------------------------------------- #
# reads
# --------------------------------------------------------------------------- #
def get_track(conn, video_id: str) -> Optional[dict]:
    """Return the registry record for ``video_id`` (a row dict), or None."""
    row = conn.execute(
        "SELECT id,state,title,artist,url,source,album,genre,file_path,"
        "first_seen_at,downloaded_at,blacklisted_at,created_at "
        "FROM tracks WHERE id=?", (video_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def track_exists(conn, video_id: str) -> bool:
    """True if ``video_id`` is recorded in the permanent registry."""
    row = conn.execute("SELECT 1 FROM tracks WHERE id=?", (video_id,)).fetchone()
    return row is not None


def list_tracks(conn, *, state: Optional[str] = None) -> list[dict]:
    """All registry records, optionally filtered by state."""
    if state is not None:
        _check_state(state)
        rows = conn.execute(
            "SELECT * FROM tracks WHERE state=? ORDER BY first_seen_at, id",
            (state,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM tracks ORDER BY first_seen_at, id"
        ).fetchall()
    return [dict(r) for r in rows]


def count_by_state(conn) -> dict[str, int]:
    """Counts of each state across the registry."""
    rows = conn.execute(
        "SELECT state, COUNT(*) AS n FROM tracks GROUP BY state"
    ).fetchall()
    counts = {s: 0 for s in STATES}
    for r in rows:
        counts[r["state"]] = r["n"]
    return counts


# --------------------------------------------------------------------------- #
# writes
# --------------------------------------------------------------------------- #
def upsert_track(
    conn,
    video_id: str,
    *,
    state: Optional[str] = None,
    title: str = "",
    artist: Optional[str] = None,
    url: str = "",
    source: str = "",
    album: str = "",
    genre: str = "",
    file_path: str = "",
) -> bool:
    """Insert or merge a track into the registry. Returns True on insert.

    ``state`` defaults to ``previously_seen`` for new tracks. When a track
    already exists, only non-empty fields are merged and the state transitions
    (with its timestamp) are applied — existing values are never overwritten
    with empty strings.
    """
    if not video_id:
        raise ValueError("upsert_track requires a video id")
    if state is not None:
        _check_state(state)
    now = _now()

    # Race-safe insert path (concurrent HTTP requests): try INSERT OR IGNORE
    # first so two racers cannot both INSERT and crash on the PK constraint;
    # rowid changes tell us whether THIS connection created the row.
    cur = conn.execute(
        "INSERT OR IGNORE INTO tracks (id,state,title,artist,url,source,album,"
        "genre,file_path,first_seen_at,downloaded_at,blacklisted_at,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (video_id, state or _DEFAULT_STATE, title, artist, url, source, album,
         genre, file_path,
         now,
         now if (state or _DEFAULT_STATE) == "downloaded" else None,
         now if (state or _DEFAULT_STATE) == "blacklisted" else None,
         now),
    )
    if cur.rowcount == 1:
        return True
    # Row already existed: merge non-empty fields + apply the state transition.
    existing = get_track(conn, video_id)
    if existing is None:
        # Vanished between the insert and the select (concurrent delete);
        # nothing sane to merge into — treat as inserted.
        return True

    sets: list[str] = []
    args: list[Any] = []
    for col, val in (
        ("title", title), ("artist", artist), ("url", url), ("source", source),
        ("album", album), ("genre", genre), ("file_path", file_path),
    ):
        if val:
            sets.append(f"{col}=?")
            args.append(val)

    if state is not None and state != existing["state"]:
        _apply_state_sql(sets, args, state, now)

    if sets:
        conn.execute(
            f"UPDATE tracks SET {', '.join(sets)} WHERE id=?",
            args + [video_id],
        )
    return False


def log_event(conn, video_id: str, event: str, detail: str = "") -> None:
    """Append a row to the track event log (append-only history)."""
    conn.execute(
        "INSERT INTO track_events (track_id, event, detail, at) VALUES (?,?,?,?)",
        (video_id, event, detail, _now()),
    )


def _log_transition(conn, video_id: str, old: str | None, new: str) -> None:
    """Log a friendly event name for a state transition (no-op for no-op)."""
    if new == "downloaded":
        event = "downloaded"
    elif new == "blacklisted":
        event = "blacklisted"
    elif old == "blacklisted":
        event = "unblacklisted"
    elif old is None:
        event = "seen"
    else:
        event = "reverted"
    log_event(conn, video_id, event)


def events_since(conn, after_id: int = 0, limit: int | None = None) -> list[dict]:
    """Append-only events with ``id > after_id``, oldest first (incremental read).

    A frontend tracks the last id it processed and calls this with that id to
    pick up only new events. Pass ``limit`` to bound the batch.
    """
    query = ("SELECT id, track_id, event, detail, at FROM track_events "
             "WHERE id > ? ORDER BY id")
    args: list[Any] = [after_id]
    if limit is not None:
        query += " LIMIT ?"
        args.append(int(limit))
    return [dict(r) for r in conn.execute(query, args).fetchall()]


def clear_events(conn) -> int:
    """Delete the entire event log and reset its id sequence.

    Returns how many events were removed. After clearing, new events start from
    id 1 again, so a frontend should reset its cursor to 0.
    """
    n = int(conn.execute("SELECT COUNT(*) FROM track_events").fetchone()[0])
    conn.execute("DELETE FROM track_events")
    conn.execute("DELETE FROM sqlite_sequence WHERE name='track_events'")
    return n


def events_for_track(conn, video_id: str) -> list[dict]:
    """Every event for one track, oldest first."""
    rows = conn.execute(
        "SELECT id, track_id, event, detail, at FROM track_events "
        "WHERE track_id=? ORDER BY id",
        (video_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _apply_state_sql(sets: list[str], args: list[Any], state: str, now: str) -> None:
    """Append the SQL/args to transition state and stamp the timestamp."""
    sets.append("state=?")
    args.append(state)
    if state == "downloaded":
        sets.append("downloaded_at=COALESCE(downloaded_at, ?)")
        args.append(now)
    elif state == "blacklisted":
        sets.append("blacklisted_at=COALESCE(blacklisted_at, ?)")
        args.append(now)


def set_state(conn, video_id: str, state: str) -> bool:
    """Transition a track to ``state``; returns True if the record changed.

    A track that isn't in the registry yet is inserted as the requested state.
    Timestamps are stamped on the state transitions that need them.
    """
    _check_state(state)
    existing = get_track(conn, video_id)
    now = _now()
    if existing is None:
        st = state
        conn.execute(
            "INSERT INTO tracks (id,state,title,artist,url,source,album,genre,"
            "file_path,first_seen_at,downloaded_at,blacklisted_at,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (video_id, st, "", "", "", "", "", "", "",
             now,
             now if st == "downloaded" else None,
             now if st == "blacklisted" else None,
             now),
        )
        _log_transition(conn, video_id, None, state)
        return True
    if existing["state"] == state:
        return False
    sets: list[str] = []
    args: list[Any] = []
    _apply_state_sql(sets, args, state, now)
    conn.execute(
        f"UPDATE tracks SET {', '.join(sets)} WHERE id=?", args + [video_id]
    )
    _log_transition(conn, video_id, existing["state"], state)
    return True


def mark_downloaded(conn, video_id: str, *, file_path: str = "") -> bool:
    """Transition ``video_id`` to ``downloaded``, recording the path.

    Uses :func:`upsert_track` so a brand-new track gets its ``file_path`` set at
    insert (``set_state`` alone would drop it), and an existing track's path is
    merged in. Returns True when the record was newly inserted.

    Logs an append-only ``downloaded`` event (with the file path as detail) so
    frontends get an incremental download-history timeline.
    """
    created = upsert_track(conn, video_id, state="downloaded", file_path=file_path)
    log_event(conn, video_id, "downloaded", file_path)
    return created


def blacklist(conn, video_id: str) -> bool:
    """Suppress ``video_id`` from all recommendation graphs."""
    return set_state(conn, video_id, "blacklisted")


def unblacklist(conn, video_id: str, *, to: str = "previously_seen") -> bool:
    """Lift a blacklist; returns the track to ``to`` (default previously_seen)."""
    _check_state(to)
    existing = get_track(conn, video_id)
    if existing is None or existing["state"] != "blacklisted":
        return False
    conn.execute("UPDATE tracks SET state=? WHERE id=?", (to, video_id))
    return True


def ids_blocking_download(conn, video_ids: Iterable[str]) -> set[str]:
    """Which of ``video_ids`` cannot be downloaded (duplicate protection).

    The registry's point is duplicate-*download* protection: only tracks you
    already own (``downloaded``) or explicitly suppressed (``blacklisted``)
    block a download. ``previously_seen`` tracks are *seen but not owned* — they
    remain downloadable so you can download something you discovered in a graph.
    """
    ids = [v for v in video_ids if v]
    if not ids:
        return set()
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT id FROM tracks WHERE id IN ({placeholders}) "
        f"AND state IN ('downloaded','blacklisted')",
        ids,
    ).fetchall()
    return {r["id"] for r in rows}


def blacklisted_ids(conn, video_ids: Iterable[str] | None = None) -> set[str]:
    """The set of blacklisted track ids, optionally intersected with ``video_ids``."""
    if video_ids is None:
        rows = conn.execute(
            "SELECT id FROM tracks WHERE state='blacklisted'"
        ).fetchall()
        return {r["id"] for r in rows}
    ids = [v for v in video_ids if v]
    if not ids:
        return set()
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT id FROM tracks WHERE state='blacklisted' "
        f"AND id IN ({placeholders})",
        ids,
    ).fetchall()
    return {r["id"] for r in rows}