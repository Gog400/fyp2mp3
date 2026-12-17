"""Configuration loading / merging for fyp2mp3.

Precedence (lowest -> highest):
    1. built-in DEFAULT_CONFIG
    2. config file on disk  (--config PATH, or FYP2MP3_CONFIG env)
    3. environment variables (FYP2MP3_*)
    4. CLI overrides passed in by the caller
"""
from __future__ import annotations

import os
from pathlib import Path

import yaml

from .throttle import (
    DEFAULT_DELAY_BETWEEN_REQUESTS,
    DEFAULT_DOWNLOAD_DELAY_SECONDS,
    DEFAULT_DOWNLOAD_JITTER_SECONDS,
)
from . import paths

# The defaults below are deliberately conservative and OS-neutral so a fresh
# install runs anywhere. Advanced anti-bot options (a signed-in browser's
# cookies, a local proxy) are opt-in — see config.example.yaml and the README's
# "Getting past the bot checks" section.
DEFAULT_CONFIG: dict = {
    # --- identity / anti-bot ---------------------------------------------
    # Signed-in browser session for age/region-gated videos. None = anonymous
    # extraction. Format: "<browser>[:<profile path>]", e.g.
    # "chrome", "edge", "firefox", "chromium:~/snap/chromium/common/chromium/Default".
    "cookies_from_browser": None,
    # cookies.txt file (mutually exclusive with cookies_from_browser)
    "cookies_file": None,
    # A proxy (your IP/rotation layer), e.g. "socks5://127.0.0.1:1080".
    # None = direct connection.
    "proxy": None,
    # Player client used for extraction. Pin to a single, stable client to avoid
    # "platform rounding" / client mismatch issues. `web_embedded` is a good
    # choice that returns the standard set of formats.
    "player_clients": ["web_embedded"],
    # Persistent SQLite database file (single source of truth). None = the
    # default: <repo>/fyp2mp3.db in a checkout, otherwise the per-user data dir
    # (see fyp2mp3.paths).
    "db_path": None,
    # Fallback player platforms used when the pinned client can't select a
    # format for a video. Provide ONE platform (e.g. ["web_embedded"]) for a
    # single, low-request fallback; provide a LIST (e.g. ["web_embedded", "tv",
    # "android_vr"]) to round-trip through them in order until one works (more
    # chances, but each extra platform is another YouTube extraction request).
    "fallback_platform": ["web_embedded"],
    # Optional authenticated PoToken (Proof of Origin) if you generate one.
    "po_token": None,
    # Allow yt-dlp to fetch its external JavaScript challenge-solver (needed to
    # solve YouTube JS/n challenges and get real formats). Recommended upstream.
    "remote_components": ["ejs:github"],
    # Optional per-request User-Agent override (auto if None).
    "user_agent": None,

    # --- output / audio ---------------------------------------------------
    "output_dir": "~/Music",
    # Keep the video id in the filename ("Title [VIDEOID].ext") like stock
    # yt-dlp so every file stays recoverable for `retag` via its filename.
    "outtmpl": "%(title)s [%(id)s].%(ext)s",
    # Always prefer audio-ONLY streams so we never download a big video file
    # just to extract audio. Order:
    #   1. progressive http(s) audio-only (single stream -> fast through a proxy)
    #   2. any audio-only format
    #   3. best audio + LOWEST video (only if no audio-only stream exists) —
    #      this is the "lowest video quality, highest audio quality" fallback,
    #      instead of grabbing the full ~100MB best-quality video.
    #   4. last-resort best.
    "format": "bestaudio[protocol^=http]/bestaudio/bestaudio+worstvideo/best",
    "audio_format": "mp3",            # -x --audio-format mp3
    "audio_quality": 0,               # --audio-quality: 0 = best VBR MP3 quality
    # Keep non-ASCII (e.g. Russian) titles intact in filenames. The video id
    # stays in the name ("Title [ID].ext") so files remain recoverable for
    # `retag` even when titles contain Unicode.
    "restrict_filenames": False,
    "write_thumbnail": False,
    "embed_metadata": True,
    # Embed the video thumbnail as cover art (downloaded via the proxy).
    "embed_artwork": True,

    # --- graph expansion -------------------------------------------------
    # How many child nodes are generated when a node is expanded (the "branching
    # count"). The frontend sends this value with every Expand request; the
    # backend also falls back to it when a request omits `count`.
    "branching_count": 8,
    # Bulk-expand confirmation: expanding many selected nodes at once (the E
    # hotkey / "Expand nodes" button in the selection tool) generates
    # branching_count requests per node, so warn before running a huge batch.
    # expand_warning_enabled toggles the confirmation entirely;
    # expand_warning_threshold is the node count that triggers it (>= threshold).
    "expand_warning_enabled": True,
    "expand_warning_threshold": 100,
    # Zoom level-of-detail cut-offs for the graph canvas. Nodes switch to the
    # full-detail card (artwork + title + artist) at zoom >= full, to the
    # medium card (artwork + centered track title only) at zoom >= medium,
    # and to the minimal colour-coded card below that.
    "lod_full_detail_zoom": 0.68,
    "lod_medium_detail_zoom": 0.24,
    # Font size (px) of the single centered track name drawn at the medium LOD
    # tier. It is deliberately independent of the full-detail card text: the
    # medium card is shown while zoomed out, so a larger font keeps the title
    # readable at those zooms.
    "lod_medium_text_size": 16.0,
    # --- artist recovery -------------------------------------------------
    # Many recommendation pulls only carry a title; the artist is then missing
    # from the registry (and from every node). When enabled, the backend
    # recovers it from a full (gated, non-downloading) metadata pull: structured
    # music credits, the video description ("Provided to YouTube by ..." /
    # "Music in this video") and official-artist channels (VEVO / verified).
    # Every pull goes through the same scheduler slot + atomic throttle gate as
    # downloads, and an unsuccessful attempt is not repeated for a week.
    "artist_enrichment_enabled": True,
    # Tracks checked per pass (one gated metadata request each).
    "artist_enrichment_max_per_run": 5,
    # Maximum track length (in seconds) allowed when pulling recommendations
    # during graph expansion. Candidates longer than this (e.g. hour-long mixes
    # / DJ sets) are automatically discarded for the session via the discard
    # flow and replaced by the next qualifying track from the PARENT's
    # recommendation queue. 0 / None = no limit. Default: 7 minutes.
    "max_track_duration_seconds": 420,

    # --- throttling / politeness -----------------------------------------
    # THE single knob pacing every request to YouTube: downloads, radio-mix
    # extraction, searches, metadata fetches and thumbnail fetches all wait
    # until this many seconds have passed since the last request (enforced by
    # the atomic gate in throttle.py). It is clamped to a hard safety net
    # [MIN..MAX] so a mistyped value can neither hammer YouTube (too small)
    # nor stall a batch (too large).
    "delay_between_requests": DEFAULT_DELAY_BETWEEN_REQUESTS,
    # Explicit pause between two DOWNLOADS (queue tracks / batch items), on top
    # of the per-request gate above. 0 = off (tracks start back-to-back).
    # Otherwise the worker waits this many seconds (+/- the jitter spread)
    # before claiming its next queue track, so a 100-track batch stretches out
    # instead of draining as fast as the gate allows.
    "delay_between_downloads_seconds": DEFAULT_DOWNLOAD_DELAY_SECONDS,
    # Random spread around the download delay: the real wait is drawn from
    # [base - jitter, base + jitter], so it's never the exact number. 0 = exact.
    "delay_between_downloads_jitter_seconds": DEFAULT_DOWNLOAD_JITTER_SECONDS,
    # Optional hard download-speed cap, e.g. "800K", "1M", "5M". Caping the
    # rate keeps the batch polite/easy on YouTube and avoids bursty bot signals.
    "limit_rate": "1M",
    # Hard stop after this many downloads in one run (reduces long runs that
    # would otherwise hammer YouTube back-to-back). 0 = unlimited.
    "max_downloads_per_run": 100,
    # How long a task may WAIT in the priority scheduler's queue before giving
    # up (seconds). Generous on purpose: an interactive Expand must be able to
    # wait out one active track download before it runs. 0 = fail immediately
    # when the gate is busy. Clamped to a hard ceiling (3600s) in scheduler.py.
    "scheduler_max_wait_seconds": 300.0,

    # --- retries ----------------------------------------------------------
    "retries": 10,
    "fragment_retries": 10,    # Exponential backoff between internal retries (seconds). Each retry waits
    # retry_backoff_base * 2^retry, capped at retry_backoff_max. Slo-o-w retries
    # are far less likely to trip YouTube's bot wall than instant retries.
    "retry_backoff_base": 3.0,
    "retry_backoff_max": 30.0,

    # --- logging ----------------------------------------------------------
    "verbose": False,

    # --- terminal UI ------------------------------------------------------
    # Rich/colorful interactive output (banner, per-file progress, fancy report).
    # Set to false for LLM/automation so output stays minimal and machine-friendly.
    "ux": True,
}

# Map FYP2MP3_<key> env vars onto config keys. Values are kept as strings and
# coerced by type, so simple CLI-override-style env works easily.
CONFIG_SCHEMA = {
    "cookies_from_browser": str,
    "cookies_file": (str, type(None)),
    "proxy": (str, type(None)),
    "user_agent": (str, type(None)),
    "po_token": (str, type(None)),
    "player_clients": (str, list),
    "db_path": (str, type(None)),
    "fallback_platform": (str, list),
    "remote_components": (str, list),
    "output_dir": str,
    "format": str,
    "audio_format": str,
    "audio_quality": str,
    "outtmpl": str,
    "restrict_filenames": bool,
    "write_thumbnail": bool,
    "limit_rate": (str, type(None)),
    "delay_between_requests": float,
    "delay_between_downloads_seconds": float,
    "delay_between_downloads_jitter_seconds": float,
    "branching_count": int,
    "expand_warning_enabled": bool,
    "expand_warning_threshold": int,
    "lod_full_detail_zoom": float,
    "lod_medium_detail_zoom": float,
    "lod_medium_text_size": float,
    "artist_enrichment_enabled": bool,
    "artist_enrichment_max_per_run": int,
    "max_track_duration_seconds": int,
    "retries": int,
    "fragment_retries": int,
    "retry_backoff_base": float,
    "retry_backoff_max": float,
    "max_downloads_per_run": int,
    "scheduler_max_wait_seconds": float,
    "embed_metadata": bool,
    "embed_artwork": bool,
    "verbose": bool,
    "ux": bool,
}


def _coerce(raw: str, typ) -> object:
    if typ is str:
        return raw
    if typ is bool:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    if typ is int:
        return int(raw)
    if typ is float:
        return float(raw)
    return raw


def load_config(path: str | None = None, overrides: dict | None = None) -> dict:
    """Merge all config layers into one dict."""
    cfg = dict(DEFAULT_CONFIG)

    # 1) Config file on disk. Precedence: explicit --config PATH, then
    #    FYP2MP3_CONFIG env, then an auto-discovered `config.yaml` — the
    #    current working directory first, then the repo root (checkout) or the
    #    per-user config dir (installed) — so bare `fyp2mp3 download` picks up
    #    the user's config without needing --config or an env var.
    conf_path = path
    if not conf_path:
        conf_path = os.environ.get("FYP2MP3_CONFIG")
    if not conf_path:
        for candidate in paths.config_candidates():
            if candidate.exists():
                conf_path = str(candidate)
                break
    if conf_path and Path(conf_path).exists():
        with open(conf_path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        _merge_deep(cfg, data)

    # 2) Environment variables (FYP2MP3_*).
    for key, typ in CONFIG_SCHEMA.items():
        env = os.environ.get(f"FYP2MP3_{key.upper()}")
        if env is not None:
            try:
                cfg[key] = _coerce(env, typ)
            except ValueError:
                cfg[key] = env

    # 3) Player clients may come in as a comma string; normalize to list.
    clients = cfg.get("player_clients")
    if isinstance(clients, str):
        cfg["player_clients"] = [c.strip() for c in clients.split(",") if c.strip()]

    # Fallback platforms likewise (comma string -> list).
    fallback = cfg.get("fallback_platform")
    if isinstance(fallback, str):
        cfg["fallback_platform"] = [c.strip() for c in fallback.split(",") if c.strip()]

    # Remote components likewise.
    rc = cfg.get("remote_components")
    if isinstance(rc, str):
        cfg["remote_components"] = [c.strip() for c in rc.split(",") if c.strip()]

    # 4) CLI / programmatic overrides win.
    if overrides:
        _merge_deep(cfg, overrides)

    # Expand ~ in string values that are paths.
    for key in ("output_dir", "cookies_file", "db_path"):
        val = cfg.get(key)
        if isinstance(val, str) and val.startswith("~"):
            cfg[key] = os.path.expanduser(val)
    if isinstance(cfg.get("cookies_from_browser"), str):
        cb = cfg["cookies_from_browser"]
        if "~" in cb:
            # e.g. "chromium:~/snap/.../Default"
            prefix, sep, rest = cb.partition(":")
            if sep:
                cfg["cookies_from_browser"] = f"{prefix}:{os.path.expanduser(rest)}"

    return cfg


def _merge_deep(base: dict, override: dict) -> None:
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge_deep(base[k], v)
        else:
            base[k] = v
