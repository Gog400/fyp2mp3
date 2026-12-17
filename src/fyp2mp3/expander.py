"""Playlist expansion: grow a local MP3 library outward from its own tracks.

Strategy (single hop):
  1. scan a folder of downloaded MP3s and read each track's embedded fyp2mp3
     YouTube ID (skip files without one);
  2. run ``find`` (YouTube radio mix) once per unique seed, single hop;
  3. aggregate + dedupe candidate tracks;
  4. drop anything already downloaded (by id) so we only suggest new music;
  5. emit the fresh candidates (JSON + a URLs file) for approval.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .finder import Track, find_related
from .metadata import scan_folder

logger = logging.getLogger(__name__)


@dataclass
class ExpandResult:
    scanned: int = 0
    seeds: int = 0
    skipped_no_id: list[str] = field(default_factory=list)
    already_downloaded: int = 0
    candidates: list[Track] = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "scanned": self.scanned,
            "seeds": self.seeds,
            "skipped_no_id": self.skipped_no_id,
            "already_downloaded": self.already_downloaded,
            "new_candidates": len(self.candidates),
            "sources": sorted({t.source for t in self.candidates}),
        }


def expand_folder(
    folder: str,
    cfg: dict,
    *,
    per_seed: int = 10,
    max_total: int = 50,
    extra_seeds: list[str] | None = None,
    exclude_ids: set[str] | None = None,
    progress_cb=None,
) -> ExpandResult:
    """Expand a folder's embedded seeds into fresh candidate tracks.

    ``exclude_ids`` is an optional set of track ids that must never be
    suggested as fresh candidates (typically: registry ``downloaded`` ids the
    user already owns, plus ``blacklisted`` ids). It supplements the folder's
    own embedded seeds, which are always excluded.
    """
    res = ExpandResult()
    entries = scan_folder(folder)
    res.scanned = len(entries)

    seed_ids: list[str] = []
    for e in entries:
        if e["meta"] and e["meta"].get("id"):
            seed_ids.append(str(e["meta"]["id"]))
        else:
            res.skipped_no_id.append(e["name"])
    seed_ids += [s for s in (extra_seeds or []) if s]

    # Dedupe seeds while keeping order.
    seen: set[str] = set()
    unique_seeds = [s for s in seed_ids if not (s in seen or seen.add(s))]
    res.seeds = len(unique_seeds)

    if not unique_seeds:
        return res

    # Already-downloaded ids (from the embedded tags) must never be re-suggested.
    downloaded_ids = {s for s in unique_seeds}

    candidates = find_related(
        unique_seeds, cfg, limit=per_seed, max_total=max_total,
        on_seed=progress_cb if progress_cb else None,
    )
    blocked = downloaded_ids | set(exclude_ids or ())
    fresh = [t for t in candidates if t.id not in blocked]
    res.already_downloaded = len(candidates) - len(fresh)
    res.candidates = fresh
    return res