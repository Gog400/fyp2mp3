"""Discovery service: YouTube pulls (find / search / fetch-track).

Wraps ``finder`` (which is already UI-free) with the persistence step every
pull needs: candidates are recorded in the permanent registry as
``previously_seen`` so they are recognized across sessions. Terminal progress
rendering stays with the CLI caller (the ``on_seed`` callback is optional).

Scheduling: every live YouTube pull here runs inside a priority-scheduler
slot (``scheduler.py``) so discovery can never run in parallel with a
download or another YouTube task. Interactive surfaces (node expand, root
lookup / paste URL) go through the ``interactive`` helpers at priority 1;
passive metadata/search pulls go through ``fetch_one`` / ``search_tracks`` at
priority 4 (``BACKGROUND_FETCH``).
"""
from __future__ import annotations

from typing import Callable, Optional

from .. import db, registry, scheduler
from ..finder import Track, find_radio_for, find_related, fetch_track, search
from . import InvalidInputError
from . import library as _library

SeedProgressCb = Callable[[int, int, str], None]


def find_similar(cfg: dict, seeds: list[str], *, limit: int = 25,
                 max_total: int = 50,
                 on_seed: Optional[SeedProgressCb] = None) -> list[Track]:
    """Recommendations around one or more seeds (the ``find`` workflow).

    Deduped across seeds, capped by ``max_total``; every candidate is
    remembered in the registry as ``previously_seen``.

    The whole pull (one throttled YouTube request per seed) runs under one
    ``BACKGROUND_FETCH`` scheduler slot — one wait in line for the whole
    operation, not per request.
    """
    seed_values = [s.strip() for s in seeds if s and s.strip()]
    if not seed_values:
        raise InvalidInputError("find needs at least one seed link (or -f FILE)")
    db.ensure_db(cfg)
    with scheduler.slot(scheduler.Priority.BACKGROUND_FETCH,
                        f"find {len(seed_values)} seed(s)"):
        tracks = find_related(seed_values, cfg, limit=limit, max_total=max_total,
                              on_seed=on_seed)
    _library.remember_pulls(cfg, tracks)
    return tracks


def search_tracks(cfg: dict, query: str, *, count: int = 20) -> list[Track]:
    """Free-text YouTube search (the ``search`` workflow), pulls remembered."""
    if not query or not query.strip():
        raise InvalidInputError("search needs a non-empty query")
    db.ensure_db(cfg)
    with scheduler.slot(scheduler.Priority.BACKGROUND_FETCH,
                        f"search '{query[:40]}'"):
        tracks = search(query, cfg, count=count)
    _library.remember_pulls(cfg, tracks)
    return tracks


def fetch_one(cfg: dict, video_id: str) -> Track:
    """Authoritative metadata for one video id (no download).

    Raises NotFoundError (via the API/CLI translation) when YouTube yields
    nothing usable. Runs at ``BACKGROUND_FETCH`` priority (passive fetch).
    """
    vid = (video_id or "").strip()
    if not vid:
        raise InvalidInputError("fetch-track needs a video id")
    with scheduler.slot(scheduler.Priority.BACKGROUND_FETCH,
                        f"fetch metadata {vid}"):
        track = fetch_track(vid, cfg)
    if track is None:
        from . import NotFoundError

        raise NotFoundError(f"no track metadata found for {vid}")
    _library.remember_pulls(cfg, [track])
    return track


def fetch_one_interactive(cfg: dict, video_id: str) -> Track:
    """Interactive metadata lookup (root-node / paste-URL flow), priority 1.

    Same fetch as :func:`fetch_one` but at ``INTERACTIVE`` priority: the user
    is waiting on a spinner, so this outranks the download queue and all
    background fetches. Registry-first resolution still returns instantly
    without touching the scheduler (no network, nothing to serialize).
    """
    vid = (video_id or "").strip()
    if not vid:
        raise InvalidInputError("fetch-track needs a video id")
    # Registry hit: instant, no YouTube request, no scheduler needed.
    from ..finder import extract_video_id, to_watch_url

    canon = extract_video_id(vid)
    if canon:
        with db.open_db(cfg) as conn:
            row = registry.get_track(conn, canon)
        if row is not None:
            return Track(id=row["id"], url=row["url"] or to_watch_url(canon),
                         title=row["title"], artist=row["artist"],
                         source=row["source"] or "registry")
    track = scheduler.run(
        scheduler.Priority.INTERACTIVE, f"lookup {vid}",
        fetch_track, canon or vid, cfg, cfg=cfg)
    if track is None:
        from . import NotFoundError

        raise NotFoundError(f"no track metadata found for {vid}")
    _library.remember_pulls(cfg, [track])
    return track


def radio_candidates(cfg: dict, seed_id: str, *, limit: int = 25) -> list[Track]:
    """Raw radio-mix pool around one seed (used by graph expansion)."""
    if not seed_id or not seed_id.strip():
        raise InvalidInputError("radio-candidates needs a seed id")
    with scheduler.slot(scheduler.Priority.BACKGROUND_FETCH,
                        f"radio {seed_id.strip()}"):
        return find_radio_for(seed_id.strip(), cfg, limit=limit)


def radio_candidates_interactive(cfg: dict, seed_id: str, *,
                                 limit: int = 25) -> list[Track]:
    """Interactive radio-mix pull (node Expand), priority ``INTERACTIVE``.

    This is the tier the frontend's Expand button hits: it waits in the
    scheduler queue ahead of the download queue and all background fetches,
    but never interrupts an active download (non-preemptive gate).
    """
    if not seed_id or not seed_id.strip():
        raise InvalidInputError("radio-candidates needs a seed id")
    return scheduler.run(
        scheduler.Priority.INTERACTIVE, f"expand {seed_id.strip()}",
        find_radio_for, seed_id.strip(), cfg, limit=limit, cfg=cfg)


def resolve_track_reference(cfg: dict, reference: str) -> Track:
    """Resolve a YouTube URL / video id into a track record.

    Order: canonicalize the id → registry hit (instant) → live YouTube fetch
    (throttled; also remembered in the registry). Used by the frontend's
    'paste YouTube link' new-tab flow — an interactive action, so the live
    fetch runs at ``INTERACTIVE`` priority.
    """
    from ..finder import extract_video_id, to_watch_url, Track

    vid = extract_video_id((reference or "").strip())
    if not vid:
        raise InvalidInputError(
            f"not a recognizable YouTube video reference: {reference!r}")
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        row = registry.get_track(conn, vid)
    if row is not None:
        return Track(id=row["id"], url=row["url"] or to_watch_url(vid),
                     title=row["title"], artist=row["artist"],
                     source=row["source"] or "registry")
    track = fetch_one_interactive(cfg, vid)   # interactive fetch + remember
    return track


def expand_folder_candidates(cfg: dict, folder: str, *, per_seed: int = 10,
                             max_total: int = 50,
                             progress_cb=None):
    """Grow candidates from a folder's embedded ids (the ``expand`` workflow).

    Registry-excludes everything already ``downloaded``/``blacklisted``, so
    only fresh candidates come back. Returns the ``ExpandResult`` dataclass.
    """
    from .. import registry
    from ..expander import expand_folder

    if not folder or not folder.strip():
        raise InvalidInputError("expand needs a folder (-d DIR)")
    db.ensure_db(cfg)
    with db.open_db(cfg) as conn:
        exclude = registry.blacklisted_ids(conn) | {
            t["id"] for t in registry.list_tracks(conn, state="downloaded")
        }
    # One scheduler slot for the whole folder walk (one YouTube request per
    # unique seed inside); a folder expansion is a bulk/background operation.
    with scheduler.slot(scheduler.Priority.BACKGROUND_FETCH,
                        f"expand folder {folder}"):
        result = expand_folder(folder, cfg, per_seed=per_seed,
                               max_total=max_total, exclude_ids=exclude,
                               progress_cb=progress_cb)
    _library.remember_pulls(cfg, result.candidates)
    return result
