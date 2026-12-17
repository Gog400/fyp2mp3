"""Core downloader built on the yt-dlp Python API.

Wraps youtube_dl's YoutubeDL with the anti-bot stack from config:
browser cookies, local SOCKS5 proxy, player-client rotation, PoToken,
polite throttling, and retries.
"""
from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass, field
from typing import Callable, Optional

import yt_dlp

from . import ffmpeg, metadata, throttle, ui

logger = logging.getLogger(__name__)

ProgressHook = Callable[[dict], None]


class _YdlLogger:
    """Route yt-dlp's own logging away from stderr.

    Without this, yt-dlp writes ``ERROR: ...`` lines (via ``to_stderr``) that
    interleave with the CLI's progress UI and duplicate the FAILED line. We
    route them through a dedicated logger that has a ``NullHandler`` and does
    not propagate, so nothing reaches stderr — even Python's ``lastResort``
    fallback handler. The error message is still captured in each
    ``DownloadResult.error`` and surfaced by the per-download FAILED line and
    the report.

    (To inspect yt-dlp's raw logs later, attach a handler to the logger named
    ``fyp2mp3.downloader.ytdlp``.)
    """

    def debug(self, msg): _ydl_logger.debug(msg)
    def info(self, msg): _ydl_logger.info(msg)
    def warning(self, msg): _ydl_logger.warning(msg)
    def error(self, msg): _ydl_logger.error(msg)

# Dedicated null logger for yt-dlp's output: swallows everything, never
# propagates, so the terminal stays clean.
_ydl_logger = logging.getLogger(__name__ + ".ytdlp")
_ydl_logger.addHandler(logging.NullHandler())
_ydl_logger.propagate = False
_ydl_logger.setLevel(logging.DEBUG)

# Format fields that yt-dlp compares numerically when sorting formats
# (FormatSorter). YouTube sometimes reports these as strings on one format and
# floats on another for the same video, which makes the sort raise
# "'>' not supported between instances of 'float' and 'str'". We normalize
# them all to a consistent float (or None) before sorting.
_FORMAT_NUMERIC_FIELDS = (
    "tbr", "vbr", "abr", "fps", "asr", "height", "width",
    "audio_channels", "filesize", "filesize_approx",
    # yt-dlp compares these with a float conversion (FormatSorter settings).
    "quality", "language_preference", "source_preference", "preference",
)


def _coerce_format_numerics(fmt: dict) -> None:
    """Normalize numeric format fields to float/None (in place).

    Guarantees FormatSorter never compares a float against a string.
    """
    for field in _FORMAT_NUMERIC_FIELDS:
        if field not in fmt:
            continue
        v = fmt[field]
        if isinstance(v, str):
            try:
                fmt[field] = float(v)
            except ValueError:
                fmt[field] = None
        elif not isinstance(v, (int, float)) or isinstance(v, bool):
            fmt[field] = None


class _SafeSortYoutubeDL(yt_dlp.YoutubeDL):
    """YoutubeDL subclass that guards format sorting against yt-dlp's
    float-vs-str TypeError, and paces EVERY HTTP request through the throttle
    gate.

    YouTube sometimes returns a field (e.g. ``tbr``) as a float on one format
    and a string on another, or uses a custom ``_format_sort_fields`` entry
    whose value is a string. Comparing those makes ``FormatSorter`` raise
    ``'>' not supported between instances of 'float' and 'str'``. We (1)
    normalize known numeric fields, and (2) if sorting still crashes, retry
    with the extractor's custom sort fields dropped so yt-dlp's plain default
    sort is used.

    Anti-burst: every yt-dlp HTTP call — webpage, client config, player JS,
    innertube API POSTs, media streams — funnels through ``YoutubeDL.urlopen``.
    Overriding it gives the throttle gate a single choke point for yt-dlp's
    internal request fan-out, which is the burst that gets an IP flagged. The
    gate config is passed via the ``_fyp2mp3_gate_cfg`` param (arbitrary params
    are preserved in ``ydl.params``); absent it, the hook is a no-op so ad-hoc
    YoutubeDL() uses elsewhere stay ungated by design.
    """

    def __init__(self, params=None, auto_init=True, *, strip_format_sort=False):
        self.strip_format_sort = strip_format_sort
        super().__init__(params, auto_init)

    def urlopen(self, req):
        """Gate every HTTP request to a YouTube host before it leaves."""
        gate_cfg = self.params.get("_fyp2mp3_gate_cfg")
        if gate_cfg:
            url = req.url if hasattr(req, "url") else str(req)
            throttle.guard_url_request(gate_cfg, url)
        return super().urlopen(req)

    def sort_formats(self, info_dict):
        formats = self._get_formats(info_dict)
        for fmt in formats:
            _coerce_format_numerics(fmt)
        if self.strip_format_sort:
            info_dict["_format_sort_fields"] = []
        try:
            return super().sort_formats(info_dict)
        except TypeError:
            # Fall back to the plain default sort (no custom fields/limits).
            info_dict["_format_sort_fields"] = []
            try:
                return super().sort_formats(info_dict)
            except TypeError:
                # Last resort: keep the extractor's order rather than crash on
                # a format field we can't safely compare.
                return None


def _backoff_sleeps(cfg: dict) -> dict:
    """yt-dlp ``retry_sleep_functions``: exponential backoff between retries.

    Each retry sleeps ``base * 2**n`` seconds (capped). Backing off slowly
    (rather than hammering instantly) is far less likely to trip YouTube's bot
    rate-limit wall, which is the usual source of the HTTP 403s.

    yt-dlp reads these under the keys ``http`` / ``fragment`` / ``file_access``
    / ``extractor`` and calls each function with the keyword argument ``n``
    (the attempt count), so each takes ``n``.
    """
    base = float(cfg.get("retry_backoff_base", 3.0))
    cap = float(cfg.get("retry_backoff_max", 30.0))

    def _http(n: int) -> float:
        return min(base * (2 ** max(int(n) - 1, 0)), cap)

    def _fragment(n: int) -> float:
        # Fragments should recover fast; don't back off as hard.
        return min(2.0 * (2 ** max(int(n) - 1, 0)), 15.0)

    def _gentle(n: int) -> float:
        # Extractors / file access: small, short backoff.
        return min(1.0 * (2 ** max(int(n) - 1, 0)), 5.0)

    return {
        "http": _http,
        "fragment": _fragment,
        "file_access": _gentle,
        "extractor": _gentle,
    }


# Errors that mean "try a different player client" (bot wall / rate limit).
_BOT_ERROR_PATTERNS = (
    "403", "forbidden", "429", "too many requests",
    "confirm you are not a bot", "confirm not a bot",
    "sign in to confirm", "unable to download video data",
    "playback on other applications has been blocked",
)
# Transient, retryable extraction failures — the video is fine but YouTube asked
# for a fresh page/session (soft block under request volume). Retry same client
# with a short backoff rather than failing immediately.
_TRANSIENT_PATTERNS = (
    "the page needs to be reloaded",
    "page needs to be reloaded",
    # Transient network-level refusals worth one retry.
    "connection reset by peer",
    "errno 104",
    "unable to download api page",
)
# Alternative player clients to fall back to when the configured client(s) fail
# *format selection* ("Requested format is not available"). Different YouTube
# clients expose different format lists; some videos (slowed remixes, auto-
# generated/Music tracks) return formats the pinned client can't select, but a
# full-compat client can. These are yt-dlp's known format-complete clients.
# Deliberately NOT 'web' first (it's a common bot-wall trigger).
# Fallback platform(s) for format-selection recovery. Config-driven via
# ``fallback_platform`` (see config.py): a SINGLE platform (e.g. ["web_embedded"])
# gives one low-request fallback; a LIST gives a bounded round-trip through them
# in order. Default is one `web_embedded` (a stable full-compat client) — the
# safe default that avoids a multi-extraction request burst.
_FALLBACK_DEFAULT = "web_embedded"
# Permissive format selector used with the fallback.
_FALLBACK_FORMAT = "bestaudio/best"


def _fallback_platforms(cfg: dict) -> list:
    """Resolve the fallback platform list from config (normalized, deduped)."""
    fp = cfg.get("fallback_platform")
    if isinstance(fp, str):
        fp = [c.strip() for c in fp.split(",") if c.strip()]
    fp = [c for c in (fp or []) if c]
    if not fp:
        fp = [_FALLBACK_DEFAULT]
    # Preserve order, drop duplicates.
    out: list[str] = []
    for c in fp:
        if _client_key(c) not in [_client_key(x) for x in out]:
            out.append(c)
    return out
# Format-selection failures: the *video exists* but yt-dlp couldn't match the
# requested format selector against the formats the current player client
# returned. Not a permanent skip — retryable with a permissive format string
# and/or a different player client.
_FORMAT_UNAVAILABLE_PATTERNS = (
    "requested format is not available",
    "format is not available",
    "no video formats found",
    "no video formats",
    "this format is not available",
)
# Errors that mean "this video is simply gone" — a permanent skip, not a retry.
# NOTE: deliberately does NOT contain a bare "not available", which would also
# match the format-selection message "Requested format is not available" (the
# video exists but format selection failed — a transient, retryable condition).
_UNAVAILABLE_PATTERNS = (
    "video unavailable", "is unavailable", "this video is unavailable",
    "private video", "is private", "this video is private",
    "removed", "deleted", "has been removed", "was removed",
    "no longer available", "video is not available", "the video has been taken",
)


def _is_bot_error(err: str) -> bool:
    e = (err or "").lower()
    return any(p in e for p in _BOT_ERROR_PATTERNS)


def _is_transient(err: str) -> bool:
    """True for soft/session-level errors worth retrying (reload demanded, etc.)."""
    e = (err or "").lower()
    return any(p in e for p in _TRANSIENT_PATTERNS)


def _is_unavailable(err: str) -> bool:
    e = (err or "").lower()
    # A format-selection failure is NOT "video gone": the video exists but
    # yt-dlp couldn't match a format string. Never classify it as a permanent
    # skip just because the word "not available" appears.
    if _is_format_unavailable(err):
        return False
    return any(p in e for p in _UNAVAILABLE_PATTERNS)


def _is_format_unavailable(err: str) -> bool:
    """True when yt-dlp couldn't match a *format* (video exists, selection failed)."""
    e = (err or "").lower()
    return any(p in e for p in _FORMAT_UNAVAILABLE_PATTERNS)


def _is_format_type_error(err: str) -> bool:
    """True when yt-dlp's FormatSorter crashed on a mixed float/str field."""
    return err is not None and "not supported between instances of" in err \
        and "float" in err and "str" in err


@dataclass
class DownloadResult:
    url: str
    okay: bool
    info: Optional[dict] = None
    error: Optional[str] = None
    files: list = field(default_factory=list)
    # True when the video is unavailable (deleted/private/region-blocked) — a
    # permanent condition, distinct from a transient failure. Skipped items are
    # never auto-retried and are reported as "skipped" rather than "failed".
    skipped: bool = False
    # Optional human note surfaced to the user (e.g. "via fallback platform X").
    note: str = ""


def build_ydl_opts(cfg: dict, *, for_audio: bool = True, progress_hook=None,
                   player_client: str | None = None) -> dict:
    """Translate our config into yt-dlp options.

    ``sleep_interval_requests`` is deliberately NOT set: yt-dlp applies it as a
    blind ``time.sleep`` before each internal request with no knowledge of when
    the last request actually happened, so it under-waits after a slow request
    and over-waits after a fast one. Instead, ``_SafeSortYoutubeDL.urlopen``
    routes every internal request through the atomic throttle gate, which
    enforces the real ``delay_between_requests`` spacing against one shared
    clock (both inside a single extraction and between tracks).
    """
    opts: dict = {
        "quiet": True,
        "no_warnings": not cfg.get("verbose", False),
        "noprogress": True,  # we render our own bar via progress_hooks
        "logger": _YdlLogger(),  # keep yt-dlp errors out of the terminal UI
        "continuedl": True,
        "noplaylist": True,  # download single video unless called via finder list
        "nocheckcertificate": False,
        "retries": int(cfg.get("retries", 10)),
        "fragment_retries": int(cfg.get("fragment_retries", 10)),
        "retry_sleep_functions": _backoff_sleeps(cfg),
        # The atomic throttle gate rides along inside the params so the urlopen
        # hook can pace every internal HTTP request against the shared clock.
        "_fyp2mp3_gate_cfg": cfg,
        "format": cfg.get("format", "bestaudio/best"),
        # Keep the video id in the filename ("Title [VIDEOID].ext") like stock
        # yt-dlp: it stays recoverable for `retag` even before metadata is read.
        "outtmpl": cfg.get("outtmpl", "%(title)s [%(id)s].%(ext)s"),
        "restrictfilenames": cfg.get("restrict_filenames", True),
        "paths": {"home": cfg.get("output_dir", "./downloads")},
    }

    # --- anti-bot: fetch external JS challenge-solver (n/JS challenges) -----
    rc = cfg.get("remote_components")
    if rc:
        opts["remote_components"] = set(rc)

    # --- anti-bot: browser cookies ----------------------------------------
    if cfg.get("cookies_from_browser"):
        opts["cookiesfrombrowser"] = _parse_cookies_from_browser(
            cfg["cookies_from_browser"]
        )
    elif cfg.get("cookies_file"):
        opts["cookiefile"] = cfg["cookies_file"]

    # --- anti-bot: proxy ---------------------------------------------------
    if cfg.get("proxy"):
        opts["proxy"] = cfg["proxy"]

    # --- anti-bot: player client rotation + PoToken ------------------------
    extractor_args = {}
    clients = [player_client] if player_client else (cfg.get("player_clients") or [])
    if clients:
        # yt-dlp accepts a comma-separated string here. Order = priority.
        extractor_args["youtube"] = {
            "player_client": [",".join(clients)],
        }
    if cfg.get("po_token"):
        extractor_args.setdefault("youtube", {})["po_token"] = cfg["po_token"]
    if extractor_args:
        opts["extractor_args"] = extractor_args

    # --- polite throttling ----------------------------------------------------
    # Spacing between requests to YouTube is enforced *globally* by the atomic
    # gate in throttle.py: at every explicit call site (extraction start,
    # thumbnail fetches) AND at every HTTP request through the urlopen hook
    # above. There is exactly ONE throttle clock for the whole process.
    if cfg.get("limit_rate"):
        # Pass the rate cap to yt-dlp as a *number of bytes*, not a string.
        # yt-dlp's slow_down() does `speed > ratelimit` directly; a string like
        # "1M" would crash with "'>' not supported between 'float' and 'str'".
        from yt_dlp.utils import parse_bytes
        parsed = parse_bytes(str(cfg["limit_rate"]))
        if parsed:
            opts["ratelimit"] = parsed

    # --- user agent / headers ----------------------------------------------
    headers = {}
    if cfg.get("user_agent"):
        headers["User-Agent"] = cfg["user_agent"]
    if headers:
        opts["http_headers"] = headers

    if progress_hook:
        opts["progress_hooks"] = [progress_hook]

    # --- audio extraction ----------------------------------------------------
    if for_audio:
        # ffmpeg is mandatory for extraction/embedding. Point yt-dlp at a binary
        # explicitly so a fresh Windows/macOS box works after
        # `pip install fyp2mp3[ffmpeg]` even when ffmpeg is not on PATH.
        ff = ffmpeg.ffmpeg_location()
        if ff:
            opts["ffmpeg_location"] = ff
        postprocessors = []
        # Extract audio to mp3 (-x --audio-format mp3)
        postprocessors.append(
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": cfg.get("audio_format", "mp3"),
                "preferredquality": str(cfg.get("audio_quality", "192")),
            }
        )
        if cfg.get("embed_metadata"):
            postprocessors.append(
                {"key": "FFmpegMetadata", "add_metadata": True}
            )
        if cfg.get("write_thumbnail"):
            opts["writethumbnail"] = True
            postprocessors.append(
                {"key": "EmbedThumbnail", "already_have_thumbnail": False}
            )
        opts["postprocessors"] = postprocessors

    return opts


def _parse_cookies_from_browser(spec: str) -> tuple:
    """'chromium:~/snap/chromium/common/chromium/Default' -> yt-dlp tuple.

    Newer yt-dlp (>=2026.11) expects a tuple:
        (browser_name, profile_path, keyring=None, container=None)
    """
    browser, sep, profile = spec.partition(":")
    if not sep:
        raise ValueError(
            "cookies_from_browser must look like 'chromium:/path/to/profile'"
        )
    return (browser.strip().lower(), profile.strip())


def download_url(url: str, cfg: dict, progress_hook=None, meta: dict | None = None) -> DownloadResult:
    """Download one URL to MP3 and embed metadata. Returns a DownloadResult.

    ``meta`` is an optional dict (e.g. a finder Track) used to enrich the
    embedded tags (title/artist/source), overriding yt-dlp-derived values.

    Failure handling, to reduce the bot-wall 403s:
      * retries use exponential backoff (see ``build_ydl_opts``);
      * if a player client hits a bot/rate-limit error, the same video is
        retried with the next *configured* client (``tv``, ``ios``, ...);
      * a format-selection failure triggers the configured ``fallback_platform``
        list (default: one ``web_embedded``) with a lenient format string;
      * if the video is genuinely unavailable (deleted/private/region-blocked)
        it's returned as ``skipped=True`` so the caller reports it as a clean
        skip instead of a failure and never auto-retries it.

    Guardrail: only a single-video reference is accepted. A playlist/collection
    input (e.g. a bare 13-char ``PL...`` id, or a URL whose video id is longer
    than 11 chars) is refused *before* yt-dlp is called, so a request can never
    silently expand into downloading a whole playlist. The refusal is
    ``skipped=True`` — the batch loop skips this track and continues with the
    rest.
    """
    from .finder import is_video_reference

    if not is_video_reference(url):
        return DownloadResult(
            url=url, okay=False, skipped=True,
            error="not a single video (playlist/collection); refusing to "
                  "expand a playlist",
        )
    configured = [c for c in (cfg.get("player_clients") or []) if c]
    # When the user pins specific clients, use exactly those (no fallback to
    # the default `web` client, which is a common source of flagging). Only
    # when no client is configured do we fall back to yt-dlp's default.
    clients = configured if configured else [None]
    last: DownloadResult | None = None
    for client in clients:
        opts = build_ydl_opts(cfg, for_audio=True, progress_hook=progress_hook,
                              player_client=client)
        res = _do_download(url, opts, cfg, meta)
        # Soft/session-level transient ("page needs to be reloaded", conn reset):
        # retry the SAME client a couple of times with a short backoff instead of
        # failing instantly under sustained request volume.
        if not res.okay and _is_transient(res.error):
            for attempt in range(1, 3):
                _sleep_backoff(cfg, attempt)
                logger.debug("transient %s for %s; retry %d", res.error, url, attempt)
                res = _do_download(url, opts, cfg, meta)
                if res.okay:
                    return res
        if res.okay:
            return res
        # Permanent condition -> clean skip; don't waste other clients.
        if _is_unavailable(res.error):
            res.skipped = True
            return res
        last = res
        # Format-selection failure (video exists): try ONE bounded fallback —
        # the lenient format on `web_embedded`. We deliberately do NOT rotate
        # through many clients: every extra client is another full extraction
        # round-trip against YouTube, which is the burst that trips the bot wall.
        # One `web_embedded` retry (a stable full-compat client) covers most
        # cases without multiplying requests.
        if _is_format_unavailable(res.error):
            logger.debug("format selection failed for %s (client=%s); "
                         "one web_embedded fallback", url, client)
            recovered = _try_format_recovery(
                url, cfg, meta, progress_hook, client=client)
            if recovered is not None:
                return recovered
            # fall through to next configured client (still bounded: only the
            # configured clients, no invented round-trip)
            continue
        # Non-bot failure (e.g. transient format issue): don't burn more clients.
        if not _is_bot_error(res.error):
            return res
    return last


def _try_format_recovery(url, cfg, meta, progress_hook, *, client) -> DownloadResult | None:
    """Recover a format-selection failure by trying the configured fallback
    platform(s) with the permissive format string ("bestaudio/best").

    Behavioral contract (mirrors the user-facing ``fallback_platform`` config):
      * a SINGLE fallback platform (default ``["web_embedded"]``) -> exactly ONE
        extra attempt (bounded, low request volume);
      * a LIST of fallback platforms -> a bounded round-trip through them in
        order until one succeeds (more chances, but each is another YouTube
        extraction request).

    On success via a fallback platform that differs from ``client``, sets
    ``result.note`` so the UI can show the user a disclaimer (e.g.
    "downloaded via fallback platform 'tv'"). Returns the last DownloadResult,
    or None if nothing could run (caller carries on with the next configured
    client).
    """
    loose_cfg = dict(cfg)
    loose_cfg["format"] = _FALLBACK_FORMAT
    last: DownloadResult | None = None
    tried_primary = _client_key(client)

    # The fallback platforms. Skip the platform we just used as ``client`` (no
    # point re-running the same one we already know fails format selection).
    candidates = [p for p in _fallback_platforms(cfg)
                  if _client_key(p) != tried_primary]

    for alt in candidates:
        opts = build_ydl_opts(loose_cfg, for_audio=True, progress_hook=progress_hook,
                              player_client=alt)
        res = _do_download(url, opts, cfg, meta)
        if res.okay:
            res.note = (f"downloaded via fallback platform "
                        f"'{alt}' (primary '{client}' had no compatible format)")
            return res
        if _is_unavailable(res.error):
            res.skipped = True
            return res
        last = res
        # Non-bot, non-format failure: surface directly (not retryable).
        if not _is_bot_error(res.error) and not _is_format_unavailable(res.error):
            return res

    return last


def _client_key(client) -> str | None:
    return client.lower() if client else None


def _sleep_backoff(cfg: dict, attempt: int) -> None:
    """Short polite sleep before a transient retry (attempt is 1-based).

    Uses the same backoff knobs as yt-dlp retries so pacing stays consistent,
    but modest: base ~ backoff_base, capped small so a burst of transient
    reload-demands doesn't stall the batch for minutes.
    """
    base = float(cfg.get("retry_backoff_base", 3.0) or 3.0)
    delay = min(base * (2 ** (attempt - 1)), 8.0)
    import time
    time.sleep(delay)


def _do_download(url: str, opts: dict, cfg: dict,
                 meta: dict | None = None) -> DownloadResult:
    """Run one yt-dlp download pass with ``opts``; embed metadata on success.

    If yt-dlp's format sorting crashes on mixed float/str fields (the
    "'>' not supported between instances of 'float' and 'str'" TypeError), we
    re-run once forcing the plain default format sort, which avoids the
    offending field comparison.
    """
    res = _extract_and_embed(url, opts, cfg, meta, strip_format_sort=False)

    if (not res.okay and res.error
            and "not supported between instances of" in res.error):
        logger.debug("format sort crash; retrying with default sort: %s", res.error)
        res = _extract_and_embed(url, opts, cfg, meta, strip_format_sort=True)
    return res


def _extract_and_embed(url: str, opts: dict, cfg: dict, meta: dict | None,
                       *, strip_format_sort: bool) -> DownloadResult:
    """Run one extraction/download pass and embed metadata on success.

    No explicit gate call here: every HTTP request yt-dlp makes is paced by the
    ``_SafeSortYoutubeDL.urlopen`` hook (see ``build_ydl_opts``), which carries
    this ``cfg`` as its gate config. Gating the extraction start as well would
    double-count its first request in the stats.
    """
    try:
        with _SafeSortYoutubeDL(opts, strip_format_sort=strip_format_sort) as ydl:
            info = ydl.extract_info(url, download=True)
        if info is None:
            info = {}
        if info.get("entries"):
            # Safety net: a single-video request should never produce a
            # playlist (non-video inputs are rejected up front, and noplaylist
            # is set). If one slips through, refuse to expand it into multiple
            # downloads rather than silently grabbing every item.
            n = len([e for e in info["entries"] if e])
            logger.warning("download %s resolved to a %d-item playlist; "
                           "refusing to expand a playlist into multiple "
                           "downloads", url, n)
            return DownloadResult(
                url=url, okay=False, skipped=True,
                error=f"resolved to a {n}-item playlist; refusing to expand",
                info=info,
            )
        fp = _final_filepath(info)
        _embed_if_enabled(cfg, info, fp, url, meta)
        return DownloadResult(url=url, okay=True, info=info, files=[fp])
    except Exception as exc:  # yt-dlp raises a broad set; surface the message
        logger.debug("download failed", exc_info=True)
        err = str(exc)
        # For the mixed float/str format-sort crash, surface the crash site so
        # it can be diagnosed precisely.
        if _is_format_type_error(err):
            import traceback as _tb
            frames = [ln for ln in _tb.format_exc().splitlines() if ln.lstrip().startswith("File ")]
            if frames:
                err = f"{err}  (at {frames[-1].strip()})"
        return DownloadResult(url=url, okay=False, error=err)


def check_ytdlp_health() -> dict:
    """Verify the in-process yt-dlp can actually solve YouTube's JS challenges.

    The launcher must run the venv's yt-dlp (>= 2026.12.06 with the EJS 0.9
    challenge solver). An older yt-dlp silently degrades to soft UNPLAYABLE
    errors ("The page needs to be reloaded") that look exactly like a bot
    flag. This check turns that silent mismatch into a loud startup error
    with a fix, instead of a batch of mysterious failures.

    The yt-dlp version is the FATAL gate (a stale yt-dlp fails every
    extraction no matter what). A missing JS runtime is only a WARNING
    (``ok=True, warning=...``): yt-dlp may still extract without it (and the
    user may fix it mid-session), so it must not hard-block the whole CLI —
    hard-blocking here once broke every test invocation from GUI terminals
    that don't inherit ``~/.deno/bin`` on PATH.

    Returns ``{ok, problem, fix, warning, version, deno_ok}``.
    """
    import shutil
    import yt_dlp
    ver = yt_dlp.version.__version__
    min_ver = "2026.12.06"

    # Version gate. Compare the dotted parts numerically (no third-party
    # dependency needed for three numeric components).
    too_old = tuple(map(int, ver.split(".")[:3])) < tuple(
        map(int, min_ver.split(".")[:3]))

    # JS challenge machinery gate: a YoutubeIE must be able to initialize its
    # challenge director. A missing RUNTIME is a warning, not fatal.
    deno_ok = False
    try:
        from yt_dlp.extractor.youtube.jsc._director import initialize_jsc_director
        from yt_dlp.extractor.youtube._video import YoutubeIE
        ydl = yt_dlp.YoutubeDL({"quiet": True})
        ie = YoutubeIE.__new__(YoutubeIE)
        ie.set_downloader(ydl)
        director = initialize_jsc_director(ie)
        deno_ok = any(p.is_available() for p in director.providers.values())
    except Exception as exc:  # broken machinery is always fatal
        return {
            "ok": False, "version": ver, "deno_ok": False, "warning": "",
            "problem": f"yt-dlp JS challenge machinery is broken: {exc}",
            "fix": ("reinstall the dependencies: `python scripts/install.py "
                    "--recreate` (or `pip install -e \".[all]\"`)"),
        }

    warning = ""
    if not deno_ok:
        hint = _find_js_runtime_hint()
        warning = ("no JS runtime (deno/node/bun) on PATH for yt-dlp's "
                   "challenge solver; some videos may fail with soft errors"
                   + (f" (found: {hint})" if hint else
                      " - install deno (https://github.com/denoland/deno)"))
    if not ffmpeg.find_ffmpeg():
        ff_hint = ("ffmpeg was not found - MP3 extraction + tag/cover "
                   "embedding need it. " + ffmpeg.ffmpeg_missing_help())
        warning = f"{warning}; {ff_hint}" if warning else ff_hint
    if too_old:
        return {
            "ok": False, "version": ver, "deno_ok": deno_ok,
            "warning": warning,
            "problem": (f"yt-dlp {ver} predates the {min_ver} "
                        f"challenge-solver fix (yt-dlp #16212)"),
            "fix": ("upgrade with `fyp2mp3 update` (or `pip install -U yt-dlp`) "
                    "and make sure you run the app's own environment, not a "
                    "system Python with an old yt-dlp"),
        }
    return {"ok": True, "version": ver, "deno_ok": deno_ok,
            "warning": warning, "problem": "", "fix": ""}


def _find_js_runtime_hint() -> str:
    """Best-effort locate a JS runtime binary even if it's not on PATH.

    GUI-launched terminals often miss ``~/.deno/bin``; check the well-known
    install locations so the warning can point at what actually exists.
    Returns a human hint string, or "" when nothing plausible was found.
    """
    import shutil
    home = os.path.expanduser("~")
    local = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or ""
    candidates = [
        ("deno", f"{home}/.deno/bin/deno"),
        ("deno", f"{local}/Programs/deno/deno.exe"),
        ("deno", f"{local}/Microsoft/WindowsApps/deno.exe"),
        ("deno", "/usr/local/bin/deno"),
        ("node", "/usr/bin/node"),
        ("bun", f"{home}/.bun/bin/bun"),
    ]
    found = []
    for name, path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK) or shutil.which(name):
            found.append(f"{name} at {path}" if os.path.isfile(path)
                         else f"{name} on PATH")
    return "; ".join(found)


def debug_formats(url: str, cfg: dict) -> dict:
    """Extract format info for ``url`` using the tool's exact yt-dlp path.

    Mirrors ``download_url``'s options (same client, format selector, cookies,
    proxy, remote_components) but does NOT download or retrieve a format — it
    just reports what formats yt-dlp *sees* through the tool's own wrapper, plus
    any solver/log warnings yt-dlp raised. Used by the ``debug-formats`` CLI
    command to diagnose "Requested format is not available" without guessing.
    """
    from yt_dlp.utils import DownloadError

    # Capture yt-dlp's own warnings/log output (solver, signature, etc.). These
    # are normally suppressed by _YdlLogger, but for debugging we need them.
    captured = _capture_ydl_log()

    reported = {"url": url, "ok": False}
    try:
        opts = build_ydl_opts(cfg, for_audio=True)
        opts["skip_download"] = True
        with _SafeSortYoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except DownloadError as exc:
        reported["error"] = str(exc)
        reported["ok"] = False
        if getattr(exc, "exc_info", None) and exc.exc_info:
            reported["detail"] = str(exc.exc_info[1])
        reported["log"] = captured()
        return reported
    except Exception as exc:
        reported["error"] = str(exc)
        reported["log"] = captured()
        return reported

    reported["ok"] = True
    fmt_list = info.get("formats") or []
    reported["format_count"] = len(fmt_list)
    reported["requested_id"] = info.get("format_id")
    reported["formats"] = [
        {
            "format_id": f.get("format_id"),
            "ext": f.get("ext"),
            "vcodec": f.get("vcodec"),
            "acodec": f.get("acodec"),
            "protocol": f.get("protocol"),
            "resolution": f.get("resolution"),
        }
        for f in info.get("requested_downloads") or fmt_list
    ]
    reported["log"] = captured()
    return reported


def _capture_ydl_log() -> callable:
    """Temporarily tee yt-dlp log records into a buffer, returning a reader fn.

    Attaches a ``logging.Handler`` to the yt-dlp logger used by ``_YdlLogger``
    so warnings (challenge solver, signature, etc.) that are normally swallowed
    are available to ``debug_formats``. Returns a zero-arg callable that returns
    the captured message list. The handler is removed once the reader is called.
    """
    import io

    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    _ydl_logger.addHandler(h)
    _ydl_logger.setLevel(logging.DEBUG)

    def read() -> list:
        _ydl_logger.removeHandler(h)
        lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
        return lines

    return read


def make_progress_hook(bar_width: int = 32, out=None) -> ProgressHook:
    """Return a progress hook that renders a live bar to ``out`` (default stderr).

    The hook is stateless per-call but writes in place with carriage returns.
    Built on the shared atomic ``ui.Progress`` so every counting call renders
    identically.
    """
    out = out or sys.stderr
    bar = ui.Progress(100, label="", bar_width=bar_width, out=out)

    def hook(d: dict) -> None:
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            pct = (done / total * 100.0) if total else 0.0
            speed = d.get("speed")
            speed_s = f"{speed / 1_000_000:.1f} MiB/s" if speed else ""
            bar.update_pct(pct, speed_s)
        elif status == "finished":
            bar.close()

    return hook


def embed_artwork_cover(cfg: dict, filepath: str, video_id: str) -> bool:
    """Fetch + normalize + embed the video thumbnail as front-cover art.

    The single atomic cover-art path shared by downloads and retag, so the
    fetch -> re-encode -> embed chain lives in exactly one place (instead of
    two bespoke copies). Returns True only if a cover was actually written and
    verified; failures are logged as warnings. Respects ``embed_artwork``.
    """
    if not cfg.get("embed_artwork", True):
        return False
    if not video_id:
        return False
    data = fetch_artwork(cfg, video_id)
    if not data:
        logger.warning("no cover art fetched for video %s; file left without "
                       "artwork (proxied thumbnail fetch failed)", video_id)
        return False
    # Normalize to a square baseline JPEG (Rhythmbox's GStreamer path drops the
    # raw 16:9 full-range thumbnails that VLC/Explorer accept).
    data = _normalize_artwork(data)
    if not data:
        logger.warning("could not normalize cover art for video %s; file "
                       "left without artwork", video_id)
        return False
    ok = metadata.embed_artwork(filepath, data, _guess_image_mime(data))
    if not ok:
        logger.warning("failed to embed cover art into %s", filepath)
    return ok


def fetch_artwork(cfg: dict, video_id: str) -> bytes | None:
    """Download a YouTube thumbnail for ``video_id`` (best available size).

    Routes through the configured proxy (handles SOCKS5 via PySocks, HTTP(S)
    via urlopen's ProxyHandler). Each size attempt is a request to a YouTube
    host, so every attempt first passes the atomic throttle gate. Returns raw
    image bytes or None. Failures are logged (not silent) so callers can
    surface "cover art missing".

    Scheduler safety net: artwork fetches are pure background traffic, so the
    whole size-ladder runs in one ``BACKGROUND_FETCH`` slot. Service-layer
    callers (``services.library.thumbnail_image``) already hold a slot, making
    this a re-entrant no-op; direct callers (the download pipeline's artwork
    embed runs inside the download's slot; CLI ``retag``) are still covered.
    """
    import socket
    import urllib.request

    from . import scheduler as _scheduler

    proxy = cfg.get("proxy")
    sizes = ["maxresdefault.jpg", "hqdefault.jpg", "mqdefault.jpg", "default.jpg"]
    errors: list[str] = []
    with _scheduler.slot(_scheduler.Priority.BACKGROUND_FETCH,
                         f"artwork {video_id}"):
        for size in sizes:
            url = f"https://i.ytimg.com/vi/{video_id}/{size}"
            swapped_socket = None
            try:
                if proxy and proxy.startswith("socks"):
                    try:
                        import socks
                    except ImportError:
                        logger.warning("PySocks not installed; cannot fetch "
                                       "cover art through SOCKS proxy %r",
                                       proxy)
                        return None
                    _, _, rest = proxy.partition("://")
                    host, _, port = rest.rpartition(":")
                    orig = socket.socket
                    socks.set_default_proxy(socks.SOCKS5, host, int(port))
                    socket.socket = socks.socksocket
                    swapped_socket = orig
                    opener = urllib.request.build_opener()
                elif proxy:
                    opener = urllib.request.build_opener(
                        urllib.request.ProxyHandler(
                            {"http": proxy, "https": proxy})
                    )
                else:
                    opener = urllib.request.build_opener()
                # One gate pass per size attempt: this loop can hit i.ytimg.com
                # up to four times per video, each a real YouTube request.
                throttle.guard_youtube_request(cfg)
                try:
                    with opener.open(url, timeout=20) as resp:
                        data = resp.read()
                finally:
                    if swapped_socket is not None:
                        socket.socket = swapped_socket
                if data and len(data) > 2048:
                    return data
                errors.append(f"{size}: {len(data) if data else 0} bytes")
            except Exception as exc:
                errors.append(f"{size}: {exc}")
                continue  # try next, smaller size
    logger.warning("could not fetch cover art for video %s: %s",
                   video_id, "; ".join(errors))
    return None


def _guess_image_mime(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"\x89PNG":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:3] == b"GIF":
        return "image/gif"
    return "image/jpeg"


def _trim_black_bars(img, band: int = 8, tol: int = 45) -> "Image.Image":
    """Trim uniform black (letterbox/pillarbox) borders out of an image.

    Many YouTube thumbnails of mixes/wide sets are a 16:9 frame that *contains*
    black bars at the top/bottom (super-wide content) or left/right (4:3). A
    naive square crop keeps them. Here we scan inward from each edge and crop
    away a run of near-black rows/columns so the remaining content fills the
    square (and the black bars are removed, not just resized).

    A border row/column is classified by its **maximum** pixel: a real letterbox
    bar has essentially no bright pixels at all (max well below ``tol``), while
    even a dark content region retains some highlight — so this does not mistake
    dark imagery for bars. At least one full ``band`` of consecutive bar rows is
    required, and we never trim below ~30% of a dimension (safety floor).
    """
    w, h = img.size
    lum = img.convert("L")
    p = lum.load()
    step = 2

    def row_bright(y):
        m = -1
        for x in range(0, w, step):
            v = p[x, y]
            if v > m:
                m = v
        return m

    def col_bright(x):
        m = -1
        for y in range(0, h, step):
            v = p[x, y]
            if v > m:
                m = v
        return m

    top = 0
    while top + band <= h and all(row_bright(y) < tol for y in range(top, top + band)):
        top += band
    bottom = h
    while bottom - band >= top and all(row_bright(y) < tol for y in range(bottom - band, bottom)):
        bottom -= band
    left = 0
    while left + band <= w and all(col_bright(x) < tol for x in range(left, left + band)):
        left += band
    right = w
    while right - band >= left and all(col_bright(x) < tol for x in range(right - band, right)):
        right -= band

    # Safety floor: never trim away more than ~70% of a dimension (a fully dark
    # thumbnail is dark art, not trimmable bars).
    if right - left < w * 3 // 10 or bottom - top < h * 3 // 10:
        return img
    if top == 0 and bottom == h and left == 0 and right == w:
        return img
    return img.crop((left, top, right, bottom))


def _normalize_artwork(data: bytes, size: int = 1000) -> bytes | None:
    """Normalize fetched art into a square, bar-free, compatible JPEG.

    YouTube thumbnails are 16:9 and often carry baked-in black bars (letterboxed
    widescreen content). We trim those bars, then center-crop/scale to a 1:1
    ``size`` square so the result is never letterboxed or stretched. Implemented
    in Pillow (deterministic, no external binary). Returns the JPEG bytes, or
    ``None`` only when the input cannot be decoded at all.
    """
    try:
        import io
        from PIL import Image, ImageOps

        img = Image.open(io.BytesIO(data)).convert("RGB")
        img = _trim_black_bars(img)
        img = ImageOps.fit(img, (size, size), Image.LANCZOS)  # center-crop -> square
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=88)
        return out.getvalue()
    except Exception:
        return None


def _embed_if_enabled(cfg: dict, info: dict, filepath: str, requested_url: str,
                      provided: dict | None) -> None:
    """Compose + embed metadata after a successful download, if enabled."""
    if not cfg.get("embed_metadata", True):
        return
    if not filepath:
        return
    meta = _compose_meta(info, requested_url, provided or {})
    metadata.embed(filepath, meta)
    # Cover art from the video thumbnail (best-effort, proxied). Write a
    # front-cover APIC frame, normalized to a square baseline JPEG.
    vid = meta.get("id")
    if vid:
        embed_artwork_cover(cfg, filepath, vid)


def _compose_meta(info: dict, requested_url: str, provided: dict) -> dict:
    """Merge yt-dlp-derived fields with any provided finder metadata."""
    provided = provided or {}
    meta = {
        "id": str(info.get("id") or provided.get("id") or ""),
        "url": info.get("webpage_url") or provided.get("url") or requested_url,
        "title": str(info.get("title") or provided.get("title") or ""),
        "artist": metadata.clean_artist(
            str(info.get("artist") or info.get("uploader") or "")
        ),
        "source": str(provided.get("source") or "direct"),
    }
    # Provided finder metadata wins (it is often cleaner than yt-dlp video title).
    if provided.get("title"):
        meta["title"] = str(provided["title"])
    if provided.get("artist"):
        meta["artist"] = metadata.clean_artist(str(provided["artist"]))
    if provided.get("album"):
        meta["album"] = str(provided["album"])
    else:
        meta["album"] = f"yt-dlp · {meta['source']}"
    if provided.get("genre"):
        meta["genre"] = str(provided["genre"])
    return meta


def _final_filepath(info: dict) -> str:
    """Report the *final* on-disk file (after audio post-processing).

    yt-dlp stores the postprocessed file under ``requested_downloads``; the
    plain ``filepath`` is the pre-FFmpeg intermediate. Fall back gracefully.
    """
    rd = info.get("requested_downloads")
    if rd and isinstance(rd, list) and rd and rd[-1].get("filepath"):
        return str(rd[-1]["filepath"])
    fp = info.get("filepath") or info.get("_filename")
    if fp:
        return str(fp)
    title = info.get("title") or info.get("id") or "unknown"
    ext = info.get("ext") or "mp3"
    return f"{title}.{ext}"
