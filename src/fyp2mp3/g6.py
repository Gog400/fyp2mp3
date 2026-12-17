"""AntV G6 payload adapter.

Converts the internal graph/registry structures into the exact shape AntV
G6 v5 expects for ``graph.setData(...)``:

.. code-block:: json

    {
      "nodes": [
        {"id": "dQw4w9WgXcQ", "data": {"label": "...", "state": "...", ...}}
      ],
      "edges": [
        {"id": "edge-4", "source": "parentId", "target": "childId",
         "data": {"rank": 0, ...}}
      ]
    }

Contract (G6 core expectations):

* ``nodes`` and ``edges`` are always present, always lists (never null).
* Every ``id``, ``source`` and ``target`` is a **string**.
* All domain metadata (title, artist, registry state, urls, media/file
  references, timestamps, rank order) lives inside each node's / edge's
  ``data`` object — so G6 custom nodes/edges and UI popups can render
  everything without extra backend calls.
* Extra graph-level info (session name, counts) rides at the top level, where
  it cannot collide with G6's own ``GraphData`` keys.

The adapter is pure: no imports from ``db``/``graph``, no I/O — it formats
whatever rows the service layer hands it.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

# Bump whenever the square-crop/trim pipeline changes. It is appended to the
# artwork URL so the browser's 24h artwork cache is keyed by pipeline version —
# a change in how art is processed then forces a clean re-fetch (no stale bars).
ART_VER = 2

# Square-cropped thumbnail URL (served through the backend so the returned image
# is always 1:1 — the raw i.ytimg.com thumbnails are 16:9 and would letterbox).
def thumbnail_url(video_id: str) -> str:
    if not video_id:
        return ""
    return f"/api/tracks/{video_id}/artwork?v={ART_VER}"


def watch_url(video_id: str) -> str:
    if not video_id:
        return ""
    return f"https://www.youtube.com/watch?v={video_id}"


def _str(value: Any) -> str:
    """G6 identifiers must be strings; None/ints are coerced safely."""
    if value is None:
        return ""
    return str(value)


def node_payload(track: dict, *, node_id: Optional[int] = None,
                 position: Optional[int] = None,
                 added_at: str | None = None) -> dict:
    """One G6 node: string ``id`` + all track metadata inside ``data``.

    ``track`` is a registry row (or a node JOIN row carrying at least
    ``track_id``/``id`` + metadata). Every field the frontend might render —
    labels, media references, external ids, hierarchy hints, status flags —
    is preserved under ``data``.
    """
    track_id = _str(track.get("track_id") or track.get("id"))
    title = track.get("title") or ""
    artist = track.get("artist") or ""
    state = track.get("state") or "previously_seen"
    label = f"{artist} - {title}".strip(" -") or track_id

    data: dict[str, Any] = {
        # display
        "label": label,
        "title": title,
        "artist": artist,
        "trackId": track_id,
        "nodeId": _str(node_id) if node_id is not None else None,
        # status flags (drive badges/colors in G6 custom nodes)
        "state": state,
        "downloaded": state == "downloaded",
        "blacklisted": state == "blacklisted",
        # media / art references: local embedded art first (served by the
        # backend from the file's APIC frame), YouTube thumbnail as fallback
        "artworkUrl": f"/api/tracks/{track_id}/artwork?v={ART_VER}",
        "thumbnail": thumbnail_url(track_id),
        "watchUrl": track.get("url") or watch_url(track_id),
        "file_path": track.get("file_path") or "",
        # external ids / provenance
        "source": track.get("source") or "",
        "album": track.get("album") or "",
        "genre": track.get("genre") or "",
        # timestamps
        "firstSeenAt": track.get("first_seen_at") or "",
        "downloadedAt": track.get("downloaded_at") or "",
        "blacklistedAt": track.get("blacklisted_at") or "",
    }
    if position is not None:
        data["position"] = position
    if added_at:
        data["addedAt"] = added_at
    return {"id": track_id, "data": data}


def edge_payload(parent_track_id: str, child_track_id: str, *,
                 rank: Optional[int] = None,
                 edge_id: Optional[int] = None,
                 recommended_at: str | None = None) -> dict:
    """One G6 edge: string ``source``/``target`` + metadata inside ``data``.

    Edge ids are derived deterministically (``<parent>|->|<child>``) so they
    are stable across re-fetches of the same graph (G6 keys diffing off ids).
    """
    source = _str(parent_track_id)
    target = _str(child_track_id)
    data: dict[str, Any] = {
        "relationship": "recommended",
        "rank": rank if rank is not None else None,
        "recommendedAt": recommended_at or "",
    }
    if edge_id is not None:
        data["edgeId"] = _str(edge_id)
    return {
        "id": f"{source}|->|{target}",
        "source": source,
        "target": target,
        "data": data,
    }


def graph_payload(
    tracks: Iterable[dict],
    edges: Iterable[dict],
    *,
    session: Optional[dict] = None,
    roots: Optional[list[str]] = None,
    discards: Optional[list[str]] = None,
    stats: Optional[dict] = None,
) -> dict:
    """Assemble the full G6 ``GraphData`` payload with top-level context.

    ``tracks`` are registry rows for every node; ``edges`` are rows with
    ``parent``/``child`` **track ids** plus ``rank`` (the snapshot/flat shape
    from ``jsonio``), or DB-local node ids when ``by_node_id=True``.
    """
    node_list: list[dict] = []
    seen_ids: set[str] = set()
    for t in tracks:
        payload = node_payload(t)
        tid = payload["id"]
        if tid in seen_ids:
            continue
        seen_ids.add(tid)
        node_list.append(payload)

    edge_list: list[dict] = []
    seen_edges: set[tuple[str, str]] = set()
    for e in edges:
        payload = edge_payload(e.get("parent") or e.get("parent_track_id") or "",
                               e.get("child") or e.get("child_track_id") or "",
                               rank=e.get("rank"),
                               edge_id=e.get("edge_id"),
                               recommended_at=e.get("recommended_at"))
        key = (payload["source"], payload["target"])
        if key in seen_edges:
            continue
        seen_edges.add(key)
        edge_list.append(payload)

    payload: dict[str, Any] = {
        "nodes": node_list,
        "edges": edge_list,
    }
    # Graph-level context (outside G6's nodes/edges keys).
    if session is not None:
        payload["session"] = {
            "id": session.get("id"),
            "name": session.get("name"),
            "active": bool(session.get("active")),
        }
    if roots is not None:
        payload["roots"] = [_str(r) for r in roots]
    if discards is not None:
        payload["discards"] = [_str(d) for d in discards]
    if stats is not None:
        payload["stats"] = stats
    return payload
