"""fyp2mp3 local API server: FastAPI app factory.

Design:

* **App factory** (:func:`create_app`) so tests can build isolated apps
  against a temp DB via ``FYP2MP3_DB_PATH`` (or an explicit ``cfg``).
* **Thin HTTP layer**: every route handler validates input (Pydantic), calls
  one service function, and returns the service's plain dict. Service errors
  are translated to HTTP status codes in one place (``_service_error_handler``):
  ``NotFoundError`` → 404, ``ConflictError`` → 409, ``InvalidInputError`` → 400.
* **DB safety under concurrency**: the service layer opens a short-lived
  connection per call (WAL + 5s busy timeout + FK enforcement), so HTTP
  request handlers never hold a connection across awaits and never share a
  connection between threads. Long-running YouTube pulls run in a worker
  thread (``anyio.to_thread``) so the event loop stays responsive.
* **AntV G6 readiness**: ``/api/graph/g6`` (and every graph-mutating route)
  returns ``{nodes: [...], edges: [...]}`` with **string ids** and all domain
  metadata inside ``data`` objects — see ``g6.py``.
* **Frontend hosting**: CORS for localhost dev, ``/media`` serves the local
  music library, ``/`` serves ``web/`` (the future single-page G6 frontend).

Run locally::

    .venv/bin/python -m fyp2mp3.api        # http://127.0.0.1:8791
    # or: .venv/bin/uvicorn fyp2mp3.api.app:create_app --factory --port 8791
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote as urllib_quote

from fastapi import BackgroundTasks, FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import db, g6, graph, scheduler
from ..services import (
    ConflictError,
    InvalidInputError,
    NotFoundError,
    ServiceError,
    discovery,
    downloads,
    enrich,
    graphs,
    library,
    queue,
    settings,
    system,
)
from ..services.downloads import DownloadPlan
from . import schemas

logger = logging.getLogger(__name__)

# The SPA ships INSIDE the package (src/fyp2mp3/web) so a plain
# `pip install fyp2mp3[api]` serves the UI without a source checkout.
# src/fyp2mp3/api/app.py -> api -> fyp2mp3
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
DEFAULT_PORT = 8791

# ---------------------------------------------------------------------------
# Loopback-safe body chunking.
#
# This machine's loopback interface truncates TCP writes larger than ~16 KB
# (raw sockets, http.server, uvicorn — everything). Paced writes of <=8 KB
# transfer reliably, so response bodies larger than one chunk are re-emitted
# as multiple <=8 KB ASGI body messages with a tiny pause between writes.
# Small responses pass through untouched (single message, zero overhead).
# Content-Length stays correct: only body *messages* are split, never bytes.
# ---------------------------------------------------------------------------
LOOPBACK_CHUNK = 8 * 1024
LOOPBACK_PAUSE_S = 0.005


class ChunkedBodyMiddleware:
    """Re-chunk large ``http.response.body`` messages into loopback-safe
    pieces (pure ASGI middleware; transparent for small bodies)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_wrapped(message):
            if message["type"] != "http.response.body":
                await send(message)
                return
            body = message.get("body", b"")
            if len(body) <= LOOPBACK_CHUNK:
                await send(message)
                return
            more_flag = message.get("more_body", False)
            total = len(body)
            for i in range(0, total, LOOPBACK_CHUNK):
                piece = body[i:i + LOOPBACK_CHUNK]
                last = (i + LOOPBACK_CHUNK) >= total
                await send({
                    "type": "http.response.body",
                    "body": piece,
                    "more_body": bool(more_flag or not last),
                })
                if not last:
                    await asyncio.sleep(LOOPBACK_PAUSE_S)

        await self.app(scope, receive, send_wrapped)

# Local-only CORS: the G6 frontend is served by this same server in prod and
# by a Vite dev server in development; both are localhost origins.
LOCAL_ORIGINS = [
    "http://localhost",
    "http://127.0.0.1",
    "http://localhost:5173",   # vite default
    "http://127.0.0.1:5173",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]


def _error(status: int, message: str, detail: str = "") -> JSONResponse:
    return JSONResponse(status_code=status,
                        content={"ok": False, "error": message,
                                 "detail": detail})


def _open_in_finder(path: Path) -> tuple[bool, str]:
    """Launch the OS file manager showing ``path`` with the FILE SELECTED
    (reveal-in-finder).

    Returns ``(ok, detail)``. Only paths the registry recorded are ever passed
    here; the spawned process is detached and outlives the request.
    """
    try:
        if sys.platform == "darwin":
            # Finder: reveal the file itself (its folder opens, file selected).
            subprocess.Popen(["open", "-R", str(path)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True)
            return True, "open -R"
        if sys.platform.startswith("win"):
            # Explorer: "reveal" the file in its folder.
            subprocess.Popen(["explorer", "/select,", str(path)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True)
            return True, "explorer /select"
        return _reveal_linux(path)
    except Exception as exc:  # noqa: BLE001 — surface the failure, don't crash
        return False, str(exc)


def _reveal_linux(path: Path) -> tuple[bool, str]:
    """Reveal + SELECT the file on Linux.

    Preferred: the desktop-agnostic ``org.freedesktop.FileManager1.ShowItems``
    D-Bus method (implemented by Nautilus, Thunar, Nemo, …) — it opens the
    containing folder and highlights the file. Falls back to KDE Dolphin's
    ``--select`` CLI, then to merely opening the folder with ``xdg-open`` (the
    file cannot be selected then).
    """
    # ---- 1) FileManager1.ShowItems — opens the folder, SELECTS the file.
    try:
        uri = "file://" + urllib_quote(str(path))
        result = subprocess.run(
            ["dbus-send", "--session", "--dest=org.freedesktop.FileManager1",
             "--type=method_call", "/org/freedesktop/FileManager1",
             "org.freedesktop.FileManager1.ShowItems",
             f"array:string:{uri}", "string:"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
        if result.returncode == 0:
            return True, "FileManager1.ShowItems (file selected)"
    except Exception:  # noqa: BLE001 — dbus-send missing / blocked / no service
        pass

    # ---- 2) KDE Dolphin CLI selector.
    try:
        subprocess.Popen(["dolphin", "--select", str(path)],
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True, "dolphin --select"
    except Exception:  # noqa: BLE001 — dolphin missing
        pass

    # ---- 3) Last resort: open the containing folder (no selection).
    subprocess.Popen(["xdg-open", str(path.parent)],
                     stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return True, f"xdg-open {path.parent} (folder only)"


def create_app(cfg: dict | None = None) -> FastAPI:
    """Build the FastAPI application (idempotent; safe for tests)."""
    cfg = cfg or system.resolve_config()

    # Re-apply persisted runtime settings (from app_settings) onto the live
    # cfg dict, so every service/worker reads the user's saved overrides. The
    # base snapshot for "restore to defaults" is captured during this pass.
    settings.load_persisted(cfg)

    # ---- lifecycle: ensure the DB schema + start the queue worker ----------
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        path = db.ensure_db(cfg)
        logger.info("fyp2mp3 API using database: %s", path)

        # The persistent download-queue worker: one polling thread that drains
        # the queue strictly one track at a time. Hosted by the API server so
        # the frontend's pause/resume/remove calls reach a live worker.
        worker = queue.QueueWorker(cfg)
        try:
            worker.start()
        except Exception:  # a broken worker must not kill the API server
            logger.exception("failed to start the download queue worker")
        _app.state.queue_worker = worker
        yield
        worker.stop()

    app = FastAPI(
        title="fyp2mp3 API",
        description=(
            "Local backend for the fyp2mp3 music-library agent — powers the "
            "AntV G6 graph frontend. All YouTube-touching endpoints are "
            "throttled by the shared polite-request gate."
        ),
        version=system.app_version()["version"],
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=LOCAL_ORIGINS,
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Outermost: re-chunks EVERY response body (API JSON, artwork bytes,
    # static files) into loopback-safe pieces. See the block comment above.
    app.add_middleware(ChunkedBodyMiddleware)

    # ---- service error -> HTTP status mapping (one place) ------------------
    @app.exception_handler(ServiceError)
    async def _service_error_handler(_request, exc: ServiceError):
        if isinstance(exc, NotFoundError):
            return _error(404, str(exc))
        if isinstance(exc, ConflictError):
            return _error(409, str(exc))
        if isinstance(exc, InvalidInputError):
            return _error(400, str(exc))
        return _error(500, str(exc))

    # ---- scheduler timeout -> HTTP 503 (busy, retry shortly) ---------------
    @app.exception_handler(scheduler.SchedulerTimeout)
    async def _scheduler_timeout_handler(_request,
                                         exc: scheduler.SchedulerTimeout):
        """A task waited out its ``scheduler_max_wait_seconds`` in the
        priority queue. 503 tells the frontend 'the gate is busy — the active
        task is still finishing; retry shortly', instead of an opaque 500."""
        return _error(503, "scheduler busy", str(exc))

    # ---- health / meta ----------------------------------------------------
    @app.get("/api/health", tags=["meta"])
    async def health() -> dict:
        return {"ok": True, "db": str(db.resolve_db_path(cfg)),
                "version": system.app_version()["version"]}

    @app.get("/api/version", tags=["meta"])
    async def version() -> dict:
        return system.app_version()

    @app.get("/api/config", tags=["meta"])
    async def config() -> dict:
        """Effective configuration (secrets redacted to presence booleans)."""
        return system.effective_config(cfg)

    # ---- runtime settings (Settings modal: read / update / reset) ---------
    @app.get("/api/settings", tags=["meta", "settings"])
    async def settings_get() -> dict:
        """The editable settings surface: defaults, current values, schema.

        ``schema`` describes each control (type/bounds/label/help/section) so
        the Settings modal can render itself from this payload alone.
        """
        return settings.get_all(cfg)

    @app.post("/api/settings", tags=["settings"])
    async def settings_update(body: schemas.SettingsUpdateRequest) -> dict:
        """Validate + persist + apply a (partial) set of runtime settings.

        Values are validated (type + numeric bounds) server-side; valid keys
        are written to the DB and applied to the live ``cfg`` immediately, so
        active workers, library scans and graph expansion honor them at once.
        Per-key failures are returned in ``errors`` (HTTP 200 with ``ok:
        false``) so the frontend can flag exactly which field is bad without
        discarding the valid ones.
        """
        return settings.update(cfg, body.values)

    @app.post("/api/settings/reset", tags=["settings"])
    async def settings_reset() -> dict:
        """Delete every persisted override and restore the layered defaults."""
        return settings.reset(cfg)

    @app.get("/api/throttle", tags=["meta"])
    async def throttle() -> dict:
        """The atomic YouTube gate's actual timings for this server process."""
        return system.throttle_stats()

    @app.get("/api/scheduler", tags=["meta"])
    async def scheduler_status() -> dict:
        """The priority scheduler's live state (who runs, who waits).

        Zero-parallelism gate for ALL YouTube/yt-dlp work: ``active`` is the
        task currently holding the single execution slot, ``waiting`` lists
        queued tasks in execution order. The ``legend`` documents the priority
        tiers (lower value = higher priority). The download-queue panel uses
        this to show "waiting for expand" states without guessing.
        """
        out = scheduler.describe()
        out["max_wait_seconds"] = float(
            cfg.get("scheduler_max_wait_seconds",
                    scheduler.DEFAULT_MAX_WAIT_S))
        return out

    # ---- registry / library -----------------------------------------------
    @app.get("/api/tracks", response_model=schemas.TrackListResponse,
             tags=["library"])
    async def list_tracks(
        state: str | None = Query(
            None, description="Filter: downloaded|blacklisted|previously_seen"),
    ) -> dict:
        tracks = library.list_tracks(cfg, state=state)
        return {"tracks": tracks, "count": len(tracks)}

    # ---- artist recovery ---------------------------------------------------
    @app.get("/api/tracks/artists", tags=["library"])
    async def track_artists(
        ids: str = Query("", description="comma-separated track ids"),
    ) -> dict:
        """Read-only: the recovered artist of each requested track.

        The frontend uses this to pick up artists filled in by a background
        recovery pass (``POST /api/tracks/artists/enrich``) without re-fetching
        the whole graph. Tracks that still have no artist are simply omitted;
        ``missing_total`` is the registry-wide count (drives the Settings line).
        """
        wanted = [x.strip() for x in (ids or "").split(",") if x.strip()]
        return {"artists": enrich.artists_for(cfg, wanted),
                "missing_total": enrich.missing_count(cfg)}

    @app.post("/api/tracks/artists/enrich", tags=["library"])
    async def track_artists_enrich(
        background: BackgroundTasks,
        body: schemas.ArtistEnrichRequest | None = None,
    ) -> dict:
        """Recover missing artists in the **background** (gated YouTube pulls).

        Returns immediately with how many tracks will be checked; the pass
        itself runs after the response, one non-downloading metadata extraction
        per track, through the ``BACKGROUND_FETCH`` scheduler slot and the
        atomic request gate (so it queues behind downloads/Expands and is paced
        by ``delay_between_requests``). Successful results are persisted, and
        the frontend polls ``GET /api/tracks/artists`` to show them.
        """
        ids = [str(i).strip() for i in ((body.ids if body else []) or [])
               if str(i or "").strip()]
        limit = body.limit if body else None
        enabled = bool(cfg.get("artist_enrichment_enabled", True))
        planned = enrich.candidates(cfg, track_ids=ids, limit=limit) \
            if enabled else []
        if planned:
            background.add_task(enrich.enrich_artists, cfg,
                                track_ids=ids, limit=limit)
        return {"ok": True, "queued": len(planned), "ids": planned,
                "enabled": enabled,
                "missing_total": enrich.missing_count(cfg)}

    @app.get("/api/tracks/{video_id}", response_model=schemas.TrackOut,
             tags=["library"])
    async def get_track(video_id: str) -> dict:
        return library.get_track(cfg, video_id)

    @app.post("/api/tracks/{video_id}/reveal", tags=["media"])
    async def reveal_track(video_id: str) -> dict:
        """Open the track's local file in the OS file manager (reveal-in-finder).

        Only tracks the registry marks as **downloaded** can be revealed (a
        locally downloaded file is required), and only the registry-recorded
        ``file_path`` is ever opened — never arbitrary client-supplied paths.
        """
        track = library.get_track(cfg, video_id)
        if track.get("state") != "downloaded":
            raise InvalidInputError(
                f"not downloaded (state={track.get('state') or 'unknown'}): {video_id}")
        file_path = (track.get("file_path") or "").strip()
        if not file_path:
            raise NotFoundError(f"no local file recorded for track: {video_id}")
        path = Path(file_path).expanduser()
        if not path.is_file():
            raise NotFoundError(f"file missing: {path}")
        ok, detail = _open_in_finder(path)
        return {"ok": ok, "path": str(path), "detail": detail}

    @app.post("/api/tracks/{video_id}/state",
              response_model=schemas.TrackOut, tags=["library"])
    async def set_track_state(video_id: str, body: schemas.StateChangeRequest) -> dict:
        result = library.set_track_state(cfg, video_id, body.state)
        return result["track"]

    @app.delete("/api/tracks/{video_id}", tags=["library"])
    async def delete_track(video_id: str) -> dict:
        return library.delete_track(cfg, video_id)

    @app.get("/api/events", response_model=schemas.EventsResponse,
             tags=["library"])
    async def list_events(
        after: int = Query(0, ge=0,
                           description="Only events with id > this (cursor)"),
        limit: int | None = Query(None, ge=1, le=1000),
        track: str | None = Query(None, description="One track's history"),
    ) -> dict:
        events = library.list_events(cfg, after=after, limit=limit,
                                     track_id=track)
        cursor = events[-1]["id"] if events else (after or None)
        return {"events": events, "count": len(events), "cursor": cursor}

    @app.delete("/api/events", tags=["library"])
    async def clear_events() -> dict:
        return library.clear_events(cfg)

    @app.post("/api/library/scan", tags=["library"])
    async def scan_library(body: schemas.ScanRequest) -> dict:
        """Scan a media folder into the permanent registry (db-scan flow)."""
        return library.scan_library_folder(cfg, body.folder)

    @app.get("/api/library/scan-preview", tags=["library"])
    async def scan_preview(
        folder: str = Query(..., description="Media folder to preview"),
    ) -> dict:
        """Per-file id discovery (no writes) for a folder."""
        records = library.scan_media_files(folder)
        return {
            "folder": folder,
            "records": records,
            "count": len(records),
            "with_id": sum(1 for r in records if r.get("video_id")),
        }

    # ---- library scan paths + multi-path resync (Settings modal) ----------
    @app.get("/api/library/paths", tags=["library"])
    async def library_paths_ep() -> dict:
        """The scan-path list: locked default + persisted custom folders."""
        return library.library_paths(cfg)

    @app.post("/api/library/paths", tags=["library"])
    async def library_paths_add(body: schemas.LibraryPathRequest) -> dict:
        """Persist a user-added library scan folder (deduped, must exist)."""
        return library.add_library_path(cfg, body.path)

    @app.delete("/api/library/paths", tags=["library"])
    async def library_paths_remove(
        path: str = Query(..., description="Custom scan folder to remove"),
    ) -> dict:
        """Remove a user-added scan folder (the default never removable)."""
        return library.remove_library_path(cfg, path)

    @app.post("/api/library/resync", tags=["library"])
    async def library_resync() -> dict:
        """Rescan EVERY configured library folder into the permanent registry.

        Runs the idempotent local metadata/YouTube-id bootstrap (no YouTube
        requests) over the default + custom paths; existing records are
        enriched, new ones inserted, duplicates never created.
        """
        return await _worker(lambda: library.resync_library(cfg))

    # ---- clear all app data (strict non-destructive) -----------------------
    @app.post("/api/app/clear", tags=["meta", "data"])
    async def clear_app_data() -> dict:
        """Wipe all database records (tracks, queue, sessions, graphs, events).

        **Never touches media files on disk** — this is pure SQL state reset.
        Runtime settings and the configured scan paths are preserved.
        """
        return await _worker(lambda: system.clear_app_data(cfg))

    # ---- discovery (YouTube; throttled) ------------------------------------
    @app.post("/api/find", tags=["discovery"])
    async def find(body: schemas.FindRequest) -> dict:
        """Radio-mix recommendations around seeds (candidates remembered)."""
        def _run() -> dict:
            tracks = discovery.find_similar(
                cfg, body.seeds, limit=body.limit, max_total=body.max_total)
            return {"tracks": [t.to_dict() for t in tracks],
                    "count": len(tracks), "seeds": body.seeds}
        return await _worker(_run)

    @app.post("/api/search", tags=["discovery"])
    async def search(body: schemas.SearchRequest) -> dict:
        def _run() -> dict:
            tracks = discovery.search_tracks(cfg, body.query, count=body.count)
            return {"tracks": [t.to_dict() for t in tracks],
                    "count": len(tracks), "query": body.query}
        return await _worker(_run)

    @app.get("/api/tracks/{video_id}/fetch", tags=["discovery"])
    async def fetch_track(video_id: str) -> dict:
        """Authoritative metadata for one video id (throttled, remembered)."""
        return await _worker(
            lambda: discovery.fetch_one(cfg, video_id).to_dict())

    @app.post("/api/radio", tags=["discovery"])
    async def radio(body: schemas.RadioRequest) -> dict:
        """Raw radio-mix pool around one seed (no registry writes)."""
        def _run() -> dict:
            tracks = discovery.radio_candidates(cfg, body.seed_id,
                                                limit=body.limit)
            return {"tracks": [t.to_dict() for t in tracks],
                    "count": len(tracks), "seed_id": body.seed_id}
        return await _worker(_run)

    @app.post("/api/expand-folder", tags=["discovery"])
    async def expand_folder_ep(body: schemas.ExpandFolderRequest) -> dict:
        """Fresh candidates from a folder's embedded ids (expand flow)."""
        def _run() -> dict:
            result = discovery.expand_folder_candidates(
                cfg, body.folder, per_seed=body.per_seed,
                max_total=body.max_total)
            return {**result.summary(),
                    "candidates": [t.to_dict() for t in result.candidates],
                    "folder": body.folder}
        return await _worker(_run)

    # ---- downloads (throttled; write-through registry records) -------------
    @app.post("/api/download/plan", tags=["downloads"])
    async def download_plan(body: schemas.DownloadRequest) -> dict:
        """Resolve inputs into a guarded/deduped plan WITHOUT downloading."""
        return await _worker(lambda: _make_plan(cfg, body).summary())

    @app.post("/api/download", tags=["downloads"])
    async def download(body: schemas.DownloadRequest) -> dict:
        """Execute a download batch (sequential, throttled, write-through).

        Long-running: one request can take minutes for a big batch. The G6
        frontend should prefer polling ``/api/events`` (or per-track state)
        for progress rather than awaiting this response.
        """
        return await _worker(lambda: downloads.run_plan(
            cfg, _make_plan(cfg, body),
            on_event=lambda kind, payload: logger.info("download %s: %s",
                                                       kind, payload)))

    # ---- persistent background download queue ------------------------------
    # The queue is drained one track at a time by the worker thread started in
    # the app lifespan; these routes only mutate/read the persisted queue.
    @app.post("/api/downloads/queue", tags=["downloads"])
    async def queue_enqueue(body: schemas.QueueEnqueueRequest) -> dict:
        """Add track ids to the queue.

        Idle-queue batches auto-clear the previous batch's finished
        (completed/failed/cancelled) rows first; tracks already marked
        downloaded (or blacklisted) in the registry are skipped.
        """
        return await _worker(lambda: queue.enqueue(cfg, body.track_ids))

    @app.get("/api/downloads/queue",
             response_model=schemas.QueueStatusResponse,
             tags=["downloads"])
    async def queue_status_ep() -> dict:
        """Queue summary + worker state + all items (drives the UI panel)."""
        return queue.queue_status(cfg)

    @app.post("/api/downloads/pause", tags=["downloads"])
    async def queue_pause() -> dict:
        """Pause the queue: the current download finishes, then no new items
        are picked up until resume."""
        return queue.pause(cfg)

    @app.post("/api/downloads/resume", tags=["downloads"])
    async def queue_resume() -> dict:
        return queue.resume(cfg)

    @app.post("/api/downloads/cancel", tags=["downloads"])
    async def queue_cancel() -> dict:
        """Cancel every pending download and clean partial files."""
        return queue.cancel_all(cfg)

    @app.post("/api/downloads/retry", tags=["downloads"])
    async def queue_retry() -> dict:
        """Re-queue every failed row (flips them back to pending for a fresh
        attempt); completed/cancelled rows are left untouched."""
        return queue.retry_failed(cfg)

    @app.post("/api/downloads/destination", tags=["downloads"])
    async def queue_destination_ep(
        body: schemas.QueueDestinationRequest) -> dict:
        """Set the download destination folder for the current queue.

        Persisted in ``queue_control``; the worker downloads every queued file
        into this folder (each file's real path is recorded on the track as
        usual). Empty folder clears the destination.
        """
        return queue.set_output_dir(cfg, body.folder)

    @app.post("/api/downloads/clear", tags=["downloads"])
    async def queue_clear() -> dict:
        """Delete every finished row (completed/failed/cancelled) — used by the
        frontend's Cancel All → Clear All switch when nothing is left to
        cancel."""
        return queue.clear_finished(cfg)

    @app.delete("/api/downloads/queue/{track_id}", tags=["downloads"])
    async def queue_remove(track_id: str) -> dict:
        """Remove a single track from the queue (any status)."""
        return queue.remove(cfg, track_id)

    # ---- graph workspaces ---------------------------------------------------
    @app.get("/api/graph/sessions", tags=["graph"])
    async def list_sessions() -> dict:
        rows = graphs.list_sessions(cfg)
        return {"sessions": rows, "count": len(rows)}

    @app.post("/api/graph/sessions/{name}/use", tags=["graph"])
    async def use_session(name: str) -> dict:
        """Switch the active session (the current 'graph tab')."""
        s = graphs.use_session(cfg, name)
        return {"ok": True, "session": s["name"], "id": s["id"]}

    @app.delete("/api/graph/sessions/{name}", tags=["graph"])
    async def delete_session(name: str) -> dict:
        return graphs.delete_session(cfg, name)

    @app.post("/api/graph/sessions", tags=["graph"])
    async def create_session(
        body: schemas.GraphCreateRequest) -> dict:
        """Create an empty session and make it the active tab."""
        return graphs.create_session(cfg, body.name)

    @app.post("/api/graph/sessions/{name}/rename", tags=["graph"])
    async def rename_session(name: str,
                             body: schemas.GraphRenameRequest) -> dict:
        return graphs.rename_session(cfg, name, body.name)

    @app.post("/api/resolve-track", tags=["discovery"])
    async def resolve_track(body: schemas.FetchTrackRequest) -> dict:
        """YouTube URL / id -> track record (registry first, live fetch else).

        Used by the 'paste YouTube link' new-tab flow — an interactive action,
        so the live fetch runs at INTERACTIVE scheduler priority (ahead of the
        download queue and all background fetches). The fetched track is
        remembered in the registry, so the session seed has full metadata.
        """
        return await _worker(
            lambda: discovery.resolve_track_reference(
                cfg, body.video_id).to_dict())

    @app.get("/api/library/tracks", tags=["library"])
    async def library_tracks(
        q: str = Query("", description="title/artist substring filter"),
        limit: int = Query(30, ge=1, le=200),
    ) -> dict:
        """Downloaded library tracks for the 'pick from library' flow."""
        q_lower = (q or "").strip().lower()
        tracks = library.list_tracks(cfg, state="downloaded")
        if q_lower:
            tracks = [
                t for t in tracks
                if q_lower in (t.get("title") or "").lower()
                or q_lower in (t.get("artist") or "").lower()
                or q_lower in (t.get("id") or "").lower()
            ]
        tracks = tracks[:limit]
        return {"tracks": tracks, "count": len(tracks)}

    @app.get("/api/graph/status", tags=["graph"])
    async def graph_status(
        session: str | None = Query(None)) -> dict:
        return graphs.stats(cfg, session)

    @app.post("/api/graph/new", response_model=schemas.G6GraphData,
              tags=["graph"])
    async def graph_new(body: schemas.GraphNewRequest,
                        background: BackgroundTasks) -> dict:
        """Seed a fresh graph; returns the new graph **as a G6 payload**.

        Seeding can hit YouTube (seed metadata resolution), so like every
        discovery route it runs in a worker thread; the YouTube pull inside is
        scheduler-gated (interactive priority — the user is staring at the
        new-tab spinner).
        """
        def _run() -> dict:
            result = graphs.new_graph(cfg, body.seeds, session=body.session,
                                      force=body.force)
            return _g6_payload(cfg, result["session"])
        payload = await _worker(_run)
        _queue_artist_recovery(background, cfg, payload)
        return payload

    @app.post("/api/graph/mixed", tags=["graph"])
    async def graph_mixed(body: schemas.MixedSessionRequest) -> dict:
        """Create a session from mixed sources — YouTube links + local-library
        tracks + folder paths — deduped, with every track an independent root.

        Returns the G6 payload plus ``skipped`` (missing/invalid/empty sources)
        and ``roots_added`` so the frontend can surface which sources were
        skipped and keep the setup overlay open when nothing was imported.
        """
        def _run() -> dict:
            result = graphs.create_mixed_session(
                cfg, links=body.links, library_ids=body.library_ids,
                folders=body.folders, session=body.session, force=body.force)
            payload = _g6_payload(cfg, result["session"])
            payload["skipped"] = result.get("skipped", {})
            payload["roots_added"] = result.get("roots")
            return payload
        return await _worker(_run)

    @app.post("/api/graph/expand", response_model=schemas.G6GraphData,
              tags=["graph"])
    async def graph_expand(body: schemas.GraphExpandRequest,
                           background: BackgroundTasks) -> dict:
        """Attach YouTube recommendations under a node; returns the **whole
        updated graph** as a G6 payload (so the frontend just re-renders).

        Freshly pulled recommendations often carry no artist; a bounded,
        gated recovery pass is queued in the background (see
        ``POST /api/tracks/artists/enrich``) and the frontend picks the
        recovered names up by polling ``GET /api/tracks/artists``.
        """
        def _run() -> dict:
            result = graphs.expand_node(cfg, body.track_id, count=body.count,
                                        session=body.session)
            return _g6_payload(cfg, result["session"])
        payload = await _worker(_run)
        _queue_artist_recovery(background, cfg, payload)
        return payload

    @app.post("/api/graph/discard", response_model=schemas.G6GraphData,
              tags=["graph"])
    async def graph_discard(body: schemas.GraphDiscardRequest) -> dict:
        def _run() -> dict:
            result = graphs.discard_tracks(cfg, body.track_ids,
                                           session=body.session)
            return _g6_payload(cfg, result["session"])
        return await _worker(_run)

    @app.post("/api/graph/clear", tags=["graph"])
    async def graph_clear(
        session: str | None = Query(None)) -> dict:
        return graphs.clear_graph(cfg, session)

    @app.get("/api/graph/g6", response_model=schemas.G6GraphData, tags=["graph"])
    async def graph_g6(session: str | None = Query(None)) -> dict:
        """The active (or named) session as an AntV G6 ``GraphData`` payload.

        Shape: ``{nodes: [{id, data: {...}}], edges: [{id, source, target,
        data: {...}}], session, roots, discards, stats}`` — string ids, all
        metadata inside ``data``, no extra calls needed to render/popups.
        """
        return _g6_payload(cfg, session)

    @app.get("/api/graph/tree", tags=["graph"])
    async def graph_tree(session: str | None = Query(None)) -> list:
        """Nested CLI-shape tree (``[{node, children: [...]}]``) — for text
        rendering parity with ``graph show``."""
        return graphs.tree(cfg, session)

    @app.get("/api/graph/flat", tags=["graph"])
    async def graph_flat(
        state: str = Query("all"),
        session: str | None = Query(None)) -> dict:
        """Deduped flat candidate list (download-batch input shape)."""
        items = graphs.graph_flat(cfg, session, state=state)
        return {"tracks": items, "count": len(items), "state": state}

    @app.get("/api/graph/snapshot", tags=["graph"])
    async def graph_snapshot_ep(session: str | None = Query(None)) -> dict:
        """Portable round-trip snapshot (import/export interchange shape)."""
        return graphs.graph_snapshot(cfg, session)

    @app.post("/api/graph/import", tags=["graph"])
    async def graph_import(body: schemas.GraphImportRequest) -> dict:
        """Import a session document.

        Two modes:

        * ``name`` / ``force`` — **create a new session** from the payload,
          named after ``name`` or the file's own session name (a shared session
          arriving on this machine). Track rows are upserted, so tracks this
          install already has keep their own state.
        * ``session`` — rebuild *that* session in place (the legacy behaviour).

        Accepts the versioned export envelope, the pre-versioning snapshot, a
        bare flat track list, an inline ``snapshot`` or a server-side ``path``.
        """
        if body.snapshot is None and not body.path:
            raise InvalidInputError("need either 'snapshot' or 'path'")
        if body.name or body.force:
            payload = body.snapshot
            if payload is None:
                def _read() -> Any:
                    source = Path(body.path)
                    if not source.exists():
                        raise NotFoundError(f"no such file: {body.path}")
                    return json.loads(source.read_text(encoding="utf-8"))
                payload = await _worker(_read)
            return await _worker(lambda: graphs.import_session(
                cfg, payload, name=body.name, force=body.force))
        if body.snapshot is not None:
            return await _worker(lambda: graphs.import_snapshot(
                cfg, body.snapshot, session=body.session))
        return await _worker(
            lambda: graphs.import_graph(cfg, body.path, session=body.session))

    @app.post("/api/graph/export", tags=["graph"])
    async def graph_export(body: schemas.SessionExportRequest) -> dict:
        """Export one session as the shareable, versioned session JSON.

        Without ``path`` the payload itself is returned (the browser downloads
        it); with ``path`` it is written server-side and a small summary is
        returned (CLI parity). ``downloaded_only`` / ``exclude_blacklisted`` /
        ``include_discards`` shape the shareable subset.
        """
        opts = dict(
            downloaded_only=body.downloaded_only,
            exclude_blacklisted=body.exclude_blacklisted,
            include_discards=body.include_discards,
        )
        if body.path:
            return await _worker(lambda: graphs.export_session_file(
                cfg, body.path, session=body.session, **opts))
        return await _worker(lambda: graphs.export_session(
            cfg, body.session, **opts))

    @app.get("/api/tracks/{video_id}/artwork", tags=["media"])
    async def track_artwork(video_id: str):
        """The cover art embedded in the track's local media file (if any).

        200 with the image bytes when the file has an embedded APIC frame;
        404 when the track is unknown or has no local artwork (the frontend
        falls back to the YouTube thumbnail). Responses cache aggressively:
        artwork only changes when the file is re-downloaded.
        """
        from fastapi import Response

        def _art():
            """Embedded APIC art first; unknown tracks just yield no art."""
            try:
                return library.track_artwork(cfg, video_id)
            except NotFoundError:
                return None, None

        def _thumb():
            """Proxy the YouTube thumbnail through the backend + gate (the
            browser cannot reach i.ytimg.com directly)."""
            try:
                return library.thumbnail_image(cfg, video_id)
            except NotFoundError:
                return None, None

        data, mime = await _worker(_art)
        if not data:
            data, mime = await _worker(_thumb)
        if not data:
            return JSONResponse(
                status_code=404,
                content={"ok": False,
                         "error": f"no artwork available for {video_id}",
                         "detail": "no embedded art and no YouTube thumbnail"},
            )
        return Response(
            content=data,
            media_type=mime or "image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/api/graph/roots", tags=["graph"])
    async def graph_roots(session: str | None = Query(None)) -> dict:
        def _run() -> dict:
            s = graphs.resolve_session(cfg, session)
            with db.open_db(cfg) as conn:
                rows = graph.roots(conn, s["id"])
            return {"roots": rows, "count": len(rows)}
        return await _worker(_run)

    # ---- local media serving ------------------------------------------------
    output_dir = os.path.expanduser(str(cfg.get("output_dir") or "~/Music"))
    if Path(output_dir).is_dir():
        app.mount("/media", StaticFiles(directory=output_dir),
                  name="media")

    @app.get("/api/media/files", tags=["media"])
    async def media_files() -> dict:
        """Listable media files with HTTP-servable ``/media/...`` URLs."""
        out: list[dict] = []
        root = Path(output_dir)
        if root.is_dir():
            for fp in sorted(root.rglob("*")):
                if fp.is_file() and fp.suffix.lower() in library.MEDIA_EXTS:
                    out.append({
                        "name": fp.name,
                        "url": f"/media/{fp.relative_to(root).as_posix()}",
                        "size": fp.stat().st_size,
                    })
        return {"files": out, "count": len(out), "root": output_dir}

    # ---- local folder browser (filesystem directory listing) ----------------
    @app.get("/api/fs/list", tags=["system"])
    async def fs_list(
        path: str | None = Query(None),
        files: str | None = Query(
            None,
            description="comma-separated extensions to also list as pickable "
                        "files, e.g. 'json' (omit for a folders-only listing)"),
    ) -> dict:
        """List one directory for the in-app browser (folder picker + the
        session-JSON file picker).

        Local, single-user trust boundary: the server runs on the user's own
        machine and this is the same surface the app already exposes for paths
        (media serving, reveal-in-finder). Returns
        ``{path, parent, subdirs, files}``; ``files`` stays empty unless the
        ``files`` extension filter is passed.
        """
        def _run() -> dict:
            return _list_directories(path, files=files)
        return await _worker(_run)

    @app.get("/api/fs/read", tags=["system"])
    async def fs_read(
        path: str = Query(..., description="absolute path of a text file"),
        max_bytes: int = Query(2_000_000, ge=1, le=20_000_000),
    ) -> dict:
        """Read a small text file for the in-app session-JSON import preview.

        The file picker returns an absolute path (the browser never sees the
        bytes), so the preview and the ``snapshot`` import both need the
        document's text back over HTTP. Only UTF-8 text up to ``max_bytes`` is
        served — never media/binaries — and the response carries the resolved
        path, the basename and the byte size.
        """
        def _run() -> dict:
            return _read_text_file(path, max_bytes=max_bytes)
        return await _worker(_run)

    # ---- static SPA mount (the G6 frontend ships inside the package) --------
    try:
        WEB_DIR.mkdir(exist_ok=True)
    except OSError:   # read-only site-packages: the files are already there
        pass
    index_file = WEB_DIR / "index.html"
    if not index_file.exists():
        try:
            index_file.write_text(
                "<!doctype html><title>fyp2mp3</title>"
                "<h1>fyp2mp3 API</h1><p>The G6 frontend will be served from here."
                "</p><p>Interactive API docs: <a href=\"/docs\">/docs</a></p>",
                encoding="utf-8",
            )
        except OSError:   # read-only install without bundled UI: API still serves
            pass

    # Serve the HTML shell with every local JS/CSS asset query-stamped by its
    # file mtime (``?v=<mtime>``), so editing app.js / app.helpers.js / the
    # stylesheet can never leave a browser holding a stale cached copy (the
    # reason a missing new helper once broke the Settings button and search).
    # Registered BEFORE the static mount so it wins for "/" while the mount
    # still serves every other file; index.html itself is sent no-cache.
    @app.get("/", include_in_schema=False, response_class=HTMLResponse)
    @app.get("/index.html", include_in_schema=False, response_class=HTMLResponse)
    async def index_page() -> HTMLResponse:
        try:
            html = index_file.read_text(encoding="utf-8")
        except OSError:
            return HTMLResponse(
                "<!doctype html><title>fyp2mp3</title>"
                "<h1>fyp2mp3 API</h1><p>The G6 frontend is missing.</p>",
                status_code=200,
            )
        return HTMLResponse(_versioned_index_html(html, WEB_DIR),
                            headers={"Cache-Control": "no-cache"})

    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True),
              name="web")

    return app


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
import re as _re

# Matches a local app asset reference: src="/app.js", src="/app.helpers.js",
# href="/app.css" — with or without an existing ?v=... query. The browser-side
# cache key then changes automatically whenever the file changes on disk.
_LOCAL_ASSET_SRC_RE = _re.compile(
    r'\b(src|href)="(/[^"?]+\.(?:js|css))(?:\?[^"]*)?"')


def _versioned_index_html(html: str, web_dir: Path) -> str:
    """Stamp every local JS/CSS reference in the HTML shell with ?v=<mtime>.

    Editing app.js / app.helpers.js must never leave a browser running a stale
    cached copy next to a fresh index.html: a missing new helper only surfaces
    as cryptic runtime errors (Settings button dead, search results empty).
    Using the file mtime means the query changes on every edit and no manual
    version bump is needed. Missing files just get mtime 0 (no crash).
    """
    def _repl(match: "_re.Match") -> str:
        attr, rel = match.group(1), match.group(2)
        try:
            mtime = int((Path(web_dir) / rel.lstrip("/")).stat().st_mtime_ns)
        except OSError:
            mtime = 0
        return f'{attr}="{rel}?v={mtime}"'

    return _LOCAL_ASSET_SRC_RE.sub(_repl, html)


from anyio import to_thread as _to_thread


async def _worker(fn):
    """Run a blocking service call in a worker thread.

    The service layer uses short-lived SQLite connections; running them in a
    thread keeps the event loop free and matches uvicorn's threadpool limits
    (SQLite itself serializes writers via WAL + busy_timeout).
    """
    return await _to_thread.run_sync(fn)


def _make_plan(cfg: dict, body: schemas.DownloadRequest) -> DownloadPlan:
    return downloads.plan_batch(cfg, urls=body.urls, tracks=body.tracks)


def _g6_payload(cfg: dict, session_name: str | None = None) -> dict:
    """Read the (updated) graph back and format it for AntV G6."""
    rows = graphs.graph_rows(cfg, session_name)
    return g6.graph_payload(
        rows["tracks"], rows["edges"],
        session=rows["session"],
        roots=rows["roots"],
        discards=rows["discards"],
        stats=rows["stats"],
    )


def _queue_artist_recovery(background: "BackgroundTasks", cfg: dict,
                           payload: dict) -> None:
    """Queue a bounded artist-recovery pass for a freshly pulled graph.

    Only nodes whose registry row has no artist are considered, so a graph of
    already-tagged tracks queues nothing. The pass itself is a background
    task: the response is not delayed, and each lookup runs through the
    ``BACKGROUND_FETCH`` scheduler slot + atomic request gate.
    """
    if not bool(cfg.get("artist_enrichment_enabled", True)):
        return
    missing: list[str] = []
    for node in (payload.get("nodes") or []):
        data = node.get("data") or {}
        if not str(data.get("artist") or "").strip():
            tid = str(data.get("trackId") or node.get("id") or "").strip()
            if tid:
                missing.append(tid)
    if not missing:
        return
    background.add_task(enrich.enrich_artists, cfg, track_ids=missing)


def _list_directories(path: str | None = None,
                      files: str | None = None) -> dict:
    """List the immediate entries of ``path`` for the in-app browser.

    Returns ``{path, parent, subdirs, files}``. A missing/empty ``path`` starts
    at the user's home directory; ``parent`` is the parent path (None at the
    root). ``files`` is an optional comma-separated extension filter (e.g.
    ``"json"``): when given, matching regular files are returned as
    ``{name, path, size}`` records — used by the session-JSON import picker.
    Unreadable entries are skipped rather than failing the whole listing.
    """
    import os

    base = (path or "").strip()
    if not base:
        base = os.path.expanduser("~")
    base = os.path.expanduser(base)
    p = Path(base)
    if not p.is_dir():
        raise InvalidInputError(f"not a directory: {base}")
    parent = str(p.parent)
    exts = _ext_filter(files)
    subdirs: list[str] = []
    file_rows: list[dict] = []
    try:
        for name in sorted(os.listdir(p)):
            try:
                entry = p / name
                if entry.is_dir():
                    subdirs.append(name)
                elif exts and entry.is_file() and entry.suffix.lower() in exts:
                    file_rows.append({
                        "name": name,
                        "path": str(entry),
                        "size": entry.stat().st_size,
                    })
            except OSError:
                continue
    except OSError:
        pass
    return {"path": str(p), "parent": parent, "subdirs": subdirs,
            "files": file_rows}


def _ext_filter(files: str | None) -> set[str]:
    """Normalize a comma-separated extension filter (``"json, txt"``) into a
    lowercase dotted set (``{".json", ".txt"}``); empty -> no file listing."""
    if not files:
        return set()
    return {
        "." + part.strip().lower().lstrip(".")
        for part in str(files).split(",")
        if part.strip()
    }


def _read_text_file(path: str, *, max_bytes: int = 2_000_000) -> dict:
    """Read a small UTF-8 text file for the session-JSON import preview.

    Only regular files are accepted (never directories/devices), the byte size
    is capped at ``max_bytes`` and binary/invalid UTF-8 content is rejected with
    a clear error — the picker is meant for session JSON documents.
    """
    raw = (path or "").strip()
    if not raw:
        raise InvalidInputError("a file path is required")
    source = Path(raw).expanduser()
    if not source.is_file():
        raise NotFoundError(f"no such file: {raw}")
    try:
        size = source.stat().st_size
    except OSError as exc:
        raise NotFoundError(f"cannot read {raw}: {exc}") from None
    if size > max_bytes:
        raise InvalidInputError(
            f"{source.name} is {size} bytes — larger than the "
            f"{max_bytes}-byte file limit")
    try:
        text = source.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise InvalidInputError(
            f"{source.name} is not a UTF-8 text file") from None
    except OSError as exc:
        raise NotFoundError(f"cannot read {raw}: {exc}") from None
    return {"path": str(source), "name": source.name, "size": size,
            "text": text}
