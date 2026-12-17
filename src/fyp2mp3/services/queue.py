"""Download queue service: persisted queue + strictly sequential worker.

The queue is DB-backed (``download_queue`` + ``queue_control`` in ``db.py``) so
any process — the CLI, the HTTP API, or the frontend through the API — can
mutate it and every other process sees the same state. The *worker* lives in
the API server process (one ``QueueWorker`` polling thread started by the FastAPI
lifespan) and is the only thing that actually downloads.

Design rules (from the product spec):

* **Strictly sequential, concurrency = 1.** ``QueueWorker._tick`` claims at most
  one ``pending`` row per poll and downloads it before ever claiming another.
  Claims are atomic (optimistic conditional UPDATE), so even a second worker
  process can never download the same track twice. The in-flight download also
  runs inside a priority-scheduler slot (``scheduler.py``, priority
  ``DOWNLOAD_QUEUE`` — acquired per track via ``download_one``), so direct
  single-track downloads, interactive expands and queue downloads strictly
  take turns and never run in parallel.
* **Yields between tracks (non-preemptive).** The scheduler slot is acquired
  per individual track, never for the whole batch: while a queue track is
  downloading, a user-triggered Expand (priority ``INTERACTIVE``) queues up,
  runs as soon as the active track finishes (success OR failure), and only
  then does the worker claim its next track. The active download is never
  killed mid-flight.
* **Keep completed visible.** Rows are not auto-deleted when they finish; they
  remain in listings (``queue_status``) with their status. They are only
  cleared by the auto-clear rule or by an explicit remove.
* **Auto-clear on a fresh batch.** When items are enqueued while the queue is
  *idle* (no pending/downloading rows), the previous batch's
  completed/failed/cancelled rows are deleted first, so the queue is clean for
  the active session.
* **Pause = finish-then-halt.** ``pause`` sets a persisted flag; the worker
  lets the item currently downloading finish, then stops claiming. ``resume``
  flips it back. ``cancel_all`` flips every ``pending`` row to ``cancelled``
  and cleans partial files.
* **In-flight cannot be force-killed.** ``download_url`` runs yt-dlp
  synchronously inside the process (not as a killable subprocess), so the one
  row being downloaded always completes. Removing that row mid-flight deletes
  the row (the finished file is not registered afterwards) and cleans any
  partial artifacts.

Partial-file cleanup: yt-dlp with ``continuedl`` can leave ``*.part`` /
``*.ytdl`` siblings next to the final file. Cleanup removes those for a given
track id from the output folder.
"""
from __future__ import annotations

import datetime
import logging
import os
import threading
import time
from pathlib import Path
from typing import Optional

from .. import db, registry, scheduler as _scheduler, throttle
from . import NotFoundError
from ._common import canon_video_id
from ..registry import utc_now_iso
from . import downloads as _downloads

logger = logging.getLogger(__name__)

# --- statuses ---------------------------------------------------------------
PENDING = "pending"
DOWNLOADING = "downloading"
COMPLETED = "completed"
FAILED = "failed"
PAUSED = "paused"
CANCELLED = "cancelled"

STATUSES = (PENDING, DOWNLOADING, COMPLETED, FAILED, PAUSED, CANCELLED)
# Items that are still "in the active session" (drive the remaining counter).
ACTIVE = (PENDING, DOWNLOADING)
# Items that finished (kept visible until clear / new batch).
TERMINAL = (COMPLETED, FAILED, CANCELLED)

# How stale a heartbeat must be before the worker is reported as NOT running.
HEARTBEAT_TTL_S = 8.0


def _now() -> str:
    return utc_now_iso()


def _now_ts() -> float:
    """Wall clock (float epoch) for heartbeat TTL math."""
    return datetime.datetime.now(datetime.timezone.utc).timestamp()


def _canon(vid: str) -> str:
    """YouTube URL -> video id (bare 11-char ids pass through unchanged)."""
    return canon_video_id(vid) or (vid.strip() or "")


# --------------------------------------------------------------------------- #
# control table plumbing
# --------------------------------------------------------------------------- #
def ensure_queue(cfg: dict) -> None:
    """Create queue tables + the single control row (idempotent)."""
    db.ensure_db(cfg)
    now = _now()
    with db.open_db(cfg) as conn:
        conn.execute(
            "INSERT INTO queue_control (id, paused, updated_at) "
            "VALUES (1, 0, ?) ON CONFLICT(id) DO NOTHING", (now,)
        )


def _control(conn) -> dict:
    conn.execute(
        "INSERT INTO queue_control (id, paused, updated_at) VALUES (1, 0, ?) "
        "ON CONFLICT(id) DO NOTHING", (_now(),)
    )
    row = conn.execute(
        "SELECT paused, heartbeat, updated_at, output_dir "
        "FROM queue_control WHERE id=1"
    ).fetchone()
    return dict(row or {"paused": 0, "heartbeat": None, "updated_at": "",
                        "output_dir": ""})


def worker_state(cfg: dict, *, now: Optional[float] = None) -> dict:
    """``{running, paused}`` for the global queue worker.

    ``running`` is derived from the persisted heartbeat: True when the worker
    polled within ``HEARTBEAT_TTL_S`` and is not paused. With no server up
    (no worker), the heartbeat goes stale and this reports ``running: False``.
    """
    with db.open_db(cfg) as conn:
        ctrl = _control(conn)
    now = now or _now_ts()
    paused = bool(ctrl.get("paused"))
    hb = ctrl.get("heartbeat")
    alive = False
    if hb:
        try:
            alive = datetime.datetime.fromisoformat(hb).timestamp() + \
                HEARTBEAT_TTL_S >= now
        except (ValueError, TypeError):
            alive = False
    return {"running": bool(alive and not paused), "paused": paused}


def queue_destination(cfg: dict) -> str:
    """The persisted download destination ('' when the user never set one).

    ``effective_output_dir`` merges this with the config default; use that for
    anything that decides where files actually land.
    """
    ensure_queue(cfg)
    with db.open_db(cfg) as conn:
        return _control(conn).get("output_dir") or ""


def effective_output_dir(cfg: dict) -> str:
    """The folder downloads go into: the explicitly chosen destination when the
    user set one (📁↓), otherwise the config ``output_dir`` default — so a fresh
    queue always has somewhere to download and never errors out."""
    stored = queue_destination(cfg)
    out = (stored or "").strip() or (cfg.get("output_dir") or "").strip()
    return os.path.expanduser(out) if out else ""


def set_output_dir(cfg: dict, folder: str) -> dict:
    """Set the queue's download destination (persisted in ``queue_control``).

    The path is stored as typed (a later download records each file's real
    path into the registry ``tracks.file_path``). Empty input clears it.
    """
    ensure_queue(cfg)
    folder = (folder or "").strip()
    now = _now()
    with db.open_db(cfg) as conn:
        conn.execute(
            "INSERT INTO queue_control (id, paused, output_dir, updated_at) "
            "VALUES (1, 0, ?, ?) ON CONFLICT(id) "
            "DO UPDATE SET output_dir=?, updated_at=?",
            (folder, now, folder, now),
        )
    return {"output_dir": folder, "set": True}


# --------------------------------------------------------------------------- #
# queue mutations (CLI + REST share these)
# --------------------------------------------------------------------------- #
def enqueue(cfg: dict, track_ids: list[str]) -> dict:
    """Add track ids to the queue in order.

    Rules, in order:

    * normalize ids (URLs -> video ids; drop empties);
    * **auto-clear the previous batch** when the queue is idle (no
      pending/downloading rows): delete completed/failed/cancelled rows;
    * skip tracks already ``downloaded``/``blacklisted`` in the registry;
    * an ACTIVE queue row (pending/downloading) blocks a re-add
      (``already_queued`` — once queued and not done, a track can't be queued
      again); a TERMINAL row (completed/failed/cancelled) does not block —
      re-adding flips that row back to ``pending`` (``reenqueued``), so failed
      or cancelled tracks stay selectable and re-queuable.

    Returns ``{added, skipped_downloaded, already_queued, cleared}``.
    """
    ensure_queue(cfg)
    ids: list[str] = []
    seen: set[str] = set()
    for raw in track_ids:
        vid = _canon(raw or "")
        if vid and vid not in seen:
            seen.add(vid)
            ids.append(vid)
    if not ids:
        return {"added": 0, "skipped_downloaded": 0,
                "already_queued": 0, "cleared": 0}

    # Duplicate protection: anything permanently downloaded or blacklisted.
    now = _now()
    with db.open_db(cfg) as conn:
        blocked = registry.ids_blocking_download(conn, ids)
        active = int(conn.execute(
            "SELECT COUNT(*) FROM download_queue "
            "WHERE status IN ('pending','downloading')"
        ).fetchone()[0])
        cleared = 0
        if active == 0:
            cur = conn.execute(
                "DELETE FROM download_queue WHERE status IN "
                "('completed','failed','cancelled')"
            )
            cleared = cur.rowcount
        # Only tracks with an ACTIVE queue row are "already queued". A terminal
        # row (completed/failed/cancelled) does NOT lock the track: re-adding it
        # re-queues it by flipping the old row back to pending (so cancelled or
        # failed tracks stay selectable/re-queuable, one row per track).
        queued_active = {
            r["track_id"]
            for r in conn.execute(
                "SELECT track_id FROM download_queue "
                "WHERE status IN ('pending','downloading')"
            ).fetchall()
        }

        skipped_downloaded = 0
        already_queued = 0
        reenqueued = 0
        added_ids: list[str] = []
        for vid in ids:
            if vid in blocked:
                skipped_downloaded += 1
                continue
            if vid in queued_active:
                already_queued += 1
                continue
            moved = conn.execute(
                "UPDATE download_queue SET status='pending', error_message='', "
                "completed_at=NULL, added_at=? "
                "WHERE track_id=? AND status IN ('completed','failed','cancelled')",
                (now, vid),
            ).rowcount
            if moved > 0:
                reenqueued += 1
                added_ids.append(vid)
                continue
            row = registry.get_track(conn, vid) or {}
            conn.execute(
                "INSERT INTO download_queue "
                "(track_id, status, title, artist, url, added_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (vid, PENDING,
                 row.get("title") or "", row.get("artist") or "",
                 row.get("url") or f"https://www.youtube.com/watch?v={vid}",
                 now),
            )
            added_ids.append(vid)
    added = len(added_ids) - reenqueued
    return {
        "added": added,
        "reenqueued": reenqueued,
        "skipped_downloaded": skipped_downloaded,
        "already_queued": already_queued,
        "cleared": cleared,
        "queued_ids": added_ids,
    }


def queue_status(cfg: dict) -> dict:
    """Queue listing + summary counts + worker state (the GET payload)."""
    ensure_queue(cfg)
    with db.open_db(cfg) as conn:
        ctrl = _control(conn)
        rows = conn.execute(
            "SELECT * FROM download_queue ORDER BY added_at, id"
        ).fetchall()
        latest = conn.execute(
            "SELECT track_id FROM download_queue WHERE status='completed' "
            "ORDER BY completed_at DESC, id DESC LIMIT 1"
        ).fetchone()
    items = [dict(r) for r in rows]
    counts: dict[str, int] = {s: 0 for s in STATUSES}
    for it in items:
        counts[it["status"]] += 1
    downloaded = counts[COMPLETED]
    not_downloaded = counts[PENDING] + counts[DOWNLOADING] + counts[FAILED]
    # The most recently completed track (drives the panel's open-in-finder
    # button — reveal needs a registry record with a real local file).
    last_completed = latest["track_id"] if latest else None
    return {
        "items": items,
        "counts": counts,
        "downloaded": downloaded,
        "not_downloaded": not_downloaded,
        "total": len(items),
        "last_completed": last_completed,
        # The folder downloads land in: explicit choice or config default.
        "output_dir": effective_output_dir(cfg),
        "worker": worker_state(cfg),
        # Effective inter-download pause (base +/- jitter) so the UI can show
        # what the queue worker is currently waiting between tracks.
        "download_delay": list(throttle.download_delay(cfg)),
    }


def clear_finished(cfg: dict) -> dict:
    """Delete every finished row (completed/failed/cancelled) — the "Clear All"
    counterpart to cancel, used when there is nothing left to cancel."""
    ensure_queue(cfg)
    with db.open_db(cfg) as conn:
        cur = conn.execute(
            "DELETE FROM download_queue WHERE status IN "
            "('completed','failed','cancelled')"
        )
    return {"cleared": cur.rowcount}


def retry_failed(cfg: dict) -> dict:
    """Re-queue every failed row for a fresh attempt (``failed`` -> ``pending``).

    This is the dedicated "retry all failed" action behind the panel's ↻ button:
    each red failed row is flipped back to ``pending`` with its error cleared
    and timestamps reset, so the worker picks it up on its next poll. Unlike
    ``enqueue``'s auto-clear, completed and cancelled rows are left exactly as
    they are — the panel's history is never wiped.
    """
    ensure_queue(cfg)
    now = _now()
    with db.open_db(cfg) as conn:
        cur = conn.execute(
            "UPDATE download_queue SET status='pending', error_message='', "
            "completed_at=NULL, added_at=? WHERE status='failed'", (now,)
        )
    return {"retried": cur.rowcount}


def pause(cfg: dict) -> dict:
    """Pause the queue worker: current item finishes, no new items picked up."""
    ensure_queue(cfg)
    now = _now()
    with db.open_db(cfg) as conn:
        conn.execute(
            "UPDATE queue_control SET paused=1, updated_at=? WHERE id=1", (now,)
        )
    return worker_state(cfg)


def resume(cfg: dict) -> dict:
    """Resume the queue worker (also bumps the heartbeat to wake it)."""
    ensure_queue(cfg)
    now = _now()
    with db.open_db(cfg) as conn:
        conn.execute(
            "UPDATE queue_control SET paused=0, heartbeat=?, updated_at=? "
            "WHERE id=1", (now, now)
        )
    return worker_state(cfg)


def cancel_all(cfg: dict) -> dict:
    """Cancel every pending item; clean partial files for them.

    The currently-downloading row is left alone (in-flight downloads finish;
    see the module docstring) — it is NOT marked cancelled.
    """
    ensure_queue(cfg)
    now = _now()
    with db.open_db(cfg) as conn:
        cur = conn.execute(
            "UPDATE download_queue SET status='cancelled', error_message='', "
            "completed_at=? WHERE status='pending'", (now,)
        )
        cancelled_rows = [
            dict(r) for r in conn.execute(
                "SELECT * FROM download_queue WHERE status='cancelled'"
            ).fetchall()
        ]
    cleaned = 0
    for row in cancelled_rows:
        cleaned += _clean_partial_files(cfg, row["track_id"])
    return {"cancelled": cur.rowcount, "cleaned": cleaned,
            "downloading_left": _counts_downloading(cfg)}


def _counts_downloading(cfg: dict) -> int:
    """Number of rows still mid-download (for cancel/report messages)."""
    with db.open_db(cfg) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM download_queue WHERE status='downloading'"
        ).fetchone()
    return int(row[0])


def remove(cfg: dict, track_id: str) -> dict:
    """Remove every queue row for ``track_id`` (any status).

    When the row is mid-download the row is simply deleted: the in-flight
    download finishes on disk (it can't be force-killed) but the finished file
    is NOT registered, and any partial artifacts for the track are cleaned.
    """
    ensure_queue(cfg)
    vid = _canon(track_id)
    if not vid:
        raise NotFoundError(f"could not parse a track id: {track_id}")
    with db.open_db(cfg) as conn:
        existed = conn.execute(
            "SELECT 1 FROM download_queue WHERE track_id=?", (vid,)
        ).fetchone()
        if existed is None:
            raise NotFoundError(f"track not in queue: {vid}")
        conn.execute("DELETE FROM download_queue WHERE track_id=?", (vid,))
    cleaned = _clean_partial_files(cfg, vid)
    return {"track_id": vid, "removed": True, "cleaned": cleaned}


# --------------------------------------------------------------------------- #
# worker primitives
# --------------------------------------------------------------------------- #
def claim_next(cfg: dict) -> Optional[dict]:
    """Atomically claim the oldest pending row as ``downloading``.

    The optimistic conditional UPDATE means two racing workers can never both
    claim the same row (WAL serializes the writes; the loser's UPDATE matches
    0 rows and returns None).
    """
    with db.open_db(cfg) as conn:
        cand = conn.execute(
            "SELECT id FROM download_queue "
            "WHERE status='pending' "
            "AND NOT EXISTS (SELECT 1 FROM download_queue "
            "                   WHERE status='downloading') "
            "ORDER BY id LIMIT 1"
        ).fetchone()
        if cand is None:
            return None
        cur = conn.execute(
            "UPDATE download_queue SET status='downloading', "
            "error_message='' WHERE id=? AND status='pending'", (cand["id"],)
        )
        if cur.rowcount == 0:
            return None  # another worker claimed it first
        row = conn.execute(
            "SELECT * FROM download_queue WHERE id=?", (cand["id"],)
        ).fetchone()
        return dict(row) if row is not None else None


def _has_pending(cfg: dict) -> bool:
    """True when a pending row is still waiting (so a delay is worth setting)."""
    with db.open_db(cfg) as conn:
        row = conn.execute(
            "SELECT 1 FROM download_queue WHERE status='pending' LIMIT 1"
        ).fetchone()
    return row is not None


def _finalize(cfg: dict, row_id: int, status: str,
              error_message: str = "") -> bool:
    """Write the outcome back to a claimed row (guarded by status).

    Returns True when the row was still ``downloading`` (i.e. the update
    landed). A row that was removed/cancelled meanwhile is left untouched.
    """
    now = _now()
    with db.open_db(cfg) as conn:
        cur = conn.execute(
            "UPDATE download_queue SET status=?, error_message=?, "
            "completed_at=? WHERE id=? AND status='downloading'",
            (status, error_message, now, row_id),
        )
        return cur.rowcount > 0


def run_one(cfg: dict, row: dict, download_fn=None) -> dict:
    """Download one claimed queue row through the shared sequential pipeline.

    ``download_fn`` defaults to :func:`services.downloads.download_one` (which
    acquires one priority-scheduler slot for THIS track — priority
    ``DOWNLOAD_QUEUE`` — and writes through to the registry + event log on
    success), so interactive requests interleave between queue tracks. A row
    removed while in-flight is left untouched.

    An exception raised by the downloader (unexpected crash, bug, killed
    extractor) is caught and recorded as a ``failed`` row — it must never
    leave the row stuck in ``downloading`` nor propagate into the worker loop
    unhandled.
    """
    download_fn = download_fn or _default_download
    vid = row["track_id"]
    url = row.get("url") or f"https://www.youtube.com/watch?v={vid}"
    meta = {
        "id": vid,
        "url": url,
        "title": row.get("title") or "",
        "artist": row.get("artist") or "",
        "source": "queue",
    }
    try:
        res = download_fn(cfg, url, meta)
    except Exception as exc:  # noqa: BLE001 — a crashed download is a failed row
        logger.exception("queue download crashed for %s", vid)
        reason = f"crashed: {exc}"
        _finalize(cfg, row["id"], FAILED, error_message=reason)
        return {"track_id": vid, "okay": False, "landed": True,
                "error": reason}
    if res.okay and res.files:
        landed = _finalize(cfg, row["id"], COMPLETED)
        return {"track_id": vid, "okay": True, "landed": landed,
                "file": res.files[0] if res.files else None}
    reason = res.error or res.note or "download failed"
    if getattr(res, "skipped", False):
        reason = f"skipped (unavailable): {reason}" if res.error else reason
    landed = _finalize(cfg, row["id"], FAILED, error_message=str(reason))
    return {"track_id": vid, "okay": False, "landed": landed,
            "error": str(reason)}


def _default_download(cfg: dict, url: str, meta: dict):
    """The worker's default downloader: the shared sequential pipeline.

    Routed at ``DOWNLOAD_QUEUE`` priority so the queue always yields to
    interactive actions and direct downloads (see ``scheduler.Priority``).
    """
    return _downloads.download_one(
        cfg, url, meta,
        priority=_scheduler.Priority.DOWNLOAD_QUEUE,
        label=f"queue download {meta.get('id') or url}")


def _clean_partial_files(cfg: dict, track_id: str) -> int:
    """Remove yt-dlp partial artifacts (``*.part`` / ``*.ytdl``) for a track.

    Scans the queue's *effective* output folder — the persisted destination
    when one is set, else the config default — so cleanup always matches where
    the worker actually writes. Only id-tagged names are ever deleted.
    """
    output = effective_output_dir(cfg) or None
    if not output:
        return 0
    removed = 0
    try:
        root = Path(output)
        for fp in root.iterdir():
            if not fp.is_file():
                continue
            name = fp.name
            if f"[{track_id}].part" in name or f"[{track_id}].ytdl" in name:
                try:
                    fp.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    logger.warning("could not remove partial file %s", fp)
    except OSError:
        logger.warning("could not scan output dir %s for partial files", output)
    return removed


# --------------------------------------------------------------------------- #
# the worker thread (hosted by the API server)
# --------------------------------------------------------------------------- #
class QueueWorker:
    """One strictly-sequential polling worker for the download queue.

    Start it from the FastAPI lifespan (or a long-lived process) so downloads
    actually flow; every other surface (CLI/API routes) only mutates the queue
    tables. Idempotent start; safe to construct in tests and call ``_tick``
    directly for deterministic run-throughs.

    Scheduling: each tick takes the priority-scheduler slot at
    ``DOWNLOAD_QUEUE`` priority *before* claiming a row, so interactive
    requests (Expand, priority 1) always interleave between two queue tracks
    (see ``_tick``'s docstring for the full handshake).
    """

    def __init__(self, cfg: dict, download_fn=None,
                 poll_interval: float = 1.5, rng=None):
        self.cfg = cfg
        self.download_fn = download_fn or _default_download
        self.poll_interval = poll_interval
        # Optional random source for the inter-download delay jitter (tests
        # inject a seeded/scripted one; real runs use the module RNG).
        self._rng = rng
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # Monotonic time before which the next track must NOT be claimed.
        # Set after every completed (or failed) download from the randomized
        # ``delay_between_downloads_seconds`` (+/- jitter) — so a batch drains
        # politely instead of backing up on the per-request gate alone.
        self._next_claim_at: float = 0.0

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        """Begin polling.

        Two deliberate safety defaults (no "insta downloading"):
        * the queue is forced to **paused** — the user explicitly presses
          Resume ▶ before any item is picked up;
        * rows left ``downloading`` by a crashed run are reset to ``pending``
          first (recovery), so a dead worker never dead-ends the queue.
        """
        ensure_queue(self.cfg)
        self._recover_stale()
        now = _now()
        with db.open_db(self.cfg) as conn:
            conn.execute(
                "UPDATE queue_control SET paused=1, heartbeat=?, updated_at=? "
                "WHERE id=1", (now, now)
            )
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="fyp2mp3-queue-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # -- internals ----------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:  # a bad tick must never kill the worker
                logger.exception("queue worker tick failed")
            self._stop.wait(self.poll_interval)

    def _recover_stale(self) -> None:
        with db.open_db(self.cfg) as conn:
            conn.execute(
                "UPDATE download_queue SET status='pending' "
                "WHERE status='downloading'"
            )

    def _tick(self) -> dict:
        """One pump: heartbeat, (if not paused) claim one row, download it.

        Deterministic enough to drive directly from tests.

        Yielding & interleaving (the scheduler handshake):

        * **Yield check** — before doing anything the worker asks the priority
          scheduler whether a higher-priority task (interactive expand, direct
          download) is waiting in the queue. If so it claims nothing this
          tick: the waiting task takes the execution slot next, and the worker
          resumes claiming on a later poll (1.5s). This is what makes "Expand
          clicked mid-download runs right after the active track"
          deterministic instead of racy.
        * **Slot before claim** — the scheduler slot is acquired *before* the
          DB row is claimed, so a row only flips to ``downloading`` when its
          download will actually start. If an interactive request arrives
          between the yield check and the acquisition, this worker waits in
          the scheduler queue (no row stuck mid-state) and the priority order
          guarantees the interactive task goes first.
        * **Non-preemptive** — the slot is released only when the track
          finishes (success or failure), never mid-download.
        """
        now = _now()
        with db.open_db(self.cfg) as conn:
            conn.execute(
                "INSERT INTO queue_control (id, paused, heartbeat, updated_at) "
                "VALUES (1, 0, ?, ?) ON CONFLICT(id) "
                "DO UPDATE SET heartbeat=?, updated_at=?", (now, now, now, now)
            )
            ctrl = _control(conn)
        if ctrl.get("paused"):
            return {"claimed": 0, "paused": True}
        # Back off while an interactive/direct task is queued: it takes the
        # slot next; the worker resumes claiming on a later poll.
        if _scheduler.has_higher_priority_waiters(
                _scheduler.Priority.DOWNLOAD_QUEUE):
            return {"claimed": 0, "paused": False, "yielded": True}
        # Explicit pause between two downloads (``delay_between_downloads_
        # seconds``, drifted by the jitter): after a track finishes the worker
        # refuses to claim the next one until this window elapsed. The wait
        # happens BEFORE taking the execution slot, so interactive tasks
        # (Expand, direct downloads) still run during the pause and the worker
        # simply starts its next track when both the slot and the pause allow
        # it. Sleep in short slices so stop OR pause interrupts it promptly
        # (a 30s pause must not ignore Pause / Ctrl+C for 30s).
        remaining = self._next_claim_at - time.monotonic()
        last_beat = 0.0
        while remaining > 0:
            if self._stop.wait(min(remaining, 0.25)):
                return {"claimed": 0, "paused": False, "stopping": True}
            now_m = time.monotonic()
            with db.open_db(self.cfg) as conn:
                if _control(conn).get("paused"):
                    return {"claimed": 0, "paused": True}
                # Keep the heartbeat fresh during a long pause so the UI does
                # not report the worker as dead (TTL 8s) while it politely
                # waits out e.g. a 10s delay between tracks.
                if now_m - last_beat >= 2.0:
                    hb = _now()
                    conn.execute(
                        "UPDATE queue_control SET heartbeat=?, updated_at=? "
                        "WHERE id=1", (hb, hb)
                    )
                    last_beat = now_m
            remaining = self._next_claim_at - time.monotonic()
        # Download folder: the explicitly chosen destination if set, else the
        # config default — there is always somewhere to download, no blocking.
        dest = effective_output_dir(self.cfg)
        if not dest:
            return {"claimed": 0, "paused": False, "no_destination": True}
        dl_cfg = {**self.cfg, "output_dir": dest}
        try:
            os.makedirs(dest, exist_ok=True)
        except OSError:
            logger.warning("download destination not creatable: %s", dest)
            return {"claimed": 0, "paused": False, "no_destination": True}
        # Take the execution slot BEFORE claiming a row (see docstring).
        try:
            token = _scheduler.gate.acquire(
                _scheduler.Priority.DOWNLOAD_QUEUE,
                "download queue worker", cfg=self.cfg)
        except _scheduler.SchedulerTimeout as exc:
            # Something at higher priority held the gate far too long. No row
            # was claimed, so there is nothing to unwind: report and retry on
            # the next poll.
            logger.info("queue worker yielded (scheduler busy): %s", exc)
            return {"claimed": 0, "paused": False, "scheduler_busy": True}
        try:
            # Re-check pause: the user may have paused while this worker was
            # waiting in the scheduler queue (finish-then-halt semantics).
            with db.open_db(self.cfg) as conn:
                if _control(conn).get("paused"):
                    return {"claimed": 0, "paused": True}
            row = claim_next(self.cfg)
            if row is None:
                return {"claimed": 0, "paused": False}
            result = run_one(dl_cfg, row, download_fn=self.download_fn)
            # Schedule the explicit pause before the NEXT track may be claimed
            # (drawn fresh each time: base +/- jitter). It only applies while
            # more work remains — an idle queue has nothing to delay, and the
            # first track of a fresh batch starts immediately.
            result["claimed"] = 1
            result["paused"] = False
            if _has_pending(self.cfg):
                delay = throttle.next_download_delay(self.cfg, rng=self._rng)
                self._next_claim_at = time.monotonic() + delay
                result["next_delay"] = round(delay, 3)
            else:
                self._next_claim_at = 0.0
            return result
        finally:
            # Always release, even when the download raised: a failed track
            # must never wedge the scheduler or starve the queue.
            _scheduler.gate.release(token)