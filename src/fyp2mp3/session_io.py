"""Portable fyp2mp3 **session export** format (versioned, human-readable JSON).

A session export is the *static* description of a recommendation workspace: the
tracks it references (id + title/artist/url/source), the parent→child
recommendation edges, the roots and (optionally) the session's hidden/discarded
tracks. It deliberately carries **no local state**: no file paths, no artwork,
no downloaded/blacklisted flags, no timestamps — those belong to the *receiving*
machine, so importing a session on another install restores the graph while the
per-user registry state stays correct (a track the importer already has synced
stays downloaded; everything else arrives as "previously seen").

Shape (``format_version`` 1)::

    {
      "format": "fyp2mp3.session",
      "format_version": 1,
      "app_version": "0.7.0",
      "exported_at": "2026-12-17T18:00:00+00:00",
      "generator": "fyp2mp3",
      "session": "graph_3",
      "options": {"downloaded_only": false, "exclude_blacklisted": false,
                  "include_discards": false},
      "stats": {"tracks": 21, "roots": 2, "edges": 19, "discards": 0},
      "tracks": [{"id": "...", "title": "...", "artist": "...", "url": "...",
                  "source": "radio", "album": "", "genre": ""}],
      "roots": ["..."],
      "edges": [{"parent": "...", "child": "...", "rank": 0}],
      "discards": ["..."]
    }

Compatibility rules (why the parser is forgiving):

* **v1** is the current shape; it is also what a *newer* fyp2mp3 writes. A
  future version may add fields — unknown keys are ignored, and a
  ``format_version`` above this build's is imported **best effort** with a
  warning instead of failing, so a shared file never becomes unusable.
* **v0** is every snapshot written before versioning existed: either the
  registry-row snapshot (``{"session", "tracks": [<registry row>], "roots",
  "edges", "discards"}``) or a bare flat list of tracks. Both import fine.
* A file that does not look like a session at all raises ``ValueError`` so the
  caller can surface a clean message instead of importing garbage.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

SESSION_FORMAT = "fyp2mp3.session"
SESSION_FORMAT_VERSION = 1
# A wrong/huge file must not be able to blow up memory in the importer.
MAX_TRACKS = 20000
MAX_EDGES = 200000

# Only these per-track fields travel: the rest (state, file_path, timestamps)
# is per-install and is deliberately dropped.
TRACK_FIELDS = ("title", "artist", "url", "source", "album", "genre")


def _str(value: Any) -> str:
    return "" if value is None else str(value).strip()


def track_entry(row: dict) -> dict:
    """One light, portable track record (no local state, no paths)."""
    row = row or {}
    out = {"id": _str(row.get("id") or row.get("track_id"))}
    for field in TRACK_FIELDS:
        out[field] = _str(row.get(field))
    return out


def _keep_track(row: dict, *, downloaded_only: bool,
                exclude_blacklisted: bool) -> bool:
    state = _str(row.get("state")) or "previously_seen"
    if downloaded_only and state != "downloaded":
        return False
    if exclude_blacklisted and state == "blacklisted":
        return False
    return True


def build_export(*, session: str, tracks: Iterable[dict],
                 edges: Iterable[dict], roots: Iterable[str],
                 discards: Iterable[str], options: Optional[dict] = None,
                 app_version: str = "", exported_at: str = "",
                 generator: str = "fyp2mp3") -> dict:
    """Assemble the versioned export payload (pure; no I/O).

    Filtering is applied here so every caller (API/CLI/frontend) produces the
    same consistent document:

    * ``downloaded_only`` keeps only registry-``downloaded`` tracks;
    * ``exclude_blacklisted`` drops registry-``blacklisted`` tracks;
    * edges/discards referring to a dropped track are dropped with it;
    * ``roots`` is recomputed so **every** kept track is reachable in the
      imported session: the original roots first (in order), then any kept
      track that has no incoming edge (so isolated/filtered graphs still land
      with all their nodes).
    """
    opts = {
        "downloaded_only": bool((options or {}).get("downloaded_only")),
        "exclude_blacklisted": bool((options or {}).get("exclude_blacklisted")),
        "include_discards": bool((options or {}).get("include_discards")),
    }
    kept: list[dict] = []
    seen: set[str] = set()
    dropped = 0
    for row in (tracks or []):
        if not _keep_track(row, downloaded_only=opts["downloaded_only"],
                           exclude_blacklisted=opts["exclude_blacklisted"]):
            dropped += 1
            continue
        entry = track_entry(row)
        if not entry["id"] or entry["id"] in seen:
            continue
        seen.add(entry["id"])
        kept.append(entry)

    kept_edges: list[dict] = []
    incoming: set[str] = set()
    seen_edges: set[tuple] = set()
    for e in (edges or []):
        parent, child = _str(e.get("parent")), _str(e.get("child"))
        if not parent or not child or parent not in seen or child not in seen:
            continue
        key = (parent, child)
        if key in seen_edges:
            continue
        seen_edges.add(key)
        edge = {"parent": parent, "child": child}
        if e.get("rank") is not None:
            edge["rank"] = e.get("rank")
        if e.get("recommended_at"):
            edge["recommended_at"] = e.get("recommended_at")
        kept_edges.append(edge)
        incoming.add(child)

    kept_roots: list[str] = []
    for rid in (roots or []):
        rid = _str(rid)
        if rid in seen and rid not in kept_roots:
            kept_roots.append(rid)
    for entry in kept:                       # nothing may be left unreachable
        tid = entry["id"]
        if tid not in incoming and tid not in kept_roots:
            kept_roots.append(tid)

    kept_discards: list[str] = []
    if opts["include_discards"]:
        for tid in (discards or []):
            tid = _str(tid)
            if tid in seen and tid not in kept_discards:
                kept_discards.append(tid)

    payload = {
        "format": SESSION_FORMAT,
        "format_version": SESSION_FORMAT_VERSION,
        "app_version": _str(app_version),
        "exported_at": _str(exported_at),
        "generator": generator,
        "session": _str(session) or "session",
        "options": opts,
        "stats": {
            "tracks": len(kept),
            "roots": len(kept_roots),
            "edges": len(kept_edges),
            "discards": len(kept_discards),
            "filtered_out": dropped,
        },
        "tracks": kept,
        "roots": kept_roots,
        "edges": kept_edges,
        "discards": kept_discards,
    }
    return payload


def looks_like_session(data: Any) -> bool:
    """Cheap sniff used to reject files that are not sessions."""
    if isinstance(data, list):
        return bool(data) and all(isinstance(x, dict) for x in data[:5])
    if not isinstance(data, dict):
        return False
    if isinstance(data.get("tracks"), list):
        return True
    return _str(data.get("format")) == SESSION_FORMAT


def parse_export(data: Any) -> dict:
    """Normalize a v0/v1(+future) session document into the import shape.

    Returns ``{format, format_version, app_version, exported_at, session,
    options, tracks, roots, edges, discards, warnings, legacy}``; raises
    ``ValueError`` when the payload is not a session file.
    """
    warnings: list[str] = []
    if not looks_like_session(data):
        raise ValueError("not a fyp2mp3 session file (no tracks found)")
    legacy = ""
    if isinstance(data, list):
        legacy = "flat"
        version = 0
        app_version = exported_at = ""
        session = ""
        options: dict = {}
        raw_tracks, raw_roots, raw_edges, raw_discards = data, [], [], []
    else:
        fmt = _str(data.get("format"))
        version = data.get("format_version")
        version = int(version) if isinstance(version, (int, float)) else 0
        if not version:
            legacy = "snapshot"
        app_version = _str(data.get("app_version"))
        exported_at = _str(data.get("exported_at"))
        session = _str(data.get("session"))
        options = data.get("options") if isinstance(data.get("options"), dict) else {}
        if fmt and fmt != SESSION_FORMAT:
            warnings.append(f"unknown format marker {fmt!r}; imported anyway")
        if version > SESSION_FORMAT_VERSION:
            warnings.append(
                f"file was written by a newer fyp2mp3 (format v{version}); "
                f"importing the fields v{SESSION_FORMAT_VERSION} understands")
        raw_tracks = data.get("tracks") or []
        raw_roots = data.get("roots") or []
        raw_edges = data.get("edges") or []
        raw_discards = data.get("discards") or []

    if not isinstance(raw_tracks, list):
        raise ValueError("session file has no usable 'tracks' list")
    if len(raw_tracks) > MAX_TRACKS:
        raise ValueError(f"session file is too large ({len(raw_tracks)} tracks)")

    tracks: list[dict] = []
    seen: set[str] = set()
    for row in raw_tracks:
        if not isinstance(row, dict):
            continue
        entry = track_entry(row)
        if not entry["id"]:
            warnings.append("skipped a track without an id")
            continue
        if entry["id"] in seen:
            continue
        seen.add(entry["id"])
        tracks.append(entry)

    edges: list[dict] = []
    seen_edges: set[tuple] = set()
    for e in (raw_edges if isinstance(raw_edges, list) else [])[:MAX_EDGES]:
        if not isinstance(e, dict):
            continue
        parent, child = _str(e.get("parent")), _str(e.get("child"))
        if not parent or not child or parent not in seen or child not in seen:
            continue
        if (parent, child) in seen_edges:
            continue
        seen_edges.add((parent, child))
        edge = {"parent": parent, "child": child}
        if e.get("rank") is not None:
            edge["rank"] = e.get("rank")
        edges.append(edge)

    incoming = {e["child"] for e in edges}
    roots: list[str] = []
    for rid in (raw_roots if isinstance(raw_roots, list) else []):
        rid = _str(rid)
        if rid in seen and rid not in roots:
            roots.append(rid)
    for entry in tracks:                     # keep every track reachable
        tid = entry["id"]
        if tid not in incoming and tid not in roots:
            roots.append(tid)

    discards: list[str] = []
    for tid in (raw_discards if isinstance(raw_discards, list) else []):
        tid = _str(tid)
        if tid in seen and tid not in discards:
            discards.append(tid)

    return {
        "format": SESSION_FORMAT if version else _str(
            (data or {}).get("format") if isinstance(data, dict) else ""),
        "format_version": version,
        "app_version": app_version,
        "exported_at": exported_at,
        "session": session,
        "options": options,
        "tracks": tracks,
        "roots": roots,
        "edges": edges,
        "discards": discards,
        "warnings": warnings,
        "legacy": legacy,
        "stats": {"tracks": len(tracks), "roots": len(roots),
                  "edges": len(edges), "discards": len(discards)},
    }


def to_snapshot(parsed: dict) -> dict:
    """The internal rebuild shape (what ``jsonio.import_graph_snapshot`` eats)."""
    return {
        "tracks": parsed["tracks"],
        "roots": parsed["roots"],
        "edges": parsed["edges"],
        "discards": parsed["discards"],
    }
