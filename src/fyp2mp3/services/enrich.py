"""Artist recovery: fill in missing registry artists from gated metadata pulls.

Recommendation pulls frequently land a track with a title but no artist: the
uploader kept the name out of the video title and the related-video card had no
usable byline (or only a playlist/mix descriptor). The registry row is then
persisted with an empty artist, so every graph node shows a bare title.

This service recovers those artists in a bounded, polite pass:

* only tracks with an **empty** artist are considered, newest first;
* each candidate costs **one** full (non-downloading) metadata extraction,
  which runs under a ``BACKGROUND_FETCH`` scheduler slot — so it queues behind
  downloads and interactive Expands, and every HTTP request inside it is paced
  by the same atomic throttle gate as everything else
  (``delay_between_requests``). No un-gated request is ever made;
* a track is not retried for ``ARTIST_RETRY_DAYS`` after an unsuccessful
  attempt, recorded in the append-only ``track_events`` log (no schema change);
* runs are serialized by a module lock, so two Expands cannot duplicate work;
* every recovered artist is persisted via ``registry.upsert_track`` plus an
  ``artist`` event, so it survives restarts and appears on every later payload.

The parsing itself lives in :mod:`fyp2mp3.credits` (pure, unit-tested); this
module only orchestrates selection, the gated fetch and persistence.
"""
from __future__ import annotations

import datetime
import logging
import threading
from typing import Any, Callable, Optional

from .. import db, finder, registry
from ..metadata import clean_artist

logger = logging.getLogger(__name__)

# How long an unsuccessful attempt is remembered before the track is retried.
ARTIST_RETRY_DAYS = 7
# Hard ceiling for one run, regardless of the request (keeps a stray call from
# turning into a hundred YouTube requests).
MAX_RUN = 50

_run_lock = threading.Lock()


def _cutoff_iso(days: int = ARTIST_RETRY_DAYS) -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    return (now - datetime.timedelta(days=days)).isoformat()


def candidates(cfg: dict, track_ids: Optional[list[str]] = None,
               limit: Optional[int] = None) -> list[str]:
    """Track ids with no artist that have not been attempted recently.

    ``track_ids`` (when given) restricts the pass to those ids — the frontend
    asks for exactly the nodes it is showing. Ordered newest-first so freshly
    pulled recommendations are recovered before ancient rows.
    """
    db.ensure_db(cfg)
    cutoff = _cutoff_iso()
    cap = MAX_RUN if limit is None else max(0, min(int(limit), MAX_RUN))
    if cap == 0:
        return []
    where_ids = ""
    args: list[Any] = [cutoff]
    wanted = [str(i).strip() for i in (track_ids or []) if str(i or "").strip()]
    wanted = list(dict.fromkeys(wanted))[:400]
    if wanted:
        where_ids = f" AND t.id IN ({','.join('?' * len(wanted))})"
        args = [cutoff] + wanted
    query = (
        "SELECT t.id FROM tracks t "
        "WHERE (t.artist IS NULL OR TRIM(t.artist) = '') "
        "  AND NOT EXISTS ("
        "      SELECT 1 FROM track_events e WHERE e.track_id = t.id "
        "        AND e.event IN ('artist', 'artist_enrich') AND e.at >= ?) "
        f"{where_ids} "
        "ORDER BY t.created_at DESC, t.id "
        "LIMIT ?"
    )
    args.append(cap)
    with db.open_db(cfg) as conn:
        rows = conn.execute(query, args).fetchall()
    return [str(r["id"]) for r in rows]


def artists_for(cfg: dict, track_ids: list[str]) -> dict[str, str]:
    """Read-only ``{track_id: artist}`` for the ids that HAVE an artist."""
    ids = [str(i).strip() for i in (track_ids or []) if str(i or "").strip()]
    ids = list(dict.fromkeys(ids))[:500]
    if not ids:
        return {}
    with db.open_db(cfg) as conn:
        rows = conn.execute(
            "SELECT id, artist FROM tracks WHERE id IN "
            f"({','.join('?' * len(ids))}) "
            "AND artist IS NOT NULL AND TRIM(artist) <> ''",
            ids,
        ).fetchall()
    return {str(r["id"]): str(r["artist"]) for r in rows}


def enrich_artists(cfg: dict, *, track_ids: Optional[list[str]] = None,
                   limit: Optional[int] = None,
                   fetch: Optional[Callable[[str, dict], Optional[dict]]] = None,
                   ) -> dict:
    """Recover missing artists for up to ``limit`` tracks (blocking; gated).

    ``fetch`` is injectable so tests can run completely offline. Returns
    ``{checked, updated, artists, skipped, disabled|busy}``.
    """
    if not bool(cfg.get("artist_enrichment_enabled", True)):
        return {"checked": 0, "updated": 0, "artists": {}, "disabled": True}
    if not _run_lock.acquire(blocking=False):
        # Another pass is already running: don't duplicate (gated!) requests.
        return {"checked": 0, "updated": 0, "artists": {}, "busy": True}
    try:
        cap = cfg.get("artist_enrichment_max_per_run", 5) if limit is None \
            else limit
        ids = candidates(cfg, track_ids=track_ids, limit=cap)
        if not ids:
            return {"checked": 0, "updated": 0, "artists": {}, "skipped": 0}
        do_fetch = fetch or finder.fetch_video_metadata
        artists: dict[str, str] = {}
        failures = 0
        for vid in ids:
            info: Optional[dict] = None
            try:
                info = do_fetch(vid, cfg)
            except Exception as exc:  # noqa: BLE001 — one bad pull must not stop the pass
                failures += 1
                logger.warning("artist enrichment fetch failed for %s: %s",
                               vid, exc)
            artist = ""
            if info:
                found, _title = finder.extract_track_metadata(info)
                artist = clean_artist(found) if found else ""
            with db.open_db(cfg) as conn:
                if artist:
                    # Merge only the artist (keeps state/title/url untouched).
                    registry.upsert_track(conn, vid, artist=artist)
                    registry.log_event(conn, vid, "artist", artist)
                    artists[vid] = artist
                else:
                    # Remember the attempt so the next pass doesn't repeat a
                    # request that found nothing.
                    registry.log_event(conn, vid, "artist_enrich", "")
        return {"checked": len(ids), "updated": len(artists),
                "artists": artists, "skipped": len(ids) - len(artists),
                "failures": failures}
    finally:
        _run_lock.release()


def missing_count(cfg: dict) -> int:
    """How many registry tracks currently have no artist."""
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        return int(conn.execute(
            "SELECT COUNT(*) FROM tracks "
            "WHERE artist IS NULL OR TRIM(artist) = ''"
        ).fetchone()[0])
