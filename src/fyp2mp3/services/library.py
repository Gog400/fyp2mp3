"""Library service: the permanent track registry + local library ingestion.

Extracted from ``cli.py`` (``_registry_download_blocked`` /
``partition_download_items`` / ``_record_downloads`` / ``_remember_pulls`` /
``_existing_mp3_ids`` and the ``db-scan`` / ``db-events`` command bodies) so
the CLI and the HTTP API share one implementation with no printing.

All functions open their own short-lived connection via ``db.open_db`` (one
transaction per call) and return plain dicts/lists.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Iterable, Optional

from .. import bootstrap, db, jsonio, metadata, paths, registry
from ..bootstrap import DEFAULT_EXTS as MEDIA_EXTS
from ..finder import Track, extract_video_id
from . import InvalidInputError, NotFoundError

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# registry reads
# --------------------------------------------------------------------------- #
def get_track(cfg: dict, video_id: str) -> dict:
    """One registry record (or raise NotFoundError)."""
    with db.open_db(cfg) as conn:
        row = registry.get_track(conn, video_id)
    if row is None:
        raise NotFoundError(f"track not found: {video_id}")
    return row


def list_tracks(cfg: dict, *, state: Optional[str] = None) -> list[dict]:
    """All registry records, optionally filtered by state."""
    with db.open_db(cfg) as conn:
        return registry.list_tracks(conn, state=state)


def registry_counts(cfg: dict) -> dict[str, int]:
    """Counts of each state across the permanent registry."""
    with db.open_db(cfg) as conn:
        return registry.count_by_state(conn)


def track_exists(cfg: dict, video_id: str) -> bool:
    with db.open_db(cfg) as conn:
        return registry.track_exists(conn, video_id)


# --------------------------------------------------------------------------- #
# registry writes
# --------------------------------------------------------------------------- #
def set_track_state(cfg: dict, video_id: str, state: str) -> dict:
    """Transition a track's state; returns a plain summary dict.

    Unknown tracks are inserted as the requested state (the registry is the
    source of truth; the API surface uses this for blacklist/unblacklist).
    """
    with db.open_db(cfg) as conn:
        existing = registry.get_track(conn, video_id)
        changed = registry.set_state(conn, video_id, state)
        row = registry.get_track(conn, video_id)
    return {
        "id": video_id,
        "existed_before": existing is not None,
        "changed": changed,
        "state": row["state"] if row else state,
        "track": row,
    }


def delete_track(cfg: dict, video_id: str) -> dict:
    """Remove a track from the registry entirely (nodes/discards cascade)."""
    with db.open_db(cfg) as conn:
        if not registry.track_exists(conn, video_id):
            raise NotFoundError(f"track not found: {video_id}")
        conn.execute("DELETE FROM tracks WHERE id=?", (video_id,))
    return {"id": video_id, "deleted": True}


# --------------------------------------------------------------------------- #
# append-only event log (frontend timeline / incremental updates)
# --------------------------------------------------------------------------- #
def list_events(cfg: dict, *, after: int = 0, limit: Optional[int] = None,
                track_id: Optional[str] = None) -> list[dict]:
    """Events with ``id > after`` (oldest first), or one track's full history."""
    with db.open_db(cfg) as conn:
        if track_id:
            return registry.events_for_track(conn, track_id)
        return registry.events_since(conn, after_id=after, limit=limit)


def clear_events(cfg: dict) -> dict:
    """Wipe the append-only event log and reset its id sequence."""
    with db.open_db(cfg) as conn:
        n = registry.clear_events(conn)
    return {"cleared": n}


# --------------------------------------------------------------------------- #
# library ingestion
# --------------------------------------------------------------------------- #
def scan_library_folder(cfg: dict, folder: str) -> dict:
    """Scan a media folder into the permanent registry (``db-scan``).

    Idempotent. Files with no discoverable YouTube id are skipped and
    reported. Raises InvalidInputError when ``folder`` is not a directory.
    """
    if not Path(folder).is_dir():
        raise InvalidInputError(f"no such directory: {folder}")
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        return bootstrap.bootstrap_folder(conn, folder)


def scan_media_files(folder: str) -> list[dict]:
    """Per-file records for every recognized media file under ``folder``.

    Each record: ``{path, name, video_id, id_source, meta}`` — ``video_id`` is
    None when neither the embedded tag nor the filename yields an id.
    """
    return bootstrap.scan_local_library(folder)


# --------------------------------------------------------------------------- #
# library scan paths (default + user-added) + multi-path resync
# --------------------------------------------------------------------------- #
def default_library_path(cfg: dict) -> str:
    """The configured default library path (``output_dir``, tilde expanded)."""
    out = str(cfg.get("output_dir") or "")
    return os.path.expanduser(out.strip()) if out.strip() else ""


def library_paths(cfg: dict) -> dict:
    """The full scan-path list: the locked default + persisted custom paths.

    The default comes from config (never deletable); custom paths are rows in
    ``library_paths`` (always extra, always deduped against the default).
    """
    db.ensure_db(cfg)
    default = default_library_path(cfg)
    with db.open_db(cfg) as conn:
        rows = conn.execute(
            "SELECT path FROM library_paths ORDER BY added_at, path"
        ).fetchall()
    custom = [r["path"] for r in rows]
    all_paths = ([default] if default else []) + custom
    return {"default": default, "custom": custom, "all": all_paths}


def add_library_path(cfg: dict, path: str) -> dict:
    """Persist a user-added library scan folder (deduped, validated)."""
    cleaned = (path or "").strip()
    if not cleaned:
        raise InvalidInputError("a folder path is required")
    cleaned = os.path.expanduser(cleaned)
    if not Path(cleaned).is_dir():
        raise InvalidInputError(f"no such directory: {cleaned}")
    default = default_library_path(cfg)
    if cleaned == default:
        raise InvalidInputError(
            "that folder is already the configured default library path")
    db.ensure_db(cfg)
    from ..registry import utc_now_iso

    now = utc_now_iso()
    with db.open_db(cfg) as conn:
        existing = conn.execute(
            "SELECT 1 FROM library_paths WHERE path=?", (cleaned,)
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO library_paths (path, added_at) VALUES (?, ?)",
                (cleaned, now),
            )
    return {"path": cleaned, "added": existing is None, "ok": True}


def remove_library_path(cfg: dict, path: str) -> dict:
    """Remove a user-added library scan folder (the default cannot be removed)."""
    cleaned = os.path.expanduser((path or "").strip())
    if not cleaned:
        raise InvalidInputError("a folder path is required")
    if cleaned == default_library_path(cfg):
        raise InvalidInputError("the default library path cannot be removed")
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        cur = conn.execute(
            "DELETE FROM library_paths WHERE path=?", (cleaned,)
        )
        if cur.rowcount == 0:
            raise NotFoundError(f"no custom library path: {cleaned}")
    return {"path": cleaned, "removed": True}


def resync_library(cfg: dict) -> dict:
    """Rescan EVERY configured library folder into the permanent registry.

    Runs the same idempotent ``bootstrap_folder`` upsert the original
    ``db-scan`` flow uses over ``library_paths()["all"]`` — existing records
    are enriched (``updated``), missing ones inserted, duplicates never created.
    Missing folders are reported in ``missing`` instead of failing the whole
    resync (a temporarily-offline path must not block the others).
    """
    paths = library_paths(cfg)
    db.ensure_db(cfg)
    summary = {
        "scanned": 0, "inserted": 0, "updated": 0, "skipped_no_id": 0,
        "folders": {}, "missing": [],
    }
    for folder in paths["all"]:
        if not Path(folder).is_dir():
            summary["missing"].append(folder)
            continue
        with db.open_db(cfg) as conn:
            res = bootstrap.bootstrap_folder(conn, folder)
        for key in ("scanned", "inserted", "updated", "skipped_no_id"):
            summary[key] += res[key]
        summary["folders"][folder] = res
    with db.open_db(cfg) as conn:
        summary["registry"] = registry.count_by_state(conn)
    return summary


def remember_pulls(cfg: dict, tracks: Iterable[Track | dict]) -> dict:
    """Record fresh candidate pulls into the registry as ``previously_seen``.

    Called after ``find`` / ``expand`` / ``search`` (and by the API's discovery
    endpoints) so every pull is remembered across sessions. Returns the
    ``{inserted, updated}`` counts.
    """
    tracks = list(tracks)
    if not tracks:
        return {"inserted": 0, "updated": 0}
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        return jsonio.remember_tracks(conn, tracks)


# --------------------------------------------------------------------------- #
# download dedupe helpers (shared by CLI + API download flows)
# --------------------------------------------------------------------------- #
def existing_media_ids(output_dir: str | None) -> dict[str, str]:
    """Map video id -> existing file path for media already in ``output_dir``."""
    found: dict[str, str] = {}
    if not output_dir:
        return found
    root = Path(output_dir)
    if not root.is_dir():
        return found
    for fp in root.iterdir():
        if not fp.is_file():
            continue
        if fp.suffix.lower() not in MEDIA_EXTS:
            continue
        vid = metadata.extract_id_from_filename(fp.name)
        if vid:
            found.setdefault(vid, str(fp))
    return found


def blocked_download_ids(cfg: dict, items: list[tuple[str, dict | None]]) -> set[str]:
    """Video ids in ``items`` the registry says cannot be downloaded again.

    Only ``downloaded``/``blacklisted`` block a re-download; a
    ``previously_seen`` track stays downloadable.
    """
    vids: list[str] = []
    for url, meta in items:
        vid = extract_video_id(url) or (meta or {}).get("id") or ""
        if vid:
            vids.append(vid)
    if not vids:
        return set()
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        return registry.ids_blocking_download(conn, vids)


def partition_download_items(
    items: list[tuple[str, dict | None]], blocked_ids: set[str]
) -> tuple[list[tuple[str, dict | None]], int]:
    """Split (url, meta) items into (kept, already_count) by duplicate block.

    ``blocked_ids`` is the union of on-disk ids and registry-known ids — the
    two independent duplicate checks. (Pure function; shared with the CLI.)
    """
    kept, already = [], 0
    for url, meta in items:
        vid = extract_video_id(url) or (meta or {}).get("id") or ""
        if vid and vid in blocked_ids:
            already += 1
        else:
            kept.append((url, meta))
    return kept, already


def record_downloads(cfg: dict,
                     items: list[tuple[str, dict | None]],
                     results: Iterable[Any]) -> int:
    """Record successful downloads in the registry as ``downloaded``.

    Returns how many tracks were newly transitioned. The API download flow
    uses per-file write-through (:func:`record_single_download`) instead; this
    batch helper stays available for programmatic callers.
    """
    if not cfg.get("embed_metadata", True):
        return 0
    db.ensure_db(cfg)
    changed = 0
    with db.open_db(cfg) as conn:
        for (url, meta), res in zip(items, results):
            if not (getattr(res, "okay", False) and getattr(res, "files", None)):
                continue
            info = getattr(res, "info", None) or {}
            vid = (extract_video_id(url) or (meta or {}).get("id")
                   or info.get("id") or "")
            if not vid:
                continue
            if registry.mark_downloaded(conn, vid, file_path=res.files[0]):
                changed += 1
    return changed


def record_single_download(cfg: dict, url: str, meta: dict | None, res) -> None:
    """Write-through ONE successful download into the registry immediately.

    Commits at once so a frontend polling the DB (or the event log) sees each
    completed track as it lands, not just at batch end.
    """
    if not (getattr(res, "okay", False) and getattr(res, "files", None)
            and cfg.get("embed_metadata", True)):
        return
    info = getattr(res, "info", None) or {}
    vid = (extract_video_id(url) or (meta or {}).get("id")
           or info.get("id") or "")
    if not vid:
        return
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        registry.mark_downloaded(conn, vid, file_path=res.files[0])


# --------------------------------------------------------------------------- #
# artwork (cover art embedded in the local media files)
# --------------------------------------------------------------------------- #
def track_artwork(cfg: dict, video_id: str) -> tuple[bytes | None, str | None]:
    """The cover art embedded in ``video_id``'s local file, if any.

    Returns ``(image_bytes, mime)`` or ``(None, None)`` when the track has no
    local file or no embedded front-cover APIC frame (the caller falls back to
    the YouTube thumbnail). ``mime`` is sniffed from the bytes, not trusted
    from the frame.
    """
    with db.open_db(cfg) as conn:
        row = registry.get_track(conn, video_id)
    if row is None:
        raise NotFoundError(f"track not found: {video_id}")
    file_path = (row.get("file_path") or "").strip()
    if not file_path:
        return None, None
    path = Path(file_path).expanduser()
    if not path.is_file():
        return None, None
    data = metadata.read_artwork(str(path))
    if not data:
        return None, None
    mime = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
    return data, mime


# --------------------------------------------------------------------------- #
# YouTube thumbnail proxy (frontend fallback artwork)
# --------------------------------------------------------------------------- #
def _thumbnail_cache_dir(cfg: dict) -> Path:
    """Where proxied thumbnails are cached.

    Defaults to the repo's git-ignored ``cache/`` in a source checkout and the
    per-user cache dir once installed (see :mod:`fyp2mp3.paths`).
    """
    default_root = paths.default_cache_dir()
    root = Path(cfg.get("thumbnail_cache_dir") or default_root)
    (root / "thumbnails").mkdir(parents=True, exist_ok=True)
    return root / "thumbnails"


# Cache format version: bump when the crop/trim pipeline changes so stale
# cached squares (e.g. ones baked with black bars) are re-fetched and re-cropped.
_THUMB_CACHE_VER = 2


def thumbnail_image(cfg: dict, video_id: str) -> tuple[bytes | None, str | None]:
    """A YouTube thumbnail for ``video_id``, served through the backend.

    The browser cannot reach ``i.ytimg.com`` directly in this environment
    (only the configured SOCKS proxy can), so the API proxies it:
    disk-cache first, then ``downloader.fetch_artwork`` (which routes through
    the proxy + throttle gate).

    The raw thumbnails are 16:9 (1280x720) with letterboxing on some sizes,
    so they are re-encoded through the **exact same square-crop pipeline as
    downloads** (:func:`downloader._normalize_artwork`: ffmpeg center-crop to
    1000x1000 baseline JPEG) — every node then shows uniform 1:1 artwork,
    downloaded or not.

    Scheduling: the live fetch is passive background traffic, so it runs in a
    ``BACKGROUND_FETCH`` slot (via :func:`downloader.fetch_artwork`, which
    holds its own slot — this caller relies on that net). The disk-cache hit
    above never touches the scheduler: cached artwork stays instant and can
    never be delayed by a busy gate.

    Returns ``(bytes, mime)`` or ``(None, None)`` when YouTube has no
    thumbnail either.
    """
    cache = _thumbnail_cache_dir(cfg)
    cache_file = cache / f"{video_id}.{_THUMB_CACHE_VER}.jpg"
    if cache_file.is_file() and cache_file.stat().st_size > 0:
        data = cache_file.read_bytes()
        return data, "image/jpeg"

    from ..downloader import _normalize_artwork, fetch_artwork

    data = fetch_artwork(cfg, video_id)
    if not data:
        return None, None
    # Same square-crop/re-encode pipeline the download flow uses for covers.
    data = _normalize_artwork(data)
    if not data:
        return None, None   # undecodable; never leak a raw (bars) frame
    mime = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
    if mime == "image/jpeg":
        try:
            cache_file.write_bytes(data)
        except OSError:
            logger.warning("could not cache thumbnail for %s", video_id)
    return data, mime
