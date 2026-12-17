"""JSON I/O adapter (Pass 4).

SQLite is the single source of truth. JSON is kept strictly as an *optional*
interchange layer, with two roles:

  * **Ingest raw YouTube pulls** — candidate snapshots from ``find`` /
    ``expand`` / ``search`` are parsed from JSON (``read_tracks_json``) and the
    tracks are recorded in the permanent registry (``remember_tracks``) so they
    are recognized across sessions.
  * **Export / import graph snapshots** — a workspace can be dumped to a JSON
    file (``graph_snapshot``) and rebuilt from one (``import_graph_snapshot``),
    carrying the track metadata needed to recreate registry entries in a fresh
    DB.

The JSON functions here are forwarded from ``finder`` (which re-exports them for
back-compat); the persistence-aware helpers are new.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from . import graph, registry


# --------------------------------------------------------------------------- #
# candidate JSON (moved from finder; kept byte-compatible)
# --------------------------------------------------------------------------- #
def write_tracks_json(tracks, path: str) -> None:
    """Persist candidate tracks as a JSON list for later download/archival.

    Accepts ``Track`` objects or plain dicts and writes a flat JSON list. This
    is an *export artifact* only — persistence lives in SQLite.
    """
    items = [t.to_dict() if hasattr(t, "to_dict") else t for t in tracks]
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(items, fh, ensure_ascii=False, indent=2)


def read_tracks_json(path: str) -> list[dict]:
    """Load a candidates JSON written by write_tracks_json (or expand --save).

    Tolerates a bare list or a ``{'tracks': [...]}`` dict, passes unknown fields
    through, and accepts arbitrary extra keys (e.g. seed origin).
    """
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):  # tolerate {'tracks': [...]} style
        data = data.get("tracks", [])
    tracks: list[dict] = []
    for item in data or []:
        if not isinstance(item, dict):
            continue
        rec = {
            "id": item.get("id") or "",
            "url": item.get("url") or "",
            "title": item.get("title") or "",
            "artist": item.get("artist") or "",
            "source": item.get("source") or "direct",
        }
        # allow arbitrary extra keys (e.g. seed origin) to pass through
        for k, v in item.items():
            rec.setdefault(k, v)
        if rec["id"] or rec["url"] or rec["title"]:
            tracks.append(rec)
    return tracks


# --------------------------------------------------------------------------- #
# ingesting pulls into the permanent registry (SQLite = source of truth)
# --------------------------------------------------------------------------- #
def remember_tracks(conn, tracks: Iterable[Any], *, source: str = "pull") -> dict:
    """Record candidate tracks in the permanent registry as ``previously_seen``.

    Newly seen tracks stay *downloadable* (``previously_seen`` only blocks
    duplicate downloads once they become ``downloaded``); existing tracks keep
    their state and are never downgraded. Accepts ``Track`` objects or dicts.
    Returns ``{inserted, updated}``.
    """
    counts = {"inserted": 0, "updated": 0}
    for t in tracks:
        if hasattr(t, "id"):
            vid, title, artist, url, src = (
                t.id, t.title or "", t.artist or "", t.url or "", t.source or ""
            )
        elif isinstance(t, dict):
            vid, title, artist, url, src = (
                t.get("id") or "", t.get("title") or "", t.get("artist") or "",
                t.get("url") or "", t.get("source") or "",
            )
        else:
            continue
        if not vid:
            continue
        from .finder import normalize_track_meta  # local: avoid import cycle

        artist, title = normalize_track_meta(title, artist)
        created = registry.upsert_track(
            conn, vid, title=title, artist=artist, url=url,
            source=(src or source),
        )
        if created:
            registry.log_event(conn, vid, "seen")
        counts["inserted" if created else "updated"] += 1
    return counts


# --------------------------------------------------------------------------- #
# graph workspace snapshots (import/export)
# --------------------------------------------------------------------------- #
def graph_snapshot(conn, session_id: int) -> dict:
    """A JSON-serializable snapshot of a workspace and the tracks it references.

    Node/edge ids are DB-local, so the snapshot addresses everything by
    **track id** (portable across rebuilds and fresh databases). ``tracks``
    carries the registry metadata needed to recreate entries on import.
    """
    name = conn.execute(
        "SELECT name FROM sessions WHERE id=?", (session_id,)
    ).fetchone()
    track_rows = conn.execute(
        "SELECT DISTINCT track_id FROM graph_nodes WHERE session_id=? ORDER BY id",
        (session_id,),
    ).fetchall()
    tracks = [registry.get_track(conn, r["track_id"]) for r in track_rows]
    edges = conn.execute(
        """
        SELECT pn.track_id AS parent, cn.track_id AS child, e.rank
        FROM graph_edges e
        JOIN graph_nodes pn ON pn.id=e.parent_node
        JOIN graph_nodes cn ON cn.id=e.child_node
        WHERE e.session_id=? ORDER BY e.rank, e.id
        """,
        (session_id,),
    ).fetchall()
    discards = conn.execute(
        "SELECT track_id FROM graph_discards WHERE session_id=?", (session_id,)
    ).fetchall()
    return {
        "session": name["name"] if name else "?",
        "tracks": tracks or [],
        "roots": [r["track_id"] for r in graph.roots(conn, session_id)],
        "edges": [dict(e) for e in edges],
        "discards": [r["track_id"] for r in discards],
    }


def graph_flat(conn, session_id: int, state: str | None = "all") -> list[dict]:
    """Flatten the workspace into a deduped list of its distinct tracks.

    Unlike :func:`graph_snapshot` (a round-trip graph dump), this is a flat
    *candidate* list — one entry per distinct track in the workspace — in the
    same shape ``expand``/``find`` produce, plus its registry ``state`` and
    ``file_path``. Useful for feeding a download batch.

    ``state`` filters by registry state: ``all`` (default), ``downloaded``,
    ``blacklisted``, or ``previously_seen``.
    """
    query = (
        "SELECT DISTINCT t.id, t.state, t.title, t.artist, t.url, t.source, "
        "t.file_path "
        "FROM graph_nodes n JOIN tracks t ON t.id=n.track_id "
        "WHERE n.session_id=?"
    )
    args: list[Any] = [session_id]
    if state and state != "all":
        query += " AND t.state=?"
        args.append(state)
    rows = conn.execute(query + " ORDER BY t.id", args).fetchall()
    return [dict(r) for r in rows]


def _ensure_track(conn, track_id: str) -> None:
    """Make sure a track id exists in the registry so graph FKs hold."""
    if track_id and not registry.track_exists(conn, track_id):
        registry.upsert_track(conn, track_id)


def import_graph_snapshot(conn, session_id: int, data: dict) -> dict:
    """Rebuild a workspace from a snapshot (clears the session first).

    Tracks are (re)created in the registry from the snapshot's metadata,
    preserving the current state of ones that already exist. Returns a summary.
    """
    graph.clear_session(conn, session_id)
    stats = {"tracks": 0, "roots": 0, "edges": 0, "discards": 0,
             "cycle_skipped": 0}

    for t in data.get("tracks", []):
        from .finder import normalize_track_meta  # local: avoid import cycle

        artist, title = normalize_track_meta(
            t.get("title", ""), t.get("artist", "") or None)
        registry.upsert_track(
            conn, t["id"],
            title=title, artist=artist,
            url=t.get("url", ""), source=t.get("source", "") or "snapshot",
        )
        stats["tracks"] += 1

    nodes: dict[str, int] = {}
    for rid in data.get("roots", []):
        _ensure_track(conn, rid)
        nodes[rid] = graph.add_seed(conn, session_id, rid)
        stats["roots"] += 1

    for e in data.get("edges", []):
        parent, child = e.get("parent"), e.get("child")
        if not parent or not child:
            continue
        _ensure_track(conn, parent)
        _ensure_track(conn, child)
        if parent not in nodes:
            nodes[parent] = graph.add_node(conn, session_id, parent)
        if child not in nodes:
            nodes[child] = graph.add_node(conn, session_id, child)
        status = graph.add_edge(conn, session_id, nodes[parent], nodes[child],
                                rank=e.get("rank"))
        if status == "added":
            stats["edges"] += 1
        elif status == "cycle":
            stats["cycle_skipped"] += 1

    for tid in data.get("discards", []):
        _ensure_track(conn, tid)
        graph.discard_track(conn, session_id, tid)
        stats["discards"] += 1

    return stats