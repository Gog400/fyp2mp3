"""Single atomic throttle gate for every request to YouTube's hosts.

Every yt-dlp extraction (download, radio mix, search, per-video metadata) and
every thumbnail fetch (i.ytimg.com) must call ``guard_youtube_request`` before
touching the network. That gives the whole process exactly ONE pacing point and
ONE config knob (``delay_between_requests``) instead of several smaller bespoke
delays, so a batch can never fire many requests back-to-back.

The configured delay is clamped to ``[MIN_DELAY_BETWEEN_REQUESTS,
MAX_DELAY_BETWEEN_REQUESTS]`` as a safety net: a mistyped or hostile value can
neither undercut the minimum spacing (risking YouTube's bot / rate-limit wall)
nor stall a batch with an absurd wait.

The gate also keeps an atomic counter of the ACTUAL timings (requests made,
seconds actually waited, effective delay), so a run is not only throttled but
the user can see what really happened. ``gate_stats()`` returns a thread-safe
snapshot for reporting; ``reset_gate_stats()`` clears it (e.g. before a batch).

As of the urlopen hook (see downloader.py), the gate is applied not only at the
explicit call sites (extraction start, thumbnail fetches) but to EVERY HTTP
request yt-dlp makes to a YouTube host — webpage, client config, player JS,
innertube API POSTs, media streams — via ``guard_url_request``. That is what
actually prevents the multi-request burst inside a single extraction, which is
the traffic pattern that gets an IP/session flagged.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# The single config key this gate reads.
CFG_KEY = "delay_between_requests"

# Explicit pause between two *downloads* (queue tracks / batch items), on top
# of the per-request gate. 0 = off (tracks start back-to-back); otherwise the
# worker waits ``delay_between_downloads_seconds`` +/- the jitter spread
# (``delay_between_downloads_jitter_seconds``) before claiming the next item,
# so a batch never looks like a metronome. Full range: 0..300s.
DOWNLOAD_DELAY_CFG_KEY = "delay_between_downloads_seconds"
DOWNLOAD_JITTER_CFG_KEY = "delay_between_downloads_jitter_seconds"
DEFAULT_DOWNLOAD_DELAY_SECONDS = 0.0
MAX_DOWNLOAD_DELAY_SECONDS = 300.0
# Small built-in drift: ±0.2s around the configured pause, so a 10s delay
# really waits 9.8s..10.2s (10.003s, 9.8s, 10.1s...) instead of an exact 10.000s.
DEFAULT_DOWNLOAD_JITTER_SECONDS = 0.2
MAX_DOWNLOAD_JITTER_SECONDS = 60.0

# Default delay + hard safety-net bounds (seconds). The default sits inside the
# safe range on purpose: 2s between requests is polite enough to avoid burst
# traffic while keeping batch jobs (find / retag / expand) fast enough to be
# useful. MIN/MAX are the non-negotiable floor/ceiling — config can't go beyond.
DEFAULT_DELAY_BETWEEN_REQUESTS = 2.0
MIN_DELAY_BETWEEN_REQUESTS = 1.0
MAX_DELAY_BETWEEN_REQUESTS = 30.0

# Process-wide clock of the last request to a YouTube host. Shared by every
# caller and module so all requests serialize on the same gate, even when they
# originate from different code paths (download, find, retag, artwork...).
_lock = threading.Lock()

# Atomic counter of actual request timings: total requests gated, total seconds
# actually waited, one entry per request (the seconds it waited), and the clock
# of the last gated request. All updated under ``_lock``; read with
# ``gate_stats``/``reset_gate_stats``.
_stats = {
    "requests": 0,
    "waited": 0.0,
    "waits": [],
    "last_request_at": 0.0,
    # Smallest measured gap (seconds) between two consecutive gated requests.
    # Guaranteed >= the effective delay by construction; None until >= 2 requests.
    "min_gap": None,
}


def clamp_delay(cfg: dict) -> float:
    """Effective inter-request delay from ``cfg``, clamped to the safe net.

    A missing key falls back to the default; an unparseable value also falls
    back (with a warning); a value outside ``[MIN, MAX]`` is clamped (with a
    warning) so a badly configured delay can't overshoot the actual limits.
    """
    try:
        raw = float(cfg.get(CFG_KEY, DEFAULT_DELAY_BETWEEN_REQUESTS))
    except (TypeError, ValueError):
        logger.warning(
            "invalid %s value %r; using default %.1fs",
            CFG_KEY, cfg.get(CFG_KEY), DEFAULT_DELAY_BETWEEN_REQUESTS,
        )
        raw = DEFAULT_DELAY_BETWEEN_REQUESTS
    if raw < MIN_DELAY_BETWEEN_REQUESTS:
        logger.warning(
            "%s %.1fs is below the %.1fs safety floor; clamping",
            CFG_KEY, raw, MIN_DELAY_BETWEEN_REQUESTS,
        )
        raw = MIN_DELAY_BETWEEN_REQUESTS
    elif raw > MAX_DELAY_BETWEEN_REQUESTS:
        logger.warning(
            "%s %.1fs is above the %.1fs safety ceiling; clamping",
            CFG_KEY, raw, MAX_DELAY_BETWEEN_REQUESTS,
        )
        raw = MAX_DELAY_BETWEEN_REQUESTS
    return raw


def _clamped_float(value, *, default: float, low: float, high: float,
                   name: str) -> float:
    """Coerce ``value`` to a float clamped to ``[low, high]`` (bad -> default)."""
    try:
        raw = float(value)
    except (TypeError, ValueError):
        logger.warning("invalid %s value %r; using default %.1fs",
                       name, value, default)
        raw = default
    if raw < low:
        logger.warning("%s %.1fs is below the %.1fs floor; clamping",
                       name, raw, low)
        raw = low
    elif raw > high:
        logger.warning("%s %.1fs is above the %.1fs ceiling; clamping",
                       name, raw, high)
        raw = high
    return raw


def download_delay(cfg: dict) -> tuple[float, float]:
    """Explicit inter-download pause settings from ``cfg``: ``(base, ±)``.

    ``base`` is ``delay_between_downloads_seconds`` (0 = no explicit pause;
    clamped 0..300s) and the jitter is ``delay_between_downloads_jitter_seconds``
    (0..60s). Every actual pause is drawn uniformly from
    ``[max(0, base - jitter), base + jitter]`` — so the queue never lines up on
    an exact whole number and a batch does not look like a metronome.
    """
    base = _clamped_float(
        cfg.get(DOWNLOAD_DELAY_CFG_KEY, DEFAULT_DOWNLOAD_DELAY_SECONDS),
        default=DEFAULT_DOWNLOAD_DELAY_SECONDS,
        low=0.0, high=MAX_DOWNLOAD_DELAY_SECONDS, name=DOWNLOAD_DELAY_CFG_KEY)
    jitter = _clamped_float(
        cfg.get(DOWNLOAD_JITTER_CFG_KEY, DEFAULT_DOWNLOAD_JITTER_SECONDS),
        default=DEFAULT_DOWNLOAD_JITTER_SECONDS,
        low=0.0, high=MAX_DOWNLOAD_JITTER_SECONDS, name=DOWNLOAD_JITTER_CFG_KEY)
    return base, jitter


def next_download_delay(cfg: dict, rng=None) -> float:
    """The pause (seconds) to wait before the next download.

    Draws uniformly from ``[max(0, base - jitter), base + jitter]`` so the wait
    is never the exact configured number. Returns 0.0 when the explicit pause
    is off (``base == 0``); an ``rng`` (``random.Random``-like) can be injected
    for deterministic tests. Authoritative for the queue worker's wait AND for
    the Settings UI's "current delay" tip text.
    """
    base, jitter = download_delay(cfg)
    if base <= 0:
        return 0.0
    lo = max(0.0, base - jitter)
    hi = base + jitter
    if hi <= lo:
        return base
    r = (rng or random)
    return r.uniform(lo, hi)


def guard_youtube_request(cfg: dict) -> float:
    """Wait until the safe-net delay has elapsed since the last request.

    Call this immediately before ANY request to a YouTube host. The first call
    in a process never waits. Returns the effective delay that was applied.

    Every call is recorded in the atomic counter (actual wait per request), so
    callers can report real timings via ``gate_stats()``.

    When the gate actually sleeps, it prints a visible ``· pacing ·`` counter to
    stderr so the user can see the request spacing (previously the delays were
    applied but never shown, which made batches *look* unthrottled).
    """
    import sys
    delay = clamp_delay(cfg)
    with _lock:
        now = time.monotonic()
        prev = _stats["last_request_at"]
        remaining = delay - (now - prev)
        waited = remaining if remaining > 0 else 0.0
        if remaining > 0:
            t0 = time.monotonic()
            time.sleep(remaining)
            waited = time.monotonic() - t0
            now = time.monotonic()
            # Visible pacing counter (stderr, so stdout stays parseable).
            sys.stderr.write(f"  · pacing · waited {waited:.1f}s "
                             f"(delay_between_requests={delay:.1f}s)\n")
            sys.stderr.flush()
        _stats["last_request_at"] = now
        _stats["requests"] += 1
        _stats["waited"] += waited
        _stats["waits"].append(waited)
        _stats["effective_delay"] = delay
        # Inter-request gap since the previous gated request (>= delay, because
        # either we slept the remainder or the natural gap already exceeded it).
        gap = now - prev
        if _stats["min_gap"] is None or gap < _stats["min_gap"]:
            _stats["min_gap"] = gap
    return delay


# Hosts that count as "a YouTube request" for the URL-level gate. These are the
# bot-sensitive metadata/challenge endpoints (webpage, innertube API, player JS,
# thumbnails). The googlevideo.com streaming CDN is deliberately NOT listed:
# its requests are token-validated media streams, not bot-wall surface, and
# gating them would pace every DASH/HLS *fragment* (hundreds per track) — a
# multi-hour stall. Media bandwidth is capped by ``limit_rate`` instead, and the
# media GET is naturally spaced by the gated API requests that precede it.
_YOUTUBE_HOST_SUFFIXES = (
    "youtube.com", "youtube-nocookie.com", "youtu.be", "ytimg.com",
    "googleapis.com", "yt3.ggpht.com",
)


def is_youtube_url(url: str) -> bool:
    """True when ``url`` points at any YouTube/ytimg/googlevideo host."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    return any(host == h or host.endswith("." + h) for h in _YOUTUBE_HOST_SUFFIXES)


def guard_url_request(cfg: dict, url: str) -> float:
    """Gate ONE concrete HTTP request by URL (used by the yt-dlp urlopen hook).

    Unlike ``guard_youtube_request`` (which callers invoke once per logical
    operation), this is called for every underlying HTTP request and skips the
    wait entirely for non-YouTube URLs (GitHub releases for the challenge
    solver, update checks, ...). Returns the effective delay (0.0 = skipped).
    """
    if not is_youtube_url(url):
        return 0.0
    return guard_youtube_request(cfg)


def gate_stats() -> dict:
    """Thread-safe snapshot of the actual request timings seen so far.

    Returns ``{requests, waited, avg, max, min_gap, effective_delay}`` —
    ``effective_delay`` is the last-applied (clamped) delay; ``waited``/``avg``/
    ``max`` describe the real wait that actually happened (seconds); ``min_gap``
    is the smallest gap between two consecutive gated requests (None if fewer
    than two have fired). ``min_gap`` is the reliable proof of pacing: the gate
    enforces it to be >= ``effective_delay`` regardless of how slow or fast the
    underlying requests are, whereas ``avg`` collapses toward 0 on slow runs
    (requests naturally spaced wider than the delay cause the gate to sleep
    ~0s, even though spacing was correctly enforced).
    """
    with _lock:
        requests = _stats["requests"]
        waited = _stats["waited"]
        waits = list(_stats["waits"])
        min_gap = _stats.get("min_gap")
        effective_delay = _stats.get("effective_delay", DEFAULT_DELAY_BETWEEN_REQUESTS)
    avg = (waited / requests) if requests else 0.0
    mx = max(waits) if waits else 0.0
    return {
        "requests": requests,
        "waited": waited,
        "avg": avg,
        "max": mx,
        "min_gap": min_gap,
        "effective_delay": effective_delay,
    }


def reset_gate_stats() -> None:
    """Clear the counter (e.g. so a run reports only its own requests)."""
    with _lock:
        _stats["requests"] = 0
        _stats["waited"] = 0.0
        _stats["waits"] = []
        _stats["min_gap"] = None
        # Start the clock "now", NOT 0: this makes the FIRST guarded request of a
        # run also respect the delay window against process start (instead of
        # firing instantly because last_request_at=0 looks like "ages ago").
        _stats["last_request_at"] = time.monotonic()
        _stats.pop("effective_delay", None)