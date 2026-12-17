"""Download service: the CLI-agnostic download pipeline.

Extracted from ``cli.py``'s download command body (input guarding, duplicate
protection, per-run cap, per-file write-through) so the HTTP API can run the
exact same flow without any terminal UI. The interactive retry prompt and the
progress rendering stay CLI-only.

Two entry points:

* :func:`plan_batch` — resolve/guard/dedupe/cap a list of inputs into a
  concrete download plan (pure, no side effects beyond registry reads).
* :func:`run_plan` — execute a plan sequentially with per-file write-through
  registry recording (the API uses this; long-running, throttled by the shared
  YouTube gate).

Progress can be observed through the optional ``on_event`` callback so any
surface (CLI bars, API polling/SSE later) can render its own view.

Scheduling: every download executes inside a priority-scheduler slot
(``scheduler.py``) — at most ONE YouTube task runs per process, and the
acquisition is per track (not per batch) so interactive requests (node
Expand, priority 1) interleave between tracks of a batch.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from ..downloader import DownloadResult, download_url
from ..finder import is_video_reference
from .. import scheduler
from . import InvalidInputError
from . import library as _library

logger = logging.getLogger(__name__)

DownloadEventCb = Callable[[str, dict], None]

# Priority tier for direct (non-queue) downloads triggered by the user.
# Kept as a module constant so callers/tests can reference one obvious name;
# the value itself lives in scheduler.Priority (see the tuning notes there).
DIRECT_PRIORITY = scheduler.Priority.SINGLE_DOWNLOAD


@dataclass
class DownloadPlan:
    """A resolved, deduped download batch ready to execute."""
    items: list[tuple[str, dict | None]] = field(default_factory=list)
    skipped_duplicates: int = 0
    rejected: list[str] = field(default_factory=list)   # non-video inputs
    deferred: list[str] = field(default_factory=list)   # capped-out inputs
    cap: int = 0                                        # max_downloads_per_run

    @property
    def total(self) -> int:
        return len(self.items)

    def summary(self) -> dict:
        return {
            "to_download": len(self.items),
            "skipped_duplicates": self.skipped_duplicates,
            "rejected_non_video": len(self.rejected),
            "deferred_over_cap": len(self.deferred),
            "cap": self.cap,
        }


def _items_from_tracks(tracks: Iterable[dict]) -> list[tuple[str, dict | None]]:
    """(url, meta) pairs from candidate-track dicts (id/url preferred)."""
    items: list[tuple[str, dict | None]] = []
    for t in tracks:
        if not isinstance(t, dict):
            continue
        url = t.get("url") or t.get("id") or ""
        if url:
            items.append((url, t))
    return items


def plan_batch(cfg: dict, *,
               urls: Optional[list[str]] = None,
               tracks: Optional[list[dict]] = None) -> DownloadPlan:
    """Resolve inputs into a guarded, deduped, capped :class:`DownloadPlan`.

    ``urls`` are raw YouTube URLs/ids; ``tracks`` are candidate dicts (from
    ``find``/``expand`` JSON or a request body). Guarding rejects playlist /
    collection references; duplicate protection unions on-disk files with the
    permanent registry; the per-run cap defers the overflow.
    """
    urls = [u for u in (urls or []) if u]
    tracks = [t for t in (tracks or []) if isinstance(t, dict)]
    if not urls and not tracks:
        raise InvalidInputError(
            "download needs at least one URL (or a non-empty tracks list)"
        )

    if tracks and not urls:
        items = _items_from_tracks(tracks)
    else:
        items = [(u, None) for u in urls]
        if tracks:
            known = {t.get("id"): t for t in tracks if t.get("id")}
            items = [
                (u, known.get(u) or meta) for u, meta in items
            ]

    # Guard against playlist/collection inputs: a playlist ref would make
    # yt-dlp silently download a whole playlist. Accept either a single-video
    # URL or a track carrying its own valid video id.
    kept: list[tuple[str, dict | None]] = []
    rejected: list[str] = []
    for url, meta in items:
        if is_video_reference(url) or is_video_reference((meta or {}).get("id")):
            kept.append((url, meta))
        else:
            rejected.append(url or (meta or {}).get("id") or "")
    if rejected and not kept:
        raise InvalidInputError("no valid single-video inputs to download")

    # Duplicate protection: anything already on disk in the output folder OR
    # recorded in the permanent registry (downloaded/blacklisted/seen-on-disk).
    blocked = set(_library.existing_media_ids(cfg.get("output_dir"))) | \
        _library.blocked_download_ids(cfg, kept)
    kept, already = _library.partition_download_items(kept, blocked)

    cap = int(cfg.get("max_downloads_per_run") or 0)
    deferred: list[str] = []
    if cap > 0 and len(kept) > cap:
        deferred = [u for u, _ in kept[cap:]]
        kept = kept[:cap]

    return DownloadPlan(
        items=kept,
        skipped_duplicates=already,
        rejected=rejected,
        deferred=deferred,
        cap=cap,
    )


def download_one(cfg: dict, url: str, meta: dict | None = None,
                 progress_hook=None,
                 priority: "scheduler.Priority | int | None" = None,
                 label: str | None = None) -> DownloadResult:
    """One throttled download; write-through registry record on success.

    This is the single pacing-aware unit both surfaces share (the CLI's batch
    loop adds its retry prompt around this; the API calls it per request).

    Serialized through the priority scheduler (``scheduler.py``): each call
    acquires ONE execution slot for just this track, so direct downloads, the
    queue worker and every other YouTube task strictly take turns, and a
    higher-priority request (node Expand) can interleave between two tracks of
    a batch. The slot is released in a ``finally`` even when yt-dlp raises, so
    a failed download never wedges the scheduler.
    """
    pri = scheduler.Priority.SINGLE_DOWNLOAD if priority is None else priority
    lbl = label or (f"download {meta.get('id') or url}"
                    if isinstance(meta, dict) else f"download {url}")
    with scheduler.slot(pri, lbl, cfg=cfg):
        res = download_url(url, cfg, progress_hook=progress_hook, meta=meta)
        if res.okay and res.files:
            _library.record_single_download(cfg, url, meta, res)
        return res


def run_plan(cfg: dict, plan: DownloadPlan, *,
             on_event: Optional[DownloadEventCb] = None,
             progress_hook_factory=None) -> dict:
    """Execute a plan sequentially, paced by the shared YouTube gate.

    ``on_event(kind, payload)`` observes progress with ``kind`` in
    ``"start"`` | ``"result"`` | ``"done"``. Failed items are NOT retried
    here (the interactive retry loop is a CLI-only concern; API callers can
    simply re-request a failed item). Returns a plain summary dict.

    Each item runs through :func:`download_one`, which acquires its own
    scheduler slot per track — so a batch never monopolizes the gate, and
    interactive requests interleave between tracks.
    """
    def emit(kind: str, payload: dict) -> None:
        if on_event:
            try:
                on_event(kind, payload)
            except Exception:  # a broken observer must not kill the batch
                logger.exception("download event observer raised")

    results: list[dict] = []
    ok_count = skipped = failed = 0
    for i, (url, meta) in enumerate(plan.items, start=1):
        emit("start", {"index": i, "total": plan.total, "url": url,
                       "title": (meta or {}).get("title") or url})
        res = download_one(cfg, url, meta,
                           progress_hook=(progress_hook_factory(i, plan.total)
                                          if progress_hook_factory else None))
        entry: dict[str, Any] = {
            "url": url,
            "okay": res.okay,
            "skipped": res.skipped,
            "error": res.error,
            "note": res.note,
            "files": list(res.files or []),
        }
        info = res.info or {}
        if info.get("id"):
            entry["id"] = info.get("id")
        if info.get("title"):
            entry["title"] = info.get("title")
        results.append(entry)
        if res.okay:
            ok_count += 1
        elif res.skipped:
            skipped += 1
        else:
            failed += 1
        emit("result", entry)

    summary = plan.summary()
    summary.update({
        "downloaded": ok_count,
        "skipped_unavailable": skipped,
        "failed": failed,
        "results": results,
        "all_ok": failed == 0,
    })
    emit("done", summary)
    return summary
