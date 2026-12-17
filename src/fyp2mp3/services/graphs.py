"""Graph workspace service: sessions, nodes, edges, discards, import/export.

Extracted from the ``_cmd_graph`` body in ``cli.py`` so both the CLI and the
HTTP API share one implementation with no printing/prompting. Domain module
``graph.py`` remains the raw connection-level API; this layer adds the
command-shaped workflows (new/expand/discard/clear/export/import/use/...)
returning plain dicts.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

from .. import db, graph, jsonio, registry, scheduler, session_io
from . import ConflictError, InvalidInputError, NotFoundError
from ._common import canon_video_id

STATES = ("all", "downloaded", "blacklisted", "previously_seen")


def _canon_id(value: str | None) -> str | None:
    """Normalize an input: a YouTube URL -> video id, or a bare id as-is."""
    return canon_video_id(value)


def session_stats_nodes(conn, session_id: int) -> int:
    """Number of nodes in a session (lightweight, no full stats dict)."""
    return int(conn.execute(
        "SELECT COUNT(*) FROM graph_nodes WHERE session_id=?", (session_id,)
    ).fetchone()[0])


# --------------------------------------------------------------------------- #
# session management
# --------------------------------------------------------------------------- #
def list_sessions(cfg: dict) -> list[dict]:
    """All sessions with node counts; ``active`` normalized to a bool."""
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        rows = graph.list_sessions(conn)
    out = []
    for r in rows:
        r = dict(r)
        r["active"] = bool(r.get("active"))
        out.append(r)
    return out


def get_session(cfg: dict, name: str) -> dict:
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.get_session(conn, name)
    if s is None:
        raise NotFoundError(f"no such session: {name}")
    s = dict(s)
    s["active"] = bool(s.get("active"))
    return s


def use_session(cfg: dict, name: str) -> dict:
    """Switch the current (active) session — the 'graph tab' pointer."""
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.set_active(conn, name)
    s = dict(s)
    s["active"] = bool(s.get("active"))
    return s


def resolve_session(cfg: dict, name: Optional[str] = None) -> dict:
    """The session a command should operate on (explicit name > active > default)."""
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        return graph.resolve_session(conn, name)


def delete_session(cfg: dict, name: str) -> dict:
    """Remove a session and its graph data (registry untouched)."""
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        if not graph.delete_session(conn, name):
            raise NotFoundError(f"no such session: {name}")
    return {"session": name, "deleted": True}


def create_session(cfg: dict, name: Optional[str] = None) -> dict:
    """Create an empty session (auto-named when ``name`` is None) and make it
    the active tab — the 'Start empty session' flow."""
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.mint_session(conn) if not name else graph.ensure_session(
            conn, name)
        graph.set_active(conn, s["name"])
        row = graph.get_session(conn, s["name"])
        row = dict(row) if row else {}
        row["active"] = bool(row.get("active"))
        row["nodes"] = session_stats_nodes(conn, row["id"])
    return row


def rename_session(cfg: dict, old: str, new: str) -> dict:
    """Rename a session in place (id, nodes, edges, discards all preserved)."""
    new = (new or "").strip()
    if not new:
        raise InvalidInputError("a new session name is required")
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.get_session(conn, old)
        if s is None:
            raise NotFoundError(f"no such session: {old}")
        if new == old:
            out = dict(s)
            out["active"] = bool(out.get("active"))
            return out
        if graph.get_session(conn, new) is not None:
            raise ConflictError(f"session '{new}' already exists")
        conn.execute("UPDATE sessions SET name=? WHERE id=?", (new, s["id"]))
        row = graph.get_session(conn, new)
    row = dict(row) if row else {}
    row["active"] = bool(row.get("active"))
    return row


def stats(cfg: dict, session: Optional[str] = None) -> dict:
    """Node/edge/discard/root counts + registry counts for one session."""
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.resolve_session(conn, session)
        return graph.session_stats(conn, s["id"])


# --------------------------------------------------------------------------- #
# graph construction
# --------------------------------------------------------------------------- #
def new_graph(cfg: dict, seed_ids: list[str], *,
              session: Optional[str] = None, force: bool = False) -> dict:
    """Seed a fresh graph (the ``graph new`` workflow).

    Behavior (mirrors the CLI contract, minus prompting):

    - With ``session=None``: always mints a brand-new auto-named session
      (``graph_<n>``) — each graph is its own tab — and makes it active.
    - With an explicit ``session``: an existing session with content is only
      rewritten when ``force=True``; otherwise ConflictError is raised (the
      HTTP surface maps this to 409; the interactive CLI confirms first).
    - Seeds not yet in the registry are recorded as ``previously_seen``.

    Returns ``{session, session_id, seeded, added_seeds, roots}``.
    """
    ids = [v for v in (_canon_id(s) for s in seed_ids) if v]
    if not ids:
        raise InvalidInputError(
            "graph new needs at least one seed id (a downloaded track or youtube id)"
        )
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        if session:
            sess = graph.ensure_session(conn, session)
            if graph.session_has_content(conn, sess["id"]) and not force:
                raise ConflictError(
                    f"session '{sess['name']}' already exists with "
                    f"{session_stats_nodes(conn, sess['id'])} node(s); "
                    f"retry with force=true to rewrite it"
                )
        else:
            sess = graph.mint_session(conn)
        graph.clear_session(conn, sess["id"])
        graph.set_active(conn, sess["name"])
        seeded, added = [], []
        for vid in ids:
            if not registry.track_exists(conn, vid):
                registry.upsert_track(conn, vid, source="seed")
                added.append(vid)
            graph.add_seed(conn, sess["id"], vid)
            seeded.append(vid)
        roots = len(graph.roots(conn, sess["id"]))
        name = sess["name"]
        sid = sess["id"]
    return {
        "session": name,
        "session_id": sid,
        "seeded": seeded,
        "added_seeds": added,
        "roots": roots,
    }


def create_mixed_session(
    cfg: dict,
    *,
    links: Optional[list[str]] = None,
    library_ids: Optional[list[str]] = None,
    folders: Optional[list[str]] = None,
    session: Optional[str] = None,
    force: bool = False,
) -> dict:
    """Seed a session from mixed sources (YouTube links + local-library track
    ids + folder paths), deduped across all sources by resolved video id.

    Every deduped track becomes an independent top-level root node — the graph
    natively supports multiple roots (nodes with no incoming edges), so no
    synthetic parent is needed.

    - **Links**: canonicalized to video ids; their metadata is resolved best-
      effort (registry first, throttled live fetch otherwise) so a link that
      matches a known track keeps the library's metadata/downloaded status.
      Unrecognizable references are reported in ``skipped.invalid_links`` and
      skipped.
    - **Library ids**: canonicalized (they are already video ids).
    - **Folders**: validated (missing/non-directory paths are reported in
      ``skipped.missing_folders`` and skipped) then scanned recursively with
      the same local-library scanner (embedded id first, ``[ID]`` filename
      fallback) so nested subfolders count. Files with no discoverable id are
      counted in ``skipped.skipped_no_id``; folders that yield no supported
      audio are reported in ``skipped.empty_folders``.

    Dedup happens by video id across ALL three panels, first occurrence wins
    (library/downloaded tracks are therefore preferred over a matching link or
    folder hit).

    When no valid source survives (every folder missing/empty and no links or
    library ids), raises ``InvalidInputError`` explaining why, so the caller
    keeps the setup UI open. Returns the ``new_graph`` result plus
    ``skipped`` detail.
    """
    from .. import bootstrap
    from ..finder import extract_video_id
    from . import discovery

    links = [x for x in (links or []) if (x or "").strip()]
    library_ids = [x for x in (library_ids or []) if (x or "").strip()]
    folders = [os.path.expanduser(x) for x in (folders or []) if (x or "").strip()]

    skipped: dict[str, Any] = {
        "invalid_links": [],
        "missing_folders": [],
        "empty_folders": [],
        "skipped_no_id": 0,
        "duplicates": 0,
    }

    # 1) YouTube links -> video ids. Strict: a link must be a YouTube URL or a
    #    bare 11-char video id (``extract_video_id`` — unlike ``_canon_id``,
    #    which lets arbitrary strings pass through). Invalid references are
    #    reported + skipped. Metadata is enriched best-effort; a failing fetch
    #    must never abort the whole batch — the id still works as a seed via
    #    registry.upsert_track.
    link_ids: list[str] = []
    for ref in links:
        vid = extract_video_id(ref.strip())
        if not vid:
            skipped["invalid_links"].append(ref)
            continue
        try:
            discovery.resolve_track_reference(cfg, ref)  # registry-first, fetch
        except Exception:  # noqa: BLE001 — a bad link must not abort the batch
            pass
        link_ids.append(vid)

    # 2) library track ids -> canonical ids.
    lib_ids = [v for v in (_canon_id(x) for x in library_ids) if v]

    # 3) folders: validate + recursively scan for supported audio files.
    folder_ids: list[str] = []
    db.ensure_db(cfg)
    for folder in folders:
        if not Path(folder).is_dir():
            skipped["missing_folders"].append(folder)
            continue
        records = bootstrap.scan_local_library(folder)
        skipped["skipped_no_id"] += sum(
            1 for r in records if not r.get("video_id"))
        found = [r["video_id"] for r in records if r.get("video_id")]
        if not found:
            skipped["empty_folders"].append(folder)
        folder_ids.extend(found)

    # 4) dedup across ALL sources by video id; first occurrence wins so a
    #    library/downloaded track is preferred over a matching link/folder hit.
    ordered: list[str] = []
    seen: set[str] = set()
    for vid in [*lib_ids, *folder_ids, *link_ids]:
        if vid in seen:
            skipped["duplicates"] += 1
            continue
        seen.add(vid)
        ordered.append(vid)

    if not ordered:
        raise InvalidInputError(_mixed_empty_reason(skipped))

    result = new_graph(cfg, ordered, session=session, force=force)
    result["skipped"] = skipped
    return result


def _mixed_empty_reason(skipped: dict) -> str:
    """Human-readable reason nothing could be imported (for the API toast)."""
    parts: list[str] = []
    mf = skipped.get("missing_folders") or []
    if mf:
        names = ", ".join((p.split("/")[-1] or p) for p in mf)
        parts.append(f"{len(mf)} folder path(s) do not exist: {names}")
    ef = skipped.get("empty_folders") or []
    if ef:
        parts.append(f"{len(ef)} valid folder(s) contained no supported audio files")
    il = skipped.get("invalid_links") or []
    if il:
        parts.append(f"{len(il)} link(s) were not recognizable YouTube references")
    if not parts:
        return "no sources to create a session from"
    return "nothing could be imported — " + "; ".join(parts) + "."


def expand_node(cfg: dict, track_id: str, *, count: int | None = None,
                session: Optional[str] = None) -> dict:
    """Pull YouTube recommendations under a node (the ``graph expand`` flow).

    ``count`` defaults to the configured ``branching_count`` mirror (see
    ``graph.expand_node``) so the UI's Node Expansion setting is honored
    without the frontend re-sending it on every call.

    The target is addressed by **track id** (URLs are canonicalized). When the
    track has no node yet in the session it is added as a new seed root first —
    matching ``graph expand``'s auto-seed behavior.

    The YouTube radio pull runs at ``INTERACTIVE`` scheduler priority (this is
    the frontend's Expand button): it queues ahead of the download queue and
    background fetches, and runs as soon as the active download's slot frees.
    The DB bookkeeping before/after the pull stays outside the slot.
    """
    vid = _canon_id(track_id)
    if not vid:
        raise InvalidInputError("could not parse a track id")
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.resolve_session(conn, session)
        sid = s["id"]
        node = graph.find_node_by_track(conn, sid, vid)
        if node is None:
            if not registry.track_exists(conn, vid):
                registry.upsert_track(conn, vid, source="seed")
            node_id = graph.add_seed(conn, sid, vid)
            node = graph.get_node(conn, sid, node_id)
        with scheduler.slot(scheduler.Priority.INTERACTIVE,
                            f"expand {vid}"):
            res = graph.expand_node(conn, cfg, sid, node["id"], count=count)
        res["session"] = s["name"]
        res["parent"] = vid
    return res


def discard_tracks(cfg: dict, track_ids: list[str], *,
                   session: Optional[str] = None) -> dict:
    """Hide tracks for this session only (nodes removed, discards recorded).

    Each removed node's branch is relinked so the hierarchy stays intact: a
    middle node's children are re-parented onto its parent, and a root's
    children become independent roots (see ``graph.discard_node``).
    """
    ids = [v for v in (_canon_id(t) for t in track_ids) if v]
    if not ids:
        raise InvalidInputError("graph discard needs at least one track id")
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.resolve_session(conn, session)
        sid = s["id"]
        removed, recorded = [], 0
        for vid in ids:
            node = graph.find_node_by_track(conn, sid, vid)
            if node is not None:
                graph.discard_node(conn, sid, node["id"])
                removed.append(vid)
            elif graph.discard_track(conn, sid, vid):
                recorded += 1
    return {
        "session": s["name"],
        "removed_nodes": removed,
        "recorded_discards": recorded,
    }


def clear_graph(cfg: dict, session: Optional[str] = None) -> dict:
    """Wipe a workspace's nodes/edges/discards (permanent registry untouched)."""
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.resolve_session(conn, session)
        graph.clear_session(conn, s["id"])
    return {"session": s["name"], "cleared": True}


# --------------------------------------------------------------------------- #
# graph data reads (CLI show + API payloads)
# --------------------------------------------------------------------------- #
def tree(cfg: dict, session: Optional[str] = None) -> list[dict]:
    """Nested ``{node, children: [...]}`` trees for every root (CLI shape)."""
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.resolve_session(conn, session)
        return graph.tree(conn, s["id"])


def graph_snapshot(cfg: dict, session: Optional[str] = None) -> dict:
    """Portable round-trip snapshot (tracks/roots/edges/discards by track id)."""
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.resolve_session(conn, session)
        snap = jsonio.graph_snapshot(conn, s["id"])
        snap["session_id"] = s["id"]
        return snap


def graph_rows(cfg: dict, session: Optional[str] = None) -> dict:
    """Raw graph rows in **track-id space** (the G6 adapter's input shape).

    Returns ``{session, tracks, edges, roots, discards, stats}`` where:

    - ``tracks``: one registry row per distinct node track (full metadata);
    - ``edges``: ``{parent, child, rank, recommended_at}`` by track id, ranked;
    - ``roots``/``discards``: track ids.

    Pure reads — no payload formatting (that is ``g6.graph_payload``'s job).
    """
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.resolve_session(conn, session)
        sid = s["id"]
        track_rows = conn.execute(
            "SELECT DISTINCT t.* FROM graph_nodes n JOIN tracks t ON t.id=n.track_id "
            "WHERE n.session_id=? ORDER BY t.id",
            (sid,),
        ).fetchall()
        edge_rows = conn.execute(
            """
            SELECT pn.track_id AS parent, cn.track_id AS child,
                   e.rank, e.recommended_at
            FROM graph_edges e
            JOIN graph_nodes pn ON pn.id=e.parent_node
            JOIN graph_nodes cn ON cn.id=e.child_node
            WHERE e.session_id=? ORDER BY e.rank, e.id
            """,
            (sid,),
        ).fetchall()
        discard_rows = conn.execute(
            "SELECT track_id FROM graph_discards WHERE session_id=? ORDER BY track_id",
            (sid,),
        ).fetchall()
        return {
            "session": s,
            "tracks": [dict(r) for r in track_rows],
            "edges": [dict(r) for r in edge_rows],
            "roots": [r["track_id"] for r in graph.roots(conn, sid)],
            "discards": [r["track_id"] for r in discard_rows],
            "stats": graph.session_stats(conn, sid),
        }


def graph_flat(cfg: dict, session: Optional[str] = None,
               state: str = "all") -> list[dict]:
    """Deduped flat candidate list of the workspace's distinct tracks.

    ``state`` filters by registry state (``all``|``downloaded``|
    ``blacklisted``|``previously_seen``).
    """
    if state not in STATES:
        raise InvalidInputError(
            f"unknown state filter {state!r}; expected one of {STATES}"
        )
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.resolve_session(conn, session)
        return jsonio.graph_flat(conn, s["id"], state=state)


def export_graph(cfg: dict, path: str, *, flat: bool = False,
                 state: str = "all", session: Optional[str] = None) -> dict:
    """Write a graph snapshot (or flat list) to a JSON file (the export flow)."""
    target = Path(path)
    if flat:
        items = graph_flat(cfg, session, state=state)
        payload: Any = items
        count = len(items)
    else:
        snap = graph_snapshot(cfg, session)
        payload = snap
        count = len(snap.get("tracks", []))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {"path": str(target), "tracks": count, "flat": flat}


def import_graph(cfg: dict, path: str, session: Optional[str] = None) -> dict:
    """Rebuild a workspace from a snapshot file (clears the session first)."""
    source = Path(path)
    if not source.exists():
        raise NotFoundError(f"no such file: {path}")
    data = json.loads(source.read_text(encoding="utf-8"))
    return import_snapshot(cfg, data, session=session)


def import_snapshot(cfg: dict, snapshot: dict,
                    session: Optional[str] = None) -> dict:
    """Rebuild a workspace from an inline snapshot dict (API import flow)."""
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.resolve_session(conn, session)
        stats = jsonio.import_graph_snapshot(conn, s["id"], snapshot)
        stats["session"] = s["name"]
    return stats


# --------------------------------------------------------------------------- #
# shareable session export / import (versioned JSON; see session_io)
# --------------------------------------------------------------------------- #
def export_session(cfg: dict, session: Optional[str] = None, *,
                   downloaded_only: bool = False,
                   exclude_blacklisted: bool = False,
                   include_discards: bool = False) -> dict:
    """Build the portable, versioned export payload for one session.

    Only static, shareable data travels: track ids + title/artist/url/source,
    the recommendation edges, roots and (optionally) the hidden tracks. No file
    paths, no artwork, no per-install registry state — see ``session_io``.
    """
    from . import system

    rows = graph_rows(cfg, session)
    try:
        app_version = str(system.app_version().get("version") or "")
    except Exception:  # noqa: BLE001 — version stamping must never fail an export
        app_version = ""
    return session_io.build_export(
        session=(rows.get("session") or {}).get("name") or "session",
        tracks=rows["tracks"],
        edges=rows["edges"],
        roots=rows["roots"],
        discards=rows["discards"],
        options={
            "downloaded_only": downloaded_only,
            "exclude_blacklisted": exclude_blacklisted,
            "include_discards": include_discards,
        },
        app_version=app_version,
        exported_at=registry.utc_now_iso(),
    )


def export_session_file(cfg: dict, path: str, session: Optional[str] = None,
                        *, downloaded_only: bool = False,
                        exclude_blacklisted: bool = False,
                        include_discards: bool = False) -> dict:
    """Write :func:`export_session` to a JSON file (CLI/server-side flow)."""
    payload = export_session(
        cfg, session, downloaded_only=downloaded_only,
        exclude_blacklisted=exclude_blacklisted,
        include_discards=include_discards)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    return {
        "path": str(target),
        "session": payload["session"],
        "tracks": payload["stats"]["tracks"],
        "edges": payload["stats"]["edges"],
        "format_version": payload["format_version"],
        "written": True,
    }


def _free_session_name(conn, base: str) -> str:
    """``base`` when unused, else ``base (2)``, ``base (3)``, …"""
    name = base
    i = 2
    while graph.get_session(conn, name) is not None:
        name = f"{base} ({i})"
        i += 1
    return name


def import_session(cfg: dict, payload: Any, *, name: Optional[str] = None,
                   force: bool = False,
                   fallback_name: Optional[str] = None) -> dict:
    """Create a **new** session from an exported session document.

    ``payload`` may be the versioned v1 envelope, a legacy snapshot or a bare
    flat track list (see ``session_io.parse_export``). The session name comes
    from ``name``, else the file's own session name; an existing session is
    never silently overwritten — a free ``name (2)`` variant is used unless
    ``force`` is passed.

    Track rows are upserted into the registry, so tracks the receiver already
    has **keep their own state** (a downloaded library track stays downloaded);
    everything else arrives as ``previously_seen``. Returns the new session
    name plus import stats/warnings.
    """
    try:
        parsed = session_io.parse_export(payload)
    except ValueError as exc:
        raise InvalidInputError(str(exc)) from None
    if not parsed["tracks"]:
        raise InvalidInputError("session file contains no tracks")

    db.ensure_db(cfg)
    base = (name or parsed["session"] or fallback_name
            or "imported session").strip() or "imported session"
    with db.open_db(cfg) as conn:
        target = base if force else _free_session_name(conn, base)
        s = graph.ensure_session(conn, target)
        stats = jsonio.import_graph_snapshot(
            conn, s["id"], session_io.to_snapshot(parsed))
    return {
        "session": s["name"],
        "stats": stats,
        "format_version": parsed["format_version"],
        "app_version": parsed["app_version"],
        "legacy": parsed["legacy"],
        "warnings": parsed["warnings"],
        "renamed": s["name"] != base,
    }


def import_session_file(cfg: dict, path: str, *, name: Optional[str] = None,
                        force: bool = False) -> dict:
    """Read a shared session JSON file and create a new session from it."""
    source = Path(path)
    if not source.exists():
        raise NotFoundError(f"no such file: {path}")
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise InvalidInputError(f"{path} is not valid JSON: {exc}") from None
    return import_session(cfg, data, name=name, force=force,
                          fallback_name=source.stem)


def export_payload(cfg: dict, path: str, *, snapshot: Optional[dict] = None,
                   session: Optional[str] = None) -> dict:
    """Write a graph snapshot to a JSON file.

    With an explicit ``snapshot`` dict it is written verbatim (the API's inline
    export shape); otherwise the session's live snapshot is exported.
    """
    target = Path(path)
    if snapshot is None:
        snap = graph_snapshot(cfg, session)
        payload: Any = snap
        count = len(snap.get("tracks", []))
    else:
        payload = snapshot
        count = len(snapshot.get("tracks", []))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {"path": str(target), "tracks": count, "written": True}


def add_node_by_track(cfg: dict, track_id: str, *,
                      session: Optional[str] = None) -> dict:
    """Ensure a node exists for ``track_id`` in the session (no edges)."""
    vid = _canon_id(track_id)
    if not vid:
        raise InvalidInputError("could not parse a track id")
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        s = graph.resolve_session(conn, session)
        sid = s["id"]
        if not registry.track_exists(conn, vid):
            registry.upsert_track(conn, vid, source="seed")
        node_id = graph.add_seed(conn, sid, vid)
        node = graph.get_node(conn, sid, node_id)
    return {"session": s["name"], "node_id": node_id, "track_id": vid,
            "existed": node is not None and node.get("added_at") is not None}
