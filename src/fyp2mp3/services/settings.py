"""Runtime settings service: the persistent, user-adjustable config surface.

The API exposes the app's *configuration* through ``/api/config`` (a read-only
snapshot with secrets redacted), but the Settings modal needs an actual
**editable, persistent** surface. This service is that surface:

* **Editable surface** — a curated set of config keys (``EDITABLE_KEYS``) with
  type + numeric bounds + UI metadata. Everything else (player clients, proxy,
  cookies, po_token, …) is deliberately NOT editable from the UI.
* **Persistence** — runtime overrides are stored as JSON rows in the
  ``app_settings`` table, so they survive page reloads *and* backend restarts.
  On startup :func:`load_persisted` re-applies them onto the live ``cfg`` dict
  (the same dict every service/worker reads at call time), so updated values
  are honored immediately by active workers, library scans and graph expansion.
* **Defaults / restore** — :func:`load_persisted` snapshots the pre-overlay
  value of every editable key into ``cfg["_settings_base"]`` (an internal,
  underscore-prefixed key that ``effective_config`` strips), so
  :func:`reset` restores the exact on-disk layered configuration without losing
  the user's ``config.yaml`` choices.
"""
from __future__ import annotations

import json
import os
from typing import Any

from .. import db, registry
from ..config import DEFAULT_CONFIG
from . import InvalidInputError

# --------------------------------------------------------------------------- #
# editable surface: key -> metadata (order = display order within a section)
# --------------------------------------------------------------------------- #
# control: "number" | "toggle" | "text"
SECTIONS = [
    {"id": "graph",    "title": "Graph & Expansion", "icon": "✦",
     "help": "How the visual graph grows"},
    {"id": "filters",  "title": "Filters", "icon": "⌥",
     "help": "Which tracks qualify as recommendations"},
    {"id": "downloads", "title": "Downloads & System", "icon": "↓",
     "help": "Politeness knobs, retries and output handling"},
    {"id": "library",  "title": "Local Library & Sync", "icon": "♪",
     "help": "Folders the local library is scanned from"},
    {"id": "data",     "title": "Data Management", "icon": "⚠",
     "help": "Non-destructive reset of the database / workspace"},
]

_B = {"control": "toggle", "section": "downloads"}
_N = {"control": "number", "section": "downloads"}

EDITABLE_KEYS: dict[str, dict] = {
    "branching_count": {
        "label": "Node expansion / branching",
        "help": "How many child nodes are created when a node is expanded.",
        "control": "number", "type": "int", "min": 1, "max": 50, "step": 1,
        "section": "graph",
    },
    "expand_warning_enabled": {
        "label": "Warn before bulk-expanding a selection",
        "help": "Confirm before expanding a large batch of selected nodes at "
                "once (Enter to proceed, Esc to cancel).",
        "control": "toggle", "type": "bool", "section": "graph",
    },
    "expand_warning_threshold": {
        "label": "Bulk expand warning threshold",
        "help": "Warn when this many or more selected nodes are expanded in "
                "one go.",
        "control": "number", "type": "int", "min": 1, "max": 100000,
        "step": 10, "section": "graph",
    },
    "lod_full_detail_zoom": {
        "label": "Full-detail LOD zoom",
        "help": "Zoom at or above this draws the full card (artwork + title "
                "+ artist). Below it the medium LOD takes over.",
        "control": "number", "type": "float", "min": 0.05, "max": 10.0,
        "step": 0.01, "section": "graph",
    },
    "lod_medium_detail_zoom": {
        "label": "Medium-detail LOD zoom",
        "help": "Zoom at or above this (but below full detail) draws the "
                "medium card (artwork + centered track name only). Below it "
                "only the colour-coded card is drawn.",
        "control": "number", "type": "float", "min": 0.01, "max": 10.0,
        "step": 0.01, "section": "graph",
    },
    "lod_medium_text_size": {
        "label": "Medium-detail text size (px)",
        "help": "Font size of the centered track name on the medium-detail "
                "card. The medium tier is shown while zoomed out, so a larger "
                "size than the full card keeps the title readable.",
        "control": "number", "type": "float", "min": 8.0, "max": 40.0,
        "step": 0.5, "section": "graph",
    },
    "artist_enrichment_enabled": {
        "label": "Recover missing artists",
        "help": "Many recommendations only carry a track title. When enabled, "
                "the backend fills the artist in from the video's own metadata "
                "(music credits, description, official-artist channel). Each "
                "lookup is a real YouTube request, paced by the request delay.",
        "control": "toggle", "type": "bool", "section": "graph",
    },
    "artist_enrichment_max_per_run": {
        "label": "Artist lookups per pass",
        "help": "How many artist-less tracks one recovery pass may check "
                "(one paced metadata request each). Lower = slower but gentler.",
        "control": "number", "type": "int", "min": 1, "max": 50,
        "step": 1, "section": "graph",
    },
    "max_track_duration_seconds": {
        "label": "Max track duration (seconds)",
        "help": "Discard recommendation candidates longer than this. "
                "0 = no limit.",
        "control": "number", "type": "int", "min": 0,
        "max": 7 * 24 * 3600, "step": 30, "section": "filters",
    },
    "delay_between_requests": {
        "label": "Request delay (seconds)",
        "help": "Minimum space between ANY two YouTube requests. Hard safety "
                "net: 1s..30s. Lower = faster, higher = safer from bot walls.",
        "control": "number", "type": "float", "min": 1.0, "max": 30.0,
        "step": 0.5, "section": "downloads",
    },
    "delay_between_downloads_seconds": {
        "label": "Delay between downloads (seconds)",
        "help": "Explicit pause before the queue worker starts the next track "
                "in a batch (0 = no extra pause). Each wait is shaken by a "
                "small random drift (see Jitter below) so it never lands on "
                "the exact same number twice. 0s..300s.",
        "control": "number", "type": "float", "min": 0.0, "max": 300.0,
        "step": 0.5, "section": "downloads",
    },
    "delay_between_downloads_jitter_seconds": {
        "label": "Download delay jitter (± seconds)",
        "help": "Random spread around the delay above: the actual pause is "
                "drawn from [delay - jitter, delay + jitter] — e.g. 10s with "
                "0.2s jitter waits 9.8s..10.2s. 0 = exact (no drift).",
        "control": "number", "type": "float", "min": 0.0, "max": 60.0,
        "step": 0.1, "section": "downloads",
    },
    "limit_rate": {
        "label": "Download speed cap",
        "help": "e.g. \"800K\", \"1M\", \"5M\". Empty = no cap.",
        "control": "text", "type": "str", "align": "right",
        "section": "downloads",
    },
    "max_downloads_per_run": {
        "label": "Max downloads per run",
        "help": "Hard stop after this many downloads per batch. 0 = unlimited.",
        "control": "number", "type": "int", "min": 0, "max": 100000,
        "step": 10, "section": "downloads",
    },
    "scheduler_max_wait_seconds": {
        "label": "Scheduler max wait (seconds)",
        "help": "How long an Expand may wait behind a download before giving "
                "up. 0 = fail immediately when busy.",
        "control": "number", "type": "float", "min": 0.0, "max": 3600.0,
        "step": 10, "section": "downloads",
    },
    "retries": {
        "label": "Download retries", "help": "yt-dlp retries per download.",
        "control": "number", "type": "int", "min": 0, "max": 50, "step": 1,
        "section": "downloads",
    },
    "fragment_retries": {
        "label": "Fragment retries", "help": "yt-dlp fragment retries.",
        "control": "number", "type": "int", "min": 0, "max": 50, "step": 1,
        "section": "downloads",
    },
    "retry_backoff_base": {
        "label": "Retry backoff base (seconds)",
        "help": "First retry sleeps this long (exponential from here).",
        "control": "number", "type": "float", "min": 0.0, "max": 3600.0,
        "step": 0.5, "section": "downloads",
    },
    "retry_backoff_max": {
        "label": "Retry backoff max (seconds)",
        "help": "Backoff cap for exponential retries.",
        "control": "number", "type": "float", "min": 0.0, "max": 86400.0,
        "step": 5, "section": "downloads",
    },
    "audio_quality": {
        "label": "Audio quality (0 best..9 worst)",
        "help": "VBR MP3 quality for downloads.",
        "control": "number", "type": "int", "min": 0, "max": 9, "step": 1,
        "section": "downloads",
    },
    "restrict_filenames": {
        "label": "Restrict filenames",
        "help": "Keep non-ASCII titles intact in filenames.",
        "control": "toggle", "type": "bool", "section": "downloads",
    },
    "write_thumbnail": {
        "label": "Write thumbnail file",
        "help": "Save the YouTube thumbnail next to each download.",
        "control": "toggle", "type": "bool", "section": "downloads",
    },
    "embed_metadata": {
        "label": "Embed metadata",
        "help": "Write title/artist + the fyp2mp3 frame into each MP3.",
        "control": "toggle", "type": "bool", "section": "downloads",
    },
    "embed_artwork": {
        "label": "Embed cover art",
        "help": "Embed the YouTube thumbnail as the MP3 cover art.",
        "control": "toggle", "type": "bool", "section": "downloads",
    },
    "output_dir": {
        "label": "Output / library folder",
        "help": "Where downloads land and the default local-library scan "
                "path points. Also shown (read-only) at the top of the "
                "library-path list.",
        "control": "text", "type": "str", "section": "downloads",
    },
    "verbose": {
        "label": "Verbose logging",
        "help": "Emit per-file download noise to the backend console.",
        "control": "toggle", "type": "bool", "section": "downloads",
    },
    "ux": {
        "label": "Terminal UI",
        "help": "Rich/colorful interactive output for CLI runs.",
        "control": "toggle", "type": "bool", "section": "downloads",
    },
}


def _now() -> str:
    return registry.utc_now_iso()


def _snapshot_base(cfg: dict) -> dict:
    """The pre-overlay value of every editable key (for ``reset``).

    Missing keys (partial test cfgs) fall back to the compiled-in defaults so
    the surface is always complete.
    """
    base: dict = {}
    for key in EDITABLE_KEYS:
        val = cfg.get(key, DEFAULT_CONFIG.get(key))
        if isinstance(val, (dict, list)):
            val = json.dumps(val)
        base[key] = val
    return base


def _fill_missing_defaults(cfg: dict) -> None:
    """Ensure every editable key exists on ``cfg`` (missing -> compiled default).

    The real config loader always returns the full merged dict, but tests and
    programmatic callers may pass partial dicts; the settings surface needs
    every editable key present to render and to save.
    """
    for key in EDITABLE_KEYS:
        if key not in cfg:
            cfg[key] = DEFAULT_CONFIG.get(key)


# --------------------------------------------------------------------------- #
# persistence
# --------------------------------------------------------------------------- #
def load_persisted(cfg: dict) -> None:
    """Re-apply saved runtime settings onto ``cfg`` (startup hook).

    Also snapshots the current values of every editable key (the on-disk
    layered config, before any override) into ``cfg["_settings_base"]`` so
    :func:`reset` can restore them. Idempotent.
    """
    db.ensure_db(cfg)
    if "_settings_base" not in cfg:
        cfg["_settings_base"] = _snapshot_base(cfg)
    _fill_missing_defaults(cfg)
    with db.open_db(cfg) as conn:
        rows = conn.execute(
            "SELECT key, value FROM app_settings ORDER BY key"
        ).fetchall()
    for row in rows:
        key = row["key"]
        if key not in EDITABLE_KEYS:
            continue
        try:
            cfg[key] = json.loads(row["value"])
        except (ValueError, TypeError):
            continue  # corrupt row — ignore, keep the configured value


# --------------------------------------------------------------------------- #
# reads
# --------------------------------------------------------------------------- #
def current(cfg: dict) -> dict:
    """The effective values of every editable key (from the live cfg)."""
    out: dict = {}
    for key in EDITABLE_KEYS:
        out[key] = cfg.get(key)
    return out


def defaults(cfg: dict) -> dict:
    """The layered base values (pre-override) — what ``reset`` restores to."""
    base = cfg.get("_settings_base")
    if base:
        return {k: base.get(k) for k in EDITABLE_KEYS}
    return current(cfg)


def get_all(cfg: dict) -> dict:
    """The full settings payload the Settings modal renders from."""
    return {
        "defaults": defaults(cfg),
        "current": current(cfg),
        "schema": EDITABLE_KEYS,
        "sections": SECTIONS,
    }


# --------------------------------------------------------------------------- #
# validation + writes
# --------------------------------------------------------------------------- #
def _coerce_value(key: str, meta: dict, raw: Any) -> Any:
    """Coerce + bounds-check one setting value. Raises InvalidInputError."""
    typ = meta.get("type")
    try:
        if typ == "bool":
            if isinstance(raw, bool):
                val: Any = raw
            elif isinstance(raw, (int, float)) and raw in (0, 1):
                val = bool(raw)
            elif isinstance(raw, str):
                low = raw.strip().lower()
                if low in ("1", "true", "yes", "on"):
                    val = True
                elif low in ("0", "false", "no", "off", ""):
                    val = False
                else:
                    raise ValueError(f"expected a boolean, got {raw!r}")
            else:
                raise ValueError(f"expected a boolean, got {raw!r}")
            return val
        if typ == "int":
            if isinstance(raw, bool):
                raise ValueError(f"expected an integer, got {raw!r}")
            if isinstance(raw, float):
                if not raw.is_integer():
                    raise ValueError(f"expected a whole number, got {raw!r}")
                val = int(raw)
            elif isinstance(raw, int):
                val = raw
            elif isinstance(raw, str) and raw.strip():
                val = int(raw.strip())
            else:
                raise ValueError(f"expected an integer, got {raw!r}")
        elif typ == "float":
            if isinstance(raw, bool):
                raise ValueError(f"expected a number, got {raw!r}")
            if isinstance(raw, (int, float)):
                val = float(raw)
            elif isinstance(raw, str) and raw.strip():
                val = float(raw.strip())
            else:
                raise ValueError(f"expected a number, got {raw!r}")
        else:  # str / text
            if isinstance(raw, bool):
                raise ValueError(f"expected text, got {raw!r}")
            if isinstance(raw, (int, float)):
                val = str(raw)
            elif isinstance(raw, str):
                val = raw.strip()
            else:
                raise ValueError(f"expected text, got {raw!r}")
    except (TypeError, ValueError) as exc:
        detail = str(exc) or f"invalid {typ} value"
        raise InvalidInputError(f"{meta['label']}: {detail}") from None

    # Numeric bounds.
    lo, hi = meta.get("min"), meta.get("max")
    if lo is not None and val < lo:
        raise InvalidInputError(
            f"{meta['label']}: must be >= {lo} (got {val})")
    if hi is not None and val > hi:
        raise InvalidInputError(
            f"{meta['label']}: must be <= {hi} (got {val})")
    return val


def update(cfg: dict, values: dict) -> dict:
    """Validate + persist + apply a (partial) set of setting updates.

    Values that pass validation are written to the DB and applied to the live
    ``cfg`` in place; per-key validation failures are collected and returned in
    ``errors`` (valid keys still apply — the frontend saves one control at a
    time, so a single bad field never blocks the others).
    """
    if not values:
        return {"updated": [], "errors": {}, "ok": True, "values": current(cfg)}
    db.ensure_db(cfg)
    applied: list[str] = []
    errors: dict[str, str] = {}
    now = _now()
    with db.open_db(cfg) as conn:
        for key, raw in values.items():
            if key not in EDITABLE_KEYS:
                errors[key] = "unknown setting"
                continue
            try:
                val = _coerce_value(key, EDITABLE_KEYS[key], raw)
            except InvalidInputError as exc:
                errors[key] = str(exc)
                continue
            cfg[key] = val
            applied.append(key)
            encoded = json.dumps(val)
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                "value=?, updated_at=?",
                (key, encoded, now, encoded, now),
            )
    return {
        "updated": applied,
        "errors": errors,
        "ok": not errors,
        "values": current(cfg),
    }


def reset(cfg: dict) -> dict:
    """Delete every persisted override and restore the layered base values.

    The user's ``config.yaml``/env choices are restored (they were snapshotted
    as ``_settings_base``), not the compiled-in ``DEFAULT_CONFIG`` — so a
    operator-configured value such as a custom ``output_dir`` survives a
    "Restore to Defaults" unless that value itself is a runtime override.
    """
    db.ensure_db(cfg)
    base = cfg.get("_settings_base") or {}
    with db.open_db(cfg) as conn:
        conn.execute("DELETE FROM app_settings")
    for key in EDITABLE_KEYS:
        if key in base and base[key] is not None:
            cfg[key] = base[key]
        else:
            cfg.pop(key, None)
    return {"reset": True, "values": current(cfg)}
