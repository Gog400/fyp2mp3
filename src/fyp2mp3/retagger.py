"""Retag MP3s that lack embedded fyp2mp3 metadata (e.g. downloaded before
this tool existed, or from another tool).

Strategy: an untagged MP3 almost always still has a title (in its ID3 tags or
its filename). We look that track up on YouTube via search, pick the best
matching result, and embed its canonical ``{id, url, title, artist}`` plus a
 ``source`` of "retag". Existing player tags are preserved by default.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import metadata
from .downloader import embed_artwork_cover
from .finder import Track, fetch_track, search, to_watch_url

logger = logging.getLogger(__name__)

_NORM_RE = re.compile(r"[^a-z0-9]+")


def _norm(s: str) -> str:
    return _NORM_RE.sub(" ", (s or "").lower()).strip()


@dataclass
class RetagItem:
    file: str
    query: str
    before: dict = field(default_factory=dict)
    after: dict | None = None
    status: str = "untagged"  # untagged | embedded | matched | best_guess | no_match | failed | art_failed
    art: str | None = None  # None | ok | failed (was cover art actually embedded?)

    def to_dict(self) -> dict:
        return {
            "file": self.file,
            "query": self.query,
            "status": self.status,
            "match": self.after,
            "existing_title": self.before.get("title"),
            "art": self.art,
        }


def _query_from_file(filepath: str) -> str:
    """Best-effort search query from a filename: 'Artist_-_Title' or 'Title'."""
    stem = Path(filepath).stem
    stem = re.sub(r"\[\d{4}\]", "", stem)  # drop year tags like [2020]
    stem = re.sub(r"\(([^)]*)\)\s*$", "", stem).strip()  # drop trailing (...)
    stem = stem.replace("_", " ").replace("  ", " ").strip()
    return stem


def _query_from_tags(before: dict) -> str:
    parts = [before.get("title"), before.get("artist")]
    return " ".join(p for p in parts if p).strip()


def _pick_match(query: str, candidates: list[Track]) -> tuple[Track | None, bool]:
    """Best candidate + whether it was an exact/near match vs a guess."""
    if not candidates:
        return None, False
    nq = _norm(query)
    # Prefer a candidate whose title matches the query well.
    for tr in candidates:
        nt = _norm(tr.title)
        if nt and (nt == nq or nq in nt or nt in nq):
            return tr, True
    # Fallback: first result (best guess).
    return candidates[0], False


def collect_mp3_targets(paths: list[str]) -> list[str]:
    """Every MP3 under the given files/dirs (dirs scanned recursively).

    The single target-collection used by both the ``retag`` CLI and
    ``retag_paths`` so a batch is expanded from exactly one definition.
    """
    targets: list[str] = []
    for p in paths:
        if Path(p).is_dir():
            targets += [str(x) for x in Path(p).rglob("*.mp3")]
        else:
            targets.append(p)
    return targets


def _backfill_art(item: RetagItem, cfg: dict, filepath: str, video_id: str,
                  *, has_artwork: bool, force_art: bool, do_art: bool,
                  dry_run: bool) -> None:
    """Backfill cover art on one retagged file (shared by both match paths).

    Art is fetched/embedded only when the file has none (or ``--force-art``);
    a known-good existing cover is kept — overwriting one with a fetched
    thumbnail is how retag used to lose art.
    """
    if not do_art:
        return
    if dry_run:
        return
    if force_art or not has_artwork:
        item.art = "ok" if embed_artwork_cover(cfg, filepath, video_id) \
            else "failed"
    elif has_artwork:
        item.art = "kept"


def retag_file(filepath: str, cfg: dict, *, dry_run: bool = False,
               preserve_standard: bool = True,
               use_tags: bool = True, use_filename: bool = True,
               force_art: bool = False) -> RetagItem:
    path = str(filepath)
    # Parse the file's tags ONCE (read_embedded + read_standard + read_artwork
    # used to each re-open the MP3, tripling the tag reads on every retag batch).
    rec = metadata.read_all(path)
    existing = rec.get("fyp2mp3") or {}
    before = {k: rec[k] for k in ("title", "artist", "album", "genre") if k in rec}

    # Fully tagged = has the id frame AND a usable title tag AND a clean artist.
    # Files that are missing title/artist (e.g. --preserve-tags from an earlier
    # run) or still carry the "- Topic" suffix in their stored artist must be
    # re-processed so player-facing tags become correct.
    # Respect config toggles: only embed what's enabled. With embed_metadata
    # off, retag only backfills artwork; with embed_artwork off, it never
    # fetches/adds art (and won't re-process tagged files just for art).
    do_tags = cfg.get("embed_metadata", True)
    do_art = cfg.get("embed_artwork", True)

    has_title = bool(before.get("title"))
    has_artwork = bool(rec.get("artwork"))  # present only when a cover is stored
    clean = lambda s: metadata.clean_artist(s)
    dirty_artist = bool(
        existing and existing.get("artist")
        and clean(existing.get("artist")) != existing.get("artist")
    )
    # Fully tagged = id frame + title + clean artist + artwork (art required
    # only when artwork embedding is enabled). Anything short is re-processed.
    if (existing and existing.get("id") and has_title and not dirty_artist
            and (has_artwork or not do_art)):
        # Even fully-tagged files may be stored as ID3v2.4, which many players
        # (e.g. VLC track properties) won't render artwork from. Re-save as
        # ID3v2.3 when needed so the embedded cover shows up.
        if do_tags and not dry_run:
            cur = rec.get("id3v2")  # parsed once above, e.g. "2.3.0"
            if cur and cur != "2.3.0":
                metadata.normalize_tag_version(path, 3)
        # --force-art: even an already-tagged file gets its cover re-fetched and
        # re-attached, in case an earlier run embedded artwork a player disliked.
        if force_art and do_art and not dry_run:
            vid = (existing or {}).get("id") or metadata.extract_id_from_filename(path)
            if vid and embed_artwork_cover(cfg, path, vid):
                return RetagItem(file=path, query="", status="art")
        return RetagItem(file=path, query="", status="embedded")

    item = RetagItem(file=path, query="", before=before)

    # --- 1) Exact path: the filename carries the YouTube id -> no guessing. ---
    vid = metadata.extract_id_from_filename(path)
    if vid and (use_tags or use_filename):
        meta = {
            "id": vid,
            "url": to_watch_url(vid),
            # Prefer authoritative data we already embedded over a prior retag;
            # this lets us write the standard tags without another network call.
            "title": str((existing or {}).get("title") or before.get("title") or ""),
            "artist": str((existing or {}).get("artist") or before.get("artist") or ""),
            "source": "retag",
            "album": str((existing or {}).get("album") or before.get("album")
                         or "yt-dlp · retag"),
        }
        # Get authoritative title/artist when we still have none on record.
        if (not meta["title"] or not meta["artist"]) and do_tags:
            fetched = fetch_track(vid, cfg)
            if fetched:
                meta["title"] = fetched.title or meta["title"]
                meta["artist"] = fetched.artist or meta["artist"]
        item.query = f"[id] {vid}"
        item.after = meta
        item.status = "matched"  # exact: id came straight from the filename
        if not dry_run:
            write_ok = True
            if do_tags:
                write_ok = metadata.embed(
                    path, meta, preserve_standard=preserve_standard
                )
            _backfill_art(item, cfg, path, vid, has_artwork=has_artwork,
                          force_art=force_art, do_art=do_art, dry_run=False)
            if do_tags and not write_ok:
                item.status = "failed"
        return item

    # --- 2) Fallback: look the track up by title/artist (search). ---
    if use_tags:
        query = _query_from_tags(before)
    else:
        query = ""
    if not query and use_filename:
        query = _query_from_file(path)
    item.query = query
    if not query:
        item.status = "no_match"
        return item

    try:
        candidates = search(query, cfg, count=8)
    except Exception as exc:
        logger.warning("search failed for %r: %s", query, exc)
        item.status = "failed"
        return item

    match, exact = _pick_match(query, candidates)
    if not match:
        item.status = "no_match"
        return item

    meta = {
        "id": match.id,
        "url": match.url,
        "title": match.title or before.get("title") or "",
        "artist": match.artist or before.get("artist") or "",
        "source": "retag",
        "album": before.get("album") or "yt-dlp · retag",
    }
    item.after = meta
    item.status = "matched" if exact else "best_guess"

    if not dry_run:
        write_ok = True
        if do_tags:
            write_ok = metadata.embed(
                path, meta, preserve_standard=preserve_standard
            )
        _backfill_art(item, cfg, path, match.id, has_artwork=has_artwork,
                      force_art=force_art, do_art=do_art, dry_run=False)
        if do_tags and not write_ok:
            item.status = "failed"
    return item


def retag_paths(paths: list[str], cfg: dict, *, dry_run: bool = False,
                preserve_standard: bool = True, force_art: bool = False,
                progress_cb=None) -> list[RetagItem]:
    """Retag a file or every *.mp3 under each directory.

    ``progress_cb(idx, total, filepath)`` is invoked before each file is
    processed (used to render a live progress bar).
    """
    targets = collect_mp3_targets(paths)
    total = len(targets)
    out: list[RetagItem] = []
    for i, t in enumerate(targets, start=1):
        if progress_cb:
            progress_cb(i, total, t)
        out.append(
            retag_file(t, cfg, dry_run=dry_run, preserve_standard=preserve_standard,
                       force_art=force_art)
        )
    return out