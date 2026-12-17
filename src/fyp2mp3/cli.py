"""fyp2mp3 command-line interface.

Subcommands intended to be easy for an LLM agent to call and parse:

    download  URL... [-f FILE] [--from-json FILE] [--out-dir DIR]
    find      URL|ID... [-f FILE] [--limit N] [--max N] [--json] [--save FILE.json]
    expand    -d DIR [--per-seed N] [--max N] [--json] [--save FILE.json]
    inspect   FILE_OR_DIR [--json]
    retag     FILE_OR_DIR... [--dry-run] [--no-preserve] [--json]
    search    QUERY [-c N] [--json]
    queue     enqueue|list|pause|resume|cancel|remove [--json] [ids...]
    config    [--show] [--dump]
    version

Exit codes: 0 success, 1 no-op/parse failure, 2 one-or-more downloads failed.
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import select
import sys
import time
from pathlib import Path

from . import __version__
from . import ui
from .config import load_config
from .downloader import make_progress_hook, debug_formats, check_ytdlp_health
from .retagger import collect_mp3_targets, retag_paths
from .finder import (
    read_seed_file,
    find_related,
    search,
    extract_video_id,
)
from . import metadata, jsonio
from . import db, graph  # connection-level modules (service layer wraps them)
from .services import discovery as services_discovery
from .services import downloads as services_downloads
from .services import ConflictError, InvalidInputError, NotFoundError
from .services import graphs as services_graphs
from .services import library as services_library
from .services import queue as services_queue
from .services import system as services_system
from .output import (
    print_json,
    print_track_list,
    tracks_to_json,
)
from .throttle import gate_stats, reset_gate_stats


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="fyp2mp3",
        description="YouTube music downloader + recommender for LLM agents.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--config", help="path to a YAML config file")
    p.add_argument("--verbose", action="store_true", help="show yt-dlp warnings")
    sub = p.add_subparsers(dest="command")

    v = sub.add_parser("version", help="print version and exit")

    u = sub.add_parser(
        "update",
        help="upgrade yt-dlp to the latest and sync the pinned version "
             "(requirements.txt, pyproject.toml, README.md)",
    )
    u.add_argument("--dry-run", action="store_true",
                   help="report what would change without installing or editing")

    # download -----------------------------------------------------------
    d = sub.add_parser("download", help="download one or more videos to MP3")
    d.add_argument("urls", nargs="*", help="YouTube URLs or video ids")
    d.add_argument("-f", "--file", help="text file with URLs, one per line")
    d.add_argument("--from-json", dest="from_json",
                   help="JSON candidates file (from find/expand) to download & embed")
    d.add_argument("--out-dir", help="override output directory")

    # find -----------------------------------------------------------------
    f = sub.add_parser(
        "find",
        help="recommend similar music from a set of seed links (YouTube radio)",
    )
    f.add_argument("seeds", nargs="*", help="seed URLs / video ids")
    f.add_argument("-f", "--file", help="text file of seed links")
    f.add_argument("--limit", type=int, default=25,
                   help="candidates per seed (default 25)")
    f.add_argument("--max", type=int, default=50,
                   help="max total returned (default 50)")
    f.add_argument("--save", help="output dir (or full .json path) for the candidates "
                              "(default: ./expanded, timestamped)")
    f.add_argument("--no-save", action="store_true",
                   help="don't write the candidates file to disk")
    f.add_argument("--json", action="store_true", help="emit JSON for the LLM")

    # expand ----------------------------------------------------------------
    x = sub.add_parser(
        "expand",
        help="grow a folder of downloads: find similar from each embedded track id",
    )
    x.add_argument("-d", "--dir", required=True,
                   help="folder containing the already-downloaded MP3s")
    x.add_argument("--per-seed", type=int, default=10,
                   help="candidates per seed (default 10)")
    x.add_argument("--max", type=int, default=50,
                   help="max total fresh candidates (default 50)")
    x.add_argument("--save", help="output directory for expanded_<folder>_<ts>.json "
                              "(default: ./expanded)")
    x.add_argument("--json", action="store_true", help="emit JSON for the LLM")

    # inspect ----------------------------------------------------------------
    i = sub.add_parser(
        "inspect",
        help="read back embedded metadata from an MP3 (or every MP3 in a folder)",
    )
    i.add_argument("path", help="a single .mp3 file or a folder")
    i.add_argument("--json", action="store_true", help="emit JSON for the LLM")

    # debug-formats -----------------------------------------------------------
    d = sub.add_parser(
        "debug-formats",
        help="show what formats yt-dlp sees for a URL (diagnose format errors)",
    )
    d.add_argument("url", help="a YouTube URL or video id")
    d.add_argument("--json", action="store_true", help="emit JSON for the LLM")

    # retag ----------------------------------------------------------------
    r = sub.add_parser(
        "retag",
        help="embed fyp2mp3 metadata into Untagged MP3s by looking them up on YouTube",
    )
    r.add_argument("paths", nargs="+", help="MP3 file(s) or folder(s) with mp3s")
    r.add_argument("--dry-run", action="store_true",
                   help="just report what would be written, don't modify files")
    r.add_argument("--preserve-tags", dest="preserve_standard", action="store_true",
                   default=False,
                   help="write ONLY the machine-readable fyp2mp3 frame; leave any "
                        "existing title/artist/album/genre tags untouched")
    r.add_argument("--force-art", dest="force_art", action="store_true",
                   help="force re-attaching cover art even on files that are "
                        "already tagged (refetches + re-embeds the thumbnail)")
    r.add_argument("--json", action="store_true", help="emit JSON for the LLM")

    # search ---------------------------------------------------------------
    s = sub.add_parser("search", help="free-text YouTube search")
    s.add_argument("query", help="search terms")
    s.add_argument("-c", "--count", type=int, default=20)
    s.add_argument("--json", action="store_true")

    # split ----------------------------------------------------------------
    sp = sub.add_parser(
        "split",
        help="split an expanded/find candidates JSON into several JSON files",
    )
    sp.add_argument("file", help="input candidates JSON (a list, or dict with 'tracks')")
    sp.add_argument("--equal", type=int, metavar="PARTS",
                    help="split into this many (roughly) equal parts")
    sp.add_argument("--max-count", dest="max_count", type=int, metavar="N",
                    help="split into chunks of at most N tracks each")
    sp.add_argument("--out-dir", help="output directory (default ./expanded)")
    sp.add_argument("--delete-original", dest="delete_original", action="store_true",
                    help="delete the input JSON after splitting (default: keep it)")

    # config ---------------------------------------------------------------
    c = sub.add_parser("config", help="show effective configuration")
    c.add_argument("--show", action="store_true", help="print resolved config")
    c.add_argument("--dump", action="store_true",
                   help="print config as YAML (copy into your own file)")

    # db-scan ----------------------------------------------------------------
    dbscan = sub.add_parser(
        "db-scan",
        help="scan a folder of media files into the permanent registry "
             "(extract embedded/filename Youtube ids, mark as downloaded)",
    )
    dbscan.add_argument("dir", help="folder containing downloaded audio/video files")
    dbscan.add_argument("--json", action="store_true", help="emit JSON for the LLM")

    # db-events ----------------------------------------------------------------
    dbe = sub.add_parser(
        "db-events",
        help="read the append-only track event log (incremental updates for a "
             "frontend): downloaded / blacklisted / unblacklisted / seen",
    )
    dbe.add_argument("--after", type=int, default=0,
                     help="only events with id > this (the last id you processed)")
    dbe.add_argument("--limit", type=int, default=None,
                     help="max events to return")
    dbe.add_argument("--track", default=None,
                     help="only events for one track id")
    dbe.add_argument("--clear", action="store_true",
                     help="WIPE the entire event log and reset its id sequence "
                          "(reset your frontend cursor to 0 afterwards)")
    dbe.add_argument("--json", action="store_true", help="emit JSON for the LLM")

    # graph -------------------------------------------------------------------
    g = sub.add_parser(
        "graph",
        help="manage the active recommendation graph workspace "
             "(nodes/edges live on top of the permanent registry)",
    )
    g.add_argument(
        "action",
        choices=["new", "expand", "discard", "clear", "show", "status",
                 "export", "import", "list", "use", "delete"],
        help="new: create a fresh graph (auto-named unless --session is given) | "
             "expand: attach recommendations under a node | discard: hide a track "
             "this session, relinking its children to keep the branch | "
             "clear: wipe the workspace | show: print the tree | "
             "status: counts | export/import: shareable session JSON | list: sessions | "
             "use: switch the current session | delete: remove a session + its graph",
    )
    g.add_argument("ids", nargs="*",
                   help="track ids / youtube ids (for new/discard) or the seed "
                        "to expand")
    g.add_argument("--count", type=int, default=10,
                   help="children to attach per expand (default 10)")
    g.add_argument("--session", default=None,
                   help="workspace/session name (default: the current session, "
                        "or 'default' if none)")
    g.add_argument("--force", action="store_true",
                   help="rewrite an existing session without prompting (graph new); "
                        "skip confirmation (graph delete)")
    g.add_argument("--flat", action="store_true",
                   help="export a flattened list of distinct tracks "
                        "(default export is a shareable session JSON)")
    g.add_argument("--state", choices=["all", "downloaded", "blacklisted",
                                       "previously_seen"],
                   default="all",
                   help="with --flat, filter by registry state (default all)")
    g.add_argument("--downloaded-only", action="store_true",
                   help="session export: include only downloaded tracks")
    g.add_argument("--exclude-blacklisted", action="store_true",
                   help="session export: leave blacklisted tracks out")
    g.add_argument("--include-discards", action="store_true",
                   help="session export: include the session's hidden tracks")
    g.add_argument("--name", default=None,
                   help="graph import: create a NEW session with this name "
                        "(otherwise the file's own session name is used, "
                        "auto-suffixed when taken)")
    g.add_argument("--json", action="store_true", help="emit JSON for the LLM")

    # api ---------------------------------------------------------------------
    a = sub.add_parser(
        "api",
        help="serve the local HTTP API (FastAPI + uvicorn) that powers the "
             "AntV G6 graph frontend (same domain logic as the CLI over REST)",
    )
    a.add_argument("--host", default="127.0.0.1",
                   help="bind host (default 127.0.0.1)")
    a.add_argument("--port", type=int, default=8791,
                   help="bind port (default 8791)")
    a.add_argument("--reload", action="store_true",
                   help="auto-reload on code changes (development; config "
                        "then comes from env/config.yaml, not --config)")
    a.add_argument("--open", dest="open_browser", action="store_true",
                   help="open the UI in your browser once the server is up")

    # web ---------------------------------------------------------------------
    w = sub.add_parser(
        "web",
        help="start the local server AND open the graph UI in your browser "
             "(the one-command way to use the app)",
    )
    w.add_argument("--host", default="127.0.0.1",
                   help="bind host (default 127.0.0.1)")
    w.add_argument("--port", type=int, default=8791,
                   help="bind port (default 8791)")
    w.add_argument("--reload", action="store_true",
                   help="auto-reload on code changes (development)")
    w.add_argument("--no-open", dest="open_browser", action="store_false",
                   default=True,
                   help="do not open a browser (server only)")

    # queue -------------------------------------------------------------------
    q = sub.add_parser(
        "queue",
        help="manage the persistent background download queue "
             "(items are downloaded strictly one at a time by the API server",
    )
    q.add_argument(
        "action",
        choices=["enqueue", "list", "pause", "resume", "cancel", "clear",
                 "remove"],
        help="enqueue: add tracks (URLs or video ids) to the queue | "
             "list: queue items + status counts + worker state | "
             "pause: stop picking up new items (current one finishes) | "
             "resume: continue the queue | cancel: cancel all pending "
             "downloads | clear: delete every finished row (completed/failed/"
             "cancelled) | remove: delete specific tracks from the queue",
    )
    q.add_argument("ids", nargs="*",
                   help="track ids / youtube ids (for enqueue and remove)")
    q.add_argument("--json", action="store_true", help="emit JSON for the LLM")
    return p


def _download_with_retry(items, cfg, retry_wait: float = 5.0):
    """Run the full download batch with a rich per-file UI and retries.

    Failures are retried interactively: a 5-second countdown auto-retries if
    the user doesn't answer (Enter retries now, ``n`` skips). Non-TTY (LLM)
    callers never prompt. Results are aggregated across all attempts so the
    final report always reflects the whole batch, not just the last retry.

    Returns (results, all_ok, attempts). ``results`` has one entry per original
    item (final status); ``attempts[i]`` is how many tries item ``i`` took.
    """
    n = len(items)
    final: list = [None] * n        # final DownloadResult per original item
    attempts = [0] * n
    pending = list(range(n))        # original indices still to (re)try

    while pending:
        work = [(i + 1, items[i][0], items[i][1]) for i in pending]
        batch = _run_download_batch(work, cfg, total=n)
        still = []
        for k, i in enumerate(pending):
            attempts[i] += 1
            final[i] = batch[k]
            # Only transient failures are retried; skipped (unavailable) items
            # are permanent and should never be re-attempted.
            if not batch[k].okay and not batch[k].skipped:
                still.append(i)
        if not still:
            break
        if not sys.stdin.isatty():
            print(f"{len(still)} download(s) failed; non-interactive, "
                  f"not prompting for retry", file=sys.stderr)
            break
        if not _retry_prompt(len(still), retry_wait, sys.stderr):
            break
        pending = still

    retried_ok = sum(1 for i in range(n) if attempts[i] > 1 and final[i] is not None and final[i].okay)
    if retried_ok:
        print(f"  {retried_ok} item(s) succeeded only after retry.", file=sys.stderr)
    # All done == every item either downloaded or cleanly skipped (unavailable).
    all_ok = all(r is not None and (r.okay or r.skipped) for r in final)
    return final, all_ok, attempts


def _retry_prompt(count: int, wait: float, out) -> bool:
    """Ask whether to retry ``count`` failures; auto-retry after ``wait`` secs.

    Shows a live countdown that is cleared line-by-line (no leftover text).
    The terminal is put into cbreak mode so a single ``n`` keypress skips
    immediately (no Enter needed); any other key retries now. Falls back to a
    line-based read if raw-mode isn't available. Returns True to retry, False
    to give up.
    """
    out.write(f"\n  {count} download(s) failed.\n")
    out.flush()

    def clear(msg: str) -> None:
        # Overwrite the whole current line (with a trailing pad) so no old
        # prompt text lingers on screen.
        out.write("\r" + msg + " " * 70)
        out.flush()

    def finish(msg: str) -> None:
        out.write("\r" + msg + " " * 70 + "\n")
        out.flush()

    import os as _os
    try:
        import termios
        import tty
    except ImportError:
        termios = tty = None

    fd = sys.stdin.fileno()
    old = None
    if termios is not None:
        try:
            old = termios.tcgetattr(fd)
            tty.setcbreak(fd)
        except Exception:
            old = None

    try:
        deadline = time.monotonic() + wait
        shown = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                finish("  Auto-retrying now.")
                return True
            secs = int(remaining) + 1
            if secs != shown:
                clear(f"  Retrying in {secs:>2}s... (Enter = retry now, n = skip)")
                shown = secs
            ready, _, _ = select.select([sys.stdin], [], [], min(1.0, remaining))
            if not ready:
                continue
            if old is not None:
                # Raw single-key read (cbreak): 'n' skips, anything else retries.
                ch = _os.read(fd, 1).decode("utf-8", "replace").lower()
                if ch == "n":
                    finish("  Skipping retry.")
                    return False
                finish("  Retrying now.")
                return True
            line = sys.stdin.readline().strip().lower()
            if line in ("n", "no", "0"):
                finish("  Skipping retry.")
                return False
            finish("  Retrying now.")
            return True
    except (OSError, ValueError):
        finish("  Auto-retrying now.")
        return True
    finally:
        if old is not None:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
            except Exception:
                pass


def _run_download_batch(work, cfg, total) -> list:
    """Download every (pos, url, meta) item with a per-file progress UI.

    ``pos`` is the original 1-based index so labels stay stable across retries.
    Spacing between tracks is handled by the same throttle clock that paces
    every internal yt-dlp request (the urlopen hook): after each track we wait
    at least ``delay_between_requests`` before starting the next, even if the
    previous track failed instantly, so a batch never bursts.

    On top of that per-request gate, an explicit inter-download pause
    (``delay_between_downloads_seconds``, drifted by its jitter) is honoured
    between tracks — the same rule the background queue worker applies — so a
    CLI batch and a queue batch behave identically.
    """
    from .throttle import guard_youtube_request, next_download_delay
    results = []
    for i, (pos, url, meta) in enumerate(work):
        # Cooldown between tracks: ensures paced spacing even on fast fails.
        if i > 0:
            # Explicit pause first (drifted, so never the exact number), then
            # the per-request gate — which is a no-op when the pause already
            # covered the delay window.
            pause = next_download_delay(cfg)
            if pause > 0:
                time.sleep(pause)
            guard_youtube_request(cfg)  # visible "· pacing ·" + real sleep
        results.append(_download_one_ui(url, meta, pos, total, cfg))
    return results


def _download_one_ui(url, meta, idx, total, cfg):
    """Render one download as a compact, uniform block:

        [2/16]  Artist - Title          <- data line (before the download)
        [████░░░░░░░░] 45.6%  5.9 MiB/s <- live progress bar (updates in place)
        ✔ SUCCESS /home/.../name.mp3
        <blank line gap between downloads>

    Minimal (silent) when ux is disabled.
    """
    out = sys.stderr
    meta = meta or {}
    label = f"{idx}/{total}"
    title = meta.get("title") or url
    artist = meta.get("artist") or ""
    name = f"{artist} - {title}" if artist else title

    if ui.enabled():
        out.write(f"  {ui.cyan(out, label):>6}  {name}\n")
        out.flush()

    hook = make_progress_hook(bar_width=24, out=out) if ui.enabled() else None
    # Scheduler-gated shared pipeline (same unit the API/queue use): one
    # execution slot per track at SINGLE_DOWNLOAD priority, so a CLI download
    # can never run in parallel with the API server's queue worker or an
    # interactive expand. The CLI is a separate process, so this serializes
    # the *YouTube-facing pipeline* this process runs; cross-process
    # pacing/claims remain the queue's + throttle gate's job.
    res = services_downloads.download_one(cfg, url, meta, progress_hook=hook,
                                          label=f"cli download {meta.get('id') or url}")

    # Fallback-platform disclaimer, shown in BOTH UI and minimal modes so the
    # user always knows when the primary platform was swapped for a fallback.
    if res.okay and res.note:
        if ui.enabled():
            out.write(f"  {ui.yellow(out, '!')} {ui.dim(out, res.note)}\n")
        else:
            out.write(f"  # {res.note}\n")
        out.flush()

    if ui.enabled():
        if res.okay:
            dest = res.files[0] if res.files else "?"
            out.write(f"  {ui.success(out, chr(0x2714) + ' SUCCESS')} {ui.muted(out, dest)}\n")
        elif res.skipped:
            out.write(f"  {ui.yellow(out, chr(0x2295) + ' SKIPPED')} {ui.muted(out, str(res.error))}\n")
        else:
            out.write(f"  {ui.fail(out, chr(0x2718) + ' FAILED')} {ui.muted(out, str(res.error))}\n")
        out.write("\n")  # gap between downloads
        out.flush()

    # Write-through already happened inside services_downloads.download_one
    # (it records the file into the registry the moment it lands, so a
    # frontend polling the DB sees it immediately). Recording again here
    # would double-log the 'downloaded' event.
    return res


def _report_gate_stats() -> None:
    """Print the atomic throttle gate's ACTUAL timings for this run (stderr).

    Only prints when at least one request to a YouTube host was made. Kept as a
    ``#`` comment so stdout stays clean / parseable for LLM callers.
    """
    s = gate_stats()
    if not s["requests"]:
        return
    min_gap = s.get("min_gap")
    min_gap_s = f"min_gap {min_gap:.2f}s" if min_gap is not None else "min_gap n/a"
    print(
        f"# youtube gate: {s['requests']} request(s), waited {s['waited']:.1f}s "
        f"(avg {s['avg']:.2f}s, max {s['max']:.2f}s, {min_gap_s}) "
        f"@ delay_between_requests={s['effective_delay']:.1f}s",
        file=sys.stderr,
    )


# Thin CLI-side aliases for the shared service-layer implementations. The
# bodies live in ``services.library``; these historical names stay importable
# (and monkeypatchable in tests) as single-line bindings. Note: downloads now
# write through the registry inside ``services.downloads.download_one`` (the
# shared scheduler-gated pipeline), so the CLI no longer calls
# ``_record_single_download`` itself.
_existing_mp3_ids = services_library.existing_media_ids
_registry_download_blocked = services_library.blocked_download_ids
partition_download_items = services_library.partition_download_items
_record_single_download = services_library.record_single_download  # noqa: F401 (kept for compat)
_record_downloads = services_library.record_downloads


def _remember_pulls(cfg: dict, tracks) -> int:
    """Record pulled candidates as 'previously_seen'; returns inserts only."""
    return services_library.remember_pulls(cfg, tracks)["inserted"]


def _collect_inputs(urls: list[str], file: str | None) -> list[str]:
    """Combine CLI positional URLs and file contents (respecting order)."""
    results = list(urls)
    if file:
        results = results + read_seed_file(file)
    if not results and not sys.stdin.isatty():
        # Allow piped stdin: `echo URL | fyp2mp3 download`.
        # sys.stdin is read DIRECTLY here, not via fileinput.input(): fileinput
        # falls back to sys.argv[1:] when no stdin data is pending, so under
        # pytest/automation (whose argv carries non-file tokens) it would try
        # to open random strings as files and crash.
        results = [ln.strip() for ln in sys.stdin if ln.strip()]
    return results


def main(argv: list[str] | None = None) -> int:
    # UTF-8 + ANSI console first (Windows legacy code pages would otherwise
    # crash on the banner's block glyphs). Never fatal.
    ui.init_console()
    args = build_parser().parse_args(argv)
    overrides = {}
    if args.command == "download" and getattr(args, "out_dir", None):
        overrides["output_dir"] = args.out_dir
    if getattr(args, "verbose", False):
        overrides["verbose"] = True
    cfg = load_config(path=args.config, overrides=overrides)
    ui.ENABLED = bool(cfg.get("ux", True))
    # Each CLI invocation reports only its own YouTube requests/timings.
    reset_gate_stats()

    # Fail fast on a stale/mismatched yt-dlp: a launcher that accidentally
    # imports an old system yt-dlp (no challenge solver) makes EVERY download
    # die with soft errors like "The page needs to be reloaded" — and looks
    # exactly like a bot flag. A missing JS runtime is only a warning (yt-dlp
    # can still work / the runtime may appear mid-session). Only
    # YouTube-touching commands need this check at all.
    _touches_yt = {"download", "find", "expand", "retag", "search",
                   "debug-formats"}
    if args.command == "graph" and getattr(args, "action", None) == "expand":
        _touches_yt.add("graph")
    if args.command in _touches_yt:
        health = check_ytdlp_health()
        if not health["ok"]:
            print(f"  {ui.red(sys.stderr, '!')} yt-dlp environment problem: "
                  f"{health['problem']}", file=sys.stderr)
            print(f"    {health['fix']}", file=sys.stderr)
            return 1
        if health.get("warning"):
            print(f"  {ui.yellow(sys.stderr, '!') if ui.enabled() else '!'} "
                  f"{health['warning']}", file=sys.stderr)

    if not args.command:
        if ui.enabled():
            ui.show_main_screen(sys.stdout)
        else:
            print("fyp2mp3 — see 'fyp2mp3 <command> --help' or the README.",
                  file=sys.stderr)
        return 0

    try:
        if args.command == "version":
            print(f"fyp2mp3 {__version__}")
            return 0

        if args.command == "update":
            return _cmd_update(args, dry_run=args.dry_run)

        if args.command == "config":
            if args.dump:
                print(services_system.config_defaults_yaml(), end="")
            else:
                for k in sorted(cfg):
                    print(f"{k} = {cfg[k]!r}")
            return 0

        if args.command == "api":
            return _cmd_api(args, cfg)

        if args.command == "web":
            return _cmd_api(args, cfg)

        if args.command == "search":
            tracks = search(args.query, cfg, count=args.count)
            _remember_pulls(cfg, tracks)
            if args.json:
                print(tracks_to_json(tracks))
            else:
                print_track_list(tracks)
            _report_gate_stats()
            return 0

        if args.command == "find":
            seeds = _collect_inputs(args.seeds, args.file)
            if not seeds:
                print("find needs at least one seed link (or -f FILE)", file=sys.stderr)
                return 1
            on_seed, close_bar = ui.lazy_progress("find  ")
            try:
                tracks = find_related(
                    seeds, cfg, limit=args.limit, max_total=args.max,
                    on_seed=on_seed,
                )
            finally:
                close_bar()
            _remember_pulls(cfg, tracks)
            if not args.no_save:
                save_path = _auto_save_path("find", _find_source_name(args), args.save)
                jsonio.write_tracks_json(tracks, save_path)
                print(f"# {len(tracks)} candidates written to {save_path}", file=sys.stderr)
            if args.json:
                print(tracks_to_json(tracks))
            else:
                print(f"# {len(tracks)} similar tracks found:", file=sys.stderr)
                print_track_list(tracks)
            _report_gate_stats()
            return 0

        if args.command == "split":
            return _cmd_split(args)

        if args.command == "inspect":
            return _cmd_inspect(args, cfg)

        if args.command == "debug-formats":
            rc = _cmd_debug_formats(args, cfg)
            _report_gate_stats()
            return rc

        if args.command == "expand":
            rc = _cmd_expand(args, cfg)
            _report_gate_stats()
            return rc

        if args.command == "db-scan":
            return _cmd_db_scan(args, cfg)

        if args.command == "db-events":
            return _cmd_db_events(args, cfg)

        if args.command == "graph":
            rc = _cmd_graph(args, cfg)
            if args.action == "expand":
                _report_gate_stats()
            return rc

        if args.command == "queue":
            return _cmd_queue(args, cfg)

        if args.command == "retag":
            targets = collect_mp3_targets(args.paths)
            with ui.Progress(len(targets), label="retag ") as bar:
                items = retag_paths(
                    args.paths,
                    cfg,
                    dry_run=args.dry_run,
                    preserve_standard=args.preserve_standard,
                    force_art=args.force_art,
                    progress_cb=lambda i, total, f: bar.update(i, f),
                )
            if args.json:
                print_json([it.to_dict() for it in items])
            else:
                _summarize_retag(items, dry_run=args.dry_run)
            _report_gate_stats()
            return 0

        if args.command == "download":
            if args.from_json:
                tracks = jsonio.read_tracks_json(args.from_json)
                if not tracks:
                    print(
                        f"no tracks parsed from {args.from_json}", file=sys.stderr
                    )
                    return 1
            else:
                urls = _collect_inputs(args.urls, args.file)
                if not urls:
                    print(
                        "download needs at least one URL (or -f FILE)",
                        file=sys.stderr,
                    )
                    return 1
                tracks = None

            # Guard/dedupe/cap via the shared service layer (same flow the API
            # runs). Rejected playlist refs are reported the same way the old
            # inline loop did; the cap message stays CLI-side below.
            try:
                plan = services_downloads.plan_batch(
                    cfg, urls=urls if not args.from_json else None,
                    tracks=tracks)
            except InvalidInputError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            for rej in plan.rejected:
                print(f"  {ui.yellow(sys.stderr, '!') if ui.enabled() else '!'} "
                      f"skipping non-video input: {rej!r} "
                      f"(not a single video)", file=sys.stderr)
            items = plan.items
            already = plan.skipped_duplicates

            if ui.ENABLED:
                ui.show_banner(sys.stderr)
                if already:
                    print(f"  {ui.yellow(sys.stderr, str(already))} already in "
                          f"folder; skipped", file=sys.stderr)
                print(f"  {ui.bold(sys.stderr, str(len(items)))} item(s) to download\n",
                      file=sys.stderr)
            elif already:
                print(f"# {already} already in folder; skipped", file=sys.stderr)

            if not items:
                print("nothing new to download (all already present)",
                      file=sys.stderr)
                return 0
            deferred = plan.deferred
            if deferred:
                cap = plan.cap
                if ui.ENABLED:
                    print(f"  {ui.yellow(sys.stderr, str(len(items)))} of "
                          f"{len(items) + len(deferred)} downloaded this run "
                          f"(max_downloads_per_run={cap}); "
                          f"{len(deferred)} deferred.", file=sys.stderr)
                else:
                    print(f"# capped at {cap} downloads per run "
                          f"(max_downloads_per_run); {len(deferred)} deferred.",
                          file=sys.stderr)
            results, all_ok, attempts = _download_with_retry(items, cfg)
            ui.print_fancy_report(results, sys.stdout, attempts=attempts)
            _report_gate_stats()
            return 0 if all_ok else 2
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130

    return 0


def _cmd_inspect(args, cfg) -> int:
    import os

    path = args.path
    if not Path(path).exists():
        print(f"inspect: no such file or directory: {path}", file=sys.stderr)
        return 1
    if os.path.isdir(path):
        data = [
            {
                "file": e["name"],
                "path": e["path"],
                **metadata.read_all(e["path"]),
            }
            for e in metadata.scan_folder(path)
        ]
        if args.json:
            print_json(data)
        else:
            for rec in data:
                _print_inspect(rec["file"], rec, skip=("file", "path"))
        return 0

    rec = metadata.read_all(path)
    if args.json:
        print_json({"file": path, **rec})
    else:
        _print_inspect(path, rec)
    return 0


def _cmd_debug_formats(args, cfg) -> int:
    """Show what formats yt-dlp sees for a URL, using the tool's exact path."""
    url = args.url
    # Accept a bare video id (no scheme) like the other commands do.
    if "://" not in url and not url.startswith("watch"):
        url = f"https://www.youtube.com/watch?v={url}"
    try:
        data = debug_formats(url, cfg)
    except Exception as exc:  # surface unexpected internals clearly
        print(f"debug-formats: error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print_json(data)
    else:
        if not data.get("ok"):
            print(f"[{url}]")
            print(f"  fmt-solver error: {data.get('error', 'unknown')}")
            if data.get("detail"):
                print(f"  detail: {data['detail']}")
            log = data.get("log") or []
            if log:
                print("  yt-dlp log:")
                for ln in log:
                    print(f"    {ln}")
            return 1
        print(f"[{url}]  {data['format_count']} format(s) seen "
              f"(requested id: {data.get('requested_id')})")
        for f in data.get("formats", []):
            print(f"  {f.get('format_id'):>6}  {f.get('ext'):<6} "
                  f"v={f.get('vcodec') or '-'}  a={f.get('acodec') or '-'}  "
                  f"{f.get('resolution') or '-'}")
        log = data.get("log") or []
        if log:
            print("  yt-dlp log:")
            for ln in log:
                print(f"    {ln}")
    return 0 if data.get("ok") else 1


_RAW_ALIASES = {"tit2", "tpe1", "talb", "tcon"}


def _short_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _print_inspect(title: str, rec: dict, skip=()) -> None:
    """Render one inspect record as plain text: ``[title]`` + indented keys.

    The single shared renderer for both the single-file and folder-walk
    ``inspect`` paths, so both print identically — the fyp2mp3 JSON payload is
    shown inline as a compact string and the raw id3 alias keys are hidden.
    """
    print(f"[{title}]")
    for k, v in rec.items():
        if k in _RAW_ALIASES or k in skip:
            continue
        if k == "fyp2mp3":
            print(f"    fyp2mp3: {_short_json(v)}")
        else:
            print(f"    {k}: {v}")


def _summarize_retag(items, dry_run: bool) -> None:
    from collections import Counter

    counts = Counter(it.status for it in items)
    verb = "would " if dry_run else ""
    print(
        f"# scanned {len(items)} mp3s: {verb}tag {counts['matched'] + counts['best_guess']} "
        f"({counts['matched']} exact, {counts['best_guess']} best-guess), "
        f"{verb}art-refresh {counts['art']}, "
        f"skipped {counts['embedded']} already-tagged, "
        f"no match {counts['no_match']}, failed {counts['failed']}",
        file=sys.stderr,
    )
    for it in items:
        art = ""
        if it.art == "failed":
            art = "  [!!] cover art could not be fetched/embedded"
        elif it.art == "kept":
            art = "  [art kept]"
        elif it.art == "ok":
            art = "  [art ok]"
        if it.status in ("matched", "best_guess"):
            tag = "=" if it.status == "matched" else "~"
            match = it.after or {}
            print(f"  [{tag}] {it.before.get('title') or it.file}")
            if match:
                print(f"       -> {match.get('title')} - {match.get('artist')}  "
                      f"({match.get('url')}){art}")
        elif it.status == "art":
            print(f"  [art] {it.file}  (cover re-attached){art}")
        elif it.status == "no_match":
            print(f"  [?]  {it.query or it.file}  (no usable match)")
        elif it.status == "embedded":
            print(f"  [ok] {it.file}  (already tagged){art}")

    if not dry_run:
        return
    print("# dry-run: no files were modified", file=sys.stderr)


def _auto_save_path(prefix: str, source: str, save_arg: str | None = None) -> Path:
    """Build ``expanded/<prefix>_<source>_<timestamp>.json``.

    ``save_arg``, when it points to a .json file, is used verbatim (full path
    override tolerant of a ``.json`` suffix); otherwise it is the output
    *directory* (default ``./expanded``). The filename always carries the
    source and a timestamp so separate runs never collide.
    """
    if save_arg and save_arg.endswith(".json"):
        outpath = Path(save_arg)
        outpath.parent.mkdir(parents=True, exist_ok=True)
        return outpath
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", (source or "")).strip("-") or "seed"
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = Path(save_arg) if save_arg else Path("expanded")
    outdir.mkdir(parents=True, exist_ok=True)
    return outdir / f"{prefix}_{safe}_{ts}.json"


def _expand_save_path(src_dir: str, save_arg: str | None = None) -> Path:
    """Build 'expanded/expanded_<folder>_<timestamp>.json' for expand."""
    folder = Path(src_dir).resolve().name or "library"
    return _auto_save_path("expanded", folder, save_arg)


def _find_source_name(args) -> str:
    """Derive a source slug for a find run, for the saved filename."""
    if getattr(args, "file", None):
        return Path(args.file).stem
    single = [s for s in (args.seeds or []) if s]
    if len(single) == 1:
        from .finder import extract_video_id

        vid = extract_video_id(single[0])
        if vid:
            return vid
        return re.sub(r"[^A-Za-z0-9._-]+", "-", single[0]).strip("-") or "seed"
    return "seeds"


def _split_equal(items: list, parts: int) -> list:
    """Split ``items`` into ``parts`` chunks, as equal in size as possible."""
    n = len(items)
    parts = max(1, min(parts, n))  # never more chunks than items
    base, rem = divmod(n, parts)
    out, i = [], 0
    for p in range(parts):
        size = base + (1 if p < rem else 0)
        out.append(items[i:i + size])
        i += size
    return out


def _split_chunks(items: list, max_count: int) -> list:
    """Split ``items`` into consecutive chunks of at most ``max_count`` each."""
    max_count = max(1, max_count)
    return [items[i:i + max_count] for i in range(0, len(items), max_count)]


def _cmd_split(args) -> int:
    """Split a candidates JSON into numbered files.

    Output naming: ``expanded_<source>_<part>_<timestamp>.json`` where
    ``<source>`` is the input file's stem (so ``temp_exp.json`` produces
    ``expanded_temp_exp_1_<ts>.json``, ``expanded_temp_exp_2_<ts>.json``, ...).
    """
    path = Path(args.file)
    if not path.exists():
        print(f"no such file: {args.file}", file=sys.stderr)
        return 1

    tracks = jsonio.read_tracks_json(str(path))
    if not tracks:
        print(f"no tracks parsed from {args.file}", file=sys.stderr)
        return 1

    equal = args.equal or 0
    max_count = args.max_count or 0
    if equal > 0 and max_count > 0:
        print("use either --equal PARTS or --max-count N, not both", file=sys.stderr)
        return 1
    if equal <= 0 and max_count <= 0:
        print("need --equal PARTS or --max-count N", file=sys.stderr)
        return 1

    parts = _split_equal(tracks, equal) if equal > 0 else _split_chunks(tracks, max_count)

    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    source = path.stem
    outdir = Path(args.out_dir) if args.out_dir else Path("expanded")
    outdir.mkdir(parents=True, exist_ok=True)

    written = []
    for i, chunk in enumerate(parts, start=1):
        outpath = outdir / f"expanded_{source}_{i}_{ts}.json"
        with open(outpath, "w", encoding="utf-8") as fh:
            json.dump(chunk, fh, ensure_ascii=False, indent=2)
        written.append(outpath)
        print(f"  {outpath}  ({len(chunk)} tracks)", file=sys.stderr)
    print(f"# split {len(tracks)} tracks into {len(written)} file(s) in {outdir}",
          file=sys.stderr)

    if args.delete_original:
        path.unlink()
        print(f"# deleted original {path}", file=sys.stderr)
    return 0


_YTDLP_PIN_RE = re.compile(r"(yt-dlp==)(\d+\.\d+\.\d+)")


def _sync_ytdlp_pin(root: Path, new_ver: str, old_ver: str | None) -> list:
    """Update the pinned yt-dlp version across requirements/pyproject/README.

    Returns (path, changed) pairs for files that were touched or are current.
    """
    results = []
    for name in ("requirements.txt", "pyproject.toml"):
        path = root / name
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        updated = _YTDLP_PIN_RE.sub(rf"\g<1>{new_ver}", text)
        if updated != text:
            path.write_text(updated, encoding="utf-8")
        results.append((path, updated != text))
    readme = root / "README.md"
    if readme.exists():
        text = readme.read_text(encoding="utf-8")
        updated = text
        if old_ver:
            updated = updated.replace(f"`{old_ver}`", f"`{new_ver}`")
        if updated != text:
            readme.write_text(updated, encoding="utf-8")
        results.append((readme, updated != text))
    return results


def _cmd_api(args, cfg) -> int:
    """Serve the local HTTP API (the ``api`` command) via uvicorn.

    The pre-loaded ``cfg`` (which honors ``--config PATH``) is passed straight
    into the app factory. With ``--reload`` uvicorn re-imports the app in a
    watcher subprocess, so the factory resolves config from env/config.yaml
    there instead (an app object can't cross the process boundary).

    ``fyp2mp3 web`` is the same server plus an automatic browser tab (see
    ``args.open_browser``); the base install ships without the web dependencies,
    so a missing fastapi/uvicorn produces a copy-pasteable install hint instead
    of a traceback.
    """
    try:
        from .api import run_server
    except ModuleNotFoundError as exc:  # pragma: no cover - env dependent
        print(f"  the local server needs the optional web dependencies "
              f"({exc.name}).", file=sys.stderr)
        print("  install them with:  pip install 'fyp2mp3[api]'  "
              "(or 'fyp2mp3[all]')", file=sys.stderr)
        return 1

    host = getattr(args, "host", "127.0.0.1")
    port = getattr(args, "port", 8791)
    if getattr(args, "open_browser", False):
        import threading
        import webbrowser
        url = f"http://{host}:{port}/"
        print(f"# opening {url} (Ctrl+C stops the server)", file=sys.stderr)
        # Give uvicorn a moment to bind before the tab hits the URL.
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    try:
        run_server(host=host, port=port, reload=args.reload, cfg=cfg)
    except ModuleNotFoundError as exc:  # pragma: no cover - env dependent
        print(f"  could not start the server: missing '{exc.name}'. "
              "install with:  pip install 'fyp2mp3[api]'", file=sys.stderr)
        return 1
    return 0


def _cmd_update(args, *, dry_run: bool = False) -> int:
    """Upgrade yt-dlp and sync the pinned version across the project files."""
    import subprocess

    root = Path(__file__).resolve().parent.parent
    req = root / "requirements.txt"
    old_ver = None
    if req.exists():
        m = _YTDLP_PIN_RE.search(req.read_text(encoding="utf-8"))
        old_ver = m.group(2) if m else None

    if dry_run:
        from yt_dlp.version import __version__ as current
        print(f"  currently installed: yt-dlp {current}", file=sys.stderr)
        print(f"  currently pinned:     yt-dlp {old_ver or '?'}", file=sys.stderr)
        print("# dry-run: run 'fyp2mp3 update' to upgrade and sync", file=sys.stderr)
        return 0

    print("Updating yt-dlp...", file=sys.stderr)
    res = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp"],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        print("pip upgrade failed:", (res.stderr or res.stdout).strip(),
              file=sys.stderr)
        return 1

    from yt_dlp.version import __version__ as new_ver
    print(f"  installed yt-dlp {new_ver}", file=sys.stderr)

    for path, changed in _sync_ytdlp_pin(root, new_ver, old_ver):
        status = "updated" if changed else "up to date"
        print(f"  [{status}] {path.name} -> yt-dlp=={new_ver}", file=sys.stderr)

    print(f"# yt-dlp updated to {new_ver}", file=sys.stderr)
    return 0


def _cmd_expand(args, cfg) -> int:
    progress, close_bar = ui.lazy_progress("expand")
    # Registry exclusion set is computed inside the service layer now.
    result = services_discovery.expand_folder_candidates(
        cfg, args.dir, per_seed=args.per_seed, max_total=args.max,
        progress_cb=progress,
    )
    close_bar()
    tracks = result.candidates
    save_path = _expand_save_path(args.dir, args.save)
    jsonio.write_tracks_json(tracks, save_path)
    print(
        f"# {len(tracks)} fresh candidates written to {save_path}",
        file=sys.stderr,
    )
    if args.json:
        payload = {
            **result.summary(),
            "candidates": [t.to_dict() for t in tracks],
        }
        print_json(payload)
    else:
        print(f"# scanned {result.scanned} mp3s; {result.seeds} seed tracks",
              file=sys.stderr)
        if result.skipped_no_id:
            print(
                f"# skipped (no embedded id): {', '.join(result.skipped_no_id)}",
                file=sys.stderr,
            )
        print(
            f"# {result.already_downloaded} already-downloaded deduped; "
            f"{len(tracks)} new candidates:",
            file=sys.stderr,
        )
        print_track_list(tracks)
    return 0


def _cmd_db_events(args, cfg) -> int:
    """Print append-only track events, optionally incremental (--after)."""
    db.ensure_db(cfg)
    if args.clear:
        res = services_library.clear_events(cfg)
        if args.json:
            print_json(res)
        else:
            print(f"# cleared {res['cleared']} event(s) from the log "
                  f"(id sequence reset)", file=sys.stderr)
        return 0
    events = services_library.list_events(
        cfg, after=args.after or 0, limit=args.limit, track_id=args.track)
    if args.json:
        print_json(events)
    else:
        if not events:
            print("(no events)", file=sys.stderr)
        for e in events:
            print(f"{e['id']:>6}  {e['at']}  {e['event']:<14} {e['track_id']}"
                  f"{'  ' + e['detail'] if e['detail'] else ''}")
    return 0


def _cmd_db_scan(args, cfg) -> int:
    """Scan ``args.dir`` into the permanent registry as 'downloaded'.

    Creates the DB on first use. Every file with a discoverable Youtube id
    (embedded fyp2mp3 tag, else the ``[VIDEO_ID]`` filename suffix) is upserted;
    files with no id are skipped and reported.
    """
    progress, close_bar = ui.lazy_progress("db-scan")
    try:
        res = services_library.scan_library_folder(cfg, args.dir)
    except InvalidInputError as exc:
        close_bar()
        print(f"db-scan: {exc}", file=sys.stderr)
        return 1
    finally:
        close_bar()
    if args.json:
        print_json(res)
    else:
        print(
            f"# {res['scanned']} file(s) scanned; "
            f"{res['inserted']} new track(s) registered, "
            f"{res['updated']} already known, "
            f"{res['skipped_no_id']} skipped (no discoverable id)",
            file=sys.stderr,
        )
    return 0


def _confirm_rewrite(conn, session: dict) -> bool:
    """Ask whether to rewrite a non-empty existing session.

    Non-interactive (LLM/automation) callers never prompt: they must pass
    ``--force`` to rewrite, otherwise ``graph new --session <existing>`` aborts
    so a running agent can't silently clobber a graph. The content check is a
    service call; only the interactive prompt remains CLI-local.
    """
    stats = services_graphs.session_stats_nodes(conn, session["id"])
    print(f"session '{session['name']}' already exists with {stats} node(s); "
          f"rewrite it? [y/N]  (or pass --force to skip this prompt)",
          file=sys.stderr)
    if not sys.stdin.isatty():
        return False
    try:
        line = input("rewrite? [y/N]: ").strip().lower()
    except (EOFError, OSError):
        return False
    return line in ("y", "yes")


def _cmd_graph(args, cfg) -> int:
    """Dispatch a graph action through the shared service layer.

    All orchestration (seeding, expansion, discards, export/import, session
    switching) lives in ``services.graphs``; this function only handles
    argument shaping, interactive confirmation and terminal output.
    """
    db.ensure_db(cfg)
    action = args.action
    sname = args.session

    try:
        if action == "list":
            rows = services_graphs.list_sessions(cfg)
            rows = services_graphs.list_sessions(cfg)
            if args.json:
                print_json(rows)
            else:
                if not rows:
                    print("(no sessions yet)", file=sys.stderr)
                for r in rows:
                    marker = "*" if r.get("active") else " "
                    print(f"{marker} {r['name']}  ({r['nodes']} nodes)")
            return 0

        if action == "use":
            if not sname:
                print("graph use needs --session NAME", file=sys.stderr)
                return 1
            switched = services_graphs.use_session(cfg, sname)
            print(f"# current session is now '{switched['name']}'",
                  file=sys.stderr)
            return 0

        if action == "status":
            stats = services_graphs.stats(cfg, sname)
            if args.json:
                print_json(stats)
            else:
                for k in ("session", "nodes", "edges", "discards", "roots"):
                    print(f"{k}: {stats[k]}")
                print("registry: " + ", ".join(
                    f"{k}={v}" for k, v in stats["registry"].items()))
            return 0

        if action == "clear":
            res = services_graphs.clear_graph(cfg, sname)
            print(f"# cleared workspace '{res['session']}' "
                  f"(permanent registry untouched)", file=sys.stderr)
            return 0

        if action == "new":
            if sname:
                # Explicit session: warn + confirm before rewriting an existing one.
                db.ensure_db(cfg)
                with db.open_db(cfg) as conn:
                    session = graph.ensure_session(conn, sname)
                    has_content = graph.session_has_content(conn, session["id"])
                    if has_content and not args.force \
                            and not _confirm_rewrite(conn, session):
                        print(f"# abort: session '{session['name']}' left "
                              f"unchanged", file=sys.stderr)
                        return 1
            res = services_graphs.new_graph(cfg, args.ids, session=sname,
                                            force=args.force)
            if res["added_seeds"]:
                print(f"# note: {len(res['added_seeds'])} seed(s) not in the "
                      f"registry yet (recorded as previously_seen): "
                      f"{', '.join(res['added_seeds'])}", file=sys.stderr)
            print(f"# workspace '{res['session']}' seeded with "
                  f"{len(res['seeded'])} root(s); {res['roots']} root node(s)",
                  file=sys.stderr)
            return 0

        if action == "delete":
            if not sname:
                print("graph delete needs --session NAME (use 'graph list' to "
                      "see them)", file=sys.stderr)
                return 1
            services_graphs.delete_session(cfg, sname)
            print(f"# deleted session '{sname}' and its graph "
                  f"(permanent registry untouched)", file=sys.stderr)
            return 0

        if action == "discard":
            res = services_graphs.discard_tracks(cfg, args.ids, session=sname)
            removed = res["removed_nodes"]
            recorded = res["recorded_discards"]
            print(f"# discarded {len(removed)} node(s) "
                  f"[{', '.join(removed)}]" if removed else
                  f"# no nodes to remove; {recorded} track(s) recorded as "
                  f"discarded", file=sys.stderr)
            return 0

        if action == "expand":
            if len(args.ids) != 1:
                print("graph expand needs exactly one seed (a node id or "
                      "track id)", file=sys.stderr)
                return 1
            res = services_graphs.expand_node(cfg, args.ids[0],
                                              count=args.count, session=sname)
            s = res["summary"]
            if args.json:
                payload = {"parent": res["parent"], **s,
                           "attached": res["attached"]}
                print_json(payload)
            else:
                print(f"# expanded {res['parent']}: attached {s['attached']} "
                      f"child(ren) ({s['new_nodes']} new, "
                      f"{s['reused_nodes']} reused), "
                      f"{s['blacklisted_swapped']} blacklisted swapped out, "
                      f"{s['discarded_skipped']} discarded skipped",
                      file=sys.stderr)
            return 0

        if action == "show":
            trees = services_graphs.tree(cfg, sname)
            if args.json:
                print_json(trees)
            else:
                if not trees:
                    print("(workspace is empty — seed it with 'graph new' or "
                          "'graph expand')", file=sys.stderr)
                for t in trees:
                    _render_subtree(t, prefix="")
            return 0

        if action == "export":
            if len(args.ids) != 1:
                print("graph export needs one target .json path",
                      file=sys.stderr)
                return 1
            if args.flat:
                # Legacy flat candidate list (one entry per distinct track).
                res = services_graphs.export_graph(cfg, args.ids[0], flat=True,
                                                   state=args.state,
                                                   session=sname)
                if args.json:
                    print_json(services_graphs.graph_flat(
                        cfg, sname, state=args.state))
                else:
                    print(f"# exported {res['tracks']} track(s) (flat, "
                          f"state={args.state}) to {res['path']}",
                          file=sys.stderr)
                return 0
            # Default: the shareable, versioned session document. It is always
            # written to the given path; --json additionally prints it.
            payload = services_graphs.export_session(
                cfg, sname,
                downloaded_only=args.downloaded_only,
                exclude_blacklisted=args.exclude_blacklisted,
                include_discards=args.include_discards)
            res = services_graphs.export_session_file(
                cfg, args.ids[0], sname,
                downloaded_only=args.downloaded_only,
                exclude_blacklisted=args.exclude_blacklisted,
                include_discards=args.include_discards)
            if args.json:
                print_json(payload)
            else:
                print(f"# exported session '{res['session']}' to {res['path']} "
                      f"({res['tracks']} tracks, {res['edges']} links, "
                      f"format v{res['format_version']})", file=sys.stderr)
            return 0

        if action == "import":
            if len(args.ids) != 1:
                print("graph import needs one .json session path",
                      file=sys.stderr)
                return 1
            if sname:
                # Legacy: rebuild THAT session in place from the file.
                stats = services_graphs.import_graph(cfg, args.ids[0],
                                                     session=sname)
                if args.json:
                    print_json(stats)
                else:
                    print(f"# imported session into '{stats.get('session')}': "
                          f"{stats['tracks']} tracks, {stats['roots']} roots, "
                          f"{stats['edges']} edges, "
                          f"{stats['discards']} discards", file=sys.stderr)
                return 0
            # Default: create a NEW session from the shared file.
            res = services_graphs.import_session_file(
                cfg, args.ids[0], name=args.name)
            if args.json:
                print_json(res)
            else:
                stats = res["stats"]
                ren = f" (renamed from {args.name!r} — that name was taken)" \
                    if res.get("renamed") and args.name else ""
                print(f"# created session '{res['session']}'{ren} from "
                      f"{args.ids[0]} (format v{res['format_version']}): "
                      f"{stats['tracks']} tracks, {stats['roots']} roots, "
                      f"{stats['edges']} edges, {stats['discards']} discards",
                      file=sys.stderr)
                for w in res.get("warnings", []):
                    print(f"# note: {w}", file=sys.stderr)
            return 0

    except ConflictError as exc:
        print(f"# conflict: {exc}\n# abort: session left unchanged "
              f"(pass --force to rewrite)", file=sys.stderr)
        return 1
    except NotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except InvalidInputError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    return 0


def _render_subtree(t: dict, prefix: str) -> None:
    """Render one node + its children with simple tree indentation."""
    n = t["node"]
    state = n.get("state") or ""
    label = f"{n.get('title') or n.get('track_id')}"
    artist = n.get("artist")
    if artist:
        label += f" - {artist}"
    print(f"{prefix}{label}  [{n['track_id']}|{state}]")
    for child in t.get("children", []):
        _render_subtree(child, prefix + "   ")


def _cmd_queue(args, cfg) -> int:
    """Dispatch a ``queue`` action through the shared queue service.

    Enqueuing is a DB-only operation (no YouTube requests) — the actual
    downloads are drained by the API server's background worker, so this never
    blocks on the network.
    """
    db.ensure_db(cfg)
    action = args.action

    if action == "enqueue":
        ids = [v for v in (args.ids or []) if v]
        if not ids:
            print("queue enqueue needs at least one track id or URL",
                  file=sys.stderr)
            return 1
        res = services_queue.enqueue(cfg, ids)
        if args.json:
            print_json({
                "added": res["added"],
                "skipped_downloaded": res["skipped_downloaded"],
                "already_queued": res["already_queued"],
                "cleared": res["cleared"],
                "queued_ids": res.get("queued_ids") or [],
            })
        else:
            if res["cleared"]:
                print(f"# cleared {res['cleared']} previous finished "
                      f"item(s) from the queue", file=sys.stderr)
            print(f"  {res['added']} track(s) added to the download queue "
                  f"({res['skipped_downloaded']} already "
                  f"downloaded/blacklisted, {res['already_queued']} already "
                  f"queued)", file=sys.stderr)
        return 0

    if action == "list":
        st = services_queue.queue_status(cfg)
        if args.json:
            print_json(st)
            return 0
        w = st["worker"]
        state = "paused" if w["paused"] else (
            "running" if w["running"] else "idle")
        print(f"# download queue · {st['total']} item(s) · worker: {state} · "
              f"downloaded {st['downloaded']} · remaining "
              f"{st['not_downloaded']}", file=sys.stderr)
        if not st["items"]:
            print("(queue is empty)", file=sys.stderr)
        for it in st["items"]:
            name = (f"{it['artist']} - {it['title']}"
                    if it.get("artist") else (it.get("title") or "")) \
                or it["track_id"]
            print(f"{it['id']:>4}  {it['status']:<12} "
                  f"{it['track_id']:<11}  {name}")
            if it.get("error_message"):
                print(f"       ↳ {it['error_message']}")
        return 0

    if action == "pause":
        st = services_queue.pause(cfg)
        if args.json:
            print_json(st)
        else:
            print("# download queue paused: the current download finishes, "
                  "then no new items are picked up", file=sys.stderr)
        return 0

    if action == "resume":
        st = services_queue.resume(cfg)
        if args.json:
            print_json(st)
        else:
            print("# download queue resumed", file=sys.stderr)
        return 0

    if action == "cancel":
        res = services_queue.cancel_all(cfg)
        if args.json:
            print_json(res)
        else:
            print(f"# cancelled {res['cancelled']} pending download(s), "
                  f"cleaned {res['cleaned']} partial file(s)",
                  file=sys.stderr)
            if res["downloading_left"]:
                print(f"# {res['downloading_left']} in-flight download(s) "
                      f"were left to finish (cannot be force-killed)",
                      file=sys.stderr)
        return 0

    if action == "clear":
        res = services_queue.clear_finished(cfg)
        if args.json:
            print_json(res)
        else:
            print(f"# cleared {res['cleared']} finished row(s) "
                  f"(completed/failed/cancelled) from the queue",
                  file=sys.stderr)
        return 0

    if action == "remove":
        ids = [v for v in (args.ids or []) if v]
        if not ids:
            print("queue remove needs at least one track id", file=sys.stderr)
            return 1

        removed, missing = [], []
        for tid in ids:
            try:
                res = services_queue.remove(cfg, tid)
                removed.append(res["track_id"])
            except NotFoundError as exc:
                missing.append(tid)
        if args.json:
            print_json({"removed": removed, "not_found": missing})
        elif removed:
            print(f"# removed {len(removed)} track(s) from the queue: "
                  f"{', '.join(removed)}", file=sys.stderr)
            if missing:
                print(f"# not in queue (skipped): {', '.join(missing)}",
                      file=sys.stderr)
        else:
            print(f"# no track(s) in the queue to remove: "
                  f"{', '.join(missing)}", file=sys.stderr)
        return 0 if removed else 1

    return 0


def web_main() -> int:
    """Console entry point for ``fyp2mp3-web`` — shorthand for ``fyp2mp3 web``.

    ``fyp2mp3-web --port 9000`` / ``fyp2mp3-web --no-open`` work exactly like
    the subcommand, but the name is discoverable for users who just want the
    GUI without remembering the CLI.
    """
    return main(["web", *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main())
