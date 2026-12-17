"""Active graph workspace (Pass 3): sessions, nodes, directed edges, discards.

This layer sits *on top of* the permanent registry. Nodes reference registry
tracks by id; the workspace is fully disposable — clearing it cascades through
``graph_nodes`` / ``graph_edges`` / ``graph_discards`` only and never touches
``tracks``.

Design decisions (confirmed with the user):

  * True DAG, multi-parent: a track may appear once as a node in a session with
    several *incoming* edges (reached from different parents). The cycle guard
    rejects any edge that would close a loop (attaching an ancestor as a child).
  * Session-level discard: ``graph_discards`` hides a track for the rest of the
    session and stops other branches re-adding it; the registry record is
    untouched.
  * Second-tier replacement: when attaching a parent's recommendation pool,
    blacklisted (and session-discarded) candidates are skipped and the freed
    slot is filled by the next qualifying candidate from the same ordered pool —
    a blacklisted slot never stays empty.
  * Multi-session ready: sessions are named rows; future work can switch/save
    named workspaces without touching the registry.
"""
from __future__ import annotations

import logging
from typing import Optional

from . import registry
from .registry import utc_now_iso

logger = logging.getLogger(__name__)


def _now() -> str:
    return utc_now_iso()


# --------------------------------------------------------------------------- #
# sessions
# --------------------------------------------------------------------------- #
def get_session(conn, name: str = "default") -> Optional[dict]:
    row = conn.execute("SELECT * FROM sessions WHERE name=?", (name,)).fetchone()
    return dict(row) if row is not None else None


def ensure_session(conn, name: str = "default") -> dict:
    """Return the named session, creating it on first use.

    Race-safe under concurrent writers (the HTTP API runs requests in
    parallel): ``INSERT OR IGNORE`` makes the second racer's insert a no-op
    instead of a UNIQUE-constraint crash, then the row is re-selected.
    """
    s = get_session(conn, name)
    if s is not None:
        return s
    conn.execute(
        "INSERT OR IGNORE INTO sessions (name, created_at) VALUES (?, ?)",
        (name, _now()),
    )
    created = get_session(conn, name)
    if created is not None:  # pragma: no branch - always true post-insert
        return created
    # Only reachable if a concurrent DELETE removed the row between the
    # insert and the select; retry once through the normal path.
    return get_session(conn, name) or ensure_session(conn, name)


def list_sessions(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT s.*, (SELECT COUNT(*) FROM graph_nodes n "
        "WHERE n.session_id=s.id) AS nodes "
        "FROM sessions s ORDER BY s.id"
    ).fetchall()
    return [dict(r) for r in rows]


def active_session(conn) -> Optional[dict]:
    """The current session (``active=1``), or None if none is marked."""
    row = conn.execute(
        "SELECT * FROM sessions WHERE active=1 ORDER BY id LIMIT 1"
    ).fetchone()
    return dict(row) if row is not None else None


def set_active(conn, name: str) -> dict:
    """Mark ``name`` as the current session; unmark all others."""
    s = ensure_session(conn, name)
    conn.execute("UPDATE sessions SET active=0")
    conn.execute("UPDATE sessions SET active=1 WHERE id=?", (s["id"],))
    return get_session(conn, name) or s


def session_has_content(conn, session_id: int) -> bool:
    """True if the session has any nodes, edges or discards (i.e. is non-empty)."""
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM graph_nodes WHERE session_id=?) + "
        "(SELECT COUNT(*) FROM graph_edges WHERE session_id=?) + "
        "(SELECT COUNT(*) FROM graph_discards WHERE session_id=?)",
        (session_id, session_id, session_id),
    ).fetchone()
    return int(row[0]) > 0


def mint_session(conn) -> dict:
    """Create a new auto-named session (``graph_<n>``), unique and unused.

    Used by ``graph new`` (no ``--session``) so each new graph is its own tab
    instead of reusing/clearing an existing one.
    """
    highest = 0
    for row in conn.execute("SELECT name FROM sessions"):
        name = row["name"]
        if name.startswith("graph_"):
            try:
                highest = max(highest, int(name[len("graph_"):]))
            except ValueError:
                pass
    return ensure_session(conn, f"graph_{highest + 1}")


def delete_session(conn, name: str) -> bool:
    """Delete a session and everything linked to it (nodes/edges/discards).

    The permanent registry (``tracks``) is untouched — deleting a session only
    removes that workspace's graph data via FK cascade.
    """
    s = get_session(conn, name)
    if s is None:
        return False
    conn.execute("DELETE FROM sessions WHERE id=?", (s["id"],))
    return True


def resolve_session(conn, name: Optional[str] = None) -> dict:
    """Resolve the session a command should operate on.

    An explicit ``name`` wins; otherwise the currently-active session is used,
    falling back to ``default``. This is what lets a frontend (or the CLI) run
    ``graph use --session NAME`` to switch tabs and then operate on that graph
    without repeating ``--session``.
    """
    if name:
        return ensure_session(conn, name)
    current = active_session(conn)
    if current is not None:
        return current
    return ensure_session(conn, "default")


# --------------------------------------------------------------------------- #
# nodes
# --------------------------------------------------------------------------- #
def get_node(conn, session_id: int, node_id: int) -> Optional[dict]:
    row = conn.execute(
        "SELECT n.*, t.title, t.artist, t.state FROM graph_nodes n "
        "JOIN tracks t ON t.id=n.track_id "
        "WHERE n.id=? AND n.session_id=?",
        (node_id, session_id),
    ).fetchone()
    return dict(row) if row is not None else None


def find_node_by_track(conn, session_id: int, track_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT n.*, t.title, t.artist, t.state FROM graph_nodes n "
        "JOIN tracks t ON t.id=n.track_id "
        "WHERE n.session_id=? AND n.track_id=?",
        (session_id, track_id),
    ).fetchone()
    return dict(row) if row is not None else None


def add_node(conn, session_id: int, track_id: str,
             position: Optional[int] = None) -> int:
    """Add (or return the existing) node for ``track_id`` in this session.

    The track must already exist in the permanent registry (FK); use
    :func:`remember_candidate` / registry.upsert_track first.
    """
    existing = find_node_by_track(conn, session_id, track_id)
    if existing is not None:
        return existing["id"]
    cur = conn.execute(
        "INSERT INTO graph_nodes (session_id, track_id, position, added_at) "
        "VALUES (?,?,?,?)",
        (session_id, track_id, position, _now()),
    )
    return int(cur.lastrowid)


def add_seed(conn, session_id: int, track_id: str,
             position: Optional[int] = None) -> int:
    """Register a root node (a user-selected seed track)."""
    return add_node(conn, session_id, track_id, position=position)


# --------------------------------------------------------------------------- #
# edges + cycle prevention
# --------------------------------------------------------------------------- #
def would_create_cycle(conn, session_id: int, parent_node: int,
                       child_node: int) -> bool:
    """True if adding ``parent_node -> child_node`` would close a loop.

    Detecting it: the new edge closes a cycle iff the parent is already a
    *descendant* of the child (a path child -> ... -> parent exists), i.e.
    attaching an ancestor as a child. Walk descendants of ``child_node`` with a
    recursive CTE — fast subtree reachability, no infinite loop possible.
    """
    if parent_node == child_node:
        return True
    row = conn.execute(
        """
        WITH RECURSIVE reach(x) AS (
            SELECT child_node FROM graph_edges
              WHERE parent_node=? AND session_id=?
            UNION
            SELECT e.child_node FROM graph_edges e
              JOIN reach r ON e.parent_node=r.x
              WHERE e.session_id=?
        )
        SELECT 1 FROM reach WHERE x=? LIMIT 1
        """,
        (child_node, session_id, session_id, parent_node),
    ).fetchone()
    return row is not None


def add_edge(conn, session_id: int, parent_node: int, child_node: int,
             rank: Optional[int] = None) -> str:
    """Create ``parent_node -> child_node``; returns a status string.

    Statuses: ``'added'``, ``'exists'`` (edge already present), ``'cycle'``
    (would close a loop — skipped, the node is already an ancestor), or raises
    ValueError on a self-loop (parent_node == child_node).
    """
    if parent_node == child_node:
        raise ValueError("cannot add a self-loop edge")
    dup = conn.execute(
        "SELECT 1 FROM graph_edges WHERE session_id=? AND parent_node=? "
        "AND child_node=?",
        (session_id, parent_node, child_node),
    ).fetchone()
    if dup is not None:
        return "exists"
    if would_create_cycle(conn, session_id, parent_node, child_node):
        return "cycle"
    conn.execute(
        "INSERT INTO graph_edges (session_id, parent_node, child_node, rank, "
        "recommended_at) VALUES (?,?,?,?,?)",
        (session_id, parent_node, child_node,
         rank if rank is not None else _next_rank(conn, session_id, parent_node),
         _now()),
    )
    return "added"


def _next_rank(conn, session_id: int, parent_node: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(rank), -1) + 1 FROM graph_edges "
        "WHERE session_id=? AND parent_node=?",
        (session_id, parent_node),
    ).fetchone()
    return int(row[0])


# --------------------------------------------------------------------------- #
# discards (session-level, non-destructive to the registry)
# --------------------------------------------------------------------------- #
def is_discarded(conn, session_id: int, track_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM graph_discards WHERE session_id=? AND track_id=?",
        (session_id, track_id),
    ).fetchone()
    return row is not None


def discard_track(conn, session_id: int, track_id: str) -> bool:
    """Record ``track_id`` as discarded in this session (prevents re-add).

    The track is registered in the permanent registry if unknown (as
    ``previously_seen``) so the graph_discards FK is satisfied — the discard is
    a workspace-level marker and never deletes a registry record.
    """
    if is_discarded(conn, session_id, track_id):
        return False
    if not registry.track_exists(conn, track_id):
        registry.upsert_track(conn, track_id)
    conn.execute(
        "INSERT INTO graph_discards (session_id, track_id, discarded_at) "
        "VALUES (?,?,?)",
        (session_id, track_id, _now()),
    )
    return True


def parents_of(conn, session_id: int, node_id: int) -> list[int]:
    """Direct parent node ids of ``node_id`` (incoming edges, ranked)."""
    rows = conn.execute(
        "SELECT parent_node FROM graph_edges "
        "WHERE session_id=? AND child_node=? ORDER BY rank, id",
        (session_id, node_id),
    ).fetchall()
    return [int(r["parent_node"]) for r in rows]


def discard_node(conn, session_id: int, node_id: int) -> Optional[str]:
    """Remove a node from the workspace and prevent its re-add this session.

    Deleting the node cascades its edges (both incoming and outgoing); the
    branch it sat on is then **relinked** so the hierarchy survives:

    * **leaf** (no children): just removed — its incoming edge goes with it;
    * **middle** (has parent(s) and children): every direct child is re-parented
      onto each direct parent, so the branch stays connected (rank order kept);
    * **root** (no parent, children): its outgoing edges go with it, so the
      direct children become independent top-level roots while keeping all of
      their own downstream links.

    Cycle-creating and duplicate reconnect edges are skipped (``add_edge``'s own
    guards), so a multi-parent DAG never gains a loop. Returns the track id, or
    None if the node is unknown.
    """
    node = get_node(conn, session_id, node_id)
    if node is None:
        return None
    parents = parents_of(conn, session_id, node_id)
    children = [dict(r) for r in conn.execute(
        "SELECT child_node, rank FROM graph_edges "
        "WHERE session_id=? AND parent_node=? ORDER BY rank, id",
        (session_id, node_id),
    ).fetchall()]
    discard_track(conn, session_id, node["track_id"])
    conn.execute("DELETE FROM graph_nodes WHERE id=? AND session_id=?",
                 (node_id, session_id))
    for parent in parents:
        for child in children:
            child_node = int(child["child_node"])
            if child_node == parent:
                continue                       # would be a self-loop
            if would_create_cycle(conn, session_id, parent, child_node):
                continue
            add_edge(conn, session_id, parent, child_node, rank=child["rank"])
    return node["track_id"]


# --------------------------------------------------------------------------- #
# workspace lifecycle
# --------------------------------------------------------------------------- #
def clear_session(conn, session_id: int) -> None:
    """Wipe the workspace: all nodes (edges cascade) + discards.

    The permanent registry is never touched (nodes only *reference* tracks).
    """
    conn.execute("DELETE FROM graph_nodes WHERE session_id=?", (session_id,))
    conn.execute("DELETE FROM graph_discards WHERE session_id=?", (session_id,))


# --------------------------------------------------------------------------- #
# queries: roots / children / subtrees
# --------------------------------------------------------------------------- #
def roots(conn, session_id: int) -> list[dict]:
    """Nodes with no incoming edges (the graph's entry points)."""
    rows = conn.execute(
        """
        SELECT n.*, t.title, t.artist, t.state
        FROM graph_nodes n JOIN tracks t ON t.id=n.track_id
        WHERE n.session_id=? AND NOT EXISTS (
            SELECT 1 FROM graph_edges e
            WHERE e.session_id=n.session_id AND e.child_node=n.id
        )
        ORDER BY n.position, n.id
        """,
        (session_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def children_of(conn, session_id: int, node_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT e.rank, n.*, t.title, t.artist, t.state
        FROM graph_edges e
        JOIN graph_nodes n ON n.id=e.child_node
        JOIN tracks t ON t.id=n.track_id
        WHERE e.session_id=? AND e.parent_node=?
        ORDER BY e.rank, n.id
        """,
        (session_id, node_id),
    ).fetchall()
    return [dict(r) for r in rows]


def descendants(conn, session_id: int, node_id: int) -> list[int]:
    """All node ids reachable from ``node_id`` (recursive CTE subtree query)."""
    rows = conn.execute(
        """
        WITH RECURSIVE reach(x) AS (
            SELECT child_node FROM graph_edges
              WHERE parent_node=? AND session_id=?
            UNION
            SELECT e.child_node FROM graph_edges e
              JOIN reach r ON e.parent_node=r.x
              WHERE e.session_id=?
        )
        SELECT x FROM reach ORDER BY x
        """,
        (node_id, session_id, session_id),
    ).fetchall()
    return [int(r["x"]) for r in rows]


def subtree(conn, session_id: int, root_node_id: int) -> dict:
    """Nested tree ``{node, children: [...]}`` under ``root_node_id``."""
    node = get_node(conn, session_id, root_node_id)
    if node is None:
        return {}
    return {
        "node": node,
        "children": [
            subtree(conn, session_id, c["id"]) for c in children_of(conn, session_id, root_node_id)
        ],
    }


def tree(conn, session_id: int) -> list[dict]:
    """Every root subtree in the session (each root is a separate tree)."""
    return [subtree(conn, session_id, r["id"]) for r in roots(conn, session_id)]


def session_stats(conn, session_id: int) -> dict:
    """Summary of the workspace + registry state (for status/reporting)."""
    get_row = conn.execute(
        "SELECT name FROM sessions WHERE id=?", (session_id,)
    ).fetchone()
    nodes = conn.execute(
        "SELECT COUNT(*) FROM graph_nodes WHERE session_id=?", (session_id,)
    ).fetchone()[0]
    edges = conn.execute(
        "SELECT COUNT(*) FROM graph_edges WHERE session_id=?", (session_id,)
    ).fetchone()[0]
    discards = conn.execute(
        "SELECT COUNT(*) FROM graph_discards WHERE session_id=?", (session_id,)
    ).fetchone()[0]
    return {
        "session": get_row["name"] if get_row else "?",
        "nodes": int(nodes),
        "edges": int(edges),
        "discards": int(discards),
        "roots": len(roots(conn, session_id)),
        "registry": registry.count_by_state(conn),
    }


# --------------------------------------------------------------------------- #
# growing the graph from YouTube recommendations
# --------------------------------------------------------------------------- #
def remember_candidate(conn, track) -> None:
    """Record a recommended candidate in the permanent registry.

    New tracks become ``previously_seen`` (they now block duplicate downloads);
    existing tracks keep their state (a downloaded/blacklisted track can still
    appear as a node — only ``download`` is blocked by the registry).

    Metadata is normalized at save time (see :func:`finder.normalize_track_meta`)
    so a raw ``Artist - Title`` title is split into clean ``artist``/``title``
    before it reaches SQLite.
    """
    from .finder import normalize_track_meta

    artist, title = normalize_track_meta(track.title, track.artist)
    registry.upsert_track(
        conn,
        track.id,
        title=title,
        artist=artist,
        url=track.url,
        source=track.source,
    )


def _session_track_keys(conn, session_id: int) -> set:
    """Normalized (artist, title) keys of every track already in the session.

    Used to refuse a candidate that is a duplicate of an existing node — e.g. an
    "Official Audio" upload of a song already present as an "Official Video".
    """
    from .finder import normalized_track_key

    rows = conn.execute(
        "SELECT t.title, t.artist FROM graph_nodes n "
        "JOIN tracks t ON t.id=n.track_id WHERE n.session_id=?",
        (session_id,),
    ).fetchall()
    return {normalized_track_key(r["title"], r["artist"]) for r in rows}


def attach_candidates(conn, session_id: int, parent_node_id: int,
                      candidates, count: int, *, max_duration: int | None = None) -> dict:
    """Attach an *ordered* recommendation pool as children of ``parent_node_id``.

    Second-tier replacement semantics: blacklisted and session-discarded
    candidates are skipped, and the freed slot is filled by the next qualifying
    candidate from the same ordered pool — the slot is never left empty.
    Candidates already in the session are linked as extra parents (multi-parent
    DAG); a candidate that is an ancestor is skipped (cycle guard). A candidate
    whose normalized {artist, title} already exists as a node in the session is
    treated as a duplicate and skipped (different video ids of the same song).

    ``max_duration`` (seconds): when a candidate's known duration exceeds it the
    candidate is session-discarded via the discard flow (so it is excluded from
    the graph and never re-suggested) and the freed slot is filled by the next
    candidate drawn from this PARENT's queue — never from the discarded video.

    Returns ``{attached: [track dicts], summary: {...}}``.
    """
    parent = get_node(conn, session_id, parent_node_id)
    if parent is None:
        raise ValueError(f"parent node {parent_node_id} not in session {session_id}")

    stats = {"attached": 0, "new_nodes": 0, "reused_nodes": 0,
             "blacklisted_swapped": 0, "discarded_skipped": 0, "duration_filtered": 0,
             "already_linked": 0, "cycle_skipped": 0, "duplicate_skipped": 0}
    attached: list[dict] = []
    existing_keys = _session_track_keys(conn, session_id)

    for cand in candidates:
        if stats["attached"] >= count:
            break
        if is_discarded(conn, session_id, cand.id):
            stats["discarded_skipped"] += 1
            continue
        if max_duration and cand.duration is not None and cand.duration > max_duration:
            # Over-long mix/set: reject it for this session so it is never
            # rendered or re-suggested, then pull the NEXT candidate from this
            # same parent queue to fill the slot.
            if not registry.track_exists(conn, cand.id):
                registry.upsert_track(conn, cand.id, title=cand.title,
                                      artist=cand.artist)
            discard_track(conn, session_id, cand.id)
            stats["duration_filtered"] += 1
            continue
        if registry.blacklisted_ids(conn, [cand.id]):
            # second-tier replacement: slide the next candidate into this slot
            stats["blacklisted_swapped"] += 1
            continue
        remember_candidate(conn, cand)
        child = find_node_by_track(conn, session_id, cand.id)
        is_new = child is None
        # A genuinely NEW video id that is a duplicate of an existing song in
        # this session (same normalized artist + clean title) is skipped. The
        # same id is still allowed to reuse its node as a multi-parent.
        if is_new:
            from .finder import normalize_track_meta, normalized_track_key

            n_artist, n_title = normalize_track_meta(cand.title, cand.artist)
            key = normalized_track_key(n_title, n_artist)
            if key in existing_keys:
                stats["duplicate_skipped"] += 1
                continue
            existing_keys.add(key)
        child_id = add_node(conn, session_id, cand.id)
        if child_id == parent_node_id:
            # the candidate IS the parent itself — skip (cannot self-loop)
            stats["cycle_skipped"] += 1
            continue
        status = add_edge(conn, session_id, parent_node_id, child_id)
        if status == "cycle":
            stats["cycle_skipped"] += 1
            continue
        if status == "exists":
            stats["already_linked"] += 1
            continue
        stats["attached"] += 1
        if is_new:
            stats["new_nodes"] += 1
        else:
            stats["reused_nodes"] += 1
        track = registry.get_track(conn, cand.id)
        attached.append(track)

    return {"attached": attached, "summary": stats}


def expand_node(conn, cfg: dict, session_id: int, node_id: int, *,
                count: int | None = None) -> dict:
    """Pull YouTube recommendations for a node and attach them as children.

    ``count`` defaults to the configured ``branching_count`` (the number of
    child nodes generated when expanding a node), so a settings change is
    honored immediately by every subsequent expansion even when the caller
    omits ``count``. Requests ``2 * count`` candidates so blacklist/discard
    replacements have headroom (second-tier swap) and still fill ``count``
    child slots.
    """
    from .finder import find_radio_for

    if not count:
        try:
            count = int(cfg.get("branching_count") or 10)
        except (TypeError, ValueError):
            count = 10
    node = get_node(conn, session_id, node_id)
    if node is None:
        raise ValueError(f"node {node_id} not in session {session_id}")
    pool = find_radio_for(node["track_id"], cfg, limit=max(count * 2, count + 2))
    max_duration = cfg.get("max_track_duration_seconds")
    if not max_duration:
        max_duration = None
    return attach_candidates(conn, session_id, node_id, pool, count,
                             max_duration=max_duration)